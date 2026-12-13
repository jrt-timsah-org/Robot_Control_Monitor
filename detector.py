"""Lightweight YOLO detector for an Ultralytics NCNN export.

Runs `models/robot_panel/best_ncnn_model/` with the `ncnn` package only, so the
Raspberry Pi does not have to import PyTorch or Ultralytics at all. The
pre/post-processing matches Ultralytics' rectangular letterbox and NMS.
"""

from __future__ import annotations

import hashlib
import math
import os
import struct
import tempfile
from pathlib import Path

import cv2
import numpy as np

Detection = tuple[int, int, int, int, str, float]

# Only the bundled YOLO graph has these verified pre-reshape feature maps.
# Each tuple contains stride, class logits, neck feature map, full box output,
# box-head convolution names, and input channels for sparse ROI box evaluation.
_HEADS = (
    (8, "203", "140", "184", ("conv_47", "conv_48", "conv_49"), 64),
    (16, "209", "159", "190", ("conv_50", "conv_51", "conv_52"), 128),
    (32, "215", "178", "196", ("conv_53", "conv_54", "conv_55"), 256),
)
_BINS = np.arange(16, dtype=np.float32)
IMGSZ_CHOICES = (256, 320, 480, 640, 960)
_BUNDLED_PARAM_SHA256 = "9111206e330f1c3cdf5ea3e17b7f2a1318fa8e6089a4512afb3602c2a7eb03a2"
_SPARSE_BOX_COVERAGE = 0.65


def physical_cpu_count() -> int:
    """Return physical performance core count (avoids hyperthread contention)."""
    try:
        import ncnn

        count = int(ncnn.get_physical_big_cpu_count())
        if count > 0:
            return count
    except Exception:
        pass
    return max(1, os.cpu_count() or 2)


def _configure_opt(ncnn_mod, opt, threads: int, *, blocktime: int = 2, bf16: bool = True) -> None:
    """Tune NCNN execution options for ARMv8.0 (Pi 4) and x86 CPUs."""
    opt.num_threads = max(1, threads)
    opt.use_vulkan_compute = False
    opt.openmp_blocktime = blocktime
    # On CPUs without hardware FP16 arithmetic (Pi 4 Cortex-A72, x86), NCNN
    # silently falls back from FP16 to FP32. BF16 storage halves weight and
    # activation memory bandwidth with 1-cycle shift conversions while keeping
    # full FP32 arithmetic and exponent range.
    if bf16 and not getattr(ncnn_mod, "cpu_support_arm_asimdhp", lambda: 0)():
        opt.use_bf16_storage = True
        opt.use_fp16_storage = False
        opt.use_fp16_packed = False
        opt.use_fp16_arithmetic = False


def _extract_conv_weights(param_path: Path, bin_path: Path, targets: set[str]) -> dict[str, bytes]:
    """Slice exact binary weight blobs for specific FP32 Convolution layers."""
    lines = param_path.read_text(encoding="utf-8").splitlines()
    data = bin_path.read_bytes()
    pos = 0
    found: dict[str, bytes] = {}
    for line in lines[2:]:
        parts = line.split()
        if not parts:
            continue
        layer_type, layer_name = parts[0], parts[1]
        n_in, n_out = int(parts[2]), int(parts[3])
        kvs = dict(token.split("=", 1) for token in parts[4 + n_in + n_out:])
        if layer_type == "Convolution":
            num_out = int(kvs["0"])
            weight_size = int(kvs["6"])
            has_bias = int(kvs.get("5", "0"))
            start = pos
            tag = struct.unpack_from("<I", data, pos)[0]
            if tag != 0:
                return {}
            pos += 4 + weight_size * 4 + (num_out * 4 if has_bias else 0)
            if layer_name in targets:
                found[layer_name] = data[start:pos]
                if len(found) == len(targets):
                    return found
        elif layer_type == "MemoryData":
            w = int(kvs.get("0", "1"))
            h = int(kvs.get("1", "1"))
            c = int(kvs.get("2", "1"))
            pos += w * h * c * 4
    return found


