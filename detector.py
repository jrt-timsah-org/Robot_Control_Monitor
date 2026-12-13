"""Lightweight YOLO detector for an Ultralytics NCNN export.

Runs `models/robot_panel/best_ncnn_model/` with the `ncnn` package only, so the
Raspberry Pi does not have to import PyTorch or Ultralytics at all. The
pre/post-processing matches Ultralytics' rectangular letterbox and NMS.
"""

from __future__ import annotations

import hashlib
import math
from pathlib import Path

import cv2
import numpy as np

Detection = tuple[int, int, int, int, str, float]

# Only the bundled YOLO graph has these verified pre-reshape feature maps.
# Each tuple contains stride, class logits and four 16-bin box distributions.
_HEADS = ((8, "203", "184"), (16, "209", "190"), (32, "215", "196"))
_BINS = np.arange(16, dtype=np.float32)
IMGSZ_CHOICES = (256, 320, 480, 640, 960)


def read_metadata(model_dir: Path) -> tuple[tuple[str, ...], int]:
    """Reads class names and the export size from Ultralytics' metadata.yaml without PyYAML."""
    names: dict[int, str] = {}
    imgsz = 320
    try:
        lines = (model_dir / "metadata.yaml").read_text(encoding="utf-8").splitlines()
    except OSError:
        return ("object",), imgsz
    section = ""
    sizes: list[int] = []
    for line in lines:
        if not line.startswith((" ", "\t", "-")):
            section = line.split(":", 1)[0]
            value = line.split(":", 1)[1].strip() if ":" in line else ""
            if section == "imgsz" and value.startswith("["):
                sizes = [int(part) for part in value.strip("[]").split(",") if part.strip().isdigit()]
            continue
        item = line.strip()
        if section == "names":
            key, _, value = item.partition(":")
            if key.strip().isdigit():
                names[int(key)] = value.strip().strip("'\"")
        elif section == "imgsz" and item.lstrip("- ").isdigit():
            sizes.append(int(item.lstrip("- ")))
    if sizes:
        imgsz = max(sizes)
    return tuple(names[index] for index in sorted(names)) or ("object",), imgsz


