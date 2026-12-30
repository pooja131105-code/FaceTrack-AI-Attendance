import io
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path

import numpy as np
from PIL import Image

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import app as facetrack_app
import attendance_db
import attendance_reports
import pdf_export
import sface_service
import timetable_ocr


class _FakeCamera:
    """Minimal mock camera tracking open/release calls without hardware."""

    def __init__(self, opened=True):
        self._opened = opened
        self.released = False

    def isOpened(self):
        return self._opened

    def read(self):
        if not self._opened:
            return False, None
        return True, np.zeros((240, 320, 3), dtype=np.uint8)

    def release(self):
        self.released = True


class _FakeTracker:
    def __init__(self):
        self.current_unknown_count = 0
        self.current_unknown_tracks = []
        self.pending_unknown_captures = []

    def process_frame(self, frame):
        return []

    def update_templates(self, new_templates):
        pass


class FaceTrackFeaturesAndSecurityTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmpdir.name)

        self.orig_db = attendance_db.DB_NAME
        self.orig_unknown_dir = attendance_db.UNKNOWN_FACES_DIR
        self.orig_tt_uploads = attendance_db.TIMETABLE_UPLOADS_DIR
        self.orig_backups_dir = facetrack_app.app.config.get("BACKUPS_DIR")
        self.orig_app_tt_dir = facetrack_app.app.config.get("TIMETABLE_UPLOADS_DIR")
        self.orig_backup_admin_id = facetrack_app.app.config.get("BACKUP_ADMIN_TEACHER_ID")

        attendance_db.DB_NAME = self.tmp_path / "test_facetrack.db"
        attendance_db.UNKNOWN_FACES_DIR = self.tmp_path / "unknown_faces"
        attendance_db.TIMETABLE_UPLOADS_DIR = self.tmp_path / "timetable_uploads"
        attendance_db.create_database()

        facetrack_app.app.config["TESTING"] = True
        facetrack_app.app.config["DISABLE_BACKGROUND_SCHEDULER"] = True
        facetrack_app.app.config["DISABLE_RATE_LIMIT"] = True
        facetrack_app.app.config["BACKUPS_DIR"] = self.tmp_path / "backups"
        facetrack_app.app.config["TIMETABLE_UPLOADS_DIR"] = self.tmp_path / "timetable_uploads"
        facetrack_app.app.config.pop("BACKUP_ADMIN_TEACHER_ID", None)

        self.admin_id = attendance_db.create_teacher(
            full_name="Primary Admin Teacher",
            username="admin_teacher",
            password="Password123!",
            subject="Artificial Intelligence",
            class_name="B.Voc Software Development",
            division="III",
        )
        self.other_id = attendance_db.create_teacher(
            full_name="Secondary Teacher",
            username="second_teacher",
            password="Password123!",
            subject="Data Structures",
            class_name="B.Voc Software Development",
            division="II",
        )

        self.s1_id = attendance_db.add_student_for_teacher(
            self.admin_id, "Asha Patil", "101", "B.Voc Software Development", "III"
        )
        self.s2_id = attendance_db.add_student_for_teacher(
            self.admin_id, "Bina Joshi", "102", "B.Voc Software Development", "III"
        )
        self.s3_id = attendance_db.add_student_for_teacher(
            self.admin_id, "Chetan Kale", "103", "B.Voc Software Development", "III"
        )

    def tearDown(self):
        attendance_db.DB_NAME = self.orig_db
        attendance_db.UNKNOWN_FACES_DIR = self.orig_unknown_dir
        attendance_db.TIMETABLE_UPLOADS_DIR = self.orig_tt_uploads
        if self.orig_backups_dir is None:
            facetrack_app.app.config.pop("BACKUPS_DIR", None)
        else:
            facetrack_app.app.config["BACKUPS_DIR"] = self.orig_backups_dir
        if self.orig_app_tt_dir is None:
            facetrack_app.app.config.pop("TIMETABLE_UPLOADS_DIR", None)
        else:
            facetrack_app.app.config["TIMETABLE_UPLOADS_DIR"] = self.orig_app_tt_dir
        if self.orig_backup_admin_id is None:
            facetrack_app.app.config.pop("BACKUP_ADMIN_TEACHER_ID", None)
        else:
            facetrack_app.app.config["BACKUP_ADMIN_TEACHER_ID"] = self.orig_backup_admin_id
        os.environ.pop("FACETRACK_DEBUG", None)
        self.tmpdir.cleanup()

    def _login_client(self, teacher_id):
        client = facetrack_app.app.test_client()
        with client.session_transaction() as sess:
            sess["teacher_id"] = teacher_id
            sess["_csrf_token"] = f"csrf-{teacher_id}"
        return client, f"csrf-{teacher_id}"

    def test_manual_attendance_correction_outcomes_and_audit_history(self):
        lec_id = attendance_db.create_lecture(
            self.admin_id,
            "B.Voc Software Development",
            "III",
            "Artificial Intelligence",
            "2026-12-10",
            "09:00",
            "10:00",
            "AI-20261210-0900",
        )
        # Asha arrives on time (Present), Bina arrives late (Late), Chetan has no camera row + pending review
        attendance_db.record_lecture_attendance(
            self.admin_id, lec_id, "Asha Patil", now=datetime(2026, 12, 10, 9, 2, 0)
        )
        attendance_db.record_lecture_attendance(
            self.admin_id, lec_id, "Bina Joshi", now=datetime(2026, 12, 10, 9, 20, 0)
        )
        attendance_db.create_review_request(
            self.admin_id,
            "Chetan Kale",
            "2026-12-10",
            "camera_miss",
            "Present",
            "Camera blocked",
            lecture_id=lec_id,
        )

        client, csrf = self._login_client(self.admin_id)

        # Unconfirmed manual correction must fail with 400
        bad_resp = client.post(
            "/api/attendance/manual-correct",
            json={
                "lecture_id": lec_id,
                "student_name": "Asha Patil",
                "target_status": "Rejected",
                "reason": "Testing confirmation guard",
                "confirmed": False,
            },
            headers={"X-CSRFToken": csrf},
        )
        self.assertEqual(bad_resp.status_code, 400)

        # Reject Asha (existing Present row) -> Absent while preserving raw camera row
        r1 = client.post(
            "/api/attendance/manual-correct",
            json={
                "lecture_id": lec_id,
                "student_name": "Asha Patil",
                "target_status": "Rejected",
                "reason": "Proxy check failed",
                "confirmed": True,
            },
            headers={"X-CSRFToken": csrf},
        )
        self.assertEqual(r1.status_code, 200)

        # Reject Bina (existing Late row) -> Absent
        r2 = client.post(
            "/api/attendance/manual-correct",
            json={
                "lecture_id": lec_id,
                "student_name": "Bina Joshi",
                "target_status": "Rejected",
                "reason": "Left immediately after roll",
                "confirmed": True,
            },
            headers={"X-CSRFToken": csrf},
        )
        self.assertEqual(r2.status_code, 200)

        # Reject Chetan while lecture is unfinalized -> immediately Absent & no Pending left
        r3 = client.post(
            "/api/attendance/manual-correct",
            json={
                "lecture_id": lec_id,
                "student_name": "Chetan Kale",
                "target_status": "Rejected",
                "reason": "Not present in lab",
                "confirmed": True,
            },
            headers={"X-CSRFToken": csrf},
        )
        self.assertEqual(r3.status_code, 200)

        # Check unfinalized view (during lecture at 09:30)
        mid_view = attendance_db.get_lecture_attendance_view(
            self.admin_id, lec_id, now=datetime(2026, 12, 10, 9, 30, 0)
        )
        mid_by_name = {r["student_name"]: r for r in mid_view["records"]}
        self.assertEqual(mid_by_name["Asha Patil"]["status"], "Absent")
        self.assertEqual(mid_by_name["Asha Patil"]["entry_time"], "09:02:00")
        self.assertEqual(mid_by_name["Asha Patil"]["source"], "Manual Correction")
        self.assertEqual(mid_by_name["Bina Joshi"]["status"], "Absent")
        self.assertEqual(mid_by_name["Bina Joshi"]["entry_time"], "09:20:00")
        self.assertEqual(mid_by_name["Chetan Kale"]["status"], "Absent")
        self.assertEqual(len(mid_view["pending_reviews"]), 0)

        # Student summary also reflects Absent immediately without waiting for lecture end
        stu_sum = attendance_db.get_student_attendance_summary(
            self.admin_id, self.s3_id, now=datetime(2026, 12, 10, 9, 30, 0)
        )
        self.assertEqual(stu_sum["records"][0]["attendance_status"], "Absent")

        # Now apply an Approved correction to Chetan -> preserves prior Rejected row + adds Approved + audit logs
        r4 = client.post(
            "/api/attendance/manual-correct",
            json={
                "lecture_id": lec_id,
                "student_name": "Chetan Kale",
                "target_status": "Approved",
                "reason": "Verified on secondary lab sheet",
                "confirmed": True,
            },
            headers={"X-CSRFToken": csrf},
        )
        self.assertEqual(r4.status_code, 200)
        after_view = attendance_db.get_lecture_attendance_view(
            self.admin_id, lec_id, now=datetime(2026, 12, 10, 9, 35, 0)
        )
        after_by_name = {r["student_name"]: r for r in after_view["records"]}
        self.assertEqual(after_by_name["Chetan Kale"]["status"], "Approved")

        logs = attendance_db.list_audit_logs_for_teacher(self.admin_id, limit=20)
        corr_logs = [l for l in logs if l["action_type"] == "manual_attendance_correction"]
        self.assertEqual(len(corr_logs), 4)

    def test_timetable_slot_add_edit_delete_reconciles_only_future_unstarted(self):
        # Monday 2026-12-14 at 10:30 IST
        now_ref = datetime(2026, 12, 14, 10, 30, 0)
        gen = attendance_db.ensure_daily_timetable_lectures(
            self.admin_id, target_date="2026-12-14", now=now_ref
        )
        self.assertEqual(len(gen["created"]), 7)

        by_start = {l["start_time"]: l for l in gen["created"]}
        # 08:00 Completed with attendance -> must NEVER be deleted
        attendance_db.update_lecture_session_status(
            self.admin_id, by_start["08:00"]["id"], "Completed",
            started_at="2026-12-14 08:00:00", ended_at="2026-12-14 09:00:00"
        )
        attendance_db.record_lecture_attendance(
            self.admin_id, by_start["08:00"]["id"], "Asha Patil", now=datetime(2026, 12, 14, 8, 5, 0)
        )
        # 09:00 Failed -> must NEVER be deleted
        attendance_db.update_lecture_session_status(
            self.admin_id, by_start["09:00"]["id"], "Failed", status_reason="Camera error",
            started_at="2026-12-14 09:00:00", ended_at="2026-12-14 09:01:00"
        )
        # 12:00 future slot that was manually started & stopped (last_started_at set) -> must NEVER be deleted
        attendance_db.update_lecture_session_status(
            self.admin_id, by_start["12:00"]["id"], "Scheduled", status_reason="Stopped by teacher",
            started_at="2026-12-14 10:15:00", ended_at="2026-12-14 10:16:00"
        )
        # 13:00 future slot with a pending review -> must NEVER be deleted
        attendance_db.create_review_request(
            self.admin_id, "Bina Joshi", "2026-12-14", "medical", "Excused",
            "Medical leave", lecture_id=by_start["13:00"]["id"]
        )
        # Manual one-off lecture at 15:30 -> must NEVER be deleted
        manual_id = attendance_db.create_lecture(
            self.admin_id, "B.Voc Software Development", "III", "Seminar",
            "2026-12-14", "15:30", "16:30", "Seminar-1530"
        )

        # Add a semester slot -> clears only 11:00 & 14:00 (strictly future, unstarted, no history)
        entry_id, err = attendance_db.save_semester_timetable_entry(
            self.admin_id,
            {
                "day_of_week": 0,
                "subject": "Machine Learning",
                "start_time": "11:00",
                "end_time": "12:00",
                "class_name": "B.Voc Software Development",
                "division": "III",
            },
            now=now_ref,
        )
        self.assertIsNotNone(entry_id)
        self.assertIsNone(err)

        remaining = {
            l["start_time"]
            for l in attendance_db.list_lectures_for_teacher(self.admin_id, lecture_date="2026-12-14", now=now_ref)
        }
        self.assertEqual(remaining, {"08:00", "09:00", "10:00", "12:00", "13:00", "15:30"})
        self.assertIsNotNone(attendance_db.get_lecture_for_teacher(self.admin_id, manual_id))

        # Regenerate with new slot: 11:00 ML and 14:00 are NOT recreated unless in semester timetable
        regen = attendance_db.ensure_daily_timetable_lectures(
            self.admin_id, target_date="2026-12-14", now=now_ref
        )
        self.assertEqual([c["start_time"] for c in regen["created"]], ["11:00"])
        self.assertEqual(regen["created"][0]["subject"], "Machine Learning")

        # Edit the 11:00 slot to 14:00 -> clears the unstarted 11:00 Scheduled lecture
        upd_id, upd_err = attendance_db.save_semester_timetable_entry(
            self.admin_id,
            {
                "day_of_week": 0,
                "subject": "Deep Learning",
                "start_time": "14:00",
                "end_time": "15:00",
                "class_name": "B.Voc Software Development",
                "division": "III",
            },
            entry_id=entry_id,
            now=now_ref,
        )
        self.assertEqual(upd_id, entry_id)
        self.assertIsNone(upd_err)
        after_edit = {
            l["start_time"]
            for l in attendance_db.list_lectures_for_teacher(self.admin_id, lecture_date="2026-12-14", now=now_ref)
        }
        self.assertNotIn("11:00", after_edit)

        # Regenerate 14:00 Deep Learning, then delete entry -> clears unstarted 14:00
        attendance_db.ensure_daily_timetable_lectures(
            self.admin_id, target_date="2026-12-14", now=now_ref
        )
        self.assertTrue(attendance_db.delete_semester_timetable_entry(self.admin_id, entry_id, now=now_ref))
        after_del = {
            l["start_time"]
            for l in attendance_db.list_lectures_for_teacher(self.admin_id, lecture_date="2026-12-14", now=now_ref)
        }
        self.assertEqual(after_del, {"08:00", "09:00", "10:00", "12:00", "13:00", "15:30"})

    def test_monthly_reports_and_csv_pdf_export_validation(self):
        client, _ = self._login_client(self.admin_id)

        # Invalid months / years / date ranges must return 400 (never 500)
        for url in [
            "/reports?report_type=monthly&month=13",
            "/reports?report_type=monthly&month=0",
            "/reports?report_type=monthly&month=abc",
            "/reports?report_type=monthly&year=1800",
            "/reports?report_type=weekly&date_from=2026-99-99",
            "/reports?report_type=weekly&date_from=2026-12-20&date_to=2026-12-01",
            "/reports/export.csv?report_type=monthly&month=13",
            "/reports/export.csv?report_type=weekly&week_start=not-a-date",
            "/reports/export.pdf?report_type=monthly&year=2500",
            "/reports/export.pdf?report_type=subject&date_from=2026-12-20&date_to=2026-12-01",
        ]:
            with client.get(url) as resp:
                self.assertEqual(resp.status_code, 400, f"Expected 400 for {url}, got {resp.status_code}")

        # Valid monthly report and CSV/PDF exports (including CSV formula neutralization)
        s_formula = attendance_db.add_student_for_teacher(
            self.admin_id, "=CMD()", "104", "B.Voc Software Development", "III"
        )
        self.assertIsNotNone(s_formula)
        lec_id = attendance_db.create_lecture(
            self.admin_id, "B.Voc Software Development", "III", "AI",
            "2026-12-05", "09:00", "10:00", "AI-Dec05"
        )
        attendance_db.update_lecture_session_status(
            self.admin_id, lec_id, "Completed",
            started_at="2026-12-05 09:00:00", ended_at="2026-12-05 10:00:00"
        )
        attendance_db.record_lecture_attendance(
            self.admin_id, lec_id, "Asha Patil", now=datetime(2026, 12, 5, 9, 2, 0)
        )

        with client.get("/reports?report_type=monthly&year=2026&month=12") as resp_ok:
            self.assertEqual(resp_ok.status_code, 200)
            self.assertIn("December 2026", resp_ok.get_data(as_text=True))

        with client.get("/reports/export.csv?report_type=student") as csv_resp:
            self.assertEqual(csv_resp.status_code, 200)
            csv_text = csv_resp.data.decode("utf-8")
            self.assertIn("'=CMD()", csv_text)

        with client.get("/reports/export.pdf?report_type=monthly&year=2026&month=12") as pdf_resp:
            self.assertEqual(pdf_resp.status_code, 200)
            self.assertTrue(pdf_resp.data.startswith(b"%PDF-1.4"))
            self.assertTrue(pdf_resp.data.rstrip().endswith(b"%%EOF"))

    def test_backup_authorization_restore_safeguards_and_debug_mode(self):
        # Debug mode is OFF by default and requires explicit opt-in
        self.assertFalse(facetrack_app.app.config["DEBUG"])
        self.assertFalse(facetrack_app._is_debug_mode_enabled())
        os.environ["FACETRACK_DEBUG"] = "true"
        self.assertTrue(facetrack_app._is_debug_mode_enabled())
        os.environ.pop("FACETRACK_DEBUG", None)

        # Secondary teacher is blocked from creating, downloading, or restoring global DB backups
        sec_client, sec_csrf = self._login_client(self.other_id)
        with sec_client.get("/settings") as sec_settings:
            self.assertEqual(sec_settings.status_code, 200)
            self.assertIn("restricted to the primary administrator", sec_settings.get_data(as_text=True))
        self.assertEqual(
            sec_client.post("/settings/backup", data={"csrf_token": sec_csrf}).status_code, 403
        )
        self.assertEqual(
            sec_client.get("/settings/backup/any.db/download").status_code, 403
        )
        self.assertEqual(
            sec_client.post(
                "/settings/restore",
                data={
                    "csrf_token": sec_csrf,
                    "backup_filename": "any.db",
                    "confirm_filename": "any.db",
                    "confirm_restore": "1",
                },
            ).status_code,
            403,
        )

        # Primary admin creates verified backup, adds a student, then restores safely
        adm_client, adm_csrf = self._login_client(self.admin_id)
        r_bk = adm_client.post("/settings/backup", data={"csrf_token": adm_csrf})
        self.assertEqual(r_bk.status_code, 302)

        backups_dir = Path(facetrack_app.app.config["BACKUPS_DIR"])
        db_files = list(backups_dir.glob("manual_db_*.db"))
        self.assertEqual(len(db_files), 1)
        bk_name = db_files[0].name

        with adm_client.get(f"/settings/backup/{bk_name}/download") as dl_resp:
            self.assertEqual(dl_resp.status_code, 200)
            self.assertGreater(len(dl_resp.data), 0)

        # Add a student AFTER backup
        attendance_db.add_student_for_teacher(
            self.admin_id, "Temp Student", "199", "B.Voc Software Development", "III"
        )
        self.assertEqual(len(attendance_db.list_students_for_teacher(self.admin_id)), 4)

        # Mismatched filename or missing checkbox must abort restore
        adm_client.post(
            "/settings/restore",
            data={
                "csrf_token": adm_csrf,
                "backup_filename": bk_name,
                "confirm_filename": "wrong.db",
                "confirm_restore": "1",
            },
        )
        self.assertEqual(len(attendance_db.list_students_for_teacher(self.admin_id)), 4)

        # Corrupt SHA-256 sidecar -> restore rejected
        sha_file = db_files[0].with_suffix(".db.sha256")
        orig_sha = sha_file.read_text(encoding="utf-8")
        sha_file.write_text("f" * 64, encoding="utf-8")
        adm_client.post(
            "/settings/restore",
            data={
                "csrf_token": adm_csrf,
                "backup_filename": bk_name,
                "confirm_filename": bk_name,
                "confirm_restore": "1",
            },
        )
        self.assertEqual(len(attendance_db.list_students_for_teacher(self.admin_id)), 4)

        # Restore valid SHA-256 and execute verified restore -> creates pre_restore_* and restores 3 students
        sha_file.write_text(orig_sha, encoding="utf-8")
        r_res = adm_client.post(
            "/settings/restore",
            data={
                "csrf_token": adm_csrf,
                "backup_filename": bk_name,
                "confirm_filename": bk_name,
                "confirm_restore": "1",
            },
        )
        self.assertEqual(r_res.status_code, 302)
        self.assertEqual(len(attendance_db.list_students_for_teacher(self.admin_id)), 3)
        self.assertEqual(len(list(backups_dir.glob("pre_restore_*.db"))), 1)

    def test_semester_ocr_preview_holidays_weekly_off_and_reports(self):
        client, csrf = self._login_client(self.admin_id)

        # Create active semester
        sem_id = attendance_db.create_semester(
            self.admin_id, "Sem V", "B.Voc Software Development", "III",
            "2026-12-01", "2027-03-31", is_active=True
        )
        self.assertIsNotNone(sem_id)

        # Validate timetable image upload & OCR line parser (draft only, never auto-saved)
        img = Image.new("RGB", (400, 200), color=(255, 255, 255))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        ok, rel_path, full_path, err = timetable_ocr.save_and_validate_timetable_image(
            buf.getvalue(), "tt.png", self.admin_id,
            uploads_dir=attendance_db.TIMETABLE_UPLOADS_DIR,
        )
        self.assertTrue(ok, err)
        self.assertTrue(Path(full_path).is_file())
        self.assertTrue(rel_path.endswith(".png"))

        parsed = timetable_ocr.parse_timetable_ocr_lines(
            [
                {"text": "Monday 09:00-10:00 Machine Learning Practical Room 204", "x": 10, "y": 20, "w": 300, "h": 20},
                {"text": "Tuesday 10:00-11:00 Cloud Computing", "x": 10, "y": 50, "w": 250, "h": 20},
            ],
            default_class_name="B.Voc Software Development",
            default_division="III",
        )
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]["day_of_week"], 0)
        self.assertEqual(parsed[0]["lecture_type"], "Practical")
        self.assertEqual(parsed[0]["room"], "Room 204")
        # Not saved until confirmed
        self.assertEqual(len(attendance_db.list_semester_timetable_entries(self.admin_id, sem_id)), 0)

        # Preview & apply via API
        prev_resp = client.post(
            "/api/timetable/preview",
            json={"semester_id": sem_id, "entries": parsed},
            headers={"X-CSRFToken": csrf},
        )
        self.assertEqual(prev_resp.status_code, 200)
        self.assertTrue(prev_resp.get_json()["valid"])

        app_resp = client.post(
            "/api/timetable/apply",
            json={"semester_id": sem_id, "entries": parsed, "replace_existing": True},
            headers={"X-CSRFToken": csrf},
        )
        self.assertEqual(app_resp.status_code, 200)
        self.assertEqual(app_resp.get_json()["saved_count"], 2)

        # Weekly off default is Sunday (6); Monday 2026-12-07 creates only the 09:00 ML slot
        gen_mon = attendance_db.ensure_daily_timetable_lectures(
            self.admin_id, target_date="2026-12-07", now=datetime(2026, 12, 7, 8, 0, 0)
        )
        self.assertEqual(len(gen_mon["created"]), 1)
        self.assertEqual(gen_mon["created"][0]["subject"], "Machine Learning")

        # Sunday 2026-12-06 is weekly off -> skipped
        gen_sun = attendance_db.ensure_daily_timetable_lectures(
            self.admin_id, target_date="2026-12-06", now=datetime(2026, 12, 6, 8, 0, 0)
        )
        self.assertTrue(gen_sun["skipped_off"])
        self.assertEqual(len(gen_sun["created"]), 0)

        # Create holiday on Tuesday 2026-12-08 after generating unstarted lecture -> cancels unstarted
        gen_tue = attendance_db.ensure_daily_timetable_lectures(
            self.admin_id, target_date="2026-12-08", now=datetime(2026, 12, 8, 8, 0, 0)
        )
        self.assertEqual(len(gen_tue["created"]), 1)
        impact = attendance_db.preview_holiday_impact(self.admin_id, "2026-12-08", "2026-12-08")
        self.assertTrue(impact["requires_decision"])
        _, cancelled = attendance_db.create_holiday(
            self.admin_id, "College Annual Day", "2026-12-08", "2026-12-08",
            impact_action="cancel_unstarted"
        )
        self.assertEqual(cancelled, 1)

        # Mark Monday lecture Completed with 2/3 present (66.7% < 75% shortage threshold)
        mon_lec_id = gen_mon["created"][0]["id"]
        attendance_db.update_lecture_session_status(
            self.admin_id, mon_lec_id, "Completed",
            started_at="2026-12-07 09:00:00", ended_at="2026-12-07 10:00:00"
        )
        attendance_db.record_lecture_attendance(
            self.admin_id, mon_lec_id, "Asha Patil", now=datetime(2026, 12, 7, 9, 5, 0)
        )
        attendance_db.record_lecture_attendance(
            self.admin_id, mon_lec_id, "Bina Joshi", now=datetime(2026, 12, 7, 9, 5, 0)
        )

        rep = attendance_reports.get_weekly_report(
            self.admin_id, week_start="2026-12-07", now=datetime(2026, 12, 9, 12, 0, 0)
        )
        self.assertEqual(rep["stats"]["conducted_lectures"], 1)
        self.assertEqual(rep["stats"]["cancelled_lectures"], 1)
        self.assertEqual(rep["stats"]["holiday_days"], 1)
        self.assertEqual(rep["stats"]["present"], 2)
        self.assertEqual(rep["stats"]["absent"], 1)
        # Chetan has 0% -> flagged as shortage
        chetan_row = next(s for s in rep["student_summary"] if s["student_name"] == "Chetan Kale")
        self.assertTrue(chetan_row["is_shortage"])

    def test_auto_camera_start_stop_and_no_duplicate_camera_sessions(self):
        clock = {"now": datetime(2026, 12, 7, 9, 5, 0)}  # Monday 09:05
        cameras = []

        def cam_factory():
            c = _FakeCamera(opened=True)
            cameras.append(c)
            return c

        mgr = sface_service.RecognitionManager(
            camera_factory=cam_factory,
            now_fn=lambda: clock["now"],
            unknown_faces_dir=self.tmp_path / "unknown_faces",
            embeddings_path=self.tmp_path / "sface_embeddings.pkl",
            tracker_factory=lambda: (_FakeTracker(), None),
        )
        try:
            # Holiday blocks auto-start completely
            attendance_db.create_holiday(self.admin_id, "Holiday", "2026-12-07", "2026-12-07")
            self.assertFalse(mgr.run_scheduler_tick())
            self.assertEqual(len(cameras), 0)

            # Remove holiday -> auto-scheduler initializes and starts 09:00 Lecture 2
            hols = attendance_db.list_holidays_for_teacher(self.admin_id)
            attendance_db.delete_holiday(self.admin_id, hols[0]["id"])
            mgr.invalidate_schedule_cache(self.admin_id)
            self.assertTrue(mgr.run_scheduler_tick())
            self.assertEqual(len(cameras), 1)
            st = mgr.get_status(self.admin_id)
            self.assertEqual(st["status"], "Running")
            active_lec_id = st["lecture_id"]

            # Repeated start_session on same lecture reuses running session without opening 2nd camera
            ok_same, _, code_same = mgr.start_session(self.admin_id, active_lec_id)
            self.assertTrue(ok_same)
            self.assertEqual(code_same, 200)
            self.assertEqual(len(cameras), 1)

            # Starting a different lecture while busy returns 409 without opening 2nd camera
            other_lec_id = attendance_db.create_lecture(
                self.admin_id, "B.Voc AI", "I", "Overlap Test",
                "2026-12-07", "09:00", "10:00", "Overlap-0900"
            )
            ok_other, _, code_other = mgr.start_session(self.admin_id, other_lec_id)
            self.assertFalse(ok_other)
            self.assertEqual(code_other, 409)
            self.assertEqual(len(cameras), 1)

            # Advance clock to 10:00 -> stops previous camera and starts Lecture 3 cleanly
            clock["now"] = datetime(2026, 12, 7, 10, 0, 0)
            self.assertTrue(mgr.run_scheduler_tick())
            self.assertTrue(cameras[0].released)
            self.assertEqual(len(cameras), 2)
        finally:
            mgr.shutdown()


if __name__ == "__main__":
    unittest.main()
