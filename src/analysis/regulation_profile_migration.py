"""
AI-QMS — migrate stored regulation profiles to the ISO 13485:2016 numbering
===========================================================================

Regulation profile JSON files (``src/regulations/*.json``,
``data/regulations/*.json``) map every checklist clause to how a country's
regulation covers it (``iso_mapped``).  Until 2026-12 they were keyed by the
legacy checklist ids, whose meaning follows the legacy checklist *titles*
(``iso_mapped["4.2.3"]`` = document control, ``["7.5.9.2"]`` = UDI, …).  After
the renumbering the same id means a different ISO 13485:2016 clause, so the
stored mappings must be moved — otherwise a regulation's document-control
finding would be shown against 4.2.3 "Medical device file".

Contract (see ``src/analysis/clause_numbering.py``):

* A profile WITHOUT ``data["checklist_numbering"]`` is in the legacy numbering.
* :func:`migrate_profile_dict` is pure (deep copy, input never mutated),
  idempotent (a stamped profile comes back unchanged with ``changed=False``)
  and stamps its result with ``CHECKLIST_NUMBERING_VERSION``.
* Writers must stamp what they write, otherwise the next load would migrate
  the data a second time.

Merge policy (legacy ids folded into one 2016 clause, ``LEGACY_MERGED_INTO``):

* The merged entry keeps the strongest ``status`` — the ranking used by the
  consumers (``src/utils/crossref_export._STATUS_PRIORITY``):
  ``exceeds`` > ``full`` > ``partial`` > any other non-empty value >
  ``na`` > ``not_analyzed``.  ``na`` ("analysed, the regulation does not
  address it") is a real finding and outranks ``not_analyzed`` (no finding).
* Its main text (rationale, original text, method …) comes from the entry that
  supplied that status; on a tie the primary (first in ``LEGACY_MERGED_INTO``)
  wins.  ``confidence`` is the highest confidence among the entries that have
  the chosen status.
* Nothing is dropped: distinct ``regulation_ref`` values are concatenated, the
  other entries' rationale / notes / quotes are appended with a label naming
  their legacy clause and status, ``within_clause_deltas`` are united, and
  ``merged_from`` keeps every source's id, status, confidence and reference.
* Provenance: every moved or merged entry records ``legacy_iso_clause`` (the
  old id, or the list of old ids for a merge) and a bilingual line in
  ``notes``.  Free text is never rewritten — an LLM rationale such as "aligns
  with clause 8.3.1" keeps citing the legacy number, and "Article 7.3.1" of a
  regulation must not be touched; the provenance tells the reader which
  numbering the text used.
"""

from __future__ import annotations

import copy
import json
from typing import Any, Optional

from src.analysis.clause_numbering import (
    CHECKLIST_NUMBERING_VERSION,
    CLAUSES_NEW_IN_2016_NUMBERING,
    ISO_13485_2016_CLAUSES,
    LEGACY_MERGED_INTO,
    clause_sort_key,
    migrate_legacy_clause_id,
    migrate_legacy_clause_ids,
)

__all__ = [
    "PROFILE_NUMBERING_KEY",
    "LEGACY_CLAUSE_TITLES",
    "profile_uses_legacy_numbering",
    "migrate_profile_dict",
    "validate_profile_dict",
]

PROFILE_NUMBERING_KEY = "checklist_numbering"

