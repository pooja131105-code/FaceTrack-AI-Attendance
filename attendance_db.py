import json
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from werkzeug.security import check_password_hash, generate_password_hash

DB_NAME = Path(__file__).resolve().parent / "facetrack.db"
UNKNOWN_FACES_DIR = Path(__file__).resolve().parent / "unknown_faces"
TIMETABLE_UPLOADS_DIR = Path(__file__).resolve().parent / "timetable_uploads"
CALENDAR_UPLOADS_DIR = Path(__file__).resolve().parent / "calendar_uploads"
LATE_GRACE_MINUTES = 10
UNKNOWN_RETENTION_DAYS = 14
MAX_UNKNOWN_CAPTURES_PER_TEACHER = 200
IST_TZ = ZoneInfo("Asia/Kolkata")
_DAILY_TIMETABLE_LOCK = threading.Lock()
_ATTENDANCE_WRITE_LOCK = threading.Lock()
DAY_NAMES = [
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
]

DAILY_FIXED_TIMETABLE = [
    ("Lecture 1", "08:00", "09:00"),
    ("Lecture 2", "09:00", "10:00"),
    ("Lecture 3", "10:00", "11:00"),
    ("Lecture 4", "11:00", "12:00"),
    ("Lecture 5", "12:00", "13:00"),
    ("Lecture 6", "13:00", "14:00"),
    ("Lecture 7", "14:00", "15:00"),
]


def ist_now(now=None):
    """Return a naive datetime in Asia/Kolkata (IST) for consistent DB/schedule comparisons."""
    if now is None:
        return datetime.now(IST_TZ).replace(tzinfo=None)
    if getattr(now, "tzinfo", None) is not None:
        return now.astimezone(IST_TZ).replace(tzinfo=None)
    return now


def format_time_12h(value):
    """Format an HH:MM or HH:MM:SS (or YYYY-MM-DD HH:MM[:SS]) time string as 12-hour AM/PM."""
    if value is None:
        return ""
    text = str(value).strip()
    if not text or text in ("—", "--", "-"):
        return text
    upper = text.upper()
    if upper.endswith("AM") or upper.endswith("PM"):
        return text
    if " " in text and len(text) >= 16 and text[4] == "-" and text[7] == "-":
        return format_datetime_12h(text)
    for fmt, out_fmt in (("%H:%M:%S", "%I:%M:%S %p"), ("%H:%M", "%I:%M %p")):
        try:
            return datetime.strptime(text, fmt).strftime(out_fmt)
        except ValueError:
            continue
    return text


def format_datetime_12h(value):
    """Format a YYYY-MM-DD HH:MM[:SS] string (preserving optional trailing timezone) with 12-hour AM/PM."""
    if value is None:
        return ""
    text = str(value).strip()
    if not text or text in ("—", "--", "-"):
        return text
    parts = text.split()
    if len(parts) >= 2 and len(parts[0]) == 10 and parts[0][4] == "-" and parts[0][7] == "-":
        time_part = parts[1]
        if any(p.upper() in ("AM", "PM") for p in parts[2:]):
            return text
        formatted_time = format_time_12h(time_part)
        if formatted_time != time_part or ":" in time_part:
            suffix = (" " + " ".join(parts[2:])) if len(parts) > 2 else ""
            return f"{parts[0]} {formatted_time}{suffix}"
    return format_time_12h(text)


def get_connection():
    connection = sqlite3.connect(DB_NAME, timeout=30.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 30000")
    return connection


@contextmanager
def _db_cursor():
    connection = get_connection()
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def _get_columns(connection, table_name):
    rows = connection.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {row["name"] for row in rows}


def create_database():
    with _db_cursor() as connection:
        # Existing attendance records are preserved.
        connection.execute("""
            CREATE TABLE IF NOT EXISTS attendance (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_name TEXT NOT NULL,
                attendance_date TEXT NOT NULL,
                attendance_time TEXT NOT NULL,
                session_name TEXT NOT NULL
            )
        """)

        # Non-destructive additive columns on attendance.
        attendance_cols = _get_columns(connection, "attendance")
        if "last_seen_time" not in attendance_cols:
            connection.execute("ALTER TABLE attendance ADD COLUMN last_seen_time TEXT")
        if "lecture_id" not in attendance_cols:
            connection.execute("ALTER TABLE attendance ADD COLUMN lecture_id INTEGER")
        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS ux_attendance_lecture_student
            ON attendance(lecture_id, student_name)
            WHERE lecture_id IS NOT NULL
        """)

        # Existing teachers table is preserved.
        connection.execute("""
            CREATE TABLE IF NOT EXISTS teachers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                full_name TEXT NOT NULL,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                subject TEXT NOT NULL,
                class_name TEXT NOT NULL,
                division TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            )
        """)

        # Scheduled lectures owned by a teacher.
        connection.execute("""
            CREATE TABLE IF NOT EXISTS lectures (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                teacher_id INTEGER NOT NULL,
                class_name TEXT NOT NULL,
                division TEXT NOT NULL,
                subject TEXT NOT NULL,
                lecture_date TEXT NOT NULL,
                start_time TEXT NOT NULL,
                end_time TEXT NOT NULL,
                session_name TEXT NOT NULL,
                notes TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE,
                UNIQUE(teacher_id, lecture_date, start_time, class_name, division)
            )
        """)

        # Non-destructive additive columns on lectures for timetable & status tracking.
        lecture_cols = _get_columns(connection, "lectures")
        if "lecture_type" not in lecture_cols:
            connection.execute("ALTER TABLE lectures ADD COLUMN lecture_type TEXT NOT NULL DEFAULT 'Theory'")
        if "slot_label" not in lecture_cols:
            connection.execute("ALTER TABLE lectures ADD COLUMN slot_label TEXT")
        if "timetable_slot_id" not in lecture_cols:
            connection.execute("ALTER TABLE lectures ADD COLUMN timetable_slot_id INTEGER")
        if "session_status" not in lecture_cols:
            connection.execute("ALTER TABLE lectures ADD COLUMN session_status TEXT NOT NULL DEFAULT 'Scheduled'")
        if "status_reason" not in lecture_cols:
            connection.execute("ALTER TABLE lectures ADD COLUMN status_reason TEXT")
        if "last_started_at" not in lecture_cols:
            connection.execute("ALTER TABLE lectures ADD COLUMN last_started_at TEXT")
        if "last_ended_at" not in lecture_cols:
            connection.execute("ALTER TABLE lectures ADD COLUMN last_ended_at TEXT")
        if "room" not in lecture_cols:
            connection.execute("ALTER TABLE lectures ADD COLUMN room TEXT")
        if "semester_id" not in lecture_cols:
            connection.execute("ALTER TABLE lectures ADD COLUMN semester_id INTEGER")
        if "semester_entry_id" not in lecture_cols:
            connection.execute("ALTER TABLE lectures ADD COLUMN semester_entry_id INTEGER")
        if "assigned_teacher" not in lecture_cols:
            connection.execute("ALTER TABLE lectures ADD COLUMN assigned_teacher TEXT")
        if "is_extra" not in lecture_cols:
            connection.execute("ALTER TABLE lectures ADD COLUMN is_extra INTEGER NOT NULL DEFAULT 0")
        if "extra_lecture_id" not in lecture_cols:
            connection.execute("ALTER TABLE lectures ADD COLUMN extra_lecture_id INTEGER")
        if "recognition_events_count" not in lecture_cols:
            connection.execute("ALTER TABLE lectures ADD COLUMN recognition_events_count INTEGER")
        if "camera_health_status" not in lecture_cols:
            connection.execute("ALTER TABLE lectures ADD COLUMN camera_health_status TEXT")
        if "camera_recovery_attempts" not in lecture_cols:
            connection.execute("ALTER TABLE lectures ADD COLUMN camera_recovery_attempts INTEGER")
        if "camera_failure_count" not in lecture_cols:
            connection.execute("ALTER TABLE lectures ADD COLUMN camera_failure_count INTEGER")

        connection.execute("""
            CREATE INDEX IF NOT EXISTS ix_lectures_teacher_date_class
            ON lectures(teacher_id, lecture_date, class_name, division, start_time)
        """)

        # Timetable slot configurations per class, division, date, and session type.
        connection.execute("""
            CREATE TABLE IF NOT EXISTS timetable_slots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                teacher_id INTEGER NOT NULL,
                class_name TEXT NOT NULL,
                division TEXT NOT NULL,
                schedule_date TEXT NOT NULL,
                schedule_type TEXT NOT NULL,
                slot_label TEXT NOT NULL,
                subject TEXT NOT NULL,
                start_time TEXT NOT NULL,
                end_time TEXT NOT NULL,
                duration_minutes INTEGER NOT NULL DEFAULT 60,
                created_at TEXT NOT NULL,
                FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE,
                UNIQUE(teacher_id, class_name, division, schedule_date, start_time)
            )
        """)

        # Class roster managed by each teacher for roll numbers and absentee tracking.
        connection.execute("""
            CREATE TABLE IF NOT EXISTS students (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                teacher_id INTEGER NOT NULL,
                student_name TEXT NOT NULL,
                roll_number TEXT,
                class_name TEXT NOT NULL,
                division TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE,
                UNIQUE(teacher_id, student_name, class_name, division)
            )
        """)

        # Non-destructive additive columns on students for self-registration & SFace template status.
        student_cols = _get_columns(connection, "students")
        if "institutional_id" not in student_cols:
            connection.execute("ALTER TABLE students ADD COLUMN institutional_id TEXT")
        if "registration_status" not in student_cols:
            connection.execute("ALTER TABLE students ADD COLUMN registration_status TEXT NOT NULL DEFAULT 'Enrolled'")
        if "template_status" not in student_cols:
            connection.execute("ALTER TABLE students ADD COLUMN template_status TEXT NOT NULL DEFAULT 'Ready'")
        if "consent_given" not in student_cols:
            connection.execute("ALTER TABLE students ADD COLUMN consent_given INTEGER NOT NULL DEFAULT 0")
        if "consent_at" not in student_cols:
            connection.execute("ALTER TABLE students ADD COLUMN consent_at TEXT")
        if "registration_error" not in student_cols:
            connection.execute("ALTER TABLE students ADD COLUMN registration_error TEXT")
        if "photo_count" not in student_cols:
            connection.execute("ALTER TABLE students ADD COLUMN photo_count INTEGER NOT NULL DEFAULT 0")

        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS ux_students_teacher_class_div_roll
            ON students(teacher_id, LOWER(TRIM(class_name)), LOWER(TRIM(division)), LOWER(TRIM(roll_number)))
            WHERE roll_number IS NOT NULL AND TRIM(roll_number) != ''
        """)

        # Secure, expiring, revocable student self-registration tokens.
        connection.execute("""
            CREATE TABLE IF NOT EXISTS registration_tokens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                teacher_id INTEGER NOT NULL,
                token TEXT NOT NULL UNIQUE,
                class_name TEXT NOT NULL,
                division TEXT NOT NULL,
                label TEXT,
                expires_at TEXT NOT NULL,
                max_uses INTEGER,
                uses_count INTEGER NOT NULL DEFAULT 0,
                is_revoked INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
            )
        """)

        # Teacher-reviewed attendance exceptions and permissions.
        connection.execute("""
            CREATE TABLE IF NOT EXISTS attendance_reviews (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                teacher_id INTEGER NOT NULL,
                lecture_id INTEGER,
                student_name TEXT NOT NULL,
                roll_number TEXT,
                attendance_date TEXT NOT NULL,
                session_name TEXT,
                request_type TEXT NOT NULL,
                requested_status TEXT NOT NULL DEFAULT 'Present',
                reason TEXT NOT NULL,
                review_status TEXT NOT NULL DEFAULT 'Pending',
                teacher_note TEXT,
                reviewed_by INTEGER,
                reviewed_at TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE,
                FOREIGN KEY (lecture_id) REFERENCES lectures(id) ON DELETE SET NULL,
                FOREIGN KEY (reviewed_by) REFERENCES teachers(id) ON DELETE SET NULL
            )
        """)

        # Captured unknown-face metadata (kept strictly separate from students/attendance).
        connection.execute("""
            CREATE TABLE IF NOT EXISTS unknown_faces (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                teacher_id INTEGER NOT NULL,
                lecture_id INTEGER,
                capture_date TEXT NOT NULL,
                capture_time TEXT NOT NULL,
                image_path TEXT NOT NULL,
                session_name TEXT,
                track_id INTEGER,
                confidence_score REAL,
                blur_score REAL,
                review_status TEXT NOT NULL DEFAULT 'Pending',
                matched_student_name TEXT,
                teacher_note TEXT,
                reviewed_by INTEGER,
                reviewed_at TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE,
                FOREIGN KEY (lecture_id) REFERENCES lectures(id) ON DELETE SET NULL,
                FOREIGN KEY (reviewed_by) REFERENCES teachers(id) ON DELETE SET NULL
            )
        """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS ix_unknown_faces_teacher_date_status
            ON unknown_faces(teacher_id, capture_date, review_status)
        """)

        # Per-teacher application settings (weekly offs, shortage threshold, active semester).
        connection.execute("""
            CREATE TABLE IF NOT EXISTS teacher_settings (
                teacher_id INTEGER PRIMARY KEY,
                weekly_off_days TEXT NOT NULL DEFAULT '6',
                attendance_shortage_threshold REAL NOT NULL DEFAULT 75.0,
                active_semester_id INTEGER,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
            )
        """)

        # Semester configuration with start/end dates.
        connection.execute("""
            CREATE TABLE IF NOT EXISTS semesters (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                teacher_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                class_name TEXT NOT NULL,
                division TEXT NOT NULL,
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 1,
                notes TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
            )
        """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS ix_semesters_teacher_active
            ON semesters(teacher_id, is_active, start_date, end_date)
        """)

        # Non-destructive academic-year metadata on semesters.
        semester_cols = _get_columns(connection, "semesters")
        if "academic_year" not in semester_cols:
            connection.execute("ALTER TABLE semesters ADD COLUMN academic_year TEXT")
        if "semester_number" not in semester_cols:
            connection.execute("ALTER TABLE semesters ADD COLUMN semester_number INTEGER")
        if "department" not in semester_cols:
            connection.execute("ALTER TABLE semesters ADD COLUMN department TEXT")

        # Uploaded printed timetable photos/PDFs & OCR results (never auto-saved without review).
        connection.execute("""
            CREATE TABLE IF NOT EXISTS timetable_uploads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                teacher_id INTEGER NOT NULL,
                semester_id INTEGER,
                class_name TEXT NOT NULL,
                division TEXT NOT NULL,
                original_filename TEXT NOT NULL,
                stored_path TEXT NOT NULL,
                ocr_status TEXT NOT NULL DEFAULT 'Pending',
                ocr_raw_text TEXT,
                ocr_parsed_json TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE,
                FOREIGN KEY (semester_id) REFERENCES semesters(id) ON DELETE SET NULL
            )
        """)
        tt_upload_cols = _get_columns(connection, "timetable_uploads")
        if "ocr_metadata_json" not in tt_upload_cols:
            connection.execute("ALTER TABLE timetable_uploads ADD COLUMN ocr_metadata_json TEXT")

        # Manually scheduled one-off extra lectures (stored separately from recurring timetable).
        connection.execute("""
            CREATE TABLE IF NOT EXISTS extra_lectures (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                teacher_id INTEGER NOT NULL,
                subject TEXT NOT NULL,
                lecture_date TEXT NOT NULL,
                start_time TEXT NOT NULL,
                end_time TEXT NOT NULL,
                class_name TEXT NOT NULL,
                division TEXT NOT NULL,
                assigned_teacher TEXT,
                lecture_type TEXT NOT NULL DEFAULT 'Theory',
                notes TEXT,
                lecture_id INTEGER,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE,
                FOREIGN KEY (lecture_id) REFERENCES lectures(id) ON DELETE SET NULL
            )
        """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS ix_extra_lectures_teacher_date
            ON extra_lectures(teacher_id, lecture_date, start_time)
        """)

        # Non-holiday academic activities extracted from academic calendars.
        connection.execute("""
            CREATE TABLE IF NOT EXISTS academic_activities (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                teacher_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'Academic Activity',
                academic_year TEXT,
                month_label TEXT,
                start_date TEXT,
                end_date TEXT,
                description TEXT,
                source_upload_id INTEGER,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE,
                FOREIGN KEY (source_upload_id) REFERENCES calendar_uploads(id) ON DELETE SET NULL
            )
        """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS ix_academic_activities_teacher
            ON academic_activities(teacher_id, start_date, id)
        """)

        # Confirmed weekly recurring semester timetable entries.
        connection.execute("""
            CREATE TABLE IF NOT EXISTS semester_timetable_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                teacher_id INTEGER NOT NULL,
                semester_id INTEGER,
                class_name TEXT NOT NULL,
                division TEXT NOT NULL,
                day_of_week INTEGER NOT NULL,
                subject TEXT NOT NULL,
                start_time TEXT NOT NULL,
                end_time TEXT NOT NULL,
                lecture_type TEXT NOT NULL DEFAULT 'Theory',
                room TEXT,
                slot_label TEXT,
                notes TEXT,
                effective_from TEXT,
                effective_to TEXT,
                source_upload_id INTEGER,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE,
                FOREIGN KEY (semester_id) REFERENCES semesters(id) ON DELETE CASCADE,
                FOREIGN KEY (source_upload_id) REFERENCES timetable_uploads(id) ON DELETE SET NULL
            )
        """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS ix_sem_tt_teacher_day_active
            ON semester_timetable_entries(teacher_id, is_active, day_of_week, start_time)
        """)

        # Non-destructive teacher assignment on weekly/semester timetable slots.
        tt_entry_cols = _get_columns(connection, "semester_timetable_entries")
        if "assigned_teacher" not in tt_entry_cols:
            connection.execute("ALTER TABLE semester_timetable_entries ADD COLUMN assigned_teacher TEXT")

        # College holidays, festivals, and vacation ranges.
        connection.execute("""
            CREATE TABLE IF NOT EXISTS holidays (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                teacher_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                holiday_type TEXT NOT NULL DEFAULT 'Public Holiday',
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL,
                reason TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
            )
        """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS ix_holidays_teacher_dates
            ON holidays(teacher_id, start_date, end_date)
        """)

        # Special working days override weekly offs; closures remain non-working.
        holiday_cols = _get_columns(connection, "holidays")
        if "is_working_day" not in holiday_cols:
            connection.execute(
                "ALTER TABLE holidays ADD COLUMN is_working_day INTEGER NOT NULL DEFAULT 0"
            )
        if "source_upload_id" not in holiday_cols:
            connection.execute("ALTER TABLE holidays ADD COLUMN source_upload_id INTEGER")

        # Uploaded academic calendar files (PDF/image) — never auto-saved without review.
        connection.execute("""
            CREATE TABLE IF NOT EXISTS calendar_uploads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                teacher_id INTEGER NOT NULL,
                academic_year TEXT,
                original_filename TEXT NOT NULL,
                stored_path TEXT NOT NULL,
                ocr_status TEXT NOT NULL DEFAULT 'Pending',
                ocr_raw_text TEXT,
                ocr_parsed_json TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
            )
        """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS ix_calendar_uploads_teacher
            ON calendar_uploads(teacher_id, created_at DESC)
        """)

        # Camera-to-class assignment map (JSON) for multi-class scheduling safety.
        settings_cols = _get_columns(connection, "teacher_settings")
        if "camera_class_map" not in settings_cols:
            connection.execute(
                "ALTER TABLE teacher_settings ADD COLUMN camera_class_map TEXT NOT NULL DEFAULT '{}'"
            )
        if "google_form_url" not in settings_cols:
            connection.execute(
                "ALTER TABLE teacher_settings ADD COLUMN google_form_url TEXT NOT NULL DEFAULT ''"
            )

        # Audit trail for important manual changes (reviews, overrides, holidays, backups).
        connection.execute("""
            CREATE TABLE IF NOT EXISTS audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                teacher_id INTEGER NOT NULL,
                action_type TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                entity_id INTEGER,
                summary TEXT NOT NULL,
                details_json TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
            )
        """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS ix_audit_logs_teacher_created
            ON audit_logs(teacher_id, created_at DESC, id DESC)
        """)


def mark_attendance(student_name, session_name="Session 1"):
    now = ist_now()

    with _db_cursor() as connection:
        try:
            connection.execute("""
                INSERT INTO attendance (
                    student_name,
                    attendance_date,
                    attendance_time,
                    session_name
                )
                VALUES (?, ?, ?, ?)
            """, (
                student_name,
                now.strftime("%Y-%m-%d"),
                now.strftime("%H:%M:%S"),
                session_name
            ))

            print(f"Attendance marked: {student_name}")
            return True

        except sqlite3.IntegrityError:
            print(f"Attendance already marked: {student_name}")
            return False


# --- Teacher Account Helpers ---

def get_teacher_by_id(teacher_id):
    with _db_cursor() as connection:
        return connection.execute(
            "SELECT * FROM teachers WHERE id = ?",
            (teacher_id,)
        ).fetchone()


def get_teacher_by_username(username):
    with _db_cursor() as connection:
        return connection.execute(
            "SELECT * FROM teachers WHERE LOWER(username) = LOWER(?)",
            (username.strip(),)
        ).fetchone()


def create_teacher(full_name, username, password, subject, class_name, division):
    now_iso = ist_now().strftime("%Y-%m-%d %H:%M:%S")
    password_hash = generate_password_hash(password)
    with _db_cursor() as connection:
        cursor = connection.execute(
            """
            INSERT INTO teachers (
                full_name, username, password_hash,
                subject, class_name, division, is_active, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, 1, ?)
            """,
            (
                full_name.strip(),
                username.strip(),
                password_hash,
                subject.strip(),
                class_name.strip(),
                division.strip(),
                now_iso,
            ),
        )
        return cursor.lastrowid


def authenticate_teacher(username, password):
    teacher = get_teacher_by_username(username)
    if not teacher:
        return None, "Invalid username or password."
    if not teacher["is_active"]:
        return None, "This teacher account is currently inactive."
    if not check_password_hash(teacher["password_hash"], password):
        return None, "Invalid username or password."
    return teacher, None


def update_teacher_profile(teacher_id, full_name, subject, class_name, division):
    with _db_cursor() as connection:
        connection.execute(
            """
            UPDATE teachers
            SET full_name = ?, subject = ?, class_name = ?, division = ?
            WHERE id = ?
            """,
            (
                full_name.strip(),
                subject.strip(),
                class_name.strip(),
                division.strip(),
                teacher_id,
            ),
        )


def change_teacher_password(teacher_id, current_password, new_password):
    teacher = get_teacher_by_id(teacher_id)
    if not teacher or not check_password_hash(teacher["password_hash"], current_password):
        return False, "Current password is incorrect."
    new_hash = generate_password_hash(new_password)
    with _db_cursor() as connection:
        connection.execute(
            "UPDATE teachers SET password_hash = ? WHERE id = ?",
            (new_hash, teacher_id),
        )
    return True, None


def get_scheduler_teacher(preferred_teacher_id=None):
    """Return the active teacher for unattended/auto-scheduled daily lectures."""
    with _db_cursor() as connection:
        if preferred_teacher_id is not None:
            row = connection.execute(
                "SELECT * FROM teachers WHERE id = ? AND is_active = 1 LIMIT 1",
                (int(preferred_teacher_id),),
            ).fetchone()
            if row:
                return dict(row)
        row = connection.execute(
            "SELECT * FROM teachers WHERE is_active = 1 ORDER BY id ASC LIMIT 1"
        ).fetchone()
        return dict(row) if row else None


# --- Lecture & Timetable Helpers ---

def compute_lecture_effective_status(lecture, now=None, running_lecture_id=None):
    """Compute display/session status for a lecture without fabricating attendance."""
    if not lecture:
        return "Scheduled"
    if running_lecture_id is not None and lecture.get("id") == running_lecture_id:
        return "Running"

    stored_status = (lecture.get("session_status") or "Scheduled").strip()
    recorded_count = lecture.get("recorded_count") or 0
    current = ist_now(now)
    current_date = current.strftime("%Y-%m-%d")
    current_hhmm = current.strftime("%H:%M")
    lec_date = lecture.get("lecture_date") or ""
    end_time = lecture.get("end_time") or ""

    if stored_status in ("Completed", "Failed", "Cancelled"):
        return stored_status

    has_ended = lec_date < current_date or (lec_date == current_date and current_hhmm >= end_time)
    if has_ended:
        if recorded_count > 0:
            return "Completed"
        return "Missed"

    return stored_status or "Scheduled"


def list_lectures_for_teacher(
    teacher_id,
    class_name=None,
    division=None,
    lecture_date=None,
    lecture_type=None,
    running_lecture_id=None,
    now=None,
    date_from=None,
    date_to=None,
    subject=None,
    semester_id=None,
    session_status=None,
):
    with _db_cursor() as connection:
        query = """
            SELECT l.*,
                   s.name AS semester_name,
                   s.academic_year AS academic_year,
                   s.department AS department,
                   (
                       SELECT COUNT(DISTINCT a.student_name)
                       FROM attendance a
                       WHERE a.lecture_id = l.id
                   ) AS recorded_count,
                   (
                       SELECT COUNT(*) FROM attendance_reviews r
                       WHERE r.lecture_id = l.id AND r.review_status = 'Pending'
                   ) AS pending_review_count,
                   (
                       SELECT COUNT(*) FROM unknown_faces u
                       WHERE u.lecture_id = l.id AND u.review_status = 'Pending'
                   ) AS unknown_face_count
            FROM lectures l
            LEFT JOIN semesters s ON l.semester_id = s.id
            WHERE l.teacher_id = ?
        """
        params = [teacher_id]
        if class_name:
            query += " AND LOWER(TRIM(l.class_name)) = LOWER(TRIM(?))"
            params.append(class_name)
        if division:
            query += " AND LOWER(TRIM(l.division)) = LOWER(TRIM(?))"
            params.append(division)
        if lecture_date:
            query += " AND l.lecture_date = ?"
            params.append(lecture_date)
        if date_from:
            query += " AND l.lecture_date >= ?"
            params.append(date_from)
        if date_to:
            query += " AND l.lecture_date <= ?"
            params.append(date_to)
        if subject:
            query += " AND LOWER(TRIM(l.subject)) = LOWER(TRIM(?))"
            params.append(subject)
        if lecture_type:
            query += " AND LOWER(TRIM(l.lecture_type)) = LOWER(TRIM(?))"
            params.append(lecture_type)
        if semester_id is not None:
            query += " AND l.semester_id = ?"
            params.append(int(semester_id))
        if session_status:
            query += " AND LOWER(TRIM(COALESCE(l.session_status, 'Scheduled'))) = LOWER(TRIM(?))"
            params.append(session_status)
        query += " ORDER BY l.lecture_date DESC, l.start_time ASC, l.id DESC"
        rows = connection.execute(query, params).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["effective_status"] = compute_lecture_effective_status(
                item, now=now, running_lecture_id=running_lecture_id
            )
            result.append(item)
        return result


