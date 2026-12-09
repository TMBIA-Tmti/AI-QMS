"""
AI-QMS — Comparison Table Storage
==================================

The "one big comparison table" — each row is one {regulation clause × document section}
match result. Different views (by standard, by document, by verdict) are just filters.

Storage: JSON file in data/analysis_pipeline/ directory.
Each pipeline run gets its own comparison table file.
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Optional

from src.analysis.state import (
    PipelineState,
    RowState,
    Phase,
    PhaseStatus,
)
from src.analysis.compliance_rules import get_checklist, list_clauses, get_audit_question
from src.analysis.question_generator import get_audit_question_hybrid
from src.chainlit_app.lang_config import lang_key as _lang_key
from src.analysis.risk_matrix import (
    VERDICT_DISPLAY,
    VERDICT_BASIS_DISPLAY,
    RISK_LEVEL_DISPLAY,
    Verdict,
    evaluate_evidence,
    verdict_to_risk,
)

logger = logging.getLogger(__name__)

__all__ = [
    "ComparisonTable",
    "build_initial_rows",
    "count_verdicts",
]

# Default storage directory
_DEFAULT_DIR = Path("data/analysis_pipeline")


class ComparisonTable:
    """Manages the comparison table for a pipeline run.

    The table is essentially the PipelineState.rows dict with
    convenience methods for filtering, querying, and exporting.
    """

    def __init__(self, state: PipelineState, storage_dir: Path = _DEFAULT_DIR):
        self._state = state
        self._storage_dir = storage_dir
        self._storage_dir.mkdir(parents=True, exist_ok=True)

    @property
    def state(self) -> PipelineState:
        return self._state

    @classmethod
    def build_initial_rows(
        cls,
        scan_result: dict,
        standard: str = "ISO_13485",
        storage_dir: Path = _DEFAULT_DIR,
        llm_completion_fn=None,
        model: str = "default",
        lang: str = "en",
    ) -> "ComparisonTable":
        """Classmethod wrapper around the module-level ``build_initial_rows``.

        Allows callers to use ``ComparisonTable.build_initial_rows(...)`` for
        parity with ``populate_from_scan`` on an existing instance.
        """
        return build_initial_rows(
            scan_result=scan_result,
            standard=standard,
            storage_dir=storage_dir,
            llm_completion_fn=llm_completion_fn,
            model=model,
            lang=lang,
        )

    # ── Row population ──

    def populate_from_scan(
        self,
        scan_result: dict,
        standard: str = "ISO_13485",
        llm_completion_fn=None,
        model: str = "default",
        lang: str = "en",
    ) -> int:
        """Build initial rows from scan_regulatory_references() output + checklist.

        Smart matching: instead of creating one row per {document × clause}
        (which yields ~8875 rows for 125 docs × 71 clauses), we match each
        document to only the clauses it is designed to cover.

        Multi-strategy matching (all strategies used, results merged):
          1. Title clause extraction — "(ISO 13485 Clause 4.2.3)" in title
          2. Title keyword mapping — domain keywords → clause family (bonus, not relied upon)
          3. Tags / metadata clause hints
          4. Document body scanning — extract clause refs from doc content (NEW)
          5. LLM classification fallback — if no strategy matches, LLM determines clauses (NEW)

        Args:
            scan_result: Output of MarkdownStoreService.scan_regulatory_references()
            standard: Standard identifier to analyze against
            llm_completion_fn: LLM completion function for fallback classification
            model: LLM model name for fallback classification

        Returns:
            Number of rows created
        """
        checklist = get_checklist(standard)
        clause_ids = list_clauses(standard)
        by_doc = scan_result.get("by_document", [])

        # Load doc content service for body scanning
        try:
            from src.services.markdown_store_service import MarkdownStoreService

            doc_service = MarkdownStoreService()
        except Exception:
            doc_service = None

        # Find documents that reference this standard
        relevant_docs: list[dict] = []
        for doc in by_doc:
            doc_standards = doc.get("standards", [])
            standard_normalized = standard.replace("_", " ").lower()
            for ds in doc_standards:
                if standard_normalized in ds.lower().replace("_", " "):
                    relevant_docs.append(doc)
                    break

        # ── Filter out external standard/regulation documents ──
        # Documents that ARE the standard itself (e.g., "ISO 13485_2016.PDF")
        # should be used as reference material, NOT analyzed as QMS documents.
        relevant_docs = [
            doc
            for doc in relevant_docs
            if not self._is_external_standard_doc(doc, standard)
        ]
        # Pre-load doc content for body scanning (batch read, more efficient)
        doc_contents: dict[str, str] = {}
        if doc_service:
            for doc in relevant_docs:
                doc_id = doc.get("doc_id", "")
                if doc_id:
                    try:
                        result = doc_service.get_document(doc_id)
                        if result and result.get("success"):
                            doc_contents[doc_id] = result.get("content", "")
                    except Exception:
                        pass

        # Track docs that need LLM fallback
        llm_fallback_docs: list[dict] = []

        row_count = 0
        for doc in relevant_docs:
            doc_id = doc.get("doc_id", "")
            doc_title = doc.get("title", "")
            doc_tags = doc.get("tags", [])
            doc_body = doc_contents.get(doc_id, "")

            # Determine which clauses this document covers
            matched_clauses = self._match_doc_to_clauses(
                doc_id, doc_title, doc_tags, clause_ids, doc_body
            )

            if matched_clauses is None:
                # No strategy matched — queue for LLM fallback
                llm_fallback_docs.append(doc)
                continue

            for clause_id in matched_clauses:
                clause_info = checklist.get(clause_id, {})
                # D-2 fix: use hybrid A/B selector — Side B for critical clauses when LLM available
                _q_result = get_audit_question_hybrid(
                    clause_id=clause_id,
                    doc_id=doc_id,
                    doc_title=doc_title,
                    llm_completion_fn=llm_completion_fn,
                    model=model,
                    lang=lang,
                )
                row = RowState(
                    clause_id=clause_id,
                    standard=standard,
                    doc_id=doc_id,
                    doc_title=doc_title,
                    clause_title=clause_info.get("title", ""),
                    audit_impact=clause_info.get("audit_impact", "minor"),
                    audit_question=_q_result["question"],
                    question_source=_q_result["source"],
                    question_en=_q_result.get("question_en", ""),
                    question_zh=_q_result.get("question_zh", ""),
                    question_ja=_q_result.get("question_ja", ""),
                    expected_evidence=_q_result["expected_evidence"],
                )
                self._state.add_row(row)
                row_count += 1

        # Process LLM fallback docs
        if llm_fallback_docs and llm_completion_fn:
            logger.info(
                f"LLM fallback: classifying {len(llm_fallback_docs)} docs "
                f"that no strategy could match"
            )
            for doc in llm_fallback_docs:
                doc_id = doc.get("doc_id", "")
                doc_title = doc.get("title", "")
                doc_body = doc_contents.get(doc_id, "")
                matched_clauses = self._llm_classify_doc(
                    doc_id,
                    doc_title,
                    doc_body,
                    clause_ids,
                    checklist,
                    llm_completion_fn,
                    model,
                )
                for clause_id in matched_clauses:
                    clause_info = checklist.get(clause_id, {})
                    _q_result2 = get_audit_question_hybrid(
                        clause_id=clause_id,
                        doc_id=doc_id,
                        doc_title=doc_title,
                        llm_completion_fn=llm_completion_fn,
                        model=model,
                        lang=lang,
                    )
                    row = RowState(
                        clause_id=clause_id,
                        standard=standard,
                        doc_id=doc_id,
                        doc_title=doc_title,
                        clause_title=clause_info.get("title", ""),
                        audit_impact=clause_info.get("audit_impact", "minor"),
                        audit_question=_q_result2["question"],
                        question_source=_q_result2["source"],
                        question_en=_q_result2.get("question_en", ""),
                        question_zh=_q_result2.get("question_zh", ""),
                        question_ja=_q_result2.get("question_ja", ""),
                        expected_evidence=_q_result2["expected_evidence"],
                    )
                    self._state.add_row(row)
                    row_count += 1
        elif llm_fallback_docs:
            # No LLM available — log warning, skip these docs
            logger.warning(
                f"No LLM available for fallback classification. "
                f"Skipping {len(llm_fallback_docs)} unmatched docs: "
                f"{[d.get('doc_id', '?') for d in llm_fallback_docs]}"
            )

        return row_count

    @staticmethod
    def _is_external_standard_doc(doc: dict, standard: str) -> bool:
        """Detect if a document IS an external standard/regulation file.

        External standard documents (e.g., 'ISO 13485_2016.PDF', 'FDA 21 CFR 820.pdf')
        should be used as reference material, not analyzed as internal QMS documents.

        Heuristics:
          1. doc_id or title looks like a standard name (ISO, IEC, FDA, EN, etc.)
          2. doc_id or title contains the standard being analyzed
          3. Filename patterns typical of downloaded standard PDFs

        Returns:
            True if the document appears to be an external standard file
        """
        doc_id = (doc.get("doc_id") or "").strip()
        title = (doc.get("title") or "").strip()
        doc_type = (doc.get("doc_type") or "").strip().lower()

        # Combine for pattern matching
        id_lower = doc_id.lower().replace("_", " ").replace("-", " ")
        title_lower = title.lower().replace("_", " ").replace("-", " ")
        std_lower = standard.lower().replace("_", " ")

        # Known external standard prefixes
        # These are international/national standard body identifiers
        external_prefixes = (
            "iso ",
            "iso/",
            "iec ",
            "iec/",
            "en ",
            "astm ",
            "ansi ",
            "ansi/",
            "fda ",
            "21 cfr",
            "cfr ",
            "mdr ",
            "eu mdr",
            "ivdr",
            "gmp ",
            "qsr ",
            "qmsr",
            "jis ",
            "gb ",
            "gb/t",
            "cnt ",
            "cns ",
        )

        # Internal document keywords — if present, the doc is NOT an external standard
        # even if its title starts with "ISO", "ASTM", etc.
        _INTERNAL_DOC_KEYWORDS = (
            "sop", "procedure", "manual", "form", "instruction", "guide",
            "work instruction", "protocol", "template", "checklist", "record",
        )
        if any(kw in title_lower for kw in _INTERNAL_DOC_KEYWORDS):
            return False

        # 1. doc_id starts with a standard prefix
        if any(id_lower.startswith(p) for p in external_prefixes):
            logger.info(
                f"Excluding external standard doc: {doc_id} "
                f"(doc_id matches standard prefix)"
            )
            return True

        # 2. Title starts with a standard prefix
        if any(title_lower.startswith(p) for p in external_prefixes):
            logger.info(
                f"Excluding external standard doc: {doc_id} "
                f"(title matches standard prefix: '{title}')"
            )
            return True

        # 3. doc_id or title closely matches the standard being analyzed
        #    e.g., standard='ISO_13485', doc_id='ISO 13485_2016'
        if std_lower in id_lower or std_lower in title_lower:
            logger.info(
                f"Excluding external standard doc: {doc_id} "
                f"(matches analyzed standard '{standard}')"
            )
            return True

        # 4. Filename pattern: ends with version/year indicators typical of
        #    downloaded standard PDFs (e.g., 'ISO_13485_2016', 'IEC_62304_2015')
        import re

        if re.match(
            r"^(iso|iec|en|astm|ansi|fda|cfr|mdr|ivdr|jis|gb|cns)"
            r"[\s_./-]"
            r".*\d{4}",
            id_lower,
        ):
            logger.info(
                f"Excluding external standard doc: {doc_id} "
                f"(filename pattern matches external standard)"
            )
            return True

        # 5. doc_type explicitly marked as external/reference
        if doc_type in ("external", "reference", "standard", "regulation"):
            logger.info(
                f"Excluding external standard doc: {doc_id} (doc_type='{doc_type}')"
            )
            return True

        return False

    @staticmethod
    def _match_doc_to_clauses(
        doc_id: str,
        doc_title: str,
        doc_tags: list[str],
        all_clause_ids: list[str],
        doc_body: str = "",
    ) -> list[str] | None:
        """Determine which ISO 13485 clauses a document covers.

        Uses multiple strategies (all applied, results merged):
          1. Title clause reference — "ISO 13485 Clause X.Y.Z" or "條款 X.Y"
          2. Title keyword mapping — domain keywords → known clause families (bonus)
          3. Tags with clause references
          4. Document body scanning — extract clause refs from first ~2000 chars
          5. Cross-regulation clause expansion — detect non-ISO regulation
             keywords (e.g. "QMSR", "EU MDR", "TFDA") in title/tags/body
             and expand to all ISO 13485 clauses mapped by those regulations
             (via ``PREDEFINED_REGULATIONS`` + crawled regulation profiles)

        doc_id is NOT used for clause inference because the encoding
        convention varies across companies (some use clause-based numbering,
        some use sequential numbering, some use mixed approaches).

        Returns:
            List of clause IDs this document should be analyzed against,
            or None if no strategy could match (needs LLM fallback).
        """

        found_clauses: set[str] = set()

        # Normalize title: underscores → spaces (common OCR artifact)
        title_normalized = doc_title.replace("_", " ")

        # ---- Strategy 1: Extract clause from title ----
        clause_patterns = [
            r"[Cc]lause\s+(\d+(?:\.\d+)*)",  # "Clause 4.2.3"
            r"條款\s*(\d+(?:\.\d+)*)",  # "條款 4.2.3"
            r"\bISO\s*13485[^)]*?(\d+\.\d+(?:\.\d+)*)",  # "ISO 13485 Clause 4.2.3"
            r"^\s*(\d+\.\d+(?:\.\d+)*)\s*[-—\s]+",  # "4.2.3 - Title" at start
        ]
        for pattern in clause_patterns:
            for m in re.finditer(pattern, title_normalized):
                found_clauses.add(m.group(1))

        # (Strategy 2: keyword mapping REMOVED — fragile, breaks when
        #  company uses different title conventions. Body scan is reliable.)
        # ---- Strategy 3: Tags with clause references ----
        for tag in doc_tags:
            tag_clause = re.search(r"(\d+\.\d+(?:\.\d+)*)", tag)
            if tag_clause:
                found_clauses.add(tag_clause.group(1))

        # ---- Strategy 4: Scan document body for clause references ----
        # Look for patterns like "ISO 13485 Clause 7.5.1" or "條款 7.5.1"
        # in the first ~3000 chars of the document body.
        if doc_body:
            body_preview = doc_body[:3000]
            body_patterns = [
                r"[Cc]lause\s+(\d+(?:\.\d+)*)",
                r"條款\s*(\d+(?:\.\d+)*)",
                r"\bISO\s*13485[^\n]*?(\d+\.\d+(?:\.\d+)*)",
                # "Baseline domain focus: ... (ISO 13485 Clause X.Y)" pattern
                r"[Bb]aseline\s+domain[^\n]*?(\d+\.\d+(?:\.\d+)*)",
            ]
            for pattern in body_patterns:
                for m in re.finditer(pattern, body_preview):
                    clause_ref = m.group(1)
                    # Normalize X.0 → X (e.g., 8.0 → 8)
                    if clause_ref.endswith(".0"):
                        clause_ref = clause_ref[:-2]
                    # Validate it looks like an ISO 13485 clause (4.x - 8.x)
                    first_digit = clause_ref.split(".")[0]
                    if first_digit in ("4", "5", "6", "7", "8"):
                        found_clauses.add(clause_ref)

        # ---- Strategy 5: Cross-regulation clause expansion ----
        # Detect non-ISO regulation keywords in title/tags/body and expand
        # to all ISO 13485 clauses mapped by those regulation profiles.
        try:
            from src.analysis.compliance_rules import (
                MappingStatus,
                PREDEFINED_REGULATIONS,
                get_all_regulations,
                load_all_crawled_regulations,
            )

            # Keyword mapping for predefined regulations
            REGULATION_DETECTION_KEYWORDS: dict[str, list[str]] = {
                "QMSR": ["qmsr", "21 cfr 820", "21cfr820", "fda qms", "us fda", "part 820"],
                "EU_MDR": ["eu mdr", "mdr 2017/745", "2017/745", "eu regulation", "annex ix", "\u9644\u4ef6 ix", "\u6b50\u76df mdr", "ce marking"],
                "TFDA": ["tfda", "\u885b\u798f\u90e8", "\u885b\u751f\u798f\u5229\u90e8", "\u91ab\u7642\u5668\u6750", "\u53f0\u7063 fda", "taiwan fda"],
                "HC": ["health canada", "mdsap", "cmdcas", "canada", "\u52a0\u62ff\u5927"],
                "PMDA": ["pmda", "j-qms", "jis q 13485", "\u539a\u751f\u52de\u52d5\u7701", "\u65e5\u672c pmd\u6cd5", "japan"],
                "ANVISA": ["anvisa", "resolu\u00e7\u00e3o rdc", "brazil", "brasil", "\u5df4\u897f"],
                "TGA": ["tga", "artg", "australia", "\u6fb3\u6d32", "therapeutic goods"],
            }

            # Load crawled regulations and build dynamic keywords from them
            try:
                load_all_crawled_regulations()
            except Exception:
                pass  # Non-critical — proceed with predefined only

            all_regs = get_all_regulations()

            # Add dynamic keywords for any regulation not in the static map
            for reg_id, profile in all_regs.items():
                if reg_id not in REGULATION_DETECTION_KEYWORDS:
                    dynamic_kw: list[str] = []
                    for field_val in (
                        getattr(profile, "name_en", ""),
                        getattr(profile, "name_zh", ""),
                        getattr(profile, "country_name_en", ""),
                        getattr(profile, "country_name_zh", ""),
                    ):
                        if field_val and len(field_val) >= 4:
                            dynamic_kw.append(field_val.lower())
                    if dynamic_kw:
                        REGULATION_DETECTION_KEYWORDS[reg_id] = dynamic_kw

            # Build searchable text — title + tags ONLY.
            # Body is excluded because QMS form templates all contain a
            # "Global Regulatory Landscape" boilerplate section that lists
            # every major regulation (QMSR, MDR, TFDA, PMDA, HC, TGA…),
            # which causes Strategy 5 to falsely expand every document to
            # all 71 ISO 13485 clauses.  Cross-regulation expansion should
            # only fire when the document is explicitly authored for that
            # regulation (indicated by its title or tags).
            search_text = (title_normalized + " " + " ".join(doc_tags)).lower()

            # Detect which regulations are mentioned
            matched_reg_ids: set[str] = set()
            for reg_id, keywords in REGULATION_DETECTION_KEYWORDS.items():
                for kw in keywords:
                    if kw in search_text:
                        matched_reg_ids.add(reg_id)
                        break

            # Collect ISO 13485 clause IDs from matched regulations
            all_clause_set = set(all_clause_ids)
            for reg_id in matched_reg_ids:
                profile = all_regs.get(reg_id)
                if not profile:
                    continue
                # (a) iso_mapped keys where status != NOT_APPLICABLE
                iso_mapped = getattr(profile, "iso_mapped", {})
                for clause_id, mapping in iso_mapped.items():
                    status = getattr(mapping, "status", None)
                    if status != MappingStatus.NOT_APPLICABLE:
                        if clause_id in all_clause_set:
                            found_clauses.add(clause_id)
                # (b) unique_requirements -> related_iso_clauses
                unique_reqs = getattr(profile, "unique_requirements", [])
                for req in unique_reqs:
                    for related_clause in getattr(req, "related_iso_clauses", []):
                        if related_clause in all_clause_set:
                            found_clauses.add(related_clause)

        except ImportError:
            pass  # compliance_rules not available — skip Strategy 5
        except Exception:
            pass  # Non-critical — proceed without cross-regulation expansion

        # ---- Expand matched clauses to include sub-clauses ----
        expanded: set[str] = set()
        for clause in found_clauses:
            if clause in all_clause_ids:
                expanded.add(clause)
            prefix = clause + "."
            for cid in all_clause_ids:
                if cid.startswith(prefix):
                    expanded.add(cid)

        # ---- No fallback to all 71 clauses ----
        # If no strategy matched, return None to signal LLM fallback needed
        if not expanded:
            return None

        return sorted(expanded)

    @staticmethod
    def _llm_classify_doc(
        doc_id: str,
        doc_title: str,
        doc_body: str,
        all_clause_ids: list[str],
        checklist: dict,
        llm_completion_fn,
        model: str,
    ) -> list[str]:
        """Use LLM to determine which ISO 13485 clauses a document covers.

        This is the fallback when no regex/keyword strategy could match.
        Sends the doc title + first ~1500 chars of body to LLM with the
        full clause list, and asks the LLM to return matching clause IDs.

        Returns:
            List of matched clause IDs (may be empty if LLM fails).
        """
        # Build clause reference for prompt
        clause_ref_lines = []
        # clause_sort_key tolerates non-numeric parts ("Annex_IX_1.2"); int()
        # raised here, outside the try below, despite "may be empty if LLM fails".
        from src.analysis.clause_numbering import clause_sort_key

        for cid in sorted(all_clause_ids, key=clause_sort_key):
            info = checklist.get(cid, {})
            clause_ref_lines.append(f"  {cid}: {info.get('title', '')}")
        clause_ref_text = "\n".join(clause_ref_lines)

        body_preview = doc_body[:1500] if doc_body else "(no content available)"
        title_clean = doc_title.replace("_", " ")

        prompt = (
            f"You are an ISO 13485 QMS expert. Given a quality document, determine which "
            f"ISO 13485 clauses it is designed to cover.\n\n"
            f"Document ID: {doc_id}\n"
            f"Document Title: {title_clean}\n\n"
            f"Document Content (first ~1500 chars):\n{body_preview}\n\n"
            f"Available ISO 13485 clauses:\n{clause_ref_text}\n\n"
            f"Return ONLY a JSON array of clause IDs that this document covers. "
            f'For example: ["7.5.1", "7.5.2", "7.5.6"]\n'
            f"Be specific — only include clauses the document is actually about. "
            f"Do NOT include all clauses. Typical documents cover 1-15 clauses.\n"
            f"Return ONLY the JSON array, no other text."
        )

        try:
            messages = [{"role": "user", "content": prompt}]
            response = llm_completion_fn(
                model=model,
                messages=messages,
                temperature=0.0,
                max_tokens=500,
            )
            content = response.get("content", "").strip()

            # Parse JSON array from response
            # Handle cases where LLM wraps in ```json ... ```
            if "```" in content:
                content = content.split("```")[1]
                if content.startswith("json"):
                    content = content[4:]
                content = content.strip()

            import json as _json

            clause_list = _json.loads(content)

            if not isinstance(clause_list, list):
                logger.warning(f"LLM returned non-list for {doc_id}: {content}")
                return []

            # Validate and expand
            expanded: set[str] = set()
            for clause in clause_list:
                clause = str(clause).strip()
                if clause in all_clause_ids:
                    expanded.add(clause)
                # Also expand sub-clauses
                prefix = clause + "."
                for cid in all_clause_ids:
                    if cid.startswith(prefix):
                        expanded.add(cid)

            logger.info(
                f"LLM classified {doc_id} ({title_clean[:40]}) -> "
                f"{len(expanded)} clauses: {sorted(expanded)[:5]}..."
            )
            return sorted(expanded)

        except Exception as e:
            logger.warning(f"LLM classification failed for {doc_id}: {e}")
            return []

    # ── Querying ──

    def get_rows_for_document(self, doc_id: str) -> list[RowState]:
        """Get all rows for a specific document."""
        return [r for r in self._state.get_all_rows() if r.doc_id == doc_id]

    def get_rows_for_clause(self, clause_id: str) -> list[RowState]:
        """Get all rows for a specific clause (across all documents)."""
        return [r for r in self._state.get_all_rows() if r.clause_id == clause_id]

    def get_rows_by_verdict(self, verdict: str) -> list[RowState]:
        """Get rows filtered by verdict."""
        return self._state.get_rows_by_verdict(verdict)

    def get_rows_by_risk_level(self, risk_level: str) -> list[RowState]:
        """Get rows filtered by risk level."""
        return [r for r in self._state.get_all_rows() if r.risk_level == risk_level]

    def get_flagged_rows(self) -> list[RowState]:
        """Get rows flagged for RA review (cross-examination disagreement)."""
        return [r for r in self._state.get_all_rows() if r.flagged_for_ra]

    def get_incomplete_rows(self) -> list[RowState]:
        """Get rows that haven't completed all phases."""
        return [
            r
            for r in self._state.get_all_rows()
            if r.overall_status != PhaseStatus.COMPLETED.value
        ]

    # ── Statistics ──

    def summary(self) -> dict:
        """Generate a summary of the comparison table.

        ``verdict_distribution`` keeps its old shape (only verdicts that occur,
        now in ``Verdict.ALL`` order).  The explicit tallies of
        ``count_verdicts`` are added: ``verdict_counts`` (all five verdicts,
        zeros included), ``verdict_pending``, ``assessed_rows``,
        ``unassessed_rows``, ``findings`` and ``compliance_rate`` — computed
        over ASSESSED rows only; "insufficient data" / "not applicable" are
        neither findings nor compliance.
        """
        all_rows = self._state.get_all_rows()
        total = len(all_rows)

        risk_counts: dict[str, int] = {}
        doc_counts: dict[str, int] = {}
        flagged_count = 0

        for r in all_rows:
            if r.risk_level:
                risk_counts[r.risk_level] = risk_counts.get(r.risk_level, 0) + 1
            doc_counts[r.doc_id] = doc_counts.get(r.doc_id, 0) + 1
            if r.flagged_for_ra:
                flagged_count += 1

        tally = count_verdicts(all_rows)

        return {
            "total_rows": total,
            "documents_analyzed": len(doc_counts),
            "verdict_distribution": tally["distribution"],
            "verdict_counts": tally["counts"],
            "verdict_pending": tally["pending"],
            "assessed_rows": tally["assessed"],
            "unassessed_rows": tally["unassessed"],
            "findings": tally["findings"],
            "compliance_rate": tally["compliance_rate"],
            "compliance_rate_basis": "assessed_rows",
            "risk_distribution": risk_counts,
            "flagged_for_ra": flagged_count,
            "rows_per_document": doc_counts,
            "completion": self._state.progress_summary(),
        }

    # ── Single-row re-run support ──

    def reset_row_for_rerun(
        self,
        row_id: str,
        from_phase: Phase = Phase.GAP_SCAN,
    ) -> Optional[RowState]:
        """Reset a single row to re-run from a specific phase.

        Used for single-row re-run after RA correction.
        Preserves Phase 0 and 0.5 results, clears Phase 1+ results.

        Args:
            row_id: Row to reset
            from_phase: Phase to restart from (default: Phase 1 / GAP_SCAN)

        Returns:
            The reset RowState, or None if row not found
        """
        from src.analysis.state import PHASE_ORDER

        row = self._state.get_row(row_id)
        if row is None:
            return None

        # Clear phase results from the specified phase onwards
        phase_idx = PHASE_ORDER.index(from_phase)
        for p in PHASE_ORDER[phase_idx:]:
            row.phase_results.pop(p.value, None)

        # Reset row state
        row.current_phase = from_phase.value
        row.overall_status = PhaseStatus.PENDING.value

        # Clear downstream computed values if resetting from Phase 1+
        if phase_idx <= PHASE_ORDER.index(Phase.GAP_SCAN):
            row.evidence_items = []
            row.gap_severity = None
            row.risk_level = None
            row.verdict = None
            row.verdict_basis = None
            row.rule_verdict = None
            row.applicability = None  # produced by the gap scan
            row.verification_rounds = []
            row.verification_agreed = None
            row.flagged_for_ra = False
            row.debate_verdict = None
            row.remediation_suggestion = None
            row.remediation_regulation_cite = None
            # ``doc_content_status`` is deliberately KEPT: it is a property of
            # the document set by the Phase 0 data-quality gate, and Phase 0 is
            # not re-run for a single row (AnalysisPipeline._execute_row_phase
            # only advances past it; a resumed run skips it globally).
        if phase_idx <= PHASE_ORDER.index(Phase.RISK_ASSESSMENT):
            row.rule_verdict = None  # Phase 3 recomputes it
        if phase_idx <= PHASE_ORDER.index(Phase.VERIFICATION):
            row.debate_verdict = None  # the debate runs again

        row.updated_at = time.time()
        self._state.update_row(row)

        return row

    # ── RA modifications ──

    def override_verdict(
        self,
        row_id: str,
        new_verdict: str,
        reason: str,
        user_id: str = "ra_user",
    ) -> Optional[RowState]:
        """RA manually overrides a row's verdict.

        Risk auto-recalculates based on the new verdict (table lookup, no LLM)
        via ``risk_matrix.verdict_to_risk``, so the pair stays consistent: the
        "cannot judge" verdicts (insufficient_data / not_applicable) carry no
        risk level.  Previous values are saved in version_history.

        Args:
            row_id: Row to modify
            new_verdict: New verdict — one of ``Verdict.ALL`` (five values)
            reason: Why the RA is overriding
            user_id: Who made the change

        Raises:
            ValueError: If ``new_verdict`` is not one of ``Verdict.ALL``.
        """
        if new_verdict not in Verdict.ALL:
            raise ValueError(
                f"Invalid verdict: {new_verdict!r}. Must be one of {Verdict.ALL}"
            )
        row = self._state.get_row(row_id)
        if row is None:
            return None

        # Save current state to version history
        row.version_history.append(
            {
                "action": "override_verdict",
                "previous_verdict": row.verdict,
                "previous_risk_level": row.risk_level,
                "previous_gap_severity": row.gap_severity,
                "previous_verdict_basis": row.verdict_basis,
                "new_verdict": new_verdict,
                "reason": reason,
                "by": user_id,
                "at": time.time(),
            }
        )

        # Apply override
        row.ra_override = {
            "verdict": new_verdict,
            "reason": reason,
            "by": user_id,
            "at": time.time(),
        }
        row.verdict = new_verdict
        row.risk_level = verdict_to_risk(new_verdict, row.audit_impact)
        row.updated_at = time.time()

        self._state.update_row(row)
        return row

    def add_clause_note(
        self,
        row_id: str,
        note: str,
        user_id: str = "ra_user",
    ) -> Optional[RowState]:
        """Add a permanent note to a clause (always included in every analysis)."""
        row = self._state.get_row(row_id)
        if row is None:
            return None

        row.version_history.append(
            {
                "action": "add_note",
                "previous_note": row.ra_notes,
                "new_note": note,
                "by": user_id,
                "at": time.time(),
            }
        )

        row.ra_notes = note
        row.updated_at = time.time()
        self._state.update_row(row)
        return row

    def restore_llm_original(
        self, row_id: str, user_id: str = "ra_user"
    ) -> Optional[RowState]:
        """Restore the rule engine's verdict (undo RA override / debate write-back).

        Goes back to the verdict before the FIRST change recorded in
        version_history — an RA override (``override_verdict``) or an agreed
        cross-examination write-back (``debate_writeback``) — i.e. the rule
        verdict (``row.rule_verdict`` when set).  All versions are preserved
        in version_history.

        Args:
            row_id: Row to restore
            user_id: Who performed the restore (recorded in version_history)
        """
        row = self._state.get_row(row_id)
        if row is None:
            return None

        first_change = next(
            (
                e
                for e in row.version_history
                if e.get("action") in ("override_verdict", "debate_writeback")
            ),
            None,
        )
        if first_change is None:
            return row  # Nothing to restore

        target = row.rule_verdict or first_change.get("previous_verdict")
        if target is None:
            return row
        if row.ra_override is None and row.verdict == target:
            return row  # already the rule verdict

        if first_change.get("previous_verdict") == target:
            # Restore the risk level / gap severity / basis recorded with it,
            # so the restored row is internally consistent.
            risk_level = first_change.get("previous_risk_level")
            gap_severity = first_change.get("previous_gap_severity", row.gap_severity)
            basis = first_change.get("previous_verdict_basis", row.verdict_basis)
        else:
            # Phase 3 ran again after the first change (re-run / evidence
            # edit): the stored rule verdict is current — recompute its values.
            ev = self._evaluate_row_evidence(row, row.evidence_items)
            if ev["verdict"] == target:
                risk_level, gap_severity, basis = (
                    ev["risk_level"], ev["gap_severity"], ev["verdict_basis"]
                )
            else:
                risk_level = verdict_to_risk(target, row.audit_impact)
                gap_severity, basis = row.gap_severity, row.verdict_basis

        row.version_history.append(
            {
                "action": "restore_original",
                "restored_from": first_change.get("action"),
                "overridden_verdict": row.verdict,
                "overridden_risk_level": row.risk_level,
                "overridden_verdict_basis": row.verdict_basis,
                "restored_verdict": target,
                "restored_risk_level": risk_level,
                "restored_verdict_basis": basis,
                "by": user_id,
                "at": time.time(),
            }
        )

        row.verdict = target
        row.risk_level = risk_level
        row.gap_severity = gap_severity
        row.verdict_basis = basis
        row.ra_override = None
        if isinstance(row.debate_verdict, dict) and row.debate_verdict.get("applied"):
            # The write-back is no longer in effect.
            row.debate_verdict = dict(row.debate_verdict, applied=False, reverted=True)
        row.updated_at = time.time()

        self._state.update_row(row)
        return row

    @staticmethod
    def _evaluate_row_evidence(row: RowState, evidence_items: list) -> dict:
        """Run THE evidence → verdict algorithm (``risk_matrix.evaluate_evidence``)
        with the row's document-level context.

        The pipeline's Phase 3 calls the same function with the same arguments,
        so a manual recalculation on the report page can never disagree with
        the pipeline for the same evidence.
        """
        return evaluate_evidence(
            evidence_items,
            row.audit_impact,
            doc_content_status=row.doc_content_status,
            applicability=row.applicability,
        )

    def preview_evidence_recalc(
        self, row_id: str, evidence_items: list[dict]
    ) -> Optional[dict]:
        """Preview risk recalculation with modified evidence WITHOUT saving.

        Returns a dict with the recalculated gap_severity, risk_level, verdict,
        verdict_basis and evidence_stats so the UI can show a before/after
        comparison.  ``original`` holds the row's stored values (which may
        include an RA override or a debate write-back); its ``evidence_stats``
        are counted with the same rules as ``proposed``.
        """
        row = self._state.get_row(row_id)
        if row is None:
            return None

        proposed = self._evaluate_row_evidence(row, evidence_items)
        original_stats = self._evaluate_row_evidence(row, row.evidence_items)[
            "evidence_stats"
        ]

        return {
            "original": {
                "gap_severity": row.gap_severity,
                "risk_level": row.risk_level,
                "verdict": row.verdict,
                "verdict_basis": row.verdict_basis,
                "evidence_stats": dict(original_stats),
            },
            "proposed": {
                "gap_severity": proposed["gap_severity"],
                "risk_level": proposed["risk_level"],
                "verdict": proposed["verdict"],
                "verdict_basis": proposed["verdict_basis"],
                "capped": proposed["capped"],
                "evidence_stats": dict(proposed["evidence_stats"]),
            },
            "changed": (
                proposed["gap_severity"] != row.gap_severity
                or proposed["risk_level"] != row.risk_level
                or proposed["verdict"] != row.verdict
                or proposed["verdict_basis"] != row.verdict_basis
            ),
        }

    def update_evidence_items(
        self, row_id: str, evidence_items: list[dict], user_id: str = "ra_user"
    ) -> Optional[RowState]:
        """Update evidence items and recalculate risk using the rule engine.

        Saves the change to version_history for audit trail.  As before, an
        existing ``ra_override`` record, ``debate_verdict`` record and the
        version history are left in place (only the stored verdict fields are
        recalculated), so restoring / auditing still works afterwards.
        """
        row = self._state.get_row(row_id)
        if row is None:
            return None

        # Snapshot previous state for version_history
        prev_evidence = row.evidence_items.copy() if row.evidence_items else []
        prev_gap = row.gap_severity
        prev_risk = row.risk_level
        prev_verdict = row.verdict
        prev_basis = row.verdict_basis

        # Update evidence items
        row.evidence_items = evidence_items

        # Recalculate with the shared algorithm (same as pipeline Phase 3)
        result = self._evaluate_row_evidence(row, evidence_items)
        row.gap_severity = result["gap_severity"]
        row.risk_level = result["risk_level"]
        row.verdict = result["verdict"]
        row.verdict_basis = result["verdict_basis"]
        row.rule_verdict = result["verdict"]

        # Record in version_history
        row.version_history.append(
            {
                "action": "update_evidence",
                "previous_evidence_count": len(prev_evidence),
                "new_evidence_count": len(evidence_items),
                "previous_gap_severity": prev_gap,
                "new_gap_severity": row.gap_severity,
                "previous_risk_level": prev_risk,
                "new_risk_level": row.risk_level,
                "previous_verdict": prev_verdict,
                "new_verdict": row.verdict,
                "previous_verdict_basis": prev_basis,
                "new_verdict_basis": row.verdict_basis,
                "by": user_id,
                "at": time.time(),
            }
        )

        row.updated_at = time.time()
        self._state.update_row(row)
        return row

    # ── Persistence ──

    def save(self) -> Path:
        """Save the comparison table (via PipelineState) to disk."""
        filepath = self._storage_dir / f"{self._state.run_id}.json"
        self._state.save(filepath)
        return filepath

    @classmethod
    def load(cls, run_id: str, storage_dir: Path = _DEFAULT_DIR) -> "ComparisonTable":
        """Load a comparison table from disk."""
        filepath = storage_dir / f"{run_id}.json"
        state = PipelineState.load(filepath)
        return cls(state, storage_dir)

    @classmethod
    def list_runs(cls, storage_dir: Path = _DEFAULT_DIR) -> list[dict]:
        """List all saved pipeline runs."""
        if not storage_dir.exists():
            return []

        runs = []
        for f in sorted(storage_dir.glob("run_*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                runs.append(
                    {
                        "run_id": data.get("run_id", f.stem),
                        "created_at": data.get("created_at"),
                        "status": data.get("status"),
                        "total_rows": len(data.get("rows", {})),
                        "standard": data.get("standard"),
                        "mode": data.get("mode"),
                    }
                )
            except Exception:
                continue

        return runs

    # ── Export helpers ──

    def to_flat_rows(self, lang: str = "zh-TW") -> list[dict]:
        """Export comparison table as flat dicts (for Word/Excel export).

        Each dict has all relevant fields flattened for easy rendering.
        """
        _lk = "en" if not lang.startswith("zh") and not lang.startswith("ja") else "ja" if lang.startswith("ja") else "zh"
        rows = []
        for r in self._state.get_all_rows():
            verdict_disp = VERDICT_DISPLAY.get(r.verdict or "", {})
            risk_disp = RISK_LEVEL_DISPLAY.get(r.risk_level or "", {})
            basis_disp = VERDICT_BASIS_DISPLAY.get(r.verdict_basis or "", {})

            # Count evidence found/total
            evidence_found = sum(1 for e in r.evidence_items if e.get("found", False))
            evidence_total = len(r.expected_evidence)

            # Build per-phase status summary for frontend pipeline icons
            phase_status_summary = {}
            for phase_key in (
                "phase_0",
                "phase_0_5",
                "phase_1",
                "phase_2",
                "phase_3",
                "phase_4",
                "phase_5",
                "phase_6",
            ):
                pr = r.phase_results.get(phase_key)
                if pr:
                    phase_status_summary[phase_key] = pr.get("status", "pending")
                else:
                    phase_status_summary[phase_key] = "pending"

            rows.append(
                {
                    "row_id": r.row_id,
                    "clause_id": r.clause_id,
                    "clause_title": r.clause_title,
                    "doc_id": r.doc_id,
                    "doc_title": r.doc_title,
                    "audit_impact": r.audit_impact,
                    "audit_question": r.audit_question,
                    "expected_evidence": r.expected_evidence,
                    "evidence_found": evidence_found,
                    "evidence_total": evidence_total,
                    "gap_severity": r.gap_severity,
                    "risk_level": r.risk_level,
                    "risk_icon": risk_disp.get("icon", ""),
                    "risk_label": risk_disp.get(f"label_{_lk}", risk_disp.get("label_zh", "")),
                    "verdict": r.verdict,
                    "verdict_icon": verdict_disp.get("icon", ""),
                    "verdict_label": verdict_disp.get(f"label_{_lk}", verdict_disp.get("label_zh", "")),
                    # Why the row got its verdict + the inputs behind the two
                    # "cannot judge" verdicts (contract with the report UI).
                    "verdict_basis": r.verdict_basis,
                    "verdict_basis_label": basis_disp.get(
                        f"label_{_lk}", basis_disp.get("label_zh", "")
                    ),
                    "rule_verdict": r.rule_verdict,
                    "doc_content_status": r.doc_content_status,
                    "applicability": r.applicability,
                    "debate_verdict": r.debate_verdict,
                    # Clause numbering the row's clause_id uses (None = a row
                    # stored before the 2016 renumbering) — see
                    # clause_numbering.checklist_key_for.
                    "checklist_numbering": getattr(r, "checklist_numbering", None),
                    "remediation": _coerce_str(r.remediation_suggestion) or _extract_p4_field(r, "summary"),
                    "remediation_suggestion": _coerce_str(r.remediation_suggestion) or _extract_p4_field(r, "summary"),
                    "remediation_regulation_cite": _coerce_str(r.remediation_regulation_cite) or _extract_p4_field(r, "regulation_citation"),
                    "flagged_for_ra": r.flagged_for_ra,
                    "ra_override": r.ra_override,
                    "ra_notes": r.ra_notes,
                    "verification_agreed": r.verification_agreed,
                    "verification_rounds": len(r.verification_rounds),
                    "qa_audit": r.qa_audit,
                    "phase_status_summary": phase_status_summary,
                    "analyzer_position": _extract_analyzer_position(r),
                    "verifier_position": _extract_verifier_position(r),
                    "r1_analyzer_position": _extract_r1_field(r, "analyzer", "position"),
                    "r1_analyzer_confidence": _extract_r1_field(r, "analyzer", "confidence"),
                    "r1_key_evidence": _extract_r1_field(r, "analyzer", "key_evidence"),
                    "r1_verifier_challenges": _extract_r1_field(r, "verifier", "challenges"),
                    "r1_agreement_level": _extract_r1_field(r, "verifier", "agreement_level"),
                    "r1_verifier_assessment": _extract_r1_field(r, "verifier", "overall_assessment"),
                }
            )

        # Sort by clause_id for consistent ordering using natural sort
        # (handles annex/letter-based clause IDs like "Annex_IX_1.2")
        def _clause_sort_key(row: dict) -> list:
            clause_id = row.get("clause_id", "") or ""
            parts = clause_id.replace("_", ".").split(".")
            result = []
            for p in parts:
                if p:
                    try:
                        result.append((0, int(p), ""))
                    except ValueError:
                        result.append((1, 0, p.lower()))
            return result if result else [(999, 0, "")]
        rows.sort(key=_clause_sort_key)
        return rows


def count_verdicts(rows) -> dict:
    """Tally row verdicts explicitly over the five ``Verdict.ALL`` values.

    Accepts ``RowState`` objects or row dicts.  Never raises on an unknown
    verdict (it is kept under ``other``) and never drops a row: every row is
    in exactly one of ``counts`` / ``other`` / ``pending``.

    Returns a dict with:
      * ``counts``       — {verdict: n} for all five verdicts, zeros included;
      * ``distribution`` — like ``counts`` but only non-zero entries (in
        ``Verdict.ALL`` order, then unknown verdicts) — the historical
        ``verdict_distribution`` shape;
      * ``other``        — unknown verdict strings;
      * ``pending``      — rows without a verdict yet;
      * ``assessed``     — full + partial + non-compliance;
      * ``unassessed``   — insufficient data + not applicable (never counted
        as findings nor as compliance);
      * ``findings``     — partial + non-compliance;
      * ``compliance_rate`` — full / assessed × 100 (one decimal), ``None``
        when no row was assessed.  Computed over ASSESSED rows only.
    """
    counts: dict[str, int] = {v: 0 for v in Verdict.ALL}
    other: dict[str, int] = {}
    pending = 0
    for r in rows or []:
        v = r.get("verdict") if isinstance(r, dict) else getattr(r, "verdict", None)
        if not v:
            pending += 1
        elif v in counts:
            counts[v] += 1
        else:
            other[v] = other.get(v, 0) + 1

    assessed = sum(counts[v] for v in Verdict.ASSESSED)
    unassessed = sum(counts[v] for v in Verdict.UNASSESSED)
    findings = counts[Verdict.PARTIAL_COMPLIANCE] + counts[Verdict.NON_COMPLIANCE]
    distribution = {v: n for v, n in counts.items() if n}
    distribution.update(other)
    return {
        "counts": counts,
        "distribution": distribution,
        "other": other,
        "pending": pending,
        "assessed": assessed,
        "unassessed": unassessed,
        "findings": findings,
        "compliance_rate": (
            round(counts[Verdict.FULL_COMPLIANCE] / assessed * 100, 1)
            if assessed
            else None
        ),
    }


def _coerce_str(value) -> str:
    """Coerce any field value to str, handling dicts that LLMs sometimes return.

    Converts {"primary": "...", "supplementary": {...}} to a readable string
    so old JSON state files with mis-typed regulation_citation don't crash exports.
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        primary = value.get("primary", "")
        supp = value.get("supplementary", {})
        if isinstance(supp, dict) and supp:
            supp_str = "; ".join(f"{k}: {v}" for k, v in supp.items())
            return f"{primary} | 補充: {supp_str}" if primary else supp_str
        return str(primary) if primary else str(value)
    if isinstance(value, (list, tuple)):
        return "; ".join(str(x) for x in value)
    return str(value)


def _extract_p4_field(row_state, field: str) -> str:
    """Fallback: read a remediation field from phase_4 output when row-level field is None.
    Handles the case where _parse_doc_remediation_response stored summaries in output."""
    p4 = (getattr(row_state, "phase_results", {}) or {}).get("phase_4", {})
    if not isinstance(p4, dict):
        return ""
    clause_remediation = (p4.get("output") or {}).get("clause_remediation", {})
    if not isinstance(clause_remediation, dict):
        return ""
    clause_id = getattr(row_state, "clause_id", "")
    rem = clause_remediation.get(clause_id, {})
    return str(rem.get(field, "") or "") if isinstance(rem, dict) else ""


def _extract_analyzer_position(row_state) -> str:
    """Extract P5 analyzer position text from verification_rounds."""
    rounds = getattr(row_state, "verification_rounds", []) or []
    for rd in rounds:
        if isinstance(rd, dict):
            analyzer = rd.get("analyzer", {})
            pos = analyzer.get("position", analyzer.get("response", ""))
            if pos:
                return str(pos)[:800]
    return ""


def _extract_verifier_position(row_state) -> str:
    """Extract P5 verifier overall_assessment from verification_rounds."""
    rounds = getattr(row_state, "verification_rounds", []) or []
    for rd in rounds:
        if isinstance(rd, dict):
            verifier = rd.get("verifier", {})
            assessment = verifier.get("overall_assessment", "")
            if assessment:
                return str(assessment)[:600]
    return ""


def _extract_r1_field(row_state, role: str, field: str) -> str:
    """Extract a specific field from R1 (first verification round)."""
    rounds = getattr(row_state, "verification_rounds", []) or []
    if not rounds:
        return ""
    r1 = rounds[0]
    if not isinstance(r1, dict):
        return ""
    val = r1.get(role, {})
    if not isinstance(val, dict):
        return ""
    result = val.get(field, "")
    if isinstance(result, list):
        return "; ".join(str(x) for x in result)
    return str(result) if result else ""


def build_initial_rows(
    scan_result: dict,
    standard: str = "ISO_13485",
    storage_dir: Path = _DEFAULT_DIR,
    llm_completion_fn=None,
    model: str = "default",
    lang: str = "en",
) -> ComparisonTable:
    """Convenience: create a new PipelineState + ComparisonTable and populate rows.

    Args:
        scan_result: Output of scan_regulatory_references()
        standard: Standard to analyze against
        storage_dir: Where to save pipeline state
        llm_completion_fn: LLM function for fallback doc classification
        model: LLM model name
        lang: Language code for audit questions and expected evidence
            ("en", "ja", or "zh"). Defaults to English.

    Returns:
        ComparisonTable ready for pipeline execution
    """
    state = PipelineState(standard=standard)
    table = ComparisonTable(state, storage_dir)
    table.populate_from_scan(scan_result, standard, llm_completion_fn, model, lang=lang)
    return table
