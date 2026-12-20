"""Deterministic file metadata forensics for PDFs and images (pure Python, zero deps).

Checks for common editing-software fingerprints (Photoshop, Canva, MS Word, online PDF
editors) and post-creation PDF modifications (ModDate > CreationDate or incremental edits).
"""

from __future__ import annotations

import re

_SUSPICIOUS_EDITORS = (
    ("photoshop", "Adobe Photoshop"),
    ("canva", "Canva"),
    ("gimp", "GIMP"),
    ("ilovepdf", "iLovePDF"),
    ("sejda", "Sejda PDF Editor"),
    ("smallpdf", "Smallpdf"),
    ("pdfescape", "PDFescape"),
    ("foxit pdf editor", "Foxit PDF Editor"),
    ("nitro pdf", "Nitro PDF"),
    ("picsart", "PicsArt"),
    ("snapseed", "Snapseed"),
    ("microsoft word", "Microsoft Word"),
    ("libreoffice writer", "LibreOffice Writer"),
    ("google docs", "Google Docs"),
)


def _extract_pdf_info_field(raw_latin: str, field: str) -> str | None:
    # Matches standard PDF literal string: /Producer (Some Tool)
    m = re.search(rf"/{field}\s*\(([^)]{{1,200}})\)", raw_latin)
    if m:
        return m.group(1).strip()
    return None


def _parse_pdf_date_prefix(val: str | None) -> str | None:
    if not val:
        return None
    m = re.search(r"D:(\d{14})", val)
    if m:
        return m.group(1)
    m2 = re.search(r"D:(\d{8})", val)
    return m2.group(1) if m2 else None


def inspect_file_metadata(data: bytes, mime_type: str) -> list[str]:
    """Return deterministic metadata red flags for a PDF or image byte stream."""
    signals: list[str] = []
    if not data:
        return signals

    # Inspect head + tail slices (where PDF info dicts and image EXIF/XMP live)
    sample = data[:65536] + (data[-65536:] if len(data) > 65536 else b"")
    text = sample.decode("latin-1", errors="ignore")
    lower = text.lower()

    detected_editors: list[str] = []
    for needle, label in _SUSPICIOUS_EDITORS:
        if needle in lower and label not in detected_editors:
            detected_editors.append(label)

    if detected_editors:
        signals.append(
            f"File metadata references editing software: {', '.join(detected_editors)}."
        )

    if mime_type == "application/pdf" or data.startswith(b"%PDF"):
        creation = _parse_pdf_date_prefix(_extract_pdf_info_field(text, "CreationDate"))
        mod = _parse_pdf_date_prefix(_extract_pdf_info_field(text, "ModDate"))
        if creation and mod and mod > creation:
            signals.append(
                "PDF ModDate is later than CreationDate (document was edited after creation)."
            )
        # Multiple %%EOF markers indicate incremental saves / post-generation edits
        eof_count = len(re.findall(rb"%%EOF", data))
        if eof_count > 1:
            signals.append(
                f"PDF contains {eof_count} incremental save markers (%%EOF), indicating post-export edits."
            )

    return signals
