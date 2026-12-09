"""
AI-QMS — Risk Matrix Engine
============================

Deterministic risk assessment: audit_impact × gap_severity → risk_level.
No LLM involved — pure rule-engine lookup.

Risk Matrix:
    ┌──────────┬──────────┬────────────┬────────────┬──────────┬──────┐
    │          │ Missing  │ Incomplete │ Inadequate │ Outdated │ None │
    ├──────────┼──────────┼────────────┼────────────┼──────────┼──────┤
    │ Critical │ 🔴       │ 🔴         │ 🟡         │ 🟡       │ ✅   │
    │ Major    │ 🟠       │ 🟡         │ 🟡         │ 🟡       │ ✅   │
    │ Minor    │ 🟡       │ 🟢         │ 🟢         │ 🟢       │ ✅   │
    └──────────┴──────────┴────────────┴────────────┴──────────┴──────┘

    "Inadequate" and "Outdated" only arise when EVERY expected element was
    found, so they never map to a non-compliance level: a row whose elements
    are all present is at most "partial compliance".

Risk Levels:
    🔴 = immediate_correction  (❌ 立即改正)
    🟠 = deadline_correction   (❌ 限期改正)
    🟡 = improvement_plan      (⚠️ 改善計畫)
    🟢 = suggested_improvement (⚠️ 建議改善)
    ✅ = compliant             (✅ 符合)

Single entry point
------------------
``evaluate_evidence()`` is the ONE place that turns evidence items into
gap_severity / risk_level / verdict.  The pipeline (Phase 3) and the report
page's manual recalculation both call it, so the same evidence always yields
the same result.  It is also the only producer of the two "cannot judge"
verdicts — ``insufficient_data`` and ``not_applicable`` — so that a row which
was never analysed, or whose document is empty / a blank form, is not reported
as "non-compliance".
"""

from typing import Any, Iterable, Optional

__all__ = [
    "RiskLevel",
    "GapSeverity",
    "AuditImpact",
    "Verdict",
    "VerdictBasis",
    "EvidenceStatus",
    "assess_risk",
    "assess_clause",
    "determine_gap_severity",
    "evaluate_evidence",
    "risk_to_verdict",
    "verdict_to_risk",
    "RISK_MATRIX",
    "RISK_LEVEL_DISPLAY",
    "VERDICT_DISPLAY",
    "VERDICT_BASIS_DISPLAY",
]


# ============================================================
# Type constants
# ============================================================


class AuditImpact:
    """Audit impact levels — predefined per clause in compliance_rules.py."""

    CRITICAL = "critical"
    MAJOR = "major"
    MINOR = "minor"

    ALL = (CRITICAL, MAJOR, MINOR)


class GapSeverity:
    """Gap severity — determined by code counting evidence search results."""

    MISSING = "missing"  # 預期證據全部沒找到
    INCOMPLETE = "incomplete"  # 找到部分，缺關鍵項目
    INADEQUATE = "inadequate"  # 全找到，但內容不足以涵蓋要求
    OUTDATED = "outdated"  # 找到且內容充分，但文件版本過期
    NONE = "none"  # 全找到且涵蓋所有要求（符合）

    ALL = (MISSING, INCOMPLETE, INADEQUATE, OUTDATED, NONE)


class RiskLevel:
    """Risk assessment result — lookup from matrix."""

    IMMEDIATE_CORRECTION = "immediate_correction"  # 🔴 立即改正
    DEADLINE_CORRECTION = "deadline_correction"  # 🟠 限期改正
    IMPROVEMENT_PLAN = "improvement_plan"  # 🟡 改善計畫
    SUGGESTED_IMPROVEMENT = "suggested_improvement"  # 🟢 建議改善
    COMPLIANT = "compliant"  # ✅ 符合

    ALL = (
        IMMEDIATE_CORRECTION,
        DEADLINE_CORRECTION,
        IMPROVEMENT_PLAN,
        SUGGESTED_IMPROVEMENT,
        COMPLIANT,
    )


