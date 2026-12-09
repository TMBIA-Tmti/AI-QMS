"""
AI-QMS — Phase 0: Data Quality Gate
=====================================

Evaluate data availability BEFORE any LLM work.
Checks:
  - Company QMS documents exist and have content
  - Regulatory data has been crawled (or local docs uploaded)
  - Each expected evidence item has a potential source document
  - No obsolete documents in the analysis set

If data quality is insufficient, the pipeline can skip or flag
individual rows rather than wasting LLM tokens on empty data.

Document content status (2026-12)
---------------------------------
Every document is also classified by ``classify_document_content()``:

* ``None``              — normal document (the overwhelmingly common case);
* ``"no_content"``      — missing / obsolete / (practically) empty → the row is
                          SKIPPED and reported "insufficient data";
* ``"conversion_loss"`` — the file → text conversion clearly failed;
* ``"blank_template"``  — an unfilled form.

The last two do NOT skip the row: the model still analyses it.  They only let
``risk_matrix.evaluate_evidence`` turn a would-be "non-compliance" into
"insufficient data", because missing evidence in such a document proves
nothing.  The status is stored per document in
``DataQualityResult.documents_checked[doc_id]["content_status"]`` and on every
row of that document (``RowState.doc_content_status``).
"""

from __future__ import annotations

import logging
import re
import time
from typing import Optional

from src.analysis.risk_matrix import Verdict, VerdictBasis
from src.analysis.state import (
    Phase,
    PhaseStatus,
    PhaseResult,
    PipelineState,
)

logger = logging.getLogger(__name__)


__all__ = [
    "run_data_quality_gate",
    "DataQualityResult",
    "classify_document_content",
]


# ============================================================
# Document content classifier
# ============================================================
#
# Design rule: a false positive hides real findings (a would-be
# non-compliance becomes "insufficient data"), so every rule below is
# deliberately conservative — several independent conditions must hold, and
# anything ambiguous returns None (normal).  Normal procedures, manuals,
# filled-in records and short work instructions must never be classified.

# ── no_content ───────────────────────────────────────────────────────────
# Legacy rule kept as is: 50 characters or fewer after stripping = empty.
NO_CONTENT_MAX_STRIPPED_CHARS = 50
# Fewer letters/digits (any script) than this = nothing to analyse, e.g. a
# file that converted into table borders or punctuation only.
NO_CONTENT_MIN_MEANINGFUL_CHARS = 20

# ── conversion_loss ──────────────────────────────────────────────────────
# (1) Undecodable characters: U+FFFD replacement characters and Private-Use
#     code points (unmapped PDF glyphs).  Correctly decoded text has none
#     (a docx may carry a handful of PUA symbol-font bullets — far below 5%).
CONVERSION_LOSS_MIN_BAD_CHARS = 20
CONVERSION_LOSS_BAD_CHAR_RATIO = 0.05
# (2) Mojibake: UTF-8 bytes decoded as cp1252/Latin-1 ("å“è³ª" for "品質").
#     Counted as a lead character (U+00C2–U+00EF) directly followed by a
#     continuation-byte character; legitimate accented Latin text almost never
#     produces such pairs.  Ratio = 2 × pairs / non-space characters.
CONVERSION_LOSS_MIN_MOJIBAKE_PAIRS = 20
CONVERSION_LOSS_MOJIBAKE_RATIO = 0.10
# (3) PDF extraction failure markers: pdfminer "(cid:123)", Docling "GLYPH<…>".
#     Ratio = marker characters / non-space characters.
CONVERSION_LOSS_MIN_GLYPH_MARKERS = 20
CONVERSION_LOSS_GLYPH_MARKER_RATIO = 0.10
# (4) Image-only conversion: several image placeholders but (almost) no text —
#     a scanned document converted without OCR.
CONVERSION_LOSS_IMAGE_ONLY_MIN_IMAGES = 3
CONVERSION_LOSS_IMAGE_ONLY_MAX_LETTERS = 100
# (5) Almost no letters/CJK/digits in a non-trivial amount of text (markdown
#     table/heading syntax is ignored).  Normal documents are at 0.6–0.9.
#     (The stored original's byte size is not available at Phase 0, so the
#     converted text length stands in for "the file is not tiny".)
CONVERSION_LOSS_MIN_CHARS_FOR_RATIO = 500
CONVERSION_LOSS_MIN_ALNUM_RATIO = 0.20

