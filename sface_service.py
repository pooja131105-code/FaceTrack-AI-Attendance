import hashlib
import io
import logging
import os
import pickle
import re
import shutil
import threading
import time
import uuid
from collections import Counter, deque
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

import cv2
import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError

from attendance_db import (
    UNKNOWN_FACES_DIR,
    ensure_daily_timetable_lectures,
    format_time_12h,
    get_active_lecture_for_teacher,
    get_lecture_for_teacher,
    get_scheduler_teacher,
    increment_lecture_recognition_events,
    is_lecture_active_now,
    is_weekly_off_or_holiday,
    ist_now,
    prune_unknown_faces,
    reconcile_stale_running_lectures,
    record_audit_log,
    record_lecture_attendance,
    record_unknown_face_capture,
    resolve_camera_for_class,
    resolve_pending_unknown_captures_for_track,
    update_lecture_camera_telemetry,
    update_lecture_session_status,
)

camera_logger = logging.getLogger("facetrack.camera")

BASE_DIR = Path(__file__).resolve().parent
MODEL_DIR = BASE_DIR / "models"
DATASET_DIR = BASE_DIR / "dataset"
YUNET_PATH = MODEL_DIR / "face_detection_yunet_2023mar.onnx"
SFACE_PATH = MODEL_DIR / "face_recognition_sface_2021dec.onnx"
EMBEDDINGS_PATH = MODEL_DIR / "sface_embeddings.pkl"
_EMBEDDINGS_LOCK = threading.Lock()

# Match parameters preserved from recognize_sface.py.
SIMILARITY_THRESHOLD = 0.65
MIN_SIMILARITY_MARGIN = 0.08
REQUIRED_MATCHES = 5
MAX_TRACK_DISTANCE = 120
LAST_SEEN_UPDATE_INTERVAL_SECONDS = 30
FRAME_POLL_SLEEP_SECONDS = 0.04

# Multi-face tracking, occlusion grace, and re-identification defaults.
MAX_TRACK_LOST_FRAMES = 30
REID_TTL_SECONDS = 15.0
REID_SIMILARITY_THRESHOLD = 0.62
REID_MIN_MARGIN = 0.06
MAX_LOST_TRACKS = 50
IDENTITY_GRACE_FRAMES = 3
TRACK_SWITCH_EMB_MIN = 0.25

# Uncertainty / stability rules distinguishing "Checking..." from genuine UNKNOWN.
UNCERTAIN_SIMILARITY_THRESHOLD = 0.45
MAX_UNCERTAIN_FRAMES = 18
UNKNOWN_REQUIRED_FRAMES = 5

# Face quality gating & robust template representation defaults.
MIN_RECOGNITION_FACE_SIZE = 36
MIN_RECOGNITION_DET_SCORE = 0.72
MIN_RECOGNITION_BLUR_VAR = 15.0
TEMPLATE_OUTLIER_MIN_SIMILARITY = 0.45
TEMPLATE_MAX_PROTOTYPES = 3
ENROLLMENT_HARD_OUTLIER_SIM = 0.30

# Unknown-face capture quality, cooldown, and deduplication settings.
UNKNOWN_CAPTURE_COOLDOWN_SECONDS = 60
UNKNOWN_DEDUP_SIMILARITY = 0.58
MIN_UNKNOWN_FACE_SIZE = 64
MIN_UNKNOWN_BLUR_VAR = 40.0
MAX_UNKNOWN_IMAGE_BYTES = 512 * 1024

# Student self-registration image validation settings.
MAX_ENROLLMENT_IMAGE_BYTES = 2 * 1024 * 1024
MIN_ENROLLMENT_FACE_SIZE = 60
MIN_ENROLLMENT_BLUR_VAR = 25.0


def sanitize_student_folder_name(student_name):
    """Validate and normalize student name for safe folder creation under dataset/."""
    clean = " ".join((student_name or "").strip().split())
    if not clean or any(ch in clean for ch in ("/", "\\", "\x00")) or ".." in clean:
        return None
    if not all(ch.isalnum() or ch in (" ", "-", "_", ".") for ch in clean):
        return None
    if clean in (".", ".."):
        return None
    return clean


def _create_yunet_and_sface():
    if not (YUNET_PATH.is_file() and SFACE_PATH.is_file()):
        return None, None, "YuNet/SFace model files are unavailable on the server."
    detector = cv2.FaceDetectorYN_create(
        os.fspath(YUNET_PATH), "", (320, 320), 0.8, 0.3, 5000
    )
    recognizer = cv2.FaceRecognizerSF_create(os.fspath(SFACE_PATH), "")
    return detector, recognizer, None


ALLOWED_ENROLLMENT_IMAGE_FORMATS = {"JPEG", "PNG", "WEBP"}


def validate_enrollment_image_bytes(
    raw_bytes,
    detector=None,
    min_blur=MIN_ENROLLMENT_BLUR_VAR,
    min_image_dim=120,
    allowed_formats=None,
):
    """
    Validate an uploaded/captured student enrollment photo:
    size, strict image format (JPEG/PNG/WEBP), EXIF orientation normalization,
    single clear face detection, brightness, and sharpness.
    """
    if not raw_bytes or len(raw_bytes) > MAX_ENROLLMENT_IMAGE_BYTES:
        return False, None, None, "Image is missing or exceeds 2 MB size limit."

    valid_formats = set(allowed_formats) if allowed_formats else ALLOWED_ENROLLMENT_IMAGE_FORMATS
    try:
        with Image.open(io.BytesIO(raw_bytes)) as pil_img:
            img_format = (pil_img.format or "").upper()
            if img_format not in valid_formats:
                if valid_formats == {"JPEG", "PNG"}:
                    return False, None, None, "Unsupported image format. Only JPG, JPEG, or PNG photos are accepted."
                return False, None, None, "Unsupported image format. Only JPEG, PNG, or WEBP photos are accepted."
            pil_img.load()
            normalized_img = ImageOps.exif_transpose(pil_img).convert("RGB")
            rgb_arr = np.asarray(normalized_img)
            image = cv2.cvtColor(rgb_arr, cv2.COLOR_RGB2BGR)
    except (UnidentifiedImageError, OSError, ValueError):
        return False, None, None, "Invalid or corrupted image file."

    if image is None or image.size == 0:
        return False, None, None, "Invalid or corrupted image file."

    height, width = image.shape[:2]
    if height < int(min_image_dim) or width < int(min_image_dim):
        return False, None, None, "Image resolution is too small."

    if detector is None:
        detector, _, err = _create_yunet_and_sface()
        if err:
            return False, None, None, err

    detector.setInputSize((width, height))
    _, faces = detector.detect(image)
    if faces is None or len(faces) == 0:
        return False, None, None, "No face detected. Keep your face centered and well lit."

    confident_faces = [
        f for f in faces if (float(f[14]) if len(f) > 14 else 1.0) >= 0.70
    ]
    if len(confident_faces) > 1:
        return False, None, None, "Multiple faces detected. Ensure only your face is in the camera frame."

    face = max(confident_faces or faces, key=lambda f: f[2] * f[3])
    fx, fy, fw, fh = map(int, face[:4])
    det_score = float(face[14]) if len(face) > 14 else 1.0
    if fw < MIN_ENROLLMENT_FACE_SIZE or fh < MIN_ENROLLMENT_FACE_SIZE or det_score < 0.78:
        return False, None, None, "Face is too small or unclear. Move slightly closer to the camera."

    ix1, iy1 = max(0, fx), max(0, fy)
    ix2, iy2 = min(width, fx + fw), min(height, fy + fh)
    if ix2 <= ix1 or iy2 <= iy1:
        return False, None, None, "Face is outside frame bounds."

    crop = image[iy1:iy2, ix1:ix2]
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    brightness = float(gray.mean())
    if brightness < 25.0 or brightness > 240.0:
        return False, None, None, "Lighting is too dark or overexposed. Adjust lighting and retry."

    blur_var = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    if blur_var < min_blur:
        return False, None, None, "Image is too blurry. Hold steady and try again."

    return True, image, face, "Face verified."


def _resolve_safe_student_dir(student_name, dataset_dir=DATASET_DIR):
    safe_name = sanitize_student_folder_name(student_name)
    if not safe_name:
        return None, None, "Student name contains unsupported characters for dataset storage."
    base_dataset = Path(dataset_dir).resolve()
    student_dir = (base_dataset / safe_name).resolve()
    try:
        student_dir.relative_to(base_dataset)
    except ValueError:
        return None, None, "Invalid dataset path."
    return safe_name, student_dir, None


def student_has_existing_biometrics(
    student_name,
    dataset_dir=DATASET_DIR,
    embeddings_path=EMBEDDINGS_PATH,
):
    """Return True if student_name already has saved dataset photos or SFace embeddings."""
    safe_name, student_dir, err = _resolve_safe_student_dir(student_name, dataset_dir=dataset_dir)
    if err:
        return False
    lowered = safe_name.lower()

    emb_path = Path(embeddings_path)
    if emb_path.is_file():
        with _EMBEDDINGS_LOCK:
            try:
                with open(emb_path, "rb") as f:
                    loaded = pickle.load(f)
                if isinstance(loaded, dict) and any(
                    str(k).strip().lower() == lowered for k in loaded
                ):
                    return True
            except Exception:
                pass

    base_dataset = Path(dataset_dir).resolve()
    if base_dataset.is_dir():
        for entry in base_dataset.iterdir():
            if entry.is_dir() and entry.name.strip().lower() == lowered:
                for child in entry.iterdir():
                    if child.is_file() and child.suffix.lower() in (".jpg", ".jpeg", ".png"):
                        return True
    return False


def _extract_consistent_embeddings(validated_items, recognizer, min_required_photos=5):
    """Extract normalized SFace embeddings for validated items and verify single-identity consistency."""
    student_vectors = []
    for img, face in validated_items:
        aligned = recognizer.alignCrop(img, face)
        feature = recognizer.feature(aligned).flatten().astype(np.float32)
        norm = np.linalg.norm(feature)
        if norm > 0:
            student_vectors.append((feature / norm).astype(np.float32))

    if len(student_vectors) < min_required_photos:
        return False, [], len(student_vectors), "Failed to extract enough valid SFace embeddings."

    consistency = analyze_embedding_consistency(student_vectors)
    min_med = min(consistency["median_similarities"]) if consistency["median_similarities"] else 0.0
    if len(consistency["kept_indices"]) < min_required_photos or min_med < ENROLLMENT_HARD_OUTLIER_SIM:
        return (
            False,
            [],
            len(consistency["kept_indices"]),
            "Enrollment photos do not consistently show the same face. Capture clear photos of only one student.",
        )

    clean_vectors = [student_vectors[i] for i in consistency["kept_indices"]]
    return True, clean_vectors, len(clean_vectors), "Consistent embeddings verified."


def validate_enrollment_batch(
    image_bytes_list,
    min_required_photos=5,
    min_blur=MIN_ENROLLMENT_BLUR_VAR,
    check_consistency=True,
):
    """Validate a batch of captured enrollment photos without writing anything to disk."""
    if not image_bytes_list or len(image_bytes_list) < min_required_photos:
        return False, [], f"At least {min_required_photos} clear face photos are required."

    detector, recognizer, err = _create_yunet_and_sface()
    if err:
        return False, [], err

    validated_items = []
    last_reason = "Face quality check failed."
    for raw_bytes in image_bytes_list:
        ok, img, face, msg = validate_enrollment_image_bytes(
            raw_bytes, detector=detector, min_blur=min_blur
        )
        if ok:
            validated_items.append((img, face))
        else:
            last_reason = msg

    if len(validated_items) < min_required_photos:
        return (
            False,
            [],
            f"Only {len(validated_items)} usable face photo(s) found; at least {min_required_photos} clear photos are required. ({last_reason})",
        )

    if check_consistency:
        ok_cons, _, _, cons_msg = _extract_consistent_embeddings(
            validated_items, recognizer, min_required_photos=min_required_photos
        )
        if not ok_cons:
            return False, [], cons_msg

    return True, validated_items, "All enrollment photos verified."