def get_lecture_for_teacher(teacher_id, lecture_id, now=None, running_lecture_id=None):
    with _db_cursor() as connection:
        row = connection.execute(
            """
            SELECT l.*,
                   (
                       SELECT COUNT(DISTINCT a.student_name)
                       FROM attendance a
                       WHERE a.lecture_id = l.id
                   ) AS recorded_count
            FROM lectures l
            WHERE l.id = ? AND l.teacher_id = ?
            """,
            (lecture_id, teacher_id),
        ).fetchone()
        if not row:
            return None
        item = dict(row)
        item["effective_status"] = compute_lecture_effective_status(
            item, now=now, running_lecture_id=running_lecture_id
        )
        return item


def list_teacher_class_divisions(teacher_id):
    """Return distinct (class_name, division) pairs known for a teacher."""
    pairs = set()
    with _db_cursor() as connection:
        teacher = connection.execute(
            "SELECT class_name, division FROM teachers WHERE id = ?",
            (teacher_id,),
        ).fetchone()
        if teacher and teacher["class_name"] and teacher["division"]:
            pairs.add((teacher["class_name"].strip(), teacher["division"].strip()))
        for table in ("students", "lectures", "timetable_slots"):
            rows = connection.execute(
                f"SELECT DISTINCT class_name, division FROM {table} WHERE teacher_id = ?",
                (teacher_id,),
            ).fetchall()
            for r in rows:
                if r["class_name"] and r["division"]:
                    pairs.add((r["class_name"].strip(), r["division"].strip()))
    return sorted(pairs, key=lambda p: (p[0].lower(), p[1].lower()))


def find_overlapping_lecture(
    teacher_id,
    class_name,
    division,
    lecture_date,
    start_time,
    end_time,
    exclude_lecture_id=None,
    connection=None,
):
    """Return an existing overlapping lecture for the same class/division/date, if any."""
    def _query(conn):
        sql = """
            SELECT * FROM lectures
            WHERE teacher_id = ?
              AND LOWER(TRIM(class_name)) = LOWER(TRIM(?))
              AND LOWER(TRIM(division)) = LOWER(TRIM(?))
              AND lecture_date = ?
              AND start_time < ?
              AND end_time > ?
        """
        params = [teacher_id, class_name, division, lecture_date, end_time, start_time]
        if exclude_lecture_id is not None:
            sql += " AND id != ?"
            params.append(exclude_lecture_id)
        sql += " LIMIT 1"
        row = conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    if connection is not None:
        return _query(connection)
    with _db_cursor() as conn:
        return _query(conn)


def session_claimed_by_other_teacher(teacher_id, lecture_date, session_name):
    with _db_cursor() as connection:
        row = connection.execute(
            """
            SELECT id FROM lectures
            WHERE lecture_date = ? AND session_name = ? AND teacher_id != ?
            """,
            (lecture_date, session_name, teacher_id),
        ).fetchone()
        return row is not None


def session_exists_on_date(lecture_date, session_name):
    with _db_cursor() as connection:
        row = connection.execute(
            """
            SELECT id FROM lectures
            WHERE lecture_date = ? AND session_name = ?
            """,
            (lecture_date, session_name),
        ).fetchone()
        return row is not None


def create_lecture(
    teacher_id,
    class_name,
    division,
    subject,
    lecture_date,
    start_time,
    end_time,
    session_name,
    notes="",
    lecture_type="Theory",
    slot_label=None,
    timetable_slot_id=None,
    session_status="Scheduled",
    assigned_teacher=None,
    is_extra=0,
    extra_lecture_id=None,
):
    now_iso = ist_now().strftime("%Y-%m-%d %H:%M:%S")
    clean_type = lecture_type.strip() if lecture_type and lecture_type.strip() in ("Theory", "Practical") else "Theory"
    clean_label = slot_label.strip() if slot_label and slot_label.strip() else None
    clean_assigned_teacher = assigned_teacher.strip() if assigned_teacher and assigned_teacher.strip() else None
    with _db_cursor() as connection:
        cursor = connection.execute(
            """
            INSERT INTO lectures (
                teacher_id, class_name, division, subject,
                lecture_date, start_time, end_time, session_name, notes,
                lecture_type, slot_label, timetable_slot_id, session_status,
                assigned_teacher, is_extra, extra_lecture_id, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                teacher_id,
                class_name.strip(),
                division.strip(),
                subject.strip(),
                lecture_date.strip(),
                start_time.strip(),
                end_time.strip(),
                session_name.strip(),
                notes.strip() if notes else "",
                clean_type,
                clean_label,
                timetable_slot_id,
                session_status,
                clean_assigned_teacher,
                1 if is_extra else 0,
                extra_lecture_id,
                now_iso,
            ),
        )
        return cursor.lastrowid


def build_default_schedule_slots(
    schedule_type,
    default_subject,
    practical_duration_minutes=60,
    practical_start="08:00",
    practical_end="12:00",
    slot_subjects=None,
):
    """
    Build college schedule slots:
      - Practical: 08:00-12:00 (configurable 1h default or longer duration)
      - Theory: 12:00-15:00 (Lecture 1: 12-1, Lecture 2: 1-2, Lecture 3: 2-3)
      - Full Day: Practical + Theory
    """
    slot_subjects = slot_subjects or {}
    slots = []

    if schedule_type in ("Practical", "Full Day"):
        start_dt = datetime.strptime(practical_start, "%H:%M")
        end_dt = datetime.strptime(practical_end, "%H:%M")
        min_bound = datetime.strptime("08:00", "%H:%M")
        max_bound = datetime.strptime("12:00", "%H:%M")
        if start_dt < min_bound or end_dt > max_bound or end_dt <= start_dt:
            raise ValueError("Practical sessions must fall within 08:00 to 12:00.")
        duration = int(practical_duration_minutes)
        if duration not in (60, 120, 180, 240):
            raise ValueError("Practical slot duration must be 60, 120, 180, or 240 minutes.")

        cursor = start_dt
        idx = 1
        while cursor < end_dt:
            next_dt = min(cursor + timedelta(minutes=duration), end_dt)
            label = f"Practical {idx}"
            subj = (slot_subjects.get(label) or default_subject or "Practical").strip()
            slots.append({
                "schedule_type": "Practical",
                "slot_label": label,
                "subject": subj,
                "start_time": cursor.strftime("%H:%M"),
                "end_time": next_dt.strftime("%H:%M"),
                "duration_minutes": int((next_dt - cursor).total_seconds() // 60),
            })
            cursor = next_dt
            idx += 1

    if schedule_type in ("Theory", "Full Day"):
        theory_windows = [
            ("Lecture 1", "12:00", "13:00"),
            ("Lecture 2", "13:00", "14:00"),
            ("Lecture 3", "14:00", "15:00"),
        ]
        for label, s_time, e_time in theory_windows:
            subj = (slot_subjects.get(label) or default_subject or "Theory").strip()
            slots.append({
                "schedule_type": "Theory",
                "slot_label": label,
                "subject": subj,
                "start_time": s_time,
                "end_time": e_time,
                "duration_minutes": 60,
            })

    return slots


def generate_timetable_lectures(
    teacher_id,
    class_name,
    division,
    schedule_date,
    schedule_type,
    default_subject,
    practical_duration_minutes=60,
    practical_start="08:00",
    practical_end="12:00",
    slot_subjects=None,
):
    """
    Generate timetable slot configs and corresponding lecture rows atomically,
    skipping exact duplicates and preventing overlapping slots.
    """
    clean_class = (class_name or "").strip()
    clean_div = (division or "").strip()
    clean_date = (schedule_date or "").strip()
    clean_type = (schedule_type or "Theory").strip()
    clean_subject = (default_subject or "").strip()

    if not all([clean_class, clean_div, clean_date, clean_subject]):
        raise ValueError("Class, division, date, and subject are required.")
    if clean_type not in ("Theory", "Practical", "Full Day"):
        raise ValueError("Schedule type must be Theory, Practical, or Full Day.")
    datetime.strptime(clean_date, "%Y-%m-%d")

    slots = build_default_schedule_slots(
        schedule_type=clean_type,
        default_subject=clean_subject,
        practical_duration_minutes=practical_duration_minutes,
        practical_start=practical_start,
        practical_end=practical_end,
        slot_subjects=slot_subjects,
    )

    now_iso = ist_now().strftime("%Y-%m-%d %H:%M:%S")
    created_lectures = []
    skipped_slots = []
    conflicts = []

    with _db_cursor() as connection:
        for slot in slots:
            existing_exact = connection.execute(
                """
                SELECT id, subject, start_time, end_time FROM lectures
                WHERE teacher_id = ?
                  AND LOWER(TRIM(class_name)) = LOWER(TRIM(?))
                  AND LOWER(TRIM(division)) = LOWER(TRIM(?))
                  AND lecture_date = ?
                  AND start_time = ?
                LIMIT 1
                """,
                (teacher_id, clean_class, clean_div, clean_date, slot["start_time"]),
            ).fetchone()

            if existing_exact:
                skipped_slots.append({
                    "slot_label": slot["slot_label"],
                    "start_time": slot["start_time"],
                    "end_time": slot["end_time"],
                    "reason": "Already generated",
                })
                continue

            overlap = find_overlapping_lecture(
                teacher_id=teacher_id,
                class_name=clean_class,
                division=clean_div,
                lecture_date=clean_date,
                start_time=slot["start_time"],
                end_time=slot["end_time"],
                connection=connection,
            )
            if overlap:
                conflicts.append({
                    "slot_label": slot["slot_label"],
                    "start_time": slot["start_time"],
                    "end_time": slot["end_time"],
                    "conflict_with": f"{overlap['subject']} ({format_time_12h(overlap['start_time'])}–{format_time_12h(overlap['end_time'])})",
                })
                continue

            connection.execute(
                """
                INSERT OR IGNORE INTO timetable_slots (
                    teacher_id, class_name, division, schedule_date,
                    schedule_type, slot_label, subject, start_time, end_time,
                    duration_minutes, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    teacher_id,
                    clean_class,
                    clean_div,
                    clean_date,
                    slot["schedule_type"],
                    slot["slot_label"],
                    slot["subject"],
                    slot["start_time"],
                    slot["end_time"],
                    slot["duration_minutes"],
                    now_iso,
                ),
            )
            slot_row = connection.execute(
                """
                SELECT id FROM timetable_slots
                WHERE teacher_id = ? AND class_name = ? AND division = ?
                  AND schedule_date = ? AND start_time = ?
                LIMIT 1
                """,
                (teacher_id, clean_class, clean_div, clean_date, slot["start_time"]),
            ).fetchone()
            timetable_slot_id = slot_row["id"] if slot_row else None

            base_session = f"{slot['slot_label']} · {slot['subject']} ({clean_class} {clean_div} {slot['start_time']})"
            session_name = base_session
            suffix = 2
            while connection.execute(
                "SELECT 1 FROM lectures WHERE lecture_date = ? AND session_name = ? LIMIT 1",
                (clean_date, session_name),
            ).fetchone():
                session_name = f"{base_session} #{suffix}"
                suffix += 1

            cursor = connection.execute(
                """
                INSERT INTO lectures (
                    teacher_id, class_name, division, subject,
                    lecture_date, start_time, end_time, session_name, notes,
                    lecture_type, slot_label, timetable_slot_id, session_status, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Scheduled', ?)
                """,
                (
                    teacher_id,
                    clean_class,
                    clean_div,
                    slot["subject"],
                    clean_date,
                    slot["start_time"],
                    slot["end_time"],
                    session_name,
                    f"Auto-generated {slot['schedule_type'].lower()} slot",
                    slot["schedule_type"],
                    slot["slot_label"],
                    timetable_slot_id,
                    now_iso,
                ),
            )
            created_lectures.append({
                "id": cursor.lastrowid,
                "slot_label": slot["slot_label"],
                "subject": slot["subject"],
                "lecture_type": slot["schedule_type"],
                "start_time": slot["start_time"],
                "end_time": slot["end_time"],
            })

    return {
        "created": created_lectures,
        "skipped": skipped_slots,
        "conflicts": conflicts,
    }


