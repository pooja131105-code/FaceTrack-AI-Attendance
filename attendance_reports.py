import hashlib
import json
from datetime import datetime, timedelta

from attendance_db import (
    DAY_NAMES,
    NON_WORKING_HOLIDAY_TYPES,
    _compute_arrival_status,
    _db_cursor,
    _resolve_review_override_status,
    classify_attendance_status,
    compute_lecture_effective_status,
    get_lecture_attendance_view,
    get_student_attendance_summary,
    get_student_for_teacher,
    get_teacher_settings,
    is_lecture_active_now,
    is_weekly_off_or_holiday,
    ist_now,
    list_holidays_for_teacher,
    list_lectures_for_teacher,
    list_students_for_teacher,
)


def _filter_lectures(
    lectures,
    date_from=None,
    date_to=None,
    class_name=None,
    division=None,
    subject=None,
):
    out = []
    cls_l = (class_name or "").strip().lower()
    div_l = (division or "").strip().lower()
    sub_l = (subject or "").strip().lower()

    for lec in lectures:
        if date_from and lec["lecture_date"] < date_from:
            continue
        if date_to and lec["lecture_date"] > date_to:
            continue
        if cls_l and (lec["class_name"] or "").strip().lower() != cls_l:
            continue
        if div_l and (lec["division"] or "").strip().lower() != div_l:
            continue
        if sub_l and (lec["subject"] or "").strip().lower() != sub_l:
            continue
        out.append(lec)
    return out


def _month_bounds(year, month):
    y = int(year)
    m = int(month)
    start_dt = datetime(y, m, 1)
    if m == 12:
        end_dt = datetime(y, 12, 31)
    else:
        end_dt = datetime(y, m + 1, 1) - timedelta(days=1)
    return start_dt.strftime("%Y-%m-%d"), end_dt.strftime("%Y-%m-%d")


def _iter_dates(date_from, date_to):
    start_dt = datetime.strptime(date_from, "%Y-%m-%d")
    end_dt = datetime.strptime(date_to, "%Y-%m-%d")
    days = []
    cur = start_dt
    while cur <= end_dt and len(days) < 370:
        days.append(cur.strftime("%Y-%m-%d"))
        cur += timedelta(days=1)
    return days


def _build_period_report(
    teacher_id,
    date_from,
    date_to,
    class_name=None,
    division=None,
    subject=None,
    now=None,
):
    """
    Core period report builder distinguishing Conducted, Cancelled, Missed, Failed,
    Holiday/Weekly-Off, missing camera records, and actual student absences.
    """
    current = ist_now(now)
    settings = get_teacher_settings(teacher_id)
    threshold = float(settings["attendance_shortage_threshold"])

    all_lectures = list_lectures_for_teacher(teacher_id, now=current)
    lectures = _filter_lectures(
        all_lectures,
        date_from=date_from,
        date_to=date_to,
        class_name=class_name,
        division=division,
        subject=subject,
    )
    lectures.sort(key=lambda l: (l["lecture_date"], l["start_time"], l["id"]))

    roster = list_students_for_teacher(teacher_id, class_name=class_name, division=division)
    roster_map = {}
    for s in roster:
        key = (
            (s["student_name"] or "").strip().lower(),
            (s["class_name"] or "").strip().lower(),
            (s["division"] or "").strip().lower(),
        )
        roster_map[key] = {
            "student_id": s["id"],
            "student_name": s["student_name"],
            "roll_number": s["roll_number"],
            "class_name": s["class_name"],
            "division": s["division"],
            "eligible_lectures": 0,
            "present": 0,
            "on_time": 0,
            "late": 0,
            "approved": 0,
            "absent": 0,
            "needs_review": 0,
            "percentage": None,
            "is_shortage": False,
        }

    subject_map = {}
    daily_map = {}
    lecture_rows = []

    scheduled_count = 0
    conducted_count = 0
    cancelled_count = 0
    missed_count = 0
    failed_count = 0
    running_count = 0

    total_present = 0
    total_on_time = 0
    total_late = 0
    total_approved = 0
    total_absent = 0
    total_needs_review = 0
    total_missing_records = 0

    for lec in lectures:
        eff = lec.get("effective_status") or "Scheduled"
        d_str = lec["lecture_date"]
        subj = lec["subject"]
        s_key = (subj.strip().lower(), lec["class_name"].strip().lower(), lec["division"].strip().lower())
        if s_key not in subject_map:
            subject_map[s_key] = {
                "subject": subj,
                "class_name": lec["class_name"],
                "division": lec["division"],
                "scheduled": 0,
                "conducted": 0,
                "cancelled": 0,
                "missed": 0,
                "failed": 0,
                "present": 0,
                "absent": 0,
                "needs_review": 0,
                "eligible_slots": 0,
                "percentage": None,
            }
        sub_entry = subject_map[s_key]

        day_entry = daily_map.setdefault(d_str, {
            "date": d_str,
            "weekday": DAY_NAMES[datetime.strptime(d_str, "%Y-%m-%d").weekday()],
            "lectures": 0,
            "conducted": 0,
            "cancelled": 0,
            "missed": 0,
            "failed": 0,
            "present": 0,
            "absent": 0,
            "needs_review": 0,
            "missing_records": 0,
            "eligible_slots": 0,
            "is_holiday": False,
            "is_weekly_off": False,
            "off_reason": "",
            "day_status": "Scheduled",
            "rate": None,
        })

        day_entry["lectures"] += 1

        if eff == "Cancelled":
            cancelled_count += 1
            sub_entry["cancelled"] += 1
            day_entry["cancelled"] += 1
            lecture_rows.append({
                "lecture_id": lec["id"],
                "lecture_date": d_str,
                "start_time": lec["start_time"],
                "end_time": lec["end_time"],
                "subject": subj,
                "class_name": lec["class_name"],
                "division": lec["division"],
                "lecture_type": lec.get("lecture_type") or "Theory",
                "status": "Cancelled",
                "status_reason": lec.get("status_reason") or "Cancelled",
                "total_students": 0,
                "present": 0,
                "absent": 0,
                "needs_review": 0,
                "missing_records": 0,
                "rate": None,
            })
            continue

        scheduled_count += 1
        sub_entry["scheduled"] += 1

        view = get_lecture_attendance_view(teacher_id, lec["id"], now=current)
        if not view:
            continue
        summary = view["summary"]

        if eff == "Completed" and summary["attendance_finalized"]:
            conducted_count += 1
            sub_entry["conducted"] += 1
            day_entry["conducted"] += 1

            p_cnt = summary["present"]
            a_cnt = summary["absent"]
            r_cnt = summary["needs_review"]
            t_cnt = summary["total_students"]

            total_present += p_cnt
            total_on_time += summary["on_time"]
            total_late += summary["late"]
            total_approved += summary["approved"]
            total_absent += a_cnt
            total_needs_review += r_cnt

            sub_entry["present"] += p_cnt
            sub_entry["absent"] += a_cnt
            sub_entry["needs_review"] += r_cnt
            sub_entry["eligible_slots"] += t_cnt

            day_entry["present"] += p_cnt
            day_entry["absent"] += a_cnt
            day_entry["needs_review"] += r_cnt
            day_entry["eligible_slots"] += t_cnt

            for rec in view["records"]:
                stu_key = (
                    (rec["student_name"] or "").strip().lower(),
                    lec["class_name"].strip().lower(),
                    lec["division"].strip().lower(),
                )
                stu_stat = roster_map.get(stu_key)
                if stu_stat is None:
                    stu_stat = roster_map.setdefault(stu_key, {
                        "student_id": None,
                        "student_name": rec["student_name"],
                        "roll_number": rec.get("roll_number"),
                        "class_name": lec["class_name"],
                        "division": lec["division"],
                        "eligible_lectures": 0,
                        "present": 0,
                        "on_time": 0,
                        "late": 0,
                        "approved": 0,
                        "absent": 0,
                        "needs_review": 0,
                        "percentage": None,
                        "is_shortage": False,
                    })
                stu_stat["eligible_lectures"] += 1
                st = rec["status"]
                if st in ("Present", "Late", "Approved"):
                    stu_stat["present"] += 1
                    if st == "Present":
                        stu_stat["on_time"] += 1
                    elif st == "Late":
                        stu_stat["late"] += 1
                    else:
                        stu_stat["approved"] += 1
                elif st == "Absent":
                    stu_stat["absent"] += 1
                elif st == "Needs Review":
                    stu_stat["needs_review"] += 1

            lec_rate = round((p_cnt / t_cnt) * 100.0, 1) if t_cnt > 0 else None
            lecture_rows.append({
                "lecture_id": lec["id"],
                "lecture_date": d_str,
                "start_time": lec["start_time"],
                "end_time": lec["end_time"],
                "subject": subj,
                "class_name": lec["class_name"],
                "division": lec["division"],
                "lecture_type": lec.get("lecture_type") or "Theory",
                "status": "Conducted",
                "status_reason": lec.get("status_reason") or "",
                "total_students": t_cnt,
                "present": p_cnt,
                "absent": a_cnt,
                "needs_review": r_cnt,
                "missing_records": 0,
                "rate": lec_rate,
            })
        else:
            # Missed, Failed, Running, or Scheduled: do NOT count unrecorded students as Absent.
            t_cnt = summary["total_students"]
            if eff == "Missed":
                missed_count += 1
                sub_entry["missed"] += 1
                day_entry["missed"] += 1
                total_missing_records += t_cnt
                day_entry["missing_records"] += t_cnt
            elif eff == "Failed":
                failed_count += 1
                sub_entry["failed"] += 1
                day_entry["failed"] += 1
                total_missing_records += t_cnt
                day_entry["missing_records"] += t_cnt
            elif eff == "Running":
                running_count += 1

            lecture_rows.append({
                "lecture_id": lec["id"],
                "lecture_date": d_str,
                "start_time": lec["start_time"],
                "end_time": lec["end_time"],
                "subject": subj,
                "class_name": lec["class_name"],
                "division": lec["division"],
                "lecture_type": lec.get("lecture_type") or "Theory",
                "status": "Missing Record" if eff in ("Missed", "Failed") else eff,
                "status_reason": lec.get("status_reason") or ("No camera attendance recorded" if eff == "Missed" else ""),
                "total_students": t_cnt,
                "present": summary["present"],
                "absent": 0,
                "needs_review": summary["needs_review"],
                "missing_records": t_cnt if eff in ("Missed", "Failed") else 0,
                "rate": None,
            })

    # Inspect each calendar date in [date_from, date_to] for holiday/weekly-off annotations.
    holiday_days = []
    weekly_off_days = []
    for d_str in _iter_dates(date_from, date_to):
        off_info = is_weekly_off_or_holiday(teacher_id, d_str)
        day_entry = daily_map.setdefault(d_str, {
            "date": d_str,
            "weekday": off_info["weekday_name"],
            "lectures": 0,
            "conducted": 0,
            "cancelled": 0,
            "missed": 0,
            "failed": 0,
            "present": 0,
            "absent": 0,
            "needs_review": 0,
            "missing_records": 0,
            "eligible_slots": 0,
            "is_holiday": False,
            "is_weekly_off": False,
            "off_reason": "",
            "day_status": "No Lectures",
            "rate": None,
        })
        day_entry["is_holiday"] = off_info["is_holiday"]
        day_entry["is_weekly_off"] = off_info["is_weekly_off"]
        day_entry["off_reason"] = off_info["reason"]
        if off_info["is_holiday"]:
            holiday_days.append({"date": d_str, "reason": off_info["reason"]})
        if off_info["is_weekly_off"]:
            weekly_off_days.append({"date": d_str, "reason": off_info["weekday_name"]})

        if day_entry["conducted"] > 0:
            day_entry["day_status"] = "Conducted"
            if day_entry["eligible_slots"] > 0:
                day_entry["rate"] = round((day_entry["present"] / day_entry["eligible_slots"]) * 100.0, 1)
        elif off_info["is_holiday"]:
            day_entry["day_status"] = "Holiday"
        elif off_info["is_weekly_off"]:
            day_entry["day_status"] = "Weekly Off"
        elif day_entry["cancelled"] > 0 and day_entry["lectures"] == day_entry["cancelled"]:
            day_entry["day_status"] = "Cancelled"
        elif day_entry["missed"] > 0 or day_entry["failed"] > 0:
            day_entry["day_status"] = "Missed / Failed"
        elif day_entry["lectures"] > 0:
            day_entry["day_status"] = "Scheduled"
        else:
            day_entry["day_status"] = "No Lectures"

    student_summary = []
    for stu in roster_map.values():
        elig = stu["eligible_lectures"]
        if elig > 0:
            pct = round((stu["present"] / elig) * 100.0, 1)
            stu["percentage"] = pct
        stu["attendance_status"] = classify_attendance_status(
            stu["percentage"], elig, threshold
        )
        stu["is_shortage"] = stu["attendance_status"] == "Low attendance"
        student_summary.append(stu)
    student_summary.sort(key=lambda s: (s["roll_number"] or "zzzz", s["student_name"].lower()))

    subject_summary = []
    for sub in subject_map.values():
        if sub["eligible_slots"] > 0:
            sub["percentage"] = round((sub["present"] / sub["eligible_slots"]) * 100.0, 1)
        sub["attendance_status"] = classify_attendance_status(
            sub["percentage"], sub["eligible_slots"], threshold
        )
        subject_summary.append(sub)
    subject_summary.sort(key=lambda s: (s["subject"].lower(), s["class_name"].lower(), s["division"].lower()))

    daily_summary = sorted(daily_map.values(), key=lambda d: d["date"])

    total_eligible_slots = sum(s["eligible_slots"] for s in subject_summary)
    overall_rate = round((total_present / total_eligible_slots) * 100.0, 1) if total_eligible_slots > 0 else None

    return {
        "date_from": date_from,
        "date_to": date_to,
        "threshold": threshold,
        "stats": {
            "scheduled_lectures": scheduled_count,
            "conducted_lectures": conducted_count,
            "cancelled_lectures": cancelled_count,
            "missed_lectures": missed_count,
            "failed_lectures": failed_count,
            "running_lectures": running_count,
            "holiday_days": len(holiday_days),
            "weekly_off_days": len(weekly_off_days),
            "present": total_present,
            "on_time": total_on_time,
            "late": total_late,
            "approved": total_approved,
            "absent": total_absent,
            "needs_review": total_needs_review,
            "missing_records": total_missing_records,
            "eligible_slots": total_eligible_slots,
            "attendance_rate": overall_rate,
        },
        "holiday_days": holiday_days,
        "weekly_off_days": weekly_off_days,
        "daily_summary": daily_summary,
        "subject_summary": subject_summary,
        "student_summary": student_summary,
        "lectures": lecture_rows,
    }