def save_validated_enrollment_photos(
    student_name,
    validated_items,
    dataset_dir=DATASET_DIR,
    allow_overwrite=False,
):
    """Stage validated enrollment photos safely into dataset/<student_name>/."""
    safe_name, student_dir, err = _resolve_safe_student_dir(student_name, dataset_dir=dataset_dir)
    if err:
        return False, 0, err

    if not allow_overwrite and student_dir.exists():
        existing_imgs = [
            p for p in student_dir.iterdir()
            if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".png")
        ]
        if existing_imgs:
            return False, 0, f"Dataset photos for '{safe_name}' already exist and cannot be overwritten."

    student_dir.mkdir(parents=True, exist_ok=True)
    saved = 0
    for idx, (img, _) in enumerate(validated_items, start=1):
        ok_enc, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
        if ok_enc:
            (student_dir / f"face_{idx}.jpg").write_bytes(buf.tobytes())
            saved += 1
    if saved == 0:
        return False, 0, "Failed to save enrollment photos."
    return True, saved, "Enrollment photos staged safely."


def cleanup_staged_enrollment_photos(student_name, dataset_dir=DATASET_DIR):
    """Remove newly staged face_*.jpg photos (and empty folder) on failed enrollment."""
    _, student_dir, err = _resolve_safe_student_dir(student_name, dataset_dir=dataset_dir)
    if err or not student_dir.is_dir():
        return
    for img_file in list(student_dir.iterdir()):
        if img_file.is_file() and img_file.name.startswith("face_") and img_file.suffix.lower() in (".jpg", ".jpeg", ".png"):
            try:
                img_file.unlink()
            except OSError:
                pass
    try:
        if not any(student_dir.iterdir()):
            student_dir.rmdir()
    except OSError:
        pass


def backup_embeddings_file(embeddings_path=EMBEDDINGS_PATH, backup_dir=None):
    """Create a timestamped backup copy of an existing embeddings file before modifying it."""
    emb_path = Path(embeddings_path)
    if not emb_path.is_file():
        return None
    stamp = ist_now().strftime("%Y%m%d_%H%M%S_%f")[:19]
    if backup_dir is not None:
        dest_dir = Path(backup_dir)
    elif emb_path.resolve() == Path(EMBEDDINGS_PATH).resolve():
        dest_dir = BASE_DIR / "backups" / f"embeddings_{stamp}"
    else:
        dest_dir = emb_path.parent / "backups"
    dest_dir.mkdir(parents=True, exist_ok=True)
    backup_path = dest_dir / f"{emb_path.stem}_{stamp}{emb_path.suffix}"
    shutil.copy2(emb_path, backup_path)
    return backup_path


def find_cross_student_collisions(
    student_name,
    candidate_vectors,
    existing_embeddings,
    threshold=SIMILARITY_THRESHOLD,
):
    """Return list of (other_student_name, similarity) where candidate centroid matches another student."""
    norm_vecs = _l2_normalize_rows(candidate_vectors)
    if len(norm_vecs) == 0:
        return []
    cand_cent = norm_vecs.mean(axis=0)
    cand_norm = np.linalg.norm(cand_cent)
    if cand_norm <= 0:
        return []
    cand_cent = cand_cent / cand_norm

    lowered = (student_name or "").strip().lower()
    other_embs = {
        k: v for k, v in (existing_embeddings or {}).items()
        if str(k).strip().lower() != lowered
    }
    if not other_embs:
        return []
    other_templates = build_templates_from_embeddings(other_embs)
    scores = score_probe_against_templates(cand_cent, other_templates)
    collisions = [
        (other_name, round(float(sim), 4))
        for other_name, sim in scores.items()
        if sim >= threshold
    ]
    collisions.sort(key=lambda item: item[1], reverse=True)
    return collisions


def audit_embeddings_quality(
    embeddings_path=EMBEDDINGS_PATH,
    outlier_min_similarity=TEMPLATE_OUTLIER_MIN_SIMILARITY,
    collision_threshold=SIMILARITY_THRESHOLD,
):
    """
    Inspect an embeddings pickle file without altering it and report questionable
    per-student outlier vectors and cross-student similarity collisions.
    """
    emb_path = Path(embeddings_path)
    if not emb_path.is_file():
        return {"ok": False, "error": "Embeddings file not found.", "students": {}, "collisions": []}

    with _EMBEDDINGS_LOCK:
        with open(emb_path, "rb") as f:
            loaded = pickle.load(f)
    if not isinstance(loaded, dict):
        return {"ok": False, "error": "Invalid embeddings format.", "students": {}, "collisions": []}

    student_reports = {}
    for name in sorted(loaded.keys()):
        info = analyze_embedding_consistency(
            loaded[name], outlier_min_similarity=outlier_min_similarity
        )
        if info["outlier_indices"] or info["total"] == 0:
            student_reports[name] = info

    templates = build_templates_from_embeddings(loaded, outlier_min_similarity=outlier_min_similarity)
    names = sorted(templates.keys())
    collisions = []
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            # Score centroids against each other
            c_i = templates[names[i]][0]
            c_j = templates[names[j]][0]
            sim = float(np.dot(c_i, c_j))
            if sim >= collision_threshold:
                collisions.append((names[i], names[j], round(sim, 4)))

    return {
        "ok": True,
        "total_students": len(loaded),
        "questionable_students": student_reports,
        "collisions": collisions,
    }


def enroll_student_sface_templates(
    student_name,
    image_bytes_list=None,
    validated_items=None,
    dataset_dir=DATASET_DIR,
    embeddings_path=EMBEDDINGS_PATH,
    min_blur=MIN_ENROLLMENT_BLUR_VAR,
    min_required_photos=5,
    allow_overwrite=False,
):
    """
    Validate/save student face images into dataset/<student_name>/,
    verify batch embedding consistency, extract normalized SFace embeddings,
    back up existing templates, and atomically update sface_embeddings.pkl.
    """
    safe_name, student_dir, err = _resolve_safe_student_dir(student_name, dataset_dir=dataset_dir)
    if err:
        return False, 0, err

    detector, recognizer, err = _create_yunet_and_sface()
    if err:
        return False, 0, err

    if validated_items is None:
        validated_items = []
        if image_bytes_list is not None:
            ok_batch, validated_items, batch_msg = validate_enrollment_batch(
                image_bytes_list,
                min_required_photos=min_required_photos,
                min_blur=min_blur,
            )
            if not ok_batch:
                return False, 0, batch_msg
        else:
            if not student_dir.is_dir():
                return False, 0, "No saved dataset photos found for this student."
            for img_file in sorted(student_dir.iterdir()):
                if img_file.suffix.lower() not in (".jpg", ".jpeg", ".png"):
                    continue
                raw_bytes = img_file.read_bytes()
                ok, img, face, _ = validate_enrollment_image_bytes(
                    raw_bytes, detector=detector, min_blur=min_blur
                )
                if ok:
                    validated_items.append((img, face))
            if len(validated_items) < min_required_photos:
                return False, len(validated_items), "Insufficient usable face photos in student dataset."
    elif len(validated_items) < min_required_photos:
        return False, len(validated_items), f"At least {min_required_photos} clear face photos are required."

    ok_cons, clean_vectors, cons_count, cons_msg = _extract_consistent_embeddings(
        validated_items, recognizer, min_required_photos=min_required_photos
    )
    if not ok_cons:
        return False, cons_count, cons_msg

    if image_bytes_list is not None:
        ok_save, saved_cnt, save_msg = save_validated_enrollment_photos(
            safe_name,
            validated_items,
            dataset_dir=dataset_dir,
            allow_overwrite=allow_overwrite,
        )
        if not ok_save:
            return False, 0, save_msg

    emb_path = Path(embeddings_path)
    emb_path.parent.mkdir(parents=True, exist_ok=True)
    collision_warnings = []
    with _EMBEDDINGS_LOCK:
        existing_embeddings = {}
        if emb_path.is_file():
            with open(emb_path, "rb") as f:
                loaded = pickle.load(f)
                if isinstance(loaded, dict):
                    existing_embeddings = loaded
        if not allow_overwrite and any(
            str(k).strip().lower() == safe_name.lower() for k in existing_embeddings
        ):
            return False, len(validated_items), f"SFace templates already exist for '{safe_name}'."

        collision_warnings = find_cross_student_collisions(
            safe_name, clean_vectors, existing_embeddings
        )
        if collision_warnings:
            top_name, top_sim = collision_warnings[0]
            camera_logger.warning(
                "Cross-student template similarity warning during enrollment for '%s': matches '%s' (sim=%.4f).",
                safe_name,
                top_name,
                top_sim,
            )

        if emb_path.is_file():
            backup_embeddings_file(emb_path)

        existing_embeddings[safe_name] = clean_vectors
        tmp_path = emb_path.with_suffix(".pkl.tmp")
        with open(tmp_path, "wb") as f:
            pickle.dump(existing_embeddings, f)
        os.replace(tmp_path, emb_path)

    msg = "SFace templates generated successfully."
    if collision_warnings:
        top_name, top_sim = collision_warnings[0]
        msg += f" Warning: high similarity ({top_sim:.2f}) with existing template '{top_name}'."
    return True, len(clean_vectors), msg


def _l2_normalize_rows(vectors):
    arr = np.asarray(vectors, dtype=np.float32)
    if arr.size == 0:
        return np.empty((0, 0), dtype=np.float32)
    if arr.ndim == 1:
        arr = arr.reshape(1, -1)
    norms = np.linalg.norm(arr, axis=1, keepdims=True)
    valid = norms[:, 0] > 0
    if not np.any(valid):
        return np.empty((0, arr.shape[1]), dtype=np.float32)
    return arr[valid] / norms[valid]


def analyze_embedding_consistency(vectors, outlier_min_similarity=TEMPLATE_OUTLIER_MIN_SIMILARITY):
    """
    Evaluate unit-normalized embeddings for a student and identify outlier vectors
    whose median pairwise similarity falls below `outlier_min_similarity`.
    """
    arr = _l2_normalize_rows(vectors)
    if len(arr) == 0:
        return {"total": 0, "kept_indices": [], "outlier_indices": [], "median_similarities": []}
    if len(arr) == 1:
        return {"total": 1, "kept_indices": [0], "outlier_indices": [], "median_similarities": [1.0]}

    sim_mat = arr @ arr.T
    med_sims = np.median(sim_mat, axis=1)
    outlier_indices = [int(i) for i, s in enumerate(med_sims) if float(s) < outlier_min_similarity]
    kept_indices = [int(i) for i, s in enumerate(med_sims) if float(s) >= outlier_min_similarity]
    if len(arr) >= 4 and len(kept_indices) < 3:
        ranked_idx = [int(i) for i in np.argsort(-med_sims)]
        kept_indices = sorted(ranked_idx[:3])
        outlier_indices = sorted(i for i in range(len(arr)) if i not in kept_indices)
    elif len(arr) < 4:
        kept_indices = list(range(len(arr)))
        outlier_indices = []

    return {
        "total": int(len(arr)),
        "kept_indices": kept_indices,
        "outlier_indices": outlier_indices,
        "median_similarities": [round(float(s), 4) for s in med_sims],
    }


