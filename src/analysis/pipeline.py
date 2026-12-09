"""
AI-QMS — Pipeline Orchestrator
================================

Manages the execution of Phases 0→6 for the analysis pipeline.

Features:
  - Three execution modes: step-by-step / auto-run / risk-only
  - Mode switching at any time
  - Pause/resume support
  - Auto-pause on critical gaps or evidence conflicts
  - LLM budget tracking with upper limit
  - Crash recovery via JSON state persistence
  - Per-row progress tracking
  - Phase 3 (Risk Assessment) uses rule engine, no LLM

Pipeline flow:
  Phase 0:   Data Quality Gate (code) → skip bad rows
  Phase 0.5: Reference Mapping (code) → locate relevant sections
  Phase 1:   Gap Scan (LLM #1) → find evidence
  Phase 2:   Checklist Verification (LLM #2) → verify evidence
  Phase 3:   Risk Assessment (rule engine) → matrix lookup
  Phase 4:   Remediation Suggestions (LLM #3) → only for gaps
  Phase 5:   Independent Verification (LLM #4) → cross-examination
  Phase 6:   Source Verification (HTTP) → batch URL check
"""

from __future__ import annotations

import logging
import math
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from src.analysis.state import (
    Phase,
    PhaseStatus,
    PhaseResult,
    EvidenceItem,
    ExecutionMode,
    PauseReason,
    PipelineState,
    RowState,
    LLMBudget,
    PHASE_ORDER,
)

from src.analysis.clause_numbering import CHECKLIST_NUMBERING_VERSION
from src.analysis.risk_matrix import (
    EvidenceStatus,
    RiskLevel,
    Verdict,
    VerdictBasis,
    evaluate_evidence,
)
from src.analysis.comparison_table import ComparisonTable
from src.analysis.data_quality import run_data_quality_gate
from src.analysis.reference_mapper import run_reference_mapping
from src.analysis.gap_scanner import (
    gap_scan_row_result,
    run_gap_scan_document,
    run_gap_scan_row,
)
from src.analysis.checklist_verifier import (
    run_checklist_verify_row,
    run_checklist_verify_document,
)
from src.analysis.remediation import run_remediation_row, run_remediation_document
from src.analysis.verifier import run_verification_row, run_verification_document
from src.analysis.source_checker import run_source_check

logger = logging.getLogger(__name__)


__all__ = [
    "AnalysisPipeline",
    "estimate_run_budget",
]


# ============================================================
# Phase 3 — Risk Assessment (rule engine, no LLM)
# ============================================================


def _run_risk_assessment_row(row_state: RowState) -> None:
    """Execute Phase 3 for a single row using the rule engine.

    Delegates to ``risk_matrix.evaluate_evidence`` — the ONE evidence →
    verdict algorithm, also used by the report page's manual recalculation
    (``ComparisonTable.preview_evidence_recalc`` / ``update_evidence_items``),
    so the same evidence always yields the same verdict.  An element judged
    "not specific enough" (``is_inadequate``) counts as FOUND; a row with no
    assessed evidence, an empty document or a verified exclusion gets one of
    the "cannot judge" verdicts instead of non-compliance.
    """
    phase_result = PhaseResult(
        phase=Phase.RISK_ASSESSMENT.value,
        started_at=time.time(),
    )

    try:
        result = evaluate_evidence(
            row_state.evidence_items,
            row_state.audit_impact,
            doc_content_status=row_state.doc_content_status,
            applicability=row_state.applicability,
        )

        # Store results.  ``rule_verdict`` keeps the rule engine's own verdict
        # so it survives an (opt-in) cross-examination write-back.
        # A row whose gap scan failed (even after the retry) has no real
        # evidence — normally only filler items marked ``analysis_failed``,
        # which evaluate_evidence already judges "insufficient data / analysis
        # failed".  A whole-document failure leaves no items at all; the scan
        # failure, not "no evidence", is the reason then.  A failed scan can
        # never support a finding either way.
        # A SKIPPED gap scan (LLM budget exhausted, phase skipped by mode /
        # configuration) never showed the row to the model: "not analysed",
        # whatever (filler) items the row carries.
        # An empty / missing document (Phase 0: no_content) is the reason
        # before either — evaluate_evidence already says so.
        p1 = row_state.phase_results.get(Phase.GAP_SCAN.value) or {}
        forced_basis = None
        if row_state.doc_content_status != VerdictBasis.NO_CONTENT:
            forced_basis = {
                PhaseStatus.FAILED.value: VerdictBasis.ANALYSIS_FAILED,
                PhaseStatus.SKIPPED.value: VerdictBasis.NOT_ANALYZED,
            }.get(p1.get("status"))
        if forced_basis and (
            result["verdict"] != Verdict.INSUFFICIENT_DATA
            or result["verdict_basis"] != forced_basis
        ):
            result = dict(
                result,
                gap_severity=None,
                risk_level=None,
                verdict=Verdict.INSUFFICIENT_DATA,
                verdict_basis=forced_basis,
            )

        row_state.gap_severity = result["gap_severity"]
        row_state.risk_level = result["risk_level"]
        row_state.verdict = result["verdict"]
        row_state.verdict_basis = result["verdict_basis"]
        row_state.rule_verdict = result["verdict"]

        phase_result.status = PhaseStatus.COMPLETED.value
        # Keys read by the UI (gap_severity, risk_level, verdict,
        # evidence_stats.total/found_adequate/inadequate/outdated/missing) are
        # kept; verdict_basis, capped and the extra stats (found, unassessed)
        # are new.
        phase_result.output = {
            "gap_severity": result["gap_severity"],
            "risk_level": result["risk_level"],
            "verdict": result["verdict"],
            "verdict_basis": result["verdict_basis"],
            "capped": result["capped"],
            "evidence_stats": dict(result["evidence_stats"]),
        }

    except Exception as e:
        phase_result.status = PhaseStatus.FAILED.value
        phase_result.error = str(e)

    phase_result.completed_at = time.time()
    row_state.set_phase_result(Phase.RISK_ASSESSMENT, phase_result)


_DEBATE_ROW_STATUS = {
    "completed": PhaseStatus.COMPLETED.value,
    "failed": PhaseStatus.FAILED.value,
    "skipped_budget": PhaseStatus.SKIPPED.value,
}


def _verification_row_result(doc_result: PhaseResult, row: RowState) -> PhaseResult:
    """Per-row view of a document-level Phase 5 (or Phase 4) result.

    ``run_verification_document`` returns one result per document, FAILED as
    soon as any clause's debate failed; ``output["row_results"][row_id]``
    holds each debated row's own outcome.  Rows that were not debated (verdict
    in ``Verdict.LLM_SKIP``) have no entry: they keep the document status, or
    SKIPPED when the document result is FAILED because of other rows.  A
    result without ``row_results`` (crash, budget pre-check) is unchanged.
    ``run_remediation_document`` uses the same ``row_results`` shape, so a row
    the model's reply gave no suggestion for is FAILED on its own.
    """
    row_results = (doc_result.output or {}).get("row_results")
    if not isinstance(row_results, dict):
        return doc_result
    data = doc_result.to_dict()
    outcome = row_results.get(row.row_id)
    if isinstance(outcome, dict):
        data["status"] = _DEBATE_ROW_STATUS.get(outcome.get("status"), doc_result.status)
        data["error"] = outcome.get("error") if data["status"] == PhaseStatus.FAILED.value else None
    elif doc_result.status == PhaseStatus.FAILED.value:
        data["status"] = PhaseStatus.SKIPPED.value
        data["error"] = None
    return PhaseResult.from_dict(data)


def _remediation_row_result(doc_result: PhaseResult, row: RowState) -> PhaseResult:
    """Per-row view of a document-level Phase 4 result.

    A row whose verdict is in ``Verdict.LLM_SKIP`` (full compliance, not
    applicable, insufficient data) is never sent to the model, so a failed /
    budget-skipped document call says nothing about it: it gets the result it
    gets when the call succeeds (COMPLETED) instead of FAILED.
    """
    if row.verdict in Verdict.LLM_SKIP and doc_result.status == PhaseStatus.FAILED.value:
        data = doc_result.to_dict()
        data["status"] = PhaseStatus.COMPLETED.value
        data["error"] = None
        return PhaseResult.from_dict(data)
    return _verification_row_result(doc_result, row)


# ``output["reason"]`` of the SKIPPED PhaseResult a row gets when a phase is
# not run for it.  The budget reason is what the report shows for a phase the
# run skipped because the LLM budget was exhausted.
_MODE_SKIP_REASON = "phase skipped by execution mode / configuration"
_BUDGET_SKIP_REASON = "llm budget exhausted"


def _set_unassessed_verdict(row_state: RowState, basis: str) -> None:
    """Give a row that could not be judged the "insufficient data" verdict.

    Used for rows that never reach Phase 3 (empty document, gap scan failed,
    never analysed).  ``basis`` (a ``VerdictBasis`` value) records why, so the
    report can explain the verdict.  There is no finding, hence no gap
    severity and no risk level.
    """
    row_state.gap_severity = None
    row_state.risk_level = None
    row_state.verdict = Verdict.INSUFFICIENT_DATA
    row_state.verdict_basis = basis


def _failed_analysis_basis(row_state: RowState) -> str:
    """Basis for a row whose analysis failed: "no content" when Phase 0 found
    its document empty / missing (the model is not to blame then), otherwise
    "analysis failed"."""
    if row_state.doc_content_status == VerdictBasis.NO_CONTENT:
        return VerdictBasis.NO_CONTENT
    return VerdictBasis.ANALYSIS_FAILED
    row_state.rule_verdict = Verdict.INSUFFICIENT_DATA
    row_state.updated_at = time.time()


def _emit_phase3_event(run_id: str, event: dict) -> None:
    """Emit Phase 3 pipeline event to SSE listeners for real-time HTML viewing."""
    if not run_id:
        return
    try:
        from src.analysis.report_api import emit_cross_exam_event

        emit_cross_exam_event(run_id, event)
    except ImportError:
        pass


