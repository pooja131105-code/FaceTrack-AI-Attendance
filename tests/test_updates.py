import io
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import cv2
import numpy as np
from PIL import Image

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import attendance_db
import sface_service
import app as facetrack_app


class FakeCamera:
    """Minimal mock camera returning a blank frame without opening hardware."""

    def __init__(self, opened=True, read_ok=True):
        self._opened = opened
        self._read_ok = read_ok
        self.released = False

    def isOpened(self):
        return self._opened

    def read(self):
        if not self._opened or not self._read_ok:
            return False, None
        frame = np.zeros((240, 320, 3), dtype=np.uint8)
        return True, frame

    def release(self):
        self.released = True


class FakeTracker:
    """Minimal tracker returning pre-configured student matches once per frame."""

    def __init__(self, matches=None):
        self._matches = list(matches or [])
        self.current_unknown_count = 0
        self.current_unknown_tracks = []
        self.pending_unknown_captures = []

    def process_frame(self, frame):
        return list(self._matches)

    def update_templates(self, new_templates):
        pass


class FaceTrackUpdatesTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmpdir.name)
        self.orig_db = attendance_db.DB_NAME
        self.orig_unknown_dir = attendance_db.UNKNOWN_FACES_DIR
        self.orig_dataset = facetrack_app.app.config.get("DATASET_DIR")
        self.orig_emb = sface_service.recognition_manager._embeddings_path
        self.orig_mgr_unknown = sface_service.recognition_manager._unknown_faces_dir

        self.test_db = self.tmp_path / "test_facetrack.db"
        attendance_db.DB_NAME = self.test_db
        attendance_db.UNKNOWN_FACES_DIR = self.tmp_path / "unknown_faces"
        attendance_db.create_database()

        self.dataset_dir = self.tmp_path / "dataset"
        self.dataset_dir.mkdir(parents=True, exist_ok=True)
        self.embeddings_path = self.tmp_path / "sface_embeddings.pkl"

        facetrack_app.app.config["TESTING"] = True
        facetrack_app.app.config["DISABLE_BACKGROUND_SCHEDULER"] = True
        facetrack_app.app.config["DISABLE_RATE_LIMIT"] = True
        facetrack_app.app.config["DATASET_DIR"] = self.dataset_dir
        facetrack_app.app.config.pop("PUBLIC_BASE_URL", None)

        sface_service.recognition_manager._embeddings_path = self.embeddings_path
        sface_service.recognition_manager._unknown_faces_dir = self.tmp_path / "unknown_faces"

        self.teacher_id = attendance_db.create_teacher(
            full_name="Test Teacher",
            username="teacher1",
            password="Password123!",
            subject="Machine Learning",
            class_name="B.Voc Software Development",
            division="III",
        )
        self.s1_id = attendance_db.add_student_for_teacher(
            self.teacher_id, "Pooja Mane", "326", "B.Voc Software Development", "III"
        )
        self.s2_id = attendance_db.add_student_for_teacher(
            self.teacher_id, "Sanika Jadhav", "344", "B.Voc Software Development", "III"
        )
        self.s3_id = attendance_db.add_student_for_teacher(
            self.teacher_id, "Pranali Phalke", "328", "B.Voc Software Development", "III"
        )

    def tearDown(self):
        attendance_db.DB_NAME = self.orig_db
        attendance_db.UNKNOWN_FACES_DIR = self.orig_unknown_dir
        if self.orig_dataset is None:
            facetrack_app.app.config.pop("DATASET_DIR", None)
        else:
            facetrack_app.app.config["DATASET_DIR"] = self.orig_dataset
        sface_service.recognition_manager._embeddings_path = self.orig_emb
        sface_service.recognition_manager._unknown_faces_dir = self.orig_mgr_unknown
        os.environ.pop("FACETRACK_PUBLIC_ONLY_HOSTS", None)
        os.environ.pop("FACETRACK_PUBLIC_BASE_URL", None)
        self.tmpdir.cleanup()

    def test_ist_timezone_and_daily_timetable_no_duplicates(self):
        # Convert a UTC datetime (02:30 UTC == 08:00 IST) to IST naive
        utc_dt = datetime(2026, 12, 7, 2, 30, 0, tzinfo=timezone.utc)
        ist_dt = attendance_db.ist_now(utc_dt)
        self.assertEqual(ist_dt, datetime(2026, 12, 7, 8, 0, 0))

        first = attendance_db.ensure_daily_timetable_lectures(
            teacher_id=self.teacher_id, target_date="2026-12-07", now=ist_dt
        )
        self.assertEqual(len(first["created"]), 7)
        self.assertEqual(first["skipped"], 0)
        slots = [(l["slot_label"], l["start_time"], l["end_time"]) for l in first["created"]]
        self.assertEqual(
            slots,
            [
                ("Lecture 1", "08:00", "09:00"),
                ("Lecture 2", "09:00", "10:00"),
                ("Lecture 3", "10:00", "11:00"),
                ("Lecture 4", "11:00", "12:00"),
                ("Lecture 5", "12:00", "13:00"),
                ("Lecture 6", "13:00", "14:00"),
                ("Lecture 7", "14:00", "15:00"),
            ],
        )

        # Repeated initialization on same day creates 0 duplicates
        second = attendance_db.ensure_daily_timetable_lectures(
            teacher_id=self.teacher_id, target_date="2026-12-07", now=ist_dt
        )
        self.assertEqual(len(second["created"]), 0)
        self.assertEqual(second["skipped"], 7)

    def test_scheduler_full_day_transitions_8am_to_3pm_with_test_clock(self):
        clock = {"now": datetime(2026, 12, 7, 7, 55, 0)}
        cameras = []

        def cam_factory():
            cam = FakeCamera(opened=True, read_ok=True)
            cameras.append(cam)
            return cam

        mgr = sface_service.RecognitionManager(
            camera_factory=cam_factory,
            now_fn=lambda: clock["now"],
            unknown_faces_dir=self.tmp_path / "unknown_faces",
            embeddings_path=self.embeddings_path,
            tracker_factory=lambda: (FakeTracker(), None),
        )
        try:
            # 07:55 AM: creates daily timetable, does NOT start camera before 8:00 AM
            started = mgr.run_scheduler_tick()
            self.assertFalse(started)
            self.assertEqual(mgr.get_status(self.teacher_id)["status"], "Not Started")

            lectures = attendance_db.list_lectures_for_teacher(
                self.teacher_id, lecture_date="2026-12-07"
            )
            self.assertEqual(len(lectures), 7)

            expected_windows = [
                ("08:00", "09:00", "Lecture 1"),
                ("09:00", "10:00", "Lecture 2"),
                ("10:00", "11:00", "Lecture 3"),
                ("11:00", "12:00", "Lecture 4"),
                ("12:00", "13:00", "Lecture 5"),
                ("13:00", "14:00", "Lecture 6"),
                ("14:00", "15:00", "Lecture 7"),
            ]

            prev_lecture_id = None
            for idx, (s_time, e_time, label) in enumerate(expected_windows):
                hh, mm = map(int, s_time.split(":"))
                clock["now"] = datetime(2026, 12, 7, hh, mm, 0)
                ok = mgr.run_scheduler_tick()
                self.assertTrue(ok, f"Expected auto-start at {s_time} for {label}")
                st = mgr.get_status(self.teacher_id)
                self.assertEqual(st["status"], "Running")
                self.assertTrue(st["auto_started"])
                active_lec = attendance_db.get_lecture_for_teacher(
                    self.teacher_id, st["lecture_id"], now=clock["now"]
                )
                self.assertEqual(active_lec["slot_label"], label)

                if prev_lecture_id is not None:
                    prev_lec = attendance_db.get_lecture_for_teacher(
                        self.teacher_id, prev_lecture_id, now=clock["now"]
                    )
                    self.assertEqual(prev_lec["session_status"], "Completed")
                prev_lecture_id = st["lecture_id"]

            # 03:00 PM: stop recognition automatically and mark Lecture 7 Completed
            clock["now"] = datetime(2026, 12, 7, 15, 0, 0)
            res = mgr.run_scheduler_tick()
            self.assertFalse(res)
            self.assertEqual(mgr.get_status(self.teacher_id)["status"], "Stopped")
            last_lec = attendance_db.get_lecture_for_teacher(
                self.teacher_id, prev_lecture_id, now=clock["now"]
            )
            self.assertEqual(last_lec["session_status"], "Completed")
            self.assertTrue(all(c.released for c in cameras))
        finally:
            mgr.shutdown()

    def test_scheduler_single_thread_and_downtime_camera_unavailable(self):
        clock = {"now": datetime(2026, 12, 7, 8, 10, 0)}
        mgr = sface_service.RecognitionManager(
            camera_factory=lambda: FakeCamera(opened=False),
            now_fn=lambda: clock["now"],
            unknown_faces_dir=self.tmp_path / "unknown_faces",
            embeddings_path=self.embeddings_path,
            tracker_factory=lambda: (FakeTracker(), None),
        )
        try:
            # Verify ensure_scheduler_started spawns at most 1 thread across repeated calls
            mgr.ensure_scheduler_started()
            t1 = mgr._scheduler_thread
            mgr.ensure_scheduler_started()
            t2 = mgr._scheduler_thread
            self.assertIs(t1, t2)
            # Stop background loop so we can drive ticks deterministically
            mgr._scheduler_stop_event.set()
            t1.join(timeout=2.0)
            self.assertFalse(t1.is_alive(), "Scheduler thread did not stop cleanly")

            # Camera unavailable -> Failed, no fabricated attendance
            ok = mgr.run_scheduler_tick()
            self.assertFalse(ok)
            st = mgr.get_status(self.teacher_id)
            self.assertEqual(st["camera_health"], "Error")
            self.assertTrue(
                any(entry["action"] == "camera_open_failed" for entry in st["health_logs"])
            )
            audit_logs = attendance_db.list_audit_logs_for_teacher(self.teacher_id)
            self.assertTrue(
                any(log["action_type"] == "camera_open_failed" for log in audit_logs)
            )
            lectures = attendance_db.list_lectures_for_teacher(
                self.teacher_id, lecture_date="2026-12-07"
            )
            lec1 = next(l for l in lectures if l["slot_label"] == "Lecture 1")
            self.assertEqual(lec1["session_status"], "Failed")
            self.assertIn("Unable to open the configured camera", lec1["status_reason"])
            view1 = attendance_db.get_lecture_attendance_view(
                self.teacher_id, lec1["id"], now=datetime(2026, 12, 7, 9, 5, 0)
            )
            # Failed lecture should not fabricate attendance or falsely mark everyone Absent
            self.assertEqual(view1["summary"]["present"], 0)
            self.assertEqual(view1["summary"]["absent"], 0)

            # Jump clock to 11:10 AM (Lectures 2 & 3 missed while laptop asleep/offline)
            clock["now"] = datetime(2026, 12, 7, 11, 10, 0)
            lec2 = next(l for l in lectures if l["slot_label"] == "Lecture 2")
            lec2_refreshed = attendance_db.get_lecture_for_teacher(
                self.teacher_id, lec2["id"], now=clock["now"]
            )
            self.assertEqual(lec2_refreshed["effective_status"], "Missed")
        finally:
            mgr.shutdown()

    def test_unavailable_camera_scheduler_tick_does_not_hang_and_marks_failed(self):
        clock = {"now": datetime(2026, 12, 7, 8, 15, 0)}
        mgr = sface_service.RecognitionManager(
            camera_factory=lambda: FakeCamera(opened=False),
            now_fn=lambda: clock["now"],
            unknown_faces_dir=self.tmp_path / "unknown_faces",
            embeddings_path=self.embeddings_path,
            tracker_factory=lambda: (FakeTracker(), None),
        )
        try:
            # Drive tick directly on caller thread so start_session failure path runs synchronously
            self.assertFalse(mgr.run_scheduler_tick())
            # Subsequent tick in the same slot skips failed auto-start without hanging
            self.assertFalse(mgr.run_scheduler_tick())

            lectures = attendance_db.list_lectures_for_teacher(
                self.teacher_id, lecture_date="2026-12-07"
            )
            lec1 = next(l for l in lectures if l["slot_label"] == "Lecture 1")
            self.assertEqual(lec1["session_status"], "Failed")
            self.assertIn("Unable to open the configured camera", lec1["status_reason"])

            st = mgr.get_status(self.teacher_id)
            self.assertEqual(st["status"], "Stopped")
            self.assertEqual(st["camera_health"], "Error")
            self.assertTrue(
                any(entry["action"] == "camera_open_failed" for entry in st["health_logs"])
            )

            view1 = attendance_db.get_lecture_attendance_view(
                self.teacher_id, lec1["id"], now=datetime(2026, 12, 7, 9, 5, 0)
            )
            self.assertFalse(view1["summary"]["attendance_finalized"])
            self.assertEqual(view1["summary"]["present"], 0)
            self.assertEqual(view1["summary"]["absent"], 0)
            self.assertEqual(view1["lecture"]["recorded_count"], 0)
            self.assertTrue(all(r["entry_time"] is None for r in view1["records"]))
        finally:
            mgr.shutdown()

    def test_lecture_wise_summary_counts_absent_only_after_finish(self):
        res = attendance_db.ensure_daily_timetable_lectures(
            teacher_id=self.teacher_id,
            target_date="2026-12-07",
            now=datetime(2026, 12, 7, 7, 50, 0),
        )
        lec1 = next(l for l in res["created"] if l["slot_label"] == "Lecture 1")
        lec2 = next(l for l in res["created"] if l["slot_label"] == "Lecture 2")

        # Mark Pooja Mane twice during Lecture 1 (08:05 and 08:06) -> no duplicate rows!
        r1 = attendance_db.record_lecture_attendance(
            self.teacher_id, lec1["id"], "Pooja Mane", now=datetime(2026, 12, 7, 8, 5, 0)
        )
        self.assertTrue(r1["ok"])
        r2 = attendance_db.record_lecture_attendance(
            self.teacher_id, lec1["id"], "Pooja Mane", now=datetime(2026, 12, 7, 8, 6, 0)
        )
        self.assertTrue(r2["ok"])

        # Add a pending review for Sanika Jadhav in Lecture 1
        attendance_db.create_review_request(
            teacher_id=self.teacher_id,
            student_name="Sanika Jadhav",
            attendance_date="2026-12-07",
            request_type="camera_miss",
            requested_status="Present",
            reason="Camera obstructed",
            lecture_id=lec1["id"],
        )

        # Add 2 unknown captures in Lecture 1 (separate from registered students)
        attendance_db.record_unknown_face_capture(
            self.teacher_id, lec1["id"], "2026-12-07/u1.jpg", now=datetime(2026, 12, 7, 8, 12, 0)
        )
        attendance_db.record_unknown_face_capture(
            self.teacher_id, lec1["id"], "2026-12-07/u2.jpg", now=datetime(2026, 12, 7, 8, 15, 0)
        )

        # During Lecture 1 (08:20 AM, still Running): Pranali Phalke must NOT be Absent yet!
        view_running = attendance_db.get_lecture_attendance_view(
            self.teacher_id,
            lec1["id"],
            now=datetime(2026, 12, 7, 8, 20, 0),
            running_lecture_id=lec1["id"],
        )
        self.assertFalse(view_running["summary"]["attendance_finalized"])
        self.assertEqual(view_running["summary"]["total_students"], 3)
        self.assertEqual(view_running["summary"]["present"], 1)
        self.assertEqual(view_running["summary"]["absent"], 0)
        self.assertEqual(view_running["summary"]["pending"], 1)
        self.assertEqual(view_running["summary"]["needs_review"], 1)
        self.assertEqual(view_running["summary"]["unknown_faces"], 2)

        # Mark Lecture 1 Completed and check after 09:00 AM -> Pranali becomes Absent
        attendance_db.update_lecture_session_status(
            self.teacher_id, lec1["id"], "Completed", ended_at="2026-12-07 09:00:00"
        )
        view_done = attendance_db.get_lecture_attendance_view(
            self.teacher_id,
            lec1["id"],
            now=datetime(2026, 12, 7, 9, 1, 0),
            running_lecture_id=None,
        )
        self.assertTrue(view_done["summary"]["attendance_finalized"])
        self.assertEqual(view_done["summary"]["total_students"], 3)
        self.assertEqual(view_done["summary"]["present"], 1)
        self.assertEqual(view_done["summary"]["absent"], 1)
        self.assertEqual(view_done["summary"]["needs_review"], 1)
        self.assertEqual(view_done["summary"]["unknown_faces"], 2)

        # Lecture 2 is completely isolated (0 present, 0 absent before start, 0 unknown)
        view_lec2 = attendance_db.get_lecture_attendance_view(
            self.teacher_id,
            lec2["id"],
            now=datetime(2026, 12, 7, 8, 20, 0),
        )
        self.assertEqual(view_lec2["summary"]["total_students"], 3)
        self.assertEqual(view_lec2["summary"]["present"], 0)
        self.assertEqual(view_lec2["summary"]["absent"], 0)
        self.assertEqual(view_lec2["summary"]["unknown_faces"], 0)

    def test_mobile_registration_validation_duplicate_and_public_host_isolation(self):
        tok = attendance_db.create_registration_token(
            self.teacher_id,
            class_name="B.Voc Software Development",
            division="III",
            expires_hours=24,
            max_uses=5,
            now=attendance_db.ist_now(),
        )
        token_str = tok["token"]

        os.environ["FACETRACK_PUBLIC_ONLY_HOSTS"] = "enroll.example.com"
        client = facetrack_app.app.test_client()
        pub_base = "https://enroll.example.com"

        # 1. Public host blocks private teacher routes & APIs
        for blocked_path in ["/", "/login", "/register", "/students", "/lectures", "/api/dashboard", "/reports/export.csv"]:
            resp = client.get(blocked_path, base_url=pub_base)
            self.assertEqual(resp.status_code, 403, f"Expected 403 for {blocked_path} on public host")

        # 2. Public host allows /enroll/<token> and renders gallery + camera controls
        page_resp = client.get(f"/enroll/{token_str}", base_url=pub_base)
        self.assertEqual(page_resp.status_code, 200)
        html = page_resp.get_data(as_text=True)
        self.assertIn("Upload from Gallery", html)
        self.assertIn("Use Phone Camera", html)
        self.assertIn("Enable Camera", html)

        import re
        m = re.search(r'<meta name="csrf-token" content="([^"]+)"', html)
        self.assertIsNotNone(m)
        csrf = m.group(1)

        # 3. Reject unsafe/non-image upload on validate-frame
        bad_resp = client.post(
            f"/enroll/{token_str}/validate-frame",
            base_url=pub_base,
            headers={"X-CSRFToken": csrf},
            data={"frame": (io.BytesIO(b"<svg>alert(1)</svg>"), "evil.svg")},
            content_type="multipart/form-data",
        )
        self.assertEqual(bad_resp.status_code, 400)
        self.assertFalse(bad_resp.get_json()["ok"])

        # 3b. Reject spoofed .jpg containing non-image bytes
        spoof_resp = client.post(
            f"/enroll/{token_str}/validate-frame",
            base_url=pub_base,
            headers={"X-CSRFToken": csrf},
            data={"frame": (io.BytesIO(b"not a real jpeg"), "fake.jpg")},
            content_type="multipart/form-data",
        )
        self.assertEqual(spoof_resp.status_code, 400)

        # 4. Reject >2MB payload
        oversized = b"\xff\xd8\xff" + (b"0" * (2 * 1024 * 1024 + 50))
        big_resp = client.post(
            f"/enroll/{token_str}/validate-frame",
            base_url=pub_base,
            headers={"X-CSRFToken": csrf},
            data={"frame": (io.BytesIO(oversized), "big.jpg")},
            content_type="multipart/form-data",
        )
        self.assertEqual(big_resp.status_code, 400)

        # 5. Valid face photos from existing dataset (read-only) -> test EXIF + JPEG validation + submission
        sample_face = PROJECT_ROOT / "dataset" / "Pooja Mane" / "face_1.jpg"
        if sample_face.is_file():
            raw_face = sample_face.read_bytes()
            val_ok = client.post(
                f"/enroll/{token_str}/validate-frame",
                base_url=pub_base,
                headers={"X-CSRFToken": csrf},
                data={"frame": (io.BytesIO(raw_face), "pose1.jpg")},
                content_type="multipart/form-data",
            )
            self.assertEqual(val_ok.status_code, 200)
            self.assertTrue(val_ok.get_json()["ok"])

            # Submit new student with 5 photos
            sub_data = {
                "student_name": "Aarav Test",
                "roll_number": "399",
                "class_name": "B.Voc Software Development",
                "division": "III",
                "consent_given": "1",
            }
            multipart_payload = dict(sub_data)
            multipart_payload["photos"] = [(io.BytesIO(raw_face), f"angle_{i}.jpg") for i in range(1, 6)]
            sub_resp = client.post(
                f"/enroll/{token_str}/submit",
                base_url=pub_base,
                headers={"X-CSRFToken": csrf},
                data=multipart_payload,
                content_type="multipart/form-data",
            )
            self.assertEqual(sub_resp.status_code, 201, sub_resp.get_data(as_text=True))
            self.assertEqual(sub_resp.get_json()["registration_status"], "Enrolled")

            # Duplicate submission is rejected (400 / 409)
            dup_payload = dict(sub_data)
            dup_payload["photos"] = [(io.BytesIO(raw_face), f"angle_{i}.jpg") for i in range(1, 6)]
            dup_resp = client.post(
                f"/enroll/{token_str}/submit",
                base_url=pub_base,
                headers={"X-CSRFToken": csrf},
                data=dup_payload,
                content_type="multipart/form-data",
            )
            self.assertIn(dup_resp.status_code, (400, 409))
            self.assertFalse(dup_resp.get_json()["ok"])

        # 6. Revoked token is rejected
        attendance_db.revoke_registration_token(self.teacher_id, tok["id"])
        rev_resp = client.get(f"/enroll/{token_str}", base_url=pub_base)
        self.assertEqual(rev_resp.status_code, 200)
        self.assertIn("revoked", rev_resp.get_data(as_text=True).lower())

    def test_dashboard_api_and_stale_reconciliation(self):
        # Insert a stale Running lecture from earlier today and reconcile it
        lec_id = attendance_db.create_lecture(
            teacher_id=self.teacher_id,
            class_name="B.Voc Software Development",
            division="III",
            subject="Machine Learning",
            lecture_date="2026-12-06",
            start_time="14:00",
            end_time="15:00",
            session_name="Stale Running Test",
            session_status="Running",
        )
        updated = attendance_db.reconcile_stale_running_lectures(
            now=datetime(2026, 12, 6, 16, 0, 0)
        )
        self.assertEqual(updated, 1)
        lec = attendance_db.get_lecture_for_teacher(
            self.teacher_id, lec_id, now=datetime(2026, 12, 6, 16, 0, 0)
        )
        self.assertEqual(lec["session_status"], "Missed")

        # Verify unauthenticated API dashboard returns 401 and authenticated returns summary
        client = facetrack_app.app.test_client()
        unauth = client.get("/api/dashboard")
        self.assertEqual(unauth.status_code, 401)

        with client.session_transaction() as sess:
            sess["teacher_id"] = self.teacher_id
            sess["_csrf_token"] = "test-csrf"
        auth_resp = client.get(f"/api/dashboard?lecture_id={lec_id}")
        self.assertEqual(auth_resp.status_code, 200)
        data = auth_resp.get_json()
        self.assertEqual(data["summary"]["total_students"], 3)
        self.assertEqual(data["summary"]["absent"], 0)
        self.assertFalse(data["summary"]["attendance_finalized"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