class Verdict:
    """Final verdict displayed in the report."""

    FULL_COMPLIANCE = "full_compliance"  # ✅ 完全符合
    PARTIAL_COMPLIANCE = "partial_compliance"  # ⚠️ 部分符合
    NON_COMPLIANCE = "non_compliance"  # ❌ 未符合
    INSUFFICIENT_DATA = "insufficient_data"  # ⬜ 資料不足（未分析／分析失敗／文件空白或轉檔遺失）
    NOT_APPLICABLE = "not_applicable"  # ➖ 不適用（文件明載排除，且排除聲明已於內文核對）

    ALL = (FULL_COMPLIANCE, PARTIAL_COMPLIANCE, NON_COMPLIANCE, INSUFFICIENT_DATA, NOT_APPLICABLE)

    # Verdicts produced by counting evidence.  These are the only verdicts a
    # cross-examination write-back may move a row between.
    ASSESSED = (FULL_COMPLIANCE, PARTIAL_COMPLIANCE, NON_COMPLIANCE)

    # "Cannot judge" verdicts.  They say nothing about compliance, so they are
    # never changed by the debate and never counted as findings.
    UNASSESSED = (INSUFFICIENT_DATA, NOT_APPLICABLE)

    # Verdicts that do not require LLM phases (P2/P4/P5)
    LLM_SKIP = (FULL_COMPLIANCE, NOT_APPLICABLE, INSUFFICIENT_DATA)


class EvidenceStatus:
    """Values of ``EvidenceItem.analysis_status``.

    ``None`` (the default) means the model actually assessed the item.  The
    other values mark filler items created by code because the model never
    judged them — they must not be read as "the evidence is missing".
    """

    NOT_ANALYZED = "not_analyzed"  # never sent to the model (e.g. pre-filtered)
    ANALYSIS_FAILED = "analysis_failed"  # model call / response parsing failed

    UNASSESSED = (NOT_ANALYZED, ANALYSIS_FAILED)


class VerdictBasis:
    """Machine-readable reason for a verdict (stored as ``RowState.verdict_basis``)."""

    RULE_ENGINE = "rule_engine"  # evidence count → gap severity → risk matrix
    NOT_ANALYZED = "not_analyzed"  # row never shown to the model
    ANALYSIS_FAILED = "analysis_failed"  # model call / parsing failed for the row
    NO_CONTENT = "no_content"  # document missing, obsolete or empty
    CONVERSION_LOSS = "conversion_loss"  # most content lost when converting the file
    BLANK_TEMPLATE = "blank_template"  # unfilled form / template
    NO_EVIDENCE_ITEMS = "no_evidence_items"  # nothing to count
    NOT_APPLICABLE = "not_applicable"  # exclusion statement verified in the document
    DEBATE_WRITEBACK = "debate_writeback"  # changed by an agreed cross-examination

    # Document-level conditions under which missing evidence proves nothing.
    DOCUMENT_UNRELIABLE = (CONVERSION_LOSS, BLANK_TEMPLATE)

    ALL = (
        RULE_ENGINE,
        NOT_ANALYZED,
        ANALYSIS_FAILED,
        NO_CONTENT,
        CONVERSION_LOSS,
        BLANK_TEMPLATE,
        NO_EVIDENCE_ITEMS,
        NOT_APPLICABLE,
        DEBATE_WRITEBACK,
    )


# ============================================================
# Display mappings (for UI / reports)
# ============================================================

