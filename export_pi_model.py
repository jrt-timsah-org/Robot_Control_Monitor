"""Export the damage-panel model to a Raspberry Pi friendly format.

The app prefers `best_ncnn_model/` over `best.onnx` and `best.pt`, and runs NCNN
through detector.py without importing PyTorch. A 320px NCNN export ships with
the project; re-export after replacing best.pt:

    .venv/bin/python -m pip install pnnx
    .venv/bin/python export_pi_model.py --format ncnn --imgsz 320

The bundled graph supports variable input sizes in detector.py. Other NCNN
graphs run at the exported size. On a Pi 4 one 320px inference costs ~190 ms of CPU and a 256px
one ~120 ms. Smaller sizes lose accuracy on distant panels because best.pt was
trained at 512px; check detections before switching. fp32 is used because fp16
weights shift boxes by a few pixels without making inference faster on a Pi 4.
"""

from __future__ import annotations

import argparse
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_MODEL = PROJECT_DIR / "models" / "robot_panel" / "best.pt"


def main() -> None:
    parser = argparse.ArgumentParser(description="Export YOLO model for Raspberry Pi")
    parser.add_argument("--model", type=Path, default=DEFAULT_MODEL)
    parser.add_argument("--format", choices=("ncnn", "onnx", "both"), default="ncnn")
    parser.add_argument("--imgsz", type=int, choices=(256, 320, 480, 640, 960), default=320)
    args = parser.parse_args()

    if not args.model.is_file():
        raise SystemExit(f"Model not found: {args.model}")

    from ultralytics import YOLO

    formats = ("ncnn", "onnx") if args.format == "both" else (args.format,)
    for fmt in formats:
        print(f"Exporting {args.model.name} -> {fmt} @ {args.imgsz}px …", flush=True)
        # A fresh model instance per format keeps the export state isolated.
        model = YOLO(str(args.model))
        output = model.export(format=fmt, imgsz=args.imgsz, half=False, dynamic=False)
        print(f"  wrote: {output}", flush=True)

    print("Done. app.py will pick up the export automatically. Update models/robot_panel/model.json too.")


if __name__ == "__main__":
    main()
