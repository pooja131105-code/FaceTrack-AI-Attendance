"""Parser for academic-calendar OCR and PDF text.

Separates academic activities (syllabus distribution, teaching plans, commencement,
meetings, unit tests/internal exams, workshops/seminars, exhibitions, practical exams)
from holidays and vacations.

OCR output is only a draft. Teachers must review and explicitly confirm holiday entries
before they are applied.
"""
import calendar
import re
from datetime import date

_MONTHS = {name.lower(): idx for idx, name in enumerate(calendar.month_name) if name}
_MONTHS.update({name.lower(): idx for idx, name in enumerate(calendar.month_abbr) if name})
# Common OCR misspellings of month names
_MONTH_TYPOS = {
    "january": 1, "jan": 1, "janvary": 1, "januarv": 1,
    "february": 2, "feb": 2, "februan": 2, "februar": 2, "februarv": 2, "feburary": 2,
    "march": 3, "mar": 3,
    "april": 4, "apr": 4, "apri1": 4,
    "may": 5, "mav": 5,
    "june": 6, "jun": 6,
    "july": 7, "jul": 7, "julv": 7,
    "august": 8, "aug": 8,
    "september": 9, "sep": 9, "sept": 9, "septmber": 9, "septembar": 9,
    "october": 10, "oct": 10, "0ctober": 10,
    "november": 11, "nov": 11, "novembar": 11,
    "december": 12, "dec": 12, "decembar": 12,
}
_MONTHS.update(_MONTH_TYPOS)

_NUMERIC_DATE = re.compile(r"(?<!\d)(\d{1,2})[./-](\d{1,2})(?:[./-](\d{2,4}))?(?!\d)")
_WORD_DATE = re.compile(
    r"(?<!\w)(\d{1,2})\s+(" + "|".join(sorted(_MONTHS, key=len, reverse=True)) +
    r")\.?,?(?:\s+(\d{2,4}))?(?!\w)", re.I
)
_MONTH_FIRST_DATE = re.compile(
    r"(?<!\w)(" + "|".join(sorted(_MONTHS, key=len, reverse=True)) +
    r")\.?\s+(\d{1,2})(?:,?\s+(\d{2,4}))?(?!\w)", re.I
)

_ITEM_PREFIX_RE = re.compile(r"^\s*(?:([0-9]{1,2}|[IlS])\s*[\)\.]|([•\-–*]))\s*(.*)$")

_ACADEMIC_ACTIVITY_PATTERNS = (
    ("Academic Planning", (
        "syllabus", "teaching plan", "time-table", "timetable", "departmental work",
        "planning of", "future planning", "equipment list", "setting of practical",
        "modification of", "review of all", "curriculum", "academic planning",
    )),
    ("Commencement", (
        "commencement", "start the lectures", "start lectures", "lectures and practical",
        "reopening", "term start", "classes begin", "certificate course",
    )),
    ("Meeting", (
        "meeting", "departmental meeting", "parent meeting", "pta", "staff meeting",
        "iqac", "bos meeting", "faculty meeting",
    )),
    ("Examination / Test", (
        "unit test", "internal evaluation", "internal exam", "mid term", "mid-term",
        "midterm", "question paper", "evaluation of", "practical examination",
        "practical exam", "prelim", "viva", "oral exam", "assessment", "submission",
        "term end", "university exam",
    )),
    ("Workshop / Seminar", (
        "workshop", "seminar", "guest lecture", "expert lecture", "webinar",
        "conference", "symposium", "lead college", "star college", "fdp",
        "training program", "orientation", "induction",
    )),
    ("Event / Exhibition", (
        "poster presentation", "exhibition", "celebrate", "science day",
        "teacher's day", "teachers day", "women's day", "yoga day", "sports day",
        "annual gathering", "cultural", "convocation", "farewell", "alumni",
        "industrial visit", "field visit", "competition",
    )),
)