RISK_LEVEL_DISPLAY = {
    RiskLevel.IMMEDIATE_CORRECTION: {
        "icon": "🔴",
        "label_zh": "立即改正",
        "label_en": "Immediate Correction",
        "label_ja": "即時是正",
        "action_zh": "❌ 需立即改正",
        "action_en": "❌ Immediate Correction Required",
        "action_ja": "❌ 即時是正が必要",
    },
    RiskLevel.DEADLINE_CORRECTION: {
        "icon": "🟠",
        "label_zh": "限期改正",
        "label_en": "Deadline Correction",
        "label_ja": "期限付き是正",
        "action_zh": "❌ 限期改正",
        "action_en": "❌ Deadline Correction",
        "action_ja": "❌ 期限付き是正",
    },
    RiskLevel.IMPROVEMENT_PLAN: {
        "icon": "🟡",
        "label_zh": "改善計畫",
        "label_en": "Improvement Plan",
        "label_ja": "改善計画",
        "action_zh": "⚠️ 需提出改善計畫",
        "action_en": "⚠️ Improvement Plan Required",
        "action_ja": "⚠️ 改善計画が必要",
    },
    RiskLevel.SUGGESTED_IMPROVEMENT: {
        "icon": "🟢",
        "label_zh": "建議改善",
        "label_en": "Suggested Improvement",
        "label_ja": "改善推奨",
        "action_zh": "⚠️ 建議改善",
        "action_en": "⚠️ Suggested Improvement",
        "action_ja": "⚠️ 改善を推奨",
    },
    RiskLevel.COMPLIANT: {
        "icon": "✅",
        "label_zh": "符合",
        "label_en": "Compliant",
        "label_ja": "適合",
        "action_zh": "✅ 符合要求",
        "action_en": "✅ Compliant",
        "action_ja": "✅ 適合",
    },
}

VERDICT_DISPLAY = {
    Verdict.FULL_COMPLIANCE: {
        "icon": "✅",
        "label_zh": "完全符合",
        "label_en": "Full Compliance",
        "label_ja": "完全準拠",
    },
    Verdict.PARTIAL_COMPLIANCE: {
        "icon": "⚠️",
        "label_zh": "部分符合",
        "label_en": "Partial Compliance",
        "label_ja": "部分準拠",
    },
    Verdict.NON_COMPLIANCE: {
        "icon": "❌",
        "label_zh": "未符合",
        "label_en": "Non-Compliance",
        "label_ja": "不適合",
    },
    Verdict.INSUFFICIENT_DATA: {
        "icon": "⬜",
        "label_zh": "資料不足",
        "label_en": "Insufficient Data",
        "label_ja": "データ不足",
    },
    Verdict.NOT_APPLICABLE: {
        "icon": "➖",
        "label_zh": "不適用",
        "label_en": "Not Applicable",
        "label_ja": "適用外",
    },
}

# Human-readable explanation of each verdict basis (shown next to the verdict).
VERDICT_BASIS_DISPLAY = {
    VerdictBasis.RULE_ENGINE: {
        "label_zh": "依證據要素計數判定",
        "label_en": "Determined by counting evidence elements",
        "label_ja": "証拠要素の件数に基づく判定",
    },
    VerdictBasis.NOT_ANALYZED: {
        "label_zh": "未分析：此條款未送交模型分析，無法判定",
        "label_en": "Not analyzed: this clause was never sent to the model, so it cannot be judged",
        "label_ja": "未分析：この条項はモデルに送られておらず、判定できません",
    },
    VerdictBasis.ANALYSIS_FAILED: {
        "label_zh": "分析失敗：模型呼叫或回應解析失敗，無法判定",
        "label_en": "Analysis failed: the model call or response parsing failed, so it cannot be judged",
        "label_ja": "分析失敗：モデル呼び出しまたは応答の解析に失敗し、判定できません",
    },
    VerdictBasis.NO_CONTENT: {
        "label_zh": "文件不存在、已作廢或內容為空，無法判定",
        "label_en": "The document is missing, obsolete or empty, so it cannot be judged",
        "label_ja": "文書が存在しない、廃止済み、または内容が空のため判定できません",
    },
    VerdictBasis.CONVERSION_LOSS: {
        "label_zh": "文件轉檔後內容大量遺失，缺少證據不代表不符合",
        "label_en": "Most of the document was lost in conversion; missing evidence does not prove non-compliance",
        "label_ja": "変換時に文書内容の大部分が失われました。証拠の欠如は不適合を意味しません",
    },
    VerdictBasis.BLANK_TEMPLATE: {
        "label_zh": "文件為空白表單／範本，沒有可供判定的填寫內容",
        "label_en": "The document is a blank form/template with no filled-in content to judge",
        "label_ja": "文書は未記入の様式／テンプレートで、判定できる記入内容がありません",
    },
    VerdictBasis.NO_EVIDENCE_ITEMS: {
        "label_zh": "此列沒有任何證據項目，無法判定",
        "label_en": "This row has no evidence items, so it cannot be judged",
        "label_ja": "この行には証拠項目がなく、判定できません",
    },
    VerdictBasis.NOT_APPLICABLE: {
        "label_zh": "文件明載此條款不適用（排除聲明已於文件內文核對）",
        "label_en": "The document states this clause does not apply (exclusion statement verified in the document text)",
        "label_ja": "文書にこの条項が適用外である旨が明記されています（除外記述を本文で確認済み）",
    },
    VerdictBasis.DEBATE_WRITEBACK: {
        "label_zh": "交叉詰問雙方一致同意後回寫（已通過守門規則）",
        "label_en": "Written back after both cross-examination sides agreed (guard rules passed)",
        "label_ja": "交差尋問で双方が合意し、ガード規則を通過したうえで反映",
    },
}


