import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from datetime import date
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageEnhance, ImageOps, UnidentifiedImageError

from attendance_db import DAY_NAMES, TIMETABLE_UPLOADS_DIR, ist_now

MAX_TIMETABLE_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_TIMETABLE_PDF_PAGES = 30
ALLOWED_TIMETABLE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff")
ALLOWED_TIMETABLE_PDF_AND_IMAGE_EXTENSIONS = ALLOWED_TIMETABLE_EXTENSIONS + (".pdf",)
ALLOWED_TIMETABLE_FORMATS = {"PNG", "JPEG", "WEBP", "BMP", "TIFF"}

DAY_ALIASES = {
    "mon": 0, "monday": 0, "m0nday": 0, "rnonday": 0, "mondav": 0,
    "tue": 1, "tues": 1, "tuesday": 1, "tuexiay": 1, "tuesdav": 1, "tuesdv": 1, "tuesady": 1,
    "wed": 2, "weds": 2, "wednesday": 2, "wednesdav": 2, "wendsday": 2, "wednesdy": 2,
    "thu": 3, "thur": 3, "thurs": 3, "thursday": 3, "thursdav": 3, "thrusday": 3,
    "fri": 4, "friday": 4, "fridav": 4, "frlday": 4,
    "sat": 5, "saturday": 5, "saturdav": 5, "saturdv": 5,
    "sun": 6, "sunday": 6, "sundav": 6,
}

_ROMAN_TO_INT = {
    "i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6,
    "vii": 7, "viii": 8, "ix": 9, "x": 10, "xi": 11, "xii": 12,
}

_NON_SLOT_KEYWORDS = {
    "break", "recess", "lunch", "lunch break", "short break", "tea break",
    "interval", "free", "nil", "none", "holiday", "off", "-", "--", "---", "n/a",
}

_TEACHER_PREFIX_RE = re.compile(
    r"\b((?:Prof\.?|Dr\.?|Mr\.?|Mrs\.?|Ms\.?|Miss|Shri\.?|Smt\.?|Faculty|Teacher)\s*[:\-]?\s*"
    r"[A-Za-z][A-Za-z.\s]{1,45}?)(?=(?:\s*(?:\(|\[|,|\||/|$|\b(?:room|rm|lab|hall|cr)\b)))",
    re.IGNORECASE,
)

# Common trailing teacher initials in parentheses e.g. "(SAD)", "(MKP)", "(AYT)"
_TEACHER_INITIALS_PAREN_RE = re.compile(r"\(([A-Z]{2,5})\)")

# Subject code patterns such as VS 361, VS-369, STCSDT 31, STCSDP 32, CS-201, IT102
_SUBJECT_CODE_RE = re.compile(
    r"\b([A-Za-z]{2,8}[\s\-]?\d{2,4}[A-Za-z]?)\b"
)

# Clean UTF-8 dash / separator range regex
_TIME_RANGE_RE = re.compile(
    r"\b(\d{1,2})[:.](\d{2})\s*(am|pm)?\s*(?:-|–|—|to)\s*(\d{1,2})[:.](\d{2})\s*(am|pm)?\b",
    re.IGNORECASE,
)

# Header noise words to never emit as fake lecture subjects
_HEADER_NOISE_TOKENS = {
    "time", "day", "time / day", "time/day", "day / time", "day/time",
    "period", "slot", "year", "timing", "hours", "sr", "sr.no", "sr no",
}

_WINRT_OCR_SCRIPT = r"""param([string]$ImgPath)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
[void][Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
[void][Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($WinRtTask, $ResultType) {
    $netTask = $asTaskGeneric.MakeGenericMethod($ResultType).Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    $netTask.Result
}
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if ($null -eq $engine) {
    Write-Output "[]"
    exit 0
}
$fs = [System.IO.File]::OpenRead($ImgPath)
try {
    $stream = [System.IO.WindowsRuntimeStreamExtensions]::AsRandomAccessStream($fs)
    $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    $res = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
        $lineIdx = 0
        $lines = foreach ($l in $res.Lines) {
            $words = @($l.Words)
            if ($words.Count -eq 0) { continue }
            $minX = ($words | ForEach-Object { $_.BoundingRect.X } | Measure-Object -Minimum).Minimum
            $minY = ($words | ForEach-Object { $_.BoundingRect.Y } | Measure-Object -Minimum).Minimum
            $maxX = ($words | ForEach-Object { $_.BoundingRect.X + $_.BoundingRect.Width } | Measure-Object -Maximum).Maximum
            $maxY = ($words | ForEach-Object { $_.BoundingRect.Y + $_.BoundingRect.Height } | Measure-Object -Maximum).Maximum
            $wIdx = 0
            $wArr = foreach ($w in $words) {
                [PSCustomObject]@{
                    text = $w.Text
                    x = [int]$w.BoundingRect.X
                    y = [int]$w.BoundingRect.Y
                    w = [int]$w.BoundingRect.Width
                    h = [int]$w.BoundingRect.Height
                    line_idx = $lineIdx
                    word_idx = $wIdx
                }
                $wIdx++
            }
            [PSCustomObject]@{
                text = $l.Text
                x = [int]$minX
                y = [int]$minY
                w = [int]($maxX - $minX)
                h = [int]($maxY - $minY)
                line_idx = $lineIdx
                words = @($wArr)
            }
            $lineIdx++
        }
    if ($null -eq $lines) {
        Write-Output "[]"
    } else {
        @($lines) | ConvertTo-Json -Depth 4 -Compress
    }
} finally {
    $fs.Dispose()
}
"""


def _safe_teacher_upload_dest(teacher_id, ext_with_dot, uploads_dir):
    base_dir = Path(uploads_dir).resolve()
    teacher_dir = (base_dir / str(int(teacher_id))).resolve()
    try:
        teacher_dir.relative_to(base_dir)
    except ValueError:
        return None, None, "Invalid upload path."
    teacher_dir.mkdir(parents=True, exist_ok=True)
    stamp = ist_now().strftime("%Y%m%d_%H%M%S")
    safe_name = f"tt_{stamp}_{uuid.uuid4().hex[:8]}{ext_with_dot}"
    target_path = (teacher_dir / safe_name).resolve()
    try:
        target_path.relative_to(base_dir)
    except ValueError:
        return None, None, "Invalid upload destination."
    rel_path = f"{int(teacher_id)}/{safe_name}"
    return rel_path, target_path, None


def save_and_validate_timetable_image(
    raw_bytes,
    original_filename,
    teacher_id,
    uploads_dir=TIMETABLE_UPLOADS_DIR,
):
    """
    Validate uploaded timetable image size, extension, and PIL image integrity,
    then re-encode as a sanitized PNG under timetable_uploads/<teacher_id>/.
    """
    if not raw_bytes or len(raw_bytes) > MAX_TIMETABLE_UPLOAD_BYTES:
        return False, None, None, "Uploaded timetable image is missing or exceeds the 10 MB limit."

    fname = (original_filename or "timetable.png").strip()
    ext = Path(fname).suffix.lower()
    if ext and ext not in ALLOWED_TIMETABLE_EXTENSIONS:
        return (
            False,
            None,
            None,
            "Unsupported file type. Please upload a PDF, PNG, JPG, JPEG, WEBP, BMP, or TIFF file.",
        )

    try:
        with Image.open(io.BytesIO(raw_bytes)) as pil_img:
            fmt = (pil_img.format or "").upper()
            if fmt not in ALLOWED_TIMETABLE_FORMATS:
                return False, None, None, "Unsupported image format. Only PNG, JPG, WEBP, BMP, or TIFF are accepted."
            pil_img.load()
            normalized = ImageOps.exif_transpose(pil_img).convert("RGB")
            if normalized.width < 80 or normalized.height < 80:
                return False, None, None, "Image dimensions are too small for a timetable."
    except (UnidentifiedImageError, OSError, ValueError):
        return False, None, None, "Invalid or corrupted timetable image file."

    rel_path, target_path, path_err = _safe_teacher_upload_dest(teacher_id, ".png", uploads_dir)
    if path_err:
        return False, None, None, path_err

    normalized.save(target_path, format="PNG", optimize=True)
    return True, rel_path, target_path, None


def save_and_validate_timetable_file(
    raw_bytes,
    original_filename,
    teacher_id,
    uploads_dir=TIMETABLE_UPLOADS_DIR,
):
    """
    Validate and store an uploaded timetable file (PDF or supported image).
    Returns (ok, rel_path, target_path, file_kind, error_message).
    """
    if not raw_bytes or len(raw_bytes) > MAX_TIMETABLE_UPLOAD_BYTES:
        return False, None, None, None, "Uploaded timetable file is missing or exceeds the 10 MB limit."

    fname = Path(original_filename or "timetable.png").name.strip()
    ext = Path(fname).suffix.lower()
    if ext == ".pdf":
        if not raw_bytes.startswith(b"%PDF-"):
            return False, None, None, None, "The uploaded file is not a valid PDF."
        try:
            import pymupdf
        except ImportError:
            try:
                import fitz as pymupdf
            except ImportError:
                return (
                    False, None, None, None,
                    "PDF support requires PyMuPDF. Run: .\\venv\\Scripts\\python.exe -m pip install pymupdf",
                )
        try:
            with pymupdf.open(stream=raw_bytes, filetype="pdf") as doc:
                if doc.is_encrypted:
                    return False, None, None, None, "Password-protected PDFs are not supported. Upload an unlocked PDF."
                if len(doc) < 1:
                    return False, None, None, None, "The PDF has no pages."
                if len(doc) > MAX_TIMETABLE_PDF_PAGES:
                    return False, None, None, None, f"Timetable PDFs may contain at most {MAX_TIMETABLE_PDF_PAGES} pages."
        except Exception:
            return False, None, None, None, "Invalid or corrupted PDF file."

        rel_path, target_path, path_err = _safe_teacher_upload_dest(teacher_id, ".pdf", uploads_dir)
        if path_err:
            return False, None, None, None, path_err
        target_path.write_bytes(raw_bytes)
        return True, rel_path, target_path, "pdf", None

    if ext and ext not in ALLOWED_TIMETABLE_EXTENSIONS:
        return (
            False, None, None, None,
            "Unsupported file type. Please upload a PDF, PNG, JPG, JPEG, WEBP, BMP, or TIFF file.",
        )

    ok, rel_path, target_path, err = save_and_validate_timetable_image(
        raw_bytes, fname, teacher_id, uploads_dir=uploads_dir
    )
    return ok, rel_path, target_path, ("image" if ok else None), err


