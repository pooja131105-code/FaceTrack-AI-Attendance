import sqlite3
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import attendance_db
import build_sface_embeddings
import sface_service


class Phase4Stage1DuplicateAttendanceTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmpdir.name)
        self.orig_db = attendance_db.DB_NAME
        self.orig_unknown = attendance_db.UNKNOWN_FACES_DIR
        attendance_db.DB_NAME = self.tmp_path / "phase4_stage1.db"
        attendance_db.UNKNOWN_FACES_DIR = self.tmp_path / "unknown_faces"
        attendance_db.create_database()

        self.teacher_id = attendance_db.create_teacher(
            full_name="Prof. Meera Joshi",
            username="phase4_teacher",
            password="Password123!",
            subject="AI",
            class_name="B.Voc Software Development",
            division="III",
        )
        self.stu_1 = attendance_db.add_student_for_teacher(
            self.teacher_id, "Aarav Mehta", "101", "B.Voc Software Development", "III"
        )
        self.stu_2 = attendance_db.add_student_for_teacher(
            self.teacher_id, "Diya Shah", "102", "B.Voc Software Development", "III"
        )
        self.lec_id = attendance_db.create_lecture(
            self.teacher_id,
            "B.Voc Software Development",
            "III",
            "AI",
            "2026-12-15",
            "09:00",
            "10:00",
            "AI-Dec15-0900",
            session_status="Running",
        )

    def tearDown(self):
        attendance_db.DB_NAME = self.orig_db
        attendance_db.UNKNOWN_FACES_DIR = self.orig_unknown
        self.tmpdir.cleanup()

    def test_concurrent_record_lecture_attendance_produces_single_row(self):
        barrier = threading.Barrier(8)
        results = []
        errors = []
        lock = threading.Lock()
        ts = datetime(2026, 12, 15, 9, 2, 10)

        def worker(idx):
            name = "Aarav Mehta" if idx % 2 == 0 else "  aarav   mehta "
            try:
                barrier.wait(timeout=5)
                res = attendance_db.record_lecture_attendance(
                    self.teacher_id,
                    self.lec_id,
                    name,
                    now=ts,
                    min_last_seen_interval_seconds=30,
                )
                with lock:
                    results.append(res)
            except Exception as exc:
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 8)
        self.assertTrue(all(r["ok"] for r in results))
        marked_count = sum(1 for r in results if r["action"] == "marked_entry")
        self.assertEqual(marked_count, 1)
        for r in results:
            self.assertEqual(r["student_name"], "Aarav Mehta")
            self.assertEqual(r["entry_time"], "09:02:10")

        with closing(attendance_db.get_connection()) as conn:
            rows = conn.execute(
                "SELECT * FROM attendance WHERE lecture_id = ?",
                (self.lec_id,),
            ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["student_name"], "Aarav Mehta")

    def test_case_insensitive_duplicate_and_manual_correction_preserved(self):
        t0 = datetime(2026, 12, 15, 9, 1, 0)
        r1 = attendance_db.record_lecture_attendance(
            self.teacher_id, self.lec_id, "Aarav Mehta", now=t0, min_last_seen_interval_seconds=30
        )
        self.assertEqual(r1["action"], "marked_entry")

        # Within cooldown with different case & whitespace -> already_recorded, no second row
        r2 = attendance_db.record_lecture_attendance(
            self.teacher_id,
            self.lec_id,
            "  AARAV MEHTA ",
            now=t0 + timedelta(seconds=10),
            min_last_seen_interval_seconds=30,
        )
        self.assertEqual(r2["action"], "already_recorded")
        self.assertEqual(r2["entry_time"], "09:01:00")

        # After cooldown -> updated_last_seen on same single row
        r3 = attendance_db.record_lecture_attendance(
            self.teacher_id,
            self.lec_id,
            "aarav mehta",
            now=t0 + timedelta(seconds=35),
            min_last_seen_interval_seconds=30,
        )
        self.assertEqual(r3["action"], "updated_last_seen")
        self.assertEqual(r3["entry_time"], "09:01:00")
        self.assertEqual(r3["last_seen_time"], "09:01:35")

        # Manual correction (Rejected -> Absent) overrides camera row without deleting it
        ok, _ = attendance_db.record_manual_attendance_correction(
            self.teacher_id, self.lec_id, "Aarav Mehta", "Rejected", "Proxy check failed"
        )
        self.assertTrue(ok)
        view = attendance_db.get_lecture_attendance_view(
            self.teacher_id,
            self.lec_id,
            now=datetime(2026, 12, 15, 9, 5, 0),
            running_lecture_id=self.lec_id,
        )
        by_name = {rec["student_name"]: rec for rec in view["records"]}
        self.assertEqual(by_name["Aarav Mehta"]["status"], "Absent")
        self.assertEqual(by_name["Aarav Mehta"]["source"], "Manual Correction")

    def test_recognition_manager_throttles_redundant_db_writes(self):
        mgr = sface_service.RecognitionManager(
            min_last_seen_interval_seconds=30,
            unknown_faces_dir=self.tmp_path / "unknown_faces",
        )
        t0 = datetime(2026, 12, 15, 9, 2, 0)
        with patch(
            "sface_service.record_lecture_attendance",
            wraps=attendance_db.record_lecture_attendance,
        ) as spy_record:
            # 10 consecutive stable frames within 5 seconds -> only 1 DB attendance write!
            for sec in range(10):
                mgr._handle_stable_match(
                    self.teacher_id, self.lec_id, "Aarav Mehta", t0 + timedelta(seconds=sec)
                )
            self.assertEqual(spy_record.call_count, 1)

            # After 30s cooldown passes -> triggers 2nd DB sync to update last_seen_time
            mgr._handle_stable_match(
                self.teacher_id, self.lec_id, "Aarav Mehta", t0 + timedelta(seconds=31)
            )
            self.assertEqual(spy_record.call_count, 2)


