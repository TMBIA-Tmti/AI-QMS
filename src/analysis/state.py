"""
AI-QMS — Pipeline State Management
===================================

Defines the core data structures for the multi-step analysis pipeline:

- PhaseResult: Output of a single phase for a single row
- RowState: Tracks one {clause_id × doc_id} pair through all phases
- PipelineState: Top-level state for the entire pipeline run

All structures are JSON-serializable for persistence and crash recovery.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field, asdict
from enum import Enum
from pathlib import Path
from typing import Iterator, Optional

from src.analysis.clause_numbering import CHECKLIST_NUMBERING_VERSION

# Guards read-modify-write cycles on ``PipelineState.llm_budget`` (see
# ``PipelineState.edit_budget``).  Module-level because a lock cannot be a
# dataclass field of a state that is serialised with asdict().  Re-entrant only
# so that an accidental nested edit cannot deadlock — do not nest edits on
# purpose: the outer block writes last and would overwrite the inner change.
_BUDGET_LOCK = threading.RLock()


__all__ = [
    "Phase",
    "PhaseStatus",
    "ExecutionMode",
    "PauseReason",
    "PhaseResult",
    "EvidenceItem",
    "RowState",
    "PipelineState",
    "LLMBudget",
]


# ============================================================
# Enums
# ============================================================


class Phase(str, Enum):
    """Pipeline phases in execution order."""

    DATA_QUALITY = "phase_0"
    REFERENCE_MAPPING = "phase_0_5"
    GAP_SCAN = "phase_1"
    CHECKLIST_VERIFY = "phase_2"
    RISK_ASSESSMENT = "phase_3"
    REMEDIATION = "phase_4"
    VERIFICATION = "phase_5"
    SOURCE_CHECK = "phase_6"

    @property
    def display_name(self) -> str:
        _names = {
            "phase_0": "資料品質檢查",
            "phase_0_5": "法規參照對應",
            "phase_1": "差距掃描",
            "phase_2": "查核表驗證",
            "phase_3": "風險評估",
            "phase_4": "改善建議",
            "phase_5": "獨立驗證",
            "phase_6": "來源驗證",
        }
        return _names.get(self.value, self.value)

    @property
    def display_name_en(self) -> str:
        _names = {
            "phase_0": "Data Quality Gate",
            "phase_0_5": "Reference Mapping",
            "phase_1": "Gap Scan",
            "phase_2": "Checklist Verification",
            "phase_3": "Risk Assessment",
            "phase_4": "Remediation Suggestions",
            "phase_5": "Independent Verification",
            "phase_6": "Source Verification",
        }
        return _names.get(self.value, self.value)

    @property
    def uses_llm(self) -> bool:
        """Whether this phase requires an LLM call."""
        return self in (
            Phase.GAP_SCAN,
            Phase.CHECKLIST_VERIFY,
            Phase.REMEDIATION,
            Phase.VERIFICATION,
        )


# Ordered list for iteration
PHASE_ORDER: list[Phase] = [
    Phase.DATA_QUALITY,
    Phase.REFERENCE_MAPPING,
    Phase.GAP_SCAN,
    Phase.CHECKLIST_VERIFY,
    Phase.RISK_ASSESSMENT,
    Phase.REMEDIATION,
    Phase.VERIFICATION,
    Phase.SOURCE_CHECK,
]


class PhaseStatus(str, Enum):
    """Status of a phase for a specific row."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    SKIPPED = "skipped"  # e.g. Phase 4 skipped when no gaps
    FAILED = "failed"
    PAUSED = "paused"


class ExecutionMode(str, Enum):
    """Pipeline execution mode — switchable at any time."""

    STEP_BY_STEP = "step_by_step"  # 🔍 Manual: pause after each phase
    AUTO_RUN = "auto_run"  # 🚀 Auto: run all, pause on critical only
    RISK_ONLY = "risk_only"  # ⚡ Fast: Phase 0 + 0.5 + 1 + 3 only


