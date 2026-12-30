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
import attendance_reports


class AttendanceAnalyticsGraphsTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmpdir.name)

        self.orig_db = attendance_db.DB_NAME
        self.orig_unknown_dir = attendance_db.UNKNOWN_FACES_DIR
        self.orig_tt_uploads = attendance_db.TIMETABLE_UPLOADS_DIR
        self.orig_cal_uploads = attendance_db.CALENDAR_UPLOADS_DIR

        attendance_db.DB_NAME = self.tmp_path / "test_analytics.db"
        attendance_db.UNKNOWN_FACES_DIR = self.tmp_path / "unknown_faces"
        attendance_db.TIMETABLE_UPLOADS_DIR = self.tmp_path / "timetable_uploads"
        attendance_db.CALENDAR_UPLOADS_DIR = self.tmp_path / "calendar_uploads"
        attendance_db.create_database()

        facetrack_app.app.config["TESTING"] = True
        facetrack_app.app.config["DISABLE_BACKGROUND_SCHEDULER"] = True
        facetrack_app.app.config["DISABLE_RATE_LIMIT"] = True

        self.teacher_a = attendance_db.create_teacher(
            full_name="Prof. Ananya Rao",
            username="teacher_a_graphs",
            password="Password123!",
            subject="AI",
            class_name="B.Voc Software Development",
            division="III",
        )
        self.teacher_b = attendance_db.create_teacher(
            full_name="Prof. Vikram Seth",
            username="teacher_b_graphs",
            password="Password123!",
            subject="DBMS",
            class_name="B.Voc Software Development",
            division="II",
        )

        # Configure weekly off = Sunday (6), threshold = 75.0
        attendance_db.update_teacher_settings(
            self.teacher_a,
            weekly_off_days=[6],
            attendance_shortage_threshold=75.0,
        )

        self.stu_1 = attendance_db.add_student_for_teacher(
            self.teacher_a, "Aarav Mehta", "101", "B.Voc Software Development", "III"
        )
        self.stu_2 = attendance_db.add_student_for_teacher(
            self.teacher_a, "Diya Shah", "102", "B.Voc Software Development", "III"
        )
        self.stu_b = attendance_db.add_student_for_teacher(
            self.teacher_b, "Rohan Kulkarni", "201", "B.Voc Software Development", "II"
        )

        self.now_ref = datetime(2026, 12, 15, 16, 0, 0)

    def tearDown(self):
        attendance_db.DB_NAME = self.orig_db
        attendance_db.UNKNOWN_FACES_DIR = self.orig_unknown_dir
        attendance_db.TIMETABLE_UPLOADS_DIR = self.orig_tt_uploads
        attendance_db.CALENDAR_UPLOADS_DIR = self.orig_cal_uploads
        self.tmpdir.cleanup()

    def _login(self, username, password="Password123!"):
        client = facetrack_app.app.test_client()
        login_page = client.get("/login")
        self.assertEqual(login_page.status_code, 200)
        match = re.search(r'name="csrf_token"\s+value="([^"]+)"', login_page.get_data(as_text=True))
        self.assertIsNotNone(match, "Login page must render a CSRF token")
        resp = client.post(
            "/login",
            data={
                "csrf_token": match.group(1),
                "username": username,
                "password": password,
            },
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 302)
        return client

    def test_empty_data_and_zero_eligible_lectures(self):
        data = attendance_reports.get_attendance_analytics_data(
            self.teacher_a,
            now=self.now_ref,
        )
        self.assertEqual(data["monthly_trend"], [])
        self.assertEqual(data["weekly_trend"], [])
        self.assertEqual(data["subject_wise"], [])
        self.assertEqual(data["subject_comparison"]["items"], [])
        self.assertEqual(data["daily_trend"], [])
        self.assertEqual(data["present_absent"]["present"], 0)
        self.assertEqual(data["present_absent"]["absent"], 0)
        self.assertEqual(data["present_absent"]["eligible"], 0)
        self.assertIsNone(data["present_absent"]["attendance_percentage"])
        self.assertIsNone(data["present_absent"]["present_percentage"])
        self.assertIsNone(data["present_absent"]["absent_percentage"])
        self.assertIsNone(data["summary"]["present_percentage"])
        self.assertIsNone(data["summary"]["absent_percentage"])
        self.assertFalse(data["summary"]["has_eligible_data"])
        # Heatmap still renders calendar days without fabricating 0%
        self.assertGreater(len(data["weekly_heatmap"]["days"]), 0)
        for day in data["weekly_heatmap"]["days"]:
            self.assertIsNone(day["percentage"])
            self.assertFalse(day["has_eligible"])
            self.assertNotEqual(day["state"], "zero")

    def test_monthly_subject_present_absent_and_ineligible_exclusion(self):
        # Month 1 (2026-10): AI completed (Aarav Present, Diya Absent) -> 50% class, 100% Aarav
        l_oct = attendance_db.create_lecture(
            self.teacher_a, "B.Voc Software Development", "III", "AI",
            "2026-10-12", "09:00", "10:00", "AI-Oct12", session_status="Completed"
        )
        attendance_db.record_lecture_attendance(
            self.teacher_a, l_oct, "Aarav Mehta", now=datetime(2026, 10, 12, 9, 2, 0)
        )

        # Month 2 (2026-11): Leave empty (only Cancelled lecture) -> must stay percentage=None!
        attendance_db.create_lecture(
            self.teacher_a, "B.Voc Software Development", "III", "AI",
            "2026-11-10", "09:00", "10:00", "AI-Nov10-Cxl", session_status="Cancelled"
        )

        # Month 3 (2026-12):
        # - Dec 07: AI completed (Aarav Late 09:20, Diya Present 09:03) -> both Attended
        l_dec07 = attendance_db.create_lecture(
            self.teacher_a, "B.Voc Software Development", "III", "AI",
            "2026-12-07", "09:00", "10:00", "AI-Dec07", session_status="Completed"
        )
        attendance_db.record_lecture_attendance(
            self.teacher_a, l_dec07, "Aarav Mehta", now=datetime(2026, 12, 7, 9, 20, 0)
        )
        attendance_db.record_lecture_attendance(
            self.teacher_a, l_dec07, "Diya Shah", now=datetime(2026, 12, 7, 9, 3, 0)
        )

        # - Dec 09: Python completed, NO student recognized (0% actual attendance!)
        l_py = attendance_db.create_lecture(
            self.teacher_a, "B.Voc Software Development", "III", "Python",
            "2026-12-09", "10:00", "11:00", "PY-Dec09", session_status="Completed"
        )

        # - Ineligible sessions that MUST be excluded from denominators & Present/Absent:
        #   Cancelled, Missed, Failed, Running, Future Scheduled, Unknown Face, Pending Review
        l_missed = attendance_db.create_lecture(
            self.teacher_a, "B.Voc Software Development", "III", "Python",
            "2026-12-10", "10:00", "11:00", "PY-Dec10-Miss", session_status="Scheduled"
        )
        l_failed = attendance_db.create_lecture(
            self.teacher_a, "B.Voc Software Development", "III", "Cloud",
            "2026-12-11", "11:00", "12:00", "CL-Dec11-Fail", session_status="Failed"
        )
        l_running = attendance_db.create_lecture(
            self.teacher_a, "B.Voc Software Development", "III", "AI",
            "2026-12-15", "15:30", "16:30", "AI-Dec15-Run", session_status="Running"
        )
        attendance_db.record_lecture_attendance(
            self.teacher_a, l_running, "Aarav Mehta", now=datetime(2026, 12, 15, 15, 32, 0)
        )
        attendance_db.create_lecture(
            self.teacher_a, "B.Voc Software Development", "III", "AI",
            "2026-12-20", "09:00", "10:00", "AI-Dec20-Sched", session_status="Scheduled"
        )

        # Unknown face capture in Dec 07 lecture -> MUST NOT count as present or absent
        attendance_db.record_unknown_face_capture(
            self.teacher_a, l_dec07, "unknown_1.jpg", now=datetime(2026, 12, 7, 9, 5, 0)
        )

        # Pending review on Aarav for Dec 09 Python lecture -> Aarav excluded from Present & Absent for that lecture
        attendance_db.create_review_request(
            self.teacher_a,
            "Aarav Mehta",
            "2026-12-09",
            "camera_miss",
            "Present",
            "Camera blocked during Python",
            lecture_id=l_py,
        )

        analytics = attendance_reports.get_attendance_analytics_data(
            self.teacher_a,
            date_from="2026-10-01",
            date_to="2026-12-31",
            running_lecture_id=l_running,
            now=self.now_ref,
        )

        # 1. Monthly Trend: Oct (1/2 = 50.0%), Nov (0/0 = None), Dec (l_dec07: 2/2 + l_py: 0/2 -> 2/4 = 50.0%)
        m_map = {m["month"]: m for m in analytics["monthly_trend"]}
        self.assertEqual(m_map["2026-10"]["percentage"], 50.0)
        self.assertEqual(m_map["2026-10"]["present_percentage"], 50.0)
        self.assertEqual(m_map["2026-10"]["absent_percentage"], 50.0)
        self.assertEqual(m_map["2026-10"]["attended"], 1)
        self.assertEqual(m_map["2026-10"]["eligible"], 2)
        self.assertIsNone(m_map["2026-11"]["percentage"])
        self.assertIsNone(m_map["2026-11"]["present_percentage"])
        self.assertIsNone(m_map["2026-11"]["absent_percentage"])
        self.assertEqual(m_map["2026-11"]["eligible"], 0)
        self.assertEqual(m_map["2026-12"]["percentage"], 50.0)
        self.assertEqual(m_map["2026-12"]["attended"], 2)
        self.assertEqual(m_map["2026-12"]["eligible"], 4)
        self.assertAlmostEqual(
            m_map["2026-12"]["present_percentage"] + m_map["2026-12"]["absent_percentage"],
            100.0,
            places=1,
        )

        # Weekly Trend: only weeks with actual eligible lectures (Oct 12 week & Dec 07 week; Nov cancelled week excluded)
        w_map = {w["week_start"]: w for w in analytics["weekly_trend"]}
        self.assertEqual(sorted(w_map.keys()), ["2026-10-12", "2026-12-07"])
        self.assertEqual(w_map["2026-10-12"]["lecture_dates"], ["2026-10-12"])
        self.assertEqual(w_map["2026-10-12"]["present_percentage"], 50.0)
        self.assertEqual(w_map["2026-10-12"]["absent_percentage"], 50.0)
        self.assertEqual(w_map["2026-12-07"]["lecture_dates"], ["2026-12-07", "2026-12-09"])
        self.assertEqual(w_map["2026-12-07"]["start_date"], "2026-12-07")
        self.assertEqual(w_map["2026-12-07"]["end_date"], "2026-12-09")
        self.assertAlmostEqual(
            w_map["2026-12-07"]["present_percentage"] + w_map["2026-12-07"]["absent_percentage"],
            100.0,
            places=1,
        )

        # 2. Subject-wise & 5. Subject Comparison
        s_map = {s["subject"]: s for s in analytics["subject_wise"]}
        self.assertEqual(s_map["AI"]["attended"], 3)
        self.assertEqual(s_map["AI"]["eligible"], 4)
        self.assertEqual(s_map["AI"]["percentage"], 75.0)
        self.assertEqual(s_map["AI"]["present_percentage"], 75.0)
        self.assertEqual(s_map["AI"]["absent_percentage"], 25.0)
        self.assertFalse(s_map["AI"]["below_threshold"])
        self.assertTrue(s_map["AI"]["at_threshold"])

        self.assertEqual(s_map["Python"]["attended"], 0)
        self.assertEqual(s_map["Python"]["eligible"], 2)
        self.assertEqual(s_map["Python"]["percentage"], 0.0)
        self.assertEqual(s_map["Python"]["present_percentage"], 0.0)
        self.assertEqual(s_map["Python"]["absent_percentage"], 100.0)
        self.assertTrue(s_map["Python"]["below_threshold"])

        # Cloud only had a Failed lecture -> 0 eligible, excluded from compared bars cleanly
        self.assertIsNone(s_map["Cloud"]["percentage"])
        self.assertIsNone(s_map["Cloud"]["present_percentage"])
        self.assertIsNone(s_map["Cloud"]["absent_percentage"])
        self.assertEqual(s_map["Cloud"]["attendance_status"], "No eligible lectures")
        comp_names = [x["subject"] for x in analytics["subject_comparison"]["items"]]
        self.assertEqual(comp_names, ["AI", "Python"])
        self.assertEqual(analytics["subject_comparison"]["unassessed_subjects"], ["Cloud"])

        # 3. Present vs Absent:
        # Eligible across finalized: Oct (1P, 1A), Dec07 (2P: 1 on_time + 1 late), Dec09 (1 NeedsReview, 1A)
        # Confirmed Present = 3 (2 on_time, 1 late), Confirmed Absent = 2, Needs Review = 1 (excluded from Present & Absent!)
        pa = analytics["present_absent"]
        self.assertEqual(pa["present"], 3)
        self.assertEqual(pa["on_time"], 2)
        self.assertEqual(pa["late"], 1)
        self.assertEqual(pa["absent"], 2)
        self.assertEqual(pa["needs_review"], 1)
        self.assertEqual(pa["eligible"], 6)
        self.assertEqual(pa["excluded_sessions"]["cancelled"], 1)
        self.assertEqual(pa["excluded_sessions"]["missed"], 1)
        self.assertEqual(pa["excluded_sessions"]["failed"], 1)
        self.assertEqual(pa["excluded_sessions"]["running"], 1)
        self.assertEqual(pa["excluded_sessions"]["scheduled"], 1)

        # Keep unused lecture vars referenced cleanly
        self.assertIsNotNone(l_missed)
        self.assertIsNotNone(l_failed)

    def test_holidays_weekly_offs_zero_vs_no_data_heatmap_and_daily_trend(self):
        # Holiday on 2026-12-08
        attendance_db.create_holiday(
            self.teacher_a, "Founders Day", "2026-12-08", "2026-12-08"
        )
        # Special working day on Sunday 2026-12-13 overriding weekly off
        attendance_db.create_holiday(
            self.teacher_a,
            "Extra Sunday Lab",
            "2026-12-13",
            "2026-12-13",
            holiday_type="Special Working Day",
            is_working_day=1,
        )
        # Dec 07 (Mon): 100% (2/2)
        l_mon = attendance_db.create_lecture(
            self.teacher_a, "B.Voc Software Development", "III", "AI",
            "2026-12-07", "09:00", "10:00", "AI-Mon", session_status="Completed"
        )
        attendance_db.record_lecture_attendance(
            self.teacher_a, l_mon, "Aarav Mehta", now=datetime(2026, 12, 7, 9, 1, 0)
        )
        attendance_db.record_lecture_attendance(
            self.teacher_a, l_mon, "Diya Shah", now=datetime(2026, 12, 7, 9, 2, 0)
        )
        # Dec 09 (Wed): Completed with 0 attendance -> 0.0%
        attendance_db.create_lecture(
            self.teacher_a, "B.Voc Software Development", "III", "AI",
            "2026-12-09", "09:00", "10:00", "AI-Wed", session_status="Completed"
        )
        # Dec 13 (Special working Sunday): Conducted with 1/2 -> 50.0%
        l_sun = attendance_db.create_lecture(
            self.teacher_a, "B.Voc Software Development", "III", "AI",
            "2026-12-13", "09:00", "10:00", "AI-Sun", session_status="Completed"
        )
        attendance_db.record_lecture_attendance(
            self.teacher_a, l_sun, "Aarav Mehta", now=datetime(2026, 12, 13, 9, 1, 0)
        )

        # Range covers Mon 2026-12-07 through Sun 2026-12-20 (includes normal Weekly Off Sunday Dec 20)
        data = attendance_reports.get_attendance_analytics_data(
            self.teacher_a,
            date_from="2026-12-07",
            date_to="2026-12-20",
            now=self.now_ref,
        )
        daily_map = {d["date"]: d for d in data["daily_trend"]}
        heat_map = {d["date"]: d for d in data["weekly_heatmap"]["days"]}

        # Conducted high attendance
        self.assertEqual(daily_map["2026-12-07"]["percentage"], 100.0)
        self.assertTrue(daily_map["2026-12-07"]["has_eligible"])
        self.assertEqual(heat_map["2026-12-07"]["state"], "excellent")

        # Holiday -> None percentage & holiday state
        self.assertIsNone(daily_map["2026-12-08"]["percentage"])
        self.assertFalse(daily_map["2026-12-08"]["has_eligible"])
        self.assertEqual(daily_map["2026-12-08"]["day_status"], "Holiday")
        self.assertEqual(heat_map["2026-12-08"]["state"], "holiday")

        # Real 0% day -> percentage 0.0, has_eligible True, state "zero" (NOT "no_data")
        self.assertEqual(daily_map["2026-12-09"]["percentage"], 0.0)
        self.assertTrue(daily_map["2026-12-09"]["has_eligible"])
        self.assertEqual(heat_map["2026-12-09"]["state"], "zero")

        # Day with no lectures -> None percentage, state "no_data"
        self.assertIsNone(daily_map["2026-12-10"]["percentage"])
        self.assertFalse(daily_map["2026-12-10"]["has_eligible"])
        self.assertEqual(heat_map["2026-12-10"]["state"], "no_data")

        # Special Working Day on Sunday Dec 13 overrides weekly off and records 50%
        self.assertEqual(daily_map["2026-12-13"]["day_status"], "Conducted")
        self.assertEqual(daily_map["2026-12-13"]["percentage"], 50.0)
        self.assertEqual(heat_map["2026-12-13"]["state"], "below_threshold")

        # Regular Weekly Off Sunday Dec 20
        self.assertEqual(daily_map["2026-12-20"]["day_status"], "Weekly Off")
        self.assertIsNone(daily_map["2026-12-20"]["percentage"])
        self.assertEqual(heat_map["2026-12-20"]["state"], "weekly_off")

        # Weekly trend uses actual eligible lecture dates (Dec 07, 09, 13); empty week of Dec 14-20 excluded
        self.assertEqual(len(data["weekly_trend"]), 1)
        wk = data["weekly_trend"][0]
        self.assertEqual(wk["week_start"], "2026-12-07")
        self.assertEqual(wk["lecture_dates"], ["2026-12-07", "2026-12-09", "2026-12-13"])
        self.assertEqual(wk["attended"], 3)
        self.assertEqual(wk["eligible"], 6)
        self.assertEqual(wk["present_percentage"], 50.0)
        self.assertEqual(wk["absent_percentage"], 50.0)

    def test_manual_corrections_subject_and_date_filters_and_thresholds(self):
        # 4 completed lectures: 3 AI (Dec 01, Dec 03, Dec 05), 1 DBMS (Dec 10)
        l1 = attendance_db.create_lecture(
            self.teacher_a, "B.Voc Software Development", "III", "AI",
            "2026-12-01", "09:00", "10:00", "AI-1", session_status="Completed"
        )
        l2 = attendance_db.create_lecture(
            self.teacher_a, "B.Voc Software Development", "III", "AI",
            "2026-12-03", "09:00", "10:00", "AI-2", session_status="Completed"
        )
        l3 = attendance_db.create_lecture(
            self.teacher_a, "B.Voc Software Development", "III", "AI",
            "2026-12-05", "09:00", "10:00", "AI-3", session_status="Completed"
        )
        l4 = attendance_db.create_lecture(
            self.teacher_a, "B.Voc Software Development", "III", "DBMS",
            "2026-12-10", "09:00", "10:00", "DB-1", session_status="Completed"
        )

        # Aarav: camera present l1 & l2, absent l3 initially; manual correction Approved Excused on l3 -> 3/3 = 100% AI
        attendance_db.record_lecture_attendance(
            self.teacher_a, l1, "Aarav Mehta", now=datetime(2026, 12, 1, 9, 1, 0)
        )
        attendance_db.record_lecture_attendance(
            self.teacher_a, l2, "Aarav Mehta", now=datetime(2026, 12, 3, 9, 1, 0)
        )
        # Camera captured Aarav on l4 (DBMS), teacher manually rejects -> Absent on DBMS (0/1 = 0%)
        attendance_db.record_lecture_attendance(
            self.teacher_a, l4, "Aarav Mehta", now=datetime(2026, 12, 10, 9, 1, 0)
        )
        ok1, _ = attendance_db.record_manual_attendance_correction(
            self.teacher_a, l3, "Aarav Mehta", "Excused", "Medical leave", "Verified note"
        )
        self.assertTrue(ok1)
        ok2, _ = attendance_db.record_manual_attendance_correction(
            self.teacher_a, l4, "Aarav Mehta", "Rejected", "False camera trigger", "Student away"
        )
        self.assertTrue(ok2)

        # Student-scoped overall analytics: 3 AI Present (2 camera, 1 manual Approved), 1 DBMS Rejected->Absent => 3/4 = 75.0%
        aarav_all = attendance_reports.get_attendance_analytics_data(
            self.teacher_a, student_id=self.stu_1, now=self.now_ref
        )
        self.assertEqual(aarav_all["present_absent"]["present"], 3)
        self.assertEqual(aarav_all["present_absent"]["approved"], 1)
        self.assertEqual(aarav_all["present_absent"]["absent"], 1)
        self.assertEqual(aarav_all["summary"]["percentage"], 75.0)
        # At threshold (75.0 == 75.0)
        self.assertEqual(aarav_all["summary"]["attendance_status"], "At threshold")

        # Change teacher threshold to 80.0% -> 75.0% now becomes Low attendance!
        attendance_db.update_teacher_settings(
            self.teacher_a,
            weekly_off_days=[6],
            attendance_shortage_threshold=80.0,
        )
        aarav_80 = attendance_reports.get_attendance_analytics_data(
            self.teacher_a, student_id=self.stu_1, now=self.now_ref
        )
        self.assertEqual(aarav_80["threshold"], 80.0)
        self.assertEqual(aarav_80["summary"]["attendance_status"], "Low attendance")

        # Filter by subject="AI" -> keeps both AI and DBMS in available_subjects, filters metrics to AI only (100%)
        aarav_ai = attendance_reports.get_attendance_analytics_data(
            self.teacher_a, student_id=self.stu_1, subject="AI", now=self.now_ref
        )
        self.assertEqual(aarav_ai["available_subjects"], ["AI", "DBMS"])
        self.assertEqual(aarav_ai["summary"]["eligible_lectures"], 3)
        self.assertEqual(aarav_ai["summary"]["attended"], 3)
        self.assertEqual(aarav_ai["summary"]["percentage"], 100.0)
        self.assertEqual([s["subject"] for s in aarav_ai["subject_wise"]], ["AI"])

        # Filter by date_from="2026-12-05", date_to="2026-12-10" -> l3 (Present) and l4 (Absent) -> 1/2 = 50%
        aarav_range = attendance_reports.get_attendance_analytics_data(
            self.teacher_a,
            student_id=self.stu_1,
            date_from="2026-12-05",
            date_to="2026-12-10",
            now=self.now_ref,
        )
        self.assertEqual(aarav_range["summary"]["eligible_lectures"], 2)
        self.assertEqual(aarav_range["summary"]["attended"], 1)
        self.assertEqual(aarav_range["summary"]["absent"], 1)
        self.assertEqual(aarav_range["summary"]["percentage"], 50.0)

    def test_routes_authorization_validation_and_existing_exports(self):
        l1 = attendance_db.create_lecture(
            self.teacher_a, "B.Voc Software Development", "III", "AI",
            "2026-12-07", "09:00", "10:00", "AI-Dec07", session_status="Completed"
        )
        attendance_db.record_lecture_attendance(
            self.teacher_a, l1, "Aarav Mehta", now=datetime(2026, 12, 7, 9, 2, 0)
        )

        # Unauthenticated requests blocked
        anon_client = facetrack_app.app.test_client()
        self.assertEqual(anon_client.get("/analytics", follow_redirects=False).status_code, 302)
        self.assertEqual(anon_client.get(f"/api/students/{self.stu_1}/analytics").status_code, 401)
        self.assertEqual(anon_client.get("/api/reports/analytics").status_code, 401)

        # Teacher B cannot view Teacher A's student detail or analytics
        client_b = self._login("teacher_b_graphs")
        res_b_stu = client_b.get(f"/api/students/{self.stu_1}/analytics")
        self.assertEqual(res_b_stu.status_code, 404)

        res_b_rep_stu = client_b.get(f"/api/reports/analytics?student_id={self.stu_1}")
        self.assertEqual(res_b_rep_stu.status_code, 404)

        res_b_page_stu = client_b.get(f"/analytics?student_id={self.stu_1}")
        self.assertEqual(res_b_page_stu.status_code, 404)

        res_b_rep_lec = client_b.get(f"/api/reports/analytics?lecture_id={l1}")
        self.assertEqual(res_b_rep_lec.status_code, 404)

        res_b_html = client_b.get(f"/students/{self.stu_1}", follow_redirects=False)
        self.assertEqual(res_b_html.status_code, 302)

        chart_ids = (
            "chartMonthlyAttendance",
            "chartWeeklyAttendance",
            "chartSubjectAttendance",
            "chartStudentAttendance",
        )

        # Teacher A authorized checks: dedicated /analytics page hosts the 4 redesigned sections + active nav
        client_a = self._login("teacher_a_graphs")
        page_analytics = client_a.get("/analytics?date_from=2026-12-01&date_to=2026-12-15&subject=AI")
        self.assertEqual(page_analytics.status_code, 200)
        html_analytics = page_analytics.get_data(as_text=True)
        self.assertIn("attendanceAnalyticsRoot", html_analytics)
        self.assertIn("analyticsPageFilterForm", html_analytics)
        self.assertIn("Graphs &amp; Analytics", html_analytics)
        self.assertIn('href="/analytics" class="nav-link active"', html_analytics)
        self.assertIn("Monthly Attendance", html_analytics)
        self.assertIn("Weekly Attendance", html_analytics)
        self.assertIn("Subject-wise Attendance", html_analytics)
        self.assertIn("Student-wise Attendance", html_analytics)
        self.assertIn("analyticsMonthSelect", html_analytics)
        self.assertIn("analyticsStudentSelect", html_analytics)
        self.assertIn("Aarav Mehta", html_analytics)
        self.assertNotIn("Rohan Kulkarni", html_analytics)
        self.assertNotIn("Shortage threshold:", html_analytics)
        for chart_id in chart_ids:
            self.assertIn(chart_id, html_analytics)

        # Filtered /analytics by student_id pre-populates student analytics cleanly
        page_analytics_stu = client_a.get(f"/analytics?student_id={self.stu_1}&subject=AI")
        self.assertEqual(page_analytics_stu.status_code, 200)
        html_analytics_stu = page_analytics_stu.get_data(as_text=True)
        self.assertIn(f'value="{self.stu_1}" selected', html_analytics_stu)
        self.assertIn("analyticsInitialStudentData", html_analytics_stu)

        # Student Detail retains profile & attendance table without the analytics charts
        page_stu = client_a.get(f"/students/{self.stu_1}")
        self.assertEqual(page_stu.status_code, 200)
        html_stu = page_stu.get_data(as_text=True)
        self.assertIn("Subject-Wise Summary", html_stu)
        self.assertIn("Date-Wise Lecture Attendance", html_stu)
        self.assertNotIn("attendanceAnalyticsRoot", html_stu)
        for chart_id in chart_ids:
            self.assertNotIn(chart_id, html_stu)

        # Reports page retains tables & exports without the analytics charts
        page_rep = client_a.get("/reports?report_type=weekly&week_start=2026-12-07")
        self.assertEqual(page_rep.status_code, 200)
        html_rep = page_rep.get_data(as_text=True)
        self.assertIn("Weekly Attendance Report", html_rep)
        self.assertIn("reportsExportCsvBtn", html_rep)
        self.assertIn("reportsExportPdfBtn", html_rep)
        self.assertNotIn("attendanceAnalyticsRoot", html_rep)
        for chart_id in chart_ids:
            self.assertNotIn(chart_id, html_rep)

        # API happy paths
        api_stu = client_a.get(f"/api/students/{self.stu_1}/analytics?subject=AI&date_from=2026-12-01&date_to=2026-12-15")
        self.assertEqual(api_stu.status_code, 200)
        payload_stu = api_stu.get_json()
        self.assertTrue(payload_stu["ok"])
        self.assertEqual(payload_stu["summary"]["attended"], 1)
        self.assertEqual(payload_stu["present_absent"]["present"], 1)

        api_rep = client_a.get("/api/reports/analytics?report_type=weekly&week_start=2026-12-07&subject=AI")
        self.assertEqual(api_rep.status_code, 200)
        payload_rep = api_rep.get_json()
        self.assertTrue(payload_rep["ok"])
        self.assertEqual(payload_rep["present_absent"]["present"], 1)
        self.assertEqual(payload_rep["present_absent"]["absent"], 1)

        # Invalid dates & invalid filter values -> 400 cleanly
        for bad_url in (
            "/analytics?date_from=invalid-date",
            "/analytics?date_from=2026-12-10&date_to=2026-12-01",
            "/api/reports/analytics?date_from=invalid-date",
            "/api/reports/analytics?date_from=2026-12-10&date_to=2026-12-01",
            "/api/reports/analytics?student_id=abc",
            "/api/reports/analytics?lecture_id=not_int",
            "/api/reports/analytics?report_type=invalid_mode",
            "/api/reports/analytics?year=1800&month=5",
            "/api/reports/analytics?year=2026&month=15",
            f"/api/students/{self.stu_1}/analytics?date_from=2026-13-01",
            f"/api/students/{self.stu_1}/analytics?date_from=2026-12-10&date_to=2026-12-05",
        ):
            bad_resp = client_a.get(bad_url)
            self.assertEqual(bad_resp.status_code, 400, f"Expected 400 for {bad_url}")

        bad_html = client_a.get(f"/students/{self.stu_1}?date_from=bad-date")
        self.assertEqual(bad_html.status_code, 400)

        # Existing CSV and PDF exports remain fully functional
        csv_resp = client_a.get("/reports/export.csv?report_type=weekly&week_start=2026-12-07")
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn("Weekly Attendance Report", csv_resp.get_data(as_text=True))

        pdf_resp = client_a.get("/reports/export.pdf?report_type=weekly&week_start=2026-12-07")
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertTrue(pdf_resp.data.startswith(b"%PDF"))


if __name__ == "__main__":
    unittest.main()