# ============================================================
# LLM budget sizing
# ============================================================
#
# Since 2026-12 Phase 1 makes one model call PER CLAUSE by default
# (config.GAP_SCAN_CLAUSES_PER_CALL = 1) and sends up to
# config.GAP_SCAN_MAX_CONTENT_CHARS (60,000) characters of the document with
# every call — several times the calls and tokens of the old one-call-per-
# document / 15,000-character scan.  A fixed budget (500k tokens / 10 min)
# would pause a normal run long before it finishes, so an automatic budget is
# sized from the run itself:
#
#   per document d with n_d analysed rows and c_d characters of content:
#     chars_d     = min(c_d, GAP_SCAN_MAX_CONTENT_CHARS)
#     p1_calls_d  = ceil(n_d / GAP_SCAN_CLAUSES_PER_CALL)   (1 when the setting is 0)
#     tokens_d    = p1_calls_d × (chars_d × TOKENS_PER_CHAR
#                                 + PROMPT_OVERHEAD + COMPLETION_PER_CALL)
#                   + n_d × LATER_PHASE_TOKENS_PER_ROW          (P2 + P4 + P5 debate/QA)
#     calls_d     = p1_calls_d + n_d × LATER_PHASE_CALLS_PER_ROW
#   max_total_tokens = max(500,000, SAFETY × Σ tokens_d)
#   max_time_seconds = max(86,400, SAFETY × Σ calls_d × seconds_per_call / parallel_calls)
#
# The time floor is 24 h: the time limit only became real when LLMBudget began
# persisting its timer (before that every get_budget() restarted the clock, so
# no run was ever stopped by time) and the chat runner's default was 86,400 s.
# An automatic budget must never be tighter than what users effectively had.
#
# The constants deliberately over-estimate (1 token per character is right for
# Chinese and ~3× too high for English; a debate rarely needs all 3 rounds):
# the budget is a safety net against runaway cost, not a target, and must not
# cut a normal run short.  Explicit budgets passed by the caller are hard caps
# and are never resized.

_AUTO_BUDGET_MIN_TOKENS = 500_000  # former fixed default — never size below it
_AUTO_BUDGET_MIN_SECONDS = 86_400  # 24 h — see the time-floor note above
_BUDGET_TOKENS_PER_CHAR = 1.0
_BUDGET_PROMPT_OVERHEAD_TOKENS = 4_000  # system prompt + clause text + question
_BUDGET_COMPLETION_TOKENS_PER_CALL = 4_000  # JSON answer with quotes
_BUDGET_LATER_PHASE_TOKENS_PER_ROW = 60_000  # P2 + P4 + up to 3 debate rounds × 2 sides + QA
_BUDGET_LATER_PHASE_CALLS_PER_ROW = 8
_BUDGET_SECONDS_PER_CALL_CLOUD = 60
_BUDGET_SECONDS_PER_CALL_LOCAL = 180  # local models on 60k-char prompts are slow
_BUDGET_PARALLEL_CALLS_CLOUD = 4  # pipeline runs 4–8 cloud workers per phase
_BUDGET_SAFETY_FACTOR = 2.0


def estimate_run_budget(
    doc_rows: dict[str, int],
    doc_chars: dict[str, int],
    *,
    provider_is_local: bool = False,
) -> tuple[int, int]:
    """Estimate (max_total_tokens, max_time_seconds) for a run.

    Args:
        doc_rows: document id → number of rows (clauses) that will be analysed.
        doc_chars: document id → length of the document's text in characters
            (a document missing here is assumed to fill the whole per-call
            content window).
        provider_is_local: Local providers run one call at a time and slower.

    See the comment block above for the formula and the reasoning behind
    every constant.  Settings are read at call time so tests can patch them.
    """
    from src import config as _cfg

    max_chars = max(1, int(getattr(_cfg, "GAP_SCAN_MAX_CONTENT_CHARS", 60000) or 60000))
    per_call = max(0, int(getattr(_cfg, "GAP_SCAN_CLAUSES_PER_CALL", 1) or 0))

    tokens = 0.0
    calls = 0
    for doc_id, n_rows in (doc_rows or {}).items():
        if n_rows <= 0:
            continue
        chars = min(max(0, int(doc_chars.get(doc_id, max_chars) or 0)), max_chars)
        p1_calls = math.ceil(n_rows / per_call) if per_call > 0 else 1
        tokens += p1_calls * (
            chars * _BUDGET_TOKENS_PER_CHAR
            + _BUDGET_PROMPT_OVERHEAD_TOKENS
            + _BUDGET_COMPLETION_TOKENS_PER_CALL
        )
        tokens += n_rows * _BUDGET_LATER_PHASE_TOKENS_PER_ROW
        calls += p1_calls + n_rows * _BUDGET_LATER_PHASE_CALLS_PER_ROW

    if provider_is_local:
        seconds_per_call, parallel = _BUDGET_SECONDS_PER_CALL_LOCAL, 1
    else:
        seconds_per_call, parallel = _BUDGET_SECONDS_PER_CALL_CLOUD, _BUDGET_PARALLEL_CALLS_CLOUD
    seconds = _BUDGET_SAFETY_FACTOR * calls * seconds_per_call / parallel

    return (
        max(_AUTO_BUDGET_MIN_TOKENS, int(_BUDGET_SAFETY_FACTOR * tokens)),
        max(_AUTO_BUDGET_MIN_SECONDS, int(seconds)),
    )


# ============================================================
# Runtime metadata collection
# ============================================================


def _collect_run_metadata(
    provider_info: Optional[dict] = None,
    provider_is_local: bool = False,
) -> dict:
    """Collect provider + hardware info at pipeline start for reports."""
    import platform
    meta: dict = {}

    # ── Provider ──────────────────────────────────────────────
    if provider_info:
        meta.update({
            "provider_name":  provider_info.get("provider_name", ""),
            "provider_type":  provider_info.get("provider_type", ""),
            "is_local":       provider_info.get("is_local", provider_is_local),
            "model":          provider_info.get("model", ""),
            "language":       provider_info.get("session_language", "zh-TW"),
            "api_base_url":   provider_info.get("api_base_url", ""),
        })
    else:
        meta["is_local"] = provider_is_local
        meta["provider_name"] = "Local LLM" if provider_is_local else "Cloud API"
        meta["provider_type"] = "Local LLM" if provider_is_local else "Cloud API"

    meta["max_workers"] = 1 if provider_is_local else 8
    meta["workers_reason"] = "auto: local provider" if provider_is_local else "auto: cloud API"

    # ── GPU / hardware ────────────────────────────────────────
    try:
        import torch
        meta["torch_version"] = torch.__version__
        if torch.cuda.is_available():
            meta["gpu_name"] = torch.cuda.get_device_name(0)
            props = torch.cuda.get_device_properties(0)
            meta["vram_gb"] = round(props.total_memory / (1024 ** 3), 1)
            cap = torch.cuda.get_device_capability(0)
            meta["gpu_capability"] = f"sm_{cap[0]}{cap[1]}"
            meta["torch_cuda"] = torch.version.cuda or "N/A"
        else:
            meta["gpu_name"] = "No CUDA GPU"
            meta["torch_cuda"] = "N/A"
            meta["vram_gb"] = 0
    except ImportError:
        meta["gpu_name"] = "torch not installed"
        meta["torch_version"] = "N/A"
        meta["torch_cuda"] = "N/A"

    try:
        from src.ocr.gpu_check import _get_driver_cuda_version, check_gpu
        meta["driver_cuda"] = _get_driver_cuda_version() or "N/A"
        gpu_status = check_gpu()
        meta["gpu_compat_status"] = gpu_status.get("status", "unknown")
        meta["gpu_compat_warnings"] = gpu_status.get("warnings", [])
    except Exception:
        meta["driver_cuda"] = "N/A"
        meta["gpu_compat_status"] = "unknown"
        meta["gpu_compat_warnings"] = []

    meta["platform"] = platform.system()
    return meta


# ============================================================
# Pipeline orchestrator
# ============================================================