class PauseReason(str, Enum):
    """Reasons for auto-pause in auto mode."""

    CRITICAL_GAP = "critical_gap"  # 🔴 Critical risk gap found
    EVIDENCE_CONFLICT = "evidence_conflict"  # Analyzer/Verifier disagree after 3 rounds
    LLM_BUDGET_EXCEEDED = "llm_budget_exceeded"  # Token budget hit
    USER_REQUESTED = "user_requested"  # Manual pause
    STEP_MODE_COMPLETE = "step_mode_complete"  # Step-by-step phase done
    ALL_EVIDENCE_MISSING = (
        "all_evidence_missing"  # Phase 1 found zero evidence across all rows
    )


# ============================================================
# Data structures
# ============================================================


@dataclass
class EvidenceItem:
    """One piece of evidence found (or not found) for an expected_evidence entry.

    Each expected_evidence item in compliance_rules.py produces one EvidenceItem.
    """

    evidence_name: str  # From compliance_rules expected_evidence list
    found: bool = False
    source_doc_id: Optional[str] = None  # Which QMS document
    source_section: Optional[str] = None  # Section heading in the document
    source_quote: Optional[str] = None  # Exact quoted text (for traceability)
    relevance_score: Optional[float] = None  # 0.0-1.0, from LLM structured output
    is_inadequate: bool = False  # Content exists but doesn't cover the requirement
    is_outdated: bool = False  # Document version is outdated
    llm_reasoning: Optional[str] = None  # LLM's explanation (for transparency)
    # None = the model actually assessed this item.  "not_analyzed" /
    # "analysis_failed" (risk_matrix.EvidenceStatus) mark filler items created
    # by code because the model never judged them — they are NOT "missing
    # evidence" and must not turn the row into "non-compliance".
    analysis_status: Optional[str] = None

    def to_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v is not None}

    @classmethod
    def from_dict(cls, data: dict) -> "EvidenceItem":
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


@dataclass
class PhaseResult:
    """Output of a single phase for a single row.

    Stored incrementally — each phase appends its result to the row.
    """

    phase: str  # Phase.value
    status: str = PhaseStatus.PENDING.value
    started_at: Optional[float] = None  # time.time()
    completed_at: Optional[float] = None
    error: Optional[str] = None

    # Phase-specific output (varies by phase)
    output: dict = field(default_factory=dict)

    # LLM usage tracking (only for LLM phases)
    llm_usage: Optional[dict] = (
        None  # {"prompt_tokens": int, "completion_tokens": int, "total_tokens": int}
    )
    llm_model: Optional[str] = None

    @property
    def duration_seconds(self) -> Optional[float]:
        if self.started_at and self.completed_at:
            return round(self.completed_at - self.started_at, 2)
        return None

    def to_dict(self) -> dict:
        d = asdict(self)
        d["duration_seconds"] = self.duration_seconds
        return d

    @classmethod
    def from_dict(cls, data: dict) -> "PhaseResult":
        # ``duration_seconds`` is a derived property, not a field — it is simply
        # filtered out below.  (It used to be pop()ed from ``data``, which
        # silently deleted it from the stored row every time a result was read.)
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


