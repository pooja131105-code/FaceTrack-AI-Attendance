import base64
import io
import os
import pickle
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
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


class DashboardAndImprovementsTest(unittest.TestCase):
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
        self.orig_app_exports = facetrack_app.app.config.get("EXPORTS_DIR")
        self.orig_app_tt = facetrack_app.app.config.get("TIMETABLE_UPLOADS_DIR")
        self.orig_webhook_secret = os.environ.pop("FACETRACK_GOOGLE_WEBHOOK_SECRET", None)
        self.orig_gsheets = os.environ.pop("FACETRACK_GOOGLE_SHEETS_CREDENTIALS", None)

        self.unknown_dir = self.tmp_path / "unknown_faces"
        self.dataset_dir = self.tmp_path / "dataset"
        self.exports_dir = self.tmp_path / "exports"
        self.tt_dir = self.tmp_path / "timetable_uploads"
        self.emb_path = self.tmp_path / "sface_embeddings.pkl"
        for d in (self.unknown_dir, self.dataset_dir, self.exports_dir, self.tt_dir):
            d.mkdir(parents=True, exist_ok=True)

        attendance_db.DB_NAME = self.tmp_path / "test_improvements.db"
        attendance_db.UNKNOWN_FACES_DIR = self.unknown_dir
        attendance_db.TIMETABLE_UPLOADS_DIR = self.tt_dir
        attendance_db.CALENDAR_UPLOADS_DIR = self.tmp_path / "calendar_uploads"
        sface_service.recognition_manager._unknown_faces_dir = self.unknown_dir
        sface_service.recognition_manager._embeddings_path = self.emb_path
        facetrack_app.app.config["DATASET_DIR"] = self.dataset_dir
        facetrack_app.app.config["EXPORTS_DIR"] = self.exports_dir
        facetrack_app.app.config["TIMETABLE_UPLOADS_DIR"] = self.tt_dir
        facetrack_app.app.config["TESTING"] = True
        facetrack_app.app.config["DISABLE_BACKGROUND_SCHEDULER"] = True
        facetrack_app.app.config["DISABLE_RATE_LIMIT"] = True
        attendance_db.create_database()

        self.teacher_id = attendance_db.create_teacher(
            full_name="Prof. Upgrade Tester",
            username="upgrade_teacher",
            password="Password123!",
            subject="AI",
            class_name="B.Voc Software Development",
            division="III",
        )
        self.s1 = attendance_db.add_student_for_teacher(
            self.teacher_id, "Pooja Mane", "326", "B.Voc Software Development", "III"
        )
        self.s2 = attendance_db.add_student_for_teacher(
            self.teacher_id, "Sanika Jadhav", "344", "B.Voc Software Development", "III"
        )
        self.s3 = attendance_db.add_student_for_teacher(
            self.teacher_id, "Pranali Phalke", "328", "B.Voc Software Development", "III"
        )

    def tearDown(self):
        attendance_db.DB_NAME = self.orig_db
        attendance_db.UNKNOWN_FACES_DIR = self.orig_unknown_dir
        attendance_db.TIMETABLE_UPLOADS_DIR = self.orig_tt_uploads
        attendance_db.CALENDAR_UPLOADS_DIR = self.orig_cal_uploads
        sface_service.recognition_manager._unknown_faces_dir = self.orig_mgr_unknown
        sface_service.recognition_manager._embeddings_path = self.orig_mgr_emb
        for key, orig in (
            ("DATASET_DIR", self.orig_app_dataset),
            ("EXPORTS_DIR", self.orig_app_exports),
            ("TIMETABLE_UPLOADS_DIR", self.orig_app_tt),
        ):
            if orig is None:
                facetrack_app.app.config.pop(key, None)
            else:
                facetrack_app.app.config[key] = orig
        if self.orig_webhook_secret is not None:
            os.environ["FACETRACK_GOOGLE_WEBHOOK_SECRET"] = self.orig_webhook_secret
        else:
            os.environ.pop("FACETRACK_GOOGLE_WEBHOOK_SECRET", None)
        if self.orig_gsheets is not None:
            os.environ["FACETRACK_GOOGLE_SHEETS_CREDENTIALS"] = self.orig_gsheets
        else:
            os.environ.pop("FACETRACK_GOOGLE_SHEETS_CREDENTIALS", None)
        self.tmpdir.cleanup()

    def _login(self):
        client = facetrack_app.app.test_client()
        with client.session_transaction() as sess:
            sess["teacher_id"] = self.teacher_id
            sess["_csrf_token"] = "csrf-upgrade"
        return client, "csrf-upgrade"

    def test_dashboard_defaults_to_today_only_and_hides_low_alerts(self):
        today = attendance_db.ist_now().strftime("%Y-%m-%d")
        yesterday = (attendance_db.ist_now() - timedelta(days=1)).strftime("%Y-%m-%d")
        y_lec = attendance_db.create_lecture(
            self.teacher_id, "B.Voc Software Development", "III", "DBMS",
            yesterday, "09:00", "10:00", "DBMS-YEST", session_status="Completed",
        )
        attendance_db.record_lecture_attendance(
            self.teacher_id, y_lec, "Pooja Mane",
            now=datetime.strptime(yesterday + " 09:05:00", "%Y-%m-%d %H:%M:%S"),
        )

        client, _ = self._login()
        resp = client.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        # Must NOT fall back to yesterday's lecture on today's dashboard
        self.assertIn(f"No lectures scheduled for {today}", html)
        self.assertNotIn("lowAttendanceAlertsCard", html)
        self.assertNotIn("Low Attendance Alerts", html)
        self.assertIn("Weekly Attendance Trend", html)
        self.assertIn("Recent Attendance Activity", html)

        api_data = client.get("/api/dashboard").get_json()
        self.assertIsNone(api_data["selected_lecture"])
        self.assertEqual(api_data["records"], [])
        self.assertEqual(api_data["analytics"]["total_registered_students"], 3)

    def test_timetable_clear_entries_delete_upload_and_delete_active_semester(self):
        sem_id = attendance_db.create_semester(
            self.teacher_id, "Sem VI", "B.Voc Software Development", "III",
            "2026-12-01", "2027-04-30", is_active=True,
        )
        entry_id, err = attendance_db.save_semester_timetable_entry(
            self.teacher_id,
            {
                "class_name": "B.Voc Software Development",
                "division": "III",
                "day_of_week": 0,
                "subject": "AI",
                "start_time": "09:00",
                "end_time": "10:00",
                "lecture_type": "Theory",
            },
            semester_id=sem_id,
        )
        self.assertIsNone(err)
        self.assertIsNotNone(entry_id)

        # Create a past lecture with attendance that MUST survive deletion
        past_lec = attendance_db.create_lecture(
            self.teacher_id, "B.Voc Software Development", "III", "AI",
            "2026-12-02", "09:00", "10:00", "AI-HIST", session_status="Completed",
        )
        with attendance_db._db_cursor() as conn:
            conn.execute(
                "UPDATE lectures SET semester_id = ?, semester_entry_id = ? WHERE id = ?",
                (sem_id, entry_id, past_lec),
            )
        attendance_db.record_lecture_attendance(
            self.teacher_id, past_lec, "Pooja Mane", now=datetime(2026, 12, 2, 9, 5, 0)
        )

        # Create a timetable upload file & record
        dummy_file = self.tt_dir / "sample_tt.png"
        dummy_file.write_bytes(b"fake-png-bytes")
        upload_id = attendance_db.create_timetable_upload(
            self.teacher_id, "B.Voc Software Development", "III",
            "sample_tt.png", "sample_tt.png", ocr_status="Completed", semester_id=sem_id,
        )

        client, csrf = self._login()
        # 1. Clear all slots -> semester & history preserved
        r_clear = client.post(
            f"/timetable/semesters/{sem_id}/clear-entries",
            data={"csrf_token": csrf},
            follow_redirects=False,
        )
        self.assertEqual(r_clear.status_code, 302)
        self.assertEqual(attendance_db.list_semester_timetable_entries(self.teacher_id, semester_id=sem_id), [])
        self.assertIsNotNone(attendance_db.get_semester_for_teacher(self.teacher_id, sem_id))

        # 2. Delete uploaded file -> active DB record & file removed
        r_up = client.post(
            f"/timetable/uploads/{upload_id}/delete",
            data={"csrf_token": csrf, "semester_id": str(sem_id)},
            follow_redirects=False,
        )
        self.assertEqual(r_up.status_code, 302)
        self.assertIsNone(attendance_db.get_timetable_upload_for_teacher(self.teacher_id, upload_id))
        self.assertFalse(dummy_file.exists())

        # 3. Active semester delete guard blocks if require_active_confirm=1 without confirm_active=1
        r_guard = client.post(
            f"/timetable/semesters/{sem_id}/delete",
            data={"csrf_token": csrf, "require_active_confirm": "1"},
            follow_redirects=False,
        )
        self.assertEqual(r_guard.status_code, 302)
        self.assertIsNotNone(attendance_db.get_semester_for_teacher(self.teacher_id, sem_id))

        # 4. Confirmed delete succeeds & preserves historical attendance
        r_del = client.post(
            f"/timetable/semesters/{sem_id}/delete",
            data={"csrf_token": csrf, "require_active_confirm": "1", "confirm_active": "1"},
            follow_redirects=False,
        )
        self.assertEqual(r_del.status_code, 302)
        self.assertIsNone(attendance_db.get_semester_for_teacher(self.teacher_id, sem_id))
        with attendance_db._db_cursor() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM attendance").fetchone()[0], 1)

    def test_lectures_day_weekly_and_monthly_filtering(self):
        # 2026-12-14 is Monday, 2026-12-15 is Tuesday, 2026-11-30 is previous month Monday
        attendance_db.create_lecture(
            self.teacher_id, "B.Voc Software Development", "III", "AI-Mon",
            "2026-12-14", "09:00", "10:00", "S1", session_status="Scheduled",
        )
        attendance_db.create_lecture(
            self.teacher_id, "B.Voc Software Development", "III", "DBMS-Tue",
            "2026-12-15", "10:00", "11:00", "S2", session_status="Scheduled",
        )
        attendance_db.create_lecture(
            self.teacher_id, "B.Voc Software Development", "III", "OS-PrevMonth",
            "2026-11-30", "09:00", "10:00", "S3", session_status="Scheduled",
        )

        client, _ = self._login()
        # Weekly view + Monday filter -> only AI-Mon
        html_wk_mon = client.get("/lectures?view=week&anchor_date=2026-12-15&day_of_week=0").get_data(as_text=True)
        self.assertIn("AI-Mon", html_wk_mon)
        self.assertNotIn("DBMS-Tue", html_wk_mon)
        self.assertNotIn("OS-PrevMonth", html_wk_mon)

        # Monthly view Dec 2026 -> AI-Mon & DBMS-Tue, NOT OS-PrevMonth
        html_mo = client.get("/lectures?view=month&anchor_date=2026-12-10").get_data(as_text=True)
        self.assertIn("AI-Mon", html_mo)
        self.assertIn("DBMS-Tue", html_mo)
        self.assertNotIn("OS-PrevMonth", html_mo)

    def test_google_form_ui_config_export_and_webhook_safety(self):
        client, csrf = self._login()
        # Cloudflare Tunnel text must be removed from Students UI
        stu_html = client.get("/students?register=1").get_data(as_text=True)
        self.assertIn("Google Form", stu_html)
        self.assertNotIn("Cloudflare Tunnel", stu_html)
        self.assertNotIn("Public Tunnel / Server URL", stu_html)

        # Reject non-Google URL
        r_bad = client.post(
            "/students/google-form/config",
            data={"csrf_token": csrf, "google_form_url": "http://evil.example.com/form"},
            follow_redirects=True,
        )
        self.assertIn("https://", r_bad.get_data(as_text=True))

        # Accept valid Google Form URL
        r_ok = client.post(
            "/students/google-form/config",
            data={"csrf_token": csrf, "google_form_url": "https://docs.google.com/forms/d/e/test123/viewform"},
            follow_redirects=True,
        )
        self.assertIn("Open Google Form", r_ok.get_data(as_text=True))

        # Export Excel-compatible CSV (UTF-8 BOM)
        csv_resp = client.get("/students/google-form/export.csv")
        self.assertEqual(csv_resp.status_code, 200)
        self.assertTrue(csv_resp.data.startswith(b"\xef\xbb\xbf"))
        self.assertIn(b"Pooja Mane", csv_resp.data)

        # Honest sync endpoint returns 503 when unconfigured
        sync_resp = client.post("/api/google-form/sync", headers={"X-CSRFToken": csrf})
        self.assertEqual(sync_resp.status_code, 503)
        self.assertFalse(sync_resp.get_json()["ok"])

        # Webhook disabled when env var missing
        wh_off = client.post("/api/google-form/webhook", json={"student_name": "Test"})
        self.assertEqual(wh_off.status_code, 503)

        # Webhook rejects bad secret and accepts valid secret
        os.environ["FACETRACK_GOOGLE_WEBHOOK_SECRET"] = "test-secret-xyz"
        wh_401 = client.post(
            "/api/google-form/webhook",
            json={"student_name": "Test Student", "roll_number": "901", "class_name": "B.Voc Software Development", "division": "III"},
            headers={"X-FaceTrack-Secret": "wrong"},
        )
        self.assertEqual(wh_401.status_code, 401)

        wh_201 = client.post(
            "/api/google-form/webhook",
            json={
                "teacher_id": self.teacher_id,
                "student_name": "Aarav Deshmukh",
                "roll_number": "901",
                "class_name": "B.Voc Software Development",
                "division": "III",
            },
            headers={"X-FaceTrack-Secret": "test-secret-xyz"},
        )
        self.assertEqual(wh_201.status_code, 201)
        self.assertTrue((self.exports_dir / "google_form_registrations.csv").is_file())

    def test_student_wise_history_deduplication_and_accurate_counts(self):
        l1 = attendance_db.create_lecture(
            self.teacher_id, "B.Voc Software Development", "III", "AI",
            "2026-12-10", "09:00", "10:00", "AI-D1", session_status="Completed",
        )
        l2 = attendance_db.create_lecture(
            self.teacher_id, "B.Voc Software Development", "III", "DBMS",
            "2026-12-11", "09:00", "10:00", "DBMS-D2", session_status="Completed",
        )
        # Pooja present in both lectures; Sanika present in l1 only; Pranali absent in both
        attendance_db.record_lecture_attendance(self.teacher_id, l1, "Pooja Mane", now=datetime(2026, 12, 10, 9, 2, 0))
        attendance_db.record_lecture_attendance(self.teacher_id, l1, "Sanika Jadhav", now=datetime(2026, 12, 10, 9, 3, 0))
        attendance_db.record_lecture_attendance(self.teacher_id, l2, "Pooja Mane", now=datetime(2026, 12, 11, 9, 2, 0))

        # Verify repeated detections for the same student in one lecture do NOT duplicate counts
        attendance_db.record_lecture_attendance(self.teacher_id, l1, "Pooja Mane", now=datetime(2026, 12, 10, 9, 15, 0))
        # Also test case/whitespace-variant duplicate raw row is deduplicated cleanly in history
        with attendance_db._db_cursor() as conn:
            conn.execute(
                "INSERT INTO attendance (student_name, attendance_date, attendance_time, session_name, lecture_id) VALUES (?, ?, ?, ?, ?)",
                ("pooja mane ", "2026-12-10", "09:20:00", "AI-D1", l1),
            )

        client, _ = self._login()
        api = client.get("/api/history?period=custom&date_from=2026-12-10&date_to=2026-12-11").get_json()
        self.assertTrue(api["ok"])
        self.assertEqual(api["summary"]["registered_students"], 3)
        self.assertEqual(api["summary"]["unique_students_accounted"], 3)
        self.assertEqual(api["summary"]["lectures_conducted"], 2)
        # 3 students x 2 lectures = 6 (NOT 7 from duplicate event!)
        self.assertEqual(api["summary"]["total"], 6)

        sw_rows = {r["student_name"]: r for r in api["student_wise"]["rows"]}
        self.assertEqual(len(sw_rows), 3)
        self.assertEqual(sw_rows["Pooja Mane"]["eligible_lectures"], 2)
        self.assertEqual(sw_rows["Pooja Mane"]["attended"], 2)
        self.assertEqual(sw_rows["Pooja Mane"]["percentage"], 100.0)
        self.assertEqual(sw_rows["Sanika Jadhav"]["attended"], 1)
        self.assertEqual(sw_rows["Sanika Jadhav"]["absent"], 1)
        self.assertEqual(sw_rows["Sanika Jadhav"]["percentage"], 50.0)
        self.assertEqual(sw_rows["Pranali Phalke"]["attended"], 0)
        self.assertEqual(sw_rows["Pranali Phalke"]["absent"], 2)
        self.assertEqual(sw_rows["Pranali Phalke"]["percentage"], 0.0)

        # Student-wise UI & Settings three-dot menu & Analytics legend render cleanly
        hist_html = client.get("/history?period=custom&date_from=2026-12-10&date_to=2026-12-11").get_data(as_text=True)
        self.assertIn("studentWiseSummaryCard", hist_html)
        self.assertIn("Registered Students", hist_html)
        self.assertIn("data-action-menu", client.get("/settings").get_data(as_text=True))
        self.assertIn("analytics-status-legend", client.get("/analytics").get_data(as_text=True))

    def test_unknown_face_multi_sample_registration_with_real_photos(self):
        p1 = PROJECT_ROOT / "dataset" / "Pooja Mane" / "face_1.jpg"
        p2 = PROJECT_ROOT / "dataset" / "Pooja Mane" / "face_2.jpg"
        if not (p1.is_file() and p2.is_file()):
            self.skipTest("Need 2 same-person sample images from dataset/Pooja Mane")

        unk_dest = self.unknown_dir / "2026-12-29" / "unk_multi.jpg"
        unk_dest.parent.mkdir(parents=True, exist_ok=True)
        unk_dest.write_bytes(p1.read_bytes())
        cap_id = attendance_db.record_unknown_face_capture(
            self.teacher_id, None, "2026-12-29/unk_multi.jpg",
            now=datetime(2026, 12, 29, 10, 0, 0),
        )

        client, csrf = self._login()
        resp = client.post(
            "/students",
            data={
                "csrf_token": csrf,
                "action": "add_student",
                "unknown_face_id": str(cap_id),
                "student_name": "Multi Sample Student",
                "roll_number": "777",
                "class_name": "B.Voc Software Development",
                "division": "III",
                "additional_photos": [(io.BytesIO(p2.read_bytes()), "sample2.jpg")],
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("2 face sample(s)", resp.get_data(as_text=True))
        with open(self.emb_path, "rb") as f:
            embs = pickle.load(f)
        self.assertIn("Multi Sample Student", embs)
        self.assertEqual(len(embs["Multi Sample Student"]), 2)
        self.assertEqual(attendance_db.get_unknown_face_for_teacher(self.teacher_id, cap_id)["review_status"], "Registered")
        with attendance_db._db_cursor() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM attendance").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
