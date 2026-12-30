from pathlib import Path
import sqlite3

DB_PATH = Path(__file__).resolve().parent / "facetrack.db"

def main():
    connection = sqlite3.connect(DB_PATH)
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("BEGIN IMMEDIATE")

        schema_row = connection.execute("""
            SELECT sql FROM sqlite_master
            WHERE type = 'table' AND name = 'attendance'
        """).fetchone()

        if not schema_row:
            raise RuntimeError("attendance table not found")

        normalized = "".join(schema_row[0].lower().split())
        if "unique(student_name,attendance_date,session_name)" not in normalized:
            raise RuntimeError("Unexpected schema; migration stopped.")

        before_count = connection.execute(
            "SELECT COUNT(*) FROM attendance"
        ).fetchone()[0]

        connection.execute("""
            CREATE TABLE attendance_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_name TEXT NOT NULL,
                attendance_date TEXT NOT NULL,
                attendance_time TEXT NOT NULL,
                session_name TEXT NOT NULL,
                last_seen_time TEXT,
                lecture_id INTEGER
            )
        """)

        connection.execute("""
            INSERT INTO attendance_new (
                id, student_name, attendance_date, attendance_time,
                session_name, last_seen_time, lecture_id
            )
            SELECT
                id, student_name, attendance_date, attendance_time,
                session_name, last_seen_time, lecture_id
            FROM attendance
        """)

        connection.execute("DROP TABLE attendance")
        connection.execute("ALTER TABLE attendance_new RENAME TO attendance")

        connection.execute("""
            CREATE UNIQUE INDEX ux_attendance_lecture_student
            ON attendance(lecture_id, student_name)
            WHERE lecture_id IS NOT NULL
        """)

        after_count = connection.execute(
            "SELECT COUNT(*) FROM attendance"
        ).fetchone()[0]

        if before_count != after_count:
            raise RuntimeError("Row count changed; migration aborted.")

        connection.commit()
        print(f"Migration successful. Rows preserved: {after_count}")
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

if __name__ == "__main__":
    main()