@dataclass
class RowState:
    """State for one comparison row: {clause_id × doc_id}.

    Each row goes through Phase 0→6 independently.
    Phase results are accumulated as the pipeline progresses.
    """

    # Identity
    row_id: str = field(default_factory=lambda: str(uuid.uuid4())[:8])
    clause_id: str = ""  # e.g. "4.2.3" — see ``checklist_numbering`` below
    standard: str = ""  # e.g. "ISO_13485"
    doc_id: str = ""  # e.g. "QP-001"
    doc_title: str = ""

    # Clause info (copied from compliance_rules for convenience)
    clause_title: str = ""
    audit_impact: str = ""  # "critical" | "major" | "minor"
    audit_question: str = ""
    question_source: str = "A"  # "A" = static pool, "B" = LLM-generated
    question_en: str = ""       # English version (always stored for i18n display)
    question_zh: str = ""       # Chinese version (always stored for i18n display)
    question_ja: str = ""       # Japanese version (always stored for i18n display)
    expected_evidence: list[str] = field(default_factory=list)

    # Current phase tracking
    current_phase: str = Phase.DATA_QUALITY.value
    overall_status: str = PhaseStatus.PENDING.value

    # Phase results (accumulated)
    phase_results: dict[str, dict] = field(default_factory=dict)
    # key = Phase.value, value = PhaseResult.to_dict()

    # Evidence items (populated in Phase 1, refined in Phase 2)
    evidence_items: list[dict] = field(default_factory=list)

    # Risk assessment results (populated in Phase 3)
    gap_severity: Optional[str] = None
    risk_level: Optional[str] = None
    verdict: Optional[str] = None
    # Why the row got its verdict (risk_matrix.VerdictBasis): "rule_engine",
    # "not_analyzed", "analysis_failed", "no_content", "conversion_loss",
    # "blank_template", "no_evidence_items", "not_applicable",
    # "debate_writeback".  Lets the report explain a "資料不足 / 不適用" verdict.
    verdict_basis: Optional[str] = None
    # The rule engine's own verdict.  Kept so the original is never lost when
    # the cross-examination write-back (opt-in) changes ``verdict``.
    rule_verdict: Optional[str] = None
    # Document-level content condition from the data-quality gate
    # ("no_content" | "conversion_loss" | "blank_template"); None = normal.
    doc_content_status: Optional[str] = None
    # Clause applicability reported by the gap scan:
    # {"applicable": bool, "reason": str, "quote": str, "verified": bool}.
    # Only a verified "not applicable" (the quoted exclusion statement was
    # located in the document text by code) can produce a "不適用" verdict.
    applicability: Optional[dict] = None

    # Cross-examination (Phase 5)
    verification_rounds: list[dict] = field(default_factory=list)
    # True  = the last round ended in agreement (the Verifier answered "agree"
    #         AND both sides proposed the same verdict);
    # False = no agreement after the last round, or the row was skipped
    #         because the LLM budget ran out;
    # None  = not debated (not yet, or the row needs no debate), or the debate
    #         itself failed (LLM error) — see ``debate_verdict["gate"]``.
    verification_agreed: Optional[bool] = None
    # True when a person has to look at the row: the two sides did not agree,
    # or they agreed on a verdict different from the current one that was NOT
    # written back (write-back disabled, a guard refused it, or it failed).
    # False when the agreed verdict equals the current one or was applied.
    flagged_for_ra: bool = False
    # Outcome of the debate's verdict proposals, set for every debated row:
    # {"analyzer": str, "verifier": str, "agreed": bool, "proposed": str,
    #  "applied": bool, "gate": str (a debate_guards.GATE_* code),
    #  "rule_verdict": str (the verdict before the debate),
    #  "unverified_documents": [...], "covered_by_documents": [...],
    #  "rounds": int}
    # plus "error" when gate == "debate_failed" and "apply_error" when the
    # write-back was refused.
    debate_verdict: Optional[dict] = None

    # Third-party QA audit of cross-examination (Phase 5 Step 2)
    # Populated after Analyzer/Verifier debate completes.
    # Contains per-clause assessment from an independent LLM auditor.
    qa_audit: Optional[dict] = None  # {score, question_quality, answer_accuracy, ...}

    # Remediation (Phase 4)
    remediation_suggestion: Optional[str] = None
    remediation_regulation_cite: Optional[str] = None

    # RA modifications (post-hoc)
    ra_override: Optional[dict] = None  # {verdict, reason, by, at}
    ra_notes: Optional[str] = None  # Permanent clause notes
    version_history: list[dict] = field(default_factory=list)

    # Timestamps
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    # Numbering scheme ``clause_id`` is written in.  A row created now gets the
    # current version; a row loaded from a file that has no such field was
    # written with the pre-2026-12 checklist ids (see ``from_dict``).  Lookups
    # that join a stored row with the checklist must go through
    # ``clause_numbering.checklist_key_for(clause_id, checklist_numbering)``.
    # (Declared last so positional construction of the older fields still works.)
    checklist_numbering: Optional[str] = field(
        default_factory=lambda: CHECKLIST_NUMBERING_VERSION
    )

    def set_phase_result(self, phase: Phase, result: PhaseResult) -> None:
        """Store a phase result. Call advance_to_next_phase() separately to move to the next phase."""
        self.phase_results[phase.value] = result.to_dict()
        self.updated_at = time.time()

    def get_phase_result(self, phase: Phase) -> Optional[PhaseResult]:
        """Retrieve a stored phase result."""
        data = self.phase_results.get(phase.value)
        if data is None:
            return None
        return PhaseResult.from_dict(data)

    def advance_to_next_phase(self) -> Optional[Phase]:
        """Move current_phase to the next in order. Returns the new phase or None if done."""
        try:
            current = Phase(self.current_phase)
            idx = PHASE_ORDER.index(current)
            if idx + 1 < len(PHASE_ORDER):
                next_phase = PHASE_ORDER[idx + 1]
                self.current_phase = next_phase.value
                self.updated_at = time.time()
                return next_phase
            else:
                self.overall_status = PhaseStatus.COMPLETED.value
                self.updated_at = time.time()
                return None
        except (ValueError, IndexError):
            return None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "RowState":
        kwargs = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        # No stamp in the stored row = it predates the renumbering.  Without
        # this the dataclass default would silently relabel old rows as current.
        kwargs.setdefault("checklist_numbering", None)
        return cls(**kwargs)


