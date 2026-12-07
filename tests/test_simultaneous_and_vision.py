"""Unit tests for full-duplex simultaneous interpretation, live Vision HUD, Smart Visual Gating, and concurrency."""

from __future__ import annotations

import asyncio
import base64
import io
import json
from dataclasses import replace
from pathlib import Path
from queue import Queue
from threading import Event
from time import monotonic, sleep

import httpx
import numpy as np
from fastapi.testclient import TestClient
from PIL import Image

from cjvmt import speakers
from cjvmt.backends import Request
from cjvmt.backends.openai_compat import OpenAICompatBackend
from cjvmt.clip import write_wav
from cjvmt.config import Settings
from cjvmt.demo import create_app
from cjvmt.realtime import Sentence, work
from cjvmt.realtime.simultaneous import run_simultaneous_session
from cjvmt.store import read_json, read_jsonl, write_json
from cjvmt.vision_live import (
    LiveVisionCoordinator,
    has_deictic_cue,
    parse_grounding_json,
    should_send_visual,
)


def _jpeg_bytes(color: tuple[int, int, int], *, stripe: tuple[int, int, int] = (240, 240, 240)) -> bytes:
    img = Image.new("RGB", (96, 64), color)
    for x in range(16, 48):
        for y in range(12, 52):
            img.putpixel((x, y), stripe)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def test_smart_visual_gating_static_vs_scene_change_vs_deictic_vs_compare(tmp_path):
    f1 = tmp_path / "f1.jpg"
    f2 = tmp_path / "f2.jpg"
    f3 = tmp_path / "f3.jpg"
    blank = tmp_path / "blank.jpg"
    f1.write_bytes(_jpeg_bytes((20, 40, 80), stripe=(220, 220, 220)))
    f2.write_bytes(_jpeg_bytes((20, 40, 80), stripe=(220, 220, 220)))  # identical static frame
    f3.write_bytes(_jpeg_bytes((220, 180, 40), stripe=(15, 25, 40)))  # big scene change
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), (120, 120, 120)).save(buf, format="JPEG")
    blank.write_bytes(buf.getvalue())

    # Compare mode always sends visual frames (never interferes with ablation)
    use, reason, _ = should_send_visual((f1,), None, "今天天气不错", mode="compare")
    assert use is True and reason == "always_on"

    # Blank frame skipped
    use, reason, _ = should_send_visual((blank,), None, "你看这个", mode="guided")
    assert use is False and reason == "blank_frame"

    # Initial scene always grounded
    use, reason, sig = should_send_visual((f1,), None, "大家好，今天聊一下计划。", mode="guided")
    assert use is True and reason == "initial_scene" and sig is not None

    # Static talking head with no deictic cue -> skipped!
    use, reason, sig2 = should_send_visual((f2,), sig, "我觉得这个方案不错。"[:3], mode="guided")
    assert use is False and reason.startswith("static_scene:")

    # Deictic ZH cue forces visual even on static frame
    assert has_deictic_cue("你看看我手里拿着的这个筷子") in {"你看", "手里", "拿着", "这个", "筷子"}
    use, reason, _ = should_send_visual((f2,), sig2, "请看我手里的这个杯子", mode="guided")
    assert use is True and reason.startswith("deictic:")

    # Deictic JA cue forces visual
    use, reason, _ = should_send_visual((f2,), sig2, "これは何ですか", mode="guided")
    assert use is True and reason == "deictic:これ"

    # Onscreen OCR forces visual
    use, reason, _ = should_send_visual((f2,), sig2, "接下来介绍重点", mode="guided", has_ocr=True)
    assert use is True and reason == "onscreen_ocr"

    # Significant scene change triggers visual
    use, reason, _ = should_send_visual((f3,), sig2, "继续下一部分", mode="guided")
    assert use is True and reason.startswith("scene_change:")