_HOLIDAY_KEYWORDS = (
    "holiday", "public holiday", "gazetted holiday", "bank holiday", "national holiday",
    "vacation", "summer vacation", "winter vacation", "diwali vacation",
    "christmas vacation", "mid-term break", "mid term break", "academic break",
    "recess", "college closed", "college closure", "closed", "off day",
)

_FESTIVAL_AND_NATIONAL_HOLIDAYS = (
    "independence day", "republic day", "gandhi jayanti", "ambedkar jayanti",
    "maharashtra day", "may day", "christmas", "diwali", "deepavali", "holi",
    "eid", "ramzan", "bakri eid", "muharram", "ganesh chaturthi", "dussehra",
    "dasara", "navratri", "makar sankranti", "pongal", "good friday",
    "mahashivratri", "buddha purnima", "guru nanak", "raksha bandhan",
    "janmashtami", "ugadi", "gudi padwa", "onam", "bihu", "new year",
)

_NOISE_LINE_SUBSTRINGS = (
    "rayat shikshan", "rayat shil", "constituent college", "karmaveer bhaurao",
    "yashavantrao chavan", "institute of science", "department of b.voc",
    "b.voc. department", "b.voc department", "autonomous", "academic calendar",
    "sr. no", "sr no", "holiday name", "satara (",
)


def _academic_year_parts(academic_year):
    text = str(academic_year or "")
    m = re.search(r"\b(20\d{2})\s*[-–/]\s*(20\d{2}|\d{2})\b", text)
    if m:
        y1 = int(m.group(1))
        y2_raw = m.group(2)
        y2 = int(str(y1)[:2] + y2_raw) if len(y2_raw) == 2 else int(y2_raw)
        return y1, y2
    nums = re.findall(r"\b(20\d{2})\b", text)
    if len(nums) >= 2:
        return int(nums[0]), int(nums[1])
    if len(nums) == 1:
        return int(nums[0]), int(nums[0]) + 1
    return None, None


def detect_academic_year_from_lines(lines):
    """Detect an academic year like '2025-26' or '2026-2027' from OCR/PDF lines."""
    for item in lines or []:
        raw = str(item.get("text") if isinstance(item, dict) else item or "").strip()
        m = re.search(r"\b(20\d{2})\s*[-–/]\s*(20\d{2}|\d{2})\b", raw)
        if m:
            y1 = m.group(1)
            y2 = m.group(2)
            if len(y2) == 2:
                y2 = y1[:2] + y2
            return f"{y1}-{y2}"
    return ""


def _year_value(raw_year, month, academic_year):
    first, second = _academic_year_parts(academic_year)
    if raw_year:
        year = int(raw_year)
        return 2000 + year if year < 100 else year
    if first is None:
        return None
    if second != first and month <= 5:
        return second
    return first


def _date_tokens(text, academic_year):
    tokens = []
    for m in _NUMERIC_DATE.finditer(text):
        day, month, year = int(m.group(1)), int(m.group(2)), m.group(3)
        if not 1 <= month <= 12 or not 1 <= day <= 31:
            continue
        resolved_year = _year_value(year, month, academic_year)
        if not resolved_year:
            continue
        try:
            tokens.append((m.start(), m.end(), date(resolved_year, month, day).isoformat()))
        except ValueError:
            continue
    for pattern, month_first in ((_WORD_DATE, False), (_MONTH_FIRST_DATE, True)):
        for m in pattern.finditer(text):
            if month_first:
                month = _MONTHS[m.group(1).lower().rstrip(".")]
                day, year = int(m.group(2)), m.group(3)
            else:
                day = int(m.group(1))
                month = _MONTHS[m.group(2).lower().rstrip(".")]
                year = m.group(3)
            resolved_year = _year_value(year, month, academic_year)
            if not resolved_year:
                continue
            try:
                tokens.append((m.start(), m.end(), date(resolved_year, month, day).isoformat()))
            except ValueError:
                continue
    # Keep the earliest token at each start position and sort left-to-right.
    unique = {}
    for start, end, iso in tokens:
        unique.setdefault(start, (start, end, iso))
    return sorted(unique.values())


