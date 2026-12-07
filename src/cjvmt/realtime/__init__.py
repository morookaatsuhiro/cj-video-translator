from __future__ import annotations

import csv
import json
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from queue import Queue
from threading import Lock, Thread
from time import monotonic, sleep
from typing import Callable, Iterator

import numpy as np

from cjvmt.asr import (
    LANGUAGE_UNCERTAIN,
    asr_confidence,
    detect_direction,
    make_asr,
    revise_lines,
    transcribe_recording,
    trusted_context,
)
from cjvmt.backends import Backend, make_backend
from cjvmt.checks import inspect_text
from cjvmt.clip import read_wav, write_wav
from cjvmt.config import Settings, file_hash
from cjvmt.media import ffmpeg, prepare, scale_filter
from cjvmt.pipeline import subtitle
from cjvmt.segment import neutralize, split_sentences
from cjvmt.store import base_manifest, new_run, now, write_json, write_jsonl, write_text
from cjvmt.translate import Translator
from cjvmt.vision_live import LiveVisionCoordinator, should_send_visual, visual_gating_enabled

EventSink = Callable[[dict], None]
LATENCY_METRICS = ("asr", "quick", "multimodal")
STAGE_METRICS = (
    "vad_wait",
    "queue_wait",
    "asr_inference",
    "quick_translation",
    "observation",
    "multimodal_translation",
)


class Ring:
    def __init__(self, capacity: int):
        self.capacity = capacity
        self.chunks = deque()
        self.frames = deque()
        self.end = 0

    def append(self, samples: np.ndarray) -> None:
        self.chunks.append((self.end, samples))
        self.end += len(samples)
        cutoff = self.end - self.capacity
        while self.chunks and self.chunks[0][0] + len(self.chunks[0][1]) <= cutoff:
            self.chunks.popleft()
        while self.frames and self.frames[0][0] < cutoff:
            self.frames.popleft()

    def audio(self, start: int, end: int) -> np.ndarray:
        if start < max(0, self.end - self.capacity) or end > self.end or start >= end:
            raise ValueError("句子已超出音频缓存范围。")
        return np.concatenate(
            [
                chunk[max(0, start - offset) : end - offset]
                for offset, chunk in self.chunks
                if offset < end and offset + len(chunk) > start
            ]
        )

    def images(self, start: int, end: int, limit: int) -> tuple[Path, ...]:
        paths = [path for time, path in self.frames if start <= time <= end]
        if len(paths) > limit:
            paths = [paths[index] for index in np.linspace(0, len(paths) - 1, limit, dtype=int)]
        return tuple(paths)


class SentenceQueue(Queue):
    def pending(self) -> int:
        with self.mutex:
            return len(self.queue) - bool(self.queue and self.queue[-1] is None)


class SilenceDetector:
    def __init__(self, rate: int, settings: dict, minimum_ms: int):
        vad = settings["vad"]
        self.threshold = vad["threshold"]
        self.pause = round(rate * vad["min_silence_ms"] / 1000)
        self.padding = round(rate * vad["speech_pad_ms"] / 1000)
        self.maximum = round(rate * settings["max_utt_sec"])
        self.minimum = round(rate * minimum_ms / 1000)
        self.start = self.end = None
        self.previous = 0

    def feed(self, start: int, end: int, probability: float) -> tuple[int, int] | None:
        if probability >= self.threshold:
            if self.start is None:
                self.start = max(self.previous, start - self.padding)
            self.end = end
        if self.start is None:
            return None
        if end - self.end >= self.pause:
            return self.finish(min(end, self.end + self.padding, self.start + self.maximum))
        if end - self.start >= self.maximum:
            return self.finish(min(self.end + self.padding, self.start + self.maximum))
        return None

    def finish(self, end: int | None = None) -> tuple[int, int] | None:
        if self.start is None:
            return None
        start, end = self.start, self.end if end is None else end
        self.start = self.end = None
        self.previous = end
        return (start, end) if end - start >= self.minimum else None


class Silero:
    def __init__(self, chunk: int):
        from faster_whisper.vad import get_vad_model

        self.session = get_vad_model().session
        self.chunk = chunk
        self.hidden = np.zeros((1, 1, 128), dtype=np.float32)
        self.cell = self.hidden.copy()
        self.context = np.zeros(64, dtype=np.float32)

    def __call__(self, samples: np.ndarray) -> float:
        pcm = samples.astype(np.float32) / 32768
        pcm = np.pad(pcm, (0, self.chunk - len(pcm)))
        array = np.concatenate([self.context, pcm])
        output, self.hidden, self.cell = self.session.run(
            None,
            {"input": array[np.newaxis, :], "h": self.hidden, "c": self.cell},
        )
        self.context = pcm[-64:]
        return float(output.item())


@dataclass
class Sentence:
    index: int
    start: int
    end: int
    pcm: np.ndarray
    frames: tuple[Path, ...]
    frame_fps: float
    queued_at: float
    vad_wait_ms: float


def milliseconds(start: float) -> float:
    return round((monotonic() - start) * 1000, 1)


def percentiles(values: list[float]) -> dict:
    return {
        "n": len(values),
        "median_ms": round(float(np.median(values)), 1) if values else None,
        "p90_ms": round(float(np.quantile(values, 0.9)), 1) if values else None,
    }


def metric_summary(rows: list[dict], status: str) -> dict:
    output = {"status": status, "utterances": len(rows), "skipped": sum(row["skipped"] for row in rows)}
    output["skip_rate"] = output["skipped"] / len(rows) if rows else None
    for metric in LATENCY_METRICS:
        output[metric] = percentiles(
            [row["latency_ms"][metric] for row in rows if row["latency_ms"].get(metric) is not None]
        )
    output["stages"] = {
        metric: percentiles([row["stage_ms"][metric] for row in rows if metric in row.get("stage_ms", {})])
        for metric in STAGE_METRICS
    }
    return output


