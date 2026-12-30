import io
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import app as facetrack_app
import attendance_db
import timetable_ocr


class TimetableDirectUploadWorkflowTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmpdir.name)

        self.orig_db = attendance_db.DB_NAME
        self.orig_tt_uploads = attendance_db.TIMETABLE_UPLOADS_DIR
        self.orig_app_tt = facetrack_app.app.config.get("TIMETABLE_UPLOADS_DIR")

        self.tt_dir = self.tmp_path / "timetable_uploads"
        self.tt_dir.mkdir(parents=True, exist_ok=True)

        attendance_db.DB_NAME = self.tmp_path / "test_tt_direct.db"
        attendance_db.TIMETABLE_UPLOADS_DIR = self.tt_dir
        facetrack_app.app.config["TIMETABLE_UPLOADS_DIR"] = self.tt_dir
        facetrack_app.app.config["TESTING"] = True
        facetrack_app.app.config["DISABLE_BACKGROUND_SCHEDULER"] = True
        facetrack_app.app.config["DISABLE_RATE_LIMIT"] = True
        attendance_db.create_database()

        self.teacher_id = attendance_db.create_teacher(
            full_name="Prof. Direct Upload",
            username="tt_direct_teacher",
            password="Password123!",
            subject="AI",
            class_name="B.Voc Software Development",
            division="III",
        )
        attendance_db.add_student_for_teacher(
            self.teacher_id, "Pooja Mane", "326", "B.Voc Software Development", "III"
        )
        self.sem_id = attendance_db.create_semester(
            self.teacher_id, "Sem VI", "B.Voc Software Development", "III",
            "2026-12-01", "2027-04-30", is_active=True,
        )

    def tearDown(self):
        attendance_db.DB_NAME = self.orig_db
        attendance_db.TIMETABLE_UPLOADS_DIR = self.orig_tt_uploads
        if self.orig_app_tt is None:
            facetrack_app.app.config.pop("TIMETABLE_UPLOADS_DIR", None)
        else:
            facetrack_app.app.config["TIMETABLE_UPLOADS_DIR"] = self.orig_app_tt
        self.tmpdir.cleanup()

    def _login(self):
        client = facetrack_app.app.test_client()
        with client.session_transaction() as sess:
            sess["teacher_id"] = self.teacher_id
            sess["_csrf_token"] = "csrf-tt-direct"
        return client, "csrf-tt-direct"

    def test_time_parsing_and_teacher_initials(self):
        st, et, _ = timetable_ocr._extract_time_range("12.00 to 01.00")
        self.assertEqual((st, et), ("12:00", "13:00"))
        st2, et2, _ = timetable_ocr._extract_time_range("08.00 to 12.00")
        self.assertEqual((st2, et2), ("08:00", "12:00"))
        st3, et3, _ = timetable_ocr._extract_time_range("04.00 to 06.00 (Extra)", prev_end_hhmm="16:00")
        self.assertEqual((st3, et3), ("16:00", "18:00"))

        cand = timetable_ocr._build_candidate_entry(
            day_idx=0,
            raw_text="VS 361 Human Resource Management (SAD)",
            start_time="12:00",
            end_time="13:00",
        )
        self.assertEqual(cand["subject_code"], "VS 361")
        self.assertEqual(cand["assigned_teacher"], "SAD")

    def test_verification_ui_removed_and_manual_entry_preserved(self):
        client, csrf = self._login()
        html = client.get(f"/timetable?semester_id={self.sem_id}").get_data(as_text=True)
        # Verification UI elements must be completely gone
        for removed in (
            "Editable Timetable Preview",
            "Full Timetable Grid",
            "Normalized Editable Slot Table",
            "Replace active timetable slots",
            "ocrDetailsPanel",
            "ocrExtractionSummary",
            "ocrGridHost",
            "ocrCellInspector",
            "ocrDraftTable",
            "previewOcrApplyBtn",
            "confirmOcrApplyBtn",
            "ocrExplicitConfirmCheck",
            "Ready for Confirmation",
            "Preview / Apply",
        ):
            self.assertNotIn(removed, html)
        # Direct upload + Manual entry must remain present
        self.assertIn("Upload &amp; Integrate Timetable", html)
        self.assertIn("Manual Timetable Entry", html)
        self.assertIn('action="/timetable/upload-ocr"', html)

        # Even if a legacy upload record has ocr_status='Ready for Confirmation' or ?upload_id=<id> is opened,
        # the rendered page must NEVER show the old verification UI or misleading label.
        legacy_id = attendance_db.create_timetable_upload(
            self.teacher_id, "B.Voc Software Development", "III",
            "legacy.png", "legacy.png", ocr_status="Ready for Confirmation", semester_id=self.sem_id,
        )
        legacy_html = client.get(f"/timetable?semester_id={self.sem_id}&upload_id={legacy_id}").get_data(as_text=True)
        for removed in (
            "Editable Timetable Preview",
            "Full Timetable Grid",
            "Normalized Editable Slot Table",
            "ocrDetailsPanel",
            "ocrGridHost",
            "ocrDraftTable",
            "Confirm &amp; Activate Timetable",
            "Preview Changes",
            "Ready for Confirmation",
            "Preview / Apply",
        ):
            self.assertNotIn(removed, legacy_html)
        self.assertIn("Not Activated", legacy_html)

        # Manual add, edit, delete work independently of OCR
        add_r = client.post(
            "/api/timetable/entries",
            json={
                "semester_id": self.sem_id,
                "class_name": "B.Voc Software Development",
                "division": "III",
                "day_of_week": 0,
                "subject": "Manual AI",
                "start_time": "09:00",
                "end_time": "10:00",
                "lecture_type": "Theory",
                "assigned_teacher": "Prof. A",
            },
            headers={"X-CSRFToken": csrf},
        )
        self.assertEqual(add_r.status_code, 201)
        entry_id = add_r.get_json()["id"]
        self.assertIn("1 slot(s)", client.get(f"/timetable?semester_id={self.sem_id}").get_data(as_text=True))

        # Edit existing slot
        edit_r = client.post(
            "/api/timetable/entries",
            json={
                "id": entry_id,
                "semester_id": self.sem_id,
                "class_name": "B.Voc Software Development",
                "division": "III",
                "day_of_week": 0,
                "subject": "Manual AI Updated",
                "start_time": "09:00",
                "end_time": "10:00",
                "lecture_type": "Practical",
            },
            headers={"X-CSRFToken": csrf},
        )
        self.assertEqual(edit_r.status_code, 200)

        # Delete slot
        del_r = client.delete(f"/api/timetable/entries/{entry_id}", headers={"X-CSRFToken": csrf})
        self.assertEqual(del_r.status_code, 200)
        self.assertEqual(attendance_db.list_semester_timetable_entries(self.teacher_id, semester_id=self.sem_id), [])

    def test_direct_upload_saves_slots_dedupes_preserves_history_and_rejects_blank(self):
        uploads_root = PROJECT_ROOT / "timetable_uploads"
        candidates = sorted(uploads_root.rglob("*.png")) if uploads_root.is_dir() else []
        real_img = candidates[-1] if candidates else None
        if not real_img or not real_img.is_file():
            self.skipTest("Real uploaded timetable fixture not available")

        # Seed historical lecture + attendance that MUST survive upload/replace
        hist_lec = attendance_db.create_lecture(
            self.teacher_id, "B.Voc Software Development", "III", "Old Subject",
            "2026-12-05", "09:00", "10:00", "OLD-HIST", session_status="Completed",
        )
        attendance_db.record_lecture_attendance(
            self.teacher_id, hist_lec, "Pooja Mane", now=datetime(2026, 12, 5, 9, 5, 0)
        )

        client, csrf = self._login()
        # 1. Single upload step directly extracts, validates, saves all 36 slots & activates!
        up1 = client.post(
            "/timetable/upload-ocr",
            data={
                "csrf_token": csrf,
                "semester_id": str(self.sem_id),
                "class_name": "B.Voc Software Development",
                "division": "III",
                "replace_existing": "1",
                "timetable_image": (io.BytesIO(real_img.read_bytes()), "Timetable_with_days.png"),
            },
            headers={"Accept": "application/json"},
            content_type="multipart/form-data",
        )
        self.assertEqual(up1.status_code, 201)
        j1 = up1.get_json()
        self.assertTrue(j1["ok"])
        self.assertEqual(j1["saved_count"], 36)
        self.assertEqual(j1["rejected_count"], 0)
        self.assertEqual(j1["ocr_status"], "Activated")

        saved = attendance_db.list_semester_timetable_entries(self.teacher_id, semester_id=self.sem_id)
        self.assertEqual(len(saved), 36)
        subjects = {s["subject"] for s in saved}
        self.assertIn("Lab: Big Data Analysis", subjects)
        self.assertIn("VS 362 — Free & Open Source Software", subjects)
        self.assertIn("VS 364 — Big Data Analysis", subjects)
        self.assertIn("STCSDT 31", subjects)
        self.assertIn("STCSDP 32", subjects)
        self.assertIn("VS 369 — Major Project", subjects)

        # Weekly slot count on /timetable reflects actual saved DB rows immediately
        tt_html = client.get(f"/timetable?semester_id={self.sem_id}").get_data(as_text=True)
        self.assertIn("36 slot(s)", tt_html)

        # 2. Uploading the exact same file again must NOT duplicate entries
        up2 = client.post(
            "/timetable/upload-ocr",
            data={
                "csrf_token": csrf,
                "semester_id": str(self.sem_id),
                "class_name": "B.Voc Software Development",
                "division": "III",
                "replace_existing": "1",
                "timetable_image": (io.BytesIO(real_img.read_bytes()), "Timetable_with_days.png"),
            },
            headers={"Accept": "application/json"},
            content_type="multipart/form-data",
        )
        self.assertEqual(up2.status_code, 200)
        self.assertTrue(up2.get_json()["already_active"])
        self.assertEqual(len(attendance_db.list_semester_timetable_entries(self.teacher_id, semester_id=self.sem_id)), 36)

        # 3. Uploading an unreadable blank image must FAIL cleanly & leave the 36 active slots intact
        blank = np.full((300, 400, 3), 255, dtype=np.uint8)
        ok_enc, buf = cv2.imencode(".png", blank)
        self.assertTrue(ok_enc)
        up_bad = client.post(
            "/timetable/upload-ocr",
            data={
                "csrf_token": csrf,
                "semester_id": str(self.sem_id),
                "class_name": "B.Voc Software Development",
                "division": "III",
                "replace_existing": "1",
                "timetable_image": (io.BytesIO(buf.tobytes()), "blank.png"),
            },
            headers={"Accept": "application/json"},
            content_type="multipart/form-data",
        )
        self.assertEqual(up_bad.status_code, 400)
        self.assertFalse(up_bad.get_json()["ok"])
        self.assertEqual(len(attendance_db.list_semester_timetable_entries(self.teacher_id, semester_id=self.sem_id)), 36)

        # 4. Historical attendance record survived untouched
        with attendance_db._db_cursor() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM attendance").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