def build_templates_from_embeddings(
    student_embeddings,
    outlier_min_similarity=TEMPLATE_OUTLIER_MIN_SIMILARITY,
    max_prototypes=TEMPLATE_MAX_PROTOTYPES,
):
    """
    Build normalized, outlier-filtered multi-prototype template matrices (K x D)
    from raw student embeddings without altering stored files.
    """
    templates = {}
    for name, vectors in (student_embeddings or {}).items():
        arr = _l2_normalize_rows(vectors)
        if len(arr) == 0:
            continue

        info = analyze_embedding_consistency(arr, outlier_min_similarity=outlier_min_similarity)
        clean_arr = arr[info["kept_indices"]] if info["kept_indices"] else arr

        cent = clean_arr.mean(axis=0)
        cent_norm = np.linalg.norm(cent)
        if cent_norm <= 0:
            continue
        cent = (cent / cent_norm).astype(np.float32)

        protos = [cent]
        if len(clean_arr) >= 6 and max_prototypes >= 2:
            k_c = min(int(max_prototypes), max(2, len(clean_arr) // 4))
            c_list = [clean_arr[int(np.argmax(clean_arr @ cent))]]
            while len(c_list) < k_c:
                s_mat = clean_arr @ np.stack(c_list, axis=1)
                nxt = int(np.argmin(s_mat.max(axis=1)))
                c_list.append(clean_arr[nxt])
            centers = np.stack(c_list, axis=0)
            for _ in range(8):
                assign = np.argmax(clean_arr @ centers.T, axis=1)
                new_c = []
                for ci in range(k_c):
                    pts = clean_arr[assign == ci]
                    if len(pts) >= 2:
                        m = pts.mean(axis=0)
                        mn = np.linalg.norm(m)
                        if mn > 0:
                            new_c.append((m / mn).astype(np.float32))
                if not new_c:
                    break
                centers = np.stack(new_c, axis=0)
            for c in centers:
                protos.append(c)

        templates[name] = np.stack(protos, axis=0).astype(np.float32)
    return templates


def score_probe_against_templates(probe, templates):
    """Score a normalized probe embedding against 1-D vector or (K, D) multi-prototype templates."""
    p_norm = np.linalg.norm(probe)
    if p_norm <= 0:
        return {}
    p_unit = probe if abs(float(p_norm) - 1.0) < 1e-4 else (probe / p_norm)
    scores = {}
    for name, tmpl in templates.items():
        arr = np.asarray(tmpl, dtype=np.float32)
        if arr.ndim == 1:
            t_norm = np.linalg.norm(arr)
            if t_norm > 0:
                scores[name] = float(np.dot(p_unit, arr / t_norm))
        elif arr.ndim == 2 and len(arr) > 0:
            scores[name] = float(np.max(arr @ p_unit))
    return scores


def load_student_templates(embeddings_path=EMBEDDINGS_PATH):
    with _EMBEDDINGS_LOCK:
        with open(embeddings_path, "rb") as file:
            student_embeddings = pickle.load(file)
    return build_templates_from_embeddings(student_embeddings)


def _extract_quality_face_crop(raw_frame, x, y, w, h, min_size=MIN_UNKNOWN_FACE_SIZE, min_blur=MIN_UNKNOWN_BLUR_VAR):
    """Validate face size, bounds, brightness, and sharpness; return (crop_bgr, blur_score) or (None, 0.0)."""
    if raw_frame is None or raw_frame.size == 0 or w < min_size or h < min_size:
        return None, 0.0

    frame_h, frame_w = raw_frame.shape[:2]
    ix1 = max(0, x)
    iy1 = max(0, y)
    ix2 = min(frame_w, x + w)
    iy2 = min(frame_h, y + h)
    if ix2 <= ix1 or iy2 <= iy1:
        return None, 0.0

    visible_ratio = ((ix2 - ix1) * (iy2 - iy1)) / float(max(1, w * h))
    if visible_ratio < 0.75:
        return None, 0.0

    pad_x = int(w * 0.18)
    pad_y = int(h * 0.18)
    cx1 = max(0, x - pad_x)
    cy1 = max(0, y - pad_y)
    cx2 = min(frame_w, x + w + pad_x)
    cy2 = min(frame_h, y + h + pad_y)
    crop = raw_frame[cy1:cy2, cx1:cx2]
    if crop.size == 0 or crop.shape[0] < min_size or crop.shape[1] < min_size:
        return None, 0.0

    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) if len(crop.shape) == 3 else crop
    mean_brightness = float(gray.mean())
    if mean_brightness < 25.0 or mean_brightness > 235.0:
        return None, 0.0

    blur_score = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    if blur_score < min_blur:
        return None, blur_score

    if crop.shape[1] > 320:
        scale = 320.0 / float(crop.shape[1])
        crop = cv2.resize(crop, (320, max(1, int(crop.shape[0] * scale))), interpolation=cv2.INTER_AREA)
    return crop.copy(), round(blur_score, 2)


def _bbox_iou(box_a, box_b):
    ax, ay, aw, ah = box_a
    bx, by, bw, bh = box_b
    ix1 = max(ax, bx)
    iy1 = max(ay, by)
    ix2 = min(ax + aw, bx + bw)
    iy2 = min(ay + ah, by + bh)
    iw = max(0, ix2 - ix1)
    ih = max(0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    union = (aw * ah) + (bw * bh) - inter
    return float(inter) / float(max(1, union))


def _solve_min_cost_assignment(cost_matrix, max_valid_cost=1e5):
    """
    Exact Jonker-Volgenant / Hungarian min-cost bipartite assignment for small matrices.
    Returns list of (row_idx, col_idx) pairs with cost < max_valid_cost.
    """
    n_rows = len(cost_matrix)
    if n_rows == 0:
        return []
    n_cols = len(cost_matrix[0])
    if n_cols == 0:
        return []

    transposed = False
    if n_rows > n_cols:
        transposed = True
        mat = [[cost_matrix[r][c] for r in range(n_rows)] for c in range(n_cols)]
        n_rows, n_cols = n_cols, n_rows
    else:
        mat = [list(row) for row in cost_matrix]

    inf = 1e9
    u = [0.0] * (n_rows + 1)
    v = [0.0] * (n_cols + 1)
    p = [0] * (n_cols + 1)
    way = [0] * (n_cols + 1)

    for i in range(1, n_rows + 1):
        p[0] = i
        j0 = 0
        minv = [inf] * (n_cols + 1)
        used = [False] * (n_cols + 1)
        row_vals = mat[i - 1]
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = inf
            j1 = 0
            r_vals = mat[i0 - 1]
            for j in range(1, n_cols + 1):
                if not used[j]:
                    cur = r_vals[j - 1] - u[i0] - v[j]
                    if cur < minv[j]:
                        minv[j] = cur
                        way[j] = j0
                    if minv[j] < delta:
                        delta = minv[j]
                        j1 = j
            for j in range(n_cols + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break

    pairs = []
    for j in range(1, n_cols + 1):
        if p[j] != 0:
            r_idx = p[j] - 1
            c_idx = j - 1
            if mat[r_idx][c_idx] < max_valid_cost:
                pairs.append((c_idx, r_idx) if transposed else (r_idx, c_idx))
    return pairs


class SFaceTracker:
    """Multi-face tracker with global association, occlusion grace, and embedding re-ID."""

    def __init__(
        self,
        detector,
        recognizer,
        student_templates,
        unknown_cooldown_seconds=UNKNOWN_CAPTURE_COOLDOWN_SECONDS,
        min_blur_var=MIN_UNKNOWN_BLUR_VAR,
        min_recognition_blur_var=MIN_RECOGNITION_BLUR_VAR,
        min_recognition_face_size=MIN_RECOGNITION_FACE_SIZE,
        min_recognition_det_score=MIN_RECOGNITION_DET_SCORE,
        max_lost_frames=MAX_TRACK_LOST_FRAMES,
        reid_ttl_seconds=REID_TTL_SECONDS,
        reid_similarity_threshold=REID_SIMILARITY_THRESHOLD,
        identity_grace_frames=IDENTITY_GRACE_FRAMES,
        unknown_confirm_frames=UNKNOWN_REQUIRED_FRAMES,
        uncertain_similarity_threshold=UNCERTAIN_SIMILARITY_THRESHOLD,
        max_uncertain_frames=MAX_UNCERTAIN_FRAMES,
        min_unknown_face_size=MIN_UNKNOWN_FACE_SIZE,
    ):
        self.detector = detector
        self.recognizer = recognizer
        self.student_templates = student_templates
        self._templates_lock = threading.Lock()
        self.unknown_cooldown_seconds = unknown_cooldown_seconds
        self.min_blur_var = min_blur_var
        self.min_recognition_blur_var = (
            0.0 if float(min_blur_var) <= 0.0 else float(min_recognition_blur_var)
        )
        self.min_recognition_face_size = max(1, int(min_recognition_face_size))
        self.min_recognition_det_score = float(min_recognition_det_score)
        self.max_lost_frames = max(0, int(max_lost_frames))
        self.reid_ttl_seconds = max(0.0, float(reid_ttl_seconds))
        self.reid_similarity_threshold = float(reid_similarity_threshold)
        self.identity_grace_frames = max(0, int(identity_grace_frames))
        self.unknown_confirm_frames = max(1, int(unknown_confirm_frames))
        self.uncertain_similarity_threshold = float(uncertain_similarity_threshold)
        self.max_uncertain_frames = max(0, int(max_uncertain_frames))
        self.min_unknown_face_size = max(1, int(min_unknown_face_size))
        self.face_histories = {}
        self.lost_tracks = {}
        self.next_face_id = 0
        self._frame_index = 0
        self.current_unknown_count = 0
        self.current_unknown_tracks = []
        self.pending_unknown_captures = []
        self.resolved_unknown_tracks = []
        self._recent_unknown_captures = []

    def update_templates(self, new_templates):
        with self._templates_lock:
            self.student_templates = dict(new_templates or {})

    @staticmethod
    def _update_ema_embedding(track, feature):
        if feature is None:
            return
        prev = track.get("ema_embedding")
        if prev is None:
            track["ema_embedding"] = feature.copy()
            return
        blended = (0.7 * prev) + (0.3 * feature)
        norm = np.linalg.norm(blended)
        if norm > 0:
            track["ema_embedding"] = (blended / norm).astype(np.float32)

    def _new_track(self, center_x, center_y, bbox):
        return {
            "center": (center_x, center_y),
            "bbox": bbox,
            "history": deque(maxlen=REQUIRED_MATCHES),
            "name": None,
            "confirmed_name": None,
            "unknown_count": 0,
            "uncertain_streak": 0,
            "has_unknown_capture": False,
            "miss_streak": 0,
            "missed_frames": 0,
            "ema_embedding": None,
            "last_score": 0.0,
            "last_margin": 0.0,
        }

    def _prune_lost_tracks(self, now_epoch):
        for tid in list(self.lost_tracks.keys()):
            lt = self.lost_tracks[tid]
            lt["missed_frames"] = lt.get("missed_frames", 0) + 1
            if (
                lt["missed_frames"] > self.max_lost_frames
                or (now_epoch - lt.get("lost_at_epoch", now_epoch)) > self.reid_ttl_seconds
            ):
                del self.lost_tracks[tid]
        if len(self.lost_tracks) > MAX_LOST_TRACKS:
            ordered = sorted(
                self.lost_tracks.items(),
                key=lambda item: item[1].get("lost_at_frame", 0),
            )
            for tid, _ in ordered[: len(self.lost_tracks) - MAX_LOST_TRACKS]:
                del self.lost_tracks[tid]

    def _associate_detections(self, detections, now_epoch):
        """
        Associate detections globally to active tracks using position, IoU, size, and
        SFace appearance similarity, then attempt re-ID against buffered lost tracks.
        Returns list of track_ids aligned with `detections`, plus `used_track_ids`.
        """
        n_det = len(detections)
        assigned_track_ids = [None] * n_det
        used_track_ids = set()
        disallowed = 1e6

        active_ids = list(self.face_histories.keys())
        if n_det > 0 and active_ids:
            cost_mat = [[disallowed] * len(active_ids) for _ in range(n_det)]
            for d_idx, det in enumerate(detections):
                cx, cy = det["center"]
                x, y, w, h = det["bbox"]
                det_area = max(1, w * h)
                feat = det["feature"]
                for t_idx, tid in enumerate(active_ids):
                    old_track = self.face_histories[tid]
                    old_x, old_y = old_track["center"]
                    old_bbox = old_track.get("bbox") or (old_x - w // 2, old_y - h // 2, w, h)
                    old_area = max(1, old_bbox[2] * old_bbox[3])
                    spatial_limit = max(MAX_TRACK_DISTANCE, 1.8 * max(w, h, old_bbox[2], old_bbox[3]))
                    dist = ((cx - old_x) ** 2 + (cy - old_y) ** 2) ** 0.5
                    iou = _bbox_iou(det["bbox"], old_bbox)
                    size_ratio = min(det_area, old_area) / float(max(det_area, old_area))

                    if not ((dist <= spatial_limit and size_ratio >= 0.35) or iou >= 0.15):
                        continue

                    track_emb = old_track.get("ema_embedding")
                    if feat is not None and track_emb is not None:
                        emb_sim = float(np.dot(feat, track_emb))
                        if old_track.get("name") is not None and emb_sim < TRACK_SWITCH_EMB_MIN:
                            continue
                        spatial_cost = (dist / max(1.0, spatial_limit)) * 0.55 + (1.0 - iou) * 0.20
                        app_cost = (1.0 - max(-1.0, min(1.0, emb_sim))) * 0.75
                        cost_mat[d_idx][t_idx] = spatial_cost + app_cost
                    else:
                        cost_mat[d_idx][t_idx] = (dist / max(1.0, spatial_limit)) * 0.80 + (1.0 - iou) * 0.20

            for d_idx, t_idx in _solve_min_cost_assignment(cost_mat, max_valid_cost=disallowed * 0.5):
                tid = active_ids[t_idx]
                assigned_track_ids[d_idx] = tid
                used_track_ids.add(tid)

        # Re-identify unmatched detections against temporarily lost tracks.
        unmatched_d_idxs = [i for i, tid in enumerate(assigned_track_ids) if tid is None]
        lost_ids = [
            tid for tid, lt in self.lost_tracks.items()
            if tid not in used_track_ids and lt.get("ema_embedding") is not None
        ]
        if unmatched_d_idxs and lost_ids:
            reid_mat = [[disallowed] * len(lost_ids) for _ in range(len(unmatched_d_idxs))]
            for row_i, d_idx in enumerate(unmatched_d_idxs):
                det = detections[d_idx]
                feat = det["feature"]
                if feat is None:
                    continue
                sims = []
                for tid in lost_ids:
                    lt = self.lost_tracks[tid]
                    sims.append((tid, float(np.dot(feat, lt["ema_embedding"]))))
                sorted_sims = sorted((s for _, s in sims), reverse=True)
                best_sim = sorted_sims[0]
                second_sim = sorted_sims[1] if len(sorted_sims) > 1 else -1.0
                for col_i, (tid, sim) in enumerate(sims):
                    if sim < self.reid_similarity_threshold:
                        continue
                    # Reject ambiguous re-ID if another lost track is nearly as similar.
                    if len(sorted_sims) > 1 and sim == best_sim and (best_sim - second_sim) < REID_MIN_MARGIN:
                        continue
                    if len(sorted_sims) > 1 and sim < best_sim and (best_sim - sim) < REID_MIN_MARGIN:
                        continue
                    lt = self.lost_tracks[tid]
                    old_x, old_y = lt["center"]
                    cx, cy = det["center"]
                    dist = ((cx - old_x) ** 2 + (cy - old_y) ** 2) ** 0.5
                    dist_norm = min(1.0, dist / float(max(MAX_TRACK_DISTANCE * 3, 1)))
                    reid_mat[row_i][col_i] = (1.0 - sim) + 0.08 * dist_norm

            for row_i, col_i in _solve_min_cost_assignment(reid_mat, max_valid_cost=disallowed * 0.5):
                d_idx = unmatched_d_idxs[row_i]
                tid = lost_ids[col_i]
                restored = self.lost_tracks.pop(tid)
                restored["missed_frames"] = 0
                restored["miss_streak"] = 0
                self.face_histories[tid] = restored
                assigned_track_ids[d_idx] = tid
                used_track_ids.add(tid)

        # Create fresh tracks for remaining detections.
        for d_idx, tid in enumerate(assigned_track_ids):
            if tid is None:
                det = detections[d_idx]
                new_id = self.next_face_id
                self.next_face_id += 1
                self.face_histories[new_id] = self._new_track(
                    det["center"][0], det["center"][1], det["bbox"]
                )
                assigned_track_ids[d_idx] = new_id
                used_track_ids.add(new_id)

        return assigned_track_ids, used_track_ids

    def process_frame(self, frame):
        self.pending_unknown_captures = []
        self.resolved_unknown_tracks = []
        if frame is None or frame.size == 0:
            return []

        self._frame_index += 1
        now_epoch = time.time()
        self._prune_lost_tracks(now_epoch)

        height, width = frame.shape[:2]
        self.detector.setInputSize((width, height))
        _, faces = self.detector.detect(frame)

        if faces is None:
            faces = []

        raw_frame = frame.copy() if len(faces) > 0 else None
        self._recent_unknown_captures = [
            (ts, vec)
            for ts, vec in self._recent_unknown_captures
            if (now_epoch - ts) < self.unknown_cooldown_seconds
        ]

        detections = []
        for face in faces:
            x, y, w, h = map(int, face[:4])
            center_x = x + w // 2
            center_y = y + h // 2
            det_score = float(face[14]) if len(face) > 14 else 1.0
            ix1, iy1 = max(0, x), max(0, y)
            ix2, iy2 = min(width, x + w), min(height, y + h)
            visible_ratio = (
                ((ix2 - ix1) * (iy2 - iy1)) / float(max(1, w * h))
                if (ix2 > ix1 and iy2 > iy1)
                else 0.0
            )
            quality_ok = (
                w >= self.min_recognition_face_size
                and h >= self.min_recognition_face_size
                and det_score >= self.min_recognition_det_score
                and visible_ratio >= 0.65
            )
            blur_var = None
            if quality_ok and (self.min_recognition_blur_var > 0.0 or self.min_blur_var > 0.0):
                crop = frame[iy1:iy2, ix1:ix2]
                if crop.size == 0:
                    quality_ok = False
                else:
                    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) if len(crop.shape) == 3 else crop
                    blur_var = float(cv2.Laplacian(gray, cv2.CV_64F).var())
                    if self.min_recognition_blur_var > 0.0 and blur_var < self.min_recognition_blur_var:
                        quality_ok = False

            unknown_quality_ok = (
                quality_ok
                and w >= self.min_unknown_face_size
                and h >= self.min_unknown_face_size
                and visible_ratio >= 0.75
                and (self.min_blur_var <= 0.0 or (blur_var is not None and blur_var >= self.min_blur_var))
            )

            norm_feature = None
            if quality_ok:
                aligned = self.recognizer.alignCrop(frame, face)
                feature = (
                    self.recognizer.feature(aligned)
                    .flatten()
                    .astype(np.float32)
                )
                norm = np.linalg.norm(feature)
                norm_feature = (feature / norm) if norm > 0 else None

            detections.append({
                "face": face,
                "bbox": (x, y, w, h),
                "center": (center_x, center_y),
                "feature": norm_feature,
                "quality_ok": quality_ok,
                "unknown_quality_ok": unknown_quality_ok,
            })

        assigned_track_ids, used_track_ids = self._associate_detections(detections, now_epoch)

        with self._templates_lock:
            templates_snapshot = dict(self.student_templates)

        per_det_state = []
        for d_idx, det in enumerate(detections):
            tid = assigned_track_ids[d_idx]
            track = self.face_histories[tid]
            track["center"] = det["center"]
            track["bbox"] = det["bbox"]
            track["missed_frames"] = 0
            feature = det["feature"]

            if not det["quality_ok"]:
                # Hold existing confirmed identity gently during transient blur/clipping; do not pollute history or unknowns.
                if track.get("name") is not None:
                    if track.get("miss_streak", 0) < self.identity_grace_frames:
                        track["miss_streak"] = track.get("miss_streak", 0) + 1
                    else:
                        track["history"].clear()
                        track["name"] = None
                        track["miss_streak"] = 0
                per_det_state.append((d_idx, tid, False, 0.0, 0.0))
                continue

            if feature is None:
                if track.get("name") is not None and track.get("miss_streak", 0) < self.identity_grace_frames:
                    track["miss_streak"] = track.get("miss_streak", 0) + 1
                else:
                    track["history"].clear()
                    track["name"] = None
                    track["miss_streak"] = 0
                per_det_state.append((d_idx, tid, False, 0.0, 0.0))
                continue

            self._update_ema_embedding(track, feature)

            scores = score_probe_against_templates(feature, templates_snapshot)

            if not scores:
                per_det_state.append((d_idx, tid, False, 0.0, 0.0))
                continue

            ranked = sorted(
                scores.items(),
                key=lambda item: item[1],
                reverse=True,
            )

            best_name, best_score = ranked[0]
            second_score = ranked[1][1] if len(ranked) > 1 else -1.0
            margin = best_score - second_score

            confident_match = (
                best_score >= SIMILARITY_THRESHOLD
                and margin >= MIN_SIMILARITY_MARGIN
            )

            if confident_match:
                # Clear an old identity immediately if a different student matches confidently.
                if track["name"] is not None and track["name"] != best_name:
                    track["name"] = None
                    track["history"].clear()
                elif track["history"] and track["history"][-1] != best_name:
                    track["history"].clear()
                track["history"].append(best_name)
                track["unknown_count"] = 0
                track["uncertain_streak"] = 0
                track["miss_streak"] = 0
                track["last_score"] = best_score
                track["last_margin"] = margin
            else:
                confirmed_name = track.get("confirmed_name")
                matches_confirmed_candidate = bool(
                    confirmed_name
                    and scores.get(confirmed_name, -1.0) >= self.uncertain_similarity_threshold
                )
                is_uncertain = (
                    best_score >= self.uncertain_similarity_threshold
                    or matches_confirmed_candidate
                    or (
                        len(track["history"]) > 0
                        and best_score >= max(0.35, self.uncertain_similarity_threshold - 0.05)
                    )
                )

                if track["name"] is not None and track.get("miss_streak", 0) < self.identity_grace_frames:
                    track["miss_streak"] = track.get("miss_streak", 0) + 1
                else:
                    was_confirmed = track["name"] is not None
                    track["name"] = None
                    track["miss_streak"] = 0
                    if was_confirmed:
                        track["history"].clear()
                    if is_uncertain:
                        track["uncertain_streak"] = track.get("uncertain_streak", 0) + 1
                        if track["uncertain_streak"] > self.identity_grace_frames:
                            track["history"].clear()
                        uncertain_limit = (
                            self.max_uncertain_frames * 2
                            if matches_confirmed_candidate
                            else self.max_uncertain_frames
                        )
                        if track["uncertain_streak"] <= uncertain_limit:
                            track["unknown_count"] = 0
                        else:
                            track["history"].clear()
                            track["confirmed_name"] = None
                            if det.get("unknown_quality_ok", True):
                                track["unknown_count"] = track.get("unknown_count", 0) + 1
                    else:
                        track["history"].clear()
                        track["confirmed_name"] = None
                        track["uncertain_streak"] = 0
                        if det.get("unknown_quality_ok", True):
                            track["unknown_count"] = track.get("unknown_count", 0) + 1

            newly_or_currently_confirmed = False
            if confident_match and len(track["history"]) == REQUIRED_MATCHES:
                counts = Counter(track["history"])
                candidate, count = counts.most_common(1)[0]
                if count == REQUIRED_MATCHES:
                    track["name"] = candidate
                    track["confirmed_name"] = candidate
                    track["unknown_count"] = 0
                    track["uncertain_streak"] = 0
                    track["last_score"] = best_score
                    track["last_margin"] = margin
                    newly_or_currently_confirmed = True

            per_det_state.append((d_idx, tid, newly_or_currently_confirmed, best_score, margin))

        # Prevent duplicate confirmed identities across simultaneous tracks in the same frame.
        claims_by_name = {}
        for idx_pos, (d_idx, tid, is_confirmed, best_score, margin) in enumerate(per_det_state):
            track = self.face_histories[tid]
            cname = track.get("name")
            if cname:
                score_val = best_score if is_confirmed else track.get("last_score", 0.0)
                claims_by_name.setdefault(cname, []).append((score_val, idx_pos, tid))

        for cname, claimants in claims_by_name.items():
            if len(claimants) <= 1:
                continue
            claimants.sort(key=lambda item: item[0], reverse=True)
            for _, idx_pos, dup_tid in claimants[1:]:
                dup_track = self.face_histories[dup_tid]
                dup_track["name"] = None
                dup_track["confirmed_name"] = None
                dup_track["history"].clear()
                dup_track["miss_streak"] = 0
                dup_track["uncertain_streak"] = 0
                dup_track["unknown_count"] = 0
                d_idx, tid, _, b_sc, m_sc = per_det_state[idx_pos]
                per_det_state[idx_pos] = (d_idx, tid, False, b_sc, m_sc)

        stable_matches = []
        for d_idx, tid, is_confirmed, best_score, margin in per_det_state:
            det = detections[d_idx]
            face = det["face"]
            x, y, w, h = det["bbox"]
            feature = det["feature"]
            track = self.face_histories[tid]

            if is_confirmed and track.get("name"):
                stable_matches.append({
                    "student_name": track["name"],
                    "track_id": tid,
                    "similarity": round(best_score, 3),
                    "margin": round(margin, 3),
                })
                if track.get("has_unknown_capture"):
                    track["has_unknown_capture"] = False
                    self.resolved_unknown_tracks.append({
                        "track_id": tid,
                        "student_name": track["name"],
                    })

            if track["name"]:
                display_name = track["name"]
                box_color = (0, 255, 0)  # Green: recognized
            elif track["unknown_count"] >= self.unknown_confirm_frames:
                display_name = "UNKNOWN"
                box_color = (0, 0, 255)  # Red: unknown

                last_cap_ts = track.get("last_capture_ts")
                if feature is not None and (
                    last_cap_ts is None or (now_epoch - last_cap_ts) >= self.unknown_cooldown_seconds
                ):
                    is_dup_embedding = any(
                        float(np.dot(feature, prev_vec)) >= UNKNOWN_DEDUP_SIMILARITY
                        for _, prev_vec in self._recent_unknown_captures
                    )
                    if not is_dup_embedding and raw_frame is not None:
                        crop_bgr, blur_score = _extract_quality_face_crop(
                            raw_frame, x, y, w, h, min_blur=self.min_blur_var
                        )
                        if crop_bgr is not None:
                            track["last_capture_ts"] = now_epoch
                            track["has_unknown_capture"] = True
                            self._recent_unknown_captures.append((now_epoch, feature.copy()))
                            det_score = round(float(face[14]), 3) if len(face) > 14 else None
                            self.pending_unknown_captures.append({
                                "track_id": tid,
                                "crop_bgr": crop_bgr,
                                "confidence_score": det_score,
                                "blur_score": blur_score,
                            })
            else:
                display_name = "Checking..."
                box_color = (0, 255, 255)  # Yellow: verifying

            cv2.rectangle(
                frame,
                (x, y),
                (x + w, y + h),
                box_color,
                2,
            )

            cv2.putText(
                frame,
                display_name,
                (x, max(y - 10, 25)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.7,
                box_color,
                2,
                cv2.LINE_AA,
            )

        # Move missing tracks into bounded lost_tracks buffer for short-gap re-identification.
        for track_id in list(self.face_histories.keys()):
            if track_id not in used_track_ids:
                track = self.face_histories.pop(track_id)
                if (
                    self.max_lost_frames > 0
                    and (
                        track.get("ema_embedding") is not None
                        or track.get("name") is not None
                        or track.get("unknown_count", 0) >= 2
                    )
                ):
                    track["missed_frames"] = 0
                    track["lost_at_epoch"] = now_epoch
                    track["lost_at_frame"] = self._frame_index
                    self.lost_tracks[track_id] = track

        now_str = ist_now().strftime("%H:%M:%S")
        unknown_tracks = []
        for track_id in sorted(used_track_ids):
            hist = self.face_histories[track_id]
            if hist.get("unknown_count", 0) >= self.unknown_confirm_frames and not hist.get("name"):
                if "unknown_first_seen" not in hist:
                    hist["unknown_first_seen"] = now_str
                unknown_tracks.append({
                    "track_id": track_id,
                    "label": "UNKNOWN",
                    "frames_seen": hist.get("unknown_count", 0),
                    "first_seen_at": hist["unknown_first_seen"],
                    "last_seen_at": now_str,
                })
        self.current_unknown_tracks = unknown_tracks
        self.current_unknown_count = len(unknown_tracks)

        return stable_matches


# Camera health monitoring & bounded recovery defaults.
DEFAULT_MAX_READ_FAILURES = 15
DEFAULT_FRAME_INACTIVITY_TIMEOUT_SECONDS = 8.0
DEFAULT_FROZEN_STREAM_TIMEOUT_SECONDS = 12.0
DEFAULT_MAX_RECONNECT_ATTEMPTS = 3
DEFAULT_RECONNECT_BACKOFF_SECONDS = (1.0, 2.0, 4.0)


def _sanitize_camera_source_label(raw_source=None):
    """Return a safe, credential-free camera source description for UI and logs."""
    val = (str(raw_source).strip() if raw_source is not None else "")
    if not val:
        env_url = os.environ.get("FACETRACK_CAMERA_URL", "").strip()
        env_idx = os.environ.get("FACETRACK_CAMERA_INDEX", "").strip()
        if env_url:
            val = env_url
        elif env_idx:
            return f"Local Camera (index {env_idx})"
        else:
            return "Local Webcam (auto-detect)"
    if "://" in val:
        masked = re.sub(r"://([^:/@]+):([^/@]+)@", "://***:***@", val)
        masked = re.sub(r"://([^/@]+)@", "://***@", masked)
        parsed = urlparse(masked)
        scheme = (parsed.scheme or "stream").upper()
        return f"{scheme} Stream ({masked})"
    if val.isdigit():
        return f"Local Camera (index {val})"
    return f"Configured Camera ({val})"


def _compute_frame_signature(frame):
    """Compute a fast compact digest of a BGR frame for frozen-stream detection."""
    if frame is None or getattr(frame, "size", 0) == 0:
        return None
    sample = frame[::8, ::8]
    if sample.size == 0:
        sample = frame
    return hashlib.blake2b(np.ascontiguousarray(sample).tobytes(), digest_size=8).digest()


def _default_camera_factory(source_override=None):
    """Open a configured IP/virtual/USB camera, or auto-detect a local camera.

    Optional environment variables:
      FACETRACK_CAMERA_URL   RTSP/HTTP stream URL for a supported IP CCTV camera
      FACETRACK_CAMERA_INDEX Explicit local camera index, e.g. 0, 1, 2

    Without either setting, local camera indices 0-8 are tried using Windows
    DirectShow, Media Foundation, and OpenCV's default backend. A frame must
    actually be readable before a camera is accepted.
    """
    override_str = str(source_override).strip() if source_override is not None else ""
    stream_url = ""
    explicit_index = ""
    if override_str:
        if "://" in override_str:
            stream_url = override_str
        else:
            explicit_index = override_str
    else:
        stream_url = os.environ.get("FACETRACK_CAMERA_URL", "").strip()
        explicit_index = os.environ.get("FACETRACK_CAMERA_INDEX", "").strip()

    if stream_url:
        # IP CCTV / network streams: use the URL supplied by the camera/NVR.
        cap = cv2.VideoCapture(stream_url, cv2.CAP_FFMPEG)
        if cap.isOpened():
            ok, _frame = cap.read()
            if ok:
                camera_logger.info("Connected to configured camera stream: %s", _sanitize_camera_source_label(stream_url))
                return cap
        cap.release()
        raise RuntimeError(
            "Could not read configured RTSP/HTTP stream. Check the CCTV/NVR URL, "
            "network access, credentials, and stream permissions."
        )

    if explicit_index:
        try:
            indices = [int(explicit_index)]
        except ValueError as exc:
            raise RuntimeError("FACETRACK_CAMERA_INDEX must be a number such as 0 or 1.") from exc
    else:
        indices = list(range(0, 9))

    backends = []
    if hasattr(cv2, "CAP_DSHOW"):
        backends.append(("DSHOW", cv2.CAP_DSHOW))
    if hasattr(cv2, "CAP_MSMF"):
        backends.append(("MSMF", cv2.CAP_MSMF))
    backends.append(("AUTO", cv2.CAP_ANY))

    errors = []
    for index in indices:
        for backend_name, backend in backends:
            cap = None
            try:
                cap = cv2.VideoCapture(index, backend)
                if not cap.isOpened():
                    errors.append(f"index {index}/{backend_name}: not opened")
                    cap.release()
                    continue
                ok, frame = cap.read()
                if ok and frame is not None and getattr(frame, "size", 0) > 0:
                    print(
                        f"[FaceTrack Camera] Connected local camera index={index}, backend={backend_name}.",
                        flush=True,
                    )
                    return cap
                errors.append(f"index {index}/{backend_name}: opened but no frame")
            except Exception as exc:
                errors.append(f"index {index}/{backend_name}: {type(exc).__name__}: {exc}")
            if cap is not None:
                cap.release()

    detail = "; ".join(errors[-12:]) or "No local camera devices were detected."
    raise RuntimeError(
        "No readable camera found. Connect/unlock the USB webcam or DroidCam, "
        "close other camera applications, or set FACETRACK_CAMERA_URL for a "
        f"supported IP CCTV stream. Attempts: {detail}"
    )


class RecognitionManager:
    """Thread-safe controller ensuring at most one webcam recognition session runs at a time."""

    def __init__(
        self,
        camera_factory=None,
        now_fn=None,
        min_last_seen_interval_seconds=LAST_SEEN_UPDATE_INTERVAL_SECONDS,
        unknown_faces_dir=None,
        embeddings_path=None,
        tracker_factory=None,
        max_read_failures=DEFAULT_MAX_READ_FAILURES,
        frame_inactivity_timeout_seconds=DEFAULT_FRAME_INACTIVITY_TIMEOUT_SECONDS,
        frozen_stream_timeout_seconds=DEFAULT_FROZEN_STREAM_TIMEOUT_SECONDS,
        max_reconnect_attempts=DEFAULT_MAX_RECONNECT_ATTEMPTS,
        reconnect_backoff_seconds=DEFAULT_RECONNECT_BACKOFF_SECONDS,
        monotonic_fn=None,
    ):
        self._lock = threading.Lock()
        self._frame_lock = threading.Lock()
        self._latest_frame = None
        self._using_default_camera_factory = camera_factory is None
        self._camera_factory = camera_factory or _default_camera_factory
        self._now_fn = now_fn or ist_now
        self._monotonic_fn = monotonic_fn or time.monotonic
        self._tracker_factory = tracker_factory
        self._min_last_seen_interval_seconds = min_last_seen_interval_seconds
        self._unknown_faces_dir = Path(unknown_faces_dir) if unknown_faces_dir else UNKNOWN_FACES_DIR
        self._embeddings_path = Path(embeddings_path) if embeddings_path else EMBEDDINGS_PATH
        self._active_tracker = None

        self._max_read_failures = max(1, int(max_read_failures))
        self._frame_inactivity_timeout_seconds = max(0.05, float(frame_inactivity_timeout_seconds))
        self._frozen_stream_timeout_seconds = max(0.05, float(frozen_stream_timeout_seconds))
        self._max_reconnect_attempts = max(0, int(max_reconnect_attempts))
        backoff = tuple(float(d) for d in (reconnect_backoff_seconds or (1.0, 2.0, 4.0)))
        self._reconnect_backoff_seconds = backoff or (1.0,)

        self._status = "Not Started"
        self._teacher_id = None
        self._lecture_id = None
        self._lecture_label = None
        self._started_at = None
        self._stopped_at = None
        self._error = None
        self._stop_reason = None
        self._events = deque(maxlen=15)
        self._unregistered_seen = {}
        self._attendance_sync_cache = {}
        self._pending_rec_events = 0
        self._last_rec_flush_mono = None
        self._unknown_count = 0
        self._unknown_tracks = []
        self._session_unknown_captures_by_track = {}

        # Camera health monitor state
        self._camera_health = "Disconnected"
        self._last_frame_at = None
        self._last_error_at = None
        self._reconnect_attempts = 0
        self._recovery_count = 0
        self._camera_source = _sanitize_camera_source_label(None)
        self._health_message = "Camera is idle."
        self._health_logs = deque(maxlen=25)

        self._stop_event = None
        self._worker_thread = None

        # Automatic scheduled slot controller
        self._auto_scheduler_enabled = True
        self._authenticated_teacher_id = None
        self._preferred_class_name = None
        self._preferred_division = None
        self._auto_started = False
        self._failed_auto_lectures = set()
        self._manually_stopped_lectures = set()
        self._initialized_dates = set()
        self._reconciled_startup = False
        self._scheduler_stop_event = None
        self._scheduler_thread = None

    def ensure_scheduler_started(self):
        should_reconcile = False
        with self._lock:
            if not self._reconciled_startup:
                self._reconciled_startup = True
                should_reconcile = True
            if self._scheduler_thread is not None and self._scheduler_thread.is_alive():
                return
            stop_ev = threading.Event()
            self._scheduler_stop_event = stop_ev
            self._scheduler_thread = threading.Thread(
                target=self._scheduler_loop,
                args=(stop_ev,),
                daemon=True,
                name="sface-auto-scheduler",
            )
            self._scheduler_thread.start()
        if should_reconcile:
            try:
                reconcile_stale_running_lectures(now=ist_now(self._now_fn()))
            except Exception:
                pass

    def set_authenticated_teacher(self, teacher_id, class_name=None, division=None):
        with self._lock:
            self._authenticated_teacher_id = teacher_id
            if class_name:
                self._preferred_class_name = class_name
            if division:
                self._preferred_division = division
        self.ensure_scheduler_started()

    def clear_authenticated_teacher(self, teacher_id=None):
        with self._lock:
            if teacher_id is None or self._authenticated_teacher_id == teacher_id:
                self._authenticated_teacher_id = None
                self._preferred_class_name = None
                self._preferred_division = None

    def set_auto_scheduler_enabled(self, enabled):
        with self._lock:
            self._auto_scheduler_enabled = bool(enabled)
            if self._auto_scheduler_enabled:
                self._failed_auto_lectures.clear()
                self._manually_stopped_lectures.clear()
                self._initialized_dates.clear()
            return self._auto_scheduler_enabled

    def invalidate_schedule_cache(self, teacher_id=None):
        """Clear cached daily timetable initialization state after timetable or holiday updates."""
        with self._lock:
            if teacher_id is None:
                self._initialized_dates.clear()
            else:
                self._initialized_dates = {
                    key for key in self._initialized_dates if key[0] != teacher_id
                }

    def _scheduler_loop(self, stop_event):
        while not stop_event.is_set():
            try:
                self.run_scheduler_tick()
            except Exception:
                pass
            stop_event.wait(2.0)

    def _flush_pending_recognition_events(self, teacher_id=None, lecture_id=None):
        with self._lock:
            pending = self._pending_rec_events
            tid = teacher_id if teacher_id is not None else self._teacher_id
            lid = lecture_id if lecture_id is not None else self._lecture_id
            if pending <= 0 or tid is None or lid is None:
                return
            self._pending_rec_events = 0
            self._last_rec_flush_mono = self._monotonic_fn()
        try:
            increment_lecture_recognition_events(tid, lid, pending)
        except Exception:
            pass

    def _close_expired_session(self, end_now):
        """Stop an expired running lecture session at boundary without marking manual stop."""
        with self._lock:
            if self._status != "Running":
                return False
            teacher_id = self._teacher_id
            lecture_id = self._lecture_id
            self._stop_reason = "Scheduled lecture time ended."
            self._add_event("info", "Recognition stopped automatically at lecture end time.")
            stop_event = self._stop_event
            thread_to_join = self._worker_thread
            if stop_event:
                stop_event.set()

        if thread_to_join and thread_to_join.is_alive():
            thread_to_join.join(timeout=4.0)

        self._flush_pending_recognition_events(teacher_id=teacher_id, lecture_id=lecture_id)

        with self._lock:
            if thread_to_join and thread_to_join.is_alive():
                return False
            self._status = "Stopped"
            self._camera_health = "Disconnected"
            self._health_message = "Camera stopped automatically at lecture end time."
            self._stopped_at = end_now.strftime("%H:%M:%S")
            self._auto_started = False
            self._unknown_count = 0
            self._unknown_tracks = []
            self._attendance_sync_cache.clear()
            self._session_unknown_captures_by_track.clear()
            self._pending_rec_events = 0
            self._last_rec_flush_mono = None
            self._active_tracker = None
            self._worker_thread = None
            self._stop_event = None

        if teacher_id is not None and lecture_id is not None:
            latest_lecture = get_lecture_for_teacher(teacher_id, lecture_id, now=end_now)
            if latest_lecture and latest_lecture.get("session_status") == "Running":
                update_lecture_session_status(
                    teacher_id,
                    lecture_id,
                    "Completed",
                    status_reason="Scheduled lecture time ended.",
                    ended_at=end_now.strftime("%Y-%m-%d %H:%M:%S"),
                )
        return True

    def run_scheduler_tick(self):
        now = ist_now(self._now_fn())

        with self._lock:
            auth_teacher_id = self._authenticated_teacher_id
            enabled = self._auto_scheduler_enabled
            pref_class = self._preferred_class_name
            pref_div = self._preferred_division
            running = self._status == "Running"
            running_teacher_id = self._teacher_id
            running_lecture_id = self._lecture_id
            reconciled = self._reconciled_startup
            if not reconciled:
                self._reconciled_startup = True

        if not reconciled:
            reconcile_stale_running_lectures(running_lecture_id=running_lecture_id, now=now)

        # 1. At lecture boundaries or 15:00 end-of-day, close any expired running lecture.
        if running and running_teacher_id is not None and running_lecture_id is not None:
            running_lecture = get_lecture_for_teacher(
                running_teacher_id,
                running_lecture_id,
                now=now,
                running_lecture_id=running_lecture_id,
            )
            if not running_lecture or not is_lecture_active_now(running_lecture, now):
                closed = self._close_expired_session(now)
                if not closed:
                    return False
            else:
                return False

        if not enabled:
            return False

        # 2. Resolve active teacher (logged-in teacher, or configured/primary teacher).
        teacher_id = auth_teacher_id
        if not teacher_id:
            preferred_env = os.environ.get("FACETRACK_SCHEDULER_TEACHER_ID")
            try:
                pref_id = int(preferred_env) if preferred_env else None
            except ValueError:
                pref_id = None
            sched_teacher = get_scheduler_teacher(preferred_teacher_id=pref_id)
            if sched_teacher:
                teacher_id = sched_teacher["id"]
                if not pref_class:
                    pref_class = sched_teacher.get("class_name")
                if not pref_div:
                    pref_div = sched_teacher.get("division")

        if not teacher_id:
            return False

        # 3. Skip automatic lecture generation and auto-camera start on holidays / weekly offs.
        today_str = now.strftime("%Y-%m-%d")
        off_info = is_weekly_off_or_holiday(teacher_id, today_str)
        if off_info["is_off"]:
            return False

        # 4. Auto-initialize today's timetable once per day per teacher.
        init_key = (teacher_id, today_str)
        with self._lock:
            already_initialized = init_key in self._initialized_dates
        if not already_initialized:
            ensure_daily_timetable_lectures(teacher_id=teacher_id, target_date=today_str, now=now)
            with self._lock:
                self._initialized_dates.add(init_key)

        # 5. Find currently active lecture.
        active_lecture = get_active_lecture_for_teacher(
            teacher_id,
            now=now,
            class_name=pref_class,
            division=pref_div,
        )
        if not active_lecture:
            return False

        lecture_id = active_lecture["id"]
        with self._lock:
            if (
                self._status == "Running"
                or lecture_id in self._failed_auto_lectures
                or lecture_id in self._manually_stopped_lectures
            ):
                return False

        ok, _, status_code = self.start_session(teacher_id, lecture_id, auto_started=True)
        if not ok and status_code in (500, 503):
            with self._lock:
                self._failed_auto_lectures.add(lecture_id)
        return ok

    def _add_event(self, kind, message):
        timestamp = ist_now(self._now_fn()).strftime("%H:%M:%S")
        self._events.appendleft({
            "time": timestamp,
            "kind": kind,
            "message": message,
        })

    def _append_health_log_locked(self, level, action_type, message, now_dt=None):
        """Append a camera health log entry while the caller holds ``self._lock``."""
        now_dt = ist_now(self._now_fn() if now_dt is None else now_dt)
        entry = {
            "timestamp": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "level": level,
            "action": action_type,
            "message": message,
        }
        self._health_logs.appendleft(entry)
        return entry

    def _emit_health_log(self, level, action_type, message, teacher_id=None, lecture_id=None):
        """Emit camera logger and DB audit entries outside ``self._lock``."""
        if level == "error":
            camera_logger.error("[lecture=%s] %s", lecture_id, message)
        elif level == "warning":
            camera_logger.warning("[lecture=%s] %s", lecture_id, message)
        else:
            camera_logger.info("[lecture=%s] %s", lecture_id, message)

        if teacher_id is not None:
            try:
                record_audit_log(
                    teacher_id,
                    action_type,
                    "camera",
                    lecture_id,
                    message,
                    details={"lecture_id": lecture_id, "level": level},
                )
            except Exception:
                pass

    def _record_health_log(self, level, action_type, message, teacher_id=None, lecture_id=None):
        with self._lock:
            self._append_health_log_locked(level, action_type, message)
        self._emit_health_log(
            level,
            action_type,
            message,
            teacher_id=teacher_id,
            lecture_id=lecture_id,
        )

    def _open_configured_camera(self, teacher_id, lecture):
        """Open camera using configured per-class source or injected factory."""
        camera = None
        camera_error = None
        camera_opened = False
        source_override = None
        if self._using_default_camera_factory and lecture is not None:
            try:
                source_override = resolve_camera_for_class(
                    teacher_id, lecture.get("class_name"), lecture.get("division")
                )
            except Exception:
                source_override = None
        source_label = _sanitize_camera_source_label(source_override)
        try:
            if self._using_default_camera_factory and source_override:
                camera = self._camera_factory(source_override=source_override)
            else:
                camera = self._camera_factory()
            if camera is None:
                camera_error = "Camera factory returned None."
            else:
                camera_opened = bool(camera.isOpened())
                if not camera_opened:
                    camera_error = (
                        "OpenCV returned a camera object, but isOpened() is False. "
                        "Check the camera device index/URL and close other camera apps."
                    )
        except Exception as exc:
            camera_error = f"{type(exc).__name__}: {exc}"
            camera_opened = False

        if not camera_opened and camera is not None:
            try:
                camera.release()
            except Exception:
                pass
            camera = None

        return camera, camera_opened, camera_error, source_label

    def _build_tracker(self):
        if not (YUNET_PATH.is_file() and SFACE_PATH.is_file() and self._embeddings_path.is_file()):
            return None, "Recognition model files are unavailable on the server."

        try:
            templates = load_student_templates(self._embeddings_path)
            if not templates:
                return None, "No student face embeddings are available."
            detector = cv2.FaceDetectorYN_create(
                os.fspath(YUNET_PATH), "", (320, 320), 0.8, 0.3, 5000
            )
            recognizer = cv2.FaceRecognizerSF_create(os.fspath(SFACE_PATH), "")
            return SFaceTracker(detector, recognizer, templates), None
        except Exception:
            return None, "Unable to initialize the SFace recognition engine."

    def reload_templates(self):
        """Reload SFace embeddings into the active tracker without restarting the app."""
        if not self._embeddings_path.is_file():
            return False
        try:
            templates = load_student_templates(self._embeddings_path)
        except Exception:
            return False
        with self._lock:
            tracker = self._active_tracker
            self._attendance_sync_cache = {
                k: v for k, v in self._attendance_sync_cache.items()
                if v.get("status") != "unregistered"
            }
        if tracker is not None and hasattr(tracker, "update_templates"):
            tracker.update_templates(templates)
        return True

    def start_session(self, teacher_id, lecture_id, tracker_override=None, auto_started=False):
        lecture = get_lecture_for_teacher(teacher_id, lecture_id)
        if not lecture:
            return False, "Selected lecture was not found or is unauthorized.", 404

        now = ist_now(self._now_fn())
        if not is_lecture_active_now(lecture, now):
            return (
                False,
                (
                    f"Recognition can only be started during the scheduled lecture window "
                    f"({lecture['lecture_date']} {format_time_12h(lecture['start_time'])}–{format_time_12h(lecture['end_time'])})."
                ),
                400,
            )

        open_failed_err = None
        with self._lock:
            if not auto_started:
                self._failed_auto_lectures.discard(lecture_id)
                self._manually_stopped_lectures.discard(lecture_id)

            if self._status == "Running":
                if self._teacher_id == teacher_id and self._lecture_id == lecture_id:
                    return True, "Recognition is already running for this lecture.", 200
                return (
                    False,
                    "Camera is currently busy with another active recognition session.",
                    409,
                )

            if tracker_override is not None:
                tracker, init_error = tracker_override, None
            elif self._tracker_factory is not None:
                tracker, init_error = self._tracker_factory()
            else:
                tracker, init_error = self._build_tracker()

            if init_error:
                self._status = "Stopped"
                self._camera_health = "Error"
                self._last_error_at = now.strftime("%Y-%m-%d %H:%M:%S")
                self._health_message = init_error
                self._teacher_id = teacher_id
                self._lecture_id = lecture_id
                self._auto_started = False
                self._error = init_error
                update_lecture_session_status(
                    teacher_id,
                    lecture_id,
                    "Failed",
                    status_reason=init_error,
                    ended_at=now.strftime("%Y-%m-%d %H:%M:%S"),
                )
                return False, init_error, 500

            # Open the configured camera and preserve the underlying error for diagnosis.
            camera, camera_opened, camera_error, source_label = self._open_configured_camera(
                teacher_id, lecture
            )
            self._camera_source = source_label

            print(
                f"[FaceTrack Camera Debug] opened={camera_opened}; "
                f"source={source_label}; error={camera_error or 'None'}",
                flush=True,
            )

            if not camera_opened:
                open_failed_err = (
                    "Unable to open the configured camera. "
                    f"Details: {camera_error or 'OpenCV could not open the device.'} "
                    "Confirm DroidCam Client/webcam is connected, close other camera apps, "
                    "and check that the configured camera index or stream URL is correct."
                )
                self._status = "Stopped"
                self._camera_health = "Error"
                self._last_error_at = now.strftime("%Y-%m-%d %H:%M:%S")
                self._health_message = open_failed_err
                self._reconnect_attempts = 0
                self._teacher_id = teacher_id
                self._lecture_id = lecture_id
                self._auto_started = False
                self._lecture_label = (
                    f"{lecture['subject']} ({lecture['class_name']} {lecture['division']})"
                )
                self._stopped_at = now.strftime("%H:%M:%S")
                self._error = open_failed_err
                self._stop_reason = "Camera unavailable"
                self._events.clear()
                self._add_event("error", open_failed_err)
                self._append_health_log_locked(
                    "error",
                    "camera_open_failed",
                    open_failed_err,
                    now_dt=now,
                )
                update_lecture_session_status(
                    teacher_id,
                    lecture_id,
                    "Failed",
                    status_reason=open_failed_err,
                    ended_at=now.strftime("%Y-%m-%d %H:%M:%S"),
                )
                update_lecture_camera_telemetry(
                    teacher_id,
                    lecture_id,
                    camera_health_status="Error",
                    failure_delta=1,
                )
            else:
                stop_event = threading.Event()
                self._status = "Running"
                self._camera_health = "Connected"
                self._health_message = f"Connected ({source_label}); awaiting live frames."
                self._last_frame_at = None
                self._last_error_at = None
                self._reconnect_attempts = 0
                self._recovery_count = 0
                self._teacher_id = teacher_id
                self._lecture_id = lecture_id
                self._auto_started = bool(auto_started)
                self._lecture_label = (
                    f"{lecture['subject']} ({lecture['class_name']} {lecture['division']})"
                )
                self._started_at = now.strftime("%H:%M:%S")
                self._stopped_at = None
                self._error = None
                self._stop_reason = None
                self._events.clear()
                self._unregistered_seen.clear()
                self._attendance_sync_cache.clear()
                self._session_unknown_captures_by_track.clear()
                self._pending_rec_events = 0
                self._last_rec_flush_mono = self._monotonic_fn()
                prefix = "Auto-started" if auto_started else "Recognition started"
                self._add_event("info", f"{prefix} for {self._lecture_label}.")
                self._append_health_log_locked(
                    "info",
                    "camera_connected",
                    f"{prefix} using {source_label}.",
                    now_dt=now,
                )
                update_lecture_session_status(
                    teacher_id,
                    lecture_id,
                    "Running",
                    status_reason=None,
                    started_at=now.strftime("%Y-%m-%d %H:%M:%S"),
                )
                update_lecture_camera_telemetry(
                    teacher_id,
                    lecture_id,
                    camera_health_status="Connected",
                    initialize_zero=True,
                )

                self._stop_event = stop_event
                self._active_tracker = tracker
                self._worker_thread = threading.Thread(
                    target=self._run_loop,
                    args=(teacher_id, lecture, camera, tracker, stop_event),
                    daemon=True,
                    name=f"sface-lecture-{lecture_id}",
                )
                self._worker_thread.start()

        if open_failed_err is not None:
            self._emit_health_log(
                "error",
                "camera_open_failed",
                open_failed_err,
                teacher_id=teacher_id,
                lecture_id=lecture_id,
            )
            return False, open_failed_err, 503

        return True, "Recognition started.", 200

    def _attempt_camera_reconnect(self, teacher_id, lecture, stop_event, trigger_reason, base_attempt=0):
        """
        Attempt bounded camera reconnection with increasing backoff delays.
        Respects manual stop (stop_event) and lecture window boundaries.
        Returns (new_camera_or_None, attempt_count, outcome) where outcome is
        'opened', 'stopped', 'lecture_ended', or 'exhausted'.
        """
        attempt = base_attempt
        while attempt < self._max_reconnect_attempts:
            if stop_event.is_set():
                return None, attempt, "stopped"
            now = ist_now(self._now_fn())
            if not is_lecture_active_now(lecture, now):
                return None, attempt, "lecture_ended"

            attempt += 1
            delay_idx = min(attempt - 1, len(self._reconnect_backoff_seconds) - 1)
            delay = self._reconnect_backoff_seconds[delay_idx]

            with self._lock:
                self._camera_health = "Reconnecting"
                self._reconnect_attempts = attempt
                self._last_error_at = now.strftime("%Y-%m-%d %H:%M:%S")
                self._health_message = (
                    f"{trigger_reason} Reconnecting ({attempt}/{self._max_reconnect_attempts}) "
                    f"in {delay:.1f}s..."
                )
                self._add_event("warning", self._health_message)

            self._record_health_log(
                "warning",
                "camera_reconnecting",
                f"Attempt {attempt}/{self._max_reconnect_attempts} after {delay:.1f}s: {trigger_reason}",
                teacher_id=teacher_id,
                lecture_id=lecture["id"],
            )
            update_lecture_camera_telemetry(
                teacher_id,
                lecture["id"],
                camera_health_status="Reconnecting",
                recovery_attempts_delta=1,
            )

            if stop_event.wait(delay):
                return None, attempt, "stopped"

            now_after_wait = ist_now(self._now_fn())
            if not is_lecture_active_now(lecture, now_after_wait):
                return None, attempt, "lecture_ended"

            new_cam, cam_opened, cam_err, src_label = self._open_configured_camera(
                teacher_id, lecture
            )
            if cam_opened and new_cam is not None:
                with self._lock:
                    self._camera_source = src_label
                    self._health_message = (
                        f"Reconnected to {src_label}; verifying live frames..."
                    )
                return new_cam, attempt, "opened"

            err_detail = cam_err or "Camera device unavailable."
            self._record_health_log(
                "error",
                "camera_reconnect_failed",
                f"Reconnect attempt {attempt}/{self._max_reconnect_attempts} failed: {err_detail}",
                teacher_id=teacher_id,
                lecture_id=lecture["id"],
            )

        return None, attempt, "exhausted"

    def _run_loop(self, teacher_id, lecture, camera, tracker, stop_event):
        consecutive_read_failures = 0
        incident_attempts = 0
        pending_recovery = False
        last_valid_frame_mono = self._monotonic_fn()
        last_frame_sig = None
        same_sig_since_mono = None
        stale_sig_before_recovery = None

        try:
            while not stop_event.is_set():
                now = ist_now(self._now_fn())
                if not is_lecture_active_now(lecture, now):
                    with self._lock:
                        self._stop_reason = "Scheduled lecture time ended."
                        self._health_message = "Camera stopped automatically at lecture end time."
                        self._add_event("info", "Recognition stopped automatically at lecture end time.")
                    break

                try:
                    success, frame = camera.read()
                except Exception as exc:
                    success, frame = False, None
                    read_exc_msg = f"{type(exc).__name__}: {exc}"
                else:
                    read_exc_msg = None

                mono_now = self._monotonic_fn()
                valid_frame = bool(success and frame is not None and getattr(frame, "size", 0) > 0)

                trigger_reason = None
                if not valid_frame:
                    consecutive_read_failures += 1
                    inactivity_elapsed = mono_now - last_valid_frame_mono
                    if consecutive_read_failures >= self._max_read_failures:
                        trigger_reason = (
                            f"Lost connection to camera ({consecutive_read_failures} consecutive read failures"
                            + (f": {read_exc_msg}" if read_exc_msg else "")
                            + ")."
                        )
                    elif inactivity_elapsed >= self._frame_inactivity_timeout_seconds:
                        trigger_reason = (
                            f"No valid camera frame received for {inactivity_elapsed:.1f}s."
                        )
                    else:
                        stop_event.wait(FRAME_POLL_SLEEP_SECONDS)
                        continue
                else:
                    sig = _compute_frame_signature(frame)
                    # If recovering from a frozen stream, require a genuinely new frame signature
                    if (
                        pending_recovery
                        and stale_sig_before_recovery is not None
                        and sig == stale_sig_before_recovery
                    ):
                        if (mono_now - last_valid_frame_mono) >= self._frame_inactivity_timeout_seconds:
                            trigger_reason = "Reconnected camera stream is still frozen."
                        else:
                            stop_event.wait(FRAME_POLL_SLEEP_SECONDS)
                            continue

                    if trigger_reason is None:
                        if sig is not None and sig == last_frame_sig:
                            if same_sig_since_mono is None:
                                same_sig_since_mono = mono_now
                            elif (mono_now - same_sig_since_mono) >= self._frozen_stream_timeout_seconds:
                                trigger_reason = (
                                    f"Probable frozen camera stream detected (identical frames for "
                                    f"{mono_now - same_sig_since_mono:.1f}s)."
                                )
                                stale_sig_before_recovery = sig
                        else:
                            last_frame_sig = sig
                            same_sig_since_mono = mono_now

                if trigger_reason is not None:
                    try:
                        camera.release()
                    except Exception:
                        pass

                    self._record_health_log(
                        "error",
                        "camera_stream_issue",
                        trigger_reason,
                        teacher_id=teacher_id,
                        lecture_id=lecture["id"],
                    )
                    update_lecture_camera_telemetry(
                        teacher_id,
                        lecture["id"],
                        camera_health_status="Error",
                        failure_delta=1,
                    )

                    new_cam, used_attempts, outcome = self._attempt_camera_reconnect(
                        teacher_id,
                        lecture,
                        stop_event,
                        trigger_reason,
                        base_attempt=incident_attempts,
                    )
                    incident_attempts = used_attempts
                    if outcome == "opened" and new_cam is not None:
                        camera = new_cam
                        consecutive_read_failures = 0
                        pending_recovery = True
                        last_valid_frame_mono = self._monotonic_fn()
                        last_frame_sig = None
                        same_sig_since_mono = None
                        continue

                    if outcome == "stopped":
                        break
                    if outcome == "lecture_ended":
                        with self._lock:
                            self._stop_reason = "Scheduled lecture time ended."
                            self._health_message = "Camera stopped automatically at lecture end time."
                            self._add_event("info", "Recognition stopped automatically at lecture end time.")
                        break

                    err_msg = (
                        f"{trigger_reason} Automatic recovery failed after "
                        f"{used_attempts} attempt(s)."
                    )
                    with self._lock:
                        self._camera_health = "Error"
                        self._error = err_msg
                        self._last_error_at = ist_now(self._now_fn()).strftime("%Y-%m-%d %H:%M:%S")
                        self._health_message = err_msg
                        self._stop_reason = "Camera read error"
                        self._add_event("error", err_msg)
                    break

                # Valid, active frame received
                consecutive_read_failures = 0
                last_valid_frame_mono = mono_now
                frame_ts = now.strftime("%Y-%m-%d %H:%M:%S")

                if pending_recovery:
                    pending_recovery = False
                    stale_sig_before_recovery = None
                    incident_attempts = 0
                    with self._lock:
                        self._camera_health = "Connected"
                        self._recovery_count += 1
                        self._error = None
                        self._last_frame_at = frame_ts
                        self._health_message = "Camera connection recovered; receiving live frames."
                        self._add_event("success", "Camera connection recovered automatically.")
                    self._record_health_log(
                        "info",
                        "camera_recovered",
                        "Camera stream recovered automatically and resumed live frames.",
                        teacher_id=teacher_id,
                        lecture_id=lecture["id"],
                    )
                    update_lecture_camera_telemetry(
                        teacher_id,
                        lecture["id"],
                        camera_health_status="Connected",
                    )
                else:
                    incident_attempts = 0
                    with self._lock:
                        self._camera_health = "Connected"
                        self._last_frame_at = frame_ts
                        self._health_message = f"Connected ({self._camera_source}); receiving live frames."

                matches = tracker.process_frame(frame)
                with self._lock:
                    self._unknown_count = getattr(
                        tracker, "current_unknown_count", 0
                    )
                    self._unknown_tracks = list(
                        getattr(tracker, "current_unknown_tracks", [])
                    )

                with self._frame_lock:
                    self._latest_frame = frame.copy()
                seen_match_names = set()
                for match in matches:
                    m_name = match["student_name"]
                    m_key = m_name.strip().lower()
                    if not m_key or m_key in seen_match_names:
                        continue
                    seen_match_names.add(m_key)
                    self._handle_stable_match(
                        teacher_id,
                        lecture["id"],
                        m_name,
                        now,
                        track_id=match.get("track_id"),
                    )

                with self._lock:
                    should_flush_rec = (
                        self._pending_rec_events >= 15
                        or (
                            self._pending_rec_events > 0
                            and self._last_rec_flush_mono is not None
                            and (mono_now - self._last_rec_flush_mono) >= 1.5
                        )
                    )
                if should_flush_rec:
                    self._flush_pending_recognition_events(teacher_id=teacher_id, lecture_id=lecture["id"])

                pending_unknowns = list(getattr(tracker, "pending_unknown_captures", []))
                if pending_unknowns:
                    self._handle_unknown_captures(teacher_id, lecture, pending_unknowns, now)

                stop_event.wait(FRAME_POLL_SLEEP_SECONDS)
        finally:
            if camera is not None:
                try:
                    camera.release()
                except Exception:
                    pass
            end_now = ist_now(self._now_fn())
            self._flush_pending_recognition_events(teacher_id=teacher_id, lecture_id=lecture["id"])
            with self._lock:
                err_snapshot = self._error
                stop_reason_snapshot = self._stop_reason or "Session ended"

            latest_lecture = get_lecture_for_teacher(teacher_id, lecture["id"])
            recorded = (latest_lecture.get("recorded_count") or 0) if latest_lecture else 0
            if err_snapshot:
                final_status = "Failed"
                reason_text = err_snapshot
            elif not is_lecture_active_now(lecture, end_now) or recorded > 0:
                final_status = "Completed"
                reason_text = stop_reason_snapshot
            else:
                final_status = "Scheduled"
                reason_text = stop_reason_snapshot
            update_lecture_session_status(
                teacher_id,
                lecture["id"],
                final_status,
                status_reason=reason_text,
                ended_at=end_now.strftime("%Y-%m-%d %H:%M:%S"),
            )
            update_lecture_camera_telemetry(
                teacher_id,
                lecture["id"],
                camera_health_status="Error" if err_snapshot else "Disconnected",
            )

            with self._lock:
                if self._status == "Running":
                    self._status = "Stopped"
                    self._stopped_at = end_now.strftime("%H:%M:%S")
                    if not self._stop_reason:
                        self._stop_reason = stop_reason_snapshot
                if self._error:
                    self._camera_health = "Error"
                    if not self._health_message:
                        self._health_message = self._error
                else:
                    self._camera_health = "Disconnected"
                    if self._stop_reason == "Stopped by teacher":
                        self._health_message = "Camera disconnected (stopped by teacher)."
                    elif self._stop_reason == "Scheduled lecture time ended.":
                        self._health_message = "Camera disconnected (lecture ended)."
                    else:
                        self._health_message = "Camera disconnected."
                self._auto_started = False
                self._unknown_count = 0
                self._unknown_tracks = []
                self._session_unknown_captures_by_track.clear()
                self._active_tracker = None

    def _resolve_track_pending_unknowns(self, teacher_id, lecture_id, track_id):
        if track_id is None:
            return 0
        with self._lock:
            capture_ids = self._session_unknown_captures_by_track.pop(track_id, None)
        if not capture_ids:
            return 0
        try:
            return resolve_pending_unknown_captures_for_track(
                teacher_id=teacher_id,
                lecture_id=lecture_id,
                capture_ids=capture_ids,
                unknown_dir=self._unknown_faces_dir,
            )
        except Exception:
            return 0

    def _handle_stable_match(self, teacher_id, lecture_id, recognized_name, now, track_id=None):
        clean_key = (recognized_name or "").strip().lower()
        if not clean_key:
            return
        cache_key = (teacher_id, lecture_id, clean_key)
        flush_now = False
        with self._lock:
            worker_running = bool(self._worker_thread and self._worker_thread.is_alive())
            self._pending_rec_events += 1
            if not worker_running:
                flush_now = True
            cached = self._attendance_sync_cache.get(cache_key)

        if cached is not None:
            elapsed = (now - cached["last_sync_at"]).total_seconds()
            if cached["status"] == "recorded":
                self._resolve_track_pending_unknowns(teacher_id, lecture_id, track_id)
            if cached["status"] == "recorded" and 0 <= elapsed < self._min_last_seen_interval_seconds:
                if flush_now:
                    self._flush_pending_recognition_events(teacher_id=teacher_id, lecture_id=lecture_id)
                return
            if cached["status"] == "unregistered" and 0 <= elapsed < 5.0:
                if flush_now:
                    self._flush_pending_recognition_events(teacher_id=teacher_id, lecture_id=lecture_id)
                return

        if flush_now or self._pending_rec_events > 0:
            self._flush_pending_recognition_events(teacher_id=teacher_id, lecture_id=lecture_id)

        result = record_lecture_attendance(
            teacher_id=teacher_id,
            lecture_id=lecture_id,
            recognized_name=recognized_name,
            now=now,
            min_last_seen_interval_seconds=self._min_last_seen_interval_seconds,
        )
        if result.get("ok"):
            self._resolve_track_pending_unknowns(teacher_id, lecture_id, track_id)

        with self._lock:
            action = result.get("action")
            reason = result.get("reason")
            if result.get("ok"):
                self._attendance_sync_cache[cache_key] = {
                    "status": "recorded",
                    "last_sync_at": now,
                    "action": action,
                }
            elif reason == "unregistered":
                self._attendance_sync_cache[cache_key] = {
                    "status": "unregistered",
                    "last_sync_at": now,
                }

            if action == "marked_entry":
                self._add_event(
                    "success",
                    f"Marked entry for {result['student_name']} at {result['entry_time']}.",
                )
            elif action == "updated_last_seen":
                self._add_event(
                    "info",
                    f"Updated last-seen time for {result['student_name']} ({result['last_seen_time']}).",
                )
            elif reason == "unregistered":
                key = recognized_name.strip().lower()
                last_logged = self._unregistered_seen.get(key)
                if last_logged is None or (now - last_logged).total_seconds() >= 20:
                    self._unregistered_seen[key] = now
                    self._add_event(
                        "warning",
                        f"Unregistered face for this lecture: {recognized_name} (not in class roster).",
                    )

    def _handle_unknown_captures(self, teacher_id, lecture, captures, now):
        date_folder = now.strftime("%Y-%m-%d")
        target_dir = (self._unknown_faces_dir / date_folder).resolve()
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            return

        for item in captures:
            crop_bgr = item.get("crop_bgr")
            if crop_bgr is None or crop_bgr.size == 0:
                continue
            ok, encoded = cv2.imencode(".jpg", crop_bgr, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
            if not ok:
                continue
            raw_bytes = encoded.tobytes()
            if len(raw_bytes) > MAX_UNKNOWN_IMAGE_BYTES:
                continue

            filename = f"unknown_{now.strftime('%H%M%S')}_{uuid.uuid4().hex[:10]}.jpg"
            full_path = (target_dir / filename).resolve()
            try:
                full_path.relative_to(self._unknown_faces_dir.resolve())
                full_path.write_bytes(raw_bytes)
            except (ValueError, OSError):
                continue

            rel_path = f"{date_folder}/{filename}"
            capture_id = record_unknown_face_capture(
                teacher_id=teacher_id,
                lecture_id=lecture["id"],
                image_path=rel_path,
                session_name=lecture.get("session_name"),
                track_id=item.get("track_id"),
                confidence_score=item.get("confidence_score"),
                blur_score=item.get("blur_score"),
                now=now,
            )
            track_id = item.get("track_id")
            if capture_id and track_id is not None:
                with self._lock:
                    self._session_unknown_captures_by_track.setdefault(track_id, []).append(capture_id)
            with self._lock:
                self._add_event("warning", "Captured unmatched UNKNOWN face crop for review.")

        prune_unknown_faces(
            teacher_id=teacher_id,
            unknown_dir=self._unknown_faces_dir,
            now=now,
        )

    def stop_session(self, teacher_id, lecture_id=None):
        with self._lock:
            if self._status != "Running":
                return False, "No active recognition session is currently running.", 400

            if self._teacher_id != teacher_id:
                return False, "You are not authorized to stop another teacher's session.", 403

            if lecture_id is not None and self._lecture_id != lecture_id:
                return False, "Recognition is running for a different lecture.", 409

            self._stop_reason = "Stopped by teacher"
            self._add_event("info", "Recognition stopped by teacher.")
            if self._lecture_id is not None:
                self._manually_stopped_lectures.add(self._lecture_id)

            stop_event = self._stop_event
            thread_to_join = self._worker_thread

            if stop_event:
                stop_event.set()

        if thread_to_join and thread_to_join.is_alive():
            thread_to_join.join(timeout=4.0)

        with self._lock:
            if thread_to_join and thread_to_join.is_alive():
                self._add_event(
                    "warning",
                    "Recognition worker is still shutting down; camera may still be busy.",
                )
                return (
                    False,
                    "Recognition is still shutting down. Please wait and try again.",
                    503,
                )

            self._status = "Stopped"
            self._camera_health = "Disconnected"
            self._health_message = "Camera disconnected (stopped by teacher)."
            self._stopped_at = ist_now(self._now_fn()).strftime("%H:%M:%S")
            self._worker_thread = None
            self._stop_event = None

        return True, "Recognition stopped and camera released.", 200

    def get_latest_frame(self):
        with self._frame_lock:
            if self._latest_frame is None:
                return None
            return self._latest_frame.copy()

    def get_status(self, teacher_id, lecture_id=None):
        with self._lock:
            if self._teacher_id is not None and self._teacher_id != teacher_id:
                if self._status == "Running":
                    return {
                        "status": "Not Started",
                        "camera_busy": True,
                        "camera_health": self._camera_health,
                        "last_frame_at": self._last_frame_at,
                        "last_error_at": self._last_error_at,
                        "reconnect_attempts": self._reconnect_attempts,
                        "max_reconnect_attempts": self._max_reconnect_attempts,
                        "recovery_count": self._recovery_count,
                        "camera_source": self._camera_source,
                        "health_message": "Camera is currently in use by another teacher's session.",
                        "health_logs": [],
                        "lecture_id": lecture_id,
                        "error": None,
                        "message": "Camera is currently in use by another teacher's session.",
                        "events": [],
                    }
                return {
                    "status": "Not Started",
                    "camera_busy": False,
                    "camera_health": "Disconnected",
                    "last_frame_at": None,
                    "last_error_at": None,
                    "reconnect_attempts": 0,
                    "max_reconnect_attempts": self._max_reconnect_attempts,
                    "recovery_count": 0,
                    "camera_source": self._camera_source,
                    "health_message": "Camera is idle.",
                    "health_logs": [],
                    "lecture_id": lecture_id,
                    "error": None,
                    "message": None,
                    "auto_scheduler_enabled": self._auto_scheduler_enabled,
                    "auto_started": False,
                    "events": [],
                }

            if lecture_id is not None and self._lecture_id is not None and self._lecture_id != lecture_id:
                return {
                    "status": "Not Started",
                    "camera_busy": self._status == "Running",
                    "camera_health": self._camera_health if self._status == "Running" else "Disconnected",
                    "last_frame_at": self._last_frame_at if self._status == "Running" else None,
                    "last_error_at": self._last_error_at if self._status == "Running" else None,
                    "reconnect_attempts": self._reconnect_attempts if self._status == "Running" else 0,
                    "max_reconnect_attempts": self._max_reconnect_attempts,
                    "recovery_count": self._recovery_count if self._status == "Running" else 0,
                    "camera_source": self._camera_source,
                    "health_message": (
                        f"Camera is running for another lecture ({self._lecture_label})."
                        if self._status == "Running"
                        else "Camera is idle."
                    ),
                    "health_logs": list(self._health_logs) if self._status == "Running" else [],
                    "active_lecture_id": self._lecture_id if self._status == "Running" else None,
                    "lecture_id": lecture_id,
                    "error": None,
                    "message": (
                        f"Camera is running for another lecture ({self._lecture_label})."
                        if self._status == "Running"
                        else None
                    ),
                    "auto_scheduler_enabled": self._auto_scheduler_enabled,
                    "auto_started": False,
                    "events": [],
                }

            return {
                "status": self._status,
                "camera_busy": False,
                "camera_health": self._camera_health,
                "last_frame_at": self._last_frame_at,
                "last_error_at": self._last_error_at,
                "reconnect_attempts": self._reconnect_attempts,
                "max_reconnect_attempts": self._max_reconnect_attempts,
                "recovery_count": self._recovery_count,
                "camera_source": self._camera_source,
                "health_message": self._health_message,
                "health_logs": list(self._health_logs),
                "unknown_count": self._unknown_count,
                "unknown_detections": list(self._unknown_tracks),
                "lecture_id": self._lecture_id,
                "active_lecture_id": self._lecture_id if self._status == "Running" else None,
                "lecture_label": self._lecture_label,
                "started_at": self._started_at,
                "stopped_at": self._stopped_at,
                "error": self._error,
                "stop_reason": self._stop_reason,
                "auto_scheduler_enabled": self._auto_scheduler_enabled,
                "auto_started": self._auto_started,
                "events": list(self._events),
            }

    def shutdown(self):
        thread_to_join = None
        sched_to_join = None
        with self._lock:
            self._authenticated_teacher_id = None
            if self._scheduler_stop_event:
                self._scheduler_stop_event.set()
            sched_to_join = self._scheduler_thread
            if self._stop_event:
                self._stop_event.set()
            thread_to_join = self._worker_thread
        if sched_to_join and sched_to_join.is_alive():
            sched_to_join.join(timeout=2.0)
        if thread_to_join and thread_to_join.is_alive():
            thread_to_join.join(timeout=3.0)
        with self._lock:
            if self._status == "Running":
                self._status = "Stopped"


recognition_manager = RecognitionManager()