def refine_session_boundary(translator, previous: dict, current: dict, direction: str, run_id: str):
    if not previous.get("multimodal") or not current.get("multimodal") or previous.get("joint_with"):
        return None
    speakers = previous.get("speaker_ids", [])
    if (speakers or current.get("speaker_ids")) and (len(speakers) != 1 or current.get("speaker_ids") != speakers):
        return None
    pair = [{"text": row["multimodal"], "observation": row.get("observation")} for row in (previous, current)]
    log = translator.refine_boundary(
        *pair,
        left_source=previous["text_asr"],
        right_source=current["text_asr"],
        gap_ms=current["start_ms"] - previous["end_ms"],
        direction=direction,
        condition="T+V+A_sep",
        item_id=f"{run_id}:{previous['line_id']}-{current['line_id']}",
    )
    for row, out in zip((previous, current), pair, strict=True):
        if "joint_with" in out:
            row.update(
                multimodal=out["text"],
                joint_with=out["joint_with"],
                before_joint=out["before_joint"],
                changed=out["text"] != row["quick"],
                checks=inspect_text(out["text"], direction, row["observation"]),
            )
    return log


def work(
    queue: Queue,
    run: Path,
    settings: Settings,
    backend: Backend,
    asr,
    mode: str,
    direction: str,
    rate: int,
    clock_zero: float,
    emit: EventSink,
    rows: list[dict],
    on_direction: EventSink | None = None,
    hotwords: tuple[str, ...] = (),
    vision: LiveVisionCoordinator | None = None,
) -> None:
    translator = Translator(settings, backend)
    config = settings.values["realtime"]
    context_settings = settings.values["context"]
    last_row_offset = 0
    incoming = iter(queue.get, None)
    pending = []
    if direction == "auto":
        samples = 0
        interval = round(rate * config["language_probe_sec"])
        last_probe = 0
        detection = None
        for sentence in incoming:
            pending.append(sentence)
            samples += len(sentence.pcm)
            if samples - last_probe >= interval:
                detection = detect_direction(asr, np.concatenate([item.pcm for item in pending]), settings)
                if detection:
                    break
                if samples >= rate * config["language_max_speech_sec"]:
                    raise ValueError(LANGUAGE_UNCERTAIN)
                last_probe = samples
        else:
            if not pending:
                return
            if samples > last_probe:
                detection = detect_direction(asr, np.concatenate([item.pcm for item in pending]), settings)
        if not detection:
            raise ValueError(LANGUAGE_UNCERTAIN)
        direction = detection["direction"]
        if on_direction:
            on_direction(detection)
    language = settings.values["asr"]["lang"][direction]
    session = run / "session"
    is_mock = backend.identity.get("backend") == "mock"
    use_async_asr = not is_mock
    use_parallel_passes = backend.identity.get("backend") == "openai_compat"
    gating_on = (not is_mock) and mode != "compare" and visual_gating_enabled()
    prev_visual_sig = None
    asr_out: Queue = Queue()
    asr_errors: list[Exception] = []
    rows_lock = Lock()

    def recognize_one(
        sentence: Sentence,
    ) -> tuple[Sentence, float, str, int, int, Path, dict, str, dict | None, float] | None:
        queue_wait = milliseconds(sentence.queued_at)
        line = f"L{sentence.index:03}"
        start, end = round(sentence.start * 1000 / rate), round(sentence.end * 1000 / rate)
        wav = session / "audio" / f"{line}.wav"
        write_wav(wav, sentence.pcm, rate)
        asr_start = monotonic()
        if hasattr(asr, "transcribe_sentence"):
            groups = asr.transcribe_sentence(wav, language, beam_size=config["asr_beam_size"])
        else:
            groups = asr.transcribe(wav, language, duration_ms=end - start, offset_ms=start)
        original = "".join(group["text"] for group in groups).strip()
        if not original:
            emit({"type": "no_speech", "line_id": line})
            return None
        quality = asr_confidence(groups)
        revision = None
        if hasattr(asr, "recheck") and getattr(queue, "pending", queue.qsize)() <= config["queue_max"]:
            with rows_lock:
                history = trusted_context(list(rows), start, "end_ms", settings)
            revision = asr.recheck(wav, language, original, quality, history, hotwords)
            if revision and revision["applied"]:
                original = revision["candidate"]
        asr_time = milliseconds(asr_start)
        plain = neutralize(original, settings)
        record = {
            "line_id": line,
            "start_ms": start,
            "end_ms": end,
            "text_asr": original,
            "text_neutral": plain,
            "model_input": plain if mode == "compare" else original,
            "media": {
                "audio": str(wav.relative_to(run)),
                "frames": [str(path.relative_to(run)) for path in sentence.frames],
            },
            "latency_ms": {"asr": round((monotonic() - clock_zero) * 1000 - end, 1)},
            "stage_ms": {
                "vad_wait": sentence.vad_wait_ms,
                "queue_wait": queue_wait,
                "asr_inference": asr_time,
            },
            "asr_warning": quality["warning"],
            "asr_confidence": quality,
            **({"asr_recheck": revision} if revision else {}),
            "skipped": False,
            "changed": False,
            "observation": None,
        }
        emit({**record, "type": "original"})
        return (sentence, queue_wait, line, start, end, wav, record, original, revision, asr_time)

    def asr_producer() -> None:
        try:
            for sentence in chain(pending, incoming):
                item = recognize_one(sentence)
                if item is not None:
                    asr_out.put(item)
        except Exception as error:
            asr_errors.append(error)
        finally:
            asr_out.put(None)

    asr_thread = None
    if use_async_asr:
        asr_thread = Thread(target=asr_producer, name="realtime-asr-stage", daemon=True)
        asr_thread.start()

    def recognized_stream():
        if use_async_asr:
            while True:
                item = asr_out.get()
                if item is None:
                    break
                yield item
            if asr_errors:
                raise asr_errors[0]
        else:
            for sentence in chain(pending, incoming):
                item = recognize_one(sentence)
                if item is not None:
                    yield item

    with (
        (session / "session.jsonl").open("w", encoding="utf-8") as log,
        (run / "predictions.jsonl").open("w", encoding="utf-8") as predictions,
        ThreadPoolExecutor(max_workers=4, thread_name_prefix="realtime-pass") as pool,
    ):
        try:
            for (
                sentence,
                _queue_wait,
                line,
                start,
                end,
                wav,
                record,
                _original,
                _revision,
                _asr_time,
            ) in recognized_stream():

                def latency() -> float:
                    return round((monotonic() - clock_zero) * 1000 - end, 1)

                try:
                    text = record["model_input"]
                    with rows_lock:
                        context = [
                            previous["text_neutral" if mode == "compare" else "text_asr"]
                            for previous in rows
                            if start - previous["end_ms"] <= context_settings["prev_window_ms"]
                        ]
                    turns = context_settings["prev_turns"]
                    context = context[-turns:] if turns else []
                    common = {
                        "item_id": f"{run.name}:{line}",
                        "direction": direction,
                        "mode": mode,
                        "source": text,
                        "context": context,
                    }
                    quick_condition = "T_neutral" if mode == "compare" else "T_asr"
                    pending_total = getattr(queue, "pending", queue.qsize)() + (asr_out.qsize() if use_async_asr else 0)
                    backlog = pending_total > config["queue_max"]
                    run_pass2 = bool(config["two_pass"] and not backlog and sentence.frames)

                    visual_snap = vision.latest_state() if vision is not None else None
                    has_ocr = bool(visual_snap and visual_snap.get("ocr"))
                    extra_note = ""
                    mm_condition = "T+V+A_sep"
                    mm_media: dict = {"audio": wav, "frames": sentence.frames}
                    if run_pass2 and gating_on:
                        use_frames, gate_reason, prev_visual_sig = should_send_visual(
                            sentence.frames,
                            prev_visual_sig,
                            text,
                            mode=mode,
                            has_ocr=has_ocr,
                            enabled=True,
                        )
                        record["visual_gating"] = gate_reason
                        if not use_frames:
                            mm_condition = "T+A"
                            mm_media = {"audio": wav}
                        elif vision is not None:
                            extra_note = vision.context_note()
                            if gate_reason.startswith("deictic:") and sentence.frames:
                                vision.submit_frame(
                                    sentence.frames[-1].read_bytes(),
                                    ts_ms=end,
                                    force_ground=True,
                                    reason=gate_reason,
                                )

                    if visual_snap and (
                        visual_snap.get("objects") or visual_snap.get("ocr") or visual_snap.get("gesture")
                    ):
                        record["visual"] = {
                            "objects": visual_snap["objects"],
                            "ocr": visual_snap["ocr"],
                            "gesture": visual_snap["gesture"],
                            "scene": visual_snap["scene"],
                        }

                    def make_delta_cb(event_type: str, target_line: str):
                        buf: list[str] = []

                        def _cb(token: str) -> None:
                            buf.append(token)
                            emit(
                                {
                                    "type": event_type,
                                    "line_id": target_line,
                                    "delta": token,
                                    "text": "".join(buf),
                                    "start_ms": start,
                                    "end_ms": end,
                                    "text_asr": record["text_asr"],
                                }
                            )

                        return _cb

                    if use_parallel_passes and run_pass2:
                        # Dispatch Pass 1 (fast MT) and Pass 2 (multimodal Omni) CONCURRENTLY!
                        quick_fut: Future = pool.submit(
                            translator.line,
                            **common,
                            condition=quick_condition,
                            media={},
                            on_delta=make_delta_cb("quick_delta", line),
                        )
                        mm_fut: Future = pool.submit(
                            translator.line,
                            **common,
                            condition=mm_condition,
                            media=mm_media,
                            fps=sentence.frame_fps,
                            extra_note=extra_note,
                            on_delta=make_delta_cb("multimodal_delta", line),
                        )
                        quick, calls = quick_fut.result()
                        record["quick"] = quick["text"]
                        record["stage_ms"]["quick_translation"] = calls[-1]["elapsed_ms"]
                        record["latency_ms"]["quick"] = latency()
                        emit({**record, "type": "quick"})

                        full, more = mm_fut.result()
                        calls.extend(more)
                        if len(more) == 2:
                            record["stage_ms"]["observation"] = more[0]["elapsed_ms"]
                        record["stage_ms"]["multimodal_translation"] = more[-1]["elapsed_ms"]
                        record.update(
                            multimodal=full["text"],
                            changed=quick["text"] != full["text"],
                            observation=full["observation"],
                            checks=inspect_text(full["text"], direction, full["observation"]),
                        )
                        record["latency_ms"]["multimodal"] = latency()
                    else:
                        quick_cb = make_delta_cb("quick_delta", line) if use_parallel_passes else None
                        quick, calls = translator.line(**common, condition=quick_condition, media={}, on_delta=quick_cb)
                        record["quick"] = quick["text"]
                        record["stage_ms"]["quick_translation"] = calls[-1]["elapsed_ms"]
                        record["latency_ms"]["quick"] = latency()
                        emit({**record, "type": "quick"})
                        if not run_pass2:
                            record["skipped"] = True
                            record["skip_reason"] = (
                                "backlog" if backlog else ("media_unavailable" if not sentence.frames else "disabled")
                            )
                        else:
                            full, more = translator.line(
                                **common,
                                condition=mm_condition,
                                media=mm_media,
                                fps=sentence.frame_fps,
                                extra_note=extra_note,
                            )
                            calls.extend(more)
                            if len(more) == 2:
                                record["stage_ms"]["observation"] = more[0]["elapsed_ms"]
                            record["stage_ms"]["multimodal_translation"] = more[-1]["elapsed_ms"]
                            record.update(
                                multimodal=full["text"],
                                changed=quick["text"] != full["text"],
                                observation=full["observation"],
                                checks=inspect_text(full["text"], direction, full["observation"]),
                            )
                            record["latency_ms"]["multimodal"] = latency()
                    if rows and mode != "compare" and not backlog:
                        joint = refine_session_boundary(translator, rows[-1], record, direction, run.name)
                        if joint:
                            calls.extend(joint)
                        if record.get("joint_with"):
                            log.seek(last_row_offset)
                            log.truncate()
                            log.write(json.dumps(rows[-1], ensure_ascii=False) + "\n")
                            emit({**rows[-1], "type": "revised_sentence"})
                    for call in calls:
                        predictions.write(
                            json.dumps({**call, "line_id": line, "run_id": run.name}, ensure_ascii=False) + "\n"
                        )
                    predictions.flush()
                    with rows_lock:
                        rows.append(record)
                    last_row_offset = log.tell()
                    log.write(json.dumps(record, ensure_ascii=False) + "\n")
                    log.flush()
                    emit({**record, "type": "sentence"})
                except Exception as error:
                    emit({"type": "sentence_error", "line_id": line, "message": str(error)})
                    raise
        finally:
            if asr_thread is not None:
                asr_thread.join(timeout=10)


