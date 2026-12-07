"""Aliyun Model Studio speech synthesis and per-job temporary voice enrollment."""

import base64
import io
import os
import time
import wave
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import numpy as np

from cjvmt.clip import write_wav
from cjvmt.store import read_json, write_json

CLONE_PROFILES = {"clone", "face_clone"}
CLOUD_PROFILES = {"preset", *CLONE_PROFILES}


def credentials(settings):
    api = settings.values["models"]["api"]
    key = os.getenv("DASHSCOPE_API_KEY") or os.getenv(api["api_key_env"], "")
    url = urlsplit(os.getenv(api["base_url_env"]) or "https://dashscope.aliyuncs.com")
    host = url.hostname or ""
    trusted = host in {"dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com"} or host.endswith(".maas.aliyuncs.com")
    if not key or url.scheme != "https" or not trusted:
        return None
    return f"https://{host}/api/v1/services/audio/tts", key


class BailianTTS:
    def __init__(self, settings, run: Path, *, transport=None):
        auth = credentials(settings)
        if not auth:
            raise ValueError("百炼配音需要配置对应地域的 API Key 和百炼地址。")
        self.url, self.key = auth
        self.options = settings.values["tts"]
        self.model = self.options["cloud_model"]
        self.client = httpx.Client(timeout=90, transport=transport)
        self.voices = {}
        self.journal = run / ".bailian-temporary-voices.json"
        self.ids = list(read_json(self.journal)["voices"]) if self.journal.exists() else []

    def __enter__(self):
        try:
            self.cleanup()
        except Exception:
            self.client.close()
            raise
        return self

    def __exit__(self, *exc):
        try:
            self.cleanup()
        finally:
            self.client.close()

    def post(self, path, model, inputs):
        response = self.client.post(
            f"{self.url}/{path}",
            headers={"Authorization": f"Bearer {self.key}"},
            json={"model": model, "input": inputs},
        )
        try:
            body = response.json()
        except ValueError:
            body = {}
        if not response.is_success or "output" not in body:
            code = body.get("code") or response.status_code
            raise RuntimeError(f"百炼 {path} 调用失败（{code}，request_id={body.get('request_id', '未知')}）。")
        return body["output"]

    def cleanup(self):
        errors = []
        for voice_id in self.ids.copy():
            try:
                self.post("customization", "voice-enrollment", {"action": "delete_voice", "voice_id": voice_id})
            except (httpx.HTTPError, RuntimeError) as error:
                errors.append(str(error))
                continue
            self.ids.remove(voice_id)
            write_json(self.journal, {"voices": self.ids})
        if errors:
            raise RuntimeError(f"百炼临时音色清理失败，可重试本次配音以清理。{errors[0]}")
        self.journal.unlink(missing_ok=True)

    def enroll(self, reference: Path, ref_key: tuple):
        if ref_key in self.voices:
            return self.voices[ref_key]
        data = base64.b64encode(reference.read_bytes()).decode("ascii")
        created = self.post(
            "customization",
            "voice-enrollment",
            {
                "action": "create_voice",
                "target_model": self.model,
                "prefix": "cjvmt",
                "audio": f"data:audio/wav;base64,{data}",
            },
        )
        voice_id = created["voice_id"]
        self.ids.append(voice_id)
        write_json(self.journal, {"voices": self.ids})
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            status = self.post("customization", "voice-enrollment", {"action": "query_voice", "voice_id": voice_id})[
                "status"
            ]
            if status == "OK":
                self.voices[ref_key] = voice_id
                return voice_id
            if status != "DEPLOYING":
                raise RuntimeError(f"百炼未接受这段音色参考（{status}）。")
            time.sleep(1)
        raise TimeoutError("百炼音色创建超时。")

    def synthesize(self, settings, work, lines, log, on_progress=None):
        rate = self.options["sample_rate"]
        if on_progress:
            on_progress(0, len(lines))
        for index, line in enumerate(lines, 1):
            language = line["language"]
            voice = self.options["preset_speakers"][language]
            mode = "preset"
            if settings.dub_voice in CLONE_PROFILES:
                ref = line["reference_info"]
                if line["clone_eligible"]:
                    ref_key = (
                        ("person", ref["person_id"])
                        if "person_id" in ref
                        else (ref["line_id"], ref["start_ms"], ref["end_ms"])
                    )
                    voice = self.enroll(Path(line["reference"]), ref_key)
                    mode = "clone"
                else:
                    mode = "preset_insufficient_reference"
            inputs = {
                "text": line["text"],
                "voice": voice,
                "format": "wav",
                "sample_rate": rate,
                "instruction": line["instruction"],
            }
            if language == "ja":
                inputs["language_hints"] = ["ja"]
            output = self.post("SpeechSynthesizer", self.model, inputs)
            url = output["audio"]["url"]
            parts = urlsplit(url)
            if parts.scheme == "http" and (parts.hostname or "").endswith(".aliyuncs.com"):
                url = parts._replace(scheme="https").geturl()
            if urlsplit(url).scheme != "https":
                raise RuntimeError("百炼返回了无效的音频下载地址。")
            # The signed media URL receives no API key. Its query string must not be logged.
            try:
                audio = self.client.get(url, follow_redirects=True)
                audio.raise_for_status()
            except httpx.HTTPError:
                raise RuntimeError("百炼音频下载失败。") from None
            with wave.open(io.BytesIO(audio.content)) as wav:
                if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, rate):
                    raise ValueError("百炼返回的音频格式与请求不一致。")
                samples = np.frombuffer(wav.readframes(len(audio.content) // 2), dtype="<i2")
            if not samples.any():
                raise ValueError("百炼返回了空音频。")
            write_wav(Path(line["output"]), samples, rate)
            line["voice_mode"] = mode
            if mode != "clone":
                line["preset_speaker"] = voice
            if on_progress:
                on_progress(index, len(lines))