# Titles of the legacy checklist entries whose id moved or was merged (taken
# from the pre-2026-12 ``ISO_13485_CHECKLIST``).  The legacy checklist no
# longer exists after the renumbering, so provenance labels need them here.
LEGACY_CLAUSE_TITLES: dict[str, tuple[str, str]] = {
    "4.2.3": ("Document Control", "文件管制"),
    "4.2.4": ("Record Control", "紀錄管制"),
    "4.2.5": ("Medical Device File", "醫療器材檔案"),
    "7.3.1": ("Design and Development Planning", "設計與開發規劃"),
    "7.3.2": ("Design and Development Inputs", "設計與開發輸入"),
    "7.3.3": ("Design and Development Outputs", "設計與開發輸出"),
    "7.3.4": ("Design and Development Review", "設計與開發審查"),
    "7.3.5": ("Design and Development Verification", "設計與開發驗證"),
    "7.3.6": ("Design and Development Validation", "設計與開發確認"),
    "7.3.7": ("Design and Development Transfer", "設計與開發轉移"),
    "7.3.8": ("Design and Development Changes Control", "設計與開發變更管制"),
    "7.3.9": ("Design History File", "設計與開發檔案"),
    "7.3.10": ("Design and Development Documentation", "設計與開發文件"),
    "7.5.8": ("Identification", "識別"),
    "7.5.9": ("Traceability — General", "追溯性 — 一般"),
    "7.5.9.1": ("Traceability — Implantable Medical Devices", "追溯性 — 植入式醫療器材"),
    "7.5.9.2": ("Traceability — UDI", "追溯性 — UDI"),
    "8.2.4": ("Internal Audit", "內部稽核"),
    "8.2.4.1": ("Internal Audit — Audit Criteria", "內部稽核 — 稽核準則"),
    "8.2.4.2": ("Internal Audit — Corrective Actions", "內部稽核 — 矯正措施"),
    "8.3": ("Control of Nonconforming Products — General", "不合格品管制 — 一般"),
    "8.3.1": ("Control of Nonconforming Products — Before Delivery", "不合格品管制 — 交付前"),
    "8.3.2": ("Control of Nonconforming Products — After Delivery", "不合格品管制 — 交付後"),
    "8.3.3": ("Control of Nonconforming Products — Concession", "不合格品管制 — 讓步"),
}

# ``MappingStatus`` values (compliance_rules.py).  Kept as plain strings because
# compliance_rules imports this module to migrate the files it loads.
_STATUS_NOT_ANALYZED = "not_analyzed"
_STATUS_RANK: dict[str, int] = {
    "exceeds": 5,  # covers the clause AND imposes stricter requirements
    "full": 4,
    "partial": 3,
    "na": 1,  # analysed: the regulation does not address the clause
    "not_applicable": 1,
    _STATUS_NOT_ANALYZED: 0,  # analysis failed / never ran: no finding at all
    "not_mapped": 0,
}
_UNKNOWN_STATUS_RANK = 2  # an unrecognised non-empty value still claims coverage
_EMPTY_STATUS_RANK = -1

# Placeholder values the LLM writes into text fields when it has nothing to say.
_BLANK_TEXT = frozenset({"", "n/a", "na", "none", "null", "-", "—", "not applicable"})

# Chinese titles of the clauses in CLAUSES_NEW_IN_2016_NUMBERING (the 2016
# table in clause_numbering.py is English only).
_NEW_CLAUSE_TITLES_ZH: dict[str, str] = {"7.3.1": "設計與開發 — 一般"}

_RENUMBER_TAG_EN = "[ISO 13485:2016 renumbering 2026-12]"
_RENUMBER_TAG_ZH = "[2026-12 ISO 13485:2016 條款重新編號]"


def _legacy_label_en(old_id: str) -> str:
    title = LEGACY_CLAUSE_TITLES.get(old_id)
    return f"{old_id} ({title[0]})" if title else old_id


def _legacy_label_zh(old_id: str) -> str:
    title = LEGACY_CLAUSE_TITLES.get(old_id)
    return f"{old_id}（{title[1]}）" if title else old_id


def _status_of(entry: dict) -> str:
    return str(entry.get("status") or "").strip().lower()


def _status_rank(entry: dict) -> int:
    status = _status_of(entry)
    if not status:
        return _EMPTY_STATUS_RANK
    return _STATUS_RANK.get(status, _UNKNOWN_STATUS_RANK)


def _is_blank(value: Any) -> bool:
    return value is None or str(value).strip().lower() in _BLANK_TEXT