def file_sim(
    settings: Settings,
    source: Path,
    direction: str,
    mode: str,
    backend_name: str,
    emit: EventSink,
    *,
    run: Path | None = None,
    engine: Backend | None = None,
    asr=None,
    wait_for_player: Callable[[], None] | None = None,
    source_kind: str | None = None,
    hotwords: tuple[str, ...] = (),
) -> Path:
    config = settings.values["realtime"]
    rate, frame_fps = config["sr"], config["frame_fps"]
    chunk = config["vad"]["chunk_samples"]

    def prepare_video(out: Path, manifest: dict):
        info = prepare(source, out / "media", settings, max_seconds=settings.values["demo"]["live_max_sec"])
        manifest["media"] = info
        data, actual_rate = read_wav(out / "media/audio.wav")
        if actual_rate != rate:
            raise ValueError("实时音频与 VAD 的采样率必须一致。")
        data = data[: round(info["duration_ms"] * rate / 1000)]
        ffmpeg(
            settings,
            [
                "-i",
                str(out / "media/silent.mp4"),
                "-vf",
                f"fps={frame_fps}," + scale_filter(config["frame_max_side_px"]),
                "-q:v",
                "4",
                str(out / "session/frames/%05d.jpg"),
            ],
        )
        paths = sorted((out / "session/frames").glob("*.jpg"))

        def feed(zero):
            frame_index = 0
            for start in range(0, len(data), chunk):
                audio = data[start : start + chunk]
                end = start + len(audio)
                sleep(max(0, zero + end / rate - monotonic()))
                frames = []
                while frame_index < len(paths) and (time := round(frame_index * rate / frame_fps)) <= end:
                    frames.append((time, paths[frame_index]))
                    frame_index += 1
                yield audio, frames

        return feed

    identity = {"input_name": source.name, "input_sha256": file_hash(source), "source_kind": source_kind}
    return run_session(
        settings,
        direction,
        mode,
        backend_name,
        emit,
        prepare_video,
        identity,
        run=run,
        engine=engine,
        asr=asr,
        wait_for_player=wait_for_player,
        hotwords=hotwords,
    )