def test_parse_grounding_json_normalizes_bboxes_and_cleans_fields():
    raw = (
        "```json\n"
        '{"objects":['
        '{"zh":"咖啡杯","ja":"コーヒーカップ","bbox":[100,200,450,750]},'
        '{"zh":"无效框","ja":"bad","bbox":[500,500,400,600]},'
        '{"label_zh":"笔记本","label_ja":"ノートPC","bbox":[0.5,0.4,0.95,0.9]}'
        '],"gesture":"无","ocr":["第1页  ","第1页","Menu ¥850"],"scene":"室内桌面"}\n'
        "```"
    )
    parsed = parse_grounding_json(raw)
    assert len(parsed["objects"]) == 2
    assert parsed["objects"][0] == {"zh": "咖啡杯", "ja": "コーヒーカップ", "bbox": [0.1, 0.2, 0.45, 0.75]}
    assert parsed["objects"][1] == {"zh": "笔记本", "ja": "ノートPC", "bbox": [0.5, 0.4, 0.95, 0.9]}
    assert parsed["gesture"] == ""
    assert parsed["ocr"] == ["第1页", "Menu ¥850"]
    assert parsed["scene"] == "室内桌面"


def test_live_vision_coordinator_persists_vision_jsonl_and_builds_context_note(tmp_path):
    class FakeVisionBackend:
        def generate_vision(self, _jpg: bytes, _prompt: str, **_kwargs) -> str:
            return json.dumps(
                {
                    "objects": [{"zh": "茶杯", "ja": "湯呑み", "bbox": [100, 100, 300, 400]}],
                    "gesture": "点头微笑",
                    "ocr": ["欢迎光临"],
                    "scene": "茶室",
                },
                ensure_ascii=False,
            )

    events: list[dict] = []
    done = Event()

    def on_event(ev: dict) -> None:
        events.append(ev)
        if ev.get("objects"):
            done.set()

    settings = replace(Settings.load(), root=tmp_path)
    vlog = tmp_path / "session/vision.jsonl"
    coord = LiveVisionCoordinator(
        settings,
        FakeVisionBackend(),
        on_event,
        vision_log=vlog,
        enable_faces=False,
        enable_grounding=True,
    )
    coord.start()
    try:
        coord.submit_frame(_jpeg_bytes((30, 50, 90)), ts_ms=1000, force_ground=True)
        assert done.wait(3.0)
        note = coord.context_note()
        assert "欢迎光临" in note and "茶杯" in note and "点头微笑" in note
    finally:
        coord.close()
    assert any(ev["type"] == "vision_hud" and ev["ocr"] == ["欢迎光临"] for ev in events)
    saved = read_jsonl(vlog)
    assert len(saved) >= 1 and saved[0]["objects"][0]["zh"] == "茶杯"


