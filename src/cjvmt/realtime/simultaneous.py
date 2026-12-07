"""Full-duplex simultaneous interpretation (Doubao-style speak-and-translate-and-speak) via DashScope Realtime WS."""

from __future__ import annotations

import asyncio
import base64
import copy
import csv
import json
import logging
import os
from collections.abc import Callable, Iterator
from pathlib import Path
from queue import Queue
from threading import Event, Thread
from time import monotonic, sleep
from typing import Any

import numpy as np
import websockets

from cjvmt.asr import LANGUAGE_UNCERTAIN, detect_direction, make_asr
from cjvmt.backends import Backend, make_backend
from cjvmt.checks import inspect_text
from cjvmt.clip import read_wav, write_wav
from cjvmt.config import Settings, file_hash
from cjvmt.media import ffmpeg, prepare, scale_filter
from cjvmt.pipeline import subtitle
from cjvmt.realtime import LATENCY_METRICS, EventSink, metric_summary, milliseconds
from cjvmt.segment import neutralize
from cjvmt.store import base_manifest, new_run, now, write_json, write_text
from cjvmt.vision_live import LiveVisionCoordinator, has_deictic_cue

logger = logging.getLogger(__name__)

DEFAULT_REALTIME_WS_URL = "wss://dashscope.aliyuncs.com/api-ws/v1/realtime"
DEFAULT_LIVETRANSLATE_MODEL = "qwen3.8-livetranslate-flash-realtime"
OUTPUT_AUDIO_SR = 24_000
INPUT_AUDIO_SR = 16_000


def livetranslate_available(settings: Settings, backend_name: str) -> bool:
    """True when DashScope API key is configured for full-duplex realtime translation."""
    if backend_name == "mock":
        return False
    api_cfg = settings.values.get("models", {}).get("api", {})
    key_env = api_cfg.get("api_key_env", "OPENAI_COMPAT_API_KEY")
    return bool((os.getenv(key_env) or "").strip())


def _target_lang_for(direction: str) -> str:
    return "ja" if direction == "zh2ja" else "zh"


def _ws_url_and_headers(settings: Settings) -> tuple[str, dict[str, str], str]:
    api_cfg = settings.values.get("models", {}).get("api", {})
    key_env = api_cfg.get("api_key_env", "OPENAI_COMPAT_API_KEY")
    api_key = (os.getenv(key_env) or "").strip()
    if not api_key:
        raise ValueError(f"同声实时传译需要配置 {key_env}。")
    model = (os.getenv("CJVMT_LIVETRANSLATE_MODEL") or DEFAULT_LIVETRANSLATE_MODEL).strip()
    base = (os.getenv("CJVMT_LIVETRANSLATE_URL") or DEFAULT_REALTIME_WS_URL).strip().rstrip("?")
    sep = "&" if "?" in base else "?"
    url = f"{base}{sep}model={model}" if "model=" not in base else base
    return url, {"Authorization": f"Bearer {api_key}"}, model


def _rms(samples: np.ndarray) -> float:
    if samples.size == 0:
        return 0.0
    arr = samples.astype(np.float32) / 32768.0
    return float(np.sqrt(np.mean(arr * arr)))


def _build_session_update(
    target_lang: str,
    *,
    enable_audio: bool = True,
    enable_video: bool = True,
    silence_ms: int = 850,
    voice: str | None = None,
) -> dict[str, Any]:
    out_audio: dict[str, Any] = {"format": {"type": "pcm", "sample_rate": OUTPUT_AUDIO_SR}}
    if voice:
        out_audio["voice"] = voice
    return {
        "event_id": "cjvmt_session_update",
        "type": "session.update",
        "session": {
            "input_modalities": ["audio", "video"] if enable_video else ["audio"],
            "output_modalities": ["text", "audio"] if enable_audio else ["text"],
            "audio": {
                "input": {
                    "format": {"type": "pcm", "sample_rate": INPUT_AUDIO_SR},
                    "turn_detection": {
                        "type": "speaker_detection",
                        "threshold": 0.5,
                        "silence_duration_ms": int(silence_ms),
                    },
                },
                "output": out_audio,
            },
            "translation": {"language": target_lang},
        },
    }