def _validate_iso_date(value, label="Date"):
    text = str(value).strip()
    if len(text) != 10:
        raise ValueError(f"{label} must be a valid YYYY-MM-DD date.")
    try:
        return datetime.strptime(text, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"{label} must be a valid YYYY-MM-DD date.") from exc


def _validate_date_range(date_from, date_to):
    d_from = _validate_iso_date(date_from, "From date") if date_from else None
    d_to = _validate_iso_date(date_to, "To date") if date_to else None
    if d_from and d_to and d_to < d_from:
        raise ValueError("'To' date must be on or after 'From' date.")
    return d_from, d_to


def get_weekly_report(
    teacher_id,
    week_start=None,
    date_from=None,
    date_to=None,
    class_name=None,
    division=None,
    subject=None,
    now=None,
):
    current = ist_now(now)
    if date_from or date_to:
        d_from, d_to = _validate_date_range(date_from, date_to)
        if not d_from:
            d_from = d_to
        if not d_to:
            d_to = d_from
    elif week_start:
        clean_ws = _validate_iso_date(week_start, "Week start date")
        start_dt = datetime.strptime(clean_ws, "%Y-%m-%d")
        d_from = start_dt.strftime("%Y-%m-%d")
        d_to = (start_dt + timedelta(days=6)).strftime("%Y-%m-%d")
    else:
        monday = current - timedelta(days=current.weekday())
        d_from = monday.strftime("%Y-%m-%d")
        d_to = (monday + timedelta(days=6)).strftime("%Y-%m-%d")
    return _build_period_report(
        teacher_id=teacher_id,
        date_from=d_from,
        date_to=d_to,
        class_name=class_name,
        division=division,
        subject=subject,
        now=current,
    )


def get_monthly_report(
    teacher_id,
    year=None,
    month=None,
    class_name=None,
    division=None,
    subject=None,
    now=None,
):
    current = ist_now(now)
    try:
        y = int(current.year if year is None or str(year).strip() == "" else year)
    except (TypeError, ValueError) as exc:
        raise ValueError("Year must be a valid integer between 2000 and 2100.") from exc
    try:
        m = int(current.month if month is None or str(month).strip() == "" else month)
    except (TypeError, ValueError) as exc:
        raise ValueError("Month must be a valid integer between 1 and 12.") from exc
    if y < 2000 or y > 2100:
        raise ValueError("Year must be between 2000 and 2100.")
    if m < 1 or m > 12:
        raise ValueError("Month must be between 1 and 12.")
    d_from, d_to = _month_bounds(y, m)
    report = _build_period_report(
        teacher_id=teacher_id,
        date_from=d_from,
        date_to=d_to,
        class_name=class_name,
        division=division,
        subject=subject,
        now=current,
    )
    report["year"] = y
    report["month"] = m
    report["month_label"] = datetime(y, m, 1).strftime("%B %Y")
    return report


def get_student_wise_report(
    teacher_id,
    student_id=None,
    search=None,
    date_from=None,
    date_to=None,
    class_name=None,
    division=None,
    now=None,
):
    current = ist_now(now)
    date_from, date_to = _validate_date_range(date_from, date_to)
    settings = get_teacher_settings(teacher_id)
    threshold = float(settings["attendance_shortage_threshold"])

    roster = list_students_for_teacher(teacher_id, class_name=class_name, division=division)
    q = (search or "").strip().lower()
    if q:
        roster = [
            s for s in roster
            if q in (s["student_name"] or "").lower()
            or (s.get("roll_number") and q in s["roll_number"].lower())
        ]

    summaries = []
    for stu in roster:
        s_rep = get_student_attendance_summary(
            teacher_id,
            stu["id"],
            date_from=date_from,
            date_to=date_to,
            threshold=threshold,
            now=current,
        )
        if s_rep:
            summaries.append(s_rep)

    selected_detail = None
    if student_id is not None:
        selected_detail = next((x for x in summaries if x["student"]["id"] == int(student_id)), None)
        if selected_detail is None:
            selected_detail = get_student_attendance_summary(
                teacher_id, int(student_id), date_from=date_from, date_to=date_to, threshold=threshold, now=current
            )
    elif len(summaries) == 1:
        selected_detail = summaries[0]
    elif summaries:
        selected_detail = summaries[0]

    return {
        "threshold": threshold,
        "date_from": date_from or "",
        "date_to": date_to or "",
        "students": summaries,
        "selected_student": selected_detail,
        "shortage_count": sum(1 for x in summaries if x["is_shortage"]),
    }


def get_subject_wise_report(
    teacher_id,
    subject=None,
    date_from=None,
    date_to=None,
    class_name=None,
    division=None,
    now=None,
):
    current = ist_now(now)
    date_from, date_to = _validate_date_range(date_from, date_to)
    lectures = list_lectures_for_teacher(teacher_id, now=current)
    all_subjects = sorted({l["subject"] for l in lectures if l.get("subject")}, key=str.lower)

    if not date_from or not date_to:
        if lectures:
            dates = [l["lecture_date"] for l in lectures]
            date_from = date_from or min(dates)
            date_to = date_to or max(dates)
        else:
            today_str = current.strftime("%Y-%m-%d")
            date_from = date_from or today_str
            date_to = date_to or today_str

    period = _build_period_report(
        teacher_id=teacher_id,
        date_from=date_from,
        date_to=date_to,
        class_name=class_name,
        division=division,
        subject=subject,
        now=current,
    )
    period["available_subjects"] = all_subjects
    period["selected_subject"] = subject or ""
    return period


