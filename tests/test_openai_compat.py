from __future__ import annotations

import base64
import io
import json
import wave
from dataclasses import replace
from pathlib import Path

import httpx
import numpy as np
import pytest
from PIL import Image

from cjvmt.backends import Request, make_backend
from cjvmt.backends.openai_compat import OpenAICompatBackend
from cjvmt.config import Settings
from cjvmt.translate import Translator


def _sse_body(*events: dict | str) -> bytes:
    lines: list[str] = []
    for event in events:
        if isinstance(event, str):
            lines.append(f"data: {event}\n\n")
        else:
            lines.append(f"data: {json.dumps(event, ensure_ascii=False)}\n\n")
    return "".join(lines).encode("utf-8")


def _write_16k_wav(path: Path, duration_sec: float = 0.25) -> Path:
    samples = (1000 * np.sin(np.linspace(0, 2 * np.pi * 440 * duration_sec, int(16000 * duration_sec)))).astype("<i2")
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(samples.tobytes())
    return path


def _write_rgb_image(path: Path, size: tuple[int, int] = (800, 600), color: tuple[int, int, int] = (60, 120, 200)):
    Image.new("RGB", size, color).save(path, format="PNG")
    return path


@pytest.fixture
def compat_env(monkeypatch):
    monkeypatch.setenv("OPENAI_COMPAT_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")
    monkeypatch.setenv("OPENAI_COMPAT_API_KEY", "sk-test-secret-key-999")
    monkeypatch.setenv("OPENAI_COMPAT_MODEL", "qwen3.8-omni-flash")
    monkeypatch.setenv("OPENAI_COMPAT_FAST_MODEL", "")
    monkeypatch.setenv("OPENAI_COMPAT_TEXT_MODEL", "")
    monkeypatch.setenv("OPENAI_COMPAT_ENABLE_THINKING", "")
    monkeypatch.setenv("OPENAI_COMPAT_MAX_FRAMES", "")
    monkeypatch.setenv("OPENAI_COMPAT_MAX_AUDIO_BYTES", "")
    monkeypatch.setenv("OPENAI_COMPAT_MAX_WORKERS", "")


def test_registration_validation_and_identity_never_leaks_key(monkeypatch):
    settings = Settings.load()
    monkeypatch.delenv("OPENAI_COMPAT_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_COMPAT_MODEL", raising=False)
    monkeypatch.delenv("OPENAI_COMPAT_FAST_MODEL", raising=False)
    monkeypatch.delenv("OPENAI_COMPAT_TEXT_MODEL", raising=False)
    with pytest.raises(ValueError, match="OPENAI_COMPAT_API_KEY"):
        make_backend(settings, "openai_compat")

    monkeypatch.setenv("OPENAI_COMPAT_API_KEY", "sk-super-secret-abc")
    with pytest.raises(ValueError, match="OPENAI_COMPAT_MODEL"):
        make_backend(settings, "openai_compat")

    monkeypatch.setenv("OPENAI_COMPAT_MODEL", "qwen3.8-omni-flash")
    backend = make_backend(settings, "openai_compat")
    assert isinstance(backend, OpenAICompatBackend)
    assert backend.identity["backend"] == "openai_compat"
    assert backend.identity["model"] == "qwen3.8-omni-flash"
    assert backend.identity["base_url_host"] == "dashscope.aliyuncs.com"
    assert backend.identity["enable_thinking"] is False
    assert "sk-super-secret-abc" not in json.dumps(backend.identity)


