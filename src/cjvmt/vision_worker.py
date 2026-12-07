"""Persistent CPU live face & lip-motion HUD worker (runs in local speech/vision env)."""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

import cv2
import mediapipe as mp
import numpy as np

MAX_WIDTH = 480
TRACK_EXPIRE_MS = 2500
IOU_THRESHOLD = 0.25


def _iou(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    x = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    y = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    area_a = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    area_b = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    return x * y / max(area_a + area_b - x * y, 1e-6)


class LiveFaceEngine:
    def __init__(self, yunet_path: str, landmarker_path: str) -> None:
        cv2.setNumThreads(2)
        self._yunet_path = yunet_path
        self._locator = cv2.FaceDetectorYN.create(yunet_path, "", (320, 240), score_threshold=0.55)
        vision = mp.tasks.vision
        options = vision.FaceLandmarkerOptions(
            base_options=mp.tasks.BaseOptions(model_asset_path=landmarker_path),
            num_faces=1,
        )
        self._landmarker = vision.FaceLandmarker.create_from_options(options)
        self._next_id = 1
        # face_id -> {"ts_ms": int, "bbox": tuple, "mouths": list[float]}
        self._tracks: dict[int, dict] = {}

    def close(self) -> None:
        self._landmarker.close()

    def process_bgr(self, bgr: np.ndarray, ts_ms: int, audio_rms: float | None = None) -> list[dict]:
        h, w = bgr.shape[:2]
        if w > MAX_WIDTH:
            scale = MAX_WIDTH / w
            w = MAX_WIDTH
            h = max(2, int(round(h * scale)))
            bgr = cv2.resize(bgr, (w, h), interpolation=cv2.INTER_AREA)

        self._locator.setInputSize((w, h))
        _, raw_faces = self._locator.detect(bgr)
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)

        # Drop expired tracks
        self._tracks = {fid: state for fid, state in self._tracks.items() if ts_ms - state["ts_ms"] <= TRACK_EXPIRE_MS}

        used_ids: set[int] = set()
        results: list[dict] = []

        if raw_faces is None:
            return results

        # Sort by detection score descending, keep top 4
        ordered = sorted(raw_faces, key=lambda row: float(row[-1]), reverse=True)[:4]
        for det in ordered:
            fx, fy, fw, fh = (float(det[0]), float(det[1]), float(det[2]), float(det[3]))
            if fw < 20 or fh < 20:
                continue
            x1 = max(0.0, min(1.0, fx / w))
            y1 = max(0.0, min(1.0, fy / h))
            x2 = max(0.0, min(1.0, (fx + fw) / w))
            y2 = max(0.0, min(1.0, (fy + fh) / h))
            if x2 <= x1 or y2 <= y1:
                continue
            box = (x1, y1, x2, y2)

            # Match existing track by IOU
            matches = [(_iou(state["bbox"], box), fid) for fid, state in self._tracks.items() if fid not in used_ids]
            best_iou, fid = max(matches, default=(0.0, -1))
            if best_iou < IOU_THRESHOLD:
                fid = self._next_id
                self._next_id += 1
                self._tracks[fid] = {"ts_ms": ts_ms, "bbox": box, "mouths": []}
            used_ids.add(fid)

            # Extract mouth openness via FaceLandmarker on padded crop
            mouth_ratio = 0.0
            left = max(0, int(fx - fw * 0.22))
            right = min(w, int(round(fx + fw * 1.22)))
            top = max(0, int(fy - fh * 0.22))
            bottom = min(h, int(round(fy + fh * 1.22)))
            if min(right - left, bottom - top) >= 30:
                crop = np.ascontiguousarray(rgb[top:bottom, left:right])
                mp_img = mp.Image(image_format=mp.ImageFormat.SRGB, data=crop)
                landmarks = self._landmarker.detect(mp_img).face_landmarks
                if landmarks:
                    pts = landmarks[0]
                    mouth_width = abs(pts[291].x - pts[61].x) * crop.shape[1]
                    if mouth_width >= 8.0:
                        mouth_ratio = float(abs(pts[14].y - pts[13].y) * crop.shape[0] / mouth_width)

            state = self._tracks[fid]
            mouths: list[float] = state["mouths"]
            mouths.append(mouth_ratio)
            if len(mouths) > 4:
                mouths = mouths[-4:]
            state["mouths"] = mouths
            state["ts_ms"] = ts_ms
            state["bbox"] = box

            mouth_motion = float(max(mouths) - min(mouths)) if len(mouths) >= 2 else 0.0
            audio_active = True if audio_rms is None else (audio_rms >= 0.012)
            speaking = bool(audio_active and (mouth_motion >= 0.025 or mouth_ratio >= 0.14))

            cx = (x1 + x2) / 2.0
            side = "left" if cx < 0.38 else "right" if cx > 0.62 else "center"
            results.append(
                {
                    "id": fid,
                    "bbox": [round(x1, 4), round(y1, 4), round(x2, 4), round(y2, 4)],
                    "mouth_ratio": round(mouth_ratio, 3),
                    "mouth_motion": round(mouth_motion, 3),
                    "speaking": speaking,
                    "side": side,
                }
            )

        # If audio is active and multiple faces are present, highlight the most active mouth
        if len(results) > 1 and any(f["speaking"] for f in results):
            best = max(results, key=lambda f: f["mouth_motion"] * 2.0 + f["mouth_ratio"])
            for face in results:
                if face is not best and face["mouth_motion"] < best["mouth_motion"] * 0.6:
                    face["speaking"] = False

        results.sort(key=lambda f: f["id"])
        return results


def main() -> None:
    if len(sys.argv) < 3:
        sys.stderr.write("Usage: vision_worker.py <yunet.onnx> <face_landmarker.task>\n")
        sys.exit(2)
    yunet, landmarker = sys.argv[1], sys.argv[2]
    engine = LiveFaceEngine(yunet, landmarker)
    sys.stdout.write(json.dumps({"ready": True}) + "\n")
    sys.stdout.flush()
    try:
        for raw in sys.stdin:
            raw = raw.strip()
            if not raw:
                continue
            try:
                req = json.loads(raw)
            except ValueError:
                sys.stdout.write(json.dumps({"error": "invalid_json", "faces": []}) + "\n")
                sys.stdout.flush()
                continue
            if req.get("cmd") == "quit":
                break
            ts_ms = int(req.get("ts_ms", 0))
            audio_rms = req.get("audio_rms")
            if audio_rms is not None:
                audio_rms = float(audio_rms)
            bgr = None
            if req.get("jpeg_b64"):
                buf = np.frombuffer(base64.b64decode(req["jpeg_b64"]), dtype=np.uint8)
                bgr = cv2.imdecode(buf, cv2.IMREAD_COLOR)
            elif req.get("path") and Path(req["path"]).is_file():
                bgr = cv2.imread(req["path"], cv2.IMREAD_COLOR)
            faces = engine.process_bgr(bgr, ts_ms, audio_rms) if bgr is not None else []
            sys.stdout.write(json.dumps({"ts_ms": ts_ms, "faces": faces}, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    finally:
        engine.close()


if __name__ == "__main__":
    main()
