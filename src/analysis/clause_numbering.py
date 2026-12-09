"""
AI-QMS — ISO 13485:2016 clause numbering
=========================================

Single source of truth for *which clause numbers exist* in ISO 13485:2016 and
for translating the clause ids used by the pre-2026-12 checklist.

Background
----------
The original checklist mixed ISO 13485:**2003** numbering with 2016 content and
added a few sub-items that do not exist in the standard:

* 4.2.3 / 4.2.4 / 4.2.5 were rotated (the 2016 edition inserted
  "4.2.3 Medical device file" in front of document and record control);
* 7.3.1 … 7.3.9 were shifted by one (2016 inserted "7.3.1 General");
* 8.3 / 8.3.1 / 8.3.2 / 8.3.3 were shifted and "concession" had its own entry
  (in the standard it is part of 8.3.2);
* 7.5.9 / 7.5.9.1 / 7.5.9.2 were shifted and "UDI" had its own entry
  (in the standard UDI belongs to 7.5.8 Identification);
* 8.2.4.1 / 8.2.4.2 are not clauses of the standard (8.2.4 has no sub-clauses).

``LEGACY_CLAUSE_ID_MAP`` records, for every old id whose meaning moved, the
2016 clause that now carries that requirement.  It is keyed by the OLD
checklist *title* semantics (that is what the stored regulation profiles and
historical runs were written against).

Old runs stored under ``data/analysis_pipeline`` keep their original ids and
titles — they are historical records and are not rewritten.  Use
``migrate_legacy_clause_id()`` when old data has to be lined up with the
current checklist.
"""

from __future__ import annotations

from typing import Iterable, Optional

__all__ = [
    "CHECKLIST_NUMBERING_VERSION",
    "ISO_13485_2016_CLAUSES",
    "LEGACY_CLAUSE_ID_MAP",
    "LEGACY_MERGED_INTO",
    "CLAUSES_NEW_IN_2016_NUMBERING",
    "LEGACY_ONLY_CLAUSE_IDS",
    "clause_sort_key",
    "is_iso_13485_2016_clause",
    "migrate_legacy_clause_id",
    "migrate_legacy_clause_ids",
    "legacy_ids_for",
    "uses_legacy_numbering",
    "checklist_key_for",
]

# Bump when the checklist's clause ids change meaning.  Everything that stores
# clause ids is stamped with this value — pipeline runs
# (``PipelineState.checklist_numbering`` and ``run_metadata``), their rows
# (``RowState.checklist_numbering``), debate records and regulation profiles —
# so stored data can be told apart from data written with the legacy ids.
CHECKLIST_NUMBERING_VERSION = "ISO13485:2016-r2026.12"