# ============================================================
# Risk Matrix (audit_impact × gap_severity → risk_level)
# ============================================================

RISK_MATRIX: dict[tuple[str, str], str] = {
    # Critical impact
    (AuditImpact.CRITICAL, GapSeverity.MISSING): RiskLevel.IMMEDIATE_CORRECTION,
    (AuditImpact.CRITICAL, GapSeverity.INCOMPLETE): RiskLevel.IMMEDIATE_CORRECTION,
    # INADEQUATE / OUTDATED mean every expected element WAS found, so the row is
    # at most "partial compliance" — never a non-compliance level.
    (AuditImpact.CRITICAL, GapSeverity.INADEQUATE): RiskLevel.IMPROVEMENT_PLAN,
    (AuditImpact.CRITICAL, GapSeverity.OUTDATED): RiskLevel.IMPROVEMENT_PLAN,
    (AuditImpact.CRITICAL, GapSeverity.NONE): RiskLevel.COMPLIANT,
    # Major impact
    (AuditImpact.MAJOR, GapSeverity.MISSING): RiskLevel.DEADLINE_CORRECTION,
    (AuditImpact.MAJOR, GapSeverity.INCOMPLETE): RiskLevel.IMPROVEMENT_PLAN,
    (AuditImpact.MAJOR, GapSeverity.INADEQUATE): RiskLevel.IMPROVEMENT_PLAN,
    (AuditImpact.MAJOR, GapSeverity.OUTDATED): RiskLevel.IMPROVEMENT_PLAN,
    (AuditImpact.MAJOR, GapSeverity.NONE): RiskLevel.COMPLIANT,
    # Minor impact
    (AuditImpact.MINOR, GapSeverity.MISSING): RiskLevel.IMPROVEMENT_PLAN,
    (AuditImpact.MINOR, GapSeverity.INCOMPLETE): RiskLevel.SUGGESTED_IMPROVEMENT,
    (AuditImpact.MINOR, GapSeverity.INADEQUATE): RiskLevel.SUGGESTED_IMPROVEMENT,
    (AuditImpact.MINOR, GapSeverity.OUTDATED): RiskLevel.SUGGESTED_IMPROVEMENT,
    (AuditImpact.MINOR, GapSeverity.NONE): RiskLevel.COMPLIANT,
}


# ============================================================
# Risk-level to verdict mapping
# ============================================================