# ── blank_template ───────────────────────────────────────────────────────
# Path A (fill-in placeholders): ____ / ＿＿ / □ ☐ [ ] / （　） / 年　月　日.
BLANK_TEMPLATE_MIN_PLACEHOLDERS = 5
# Placeholders + empty table body cells.
BLANK_TEMPLATE_MIN_EMPTY_SLOTS = 8
# Empty slots / (empty slots + filled table body cells).
BLANK_TEMPLATE_MIN_EMPTY_RATIO = 0.5
# "Running prose" outside tables, weighted so scripts compare fairly: Latin
# letters/digits count 1, each CJK character counts 3 (≈ one word).  A blank
# form has a title, a document number and a few labels; even a very short real
# work instruction is well above this.
BLANK_TEMPLATE_MAX_PROSE_WEIGHT = 300
# Full sentences outside tables ("。！？" or ". ! ?" after a word).  Forms
# consist of labels; a work instruction, however short, is written in
# sentences — so more than this many sentences means "not a blank form".
BLANK_TEMPLATE_MAX_SENTENCES = 3
# Path B (table-only forms without placeholders): only when the TITLE looks
# like a form, the tables dominate the text and most body cells are empty.
BLANK_TEMPLATE_TABLE_MIN_EMPTY_CELLS = 12
BLANK_TEMPLATE_TABLE_MIN_EMPTY_RATIO = 0.6
BLANK_TEMPLATE_TABLE_MAX_PROSE_WEIGHT = 150

_CJK_RE = re.compile(r"[぀-ヿ㐀-䶿一-鿿豈-﫿가-힯]")
_BAD_CHAR_RE = re.compile(r"[�-]")
_MOJIBAKE_PAIR_RE = re.compile(
    "[Â-ï][\u0080-¿ŒœŠšŸŽž"
    "ƒˆ˜–—‘-„†-•…‰"
    "‹›€™]"
)
_GLYPH_MARKER_RE = re.compile(r"\(cid:\d+\)|GLYPH<[^>\n]{0,60}>")
_IMAGE_RE = re.compile(r"<!--\s*image\s*-->|!\[[^\]\n]*\]\([^)\n]*\)", re.IGNORECASE)
_MARKDOWN_SYNTAX_CHARS = set("|-:#*>`=+_~")
# Fill-in placeholders of a blank form.
_PLACEHOLDER_RE = re.compile(
    r"(?:\\?_){3,}"  # ____ (MarkItDown may escape them as \_\_\_)
    r"|＿{2,}"  # full-width underscores
    r"|[□☐]"  # empty check boxes
    r"|\[\s\]"  # markdown task box
    r"|[（(][\s　]*[）)]"  # empty parentheses
    r"|年[\s　]+月[\s　]+日"  # date with blanks
)
# Evidence that a form WAS filled in (a ticked box).  Any of these → not blank.
_CHECKED_RE = re.compile(r"[☑☒■✓✔✅]|\[[xX]\]")
_SENTENCE_END_RE = re.compile(r"[。！？]|(?<=[A-Za-z0-9)\]])[.!?](?=\s|$)")
_TABLE_SEPARATOR_RE = re.compile(r"^\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?$")
_FORM_TITLE_RE = re.compile(
    r"表單|表格|範本|樣板|紀錄|記錄|清單|申請單|(?<![代發])表$"
    r"|様式|記録|帳票|書式|テンプレート|チェックリスト|票$"
    r"|\b(?:forms?|templates?|records?|checklists?|log\s*sheets?|worksheets?)\b",
    re.IGNORECASE,
)