def ensure_daily_timetable_lectures(teacher_id=None, target_date=None, now=None):
    """
    Idempotently initialize daily lectures for active teacher(s) without creating
    duplicates or overlapping existing slots.
    - Respects weekly-off settings and configured holidays (skips creation on off/holiday dates).
    - Uses ONLY active confirmed Semester Timetable entries matching the current day,
      semester, division, and effective date range (never hardcodes 'Machine Learning'
      or assumes 7 daily lectures).
    """
    current = ist_now(now)
    clean_date = (target_date or current.strftime("%Y-%m-%d")).strip()
    target_dt = datetime.strptime(clean_date, "%Y-%m-%d")
    target_weekday = target_dt.weekday()
    now_iso = current.strftime("%Y-%m-%d %H:%M:%S")

    created = []
    skipped = 0
    skipped_off_teachers = []
    teachers_without_timetable = []

    with _DAILY_TIMETABLE_LOCK:
        with _db_cursor() as connection:
            if teacher_id is not None:
                teachers = connection.execute(
                    "SELECT * FROM teachers WHERE id = ? AND is_active = 1",
                    (int(teacher_id),),
                ).fetchall()
            else:
                teachers = connection.execute(
                    "SELECT * FROM teachers WHERE is_active = 1 ORDER BY id ASC"
                ).fetchall()

            for teacher in teachers:
                t_id = teacher["id"]
                off_info = is_weekly_off_or_holiday(t_id, clean_date, connection=connection)
                if off_info["is_off"]:
                    skipped_off_teachers.append({
                        "teacher_id": t_id,
                        "reason": off_info["reason"],
                    })
                    continue

                clean_class = (teacher["class_name"] or "").strip()
                clean_div = (teacher["division"] or "").strip()

                has_sem_entries_row = connection.execute(
                    "SELECT 1 FROM semester_timetable_entries WHERE teacher_id = ? AND is_active = 1 LIMIT 1",
                    (t_id,),
                ).fetchone()

                if not has_sem_entries_row:
                    teachers_without_timetable.append(t_id)

                # Select active semester timetable entries matching target_weekday and date range.
                sem_rows = connection.execute(
                    """
                    SELECT e.*, s.start_date AS sem_start, s.end_date AS sem_end, s.is_active AS sem_active
                    FROM semester_timetable_entries e
                    LEFT JOIN semesters s ON e.semester_id = s.id
                    WHERE e.teacher_id = ?
                      AND e.is_active = 1
                      AND e.day_of_week = ?
                      AND (e.semester_id IS NULL OR (s.is_active = 1 AND s.start_date <= ? AND s.end_date >= ?))
                      AND (e.effective_from IS NULL OR e.effective_from = '' OR e.effective_from <= ?)
                      AND (e.effective_to IS NULL OR e.effective_to = '' OR e.effective_to >= ?)
                    ORDER BY e.start_time ASC, e.id ASC
                    """,
                    (t_id, target_weekday, clean_date, clean_date, clean_date, clean_date),
                ).fetchall()

                slots_to_create = []

                if not has_sem_entries_row:
                    for label, start_time, end_time in DAILY_FIXED_TIMETABLE:
                        slots_to_create.append({
                            "class_name": clean_class,
                            "division": clean_div,
                            "subject": label,
                            "start_time": start_time,
                            "end_time": end_time,
                            "lecture_type": "Theory",
                            "slot_label": label,
                            "room": "",
                            "notes": "Auto-generated default timetable",
                            "assigned_teacher": "",
                            "semester_id": None,
                            "semester_entry_id": None,
                        })
                else:
                    for sr in sem_rows:
                        slots_to_create.append({
                            "class_name": sr["class_name"],
                            "division": sr["division"],
                            "subject": sr["subject"],
                            "start_time": sr["start_time"],
                            "end_time": sr["end_time"],
                            "lecture_type": sr["lecture_type"] or "Theory",
                            "slot_label": sr["slot_label"] or sr["subject"],
                            "room": sr["room"] or "",
                            "notes": sr["notes"] or "Auto-generated from semester timetable",
                            "assigned_teacher": sr["assigned_teacher"] or "",
                            "semester_id": sr["semester_id"],
                            "semester_entry_id": sr["id"],
                        })

                for slot in slots_to_create:
                    s_class = (slot["class_name"] or clean_class).strip()
                    s_div = (slot["division"] or clean_div).strip()
                    if not s_class or not s_div:
                        continue
                    start_time = slot["start_time"]
                    end_time = slot["end_time"]
                    slot_label = slot["slot_label"]
                    subj = slot["subject"]
                    lec_type = slot["lecture_type"] if slot["lecture_type"] in ("Theory", "Practical") else "Theory"

                    existing_exact = connection.execute(
                        """
                        SELECT id FROM lectures
                        WHERE teacher_id = ?
                          AND LOWER(TRIM(class_name)) = LOWER(TRIM(?))
                          AND LOWER(TRIM(division)) = LOWER(TRIM(?))
                          AND lecture_date = ?
                          AND start_time = ?
                        LIMIT 1
                        """,
                        (t_id, s_class, s_div, clean_date, start_time),
                    ).fetchone()
                    if existing_exact:
                        skipped += 1
                        continue

                    overlap = find_overlapping_lecture(
                        teacher_id=t_id,
                        class_name=s_class,
                        division=s_div,
                        lecture_date=clean_date,
                        start_time=start_time,
                        end_time=end_time,
                        connection=connection,
                    )
                    if overlap:
                        skipped += 1
                        continue

                    dur_mins = 60
                    try:
                        st_dt = datetime.strptime(start_time, "%H:%M")
                        en_dt = datetime.strptime(end_time, "%H:%M")
                        dur_mins = max(1, int((en_dt - st_dt).total_seconds() // 60))
                    except ValueError:
                        pass

                    connection.execute(
                        """
                        INSERT OR IGNORE INTO timetable_slots (
                            teacher_id, class_name, division, schedule_date,
                            schedule_type, slot_label, subject, start_time, end_time,
                            duration_minutes, created_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            t_id,
                            s_class,
                            s_div,
                            clean_date,
                            lec_type,
                            slot_label or subj,
                            subj,
                            start_time,
                            end_time,
                            dur_mins,
                            now_iso,
                        ),
                    )
                    slot_row = connection.execute(
                        """
                        SELECT id FROM timetable_slots
                        WHERE teacher_id = ? AND class_name = ? AND division = ?
                          AND schedule_date = ? AND start_time = ?
                        LIMIT 1
                        """,
                        (t_id, s_class, s_div, clean_date, start_time),
                    ).fetchone()
                    timetable_slot_id = slot_row["id"] if slot_row else None

                    base_session = (
                        f"{slot_label or subj} · {subj} "
                        f"({s_class} {s_div} {start_time})"
                    )
                    session_name = base_session
                    suffix = 2
                    while connection.execute(
                        "SELECT 1 FROM lectures WHERE lecture_date = ? AND session_name = ? LIMIT 1",
                        (clean_date, session_name),
                    ).fetchone():
                        session_name = f"{base_session} #{suffix}"
                        suffix += 1

                    try:
                        cursor = connection.execute(
                            """
                            INSERT INTO lectures (
                                teacher_id, class_name, division, subject,
                                lecture_date, start_time, end_time, session_name, notes,
                                lecture_type, slot_label, timetable_slot_id, session_status,
                                room, semester_id, semester_entry_id, assigned_teacher,
                                is_extra, created_at
                            )
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Scheduled', ?, ?, ?, ?, 0, ?)
                            """,
                            (
                                t_id,
                                s_class,
                                s_div,
                                subj,
                                clean_date,
                                start_time,
                                end_time,
                                session_name,
                                slot["notes"],
                                lec_type,
                                slot_label,
                                timetable_slot_id,
                                slot["room"] or None,
                                slot["semester_id"],
                                slot["semester_entry_id"],
                                slot["assigned_teacher"] or None,
                                now_iso,
                            ),
                        )
                        created.append({
                            "id": cursor.lastrowid,
                            "teacher_id": t_id,
                            "slot_label": slot_label,
                            "subject": subj,
                            "lecture_type": lec_type,
                            "lecture_date": clean_date,
                            "start_time": start_time,
                            "end_time": end_time,
                            "class_name": s_class,
                            "division": s_div,
                            "assigned_teacher": slot["assigned_teacher"] or None,
                        })
                    except sqlite3.IntegrityError:
                        skipped += 1

    return {
        "date": clean_date,
        "created": created,
        "skipped": skipped,
        "skipped_off": len(skipped_off_teachers) > 0 and len(created) == 0,
        "skipped_off_teachers": skipped_off_teachers,
        "no_active_timetable": len(teachers_without_timetable) > 0 and len(created) == 0,
    }


def reconcile_stale_running_lectures(running_lecture_id=None, now=None):
    """
    Reconcile any lectures left in 'Running' state from a previous crashed or stopped
    server process without fabricating attendance.
    """
    current = ist_now(now)
    current_date = current.strftime("%Y-%m-%d")
    current_hhmm = current.strftime("%H:%M")
    now_iso = current.strftime("%Y-%m-%d %H:%M:%S")
    updated = 0

    with _db_cursor() as connection:
        rows = connection.execute(
            """
            SELECT l.id, l.lecture_date, l.end_time, l.status_reason,
                   (
                       SELECT COUNT(DISTINCT a.student_name)
                       FROM attendance a
                       WHERE a.lecture_id = l.id
                   ) AS recorded_count
            FROM lectures l
            WHERE l.session_status = 'Running'
            """
        ).fetchall()

        for row in rows:
            if running_lecture_id is not None and row["id"] == running_lecture_id:
                continue
            has_ended = (
                row["lecture_date"] < current_date
                or (row["lecture_date"] == current_date and current_hhmm >= row["end_time"])
            )
            if row["recorded_count"] > 0 and has_ended:
                new_status = "Completed"
                reason = row["status_reason"] or "Previous session ended"
            elif has_ended:
                new_status = "Missed"
                reason = row["status_reason"] or "Application was offline before lecture completed"
            else:
                new_status = "Scheduled"
                reason = "Previous session interrupted; ready to resume"

            connection.execute(
                """
                UPDATE lectures
                SET session_status = ?,
                    status_reason = ?,
                    last_ended_at = COALESCE(last_ended_at, ?)
                WHERE id = ?
                """,
                (new_status, reason, now_iso, row["id"]),
            )
            updated += 1

    return updated


def delete_lecture_for_teacher(teacher_id, lecture_id):
    with _db_cursor() as connection:
        row = connection.execute(
            "SELECT extra_lecture_id FROM lectures WHERE id = ? AND teacher_id = ?",
            (lecture_id, teacher_id),
        ).fetchone()
        if not row:
            return False
        if row["extra_lecture_id"]:
            connection.execute(
                "DELETE FROM extra_lectures WHERE id = ? AND teacher_id = ?",
                (row["extra_lecture_id"], teacher_id),
            )
        cursor = connection.execute(
            "DELETE FROM lectures WHERE id = ? AND teacher_id = ?",
            (lecture_id, teacher_id),
        )
        return cursor.rowcount > 0


class ExtraLectureConflictError(ValueError):
    """Raised when an extra lecture overlaps an existing lecture or active timetable slot."""

    def __init__(self, message, conflicts=None):
        super().__init__(message)
        self.conflicts = conflicts or []


def find_extra_lecture_conflicts(
    teacher_id,
    class_name,
    division,
    lecture_date,
    start_time,
    end_time,
    exclude_lecture_id=None,
    connection=None,
):
    """
    Detect time overlaps against both existing scheduled/extra lectures on lecture_date
    and active recurring semester timetable entries applicable to that weekday and date range.
    """
    clean_class = (class_name or "").strip()
    clean_div = (division or "").strip()
    clean_date = (lecture_date or "").strip()
    target_weekday = datetime.strptime(clean_date, "%Y-%m-%d").weekday()

    def _query(conn):
        conflicts = []
        sql = """
            SELECT id, subject, start_time, end_time, class_name, division,
                   COALESCE(is_extra, 0) AS is_extra,
                   COALESCE(session_status, 'Scheduled') AS session_status
            FROM lectures
            WHERE teacher_id = ?
              AND LOWER(TRIM(class_name)) = LOWER(TRIM(?))
              AND LOWER(TRIM(division)) = LOWER(TRIM(?))
              AND lecture_date = ?
              AND COALESCE(session_status, 'Scheduled') != 'Cancelled'
              AND start_time < ?
              AND end_time > ?
        """
        params = [teacher_id, clean_class, clean_div, clean_date, end_time, start_time]
        if exclude_lecture_id is not None:
            sql += " AND id != ?"
            params.append(int(exclude_lecture_id))
        lec_rows = conn.execute(sql, params).fetchall()
        for r in lec_rows:
            conflicts.append({
                "source": "extra_lecture" if r["is_extra"] else "lecture",
                "lecture_id": r["id"],
                "subject": r["subject"],
                "start_time": r["start_time"],
                "end_time": r["end_time"],
                "class_name": r["class_name"],
                "division": r["division"],
                "session_status": r["session_status"],
            })

        # Also check recurring semester timetable slots for that weekday/date range
        # that haven't already been accounted for above.
        tt_rows = conn.execute(
            """
            SELECT e.id, e.subject, e.start_time, e.end_time, e.class_name, e.division,
                   s.name AS semester_name
            FROM semester_timetable_entries e
            LEFT JOIN semesters s ON e.semester_id = s.id
            WHERE e.teacher_id = ?
              AND e.is_active = 1
              AND e.day_of_week = ?
              AND LOWER(TRIM(e.class_name)) = LOWER(TRIM(?))
              AND LOWER(TRIM(e.division)) = LOWER(TRIM(?))
              AND (e.semester_id IS NULL OR (s.is_active = 1 AND s.start_date <= ? AND s.end_date >= ?))
              AND (e.effective_from IS NULL OR e.effective_from = '' OR e.effective_from <= ?)
              AND (e.effective_to IS NULL OR e.effective_to = '' OR e.effective_to >= ?)
              AND e.start_time < ?
              AND e.end_time > ?
            ORDER BY e.start_time ASC
            """,
            (
                teacher_id,
                target_weekday,
                clean_class,
                clean_div,
                clean_date,
                clean_date,
                clean_date,
                clean_date,
                end_time,
                start_time,
            ),
        ).fetchall()
        for tr in tt_rows:
            already_listed = any(
                c["start_time"] == tr["start_time"] and c["end_time"] == tr["end_time"]
                for c in conflicts
            )
            if not already_listed:
                conflicts.append({
                    "source": "semester_timetable",
                    "entry_id": tr["id"],
                    "subject": tr["subject"],
                    "start_time": tr["start_time"],
                    "end_time": tr["end_time"],
                    "class_name": tr["class_name"],
                    "division": tr["division"],
                    "semester_name": tr["semester_name"] or "",
                })
        return conflicts

    if connection is not None:
        return _query(connection)
    with _db_cursor() as conn:
        return _query(conn)


def create_extra_lecture(
    teacher_id,
    subject,
    lecture_date,
    start_time,
    end_time,
    class_name,
    division,
    assigned_teacher="",
    lecture_type="Theory",
    notes="",
    session_name="",
):
    """
    Create a one-off Extra Lecture stored separately in extra_lectures while linking
    a lecture row (is_extra=1) so it appears on the normal dashboard and attendance history.
    Raises ExtraLectureConflictError on time overlap without overwriting existing lectures.
    """
    clean_subj = " ".join((subject or "").strip().split())
    clean_date = (lecture_date or "").strip()
    clean_start = (start_time or "").strip()
    clean_end = (end_time or "").strip()
    clean_class = (class_name or "").strip()
    clean_div = (division or "").strip()
    clean_teacher = (assigned_teacher or "").strip()
    clean_type = (lecture_type or "Theory").strip()
    if clean_type not in ("Theory", "Practical"):
        clean_type = "Theory"
    clean_notes = (notes or "").strip()

    if not all([clean_subj, clean_date, clean_start, clean_end, clean_class, clean_div]):
        raise ValueError("Subject, date, start time, end time, class, and division are required.")

    _validate_date_str(clean_date, "Extra lecture date")
    try:
        st_dt = datetime.strptime(clean_start, "%H:%M")
        en_dt = datetime.strptime(clean_end, "%H:%M")
    except ValueError:
        raise ValueError("Start and end times must be in HH:MM format.")
    if en_dt <= st_dt:
        raise ValueError("End time must be later than start time.")

    now_iso = ist_now().strftime("%Y-%m-%d %H:%M:%S")

    with _db_cursor() as connection:
        conflicts = find_extra_lecture_conflicts(
            teacher_id=teacher_id,
            class_name=clean_class,
            division=clean_div,
            lecture_date=clean_date,
            start_time=clean_start,
            end_time=clean_end,
            connection=connection,
        )
        if conflicts:
            conflict_desc = "; ".join(
                f"'{c['subject']}' ({format_time_12h(c['start_time'])}–{format_time_12h(c['end_time'])}, "
                f"{'recurring timetable' if c['source'] == 'semester_timetable' else 'scheduled lecture'})"
                for c in conflicts
            )
            raise ExtraLectureConflictError(
                f"Time overlap with {conflict_desc} for {clean_class} ({clean_div}) on {clean_date}. "
                "Please choose a non-overlapping time or cancel/edit the conflicting slot first.",
                conflicts=conflicts,
            )

        # If a Cancelled lecture occupies the exact same UNIQUE key (date, start_time, class, div),
        # reject cleanly rather than silently overwriting it.
        exact_cancelled = connection.execute(
            """
            SELECT id, subject FROM lectures
            WHERE teacher_id = ?
              AND lecture_date = ?
              AND start_time = ?
              AND class_name = ?
              AND division = ?
            LIMIT 1
            """,
            (teacher_id, clean_date, clean_start, clean_class, clean_div),
        ).fetchone()
        if exact_cancelled:
            raise ExtraLectureConflictError(
                f"A lecture entry ('{exact_cancelled['subject']}') already exists at {format_time_12h(clean_start)} on {clean_date}. "
                "Choose a different start time or remove the existing slot first.",
                conflicts=[{
                    "source": "lecture",
                    "lecture_id": exact_cancelled["id"],
                    "subject": exact_cancelled["subject"],
                    "start_time": clean_start,
                    "end_time": clean_end,
                }],
            )

        base_session = (session_name or "").strip() or f"Extra · {clean_subj} ({clean_class} {clean_div} {clean_start})"
        final_session = base_session
        suffix = 2
        while connection.execute(
            "SELECT 1 FROM lectures WHERE lecture_date = ? AND session_name = ? LIMIT 1",
            (clean_date, final_session),
        ).fetchone():
            final_session = f"{base_session} #{suffix}"
            suffix += 1

        ext_cur = connection.execute(
            """
            INSERT INTO extra_lectures (
                teacher_id, subject, lecture_date, start_time, end_time,
                class_name, division, assigned_teacher, lecture_type, notes,
                created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                teacher_id,
                clean_subj,
                clean_date,
                clean_start,
                clean_end,
                clean_class,
                clean_div,
                clean_teacher or None,
                clean_type,
                clean_notes or None,
                now_iso,
                now_iso,
            ),
        )
        extra_id = ext_cur.lastrowid

        lec_cur = connection.execute(
            """
            INSERT INTO lectures (
                teacher_id, class_name, division, subject,
                lecture_date, start_time, end_time, session_name, notes,
                lecture_type, slot_label, session_status, assigned_teacher,
                is_extra, extra_lecture_id, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Extra Lecture', 'Scheduled', ?, 1, ?, ?)
            """,
            (
                teacher_id,
                clean_class,
                clean_div,
                clean_subj,
                clean_date,
                clean_start,
                clean_end,
                final_session,
                clean_notes,
                clean_type,
                clean_teacher or None,
                extra_id,
                now_iso,
            ),
        )
        lecture_id = lec_cur.lastrowid
        connection.execute(
            "UPDATE extra_lectures SET lecture_id = ? WHERE id = ?",
            (lecture_id, extra_id),
        )
        record_audit_log(
            teacher_id,
            "extra_lecture_created",
            "extra_lecture",
            extra_id,
            f"Scheduled extra lecture '{clean_subj}' on {clean_date} {format_time_12h(clean_start)}–{format_time_12h(clean_end)} for {clean_class} ({clean_div}).",
            details={"lecture_id": lecture_id, "assigned_teacher": clean_teacher},
            connection=connection,
        )
        return {"extra_id": extra_id, "lecture_id": lecture_id}


def list_extra_lectures_for_teacher(teacher_id, lecture_date=None):
    with _db_cursor() as connection:
        sql = """
            SELECT el.*, l.session_status,
                   (SELECT COUNT(DISTINCT a.student_name) FROM attendance a WHERE a.lecture_id = el.lecture_id) AS recorded_count
            FROM extra_lectures el
            LEFT JOIN lectures l ON el.lecture_id = l.id
            WHERE el.teacher_id = ?
        """
        params = [teacher_id]
        if lecture_date:
            sql += " AND el.lecture_date = ?"
            params.append(lecture_date)
        sql += " ORDER BY el.lecture_date DESC, el.start_time ASC, el.id DESC"
        return [dict(r) for r in connection.execute(sql, params).fetchall()]


def delete_extra_lecture_for_teacher(teacher_id, extra_id):
    with _db_cursor() as connection:
        row = connection.execute(
            "SELECT * FROM extra_lectures WHERE id = ? AND teacher_id = ?",
            (extra_id, teacher_id),
        ).fetchone()
        if not row:
            return False
        if row["lecture_id"]:
            connection.execute(
                "DELETE FROM lectures WHERE id = ? AND teacher_id = ?",
                (row["lecture_id"], teacher_id),
            )
        connection.execute(
            "DELETE FROM extra_lectures WHERE id = ? AND teacher_id = ?",
            (extra_id, teacher_id),
        )
        record_audit_log(
            teacher_id,
            "extra_lecture_deleted",
            "extra_lecture",
            extra_id,
            f"Deleted extra lecture '{row['subject']}' ({row['lecture_date']} {format_time_12h(row['start_time'])}–{format_time_12h(row['end_time'])}).",
            connection=connection,
        )
        return True


# --- Student Roster Helpers ---

def list_students_for_teacher(teacher_id, class_name=None, division=None):
    with _db_cursor() as connection:
        query = "SELECT * FROM students WHERE teacher_id = ?"
        params = [teacher_id]
        if class_name:
            query += " AND LOWER(TRIM(class_name)) = LOWER(TRIM(?))"
            params.append(class_name)
        if division:
            query += " AND LOWER(TRIM(division)) = LOWER(TRIM(?))"
            params.append(division)
        query += " ORDER BY COALESCE(roll_number, ''), student_name ASC"
        rows = connection.execute(query, params).fetchall()
        return [dict(row) for row in rows]


def get_student_for_teacher(teacher_id, student_id):
    with _db_cursor() as connection:
        row = connection.execute(
            "SELECT * FROM students WHERE id = ? AND teacher_id = ?",
            (student_id, teacher_id),
        ).fetchone()
        return dict(row) if row else None


def find_duplicate_student_for_teacher(
    teacher_id,
    student_name,
    roll_number,
    class_name,
    division,
):
    """Return a user-friendly duplicate error message if student name or roll already exists, else None."""
    clean_name = (student_name or "").strip()
    clean_roll = (roll_number or "").strip()
    clean_class = (class_name or "").strip()
    clean_div = (division or "").strip()
    with _db_cursor() as connection:
        existing_name = connection.execute(
            """
            SELECT id FROM students
            WHERE teacher_id = ?
              AND LOWER(TRIM(student_name)) = LOWER(TRIM(?))
              AND LOWER(TRIM(class_name)) = LOWER(TRIM(?))
              AND LOWER(TRIM(division)) = LOWER(TRIM(?))
            LIMIT 1
            """,
            (teacher_id, clean_name, clean_class, clean_div),
        ).fetchone()
        if existing_name:
            return f"{clean_name} already exists in {clean_class} - {clean_div}."

        if clean_roll:
            existing_roll = connection.execute(
                """
                SELECT student_name FROM students
                WHERE teacher_id = ?
                  AND LOWER(TRIM(class_name)) = LOWER(TRIM(?))
                  AND LOWER(TRIM(division)) = LOWER(TRIM(?))
                  AND LOWER(TRIM(roll_number)) = LOWER(TRIM(?))
                LIMIT 1
                """,
                (teacher_id, clean_class, clean_div, clean_roll),
            ).fetchone()
            if existing_roll:
                return (
                    f"Roll number '{clean_roll}' is already assigned to "
                    f"{existing_roll['student_name']} in {clean_class} - {clean_div}."
                )
    return None


def add_student_for_teacher(
    teacher_id,
    student_name,
    roll_number,
    class_name,
    division,
    registration_status="Enrolled",
    template_status="Ready",
    photo_count=0,
    registration_error=None,
):
    now_iso = ist_now().strftime("%Y-%m-%d %H:%M:%S")
    clean_roll = roll_number.strip() if roll_number and roll_number.strip() else None
    with _db_cursor() as connection:
        cursor = connection.execute(
            """
            INSERT INTO students (
                teacher_id, student_name, roll_number, class_name, division,
                registration_status, template_status, photo_count, registration_error, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                teacher_id,
                student_name.strip(),
                clean_roll,
                class_name.strip(),
                division.strip(),
                registration_status,
                template_status,
                int(photo_count or 0),
                registration_error,
                now_iso,
            ),
        )
        return cursor.lastrowid


def delete_student_for_teacher(teacher_id, student_id):
    with _db_cursor() as connection:
        cursor = connection.execute(
            "DELETE FROM students WHERE id = ? AND teacher_id = ?",
            (student_id, teacher_id),
        )
        return cursor.rowcount > 0


# --- Student Self-Registration & Token Helpers ---

def create_registration_token(
    teacher_id,
    class_name,
    division,
    expires_hours=72,
    max_uses=None,
    label="",
    now=None,
):
    clean_class = (class_name or "").strip()
    clean_div = (division or "").strip()
    if not clean_class or not clean_div:
        raise ValueError("Class and division are required for a registration link.")
    hours = max(1, min(int(expires_hours or 72), 720))
    uses_limit = int(max_uses) if max_uses not in (None, "", 0, "0") else None
    if uses_limit is not None and uses_limit < 1:
        uses_limit = None

    current = ist_now(now)
    now_iso = current.strftime("%Y-%m-%d %H:%M:%S")
    expires_iso = (current + timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
    token_str = secrets.token_urlsafe(24)

    with _db_cursor() as connection:
        cursor = connection.execute(
            """
            INSERT INTO registration_tokens (
                teacher_id, token, class_name, division, label,
                expires_at, max_uses, uses_count, is_revoked, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, ?)
            """,
            (
                teacher_id,
                token_str,
                clean_class,
                clean_div,
                (label or "").strip() or None,
                expires_iso,
                uses_limit,
                now_iso,
            ),
        )
        return {
            "id": cursor.lastrowid,
            "token": token_str,
            "class_name": clean_class,
            "division": clean_div,
            "expires_at": expires_iso,
            "max_uses": uses_limit,
        }


def list_registration_tokens_for_teacher(teacher_id, now=None):
    current_iso = ist_now(now).strftime("%Y-%m-%d %H:%M:%S")
    with _db_cursor() as connection:
        rows = connection.execute(
            """
            SELECT * FROM registration_tokens
            WHERE teacher_id = ?
            ORDER BY created_at DESC, id DESC
            LIMIT 25
            """,
            (teacher_id,),
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            if item["is_revoked"]:
                item["status"] = "Revoked"
            elif item["expires_at"] <= current_iso:
                item["status"] = "Expired"
            elif item["max_uses"] is not None and item["uses_count"] >= item["max_uses"]:
                item["status"] = "Limit Reached"
            else:
                item["status"] = "Active"
            result.append(item)
        return result


def revoke_registration_token(teacher_id, token_id):
    with _db_cursor() as connection:
        cursor = connection.execute(
            "UPDATE registration_tokens SET is_revoked = 1 WHERE id = ? AND teacher_id = ?",
            (token_id, teacher_id),
        )
        return cursor.rowcount > 0


def get_valid_registration_token(token_str, now=None):
    clean_tok = (token_str or "").strip()
    if not clean_tok:
        return None, "Invalid registration link."
    current_iso = ist_now(now).strftime("%Y-%m-%d %H:%M:%S")
    with _db_cursor() as connection:
        row = connection.execute(
            """
            SELECT rt.*, t.full_name AS teacher_name, t.is_active AS teacher_active
            FROM registration_tokens rt
            JOIN teachers t ON rt.teacher_id = t.id
            WHERE rt.token = ?
            LIMIT 1
            """,
            (clean_tok,),
        ).fetchone()
        if not row:
            return None, "This registration link is invalid or no longer exists."
        if not row["teacher_active"]:
            return None, "This registration link is unavailable."
        if row["is_revoked"]:
            return None, "This registration link has been revoked by the teacher."
        if row["expires_at"] <= current_iso:
            return None, "This registration link has expired."
        if row["max_uses"] is not None and row["uses_count"] >= row["max_uses"]:
            return None, "This registration link has reached its maximum number of registrations."
        return dict(row), None


def _validate_registration_candidate_in_conn(
    connection,
    token_str,
    student_name,
    roll_number,
    class_name,
    division,
    consent_given=False,
    now=None,
):
    if not consent_given:
        return None, "Biometric consent is required before registration."

    clean_name = " ".join((student_name or "").strip().split())
    clean_roll = (roll_number or "").strip()
    clean_class = (class_name or "").strip()
    clean_div = (division or "").strip()

    if not clean_name or not clean_roll or not clean_class or not clean_div:
        return None, "Full name, roll number, class, and division are required."

    current = ist_now(now)
    current_iso = current.strftime("%Y-%m-%d %H:%M:%S")

    tok = connection.execute(
        """
        SELECT rt.*, t.is_active AS teacher_active
        FROM registration_tokens rt
        JOIN teachers t ON rt.teacher_id = t.id
        WHERE rt.token = ?
        LIMIT 1
        """,
        ((token_str or "").strip(),),
    ).fetchone()

    if not tok or not tok["teacher_active"] or tok["is_revoked"] or tok["expires_at"] <= current_iso:
        return None, "This registration link is invalid, revoked, or expired."
    if tok["max_uses"] is not None and tok["uses_count"] >= tok["max_uses"]:
        return None, "This registration link has reached its maximum usage limit."

    if (
        clean_class.lower() != tok["class_name"].strip().lower()
        or clean_div.lower() != tok["division"].strip().lower()
    ):
        return None, "Submitted class or division does not match this registration link."

    teacher_id = tok["teacher_id"]
    dup_name = connection.execute(
        """
        SELECT id FROM students
        WHERE teacher_id = ?
          AND LOWER(TRIM(class_name)) = LOWER(TRIM(?))
          AND LOWER(TRIM(division)) = LOWER(TRIM(?))
          AND LOWER(TRIM(student_name)) = LOWER(TRIM(?))
        LIMIT 1
        """,
        (teacher_id, tok["class_name"], tok["division"], clean_name),
    ).fetchone()
    if dup_name:
        return None, f"{clean_name} is already registered in {tok['class_name']} ({tok['division']})."

    dup_roll = connection.execute(
        """
        SELECT id FROM students
        WHERE teacher_id = ?
          AND LOWER(TRIM(class_name)) = LOWER(TRIM(?))
          AND LOWER(TRIM(division)) = LOWER(TRIM(?))
          AND LOWER(TRIM(roll_number)) = LOWER(TRIM(?))
        LIMIT 1
        """,
        (teacher_id, tok["class_name"], tok["division"], clean_roll),
    ).fetchone()
    if dup_roll:
        return None, f"Roll number '{clean_roll}' is already registered in {tok['class_name']} ({tok['division']})."

    return {
        "tok": dict(tok),
        "clean_name": clean_name,
        "clean_roll": clean_roll,
        "current_iso": current_iso,
    }, None


def validate_student_registration_candidate(
    token_str,
    student_name,
    roll_number,
    class_name,
    division,
    consent_given=False,
    now=None,
):
    with _db_cursor() as connection:
        info, err = _validate_registration_candidate_in_conn(
            connection=connection,
            token_str=token_str,
            student_name=student_name,
            roll_number=roll_number,
            class_name=class_name,
            division=division,
            consent_given=consent_given,
            now=now,
        )
        return (info is not None), err


def register_student_from_token(
    token_str,
    student_name,
    roll_number,
    class_name,
    division,
    institutional_id=None,
    consent_given=False,
    photo_count=0,
    now=None,
):
    """
    Validate token, class/division, consent, and uniqueness in one transaction,
    creating a Pending student record ready for SFace template generation.
    """
    clean_inst = (institutional_id or "").strip() or None

    with _db_cursor() as connection:
        info, err = _validate_registration_candidate_in_conn(
            connection=connection,
            token_str=token_str,
            student_name=student_name,
            roll_number=roll_number,
            class_name=class_name,
            division=division,
            consent_given=consent_given,
            now=now,
        )
        if err:
            return None, err

        tok = info["tok"]
        clean_name = info["clean_name"]
        clean_roll = info["clean_roll"]
        current_iso = info["current_iso"]
        teacher_id = tok["teacher_id"]

        try:
            cursor = connection.execute(
                """
                INSERT INTO students (
                    teacher_id, student_name, roll_number, class_name, division,
                    institutional_id, registration_status, template_status,
                    consent_given, consent_at, photo_count, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 'Pending', 'Pending', 1, ?, ?, ?)
                """,
                (
                    teacher_id,
                    clean_name,
                    clean_roll,
                    tok["class_name"],
                    tok["division"],
                    clean_inst,
                    current_iso,
                    int(photo_count),
                    current_iso,
                ),
            )
            connection.execute(
                "UPDATE registration_tokens SET uses_count = uses_count + 1 WHERE id = ?",
                (tok["id"],),
            )
            return {
                "student_id": cursor.lastrowid,
                "teacher_id": teacher_id,
                "student_name": clean_name,
                "class_name": tok["class_name"],
                "division": tok["division"],
            }, None
        except sqlite3.IntegrityError:
            return None, "Duplicate student name or roll number in this class and division."


def update_student_template_status(
    teacher_id,
    student_id,
    registration_status,
    template_status,
    registration_error=None,
    photo_count=None,
):
    with _db_cursor() as connection:
        row = connection.execute(
            "SELECT photo_count FROM students WHERE id = ? AND teacher_id = ?",
            (student_id, teacher_id),
        ).fetchone()
        if not row:
            return False
        new_count = int(photo_count) if photo_count is not None else row["photo_count"]
        connection.execute(
            """
            UPDATE students
            SET registration_status = ?,
                template_status = ?,
                registration_error = ?,
                photo_count = ?
            WHERE id = ? AND teacher_id = ?
            """,
            (
                registration_status,
                template_status,
                registration_error,
                new_count,
                student_id,
                teacher_id,
            ),
        )
        return True


# --- Permission & Review Helpers ---

def list_reviews_for_teacher(teacher_id, status_filter=None):
    with _db_cursor() as connection:
        query = """
            SELECT r.*,
                   l.subject AS lecture_subject,
                   l.class_name AS lecture_class,
                   l.division AS lecture_division,
                   l.start_time AS lecture_start_time,
                   l.end_time AS lecture_end_time
            FROM attendance_reviews r
            LEFT JOIN lectures l ON r.lecture_id = l.id AND l.teacher_id = r.teacher_id
            WHERE r.teacher_id = ?
        """
        params = [teacher_id]
        if status_filter and status_filter in ("Pending", "Approved", "Rejected"):
            query += " AND r.review_status = ?"
            params.append(status_filter)
        query += " ORDER BY CASE WHEN r.review_status = 'Pending' THEN 0 ELSE 1 END, r.created_at DESC, r.id DESC"
        rows = connection.execute(query, params).fetchall()
        return [dict(row) for row in rows]


def count_pending_reviews_for_teacher(teacher_id):
    with _db_cursor() as connection:
        row = connection.execute(
            "SELECT COUNT(*) AS cnt FROM attendance_reviews WHERE teacher_id = ? AND review_status = 'Pending'",
            (teacher_id,),
        ).fetchone()
        return row["cnt"] if row else 0


def find_duplicate_review_request(
    teacher_id,
    student_name,
    attendance_date="",
    request_type="",
    lecture_id=None,
):
    """Return an existing Pending review request matching the student and lecture/date."""
    clean_student = (student_name or "").strip()
    clean_date = (attendance_date or "").strip()
    clean_type = (request_type or "").strip()
    if not clean_student:
        return None

    with _db_cursor() as connection:
        if lecture_id is not None:
            lecture = connection.execute(
                "SELECT id, lecture_date FROM lectures WHERE id = ? AND teacher_id = ?",
                (lecture_id, teacher_id),
            ).fetchone()
            if not lecture:
                return None
            row = connection.execute(
                """
                SELECT * FROM attendance_reviews
                WHERE teacher_id = ?
                  AND lecture_id = ?
                  AND LOWER(TRIM(student_name)) = LOWER(TRIM(?))
                  AND review_status = 'Pending'
                LIMIT 1
                """,
                (teacher_id, lecture_id, clean_student),
            ).fetchone()
            return dict(row) if row else None

        if not clean_date:
            return None
        row = connection.execute(
            """
            SELECT * FROM attendance_reviews
            WHERE teacher_id = ?
              AND lecture_id IS NULL
              AND attendance_date = ?
              AND LOWER(TRIM(student_name)) = LOWER(TRIM(?))
              AND LOWER(TRIM(request_type)) = LOWER(TRIM(?))
              AND review_status = 'Pending'
            LIMIT 1
            """,
            (teacher_id, clean_date, clean_student, clean_type),
        ).fetchone()
        return dict(row) if row else None


def create_review_request(
    teacher_id,
    student_name,
    attendance_date,
    request_type,
    requested_status,
    reason,
    lecture_id=None,
    roll_number=None,
    session_name=None,
):
    now_iso = ist_now().strftime("%Y-%m-%d %H:%M:%S")
    clean_roll = roll_number.strip() if roll_number and roll_number.strip() else None
    clean_session = session_name.strip() if session_name and session_name.strip() else None

    with _db_cursor() as connection:
        if lecture_id is not None:
            lecture = connection.execute(
                "SELECT id, lecture_date, session_name FROM lectures WHERE id = ? AND teacher_id = ?",
                (lecture_id, teacher_id),
            ).fetchone()
            if not lecture:
                return None
            if not attendance_date:
                attendance_date = lecture["lecture_date"]
            if not clean_session:
                clean_session = lecture["session_name"]

        cursor = connection.execute(
            """
            INSERT INTO attendance_reviews (
                teacher_id, lecture_id, student_name, roll_number,
                attendance_date, session_name, request_type, requested_status,
                reason, review_status, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'Pending', ?)
            """,
            (
                teacher_id,
                lecture_id,
                student_name.strip(),
                clean_roll,
                attendance_date.strip(),
                clean_session,
                request_type.strip(),
                requested_status.strip(),
                reason.strip(),
                now_iso,
            ),
        )
        return cursor.lastrowid


def decide_review_for_teacher(teacher_id, review_id, decision, teacher_note=""):
    if decision not in ("Approved", "Rejected"):
        return False
    now_iso = ist_now().strftime("%Y-%m-%d %H:%M:%S")
    with _db_cursor() as connection:
        row = connection.execute(
            "SELECT student_name, attendance_date FROM attendance_reviews WHERE id = ? AND teacher_id = ?",
            (review_id, teacher_id),
        ).fetchone()
        if not row:
            return False
        cursor = connection.execute(
            """
            UPDATE attendance_reviews
            SET review_status = ?,
                teacher_note = ?,
                reviewed_by = ?,
                reviewed_at = ?
            WHERE id = ? AND teacher_id = ?
            """,
            (
                decision,
                teacher_note.strip() if teacher_note else "",
                teacher_id,
                now_iso,
                review_id,
                teacher_id,
            ),
        )
        if cursor.rowcount > 0:
            record_audit_log(
                teacher_id,
                "review_decision",
                "attendance_review",
                review_id,
                f"Marked review request #{review_id} for {row['student_name']} ({row['attendance_date']}) as {decision}.",
                details={"decision": decision, "teacher_note": (teacher_note or "").strip()},
                connection=connection,
            )
            return True
        return False


# --- Attendance Computation & Queries ---

def _resolve_review_override_status(review, fallback_status):
    """Apply pending, approved, or explicit manual-absent review overrides consistently."""
    if not review:
        return fallback_status
    rev_status = review.get("review_status")
    if rev_status == "Pending":
        return "Needs Review"
    if rev_status == "Approved":
        return "Approved"
    if rev_status == "Rejected" and (
        review.get("request_type") == "manual_correction"
        or review.get("requested_status") == "Absent"
    ):
        return "Absent"
    return fallback_status


def _compute_arrival_status(attendance_time, lecture_start_time):
    if not attendance_time or not lecture_start_time:
        return "Present"
    try:
        entry_dt = datetime.strptime(attendance_time[:5], "%H:%M")
        start_dt = datetime.strptime(lecture_start_time[:5], "%H:%M")
        if entry_dt > start_dt + timedelta(minutes=LATE_GRACE_MINUTES):
            return "Late"
        return "Present"
    except ValueError:
        return "Present"


def get_lecture_attendance_view(teacher_id, lecture_id, now=None, running_lecture_id=None):
    """
    Build the exact roster + recorded attendance + review status view
    for a single teacher-owned lecture without fabricating data.
    Students are only marked Absent after the lecture and attendance processing finish.
    """
    current = ist_now(now)
    lecture = get_lecture_for_teacher(
        teacher_id,
        lecture_id,
        now=current,
        running_lecture_id=running_lecture_id,
    )
    if not lecture:
        return None

    current_date = current.strftime("%Y-%m-%d")
    current_hhmm = current.strftime("%H:%M")
    has_ended = (
        lecture["lecture_date"] < current_date
        or (lecture["lecture_date"] == current_date and current_hhmm >= lecture["end_time"])
    )
    is_running = (
        (running_lecture_id is not None and lecture["id"] == running_lecture_id)
        or lecture.get("effective_status") == "Running"
    )
    effective_status = lecture.get("effective_status") or "Scheduled"
    attendance_finalized = (not is_running) and has_ended and effective_status == "Completed"

    with _db_cursor() as connection:
        roster = connection.execute(
            """
            SELECT id, student_name, roll_number, class_name, division, created_at
            FROM students
            WHERE teacher_id = ?
              AND LOWER(TRIM(class_name)) = LOWER(TRIM(?))
              AND LOWER(TRIM(division)) = LOWER(TRIM(?))
              AND COALESCE(registration_status, 'Enrolled') = 'Enrolled'
              AND COALESCE(template_status, 'Ready') = 'Ready'
            ORDER BY COALESCE(roll_number, ''), student_name ASC
            """,
            (teacher_id, lecture["class_name"], lecture["division"]),
        ).fetchall()

        attendance_rows = connection.execute(
            """
            SELECT id, student_name, attendance_date, attendance_time,
                   last_seen_time, session_name
            FROM attendance
            WHERE lecture_id = ?
            ORDER BY attendance_time ASC, student_name ASC
            """,
            (lecture["id"],),
        ).fetchall()

        review_rows = connection.execute(
            """
            SELECT *
            FROM attendance_reviews
            WHERE teacher_id = ?
              AND lecture_id = ?
            ORDER BY id DESC
            """,
            (
                teacher_id,
                lecture["id"],
            ),
        ).fetchall()

        unknown_row = connection.execute(
            """
            SELECT COUNT(*) AS total_cnt,
                   COALESCE(SUM(CASE WHEN review_status = 'Pending' THEN 1 ELSE 0 END), 0) AS pending_cnt
            FROM unknown_faces
            WHERE teacher_id = ?
              AND lecture_id = ?
            """,
            (teacher_id, lecture["id"]),
        ).fetchone()

    roster_by_key = {}
    for s in roster:
        key = s["student_name"].strip().lower()
        roster_by_key[key] = {
            "student_id": s["id"],
            "student_name": s["student_name"],
            "roll_number": s["roll_number"],
        }

    reviews_by_key = {}
    for r in review_rows:
        key = r["student_name"].strip().lower()
        if key not in reviews_by_key:
            reviews_by_key[key] = dict(r)

    attendance_by_key = {}
    for a in attendance_rows:
        key = a["student_name"].strip().lower()
        if key not in attendance_by_key:
            attendance_by_key[key] = dict(a)

    records = []
    seen_keys = set()

    # 1. Start with recorded attendance rows.
    for key, att in attendance_by_key.items():
        seen_keys.add(key)
        roster_entry = roster_by_key.get(key)
        review = reviews_by_key.get(key)

        fallback_status = _compute_arrival_status(att["attendance_time"], lecture["start_time"])
        status = _resolve_review_override_status(review, fallback_status)
        source = (
            "Manual Correction"
            if review and review.get("request_type") == "manual_correction" and status in ("Approved", "Absent")
            else "Camera"
        )

        records.append({
            "student_id": roster_entry["student_id"] if roster_entry else None,
            "student_name": roster_entry["student_name"] if roster_entry else att["student_name"],
            "roll_number": (
                roster_entry["roll_number"]
                if roster_entry and roster_entry["roll_number"]
                else (review["roll_number"] if review and review.get("roll_number") else None)
            ),
            "entry_time": att["attendance_time"],
            "last_seen_time": att["last_seen_time"],
            "attendance_date": att["attendance_date"],
            "session_name": att["session_name"],
            "status": status,
            "source": source,
            "review_note": review["reason"] if review else None,
            "teacher_note": review.get("teacher_note") if review else None,
            "review_status": review.get("review_status") if review else None,
            "request_type": review.get("request_type") if review else None,
        })

    # 2. Add enrolled roster students who were not captured by camera.
    for key, student in roster_by_key.items():
        if key in seen_keys:
            continue
        seen_keys.add(key)
        review = reviews_by_key.get(key)
        fallback_status = "Absent" if attendance_finalized else "Pending"
        status = _resolve_review_override_status(review, fallback_status)
        if review:
            source = "Manual Correction" if review.get("request_type") == "manual_correction" else "Exception"
        else:
            source = "Roster"

        records.append({
            "student_id": student["student_id"],
            "student_name": student["student_name"],
            "roll_number": student["roll_number"],
            "entry_time": None,
            "last_seen_time": None,
            "attendance_date": lecture["lecture_date"],
            "session_name": lecture["session_name"],
            "status": status,
            "source": source,
            "review_note": review["reason"] if review else None,
            "teacher_note": review.get("teacher_note") if review else None,
            "review_status": review.get("review_status") if review else None,
            "request_type": review.get("request_type") if review else None,
        })

    # 3. Add any review requests for students not in roster or attendance.
    for key, review in reviews_by_key.items():
        if key in seen_keys:
            continue
        fallback_status = "Absent" if attendance_finalized else "Pending"
        status = _resolve_review_override_status(review, fallback_status)
        source = "Manual Correction" if review.get("request_type") == "manual_correction" else "Exception"

        records.append({
            "student_id": None,
            "student_name": review["student_name"],
            "roll_number": review.get("roll_number"),
            "entry_time": None,
            "last_seen_time": None,
            "attendance_date": review["attendance_date"],
            "session_name": review.get("session_name") or lecture["session_name"],
            "status": status,
            "source": source,
            "review_note": review["reason"],
            "teacher_note": review.get("teacher_note"),
            "review_status": review.get("review_status"),
            "request_type": review.get("request_type"),
        })

    records.sort(key=lambda item: (item["roll_number"] or "zzzz", item["student_name"].lower()))

    present_count = sum(1 for r in records if r["status"] in ("Present", "Late", "Approved"))
    on_time_count = sum(1 for r in records if r["status"] == "Present")
    late_count = sum(1 for r in records if r["status"] == "Late")
    approved_count = sum(1 for r in records if r["status"] == "Approved")
    absent_count = sum(1 for r in records if r["status"] == "Absent")
    pending_count = sum(1 for r in records if r["status"] == "Pending")
    needs_review_count = sum(1 for r in records if r["status"] == "Needs Review")
    unknown_total = int(unknown_row["total_cnt"] or 0) if unknown_row else 0
    unknown_pending = int(unknown_row["pending_cnt"] or 0) if unknown_row else 0

    pending_reviews = [dict(r) for r in review_rows if r["review_status"] == "Pending"]

    return {
        "lecture": lecture,
        "summary": {
            "total_students": len(roster),
            "present": present_count,
            "on_time": on_time_count,
            "late": late_count,
            "approved": approved_count,
            "absent": absent_count,
            "pending": pending_count,
            "needs_review": needs_review_count,
            "unknown_faces": unknown_total,
            "unknown_pending": unknown_pending,
            "attendance_finalized": attendance_finalized,
            "has_roster": len(roster) > 0,
        },
        "records": records,
        "roster": [dict(s) for s in roster],
        "pending_reviews": pending_reviews,
    }


_HISTORY_STATUS_CANONICAL = {
    "present": "Present",
    "late": "Late",
    "approved": "Approved",
    "absent": "Absent",
    "pending": "Pending",
    "review": "Needs Review",
    "needs review": "Needs Review",
    "needs_review": "Needs Review",
    "review required": "Needs Review",
}


def normalize_history_status_filter(status_filter):
    """Normalize a status filter query parameter into canonical DB status or None for All."""
    raw = (status_filter or "").strip().lower()
    if not raw or raw == "all":
        return None
    return _HISTORY_STATUS_CANONICAL.get(raw, status_filter.strip())


def _sort_history_records(records, sort_by="date_desc"):
    mode = (sort_by or "date_desc").strip().lower()
    if mode == "date_asc":
        records.sort(
            key=lambda r: (
                r["attendance_date"],
                r["start_time"],
                (r.get("roll_number") or "zzzz").lower(),
                r["student_name"].lower(),
            )
        )
    elif mode == "student_asc":
        records.sort(
            key=lambda r: (
                r["student_name"].lower(),
                r["attendance_date"],
                r["start_time"],
            )
        )
    elif mode == "student_desc":
        records.sort(
            key=lambda r: (
                r["student_name"].lower(),
                r["attendance_date"],
                r["start_time"],
            ),
            reverse=True,
        )
    elif mode == "status":
        status_order = {
            "Present": 0,
            "Late": 1,
            "Approved": 2,
            "Needs Review": 3,
            "Pending": 4,
            "Absent": 5,
        }
        records.sort(
            key=lambda r: (
                status_order.get(r["status"], 9),
                r["attendance_date"],
                r["start_time"],
                r["student_name"].lower(),
            )
        )
    elif mode == "subject":
        records.sort(
            key=lambda r: (
                (r.get("subject") or "").lower(),
                r["attendance_date"],
                r["start_time"],
                r["student_name"].lower(),
            )
        )
    elif mode == "entry_time_asc":
        records.sort(
            key=lambda r: (
                0 if r.get("entry_time") else 1,
                r.get("entry_time") or "99:99:99",
                r["attendance_date"],
                r["student_name"].lower(),
            )
        )
    elif mode == "entry_time_desc":
        records.sort(
            key=lambda r: (
                1 if r.get("entry_time") else 0,
                r.get("entry_time") or "",
                r["attendance_date"],
                r["student_name"].lower(),
            ),
            reverse=True,
        )
    else:
        # date_desc: newest date first, chronological lectures within each date
        records.sort(
            key=lambda r: (
                int(r["attendance_date"].replace("-", "")) if len(r["attendance_date"]) == 10 and r["attendance_date"].replace("-", "").isdigit() else 0,
            ),
            reverse=True,
        )
        # Stable secondary sort within each date: start_time ASC, roll ASC, name ASC
        records.sort(
            key=lambda r: (
                r["start_time"],
                (r.get("roll_number") or "zzzz").lower(),
                r["student_name"].lower(),
            )
        )
        records.sort(key=lambda r: r["attendance_date"], reverse=True)
    return records


def get_teacher_attendance_history(
    teacher_id,
    lecture_id=None,
    date_from=None,
    date_to=None,
    status_filter=None,
    search=None,
    subject=None,
    sort_by="date_desc",
    now=None,
    running_lecture_id=None,
    class_name=None,
    division=None,
    student_name=None,
):
    current = ist_now(now)
    lectures = list_lectures_for_teacher(
        teacher_id,
        class_name=class_name,
        division=division,
        date_from=date_from,
        date_to=date_to,
        subject=subject,
        running_lecture_id=running_lecture_id,
        now=current,
    )
    if lecture_id is not None:
        lectures = [l for l in lectures if l["id"] == lecture_id]

    canonical_status = normalize_history_status_filter(status_filter)

    status_priority = {
        "Present": 6,
        "Late": 5,
        "Approved": 4,
        "Absent": 3,
        "Needs Review": 2,
        "Pending": 1,
    }
    deduped_by_lec_student = {}
    all_records = []
    target_student_norm = (student_name or "").strip().lower()
    for lecture in lectures:
        view = get_lecture_attendance_view(
            teacher_id,
            lecture["id"],
            now=current,
            running_lecture_id=running_lecture_id,
        )
        if not view:
            continue
        eff = lecture.get("effective_status") or "Scheduled"
        finalized = bool(view["summary"]["attendance_finalized"])
        for row in view["records"]:
            if eff == "Cancelled" and row.get("source") == "Roster":
                continue
            att_date = row.get("attendance_date") or lecture["lecture_date"]
            if date_from and att_date < date_from:
                continue
            if date_to and att_date > date_to:
                continue
            norm_stu = (row.get("student_name") or "").strip().lower()
            if target_student_norm and norm_stu != target_student_norm:
                continue
            enriched = dict(row)
            enriched["lecture_id"] = lecture["id"]
            enriched["subject"] = lecture["subject"]
            enriched["class_name"] = lecture["class_name"]
            enriched["division"] = lecture["division"]
            enriched["start_time"] = lecture["start_time"]
            enriched["end_time"] = lecture["end_time"]
            enriched["lecture_date"] = lecture["lecture_date"]
            enriched["lecture_type"] = lecture.get("lecture_type") or "Theory"
            enriched["slot_label"] = lecture.get("slot_label") or ""
            enriched["room"] = lecture.get("room") or ""
            enriched["assigned_teacher"] = lecture.get("assigned_teacher") or ""
            enriched["is_extra"] = int(lecture.get("is_extra") or 0)
            enriched["lecture_status"] = eff
            enriched["lecture_status_reason"] = lecture.get("status_reason") or ""
            enriched["attendance_finalized"] = finalized

            # Ensure each student is counted at most once per unique lecture.
            dedupe_key = (lecture["id"], norm_stu)
            existing = deduped_by_lec_student.get(dedupe_key)
            if existing is None:
                deduped_by_lec_student[dedupe_key] = enriched
            else:
                new_p = status_priority.get(enriched.get("status"), 0)
                old_p = status_priority.get(existing.get("status"), 0)
                if new_p > old_p:
                    deduped_by_lec_student[dedupe_key] = enriched

    all_records = list(deduped_by_lec_student.values())

    if canonical_status:
        all_records = [r for r in all_records if r["status"] == canonical_status]
    if search:
        q = search.strip().lower()
        all_records = [
            r for r in all_records
            if q in r["student_name"].lower()
            or (r["roll_number"] and q in r["roll_number"].lower())
        ]

    return _sort_history_records(all_records, sort_by=sort_by)


def build_student_wise_history_rows(
    teacher_id,
    records,
    class_name=None,
    division=None,
    search=None,
    student_id=None,
    threshold=75.0,
):
    """Aggregate deduplicated lecture records into exactly one row per registered student."""
    roster = list_students_for_teacher(
        teacher_id,
        class_name=class_name,
        division=division,
    )
    if student_id is not None:
        roster = [s for s in roster if s["id"] == int(student_id)]
    if search:
        q = search.strip().lower()
        roster = [
            s for s in roster
            if q in (s.get("student_name") or "").lower()
            or (s.get("roll_number") and q in s["roll_number"].lower())
        ]

    # Deduplicate input records strictly by (lecture_id, normalized_student_name)
    status_priority = {
        "Present": 6,
        "Late": 5,
        "Approved": 4,
        "Absent": 3,
        "Needs Review": 2,
        "Pending": 1,
    }
    by_student_lec = {}
    for r in records:
        norm_name = (r.get("student_name") or "").strip().lower()
        lec_id = r.get("lecture_id")
        if not norm_name:
            continue
        key = (norm_name, lec_id)
        prev = by_student_lec.get(key)
        if prev is None or status_priority.get(r.get("status"), 0) > status_priority.get(prev.get("status"), 0):
            by_student_lec[key] = r

    grouped = {}
    for (norm_name, _lec_id), r in by_student_lec.items():
        grouped.setdefault(norm_name, []).append(r)

    rows = []
    for stu in roster:
        norm_name = (stu.get("student_name") or "").strip().lower()
        stu_recs = grouped.get(norm_name, [])
        present_cnt = sum(1 for r in stu_recs if r.get("status") == "Present")
        late_cnt = sum(1 for r in stu_recs if r.get("status") == "Late")
        approved_cnt = sum(1 for r in stu_recs if r.get("status") == "Approved")
        attended_cnt = present_cnt + late_cnt + approved_cnt
        absent_cnt = sum(1 for r in stu_recs if r.get("status") == "Absent")
        pending_cnt = sum(1 for r in stu_recs if r.get("status") == "Pending")
        review_cnt = sum(1 for r in stu_recs if r.get("status") == "Needs Review")
        eligible = attended_cnt + absent_cnt
        pct = round((attended_cnt / eligible) * 100.0, 1) if eligible > 0 else None
        status_label = classify_attendance_status(pct, eligible, threshold=threshold)
        rows.append({
            "student_id": stu["id"],
            "student_name": stu["student_name"],
            "roll_number": stu.get("roll_number") or "",
            "class_name": stu.get("class_name") or "",
            "division": stu.get("division") or "",
            "eligible_lectures": eligible,
            "total_records": len(stu_recs),
            "present": present_cnt,
            "late": late_cnt,
            "approved": approved_cnt,
            "attended": attended_cnt,
            "absent": absent_cnt,
            "pending": pending_cnt,
            "needs_review": review_cnt,
            "percentage": pct,
            "attendance_status": status_label,
        })

    rows.sort(key=lambda x: ((x["roll_number"] or "zzz").lower(), x["student_name"].lower()))
    unique_lectures = len({r.get("lecture_id") for r in by_student_lec.values() if r.get("lecture_id") is not None})
    unique_students_in_recs = len({k[0] for k in by_student_lec})
    return {
        "rows": rows,
        "registered_students": len(roster),
        "unique_students_accounted": unique_students_in_recs,
        "lectures_conducted": unique_lectures,
    }


def summarize_attendance_history(records):
    """Compute summary counts directly from the filtered attendance history records."""
    total = len(records)
    present_cnt = sum(1 for r in records if r["status"] == "Present")
    late_cnt = sum(1 for r in records if r["status"] == "Late")
    approved_cnt = sum(1 for r in records if r["status"] == "Approved")
    attended_cnt = present_cnt + late_cnt + approved_cnt
    absent_cnt = sum(1 for r in records if r["status"] == "Absent")
    pending_cnt = sum(1 for r in records if r["status"] == "Pending")
    review_cnt = sum(1 for r in records if r["status"] == "Needs Review")
    missing_cam_cnt = sum(
        1
        for r in records
        if r["status"] == "Pending" and r.get("lecture_status") in ("Missed", "Failed")
    )
    finalized_denom = attended_cnt + absent_cnt
    rate = round((attended_cnt / finalized_denom) * 100.0, 1) if finalized_denom > 0 else None
    return {
        "total": total,
        "attended": attended_cnt,
        "present": present_cnt,
        "late": late_cnt,
        "approved": approved_cnt,
        "absent": absent_cnt,
        "pending": pending_cnt,
        "needs_review": review_cnt,
        "missing_camera_pending": missing_cam_cnt,
        "unique_students": len({(r.get("student_name") or "").strip().lower() for r in records}),
        "unique_lectures": len({r.get("lecture_id") for r in records if r.get("lecture_id") is not None}),
        "unique_dates": len({r.get("attendance_date") for r in records if r.get("attendance_date")}),
        "attendance_rate": rate,
    }


def group_history_records_by_date(records, teacher_id=None, now=None):
    """Group an ordered list of history records by attendance_date, preserving order."""
    today_str = ist_now(now).strftime("%Y-%m-%d")
    groups = []
    by_date = {}
    for row in records:
        d_str = row.get("attendance_date") or row.get("lecture_date") or ""
        grp = by_date.get(d_str)
        if grp is None:
            try:
                dt_obj = datetime.strptime(d_str, "%Y-%m-%d")
                display_date = dt_obj.strftime("%a, %d %b %Y")
                weekday = DAY_NAMES[dt_obj.weekday()]
            except ValueError:
                display_date = d_str
                weekday = ""
            off_info = (
                is_weekly_off_or_holiday(teacher_id, d_str)
                if teacher_id is not None and len(d_str) == 10
                else {"is_holiday": False, "is_weekly_off": False, "is_off": False, "reason": ""}
            )
            grp = {
                "date": d_str,
                "weekday": weekday,
                "display_date": display_date,
                "is_today": d_str == today_str,
                "is_holiday": bool(off_info.get("is_holiday")),
                "is_weekly_off": bool(off_info.get("is_weekly_off")),
                "off_reason": off_info.get("reason") or "",
                "records": [],
                "summary": None,
            }
            by_date[d_str] = grp
            groups.append(grp)
        grp["records"].append(row)

    for grp in groups:
        grp["summary"] = summarize_attendance_history(grp["records"])
    return groups


def is_lecture_active_now(lecture, now=None):
    """Return True if the given lecture's date and half-open [start, end) window include `now`."""
    if not lecture:
        return False
    try:
        sess_status = lecture["session_status"]
    except (KeyError, IndexError):
        sess_status = None
    if (sess_status or "").strip() == "Cancelled":
        return False
    current = ist_now(now)
    current_date = current.strftime("%Y-%m-%d")
    current_hhmm = current.strftime("%H:%M")
    return (
        lecture["lecture_date"] == current_date
        and lecture["start_time"] <= current_hhmm < lecture["end_time"]
    )


def get_active_lecture_for_teacher(teacher_id, now=None, class_name=None, division=None):
    """
    Return the currently active scheduled lecture for `teacher_id`, preferring
    a matching (class_name, division) context if provided.
    """
    if not teacher_id:
        return None
    current = ist_now(now)
    current_date = current.strftime("%Y-%m-%d")
    current_hhmm = current.strftime("%H:%M")

    with _db_cursor() as connection:
        rows = connection.execute(
            """
            SELECT l.*,
                   (
                       SELECT COUNT(DISTINCT a.student_name)
                       FROM attendance a
                       WHERE a.lecture_id = l.id
                   ) AS recorded_count
            FROM lectures l
            WHERE l.teacher_id = ?
              AND l.lecture_date = ?
              AND l.start_time <= ?
              AND l.end_time > ?
              AND COALESCE(l.session_status, 'Scheduled') != 'Cancelled'
            ORDER BY l.start_time ASC, l.id ASC
            """,
            (teacher_id, current_date, current_hhmm, current_hhmm),
        ).fetchall()

    if not rows:
        return None

    lectures = [dict(r) for r in rows]
    if class_name and division:
        target_cls = class_name.strip().lower()
        target_div = division.strip().lower()
        for lec in lectures:
            if (
                lec["class_name"].strip().lower() == target_cls
                and lec["division"].strip().lower() == target_div
            ):
                lec["effective_status"] = compute_lecture_effective_status(lec, now=current)
                return lec

    lectures[0]["effective_status"] = compute_lecture_effective_status(lectures[0], now=current)
    return lectures[0]


def update_lecture_session_status(
    teacher_id,
    lecture_id,
    session_status,
    status_reason=None,
    started_at=None,
    ended_at=None,
):
    """Persist recognition session status for a teacher-owned lecture."""
    allowed = {"Scheduled", "Running", "Completed", "Missed", "Failed", "Cancelled"}
    if session_status not in allowed:
        return False

    with _db_cursor() as connection:
        row = connection.execute(
            "SELECT id, last_started_at, last_ended_at FROM lectures WHERE id = ? AND teacher_id = ?",
            (lecture_id, teacher_id),
        ).fetchone()
        if not row:
            return False

        new_started = started_at if started_at is not None else row["last_started_at"]
        new_ended = ended_at if ended_at is not None else row["last_ended_at"]
        connection.execute(
            """
            UPDATE lectures
            SET session_status = ?,
                status_reason = ?,
                last_started_at = ?,
                last_ended_at = ?
            WHERE id = ? AND teacher_id = ?
            """,
            (session_status, status_reason, new_started, new_ended, lecture_id, teacher_id),
        )
        return True


def increment_lecture_recognition_events(teacher_id, lecture_id, count=1):
    """Increment reliably tracked recognition event count for a teacher-owned lecture."""
    try:
        inc = int(count)
    except (TypeError, ValueError):
        return False
    if inc <= 0:
        return False
    with _db_cursor() as connection:
        cur = connection.execute(
            """
            UPDATE lectures
            SET recognition_events_count = COALESCE(recognition_events_count, 0) + ?
            WHERE id = ? AND teacher_id = ?
            """,
            (inc, lecture_id, teacher_id),
        )
        return cur.rowcount > 0


def update_lecture_camera_telemetry(
    teacher_id,
    lecture_id,
    camera_health_status=None,
    recovery_attempts_delta=0,
    failure_delta=0,
    initialize_zero=False,
):
    """Persist live/session camera health status, recovery attempts, and failures for analytics."""
    rec_delta = max(0, int(recovery_attempts_delta or 0))
    fail_delta = max(0, int(failure_delta or 0))
    with _db_cursor() as connection:
        row = connection.execute(
            """
            SELECT recognition_events_count, camera_recovery_attempts,
                   camera_failure_count, camera_health_status
            FROM lectures
            WHERE id = ? AND teacher_id = ?
            """,
            (lecture_id, teacher_id),
        ).fetchone()
        if not row:
            return False

        new_rec_events = row["recognition_events_count"]
        if initialize_zero and new_rec_events is None:
            new_rec_events = 0

        new_recovery = row["camera_recovery_attempts"]
        if initialize_zero and new_recovery is None:
            new_recovery = 0
        if rec_delta > 0:
            new_recovery = (new_recovery or 0) + rec_delta

        new_failures = row["camera_failure_count"]
        if initialize_zero and new_failures is None:
            new_failures = 0
        if fail_delta > 0:
            new_failures = (new_failures or 0) + fail_delta

        new_health = camera_health_status if camera_health_status is not None else row["camera_health_status"]
        connection.execute(
            """
            UPDATE lectures
            SET recognition_events_count = ?,
                camera_recovery_attempts = ?,
                camera_failure_count = ?,
                camera_health_status = ?
            WHERE id = ? AND teacher_id = ?
            """,
            (new_rec_events, new_recovery, new_failures, new_health, lecture_id, teacher_id),
        )
        return True


def create_recovery_lecture(teacher_id, source_lecture_id, duration_minutes=30, now=None):
    """
    Create a safe live recovery slot starting now without fabricating past attendance.
    """
    source = get_lecture_for_teacher(teacher_id, source_lecture_id)
    if not source:
        return None, "Source lecture not found or unauthorized."

    current = ist_now(now)
    today_date = current.strftime("%Y-%m-%d")
    start_hhmm = current.strftime("%H:%M")

    duration = max(5, min(int(duration_minutes or 30), 180))
    end_dt = current + timedelta(minutes=duration)
    if end_dt.strftime("%Y-%m-%d") != today_date:
        end_hhmm = "23:59"
    else:
        end_hhmm = end_dt.strftime("%H:%M")

    if end_hhmm <= start_hhmm:
        return None, "Not enough time left today to start a recovery window."

    with _db_cursor() as connection:
        overlap = find_overlapping_lecture(
            teacher_id=teacher_id,
            class_name=source["class_name"],
            division=source["division"],
            lecture_date=today_date,
            start_time=start_hhmm,
            end_time=end_hhmm,
            connection=connection,
        )
        if overlap:
            return (
                None,
                f"Cannot create recovery slot because it overlaps with '{overlap['subject']}' ({format_time_12h(overlap['start_time'])}–{format_time_12h(overlap['end_time'])}).",
            )

        slot_tag = source.get("slot_label") or source["subject"]
        base_session = f"Recovery · {slot_tag} ({source['class_name']} {source['division']} {start_hhmm})"
        session_name = base_session
        suffix = 2
        while connection.execute(
            "SELECT 1 FROM lectures WHERE lecture_date = ? AND session_name = ? LIMIT 1",
            (today_date, session_name),
        ).fetchone():
            session_name = f"{base_session} #{suffix}"
            suffix += 1

        now_iso = current.strftime("%Y-%m-%d %H:%M:%S")
        cursor = connection.execute(
            """
            INSERT INTO lectures (
                teacher_id, class_name, division, subject,
                lecture_date, start_time, end_time, session_name, notes,
                lecture_type, slot_label, timetable_slot_id, session_status, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Scheduled', ?)
            """,
            (
                teacher_id,
                source["class_name"],
                source["division"],
                source["subject"],
                today_date,
                start_hhmm,
                end_hhmm,
                session_name,
                f"Recovery session for {slot_tag} ({source['lecture_date']} {format_time_12h(source['start_time'])}–{format_time_12h(source['end_time'])})",
                source.get("lecture_type") or "Theory",
                f"Recovery · {slot_tag}",
                source.get("timetable_slot_id"),
                now_iso,
            ),
        )
        return cursor.lastrowid, None


def _apply_existing_attendance_update(
    connection,
    lecture,
    existing,
    canonical_name,
    current,
    now_time,
    min_last_seen_interval_seconds,
):
    """Idempotently update throttled last_seen_time on an existing attendance row."""
    prev_time_str = existing["last_seen_time"] or existing["attendance_time"]
    try:
        prev_dt = datetime.strptime(
            f"{existing['attendance_date']} {prev_time_str}",
            "%Y-%m-%d %H:%M:%S",
        )
        elapsed = (current - prev_dt).total_seconds()
    except ValueError:
        elapsed = min_last_seen_interval_seconds

    if elapsed >= min_last_seen_interval_seconds:
        connection.execute(
            """
            UPDATE attendance
            SET last_seen_time = ?,
                lecture_id = COALESCE(lecture_id, ?)
            WHERE id = ?
            """,
            (now_time, lecture["id"], existing["id"]),
        )
        return {
            "ok": True,
            "action": "updated_last_seen",
            "student_name": canonical_name,
            "entry_time": existing["attendance_time"],
            "last_seen_time": now_time,
        }

    return {
        "ok": True,
        "action": "already_recorded",
        "student_name": canonical_name,
        "entry_time": existing["attendance_time"],
        "last_seen_time": existing["last_seen_time"],
    }


def record_lecture_attendance(
    teacher_id,
    lecture_id,
    recognized_name,
    now=None,
    min_last_seen_interval_seconds=30,
):
    """
    Record first entry time or throttled last_seen_time for a rostered student
    during an authorized, currently active lecture. Idempotent and concurrency-safe.
    """
    current = ist_now(now)
    raw_name = (recognized_name or "").strip()
    collapsed_name = " ".join(raw_name.split())
    if not collapsed_name:
        return {"ok": False, "reason": "invalid_name"}

    with _ATTENDANCE_WRITE_LOCK:
        with _db_cursor() as connection:
            connection.execute("BEGIN IMMEDIATE")
            lecture = connection.execute(
                "SELECT * FROM lectures WHERE id = ? AND teacher_id = ?",
                (lecture_id, teacher_id),
            ).fetchone()
            if not lecture:
                return {"ok": False, "reason": "unauthorized_lecture"}

            if not is_lecture_active_now(lecture, current):
                return {"ok": False, "reason": "outside_schedule"}

            roster_student = connection.execute(
                """
                SELECT * FROM students
                WHERE teacher_id = ?
                  AND LOWER(TRIM(class_name)) = LOWER(TRIM(?))
                  AND LOWER(TRIM(division)) = LOWER(TRIM(?))
                  AND LOWER(TRIM(student_name)) = LOWER(TRIM(?))
                  AND COALESCE(registration_status, 'Enrolled') = 'Enrolled'
                  AND COALESCE(template_status, 'Ready') = 'Ready'
                LIMIT 1
                """,
                (teacher_id, lecture["class_name"], lecture["division"], raw_name),
            ).fetchone()
            if not roster_student and collapsed_name != raw_name:
                roster_student = connection.execute(
                    """
                    SELECT * FROM students
                    WHERE teacher_id = ?
                      AND LOWER(TRIM(class_name)) = LOWER(TRIM(?))
                      AND LOWER(TRIM(division)) = LOWER(TRIM(?))
                      AND LOWER(TRIM(student_name)) = LOWER(TRIM(?))
                      AND COALESCE(registration_status, 'Enrolled') = 'Enrolled'
                      AND COALESCE(template_status, 'Ready') = 'Ready'
                    LIMIT 1
                    """,
                    (teacher_id, lecture["class_name"], lecture["division"], collapsed_name),
                ).fetchone()
            if not roster_student:
                return {
                    "ok": False,
                    "reason": "unregistered",
                    "student_name": collapsed_name,
                }

            canonical_name = roster_student["student_name"]
            now_time = current.strftime("%H:%M:%S")

            existing_sql = """
                SELECT id, student_name, attendance_date, attendance_time,
                       session_name, last_seen_time, lecture_id
                FROM attendance
                WHERE lecture_id = ?
                  AND LOWER(TRIM(student_name)) = LOWER(TRIM(?))
                LIMIT 1
            """
            existing = connection.execute(
                existing_sql,
                (lecture["id"], canonical_name),
            ).fetchone()

            if existing:
                return _apply_existing_attendance_update(
                    connection,
                    lecture,
                    existing,
                    canonical_name,
                    current,
                    now_time,
                    min_last_seen_interval_seconds,
                )

            try:
                connection.execute(
                    """
                    INSERT INTO attendance (
                        student_name,
                        attendance_date,
                        attendance_time,
                        session_name,
                        last_seen_time,
                        lecture_id
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        canonical_name,
                        lecture["lecture_date"],
                        now_time,
                        lecture["session_name"],
                        None,
                        lecture["id"],
                    ),
                )
            except sqlite3.IntegrityError:
                conflicting = connection.execute(
                    existing_sql,
                    (lecture["id"], canonical_name),
                ).fetchone()
                if conflicting:
                    return _apply_existing_attendance_update(
                        connection,
                        lecture,
                        conflicting,
                        canonical_name,
                        current,
                        now_time,
                        min_last_seen_interval_seconds,
                    )
                return {
                    "ok": True,
                    "action": "already_recorded",
                    "student_name": canonical_name,
                    "entry_time": now_time,
                    "last_seen_time": None,
                }

            return {
                "ok": True,
                "action": "marked_entry",
                "student_name": canonical_name,
                "entry_time": now_time,
                "last_seen_time": None,
            }


# --- Unknown Face Capture & Review Helpers ---

def _safe_delete_unknown_file(rel_path, unknown_dir=None):
    if not rel_path:
        return
    base_dir = (unknown_dir or UNKNOWN_FACES_DIR).resolve()
    try:
        candidate = (base_dir / rel_path).resolve()
        candidate.relative_to(base_dir)
    except (ValueError, OSError):
        return
    if candidate.is_file():
        try:
            candidate.unlink()
        except OSError:
            pass


def record_unknown_face_capture(
    teacher_id,
    lecture_id,
    image_path,
    session_name=None,
    track_id=None,
    confidence_score=None,
    blur_score=None,
    now=None,
):
    current = ist_now(now)
    capture_date = current.strftime("%Y-%m-%d")
    capture_time = current.strftime("%H:%M:%S")
    now_iso = current.strftime("%Y-%m-%d %H:%M:%S")
    with _db_cursor() as connection:
        cursor = connection.execute(
            """
            INSERT INTO unknown_faces (
                teacher_id, lecture_id, capture_date, capture_time,
                image_path, session_name, track_id, confidence_score,
                blur_score, review_status, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'Pending', ?)
            """,
            (
                teacher_id,
                lecture_id,
                capture_date,
                capture_time,
                image_path,
                session_name,
                track_id,
                confidence_score,
                blur_score,
                now_iso,
            ),
        )
        return cursor.lastrowid


def list_unknown_faces_for_teacher(
    teacher_id,
    lecture_id=None,
    capture_date=None,
    status_filter=None,
    limit=100,
):
    with _db_cursor() as connection:
        query = """
            SELECT u.*,
                   l.subject AS lecture_subject,
                   l.class_name AS lecture_class,
                   l.division AS lecture_division,
                   l.start_time AS lecture_start_time,
                   l.end_time AS lecture_end_time
            FROM unknown_faces u
            LEFT JOIN lectures l ON u.lecture_id = l.id AND l.teacher_id = u.teacher_id
            WHERE u.teacher_id = ?
        """
        params = [teacher_id]
        if lecture_id is not None:
            query += " AND u.lecture_id = ?"
            params.append(lecture_id)
        if capture_date:
            query += " AND u.capture_date = ?"
            params.append(capture_date)
        if status_filter and status_filter in ("Pending", "Matched", "Pending Registration", "Registered", "Dismissed"):
            query += " AND u.review_status = ?"
            params.append(status_filter)
        query += " ORDER BY CASE WHEN u.review_status = 'Pending' THEN 0 ELSE 1 END, u.created_at DESC, u.id DESC LIMIT ?"
        params.append(int(limit))
        rows = connection.execute(query, params).fetchall()
        return [dict(r) for r in rows]


def get_unknown_face_for_teacher(teacher_id, capture_id):
    with _db_cursor() as connection:
        row = connection.execute(
            "SELECT * FROM unknown_faces WHERE id = ? AND teacher_id = ?",
            (capture_id, teacher_id),
        ).fetchone()
        return dict(row) if row else None


def mark_unknown_face_registered(teacher_id, capture_id, student_name, note=None):
    """Mark an unknown face capture as Registered only after student & SFace enrollment succeed."""
    now_iso = ist_now().strftime("%Y-%m-%d %H:%M:%S")
    clean_name = (student_name or "").strip()
    clean_note = (note or "").strip() or f"Registered as {clean_name}"
    with _db_cursor() as connection:
        cursor = connection.execute(
            """
            UPDATE unknown_faces
            SET review_status = 'Registered',
                matched_student_name = ?,
                teacher_note = ?,
                reviewed_by = ?,
                reviewed_at = ?
            WHERE id = ? AND teacher_id = ?
              AND review_status IN ('Pending', 'Pending Registration')
            """,
            (clean_name, clean_note, teacher_id, now_iso, int(capture_id), teacher_id),
        )
        return cursor.rowcount > 0


def resolve_unknown_face_for_teacher(
    teacher_id,
    capture_id,
    action,
    matched_student_name=None,
    teacher_note="",
    log_approved_review=False,
    unknown_dir=None,
):
    """
    Resolve an unknown face capture by an authorized teacher.
    Never automatically enrolls templates or writes fake camera attendance.
    """
    capture = get_unknown_face_for_teacher(teacher_id, capture_id)
    if not capture:
        return False, "Unknown face capture not found or unauthorized."

    now_iso = ist_now().strftime("%Y-%m-%d %H:%M:%S")
    clean_note = teacher_note.strip() if teacher_note else ""

    if action == "delete":
        with _db_cursor() as connection:
            cursor = connection.execute(
                "DELETE FROM unknown_faces WHERE id = ? AND teacher_id = ?",
                (capture_id, teacher_id),
            )
            if cursor.rowcount > 0:
                _safe_delete_unknown_file(capture["image_path"], unknown_dir=unknown_dir)
                return True, "Unknown face capture deleted."
        return False, "Unknown face capture not found."

    if action == "dismiss":
        with _db_cursor() as connection:
            connection.execute(
                """
                UPDATE unknown_faces
                SET review_status = 'Dismissed',
                    teacher_note = ?,
                    reviewed_by = ?,
                    reviewed_at = ?
                WHERE id = ? AND teacher_id = ?
                """,
                (clean_note, teacher_id, now_iso, capture_id, teacher_id),
            )
        return True, "Capture dismissed."

    if action == "register":
        with _db_cursor() as connection:
            connection.execute(
                """
                UPDATE unknown_faces
                SET review_status = 'Pending Registration',
                    teacher_note = ?,
                    reviewed_by = ?,
                    reviewed_at = ?
                WHERE id = ? AND teacher_id = ?
                """,
                (clean_note or "Flagged for student self-registration", teacher_id, now_iso, capture_id, teacher_id),
            )
        return True, "Marked for student registration. Student must complete enrollment with details and photos."

    if action == "match":
        clean_student = (matched_student_name or "").strip()
        if not clean_student:
            return False, "Please select an enrolled student to match."

        with _db_cursor() as connection:
            student = connection.execute(
                """
                SELECT id, student_name, roll_number FROM students
                WHERE teacher_id = ? AND LOWER(TRIM(student_name)) = LOWER(TRIM(?))
                LIMIT 1
                """,
                (teacher_id, clean_student),
            ).fetchone()
            if not student:
                return False, "Selected student was not found in your roster."

            canonical_name = student["student_name"]
            connection.execute(
                """
                UPDATE unknown_faces
                SET review_status = 'Matched',
                    matched_student_name = ?,
                    teacher_note = ?,
                    reviewed_by = ?,
                    reviewed_at = ?
                WHERE id = ? AND teacher_id = ?
                """,
                (canonical_name, clean_note, teacher_id, now_iso, capture_id, teacher_id),
            )

            if log_approved_review and capture.get("lecture_id"):
                lecture = connection.execute(
                    "SELECT id, lecture_date, session_name FROM lectures WHERE id = ? AND teacher_id = ?",
                    (capture["lecture_id"], teacher_id),
                ).fetchone()
                if lecture:
                    existing_rev = connection.execute(
                        """
                        SELECT id FROM attendance_reviews
                        WHERE teacher_id = ? AND lecture_id = ? AND LOWER(TRIM(student_name)) = LOWER(TRIM(?))
                        LIMIT 1
                        """,
                        (teacher_id, lecture["id"], canonical_name),
                    ).fetchone()
                    if not existing_rev:
                        connection.execute(
                            """
                            INSERT INTO attendance_reviews (
                                teacher_id, lecture_id, student_name, roll_number,
                                attendance_date, session_name, request_type, requested_status,
                                reason, review_status, teacher_note, reviewed_by, reviewed_at, created_at
                            )
                            VALUES (?, ?, ?, ?, ?, ?, 'camera_miss', 'Present', ?, 'Approved', ?, ?, ?, ?)
                            """,
                            (
                                teacher_id,
                                lecture["id"],
                                canonical_name,
                                student["roll_number"],
                                lecture["lecture_date"],
                                lecture["session_name"],
                                f"Teacher matched unknown capture #{capture_id} ({capture['capture_time']})",
                                clean_note or "Verified from unknown face review",
                                teacher_id,
                                now_iso,
                                now_iso,
                            ),
                        )

        return True, f"Matched capture to {canonical_name}."

    return False, "Unsupported resolution action."


def resolve_pending_unknown_captures_for_track(
    teacher_id,
    lecture_id,
    capture_ids,
    unknown_dir=None,
):
    """
    Safely delete unresolved ('Pending') auto-captures belonging to a track
    whose identity was subsequently confirmed as a registered rostered student.
    Captures already reviewed by a teacher (non-'Pending') are preserved.
    """
    clean_ids = []
    for cid in capture_ids or []:
        try:
            val = int(cid)
        except (TypeError, ValueError):
            continue
        if val > 0:
            clean_ids.append(val)
    if not clean_ids or teacher_id is None or lecture_id is None:
        return 0

    placeholders = ",".join("?" for _ in clean_ids)
    deleted = 0
    with _db_cursor() as connection:
        rows = connection.execute(
            f"""
            SELECT id, image_path
            FROM unknown_faces
            WHERE teacher_id = ?
              AND lecture_id = ?
              AND review_status = 'Pending'
              AND id IN ({placeholders})
            """,
            [teacher_id, lecture_id, *clean_ids],
        ).fetchall()
        if not rows:
            return 0
        row_ids = [r["id"] for r in rows]
        del_placeholders = ",".join("?" for _ in row_ids)
        cursor = connection.execute(
            f"""
            DELETE FROM unknown_faces
            WHERE teacher_id = ?
              AND lecture_id = ?
              AND review_status = 'Pending'
              AND id IN ({del_placeholders})
            """,
            [teacher_id, lecture_id, *row_ids],
        )
        deleted = cursor.rowcount
    if deleted > 0:
        for row in rows:
            _safe_delete_unknown_file(row["image_path"], unknown_dir=unknown_dir)
    return deleted


def prune_unknown_faces(
    teacher_id=None,
    retention_days=UNKNOWN_RETENTION_DAYS,
    max_per_teacher=MAX_UNKNOWN_CAPTURES_PER_TEACHER,
    unknown_dir=None,
    now=None,
):
    """Enforce retention days and per-teacher storage limits for unknown captures."""
    current = ist_now(now)
    cutoff_date = (current - timedelta(days=max(1, int(retention_days)))).strftime("%Y-%m-%d")
    deleted_count = 0

    with _db_cursor() as connection:
        if teacher_id is not None:
            expired = connection.execute(
                "SELECT id, image_path FROM unknown_faces WHERE teacher_id = ? AND capture_date < ?",
                (teacher_id, cutoff_date),
            ).fetchall()
        else:
            expired = connection.execute(
                "SELECT id, image_path FROM unknown_faces WHERE capture_date < ?",
                (cutoff_date,),
            ).fetchall()

        for row in expired:
            connection.execute("DELETE FROM unknown_faces WHERE id = ?", (row["id"],))
            _safe_delete_unknown_file(row["image_path"], unknown_dir=unknown_dir)
            deleted_count += 1

        if teacher_id is not None and max_per_teacher > 0:
            overflow = connection.execute(
                """
                SELECT id, image_path FROM unknown_faces
                WHERE teacher_id = ?
                ORDER BY CASE WHEN review_status = 'Pending' THEN 1 ELSE 0 END ASC, created_at DESC, id DESC
                LIMIT -1 OFFSET ?
                """,
                (teacher_id, int(max_per_teacher)),
            ).fetchall()
            for row in overflow:
                connection.execute("DELETE FROM unknown_faces WHERE id = ?", (row["id"],))
                _safe_delete_unknown_file(row["image_path"], unknown_dir=unknown_dir)
                deleted_count += 1

    return deleted_count


# --- Teacher Settings & Audit Trail ---

def _parse_weekly_off_days(raw_value):
    if raw_value is None:
        return [6]
    if isinstance(raw_value, (list, tuple, set)):
        items = raw_value
    else:
        text = str(raw_value).strip()
        if text == "":
            return []
        items = text.split(",")
    days = set()
    for item in items:
        s = str(item).strip()
        if not s:
            continue
        try:
            d = int(s)
        except ValueError:
            continue
        if 0 <= d <= 6:
            days.add(d)
    return sorted(days)


def _parse_camera_class_map(raw_value):
    if isinstance(raw_value, dict):
        return {str(k): str(v) for k, v in raw_value.items() if str(k).strip() and str(v).strip()}
    if not raw_value:
        return {}
    try:
        parsed = json.loads(raw_value)
    except (TypeError, ValueError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(k).strip(): str(v).strip() for k, v in parsed.items() if str(k).strip() and str(v).strip()}


def get_teacher_settings(teacher_id, connection=None):
    def _query(conn):
        row = conn.execute(
            "SELECT * FROM teacher_settings WHERE teacher_id = ?",
            (teacher_id,),
        ).fetchone()
        if not row:
            return {
                "teacher_id": teacher_id,
                "weekly_off_days": [6],
                "weekly_off_names": [DAY_NAMES[6]],
                "attendance_shortage_threshold": 75.0,
                "active_semester_id": None,
                "camera_class_map": {},
                "google_form_url": "",
                "updated_at": None,
            }
        days = _parse_weekly_off_days(row["weekly_off_days"])
        camera_map = {}
        try:
            camera_map = _parse_camera_class_map(row["camera_class_map"] if "camera_class_map" in row.keys() else "{}")
        except (TypeError, ValueError, IndexError):
            camera_map = {}
        google_form_url = ""
        try:
            if "google_form_url" in row.keys() and row["google_form_url"]:
                google_form_url = str(row["google_form_url"]).strip()
        except (TypeError, ValueError, IndexError):
            google_form_url = ""
        return {
            "teacher_id": row["teacher_id"],
            "weekly_off_days": days,
            "weekly_off_names": [DAY_NAMES[d] for d in days],
            "attendance_shortage_threshold": float(row["attendance_shortage_threshold"] or 75.0),
            "active_semester_id": row["active_semester_id"],
            "camera_class_map": camera_map,
            "google_form_url": google_form_url,
            "updated_at": row["updated_at"],
        }

    if connection is not None:
        return _query(connection)
    with _db_cursor() as conn:
        return _query(conn)


def update_teacher_settings(
    teacher_id,
    weekly_off_days=None,
    attendance_shortage_threshold=None,
    active_semester_id=None,
    clear_active_semester=False,
    camera_class_map=None,
    google_form_url=None,
):
    now_iso = ist_now().strftime("%Y-%m-%d %H:%M:%S")
    with _db_cursor() as connection:
        current = get_teacher_settings(teacher_id, connection=connection)
        if weekly_off_days is None:
            new_days = current["weekly_off_days"]
        else:
            new_days = _parse_weekly_off_days(weekly_off_days)
        days_csv = ",".join(str(d) for d in new_days)

        if attendance_shortage_threshold is None:
            new_threshold = current["attendance_shortage_threshold"]
        else:
            try:
                val = float(attendance_shortage_threshold)
            except (TypeError, ValueError):
                raise ValueError("Attendance shortage threshold must be a valid number.")
            if val < 1.0 or val > 100.0:
                raise ValueError("Attendance shortage threshold must be between 1% and 100%.")
            new_threshold = round(val, 1)

        new_sem_id = current["active_semester_id"]
        if clear_active_semester:
            new_sem_id = None
        elif active_semester_id is not None:
            sem = connection.execute(
                "SELECT id FROM semesters WHERE id = ? AND teacher_id = ?",
                (int(active_semester_id), teacher_id),
            ).fetchone()
            if not sem:
                raise ValueError("Selected semester was not found.")
            new_sem_id = sem["id"]

        if camera_class_map is None:
            new_camera_map = current.get("camera_class_map") or {}
        else:
            new_camera_map = _parse_camera_class_map(camera_class_map)
        camera_json = json.dumps(new_camera_map)

        if google_form_url is None:
            new_google_form_url = current.get("google_form_url") or ""
        else:
            new_google_form_url = str(google_form_url).strip()

        connection.execute(
            """
            INSERT INTO teacher_settings (
                teacher_id, weekly_off_days, attendance_shortage_threshold,
                active_semester_id, camera_class_map, google_form_url, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(teacher_id) DO UPDATE SET
                weekly_off_days = excluded.weekly_off_days,
                attendance_shortage_threshold = excluded.attendance_shortage_threshold,
                active_semester_id = excluded.active_semester_id,
                camera_class_map = excluded.camera_class_map,
                google_form_url = excluded.google_form_url,
                updated_at = excluded.updated_at
            """,
            (teacher_id, days_csv, new_threshold, new_sem_id, camera_json, new_google_form_url, now_iso),
        )
        return get_teacher_settings(teacher_id, connection=connection)


def record_audit_log(
    teacher_id,
    action_type,
    entity_type,
    entity_id,
    summary,
    details=None,
    connection=None,
):
    now_iso = ist_now().strftime("%Y-%m-%d %H:%M:%S")
    details_str = json.dumps(details, default=str) if details is not None else None

    def _insert(conn):
        cur = conn.execute(
            """
            INSERT INTO audit_logs (
                teacher_id, action_type, entity_type, entity_id,
                summary, details_json, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                teacher_id,
                (action_type or "manual_change").strip(),
                (entity_type or "system").strip(),
                entity_id,
                (summary or "").strip(),
                details_str,
                now_iso,
            ),
        )
        return cur.lastrowid

    if connection is not None:
        return _insert(connection)
    with _db_cursor() as conn:
        return _insert(conn)


def list_audit_logs_for_teacher(teacher_id, limit=50):
    with _db_cursor() as connection:
        rows = connection.execute(
            """
            SELECT * FROM audit_logs
            WHERE teacher_id = ?
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (teacher_id, int(limit)),
        ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            try:
                item["details"] = json.loads(item["details_json"]) if item.get("details_json") else None
            except ValueError:
                item["details"] = None
            out.append(item)
        return out


# --- Semester & Timetable Management ---

def _validate_date_str(value, field_name="Date"):
    clean = (value or "").strip()
    if not clean:
        raise ValueError(f"{field_name} is required.")
    try:
        datetime.strptime(clean, "%Y-%m-%d")
    except ValueError:
        raise ValueError(f"{field_name} must be in YYYY-MM-DD format.")
    return clean


def list_semesters_for_teacher(teacher_id):
    with _db_cursor() as connection:
        rows = connection.execute(
            """
            SELECT s.*,
                   (
                       SELECT COUNT(*) FROM semester_timetable_entries e
                       WHERE e.semester_id = s.id AND e.is_active = 1
                   ) AS entry_count
            FROM semesters s
            WHERE s.teacher_id = ?
            ORDER BY s.is_active DESC, s.start_date DESC, s.id DESC
            """,
            (teacher_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_semester_for_teacher(teacher_id, semester_id):
    with _db_cursor() as connection:
        row = connection.execute(
            """
            SELECT s.*,
                   (
                       SELECT COUNT(*) FROM semester_timetable_entries e
                       WHERE e.semester_id = s.id AND e.is_active = 1
                   ) AS entry_count
            FROM semesters s
            WHERE s.id = ? AND s.teacher_id = ?
            """,
            (semester_id, teacher_id),
        ).fetchone()
        return dict(row) if row else None


def get_active_semester_for_teacher(teacher_id, class_name=None, division=None, target_date=None):
    with _db_cursor() as connection:
        sql = "SELECT * FROM semesters WHERE teacher_id = ? AND is_active = 1"
        params = [teacher_id]
        if class_name:
            sql += " AND LOWER(TRIM(class_name)) = LOWER(TRIM(?))"
            params.append(class_name)
        if division:
            sql += " AND LOWER(TRIM(division)) = LOWER(TRIM(?))"
            params.append(division)
        if target_date:
            sql += " AND start_date <= ? AND end_date >= ?"
            params.extend([target_date, target_date])
        sql += " ORDER BY start_date DESC, id DESC LIMIT 1"
        row = connection.execute(sql, params).fetchone()
        return dict(row) if row else None


def _normalize_semester_number(value):
    if value is None or value == "":
        return None
    try:
        num = int(value)
    except (TypeError, ValueError):
        raise ValueError("Semester number must be a whole number (for example 1–8).")
    if num < 1 or num > 12:
        raise ValueError("Semester number must be between 1 and 12.")
    return num


def create_semester(
    teacher_id,
    name,
    class_name,
    division,
    start_date,
    end_date,
    is_active=True,
    notes="",
    academic_year="",
    semester_number=None,
    department="",
):
    clean_name = (name or "").strip()
    clean_class = (class_name or "").strip()
    clean_div = (division or "").strip()
    if not clean_name or not clean_class or not clean_div:
        raise ValueError("Semester name, class, and division are required.")
    s_date = _validate_date_str(start_date, "Semester start date")
    e_date = _validate_date_str(end_date, "Semester end date")
    if e_date < s_date:
        raise ValueError("Semester end date must be on or after the start date.")
    clean_year = (academic_year or "").strip() or None
    clean_dept = (department or "").strip() or None
    clean_sem_num = _normalize_semester_number(semester_number)

    now_iso = ist_now().strftime("%Y-%m-%d %H:%M:%S")
    with _db_cursor() as connection:
        if is_active:
            connection.execute(
                """
                UPDATE semesters
                SET is_active = 0, updated_at = ?
                WHERE teacher_id = ?
                  AND LOWER(TRIM(class_name)) = LOWER(TRIM(?))
                  AND LOWER(TRIM(division)) = LOWER(TRIM(?))
                  AND is_active = 1
                """,
                (now_iso, teacher_id, clean_class, clean_div),
            )
        cur = connection.execute(
            """
            INSERT INTO semesters (
                teacher_id, name, class_name, division, start_date, end_date,
                is_active, notes, academic_year, semester_number, department,
                created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                teacher_id,
                clean_name,
                clean_class,
                clean_div,
                s_date,
                e_date,
                1 if is_active else 0,
                (notes or "").strip() or None,
                clean_year,
                clean_sem_num,
                clean_dept,
                now_iso,
                now_iso,
            ),
        )
        sem_id = cur.lastrowid
        if is_active:
            cur_settings = get_teacher_settings(teacher_id, connection=connection)
            connection.execute(
                """
                INSERT INTO teacher_settings (
                    teacher_id, weekly_off_days, attendance_shortage_threshold,
                    active_semester_id, camera_class_map, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(teacher_id) DO UPDATE SET
                    active_semester_id = excluded.active_semester_id,
                    updated_at = excluded.updated_at
                """,
                (
                    teacher_id,
                    ",".join(str(d) for d in cur_settings["weekly_off_days"]),
                    cur_settings["attendance_shortage_threshold"],
                    sem_id,
                    json.dumps(cur_settings.get("camera_class_map") or {}),
                    now_iso,
                ),
            )
        record_audit_log(
            teacher_id,
            "semester_created",
            "semester",
            sem_id,
            f"Created semester '{clean_name}' ({s_date} to {e_date}) for {clean_class} ({clean_div}).",
            connection=connection,
        )
        return sem_id


def update_semester(
    teacher_id,
    semester_id,
    name,
    class_name,
    division,
    start_date,
    end_date,
    is_active=True,
    notes="",
    academic_year="",
    semester_number=None,
    department="",
):
    clean_name = (name or "").strip()
    clean_class = (class_name or "").strip()
    clean_div = (division or "").strip()
    if not clean_name or not clean_class or not clean_div:
        raise ValueError("Semester name, class, and division are required.")
    s_date = _validate_date_str(start_date, "Semester start date")
    e_date = _validate_date_str(end_date, "Semester end date")
    if e_date < s_date:
        raise ValueError("Semester end date must be on or after the start date.")
    clean_year = (academic_year or "").strip() or None
    clean_dept = (department or "").strip() or None
    clean_sem_num = _normalize_semester_number(semester_number)

    now_iso = ist_now().strftime("%Y-%m-%d %H:%M:%S")
    with _db_cursor() as connection:
        existing = connection.execute(
            "SELECT * FROM semesters WHERE id = ? AND teacher_id = ?",
            (semester_id, teacher_id),
        ).fetchone()
        if not existing:
            return False

        if is_active:
            connection.execute(
                """
                UPDATE semesters
                SET is_active = 0, updated_at = ?
                WHERE teacher_id = ?
                  AND id != ?
                  AND LOWER(TRIM(class_name)) = LOWER(TRIM(?))
                  AND LOWER(TRIM(division)) = LOWER(TRIM(?))
                  AND is_active = 1
                """,
                (now_iso, teacher_id, semester_id, clean_class, clean_div),
            )

        connection.execute(
            """
            UPDATE semesters
            SET name = ?, class_name = ?, division = ?, start_date = ?, end_date = ?,
                is_active = ?, notes = ?, academic_year = ?, semester_number = ?,
                department = ?, updated_at = ?
            WHERE id = ? AND teacher_id = ?
            """,
            (
                clean_name,
                clean_class,
                clean_div,
                s_date,
                e_date,
                1 if is_active else 0,
                (notes or "").strip() or None,
                clean_year,
                clean_sem_num,
                clean_dept,
                now_iso,
                semester_id,
                teacher_id,
            ),
        )
        if is_active:
            connection.execute(
                """
                UPDATE teacher_settings SET active_semester_id = ?, updated_at = ?
                WHERE teacher_id = ?
                """,
                (semester_id, now_iso, teacher_id),
            )
        _refresh_future_unstarted_lectures(connection, teacher_id)
        record_audit_log(
            teacher_id,
            "semester_updated",
            "semester",
            semester_id,
            f"Updated semester '{clean_name}' ({s_date} to {e_date}).",
            connection=connection,
        )
        return True


def delete_semester(teacher_id, semester_id):
    with _db_cursor() as connection:
        sem = connection.execute(
            "SELECT name FROM semesters WHERE id = ? AND teacher_id = ?",
            (semester_id, teacher_id),
        ).fetchone()
        if not sem:
            return False
        _refresh_future_unstarted_lectures(connection, teacher_id)
        # Preserve historical lectures by unlinking semester references before deleting.
        connection.execute(
            "UPDATE lectures SET semester_id = NULL, semester_entry_id = NULL WHERE semester_id = ? AND teacher_id = ?",
            (semester_id, teacher_id),
        )
        # Remove recurring weekly entries belonging to the deleted semester so the scheduler cannot use them.
        connection.execute(
            "DELETE FROM semester_timetable_entries WHERE semester_id = ? AND teacher_id = ?",
            (semester_id, teacher_id),
        )
        connection.execute(
            "UPDATE teacher_settings SET active_semester_id = NULL WHERE teacher_id = ? AND active_semester_id = ?",
            (teacher_id, semester_id),
        )
        connection.execute(
            "DELETE FROM semesters WHERE id = ? AND teacher_id = ?",
            (semester_id, teacher_id),
        )
        record_audit_log(
            teacher_id,
            "semester_deleted",
            "semester",
            semester_id,
            f"Removed semester '{sem['name']}' and its weekly timetable slots (historical lectures and attendance preserved).",
            connection=connection,
        )
        return True


def create_timetable_upload(
    teacher_id,
    class_name,
    division,
    original_filename,
    stored_path,
    ocr_status="Pending",
    ocr_raw_text="",
    ocr_parsed=None,
    semester_id=None,
    ocr_metadata=None,
):
    now_iso = ist_now().strftime("%Y-%m-%d %H:%M:%S")
    parsed_json = json.dumps(ocr_parsed or [])
    meta_json = json.dumps(ocr_metadata or {})
    with _db_cursor() as connection:
        cur = connection.execute(
            """
            INSERT INTO timetable_uploads (
                teacher_id, semester_id, class_name, division,
                original_filename, stored_path, ocr_status,
                ocr_raw_text, ocr_parsed_json, ocr_metadata_json, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                teacher_id,
                semester_id,
                (class_name or "").strip(),
                (division or "").strip(),
                (original_filename or "timetable.png").strip(),
                stored_path,
                ocr_status,
                ocr_raw_text or "",
                parsed_json,
                meta_json,
                now_iso,
            ),
        )
        return cur.lastrowid


def delete_timetable_upload(teacher_id, upload_id, uploads_dir=None):
    """Delete a previously uploaded timetable file record without affecting active entries or attendance."""
    with _db_cursor() as connection:
        row = connection.execute(
            "SELECT * FROM timetable_uploads WHERE id = ? AND teacher_id = ?",
            (upload_id, teacher_id),
        ).fetchone()
        if not row:
            return False
        connection.execute(
            "UPDATE semester_timetable_entries SET source_upload_id = NULL WHERE source_upload_id = ? AND teacher_id = ?",
            (upload_id, teacher_id),
        )
        connection.execute(
            "DELETE FROM timetable_uploads WHERE id = ? AND teacher_id = ?",
            (upload_id, teacher_id),
        )
        record_audit_log(
            teacher_id,
            "timetable_upload_deleted",
            "timetable_upload",
            upload_id,
            f"Deleted uploaded timetable file '{row['original_filename']}' (active schedule and attendance preserved).",
            connection=connection,
        )

    stored_path = (row["stored_path"] or "").strip()
    if stored_path:
        base_dir = Path(uploads_dir or TIMETABLE_UPLOADS_DIR).resolve()
        try:
            file_path = (base_dir / stored_path).resolve()
            file_path.relative_to(base_dir)
            if file_path.is_file():
                file_path.unlink()
        except (ValueError, OSError):
            pass
    return True


def clear_semester_timetable_entries(teacher_id, semester_id, now=None):
    """Remove all weekly timetable slots for a selected semester while preserving the semester and history."""
    with _db_cursor() as connection:
        sem = connection.execute(
            "SELECT id, name FROM semesters WHERE id = ? AND teacher_id = ?",
            (int(semester_id), teacher_id),
        ).fetchone()
        if not sem:
            return False, 0
        refreshed = _refresh_future_unstarted_lectures(connection, teacher_id, now=now)
        connection.execute(
            """
            UPDATE lectures
            SET semester_entry_id = NULL
            WHERE teacher_id = ?
              AND semester_entry_id IN (
                  SELECT id FROM semester_timetable_entries WHERE teacher_id = ? AND semester_id = ?
              )
            """,
            (teacher_id, teacher_id, int(semester_id)),
        )
        cur = connection.execute(
            "DELETE FROM semester_timetable_entries WHERE teacher_id = ? AND semester_id = ?",
            (teacher_id, int(semester_id)),
        )
        deleted_count = int(cur.rowcount or 0)
        record_audit_log(
            teacher_id,
            "timetable_entries_cleared",
            "semester",
            int(semester_id),
            f"Cleared {deleted_count} weekly timetable slot(s) from semester '{sem['name']}' (future unstarted slots refreshed: {refreshed}; historical lectures and attendance preserved).",
            connection=connection,
        )
        return True, deleted_count


def list_timetable_uploads_for_teacher(teacher_id, limit=20):
    with _db_cursor() as connection:
        rows = connection.execute(
            """
            SELECT u.*, s.name AS semester_name
            FROM timetable_uploads u
            LEFT JOIN semesters s ON u.semester_id = s.id
            WHERE u.teacher_id = ?
            ORDER BY u.created_at DESC, u.id DESC
            LIMIT ?
            """,
            (teacher_id, int(limit)),
        ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            try:
                item["ocr_parsed"] = json.loads(item["ocr_parsed_json"]) if item.get("ocr_parsed_json") else []
            except ValueError:
                item["ocr_parsed"] = []
            try:
                item["ocr_metadata"] = json.loads(item["ocr_metadata_json"]) if item.get("ocr_metadata_json") else {}
            except ValueError:
                item["ocr_metadata"] = {}
            out.append(item)
        return out


def get_timetable_upload_for_teacher(teacher_id, upload_id):
    with _db_cursor() as connection:
        row = connection.execute(
            "SELECT * FROM timetable_uploads WHERE id = ? AND teacher_id = ?",
            (upload_id, teacher_id),
        ).fetchone()
        if not row:
            return None
        item = dict(row)
        try:
            item["ocr_parsed"] = json.loads(item["ocr_parsed_json"]) if item.get("ocr_parsed_json") else []
        except ValueError:
            item["ocr_parsed"] = []
        try:
            item["ocr_metadata"] = json.loads(item["ocr_metadata_json"]) if item.get("ocr_metadata_json") else {}
        except ValueError:
            item["ocr_metadata"] = {}
        return item


def _normalize_day_of_week(val):
    if val is None or (isinstance(val, str) and not val.strip()):
        raise ValueError("Day of week is required.")
    if isinstance(val, int) and 0 <= val <= 6:
        return val
    s = str(val).strip()
    if s.isdigit() and 0 <= int(s) <= 6:
        return int(s)
    lower = s.lower()
    for idx, name in enumerate(DAY_NAMES):
        if lower == name.lower() or lower == name[:3].lower():
            return idx
    raise ValueError(f"Invalid day of week: '{val}'.")


def _effective_ranges_overlap(a_from, a_to, b_from, b_to):
    start_a = a_from or "0000-01-01"
    end_a = a_to or "9999-12-31"
    start_b = b_from or "0000-01-01"
    end_b = b_to or "9999-12-31"
    return start_a <= end_b and end_a >= start_b


def normalize_and_validate_timetable_entries(
    entries,
    default_class_name="",
    default_division="",
):
    """
    Validate a list of timetable slot dicts for valid times, duplicates,
    and overlapping lectures on the same day, class, division, and date range.
    Returns (normalized_list, errors_list).
    """
    normalized = []
    errors = []

    for idx, raw in enumerate(entries or [], start=1):
        row_label = f"Row {idx}"
        try:
            day_idx = _normalize_day_of_week(raw.get("day_of_week"))
        except ValueError as exc:
            errors.append(f"{row_label}: {exc}")
            continue

        subject = " ".join((raw.get("subject") or "").strip().split())
        if not subject:
            errors.append(f"{row_label} ({DAY_NAMES[day_idx]}): Subject name is required.")
            continue

        class_name = (raw.get("class_name") or default_class_name or "").strip()
        division = (raw.get("division") or default_division or "").strip()
        if not class_name or not division:
            errors.append(f"{row_label} ({DAY_NAMES[day_idx]} · {subject}): Class and division are required.")
            continue

        start_time = (raw.get("start_time") or "").strip()
        end_time = (raw.get("end_time") or "").strip()
        try:
            st_dt = datetime.strptime(start_time, "%H:%M")
            en_dt = datetime.strptime(end_time, "%H:%M")
        except ValueError:
            errors.append(
                f"{row_label} ({DAY_NAMES[day_idx]} · {subject}): Start and end times must be in HH:MM format."
            )
            continue

        if en_dt <= st_dt:
            errors.append(
                f"{row_label} ({DAY_NAMES[day_idx]} · {subject}): End time ({format_time_12h(end_time)}) must be later than start time ({format_time_12h(start_time)})."
            )
            continue

        raw_type = (raw.get("lecture_type") or "Theory").strip().lower()
        lecture_type = "Practical" if raw_type in ("practical", "lab", "pr") else "Theory"

        eff_from = (raw.get("effective_from") or "").strip() or None
        eff_to = (raw.get("effective_to") or "").strip() or None
        try:
            if eff_from:
                _validate_date_str(eff_from, f"{row_label} effective from")
            if eff_to:
                _validate_date_str(eff_to, f"{row_label} effective to")
            if eff_from and eff_to and eff_to < eff_from:
                errors.append(
                    f"{row_label} ({DAY_NAMES[day_idx]} · {subject}): Effective end date must be on or after start date."
                )
                continue
        except ValueError as exc:
            errors.append(str(exc))
            continue

        normalized.append({
            "id": raw.get("id"),
            "class_name": class_name,
            "division": division,
            "day_of_week": day_idx,
            "day_name": DAY_NAMES[day_idx],
            "subject": subject,
            "start_time": start_time,
            "end_time": end_time,
            "lecture_type": lecture_type,
            "room": (raw.get("room") or "").strip() or None,
            "slot_label": (raw.get("slot_label") or "").strip() or None,
            "notes": (raw.get("notes") or "").strip() or None,
            "assigned_teacher": (raw.get("assigned_teacher") or "").strip() or None,
            "effective_from": eff_from,
            "effective_to": eff_to,
        })

    # Detect exact duplicates and overlapping lectures within the batch.
    for i in range(len(normalized)):
        a = normalized[i]
        for j in range(i + 1, len(normalized)):
            b = normalized[j]
            if (
                a["day_of_week"] == b["day_of_week"]
                and a["class_name"].lower() == b["class_name"].lower()
                and a["division"].lower() == b["division"].lower()
                and _effective_ranges_overlap(a["effective_from"], a["effective_to"], b["effective_from"], b["effective_to"])
            ):
                if a["start_time"] == b["start_time"] and a["end_time"] == b["end_time"]:
                    errors.append(
                        f"Duplicate entry on {a['day_name']} at {format_time_12h(a['start_time'])}–{format_time_12h(a['end_time'])} "
                        f"('{a['subject']}' and '{b['subject']}')."
                    )
                elif a["start_time"] < b["end_time"] and a["end_time"] > b["start_time"]:
                    errors.append(
                        f"Overlapping lectures on {a['day_name']}: "
                        f"'{a['subject']}' ({format_time_12h(a['start_time'])}–{format_time_12h(a['end_time'])}) overlaps with "
                        f"'{b['subject']}' ({format_time_12h(b['start_time'])}–{format_time_12h(b['end_time'])})."
                    )

    return normalized, errors


def list_semester_timetable_entries(
    teacher_id,
    semester_id=None,
    class_name=None,
    division=None,
    active_only=True,
):
    with _db_cursor() as connection:
        sql = """
            SELECT e.*, s.name AS semester_name, s.start_date AS semester_start, s.end_date AS semester_end
            FROM semester_timetable_entries e
            LEFT JOIN semesters s ON e.semester_id = s.id
            WHERE e.teacher_id = ?
        """
        params = [teacher_id]
        if active_only:
            sql += " AND e.is_active = 1"
        if semester_id is not None:
            sql += " AND e.semester_id = ?"
            params.append(int(semester_id))
        if class_name:
            sql += " AND LOWER(TRIM(e.class_name)) = LOWER(TRIM(?))"
            params.append(class_name)
        if division:
            sql += " AND LOWER(TRIM(e.division)) = LOWER(TRIM(?))"
            params.append(division)
        sql += " ORDER BY e.day_of_week ASC, e.start_time ASC, e.id ASC"
        rows = connection.execute(sql, params).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            item["day_name"] = DAY_NAMES[item["day_of_week"]] if 0 <= item["day_of_week"] <= 6 else ""
            out.append(item)
        return out


def _refresh_future_unstarted_lectures(connection, teacher_id, now=None):
    """
    Delete strictly-future, unstarted, timetable-generated Scheduled lectures
    with no attendance, review, or unknown-face history so updated timetable rules
    can regenerate cleanly without altering started, completed, failed, stopped, or
    historical lectures.
    """
    current = ist_now(now)
    today_str = current.strftime("%Y-%m-%d")
    now_hhmm = current.strftime("%H:%M")
    del_cur = connection.execute(
        """
        DELETE FROM lectures
        WHERE teacher_id = ?
          AND session_status = 'Scheduled'
          AND last_started_at IS NULL
          AND last_ended_at IS NULL
          AND (timetable_slot_id IS NOT NULL OR semester_entry_id IS NOT NULL)
          AND COALESCE(is_extra, 0) = 0
          AND (lecture_date > ? OR (lecture_date = ? AND start_time > ?))
          AND NOT EXISTS (SELECT 1 FROM attendance a WHERE a.lecture_id = lectures.id)
          AND NOT EXISTS (SELECT 1 FROM attendance_reviews r WHERE r.lecture_id = lectures.id)
          AND NOT EXISTS (SELECT 1 FROM unknown_faces u WHERE u.lecture_id = lectures.id)
        """,
        (teacher_id, today_str, today_str, now_hhmm),
    )
    return del_cur.rowcount


def save_semester_timetable_entry(
    teacher_id,
    entry_data,
    semester_id=None,
    entry_id=None,
    now=None,
):
    """Add or update a single semester timetable entry with duplicate/overlap validation."""
    normalized, errors = normalize_and_validate_timetable_entries(
        [entry_data],
        default_class_name=entry_data.get("class_name", ""),
        default_division=entry_data.get("division", ""),
    )
    if errors:
        return None, errors[0]

    item = normalized[0]
    now_iso = ist_now().strftime("%Y-%m-%d %H:%M:%S")
    with _db_cursor() as connection:
        if semester_id is not None:
            sem = connection.execute(
                "SELECT id FROM semesters WHERE id = ? AND teacher_id = ?",
                (int(semester_id), teacher_id),
            ).fetchone()
            if not sem:
                return None, "Selected semester was not found."

        sql = """
            SELECT * FROM semester_timetable_entries
            WHERE teacher_id = ?
              AND is_active = 1
              AND day_of_week = ?
              AND LOWER(TRIM(class_name)) = LOWER(TRIM(?))
              AND LOWER(TRIM(division)) = LOWER(TRIM(?))
        """
        params = [teacher_id, item["day_of_week"], item["class_name"], item["division"]]
        if semester_id is not None:
            sql += " AND (semester_id = ? OR semester_id IS NULL)"
            params.append(int(semester_id))
        if entry_id is not None:
            sql += " AND id != ?"
            params.append(int(entry_id))

        existing_rows = connection.execute(sql, params).fetchall()
        for ex in existing_rows:
            if not _effective_ranges_overlap(
                item["effective_from"], item["effective_to"],
                ex["effective_from"], ex["effective_to"],
            ):
                continue
            if ex["start_time"] == item["start_time"] and ex["end_time"] == item["end_time"]:
                return (
                    None,
                    f"Duplicate timetable slot: {item['day_name']} {format_time_12h(item['start_time'])}–{format_time_12h(item['end_time'])} already has '{ex['subject']}'.",
                )
            if ex["start_time"] < item["end_time"] and ex["end_time"] > item["start_time"]:
                return (
                    None,
                    f"Overlaps with '{ex['subject']}' ({format_time_12h(ex['start_time'])}–{format_time_12h(ex['end_time'])}) on {item['day_name']}.",
                )

        if entry_id is not None:
            cur = connection.execute(
                """
                UPDATE semester_timetable_entries
                SET semester_id = ?, class_name = ?, division = ?, day_of_week = ?,
                    subject = ?, start_time = ?, end_time = ?, lecture_type = ?,
                    room = ?, slot_label = ?, notes = ?, assigned_teacher = ?,
                    effective_from = ?, effective_to = ?, updated_at = ?
                WHERE id = ? AND teacher_id = ?
                """,
                (
                    semester_id,
                    item["class_name"],
                    item["division"],
                    item["day_of_week"],
                    item["subject"],
                    item["start_time"],
                    item["end_time"],
                    item["lecture_type"],
                    item["room"],
                    item["slot_label"],
                    item["notes"],
                    item.get("assigned_teacher"),
                    item["effective_from"],
                    item["effective_to"],
                    now_iso,
                    int(entry_id),
                    teacher_id,
                ),
            )
            if cur.rowcount == 0:
                return None, "Timetable entry not found or unauthorized."
            refreshed = _refresh_future_unstarted_lectures(connection, teacher_id, now=now)
            record_audit_log(
                teacher_id,
                "timetable_entry_updated",
                "semester_timetable_entry",
                int(entry_id),
                f"Updated {item['day_name']} {format_time_12h(item['start_time'])}–{format_time_12h(item['end_time'])} ({item['subject']}) (future unstarted slots refreshed: {refreshed}).",
                connection=connection,
            )
            return int(entry_id), None

        cur = connection.execute(
            """
            INSERT INTO semester_timetable_entries (
                teacher_id, semester_id, class_name, division, day_of_week,
                subject, start_time, end_time, lecture_type, room, slot_label,
                notes, assigned_teacher, effective_from, effective_to, is_active,
                created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
            """,
            (
                teacher_id,
                semester_id,
                item["class_name"],
                item["division"],
                item["day_of_week"],
                item["subject"],
                item["start_time"],
                item["end_time"],
                item["lecture_type"],
                item["room"],
                item["slot_label"],
                item["notes"],
                item.get("assigned_teacher"),
                item["effective_from"],
                item["effective_to"],
                now_iso,
                now_iso,
            ),
        )
        new_id = cur.lastrowid
        refreshed = _refresh_future_unstarted_lectures(connection, teacher_id, now=now)
        record_audit_log(
            teacher_id,
            "timetable_entry_added",
            "semester_timetable_entry",
            new_id,
            f"Added {item['day_name']} {format_time_12h(item['start_time'])}–{format_time_12h(item['end_time'])} ({item['subject']}) (future unstarted slots refreshed: {refreshed}).",
            connection=connection,
        )
        return new_id, None


def delete_semester_timetable_entry(teacher_id, entry_id, now=None):
    with _db_cursor() as connection:
        row = connection.execute(
            "SELECT * FROM semester_timetable_entries WHERE id = ? AND teacher_id = ?",
            (entry_id, teacher_id),
        ).fetchone()
        if not row:
            return False
        refreshed = _refresh_future_unstarted_lectures(connection, teacher_id, now=now)
        connection.execute(
            "UPDATE lectures SET semester_entry_id = NULL WHERE semester_entry_id = ? AND teacher_id = ?",
            (entry_id, teacher_id),
        )
        connection.execute(
            "DELETE FROM semester_timetable_entries WHERE id = ? AND teacher_id = ?",
            (entry_id, teacher_id),
        )
        record_audit_log(
            teacher_id,
            "timetable_entry_deleted",
            "semester_timetable_entry",
            entry_id,
            f"Removed timetable slot {DAY_NAMES[row['day_of_week']]} {format_time_12h(row['start_time'])}–{format_time_12h(row['end_time'])} ({row['subject']}) (future unstarted slots refreshed: {refreshed}).",
            connection=connection,
        )
        return True


def preview_semester_timetable_apply(
    teacher_id,
    entries_payload,
    semester_id=None,
    class_name=None,
    division=None,
    replace_existing=True,
    now=None,
):
    """Preview validation errors, entry diffs, and preserved vs future unstarted lectures."""
    current = ist_now(now)
    today_str = current.strftime("%Y-%m-%d")
    now_hhmm = current.strftime("%H:%M")

    normalized, errors = normalize_and_validate_timetable_entries(
        entries_payload,
        default_class_name=class_name or "",
        default_division=division or "",
    )

    with _db_cursor() as connection:
        existing_entries = []
        if semester_id is not None:
            existing_entries = [
                dict(r) for r in connection.execute(
                    "SELECT * FROM semester_timetable_entries WHERE teacher_id = ? AND semester_id = ? AND is_active = 1",
                    (teacher_id, int(semester_id)),
                ).fetchall()
            ]
        elif class_name and division:
            existing_entries = [
                dict(r) for r in connection.execute(
                    """
                    SELECT * FROM semester_timetable_entries
                    WHERE teacher_id = ? AND is_active = 1
                      AND LOWER(TRIM(class_name)) = LOWER(TRIM(?))
                      AND LOWER(TRIM(division)) = LOWER(TRIM(?))
                    """,
                    (teacher_id, class_name, division),
                ).fetchall()
            ]

        existing_sigs = {
            (
                int(r["day_of_week"]),
                (r["start_time"] or "").strip(),
                (r["end_time"] or "").strip(),
                " ".join((r["subject"] or "").strip().lower().split()),
            )
            for r in existing_entries
        }
        new_sigs = {
            (
                int(item["day_of_week"]),
                item["start_time"],
                item["end_time"],
                item["subject"].lower(),
            )
            for item in normalized
        }
        unchanged_count = len(existing_sigs & new_sigs)
        to_add_count = len(new_sigs - existing_sigs)
        to_replace_count = len(existing_sigs - new_sigs) if replace_existing else 0

        hist_row = connection.execute(
            """
            SELECT COUNT(*) AS cnt FROM lectures l
            WHERE l.teacher_id = ?
              AND (
                  l.lecture_date < ?
                  OR l.session_status IN ('Running', 'Completed', 'Missed', 'Failed', 'Cancelled')
                  OR EXISTS (SELECT 1 FROM attendance a WHERE a.lecture_id = l.id)
                  OR EXISTS (SELECT 1 FROM attendance_reviews r WHERE r.lecture_id = l.id)
              )
            """,
            (teacher_id, today_str),
        ).fetchone()
        future_unstarted = connection.execute(
            """
            SELECT COUNT(*) AS cnt FROM lectures l
            WHERE l.teacher_id = ?
              AND l.session_status = 'Scheduled'
              AND l.last_started_at IS NULL
              AND l.last_ended_at IS NULL
              AND (l.timetable_slot_id IS NOT NULL OR l.semester_entry_id IS NOT NULL)
              AND (l.lecture_date > ? OR (l.lecture_date = ? AND l.start_time > ?))
              AND NOT EXISTS (SELECT 1 FROM attendance a WHERE a.lecture_id = l.id)
              AND NOT EXISTS (SELECT 1 FROM attendance_reviews r WHERE r.lecture_id = l.id)
              AND NOT EXISTS (SELECT 1 FROM unknown_faces u WHERE u.lecture_id = l.id)
            """,
            (teacher_id, today_str, today_str, now_hhmm),
        ).fetchone()

    warnings = []
    for idx, item in enumerate(normalized, start=1):
        sh, sm = map(int, item["start_time"].split(":"))
        eh, em = map(int, item["end_time"].split(":"))
        dur_min = (eh * 60 + em) - (sh * 60 + sm)
        if dur_min < 20 or dur_min > 360:
            warnings.append(
                f"Row {idx} ({item['day_name']} · {item['subject']}): unusual duration ({dur_min} min)."
            )

    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "normalized_entries": normalized,
        "new_count": len(normalized),
        "existing_count": len(existing_entries),
        "unchanged_count": unchanged_count,
        "to_add_count": to_add_count,
        "to_replace_count": to_replace_count,
        "replace_existing": bool(replace_existing),
        "preserved_historical_lectures": int(hist_row["cnt"] if hist_row else 0),
        "future_unstarted_lectures": int(future_unstarted["cnt"] if future_unstarted else 0),
    }


def apply_semester_timetable(
    teacher_id,
    entries_payload,
    semester_id=None,
    class_name=None,
    division=None,
    source_upload_id=None,
    replace_existing=True,
    refresh_future_unstarted=True,
    semester_metadata=None,
    now=None,
):
    """
    Validate and save confirmed timetable entries into semester_timetable_entries.
    Marks the target semester active and binds entries to it when semester details are provided.
    Historical lectures and attendance records are NEVER deleted or rewritten.
    """
    current = ist_now(now)
    today_str = current.strftime("%Y-%m-%d")
    now_hhmm = current.strftime("%H:%M")
    now_iso = current.strftime("%Y-%m-%d %H:%M:%S")

    sem_meta = semester_metadata if isinstance(semester_metadata, dict) else {}
    eff_class = (sem_meta.get("class_name") or class_name or "").strip()
    eff_div = (sem_meta.get("division") or division or "").strip()

    normalized, errors = normalize_and_validate_timetable_entries(
        entries_payload,
        default_class_name=eff_class,
        default_division=eff_div,
    )
    if errors:
        return False, {"errors": errors, "saved_count": 0}
    if not normalized:
        return False, {"errors": ["Add at least one valid timetable slot before saving."], "saved_count": 0}

    # If no semester_id was provided, create & activate a semester when semester_name + dates are given.
    if semester_id is None and sem_meta.get("semester_name") and sem_meta.get("start_date") and sem_meta.get("end_date"):
        try:
            semester_id = create_semester(
                teacher_id=teacher_id,
                name=sem_meta["semester_name"],
                class_name=eff_class or normalized[0]["class_name"],
                division=eff_div or normalized[0]["division"],
                start_date=sem_meta["start_date"],
                end_date=sem_meta["end_date"],
                is_active=True,
                notes=sem_meta.get("notes") or "Created from timetable confirmation",
                academic_year=sem_meta.get("academic_year") or "",
                semester_number=sem_meta.get("semester_number"),
            )
        except ValueError as exc:
            return False, {"errors": [str(exc)], "saved_count": 0}

    with _db_cursor() as connection:
        if semester_id is not None:
            sem = connection.execute(
                "SELECT * FROM semesters WHERE id = ? AND teacher_id = ?",
                (int(semester_id), teacher_id),
            ).fetchone()
            if not sem:
                return False, {"errors": ["Selected semester was not found."], "saved_count": 0}
            # Ensure confirmed semester is marked active for its class & division.
            connection.execute(
                """
                UPDATE semesters
                SET is_active = 0, updated_at = ?
                WHERE teacher_id = ?
                  AND id != ?
                  AND LOWER(TRIM(class_name)) = LOWER(TRIM(?))
                  AND LOWER(TRIM(division)) = LOWER(TRIM(?))
                  AND is_active = 1
                """,
                (now_iso, teacher_id, int(semester_id), sem["class_name"], sem["division"]),
            )
            connection.execute(
                "UPDATE semesters SET is_active = 1, updated_at = ? WHERE id = ? AND teacher_id = ?",
                (now_iso, int(semester_id), teacher_id),
            )
            connection.execute(
                "UPDATE teacher_settings SET active_semester_id = ?, updated_at = ? WHERE teacher_id = ?",
                (int(semester_id), now_iso, teacher_id),
            )

        if replace_existing:
            if semester_id is not None:
                old_rows = connection.execute(
                    "SELECT id FROM semester_timetable_entries WHERE teacher_id = ? AND semester_id = ? AND is_active = 1",
                    (teacher_id, int(semester_id)),
                ).fetchall()
                for r in old_rows:
                    connection.execute(
                        "UPDATE lectures SET semester_entry_id = NULL WHERE semester_entry_id = ? AND teacher_id = ?",
                        (r["id"], teacher_id),
                    )
                connection.execute(
                    "UPDATE semester_timetable_entries SET is_active = 0, updated_at = ? WHERE teacher_id = ? AND semester_id = ? AND is_active = 1",
                    (now_iso, teacher_id, int(semester_id)),
                )
            elif eff_class and eff_div:
                old_rows = connection.execute(
                    """
                    SELECT id FROM semester_timetable_entries
                    WHERE teacher_id = ? AND is_active = 1
                      AND LOWER(TRIM(class_name)) = LOWER(TRIM(?))
                      AND LOWER(TRIM(division)) = LOWER(TRIM(?))
                    """,
                    (teacher_id, eff_class, eff_div),
                ).fetchall()
                for r in old_rows:
                    connection.execute(
                        "UPDATE lectures SET semester_entry_id = NULL WHERE semester_entry_id = ? AND teacher_id = ?",
                        (r["id"], teacher_id),
                    )
                connection.execute(
                    """
                    UPDATE semester_timetable_entries
                    SET is_active = 0, updated_at = ?
                    WHERE teacher_id = ? AND is_active = 1
                      AND LOWER(TRIM(class_name)) = LOWER(TRIM(?))
                      AND LOWER(TRIM(division)) = LOWER(TRIM(?))
                    """,
                    (now_iso, teacher_id, eff_class, eff_div),
                )
        else:
            # Merging with existing active entries in scope: reject overlaps against active entries.
            scope_sql = "SELECT * FROM semester_timetable_entries WHERE teacher_id = ? AND is_active = 1"
            scope_params = [teacher_id]
            if semester_id is not None:
                scope_sql += " AND semester_id = ?"
                scope_params.append(int(semester_id))
            existing_active = connection.execute(scope_sql, scope_params).fetchall()
            merge_errors = []
            for item in normalized:
                for ex in existing_active:
                    if (
                        item["day_of_week"] == ex["day_of_week"]
                        and item["class_name"].lower() == ex["class_name"].lower()
                        and item["division"].lower() == ex["division"].lower()
                        and _effective_ranges_overlap(
                            item["effective_from"], item["effective_to"],
                            ex["effective_from"], ex["effective_to"],
                        )
                        and item["start_time"] < ex["end_time"]
                        and item["end_time"] > ex["start_time"]
                    ):
                        merge_errors.append(
                            f"{item['day_name']} {format_time_12h(item['start_time'])}–{format_time_12h(item['end_time'])} ({item['subject']}) "
                            f"overlaps with existing '{ex['subject']}' ({format_time_12h(ex['start_time'])}–{format_time_12h(ex['end_time'])})."
                        )
            if merge_errors:
                return False, {"errors": merge_errors, "saved_count": 0}

        saved_ids = []
        for item in normalized:
            cur = connection.execute(
                """
                INSERT INTO semester_timetable_entries (
                    teacher_id, semester_id, class_name, division, day_of_week,
                    subject, start_time, end_time, lecture_type, room, slot_label,
                    notes, assigned_teacher, effective_from, effective_to, source_upload_id,
                    is_active, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    teacher_id,
                    semester_id,
                    item["class_name"],
                    item["division"],
                    item["day_of_week"],
                    item["subject"],
                    item["start_time"],
                    item["end_time"],
                    item["lecture_type"],
                    item["room"],
                    item["slot_label"],
                    item["notes"],
                    item.get("assigned_teacher"),
                    item["effective_from"],
                    item["effective_to"],
                    source_upload_id,
                    now_iso,
                    now_iso,
                ),
            )
            saved_ids.append(cur.lastrowid)

        if source_upload_id is not None:
            connection.execute(
                """
                UPDATE timetable_uploads
                SET ocr_status = 'Activated',
                    semester_id = COALESCE(?, semester_id)
                WHERE id = ? AND teacher_id = ?
                """,
                (semester_id, int(source_upload_id), teacher_id),
            )

        refreshed_future = 0
        if refresh_future_unstarted:
            refreshed_future = _refresh_future_unstarted_lectures(connection, teacher_id, now=current)

        record_audit_log(
            teacher_id,
            "timetable_applied",
            "semester",
            semester_id,
            f"Saved {len(saved_ids)} confirmed timetable slot(s) (future unstarted slots refreshed: {refreshed_future}).",
            details={
                "saved_count": len(saved_ids),
                "source_upload_id": source_upload_id,
                "replace_existing": replace_existing,
                "class_name": eff_class,
                "division": eff_div,
            },
            connection=connection,
        )

    return True, {
        "saved_count": len(saved_ids),
        "semester_id": semester_id,
        "refreshed_future": refreshed_future,
        "errors": [],
    }


# --- Holiday & Weekly-Off Helpers ---

HOLIDAY_TYPES = (
    "Public Holiday",
    "Festival",
    "Vacation",
    "Academic Break",
    "College Event",
    "Examination Period",
    "Special Working Day",
    "College Closure",
    "Other",
)
# Types that cancel ordinary lectures / camera auto-start unless is_working_day is set.
NON_WORKING_HOLIDAY_TYPES = {
    "Public Holiday",
    "Festival",
    "Vacation",
    "Academic Break",
    "Examination Period",
    "College Closure",
    "Other",
}


def list_holidays_for_teacher(teacher_id, year=None, month=None):
    with _db_cursor() as connection:
        sql = "SELECT * FROM holidays WHERE teacher_id = ?"
        params = [teacher_id]
        if year is not None and month is not None:
            ym_start = f"{int(year):04d}-{int(month):02d}-01"
            if int(month) == 12:
                ym_end = f"{int(year):04d}-12-31"
            else:
                ym_end = (datetime(int(year), int(month) + 1, 1) - timedelta(days=1)).strftime("%Y-%m-%d")
            sql += " AND start_date <= ? AND end_date >= ?"
            params.extend([ym_end, ym_start])
        elif year is not None:
            sql += " AND start_date <= ? AND end_date >= ?"
            params.extend([f"{int(year):04d}-12-31", f"{int(year):04d}-01-01"])
        sql += " ORDER BY start_date ASC, id ASC"
        rows = connection.execute(sql, params).fetchall()
        return [dict(r) for r in rows]


def get_holiday_for_teacher(teacher_id, holiday_id):
    with _db_cursor() as connection:
        row = connection.execute(
            "SELECT * FROM holidays WHERE id = ? AND teacher_id = ?",
            (holiday_id, teacher_id),
        ).fetchone()
        return dict(row) if row else None


def is_weekly_off_or_holiday(teacher_id, target_date, connection=None):
    clean_date = (target_date or "").strip()
    dt = datetime.strptime(clean_date, "%Y-%m-%d")
    weekday = dt.weekday()

    def _check(conn):
        settings = get_teacher_settings(teacher_id, connection=conn)
        weekly_off_days = settings["weekly_off_days"]
        is_weekly_off = weekday in weekly_off_days

        hol_rows = conn.execute(
            """
            SELECT * FROM holidays
            WHERE teacher_id = ? AND start_date <= ? AND end_date >= ?
            ORDER BY start_date ASC, id ASC
            """,
            (teacher_id, clean_date, clean_date),
        ).fetchall()
        holidays_list = [dict(r) for r in hol_rows]

        special_working = [
            h for h in holidays_list
            if int(h.get("is_working_day") or 0) == 1
            or (h.get("holiday_type") or "") == "Special Working Day"
        ]
        non_working = [
            h for h in holidays_list
            if h not in special_working
            and (
                (h.get("holiday_type") or "") in NON_WORKING_HOLIDAY_TYPES
                or (h.get("holiday_type") or "") not in ("College Event", "Special Working Day")
            )
        ]
        # College Event is informational by default (does not cancel lectures unless also marked).
        event_only = [
            h for h in holidays_list
            if (h.get("holiday_type") or "") == "College Event" and h not in special_working
        ]

        is_holiday_off = len(non_working) > 0
        is_special_working = len(special_working) > 0
        # Special working day overrides weekly off and forces lectures to generate.
        if is_special_working:
            is_off = False
        else:
            is_off = is_holiday_off or is_weekly_off

        reasons = []
        if is_special_working:
            reasons.append(
                "Special Working Day: " + ", ".join(h["name"] for h in special_working)
            )
        if is_holiday_off:
            reasons.append(", ".join(h["name"] for h in non_working))
        if is_weekly_off and not is_special_working:
            reasons.append(f"Weekly Off ({DAY_NAMES[weekday]})")
        if event_only and not is_off:
            reasons.append("Event: " + ", ".join(h["name"] for h in event_only))

        return {
            "date": clean_date,
            "weekday": weekday,
            "weekday_name": DAY_NAMES[weekday],
            "is_off": is_off,
            "is_weekly_off": is_weekly_off and not is_special_working,
            "is_holiday": is_holiday_off,
            "is_special_working_day": is_special_working,
            "holidays": holidays_list,
            "events": event_only,
            "reason": " · ".join(reasons) if reasons else "",
        }

    if connection is not None:
        return _check(connection)
    with _db_cursor() as conn:
        return _check(conn)


def preview_holiday_impact(teacher_id, start_date, end_date=None):
    s_date = _validate_date_str(start_date, "Holiday start date")
    e_date = _validate_date_str(end_date or s_date, "Holiday end date")
    if e_date < s_date:
        raise ValueError("Holiday end date must be on or after start date.")

    with _db_cursor() as connection:
        lectures = connection.execute(
            """
            SELECT l.*,
                   (SELECT COUNT(*) FROM attendance a WHERE a.lecture_id = l.id) AS attendance_rows,
                   (SELECT COUNT(*) FROM attendance_reviews r WHERE r.lecture_id = l.id) AS review_rows
            FROM lectures l
            WHERE l.teacher_id = ?
              AND l.lecture_date >= ?
              AND l.lecture_date <= ?
              AND COALESCE(l.session_status, 'Scheduled') != 'Cancelled'
            ORDER BY l.lecture_date ASC, l.start_time ASC
            """,
            (teacher_id, s_date, e_date),
        ).fetchall()
        lec_list = [dict(r) for r in lectures]
        total_attendance = sum(int(l["attendance_rows"] or 0) for l in lec_list)
        total_reviews = sum(int(l["review_rows"] or 0) for l in lec_list)
        unstarted_count = sum(
            1 for l in lec_list
            if (l.get("session_status") or "Scheduled") in ("Scheduled", "Missed", "Failed")
            and int(l["attendance_rows"] or 0) == 0
        )
        return {
            "start_date": s_date,
            "end_date": e_date,
            "existing_lectures": lec_list,
            "lecture_count": len(lec_list),
            "attendance_count": total_attendance,
            "review_count": total_reviews,
            "unstarted_count": unstarted_count,
            "requires_decision": len(lec_list) > 0 or total_attendance > 0,
        }


def create_holiday(
    teacher_id,
    name,
    start_date,
    end_date=None,
    holiday_type="Public Holiday",
    reason="",
    impact_action="preserve",
    is_working_day=None,
    source_upload_id=None,
):
    clean_name = (name or "").strip()
    if not clean_name:
        raise ValueError("Holiday name is required.")
    s_date = _validate_date_str(start_date, "Holiday start date")
    e_date = _validate_date_str(end_date or s_date, "Holiday end date")
    if e_date < s_date:
        raise ValueError("Holiday end date must be on or after the start date.")
    clean_type = holiday_type.strip() if holiday_type and holiday_type.strip() in HOLIDAY_TYPES else "Public Holiday"
    clean_reason = (reason or "").strip() or None
    if is_working_day is None:
        working_flag = 1 if clean_type == "Special Working Day" else 0
    else:
        working_flag = 1 if is_working_day else 0
    now_iso = ist_now().strftime("%Y-%m-%d %H:%M:%S")

    with _db_cursor() as connection:
        cur = connection.execute(
            """
            INSERT INTO holidays (
                teacher_id, name, holiday_type, start_date, end_date,
                reason, is_working_day, source_upload_id, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                teacher_id,
                clean_name,
                clean_type,
                s_date,
                e_date,
                clean_reason,
                working_flag,
                source_upload_id,
                now_iso,
                now_iso,
            ),
        )
        holiday_id = cur.lastrowid

        cancelled_count = 0
        regenerated = 0
        if working_flag:
            # Special working day: refresh future unstarted lectures so schedule regenerates.
            regenerated = _refresh_future_unstarted_lectures(connection, teacher_id)
        elif impact_action == "cancel_unstarted":
            # Only cancel lectures that have NO recorded attendance; never delete historical attendance.
            upd = connection.execute(
                """
                UPDATE lectures
                SET session_status = 'Cancelled',
                    status_reason = ?
                WHERE teacher_id = ?
                  AND lecture_date >= ?
                  AND lecture_date <= ?
                  AND COALESCE(session_status, 'Scheduled') IN ('Scheduled', 'Missed', 'Failed')
                  AND NOT EXISTS (SELECT 1 FROM attendance a WHERE a.lecture_id = lectures.id)
                """,
                (f"Holiday: {clean_name}", teacher_id, s_date, e_date),
            )
            cancelled_count = upd.rowcount

        record_audit_log(
            teacher_id,
            "holiday_created",
            "holiday",
            holiday_id,
            f"Added {clean_type} '{clean_name}' ({s_date} to {e_date}); impact_action={impact_action}, cancelled_unstarted={cancelled_count}.",
            details={
                "impact_action": impact_action,
                "cancelled_unstarted": cancelled_count,
                "is_working_day": working_flag,
                "refreshed_future": regenerated,
            },
            connection=connection,
        )
        return holiday_id, cancelled_count


def update_holiday(
    teacher_id,
    holiday_id,
    name,
    start_date,
    end_date=None,
    holiday_type="Public Holiday",
    reason="",
    impact_action="preserve",
    is_working_day=None,
):
    clean_name = (name or "").strip()
    if not clean_name:
        raise ValueError("Holiday name is required.")
    s_date = _validate_date_str(start_date, "Holiday start date")
    e_date = _validate_date_str(end_date or s_date, "Holiday end date")
    if e_date < s_date:
        raise ValueError("Holiday end date must be on or after the start date.")
    clean_type = holiday_type.strip() if holiday_type and holiday_type.strip() in HOLIDAY_TYPES else "Public Holiday"
    clean_reason = (reason or "").strip() or None
    if is_working_day is None:
        working_flag = 1 if clean_type == "Special Working Day" else 0
    else:
        working_flag = 1 if is_working_day else 0
    now_iso = ist_now().strftime("%Y-%m-%d %H:%M:%S")

    with _db_cursor() as connection:
        cur = connection.execute(
            """
            UPDATE holidays
            SET name = ?, holiday_type = ?, start_date = ?, end_date = ?,
                reason = ?, is_working_day = ?, updated_at = ?
            WHERE id = ? AND teacher_id = ?
            """,
            (
                clean_name,
                clean_type,
                s_date,
                e_date,
                clean_reason,
                working_flag,
                now_iso,
                holiday_id,
                teacher_id,
            ),
        )
        if cur.rowcount == 0:
            return False, 0

        cancelled_count = 0
        if working_flag:
            _refresh_future_unstarted_lectures(connection, teacher_id)
        elif impact_action == "cancel_unstarted":
            upd = connection.execute(
                """
                UPDATE lectures
                SET session_status = 'Cancelled',
                    status_reason = ?
                WHERE teacher_id = ?
                  AND lecture_date >= ?
                  AND lecture_date <= ?
                  AND COALESCE(session_status, 'Scheduled') IN ('Scheduled', 'Missed', 'Failed')
                  AND NOT EXISTS (SELECT 1 FROM attendance a WHERE a.lecture_id = lectures.id)
                """,
                (f"Holiday: {clean_name}", teacher_id, s_date, e_date),
            )
            cancelled_count = upd.rowcount

        record_audit_log(
            teacher_id,
            "holiday_updated",
            "holiday",
            holiday_id,
            f"Updated holiday '{clean_name}' ({s_date} to {e_date}).",
            connection=connection,
        )
        return True, cancelled_count


def delete_holiday(teacher_id, holiday_id):
    with _db_cursor() as connection:
        row = connection.execute(
            "SELECT * FROM holidays WHERE id = ? AND teacher_id = ?",
            (holiday_id, teacher_id),
        ).fetchone()
        if not row:
            return False
        connection.execute(
            "DELETE FROM holidays WHERE id = ? AND teacher_id = ?",
            (holiday_id, teacher_id),
        )
        record_audit_log(
            teacher_id,
            "holiday_deleted",
            "holiday",
            holiday_id,
            f"Removed holiday '{row['name']}' ({row['start_date']} to {row['end_date']}).",
            connection=connection,
        )
        return True


# --- Student Attendance Details & Manual Audit Corrections ---

def classify_attendance_status(percentage, eligible_lectures, threshold=75.0):
    """
    Classify attendance percentage against the configured threshold:
    - 'No eligible lectures' when eligible_lectures <= 0 or percentage is None
    - 'Low attendance' when percentage < threshold
    - 'At threshold' when percentage == threshold
    - 'Normal' when percentage > threshold
    """
    if eligible_lectures is None or int(eligible_lectures) <= 0 or percentage is None:
        return "No eligible lectures"
    pct = round(float(percentage), 1)
    thr = round(float(threshold), 1)
    if pct < thr:
        return "Low attendance"
    if pct == thr:
        return "At threshold"
    return "Normal"


def get_student_attendance_summary(
    teacher_id,
    student_id,
    date_from=None,
    date_to=None,
    threshold=None,
    now=None,
):
    student = get_student_for_teacher(teacher_id, student_id)
    if not student:
        return None
    if threshold is None:
        threshold = get_teacher_settings(teacher_id)["attendance_shortage_threshold"]

    current = ist_now(now)
    lectures = list_lectures_for_teacher(
        teacher_id,
        class_name=student["class_name"],
        division=student["division"],
        now=current,
    )
    stu_key = student["student_name"].strip().lower()

    subject_stats = {}
    records = []
    eligible_lectures = 0
    attended_count = 0
    absent_count = 0
    pending_review_count = 0

    for lec in lectures:
        if date_from and lec["lecture_date"] < date_from:
            continue
        if date_to and lec["lecture_date"] > date_to:
            continue
        eff = lec.get("effective_status") or "Scheduled"
        if eff == "Cancelled":
            continue
        view = get_lecture_attendance_view(teacher_id, lec["id"], now=current)
        if not view:
            continue

        row = next(
            (r for r in view["records"] if r["student_name"].strip().lower() == stu_key),
            None,
        )
        status = row["status"] if row else ("Absent" if view["summary"]["attendance_finalized"] else "Pending")

        subj = lec["subject"]
        if subj not in subject_stats:
            subject_stats[subj] = {
                "subject": subj,
                "eligible_lectures": 0,
                "present": 0,
                "absent": 0,
                "needs_review": 0,
                "percentage": None,
            }

        # Only finalized Completed lectures count toward eligible denominator.
        if view["summary"]["attendance_finalized"]:
            eligible_lectures += 1
            subject_stats[subj]["eligible_lectures"] += 1
            if status in ("Present", "Late", "Approved"):
                attended_count += 1
                subject_stats[subj]["present"] += 1
            elif status == "Needs Review":
                pending_review_count += 1
                subject_stats[subj]["needs_review"] += 1
            elif status == "Absent":
                absent_count += 1
                subject_stats[subj]["absent"] += 1

        records.append({
            "lecture_id": lec["id"],
            "lecture_date": lec["lecture_date"],
            "start_time": lec["start_time"],
            "end_time": lec["end_time"],
            "subject": subj,
            "lecture_type": lec.get("lecture_type") or "Theory",
            "lecture_status": eff,
            "attendance_status": status if view["summary"]["attendance_finalized"] or status in ("Present", "Late", "Approved", "Needs Review", "Absent") else ("No Camera Record" if eff in ("Missed", "Failed") else "Pending"),
            "entry_time": row["entry_time"] if row else None,
            "last_seen_time": row["last_seen_time"] if row else None,
            "source": row["source"] if row else "Roster",
            "review_note": row.get("review_note") if row else None,
        })

    for st in subject_stats.values():
        if st["eligible_lectures"] > 0:
            st["percentage"] = round((st["present"] / st["eligible_lectures"]) * 100.0, 1)
        st["attendance_status"] = classify_attendance_status(
            st["percentage"], st["eligible_lectures"], threshold
        )
        st["is_shortage"] = st["attendance_status"] == "Low attendance"

    overall_pct = round((attended_count / eligible_lectures) * 100.0, 1) if eligible_lectures > 0 else None
    overall_status = classify_attendance_status(overall_pct, eligible_lectures, threshold)
    is_shortage = overall_status == "Low attendance"

    return {
        "student": student,
        "threshold": round(float(threshold), 1),
        "eligible_lectures": eligible_lectures,
        "attended": attended_count,
        "absent": absent_count,
        "needs_review": pending_review_count,
        "percentage": overall_pct,
        "attendance_status": overall_status,
        "is_shortage": is_shortage,
        "subject_breakdown": sorted(subject_stats.values(), key=lambda x: x["subject"].lower()),
        "records": records,
    }


def list_students_with_stats(
    teacher_id,
    search=None,
    class_name=None,
    division=None,
    status_filter=None,
    low_attendance_only=False,
    threshold=None,
    now=None,
):
    current = ist_now(now)
    if threshold is None:
        threshold = get_teacher_settings(teacher_id)["attendance_shortage_threshold"]

    roster = list_students_for_teacher(teacher_id, class_name=class_name, division=division)
    lectures = list_lectures_for_teacher(
        teacher_id, class_name=class_name, division=division, now=current
    )

    # Pre-load finalized lecture views once for O(lectures) instead of O(students * lectures).
    finalized_views = []
    for lec in lectures:
        if lec.get("effective_status") == "Completed":
            view = get_lecture_attendance_view(teacher_id, lec["id"], now=current)
            if view and view["summary"]["attendance_finalized"]:
                by_stu = {r["student_name"].strip().lower(): r["status"] for r in view["records"]}
                finalized_views.append((lec["class_name"].strip().lower(), lec["division"].strip().lower(), by_stu))

    q = (search or "").strip().lower()
    enriched = []
    for stu in roster:
        if q:
            if (
                q not in (stu["student_name"] or "").lower()
                and q not in (stu.get("roll_number") or "").lower()
                and q not in (stu.get("institutional_id") or "").lower()
            ):
                continue

        reg_st = stu.get("registration_status") or "Enrolled"
        tmpl_st = stu.get("template_status") or "Ready"
        if status_filter == "Enrolled" and not (reg_st == "Enrolled" and tmpl_st == "Ready"):
            continue
        if status_filter == "Pending" and (reg_st == "Enrolled" and tmpl_st == "Ready"):
            continue

        s_cls = (stu["class_name"] or "").strip().lower()
        s_div = (stu["division"] or "").strip().lower()
        s_key = (stu["student_name"] or "").strip().lower()

        eligible = 0
        present = 0
        for v_cls, v_div, by_stu in finalized_views:
            if v_cls == s_cls and v_div == s_div:
                eligible += 1
                st = by_stu.get(s_key)
                if st in ("Present", "Late", "Approved"):
                    present += 1

        pct = round((present / eligible) * 100.0, 1) if eligible > 0 else None
        attendance_status = classify_attendance_status(pct, eligible, threshold)
        is_shortage = attendance_status == "Low attendance"
        if low_attendance_only and not is_shortage:
            continue

        item = dict(stu)
        item["eligible_lectures"] = eligible
        item["attended_lectures"] = present
        item["attendance_percentage"] = pct
        item["attendance_status"] = attendance_status
        item["is_shortage"] = is_shortage
        enriched.append(item)

    return enriched


def record_manual_attendance_correction(
    teacher_id,
    lecture_id,
    student_name,
    target_status,
    reason,
    teacher_note="",
):
    """
    Apply an explicit, teacher-confirmed attendance correction via attendance_reviews
    and log an immutable audit entry without deleting camera records.
    """
    lecture = get_lecture_for_teacher(teacher_id, lecture_id)
    if not lecture:
        return False, "Lecture not found or unauthorized."

    clean_name = (student_name or "").strip()
    clean_reason = (reason or "").strip()
    if not clean_name or not clean_reason:
        return False, "Student name and reason are required for attendance correction."

    target_status = (target_status or "").strip()
    if target_status not in ("Approved", "Present", "Excused", "Rejected"):
        return False, "Unsupported correction status."

    now_iso = ist_now().strftime("%Y-%m-%d %H:%M:%S")
    with _db_cursor() as connection:
        stu = connection.execute(
            """
            SELECT student_name, roll_number FROM students
            WHERE teacher_id = ? AND LOWER(TRIM(student_name)) = LOWER(TRIM(?))
            LIMIT 1
            """,
            (teacher_id, clean_name),
        ).fetchone()
        canonical_name = stu["student_name"] if stu else clean_name
        roll_no = stu["roll_number"] if stu else None

        review_decision = "Rejected" if target_status == "Rejected" else "Approved"
        if target_status == "Rejected":
            req_status = "Absent"
        elif target_status == "Excused":
            req_status = "Excused"
        else:
            req_status = "Present"
        clean_note = teacher_note.strip() if teacher_note else ""

        # Resolve any existing Pending review rows for this student/lecture so no contradictory Pending rows remain.
        connection.execute(
            """
            UPDATE attendance_reviews
            SET review_status = ?,
                teacher_note = CASE WHEN COALESCE(TRIM(teacher_note), '') = '' THEN ? ELSE teacher_note END,
                reviewed_by = ?,
                reviewed_at = ?
            WHERE teacher_id = ?
              AND lecture_id = ?
              AND LOWER(TRIM(student_name)) = LOWER(TRIM(?))
              AND review_status = 'Pending'
            """,
            (review_decision, clean_note, teacher_id, now_iso, teacher_id, lecture_id, canonical_name),
        )

        # Insert an immutable manual_correction row preserving prior review history.
        cur = connection.execute(
            """
            INSERT INTO attendance_reviews (
                teacher_id, lecture_id, student_name, roll_number,
                attendance_date, session_name, request_type, requested_status,
                reason, review_status, teacher_note, reviewed_by, reviewed_at, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, 'manual_correction', ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                teacher_id,
                lecture_id,
                canonical_name,
                roll_no,
                lecture["lecture_date"],
                lecture["session_name"],
                req_status,
                clean_reason,
                review_decision,
                clean_note,
                teacher_id,
                now_iso,
                now_iso,
            ),
        )
        rev_id = cur.lastrowid

        record_audit_log(
            teacher_id,
            "manual_attendance_correction",
            "attendance_review",
            rev_id,
            f"Manual correction for {canonical_name} in {lecture['subject']} ({lecture['lecture_date']} {format_time_12h(lecture['start_time'])}): {review_decision} ({clean_reason}).",
            details={"lecture_id": lecture_id, "student_name": canonical_name, "decision": review_decision},
            connection=connection,
        )

    return True, f"Attendance correction saved for {canonical_name}."


# --- Academic calendar uploads & timetable day copy ---

def copy_timetable_day_entries(
    teacher_id,
    source_day,
    target_days,
    semester_id=None,
    class_name=None,
    division=None,
    replace_target=True,
    now=None,
):
    """
    Copy active weekly timetable slots from one weekday onto one or more target weekdays.
    Returns dict with created/skipped counts and any validation errors.
    """
    src_day = _normalize_day_of_week(source_day)
    if isinstance(target_days, (str, int)):
        target_days = [target_days]
    dest_days = []
    for d in target_days or []:
        dest_days.append(_normalize_day_of_week(d))
    dest_days = [d for d in dest_days if d != src_day]
    if not dest_days:
        raise ValueError("Select at least one different target weekday to copy into.")

    source_entries = list_semester_timetable_entries(
        teacher_id,
        semester_id=semester_id,
        class_name=class_name,
        division=division,
        active_only=True,
    )
    source_entries = [e for e in source_entries if e["day_of_week"] == src_day]
    if not source_entries:
        raise ValueError(f"No timetable slots found on {DAY_NAMES[src_day]} to copy.")

    created = []
    skipped = []
    errors = []
    for dest in dest_days:
        if replace_target:
            existing = [
                e for e in list_semester_timetable_entries(
                    teacher_id, semester_id=semester_id, class_name=class_name, division=division
                )
                if e["day_of_week"] == dest
            ]
            for ex in existing:
                delete_semester_timetable_entry(teacher_id, ex["id"], now=now)

        for src in source_entries:
            payload = {
                "class_name": src["class_name"],
                "division": src["division"],
                "day_of_week": dest,
                "subject": src["subject"],
                "start_time": src["start_time"],
                "end_time": src["end_time"],
                "lecture_type": src.get("lecture_type") or "Theory",
                "room": src.get("room"),
                "slot_label": src.get("slot_label"),
                "notes": src.get("notes"),
                "assigned_teacher": src.get("assigned_teacher"),
                "effective_from": src.get("effective_from"),
                "effective_to": src.get("effective_to"),
            }
            new_id, err = save_semester_timetable_entry(
                teacher_id,
                payload,
                semester_id=semester_id or src.get("semester_id"),
                now=now,
            )
            if err:
                skipped.append({"day": DAY_NAMES[dest], "subject": src["subject"], "reason": err})
                errors.append(err)
            else:
                created.append({"id": new_id, "day": DAY_NAMES[dest], "subject": src["subject"]})

    return {
        "source_day": DAY_NAMES[src_day],
        "target_days": [DAY_NAMES[d] for d in dest_days],
        "created": created,
        "skipped": skipped,
        "errors": errors,
    }


def create_calendar_upload(
    teacher_id,
    original_filename,
    stored_path,
    ocr_status="Pending",
    ocr_raw_text="",
    ocr_parsed=None,
    academic_year="",
):
    now_iso = ist_now().strftime("%Y-%m-%d %H:%M:%S")
    with _db_cursor() as connection:
        cur = connection.execute(
            """
            INSERT INTO calendar_uploads (
                teacher_id, academic_year, original_filename, stored_path,
                ocr_status, ocr_raw_text, ocr_parsed_json, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                teacher_id,
                (academic_year or "").strip() or None,
                (original_filename or "calendar.png").strip(),
                stored_path,
                ocr_status,
                ocr_raw_text or "",
                json.dumps(ocr_parsed or []),
                now_iso,
            ),
        )
        return cur.lastrowid


def get_calendar_upload_for_teacher(teacher_id, upload_id):
    with _db_cursor() as connection:
        row = connection.execute(
            "SELECT * FROM calendar_uploads WHERE id = ? AND teacher_id = ?",
            (upload_id, teacher_id),
        ).fetchone()
        if not row:
            return None
        item = dict(row)
        try:
            item["ocr_parsed"] = json.loads(item["ocr_parsed_json"]) if item.get("ocr_parsed_json") else []
        except ValueError:
            item["ocr_parsed"] = []
        return item


def list_calendar_uploads_for_teacher(teacher_id, limit=20):
    with _db_cursor() as connection:
        rows = connection.execute(
            """
            SELECT * FROM calendar_uploads
            WHERE teacher_id = ?
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (teacher_id, int(limit)),
        ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            try:
                item["ocr_parsed"] = json.loads(item["ocr_parsed_json"]) if item.get("ocr_parsed_json") else []
            except ValueError:
                item["ocr_parsed"] = []
            out.append(item)
        return out


def normalize_calendar_entries(entries):
    """Validate calendar/holiday draft rows before save. Returns (normalized, errors)."""
    normalized = []
    errors = []
    if entries is None:
        entries = []
    if not isinstance(entries, list):
        return [], ["Calendar entries must be provided as a list."]
    for idx, raw in enumerate(entries, start=1):
        label = f"Row {idx}"
        if not isinstance(raw, dict):
            errors.append(f"{label}: Calendar row must be an object.")
            continue
        name = " ".join(str(raw.get("name") or "").strip().split())
        if not name:
            errors.append(f"{label}: Event/holiday name is required.")
            continue
        try:
            s_date = _validate_date_str(raw.get("start_date"), f"{label} start date")
            e_date = _validate_date_str(raw.get("end_date") or raw.get("start_date"), f"{label} end date")
        except ValueError as exc:
            errors.append(str(exc))
            continue
        if e_date < s_date:
            errors.append(f"{label}: End date must be on or after start date.")
            continue
        htype = str(raw.get("holiday_type") or "Public Holiday").strip()
        if htype not in HOLIDAY_TYPES:
            htype = "Public Holiday"
        working_value = raw.get("is_working_day")
        is_working = (
            working_value is True
            or str(working_value or "").strip().lower() in ("1", "true", "yes", "on")
            or htype == "Special Working Day"
        )
        normalized.append({
            "name": name,
            "holiday_type": htype,
            "start_date": s_date,
            "end_date": e_date,
            "reason": str(raw.get("reason") or "").strip() or None,
            "is_working_day": 1 if is_working else 0,
            "impact_action": str(raw.get("impact_action") or "cancel_unstarted").strip(),
        })
    return normalized, errors


def list_academic_activities_for_teacher(teacher_id, academic_year=None):
    with _db_cursor() as connection:
        sql = "SELECT * FROM academic_activities WHERE teacher_id = ?"
        params = [teacher_id]
        if academic_year:
            sql += " AND LOWER(TRIM(COALESCE(academic_year, ''))) = LOWER(TRIM(?))"
            params.append(academic_year)
        sql += " ORDER BY COALESCE(start_date, '9999-12-31') ASC, id ASC"
        return [dict(r) for r in connection.execute(sql, params).fetchall()]


def create_academic_activity(
    teacher_id,
    title,
    category="Academic Activity",
    academic_year="",
    month_label="",
    start_date=None,
    end_date=None,
    description="",
    source_upload_id=None,
):
    clean_title = " ".join((title or "").strip().split())
    if not clean_title:
        raise ValueError("Activity title is required.")
    clean_start = (start_date or "").strip() or None
    clean_end = (end_date or "").strip() or clean_start
    if clean_start:
        clean_start = _validate_date_str(clean_start, "Activity start date")
    if clean_end:
        clean_end = _validate_date_str(clean_end, "Activity end date")
    if clean_start and clean_end and clean_end < clean_start:
        raise ValueError("Activity end date must be on or after start date.")
    now_iso = ist_now().strftime("%Y-%m-%d %H:%M:%S")
    with _db_cursor() as connection:
        cur = connection.execute(
            """
            INSERT INTO academic_activities (
                teacher_id, title, category, academic_year, month_label,
                start_date, end_date, description, source_upload_id,
                created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                teacher_id,
                clean_title[:160],
                (category or "Academic Activity").strip()[:60],
                (academic_year or "").strip() or None,
                (month_label or "").strip() or None,
                clean_start,
                clean_end,
                (description or "").strip() or None,
                source_upload_id,
                now_iso,
                now_iso,
            ),
        )
        return cur.lastrowid


def delete_academic_activity(teacher_id, activity_id):
    with _db_cursor() as connection:
        cur = connection.execute(
            "DELETE FROM academic_activities WHERE id = ? AND teacher_id = ?",
            (activity_id, teacher_id),
        )
        return cur.rowcount > 0


def apply_calendar_review(
    teacher_id,
    holidays_payload=None,
    activities_payload=None,
    academic_year="",
    source_upload_id=None,
):
    """
    Persist reviewed academic calendar results cleanly separated:
      - Only teacher-confirmed holiday rows (confirmed=True) are saved to `holidays`.
      - Academic activities are saved to `academic_activities` (never treated as holidays,
        never cancel lectures).
    """
    holidays_payload = holidays_payload if isinstance(holidays_payload, list) else []
    activities_payload = activities_payload if isinstance(activities_payload, list) else []

    confirmed_holidays_raw = [
        h for h in holidays_payload
        if isinstance(h, dict) and (
            h.get("confirmed") is True
            or str(h.get("confirmed") or "").strip().lower() in ("1", "true", "yes", "on")
        )
    ]

    normalized_holidays, holiday_errors = normalize_calendar_entries(confirmed_holidays_raw)
    if holiday_errors:
        raise ValueError(holiday_errors[0])

    # Validate academic activities
    clean_activities = []
    for idx, raw in enumerate(activities_payload, start=1):
        if not isinstance(raw, dict):
            continue
        if raw.get("included") is False or str(raw.get("included") or "").strip().lower() in ("0", "false", "no"):
            continue
        title = " ".join(str(raw.get("title") or raw.get("name") or "").strip().split())
        if not title:
            raise ValueError(f"Activity Row {idx}: Activity title is required.")
        s_date = (raw.get("start_date") or "").strip() or None
        e_date = (raw.get("end_date") or "").strip() or s_date
        if s_date:
            s_date = _validate_date_str(s_date, f"Activity Row {idx} start date")
        if e_date:
            e_date = _validate_date_str(e_date, f"Activity Row {idx} end date")
        if s_date and e_date and e_date < s_date:
            raise ValueError(f"Activity Row {idx}: End date must be on or after start date.")
        clean_activities.append({
            "title": title,
            "category": str(raw.get("category") or raw.get("activity_category") or "Academic Activity").strip(),
            "academic_year": str(raw.get("academic_year") or academic_year or "").strip(),
            "month_label": str(raw.get("month_label") or "").strip(),
            "start_date": s_date,
            "end_date": e_date,
            "description": str(raw.get("description") or raw.get("reason") or "").strip(),
        })

    if not normalized_holidays and not clean_activities:
        raise ValueError("Confirm at least one holiday or include at least one academic activity to save.")

    created_holiday_ids = []
    total_cancelled = 0
    for item in normalized_holidays:
        hid, cancelled = create_holiday(
            teacher_id=teacher_id,
            name=item["name"],
            start_date=item["start_date"],
            end_date=item["end_date"],
            holiday_type=item["holiday_type"],
            reason=item.get("reason") or "",
            impact_action="preserve" if item["is_working_day"] else item.get("impact_action", "cancel_unstarted"),
            is_working_day=bool(item["is_working_day"]),
            source_upload_id=source_upload_id,
        )
        created_holiday_ids.append(hid)
        total_cancelled += cancelled

    created_activity_ids = []
    for act in clean_activities:
        aid = create_academic_activity(
            teacher_id=teacher_id,
            title=act["title"],
            category=act["category"],
            academic_year=act["academic_year"],
            month_label=act["month_label"],
            start_date=act["start_date"],
            end_date=act["end_date"],
            description=act["description"],
            source_upload_id=source_upload_id,
        )
        created_activity_ids.append(aid)

    return {
        "created_ids": created_holiday_ids,
        "created_activity_ids": created_activity_ids,
        "holidays_count": len(created_holiday_ids),
        "activities_count": len(created_activity_ids),
        "cancelled_unstarted": total_cancelled,
        "count": len(created_holiday_ids) + len(created_activity_ids),
    }


def apply_calendar_entries(teacher_id, entries, source_upload_id=None, academic_year=""):
    """
    Persist reviewed calendar entries:
      - Entries marked entry_group='academic_activity' are stored in academic_activities (not holidays).
      - Holiday entries are only applied when confirmed is not explicitly False.
    """
    if not isinstance(entries, list) or not entries:
        raise ValueError("No calendar entries to save.")

    holiday_items = []
    activity_items = []
    for raw in entries:
        if not isinstance(raw, dict):
            continue
        group = (raw.get("entry_group") or "").strip().lower()
        if group == "academic_activity":
            activity_items.append(raw)
        else:
            # Respect explicit confirmation flag when provided; preserve legacy default if omitted.
            if "confirmed" in raw and not (
                raw.get("confirmed") is True
                or str(raw.get("confirmed") or "").strip().lower() in ("1", "true", "yes", "on")
            ):
                continue
            item_copy = dict(raw)
            item_copy["confirmed"] = True
            holiday_items.append(item_copy)

    return apply_calendar_review(
        teacher_id=teacher_id,
        holidays_payload=holiday_items,
        activities_payload=activity_items,
        academic_year=academic_year,
        source_upload_id=source_upload_id,
    )


def list_academic_years_for_teacher(teacher_id):
    with _db_cursor() as connection:
        rows = connection.execute(
            """
            SELECT DISTINCT academic_year FROM semesters
            WHERE teacher_id = ? AND academic_year IS NOT NULL AND TRIM(academic_year) != ''
            ORDER BY academic_year DESC
            """,
            (teacher_id,),
        ).fetchall()
        return [r["academic_year"] for r in rows]


def get_upcoming_calendar_events(teacher_id, days_ahead=30, now=None):
    current = ist_now(now)
    today = current.strftime("%Y-%m-%d")
    end = (current + timedelta(days=int(days_ahead))).strftime("%Y-%m-%d")
    holidays = list_holidays_for_teacher(teacher_id)
    upcoming = []
    for h in holidays:
        if h["end_date"] < today or h["start_date"] > end:
            continue
        upcoming.append(h)
    upcoming.sort(key=lambda x: (x["start_date"], x["id"]))
    return upcoming


def resolve_camera_for_class(teacher_id, class_name, division=None):
    """
    Resolve configured camera source for a class/division.
    Returns None when no assignment exists (caller uses default camera).
    """
    settings = get_teacher_settings(teacher_id)
    camera_map = settings.get("camera_class_map") or {}
    cls = (class_name or "").strip()
    div = (division or "").strip()
    if not cls:
        return None
    keys = []
    if div:
        keys.append(f"{cls}|{div}")
        keys.append(f"{cls}/{div}")
    keys.append(cls)
    for key in keys:
        if key in camera_map:
            return camera_map[key]
        for mk, mv in camera_map.items():
            if mk.lower() == key.lower():
                return mv
    return None


if __name__ == "__main__":
    create_database()
    print("FaceTrack database initialized successfully!")
