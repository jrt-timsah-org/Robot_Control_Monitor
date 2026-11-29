"""Export the damage-panel model to a Raspberry Pi friendly format.

The app automatically prefers `best_ncnn_model/` over `best.onnx` and `best.pt`,
so running this once is enough:

    .venv/bin/python export_pi_model.py --format ncnn --imgsz 320

NCNN is the recommended runtime on a Pi 4/5. ONNX is useful for other edge
runtimes. The exported files stay next to `models/robot_panel/best.pt`.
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
    parser.add_argument("--imgsz", type=int, choices=(256, 320, 480, 640), default=320)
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

    print("Done. app.py will pick up the export automatically.")


if __name__ == "__main__":
    main()
