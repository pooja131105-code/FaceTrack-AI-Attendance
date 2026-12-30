import io
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import app as facetrack_app
import attendance_db
import sface_service


class _FakeCamera:
    def __init__(self, opened=True):
        self._opened = opened
        self.released = False

    def isOpened(self):
        return self._opened

    def read(self):
        return False, None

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


class AttendanceHistoryTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmpdir.name)

        self.orig_db = attendance_db.DB_NAME
        self.orig_unknown_dir = attendance_db.UNKNOWN_FACES_DIR
        self.orig_tt_uploads = attendance_db.TIMETABLE_UPLOADS_DIR

        attendance_db.DB_NAME = self.tmp_path / "test_history.db"
        attendance_db.UNKNOWN_FACES_DIR = self.tmp_path / "unknown_faces"
        attendance_db.TIMETABLE_UPLOADS_DIR = self.tmp_path / "timetable_uploads"
        attendance_db.create_database()

        facetrack_app.app.config["TESTING"] = True
        facetrack_app.app.config["DISABLE_BACKGROUND_SCHEDULER"] = True
        facetrack_app.app.config["DISABLE_RATE_LIMIT"] = True

        self.teacher_id = attendance_db.create_teacher(
            full_name="Prof. Monika Parekh",
            username="monika_hist",
            password="Password123!",
            subject="Machine Learning",
            class_name="B.Voc Software Development",
            division="III",
        )
        self.other_teacher_id = attendance_db.create_teacher(
            full_name="Other Teacher",
            username="other_hist",
            password="Password123!",
            subject="Networking",
            class_name="B.Voc Software Development",
            division="II",
        )

        self.stu_asha = attendance_db.add_student_for_teacher(
            self.teacher_id, "Asha Patil", "101", "B.Voc Software Development", "III"
        )
        self.stu_bina = attendance_db.add_student_for_teacher(
            self.teacher_id, "Bina Joshi", "102", "B.Voc Software Development", "III"
        )
        self.stu_chetan = attendance_db.add_student_for_teacher(
            self.teacher_id, "Chetan Kale", "103", "B.Voc Software Development", "III"
        )
        self.stu_formula = attendance_db.add_student_for_teacher(
            self.teacher_id, "=SUM(A1)", "104", "B.Voc Software Development", "III"
        )

        # Seed rich multi-month, multi-week, multi-status lectures
        # 1. Previous month: 2026-11-30 (Monday)
        self.lec_nov = attendance_db.create_lecture(
            self.teacher_id, "B.Voc Software Development", "III", "Cloud Computing",
            "2026-11-30", "09:00", "10:00", "CC-Nov30", session_status="Completed"
        )
        attendance_db.record_lecture_attendance(
            self.teacher_id, self.lec_nov, "Asha Patil", now=datetime(2026, 11, 30, 9, 2, 0)
        )

        # 2. Prior week Sunday: 2026-12-06
        self.lec_dec06 = attendance_db.create_lecture(
            self.teacher_id, "B.Voc Software Development", "III", "Machine Learning",
            "2026-12-06", "10:00", "11:00", "ML-Dec06", session_status="Completed"
        )
        attendance_db.record_lecture_attendance(
            self.teacher_id, self.lec_dec06, "Bina Joshi", now=datetime(2026, 12, 6, 10, 4, 0)
        )

        # 3. Same week Monday: 2026-12-07 (Completed)
        self.lec_dec07 = attendance_db.create_lecture(
            self.teacher_id, "B.Voc Software Development", "III", "Machine Learning",
            "2026-12-07", "09:00", "10:00", "ML-Dec07", session_status="Completed"
        )
        attendance_db.record_lecture_attendance(
            self.teacher_id, self.lec_dec07, "Asha Patil", now=datetime(2026, 12, 7, 9, 1, 0)
        )

        # 4. Mid-week Thursday: 2026-12-10 (Completed with Present, Late, Approved, Absent)
        self.lec_dec10 = attendance_db.create_lecture(
            self.teacher_id, "B.Voc Software Development", "III", "Artificial Intelligence",
            "2026-12-10", "09:00", "10:00", "AI-Dec10", session_status="Completed"
        )
        attendance_db.record_lecture_attendance(
            self.teacher_id, self.lec_dec10, "Asha Patil", now=datetime(2026, 12, 10, 9, 2, 0)
        )
        attendance_db.record_lecture_attendance(
            self.teacher_id, self.lec_dec10, "Bina Joshi", now=datetime(2026, 12, 10, 9, 18, 0)  # Late (>10m)
        )
        attendance_db.record_manual_attendance_correction(
            self.teacher_id, self.lec_dec10, "Chetan Kale", "Approved", "Verified lab sign-in"
        )
        # =SUM(A1) has no attendance and no review -> Absent (lecture Completed & ended)

        # 5. Yesterday Friday: 2026-12-11 (Missed lecture: no camera records -> Pending, NOT Absent)
        self.lec_dec11_missed = attendance_db.create_lecture(
            self.teacher_id, "B.Voc Software Development", "III", "Big Data",
            "2026-12-11", "11:00", "12:00", "BD-Dec11", session_status="Scheduled"
        )

        # 6. Target default day Saturday: 2026-12-12
        # Lecture 6a: Completed at 08:00-09:00 with Present, Late, Needs Review, and manual Rejected (Absent)
        self.lec_dec12_done = attendance_db.create_lecture(
            self.teacher_id, "B.Voc Software Development", "III", "Machine Learning",
            "2026-12-12", "08:00", "09:00", "ML-Dec12-0800", session_status="Completed"
        )
        attendance_db.record_lecture_attendance(
            self.teacher_id, self.lec_dec12_done, "Asha Patil", now=datetime(2026, 12, 12, 8, 2, 0)
        )
        attendance_db.record_lecture_attendance(
            self.teacher_id, self.lec_dec12_done, "Bina Joshi", now=datetime(2026, 12, 12, 8, 16, 0)  # Late
        )
        attendance_db.create_review_request(
            self.teacher_id, "Chetan Kale", "2026-12-12", "camera_miss", "Present",
            "Seated behind pillar", lecture_id=self.lec_dec12_done, roll_number="103"
        )
        attendance_db.record_manual_attendance_correction(
            self.teacher_id, self.lec_dec12_done, "=SUM(A1)", "Rejected", "Not in class"
        )

        # Lecture 6b: Cancelled on 2026-12-12 (must NOT generate phantom Pending rows)
        self.lec_dec12_cancelled = attendance_db.create_lecture(
            self.teacher_id, "B.Voc Software Development", "III", "Cancelled Seminar",
            "2026-12-12", "13:00", "14:00", "CAN-Dec12", session_status="Cancelled"
        )

        # Lecture 6c: Scheduled later on 2026-12-12 (future at 10:00 IST -> Pending)
        self.lec_dec12_future = attendance_db.create_lecture(
            self.teacher_id, "B.Voc Software Development", "III", "Deep Learning",
            "2026-12-12", "15:00", "16:00", "DL-Dec12-1500", session_status="Scheduled"
        )

        # 7. Next week Monday: 2026-12-14 (outside week of 2026-12-12)
        self.lec_dec14 = attendance_db.create_lecture(
            self.teacher_id, "B.Voc Software Development", "III", "Machine Learning",
            "2026-12-14", "09:00", "10:00", "ML-Dec14", session_status="Completed"
        )
        attendance_db.record_lecture_attendance(
            self.teacher_id, self.lec_dec14, "Asha Patil", now=datetime(2026, 12, 14, 9, 3, 0)
        )

        # 8. Next month: 2027-01-02 (outside December 2026)
        self.lec_jan = attendance_db.create_lecture(
            self.teacher_id, "B.Voc Software Development", "III", "Machine Learning",
            "2027-01-02", "09:00", "10:00", "ML-Jan02", session_status="Completed"
        )
        attendance_db.record_lecture_attendance(
            self.teacher_id, self.lec_jan, "Asha Patil", now=datetime(2027, 1, 2, 9, 3, 0)
        )

        # 9. Other teacher's lecture (for authorization isolation checks)
        self.other_lec_id = attendance_db.create_lecture(
            self.other_teacher_id, "B.Voc Software Development", "II", "Networking",
            "2026-12-12", "09:00", "10:00", "NET-Dec12", session_status="Completed"
        )

    def tearDown(self):
        attendance_db.DB_NAME = self.orig_db
        attendance_db.UNKNOWN_FACES_DIR = self.orig_unknown_dir
        attendance_db.TIMETABLE_UPLOADS_DIR = self.orig_tt_uploads
        os.environ.pop("FACETRACK_PUBLIC_ONLY_HOSTS", None)
        self.tmpdir.cleanup()

    def _login_client(self, teacher_id):
        client = facetrack_app.app.test_client()
        with client.session_transaction() as sess:
            sess["teacher_id"] = teacher_id
            sess["_csrf_token"] = f"csrf-{teacher_id}"
        return client, f"csrf-{teacher_id}"

    def test_default_selection_and_ist_timezone_single_day(self):
        client, _ = self._login_client(self.teacher_id)
        # 2026-12-11 20:00 UTC == 2026-12-12 01:30 IST (Wait: simulate 2026-12-12 10:30 IST via UTC 05:00)
        utc_now = datetime(2026, 12, 12, 5, 0, 0, tzinfo=timezone.utc)
        fixed_ist = attendance_db.ist_now(utc_now)
        self.assertEqual(fixed_ist, datetime(2026, 12, 12, 10, 30, 0))

        with patch("app.ist_now", return_value=fixed_ist):
            page = client.get("/history")
            self.assertEqual(page.status_code, 200)
            html = page.get_data(as_text=True)
            self.assertIn('value="2026-12-12"', html)
            self.assertIn("Showing single day:", html)
            # Cancelled lecture must NOT generate attendance rows in results container
            results_html = html.split('id="historyResultsContainer"', 1)[1]
            self.assertNotIn("Cancelled Seminar", results_html)

            api_resp = client.get("/api/history")
            self.assertEqual(api_resp.status_code, 200)
            data = api_resp.get_json()
            self.assertTrue(data["ok"])
            self.assertEqual(data["filters"]["period"], "day")
            self.assertEqual(data["filters"]["date"], "2026-12-12")
            self.assertEqual(data["filters"]["status"], "all")
            self.assertFalse(any(r["subject"] == "Cancelled Seminar" for r in data["records"]))
            # 4 students in lec_dec12_done + 4 Pending in lec_dec12_future = 8 records
            self.assertEqual(data["summary"]["total"], 8)
            self.assertEqual(data["summary"]["present"], 1)       # Asha
            self.assertEqual(data["summary"]["late"], 1)          # Bina
            self.assertEqual(data["summary"]["needs_review"], 1)  # Chetan
            self.assertEqual(data["summary"]["absent"], 1)        # =SUM(A1) Rejected
            self.assertEqual(data["summary"]["pending"], 4)       # lec_dec12_future
            self.assertEqual(data["summary"]["attended"], 2)

    def test_weekly_monthly_and_custom_range_boundaries(self):
        client, _ = self._login_client(self.teacher_id)
        fixed_ist = datetime(2026, 12, 12, 10, 30, 0)

        with patch("app.ist_now", return_value=fixed_ist):
            # Week containing Saturday 2026-12-12 is Monday 2026-12-07 .. Sunday 2026-12-13
            week_resp = client.get("/api/history?period=week&date=2026-12-12")
            self.assertEqual(week_resp.status_code, 200)
            wdata = week_resp.get_json()
            self.assertEqual(wdata["filters"]["date_from"], "2026-12-07")
            self.assertEqual(wdata["filters"]["date_to"], "2026-12-13")
            dates_in_week = {g["date"] for g in wdata["grouped_days"]}
            self.assertEqual(dates_in_week, {"2026-12-07", "2026-12-10", "2026-12-11", "2026-12-12"})
            self.assertNotIn("2026-12-06", dates_in_week)
            self.assertNotIn("2026-12-14", dates_in_week)

            # Missed lecture on 2026-12-11 must show Pending, NEVER Absent!
            dec11_grp = next(g for g in wdata["grouped_days"] if g["date"] == "2026-12-11")
            self.assertEqual(dec11_grp["summary"]["absent"], 0)
            self.assertEqual(dec11_grp["summary"]["pending"], 4)
            self.assertEqual(dec11_grp["summary"]["missing_camera_pending"], 4)

            # Month for 2026-12-12 is 2026-12-01 .. 2026-12-31
            month_resp = client.get("/api/history?period=month&date=2026-12-12&per_page=100")
            self.assertEqual(month_resp.status_code, 200)
            mdata = month_resp.get_json()
            self.assertEqual(mdata["filters"]["date_from"], "2026-12-01")
            self.assertEqual(mdata["filters"]["date_to"], "2026-12-31")
            dates_in_month = {g["date"] for g in mdata["grouped_days"]}
            self.assertIn("2026-12-06", dates_in_month)
            self.assertIn("2026-12-14", dates_in_month)
            self.assertNotIn("2026-11-30", dates_in_month)
            self.assertNotIn("2027-01-02", dates_in_month)

            # Custom date range 2026-12-07 .. 2026-12-10
            cust_resp = client.get("/api/history?period=custom&date_from=2026-12-07&date_to=2026-12-10")
            self.assertEqual(cust_resp.status_code, 200)
            cdata = cust_resp.get_json()
            dates_in_custom = {g["date"] for g in cdata["grouped_days"]}
            self.assertEqual(dates_in_custom, {"2026-12-07", "2026-12-10"})

    def test_status_student_subject_lecture_filters_and_summary_consistency(self):
        client, _ = self._login_client(self.teacher_id)
        fixed_ist = datetime(2026, 12, 12, 10, 30, 0)

        with patch("app.ist_now", return_value=fixed_ist):
            # Status filter: Late on 2026-12-12
            r_late = client.get("/api/history?period=day&date=2026-12-12&status=Late").get_json()
            self.assertEqual(r_late["summary"]["total"], 1)
            self.assertEqual(r_late["summary"]["late"], 1)
            self.assertEqual(r_late["records"][0]["student_name"], "Bina Joshi")

            # Status alias: review -> Needs Review
            r_rev = client.get("/api/history?period=day&date=2026-12-12&status=review").get_json()
            self.assertEqual(r_rev["summary"]["total"], 1)
            self.assertEqual(r_rev["summary"]["needs_review"], 1)
            self.assertEqual(r_rev["records"][0]["student_name"], "Chetan Kale")

            # Status filter: Approved in custom range
            r_app = client.get(
                "/api/history?period=custom&date_from=2026-12-10&date_to=2026-12-12&status=Approved"
            ).get_json()
            self.assertEqual(r_app["summary"]["total"], 1)
            self.assertEqual(r_app["summary"]["approved"], 1)
            self.assertEqual(r_app["records"][0]["student_name"], "Chetan Kale")
            self.assertEqual(r_app["records"][0]["source"], "Manual Correction")

            # Student roll number search ("102" -> Bina Joshi)
            r_roll = client.get("/api/history?period=day&date=2026-12-12&q=102").get_json()
            self.assertEqual(r_roll["summary"]["total"], 2)  # ML 08:00 Late + DL 15:00 Pending
            self.assertTrue(all(rec["roll_number"] == "102" for rec in r_roll["records"]))

            # Subject filter ("Artificial Intelligence" in week)
            r_subj = client.get("/api/history?period=week&date=2026-12-12&subject=Artificial%20Intelligence").get_json()
            self.assertEqual(r_subj["summary"]["total"], 4)
            self.assertTrue(all(rec["subject"] == "Artificial Intelligence" for rec in r_subj["records"]))

            # Specific lecture filter
            r_lec = client.get(f"/api/history?period=day&date=2026-12-12&lecture_id={self.lec_dec12_done}").get_json()
            self.assertEqual(r_lec["summary"]["total"], 4)
            self.assertTrue(all(rec["lecture_id"] == self.lec_dec12_done for rec in r_lec["records"]))

            # Unauthorized other teacher lecture must be rejected
            unauth_lec = client.get(f"/api/history?period=day&date=2026-12-12&lecture_id={self.other_lec_id}")
            self.assertEqual(unauth_lec.status_code, 404)

            # Lecture detail endpoint works for owner and rejects other teacher
            det_ok = client.get(f"/api/lectures/{self.lec_dec12_done}/detail")
            self.assertEqual(det_ok.status_code, 200)
            self.assertEqual(det_ok.get_json()["summary"]["total_students"], 4)
            det_bad = client.get(f"/api/lectures/{self.other_lec_id}/detail")
            self.assertEqual(det_bad.status_code, 404)

    def test_empty_results_pagination_and_invalid_inputs_no_500(self):
        client, _ = self._login_client(self.teacher_id)
        fixed_ist = datetime(2026, 12, 12, 10, 30, 0)

        with patch("app.ist_now", return_value=fixed_ist):
            # Empty result renders cleanly with 200 and helpful empty state
            empty_page = client.get("/history?period=day&date=2026-12-25")
            self.assertEqual(empty_page.status_code, 200)
            self.assertIn("No attendance history matched your filters", empty_page.get_data(as_text=True))

            # Pagination on month (per_page=10)
            p1 = client.get("/api/history?period=month&date=2026-12-12&per_page=10&page=1").get_json()
            p2 = client.get("/api/history?period=month&date=2026-12-12&per_page=10&page=2").get_json()
            self.assertEqual(len(p1["records"]), 10)
            self.assertGreater(p1["pagination"]["total_records"], 10)
            self.assertEqual(p2["pagination"]["page"], 2)
            self.assertNotEqual(p1["records"], p2["records"])

            # Invalid dates, periods, statuses, reversed ranges return 400 (never 500)
            bad_urls = [
                "/history?period=day&date=2026-99-99",
                "/history?period=day&date=not-a-date",
                "/history?period=yearly&date=2026-12-12",
                "/history?period=custom",
                "/history?period=custom&date_from=2026-12-15&date_to=2026-12-10",
                "/history?period=day&date=2026-12-12&status=invented_status",
                "/api/history?period=day&date=2026-02-30",
                "/api/history?period=custom&date_from=2026-12-15&date_to=2026-12-10",
                "/history/export.csv?period=day&date=invalid",
                "/history/export.csv?period=custom&date_from=2026-12-20&date_to=2026-12-01",
                "/history/export.pdf?period=day&date=2026-13-01",
                "/history/export.pdf?period=custom",
            ]
            for url in bad_urls:
                resp = client.get(url)
                self.assertEqual(resp.status_code, 400, f"Expected 400 for {url}, got {resp.status_code}")

    def test_filtered_csv_and_pdf_exports_and_security(self):
        client, _ = self._login_client(self.teacher_id)
        fixed_ist = datetime(2026, 12, 12, 10, 30, 0)

        with patch("app.ist_now", return_value=fixed_ist):
            # Filtered CSV export for 2026-12-12, lecture lec_dec12_done
            csv_resp = client.get(
                f"/history/export.csv?period=day&date=2026-12-12&lecture_id={self.lec_dec12_done}"
            )
            self.assertEqual(csv_resp.status_code, 200)
            csv_text = csv_resp.data.decode("utf-8")
            self.assertIn("Asha Patil", csv_text)
            self.assertIn("'=SUM(A1)", csv_text)  # CSV formula injection neutralized
            self.assertNotIn("Deep Learning", csv_text)  # Excluded by lecture filter
            self.assertNotIn("2026-12-10", csv_text)     # Excluded by date filter

            # Filtered PDF export for status=Late on 2026-12-12
            pdf_resp = client.get("/history/export.pdf?period=day&date=2026-12-12&status=Late")
            self.assertEqual(pdf_resp.status_code, 200)
            self.assertTrue(pdf_resp.data.startswith(b"%PDF-1.4"))
            self.assertTrue(pdf_resp.data.rstrip().endswith(b"%%EOF"))

        # Unauthenticated requests blocked
        anon = facetrack_app.app.test_client()
        self.assertEqual(anon.get("/history").status_code, 302)
        self.assertEqual(anon.get("/api/history").status_code, 401)
        self.assertEqual(anon.get("/history/export.csv").status_code, 302)
        self.assertEqual(anon.get("/history/export.pdf").status_code, 302)

        # Public enroll-only host isolation blocks history endpoints
        os.environ["FACETRACK_PUBLIC_ONLY_HOSTS"] = "enroll.example.com"
        for blocked in ["/history", "/api/history", "/history/export.csv", "/history/export.pdf"]:
            r = client.get(blocked, base_url="https://enroll.example.com")
            self.assertEqual(r.status_code, 403)

    def test_auto_camera_scheduler_and_attendance_recording_regression(self):
        clock = {"now": datetime(2026, 12, 12, 15, 5, 0)}  # During lec_dec12_future (15:00-16:00)
        cameras = []

        def cam_factory():
            cam = _FakeCamera(opened=True)
            cameras.append(cam)
            return cam

        mgr = sface_service.RecognitionManager(
            camera_factory=cam_factory,
            now_fn=lambda: clock["now"],
            unknown_faces_dir=self.tmp_path / "unknown_faces",
            embeddings_path=self.tmp_path / "sface_embeddings.pkl",
            tracker_factory=lambda: (_FakeTracker(), None),
        )
        try:
            started = mgr.run_scheduler_tick()
            self.assertTrue(started)
            st = mgr.get_status(self.teacher_id)
            self.assertEqual(st["status"], "Running")
            self.assertEqual(st["lecture_id"], self.lec_dec12_future)

            # Recording attendance during active lecture works and updates history
            rec_res = attendance_db.record_lecture_attendance(
                self.teacher_id, self.lec_dec12_future, "Asha Patil", now=clock["now"]
            )
            self.assertTrue(rec_res["ok"])

            # End of lecture at 16:00 stops camera cleanly and marks lecture Completed
            clock["now"] = datetime(2026, 12, 12, 16, 0, 0)
            mgr.run_scheduler_tick()
            self.assertEqual(mgr.get_status(self.teacher_id)["status"], "Stopped")
            self.assertTrue(all(c.released for c in cameras))

            rows = attendance_db.get_teacher_attendance_history(
                self.teacher_id,
                lecture_id=self.lec_dec12_future,
                date_from="2026-12-12",
                date_to="2026-12-12",
                now=clock["now"],
            )
            by_name = {r["student_name"]: r for r in rows}
            self.assertEqual(by_name["Asha Patil"]["status"], "Present")
            self.assertEqual(by_name["Bina Joshi"]["status"], "Absent")
        finally:
            mgr.shutdown()


if __name__ == "__main__":
    unittest.main()