def _pcm16_bytes_to_array(raw: bytes) -> np.ndarray:
    usable = len(raw) - (len(raw) % 2)
    if usable <= 0:
        return np.zeros(0, dtype="<i2")
    return np.frombuffer(raw[:usable], dtype="<i2")


class SimultaneousBridge:
    """Async bridge between local audio/frame feed and DashScope Realtime LiveTranslate WebSocket."""

    def __init__(
        self,
        *,
        url: str,
        headers: dict[str, str],
        direction: str,
        settings: Settings,
        run: Path,
        emit: EventSink,
        rows: list[dict],
        vision: LiveVisionCoordinator | None = None,
        enable_audio: bool = True,
        ws_connect=None,
    ) -> None:
        self.url = url
        self.headers = headers
        self.direction = direction
        self.settings = settings
        self.run = run
        self.emit = emit
        self.rows = rows
        self.vision = vision
        self.enable_audio = enable_audio
        self.ws_connect = ws_connect or websockets.connect
        self.silence_ms = int(os.getenv("CJVMT_SIMUL_SILENCE_MS", "850"))
        self.voice = (os.getenv("CJVMT_LIVETRANSLATE_VOICE") or "").strip() or None
        self.max_reconnects = int(os.getenv("CJVMT_SIMUL_MAX_RECONNECTS", "3"))
        self.reconnect_count = 0

        self._pcm_queue: Queue[tuple[bytes, bytes | None, int] | None] = Queue(maxsize=128)
        self._done = Event()
        self._error: Exception | None = None
        self._session_ready = Event()
        self._dub_chunks: list[bytes] = []
        self._last_jpeg: bytes | None = None
        self._last_ts_ms = 0
        self._line_counter = 0

        # State of currently streaming utterances keyed by response/item ids
        self._active_by_src_item: dict[str, dict[str, Any]] = {}
        self._active_by_resp: dict[str, dict[str, Any]] = {}
        self._current_slot: dict[str, Any] | None = None

    def push(self, pcm_bytes: bytes, jpeg_bytes: bytes | None, ts_ms: int) -> None:
        if jpeg_bytes:
            self._last_jpeg = jpeg_bytes
        self._last_ts_ms = max(self._last_ts_ms, ts_ms)
        self._pcm_queue.put((pcm_bytes, jpeg_bytes, ts_ms))

    def finish_input(self) -> None:
        self._pcm_queue.put(None)

    def _new_slot(
        self,
        *,
        src_item_id: str | None = None,
        start_ms: int | None = None,
        speaker_id: int | None = None,
    ) -> dict[str, Any]:
        self._line_counter += 1
        line_id = f"L{self._line_counter:03}"
        slot = {
            "line_id": line_id,
            "src_item_id": src_item_id,
            "resp_id": None,
            "speaker_id": speaker_id,
            "start_ms": int(start_ms) if start_ms is not None else max(0, self._last_ts_ms - 400),
            "end_ms": None,
            "started_at": monotonic(),
            "first_src_ms": None,
            "first_text_ms": None,
            "first_audio_ms": None,
            "text_asr_parts": [],
            "text_asr_final": None,
            "trans_parts": [],
            "trans_final": None,
            "audio_bytes": 0,
            "committed": False,
            "deictic_triggered": False,
        }
        if src_item_id:
            self._active_by_src_item[src_item_id] = slot
        self._current_slot = slot
        return slot

    def _slot_for_src(self, item_id: str | None) -> dict[str, Any]:
        if item_id and item_id in self._active_by_src_item:
            return self._active_by_src_item[item_id]
        if self._current_slot and not self._current_slot["committed"] and not self._current_slot["src_item_id"]:
            self._current_slot["src_item_id"] = item_id
            if item_id:
                self._active_by_src_item[item_id] = self._current_slot
            return self._current_slot
        return self._new_slot(src_item_id=item_id)

    def _slot_for_resp(self, resp_id: str | None) -> dict[str, Any]:
        if resp_id and resp_id in self._active_by_resp:
            return self._active_by_resp[resp_id]
        if self._current_slot and not self._current_slot["committed"]:
            if resp_id:
                self._current_slot["resp_id"] = resp_id
                self._active_by_resp[resp_id] = self._current_slot
            return self._current_slot
        slot = self._new_slot()
        if resp_id:
            slot["resp_id"] = resp_id
            self._active_by_resp[resp_id] = slot
        return slot

    def _emit_partial(self, slot: dict[str, Any]) -> None:
        src = (slot["text_asr_final"] or "".join(slot["text_asr_parts"])).strip()
        tgt = (slot["trans_final"] or "".join(slot["trans_parts"])).strip()
        if not src and not tgt:
            return
        if src and not slot["deictic_triggered"] and self.vision is not None and self._last_jpeg:
            cue = has_deictic_cue(src)
            if cue:
                slot["deictic_triggered"] = True
                self.vision.submit_frame(
                    self._last_jpeg,
                    ts_ms=self._last_ts_ms,
                    force_ground=True,
                    reason=f"deictic:{cue}",
                )
        self.emit(
            {
                "type": "live_partial",
                "line_id": slot["line_id"],
                "speaker_id": slot["speaker_id"],
                "start_ms": slot["start_ms"],
                "end_ms": slot["end_ms"] or max(slot["start_ms"] + 100, self._last_ts_ms),
                "text_asr": src,
                "quick": tgt,
                "multimodal": tgt,
                "streaming": True,
            }
        )

    def _commit_slot(self, slot: dict[str, Any], log_stream) -> None:
        if slot["committed"]:
            return
        slot["committed"] = True
        src = (slot["text_asr_final"] or "".join(slot["text_asr_parts"])).strip()
        tgt = (slot["trans_final"] or "".join(slot["trans_parts"])).strip()
        if not src and not tgt:
            return
        start_ms = int(slot["start_ms"])
        end_ms = int(slot["end_ms"] or max(start_ms + 300, self._last_ts_ms))
        if end_ms <= start_ms:
            end_ms = start_ms + 300
        plain = neutralize(src, self.settings)
        visual_snap = self.vision.latest_state() if self.vision is not None else None
        first_src = slot["first_src_ms"]
        first_text = slot["first_text_ms"]
        first_audio = slot["first_audio_ms"]
        record: dict[str, Any] = {
            "line_id": slot["line_id"],
            "start_ms": start_ms,
            "end_ms": end_ms,
            "text_asr": src or tgt,
            "text_neutral": plain or tgt,
            "model_input": src or tgt,
            "quick": tgt or src,
            "multimodal": tgt or src,
            "changed": False,
            "skipped": False,
            "simultaneous": True,
            **({"speaker_id": slot["speaker_id"]} if slot["speaker_id"] is not None else {}),
            "observation": None,
            **(
                {
                    "visual": {
                        "objects": visual_snap["objects"],
                        "ocr": visual_snap["ocr"],
                        "gesture": visual_snap["gesture"],
                        "scene": visual_snap["scene"],
                    }
                }
                if visual_snap and (visual_snap["objects"] or visual_snap["ocr"] or visual_snap["gesture"])
                else {}
            ),
            "checks": inspect_text(tgt or src, self.direction, None),
            "media": {"audio": None, "frames": []},
            "latency_ms": {
                "asr": first_src,
                "quick": first_text,
                "multimodal": first_audio if first_audio is not None else first_text,
            },
            "stage_ms": {
                "vad_wait": 0.0,
                "queue_wait": 0.0,
                **({"asr_inference": first_src} if first_src is not None else {}),
                **({"quick_translation": first_text} if first_text is not None else {}),
                **({"multimodal_translation": first_audio} if first_audio is not None else {}),
            },
            "asr_warning": False,
            "asr_confidence": {"warning": False},
        }
        self.rows.append(record)
        log_stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        log_stream.flush()
        self.emit({**record, "type": "sentence"})

    async def _run_async(self, log_stream) -> None:
        connect_kwargs: dict[str, Any] = {
            "additional_headers": self.headers,
            "open_timeout": 15,
            "close_timeout": 5,
            "max_size": 8 * 1024 * 1024,
        }
        # Bypass local HTTP proxy for direct DashScope realtime WebSocket connections
        if "dashscope.aliyuncs.com" in self.url and self.ws_connect is websockets.connect:
            connect_kwargs["proxy"] = None

        input_finished = asyncio.Event()
        pending_item: tuple[bytes, bytes | None, int] | None = None
        last_image_sent = 0.0
        reconnect_attempts = 0

        while True:
            try:
                async with self.ws_connect(self.url, **connect_kwargs) as ws:
                    # Wait for session.created
                    created_raw = await asyncio.wait_for(ws.recv(), timeout=10)
                    created = json.loads(created_raw)
                    if created.get("type") == "error":
                        raise RuntimeError(f"同声传译会话建立失败：{created.get('error')}")

                    cfg = _build_session_update(
                        _target_lang_for(self.direction),
                        enable_audio=self.enable_audio,
                        enable_video=True,
                        silence_ms=self.silence_ms,
                        voice=self.voice,
                    )
                    await ws.send(json.dumps(cfg))
                    ack_raw = await asyncio.wait_for(ws.recv(), timeout=10)
                    ack = json.loads(ack_raw)
                    if ack.get("type") == "error":
                        raise RuntimeError(f"同声传译配置失败：{ack.get('error')}")
                    if reconnect_attempts > 0:
                        self.emit({"type": "status", "message": "同声传译通道已恢复连接"})
                    self._session_ready.set()

                    conn_lost = asyncio.Event()

                    async def sender() -> None:
                        nonlocal last_image_sent, pending_item
                        loop = asyncio.get_running_loop()
                        while not conn_lost.is_set():
                            if pending_item is not None:
                                item = pending_item
                                pending_item = None
                            else:
                                item = await loop.run_in_executor(None, self._pcm_queue.get)
                            if item is None:
                                input_finished.set()
                                break
                            pcm_bytes, jpeg_bytes, _ts_ms = item
                            try:
                                if jpeg_bytes and (monotonic() - last_image_sent >= 0.85):
                                    last_image_sent = monotonic()
                                    await ws.send(
                                        json.dumps(
                                            {
                                                "type": "input_image_buffer.append",
                                                "image": base64.b64encode(jpeg_bytes).decode("ascii"),
                                            }
                                        )
                                    )
                                if pcm_bytes:
                                    # Send in <= 3200 byte (100ms) packets for smooth server VAD
                                    step = 3200
                                    for offset in range(0, len(pcm_bytes), step):
                                        chunk = pcm_bytes[offset : offset + step]
                                        await ws.send(
                                            json.dumps(
                                                {
                                                    "type": "input_audio_buffer.append",
                                                    "audio": base64.b64encode(chunk).decode("ascii"),
                                                }
                                            )
                                        )
                            except (websockets.ConnectionClosed, OSError):
                                pending_item = item
                                conn_lost.set()
                                raise
                        if input_finished.is_set() and not conn_lost.is_set():
                            # Append trailing silence so server VAD flushes the final spoken utterance
                            silence = base64.b64encode(b"\x00" * 3200).decode("ascii")
                            silence_packets = max(6, (self.silence_ms + 300) // 100)
                            for _ in range(silence_packets):
                                await ws.send(json.dumps({"type": "input_audio_buffer.append", "audio": silence}))
                                await asyncio.sleep(0.03)

                    async def receiver() -> None:
                        drain_deadline: float | None = None
                        while True:
                            if input_finished.is_set() and drain_deadline is None:
                                drain_deadline = monotonic() + 4.5
                            timeout = 0.4
                            if drain_deadline is not None:
                                remaining = drain_deadline - monotonic()
                                if remaining <= 0:
                                    break
                                timeout = min(timeout, remaining)
                            try:
                                raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
                            except asyncio.TimeoutError:
                                if drain_deadline is not None and monotonic() >= drain_deadline:
                                    break
                                continue
                            except (websockets.ConnectionClosed, OSError):
                                if not input_finished.is_set():
                                    conn_lost.set()
                                    raise
                                break
                            ev = json.loads(raw)
                            etype = ev.get("type", "")
                            if etype == "error":
                                err = ev.get("error") or {}
                                raise RuntimeError(f"同声传译服务端错误：{err.get('message', err)}")
                            elif etype == "input_audio_buffer.speech_started":
                                self._new_slot(
                                    src_item_id=ev.get("item_id"),
                                    start_ms=ev.get("audio_start_ms"),
                                    speaker_id=ev.get("speaker_id"),
                                )
                            elif etype == "input_audio_buffer.speech_stopped":
                                slot = self._slot_for_src(ev.get("item_id"))
                                if ev.get("audio_end_ms") is not None:
                                    slot["end_ms"] = int(ev["audio_end_ms"])
                            elif etype == "response.created":
                                resp = ev.get("response") or {}
                                self._slot_for_resp(resp.get("id"))
                            elif etype == "conversation.item.input_audio_transcription.delta":
                                slot = self._slot_for_src(ev.get("item_id"))
                                delta = ev.get("delta") or ""
                                if delta:
                                    if slot["first_src_ms"] is None:
                                        slot["first_src_ms"] = milliseconds(slot["started_at"])
                                    slot["text_asr_parts"].append(delta)
                                    self._emit_partial(slot)
                            elif etype == "conversation.item.input_audio_transcription.completed":
                                slot = self._slot_for_src(ev.get("item_id"))
                                transcript = (ev.get("transcript") or "").strip()
                                if transcript:
                                    slot["text_asr_final"] = transcript
                                    if slot["first_src_ms"] is None:
                                        slot["first_src_ms"] = milliseconds(slot["started_at"])
                                    self._emit_partial(slot)
                            elif etype in ("response.audio_transcript.delta", "response.text.delta"):
                                slot = self._slot_for_resp(ev.get("response_id"))
                                delta = ev.get("delta") or ""
                                if delta:
                                    if slot["first_text_ms"] is None:
                                        slot["first_text_ms"] = milliseconds(slot["started_at"])
                                    slot["trans_parts"].append(delta)
                                    self._emit_partial(slot)
                            elif etype in ("response.audio_transcript.done", "response.text.done"):
                                slot = self._slot_for_resp(ev.get("response_id"))
                                text = (ev.get("transcript") or ev.get("text") or "").strip()
                                if text:
                                    slot["trans_final"] = text
                                    if slot["first_text_ms"] is None:
                                        slot["first_text_ms"] = milliseconds(slot["started_at"])
                            elif etype == "response.audio.delta":
                                slot = self._slot_for_resp(ev.get("response_id"))
                                b64 = ev.get("delta") or ""
                                if b64:
                                    if slot["first_audio_ms"] is None:
                                        slot["first_audio_ms"] = milliseconds(slot["started_at"])
                                    raw_pcm = base64.b64decode(b64)
                                    slot["audio_bytes"] += len(raw_pcm)
                                    self._dub_chunks.append(raw_pcm)
                                    self.emit(
                                        {
                                            "type": "live_audio",
                                            "line_id": slot["line_id"],
                                            "sample_rate": OUTPUT_AUDIO_SR,
                                            "pcm_b64": b64,
                                        }
                                    )
                            elif etype == "response.done":
                                resp = ev.get("response") or {}
                                slot = self._slot_for_resp(resp.get("id"))
                                self._commit_slot(slot, log_stream)
                                if input_finished.is_set():
                                    drain_deadline = min(drain_deadline or (monotonic() + 1.0), monotonic() + 1.0)

                        # Commit any remaining partial utterance cleanly
                        if self._current_slot and not self._current_slot["committed"]:
                            self._commit_slot(self._current_slot, log_stream)

                    send_task = asyncio.create_task(sender())
                    recv_task = asyncio.create_task(receiver())
                    done, pending_tasks = await asyncio.wait(
                        {send_task, recv_task}, return_when=asyncio.FIRST_EXCEPTION
                    )
                    for task in pending_tasks:
                        if conn_lost.is_set():
                            task.cancel()
                    if not conn_lost.is_set():
                        await asyncio.gather(*pending_tasks)
                    else:
                        await asyncio.gather(*pending_tasks, return_exceptions=True)
                    for task in done:
                        exc = task.exception()
                        if exc is not None:
                            raise exc
                    break
            except (websockets.ConnectionClosed, OSError, asyncio.TimeoutError) as error:
                if input_finished.is_set():
                    if self._current_slot and not self._current_slot["committed"]:
                        self._commit_slot(self._current_slot, log_stream)
                    break
                if self._current_slot and not self._current_slot["committed"]:
                    self._commit_slot(self._current_slot, log_stream)
                self._active_by_src_item.clear()
                self._active_by_resp.clear()
                self._current_slot = None
                if not self._session_ready.is_set() or reconnect_attempts >= self.max_reconnects:
                    raise RuntimeError(f"同声传译 WebSocket 连接中断：{error}") from error
                reconnect_attempts += 1
                self.reconnect_count = reconnect_attempts
                delay = min(3.0, 0.4 * (2 ** (reconnect_attempts - 1)))
                logger.warning(
                    "Simultaneous WS dropped (%s); reconnecting %d/%d in %.1fs",
                    type(error).__name__,
                    reconnect_attempts,
                    self.max_reconnects,
                    delay,
                )
                self.emit(
                    {
                        "type": "status",
                        "message": f"同声传译通道波动，正在自动重连（{reconnect_attempts}/{self.max_reconnects}）…",
                    }
                )
                await asyncio.sleep(delay)

    def run_in_thread(self, log_stream) -> Thread:
        def target() -> None:
            try:
                asyncio.run(self._run_async(log_stream))
            except Exception as error:
                self._error = error
                self._session_ready.set()
            finally:
                self._done.set()

        thread = Thread(target=target, name="simultaneous-ws-bridge", daemon=True)
        thread.start()
        return thread

    def wait_ready(self, timeout: float = 15.0) -> None:
        self._session_ready.wait(timeout=timeout)
        if self._error is not None:
            raise self._error

    def save_dub_wav(self, destination: Path) -> bool:
        if not self._dub_chunks:
            return False
        raw = b"".join(self._dub_chunks)
        samples = _pcm16_bytes_to_array(raw)
        if samples.size == 0:
            return False
        write_wav(destination, samples, OUTPUT_AUDIO_SR)
        return True

    @property
    def error(self) -> Exception | None:
        return self._error


def run_simultaneous_session(
    settings: Settings,
    direction: str,
    backend_name: str,
    emit: EventSink,
    prepare_input: Callable[[Path, dict], Callable[[float], Iterator[tuple[np.ndarray, list[tuple[int, Path]]]]]],
    identity: dict,
    *,
    run: Path | None = None,
    engine: Backend | None = None,
    asr=None,
    wait_for_player: Callable[[], None] | None = None,
    enable_audio: bool = True,
    enable_vision: bool = True,
    ws_connect=None,
) -> Path:
    """Run a full-duplex simultaneous interpretation session (works for both webcam and video stream)."""
    out = run or new_run(settings, "simul")
    session = out / "session"
    (session / "frames").mkdir(parents=True, exist_ok=True)
    manifest = base_manifest(settings, out)
    manifest.update(
        kind="realtime",
        direction=direction,
        prompt_mode="simultaneous",
        **identity,
        conditions=["simultaneous"],
        glossary=settings.glossary,
    )
    write_json(out / "manifest.json", manifest)
    rows: list[dict] = []
    startup: dict[str, float] = {}
    failure: Exception | None = None
    vision: LiveVisionCoordinator | None = None
    bridge: SimultaneousBridge | None = None

    def publish(event: dict) -> None:
        emit(copy.deepcopy(event))

    try:
        if direction != "auto" and direction not in settings.values["asr"]["lang"]:
            raise ValueError("翻译方向无效。")
        url, headers, live_model = _ws_url_and_headers(settings)
        publish({"type": "status", "message": "正在初始化同声传译通道与视觉识别"})
        t0 = monotonic()
        feed = prepare_input(out, manifest)
        startup["media"] = milliseconds(t0)

        engine = engine or make_backend(settings, backend_name)
        webcam = identity.get("source_kind") == "webcam"

        def on_direction(detection: dict) -> None:
            manifest.update(direction=detection["direction"], language_detection=detection)
            publish({"type": "language", **detection})

        if direction == "auto" and not webcam:
            asr = asr or make_asr(settings, backend_name)
            publish({"type": "status", "message": "正在快速识别源语言"})
            t_lang = monotonic()
            detection = detect_direction(asr, out / "media/audio.wav", settings)
            startup["language_probe"] = milliseconds(t_lang)
            if not detection:
                raise ValueError(LANGUAGE_UNCERTAIN)
            direction = detection["direction"]
            on_direction(detection)

        manifest.update(
            model={
                "backend": "dashscope_realtime",
                "model": live_model,
                "vision_model": getattr(engine, "vision_model", None) or engine.identity.get("model"),
            },
            asr={"model": live_model, "revision": None, "device": "cloud", "compute_type": "realtime_ws"},
        )
        write_json(out / "manifest.json", manifest)

        if enable_vision:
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
                "mock": False,
                "webcam": webcam,
                "simultaneous": True,
            }
        )
        if wait_for_player:
            wait_for_player()

        rate = settings.values["realtime"]["sr"]
        with (session / "session.jsonl").open("w", encoding="utf-8") as log_stream:
            bridge_thread: Thread | None = None

            def start_bridge(resolved_direction: str) -> SimultaneousBridge:
                nonlocal bridge, bridge_thread
                bridge = SimultaneousBridge(
                    url=url,
                    headers=headers,
                    direction=resolved_direction,
                    settings=settings,
                    run=out,
                    emit=publish,
                    rows=rows,
                    vision=vision,
                    enable_audio=enable_audio,
                    ws_connect=ws_connect,
                )
                bridge_thread = bridge.run_in_thread(log_stream)
                bridge.wait_ready(timeout=15.0)
                return bridge

            if direction != "auto":
                start_bridge(direction)

            zero = monotonic()
            total_samples = 0
            pcm_buf: list[np.ndarray] = []
            buf_samples = 0
            auto_probe_pcm: list[np.ndarray] = []
            auto_probe_speech_samples = 0
            pending_jpeg: bytes | None = None
            last_frame_path: Path | None = None

            try:
                for audio, new_frames in feed(zero):
                    if bridge is not None and bridge.error is not None:
                        raise bridge.error
                    total_samples += len(audio)
                    ts_ms = round(total_samples * 1000 / rate)
                    rms_val = _rms(audio)

                    if new_frames:
                        frame_path = new_frames[-1][1]
                        if frame_path != last_frame_path and frame_path.is_file():
                            last_frame_path = frame_path
                            pending_jpeg = frame_path.read_bytes()
                            if vision is not None:
                                vision.submit_frame(pending_jpeg, ts_ms=ts_ms, audio_rms=rms_val)

                    if direction == "auto":
                        auto_probe_pcm.append(audio)
                        if rms_val >= 0.015:
                            auto_probe_speech_samples += len(audio)
                        if auto_probe_speech_samples >= int(rate * 1.1) or total_samples >= int(rate * 3.0):
                            asr = asr or make_asr(settings, backend_name)
                            joined = np.concatenate(auto_probe_pcm)
                            detection = detect_direction(asr, joined, settings)
                            if detection:
                                direction = detection["direction"]
                                on_direction(detection)
                                active_bridge = start_bridge(direction)
                                active_bridge.push(joined.tobytes(), pending_jpeg, ts_ms)
                                pending_jpeg = None
                                auto_probe_pcm.clear()
                            elif total_samples >= int(rate * 6.0):
                                raise ValueError(LANGUAGE_UNCERTAIN)
                        continue

                    pcm_buf.append(audio)
                    buf_samples += len(audio)
                    # Flush every ~96-100ms (1536+ samples at 16kHz) for ultra-low latency
                    if buf_samples >= 1536 or pending_jpeg is not None:
                        joined_bytes = np.concatenate(pcm_buf).tobytes()
                        pcm_buf.clear()
                        buf_samples = 0
                        assert bridge is not None
                        bridge.push(joined_bytes, pending_jpeg, ts_ms)
                        pending_jpeg = None

                # Flush any remaining audio
                if direction == "auto" and auto_probe_pcm:
                    asr = asr or make_asr(settings, backend_name)
                    joined = np.concatenate(auto_probe_pcm)
                    detection = detect_direction(asr, joined, settings)
                    if detection:
                        direction = detection["direction"]
                        on_direction(detection)
                        active_bridge = start_bridge(direction)
                        active_bridge.push(joined.tobytes(), pending_jpeg, round(total_samples * 1000 / rate))
                elif bridge is not None and pcm_buf:
                    bridge.push(np.concatenate(pcm_buf).tobytes(), pending_jpeg, round(total_samples * 1000 / rate))
            finally:
                if bridge is not None:
                    bridge.finish_input()
                if bridge_thread is not None:
                    publish({"type": "progress", "message": "正在完成尾句同声传译"})
                    bridge_thread.join(timeout=12.0)
                if vision is not None:
                    vision.close()

            if bridge is not None and bridge.error is not None:
                raise bridge.error
            if bridge is not None:
                media_dir = out / "media"
                media_dir.mkdir(exist_ok=True)
                dub_wav = media_dir / "live_dub.wav"
                if bridge.save_dub_wav(dub_wav):
                    manifest["live_dub_audio"] = "media/live_dub.wav"
                    source_mp4 = media_dir / "source.mp4"
                    dub_mp4 = media_dir / "live_dub.mp4"
                    if source_mp4.is_file():
                        try:
                            ffmpeg(
                                settings,
                                [
                                    "-i",
                                    str(source_mp4),
                                    "-i",
                                    str(dub_wav),
                                    "-map",
                                    "0:v:0",
                                    "-map",
                                    "1:a:0",
                                    "-c:v",
                                    "copy",
                                    "-c:a",
                                    "aac",
                                    "-b:a",
                                    "128k",
                                    "-movflags",
                                    "+faststart",
                                    str(dub_mp4),
                                ],
                            )
                            manifest["live_dub_video"] = "media/live_dub.mp4"
                        except (RuntimeError, OSError) as mux_err:
                            logger.warning("Failed to mux live_dub.mp4: %s", mux_err)

        publish({"type": "progress", "message": "正在导出字幕与回放"})
        manifest["status"] = "complete"
    except Exception as error:
        manifest.update(status="failed", error=str(error))
        failure = error
    finally:
        if vision is not None:
            vision.close()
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