def test_text_only_sse_streaming_and_ignores_reasoning_content(compat_env):
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers["Authorization"]
        captured["body"] = json.loads(request.content.decode("utf-8"))
        body = _sse_body(
            {"choices": [{"delta": {"reasoning_content": "先思考一下语气..."}}]},
            {"choices": [{"delta": {"reasoning_content": "继续推理...", "content": "真的"}}]},
            {"choices": [{"delta": {"content": "假的？"}}]},
            {"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 7}},
            "[DONE]",
        )
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=body)

    backend = OpenAICompatBackend(Settings.load(), transport=httpx.MockTransport(handler))
    req = Request(
        system="你是翻译。",
        user="原文：本当？",
        condition="T_asr",
        direction="ja2zh",
        source="本当？",
        max_tokens=128,
    )
    out = backend.generate(req)
    assert out == {"text": "真的假的？", "output_tokens": 7, "peak_vram_mib": None}
    assert captured["url"] == "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
    assert captured["auth"] == "Bearer sk-test-secret-key-999"
    body = captured["body"]
    assert body["model"] == "qwen3.8-omni-flash"
    assert body["stream"] is True
    assert body["stream_options"] == {"include_usage": True}
    assert body["modalities"] == ["text"]
    assert body["enable_thinking"] is False
    assert body["max_tokens"] == 128
    assert body["messages"] == [
        {"role": "system", "content": "你是翻译。"},
        {"role": "user", "content": "原文：本当？"},
    ]


def test_audio_input_uses_data_uri_and_compresses_oversized_wav(tmp_path: Path, compat_env, monkeypatch):
    wav_path = _write_16k_wav(tmp_path / "sample.wav", duration_sec=0.3)
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        body = _sse_body(
            {"choices": [{"delta": {"content": "好的。"}}]},
            {"choices": [], "usage": {"completion_tokens": 3}},
            "[DONE]",
        )
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=body)

    backend = OpenAICompatBackend(Settings.load(), transport=httpx.MockTransport(handler))
    req = Request(
        system="sys",
        user="usr",
        condition="T+A",
        direction="ja2zh",
        source="いいよ。",
        max_tokens=64,
        audio=wav_path,
    )
    res = backend.generate(req)
    assert res["text"] == "好的。"
    parts = captured[-1]["messages"][1]["content"]
    assert parts[0]["type"] == "input_audio"
    assert parts[0]["input_audio"]["format"] == "wav"
    assert parts[0]["input_audio"]["data"].startswith("data:audio/wav;base64,")
    decoded = base64.b64decode(parts[0]["input_audio"]["data"].split(",", 1)[1])
    assert decoded == wav_path.read_bytes()
    assert parts[-1] == {"type": "text", "text": "usr"}

    # Trigger MP3 compression path when raw WAV exceeds max_audio_bytes.
    monkeypatch.setenv("OPENAI_COMPAT_MAX_AUDIO_BYTES", "64000")
    fake_wav_bytes = b"RIFF" + b"\x00" * 70_000
    fake_mp3_bytes = b"ID3fake-mp3-payload"

    def fake_ffmpeg(args: list[str], timeout: float) -> None:
        out_path = Path(args[-1])
        if out_path.suffix == ".wav":
            out_path.write_bytes(fake_wav_bytes)
        else:
            out_path.write_bytes(fake_mp3_bytes)

    monkeypatch.setattr("cjvmt.backends.openai_compat._run_ffmpeg", fake_ffmpeg)
    backend_small = OpenAICompatBackend(Settings.load(), transport=httpx.MockTransport(handler))
    big_wav = tmp_path / "big.wav"
    big_wav.write_bytes(fake_wav_bytes)
    backend_small.generate(replace(req, audio=big_wav))
    mp3_part = captured[-1]["messages"][1]["content"][0]
    assert mp3_part["input_audio"]["format"] == "mp3"
    assert mp3_part["input_audio"]["data"].startswith("data:audio/mp3;base64,")
    assert base64.b64decode(mp3_part["input_audio"]["data"].split(",", 1)[1]) == fake_mp3_bytes