def _detect_standalone_month(raw):
    """Detect a standalone month heading (including minor OCR noise like 'Februan.')."""
    cleaned = re.sub(r"[^A-Za-z]", "", str(raw or "")).lower()
    if len(cleaned) < 3:
        return None
    if cleaned in _MONTHS:
        return _MONTHS[cleaned]
    for m_name, m_idx in _MONTHS.items():
        if len(m_name) >= 4 and len(cleaned) >= 4 and cleaned[:4] == m_name[:4] and abs(len(cleaned) - len(m_name)) <= 2:
            return m_idx
    return None


def classify_calendar_entry(label):
    """
    Classify a calendar item into either:
      - entry_group = "academic_activity" (never cancels lectures)
      - entry_group = "holiday" (requires explicit teacher confirmation to apply)
    Returns dict: {entry_group, holiday_type, activity_category, is_working_day}.
    """
    lower = " ".join(str(label or "").lower().split())

    # Special working days override weekly offs and are working days.
    if any(k in lower for k in ("working day", "working saturday", "extra lecture", "compensatory working")):
        return {
            "entry_group": "holiday",
            "holiday_type": "Special Working Day",
            "activity_category": "Academic Activity",
            "is_working_day": 1,
        }

    # Check Academic Activities BEFORE festivals so e.g. "Poster Presentation on Teacher's Day"
    # or "Celebrate National Science Day" or "Workshop on ..." is classified as Academic Activity.
    for cat_name, keywords in _ACADEMIC_ACTIVITY_PATTERNS:
        if any(kw in lower for kw in keywords):
            return {
                "entry_group": "academic_activity",
                "holiday_type": "College Event",
                "activity_category": cat_name,
                "is_working_day": 1,
            }

    # Explicit non-working holidays / vacations
    if any(kw in lower for kw in ("vacation", "break", "recess")):
        return {
            "entry_group": "holiday",
            "holiday_type": "Vacation",
            "activity_category": "Vacation",
            "is_working_day": 0,
        }
    if any(kw in lower for kw in _FESTIVAL_AND_NATIONAL_HOLIDAYS):
        htype = "Festival" if any(
            f in lower for f in ("diwali", "deepavali", "holi", "eid", "ganesh", "dussehra", "navratri", "festival")
        ) else "Public Holiday"
        return {
            "entry_group": "holiday",
            "holiday_type": htype,
            "activity_category": htype,
            "is_working_day": 0,
        }
    if any(kw in lower for kw in _HOLIDAY_KEYWORDS):
        return {
            "entry_group": "holiday",
            "holiday_type": "Public Holiday",
            "activity_category": "Holiday",
            "is_working_day": 0,
        }

    # Default for ambiguous non-holiday phrases containing "exam" / "activity" / "programme"
    if any(kw in lower for kw in ("exam", "test", "activity", "programme", "program", "course", "project", "practical")):
        return {
            "entry_group": "academic_activity",
            "holiday_type": "College Event",
            "activity_category": "Academic Activity",
            "is_working_day": 1,
        }

    # If a dated entry doesn't match academic keywords (e.g. a named public holiday or local event),
    # keep it in holidays list for teacher review (never auto-applied without confirmation).
    return {
        "entry_group": "holiday",
        "holiday_type": "Public Holiday",
        "activity_category": "Holiday",
        "is_working_day": 0,
    }


def _clean_activity_label(text):
    label = str(text or "").strip()
    label = re.sub(r"^\s*(?:[0-9]{1,2}|[IlS])\s*[\)\.]\s*", "", label)
    label = re.sub(r"[\|\t:;–—]+", " ", label)
    label = " ".join(label.split()).strip(" .,-")
    return label