def _prose_weight(text: str) -> int:
    """Letters/digits with CJK characters weighted ×3 (≈ one word each)."""
    cjk = len(_CJK_RE.findall(text))
    alnum = sum(1 for ch in text if ch.isalnum())
    return (alnum - cjk) + 3 * cjk


def _table_stats(lines: list[str]) -> tuple[int, int, int]:
    """Return (empty_body_cells, filled_body_cells, table_alnum) of GFM tables.

    The first row of a table followed by a separator row is its header (form
    labels) and is not counted as a body cell.  A cell is empty when nothing
    but whitespace or fill-in placeholders remains.
    """
    empty = filled = table_alnum = 0
    i = 0
    while i < len(lines):
        if not lines[i].startswith("|"):
            i += 1
            continue
        block = []
        while i < len(lines) and lines[i].startswith("|"):
            block.append(lines[i])
            i += 1
        has_header = len(block) >= 2 and bool(_TABLE_SEPARATOR_RE.match(block[1]))
        for idx, row in enumerate(block):
            if _TABLE_SEPARATOR_RE.match(row):
                continue
            table_alnum += sum(1 for ch in row if ch.isalnum())
            if has_header and idx == 0:
                continue
            cells = row.strip().strip("|").split("|")
            for cell in cells:
                if _PLACEHOLDER_RE.sub("", cell).strip(" \t　"):
                    filled += 1
                else:
                    empty += 1
    return empty, filled, table_alnum


