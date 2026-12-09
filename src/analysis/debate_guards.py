"""
AI-QMS — Phase 5 debate write-back guards (pure logic)
=======================================================

The cross-examination debate (``verifier.py``) lets the Analyzer and the
Verifier each propose a verdict every round.  Whether an agreed proposal may
replace the rule engine's verdict is decided HERE, by code — never by the
model.  Everything in this module is deterministic: no LLM, no I/O, no
global state, so every rule can be unit-tested in isolation.

Two building blocks:

1. **Document-number matching** — ``normalize_doc_number``,
   ``find_doc_numbers``, ``doc_number_in_text``, ``extract_doc_number``.
   A model saying "this is covered by QP-020" is only believed when the
   audited document itself cites that number.  People write the same number
   many ways (``QP-20``, ``QP-020``, ``qp 20``, ``ＱＰ－０２０``), so both
   sides are reduced to one canonical form before comparing, and matching is
   done on whole document-number tokens (``QP-2`` never matches inside
   ``QP-20``; ``QP-410`` never matches inside ``QP-410-01``).

2. **The write-back decision** — ``decide_debate_writeback`` runs the guard
   chain and reports the FIRST guard that fails, so the report can say
   exactly why an agreed proposal was not applied.

Document-number token grammar (applied after Unicode NFKC folding — which
turns full-width letters/digits/punctuation into ASCII — dash unification and
upper-casing)::

    token   := PREFIX JOIN NUMBER
    PREFIX  := ALPHA ( SEP ALPHA ){0,3}          ALPHA  := [A-Z]{1,8}
    JOIN    := SEP | one whitespace | nothing
    NUMBER  := DIGITS ( SEP DIGITS ){0,5}         DIGITS := [0-9]{1,6}
    SEP     := "-" | "_" | "/" | "."
    a token may not be preceded or followed directly by [A-Z0-9]

Canonical form: the letter and digit groups joined by "-", leading zeros
dropped in every digit group (``F-QP-001-02`` → ``F-QP-1-2``,
``WI-7.5-03`` → ``WI-7-5-3``, ``SOP-QA-012`` → ``SOP-QA-12``).

Shapes covered: ``QP-001``, ``QM-01``, ``QP-410-01``, ``WI-750-06``,
``FM-760-01``, ``SOP-QA-012``, ``WI-7.5-03``, ``F-QP-001-02``, ``QP001``,
``qp 20``, full-width forms.

Known limits (a number that is not recognised simply counts as "not cited",
i.e. the guard fails closed):
  * ids that start with a digit (``2023-001``), contain no letters, or carry
    letters glued after the digits (``QP-001A``, ``QP-001rev2``) are not
    recognised; a letter group after a separator is ignored
    (``QP-410-A`` → ``QP-410``);
  * whitespace is accepted only between the letter prefix and the first digit
    group (``QP 410 01`` is ``QP-410`` followed by an unrelated ``01``) and
    never between letter groups (so "THE QP-410" still yields ``QP-410``);
  * ``.`` and ``/`` inside the number are separators, so ``WI-7.5-03`` equals
    ``WI-7-5-03``, and ``QP-410/420`` reads as ``QP-410-420`` (a shorthand
    list of two documents is therefore not recognised);
  * ordinary words followed by numbers also form tokens ("Section 7.5" →
    ``SECTION-7-5``) — harmless, because only membership of one specific
    number is ever checked.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Iterable, Optional

from src.analysis.risk_matrix import Verdict

__all__ = [
    "normalize_doc_number",
    "find_doc_numbers",
    "doc_number_in_text",
    "extract_doc_number",
    "normalize_verdict",
    "verdict_rank",
    "decide_debate_writeback",
    "GATE_NOT_AGREED",
    "GATE_SAME_AS_RULE",
    "GATE_RULE_VERDICT_LOCKED",
    "GATE_INVALID_TARGET",
    "GATE_COVERED_BY_UNVERIFIED",
    "GATE_WRITEBACK_DISABLED",
    "GATE_PASSED",
    "SUGGESTION_GATES",
]


# ============================================================
# Document numbers
# ============================================================

# Dash look-alikes that NFKC leaves alone (hyphen, non-breaking hyphen,
# figure/en/em dash, horizontal bar, minus sign, small/full-width hyphen).
_DASH_TRANSLATION = str.maketrans(
    {c: "-" for c in "‐‑‒–—―−﹘﹣－ー"}
)

_SEP = r"[-_/.]"
_DOC_TOKEN_RE = re.compile(
    r"(?<![A-Z0-9])"
    r"(?P<prefix>[A-Z]{1,8}(?:" + _SEP + r"[A-Z]{1,8}){0,3})"
    r"(?:" + _SEP + r"|\s)?"
    r"(?P<number>[0-9]{1,6}(?:" + _SEP + r"[0-9]{1,6}){0,5})"
    r"(?![A-Z0-9])"
)
_GROUP_RE = re.compile(r"[A-Z]+|[0-9]+")


def _prepare(text: str) -> str:
    """NFKC-fold (full-width → ASCII), unify dashes, upper-case."""
    return unicodedata.normalize("NFKC", text).translate(_DASH_TRANSLATION).upper()


def _canonical(groups: Iterable[str]) -> str:
    out = []
    for g in groups:
        out.append(str(int(g)) if g.isdigit() else g)
    return "-".join(out)


def normalize_doc_number(s: Optional[str]) -> str:
    """Canonical form of a document number: ``XX-020`` / ``xx 20`` / ``ＸＸ－０２０`` → ``XX-20``.

    Upper-cases, treats ``-`` ``_`` space ``/`` ``.`` (and their full-width
    forms) as the same separator, splits letter/digit runs, and strips leading
    zeros inside every digit group.  Any other character is dropped.  Returns
    ``""`` for empty / non-string input.
    """
    if not isinstance(s, str) or not s.strip():
        return ""
    return _canonical(_GROUP_RE.findall(_prepare(s)))


def _iter_doc_numbers(text: str) -> list[str]:
    """Canonical document-number tokens in ``text``, in order of appearance."""
    if not isinstance(text, str) or not text:
        return []
    prepared = _prepare(text)
    found = []
    for m in _DOC_TOKEN_RE.finditer(prepared):
        found.append(_canonical(_GROUP_RE.findall(m.group(0))))
    return found


def find_doc_numbers(text: Optional[str]) -> set[str]:
    """All document-number tokens in ``text`` (canonical form)."""
    return set(_iter_doc_numbers(text or ""))


def extract_doc_number(s: Optional[str]) -> str:
    """The document number a free-text reference points to.

    ``"QP-410 設計管制程序"`` / ``"QP-410_v2.0.md"`` → ``"QP-410"``.  Uses the
    first recognised token; falls back to ``normalize_doc_number(s)`` when the
    string contains no token at all.
    """
    tokens = _iter_doc_numbers(s or "")
    if tokens:
        return tokens[0]
    return normalize_doc_number(s)


def doc_number_in_text(doc_no: Optional[str], text: Optional[str]) -> bool:
    """True when ``doc_no`` occurs in ``text`` as a whole document-number token.

    ``doc_number_in_text("QP-20", "依 QP-020 辦理")`` → True;
    ``doc_number_in_text("QP-2", "QP-20")`` → False;
    ``doc_number_in_text("QP-20", "QP-201")`` → False.
    """
    target = extract_doc_number(doc_no)
    if not target or not text:
        return False
    return target in find_doc_numbers(text)


# ============================================================
# Verdicts
# ============================================================

# Defensive mapping of model output → canonical verdict.  Keys are compared
# after NFKC, lower-casing, trimming punctuation/emoji at both ends and
# collapsing spaces/hyphens to "_".
_VERDICT_ALIASES: dict[str, str] = {}
for _canon_v, _aliases in {
    Verdict.FULL_COMPLIANCE: (
        "full_compliance", "full", "fully_compliant", "full_compliant",
        "compliant",
        "完全符合", "符合", "完全符合要求", "完全準拠", "準拠", "適合", "完全適合",
    ),
    Verdict.PARTIAL_COMPLIANCE: (
        "partial_compliance", "partial", "partially_compliant",
        "partial_compliant", "partly_compliant",
        "部分符合", "部份符合", "部分準拠", "部分適合", "一部適合", "一部準拠",
    ),
    Verdict.NON_COMPLIANCE: (
        "non_compliance", "non_compliant", "noncompliance", "noncompliant",
        "not_compliant", "non", "nonconformity", "non_conformity",
        "未符合", "不符合", "不適合", "未準拠", "不準拠", "非準拠", "未適合",
    ),
}.items():
    for _a in _aliases:
        _VERDICT_ALIASES[_a] = _canon_v


def normalize_verdict(value: object) -> Optional[str]:
    """Map a model's verdict label onto ``Verdict.ASSESSED`` (or ``None``).

    Accepts the canonical codes in any case/spacing ("Partial Compliance",
    "non-compliance"), short forms ("partial", "compliant", "non-compliant")
    and the zh/ja labels (完全符合 / 部分符合 / 未符合 / 不符合 / 完全準拠 /
    部分準拠 / 不適合 …).  Anything else — including "not applicable" and
    "insufficient data", which the debate may not propose — returns ``None``.
    """
    if not isinstance(value, str):
        return None
    s = unicodedata.normalize("NFKC", value).strip().lower()
    s = re.sub(r"^[^\w]+|[^\w]+$", "", s)  # emoji / quotes / brackets at the ends
    s = re.sub(r"[\s\-]+", "_", s)
    return _VERDICT_ALIASES.get(s)


# Higher = more favourable to the audited organisation.
_VERDICT_RANK = {
    Verdict.NON_COMPLIANCE: 0,
    Verdict.PARTIAL_COMPLIANCE: 1,
    Verdict.FULL_COMPLIANCE: 2,
}


def verdict_rank(verdict: Optional[str]) -> Optional[int]:
    """0 = non, 1 = partial, 2 = full; ``None`` for anything else."""
    return _VERDICT_RANK.get(verdict or "")


def _canonical_verdict(value: object) -> Optional[str]:
    """Keep any known verdict code as is (so gate 4 can see an agreed
    "not_applicable"), otherwise fall back to ``normalize_verdict``."""
    if isinstance(value, str) and value in Verdict.ALL:
        return value
    return normalize_verdict(value)


# ============================================================
# Write-back decision
# ============================================================

GATE_NOT_AGREED = "not_agreed"
GATE_SAME_AS_RULE = "same_as_rule"
GATE_RULE_VERDICT_LOCKED = "rule_verdict_locked"
GATE_INVALID_TARGET = "invalid_target"
GATE_COVERED_BY_UNVERIFIED = "covered_by_unverified"
GATE_WRITEBACK_DISABLED = "writeback_disabled"
GATE_PASSED = "passed"

# Gates at which both sides DID agree on a verdict different from the current
# one, but it was not applied: the suggestion goes to a human (flagged_for_ra).
SUGGESTION_GATES = (
    GATE_RULE_VERDICT_LOCKED,
    GATE_INVALID_TARGET,
    GATE_COVERED_BY_UNVERIFIED,
    GATE_WRITEBACK_DISABLED,
)


def _clean_doc_refs(covered_by_documents: object) -> list[str]:
    if isinstance(covered_by_documents, str):
        covered_by_documents = [covered_by_documents]
    if not isinstance(covered_by_documents, (list, tuple, set)):
        return []
    refs: list[str] = []
    for ref in covered_by_documents:
        if not isinstance(ref, str):
            continue
        ref = ref.strip()
        if ref and ref not in refs:
            refs.append(ref)
    return refs


def decide_debate_writeback(
    *,
    rule_verdict: Optional[str],
    analyzer_verdict: Optional[str],
    verifier_verdict: Optional[str],
    verifier_agreed: bool,
    covered_by_documents: Optional[Iterable[str]],
    audited_doc_text: Optional[str],
    audited_doc_id: str = "",
    enabled: bool,
) -> dict:
    """Decide whether an agreed debate proposal may replace the current verdict.

    Guards, in order — ``gate`` names the FIRST one that fails, or "passed":

      1. ``not_agreed``          the last round is not an agreement: the
                                 Verifier did not say "agree", or the two
                                 proposals differ / are missing;
      2. ``same_as_rule``        the proposal equals the current verdict;
      3. ``rule_verdict_locked`` the current verdict is "insufficient data" /
                                 "not applicable" (``Verdict.UNASSESSED``) — or
                                 unknown/None (fail closed): the debate can
                                 never change it;
      4. ``invalid_target``      the proposal is not full/partial/non;
      5. ``covered_by_unverified`` the proposal is MORE favourable than the
                                 current verdict and relies on other documents,
                                 at least one of which the audited document
                                 does not cite by number (text missing → every
                                 reference is unverified).  Downgrades are not
                                 checked: they never rest on "it is covered
                                 elsewhere";
      6. ``writeback_disabled``  everything passed but write-back is off
                                 (``DEBATE_VERDICT_WRITEBACK``, default).

    Args:
        rule_verdict: the row's verdict before the debate.
        analyzer_verdict / verifier_verdict: last-round proposals (normalised
            here as well, so raw labels are accepted).
        verifier_agreed: the Verifier's last ``agreement_level == "agree"``.
        covered_by_documents: document numbers the argument relies on.
        audited_doc_text: full text of the audited document (``None`` when it
            could not be loaded).
        audited_doc_id: the audited document's own number — references to it
            are dropped before the check.
        enabled: write-back switch.

    Returns:
        ``{"agreed": bool, "proposed": str|None, "apply": bool, "gate": str,
        "unverified_documents": [str, ...]}`` — ``proposed`` is the agreed
        verdict (``None`` when there is no agreement).
    """
    a = _canonical_verdict(analyzer_verdict)
    v = _canonical_verdict(verifier_verdict)
    agreed = bool(verifier_agreed) and a is not None and a == v
    proposed = a if agreed else None

    def _result(gate: str, unverified: Optional[list[str]] = None) -> dict:
        return {
            "agreed": agreed,
            "proposed": proposed,
            "apply": gate == GATE_PASSED,
            "gate": gate,
            "unverified_documents": list(unverified or []),
        }

    if not agreed:
        return _result(GATE_NOT_AGREED)
    if proposed == rule_verdict:
        return _result(GATE_SAME_AS_RULE)
    if rule_verdict in Verdict.UNASSESSED or rule_verdict not in Verdict.ASSESSED:
        return _result(GATE_RULE_VERDICT_LOCKED)
    if proposed not in Verdict.ASSESSED:
        return _result(GATE_INVALID_TARGET)

    if verdict_rank(proposed) > verdict_rank(rule_verdict):
        own = extract_doc_number(audited_doc_id) if audited_doc_id else ""
        refs = [
            r for r in _clean_doc_refs(covered_by_documents)
            if not (own and extract_doc_number(r) == own)
        ]
        if refs:
            cited = find_doc_numbers(audited_doc_text) if audited_doc_text else set()
            unverified = [
                r for r in refs
                if not extract_doc_number(r) or extract_doc_number(r) not in cited
            ]
            if unverified:
                return _result(GATE_COVERED_BY_UNVERIFIED, unverified)

    if not enabled:
        return _result(GATE_WRITEBACK_DISABLED)
    return _result(GATE_PASSED)