def _is_noise_line(label):
    lower = label.lower()
    if len(lower) < 3:
        return True
    if lower in ("ctiyiti", "pnth", "ad", "sr", "month", "activity", "date", "event"):
        return True
    if lower.isdigit():
        return True
    if any(sub in lower for sub in _NOISE_LINE_SUBSTRINGS):
        return True
    if any(exact == lower for exact in ("academic calendar", "date", "event", "holiday name", "month")):
        return True
    return False


def _month_display_label(month_idx, academic_year):
    if not month_idx or not (1 <= month_idx <= 12):
        return ""
    m_name = calendar.month_name[month_idx]
    yr = _year_value(None, month_idx, academic_year)
    return f"{m_name} {yr}" if yr else m_name


def _parse_month_grouped_lines(raw_lines, academic_year):
    """
    Parse academic calendars organized by month + numbered items (including OCR tables where
    the month name appears inside or beside a numbered block).
    """
    blocks = []
    cur_block = {"month": None, "items": []}
    pending_num = None
    saw_month = False

    for raw in raw_lines:
        txt = raw.strip()
        if not txt:
            continue
        month_idx = _detect_standalone_month(txt)
        if month_idx is not None:
            saw_month = True
            if cur_block["month"] is not None and cur_block["month"] != month_idx:
                if cur_block["items"]:
                    blocks.append(cur_block)
                cur_block = {"month": month_idx, "items": []}
            else:
                cur_block["month"] = month_idx
            pending_num = None
            continue

        # Standalone item marker like "1)" or "S)" or "I)" on its own line
        m_only_num = re.match(r"^\s*([0-9]{1,2}|[IlS])\s*[\)\.]\s*$", txt)
        if m_only_num:
            tok = m_only_num.group(1)
            is_first = tok in ("1", "I", "l")
            if is_first and cur_block["month"] is not None and cur_block["items"]:
                blocks.append(cur_block)
                cur_block = {"month": None, "items": []}
            pending_num = tok
            continue

        # Standalone serial number (1..12) or OCR column glyph like 'S' (5) -> ignore
        if re.fullmatch(r"\d{1,2}|S", txt):
            continue
        if _is_noise_line(txt):
            continue

        m_pref = _ITEM_PREFIX_RE.match(txt)
        if m_pref:
            tok = m_pref.group(1) or ""
            body = (m_pref.group(3) or "").strip()
            is_first = tok in ("1", "I", "l")
            if is_first and cur_block["month"] is not None and cur_block["items"]:
                blocks.append(cur_block)
                cur_block = {"month": None, "items": []}
            if body:
                cur_block["items"].append(body)
            pending_num = None
            continue

        # Plain text line: either follows a standalone "1)" or continues previous item
        if pending_num is not None:
            cur_block["items"].append(txt)
            pending_num = None
        elif cur_block["items"] and not txt[0].isupper():
            cur_block["items"][-1] = cur_block["items"][-1] + " " + txt
        elif cur_block["items"] and cur_block["items"][-1].rstrip().endswith(("of", "for", "to", "and", "-")):
            cur_block["items"][-1] = cur_block["items"][-1] + " " + txt
        else:
            cur_block["items"].append(txt)

    if cur_block["items"]:
        blocks.append(cur_block)

    if not saw_month:
        return []

    entries = []
    seen = set()
    for blk in blocks:
        m_idx = blk["month"]
        if not m_idx:
            continue
        m_label = _month_display_label(m_idx, academic_year)
        for raw_item in blk["items"]:
            label = _clean_activity_label(raw_item)
            if _is_noise_line(label):
                continue
            cls_info = classify_calendar_entry(label)
            key = (label.casefold(), m_label.casefold(), cls_info["entry_group"])
            if key in seen:
                continue
            seen.add(key)

            is_holiday = cls_info["entry_group"] == "holiday"
            entries.append({
                "name": label[:160],
                "entry_group": cls_info["entry_group"],
                "start_date": "",
                "end_date": "",
                "month_label": m_label,
                "holiday_type": cls_info["holiday_type"],
                "activity_category": cls_info["activity_category"],
                "reason": (
                    f"Month: {m_label} — enter exact dates before confirming as holiday."
                    if is_holiday
                    else f"Academic activity ({m_label}) extracted from calendar."
                ),
                "is_working_day": cls_info["is_working_day"],
                "needs_date_confirmation": bool(is_holiday),
                "confirmed": False,
                "impact_action": "preserve",
            })
    return entries