def classify_document_content(
    content: str, title: str = "", doc_id: str = ""
) -> Optional[str]:
    """Classify a converted document's text (conservatively).

    Args:
        content: The document's markdown text as stored after conversion.
        title: Document title — only used as supporting evidence for a
            table-only blank form (path B below).
        doc_id: Document id, used for logging only.

    Returns:
        ``None`` for a normal document (also whenever in doubt), or one of
        ``VerdictBasis.NO_CONTENT`` / ``CONVERSION_LOSS`` / ``BLANK_TEMPLATE``.
        See the module constants above for every threshold and its reason.
    """
    text = content or ""
    stripped = text.strip()
    if len(stripped) <= NO_CONTENT_MAX_STRIPPED_CHARS:
        return VerdictBasis.NO_CONTENT

    meaningful = sum(1 for ch in stripped if ch.isalnum())
    if meaningful < NO_CONTENT_MIN_MEANINGFUL_CHARS:
        return VerdictBasis.NO_CONTENT

    nonspace = sum(1 for ch in stripped if not ch.isspace()) or 1

    # ── conversion_loss: strong, specific signals first ─────────────────
    bad = len(_BAD_CHAR_RE.findall(stripped))
    if bad >= CONVERSION_LOSS_MIN_BAD_CHARS and bad / nonspace >= CONVERSION_LOSS_BAD_CHAR_RATIO:
        logger.info("Doc %s: conversion_loss (%d undecodable chars)", doc_id, bad)
        return VerdictBasis.CONVERSION_LOSS

    pairs = len(_MOJIBAKE_PAIR_RE.findall(stripped))
    if (
        pairs >= CONVERSION_LOSS_MIN_MOJIBAKE_PAIRS
        and 2 * pairs / nonspace >= CONVERSION_LOSS_MOJIBAKE_RATIO
    ):
        logger.info("Doc %s: conversion_loss (%d mojibake pairs)", doc_id, pairs)
        return VerdictBasis.CONVERSION_LOSS

    markers = _GLYPH_MARKER_RE.findall(stripped)
    marker_chars = sum(len(m) for m in markers)
    if (
        len(markers) >= CONVERSION_LOSS_MIN_GLYPH_MARKERS
        and marker_chars / nonspace >= CONVERSION_LOSS_GLYPH_MARKER_RATIO
    ):
        logger.info("Doc %s: conversion_loss (%d glyph markers)", doc_id, len(markers))
        return VerdictBasis.CONVERSION_LOSS

    images = len(_IMAGE_RE.findall(stripped))
    text_without_images = _IMAGE_RE.sub(" ", stripped)
    letters = sum(1 for ch in text_without_images if ch.isalpha())
    if (
        images >= CONVERSION_LOSS_IMAGE_ONLY_MIN_IMAGES
        and letters <= CONVERSION_LOSS_IMAGE_ONLY_MAX_LETTERS
    ):
        logger.info("Doc %s: conversion_loss (%d images, %d letters)", doc_id, images, letters)
        return VerdictBasis.CONVERSION_LOSS

    # ── blank_template ──────────────────────────────────────────────────
    if not _CHECKED_RE.search(stripped):
        lines = [ln.strip() for ln in stripped.splitlines()]
        empty_cells, filled_cells, table_alnum = _table_stats(lines)
        prose = "\n".join(ln for ln in lines if not ln.startswith("|"))
        # All placeholders (for the minimum), but only those OUTSIDE tables
        # add to the empty slots — a cell holding only "____" is already
        # counted as an empty cell.
        placeholders = len(_PLACEHOLDER_RE.findall("\n".join(lines)))
        prose_placeholders = len(_PLACEHOLDER_RE.findall(prose))
        prose_weight = _prose_weight(_PLACEHOLDER_RE.sub(" ", prose))
        sentences = len(_SENTENCE_END_RE.findall(prose))
        empty_slots = prose_placeholders + empty_cells

        # Path A — a form with fill-in placeholders and hardly any prose.
        # (``placeholders <= meaningful``: a flood of boxes with no labels is
        # missing-glyph "tofu", i.e. a conversion problem, not a form.)
        if (
            placeholders >= BLANK_TEMPLATE_MIN_PLACEHOLDERS
            and placeholders <= meaningful
            and empty_slots >= BLANK_TEMPLATE_MIN_EMPTY_SLOTS
            and empty_slots / (empty_slots + filled_cells) >= BLANK_TEMPLATE_MIN_EMPTY_RATIO
            and prose_weight <= BLANK_TEMPLATE_MAX_PROSE_WEIGHT
            and sentences <= BLANK_TEMPLATE_MAX_SENTENCES
        ):
            logger.info(
                "Doc %s: blank_template (%d placeholders, %d empty cells, prose %d)",
                doc_id, placeholders, empty_cells, prose_weight,
            )
            return VerdictBasis.BLANK_TEMPLATE

        # Path B — a table-only form: form-like title, tables carry the text,
        # most body cells empty.
        body_cells = empty_cells + filled_cells
        if (
            title
            and _FORM_TITLE_RE.search(title.strip())
            and empty_cells >= BLANK_TEMPLATE_TABLE_MIN_EMPTY_CELLS
            and empty_cells / body_cells >= BLANK_TEMPLATE_TABLE_MIN_EMPTY_RATIO
            and prose_weight <= BLANK_TEMPLATE_TABLE_MAX_PROSE_WEIGHT
            and sentences <= BLANK_TEMPLATE_MAX_SENTENCES
            and table_alnum >= 2 * sum(1 for ch in prose if ch.isalnum())
        ):
            logger.info(
                "Doc %s: blank_template (table-only form, %d/%d empty cells)",
                doc_id, empty_cells, body_cells,
            )
            return VerdictBasis.BLANK_TEMPLATE

    # ── conversion_loss: weak signal last (almost no letters at all) ────
    content_chars = sum(
        1 for ch in stripped if not ch.isspace() and ch not in _MARKDOWN_SYNTAX_CHARS
    )
    if (
        content_chars >= CONVERSION_LOSS_MIN_CHARS_FOR_RATIO
        and meaningful / content_chars < CONVERSION_LOSS_MIN_ALNUM_RATIO
    ):
        logger.info(
            "Doc %s: conversion_loss (alnum ratio %.2f)", doc_id, meaningful / content_chars
        )
        return VerdictBasis.CONVERSION_LOSS

    return None