def _as_float(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _append_text(base: Any, addition: Any, label: str) -> Any:
    """Append ``addition`` to ``base`` under ``label`` unless it adds nothing."""
    if _is_blank(addition):
        return base
    add = str(addition).strip()
    if not _is_blank(base) and add in str(base):
        return base
    block = f"[{label}] {add}"
    if _is_blank(base):
        return block
    return f"{str(base).rstrip()}\n\n{block}"


def _append_line(base: Any, line: str) -> str:
    text = "" if base is None else str(base)
    if line in text:
        return text
    return f"{text.rstrip()}\n{line}" if text.strip() else line


def _migrate_delta(delta: Any) -> Any:
    """Move a within-clause delta's ``iso_clause`` to the 2016 id.

    ``delta_id`` (e.g. "ANVISA-WITHIN-7.5.9.2-001") is an identifier used for
    de-duplication elsewhere and is deliberately left alone.
    """
    if not isinstance(delta, dict):
        return delta
    old = delta.get("iso_clause")
    if isinstance(old, str) and old.strip():
        new = migrate_legacy_clause_id(old)
        if new != old.strip():
            delta["iso_clause"] = new
            delta["legacy_iso_clause"] = old.strip()
    return delta


def _migrate_deltas_in(entry: dict) -> None:
    deltas = entry.get("within_clause_deltas")
    if isinstance(deltas, list):
        entry["within_clause_deltas"] = [_migrate_delta(d) for d in deltas]


def _delta_key(delta: Any) -> str:
    if isinstance(delta, dict) and delta.get("delta_id"):
        return f"id:{delta['delta_id']}"
    return "json:" + json.dumps(delta, sort_keys=True, ensure_ascii=False, default=str)


def _move_entry(old_id: str, new_id: str, entry: dict) -> dict:
    """1:1 move of a legacy entry to its 2016 id, with provenance."""
    entry["iso_clause"] = new_id
    _migrate_deltas_in(entry)
    entry["legacy_iso_clause"] = old_id
    entry["notes"] = _append_line(
        entry.get("notes"),
        f"{_RENUMBER_TAG_EN} Mapped against legacy checklist clause {_legacy_label_en(old_id)}; "
        f"a clause number cited in the text above may use that legacy numbering. / "
        f"{_RENUMBER_TAG_ZH} 本對應原依舊版檢核表條款 {_legacy_label_zh(old_id)} 分析，"
        f"上方說明引用的條款編號可能為舊編號。",
    )
    return entry


def _merge_entries(new_id: str, sources: list[tuple[str, dict]]) -> dict:
    """Merge several legacy entries (``sources`` primary first) into one."""
    best_rank = max(_status_rank(e) for _, e in sources)
    # Tie → the earliest source, i.e. the primary of LEGACY_MERGED_INTO.
    winner_id, winner = next((oid, e) for oid, e in sources if _status_rank(e) == best_rank)
    others = [(oid, e) for oid, e in sources if oid != winner_id]

    merged = copy.deepcopy(winner)
    merged["iso_clause"] = new_id

    # Keys only the secondary entries carry are kept as well.
    for _, entry in others:
        for key, value in entry.items():
            if key not in merged:
                merged[key] = copy.deepcopy(value)

    confidences = [
        c for c in (_as_float(e.get("confidence")) for _, e in sources if _status_rank(e) == best_rank)
        if c is not None
    ]
    if confidences:
        merged["confidence"] = max(confidences)

    refs: list[str] = []
    for _, entry in [(winner_id, winner)] + others:
        ref = entry.get("regulation_ref")
        if not _is_blank(ref) and str(ref).strip() not in refs:
            refs.append(str(ref).strip())
    if refs:
        merged["regulation_ref"] = "; ".join(refs)

    if _is_blank(merged.get("original_lang")):
        for _, entry in others:
            if not _is_blank(entry.get("original_lang")):
                merged["original_lang"] = entry["original_lang"]
                break

    for oid, entry in others:
        status = _status_of(entry) or "?"
        label_en = f"Merged from legacy clause {_legacy_label_en(oid)}, status {status}"
        label_zh = f"合併自舊版條款 {_legacy_label_zh(oid)}，狀態 {status}"
        merged["rationale_en"] = _append_text(merged.get("rationale_en"), entry.get("rationale_en"), label_en)
        merged["rationale_zh"] = _append_text(merged.get("rationale_zh"), entry.get("rationale_zh"), label_zh)
        for key in ("notes", "original_text", "english_translation", "semantic_note"):
            merged[key] = _append_text(merged.get(key), entry.get(key), label_en)

    deltas: list = []
    seen: set[str] = set()
    for _, entry in [(winner_id, winner)] + others:
        source_deltas = entry.get("within_clause_deltas")
        for delta in source_deltas if isinstance(source_deltas, list) else []:
            delta = _migrate_delta(copy.deepcopy(delta))
            key = _delta_key(delta)
            if key not in seen:
                seen.add(key)
                deltas.append(delta)
    if deltas or any("within_clause_deltas" in e for _, e in sources):
        merged["within_clause_deltas"] = deltas

    source_ids = [oid for oid, _ in sources]
    merged["legacy_iso_clause"] = source_ids
    merged["merged_from"] = [
        {
            "legacy_iso_clause": oid,
            "status": entry.get("status"),
            "confidence": entry.get("confidence"),
            "regulation_ref": entry.get("regulation_ref", ""),
            "method": entry.get("method", ""),
            "text_source": oid == winner_id,
        }
        for oid, entry in sources
    ]
    parts_en = " + ".join(
        f"{_legacy_label_en(oid)} [{_status_of(e) or '?'}]" for oid, e in sources
    )
    parts_zh = " + ".join(
        f"{_legacy_label_zh(oid)} [{_status_of(e) or '?'}]" for oid, e in sources
    )
    merged["notes"] = _append_line(
        merged.get("notes"),
        f"{_RENUMBER_TAG_EN} Merged from legacy checklist clauses {parts_en}; status and main text "
        f"from {winner_id}. Clause numbers cited in the text may use the legacy numbering. / "
        f"{_RENUMBER_TAG_ZH} 由舊版檢核表條款 {parts_zh} 合併；狀態與主要說明取自 {winner_id}，"
        f"說明中引用的條款編號可能為舊編號。",
    )
    return merged


def _not_analysed_entry(clause_id: str) -> dict:
    """Entry for a 2016 clause the legacy checklist did not have.

    Status is ``not_analyzed`` (``MappingStatus.NOT_ANALYZED``): consumers show
    it as "not analysed" instead of claiming the regulation does not cover the
    clause (``na`` would be a finding nobody made).  Nothing is copied from a
    neighbouring clause.
    """
    title = ISO_13485_2016_CLAUSES.get(clause_id, "")
    title_zh = _NEW_CLAUSE_TITLES_ZH.get(clause_id, title)
    return {
        "iso_clause": clause_id,
        "status": _STATUS_NOT_ANALYZED,
        "regulation_ref": "",
        "rationale_en": (
            f"Not analysed: ISO 13485:2016 clause {clause_id} ({title}) had no entry in the legacy "
            f"checklist and was added by the 2026-12 renumbering. Re-run the regulation analysis to map it."
        ),
        "rationale_zh": (
            f"未分析：ISO 13485:2016 條款 {clause_id}（{title_zh}）在舊版檢核表中沒有對應項目，"
            f"係 2026-12 條款重新編號時新增；請重新執行法規分析以取得對應。"
        ),
        "method": "llm_analysis",  # must be a valid MappingMethod for the loader
        "confidence": 0.0,
        "notes": (
            f"{_RENUMBER_TAG_EN} Added by the renumbering ({CHECKLIST_NUMBERING_VERSION}); needs re-analysis. / "
            f"{_RENUMBER_TAG_ZH} 重新編號時新增，需重新分析。"
        ),
        "original_text": "",
        "original_lang": "",
        "english_translation": "",
        "semantic_note": "",
        "within_clause_deltas": [],
        "added_by_renumbering": True,
    }


def profile_uses_legacy_numbering(data: Any) -> bool:
    """True when ``data`` is a profile dict not stamped with the current numbering.

    An unstamped profile is legacy by definition (every file written before
    2026-12).  Non-dict input is not a profile and returns False.
    """
    if not isinstance(data, dict):
        return False
    return data.get(PROFILE_NUMBERING_KEY) != CHECKLIST_NUMBERING_VERSION


def migrate_profile_dict(data: Any, *, stats: Optional[dict] = None) -> tuple[Any, bool]:
    """Return ``(migrated_copy, changed)`` for a regulation profile dict.

    Pure and idempotent: the input is never mutated; a profile already stamped
    with ``CHECKLIST_NUMBERING_VERSION`` (or a non-dict) is returned as-is with
    ``changed=False``.  The result is stamped.

    ``stats`` (optional) is filled with counts for reporting: ``renamed``,
    ``merged`` (merged 2016 entries), ``merged_sources``, ``added``,
    ``related_changed`` (unique requirements whose related clauses changed),
    ``deltas_moved``.

    Raises ValueError for a profile stamped with a different, unknown
    numbering version: the legacy map only applies to unstamped data.
    """
    counts = {"renamed": 0, "merged": 0, "merged_sources": 0, "added": 0,
              "related_changed": 0, "deltas_moved": 0}
    if stats is not None:
        stats.clear()
        stats.update(counts)
    if not profile_uses_legacy_numbering(data):
        return data, False
    stamp = data.get(PROFILE_NUMBERING_KEY)
    if stamp not in (None, ""):
        raise ValueError(
            f"Profile stamped with unknown checklist numbering {stamp!r} "
            f"(expected {CHECKLIST_NUMBERING_VERSION!r} or no stamp); refusing to migrate"
        )

    result = copy.deepcopy(data)

    iso_mapped = result.get("iso_mapped")
    if isinstance(iso_mapped, dict):
        # Group legacy entries by their 2016 id, keeping source order.
        groups: dict[str, list[tuple[str, Any]]] = {}
        for old_id, entry in iso_mapped.items():
            groups.setdefault(migrate_legacy_clause_id(old_id), []).append((str(old_id).strip(), entry))

        new_mapped: dict[str, Any] = {}
        for new_id, sources in groups.items():
            dict_sources = [(oid, e) for oid, e in sources if isinstance(e, dict)]
            if len(dict_sources) != len(sources):
                # Not a mapping entry: keep the first value untouched (validation reports it).
                new_mapped[new_id] = sources[0][1]
                continue
            if len(sources) == 1:
                old_id, entry = sources[0]
                if old_id == new_id:
                    _migrate_deltas_in(entry)
                    new_mapped[new_id] = entry
                else:
                    new_mapped[new_id] = _move_entry(old_id, new_id, entry)
                    counts["renamed"] += 1
                continue
            order = LEGACY_MERGED_INTO.get(new_id, ())
            sources.sort(key=lambda s: order.index(s[0]) if s[0] in order else len(order))
            new_mapped[new_id] = _merge_entries(new_id, sources)
            counts["merged"] += 1
            counts["merged_sources"] += len(sources)

        if new_mapped:
            for clause_id in CLAUSES_NEW_IN_2016_NUMBERING:
                if clause_id not in new_mapped:
                    new_mapped[clause_id] = _not_analysed_entry(clause_id)
                    counts["added"] += 1

        for entry in new_mapped.values():
            deltas = entry.get("within_clause_deltas") if isinstance(entry, dict) else None
            if isinstance(deltas, list):
                counts["deltas_moved"] += sum(
                    1 for d in deltas if isinstance(d, dict) and "legacy_iso_clause" in d
                )
        result["iso_mapped"] = {k: new_mapped[k] for k in sorted(new_mapped, key=clause_sort_key)}

    unique_reqs = result.get("unique_requirements")
    if isinstance(unique_reqs, list):
        for req in unique_reqs:
            if not isinstance(req, dict):
                continue
            related = req.get("related_iso_clauses")
            if not isinstance(related, list) or not all(isinstance(c, str) for c in related):
                continue
            migrated = migrate_legacy_clause_ids(related)
            if migrated != related:
                req["related_iso_clauses"] = migrated
                req["legacy_related_iso_clauses"] = list(related)
                counts["related_changed"] += 1

    result[PROFILE_NUMBERING_KEY] = CHECKLIST_NUMBERING_VERSION
    if stats is not None:
        stats.update(counts)
    return result, True


def validate_profile_dict(
    data: Any,
    *,
    require_all_clauses: bool = False,
    strict_related: bool = False,
) -> list[str]:
    """Problems that show a profile is not (correctly) in the 2016 numbering.

    Checks the stamp, that every ``iso_mapped`` key is an ISO 13485:2016
    clause, that ``iso_clause`` equals its key, and that within-clause deltas
    carry 2016 ids.  ``unique_requirements[*].related_iso_clauses`` are free
    LLM output that legitimately contains 2016 headings ("7.3", "8.3", "7.5.9"
    — the last two are also legacy-only checklist ids, so they prove nothing)
    and ids of other standards; by default only non-string entries are
    reported there, ``strict_related=True`` reports every id that is not a
    2016 leaf clause.  ``require_all_clauses=True`` also reports missing 2016
    clauses.
    """
    if not isinstance(data, dict):
        return ["profile is not a JSON object"]
    problems: list[str] = []
    stamp = data.get(PROFILE_NUMBERING_KEY)
    if stamp != CHECKLIST_NUMBERING_VERSION:
        problems.append(
            f"{PROFILE_NUMBERING_KEY} is {stamp!r}, expected {CHECKLIST_NUMBERING_VERSION!r}"
        )

    iso_mapped = data.get("iso_mapped")
    if not isinstance(iso_mapped, dict):
        problems.append("iso_mapped is missing or not an object")
    else:
        for key, entry in iso_mapped.items():
            if key not in ISO_13485_2016_CLAUSES:
                problems.append(f"iso_mapped key {key!r} is not an ISO 13485:2016 clause")
            if not isinstance(entry, dict):
                problems.append(f"iso_mapped[{key!r}] is not an object")
                continue
            if entry.get("iso_clause") != key:
                problems.append(f"iso_mapped[{key!r}].iso_clause is {entry.get('iso_clause')!r}")
            deltas = entry.get("within_clause_deltas")
            for delta in deltas if isinstance(deltas, list) else []:
                cid = delta.get("iso_clause") if isinstance(delta, dict) else None
                if cid and (not isinstance(cid, str) or cid not in ISO_13485_2016_CLAUSES):
                    problems.append(
                        f"iso_mapped[{key!r}] within-clause delta "
                        f"{delta.get('delta_id', '?')!r} has iso_clause {cid!r}"
                    )
        if require_all_clauses:
            missing = [c for c in ISO_13485_2016_CLAUSES if c not in iso_mapped]
            if missing:
                problems.append(f"iso_mapped lacks ISO 13485:2016 clauses {missing}")

    for idx, req in enumerate(data.get("unique_requirements") or []):
        if not isinstance(req, dict):
            continue
        related = req.get("related_iso_clauses")
        for cid in related if isinstance(related, list) else []:
            if not isinstance(cid, str) or (strict_related and cid not in ISO_13485_2016_CLAUSES):
                problems.append(
                    f"unique_requirements[{idx}] ({req.get('req_id', '?')}) "
                    f"related_iso_clauses contains {cid!r}"
                )
    return problems