_RISK_TO_VERDICT: dict[str, str] = {
    RiskLevel.IMMEDIATE_CORRECTION: Verdict.NON_COMPLIANCE,
    RiskLevel.DEADLINE_CORRECTION: Verdict.NON_COMPLIANCE,
    RiskLevel.IMPROVEMENT_PLAN: Verdict.PARTIAL_COMPLIANCE,
    RiskLevel.SUGGESTED_IMPROVEMENT: Verdict.PARTIAL_COMPLIANCE,
    RiskLevel.COMPLIANT: Verdict.FULL_COMPLIANCE,
}


# ============================================================
# Public API
# ============================================================


def assess_risk(audit_impact: str, gap_severity: str) -> str:
    """Look up risk level from the matrix.

    Args:
        audit_impact: One of AuditImpact.ALL ("critical", "major", "minor")
        gap_severity: One of GapSeverity.ALL ("missing", "incomplete",
                      "inadequate", "outdated", "none")

    Returns:
        Risk level string (one of RiskLevel.ALL)

    Raises:
        ValueError: If audit_impact or gap_severity is invalid
    """
    key = (audit_impact, gap_severity)
    result = RISK_MATRIX.get(key)
    if result is None:
        raise ValueError(
            f"Invalid risk matrix lookup: audit_impact={audit_impact!r}, "
            f"gap_severity={gap_severity!r}. "
            f"Valid audit_impact: {AuditImpact.ALL}, "
            f"valid gap_severity: {GapSeverity.ALL}"
        )
    return result


def risk_to_verdict(risk_level: str) -> str:
    """Convert risk level to display verdict.

    Args:
        risk_level: One of RiskLevel.ALL

    Returns:
        Verdict string (one of Verdict.ALL)

    Raises:
        ValueError: If risk_level is invalid
    """
    result = _RISK_TO_VERDICT.get(risk_level)
    if result is None:
        raise ValueError(
            f"Invalid risk level: {risk_level!r}. Valid values: {RiskLevel.ALL}"
        )
    return result


def determine_gap_severity(
    expected_count: int,
    found_count: int,
    has_inadequate: bool = False,
    has_outdated: bool = False,
) -> str:
    """Determine gap severity from evidence search results.

    This is the code-based (deterministic) logic that replaces LLM judgment.
    Called after Phase 1-2 (gap scan + checklist verification) complete.

    Args:
        expected_count: Total number of expected evidence items
        found_count: Number of evidence items actually found in documents
        has_inadequate: True if any found evidence was flagged as inadequate
                       (content exists but doesn't sufficiently address the requirement)
        has_outdated: True if any found evidence references an outdated document version

    Returns:
        Gap severity string (one of GapSeverity.ALL)

    Examples:
        >>> determine_gap_severity(3, 0)
        'missing'
        >>> determine_gap_severity(3, 2)
        'incomplete'
        >>> determine_gap_severity(3, 3, has_inadequate=True)
        'inadequate'
        >>> determine_gap_severity(3, 3, has_outdated=True)
        'outdated'
        >>> determine_gap_severity(3, 3)
        'none'
    """
    if expected_count <= 0:
        # No expected evidence defined — cannot assess
        return GapSeverity.NONE

    if found_count <= 0:
        return GapSeverity.MISSING

    if found_count < expected_count:
        return GapSeverity.INCOMPLETE

    # All evidence found — check quality
    if has_inadequate:
        return GapSeverity.INADEQUATE

    if has_outdated:
        return GapSeverity.OUTDATED

    return GapSeverity.NONE


