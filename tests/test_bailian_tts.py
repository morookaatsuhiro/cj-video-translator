import io
import json
import wave
from dataclasses import replace

import httpx
import pytest

from cjvmt.bailian_tts import BailianTTS, credentials
from cjvmt.config import Settings


@pytest.fixture
def cloud_settings(monkeypatch):
    settings = Settings.load()
    monkeypatch.setenv("DASHSCOPE_API_KEY", "test-bailian")
    monkeypatch.setenv("OPENAI_COMPAT_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")
    return settings


@pytest.mark.parametrize("fail", [False, True])
@pytest.mark.parametrize("profile", ["clone", "face_clone"])
def test_cloud_enrolls_once_and_releases_on_exit(tmp_path, cloud_settings, fail, profile):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        wav.writeframes(b"\x01\x00" * 2400)
    ref_path = tmp_path / "ref.wav"
    ref_path.write_bytes(buf.getvalue())
    calls = []

    def handler(req):
        if req.method == "GET":
            assert "Authorization" not in req.headers and req.url.scheme == "https"
            return httpx.Response(200, content=buf.getvalue())
        assert req.headers["Authorization"] == "Bearer test-bailian"
        body = json.loads(req.content)
        inp = body["input"]
        action = inp.get("action", "speak")
        calls.append(action)
        if action == "create_voice":
            assert inp["target_model"] == cloud_settings.values["tts"]["cloud_model"]
            assert inp["audio"].startswith("data:audio/wav;base64,")
        if action == "speak":
            assert inp["voice"] == "temporary" and "language_hints" not in inp
            if fail:
                return httpx.Response(503, json={"code": "test-failure"})
        out = {
            "create_voice": {"voice_id": "temporary"},
            "query_voice": {"status": "OK"},
            "delete_voice": {},
            "speak": {"audio": {"url": "http://example.aliyuncs.com/audio"}},
        }
        return httpx.Response(200, json={"output": out[action]})

    settings = replace(cloud_settings, dub_voice=profile)
    lines = [
        {
            "language": "zh",
            "text": "真的吗？",
            "instruction": "普通话",
            "reference": str(ref_path),
            "clone_eligible": True,
            "reference_info": {
                "line_id": "L1",
                "start_ms": 0,
                "end_ms": 6000,
                **({"person_id": 1} if profile == "face_clone" else {}),
            },
            "output": str(tmp_path / f"{i}.wav"),
        }
        for i in range(2)
    ]

    def render():
        with BailianTTS(settings, tmp_path, transport=httpx.MockTransport(handler)) as service:
            service.synthesize(settings, tmp_path, lines, None)

    if fail:
        with pytest.raises(RuntimeError, match="test-failure"):
            render()
    else:
        render()
        assert all(line["voice_mode"] == "clone" for line in lines)
    assert calls.count("create_voice") == 1 and calls[-1] == "delete_voice"
    assert not (tmp_path / ".bailian-temporary-voices.json").exists()


@pytest.mark.parametrize("profile,mode", [("preset", "preset"), ("clone", "preset_insufficient_reference")])
def test_cloud_preset_uses_only_target_script(tmp_path, cloud_settings, profile, mode):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        wav.writeframes(b"\x02\x00" * 240)

    def handler(req):
        if req.method == "GET":
            assert "Authorization" not in req.headers
            return httpx.Response(200, content=buf.getvalue())
        data = json.loads(req.content)["input"]
        assert req.url.path.endswith("/SpeechSynthesizer")
        assert data["voice"] == cloud_settings.values["tts"]["preset_speakers"]["ja"]
        assert data["language_hints"] == ["ja"] and "audio" not in data
        return httpx.Response(200, json={"output": {"audio": {"url": "https://example.aliyuncs.com/file"}}})

    settings = replace(cloud_settings, dub_voice=profile)
    line = {
        "language": "ja",
        "text": "はい。",
        "instruction": "日语",
        "clone_eligible": False,
        "reference_info": None,
        "output": str(tmp_path / "tts.wav"),
    }
    with BailianTTS(settings, tmp_path, transport=httpx.MockTransport(handler)) as service:
        service.synthesize(settings, tmp_path, [line], None)
    assert line["voice_mode"] == mode


def test_never_send_existing_key_to_other_providers(cloud_settings, monkeypatch):
    monkeypatch.setenv("OPENAI_COMPAT_BASE_URL", "https://dashscope.aliyuncs.com.other.example")
    assert credentials(cloud_settings) is None
