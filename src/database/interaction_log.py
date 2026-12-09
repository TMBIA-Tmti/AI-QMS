"""
AI-QMS — LLM Interaction Log
==============================

Captures and persists ALL LLM interactions from every pipeline phase,
enabling the deep analysis report to include full prompt/response data.

Each pipeline run gets its own interaction log file:
  data/interaction_logs/{run_id}_interactions.json

Unlike SSE events (which truncate responses to 2000 chars and are ephemeral),
this log captures FULL prompts and responses for offline review.

Phases captured:
  - Phase 1: Gap Scan (evidence search)
  - Phase 2: Checklist Verification
  - Phase 4: Remediation Suggestions
  - Phase 5: Cross-Examination (all rounds per clause)
"""

from __future__ import annotations

import glob
import json
import logging
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime
from pathlib import Path
from typing import Optional

from src.utils.safe_io import atomic_write_json

logger = logging.getLogger(__name__)

__all__ = ["InteractionLog", "get_interaction_log", "close_interaction_log"]


# ============================================================
# Interaction Log
# ============================================================


class InteractionLog:
    """Per-run LLM interaction log.

    Captures full prompt/response data for all pipeline phases.
    Thread-safe via lock.
    """

    LOG_DIR = Path("./data/interaction_logs")

    def __init__(self, run_id: str, *, readonly: bool = False):
        """``readonly=True``: only read.  Never creates the directory or a
        file, never renames a corrupt file, never redirects new entries; what
        cannot be read is reported through ``earlier_interactions_unavailable``
        / ``unreadable_files``.  ``log_interaction`` is refused."""
        self.run_id = run_id
        self.readonly = readonly
        self._lock = threading.Lock()
        if not readonly:
            self.LOG_DIR.mkdir(parents=True, exist_ok=True)
        self._file = self.LOG_DIR / f"{run_id}_interactions.json"
        self._interactions: list[dict] = []
        self._created_at = datetime.now().isoformat()
        # Entries that came from side files: shown, but never re-written into
        # the file this log saves to (they already live in their own file).
        self._foreign_ids: set[int] = set()
        self._next_index = 0
        # True when a stored file of this run could not be read, i.e. earlier
        # interactions are missing from this log.
        self.earlier_interactions_unavailable = False
        self.unreadable_files: list[str] = []

        # Load existing if resuming (also finds side files of an unreadable main)
        self._load_existing()
        self._merge_side_files()
        self._next_index = self._highest_index() + 1

    def _side_files(self) -> list[Path]:
        """``<run>_interactions.new-*.json`` — entries written while the main
        file could not be read.  (A ``.corrupt-<ts>`` file never matches.)"""
        stem = f"{self.run_id}_interactions"
        try:
            return sorted(self.LOG_DIR.glob(f"{glob.escape(stem)}.new-*.json"))
        except OSError:
            return []

    def _mark_unreadable(self, path: Path) -> None:
        self.earlier_interactions_unavailable = True
        self.unreadable_files.append(path.name)

    def _merge_side_files(self) -> None:
        """Append the entries of every side file, in timestamp order, behind
        the main file's entries.  Stored files are never rewritten: a stored id
        that is already taken only gets a suffix in memory."""
        extra: list[dict] = []
        for path in self._side_files():
            if path == self._file:
                continue  # this writer's own redirect target is saved from memory
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                items = data.get("interactions", []) if isinstance(data, dict) else None
                if not isinstance(items, list):
                    raise ValueError("not an interaction log (no 'interactions' list)")
            except (OSError, ValueError) as exc:
                logger.warning("Interaction side file %s could not be read: %s", path, exc)
                self._mark_unreadable(path)
                continue
            extra.extend(e for e in items if isinstance(e, dict))
        extra.sort(key=lambda e: str(e.get("timestamp") or ""))
        seen = {e.get("interaction_id") for e in self._interactions}
        for entry in extra:
            entry_id = entry.get("interaction_id")
            if entry_id in seen:
                n = 2
                while f"{entry_id}-{n}" in seen:
                    n += 1
                entry["interaction_id"] = f"{entry_id}-{n}"
            seen.add(entry.get("interaction_id"))
            self._interactions.append(entry)
            self._foreign_ids.add(id(entry))

    def _highest_index(self) -> int:
        """Highest ``_NNNN`` number among the loaded ids (-1 when none)."""
        highest = len(self._interactions) - 1
        for entry in self._interactions:
            match = re.search(r"_(\d+)(?:-\d+)?$", str(entry.get("interaction_id") or ""))
            if match:
                highest = max(highest, int(match.group(1)))
        return highest

    def _read_file(self) -> dict:
        with open(self._file, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or not isinstance(data.get("interactions", []), list):
            raise ValueError("not an interaction log (no 'interactions' list)")
        return data

    def _redirect_new_entries(self, reason: object) -> None:
        """Write new entries next to the unreadable original, never over it."""
        original = self._file
        self._file = original.with_name(
            f"{original.stem}.new-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.json"
        )
        logger.warning(
            "Interaction log %s could not be read (%s); new entries go to %s "
            "and the original is left untouched",
            original, reason, self._file,
        )

    def _load_existing(self) -> None:
        """Load a previous log of this run without ever replacing one that
        could not be read: an empty list followed by a save would have
        overwritten the whole history with one entry."""
        last_err: Exception | None = None
        for attempt in range(4):
            try:
                data = self._read_file()
            except FileNotFoundError:
                return
            except ValueError as exc:  # corrupt JSON / bad shape
                self._mark_unreadable(self._file)
                if self.readonly:
                    logger.warning(
                        "Interaction log %s is corrupt (%s); earlier interactions "
                        "are unavailable", self._file, exc,
                    )
                    return
                aside = self._file.with_name(
                    f"{self._file.name}.corrupt-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}"
                )
                try:
                    self._file.replace(aside)
                    logger.warning(
                        "Interaction log %s is corrupt (%s); moved it to %s and "
                        "started an empty log", self._file, exc, aside,
                    )
                except FileNotFoundError:
                    pass
                except OSError as move_err:
                    self._redirect_new_entries(f"corrupt: {exc}; not moved: {move_err}")
                return
            except OSError as exc:  # e.g. a Windows replace race
                last_err = exc
                time.sleep(0.2)
                continue
            self._interactions = data.get("interactions", [])
            self._created_at = data.get("created_at", self._created_at)
            return
        self._mark_unreadable(self._file)
        if self.readonly:
            logger.warning(
                "Interaction log %s could not be read (%s); earlier interactions "
                "are unavailable", self._file, last_err,
            )
            return
        self._redirect_new_entries(last_err)

    def _save(self) -> None:
        """Save log to disk atomically."""
        own = [e for e in self._interactions if id(e) not in self._foreign_ids]
        data = {
            "run_id": self.run_id,
            "created_at": self._created_at,
            "updated_at": datetime.now().isoformat(),
            "interaction_count": len(own),
            "interactions": own,
        }
        atomic_write_json(self._file, data)

    def log_interaction(
        self,
        *,
        phase: str,
        phase_label: str,
        doc_id: str = "",
        doc_title: str = "",
        clause_id: str = "",
        clause_title: str = "",
        # LLM call details
        system_prompt: str = "",
        user_prompt: str = "",
        llm_response: str = "",
        parsed_response: dict | list | None = None,
        # Metadata
        model: str = "",
        usage: dict | None = None,
        duration_seconds: float = 0.0,
        # Context
        round_number: int = 0,
        role: str = "",  # "analyzer" | "verifier" | ""
        extra: dict | None = None,
    ) -> None:
        """Log a single LLM interaction.

        Args:
            phase: Phase enum value (e.g., "gap_scan", "verification")
            phase_label: Human-readable phase name (e.g., "Phase 1 - Gap Scan")
            doc_id: Document ID
            doc_title: Document title
            clause_id: Clause ID (for per-clause phases)
            clause_title: Clause title
            system_prompt: Full system prompt sent to LLM
            user_prompt: Full user prompt sent to LLM
            llm_response: Full raw LLM response text
            parsed_response: Parsed structured response (dict/list)
            model: LLM model name
            usage: Token usage dict
            duration_seconds: LLM call duration
            round_number: Round number (for cross-examination)
            role: Role in cross-examination (analyzer/verifier)
            extra: Additional context data
        """
        if self.readonly:
            raise RuntimeError("interaction log opened read-only")
        with self._lock:
            index = self._next_index
            self._next_index += 1
        entry = {
            "interaction_id": f"{self.run_id}_{index:04d}",
            "timestamp": datetime.now().isoformat(),
            "phase": phase,
            "phase_label": phase_label,
            "doc_id": doc_id,
            "doc_title": doc_title,
            "clause_id": clause_id,
            "clause_title": clause_title,
            "system_prompt": system_prompt,
            "user_prompt": user_prompt,
            "llm_response": llm_response,
            "parsed_response": parsed_response,
            "model": model,
            "usage": usage or {},
            "duration_seconds": duration_seconds,
            "round_number": round_number,
            "role": role,
            "extra": extra or {},
        }

        with self._lock:
            self._interactions.append(entry)
            # Save after each interaction for crash resilience
            try:
                self._save()
            except Exception as e:
                logger.warning(f"Failed to save interaction log: {e}")

    def get_interactions(self, phase: str = "") -> list[dict]:
        """Get all interactions, optionally filtered by phase."""
        if not phase:
            return list(self._interactions)
        return [i for i in self._interactions if i.get("phase") == phase]

    def get_interactions_by_clause(self, clause_id: str) -> list[dict]:
        """Get all interactions for a specific clause."""
        return [i for i in self._interactions if i.get("clause_id") == clause_id]

    def get_phase_summary(self) -> dict:
        """Get summary counts per phase."""
        summary: dict[str, dict] = {}
        for i in self._interactions:
            phase = i.get("phase", "unknown")
            if phase not in summary:
                summary[phase] = {
                    "count": 0,
                    "total_tokens": 0,
                    "phase_label": i.get("phase_label", phase),
                }
            summary[phase]["count"] += 1
            usage = i.get("usage", {})
            summary[phase]["total_tokens"] += usage.get("total_tokens", 0)
        return summary

    def to_dict(self) -> dict:
        """Full log as dict (for API responses)."""
        result = {
            "run_id": self.run_id,
            "created_at": self._created_at,
            "interaction_count": len(self._interactions),
            "phase_summary": self.get_phase_summary(),
            "interactions": self._interactions,
        }
        if self.earlier_interactions_unavailable:
            result["earlier_interactions_unavailable"] = True
            result["unreadable_files"] = list(self.unreadable_files)
        return result

    @property
    def interaction_count(self) -> int:
        return len(self._interactions)


# ============================================================
# Module-level cache of active logs
# ============================================================

# Every cached log holds the run's full prompts and responses.  The cache used
# to keep every run the process had ever logged, so memory only grew.  It is
# now least-recently-used and bounded; a run's log is also dropped when the
# run finishes (close_interaction_log).  An evicted log loses nothing: every
# interaction is already on disk and get_interaction_log reloads it.
MAX_ACTIVE_LOGS = 8

_active_logs: "OrderedDict[str, InteractionLog]" = OrderedDict()
_logs_lock = threading.Lock()


def get_interaction_log(run_id: str) -> InteractionLog:
    """Get or create an InteractionLog for a run_id."""
    with _logs_lock:
        log = _active_logs.get(run_id)
        if log is None:
            log = InteractionLog(run_id)
            _active_logs[run_id] = log
        _active_logs.move_to_end(run_id)
        while len(_active_logs) > MAX_ACTIVE_LOGS:
            _active_logs.popitem(last=False)
        return log


def close_interaction_log(run_id: str) -> bool:
    """Drop a finished run's log from the in-memory cache.

    Call when a pipeline run ends (completed, paused or failed).  The file on
    disk is untouched.  Returns True when a cached log was dropped.
    """
    with _logs_lock:
        return _active_logs.pop(run_id, None) is not None


def load_interaction_log(run_id: str) -> Optional[InteractionLog]:
    """Load an existing interaction log from disk (read-only).

    Never renames, creates or redirects a file (``readonly=True``): a GET must
    not change the disk or move a file away under a live writer.  Side files
    (``*.new-*.json``) of the run are merged; ``earlier_interactions_unavailable``
    tells the caller when a stored file could not be read.

    Returns None if no log file exists for the run_id.
    """
    log_file = InteractionLog.LOG_DIR / f"{run_id}_interactions.json"
    stem = f"{run_id}_interactions"
    try:
        has_side = any(InteractionLog.LOG_DIR.glob(f"{glob.escape(stem)}.new-*.json"))
    except OSError:
        has_side = False
    if log_file.exists() or has_side:
        return InteractionLog(run_id, readonly=True)
    return None
