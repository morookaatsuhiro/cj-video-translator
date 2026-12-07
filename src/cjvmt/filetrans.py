"""Batch transcription with DashScope temporary storage and measured speaker turns."""

from __future__ import annotations

import time
from pathlib import Path
from urllib.parse import quote, urlsplit
from uuid import uuid4

import httpx


def _media_url(value: str) -> str:
    url = urlsplit(value)
    if url.scheme == "http" and (url.hostname or "").endswith(".aliyuncs.com"):
        return url._replace(scheme="https").geturl()
    if url.scheme != "https" or not url.hostname:
        raise ValueError("百炼返回了无效的文件地址。")
    return value


def _body(response: httpx.Response, stage: str) -> dict:
    try:
        data = response.json()
    except ValueError:
        data = {}
    if not response.is_success or not isinstance(data, dict) or data.get("code"):
        code = data.get("code") if isinstance(data, dict) else None
        raise RuntimeError(f"百炼{stage}失败（HTTP {response.status_code}，{code or '无错误码'}）。")
    return data


def transcribe_file(client, base_url, key, model, audio: Path, language, *, hotwords=(), sleep=time.sleep):
    host = urlsplit(base_url)
    if host.scheme != "https" or not (
        host.hostname in {"dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com"}
        or (host.hostname or "").endswith(".maas.aliyuncs.com")
    ):
        raise ValueError("Filetrans 需要百炼地域地址。")
    api = f"https://{host.hostname}/api/v1"
    auth = {"Authorization": f"Bearer {key}"}
    try:
        reply = client.get(f"{api}/uploads", params={"action": "getPolicy", "model": model}, headers=auth)
        policy = _body(reply, "申请临时上传")["data"]
        name = f"{uuid4().hex}{audio.suffix}"
        object_key = f"{policy['upload_dir']}/{name}"
        fields = {
            "key": object_key,
            "OSSAccessKeyId": policy["oss_access_key_id"],
            "Signature": policy["signature"],
            "policy": policy["policy"],
            "x-oss-object-acl": policy["x_oss_object_acl"],
            "x-oss-forbid-overwrite": policy["x_oss_forbid_overwrite"],
            "success_action_status": "200",
        }
        with audio.open("rb") as stream:
            upload = client.post(
                _media_url(policy["upload_host"]), data=fields, files={"file": (name, stream, "audio/wav")}
            )
        if not upload.is_success:
            raise RuntimeError(f"百炼临时音频上传失败（HTTP {upload.status_code}）。")
        params = {"diarization_enabled": True}
        if hotwords:
            params["vocabulary"] = dict.fromkeys(hotwords, 5)
        if language:
            params["language_hints"] = [language]
        payload = {"model": model, "input": {"file_urls": [f"oss://{object_key}"]}, "parameters": params}
        response = client.post(
            f"{api}/services/audio/asr/transcription",
            json=payload,
            headers={**auth, "X-DashScope-Async": "enable", "X-DashScope-OssResourceResolve": "enable"},
        )
        task = _body(response, "提交录音识别")["output"]["task_id"]
        deadline = time.monotonic() + 600
        while time.monotonic() < deadline:
            response = client.get(f"{api}/tasks/{quote(task, safe='')}", headers=auth)
            if response.status_code in {429, 502, 503, 504}:
                sleep(2)
                continue
            result = _body(response, "查询录音识别")["output"]
            status = result["task_status"]
            if status == "SUCCEEDED":
                break
            if status not in {"PENDING", "RUNNING"}:
                raise RuntimeError(f"百炼录音识别失败（{status}，{result.get('code', '无错误码')}）。")
            sleep(1)
        else:
            raise TimeoutError("百炼录音识别等待超时。")
        rows = result.get("results") or []
        if len(rows) != 1 or not rows[0].get("transcription_url"):
            code = rows[0].get("code") if rows else result.get("code")
            raise RuntimeError(f"百炼录音识别没有返回结果文件（{code or '无错误码'}）。")
        response = client.get(_media_url(rows[0]["transcription_url"]))
        return _body(response, "读取转写")
    except httpx.HTTPError as error:
        raise RuntimeError(f"百炼录音识别网络错误（{type(error).__name__}）。") from None


def transcript_groups(result: dict, duration_ms: int) -> list[dict]:
    groups = []
    transcripts = result["transcripts"]
    for channel in transcripts:
        for sentence in channel.get("sentences", []):
            start = max(0, int(sentence["begin_time"]))
            end = min(duration_ms, int(sentence["end_time"]))
            if not sentence["text"].strip() or end <= start:
                continue
            words = []
            for word in sentence.get("words") or []:
                text = word["text"] + (word.get("punctuation") or "")
                if not text:
                    continue
                left = max(start, min(end, int(word["begin_time"])))
                right = max(left, min(end, int(word["end_time"])))
                words.append({"start_ms": left, "end_ms": right, "text": text})
            # ITN or punctuation can make the authoritative sentence differ from the word list.
            # Preserve the sentence and its measured bounds in that case.
            mismatch = "".join(w["text"] for w in words).strip() != sentence["text"].strip()
            speaker = sentence.get("speaker_id")
            groups.append(
                {
                    "start_ms": start,
                    "end_ms": end,
                    "text": sentence["text"],
                    "words": words,
                    **({"use_sentence_text": True} if mismatch else {}),
                    "speaker_id": speaker,
                    "timestamp_source": "filetrans",
                }
            )
    return sorted(groups, key=lambda g: g["start_ms"])


def speaker_labels(groups: list[dict], lines: list[dict]) -> dict:
    """Map measured turns to subtitle windows, preserving mixed and unassigned speech."""
    annotated = {}
    for line in lines:
        start, end = line["start_ms"], line["end_ms"]
        speakers = set()
        unknown = False
        spans = []
        for group in groups:
            if group["end_ms"] <= start or group["start_ms"] >= end:
                continue
            speaker = group.get("speaker_id")
            if speaker is None:
                unknown = True
            else:
                speakers.add(speaker)
            for w in group.get("words") or []:
                left, right = max(start, w["start_ms"]), min(end, w["end_ms"])
                if right > left:
                    spans.append((left, right))
        row = {"start_ms": start, "end_ms": end, "speaker_ids": sorted(speakers) if not unknown else []}
        if len(row["speaker_ids"]) == 1:
            last = start
            speech = 0
            for left, right in sorted(spans):
                speech += max(0, right - max(last, left))
                last = max(last, right)
            row["speech_ms"] = speech
        annotated[line["line_id"]] = row
    return annotated
