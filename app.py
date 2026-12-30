import atexit
import calendar
import csv
import hashlib
import io
import os
import secrets
import socket
import sqlite3
import threading
import time
from collections import defaultdict, deque
from contextlib import closing
from datetime import datetime, timedelta
from functools import wraps
from pathlib import Path
from urllib.parse import urlparse

from werkzeug.middleware.proxy_fix import ProxyFix

from flask import (
    Flask,
    Response,
    stream_with_context,
    abort,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)

import attendance_db
from attendance_db import (
    DAY_NAMES,
    HOLIDAY_TYPES,
    CALENDAR_UPLOADS_DIR,
    TIMETABLE_UPLOADS_DIR,
    UNKNOWN_FACES_DIR,
    ExtraLectureConflictError,
    add_student_for_teacher,
    apply_semester_timetable,
    apply_calendar_entries,
    apply_calendar_review,
    authenticate_teacher,
    build_student_wise_history_rows,
    change_teacher_password,
    clear_semester_timetable_entries,
    count_pending_reviews_for_teacher,
    create_database,
    create_extra_lecture,
    create_holiday,
    create_calendar_upload,
    create_lecture,
    create_recovery_lecture,
    create_registration_token,
    create_review_request,
    create_semester,
    create_teacher,
    create_timetable_upload,
    decide_review_for_teacher,
    delete_academic_activity,
    delete_extra_lecture_for_teacher,
    delete_holiday,
    delete_lecture_for_teacher,
    delete_semester,
    delete_semester_timetable_entry,
    delete_timetable_upload,
    delete_student_for_teacher,
    find_duplicate_review_request,
    find_duplicate_student_for_teacher,
    find_overlapping_lecture,
    format_datetime_12h,
    format_time_12h,
    ensure_daily_timetable_lectures,
    generate_timetable_lectures,
    get_active_semester_for_teacher,
    get_calendar_upload_for_teacher,
    get_holiday_for_teacher,
    get_lecture_attendance_view,
    get_lecture_for_teacher,
    get_scheduler_teacher,
    get_semester_for_teacher,
    get_student_attendance_summary,
    get_student_for_teacher,
    get_teacher_attendance_history,
    get_teacher_by_id,
    get_teacher_by_username,
    get_teacher_settings,
    get_timetable_upload_for_teacher,
    get_unknown_face_for_teacher,
    get_valid_registration_token,
    group_history_records_by_date,
    is_lecture_active_now,
    is_weekly_off_or_holiday,
    ist_now,
    list_academic_activities_for_teacher,
    list_audit_logs_for_teacher,
    list_calendar_uploads_for_teacher,
    list_extra_lectures_for_teacher,
    list_holidays_for_teacher,
    list_lectures_for_teacher,
    list_registration_tokens_for_teacher,
    list_reviews_for_teacher,
    list_semester_timetable_entries,
    list_semesters_for_teacher,
    list_students_for_teacher,
    list_students_with_stats,
    list_teacher_class_divisions,
    list_timetable_uploads_for_teacher,
    list_unknown_faces_for_teacher,
    mark_unknown_face_registered,
    normalize_history_status_filter,
    preview_holiday_impact,
    preview_semester_timetable_apply,
    prune_unknown_faces,
    reconcile_stale_running_lectures,
    record_audit_log,
    record_manual_attendance_correction,
    register_student_from_token,
    resolve_unknown_face_for_teacher,
    revoke_registration_token,
    save_semester_timetable_entry,
    session_claimed_by_other_teacher,
    session_exists_on_date,
    summarize_attendance_history,
    update_holiday,
    update_semester,
    update_student_template_status,
    update_teacher_profile,
    update_teacher_settings,
    validate_student_registration_candidate,
)
from attendance_reports import (
    get_attendance_analytics_data,
    get_dashboard_analytics,
    get_low_attendance_alerts,
    get_monthly_report,
    get_student_wise_report,
    get_subject_wise_report,
    get_weekly_report,
)
from pdf_export import build_report_pdf
from sface_service import (
    DATASET_DIR,
    MIN_UNKNOWN_FACE_SIZE,
    cleanup_staged_enrollment_photos,
    enroll_student_sface_templates,
    recognition_manager,
    sanitize_student_folder_name,
    save_validated_enrollment_photos,
    student_has_existing_biometrics,
    validate_enrollment_batch,
    validate_enrollment_image_bytes,
)
from calendar_ocr import parse_calendar_ocr_lines, split_calendar_entries
from timetable_ocr import (
    build_extraction_summary,
    extract_ocr_lines_from_image,
    extract_timetable_from_file,
    parse_timetable_ocr_lines,
    save_and_validate_timetable_file,
    save_and_validate_timetable_image,
)

BASE_DIR = Path(__file__).resolve().parent
INSTANCE_DIR = BASE_DIR / "instance"
BACKUPS_DIR = BASE_DIR / "backups"


def _load_or_create_secret_key():
    env_key = os.environ.get("FACETRACK_SECRET_KEY")
    if env_key:
        return env_key
    INSTANCE_DIR.mkdir(exist_ok=True)
    secret_file = INSTANCE_DIR / "secret.key"
    if secret_file.exists():
        stored = secret_file.read_text(encoding="utf-8").strip()
        if stored:
            return stored
    generated = secrets.token_hex(32)
    secret_file.write_text(generated, encoding="utf-8")
    return generated


def _is_debug_mode_enabled():
    """Return True only when Flask debug mode is explicitly opted into via FACETRACK_DEBUG."""
    return os.environ.get("FACETRACK_DEBUG", "").strip().lower() in ("1", "true", "yes", "on")


app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1)
app.config["DEBUG"] = _is_debug_mode_enabled()
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.config["SECRET_KEY"] = _load_or_create_secret_key()
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
if os.environ.get("FACETRACK_SESSION_COOKIE_SECURE", "").strip().lower() in ("1", "true", "yes"):
    app.config["SESSION_COOKIE_SECURE"] = True
app.config["MAX_CONTENT_LENGTH"] = 24 * 1024 * 1024

app.jinja_env.filters["time12"] = format_time_12h
app.jinja_env.filters["datetime12"] = format_datetime_12h

_RATE_LIMIT_LOCK = threading.Lock()
_RATE_LIMIT_BUCKETS = defaultdict(deque)


def _check_rate_limit(key, max_requests, window_seconds):
    if app.config.get("DISABLE_RATE_LIMIT"):
        return True
    now = time.monotonic()
    with _RATE_LIMIT_LOCK:
        bucket = _RATE_LIMIT_BUCKETS[key]
        while bucket and (now - bucket[0]) > window_seconds:
            bucket.popleft()
        if len(bucket) >= max_requests:
            return False
        bucket.append(now)
        return True


@app.errorhandler(413)
def handle_payload_too_large(_err):
    if request.path.startswith("/api/") or request.path.startswith("/enroll/"):
        return jsonify({"ok": False, "error": "Uploaded files exceed the maximum allowed size."}), 413
    return "Uploaded files exceed the maximum allowed size.", 413

# Ensure database schema exists without altering existing attendance records.
create_database()
atexit.register(recognition_manager.shutdown)