class DataQualityResult:
    """Summary of data quality assessment for the entire pipeline."""

    def __init__(self):
        self.total_rows: int = 0
        self.rows_with_doc_content: int = 0
        self.rows_without_doc_content: int = 0
        self.rows_with_regulatory_data: int = 0
        self.rows_without_regulatory_data: int = 0
        self.documents_checked: dict[str, dict] = {}
        # doc_id -> {exists, has_content, content_length, is_obsolete, title,
        #            content_status (None | "no_content" | "conversion_loss"
        #            | "blank_template")}
        self.regulatory_data_available: bool = False
        self.issues: list[str] = []
        self.overall_pass: bool = True

    def to_dict(self) -> dict:
        return {
            "total_rows": self.total_rows,
            "rows_with_doc_content": self.rows_with_doc_content,
            "rows_without_doc_content": self.rows_without_doc_content,
            "rows_with_regulatory_data": self.rows_with_regulatory_data,
            "rows_without_regulatory_data": self.rows_without_regulatory_data,
            "documents_checked": self.documents_checked,
            "regulatory_data_available": self.regulatory_data_available,
            "issues": self.issues,
            "overall_pass": self.overall_pass,
        }


def _check_document_availability(doc_id: str) -> dict:
    """Check if a QMS document exists and has content.

    Returns dict with: exists, has_content, content_length, is_obsolete, title,
    content_status (see ``classify_document_content``; "no_content" for a
    missing, obsolete or empty document).
    """
    missing = {
        "exists": False,
        "has_content": False,
        "content_length": 0,
        "is_obsolete": False,
        "title": "",
        "content_status": VerdictBasis.NO_CONTENT,
    }
    try:
        from src.services.markdown_store_service import MarkdownStoreService

        service = MarkdownStoreService()
        result = service.get_document(doc_id)

        if not result or not result.get("success"):
            return dict(missing)

        content = result.get("content", "") or ""
        # ``get_document`` returns status / title inside ``metadata`` (the
        # top-level keys never existed, so obsolete documents slipped through).
        # Both places are checked.
        metadata = result.get("metadata") or {}
        status = result.get("status") or metadata.get("status") or "active"
        is_obsolete = status == "obsolete"
        title = result.get("title") or metadata.get("title") or ""

        content_status = classify_document_content(content, title=title, doc_id=doc_id)
        has_content = content_status != VerdictBasis.NO_CONTENT
        if is_obsolete:
            # An obsolete document must not be analysed (it is skipped below).
            content_status = VerdictBasis.NO_CONTENT

        return {
            "exists": True,
            "has_content": has_content,
            "content_length": len(content),
            "is_obsolete": is_obsolete,
            "title": title,
            "content_status": content_status,
        }
    except Exception:
        # A store failure (I/O, lock, corrupt index) says nothing about the
        # document's content: it must not be reported as "empty / missing".
        logger.warning(
            "Phase 0: could not read document %s from the document store",
            doc_id,
            exc_info=True,
        )
        return dict(missing, content_status=None, store_error=True)


def _check_regulatory_data_available() -> bool:
    """Check if regulatory crawl data exists."""
    try:
        from src.storage.regulatory_storage import get_regulatory_store

        store = get_regulatory_store()
        last_crawl = store.load_last_results()
        if not last_crawl:
            return False

        results = last_crawl.get("results", [])
        success_count = sum(1 for r in results if r.get("crawl_status") == "success")
        return success_count > 0
    except Exception:
        return False


def _dq_msg(zh: str, en: str, lang: str) -> str:
    """Return Chinese or English message based on language."""
    return zh if lang.startswith("zh") else en


