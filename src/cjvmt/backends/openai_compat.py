"""OpenAI-compatible multimodal streaming backend (Aliyun DashScope Qwen-Omni)."""

from __future__ import annotations

import atexit
import base64
import io
import json
import logging
import os
import random
import subprocess
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from typing import Any, Callable
from urllib.parse import urlparse

import httpx
import numpy as np
from PIL import Image

from cjvmt.backends import Request
from cjvmt.config import Settings
from cjvmt.media import executable

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_TIMEOUT_SEC = 120.0
DEFAULT_MAX_RETRIES = 4
DEFAULT_MAX_WORKERS = 3
DEFAULT_MAX_FRAMES = 12
DEFAULT_MAX_AUDIO_BYTES = 7_000_000  # Raw bytes before base64 (~9.3 MB encoded, under DashScope 10 MB limit)
DEFAULT_JPEG_QUALITY = 80
RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})


def _parse_optional_bool(raw: str | None, default: bool | None) -> bool | None:
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    if value in {"none", "unset", "auto", "default"}:
        return None
    raise ValueError(f"无法解析布尔环境变量值：{raw!r}")


def _parse_int_env(name: str, default: int, *, minimum: int = 1, maximum: int | None = None) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as error:
        raise ValueError(f"环境变量 {name} 必须是整数，当前为 {raw!r}。") from error
    if value < minimum:
        value = minimum
    if maximum is not None and value > maximum:
        value = maximum
    return value


def _parse_float_env(name: str, default: float, *, minimum: float = 1.0) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError as error:
        raise ValueError(f"环境变量 {name} 必须是数字，当前为 {raw!r}。") from error
    return max(minimum, value)


def _is_standard_16k_mono_wav(path: Path) -> bool:
    if path.suffix.lower() != ".wav":
        return False
    try:
        with wave.open(str(path), "rb") as wav:
            return wav.getnchannels() == 1 and wav.getsampwidth() == 2 and wav.getframerate() == 16000
    except (OSError, wave.Error):
        return False


def _run_ffmpeg(args: list[str], timeout: float) -> None:
    command = [executable("ffmpeg"), "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *args]
    try:
        subprocess.run(command, check=True, capture_output=True, timeout=timeout)
    except FileNotFoundError as error:
        raise RuntimeError("找不到 ffmpeg。请安装 FFmpeg 或设置 CJVMT_FFMPEG。") from error
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f"ffmpeg 处理超时（{timeout:g} 秒）。") from error
    except subprocess.CalledProcessError as error:
        message = error.stderr.decode(errors="replace").strip()
        raise RuntimeError(f"ffmpeg 处理失败：{message[-600:]}") from error


def _encode_image_data_uri(image: Image.Image, max_pixels: int, quality: int) -> str:
    rgb = image.convert("RGB")
    width, height = rgb.size
    if width * height > max_pixels > 0:
        scale = (max_pixels / (width * height)) ** 0.5
        new_size = (max(2, int(width * scale) & ~1 or 2), max(2, int(height * scale) & ~1 or 2))
        rgb = rgb.resize(new_size, Image.Resampling.BILINEAR)
    buffer = io.BytesIO()
    rgb.save(buffer, format="JPEG", quality=quality, optimize=True)
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}"


def _sample_indices(total: int, limit: int) -> list[int]:
    if total <= limit:
        return list(range(total))
    return [int(idx) for idx in np.linspace(0, total - 1, limit, dtype=int)]