def get_csrf_token():
    token = session.get("_csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["_csrf_token"] = token
    return token


def _validate_csrf():
    expected = session.get("_csrf_token")
    provided = request.headers.get("X-CSRFToken") or request.form.get("csrf_token")
    if not expected or not provided or not secrets.compare_digest(expected, provided):
        if request.path.startswith("/api/"):
            return jsonify({"error": "Invalid or missing CSRF token."}), 403
        abort(403, description="Invalid or missing CSRF token.")
    return None


def _static_asset_version(filename):
    """Return file mtime integer for cache-busting static JS/CSS URLs."""
    try:
        asset_path = BASE_DIR / "static" / filename
        return int(asset_path.stat().st_mtime)
    except OSError:
        return 1


@app.context_processor
def inject_template_globals():
    pending_count = 0
    if getattr(g, "teacher", None):
        pending_count = count_pending_reviews_for_teacher(g.teacher["id"])
    return {
        "csrf_token": get_csrf_token,
        "current_teacher": getattr(g, "teacher", None),
        "pending_reviews_badge": pending_count,
        "css_version": _static_asset_version("css/facetrack.css"),
        "js_version": _static_asset_version("js/facetrack.js"),
    }


def _get_public_enroll_only_hosts():
    """Return hostnames that should ONLY expose public /enroll/<token> and /static/* routes."""
    hosts = set()
    raw_hosts = os.environ.get("FACETRACK_PUBLIC_ONLY_HOSTS", "")
    for item in raw_hosts.split(","):
        cleaned = item.strip().lower().split(":")[0]
        if cleaned:
            hosts.add(cleaned)

    pub_base = (
        app.config.get("PUBLIC_BASE_URL")
        or os.environ.get("FACETRACK_PUBLIC_BASE_URL")
        or ""
    ).strip()
    if pub_base.startswith(("http://", "https://")):
        parsed_host = (urlparse(pub_base).hostname or "").strip().lower()
        if parsed_host and parsed_host not in ("127.0.0.1", "localhost", "::1"):
            hosts.add(parsed_host)
    return hosts


def _is_public_enroll_only_request():
    if os.environ.get("FACETRACK_PUBLIC_ENROLL_ONLY", "1").strip().lower() in ("0", "false", "no"):
        return False
    req_host = (request.host or "").split(":")[0].strip().lower()
    if not req_host:
        return False
    return req_host in _get_public_enroll_only_hosts()


def _should_run_background_scheduler():
    if app.config.get("DISABLE_BACKGROUND_SCHEDULER") or app.config.get("TESTING"):
        return False
    if os.environ.get("WERKZEUG_SERVER_FD") and os.environ.get("WERKZEUG_RUN_MAIN") != "true":
        return False
    return True


@app.after_request
def add_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    if response.mimetype == "text/html":
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


@app.before_request
def load_logged_in_teacher():
    if _is_public_enroll_only_request():
        allowed = (
            request.path.startswith("/enroll/")
            or request.path.startswith("/static/")
        )
        if not allowed:
            if request.path.startswith("/api/"):
                return jsonify({"error": "This public registration endpoint does not expose teacher or dashboard APIs."}), 403
            abort(403, description="Access through the public registration URL is restricted to student registration only.")

    if _should_run_background_scheduler():
        recognition_manager.ensure_scheduler_started()

    g.teacher = None
    teacher_id = session.get("teacher_id")
    if teacher_id is not None:
        teacher = get_teacher_by_id(teacher_id)
        if teacher and teacher["is_active"]:
            g.teacher = dict(teacher)
            if _should_run_background_scheduler():
                recognition_manager.set_authenticated_teacher(
                    g.teacher["id"],
                    class_name=g.teacher.get("class_name"),
                    division=g.teacher.get("division"),
                )
        else:
            session.clear()

    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        # Token-protected webhook endpoint is called by external Google Apps Script
        if request.path != "/api/google-form/webhook":
            csrf_error = _validate_csrf()
            if csrf_error is not None:
                return csrf_error


def _is_safe_next_url(target):
    if not target:
        return False
    parsed = urlparse(target)
    return not parsed.scheme and not parsed.netloc and target.startswith("/") and not target.startswith("//")


def login_required(view):
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if g.teacher is None:
            if request.path.startswith("/api/"):
                return jsonify({"error": "Authentication required."}), 401
            next_url = request.full_path if request.query_string else request.path
            return redirect(url_for("login", next=next_url))
        return view(*args, **kwargs)

    return wrapped_view


def _parse_int(value):
    if value is None or str(value).strip() == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _sanitize_csv_cell(value):
    text = "" if value is None else str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


# --- Authentication Routes ---

@app.route("/login", methods=["GET", "POST"])
def login():
    if g.teacher is not None:
        return redirect(url_for("dashboard"))

    error = None
    username_val = ""
    next_url = request.args.get("next") or request.form.get("next") or ""

    if request.method == "POST":
        username_val = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""

        if not username_val or not password:
            error = "Please enter both username and password."
        else:
            teacher, auth_error = authenticate_teacher(username_val, password)
            if teacher:
                csrf = session.get("_csrf_token")
                session.clear()
                if csrf:
                    session["_csrf_token"] = csrf
                session["teacher_id"] = teacher["id"]
                flash(f"Welcome back, {teacher['full_name']}.", "success")
                if _is_safe_next_url(next_url):
                    return redirect(next_url)
                return redirect(url_for("dashboard"))
            error = auth_error

    return render_template(
        "login.html",
        error=error,
        username=username_val,
        next_url=next_url,
    )


@app.route("/register", methods=["GET", "POST"])
def register():
    if g.teacher is not None:
        return redirect(url_for("dashboard"))

    error = None
    form_data = {
        "full_name": "",
        "username": "",
        "subject": "",
        "class_name": "",
        "division": "",
    }

    if request.method == "POST":
        form_data = {
            "full_name": (request.form.get("full_name") or "").strip(),
            "username": (request.form.get("username") or "").strip(),
            "subject": (request.form.get("subject") or "").strip(),
            "class_name": (request.form.get("class_name") or "").strip(),
            "division": (request.form.get("division") or "").strip(),
        }
        password = request.form.get("password") or ""
        confirm_password = request.form.get("confirm_password") or ""

        if not all(form_data.values()) or not password:
            error = "All fields are required to create a teacher account."
        elif len(form_data["username"]) < 3 or " " in form_data["username"]:
            error = "Username must be at least 3 characters without spaces."
        elif len(password) < 8:
            error = "Password must be at least 8 characters long."
        elif password != confirm_password:
            error = "Passwords do not match."
        elif get_teacher_by_username(form_data["username"]):
            error = "That username is already registered."
        else:
            teacher_id = create_teacher(
                full_name=form_data["full_name"],
                username=form_data["username"],
                password=password,
                subject=form_data["subject"],
                class_name=form_data["class_name"],
                division=form_data["division"],
            )
            csrf = session.get("_csrf_token")
            session.clear()
            if csrf:
                session["_csrf_token"] = csrf
            session["teacher_id"] = teacher_id
            flash("Teacher account created and signed in.", "success")
            return redirect(url_for("dashboard"))

    return render_template("register.html", error=error, form_data=form_data)


@app.route("/logout", methods=["POST"])
@login_required
def logout():
    recognition_manager.clear_authenticated_teacher(g.teacher["id"])
    recognition_manager.stop_session(g.teacher["id"])
    session.clear()
    flash("You have been signed out.", "info")
    return redirect(url_for("login"))


# --- Dashboard ---

def _build_dashboard_payload(
    teacher_id,
    requested_lecture_id=None,
    class_name=None,
    division=None,
    lecture_date=None,
):
    now_ist = ist_now()
    today_iso = now_ist.strftime("%Y-%m-%d")
    active_date = today_iso
    if lecture_date:
        try:
            active_date = _parse_strict_iso_date(lecture_date, "Date").strftime("%Y-%m-%d")
        except ValueError:
            active_date = today_iso

    rec_global = recognition_manager.get_status(teacher_id)
    running_lecture_id = rec_global.get("lecture_id") if rec_global.get("status") == "Running" else None

    all_lectures = list_lectures_for_teacher(teacher_id, running_lecture_id=running_lecture_id)
    selected_lecture = None

    if requested_lecture_id is not None:
        selected_lecture = next((l for l in all_lectures if l["id"] == requested_lecture_id), None)
        if selected_lecture and not lecture_date:
            active_date = selected_lecture["lecture_date"]

    scoped_lectures = all_lectures
    if class_name:
        scoped_lectures = [l for l in scoped_lectures if l["class_name"].strip().lower() == class_name.strip().lower()]
    if division:
        scoped_lectures = [l for l in scoped_lectures if l["division"].strip().lower() == division.strip().lower()]

    # Only include lectures belonging to the selected day (defaults to today)
    # so previous days' attendance is never silently mixed into today's list.
    day_lectures = [l for l in scoped_lectures if l["lecture_date"] == active_date]
    day_lectures.sort(key=lambda l: (l["start_time"], l["id"]))
    lectures = day_lectures

    if selected_lecture is None and day_lectures:
        running_match = next((l for l in day_lectures if l["id"] == running_lecture_id), None)
        active_match = next((l for l in day_lectures if is_lecture_active_now(l)), None)
        selected_lecture = running_match or active_match or day_lectures[0]

    pending_total = count_pending_reviews_for_teacher(teacher_id)

    if selected_lecture:
        view = get_lecture_attendance_view(
            teacher_id,
            selected_lecture["id"],
            running_lecture_id=running_lecture_id,
        )
        summary = view["summary"]
        records = view["records"]
        roster = view["roster"]
        pending_reviews = view["pending_reviews"]
        ctx_class = class_name or selected_lecture["class_name"]
        ctx_div = division or selected_lecture["division"]
        ctx_date = selected_lecture["lecture_date"]
    else:
        ctx_class = class_name or g.teacher["class_name"]
        ctx_div = division or g.teacher["division"]
        ctx_date = active_date
        roster = list_students_for_teacher(
            teacher_id,
            class_name=ctx_class,
            division=ctx_div,
        )
        pending_reviews = list_reviews_for_teacher(teacher_id, status_filter="Pending")
        summary = {
            "total_students": len(roster),
            "present": 0,
            "on_time": 0,
            "late": 0,
            "approved": 0,
            "absent": 0,
            "pending": 0,
            "needs_review": len([r for r in pending_reviews if r.get("attendance_date") == active_date]),
            "unknown_faces": 0,
            "unknown_pending": 0,
            "attendance_finalized": False,
            "has_roster": len(roster) > 0,
        }
        records = []

    selected_lecture_id = selected_lecture["id"] if selected_lecture else None
    recognition_status = recognition_manager.get_status(teacher_id, selected_lecture_id)
    lecture_is_active_now = is_lecture_active_now(selected_lecture)
    unknown_captures = list_unknown_faces_for_teacher(
        teacher_id,
        lecture_id=selected_lecture_id,
        capture_date=None if selected_lecture_id else ctx_date,
        limit=50,
    )
    if not selected_lecture:
        summary["unknown_faces"] = len(unknown_captures)
        summary["unknown_pending"] = sum(1 for u in unknown_captures if u.get("review_status") == "Pending")
    all_teacher_students = list_students_for_teacher(teacher_id)
    today_lectures = [l for l in all_lectures if l["lecture_date"] == today_iso]
    today_lectures.sort(key=lambda l: (l["start_time"], l["id"]))
    analytics = get_dashboard_analytics(teacher_id, running_lecture_id=running_lecture_id)

    return {
        "lectures": lectures,
        "today_lectures": today_lectures,
        "selected_date": active_date,
        "is_today_view": active_date == today_iso,
        "all_lectures_count": len(all_lectures),
        "selected_lecture": selected_lecture,
        "summary": summary,
        "pending_total": pending_total,
        "records": records,
        "roster": roster,
        "all_teacher_students": all_teacher_students,
        "pending_reviews": pending_reviews,
        "unknown_captures": unknown_captures,
        "recognition": recognition_status,
        "lecture_is_active_now": lecture_is_active_now,
        "class_divisions": list_teacher_class_divisions(teacher_id),
        "analytics": analytics,
        "context_filters": {
            "class_name": class_name or "",
            "division": division or "",
            "lecture_date": active_date,
            "default_class": ctx_class,
            "default_division": ctx_div,
            "default_date": ctx_date,
        },
    }


@app.route("/")
@login_required
def dashboard():
    requested_lecture_id = _parse_int(request.args.get("lecture_id"))
    class_name = (request.args.get("class_name") or "").strip() or None
    division = (request.args.get("division") or "").strip() or None
    lecture_date = (request.args.get("lecture_date") or "").strip() or None

    if request.args.get("lecture_id") and requested_lecture_id is None:
        flash("Invalid lecture selection.", "warning")
    elif requested_lecture_id is not None and not get_lecture_for_teacher(g.teacher["id"], requested_lecture_id):
        flash("You do not have access to that lecture.", "error")
        requested_lecture_id = None

    payload = _build_dashboard_payload(
        g.teacher["id"],
        requested_lecture_id=requested_lecture_id,
        class_name=class_name,
        division=division,
        lecture_date=lecture_date,
    )
    now_ist = ist_now()
    today_str = now_ist.strftime("%d %b %Y")
    today_iso = now_ist.strftime("%Y-%m-%d")
    return render_template(
        "dashboard.html",
        active_page="dashboard",
        today_str=today_str,
        today_iso=today_iso,
        **payload,
    )


@app.route("/api/dashboard")
@login_required
def api_dashboard():
    requested_lecture_id = _parse_int(request.args.get("lecture_id"))
    class_name = (request.args.get("class_name") or "").strip() or None
    division = (request.args.get("division") or "").strip() or None
    lecture_date = (request.args.get("lecture_date") or "").strip() or None
    if requested_lecture_id is not None and not get_lecture_for_teacher(g.teacher["id"], requested_lecture_id):
        return jsonify({"error": "Lecture not found or unauthorized."}), 404
    payload = _build_dashboard_payload(
        g.teacher["id"],
        requested_lecture_id=requested_lecture_id,
        class_name=class_name,
        division=division,
        lecture_date=lecture_date,
    )
    return jsonify(payload)


@app.route("/api/alerts/low-attendance")
@login_required
def api_low_attendance_alerts():
    class_name = (request.args.get("class_name") or "").strip() or None
    division = (request.args.get("division") or "").strip() or None
    raw_from = (request.args.get("date_from") or "").strip() or None
    raw_to = (request.args.get("date_to") or "").strip() or None
    try:
        date_from = _parse_strict_iso_date(raw_from, "From date") if raw_from else None
        date_to = _parse_strict_iso_date(raw_to, "To date") if raw_to else None
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if date_from and date_to and date_to < date_from:
        return jsonify({"error": "'To' date must be on or after 'From' date."}), 400

    raw_threshold = (request.args.get("threshold") or "").strip()
    threshold = None
    if raw_threshold:
        try:
            threshold = float(raw_threshold)
        except ValueError:
            return jsonify({"error": "Threshold must be a valid number."}), 400
        if threshold < 1.0 or threshold > 100.0:
            return jsonify({"error": "Threshold must be between 1% and 100%."}), 400

    alerts = get_low_attendance_alerts(
        g.teacher["id"],
        threshold=threshold,
        class_name=class_name,
        division=division,
        date_from=date_from,
        date_to=date_to,
    )
    return jsonify(alerts)


# --- Live Camera Preview ---

@app.route("/video_feed")
@login_required
def video_feed():
    teacher_id = g.teacher["id"]

    def generate():
        import time
        import cv2

        while True:
            status = recognition_manager.get_status(teacher_id)
            if status.get("status") != "Running":
                break

            frame = recognition_manager.get_latest_frame()
            if frame is None:
                time.sleep(0.1)
                continue

            ok, buffer = cv2.imencode(".jpg", frame)
            if not ok:
                time.sleep(0.1)
                continue

            yield (
                b"--frame\r\n"
                b"Content-Type: image/jpeg\r\n\r\n"
                + buffer.tobytes()
                + b"\r\n"
            )
            time.sleep(0.05)

    return Response(
        stream_with_context(generate()),
        mimetype="multipart/x-mixed-replace; boundary=frame",
        headers={"Cache-Control": "no-store"},
    )


# --- SFace Recognition Controls ---

@app.route("/api/recognition/status")
@login_required
def api_recognition_status():
    lecture_id = _parse_int(request.args.get("lecture_id"))
    lecture = None
    if lecture_id is not None:
        lecture = get_lecture_for_teacher(g.teacher["id"], lecture_id)
        if not lecture:
            return jsonify({"error": "Lecture not found or unauthorized."}), 404
    status_payload = recognition_manager.get_status(g.teacher["id"], lecture_id)
    status_payload["lecture_is_active_now"] = is_lecture_active_now(lecture)
    return jsonify(status_payload)


@app.route("/api/camera/health")
@login_required
def api_camera_health():
    lecture_id = _parse_int(request.args.get("lecture_id"))
    if lecture_id is not None and not get_lecture_for_teacher(g.teacher["id"], lecture_id):
        return jsonify({"error": "Lecture not found or unauthorized."}), 404
    st = recognition_manager.get_status(g.teacher["id"], lecture_id)
    return jsonify({
        "status": st.get("status"),
        "camera_health": st.get("camera_health", "Disconnected"),
        "camera_busy": bool(st.get("camera_busy")),
        "camera_source": st.get("camera_source"),
        "last_frame_at": st.get("last_frame_at"),
        "last_error_at": st.get("last_error_at"),
        "reconnect_attempts": st.get("reconnect_attempts", 0),
        "max_reconnect_attempts": st.get("max_reconnect_attempts", 3),
        "recovery_count": st.get("recovery_count", 0),
        "health_message": st.get("health_message"),
        "error": st.get("error"),
        "health_logs": st.get("health_logs", []),
    })


@app.route("/api/recognition/start", methods=["POST"])
@login_required
def api_recognition_start():
    data = request.get_json(silent=True) or request.form
    lecture_id = _parse_int(data.get("lecture_id"))
    if lecture_id is None:
        return jsonify({"ok": False, "error": "Please select a lecture first."}), 400

    ok, message, status_code = recognition_manager.start_session(g.teacher["id"], lecture_id)
    rec_status = recognition_manager.get_status(g.teacher["id"], lecture_id)
    payload = {
        "ok": ok,
        "message": message,
        "recognition": rec_status,
    }
    if not ok:
        payload["error"] = message
    return jsonify(payload), status_code


@app.route("/api/recognition/stop", methods=["POST"])
@login_required
def api_recognition_stop():
    data = request.get_json(silent=True) or request.form
    lecture_id = _parse_int(data.get("lecture_id"))
    ok, message, status_code = recognition_manager.stop_session(g.teacher["id"], lecture_id)
    rec_status = recognition_manager.get_status(g.teacher["id"], lecture_id)
    payload = {
        "ok": ok,
        "message": message,
        "recognition": rec_status,
    }
    if not ok:
        payload["error"] = message
    return jsonify(payload), status_code


@app.route("/api/recognition/auto-scheduler", methods=["POST"])
@login_required
def api_recognition_auto_scheduler():
    data = request.get_json(silent=True) or request.form
    raw_enabled = data.get("enabled")
    if isinstance(raw_enabled, str):
        enabled = raw_enabled.strip().lower() in ("1", "true", "yes", "on")
    else:
        enabled = bool(raw_enabled)
    state = recognition_manager.set_auto_scheduler_enabled(enabled)
    if state and not app.config.get("DISABLE_BACKGROUND_SCHEDULER"):
        recognition_manager.set_authenticated_teacher(
            g.teacher["id"],
            class_name=g.teacher.get("class_name"),
            division=g.teacher.get("division"),
        )
    return jsonify({"ok": True, "auto_scheduler_enabled": state})


@app.route("/api/lectures/<int:lecture_id>/recover", methods=["POST"])
@login_required
def api_recover_lecture(lecture_id):
    data = request.get_json(silent=True) or request.form
    duration = _parse_int(data.get("duration_minutes")) or 30
    new_id, error = create_recovery_lecture(g.teacher["id"], lecture_id, duration_minutes=duration)
    if error:
        return jsonify({"ok": False, "error": error}), 400
    return jsonify({
        "ok": True,
        "lecture_id": new_id,
        "redirect_url": url_for("dashboard", lecture_id=new_id),
    }), 201


# --- Unknown Face Capture Review & Secure Image Access ---

@app.route("/api/unknown-faces")
@login_required
def api_unknown_faces():
    lecture_id = _parse_int(request.args.get("lecture_id"))
    capture_date = (request.args.get("capture_date") or "").strip() or None
    status_filter = (request.args.get("status") or "").strip() or None
    if lecture_id is not None and not get_lecture_for_teacher(g.teacher["id"], lecture_id):
        return jsonify({"error": "Lecture not found or unauthorized."}), 404
    items = list_unknown_faces_for_teacher(
        g.teacher["id"],
        lecture_id=lecture_id,
        capture_date=capture_date,
        status_filter=status_filter,
    )
    return jsonify({"unknown_faces": items})


@app.route("/unknown-faces/<int:capture_id>/image")
@login_required
def unknown_face_image(capture_id):
    capture = get_unknown_face_for_teacher(g.teacher["id"], capture_id)
    if not capture:
        abort(404)
    base_dir = recognition_manager._unknown_faces_dir.resolve()
    try:
        img_path = (base_dir / capture["image_path"]).resolve()
        img_path.relative_to(base_dir)
    except (ValueError, OSError):
        abort(403)
    if not img_path.is_file() or img_path.suffix.lower() not in (".jpg", ".jpeg", ".png"):
        abort(404)
    resp = send_file(img_path, mimetype="image/jpeg", max_age=0)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/api/unknown-faces/<int:capture_id>/resolve", methods=["POST"])
@login_required
def api_resolve_unknown_face(capture_id):
    data = request.get_json(silent=True) or request.form
    action = (data.get("action") or "").strip().lower()
    matched_student_name = (data.get("matched_student_name") or "").strip() or None
    teacher_note = (data.get("teacher_note") or "").strip()
    log_approved_review = bool(data.get("log_approved_review"))

    ok, message = resolve_unknown_face_for_teacher(
        teacher_id=g.teacher["id"],
        capture_id=capture_id,
        action=action,
        matched_student_name=matched_student_name,
        teacher_note=teacher_note,
        log_approved_review=log_approved_review,
        unknown_dir=recognition_manager._unknown_faces_dir,
    )
    if not ok:
        return jsonify({"ok": False, "error": message}), 400
    return jsonify({"ok": True, "message": message})


@app.route("/api/unknown-faces/prune", methods=["POST"])
@login_required
def api_prune_unknown_faces():
    data = request.get_json(silent=True) or request.form
    retention_days = _parse_int(data.get("retention_days")) or 14
    deleted = prune_unknown_faces(
        teacher_id=g.teacher["id"],
        retention_days=retention_days,
        unknown_dir=recognition_manager._unknown_faces_dir,
    )
    return jsonify({"ok": True, "deleted": deleted})


# --- Lecture Management & Class Roster ---

def _validate_and_create_lecture(teacher_id, data):
    class_name = (data.get("class_name") or "").strip()
    division = (data.get("division") or "").strip()
    subject = (data.get("subject") or "").strip()
    lecture_date = (data.get("lecture_date") or "").strip()
    start_time = (data.get("start_time") or "").strip()
    end_time = (data.get("end_time") or "").strip()
    session_name = (data.get("session_name") or "").strip()
    notes = (data.get("notes") or "").strip()
    lecture_type = (data.get("lecture_type") or "Theory").strip()
    slot_label = (data.get("slot_label") or "").strip() or None

    if lecture_type not in ("Theory", "Practical"):
        lecture_type = "Theory"

    if not all([class_name, division, subject, lecture_date, start_time, end_time]):
        return None, "Please fill in class, division, subject, date, start time, and end time."

    try:
        datetime.strptime(lecture_date, "%Y-%m-%d")
        start_dt = datetime.strptime(start_time, "%H:%M")
        end_dt = datetime.strptime(end_time, "%H:%M")
    except ValueError:
        return None, "Please enter a valid date and start/end time."

    if end_dt <= start_dt:
        return None, "End time must be later than start time."

    overlap = find_overlapping_lecture(
        teacher_id=teacher_id,
        class_name=class_name,
        division=division,
        lecture_date=lecture_date,
        start_time=start_time,
        end_time=end_time,
    )
    if overlap:
        return (
            None,
            f"Overlaps with existing lecture '{overlap['subject']}' ({format_time_12h(overlap['start_time'])}–{format_time_12h(overlap['end_time'])}) for {class_name} ({division}).",
        )

    if not session_name:
        session_name = f"{subject} ({class_name} {division} {start_time})"

    if session_claimed_by_other_teacher(teacher_id, lecture_date, session_name):
        return (
            None,
            f"Session '{session_name}' on {lecture_date} is already assigned to another teacher's lecture.",
        )

    if session_exists_on_date(lecture_date, session_name):
        return (
            None,
            f"A lecture with session name '{session_name}' already exists on {lecture_date}. Please use a distinct session name.",
        )

    try:
        lecture_id = create_lecture(
            teacher_id=teacher_id,
            class_name=class_name,
            division=division,
            subject=subject,
            lecture_date=lecture_date,
            start_time=start_time,
            end_time=end_time,
            session_name=session_name,
            notes=notes,
            lecture_type=lecture_type,
            slot_label=slot_label,
        )
        return lecture_id, None
    except sqlite3.IntegrityError:
        return None, "A lecture with this class, division, date, and start time already exists."


def _handle_timetable_generation(teacher_id, data):
    class_name = (data.get("class_name") or "").strip()
    division = (data.get("division") or "").strip()
    schedule_date = (data.get("schedule_date") or data.get("lecture_date") or "").strip()
    schedule_type = (data.get("schedule_type") or "Theory").strip()
    subject = (data.get("subject") or "").strip()
    practical_duration = _parse_int(data.get("practical_duration")) or 60
    practical_start = (data.get("practical_start") or "08:00").strip()
    practical_end = (data.get("practical_end") or "12:00").strip()

    slot_subjects = {}
    for label_key, form_key in (
        ("Lecture 1", "slot_subject_l1"),
        ("Lecture 2", "slot_subject_l2"),
        ("Lecture 3", "slot_subject_l3"),
        ("Practical 1", "slot_subject_p1"),
        ("Practical 2", "slot_subject_p2"),
        ("Practical 3", "slot_subject_p3"),
        ("Practical 4", "slot_subject_p4"),
    ):
        val = (data.get(form_key) or "").strip()
        if val:
            slot_subjects[label_key] = val

    if isinstance(data.get("slot_subjects"), dict):
        for k, v in data["slot_subjects"].items():
            if isinstance(v, str) and v.strip():
                slot_subjects[str(k).strip()] = v.strip()

    try:
        result = generate_timetable_lectures(
            teacher_id=teacher_id,
            class_name=class_name,
            division=division,
            schedule_date=schedule_date,
            schedule_type=schedule_type,
            default_subject=subject,
            practical_duration_minutes=practical_duration,
            practical_start=practical_start,
            practical_end=practical_end,
            slot_subjects=slot_subjects,
        )
        return result, None
    except ValueError as exc:
        return None, str(exc)


@app.route("/lectures", methods=["GET", "POST"])
@login_required
def lectures():
    req_tab = (request.args.get("tab") or "").strip().lower()
    open_panel = req_tab in ("extra", "single", "timetable")
    active_tab = req_tab if req_tab in ("extra", "single", "timetable") else "extra"
    extra_conflicts = []

    if request.method == "POST":
        action = (request.form.get("action") or "create_lecture").strip()
        if action == "add_extra_lecture":
            active_tab = "extra"
            try:
                create_extra_lecture(
                    teacher_id=g.teacher["id"],
                    subject=request.form.get("subject") or "",
                    lecture_date=request.form.get("lecture_date") or "",
                    start_time=request.form.get("start_time") or "",
                    end_time=request.form.get("end_time") or "",
                    class_name=request.form.get("class_name") or g.teacher["class_name"],
                    division=request.form.get("division") or g.teacher["division"],
                    assigned_teacher=request.form.get("assigned_teacher") or g.teacher["full_name"],
                    lecture_type=request.form.get("lecture_type") or "Theory",
                    notes=request.form.get("notes") or "",
                )
                flash("Extra lecture scheduled successfully.", "success")
                return redirect(url_for("lectures"))
            except ExtraLectureConflictError as exc:
                extra_conflicts = exc.conflicts
                flash(str(exc), "error")
                open_panel = True
            except ValueError as exc:
                flash(str(exc), "error")
                open_panel = True
        elif action == "generate_timetable":
            active_tab = "timetable"
            result, error = _handle_timetable_generation(g.teacher["id"], request.form)
            if error:
                flash(error, "error")
                open_panel = True
            else:
                created_cnt = len(result["created"])
                skipped_cnt = len(result["skipped"])
                conflict_cnt = len(result["conflicts"])
                if created_cnt > 0:
                    msg = f"Generated {created_cnt} lecture slot(s)."
                    if skipped_cnt:
                        msg += f" Skipped {skipped_cnt} already-existing slot(s)."
                    if conflict_cnt:
                        msg += f" {conflict_cnt} slot(s) skipped due to overlap."
                    flash(msg, "success")
                    return redirect(url_for("lectures"))
                elif skipped_cnt > 0 and conflict_cnt == 0:
                    flash("All slots for this schedule are already generated (no duplicates created).", "info")
                    return redirect(url_for("lectures"))
                else:
                    flash("No slots generated due to overlapping existing lectures.", "warning")
                    open_panel = True
        else:
            active_tab = "single"
            lecture_id, error = _validate_and_create_lecture(g.teacher["id"], request.form)
            if error:
                flash(error, "error")
                open_panel = True
            else:
                flash("Lecture scheduled successfully.", "success")
                return redirect(url_for("lectures"))

    filter_class = (request.args.get("class_name") or "").strip() or None
    filter_division = (request.args.get("division") or "").strip() or None
    filter_date = (request.args.get("lecture_date") or "").strip() or None
    filter_type = (request.args.get("lecture_type") or "").strip() or None
    raw_view = (request.args.get("view") or "all").strip().lower()
    view_mode = raw_view if raw_view in ("all", "week", "month") else "all"
    raw_day = (request.args.get("day_of_week") or "").strip()
    filter_day = int(raw_day) if raw_day in ("0", "1", "2", "3", "4", "5", "6") else None

    now_ist = ist_now()
    today_str = now_ist.strftime("%Y-%m-%d")
    raw_anchor = (request.args.get("anchor_date") or filter_date or today_str).strip()
    try:
        anchor_dt = _parse_strict_iso_date(raw_anchor, "Date")
    except ValueError:
        anchor_dt = now_ist
    anchor_str = anchor_dt.strftime("%Y-%m-%d")

    date_from = None
    date_to = None
    period_label = "All Scheduled Dates"
    prev_anchor = None
    next_anchor = None
    if filter_date:
        # Exact date filter takes priority over range view
        try:
            _parse_strict_iso_date(filter_date, "Date")
        except ValueError:
            filter_date = None
    if not filter_date:
        if view_mode == "week":
            mon = anchor_dt - timedelta(days=anchor_dt.weekday())
            sun = mon + timedelta(days=6)
            date_from = mon.strftime("%Y-%m-%d")
            date_to = sun.strftime("%Y-%m-%d")
            period_label = f"Week of {mon.strftime('%d %b %Y')} – {sun.strftime('%d %b %Y')}"
            prev_anchor = (mon - timedelta(days=7)).strftime("%Y-%m-%d")
            next_anchor = (mon + timedelta(days=7)).strftime("%Y-%m-%d")
        elif view_mode == "month":
            last_day = calendar.monthrange(anchor_dt.year, anchor_dt.month)[1]
            m_start = anchor_dt.replace(day=1)
            m_end = anchor_dt.replace(day=last_day)
            date_from = m_start.strftime("%Y-%m-%d")
            date_to = m_end.strftime("%Y-%m-%d")
            period_label = anchor_dt.strftime("%B %Y")
            prev_month_end = m_start - timedelta(days=1)
            next_month_start = m_end + timedelta(days=1)
            prev_anchor = prev_month_end.replace(day=1).strftime("%Y-%m-%d")
            next_anchor = next_month_start.strftime("%Y-%m-%d")

    rec_status = recognition_manager.get_status(g.teacher["id"])
    running_lecture_id = rec_status.get("lecture_id") if rec_status.get("status") == "Running" else None

    teacher_lectures = list_lectures_for_teacher(
        g.teacher["id"],
        class_name=filter_class,
        division=filter_division,
        lecture_date=filter_date,
        date_from=date_from,
        date_to=date_to,
        lecture_type=filter_type,
        running_lecture_id=running_lecture_id,
    )
    enriched_lectures = []
    for lec in teacher_lectures:
        try:
            d_obj = datetime.strptime(lec["lecture_date"], "%Y-%m-%d")
            dow = d_obj.weekday()
            lec["day_of_week"] = dow
            lec["day_name"] = DAY_NAMES[dow]
        except (ValueError, TypeError, KeyError):
            lec["day_of_week"] = None
            lec["day_name"] = ""
        if filter_day is not None and lec["day_of_week"] != filter_day:
            continue
        enriched_lectures.append(lec)
    teacher_lectures = enriched_lectures
    if view_mode in ("week", "month"):
        teacher_lectures.sort(key=lambda l: (l["lecture_date"], l["start_time"], l["id"]))

    roster = list_students_for_teacher(g.teacher["id"])
    class_divisions = list_teacher_class_divisions(g.teacher["id"])
    active_semester = get_active_semester_for_teacher(g.teacher["id"])
    return render_template(
        "lectures.html",
        active_page="lectures",
        lectures=teacher_lectures,
        roster=roster,
        class_divisions=class_divisions,
        active_semester=active_semester,
        extra_conflicts=extra_conflicts,
        day_names=DAY_NAMES,
        today_str=today_str,
        open_panel=open_panel,
        active_tab=active_tab,
        period_nav={
            "view": view_mode,
            "anchor_date": anchor_str,
            "date_from": date_from or "",
            "date_to": date_to or "",
            "label": period_label,
            "prev_anchor": prev_anchor,
            "next_anchor": next_anchor,
        },
        filters={
            "class_name": filter_class or "",
            "division": filter_division or "",
            "lecture_date": filter_date or "",
            "lecture_type": filter_type or "",
            "day_of_week": str(filter_day) if filter_day is not None else "",
            "day_name": DAY_NAMES[filter_day] if filter_day is not None else "",
            "view": view_mode,
            "anchor_date": anchor_str,
        },
    )


@app.route("/api/extra-lectures", methods=["GET", "POST"])
@login_required
def api_extra_lectures():
    teacher_id = g.teacher["id"]
    if request.method == "GET":
        return jsonify({
            "ok": True,
            "extra_lectures": list_extra_lectures_for_teacher(
                teacher_id,
                lecture_date=(request.args.get("lecture_date") or "").strip() or None,
            ),
        })

    data = request.get_json(silent=True) or request.form
    try:
        res = create_extra_lecture(
            teacher_id=teacher_id,
            subject=data.get("subject") or "",
            lecture_date=data.get("lecture_date") or "",
            start_time=data.get("start_time") or "",
            end_time=data.get("end_time") or "",
            class_name=data.get("class_name") or g.teacher["class_name"],
            division=data.get("division") or g.teacher["division"],
            assigned_teacher=data.get("assigned_teacher") or g.teacher["full_name"],
            lecture_type=data.get("lecture_type") or "Theory",
            notes=data.get("notes") or "",
        )
        lec = get_lecture_for_teacher(teacher_id, res["lecture_id"])
        return jsonify({"ok": True, **res, "lecture": lec}), 201
    except ExtraLectureConflictError as exc:
        return jsonify({"ok": False, "conflict": True, "error": str(exc), "conflicts": exc.conflicts}), 409
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.route("/api/extra-lectures/<int:extra_id>", methods=["DELETE"])
@login_required
def api_delete_extra_lecture(extra_id):
    if not delete_extra_lecture_for_teacher(g.teacher["id"], extra_id):
        return jsonify({"ok": False, "error": "Extra lecture not found or unauthorized."}), 404
    return jsonify({"ok": True, "deleted": True})


@app.route("/api/timetable/generate", methods=["POST"])
@login_required
def api_timetable_generate():
    data = request.get_json(silent=True) or request.form
    result, error = _handle_timetable_generation(g.teacher["id"], data)
    if error:
        return jsonify({"ok": False, "error": error}), 400
    status_code = 201 if result["created"] else 200
    return jsonify({"ok": True, **result}), status_code


@app.route("/lectures/<int:lecture_id>/delete", methods=["POST"])
@login_required
def delete_lecture_route(lecture_id):
    if delete_lecture_for_teacher(g.teacher["id"], lecture_id):
        flash("Lecture deleted. Recorded camera attendance rows in the database were preserved.", "info")
    else:
        flash("Lecture not found or not authorized.", "error")
    return redirect(url_for("lectures"))


@app.route("/api/lectures", methods=["GET", "POST"])
@login_required
def api_lectures():
    if request.method == "GET":
        return jsonify({"lectures": list_lectures_for_teacher(g.teacher["id"])})
    data = request.get_json(silent=True) or request.form
    lecture_id, error = _validate_and_create_lecture(g.teacher["id"], data)
    if error:
        return jsonify({"error": error}), 400
    return jsonify({"lecture": get_lecture_for_teacher(g.teacher["id"], lecture_id)}), 201


@app.route("/api/lectures/<int:lecture_id>", methods=["DELETE"])
@login_required
def api_delete_lecture(lecture_id):
    if not delete_lecture_for_teacher(g.teacher["id"], lecture_id):
        return jsonify({"error": "Lecture not found or unauthorized."}), 404
    return jsonify({"deleted": True})


def _get_lan_ip():
    """Detect the host's LAN IPv4 address so registration links work on mobile devices."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(0.3)
            sock.connect(("8.8.8.8", 80))
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except OSError:
        pass
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if ip and not ip.startswith("127."):
            return ip
    except OSError:
        pass
    return None


def _classify_registration_url(url):
    parsed = urlparse((url or "").strip())
    host = (parsed.hostname or "").strip().lower()
    scheme = (parsed.scheme or "").strip().lower()
    if host in ("127.0.0.1", "localhost", "::1", ""):
        return "localhost"
    if scheme == "https":
        return "https"
    return "lan_http"


def _build_registration_url(token, public_base_override=None):
    override = (public_base_override or "").strip().rstrip("/")
    if override.startswith(("http://", "https://")):
        rel_path = url_for("student_enroll_page", token=token, _external=False)
        return f"{override}{rel_path}"

    public_base = (
        app.config.get("PUBLIC_BASE_URL")
        or os.environ.get("FACETRACK_PUBLIC_BASE_URL")
        or ""
    ).strip().rstrip("/")
    rel_path = url_for("student_enroll_page", token=token, _external=False)
    if public_base.startswith(("http://", "https://")):
        return f"{public_base}{rel_path}"

    host_header = (request.host or "").split(":")[0].strip().lower()
    if host_header in ("127.0.0.1", "localhost", "::1", "[::1]", ""):
        lan_ip = _get_lan_ip()
        if lan_ip:
            port_part = ""
            if ":" in (request.host or ""):
                port_part = ":" + request.host.split(":", 1)[1]
            scheme = request.scheme or "http"
            return f"{scheme}://{lan_ip}{port_part}{rel_path}"

    return url_for("student_enroll_page", token=token, _external=True)


def _enroll_rate_limit_key(prefix, token):
    session_key = session.get("_csrf_token")
    if session_key:
        return f"{prefix}:sess:{session_key[:16]}:{token[:16]}"
    client_ip = request.remote_addr or "unknown"
    return f"{prefix}:ip:{client_ip}:{token[:16]}"


def _load_unknown_capture_for_registration(teacher_id, raw_capture_id):
    """Validate ownership, review status, and file path for an unknown-face capture."""
    capture_id = _parse_int(raw_capture_id)
    if not capture_id or capture_id <= 0:
        return None, None, "Invalid unknown-face selection."
    capture = get_unknown_face_for_teacher(teacher_id, capture_id)
    if not capture:
        return None, None, "Unknown face capture not found or unauthorized."
    status = (capture.get("review_status") or "").strip()
    if status == "Registered":
        return capture, None, "This unknown face capture has already been registered as a student."
    if status in ("Matched", "Dismissed"):
        return capture, None, f"This unknown face capture is already marked '{status}'."
    if status not in ("Pending", "Pending Registration"):
        return capture, None, "This unknown face capture is not available for registration."

    base_dir = recognition_manager._unknown_faces_dir.resolve()
    try:
        img_path = (base_dir / capture["image_path"]).resolve()
        img_path.relative_to(base_dir)
    except (ValueError, OSError, TypeError):
        return capture, None, "Captured image path is invalid."
    if not img_path.is_file() or img_path.suffix.lower() not in (".jpg", ".jpeg", ".png"):
        return capture, None, "Captured unknown face image file is missing on the server."
    try:
        raw_bytes = img_path.read_bytes()
    except OSError:
        return capture, None, "Unable to read captured unknown face image."
    return capture, raw_bytes, None


@app.route("/students", methods=["GET", "POST"])
@login_required
def students():
    open_panel = request.args.get("register") == "1"
    req_tab = (request.args.get("tab") or "").strip().lower()
    active_tab = "manual" if req_tab == "manual" else "link"
    unknown_capture = None
    manual_form_data = {
        "student_name": "",
        "roll_number": "",
        "class_name": g.teacher["class_name"],
        "division": g.teacher["division"],
    }

    if request.method == "GET":
        raw_unk = (request.args.get("unknown_face_id") or "").strip()
        if raw_unk:
            cap_obj, _, cap_err = _load_unknown_capture_for_registration(g.teacher["id"], raw_unk)
            open_panel = True
            active_tab = "manual"
            if cap_err:
                flash(cap_err, "warning" if cap_obj else "error")
            else:
                unknown_capture = cap_obj

    if request.method == "POST":
        action = (request.form.get("action") or "add_student").strip()
        if action == "create_registration_link":
            active_tab = "link"
            class_name = (request.form.get("class_name") or g.teacher["class_name"]).strip()
            division = (request.form.get("division") or g.teacher["division"]).strip()
            expires_hours = _parse_int(request.form.get("expires_hours")) or 72
            max_uses = _parse_int(request.form.get("max_uses"))
            label = (request.form.get("label") or "").strip()
            public_base_input = (request.form.get("public_base_url") or "").strip().rstrip("/")
            if public_base_input.startswith(("http://", "https://")):
                app.config["PUBLIC_BASE_URL"] = public_base_input
            elif "public_base_url" in request.form and not public_base_input:
                app.config.pop("PUBLIC_BASE_URL", None)
            try:
                tok = create_registration_token(
                    g.teacher["id"],
                    class_name=class_name,
                    division=division,
                    expires_hours=expires_hours,
                    max_uses=max_uses,
                    label=label,
                )
                enroll_url = _build_registration_url(tok["token"], public_base_override=public_base_input)
                flash(f"Registration link created for {class_name} ({division}): {enroll_url}", "success")
                return redirect(url_for("students", register="1"))
            except ValueError as exc:
                flash(str(exc), "error")
                open_panel = True
        else:
            active_tab = "manual"
            open_panel = True
            raw_name = (request.form.get("student_name") or "").strip()
            roll_number = (request.form.get("roll_number") or "").strip()
            class_name = (request.form.get("class_name") or g.teacher["class_name"]).strip()
            division = (request.form.get("division") or g.teacher["division"]).strip()
            raw_unk_id = (request.form.get("unknown_face_id") or "").strip()

            manual_form_data = {
                "student_name": raw_name,
                "roll_number": roll_number,
                "class_name": class_name,
                "division": division,
            }

            safe_name = sanitize_student_folder_name(raw_name)
            err_msg = None
            raw_bytes = None
            min_dim = 120
            used_unknown_capture = None

            if raw_unk_id:
                cap_obj, cap_bytes, cap_err = _load_unknown_capture_for_registration(
                    g.teacher["id"], raw_unk_id
                )
                if cap_err:
                    err_msg = cap_err
                else:
                    used_unknown_capture = cap_obj
                    unknown_capture = cap_obj
                    raw_bytes = cap_bytes
                    min_dim = MIN_UNKNOWN_FACE_SIZE

            if not err_msg and not safe_name:
                err_msg = "Please enter a valid student name (letters, numbers, spaces, ., -, _)."
            elif not err_msg and (not class_name or not division):
                err_msg = "Class and division are required."
            elif not err_msg and len(roll_number) > 40:
                err_msg = "Roll number must be 40 characters or fewer."

            if not err_msg and not raw_unk_id:
                uploaded = request.files.get("student_photo")
                fname = (uploaded.filename or "").strip().lower() if uploaded else ""
                if not uploaded or not fname:
                    err_msg = "Please upload a student photo (JPG, JPEG, or PNG)."
                elif not fname.endswith((".jpg", ".jpeg", ".png")):
                    err_msg = "Unsupported image format. Only JPG, JPEG, or PNG photos are accepted."
                else:
                    raw_bytes = uploaded.read(2 * 1024 * 1024 + 1)
                    if len(raw_bytes) > 2 * 1024 * 1024:
                        err_msg = "Uploaded photo exceeds the 2 MB size limit."

            if not err_msg:
                dup_err = find_duplicate_student_for_teacher(
                    g.teacher["id"], safe_name, roll_number, class_name, division
                )
                if dup_err:
                    err_msg = dup_err

            dataset_dir = app.config.get("DATASET_DIR", DATASET_DIR)
            embeddings_path = recognition_manager._embeddings_path
            if not err_msg and student_has_existing_biometrics(
                safe_name, dataset_dir=dataset_dir, embeddings_path=embeddings_path
            ):
                err_msg = (
                    f"A face profile for '{safe_name}' already exists. "
                    "Existing biometric data cannot be overwritten."
                )

            validated_img = None
            validated_face = None
            validated_items = []
            if not err_msg:
                ok_face, validated_img, validated_face, face_msg = validate_enrollment_image_bytes(
                    raw_bytes,
                    min_image_dim=min_dim,
                    allowed_formats={"JPEG", "PNG"},
                )
                if not ok_face:
                    err_msg = face_msg
                else:
                    validated_items.append((validated_img, validated_face))

            # Optional additional samples when registering a new student from an unknown face (up to 5 extra = 6 total)
            if not err_msg and used_unknown_capture is not None:
                extra_files = [
                    f for f in request.files.getlist("additional_photos")
                    if f and (f.filename or "").strip()
                ]
                if len(extra_files) > 5:
                    err_msg = "Please upload at most 5 additional face photos (6 samples total including the original capture)."
                else:
                    for idx, extra_file in enumerate(extra_files, start=1):
                        e_name = (extra_file.filename or "").strip().lower()
                        if not e_name.endswith((".jpg", ".jpeg", ".png")):
                            err_msg = f"Additional photo #{idx}: only JPG, JPEG, or PNG images are accepted."
                            break
                        e_bytes = extra_file.read(2 * 1024 * 1024 + 1)
                        if len(e_bytes) > 2 * 1024 * 1024:
                            err_msg = f"Additional photo #{idx} exceeds the 2 MB size limit."
                            break
                        ok_e, e_img, e_face, e_msg = validate_enrollment_image_bytes(
                            e_bytes,
                            min_image_dim=120,
                            allowed_formats={"JPEG", "PNG"},
                        )
                        if not ok_e:
                            err_msg = f"Additional photo #{idx}: {e_msg}"
                            break
                        validated_items.append((e_img, e_face))

            if err_msg:
                flash(err_msg, "error")
            else:
                created_student_id = None
                staged_photos = False
                try:
                    created_student_id = add_student_for_teacher(
                        g.teacher["id"],
                        safe_name,
                        roll_number,
                        class_name,
                        division,
                        registration_status="Pending",
                        template_status="Pending",
                        photo_count=len(validated_items),
                    )
                    ok_stage, saved_cnt, stage_msg = save_validated_enrollment_photos(
                        safe_name,
                        validated_items,
                        dataset_dir=dataset_dir,
                        allow_overwrite=False,
                    )
                    if not ok_stage:
                        raise ValueError(stage_msg)
                    staged_photos = True

                    ok_tmpl, tmpl_cnt, tmpl_msg = enroll_student_sface_templates(
                        safe_name,
                        validated_items=validated_items,
                        dataset_dir=dataset_dir,
                        embeddings_path=embeddings_path,
                        min_required_photos=len(validated_items),
                        allow_overwrite=False,
                    )
                    if not ok_tmpl:
                        raise ValueError(tmpl_msg)

                    update_student_template_status(
                        g.teacher["id"],
                        created_student_id,
                        registration_status="Enrolled",
                        template_status="Ready",
                        registration_error=None,
                        photo_count=tmpl_cnt,
                    )
                    recognition_manager.reload_templates()

                    if used_unknown_capture is not None:
                        mark_unknown_face_registered(
                            g.teacher["id"],
                            used_unknown_capture["id"],
                            safe_name,
                            note=f"Registered as {safe_name} ({class_name} {division}) with {tmpl_cnt} sample(s)",
                        )
                        record_audit_log(
                            g.teacher["id"],
                            "unknown_face_registered",
                            "student",
                            created_student_id,
                            f"Registered student '{safe_name}' from unknown face #{used_unknown_capture['id']} with {tmpl_cnt} sample(s).",
                            details={"unknown_face_id": used_unknown_capture["id"], "sample_count": tmpl_cnt},
                        )
                    else:
                        record_audit_log(
                            g.teacher["id"],
                            "student_manual_enrolled",
                            "student",
                            created_student_id,
                            f"Added and enrolled '{safe_name}' ({class_name} {division}) with photo.",
                        )

                    success_note = (
                        f"Registered and enrolled {safe_name} in {class_name} - {division} "
                        f"with {tmpl_cnt} face sample(s)."
                    )
                    if "Warning:" in tmpl_msg:
                        success_note += " " + tmpl_msg[tmpl_msg.index("Warning:") :]
                    flash(success_note, "success")
                    return redirect(url_for("students"))
                except sqlite3.IntegrityError:
                    if staged_photos:
                        cleanup_staged_enrollment_photos(safe_name, dataset_dir=dataset_dir)
                    if created_student_id is not None:
                        delete_student_for_teacher(g.teacher["id"], created_student_id)
                    flash(
                        f"{safe_name} or roll number '{roll_number}' already exists in {class_name} - {division}.",
                        "warning",
                    )
                except ValueError as exc:
                    if staged_photos:
                        cleanup_staged_enrollment_photos(safe_name, dataset_dir=dataset_dir)
                    if created_student_id is not None:
                        delete_student_for_teacher(g.teacher["id"], created_student_id)
                    flash(str(exc), "error")

    search_q = (request.args.get("q") or "").strip() or None
    filter_class = (request.args.get("class_name") or "").strip() or None
    filter_div = (request.args.get("division") or "").strip() or None
    reg_filter = (request.args.get("reg_status") or "").strip() or None
    low_att_only = request.args.get("low_attendance") == "1"

    settings = get_teacher_settings(g.teacher["id"])
    roster = list_students_with_stats(
        g.teacher["id"],
        search=search_q,
        class_name=filter_class,
        division=filter_div,
        status_filter=reg_filter,
        low_attendance_only=low_att_only,
        threshold=settings["attendance_shortage_threshold"],
    )
    tokens = list_registration_tokens_for_teacher(g.teacher["id"])
    for tok in tokens:
        tok["enroll_url"] = _build_registration_url(tok["token"])
        tok["url_kind"] = _classify_registration_url(tok["enroll_url"])
    class_divisions = list_teacher_class_divisions(g.teacher["id"])
    google_webhook_configured = bool((os.environ.get("FACETRACK_GOOGLE_WEBHOOK_SECRET") or "").strip())
    google_sheets_configured = bool((os.environ.get("FACETRACK_GOOGLE_SHEETS_CREDENTIALS") or "").strip())
    return render_template(
        "students.html",
        active_page="students",
        roster=roster,
        registration_tokens=tokens,
        class_divisions=class_divisions,
        shortage_threshold=settings["attendance_shortage_threshold"],
        google_form_url=settings.get("google_form_url") or "",
        google_webhook_configured=google_webhook_configured,
        google_sheets_configured=google_sheets_configured,
        filters={
            "q": search_q or "",
            "class_name": filter_class or "",
            "division": filter_div or "",
            "reg_status": reg_filter or "",
            "low_attendance": low_att_only,
        },
        open_panel=open_panel,
        active_tab=active_tab,
        unknown_capture=unknown_capture,
        manual_form=manual_form_data,
        public_base_url=app.config.get("PUBLIC_BASE_URL") or os.environ.get("FACETRACK_PUBLIC_BASE_URL") or "",
    )


def _validate_google_form_url(raw_url):
    """Allow clearing or valid HTTPS Google Forms URLs only."""
    cleaned = (raw_url or "").strip()
    if not cleaned:
        return "", None
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").strip().lower()
    if parsed.scheme != "https":
        return None, "Google Form URL must start with https://"
    if host not in ("docs.google.com", "forms.gle") and not host.endswith(".docs.google.com"):
        return None, "Please enter a valid Google Form URL (docs.google.com or forms.gle)."
    return cleaned, None


def _append_student_to_google_form_csv(student_record):
    """Append a processed Google Form submission to an Excel-compatible UTF-8 BOM CSV file."""
    exports_dir = Path(app.config.get("EXPORTS_DIR", Path(__file__).resolve().parent / "exports"))
    exports_dir.mkdir(parents=True, exist_ok=True)
    csv_path = exports_dir / "google_form_registrations.csv"
    file_exists = csv_path.is_file() and csv_path.stat().st_size > 0
    with open(csv_path, "a", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        if not file_exists:
            writer.writerow([
                "Timestamp (IST)",
                "Student Name",
                "Roll Number",
                "Class",
                "Division",
                "Registration Status",
                "Template Status",
                "Source",
            ])
        writer.writerow([
            _sanitize_csv_cell(student_record.get("timestamp") or ist_now().strftime("%Y-%m-%d %H:%M:%S")),
            _sanitize_csv_cell(student_record.get("student_name") or ""),
            _sanitize_csv_cell(student_record.get("roll_number") or ""),
            _sanitize_csv_cell(student_record.get("class_name") or ""),
            _sanitize_csv_cell(student_record.get("division") or ""),
            _sanitize_csv_cell(student_record.get("registration_status") or ""),
            _sanitize_csv_cell(student_record.get("template_status") or ""),
            _sanitize_csv_cell(student_record.get("source") or "Google Form"),
        ])
    return csv_path


@app.route("/students/google-form/config", methods=["POST"])
@login_required
def save_google_form_config():
    raw_url = request.form.get("google_form_url") or ""
    cleaned, err = _validate_google_form_url(raw_url)
    if err:
        flash(err, "error")
        return redirect(url_for("students", register="1", tab="link"))
    update_teacher_settings(g.teacher["id"], google_form_url=cleaned)
    record_audit_log(
        g.teacher["id"],
        "google_form_url_updated",
        "settings",
        g.teacher["id"],
        "Updated configured Google Form registration URL." if cleaned else "Cleared configured Google Form registration URL.",
    )
    flash("Google Form URL saved." if cleaned else "Google Form URL cleared.", "success")
    return redirect(url_for("students", register="1", tab="link"))


@app.route("/students/google-form/export.csv")
@login_required
def export_google_form_students_csv():
    """Export registered students as an Excel-compatible UTF-8 BOM CSV."""
    roster = list_students_for_teacher(g.teacher["id"])
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "Student Name",
        "Roll Number",
        "Class",
        "Division",
        "Registration Status",
        "SFace Template Status",
        "Photo Count",
        "Registration Date",
    ])
    for stu in roster:
        writer.writerow([
            _sanitize_csv_cell(stu.get("student_name") or ""),
            _sanitize_csv_cell(stu.get("roll_number") or ""),
            _sanitize_csv_cell(stu.get("class_name") or ""),
            _sanitize_csv_cell(stu.get("division") or ""),
            _sanitize_csv_cell(stu.get("registration_status") or "Enrolled"),
            _sanitize_csv_cell(stu.get("template_status") or "Ready"),
            _sanitize_csv_cell(stu.get("photo_count") or 0),
            _sanitize_csv_cell((stu.get("created_at") or "")[:10]),
        ])
    filename = f"facetrack_students_{ist_now().strftime('%Y%m%d_%H%M%S')}.csv"
    csv_bytes = ("\ufeff" + output.getvalue()).encode("utf-8")
    return Response(
        csv_bytes,
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@app.route("/api/google-form/sync", methods=["POST"])
@login_required
def api_google_form_sync():
    """Check configuration for automated Google Sheets sync; never fabricate sync success."""
    creds_path = (os.environ.get("FACETRACK_GOOGLE_SHEETS_CREDENTIALS") or "").strip()
    webhook_secret = (os.environ.get("FACETRACK_GOOGLE_WEBHOOK_SECRET") or "").strip()
    if not creds_path and not webhook_secret:
        return jsonify({
            "ok": False,
            "configured": False,
            "error": (
                "Google Sheets / Apps Script integration is not configured yet. "
                "Set FACETRACK_GOOGLE_WEBHOOK_SECRET for webhook sync or "
                "FACETRACK_GOOGLE_SHEETS_CREDENTIALS for Google Sheets API sync."
            ),
        }), 503
    if creds_path and not Path(creds_path).is_file():
        return jsonify({
            "ok": False,
            "configured": False,
            "error": "Configured FACETRACK_GOOGLE_SHEETS_CREDENTIALS file was not found on the server.",
        }), 503
    return jsonify({
        "ok": False,
        "configured": True,
        "error": (
            "Webhook / credentials are configured. Live Google Sheets API pull requires "
            "installing google-api-python-client and authorizing a linked Sheet ID, "
            "or pushing submissions via POST /api/google-form/webhook."
        ),
    }), 501


@app.route("/api/google-form/webhook", methods=["POST"])
def api_google_form_webhook():
    """
    Token-protected endpoint for Google Apps Script to submit Google Form responses.
    Requires FACETRACK_GOOGLE_WEBHOOK_SECRET environment variable on the server.
    """
    expected_secret = (os.environ.get("FACETRACK_GOOGLE_WEBHOOK_SECRET") or "").strip()
    if not expected_secret:
        return jsonify({
            "ok": False,
            "error": "Google Form webhook is disabled because FACETRACK_GOOGLE_WEBHOOK_SECRET is not configured.",
        }), 503
    provided_secret = (request.headers.get("X-FaceTrack-Secret") or "").strip()
    if not provided_secret or not secrets.compare_digest(provided_secret, expected_secret):
        return jsonify({"ok": False, "error": "Unauthorized webhook request."}), 401

    data = request.get_json(silent=True) or {}
    teacher_id = _parse_int(data.get("teacher_id"))
    if teacher_id is None:
        teacher = get_scheduler_teacher()
        if not teacher:
            return jsonify({"ok": False, "error": "No active teacher account found."}), 400
        teacher_id = teacher["id"]
    elif not get_teacher_by_id(teacher_id):
        return jsonify({"ok": False, "error": "Teacher account not found."}), 404

    safe_name = sanitize_student_folder_name(data.get("student_name") or "")
    roll_number = (data.get("roll_number") or "").strip()
    class_name = (data.get("class_name") or "").strip()
    division = (data.get("division") or "").strip()
    if not safe_name or not roll_number or not class_name or not division:
        return jsonify({
            "ok": False,
            "error": "student_name, roll_number, class_name, and division are required.",
        }), 400

    dup_err = find_duplicate_student_for_teacher(
        teacher_id, safe_name, roll_number, class_name, division
    )
    if dup_err:
        return jsonify({"ok": False, "duplicate": True, "error": dup_err}), 409

    import base64
    photo_b64 = (data.get("student_photo_base64") or "").strip()
    validated_item = None
    dataset_dir = app.config.get("DATASET_DIR", DATASET_DIR)
    embeddings_path = recognition_manager._embeddings_path
    if photo_b64:
        try:
            raw_bytes = base64.b64decode(photo_b64, validate=True)
        except Exception:
            return jsonify({"ok": False, "error": "Invalid base64 image payload."}), 400
        ok_face, v_img, v_face, face_msg = validate_enrollment_image_bytes(
            raw_bytes, min_image_dim=120, allowed_formats={"JPEG", "PNG"}
        )
        if not ok_face:
            return jsonify({"ok": False, "error": face_msg}), 400
        if student_has_existing_biometrics(safe_name, dataset_dir=dataset_dir, embeddings_path=embeddings_path):
            return jsonify({"ok": False, "error": f"Biometric profile for '{safe_name}' already exists."}), 409
        validated_item = (v_img, v_face)

    created_id = None
    staged = False
    try:
        reg_status = "Pending"
        tmpl_status = "Pending"
        photo_cnt = 1 if validated_item else 0
        created_id = add_student_for_teacher(
            teacher_id,
            safe_name,
            roll_number,
            class_name,
            division,
            registration_status=reg_status,
            template_status=tmpl_status,
            photo_count=photo_cnt,
            registration_error=None if validated_item else "Awaiting face photo enrollment",
        )
        if validated_item:
            ok_stage, _, stage_msg = save_validated_enrollment_photos(
                safe_name, [validated_item], dataset_dir=dataset_dir, allow_overwrite=False
            )
            if not ok_stage:
                raise ValueError(stage_msg)
            staged = True
            ok_tmpl, tmpl_cnt, tmpl_msg = enroll_student_sface_templates(
                safe_name,
                validated_items=[validated_item],
                dataset_dir=dataset_dir,
                embeddings_path=embeddings_path,
                min_required_photos=1,
                allow_overwrite=False,
            )
            if not ok_tmpl:
                raise ValueError(tmpl_msg)
            update_student_template_status(
                teacher_id,
                created_id,
                registration_status="Enrolled",
                template_status="Ready",
                registration_error=None,
                photo_count=tmpl_cnt,
            )
            recognition_manager.reload_templates()
            reg_status = "Enrolled"
            tmpl_status = "Ready"

        _append_student_to_google_form_csv({
            "student_name": safe_name,
            "roll_number": roll_number,
            "class_name": class_name,
            "division": division,
            "registration_status": reg_status,
            "template_status": tmpl_status,
            "source": "Google Form Webhook",
        })
        record_audit_log(
            teacher_id,
            "google_form_student_received",
            "student",
            created_id,
            f"Received Google Form registration for '{safe_name}' ({class_name} {division}, status={reg_status}).",
        )
        return jsonify({
            "ok": True,
            "student_id": created_id,
            "registration_status": reg_status,
            "template_status": tmpl_status,
        }), 201
    except Exception as exc:
        if staged:
            cleanup_staged_enrollment_photos(safe_name, dataset_dir=dataset_dir)
        if created_id is not None:
            delete_student_for_teacher(teacher_id, created_id)
        return jsonify({"ok": False, "error": str(exc)}), 400


def _get_running_lecture_id_for_teacher(teacher_id):
    rec_status = recognition_manager.get_status(teacher_id)
    if rec_status and rec_status.get("status") == "Running":
        return rec_status.get("lecture_id")
    return None


def _resolve_analytics_request_params(args, teacher_id, fixed_student_id=None, default_report_type=None):
    """Validate and resolve analytics query params for Reports / Student Analytics API."""
    now_ist = ist_now()
    raw_df = (args.get("date_from") or "").strip() or None
    raw_dt = (args.get("date_to") or "").strip() or None
    raw_ws = (args.get("week_start") or "").strip() or None
    raw_year = (args.get("year") or "").strip()
    raw_month = (args.get("month") or "").strip()
    raw_subject = (args.get("subject") or "").strip() or None
    raw_class = (args.get("class_name") or "").strip() or None
    raw_div = (args.get("division") or "").strip() or None
    raw_report_type = (args.get("report_type") or default_report_type or "").strip().lower()

    if raw_report_type and raw_report_type not in ("weekly", "monthly", "student", "subject", "records"):
        return None, "Unsupported report type.", 400

    for val, label in ((raw_df, "From date"), (raw_dt, "To date"), (raw_ws, "Week start date")):
        if val:
            try:
                _parse_strict_iso_date(val, label)
            except ValueError as exc:
                return None, str(exc), 400

    if raw_df and raw_dt and raw_dt < raw_df:
        return None, "'To' date must be on or after 'From' date.", 400

    for val, label in ((raw_subject, "Subject"), (raw_class, "Class name"), (raw_div, "Division")):
        if val and (len(val) > 160 or any(ord(c) < 32 for c in val)):
            return None, f"{label} contains an invalid value.", 400

    year_val = None
    if raw_year:
        year_val = _parse_int(raw_year)
        if year_val is None or year_val < 2000 or year_val > 2100:
            return None, "Year must be a valid integer between 2000 and 2100.", 400

    month_val = None
    if raw_month:
        month_val = _parse_int(raw_month)
        if month_val is None or month_val < 1 or month_val > 12:
            return None, "Month must be a valid integer between 1 and 12.", 400

    student_id_val = fixed_student_id
    if student_id_val is None:
        raw_sid = (args.get("student_id") or "").strip()
        if raw_sid:
            student_id_val = _parse_int(raw_sid)
            if student_id_val is None or student_id_val <= 0:
                return None, "Invalid student selection.", 400
            if not get_student_for_teacher(teacher_id, student_id_val):
                return None, "Student not found or unauthorized.", 404

    lecture_id_val = None
    raw_lid = (args.get("lecture_id") or "").strip()
    if raw_lid:
        lecture_id_val = _parse_int(raw_lid)
        if lecture_id_val is None or lecture_id_val <= 0:
            return None, "Invalid lecture selection.", 400
        if not get_lecture_for_teacher(teacher_id, lecture_id_val, now=now_ist):
            return None, "Lecture not found or unauthorized.", 404

    eff_from = raw_df
    eff_to = raw_dt
    if not eff_from and not eff_to:
        if raw_ws:
            ws_dt = _parse_strict_iso_date(raw_ws, "Week start date")
            eff_from = ws_dt.strftime("%Y-%m-%d")
            eff_to = (ws_dt + timedelta(days=6)).strftime("%Y-%m-%d")
        elif raw_report_type == "weekly":
            mon = now_ist - timedelta(days=now_ist.weekday())
            eff_from = mon.strftime("%Y-%m-%d")
            eff_to = (mon + timedelta(days=6)).strftime("%Y-%m-%d")
        elif raw_report_type == "monthly" or (year_val is not None and month_val is not None):
            y = year_val if year_val is not None else now_ist.year
            m = month_val if month_val is not None else now_ist.month
            last_day = calendar.monthrange(y, m)[1]
            eff_from = f"{y:04d}-{m:02d}-01"
            eff_to = f"{y:04d}-{m:02d}-{last_day:02d}"
    elif eff_from and not eff_to and raw_report_type == "weekly":
        eff_to = eff_from
    elif eff_to and not eff_from and raw_report_type == "weekly":
        eff_from = eff_to

    return {
        "date_from": eff_from,
        "date_to": eff_to,
        "subject": raw_subject,
        "class_name": raw_class,
        "division": raw_div,
        "student_id": student_id_val,
        "lecture_id": lecture_id_val,
    }, None, 200


@app.route("/students/<int:student_id>")
@login_required
def student_detail(student_id):
    raw_df = (request.args.get("date_from") or "").strip() or None
    raw_dt = (request.args.get("date_to") or "").strip() or None

    resolved, validation_err, _ = _resolve_analytics_request_params(
        request.args,
        g.teacher["id"],
        fixed_student_id=student_id,
    )
    status_code = 200
    if validation_err:
        flash(validation_err, "error")
        status_code = 400
        date_from = None
        date_to = None
    else:
        date_from = resolved["date_from"]
        date_to = resolved["date_to"]

    summary = get_student_attendance_summary(
        g.teacher["id"],
        student_id,
        date_from=date_from,
        date_to=date_to,
    )
    if not summary:
        flash("Student not found or unauthorized.", "error")
        return redirect(url_for("students"))

    return render_template(
        "student_detail.html",
        active_page="students",
        detail=summary,
        filters={
            "date_from": raw_df or "",
            "date_to": raw_dt or "",
        },
    ), status_code


@app.route("/api/students/<int:student_id>/analytics")
@login_required
def api_student_analytics(student_id):
    if student_id <= 0 or not get_student_for_teacher(g.teacher["id"], student_id):
        return jsonify({"ok": False, "error": "Student not found or unauthorized."}), 404

    resolved, validation_err, err_code = _resolve_analytics_request_params(
        request.args,
        g.teacher["id"],
        fixed_student_id=student_id,
    )
    if validation_err:
        return jsonify({"ok": False, "error": validation_err}), err_code

    running_lid = _get_running_lecture_id_for_teacher(g.teacher["id"])
    try:
        analytics = get_attendance_analytics_data(
            g.teacher["id"],
            date_from=resolved["date_from"],
            date_to=resolved["date_to"],
            subject=resolved["subject"],
            student_id=student_id,
            running_lecture_id=running_lid,
        )
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    if not analytics:
        return jsonify({"ok": False, "error": "Student not found or unauthorized."}), 404
    return jsonify({"ok": True, **analytics})


@app.route("/api/students/<int:student_id>/history")
@login_required
def api_student_history(student_id):
    date_from = (request.args.get("date_from") or "").strip() or None
    date_to = (request.args.get("date_to") or "").strip() or None
    summary = get_student_attendance_summary(
        g.teacher["id"],
        student_id,
        date_from=date_from,
        date_to=date_to,
    )
    if not summary:
        return jsonify({"error": "Student not found or unauthorized."}), 404
    return jsonify(summary)


@app.route("/students/registration-links/<int:token_id>/revoke", methods=["POST"])
@login_required
def revoke_registration_link_route(token_id):
    if revoke_registration_token(g.teacher["id"], token_id):
        flash("Registration link revoked.", "info")
    else:
        flash("Registration link not found or unauthorized.", "error")
    return redirect(url_for("students", register="1"))


@app.route("/api/registration-links", methods=["POST"])
@login_required
def api_create_registration_link():
    data = request.get_json(silent=True) or request.form
    class_name = (data.get("class_name") or g.teacher["class_name"]).strip()
    division = (data.get("division") or g.teacher["division"]).strip()
    expires_hours = _parse_int(data.get("expires_hours")) or 72
    max_uses = _parse_int(data.get("max_uses"))
    label = (data.get("label") or "").strip()
    try:
        tok = create_registration_token(
            g.teacher["id"],
            class_name=class_name,
            division=division,
            expires_hours=expires_hours,
            max_uses=max_uses,
            label=label,
        )
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    tok["enroll_url"] = _build_registration_url(tok["token"])
    tok["url_kind"] = _classify_registration_url(tok["enroll_url"])
    return jsonify({"ok": True, **tok}), 201


@app.route("/students/<int:student_id>/retry-templates", methods=["POST"])
@login_required
def retry_student_templates_route(student_id):
    student = get_student_for_teacher(g.teacher["id"], student_id)
    if not student:
        flash("Student not found or unauthorized.", "error")
        return redirect(url_for("students"))

    ok, saved_count, msg = enroll_student_sface_templates(
        student["student_name"],
        image_bytes_list=None,
        dataset_dir=app.config.get("DATASET_DIR", DATASET_DIR),
        embeddings_path=recognition_manager._embeddings_path,
    )
    if ok:
        update_student_template_status(
            g.teacher["id"],
            student_id,
            registration_status="Enrolled",
            template_status="Ready",
            registration_error=None,
            photo_count=saved_count,
        )
        recognition_manager.reload_templates()
        flash(f"SFace templates generated for {student['student_name']} ({saved_count} photos).", "success")
    else:
        update_student_template_status(
            g.teacher["id"],
            student_id,
            registration_status="Pending",
            template_status="Failed",
            registration_error=msg,
        )
        flash(f"Template retry failed: {msg}", "error")
    return redirect(url_for("students"))


# --- Public Student Self-Registration (Token-Protected) ---

ALLOWED_UPLOAD_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")


@app.route("/enroll/<token>")
def student_enroll_page(token):
    tok, err = get_valid_registration_token(token)
    return render_template(
        "student_enroll.html",
        token=token,
        token_info=tok,
        token_error=err,
    )


@app.route("/enroll/<token>/validate-frame", methods=["POST"])
def student_enroll_validate_frame(token):
    if not _check_rate_limit(_enroll_rate_limit_key("validate", token), max_requests=60, window_seconds=120):
        return jsonify({"ok": False, "error": "Too many validation attempts. Please wait a moment and try again."}), 429

    tok, err = get_valid_registration_token(token)
    if err:
        return jsonify({"ok": False, "error": err}), 403

    uploaded = request.files.get("frame")
    if not uploaded:
        return jsonify({"ok": False, "error": "No image frame received."}), 400
    fname = (uploaded.filename or "").strip().lower()
    if fname and "." in fname and not fname.endswith(ALLOWED_UPLOAD_EXTENSIONS):
        return jsonify({"ok": False, "error": "Only JPEG, PNG, or WEBP face images are accepted."}), 400
    raw_bytes = uploaded.read(2 * 1024 * 1024 + 1)
    ok, _, _, msg = validate_enrollment_image_bytes(raw_bytes)
    if not ok:
        return jsonify({"ok": False, "error": msg}), 400
    return jsonify({"ok": True, "message": msg})


@app.route("/enroll/<token>/submit", methods=["POST"])
def student_enroll_submit(token):
    if not _check_rate_limit(_enroll_rate_limit_key("submit", token), max_requests=10, window_seconds=300):
        return jsonify({"ok": False, "error": "Too many registration attempts. Please wait a few minutes before retrying."}), 429

    tok, err = get_valid_registration_token(token)
    if err:
        return jsonify({"ok": False, "error": err}), 403

    student_name = (request.form.get("student_name") or "").strip()
    roll_number = (request.form.get("roll_number") or "").strip()
    class_name = (request.form.get("class_name") or "").strip()
    division = (request.form.get("division") or "").strip()
    institutional_id = (request.form.get("institutional_id") or "").strip()
    consent_raw = (request.form.get("consent_given") or "").strip().lower()
    consent_given = consent_raw in ("1", "true", "yes", "on")

    safe_name = sanitize_student_folder_name(student_name)
    if not safe_name:
        return jsonify({"ok": False, "error": "Please enter a valid full name (letters, numbers, spaces, ., -, _)."}), 400

    if not roll_number or len(roll_number) > 40:
        return jsonify({"ok": False, "error": "Please enter a valid roll number."}), 400

    ok_cand, cand_err = validate_student_registration_candidate(
        token_str=token,
        student_name=safe_name,
        roll_number=roll_number,
        class_name=class_name,
        division=division,
        consent_given=consent_given,
    )
    if not ok_cand:
        return jsonify({"ok": False, "error": cand_err}), 400

    dataset_dir = app.config.get("DATASET_DIR", DATASET_DIR)
    embeddings_path = recognition_manager._embeddings_path
    if student_has_existing_biometrics(
        safe_name,
        dataset_dir=dataset_dir,
        embeddings_path=embeddings_path,
    ):
        return jsonify({
            "ok": False,
            "error": f"A face profile for '{safe_name}' already exists. Existing biometric data cannot be overwritten.",
        }), 409

    photos = request.files.getlist("photos")
    if len(photos) < 5 or len(photos) > 10:
        return jsonify({"ok": False, "error": "Please capture or upload 5–7 guided face photos before submitting."}), 400

    image_bytes_list = []
    for f in photos:
        fname = (f.filename or "").strip().lower()
        if fname and "." in fname and not fname.endswith(ALLOWED_UPLOAD_EXTENSIONS):
            return jsonify({"ok": False, "error": "Only JPEG, PNG, or WEBP face images are accepted."}), 400
        raw = f.read(2 * 1024 * 1024 + 1)
        if len(raw) > 2 * 1024 * 1024:
            return jsonify({"ok": False, "error": "One of the uploaded photos exceeds the 2 MB size limit."}), 400
        image_bytes_list.append(raw)

    ok_batch, validated_items, batch_msg = validate_enrollment_batch(
        image_bytes_list,
        min_required_photos=5,
    )
    if not ok_batch:
        return jsonify({"ok": False, "error": batch_msg}), 400

    reg_result, reg_error = register_student_from_token(
        token_str=token,
        student_name=safe_name,
        roll_number=roll_number,
        class_name=class_name,
        division=division,
        institutional_id=institutional_id,
        consent_given=consent_given,
        photo_count=len(validated_items),
    )
    if reg_error:
        return jsonify({"ok": False, "error": reg_error}), 400

    ok_stage, saved_count, stage_msg = save_validated_enrollment_photos(
        reg_result["student_name"],
        validated_items,
        dataset_dir=dataset_dir,
        allow_overwrite=False,
    )
    if not ok_stage:
        update_student_template_status(
            reg_result["teacher_id"],
            reg_result["student_id"],
            registration_status="Pending",
            template_status="Failed",
            registration_error=stage_msg,
            photo_count=0,
        )
        return jsonify({
            "ok": True,
            "registration_status": "Pending",
            "template_status": "Failed",
            "message": f"Your details were saved as Pending, but staging photos failed: {stage_msg}. Please contact your teacher to retry.",
        }), 202

    ok_tmpl, tmpl_count, tmpl_msg = enroll_student_sface_templates(
        reg_result["student_name"],
        validated_items=validated_items,
        dataset_dir=dataset_dir,
        embeddings_path=embeddings_path,
        allow_overwrite=False,
    )
    if ok_tmpl:
        update_student_template_status(
            reg_result["teacher_id"],
            reg_result["student_id"],
            registration_status="Enrolled",
            template_status="Ready",
            registration_error=None,
            photo_count=tmpl_count,
        )
        recognition_manager.reload_templates()
        return jsonify({
            "ok": True,
            "registration_status": "Enrolled",
            "template_status": "Ready",
            "photo_count": tmpl_count,
            "message": f"Registration complete for {reg_result['student_name']}. Your face profile is ready for attendance.",
        }), 201

    update_student_template_status(
        reg_result["teacher_id"],
        reg_result["student_id"],
        registration_status="Pending",
        template_status="Failed",
        registration_error=tmpl_msg,
        photo_count=saved_count,
    )
    return jsonify({
        "ok": True,
        "registration_status": "Pending",
        "template_status": "Failed",
        "message": f"Your details were saved as Pending, but template processing failed: {tmpl_msg}. Please contact your teacher to retry.",
    }), 202


@app.route("/students/<int:student_id>/delete", methods=["POST"])
@login_required
def delete_student_route(student_id):
    if delete_student_for_teacher(g.teacher["id"], student_id):
        flash("Student removed from roster.", "info")
    else:
        flash("Student not found or not authorized.", "error")
    return redirect(url_for("students"))


@app.route("/api/students", methods=["GET", "POST"])
@login_required
def api_students():
    if request.method == "GET":
        return jsonify({"students": list_students_for_teacher(g.teacher["id"])})
    data = request.get_json(silent=True) or request.form
    student_name = (data.get("student_name") or "").strip()
    roll_number = (data.get("roll_number") or "").strip()
    class_name = (data.get("class_name") or g.teacher["class_name"]).strip()
    division = (data.get("division") or g.teacher["division"]).strip()
    if not student_name:
        return jsonify({"error": "Student name is required."}), 400
    try:
        student_id = add_student_for_teacher(
            g.teacher["id"], student_name, roll_number, class_name, division
        )
        return jsonify({"id": student_id}), 201
    except sqlite3.IntegrityError:
        return jsonify({"error": "Student already exists in this class roster."}), 409


@app.route("/api/students/<int:student_id>", methods=["DELETE"])
@login_required
def api_delete_student(student_id):
    if not delete_student_for_teacher(g.teacher["id"], student_id):
        return jsonify({"error": "Student not found or unauthorized."}), 404
    return jsonify({"deleted": True})


# --- Attendance History & API ---

_HISTORY_ALLOWED_PERIODS = ("day", "week", "month", "custom")
_HISTORY_ALLOWED_STATUSES = {
    "",
    "all",
    "present",
    "late",
    "approved",
    "absent",
    "pending",
    "review",
    "needs review",
    "needs_review",
    "review required",
}
_HISTORY_ALLOWED_SORTS = (
    "date_desc",
    "date_asc",
    "student_asc",
    "student_desc",
    "status",
    "subject",
    "entry_time_asc",
    "entry_time_desc",
)
_HISTORY_ALLOWED_PER_PAGE = (10, 25, 50, 100)


def _parse_strict_iso_date(raw_val, label="Date"):
    text = (raw_val or "").strip()
    if len(text) != 10:
        raise ValueError(f"{label} must be a valid YYYY-MM-DD date.")
    try:
        return datetime.strptime(text, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"{label} must be a valid YYYY-MM-DD date.") from exc


def _resolve_history_filters(args, teacher_id, now=None):
    """Parse and validate Attendance History filter params in IST without raising 500."""
    current = ist_now(now)
    today_str = current.strftime("%Y-%m-%d")
    yesterday_str = (current - timedelta(days=1)).strftime("%Y-%m-%d")
    cur_week_mon = current - timedelta(days=current.weekday())
    cur_week_sun = cur_week_mon + timedelta(days=6)
    cur_month_last = calendar.monthrange(current.year, current.month)[1]

    raw_period = (args.get("period") or "").strip().lower()
    raw_date = (args.get("date") or "").strip()
    raw_date_from = (args.get("date_from") or "").strip()
    raw_date_to = (args.get("date_to") or "").strip()
    raw_status = (args.get("status") or "").strip()
    search_q = (args.get("q") or "").strip() or None
    subject = (args.get("subject") or "").strip() or None
    class_name = (args.get("class_name") or "").strip() or None
    division = (args.get("division") or "").strip() or None
    raw_student_id = (args.get("student_id") or "").strip()
    raw_lecture_id = (args.get("lecture_id") or "").strip()
    raw_view = (args.get("view") or "student").strip().lower()
    view_mode = raw_view if raw_view in ("student", "lecture") else "student"
    sort_by = (args.get("sort") or "date_desc").strip().lower()
    if sort_by not in _HISTORY_ALLOWED_SORTS:
        sort_by = "date_desc"

    page = _parse_int(args.get("page")) or 1
    if page < 1:
        page = 1
    per_page = _parse_int(args.get("per_page")) or 25
    if per_page not in _HISTORY_ALLOWED_PER_PAGE:
        per_page = 25

    if raw_period:
        if raw_period not in _HISTORY_ALLOWED_PERIODS:
            return None, "Period must be Single Day, Week, Month, or Custom Range.", 400
        period = raw_period
    elif raw_date_from or raw_date_to:
        period = "custom"
    else:
        period = "day"

    date_val = raw_date or today_str
    date_from = None
    date_to = None

    try:
        if period == "day":
            target_str = raw_date or today_str
            target_dt = _parse_strict_iso_date(target_str, "Date")
            date_val = target_dt.strftime("%Y-%m-%d")
            date_from = date_val
            date_to = date_val
        elif period == "week":
            anchor_raw = raw_date or raw_date_from or today_str
            anchor_dt = _parse_strict_iso_date(anchor_raw, "Date")
            mon = anchor_dt - timedelta(days=anchor_dt.weekday())
            sun = mon + timedelta(days=6)
            date_val = anchor_dt.strftime("%Y-%m-%d")
            date_from = mon.strftime("%Y-%m-%d")
            date_to = sun.strftime("%Y-%m-%d")
        elif period == "month":
            anchor_raw = raw_date or raw_date_from or today_str
            anchor_dt = _parse_strict_iso_date(anchor_raw, "Date")
            last_day = calendar.monthrange(anchor_dt.year, anchor_dt.month)[1]
            date_val = anchor_dt.strftime("%Y-%m-%d")
            date_from = anchor_dt.replace(day=1).strftime("%Y-%m-%d")
            date_to = anchor_dt.replace(day=last_day).strftime("%Y-%m-%d")
        elif period == "custom":
            d_from_dt = _parse_strict_iso_date(raw_date_from, "From date") if raw_date_from else None
            d_to_dt = _parse_strict_iso_date(raw_date_to, "To date") if raw_date_to else None
            if not d_from_dt and not d_to_dt:
                return None, "Please select a 'From' or 'To' date for a custom date range.", 400
            date_from = d_from_dt.strftime("%Y-%m-%d") if d_from_dt else None
            date_to = d_to_dt.strftime("%Y-%m-%d") if d_to_dt else None
            if date_from and date_to and date_to < date_from:
                return None, "'To' date must be on or after 'From' date.", 400
            if raw_date:
                _parse_strict_iso_date(raw_date, "Date")
                date_val = raw_date
            else:
                date_val = date_from or date_to or today_str
    except ValueError as exc:
        return None, str(exc), 400

    status_lower = raw_status.lower()
    if status_lower not in _HISTORY_ALLOWED_STATUSES:
        return None, "Unsupported attendance status filter.", 400
    status_db = normalize_history_status_filter(raw_status)
    status_ui = status_db if status_db else "all"

    lecture_id = None
    if raw_lecture_id:
        lecture_id = _parse_int(raw_lecture_id)
        if lecture_id is None:
            return None, "Invalid lecture selection.", 400
        if not get_lecture_for_teacher(teacher_id, lecture_id, now=current):
            return None, "Selected lecture was not found or is unauthorized.", 404

    student_id = None
    selected_student_name = None
    if raw_student_id:
        student_id = _parse_int(raw_student_id)
        if student_id is None:
            return None, "Invalid student selection.", 400
        stu_obj = get_student_for_teacher(teacher_id, student_id)
        if not stu_obj:
            return None, "Selected student was not found or is unauthorized.", 404
        selected_student_name = stu_obj["student_name"]

    return {
        "period": period,
        "date": date_val,
        "date_from": date_from or "",
        "date_to": date_to or "",
        "date_from_db": date_from,
        "date_to_db": date_to,
        "status": status_ui,
        "status_db": status_db,
        "q": search_q or "",
        "q_db": search_q,
        "subject": subject or "",
        "subject_db": subject,
        "class_name": class_name or "",
        "class_name_db": class_name,
        "division": division or "",
        "division_db": division,
        "student_id": student_id,
        "student_name_db": selected_student_name,
        "view": view_mode,
        "lecture_id": lecture_id,
        "sort": sort_by,
        "page": page,
        "per_page": per_page,
        "today_str": today_str,
        "yesterday_str": yesterday_str,
        "week_start_str": cur_week_mon.strftime("%Y-%m-%d"),
        "week_end_str": cur_week_sun.strftime("%Y-%m-%d"),
        "month_start_str": current.replace(day=1).strftime("%Y-%m-%d"),
        "month_end_str": current.replace(day=cur_month_last).strftime("%Y-%m-%d"),
    }, None, 200


def _build_history_payload(teacher_id, resolved, now=None):
    current = ist_now(now)
    rec_status = recognition_manager.get_status(teacher_id)
    running_lecture_id = rec_status.get("lecture_id") if rec_status.get("status") == "Running" else None

    records = get_teacher_attendance_history(
        teacher_id=teacher_id,
        lecture_id=resolved["lecture_id"],
        date_from=resolved["date_from_db"],
        date_to=resolved["date_to_db"],
        status_filter=resolved["status_db"],
        search=resolved["q_db"],
        subject=resolved["subject_db"],
        sort_by=resolved["sort"],
        now=current,
        running_lecture_id=running_lecture_id,
        class_name=resolved.get("class_name_db"),
        division=resolved.get("division_db"),
        student_name=resolved.get("student_name_db"),
    )
    settings = get_teacher_settings(teacher_id)
    student_wise = build_student_wise_history_rows(
        teacher_id=teacher_id,
        records=records,
        class_name=resolved.get("class_name_db"),
        division=resolved.get("division_db"),
        search=resolved.get("q_db"),
        student_id=resolved.get("student_id"),
        threshold=settings["attendance_shortage_threshold"],
    )
    summary = summarize_attendance_history(records)
    summary["registered_students"] = student_wise["registered_students"]
    summary["unique_students_accounted"] = student_wise["unique_students_accounted"]
    summary["lectures_conducted"] = student_wise["lectures_conducted"]
    summary["lecture_attendance_records"] = summary["total"]

    total_records = len(records)
    per_page = resolved["per_page"]
    total_pages = max(1, (total_records + per_page - 1) // per_page)
    page = min(resolved["page"], total_pages)
    start_idx = (page - 1) * per_page
    paged_records = records[start_idx : start_idx + per_page]
    grouped_days = group_history_records_by_date(paged_records, teacher_id=teacher_id, now=current)

    return {
        "records": records,
        "paged_records": paged_records,
        "grouped_days": grouped_days,
        "student_wise": student_wise,
        "summary": summary,
        "pagination": {
            "page": page,
            "per_page": per_page,
            "total_records": total_records,
            "total_pages": total_pages,
            "start_index": start_idx + 1 if total_records > 0 else 0,
            "end_index": min(start_idx + len(paged_records), total_records),
            "has_prev": page > 1,
            "has_next": page < total_pages,
        },
    }


def _history_export_query_dict(resolved):
    params = {
        "period": resolved["period"],
        "date": resolved["date"],
        "status": resolved["status"],
        "sort": resolved["sort"],
    }
    if resolved["period"] == "custom":
        if resolved["date_from"]:
            params["date_from"] = resolved["date_from"]
        if resolved["date_to"]:
            params["date_to"] = resolved["date_to"]
    if resolved["q"]:
        params["q"] = resolved["q"]
    if resolved["subject"]:
        params["subject"] = resolved["subject"]
    if resolved["lecture_id"] is not None:
        params["lecture_id"] = resolved["lecture_id"]
    if resolved.get("class_name"):
        params["class_name"] = resolved["class_name"]
    if resolved.get("division"):
        params["division"] = resolved["division"]
    if resolved.get("student_id") is not None:
        params["student_id"] = resolved["student_id"]
    return params


def _build_history_export_spec(teacher_id, resolved, now=None):
    current = ist_now(now)
    payload = _build_history_payload(teacher_id, resolved, now=current)
    records = payload["records"]
    summary = payload["summary"]

    period_labels = {
        "day": "Single Day",
        "week": "Week",
        "month": "Month",
        "custom": "Custom Range",
    }
    range_str = f"{resolved['date_from'] or 'Start'} to {resolved['date_to'] or 'Latest'}"
    if resolved["date_from"] and resolved["date_from"] == resolved["date_to"]:
        range_str = resolved["date_from"]

    filter_parts = [
        f"Period: {period_labels.get(resolved['period'], resolved['period'])}",
        f"Date: {range_str}",
        f"Status: {'All' if resolved['status'] == 'all' else resolved['status']}",
    ]
    if resolved["subject"]:
        filter_parts.append(f"Subject: {resolved['subject']}")
    if resolved["lecture_id"] is not None:
        lec = get_lecture_for_teacher(teacher_id, resolved["lecture_id"], now=current)
        if lec:
            filter_parts.append(f"Lecture: {lec['subject']} ({format_time_12h(lec['start_time'])}-{format_time_12h(lec['end_time'])})")
    if resolved["q"]:
        filter_parts.append(f"Search: {resolved['q']}")

    gen_str = current.strftime("%Y-%m-%d %I:%M %p IST")
    return {
        "title": "Attendance History Export",
        "subtitle_lines": [
            f"Teacher: {g.teacher['full_name']} ({g.teacher['class_name']} {g.teacher['division']})   |   Generated: {gen_str}",
            "   |   ".join(filter_parts),
        ],
        "summary_items": [
            ("Records", summary["total"]),
            ("Attended", summary["attended"]),
            ("Present", summary["present"]),
            ("Late", summary["late"]),
            ("Approved", summary["approved"]),
            ("Absent", summary["absent"]),
            ("Pending", summary["pending"]),
            ("Review", summary["needs_review"]),
            ("Rate", f"{summary['attendance_rate']}%" if summary["attendance_rate"] is not None else "-"),
        ],
        "columns": [
            ("Date", 1.0),
            ("Subject", 1.5),
            ("Timing", 1.0),
            ("Class / Div", 1.3),
            ("Lecture Status", 1.0),
            ("Student Name", 1.6),
            ("Roll No", 0.8),
            ("Entry Time", 0.9),
            ("Last Seen", 0.9),
            ("Status", 1.0),
            ("Source", 1.0),
        ],
        "rows": [
            [
                r["attendance_date"],
                r["subject"],
                f"{format_time_12h(r['start_time'])}-{format_time_12h(r['end_time'])}",
                f"{r['class_name']} ({r['division']})",
                r.get("lecture_status") or "",
                r["student_name"],
                r["roll_number"] or "",
                format_time_12h(r["entry_time"]) if r["entry_time"] else "",
                format_time_12h(r["last_seen_time"]) if r["last_seen_time"] else "",
                "Review Required" if r["status"] == "Needs Review" else r["status"],
                r.get("source") or "",
            ]
            for r in records
        ],
    }


@app.route("/history")
@login_required
def history():
    current = ist_now()
    teacher_lectures = list_lectures_for_teacher(g.teacher["id"], now=current)
    students_list = list_students_for_teacher(g.teacher["id"])
    class_divisions = list_teacher_class_divisions(g.teacher["id"])
    subjects_set = {l["subject"] for l in teacher_lectures if l.get("subject")}
    if g.teacher.get("subject"):
        subjects_set.add(g.teacher["subject"])
    subjects_list = sorted(subjects_set, key=str.lower)

    resolved, validation_err, err_code = _resolve_history_filters(request.args, g.teacher["id"], now=current)
    if validation_err:
        flash(validation_err, "error")
        today_str = current.strftime("%Y-%m-%d")
        yesterday_str = (current - timedelta(days=1)).strftime("%Y-%m-%d")
        cur_week_mon = current - timedelta(days=current.weekday())
        cur_week_sun = cur_week_mon + timedelta(days=6)
        cur_month_last = calendar.monthrange(current.year, current.month)[1]
        fallback_filters = {
            "period": (request.args.get("period") or "day").strip().lower(),
            "date": (request.args.get("date") or today_str).strip(),
            "date_from": (request.args.get("date_from") or "").strip(),
            "date_to": (request.args.get("date_to") or "").strip(),
            "status": (request.args.get("status") or "all").strip(),
            "q": (request.args.get("q") or "").strip(),
            "subject": (request.args.get("subject") or "").strip(),
            "lecture_id": _parse_int(request.args.get("lecture_id")),
            "sort": (request.args.get("sort") or "date_desc").strip().lower(),
            "per_page": 25,
            "today_str": today_str,
            "yesterday_str": yesterday_str,
            "week_start_str": cur_week_mon.strftime("%Y-%m-%d"),
            "week_end_str": cur_week_sun.strftime("%Y-%m-%d"),
            "month_start_str": current.replace(day=1).strftime("%Y-%m-%d"),
            "month_end_str": current.replace(day=cur_month_last).strftime("%Y-%m-%d"),
        }
        return render_template(
            "history.html",
            active_page="history",
            lectures=teacher_lectures,
            students_list=students_list,
            class_divisions=class_divisions,
            subjects_list=subjects_list,
            records=[],
            grouped_days=[],
            student_wise={"rows": [], "registered_students": len(students_list), "unique_students_accounted": 0, "lectures_conducted": 0},
            summary=summarize_attendance_history([]),
            pagination={
                "page": 1,
                "per_page": 25,
                "total_records": 0,
                "total_pages": 1,
                "start_index": 0,
                "end_index": 0,
                "has_prev": False,
                "has_next": False,
            },
            filters=fallback_filters,
            export_params={},
            validation_error=validation_err,
        ), err_code

    payload = _build_history_payload(g.teacher["id"], resolved, now=current)
    return render_template(
        "history.html",
        active_page="history",
        lectures=teacher_lectures,
        students_list=students_list,
        class_divisions=class_divisions,
        subjects_list=subjects_list,
        records=payload["paged_records"],
        grouped_days=payload["grouped_days"],
        student_wise=payload["student_wise"],
        summary=payload["summary"],
        pagination=payload["pagination"],
        filters=resolved,
        export_params=_history_export_query_dict(resolved),
        validation_error=None,
    )


@app.route("/api/history")
@login_required
def api_history():
    current = ist_now()
    resolved, validation_err, err_code = _resolve_history_filters(request.args, g.teacher["id"], now=current)
    if validation_err:
        return jsonify({"ok": False, "error": validation_err}), err_code
    payload = _build_history_payload(g.teacher["id"], resolved, now=current)
    return jsonify({
        "ok": True,
        "filters": {
            "period": resolved["period"],
            "date": resolved["date"],
            "date_from": resolved["date_from"],
            "date_to": resolved["date_to"],
            "status": resolved["status"],
            "q": resolved["q"],
            "subject": resolved["subject"],
            "lecture_id": resolved["lecture_id"],
            "sort": resolved["sort"],
            "page": payload["pagination"]["page"],
            "per_page": payload["pagination"]["per_page"],
        },
        "export_params": _history_export_query_dict(resolved),
        "summary": payload["summary"],
        "student_wise": payload["student_wise"],
        "grouped_days": payload["grouped_days"],
        "records": payload["paged_records"],
        "pagination": payload["pagination"],
    })


@app.route("/api/lectures/<int:lecture_id>/detail")
@login_required
def api_lecture_detail(lecture_id):
    rec_status = recognition_manager.get_status(g.teacher["id"], lecture_id)
    running_id = rec_status.get("lecture_id") if rec_status.get("status") == "Running" else None
    view = get_lecture_attendance_view(
        g.teacher["id"],
        lecture_id,
        running_lecture_id=running_id,
    )
    if not view:
        return jsonify({"ok": False, "error": "Lecture not found or unauthorized."}), 404
    return jsonify({"ok": True, "lecture": view["lecture"], "summary": view["summary"], "records": view["records"]})


@app.route("/history/export.csv")
@login_required
def export_history_csv():
    current = ist_now()
    resolved, validation_err, err_code = _resolve_history_filters(request.args, g.teacher["id"], now=current)
    if validation_err:
        return Response(validation_err, status=err_code, mimetype="text/plain; charset=utf-8")

    spec = _build_history_export_spec(g.teacher["id"], resolved, now=current)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([_sanitize_csv_cell(spec["title"])])
    for sub in spec["subtitle_lines"]:
        writer.writerow([_sanitize_csv_cell(sub)])
    writer.writerow([_sanitize_csv_cell(f"{k}: {v}") for k, v in spec["summary_items"]])
    writer.writerow([])
    writer.writerow([_sanitize_csv_cell(col[0]) for col in spec["columns"]])
    for row in spec["rows"]:
        writer.writerow([_sanitize_csv_cell(cell) for cell in row])

    filename = f"facetrack_history_{resolved['period']}_{current.strftime('%Y%m%d_%H%M%S')}.csv"
    csv_bytes = ("\ufeff" + output.getvalue()).encode("utf-8")
    return Response(
        csv_bytes,
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@app.route("/history/export.pdf")
@login_required
def export_history_pdf():
    current = ist_now()
    resolved, validation_err, err_code = _resolve_history_filters(request.args, g.teacher["id"], now=current)
    if validation_err:
        return Response(validation_err, status=err_code, mimetype="text/plain; charset=utf-8")

    spec = _build_history_export_spec(g.teacher["id"], resolved, now=current)
    pdf_bytes = build_report_pdf(
        title=spec["title"],
        subtitle_lines=spec["subtitle_lines"],
        summary_items=spec["summary_items"],
        columns=spec["columns"],
        rows=spec["rows"],
        landscape=True,
    )
    filename = f"facetrack_history_{resolved['period']}_{current.strftime('%Y%m%d_%H%M%S')}.pdf"
    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@app.route("/api/attendance")
@login_required
def get_attendance():
    has_advanced_params = any(
        k in request.args for k in ("period", "date", "date_from", "date_to", "status", "q", "subject", "lecture_id")
    )
    if not has_advanced_params:
        rows = get_teacher_attendance_history(teacher_id=g.teacher["id"])
        return jsonify(rows)

    current = ist_now()
    # Preserve backwards-compatible behavior when only q/status/subject/lecture_id are given without dates
    if not any(k in request.args for k in ("period", "date", "date_from", "date_to")):
        lecture_id = _parse_int(request.args.get("lecture_id"))
        if (request.args.get("lecture_id") or "").strip() and lecture_id is None:
            return jsonify({"error": "Invalid lecture selection."}), 400
        if lecture_id is not None and not get_lecture_for_teacher(g.teacher["id"], lecture_id, now=current):
            return jsonify({"error": "Lecture not found or unauthorized."}), 404
        raw_status = (request.args.get("status") or "").strip()
        if raw_status.lower() not in _HISTORY_ALLOWED_STATUSES:
            return jsonify({"error": "Unsupported attendance status filter."}), 400
        rows = get_teacher_attendance_history(
            teacher_id=g.teacher["id"],
            lecture_id=lecture_id,
            status_filter=normalize_history_status_filter(raw_status),
            search=(request.args.get("q") or "").strip() or None,
            subject=(request.args.get("subject") or "").strip() or None,
            now=current,
        )
        return jsonify(rows)

    resolved, validation_err, err_code = _resolve_history_filters(request.args, g.teacher["id"], now=current)
    if validation_err:
        return jsonify({"error": validation_err}), err_code

    rows = get_teacher_attendance_history(
        teacher_id=g.teacher["id"],
        lecture_id=resolved["lecture_id"],
        date_from=resolved["date_from_db"],
        date_to=resolved["date_to_db"],
        status_filter=resolved["status_db"],
        search=resolved["q_db"],
        subject=resolved["subject_db"],
        sort_by=resolved["sort"],
        now=current,
    )
    return jsonify(rows)


# --- Permission & Review ---

@app.route("/reviews", methods=["GET", "POST"])
@login_required
def reviews():
    today_str = ist_now().strftime("%Y-%m-%d")
    requested_lecture_id = _parse_int(request.args.get("lecture_id"))
    open_panel = request.args.get("add") == "1" or (requested_lecture_id is not None)
    form_data = {
        "student_name": "",
        "roll_number": "",
        "lecture_id": str(requested_lecture_id) if requested_lecture_id is not None else "",
        "attendance_date": today_str,
        "request_type": "camera_miss",
        "requested_status": "Present",
        "reason": "",
    }

    if request.method == "POST":
        student_name = (request.form.get("student_name") or "").strip()
        roll_number = (request.form.get("roll_number") or "").strip()
        raw_lecture_id = (request.form.get("lecture_id") or "").strip()
        lecture_id = _parse_int(raw_lecture_id)
        attendance_date = (request.form.get("attendance_date") or "").strip()
        session_name = (request.form.get("session_name") or "").strip()
        request_type = (request.form.get("request_type") or "camera_miss").strip()
        requested_status = (request.form.get("requested_status") or "Present").strip()
        reason = (request.form.get("reason") or "").strip()

        if requested_status not in ("Present", "Excused"):
            requested_status = "Present"

        form_data = {
            "student_name": student_name,
            "roll_number": roll_number,
            "lecture_id": raw_lecture_id,
            "attendance_date": attendance_date,
            "request_type": request_type,
            "requested_status": requested_status,
            "reason": reason,
        }

        date_valid = True
        if attendance_date:
            try:
                datetime.strptime(attendance_date, "%Y-%m-%d")
            except ValueError:
                date_valid = False

        if raw_lecture_id and lecture_id is None:
            flash("Invalid lecture selection.", "error")
            open_panel = True
        elif not student_name or not reason or (not attendance_date and lecture_id is None):
            flash("Student name, date (or lecture), and reason are required.", "error")
            open_panel = True
        elif not date_valid:
            flash("Please enter a valid attendance date (YYYY-MM-DD).", "error")
            open_panel = True
        elif lecture_id is not None and not get_lecture_for_teacher(g.teacher["id"], lecture_id):
            flash("Selected lecture was not found or is unauthorized.", "error")
            open_panel = True
        else:
            dup = find_duplicate_review_request(
                teacher_id=g.teacher["id"],
                student_name=student_name,
                attendance_date=attendance_date,
                request_type=request_type,
                lecture_id=lecture_id,
            )
            if dup:
                flash(
                    f"A pending review request for {student_name} in this lecture/date already exists.",
                    "warning",
                )
                open_panel = True
            else:
                review_id = create_review_request(
                    teacher_id=g.teacher["id"],
                    student_name=student_name,
                    attendance_date=attendance_date,
                    request_type=request_type,
                    requested_status=requested_status,
                    reason=reason,
                    lecture_id=lecture_id,
                    roll_number=roll_number,
                    session_name=session_name,
                )
                if review_id is None:
                    flash("Selected lecture was not found or is unauthorized.", "error")
                    open_panel = True
                else:
                    flash("Exception request logged for review.", "success")
                    return redirect(url_for("reviews"))

    status_filter = (request.args.get("status") or "All").strip()
    teacher_reviews = list_reviews_for_teacher(
        g.teacher["id"],
        status_filter=None if status_filter == "All" else status_filter,
    )
    teacher_lectures = list_lectures_for_teacher(g.teacher["id"])
    roster = list_students_for_teacher(g.teacher["id"])

    return render_template(
        "reviews.html",
        active_page="reviews",
        reviews=teacher_reviews,
        lectures=teacher_lectures,
        roster=roster,
        status_filter=status_filter,
        today_str=today_str,
        open_panel=open_panel,
        form_data=form_data,
    )


@app.route("/reviews/<int:review_id>/decision", methods=["POST"])
@login_required
def review_decision_route(review_id):
    decision = (request.form.get("decision") or "").strip()
    teacher_note = (request.form.get("teacher_note") or "").strip()
    if decision not in ("Approved", "Rejected"):
        flash("Invalid review decision.", "error")
        return redirect(url_for("reviews"))

    if decide_review_for_teacher(g.teacher["id"], review_id, decision, teacher_note):
        flash(f"Request marked as {decision}.", "success" if decision == "Approved" else "info")
    else:
        flash("Review item not found or unauthorized.", "error")
    return redirect(url_for("reviews"))


@app.route("/api/reviews", methods=["GET", "POST"])
@login_required
def api_reviews():
    if request.method == "GET":
        status_filter = request.args.get("status")
        return jsonify({"reviews": list_reviews_for_teacher(g.teacher["id"], status_filter)})

    data = request.get_json(silent=True) or request.form
    student_name = (data.get("student_name") or "").strip()
    attendance_date = (data.get("attendance_date") or "").strip()
    lecture_id = _parse_int(data.get("lecture_id"))
    request_type = (data.get("request_type") or "camera_miss").strip()
    requested_status = (data.get("requested_status") or "Present").strip()
    if requested_status not in ("Present", "Excused"):
        requested_status = "Present"
    reason = (data.get("reason") or "").strip()
    if not student_name or not reason or (not attendance_date and lecture_id is None):
        return jsonify({"error": "Student name, date (or lecture), and reason are required."}), 400
    if attendance_date:
        try:
            datetime.strptime(attendance_date, "%Y-%m-%d")
        except ValueError:
            return jsonify({"error": "Invalid attendance date format (expected YYYY-MM-DD)."}), 400
    if lecture_id is not None and not get_lecture_for_teacher(g.teacher["id"], lecture_id):
        return jsonify({"error": "Lecture not found or unauthorized."}), 404

    dup = find_duplicate_review_request(
        teacher_id=g.teacher["id"],
        student_name=student_name,
        attendance_date=attendance_date,
        request_type=request_type,
        lecture_id=lecture_id,
    )
    if dup:
        return jsonify({"error": "A pending review request for this student and lecture/date already exists."}), 409

    review_id = create_review_request(
        teacher_id=g.teacher["id"],
        student_name=student_name,
        attendance_date=attendance_date,
        request_type=request_type,
        requested_status=requested_status,
        reason=reason,
        lecture_id=lecture_id,
        roll_number=(data.get("roll_number") or "").strip(),
        session_name=(data.get("session_name") or "").strip(),
    )
    if review_id is None:
        return jsonify({"error": "Lecture not found or unauthorized."}), 404
    return jsonify({"id": review_id}), 201


@app.route("/api/reviews/<int:review_id>/decision", methods=["POST"])
@login_required
def api_review_decision(review_id):
    data = request.get_json(silent=True) or request.form
    decision = (data.get("decision") or "").strip()
    teacher_note = (data.get("teacher_note") or "").strip()
    if decision not in ("Approved", "Rejected"):
        return jsonify({"error": "Decision must be Approved or Rejected."}), 400
    if not decide_review_for_teacher(g.teacher["id"], review_id, decision, teacher_note):
        return jsonify({"error": "Review item not found or unauthorized."}), 404
    return jsonify({"id": review_id, "review_status": decision})


# --- Reports & CSV/PDF Export ---

def _build_report_data(teacher_id, lecture_id=None, date_from=None, date_to=None):
    records = get_teacher_attendance_history(
        teacher_id=teacher_id,
        lecture_id=lecture_id,
        date_from=date_from,
        date_to=date_to,
    )
    total_rows = len(records)
    present_rows = sum(1 for r in records if r["status"] in ("Present", "Late", "Approved"))
    on_time_rows = sum(1 for r in records if r["status"] == "Present")
    late_rows = sum(1 for r in records if r["status"] == "Late")
    approved_rows = sum(1 for r in records if r["status"] == "Approved")
    absent_rows = sum(1 for r in records if r["status"] == "Absent")
    needs_review_rows = sum(1 for r in records if r["status"] == "Needs Review")

    attendance_rate = None
    if total_rows > 0:
        attendance_rate = round((present_rows / total_rows) * 100, 1)

    return {
        "records": records,
        "stats": {
            "total_records": total_rows,
            "present": present_rows,
            "on_time": on_time_rows,
            "late": late_rows,
            "approved": approved_rows,
            "absent": absent_rows,
            "needs_review": needs_review_rows,
            "attendance_rate": attendance_rate,
        },
    }


def _validate_report_params(params, report_type):
    """Validate report/export query parameters cleanly and return (cleaned, error_message)."""
    now_ist = ist_now()
    date_from = (params.get("date_from") or "").strip() or None
    date_to = (params.get("date_to") or "").strip() or None
    week_start = (params.get("week_start") or "").strip() or None

    for val, label in ((date_from, "From date"), (date_to, "To date"), (week_start, "Week start date")):
        if val:
            try:
                datetime.strptime(val, "%Y-%m-%d")
            except ValueError:
                return None, f"{label} must be a valid YYYY-MM-DD date."

    if date_from and date_to and date_to < date_from:
        return None, "'To' date must be on or after 'From' date."

    raw_year = (params.get("year") or "").strip()
    if raw_year:
        year = _parse_int(raw_year)
        if year is None or year < 2000 or year > 2100:
            return None, "Year must be a valid integer between 2000 and 2100."
    else:
        year = now_ist.year

    raw_month = (params.get("month") or "").strip()
    if raw_month:
        month = _parse_int(raw_month)
        if month is None or month < 1 or month > 12:
            return None, "Month must be a valid integer between 1 and 12."
    else:
        month = now_ist.month

    return {
        "date_from": date_from,
        "date_to": date_to,
        "week_start": week_start,
        "year": year,
        "month": month,
    }, None


def _collect_report_export_rows(teacher_id, report_type, params, validated=None):
    """Build export metadata, column specs, and rows matching the displayed report filters."""
    if validated is None:
        validated, err = _validate_report_params(params, report_type)
        if err:
            raise ValueError(err)

    date_from = validated["date_from"]
    date_to = validated["date_to"]
    class_name = (params.get("class_name") or "").strip() or None
    division = (params.get("division") or "").strip() or None
    subject = (params.get("subject") or "").strip() or None
    week_start = validated["week_start"]
    year = validated["year"]
    month = validated["month"]
    student_id = _parse_int(params.get("student_id"))
    search_q = (params.get("q") or "").strip() or None
    lecture_id = _parse_int(params.get("lecture_id"))

    active_sem = get_active_semester_for_teacher(teacher_id, class_name=class_name, division=division)
    sem_label = f"{active_sem['name']} ({active_sem['start_date']} to {active_sem['end_date']})" if active_sem else f"{g.teacher['class_name']} ({g.teacher['division']})"
    gen_str = ist_now().strftime("%Y-%m-%d %I:%M %p IST")

    if report_type == "weekly":
        rep = get_weekly_report(
            teacher_id,
            week_start=week_start,
            date_from=date_from,
            date_to=date_to,
            class_name=class_name,
            division=division,
            subject=subject,
        )
        st = rep["stats"]
        return {
            "title": "Weekly Attendance Report",
            "subtitle_lines": [
                f"Class / Semester: {sem_label}",
                f"Date Range: {rep['date_from']} to {rep['date_to']}   |   Generated: {gen_str}",
            ],
            "summary_items": [
                ("Conducted", st["conducted_lectures"]),
                ("Cancelled", st["cancelled_lectures"]),
                ("Missed/Failed", st["missed_lectures"] + st["failed_lectures"]),
                ("Holidays/Off", st["holiday_days"] + st["weekly_off_days"]),
                ("Present", st["present"]),
                ("Absent", st["absent"]),
                ("Rate", f"{st['attendance_rate']}%" if st["attendance_rate"] is not None else "-"),
            ],
            "columns": [
                ("Student Name", 2.2),
                ("Roll No", 0.9),
                ("Class", 1.8),
                ("Div", 0.6),
                ("Eligible", 0.8),
                ("Present", 0.8),
                ("Absent", 0.8),
                ("Review", 0.8),
                ("Rate %", 0.9),
            ],
            "rows": [
                [
                    s["student_name"],
                    s["roll_number"] or "",
                    s["class_name"],
                    s["division"],
                    s["eligible_lectures"],
                    s["present"],
                    s["absent"],
                    s["needs_review"],
                    f"{s['percentage']}%" if s["percentage"] is not None else "-",
                ]
                for s in rep["student_summary"]
            ],
        }

    if report_type == "monthly":
        rep = get_monthly_report(
            teacher_id,
            year=year,
            month=month,
            class_name=class_name,
            division=division,
            subject=subject,
        )
        st = rep["stats"]
        return {
            "title": f"Monthly Attendance Report ({rep['month_label']})",
            "subtitle_lines": [
                f"Class / Semester: {sem_label}",
                f"Date Range: {rep['date_from']} to {rep['date_to']}   |   Generated: {gen_str}",
            ],
            "summary_items": [
                ("Conducted", st["conducted_lectures"]),
                ("Cancelled", st["cancelled_lectures"]),
                ("Missed/Failed", st["missed_lectures"] + st["failed_lectures"]),
                ("Holidays/Off", st["holiday_days"] + st["weekly_off_days"]),
                ("Present", st["present"]),
                ("Absent", st["absent"]),
                ("Rate", f"{st['attendance_rate']}%" if st["attendance_rate"] is not None else "-"),
            ],
            "columns": [
                ("Date", 1.1),
                ("Day", 1.0),
                ("Day Status", 1.3),
                ("Conducted", 0.9),
                ("Cancelled", 0.9),
                ("Present", 0.8),
                ("Absent", 0.8),
                ("Review", 0.8),
                ("Rate %", 0.9),
            ],
            "rows": [
                [
                    d["date"],
                    d["weekday"][:3],
                    f"{d['day_status']} ({d['off_reason']})" if d["off_reason"] else d["day_status"],
                    d["conducted"],
                    d["cancelled"],
                    d["present"],
                    d["absent"],
                    d["needs_review"],
                    f"{d['rate']}%" if d["rate"] is not None else "-",
                ]
                for d in rep["daily_summary"]
            ],
        }

    if report_type == "student":
        rep = get_student_wise_report(
            teacher_id,
            student_id=student_id,
            search=search_q,
            date_from=date_from,
            date_to=date_to,
            class_name=class_name,
            division=division,
        )
        sel = rep.get("selected_student")
        if sel and (student_id or search_q):
            stu = sel["student"]
            return {
                "title": f"Student Attendance Report - {stu['student_name']}",
                "subtitle_lines": [
                    f"Class / Semester: {stu['class_name']} ({stu['division']}) | Roll: {stu.get('roll_number') or '-'} | Threshold: {rep['threshold']}%",
                    f"Range: {date_from or 'All'} to {date_to or 'All'}   |   Generated: {gen_str}",
                ],
                "summary_items": [
                    ("Eligible Lectures", sel["eligible_lectures"]),
                    ("Attended", sel["attended"]),
                    ("Absent", sel["absent"]),
                    ("Review", sel["needs_review"]),
                    ("Percentage", f"{sel['percentage']}%" if sel["percentage"] is not None else "-"),
                ],
                "columns": [
                    ("Date", 1.1),
                    ("Time", 1.1),
                    ("Subject", 2.0),
                    ("Type", 0.9),
                    ("Lecture Status", 1.2),
                    ("Attendance", 1.2),
                    ("Entry Time", 1.0),
                    ("Source", 0.9),
                ],
                "rows": [
                    [
                        r["lecture_date"],
                        f"{format_time_12h(r['start_time'])}-{format_time_12h(r['end_time'])}",
                        r["subject"],
                        r["lecture_type"],
                        r["lecture_status"],
                        r["attendance_status"],
                        format_time_12h(r["entry_time"]) if r["entry_time"] else "",
                        r["source"],
                    ]
                    for r in sel["records"]
                ],
            }
        return {
            "title": "Student-Wise Attendance Summary",
            "subtitle_lines": [
                f"Class / Semester: {sem_label} | Shortage Threshold: {rep['threshold']}%",
                f"Range: {date_from or 'All'} to {date_to or 'All'}   |   Generated: {gen_str}",
            ],
            "summary_items": [
                ("Total Students", len(rep["students"])),
                ("Below Threshold", rep["shortage_count"]),
            ],
            "columns": [
                ("Student Name", 2.2),
                ("Roll No", 1.0),
                ("Class", 1.8),
                ("Div", 0.6),
                ("Eligible", 0.9),
                ("Attended", 0.9),
                ("Absent", 0.8),
                ("Percentage", 1.0),
                ("Standing", 1.1),
            ],
            "rows": [
                [
                    s["student"]["student_name"],
                    s["student"].get("roll_number") or "",
                    s["student"]["class_name"],
                    s["student"]["division"],
                    s["eligible_lectures"],
                    s["attended"],
                    s["absent"],
                    f"{s['percentage']}%" if s["percentage"] is not None else "-",
                    "Shortage" if s["is_shortage"] else "Regular",
                ]
                for s in rep["students"]
            ],
        }

    if report_type == "subject":
        rep = get_subject_wise_report(
            teacher_id,
            subject=subject,
            date_from=date_from,
            date_to=date_to,
            class_name=class_name,
            division=division,
        )
        st = rep["stats"]
        return {
            "title": f"Subject-Wise Attendance Report{(' - ' + subject) if subject else ''}",
            "subtitle_lines": [
                f"Class / Semester: {sem_label}",
                f"Date Range: {rep['date_from']} to {rep['date_to']}   |   Generated: {gen_str}",
            ],
            "summary_items": [
                ("Conducted", st["conducted_lectures"]),
                ("Cancelled", st["cancelled_lectures"]),
                ("Missed/Failed", st["missed_lectures"] + st["failed_lectures"]),
                ("Present", st["present"]),
                ("Absent", st["absent"]),
                ("Rate", f"{st['attendance_rate']}%" if st["attendance_rate"] is not None else "-"),
            ],
            "columns": [
                ("Subject", 2.1),
                ("Class", 1.7),
                ("Div", 0.6),
                ("Scheduled", 0.9),
                ("Conducted", 0.9),
                ("Cancelled", 0.9),
                ("Missed/Fail", 0.9),
                ("Present", 0.8),
                ("Absent", 0.8),
                ("Rate %", 0.9),
            ],
            "rows": [
                [
                    s["subject"],
                    s["class_name"],
                    s["division"],
                    s["scheduled"],
                    s["conducted"],
                    s["cancelled"],
                    s["missed"] + s["failed"],
                    s["present"],
                    s["absent"],
                    f"{s['percentage']}%" if s["percentage"] is not None else "-",
                ]
                for s in rep["subject_summary"]
            ],
        }

    # Default / legacy 'records' raw log export
    if lecture_id is not None and not get_lecture_for_teacher(teacher_id, lecture_id):
        abort(403)
    report_data = _build_report_data(
        teacher_id=teacher_id,
        lecture_id=lecture_id,
        date_from=date_from,
        date_to=date_to,
    )
    st = report_data["stats"]
    return {
        "title": "Detailed Attendance Log",
        "subtitle_lines": [
            f"Class / Semester: {sem_label}",
            f"Date Range: {date_from or 'All'} to {date_to or 'All'}   |   Generated: {gen_str}",
        ],
        "summary_items": [
            ("Records", st["total_records"]),
            ("Present/Approved", st["present"]),
            ("Absent", st["absent"]),
            ("Needs Review", st["needs_review"]),
            ("Rate", f"{st['attendance_rate']}%" if st["attendance_rate"] is not None else "-"),
        ],
        "columns": [
            ("Student Name", 1.8),
            ("Roll Number", 0.9),
            ("Class", 1.5),
            ("Division", 0.6),
            ("Subject", 1.5),
            ("Date", 1.0),
            ("Session", 1.8),
            ("Entry Time", 0.9),
            ("Last-Seen Time", 0.9),
            ("Status", 1.0),
            ("Source", 0.8),
        ],
        "rows": [
            [
                r["student_name"],
                r["roll_number"] or "",
                r["class_name"],
                r["division"],
                r["subject"],
                r["attendance_date"],
                r["session_name"],
                format_time_12h(r["entry_time"]) if r["entry_time"] else "",
                format_time_12h(r["last_seen_time"]) if r["last_seen_time"] else "",
                r["status"],
                r["source"],
            ]
            for r in report_data["records"]
        ],
    }


@app.route("/reports")
@login_required
def reports():
    report_type = (request.args.get("report_type") or "weekly").strip().lower()
    if report_type not in ("weekly", "monthly", "student", "subject", "records"):
        report_type = "weekly"

    lecture_id = _parse_int(request.args.get("lecture_id"))
    class_name = (request.args.get("class_name") or "").strip() or None
    division = (request.args.get("division") or "").strip() or None
    subject = (request.args.get("subject") or "").strip() or None
    student_id = _parse_int(request.args.get("student_id"))
    search_q = (request.args.get("q") or "").strip() or None

    now_ist = ist_now()
    validated, validation_err = _validate_report_params(request.args, report_type)
    status_code = 200
    if validation_err:
        flash(validation_err, "error")
        status_code = 400
        date_from = None
        date_to = None
        week_start = None
        year = now_ist.year
        month = now_ist.month
    else:
        date_from = validated["date_from"]
        date_to = validated["date_to"]
        week_start = validated["week_start"]
        year = validated["year"]
        month = validated["month"]

    if lecture_id is not None and not get_lecture_for_teacher(g.teacher["id"], lecture_id):
        flash("Selected lecture was not found or is unauthorized.", "error")
        lecture_id = None

    teacher_lectures = list_lectures_for_teacher(g.teacher["id"])
    class_divisions = list_teacher_class_divisions(g.teacher["id"])
    subjects_list = sorted({l["subject"] for l in teacher_lectures if l.get("subject")}, key=str.lower)

    weekly_data = None
    monthly_data = None
    student_data = None
    subject_data = None
    raw_data = None

    try:
        if report_type == "weekly":
            weekly_data = get_weekly_report(
                g.teacher["id"],
                week_start=week_start,
                date_from=date_from,
                date_to=date_to,
                class_name=class_name,
                division=division,
                subject=subject,
            )
        elif report_type == "monthly":
            monthly_data = get_monthly_report(
                g.teacher["id"],
                year=year,
                month=month,
                class_name=class_name,
                division=division,
                subject=subject,
            )
        elif report_type == "student":
            student_data = get_student_wise_report(
                g.teacher["id"],
                student_id=student_id,
                search=search_q,
                date_from=date_from,
                date_to=date_to,
                class_name=class_name,
                division=division,
            )
        elif report_type == "subject":
            subject_data = get_subject_wise_report(
                g.teacher["id"],
                subject=subject,
                date_from=date_from,
                date_to=date_to,
                class_name=class_name,
                division=division,
            )
        else:
            raw_data = _build_report_data(
                teacher_id=g.teacher["id"],
                lecture_id=lecture_id,
                date_from=date_from,
                date_to=date_to,
            )
    except ValueError as exc:
        flash(str(exc), "error")
        status_code = 400
        if report_type == "monthly":
            year, month = now_ist.year, now_ist.month
            monthly_data = get_monthly_report(g.teacher["id"], year=year, month=month)
        elif report_type == "weekly":
            weekly_data = get_weekly_report(g.teacher["id"])

    return render_template(
        "reports.html",
        active_page="reports",
        report_type=report_type,
        lectures=teacher_lectures,
        class_divisions=class_divisions,
        subjects_list=subjects_list,
        weekly_data=weekly_data,
        monthly_data=monthly_data,
        student_data=student_data,
        subject_data=subject_data,
        records=raw_data["records"] if raw_data else [],
        stats=raw_data["stats"] if raw_data else {},
        filters={
            "report_type": report_type,
            "lecture_id": lecture_id,
            "date_from": date_from or "",
            "date_to": date_to or "",
            "class_name": class_name or "",
            "division": division or "",
            "subject": subject or "",
            "week_start": week_start or "",
            "year": year,
            "month": month,
            "student_id": student_id or "",
            "q": search_q or "",
        },
    ), status_code


@app.route("/analytics")
@login_required
def analytics_page():
    raw_df = (request.args.get("date_from") or "").strip() or None
    raw_dt = (request.args.get("date_to") or "").strip() or None
    raw_subject = (request.args.get("subject") or "").strip() or None

    resolved, validation_err, err_code = _resolve_analytics_request_params(
        request.args,
        g.teacher["id"],
    )
    running_lid = _get_running_lecture_id_for_teacher(g.teacher["id"])
    status_code = 200
    analytics_data = None
    student_analytics_data = None

    if validation_err:
        flash(validation_err, "error")
        status_code = err_code if err_code in (400, 404) else 400
    else:
        try:
            analytics_data = get_attendance_analytics_data(
                g.teacher["id"],
                date_from=resolved["date_from"],
                date_to=resolved["date_to"],
                class_name=resolved["class_name"],
                division=resolved["division"],
                subject=resolved["subject"],
                lecture_id=resolved["lecture_id"],
                running_lecture_id=running_lid,
            )
            if resolved["student_id"] is not None:
                student_analytics_data = get_attendance_analytics_data(
                    g.teacher["id"],
                    date_from=resolved["date_from"],
                    date_to=resolved["date_to"],
                    class_name=resolved["class_name"],
                    division=resolved["division"],
                    subject=resolved["subject"],
                    student_id=resolved["student_id"],
                    lecture_id=resolved["lecture_id"],
                    running_lecture_id=running_lid,
                )
                if student_analytics_data is None:
                    flash("Student not found or unauthorized.", "error")
                    status_code = 404
        except ValueError as exc:
            flash(str(exc), "error")
            status_code = 400

    if analytics_data is None:
        analytics_data = get_attendance_analytics_data(
            g.teacher["id"],
            running_lecture_id=running_lid,
        )

    students_list = list_students_for_teacher(g.teacher["id"])
    subjects_list = analytics_data.get("available_subjects", []) if analytics_data else []
    selected_student_id = None if validation_err or status_code == 404 else resolved["student_id"]

    return render_template(
        "analytics.html",
        active_page="analytics",
        analytics=analytics_data,
        student_analytics=student_analytics_data,
        subjects_list=subjects_list,
        students_list=students_list,
        filters={
            "date_from": raw_df or "",
            "date_to": raw_dt or "",
            "subject": raw_subject or "",
            "student_id": selected_student_id,
        },
    ), status_code


@app.route("/api/reports/analytics")
@login_required
def api_reports_analytics():
    resolved, validation_err, err_code = _resolve_analytics_request_params(
        request.args,
        g.teacher["id"],
    )
    if validation_err:
        return jsonify({"ok": False, "error": validation_err}), err_code

    running_lid = _get_running_lecture_id_for_teacher(g.teacher["id"])
    try:
        analytics = get_attendance_analytics_data(
            g.teacher["id"],
            date_from=resolved["date_from"],
            date_to=resolved["date_to"],
            class_name=resolved["class_name"],
            division=resolved["division"],
            subject=resolved["subject"],
            student_id=resolved["student_id"],
            lecture_id=resolved["lecture_id"],
            running_lecture_id=running_lid,
        )
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    if analytics is None:
        return jsonify({"ok": False, "error": "Student not found or unauthorized."}), 404
    return jsonify({"ok": True, **analytics})


@app.route("/reports/export.csv")
@login_required
def export_reports_csv():
    report_type = (request.args.get("report_type") or "records").strip().lower()
    if report_type not in ("weekly", "monthly", "student", "subject", "records"):
        report_type = "records"

    validated, validation_err = _validate_report_params(request.args, report_type)
    if validation_err:
        return Response(validation_err, status=400, mimetype="text/plain; charset=utf-8")

    try:
        spec = _collect_report_export_rows(g.teacher["id"], report_type, request.args, validated=validated)
    except ValueError as exc:
        return Response(str(exc), status=400, mimetype="text/plain; charset=utf-8")

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([_sanitize_csv_cell(spec["title"])])
    for sub in spec["subtitle_lines"]:
        writer.writerow([_sanitize_csv_cell(sub)])
    writer.writerow([])
    writer.writerow([_sanitize_csv_cell(col[0]) for col in spec["columns"]])
    for row in spec["rows"]:
        writer.writerow([_sanitize_csv_cell(cell) for cell in row])

    filename = f"facetrack_{report_type}_report_{ist_now().strftime('%Y%m%d_%H%M%S')}.csv"
    csv_bytes = ("\ufeff" + output.getvalue()).encode("utf-8")
    return Response(
        csv_bytes,
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@app.route("/reports/export.pdf")
@login_required
def export_reports_pdf():
    report_type = (request.args.get("report_type") or "weekly").strip().lower()
    if report_type not in ("weekly", "monthly", "student", "subject", "records"):
        report_type = "weekly"

    validated, validation_err = _validate_report_params(request.args, report_type)
    if validation_err:
        return Response(validation_err, status=400, mimetype="text/plain; charset=utf-8")

    try:
        spec = _collect_report_export_rows(g.teacher["id"], report_type, request.args, validated=validated)
    except ValueError as exc:
        return Response(str(exc), status=400, mimetype="text/plain; charset=utf-8")

    pdf_bytes = build_report_pdf(
        title=spec["title"],
        subtitle_lines=spec["subtitle_lines"],
        summary_items=spec["summary_items"],
        columns=spec["columns"],
        rows=spec["rows"],
        landscape=True,
    )
    filename = f"facetrack_{report_type}_report_{ist_now().strftime('%Y%m%d_%H%M%S')}.pdf"
    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


# --- Semester Timetable Management (Photo OCR + Manual Entry) ---

@app.route("/timetable")
@login_required
def timetable():
    teacher_id = g.teacher["id"]
    semesters = list_semesters_for_teacher(teacher_id)
    req_sem_id = _parse_int(request.args.get("semester_id"))
    selected_semester = None
    if req_sem_id is not None:
        selected_semester = get_semester_for_teacher(teacher_id, req_sem_id)
    if selected_semester is None and semesters:
        selected_semester = next((s for s in semesters if s["is_active"]), semesters[0])

    entries = list_semester_timetable_entries(
        teacher_id,
        semester_id=selected_semester["id"] if selected_semester else None,
    )
    uploads = list_timetable_uploads_for_teacher(teacher_id, limit=12)
    req_upload_id = _parse_int(request.args.get("upload_id"))
    active_upload = (
        get_timetable_upload_for_teacher(teacher_id, req_upload_id)
        if req_upload_id is not None
        else None
    )
    class_divisions = list_teacher_class_divisions(teacher_id)
    today_str = ist_now().strftime("%Y-%m-%d")
    return render_template(
        "timetable.html",
        active_page="timetable",
        semesters=semesters,
        selected_semester=selected_semester,
        entries=entries,
        uploads=uploads,
        active_upload=active_upload,
        class_divisions=class_divisions,
        day_names=DAY_NAMES,
        today_str=today_str,
    )


@app.route("/timetable/semesters", methods=["POST"])
@login_required
def save_semester_route():
    teacher_id = g.teacher["id"]
    semester_id = _parse_int(request.form.get("semester_id"))
    name = request.form.get("name") or ""
    class_name = request.form.get("class_name") or g.teacher["class_name"]
    division = request.form.get("division") or g.teacher["division"]
    start_date = request.form.get("start_date") or ""
    end_date = request.form.get("end_date") or ""
    is_active = (request.form.get("is_active") or "1").lower() in ("1", "true", "yes", "on")
    notes = request.form.get("notes") or ""

    try:
        if semester_id is not None:
            ok = update_semester(
                teacher_id, semester_id, name, class_name, division, start_date, end_date, is_active, notes
            )
            if not ok:
                flash("Semester not found or unauthorized.", "error")
                return redirect(url_for("timetable"))
            flash("Semester dates updated successfully.", "success")
            target_id = semester_id
        else:
            target_id = create_semester(
                teacher_id, name, class_name, division, start_date, end_date, is_active, notes
            )
            flash(f"Semester '{name.strip()}' created.", "success")
        recognition_manager.invalidate_schedule_cache(teacher_id)
        return redirect(url_for("timetable", semester_id=target_id))
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("timetable"))


@app.route("/timetable/semesters/<int:semester_id>/delete", methods=["POST"])
@login_required
def delete_semester_route(semester_id):
    sem = get_semester_for_teacher(g.teacher["id"], semester_id)
    if not sem:
        flash("Semester not found or unauthorized.", "error")
        return redirect(url_for("timetable"))
    # Guard against silently deleting the active semester when the UI flag is explicitly provided
    if sem.get("is_active") and request.form.get("require_active_confirm") == "1" and request.form.get("confirm_active") != "1":
        flash("Please explicitly confirm deleting the currently active semester.", "warning")
        return redirect(url_for("timetable", semester_id=semester_id))
    if delete_semester(g.teacher["id"], semester_id):
        recognition_manager.invalidate_schedule_cache(g.teacher["id"])
        flash(f"Semester '{sem['name']}' and its weekly slots were deleted. Historical lectures and attendance were preserved.", "info")
    else:
        flash("Semester not found or unauthorized.", "error")
    return redirect(url_for("timetable"))


@app.route("/timetable/semesters/<int:semester_id>/clear-entries", methods=["POST"])
@login_required
def clear_semester_entries_route(semester_id):
    ok, deleted_count = clear_semester_timetable_entries(g.teacher["id"], semester_id)
    if ok:
        recognition_manager.invalidate_schedule_cache(g.teacher["id"])
        flash(
            f"Cleared {deleted_count} weekly slot(s) from the selected semester. "
            "Historical lectures and attendance were preserved.",
            "info",
        )
    else:
        flash("Semester not found or unauthorized.", "error")
    return redirect(url_for("timetable", semester_id=semester_id))


@app.route("/api/timetable/semesters/<int:semester_id>/entries", methods=["DELETE"])
@login_required
def api_clear_semester_entries(semester_id):
    ok, deleted_count = clear_semester_timetable_entries(g.teacher["id"], semester_id)
    if not ok:
        return jsonify({"ok": False, "error": "Semester not found or unauthorized."}), 404
    recognition_manager.invalidate_schedule_cache(g.teacher["id"])
    return jsonify({"ok": True, "deleted_count": deleted_count})


@app.route("/timetable/uploads/<int:upload_id>/delete", methods=["POST"])
@login_required
def delete_timetable_upload_route(upload_id):
    semester_id = _parse_int(request.form.get("semester_id"))
    uploads_dir = app.config.get("TIMETABLE_UPLOADS_DIR", TIMETABLE_UPLOADS_DIR)
    if delete_timetable_upload(g.teacher["id"], upload_id, uploads_dir=uploads_dir):
        flash("Uploaded timetable file removed. Active schedule and attendance history were preserved.", "info")
    else:
        flash("Uploaded timetable not found or unauthorized.", "error")
    return redirect(url_for("timetable", semester_id=semester_id))


@app.route("/api/timetable/uploads/<int:upload_id>", methods=["DELETE"])
@login_required
def api_delete_timetable_upload(upload_id):
    uploads_dir = app.config.get("TIMETABLE_UPLOADS_DIR", TIMETABLE_UPLOADS_DIR)
    if not delete_timetable_upload(g.teacher["id"], upload_id, uploads_dir=uploads_dir):
        return jsonify({"ok": False, "error": "Uploaded timetable not found or unauthorized."}), 404
    return jsonify({"ok": True, "deleted": True})


@app.route("/timetable/upload-ocr", methods=["POST"])
@login_required
def upload_timetable_ocr_route():
    teacher_id = g.teacher["id"]
    is_json = "application/json" in (request.headers.get("Accept") or "")
    uploaded = request.files.get("timetable_image")
    if not uploaded:
        if is_json:
            return jsonify({"ok": False, "error": "Please select a timetable PDF or image to upload."}), 400
        flash("Please select a timetable PDF or image to upload.", "error")
        return redirect(url_for("timetable"))

    semester_id = _parse_int(request.form.get("semester_id"))
    if semester_id is not None and not get_semester_for_teacher(teacher_id, semester_id):
        if is_json:
            return jsonify({"ok": False, "error": "Selected semester was not found."}), 404
        flash("Selected semester was not found.", "error")
        return redirect(url_for("timetable"))

    class_name = (request.form.get("class_name") or "").strip()
    division = (request.form.get("division") or "").strip()
    uploads_dir = app.config.get("TIMETABLE_UPLOADS_DIR", TIMETABLE_UPLOADS_DIR)

    raw_bytes = uploaded.read(10 * 1024 * 1024 + 1)
    ok, rel_path, full_path, file_kind, err = save_and_validate_timetable_file(
        raw_bytes, uploaded.filename, teacher_id, uploads_dir=uploads_dir
    )
    if not ok:
        if is_json:
            return jsonify({"ok": False, "error": err}), 400
        flash(err, "error")
        return redirect(url_for("timetable", semester_id=semester_id))

    extracted = extract_timetable_from_file(
        full_path,
        default_class_name=class_name,
        default_division=division,
    )
    ocr_status = extracted["ocr_status"]
    raw_text = extracted["raw_text"]
    metadata = extracted["metadata"]
    parsed_entries = extracted["entries"]
    summary = extracted.get("summary") or {}
    ocr_err = extracted["message"]

    eff_class = class_name or metadata.get("class_name") or g.teacher["class_name"]
    eff_div = division or metadata.get("division") or g.teacher["division"]
    replace_existing = (request.form.get("replace_existing") or "1").lower() in ("1", "true", "yes", "on")

    # Separate cleanly extracted slots from invalid/incomplete rows without inventing data
    valid_candidates = []
    rejected_candidates = []
    for ent in parsed_entries:
        d = ent.get("day_of_week")
        st = (ent.get("start_time") or "").strip()
        et = (ent.get("end_time") or "").strip()
        subj = (ent.get("subject") or "").strip()
        uncert = ent.get("uncertain_fields") or []
        if d is not None and 0 <= int(d) <= 6 and subj and st and et and et > st and not any(u in ("day_of_week", "subject", "start_time", "end_time") for u in uncert):
            valid_candidates.append({
                "day_of_week": int(d),
                "subject": subj,
                "start_time": st,
                "end_time": et,
                "lecture_type": ent.get("lecture_type") or "Theory",
                "room": ent.get("room") or "",
                "notes": ent.get("notes") or ("Extra lecture" if ent.get("is_extra") else ""),
                "assigned_teacher": ent.get("assigned_teacher") or "",
                "class_name": ent.get("class_name") or eff_class,
                "division": ent.get("division") or eff_div,
                "effective_from": ent.get("effective_from") or metadata.get("effective_from") or "",
                "effective_to": ent.get("effective_to") or metadata.get("effective_to") or "",
            })
        else:
            rejected_candidates.append(ent)

    upload_id = create_timetable_upload(
        teacher_id=teacher_id,
        class_name=eff_class,
        division=eff_div,
        original_filename=uploaded.filename or ("timetable.pdf" if file_kind == "pdf" else "timetable.png"),
        stored_path=rel_path,
        ocr_status=ocr_status,
        ocr_raw_text=raw_text,
        ocr_parsed=parsed_entries,
        semester_id=semester_id,
        ocr_metadata=metadata,
    )

    if not valid_candidates:
        err_msg = (
            ocr_err
            or "No valid timetable slots could be extracted reliably from this file. "
               "Existing active schedule was left untouched. Please upload a clearer image/PDF or add slots manually."
        )
        if is_json:
            return jsonify({
                "ok": False,
                "upload_id": upload_id,
                "file_kind": file_kind,
                "image_url": url_for("timetable_upload_image", upload_id=upload_id),
                "ocr_status": "Failed",
                "saved_count": 0,
                "rejected_count": len(rejected_candidates),
                "summary": summary,
                "error": err_msg,
            }), 400
        flash(err_msg, "error")
        return redirect(url_for("timetable", semester_id=semester_id))

    # Avoid silently wiping or duplicating an identical active timetable when re-uploaded
    existing_entries = list_semester_timetable_entries(
        teacher_id, semester_id=semester_id
    ) if semester_id is not None else []
    existing_sigs = {
        (
            int(r["day_of_week"]),
            (r["start_time"] or "").strip(),
            (r["end_time"] or "").strip(),
            " ".join((r["subject"] or "").strip().lower().split()),
            (r["division"] or "").strip().lower(),
        )
        for r in existing_entries
    }
    new_sigs = {
        (
            int(c["day_of_week"]),
            c["start_time"],
            c["end_time"],
            " ".join(c["subject"].lower().split()),
            (c["division"] or "").strip().lower(),
        )
        for c in valid_candidates
    }

    if semester_id is not None and existing_sigs and new_sigs == existing_sigs:
        with attendance_db._db_cursor() as conn:
            conn.execute(
                "UPDATE timetable_uploads SET ocr_status = 'Activated', semester_id = ? WHERE id = ? AND teacher_id = ?",
                (semester_id, upload_id, teacher_id),
            )
        msg = (
            f"This timetable is already active ({len(existing_entries)} slot(s) configured; "
            "no duplicate entries created)."
        )
        if rejected_candidates:
            msg += f" {len(rejected_candidates)} unreadable row(s) skipped."
        if is_json:
            return jsonify({
                "ok": True,
                "already_active": True,
                "upload_id": upload_id,
                "semester_id": semester_id,
                "file_kind": file_kind,
                "image_url": url_for("timetable_upload_image", upload_id=upload_id),
                "ocr_status": "Activated",
                "saved_count": len(existing_entries),
                "rejected_count": len(rejected_candidates),
                "summary": summary,
                "message": msg,
            }), 200
        flash(msg, "info")
        return redirect(url_for("timetable", semester_id=semester_id))

    if semester_id is None and not (metadata.get("semester_name") and metadata.get("effective_from") and metadata.get("effective_to")):
        err_msg = (
            f"Extracted {len(valid_candidates)} valid slot(s), but no semester is selected yet. "
            "Create a semester with start and end dates first, then upload the timetable again."
        )
        if is_json:
            return jsonify({
                "ok": False,
                "upload_id": upload_id,
                "ocr_status": ocr_status,
                "saved_count": 0,
                "rejected_count": len(rejected_candidates),
                "error": err_msg,
            }), 400
        flash(err_msg, "warning")
        return redirect(url_for("timetable"))

    # Directly validate, save atomically to semester_timetable_entries, mark upload Activated, and sync scheduler
    sem_meta = {
        "semester_name": metadata.get("semester") or "",
        "academic_year": metadata.get("academic_year") or "",
        "class_name": eff_class,
        "division": eff_div,
        "start_date": metadata.get("effective_from") or "",
        "end_date": metadata.get("effective_to") or "",
    }
    ok_apply, res = apply_semester_timetable(
        teacher_id=teacher_id,
        entries_payload=valid_candidates,
        semester_id=semester_id,
        class_name=eff_class,
        division=eff_div,
        source_upload_id=upload_id,
        replace_existing=replace_existing,
        semester_metadata=sem_meta,
    )
    if not ok_apply:
        err_text = "; ".join(res.get("errors") or ["Validation failed."])
        full_err = (
            f"Timetable could not be activated automatically: {err_text} "
            "Your previous active schedule was kept untouched. Please upload a clearer timetable or add slots manually."
        )
        with attendance_db._db_cursor() as conn:
            conn.execute(
                "UPDATE timetable_uploads SET ocr_status = 'Failed' WHERE id = ? AND teacher_id = ?",
                (upload_id, teacher_id),
            )
        if is_json:
            return jsonify({
                "ok": False,
                "upload_id": upload_id,
                "ocr_status": "Failed",
                "saved_count": 0,
                "rejected_count": len(rejected_candidates),
                "errors": res.get("errors") or [],
                "error": full_err,
            }), 400
        flash(full_err, "error")
        return redirect(url_for("timetable", semester_id=semester_id))

    target_sem_id = res.get("semester_id") or semester_id
    saved_count = int(res.get("saved_count") or 0)
    recognition_manager.invalidate_schedule_cache(teacher_id)
    try:
        ensure_daily_timetable_lectures(teacher_id=teacher_id, now=ist_now())
    except Exception:
        app.logger.exception("Daily timetable sync after direct upload failed")

    msg = f"Timetable uploaded and activated automatically: {saved_count} slot(s) saved and synced with the scheduler."
    if rejected_candidates:
        msg += f" {len(rejected_candidates)} incomplete/unreadable row(s) were skipped."

    if is_json:
        return jsonify({
            "ok": True,
            "upload_id": upload_id,
            "semester_id": target_sem_id,
            "file_kind": file_kind,
            "image_url": url_for("timetable_upload_image", upload_id=upload_id),
            "ocr_status": "Activated",
            "saved_count": saved_count,
            "rejected_count": len(rejected_candidates),
            "refreshed_future": int(res.get("refreshed_future") or 0),
            "summary": summary,
            "message": msg,
        }), 201

    flash(msg, "success")
    return redirect(url_for("timetable", semester_id=target_sem_id))


@app.route("/timetable/uploads/<int:upload_id>/image")
@login_required
def timetable_upload_image(upload_id):
    item = get_timetable_upload_for_teacher(g.teacher["id"], upload_id)
    if not item:
        abort(404)
    base_dir = Path(app.config.get("TIMETABLE_UPLOADS_DIR", TIMETABLE_UPLOADS_DIR)).resolve()
    try:
        img_path = (base_dir / item["stored_path"]).resolve()
        img_path.relative_to(base_dir)
    except (ValueError, OSError):
        abort(403)
    if not img_path.is_file():
        abort(404)
    mime_type = "application/pdf" if img_path.suffix.lower() == ".pdf" else None
    resp = send_file(img_path, mimetype=mime_type, as_attachment=False, max_age=0)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/api/timetable/preview", methods=["POST"])
@login_required
def api_timetable_preview():
    data = request.get_json(silent=True) or {}
    semester_id = _parse_int(data.get("semester_id"))
    class_name = (data.get("class_name") or g.teacher["class_name"]).strip()
    division = (data.get("division") or g.teacher["division"]).strip()
    replace_existing = bool(data.get("replace_existing", True))
    entries = data.get("entries") or []
    result = preview_semester_timetable_apply(
        g.teacher["id"],
        entries_payload=entries,
        semester_id=semester_id,
        class_name=class_name,
        division=division,
        replace_existing=replace_existing,
    )
    return jsonify({"ok": result["valid"], **result})


@app.route("/api/timetable/apply", methods=["POST"])
@login_required
def api_timetable_apply():
    data = request.get_json(silent=True) or {}
    semester_id = _parse_int(data.get("semester_id"))
    source_upload_id = _parse_int(data.get("source_upload_id"))
    class_name = (data.get("class_name") or g.teacher["class_name"]).strip()
    division = (data.get("division") or g.teacher["division"]).strip()
    replace_existing = bool(data.get("replace_existing", True))
    semester_metadata = data.get("semester_metadata") if isinstance(data.get("semester_metadata"), dict) else None
    entries = data.get("entries") or []

    ok, res = apply_semester_timetable(
        teacher_id=g.teacher["id"],
        entries_payload=entries,
        semester_id=semester_id,
        class_name=class_name,
        division=division,
        source_upload_id=source_upload_id,
        replace_existing=replace_existing,
        semester_metadata=semester_metadata,
    )
    if not ok:
        return jsonify({"ok": False, "error": "; ".join(res["errors"]), "errors": res["errors"]}), 400
    recognition_manager.invalidate_schedule_cache(g.teacher["id"])
    # Materialize today's active timetable lectures cleanly without duplicates.
    try:
        ensure_daily_timetable_lectures(teacher_id=g.teacher["id"], now=ist_now())
    except Exception:
        app.logger.exception("Daily timetable sync after confirmation failed")
    return jsonify({"ok": True, **res}), 200


@app.route("/api/timetable/entries", methods=["GET", "POST"])
@login_required
def api_timetable_entries():
    teacher_id = g.teacher["id"]
    if request.method == "GET":
        semester_id = _parse_int(request.args.get("semester_id"))
        return jsonify({"entries": list_semester_timetable_entries(teacher_id, semester_id=semester_id)})

    data = request.get_json(silent=True) or request.form
    semester_id = _parse_int(data.get("semester_id"))
    entry_id = _parse_int(data.get("id"))
    entry_data = {
        "class_name": (data.get("class_name") or g.teacher["class_name"]).strip(),
        "division": (data.get("division") or g.teacher["division"]).strip(),
        "day_of_week": data.get("day_of_week"),
        "subject": data.get("subject"),
        "start_time": data.get("start_time"),
        "end_time": data.get("end_time"),
        "lecture_type": data.get("lecture_type") or "Theory",
        "room": data.get("room"),
        "slot_label": data.get("slot_label"),
        "notes": data.get("notes"),
        "assigned_teacher": data.get("assigned_teacher"),
        "effective_from": data.get("effective_from"),
        "effective_to": data.get("effective_to"),
    }
    saved_id, err = save_semester_timetable_entry(
        teacher_id, entry_data, semester_id=semester_id, entry_id=entry_id
    )
    if err:
        return jsonify({"ok": False, "error": err}), 400
    recognition_manager.invalidate_schedule_cache(teacher_id)
    return jsonify({"ok": True, "id": saved_id}), (200 if entry_id else 201)


@app.route("/timetable/entries/<int:entry_id>/delete", methods=["POST"])
@login_required
def delete_timetable_entry_route(entry_id):
    semester_id = _parse_int(request.form.get("semester_id"))
    if delete_semester_timetable_entry(g.teacher["id"], entry_id):
        recognition_manager.invalidate_schedule_cache(g.teacher["id"])
        flash("Timetable slot deleted. Historical lectures were preserved.", "info")
    else:
        flash("Timetable slot not found or unauthorized.", "error")
    return redirect(url_for("timetable", semester_id=semester_id))


@app.route("/api/timetable/entries/<int:entry_id>", methods=["DELETE"])
@login_required
def api_delete_timetable_entry(entry_id):
    if not delete_semester_timetable_entry(g.teacher["id"], entry_id):
        return jsonify({"ok": False, "error": "Timetable slot not found or unauthorized."}), 404
    recognition_manager.invalidate_schedule_cache(g.teacher["id"])
    return jsonify({"ok": True, "deleted": True})


# --- Holiday & Weekly-Off Management ---

def _build_month_calendar(teacher_id, year, month):
    cal = calendar.Calendar(firstweekday=0)
    weeks = []
    for week in cal.monthdatescalendar(year, month):
        week_cells = []
        for d in week:
            d_iso = d.strftime("%Y-%m-%d")
            off_info = is_weekly_off_or_holiday(teacher_id, d_iso)
            week_cells.append({
                "date": d_iso,
                "day": d.day,
                "in_month": d.month == month,
                "is_holiday": off_info["is_holiday"],
                "is_weekly_off": off_info["is_weekly_off"],
                "reason": off_info["reason"],
            })
        weeks.append(week_cells)
    return weeks


@app.route("/holidays", methods=["GET", "POST"])
@login_required
def holidays():
    teacher_id = g.teacher["id"]
    if request.method == "POST":
        action = (request.form.get("action") or "create_holiday").strip()
        if action == "update_weekly_off":
            raw_days = request.form.getlist("weekly_off_days")
            update_teacher_settings(teacher_id, weekly_off_days=raw_days)
            record_audit_log(
                teacher_id,
                "weekly_off_updated",
                "settings",
                teacher_id,
                f"Updated weekly off days to {[DAY_NAMES[int(d)] for d in raw_days if str(d).isdigit() and 0 <= int(d) <= 6]}.",
            )
            recognition_manager.invalidate_schedule_cache(teacher_id)
            flash("Weekly-off schedule updated.", "success")
            return redirect(url_for("holidays"))

        name = request.form.get("name") or ""
        holiday_type = request.form.get("holiday_type") or "Public Holiday"
        start_date = request.form.get("start_date") or ""
        end_date = request.form.get("end_date") or start_date
        reason = request.form.get("reason") or ""
        impact_action = request.form.get("impact_action") or "preserve"
        edit_id = _parse_int(request.form.get("holiday_id"))

        try:
            if edit_id is not None:
                ok, cancelled = update_holiday(
                    teacher_id, edit_id, name, start_date, end_date, holiday_type, reason, impact_action
                )
                if not ok:
                    flash("Holiday not found or unauthorized.", "error")
                else:
                    recognition_manager.invalidate_schedule_cache(teacher_id)
                    msg = f"Holiday '{name.strip()}' updated."
                    if cancelled:
                        msg += f" {cancelled} unstarted lecture(s) marked Cancelled (historical attendance preserved)."
                    flash(msg, "success")
            else:
                _, cancelled = create_holiday(
                    teacher_id, name, start_date, end_date, holiday_type, reason, impact_action
                )
                recognition_manager.invalidate_schedule_cache(teacher_id)
                msg = f"Holiday '{name.strip()}' saved."
                if cancelled:
                    msg += f" {cancelled} unstarted lecture(s) marked Cancelled (historical attendance preserved)."
                flash(msg, "success")
            return redirect(url_for("holidays"))
        except ValueError as exc:
            flash(str(exc), "error")

    now_ist = ist_now()
    year = _parse_int(request.args.get("year")) or now_ist.year
    month = _parse_int(request.args.get("month")) or now_ist.month
    if month < 1 or month > 12:
        month = now_ist.month

    settings = get_teacher_settings(teacher_id)
    holiday_list = list_holidays_for_teacher(teacher_id)
    academic_activities = list_academic_activities_for_teacher(teacher_id)
    cal_weeks = _build_month_calendar(teacher_id, year, month)
    month_label = datetime(year, month, 1).strftime("%B %Y")
    calendar_uploads = list_calendar_uploads_for_teacher(teacher_id, limit=10)
    req_calendar_upload_id = _parse_int(request.args.get("calendar_upload_id"))
    active_calendar_upload = (
        get_calendar_upload_for_teacher(teacher_id, req_calendar_upload_id)
        if req_calendar_upload_id is not None
        else None
    )
    active_calendar_holidays = []
    active_calendar_activities = []
    if active_calendar_upload:
        parsed_rows = active_calendar_upload.get("ocr_parsed") or []
        if not parsed_rows and (active_calendar_upload.get("ocr_raw_text") or "").strip():
            parsed_rows = parse_calendar_ocr_lines(
                active_calendar_upload["ocr_raw_text"].splitlines(),
                academic_year=active_calendar_upload.get("academic_year") or "",
            )
        split_rows = split_calendar_entries(parsed_rows)
        active_calendar_holidays = split_rows["holidays"]
        active_calendar_activities = split_rows["academic_activities"]

    return render_template(
        "holidays.html",
        active_page="holidays",
        settings=settings,
        holidays=holiday_list,
        academic_activities=academic_activities,
        holiday_types=HOLIDAY_TYPES,
        day_names=DAY_NAMES,
        cal_weeks=cal_weeks,
        cal_year=year,
        cal_month=month,
        month_label=month_label,
        today_str=now_ist.strftime("%Y-%m-%d"),
        calendar_uploads=calendar_uploads,
        active_calendar_upload=active_calendar_upload,
        active_calendar_holidays=active_calendar_holidays,
        active_calendar_activities=active_calendar_activities,
        academic_years=attendance_db.list_academic_years_for_teacher(teacher_id),
    )


@app.route("/calendar/upload-ocr", methods=["POST"])
@login_required
def upload_calendar_ocr_route():
    teacher_id = g.teacher["id"]
    uploaded = request.files.get("calendar_image")
    academic_year = (request.form.get("academic_year") or "").strip()
    if not uploaded:
        flash("Please select an academic calendar PDF or image.", "error")
        return redirect(url_for("holidays"))
    max_bytes = 10 * 1024 * 1024
    raw_bytes = uploaded.read(max_bytes + 1)
    if not raw_bytes:
        flash("The selected academic calendar file is empty.", "error")
        return redirect(url_for("holidays"))
    if len(raw_bytes) > max_bytes:
        flash("Academic calendar files must be 10 MB or smaller.", "error")
        return redirect(url_for("holidays"))

    original_name = Path(uploaded.filename or "academic_calendar").name
    suffix = Path(original_name).suffix.lower()
    uploads_dir = Path(app.config.get("CALENDAR_UPLOADS_DIR", CALENDAR_UPLOADS_DIR)).resolve()
    teacher_dir = uploads_dir / str(teacher_id)
    teacher_dir.mkdir(parents=True, exist_ok=True)
    lines = []
    ocr_errors = []

    if suffix == ".pdf":
        # Import lazily so image-only users do not need PDF support to start the app.
        try:
            import fitz  # PyMuPDF
        except ImportError:
            flash("PDF support requires PyMuPDF. Run: .\\venv\\Scripts\\python.exe -m pip install pymupdf", "error")
            return redirect(url_for("holidays"))
        if not raw_bytes.startswith(b"%PDF-"):
            flash("The uploaded file is not a valid PDF.", "error")
            return redirect(url_for("holidays"))
        safe_name = f"calendar_{secrets.token_hex(12)}.pdf"
        full_path = teacher_dir / safe_name
        full_path.write_bytes(raw_bytes)
        rel_path = f"{teacher_id}/{safe_name}"
        try:
            with fitz.open(stream=raw_bytes, filetype="pdf") as pdf_doc:
                if pdf_doc.is_encrypted:
                    raise ValueError("Password-protected PDFs are not supported. Upload an unlocked PDF.")
                if len(pdf_doc) < 1:
                    raise ValueError("The PDF has no pages.")
                if len(pdf_doc) > 30:
                    raise ValueError("Academic calendar PDFs may contain at most 30 pages.")
                import tempfile
                with tempfile.TemporaryDirectory(prefix="facetrack_calendar_ocr_") as temp_dir:
                    for page_index, page in enumerate(pdf_doc):
                        # Prefer selectable PDF text where available; OCR scanned pages when sparse.
                        page_text = (page.get_text("text") or "").strip()
                        non_ws = len("".join(page_text.split()))
                        if non_ws >= 20:
                            # Also capture structured table rows if present on selectable PDF page.
                            table_lines = []
                            if hasattr(page, "find_tables"):
                                try:
                                    for tbl in (page.find_tables().tables or []):
                                        for row in (tbl.extract() or []):
                                            cells = [" ".join(str(c or "").split()) for c in row if c and str(c).strip()]
                                            if cells:
                                                table_lines.append(" ".join(cells))
                                except Exception:
                                    table_lines = []
                            if table_lines:
                                lines.extend(table_lines)
                            else:
                                lines.extend(line.strip() for line in page_text.splitlines() if line.strip())
                        else:
                            pix = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
                            page_image = Path(temp_dir) / f"page_{page_index + 1:03d}.png"
                            pix.save(str(page_image))
                            status, page_raw, page_lines, page_err = extract_ocr_lines_from_image(str(page_image))
                            if page_lines:
                                lines.extend(page_lines)
                            elif page_err:
                                ocr_errors.append(f"Page {page_index + 1}: {page_err}")
            ocr_status = "Completed" if lines else "Failed"
            raw_text = "\n".join(str(x.get("text", "")) if isinstance(x, dict) else str(x) for x in lines)
            ocr_err = "; ".join(ocr_errors) or ("No text could be extracted from the PDF." if not lines else "")
        except (ValueError, RuntimeError) as exc:
            try:
                full_path.unlink(missing_ok=True)
            except OSError:
                pass
            flash(str(exc), "error")
            return redirect(url_for("holidays"))
        except Exception as exc:
            try:
                full_path.unlink(missing_ok=True)
            except OSError:
                pass
            app.logger.exception("Academic calendar PDF processing failed")
            flash("Could not process this PDF. Try an unlocked PDF with clear pages.", "error")
            return redirect(url_for("holidays"))
    else:
        allowed_image_exts = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
        if suffix not in allowed_image_exts:
            flash("Upload a PDF or an image (PNG, JPG, WEBP, BMP or TIFF).", "error")
            return redirect(url_for("holidays"))
        ok, rel_path, full_path, err = save_and_validate_timetable_image(
            raw_bytes, original_name, teacher_id, uploads_dir=uploads_dir
        )
        if not ok:
            calendar_err = (err or "Unable to validate the uploaded image.").replace("timetable", "academic calendar")
            flash(calendar_err, "error")
            return redirect(url_for("holidays"))
        ocr_status, raw_text, lines, ocr_err = extract_ocr_lines_from_image(full_path)

    parsed_entries = parse_calendar_ocr_lines(lines, academic_year=academic_year) if lines else []
    split_rows = split_calendar_entries(parsed_entries)
    upload_id = create_calendar_upload(
        teacher_id=teacher_id,
        academic_year=academic_year,
        original_filename=original_name or "academic_calendar.png",
        stored_path=rel_path,
        ocr_status=ocr_status,
        ocr_raw_text=raw_text,
        ocr_parsed=parsed_entries,
    )
    if parsed_entries:
        flash(
            f"Extracted {len(split_rows['academic_activities'])} academic activity row(s) and "
            f"{len(split_rows['holidays'])} holiday/vacation row(s). Review and confirm holidays before applying.",
            "success",
        )
    else:
        flash(ocr_err or "No calendar rows were confidently extracted. You can add rows manually in the review table.", "warning")
    return redirect(url_for("holidays", calendar_upload_id=upload_id))


@app.route("/calendar/uploads/<int:upload_id>/image")
@login_required
def calendar_upload_image(upload_id):
    item = get_calendar_upload_for_teacher(g.teacher["id"], upload_id)
    if not item:
        abort(404)
    base_dir = Path(app.config.get("CALENDAR_UPLOADS_DIR", CALENDAR_UPLOADS_DIR)).resolve()
    try:
        img_path = (base_dir / item["stored_path"]).resolve()
        img_path.relative_to(base_dir)
    except (ValueError, OSError):
        abort(403)
    if not img_path.is_file():
        abort(404)
    mime_type = "application/pdf" if img_path.suffix.lower() == ".pdf" else None
    resp = send_file(img_path, mimetype=mime_type, as_attachment=False, max_age=0)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/api/calendar/apply", methods=["POST"])
@login_required
def api_calendar_apply():
    data = request.get_json(silent=True) or {}
    upload_id = _parse_int(data.get("upload_id"))
    source_upload = get_calendar_upload_for_teacher(g.teacher["id"], upload_id) if upload_id else None
    if upload_id and not source_upload:
        return jsonify({"ok": False, "error": "Calendar upload not found or unauthorized."}), 404
    academic_year = (data.get("academic_year") or (source_upload.get("academic_year") if source_upload else "") or "").strip()
    try:
        if "holidays" in data or "academic_activities" in data:
            result = apply_calendar_review(
                g.teacher["id"],
                holidays_payload=data.get("holidays") or [],
                activities_payload=data.get("academic_activities") or [],
                academic_year=academic_year,
                source_upload_id=upload_id,
            )
        else:
            entries = data.get("entries") or []
            result = apply_calendar_entries(
                g.teacher["id"],
                entries,
                source_upload_id=upload_id,
                academic_year=academic_year,
            )
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    recognition_manager.invalidate_schedule_cache(g.teacher["id"])
    return jsonify({"ok": True, **result}), 201


@app.route("/academic-activities/<int:activity_id>/delete", methods=["POST"])
@login_required
def delete_academic_activity_route(activity_id):
    if delete_academic_activity(g.teacher["id"], activity_id):
        flash("Academic activity removed.", "info")
    else:
        flash("Academic activity not found or unauthorized.", "error")
    return redirect(url_for("holidays"))


@app.route("/api/academic-activities", methods=["GET"])
@login_required
def api_academic_activities():
    return jsonify({
        "ok": True,
        "academic_activities": list_academic_activities_for_teacher(g.teacher["id"]),
    })


@app.route("/api/academic-activities/<int:activity_id>", methods=["DELETE"])
@login_required
def api_delete_academic_activity(activity_id):
    if not delete_academic_activity(g.teacher["id"], activity_id):
        return jsonify({"ok": False, "error": "Academic activity not found or unauthorized."}), 404
    return jsonify({"ok": True, "deleted": True})


@app.route("/holidays/<int:holiday_id>/delete", methods=["POST"])
@login_required
def delete_holiday_route(holiday_id):
    if delete_holiday(g.teacher["id"], holiday_id):
        recognition_manager.invalidate_schedule_cache(g.teacher["id"])
        flash("Holiday removed.", "info")
    else:
        flash("Holiday not found or unauthorized.", "error")
    return redirect(url_for("holidays"))


@app.route("/api/holidays/preview", methods=["POST"])
@login_required
def api_holidays_preview():
    data = request.get_json(silent=True) or request.form
    try:
        impact = preview_holiday_impact(
            g.teacher["id"],
            data.get("start_date") or "",
            data.get("end_date") or data.get("start_date") or "",
        )
        return jsonify({"ok": True, **impact})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.route("/api/holidays", methods=["GET", "POST"])
@login_required
def api_holidays():
    teacher_id = g.teacher["id"]
    if request.method == "GET":
        return jsonify({
            "holidays": list_holidays_for_teacher(teacher_id),
            "settings": get_teacher_settings(teacher_id),
        })

    data = request.get_json(silent=True) or request.form
    start_date = data.get("start_date") or ""
    end_date = data.get("end_date") or start_date
    impact_action = data.get("impact_action")
    try:
        impact = preview_holiday_impact(teacher_id, start_date, end_date)
        if impact["requires_decision"] and not impact_action:
            return jsonify({
                "ok": False,
                "requires_decision": True,
                "error": "Existing lectures or attendance records exist in this date range. Confirm how to handle them.",
                "impact": impact,
            }), 409
        h_id, cancelled = create_holiday(
            teacher_id=teacher_id,
            name=data.get("name") or "",
            start_date=start_date,
            end_date=end_date,
            holiday_type=data.get("holiday_type") or "Public Holiday",
            reason=data.get("reason") or "",
            impact_action=impact_action or "preserve",
        )
        recognition_manager.invalidate_schedule_cache(teacher_id)
        return jsonify({"ok": True, "id": h_id, "cancelled_unstarted": cancelled}), 201
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.route("/api/holidays/<int:holiday_id>", methods=["DELETE"])
@login_required
def api_delete_holiday(holiday_id):
    if not delete_holiday(g.teacher["id"], holiday_id):
        return jsonify({"ok": False, "error": "Holiday not found or unauthorized."}), 404
    recognition_manager.invalidate_schedule_cache(g.teacher["id"])
    return jsonify({"ok": True, "deleted": True})


# --- Audited Manual Attendance Correction ---

@app.route("/api/attendance/manual-correct", methods=["POST"])
@login_required
def api_manual_attendance_correction():
    data = request.get_json(silent=True) or request.form
    lecture_id = _parse_int(data.get("lecture_id"))
    if lecture_id is None:
        return jsonify({"ok": False, "error": "Valid lecture_id is required."}), 400
    confirmed = str(data.get("confirmed") or "").strip().lower() in ("1", "true", "yes")
    if not confirmed:
        return jsonify({"ok": False, "error": "Explicit teacher confirmation is required."}), 400
    ok, msg = record_manual_attendance_correction(
        teacher_id=g.teacher["id"],
        lecture_id=lecture_id,
        student_name=data.get("student_name") or "",
        target_status=data.get("target_status") or "Approved",
        reason=data.get("reason") or "",
        teacher_note=data.get("teacher_note") or "",
    )
    if not ok:
        return jsonify({"ok": False, "error": msg}), 400
    return jsonify({"ok": True, "message": msg})


# --- Settings & Safe Database Backup/Restore ---

def _list_db_backups():
    backups_dir = Path(app.config.get("BACKUPS_DIR", BACKUPS_DIR)).resolve()
    if not backups_dir.is_dir():
        return []
    items = []
    for p in sorted(backups_dir.glob("*.db"), key=lambda x: x.stat().st_mtime, reverse=True):
        st = p.stat()
        sha_file = p.with_suffix(".db.sha256")
        sha_val = sha_file.read_text(encoding="utf-8").strip() if sha_file.is_file() else ""
        items.append({
            "filename": p.name,
            "size_kb": round(st.st_size / 1024.0, 1),
            "modified": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
            "sha256": sha_val,
        })
    return items


def _create_verified_db_backup(prefix="manual_db"):
    backups_dir = Path(app.config.get("BACKUPS_DIR", BACKUPS_DIR)).resolve()
    backups_dir.mkdir(parents=True, exist_ok=True)
    stamp = ist_now().strftime("%Y%m%d_%H%M%S_%f")[:19]
    backup_path = (backups_dir / f"{prefix}_{stamp}.db").resolve()
    backup_path.relative_to(backups_dir)

    src_db = Path(attendance_db.DB_NAME).resolve()
    with closing(sqlite3.connect(src_db, timeout=30.0)) as src_conn:
        with closing(sqlite3.connect(backup_path, timeout=30.0)) as dst_conn:
            src_conn.backup(dst_conn)

    digest = hashlib.sha256(backup_path.read_bytes()).hexdigest()
    backup_path.with_suffix(".db.sha256").write_text(digest, encoding="utf-8")
    return backup_path.name, digest


def _is_backup_admin(teacher):
    """
    Restrict global database backup/download/restore to the authorized admin/primary teacher.
    Uses explicit config/env overrides when provided, or the primary active teacher account.
    """
    if not teacher or not teacher.get("is_active"):
        return False

    cfg_admin_id = app.config.get("BACKUP_ADMIN_TEACHER_ID")
    env_admin_id = os.environ.get("FACETRACK_BACKUP_ADMIN_TEACHER_ID")
    raw_admin_id = cfg_admin_id if cfg_admin_id is not None else env_admin_id
    if raw_admin_id is not None and str(raw_admin_id).strip() != "":
        try:
            return int(teacher["id"]) == int(raw_admin_id)
        except (TypeError, ValueError):
            return False

    raw_usernames = (
        app.config.get("BACKUP_ADMIN_USERNAMES")
        or os.environ.get("FACETRACK_BACKUP_ADMIN_USERNAMES")
        or ""
    ).strip()
    if raw_usernames:
        allowed = {u.strip().lower() for u in raw_usernames.split(",") if u.strip()}
        return (teacher.get("username") or "").strip().lower() in allowed

    primary = get_scheduler_teacher()
    return bool(primary and int(teacher["id"]) == int(primary["id"]))


def _require_backup_admin():
    if _is_backup_admin(getattr(g, "teacher", None)):
        return None
    if getattr(g, "teacher", None):
        record_audit_log(
            g.teacher["id"],
            "unauthorized_db_backup_access",
            "database",
            None,
            f"Blocked unauthorized global database backup/restore access by '{g.teacher.get('username')}'.",
        )
    abort(403, description="Global database backups and restores are restricted to the primary administrator account.")


def _validate_sqlite_backup_file(candidate_path):
    required_tables = {"teachers", "students", "lectures", "attendance"}
    sha_file = Path(candidate_path).with_suffix(".db.sha256")
    if sha_file.is_file():
        expected_digest = sha_file.read_text(encoding="utf-8").strip().lower()
        actual_digest = hashlib.sha256(Path(candidate_path).read_bytes()).hexdigest().lower()
        if not expected_digest or not secrets.compare_digest(expected_digest, actual_digest):
            return False, "Backup file failed SHA-256 verification."
    try:
        with closing(sqlite3.connect(candidate_path, timeout=10.0)) as conn:
            check = conn.execute("PRAGMA integrity_check").fetchone()
            if not check or check[0].lower() != "ok":
                return False, "Backup file failed SQLite integrity_check."
            tables = {
                r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            missing = required_tables - tables
            if missing:
                return False, f"Backup is missing core table(s): {', '.join(sorted(missing))}."
            return True, None
    except sqlite3.DatabaseError as exc:
        return False, f"Invalid SQLite database file: {exc}"


@app.route("/settings", methods=["GET", "POST"])
@login_required
def settings_page():
    teacher_id = g.teacher["id"]
    if request.method == "POST":
        action = (request.form.get("action") or "update_settings").strip()
        if action == "prune_unknown":
            days = _parse_int(request.form.get("retention_days")) or 14
            deleted = prune_unknown_faces(
                teacher_id=teacher_id,
                retention_days=days,
                unknown_dir=recognition_manager._unknown_faces_dir,
            )
            record_audit_log(
                teacher_id,
                "unknown_pruned",
                "unknown_faces",
                None,
                f"Pruned {deleted} unknown face capture(s) older than {days} day(s).",
            )
            flash(f"Pruned {deleted} expired unknown face capture(s).", "info")
            return redirect(url_for("settings_page"))

        raw_days = request.form.getlist("weekly_off_days")
        threshold = request.form.get("attendance_shortage_threshold")
        active_sem = _parse_int(request.form.get("active_semester_id"))
        try:
            update_teacher_settings(
                teacher_id,
                weekly_off_days=raw_days,
                attendance_shortage_threshold=threshold,
                active_semester_id=active_sem,
                clear_active_semester=(active_sem is None),
            )
            recognition_manager.invalidate_schedule_cache(teacher_id)
            record_audit_log(
                teacher_id,
                "settings_updated",
                "settings",
                teacher_id,
                f"Updated settings: threshold={threshold}%, weekly_off={[DAY_NAMES[int(d)] for d in raw_days if str(d).isdigit() and 0 <= int(d) <= 6]}.",
            )
            flash("Settings saved successfully.", "success")
            return redirect(url_for("settings_page"))
        except ValueError as exc:
            flash(str(exc), "error")

    settings = get_teacher_settings(teacher_id)
    semesters = list_semesters_for_teacher(teacher_id)
    rec_status = recognition_manager.get_status(teacher_id)
    can_manage_backups = _is_backup_admin(g.teacher)
    backups = _list_db_backups() if can_manage_backups else []
    audit_logs = list_audit_logs_for_teacher(teacher_id, limit=25)
    return render_template(
        "settings.html",
        active_page="settings",
        settings=settings,
        semesters=semesters,
        recognition=rec_status,
        backups=backups,
        can_manage_backups=can_manage_backups,
        audit_logs=audit_logs,
        day_names=DAY_NAMES,
        liveness_enabled=False,
    )


@app.route("/settings/backup", methods=["POST"])
@login_required
def settings_create_backup():
    _require_backup_admin()
    try:
        filename, digest = _create_verified_db_backup(prefix="manual_db")
        record_audit_log(
            g.teacher["id"],
            "db_backup_created",
            "database",
            None,
            f"Created verified database backup '{filename}' (SHA-256: {digest[:12]}...).",
        )
        flash(f"Verified database backup created: {filename}", "success")
    except Exception as exc:
        flash(f"Database backup failed: {exc}", "error")
    return redirect(url_for("settings_page"))


@app.route("/settings/backup/<path:filename>/download")
@login_required
def settings_download_backup(filename):
    _require_backup_admin()
    clean_name = Path(filename).name
    if clean_name != filename or not clean_name.endswith(".db"):
        abort(403)
    backups_dir = Path(app.config.get("BACKUPS_DIR", BACKUPS_DIR)).resolve()
    try:
        target = (backups_dir / clean_name).resolve()
        target.relative_to(backups_dir)
    except (ValueError, OSError):
        abort(403)
    if not target.is_file():
        abort(404)
    return send_file(target, as_attachment=True, download_name=clean_name)


@app.route("/settings/restore", methods=["POST"])
@login_required
def settings_restore_backup():
    _require_backup_admin()
    filename = (request.form.get("backup_filename") or "").strip()
    confirm_name = (request.form.get("confirm_filename") or "").strip()
    confirm_check = (request.form.get("confirm_restore") or "").strip().lower() in ("1", "true", "yes", "on")

    if not confirm_check or not filename or filename != confirm_name:
        flash("Restore aborted: explicit confirmation checkbox and exact backup filename are required.", "error")
        return redirect(url_for("settings_page"))

    clean_name = Path(filename).name
    if clean_name != filename or not clean_name.endswith(".db"):
        flash("Invalid backup filename.", "error")
        return redirect(url_for("settings_page"))

    backups_dir = Path(app.config.get("BACKUPS_DIR", BACKUPS_DIR)).resolve()
    try:
        backup_path = (backups_dir / clean_name).resolve()
        backup_path.relative_to(backups_dir)
    except (ValueError, OSError):
        flash("Unauthorized backup path.", "error")
        return redirect(url_for("settings_page"))

    if not backup_path.is_file():
        flash("Selected backup file was not found.", "error")
        return redirect(url_for("settings_page"))

    valid, err = _validate_sqlite_backup_file(backup_path)
    if not valid:
        flash(err, "error")
        return redirect(url_for("settings_page"))

    # Always create a recoverable pre-restore backup before modifying the active database.
    safety_name, _ = _create_verified_db_backup(prefix="pre_restore")
    rec_status = recognition_manager.get_status(g.teacher["id"])
    if rec_status.get("status") == "Running":
        recognition_manager.stop_session(g.teacher["id"])

    dst_db = Path(attendance_db.DB_NAME).resolve()
    with closing(sqlite3.connect(backup_path, timeout=30.0)) as src_conn:
        with closing(sqlite3.connect(dst_db, timeout=30.0)) as dst_conn:
            src_conn.backup(dst_conn)
    create_database()
    recognition_manager.invalidate_schedule_cache()
    record_audit_log(
        g.teacher["id"],
        "db_restored",
        "database",
        None,
        f"Restored database from '{clean_name}' (pre-restore safety copy saved as '{safety_name}').",
    )
    flash(f"Database restored from {clean_name}. Pre-restore safety backup saved as {safety_name}.", "success")
    return redirect(url_for("settings_page"))


# --- Teacher Profile ---

@app.route("/profile", methods=["GET", "POST"])
@login_required
def profile():
    if request.method == "POST":
        action = request.form.get("action") or "update_profile"
        if action == "change_password":
            current_pw = request.form.get("current_password") or ""
            new_pw = request.form.get("new_password") or ""
            confirm_pw = request.form.get("confirm_password") or ""

            if not current_pw or not new_pw:
                flash("Please fill in your current and new password.", "error")
            elif len(new_pw) < 8:
                flash("New password must be at least 8 characters long.", "error")
            elif new_pw != confirm_pw:
                flash("New passwords do not match.", "error")
            else:
                ok, pw_error = change_teacher_password(g.teacher["id"], current_pw, new_pw)
                if ok:
                    flash("Password updated successfully.", "success")
                    return redirect(url_for("profile"))
                flash(pw_error, "error")
        else:
            full_name = (request.form.get("full_name") or "").strip()
            subject = (request.form.get("subject") or "").strip()
            class_name = (request.form.get("class_name") or "").strip()
            division = (request.form.get("division") or "").strip()

            if not all([full_name, subject, class_name, division]):
                flash("All profile fields are required.", "error")
            else:
                update_teacher_profile(
                    g.teacher["id"], full_name, subject, class_name, division
                )
                flash("Profile updated successfully.", "success")
                return redirect(url_for("profile"))

    teacher_lectures = list_lectures_for_teacher(g.teacher["id"])
    roster = list_students_for_teacher(g.teacher["id"])
    return render_template(
        "profile.html",
        active_page="profile",
        lecture_count=len(teacher_lectures),
        roster_count=len(roster),
    )


if __name__ == "__main__":
    if _should_run_background_scheduler():
        reconcile_stale_running_lectures(now=ist_now())
        ensure_daily_timetable_lectures(now=ist_now())
        recognition_manager.ensure_scheduler_started()
    host = os.environ.get("FACETRACK_HOST", "0.0.0.0")
    port = int(os.environ.get("FACETRACK_PORT", "5000"))
    app.run(host=host, port=port, debug=_is_debug_mode_enabled(), use_reloader=False, threaded=True)
