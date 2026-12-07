"""Live visual HUD engine: Smart Visual Gating, CPU face/lip tracking, and structured object/OCR grounding."""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic

import numpy as np
from PIL import Image

from cjvmt.config import Settings
from cjvmt.dubbing import runtime
from cjvmt.translate import model_json_object

logger = logging.getLogger(__name__)

GROUNDING_PROMPT = (
    "分析这张视频画面，仅输出一行紧凑JSON（不要markdown代码块和解释）："
    '{"objects":[{"zh":"中文名","ja":"日本語名","bbox":[x1,y1,x2,y2]}],'
    '"gesture":"无或简短动作表情如点头/摆手/微笑/皱眉/指物",'
    '"ocr":["画面中出现的文字/招牌/PPT标题，没有则空数组"],'
    '"scene":"不超过12字的场景简述"}。'
    "bbox坐标归一化到0-1000整数范围[x1,y1,x2,y2]，最多返回4个最显著物体（不要标注纯背景墙面）。"
)

DEICTIC_RE = re.compile(
    r"(?:"
    r"这个|那个|这些|那些|这里|那里|这边|那边|这样|那样|你看|看着|看见|手里|拿着|指着|"
    r"上面|下面|左边|右边|前面|后面|黑色|白色|红色|蓝色|绿色|黄色|几个|哪种|哪一个|"
    r"怎么写|写着|招牌|屏幕|画面|菜单|PPT|表格|图片|照片|筷子|桥|杯子|瓶子|手机|"
    r"これ|それ|あれ|ここ|そこ|あそこ|こっち|そっち|あっち|こう|そう|見て|見せて|"
    r"持って|指して|上の方|下の方|左|右|画面|看板|メニュー|書いて|はし|あめ|かき|くも"
    r")"
)