def get_low_attendance_alerts(
    teacher_id,
    threshold=None,
    class_name=None,
    division=None,
    date_from=None,
    date_to=None,
    now=None,
):
    """
    Compute overall and subject-wise low-attendance alerts from actual finalized
    Completed lecture attendance records only.
    - Excludes Cancelled, Missed, Failed, Scheduled, Running lectures and holidays/weekly-offs.
    - Handles students with zero eligible lectures safely ('No eligible lectures', never 0%).
    - Returns a deterministic SHA-256 fingerprint so repeated dashboard refreshes
      do not emit duplicate alerts unless underlying attendance data or threshold changes.
    """
    current = ist_now(now)
    if threshold is None:
        settings = get_teacher_settings(teacher_id)
        thr = round(float(settings["attendance_shortage_threshold"]), 1)
    else:
        thr = round(float(threshold), 1)

    roster = list_students_for_teacher(teacher_id, class_name=class_name, division=division)
    lectures = list_lectures_for_teacher(
        teacher_id,
        class_name=class_name,
        division=division,
        now=current,
    )

    student_buckets = {}
    by_key = {}
    for stu in roster:
        s_key = (
            (stu["student_name"] or "").strip().lower(),
            (stu["class_name"] or "").strip().lower(),
            (stu["division"] or "").strip().lower(),
        )
        bucket = {
            "student_id": stu["id"],
            "student_name": stu["student_name"],
            "roll_number": stu.get("roll_number") or "",
            "class_name": stu["class_name"],
            "division": stu["division"],
            "eligible_lectures": 0,
            "present": 0,
            "subjects": {},
        }
        student_buckets[stu["id"]] = bucket
        by_key[s_key] = bucket

    for lec in lectures:
        if date_from and lec["lecture_date"] < date_from:
            continue
        if date_to and lec["lecture_date"] > date_to:
            continue
        if (lec.get("effective_status") or "Scheduled") != "Completed":
            continue

        view = get_lecture_attendance_view(teacher_id, lec["id"], now=current)
        if not view or not view["summary"]["attendance_finalized"]:
            continue

        lec_cls = (lec["class_name"] or "").strip().lower()
        lec_div = (lec["division"] or "").strip().lower()
        subj_name = (lec.get("subject") or "").strip() or "General"
        subj_key = subj_name.lower()

        for rec in view["records"]:
            s_key = (
                (rec["student_name"] or "").strip().lower(),
                lec_cls,
                lec_div,
            )
            bucket = by_key.get(s_key)
            if bucket is None:
                continue

            bucket["eligible_lectures"] += 1
            sub_stat = bucket["subjects"].setdefault(
                subj_key,
                {
                    "subject": subj_name,
                    "eligible_lectures": 0,
                    "present": 0,
                },
            )
            sub_stat["eligible_lectures"] += 1

            if rec["status"] in ("Present", "Late", "Approved"):
                bucket["present"] += 1
                sub_stat["present"] += 1

    overall_alerts = []
    subject_alerts = []
    status_counts = {
        "Low attendance": 0,
        "At threshold": 0,
        "Normal": 0,
        "No eligible lectures": 0,
    }

    for bucket in student_buckets.values():
        elig = bucket["eligible_lectures"]
        pres = bucket["present"]
        pct = round((pres / elig) * 100.0, 1) if elig > 0 else None
        status = classify_attendance_status(pct, elig, thr)
        status_counts[status] = status_counts.get(status, 0) + 1

        if status == "Low attendance":
            overall_alerts.append({
                "alert_key": f"overall:{bucket['student_id']}",
                "scope": "overall",
                "student_id": bucket["student_id"],
                "student_name": bucket["student_name"],
                "roll_number": bucket["roll_number"],
                "class_name": bucket["class_name"],
                "division": bucket["division"],
                "subject": None,
                "attended": pres,
                "eligible_lectures": elig,
                "percentage": pct,
                "threshold": thr,
                "status": status,
            })

        for sub_stat in bucket["subjects"].values():
            s_elig = sub_stat["eligible_lectures"]
            s_pres = sub_stat["present"]
            s_pct = round((s_pres / s_elig) * 100.0, 1) if s_elig > 0 else None
            s_status = classify_attendance_status(s_pct, s_elig, thr)
            if s_status == "Low attendance":
                subject_alerts.append({
                    "alert_key": f"subject:{bucket['student_id']}:{sub_stat['subject'].lower()}",
                    "scope": "subject",
                    "student_id": bucket["student_id"],
                    "student_name": bucket["student_name"],
                    "roll_number": bucket["roll_number"],
                    "class_name": bucket["class_name"],
                    "division": bucket["division"],
                    "subject": sub_stat["subject"],
                    "attended": s_pres,
                    "eligible_lectures": s_elig,
                    "percentage": s_pct,
                    "threshold": thr,
                    "status": s_status,
                })

    overall_alerts.sort(
        key=lambda a: (a["percentage"] if a["percentage"] is not None else 999.0, a["roll_number"] or "zzzz", a["student_name"].lower())
    )
    subject_alerts.sort(
        key=lambda a: (
            a["percentage"] if a["percentage"] is not None else 999.0,
            (a["subject"] or "").lower(),
            a["roll_number"] or "zzzz",
            a["student_name"].lower(),
        )
    )
    all_alerts = overall_alerts + subject_alerts

    fp_payload = {
        "threshold": thr,
        "status_counts": status_counts,
        "alerts": [
            [
                a["alert_key"],
                a["attended"],
                a["eligible_lectures"],
                a["percentage"],
                a["status"],
            ]
            for a in sorted(all_alerts, key=lambda x: x["alert_key"])
        ],
    }
    fingerprint = hashlib.sha256(
        json.dumps(fp_payload, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]

    return {
        "threshold": thr,
        "fingerprint": fingerprint,
        "total_students": len(roster),
        "overall_alert_count": len(overall_alerts),
        "subject_alert_count": len(subject_alerts),
        "total_alert_count": len(all_alerts),
        "status_counts": status_counts,
        "overall_alerts": overall_alerts,
        "subject_alerts": subject_alerts,
        "alerts": all_alerts,
    }


def get_dashboard_analytics(teacher_id, running_lecture_id=None, now=None):
    """Build rich, non-fabricated analytics for the Teacher/Admin dashboard."""
    current = ist_now(now)
    today_iso = current.strftime("%Y-%m-%d")
    now_hhmm = current.strftime("%H:%M")

    settings = get_teacher_settings(teacher_id)
    threshold = float(settings["attendance_shortage_threshold"])
    today_off = is_weekly_off_or_holiday(teacher_id, today_iso)

    all_lectures = list_lectures_for_teacher(teacher_id, running_lecture_id=running_lecture_id, now=current)
    today_lectures = [l for l in all_lectures if l["lecture_date"] == today_iso]
    today_lectures.sort(key=lambda l: (l["start_time"], l["id"]))

    current_lecture = next(
        (l for l in today_lectures if l["id"] == running_lecture_id or is_lecture_active_now(l, current)),
        None,
    )
    next_lecture = next(
        (
            l for l in today_lectures
            if l.get("effective_status") != "Cancelled"
            and l["start_time"] > now_hhmm
            and (current_lecture is None or l["id"] != current_lecture["id"])
        ),
        None,
    )
    if next_lecture is None:
        future_lecs = [
            l for l in all_lectures
            if l["lecture_date"] > today_iso and l.get("effective_status") != "Cancelled"
        ]
        future_lecs.sort(key=lambda l: (l["lecture_date"], l["start_time"], l["id"]))
        next_lecture = future_lecs[0] if future_lecs else None

    # Daily attendance summary across today's conducted/running lectures
    today_present = 0
    today_absent = 0
    today_review = 0
    for lec in today_lectures:
        if lec.get("effective_status") == "Cancelled":
            continue
        v = get_lecture_attendance_view(teacher_id, lec["id"], now=current, running_lecture_id=running_lecture_id)
        if v:
            today_present += v["summary"]["present"]
            today_absent += v["summary"]["absent"]
            today_review += v["summary"]["needs_review"]

    # 7-day weekly attendance trend chart ending today
    week_start = (current - timedelta(days=6)).strftime("%Y-%m-%d")
    weekly_rep = _build_period_report(teacher_id, week_start, today_iso, now=current)
    weekly_chart = []
    for day in weekly_rep["daily_summary"]:
        dt_obj = datetime.strptime(day["date"], "%Y-%m-%d")
        weekly_chart.append({
            "date": day["date"],
            "label": dt_obj.strftime("%a %d"),
            "weekday": day["weekday"][:3],
            "present": day["present"],
            "absent": day["absent"],
            "needs_review": day["needs_review"],
            "conducted": day["conducted"],
            "day_status": day["day_status"],
            "rate": day["rate"],
            "is_off": day["is_holiday"] or day["is_weekly_off"],
            "off_reason": day["off_reason"],
        })

    # Recent attendance activity from DB
    with _db_cursor() as connection:
        recent_rows = connection.execute(
            """
            SELECT a.student_name, a.attendance_date, a.attendance_time,
                   a.last_seen_time, a.session_name,
                   l.subject, l.class_name, l.division, l.start_time
            FROM attendance a
            JOIN lectures l ON a.lecture_id = l.id
            WHERE l.teacher_id = ?
            ORDER BY a.attendance_date DESC, COALESCE(a.last_seen_time, a.attendance_time) DESC, a.id DESC
            LIMIT 10
            """,
            (teacher_id,),
        ).fetchall()
    recent_activity = [dict(r) for r in recent_rows]

    all_students = list_students_for_teacher(teacher_id)
    low_attendance_alerts = get_low_attendance_alerts(
        teacher_id, threshold=threshold, now=current
    )
    low_attendance_count = low_attendance_alerts["overall_alert_count"]
    smart_overview = get_smart_classroom_analytics(
        teacher_id,
        date_from=week_start,
        date_to=today_iso,
        running_lecture_id=running_lecture_id,
        now=current,
    )["summary"]

    return {
        "total_registered_students": len(all_students),
        "today_off": today_off,
        "current_lecture": current_lecture,
        "next_lecture": next_lecture,
        "today_summary": {
            "lectures_total": len([l for l in today_lectures if l.get("effective_status") != "Cancelled"]),
            "present": today_present,
            "absent": today_absent,
            "needs_review": today_review,
        },
        "weekly_chart": weekly_chart,
        "recent_activity": recent_activity,
        "low_attendance_count": low_attendance_count,
        "low_attendance_subject_count": low_attendance_alerts["subject_alert_count"],
        "low_attendance_alerts": low_attendance_alerts,
        "shortage_threshold": threshold,
        "smart_classroom": smart_overview,
    }


def _compute_minutes_between(start_str, end_str, fmt="%Y-%m-%d %H:%M:%S"):
    if not start_str or not end_str:
        return None
    try:
        s_dt = datetime.strptime(str(start_str).strip(), fmt)
        e_dt = datetime.strptime(str(end_str).strip(), fmt)
        secs = (e_dt - s_dt).total_seconds()
        if secs < 0:
            return None
        return round(secs / 60.0, 1)
    except ValueError:
        return None


def get_smart_classroom_analytics(
    teacher_id,
    date_from=None,
    date_to=None,
    class_name=None,
    division=None,
    subject=None,
    lecture_id=None,
    running_lecture_id=None,
    live_camera_status=None,
    now=None,
):
    """
    Compute Smart Classroom Analytics from actual stored database records and
    reliably tracked session/camera telemetry without fabricating historical data.
    """
    current = ist_now(now)
    d_from, d_to = _validate_date_range(date_from, date_to)
    clean_class = (class_name or "").strip() or None
    clean_div = (division or "").strip() or None
    clean_subject = (subject or "").strip() or None
    parsed_lecture_id = int(lecture_id) if lecture_id is not None and str(lecture_id).strip() != "" else None

    all_teacher_lectures = list_lectures_for_teacher(
        teacher_id,
        running_lecture_id=running_lecture_id,
        now=current,
    )

    available_classes = sorted({(l.get("class_name") or "").strip() for l in all_teacher_lectures if l.get("class_name")}, key=str.lower)
    available_divisions = sorted({(l.get("division") or "").strip() for l in all_teacher_lectures if l.get("division")}, key=str.lower)
    available_subjects = sorted({(l.get("subject") or "").strip() for l in all_teacher_lectures if l.get("subject")}, key=str.lower)
    available_lectures = [
        {
            "id": l["id"],
            "lecture_date": l["lecture_date"],
            "start_time": l["start_time"],
            "end_time": l["end_time"],
            "subject": l["subject"],
            "class_name": l["class_name"],
            "division": l["division"],
            "effective_status": l.get("effective_status") or "Scheduled",
        }
        for l in all_teacher_lectures
    ]

    filtered = _filter_lectures(
        all_teacher_lectures,
        date_from=d_from,
        date_to=d_to,
        class_name=clean_class,
        division=clean_div,
        subject=clean_subject,
    )
    if parsed_lecture_id is not None:
        filtered = [l for l in filtered if l["id"] == parsed_lecture_id]

    filtered.sort(key=lambda l: (l["lecture_date"], l["start_time"], l["id"]))

    # Batch-query camera-recognized students, unknown-face captures, and camera audit logs
    # using parameterized SQL scoped to teacher_id.
    cam_recognized_by_lecture = {}
    distinct_recognized_overall = set()
    unknown_stats_by_lecture = {}
    camera_logs_by_lecture = {}

    lecture_ids = [int(l["id"]) for l in filtered]
    if lecture_ids:
        placeholders = ",".join("?" for _ in lecture_ids)
        with _db_cursor() as connection:
            att_rows = connection.execute(
                f"""
                SELECT a.lecture_id, LOWER(TRIM(a.student_name)) AS norm_name
                FROM attendance a
                JOIN lectures l ON a.lecture_id = l.id
                WHERE l.teacher_id = ?
                  AND a.lecture_id IN ({placeholders})
                  AND TRIM(COALESCE(a.student_name, '')) != ''
                """,
                [teacher_id, *lecture_ids],
            ).fetchall()
            for r in att_rows:
                lid = int(r["lecture_id"])
                nm = r["norm_name"]
                cam_recognized_by_lecture.setdefault(lid, set()).add(nm)
                distinct_recognized_overall.add(nm)

            unk_rows = connection.execute(
                f"""
                SELECT lecture_id,
                       COUNT(*) AS total_cnt,
                       SUM(CASE WHEN review_status = 'Pending' THEN 1 ELSE 0 END) AS pending_cnt,
                       SUM(CASE WHEN review_status = 'Matched' THEN 1 ELSE 0 END) AS matched_cnt,
                       SUM(CASE WHEN review_status = 'Dismissed' THEN 1 ELSE 0 END) AS dismissed_cnt
                FROM unknown_faces
                WHERE teacher_id = ?
                  AND lecture_id IN ({placeholders})
                GROUP BY lecture_id
                """,
                [teacher_id, *lecture_ids],
            ).fetchall()
            for r in unk_rows:
                unknown_stats_by_lecture[int(r["lecture_id"])] = {
                    "total": int(r["total_cnt"] or 0),
                    "pending": int(r["pending_cnt"] or 0),
                    "matched": int(r["matched_cnt"] or 0),
                    "dismissed": int(r["dismissed_cnt"] or 0),
                }

            cam_rows = connection.execute(
                f"""
                SELECT entity_id AS lecture_id,
                       SUM(CASE WHEN action_type = 'camera_reconnecting' THEN 1 ELSE 0 END) AS reconnecting_cnt,
                       SUM(CASE WHEN action_type = 'camera_recovered' THEN 1 ELSE 0 END) AS recovered_cnt,
                       SUM(CASE WHEN action_type IN ('camera_stream_issue', 'camera_open_failed') THEN 1 ELSE 0 END) AS failure_cnt,
                       COUNT(*) AS total_events
                FROM audit_logs
                WHERE teacher_id = ?
                  AND entity_type = 'camera'
                  AND entity_id IN ({placeholders})
                GROUP BY entity_id
                """,
                [teacher_id, *lecture_ids],
            ).fetchall()
            for r in cam_rows:
                camera_logs_by_lecture[int(r["lecture_id"])] = {
                    "reconnecting": int(r["reconnecting_cnt"] or 0),
                    "recovered": int(r["recovered_cnt"] or 0),
                    "failures": int(r["failure_cnt"] or 0),
                    "total_events": int(r["total_events"] or 0),
                }

    sessions = []
    daily_buckets = {}
    weekly_buckets = {}

    conducted_sessions = 0
    cancelled_sessions = 0
    missed_sessions = 0
    failed_sessions = 0
    tracked_recognition_sessions = 0
    total_recognition_events = 0
    total_unique_recognized_sum = 0
    total_unknown_captures = 0
    total_unknown_pending = 0
    total_final_attendance = 0
    total_eligible_slots = 0
    tracked_camera_sessions = 0
    total_camera_failures = 0
    total_recovery_attempts = 0
    total_recoveries_succeeded = 0

    for lec in filtered:
        lid = int(lec["id"])
        eff_status = lec.get("effective_status") or "Scheduled"
        if eff_status in ("Completed", "Running"):
            conducted_sessions += 1
        elif eff_status == "Cancelled":
            cancelled_sessions += 1
        elif eff_status == "Missed":
            missed_sessions += 1
        elif eff_status == "Failed":
            failed_sessions += 1

        view = get_lecture_attendance_view(
            teacher_id, lid, now=current, running_lecture_id=running_lecture_id
        )
        v_sum = view["summary"] if view else {
            "total_students": 0,
            "present": 0,
            "on_time": 0,
            "late": 0,
            "approved": 0,
            "absent": 0,
            "pending": 0,
            "needs_review": 0,
            "unknown_faces": 0,
            "unknown_pending": 0,
            "attendance_finalized": False,
        }

        unique_recognized = len(cam_recognized_by_lecture.get(lid, set()))
        raw_rec_events = lec.get("recognition_events_count")
        rec_tracked = raw_rec_events is not None
        rec_events = int(raw_rec_events) if rec_tracked else None

        unk = unknown_stats_by_lecture.get(
            lid,
            {
                "total": int(v_sum.get("unknown_faces") or 0),
                "pending": int(v_sum.get("unknown_pending") or 0),
                "matched": 0,
                "dismissed": 0,
            },
        )
        final_att = int(v_sum.get("present") or 0) if eff_status != "Cancelled" else 0
        finalized = bool(v_sum.get("attendance_finalized"))
        eligible_slots = (final_att + int(v_sum.get("absent") or 0)) if finalized else 0

        sched_dur = _compute_minutes_between(lec.get("start_time"), lec.get("end_time"), fmt="%H:%M")
        actual_dur = _compute_minutes_between(lec.get("last_started_at"), lec.get("last_ended_at"), fmt="%Y-%m-%d %H:%M:%S")

        cam_audit = camera_logs_by_lecture.get(lid)
        is_running_here = (
            running_lecture_id is not None
            and lid == int(running_lecture_id)
            and isinstance(live_camera_status, dict)
        )
        db_health_status = lec.get("camera_health_status")
        db_recovery = lec.get("camera_recovery_attempts")
        db_failures = lec.get("camera_failure_count")

        camera_health_available = bool(
            is_running_here
            or db_health_status is not None
            or db_recovery is not None
            or db_failures is not None
            or cam_audit is not None
            or eff_status == "Failed"
        )

        if camera_health_available:
            rec_attempts = max(
                int(db_recovery or 0),
                int(cam_audit["reconnecting"] if cam_audit else 0),
                int(live_camera_status.get("reconnect_attempts", 0) if is_running_here else 0),
            )
            cam_fails = max(
                int(db_failures or 0),
                int(cam_audit["failures"] if cam_audit else 0),
                1 if eff_status == "Failed" else 0,
            )
            rec_ok = max(
                int(cam_audit["recovered"] if cam_audit else 0),
                int(live_camera_status.get("recovery_count", 0) if is_running_here else 0),
            )
            if is_running_here:
                cam_health_label = live_camera_status.get("camera_health") or "Connected"
            elif db_health_status:
                cam_health_label = db_health_status
            elif eff_status == "Failed":
                cam_health_label = "Error"
            elif rec_ok > 0:
                cam_health_label = "Recovered"
            else:
                cam_health_label = "Recorded"
        else:
            rec_attempts = None
            cam_fails = None
            rec_ok = None
            cam_health_label = None

        att_rate = round((final_att / eligible_slots) * 100.0, 1) if eligible_slots > 0 else None

        session_item = {
            "lecture_id": lid,
            "lecture_date": lec["lecture_date"],
            "start_time": lec["start_time"],
            "end_time": lec["end_time"],
            "subject": lec["subject"],
            "class_name": lec["class_name"],
            "division": lec["division"],
            "lecture_type": lec.get("lecture_type") or "Theory",
            "is_extra": bool(lec.get("is_extra")),
            "effective_status": eff_status,
            "recognition_events": rec_events,
            "recognition_events_tracked": rec_tracked,
            "unique_students_recognized": unique_recognized,
            "unknown_captures": unk["total"],
            "unknown_pending": unk["pending"],
            "unknown_matched": unk["matched"],
            "unknown_dismissed": unk["dismissed"],
            "final_attendance": final_att,
            "on_time_count": int(v_sum.get("on_time") or 0),
            "late_count": int(v_sum.get("late") or 0),
            "approved_count": int(v_sum.get("approved") or 0),
            "absent_count": int(v_sum.get("absent") or 0),
            "pending_count": int(v_sum.get("pending") or 0),
            "needs_review_count": int(v_sum.get("needs_review") or 0),
            "total_students": int(v_sum.get("total_students") or 0),
            "attendance_finalized": finalized,
            "attendance_rate": att_rate,
            "session_started_at": lec.get("last_started_at"),
            "session_ended_at": lec.get("last_ended_at"),
            "scheduled_duration_minutes": sched_dur,
            "actual_duration_minutes": actual_dur,
            "camera_health_available": camera_health_available,
            "camera_health_status": cam_health_label,
            "recovery_attempts": rec_attempts,
            "camera_failures": cam_fails,
            "recoveries_succeeded": rec_ok,
        }
        sessions.append(session_item)

        if rec_tracked:
            tracked_recognition_sessions += 1
            total_recognition_events += rec_events
        total_unique_recognized_sum += unique_recognized
        total_unknown_captures += unk["total"]
        total_unknown_pending += unk["pending"]
        total_final_attendance += final_att
        total_eligible_slots += eligible_slots
        if camera_health_available:
            tracked_camera_sessions += 1
            total_camera_failures += cam_fails
            total_recovery_attempts += rec_attempts
            total_recoveries_succeeded += rec_ok

        # Daily aggregation
        d_str = lec["lecture_date"]
        d_b = daily_buckets.setdefault(
            d_str,
            {
                "date": d_str,
                "label": datetime.strptime(d_str, "%Y-%m-%d").strftime("%d %b"),
                "sessions_count": 0,
                "unique_recognized": 0,
                "final_attendance": 0,
                "eligible_slots": 0,
                "unknown_captures": 0,
                "recognition_events": 0,
                "tracked_recognition_sessions": 0,
                "camera_failures": 0,
                "recovery_attempts": 0,
                "tracked_camera_sessions": 0,
            },
        )
        d_b["sessions_count"] += 1
        d_b["unique_recognized"] += unique_recognized
        d_b["final_attendance"] += final_att
        d_b["eligible_slots"] += eligible_slots
        d_b["unknown_captures"] += unk["total"]
        if rec_tracked:
            d_b["tracked_recognition_sessions"] += 1
            d_b["recognition_events"] += rec_events
        if camera_health_available:
            d_b["tracked_camera_sessions"] += 1
            d_b["camera_failures"] += cam_fails
            d_b["recovery_attempts"] += rec_attempts

        # Weekly aggregation (Monday..Sunday)
        dt_obj = datetime.strptime(d_str, "%Y-%m-%d")
        wk_start_dt = dt_obj - timedelta(days=dt_obj.weekday())
        wk_end_dt = wk_start_dt + timedelta(days=6)
        wk_key = wk_start_dt.strftime("%Y-%m-%d")
        w_b = weekly_buckets.setdefault(
            wk_key,
            {
                "week_start": wk_key,
                "week_end": wk_end_dt.strftime("%Y-%m-%d"),
                "label": f"{wk_start_dt.strftime('%d %b')}–{wk_end_dt.strftime('%d %b')}",
                "sessions_count": 0,
                "unique_recognized": 0,
                "final_attendance": 0,
                "eligible_slots": 0,
                "unknown_captures": 0,
                "recognition_events": 0,
                "tracked_recognition_sessions": 0,
                "camera_failures": 0,
                "recovery_attempts": 0,
                "tracked_camera_sessions": 0,
            },
        )
        w_b["sessions_count"] += 1
        w_b["unique_recognized"] += unique_recognized
        w_b["final_attendance"] += final_att
        w_b["eligible_slots"] += eligible_slots
        w_b["unknown_captures"] += unk["total"]
        if rec_tracked:
            w_b["tracked_recognition_sessions"] += 1
            w_b["recognition_events"] += rec_events
        if camera_health_available:
            w_b["tracked_camera_sessions"] += 1
            w_b["camera_failures"] += cam_fails
            w_b["recovery_attempts"] += rec_attempts

    daily_trends = []
    for k in sorted(daily_buckets):
        b = daily_buckets[k]
        daily_trends.append({
            "date": b["date"],
            "label": b["label"],
            "sessions_count": b["sessions_count"],
            "unique_recognized": b["unique_recognized"],
            "final_attendance": b["final_attendance"],
            "unknown_captures": b["unknown_captures"],
            "recognition_events": b["recognition_events"] if b["tracked_recognition_sessions"] > 0 else None,
            "tracked_recognition_sessions": b["tracked_recognition_sessions"],
            "camera_failures": b["camera_failures"] if b["tracked_camera_sessions"] > 0 else None,
            "recovery_attempts": b["recovery_attempts"] if b["tracked_camera_sessions"] > 0 else None,
            "tracked_camera_sessions": b["tracked_camera_sessions"],
            "attendance_rate": round((b["final_attendance"] / b["eligible_slots"]) * 100.0, 1) if b["eligible_slots"] > 0 else None,
        })

    weekly_trends = []
    for k in sorted(weekly_buckets):
        b = weekly_buckets[k]
        weekly_trends.append({
            "week_start": b["week_start"],
            "week_end": b["week_end"],
            "label": b["label"],
            "sessions_count": b["sessions_count"],
            "unique_recognized": b["unique_recognized"],
            "final_attendance": b["final_attendance"],
            "unknown_captures": b["unknown_captures"],
            "recognition_events": b["recognition_events"] if b["tracked_recognition_sessions"] > 0 else None,
            "tracked_recognition_sessions": b["tracked_recognition_sessions"],
            "camera_failures": b["camera_failures"] if b["tracked_camera_sessions"] > 0 else None,
            "recovery_attempts": b["recovery_attempts"] if b["tracked_camera_sessions"] > 0 else None,
            "tracked_camera_sessions": b["tracked_camera_sessions"],
            "attendance_rate": round((b["final_attendance"] / b["eligible_slots"]) * 100.0, 1) if b["eligible_slots"] > 0 else None,
        })

    overall_rate = (
        round((total_final_attendance / total_eligible_slots) * 100.0, 1)
        if total_eligible_slots > 0
        else None
    )

    untracked_rec = len(sessions) - tracked_recognition_sessions
    missing_cam = len(sessions) - tracked_camera_sessions
    data_notes = [
        "Face recognition events and unique camera matches are tracked separately from final recorded attendance (which includes approved exception reviews and manual corrections).",
    ]
    if untracked_rec > 0:
        data_notes.append(
            f"Historical recognition event counts were not recorded for {untracked_rec} session(s); those sessions display 'Not tracked' instead of invented counts."
        )
    if missing_cam > 0:
        data_notes.append(
            f"Historical camera health telemetry was not recorded for {missing_cam} session(s); missing camera history is marked 'Not recorded'."
        )

    return {
        "filters": {
            "date_from": d_from or "",
            "date_to": d_to or "",
            "class_name": clean_class or "",
            "division": clean_div or "",
            "subject": clean_subject or "",
            "lecture_id": parsed_lecture_id,
        },
        "filter_options": {
            "classes": available_classes,
            "divisions": available_divisions,
            "subjects": available_subjects,
            "lectures": available_lectures,
        },
        "summary": {
            "total_sessions": len(sessions),
            "conducted_sessions": conducted_sessions,
            "cancelled_sessions": cancelled_sessions,
            "missed_sessions": missed_sessions,
            "failed_sessions": failed_sessions,
            "tracked_recognition_sessions": tracked_recognition_sessions,
            "total_recognition_events": total_recognition_events if tracked_recognition_sessions > 0 else None,
            "total_unique_students_recognized": total_unique_recognized_sum,
            "distinct_students_recognized_overall": len(distinct_recognized_overall),
            "total_unknown_captures": total_unknown_captures,
            "total_unknown_pending": total_unknown_pending,
            "total_final_attendance": total_final_attendance,
            "total_eligible_slots": total_eligible_slots,
            "overall_attendance_rate": overall_rate,
            "tracked_camera_health_sessions": tracked_camera_sessions,
            "total_camera_failures": total_camera_failures if tracked_camera_sessions > 0 else None,
            "total_recovery_attempts": total_recovery_attempts if tracked_camera_sessions > 0 else None,
            "total_recoveries_succeeded": total_recoveries_succeeded if tracked_camera_sessions > 0 else None,
        },
        "sessions": list(reversed(sessions)),  # Newest sessions first for display
        "daily_trends": daily_trends,
        "weekly_trends": weekly_trends,
        "data_notes": data_notes,
    }


def _clean_text_filter(value, label="Filter", max_len=160):
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if len(text) > max_len or any(ord(ch) < 32 for ch in text):
        raise ValueError(f"{label} contains an invalid value.")
    return text


def _iter_months(date_from, date_to):
    start_dt = datetime.strptime(date_from[:7] + "-01", "%Y-%m-%d")
    end_dt = datetime.strptime(date_to[:7] + "-01", "%Y-%m-%d")
    months = []
    cur = start_dt
    while cur <= end_dt and len(months) < 60:
        months.append(cur.strftime("%Y-%m"))
        if cur.month == 12:
            cur = cur.replace(year=cur.year + 1, month=1, day=1)
        else:
            cur = cur.replace(month=cur.month + 1, day=1)
    return months


def _evaluate_day_off_cached(date_str, weekly_off_days, holidays_list):
    """Exact replica of attendance_db.is_weekly_off_or_holiday using preloaded data."""
    dt = datetime.strptime(date_str, "%Y-%m-%d")
    weekday = dt.weekday()
    is_weekly_off = weekday in weekly_off_days
    matching = [h for h in holidays_list if h["start_date"] <= date_str <= h["end_date"]]

    special_working = [
        h for h in matching
        if int(h.get("is_working_day") or 0) == 1
        or (h.get("holiday_type") or "") == "Special Working Day"
    ]
    non_working = [
        h for h in matching
        if h not in special_working
        and (
            (h.get("holiday_type") or "") in NON_WORKING_HOLIDAY_TYPES
            or (h.get("holiday_type") or "") not in ("College Event", "Special Working Day")
        )
    ]
    event_only = [
        h for h in matching
        if (h.get("holiday_type") or "") == "College Event" and h not in special_working
    ]

    is_holiday_off = len(non_working) > 0
    is_special_working = len(special_working) > 0
    is_off = False if is_special_working else (is_holiday_off or is_weekly_off)

    reasons = []
    if is_special_working:
        reasons.append("Special Working Day: " + ", ".join(h["name"] for h in special_working))
    if is_holiday_off:
        reasons.append(", ".join(h["name"] for h in non_working))
    if is_weekly_off and not is_special_working:
        reasons.append(f"Weekly Off ({DAY_NAMES[weekday]})")
    if event_only and not is_off:
        reasons.append("Event: " + ", ".join(h["name"] for h in event_only))

    return {
        "weekday": weekday,
        "weekday_name": DAY_NAMES[weekday],
        "is_off": is_off,
        "is_weekly_off": is_weekly_off and not is_special_working,
        "is_holiday": is_holiday_off,
        "is_special_working_day": is_special_working,
        "reason": " · ".join(reasons) if reasons else "",
    }


def _compute_present_absent_percentages(attended, absent, eligible):
    """Return (present_pct, absent_pct) summing to 100.0 when valid, else (None, None)."""
    att = int(attended or 0)
    abs_cnt = int(absent or 0)
    elig = int(eligible or 0)
    confirmed = att + abs_cnt
    if elig <= 0 or confirmed <= 0:
        return None, None
    denom = elig if confirmed == elig else confirmed
    present_pct = round((att / denom) * 100.0, 1)
    absent_pct = round(100.0 - present_pct, 1)
    return present_pct, absent_pct


def _format_week_date_labels(lecture_dates):
    """Format readable week labels strictly from actual eligible lecture dates."""
    sorted_dates = sorted(lecture_dates)
    first_date = sorted_dates[0]
    last_date = sorted_dates[-1]
    dt_first = datetime.strptime(first_date, "%Y-%m-%d")
    dt_last = datetime.strptime(last_date, "%Y-%m-%d")
    if first_date == last_date:
        label = dt_first.strftime("%d %b %Y")
        short_label = dt_first.strftime("%d %b")
    elif dt_first.year == dt_last.year and dt_first.month == dt_last.month:
        label = f"{dt_first.strftime('%d')}–{dt_last.strftime('%d %b %Y')}"
        short_label = f"{dt_first.strftime('%d')}–{dt_last.strftime('%d %b')}"
    elif dt_first.year == dt_last.year:
        label = f"{dt_first.strftime('%d %b')} – {dt_last.strftime('%d %b %Y')}"
        short_label = f"{dt_first.strftime('%d %b')}–{dt_last.strftime('%d %b')}"
    else:
        label = f"{dt_first.strftime('%d %b %Y')} – {dt_last.strftime('%d %b %Y')}"
        short_label = f"{dt_first.strftime('%d %b')}–{dt_last.strftime('%d %b')}"
    return first_date, last_date, label, short_label


def _heatmap_state(eligible, pct, threshold, day_status):
    if eligible > 0 and pct is not None:
        if pct == 0.0:
            return "zero"
        if pct < threshold:
            return "below_threshold"
        if pct < 90.0:
            return "good"
        return "excellent"
    if day_status == "Holiday":
        return "holiday"
    if day_status == "Weekly Off":
        return "weekly_off"
    if day_status in ("Cancelled", "Missed / Failed"):
        return "cancelled"
    return "no_data"


def get_attendance_analytics_data(
    teacher_id,
    date_from=None,
    date_to=None,
    class_name=None,
    division=None,
    subject=None,
    student_id=None,
    lecture_id=None,
    running_lecture_id=None,
    now=None,
):
    """
    Compute all six Attendance Graphs & Analytics datasets from actual database
    records using bulk parameterized queries (no N+1 loops) and strict
    attendance eligibility & authorization rules.

    Returns None if `student_id` is supplied and not found/owned by `teacher_id`.
    Raises ValueError for malformed dates or filter parameters.
    """
    current = ist_now(now)
    current_date = current.strftime("%Y-%m-%d")
    current_hhmm = current.strftime("%H:%M")

    d_from, d_to = _validate_date_range(date_from, date_to)
    clean_class = _clean_text_filter(class_name, "Class name")
    clean_div = _clean_text_filter(division, "Division", max_len=60)
    clean_subject = _clean_text_filter(subject, "Subject")

    parsed_student_id = None
    if student_id is not None and str(student_id).strip() != "":
        try:
            parsed_student_id = int(str(student_id).strip())
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid student selection.") from exc
        if parsed_student_id <= 0:
            return None

    parsed_lecture_id = None
    if lecture_id is not None and str(lecture_id).strip() != "":
        try:
            parsed_lecture_id = int(str(lecture_id).strip())
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid lecture selection.") from exc
        if parsed_lecture_id <= 0:
            raise ValueError("Invalid lecture selection.")

    target_student = None
    if parsed_student_id is not None:
        target_student = get_student_for_teacher(teacher_id, parsed_student_id)
        if not target_student:
            return None

    with _db_cursor() as connection:
        settings = get_teacher_settings(teacher_id, connection=connection)
        threshold = round(float(settings["attendance_shortage_threshold"]), 1)
        weekly_off_days = set(settings.get("weekly_off_days") or [])

        hol_rows = connection.execute(
            """
            SELECT id, name, holiday_type, start_date, end_date, is_working_day
            FROM holidays
            WHERE teacher_id = ?
            ORDER BY start_date ASC, id ASC
            """,
            (teacher_id,),
        ).fetchall()
        holidays_list = [dict(r) for r in hol_rows]

        roster_rows = connection.execute(
            """
            SELECT id, student_name, roll_number, class_name, division
            FROM students
            WHERE teacher_id = ?
              AND COALESCE(registration_status, 'Enrolled') = 'Enrolled'
              AND COALESCE(template_status, 'Ready') = 'Ready'
            ORDER BY COALESCE(roll_number, ''), student_name ASC
            """,
            (teacher_id,),
        ).fetchall()

        lecture_sql = """
            SELECT l.id, l.teacher_id, l.class_name, l.division, l.subject,
                   l.lecture_date, l.start_time, l.end_time, l.session_name,
                   l.lecture_type, l.session_status, l.status_reason,
                   (
                       SELECT COUNT(DISTINCT a.student_name)
                       FROM attendance a
                       WHERE a.lecture_id = l.id
                   ) AS recorded_count
            FROM lectures l
            WHERE l.teacher_id = ?
        """
        lecture_params = [teacher_id]
        if target_student is not None:
            lecture_sql += (
                " AND LOWER(TRIM(l.class_name)) = LOWER(TRIM(?))"
                " AND LOWER(TRIM(l.division)) = LOWER(TRIM(?))"
            )
            lecture_params.extend([target_student["class_name"], target_student["division"]])
        else:
            if clean_class:
                lecture_sql += " AND LOWER(TRIM(l.class_name)) = LOWER(TRIM(?))"
                lecture_params.append(clean_class)
            if clean_div:
                lecture_sql += " AND LOWER(TRIM(l.division)) = LOWER(TRIM(?))"
                lecture_params.append(clean_div)
        lecture_sql += " ORDER BY l.lecture_date ASC, l.start_time ASC, l.id ASC"
        all_scope_lectures = [dict(r) for r in connection.execute(lecture_sql, lecture_params).fetchall()]

        # Subject filter dropdown list preserves all scope subjects even when filtering by a single subject.
        subjects_set = {
            (l.get("subject") or "").strip()
            for l in all_scope_lectures
            if (l.get("subject") or "").strip()
        }
        available_subjects = sorted(subjects_set, key=str.lower)

        # Apply date, subject, and lecture_id filters.
        subj_l = clean_subject.lower() if clean_subject else None
        cls_l = clean_class.lower() if clean_class else None
        div_l = clean_div.lower() if clean_div else None

        filtered_lectures = []
        for lec in all_scope_lectures:
            if target_student is not None:
                if cls_l and (lec["class_name"] or "").strip().lower() != cls_l:
                    continue
                if div_l and (lec["division"] or "").strip().lower() != div_l:
                    continue
            if d_from and lec["lecture_date"] < d_from:
                continue
            if d_to and lec["lecture_date"] > d_to:
                continue
            if subj_l and (lec.get("subject") or "").strip().lower() != subj_l:
                continue
            if parsed_lecture_id is not None and int(lec["id"]) != parsed_lecture_id:
                continue
            filtered_lectures.append(lec)

        # Batch fetch attendance and reviews for matched lectures (chunked for SQLite parameter limits).
        att_by_lecture = {}
        reviews_by_lecture = {}
        lecture_ids = [int(l["id"]) for l in filtered_lectures]
        chunk_size = 450
        for idx in range(0, len(lecture_ids), chunk_size):
            chunk = lecture_ids[idx : idx + chunk_size]
            placeholders = ",".join("?" for _ in chunk)

            att_rows = connection.execute(
                f"""
                SELECT a.lecture_id, a.student_name, a.attendance_date,
                       a.attendance_time, a.last_seen_time, a.session_name
                FROM attendance a
                JOIN lectures l ON a.lecture_id = l.id
                WHERE l.teacher_id = ?
                  AND a.lecture_id IN ({placeholders})
                ORDER BY a.attendance_time ASC, a.student_name ASC
                """,
                [teacher_id, *chunk],
            ).fetchall()
            for r in att_rows:
                lid = int(r["lecture_id"])
                stu_key = (r["student_name"] or "").strip().lower()
                if not stu_key:
                    continue
                att_by_lecture.setdefault(lid, {}).setdefault(stu_key, dict(r))

            rev_rows = connection.execute(
                f"""
                SELECT id, lecture_id, student_name, roll_number, attendance_date,
                       request_type, requested_status, review_status
                FROM attendance_reviews
                WHERE teacher_id = ?
                  AND lecture_id IN ({placeholders})
                ORDER BY id DESC
                """,
                [teacher_id, *chunk],
            ).fetchall()
            for r in rev_rows:
                if r["lecture_id"] is None:
                    continue
                lid = int(r["lecture_id"])
                stu_key = (r["student_name"] or "").strip().lower()
                if not stu_key:
                    continue
                # ORDER BY id DESC ensures latest review overrides earlier ones cleanly.
                reviews_by_lecture.setdefault(lid, {}).setdefault(stu_key, dict(r))

    # Build roster lookup keyed by (class_name.lower(), division.lower())
    roster_by_class_div = {}
    for s in roster_rows:
        cd_key = ((s["class_name"] or "").strip().lower(), (s["division"] or "").strip().lower())
        stu_key = (s["student_name"] or "").strip().lower()
        roster_by_class_div.setdefault(cd_key, {})[stu_key] = dict(s)

    month_buckets = {}
    week_buckets = {}
    subject_buckets = {}
    day_buckets = {}

    total_present = 0
    total_on_time = 0
    total_late = 0
    total_approved = 0
    total_absent = 0
    total_needs_review = 0
    total_pending = 0
    total_eligible = 0
    total_conducted_lectures = 0
    excluded_sessions = {
        "cancelled": 0,
        "missed": 0,
        "failed": 0,
        "running": 0,
        "scheduled": 0,
    }

    target_stu_key = (target_student["student_name"] or "").strip().lower() if target_student else None

    for lec in filtered_lectures:
        lid = int(lec["id"])
        d_str = lec["lecture_date"]
        m_key = d_str[:7]
        subj_name = (lec.get("subject") or "").strip() or "General"
        subj_key = subj_name.lower()

        eff = compute_lecture_effective_status(lec, now=current, running_lecture_id=running_lecture_id)
        has_ended = d_str < current_date or (d_str == current_date and current_hhmm >= (lec["end_time"] or ""))
        is_running = (running_lecture_id is not None and lid == running_lecture_id) or eff == "Running"
        attendance_finalized = (not is_running) and has_ended and eff == "Completed"

        sub_b = subject_buckets.setdefault(
            subj_key,
            {
                "subject": subj_name,
                "attended": 0,
                "eligible": 0,
                "absent": 0,
                "needs_review": 0,
                "conducted_lectures": 0,
                "cancelled_lectures": 0,
                "missed_failed_lectures": 0,
            },
        )
        m_b = month_buckets.setdefault(
            m_key,
            {
                "month": m_key,
                "attended": 0,
                "eligible": 0,
                "absent": 0,
                "needs_review": 0,
                "conducted_lectures": 0,
            },
        )
        d_b = day_buckets.setdefault(
            d_str,
            {
                "date": d_str,
                "lectures": 0,
                "conducted": 0,
                "cancelled": 0,
                "missed": 0,
                "failed": 0,
                "running": 0,
                "attended": 0,
                "eligible": 0,
                "absent": 0,
                "needs_review": 0,
            },
        )
        d_b["lectures"] += 1

        if eff == "Cancelled":
            sub_b["cancelled_lectures"] += 1
            d_b["cancelled"] += 1
            excluded_sessions["cancelled"] += 1
            continue

        if not attendance_finalized:
            if eff == "Missed":
                sub_b["missed_failed_lectures"] += 1
                d_b["missed"] += 1
                excluded_sessions["missed"] += 1
            elif eff == "Failed":
                sub_b["missed_failed_lectures"] += 1
                d_b["failed"] += 1
                excluded_sessions["failed"] += 1
            elif eff == "Running" or is_running:
                d_b["running"] += 1
                excluded_sessions["running"] += 1
            else:
                excluded_sessions["scheduled"] += 1

            # Track pending slots count without counting them as present/absent/eligible.
            if target_student is not None:
                total_pending += 1
            else:
                cd_key = ((lec["class_name"] or "").strip().lower(), (lec["division"] or "").strip().lower())
                total_pending += len(roster_by_class_div.get(cd_key, {}))
            continue

        # Finalized Completed lecture -> evaluate eligible attendance statuses.
        total_conducted_lectures += 1
        sub_b["conducted_lectures"] += 1
        m_b["conducted_lectures"] += 1
        d_b["conducted"] += 1

        lec_dt = datetime.strptime(d_str, "%Y-%m-%d")
        week_key = (lec_dt - timedelta(days=lec_dt.weekday())).strftime("%Y-%m-%d")
        w_b = week_buckets.setdefault(
            week_key,
            {
                "week_start": week_key,
                "lecture_dates": set(),
                "attended": 0,
                "eligible": 0,
                "absent": 0,
                "needs_review": 0,
                "conducted_lectures": 0,
            },
        )
        w_b["conducted_lectures"] += 1
        w_b["lecture_dates"].add(d_str)

        lec_att = att_by_lecture.get(lid, {})
        lec_revs = reviews_by_lecture.get(lid, {})

        if target_student is not None:
            att_row = lec_att.get(target_stu_key)
            rev_row = lec_revs.get(target_stu_key)
            fallback = (
                _compute_arrival_status(att_row["attendance_time"], lec["start_time"])
                if att_row
                else "Absent"
            )
            statuses = [_resolve_review_override_status(rev_row, fallback)]
        else:
            cd_key = ((lec["class_name"] or "").strip().lower(), (lec["division"] or "").strip().lower())
            lec_roster = roster_by_class_div.get(cd_key, {})
            statuses = []
            seen_stu = set()
            for skey, att_row in lec_att.items():
                seen_stu.add(skey)
                rev_row = lec_revs.get(skey)
                fallback = _compute_arrival_status(att_row["attendance_time"], lec["start_time"])
                statuses.append(_resolve_review_override_status(rev_row, fallback))
            for skey in lec_roster:
                if skey in seen_stu:
                    continue
                seen_stu.add(skey)
                rev_row = lec_revs.get(skey)
                statuses.append(_resolve_review_override_status(rev_row, "Absent"))
            for skey, rev_row in lec_revs.items():
                if skey in seen_stu:
                    continue
                statuses.append(_resolve_review_override_status(rev_row, "Absent"))

        for st in statuses:
            total_eligible += 1
            sub_b["eligible"] += 1
            m_b["eligible"] += 1
            w_b["eligible"] += 1
            d_b["eligible"] += 1

            if st in ("Present", "Late", "Approved"):
                total_present += 1
                sub_b["attended"] += 1
                m_b["attended"] += 1
                w_b["attended"] += 1
                d_b["attended"] += 1
                if st == "Present":
                    total_on_time += 1
                elif st == "Late":
                    total_late += 1
                else:
                    total_approved += 1
            elif st == "Absent":
                total_absent += 1
                sub_b["absent"] += 1
                m_b["absent"] += 1
                w_b["absent"] += 1
                d_b["absent"] += 1
            elif st == "Needs Review":
                total_needs_review += 1
                sub_b["needs_review"] += 1
                m_b["needs_review"] += 1
                w_b["needs_review"] += 1
                d_b["needs_review"] += 1
            else:
                total_pending += 1

    # 1. Monthly Attendance Trend
    month_keys = set(month_buckets.keys())
    if d_from and d_to:
        month_keys.update(_iter_months(d_from, d_to))
    monthly_trend = []
    for mk in sorted(month_keys):
        mb = month_buckets.get(mk, {
            "month": mk,
            "attended": 0,
            "eligible": 0,
            "absent": 0,
            "needs_review": 0,
            "conducted_lectures": 0,
        })
        elig = mb["eligible"]
        att = mb["attended"]
        pct = round((att / elig) * 100.0, 1) if elig > 0 else None
        pres_pct, abs_pct = _compute_present_absent_percentages(att, mb["absent"], elig)
        lbl = datetime.strptime(mk + "-01", "%Y-%m-%d").strftime("%b %Y")
        monthly_trend.append({
            "month": mk,
            "label": lbl,
            "attended": att,
            "eligible": elig,
            "absent": mb["absent"],
            "needs_review": mb["needs_review"],
            "conducted_lectures": mb["conducted_lectures"],
            "percentage": pct,
            "present_percentage": pres_pct,
            "absent_percentage": abs_pct,
        })

    # Weekly Attendance Trend (actual eligible lecture dates only; excludes weekends/empty weeks)
    weekly_trend = []
    for wk_key in sorted(week_buckets.keys()):
        wb = week_buckets[wk_key]
        elig = wb["eligible"]
        if elig <= 0 or not wb["lecture_dates"]:
            continue
        att = wb["attended"]
        pct = round((att / elig) * 100.0, 1)
        pres_pct, abs_pct = _compute_present_absent_percentages(att, wb["absent"], elig)
        sorted_dates = sorted(wb["lecture_dates"])
        first_date, last_date, wk_label, wk_short_label = _format_week_date_labels(sorted_dates)
        weekly_trend.append({
            "week_start": wk_key,
            "start_date": first_date,
            "end_date": last_date,
            "lecture_dates": sorted_dates,
            "label": wk_label,
            "short_label": wk_short_label,
            "attended": att,
            "eligible": elig,
            "absent": wb["absent"],
            "needs_review": wb["needs_review"],
            "conducted_lectures": wb["conducted_lectures"],
            "percentage": pct,
            "present_percentage": pres_pct,
            "absent_percentage": abs_pct,
        })

    # 2. Subject-wise Attendance & 5. Subject Comparison
    subject_wise = []
    for sub_b in sorted(subject_buckets.values(), key=lambda x: x["subject"].lower()):
        elig = sub_b["eligible"]
        att = sub_b["attended"]
        pct = round((att / elig) * 100.0, 1) if elig > 0 else None
        pres_pct, abs_pct = _compute_present_absent_percentages(att, sub_b["absent"], elig)
        att_status = classify_attendance_status(pct, elig, threshold)
        subject_wise.append({
            "subject": sub_b["subject"],
            "attended": att,
            "eligible": elig,
            "absent": sub_b["absent"],
            "needs_review": sub_b["needs_review"],
            "conducted_lectures": sub_b["conducted_lectures"],
            "cancelled_lectures": sub_b["cancelled_lectures"],
            "missed_failed_lectures": sub_b["missed_failed_lectures"],
            "percentage": pct,
            "present_percentage": pres_pct,
            "absent_percentage": abs_pct,
            "attendance_status": att_status,
            "below_threshold": att_status == "Low attendance",
            "at_threshold": att_status == "At threshold",
        })

    assessed_subjects = [s for s in subject_wise if s["eligible"] > 0]
    assessed_subjects.sort(key=lambda x: (-(x["percentage"] if x["percentage"] is not None else -1.0), x["subject"].lower()))
    unassessed_subjects = [s["subject"] for s in subject_wise if s["eligible"] <= 0]
    subject_comparison = {
        "items": assessed_subjects,
        "unassessed_subjects": unassessed_subjects,
    }

    # 3. Present vs Absent (confirmed statuses only; pending/needs_review/unknown excluded)
    overall_pct = round((total_present / total_eligible) * 100.0, 1) if total_eligible > 0 else None
    overall_pres_pct, overall_abs_pct = _compute_present_absent_percentages(
        total_present, total_absent, total_eligible
    )
    overall_status = classify_attendance_status(overall_pct, total_eligible, threshold)
    present_absent = {
        "present": total_present,
        "on_time": total_on_time,
        "late": total_late,
        "approved": total_approved,
        "absent": total_absent,
        "needs_review": total_needs_review,
        "pending": total_pending,
        "eligible": total_eligible,
        "confirmed_total": total_present + total_absent,
        "attendance_percentage": overall_pct,
        "present_percentage": overall_pres_pct,
        "absent_percentage": overall_abs_pct,
        "excluded_sessions": excluded_sessions,
    }

    # Resolve calendar bounds for Daily Trend & Weekly Heatmap
    all_lec_dates = [l["lecture_date"] for l in filtered_lectures]
    if d_from and d_to:
        daily_from, daily_to = d_from, d_to
    elif d_from:
        daily_from = d_from
        daily_to = max([current_date] + all_lec_dates) if all_lec_dates else max(current_date, d_from)
    elif d_to:
        min_d = min(all_lec_dates) if all_lec_dates else d_to
        default_back = (datetime.strptime(d_to, "%Y-%m-%d") - timedelta(days=27)).strftime("%Y-%m-%d")
        daily_from = min(min_d, default_back)
        daily_to = d_to
    elif all_lec_dates:
        daily_from = min(all_lec_dates)
        daily_to = max(all_lec_dates)
    else:
        daily_from = None
        daily_to = None

    # Cap daily span to 370 days ending at daily_to
    if daily_from and daily_to:
        dt_s = datetime.strptime(daily_from, "%Y-%m-%d")
        dt_e = datetime.strptime(daily_to, "%Y-%m-%d")
        if (dt_e - dt_s).days >= 370:
            daily_from = (dt_e - timedelta(days=369)).strftime("%Y-%m-%d")

    def _build_day_record(day_str):
        dt_obj = datetime.strptime(day_str, "%Y-%m-%d")
        off_info = _evaluate_day_off_cached(day_str, weekly_off_days, holidays_list)
        db = day_buckets.get(day_str, {
            "date": day_str,
            "lectures": 0,
            "conducted": 0,
            "cancelled": 0,
            "missed": 0,
            "failed": 0,
            "running": 0,
            "attended": 0,
            "eligible": 0,
            "absent": 0,
            "needs_review": 0,
        })
        if db["conducted"] > 0:
            day_status = "Conducted"
        elif off_info["is_holiday"]:
            day_status = "Holiday"
        elif off_info["is_weekly_off"]:
            day_status = "Weekly Off"
        elif db["cancelled"] > 0 and db["lectures"] == db["cancelled"]:
            day_status = "Cancelled"
        elif db["missed"] > 0 or db["failed"] > 0:
            day_status = "Missed / Failed"
        elif db["lectures"] > 0:
            day_status = "Scheduled"
        else:
            day_status = "No Lectures"

        elig = db["eligible"]
        att = db["attended"]
        pct = round((att / elig) * 100.0, 1) if elig > 0 else None
        return {
            "date": day_str,
            "label": dt_obj.strftime("%d %b"),
            "weekday_index": dt_obj.weekday(),
            "weekday": DAY_NAMES[dt_obj.weekday()][:3],
            "day_num": dt_obj.day,
            "month_short": dt_obj.strftime("%b"),
            "is_today": day_str == current_date,
            "day_status": day_status,
            "off_reason": off_info["reason"],
            "is_holiday": off_info["is_holiday"],
            "is_weekly_off": off_info["is_weekly_off"],
            "conducted_lectures": db["conducted"],
            "cancelled_lectures": db["cancelled"],
            "missed_failed_lectures": db["missed"] + db["failed"],
            "attended": att,
            "eligible": elig,
            "absent": db["absent"],
            "needs_review": db["needs_review"],
            "percentage": pct,
            "has_eligible": elig > 0,
            "state": _heatmap_state(elig, pct, threshold, day_status),
        }

    # 6. Daily Attendance Trend
    daily_trend = []
    if daily_from and daily_to:
        for ds in _iter_dates(daily_from, daily_to):
            daily_trend.append(_build_day_record(ds))

    # 4. Weekly Attendance Heatmap (ensure at least a 4-week Monday-Sunday window when unbounded)
    if d_from and d_to:
        heat_from, heat_to = daily_from, daily_to
    elif daily_from and daily_to:
        end_dt = datetime.strptime(daily_to, "%Y-%m-%d")
        start_dt = datetime.strptime(daily_from, "%Y-%m-%d")
        if (end_dt - start_dt).days < 27:
            heat_from = (end_dt - timedelta(days=27)).strftime("%Y-%m-%d")
        else:
            heat_from = daily_from
        heat_to = daily_to
    else:
        heat_to = current_date
        heat_from = (current - timedelta(days=27)).strftime("%Y-%m-%d")

    heat_end_dt = datetime.strptime(heat_to, "%Y-%m-%d")
    heat_start_dt = datetime.strptime(heat_from, "%Y-%m-%d")
    if (heat_end_dt - heat_start_dt).days >= 370:
        heat_from = (heat_end_dt - timedelta(days=369)).strftime("%Y-%m-%d")
        heat_start_dt = datetime.strptime(heat_from, "%Y-%m-%d")

    heat_days = [_build_day_record(ds) for ds in _iter_dates(heat_from, heat_to)]
    day_by_iso = {item["date"]: item for item in heat_days}

    grid_monday = heat_start_dt - timedelta(days=heat_start_dt.weekday())
    grid_sunday = heat_end_dt + timedelta(days=(6 - heat_end_dt.weekday()))
    weeks = []
    cur_week_mon = grid_monday
    while cur_week_mon <= grid_sunday and len(weeks) < 55:
        row_days = []
        for offset in range(7):
            cell_dt = cur_week_mon + timedelta(days=offset)
            cell_iso = cell_dt.strftime("%Y-%m-%d")
            row_days.append(day_by_iso.get(cell_iso))
        weeks.append({
            "week_start": cur_week_mon.strftime("%Y-%m-%d"),
            "week_label": cur_week_mon.strftime("%d %b"),
            "days": row_days,
        })
        cur_week_mon += timedelta(days=7)

    return {
        "scope": "student" if target_student is not None else "teacher",
        "student": target_student,
        "threshold": threshold,
        "filters": {
            "date_from": d_from or "",
            "date_to": d_to or "",
            "subject": clean_subject or "",
            "class_name": clean_class or "",
            "division": clean_div or "",
            "student_id": int(parsed_student_id) if parsed_student_id is not None else None,
            "lecture_id": parsed_lecture_id,
        },
        "available_subjects": available_subjects,
        "summary": {
            "conducted_lectures": total_conducted_lectures,
            "eligible_lectures": total_eligible,
            "attended": total_present,
            "absent": total_absent,
            "needs_review": total_needs_review,
            "pending": total_pending,
            "percentage": overall_pct,
            "present_percentage": overall_pres_pct,
            "absent_percentage": overall_abs_pct,
            "attendance_status": overall_status,
            "has_eligible_data": total_eligible > 0,
        },
        "monthly_trend": monthly_trend,
        "weekly_trend": weekly_trend,
        "subject_wise": subject_wise,
        "present_absent": present_absent,
        "weekly_heatmap": {
            "date_from": heat_from,
            "date_to": heat_to,
            "days": heat_days,
            "weeks": weeks,
        },
        "subject_comparison": subject_comparison,
        "daily_trend": daily_trend,
    }