Feed = Callable[[float], Iterator[tuple[np.ndarray, list[tuple[int, Path]]]]]


def run_session(
    settings: Settings,
    direction: str,
    mode: str,
    backend_name: str,
    emit: EventSink,
    prepare_input: Callable[[Path, dict], Feed],
    identity: dict,
    *,
    run: Path | None = None,
    engine: Backend | None = None,
    asr=None,
    wait_for_player: Callable[[], None] | None = None,
    hotwords: tuple[str, ...] = (),
) -> Path:
    import copy

    out = run or new_run(settings, "session")
    session = out / "session"
    frames = session / "frames"
    frames.mkdir(parents=True, exist_ok=True)
    manifest = base_manifest(settings, out)
    manifest.update(
        kind="realtime",
        direction=direction,
        prompt_mode=mode,
        **identity,
        conditions=["T_neutral" if mode == "compare" else "T_asr", "T+V+A_sep"],
        asr_hotwords=hotwords,
        glossary=settings.glossary,
    )
    write_json(out / "manifest.json", manifest)
    rows: list[dict] = []
    config = settings.values["realtime"]
    queue = SentenceQueue()
    errors: list[Exception] = []
    failure = None
    startup = {}

    def publish(event: dict) -> None:
        emit(copy.deepcopy(event))

    try:
        if (direction != "auto" and direction not in settings.values["asr"]["lang"]) or mode not in settings.values[
            "prompt_modes"
        ]["available"]:
            raise ValueError("翻译方向或提示词模式无效。")
        emit({"type": "status", "message": "正在准备媒体和本地模型"})
        started = monotonic()
        feed = prepare_input(out, manifest)
        startup["media"] = milliseconds(started)
        engine = engine or make_backend(settings, backend_name)
        asr = asr or make_asr(settings, backend_name)
        webcam = identity.get("source_kind") == "webcam"

        def on_direction(detection: dict) -> None:
            manifest.update(direction=detection["direction"], language_detection=detection)
            publish({"type": "language", **detection})

        if direction == "auto" and not webcam:
            publish({"type": "status", "message": "正在识别源语言"})
            started = monotonic()
            detection = detect_direction(asr, out / "media/audio.wav", settings)
            startup["language_probe"] = milliseconds(started)
            if not detection:
                raise ValueError(LANGUAGE_UNCERTAIN)
            direction = detection["direction"]
            on_direction(detection)
        if hasattr(asr, "warm"):
            publish({"type": "progress", "message": "正在预热语音识别模型"})
            started = monotonic()
            asr.warm(settings.values["asr"]["lang"].get(direction, "ja"))
            startup["asr_warmup"] = milliseconds(started)
        if hasattr(engine, "warm"):
            publish({"type": "progress", "message": "正在加载翻译模型，首次运行可能较久"})
            started = monotonic()
            engine.warm()
            startup["translation_warmup"] = milliseconds(started)
        manifest.update(
            model=engine.identity,
            asr={
                "model": asr.model_id,
                "revision": asr.revision,
                "device": getattr(asr, "device", None),
                "compute_type": getattr(asr, "compute_type", None),
            },
        )
        write_json(out / "manifest.json", manifest)
        rate = config["sr"]
        frame_fps = config["frame_fps"]
        chunk = config["vad"]["chunk_samples"]
        if backend_name == "mock":

            def probability(samples: np.ndarray) -> float:
                return float(bool(samples.size and np.max(np.abs(samples.astype(np.int32))) > 500))
        else:
            probability = Silero(chunk)
        ring = Ring(round(rate * config["ring_buffer_sec"]))
        detector = SilenceDetector(rate, config, settings.values["segment"]["min_dur_ms"])
        index = 0
        vision: LiveVisionCoordinator | None = None
        if backend_name != "mock" and mode != "compare":
            vision = LiveVisionCoordinator(
                settings,
                engine,
                publish,
                vision_log=session / "vision.jsonl",
            )
            vision.start()
        publish(
            {
                "type": "ready",
                "run_id": out.name,
                "mock": backend_name == "mock",
                "webcam": webcam,
            }
        )
        if wait_for_player:
            wait_for_player()
        zero = monotonic()

        def process() -> None:
            try:
                work(
                    queue,
                    out,
                    settings,
                    engine,
                    asr,
                    mode,
                    direction,
                    rate,
                    zero,
                    publish,
                    rows,
                    on_direction,
                    hotwords,
                    vision=vision,
                )
            except Exception as error:
                errors.append(error)

        worker = Thread(target=process, name="sentence-translator")
        worker.start()

        def submit(bounds: tuple[int, int] | None) -> None:
            nonlocal index
            if bounds:
                start, end = bounds
                paths = ring.images(start - round(config["pre_context_sec"] * rate), end, config["max_frames"])
                pcm = ring.audio(start, end)
                index += 1
                queue.put(
                    Sentence(
                        index, start, end, pcm, paths, frame_fps, monotonic(), round((ring.end - end) * 1000 / rate, 1)
                    )
                )

        try:
            for audio, new_frames in feed(zero):
                if errors:
                    raise errors[0]
                start = ring.end
                ring.frames.extend(new_frames)
                ring.append(audio)
                if vision is not None and new_frames:
                    latest_ts, latest_path = new_frames[-1]
                    if latest_path.is_file():
                        rms = float(np.sqrt(np.mean((audio.astype(np.float32) / 32768.0) ** 2))) if audio.size else 0.0
                        vision.submit_frame(
                            latest_path.read_bytes(),
                            ts_ms=round(latest_ts * 1000 / rate),
                            audio_rms=rms,
                        )
                submit(detector.feed(start, ring.end, probability(audio)))
            submit(detector.finish())
            publish({"type": "progress", "message": "正在完成剩余字幕", "stage": "remaining", "total": index})
        finally:
            queue.put(None)
            worker.join()
            if vision is not None:
                vision.close()
        if errors:
            raise errors[0]
        publish({"type": "progress", "message": "正在导出字幕"})
        manifest["status"] = "complete"
    except Exception as error:
        manifest.update(status="failed", error=str(error))
        failure = error
    finally:
        summary = metric_summary(rows, manifest["status"])
        manifest.update(ended_at=now(), summary=summary, startup_ms=startup, line_count=len(rows))
        write_json(out / "manifest.json", manifest)
        with (session / "latency_summary.csv").open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["metric", "n", "median_ms", "p90_ms", "skip_rate"])
            metrics = {kind: summary[kind] for kind in LATENCY_METRICS}
            metrics.update((f"stage_{name}", values) for name, values in summary["stages"].items())
            for kind, values in metrics.items():
                writer.writerow([kind, values["n"], values["median_ms"], values["p90_ms"], summary["skip_rate"]])
            for name, duration in startup.items():
                writer.writerow([f"startup_{name}", 1, duration, duration, ""])
        subtitles = [
            {
                "utterance": {"t_start_abs_ms": row["start_ms"], "t_end_abs_ms": row["end_ms"]},
                "text": {"text_asr": row["text_asr"]},
                "outputs": {
                    "final": {"text": row.get("multimodal", row["quick"])},
                    "quick": {"text": row["quick"]},
                },
            }
            for row in rows
        ]
        write_text(session / "subtitles.srt", subtitle(subtitles, "final"))
        write_text(session / "subtitles_quick.srt", subtitle(subtitles, "quick"))
        if failure:
            emit({"type": "error", "message": str(failure), "run_id": out.name})
        else:
            emit({"type": "done", "summary": summary, "run_id": out.name})
    if failure:
        raise failure
    return out