def verdict_to_risk(verdict: Optional[str], audit_impact: str) -> Optional[str]:
    """Reverse-map a (manually chosen) verdict to a risk level.

    Used when a reviewer overrides a verdict and the risk level has to follow.
    The gap severity picked for each verdict is the one whose matrix cell maps
    back to that same verdict for every audit impact, so the pair stays
    consistent (the old mapping turned "partial" on a critical clause into
    "immediate correction", i.e. a non-compliance level).

    Returns ``None`` for the "cannot judge" verdicts and for unknown input —
    they carry no risk level.
    """
    gap_severity = {
        Verdict.FULL_COMPLIANCE: GapSeverity.NONE,
        Verdict.PARTIAL_COMPLIANCE: GapSeverity.INADEQUATE,
        Verdict.NON_COMPLIANCE: GapSeverity.MISSING,
    }.get(verdict or "")
    if gap_severity is None:
        return None
    risk_level = RISK_MATRIX.get((audit_impact, gap_severity))
    if risk_level is None:
        return None
    if verdict == Verdict.NON_COMPLIANCE and _RISK_TO_VERDICT.get(risk_level) != verdict:
        # Minor clauses: "missing" is only an improvement plan in the matrix,
        # but the reviewer explicitly chose non-compliance.
        return RiskLevel.DEADLINE_CORRECTION
    return risk_level


def _ev_get(item: Any, key: str, default: Any = None) -> Any:
    """Read ``key`` from an evidence item given as a dict or an ``EvidenceItem``."""
    if isinstance(item, dict):
        return item.get(key, default)
    return getattr(item, key, default)