def _cluster_rois(ys: np.ndarray, xs: np.ndarray, height: int, width: int) -> list[tuple[int, int, int, int, np.ndarray]]:
    """Group candidate cells' 5x5 receptive fields into compact disjoint ROIs."""
    n = int(xs.size)
    if n == 0:
        return []
    # Fast single-box check: most scenes have a single panel cluster.
    y0 = max(0, int(ys.min()) - 2)
    y1 = min(height, int(ys.max()) + 3)
    x0 = max(0, int(xs.min()) - 2)
    x1 = min(width, int(xs.max()) + 3)
    if n == 1 or (y1 - y0) * (x1 - x0) <= max(64, n * 16):
        return [(y0, y1, x0, x1, np.arange(n))]

    # Multiple spread-out targets: merge overlapping/adjacent 5x5 halos.
    boxes: list[list[int]] = []
    members: list[list[int]] = []
    for idx in range(n):
        cy0 = max(0, int(ys[idx]) - 2)
        cy1 = min(height, int(ys[idx]) + 3)
        cx0 = max(0, int(xs[idx]) - 2)
        cx1 = min(width, int(xs[idx]) + 3)
        merged = -1
        for bi, box in enumerate(boxes):
            if cx0 <= box[3] and cx1 >= box[2] and cy0 <= box[1] and cy1 >= box[0]:
                box[0] = min(box[0], cy0)
                box[1] = max(box[1], cy1)
                box[2] = min(box[2], cx0)
                box[3] = max(box[3], cx1)
                members[bi].append(idx)
                merged = bi
                break
        if merged < 0:
            boxes.append([cy0, cy1, cx0, cx1])
            members.append([idx])

    # Second pass to coalesce any boxes that became overlapping after growth.
    changed = True
    while changed and len(boxes) > 1:
        changed = False
        i = 0
        while i < len(boxes):
            j = i + 1
            while j < len(boxes):
                a, b = boxes[i], boxes[j]
                if a[2] <= b[3] and a[3] >= b[2] and a[0] <= b[1] and a[1] >= b[0]:
                    a[0] = min(a[0], b[0])
                    a[1] = max(a[1], b[1])
                    a[2] = min(a[2], b[2])
                    a[3] = max(a[3], b[3])
                    members[i].extend(members[j])
                    boxes.pop(j)
                    members.pop(j)
                    changed = True
                else:
                    j += 1
            i += 1
    return [(b[0], b[1], b[2], b[3], np.asarray(m, dtype=np.intp)) for b, m in zip(boxes, members)]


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
    def __init__(self, model_dir: Path, threads: int = 2, *, bf16: bool = True) -> None:
        import ncnn

        self._ncnn = ncnn
        self._model_dir = model_dir
        self._bf16 = bf16
        self._nets = {}
        self._blob_allocator = ncnn.UnlockedPoolAllocator()
        self._workspace_allocator = ncnn.PoolAllocator()
        self._box_blob_allocator = ncnn.UnlockedPoolAllocator()
        self._box_workspace_allocator = ncnn.PoolAllocator()
        self.set_threads(threads)
        param = model_dir / "model.ncnn.param"
        # raw() retains the original fixed-grid export for comparison and custom graphs.
        self.class_names, self.imgsz = read_metadata(model_dir)
        self.input_name = self.net.input_names()[0]
        self.output_name = self.net.output_names()[0]
        self.dynamic = hashlib.sha256(param.read_bytes()).hexdigest() == _BUNDLED_PARAM_SHA256
        self._box_nets = self._build_box_nets(param, model_dir / "model.ncnn.bin") if self.dynamic else {}
        self.input_size = (self.imgsz, self.imgsz)
        self._padded = np.full((self.imgsz, self.imgsz, 3), 114, np.uint8)
        self._content_size = None

    def _build_box_nets(self, param_path: Path, bin_path: Path) -> dict[int, object]:
        """Build 3 lightweight box-head micro-nets for exact sparse ROI decoding."""
        target_convs = {conv for *_, convs, _ in _HEADS for conv in convs}
        weights = _extract_conv_weights(param_path, bin_path, target_convs)
        if len(weights) != len(target_convs):
            return {}
        box_nets: dict[int, object] = {}
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            for stride, _cls, _feat, _box, (c0, c1, c2), in_ch in _HEADS:
                p_text = (
                    "7767517\n"
                    "6 6\n"
                    "Input       in0 0 1 in0\n"
                    f"Convolution {c0} 1 1 in0 1 0=64 1=3 11=3 12=1 13=1 14=1 2=1 3=1 4=1 5=1 6={in_ch * 64 * 9}\n"
                    "Swish       s0  1 1 1 2\n"
                    f"Convolution {c1} 1 1 2 3 0=64 1=3 11=3 12=1 13=1 14=1 2=1 3=1 4=1 5=1 6={64 * 64 * 9}\n"
                    "Swish       s1  1 1 3 4\n"
                    f"Convolution {c2} 1 1 4 out0 0=64 1=1 11=1 12=1 13=1 14=0 2=1 3=1 4=0 5=1 6={64 * 64}\n"
                )
                p_file = tmp_dir / f"box_{stride}.param"
                b_file = tmp_dir / f"box_{stride}.bin"
                p_file.write_text(p_text, encoding="utf-8")
                b_file.write_bytes(weights[c0] + weights[c1] + weights[c2])
                net = self._ncnn.Net()
                # Tiny ROI patches (~8x8) run fastest on 1 thread without OpenMP overhead.
                _configure_opt(self._ncnn, net.opt, 1, blocktime=0, bf16=self._bf16)
                if net.load_param(str(p_file)) != 0 or net.load_model(str(b_file)) != 0:
                    return {}
                box_nets[stride] = net
        return box_nets

    def set_threads(self, threads: int) -> None:
        # NCNN packs convolution weights for the load-time thread count.
        # Lazily build one network per power setting on the inference thread.
        threads = max(1, threads)
        if threads not in self._nets:
            net = self._ncnn.Net()
            _configure_opt(self._ncnn, net.opt, threads, bf16=self._bf16)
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

    def _prepare(self, frame: np.ndarray, size: int | None = None, *, pooled: bool = False):
        ncnn = self._ncnn
        image, ratio, left, top = self.letterbox(frame, size)
        height, width = image.shape[:2]
        self.input_size = (width, height)
        mat = ncnn.Mat.from_pixels(image, ncnn.Mat.PixelType.PIXEL_BGR2RGB, width, height)
        mat.substract_mean_normalize([], [1 / 255.0] * 3)
        extractor = self.net.create_extractor()
        if pooled:
            extractor.set_blob_allocator(self._blob_allocator)
            extractor.set_workspace_allocator(self._workspace_allocator)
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
        # Copy out of the pooled Mat so caller-held arrays never outlive our allocator.
        return np.array(self._extract(extractor, self.output_name)), ratio, left, top

    def _extract_box_bins(self, extractor, stride: int, feat_name: str, box_name: str,
                          y: np.ndarray, x: np.ndarray, grid_h: int, grid_w: int) -> np.ndarray:
        """Compute 64-channel box distributions only over compact 5x5 ROI clusters."""
        box_net = self._box_nets.get(stride)
        if box_net is not None:
            rois = _cluster_rois(y, x, grid_h, grid_w)
            roi_area = sum((y1 - y0) * (x1 - x0) for y0, y1, x0, x1, _ in rois)
            if roi_area < grid_h * grid_w * _SPARSE_BOX_COVERAGE:
                feat = self._extract(extractor, feat_name)
                if feat.shape[1:] == (grid_h, grid_w):
                    ncnn = self._ncnn
                    bins = np.empty((64, x.size), np.float32)
                    for y0, y1, x0, x1, idx in rois:
                        patch = np.ascontiguousarray(feat[:, y0:y1, x0:x1])
                        bex = box_net.create_extractor()
                        bex.set_blob_allocator(self._box_blob_allocator)
                        bex.set_workspace_allocator(self._box_workspace_allocator)
                        if bex.input("in0", ncnn.Mat(patch)) != 0:
                            raise RuntimeError("Sparse box input failed")
                        out = self._extract(bex, "out0")
                        bins[:, idx] = out[:, y[idx] - y0, x[idx] - x0]
                    return bins
        # Fallback to full box branch when most cells fire (e.g. confidence == 0).
        features = self._extract(extractor, box_name)
        if features.shape != (64, grid_h, grid_w):
            raise RuntimeError(f"Unexpected NCNN box shape: {features.shape}")
        return features[:, y, x]

    def _candidates(self, extractor, confidence: float) -> np.ndarray:
        """Decode only confident cells, bypassing the fixed 320px grid and reshapes."""
        if confidence >= 1:
            return np.empty((5, 0), np.float32)
        threshold = math.log(confidence / (1 - confidence)) if confidence > 0 else -math.inf
        chunks = []
        for stride, score_name, feat_name, box_name, _, _ in _HEADS:
            logits = self._extract(extractor, score_name)[0]
            y, x = np.nonzero(logits > threshold)
            if not x.size:
                continue
            scores = 1 / (1 + np.exp(-np.clip(logits[y, x], -80, 80)))
            # Evaluate the box head only for scales with candidates, and only
            # over the 5x5 receptive-field ROIs around those candidates.
            bins = self._extract_box_bins(
                extractor, stride, feat_name, box_name, y, x, logits.shape[0], logits.shape[1]
            ).reshape(4, 16, -1)
            weights = np.exp(bins - bins.max(axis=1, keepdims=True))
            distances = (weights * _BINS[None, :, None]).sum(axis=1) / weights.sum(axis=1)
            lft, top, right, bottom = distances
            cx = x.astype(np.float32) + 0.5 + (right - lft) * 0.5
            cy = y.astype(np.float32) + 0.5 + (bottom - top) * 0.5
            chunks.append(np.stack((cx * stride, cy * stride, (lft + right) * stride,
                                    (top + bottom) * stride, scores)))
        return np.concatenate(chunks, axis=1) if chunks else np.empty((5, 0), np.float32)

    def detect(self, frame: np.ndarray, confidence: float,
               iou: float = 0.7, max_det: int = 20, *, imgsz: int | None = None,
               roi_y: tuple[int, int] | None = None) -> list[Detection]:
        frame_h, frame_w = frame.shape[:2]
        y_offset = 0
        source = frame
        if self.dynamic:
            size = self.imgsz if imgsz is None else imgsz
            if size not in IMGSZ_CHOICES:
                raise ValueError(f"Unsupported NCNN resolution: {size}")
            # Vertical Guide-Band ROI: zero-copy row slice keeps exact horizontal
            # scale (ratio = size / frame_w) while cutting FLOPs by ~33-37.5%.
            if roi_y is not None and frame_w >= frame_h:
                y0 = max(0, min(frame_h, int(roi_y[0])))
                y1 = max(y0, min(frame_h, int(roi_y[1])))
                if y1 - y0 >= 32 and (y0 > 0 or y1 < frame_h):
                    source = frame[y0:y1]
                    y_offset = y0
            extractor, ratio, left, top = self._prepare(source, size, pooled=True)
            candidates = self._candidates(extractor, confidence)
            del extractor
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
        y = (cy - h / 2 - top) / ratio + y_offset
        boxes = np.stack([x, y, w / ratio, h / ratio], axis=1)

        if len(scores) == 1:
            order = np.array([0], dtype=np.intp)
        else:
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