def fast_file_run(
    settings: Settings,
    source: Path,
    direction: str,
    mode: str,
    backend_name: str,
    emit: EventSink,
    *,
    run: Path | None = None,
    engine: Backend | None = None,
    asr=None,
    source_kind: str | None = None,
    hotwords: tuple[str, ...] = (),
    for_dub: bool = False,
) -> Path:
    """Full-speed uploaded video translation: zero 1x playback sleep, batched vLLM-Omni, zero duplicate dubbing ASR/LLM."""
    from cjvmt import qwen_asr

    out = run or new_run(settings, "fast")
    session = out / "session"
    frames_dir = session / "frames"
    audio_dir = session / "audio"
    frames_dir.mkdir(parents=True, exist_ok=True)
    audio_dir.mkdir(parents=True, exist_ok=True)
    manifest = base_manifest(settings, out)
    manifest.update(
        kind="realtime",
        direction=direction,
        prompt_mode=mode,
        input_name=source.name,
        input_sha256=file_hash(source),
        source_kind=source_kind or "uploaded",
        conditions=["T_neutral" if mode == "compare" else "T_asr", "T+V+A_sep"],
        asr_hotwords=hotwords,
        glossary=settings.glossary,
        segmented_for_dub=True,
    )
    write_json(out / "manifest.json", manifest)
    rows: list[dict] = []
    config = settings.values["realtime"]
    startup: dict[str, float] = {}
    failure = None
    try:
        emit({"type": "progress", "message": "正在提取视频音轨与画面帧"})
        t0 = monotonic()
        info = prepare(source, out / "media", settings, max_seconds=settings.values["demo"]["live_max_sec"])
        manifest["media"] = info
        frame_fps = config["frame_fps"]
        ffmpeg(
            settings,
            [
                "-i",
                str(out / "media/silent.mp4"),
                "-vf",
                f"fps={frame_fps}," + scale_filter(config["frame_max_side_px"]),
                "-q:v",
                "4",
                str(frames_dir / "%05d.jpg"),
            ],
        )
        all_frames = sorted(frames_dir.glob("*.jpg"))
        startup["media"] = milliseconds(t0)

        engine = engine or make_backend(settings, backend_name)
        asr = asr or make_asr(settings, backend_name)
        if hasattr(engine, "warm"):
            emit({"type": "progress", "message": "正在准备翻译模型"})
            t_warm = monotonic()
            engine.warm()
            startup["translation_warmup"] = milliseconds(t_warm)

        manifest.update(
            model=engine.identity,
            asr={
                "model": getattr(asr, "file_model", None) or asr.model_id,
                "revision": asr.revision,
                "device": getattr(asr, "device", None),
                "compute_type": getattr(asr, "compute_type", None),
            },
        )
        write_json(out / "manifest.json", manifest)

        emit({"type": "progress", "message": "正在高精度识别语音并智能断句"})
        t_asr = monotonic()
        samples, sample_rate = read_wav(out / "media/audio.wav")
        groups, detection = transcribe_recording(
            asr, out / "media/audio.wav", direction, settings, info["duration_ms"], hotwords
        )
        if detection:
            direction = detection["direction"]
            manifest.update(direction=direction, language_detection=detection)
            emit({"type": "language", **detection})
        if getattr(asr, "file_model", None):
            write_jsonl(out / "asr.jsonl", groups)
        sentences = split_sentences(groups, direction, settings, info["duration_ms"])
        if sentences:
            revise_lines(asr, sentences, samples, sample_rate, direction, settings, hotwords)
        if sentences and backend_name != "mock" and not getattr(asr, "file_model", None):
            if qwen_asr.available():
                emit({"type": "progress", "message": "正在逐句复听原声，核对两遍识别的分歧"})
                manifest["asr"]["qwen_recheck"] = qwen_asr.revise(
                    out, sentences, direction, settings, asr, samples, sample_rate
                )
            else:
                manifest["asr"]["qwen_recheck"] = {"status": "unavailable", "total": len(sentences)}
        asr_total_ms = milliseconds(t_asr)

        if sentences:
            translator = Translator(settings, engine)
            per_line_asr_ms = round(asr_total_ms / len(sentences), 1)
            last_row_offset = 0
            quick_jobs, mm_jobs, line_meta = [], [], []
            pre_ms = round(config["pre_context_sec"] * 1000)
            max_frames = config["max_frames"]
            gating_on = backend_name != "mock" and mode != "compare" and visual_gating_enabled()
            prev_visual_sig = None
            gate_reasons: list[str | None] = []
            for line in sentences:
                lid = line["line_id"]
                start_ms, end_ms = line["t_start_abs_ms"], line["t_end_abs_ms"]
                wav = audio_dir / f"{lid}.wav"
                s0 = max(0, round(start_ms * sample_rate / 1000))
                s1 = min(len(samples), max(s0 + 1, round(end_ms * sample_rate / 1000)))
                write_wav(wav, samples[s0:s1], sample_rate)
                selected_frames = [
                    path
                    for idx, path in enumerate(all_frames)
                    if (start_ms - pre_ms) <= round(idx * 1000 / frame_fps) <= end_ms
                ]
                if len(selected_frames) > max_frames:
                    step = np.linspace(0, len(selected_frames) - 1, max_frames, dtype=int)
                    selected_frames = [selected_frames[i] for i in step]
                elif not selected_frames and all_frames:
                    selected_frames = [all_frames[min(len(all_frames) - 1, max(0, round(start_ms * frame_fps / 1000)))]]
                text = line["text_neutral"] if mode == "compare" else line["text_asr"]
                common = {
                    "item_id": f"{out.name}:{lid}",
                    "direction": direction,
                    "mode": mode,
                    "source": text,
                    "context": line["context"],
                }
                quick_jobs.append({**common, "condition": "T_neutral" if mode == "compare" else "T_asr", "media": {}})
                mm_condition = "T+V+A_sep"
                mm_media: dict = {"audio": wav, "frames": tuple(selected_frames)}
                gate_reason = None
                if gating_on:
                    use_frames, gate_reason, prev_visual_sig = should_send_visual(
                        selected_frames,
                        prev_visual_sig,
                        text,
                        mode=mode,
                        enabled=True,
                    )
                    if not use_frames:
                        mm_condition = "T+A"
                        mm_media = {"audio": wav}
                gate_reasons.append(gate_reason)
                mm_jobs.append(
                    {
                        **common,
                        "condition": mm_condition,
                        "media": mm_media,
                        "fps": frame_fps,
                    }
                )
                line_meta.append((line, wav, selected_frames))

            if backend_name == "openai_compat":
                from cjvmt.vision_live import LiveFaceTracker, VisualGrounder

                total_steps = len(sentences) * 2
                completed_steps = 0
                progress_lock = Lock()
                emit(
                    {
                        "type": "progress",
                        "message": "正在双通道并发生成快速译文与音画修订",
                        "completed": 0,
                        "total": total_steps,
                    }
                )
                quick_slots: list[tuple[dict, list[dict]] | None] = [None] * len(sentences)
                mm_slots: list[tuple[dict, list[dict]] | None] = [None] * len(sentences)
                vision_by_line: dict[str, dict] = {}

                def run_quick_one(idx: int) -> None:
                    nonlocal completed_steps
                    res = translator.line(**quick_jobs[idx])
                    quick_slots[idx] = res
                    line, wav, selected_frames = line_meta[idx]
                    with progress_lock:
                        completed_steps += 1
                        done_now = completed_steps
                    emit(
                        {
                            "type": "quick",
                            "line_id": line["line_id"],
                            "start_ms": line["t_start_abs_ms"],
                            "end_ms": line["t_end_abs_ms"],
                            "text_asr": line["text_asr"],
                            **({"speaker_ids": [line["speaker_id"]]} if "speaker_id" in line else {}),
                            "quick": res[0]["text"],
                            "changed": False,
                            "skipped": False,
                        }
                    )
                    emit(
                        {
                            "type": "progress",
                            "message": "正在双通道并发生成快速译文与音画修订",
                            "completed": done_now,
                            "total": total_steps,
                        }
                    )

                def run_mm_one(idx: int) -> None:
                    nonlocal completed_steps
                    res = translator.line(**mm_jobs[idx])
                    mm_slots[idx] = res
                    with progress_lock:
                        completed_steps += 1
                        done_now = completed_steps
                    emit(
                        {
                            "type": "progress",
                            "message": "正在双通道并发生成快速译文与音画修订",
                            "completed": done_now,
                            "total": total_steps,
                        }
                    )

                def run_keyframe_grounding() -> list[dict]:
                    grounder = VisualGrounder(engine)
                    face_tracker = LiveFaceTracker(settings)
                    has_faces = face_tracker.available()
                    if (not grounder.available() and not has_faces) or not all_frames or mode == "compare":
                        return []
                    # Sample up to 4 representative frames for cloud VL object/OCR grounding
                    picks: list[tuple[int, str, Path]] = []
                    step_idx = np.linspace(0, len(line_meta) - 1, min(4, len(line_meta)), dtype=int)
                    for i in dict.fromkeys(int(x) for x in step_idx):
                        line, _, frames = line_meta[i]
                        if frames:
                            picks.append((line["t_start_abs_ms"], line["line_id"], frames[len(frames) // 2]))
                    events_out: list[dict] = []
                    grounded_ts: set[int] = set()
                    try:
                        # 1. Fast CPU face/lip detection across up to 12 evenly spaced video frames (~8 ms/frame, 0 VRAM)
                        face_by_ts: dict[int, list[dict]] = {}
                        if has_faces:
                            face_indices = np.linspace(0, len(all_frames) - 1, min(12, len(all_frames)), dtype=int)
                            for fi in dict.fromkeys(int(x) for x in face_indices):
                                fpath = all_frames[fi]
                                if not fpath.is_file():
                                    continue
                                ts_ms = round(fi * 1000 / frame_fps)
                                detected = face_tracker.detect(fpath, ts_ms=ts_ms, audio_rms=0.05)
                                if detected:
                                    face_by_ts[ts_ms] = detected

                        # 2. Cloud VL object/OCR/gesture grounding merged with nearest CPU face boxes
                        for ts_ms, lid, fpath in picks:
                            if not fpath.is_file():
                                continue
                            info_g = (
                                grounder.ground(fpath.read_bytes())
                                if grounder.available()
                                else {"objects": [], "gesture": "", "ocr": [], "scene": ""}
                            )
                            faces_now = face_tracker.detect(fpath, ts_ms=ts_ms, audio_rms=0.05) if has_faces else []
                            if info_g["objects"] or info_g["ocr"] or info_g["gesture"] or faces_now:
                                snap = {
                                    "ts_ms": ts_ms,
                                    "line_id": lid,
                                    "faces": faces_now,
                                    "objects": info_g["objects"],
                                    "gesture": info_g["gesture"],
                                    "ocr": info_g["ocr"],
                                    "scene": info_g["scene"],
                                    "gating": "fast_keyframe",
                                }
                                vision_by_line[lid] = snap
                                events_out.append(snap)
                                grounded_ts.add(ts_ms)
                                emit({"type": "vision_hud", **snap})

                        # 3. Append additional face-only timeline snapshots for smooth Replay HUD box tracking
                        latest_obj_snap = events_out[-1] if events_out else None
                        for ts_ms, faces in sorted(face_by_ts.items()):
                            if any(abs(ts_ms - gts) < 300 for gts in grounded_ts):
                                continue
                            events_out.append(
                                {
                                    "ts_ms": ts_ms,
                                    "faces": faces,
                                    "objects": latest_obj_snap["objects"] if latest_obj_snap else [],
                                    "gesture": latest_obj_snap["gesture"] if latest_obj_snap else "",
                                    "ocr": latest_obj_snap["ocr"] if latest_obj_snap else [],
                                    "scene": latest_obj_snap["scene"] if latest_obj_snap else "",
                                    "gating": "fast_face_track",
                                }
                            )
                        events_out.sort(key=lambda item: item["ts_ms"])
                    finally:
                        face_tracker.close()
                    return events_out

                workers = max(2, min(6, getattr(engine, "max_workers", 3) * 2))
                with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="fast-dual") as pool:
                    vision_fut = pool.submit(run_keyframe_grounding)
                    quick_futs = [pool.submit(run_quick_one, i) for i in range(len(sentences))]
                    mm_futs = [pool.submit(run_mm_one, i) for i in range(len(sentences))]
                    for fut in quick_futs:
                        fut.result()
                    for fut in mm_futs:
                        fut.result()
                    vision_records = vision_fut.result()
                if vision_records:
                    with (session / "vision.jsonl").open("w", encoding="utf-8") as vstream:
                        for vrec in vision_records:
                            vstream.write(json.dumps(vrec, ensure_ascii=False) + "\n")
                quick_results = [item for item in quick_slots if item is not None]
                mm_results = [item for item in mm_slots if item is not None]
            else:
                emit(
                    {
                        "type": "progress",
                        "message": "正在并发批量生成快速译文",
                        "completed": 0,
                        "total": len(sentences) * 2,
                    }
                )
                quick_results = translator.lines_batch(quick_jobs)
                emit(
                    {
                        "type": "progress",
                        "message": "正在并发批量执行多模态音画修订",
                        "completed": len(sentences),
                        "total": len(sentences) * 2,
                    }
                )
                mm_results = translator.lines_batch(mm_jobs)
                vision_by_line = {}

            with (
                (session / "session.jsonl").open("w", encoding="utf-8") as log,
                (out / "predictions.jsonl").open("w", encoding="utf-8") as predictions,
            ):
                for (line, wav, selected_frames), (quick_out, quick_calls), (mm_out, mm_calls), gate_reason in zip(
                    line_meta, quick_results, mm_results, gate_reasons, strict=True
                ):
                    lid = line["line_id"]
                    start_ms, end_ms = line["t_start_abs_ms"], line["t_end_abs_ms"]
                    quick_ms = quick_calls[-1]["elapsed_ms"]
                    obs_ms = mm_calls[0]["elapsed_ms"] if len(mm_calls) == 2 else None
                    mm_ms = mm_calls[-1]["elapsed_ms"]
                    vinfo = vision_by_line.get(lid)
                    record = {
                        "line_id": lid,
                        "start_ms": start_ms,
                        "end_ms": end_ms,
                        "text_asr": line["text_asr"],
                        "text_neutral": line["text_neutral"],
                        "model_input": line["text_neutral"] if mode == "compare" else line["text_asr"],
                        "media": {
                            "audio": str(wav.relative_to(out)),
                            "frames": [str(path.relative_to(out)) for path in selected_frames],
                        },
                        "latency_ms": {
                            "asr": per_line_asr_ms,
                            "quick": round(per_line_asr_ms + quick_ms, 1),
                            "multimodal": round(per_line_asr_ms + max(quick_ms, (obs_ms or 0) + mm_ms), 1),
                        },
                        "stage_ms": {
                            "vad_wait": 0.0,
                            "queue_wait": 0.0,
                            "asr_inference": per_line_asr_ms,
                            "quick_translation": quick_ms,
                            **({"observation": obs_ms} if obs_ms is not None else {}),
                            "multimodal_translation": mm_ms,
                        },
                        "asr_warning": line["asr_warning"],
                        "asr_confidence": line["asr_confidence"],
                        **({"asr_recheck": line["asr_recheck"]} if "asr_recheck" in line else {}),
                        **({"visual_gating": gate_reason} if gate_reason else {}),
                        **(
                            {
                                "visual": {
                                    "objects": vinfo["objects"],
                                    "ocr": vinfo["ocr"],
                                    "gesture": vinfo["gesture"],
                                    "scene": vinfo["scene"],
                                }
                            }
                            if vinfo
                            else {}
                        ),
                        "quick": quick_out["text"],
                        "multimodal": mm_out["text"],
                        "changed": quick_out["text"] != mm_out["text"],
                        "observation": mm_out["observation"],
                        "checks": inspect_text(mm_out["text"], direction, mm_out["observation"]),
                        "skipped": False,
                    }
                    if rows and mode != "compare":
                        joint = refine_session_boundary(translator, rows[-1], record, direction, out.name)
                        if joint:
                            mm_calls.extend(joint)
                        if record.get("joint_with"):
                            log.seek(last_row_offset)
                            log.truncate()
                            log.write(json.dumps(rows[-1], ensure_ascii=False) + "\n")
                            emit({**rows[-1], "type": "revised_sentence"})
                    for call in (*quick_calls, *mm_calls):
                        predictions.write(
                            json.dumps({**call, "line_id": lid, "run_id": out.name}, ensure_ascii=False) + "\n"
                        )
                    last_row_offset = log.tell()
                    rows.append(record)
                    log.write(json.dumps(record, ensure_ascii=False) + "\n")
                    emit({**record, "type": "sentence"})
        emit(
            {
                "type": "progress",
                "message": "正在导出字幕",
                "completed": len(sentences) * 2,
                "total": max(1, len(sentences) * 2),
            }
        )
        manifest["status"] = "complete"
    except Exception as error:
        manifest.update(status="failed", error=str(error))
        failure = error
    finally:
        summary = metric_summary(rows, manifest["status"])
        manifest.update(ended_at=now(), summary=summary, startup_ms=startup, line_count=len(rows))
        write_json(out / "manifest.json", manifest)
        with (session / "latency_summary.csv").open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["metric", "n", "median_ms", "p90_ms", "skip_rate"])
            metrics = {kind: summary[kind] for kind in LATENCY_METRICS}
            metrics.update((f"stage_{name}", values) for name, values in summary["stages"].items())
            for kind, values in metrics.items():
                writer.writerow([kind, values["n"], values["median_ms"], values["p90_ms"], summary["skip_rate"]])
            for name, duration_val in startup.items():
                writer.writerow([f"startup_{name}", 1, duration_val, duration_val, ""])
        subtitles = [
            {
                "utterance": {"t_start_abs_ms": row["start_ms"], "t_end_abs_ms": row["end_ms"]},
                "text": {"text_asr": row["text_asr"]},
                "outputs": {
                    "final": {"text": row.get("multimodal", row["quick"])},
                    "quick": {"text": row["quick"]},
                },
            }
            for row in rows
        ]
        write_text(session / "subtitles.srt", subtitle(subtitles, "final"))
        write_text(session / "subtitles_quick.srt", subtitle(subtitles, "quick"))
        if failure:
            emit({"type": "error", "message": str(failure), "run_id": out.name})
        else:
            emit({"type": "done", "summary": summary, "run_id": out.name})
    if failure:
        raise failure
    return out
