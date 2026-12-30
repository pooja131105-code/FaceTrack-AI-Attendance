import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import app as facetrack_app
import attendance_db
import sface_service


class _ScriptedCamera:
    """Mock camera supporting scripted frame sequences, read failures, and frozen frames."""

    def __init__(self, opened=True, frames=None, fail_after=None, frozen=False):
        self._opened = opened
        self._frames = list(frames or [])
        self._fail_after = fail_after
        self._frozen = frozen
        self._idx = 0
        self.released = False

    def isOpened(self):
        return self._opened

    def read(self):
        if not self._opened:
            return False, None
        self._idx += 1
        if self._fail_after is not None and self._idx > self._fail_after:
            return False, None
        if self._frames:
            pos = min(self._idx - 1, len(self._frames) - 1)
            return True, self._frames[pos].copy()
        frame = np.zeros((120, 160, 3), dtype=np.uint8)
        if not self._frozen:
            frame[0, 0, 0] = self._idx % 250
        return True, frame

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


def _wait_until(predicate, timeout=3.0, step=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return predicate()


class CCTVHealthMonitorTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmpdir.name)

        self.orig_db = attendance_db.DB_NAME
        self.orig_unknown_dir = attendance_db.UNKNOWN_FACES_DIR
        self.orig_tt_uploads = attendance_db.TIMETABLE_UPLOADS_DIR

        attendance_db.DB_NAME = self.tmp_path / "test_health.db"
        attendance_db.UNKNOWN_FACES_DIR = self.tmp_path / "unknown_faces"
        attendance_db.TIMETABLE_UPLOADS_DIR = self.tmp_path / "timetable_uploads"
        attendance_db.create_database()

        facetrack_app.app.config["TESTING"] = True
        facetrack_app.app.config["DISABLE_BACKGROUND_SCHEDULER"] = True
        facetrack_app.app.config["DISABLE_RATE_LIMIT"] = True

        self.teacher_id = attendance_db.create_teacher(
            full_name="Prof. CCTV Tester",
            username="cctv_teacher",
            password="Password123!",
            subject="Computer Vision",
            class_name="B.Voc AI",
            division="I",
        )
        self.other_teacher_id = attendance_db.create_teacher(
            full_name="Prof. Other",
            username="other_cctv_teacher",
            password="Password123!",
            subject="Networks",
            class_name="B.Voc AI",
            division="II",
        )
        self.lecture_id = attendance_db.create_lecture(
            self.teacher_id,
            "B.Voc AI",
            "I",
            "Computer Vision",
            "2026-12-15",
            "09:00",
            "10:00",
            "CV-0900",
        )

    def tearDown(self):
        attendance_db.DB_NAME = self.orig_db
        attendance_db.UNKNOWN_FACES_DIR = self.orig_unknown_dir
        attendance_db.TIMETABLE_UPLOADS_DIR = self.orig_tt_uploads
        self.tmpdir.cleanup()

    def test_sanitize_camera_source_masks_credentials(self):
        label = sface_service._sanitize_camera_source_label(
            "rtsp://admin:TopSecret99@192.168.1.10:554/Streaming/Channels/101"
        )
        self.assertIn("RTSP Stream", label)
        self.assertNotIn("TopSecret99", label)
        self.assertNotIn("admin:", label)
        self.assertIn("192.168.1.10:554", label)

    def test_read_failure_triggers_bounded_reconnect_and_recovery(self):
        clock = {"now": datetime(2026, 12, 15, 9, 10, 0)}
        cams = []

        def cam_factory():
            idx = len(cams)
            if idx == 0:
                # Fails after 2 valid frames
                cam = _ScriptedCamera(opened=True, fail_after=2)
            elif idx == 1:
                # First reconnect attempt fails to open
                cam = _ScriptedCamera(opened=False)
            else:
                # Second reconnect attempt succeeds and keeps streaming
                cam = _ScriptedCamera(opened=True, fail_after=None)
            cams.append(cam)
            return cam

        mgr = sface_service.RecognitionManager(
            camera_factory=cam_factory,
            now_fn=lambda: clock["now"],
            unknown_faces_dir=self.tmp_path / "unknown_faces",
            embeddings_path=self.tmp_path / "emb.pkl",
            tracker_factory=lambda: (_FakeTracker(), None),
            max_read_failures=3,
            frame_inactivity_timeout_seconds=5.0,
            frozen_stream_timeout_seconds=10.0,
            max_reconnect_attempts=3,
            reconnect_backoff_seconds=(0.03, 0.06, 0.12),
        )
        try:
            ok, msg, code = mgr.start_session(self.teacher_id, self.lecture_id)
            self.assertTrue(ok, msg)
            self.assertEqual(code, 200)

            recovered = _wait_until(
                lambda: mgr.get_status(self.teacher_id)["recovery_count"] >= 1
                and mgr.get_status(self.teacher_id)["camera_health"] == "Connected",
                timeout=3.0,
            )
            self.assertTrue(recovered, f"Did not recover: {mgr.get_status(self.teacher_id)}")
            st = mgr.get_status(self.teacher_id)
            self.assertEqual(st["status"], "Running")
            self.assertEqual(st["camera_health"], "Connected")
            self.assertIsNotNone(st["last_frame_at"])
            self.assertGreaterEqual(len(st["health_logs"]), 2)
            self.assertTrue(cams[0].released)
            self.assertTrue(cams[1].released)

            # Manual stop transitions to Disconnected cleanly
            stop_ok, _, stop_code = mgr.stop_session(self.teacher_id, self.lecture_id)
            self.assertTrue(stop_ok)
            self.assertEqual(stop_code, 200)
            after_stop = mgr.get_status(self.teacher_id)
            self.assertEqual(after_stop["status"], "Stopped")
            self.assertEqual(after_stop["camera_health"], "Disconnected")
            self.assertIsNone(after_stop["error"])
        finally:
            mgr.shutdown()

    def test_exhausted_retries_transitions_to_error_and_marks_lecture_failed(self):
        clock = {"now": datetime(2026, 12, 15, 9, 15, 0)}
        cams = []

        def cam_factory():
            if len(cams) == 0:
                cam = _ScriptedCamera(opened=True, fail_after=1)
            else:
                cam = _ScriptedCamera(opened=False)
            cams.append(cam)
            return cam

        mgr = sface_service.RecognitionManager(
            camera_factory=cam_factory,
            now_fn=lambda: clock["now"],
            unknown_faces_dir=self.tmp_path / "unknown_faces",
            embeddings_path=self.tmp_path / "emb.pkl",
            tracker_factory=lambda: (_FakeTracker(), None),
            max_read_failures=2,
            frame_inactivity_timeout_seconds=5.0,
            frozen_stream_timeout_seconds=10.0,
            max_reconnect_attempts=2,
            reconnect_backoff_seconds=(0.03, 0.05),
        )
        try:
            ok, _, code = mgr.start_session(self.teacher_id, self.lecture_id)
            self.assertTrue(ok)
            self.assertEqual(code, 200)

            failed = _wait_until(
                lambda: mgr.get_status(self.teacher_id)["camera_health"] == "Error"
                and mgr.get_status(self.teacher_id)["status"] == "Stopped",
                timeout=3.0,
            )
            self.assertTrue(failed, f"Did not transition to Error: {mgr.get_status(self.teacher_id)}")
            st = mgr.get_status(self.teacher_id)
            self.assertEqual(st["reconnect_attempts"], 2)
            self.assertIn("Automatic recovery failed", st["error"])

            lec = attendance_db.get_lecture_for_teacher(
                self.teacher_id, self.lecture_id, now=clock["now"]
            )
            self.assertEqual(lec["session_status"], "Failed")
            self.assertEqual(len(cams), 3)  # 1 initial + 2 bounded retries
        finally:
            mgr.shutdown()

    def test_frozen_stream_detection_and_manual_stop_during_reconnect(self):
        clock = {"now": datetime(2026, 12, 15, 9, 20, 0)}
        cams = []

        def cam_factory():
            if len(cams) == 0:
                # Frozen identical frames
                cam = _ScriptedCamera(opened=True, frozen=True)
            else:
                # Slow/failing reconnect so manual stop catches it while Reconnecting
                cam = _ScriptedCamera(opened=False)
            cams.append(cam)
            return cam

        mgr = sface_service.RecognitionManager(
            camera_factory=cam_factory,
            now_fn=lambda: clock["now"],
            unknown_faces_dir=self.tmp_path / "unknown_faces",
            embeddings_path=self.tmp_path / "emb.pkl",
            tracker_factory=lambda: (_FakeTracker(), None),
            max_read_failures=5,
            frame_inactivity_timeout_seconds=5.0,
            frozen_stream_timeout_seconds=0.12,
            max_reconnect_attempts=3,
            reconnect_backoff_seconds=(0.5, 1.0, 2.0),
        )
        try:
            ok, _, _ = mgr.start_session(self.teacher_id, self.lecture_id)
            self.assertTrue(ok)

            reconnecting = _wait_until(
                lambda: mgr.get_status(self.teacher_id)["camera_health"] == "Reconnecting",
                timeout=2.0,
            )
            self.assertTrue(reconnecting, f"Expected frozen stream to trigger Reconnecting: {mgr.get_status(self.teacher_id)}")
            st_reconn = mgr.get_status(self.teacher_id)
            self.assertIn("frozen", st_reconn["health_message"].lower())

            # Manual stop interrupts backoff immediately and results in Disconnected (not Error)
            t0 = time.monotonic()
            stop_ok, _, stop_code = mgr.stop_session(self.teacher_id, self.lecture_id)
            elapsed = time.monotonic() - t0
            self.assertTrue(stop_ok)
            self.assertEqual(stop_code, 200)
            self.assertLess(elapsed, 0.45)

            st_after = mgr.get_status(self.teacher_id)
            self.assertEqual(st_after["camera_health"], "Disconnected")
            self.assertIsNone(st_after["error"])

            # Auto-scheduler must respect manual stop and NOT restart this lecture
            self.assertFalse(mgr.run_scheduler_tick())
        finally:
            mgr.shutdown()

    def test_camera_health_api_and_dashboard_indicator(self):
        client = facetrack_app.app.test_client()
        with client.session_transaction() as sess:
            sess["teacher_id"] = self.teacher_id
            sess["_csrf_token"] = "csrf-health"

        resp = client.get("/api/camera/health")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertIn("camera_health", data)
        self.assertIn("last_frame_at", data)
        self.assertIn("reconnect_attempts", data)

        dash_html = client.get("/").get_data(as_text=True)
        self.assertIn("cameraHealthBadge", dash_html)
        self.assertIn("cameraHealthMeta", dash_html)


if __name__ == "__main__":
    unittest.main()
