"""Merge three COCO train datasets into one single-class Damage-Panel dataset.

The program copies images instead of moving them, leaving the source datasets intact.
"""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path


def merge(source_root: Path, destination: Path) -> tuple[int, int]:
    annotation_paths = sorted(source_root.glob("*/train/_annotations.coco.json"))
    if len(annotation_paths) != 3:
        raise RuntimeError(f"Expected exactly 3 train annotation files, found {len(annotation_paths)}")
    if destination.exists():
        raise FileExistsError(f"Destination already exists: {destination}")

    staging = destination.with_name(f"{destination.name}.partial")
    if staging.exists():
        raise FileExistsError(f"Partial destination already exists: {staging}")
    train_dir = staging / "train"
    train_dir.mkdir(parents=True)

    merged_images: list[dict] = []
    merged_annotations: list[dict] = []
    next_image_id = 1
    next_annotation_id = 1

    for dataset_index, annotation_path in enumerate(annotation_paths, start=1):
        dataset = json.loads(annotation_path.read_text(encoding="utf-8"))
        image_id_map: dict[int, int] = {}
        source_train_dir = annotation_path.parent
        prefix = f"dataset_{dataset_index:02d}__"

        for image in dataset["images"]:
            source_image = source_train_dir / image["file_name"]
            if not source_image.is_file():
                raise FileNotFoundError(f"Image referenced by JSON is missing: {source_image}")
            output_name = prefix + Path(image["file_name"]).name
            target_image = train_dir / output_name
            if target_image.exists():
                raise FileExistsError(f"Duplicate output image name: {target_image}")
            shutil.copy2(source_image, target_image)

            new_image = dict(image)
            image_id_map[image["id"]] = next_image_id
            new_image["id"] = next_image_id
            new_image["file_name"] = output_name
            merged_images.append(new_image)
            next_image_id += 1

        for annotation in dataset["annotations"]:
            if annotation["image_id"] not in image_id_map:
                raise ValueError(f"Annotation points to an unknown image: {annotation['image_id']}")
            new_annotation = dict(annotation)
            new_annotation["id"] = next_annotation_id
            new_annotation["image_id"] = image_id_map[annotation["image_id"]]
            new_annotation["category_id"] = 0
            merged_annotations.append(new_annotation)
            next_annotation_id += 1

    merged = {
        "info": {
            "description": "Merged damage-panel training dataset",
            "version": "1.0",
        },
        "licenses": [],
        "categories": [{"id": 0, "name": "Damage-Panel", "supercategory": "Damage-Panel"}],
        "images": merged_images,
        "annotations": merged_annotations,
    }
    (train_dir / "_annotations.coco.json").write_text(
        json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    staging.rename(destination)
    return len(merged_images), len(merged_annotations)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source_root", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    images, annotations = merge(args.source_root, args.destination)
    print(f"Created {args.destination / 'train'}")
    print(f"Images: {images}; annotations: {annotations}; class: Damage-Panel")


if __name__ == "__main__":
    main()