def test_openai_compat_streaming_deltas_and_vision_model_routing(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_COMPAT_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")
    monkeypatch.setenv("OPENAI_COMPAT_API_KEY", "sk-test-secret-key")
    monkeypatch.setenv("OPENAI_COMPAT_MODEL", "qwen3.8-omni-flash")
    monkeypatch.setenv("OPENAI_COMPAT_FAST_MODEL", "qwen-mt-flash")
    monkeypatch.setenv("OPENAI_COMPAT_TEXT_MODEL", "qwen-flash")
    monkeypatch.setenv("OPENAI_COMPAT_VISION_MODEL", "qwen3.5-flash")

    seen_models: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        seen_models.append(body["model"])
        sse = (
            'data: {"choices":[{"delta":{"content":"こんに"}}]}\n\n'
            'data: {"choices":[{"delta":{"content":"ちは"}}],"usage":{"completion_tokens":3}}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, content=sse.encode("utf-8"), headers={"Content-Type": "text/event-stream"})

    settings = replace(Settings.load(), root=tmp_path)
    backend = OpenAICompatBackend(settings, transport=httpx.MockTransport(handler))
    deltas: list[str] = []
    out = backend.generate(
        Request(system="sys", user="你好", condition="T_asr", direction="zh2ja", source="你好", max_tokens=32),
        on_delta=deltas.append,
    )
    assert out["text"] == "こんにちは"
    assert deltas == ["こんに", "ちは"]
    assert seen_models == ["qwen-mt-flash"]

    vis = backend.generate_vision(_jpeg_bytes((20, 80, 120)), "describe")
    assert vis == "こんにちは"
    assert seen_models[-1] == "qwen3.5-flash"
    backend.close()


def test_realtime_work_runs_pass1_and_pass2_concurrently_with_visual_gating(tmp_path):
    settings = replace(Settings.load(), root=tmp_path)
    session = tmp_path / "session"
    session.mkdir()
    frame1 = session / "f1.jpg"
    frame2 = session / "f2.jpg"
    raw_jpg = _jpeg_bytes((40, 80, 130))
    frame1.write_bytes(raw_jpg)
    frame2.write_bytes(raw_jpg)  # identical static frame for utterance 2

    pass1_done = Event()
    pass2_started_before_pass1_finished = Event()
    seen_conditions: list[str] = []

    class ConcurrentFakeBackend:
        identity = {"backend": "openai_compat", "model": "fake-omni"}

        def generate(self, request: Request, *, on_delta=None) -> dict:
            seen_conditions.append(request.condition)
            if request.condition == "T_asr":
                sleep(0.05)
                if on_delta:
                    on_delta("快")
                    on_delta("译")
                pass1_done.set()
                return {"text": "快译", "output_tokens": 2, "peak_vram_mib": None}
            if not pass1_done.is_set():
                pass2_started_before_pass1_finished.set()
            sleep(0.12)
            if on_delta:
                on_delta("多模态精译")
            return {"text": "多模态精译", "output_tokens": 5, "peak_vram_mib": None}

    class TwoLineASR:
        model_id = "fake-asr"
        revision = None

        def transcribe_sentence(self, _wav: Path, _lang: str, **_kwargs):
            return [{"text": "今天天气真好"}]

    queue: Queue = Queue()
    queue.put(Sentence(1, 0, 1000, np.zeros(1600, dtype="<i2"), (frame1,), 2.0, monotonic(), 100.0))
    queue.put(Sentence(2, 2000, 3000, np.zeros(1600, dtype="<i2"), (frame2,), 2.0, monotonic(), 100.0))
    queue.put(None)

    events, rows = [], []
    work(
        queue,
        tmp_path,
        settings,
        ConcurrentFakeBackend(),
        TwoLineASR(),
        "guided",
        "zh2ja",
        16000,
        monotonic() - 4.0,
        events.append,
        rows,
    )
    assert pass2_started_before_pass1_finished.is_set(), "Pass 2 should start concurrently with Pass 1"
    assert any(ev["type"] == "quick_delta" for ev in events)
    assert len(rows) == 2
    assert rows[0]["visual_gating"] == "initial_scene"
    assert rows[1]["visual_gating"].startswith("static_scene:")
    assert "T+V+A_sep" in seen_conditions and "T+A" in seen_conditions


def test_simultaneous_session_with_mock_realtime_websocket(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_COMPAT_API_KEY", "sk-test-simul-key")
    settings = replace(Settings.load(), root=tmp_path)

    sent_payloads: list[dict] = []
    fake_pcm_out = (np.ones(2400, dtype="<i2") * 1000).tobytes()
    fake_pcm_b64 = base64.b64encode(fake_pcm_out).decode("ascii")

    class FakeRealtimeWS:
        def __init__(self) -> None:
            self._inbox: asyncio.Queue[str] = asyncio.Queue()
            self._inbox.put_nowait(json.dumps({"type": "session.created", "session": {"id": "sess_1"}}))
            self._emitted_turn = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def send(self, raw: str) -> None:
            msg = json.loads(raw)
            sent_payloads.append(msg)
            if msg.get("type") == "session.update":
                await self._inbox.put(json.dumps({"type": "session.updated", "session": msg["session"]}))
            elif msg.get("type") == "input_audio_buffer.append" and not self._emitted_turn:
                self._emitted_turn = True
                for ev in (
                    {
                        "type": "input_audio_buffer.speech_started",
                        "audio_start_ms": 100,
                        "item_id": "i1",
                        "speaker_id": 1,
                    },
                    {"type": "response.created", "response": {"id": "r1"}},
                    {"type": "conversation.item.input_audio_transcription.delta", "item_id": "i1", "delta": "你好"},
                    {"type": "response.audio_transcript.delta", "response_id": "r1", "delta": "こんにちは"},
                    {"type": "response.audio.delta", "response_id": "r1", "delta": fake_pcm_b64},
                    {"type": "input_audio_buffer.speech_stopped", "audio_end_ms": 1200, "item_id": "i1"},
                    {
                        "type": "conversation.item.input_audio_transcription.completed",
                        "item_id": "i1",
                        "transcript": "你好！",
                    },
                    {"type": "response.audio_transcript.done", "response_id": "r1", "transcript": "こんにちは！"},
                    {"type": "response.done", "response": {"id": "r1", "status": "completed"}},
                ):
                    await self._inbox.put(json.dumps(ev, ensure_ascii=False))

        async def recv(self) -> str:
            return await self._inbox.get()

    def fake_ws_connect(_url: str, **_kwargs):
        return FakeRealtimeWS()

    frame_path = tmp_path / "sample.jpg"
    frame_path.write_bytes(_jpeg_bytes((20, 60, 100)))

    def prepare_input(_out: Path, manifest: dict):
        manifest["media"] = {"duration_ms": 1200, "has_audio": True}

        def feed(_zero: float):
            yield np.full(1600, 2000, dtype="<i2"), [(500, frame_path)]
            yield np.zeros(1600, dtype="<i2"), []

        return feed

    class DummyEngine:
        identity = {"backend": "openai_compat", "model": "qwen3.8-omni-flash"}
        vision_model = "qwen3.5-flash"

    events: list[dict] = []
    run = run_simultaneous_session(
        settings,
        "zh2ja",
        "openai_compat",
        events.append,
        prepare_input,
        {"input_name": "test_live.mp4", "source_kind": "uploaded"},
        engine=DummyEngine(),
        enable_audio=True,
        enable_vision=False,
        ws_connect=fake_ws_connect,
    )
    # Verify session.update used validated ["audio", "video"] input_modalities
    upd = next(p for p in sent_payloads if p.get("type") == "session.update")
    assert upd["session"]["input_modalities"] == ["audio", "video"]
    assert upd["session"]["translation"] == {"language": "ja"}
    assert any(p.get("type") == "input_image_buffer.append" for p in sent_payloads)

    # Verify streaming events & persistence
    assert any(ev["type"] == "live_partial" and ev["multimodal"] == "こんにちは" for ev in events)
    assert any(ev["type"] == "live_audio" and ev["sample_rate"] == 24000 for ev in events)
    assert any(ev["type"] == "sentence" and ev["multimodal"] == "こんにちは！" for ev in events)
    assert any(ev["type"] == "done" for ev in events)
    manifest = read_json(run / "manifest.json")
    assert manifest["status"] == "complete" and manifest["line_count"] == 1
    assert (run / "media/live_dub.wav").is_file()
    assert "こんにちは！" in (run / "session/subtitles.srt").read_text(encoding="utf-8")


def test_batched_speaker_model_tone_uses_infer_batch(tmp_path):
    write_wav(tmp_path / "media/audio.wav", np.zeros(32000, dtype="<i2"), 16000)
    result = {
        "lines": {
            "L001": {"speaker_ids": [1], "speech_ms": 700, "start_ms": 0, "end_ms": 800},
            "L002": {"speaker_ids": [1], "speech_ms": 800, "start_ms": 900, "end_ms": 1800},
        }
    }
    batch_called = []

    class BatchTranslator:
        settings = Settings.load()

        def infer_batch(self, items):
            batch_called.append(len(items))
            return [{"text": "4. 语气：开心；强度：中。"} for _ in items]

    speakers.add_model_tone(tmp_path, "zh2ja", result, BatchTranslator())
    assert batch_called == [2]
    assert result["lines"]["L001"]["tone"] == {"tone": "开心", "strength": "中"}
    assert result["lines"]["L002"]["tone"] == {"tone": "开心", "strength": "中"}
    assert result["model_tone"] == {"status": "complete", "labeled": 2, "eligible": 2}


def test_demo_websocket_events_binary_capture_and_decoupled_speaker_lock(tmp_path, monkeypatch):
    settings = replace(Settings.load(), root=tmp_path)
    # Create an existing completed run for concurrent speaker analysis check
    done_run = settings.path("results") / "existing_run"
    (done_run / "media").mkdir(parents=True)
    (done_run / "media/source.mp4").touch()
    (done_run / "media/audio.wav").touch()
    write_json(
        done_run / "manifest.json",
        {
            "run_id": "existing_run",
            "status": "complete",
            "kind": "offline",
            "direction": "ja2zh",
            "model": {"backend": "openai_compat", "model": "qwen3.8-omni-flash"},
            "line_count": 1,
        },
    )
    monkeypatch.setattr(speakers, "available", lambda _s: True)
    monkeypatch.setattr(speakers, "analyze", lambda *_a: {"status": "complete", "speakers": [], "lines": {}})

    with TestClient(create_app(settings, panel="live", backend_name="mock"), base_url="http://127.0.0.1") as client:
        # Start webcam job and drive it over WebSocket binary frames!
        resp = client.post("/api/jobs", data={"direction": "zh2ja", "mode": "guided", "workflow": "webcam"})
        assert resp.status_code == 200
        job_id = resp.json()["job"]

        # While webcam translation job is actively running, CPU speaker analysis MUST NOT return 409!
        spk = client.post("/api/runs/existing_run/speakers")
        assert spk.status_code == 200, f"Expected decoupled speaker lock, got {spk.status_code}: {spk.text}"

        ws_events = []
        with client.websocket_connect(f"/ws/jobs/{job_id}") as ws:
            # Wait for ready event pushed instantaneously over WebSocket
            while True:
                ev = ws.receive_json()
                ws_events.append(ev)
                if ev.get("type") == "ready":
                    break
            # Signal player ready over WebSocket control message
            ws.send_json({"type": "play"})
            # Wait briefly for WebcamInput.ready
            sleep(0.1)
            # Push binary PCM + JPEG packet directly over WebSocket!
            pcm = np.full(8192, 2000, dtype="<i2").tobytes()
            jpg = _jpeg_bytes((40, 90, 140))
            ws.send_bytes(len(pcm).to_bytes(4, "little") + pcm + jpg)
            silence = np.zeros(10240, dtype="<i2").tobytes()
            ws.send_bytes(len(silence).to_bytes(4, "little") + silence)
            # Stop recording
            assert client.post(f"/api/jobs/{job_id}/stop").status_code == 200
            # Drain until ws_closed
            while True:
                ev = ws.receive_json()
                ws_events.append(ev)
                if ev.get("type") == "ws_closed":
                    break

        types = [ev.get("type") for ev in ws_events]
        assert "ready" in types and "sentence" in types and "done" in types and "ws_closed" in types


def test_simultaneous_auto_reconnect_and_live_dub_mp4_mux(tmp_path, monkeypatch):
    from cjvmt.media import ffmpeg

    monkeypatch.setenv("OPENAI_COMPAT_API_KEY", "sk-test-reconnect")
    settings = replace(Settings.load(), root=tmp_path)

    attempts = {"count": 0}
    fake_pcm_out = (np.ones(2400, dtype="<i2") * 900).tobytes()
    fake_pcm_b64 = base64.b64encode(fake_pcm_out).decode("ascii")

    class FlakyRealtimeWS:
        def __init__(self, attempt_num: int) -> None:
            self.attempt = attempt_num
            self._inbox: asyncio.Queue[str | Exception] = asyncio.Queue()
            self._inbox.put_nowait(json.dumps({"type": "session.created", "session": {"id": f"s{attempt_num}"}}))
            self._handled = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def send(self, raw: str) -> None:
            msg = json.loads(raw)
            if msg.get("type") == "session.update":
                await self._inbox.put(json.dumps({"type": "session.updated", "session": msg["session"]}))
            elif msg.get("type") == "input_audio_buffer.append" and not self._handled:
                self._handled = True
                if self.attempt == 1:
                    # Simulate transient drop mid-session on first connection
                    await self._inbox.put(OSError("simulated network drop"))
                    return
                for ev in (
                    {
                        "type": "input_audio_buffer.speech_started",
                        "audio_start_ms": 0,
                        "item_id": "i2",
                        "speaker_id": 1,
                    },
                    {"type": "response.created", "response": {"id": "r2"}},
                    {
                        "type": "conversation.item.input_audio_transcription.completed",
                        "item_id": "i2",
                        "transcript": "重连成功",
                    },
                    {
                        "type": "response.audio_transcript.done",
                        "response_id": "r2",
                        "transcript": "再接続に成功しました",
                    },
                    {"type": "response.audio.delta", "response_id": "r2", "delta": fake_pcm_b64},
                    {"type": "response.done", "response": {"id": "r2", "status": "completed"}},
                ):
                    await self._inbox.put(json.dumps(ev, ensure_ascii=False))

        async def recv(self) -> str:
            item = await self._inbox.get()
            if isinstance(item, Exception):
                raise item
            return item

    def flaky_connect(_url: str, **_kwargs):
        attempts["count"] += 1
        return FlakyRealtimeWS(attempts["count"])

    def prepare_input(out: Path, manifest: dict):
        # Create a real 1s source.mp4 so muxing into live_dub.mp4 is exercised end-to-end!
        media = out / "media"
        media.mkdir(exist_ok=True)
        ffmpeg(
            settings,
            [
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=128x96:rate=8:d=1",
                "-f",
                "lavfi",
                "-i",
                "sine=f=440:d=1",
                str(media / "source.mp4"),
            ],
        )
        manifest["media"] = {"duration_ms": 1000, "has_audio": True}

        def feed(_zero: float):
            yield np.full(1600, 1500, dtype="<i2"), []
            sleep(0.6)
            yield np.full(1600, 1500, dtype="<i2"), []

        return feed

    class DummyEngine:
        identity = {"backend": "openai_compat", "model": "qwen3.8-omni-flash"}

    events: list[dict] = []
    run = run_simultaneous_session(
        settings,
        "zh2ja",
        "openai_compat",
        events.append,
        prepare_input,
        {"input_name": "reconnect_test.mp4", "source_kind": "uploaded"},
        engine=DummyEngine(),
        enable_audio=True,
        enable_vision=False,
        ws_connect=flaky_connect,
    )
    assert attempts["count"] >= 2
    assert any("自动重连" in ev.get("message", "") for ev in events if ev.get("type") == "status")
    assert any(ev.get("type") == "sentence" and ev.get("multimodal") == "再接続に成功しました" for ev in events)
    assert (run / "media/live_dub.wav").is_file()
    assert (run / "media/live_dub.mp4").is_file()
    manifest = read_json(run / "manifest.json")
    assert manifest["live_dub_video"] == "media/live_dub.mp4"


def test_cosyvoice_daemon_idle_vram_auto_release_and_api(tmp_path, monkeypatch):
    from cjvmt.dubbing import _CosyVoiceDaemon

    monkeypatch.setenv("CJVMT_TTS_IDLE_SEC", "0.12")
    daemon = _CosyVoiceDaemon()
    closed = Event()

    class FakeProc:
        stdin = None
        stdout = None
        pid = 999999

        def poll(self):
            return None if not closed.is_set() else 0

        def wait(self, timeout=None):
            closed.set()
            return 0

    daemon.process = FakeProc()  # type: ignore[assignment]
    daemon._arm_idle_timer()
    assert daemon.status()["resident_alive"] is True
    assert closed.wait(timeout=2.0), "Resident TTS daemon should auto-unload after idle timeout"
    assert daemon.status()["resident_alive"] is False

    settings = replace(Settings.load(), root=tmp_path)
    with TestClient(create_app(settings, panel="live", backend_name="mock")) as client:
        vram = client.get("/api/system/vram")
        assert vram.status_code == 200 and "idle_timeout_sec" in vram.json()
        rel = client.post("/api/system/release-vram")
        assert rel.status_code == 200 and rel.json()["resident_alive"] is False


def test_webcam_max_seconds_decoupled_and_ws_flush(tmp_path, monkeypatch):
    from cjvmt.realtime.webcam import WebcamInput

    monkeypatch.setenv("CJVMT_WEBCAM_MAX_SEC", "900")
    settings = replace(Settings.load(), root=tmp_path)
    cam = WebcamInput(settings)
    assert cam.limit == 16000 * 900

    with TestClient(create_app(settings, panel="live", backend_name="mock"), base_url="http://127.0.0.1") as client:
        opts = client.get("/api/options").json()
        assert opts["webcamMaxSeconds"] == 900 and opts["maxSeconds"] == 120
        job_id = client.post("/api/jobs", data={"direction": "zh2ja", "mode": "guided", "workflow": "webcam"}).json()[
            "job"
        ]
        with client.websocket_connect(f"/ws/jobs/{job_id}") as ws:
            while ws.receive_json().get("type") != "ready":
                pass
            ws.send_json({"type": "flush"})
            seen_flushed = False
            for _ in range(10):
                if ws.receive_json().get("type") == "flushed":
                    seen_flushed = True
                    break
            assert seen_flushed
            assert client.post(f"/api/jobs/{job_id}/stop").status_code == 200
            while ws.receive_json().get("type") != "ws_closed":
                pass