class NcnnDetector:
    def __init__(self, model_dir: Path, threads: int = 2) -> None:
        import ncnn

        self._ncnn = ncnn
        self._model_dir = model_dir
        self._nets = {}
        self.set_threads(threads)
        param = model_dir / "model.ncnn.param"
        # raw() retains the original fixed-grid export for comparison and custom graphs.
        self.class_names, self.imgsz = read_metadata(model_dir)
        self.input_name = self.net.input_names()[0]
        self.output_name = self.net.output_names()[0]
        self.dynamic = hashlib.sha256(param.read_bytes()).hexdigest() == (
            "9111206e330f1c3cdf5ea3e17b7f2a1318fa8e6089a4512afb3602c2a7eb03a2"
        )
        self.input_size = (self.imgsz, self.imgsz)
        self._padded = np.full((self.imgsz, self.imgsz, 3), 114, np.uint8)
        self._content_size = None

    def set_threads(self, threads: int) -> None:
        # NCNN packs convolution weights for the load-time thread count.
        # Lazily build one network per power setting on the inference thread.
        threads = max(1, threads)
        if threads not in self._nets:
            net = self._ncnn.Net()
            net.opt.num_threads = threads
            net.opt.use_vulkan_compute = False
            param = self._model_dir / "model.ncnn.param"
            weights = self._model_dir / "model.ncnn.bin"
            if net.load_param(str(param)) != 0 or net.load_model(str(weights)) != 0:
                raise RuntimeError(f"Could not load NCNN model from {self._model_dir}")
            self._nets[threads] = net
        self.net = self._nets[threads]

    def letterbox(self, frame: np.ndarray, size: int | None = None) -> tuple[np.ndarray, float, int, int]:
        """Use a square for the original graph, or minimal stride-aligned padding."""
        imgsz = self.imgsz if size is None else size
        height, width = frame.shape[:2]
        ratio = imgsz / max(height, width)
        new_w, new_h = max(1, round(width * ratio)), max(1, round(height * ratio))
        pad_w, pad_h = imgsz - new_w, imgsz - new_h
        if size is not None:
            pad_w, pad_h = pad_w % 32, pad_h % 32
        left, top = pad_w // 2, pad_h // 2
        out_w, out_h = new_w + pad_w, new_h + pad_h
        if (out_w, out_h) == (width, height) and not (pad_w or pad_h):
            return np.ascontiguousarray(frame), ratio, left, top
        if self._padded.shape[:2] != (out_h, out_w):
            self._padded = np.empty((out_h, out_w, 3), np.uint8)
            self._content_size = None
        if self._content_size != (new_w, new_h):
            if pad_w or pad_h:
                self._padded.fill(114)
            self._content_size = (new_w, new_h)
        cv2.resize(frame, (new_w, new_h), dst=self._padded[top:top + new_h, left:left + new_w])
        return self._padded, ratio, left, top

    def _prepare(self, frame: np.ndarray, size: int | None = None):
        ncnn = self._ncnn
        image, ratio, left, top = self.letterbox(frame, size)
        height, width = image.shape[:2]
        self.input_size = (width, height)
        mat = ncnn.Mat.from_pixels(image, ncnn.Mat.PixelType.PIXEL_BGR2RGB, width, height)
        mat.substract_mean_normalize([], [1 / 255.0] * 3)
        extractor = self.net.create_extractor()
        if extractor.input(self.input_name, mat) != 0:
            raise RuntimeError("NCNN input failed")
        return extractor, ratio, left, top

    @staticmethod
    def _extract(extractor, name: str) -> np.ndarray:
        status, output = extractor.extract(name)
        if status != 0:
            raise RuntimeError(f"NCNN extraction failed for {name}: {status}")
        # The buffer holds a reference to the NCNN Mat. Gather only selected
        # cells, without copying whole 64-channel box maps at high resolution.
        return np.asarray(output)

    def raw(self, frame: np.ndarray) -> tuple[np.ndarray, float, int, int]:
        """Returns the model output, shaped (4 + classes, anchors), and the letterbox."""
        extractor, ratio, left, top = self._prepare(frame)
        return self._extract(extractor, self.output_name), ratio, left, top

    def _candidates(self, extractor, confidence: float) -> np.ndarray:
        """Decode only confident cells, bypassing the fixed 320px grid and reshapes."""
        if confidence >= 1:
            return np.empty((5, 0), np.float32)
        threshold = math.log(confidence / (1 - confidence)) if confidence > 0 else -math.inf
        chunks = []
        for stride, score_name, box_name in _HEADS:
            logits = self._extract(extractor, score_name)[0]
            y, x = np.nonzero(logits > threshold)
            if not x.size:
                continue
            scores = 1 / (1 + np.exp(-np.clip(logits[y, x], -80, 80)))
            # NCNN evaluates this box branch only if this scale had candidates.
            features = self._extract(extractor, box_name)
            if features.shape != (64, *logits.shape):
                raise RuntimeError(f"Unexpected NCNN box shape: {features.shape}")
            bins = features[:, y, x].reshape(4, 16, -1)
            weights = np.exp(bins - bins.max(axis=1, keepdims=True))
            distances = (weights * _BINS[None, :, None]).sum(axis=1) / weights.sum(axis=1)
            lft, top, right, bottom = distances
            cx = x.astype(np.float32) + 0.5 + (right - lft) * 0.5
            cy = y.astype(np.float32) + 0.5 + (bottom - top) * 0.5
            chunks.append(np.stack((cx * stride, cy * stride, (lft + right) * stride,
                                    (top + bottom) * stride, scores)))
        return np.concatenate(chunks, axis=1) if chunks else np.empty((5, 0), np.float32)

    def detect(self, frame: np.ndarray, confidence: float,
               iou: float = 0.7, max_det: int = 20, *, imgsz: int | None = None) -> list[Detection]:
        if self.dynamic:
            size = self.imgsz if imgsz is None else imgsz
            if size not in IMGSZ_CHOICES:
                raise ValueError(f"Unsupported NCNN resolution: {size}")
            extractor, ratio, left, top = self._prepare(frame, size)
            candidates = self._candidates(extractor, confidence)
            if not candidates.shape[1]:
                return []
            cx, cy, w, h, scores = candidates
            classes = None
        else:
            prediction, ratio, left, top = self.raw(frame)
            scores_all = prediction[4:]
            classes = scores_all.argmax(0) if len(scores_all) > 1 else None
            scores = scores_all.max(0) if classes is not None else scores_all[0]
            keep = scores > confidence
            if not keep.any():
                return []
            if classes is not None:
                classes = classes[keep]
            cx, cy, w, h = prediction[:4, keep]
            scores = scores[keep]
        x = (cx - w / 2 - left) / ratio
        y = (cy - h / 2 - top) / ratio
        boxes = np.stack([x, y, w / ratio, h / ratio], axis=1)

        frame_h, frame_w = frame.shape[:2]
        shifted = boxes
        if classes is not None:
            shifted = boxes.copy()
            stride = np.ptp(boxes[:, 0]) + boxes[:, 2].max() + 1
            shifted[:, 0] += classes * stride
        # top_k limits candidates BEFORE suppression. Dense duplicates of one
        # panel must not displace the remaining panels from consideration.
        order = cv2.dnn.NMSBoxes(shifted.tolist(), scores.tolist(), confidence, iou)
        detections: list[Detection] = []
        for index in np.asarray(order).reshape(-1):
            if len(detections) >= max_det:
                break
            bx, by, bw, bh = boxes[index]
            x1 = int(max(0.0, min(frame_w, bx)))
            y1 = int(max(0.0, min(frame_h, by)))
            x2 = int(max(0.0, min(frame_w, bx + bw)))
            y2 = int(max(0.0, min(frame_h, by + bh)))
            if x2 <= x1 or y2 <= y1:
                continue
            label = classes[index] if classes is not None else 0
            name = self.class_names[label] if label < len(self.class_names) else str(label)
            detections.append((x1, y1, x2 - x1, y2 - y1, name, float(scores[index])))
        return detections
