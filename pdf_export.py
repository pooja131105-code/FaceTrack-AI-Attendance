import zlib


def _pdf_escape(text):
    s = str(text if text is not None else "")
    # Replace non-latin-1 characters safely for standard Type1 WinAnsiEncoding
    s = s.replace("—", "-").replace("–", "-").replace("·", "|").replace("•", "*")
    s = s.encode("latin-1", "replace").decode("latin-1")
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _truncate_chars(text, max_chars):
    s = str(text if text is not None else "")
    if len(s) <= max_chars:
        return s
    if max_chars <= 3:
        return s[:max_chars]
    return s[: max_chars - 3] + "..."


def build_report_pdf(
    title,
    subtitle_lines,
    summary_items,
    columns,
    rows,
    landscape=True,
):
    """
    Generate a clean, searchable A4 PDF report using standard PDF 1.4 objects
    and zlib-compressed content streams (zero external dependencies).

    columns: list of (header_text, width_ratio)
    rows: list of row iterables matching len(columns)
    """
    page_w, page_h = (842, 595) if landscape else (595, 842)
    margin_x = 36
    margin_top = 38
    margin_bottom = 34
    usable_w = page_w - 2 * margin_x

    total_ratio = sum(w for _, w in columns) or 1.0
    col_widths = [(w / total_ratio) * usable_w for _, w in columns]
    col_starts = []
    cx = margin_x
    for cw in col_widths:
        col_starts.append(cx)
        cx += cw

    # Estimate max characters per column at 8.5pt Helvetica (~4.6pt average width).
    col_max_chars = [max(4, int((cw - 8) / 4.7)) for cw in col_widths]

    pages_ops = []

    def new_page(is_first=False):
        ops = []
        y = page_h - margin_top

        # Header banner
        ops.append("0.086 0.176 0.298 rg")
        ops.append(f"{margin_x} {y - 22} {usable_w} 26 re f")
        ops.append("1 1 1 rg")
        ops.append(f"BT /F2 12 Tf {margin_x + 10} {y - 14} Td ({_pdf_escape(title)}) Tj ET")
        y -= 34

        if is_first:
            ops.append("0.28 0.34 0.42 rg")
            for sub in subtitle_lines or []:
                ops.append(f"BT /F1 8.5 Tf {margin_x} {y} Td ({_pdf_escape(sub)}) Tj ET")
                y -= 12

            if summary_items:
                summary_line = "   |   ".join(f"{k}: {v}" for k, v in summary_items)
                ops.append("0.94 0.96 0.98 rg")
                ops.append(f"{margin_x} {y - 14} {usable_w} 18 re f")
                ops.append("0.06 0.46 0.43 rg")
                ops.append(f"BT /F2 8.5 Tf {margin_x + 8} {y - 8} Td ({_pdf_escape(_truncate_chars(summary_line, 150))}) Tj ET")
                y -= 24

        # Table header
        ops.append("0.91 0.94 0.97 rg")
        ops.append(f"{margin_x} {y - 15} {usable_w} 18 re f")
        ops.append("0.086 0.176 0.298 rg")
        for idx, (hdr, _) in enumerate(columns):
            txt = _truncate_chars(hdr, col_max_chars[idx])
            ops.append(f"BT /F2 8.5 Tf {col_starts[idx] + 4:.1f} {y - 9} Td ({_pdf_escape(txt)}) Tj ET")
        y -= 20
        return ops, y

    ops, y = new_page(is_first=True)
    row_h = 15

    if not rows:
        ops.append("0.35 0.42 0.50 rg")
        ops.append(
            f"BT /F1 9.5 Tf {margin_x + 8} {y - 14} Td "
            f"({_pdf_escape('No attendance records matched the selected filters.')}) Tj ET"
        )
        pages_ops.append(ops)
    else:
        for r_idx, row in enumerate(rows):
            if y - row_h < margin_bottom + 14:
                pages_ops.append(ops)
                ops, y = new_page(is_first=False)

            if r_idx % 2 == 1:
                ops.append("0.975 0.982 0.99 rg")
                ops.append(f"{margin_x} {y - row_h + 3} {usable_w} {row_h} re f")

            ops.append("0.12 0.16 0.23 rg")
            for c_idx, val in enumerate(row):
                if c_idx >= len(columns):
                    break
                txt = _truncate_chars(val if val is not None else "", col_max_chars[c_idx])
                ops.append(
                    f"BT /F1 8 Tf {col_starts[c_idx] + 4:.1f} {y - 8} Td ({_pdf_escape(txt)}) Tj ET"
                )

            ops.append("0.88 0.90 0.93 RG 0.4 w")
            ops.append(f"{margin_x} {y - row_h + 3} m {margin_x + usable_w} {y - row_h + 3} l S")
            y -= row_h

        pages_ops.append(ops)

    # Add page footers
    total_pages = len(pages_ops)
    for p_num, p_ops in enumerate(pages_ops, start=1):
        p_ops.append("0.45 0.50 0.58 rg")
        p_ops.append(
            f"BT /F1 7.5 Tf {margin_x} 16 Td "
            f"({_pdf_escape(f'FaceTrack Attendance Report - Page {p_num} of {total_pages}')}) Tj ET"
        )

    # Assemble PDF objects
    objects = []
    # 1: Catalog, 2: Pages, 3: F1 Helvetica, 4: F2 Helvetica-Bold
    objects.append(b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")
    # Placeholder for Pages at index 1
    objects.append(b"")
    objects.append(b"3 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>\nendobj\n")
    objects.append(b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>\nendobj\n")

    page_ids = []
    next_id = 5
    for p_ops in pages_ops:
        stream_bytes = "\n".join(p_ops).encode("latin-1", "replace")
        comp = zlib.compress(stream_bytes)
        content_id = next_id
        page_id = next_id + 1
        next_id += 2
        page_ids.append(page_id)

        objects.append(
            f"{content_id} 0 obj\n<< /Length {len(comp)} /Filter /FlateDecode >>\nstream\n".encode("ascii")
            + comp
            + b"\nendstream\nendobj\n"
        )
        objects.append(
            f"{page_id} 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {page_w} {page_h}] "
            f"/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> /Contents {content_id} 0 R >>\nendobj\n".encode("ascii")
        )

    kids_str = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[1] = f"2 0 obj\n<< /Type /Pages /Kids [{kids_str}] /Count {len(page_ids)} >>\nendobj\n".encode("ascii")

    pdf_chunks = [b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n"]
    offsets = [0]
    pos = len(pdf_chunks[0])
    for obj in objects:
        offsets.append(pos)
        pdf_chunks.append(obj)
        pos += len(obj)

    xref_pos = pos
    xref_lines = [f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii")]
    for off in offsets[1:]:
        xref_lines.append(f"{off:010d} 00000 n \n".encode("ascii"))
    trailer = (
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n"
    ).encode("ascii")

    return b"".join(pdf_chunks + xref_lines + [trailer])