@dataclass
class LLMBudget:
    """Tracks LLM token usage and wall-clock time against configurable limits.

    The budget lives in ``PipelineState.llm_budget`` as a plain dict; every
    ``state.get_budget()`` builds a fresh object from it.  The timer therefore
    has to be part of the stored dict: before 2026-12 ``start_time`` was not
    serialised, so each ``get_budget()`` restarted the clock and the time limit
    could never trigger (and ``state.get_budget().start_timer()`` did nothing).

    Time is only counted while the timer is running — between ``start_timer()``
    and ``stop_timer()`` — so a run that is paused, finished or merely opened
    in the report page later is not reported as "time exceeded".
    """

    max_total_tokens: int = 500_000  # Default upper limit
    max_time_seconds: int = 600  # Default 10 minute time limit (<= 0: no limit)
    prompt_tokens_used: int = 0
    completion_tokens_used: int = 0
    calls_made: int = 0
    start_time: float = 0.0  # When the current timing window started
    timer_active: bool = False  # True between start_timer() and stop_timer()
    elapsed_seconds: float = 0.0  # Time used by earlier, closed timing windows

    def __post_init__(self):
        if self.start_time == 0.0:
            self.start_time = time.time()

    def start_timer(self) -> None:
        """Open a new timing window (pipeline start or resume).

        Each (re)start gets the full ``max_time_seconds`` again; the time spent
        in earlier windows is kept in ``elapsed_seconds`` for reporting only.
        The caller must store the budget back (``state.update_budget(budget)``).
        """
        if self.timer_active:
            self.elapsed_seconds += max(0.0, time.time() - self.start_time)
        self.start_time = time.time()
        self.timer_active = True

    def stop_timer(self) -> None:
        """Close the timing window (pipeline paused, finished, failed or cancelled)."""
        if self.timer_active:
            self.elapsed_seconds += max(0.0, time.time() - self.start_time)
        self.timer_active = False

    @property
    def window_elapsed_seconds(self) -> float:
        """Seconds used in the current timing window (0 when the timer is stopped)."""
        if not self.timer_active:
            return 0.0
        return max(0.0, time.time() - self.start_time)

    @property
    def total_tokens_used(self) -> int:
        return self.prompt_tokens_used + self.completion_tokens_used

    @property
    def remaining(self) -> int:
        return max(0, self.max_total_tokens - self.total_tokens_used)

    @property
    def remaining_seconds(self) -> float:
        """Seconds left in the time budget. Returns float('inf') if no limit."""
        if self.max_time_seconds <= 0:
            return float("inf")
        return max(0.0, self.max_time_seconds - self.window_elapsed_seconds)

    @property
    def time_exceeded(self) -> bool:
        return (
            self.timer_active
            and self.max_time_seconds > 0
            and self.window_elapsed_seconds >= self.max_time_seconds
        )

    @property
    def tokens_exceeded(self) -> bool:
        return self.total_tokens_used >= self.max_total_tokens

    @property
    def exceeded(self) -> bool:
        return self.tokens_exceeded or self.time_exceeded

    @property
    def usage_percent(self) -> float:
        if self.max_total_tokens <= 0:
            return 100.0
        return round((self.total_tokens_used / self.max_total_tokens) * 100, 1)

    def record_usage(self, usage: Optional[dict]) -> None:
        """Record LLM usage from a completion response."""
        usage = usage or {}
        self.prompt_tokens_used += int(usage.get("prompt_tokens") or 0)
        self.completion_tokens_used += int(usage.get("completion_tokens") or 0)
        self.calls_made += 1

    def to_dict(self) -> dict:
        return {
            "max_total_tokens": self.max_total_tokens,
            "max_time_seconds": self.max_time_seconds,
            "prompt_tokens_used": self.prompt_tokens_used,
            "completion_tokens_used": self.completion_tokens_used,
            "total_tokens_used": self.total_tokens_used,
            "remaining": self.remaining,
            "exceeded": self.exceeded,
            "usage_percent": self.usage_percent,
            "calls_made": self.calls_made,
            # Timer state — must round-trip, see the class docstring.
            "start_time": self.start_time,
            "timer_active": self.timer_active,
            "closed_seconds": round(self.elapsed_seconds, 3),  # closed windows only
            # For display: closed windows + the open one, as of this snapshot.
            "elapsed_seconds": round(self.elapsed_seconds + self.window_elapsed_seconds, 3),
            "time_exceeded": self.time_exceeded,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "LLMBudget":
        data = data or {}
        timer_active = bool(data.get("timer_active", False))
        try:
            start_time = float(data.get("start_time") or 0.0)
        except (TypeError, ValueError):
            start_time = 0.0
        try:
            # "elapsed_seconds" in the dict is a display snapshot (it includes
            # the open window as of the save); only "closed_seconds" round-trips.
            stored_elapsed = max(0.0, float(data.get("closed_seconds") or 0.0))
        except (TypeError, ValueError):
            stored_elapsed = 0.0
        if not (timer_active and start_time > 0):
            timer_active = False
        return cls(
            max_total_tokens=data.get("max_total_tokens", 500_000),
            max_time_seconds=data.get("max_time_seconds", 600),
            prompt_tokens_used=data.get("prompt_tokens_used", 0),
            completion_tokens_used=data.get("completion_tokens_used", 0),
            calls_made=data.get("calls_made", 0),
            start_time=start_time,
            timer_active=timer_active,
            elapsed_seconds=stored_elapsed,
        )


@dataclass
class PipelineState:
    """Top-level state for an entire pipeline run.

    Serializable to JSON for crash recovery and persistence.
    """

    # Identity
    run_id: str = field(default_factory=lambda: f"run_{uuid.uuid4().hex[:12]}")
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    # Configuration
    mode: str = ExecutionMode.AUTO_RUN.value
    standard: str = "ISO_13485"  # Which standard is being analyzed
    source_command: str = "regulatory_list"  # "regulatory_list" or "regulatory_update"

    # Status
    status: str = PhaseStatus.PENDING.value  # Overall pipeline status
    current_phase: str = Phase.DATA_QUALITY.value  # Current global phase
    pause_reason: Optional[str] = None
    error: Optional[str] = None

    # Rows
    rows: dict[str, dict] = field(default_factory=dict)
    # key = row_id, value = RowState.to_dict()

    # LLM Budget
    llm_budget: dict = field(default_factory=lambda: LLMBudget().to_dict())

    # Data quality summary (Phase 0 output)
    data_quality_summary: Optional[dict] = None

    # Source verification summary (Phase 6 output)
    source_check_summary: Optional[dict] = None

    # Third-party QA audit summary (Phase 5 Step 2 output, per-document aggregated)
    qa_audit_summary: Optional[dict] = None

    # Product docs paths (temporary, deleted after report)
    product_doc_paths: list[str] = field(default_factory=list)

    # Custom phase skip configuration (user-selected phases to skip)
    skipped_phases: list[str] = field(default_factory=list)

    # Selected regulations for multi-regulation cross-exam (persisted for restart recovery)
    selected_regulations: list[str] = field(default_factory=list)

    # Runtime environment metadata (provider, hardware, max_workers) — populated at pipeline start
    run_metadata: dict = field(default_factory=dict)

    # Numbering scheme of the clause ids in ``rows`` (same rule as
    # ``RowState.checklist_numbering``): set for a run created now, ``None``
    # for a stored run that predates the 2026-12 renumbering.
    checklist_numbering: Optional[str] = field(
        default_factory=lambda: CHECKLIST_NUMBERING_VERSION
    )

    # Completion
    completed_at: Optional[float] = None

    # ---- Row management ----

    def add_row(self, row: RowState) -> None:
        """Add a row to the pipeline."""
        self.rows[row.row_id] = row.to_dict()
        self.updated_at = time.time()

    def get_row(self, row_id: str) -> Optional[RowState]:
        """Retrieve a row by ID."""
        data = self.rows.get(row_id)
        if data is None:
            return None
        return RowState.from_dict(data)

    def update_row(self, row: RowState) -> None:
        """Update a row in the pipeline (replace)."""
        self.rows[row.row_id] = row.to_dict()
        self.updated_at = time.time()

    def get_all_rows(self) -> list[RowState]:
        """Return all rows as RowState objects."""
        return [RowState.from_dict(d) for d in self.rows.values()]

    def get_rows_by_phase(self, phase: Phase) -> list[RowState]:
        """Return rows currently at a specific phase."""
        return [
            RowState.from_dict(d)
            for d in self.rows.values()
            if d.get("current_phase") == phase.value
        ]

    def get_rows_by_verdict(self, verdict: str) -> list[RowState]:
        """Return rows with a specific verdict."""
        return [
            RowState.from_dict(d)
            for d in self.rows.values()
            if d.get("verdict") == verdict
        ]

    def get_rows_by_doc(self, doc_id: str) -> list[RowState]:
        """Return all rows for a specific document."""
        return [
            RowState.from_dict(d)
            for d in self.rows.values()
            if d.get("doc_id") == doc_id
        ]

    def get_unique_doc_ids(self) -> list[str]:
        """Return unique doc_ids from all rows, preserving insertion order."""
        seen: set[str] = set()
        result: list[str] = []
        for d in self.rows.values():
            did = d.get("doc_id", "")
            if did and did not in seen:
                seen.add(did)
                result.append(did)
        return result

    def group_rows_by_doc(self, phase: Phase) -> dict[str, list[RowState]]:
        """Group rows at a specific phase by their doc_id."""
        groups: dict[str, list[RowState]] = {}
        for row in self.get_rows_by_phase(phase):
            groups.setdefault(row.doc_id, []).append(row)
        return groups

    # ---- Budget ----

    def get_budget(self) -> LLMBudget:
        return LLMBudget.from_dict(self.llm_budget)

    def update_budget(self, budget: LLMBudget) -> None:
        self.llm_budget = budget.to_dict()
        self.updated_at = time.time()

    @contextmanager
    def edit_budget(self) -> Iterator[LLMBudget]:
        """Read-modify-write the budget as one atomic step.

        Documents are analysed in parallel threads.  ``get_budget()`` →
        change → ``update_budget()`` without a lock lets two threads read the
        same totals and the later write wipes out the earlier one (lost token
        usage, so the budget limit is reached late or never)::

            with state.edit_budget() as budget:
                budget.max_total_tokens = new_limit
        """
        with _BUDGET_LOCK:
            budget = self.get_budget()
            yield budget
            self.update_budget(budget)

    def record_llm_usage(self, usage: Optional[dict]) -> LLMBudget:
        """Atomically add one LLM call's token usage to the run budget.

        Returns the updated budget so the caller can check ``exceeded``.
        """
        with self.edit_budget() as budget:
            budget.record_usage(usage)
        return budget

    # ---- Mode switching ----

    def set_mode(self, mode: ExecutionMode) -> None:
        """Switch execution mode (allowed at any time)."""
        self.mode = mode.value
        self.updated_at = time.time()

    # ---- Pause/Resume ----

    def pause(self, reason: PauseReason) -> None:
        """Pause the pipeline."""
        self.status = PhaseStatus.PAUSED.value
        self.pause_reason = reason.value
        self.updated_at = time.time()

    def resume(self) -> None:
        """Resume the pipeline."""
        self.status = PhaseStatus.RUNNING.value
        self.pause_reason = None
        self.updated_at = time.time()

    # ---- Progress ----

    @property
    def total_rows(self) -> int:
        return len(self.rows)

    @property
    def completed_rows(self) -> int:
        """Rows that are finished: COMPLETED, or SKIPPED by the data-quality
        gate (no usable document — they already carry their final verdict and
        never run another phase).  Counting only COMPLETED kept the progress of
        any run with an unavailable document below 100 % for ever.  The row's
        own status stays SKIPPED."""
        return sum(
            1
            for d in self.rows.values()
            if d.get("overall_status")
            in (PhaseStatus.COMPLETED.value, PhaseStatus.SKIPPED.value)
        )

    @property
    def progress_percent(self) -> float:
        if self.total_rows == 0:
            return 0.0
        return round((self.completed_rows / self.total_rows) * 100, 1)

    def progress_summary(self) -> dict:
        """Return a summary of pipeline progress."""
        budget = self.get_budget()
        phase_counts: dict[str, int] = {}
        verdict_counts: dict[str, int] = {}
        for d in self.rows.values():
            cp = d.get("current_phase", "unknown")
            phase_counts[cp] = phase_counts.get(cp, 0) + 1
            v = d.get("verdict")
            if v:
                verdict_counts[v] = verdict_counts.get(v, 0) + 1

        return {
            "run_id": self.run_id,
            "mode": self.mode,
            "status": self.status,
            "total_rows": self.total_rows,
            "completed_rows": self.completed_rows,
            "progress_percent": self.progress_percent,
            "current_phase": self.current_phase,
            "phase_distribution": phase_counts,
            "verdict_distribution": verdict_counts,
            "llm_budget": budget.to_dict(),
            "pause_reason": self.pause_reason,
            "run_metadata": self.run_metadata,
        }

    # ---- Serialization ----

    def to_dict(self) -> dict:
        d = asdict(self)
        # Include @property values that asdict() doesn't serialize
        d["total_rows"] = self.total_rows
        d["completed_rows"] = self.completed_rows
        d["progress_percent"] = self.progress_percent
        return d

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)

    @classmethod
    def from_dict(cls, data: dict) -> "PipelineState":
        kwargs = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        # A stored run without the stamp was produced with the legacy ids.
        kwargs.setdefault("checklist_numbering", None)
        return cls(**kwargs)

    @classmethod
    def from_json(cls, json_str: str) -> "PipelineState":
        return cls.from_dict(json.loads(json_str))

    def save(self, path: Path) -> None:
        """Persist pipeline state to a JSON file."""
        from src.utils.safe_io import atomic_write_json
        atomic_write_json(path, self.to_dict())

    @classmethod
    def load(cls, path: Path) -> "PipelineState":
        """Load pipeline state from a JSON file."""
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls.from_dict(data)