def test_frames_scaling_capping_and_interleaved_av(tmp_path: Path, compat_env, monkeypatch):
    frames = tuple(_write_rgb_image(tmp_path / f"f{i:02d}.png", size=(800, 600)) for i in range(6))
    monkeypatch.setenv("OPENAI_COMPAT_MAX_FRAMES", "3")
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        body = _sse_body({"choices": [{"delta": {"content": "请看这双筷子。"}}]}, "[DONE]")
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=body)

    backend = OpenAICompatBackend(Settings.load(), transport=httpx.MockTransport(handler))
    req = Request(
        system="sys",
        user="usr",
        condition="T+V+A_sep",
        direction="ja2zh",
        source="このはしを見てください。",
        max_tokens=64,
        frames=frames,
        max_pixels=50176,  # 224*224
    )
    backend.generate(req)
    parts = captured[-1]["messages"][1]["content"]
    img_parts = [p for p in parts if p["type"] == "image_url"]
    assert len(img_parts) == 3
    for part in img_parts:
        url = part["image_url"]["url"]
        assert url.startswith("data:image/jpeg;base64,")
        img = Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1])))
        assert img.width * img.height <= 50176

    # Interleaved video + audio extraction via ffmpeg mock.
    video_path = tmp_path / "clip.mp4"
    video_path.write_bytes(b"fake-mp4")
    wav_fixture = _write_16k_wav(tmp_path / "fixture.wav", duration_sec=0.2)

    def fake_ffmpeg(args: list[str], timeout: float) -> None:
        target = args[-1]
        if target.endswith(".wav"):
            Path(target).write_bytes(wav_fixture.read_bytes())
        elif "%05d.jpg" in target:
            out_dir = Path(target).parent
            for idx in range(1, 5):
                Image.new("RGB", (640, 480), (idx * 40, 20, 100)).save(out_dir / f"{idx:05d}.jpg", format="JPEG")

    monkeypatch.setattr("cjvmt.backends.openai_compat._run_ffmpeg", fake_ffmpeg)
    av_req = Request(
        system="sys",
        user="usr",
        condition="T+V+A",
        direction="ja2zh",
        source="本当？",
        max_tokens=64,
        video=video_path,
        interleaved=True,
        fps=2.0,
        max_pixels=50176,
    )
    backend.generate(av_req)
    av_parts = captured[-1]["messages"][1]["content"]
    assert av_parts[0]["type"] == "input_audio"
    assert av_parts[0]["input_audio"]["data"].startswith("data:audio/wav;base64,")
    assert len([p for p in av_parts if p["type"] == "image_url"]) == 3
    assert av_parts[-1] == {"type": "text", "text": "usr"}


def test_retries_on_429_and_timeout_and_sanitizes_errors(compat_env):
    attempts = {"count": 0}
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            return httpx.Response(429, headers={"Retry-After": "1.5"}, text="rate limited")
        if attempts["count"] == 2:
            raise httpx.ReadTimeout("timed out")
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            content=_sse_body({"choices": [{"delta": {"content": "恢复成功"}}]}, "[DONE]"),
        )

    backend = OpenAICompatBackend(Settings.load(), transport=httpx.MockTransport(handler), sleep_fn=sleeps.append)
    req = Request(system="s", user="u", condition="T_neutral", direction="ja2zh", source="x", max_tokens=32)
    assert backend.generate(req)["text"] == "恢复成功"
    assert attempts["count"] == 3
    assert len(sleeps) == 2 and sleeps[0] == 1.5

    # Fatal 401 should not retry and must not expose API key.
    def unauthorized(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="invalid key sk-test-secret-key-999")

    bad = OpenAICompatBackend(Settings.load(), transport=httpx.MockTransport(unauthorized), sleep_fn=sleeps.append)
    with pytest.raises(RuntimeError) as exc_info:
        bad.generate(req)
    assert "401" in str(exc_info.value)
    assert "sk-test-secret-key-999" not in str(exc_info.value)


