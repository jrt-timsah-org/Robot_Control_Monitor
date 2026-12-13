"""Robot Control Monitor — YOLO damage-panel console tuned for Raspberry Pi.

The camera preview, YOLO inference, and Tk UI run in separate threads so the
operator controls stay responsive on low-power hardware (Raspberry Pi 4/5 with
a 7" touch display).

Run:
    python3 app.py                     # auto-select desktop / Pi profile
    python3 app.py --profile pi        # 640x480 capture, 320px AI, fullscreen
    python3 app.py --windowed          # keep the Pi profile windowed
    python3 app.py --camera 1          # override the camera index
"""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import queue
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from tkinter import font as tkfont
from tkinter import ttk
import tkinter as tk

# SDL is only used to read USB game controllers; Tk remains the visible UI.
# These variables must be set before pygame is imported.
os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
if sys.platform == "darwin":
    # Prefer SDL's direct HID path for a wired Switch Pro Controller on macOS.
    os.environ.setdefault("SDL_JOYSTICK_HIDAPI", "1")
    os.environ.setdefault("SDL_JOYSTICK_HIDAPI_SWITCH", "1")
    os.environ.setdefault("SDL_JOYSTICK_MFI", "0")

import cv2
import numpy as np
from PIL import Image, ImageTk

from detector import Detection, IMGSZ_CHOICES, NcnnDetector

try:
    import pygame
except ImportError:  # Camera UI still works without a controller library.
    pygame = None


# High-contrast palette intended to remain readable at a competition venue.
BG = "#070b10"
PANEL = "#111a24"
PANEL_ALT = "#1a2733"
LINE = "#2a3f52"
TEXT = "#e8f0f7"
MUTED = "#8fa6b8"
CYAN = "#22d3ee"
GREEN = "#4ade80"
AMBER = "#fbbf24"
RED = "#fb5267"
DARK = "#06111a"

# OpenCV uses BGR.
BGR_CYAN = (238, 211, 34)
BGR_GREEN = (128, 222, 74)
BGR_AMBER = (36, 191, 251)
BGR_RED = (103, 82, 251)
DARK_BGR = (26, 17, 6)  # Tag text on top of a bright accent rectangle.


def hdmi_geometry(xrandr_output: str) -> tuple[int, int, int, int] | None:
    """Return the active HDMI output's dimensions and position from xrandr."""
    for line in xrandr_output.splitlines():
        match = re.match(r"^HDMI\S*\s+connected\s+(?:primary\s+)?(\d+)x(\d+)\+(\d+)\+(\d+)", line)
        if match:
            return tuple(map(int, match.groups()))
    return None

PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_MODEL_DIR = PROJECT_DIR / "models" / "robot_panel"
SETTINGS_PATH = PROJECT_DIR / "monitor_settings.json"
PI_CAPTURE = {
    "640×480 YUYV": (640, 480, "YUYV"),
    "320×240 YUYV": (320, 240, "YUYV"),
    "640×480 MJPG": (640, 480, "MJPG"),
    "320×240 MJPG": (320, 240, "MJPG"),
}


@dataclass(frozen=True)
class PowerMode:
    """Caps the work per second. Heat on a Pi is mostly AI inferences × their cost."""

    name: str
    ai_hz: float  # 0 = as fast as the model allows
    render_fps: int
    threads: int


# Measured on a Pi 4 (NCNN, 320px): one inference costs ~190 ms of CPU on one thread
# and ~250 ms on two, so the frugal modes trade ~40 ms of latency for a cooler CPU.
# Drawing a frame costs ~20 ms of one core, far less than an inference, so the view
# stays smooth in every mode and the AI rate carries the savings.
POWER_MODES = {
    "PERF": PowerMode("PERF", 0.0, 30, 2),
    "BAL": PowerMode("BAL", 5.0, 20, 1),
    "ECO": PowerMode("ECO", 2.0, 12, 1),
}
# The UI checks for a newly decoded camera frame this often and draws it at once.
FRAME_POLL_MS = 5
POWER_ORDER = tuple(POWER_MODES)
# Step one mode down at THERMAL_HIGH °C and back up at THERMAL_LOW °C.
THERMAL_HIGH = 75.0
THERMAL_CRITICAL = 80.0
THERMAL_LOW = 68.0
ROI_TOP = 1 / 3
ROI_BOTTOM = 2 / 3

# Aim HUD: the crosshair is 0°. The tape spans ±HUD_TAPE_RANGE_DEG, and the pitch
# ladder uses the calibrated focal length (or a 62° horizontal FOV before calibration).
HUD_TAPE_RANGE_DEG = 45.0
HUD_FALLBACK_FOV_DEG = 62.0
BGR_HUD = (135, 195, 135)
BGR_HUD_DIM = (110, 165, 110)


@dataclass(frozen=True)
class Profile:
    """Hardware-oriented defaults. Everything remains adjustable in the UI."""

    name: str
    camera_width: int
    camera_height: int
    camera_fps: int
    render_fps: int
    default_imgsz: int
    stabilize: bool
    window: tuple[int, int]
    fullscreen: bool
    power: str


PROFILES = {
    "desktop": Profile(
        name="desktop",
        camera_width=1280,
        camera_height=720,
        camera_fps=30,
        render_fps=30,
        default_imgsz=960,
        stabilize=True,
        window=(1280, 800),
        fullscreen=False,
        power="PERF",
    ),
    "pi": Profile(
        name="pi",
        camera_width=640,
        camera_height=480,
        camera_fps=30,
        render_fps=30,
        default_imgsz=320,
        stabilize=False,
        window=(1024, 600),
        fullscreen=True,
        power="BAL",
    ),
}


def detect_profile(name: str) -> Profile:
    if name != "auto":
        return PROFILES[name]
    machine = platform.machine().lower()
    is_pi = sys.platform.startswith("linux") and machine in {"aarch64", "armv7l", "armv6l"}
    return PROFILES["pi" if is_pi else "desktop"]


def resolve_model() -> tuple[Path, str]:
    """Prefer a Pi-friendly export next to the PyTorch model when one exists."""
    override = os.environ.get("ROBOT_PANEL_MODEL")
    if override:
        path = Path(override).expanduser()
        return path, path.name
    for name in ("best_ncnn_model", "best.onnx", "best.pt"):
        path = DEFAULT_MODEL_DIR / name
        if path.exists():
            return path, name
    return DEFAULT_MODEL_DIR / "best.pt", "best.pt"


def load_settings() -> dict:
    try:
        data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def as_float(value: object, default: float) -> float:
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (TypeError, ValueError, OverflowError):
        return default