class AnalysisPipeline:
    """Orchestrates the multi-step analysis pipeline.

    Usage:
        pipeline = AnalysisPipeline(
            llm_completion_fn=manager.completion,
            model="gpt-4o",
        )
        pipeline.initialize(scan_result)
        pipeline.run()  # or pipeline.step() for step-by-step
    """

    def __init__(
        self,
        llm_completion_fn: Callable,
        model: str = "default",
        mode: ExecutionMode = ExecutionMode.AUTO_RUN,
        max_tokens_budget: Optional[int] = None,
        max_time_seconds: Optional[int] = None,
        standard: str = "ISO_13485",
        state_dir: Path = Path("data/analysis_pipeline"),
        on_phase_complete: Optional[Callable] = None,
        on_pause: Optional[Callable] = None,
        on_row_complete: Optional[Callable] = None,
        selected_regulations: list[str] | None = None,
        lang: str = "zh-TW",
        provider_is_local: bool = False,
        provider_info: Optional[dict] = None,
    ):
        """Initialize the pipeline.

        Args:
            llm_completion_fn: LLM completion function (matches LLMProviderManager.completion)
            model: LLM model name to use
            mode: Execution mode (step-by-step / auto-run / risk-only)
            max_tokens_budget: Maximum total LLM tokens allowed.  ``None``
                (default) = sized automatically for the run after Phase 0 —
                rows × document size, see ``estimate_run_budget`` — and never
                below 500,000 (the former fixed default).  An explicit value
                is a hard cap and is never changed.
            max_time_seconds: Maximum time in seconds for LLM phases (counted
                only while the run is active — between start_timer() and
                stop_timer()).  ``None`` (default) = sized automatically like
                the token budget, never below 86,400 s (24 h).  An explicit
                value is respected as given.
            standard: Regulatory standard to analyze against
            state_dir: Directory for state persistence
            on_phase_complete: Callback(phase, state) after each phase completes
            on_pause: Callback(reason, state) when pipeline pauses
            on_row_complete: Callback(row_state, state) when a row finishes all phases
            selected_regulations: Country regulation IDs for multi-regulation cross-exam
                                   (e.g., ['QMSR', 'EU_MDR', 'TFDA'])
        """
        self._llm_fn = llm_completion_fn
        self._model = model
        self._standard = standard
        self._state_dir = state_dir
        self._state_dir.mkdir(parents=True, exist_ok=True)
        self._selected_regulations = selected_regulations
        self._lang = lang
        self._provider_is_local = provider_is_local

        # Callbacks
        self._on_phase_complete = on_phase_complete
        self._on_pause = on_pause
        self._on_row_complete = on_row_complete
        # Per-document progress callback for Phase 1 (set by pipeline_runner)
        # Signature: (docs_done: int, total_docs: int, doc_id: str) -> None
        self._phase1_doc_callback: Optional[Callable] = None

        # State
        self._state = PipelineState(
            mode=mode.value,
            standard=standard,
        )
        # ``None`` = size automatically once Phase 0 knows every document's
        # size (see _autosize_budget); until then the old fixed defaults apply.
        self._budget_auto_tokens = max_tokens_budget is None
        self._budget_auto_time = max_time_seconds is None
        budget = LLMBudget(
            max_total_tokens=(
                _AUTO_BUDGET_MIN_TOKENS if max_tokens_budget is None else max_tokens_budget
            ),
            max_time_seconds=(
                _AUTO_BUDGET_MIN_SECONDS if max_time_seconds is None else max_time_seconds
            ),
        )
        self._state.update_budget(budget)

        # Thread lock for Phase 5 parallel state updates
        self._state_lock = threading.Lock()

        # Collect runtime metadata (provider + hardware) once at init
        self._state.run_metadata = _collect_run_metadata(
            provider_info=provider_info,
            provider_is_local=provider_is_local,
        )
        # Which clause numbering this run's checklist uses (stored runs written
        # with the legacy pre-2016 ids carry no stamp).
        self._state.run_metadata["checklist_numbering"] = CHECKLIST_NUMBERING_VERSION
        # The run's own language (not the session's): a resume with lang=None
        # continues in it (load_from_state).
        self._state.run_metadata["language"] = lang
        # Persisted so a resumed run keeps honouring an explicit budget.
        self._state.run_metadata["llm_budget_auto"] = {
            "tokens": self._budget_auto_tokens,
            "time": self._budget_auto_time,
        }

        # Comparison table wrapper
        self._table = ComparisonTable(self._state, state_dir)

    # ── Properties ──

    @property
    def state(self) -> PipelineState:
        return self._state

    @property
    def table(self) -> ComparisonTable:
        return self._table

    @property
    def mode(self) -> ExecutionMode:
        return ExecutionMode(self._state.mode)

    @property
    def is_paused(self) -> bool:
        return self._state.status == PhaseStatus.PAUSED.value

    @property
    def is_completed(self) -> bool:
        return self._state.status == PhaseStatus.COMPLETED.value

    # ── Initialization ──

    def initialize(self, scan_result: dict) -> int:
        """Initialize the pipeline with scan results.

        Creates comparison table rows from scan_regulatory_references() output.

        Args:
            scan_result: Output of MarkdownStoreService.scan_regulatory_references()

        Returns:
            Number of rows created
        """
        row_count = self._table.populate_from_scan(
            scan_result,
            self._standard,
            llm_completion_fn=self._llm_fn,
            model=self._model,
            lang=self._lang,
        )
        self._state.status = PhaseStatus.PENDING.value
        self._save_state()
        logger.info(f"Pipeline initialized: {row_count} rows for {self._standard}")
        return row_count

    def initialize_from_state(self, state: PipelineState) -> None:
        """Resume from a saved pipeline state (crash recovery).

        Args:
            state: Previously saved PipelineState
        """
        self._state = state
        self._table = ComparisonTable(self._state, self._state_dir)
        # Keep the saved run's budget unless it was created with auto sizing
        # (older runs carry no marker → their stored budget is kept as is).
        auto = (state.run_metadata or {}).get("llm_budget_auto") or {}
        self._budget_auto_tokens = bool(auto.get("tokens", False))
        self._budget_auto_time = bool(auto.get("time", False))
        logger.info(
            f"Pipeline resumed from state: {state.run_id}, "
            f"progress={state.progress_percent}%"
        )

    # ── Mode switching ──

    def set_mode(self, mode: ExecutionMode) -> None:
        """Switch execution mode (allowed at any time)."""
        self._state.set_mode(mode)
        self._save_state()
        logger.info(f"Pipeline mode switched to: {mode.value}")

    # ── Pause / Resume ──

    def start_budget_timer(self) -> None:
        """Start counting run time against the budget (idempotent)."""
        with self._state.edit_budget() as budget:
            budget.start_timer()

    def stop_budget_timer(self) -> None:
        """Stop counting run time (pause / completion / failure / cancel).

        Time paused or waiting for the user does not count against the limit.
        """
        with self._state.edit_budget() as budget:
            budget.stop_timer()

    def pause(self, reason: PauseReason = PauseReason.USER_REQUESTED) -> None:
        """Pause the pipeline."""
        self._state.pause(reason)
        self.stop_budget_timer()
        self._save_state()
        if self._on_pause:
            self._on_pause(reason, self._state)
        logger.info(f"Pipeline paused: {reason.value}")

    def resume(self) -> None:
        """Resume the pipeline from paused state."""
        if not self.is_paused:
            return
        self._state.resume()
        self.start_budget_timer()
        self._save_state()
        logger.info("Pipeline resumed")

    # ── Execution ──

    def run(self) -> PipelineState:
        """Run the pipeline (see ``_run_impl``) while registering the run id so
        every LLM call it makes is attributed to this run in the call log."""
        from src.llm_providers import activate_llm_run, deactivate_llm_run

        activate_llm_run(self._state.run_id)
        # Run time counts only while this call is running (start and resume
        # both come through here); stopped on pause / completion / failure.
        self.start_budget_timer()
        try:
            return self._run_impl()
        finally:
            try:
                self.stop_budget_timer()
                self._save_state()
            except Exception as exc:
                logger.warning("Could not stop the budget timer: %s", exc)
            deactivate_llm_run(self._state.run_id)
            # Release the run's cached interaction log (it holds every prompt
            # and reply).  Only the phases write to it and they are all done
            # here; a later call (resume) reopens it from disk on demand.
            try:
                from src.database.interaction_log import close_interaction_log

                close_interaction_log(self._state.run_id)
            except Exception as exc:
                logger.debug("Could not close the interaction log: %s", exc)
            # Keep the cross-exam history store in step with the saved run
            # (also for paused / interrupted runs). Never raises.
            try:
                from src.analysis.crossexam_history import save_run_record

                save_run_record(self._state.run_id)
            except Exception:
                pass

    def _run_impl(self) -> PipelineState:
        """Run the pipeline to completion (or until pause/budget).

        In AUTO_RUN mode: runs all phases, pauses only on critical gaps.
        In STEP_BY_STEP mode: runs one phase and pauses.
        In RISK_ONLY mode: runs Phase 0, 0.5, 1, 3 only.

        The auto-pause checks (all evidence missing / critical gaps / evidence
        conflicts) run once per run, right after THEIR phase (before a budget /
        step / user stop that follows it); see ``_auto_check``.  A run continued
        after such a pause (or after a crash) therefore goes on with the next
        phase instead of pausing on the same rows again — the old behaviour
        stopped every resumed run at Phase 3 for ever — and a check a stop
        prevented still runs on the next call.

        Returns:
            Final PipelineState
        """
        # Also continues a run stored as "paused" (or left "running" by a
        # crash / failed): a stale pause reason or error must not survive.
        self._state.status = PhaseStatus.RUNNING.value
        self._state.pause_reason = None
        self._state.error = None
        self._save_state()
        executed: set[Phase] = set()  # phases run by THIS call

        # Emit pipeline start event for SSE
        try:
            from src.analysis.report_api import emit_cross_exam_event

            emit_cross_exam_event(
                self._state.run_id,
                {
                    "type": "pipeline_started",
                    "run_id": self._state.run_id,
                    "mode": self._state.mode,
                    "total_rows": self._state.total_rows,
                },
            )
        except ImportError:
            pass

        try:
            # Phase 0: Data Quality Gate
            if not self._phase_already_done(Phase.DATA_QUALITY):
                self._execute_phase_0()
                if self._should_stop_after_phase():
                    return self._state

            # Phase 0.5: Reference Mapping
            if not self._phase_already_done(Phase.REFERENCE_MAPPING):
                self._execute_phase_05()
                if self._should_stop_after_phase():
                    return self._state

            # Phase 1: Gap Scan (LLM)
            if not self._phase_already_done(Phase.GAP_SCAN):
                self._execute_phase_1()
                executed.add(Phase.GAP_SCAN)
            # Sanity check: all evidence missing after Phase 1?
            if self._auto_check(
                "all_evidence_missing", Phase.GAP_SCAN, executed,
                self._check_all_evidence_missing,
            ):
                return self._state
            if Phase.GAP_SCAN in executed and self._should_stop_after_phase():
                return self._state

            # Phase 2: Checklist Verification (LLM)
            if not self._skip_phase_in_mode(Phase.CHECKLIST_VERIFY):
                if not self._phase_already_done(Phase.CHECKLIST_VERIFY):
                    self._execute_phase_2()
                    if self._should_stop_after_phase():
                        return self._state
            else:
                self._pass_rows_through_skipped_phase(Phase.CHECKLIST_VERIFY)

            # Phase 3: Risk Assessment (rule engine)
            if not self._phase_already_done(Phase.RISK_ASSESSMENT):
                self._execute_phase_3()
                executed.add(Phase.RISK_ASSESSMENT)
            # Check for critical gaps — auto-pause in auto mode
            if self._auto_check(
                "critical_gaps", Phase.RISK_ASSESSMENT, executed,
                self._check_critical_gaps,
            ):
                return self._state
            if Phase.RISK_ASSESSMENT in executed and self._should_stop_after_phase():
                return self._state

            # Phase 4: Remediation (LLM, only for gaps)
            if not self._skip_phase_in_mode(Phase.REMEDIATION):
                if not self._phase_already_done(Phase.REMEDIATION):
                    self._execute_phase_4()
                    if self._should_stop_after_phase():
                        return self._state
            else:
                self._pass_rows_through_skipped_phase(Phase.REMEDIATION)

            # Phase 5: Verification / Cross-examination (LLM)
            if not self._skip_phase_in_mode(Phase.VERIFICATION):
                if not self._phase_already_done(Phase.VERIFICATION):
                    self._execute_phase_5()
                    executed.add(Phase.VERIFICATION)
                # Check for evidence conflicts — auto-pause
                if self._auto_check(
                    "evidence_conflicts", Phase.VERIFICATION, executed,
                    self._check_evidence_conflicts,
                ):
                    return self._state
                if Phase.VERIFICATION in executed and self._should_stop_after_phase():
                    return self._state
            else:
                self._pass_rows_through_skipped_phase(Phase.VERIFICATION)

            # Phase 6: Source Check (HTTP)
            if not self._skip_phase_in_mode(Phase.SOURCE_CHECK):
                if not self._phase_already_done(Phase.SOURCE_CHECK):
                    self._execute_phase_6()
            else:
                self._pass_rows_through_skipped_phase(Phase.SOURCE_CHECK)

            # Every row of a finished run must carry a verdict and a reason.
            self.finalize_rows_without_verdict()

            # Complete
            self._state.status = PhaseStatus.COMPLETED.value
            self._state.completed_at = time.time()

            # Emit pipeline complete event for SSE
            try:
                from src.analysis.report_api import emit_cross_exam_event

                emit_cross_exam_event(
                    self._state.run_id,
                    {
                        "type": "pipeline_complete",
                        "run_id": self._state.run_id,
                        "completed_rows": self._state.completed_rows,
                        "total_rows": self._state.total_rows,
                    },
                )
            except ImportError:
                pass
            self._save_state()
            logger.info(
                f"Pipeline completed: {self._state.completed_rows}/{self._state.total_rows} rows"
            )

        except Exception as e:
            self._state.status = PhaseStatus.FAILED.value
            self._state.error = str(e)
            self._save_state()
            logger.error(f"Pipeline failed: {e}")

        return self._state

    def step(self) -> tuple[Phase, PipelineState]:
        """Execute one phase and return. For step-by-step mode.

        Returns:
            (phase_executed, state)
        """
        self._state.status = PhaseStatus.RUNNING.value

        # Find the next phase to execute
        current = Phase(self._state.current_phase)

        phase_executors = {
            Phase.DATA_QUALITY: self._execute_phase_0,
            Phase.REFERENCE_MAPPING: self._execute_phase_05,
            Phase.GAP_SCAN: self._execute_phase_1,
            Phase.CHECKLIST_VERIFY: self._execute_phase_2,
            Phase.RISK_ASSESSMENT: self._execute_phase_3,
            Phase.REMEDIATION: self._execute_phase_4,
            Phase.VERIFICATION: self._execute_phase_5,
            Phase.SOURCE_CHECK: self._execute_phase_6,
        }

        executor = phase_executors.get(current)
        self.start_budget_timer()
        try:
            if executor:
                executor()
        finally:
            self.stop_budget_timer()

        # Pause after step
        self._state.pause(PauseReason.STEP_MODE_COMPLETE)
        self._save_state()

        return current, self._state

    def run_single_row(
        self,
        row_id: str,
        from_phase: Phase = Phase.GAP_SCAN,
    ) -> Optional[RowState]:
        """Re-run a single row from a specific phase.

        Used for single-row re-run after RA correction.

        Args:
            row_id: Row to re-run
            from_phase: Phase to restart from

        Returns:
            Updated RowState or None if not found
        """
        row = self._table.reset_row_for_rerun(row_id, from_phase)
        if row is None:
            return None

        logger.info(f"Re-running row {row_id} from {from_phase.value}")

        # Execute phases from from_phase onwards.  Every phase moves the row on
        # (as the batch paths do), so ``row.current_phase`` always equals the
        # phase being run and a finished re-run ends COMPLETED.  The only hard
        # stops are a FAILED gap scan and a FAILED risk assessment (below).
        phase_idx = PHASE_ORDER.index(from_phase)
        for phase in PHASE_ORDER[phase_idx:]:
            if self._skip_phase_in_mode(phase):
                # Same as _pass_rows_through_skipped_phase for the batch run.
                now = time.time()
                row.set_phase_result(
                    phase,
                    PhaseResult(
                        phase=phase.value,
                        status=PhaseStatus.SKIPPED.value,
                        started_at=now,
                        completed_at=now,
                        output={"reason": _MODE_SKIP_REASON},
                    ),
                )
                row.advance_to_next_phase()
                self._state.update_row(row)
                continue
            self._execute_row_phase(row, phase)
            self._state.update_row(row)
            if (
                phase in (Phase.GAP_SCAN, Phase.RISK_ASSESSMENT)
                and row.current_phase == phase.value
                and (row.phase_results.get(phase.value) or {}).get("status")
                == PhaseStatus.FAILED.value
            ):
                # The gap scan failed: there is nothing to assess.  Report the
                # row as "insufficient data / analysis failed" (the failed
                # PhaseResult stays visible) instead of letting the later
                # phases judge an empty evidence list.  A failed risk
                # assessment leaves no verdict, and remediation / debate of a
                # row without one would call the model for nothing — the
                # batch Phase 3 leaves such a row behind the same way.
                _set_unassessed_verdict(row, _failed_analysis_basis(row))
                row.overall_status = PhaseStatus.FAILED.value
                self._state.update_row(row)
                break

        if row.verdict is None:
            _set_unassessed_verdict(row, self._unassessed_basis_for(row))
            self._state.update_row(row)

        self._save_state()
        return row

    # ── Phase executors ──

    def _execute_phase_0(self) -> None:
        """Phase 0: Data Quality Gate."""
        logger.info("Executing Phase 0: Data Quality Gate")
        self._state.current_phase = Phase.DATA_QUALITY.value

        dq_result = run_data_quality_gate(self._state, lang=self._lang)

        # Phase 0 now knows how many rows will be analysed and how large each
        # document is — size an automatic LLM budget for this run.
        if self._budget_auto_tokens or self._budget_auto_time:
            self._autosize_budget(dq_result.documents_checked)

        self._notify_phase_complete(Phase.DATA_QUALITY)
        self._advance_global_phase(Phase.REFERENCE_MAPPING)
        self._save_state()

        logger.info(
            f"Phase 0 complete: {dq_result.rows_with_doc_content}/{dq_result.total_rows} rows have data"
        )

    def _execute_phase_05(self) -> None:
        """Phase 0.5: Reference Mapping."""
        logger.info("Executing Phase 0.5: Reference Mapping")
        self._state.current_phase = Phase.REFERENCE_MAPPING.value

        mapping_summary = run_reference_mapping(self._state)

        self._notify_phase_complete(Phase.REFERENCE_MAPPING)
        self._advance_global_phase(Phase.GAP_SCAN)
        self._save_state()

        logger.info(
            f"Phase 0.5 complete: {mapping_summary.get('rows_mapped', 0)} rows mapped"
        )

    def _autosize_budget(self, documents_checked: dict) -> None:
        """Size the automatic parts of the LLM budget for this run.

        Uses ``estimate_run_budget`` over the rows that passed Phase 0 (rows
        skipped for an empty document cost nothing).  Only the limits that
        were left automatic (``None`` in the constructor) are changed; usage
        already recorded is kept.
        """
        doc_rows: dict[str, int] = {}
        for row in self._state.get_all_rows():
            if row.current_phase == Phase.DATA_QUALITY.value:
                continue  # skipped by the data-quality gate
            doc_rows[row.doc_id] = doc_rows.get(row.doc_id, 0) + 1
        doc_chars = {
            doc_id: int((info or {}).get("content_length", 0) or 0)
            for doc_id, info in (documents_checked or {}).items()
        }
        tokens, seconds = estimate_run_budget(
            doc_rows, doc_chars, provider_is_local=self._provider_is_local
        )
        with self._state.edit_budget() as budget:
            if self._budget_auto_tokens:
                budget.max_total_tokens = tokens
            if self._budget_auto_time:
                budget.max_time_seconds = seconds
        self._state.run_metadata["llm_budget_sizing"] = {
            "auto_tokens": self._budget_auto_tokens,
            "auto_time": self._budget_auto_time,
            "max_total_tokens": budget.max_total_tokens,
            "max_time_seconds": budget.max_time_seconds,
            "analysed_rows": sum(doc_rows.values()),
            "documents": len(doc_rows),
        }
        logger.info(
            "LLM budget sized for %d rows / %d docs: %s tokens, %s s",
            sum(doc_rows.values()),
            len(doc_rows),
            budget.max_total_tokens,
            budget.max_time_seconds,
        )

    def _compute_max_workers(self, cloud_cap: int) -> int:
        """Return max concurrent workers based on provider type.

        Local providers (LM Studio / Ollama) are single-instance — use 1.
        Cloud APIs support true concurrency — use cloud_cap.
        """
        return 1 if self._provider_is_local else cloud_cap

    def _execute_phase_1(self) -> None:
        """Phase 1: Gap Scan (LLM) — per-document grouping, parallelized."""
        logger.info("Executing Phase 1: Gap Scan (per-document, parallel)")
        self._state.current_phase = Phase.GAP_SCAN.value
        # (The budget timer is started by run() / step() / the chat runner;
        # start_timer() is idempotent, so calling it here is only a guard for
        # callers that execute the phase directly.)
        self.start_budget_timer()

        doc_groups = self._state.group_rows_by_doc(Phase.GAP_SCAN)
        if not doc_groups:
            self._notify_phase_complete(Phase.GAP_SCAN)
            self._advance_global_phase(Phase.CHECKLIST_VERIFY)
            return

        if self._budget_exceeded():
            # The global phase moves on, so the rows must too (they used to be
            # left at gap_scan, never reaching a verdict).
            self._skip_gap_scan_for_budget()
            self._notify_phase_complete(Phase.GAP_SCAN)
            self._advance_global_phase(Phase.CHECKLIST_VERIFY)
            return

        import concurrent.futures

        max_workers = min(self._compute_max_workers(8), len(doc_groups))
        total_docs = len(doc_groups)
        docs_completed = 0

        def _scan_single_doc(doc_id: str, rows: list) -> tuple:
            result = run_gap_scan_document(
                doc_id=doc_id,
                rows=rows,
                state=self._state,
                llm_completion_fn=self._llm_fn,
                model=self._model,
                run_id=self._state.run_id,
                lang=self._lang,
            )
            return (doc_id, rows, result)

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(_scan_single_doc, doc_id, rows): doc_id
                for doc_id, rows in doc_groups.items()
            }
            for future in concurrent.futures.as_completed(futures):
                doc_id = futures[future]
                try:
                    _, rows, result = future.result()
                except Exception as e:
                    logger.error(f"Phase 1 failed for doc {doc_id}: {e}")
                    # Only a failure of the SCAN marks rows FAILED.  A FAILED
                    # result is what the retry and the give-up path select on;
                    # without it the rows sat at gap_scan unseen.  They stay at
                    # gap_scan (no advance) so they are retried.  A row that
                    # already moved on keeps its result.
                    with self._state_lock:
                        for row in doc_groups.get(doc_id, []):
                            if row.current_phase != Phase.GAP_SCAN.value:
                                continue
                            failed = PhaseResult(
                                phase=Phase.GAP_SCAN.value,
                                status=PhaseStatus.FAILED.value,
                                error=str(e),
                            )
                            row.set_phase_result(Phase.GAP_SCAN, failed)
                            self._state.update_row(row)
                        self._save_state()
                    continue
                try:
                    with self._state_lock:
                        docs_completed += 1
                        if self._phase1_doc_callback:
                            try:
                                self._phase1_doc_callback(docs_completed, total_docs, doc_id)
                            except Exception:
                                pass
                        for row in rows:
                            # Per-row status: a failed batch fails only its own
                            # rows (output["failed_row_ids"]), not the document.
                            row_result = gap_scan_row_result(result, row)
                            row.set_phase_result(Phase.GAP_SCAN, row_result)
                            if row_result.status in (
                                PhaseStatus.COMPLETED.value,
                                PhaseStatus.SKIPPED.value,
                            ):
                                row.advance_to_next_phase()
                            self._state.update_row(row)
                        self._save_state()
                except Exception as e:
                    # Book-keeping after a successful scan (callback, state
                    # save) — the scan results stay as recorded.
                    logger.error(f"Phase 1 bookkeeping failed for doc {doc_id}: {e}")

        # Retry once for the rows that failed (transient LLM errors)
        self.retry_failed_phase1_docs()
        # Rows that failed again are given up on here (the global phase moves
        # on, so Phase 1 is not re-run for them): they go on to Phase 3.
        self._give_up_failed_phase1_rows()
        self._notify_phase_complete(Phase.GAP_SCAN)
        self._advance_global_phase(Phase.CHECKLIST_VERIFY)

    def retry_failed_phase1_docs(self) -> int:
        """Retry Phase 1 for docs that failed due to transient LLM errors.

        Finds rows where current_phase == gap_scan AND
        phase_results['gap_scan']['status'] == 'failed' (per row — see
        ``gap_scan_row_result``) and re-runs run_gap_scan_document() once per
        document with ONLY those rows.  Recovered rows advance.

        Returns:
            Number of docs successfully recovered.
        """
        import concurrent.futures as _cf

        all_rows = self._state.get_all_rows()
        failed_rows = [
            r for r in all_rows
            if r.current_phase == Phase.GAP_SCAN.value
            and r.phase_results.get(Phase.GAP_SCAN.value, {}).get("status")
            == PhaseStatus.FAILED.value
        ]
        if not failed_rows:
            return 0

        doc_groups: dict[str, list] = {}
        for row in failed_rows:
            doc_groups.setdefault(row.doc_id, []).append(row)

        logger.info(
            "retry_failed_phase1_docs: retrying %d docs (%d rows)",
            len(doc_groups), len(failed_rows),
        )

        max_workers = min(self._compute_max_workers(8), len(doc_groups))
        success_count = 0

        def _retry_single(doc_id: str, rows: list) -> tuple:
            result = run_gap_scan_document(
                doc_id=doc_id,
                rows=rows,
                state=self._state,
                llm_completion_fn=self._llm_fn,
                model=self._model,
                run_id=self._state.run_id,
                lang=self._lang,
            )
            return (doc_id, rows, result)

        with _cf.ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(_retry_single, doc_id, rows): doc_id
                for doc_id, rows in doc_groups.items()
            }
            for future in _cf.as_completed(futures):
                doc_id = futures[future]
                try:
                    _, rows, result = future.result()
                    with self._state_lock:
                        recovered = 0
                        for row in rows:
                            row_result = gap_scan_row_result(result, row)
                            row.set_phase_result(Phase.GAP_SCAN, row_result)
                            if row_result.status in (
                                PhaseStatus.COMPLETED.value,
                                PhaseStatus.SKIPPED.value,
                            ):
                                row.advance_to_next_phase()
                                recovered += 1
                                if row.verdict_basis == VerdictBasis.ANALYSIS_FAILED:
                                    # Recovered after an earlier give-up: let
                                    # Phase 3 judge the row afresh.
                                    row.verdict = None
                                    row.verdict_basis = None
                                    row.rule_verdict = None
                                    row.overall_status = PhaseStatus.PENDING.value
                            self._state.update_row(row)
                        success_count += min(1, recovered)
                        self._save_state()
                except Exception as e:
                    logger.error(
                        "retry_failed_phase1_docs: doc %s failed again: %s", doc_id, e
                    )

        logger.info(
            "retry_failed_phase1_docs: %d/%d docs recovered",
            success_count, len(doc_groups),
        )
        return success_count

    def _give_up_failed_phase1_rows(self) -> int:
        """Move rows whose gap scan failed (also on retry) on to Phase 3.

        Such rows used to stay at ``current_phase == gap_scan`` for ever and
        end the run with ``verdict=None``.  They keep their FAILED Phase 1
        result (the error stays visible), skip Phase 2 (there is no evidence
        to verify — no model call) and go to Phase 3, where
        ``evaluate_evidence`` judges their filler evidence
        (``analysis_status=analysis_failed``) as "insufficient data /
        analysis failed" — never "non-compliance".  The verdict is also set
        right away so a run paused before Phase 3 already shows it.

        Returns:
            Number of rows marked.
        """
        marked = 0
        now = time.time()
        with self._state_lock:
            for row in self._state.get_all_rows():
                if row.current_phase != Phase.GAP_SCAN.value:
                    continue
                pr = row.phase_results.get(Phase.GAP_SCAN.value) or {}
                if pr.get("status") != PhaseStatus.FAILED.value:
                    continue
                _set_unassessed_verdict(row, _failed_analysis_basis(row))
                row.advance_to_next_phase()  # → checklist_verify
                row.set_phase_result(
                    Phase.CHECKLIST_VERIFY,
                    PhaseResult(
                        phase=Phase.CHECKLIST_VERIFY.value,
                        status=PhaseStatus.SKIPPED.value,
                        started_at=now,
                        completed_at=now,
                        output={"reason": "gap scan failed — nothing to verify"},
                    ),
                )
                row.advance_to_next_phase()  # → risk_assessment
                self._state.update_row(row)
                marked += 1
        if marked:
            logger.warning(
                "Phase 1: %d row(s) failed the gap scan twice — marked "
                "insufficient_data / analysis_failed and moved on to Phase 3",
                marked,
            )
            self._save_state()
        return marked

    def _pass_rows_through_skipped_phase(
        self, phase: Phase, reason: str = _MODE_SKIP_REASON
    ) -> int:
        """Advance rows sitting at a phase that is skipped (mode / user config).

        Phases are executed for the rows whose ``current_phase`` equals that
        phase.  When e.g. Phase 2 is skipped (RISK_ONLY mode, or the user's
        "skip phases" setting) the rows used to stay at phase_2 for ever, so
        Phase 3 never saw them and the whole run ended without verdicts.
        Each such row gets a SKIPPED PhaseResult and moves on.

        Also used when Phase 2 / 4 / 5 is skipped because the LLM budget is
        exhausted (``reason=_BUDGET_SKIP_REASON``): Phase 3 still judges the
        rows on their Phase 1 evidence, and the result says why the phase is
        missing.

        Returns:
            Number of rows advanced.
        """
        moved = 0
        now = time.time()
        with self._state_lock:
            for row in self._state.get_rows_by_phase(phase):
                row.set_phase_result(
                    phase,
                    PhaseResult(
                        phase=phase.value,
                        status=PhaseStatus.SKIPPED.value,
                        started_at=now,
                        completed_at=now,
                        output={"reason": reason},
                    ),
                )
                row.advance_to_next_phase()
                self._state.update_row(row)
                moved += 1
        if moved:
            self._save_state()
        return moved

    def _skip_gap_scan_for_budget(self) -> int:
        """Move the rows waiting for Phase 1 on when the budget is exhausted.

        Without a gap scan there is no evidence, so the rows cannot be judged:
        like the give-up path they get "insufficient data" right away — basis
        ``not_analyzed`` (the model never saw them) — a SKIPPED Phase 1 result
        saying the budget ran out, a SKIPPED Phase 2, and go on to Phase 3,
        which keeps that verdict (a SKIPPED gap scan cannot support a finding).
        Rows whose scan already FAILED keep that reason (``analysis_failed``).

        Returns:
            Number of rows marked ``not_analyzed``.
        """
        self._give_up_failed_phase1_rows()
        moved = 0
        now = time.time()
        with self._state_lock:
            for row in self._state.get_rows_by_phase(Phase.GAP_SCAN):
                row.set_phase_result(
                    Phase.GAP_SCAN,
                    PhaseResult(
                        phase=Phase.GAP_SCAN.value,
                        status=PhaseStatus.SKIPPED.value,
                        started_at=now,
                        completed_at=now,
                        output={"reason": _BUDGET_SKIP_REASON},
                    ),
                )
                _set_unassessed_verdict(row, VerdictBasis.NOT_ANALYZED)
                row.advance_to_next_phase()  # → checklist_verify
                row.set_phase_result(
                    Phase.CHECKLIST_VERIFY,
                    PhaseResult(
                        phase=Phase.CHECKLIST_VERIFY.value,
                        status=PhaseStatus.SKIPPED.value,
                        started_at=now,
                        completed_at=now,
                        output={"reason": f"gap scan skipped ({_BUDGET_SKIP_REASON}) — nothing to verify"},
                    ),
                )
                row.advance_to_next_phase()  # → risk_assessment
                self._state.update_row(row)
                moved += 1
        if moved:
            logger.warning(
                "Phase 1 skipped (LLM budget exhausted): %d row(s) marked "
                "insufficient_data / not_analyzed and moved on to Phase 3",
                moved,
            )
            self._save_state()
        return moved

    @staticmethod
    def _unassessed_basis_for(row: RowState) -> str:
        """Pick the ``VerdictBasis`` for a row that never got a verdict."""
        if row.doc_content_status == VerdictBasis.NO_CONTENT:
            return VerdictBasis.NO_CONTENT
        if any(
            isinstance(pr, dict) and pr.get("status") == PhaseStatus.FAILED.value
            for pr in (row.phase_results or {}).values()
        ):
            return VerdictBasis.ANALYSIS_FAILED
        return VerdictBasis.NOT_ANALYZED

    def finalize_rows_without_verdict(self) -> int:
        """Safety net for a FINISHED run: no row may end with ``verdict=None``.

        Every known path already sets a verdict (Phase 0 for empty documents,
        Phase 1 give-up for failed gap scans, Phase 3 for everything else);
        this catches anything else (e.g. a phase that raised) and reports the
        row as "insufficient data" with the most specific reason available.
        Paused / stopped runs do not call this — their rows stay pending.

        Returns:
            Number of rows that had no verdict.
        """
        marked = 0
        with self._state_lock:
            for row in self._state.get_all_rows():
                if row.verdict:
                    continue
                _set_unassessed_verdict(row, self._unassessed_basis_for(row))
                self._state.update_row(row)
                marked += 1
        if marked:
            logger.warning(
                "Run %s finished with %d row(s) without a verdict — marked "
                "insufficient_data",
                self._state.run_id,
                marked,
            )
        return marked

    def _execute_phase_2(self) -> None:
        """Phase 2: Checklist Verification (LLM) — per-document grouping, parallelized."""
        logger.info(
            "Executing Phase 2: Checklist Verification (per-document, parallel)"
        )
        self._state.current_phase = Phase.CHECKLIST_VERIFY.value

        doc_groups = self._state.group_rows_by_doc(Phase.CHECKLIST_VERIFY)
        if not doc_groups:
            self._notify_phase_complete(Phase.CHECKLIST_VERIFY)
            self._advance_global_phase(Phase.RISK_ASSESSMENT)
            return

        if self._budget_exceeded():
            # The rows go on with their Phase 1 evidence (SKIPPED: budget).
            self._pass_rows_through_skipped_phase(
                Phase.CHECKLIST_VERIFY, reason=_BUDGET_SKIP_REASON
            )
            self._notify_phase_complete(Phase.CHECKLIST_VERIFY)
            self._advance_global_phase(Phase.RISK_ASSESSMENT)
            return

        import concurrent.futures

        max_workers = min(self._compute_max_workers(4), len(doc_groups))

        def _verify_single_doc(doc_id: str, rows: list) -> tuple:
            result = run_checklist_verify_document(
                doc_id=doc_id,
                rows=rows,
                state=self._state,
                llm_completion_fn=self._llm_fn,
                model=self._model,
                run_id=self._state.run_id,
                lang=self._lang,
            )
            return (doc_id, rows, result)

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(_verify_single_doc, doc_id, rows): doc_id
                for doc_id, rows in doc_groups.items()
            }
            for future in concurrent.futures.as_completed(futures):
                doc_id = futures[future]
                try:
                    _, rows, result = future.result()
                    with self._state_lock:
                        for row in rows:
                            row.set_phase_result(Phase.CHECKLIST_VERIFY, result)
                            # Phase 2 only refines the Phase 1 evidence.  A
                            # FAILED verification (LLM error, budget) must not
                            # strand the row before Phase 3 — it would never
                            # get a verdict.  The row continues with its
                            # Phase 1 evidence; the FAILED result stays visible.
                            row.advance_to_next_phase()
                            self._state.update_row(row)
                        self._save_state()
                except Exception as e:
                    logger.error(f"Phase 2 failed for doc {doc_id}: {e}")
                    with self._state_lock:
                        for row in doc_groups.get(doc_id, []):
                            failed = PhaseResult(phase=Phase.CHECKLIST_VERIFY.value, status=PhaseStatus.FAILED.value, error=str(e))
                            row.set_phase_result(Phase.CHECKLIST_VERIFY, failed)
                            row.advance_to_next_phase()
                            self._state.update_row(row)
                        self._save_state()

        self._notify_phase_complete(Phase.CHECKLIST_VERIFY)
        self._advance_global_phase(Phase.RISK_ASSESSMENT)

    def _execute_phase_3(self) -> None:
        """Phase 3: Risk Assessment (rule engine, no LLM)."""
        logger.info("Executing Phase 3: Risk Assessment")
        self._state.current_phase = Phase.RISK_ASSESSMENT.value

        run_id = getattr(self._state, "run_id", None)

        # Group rows by document for SSE events (mirrors P4 pattern)
        doc_groups = self._state.group_rows_by_doc(Phase.RISK_ASSESSMENT)
        for doc_id, rows in doc_groups.items():
            doc_title = (
                rows[0].doc_title if rows and hasattr(rows[0], "doc_title") else ""
            )
            clause_ids = [r.clause_id for r in rows if hasattr(r, "clause_id")]

            # SSE: phase_3_start
            _emit_phase3_event(
                run_id,
                {
                    "type": "phase_3_start",
                    "phase": "risk_assessment",
                    "doc_id": doc_id,
                    "doc_title": doc_title,
                    "clause_ids": clause_ids,
                    "clause_count": len(rows),
                },
            )

            try:
                for row in rows:
                    _run_risk_assessment_row(row)
                    if row.get_phase_result(Phase.RISK_ASSESSMENT):
                        result = row.get_phase_result(Phase.RISK_ASSESSMENT)
                        if result and result.status == PhaseStatus.COMPLETED.value:
                            row.advance_to_next_phase()
                    self._state.update_row(row)

                # Collect results for SSE emit
                completed_results = []
                for row in rows:
                    pr = row.get_phase_result(Phase.RISK_ASSESSMENT)
                    if pr and pr.output:
                        completed_results.append(
                            {
                                "clause_id": getattr(row, "clause_id", ""),
                                "gap_severity": pr.output.get("gap_severity", ""),
                                "risk_level": pr.output.get("risk_level", ""),
                                "verdict": pr.output.get("verdict", ""),
                                "verdict_basis": pr.output.get("verdict_basis", ""),
                                "evidence_stats": pr.output.get("evidence_stats", {}),
                            }
                        )

                # SSE: phase_3_result
                _emit_phase3_event(
                    run_id,
                    {
                        "type": "phase_3_result",
                        "phase": "risk_assessment",
                        "doc_id": doc_id,
                        "doc_title": doc_title,
                        "clause_ids": clause_ids,
                        "risk_details": completed_results,
                        "clause_count": len(rows),
                    },
                )

            except Exception as e:
                # SSE: phase_3_error
                _emit_phase3_event(
                    run_id,
                    {
                        "type": "phase_3_error",
                        "phase": "risk_assessment",
                        "doc_id": doc_id,
                        "error": str(e)[:500],
                    },
                )

            self._save_state()

        self._notify_phase_complete(Phase.RISK_ASSESSMENT)
        self._advance_global_phase(Phase.REMEDIATION)
        self._save_state()

    def _execute_phase_4(self) -> None:
        """Phase 4: Remediation Suggestions (LLM) — per-document grouping, parallelized."""
        logger.info(
            "Executing Phase 4: Remediation Suggestions (per-document, parallel)"
        )
        self._state.current_phase = Phase.REMEDIATION.value

        doc_groups = self._state.group_rows_by_doc(Phase.REMEDIATION)
        if not doc_groups:
            self._notify_phase_complete(Phase.REMEDIATION)
            self._advance_global_phase(Phase.VERIFICATION)
            return

        if self._budget_exceeded():
            self._pass_rows_through_skipped_phase(
                Phase.REMEDIATION, reason=_BUDGET_SKIP_REASON
            )
            self._notify_phase_complete(Phase.REMEDIATION)
            self._advance_global_phase(Phase.VERIFICATION)
            return

        import concurrent.futures

        max_workers = min(self._compute_max_workers(4), len(doc_groups))

        def _remediate_single_doc(doc_id: str, rows: list) -> tuple:
            result = run_remediation_document(
                doc_id=doc_id,
                rows=rows,
                state=self._state,
                llm_completion_fn=self._llm_fn,
                model=self._model,
                run_id=self._state.run_id,
                lang=self._lang,
            )
            return (doc_id, rows, result)

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(_remediate_single_doc, doc_id, rows): doc_id
                for doc_id, rows in doc_groups.items()
            }
            for future in concurrent.futures.as_completed(futures):
                doc_id = futures[future]
                try:
                    _, rows, result = future.result()
                    with self._state_lock:
                        for row in rows:
                            # Per-row status: a row the reply gave no
                            # suggestion for is FAILED on its own
                            # (output["row_results"]), not COMPLETED-with-nothing.
                            row.set_phase_result(
                                Phase.REMEDIATION, _remediation_row_result(result, row)
                            )
                            # Every row advances, also when the suggestion
                            # could not be produced (FAILED).  A remediation
                            # suggestion is advice, not part of the verdict:
                            # the row keeps its FAILED Phase 4 result (shown in
                            # the report, and the row can be re-run from Phase
                            # 4) and still goes on to the cross-examination and
                            # the source check.  Left behind, it was stranded
                            # for the rest of the run, because the phase
                            # pointer moves on regardless — the same defect
                            # Phase 5 had.
                            row.advance_to_next_phase()
                            self._state.update_row(row)
                        self._save_state()
                except Exception as e:
                    logger.error(f"Phase 4 failed for doc {doc_id}: {e}")
                    with self._state_lock:
                        for row in doc_groups.get(doc_id, []):
                            failed = PhaseResult(phase=Phase.REMEDIATION.value, status=PhaseStatus.FAILED.value, error=str(e))
                            row.set_phase_result(Phase.REMEDIATION, _remediation_row_result(failed, row))
                            row.advance_to_next_phase()
                            self._state.update_row(row)
                        self._save_state()

        self._notify_phase_complete(Phase.REMEDIATION)
        self._advance_global_phase(Phase.VERIFICATION)

    def _execute_phase_5(self) -> None:
        """Phase 5: Independent Verification / Cross-examination (LLM) — per-document grouping.

        Parallelized: multiple document groups are processed concurrently via ThreadPoolExecutor.
        """
        logger.info(
            "Executing Phase 5: Independent Verification (per-document, parallel)"
        )
        self._state.current_phase = Phase.VERIFICATION.value

        doc_groups = self._state.group_rows_by_doc(Phase.VERIFICATION)

        if not doc_groups:
            self._notify_phase_complete(Phase.VERIFICATION)
            self._advance_global_phase(Phase.SOURCE_CHECK)
            return

        # Pre-flight budget check
        if self._budget_exceeded():
            logger.info("Phase 5 skipped: budget exceeded before start")
            self._pass_rows_through_skipped_phase(
                Phase.VERIFICATION, reason=_BUDGET_SKIP_REASON
            )
            self._notify_phase_complete(Phase.VERIFICATION)
            self._advance_global_phase(Phase.SOURCE_CHECK)
            return

        import concurrent.futures

        # Limit concurrency to avoid overwhelming LLM API
        max_workers = min(self._compute_max_workers(4), len(doc_groups))

        def _verify_single_doc(doc_id: str, rows: list) -> tuple:
            """Process one document group. Returns (doc_id, rows, result)."""
            result = run_verification_document(
                doc_id=doc_id,
                rows=rows,
                state=self._state,
                llm_completion_fn=self._llm_fn,
                model=self._model,
                selected_regulations=self._selected_regulations,
                run_id=self._state.run_id,
                lang=self._lang,
            )
            return (doc_id, rows, result)

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(_verify_single_doc, doc_id, rows): doc_id
                for doc_id, rows in doc_groups.items()
            }

            for future in concurrent.futures.as_completed(futures):
                doc_id = futures[future]
                try:
                    _, rows, result = future.result()
                    with self._state_lock:
                        for row in rows:
                            # The document result is FAILED as soon as ONE
                            # clause's debate failed; each row gets its own
                            # status.  Every row advances: a failed debate
                            # keeps the rule verdict, its Phase 5 result stays
                            # FAILED, and the run is never stuck at Phase 5.
                            row.set_phase_result(
                                Phase.VERIFICATION, _verification_row_result(result, row)
                            )
                            row.advance_to_next_phase()
                            self._state.update_row(row)
                        self._save_state()

                    for row in rows:
                        if (
                            self._on_row_complete
                            and row.overall_status == PhaseStatus.COMPLETED.value
                        ):
                            self._on_row_complete(row, self._state)
                except Exception as e:
                    logger.error(f"Phase 5 failed for doc {doc_id}: {e}")
                    with self._state_lock:
                        for row in doc_groups.get(doc_id, []):
                            failed = PhaseResult(phase=Phase.VERIFICATION.value, status=PhaseStatus.FAILED.value, error=str(e))
                            row.set_phase_result(Phase.VERIFICATION, failed)
                            row.advance_to_next_phase()
                            self._state.update_row(row)
                        self._save_state()

        # ── Step 2: Third-party QA audit of all completed debates ──
        logger.info(
            "Phase 5 Step 2: Running third-party QA audit on debate transcripts"
        )
        try:
            from src.analysis.verifier import run_qa_audit_document

            qa_audit_results = {}
            verified_doc_groups = {}
            for doc_id, rows in doc_groups.items():
                refreshed_rows = []
                for row in rows:
                    updated = self._state.get_row(row.row_id)
                    if updated:
                        refreshed_rows.append(updated)
                    else:
                        refreshed_rows.append(row)
                if any(
                    getattr(r, "verification_rounds", None)
                    and len(r.verification_rounds) > 0
                    for r in refreshed_rows
                ):
                    verified_doc_groups[doc_id] = refreshed_rows

            if verified_doc_groups and not self._budget_exceeded():
                qa_max_workers = min(self._compute_max_workers(4), len(verified_doc_groups))
                with concurrent.futures.ThreadPoolExecutor(
                    max_workers=qa_max_workers
                ) as qa_executor:
                    qa_futures = {
                        qa_executor.submit(
                            run_qa_audit_document,
                            doc_id=did,
                            rows=drows,
                            state=self._state,
                            llm_completion_fn=self._llm_fn,
                            model=self._model,
                            selected_regulations=self._selected_regulations,
                            run_id=self._state.run_id,
                            lang=self._lang,
                        ): did
                        for did, drows in verified_doc_groups.items()
                    }
                    for future in concurrent.futures.as_completed(qa_futures):
                        did = qa_futures[future]
                        try:
                            qa_result = future.result()
                            qa_audit_results[did] = qa_result
                            with self._state_lock:
                                for drow in verified_doc_groups[did]:
                                    self._state.update_row(drow)
                                self._save_state()
                        except Exception as qa_e:
                            logger.error(
                                f"Phase 5 Step 2 QA audit failed for doc {did}: {qa_e}"
                            )
                            # Counted as a failed audit (it used to vanish
                            # from the summary).
                            qa_audit_results[did] = {"failed": True, "error": str(qa_e)}

                # A failed audit ({failed: True, skipped: True, error}) or a
                # skipped one (no debates / budget: placeholder 0) has no real
                # score — leaving it in would pull the average towards 0.  Only
                # a numeric overall_score is averaged.
                scored = {
                    did: r
                    for did, r in qa_audit_results.items()
                    if isinstance(r, dict)
                    and not r.get("failed")
                    and not r.get("skipped")
                    and isinstance(r.get("overall_score"), (int, float))
                    and not isinstance(r.get("overall_score"), bool)
                }
                skipped_only = {
                    did
                    for did, r in qa_audit_results.items()
                    if isinstance(r, dict) and r.get("skipped") and not r.get("failed")
                }
                with self._state_lock:
                    self._state.qa_audit_summary = {
                        "total_documents": len(qa_audit_results),
                        "failed_documents": sorted(
                            set(qa_audit_results) - set(scored) - skipped_only
                        ),
                        "skipped_documents": sorted(skipped_only),
                        "document_scores": {
                            did: r.get("overall_score", 0) for did, r in scored.items()
                        },
                        # None = no document was scored (not a real 0).
                        "avg_score": (
                            sum(r.get("overall_score", 0) for r in scored.values())
                            / len(scored)
                            if scored
                            else None
                        ),
                        "details": qa_audit_results,
                    }
                    self._save_state()

            logger.info(
                f"Phase 5 Step 2 complete: {len(qa_audit_results)} documents audited"
            )
        except Exception as qa_global_err:
            logger.error(f"Phase 5 Step 2 failed globally: {qa_global_err}")

        self._notify_phase_complete(Phase.VERIFICATION)
        self._advance_global_phase(Phase.SOURCE_CHECK)

    def _execute_phase_6(self) -> None:
        """Phase 6: Source Verification (HTTP batch)."""
        logger.info("Executing Phase 6: Source Verification")
        self._state.current_phase = Phase.SOURCE_CHECK.value

        result = run_source_check(self._state, lang=self._lang, max_urls=500)

        # Phase 6 is global (not per-row), so advance all rows that are
        # still at SOURCE_CHECK — this marks them COMPLETED and makes
        # progress_percent reach 100%.
        with self._state_lock:
            for row in self._state.get_all_rows():
                if row.current_phase == Phase.SOURCE_CHECK.value:
                    row.set_phase_result(Phase.SOURCE_CHECK, result)
                    row.advance_to_next_phase()
                    self._state.update_row(row)

        self._notify_phase_complete(Phase.SOURCE_CHECK)
        self._save_state()

        logger.info(
            f"Phase 6 complete: {result.output.get('accessible', 0)} accessible, "
            f"{result.output.get('broken', 0)} broken URLs"
        )

    def _execute_row_phase(self, row: RowState, phase: Phase) -> None:
        """Execute a specific phase for a single row (used in single-row re-run)."""
        if phase == Phase.DATA_QUALITY:
            # Skip — data quality is global, not re-run per row
            row.advance_to_next_phase()
        elif phase == Phase.REFERENCE_MAPPING:
            # Re-run reference mapping for this row only
            from src.analysis.reference_mapper import (
                _extract_sections,
                _build_clause_keywords,
                _score_section_relevance,
            )

            phase_result = PhaseResult(
                phase=Phase.REFERENCE_MAPPING.value,
                started_at=time.time(),
            )
            try:
                from src.services.markdown_store_service import MarkdownStoreService

                service = MarkdownStoreService()
                doc_result = service.get_document(row.doc_id)
                content = (
                    doc_result.get("content", "")
                    if doc_result and doc_result.get("success")
                    else ""
                )
                sections = _extract_sections(content)
                clause_info = {
                    "title": row.clause_title,
                    "expected_evidence": row.expected_evidence,
                }
                keywords = _build_clause_keywords(row.clause_id, clause_info)
                candidates = []
                for section in sections:
                    score = _score_section_relevance(section, keywords)
                    if score > 0.1:
                        candidates.append(
                            {
                                "heading": section["heading"],
                                "level": section["level"],
                                "score": round(score, 3),
                                "text_preview": section["text"][:200],
                                "start_pos": section["start_pos"],
                                "text_length": section["text_length"],
                            }
                        )
                candidates.sort(key=lambda x: x["score"], reverse=True)
                candidates = candidates[:5]
                phase_result.status = PhaseStatus.COMPLETED.value
                phase_result.output = {
                    "candidate_sections": candidates,
                    "total_sections_in_doc": len(sections),
                }
            except Exception as e:
                phase_result.status = PhaseStatus.FAILED.value
                phase_result.error = str(e)
            phase_result.completed_at = time.time()
            row.set_phase_result(Phase.REFERENCE_MAPPING, phase_result)
            # As in run_reference_mapping: a failed mapping only loses the
            # section hints — the gap scan still reads the document.
            row.advance_to_next_phase()

        elif phase == Phase.GAP_SCAN:
            result = run_gap_scan_row(
                row, self._state, self._llm_fn, self._model, lang=self._lang
            )
            row.set_phase_result(Phase.GAP_SCAN, result)
            # FAILED is the hard stop handled by run_single_row; COMPLETED and
            # SKIPPED move on (Phase 3 judges a SKIPPED scan "not analysed").
            if result.status != PhaseStatus.FAILED.value:
                row.advance_to_next_phase()

        elif phase == Phase.CHECKLIST_VERIFY:
            result = run_checklist_verify_row(
                row, self._state, self._llm_fn, self._model, lang=self._lang
            )
            row.set_phase_result(Phase.CHECKLIST_VERIFY, result)
            # Same rule as _execute_phase_2: verification only refines the
            # evidence, so the row moves on whatever its outcome.
            row.advance_to_next_phase()

        elif phase == Phase.RISK_ASSESSMENT:
            _run_risk_assessment_row(row)
            result = row.get_phase_result(Phase.RISK_ASSESSMENT)
            if result and result.status == PhaseStatus.COMPLETED.value:
                row.advance_to_next_phase()

        elif phase == Phase.REMEDIATION:
            result = run_remediation_row(
                row, self._state, self._llm_fn, self._model, lang=self._lang
            )
            row.set_phase_result(Phase.REMEDIATION, result)
            # Same rule as _execute_phase_4: a suggestion is advice, not part of
            # the verdict — the row moves on whatever the outcome (a FAILED
            # result stays visible).  Not advancing left the row one phase
            # short at the end of the re-run, never COMPLETED.
            row.advance_to_next_phase()

        elif phase == Phase.VERIFICATION:
            result = run_verification_row(
                row,
                self._state,
                self._llm_fn,
                self._model,
                selected_regulations=self._selected_regulations,
                run_id=self._state.run_id,
                lang=self._lang,
            )
            row.set_phase_result(Phase.VERIFICATION, result)
            # Same rule as _execute_phase_5: a failed debate keeps the rule
            # verdict and the row moves on.
            row.advance_to_next_phase()

        elif phase == Phase.SOURCE_CHECK:
            # Source check is global, not per-row
            row.advance_to_next_phase()

    # ── Control helpers ──

    def _should_stop_after_phase(self) -> bool:
        """Check if pipeline should stop after current phase."""
        if self.is_paused:
            return True

        if self._budget_exceeded():
            self.pause(PauseReason.LLM_BUDGET_EXCEEDED)
            return True

        if self.mode == ExecutionMode.STEP_BY_STEP:
            self.pause(PauseReason.STEP_MODE_COMPLETE)
            return True

        return False

    def _skip_phase_in_mode(self, phase: Phase) -> bool:
        """Check if a phase should be skipped in current mode or by custom config.

        RISK_ONLY mode only runs: Phase 0, 0.5, 1, 3.
        Custom skip: user-selected phases stored in state.skipped_phases.
        """
        if phase.value in self._state.skipped_phases:
            return True
        if self.mode != ExecutionMode.RISK_ONLY:
            return False
        return phase in (
            Phase.CHECKLIST_VERIFY,
            Phase.REMEDIATION,
            Phase.VERIFICATION,
            Phase.SOURCE_CHECK,
        )

    def _phase_already_done(self, phase: Phase) -> bool:
        """Check if a phase has already been completed globally."""
        try:
            current_idx = PHASE_ORDER.index(Phase(self._state.current_phase))
            phase_idx = PHASE_ORDER.index(phase)
            return phase_idx < current_idx
        except (ValueError, IndexError):
            return False

    def _budget_exceeded(self) -> bool:
        """Check if LLM budget has been exceeded."""
        budget = self._state.get_budget()
        return budget.exceeded

    def _auto_check(self, name: str, phase: Phase, executed: set, check: Callable) -> bool:
        """Run an auto-pause check once per run, right after its phase.

        It runs when ``phase`` was executed in this call, or when ``phase`` is
        complete but the check never ran (a budget / user stop came first, or
        a run file from before the marker existed).  The names of the checks
        that ran are kept in ``run_metadata["checks_done"]``, so a run paused
        BY a check continues on the next call without pausing on the same
        finding again.  While the run is already pausing (user request) the
        check waits for the next call.

        Returns:
            True if the check paused the pipeline.
        """
        if self.is_paused:
            return False
        meta = self._state.run_metadata
        if not isinstance(meta, dict):
            meta = self._state.run_metadata = {}
        done = meta.get("checks_done")
        done = list(done) if isinstance(done, list) else []
        if phase not in executed and (name in done or not self._phase_already_done(phase)):
            return False
        if name not in done:
            meta["checks_done"] = done + [name]
            self._save_state()
        return check()

    def _check_critical_gaps(self) -> bool:
        """Check for critical gaps and auto-pause if in auto mode.

        Returns True if pipeline was paused.
        """
        if self.mode != ExecutionMode.AUTO_RUN:
            return False

        # Only assessed findings count: "insufficient data" / "not applicable"
        # rows carry no risk level and are never critical gaps.
        critical_rows = [
            r
            for r in self._state.get_all_rows()
            if r.risk_level == RiskLevel.IMMEDIATE_CORRECTION
            and r.verdict not in Verdict.UNASSESSED
        ]

        if critical_rows:
            logger.warning(f"Found {len(critical_rows)} critical gap(s) — auto-pausing")
            self.pause(PauseReason.CRITICAL_GAP)
            return True

        return False

    def _check_evidence_conflicts(self) -> bool:
        """Check for evidence conflicts and auto-pause if in auto mode.

        Returns True if pipeline was paused.
        """
        if self.mode != ExecutionMode.AUTO_RUN:
            return False

        flagged_rows = self._table.get_flagged_rows()

        if flagged_rows:
            logger.warning(
                f"Found {len(flagged_rows)} row(s) with evidence conflicts — auto-pausing"
            )
            self.pause(PauseReason.EVIDENCE_CONFLICT)
            return True

        return False

    def _check_all_evidence_missing(self) -> bool:
        """Post-Phase 1 sanity check: if ALL evidence items are 'not found',
        something is likely wrong (bad model, empty docs, prompt failure).

        Auto-pauses the pipeline so the user can investigate rather than
        wasting LLM tokens on subsequent phases that will produce empty results.

        Only evidence the model actually judged is counted.  Filler items the
        gap scan never assessed (``analysis_status`` "not_analyzed" /
        "analysis_failed"), rows that already carry a verdict before Phase 3
        (empty document, failed gap scan) and rows of documents classified as
        a blank template / conversion loss (where "nothing found" is expected
        and proves nothing) are ignored — they must not trigger this pause.

        Returns True if pipeline was paused.
        """
        rows = self._state.get_all_rows()
        rows_with_evidence = [
            r
            for r in rows
            if r.evidence_items
            and r.verdict is None
            and r.doc_content_status is None
        ]

        if not rows_with_evidence:
            # No evidence items at all — Phase 1 may have been skipped entirely
            return False

        total_items = 0
        found_items = 0
        for r in rows_with_evidence:
            for e_dict in r.evidence_items:
                ei = EvidenceItem.from_dict(e_dict)
                if not ei.found and ei.analysis_status in EvidenceStatus.UNASSESSED:
                    continue
                total_items += 1
                if ei.found:
                    found_items += 1

        if total_items == 0:
            return False

        if found_items == 0:
            logger.warning(
                "Phase 1 sanity check FAILED: 0/%d evidence items found across "
                "%d rows — auto-pausing. Possible causes: wrong model, empty docs, "
                "LLM prompt failure.",
                total_items,
                len(rows_with_evidence),
            )
            self.pause(PauseReason.ALL_EVIDENCE_MISSING)
            return True

        # Also warn (but don't pause) if found ratio is extremely low (< 5%)
        found_ratio = found_items / total_items
        if found_ratio < 0.05:
            logger.warning(
                "Phase 1 sanity check WARNING: only %d/%d (%.1f%%) evidence items found. "
                "Results may be unreliable.",
                found_items,
                total_items,
                found_ratio * 100,
            )

        return False

    def _advance_global_phase(self, next_phase: Phase) -> None:
        """Advance the global pipeline phase."""
        self._state.current_phase = next_phase.value
        self._state.updated_at = time.time()

    def _notify_phase_complete(self, phase: Phase) -> None:
        """Notify callback that a phase completed."""
        if self._on_phase_complete:
            self._on_phase_complete(phase, self._state)

    # ── State persistence ──

    def _save_state(self) -> None:
        """Save pipeline state to disk for crash recovery."""
        try:
            state_file = self._state_dir / f"{self._state.run_id}.json"
            self._state.save(state_file)
        except Exception as e:
            logger.error(f"Failed to save pipeline state: {e}")

    @classmethod
    def load_from_state(
        cls,
        state_path: Path,
        llm_completion_fn: Callable,
        model: str = "default",
        selected_regulations: list[str] | None = None,
        lang: Optional[str] = None,
        provider_is_local: Optional[bool] = None,
    ) -> "AnalysisPipeline":
        """Load a pipeline from a saved state file.

        The remaining phases must run with the run's own settings — they used
        to fall back to the constructor defaults (zh prompts, cloud
        parallelism, no country regulations).  Each setting left ``None`` is
        taken from the saved state, mirroring how ``run_pipeline_analysis``
        built the pipeline.

        Args:
            state_path: Path to the saved JSON state file
            llm_completion_fn: LLM completion function
            model: LLM model name
            selected_regulations: Country regulation IDs for multi-regulation
                cross-exam; ``None`` = ``state.selected_regulations``
                (``[]`` explicitly selects none).
            lang: Prompt / message language; ``None`` = the language stored
                in ``state.run_metadata["language"]`` (else "zh-TW").
            provider_is_local: Local (single-instance) provider → one worker
                per phase; ``None`` = ``state.run_metadata["is_local"]``.

        Returns:
            Resumed AnalysisPipeline
        """
        state = PipelineState.load(state_path)
        meta = state.run_metadata or {}
        if lang is None:
            lang = meta.get("language") or "zh-TW"
        if provider_is_local is None:
            provider_is_local = bool(meta.get("is_local", False))
        if selected_regulations is None:
            selected_regulations = list(state.selected_regulations or []) or None
        pipeline = cls(
            llm_completion_fn=llm_completion_fn,
            model=model,
            mode=ExecutionMode(state.mode),
            standard=state.standard,
            state_dir=state_path.parent,
            selected_regulations=selected_regulations,
            lang=lang,
            provider_is_local=bool(provider_is_local),
        )
        pipeline.initialize_from_state(state)
        return pipeline

    # ── Progress / reporting ──

    def progress(self) -> dict:
        """Get current pipeline progress summary."""
        return self._state.progress_summary()

    def get_comparison_table_summary(self) -> dict:
        """Get comparison table summary for reporting."""
        return self._table.summary()