def simultaneous_file_sim(
    settings: Settings,
    source: Path,
    direction: str,
    backend_name: str,
    emit: EventSink,
    *,
    run: Path | None = None,
    engine: Backend | None = None,
    asr=None,
    wait_for_player: Callable[[], None] | None = None,
    source_kind: str | None = None,
    enable_audio: bool = True,
    enable_vision: bool = True,
    realtime_pace: bool = True,
    ws_connect=None,
) -> Path:
    """Simultaneous interpretation driven by a local video file (1x synced playback or accelerated test)."""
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

        def feed(zero: float):
            frame_index = 0
            for start in range(0, len(data), chunk):
                audio = data[start : start + chunk]
                end = start + len(audio)
                if realtime_pace:
                    sleep(max(0.0, zero + end / rate - monotonic()))
                frames = []
                while frame_index < len(paths) and (ts := round(frame_index * rate / frame_fps)) <= end:
                    frames.append((ts, paths[frame_index]))
                    frame_index += 1
                yield audio, frames

        return feed

    identity = {"input_name": source.name, "input_sha256": file_hash(source), "source_kind": source_kind}
    return run_simultaneous_session(
        settings,
        direction,
        backend_name,
        emit,
        prepare_video,
        identity,
        run=run,
        engine=engine,
        asr=asr,
        wait_for_player=wait_for_player,
        enable_audio=enable_audio,
        enable_vision=enable_vision,
        ws_connect=ws_connect,
    )