def as_int(value: object, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def vnc_viewer_count(socket_path: str) -> int | None:
    """Counts clients connected to the remote screen's VNC unix socket."""
    try:
        lines = Path("/proc/net/unix").read_text().splitlines()[1:]
    except OSError:
        return None
    count = 0
    for line in lines:
        fields = line.split()
        # Accepted server-side sockets keep the bound path and are in state 03 (connected).
        if len(fields) >= 8 and fields[5] == "03" and fields[7] == socket_path:
            count += 1
    return count


def keep_camera_frame_rate(index: int) -> None:
    """Stops UVC cameras from lowering their frame rate in dim light (Linux only).

    With "exposure_dynamic_framerate" on, a Logitech C270 drops from 30 to 15 fps
    indoors. A slightly darker image is a better trade for a driving camera.
    """
    if not sys.platform.startswith("linux"):
        return
    import fcntl
    import struct

    vidioc_s_ctrl = 0xC008561C  # _IOWR('V', 28, struct v4l2_control)
    exposure_auto_priority = 0x009A0903
    try:
        device = os.open(f"/dev/video{index}", os.O_RDWR | os.O_NONBLOCK)
    except OSError:
        return
    try:
        fcntl.ioctl(device, vidioc_s_ctrl, struct.pack("Ii", exposure_auto_priority, 0))
    except OSError:
        pass  # The camera has no such control.
    finally:
        os.close(device)


def cpu_temperature() -> float | None:
    try:
        raw = Path("/sys/class/thermal/thermal_zone0/temp").read_text()
        return int(raw.strip()) / 1000.0
    except (OSError, ValueError):
        return None


@dataclass
class DetectionTrack:
    x: int
    y: int
    w: int
    h: int
    class_name: str
    confidence: float
    misses: int = 0
    aspect: float = 1.0
    aspect_jump: bool = False

    @property
    def center_y(self) -> float:
        return self.y + self.h / 2


@dataclass(frozen=True)
class View:
    """Maps camera coordinates to the cropped, scaled video surface."""

    sx: float
    sy: float
    ox: float
    oy: float

    def x(self, value: float) -> int:
        return int(round((value - self.ox) * self.sx))

    def y(self, value: float) -> int:
        return int(round((value - self.oy) * self.sy))

    def box(self, x: int, y: int, w: int, h: int) -> tuple[int, int, int, int]:
        return (
            self.x(x),
            self.y(y),
            max(1, int(round(w * self.sx))),
            max(1, int(round(h * self.sy))),
        )


def fit_view(frame_h: int, frame_w: int, out_w: int, out_h: int) -> tuple[View, tuple[int, int, int, int]]:
    """Compute a center-crop that fills the video surface without letterboxing."""
    scale = max(out_w / frame_w, out_h / frame_h)
    crop_w = min(frame_w, out_w / scale)
    crop_h = min(frame_h, out_h / scale)
    x0 = (frame_w - crop_w) / 2
    y0 = (frame_h - crop_h) / 2
    ix0 = max(0, int(round(x0)))
    iy0 = max(0, int(round(y0)))
    ix1 = min(frame_w, int(round(x0 + crop_w)))
    iy1 = min(frame_h, int(round(y0 + crop_h)))
    if ix1 <= ix0 or iy1 <= iy0:
        return View(1.0, 1.0, 0.0, 0.0), (0, 0, frame_w, frame_h)
    view = View(out_w / (ix1 - ix0), out_h / (iy1 - iy0), ix0, iy0)
    return view, (ix0, iy0, ix1, iy1)


class Stabilizer:
    """Lightweight optical-flow stabilization, estimated at low resolution."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.previous: np.ndarray | None = None
        self.correction = np.zeros(3)
        self.shape = None

    def apply(self, frame: np.ndarray) -> np.ndarray:
        height, width = frame.shape[:2]
        if self.shape != frame.shape:
            self.reset()
            self.shape = frame.shape
        factor = min(1.0, 320 / width)
        reduced = cv2.resize(frame, None, fx=factor, fy=factor, interpolation=cv2.INTER_LINEAR) if factor < 1 else frame
        small = cv2.cvtColor(reduced, cv2.COLOR_BGR2GRAY)
        motion = self._motion(small)
        self.previous = small
        if motion is None:
            self.correction.fill(0)
        else:
            # The current image already includes the measured motion.
            self.correction = 0.84 * (self.correction - motion)

        # Budget a fixed 2.5% margin per side. Limit rotation and translation
        # together, then combine compensation and zoom in one resampling pass.
        dx, dy, angle = self.correction
        scale = max(1., (abs(dx) + abs(angle)*height/2) / (0.024*width),
                    (abs(dy) + abs(angle)*width/2) / (0.024*height))
        self.correction /= scale
        dx, dy, angle = self.correction
        center = ((width - 1) / 2, (height - 1) / 2)
        matrix = cv2.getRotationMatrix2D(center, -math.degrees(angle), 1 / 0.95)
        matrix[:, 2] += (dx, dy)
        return cv2.warpAffine(frame, matrix, (width, height), flags=cv2.INTER_LINEAR,
                              borderMode=cv2.BORDER_REPLICATE)

    def _motion(self, small: np.ndarray) -> np.ndarray | None:
        if self.previous is None:
            return None
        points = cv2.goodFeaturesToTrack(self.previous, 80, 0.02, 12, blockSize=5)
        if points is None or len(points) < 8:
            return None
        tracked, valid, _ = cv2.calcOpticalFlowPyrLK(
            self.previous, small, points, None, winSize=(17, 17), maxLevel=2,
            criteria=(cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 15, 0.03))
        if tracked is None or valid is None:
            return None
        mask = valid.ravel().astype(bool)
        if mask.sum() < 8:
            return None
        transform, inliers = cv2.estimateAffinePartial2D(
            points[mask], tracked[mask], method=cv2.RANSAC, ransacReprojThreshold=1.5)
        if transform is None or inliers.sum() < max(6, mask.sum() * 0.6):
            return None
        h, w = small.shape
        center = np.array([(w - 1) / 2, (h - 1) / 2])
        offset = transform[:, :2] @ center + transform[:, 2] - center
        angle = math.atan2(transform[1, 0], transform[0, 0])
        if np.linalg.norm(offset) > w * 0.08 or abs(angle) > math.radians(8):
            return None
        return np.array([offset[0] * self.shape[1] / w, offset[1] * self.shape[0] / h, angle])


class PreviewTone:
    """Smooth shadow lift for dim previews, with no change to detector inputs."""

    def __init__(self) -> None:
        self.level = None
        x = np.arange(256) / 255
        self.tables = [np.rint(255 * x ** (1 - i / 100)).astype(np.uint8) for i in range(36)]

    def apply(self, canvas: np.ndarray, *, in_place: bool = True) -> np.ndarray:
        sample = cv2.resize(canvas, (64, 36), interpolation=cv2.INTER_LINEAR)
        brightness = cv2.mean(cv2.cvtColor(sample, cv2.COLOR_BGR2GRAY))[0]
        target = clamp((105 - brightness) * 0.55, 0, 35)
        if self.level is None:
            self.level = target
        self.level += (target - self.level) * 0.12
        index = round(self.level)
        if index:
            return cv2.LUT(canvas, self.tables[index], dst=canvas if in_place else None)
        return canvas


class CameraWorker(threading.Thread):
    """Owns cv2.VideoCapture and reconnects automatically after USB dropouts."""

    def __init__(self, index: int, profile: Profile, capture_mode: str = "") -> None:
        super().__init__(name="camera", daemon=True)
        self.index = index
        self.profile = profile
        self.capture_mode = capture_mode
        self.format_label = ""
        self.decode_ms = 0.0
        self.force_mjpg = False
        self.lock = threading.Lock()
        self.frame: np.ndarray | None = None
        self.seq = 0
        self.stream = 0
        self.connected = False
        self.message = "CONNECTING"
        self.stopped = threading.Event()
        self.failures = 0
        # grab() only dequeues the USB buffer; retrieve() does the MJPG decode.
        # Decoding just the frames the UI will show saves a large share of a core.
        self.decode_fps = float(profile.camera_fps)
        self.stabilize = profile.stabilize

    @staticmethod
    def _backend() -> int:
        if sys.platform.startswith("linux"):
            return cv2.CAP_V4L2
        if sys.platform == "darwin":
            return cv2.CAP_AVFOUNDATION
        return cv2.CAP_ANY

    def _open(self) -> cv2.VideoCapture | None:
        capture = None
        try:
            capture = cv2.VideoCapture(self.index, self._backend())
            if not capture.isOpened():
                capture.release()
                capture = cv2.VideoCapture(self.index)
            if not capture.isOpened():
                capture.release()
                return None
            width, height, codec = PI_CAPTURE.get(self.capture_mode, (
                self.profile.camera_width, self.profile.camera_height, "MJPG"))
            if self.force_mjpg:
                codec = "MJPG"
            # At VGA the Pi can often trade spare USB bandwidth for much cheaper
            # YUYV conversion. Keep MJPG for cameras with low raw frame rates.
            if sys.platform.startswith("linux"):
                capture.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*codec))
            capture.set(cv2.CAP_PROP_FRAME_WIDTH, width)
            capture.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
            capture.set(cv2.CAP_PROP_FPS, self.profile.camera_fps)
            capture.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            fps = capture.get(cv2.CAP_PROP_FPS)
            fourcc = int(capture.get(cv2.CAP_PROP_FOURCC))
            actual = "".join(chr((fourcc >> shift) & 255) for shift in (0, 8, 16, 24))
            if codec == "YUYV" and (actual != codec or 0 < fps < self.profile.camera_fps - 1):
                capture.release()
                self.force_mjpg = True
                return self._open()
            self.format_label = f"{actual if actual.isprintable() else 'USB'} {fps:g} fps"
            keep_camera_frame_rate(self.index)
            return capture
        except cv2.error:
            if capture is not None:
                capture.release()
            return None

    def latest(self) -> tuple[int, bool, str, int, np.ndarray | None]:
        with self.lock:
            return self.stream, self.connected, self.message, self.seq, self.frame

    def _offline(self, message: str) -> None:
        with self.lock:
            if self.connected:
                self.stream += 1
            self.connected = False
            self.message = message
            self.frame = None

    def run(self) -> None:
        capture: cv2.VideoCapture | None = None
        next_decode = 0.0
        stabilizer = Stabilizer()
        active = self.stabilize
        while not self.stopped.is_set():
            if capture is None:
                capture = self._open()
                if capture is None:
                    self._offline("CAMERA OFFLINE")
                    self.stopped.wait(0.7)
                    continue
                stabilizer.reset()
                next_decode = 0.0
                self._offline("CONNECTING")
                self.failures = 0

            try:
                ok = capture.grab()
                frame = None
                if ok:
                    now = time.monotonic()
                    interval = 1.0 / max(1.0, self.decode_fps)
                    # Allow frames that arrive a little early; otherwise a camera running
                    # at about the target rate would lose every other frame to jitter.
                    if now < next_decode - 0.4 * interval:
                        self.failures = 0
                        continue
                    # Keep fractional cadence (e.g. 30 -> 20 fps), but skip
                    # elapsed deadlines after a stall instead of decoding a burst.
                    if now - next_decode > interval:
                        next_decode = now
                    next_decode += interval
                    started = time.perf_counter()
                    ok, frame = capture.retrieve()
                    elapsed = (time.perf_counter() - started) * 1000
                    self.decode_ms += 0.1 * (elapsed - self.decode_ms)
            except cv2.error:
                ok, frame = False, None
            if not ok or frame is None:
                self.failures += 1
                if self.failures >= 12:
                    # Some UVC devices accept YUYV but run out of USB bandwidth
                    # only when streaming actually starts.
                    self.force_mjpg = True
                    self._offline("SIGNAL LOST")
                    capture.release()
                    capture = None
                    self.stopped.wait(0.4)
                else:
                    self.stopped.wait(0.04)
                continue

            self.failures = 0
            if active != self.stabilize:
                active = self.stabilize
                stabilizer.reset()
                with self.lock:
                    self.stream += 1
                    self.frame = None
            if active:
                try:
                    frame = stabilizer.apply(frame)
                except cv2.error:
                    stabilizer.reset()
            with self.lock:
                self.connected = True
                self.message = "LIVE"
                self.frame = frame
                self.seq += 1

        if capture is not None:
            capture.release()
        self._offline("STOPPED")


@dataclass
class InferenceResult:
    generation: int
    detections: list[Detection]
    latency_ms: float
    input_size: tuple[int, int] | None
    error: str = ""


class InferenceWorker(threading.Thread):
    """Loads the detector in the background and always works on the newest frame.

    An NCNN export runs through detector.py, which avoids importing PyTorch on the
    Pi. Other formats fall back to Ultralytics.
    """

    def __init__(self, model_path: Path, threads: int) -> None:
        super().__init__(name="yolo-inference", daemon=True)
        self.model_path = model_path
        self.requests: queue.Queue = queue.Queue(maxsize=1)
        self.results: queue.Queue[InferenceResult] = queue.Queue(maxsize=1)
        self.stopped = threading.Event()
        self.state = "loading"  # loading | ready | error
        self.error = ""
        self.class_names: tuple[str, ...] = ()
        self.backend = ""
        self.fixed_imgsz: int | None = None
        self.busy = False
        self.threads = threads
        self._applied_threads = 0
        self._ncnn = None
        self._torch = None

    def submit(self, generation: int, frame: np.ndarray, confidence: float, imgsz: int) -> None:
        # Capture publishes a fresh array. Rendering writes only to the resized
        # canvas, so a reference keeps this immutable snapshot alive without copying.
        try:
            self.requests.get_nowait()
        except queue.Empty:
            pass
        try:
            self.requests.put_nowait((generation, frame, confidence, imgsz))
        except queue.Full:
            pass

    def _publish(self, result: InferenceResult) -> None:
        try:
            self.results.get_nowait()
        except queue.Empty:
            pass
        self.results.put_nowait(result)

    def _apply_threads(self) -> None:
        threads = max(1, self.threads)
        if threads == self._applied_threads:
            return
        if self._ncnn is not None:
            self._ncnn.set_threads(threads)
        elif self._torch is not None:
            # PyTorch keeps its previous default (half the cores, up to 4) unless a frugal mode asks for one.
            self._torch.set_num_threads(1 if threads == 1 else max(1, min(4, (os.cpu_count() or 2) // 2)))

        self._applied_threads = threads

    def _load(self) -> None:
        path = self.model_path
        if path.is_dir() and path.name.endswith("_ncnn_model"):
            try:
                threads = max(1, self.threads)
                self._ncnn = NcnnDetector(path, threads)
                self.class_names = self._ncnn.class_names
                self.fixed_imgsz = None if self._ncnn.dynamic else self._ncnn.imgsz
                self.backend = "NCNN"
                self._applied_threads = threads
                self._ncnn.raw(np.zeros((240, 320, 3), dtype=np.uint8))  # warm up both branches
                return
            except Exception as error:
                self._ncnn = None
                self.fixed_imgsz = None
                self._applied_threads = 0
                fallback = path.with_name(path.name.removesuffix("_ncnn_model") + ".pt")
                if not fallback.exists():
                    raise
                print(f"NCNN unavailable ({error}); falling back to {fallback.name}", file=sys.stderr)
                path = fallback

        import torch

        self._torch = torch
        self._apply_threads()

        from ultralytics import YOLO

        self.model = YOLO(str(path))
        names = getattr(self.model, "names", {})
        if isinstance(names, dict):
            self.class_names = tuple(str(name) for _, name in sorted(names.items()))
        else:
            self.class_names = tuple(str(name) for name in names)
        self.backend = "TORCH" if path.suffix == ".pt" else path.suffix.lstrip(".").upper() or "YOLO"
        # Warm up so the first real detection does not spike the frame time.
        try:
            warmup = np.zeros((320, 320, 3), dtype=np.uint8)
            self.model.predict(warmup, imgsz=320, verbose=False, rect=True)
        except Exception:
            pass

    def _predict(self, frame: np.ndarray, confidence: float, imgsz: int) -> list[tuple[int, int, int, int, str, float]]:
        if self._ncnn is not None:
            return self._ncnn.detect(frame, confidence, max_det=20, imgsz=imgsz)
        result = self.model.predict(
            frame,
            conf=confidence,
            imgsz=imgsz,
            verbose=False,
            max_det=20,
            rect=True,
            device="cpu" if self.backend == "TORCH" else None,
        )[0]
        detections: list[tuple[int, int, int, int, str, float]] = []
        if result.boxes is not None:
            names = result.names
            for box in result.boxes:
                x1, y1, x2, y2 = map(int, box.xyxy[0].tolist())
                class_id = int(box.cls[0].item())
                detections.append(
                    (x1, y1, x2 - x1, y2 - y1, str(names[class_id]), float(box.conf[0].item()))
                )
        return detections

    def run(self) -> None:
        try:
            self._load()
            self.state = "ready"
        except Exception as error:  # Model problems must not take the camera UI down.
            self.error = str(error)
            self.state = "error"
            return

        while not self.stopped.is_set():
            try:
                generation, frame, confidence, imgsz = self.requests.get(timeout=0.2)
            except queue.Empty:
                continue
            self.busy = True
            started = time.perf_counter()
            try:
                self._apply_threads()
                detections = self._predict(frame, confidence, imgsz)
                latency = (time.perf_counter() - started) * 1000
                shape = self._ncnn.input_size if self._ncnn is not None else None
                self._publish(InferenceResult(generation, detections, latency, shape))
            except Exception as error:
                self._publish(InferenceResult(generation, [], 0.0, None, str(error)))
            finally:
                self.busy = False


class RobotControlMonitor(tk.Tk):
    def __init__(self, profile: Profile, fullscreen: bool, *, kiosk: bool = False) -> None:
        super().__init__()
        self.profile = profile
        self.fullscreen = fullscreen
        self.kiosk = kiosk
        self.title("ROBOCON // PANEL MONITOR")
        self.configure(bg=BG)
        self.minsize(640, 400)
        self._init_metrics()
        self._configure_style()

        settings = load_settings()
        self.confidence = tk.DoubleVar(value=clamp(as_float(settings.get("confidence"), 0.35), 0.10, 0.95))
        self.max_aspect_ratio = tk.DoubleVar(value=clamp(as_float(settings.get("max_aspect"), 1.8), 1.1, 3.0))
        self.panel_size_mm = tk.StringVar(value=str(settings.get("panel_size_mm", "145")))
        self.calibration_distance_mm = tk.StringVar(value=str(settings.get("known_range_mm", "1000")))
        self.allowed_class = str(settings.get("allowed_class", "ALL"))
        self.inference_size = as_int(settings.get("inference_size"), profile.default_imgsz)
        if self.inference_size not in IMGSZ_CHOICES:
            self.inference_size = profile.default_imgsz
        power = str(settings.get("power_mode", profile.power)).upper()
        self.power_mode = power if power in POWER_MODES else profile.power
        self.thermal_steps = 0  # Extra steps toward ECO forced by temperature.
        self._thermal_changed_at = 0.0
        self._temperature: float | None = None
        self._next_inference = 0.0
        self.guide_enabled = bool(settings.get("guide", True))
        self.stabilize_enabled = bool(settings.get("stabilization", profile.stabilize))
        focal_length = as_float(settings.get("focal_length_px"), 0.0)
        self.focal_length_px = focal_length if focal_length > 0 else None
        self.camera_index = max(0, as_int(settings.get("camera_index"), 0))

        self.capture_mode = ""
        if profile.name == "pi" and sys.platform.startswith("linux"):
            requested = settings.get("capture_mode")
            self.capture_mode = requested if isinstance(requested, str) and requested in PI_CAPTURE else next(iter(PI_CAPTURE))
        self.capture_size = None
        self.calibration_size = settings.get("calibration_size", [profile.camera_width, profile.camera_height])

        self.detecting = True
        self.estopped = False
        # launch-pi-remote.sh sets this. With no VNC viewer attached nobody can see the
        # monitor, so camera, AI and drawing pause until someone connects.
        self.vnc_socket = os.environ.get("ROBOT_MONITOR_VNC_SOCKET", "")
        self.standby = False
        self._idle_seconds = 0
        self.tracks: list[DetectionTrack] = []
        self.visible_tracks: list[DetectionTrack] = []
        self.selected_track: DetectionTrack | None = None
        self.selected_index = 0
        self.hit_track: DetectionTrack | None = None
        self.hit_until = 0.0
        self.max_missing_frames = 3
        self.max_aspect_jump = 0.35
        self.auto_tone = tk.BooleanVar(value=bool(settings.get("auto_tone", True)))
        self.tone = PreviewTone()
        self._canvas = None

        self.camera: CameraWorker | None = None
        self._retiring_camera: CameraWorker | None = None
        self.last_seq = 0
        self._camera_stream = 0
        self._inference_generation = 0
        self.last_result: InferenceResult | None = None
        self._cam_state: tuple[bool, str] | None = None
        self._model_state = ""
        self._photo: ImageTk.PhotoImage | None = None
        self._photo_size: tuple[int, int] | None = None
        self._render_count = 0
        self._fps = 0.0
        self._fps_started = time.perf_counter()
        self._hud_due = 0.0
        self._save_job: str | None = None
        self._hint_job: str | None = None
        self._settings_visible = False
        self._closing = False
        self._last_clock = ""

        self.joystick: object | None = None
        self.controller_state = {"left": False, "right": False, "hit": False}
        self.controller_scan_at = 0.0
        self._controller_ready = False

        self.model_path, self.model_label = resolve_model()
        self.inference = InferenceWorker(self.model_path, self._effective_power().threads)

        self._build_ui()
        self._build_settings()
        self._bind_keys()
        self._apply_window_mode()
        self._paint_toggles()
        self._set_video_message("CAMERA STARTING…")
        self._apply_power()
        self._place_settings()

        self.protocol("WM_DELETE_WINDOW", self._close)
        self.inference.start()
        self._setup_controller()
        self.after(50, self._poll_controller)
        self.after(80, self._tick)
        self.after(250, self._update_clock)

    # ------------------------------------------------------------------ setup
    def _init_metrics(self) -> None:
        family = tkfont.nametofont("TkDefaultFont").actual("family") or "Helvetica"
        self.font_family = family
        screen_w = self.winfo_screenwidth()
        screen_h = self.winfo_screenheight()
        ui = clamp(min(screen_w / 1280, screen_h / 800), 0.85, 1.25)
        self.ui = ui
        self.fs_small = max(8, round(8 * ui))
        self.fs_base = max(9, round(10 * ui))
        self.fs_title = max(10, round(11 * ui))
        self.fs_big = max(11, round(13 * ui))
        self.pad = max(5, round(7 * ui))
        self.panel_width = min(360, max(280, round(screen_w * 0.42)))

    def _configure_style(self) -> None:
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(
            "TCombobox",
            fieldbackground=PANEL_ALT,
            background=PANEL_ALT,
            foreground=TEXT,
            arrowcolor=CYAN,
            bordercolor=LINE,
            padding=4,
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", PANEL_ALT)],
            selectbackground=[("readonly", PANEL_ALT)],
            selectforeground=[("readonly", TEXT)],
        )
        style.configure(
            "Vertical.TScrollbar",
            background=PANEL_ALT,
            troughcolor=PANEL,
            arrowcolor=MUTED,
            bordercolor=PANEL,
        )

    def _font(self, size: int, weight: str = "normal") -> tuple[str, int, str]:
        return (self.font_family, size, weight)

    def _label(self, parent: tk.Widget, text: str, *, color: str = TEXT, size: int | None = None,
               weight: str = "normal", bg: str | None = None, **kwargs: object) -> tk.Label:
        return tk.Label(
            parent,
            text=text,
            fg=color,
            bg=bg or parent.cget("bg"),
            font=self._font(size or self.fs_base, weight),
            **kwargs,
        )

    def _button(self, parent: tk.Widget, text: str, command: object, *,
                bg: str = PANEL_ALT, fg: str = TEXT, size: int | None = None,
                padx: int | None = None, pady: int | None = None, **kwargs: object) -> tk.Button:
        return tk.Button(
            parent,
            text=text,
            command=command,
            bg=bg,
            fg=fg,
            activebackground=bg,
            activeforeground=fg,
            relief="flat",
            bd=0,
            highlightthickness=0,
            takefocus=0,
            cursor="hand2",
            font=self._font(size or self.fs_base, "bold"),
            padx=self.pad if padx is None else padx,
            pady=max(4, self.pad - 1) if pady is None else pady,
            **kwargs,
        )

    def _accent_button(self, parent: tk.Widget, text: str, command: object, accent: str,
                       **kwargs: object) -> tk.Button:
        foreground = "#ffffff" if accent == RED else DARK
        return self._button(parent, text, command, bg=accent, fg=foreground, **kwargs)

    def _chip(self, parent: tk.Widget, text: str, color: str) -> tk.Label:
        return tk.Label(
            parent,
            text=text,
            fg=color,
            bg=PANEL_ALT,
            font=self._font(self.fs_small, "bold"),
            padx=max(4, self.pad - 2),
            pady=2,
        )

    def _build_ui(self) -> None:
        top = tk.Frame(self, bg=PANEL, highlightbackground=LINE, highlightthickness=1)
        top.pack(side="top", fill="x")

        brand = tk.Frame(top, bg=PANEL)
        brand.pack(side="left", padx=(10, 6), pady=4)
        self._label(brand, "ROBOCON", color=CYAN, size=self.fs_title, weight="bold").pack(side="left")

        right = tk.Frame(top, bg=PANEL)
        right.pack(side="right", padx=(4, 10), pady=4)
        self.controller_label = self._chip(right, "PAD ?", AMBER)
        self.controller_label.pack(side="left", padx=2)
        self.power_label = self._chip(right, "PWR --", MUTED)
        self.power_label.pack(side="left", padx=2)
        self.power_label.configure(cursor="hand2")
        self.power_label.bind("<Button-1>", lambda _event: self.cycle_power_mode())
        self.temp_label = self._chip(right, "--°C", MUTED)
        self.temp_label.pack(side="left", padx=2)
        self.clock_label = self._label(right, "", color=MUTED, size=self.fs_small, weight="bold")
        self.clock_label.pack(side="left", padx=(4, 0))

        stats = tk.Frame(top, bg=PANEL)
        stats.pack(side="left", pady=4)
        self.conn_label = self._chip(stats, "● CONNECTING", AMBER)
        self.conn_label.pack(side="left", padx=2)
        self.fps_label = self._chip(stats, "FPS --", MUTED)
        self.fps_label.pack(side="left", padx=2)
        self.ai_label = self._chip(stats, "AI LOAD", MUTED)
        self.ai_label.pack(side="left", padx=2)
        self.target_label = self._chip(stats, "TGT 0", GREEN)
        self.target_label.pack(side="left", padx=2)
        self.select_label = self._chip(stats, "SEL --", AMBER)
        self.select_label.pack(side="left", padx=2)
        self.distance_label = self._chip(stats, "DIST --", MUTED)
        self.distance_label.pack(side="left", padx=2)

        # Keep the essential status and controls visible on small HDMI panels.
        if self.winfo_screenwidth() < 1000:
            for label in (self.power_label, self.temp_label, self.clock_label,
                          self.ai_label, self.target_label, self.select_label,
                          self.distance_label):
                label.pack_forget()

        self.stage = tk.Frame(self, bg="#04070b")
        self.stage.pack(side="top", fill="both", expand=True)
        # Canvas, not a Label: a window-fitting surface whose size is bounded by the
        # stage (a Label carrying a PhotoImage grows to the image and pushes the bottom UI out).
        self.video = tk.Canvas(self.stage, bg="#04070b", highlightthickness=0, bd=0)
        self.video.pack(fill="both", expand=True)
        self._video_image_id: int | None = None
        self._video_message_id: int | None = None

        bottom = tk.Frame(self, bg=PANEL, highlightbackground=LINE, highlightthickness=1)
        bottom.pack(side="bottom", fill="x")
        buttons = tk.Frame(bottom, bg=PANEL)
        buttons.pack(fill="x", padx=4, pady=(5, 2))
        for column in range(7):
            buttons.grid_columnconfigure(column, weight=1)

        self.detect_btn = self._button(buttons, "DETECT ON", self.toggle_detection, bg=GREEN, fg=DARK)
        self.detect_btn.grid(row=0, column=0, sticky="ew", padx=2)
        self.stabilize_btn = self._button(buttons, "STAB ON", self.toggle_stabilization)
        self.stabilize_btn.grid(row=0, column=1, sticky="ew", padx=2)
        self.guide_btn = self._button(buttons, "GUIDE ON", self.toggle_guide)
        self.guide_btn.grid(row=0, column=2, sticky="ew", padx=2)
        self.ai_btn = self._button(buttons, f"AI {self.inference_size}", self.cycle_inference_size)
        self.ai_btn.grid(row=0, column=3, sticky="ew", padx=2)
        self.settings_btn = self._button(buttons, "SETTINGS", self.toggle_settings)
        self.settings_btn.grid(row=0, column=4, sticky="ew", padx=2)
        self.resume_btn = self._accent_button(buttons, "RESUME", self.resume_camera, GREEN)
        self.resume_btn.grid(row=0, column=5, sticky="ew", padx=2)
        self.resume_btn.grid_remove()
        self.stop_btn = self._accent_button(buttons, "STOP", self.emergency_stop, RED)
        self.stop_btn.grid(row=0, column=6, sticky="ew", padx=2)

        self.hint_label = self._label(
            bottom,
            "L2/R2 SELECT · A HIT · SPACE DETECT · G GUIDE · P POWER · ESC STOP",
            color=MUTED,
            size=self.fs_small,
        )
        self.hint_label.pack(fill="x", padx=8, pady=(0, 4))

    def _build_settings(self) -> None:
        # Child of the video stage, so the bottom bar (and STOP) stays reachable.
        panel = tk.Frame(self.stage, bg=PANEL, highlightbackground=LINE, highlightthickness=1)
        self.settings_panel = panel

        header = tk.Frame(panel, bg=PANEL)
        header.pack(fill="x", padx=10, pady=(8, 2))
        self._label(header, "SETTINGS", color=CYAN, size=self.fs_base, weight="bold").pack(side="left")
        self._button(header, "X", self.toggle_settings, bg=PANEL_ALT, size=self.fs_small,
                     padx=10, pady=3).pack(side="right")
        if self.kiosk:
            self._button(header, "QUIT", self._close, size=self.fs_small,
                         padx=10, pady=3).pack(side="right", padx=6)

        canvas = tk.Canvas(panel, bg=PANEL, highlightthickness=0, bd=0)
        scroll = ttk.Scrollbar(panel, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y", pady=(0, 8))
        canvas.pack(side="left", fill="both", expand=True, padx=(10, 0), pady=(0, 8))
        inner = tk.Frame(canvas, bg=PANEL)
        window = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda _event: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda event: canvas.itemconfigure(window, width=event.width))
        for widget in (canvas, inner):
            widget.bind("<Button-4>", lambda _event: canvas.yview_scroll(-1, "units"))
            widget.bind("<Button-5>", lambda _event: canvas.yview_scroll(1, "units"))
            widget.bind("<MouseWheel>", lambda event: canvas.yview_scroll(-1 if event.delta > 0 else 1, "units"))
        # Drag the empty part of the panel to scroll on a touchscreen.
        drag = {"y": 0}
        canvas.bind("<ButtonPress-1>", lambda event: drag.__setitem__("y", event.y))
        canvas.bind(
            "<B1-Motion>",
            lambda event: (
                canvas.yview_scroll(int((drag["y"] - event.y) / 18), "units"),
                drag.__setitem__("y", event.y),
            ),
        )

        # Camera selection.
        self._section(inner, "CAMERA")
        camera_row = tk.Frame(inner, bg=PANEL)
        camera_row.pack(fill="x", pady=(0, 6))
        self.camera_choice = ttk.Combobox(camera_row, values=("0", "1", "2", "3"), width=5, state="readonly")
        self.camera_choice.set(str(self.camera_index))
        self.camera_choice.pack(side="left")
        self.camera_choice.bind("<<ComboboxSelected>>", lambda _event: self.change_camera())
        self._button(camera_row, "RECONNECT", self.reconnect_camera, size=self.fs_small,
                     padx=8, pady=2).pack(side="right")

        if self.capture_mode:
            self.capture_choice = ttk.Combobox(inner, values=tuple(PI_CAPTURE), state="readonly")
            self.capture_choice.set(self.capture_mode)
            self.capture_choice.pack(fill="x")
            self.capture_choice.bind("<<ComboboxSelected>>", self._change_capture)
        self.capture_status = self._label(inner, "", color=MUTED, size=self.fs_small, anchor="w")
        self.capture_status.pack(fill="x", pady=(2, 6))

        # Confidence.
        self.confidence_title = self._section(inner, f"CONFIDENCE  {self.confidence.get():.0%}", color=AMBER)
        self._scale(inner, 0.10, 0.95, 0.05, self.confidence, self._on_confidence)

        # Aspect filter.
        self.aspect_title = self._section(inner, f"MAX ASPECT  {self.max_aspect_ratio.get():.1f} : 1", color=AMBER)
        self._scale(inner, 1.1, 3.0, 0.1, self.max_aspect_ratio, self._on_aspect)

        # AI resolution.
        self._section(inner, "AI RESOLUTION")
        resolution_row = tk.Frame(inner, bg=PANEL)
        resolution_row.pack(fill="x", pady=(0, 6))
        self.imgsz_buttons: dict[int, tk.Button] = {}
        for size in IMGSZ_CHOICES:
            button = self._button(resolution_row, str(size), lambda value=size: self.set_inference_size(value),
                                  size=self.fs_small, padx=2, pady=2)
            button.pack(side="left", expand=True, fill="x", padx=1)
            self.imgsz_buttons[size] = button

        self.input_status = self._label(inner, "", color=MUTED, size=self.fs_small, anchor="w")
        self.input_status.pack(fill="x", pady=(0, 4))

        # Power: caps AI rate, display rate and CPU threads together.
        self._section(inner, "POWER")
        power_row = tk.Frame(inner, bg=PANEL)
        power_row.pack(fill="x", pady=(0, 2))
        self.power_buttons: dict[str, tk.Button] = {}
        for name in POWER_ORDER:
            button = self._button(power_row, name, lambda value=name: self.set_power_mode(value),
                                  size=self.fs_small, padx=2, pady=2)
            button.pack(side="left", expand=True, fill="x", padx=1)
            self.power_buttons[name] = button
        self.power_detail_label = self._label(inner, "", color=MUTED, size=self.fs_small, anchor="w",
                                              justify="left")
        self.power_detail_label.pack(fill="x", pady=(0, 6))

        # Class filter (hidden for the single-class model).
        self.class_block = tk.Frame(inner, bg=PANEL)
        self.class_block.pack(fill="x")
        self._section(self.class_block, "CLASS FILTER")
        self.class_combo = ttk.Combobox(self.class_block, values=("ALL",), state="readonly")
        self.class_combo.set("ALL")
        self.class_combo.pack(fill="x", pady=(0, 6))
        self.class_combo.bind("<<ComboboxSelected>>", lambda _event: self._on_class_change())

        # Distance calibration.
        self.distance_section = self._section(inner, "DISTANCE CALIBRATION")
        distance_row = tk.Frame(inner, bg=PANEL)
        distance_row.pack(fill="x", pady=(0, 4))
        size_col = tk.Frame(distance_row, bg=PANEL)
        size_col.pack(side="left", expand=True, fill="x", padx=(0, 4))
        self._label(size_col, "PANEL (mm)", color=MUTED, size=self.fs_small, weight="bold").pack(anchor="w")
        tk.Entry(size_col, textvariable=self.panel_size_mm, **self._entry_style()).pack(fill="x", pady=(2, 0))
        range_col = tk.Frame(distance_row, bg=PANEL)
        range_col.pack(side="left", expand=True, fill="x", padx=(4, 0))
        self._label(range_col, "KNOWN (mm)", color=MUTED, size=self.fs_small, weight="bold").pack(anchor="w")
        tk.Entry(range_col, textvariable=self.calibration_distance_mm, **self._entry_style()).pack(fill="x", pady=(2, 0))
        self._accent_button(inner, "CALIBRATE SELECTED", self.calibrate_selected_target, AMBER,
                            size=self.fs_small, pady=3).pack(fill="x", pady=(2, 6))

        # Toggles.
        self.stab_check = tk.BooleanVar(value=self.stabilize_enabled)
        self.guide_check = tk.BooleanVar(value=self.guide_enabled)
        self._check(inner, "Auto shadow lift", self.auto_tone, self._schedule_save)
        self._check(inner, "Digital stabilization", self.stab_check, self._on_stab_check)
        self._check(inner, "Guide filter (middle third)", self.guide_check, self._on_guide_check)

        # Diagnostics.
        self._section(inner, "SYSTEM")
        self.model_status_label = self._label(
            inner, f"MODEL  {self.model_label}", color=MUTED, size=self.fs_small, anchor="w", justify="left"
        )
        self.model_status_label.pack(fill="x")
        self.model_error_label = self._label(
            inner, "", color=RED, size=self.fs_small, anchor="w", justify="left", wraplength=self.panel_width - 40
        )
        self.model_error_label.pack(fill="x")
        self._label(inner, f"PROFILE  {self.profile.name.upper()}",
                    color=MUTED, size=self.fs_small, anchor="w").pack(fill="x", pady=(2, 8))

        self.panel_size_mm.trace_add("write", lambda *_args: self._schedule_save())
        self.calibration_distance_mm.trace_add("write", lambda *_args: self._schedule_save())

    def _section(self, parent: tk.Widget, text: str, *, color: str = MUTED) -> tk.Label:
        label = self._label(parent, text, color=color, size=self.fs_small, weight="bold", anchor="w")
        label.pack(fill="x", pady=(4, 2))
        return label

    def _scale(self, parent: tk.Widget, low: float, high: float, resolution: float,
               variable: tk.DoubleVar, command: object) -> None:
        tk.Scale(
            parent,
            from_=low,
            to=high,
            resolution=resolution,
            orient="horizontal",
            variable=variable,
            command=command,
            bg=PANEL,
            fg=TEXT,
            troughcolor=LINE,
            activebackground=CYAN,
            highlightthickness=0,
            bd=0,
            sliderlength=max(18, round(22 * self.ui)),
            showvalue=False,
        ).pack(fill="x", pady=(0, 4))

    def _entry_style(self) -> dict:
        return {
            "bg": PANEL_ALT,
            "fg": TEXT,
            "insertbackground": TEXT,
            "relief": "flat",
            "bd": 0,
            "highlightthickness": 0,
            "font": self._font(self.fs_base, "bold"),
            "justify": "center",
        }

    def _check(self, parent: tk.Widget, text: str, variable: tk.BooleanVar, command: object) -> None:
        tk.Checkbutton(
            parent,
            text=text,
            variable=variable,
            command=command,
            bg=PANEL,
            fg=TEXT,
            activebackground=PANEL,
            activeforeground=TEXT,
            selectcolor=PANEL_ALT,
            highlightthickness=0,
            bd=0,
            anchor="w",
            font=self._font(self.fs_small, "bold"),
        ).pack(fill="x", pady=1)

    def _bind_keys(self) -> None:
        self.bind("<space>", lambda _event: self._key(self.toggle_detection))
        self.bind("<Escape>", lambda _event: self.emergency_stop())
        self.bind("<Left>", lambda _event: self._key(lambda: self.select_target(-1)))
        self.bind("<Right>", lambda _event: self._key(lambda: self.select_target(1)))
        self.bind("<Return>", lambda _event: self._key(self.hit_selected_target))
        self.bind("<Key-g>", lambda _event: self._key(self.toggle_guide))
        self.bind("<Key-s>", lambda _event: self._key(self.toggle_stabilization))
        self.bind("<Key-f>", lambda _event: self._key(self.cycle_inference_size))
        self.bind("<Key-p>", lambda _event: self._key(self.cycle_power_mode))
        self.bind("<Key-c>", lambda _event: self._key(self.calibrate_selected_target))
        self.bind("<Key-r>", lambda _event: self._key(self.resume_camera))
        if self.kiosk:
            self.bind("<Control-q>", lambda _event: self._close())
        else:
            self.bind("<F11>", lambda _event: self.toggle_fullscreen())
        self.stage.bind(
            "<Configure>",
            lambda _event: self._place_settings() if self._settings_visible else None,
        )
        self.video.bind("<Configure>", self._on_video_configure)

    def _on_video_configure(self, event: tk.Event) -> None:
        if self._video_message_id is not None:
            self.video.coords(self._video_message_id, event.width // 2, event.height // 2)

    def _key(self, action: object) -> None:
        # Do not steal keys while the operator is typing in an entry.
        if isinstance(self.focus_get(), (tk.Entry, ttk.Combobox)):
            return
        action()

    def _apply_window_mode(self) -> None:
        screen_w = self.winfo_screenwidth()
        screen_h = self.winfo_screenheight()
        if self.kiosk:
            self.overrideredirect(True)
            self._kiosk_geometry = None
            self._resize_kiosk()
            self.bind("<Map>", self._focus_kiosk)
            return
        width = min(self.profile.window[0], screen_w)
        height = min(self.profile.window[1], screen_h)
        x = max(0, (screen_w - width) // 2)
        y = max(0, (screen_h - height) // 2)
        self.geometry(f"{width}x{height}+{x}+{y}")
        if self.fullscreen:
            self.attributes("-fullscreen", True)

    def _resize_kiosk(self) -> None:
        if self._closing:
            return
        geometry = None
        try:
            result = subprocess.run(
                ["xrandr", "--current"], capture_output=True, text=True,
                timeout=1, check=True,
            )
            geometry = hdmi_geometry(result.stdout)
        except (OSError, subprocess.SubprocessError):
            pass
        if geometry is None:
            geometry = (self.winfo_screenwidth(), self.winfo_screenheight(), 0, 0)
        if geometry != self._kiosk_geometry:
            width, height, x, y = geometry
            self.geometry(f"{width}x{height}+{x}+{y}")
            self._kiosk_geometry = geometry
            print(f"Kiosk display: {width}x{height}+{x}+{y}", flush=True)
        self.after(2000, self._resize_kiosk)

    def toggle_fullscreen(self) -> None:
        self.fullscreen = not self.fullscreen
        self.attributes("-fullscreen", self.fullscreen)
        self._place_settings()

    def _focus_kiosk(self, event: tk.Event) -> None:
        if event.widget is self:
            self.focus_force()

    # ----------------------------------------------------------------- camera
    def start_camera(self, index: int) -> None:
        self._stop_camera()
        self.camera_index = max(0, index)
        self.camera_choice.set(str(self.camera_index))
        self.last_seq = 0
        self._camera_stream = 0
        self._cam_state = None
        self.tone = PreviewTone()
        self.conn_label.configure(text="● LINK", fg=AMBER)
        self._set_video_message("CAMERA CONNECTING…")

    def _stop_camera(self) -> None:
        if self.camera is not None:
            self.camera.stopped.set()
            self._retiring_camera = self.camera
            self.camera = None
        self._reset_detections()
        self.capture_size = None
        self.capture_status.configure(text="")
        self._fps = 0.0
        self._render_count = 0
        self._fps_started = time.perf_counter()

    def _reset_detections(self) -> None:
        self.tracks.clear()
        self.visible_tracks.clear()
        self.selected_track = None
        self.hit_track = None
        self._inference_generation += 1
        self.last_result = None
        self.input_status.configure(text="")
        self._next_inference = 0.0
        for pending in (self.inference.requests, self.inference.results):
            try:
                pending.get_nowait()
            except queue.Empty:
                pass

    def change_camera(self) -> None:
        if self.estopped:
            self.camera_choice.set(str(self.camera_index))
            return
        try:
            index = int(self.camera_choice.get())
        except ValueError:
            index = 0
        self.start_camera(index)
        self._schedule_save()

    def _change_capture(self, _event: tk.Event) -> None:
        choice = self.capture_choice.get()
        if choice in PI_CAPTURE and choice != self.capture_mode:
            self.capture_mode = choice
            self.reconnect_camera()
            self._schedule_save()

    def reconnect_camera(self) -> None:
        if not self.estopped:
            self.start_camera(self.camera_index)

    def _sync_camera(self, stream: int, connected: bool, message: str) -> None:
        if stream != self._camera_stream:
            self._camera_stream = stream
            self._reset_detections()
            self.tone = PreviewTone()
            self._fps = 0.0
            self._render_count = 0
            self._fps_started = time.perf_counter()
        state = (connected, message)
        if state == self._cam_state:
            return
        self._cam_state = state
        connected, message = state
        if connected:
            self.conn_label.configure(text="● LIVE", fg=GREEN)
            self._set_video_message("")
        else:
            color = AMBER if message == "CONNECTING" else RED
            short = {"CONNECTING": "LINK", "CAMERA OFFLINE": "OFFLINE", "SIGNAL LOST": "LOST"}.get(
                message, message
            )
            self.conn_label.configure(text=f"● {short}", fg=color)
            if not self.estopped:
                self._set_video_message(
                    "CAMERA OFFLINE\nCheck USB and press RECONNECT in SETTINGS."
                    if message != "CONNECTING"
                    else "CAMERA CONNECTING…"
                )

    def _set_video_message(self, text: str) -> None:
        if self._video_image_id is not None:
            self.video.delete(self._video_image_id)
            self._video_image_id = None
        self._photo = None
        self._photo_size = None
        if self._video_message_id is not None:
            self.video.delete(self._video_message_id)
            self._video_message_id = None
        if text:
            width = self.video.winfo_width()
            height = self.video.winfo_height()
            if width < 8 or height < 8:
                width, height = self.profile.window
            self._video_message_id = self.video.create_text(
                width // 2,
                height // 2,
                text=text,
                fill=MUTED,
                font=self._font(self.fs_big, "bold"),
                anchor="center",
            )

    # -------------------------------------------------------------- main loop
    def _tick(self) -> None:
        if self._closing:
            return
        if not self.estopped and not self.standby:
            self._sync_model()
            if self.camera is None and (self._retiring_camera is None or not self._retiring_camera.is_alive()):
                self._retiring_camera = None
                self.camera = CameraWorker(self.camera_index, self.profile, self.capture_mode)
                self.camera.decode_fps = self._effective_power().render_fps
                self.camera.stabilize = self.stabilize_enabled
                self.camera.start()
            if self.camera is not None:
                stream, connected, message, seq, frame = self.camera.latest()
                self._sync_camera(stream, connected, message)
                if frame is not None and seq != self.last_seq:
                    self.last_seq = seq
                    self.capture_size = [frame.shape[1], frame.shape[0]]
                    if self.detecting:
                        self._submit_inference(frame)
                    self._render(frame)
            if time.monotonic() >= self._hud_due:
                self._hud_due = time.monotonic() + 0.25
                self._update_hud()
        # The camera thread paces decoding; poll often so each new frame is drawn
        # as soon as it exists instead of waiting for a fixed timer to come round.
        delay = FRAME_POLL_MS
        if self.standby:
            delay = 500
        elif self.estopped or self.camera is None or not self._cam_state or not self._cam_state[0]:
            delay = max(delay, 100)  # Nothing to draw: wake up rarely.
        self.after(delay, self._tick)

    def _submit_inference(self, frame: np.ndarray) -> None:
        if self.inference.state != "ready":
            return
        hz = self._effective_power().ai_hz
        if hz > 0:
            if self.inference.busy or not self.inference.requests.empty():
                return
            now = time.monotonic()
            if now < self._next_inference:
                return
            self._next_inference = now + 1.0 / hz
        # PERF replaces the single pending frame even during inference.
        self.inference.submit(self._inference_generation, frame, float(self.confidence.get()), self._model_imgsz())

    def _sync_model(self) -> None:
        state = self.inference.state
        if state == self._model_state:
            return
        self._model_state = state
        if state == "ready":
            names = self.inference.class_names
            self.available_classes = names
            self.class_combo.configure(values=("ALL",) + names)
            if self.allowed_class not in ("ALL",) + names:
                self.allowed_class = "ALL"
            self.class_combo.set(self.allowed_class)
            if len(names) > 1:
                self.class_block.pack(fill="x", before=self.distance_section)
            else:
                self.class_block.pack_forget()
            self.model_error_label.configure(text="")
            self.model_status_label.configure(text=f"MODEL  {self.model_label}  ·  {self.inference.backend}")
            self._paint_toggles()
            self._refresh_choices()
        elif state == "error":
            self.model_error_label.configure(text=f"MODEL ERROR\n{self.inference.error[:180]}")
        if state == "loading":
            ai_text = "AI LOAD"
        elif state == "error":
            ai_text = "AI ERR"
        else:
            ai_text = "AI --"
        self.ai_label.configure(text=ai_text, fg=RED if state == "error" else MUTED)

    def _update_hud(self) -> None:
        self.fps_label.configure(text=f"FPS {self._fps:4.1f}")
        info = ""
        if self.camera and self.camera.connected and self.capture_size:
            w, h = self.capture_size
            info = f"{w}×{h} {self.camera.format_label} · {self.camera.decode_ms:.1f} ms"
        self.capture_status.configure(text=info)
        if self.inference.state == "ready":
            result = self.last_result
            message = ""
            detail = ""
            if result is None:
                self.ai_label.configure(text="AI --", fg=MUTED)
                if self.detecting and self.capture_size:
                    detail = f"AI {self._model_imgsz()} · waiting…"
            elif result.error:
                self.ai_label.configure(text="AI ERR", fg=RED)
                message = f"INFERENCE ERROR\n{result.error[:180]}"
            else:
                self.ai_label.configure(text=f"AI {result.latency_ms:.0f}ms", fg=MUTED)
                if result.input_size:
                    w, h = result.input_size
                    detail = f"INPUT {w}×{h} · {result.latency_ms:.0f} ms"
            self.input_status.configure(text=detail)
            if self.model_error_label.cget("text") != message:
                self.model_error_label.configure(text=message)
        count = len(self.visible_tracks)
        self.target_label.configure(text=f"TGT {count}", fg=GREEN if count else MUTED)
        if self.selected_track is not None:
            self.select_label.configure(text=f"SEL {self.selected_index + 1:02d}", fg=AMBER)
            distance = self._estimate_distance_mm(self.selected_track.w, self.selected_track.h)
            self.distance_label.configure(
                text=f"DIST {self._format_distance(distance)}",
                fg=GREEN if distance else MUTED,
            )
        else:
            self.select_label.configure(text="SEL --", fg=MUTED)
            self.distance_label.configure(text="DIST --", fg=MUTED)

    def _update_clock(self) -> None:
        if self._closing:
            return
        text = time.strftime("%H:%M:%S")
        if text != self._last_clock:
            self._last_clock = text
            self.clock_label.configure(text=text)
        self._check_viewers()
        temperature = cpu_temperature()
        self._govern_temperature(temperature)
        if temperature is not None:
            color = RED if temperature >= THERMAL_CRITICAL else AMBER if temperature >= THERMAL_HIGH else MUTED
            self.temp_label.configure(text=f"{temperature:.0f}°C", fg=color)
        self.after(1000, self._update_clock)

    # -------------------------------------------------------------- inference
    def _consume_results(self) -> None:
        try:
            result = self.inference.results.get_nowait()
        except queue.Empty:
            return
        if result.generation == self._inference_generation:
            self.last_result = result
            self._update_tracks(result.detections)

    @staticmethod
    def _iou(first: tuple[int, int, int, int], second: tuple[int, int, int, int]) -> float:
        ax, ay, aw, ah = first
        bx, by, bw, bh = second
        inter_w = max(0, min(ax + aw, bx + bw) - max(ax, bx))
        inter_h = max(0, min(ay + ah, by + bh) - max(ay, by))
        intersection = inter_w * inter_h
        union = aw * ah + bw * bh - intersection
        return intersection / union if union else 0.0

    def _update_tracks(self, detections: list[tuple[int, int, int, int, str, float]]) -> None:
        unmatched = set(range(len(self.tracks)))
        for x, y, w, h, class_name, confidence in detections:
            box = (x, y, w, h)
            candidates = [
                (
                    self._iou(
                        box,
                        (self.tracks[index].x, self.tracks[index].y,
                         self.tracks[index].w, self.tracks[index].h),
                    ),
                    index,
                )
                for index in unmatched
                if self.tracks[index].class_name == class_name
            ]
            score, index = max(candidates, default=(0.0, -1))
            aspect = max(w / max(h, 1), h / max(w, 1))
            if score >= 0.25:
                track = self.tracks[index]
                track.aspect_jump = abs(aspect - track.aspect) / max(track.aspect, 0.01) > self.max_aspect_jump
                track.x, track.y, track.w, track.h = x, y, w, h
                track.confidence = confidence
                track.aspect = aspect
                track.misses = 0
                unmatched.remove(index)
            elif len(self.tracks) < 40:
                self.tracks.append(DetectionTrack(x, y, w, h, class_name, confidence, aspect=aspect))
        for index in unmatched:
            self.tracks[index].misses += 1
        self.tracks = [track for track in self.tracks if track.misses < self.max_missing_frames]

    def _visible_tracks(self, frame_h: int) -> list[DetectionTrack]:
        selected_class = self.allowed_class
        max_ratio = float(self.max_aspect_ratio.get())
        top = ROI_TOP * frame_h
        bottom = ROI_BOTTOM * frame_h
        visible: list[DetectionTrack] = []
        for track in self.tracks:
            if track.misses >= self.max_missing_frames or track.aspect_jump:
                continue
            if selected_class != "ALL" and track.class_name != selected_class:
                continue
            if not self._is_panel_shaped(track.w, track.h, max_ratio):
                continue
            if self.guide_enabled and not (top <= track.center_y <= bottom):
                continue
            visible.append(track)
        visible.sort(key=lambda track: track.x)
        return visible

    def _sync_selection(self, visible: list[DetectionTrack]) -> None:
        if not visible:
            self.selected_track = None
            self.selected_index = 0
            self.hit_track = None
            return
        if self.selected_track in visible:
            self.selected_index = visible.index(self.selected_track)
        else:
            self.selected_index = min(self.selected_index, len(visible) - 1)
            self.selected_track = visible[self.selected_index]

    def _aimed_track(
        self, visible: list[DetectionTrack], view: View, frame_h: int, width: int
    ) -> DetectionTrack | None:
        """The panel the crosshair sits on, if the reticle is inside a detection."""
        if not self.guide_enabled:
            return None
        aim_x = width // 2
        aim_y = (view.y(ROI_TOP * frame_h) + view.y(ROI_BOTTOM * frame_h)) // 2
        aimed = None
        aimed_distance = 0.0
        for track in visible:
            x, y, w, h = view.box(track.x, track.y, track.w, track.h)
            if not (x <= aim_x <= x + w and y <= aim_y <= y + h):
                continue
            distance = (x + w / 2 - aim_x) ** 2 + (y + h / 2 - aim_y) ** 2
            if aimed is None or distance < aimed_distance:
                aimed, aimed_distance = track, distance
        return aimed

    # ------------------------------------------------------------------ draw
    def _render(self, frame: np.ndarray) -> None:
        self._consume_results()
        frame_h, frame_w = frame.shape[:2]
        width = self.video.winfo_width()
        height = self.video.winfo_height()
        if width < 64 or height < 64:
            width, height = self.profile.window

        view, (x0, y0, x1, y1) = fit_view(frame_h, frame_w, width, height)
        crop = frame[y0:y1, x0:x1]
        if crop.size == 0:
            return
        interpolation = cv2.INTER_AREA if (x1 - x0) > width else cv2.INTER_LINEAR
        # Apply the lookup table on the smaller side of the resize. A crop
        # aliases the AI input, so only the display canvas may be changed in place.
        auto_tone = self.auto_tone.get()
        if auto_tone and width > crop.shape[1]:
            crop = self.tone.apply(crop, in_place=False)
        canvas = cv2.resize(crop, (width, height), dst=self._canvas, interpolation=interpolation)
        self._canvas = canvas
        if auto_tone and width <= crop.shape[1]:
            self.tone.apply(canvas)

        visible = self._visible_tracks(frame_h)
        self.visible_tracks = visible
        self._sync_selection(visible)
        aimed = self._aimed_track(visible, view, frame_h, width)
        guide_target = aimed if aimed is not None else self.selected_track

        self._draw_guide(canvas, view, frame_h, bool(visible), aimed is not None)
        self._draw_hud(canvas, view, frame_h, frame_w, guide_target, aimed is not None)
        self._draw_targets(canvas, view, visible, aimed)

        # Let PIL read BGR directly instead of converting a full frame with OpenCV.
        image = Image.frombuffer("RGB", (width, height), np.ascontiguousarray(canvas), "raw", "BGR", 0, 1)
        # Reuse the Tk photo object; recreating it every frame is costly on a Pi.
        if self._photo is None or self._photo_size != (width, height):
            self._photo = ImageTk.PhotoImage(image)
            self._photo_size = (width, height)
            if self._video_message_id is not None:
                self.video.delete(self._video_message_id)
                self._video_message_id = None
            if self._video_image_id is not None:
                self.video.delete(self._video_image_id)
            self._video_image_id = self.video.create_image(
                0, 0, image=self._photo, anchor="nw"
            )
        else:
            self._photo.paste(image)
            if self._video_image_id is None:
                # The canvas may have lost the image item (e.g. after a message was shown).
                self._video_image_id = self.video.create_image(
                    0, 0, image=self._photo, anchor="nw"
                )

        self._render_count += 1
        now = time.perf_counter()
        elapsed = now - self._fps_started
        if elapsed >= 0.5:
            self._fps = self._render_count / elapsed
            self._render_count = 0
            self._fps_started = now

    def _draw_guide(self, canvas: np.ndarray, view: View, frame_h: int, active: bool,
                    aimed: bool) -> None:
        if not self.guide_enabled:
            return
        height, width = canvas.shape[:2]
        top = view.y(ROI_TOP * frame_h)
        bottom = view.y(ROI_BOTTOM * frame_h)
        margin = max(6, int(width * 0.035))
        color = BGR_RED if aimed else (BGR_GREEN if active else BGR_AMBER)
        cv2.rectangle(canvas, (margin, top), (width - margin, bottom), color, 1, cv2.LINE_AA)

        length = max(14, min(44, int((bottom - top) * 0.18)))
        thickness = 2
        for x, y, dx, dy in (
            (margin, top, 1, 1),
            (width - margin, top, -1, 1),
            (margin, bottom, 1, -1),
            (width - margin, bottom, -1, -1),
        ):
            cv2.line(canvas, (x, y), (x + dx * length, y), color, thickness, cv2.LINE_AA)
            cv2.line(canvas, (x, y), (x, y + dy * length), color, thickness, cv2.LINE_AA)

        font_scale = max(0.40, min(0.62, width / 1800))
        label_y = top + 18 if top > 22 else bottom - 8
        cv2.putText(canvas, "GUIDE", (margin + 8, label_y), cv2.FONT_HERSHEY_SIMPLEX,
                    font_scale, color, 1, cv2.LINE_AA)

        # Small aiming reticle in the middle of the band.
        center_x, center_y = width // 2, (top + bottom) // 2
        cv2.line(canvas, (center_x - 10, center_y), (center_x + 10, center_y), color, 1, cv2.LINE_AA)
        cv2.line(canvas, (center_x, center_y - 10), (center_x, center_y + 10), color, 1, cv2.LINE_AA)

    def _draw_hud(self, canvas: np.ndarray, view: View, frame_h: int, frame_w: int,
                  target: DetectionTrack | None, aimed: bool) -> None:
        """Fighter-style aim HUD: connector to the frame, pitch ladder, heading tape."""
        if not self.guide_enabled:
            return
        height, width = canvas.shape[:2]
        top = view.y(ROI_TOP * frame_h)
        bottom = view.y(ROI_BOTTOM * frame_h)
        cx = width // 2
        cy = (top + bottom) // 2
        focal = self.focal_length_px
        if focal is None or focal <= 0:
            focal = (frame_w / 2) / math.tan(math.radians(HUD_FALLBACK_FOV_DEG / 2))
        aim_x = frame_w / 2.0
        aim_y = (ROI_TOP + ROI_BOTTOM) / 2 * frame_h

        # Thin line from the crosshair to the target frame, so the turn is obvious.
        if target is not None:
            x, y, w, h = view.box(target.x, target.y, target.w, target.h)
            nx = min(max(cx, x), x + w)
            ny = min(max(cy, y), y + h)
            if (nx, ny) != (cx, cy):
                cv2.line(canvas, (cx, cy), (nx, ny), BGR_HUD_DIM, 1, cv2.LINE_AA)
                cv2.circle(canvas, (nx, ny), 3, BGR_HUD_DIM, 1, cv2.LINE_AA)

        # Heading tape: the caret in the middle is straight ahead, L/R are turns.
        tape_y = max(24, int(round(height * 0.045)))
        half = min(260.0, width * 0.32)
        px_per_deg = half / HUD_TAPE_RANGE_DEG
        cv2.line(canvas, (cx - int(half), tape_y), (cx + int(half), tape_y),
                 BGR_HUD, 1, cv2.LINE_AA)
        for deg in range(-int(HUD_TAPE_RANGE_DEG), int(HUD_TAPE_RANGE_DEG) + 1, 5):
            x = cx + int(round(deg * px_per_deg))
            major = deg % 15 == 0
            tick = 9 if major else 5
            cv2.line(canvas, (x, tape_y), (x, tape_y - tick), BGR_HUD, 1, cv2.LINE_AA)
            if not major:
                continue
            label = "0" if deg == 0 else (f"L{abs(deg)}" if deg < 0 else f"R{deg}")
            text_w, _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.36, 1)[0]
            cv2.putText(canvas, label, (x - text_w // 2, tape_y - tick - 4),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.36, BGR_HUD, 1, cv2.LINE_AA)
        cv2.fillConvexPoly(canvas, np.array(
            [(cx - 5, tape_y + 2), (cx + 5, tape_y + 2), (cx, tape_y + 9)], np.int32), BGR_HUD)

        # Pitch ladder around the crosshair (0° = current aim).
        for angle in (-20, -15, -10, -5, 5, 10, 15, 20):
            y = view.y(aim_y - focal * math.tan(math.radians(angle)))
            if y < 6 or y > height - 6:
                continue
            half_len = max(9, int(26 - abs(angle) * 0.7))
            cv2.line(canvas, (cx - half_len, y), (cx + half_len, y), BGR_HUD, 1, cv2.LINE_AA)
            if abs(angle) % 10 == 0:
                cv2.putText(canvas, f"{angle:+d}", (cx + half_len + 6, y + 4),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.34, BGR_HUD, 1, cv2.LINE_AA)

        if target is None:
            return
        # The target's bearing/elevation relative to the crosshair.
        target_x = target.x + target.w / 2.0
        target_y = target.y + target.h / 2.0
        azimuth = math.degrees(math.atan2(target_x - aim_x, focal))
        elevation = math.degrees(math.atan2(aim_y - target_y, focal))
        color = BGR_RED if aimed else BGR_AMBER

        marker_x = cx + int(round(clamp(azimuth, -HUD_TAPE_RANGE_DEG, HUD_TAPE_RANGE_DEG) * px_per_deg))
        cv2.fillConvexPoly(canvas, np.array(
            [(marker_x - 5, tape_y - 2), (marker_x + 5, tape_y - 2), (marker_x, tape_y - 10)],
            np.int32), color)

        marker_y = min(max(view.y(target_y), 6), height - 6)
        cv2.fillConvexPoly(canvas, np.array(
            [(cx + 36, marker_y), (cx + 46, marker_y - 5), (cx + 46, marker_y + 5)],
            np.int32), color)

        side = "0.0" if abs(azimuth) < 0.05 else f"{'L' if azimuth < 0 else 'R'}{abs(azimuth):.1f}"
        text = f"AZ {side}  EL {elevation:+.1f}"
        text_w, text_h = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, 0.42, 1)[0]
        cv2.putText(canvas, text, (cx - text_w // 2, tape_y + 16 + text_h),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.42, color, 1, cv2.LINE_AA)

    def _draw_targets(self, canvas: np.ndarray, view: View, visible: list[DetectionTrack],
                      aimed: DetectionTrack | None) -> None:
        now = time.monotonic()
        width = canvas.shape[1]
        font_scale = max(0.42, min(0.72, width / 1300))
        thickness = max(2, round(width / 480))
        for index, track in enumerate(visible):
            x, y, w, h = view.box(track.x, track.y, track.w, track.h)
            selected = track is self.selected_track
            hit = track is self.hit_track and now < self.hit_until
            color = BGR_CYAN
            box_thickness = thickness
            if selected:
                color = BGR_AMBER
                box_thickness = thickness + 1
            if track is aimed:
                # The crosshair is on this panel.
                color = BGR_RED
                box_thickness = thickness + 2
            if hit:
                color = BGR_GREEN if int(now * 12) % 2 else BGR_RED
                box_thickness = thickness + 3
            cv2.rectangle(canvas, (x, y), (x + w, y + h), color, box_thickness, cv2.LINE_AA)

            if hit:
                cv2.putText(canvas, "[ HIT! ]", (x, max(34, y - 34)), cv2.FONT_HERSHEY_DUPLEX,
                            font_scale * 1.5, color, 2, cv2.LINE_AA)

            parts = [f"ID {index + 1:02d}", f"{track.confidence:.0%}"]
            if len(getattr(self, "available_classes", ())) > 1:
                parts.insert(0, track.class_name.upper())
            distance = self._estimate_distance_mm(track.w, track.h)
            if distance is not None:
                parts.append(self._format_distance(distance))
            if selected:
                parts.append("SELECT")
            tag = "  ".join(parts)
            (text_w, text_h), _ = cv2.getTextSize(tag, cv2.FONT_HERSHEY_SIMPLEX, font_scale, 1)
            tag_h = text_h + 8
            tag_y = max(0, y - tag_h)
            tag_x = max(0, min(x, width - text_w - 12))
            cv2.rectangle(canvas, (tag_x, tag_y), (tag_x + text_w + 10, tag_y + tag_h), color, -1)
            cv2.putText(canvas, tag, (tag_x + 5, tag_y + text_h + 4), cv2.FONT_HERSHEY_SIMPLEX,
                        font_scale, DARK_BGR, 1, cv2.LINE_AA)
        if self.hit_track is not None and now >= self.hit_until:
            self.hit_track = None

    # -------------------------------------------------------------- controls
    def select_target(self, direction: int) -> None:
        if not self.visible_tracks:
            return
        self.selected_index = (self.selected_index + direction) % len(self.visible_tracks)
        self.selected_track = self.visible_tracks[self.selected_index]
        self._update_hud()

    def hit_selected_target(self) -> None:
        if self.selected_track is None:
            self._flash_hint("NO TARGET SELECTED", RED)
            return
        self.hit_track = self.selected_track
        self.hit_until = time.monotonic() + 1.4
        self._flash_hint(f"HIT  ID {self.selected_index + 1:02d}", GREEN)

    def _flash_hint(self, text: str, color: str) -> None:
        if self._hint_job is not None:
            try:
                self.after_cancel(self._hint_job)
            except tk.TclError:
                pass
        self.hint_label.configure(text=text, fg=color)
        self._hint_job = self.after(
            1400,
            lambda: self.hint_label.configure(
                text="L2/R2 SELECT · A HIT · SPACE DETECT · G GUIDE · P POWER · ESC STOP", fg=MUTED
            ),
        )

    def toggle_detection(self) -> None:
        self.detecting = not self.detecting
        if not self.detecting:
            self._reset_detections()
        self._paint_toggles()

    def toggle_guide(self) -> None:
        self.guide_enabled = not self.guide_enabled
        self.guide_check.set(self.guide_enabled)
        self._paint_toggles()
        self._schedule_save()

    def toggle_stabilization(self) -> None:
        self.stabilize_enabled = not self.stabilize_enabled
        if self.camera is not None:
            self.camera.stabilize = self.stabilize_enabled
        self.stab_check.set(self.stabilize_enabled)
        self._paint_toggles()
        self._schedule_save()

    def _paint_toggles(self) -> None:
        self._paint(self.detect_btn, self.detecting, "DETECT ON", "DETECT OFF", GREEN)
        self._paint(self.stabilize_btn, self.stabilize_enabled, "STAB ON", "STAB OFF", CYAN)
        self._paint(self.guide_btn, self.guide_enabled, "GUIDE ON", "GUIDE OFF", CYAN)
        self.ai_btn.configure(text=f"AI {self._model_imgsz()}")

    def _model_imgsz(self) -> int:
        return self.inference.fixed_imgsz or self.inference_size

    @staticmethod
    def _paint(button: tk.Button, enabled: bool, on_text: str, off_text: str, color: str) -> None:
        button.configure(
            text=on_text if enabled else off_text,
            bg=color if enabled else PANEL_ALT,
            fg=DARK if enabled else TEXT,
            activebackground=color if enabled else PANEL_ALT,
            activeforeground=DARK if enabled else TEXT,
        )

    def set_inference_size(self, size: int) -> None:
        if size not in IMGSZ_CHOICES:
            return
        if self.inference.fixed_imgsz:
            self._flash_hint(f"NCNN MODEL IS FIXED AT {self.inference.fixed_imgsz}px "
                             "(export_pi_model.py --imgsz)", AMBER)
            return
        if size == self.inference_size:
            return
        self.inference_size = size
        self._reset_detections()
        self.ai_btn.configure(text=f"AI {size}")
        self._refresh_choices()
        self._schedule_save()

    def cycle_inference_size(self) -> None:
        try:
            index = IMGSZ_CHOICES.index(self.inference_size)
        except ValueError:
            index = 0
        self.set_inference_size(IMGSZ_CHOICES[(index + 1) % len(IMGSZ_CHOICES)])

    # ------------------------------------------------------------------ power
    def _effective_power(self) -> PowerMode:
        index = min(len(POWER_ORDER) - 1, POWER_ORDER.index(self.power_mode) + self.thermal_steps)
        mode = POWER_MODES[POWER_ORDER[index]]
        render = min(mode.render_fps, self.profile.render_fps)
        hz = mode.ai_hz
        if self._temperature is not None and self._temperature >= THERMAL_CRITICAL:
            hz = 1.0  # Last resort before the firmware throttles the CPU clock.
        return PowerMode(mode.name, hz, render, mode.threads)

    def _apply_power(self) -> None:
        mode = self._effective_power()
        self.inference.threads = mode.threads
        if self.camera is not None:
            self.camera.decode_fps = mode.render_fps
        self._next_inference = 0.0
        hot = self.thermal_steps > 0 or (mode.ai_hz == 1.0 and POWER_MODES[mode.name].ai_hz != 1.0)
        text = f"PWR {mode.name}" + (" ▼HOT" if hot else "")
        color = RED if hot else {"PERF": CYAN, "BAL": GREEN, "ECO": AMBER}[mode.name]
        self.power_label.configure(text=text, fg=color)
        rate = "max" if mode.ai_hz <= 0 else f"{mode.ai_hz:g}/s"
        detail = f"AI {rate} · VIEW {mode.render_fps} fps · {mode.threads} thread{'s' if mode.threads > 1 else ''}"
        if hot:
            detail += f"\nTHERMAL: lowered from {self.power_mode}"
        self.power_detail_label.configure(text=detail, fg=RED if hot else MUTED)
        self._refresh_choices()

    def set_power_mode(self, name: str) -> None:
        if name not in POWER_MODES:
            return
        self.power_mode = name
        self._apply_power()
        self._schedule_save()

    def cycle_power_mode(self) -> None:
        index = POWER_ORDER.index(self.power_mode)
        self.set_power_mode(POWER_ORDER[(index + 1) % len(POWER_ORDER)])
        self._flash_hint(f"POWER {self.power_mode}", CYAN)

    def _check_viewers(self) -> None:
        if not self.vnc_socket or self.estopped:
            return
        viewers = vnc_viewer_count(self.vnc_socket)
        if viewers is None:
            return
        if viewers:
            self._idle_seconds = 0
            if self.standby:
                self.standby = False
                self._cam_state = None
                self.conn_label.configure(text="● LINK", fg=AMBER)
                self._set_video_message("CAMERA CONNECTING…")
            return
        self._idle_seconds += 1
        if not self.standby and self._idle_seconds >= 5:
            self.standby = True
            self._stop_camera()
            self.conn_label.configure(text="● STANDBY", fg=MUTED)
            self._set_video_message("STANDBY\nNo viewer connected — camera and AI are paused")
            self.ai_label.configure(text="AI --", fg=MUTED)

    def _govern_temperature(self, temperature: float | None) -> None:
        """Steps toward ECO when hot, back toward the chosen mode once it cools."""
        previous = (self.thermal_steps, self._temperature is not None and self._temperature >= THERMAL_CRITICAL)
        self._temperature = temperature
        if temperature is None:
            return
        now = time.monotonic()
        limit = len(POWER_ORDER) - 1 - POWER_ORDER.index(self.power_mode)
        if temperature >= THERMAL_HIGH and self.thermal_steps < limit and now - self._thermal_changed_at >= 10:
            self.thermal_steps += 1
            self._thermal_changed_at = now
        elif temperature <= THERMAL_LOW and self.thermal_steps > 0 and now - self._thermal_changed_at >= 20:
            self.thermal_steps -= 1
            self._thermal_changed_at = now
        if (self.thermal_steps, temperature >= THERMAL_CRITICAL) != previous:
            self._apply_power()

    def _refresh_choices(self) -> None:
        fixed = self.inference.fixed_imgsz
        for size, button in self.imgsz_buttons.items():
            active = size == self._model_imgsz()
            enabled = fixed is None or active
            button.configure(state="normal" if enabled else "disabled",
                             bg=CYAN if active else PANEL_ALT, fg=DARK if active else TEXT,
                             activebackground=CYAN if active else PANEL_ALT,
                             activeforeground=DARK if active else TEXT)
        for name, button in self.power_buttons.items():
            active = name == self.power_mode
            button.configure(bg=GREEN if active else PANEL_ALT, fg=DARK if active else TEXT,
                             activebackground=GREEN if active else PANEL_ALT,
                             activeforeground=DARK if active else TEXT)

    def _on_confidence(self, value: str) -> None:
        try:
            confidence = float(value)
        except ValueError:
            return
        self.confidence_title.configure(text=f"CONFIDENCE  {confidence:.0%}")
        self._reset_detections()
        self._schedule_save()

    def _on_aspect(self, value: str) -> None:
        try:
            aspect = float(value)
        except ValueError:
            return
        self.aspect_title.configure(text=f"MAX ASPECT  {aspect:.1f} : 1")
        self._schedule_save()

    def _on_stab_check(self) -> None:
        self.stabilize_enabled = bool(self.stab_check.get())
        if self.camera is not None:
            self.camera.stabilize = self.stabilize_enabled
        self._paint_toggles()
        self._schedule_save()

    def _on_guide_check(self) -> None:
        self.guide_enabled = bool(self.guide_check.get())
        self._paint_toggles()
        self._schedule_save()

    def _on_class_change(self) -> None:
        self.allowed_class = self.class_combo.get() or "ALL"
        self._schedule_save()

    # --------------------------------------------------------------- distance
    def _measurement_mm(self, value: tk.StringVar) -> float | None:
        result = as_float(value.get(), 0.0)
        return result if result > 0 else None

    def calibrate_selected_target(self) -> None:
        if self.selected_track is None:
            self._flash_hint("DISTANCE: NO TARGET TO CALIBRATE", RED)
            return
        panel_size = self._measurement_mm(self.panel_size_mm)
        known_range = self._measurement_mm(self.calibration_distance_mm)
        if panel_size is None or known_range is None:
            self._flash_hint("DISTANCE: ENTER VALID mm VALUES", RED)
            return
        pixel_side = float(np.sqrt(self.selected_track.w * self.selected_track.h))
        if pixel_side < 2:
            self._flash_hint("DISTANCE: TARGET TOO SMALL", RED)
            return
        self.focal_length_px = pixel_side * known_range / panel_size
        self.calibration_size = self.capture_size
        self._flash_hint(f"CALIBRATED  {self._format_distance(known_range)}", GREEN)
        self._schedule_save()

    def _estimate_distance_mm(self, width: int, height: int) -> float | None:
        panel_size = self._measurement_mm(self.panel_size_mm)
        if self.focal_length_px is None or panel_size is None or width <= 0 or height <= 0:
            return None
        pixel_side = float(np.sqrt(width * height))
        # A different camera mode can crop the sensor. Do not silently reuse
        # pixel calibration until the original size is restored or recalibrated.
        if self.capture_size != self.calibration_size:
            return None
        return self.focal_length_px * panel_size / pixel_side

    @staticmethod
    def _format_distance(distance_mm: float | None) -> str:
        if distance_mm is None:
            return "--"
        return f"{distance_mm / 1000:.2f} m" if distance_mm >= 1000 else f"{distance_mm:.0f} mm"

    @staticmethod
    def _is_panel_shaped(width: int, height: int, max_ratio: float) -> bool:
        if width <= 0 or height <= 0:
            return False
        return max(width / height, height / width) <= max_ratio

    # ------------------------------------------------------------------ stop
    def emergency_stop(self) -> None:
        if self.estopped:
            return
        self.estopped = True
        self._stop_camera()
        self.conn_label.configure(text="● STOPPED", fg=RED)
        self._set_video_message("EMERGENCY STOP\nCamera feed paused — press RESUME")
        self.fps_label.configure(text="FPS --")
        self.ai_label.configure(text="AI --", fg=MUTED)
        self.target_label.configure(text="TGT 0", fg=MUTED)
        self.select_label.configure(text="SEL --", fg=MUTED)
        self.distance_label.configure(text="DIST --", fg=MUTED)
        self.resume_btn.grid()
        self._flash_hint("EMERGENCY STOP — camera paused", RED)

    def resume_camera(self) -> None:
        if not self.estopped:
            return
        self.estopped = False
        self.resume_btn.grid_remove()
        self._cam_state = None
        self.start_camera(self.camera_index)
        self._flash_hint("CAMERA RESUMED", GREEN)

    # -------------------------------------------------------------- settings
    def toggle_settings(self) -> None:
        self._settings_visible = not self._settings_visible
        if self._settings_visible:
            self._place_settings()
            self.settings_panel.lift()
        else:
            self.settings_panel.place_forget()

    def _place_settings(self) -> None:
        stage_w = self.stage.winfo_width()
        stage_h = self.stage.winfo_height()
        if stage_w < 64 or stage_h < 64:
            stage_w, stage_h = self.profile.window
        width = min(self.panel_width, max(240, stage_w - 16))
        height = max(200, stage_h - 16)
        self.settings_panel.place(relx=1.0, x=-8, y=8, anchor="ne", width=width, height=height)
        if not self._settings_visible:
            self.settings_panel.place_forget()

    def _schedule_save(self) -> None:
        if self._save_job is not None:
            try:
                self.after_cancel(self._save_job)
            except tk.TclError:
                pass
        self._save_job = self.after(800, self._save_settings)

    def _save_settings(self) -> None:
        self._save_job = None
        data = {
            "confidence": round(float(self.confidence.get()), 3),
            "allowed_class": self.allowed_class,
            "max_aspect": round(float(self.max_aspect_ratio.get()), 2),
            "inference_size": self.inference_size,
            "power_mode": self.power_mode,
            "guide": self.guide_enabled,
            "stabilization": self.stabilize_enabled,
            "auto_tone": self.auto_tone.get(),
            "panel_size_mm": self.panel_size_mm.get(),
            "known_range_mm": self.calibration_distance_mm.get(),
            "focal_length_px": self.focal_length_px,
            "camera_index": self.camera_index,
            "capture_mode": self.capture_mode,
            "calibration_size": self.calibration_size,
        }
        try:
            SETTINGS_PATH.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        except OSError:
            pass

    # ------------------------------------------------------------ controller
    def _setup_controller(self) -> None:
        if pygame is None:
            self.controller_label.configure(text="PAD --", fg=RED)
            return
        try:
            pygame.display.init()  # SDL requires video initialization for its event queue.
            pygame.joystick.init()
            self._controller_ready = True
        except pygame.error:
            self.controller_label.configure(text="PAD ERR", fg=RED)

    def _poll_controller(self) -> None:
        if self._closing:
            return
        if self._controller_ready:
            try:
                for event in pygame.event.get():
                    if (
                        event.type == pygame.JOYDEVICEREMOVED
                        and self.joystick is not None
                        and event.instance_id == self.joystick.get_instance_id()
                    ):
                        self.joystick.quit()
                        self.joystick = None
                        self.controller_scan_at = 0.0
                now = time.monotonic()
                if self.joystick is None or not self.joystick.get_init():
                    if now >= self.controller_scan_at:
                        self.controller_scan_at = now + 1.0
                        if pygame.joystick.get_count():
                            self.joystick = pygame.joystick.Joystick(0)
                            self.joystick.init()
                            self.controller_state.update(left=False, right=False, hit=False)
                            self.controller_label.configure(text="PAD ●", fg=GREEN)
                        else:
                            self.controller_label.configure(text="PAD ?", fg=AMBER)
                if self.joystick is not None and self.joystick.get_init():
                    # Pro Controller / SDL mapping: A=1, ZL/L2=6, ZR/R2=7.
                    # Some drivers expose the triggers as axes 4 and 5.
                    left = self._controller_button(6) or self._controller_trigger_axis(4)
                    right = self._controller_button(7) or self._controller_trigger_axis(5)
                    hit = self._controller_button(1)
                    self._controller_edge("left", left, lambda: self.select_target(-1))
                    self._controller_edge("right", right, lambda: self.select_target(1))
                    self._controller_edge("hit", hit, self.hit_selected_target)
            except pygame.error:
                self.joystick = None
                self.controller_label.configure(text="PAD ?", fg=AMBER)
        self.after(50, self._poll_controller)

    def _controller_button(self, index: int) -> bool:
        return bool(
            self.joystick is not None
            and self.joystick.get_numbuttons() > index
            and self.joystick.get_button(index)
        )

    def _controller_trigger_axis(self, index: int) -> bool:
        if self.joystick is None or self.joystick.get_numaxes() <= index:
            return False
        return self.joystick.get_axis(index) > 0.55

    def _controller_edge(self, name: str, pressed: bool, action: object) -> None:
        was_pressed = self.controller_state[name]
        self.controller_state[name] = pressed
        if pressed and not was_pressed:
            action()

    # ----------------------------------------------------------------- close
    def _close(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._save_settings()
        self._stop_camera()
        self.inference.stopped.set()
        if self._retiring_camera is not None:
            self._retiring_camera.join(timeout=0.6)
        if self.inference.is_alive():
            # A 960px NCNN pass can still be in native code when Tk closes.
            self.inference.join(timeout=4.0 if self.inference.busy else 0.3)
        if pygame is not None:
            try:
                pygame.quit()
            except pygame.error:
                pass
        self.destroy()


def main() -> None:
    parser = argparse.ArgumentParser(description="Robot Control Monitor")
    parser.add_argument("--profile", choices=("auto", "desktop", "pi"), default="auto")
    parser.add_argument("--camera", type=int, default=None)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--fullscreen", action="store_true")
    mode.add_argument("--windowed", action="store_true")
    mode.add_argument("--kiosk", action="store_true", help="cover the X screen without a window manager")
    args = parser.parse_args()

    profile = detect_profile(args.profile)
    fullscreen = profile.fullscreen or args.fullscreen
    if args.windowed:
        fullscreen = False

    # One thread is the most CPU-efficient for these small images (measured on a Pi 4).
    if profile.name == "pi":
        cv2.setNumThreads(1)

    if sys.platform.startswith("linux") and not os.environ.get("DISPLAY"):
        parser.exit(1, "No X display. On Raspberry Pi OS Lite, run ./launch-pi.sh from the local console.\n")
    app = RobotControlMonitor(profile, fullscreen, kiosk=args.kiosk)
    if args.camera is not None:
        app.camera_index = max(0, args.camera)
        app.camera_choice.set(str(app.camera_index))
    try:
        app.mainloop()
    except KeyboardInterrupt:
        app._close()


if __name__ == "__main__":
    main()