def parse_calendar_ocr_lines(lines, academic_year=""):
    """
    Return best-effort calendar draft rows from OCR/PDF lines, separating
    academic activities from holidays/vacations. Never auto-saves or auto-applies.
    """
    raw_lines = [
        str(line.get("text") if isinstance(line, dict) else line or "").strip()
        for line in (lines or [])
    ]
    raw_lines = [r for r in raw_lines if r]
    if not raw_lines:
        return []

    eff_academic_year = (academic_year or "").strip() or detect_academic_year_from_lines(raw_lines)

    entries = []
    seen = set()
    current_month = None

    for raw in raw_lines:
        standalone_m = _detect_standalone_month(raw)
        if standalone_m is not None:
            current_month = standalone_m

        tokens = _date_tokens(raw, eff_academic_year)
        if not tokens:
            continue
        start_date = tokens[0][2]
        range_text = raw[tokens[0][1]:tokens[-1][0]] if len(tokens) > 1 else ""
        is_range = len(tokens) > 1 and bool(re.search(r"\b(to|until|through)\b|[-–—]", range_text, re.I))
        end_date = tokens[-1][2] if is_range else start_date

        label = raw
        for start, end, _ in reversed(tokens):
            label = label[:start] + " " + label[end:]
        label = re.sub(r"\b(to|until|through)\b", " ", label, flags=re.I)
        label = _clean_activity_label(label)
        if _is_noise_line(label):
            continue

        cls_info = classify_calendar_entry(label)
        key = (label.casefold(), start_date, end_date, cls_info["entry_group"])
        if key in seen:
            continue
        seen.add(key)

        try:
            dt_obj = date.fromisoformat(start_date)
            m_label = dt_obj.strftime("%B %Y")
        except ValueError:
            m_label = _month_display_label(current_month, eff_academic_year)

        entries.append({
            "name": label[:160],
            "entry_group": cls_info["entry_group"],
            "start_date": start_date,
            "end_date": end_date,
            "month_label": m_label,
            "holiday_type": cls_info["holiday_type"],
            "activity_category": cls_info["activity_category"],
            "reason": (
                "Extracted from academic calendar OCR; confirm before applying as holiday."
                if cls_info["entry_group"] == "holiday"
                else "Academic activity extracted from academic calendar."
            ),
            "is_working_day": cls_info["is_working_day"],
            "needs_date_confirmation": False,
            "confirmed": False,
            "impact_action": "cancel_unstarted" if (cls_info["entry_group"] == "holiday" and not cls_info["is_working_day"]) else "preserve",
        })

    # Add month-grouped items (e.g., Activity | Month calendars without day numbers)
    # when eff_academic_year is known or month blocks are present.
    dated_names = {e["name"].casefold() for e in entries}
    month_grouped = _parse_month_grouped_lines(raw_lines, eff_academic_year)
    for item in month_grouped:
        key = (item["name"].casefold(), item["month_label"].casefold(), item["entry_group"])
        if item["name"].casefold() in dated_names:
            continue
        if key not in seen:
            seen.add(key)
            entries.append(item)

    return entries


def split_calendar_entries(entries):
    """Split parsed calendar entries into (academic_activities, holidays)."""
    academic_activities = []
    holidays = []
    for item in entries or []:
        if not isinstance(item, dict):
            continue
        group = item.get("entry_group")
        if not group:
            group = classify_calendar_entry(item.get("name", ""))["entry_group"]
        if group == "academic_activity":
            academic_activities.append(item)
        else:
            holidays.append(item)
    return {"academic_activities": academic_activities, "holidays": holidays}