def visual_gating_enabled() -> bool:
    raw = (os.getenv("CJVMT_VISUAL_GATING") or "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def has_deictic_cue(text: str) -> str | None:
    if not text:
        return None
    match = DEICTIC_RE.search(text)
    return match.group(0) if match else None


def frame_signature(frame: Path | bytes) -> tuple[np.ndarray, bool] | None:
    """Compute a fast 48x32 normalized RGB thumbnail signature and non-blank detail flag (<1 ms)."""
    try:
        if isinstance(frame, (bytes, bytearray)):
            stream = io.BytesIO(frame)
            with Image.open(stream) as img:
                arr = np.asarray(img.convert("RGB").resize((48, 32), Image.Resampling.BILINEAR), dtype=np.uint8)
        else:
            with Image.open(frame) as img:
                arr = np.asarray(img.convert("RGB").resize((48, 32), Image.Resampling.BILINEAR), dtype=np.uint8)
    except OSError:
        return None
    detailed = bool((np.ptp(arr.reshape(-1, 3), axis=0) >= 8).any())
    return arr.astype(np.float32) / 255.0, detailed


def frame_change_score(sig_a: np.ndarray | None, sig_b: np.ndarray | None) -> float:
    if sig_a is None or sig_b is None:
        return 1.0
    if sig_a.shape != sig_b.shape:
        return 1.0
    return float(np.mean(np.abs(sig_a - sig_b)))


def should_send_visual(
    frames: tuple[Path, ...] | list[Path],
    prev_signature: np.ndarray | None,
    text: str,
    *,
    mode: str,
    has_ocr: bool = False,
    threshold: float = 0.065,
    enabled: bool = True,
) -> tuple[bool, str, np.ndarray | None]:
    """Smart visual gating: send video frames when informative; skip static redundant frames to boost speed & COMET."""
    if not frames:
        return False, "no_frames", prev_signature
    if mode == "compare" or not enabled:
        return True, "always_on", prev_signature
    sample = frames[len(frames) // 2]
    computed = frame_signature(sample)
    if computed is None:
        return False, "invalid_frame", prev_signature
    sig, detailed = computed
    if not detailed:
        return False, "blank_frame", prev_signature
    if prev_signature is None:
        return True, "initial_scene", sig
    cue = has_deictic_cue(text)
    if cue:
        return True, f"deictic:{cue}", sig
    if has_ocr:
        return True, "onscreen_ocr", sig
    delta = frame_change_score(prev_signature, sig)
    if delta >= threshold:
        return True, f"scene_change:{delta:.2f}", sig
    return False, f"static_scene:{delta:.2f}", prev_signature


def _normalize_bbox(raw: object) -> list[float] | None:
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None
    try:
        vals = [float(v) for v in raw]
    except (TypeError, ValueError):
        return None
    # Convert 0..1000 scale to 0..1 when any coordinate exceeds 1.0
    if max(vals) > 1.05:
        vals = [v / 1000.0 for v in vals]
    x1, y1, x2, y2 = (max(0.0, min(1.0, v)) for v in vals)
    if x2 <= x1 + 0.005 or y2 <= y1 + 0.005:
        return None
    return [round(x1, 4), round(y1, 4), round(x2, 4), round(y2, 4)]


def parse_grounding_json(raw_text: str) -> dict:
    """Parse and sanitize structured object/OCR/gesture grounding output from VL model."""
    parsed = model_json_object(raw_text)
    if not parsed and isinstance(raw_text, str):
        # Fallback: extract first {...} JSON block if extra prose surrounded it
        start = raw_text.find("{")
        end = raw_text.rfind("}")
        if 0 <= start < end:
            parsed = model_json_object(raw_text[start : end + 1])

    objects: list[dict] = []
    for item in parsed.get("objects") or []:
        if not isinstance(item, dict):
            continue
        bbox = _normalize_bbox(item.get("bbox"))
        zh = str(item.get("zh") or item.get("label_zh") or "").strip()[:24]
        ja = str(item.get("ja") or item.get("label_ja") or "").strip()[:24]
        if not (zh or ja) or bbox is None:
            continue
        objects.append({"zh": zh or ja, "ja": ja or zh, "bbox": bbox})
        if len(objects) >= 5:
            break

    raw_gesture = str(parsed.get("gesture") or "").strip()[:24]
    if raw_gesture in {"无", "無", "なし", "none", "None", "不确定", ""}:
        raw_gesture = ""

    ocr: list[str] = []
    seen_ocr: set[str] = set()
    for text in parsed.get("ocr") or parsed.get("ocr_text") or []:
        cleaned = " ".join(str(text).split()).strip()[:60]
        if cleaned and cleaned not in seen_ocr:
            seen_ocr.add(cleaned)
            ocr.append(cleaned)
            if len(ocr) >= 6:
                break

    scene = " ".join(str(parsed.get("scene") or "").split()).strip()[:40]
    return {"objects": objects, "gesture": raw_gesture, "ocr": ocr, "scene": scene}


class LiveFaceTracker:
    """Client wrapper for persistent CPU YuNet + MediaPipe face/lip worker subprocess."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._lock = Lock()
        self._proc: subprocess.Popen | None = None
        self._disabled = False

    def _model_paths(self) -> tuple[Path, Path, Path] | None:
        python, _, _ = runtime(self.settings)
        yunet = Path(
            os.getenv(
                "CJVMT_FACE_DETECTOR",
                self.settings.root / ".cache/speaker-model/face_detection_yunet_2023mar.onnx",
            )
        )
        landmarker = Path(
            os.getenv(
                "CJVMT_FACE_LANDMARKER",
                self.settings.root / ".cache/speaker-model/face_landmarker_v1.task",
            )
        )
        if not (python.is_file() and yunet.is_file() and landmarker.is_file()):
            return None
        return python, yunet, landmarker

    def available(self) -> bool:
        return self._model_paths() is not None

    def _ensure_started(self) -> subprocess.Popen | None:
        if self._disabled:
            return None
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        paths = self._model_paths()
        if paths is None:
            self._disabled = True
            return None
        python, yunet, landmarker = paths
        worker = Path(__file__).with_name("vision_worker.py")
        env = {
            **os.environ,
            "CUDA_VISIBLE_DEVICES": "",
            "OPENBLAS_NUM_THREADS": "2",
            "MPLCONFIGDIR": "/tmp/cjvmt-mpl",
        }
        env["LD_LIBRARY_PATH"] = env.get("CJVMT_LOCAL_OMNI_LD_LIBRARY_PATH", env.get("LD_LIBRARY_PATH", ""))
        try:
            proc = subprocess.Popen(
                [str(python), str(worker), str(yunet), str(landmarker)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                env=env,
            )
            assert proc.stdout is not None
            ready_line = proc.stdout.readline()
            if not ready_line or not json.loads(ready_line).get("ready"):
                logger.warning("LiveFaceTracker failed to start (exit=%s)", proc.poll())
                proc.kill()
                self._disabled = True
                return None
            self._proc = proc
            return proc
        except (OSError, ValueError) as error:
            logger.warning("LiveFaceTracker startup exception: %s", error)
            self._disabled = True
            return None

    def detect(self, frame: bytes | Path, *, ts_ms: int, audio_rms: float | None = None) -> list[dict]:
        with self._lock:
            proc = self._ensure_started()
            if proc is None or proc.stdin is None or proc.stdout is None:
                return []
            payload: dict = {"ts_ms": int(ts_ms)}
            if audio_rms is not None:
                payload["audio_rms"] = round(float(audio_rms), 5)
            if isinstance(frame, (bytes, bytearray)):
                payload["jpeg_b64"] = base64.b64encode(frame).decode("ascii")
            else:
                payload["path"] = str(frame)
            try:
                proc.stdin.write(json.dumps(payload) + "\n")
                proc.stdin.flush()
                line = proc.stdout.readline()
                if not line:
                    self._close_unlocked()
                    return []
                data = json.loads(line)
                return list(data.get("faces") or [])
            except (OSError, ValueError):
                self._close_unlocked()
                return []

    def _close_unlocked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.write('{"cmd":"quit"}\n')
                proc.stdin.flush()
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            proc.kill()

    def close(self) -> None:
        with self._lock:
            self._close_unlocked()


class VisualGrounder:
    """Async structured object/OCR/gesture detector powered by fast VL model (e.g., qwen3.5-flash)."""

    def __init__(self, backend) -> None:
        self.backend = backend

    def available(self) -> bool:
        return hasattr(self.backend, "generate_vision")

    def ground(self, image_jpeg: bytes) -> dict:
        if not self.available():
            return {"objects": [], "gesture": "", "ocr": [], "scene": "", "elapsed_ms": 0.0}
        t0 = monotonic()
        try:
            raw = self.backend.generate_vision(image_jpeg, GROUNDING_PROMPT, max_tokens=220)
            parsed = parse_grounding_json(raw)
        except Exception as error:
            logger.warning("Visual grounding skipped: %s", error)
            parsed = {"objects": [], "gesture": "", "ocr": [], "scene": ""}
        parsed["elapsed_ms"] = round((monotonic() - t0) * 1000, 1)
        return parsed


class LiveVisionCoordinator:
    """Non-blocking latest-frame-wins coordinator combining CPU face/lip tracking + cloud VL object/OCR grounding."""

    def __init__(
        self,
        settings: Settings,
        backend,
        emit: Callable[[dict], None],
        *,
        vision_log: Path | None = None,
        enable_faces: bool = True,
        enable_grounding: bool = True,
        grounding_interval_sec: float = 2.5,
        change_threshold: float = 0.045,
    ) -> None:
        self.settings = settings
        self.emit = emit
        self.vision_log = vision_log
        self.grounding_interval_sec = grounding_interval_sec
        self.change_threshold = change_threshold

        self._face_tracker = LiveFaceTracker(settings) if enable_faces else None
        self._grounder = VisualGrounder(backend) if enable_grounding else None
        self._lock = Lock()
        self._stop = Event()

        # Latest-frame slots (never queue backlogs!)
        self._face_event = Event()
        self._pending_face: tuple[bytes, int, float | None] | None = None
        self._ground_event = Event()
        self._pending_ground: tuple[bytes, int, str] | None = None

        self._last_ground_sig: np.ndarray | None = None
        self._last_ground_at = 0.0
        self._state: dict = {
            "ts_ms": 0,
            "faces": [],
            "objects": [],
            "gesture": "",
            "ocr": [],
            "scene": "",
            "gating": "",
        }
        self._log_lock = Lock()
        self._face_thread: Thread | None = None
        self._ground_thread: Thread | None = None

    def start(self) -> None:
        if self._face_tracker and self._face_tracker.available():
            self._face_thread = Thread(target=self._face_loop, name="vision-face-hud", daemon=True)
            self._face_thread.start()
        if self._grounder and self._grounder.available():
            self._ground_thread = Thread(target=self._ground_loop, name="vision-ground-hud", daemon=True)
            self._ground_thread.start()

    def submit_frame(
        self,
        jpeg_bytes: bytes,
        *,
        ts_ms: int,
        audio_rms: float | None = None,
        force_ground: bool = False,
        reason: str = "",
    ) -> None:
        if self._stop.is_set() or not jpeg_bytes:
            return
        if self._face_thread is not None:
            with self._lock:
                self._pending_face = (jpeg_bytes, ts_ms, audio_rms)
            self._face_event.set()

        if self._ground_thread is not None:
            now = monotonic()
            sig_info = frame_signature(jpeg_bytes)
            if sig_info is not None:
                sig, detailed = sig_info
                if detailed:
                    delta = frame_change_score(self._last_ground_sig, sig)
                    due = (now - self._last_ground_at) >= self.grounding_interval_sec
                    if force_ground or self._last_ground_sig is None or delta >= self.change_threshold or due:
                        trigger = reason or (
                            "initial_scene"
                            if self._last_ground_sig is None
                            else (f"scene_change:{delta:.2f}" if delta >= self.change_threshold else "periodic")
                        )
                        self._last_ground_sig = sig
                        self._last_ground_at = now
                        with self._lock:
                            self._pending_ground = (jpeg_bytes, ts_ms, trigger)
                        self._ground_event.set()

    def latest_state(self) -> dict:
        with self._lock:
            return {
                **self._state,
                "faces": list(self._state["faces"]),
                "objects": list(self._state["objects"]),
                "ocr": list(self._state["ocr"]),
            }

    def context_note(self) -> str:
        snap = self.latest_state()
        parts: list[str] = []
        if snap["ocr"]:
            parts.append("画面文字：" + " / ".join(snap["ocr"][:4]))
        if snap["objects"]:
            names = [f"{obj['zh']}({obj['ja']})" for obj in snap["objects"][:3]]
            parts.append("画面可见物体：" + "、".join(names))
        if snap["gesture"]:
            parts.append(f"说话人动作/表情：{snap['gesture']}")
        return ("（" + "；".join(parts) + "）") if parts else ""

    def _publish(self, ts_ms: int, **updates) -> None:
        with self._lock:
            self._state["ts_ms"] = max(int(ts_ms), int(self._state["ts_ms"]))
            self._state.update(updates)
            snapshot = {
                "type": "vision_hud",
                **self._state,
                "faces": list(self._state["faces"]),
                "objects": list(self._state["objects"]),
                "ocr": list(self._state["ocr"]),
            }
        if self.vision_log is not None:
            with self._log_lock:
                self.vision_log.parent.mkdir(parents=True, exist_ok=True)
                with self.vision_log.open("a", encoding="utf-8") as stream:
                    record = {k: v for k, v in snapshot.items() if k != "type"}
                    stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        try:
            self.emit(snapshot)
        except Exception:
            pass

    def _face_loop(self) -> None:
        while not self._stop.is_set():
            if not self._face_event.wait(timeout=0.3):
                continue
            self._face_event.clear()
            with self._lock:
                item = self._pending_face
                self._pending_face = None
            if item is None or self._face_tracker is None:
                continue
            jpeg_bytes, ts_ms, audio_rms = item
            faces = self._face_tracker.detect(jpeg_bytes, ts_ms=ts_ms, audio_rms=audio_rms)
            self._publish(ts_ms, faces=faces)

    def _ground_loop(self) -> None:
        while not self._stop.is_set():
            if not self._ground_event.wait(timeout=0.3):
                continue
            self._ground_event.clear()
            with self._lock:
                item = self._pending_ground
                self._pending_ground = None
            if item is None or self._grounder is None:
                continue
            jpeg_bytes, ts_ms, trigger = item
            result = self._grounder.ground(jpeg_bytes)
            self._publish(
                ts_ms,
                objects=result["objects"],
                gesture=result["gesture"],
                ocr=result["ocr"],
                scene=result["scene"],
                gating=trigger,
                grounding_ms=result["elapsed_ms"],
            )

    def close(self) -> None:
        self._stop.set()
        self._face_event.set()
        self._ground_event.set()
        if self._face_thread is not None:
            self._face_thread.join(timeout=2.0)
        if self._ground_thread is not None:
            self._ground_thread.join(timeout=3.0)
        if self._face_tracker is not None:
            self._face_tracker.close()
