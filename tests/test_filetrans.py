import json
from types import SimpleNamespace

import httpx
import numpy as np
import pytest

from cjvmt.asr import transcribe_recording
from cjvmt.config import Settings
from cjvmt.filetrans import speaker_labels, transcribe_file, transcript_groups
from cjvmt.segment import split_sentences


def test_async_upload_poll_and_download(tmp_path):
    audio = tmp_path / "sample.wav"
    audio.write_bytes(b"test audio")
    calls = []
    states = iter(["RUNNING", "SUCCEEDED"])

    def reply(request):
        url = request.url
        calls.append((request.method, url.path))
        if url.host == "dashscope.aliyuncs.com":
            assert request.headers["Authorization"] == "Bearer test-key"
        else:
            assert "Authorization" not in request.headers and url.scheme == "https"
        if url.path == "/api/v1/uploads":
            assert url.params["model"] == "model"
            return httpx.Response(
                200,
                json={
                    "data": dict(
                        upload_host="https://test.oss.aliyuncs.com/upload",
                        upload_dir="a",
                        oss_access_key_id="id",
                        signature="sig",
                        policy="policy",
                        x_oss_object_acl="private",
                        x_oss_forbid_overwrite="true",
                    )
                },
            )
        if url.path == "/upload":
            assert b"test audio" in request.content
            return httpx.Response(200)
        if url.path.endswith("/transcription"):
            body = json.loads(request.content)
            assert body["parameters"] == {
                "diarization_enabled": True,
                "language_hints": ["ja"],
                "vocabulary": {"地名": 5},
            }
            assert body["input"]["file_urls"][0].startswith("oss://a/")
            assert request.headers["X-DashScope-OssResourceResolve"] == "enable"
            return httpx.Response(200, json={"output": {"task_id": "test-task"}})
        if url.path.endswith("/test-task"):
            return httpx.Response(
                200,
                json={
                    "output": {
                        "task_status": next(states),
                        "results": [{"transcription_url": "http://test.oss.aliyuncs.com/result"}],
                    }
                },
            )
        assert url.path == "/result"
        return httpx.Response(200, json={"transcripts": []})

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        data = transcribe_file(
            client,
            "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "test-key",
            "model",
            audio,
            "ja",
            hotwords=["地名"],
            sleep=lambda _: None,
        )
    assert data == {"transcripts": []} and sum(path.endswith("transcription") for _, path in calls) == 1


def test_measured_words_speaker_boundaries_and_mixed_windows():
    def turn(start, end, text, spk, words):
        return dict(
            begin_time=start,
            end_time=end,
            text=text,
            speaker_id=spk,
            words=[dict(begin_time=a, end_time=b, text=c, punctuation=d) for a, b, c, d in words],
        )

    data = {
        "transcripts": [
            {
                "sentences": [
                    turn(0, 900, "はい", 0, [(0, 900, "はい", "")]),
                    turn(900, 1850, "うん。", 1, [(1100, 1400, "うん", "。")]),
                    turn(1900, 2300, "10。", None, [(1900, 2300, "十", "。")]),
                ]
            }
        ]
    }
    groups = transcript_groups(data, 2300)
    lines = split_sentences(groups, "ja2zh", Settings.load(), 2300)
    assert [(row["text_asr"], row["t_start_abs_ms"], row.get("speaker_id")) for row in lines] == [
        ("はい", 0, 0),
        ("うん。", 1100, 1),
        ("10。", 1900, None),
    ]
    labels = speaker_labels(
        groups,
        [
            dict(line_id="one", start_ms=900, end_ms=1850),
            dict(line_id="two", start_ms=100, end_ms=1500),
            dict(line_id="unassigned", start_ms=1200, end_ms=2290),
        ],
    )
    assert labels["one"]["speaker_ids"] == [1] and labels["one"]["speech_ms"] == 300
    assert labels["two"]["speaker_ids"] == [0, 1] and labels["unassigned"]["speaker_ids"] == []


def test_automatic_direction_probes_measured_speech_once(tmp_path):
    calls = []

    def batch(path, lang, **kwargs):
        calls.append(lang)
        return [{"start_ms": 4000, "end_ms": 4500, "text": "本当？"}]

    def probe(data):
        assert data[-2:] == b"\x01\x00" and len(data) == 44 + 2 * 8000
        return "本当？", "ja"

    asr = SimpleNamespace(
        file_model="batch",
        model_id="probe",
        transcribe=batch,
        _load_pcm_16k=lambda _: np.r_[np.zeros(64000, dtype="<i2"), np.ones(8000, dtype="<i2")],
        _call_asr=probe,
    )
    groups, detection = transcribe_recording(asr, tmp_path / "a.wav", "auto", Settings.load(), 4500)
    assert len(groups) == 1 and calls == [None] and detection["direction"] == "ja2zh"


def test_external_host_rejected_before_upload(tmp_path):
    with httpx.Client() as client, pytest.raises(ValueError, match="地域"):
        transcribe_file(client, "https://dashscope.aliyuncs.com.example", "test-key", "model", tmp_path / "a", "ja")


def test_clone_annotations_work_without_local_models(tmp_path, monkeypatch):
    from cjvmt import speakers
    from cjvmt.clip import write_wav
    from cjvmt.store import write_jsonl

    settings = Settings.load()
    (tmp_path / "media").mkdir()
    write_wav(tmp_path / "media/audio.wav", np.ones(16000, dtype="<i2"), 16000)
    write_jsonl(
        tmp_path / "session/session.jsonl",
        [{"line_id": "L001", "start_ms": 0, "end_ms": 900, "text_asr": "はい", "quick": "好"}],
    )
    model = settings.values["asr"]["file_model"]
    groups = [{"speaker_id": 0, "start_ms": 0, "end_ms": 900, "words": [{"start_ms": 100, "end_ms": 800}]}]
    write_jsonl(tmp_path / "asr.jsonl", groups)
    monkeypatch.setattr(speakers, "runtime", lambda _: (tmp_path / "no-python", tmp_path, tmp_path))
    calls = []

    def transcribe(*args, **kwargs):
        calls.append(1)
        return groups

    rec = SimpleNamespace(file_model=model, transcribe=transcribe)
    manifest = {"kind": "realtime", "direction": "ja2zh", "asr": {"model": model}}
    result = speakers.analyze(tmp_path, manifest, settings, rec)
    assert not calls and result["devices"] == {"voice": model}
    assert result["lines"]["L001"]["speaker_ids"] == [0]
    assert result["lines"]["L001"]["speech_ms"] == 700
    manifest["asr"]["model"] = "historical"
    for _ in range(2):
        assert speakers.analyze(tmp_path, manifest, settings, rec)["status"] == "complete"
    assert len(calls) == 1