def _deskew_gray_image(gray):
    """Correct small skew angles (< 10 deg) using long horizontal edges if detected."""
    try:
        edges = cv2.Canny(gray, 50, 150, apertureSize=3)
        lines = cv2.HoughLinesP(
            edges, 1, np.pi / 180, threshold=120,
            minLineLength=max(80, gray.shape[1] // 4), maxLineGap=20,
        )
        if lines is None:
            return gray
        angles = []
        for ln in lines:
            x1, y1, x2, y2 = ln[0]
            if x2 == x1:
                continue
            ang = np.degrees(np.arctan2(y2 - y1, x2 - x1))
            if abs(ang) <= 10.0:
                angles.append(ang)
        if not angles:
            return gray
        median_angle = float(np.median(angles))
        if abs(median_angle) < 0.25:
            return gray
        h, w = gray.shape[:2]
        mat = cv2.getRotationMatrix2D((w / 2.0, h / 2.0), median_angle, 1.0)
        return cv2.warpAffine(
            gray, mat, (w, h),
            flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE,
        )
    except Exception:
        return gray


def _preprocess_for_ocr(image_path, tmp_dir):
    """
    Generate a clean, upscaled, deskewed, contrast-enhanced grayscale PNG for OCR
    and return (out_path, ocr_gray_array, binary_array). Never modifies the original file.
    """
    with Image.open(image_path) as img:
        pil_gray = ImageOps.exif_transpose(img).convert("L")
        if pil_gray.width < 1800:
            scale = min(2.5, 2200.0 / max(1, pil_gray.width))
            pil_gray = pil_gray.resize(
                (max(1, int(pil_gray.width * scale)), max(1, int(pil_gray.height * scale))),
                Image.Resampling.BICUBIC,
            )
        gray_np = np.array(pil_gray, dtype=np.uint8)

    gray_np = _deskew_gray_image(gray_np)
    # Mild CLAHE improves low-contrast scans without erasing thin grid lines
    clahe = cv2.createCLAHE(clipLimit=1.8, tileGridSize=(8, 8))
    enhanced_np = clahe.apply(gray_np)
    # Gentle sharpening for OCR text clarity
    enhanced_pil = Image.fromarray(enhanced_np)
    enhanced_pil = ImageEnhance.Sharpness(enhanced_pil).enhance(1.25)
    out_path = Path(tmp_dir) / "ocr_pre.png"
    enhanced_pil.save(out_path, format="PNG")

    final_gray = np.array(enhanced_pil, dtype=np.uint8)
    binary = cv2.adaptiveThreshold(
        final_gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
        cv2.THRESH_BINARY_INV, 25, 11,
    )
    return out_path, final_gray, binary


def _cluster_line_positions(mask_1d, min_gap=18):
    """Cluster contiguous positive pixel runs along a 1D projection into line centers."""
    positions = []
    in_run = False
    start = 0
    for idx, val in enumerate(mask_1d):
        if val and not in_run:
            start = idx
            in_run = True
        elif not val and in_run:
            center = (start + idx - 1) // 2
            if not positions or (center - positions[-1]) >= min_gap:
                positions.append(center)
            else:
                positions[-1] = (positions[-1] + center) // 2
            in_run = False
    if in_run:
        center = (start + len(mask_1d) - 1) // 2
        if not positions or (center - positions[-1]) >= min_gap:
            positions.append(center)
        else:
            positions[-1] = (positions[-1] + center) // 2
    return positions


def _detect_table_grid_cv2(binary_inv):
    """
    Detect crisp physical horizontal & vertical grid line coordinates from an inverted binary image.
    Returns dict {x_coords, y_coords, h_lines_mask, v_lines_mask} or None if no grid found.
    """
    if binary_inv is None or binary_inv.size == 0:
        return None
    h, w = binary_inv.shape[:2]
    h_kernel_len = max(40, w // 18)
    v_kernel_len = max(40, h // 18)
    h_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (h_kernel_len, 1))
    v_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (1, v_kernel_len))

    h_mask = cv2.morphologyEx(binary_inv, cv2.MORPH_OPEN, h_kernel, iterations=1)
    v_mask = cv2.morphologyEx(binary_inv, cv2.MORPH_OPEN, v_kernel, iterations=1)

    # Dilate slightly so thin broken lines remain contiguous
    h_mask = cv2.dilate(h_mask, np.ones((3, 5), np.uint8), iterations=1)
    v_mask = cv2.dilate(v_mask, np.ones((5, 3), np.uint8), iterations=1)

    row_proj = np.sum(h_mask > 0, axis=1)
    col_proj = np.sum(v_mask > 0, axis=0)

    # Keep lines covering at least 35% of image width/height (prevents text noise)
    y_coords = _cluster_line_positions(row_proj > int(w * 0.35), min_gap=max(24, h // 35))
    x_coords = _cluster_line_positions(col_proj > int(h * 0.30), min_gap=max(30, w // 35))

    if len(y_coords) < 3 or len(x_coords) < 3:
        return None
    return {
        "x_coords": x_coords,
        "y_coords": y_coords,
        "h_mask": h_mask,
        "v_mask": v_mask,
    }


def _has_border_segment(mask, x1, y1, x2, y2, orientation="v", threshold=0.42):
    """Return True if a physical grid segment exists between two points in the line mask."""
    h, w = mask.shape[:2]
    if orientation == "v":
        cx = int((x1 + x2) // 2)
        xa, xb = max(0, cx - 4), min(w, cx + 5)
        ya, yb = max(0, int(y1)), min(h, int(y2))
        if yb <= ya or xb <= xa:
            return False
        strip = mask[ya:yb, xa:xb]
        col_active = np.any(strip > 0, axis=1)
        return float(np.mean(col_active)) >= threshold
    cy = int((y1 + y2) // 2)
    ya, yb = max(0, cy - 4), min(h, cy + 5)
    xa, xb = max(0, int(x1)), min(w, int(x2))
    if xb <= xa or yb <= ya:
        return False
    strip = mask[ya:yb, xa:xb]
    row_active = np.any(strip > 0, axis=0)
    return float(np.mean(row_active)) >= threshold


def _run_winrt_ocr_with_grid(image_path):
    """Run Windows.Media.Ocr on a preprocessed image and also detect OpenCV table grid lines."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        pre_img, _gray, binary = _preprocess_for_ocr(image_path, tmp_dir)
        grid_info = _detect_table_grid_cv2(binary)
        ps_path = Path(tmp_dir) / "run_ocr.ps1"
        ps_path.write_text(_WINRT_OCR_SCRIPT, encoding="utf-8")
        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                os.fspath(ps_path),
                os.fspath(pre_img),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0:
            return "Failed", [], None, (proc.stderr or "Windows OCR failed.").strip(), "Windows.Media.Ocr"

        raw_out = (proc.stdout or "").strip()
        if not raw_out:
            return "Empty", [], grid_info, None, "Windows.Media.Ocr"
        try:
            data = json.loads(raw_out)
        except ValueError:
            return "Failed", [], grid_info, "Unable to parse OCR output.", "Windows.Media.Ocr"
        if isinstance(data, dict):
            data = [data]
        lines = []
        for item in data:
            txt = str(item.get("text") or "").strip()
            if not txt:
                continue
            words = item.get("words") or []
            norm_words = []
            for w in words:
                if isinstance(w, dict) and str(w.get("text") or "").strip():
                    norm_words.append({
                        "text": str(w["text"]).strip(),
                        "x": int(w.get("x") or 0),
                        "y": int(w.get("y") or 0),
                        "w": int(w.get("w") or 0),
                        "h": int(w.get("h") or 0),
                        "line_idx": int(w.get("line_idx")) if w.get("line_idx") is not None else None,
                        "word_idx": int(w.get("word_idx")) if w.get("word_idx") is not None else 0,
                    })
            lines.append({
                "text": txt,
                "x": int(item.get("x") or 0),
                "y": int(item.get("y") or 0),
                "w": int(item.get("w") or 0),
                "h": int(item.get("h") or 0),
                "words": norm_words,
                "ocr_conf": None,
            })
        return ("Completed" if lines else "Empty"), lines, grid_info, None, "Windows.Media.Ocr"


def _run_tesseract_ocr_with_grid(image_path):
    """Optional pytesseract fallback if installed (exposes real numeric word confidence)."""
    try:
        import pytesseract
    except ImportError:
        return None
    if not shutil.which("tesseract"):
        return None
    try:
        with tempfile.TemporaryDirectory() as tmp_dir:
            pre_img, _gray, binary = _preprocess_for_ocr(image_path, tmp_dir)
            grid_info = _detect_table_grid_cv2(binary)
            with Image.open(pre_img) as img:
                data = pytesseract.image_to_data(img, output_type=pytesseract.Output.DICT)
        grouped = {}
        n = len(data.get("text", []))
        for i in range(n):
            word = (data["text"][i] or "").strip()
            if not word:
                continue
            conf_raw = data.get("conf", [None] * n)[i]
            try:
                conf_val = float(conf_raw)
                if conf_val < 0:
                    conf_val = None
            except (TypeError, ValueError):
                conf_val = None
            key = (data["block_num"][i], data["par_num"][i], data["line_num"][i])
            bucket = grouped.setdefault(key, {
                "words": [], "word_objs": [], "confs": [],
                "x": 10**9, "y": 10**9, "max_x": 0, "max_y": 0,
            })
            wx, wy, ww, wh = data["left"][i], data["top"][i], data["width"][i], data["height"][i]
            bucket["words"].append(word)
            bucket["word_objs"].append({"text": word, "x": int(wx), "y": int(wy), "w": int(ww), "h": int(wh), "ocr_conf": conf_val})
            if conf_val is not None:
                bucket["confs"].append(conf_val)
            bucket["x"] = min(bucket["x"], wx)
            bucket["y"] = min(bucket["y"], wy)
            bucket["max_x"] = max(bucket["max_x"], wx + ww)
            bucket["max_y"] = max(bucket["max_y"], wy + wh)
        lines = [
            {
                "text": " ".join(v["words"]),
                "x": int(v["x"]),
                "y": int(v["y"]),
                "w": int(max(0, v["max_x"] - v["x"])),
                "h": int(max(0, v["max_y"] - v["y"])),
                "words": v["word_objs"],
                "ocr_conf": round(sum(v["confs"]) / len(v["confs"]), 1) if v["confs"] else None,
            }
            for v in grouped.values()
        ]
        return ("Completed" if lines else "Empty"), lines, grid_info, None, "Tesseract"
    except Exception as exc:
        return "Failed", [], None, str(exc), "Tesseract"


def _extract_ocr_and_grid_from_image(image_path):
    path_obj = Path(image_path)
    if not path_obj.is_file():
        return "Failed", "", [], None, "Timetable image file was not found.", "None"

    tess_res = _run_tesseract_ocr_with_grid(path_obj)
    if tess_res is not None:
        status, lines, grid_info, err, engine = tess_res
    elif os.name == "nt":
        try:
            status, lines, grid_info, err, engine = _run_winrt_ocr_with_grid(path_obj)
        except subprocess.TimeoutExpired:
            return "Failed", "", [], None, "OCR timed out while scanning image; you can enter the timetable manually.", "Windows.Media.Ocr"
        except Exception as exc:
            return "Unavailable", "", [], None, f"OCR unavailable ({exc}); please enter the timetable manually.", "None"
    else:
        return "Unavailable", "", [], None, "No local OCR engine is installed; please enter the timetable manually.", "None"

    lines.sort(key=lambda item: (item["y"], item["x"]))
    raw_text = "\n".join(item["text"] for item in lines)
    return status, raw_text, lines, grid_info, err, engine


def extract_ocr_lines_from_image(image_path):
    """
    Extract text lines with bounding boxes from a timetable image.
    Returns (status, raw_text, lines, message).
    """
    status, raw_text, lines, _grid, err, _engine = _extract_ocr_and_grid_from_image(image_path)
    return status, raw_text, lines, err


def _clean_ocr_time_text(text):
    """Normalize common OCR digit/separator artifacts inside time expressions."""
    cleaned = str(text or "")
    cleaned = cleaned.replace("\n", " ")
    # Separate day words glued directly onto times like 'Monday08:00'
    cleaned = re.sub(r"([A-Za-z])(\d)", r"\1 \2", cleaned)
    # Fix O/o inside digit clusters like 08:OO -> 08:00
    cleaned = re.sub(r"(?<=[\d:.])[Oo](?=[\d:.Oo])|(?<=[\d:.Oo])[Oo](?=[\d:.])", "0", cleaned)
    # Fix l/I at start of hour like l0:00 -> 10:00 or 10:l5 -> 10:15
    cleaned = re.sub(r"(?<![A-Za-z])[lI](?=\d[:.]\d{2})", "1", cleaned)
    cleaned = re.sub(r"(?<=[:.])[lI](?=\d)", "1", cleaned)
    # Collapse single space inside broken 2-digit hour/minute like '1 1:00' -> '11:00'
    cleaned = re.sub(r"\b([012])\s+(\d\s*[:.]\s*\d{2})\b", r"\1\2", cleaned)
    cleaned = re.sub(r"(\d)\s*([:.])\s*(\d{2})", r"\1:\3", cleaned)
    cleaned = " ".join(cleaned.split())
    return cleaned


def _to_24h(hour, minute, ampm=None, prev_end_hhmm=None):
    h = int(hour)
    m = int(minute)
    if m < 0 or m > 59:
        return None
    if ampm:
        ap = ampm.lower()
        if ap == "pm" and h < 12:
            h += 12
        elif ap == "am" and h == 12:
            h = 0
    else:
        # Ordered college timetable heuristic: 01:00–07:59 without AM/PM are afternoon/evening (13:00–19:59).
        if 1 <= h <= 7:
            h += 12
        elif prev_end_hhmm and h < 12:
            prev_h = int(prev_end_hhmm.split(":")[0])
            if f"{h:02d}:{m:02d}" < prev_end_hhmm and prev_h >= 12:
                h += 12
    if not (0 <= h <= 23):
        return None
    return f"{h:02d}:{m:02d}"


def _extract_time_range(text, prev_end_hhmm=None):
    cleaned = _clean_ocr_time_text(text)
    m = _TIME_RANGE_RE.search(cleaned)
    if not m:
        return None, None, None
    s_ampm = m.group(3)
    e_ampm = m.group(6)
    s_h = int(m.group(1))
    e_h = int(m.group(4))
    if not s_ampm and e_ampm and s_h <= e_h:
        s_ampm = e_ampm
    start_hhmm = _to_24h(s_h, m.group(2), s_ampm, prev_end_hhmm=prev_end_hhmm)
    end_hhmm = _to_24h(e_h, m.group(5), e_ampm, prev_end_hhmm=start_hhmm)
    if not start_hhmm or not end_hhmm:
        return None, None, None
    # Handle 12.00 to 01.00 or 11.00 to 01.00 crossing noon
    if end_hhmm <= start_hhmm and not e_ampm and 1 <= e_h <= 11:
        end_hhmm = f"{e_h + 12:02d}:{int(m.group(5)):02d}"
    return start_hhmm, end_hhmm, (m.start(), m.end(), cleaned)


def _detect_day_tokens_all(text):
    """Return list of (day_idx, raw_token) found in text in appearance order."""
    tokens = re.findall(r"[A-Za-z0-9]+", str(text or "").lower())
    found = []
    seen = set()
    for tok in tokens:
        matched_idx = None
        if tok in DAY_ALIASES:
            matched_idx = DAY_ALIASES[tok]
        elif len(tok) >= 4:
            for alias, idx in DAY_ALIASES.items():
                if len(alias) >= 4 and tok[:3] == alias[:3] and abs(len(tok) - len(alias)) <= 2:
                    matched_idx = idx
                    break
        if matched_idx is not None and matched_idx not in seen:
            seen.add(matched_idx)
            found.append((matched_idx, tok))
    return found


def _detect_day_token(text):
    found = _detect_day_tokens_all(text)
    return found[0] if found else (None, None)


def _detect_type_and_room(text):
    lower = text.lower()
    is_practical = bool(re.search(r"\b(practical|prac|lab|pr)\b", lower))
    lec_type = "Practical" if is_practical else "Theory"

    room = ""
    room_match = re.search(
        r"\b((?:room|rm|hall|cr)\s*[-:#]?\s*[A-Za-z0-9-]+)\b",
        text,
        re.IGNORECASE,
    )
    if room_match:
        room = room_match.group(1).strip()
    return lec_type, room


def _extract_subject_code_and_name(text):
    """Split a cell text into normalized (subject_code, subject_name) without inventing data."""
    cleaned = " ".join(str(text or "").split()).strip(" -–:,;/|")
    if not cleaned:
        return "", ""

    # Preserve leading "Lab:" prefix clearly
    code_match = _SUBJECT_CODE_RE.search(cleaned)
    subject_code = ""
    subject_name = cleaned
    if code_match:
        raw_code = code_match.group(1).strip()
        # Normalize common lowercase OCR prefix like "vs 361" -> "VS 361", "stcsdt 31" -> "STCSDT 31"
        m_parts = re.match(r"^([A-Za-z]{2,8})[\s\-]?(\d{2,4}[A-Za-z]?)$", raw_code)
        if m_parts:
            prefix = m_parts.group(1).upper()
            num = m_parts.group(2)
            # Avoid misclassifying words like "Lab 2" or "Room 101" or "Sem 6" or "Div 3"
            if prefix not in ("LAB", "ROOM", "RM", "SEM", "DIV", "HALL", "CR", "YEAR", "PART", "NO", "TO", "AM", "PM"):
                subject_code = f"{prefix} {num}"
                rem = (cleaned[:code_match.start()] + " " + cleaned[code_match.end():]).strip()
                rem = " ".join(rem.split()).strip(" -–:,;/|()")
                subject_name = rem

    # Title-case single trailing OCR word like "Lab: Big Data analysis" -> "Lab: Big Data Analysis"
    if subject_name.lower().startswith("lab:") and subject_name.endswith(" analysis"):
        subject_name = subject_name[:-9] + " Analysis"
    return subject_code, subject_name


def _extract_cell_teacher_and_division(text):
    """Extract optional teacher name/initials and division hints inside a cell."""
    teacher_name = ""
    division = ""
    remaining = str(text or "")

    m_teacher = _TEACHER_PREFIX_RE.search(remaining)
    if m_teacher:
        teacher_name = " ".join(m_teacher.group(1).split()).strip(" -:,;")
        teacher_name = re.sub(r"^(?:Faculty|Teacher)\s*[:\-]?\s*", "", teacher_name, flags=re.IGNORECASE).strip()
        remaining = (remaining[:m_teacher.start()] + " " + remaining[m_teacher.end():]).strip()

    # Preserve hyphenated/bracketed/parenthesized teacher initials like "(SAD)", "[MKP]", "- AYT", "/ RSJ"
    _non_teacher_acronyms = {
        "EXTRA", "LAB", "PRAC", "THEO", "SEM", "DIV", "ARVR", "AR", "VR",
        "AI", "ML", "DS", "OS", "DB", "CS", "IT", "HR", "PR", "VS", "III",
        "II", "IV", "VI", "NEW", "OLD", "ALL", "BSC", "MSC", "BVOC", "BCA", "MCA",
    }
    if not teacher_name:
        m_init = re.search(r"[\(\[]\s*([A-Z]{2,5})\s*[\)\]]", remaining)
        if m_init and m_init.group(1).upper() not in _non_teacher_acronyms:
            teacher_name = m_init.group(1).upper()
            remaining = (remaining[:m_init.start()] + " " + remaining[m_init.end():]).strip()

    if not teacher_name:
        m_sep = re.search(r"(?:\s[-–/]\s*|\s{2,})([A-Z]{2,4})\s*$", remaining)
        if m_sep and m_sep.group(1).upper() not in _non_teacher_acronyms:
            teacher_name = m_sep.group(1).upper()
            remaining = remaining[:m_sep.start()].strip()

    m_div = re.search(r"\b(?:Div(?:ision)?)\s*[-:#]?\s*([A-Za-z0-9]{1,5})\b", remaining, re.IGNORECASE)
    if m_div:
        division = m_div.group(1).strip()
        remaining = (remaining[:m_div.start()] + " " + remaining[m_div.end():]).strip()

    return teacher_name, division, remaining


def _strip_metadata_for_subject(text, day_tok=None, time_span=None, room="", teacher_name=""):
    cleaned = _clean_ocr_time_text(text)
    if time_span is not None:
        s_idx, e_idx, norm_text = time_span
        cleaned = norm_text[:s_idx] + " " + norm_text[e_idx:]
    if day_tok:
        cleaned = re.sub(rf"\b{re.escape(day_tok)}\b", " ", cleaned, flags=re.IGNORECASE)
    if room:
        cleaned = cleaned.replace(room, " ")
    if teacher_name:
        cleaned = cleaned.replace(teacher_name, " ")
    cleaned = re.sub(r"\b(theory|practical|lecture|session)\b", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"[|•·]+", " ", cleaned)
    cleaned = re.sub(r"\(\s*\)", " ", cleaned)
    cleaned = " ".join(cleaned.split()).strip(" -–:,;/")
    return cleaned


def _parse_flexible_date(day_s, month_s, year_s=None):
    try:
        d = int(day_s)
        m = int(month_s)
        y = int(year_s) if year_s else ist_now().year
        if y < 100:
            y += 2000
        return date(y, m, d).isoformat()
    except (TypeError, ValueError):
        return None


def extract_timetable_metadata(lines):
    """
    Extract document-level semester timetable metadata (semester, academic year,
    class, division, teacher, effective start/end dates) when present in OCR/PDF text.
    Never invents missing fields.
    """
    raw_lines = [
        (item["text"] if isinstance(item, dict) else str(item)).strip()
        for item in (lines or [])
    ]
    joined = "\n".join(line for line in raw_lines if line)
    meta = {
        "semester": "",
        "semester_number": None,
        "academic_year": "",
        "class_name": "",
        "division": "",
        "teacher_name": "",
        "effective_from": "",
        "effective_to": "",
    }
    if not joined:
        return meta

    ay_match = re.search(r"\b(20\d{2})\s*[-–/]\s*(20\d{2}|\d{2})\b", joined)
    if ay_match:
        y1 = ay_match.group(1)
        y2 = ay_match.group(2)
        if len(y2) == 2:
            y2 = y1[:2] + y2
        meta["academic_year"] = f"{y1}-{y2}"

    sem_match = re.search(
        r"\bSem(?:ester)?\.?\s*[-:#]?\s*(XII|XI|X|IX|VIII|VII|VI|IV|V|III|II|I|1[0-2]|[1-9])\b",
        joined,
        re.IGNORECASE,
    )
    if sem_match:
        token = sem_match.group(1).upper()
        meta["semester"] = f"Semester {token}"
        meta["semester_number"] = int(token) if token.isdigit() else _ROMAN_TO_INT.get(token.lower())

    cls_match = re.search(
        r"(?:Class|Programme|Program|Course|Department\s+of)\s*[:\-]\s*([^\n|]+)",
        joined,
        re.IGNORECASE,
    )
    if cls_match:
        meta["class_name"] = " ".join(cls_match.group(1).split())[:100]
    else:
        prog_match = re.search(
            r"\b((?:FY|SY|TY|B\.?Voc|B\.?Sc|M\.?Sc|BCA|MCA|B\.?Tech|B\.?E)\b[^\n|]{0,55})",
            joined,
            re.IGNORECASE,
        )
        if prog_match:
            candidate_cls = " ".join(prog_match.group(1).split())
            candidate_cls = re.split(
                r"\b(?:Div(?:ision)?|Sem(?:ester)?|Time\s*Table)\b", candidate_cls, flags=re.IGNORECASE
            )[0].strip(" -:,")
            if len(candidate_cls) >= 3:
                meta["class_name"] = candidate_cls[:100]

    div_match = re.search(r"\bDiv(?:ision)?\s*[:\-]?\s*([A-Za-z0-9]{1,8})\b", joined, re.IGNORECASE)
    if div_match:
        meta["division"] = div_match.group(1).strip()

    t_match = re.search(
        r"(?:Class\s*Teacher|Faculty|Teacher\s*Name|Coordinator)\s*[:\-]\s*([^\n|]+)",
        joined,
        re.IGNORECASE,
    )
    if t_match:
        meta["teacher_name"] = " ".join(t_match.group(1).split())[:80]

    range_match = re.search(
        r"(?:effective\s*(?:from)?|w\.?e\.?f\.?|valid\s*from)\s*[:\-]?\s*"
        r"(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})"
        r"(?:\s*(?:to|-|–|until)\s*(\d{1,2})[./-](\d{1,2})[./-](\d{2,4}))?",
        joined,
        re.IGNORECASE,
    )
    if range_match:
        eff_from = _parse_flexible_date(range_match.group(1), range_match.group(2), range_match.group(3))
        if eff_from:
            meta["effective_from"] = eff_from
        if range_match.group(4):
            eff_to = _parse_flexible_date(range_match.group(4), range_match.group(5), range_match.group(6))
            if eff_to:
                meta["effective_to"] = eff_to

    return meta


def _build_candidate_entry(
    day_idx,
    raw_text,
    start_time,
    end_time,
    default_class_name="",
    default_division="",
    default_teacher="",
    effective_from="",
    effective_to="",
    day_tok=None,
    time_span=None,
    is_extra=False,
    cell_ref="",
    source_time_label="",
    ocr_conf=None,
):
    """Build a standardized candidate timetable entry without inventing missing fields."""
    orig_raw = " ".join(str(raw_text or "").split())
    source_text = orig_raw
    if time_span is not None:
        s_idx, e_idx, norm_text = time_span
        source_text = norm_text[:s_idx] + " " + norm_text[e_idx:]
    if day_tok:
        source_text = re.sub(rf"\b{re.escape(day_tok)}\b", " ", source_text, flags=re.IGNORECASE)

    if re.search(r"\bextra\b", source_text, re.IGNORECASE):
        is_extra = True
        source_text = re.sub(r"\(\s*extra\s*\)|\bextra\b", " ", source_text, flags=re.IGNORECASE)

    teacher_in_cell, div_in_cell, cleaned_text = _extract_cell_teacher_and_division(source_text)
    lec_type, room = _detect_type_and_room(cleaned_text)
    subj_cleaned = _strip_metadata_for_subject(cleaned_text, room=room)
    if not subj_cleaned or subj_cleaned.lower() in _NON_SLOT_KEYWORDS or subj_cleaned.lower() in _HEADER_NOISE_TOKENS:
        return None

    subject_code, subject_name = _extract_subject_code_and_name(subj_cleaned)
    if subject_code and subject_name:
        full_subject = f"{subject_code} — {subject_name}"
    elif subject_code:
        full_subject = subject_code
    else:
        full_subject = subject_name

    # If the cell clearly came from a 3–4 hour morning block (e.g. 08:00-12:00) and contains "Lab", keep Practical
    if lec_type == "Theory" and re.search(r"\blab\b", full_subject, re.IGNORECASE):
        lec_type = "Practical"

    uncertain = []
    warnings = []
    if day_idx is None or not (0 <= int(day_idx) <= 6):
        day_val = None
        day_name = ""
        uncertain.append("day_of_week")
        warnings.append("Day unclear — select day")
    else:
        day_val = int(day_idx)
        day_name = DAY_NAMES[day_val]

    if not full_subject or len(full_subject) < 2:
        full_subject = ""
        uncertain.append("subject")
        warnings.append("Subject unclear — enter subject")

    if not start_time or not end_time or end_time <= start_time:
        uncertain.extend([f for f in ("start_time", "end_time") if f not in uncertain])
        warnings.append("Time unclear — verify start/end time")
        if start_time and end_time and end_time <= start_time:
            end_time = ""

    # Duration sanity warning (> 6 hours or < 20 min) without blocking extraction
    if start_time and end_time and end_time > start_time:
        sh, sm = map(int, start_time.split(":"))
        eh, em = map(int, end_time.split(":"))
        dur_min = (eh * 60 + em) - (sh * 60 + sm)
        if dur_min < 20 or dur_min > 360:
            uncertain.append("duration")
            warnings.append(f"Unusual duration ({dur_min} min) — verify times")

    # Confidence level is grounded in validation + actual Tesseract confidence when present
    if not full_subject or day_val is None or not start_time or not end_time:
        conf_level = "missing"
    elif uncertain or (ocr_conf is not None and ocr_conf < 65.0):
        conf_level = "needs_review"
    else:
        conf_level = "high"

    note_parts = []
    if is_extra:
        note_parts.append("Extra lecture")

    return {
        "day_of_week": day_val,
        "day_name": day_name,
        "subject_code": subject_code,
        "subject_name": subject_name,
        "subject": full_subject,
        "start_time": start_time or "",
        "end_time": end_time or "",
        "lecture_type": lec_type,
        "is_extra": bool(is_extra),
        "room": room,
        "notes": "; ".join(note_parts),
        "assigned_teacher": teacher_in_cell or default_teacher or "",
        "class_name": default_class_name,
        "division": div_in_cell or default_division,
        "effective_from": effective_from or "",
        "effective_to": effective_to or "",
        "source_cell": cell_ref,
        "source_time_label": source_time_label,
        "raw_text": orig_raw,
        "ocr_conf": ocr_conf,
        "confidence": "low" if conf_level != "high" else "high",
        "confidence_level": conf_level,
        "uncertain_fields": uncertain,
        "warning": "; ".join(warnings),
    }


def _extract_from_cv2_grid(lines, grid_info, meta, default_class_name="", default_division=""):
    """
    Assign OCR text lines/words precisely into physical OpenCV table cells (row, col),
    merging multi-line cells (e.g. wrapped Time column or Subject Code + Name + Teacher)
    and honoring physical merged cell spans.
    """
    if not grid_info:
        return [], None
    x_coords = grid_info["x_coords"]
    y_coords = grid_info["y_coords"]
    v_mask = grid_info["v_mask"]
    h_mask = grid_info["h_mask"]
    n_rows = len(y_coords) - 1
    n_cols = len(x_coords) - 1
    if n_rows < 2 or n_cols < 3:
        return [], None

    # Build matrix of OCR text pieces by (row, col)
    cell_items = [[[] for _ in range(n_cols)] for _ in range(n_rows)]

    def _locate(px, py, coords_x, coords_y):
        ci = -1
        for i in range(len(coords_x) - 1):
            if coords_x[i] <= px < coords_x[i + 1]:
                ci = i
                break
        ri = -1
        for i in range(len(coords_y) - 1):
            if coords_y[i] <= py < coords_y[i + 1]:
                ri = i
                break
        return ri, ci

    for item in lines:
        words = item.get("words") or []
        if words:
            # Place each word individually so adjacent columns accidentally joined by OCR stay separated,
            # while keeping its vertical center, height, line_idx, and word_idx for exact reading order.
            for w in words:
                ww = max(1, int(w.get("w") or 0))
                wh = max(1, int(w.get("h") or 0))
                wx = int(w.get("x") or 0) + ww // 2
                wy = int(w.get("y") or 0) + wh // 2
                ri, ci = _locate(wx, wy, x_coords, y_coords)
                if 0 <= ri < n_rows and 0 <= ci < n_cols:
                    cell_items[ri][ci].append({
                        "y": wy,
                        "x": wx,
                        "h": wh,
                        "text": str(w["text"]).strip(),
                        "ocr_conf": w.get("ocr_conf"),
                        "line_idx": w.get("line_idx"),
                        "word_idx": int(w.get("word_idx") or 0),
                    })
        else:
            cw = max(1, int(item.get("w") or 0))
            ch = max(1, int(item.get("h") or 0))
            cx = int(item.get("x") or 0) + cw // 2
            cy = int(item.get("y") or 0) + ch // 2
            ri, ci = _locate(cx, cy, x_coords, y_coords)
            if 0 <= ri < n_rows and 0 <= ci < n_cols:
                cell_items[ri][ci].append({
                    "y": cy,
                    "x": cx,
                    "h": ch,
                    "text": str(item["text"]).strip(),
                    "ocr_conf": item.get("ocr_conf"),
                    "line_idx": item.get("line_idx"),
                    "word_idx": 0,
                })

    def _cell_text_and_conf(ri, ci):
        items = [p for p in cell_items[ri][ci] if p["text"]]
        if not items:
            return "", None
        # Cluster tokens into true horizontal text rows using their vertical centers & heights
        # (avoids brittle fixed buckets like y // 14 that swap words on the same baseline).
        items_by_y = sorted(items, key=lambda p: (p["y"], p["x"]))
        row_clusters = []
        for p in items_by_y:
            placed = False
            for cl in row_clusters:
                tol = max(10, int(max(cl["avg_h"], p["h"]) * 0.65))
                same_line = (
                    p.get("line_idx") is not None
                    and p["line_idx"] in cl["line_ids"]
                )
                if same_line or abs(p["y"] - cl["avg_y"]) <= tol:
                    cl["items"].append(p)
                    n = len(cl["items"])
                    cl["avg_y"] = cl["avg_y"] + (p["y"] - cl["avg_y"]) / n
                    cl["avg_h"] = max(cl["avg_h"], p["h"])
                    if p.get("line_idx") is not None:
                        cl["line_ids"].add(p["line_idx"])
                    placed = True
                    break
            if not placed:
                row_clusters.append({
                    "avg_y": float(p["y"]),
                    "avg_h": float(p["h"]),
                    "line_ids": {p["line_idx"]} if p.get("line_idx") is not None else set(),
                    "items": [p],
                })
        row_clusters.sort(key=lambda cl: cl["avg_y"])
        ordered_words = []
        confs = []
        for cl in row_clusters:
            cl["items"].sort(key=lambda p: (p["x"], p.get("word_idx", 0)))
            for p in cl["items"]:
                ordered_words.append(p["text"])
                if p.get("ocr_conf") is not None:
                    confs.append(p["ocr_conf"])
        txt = " ".join(ordered_words).strip()
        avg_conf = round(sum(confs) / len(confs), 1) if confs else None
        return txt, avg_conf

    # Identify header row with >= 2 weekday tokens (days as columns)
    header_row_idx = None
    day_cols = {}
    for ri in range(min(3, n_rows)):
        found_days = {}
        for ci in range(n_cols):
            txt, _ = _cell_text_and_conf(ri, ci)
            d_idx, d_tok = _detect_day_token(txt)
            stripped = _strip_metadata_for_subject(txt, day_tok=d_tok)
            if d_idx is not None and len(stripped) <= 4:
                found_days[ci] = d_idx
        if len(found_days) > len(day_cols) and len(found_days) >= 2:
            day_cols = found_days
            header_row_idx = ri

    if header_row_idx is None:
        return [], None

    # Identify the Time column (first column not in day_cols containing >= 2 parseable time ranges)
    time_col_idx = None
    best_time_count = 0
    for ci in range(n_cols):
        if ci in day_cols:
            continue
        t_cnt = 0
        prev_end = None
        for ri in range(header_row_idx + 1, n_rows):
            txt, _ = _cell_text_and_conf(ri, ci)
            st, et, _ = _extract_time_range(txt, prev_end_hhmm=prev_end)
            if st and et:
                t_cnt += 1
                prev_end = et
        if t_cnt > best_time_count:
            best_time_count = t_cnt
            time_col_idx = ci

    if time_col_idx is None or best_time_count < 2:
        return [], None

    # Check if there is a division/year merged column (e.g. "III")
    for ci in range(n_cols):
        if ci in day_cols or ci == time_col_idx:
            continue
        col_texts = [_cell_text_and_conf(ri, ci)[0] for ri in range(header_row_idx + 1, n_rows)]
        non_empty = [t.strip() for t in col_texts if t.strip()]
        if len(non_empty) == 1 and re.fullmatch(r"(?:I|II|III|IV|V|VI|A|B|C|D|1|2|3|4)", non_empty[0], re.IGNORECASE):
            if not meta.get("division"):
                meta["division"] = non_empty[0]

    # Parse ordered time rows using previous row's end time for AM/PM disambiguation
    time_rows = {}
    ordered_time_rows = []
    prev_end = None
    for ri in range(header_row_idx + 1, n_rows):
        txt, _ = _cell_text_and_conf(ri, time_col_idx)
        st, et, _ = _extract_time_range(txt, prev_end_hhmm=prev_end)
        is_extra_row = bool(re.search(r"\bextra\b", txt, re.IGNORECASE))
        if st and et:
            time_rows[ri] = {"start_time": st, "end_time": et, "label": txt, "is_extra": is_extra_row}
            ordered_time_rows.append({"row_idx": ri, "start_time": st, "end_time": et, "label": txt, "is_extra": is_extra_row})
            prev_end = et

    eff_class = default_class_name or meta.get("class_name", "")
    eff_div = default_division or meta.get("division", "")

    candidates = []
    visited = set()
    sorted_day_cols = sorted(day_cols.items(), key=lambda kv: kv[0])
    for ri in sorted(time_rows.keys()):
        tinfo = time_rows[ri]
        for ci, day_idx in sorted_day_cols:
            if (ri, ci) in visited:
                continue
            txt, avg_conf = _cell_text_and_conf(ri, ci)
            if not txt:
                continue
            # Detect vertical merged span (missing horizontal border between ri and ri+1 in this column)
            end_ri = ri
            while (
                (end_ri + 1) in time_rows
                and not _has_border_segment(
                    h_mask, x_coords[ci] + 8, y_coords[end_ri + 1], x_coords[ci + 1] - 8, y_coords[end_ri + 1], orientation="h"
                )
            ):
                end_ri += 1
                visited.add((end_ri, ci))
                extra_txt, _ = _cell_text_and_conf(end_ri, ci)
                if extra_txt:
                    txt = (txt + " " + extra_txt).strip()

            # Check cell-local explicit time override
            cell_st, cell_et, cell_span = _extract_time_range(txt, prev_end_hhmm=tinfo["start_time"])
            use_start = cell_st or tinfo["start_time"]
            use_end = cell_et or time_rows[end_ri]["end_time"]

            cand = _build_candidate_entry(
                day_idx=day_idx,
                raw_text=txt,
                start_time=use_start,
                end_time=use_end,
                default_class_name=eff_class,
                default_division=eff_div,
                default_teacher=meta.get("teacher_name", ""),
                effective_from=meta.get("effective_from", ""),
                effective_to=meta.get("effective_to", ""),
                time_span=cell_span,
                is_extra=tinfo["is_extra"],
                cell_ref=f"R{ri - header_row_idx}C{ci}",
                source_time_label=tinfo["label"],
                ocr_conf=avg_conf,
            )
            if cand is not None:
                candidates.append(cand)

    detected_days = [DAY_NAMES[d] for _c, d in sorted_day_cols]
    grid_meta = {
        "days": detected_days,
        "day_indices": [d for _c, d in sorted_day_cols],
        "time_rows": ordered_time_rows,
        "row_count": len(ordered_time_rows),
        "orientation": "days_as_columns",
        "method": "opencv_grid",
    }
    return candidates, grid_meta


def _group_multiline_time_headers(lines):
    """
    Merge wrapped 2–3 line time labels in the same column (e.g. '08.00 to' + '12.00' + '(Extra)')
    so borderless grid parsing also handles wrapped Time columns cleanly.
    """
    sorted_lines = sorted(lines, key=lambda i: (i["x"], i["y"]))
    consumed = set()
    merged = []
    time_fragment_re = re.compile(r"\b\d{1,2}[:.]\d{2}\b|\bto\b|\(?\s*extra\s*\)?", re.IGNORECASE)

    for idx, item in enumerate(sorted_lines):
        if idx in consumed:
            continue
        txt = item["text"].strip()
        # Look for starting fragment like "08.00 to" or "08:00 -"
        if re.search(r"\d{1,2}[:.]\d{2}\s*(?:to|-|–|—)\s*$", txt, re.IGNORECASE):
            combined = txt
            x0, y0 = item["x"], item["y"]
            x1, y1 = item["x"] + item["w"], item["y"] + item["h"]
            cx = (x0 + x1) // 2
            consumed.add(idx)
            for j in range(idx + 1, len(sorted_lines)):
                if j in consumed:
                    continue
                nxt = sorted_lines[j]
                ncx = nxt["x"] + nxt["w"] // 2
                if abs(ncx - cx) <= max(60, item["w"]) and 0 <= (nxt["y"] - y1) <= max(45, item["h"] * 2):
                    if time_fragment_re.search(nxt["text"]):
                        combined = combined + " " + nxt["text"].strip()
                        x0 = min(x0, nxt["x"])
                        x1 = max(x1, nxt["x"] + nxt["w"])
                        y1 = max(y1, nxt["y"] + nxt["h"])
                        consumed.add(j)
                        if not re.search(r"\(?\s*extra\s*\)?", nxt["text"], re.IGNORECASE) and len(re.findall(r"\d{1,2}[:.]\d{2}", combined)) >= 2:
                            # Peek one more line for optional "(Extra)"
                            continue
            merged.append({
                "text": combined,
                "x": x0, "y": y0, "w": max(1, x1 - x0), "h": max(1, y1 - y0),
                "ocr_conf": item.get("ocr_conf"),
            })
        else:
            merged.append(item)
    return merged


def _parse_grid_from_lines(lines, meta, default_class_name="", default_division=""):
    """Parse 2D grid timetables with wrapped-time grouping and cell clustering."""
    norm_lines = _group_multiline_time_headers(lines)
    day_headers = []
    time_headers = []
    other_cells = []

    for item in norm_lines:
        txt = item["text"]
        x = int(item.get("x") or 0)
        y = int(item.get("y") or 0)
        w = max(1, int(item.get("w") or 0))
        h = max(1, int(item.get("h") or 0))
        cx = x + w // 2
        cy = y + h // 2
        s_t, e_t, span = _extract_time_range(txt)
        d_idx, d_tok = _detect_day_token(txt)
        stripped = _strip_metadata_for_subject(txt, day_tok=d_tok, time_span=span)
        stripped_no_extra = re.sub(r"\(?\s*extra\s*\)?", "", stripped, flags=re.IGNORECASE).strip()

        if d_idx is not None and s_t is None and len(stripped) <= 3:
            day_headers.append({"day": d_idx, "x": x, "y": y, "w": w, "h": h, "cx": cx, "cy": cy, "text": txt})
        elif s_t is not None and d_idx is None and len(stripped_no_extra) <= 3:
            time_headers.append({
                "start": s_t, "end": e_t, "x": x, "y": y, "w": w, "h": h,
                "cx": cx, "cy": cy, "text": txt,
                "is_extra": bool(re.search(r"\bextra\b", txt, re.IGNORECASE)),
            })
        else:
            other_cells.append({"text": txt, "x": x, "y": y, "w": w, "h": h, "cx": cx, "cy": cy, "ocr_conf": item.get("ocr_conf")})

    if len(day_headers) < 2 or len(time_headers) < 2:
        return []

    day_y_spread = max(d["cy"] for d in day_headers) - min(d["cy"] for d in day_headers)
    day_x_spread = max(d["cx"] for d in day_headers) - min(d["cx"] for d in day_headers)
    days_are_columns = day_x_spread > day_y_spread

    grouped_cells = {}
    sorted_times = sorted(time_headers, key=lambda t: (t["start"], t["cx"] if not days_are_columns else t["cy"]))

    for cell in other_cells:
        txt = cell["text"].strip()
        if not txt:
            continue
        cx, cy = cell["cx"], cell["cy"]
        x0, x1 = cell["x"], cell["x"] + cell["w"]
        y0, y1 = cell["y"], cell["y"] + cell["h"]

        if days_are_columns:
            min_header_y = min(d["y"] for d in day_headers)
            if cy < min_header_y - 10:
                continue
            nearest_day = min(day_headers, key=lambda d: abs(d["cx"] - cx))
            spanned_times = [
                t for t in sorted_times
                if (min(y1, t["y"] + t["h"]) - max(y0, t["y"])) > max(4, t["h"] * 0.25)
            ]
            if not spanned_times:
                spanned_times = [min(sorted_times, key=lambda t: abs(t["cy"] - cy))]
        else:
            min_header_x = min(d["x"] for d in day_headers)
            if cx < min_header_x - 10:
                continue
            nearest_day = min(day_headers, key=lambda d: abs(d["cy"] - cy))
            spanned_times = [
                t for t in sorted_times
                if (min(x1, t["x"] + t["w"]) - max(x0, t["x"])) > max(6, t["w"] * 0.25)
            ]
            if not spanned_times:
                spanned_times = [min(sorted_times, key=lambda t: abs(t["cx"] - cx))]

        start_time = min(t["start"] for t in spanned_times)
        end_time = max(t["end"] for t in spanned_times)
        is_extra = any(t.get("is_extra") for t in spanned_times)
        bucket_key = (nearest_day["day"], start_time, end_time, is_extra, spanned_times[0]["text"])
        grouped_cells.setdefault(bucket_key, []).append((cy, cx, txt, cell.get("ocr_conf")))

    candidates = []
    for (day_idx, start_time, end_time, is_extra, time_lbl), parts in grouped_cells.items():
        parts.sort(key=lambda p: (p[0], p[1]))
        combined_text = " ".join(p[2] for p in parts)
        if combined_text.strip().lower() in _NON_SLOT_KEYWORDS:
            continue
        confs = [p[3] for p in parts if p[3] is not None]
        avg_conf = round(sum(confs) / len(confs), 1) if confs else None
        cell_st, cell_et, cell_span = _extract_time_range(combined_text)
        use_start = cell_st or start_time
        use_end = cell_et or end_time
        cand = _build_candidate_entry(
            day_idx=day_idx,
            raw_text=combined_text,
            start_time=use_start,
            end_time=use_end,
            default_class_name=default_class_name or meta.get("class_name", ""),
            default_division=default_division or meta.get("division", ""),
            default_teacher=meta.get("teacher_name", ""),
            effective_from=meta.get("effective_from", ""),
            effective_to=meta.get("effective_to", ""),
            time_span=cell_span,
            is_extra=is_extra,
            source_time_label=time_lbl,
            ocr_conf=avg_conf,
        )
        if cand is not None:
            candidates.append(cand)
    return candidates


def _parse_pdf_tables(page, meta, default_class_name="", default_division=""):
    """Extract timetable entries from structured PyMuPDF table objects on a PDF page."""
    if not hasattr(page, "find_tables"):
        return []
    try:
        table_finder = page.find_tables()
        tables = getattr(table_finder, "tables", None) or []
    except Exception:
        return []

    candidates = []
    for tbl in tables:
        try:
            matrix = tbl.extract()
        except Exception:
            continue
        if not matrix or len(matrix) < 2 or len(matrix[0]) < 2:
            continue

        num_rows = len(matrix)
        num_cols = max(len(r) for r in matrix)
        grid = [list(r) + [None] * (num_cols - len(r)) for r in matrix]

        row0_days = {}
        row0_times = {}
        for c in range(num_cols):
            cell_txt = " ".join(str(grid[0][c] or "").split())
            if not cell_txt:
                continue
            d_idx, d_tok = _detect_day_token(cell_txt)
            s_t, e_t, span = _extract_time_range(cell_txt)
            stripped = _strip_metadata_for_subject(cell_txt, day_tok=d_tok, time_span=span)
            if d_idx is not None and s_t is None and len(stripped) <= 4:
                row0_days[c] = d_idx
            elif s_t is not None and d_idx is None:
                row0_times[c] = (s_t, e_t, cell_txt)

        col0_days = {}
        col0_times = {}
        for r in range(num_rows):
            cell_txt = " ".join(str(grid[r][0] or "").split())
            if not cell_txt:
                continue
            d_idx, d_tok = _detect_day_token(cell_txt)
            s_t, e_t, span = _extract_time_range(cell_txt)
            stripped = _strip_metadata_for_subject(cell_txt, day_tok=d_tok, time_span=span)
            if d_idx is not None and s_t is None and len(stripped) <= 4:
                col0_days[r] = d_idx
            elif s_t is not None and d_idx is None:
                col0_times[r] = (s_t, e_t, cell_txt)

        if len(col0_days) >= 2 and len(row0_times) >= 2:
            for r, day_idx in col0_days.items():
                c = 1
                while c < num_cols:
                    raw_val = grid[r][c]
                    if c not in row0_times or raw_val is None or not str(raw_val).strip():
                        c += 1
                        continue
                    cell_txt = " ".join(str(raw_val).split())
                    if cell_txt.lower() in _NON_SLOT_KEYWORDS:
                        c += 1
                        continue
                    end_c = c
                    while (end_c + 1) < num_cols and (end_c + 1) in row0_times and grid[r][end_c + 1] is None:
                        end_c += 1
                    start_time = row0_times[c][0]
                    end_time = row0_times[end_c][1]
                    cell_st, cell_et, cell_span = _extract_time_range(cell_txt)
                    if cell_st and cell_et:
                        start_time, end_time = cell_st, cell_et
                    cand = _build_candidate_entry(
                        day_idx=day_idx,
                        raw_text=cell_txt,
                        start_time=start_time,
                        end_time=end_time,
                        default_class_name=default_class_name or meta.get("class_name", ""),
                        default_division=default_division or meta.get("division", ""),
                        default_teacher=meta.get("teacher_name", ""),
                        effective_from=meta.get("effective_from", ""),
                        effective_to=meta.get("effective_to", ""),
                        time_span=cell_span,
                        source_time_label=row0_times[c][2],
                        cell_ref=f"R{r}C{c}",
                    )
                    if cand is not None:
                        candidates.append(cand)
                    c = end_c + 1
            continue

        if len(row0_days) >= 2 and len(col0_times) >= 2:
            for c, day_idx in row0_days.items():
                r = 1
                while r < num_rows:
                    raw_val = grid[r][c]
                    if r not in col0_times or raw_val is None or not str(raw_val).strip():
                        r += 1
                        continue
                    cell_txt = " ".join(str(raw_val).split())
                    if cell_txt.lower() in _NON_SLOT_KEYWORDS:
                        r += 1
                        continue
                    end_r = r
                    while (end_r + 1) < num_rows and (end_r + 1) in col0_times and grid[end_r + 1][c] is None:
                        end_r += 1
                    start_time = col0_times[r][0]
                    end_time = col0_times[end_r][1]
                    cell_st, cell_et, cell_span = _extract_time_range(cell_txt)
                    if cell_st and cell_et:
                        start_time, end_time = cell_st, cell_et
                    cand = _build_candidate_entry(
                        day_idx=day_idx,
                        raw_text=cell_txt,
                        start_time=start_time,
                        end_time=end_time,
                        default_class_name=default_class_name or meta.get("class_name", ""),
                        default_division=default_division or meta.get("division", ""),
                        default_teacher=meta.get("teacher_name", ""),
                        effective_from=meta.get("effective_from", ""),
                        effective_to=meta.get("effective_to", ""),
                        time_span=cell_span,
                        source_time_label=col0_times[r][2],
                        cell_ref=f"R{r}C{c}",
                    )
                    if cand is not None:
                        candidates.append(cand)
                    r = end_r + 1
            continue

        # Row-oriented fallback
        for r in range(num_rows):
            row_vals = [" ".join(str(v or "").split()) for v in grid[r] if v and str(v).strip()]
            if not row_vals:
                continue
            joined_row = " | ".join(row_vals)
            d_idx, d_tok = _detect_day_token(joined_row)
            s_t, e_t, span = _extract_time_range(joined_row)
            if s_t is None:
                continue
            cand = _build_candidate_entry(
                day_idx=d_idx,
                raw_text=joined_row,
                start_time=s_t,
                end_time=e_t,
                default_class_name=default_class_name or meta.get("class_name", ""),
                default_division=default_division or meta.get("division", ""),
                default_teacher=meta.get("teacher_name", ""),
                effective_from=meta.get("effective_from", ""),
                effective_to=meta.get("effective_to", ""),
                day_tok=d_tok,
                time_span=span,
                cell_ref=f"R{r}",
            )
            if cand is not None:
                candidates.append(cand)

    return candidates


def build_extraction_summary(entries, meta=None, grid_meta=None, engine="Windows.Media.Ocr", filename=""):
    """Compute honest extraction summary metrics, duplicate/overlap counts, and readiness state."""
    entries = entries or []
    meta = meta or {}
    valid_count = 0
    uncertain_count = 0
    duplicate_count = 0
    overlap_count = 0

    seen_exact = set()
    by_day = {}
    for ent in entries:
        d = ent.get("day_of_week")
        st = (ent.get("start_time") or "").strip()
        et = (ent.get("end_time") or "").strip()
        subj = (ent.get("subject") or "").strip()
        is_valid = (d is not None and 0 <= int(d) <= 6 and bool(subj) and bool(st) and bool(et) and et > st)
        if is_valid:
            valid_count += 1
        if ent.get("uncertain_fields") or not is_valid:
            uncertain_count += 1
        if is_valid:
            key = (int(d), st, et, subj.lower())
            if key in seen_exact:
                duplicate_count += 1
            seen_exact.add(key)
            by_day.setdefault(int(d), []).append((st, et, subj))

    for d_idx, slots in by_day.items():
        slots_sorted = sorted(slots, key=lambda x: (x[0], x[1]))
        for i in range(len(slots_sorted)):
            for j in range(i + 1, len(slots_sorted)):
                if slots_sorted[j][0] < slots_sorted[i][1]:
                    overlap_count += 1
                else:
                    break

    detected_day_indices = sorted({int(e["day_of_week"]) for e in entries if e.get("day_of_week") is not None})
    detected_weekdays = [DAY_NAMES[d] for d in detected_day_indices]
    time_slots = sorted({(e.get("start_time") or "", e.get("end_time") or "") for e in entries if e.get("start_time") and e.get("end_time")})

    if not entries:
        readiness = "Failed"
        status = "Failed"
    elif valid_count == 0:
        readiness = "Needs Review"
        status = "Needs Review"
    elif uncertain_count > 0 or duplicate_count > 0 or overlap_count > 0:
        readiness = "Needs Review"
        status = "Needs Review"
    else:
        readiness = "Valid"
        status = "Extracted"

    return {
        "filename": filename,
        "ocr_engine": engine,
        "extraction_method": (grid_meta or {}).get("method") or "line_fallback",
        "semester": meta.get("semester") or "",
        "academic_year": meta.get("academic_year") or "",
        "class_name": meta.get("class_name") or "",
        "division": meta.get("division") or "",
        "detected_weekdays": detected_weekdays,
        "detected_day_indices": detected_day_indices,
        "row_count": (grid_meta or {}).get("row_count") or len(time_slots),
        "time_slots_count": len(time_slots),
        "extracted_slots_count": len(entries),
        "parsed_valid_count": valid_count,
        "uncertain_count": uncertain_count,
        "duplicate_count": duplicate_count,
        "overlap_count": overlap_count,
        "readiness": readiness,
        "ocr_status": status,
    }


def parse_timetable_with_metadata(lines, default_class_name="", default_division="", grid_info=None):
    """
    Parse OCR/PDF text lines (with optional bounding boxes & OpenCV table grid) into:
      {"metadata": {...}, "entries": [...], "grid_meta": {...}}
    Never invents a subject, day, or time when OCR is uncertain; marks uncertain_fields instead.
    """
    meta = extract_timetable_metadata(lines)
    eff_class = default_class_name or meta.get("class_name", "")
    eff_div = default_division or meta.get("division", "")

    if not lines:
        return {"metadata": meta, "entries": [], "grid_meta": None}

    norm_lines = []
    for idx, item in enumerate(lines):
        if isinstance(item, dict):
            txt = str(item.get("text") or "").strip()
            if txt:
                norm_lines.append({
                    "text": txt,
                    "x": int(item.get("x") or 0),
                    "y": int(item.get("y") or idx * 20),
                    "w": int(item.get("w") or max(20, len(txt) * 8)),
                    "h": int(item.get("h") or 16),
                    "words": item.get("words") or [],
                    "ocr_conf": item.get("ocr_conf"),
                })
        else:
            txt = str(item or "").strip()
            if txt:
                norm_lines.append({
                    "text": txt, "x": 0, "y": idx * 20,
                    "w": max(20, len(txt) * 8), "h": 16,
                    "words": [], "ocr_conf": None,
                })

    # Stage 1: Prefer physical OpenCV grid extraction when available
    candidates = []
    grid_meta = None
    if grid_info is not None:
        candidates, grid_meta = _extract_from_cv2_grid(
            norm_lines, grid_info, meta, default_class_name=eff_class, default_division=eff_div
        )

    # Stage 2: Coordinate-based grid clustering with multi-line time merging
    if not candidates:
        candidates = _parse_grid_from_lines(
            norm_lines, meta, default_class_name=eff_class, default_division=eff_div
        )
        if candidates:
            grid_meta = {"method": "coordinate_grid"}

    # Stage 3: Line-by-line fallback (never emits pure weekday header rows as fake subjects!)
    if not candidates:
        sorted_lines = sorted(norm_lines, key=lambda i: (i["y"], i["x"]))
        rows = []
        for item in sorted_lines:
            if rows and abs(item["y"] - rows[-1]["y"]) <= max(14, item["h"] // 2):
                rows[-1]["items"].append(item)
            else:
                rows.append({"y": item["y"], "items": [item]})

        current_day = None
        for row in rows:
            joined = " ".join(i["text"] for i in sorted(row["items"], key=lambda k: k["x"]))
            d_tokens = _detect_day_tokens_all(joined)
            d_idx, d_tok = d_tokens[0] if d_tokens else (None, None)
            s_t, e_t, span = _extract_time_range(joined)

            # Skip table header rows containing 2+ weekdays and no time range
            if len(d_tokens) >= 2 and s_t is None:
                continue

            if d_idx is not None and s_t is None:
                stripped_day = _strip_metadata_for_subject(joined, day_tok=d_tok)
                if len(stripped_day) <= 4:
                    current_day = d_idx
                    continue

            if s_t is None:
                if d_idx is not None:
                    rem_no_day = _strip_metadata_for_subject(joined, day_tok=d_tok)
                    if rem_no_day and rem_no_day.lower() not in _NON_SLOT_KEYWORDS and rem_no_day.lower() not in _HEADER_NOISE_TOKENS:
                        cand = _build_candidate_entry(
                            day_idx=d_idx,
                            raw_text=joined,
                            start_time="",
                            end_time="",
                            default_class_name=eff_class,
                            default_division=eff_div,
                            default_teacher=meta.get("teacher_name", ""),
                            effective_from=meta.get("effective_from", ""),
                            effective_to=meta.get("effective_to", ""),
                            day_tok=d_tok,
                        )
                        if cand is not None:
                            candidates.append(cand)
                continue

            use_day = d_idx if d_idx is not None else current_day
            if d_idx is not None:
                current_day = d_idx
            cand = _build_candidate_entry(
                day_idx=use_day,
                raw_text=joined,
                start_time=s_t,
                end_time=e_t,
                default_class_name=eff_class,
                default_division=eff_div,
                default_teacher=meta.get("teacher_name", ""),
                effective_from=meta.get("effective_from", ""),
                effective_to=meta.get("effective_to", ""),
                day_tok=d_tok,
                time_span=span,
            )
            if cand is not None:
                candidates.append(cand)

    candidates.sort(
        key=lambda c: (
            c["start_time"] or "99:99",
            c["day_of_week"] if c["day_of_week"] is not None else 99,
            (c["subject"] or "").lower(),
        )
    )
    return {"metadata": meta, "entries": candidates, "grid_meta": grid_meta}


def parse_timetable_ocr_lines(lines, default_class_name="", default_division=""):
    """Parse OCR text lines (with bounding boxes) into candidate timetable entries for review."""
    return parse_timetable_with_metadata(
        lines,
        default_class_name=default_class_name,
        default_division=default_division,
    )["entries"]


def extract_timetable_from_file(file_path, default_class_name="", default_division=""):
    """
    Extract raw lines, metadata, structured extraction summary, and draft timetable entries
    from an image or PDF file.
    Returns dict with: ocr_status, raw_text, metadata, entries, summary, message.
    """
    path_obj = Path(file_path)
    if not path_obj.is_file():
        empty_meta = extract_timetable_metadata([])
        return {
            "ocr_status": "Failed",
            "raw_text": "",
            "metadata": empty_meta,
            "entries": [],
            "summary": build_extraction_summary([], empty_meta, None, "None", path_obj.name),
            "message": "Uploaded timetable file was not found.",
        }

    if path_obj.suffix.lower() != ".pdf":
        raw_status, raw_text, lines, grid_info, err, engine = _extract_ocr_and_grid_from_image(path_obj)
        parsed = parse_timetable_with_metadata(
            lines,
            default_class_name=default_class_name,
            default_division=default_division,
            grid_info=grid_info,
        )
        summary = build_extraction_summary(
            parsed["entries"], parsed["metadata"], parsed.get("grid_meta"), engine, path_obj.name
        )
        # Merge summary directly into metadata so existing JSON storage persists it safely
        meta_out = dict(parsed["metadata"])
        meta_out["extraction_summary"] = summary
        honest_status = summary["ocr_status"] if lines else raw_status
        return {
            "ocr_status": honest_status,
            "raw_text": raw_text,
            "metadata": meta_out,
            "entries": parsed["entries"],
            "summary": summary,
            "message": err or "",
        }

    # PDF path
    try:
        import pymupdf
    except ImportError:
        import fitz as pymupdf

    all_lines = []
    table_entries = []
    errors = []
    y_offset = 0
    used_engine = "PyMuPDF"

    with pymupdf.open(str(path_obj)) as pdf_doc:
        if len(pdf_doc) > MAX_TIMETABLE_PDF_PAGES:
            empty_meta = extract_timetable_metadata([])
            return {
                "ocr_status": "Failed",
                "raw_text": "",
                "metadata": empty_meta,
                "entries": [],
                "summary": build_extraction_summary([], empty_meta, None, used_engine, path_obj.name),
                "message": f"Timetable PDFs may contain at most {MAX_TIMETABLE_PDF_PAGES} pages.",
            }

        with tempfile.TemporaryDirectory(prefix="facetrack_tt_pdf_") as temp_dir:
            for page_index, page in enumerate(pdf_doc):
                page_rect = page.rect
                page_text = (page.get_text("text") or "").strip()
                non_ws = len(re.sub(r"\s+", "", page_text))
                if non_ws >= 20:
                    text_dict = page.get_text("dict")
                    for block in text_dict.get("blocks", []):
                        if block.get("type") != 0:
                            continue
                        for line in block.get("lines", []):
                            spans = line.get("spans", [])
                            txt = " ".join(str(sp.get("text") or "").strip() for sp in spans).strip()
                            if not txt:
                                continue
                            bbox = line.get("bbox") or (0, 0, 100, 14)
                            all_lines.append({
                                "text": txt,
                                "x": int(bbox[0]),
                                "y": int(bbox[1] + y_offset),
                                "w": int(max(1, bbox[2] - bbox[0])),
                                "h": int(max(1, bbox[3] - bbox[1])),
                            })
                    meta_so_far = extract_timetable_metadata(all_lines)
                    tbl_rows = _parse_pdf_tables(
                        page, meta_so_far,
                        default_class_name=default_class_name,
                        default_division=default_division,
                    )
                    table_entries.extend(tbl_rows)
                    y_offset += int(page_rect.height) + 40
                else:
                    pix = page.get_pixmap(matrix=pymupdf.Matrix(2, 2), alpha=False)
                    page_img = Path(temp_dir) / f"tt_page_{page_index + 1:03d}.png"
                    pix.save(str(page_img))
                    _, _, page_lines, page_grid, page_err, page_engine = _extract_ocr_and_grid_from_image(page_img)
                    used_engine = f"PyMuPDF+{page_engine}"
                    if page_lines:
                        parsed_page = parse_timetable_with_metadata(
                            page_lines,
                            default_class_name=default_class_name,
                            default_division=default_division,
                            grid_info=page_grid,
                        )
                        if parsed_page["entries"]:
                            table_entries.extend(parsed_page["entries"])
                        for item in page_lines:
                            all_lines.append({**item, "y": int(item["y"]) + y_offset})
                        y_offset += int(pix.height) + 40
                    elif page_err:
                        errors.append(f"Page {page_index + 1}: {page_err}")

    meta = extract_timetable_metadata(all_lines)
    raw_text = "\n".join(item["text"] for item in all_lines)
    if table_entries:
        for ent in table_entries:
            if not ent.get("class_name"):
                ent["class_name"] = default_class_name or meta.get("class_name", "")
            if not ent.get("division"):
                ent["division"] = default_division or meta.get("division", "")
            if not ent.get("assigned_teacher"):
                ent["assigned_teacher"] = meta.get("teacher_name", "")
            if not ent.get("effective_from"):
                ent["effective_from"] = meta.get("effective_from", "")
            if not ent.get("effective_to"):
                ent["effective_to"] = meta.get("effective_to", "")
        entries = table_entries
        entries.sort(
            key=lambda c: (
                c["start_time"] or "99:99",
                c["day_of_week"] if c["day_of_week"] is not None else 99,
                (c["subject"] or "").lower(),
            )
        )
        grid_meta = {"method": "pdf_table"}
    else:
        parsed_fb = parse_timetable_with_metadata(
            all_lines, default_class_name=default_class_name, default_division=default_division
        )
        entries = parsed_fb["entries"]
        grid_meta = parsed_fb.get("grid_meta")

    summary = build_extraction_summary(entries, meta, grid_meta, used_engine, path_obj.name)
    meta_out = dict(meta)
    meta_out["extraction_summary"] = summary
    honest_status = summary["ocr_status"] if all_lines else ("Failed" if errors else "Empty")
    return {
        "ocr_status": honest_status,
        "raw_text": raw_text,
        "metadata": meta_out,
        "entries": entries,
        "summary": summary,
        "message": "; ".join(errors),
    }