# Every auditable (leaf) clause of ISO 13485:2016, in the order of the
# standard, with its official title.  67 clauses.
ISO_13485_2016_CLAUSES: dict[str, str] = {
    # 4 Quality management system
    "4.1": "General requirements",
    "4.2.1": "Documentation requirements — General",
    "4.2.2": "Quality manual",
    "4.2.3": "Medical device file",
    "4.2.4": "Control of documents",
    "4.2.5": "Control of records",
    # 5 Management responsibility
    "5.1": "Management commitment",
    "5.2": "Customer focus",
    "5.3": "Quality policy",
    "5.4.1": "Quality objectives",
    "5.4.2": "Quality management system planning",
    "5.5.1": "Responsibility and authority",
    "5.5.2": "Management representative",
    "5.5.3": "Internal communication",
    "5.6.1": "Management review — General",
    "5.6.2": "Review input",
    "5.6.3": "Review output",
    # 6 Resource management
    "6.1": "Provision of resources",
    "6.2": "Human resources",
    "6.3": "Infrastructure",
    "6.4.1": "Work environment",
    "6.4.2": "Contamination control",
    # 7 Product realization
    "7.1": "Planning of product realization",
    "7.2.1": "Determination of requirements related to product",
    "7.2.2": "Review of requirements related to product",
    "7.2.3": "Communication",
    "7.3.1": "Design and development — General",
    "7.3.2": "Design and development planning",
    "7.3.3": "Design and development inputs",
    "7.3.4": "Design and development outputs",
    "7.3.5": "Design and development review",
    "7.3.6": "Design and development verification",
    "7.3.7": "Design and development validation",
    "7.3.8": "Design and development transfer",
    "7.3.9": "Control of design and development changes",
    "7.3.10": "Design and development files",
    "7.4.1": "Purchasing process",
    "7.4.2": "Purchasing information",
    "7.4.3": "Verification of purchased product",
    "7.5.1": "Control of production and service provision",
    "7.5.2": "Cleanliness of product",
    "7.5.3": "Installation activities",
    "7.5.4": "Servicing activities",
    "7.5.5": "Particular requirements for sterile medical devices",
    "7.5.6": "Validation of processes for production and service provision",
    "7.5.7": "Particular requirements for validation of processes for sterilization and sterile barrier systems",
    "7.5.8": "Identification",
    "7.5.9.1": "Traceability — General",
    "7.5.9.2": "Traceability — Particular requirements for implantable medical devices",
    "7.5.10": "Customer property",
    "7.5.11": "Preservation of product",
    "7.6": "Control of monitoring and measuring equipment",
    # 8 Measurement, analysis and improvement
    "8.1": "Measurement, analysis and improvement — General",
    "8.2.1": "Feedback",
    "8.2.2": "Complaint handling",
    "8.2.3": "Reporting to regulatory authorities",
    "8.2.4": "Internal audit",
    "8.2.5": "Monitoring and measurement of processes",
    "8.2.6": "Monitoring and measurement of product",
    "8.3.1": "Control of nonconforming product — General",
    "8.3.2": "Actions in response to nonconforming product detected before delivery",
    "8.3.3": "Actions in response to nonconforming product detected after delivery",
    "8.3.4": "Rework",
    "8.4": "Analysis of data",
    "8.5.1": "Improvement — General",
    "8.5.2": "Corrective action",
    "8.5.3": "Preventive action",
}

# Legacy checklist id → ISO 13485:2016 clause that carries the same requirement.
# Ids that did not move are not listed.  The comment gives the OLD title.
LEGACY_CLAUSE_ID_MAP: dict[str, str] = {
    # 4.2.x — rotated
    "4.2.3": "4.2.4",  # Document Control
    "4.2.4": "4.2.5",  # Record Control
    "4.2.5": "4.2.3",  # Medical Device File
    # 7.3.x — shifted by one (2016 inserted 7.3.1 General)
    "7.3.1": "7.3.2",  # Design and Development Planning
    "7.3.2": "7.3.3",  # Design and Development Inputs
    "7.3.3": "7.3.4",  # Design and Development Outputs
    "7.3.4": "7.3.5",  # Design and Development Review
    "7.3.5": "7.3.6",  # Design and Development Verification
    "7.3.6": "7.3.7",  # Design and Development Validation
    "7.3.7": "7.3.8",  # Design and Development Transfer
    "7.3.8": "7.3.9",  # Design and Development Changes Control
    "7.3.9": "7.3.10",  # Design History File (設計與開發檔案)
    # "7.3.10" (Design and Development Documentation) keeps its number: it is
    # folded into 7.3.10 "Design and development files" together with old 7.3.9.
    # 7.5.9.x — shifted; UDI belongs to 7.5.8 Identification
    "7.5.9": "7.5.9.1",  # Traceability — General
    "7.5.9.1": "7.5.9.2",  # Traceability — Implantable Medical Devices
    "7.5.9.2": "7.5.8",  # Traceability — UDI
    # 8.2.4.x — not clauses of the standard
    "8.2.4.1": "8.2.4",  # Internal Audit — Audit Criteria
    "8.2.4.2": "8.2.4",  # Internal Audit — Corrective Actions
    # 8.3.x — shifted; concession is part of 8.3.2
    "8.3": "8.3.1",  # Control of Nonconforming Products — General
    "8.3.1": "8.3.2",  # Control of Nonconforming Products — Before Delivery
    "8.3.2": "8.3.3",  # Control of Nonconforming Products — After Delivery
    "8.3.3": "8.3.2",  # Control of Nonconforming Products — Concession
}