def run_data_quality_gate(state: PipelineState, lang: str = "zh-TW") -> DataQualityResult:
    """Execute Phase 0: Data Quality Gate.

    Checks every row's document availability and marks rows that
    cannot proceed (missing/obsolete docs) with appropriate status.

    Args:
        state: Current pipeline state with populated rows

    Returns:
        DataQualityResult with assessment details
    """
    dq = DataQualityResult()
    all_rows = state.get_all_rows()
    dq.total_rows = len(all_rows)

    # Check regulatory data once (shared across all rows)
    dq.regulatory_data_available = _check_regulatory_data_available()
    if not dq.regulatory_data_available:
        dq.issues.append(_dq_msg(
            "尚未執行法規爬取，無法取得最新法規資料。建議先執行「法規清單更新」。",
            "Regulatory crawl not yet executed. Please run 'Regulatory List Update' first.",
            lang,
        ))

    # Check each unique document
    unique_doc_ids = {r.doc_id for r in all_rows}
    for doc_id in unique_doc_ids:
        doc_info = _check_document_availability(doc_id)
        dq.documents_checked[doc_id] = doc_info

        if doc_info.get("store_error"):
            dq.issues.append(_dq_msg(
                f"文件 {doc_id} 讀取失敗（文件庫錯誤）；其分析項目列為資料不足／未分析，請稍後重新分析。",
                f"Document {doc_id} could not be read (document store error); its items are reported "
                f"as insufficient data / not analysed — run the analysis again later.",
                lang,
            ))
        elif not doc_info["exists"]:
            dq.issues.append(_dq_msg(
                f"文件 {doc_id} 不存在於系統中。",
                f"Document {doc_id} does not exist in the system.",
                lang,
            ))
        elif doc_info["is_obsolete"]:
            dq.issues.append(_dq_msg(
                f"文件 {doc_id} 已作廢，不應納入分析。",
                f"Document {doc_id} is obsolete and should not be analyzed.",
                lang,
            ))
        elif not doc_info["has_content"]:
            dq.issues.append(_dq_msg(
                f"文件 {doc_id} 內容為空或過短。",
                f"Document {doc_id} has empty or insufficient content.",
                lang,
            ))
        elif doc_info.get("content_status") == VerdictBasis.CONVERSION_LOSS:
            dq.issues.append(_dq_msg(
                f"文件 {doc_id} 轉檔後內容疑似大量遺失；仍會分析，但缺少證據不會判為未符合（改列資料不足）。",
                f"Document {doc_id} appears to have lost most of its content in conversion; it is still "
                f"analysed, but missing evidence will be reported as insufficient data, not non-compliance.",
                lang,
            ))
        elif doc_info.get("content_status") == VerdictBasis.BLANK_TEMPLATE:
            dq.issues.append(_dq_msg(
                f"文件 {doc_id} 疑似為空白表單／範本；仍會分析，但缺少證據不會判為未符合（改列資料不足）。",
                f"Document {doc_id} appears to be a blank form/template; it is still analysed, but "
                f"missing evidence will be reported as insufficient data, not non-compliance.",
                lang,
            ))

    # Process each row
    for row in all_rows:
        doc_info = dq.documents_checked.get(row.doc_id, {})

        # Create phase result
        phase_result = PhaseResult(
            phase=Phase.DATA_QUALITY.value,
            started_at=time.time(),
        )

        has_doc = (
            doc_info.get("exists", False)
            and doc_info.get("has_content", False)
            and not doc_info.get("is_obsolete", False)
        )

        if has_doc:
            dq.rows_with_doc_content += 1
        else:
            dq.rows_without_doc_content += 1

        if dq.regulatory_data_available:
            dq.rows_with_regulatory_data += 1
        else:
            dq.rows_without_regulatory_data += 1

        # Determine row-level data quality
        if not has_doc and doc_info.get("store_error"):
            # Store error: the document's content is unknown, so neither "no
            # content" nor a content status — the row was simply not analysed
            # (a single-row re-run reads the document again).
            phase_result.status = PhaseStatus.FAILED.value
            phase_result.error = _dq_msg(
                f"文件 {row.doc_id} 不可用（文件庫讀取錯誤）",
                f"Document {row.doc_id} unavailable (document store error)",
                lang,
            )
            phase_result.output = {
                "data_available": False,
                "reason": phase_result.error,
                "doc_content_length": 0,
                "content_status": None,
                "store_error": True,
            }
            row.overall_status = PhaseStatus.SKIPPED.value
            row.doc_content_status = None
            row.verdict = Verdict.INSUFFICIENT_DATA
            row.verdict_basis = VerdictBasis.NOT_ANALYZED
            row.rule_verdict = Verdict.INSUFFICIENT_DATA
            row.gap_severity = None
            row.risk_level = None
        elif not has_doc:
            phase_result.status = PhaseStatus.FAILED.value
            if lang.startswith("zh"):
                phase_result.error = (
                    f"文件 {row.doc_id} 不可用"
                    f"{'（已作廢）' if doc_info.get('is_obsolete') else ''}"
                    f"{'（不存在）' if not doc_info.get('exists') else ''}"
                    f"{'（內容為空）' if doc_info.get('exists') and not doc_info.get('has_content') else ''}"
                )
            else:
                phase_result.error = (
                    f"Document {row.doc_id} unavailable"
                    f"{' (obsolete)' if doc_info.get('is_obsolete') else ''}"
                    f"{' (not found)' if not doc_info.get('exists') else ''}"
                    f"{' (empty)' if doc_info.get('exists') and not doc_info.get('has_content') else ''}"
                )
            phase_result.output = {
                "data_available": False,
                "reason": phase_result.error,
                "doc_content_length": doc_info.get("content_length", 0),
                "content_status": VerdictBasis.NO_CONTENT,
            }
            row.overall_status = PhaseStatus.SKIPPED.value
            # The row is skipped (no LLM work), but it must still end the run
            # with a verdict and a reason: "insufficient data / no content" —
            # never "non-compliance".  No finding → no gap severity / risk.
            row.doc_content_status = VerdictBasis.NO_CONTENT
            row.verdict = Verdict.INSUFFICIENT_DATA
            row.verdict_basis = VerdictBasis.NO_CONTENT
            row.rule_verdict = Verdict.INSUFFICIENT_DATA
            row.gap_severity = None
            row.risk_level = None
        else:
            phase_result.status = PhaseStatus.COMPLETED.value
            # "conversion_loss" / "blank_template" do NOT skip the row: the
            # model still analyses it; evaluate_evidence only uses the status
            # to turn a would-be non-compliance into "insufficient data".
            row.doc_content_status = doc_info.get("content_status")
            phase_result.output = {
                "data_available": True,
                "doc_content_length": doc_info.get("content_length", 0),
                "regulatory_data_available": dq.regulatory_data_available,
                "content_status": row.doc_content_status,
            }

        phase_result.completed_at = time.time()
        row.set_phase_result(Phase.DATA_QUALITY, phase_result)

        # Advance to next phase if passed
        if phase_result.status == PhaseStatus.COMPLETED.value:
            row.advance_to_next_phase()

        state.update_row(row)

    # Overall assessment
    if dq.rows_without_doc_content == dq.total_rows:
        dq.overall_pass = False
        dq.issues.append(_dq_msg(
            "所有文件均不可用，無法執行分析。",
            "All documents are unavailable; analysis cannot proceed.",
            lang,
        ))
    elif dq.rows_without_doc_content > 0:
        # Partial — some rows will be skipped
        dq.issues.append(_dq_msg(
            f"{dq.rows_without_doc_content}/{dq.total_rows} 個分析項目"
            f"因文件不可用將被跳過。",
            f"{dq.rows_without_doc_content}/{dq.total_rows} analysis items "
            f"will be skipped due to unavailable documents.",
            lang,
        ))

    # Store summary in pipeline state
    state.data_quality_summary = dq.to_dict()

    return dq
