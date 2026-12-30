import re
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import app as facetrack_app
import attendance_db


class TimeFormatting12hTest(unittest.TestCase):
    def test_format_time_12h_and_datetime_12h_edge_cases(self):
        cases = [
            ("00:00", "12:00 AM"),
            ("08:00", "08:00 AM"),
            ("12:00", "12:00 PM"),
            ("13:00", "01:00 PM"),
            ("14:30", "02:30 PM"),
            ("23:59", "11:59 PM"),
            ("00:00:05", "12:00:05 AM"),
            ("09:02:00", "09:02:00 AM"),
            ("12:00:00", "12:00:00 PM"),
            ("13:05:30", "01:05:30 PM"),
            ("02:30 PM", "02:30 PM"),
            (None, ""),
            ("", ""),
            ("—", "—"),
            ("25:99", "25:99"),
            ("invalid", "invalid"),
        ]
        for raw, expected in cases:
            self.assertEqual(attendance_db.format_time_12h(raw), expected, f"Failed for {raw!r}")

        self.assertEqual(
            attendance_db.format_datetime_12h("2026-12-16 14:30:22"),
            "2026-12-16 02:30:22 PM",
        )
        self.assertEqual(
            attendance_db.format_datetime_12h("2026-12-16 00:05 IST"),
            "2026-12-16 12:05 AM IST",
        )
        self.assertEqual(attendance_db.format_datetime_12h(None), "")

    def test_pages_and_exports_render_12h_while_preserving_internal_24h(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            orig_db = attendance_db.DB_NAME
            orig_unk = attendance_db.UNKNOWN_FACES_DIR
            orig_tt = attendance_db.TIMETABLE_UPLOADS_DIR
            orig_cal = attendance_db.CALENDAR_UPLOADS_DIR
            try:
                attendance_db.DB_NAME = tmp_path / "test_time12h.db"
                attendance_db.UNKNOWN_FACES_DIR = tmp_path / "unknown_faces"
                attendance_db.TIMETABLE_UPLOADS_DIR = tmp_path / "timetable_uploads"
                attendance_db.CALENDAR_UPLOADS_DIR = tmp_path / "calendar_uploads"
                attendance_db.create_database()

                facetrack_app.app.config["TESTING"] = True
                facetrack_app.app.config["DISABLE_BACKGROUND_SCHEDULER"] = True
                facetrack_app.app.config["DISABLE_RATE_LIMIT"] = True

                tid = attendance_db.create_teacher(
                    full_name="Prof. Time Tester",
                    username="time_tester",
                    password="Password123!",
                    subject="AI",
                    class_name="B.Voc Software Development",
                    division="III",
                )
                stu_id = attendance_db.add_student_for_teacher(
                    tid, "Aarav Mehta", "101", "B.Voc Software Development", "III"
                )
                sem_id = attendance_db.create_semester(
                    tid, "Sem V", "B.Voc Software Development", "III", "2026-12-01", "2026-12-31"
                )
                entry_id, entry_err = attendance_db.save_semester_timetable_entry(
                    tid,
                    {
                        "class_name": "B.Voc Software Development",
                        "division": "III",
                        "day_of_week": 0,
                        "subject": "AI",
                        "start_time": "14:00",
                        "end_time": "15:30",
                        "lecture_type": "Theory",
                    },
                    semester_id=sem_id,
                )
                self.assertIsNotNone(entry_id, entry_err)
                lec_id = attendance_db.create_lecture(
                    tid,
                    "B.Voc Software Development",
                    "III",
                    "AI",
                    "2026-12-14",
                    "14:00",
                    "15:30",
                    "AI-1400",
                    session_status="Completed",
                )
                attendance_db.record_lecture_attendance(
                    tid, lec_id, "Aarav Mehta", now=datetime(2026, 12, 14, 14, 2, 0)
                )

                client = facetrack_app.app.test_client()
                login_html = client.get("/login").get_data(as_text=True)
                csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', login_html).group(1)
                login_resp = client.post(
                    "/login",
                    data={"csrf_token": csrf, "username": "time_tester", "password": "Password123!"},
                    follow_redirects=False,
                )
                self.assertEqual(login_resp.status_code, 302)

                # Dashboard shows 12-hour times in lecture header/selector
                dash_html = client.get(f"/?lecture_id={lec_id}").get_data(as_text=True)
                self.assertIn("02:00 PM–03:30 PM", dash_html)

                # Lectures page shows 12-hour table cells while keeping native <input type="time"> values
                lec_html = client.get("/lectures").get_data(as_text=True)
                self.assertIn("02:00 PM", lec_html)
                self.assertIn("03:30 PM", lec_html)
                self.assertIn('type="time" id="extStart" name="start_time" value="15:00"', lec_html)

                # Timetable page shows 12-hour entry times
                tt_html = client.get(f"/timetable?semester_id={sem_id}").get_data(as_text=True)
                self.assertIn("02:00 PM – 03:30 PM", tt_html)

                # History page & CSV export show 12-hour times, while API JSON preserves 24-hour values
                hist_html = client.get("/history?period=month&date=2026-12-14").get_data(as_text=True)
                self.assertIn("02:00 PM–03:30 PM", hist_html)
                self.assertIn("In: 02:02:00 PM", hist_html)

                hist_api = client.get("/api/history?period=month&date=2026-12-14").get_json()
                rec = hist_api["records"][0]
                self.assertEqual(rec["start_time"], "14:00")
                self.assertEqual(rec["end_time"], "15:30")
                self.assertEqual(rec["entry_time"], "14:02:00")

                hist_csv = client.get("/history/export.csv?period=month&date=2026-12-14").get_data(as_text=True)
                self.assertIn("02:00 PM-03:30 PM", hist_csv)
                self.assertIn("02:02:00 PM", hist_csv)

                # Reports & Student Detail show 12-hour times
                rep_html = client.get("/reports?report_type=weekly&week_start=2026-12-14").get_data(as_text=True)
                self.assertIn("02:00 PM–03:30 PM", rep_html)

                stu_html = client.get(f"/students/{stu_id}").get_data(as_text=True)
                self.assertIn("02:00 PM–03:30 PM", stu_html)
                self.assertIn("02:02:00 PM", stu_html)
            finally:
                attendance_db.DB_NAME = orig_db
                attendance_db.UNKNOWN_FACES_DIR = orig_unk
                attendance_db.TIMETABLE_UPLOADS_DIR = orig_tt
                attendance_db.CALENDAR_UPLOADS_DIR = orig_cal


if __name__ == "__main__":
    unittest.main()