# New clause id → the legacy ids folded into it, PRIMARY FIRST.  The primary is
# the legacy entry whose requirement is the heart of the 2016 clause; the others
# are secondary material merged into it.  Only many-to-one cases are listed.
LEGACY_MERGED_INTO: dict[str, tuple[str, ...]] = {
    "7.3.10": ("7.3.9", "7.3.10"),
    "7.5.8": ("7.5.8", "7.5.9.2"),
    "8.2.4": ("8.2.4", "8.2.4.1", "8.2.4.2"),
    "8.3.2": ("8.3.1", "8.3.3"),
}

# 2016 clauses that had no entry at all in the legacy checklist.
CLAUSES_NEW_IN_2016_NUMBERING: tuple[str, ...] = ("7.3.1",)

# Legacy ids that are NOT clause numbers of ISO 13485:2016.  Seeing one of them
# proves the data was written with the legacy numbering.
LEGACY_ONLY_CLAUSE_IDS: frozenset[str] = frozenset({"7.5.9", "8.2.4.1", "8.2.4.2", "8.3"})


def clause_sort_key(clause_id: str) -> tuple:
    """Numeric sort key so that "7.3.10" sorts after "7.3.9" (not after "7.3.1")."""
    parts = []
    for part in str(clause_id).split("."):
        parts.append((0, int(part), "") if part.isdigit() else (1, 0, part))
    return tuple(parts)


def is_iso_13485_2016_clause(clause_id: Optional[str]) -> bool:
    """True when ``clause_id`` is an auditable clause number of ISO 13485:2016."""
    return bool(clause_id) and str(clause_id).strip() in ISO_13485_2016_CLAUSES


def migrate_legacy_clause_id(clause_id: str) -> str:
    """Translate a clause id written with the legacy checklist numbering.

    Ids that did not move (and unknown ids) are returned unchanged.

    NOTE: this is only correct for data that really uses the legacy numbering.
    Applying it to current data would shift the ids a second time, so callers
    must know which numbering their data is in (see
    ``CHECKLIST_NUMBERING_VERSION``) — never call this "just in case".
    """
    key = str(clause_id).strip()
    return LEGACY_CLAUSE_ID_MAP.get(key, key)


def migrate_legacy_clause_ids(clause_ids: Iterable[str]) -> list[str]:
    """Translate a list of legacy ids; drops duplicates created by merges, keeps order."""
    seen: set[str] = set()
    result: list[str] = []
    for cid in clause_ids:
        new_id = migrate_legacy_clause_id(cid)
        if new_id not in seen:
            seen.add(new_id)
            result.append(new_id)
    return result


def uses_legacy_numbering(numbering: Optional[str]) -> bool:
    """True when stored data carries no numbering stamp, i.e. it predates the renumbering.

    ``numbering`` is the stamp stored next to the clause ids (a run, a row, a
    debate record, a regulation profile).  Any non-empty stamp means the ids
    are ISO 13485:2016 numbers.
    """
    return not (isinstance(numbering, str) and numbering.strip())


def checklist_key_for(clause_id: Optional[str], numbering: Optional[str] = None) -> str:
    """Key under which a STORED clause id is found in the current checklist.

    Stored history is never rewritten, so a row of an old run still says e.g.
    "4.2.3" for document control.  Looking that id up in today's checklist
    would return "Medical device file" — the right number, the wrong
    requirement.  Every lookup that joins stored data with the checklist goes
    through this function::

        info = ISO_13485_CHECKLIST.get(checklist_key_for(row.clause_id, row.checklist_numbering), {})

    Data stamped with a numbering version is returned unchanged.
    """
    key = str(clause_id or "").strip()
    if uses_legacy_numbering(numbering):
        return migrate_legacy_clause_id(key)
    return key


def legacy_ids_for(clause_id: str) -> tuple[str, ...]:
    """Legacy ids whose content now lives under ``clause_id`` (primary first).

    Returns an empty tuple for a clause that is new in the 2016 numbering.
    """
    key = str(clause_id).strip()
    if key in LEGACY_MERGED_INTO:
        return LEGACY_MERGED_INTO[key]
    if key in CLAUSES_NEW_IN_2016_NUMBERING:
        return ()
    sources = tuple(old for old, new in LEGACY_CLAUSE_ID_MAP.items() if new == key)
    if sources:
        return sources
    # Unchanged clause: it is its own legacy id (unless the id itself was
    # reassigned to another requirement, which the branches above cover).
    return (key,) if key in ISO_13485_2016_CLAUSES else ()
