from __future__ import annotations

import os
import re
import unicodedata
from difflib import SequenceMatcher
from logging import getLogger
from pathlib import Path

import numpy as np

from cjvmt.config import Settings
from cjvmt.filetrans import transcribe_file, transcript_groups

LANGUAGE_DIRECTIONS = {"ja": "ja2zh", "zh": "zh2ja"}
LANGUAGE_UNCERTAIN = "未能确认中文或日语。请使用包含清晰人声的片段，或在高级设置中指定语向。"
NUMBER = re.compile(
    r"[0-9]+(?:[.,][0-9]+)*|[〇零一壱壹二弐贰貳两兩三参參叁四肆五伍六陸陆七柒八捌九玖十拾百佰千仟万萬亿億]+"
)
logger = getLogger(__name__)


def comparable_text(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def parse_hotwords(value: str, settings: Settings) -> tuple[str, ...]:
    limit = settings.values["asr"].get("recheck", {}).get("max_hotwords_chars", 160)
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(f"识别热词最多填写 {limit} 个字符。")
    return tuple(dict.fromkeys(word.strip() for word in re.split(r"[,，、;\n；]", value) if word.strip()))


def asr_confidence(groups: list[dict]) -> dict:
    return {
        "logprob": min((g["avg_logprob"] for g in groups if "avg_logprob" in g), default=None),
        "no_speech": max((g.get("no_speech_prob", 0) for g in groups), default=0),
        "warning": any(g.get("hallucination", False) for g in groups),
    }


def trusted_context(lines: list[dict], start_ms: int, end_key: str, settings: Settings) -> list[str]:
    context = settings.values["context"]
    options = settings.values["asr"]
    recheck = options.get("recheck")
    if not recheck:
        return []
    output = []
    for line in reversed(lines):
        if start_ms - line[end_key] > context["prev_window_ms"] or len(output) >= context["prev_turns"]:
            break
        quality = line.get("asr_confidence") or {}
        score = quality.get("logprob")
        if (
            score is not None
            and score >= recheck["trusted_logprob"]
            and not quality.get("warning")
            and quality["no_speech"] < options["halluc_no_speech_prob_max"]
        ):
            output.append(line["text_asr"])
    return output[::-1]


def revise_lines(
    asr,
    lines: list[dict],
    samples: np.ndarray,
    rate: int,
    direction: str,
    settings: Settings,
    hotwords: tuple[str, ...],
) -> None:
    from cjvmt.segment import neutralize

    recheck = getattr(asr, "recheck", None)
    if not recheck or rate != 16000:
        return
    context = settings.values["context"]
    language = settings.values["asr"]["lang"][direction]
    for index, line in enumerate(lines):
        start, end = line["t_start_abs_ms"], line["t_end_abs_ms"]
        previous = lines[max(0, index - context["prev_turns"]) : index]
        line["context"] = [
            row["text_neutral"] for row in previous if start - row["t_end_abs_ms"] <= context["prev_window_ms"]
        ]
        history = trusted_context(lines[:index], start, "t_end_abs_ms", settings)
        audio = samples[round(start * rate / 1000) : round(end * rate / 1000)].astype(np.float32) / 32768
        result = recheck(audio, language, line["text_asr"], line["asr_confidence"], history, hotwords)
        if result:
            line["asr_recheck"] = result
            if result["applied"]:
                line["text_asr"] = result["candidate"]
                line["text_neutral"] = neutralize(result["candidate"], settings)


class MockASR:
    model_id = "mock-asr"
    revision = "1"

    def detect_language(self, audio: Path | np.ndarray) -> tuple[str, float]:
        return "ja", 1.0

    def transcribe(self, audio: Path, language: str, *, duration_ms: int, offset_ms: int = 0) -> list[dict]:
        texts = (
            ("いいよ。", "田中さんも出ます？", "本当？！")
            if language == "ja"
            else ("好啊。", "你明天也去？", "真的吗？！")
        )
        if offset_ms or duration_ms < 3000:
            index = min(len(texts) - 1, offset_ms // 2700)
            intervals = [(0, duration_ms, texts[index])]
        else:
            intervals = [(600, 1900, texts[0]), (3300, 4800, texts[1]), (6000, 7000, texts[2])]
        return [
            {
                "start_ms": start,
                "end_ms": min(end, duration_ms),
                "text": text,
                "words": [{"start_ms": start, "end_ms": min(end, duration_ms), "text": text}],
                "avg_logprob": 0.0,
                "no_speech_prob": 0.0,
                "compression_ratio": 1.0,
                "hallucination": False,
            }
            for start, end, text in intervals
            if start < duration_ms
        ]


class WhisperASR:
    def __init__(self, settings: Settings):
        from faster_whisper import WhisperModel
        from faster_whisper.utils import _MODELS

        self.options = settings.values["asr"]
        self.model_id = _MODELS.get(self.options["model"], self.options["model"])
        self.revision = os.getenv("CJVMT_ASR_REVISION") or self.options.get("revision")
        local = os.getenv("CJVMT_ASR_PATH")
        if local:
            model_path = Path(local).expanduser()
            if not (model_path / "model.bin").is_file():
                raise ValueError("CJVMT_ASR_PATH 必须指向已有的 faster-whisper 权重目录。")
        else:
            from huggingface_hub import snapshot_download

            model_path = Path(snapshot_download(self.model_id, revision=self.revision, local_files_only=True))
            self.revision = model_path.name
        device = os.getenv("CJVMT_ASR_DEVICE", self.options["device"])
        compute = os.getenv("CJVMT_ASR_COMPUTE_TYPE") or ("int8" if device == "cpu" else self.options["compute_type"])
        self.device = device
        self.compute_type = compute
        self.warmed = False
        self.engine = WhisperModel(
            str(model_path), device=device, compute_type=compute, cpu_threads=self.options.get("cpu_threads", 4)
        )

    def warm(self, language: str) -> None:
        if self.warmed or self.device == "cpu":
            return
        audio = (0.05 * np.sin(np.linspace(0, 440 * 2 * np.pi, 16000))).astype(np.float32)
        groups, _ = self.engine.transcribe(
            audio,
            language=language,
            vad_filter=False,
            word_timestamps=True,
            beam_size=self.options["beam_size"],
            max_new_tokens=4,
        )
        list(groups)
        self.warmed = True

    def detect_language(self, audio: Path | np.ndarray) -> tuple[str, float]:
        if isinstance(audio, Path):
            from faster_whisper.audio import decode_audio
            from faster_whisper.vad import collect_chunks, get_speech_timestamps

            samples = decode_audio(str(audio))
            speech = get_speech_timestamps(samples)
            if not speech:
                return "", 0.0
            voiced, _ = collect_chunks(samples, speech)
            samples = np.concatenate(voiced)
        else:
            samples = audio.astype(np.float32) / 32768
        language, confidence, _ = self.engine.detect_language(audio=samples)
        return language, float(confidence)

    def transcribe(self, audio: Path, language: str, *, duration_ms: int, offset_ms: int = 0) -> list[dict]:
        del duration_ms, offset_ms
        return self._transcribe(audio, language, self.options)

    def transcribe_sentence(self, audio: Path, language: str, *, beam_size: int) -> list[dict]:
        return self._transcribe(
            audio,
            language,
            {**self.options, "beam_size": beam_size, "vad_filter": False, "word_timestamps": False, "temperature": 0.0},
        )

    def recheck(
        self,
        audio: Path | np.ndarray,
        language: str,
        original: str,
        quality: dict,
        context: list[str],
        hotwords: tuple[str, ...],
    ) -> dict | None:
        options = self.options.get("recheck")
        if not options or not (context or hotwords):
            return None
        score = quality["logprob"]
        silence = self.options["halluc_no_speech_prob_max"]
        if score is None or (quality["no_speech"] >= silence and score < self.options["halluc_avg_logprob_min"]):
            return None
        a = comparable_text(original)
        missing_terms = tuple(term for term in map(comparable_text, hotwords) if len(term) >= 2 and term not in a)
        if not a or (score >= options["low_logprob"] and not quality["warning"] and not missing_terms):
            return None
        prompt_parts = [*context, "、".join(hotwords) + "。"] if hotwords else context
        prompt = " ".join(prompt_parts)[-options["prompt_chars"] :]
        try:
            groups = self._transcribe(
                audio,
                language,
                {
                    **self.options,
                    "beam_size": options["beam_size"],
                    "vad_filter": False,
                    "word_timestamps": False,
                    "temperature": 0.0,
                },
                hotwords=hotwords,
                initial_prompt=prompt,
            )
        except RuntimeError as error:
            logger.warning("ASR recheck skipped after %s", type(error).__name__)
            return None
        candidate = "".join(group["text"] for group in groups).strip()
        alternative = asr_confidence(groups)
        original_nfkc, candidate_nfkc = (unicodedata.normalize("NFKC", text) for text in (original, candidate))
        b = comparable_text(candidate)
        comparison = SequenceMatcher(None, a, b, autojunk=False)
        similarity = comparison.ratio()
        candidate_score = alternative["logprob"]
        applied = False
        if (
            a != b
            and candidate_score is not None
            and alternative["no_speech"] < silence
            and not alternative["warning"]
            and options["min_coverage"] <= len(b) / len(a) <= 1 / options["min_coverage"]
            and NUMBER.findall(original_nfkc) == NUMBER.findall(candidate_nfkc)
        ):
            applied = similarity >= options["min_similarity"] and candidate_score >= score + options["min_gain"]
        return {
            "applied": applied,
            "original": original,
            "candidate": candidate,
            "initial_logprob": score,
            "candidate_logprob": candidate_score,
            "similarity": round(similarity, 3),
        }

    def score_transcripts(self, samples: np.ndarray, language: str, texts: tuple[str, str]) -> tuple[float, float]:
        """Compare the two spellings on the same audio without a prompt or glossary."""
        from faster_whisper.audio import pad_or_trim
        from faster_whisper.tokenizer import Tokenizer

        engine = self.engine
        tokenizer = Tokenizer(engine.hf_tokenizer, engine.model.is_multilingual, "transcribe", language)
        mel = engine.feature_extractor(samples.astype(np.float32) / 32768)
        frames = min(mel.shape[-1], engine.feature_extractor.nb_max_frames)
        encoded = engine.encode(pad_or_trim(mel, engine.feature_extractor.nb_max_frames))
        scores = []
        for text in texts:
            tokens = tokenizer.encode(text)
            result = engine.model.align(encoded, tokenizer.sot_sequence, [tokens], frames)[0]
            probs = np.asarray(result.text_token_probs, dtype=float)
            if len(probs) != len(tokens) or not len(probs) or not np.all(np.isfinite(probs)):
                raise ValueError("Invalid audio alignment scores")
            # Per-character units avoid rewarding a spelling just for splitting into more tokenizer pieces.
            scores.append(float(np.log(np.clip(probs, 1e-10, 1)).sum() / len(text)))
        return scores[0], scores[1]

    def _transcribe(
        self,
        audio: Path | np.ndarray,
        language: str,
        options: dict,
        *,
        hotwords: tuple[str, ...] = (),
        initial_prompt: str = "",
    ) -> list[dict]:
        keys = ("beam_size", "vad_filter", "word_timestamps", "condition_on_previous_text", "temperature")
        groups, _ = self.engine.transcribe(
            str(audio) if isinstance(audio, Path) else audio,
            language=language,
            hotwords="、".join(hotwords) or None,
            initial_prompt=initial_prompt or None,
            **{key: options[key] for key in keys if key in options},
        )
        rows = []
        for group in groups:
            rows.append(
                {
                    "start_ms": round(group.start * 1000),
                    "end_ms": round(group.end * 1000),
                    "text": group.text.strip(),
                    "words": [
                        {
                            "start_ms": round(word.start * 1000),
                            "end_ms": round(word.end * 1000),
                            "text": word.word,
                            "probability": float(word.probability),
                        }
                        for word in (group.words or ())
                    ],
                    "avg_logprob": float(group.avg_logprob),
                    "no_speech_prob": float(group.no_speech_prob),
                    "compression_ratio": float(group.compression_ratio),
                    "hallucination": group.compression_ratio > self.options["halluc_compression_ratio_max"]
                    or (
                        group.avg_logprob < self.options["halluc_avg_logprob_min"]
                        and group.no_speech_prob > self.options["halluc_no_speech_prob_max"]
                    ),
                }
            )
        return rows


def _normalize_api_language(raw: str | None, text: str = "") -> str:
    code = (raw or "").strip().lower().replace("_", "-")
    if code in {"ja", "jp", "jpn", "japanese"} or code.startswith("ja-"):
        return "ja"
    if code in {"zh", "zho", "cmn", "yue", "wuu", "nan", "hak", "chinese"} or code.startswith("zh-"):
        return "zh"
    if re.search(r"[\u3040-\u30ff]", text):
        return "ja"
    if re.search(r"[\u4e00-\u9fff]", text):
        return "zh"
    return code


def _pcm_to_wav_bytes(samples: np.ndarray, rate: int = 16000) -> bytes:
    import io
    import wave

    if samples.dtype != np.int16:
        pcm = np.clip(np.round(samples * 32767.0), -32768, 32767).astype("<i2")
    else:
        pcm = samples.astype("<i2", copy=False)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(pcm.tobytes())
    return buf.getvalue()


def _approximate_words(text: str, start_ms: int, end_ms: int) -> list[dict]:
    """Split a transcript into punctuation-aware tokens with proportional timestamps for split_sentences()."""
    clean = text.strip()
    if not clean or end_ms <= start_ms:
        return []
    tokens = re.findall(r"[A-Za-z0-9]+(?:['.-][A-Za-z0-9]+)*|[^\s]", clean)
    if not tokens:
        return [{"start_ms": start_ms, "end_ms": end_ms, "text": clean, "probability": 1.0}]
    weights = [max(1, len(tok)) for tok in tokens]
    total = sum(weights)
    span = end_ms - start_ms
    words = []
    acc = 0
    for tok, weight in zip(tokens, weights, strict=True):
        w_start = start_ms + round(span * acc / total)
        acc += weight
        w_end = max(w_start + 1, start_ms + round(span * acc / total))
        words.append({"start_ms": w_start, "end_ms": min(end_ms, w_end), "text": tok, "probability": 1.0})
    return words


def _merge_vad_spans(
    spans: list[tuple[int, int]], *, max_gap_ms: int = 400, max_span_ms: int = 12000
) -> list[tuple[int, int]]:
    if not spans:
        return []
    merged: list[list[int]] = [[spans[0][0], spans[0][1]]]
    for start, end in spans[1:]:
        prev = merged[-1]
        if start - prev[1] <= max_gap_ms and end - prev[0] <= max_span_ms:
            prev[1] = max(prev[1], end)
        else:
            merged.append([start, end])
    return [(s, e) for s, e in merged if e > s]


class CloudQwenASR:
    """Cloud ASR powered by Aliyun DashScope qwen3-asr-flash + lightweight CPU Silero VAD (0 GPU VRAM)."""

    def __init__(self, settings: Settings, *, transport=None, sleep_fn=None):
        import time
        from threading import Lock

        import httpx

        api_cfg = settings.values.get("models", {}).get("api", {})
        base_url_env = api_cfg.get("base_url_env", "OPENAI_COMPAT_BASE_URL")
        api_key_env = api_cfg.get("api_key_env", "OPENAI_COMPAT_API_KEY")
        self.options = settings.values["asr"]
        self.base_url = (
            (os.getenv(base_url_env) or "https://dashscope.aliyuncs.com/compatible-mode/v1").strip().rstrip("/")
        )
        self._api_key = (os.getenv(api_key_env) or "").strip()
        if not self._api_key:
            raise ValueError(f"云端语音识别需要设置 {api_key_env}。")
        self.model_id = (os.getenv("CJVMT_ASR_API_MODEL") or "qwen3-asr-flash").strip()
        self.file_model = os.getenv("CJVMT_ASR_FILE_MODEL", self.options.get("file_model", "")).strip()
        self.revision = None
        self.device = "cloud_api"
        self.compute_type = "api"
        self.timeout_sec = max(10.0, float(os.getenv("CJVMT_ASR_API_TIMEOUT") or "60"))
        self.max_workers = max(1, min(8, int(os.getenv("CJVMT_ASR_API_MAX_WORKERS") or "4")))
        self.max_retries = 3
        self._transport = transport
        self._sleep = sleep_fn or time.sleep
        self._lock = Lock()
        self._client: httpx.Client | None = None

    def _endpoint(self) -> str:
        return self.base_url if self.base_url.endswith("/chat/completions") else f"{self.base_url}/chat/completions"

    def _get_client(self):
        import httpx

        with self._lock:
            if self._client is None or self._client.is_closed:
                kwargs = {
                    "timeout": httpx.Timeout(connect=10.0, read=self.timeout_sec, write=30.0, pool=10.0),
                    "limits": httpx.Limits(max_connections=max(8, self.max_workers * 2)),
                }
                if self._transport is not None:
                    kwargs["transport"] = self._transport
                self._client = httpx.Client(**kwargs)
            return self._client

    def close(self) -> None:
        with self._lock:
            client = self._client
            self._client = None
        if client is not None and not client.is_closed:
            client.close()

    def warm(self, language: str) -> None:
        del language
        try:
            from faster_whisper.vad import get_vad_model

            get_vad_model()
        except Exception:
            pass

    def _sanitize(self, message: str) -> str:
        return message.replace(self._api_key, "***") if self._api_key and self._api_key in message else message

    def _call_asr(self, wav_bytes: bytes, *, language: str | None = None, corpus: str = "") -> tuple[str, str]:
        import base64
        import random

        import httpx

        b64 = base64.b64encode(wav_bytes).decode("ascii")
        asr_options: dict[str, object] = {"enable_itn": True}
        if language:
            asr_options["language"] = language
        payload = {
            "model": self.model_id,
            "messages": [
                {"role": "system", "content": [{"type": "text", "text": corpus}]},
                {
                    "role": "user",
                    "content": [{"type": "input_audio", "input_audio": {"data": f"data:audio/wav;base64,{b64}"}}],
                },
            ],
            "asr_options": asr_options,
            "stream": False,
        }
        headers = {"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"}
        retryable = {408, 429, 500, 502, 503, 504}
        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                response = self._get_client().post(self._endpoint(), headers=headers, json=payload)
                if response.status_code in retryable and attempt < self.max_retries:
                    retry_after = response.headers.get("Retry-After")
                    delay = (
                        float(retry_after)
                        if retry_after and retry_after.replace(".", "", 1).isdigit()
                        else (min(10.0, 0.8 * (2**attempt)) + random.uniform(0, 0.3))
                    )
                    self._sleep(delay)
                    continue
                if response.status_code >= 400:
                    raise RuntimeError(
                        f"云端 ASR 请求失败（HTTP {response.status_code}）：{self._sanitize(response.text[:300])}"
                    )
                data = response.json()
                message = (data.get("choices") or [{}])[0].get("message") or {}
                text = (message.get("content") or "").strip()
                raw_lang = None
                for ann in message.get("annotations") or ():
                    if isinstance(ann, dict) and ann.get("language"):
                        raw_lang = ann["language"]
                        break
                return text, _normalize_api_language(raw_lang, text)
            except (httpx.TimeoutException, httpx.TransportError) as error:
                last_error = error
                if attempt < self.max_retries:
                    self._sleep(min(10.0, 0.8 * (2**attempt)) + random.uniform(0, 0.3))
                    continue
                raise RuntimeError(f"云端 ASR 网络异常：{self._sanitize(str(error))}") from error
        raise RuntimeError(f"云端 ASR 调用失败：{self._sanitize(str(last_error))}")

    def _load_pcm_16k(self, audio: Path | np.ndarray) -> np.ndarray:
        if isinstance(audio, Path):
            from cjvmt.clip import read_wav

            samples, rate = read_wav(audio)
            if rate == 16000:
                return samples
            from faster_whisper.audio import decode_audio

            return np.clip(np.round(decode_audio(str(audio)) * 32767.0), -32768, 32767).astype("<i2")
        if audio.dtype == np.int16:
            return audio
        return np.clip(np.round(audio * 32767.0), -32768, 32767).astype("<i2")

    def detect_language(self, audio: Path | np.ndarray) -> tuple[str, float]:
        from faster_whisper.vad import VadOptions, get_speech_timestamps

        pcm = self._load_pcm_16k(audio)
        if not len(pcm):
            return "", 0.0
        audio_f32 = pcm.astype(np.float32) / 32768.0
        speech = get_speech_timestamps(audio_f32, VadOptions(threshold=0.5, min_silence_duration_ms=300))
        if speech:
            chunks = [pcm[s["start"] : s["end"]] for s in speech]
            voiced = np.concatenate(chunks)[: 16000 * 8]
        else:
            voiced = pcm[: 16000 * 8]
        if len(voiced) < 1600:
            return "", 0.0
        text, lang = self._call_asr(_pcm_to_wav_bytes(voiced, 16000), language=None)
        if lang in LANGUAGE_DIRECTIONS:
            return lang, 0.99
        return (lang, 0.95) if text and lang else ("", 0.0)

    def _transcribe_span(self, pcm: np.ndarray, start_ms: int, end_ms: int, language: str) -> dict | None:
        s0 = max(0, round(start_ms * 16))
        s1 = min(len(pcm), max(s0 + 1, round(end_ms * 16)))
        chunk = pcm[s0:s1]
        if len(chunk) < 1600:
            return None
        text, _ = self._call_asr(_pcm_to_wav_bytes(chunk, 16000), language=language)
        if not text:
            return None
        return {
            "start_ms": start_ms,
            "end_ms": end_ms,
            "text": text,
            "words": _approximate_words(text, start_ms, end_ms),
            "avg_logprob": -0.1,
            "no_speech_prob": 0.0,
            "compression_ratio": 1.0,
            "hallucination": False,
        }

    def transcribe(
        self, audio: Path, language: str, *, duration_ms: int, offset_ms: int = 0, hotwords=()
    ) -> list[dict]:
        if self.file_model:
            result = transcribe_file(
                self._get_client(),
                self.base_url,
                self._api_key,
                self.file_model,
                audio,
                language,
                hotwords=hotwords,
                sleep=self._sleep,
            )
            return transcript_groups(result, duration_ms)
        from concurrent.futures import ThreadPoolExecutor

        from faster_whisper.vad import VadOptions, get_speech_timestamps

        del offset_ms
        pcm = self._load_pcm_16k(audio)
        if not len(pcm):
            return []
        actual_ms = min(duration_ms, round(len(pcm) * 1000 / 16000))
        speech = get_speech_timestamps(
            pcm.astype(np.float32) / 32768.0,
            VadOptions(threshold=0.5, min_silence_duration_ms=450, speech_pad_ms=150, max_speech_duration_s=12.0),
        )
        raw_spans = [(max(0, s["start"] // 16), min(actual_ms, s["end"] // 16)) for s in speech]
        spans = _merge_vad_spans(raw_spans, max_gap_ms=400, max_span_ms=12000)
        if not spans and actual_ms > 0:
            spans = [(0, min(actual_ms, 12000))]
        if len(spans) <= 1:
            rows = [self._transcribe_span(pcm, s, e, language) for s, e in spans]
        else:
            with ThreadPoolExecutor(max_workers=min(self.max_workers, len(spans))) as pool:
                rows = list(pool.map(lambda span: self._transcribe_span(pcm, span[0], span[1], language), spans))
        return [row for row in rows if row is not None]

    def transcribe_sentence(self, audio: Path, language: str, *, beam_size: int = 1) -> list[dict]:
        del beam_size
        pcm = self._load_pcm_16k(audio)
        dur_ms = round(len(pcm) * 1000 / 16000)
        if dur_ms <= 0:
            return []
        row = self._transcribe_span(pcm, 0, dur_ms, language)
        return [row] if row is not None else []


def detect_direction(asr, audio: Path | np.ndarray, settings: Settings) -> dict | None:
    language, confidence = asr.detect_language(audio)
    if language in LANGUAGE_DIRECTIONS and confidence >= settings.values["asr"]["language_min_probability"]:
        return {"direction": LANGUAGE_DIRECTIONS[language], "language": language, "confidence": confidence}
    return None


def transcribe_recording(asr, path, direction, settings, duration_ms, hotwords=()):
    """For full recordings detect direction and transcribe, submitting Filetrans only once."""
    detection = None
    if getattr(asr, "file_model", None):
        language = settings.values["asr"]["lang"].get(direction)
        groups = asr.transcribe(path, language, duration_ms=duration_ms, hotwords=hotwords)
        if direction == "auto":
            # Filetrans does not always supply a language tag. Probe measured speech,
            # including recordings with long leading silence, without running local VAD.
            pcm = asr._load_pcm_16k(path)
            snippets = []
            left = 16000 * 8
            for group in groups:
                part = pcm[group["start_ms"] * 16 : group["end_ms"] * 16][:left]
                if len(part):
                    snippets.append(part)
                    left -= len(part)
                if not left:
                    break
            if not snippets:
                raise ValueError(LANGUAGE_UNCERTAIN)
            _, lang = asr._call_asr(_pcm_to_wav_bytes(np.concatenate(snippets), 16000))
            if lang not in LANGUAGE_DIRECTIONS:
                raise ValueError(LANGUAGE_UNCERTAIN)
            detection = {"direction": LANGUAGE_DIRECTIONS[lang], "language": lang, "model": asr.model_id}
    else:
        if direction == "auto":
            detection = detect_direction(asr, path, settings)
            if not detection:
                raise ValueError(LANGUAGE_UNCERTAIN)
            direction = detection["direction"]
        groups = asr.transcribe(path, settings.values["asr"]["lang"][direction], duration_ms=duration_ms)
    return groups, detection


def uses_cloud_asr(settings: Settings) -> bool:
    backend = os.getenv("CJVMT_ASR_BACKEND") or settings.values["asr"]["backend"]
    return backend.strip() in {"qwen_asr_api", "dashscope_asr", "openai_compat"}


def make_asr(settings: Settings, backend: str) -> MockASR | WhisperASR | CloudQwenASR:
    if backend == "mock":
        return MockASR()
    asr_backend = (os.getenv("CJVMT_ASR_BACKEND") or settings.values["asr"]["backend"]).strip()
    if uses_cloud_asr(settings):
        return CloudQwenASR(settings)
    if asr_backend != "faster-whisper":
        raise ValueError("当前实现支持 faster-whisper 或 qwen_asr_api 语音识别。")
    return WhisperASR(settings)
