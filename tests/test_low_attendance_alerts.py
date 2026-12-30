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
import attendance_reports


class LowAttendanceAlertsTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmpdir.name)

        self.orig_db = attendance_db.DB_NAME
        self.orig_unknown_dir = attendance_db.UNKNOWN_FACES_DIR
        self.orig_tt_uploads = attendance_db.TIMETABLE_UPLOADS_DIR

        attendance_db.DB_NAME = self.tmp_path / "test_alerts.db"
        attendance_db.UNKNOWN_FACES_DIR = self.tmp_path / "unknown_faces"
        attendance_db.TIMETABLE_UPLOADS_DIR = self.tmp_path / "timetable_uploads"
        attendance_db.create_database()

        facetrack_app.app.config["TESTING"] = True
        facetrack_app.app.config["DISABLE_BACKGROUND_SCHEDULER"] = True
        facetrack_app.app.config["DISABLE_RATE_LIMIT"] = True

        self.teacher_id = attendance_db.create_teacher(
            full_name="Prof. Alert Tester",
            username="alert_teacher",
            password="Password123!",
            subject="Mathematics",
            class_name="B.Sc CS",
            division="A",
        )
        self.other_teacher_id = attendance_db.create_teacher(
            full_name="Prof. Other",
            username="other_alert_teacher",
            password="Password123!",
            subject="Physics",
            class_name="B.Sc CS",
            division="B",
        )

        self.stu_normal = attendance_db.add_student_for_teacher(
            self.teacher_id, "Ananya Deshmukh", "CS-01", "B.Sc CS", "A"
        )
        self.stu_threshold = attendance_db.add_student_for_teacher(
            self.teacher_id, "Bharat Kulkarni", "CS-02", "B.Sc CS", "A"
        )
        self.stu_low = attendance_db.add_student_for_teacher(
            self.teacher_id, "Charu Sawant", "CS-03", "B.Sc CS", "A"
        )
        self.stu_zero = attendance_db.add_student_for_teacher(
            self.teacher_id, "Devika Nair", "CS-04", "B.Sc CS", "B"
        )
        self.other_stu = attendance_db.add_student_for_teacher(
            self.other_teacher_id, "External Student", "EXT-01", "B.Sc CS", "B"
        )

    def tearDown(self):
        attendance_db.DB_NAME = self.orig_db
        attendance_db.UNKNOWN_FACES_DIR = self.orig_unknown_dir
        attendance_db.TIMETABLE_UPLOADS_DIR = self.orig_tt_uploads
        self.tmpdir.cleanup()

    def _login(self, teacher_id):
        client = facetrack_app.app.test_client()
        with client.session_transaction() as sess:
            sess["teacher_id"] = teacher_id
            sess["_csrf_token"] = f"csrf-{teacher_id}"
        return client, f"csrf-{teacher_id}"

    def _create_completed_lecture(self, date_str, start_hhmm, end_hhmm, subject, present_names):
        lec_id = attendance_db.create_lecture(
            self.teacher_id,
            "B.Sc CS",
            "A",
            subject,
            date_str,
            start_hhmm,
            end_hhmm,
            f"{subject}-{date_str}-{start_hhmm}",
            session_status="Completed",
        )
        hh, mm = map(int, start_hhmm.split(":"))
        y, m, d = map(int, date_str.split("-"))
        mark_time = datetime(y, m, d, hh, mm + 2, 0)
        for name in present_names:
            attendance_db.record_lecture_attendance(
                self.teacher_id, lec_id, name, now=mark_time
            )
        return lec_id

    def test_thresholds_subject_wise_zero_eligible_and_ineligible_exclusion(self):
        # 4 completed lectures: 2 in Mathematics, 2 in Physics
        # Ananya: 2/2 Math (100% Normal), 2/2 Physics (100% Normal) -> 4/4 = 100% Normal
        # Bharat: 2/2 Math (100% Normal), 1/2 Physics (50% Low) -> 3/4 = 75.0% At threshold overall, Low in Physics!
        # Charu:  1/2 Math (50% Low),    1/2 Physics (50% Low) -> 2/4 = 50.0% Low overall + Low in both subjects!
        # Devika (Div B): 0 eligible lectures -> No eligible lectures (never 0% / Low attendance)
        self._create_completed_lecture(
            "2026-12-01", "09:00", "10:00", "Mathematics", ["Ananya Deshmukh", "Bharat Kulkarni", "Charu Sawant"]
        )
        self._create_completed_lecture(
            "2026-12-02", "09:00", "10:00", "Mathematics", ["Ananya Deshmukh", "Bharat Kulkarni"]
        )
        self._create_completed_lecture(
            "2026-12-03", "10:00", "11:00", "Physics", ["Ananya Deshmukh", "Bharat Kulkarni", "Charu Sawant"]
        )
        self._create_completed_lecture(
            "2026-12-04", "10:00", "11:00", "Physics", ["Ananya Deshmukh"]
        )

        # Ineligible lectures that MUST NOT count toward denominator:
        # Cancelled, Missed, Failed, and Running/future Scheduled lectures
        attendance_db.create_lecture(
            self.teacher_id, "B.Sc CS", "A", "Physics",
            "2026-12-05", "09:00", "10:00", "PHY-CANCEL", session_status="Cancelled"
        )
        attendance_db.create_lecture(
            self.teacher_id, "B.Sc CS", "A", "Physics",
            "2026-12-06", "09:00", "10:00", "PHY-MISSED", session_status="Missed"
        )
        attendance_db.create_lecture(
            self.teacher_id, "B.Sc CS", "A", "Physics",
            "2026-12-07", "09:00", "10:00", "PHY-FAILED", session_status="Failed"
        )
        attendance_db.create_lecture(
            self.teacher_id, "B.Sc CS", "A", "Physics",
            "2026-12-20", "09:00", "10:00", "PHY-FUTURE", session_status="Scheduled"
        )

        check_now = datetime(2026, 12, 10, 12, 0, 0)
        alerts = attendance_reports.get_low_attendance_alerts(self.teacher_id, now=check_now)

        self.assertEqual(alerts["threshold"], 75.0)
        self.assertEqual(alerts["status_counts"]["Normal"], 1)
        self.assertEqual(alerts["status_counts"]["At threshold"], 1)
        self.assertEqual(alerts["status_counts"]["Low attendance"], 1)
        self.assertEqual(alerts["status_counts"]["No eligible lectures"], 1)

        # Overall alerts: only Charu Sawant (50.0%, 2/4)
        self.assertEqual(len(alerts["overall_alerts"]), 1)
        ov = alerts["overall_alerts"][0]
        self.assertEqual(ov["student_name"], "Charu Sawant")
        self.assertEqual(ov["roll_number"], "CS-03")
        self.assertEqual(ov["class_name"], "B.Sc CS")
        self.assertEqual(ov["division"], "A")
        self.assertIsNone(ov["subject"])
        self.assertEqual(ov["eligible_lectures"], 4)
        self.assertEqual(ov["attended"], 2)
        self.assertEqual(ov["percentage"], 50.0)
        self.assertEqual(ov["status"], "Low attendance")

        # Subject alerts: Bharat (Physics 50%), Charu (Math 50%, Physics 50%)
        subj_pairs = {(a["student_name"], a["subject"]): a for a in alerts["subject_alerts"]}
        self.assertEqual(
            set(subj_pairs.keys()),
            {
                ("Bharat Kulkarni", "Physics"),
                ("Charu Sawant", "Mathematics"),
                ("Charu Sawant", "Physics"),
            },
        )
        self.assertEqual(subj_pairs[("Bharat Kulkarni", "Physics")]["eligible_lectures"], 2)
        self.assertEqual(subj_pairs[("Bharat Kulkarni", "Physics")]["percentage"], 50.0)

        # Verify Devika (0 eligible lectures) has safe status and no alert
        devika_sum = attendance_db.get_student_attendance_summary(
            self.teacher_id, self.stu_zero, now=check_now
        )
        self.assertEqual(devika_sum["eligible_lectures"], 0)
        self.assertIsNone(devika_sum["percentage"])
        self.assertEqual(devika_sum["attendance_status"], "No eligible lectures")
        self.assertFalse(devika_sum["is_shortage"])

        # Verify Bharat's explicit At threshold status
        bharat_sum = attendance_db.get_student_attendance_summary(
            self.teacher_id, self.stu_threshold, now=check_now
        )
        self.assertEqual(bharat_sum["percentage"], 75.0)
        self.assertEqual(bharat_sum["attendance_status"], "At threshold")
        self.assertFalse(bharat_sum["is_shortage"])

    def test_dashboard_dedup_fingerprint_corrections_threshold_setting_and_isolation(self):
        l1 = self._create_completed_lecture(
            "2026-12-01", "09:00", "10:00", "Mathematics", ["Ananya Deshmukh", "Bharat Kulkarni"]
        )
        l2 = self._create_completed_lecture(
            "2026-12-02", "09:00", "10:00", "Mathematics", ["Ananya Deshmukh"]
        )

        client, csrf = self._login(self.teacher_id)

        # Repeated /api/dashboard refreshes produce identical fingerprint and no duplicate alerts
        r1 = client.get("/api/dashboard")
        r2 = client.get("/api/dashboard")
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        a1 = r1.get_json()["analytics"]["low_attendance_alerts"]
        a2 = r2.get_json()["analytics"]["low_attendance_alerts"]
        self.assertEqual(a1["fingerprint"], a2["fingerprint"])
        self.assertEqual(a1["overall_alert_count"], 2)  # Bharat 50%, Charu 0%

        # Teacher isolation: other teacher cannot see alert_teacher's alerts
        other_client, _ = self._login(self.other_teacher_id)
        ro = other_client.get("/api/alerts/low-attendance")
        self.assertEqual(ro.status_code, 200)
        other_alerts = ro.get_json()
        self.assertEqual(other_alerts["overall_alert_count"], 0)
        self.assertEqual(other_alerts["subject_alert_count"], 0)

        # Manual correction changes underlying attendance -> fingerprint changes and Bharat clears alert
        corr = client.post(
            "/api/attendance/manual-correct",
            json={
                "lecture_id": l2,
                "student_name": "Bharat Kulkarni",
                "target_status": "Approved",
                "reason": "Lab work verified",
                "confirmed": True,
            },
            headers={"X-CSRFToken": csrf},
        )
        self.assertEqual(corr.status_code, 200)

        r3 = client.get("/api/dashboard")
        a3 = r3.get_json()["analytics"]["low_attendance_alerts"]
        self.assertNotEqual(a3["fingerprint"], a1["fingerprint"])
        self.assertEqual(a3["overall_alert_count"], 1)  # Only Charu remains

        # Teacher changes threshold in /settings from 75% to 90% -> Ananya (100%) OK,
        # but Bharat (100% here) OK; change to 40% when Charu has 50% -> verify update
        attendance_db.record_manual_attendance_correction(
            self.teacher_id, l1, "Charu Sawant", "Approved", "Verified sheet"
        )
        # Charu is now 1/2 = 50%. At 75% threshold she is alerted; at 40% she becomes Normal.
        s_resp = client.post(
            "/settings",
            data={
                "csrf_token": csrf,
                "action": "update_settings",
                "attendance_shortage_threshold": "40",
                "weekly_off_days": ["6"],
            },
            follow_redirects=False,
        )
        self.assertEqual(s_resp.status_code, 302)

        r4 = client.get("/api/alerts/low-attendance")
        self.assertEqual(r4.status_code, 200)
        a4 = r4.get_json()
        self.assertEqual(a4["threshold"], 40.0)
        self.assertEqual(a4["overall_alert_count"], 0)
        self.assertEqual(a4["subject_alert_count"], 0)

        # Dashboard HTML must no longer render Low Attendance Alerts widget,
        # while the shortage API and analytics data remain available.
        dash_html = client.get("/").get_data(as_text=True)
        self.assertNotIn("Low Attendance Alerts", dash_html)
        self.assertNotIn("lowAttendanceAlertsCard", dash_html)
        self.assertIn("Weekly Attendance Trend", dash_html)
        self.assertIn("Recent Attendance Activity", dash_html)


if __name__ == "__main__":
    unittest.main()