def test_generate_batch_preserves_order_and_reopens_after_close(tmp_path: Path, compat_env):
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        body = json.loads(request.content.decode("utf-8"))
        user_text = body["messages"][1]["content"]
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            content=_sse_body(
                {"choices": [{"delta": {"content": f"译:{user_text}"}}]},
                {"choices": [], "usage": {"completion_tokens": 4}},
                "[DONE]",
            ),
        )

    backend = OpenAICompatBackend(Settings.load(), transport=httpx.MockTransport(handler))
    reqs = [
        Request(system="s", user=f"句{i}", condition="T_neutral", direction="ja2zh", source=f"s{i}", max_tokens=32)
        for i in range(5)
    ]
    results = backend.generate_batch(reqs, max_workers=3)
    assert [r["text"] for r in results] == [f"译:句{i}" for i in range(5)]
    assert all(r["peak_vram_mib"] is None and r["output_tokens"] == 4 for r in results)

    # Calling close() (e.g. release_translation in dubbing.py) must allow subsequent requests seamlessly.
    backend.close()
    assert backend.generate(reqs[0])["text"] == "译:句0"

    # Translator.infer_batch uses generate_batch and caches results.
    settings = replace(Settings.load(), root=tmp_path)
    translator = Translator(settings, backend)
    before = calls["count"]
    first = translator.infer_batch([(reqs[0], "item:0"), (reqs[1], "item:1")])
    assert calls["count"] == before + 2
    assert [item["cache_hit"] for item in first] == [False, False]
    second = translator.infer_batch([(reqs[0], "item:0"), (reqs[1], "item:1")])
    assert calls["count"] == before + 2
    assert [item["cache_hit"] for item in second] == [True, True]


def test_fast_slow_model_routing_preserves_compare_baseline(tmp_path: Path, compat_env, monkeypatch):
    from cjvmt.config import parse_glossary

    monkeypatch.setenv("OPENAI_COMPAT_FAST_MODEL", "qwen-mt-flash")
    monkeypatch.setenv("OPENAI_COMPAT_TEXT_MODEL", "qwen-flash")
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen.append(body)
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            content=_sse_body(
                {"choices": [{"delta": {"content": "ok"}}]},
                {"choices": [], "usage": {"completion_tokens": 2}},
                "[DONE]",
            ),
        )

    settings = replace(Settings.load(), glossary=parse_glossary("唐河县 | 唐河県"))
    backend = OpenAICompatBackend(settings, transport=httpx.MockTransport(handler))
    assert backend.identity["fast_model"] == "qwen-mt-flash"
    assert backend.identity["text_model"] == "qwen-flash"

    # 1. T_asr single-line quick translation routes to qwen-mt-flash with translation_options + glossary terms
    backend.generate(
        Request(
            system="sys",
            user="原文：来自唐河县",
            condition="T_asr",
            direction="zh2ja",
            source="来自唐河县",
            max_tokens=64,
            task="translate",
        )
    )
    assert seen[-1]["model"] == "qwen-mt-flash"
    assert seen[-1]["messages"] == [{"role": "user", "content": "来自唐河县"}]
    assert seen[-1]["translation_options"] == {
        "source_lang": "Chinese",
        "target_lang": "Japanese",
        "terms": [{"source": "唐河县", "target": "唐河県"}],
    }
    assert "modalities" not in seen[-1]

    # 2. T_neutral compare baseline stays on primary Omni model for strict apples-to-apples ablation
    backend.generate(
        Request(
            system="sys",
            user="usr",
            condition="T_neutral",
            direction="zh2ja",
            source="你好。",
            max_tokens=64,
            task="translate",
        )
    )
    assert seen[-1]["model"] == "qwen3.8-omni-flash"
    assert seen[-1]["modalities"] == ["text"]

    # 3. Pure-text structured task routes to qwen-flash with full system + user messages
    backend.generate(
        Request(
            system="json editor",
            user='{"a":1}',
            condition="T_asr",
            direction="zh2ja",
            source="你好",
            max_tokens=128,
            task="joint_translation",
        )
    )
    assert seen[-1]["model"] == "qwen-flash"
    assert seen[-1]["messages"][0]["role"] == "system"
    assert "modalities" not in seen[-1]

    # 4. Multimodal request stays on primary Omni model
    wav = _write_16k_wav(tmp_path / "m.wav", duration_sec=0.2)
    backend.generate(
        Request(
            system="sys",
            user="usr",
            condition="T+A",
            direction="zh2ja",
            source="你好",
            max_tokens=64,
            audio=wav,
            task="translate",
        )
    )
    assert seen[-1]["model"] == "qwen3.8-omni-flash"
    assert seen[-1]["modalities"] == ["text"]