class _DummyDetector:
    """Deterministic face detector returning pre-configured detections per frame."""

    def __init__(self, frame_plan):
        self._frame_plan = list(frame_plan)
        self._idx = 0

    def setInputSize(self, _size):
        pass

    def detect(self, _frame):
        if self._idx < len(self._frame_plan):
            faces = self._frame_plan[self._idx]
        else:
            faces = []
        self._idx += 1
        return 1, faces


class _DummyRecognizer:
    """Deterministic recognizer returning unit embeddings keyed by box tag."""

    def __init__(self, vec_lookup):
        self._vec_lookup = vec_lookup

    def alignCrop(self, _frame, face):
        # Encode face position/tag into the returned crop marker
        return (int(face[0]), int(face[1]), int(face[2]), int(face[3]))

    def feature(self, aligned):
        return self._vec_lookup(aligned)


def _unit_vec(seed_idx, dim=128):
    v = np.zeros(dim, dtype=np.float32)
    v[seed_idx % dim] = 1.0
    return v


def _make_face_row(x, y, w=80, h=80, score=0.95):
    row = np.zeros(15, dtype=np.float32)
    row[0], row[1], row[2], row[3] = x, y, w, h
    row[14] = score
    return row


def _make_textured_frame(height=360, width=480):
    """Create a deterministic high-contrast textured BGR frame for synthetic tracker tests."""
    yy, xx = np.indices((height, width))
    pattern = (((xx // 4 + yy // 4) % 2) * 80 + 80).astype(np.uint8)
    return np.stack([pattern, pattern, pattern], axis=-1)


class Phase4Stage2TrackingAndReIDTest(unittest.TestCase):
    def setUp(self):
        self.vec_a = _unit_vec(0)
        self.vec_b = _unit_vec(1)
        self.vec_unknown = _unit_vec(2)
        self.templates = {
            "Aarav Mehta": self.vec_a.copy(),
            "Diya Shah": self.vec_b.copy(),
        }

    def test_crossing_paths_preserves_track_ids_without_identity_swap(self):
        # Aarav starts on left (x=60), moves right to x=240; Diya starts on right (x=240), moves left to x=60.
        # On frames 5-7 they pass right next to / overlapping each other.
        a_xs = [60, 85, 110, 135, 150, 165, 190, 215, 240]
        b_xs = [240, 215, 190, 165, 150, 135, 110, 85, 60]
        plan = [
            [_make_face_row(a_xs[i], 100), _make_face_row(b_xs[i], 100)]
            for i in range(len(a_xs))
        ]
        # Slightly noisy embeddings so crossing relies on both position & appearance
        step_vecs = {}
        for frame_i in range(len(a_xs)):
            ax, bx = a_xs[frame_i], b_xs[frame_i]
            # Note at frame_i == 4 both are at x=150; order in detections intentionally swaps at frame 4+
            step_vecs[frame_i] = (ax, bx)

        call_state = {"frame": -1}

        class CrossingDetector(_DummyDetector):
            def detect(self, _frame):
                call_state["frame"] += 1
                i = call_state["frame"]
                if i == 4:
                    # Overlap frame: slightly offset y so both are distinct detections
                    return 1, [_make_face_row(150, 96), _make_face_row(150, 104)]
                if i > 4:
                    # Reverse detection list order to defeat naive greedy ordering
                    return 1, [_make_face_row(b_xs[i], 100), _make_face_row(a_xs[i], 100)]
                return 1, [_make_face_row(a_xs[i], 100), _make_face_row(b_xs[i], 100)]

        def lookup(box):
            i = call_state["frame"]
            bx, by, _, _ = box
            if i == 4:
                return self.vec_a if by == 96 else self.vec_b
            return self.vec_a if bx == a_xs[i] else self.vec_b

        tracker = sface_service.SFaceTracker(
            CrossingDetector(plan), _DummyRecognizer(lookup), self.templates
        )

        initial_ids = {}
        base_frame = _make_textured_frame()
        for i in range(len(a_xs)):
            tracker.process_frame(base_frame.copy())
            if i == 4:
                for tid, tr in tracker.face_histories.items():
                    if tr["name"]:
                        initial_ids[tr["name"]] = tid
            if i == len(a_xs) - 1:
                final_ids = {
                    tr["name"]: tid
                    for tid, tr in tracker.face_histories.items()
                    if tr["name"]
                }

        self.assertEqual(set(initial_ids.keys()), {"Aarav Mehta", "Diya Shah"})
        self.assertEqual(final_ids, initial_ids)

    def test_reidentification_after_occlusion_and_track_expiration(self):
        # Frames 0-4: Aarav at x=80 -> confirmed on track_id 0
        # Frames 5-9: Occluded (0 faces) -> buffered in lost_tracks
        # Frame 10: Aarav returns far away at x=340 (> MAX_TRACK_DISTANCE) -> re-identified to track_id 0!
        # Frames 11-45: Absent for 35 frames (> max_lost_frames=10) -> track expires and gets new track_id on return
        plan = []
        for _ in range(5):
            plan.append([_make_face_row(80, 100)])
        for _ in range(5):
            plan.append([])
        plan.append([_make_face_row(340, 120)])
        for _ in range(15):
            plan.append([])
        plan.append([_make_face_row(340, 120)])

        tracker = sface_service.SFaceTracker(
            _DummyDetector(plan),
            _DummyRecognizer(lambda _box: self.vec_a),
            self.templates,
            max_lost_frames=10,
            reid_ttl_seconds=30.0,
        )

        frame = _make_textured_frame()
        for _ in range(5):
            matches = tracker.process_frame(frame.copy())
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["student_name"], "Aarav Mehta")
        orig_tid = next(iter(tracker.face_histories.keys()))

        # 5 frames of occlusion -> active empty, buffered in lost_tracks
        for _ in range(5):
            tracker.process_frame(frame.copy())
        self.assertEqual(len(tracker.face_histories), 0)
        self.assertIn(orig_tid, tracker.lost_tracks)

        # Returning far across the frame -> re-identified to orig_tid immediately!
        reid_matches = tracker.process_frame(frame.copy())
        self.assertIn(orig_tid, tracker.face_histories)
        self.assertEqual(tracker.face_histories[orig_tid]["name"], "Aarav Mehta")
        self.assertEqual(reid_matches[0]["student_name"], "Aarav Mehta")

        # Now leave for 15 frames (> max_lost_frames=10) -> lost_track expires
        for _ in range(15):
            tracker.process_frame(frame.copy())
        self.assertEqual(len(tracker.lost_tracks), 0)

        # Returning after expiration starts a brand-new track ID and Checking... state
        post_exp_matches = tracker.process_frame(frame.copy())
        self.assertEqual(post_exp_matches, [])
        new_tid = next(iter(tracker.face_histories.keys()))
        self.assertNotEqual(new_tid, orig_tid)
        self.assertIsNone(tracker.face_histories[new_tid]["name"])

    def test_duplicate_identity_suppressed_and_unknown_cooldown_preserved(self):
        # Two simultaneous detections both returning vec_a (one slightly perturbed)
        # Only one track may hold "Aarav Mehta"; plus an unknown face at x=360 triggers unknown capture once.
        vec_a_weaker = (0.90 * self.vec_a + 0.15 * _unit_vec(5)).astype(np.float32)
        vec_a_weaker /= np.linalg.norm(vec_a_weaker)

        def lookup(box):
            bx, _, _, _ = box
            if bx < 150:
                return self.vec_a
            if bx < 300:
                return vec_a_weaker
            return self.vec_unknown

        plan = [
            [_make_face_row(60, 100), _make_face_row(210, 100), _make_face_row(360, 100)]
            for _ in range(6)
        ]
        tracker = sface_service.SFaceTracker(
            _DummyDetector(plan),
            _DummyRecognizer(lookup),
            self.templates,
            unknown_cooldown_seconds=60,
            min_blur_var=0.0,
        )

        # Draw subtle texture in the unknown region so crop isn't rejected if blur > 0
        base_frame = np.full((360, 480, 3), 120, dtype=np.uint8)
        base_frame[90:190, 350:450] = 135

        all_captures = []
        last_matches = []
        for _ in range(6):
            last_matches = tracker.process_frame(base_frame.copy())
            all_captures.extend(tracker.pending_unknown_captures)

        # Only ONE stable match for Aarav Mehta (no duplicate simultaneous identity!)
        aarav_matches = [m for m in last_matches if m["student_name"] == "Aarav Mehta"]
        self.assertEqual(len(aarav_matches), 1)
        confirmed_names = [
            tr["name"] for tr in tracker.face_histories.values() if tr.get("name")
        ]
        self.assertEqual(confirmed_names, ["Aarav Mehta"])

        # Unknown face captured exactly once due to cooldown + dedup
        self.assertEqual(len(all_captures), 1)
        self.assertEqual(tracker.current_unknown_count, 1)


class Phase4Stage3RecognitionAndQualityTest(unittest.TestCase):
    def test_outlier_filtering_and_multi_prototype_scoring(self):
        base = _unit_vec(0)
        pose_b = (0.76 * _unit_vec(0) + 0.65 * _unit_vec(3)).astype(np.float32)
        pose_b /= np.linalg.norm(pose_b)
        outlier = _unit_vec(10)  # completely unrelated face vector

        raw = {
            "Student A": [base, base, base, base, pose_b, pose_b, outlier],
            "Student B": [_unit_vec(1)] * 6,
        }
        info = sface_service.analyze_embedding_consistency(raw["Student A"])
        self.assertIn(6, info["outlier_indices"])
        self.assertEqual(len(info["kept_indices"]), 6)

        templates = sface_service.build_templates_from_embeddings(raw)
        scores_pose_b = sface_service.score_probe_against_templates(pose_b, templates)
        self.assertGreaterEqual(scores_pose_b["Student A"], 0.90)
        self.assertLess(scores_pose_b["Student B"], 0.2)

    def test_quality_gating_protects_confirmed_track_and_blocks_blurry_unknowns(self):
        vec_a = _unit_vec(0)
        vec_unk = _unit_vec(5)
        templates = {"Aarav Mehta": vec_a}

        # 5 sharp frames confirm Aarav, then 2 blurry frames hold Aarav via grace period,
        # then sharp frame recovers cleanly; separately, blurry unknown frames never capture unknowns.
        plan = [[_make_face_row(100, 100)] for _ in range(9)]
        tracker = sface_service.SFaceTracker(
            _DummyDetector(plan),
            _DummyRecognizer(lambda _box: vec_a),
            templates,
            min_blur_var=30.0,
            min_recognition_blur_var=20.0,
            identity_grace_frames=3,
        )

        sharp = _make_textured_frame()
        blurry = np.full((360, 480, 3), 128, dtype=np.uint8)  # zero edge variance

        for _ in range(5):
            matches = tracker.process_frame(sharp.copy())
        self.assertEqual(matches[0]["student_name"], "Aarav Mehta")

        # 2 blurry frames: identity must NOT be wiped immediately
        for _ in range(2):
            tracker.process_frame(blurry.copy())
        tid = next(iter(tracker.face_histories.keys()))
        self.assertEqual(tracker.face_histories[tid]["name"], "Aarav Mehta")

        # Sharp frame resumes immediately
        resumed = tracker.process_frame(sharp.copy())
        self.assertEqual(resumed[0]["student_name"], "Aarav Mehta")

        # Blurry unknown frames must NOT create pending_unknown_captures or unknown_tracks
        unk_tracker = sface_service.SFaceTracker(
            _DummyDetector([[_make_face_row(100, 100)] for _ in range(5)]),
            _DummyRecognizer(lambda _box: vec_unk),
            templates,
            min_blur_var=30.0,
            min_recognition_blur_var=20.0,
        )
        for _ in range(5):
            unk_tracker.process_frame(blurry.copy())
        self.assertEqual(unk_tracker.pending_unknown_captures, [])
        self.assertEqual(unk_tracker.current_unknown_count, 0)


class Phase4Stage4EnrollmentAndTemplateTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmpdir.name)
        self.dataset_dir = self.tmp_path / "dataset"
        self.emb_path = self.tmp_path / "sface_embeddings.pkl"

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_enrollment_validation_rejects_unreadable_blurry_undersized_and_multiface(self):
        import cv2

        # 1. Unreadable bytes
        ok, _, _, msg = sface_service.validate_enrollment_image_bytes(b"not-an-image")
        self.assertFalse(ok)
        self.assertIn("Invalid", msg)

        # 2. Undersized image (< 120x120)
        tiny_img = np.full((80, 80, 3), 120, dtype=np.uint8)
        ok_enc, buf_tiny = cv2.imencode(".jpg", tiny_img)
        self.assertTrue(ok_enc)
        ok, _, _, msg = sface_service.validate_enrollment_image_bytes(buf_tiny.tobytes())
        self.assertFalse(ok)
        self.assertIn("too small", msg.lower())

        # 3. Blurred real face image (if sample dataset photo exists)
        sample_a = PROJECT_ROOT / "dataset" / "Pooja Mane" / "face_1.jpg"
        sample_b = PROJECT_ROOT / "dataset" / "Pranali Phalke" / "face_1.jpg"
        if sample_a.is_file():
            img = cv2.imread(str(sample_a))
            blurred = cv2.GaussianBlur(img, (15, 15), 5)
            _, buf_blur = cv2.imencode(".jpg", blurred)
            ok, _, _, msg = sface_service.validate_enrollment_image_bytes(buf_blur.tobytes())
            self.assertFalse(ok)
            self.assertIn("blurry", msg.lower())

        # 4. Multi-face composite image rejected
        if sample_a.is_file() and sample_b.is_file():
            img_a = cv2.imread(str(sample_a))
            img_b = cv2.imread(str(sample_b))
            h = max(img_a.shape[0], img_b.shape[0])
            ra = cv2.resize(img_a, (int(img_a.shape[1] * h / img_a.shape[0]), h))
            rb = cv2.resize(img_b, (int(img_b.shape[1] * h / img_b.shape[0]), h))
            combined = np.hstack([ra, rb])
            _, buf_multi = cv2.imencode(".jpg", combined)
            ok, _, _, msg = sface_service.validate_enrollment_image_bytes(buf_multi.tobytes())
            self.assertFalse(ok)
            self.assertIn("multiple faces", msg.lower())

    def test_inconsistent_batch_rejected_and_backup_plus_collision_warning(self):
        sample_a = PROJECT_ROOT / "dataset" / "Pooja Mane" / "face_1.jpg"
        sample_b = PROJECT_ROOT / "dataset" / "Pranali Phalke" / "face_1.jpg"
        if not (sample_a.is_file() and sample_b.is_file()):
            self.skipTest("Sample dataset faces unavailable")

        bytes_a = sample_a.read_bytes()
        bytes_b = sample_b.read_bytes()

        # Mixed batch (4 of Pooja + 1 of Pranali) must be rejected by both validate_enrollment_batch and enroll_student_sface_templates without writing embeddings
        ok_val_mix, val_items_mix, msg_val_mix = sface_service.validate_enrollment_batch(
            [bytes_a, bytes_a, bytes_a, bytes_a, bytes_b],
            min_required_photos=5,
        )
        self.assertFalse(ok_val_mix)
        self.assertEqual(val_items_mix, [])
        self.assertIn("consistently", msg_val_mix.lower())

        ok_mix, _, msg_mix = sface_service.enroll_student_sface_templates(
            "Mixed Student",
            image_bytes_list=[bytes_a, bytes_a, bytes_a, bytes_a, bytes_b],
            dataset_dir=self.dataset_dir,
            embeddings_path=self.emb_path,
        )
        self.assertFalse(ok_mix)
        self.assertIn("consistently", msg_mix.lower())
        self.assertFalse(self.emb_path.exists())

        # Enroll Student One cleanly
        ok1, cnt1, _ = sface_service.enroll_student_sface_templates(
            "Student One",
            image_bytes_list=[bytes_a] * 5,
            dataset_dir=self.dataset_dir,
            embeddings_path=self.emb_path,
        )
        self.assertTrue(ok1)
        self.assertEqual(cnt1, 5)

        # Enroll Student Two with identical face -> triggers collision warning AND creates backup of emb_path
        ok2, cnt2, msg2 = sface_service.enroll_student_sface_templates(
            "Student Two",
            image_bytes_list=[bytes_a] * 5,
            dataset_dir=self.dataset_dir,
            embeddings_path=self.emb_path,
        )
        self.assertTrue(ok2)
        self.assertEqual(cnt2, 5)
        self.assertIn("warning", msg2.lower())
        backups = list((self.tmp_path / "backups").glob("sface_embeddings_*.pkl"))
        self.assertGreaterEqual(len(backups), 1)

        # Existing Student One cannot be silently overwritten
        ok_dup, _, _ = sface_service.enroll_student_sface_templates(
            "Student One",
            image_bytes_list=[bytes_a] * 5,
            dataset_dir=self.dataset_dir,
            embeddings_path=self.emb_path,
            allow_overwrite=False,
        )
        self.assertFalse(ok_dup)

    def test_rebuild_embeddings_rejects_multiface_and_backs_up_without_silent_deletion(self):
        import cv2

        sample_a = PROJECT_ROOT / "dataset" / "Pooja Mane" / "face_1.jpg"
        sample_b = PROJECT_ROOT / "dataset" / "Pranali Phalke" / "face_1.jpg"
        if not (sample_a.is_file() and sample_b.is_file()):
            self.skipTest("Sample dataset faces unavailable")

        stu_dir = self.dataset_dir / "Clean Student"
        stu_dir.mkdir(parents=True, exist_ok=True)
        for i in range(1, 5):
            (stu_dir / f"face_{i}.jpg").write_bytes(sample_a.read_bytes())

        # Add an ambiguous multi-face image that MUST be skipped
        img_a = cv2.imread(str(sample_a))
        img_b = cv2.imread(str(sample_b))
        h = max(img_a.shape[0], img_b.shape[0])
        ra = cv2.resize(img_a, (int(img_a.shape[1] * h / img_a.shape[0]), h))
        rb = cv2.resize(img_b, (int(img_b.shape[1] * h / img_b.shape[0]), h))
        cv2.imwrite(str(stu_dir / "multi.jpg"), np.hstack([ra, rb]))

        # Seed existing embeddings file so backup is verified
        self.emb_path.write_bytes(b"seed")
        import pickle
        with open(self.emb_path, "wb") as f:
            pickle.dump({"Old": [_unit_vec(0)]}, f)

        summary = build_sface_embeddings.rebuild_embeddings_from_dataset(
            dataset_dir=self.dataset_dir,
            output_path=self.emb_path,
        )
        self.assertEqual(summary["students"], 1)
        self.assertEqual(summary["usable_images"], 4)
        self.assertEqual(summary["skipped_images"], 1)
        self.assertIsNotNone(summary["backup_path"])
        self.assertTrue(Path(summary["backup_path"]).is_file())


class Phase4Stage5RegisteredVsUnknownRegressionTest(unittest.TestCase):
    def setUp(self):
        self.vec_a = _unit_vec(0)
        self.vec_b = _unit_vec(1)
        self.vec_unknown = _unit_vec(2)
        self.vec_borderline_a = (
            0.58 * self.vec_a + np.sqrt(1.0 - 0.58 ** 2) * _unit_vec(4)
        ).astype(np.float32)
        self.vec_ambiguous_ab = (
            0.72 * self.vec_a
            + 0.68 * self.vec_b
            + np.sqrt(1.0 - (0.72 ** 2 + 0.68 ** 2)) * _unit_vec(4)
        ).astype(np.float32)
        self.templates = {
            "Aarav Mehta": self.vec_a.copy(),
            "Diya Shah": self.vec_b.copy(),
        }

    def test_registered_student_confirmed_and_borderline_dip_does_not_become_unknown(self):
        # 5 confident frames confirm Aarav, then 8 borderline (0.58) frames exceed grace (3)
        # -> transitions to Checking... (name=None) without force-matching AND without flagging UNKNOWN,
        # then 5 confident frames re-confirm Aarav with zero unknown captures.
        vecs = [self.vec_a] * 5 + [self.vec_borderline_a] * 8 + [self.vec_a] * 5
        idx_state = {"i": -1}

        class SeqDetector(_DummyDetector):
            def detect(self, _frame):
                idx_state["i"] += 1
                return 1, [_make_face_row(100, 100)]

        tracker = sface_service.SFaceTracker(
            SeqDetector([]),
            _DummyRecognizer(lambda _box: vecs[idx_state["i"]]),
            self.templates,
            min_blur_var=0.0,
            identity_grace_frames=3,
        )
        frame = _make_textured_frame()
        all_captures = []

        for _ in range(5):
            matches = tracker.process_frame(frame.copy())
            all_captures.extend(tracker.pending_unknown_captures)
        self.assertEqual(matches[0]["student_name"], "Aarav Mehta")
        self.assertEqual(tracker.current_unknown_count, 0)

        # Next 3 borderline frames held by grace (no forced match); frames 4..8 drop name to Checking... (not UNKNOWN)
        for step in range(8):
            matches = tracker.process_frame(frame.copy())
            all_captures.extend(tracker.pending_unknown_captures)
            self.assertEqual(matches, [])
            self.assertEqual(tracker.current_unknown_count, 0)
            if step >= 3:
                tid = next(iter(tracker.face_histories.keys()))
                self.assertIsNone(tracker.face_histories[tid]["name"])

        # Re-confirms cleanly when confident frames resume
        for _ in range(5):
            matches = tracker.process_frame(frame.copy())
            all_captures.extend(tracker.pending_unknown_captures)
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["student_name"], "Aarav Mehta")
        self.assertEqual(all_captures, [])
        self.assertEqual(tracker.current_unknown_count, 0)

    def test_uncertain_initial_and_ambiguous_frames_stay_checking_then_confirm(self):
        # 6 borderline initial frames (0.58) + 4 ambiguous margin frames (0.72 vs 0.68)
        # must stay Checking... (no unknown capture, no forced match), then 5 confident frames confirm.
        vecs = [self.vec_borderline_a] * 6 + [self.vec_ambiguous_ab] * 4 + [self.vec_a] * 5
        idx_state = {"i": -1}

        class SeqDetector(_DummyDetector):
            def detect(self, _frame):
                idx_state["i"] += 1
                return 1, [_make_face_row(120, 100)]

        tracker = sface_service.SFaceTracker(
            SeqDetector([]),
            _DummyRecognizer(lambda _box: vecs[idx_state["i"]]),
            self.templates,
            min_blur_var=0.0,
        )
        frame = _make_textured_frame()
        all_captures = []

        for _ in range(10):
            matches = tracker.process_frame(frame.copy())
            all_captures.extend(tracker.pending_unknown_captures)
            self.assertEqual(matches, [])
            self.assertEqual(tracker.current_unknown_count, 0)
            tid = next(iter(tracker.face_histories.keys()))
            self.assertIsNone(tracker.face_histories[tid]["name"])

        for _ in range(5):
            matches = tracker.process_frame(frame.copy())
            all_captures.extend(tracker.pending_unknown_captures)

        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["student_name"], "Aarav Mehta")
        self.assertEqual(all_captures, [])
        self.assertEqual(tracker.current_unknown_count, 0)

    def test_genuine_unknown_and_persistent_borderline_stranger_eventually_captured(self):
        # 1. Clear unknown (0.0 similarity): stays Checking... for frames 1..4, UNKNOWN & captured on frame 5.
        tracker = sface_service.SFaceTracker(
            _DummyDetector([[_make_face_row(120, 100)] for _ in range(6)]),
            _DummyRecognizer(lambda _box: self.vec_unknown),
            self.templates,
            min_blur_var=0.0,
            unknown_confirm_frames=5,
        )
        frame = _make_textured_frame()
        captures = []
        for i in range(6):
            matches = tracker.process_frame(frame.copy())
            self.assertEqual(matches, [])
            captures.extend(tracker.pending_unknown_captures)
            if i < 4:
                self.assertEqual(tracker.current_unknown_count, 0)
            else:
                self.assertEqual(tracker.current_unknown_count, 1)
        self.assertEqual(len(captures), 1)

        # 2. Persistent borderline stranger (0.58) who never confirms within max_uncertain_frames=6:
        # stays Checking... for first 6 frames, then after 5 more frames transitions to UNKNOWN & captures.
        stranger_tracker = sface_service.SFaceTracker(
            _DummyDetector([[_make_face_row(120, 100)] for _ in range(12)]),
            _DummyRecognizer(lambda _box: self.vec_borderline_a),
            self.templates,
            min_blur_var=0.0,
            max_uncertain_frames=6,
            unknown_confirm_frames=5,
        )
        stranger_captures = []
        for i in range(12):
            matches = stranger_tracker.process_frame(frame.copy())
            self.assertEqual(matches, [])
            stranger_captures.extend(stranger_tracker.pending_unknown_captures)
            if i < 10:
                self.assertEqual(stranger_tracker.current_unknown_count, 0)
        self.assertEqual(stranger_tracker.current_unknown_count, 1)
        self.assertEqual(len(stranger_captures), 1)

    def test_reidentified_track_handles_uncertain_return_and_resolves_pending_captures(self):
        # Part 1: Track starts uncertain, gets occluded, re-IDs across frame with uncertain frames, then confirms.
        plan = (
            [[_make_face_row(80, 100)] for _ in range(3)]
            + [[] for _ in range(3)]
            + [[_make_face_row(320, 110)] for _ in range(8)]
        )
        vecs = (
            [self.vec_borderline_a] * 3
            + [self.vec_borderline_a] * 3
            + [self.vec_a] * 5
        )
        v_idx = {"i": -1}

        def vec_lookup(_box):
            v_idx["i"] += 1
            return vecs[v_idx["i"]]

        tracker = sface_service.SFaceTracker(
            _DummyDetector(plan),
            _DummyRecognizer(vec_lookup),
            self.templates,
            min_blur_var=0.0,
            max_lost_frames=10,
            reid_ttl_seconds=30.0,
        )
        frame = _make_textured_frame()
        captures = []
        for _ in range(3):
            tracker.process_frame(frame.copy())
            captures.extend(tracker.pending_unknown_captures)
        orig_tid = next(iter(tracker.face_histories.keys()))

        for _ in range(3):
            tracker.process_frame(frame.copy())
        self.assertIn(orig_tid, tracker.lost_tracks)

        # Re-identified onto orig_tid despite starting uncertain, stays Checking..., then confirms
        for _ in range(3):
            matches = tracker.process_frame(frame.copy())
            captures.extend(tracker.pending_unknown_captures)
            self.assertIn(orig_tid, tracker.face_histories)
            self.assertEqual(matches, [])
            self.assertEqual(tracker.current_unknown_count, 0)

        for _ in range(5):
            matches = tracker.process_frame(frame.copy())
            captures.extend(tracker.pending_unknown_captures)
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["student_name"], "Aarav Mehta")
        self.assertEqual(matches[0]["track_id"], orig_tid)
        self.assertEqual(captures, [])

        # Part 2: Pending unknown capture on a track is safely cleaned up if that track confirms later,
        # while teacher-reviewed captures and other tracks remain intact.
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            orig_db = attendance_db.DB_NAME
            orig_unk = attendance_db.UNKNOWN_FACES_DIR
            try:
                attendance_db.DB_NAME = tmp_path / "stage5_pending.db"
                attendance_db.UNKNOWN_FACES_DIR = tmp_path / "unknown_faces"
                attendance_db.create_database()

                tid = attendance_db.create_teacher(
                    "Prof. Test", "stage5_t", "Pass123!", "AI", "B.Voc Software Development", "III"
                )
                attendance_db.add_student_for_teacher(
                    tid, "Aarav Mehta", "101", "B.Voc Software Development", "III"
                )
                now = datetime(2026, 12, 16, 10, 5, 0)
                lid = attendance_db.create_lecture(
                    tid,
                    "B.Voc Software Development",
                    "III",
                    "AI",
                    "2026-12-16",
                    "10:00",
                    "11:00",
                    "AI-Dec16-1000",
                    session_status="Running",
                )
                mgr = sface_service.RecognitionManager(
                    unknown_faces_dir=attendance_db.UNKNOWN_FACES_DIR,
                    now_fn=lambda: now,
                )
                crop = np.full((80, 80, 3), 140, dtype=np.uint8)
                mgr._handle_unknown_captures(
                    tid,
                    {"id": lid, "session_name": "AI-Dec16-1000"},
                    [
                        {"track_id": 7, "crop_bgr": crop, "confidence_score": 0.9, "blur_score": 120.0},
                        {"track_id": 8, "crop_bgr": crop, "confidence_score": 0.9, "blur_score": 120.0},
                    ],
                    now,
                )
                before = attendance_db.list_unknown_faces_for_teacher(tid, lecture_id=lid)
                self.assertEqual(len(before), 2)

                # Mark track 8 as teacher-dismissed; track 7 remains Pending
                cap8 = next(u for u in before if u["track_id"] == 8)
                ok_res, _ = attendance_db.resolve_unknown_face_for_teacher(
                    tid, cap8["id"], "dismiss", unknown_dir=attendance_db.UNKNOWN_FACES_DIR
                )
                self.assertTrue(ok_res)

                # Confirm track 7 as Aarav Mehta -> Pending capture for track 7 removed, track 8 preserved
                mgr._handle_stable_match(tid, lid, "Aarav Mehta", now + timedelta(seconds=2), track_id=7)
                after = attendance_db.list_unknown_faces_for_teacher(tid, lecture_id=lid)
                self.assertEqual(len(after), 1)
                self.assertEqual(after[0]["track_id"], 8)
                self.assertEqual(after[0]["review_status"], "Dismissed")
            finally:
                attendance_db.DB_NAME = orig_db
                attendance_db.UNKNOWN_FACES_DIR = orig_unk

    def test_simultaneous_registered_delayed_and_unknown_faces_and_confirmed_uncertain_cap(self):
        # Simultaneous frame stream with 3 distinct people:
        # - Left (x=60): Aarav Mehta (confident throughout)
        # - Center (x=200): Diya Shah (6 borderline 0.58 frames -> Checking..., then 5 confident frames -> confirmed)
        # - Right (x=340): Genuine stranger (0.0 similarity -> Checking... frames 1..4, UNKNOWN & captured on frame 5)
        vec_borderline_b = (
            0.58 * self.vec_b + np.sqrt(1.0 - 0.58 ** 2) * _unit_vec(6)
        ).astype(np.float32)

        def lookup(box):
            bx, _, _, _ = box
            if bx < 130:
                return self.vec_a
            if bx < 270:
                return vec_borderline_b if state["frame"] < 6 else self.vec_b
            return self.vec_unknown

        state = {"frame": -1}

        class MultiDet(_DummyDetector):
            def detect(self, _frame):
                state["frame"] += 1
                return 1, [
                    _make_face_row(60, 100),
                    _make_face_row(200, 100),
                    _make_face_row(340, 100),
                ]

        tracker = sface_service.SFaceTracker(
            MultiDet([]),
            _DummyRecognizer(lookup),
            self.templates,
            min_blur_var=0.0,
            unknown_confirm_frames=5,
            max_uncertain_frames=18,
            unknown_cooldown_seconds=60,
        )
        frame = _make_textured_frame()
        captures = []
        last_matches = []
        for f_idx in range(11):
            last_matches = tracker.process_frame(frame.copy())
            captures.extend(tracker.pending_unknown_captures)
            if f_idx < 4:
                self.assertEqual(tracker.current_unknown_count, 0)
            else:
                # Only the genuine stranger at x=340 is UNKNOWN; Diya stays Checking... until confirmed
                self.assertEqual(tracker.current_unknown_count, 1)

        matched_names = sorted(m["student_name"] for m in last_matches)
        self.assertEqual(matched_names, ["Aarav Mehta", "Diya Shah"])
        self.assertEqual(len(captures), 1)
        self.assertEqual(tracker.current_unknown_count, 1)

        # Verify a previously confirmed track whose similarity stays borderline forever eventually
        # leaves Checking... after 2 * max_uncertain_frames rather than staying stuck indefinitely.
        cap_tracker = sface_service.SFaceTracker(
            _DummyDetector([[_make_face_row(100, 100)] for _ in range(25)]),
            _DummyRecognizer(
                lambda _box: self.vec_a if cap_state["i"] < 5 else self.vec_borderline_a
            ),
            self.templates,
            min_blur_var=0.0,
            identity_grace_frames=2,
            max_uncertain_frames=3,
            unknown_confirm_frames=4,
        )
        cap_state = {"i": 0}
        for i in range(18):
            cap_state["i"] = i
            cap_tracker.process_frame(frame.copy())
        # 5 confident + 2 grace + 6 (2*3) uncertain + 4 unknown_confirm = 17 frames -> UNKNOWN by frame 17
        self.assertEqual(cap_tracker.current_unknown_count, 1)


if __name__ == "__main__":
    unittest.main()