class OpenAICompatBackend:
    """OpenAI-compatible multimodal backend with SSE streaming and controlled batch concurrency."""

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep_fn=time.sleep,
    ) -> None:
        api_cfg = settings.values.get("models", {}).get("api", {})
        base_url_env = api_cfg.get("base_url_env", "OPENAI_COMPAT_BASE_URL")
        api_key_env = api_cfg.get("api_key_env", "OPENAI_COMPAT_API_KEY")
        model_env = api_cfg.get("model_env", "OPENAI_COMPAT_MODEL")

        self.settings = settings
        self.base_url = (os.getenv(base_url_env) or DEFAULT_BASE_URL).strip().rstrip("/")
        self._api_key = (os.getenv(api_key_env) or "").strip()
        self.model = (os.getenv(model_env) or "").strip()
        self.fast_model = (os.getenv("OPENAI_COMPAT_FAST_MODEL") or "").strip() or None
        self.text_model = (os.getenv("OPENAI_COMPAT_TEXT_MODEL") or "").strip() or None
        self.vision_model = (os.getenv("OPENAI_COMPAT_VISION_MODEL") or "").strip() or None

        if not self._api_key:
            raise ValueError(f"请设置 {api_key_env}（可在 .env 中配置）。")
        if not self.model:
            raise ValueError(f"请设置 {model_env}（可在 .env 中配置）。")

        parsed = urlparse(self.base_url)
        if not parsed.scheme or not parsed.netloc:
            raise ValueError(f"{base_url_env} 格式无效：{self.base_url!r}")

        self.enable_thinking = _parse_optional_bool(os.getenv("OPENAI_COMPAT_ENABLE_THINKING"), default=False)
        self.timeout_sec = _parse_float_env("OPENAI_COMPAT_TIMEOUT", DEFAULT_TIMEOUT_SEC, minimum=5.0)
        self.max_retries = _parse_int_env("OPENAI_COMPAT_MAX_RETRIES", DEFAULT_MAX_RETRIES, minimum=0, maximum=10)
        self.max_workers = _parse_int_env("OPENAI_COMPAT_MAX_WORKERS", DEFAULT_MAX_WORKERS, minimum=1, maximum=8)
        self.max_frames = _parse_int_env("OPENAI_COMPAT_MAX_FRAMES", DEFAULT_MAX_FRAMES, minimum=1, maximum=32)
        self.max_audio_bytes = _parse_int_env("OPENAI_COMPAT_MAX_AUDIO_BYTES", DEFAULT_MAX_AUDIO_BYTES, minimum=64_000)
        self.jpeg_quality = _parse_int_env("OPENAI_COMPAT_JPEG_QUALITY", DEFAULT_JPEG_QUALITY, minimum=30, maximum=95)
        self.decode_timeout_s = float(settings.values.get("clip", {}).get("decode_timeout_s", 120))
        self._transport = transport
        self._sleep = sleep_fn
        self._client_lock = Lock()
        self._client: httpx.Client | None = None

        # Stable cache identity: deliberately excludes API keys and ephemeral runtime settings.
        self.identity = {
            "backend": "openai_compat",
            "model": self.model,
            "base_url_host": parsed.netloc,
            "base_url_path": parsed.path.rstrip("/"),
            "enable_thinking": self.enable_thinking,
            **({"fast_model": self.fast_model} if self.fast_model else {}),
            **({"text_model": self.text_model} if self.text_model else {}),
            **({"vision_model": self.vision_model} if self.vision_model else {}),
        }
        atexit.register(self.close)

    def _endpoint(self) -> str:
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        return f"{self.base_url}/chat/completions"

    def _get_client(self) -> httpx.Client:
        with self._client_lock:
            if self._client is None or self._client.is_closed:
                kwargs: dict[str, Any] = {
                    "timeout": httpx.Timeout(connect=15.0, read=self.timeout_sec, write=60.0, pool=15.0),
                    "limits": httpx.Limits(
                        max_connections=max(8, self.max_workers * 2),
                        max_keepalive_connections=max(4, self.max_workers),
                    ),
                }
                if self._transport is not None:
                    kwargs["transport"] = self._transport
                self._client = httpx.Client(**kwargs)
            return self._client

    def close(self) -> None:
        with self._client_lock:
            client = self._client
            self._client = None
        if client is not None and not client.is_closed:
            client.close()

    def _extract_visual_uris(self, request: Request) -> list[str]:
        uris: list[str] = []
        if request.video is not None:
            video = Path(request.video)
            with TemporaryDirectory(prefix="cjvmt-frames-") as tmp:
                pattern = str(Path(tmp) / "%05d.jpg")
                _run_ffmpeg(
                    ["-i", str(video), "-an", "-vf", f"fps={request.fps:g}", "-q:v", "4", pattern],
                    self.decode_timeout_s,
                )
                frame_paths = sorted(Path(tmp).glob("*.jpg"))
                if not frame_paths:
                    first = Path(tmp) / "00001.jpg"
                    _run_ffmpeg(
                        ["-i", str(video), "-an", "-frames:v", "1", "-q:v", "4", str(first)],
                        self.decode_timeout_s,
                    )
                    frame_paths = [first] if first.is_file() else []
                selected = [frame_paths[i] for i in _sample_indices(len(frame_paths), self.max_frames)]
                for path in selected:
                    with Image.open(path) as img:
                        uris.append(_encode_image_data_uri(img, request.max_pixels, self.jpeg_quality))
        elif request.frames:
            frame_paths = [Path(p) for p in request.frames]
            selected = [frame_paths[i] for i in _sample_indices(len(frame_paths), self.max_frames)]
            for path in selected:
                with Image.open(path) as img:
                    uris.append(_encode_image_data_uri(img, request.max_pixels, self.jpeg_quality))
        return uris

    def _extract_audio_block(self, audio_path: Path) -> dict[str, Any]:
        raw_bytes: bytes | None = None
        audio_format = "wav"
        mime = "audio/wav"

        if _is_standard_16k_mono_wav(audio_path):
            candidate = audio_path.read_bytes()
            if len(candidate) <= self.max_audio_bytes:
                raw_bytes = candidate

        if raw_bytes is None:
            with TemporaryDirectory(prefix="cjvmt-audio-") as tmp:
                wav_out = Path(tmp) / "audio.wav"
                _run_ffmpeg(
                    ["-i", str(audio_path), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav_out)],
                    self.decode_timeout_s,
                )
                wav_bytes = wav_out.read_bytes()
                if len(wav_bytes) <= self.max_audio_bytes:
                    raw_bytes = wav_bytes
                else:
                    # Compress to mono MP3 (64k -> 32k@12kHz fallback) to stay safely under DashScope payload limit.
                    for sample_rate, bitrate in (("16000", "64k"), ("12000", "32k"), ("8000", "24k")):
                        mp3_out = Path(tmp) / f"audio_{sample_rate}_{bitrate}.mp3"
                        _run_ffmpeg(
                            [
                                "-i",
                                str(wav_out),
                                "-vn",
                                "-ac",
                                "1",
                                "-ar",
                                sample_rate,
                                "-c:a",
                                "libmp3lame",
                                "-b:a",
                                bitrate,
                                str(mp3_out),
                            ],
                            self.decode_timeout_s,
                        )
                        mp3_bytes = mp3_out.read_bytes()
                        raw_bytes = mp3_bytes
                        audio_format = "mp3"
                        mime = "audio/mp3"
                        if len(mp3_bytes) <= self.max_audio_bytes:
                            break
                    if raw_bytes is None or len(raw_bytes) > self.max_audio_bytes:
                        raise RuntimeError(
                            f"音频压缩后仍超过限制（{len(raw_bytes or b'')} > {self.max_audio_bytes} 字节）。"
                        )

        encoded = base64.b64encode(raw_bytes).decode("ascii")
        return {
            "type": "input_audio",
            "input_audio": {
                "data": f"data:{mime};base64,{encoded}",
                "format": audio_format,
            },
        }

    def _select_route(self, request: Request) -> tuple[str, str]:
        is_text_only = (
            request.video is None and not request.frames and request.audio is None and not request.interleaved
        )
        # Keep compare-mode T_neutral baseline strictly on the primary Omni model for apples-to-apples ablation.
        if is_text_only and request.condition != "T_neutral":
            if request.task == "translate" and self.fast_model:
                if self.fast_model.startswith("qwen-mt"):
                    return self.fast_model, "mt"
                return self.fast_model, "chat"
            if self.text_model:
                return self.text_model, "chat"
            if self.fast_model and not self.fast_model.startswith("qwen-mt"):
                return self.fast_model, "chat"
        return self.model, "chat"

    def _build_payload(self, request: Request) -> dict[str, Any]:
        target_model, protocol = self._select_route(request)
        if protocol == "mt":
            lang_map = {"zh2ja": ("Chinese", "Japanese"), "ja2zh": ("Japanese", "Chinese")}
            src_lang, tgt_lang = lang_map.get(request.direction, ("auto", "Chinese"))
            translation_options: dict[str, Any] = {"source_lang": src_lang, "target_lang": tgt_lang}
            matched = self.settings.matched_terms(request.source)
            if matched:
                translation_options["terms"] = [{"source": t["source"], "target": t["target"]} for t in matched]
            streaming = target_model != "qwen-mt-plus"
            return {
                "model": target_model,
                "messages": [{"role": "user", "content": request.source}],
                "translation_options": translation_options,
                "stream": streaming,
                **({"stream_options": {"include_usage": True}} if streaming else {}),
            }

        audio_source = request.audio or (request.video if request.interleaved else None)
        has_visual = request.video is not None or bool(request.frames)
        has_audio = audio_source is not None

        if not has_visual and not has_audio:
            messages: list[dict[str, Any]] = [
                {"role": "system", "content": request.system},
                {"role": "user", "content": request.user},
            ]
        else:
            parts: list[dict[str, Any]] = []
            if has_audio:
                parts.append(self._extract_audio_block(Path(audio_source)))
            if has_visual:
                for uri in self._extract_visual_uris(request):
                    parts.append({"type": "image_url", "image_url": {"url": uri}})
            parts.append({"type": "text", "text": request.user})
            messages = [
                {"role": "system", "content": request.system},
                {"role": "user", "content": parts},
            ]

        payload: dict[str, Any] = {
            "model": target_model,
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
            "temperature": 0.0,
            "max_tokens": int(request.max_tokens),
        }
        if target_model == self.model:
            payload["modalities"] = ["text"]
        if self.enable_thinking is not None:
            payload["enable_thinking"] = self.enable_thinking
        return payload

    def _parse_sse_stream(
        self,
        response: httpx.Response,
        on_delta: Callable[[str], None] | None = None,
    ) -> tuple[str, int | None]:
        parts: list[str] = []
        output_tokens: int | None = None
        for raw_line in response.iter_lines():
            if not raw_line:
                continue
            line = raw_line.strip()
            if not line or line.startswith(":"):
                continue
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data:
                continue
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError as error:
                raise RuntimeError(f"OpenAI 兼容接口返回了无效 SSE JSON：{data[:200]}") from error
            if isinstance(chunk, dict) and "error" in chunk and chunk["error"]:
                err = chunk["error"]
                detail = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                raise RuntimeError(f"OpenAI 兼容接口流式错误：{self._sanitize(detail)}")
            usage = chunk.get("usage")
            if isinstance(usage, dict) and isinstance(usage.get("completion_tokens"), int):
                output_tokens = usage["completion_tokens"]
            choices = chunk.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta")
            if not isinstance(delta, dict):
                delta = choices[0].get("message") if isinstance(choices[0].get("message"), dict) else {}
            # Strictly concatenate delta.content and ignore delta.reasoning_content.
            content = delta.get("content")
            if isinstance(content, str) and content:
                parts.append(content)
                if on_delta is not None:
                    try:
                        on_delta(content)
                    except Exception:
                        pass
        return "".join(parts), output_tokens

    def _sanitize(self, message: str) -> str:
        if self._api_key and self._api_key in message:
            return message.replace(self._api_key, "***")
        return message

    def _retry_delay(self, attempt: int, retry_after: str | None = None) -> float:
        if retry_after:
            try:
                delay = float(retry_after.strip())
                if delay >= 0:
                    return min(delay, 30.0)
            except ValueError:
                pass
        base = min(16.0, 1.0 * (2**attempt))
        return base + random.uniform(0.0, min(0.5, base * 0.25))

    def _stream_payload(
        self,
        payload: dict[str, Any],
        *,
        on_delta: Callable[[str], None] | None = None,
        max_retries: int | None = None,
    ) -> tuple[str, int | None]:
        endpoint = self._endpoint()
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if payload.get("stream", True) else "application/json",
        }
        retries = self.max_retries if max_retries is None else max_retries
        last_error: Exception | None = None
        for attempt in range(retries + 1):
            client = self._get_client()
            try:
                with client.stream("POST", endpoint, headers=headers, json=payload) as response:
                    if response.status_code in RETRYABLE_STATUS_CODES:
                        body = response.read().decode(errors="replace").strip()[:400]
                        if attempt < retries:
                            delay = self._retry_delay(attempt, response.headers.get("Retry-After"))
                            logger.warning(
                                "openai_compat HTTP %s (attempt %d/%d), retrying in %.2fs",
                                response.status_code,
                                attempt + 1,
                                retries + 1,
                                delay,
                            )
                            self._sleep(delay)
                            continue
                        raise RuntimeError(
                            f"OpenAI 兼容接口请求失败（HTTP {response.status_code}）：{self._sanitize(body)}"
                        )
                    if response.status_code >= 400:
                        body = response.read().decode(errors="replace").strip()[:400]
                        raise RuntimeError(
                            f"OpenAI 兼容接口请求失败（HTTP {response.status_code}）：{self._sanitize(body)}"
                        )
                    if not payload.get("stream", True):
                        response.read()
                        body = response.json()
                        choices = body.get("choices") or []
                        text = choices[0].get("message", {}).get("content") if choices else None
                        if not isinstance(text, str) or not text.strip():
                            raise RuntimeError("百炼翻译接口未返回译文。")
                        if on_delta:
                            try:
                                on_delta(text)
                            except Exception:
                                pass
                        return text, (body.get("usage") or {}).get("completion_tokens")
                    return self._parse_sse_stream(response, on_delta=on_delta)
            except (httpx.TimeoutException, httpx.TransportError) as error:
                last_error = error
                if attempt < retries:
                    delay = self._retry_delay(attempt)
                    logger.warning(
                        "openai_compat network error %s (attempt %d/%d), retrying in %.2fs",
                        type(error).__name__,
                        attempt + 1,
                        retries + 1,
                        delay,
                    )
                    self._sleep(delay)
                    continue
                raise RuntimeError(
                    f"OpenAI 兼容接口网络异常（{type(error).__name__}）：{self._sanitize(str(error))}"
                ) from error
        raise RuntimeError(f"OpenAI 兼容接口调用失败：{self._sanitize(str(last_error))}")

    def generate(self, request: Request, *, on_delta: Callable[[str], None] | None = None) -> dict:
        payload = self._build_payload(request)
        text, output_tokens = self._stream_payload(payload, on_delta=on_delta)
        return {
            "text": text,
            "output_tokens": output_tokens,
            "peak_vram_mib": None,
        }

    def generate_vision(
        self,
        image_jpeg: bytes,
        prompt: str,
        *,
        max_tokens: int = 220,
        max_pixels: int = 147_456,
        model: str | None = None,
    ) -> str:
        """Fast single-frame structured vision query (objects/OCR/gesture) using vision_model or primary model."""
        with Image.open(io.BytesIO(image_jpeg)) as img:
            uri = _encode_image_data_uri(img, max_pixels, min(self.jpeg_quality, 75))
        target_model = model or self.vision_model or self.model
        payload: dict[str, Any] = {
            "model": target_model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": uri}},
                        {"type": "text", "text": prompt},
                    ],
                }
            ],
            "stream": True,
            "temperature": 0.0,
            "max_tokens": int(max_tokens),
        }
        if target_model == self.model:
            payload["modalities"] = ["text"]
        if self.enable_thinking is not None:
            payload["enable_thinking"] = self.enable_thinking
        text, _ = self._stream_payload(payload, max_retries=1)
        return text

    def generate_batch(self, requests: list[Request], max_workers: int | None = None) -> list[dict]:
        if not requests:
            return []
        if len(requests) == 1:
            return [self.generate(requests[0])]
        workers = min(len(requests), max(1, max_workers or self.max_workers))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(self.generate, requests))
