import io
import pickle
import re
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import app as facetrack_app
import attendance_db
import sface_service


class UnknownAndManualPhotoRegistrationTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmpdir.name)

        self.orig_db = attendance_db.DB_NAME
        self.orig_unknown_dir = attendance_db.UNKNOWN_FACES_DIR
        self.orig_tt_uploads = attendance_db.TIMETABLE_UPLOADS_DIR
        self.orig_cal_uploads = attendance_db.CALENDAR_UPLOADS_DIR
        self.orig_mgr_unknown = sface_service.recognition_manager._unknown_faces_dir
        self.orig_mgr_emb = sface_service.recognition_manager._embeddings_path
        self.orig_app_dataset = facetrack_app.app.config.get("DATASET_DIR")

        self.unknown_dir = self.tmp_path / "unknown_faces"
        self.dataset_dir = self.tmp_path / "dataset"
        self.emb_path = self.tmp_path / "sface_embeddings.pkl"
        self.unknown_dir.mkdir(parents=True, exist_ok=True)
        self.dataset_dir.mkdir(parents=True, exist_ok=True)

        attendance_db.DB_NAME = self.tmp_path / "test_reg.db"
        attendance_db.UNKNOWN_FACES_DIR = self.unknown_dir
        attendance_db.TIMETABLE_UPLOADS_DIR = self.tmp_path / "timetable_uploads"
        attendance_db.CALENDAR_UPLOADS_DIR = self.tmp_path / "calendar_uploads"
        sface_service.recognition_manager._unknown_faces_dir = self.unknown_dir
        sface_service.recognition_manager._embeddings_path = self.emb_path
        facetrack_app.app.config["DATASET_DIR"] = self.dataset_dir
        attendance_db.create_database()

        facetrack_app.app.config["TESTING"] = True
        facetrack_app.app.config["DISABLE_BACKGROUND_SCHEDULER"] = True
        facetrack_app.app.config["DISABLE_RATE_LIMIT"] = True

        self.teacher_a = attendance_db.create_teacher(
            full_name="Prof. Ananya Rao",
            username="teacher_a_reg",
            password="Password123!",
            subject="AI",
            class_name="B.Voc Software Development",
            division="III",
        )
        self.teacher_b = attendance_db.create_teacher(
            full_name="Prof. Vikram Seth",
            username="teacher_b_reg",
            password="Password123!",
            subject="DBMS",
            class_name="B.Voc Software Development",
            division="II",
        )

    def tearDown(self):
        attendance_db.DB_NAME = self.orig_db
        attendance_db.UNKNOWN_FACES_DIR = self.orig_unknown_dir
        attendance_db.TIMETABLE_UPLOADS_DIR = self.orig_tt_uploads
        attendance_db.CALENDAR_UPLOADS_DIR = self.orig_cal_uploads
        sface_service.recognition_manager._unknown_faces_dir = self.orig_mgr_unknown
        sface_service.recognition_manager._embeddings_path = self.orig_mgr_emb
        if self.orig_app_dataset is None:
            facetrack_app.app.config.pop("DATASET_DIR", None)
        else:
            facetrack_app.app.config["DATASET_DIR"] = self.orig_app_dataset
        self.tmpdir.cleanup()

    def _login(self, username, password="Password123!"):
        client = facetrack_app.app.test_client()
        login_page = client.get("/login")
        self.assertEqual(login_page.status_code, 200)
        csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', login_page.get_data(as_text=True)).group(1)
        resp = client.post(
            "/login",
            data={"csrf_token": csrf, "username": username, "password": password},
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 302)
        return client, csrf

    def _sample_face_paths(self):
        p1 = PROJECT_ROOT / "dataset" / "Pooja Mane" / "face_1.jpg"
        p2 = PROJECT_ROOT / "dataset" / "Pranali Phalke" / "face_1.jpg"
        if not p1.is_file():
            self.skipTest("Sample dataset face image unavailable")
        return p1, p2

    def _create_unknown_capture(self, teacher_id, rel_name, raw_bytes, lecture_id=None):
        dest = self.unknown_dir / rel_name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw_bytes)
        return attendance_db.record_unknown_face_capture(
            teacher_id,
            lecture_id,
            rel_name,
            now=datetime(2026, 12, 24, 10, 15, 0),
        )

    def test_unknown_face_register_new_success_duplicate_and_isolation(self):
        sample_a, _ = self._sample_face_paths()
        lec_id = attendance_db.create_lecture(
            self.teacher_a,
            "B.Voc Software Development",
            "III",
            "AI",
            "2026-12-24",
            "09:00",
            "10:00",
            "AI-Dec24",
            session_status="Running",
        )
        cap_id = self._create_unknown_capture(
            self.teacher_a, "2026-12-24/unk_valid.jpg", sample_a.read_bytes(), lecture_id=lec_id
        )

        # Pre-seed an existing student embedding to verify it is preserved
        existing_vec = np.ones((128,), dtype=np.float32) / np.sqrt(128.0)
        with open(self.emb_path, "wb") as f:
            pickle.dump({"Existing Student": [existing_vec]}, f)

        # Teacher B cannot inspect or register Teacher A's unknown face
        client_b, csrf_b = self._login("teacher_b_reg")
        page_b = client_b.get(f"/students?register=1&tab=manual&unknown_face_id={cap_id}")
        self.assertEqual(page_b.status_code, 200)
        self.assertNotIn("unknownCapturePreviewCard", page_b.get_data(as_text=True))
        resp_b = client_b.post(
            "/students",
            data={
                "csrf_token": csrf_b,
                "action": "add_student",
                "unknown_face_id": str(cap_id),
                "student_name": "Unauthorized Attempt",
                "roll_number": "999",
                "class_name": "B.Voc Software Development",
                "division": "II",
            },
            follow_redirects=True,
        )
        self.assertIn("not found or unauthorized", resp_b.get_data(as_text=True).lower())
        self.assertEqual(attendance_db.get_unknown_face_for_teacher(self.teacher_a, cap_id)["review_status"], "Pending")

        # Teacher A opens /students with unknown_face_id -> sees captured preview & hidden input
        client_a, csrf_a = self._login("teacher_a_reg")
        page_a = client_a.get(f"/students?register=1&tab=manual&unknown_face_id={cap_id}")
        self.assertEqual(page_a.status_code, 200)
        html_a = page_a.get_data(as_text=True)
        self.assertIn("unknownCapturePreviewCard", html_a)
        self.assertIn(f"/unknown-faces/{cap_id}/image", html_a)
        self.assertIn(f'value="{cap_id}"', html_a)

        # Submit registration reusing unknown face image
        post_resp = client_a.post(
            "/students",
            data={
                "csrf_token": csrf_a,
                "action": "add_student",
                "unknown_face_id": str(cap_id),
                "student_name": "Meera Joshi",
                "roll_number": "105",
                "class_name": "B.Voc Software Development",
                "division": "III",
            },
            follow_redirects=True,
        )
        self.assertEqual(post_resp.status_code, 200)
        self.assertIn("Registered and enrolled Meera Joshi", post_resp.get_data(as_text=True))

        # Student created as Enrolled/Ready, photo staged, SFace embedding saved alongside Existing Student
        roster = attendance_db.list_students_for_teacher(self.teacher_a)
        self.assertEqual(len(roster), 1)
        stu = roster[0]
        self.assertEqual(stu["student_name"], "Meera Joshi")
        self.assertEqual(stu["registration_status"], "Enrolled")
        self.assertEqual(stu["template_status"], "Ready")
        self.assertEqual(stu["photo_count"], 1)
        self.assertTrue((self.dataset_dir / "Meera Joshi" / "face_1.jpg").is_file())

        with open(self.emb_path, "rb") as f:
            embs = pickle.load(f)
        self.assertIn("Existing Student", embs)
        self.assertIn("Meera Joshi", embs)
        self.assertEqual(len(embs["Meera Joshi"]), 1)
        self.assertEqual(embs["Meera Joshi"][0].shape, (128,))
        self.assertAlmostEqual(float(np.linalg.norm(embs["Meera Joshi"][0])), 1.0, places=4)

        # Unknown capture marked Registered ONLY after success; NO attendance auto-marked
        cap_after = attendance_db.get_unknown_face_for_teacher(self.teacher_a, cap_id)
        self.assertEqual(cap_after["review_status"], "Registered")
        self.assertEqual(cap_after["matched_student_name"], "Meera Joshi")
        with attendance_db._db_cursor() as conn:
            att_cnt = conn.execute("SELECT COUNT(*) FROM attendance").fetchone()[0]
        self.assertEqual(att_cnt, 0)

        # Resubmitting the same unknown face ID must be rejected without duplicate student
        dup_resp = client_a.post(
            "/students",
            data={
                "csrf_token": csrf_a,
                "action": "add_student",
                "unknown_face_id": str(cap_id),
                "student_name": "Another Name",
                "roll_number": "106",
                "class_name": "B.Voc Software Development",
                "division": "III",
            },
            follow_redirects=True,
        )
        self.assertIn("already been registered", dup_resp.get_data(as_text=True).lower())
        self.assertEqual(len(attendance_db.list_students_for_teacher(self.teacher_a)), 1)

    def test_unknown_face_detection_failure_does_not_enroll_or_update_status(self):
        # Blank image has no detectable face
        blank = np.full((180, 180, 3), 120, dtype=np.uint8)
        ok_enc, buf = cv2.imencode(".jpg", blank)
        self.assertTrue(ok_enc)
        cap_bad = self._create_unknown_capture(
            self.teacher_a, "2026-12-24/unk_noface.jpg", buf.tobytes()
        )

        client_a, csrf_a = self._login("teacher_a_reg")
        resp = client_a.post(
            "/students",
            data={
                "csrf_token": csrf_a,
                "action": "add_student",
                "unknown_face_id": str(cap_bad),
                "student_name": "No Face Student",
                "roll_number": "108",
                "class_name": "B.Voc Software Development",
                "division": "III",
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("no face detected", resp.get_data(as_text=True).lower())
        self.assertEqual(len(attendance_db.list_students_for_teacher(self.teacher_a)), 0)
        self.assertFalse((self.dataset_dir / "No Face Student").exists())
        self.assertFalse(self.emb_path.exists())
        self.assertEqual(
            attendance_db.get_unknown_face_for_teacher(self.teacher_a, cap_bad)["review_status"],
            "Pending",
        )

    def test_manual_photo_upload_validation_enrollment_duplicate_and_cleanup(self):
        sample_a, sample_b = self._sample_face_paths()
        client_a, csrf_a = self._login("teacher_a_reg")

        # 1. Missing photo rejected
        r_missing = client_a.post(
            "/students",
            data={
                "csrf_token": csrf_a,
                "action": "add_student",
                "student_name": "Missing Photo",
                "roll_number": "201",
                "class_name": "B.Voc Software Development",
                "division": "III",
            },
            follow_redirects=True,
        )
        self.assertIn("upload a student photo", r_missing.get_data(as_text=True).lower())
        self.assertEqual(len(attendance_db.list_students_for_teacher(self.teacher_a)), 0)

        # 2. Invalid file extension rejected
        r_ext = client_a.post(
            "/students",
            data={
                "csrf_token": csrf_a,
                "action": "add_student",
                "student_name": "Bad Ext",
                "roll_number": "202",
                "class_name": "B.Voc Software Development",
                "division": "III",
                "student_photo": (io.BytesIO(b"hello"), "face.txt"),
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertIn("jpg, jpeg, or png", r_ext.get_data(as_text=True).lower())

        # 3. Corrupted image bytes rejected
        r_corrupt = client_a.post(
            "/students",
            data={
                "csrf_token": csrf_a,
                "action": "add_student",
                "student_name": "Corrupt Img",
                "roll_number": "203",
                "class_name": "B.Voc Software Development",
                "division": "III",
                "student_photo": (io.BytesIO(b"not-a-jpeg"), "face.jpg"),
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertIn("invalid or corrupted", r_corrupt.get_data(as_text=True).lower())

        # 4. Multi-face image rejected
        if sample_b.is_file():
            img_a = cv2.imread(str(sample_a))
            img_b = cv2.imread(str(sample_b))
            h = max(img_a.shape[0], img_b.shape[0])
            ra = cv2.resize(img_a, (int(img_a.shape[1] * h / img_a.shape[0]), h))
            rb = cv2.resize(img_b, (int(img_b.shape[1] * h / img_b.shape[0]), h))
            _, buf_multi = cv2.imencode(".jpg", np.hstack([ra, rb]))
            r_multi = client_a.post(
                "/students",
                data={
                    "csrf_token": csrf_a,
                    "action": "add_student",
                    "student_name": "Multi Face",
                    "roll_number": "204",
                    "class_name": "B.Voc Software Development",
                    "division": "III",
                    "student_photo": (io.BytesIO(buf_multi.tobytes()), "multi.jpg"),
                },
                content_type="multipart/form-data",
                follow_redirects=True,
            )
            self.assertIn("multiple faces", r_multi.get_data(as_text=True).lower())
            self.assertEqual(len(attendance_db.list_students_for_teacher(self.teacher_a)), 0)

        # 5. Failure during embedding step cleans up student row and staged photo cleanly
        img_a = cv2.imread(str(sample_a))
        ok_png, png_buf = cv2.imencode(".png", img_a)
        self.assertTrue(ok_png)
        with patch(
            "app.enroll_student_sface_templates",
            return_value=(False, 0, "Simulated embedding failure"),
        ):
            r_fail = client_a.post(
                "/students",
                data={
                    "csrf_token": csrf_a,
                    "action": "add_student",
                    "student_name": "Cleanup Student",
                    "roll_number": "205",
                    "class_name": "B.Voc Software Development",
                    "division": "III",
                    "student_photo": (io.BytesIO(png_buf.tobytes()), "cleanup.png"),
                },
                content_type="multipart/form-data",
                follow_redirects=True,
            )
        self.assertIn("simulated embedding failure", r_fail.get_data(as_text=True).lower())
        self.assertEqual(len(attendance_db.list_students_for_teacher(self.teacher_a)), 0)
        self.assertFalse((self.dataset_dir / "Cleanup Student").exists())

        # 6. Valid PNG manual photo upload succeeds and stores student + photo + embedding
        r_ok = client_a.post(
            "/students",
            data={
                "csrf_token": csrf_a,
                "action": "add_student",
                "student_name": "Riya Kulkarni",
                "roll_number": "206",
                "class_name": "B.Voc Software Development",
                "division": "III",
                "student_photo": (io.BytesIO(png_buf.tobytes()), "riya.png"),
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertEqual(r_ok.status_code, 200)
        self.assertIn("Registered and enrolled Riya Kulkarni", r_ok.get_data(as_text=True))
        self.assertTrue((self.dataset_dir / "Riya Kulkarni" / "face_1.jpg").is_file())
        with open(self.emb_path, "rb") as f:
            embs = pickle.load(f)
        self.assertIn("Riya Kulkarni", embs)
        self.assertEqual(len(embs["Riya Kulkarni"]), 1)

        # 7. Duplicate roll number or name rejected without overwriting biometrics
        r_dup = client_a.post(
            "/students",
            data={
                "csrf_token": csrf_a,
                "action": "add_student",
                "student_name": "Different Name",
                "roll_number": "206",
                "class_name": "B.Voc Software Development",
                "division": "III",
                "student_photo": (io.BytesIO(png_buf.tobytes()), "dup.png"),
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertIn("already assigned", r_dup.get_data(as_text=True).lower())
        self.assertEqual(len(attendance_db.list_students_for_teacher(self.teacher_a)), 1)


if __name__ == "__main__":
    unittest.main()
