"""Lightweight YOLO detector for an Ultralytics NCNN export.

Runs `models/robot_panel/best_ncnn_model/` with the `ncnn` package only, so the
Raspberry Pi does not have to import PyTorch or Ultralytics at all. The
pre/post-processing matches Ultralytics' rectangular letterbox and NMS.
"""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np

Detection = tuple[int, int, int, int, str, float]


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
        self.net = ncnn.Net()
        self.net.opt.num_threads = threads
        self.net.opt.use_vulkan_compute = False
        param = model_dir / "model.ncnn.param"
        weights = model_dir / "model.ncnn.bin"
        if self.net.load_param(str(param)) != 0 or self.net.load_model(str(weights)) != 0:
            raise RuntimeError(f"Could not load NCNN model from {model_dir}")
        # Ultralytics bakes the anchor grid into the NCNN graph, so the input must be
        # exactly the exported square size.
        self.class_names, self.imgsz = read_metadata(model_dir)
        self.input_name = self.net.input_names()[0]
        self.output_name = self.net.output_names()[0]

    def set_threads(self, threads: int) -> None:
        self.net.opt.num_threads = max(1, threads)

    def letterbox(self, frame: np.ndarray) -> tuple[np.ndarray, float, int, int]:
        """Scales the long side to the model size and pads the rest, centered."""
        imgsz = self.imgsz
        height, width = frame.shape[:2]
        ratio = min(imgsz / height, imgsz / width)
        new_w, new_h = int(round(width * ratio)), int(round(height * ratio))
        pad_w, pad_h = imgsz - new_w, imgsz - new_h
        left, top = int(round(pad_w / 2 - 0.1)), int(round(pad_h / 2 - 0.1))
        if (new_w, new_h) != (width, height):
            frame = cv2.resize(frame, (new_w, new_h), interpolation=cv2.INTER_LINEAR)
        if pad_w or pad_h:
            frame = cv2.copyMakeBorder(frame, top, pad_h - top, left, pad_w - left,
                                       cv2.BORDER_CONSTANT, value=(114, 114, 114))
        return np.ascontiguousarray(frame), ratio, left, top

    def raw(self, frame: np.ndarray) -> tuple[np.ndarray, float, int, int]:
        """Returns the model output, shaped (4 + classes, anchors), and the letterbox."""
        ncnn = self._ncnn
        image, ratio, left, top = self.letterbox(frame)
        height, width = image.shape[:2]
        mat = ncnn.Mat.from_pixels(image, ncnn.Mat.PixelType.PIXEL_BGR2RGB, width, height)
        mat.substract_mean_normalize([], [1 / 255.0] * 3)
        extractor = self.net.create_extractor()
        extractor.input(self.input_name, mat)
        _, output = extractor.extract(self.output_name)
        return np.array(output), ratio, left, top

    def detect(self, frame: np.ndarray, confidence: float,
               iou: float = 0.7, max_det: int = 20) -> list[Detection]:
        prediction, ratio, left, top = self.raw(frame)
        scores_all = prediction[4:]
        if scores_all.shape[0] == 1:
            scores = scores_all[0]
            classes = np.zeros(scores.shape, dtype=np.intp)
        else:
            classes = scores_all.argmax(0)
            scores = scores_all[classes, np.arange(scores_all.shape[1])]
        keep = scores >= confidence
        if not keep.any():
            return []
        cx, cy, w, h = prediction[:4, keep]
        scores, classes = scores[keep], classes[keep]
        x = (cx - w / 2 - left) / ratio
        y = (cy - h / 2 - top) / ratio
        boxes = np.stack([x, y, w / ratio, h / ratio], axis=1)

        # Class-aware NMS, like Ultralytics: offset boxes so classes never overlap.
        offset = classes[:, None] * 4096.0
        shifted = boxes.copy()
        shifted[:, :2] += offset
        order = cv2.dnn.NMSBoxes(shifted.tolist(), scores.tolist(), confidence, iou, top_k=max_det)
        frame_h, frame_w = frame.shape[:2]
        detections: list[Detection] = []
        for index in np.asarray(order).reshape(-1)[:max_det]:
            bx, by, bw, bh = boxes[index]
            x1 = int(max(0.0, min(frame_w, bx)))
            y1 = int(max(0.0, min(frame_h, by)))
            x2 = int(max(0.0, min(frame_w, bx + bw)))
            y2 = int(max(0.0, min(frame_h, by + bh)))
            name = self.class_names[classes[index]] if classes[index] < len(self.class_names) else str(classes[index])
            detections.append((x1, y1, x2 - x1, y2 - y1, name, float(scores[index])))
        return detections
