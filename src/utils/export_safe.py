"""Shared safety helpers for the Word / Excel export builders.

Exported files carry text that the application did not write: document
titles, evidence quotes, RA notes and override reasons, crawled regulation
text, model output.  Three things go wrong when such text is written as is:

* **Formula injection.**  openpyxl stores a string that starts with ``=`` as a
  *formula*.  A note such as ``=HYPERLINK("http://…","click")`` is then executed
  by Excel for whoever opens the export, and harmless model text such as
  ``===== Summary =====`` becomes a broken formula that Excel "repairs" away.
* **Illegal characters.**  Control characters (common in OCR output and
  crawled pages) make openpyxl raise ``IllegalCharacterError`` and python-docx
  raise ``ValueError`` — one bad character aborts the whole export.
* **Oversized cells.**  A cell holds at most 32,767 characters; a longer value
  produces a workbook that Excel reports as corrupt.

None of the exports of this project writes formulas on purpose, so the rule is
simple: every string is data.  ``xl_value`` cleans one value before it goes into
a cell and ``neutralise_formulas`` is the safety net to call once before saving
a workbook (it also covers cells written without ``xl_value``).
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Optional

__all__ = [
    "EXCEL_CELL_MAX_CHARS",
    "clean_text",
    "xl_value",
    "xl_row",
    "neutralise_formulas",
]

#: Hard limit of the xlsx format for the text of one cell.
EXCEL_CELL_MAX_CHARS = 32767


def _illegal_xml_chars_pattern() -> "re.Pattern[str]":
    """Characters that are not allowed in XML 1.0 text.

    Both file formats are XML inside.  Tab (9), line feed (10) and carriage
    return (13) are legal and kept.  The class is built from code points so
    that this source file itself contains no control characters.
    """
    ranges = (
        (0x00, 0x08),
        (0x0B, 0x0C),
        (0x0E, 0x1F),
        (0xD800, 0xDFFF),  # lone surrogates
        (0xFFFE, 0xFFFF),  # non-characters
    )
    body = "".join(
        re.escape(chr(low)) + "-" + re.escape(chr(high)) for low, high in ranges
    )
    return re.compile("[" + body + "]")


_ILLEGAL_XML_CHARS_RE = _illegal_xml_chars_pattern()
_TRUNCATION_MARK = " …[truncated]"


def clean_text(value: Any, max_len: Optional[int] = None) -> str:
    """``value`` as text that python-docx and openpyxl accept.

    ``None`` becomes ``""`` (never the word "None"); characters that are
    illegal in XML are removed; with ``max_len`` the text is cut to that many
    characters and visibly marked as truncated.
    """
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    if _ILLEGAL_XML_CHARS_RE.search(text):
        text = _ILLEGAL_XML_CHARS_RE.sub("", text)
    if max_len is not None and len(text) > max_len:
        keep = max(0, max_len - len(_TRUNCATION_MARK))
        text = text[:keep] + _TRUNCATION_MARK
    return text


def xl_value(value: Any, max_len: int = EXCEL_CELL_MAX_CHARS) -> Any:
    """``value`` ready to be assigned to an openpyxl cell.

    Numbers, booleans, dates and ``None`` pass through unchanged so that they
    keep their type in the workbook.  Strings are cleaned and capped to the
    cell limit.  Formula neutralising is done by ``neutralise_formulas`` (the
    text itself is not altered, so what the user reads and copies is exactly
    what was stored).
    """
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return clean_text(value, max_len=min(max_len, EXCEL_CELL_MAX_CHARS))
    if isinstance(value, (list, tuple, set, dict)):
        return clean_text(value, max_len=min(max_len, EXCEL_CELL_MAX_CHARS))
    return value  # datetime / date / time / Decimal … handled by openpyxl


def xl_row(values: Iterable[Any]) -> list:
    """A row for ``ws.append`` with every value passed through ``xl_value``."""
    return [xl_value(v) for v in values]


def neutralise_formulas(target: Any) -> int:
    """Turn every formula cell of a workbook / worksheet into a text cell.

    Call it once right before ``wb.save(...)``.  The cell keeps its exact text
    (``=1+1`` stays ``=1+1``) but is stored as a string, so Excel displays it
    and does not evaluate it.  Returns the number of cells changed.

    Not usable with write-only workbooks (their cells are gone once appended):
    those must not receive strings starting with ``=`` in the first place.
    """
    worksheets = getattr(target, "worksheets", None)
    sheets = list(worksheets) if worksheets is not None else [target]
    changed = 0
    for ws in sheets:
        iter_rows = getattr(ws, "iter_rows", None)
        if iter_rows is None:
            continue
        try:
            rows = iter_rows()
        except Exception:  # write-only worksheet
            continue
        for row in rows:
            for cell in row:
                if getattr(cell, "data_type", None) == "f":
                    cell.data_type = "s"
                    changed += 1
    return changed
