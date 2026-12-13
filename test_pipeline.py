"""Synthetic pipeline regressions. No camera, controller or display required."""

import importlib.util
import unittest
from unittest.mock import Mock, patch
from pathlib import Path

import cv2
import numpy as np

from app import (CameraWorker, InferenceResult, InferenceWorker, PreviewTone, PROFILES,
                 RobotControlMonitor, Stabilizer, guide_roi_y)
from detector import NcnnDetector, _cluster_rois


MODEL = Path(__file__).parent / "models/robot_panel/best_ncnn_model"


class PipelineTests(unittest.TestCase):
    def test_tone_before_upscale_preserves_inference_frame(self):
        source = np.full((240, 320, 3), 40, np.uint8)
        preview = PreviewTone().apply(source[:, 4:-4], in_place=False)
        self.assertTrue((source == 40).all())
        self.assertTrue((preview > 40).all())

    @patch("app.keep_camera_frame_rate")
    @patch("app.cv2.VideoCapture")
    @patch("app.sys.platform", "linux")
    def test_capture_mode_and_low_fps_fallback(self, video, keep_rate):
        raw, jpeg = Mock(), Mock()
        video.side_effect = [raw, jpeg]
        raw.get.side_effect = [15, cv2.VideoWriter_fourcc(*"YUYV")]
        jpeg.get.side_effect = [30, cv2.VideoWriter_fourcc(*"MJPG")]
        worker = CameraWorker(0, PROFILES["pi"], "320×240 YUYV")
        self.assertIs(worker._open(), jpeg)
        raw.release.assert_called_once()
        raw.set.assert_any_call(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"YUYV"))
        jpeg.set.assert_any_call(cv2.CAP_PROP_FRAME_WIDTH, 320)
        jpeg.set.assert_any_call(cv2.CAP_PROP_FRAME_HEIGHT, 240)
        jpeg.set.assert_any_call(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))

    def test_calibration_only_applies_at_calibrated_size(self):
        ui = Mock(focal_length_px=500, calibration_size=[640, 480], capture_size=[320, 240])
        ui._measurement_mm.return_value = 100
        self.assertIsNone(RobotControlMonitor._estimate_distance_mm(ui, 25, 25))
        ui.capture_size = [640, 480]
        self.assertEqual(RobotControlMonitor._estimate_distance_mm(ui, 50, 50), 1000)

    def test_latest_frame_without_copy(self):
        worker = InferenceWorker(MODEL, 1)
        frames = [np.zeros((16, 16, 3), np.uint8) for _ in range(3)]
        for frame in frames:
            worker.submit(1, frame, 0.35, 320)
        self.assertIs(worker.requests.get_nowait()[1], frames[-1])
        self.assertTrue(worker.requests.empty())

    def test_preview_shadows_and_highlights(self):
        dark = np.full((64, 64, 3), 36, np.uint8)
        dark[0, 0] = 255
        PreviewTone().apply(dark)
        self.assertGreater(dark[1, 1, 0], 36)
        self.assertTrue((dark[0, 0] == 255).all())
        bright = np.full_like(dark, 160)
        PreviewTone().apply(bright)
        self.assertTrue((bright == 160).all())

    def test_stabilization_reduces_translation(self):
        rng = np.random.default_rng(8)
        frame = rng.integers(0, 256, (240, 320, 3), np.uint8)
        stab = Stabilizer()
        first = stab.apply(frame)
        second = stab.apply(np.roll(frame, 5, axis=1))
        shift, _ = cv2.phaseCorrelate(first[:, :, 0].astype(np.float32),
                                      second[:, :, 0].astype(np.float32))
        self.assertLess(abs(shift[0]), 2)
        flat = np.zeros((480, 640, 3), np.uint8)
        self.assertEqual(stab.apply(flat).shape, flat.shape)
        self.assertFalse(stab.apply(flat).any())

    def test_suppress_duplicates_before_limiting_and_keep_classes(self):
        model = object.__new__(NcnnDetector)
        model.dynamic = False
        model.class_names = ("one", "two")
        rows = [[50, 50, 20, 20, .95, 0]] * 25
        rows += [[50, 50, 20, 20, 0, .9], [90, 90, 10, 10, .8, 0]]
        model.raw = lambda frame: (np.array(rows, np.float32).T, 1., 0, 0)
        boxes = model.detect(np.zeros((100, 100, 3), np.uint8), .35, max_det=3)
        self.assertEqual([(box[0], box[4]) for box in boxes],
                         [(40, "one"), (40, "two"), (85, "one")])

    @unittest.skipUnless(importlib.util.find_spec("ncnn"), "NCNN not installed")
    def test_bundled_model_matches_full_graph(self):
        model = NcnnDetector(MODEL, 1, bf16=False)
        if not model.dynamic:
            self.skipTest("Custom NCNN graph uses its exported input size")
        for h, w in [(480, 640), (640, 480), (319, 517), (320, 320)]:
            frame = np.zeros((h, w, 3), np.uint8)
            padded, ratio, left, top = model.letterbox(frame)
            expected = np.full_like(padded, 114)
            expected[top:top+round(h*ratio), left:left+round(w*ratio)] = 0
            np.testing.assert_array_equal(padded, expected)
        # Compare every cell against NCNN's original baked-in anchor grid.
        frame = np.zeros((320, 320, 3), np.uint8)
        expected = model.raw(frame)[0]
        extractor, *_ = model._prepare(frame, 320)
        actual = model._candidates(extractor, 0.)
        np.testing.assert_allclose(actual[:4], expected[:4], atol=.01)
        np.testing.assert_allclose(actual[4], expected[4], atol=1e-5)
        extractor, *_ = model._prepare(frame, 320)
        sparse = model._candidates(extractor, .001)
        self.assertGreater(sparse.shape[1], 0)
        np.testing.assert_allclose(sparse, actual[:, actual[4] > .001], atol=.001)
        self.assertEqual(model.detect(frame, .35), [])
        original = model.net
        model.set_threads(2)
        self.assertIsNot(model.net, original)
        self.assertEqual(model.detect(frame, .35), [])
        model.set_threads(1)
        self.assertIs(model.net, original)

    @unittest.skipUnless(importlib.util.find_spec("ncnn"), "NCNN not installed")
    def test_sparse_box_head_and_bf16_match(self):
        # Far-apart candidate clusters stay disjoint instead of merging across the frame.
        rois = _cluster_rois(np.array([5, 5, 25]), np.array([4, 5, 35]), 32, 40)
        self.assertEqual(len(rois), 2)
        frame = np.random.default_rng(11).integers(0, 256, (480, 640, 3), np.uint8)
        for bf16 in (False, True):
            with self.subTest(bf16=bf16):
                model = NcnnDetector(MODEL, 1, bf16=bf16)
                if not model.dynamic:
                    self.skipTest("Custom NCNN graph")
                self.assertEqual(len(model._box_nets), 3)
                ex, *_ = model._prepare(frame, 320)
                full = model._candidates(ex, 0.0)
                thresh = float(np.sort(full[4])[-12])
                ex, *_ = model._prepare(frame, 320)
                sparse = model._candidates(ex, thresh)
                mask = full[4] > thresh
                self.assertGreater(sparse.shape[1], 0)
                self.assertLess(sparse.shape[1], 40)
                np.testing.assert_allclose(sparse[:4], full[:4, mask], atol=0.05)
                np.testing.assert_allclose(sparse[4], full[4, mask], atol=1e-5)

    @unittest.skipUnless(importlib.util.find_spec("ncnn"), "NCNN not installed")
    def test_guide_band_roi_and_direct_handoff(self):
        self.assertEqual(guide_roi_y(480, 640, True), (80, 400))
        self.assertIsNone(guide_roi_y(480, 640, False))
        self.assertIsNone(guide_roi_y(640, 480, True))
        model = NcnnDetector(MODEL, 1)
        if not model.dynamic:
            self.skipTest("Custom NCNN graph")
        frame = np.zeros((480, 640, 3), np.uint8)
        for size, exp_h in [(256, 128), (320, 160), (480, 256), (640, 320), (960, 480)]:
            with self.subTest(size=size):
                boxes = model.detect(frame, .001, imgsz=size, roi_y=(80, 400))
                self.assertEqual(model.input_size, (size, exp_h))
                self.assertTrue(boxes)
                for x, y, w, h, *_ in boxes:
                    self.assertTrue(0 <= x < x + w <= 640 and 0 <= y < y + h <= 480)
        ui = Mock(inference=InferenceWorker(MODEL, 1), _next_inference=0.0)
        ui.inference.state = "ready"
        ui._infer_spec = (True, 3, 0.35, 320, True, 0.0)
        RobotControlMonitor._submit_inference(ui, frame)
        gen, queued, conf, imgsz, roi_y = ui.inference.requests.get_nowait()
        self.assertEqual((gen, conf, imgsz, roi_y), (3, 0.35, 320, (80, 400)))
        self.assertIs(queued, frame)

    @unittest.skipUnless(importlib.util.find_spec("ncnn"), "NCNN not installed")
    def test_switch_inference_sizes_without_reloading(self):
        worker = InferenceWorker(MODEL, 1)
        worker._load()
        if worker.fixed_imgsz:
            self.skipTest("Fixed-size custom graph")
        self.assertEqual(worker.backend, "NCNN")
        net = worker._ncnn.net
        frame = np.zeros((480, 640, 3), np.uint8)
        for size, height in [(960, 736), (256, 192), (480, 384), (640, 480), (320, 256)]:
            with self.subTest(size=size):
                boxes = worker._predict(frame, .001, size)
                self.assertEqual(worker._ncnn.input_size, (size, height))
                self.assertIs(net, worker._ncnn.net)
                self.assertTrue(boxes)
                for x, y, w, h, *_ in boxes:
                    self.assertTrue(0 <= x < x + w <= 640 and 0 <= y < y + h <= 480)
        worker._predict(frame.transpose(1, 0, 2), .35, 320)
        self.assertEqual(worker._ncnn.input_size, (256, 320))

    def test_switch_discards_old_geometry_and_results(self):
        ui = Mock(inference=InferenceWorker(MODEL, 1), inference_size=320,
                  _inference_generation=7, tracks=[], visible_tracks=[])
        ui._reset_detections = lambda: RobotControlMonitor._reset_detections(ui)
        ui.inference.submit(7, np.empty((1, 1, 3)), .35, 320)
        RobotControlMonitor.set_inference_size(ui, 960)
        self.assertTrue(ui.inference.requests.empty())
        self.assertEqual(ui.inference_size, 960)
        self.assertEqual(ui._inference_generation, 8)
        ui.inference._publish(InferenceResult(7, [], 190, (320, 256)))
        RobotControlMonitor._consume_results(ui)
        self.assertIsNone(ui.last_result)
        ui._update_tracks.assert_not_called()
        ui.inference._publish(InferenceResult(8, [], 1000, (960, 736)))
        RobotControlMonitor._consume_results(ui)
        self.assertEqual(ui.last_result.input_size, (960, 736))
        ui._update_tracks.assert_called_once_with([])


if __name__ == "__main__":
    unittest.main()