def test_cloud_qwen_asr_detect_transcribe_and_sentence_split(tmp_path: Path, compat_env, monkeypatch):
    from cjvmt.asr import CloudQwenASR, make_asr
    from cjvmt.segment import split_sentences

    monkeypatch.setenv("CJVMT_ASR_BACKEND", "qwen_asr_api")
    monkeypatch.setenv("CJVMT_ASR_API_MODEL", "qwen3-asr-flash")
    settings = Settings.load()
    assert isinstance(make_asr(settings, "openai_compat"), CloudQwenASR)

    wav_path = _write_16k_wav(tmp_path / "speech.wav", duration_sec=2.0)
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.append(body)
        lang_opt = body["asr_options"].get("language")
        if lang_opt is None:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": "第一句在这里。第二句在这里！",
                                "annotations": [{"type": "audio_info", "language": "yue"}],
                            }
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": "第一句在这里。第二句在这里！",
                            "annotations": [{"type": "audio_info", "language": lang_opt}],
                        }
                    }
                ]
            },
        )

    monkeypatch.setattr(
        "faster_whisper.vad.get_speech_timestamps",
        lambda samples, *args, **kwargs: [{"start": 0, "end": len(samples)}],
    )
    monkeypatch.setenv("CJVMT_ASR_FILE_MODEL", "")
    asr = CloudQwenASR(settings, transport=httpx.MockTransport(handler))
    lang, conf = asr.detect_language(wav_path)
    assert lang == "zh" and conf >= 0.9

    groups = asr.transcribe(wav_path, "zh", duration_ms=2000)
    assert len(groups) == 1
    assert groups[0]["text"] == "第一句在这里。第二句在这里！"
    assert captured[-1]["model"] == "qwen3-asr-flash"
    assert captured[-1]["asr_options"]["language"] == "zh"
    assert captured[-1]["messages"][1]["content"][0]["input_audio"]["data"].startswith("data:audio/wav;base64,")

    sentences = split_sentences(groups, "zh2ja", settings, 2000)
    assert [line["text_asr"] for line in sentences] == ["第一句在这里。", "第二句在这里！"]
    assert all(line["t_start_abs_ms"] < line["t_end_abs_ms"] for line in sentences)

    sent_groups = asr.transcribe_sentence(wav_path, "zh", beam_size=1)
    assert len(sent_groups) == 1 and sent_groups[0]["text"] == "第一句在这里。第二句在这里！"


def test_mt_plus_delivers_one_complete_translation(compat_env, monkeypatch):
    monkeypatch.setenv("OPENAI_COMPAT_FAST_MODEL", "qwen-mt-plus")

    def handler(req):
        payload = json.loads(req.content)
        assert payload["stream"] is False and "stream_options" not in payload
        assert payload["translation_options"]["target_lang"] == "Chinese"
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "真的吗？"}}], "usage": {"completion_tokens": 3}}
        )

    backend = OpenAICompatBackend(Settings.load(), transport=httpx.MockTransport(handler))
    events = []
    result = backend.generate(Request("翻译", "翻译", "T_asr", "ja2zh", "本当？", 32), on_delta=events.append)
    assert events == ["真的吗？"] and result["output_tokens"] == 3
    assert result["text"] == events[0]