def evaluate_evidence(
    evidence_items: Optional[Iterable[Any]],
    audit_impact: str,
    *,
    doc_content_status: Optional[str] = None,
    applicability: Optional[dict] = None,
) -> dict:
    """Turn a row's evidence items into gap severity, risk level and verdict.

    This is the single algorithm shared by the pipeline (Phase 3) and the
    report page's manual recalculation.

    Counting rules:
      * An element that was found but judged "not specific enough"
        (``is_inadequate``) still COUNTS AS FOUND.  It lowers the row to
        ``inadequate`` only when every element was found.
      * A row whose elements are all found is at most "partial compliance".
      * ``is_inadequate`` / ``is_outdated`` are only honoured on found items.

    "Cannot judge" outcomes (never reported as non-compliance):
      * ``doc_content_status == "no_content"``            → insufficient_data
      * no evidence items at all                         → insufficient_data
      * no item was actually assessed by the model
        (all ``analysis_status`` in EvidenceStatus.UNASSESSED and none found)
                                                         → insufficient_data
      * ``applicability`` = {"applicable": False, "verified": True} and no
        evidence found                                   → not_applicable
      * ``doc_content_status`` in ("conversion_loss", "blank_template") and the
        rules would say non-compliance                   → insufficient_data
        (absence of evidence in such a document proves nothing)

    Args:
        evidence_items: Dicts or ``EvidenceItem`` objects.
        audit_impact: One of ``AuditImpact.ALL``.
        doc_content_status: ``None`` or one of ``VerdictBasis.NO_CONTENT`` /
            ``CONVERSION_LOSS`` / ``BLANK_TEMPLATE`` (set by the data-quality gate).
        applicability: ``None`` or a dict ``{"applicable": bool, "reason": str,
            "quote": str, "verified": bool}`` produced by the gap scan.  Only a
            *verified* "not applicable" (the quoted exclusion statement was
            located in the document text by code) has any effect.

    Returns:
        dict with keys ``gap_severity`` (None when the row could not be
        judged at all), ``risk_level`` (None for "cannot judge" verdicts),
        ``verdict``, ``verdict_basis``, ``capped`` and ``evidence_stats``
        (``total``, ``found``, ``found_adequate``, ``inadequate``, ``outdated``,
        ``missing``, ``unassessed``).

    Raises:
        ValueError: If ``audit_impact`` is invalid and the rule path is reached.
    """
    items = list(evidence_items or [])
    total = len(items)

    found = 0
    inadequate = 0
    outdated = 0
    unassessed = 0
    failed = 0
    for item in items:
        is_found = bool(_ev_get(item, "found", False))
        status = _ev_get(item, "analysis_status")
        if is_found:
            found += 1
            if _ev_get(item, "is_inadequate", False):
                inadequate += 1
            if _ev_get(item, "is_outdated", False):
                outdated += 1
        elif status in EvidenceStatus.UNASSESSED:
            unassessed += 1
            if status == EvidenceStatus.ANALYSIS_FAILED:
                failed += 1

    stats = {
        "total": total,
        "found": found,
        "found_adequate": found - inadequate,
        "inadequate": inadequate,
        "outdated": outdated,
        "missing": total - found,
        "unassessed": unassessed,
    }

    def _result(verdict, basis, gap_severity=None, risk_level=None, capped=False):
        return {
            "gap_severity": gap_severity,
            "risk_level": risk_level,
            "verdict": verdict,
            "verdict_basis": basis,
            "capped": capped,
            "evidence_stats": stats,
        }

    # ── "Cannot judge" outcomes ─────────────────────────────────────────
    if doc_content_status == VerdictBasis.NO_CONTENT:
        return _result(Verdict.INSUFFICIENT_DATA, VerdictBasis.NO_CONTENT)

    if total == 0:
        return _result(Verdict.INSUFFICIENT_DATA, VerdictBasis.NO_EVIDENCE_ITEMS)

    if found == 0 and unassessed >= total:
        basis = VerdictBasis.ANALYSIS_FAILED if failed else VerdictBasis.NOT_ANALYZED
        return _result(Verdict.INSUFFICIENT_DATA, basis)

    if (
        found == 0
        and isinstance(applicability, dict)
        and applicability.get("applicable") is False
        and applicability.get("verified") is True
    ):
        return _result(Verdict.NOT_APPLICABLE, VerdictBasis.NOT_APPLICABLE)

    # ── Rule path ───────────────────────────────────────────────────────
    gap_severity = determine_gap_severity(
        expected_count=total,
        found_count=found,
        has_inadequate=inadequate > 0,
        has_outdated=outdated > 0,
    )
    risk_level = assess_risk(audit_impact, gap_severity)
    verdict = risk_to_verdict(risk_level)

    capped = False
    if found >= total and verdict == Verdict.NON_COMPLIANCE:
        # Defensive: every element was found, so the row is at most partial.
        risk_level = RiskLevel.IMPROVEMENT_PLAN
        verdict = Verdict.PARTIAL_COMPLIANCE
        capped = True

    if (
        verdict == Verdict.NON_COMPLIANCE
        and doc_content_status in VerdictBasis.DOCUMENT_UNRELIABLE
    ):
        # A blank form or a badly converted file cannot show evidence, so its
        # absence is not a finding.
        return _result(
            Verdict.INSUFFICIENT_DATA, doc_content_status, gap_severity=gap_severity
        )

    return _result(
        verdict,
        VerdictBasis.RULE_ENGINE,
        gap_severity=gap_severity,
        risk_level=risk_level,
        capped=capped,
    )


def assess_clause(
    audit_impact: str,
    expected_count: int,
    found_count: int,
    has_inadequate: bool = False,
    has_outdated: bool = False,
) -> dict:
    """Full assessment for a single clause — convenience function.

    Combines determine_gap_severity → assess_risk → risk_to_verdict
    into a single call.

    Args:
        audit_impact: From compliance_rules.py ("critical", "major", "minor")
        expected_count: Total expected evidence items
        found_count: Found evidence items
        has_inadequate: Any evidence flagged as inadequate
        has_outdated: Any evidence from outdated documents

    Returns:
        dict with keys: gap_severity, risk_level, verdict, risk_display, verdict_display
    """
    gap_severity = determine_gap_severity(
        expected_count, found_count, has_inadequate, has_outdated
    )
    risk_level = assess_risk(audit_impact, gap_severity)
    verdict = risk_to_verdict(risk_level)

    return {
        "gap_severity": gap_severity,
        "risk_level": risk_level,
        "verdict": verdict,
        "risk_display": RISK_LEVEL_DISPLAY.get(risk_level, {}),
        "verdict_display": VERDICT_DISPLAY.get(verdict, {}),
    }
