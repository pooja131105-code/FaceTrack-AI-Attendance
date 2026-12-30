import os
import pickle
from pathlib import Path

import numpy as np

import sface_service

DATASET_DIR = sface_service.DATASET_DIR
OUTPUT_PATH = sface_service.EMBEDDINGS_PATH


def rebuild_embeddings_from_dataset(
    dataset_dir=DATASET_DIR,
    output_path=OUTPUT_PATH,
    min_blur=sface_service.MIN_ENROLLMENT_BLUR_VAR,
):
    """
    Safely build SFace embeddings from `dataset_dir`:
    - validates image format, face size, sharpness, brightness, and rejects multi-face images
    - L2-normalizes valid vectors and reports any questionable/outlier vectors
    - backs up existing `output_path` and writes atomically via a temporary file
    """
    detector, recognizer, err = sface_service._create_yunet_and_sface()
    if err:
        raise RuntimeError(err)

    base_dir = Path(dataset_dir)
    out_file = Path(output_path)
    embeddings = {}
    total_images = 0
    skipped_images = 0
    rejected_details = []
    outlier_reports = {}

    if base_dir.is_dir():
        for student_dir in sorted(p for p in base_dir.iterdir() if p.is_dir()):
            student_name = student_dir.name
            student_embeddings = []

            for img_path in sorted(student_dir.iterdir()):
                if not img_path.is_file() or img_path.suffix.lower() not in (".jpg", ".jpeg", ".png", ".webp"):
                    continue
                raw_bytes = img_path.read_bytes()
                ok, image, face, reason = sface_service.validate_enrollment_image_bytes(
                    raw_bytes, detector=detector, min_blur=min_blur
                )
                if not ok:
                    skipped_images += 1
                    rejected_details.append((student_name, img_path.name, reason))
                    continue

                aligned_face = recognizer.alignCrop(image, face)
                feature = recognizer.feature(aligned_face).flatten().astype(np.float32)
                norm = np.linalg.norm(feature)
                if norm <= 0:
                    skipped_images += 1
                    rejected_details.append((student_name, img_path.name, "Zero-norm SFace embedding."))
                    continue

                student_embeddings.append((feature / norm).astype(np.float32))
                total_images += 1

            if student_embeddings:
                info = sface_service.analyze_embedding_consistency(student_embeddings)
                if info["outlier_indices"]:
                    outlier_reports[student_name] = info
                embeddings[student_name] = student_embeddings

    backup_path = None
    out_file.parent.mkdir(parents=True, exist_ok=True)
    with sface_service._EMBEDDINGS_LOCK:
        if out_file.is_file():
            backup_path = sface_service.backup_embeddings_file(out_file)
        tmp_path = out_file.with_suffix(".pkl.tmp")
        with open(tmp_path, "wb") as file:
            pickle.dump(embeddings, file)
        os.replace(tmp_path, out_file)

    audit = sface_service.audit_embeddings_quality(out_file)
    return {
        "students": len(embeddings),
        "usable_images": total_images,
        "skipped_images": skipped_images,
        "rejected_details": rejected_details,
        "outlier_reports": outlier_reports,
        "collisions": audit.get("collisions", []),
        "backup_path": str(backup_path) if backup_path else None,
        "output_path": str(out_file),
    }


if __name__ == "__main__":
    summary = rebuild_embeddings_from_dataset()
    print(f"Embedding creation completed: {summary['students']} students, {summary['usable_images']} usable images, {summary['skipped_images']} skipped.")
    if summary["backup_path"]:
        print("Backup saved to:", summary["backup_path"])
    if summary["outlier_reports"]:
        print("Questionable embeddings reported (not silently deleted):", summary["outlier_reports"])
    if summary["collisions"]:
        print("Cross-student similarity warnings:", summary["collisions"])
    print("Saved to:", summary["output_path"])