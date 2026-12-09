"""
AI-QMS — Report API (Phase D)
==============================

REST API endpoints for the interactive compliance report page.
Mounted on the Chainlit FastAPI app at /api/report/...

Endpoints:
  GET  /api/report/runs                        — List all pipeline runs
  GET  /api/report/{run_id}                    — Get full report data
  GET  /api/report/{run_id}/summary            — Get summary statistics
  GET  /api/report/{run_id}/rows               — Get rows with filters
  GET  /api/report/{run_id}/row/{row_id}       — Get single row detail
  POST /api/report/{run_id}/row/{row_id}/override  — RA override verdict
  POST /api/report/{run_id}/row/{row_id}/note      — Add clause note
  POST /api/report/{run_id}/row/{row_id}/restore   — Restore LLM original
  POST /api/report/{run_id}/row/{row_id}/rerun     — Reset row for re-run
  GET  /api/report/{run_id}/row/{row_id}/history   — Get version history
  GET  /api/report/{run_id}/export/{format}        — Export Word/Excel
  GET  /api/report/crossref/regulations            — List available regulations
  GET  /api/report/crossref/table                  — Cross-reference table
  GET  /api/report/crossref/questions              — Cross-exam questions
  GET  /api/report/standards/list                  — List supplemental standards
  POST /api/report/standards/applicable            — Determine applicable standards
  POST /api/report/standards/adjust                — Adjust standard-to-clause mapping
  GET  /api/report/{run_id}/stream                 — SSE cross-examination events
  POST /api/report/{run_id}/inject                 — Human message injection
  POST /api/report/{run_id}/pause                  — Pause cross-examination
  POST /api/report/{run_id}/resume                 — Resume cross-examination
  POST /api/report/crossref/mdsap-verify            — Toggle MDSAP verification
  POST /api/report/resume-trigger               — Signal Chainlit to auto-resume a run
  GET  /api/report/crossref/mdsap-verify            — Get MDSAP verification state
  GET  /api/report/daily-audit/history               — List daily audit records
  POST /api/report/daily-audit/run                   — Trigger daily audit
  GET  /api/report/daily-audit/meta-review           — Get latest 10-day meta review
  POST /api/report/daily-audit/meta-review           — Trigger 10-day meta review
  GET  /api/report/daily-audit/history/{id}/export   — Export audit record Word/Excel
  GET  /api/report/daily-audit/export/{fmt}          — Export latest audit Word/Excel
  GET  /api/report/daily-audit/meta-review/export    — Export meta review Word/Excel
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import threading
import weakref
from collections import defaultdict, deque
from html import escape
from pathlib import Path
from typing import Optional

from src.utils.safe_io import safe_save_binary

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from fastapi.responses import (
    JSONResponse,
    FileResponse,
    HTMLResponse,
    StreamingResponse,
)

from src.analysis.state import Phase
from src.analysis.comparison_table import ComparisonTable
from src.database.audit_log import ImmutableAuditLog
from src.analysis.risk_matrix import (
    RISK_LEVEL_DISPLAY,
    VERDICT_DISPLAY,
    Verdict,
    RiskLevel,
    assess_risk,
    verdict_to_risk,
)

logger = logging.getLogger(__name__)

__all__ = ["report_router", "REPORT_STATIC_DIR"]

# Static files directory for report HTML/JS/CSS
REPORT_STATIC_DIR = Path(__file__).parent.parent.parent / "report_ui"

# Pipeline state storage directory
_PIPELINE_DIR = Path("data/analysis_pipeline")


# ============================================================
# Access control for every /api/report route (developer feedback item 10)
# ============================================================
#
# The router below is created with ``dependencies=[Depends(_require_report_access)]``
# so EVERY route — present and future — passes one gate before its handler
# runs.  Handlers must not re-implement the check: the identity the gate
# resolved is stashed on ``request.state.report_user`` and
# ``_resolve_authenticated_user()`` returns it from there (no second token
# validation), so the write handlers keep attributing their audit records.
#
# 1. Is login required at all?  ``_report_auth_required()`` is the ONLY place
#    that decides.  It reads ``src.config.AUTH_ENABLED`` — computed once at
#    start-up by ``config._auth_effectively_enabled()`` (QMS_AUTH_ENABLED
#    override, otherwise "at least one account exists"), i.e. the very value
#    src/chainlit_app/app.py uses to decide whether to install
#    ``password_auth_callback``.  It is looked up per request (attribute, not
#    an import-time copy) but deliberately NOT recomputed per request:
#      * accounts created while the process runs: Chainlit shows no login page
#        until restart, so demanding a login here would lock every user out of
#        the report with no way to obtain a session;
#      * credential store emptied, unreadable or caught mid-write (load_users()
#        raises AuthStoreCorruptError; config fails closed, i.e. AUTH_ENABLED
#        stays True at start-up): recomputing could silently switch the report
#        API to anonymous access while the chat UI still demands login.
#    One switch for the login page and the API => they can never disagree.
#    Switch off (no account exists yet, or QMS_AUTH_ENABLED=false): every route
#    is open and writes are attributed to "anonymous" — the documented
#    standalone mode, chosen here on purpose, not by accident.
#
# 2. Route classes (derived from method + path template by
#    ``_classify_report_route`` so a new route is classified automatically):
#
#    class  | routes                                       | requirement when auth is on
#    -------+----------------------------------------------+-------------------------------------
#    page   | GET /page/{run_id}, GET /latest (browser     | login; unauthenticated -> 303 /login
#           | navigation) and any HTMLResponse route       |
#    read   | every other GET: JSON data, SSE              | login, any role; unauthenticated ->
#           | /{run_id}/stream, /static/{filename}, i18n   | 401 {"detail": "Authentication required"}
#    export | GET .../export/... (hands out the whole      | login + "export" permission
#           | report, writes a file under data/exports)    |
#    write  | every POST / PUT / PATCH / DELETE            | login + a write-class permission
#
#    Roles/permissions come from config.PERMISSIONS (admin, auditor, editor,
#    viewer).  Write-class permissions are the ones that change data (upload,
#    delete, create_capa, close_capa, manage_users): admin, auditor and editor
#    may use state-changing routes, "viewer" (no permission at all) is
#    read-only; exports need "export" (viewer has none).  A session whose role
#    is missing or unknown gets read access only.  Role refused -> 403.  No role
#    check when the switch is off (there is no verified role to check).
#
#    Every 401 carries ``WWW-Authenticate`` and the fixed detail
#    "Authentication required" (contract with the report page JS, WP-I).  The
#    page's static assets sit behind the same gate: the login flow never needs
#    them (/login is Chainlit's SPA, served from Chainlit's own /assets), and a
#    browser that can open the page already holds the session cookie.  The
#    EventSource used for /{run_id}/stream sends same-origin cookies, so SSE
#    works for a logged-in browser without extra headers.

_REPORT_PREFIX = "/api/report"

_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# Browser-navigation routes: an unauthenticated visitor is redirected to the
# login page instead of receiving a JSON 401.
_REPORT_PAGE_PATHS = frozenset(
    {
        f"{_REPORT_PREFIX}/page/{{run_id}}",
        f"{_REPORT_PREFIX}/latest",
    }
)

# config.PERMISSIONS entries that change data.  "export" and "view_all_audits"
# are read-type permissions and do NOT grant access to state-changing routes.
_WRITE_CLASS_PERMISSIONS = frozenset(
    {"upload", "delete", "create_capa", "close_capa", "manage_users"}
)
_EXPORT_PERMISSION = "export"

_AUTH_REQUIRED_DETAIL = "Authentication required"
_WWW_AUTHENTICATE = 'Bearer realm="ai-qms-report"'


def _report_auth_required() -> bool:
    """THE switch: does the report API require a logged-in user? (see above)."""
    from src import config as _cfg

    return bool(_cfg.AUTH_ENABLED)


def _classify_report_route(method: str, path: str, response_class=None) -> str:
    """Access class of a route: ``"page"``, ``"read"``, ``"export"`` or ``"write"``."""
    if (method or "").upper() in _WRITE_METHODS:
        return "write"
    if path in _REPORT_PAGE_PATHS or response_class is HTMLResponse:
        return "page"
    if "/export/" in (path or ""):
        return "export"
    return "read"


def _role_permissions(role: str) -> frozenset:
    """Permissions ``config.PERMISSIONS`` grants ``role`` (empty for unknown roles)."""
    from src import config as _cfg

    return frozenset(_cfg.PERMISSIONS.get(role or "", ()) or ())


def _role_allows(access_class: str, role: str) -> bool:
    """Role rule of the table above (only applied while auth is on)."""
    if access_class == "write":
        return bool(_role_permissions(role) & _WRITE_CLASS_PERMISSIONS)
    if access_class == "export":
        return _EXPORT_PERMISSION in _role_permissions(role)
    return True


def _login_redirect_url(request: Request) -> str:
    """Chainlit's login page, honouring a reverse-proxy root path."""
    root = (request.scope.get("root_path") or "").rstrip("/")
    return f"{root}/login"


def _refuse_cross_site_write(request: Request) -> None:
    """403 for a write whose ``Origin`` is another site than the request's host.

    ``request.json()`` parses a ``text/plain`` body, so a foreign web page can
    POST here without a CORS preflight (and, with no accounts configured,
    without any cookie).  A browser always sends ``Origin`` on such a write;
    requests without the header (curl, scripts, tests) are unaffected.
    """
    if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return
    origin = request.headers.get("origin")
    if origin is None:
        return
    from urllib.parse import urlsplit

    origin_host = (urlsplit(origin).netloc or "").lower()
    allowed = {
        h.strip().lower()
        for h in (
            request.headers.get("host", ""),
            *request.headers.get("x-forwarded-host", "").split(","),
        )
        if h.strip()
    }
    if origin_host and origin_host in allowed:
        return
    logger.warning("Report API %s refused: cross-site Origin", request.method)
    raise HTTPException(status_code=403, detail="cross-site request refused")


async def _require_report_access(request: Request) -> None:
    """Router-level dependency: authenticate and authorise every request.

    Resolves the caller once, stores ``(user_id, role)`` on
    ``request.state.report_user`` and enforces the route-class table above.
    """
    route = request.scope.get("route")
    access = _classify_report_route(
        request.method,
        getattr(route, "path", "") or request.url.path,
        getattr(route, "response_class", None),
    )
    try:
        identity = _resolve_authenticated_user(request)
    except HTTPException as exc:
        if exc.status_code != 401:
            raise  # e.g. 503 when Chainlit's auth module is unavailable
        if access == "page":
            raise HTTPException(
                status_code=303,
                detail=_AUTH_REQUIRED_DETAIL,
                headers={"Location": _login_redirect_url(request)},
            )
        www_auth = (
            _WWW_AUTHENTICATE
            if exc.detail == _AUTH_REQUIRED_DETAIL  # no token at all
            else f'{_WWW_AUTHENTICATE}, error="invalid_token"'  # bad / expired token
        )
        raise HTTPException(
            status_code=401,
            detail=_AUTH_REQUIRED_DETAIL,
            headers={"WWW-Authenticate": www_auth},
        )

    request.state.report_user = identity
    _refuse_cross_site_write(request)
    if _report_auth_required() and not _role_allows(access, identity[1]):
        logger.warning(
            "Report API %s %s refused for user '%s' (role '%s', class %s)",
            request.method,
            getattr(route, "path", request.url.path),
            identity[0],
            identity[1],
            access,
        )
        raise HTTPException(
            status_code=403, detail="Insufficient permissions for this action"
        )


# FastAPI router — the dependency applies to every route registered on it.
report_router = APIRouter(
    prefix=_REPORT_PREFIX,
    tags=["report"],
    dependencies=[Depends(_require_report_access)],
)

# Default language when no user preference is recorded.
from src.chainlit_app.lang_config import DEFAULT_LANG, display_region as _display_region_fn


# ── Phoenix tracing helper ──


def _phoenix_report_span(name: str, attributes: dict = None):
    """Create a Phoenix span for report API operations.

    Falls back to no-op if Phoenix is not available.
    """
    try:
        from src.chainlit_app.app import phoenix_span

        return phoenix_span(name, profile="Main Agent", attributes=attributes)
    except (ImportError, Exception):
        from contextlib import nullcontext

        return nullcontext()


# ============================================================
# Helpers
# ============================================================


# Ids taken from the URL become file names (data/analysis_pipeline/<run_id>.json,
# <run_id>_interactions.json, daily-audit feedback/<feedback_id>.json).  Starlette
# keeps "/" out of a path parameter but not "\" — a path separator on Windows —
# so "..\\..\\x" would leave the directory.  Only this charset is accepted.  It
# is deliberately wider than the generated "run_<12 hex>" shape: the bundled
# demo run ("demo") and existing test fixtures ("run_test_*") use other names,
# and the charset alone already rules out traversal (no dot, no separator).
_SAFE_ID_RE = re.compile(r"[A-Za-z0-9_\-]{1,128}")
# Windows device names: "NUL.json" opens the NUL device, not a file.
_WINDOWS_DEVICE_RE = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])", re.IGNORECASE)


def _require_safe_id(value: str, what: str = "id") -> str:
    """Return ``value`` if it is a safe file-name id, else raise HTTP 400."""
    if (
        not isinstance(value, str)
        or not _SAFE_ID_RE.fullmatch(value)
        or _WINDOWS_DEVICE_RE.fullmatch(value)
    ):
        raise HTTPException(status_code=400, detail=f"Invalid {what} format")
    return value


def _load_table_sync(run_id: str) -> ComparisonTable:
    """Synchronous inner loader with retry — call via run_in_executor only."""
    import time as _time
    _require_safe_id(run_id, "run_id")
    filepath = _PIPELINE_DIR / f"{run_id}.json"
    if not filepath.exists():
        raise FileNotFoundError(run_id)
    last_exc = None
    for attempt in range(3):
        try:
            return ComparisonTable.load(run_id, _PIPELINE_DIR)
        except Exception as e:
            last_exc = e
            if attempt < 2:
                _time.sleep(0.3 * (attempt + 1))
    raise RuntimeError(f"Failed after 3 attempts: {last_exc}")


async def _load_table(run_id: str) -> ComparisonTable:
    """Load a comparison table by run_id. Raises 400/404/500 if invalid/not found/failed."""
    import asyncio
    _require_safe_id(run_id, "run_id")
    try:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, _load_table_sync, run_id)
    except HTTPException:
        raise
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")
    except Exception as e:
        logger.error(f"Failed to load pipeline state {run_id}: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


def _save_table(table: ComparisonTable) -> None:
    """Save the comparison table back to disk."""
    try:
        table.save()
    except Exception as e:
        logger.error(f"Failed to save pipeline state: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


def _internal_error(exc: BaseException) -> HTTPException:
    """Log ``exc`` with its traceback and return a generic HTTP 500.

    ``detail=str(e)`` sent file paths, SQL and provider messages to the
    browser; the details stay in the server log.
    """
    logger.error("Report API request failed", exc_info=exc)
    return HTTPException(status_code=500, detail="Internal server error")


# ── Serialised writes to one run (RA override / note / restore / evidence / rerun)
#
# Every RA write reads the WHOLE run file, changes one row and writes the whole
# file back.  Two writes to different rows of one run, run concurrently, made
# the later save silently drop the earlier change while the audit log already
# recorded it.  Each run id therefore has a lock, held across load → change →
# audit → save; the work runs in a worker thread (``asyncio.to_thread``) so
# neither the file IO nor the lock wait blocks the event loop.
# Held weakly: an entry lives only while some thread holds / waits on the lock
# (``with _run_write_lock(id):`` keeps it alive), so ids of runs that do not
# exist cannot grow the registry, and the same id still maps to ONE lock object
# for as long as anyone uses it.
_run_write_locks: "weakref.WeakValueDictionary[str, threading.Lock]" = (
    weakref.WeakValueDictionary()
)
_run_write_locks_guard = threading.Lock()

_RUN_IN_PROGRESS_DETAIL = "Run in progress — pause it or wait until it finishes"


def _run_write_lock(run_id: str) -> threading.Lock:
    with _run_write_locks_guard:
        lock = _run_write_locks.get(run_id)
        if lock is None:
            lock = _run_write_locks[run_id] = threading.Lock()
        return lock


def _run_in_progress(run_id: str) -> bool:
    """True while a pipeline IN THIS PROCESS is executing ``run_id``.

    Such a pipeline holds the run in memory and saves it again later, which
    would overwrite an RA change made meanwhile.  Signals used (both are set
    and cleared by the running code, so a crashed run — whose stored status
    stays "running" — remains editable):
      * ``llm_providers`` active-run registry: ``AnalysisPipeline.run()``
        registers its run id for the whole call (start, resume);
      * this module's pause/resume control registry
        (``register_pipeline_control`` / ``unregister_pipeline_control``).
    """
    try:
        from src import llm_providers as _lp

        lock = getattr(_lp, "_active_runs_lock", None)
        active = getattr(_lp, "_active_runs", None)
        if lock is not None and active is not None:
            with lock:
                if run_id in active:
                    return True
    except Exception:  # registry unavailable: fall back to the local one
        pass
    with _pipeline_controls_lock:
        return run_id in _pipeline_controls


def _write_run_sync(run_id: str, apply):
    """Load → change → audit → save one run under its lock (worker thread).

    ``apply(table)`` changes the loaded table in memory (it may raise
    HTTPException, e.g. 404 for an unknown row) and returns ``(audit, result)``:
    ``audit`` = keyword arguments for :func:`_audit_report_write`, ``result`` =
    what the handler returns.  The audit record is written before the save
    (no change reaches disk without its record); if the save then fails, a
    ``<action>_NOT_SAVED`` record says so, so log and state never disagree.
    """
    with _run_write_lock(run_id):
        if _run_in_progress(run_id):
            raise HTTPException(status_code=409, detail=_RUN_IN_PROGRESS_DETAIL)
        try:
            table = _load_table_sync(run_id)  # re-read inside the lock
        except HTTPException:
            raise
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")
        except Exception as e:
            logger.error(f"Failed to load pipeline state {run_id}: {e}")
            raise HTTPException(status_code=500, detail="Internal server error")

        audit, result = apply(table)
        _audit_report_write(**audit)
        try:
            _save_table(table)
        except HTTPException:
            try:
                _audit_report_write(
                    **{
                        **audit,
                        "action": f"{audit['action']}_NOT_SAVED",
                        "extra": {
                            **(audit.get("extra") or {}),
                            "failure": "pipeline state could not be saved; the change was not applied",
                        },
                    }
                )
            except HTTPException:
                pass  # already logged by _audit_report_write
            raise
        return result


async def _write_run(run_id: str, apply):
    """Coroutine front of :func:`_write_run_sync` (validated id, worker thread)."""
    _require_safe_id(run_id, "run_id")
    return await asyncio.to_thread(_write_run_sync, run_id, apply)


def _build_interactions_from_state(rows) -> list[dict]:
    """Synthesize interaction log entries from raw RowState objects.

    Used as fallback for runs that predate the log_interaction() instrumentation.
    Reconstructs P1/P2/P4/P5 content from evidence_items, verification_rounds,
    remediation_suggestion, and phase_results stored in each RowState.
    """
    import dataclasses
    from collections import defaultdict

    # Convert RowState objects to dicts if needed
    raw: list[dict] = []
    for r in rows:
        if dataclasses.is_dataclass(r) and not isinstance(r, type):
            raw.append(dataclasses.asdict(r))
        elif isinstance(r, dict):
            raw.append(r)

    interactions: list[dict] = []

    # Group rows by (doc_id, doc_title)
    doc_groups: dict[tuple, list[dict]] = defaultdict(list)
    for r in raw:
        key = (r.get("doc_id", ""), r.get("doc_title", ""))
        doc_groups[key].append(r)

    # ── P1: gap_scan — one entry per doc_id ──
    for (doc_id, doc_title), group in doc_groups.items():
        all_evidence: list[dict] = []
        usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        model = ""
        for r in group:
            all_evidence.extend(r.get("evidence_items") or [])
            pr1 = (r.get("phase_results") or {}).get("phase_1") or {}
            if pr1.get("llm_usage"):
                for k in usage:
                    usage[k] += pr1["llm_usage"].get(k, 0)
            if not model and pr1.get("llm_model"):
                model = pr1["llm_model"]

        found = sum(1 for e in all_evidence if e.get("found"))
        not_found = len(all_evidence) - found
        inadequate = sum(1 for e in all_evidence if e.get("is_inadequate"))

        lines: list[str] = []
        for e in all_evidence:
            status = "✓" if e.get("found") else "✗"
            if e.get("is_inadequate"):
                status = "△"
            lines.append(f"{status} {e.get('evidence_name', '')}")
            if e.get("source_section"):
                lines.append(f"   Section: {e['source_section']}")
            if e.get("source_quote"):
                lines.append(f"   Quote: {e['source_quote'][:300]}")
            if e.get("llm_reasoning"):
                lines.append(f"   Reason: {e['llm_reasoning'][:300]}")

        interactions.append({
            "phase": "gap_scan",
            "doc_id": doc_id,
            "doc_title": doc_title,
            "llm_response": "\n".join(lines) if lines else "(No evidence data)",
            "usage": usage,
            "model": model,
            "extra": {"evidence_summary": {"found": found, "not_found": not_found, "inadequate": inadequate}},
        })

    # ── P2: checklist_verify — one entry per doc_id ──
    for (doc_id, doc_title), group in doc_groups.items():
        p2_rows = [r for r in group if (r.get("phase_results") or {}).get("phase_2", {}).get("status") == "completed"]
        if not p2_rows:
            continue
        usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        model = ""
        lines = []
        for r in p2_rows:
            pr2 = (r.get("phase_results") or {}).get("phase_2") or {}
            if pr2.get("llm_usage"):
                for k in usage:
                    usage[k] += pr2["llm_usage"].get(k, 0)
            if not model and pr2.get("llm_model"):
                model = pr2["llm_model"]
            cid = r.get("clause_id", "")
            ctitle = r.get("clause_title", "")
            lines.append(f"[{cid} {ctitle}]")
            for e in r.get("evidence_items") or []:
                s = "✓" if e.get("found") else ("△" if e.get("is_inadequate") else "✗")
                lines.append(f"  {s} {e.get('evidence_name', '')}: {e.get('source_section', '')}")
        interactions.append({
            "phase": "checklist_verify",
            "doc_id": doc_id,
            "doc_title": doc_title,
            "llm_response": "\n".join(lines) if lines else "(Checklist verification completed)",
            "usage": usage,
            "model": model,
        })

    # ── P4: remediation — one entry per doc_id ──
    for (doc_id, doc_title), group in doc_groups.items():
        p4_rows = [r for r in group if r.get("remediation_suggestion")]
        if not p4_rows:
            continue
        usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        model = ""
        lines = []
        for r in p4_rows:
            pr4 = (r.get("phase_results") or {}).get("phase_4") or {}
            if pr4.get("llm_usage"):
                for k in usage:
                    usage[k] += pr4["llm_usage"].get(k, 0)
            if not model and pr4.get("llm_model"):
                model = pr4["llm_model"]
            cid = r.get("clause_id", "")
            ctitle = r.get("clause_title", "")
            lines.append(f"[{cid} {ctitle}]")
            if r.get("remediation_suggestion"):
                lines.append(f"  改善建議: {r['remediation_suggestion']}")
            if r.get("remediation_regulation_cite"):
                lines.append(f"  法規引用: {r['remediation_regulation_cite']}")
        interactions.append({
            "phase": "remediation",
            "doc_id": doc_id,
            "doc_title": doc_title,
            "llm_response": "\n".join(lines) if lines else "(Remediation completed)",
            "usage": usage,
            "model": model,
        })

    # ── P5: verification — one entry per clause×doc per round per role ──
    for r in raw:
        vr = r.get("verification_rounds") or []
        if not vr:
            continue
        clause_id = r.get("clause_id", "")
        clause_title = r.get("clause_title", "")
        doc_id = r.get("doc_id", "")
        model = ((r.get("phase_results") or {}).get("phase_5") or {}).get("llm_model", "")
        for rnd in vr:
            round_num = rnd.get("round", 0)
            analyzer_data = rnd.get("analyzer") or {}
            if analyzer_data:
                interactions.append({
                    "phase": "verification",
                    "clause_id": clause_id,
                    "clause_title": clause_title,
                    "doc_id": doc_id,
                    "round_number": round_num,
                    "role": "analyzer",
                    "llm_response": "",
                    "parsed_response": analyzer_data,
                    "model": model,
                })
            verifier_data = rnd.get("verifier") or {}
            if verifier_data:
                interactions.append({
                    "phase": "verification",
                    "clause_id": clause_id,
                    "clause_title": clause_title,
                    "doc_id": doc_id,
                    "round_number": round_num,
                    "role": "verifier",
                    "llm_response": "",
                    "parsed_response": verifier_data,
                    "extra": {"agreement_level": verifier_data.get("agreement_level", "")},
                    "model": model,
                })

    return interactions


def _checklist_key(row_dict: dict) -> str:
    """Key of a row's clause in TODAY's checklist.

    The checklist was renumbered to the ISO 13485:2016 clause numbers
    (2026-12).  Runs stored before that keep their old clause ids — history is
    never rewritten — and their rows carry ``checklist_numbering: None``.  Some
    old ids still exist today with a different meaning (old "4.2.3" was
    document control, which is "4.2.4" now), so a stored id must be translated
    before it is looked up; it is still *displayed* as stored.

    A dict that does not carry the field at all is taken as current: only data
    that says it is legacy is translated.
    """
    clause_id = str(row_dict.get("clause_id") or "")
    if "checklist_numbering" not in row_dict:
        return clause_id
    try:
        from src.analysis.clause_numbering import checklist_key_for

        return checklist_key_for(clause_id, row_dict.get("checklist_numbering"))
    except Exception:
        return clause_id


def _enrich_clause_titles(row_dict: dict) -> None:
    """Add clause_title_en and clause_title_ja fields by looking up the ISO 13485 checklist."""
    try:
        from src.analysis.compliance_rules import ISO_13485_CHECKLIST
        info = ISO_13485_CHECKLIST.get(_checklist_key(row_dict), {})
        if not row_dict.get("clause_title_en"):
            row_dict["clause_title_en"] = info.get("title_en", "")
        if not row_dict.get("clause_title_ja"):
            row_dict["clause_title_ja"] = info.get("title_ja", "")
    except Exception:
        pass


def _row_to_api(row_dict: dict) -> dict:
    """Enrich a flat row dict with display labels for the frontend."""
    verdict = row_dict.get("verdict")
    risk = row_dict.get("risk_level")

    v_disp = VERDICT_DISPLAY.get(verdict or "", {})
    r_disp = RISK_LEVEL_DISPLAY.get(risk or "", {})

    row_dict["verdict_icon"] = v_disp.get("icon", "")
    row_dict["verdict_label_zh"] = v_disp.get("label_zh", verdict or "")
    row_dict["verdict_label_en"] = v_disp.get("label_en", verdict or "")
    row_dict["verdict_label_ja"] = v_disp.get("label_ja", verdict or "")
    row_dict["risk_icon"] = r_disp.get("icon", "")
    row_dict["risk_label_zh"] = r_disp.get("label_zh", risk or "")
    row_dict["risk_label_en"] = r_disp.get("label_en", risk or "")
    row_dict["risk_label_ja"] = r_disp.get("label_ja", risk or "")
    row_dict["risk_action_zh"] = r_disp.get("action_zh", "")

    # The id to use for any lookup in today's checklist (clause questions,
    # titles).  Equals ``clause_id`` for runs in the current numbering.
    row_dict["checklist_clause_id"] = _checklist_key(row_dict)

    _enrich_clause_titles(row_dict)

    return row_dict


# ============================================================
# Report page serving
# ============================================================


@report_router.get("/page/{run_id}", response_class=HTMLResponse)
async def serve_report_page(run_id: str):
    """Serve the report HTML page for a specific run.

    Special alias: run_id='latest' resolves to the most recent pipeline run.
    """
    if run_id == "latest":
        runs = ComparisonTable.list_runs(_PIPELINE_DIR)
        if not runs:
            raise HTTPException(status_code=404, detail="No pipeline runs found")
        run_id = runs[0].get("run_id", "")
        if not run_id:
            raise HTTPException(status_code=404, detail="No valid run_id found")

    _require_safe_id(run_id, "run_id")  # fullmatch: re.match + "$" let "\n" through

    html_path = REPORT_STATIC_DIR / "report.html"
    if not html_path.exists():
        raise HTTPException(status_code=404, detail="Report page not found")

    # Verify run exists
    filepath = _PIPELINE_DIR / f"{run_id}.json"
    if not filepath.exists():
        raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")

    # Read and inject run_id into the HTML template
    html_content = html_path.read_text(encoding="utf-8")
    html_content = html_content.replace("{{RUN_ID}}", escape(run_id))
    return HTMLResponse(content=html_content)


@report_router.get("/static/{filename}")
async def serve_report_static(filename: str):
    """Serve static files (JS, CSS) for the report page."""
    allowed_extensions = {".js", ".css", ".svg", ".png", ".ico"}
    ext = Path(filename).suffix.lower()
    if ext not in allowed_extensions:
        raise HTTPException(status_code=403, detail="File type not allowed")

    filepath = REPORT_STATIC_DIR / filename
    filepath = filepath.resolve()
    # Containment check on path components, not string prefixes: the old
    # str.startswith() test let "..\\report_ui_old\\x.js" through (a sibling
    # directory whose name merely starts with "report_ui"); on Windows "\" is a
    # separator that Starlette leaves inside the {filename} parameter.
    if not filepath.is_relative_to(REPORT_STATIC_DIR.resolve()):
        raise HTTPException(status_code=403, detail="Access denied")
    if not filepath.is_file():
        raise HTTPException(status_code=404, detail=f"File not found: {filename}")

    content_types = {
        ".js": "application/javascript",
        ".css": "text/css",
        ".svg": "image/svg+xml",
        ".png": "image/png",
        ".ico": "image/x-icon",
    }
    return FileResponse(
        filepath,
        media_type=content_types.get(ext, "application/octet-stream"),
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


# ============================================================
# API Endpoints — Read
# ============================================================


@report_router.get("/runs")
async def list_runs():
    """List all saved pipeline runs."""
    runs = ComparisonTable.list_runs(_PIPELINE_DIR)
    return JSONResponse(content={"runs": runs})


@report_router.get("/latest")
async def redirect_to_latest_run():
    """Redirect to the most recent pipeline run's report page.

    Finds the newest run_*.json file and redirects to /api/report/page/{run_id}.
    Returns 404 if no runs exist.
    """
    runs = ComparisonTable.list_runs(_PIPELINE_DIR)
    if not runs:
        raise HTTPException(status_code=404, detail="No pipeline runs found")

    # Runs are sorted by modified time (newest first) by list_runs()
    latest_run_id = runs[0].get("run_id", "")
    if not latest_run_id:
        raise HTTPException(status_code=404, detail="No valid run_id found")

    from starlette.responses import RedirectResponse

    return RedirectResponse(url=f"/api/report/page/{latest_run_id}")


# ============================================================
# Cross-Reference Comparison API
# ============================================================


def _get_cross_ref_modules():
    """Lazy import cross-reference modules to avoid circular imports."""
    from src.analysis.compliance_rules import (
        ISO_13485_CHECKLIST,
        get_all_regulations,
        get_regulation,
        get_overlap_analysis,
        generate_cross_exam_questions,
        MappingStatus,
    )

    return {
        "ISO_13485_CHECKLIST": ISO_13485_CHECKLIST,
        "get_all_regulations": get_all_regulations,
        "get_regulation": get_regulation,
        "get_overlap_analysis": get_overlap_analysis,
        "generate_cross_exam_questions": generate_cross_exam_questions,
        "MappingStatus": MappingStatus,
    }


@report_router.get("/crossref/regulations")
async def list_regulations():
    """List all available regulations (predefined + crawled) for country selector."""
    mods = _get_cross_ref_modules()
    all_regs = mods["get_all_regulations"]()

    regulations = []
    for reg_id, profile in all_regs.items():
        iso_mapped_count = len(profile.iso_mapped)
        unique_count = len(profile.unique_requirements)

        # Count statuses
        status_counts = defaultdict(int)
        for cm in profile.iso_mapped.values():
            status_counts[cm.status.value] += 1

        regulations.append(
            {
                "regulation_id": reg_id,
                "name_en": profile.name_en,
                "name_zh": profile.name_zh,
                "country": profile.country,
                "country_name_en": profile.country_name_en,
                "country_name_zh": profile.country_name_zh,
                "source": profile.source,
                "source_url": profile.source_url,
                "last_updated": profile.last_updated,
                "effective_date": profile.effective_date,
                "iso_mapped_count": iso_mapped_count,
                "unique_requirements_count": unique_count,
                "status_counts": dict(status_counts),
            }
        )

    # Determine which regulations match the user's selected regions
    try:
        from src.storage.regulatory_storage import get_regulatory_config
        from src.analysis.compliance_rules import get_profile_ids_for_regions
        config = get_regulatory_config()
        if config.has_config():
            _sel_regions = config.get_selected_regions()
            _sel_ids = set(get_profile_ids_for_regions(list(_sel_regions)))
        else:
            _sel_ids = {r["regulation_id"] for r in regulations}  # all selected if no config
    except Exception:
        _sel_ids = {r["regulation_id"] for r in regulations}

    for reg in regulations:
        reg["is_user_selected"] = reg["regulation_id"] in _sel_ids

    failed_regions = []
    try:
        crawl_results_path = Path("data") / "regulatory_crawl_results.json"
        if crawl_results_path.exists():
            with open(crawl_results_path, "r", encoding="utf-8") as f:
                crawl_data = json.load(f)
            available_profile_regions_zh = {
                p.country_name_zh for p in all_regs.values() if p.country_name_zh
            }
            available_profile_regions_en = {
                p.country_name_en.lower() for p in all_regs.values() if p.country_name_en
            }
            for cr in crawl_data.get("results", []):
                if cr.get("crawl_status") != "success":
                    region = cr.get("region", "")
                    region_zh = region.split(" (")[0] if " (" in region else region
                    region_en = (
                        region.split("(")[-1].rstrip(")").lower()
                        if "(" in region
                        else ""
                    )
                    has_profile = (
                        region_zh in available_profile_regions_zh
                        or (region_en and region_en in available_profile_regions_en)
                    )
                    if not has_profile:
                        failed_regions.append(
                            {
                                "region": region,
                                "agency": cr.get("agency", ""),
                                "reason": cr.get("failure_reason", "未知錯誤"),
                                "url": cr.get("url", ""),
                            }
                        )
    except Exception:
        pass

    # Build country-grouped view: one entry per country, merging all agencies
    _countries: dict[str, dict] = {}
    for reg in regulations:
        cc = reg.get("country") or "XX"
        if cc not in _countries:
            _countries[cc] = {
                "country": cc,
                "country_name_en": reg.get("country_name_en", ""),
                "country_name_zh": reg.get("country_name_zh", ""),
                "regulation_ids": [],
                "agencies": [],
                "total_iso_mapped": 0,
                "total_unique": 0,
                "total_full": 0,
                "total_exceeds": 0,
                "is_user_selected": False,
                "last_updated": reg.get("last_updated", ""),
            }
        country_entry = _countries[cc]
        country_entry["regulation_ids"].append(reg["regulation_id"])
        country_entry["agencies"].append({
            "regulation_id": reg["regulation_id"],
            "name_en": reg.get("name_en", ""),
            "name_zh": reg.get("name_zh", ""),
            "source_url": reg.get("source_url", ""),
        })
        country_entry["total_iso_mapped"] += reg.get("iso_mapped_count", 0)
        country_entry["total_unique"] += reg.get("unique_requirements_count", 0)
        sc = reg.get("status_counts", {})
        country_entry["total_full"] += sc.get("full", 0)
        country_entry["total_exceeds"] += sc.get("exceeds", 0)
        if reg.get("is_user_selected"):
            country_entry["is_user_selected"] = True

    countries = list(_countries.values())

    return JSONResponse(
        content={
            "regulations": regulations,
            "countries": countries,
            "failed_regions": failed_regions,
        }
    )


def _pick_clause_title(clause_info: dict, lang: str) -> str:
    """Return the clause title in the appropriate language."""
    if lang.startswith("ja"):
        return clause_info.get("title_ja") or clause_info.get("title", "")
    elif lang.startswith("zh"):
        return clause_info.get("title", "")
    else:  # en and all other languages -> English
        return clause_info.get("title_en") or clause_info.get("title", "")


@report_router.get("/crossref/unique-requirements")
async def get_unique_requirements(
    regulations: str = Query(
        ..., description="Comma-separated regulation IDs, e.g. EU_MDR,QMSR"
    ),
    lang: str = Query(default="zh-TW", description="UI language code"),
):
    """Return full unique_requirements with audit questions for selected regulations.

    Lightweight alternative to /crossref/table — skips the ISO clause matrix
    and returns only the country-specific unique requirements and within-clause
    deltas needed to render the question preview panel.
    """
    mods = _get_cross_ref_modules()
    reg_ids = [r.strip() for r in regulations.split(",") if r.strip()]
    if not reg_ids:
        raise HTTPException(status_code=400, detail="No regulations specified")

    all_regs = mods["get_all_regulations"]()
    result = {}

    for rid in reg_ids:
        profile = all_regs.get(rid)
        if not profile:
            continue

        is_zh = lang.startswith("zh")
        is_ja = lang.startswith("ja")

        unique_reqs = []
        for req in profile.unique_requirements:
            q_text = (
                (req.audit_question_zh or req.audit_question_en) if is_zh
                else (req.audit_question_en or req.audit_question_zh) if not is_ja
                else (req.audit_question_en or req.audit_question_zh)
            )
            title = (
                (req.title_zh or req.title_en) if is_zh
                else req.title_en or req.title_zh
            )
            unique_reqs.append({
                "req_id": req.req_id,
                "regulation_ref": req.regulation_ref,
                "title": title,
                "title_en": req.title_en,
                "title_zh": req.title_zh,
                "audit_impact": req.audit_impact,
                "audit_question": q_text,
                "audit_question_en": req.audit_question_en,
                "audit_question_zh": req.audit_question_zh,
                "expected_evidence": req.expected_evidence or [],
                "related_iso_clauses": req.related_iso_clauses or [],
                "rationale_en": req.rationale_en,
                "rationale_zh": req.rationale_zh,
                "is_within_clause_delta": getattr(req, "is_within_clause_delta", False),
                "within_clause_delta_vs_iso": getattr(req, "within_clause_delta_vs_iso", ""),
            })

        # Collect within-clause deltas from iso_mapped
        within_clause_deltas = []
        for clause_id, cm in profile.iso_mapped.items():
            deltas = getattr(cm, "within_clause_deltas", None) or []
            for delta in deltas:
                if isinstance(delta, dict):
                    within_clause_deltas.append({
                        "iso_clause": clause_id,
                        **delta,
                    })

        result[rid] = {
            "regulation_id": rid,
            "name_en": profile.name_en,
            "name_zh": profile.name_zh,
            "country": profile.country,
            "country_name_en": profile.country_name_en,
            "country_name_zh": profile.country_name_zh,
            "unique_requirements": unique_reqs,
            "within_clause_deltas": within_clause_deltas,
        }

    return JSONResponse(content={"regulations": result})


@report_router.get("/crossref/table")
async def get_crossref_table(
    regulations: str = Query(
        ..., description="Comma-separated regulation IDs, e.g. QMSR,EU_MDR,TFDA"
    ),
    lang: str = Query(
        default="zh-TW", description="UI language code, e.g. en-US, ja-JP, zh-TW"
    ),
):
    """Get the full cross-reference comparison table.

    Returns ISO 13485 clauses as rows, with each selected regulation's
    mapping status, rationale, method, and confidence.
    Also returns unique requirements (delta items) per regulation.
    """
    mods = _get_cross_ref_modules()
    reg_ids = [r.strip() for r in regulations.split(",") if r.strip()]

    if not reg_ids:
        raise HTTPException(status_code=400, detail="No regulations specified")

    # Validate regulation IDs
    all_regs = mods["get_all_regulations"]()
    for rid in reg_ids:
        if rid not in all_regs:
            raise HTTPException(status_code=404, detail=f"Regulation '{rid}' not found")

    # Build cross-reference rows from ISO 13485 checklist
    checklist = mods["ISO_13485_CHECKLIST"]
    rows = []

    for clause_id, clause_info in checklist.items():
        row = {
            "clause_id": clause_id,
            "clause_title": _pick_clause_title(clause_info, lang),
            "clause_title_en": clause_info.get("title_en", ""),
            "clause_title_ja": clause_info.get("title_ja", ""),
            "audit_impact": clause_info.get("audit_impact", ""),
            "regulations": {},
        }

        for rid in reg_ids:
            analysis = mods["get_overlap_analysis"](rid, clause_id)
            profile = all_regs[rid]

            # Flatten: mapping details are nested inside analysis["mapping"]
            mapping = analysis.get("mapping") or {}
            reg_data = {
                "status": analysis.get("status", "na"),
                "is_delta": analysis.get("is_delta", False),
                "regulation_ref": mapping.get("regulation_ref", ""),
                "rationale_en": mapping.get("rationale_en", ""),
                "rationale_zh": mapping.get("rationale_zh", ""),
                "method": mapping.get("method", ""),
                "confidence": mapping.get("confidence", 0.0),
                "notes": mapping.get("notes", ""),
                "original_text": mapping.get("original_text", ""),
                "original_lang": mapping.get("original_lang", ""),
                "english_translation": mapping.get("english_translation", ""),
                "semantic_note": mapping.get("semantic_note", ""),
                "delta_items": analysis.get("delta_items", []),
            }
            row["regulations"][rid] = reg_data

        rows.append(row)

    # Collect unique requirements (delta) per regulation
    unique_reqs = {}
    for rid in reg_ids:
        profile = all_regs[rid]
        reqs = []
        for req in profile.unique_requirements:
            reqs.append(
                {
                    "req_id": req.req_id,
                    "regulation_ref": req.regulation_ref,
                    "title_en": req.title_en,
                    "title_zh": req.title_zh,
                    "requirement_en": req.requirement_en,
                    "requirement_zh": req.requirement_zh,
                    "related_iso_clauses": req.related_iso_clauses,
                    "audit_impact": req.audit_impact,
                    "audit_question_en": req.audit_question_en,
                    "audit_question_zh": req.audit_question_zh,
                    "expected_evidence": req.expected_evidence,
                    "rationale_en": req.rationale_en,
                    "rationale_zh": req.rationale_zh,
                    "method": req.method.value
                    if hasattr(req.method, "value")
                    else str(req.method),
                    "confidence": req.confidence,
                    "original_text": req.original_text,
                    "original_lang": req.original_lang,
                    "english_translation": req.english_translation,
                    "semantic_note": req.semantic_note,
                }
            )
        unique_reqs[rid] = reqs

    # Regulation metadata for the header
    reg_meta = {}
    for rid in reg_ids:
        p = all_regs[rid]
        reg_meta[rid] = {
            "name_en": p.name_en,
            "name_zh": p.name_zh,
            "country": p.country,
            "country_name_en": p.country_name_en,
            "country_name_zh": p.country_name_zh,
            "source": p.source,
            "effective_date": p.effective_date,
        }

    return JSONResponse(
        content={
            "regulation_ids": reg_ids,
            "regulation_meta": reg_meta,
            "iso_clause_count": len(checklist),
            "rows": rows,
            "unique_requirements": unique_reqs,
        }
    )


@report_router.get("/crossref/clause-questions")
async def get_clause_questions(
    clause_id: str = Query(..., description="ISO 13485 clause ID, e.g. 8.2.3"),
    lang: str = Query("en-US", description="UI language code"),
):
    """Return all static audit questions for a single ISO 13485 clause.

    Used by the HTML detail modal to display the full 7-question pool
    and highlight which one was selected (Side A rotation).
    """
    from src.analysis.compliance_rules import ISO_13485_CHECKLIST
    from src.chainlit_app.lang_config import lang_key as _lk
    lk = _lk(lang)
    clause_info = ISO_13485_CHECKLIST.get(clause_id)
    if not clause_info:
        raise HTTPException(status_code=404, detail=f"Clause '{clause_id}' not found")

    if lk == "ja":
        questions = clause_info.get("audit_questions_ja") or []
        single = clause_info.get("audit_question_ja", "")
        if not questions and not single:
            questions = clause_info.get("audit_questions_en") or []
            single = clause_info.get("audit_question_en", "")
    elif lk == "en":
        questions = clause_info.get("audit_questions_en") or []
        single = clause_info.get("audit_question_en", "")
    else:
        questions = clause_info.get("audit_questions") or []
        single = clause_info.get("audit_question", "")

    if not questions and single:
        questions = [single]

    return JSONResponse(content={
        "clause_id": clause_id,
        "lang": lang,
        "total": len(questions),
        "questions": questions,
    })


@report_router.get("/crossref/questions")
async def get_crossref_questions(
    doc_id: str = Query(..., description="Document ID, e.g. QP-852"),
    doc_title: str = Query("", description="Document title"),
    baseline_clause: str = Query(
        "", description="Primary ISO 13485 clause, e.g. 8.5.2"
    ),
    regulations: str = Query(..., description="Comma-separated regulation IDs"),
    doc_content_summary: str = Query("", description="Brief document content summary"),
):
    """Generate cross-examination questions for a specific document.

    Returns prioritized questions: delta (highest) > exceeds > overlap.
    """
    mods = _get_cross_ref_modules()
    reg_ids = [r.strip() for r in regulations.split(",") if r.strip()]

    if not reg_ids:
        raise HTTPException(status_code=400, detail="No regulations specified")

    questions = mods["generate_cross_exam_questions"](
        doc_id=doc_id,
        doc_title=doc_title,
        baseline_clause=baseline_clause,
        selected_regulations=reg_ids,
        doc_content_summary=doc_content_summary,
    )

    return JSONResponse(
        content={
            "doc_id": doc_id,
            "baseline_clause": baseline_clause,
            "selected_regulations": reg_ids,
            "total_questions": len(questions),
            "questions": questions,
        }
    )


# ============================================================
# Cross-Reference Validation Report Endpoints
# ============================================================


@report_router.get("/crossref/validation")
async def get_crossref_validation(
    regulations: str = "QMSR,EU_MDR,TFDA",
    lang: str = "zh-en",
):
    """Generate a static 3-country × ISO 13485 cross-reference validation report.

    No LLM calls — pure Python data assembly from predefined regulation profiles.

    Args:
        regulations: Comma-separated regulation IDs (default: all 3)
        lang: Language mode: 'zh-en' (default), 'local' (add native text), 'zh-only'
    """
    from src.analysis.crossref_report import (
        generate_crossref_validation_report,
        format_crossref_report_markdown,
    )

    reg_ids = [r.strip() for r in regulations.split(",") if r.strip()]
    report = generate_crossref_validation_report(reg_ids)

    return JSONResponse(
        content={
            "report": report,
            "markdown": format_crossref_report_markdown(report, language_mode=lang),
        }
    )


# ============================================================
# User Language & Regulation Upload Reminders
# ============================================================


@report_router.get("/user/language")
async def get_user_language():
    """Get the current user's language setting from Chainlit user_settings.

    Returns the language code (e.g., 'zh-TW', 'en-US', 'ja-JP').
    The crossref table uses this to set the default display language.
    """
    try:
        from src.utils.user_settings import load_user_settings, _LANGUAGE_PATH
        import json as _json

        settings = load_user_settings()
        language = settings.get("language", "")
        if not language:
            # Settings may have expired (90s TTL); fall back to TTL-free language file.
            if _LANGUAGE_PATH.exists():
                with open(_LANGUAGE_PATH, "r", encoding="utf-8") as _f:
                    language = _json.load(_f).get("language", DEFAULT_LANG)
            else:
                language = DEFAULT_LANG
    except Exception:
        language = DEFAULT_LANG
    return JSONResponse(content={"language": language})


@report_router.get("/i18n/translations/{lang_code}")
async def get_report_translations(lang_code: str):
    """Serve locale translations for the report HTML page.

    Returns the full locale JSON for lang_code, falling back to DEFAULT_LANG.
    The JS report page fetches this instead of using a static TRANSLATIONS dict.
    """
    import json as _json2
    locales_dir = Path(__file__).parent.parent / "chainlit_app" / "locales"

    # lang_code becomes a file name: on Windows "..\\..\\data\\x" would read any
    # JSON file on the drive.  Anything that is not a BCP-47-like tag falls back
    # to the default language, exactly like an unknown language does.
    if not re.fullmatch(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8}){0,2}", lang_code or ""):
        lang_code = DEFAULT_LANG

    # Normalize: zh-CN maps to zh-TW for report (Traditional Chinese as default)
    if lang_code.startswith("zh") and lang_code != "zh-TW":
        lang_code = "zh-TW"

    locale_file = locales_dir / f"{lang_code}.json"
    if not locale_file.exists():
        # Fall back to DEFAULT_LANG
        locale_file = locales_dir / f"{DEFAULT_LANG}.json"

    if not locale_file.exists():
        return {}

    try:
        # Always load en-US as base so missing keys fall back to English
        base: dict = {}
        base_file = locales_dir / f"{DEFAULT_LANG}.json"
        if base_file.exists():
            with open(base_file, "r", encoding="utf-8") as f:
                base = _json2.load(f)

        target: dict = {}
        if locale_file.exists() and locale_file != base_file:
            with open(locale_file, "r", encoding="utf-8") as f:
                target = _json2.load(f)

        merged = {**base, **target}
        # Filter out _commands.* keys — those are for Chainlit command matching, not UI display
        translations = {k: v for k, v in merged.items() if not k.startswith("_commands.")}
        return translations
    except Exception:
        return {}


@report_router.get("/crossref/upload-reminders")
async def get_regulation_upload_reminders():
    """Get list of regulations that need user-uploaded full text.

    Similar to ISO 13485: when official regulation text cannot be
    auto-retrieved, the system reminds the user to upload it.
    Applies to all 7 countries (US, EU, TW, CA, JP, BR, AU).
    """
    try:
        from src.storage.mdsap_markdown_storage import get_mdsap_markdown_store

        store = get_mdsap_markdown_store()
        reminders = store.get_upload_reminders()
        all_status = store.list_all_regulations()
        return JSONResponse(
            content={
                "reminders": reminders,
                "regulations": all_status,
                "total_countries": len(all_status),
                "needs_upload_count": len(reminders),
            }
        )
    except ImportError:
        return JSONResponse(
            content={
                "reminders": [],
                "regulations": [],
                "total_countries": 0,
                "needs_upload_count": 0,
                "error": "mdsap_markdown_storage module not available",
            }
        )
    except Exception as e:
        logger.error(f"Failed to get upload reminders: {e}")
        return JSONResponse(
            content={
                "reminders": [],
                "regulations": [],
                "total_countries": 0,
                "needs_upload_count": 0,
                "error": str(e),
            }
        )


@report_router.post("/crossref/upload-regulation")
async def upload_regulation_text(request: Request):
    """Upload full regulation text for a specific country.

    Body JSON:
        regulation_id: str (e.g., 'PMDA', 'ANVISA')
        filename: str (original filename)
        content: str (full Markdown/text content)
    """
    try:
        body = await request.json()
        regulation_id = body.get("regulation_id", "")
        filename = body.get("filename", "")
        content = body.get("content", "")

        if not regulation_id or not content:
            raise HTTPException(
                status_code=400, detail="regulation_id and content are required"
            )

        # The uploaded text becomes the regulatory baseline of later analyses,
        # so the upload is attributed like the RA writes (before persisting).
        user_id, role = _resolve_authenticated_user(request)
        _audit_report_write(
            action="REPORT_REGULATION_UPLOAD",
            run_id="crossref",
            row_id=str(regulation_id),
            user_id=user_id,
            role=role,
            before={},
            after={"filename": filename, "content_chars": len(str(content))},
        )

        from src.storage.mdsap_markdown_storage import get_mdsap_markdown_store

        store = get_mdsap_markdown_store()
        result = store.save_uploaded_regulation(regulation_id, filename, content)

        if result.get("success"):
            return JSONResponse(content=result)
        else:
            raise HTTPException(
                status_code=400, detail=result.get("error", "Upload failed")
            )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to upload regulation: {e}")
        raise _internal_error(e)


# ============================================================
# Supplemental Standards API Endpoints
# ============================================================


def _get_standards_modules():
    """Lazy import supplemental standards to avoid circular imports."""
    from src.analysis.compliance_rules import (
        get_all_standards,
        get_standard,
        get_applicable_standards,
        adjust_standard_clause_mapping,
        ProductProfile,
        StandardCategory,
    )

    return {
        "get_all_standards": get_all_standards,
        "get_standard": get_standard,
        "get_applicable_standards": get_applicable_standards,
        "adjust_standard_clause_mapping": adjust_standard_clause_mapping,
        "ProductProfile": ProductProfile,
        "StandardCategory": StandardCategory,
    }


@report_router.get("/standards/list")
async def list_supplemental_standards():
    """List all available supplemental standards.

    Returns all predefined standards with their categories,
    detection keywords, ISO 13485 clause links, and regulatory references.
    """
    mods = _get_standards_modules()
    all_stds = mods["get_all_standards"]()

    standards = []
    for std_id, std in all_stds.items():
        standards.append(
            {
                "standard_id": std.standard_id,
                "name_en": std.name_en,
                "name_zh": std.name_zh,
                "category": std.category.value,
                "version": std.version,
                "is_universal": std.is_universal,
                "primary_iso_clauses": std.primary_iso_clauses,
                "clause_links": [
                    {
                        "standard_clause": cl.standard_clause,
                        "iso_13485_clause": cl.iso_13485_clause,
                        "relationship": cl.relationship,
                        "description_en": cl.description_en,
                        "description_zh": cl.description_zh,
                    }
                    for cl in std.clause_links
                ],
                "regulatory_references": std.regulatory_references,
                "audit_questions": std.audit_questions,
                "detection_keywords_en": std.detection_keywords_en,
                "detection_keywords_zh": std.detection_keywords_zh,
            }
        )

    return JSONResponse(content={"standards": standards})


@report_router.post("/standards/applicable")
async def get_applicable_standards_endpoint(request: Request):
    """Determine which supplemental standards apply based on product profile.

    Accepts a JSON body with product characteristics:
    {
        "has_software": true/false,
        "has_electrical": true/false,
        "is_implantable": true/false,
        "is_sterile": true/false,
        "sterilization_method": "eo"/"radiation"/"steam"/"",
        "has_biological_contact": true/false,
        "user_confirmed_standards": ["ISO_14971", ...],
        "user_rejected_standards": [...],
        "detected_standard_refs": ["ISO 14971", "IEC 62304", ...],
        "uploaded_standard_files": ["ISO_11135.pdf", ...]
    }

    Returns applicable standards list with ISO 13485 clause mappings.
    """
    mods = _get_standards_modules()
    body = await request.json()

    # Build ProductProfile from request body
    ProfileCls = mods["ProductProfile"]
    profile = ProfileCls(
        has_software=(
            body.get("has_software", False),
            body.get("has_software_confidence", 0.5),
            body.get("has_software_source", "user_manual"),
        ),
        has_electrical=(
            body.get("has_electrical", False),
            body.get("has_electrical_confidence", 0.5),
            body.get("has_electrical_source", "user_manual"),
        ),
        is_implantable=(
            body.get("is_implantable", False),
            body.get("is_implantable_confidence", 0.5),
            body.get("is_implantable_source", "user_manual"),
        ),
        is_sterile=(
            body.get("is_sterile", False),
            body.get("is_sterile_confidence", 0.5),
            body.get("is_sterile_source", "user_manual"),
        ),
        sterilization_method=body.get("sterilization_method", ""),
        has_biological_contact=(
            body.get("has_biological_contact", False),
            body.get("has_biological_contact_confidence", 0.5),
            body.get("has_biological_contact_source", "user_manual"),
        ),
        is_ivd=(
            body.get("is_ivd", False),
            body.get("is_ivd_confidence", 0.5),
            body.get("is_ivd_source", "user_manual"),
        ),
        has_clinical_investigation=(
            body.get("has_clinical_investigation", False),
            body.get("has_clinical_investigation_confidence", 0.5),
            body.get("has_clinical_investigation_source", "user_manual"),
        ),
        user_confirmed_standards=body.get("user_confirmed_standards", []),
        user_rejected_standards=body.get("user_rejected_standards", []),
        detected_standard_refs=body.get("detected_standard_refs", []),
        uploaded_standard_files=body.get("uploaded_standard_files", []),
    )

    applicable = mods["get_applicable_standards"](profile)

    results = []
    for std in applicable:
        results.append(
            {
                "standard_id": std.standard_id,
                "name_en": std.name_en,
                "name_zh": std.name_zh,
                "category": std.category.value,
                "is_universal": std.is_universal,
                "primary_iso_clauses": std.primary_iso_clauses,
                "clause_links": [
                    {
                        "standard_clause": cl.standard_clause,
                        "iso_13485_clause": cl.iso_13485_clause,
                        "relationship": cl.relationship,
                        "description_en": cl.description_en,
                        "description_zh": cl.description_zh,
                    }
                    for cl in std.clause_links
                ],
                "regulatory_references": std.regulatory_references,
                "audit_questions": std.audit_questions,
            }
        )

    return JSONResponse(
        content={
            "product_profile": {
                "has_software": body.get("has_software", False),
                "has_electrical": body.get("has_electrical", False),
                "is_implantable": body.get("is_implantable", False),
                "is_sterile": body.get("is_sterile", False),
                "sterilization_method": body.get("sterilization_method", ""),
                "has_biological_contact": body.get("has_biological_contact", False),
            },
            "applicable_standards_count": len(results),
            "applicable_standards": results,
        }
    )


@report_router.post("/standards/adjust")
async def adjust_standard_mapping(request: Request):
    """Adjust a supplemental standard's clause-to-ISO-13485 mapping.

    Accepts a JSON body:
    {
        "standard_id": "ISO_14971",
        "standard_clause": "ISO 14971 Clause 4",
        "old_iso_clause": "7.1",
        "new_iso_clause": "7.3.3"
    }

    The old_iso_clause is optional but recommended for safety verification.
    Changes persist for the server session duration.
    """
    with _phoenix_report_span("report_adjust_standard"):
        mods = _get_standards_modules()
        body = await request.json()

        standard_id = body.get("standard_id", "")
        standard_clause = body.get("standard_clause", "")
        old_iso_clause = body.get("old_iso_clause", "")
        new_iso_clause = body.get("new_iso_clause", "")

        if not standard_id or not standard_clause or not new_iso_clause:
            return JSONResponse(
                status_code=400,
                content={
                    "success": False,
                    "message": "Required fields: standard_id, standard_clause, new_iso_clause",
                },
            )

        # The mapping drives which ISO clauses a standard is audited against.
        user_id, role = _resolve_authenticated_user(request)
        _audit_report_write(
            action="REPORT_STANDARD_MAPPING_ADJUST",
            run_id="standards",
            row_id=str(standard_id),
            user_id=user_id,
            role=role,
            before={"iso_13485_clause": old_iso_clause},
            after={"iso_13485_clause": new_iso_clause},
            extra={"standard_clause": standard_clause},
        )

        result = mods["adjust_standard_clause_mapping"](
            standard_id=standard_id,
            standard_clause=standard_clause,
            old_iso_clause=old_iso_clause,
            new_iso_clause=new_iso_clause,
        )

        status_code = 200 if result["success"] else 400
        return JSONResponse(status_code=status_code, content=result)


# ============================================================
# API Endpoints — Read (path-parameter routes MUST come AFTER
# all static-path routes to avoid /{run_id} catching /crossref etc.)
# ============================================================


@report_router.get("/{run_id}")
async def get_report(run_id: str):
    """Get full report data for a specific run."""
    table = await _load_table(run_id)
    state = table.state

    # Build enriched row list
    flat_rows = table.to_flat_rows()
    enriched = [_row_to_api(r) for r in flat_rows]

    # Summary
    summary = table.summary()
    progress = state.progress_summary()

    # Data quality info
    dq = state.data_quality_summary

    # Source check info
    sc = state.source_check_summary

    # LLM budget
    budget = state.get_budget().to_dict()

    return JSONResponse(
        content={
            "run_id": state.run_id,
            "created_at": state.created_at,
            "updated_at": state.updated_at,
            "completed_at": state.completed_at,
            "status": state.status,
            "mode": state.mode,
            "standard": state.standard,
            "source_command": getattr(state, "source_command", "regulatory_list"),
            "current_phase": state.current_phase,
            # Numbering of the clause ids in ``rows``: the current version for
            # a run made now, null for a run stored before the 2026-12
            # renumbering (the page then says the ids are the old ones).
            "checklist_numbering": getattr(state, "checklist_numbering", None),
            "rows": enriched,
            "summary": summary,
            "progress": progress,
            "data_quality": dq,
            "source_check": sc,
            "llm_budget": budget,
            "run_metadata": getattr(state, "run_metadata", {}),
            "verdict_options": [
                {"value": v, **VERDICT_DISPLAY.get(v, {})} for v in Verdict.ALL
            ],
            "risk_options": [
                {"value": r, **RISK_LEVEL_DISPLAY.get(r, {})} for r in RiskLevel.ALL
            ],
        }
    )


@report_router.get("/{run_id}/summary")
async def get_summary(run_id: str):
    """Get summary statistics only."""
    table = await _load_table(run_id)
    summary = table.summary()
    progress = table.state.progress_summary()
    budget = table.state.get_budget().to_dict()
    qa_audit_summary = table.state.qa_audit_summary

    resp = {
        "summary": summary,
        "progress": progress,
        "llm_budget": budget,
        "run_metadata": getattr(table.state, "run_metadata", {}),
        "checklist_numbering": getattr(table.state, "checklist_numbering", None),
    }
    if qa_audit_summary:
        resp["qa_audit_summary"] = qa_audit_summary

    return JSONResponse(content=resp)


@report_router.get("/{run_id}/rows")
async def get_rows(
    run_id: str,
    doc_id: Optional[str] = Query(None, description="Filter by document ID"),
    clause_id: Optional[str] = Query(None, description="Filter by clause ID"),
    verdict: Optional[str] = Query(None, description="Filter by verdict"),
    risk_level: Optional[str] = Query(None, description="Filter by risk level"),
    flagged: Optional[bool] = Query(None, description="Filter flagged rows only"),
    search: Optional[str] = Query(None, description="Search in clause/doc titles"),
):
    """Get rows with optional filters."""
    table = await _load_table(run_id)
    flat_rows = table.to_flat_rows()

    # Apply filters
    if doc_id:
        flat_rows = [r for r in flat_rows if r["doc_id"] == doc_id]
    if clause_id:
        flat_rows = [r for r in flat_rows if r["clause_id"] == clause_id]
    if verdict:
        flat_rows = [r for r in flat_rows if r["verdict"] == verdict]
    if risk_level:
        flat_rows = [r for r in flat_rows if r.get("risk_level") == risk_level]
    if flagged is True:
        flat_rows = [r for r in flat_rows if r.get("flagged_for_ra")]
    if search:
        search_lower = search.lower()
        flat_rows = [
            r
            for r in flat_rows
            if search_lower
            in (r.get("clause_title", "") + r.get("doc_title", "")).lower()
            or search_lower in r.get("clause_id", "").lower()
            or search_lower in r.get("doc_id", "").lower()
        ]

    enriched = [_row_to_api(r) for r in flat_rows]

    return JSONResponse(
        content={
            "total": len(enriched),
            "rows": enriched,
        }
    )


@report_router.get("/{run_id}/row/{row_id}")
async def get_row_detail(run_id: str, row_id: str, lang: str = Query("zh-TW")):
    """Get detailed data for a single row, including all phase results.

    ``lang`` — UI language code used to dynamically fill ``question_en`` /
    ``question_zh`` when the pipeline run pre-dates the multi-language storage
    or when Side A stored an empty ``question_en``.
    """
    table = await _load_table(run_id)
    row = table.state.get_row(row_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Row '{row_id}' not found")

    row_dict = row.to_dict()
    row_dict = _row_to_api(row_dict)

    # Back-fill question_en / question_zh / question_ja for older runs or Side A
    # with empty fields.  Uses the same seed-less call so the result is
    # deterministic for the same clause regardless of run date.
    clause_id = row_dict.get("clause_id", "")
    doc_id = row_dict.get("doc_id", "")
    if clause_id:
        try:
            from src.analysis.compliance_rules import ISO_13485_CHECKLIST, get_audit_question
            # A row stored in the old clause numbering is looked up under its
            # current key (see _checklist_key).
            clause_info = ISO_13485_CHECKLIST.get(
                row_dict.get("checklist_clause_id") or clause_id, {}
            )
            if clause_info:
                if not row_dict.get("question_en"):
                    row_dict["question_en"] = get_audit_question(
                        clause_info, doc_id=doc_id, lang="en-US"
                    )
                if not row_dict.get("question_zh"):
                    row_dict["question_zh"] = get_audit_question(
                        clause_info, doc_id=doc_id, lang="zh-TW"
                    )
                if not row_dict.get("question_ja"):
                    row_dict["question_ja"] = get_audit_question(
                        clause_info, doc_id=doc_id, lang="ja-JP"
                    )
        except Exception:
            pass

    return JSONResponse(content={"row": row_dict})


@report_router.get("/{run_id}/row/{row_id}/history")
async def get_row_history(run_id: str, row_id: str):
    """Get version history for a specific row."""
    table = await _load_table(run_id)
    row = table.state.get_row(row_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Row '{row_id}' not found")

    return JSONResponse(
        content={
            "row_id": row_id,
            "version_history": row.version_history,
            "ra_override": row.ra_override,
            "ra_notes": row.ra_notes,
        }
    )


# ============================================================
# Unified LLM-Assist Analysis (Human Intervention + LLM)
# ============================================================


_ASSIST_FETCH_MAX_REDIRECTS = 5
_ASSIST_FETCH_MAX_BYTES = 1_000_000  # only the first 5,000 characters are used


def _decode_fetched_body(body: bytes, headers: dict) -> str:
    """Decode with the response's declared charset; an unknown name -> utf-8."""
    charset = "utf-8"
    content_type = str((headers or {}).get("content-type") or "")
    match = re.search(r"charset\s*=\s*[\"']?([A-Za-z0-9_.:\-]+)", content_type, re.I)
    if match:
        charset = match.group(1)
    try:
        return body.decode(charset, errors="replace")
    except (LookupError, ValueError):
        # A made-up charset name must not turn a good page into a 500.
        return body.decode("utf-8", errors="replace")


async def _fetch_public_url_text(url: str) -> Optional[str]:
    """The ONE fetch path of ``/llm-assist``: ``url_guard.fetch_public_text``.

    The guard re-checks every redirect hop and connects only to a vetted
    address, so a public page cannot bounce the server to an internal target
    (127.0.0.1:6006, cloud metadata).  The body is capped at
    ``_ASSIST_FETCH_MAX_BYTES``.  Returns the text of a 200 response, else
    None.  A refused URL / hop raises ``url_guard.UrlNotAllowedError``; a
    network error raises ``OSError`` — the caller decides.
    """
    # Looked up on the module at call time (tests replace the attribute).
    from src.utils import url_guard

    result = await asyncio.to_thread(
        url_guard.fetch_public_text,
        url,
        max_bytes=_ASSIST_FETCH_MAX_BYTES,
        timeout=15.0,
        max_redirects=_ASSIST_FETCH_MAX_REDIRECTS,
    )
    if result.status != 200:
        return None
    return _decode_fetched_body(result.body[:_ASSIST_FETCH_MAX_BYTES], result.headers)


async def _llm_assist_analyze(
    request: Request,
    user_input: str,
    context_type: str,
    context_data: dict = None,
) -> dict:
    """Unified LLM analysis for human intervention inputs.

    Handles:
    - Plain text input → LLM analyzes directly
    - URLs → fetches content, then LLM analyzes
    - Mixed → extracts URLs, fetches content, combines with text
    """
    import re as _re

    with _phoenix_report_span(
        "llm_assist_analyze",
        {
            "context_type": context_type,
            "input_length": len(user_input),
        },
    ):
        # 1. Extract URLs from input
        url_pattern = _re.compile(r'https?://[^\s<>"\')\]]+')
        found_urls = list(dict.fromkeys(url_pattern.findall(user_input)))[:3]
        text_without_urls = url_pattern.sub("", user_input).strip()

        # 2. SSRF guard BEFORE any fetch: the server must not be pointed at
        # itself or the internal network (127.0.0.1:6006, cloud metadata,
        # intranet hosts) and hand the page back in "analysis".  The check
        # resolves DNS, so it runs in a worker thread.
        from src.utils.url_guard import check_public_http_url

        for url in found_urls:
            ok, reason = await asyncio.to_thread(check_public_http_url, url)
            if not ok:
                raise HTTPException(status_code=400, detail=f"URL not allowed: {reason}")

        # 3. Fetch URL content if any
        fetched_content = {}
        # Exactly one fetch path (the guarded one): no app.py helper that
        # follows redirects unchecked and no third-party reader fallback.
        if found_urls:
            from src.utils import url_guard

            for url in found_urls:
                try:
                    text = await _fetch_public_url_text(url)
                except url_guard.UrlNotAllowedError as refused:
                    # A redirect hop led somewhere internal.
                    raise HTTPException(
                        status_code=400, detail=f"URL not allowed: {refused.reason}"
                    )
                except Exception as fetch_exc:
                    logger.warning("llm_assist: fetch of a URL skipped: %s", fetch_exc)
                    continue
                if text:
                    fetched_content[url] = text[:5000]

        # 3. Build LLM prompt based on context_type
        context_prompts = {
            "override": "你是品質管理系統的稽核助手。使用者想要覆寫一個條款的判定結果。請根據使用者提供的資訊（文字、URL內容、文章、算式），分析是否有合理依據支持覆寫，並建議新的判定結果與理由。",
            "note": "你是品質管理系統的稽核助手。使用者想要為一個條款新增備註。請根據使用者提供的資訊，整理成專業的稽核備註內容。",
            "evidence": "你是品質管理系統的稽核助手。使用者想要補充或修改風險證據項目。請分析並建議新的證據項目，包含 evidence_name、found、source_doc_id、relevance_score、is_inadequate、is_outdated、llm_reasoning。返回 JSON 格式。",
            "inject": "你是品質管理系統的交叉詰問助手。使用者想要注入一段內容到交叉詰問過程中。請整理成適合交叉詰問的專業提問或回應。",
            "feedback": "你是品質管理系統的稽核助手。使用者想要對每日稽核結果提出回饋意見。請整理成結構化的稽核改善建議。",
            "standards": "你是品質管理系統的法規標準助手。使用者想要調整標準條款對應關係。請分析並建議合適的 ISO 13485 條款對應。",
        }

        system_prompt = context_prompts.get(context_type, context_prompts["note"])

        if context_data:
            system_prompt += f"\n\n目前的條款/項目資訊：\n```json\n{json.dumps(context_data, ensure_ascii=False, indent=2)}\n```"

        # Build user message
        user_message_parts = []
        if text_without_urls:
            user_message_parts.append(f"使用者輸入：\n{text_without_urls}")
        if fetched_content:
            user_message_parts.append("\n\n--- 以下為使用者提供的 URL 內容 ---")
            for url, content in fetched_content.items():
                user_message_parts.append(f"\n### {url}\n{content[:3000]}")

        user_message = (
            "\n".join(user_message_parts) if user_message_parts else user_input
        )
        user_message += "\n\n請分析以上資訊並提供你的建議。如果使用者提供了算式，請驗證計算結果。回覆請使用繁體中文。"

        # 4. Call LLM
        try:
            from src.llm_providers import is_llm_error_response, llm_error_message

            llm_fn = _get_llm_completion_fn(request)
            # The completion call is synchronous and can take a minute; in a
            # worker thread it does not freeze the server's event loop (chat
            # sessions, SSE streams and every other request share that loop).
            response = await asyncio.to_thread(
                llm_fn,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_message},
                ],
                temperature=0.3,
                max_tokens=2000,
            )
            if hasattr(response, "choices") and response.choices:
                analysis_text = response.choices[0].message.content
            elif is_llm_error_response(response):
                # manager.completion returns {"content": "[ERROR] …", "all_failed": True}
                # on failure instead of raising — never show that as an analysis.
                raise RuntimeError(llm_error_message(response))
            elif isinstance(response, dict):
                analysis_text = response.get("content", "")
            else:
                analysis_text = str(response)
        except Exception as e:
            logger.error(f"LLM assist analysis failed: {e}")
            analysis_text = f"LLM 分析失敗：{str(e)}。您提供的原始內容已保留。"

        return {
            "analysis": analysis_text,
            "fetched_urls": list(fetched_content.keys()),
            "fetched_content_lengths": {
                url: len(c) for url, c in fetched_content.items()
            },
            "raw_input": user_input,
            "context_type": context_type,
            "timestamp": time.time(),
        }


@report_router.post("/llm-assist")
async def llm_assist_endpoint(request: Request):
    """Unified LLM-assist analysis endpoint for all human intervention points.

    Body:
        {
            "user_input": "使用者的自由輸入（文字、URL、文章、算式皆可）",
            "context_type": "override|note|evidence|inject|feedback|standards",
            "context_data": { ... optional ... }
        }
    """
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")
    user_input = body.get("user_input", "")
    context_type = body.get("context_type", "note")
    context_data = body.get("context_data")
    if not isinstance(user_input, str) or not isinstance(context_type, str):
        raise HTTPException(
            status_code=400, detail="'user_input' and 'context_type' must be strings"
        )
    user_input = user_input.strip()

    if not user_input:
        raise HTTPException(status_code=400, detail="Missing 'user_input' field")

    valid_types = ("override", "note", "evidence", "inject", "feedback", "standards")
    if context_type not in valid_types:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid context_type: {context_type}. Must be one of {valid_types}",
        )

    with _phoenix_report_span(
        "llm_assist_endpoint",
        {
            "context_type": context_type,
            "input_length": len(user_input),
        },
    ):
        result = await _llm_assist_analyze(
            request, user_input, context_type, context_data
        )

    return JSONResponse(content={"success": True, "result": result})


# ============================================================
# Identity & Audit Trail (21 CFR Part 11)
# ============================================================


def _resolve_authenticated_user(request: Request) -> tuple[str, str]:
    """Resolve ``(user_id, role)`` from the Chainlit session cookie.

    The report API is mounted on Chainlit's own FastAPI app (see
    src/chainlit_app/app.py), so the browser sends Chainlit's signed
    ``access_token`` cookie with every /api/report request. That cookie — not
    anything in the request body — is the only accepted source of identity:
    a client-supplied ``user_id`` would let anyone sign an override as
    somebody else, which 21 CFR Part 11 §11.10(d) forbids.

    2026-09-04: ``config.AUTH_ENABLED`` auto-detects whether any login
    account actually exists yet (see src/config.py). While the credential
    store is empty, there is no session to read and no way for a caller to
    ever obtain one — so this returns a fixed placeholder identity instead
    of permanently 401-ing these endpoints. The moment the first account is
    created and the app restarts, AUTH_ENABLED flips to True and this
    function goes back to strictly requiring a verified session.

    2026-12-08: the router-level gate (``_require_report_access``) runs this
    once per request and stores the result on ``request.state.report_user``;
    a handler calling it again gets that identity back without re-validating
    the token.  Whether a session is required at all is decided by
    ``_report_auth_required()`` (one switch, shared with the gate).

    Raises:
        HTTPException 401 when the caller has no valid session (only once
        AUTH_ENABLED is True, i.e. at least one account exists).
    """
    cached = getattr(request.state, "report_user", None)
    if cached:
        return cached

    if not _report_auth_required():
        return "anonymous", "unverified"

    try:
        from chainlit.auth import get_token_from_cookies
        from chainlit.auth.jwt import decode_jwt
    except ImportError as e:  # pragma: no cover — Chainlit is a hard dependency
        logger.error("Chainlit auth unavailable, refusing write: %s", e)
        raise HTTPException(status_code=503, detail="Authentication unavailable")

    token = get_token_from_cookies(request.cookies)
    if not token:
        # Fallback for non-browser clients using the documented bearer scheme.
        scheme, _, value = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() == "bearer" and value.strip():
            token = value.strip()

    if not token:
        raise HTTPException(status_code=401, detail="Authentication required")

    try:
        user = decode_jwt(token)
    except Exception as e:
        logger.warning("Rejected report API write with invalid session token: %s", e)
        raise HTTPException(status_code=401, detail="Invalid or expired session")

    user_id = (getattr(user, "identifier", "") or "").strip()
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid or expired session")

    metadata = getattr(user, "metadata", None)
    role = metadata.get("role", "") if isinstance(metadata, dict) else ""
    return user_id, role


def _audit_report_write(
    action: str,
    run_id: str,
    row_id: str,
    user_id: str,
    role: str,
    before: dict,
    after: dict,
    extra: Optional[dict] = None,
) -> None:
    """Append a tamper-evident audit record for an RA write.

    Must be called BEFORE the pipeline state is persisted: if the hash-chained
    audit log cannot be written, this raises and the caller never reaches
    ``_save_table``, so no override/note/restore can land on disk without a
    matching audit entry (21 CFR Part 11 §11.10(e)).
    """
    details = {
        "run_id": run_id,
        "row_id": row_id,
        "role": role,
        "before": before,
        "after": after,
    }
    if extra:
        details.update(extra)

    try:
        ImmutableAuditLog().create_record(
            action=action,
            document_id=f"{run_id}/{row_id}",
            user_id=user_id,
            details=details,
        )
    except Exception as e:
        logger.error(
            "Audit log write failed for %s on %s/%s: %s", action, run_id, row_id, e
        )
        raise HTTPException(
            status_code=500, detail="Audit trail unavailable — change rejected"
        )


# ============================================================
# API Endpoints — Write (RA Modifications)
# ============================================================


@report_router.post("/{run_id}/row/{row_id}/override")
async def override_verdict(run_id: str, row_id: str, body: dict, request: Request):
    """RA overrides a row's verdict.

    Requires an authenticated Chainlit session; the override is attributed to
    that identity and recorded in the immutable audit log.

    Body:
        {"verdict": "full_compliance", "reason": "已確認文件內容符合要求"}
    """
    user_id, role = _resolve_authenticated_user(request)

    with _phoenix_report_span(
        "report_override_verdict", {"run_id": run_id, "row_id": row_id}
    ):
        new_verdict = body.get("verdict")
        reason = body.get("reason", "")

        if not new_verdict:
            raise HTTPException(status_code=400, detail="Missing 'verdict' field")
        if not isinstance(new_verdict, str) or new_verdict not in Verdict.ALL:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid verdict. Must be one of {Verdict.ALL}",
            )
        if not isinstance(reason, str):
            raise HTTPException(status_code=400, detail="'reason' must be a string")
        if not reason:
            raise HTTPException(status_code=400, detail="Missing 'reason' field")

        def _apply(table):
            prev_row = table.state.get_row(row_id)
            if prev_row is None:
                raise HTTPException(status_code=404, detail=f"Row '{row_id}' not found")
            before = {
                "verdict": prev_row.verdict,
                "risk_level": prev_row.risk_level,
                "ra_override": prev_row.ra_override,
            }
            clause_id = getattr(prev_row, "clause_id", "")
            doc_id = getattr(prev_row, "doc_id", "")

            updated = table.override_verdict(row_id, new_verdict, reason, user_id)
            if updated is None:
                raise HTTPException(status_code=404, detail=f"Row '{row_id}' not found")

            # Auto-recalculate risk based on new verdict (risk_matrix.verdict_to_risk).
            # None — "insufficient data" / "not applicable", or no usable audit
            # impact — is written as None too: keeping the previous risk level
            # would leave a stale level that contradicts the overridden verdict.
            new_risk = _verdict_to_risk(new_verdict, updated.audit_impact or "")
            if updated.risk_level != new_risk:
                updated.risk_level = new_risk
                table.state.update_row(updated)

            audit = dict(
                action="RA_VERDICT_OVERRIDE",
                run_id=run_id,
                row_id=row_id,
                user_id=user_id,
                role=role,
                before=before,
                after={
                    "verdict": updated.verdict,
                    "risk_level": updated.risk_level,
                    "ra_override": updated.ra_override,
                },
                extra={"clause_id": clause_id, "doc_id": doc_id, "reason": reason},
            )
            return audit, _row_to_api(updated.to_dict())

        row_dict = await _write_run(run_id, _apply)
        return JSONResponse(content={"success": True, "row": row_dict})


@report_router.post("/{run_id}/row/{row_id}/note")
async def add_note(run_id: str, row_id: str, body: dict, request: Request):
    """Add a permanent note to a clause.

    Requires an authenticated Chainlit session; the note is attributed to that
    identity and recorded in the immutable audit log.

    Body:
        {"note": "此條款在本公司不適用，因為..."}
    """
    user_id, role = _resolve_authenticated_user(request)

    with _phoenix_report_span("report_add_note", {"run_id": run_id, "row_id": row_id}):
        note = body.get("note", "")

        if not isinstance(note, str):
            raise HTTPException(status_code=400, detail="'note' must be a string")
        if not note:
            raise HTTPException(status_code=400, detail="Missing 'note' field")

        def _apply(table):
            prev_row = table.state.get_row(row_id)
            if prev_row is None:
                raise HTTPException(status_code=404, detail=f"Row '{row_id}' not found")
            before = {"ra_notes": prev_row.ra_notes}
            clause_id = getattr(prev_row, "clause_id", "")
            doc_id = getattr(prev_row, "doc_id", "")

            updated = table.add_clause_note(row_id, note, user_id)
            if updated is None:
                raise HTTPException(status_code=404, detail=f"Row '{row_id}' not found")

            audit = dict(
                action="RA_CLAUSE_NOTE",
                run_id=run_id,
                row_id=row_id,
                user_id=user_id,
                role=role,
                before=before,
                after={"ra_notes": updated.ra_notes},
                extra={"clause_id": clause_id, "doc_id": doc_id},
            )
            return audit, _row_to_api(updated.to_dict())

        row_dict = await _write_run(run_id, _apply)
        return JSONResponse(content={"success": True, "row": row_dict})


@report_router.post("/{run_id}/row/{row_id}/restore")
async def restore_original(run_id: str, row_id: str, request: Request):
    """Restore the LLM's original verdict (undo RA override).

    Requires an authenticated Chainlit session; the restore is attributed to
    that identity and recorded in the immutable audit log.
    """
    user_id, role = _resolve_authenticated_user(request)

    with _phoenix_report_span(
        "report_restore_original", {"run_id": run_id, "row_id": row_id}
    ):
        def _apply(table):
            prev_row = table.state.get_row(row_id)
            if prev_row is None:
                raise HTTPException(status_code=404, detail=f"Row '{row_id}' not found")
            before = {
                "verdict": prev_row.verdict,
                "ra_override": prev_row.ra_override,
            }
            clause_id = getattr(prev_row, "clause_id", "")
            doc_id = getattr(prev_row, "doc_id", "")

            updated = table.restore_llm_original(row_id, user_id)
            if updated is None:
                raise HTTPException(status_code=404, detail=f"Row '{row_id}' not found")

            audit = dict(
                action="RA_OVERRIDE_RESTORED",
                run_id=run_id,
                row_id=row_id,
                user_id=user_id,
                role=role,
                before=before,
                after={
                    "verdict": updated.verdict,
                    "ra_override": updated.ra_override,
                },
                extra={"clause_id": clause_id, "doc_id": doc_id},
            )
            return audit, _row_to_api(updated.to_dict())

        row_dict = await _write_run(run_id, _apply)
        return JSONResponse(content={"success": True, "row": row_dict})


# ============================================================
# API Endpoints — Evidence Editing (Human-in-the-Loop)
# ============================================================


@report_router.post("/{run_id}/row/{row_id}/evidence/preview")
async def preview_evidence_recalc(run_id: str, row_id: str, body: dict):
    """Preview risk recalculation with modified evidence items (no save)."""
    evidence_items = body.get("evidence_items")
    if evidence_items is None:
        raise HTTPException(status_code=400, detail="Missing 'evidence_items' field")

    with _phoenix_report_span(
        "report_evidence_preview", {"run_id": run_id, "row_id": row_id}
    ):
        table = await _load_table(run_id)
        result = table.preview_evidence_recalc(row_id, evidence_items)
        if result is None:
            raise HTTPException(status_code=404, detail=f"Row '{row_id}' not found")

    return JSONResponse(content={"success": True, "preview": result})


@report_router.post("/{run_id}/row/{row_id}/evidence/confirm")
async def confirm_evidence_update(
    run_id: str, row_id: str, body: dict, request: Request
):
    """Confirm and save evidence item changes with rule-engine recalculation.

    Recalculating evidence re-derives gap_severity → risk → verdict, so this is
    a compliance-verdict change and carries the same identity and audit-trail
    requirements as an explicit RA override.
    """
    user_id, role = _resolve_authenticated_user(request)

    evidence_items = body.get("evidence_items")
    if evidence_items is None:
        raise HTTPException(status_code=400, detail="Missing 'evidence_items' field")

    with _phoenix_report_span(
        "report_evidence_confirm", {"run_id": run_id, "row_id": row_id}
    ):
        def _apply(table):
            prev_row = table.state.get_row(row_id)
            if prev_row is None:
                raise HTTPException(status_code=404, detail=f"Row '{row_id}' not found")
            before = {
                "verdict": prev_row.verdict,
                "risk_level": prev_row.risk_level,
                "gap_severity": prev_row.gap_severity,
                "evidence_count": len(prev_row.evidence_items or []),
            }
            clause_id = getattr(prev_row, "clause_id", "")
            doc_id = getattr(prev_row, "doc_id", "")

            updated = table.update_evidence_items(row_id, evidence_items, user_id)
            if updated is None:
                raise HTTPException(status_code=404, detail=f"Row '{row_id}' not found")

            audit = dict(
                action="RA_EVIDENCE_UPDATE",
                run_id=run_id,
                row_id=row_id,
                user_id=user_id,
                role=role,
                before=before,
                after={
                    "verdict": updated.verdict,
                    "risk_level": updated.risk_level,
                    "gap_severity": updated.gap_severity,
                    "evidence_count": len(updated.evidence_items or []),
                },
                extra={"clause_id": clause_id, "doc_id": doc_id},
            )
            return audit, _row_to_api(updated.to_dict())

        row_dict = await _write_run(run_id, _apply)

    return JSONResponse(content={"success": True, "row": row_dict})


@report_router.post("/{run_id}/row/{row_id}/evidence/deep-recalc")
async def deep_recalc_evidence(
    run_id: str, row_id: str, request: Request, body: dict = None
):
    """Deep LLM recalculation — re-runs Phase 1+2+3 for this row.

    Clearing the row's verdict/risk for re-analysis changes the compliance
    outcome, so it requires an authenticated session and an audit record.
    """
    user_id, role = _resolve_authenticated_user(request)

    with _phoenix_report_span(
        "report_evidence_deep_recalc", {"run_id": run_id, "row_id": row_id}
    ):
        def _apply(table):
            row = table.state.get_row(row_id)
            if row is None:
                raise HTTPException(status_code=404, detail=f"Row '{row_id}' not found")

            before = {
                "verdict": row.verdict,
                "risk_level": row.risk_level,
                "gap_severity": row.gap_severity,
                "current_phase": row.current_phase,
            }
            clause_id = getattr(row, "clause_id", "")
            doc_id = getattr(row, "doc_id", "")

            row.version_history.append(
                {
                    "action": "deep_recalc_requested",
                    "previous_verdict": row.verdict,
                    "previous_risk_level": row.risk_level,
                    "by": user_id,
                    "at": time.time(),
                }
            )

            updated = table.reset_row_for_rerun(row_id, Phase.GAP_SCAN)
            if updated is None:
                raise HTTPException(status_code=404, detail=f"Row '{row_id}' not found")

            audit = dict(
                action="RA_EVIDENCE_DEEP_RECALC",
                run_id=run_id,
                row_id=row_id,
                user_id=user_id,
                role=role,
                before=before,
                after={
                    "verdict": updated.verdict,
                    "risk_level": updated.risk_level,
                    "gap_severity": updated.gap_severity,
                    "current_phase": updated.current_phase,
                },
                extra={"clause_id": clause_id, "doc_id": doc_id},
            )
            return audit, _row_to_api(updated.to_dict())

        row_dict = await _write_run(run_id, _apply)

    return JSONResponse(
        content={
            "success": True,
            "row": row_dict,
            "message": "Row reset to Phase 1. Re-run from Chainlit for deep recalculation.",
        }
    )


@report_router.post("/{run_id}/row/{row_id}/rerun")
async def reset_for_rerun(
    run_id: str, row_id: str, request: Request, body: dict = None
):
    """Reset a row to re-run from Phase 1 (Gap Scan).

    Clears the row's verdict/risk back to pending — the same state mutation
    `deep_recalc_evidence` performs, so it requires an authenticated session
    and an audit record for the same 21 CFR Part 11 reasons.

    Body (optional):
        {"from_phase": "phase_1"}  (default: phase_1)
    """
    user_id, role = _resolve_authenticated_user(request)

    with _phoenix_report_span(
        "report_reset_for_rerun", {"run_id": run_id, "row_id": row_id}
    ):
        from_phase_str = (body or {}).get("from_phase", Phase.GAP_SCAN.value)
        try:
            from_phase = Phase(from_phase_str)
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid phase: {from_phase_str}",
            )

        def _apply(table):
            prev_row = table.state.get_row(row_id)
            if prev_row is None:
                raise HTTPException(status_code=404, detail=f"Row '{row_id}' not found")
            before = {
                "verdict": prev_row.verdict,
                "risk_level": prev_row.risk_level,
                "gap_severity": prev_row.gap_severity,
            }
            clause_id = getattr(prev_row, "clause_id", "")
            doc_id = getattr(prev_row, "doc_id", "")

            updated = table.reset_row_for_rerun(row_id, from_phase)
            if updated is None:
                raise HTTPException(status_code=404, detail=f"Row '{row_id}' not found")

            audit = dict(
                action="RA_ROW_RESET_FOR_RERUN",
                run_id=run_id,
                row_id=row_id,
                user_id=user_id,
                role=role,
                before=before,
                after={
                    "verdict": updated.verdict,
                    "risk_level": updated.risk_level,
                    "gap_severity": updated.gap_severity,
                    "from_phase": from_phase.value,
                },
                extra={"clause_id": clause_id, "doc_id": doc_id},
            )
            return audit, _row_to_api(updated.to_dict())

        row_dict = await _write_run(run_id, _apply)
        return JSONResponse(
            content={
                "success": True,
                "row": row_dict,
                "message": f"Row reset to {from_phase.display_name}. "
                f"Re-run the pipeline from Chainlit to execute the pending phases.",
            }
        )


# ============================================================
# API Endpoints — Export
# ============================================================

_SUMMARY_EXPORT_TEXT = {
    "zh": {
        "title": "AI-QMS 合規性分析報告（{src_label}）",
        "meta": "分析 ID: {run_id}  |  來源指令: {src_label}  |  匯出時間: {ts}",
        "section_summary": "摘要",
        "section_pipeline": "Pipeline 執行進度",
        "section_detail": "詳細分析結果",
        "section_qa": "交叉詰問品質稽核摘要",
        "qa_score": "整體品質分數",
        "qa_clauses": "稽核條款數",
        "qa_summary": "摘要",
        "qa_recs": "建議",
        "phase_headers": ["階段", "名稱（中文）", "名稱（英文）", "行數", "狀態"],
        "phase_skipped": "↷ 跳過",
        "token_usage": "Token 用量",
        "llm_calls": "LLM 呼叫次數",
        "budget_pct": "預算使用率",
        "incomplete": "（Pipeline 未完成）",
        "detail_headers": ["條款", "文件", "稽核影響", "判定", "風險", "差距", "RA 標記", "Pipeline 狀態", "判定說明"],
        "xl_detail_headers": ["條款 ID", "條款名稱", "文件 ID", "文件標題", "稽核影響", "稽核問題", "判定", "風險等級", "差距嚴重度", "證據 (找到/總計)", "RA 標記", "RA 覆寫", "RA 備註", "Pipeline 狀態", "判定說明"],
        "xl_sheet_main": "合規分析",
        "xl_sheet_pipeline": "Pipeline 進度",
        "xl_sheet_qa": "QA 稽核摘要",
        "src_labels": {"regulatory_list": "法規清單", "regulatory_update": "法規清單更新"},
    },
    "en": {
        "title": "AI-QMS Compliance Analysis Report ({src_label})",
        "meta": "Run ID: {run_id}  |  Source: {src_label}  |  Exported: {ts}",
        "section_summary": "Summary",
        "section_pipeline": "Pipeline Execution Progress",
        "section_detail": "Detailed Analysis Results",
        "section_qa": "Cross-Examination QA Audit Summary",
        "qa_score": "Overall Quality Score",
        "qa_clauses": "Clauses Audited",
        "qa_summary": "Summary",
        "qa_recs": "Recommendations",
        "phase_headers": ["Phase", "Name (ZH)", "Name (EN)", "Rows", "Status"],
        "phase_skipped": "↷ Skipped",
        "token_usage": "Token Usage",
        "llm_calls": "LLM Calls",
        "budget_pct": "Budget Used",
        "incomplete": "(Pipeline Incomplete)",
        "detail_headers": ["Clause", "Document", "Audit Impact", "Verdict", "Risk", "Gap", "RA Flag", "Pipeline Status", "Verdict Remarks"],
        "xl_detail_headers": ["Clause ID", "Clause Title", "Doc ID", "Doc Title", "Audit Impact", "Audit Question", "Verdict", "Risk Level", "Gap Severity", "Evidence (found/total)", "RA Flag", "RA Override", "RA Notes", "Pipeline Status", "Verdict Remarks"],
        "xl_sheet_main": "Compliance Analysis",
        "xl_sheet_pipeline": "Pipeline Progress",
        "xl_sheet_qa": "QA Audit Summary",
        "src_labels": {"regulatory_list": "Regulatory List", "regulatory_update": "Regulatory Update"},
    },
    "ja": {
        "title": "AI-QMS コンプライアンス分析レポート（{src_label}）",
        "meta": "実行 ID: {run_id}  |  ソース: {src_label}  |  エクスポート: {ts}",
        "section_summary": "サマリー",
        "section_pipeline": "パイプライン実行進捗",
        "section_detail": "詳細分析結果",
        "section_qa": "クロス尋問品質監査サマリー",
        "qa_score": "総合品質スコア",
        "qa_clauses": "監査条項数",
        "qa_summary": "サマリー",
        "qa_recs": "推奨事項",
        "phase_headers": ["フェーズ", "名称（中）", "名称（英）", "行数", "ステータス"],
        "phase_skipped": "↷ スキップ",
        "token_usage": "トークン使用量",
        "llm_calls": "LLM 呼び出し数",
        "budget_pct": "予算使用率",
        "incomplete": "（パイプライン未完了）",
        "detail_headers": ["条項", "文書", "監査影響", "判定", "リスク", "ギャップ", "RA フラグ", "パイプライン状態", "判定の備考"],
        "xl_detail_headers": ["条項 ID", "条項名", "文書 ID", "文書タイトル", "監査影響", "監査質問", "判定", "リスクレベル", "ギャップ深刻度", "証拠 (発見/総計)", "RA フラグ", "RA 上書き", "RA メモ", "パイプライン状態", "判定の備考"],
        "xl_sheet_main": "コンプライアンス分析",
        "xl_sheet_pipeline": "パイプライン進捗",
        "xl_sheet_qa": "QA 監査サマリー",
        "src_labels": {"regulatory_list": "規制リスト", "regulatory_update": "規制リスト更新"},
    },
}


def _export_cells(row: dict, lang: str, incomplete_label: str) -> tuple[str, str, str]:
    """``(verdict, risk, remarks)`` texts of one row for the summary exports.

    A row the pipeline has not judged yet shows the "pipeline incomplete"
    label.  A judged row always shows its verdict label — including the two
    "cannot judge" verdicts (insufficient data / not applicable), which carry
    no risk level: their risk is "—", not "pipeline incomplete".  The remarks
    say why a verdict is not a plain evidence count (document without content,
    exclusion statement, cross-examination outcome …).
    """
    from src.utils.crossexam_export import (
        format_risk_cell,
        format_verdict_cell,
        format_verdict_remark,
    )

    if row.get("verdict"):
        verdict_text = format_verdict_cell(row, lang)
        risk_text = format_risk_cell(row, lang)
    else:
        verdict_text = incomplete_label
        risk_text = format_risk_cell(row, lang) if row.get("risk_level") else incomplete_label
    return verdict_text, risk_text, format_verdict_remark(row, lang)


@report_router.get("/{run_id}/export/{fmt}")
async def export_report(
    run_id: str,
    fmt: str,
    lang: str = Query(default=DEFAULT_LANG),
):
    """Export summary report (摘要匯出) as Word or Excel.

    fmt: "word" or "excel"
    Full report formats ("deep_word", "deep_excel") are forwarded
    to export_deep_report (完整匯出) to avoid FastAPI route-ordering conflicts.
    """
    with _phoenix_report_span("report_export", {"run_id": run_id, "fmt": fmt}):
        pass  # span covers the export operation
    # Forward deep report requests to the dedicated handler
    if fmt in ("deep_word", "deep_excel"):
        deep_fmt = fmt.replace("deep_", "")
        return await export_deep_report(run_id, deep_fmt, lang=lang)

    if fmt not in ("word", "excel"):
        raise HTTPException(status_code=400, detail="Format must be 'word' or 'excel'")

    table = await _load_table(run_id)
    # Building the docx / xlsx (python-docx, openpyxl, crossref tables, the
    # file write) takes seconds for a large run: in a worker thread it does not
    # stall chat, SSE and every other request on the event loop.
    filepath = await asyncio.to_thread(_build_summary_export, table, run_id, fmt, lang)

    content_type = (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        if fmt == "word"
        else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    return FileResponse(
        filepath,
        media_type=content_type,
        filename=filepath.name,
    )


def _build_summary_export(table: ComparisonTable, run_id: str, fmt: str, lang: str) -> Path:
    """Write the summary Word / Excel file of ``table``; returns its path (sync)."""
    from src.utils.export_safe import neutralise_formulas, xl_value

    _lk = "ja" if lang.startswith("ja") else "en" if not lang.startswith("zh") else "zh"
    _tx = _SUMMARY_EXPORT_TEXT[_lk]

    flat_rows = table.to_flat_rows(lang=lang)
    summary = table.summary()

    # Use existing export utilities
    export_dir = Path("data/exports")
    export_dir.mkdir(parents=True, exist_ok=True)

    source_cmd = getattr(table.state, "source_command", "regulatory_list")
    src_label = _tx["src_labels"].get(source_cmd, source_cmd)

    try:
        if fmt == "word":
            from docx import Document
            from docx.shared import Pt, RGBColor
            from docx.enum.text import WD_ALIGN_PARAGRAPH

            filepath = export_dir / f"compliance_report_{source_cmd}_{run_id}.docx"
            assessment = _build_export_assessment(flat_rows, summary, lang=lang)

            doc = Document()
            title = doc.add_heading(_tx["title"].format(src_label=src_label), level=1)
            title.alignment = WD_ALIGN_PARAGRAPH.CENTER

            from datetime import datetime

            meta = doc.add_paragraph()
            meta.alignment = WD_ALIGN_PARAGRAPH.RIGHT
            run = meta.add_run(
                _tx["meta"].format(run_id=run_id, src_label=src_label, ts=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
            )
            run.font.size = Pt(9)
            run.font.color.rgb = RGBColor(128, 128, 128)

            # Summary section
            doc.add_heading(_tx["section_summary"], level=2)
            doc.add_paragraph(assessment)

            # Phase progress section
            from src.utils.crossexam_export import _pipeline_status_str, _PHASE_ORDER, _PHASE_LABELS, _PHASE_NAMES_ZH, _PHASE_NAMES_EN, _STATUS_ICONS
            _prog_doc = table.state.progress_summary()
            _budget_doc = _prog_doc.get("llm_budget", {})
            _phase_dist_doc = _prog_doc.get("phase_distribution", {})
            _skipped_doc = list(table.state.skipped_phases or [])
            doc.add_heading(_tx["section_pipeline"], level=2)
            prog_tbl = doc.add_table(rows=1 + len(_PHASE_ORDER), cols=4)
            prog_tbl.style = "Table Grid"
            for ci, hdr in enumerate(_tx["phase_headers"][:4]):
                prog_tbl.rows[0].cells[ci].text = hdr
            for pi, ph in enumerate(_PHASE_ORDER, 1):
                is_skip = ph in _skipped_doc
                prog_tbl.rows[pi].cells[0].text = _PHASE_LABELS[ph] + (" ↷" if is_skip else "")
                prog_tbl.rows[pi].cells[1].text = _PHASE_NAMES_ZH.get(ph, ph)
                prog_tbl.rows[pi].cells[2].text = _PHASE_NAMES_EN.get(ph, ph)
                prog_tbl.rows[pi].cells[3].text = _tx["phase_skipped"] if is_skip else str(_phase_dist_doc.get(ph, 0))
            doc.add_paragraph(
                f"{_tx['token_usage']}: {_budget_doc.get('total_tokens_used', 0):,}  |  "
                f"{_tx['llm_calls']}: {_budget_doc.get('calls_made', 0)}  |  "
                f"{_tx['budget_pct']}: {_budget_doc.get('usage_percent', 0)}%"
            )

            # Detail table
            doc.add_heading(_tx["section_detail"], level=2)
            if flat_rows:
                headers = _tx["detail_headers"]
                tbl = doc.add_table(rows=1 + len(flat_rows), cols=len(headers))
                tbl.style = "Table Grid"
                for i, h in enumerate(headers):
                    tbl.rows[0].cells[i].text = h
                _incomplete_label = _tx["incomplete"]
                for ri, row in enumerate(flat_rows, 1):
                    tbl.rows[ri].cells[0].text = f"{row.get('clause_id', '')} {row.get('clause_title', '')}"
                    tbl.rows[ri].cells[1].text = f"{row.get('doc_id', '')}"
                    tbl.rows[ri].cells[2].text = row.get("audit_impact", "") or ""
                    _v_text, _r_text, _remark = _export_cells(row, lang, _incomplete_label)
                    tbl.rows[ri].cells[3].text = _v_text
                    tbl.rows[ri].cells[4].text = _r_text
                    tbl.rows[ri].cells[5].text = row.get("gap_severity", "") or ""
                    tbl.rows[ri].cells[6].text = "⚠️" if row.get("flagged_for_ra") else ""
                    tbl.rows[ri].cells[7].text = _pipeline_status_str(row.get("phase_status_summary", {}))
                    tbl.rows[ri].cells[8].text = _remark

            _qa_sum = getattr(table.state, "qa_audit_summary", None)
            if _qa_sum and not _qa_sum.get("skipped"):
                doc.add_heading(_tx["section_qa"], level=2)
                doc.add_paragraph(
                    f"{_tx['qa_score']}: {_qa_sum.get('overall_score', 0)}/100\n"
                    f"{_tx['qa_clauses']}: {_qa_sum.get('clause_count', 0)}"
                )
                qa_sum_text = _qa_sum.get("summary", "")
                if qa_sum_text:
                    doc.add_paragraph(qa_sum_text)
                qa_recs = _qa_sum.get("recommendations", [])
                if qa_recs:
                    for qr in qa_recs:
                        doc.add_paragraph(f"• {qr}")

            try:
                from src.utils.crossexam_export import _append_crawl_status_word, _load_crawl_results
                _append_crawl_status_word(doc, _load_crawl_results(), lang)
            except Exception:
                pass
            try:
                from src.utils.crossref_export import append_crossref_table_word
                append_crossref_table_word(doc, lang=lang)
            except Exception:
                pass
            safe_save_binary(filepath, doc.save)

        else:  # excel
            from openpyxl import Workbook
            from openpyxl.styles import Font, Alignment, PatternFill
            from openpyxl.utils import get_column_letter as _get_col_letter

            filepath = export_dir / f"compliance_report_{source_cmd}_{run_id}.xlsx"

            wb = Workbook()
            ws = wb.active
            ws.title = _tx["xl_sheet_main"]

            from datetime import datetime as _dt_xl

            title_cell = ws.cell(
                row=1,
                column=1,
                value=_tx["title"].format(src_label=src_label),
            )
            title_cell.font = Font(bold=True, size=14)
            _xl_cols = len(_tx["xl_detail_headers"])
            ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=_xl_cols)

            meta_cell = ws.cell(
                row=2,
                column=1,
                value=_tx["meta"].format(run_id=run_id, src_label=src_label, ts=_dt_xl.now().strftime("%Y-%m-%d %H:%M:%S")),
            )
            meta_cell.font = Font(size=9, color="808080")
            ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=_xl_cols)

            TITLE_ROWS = 3
            data_start_row = TITLE_ROWS + 1

            # Headers
            headers = _tx["xl_detail_headers"]
            header_fill = PatternFill(
                start_color="4472C4", end_color="4472C4", fill_type="solid"
            )
            header_font = Font(bold=True, color="FFFFFF", size=10)
            for ci, h in enumerate(headers, 1):
                cell = ws.cell(row=data_start_row, column=ci, value=h)
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = Alignment(horizontal="center")

            _xl_incomplete = _tx["incomplete"]
            # Document titles, notes, override reasons and model text: cleaned
            # of characters openpyxl rejects (xl_value); formulas are
            # neutralised for the whole workbook right before it is saved.
            for ri, row in enumerate(flat_rows, data_start_row + 1):
                ws.cell(row=ri, column=1, value=xl_value(row.get("clause_id", "")))
                ws.cell(row=ri, column=2, value=xl_value(row.get("clause_title", "")))
                ws.cell(row=ri, column=3, value=xl_value(row.get("doc_id", "")))
                ws.cell(row=ri, column=4, value=xl_value(row.get("doc_title", "")))
                ws.cell(row=ri, column=5, value=xl_value(row.get("audit_impact", "")))
                ws.cell(row=ri, column=6, value=xl_value(row.get("audit_question", "")))
                _xv_text, _xr_text, _x_remark = _export_cells(row, lang, _xl_incomplete)
                ws.cell(row=ri, column=7, value=xl_value(_xv_text))
                ws.cell(row=ri, column=8, value=xl_value(_xr_text))
                ws.cell(row=ri, column=9, value=xl_value(row.get("gap_severity", "") or ""))
                ws.cell(
                    row=ri,
                    column=10,
                    value=f"{row.get('evidence_found', 0)}/{row.get('evidence_total', 0)}",
                )
                ws.cell(
                    row=ri, column=11, value="Y" if row.get("flagged_for_ra") else ""
                )
                override = row.get("ra_override")
                ws.cell(
                    row=ri,
                    column=12,
                    value=xl_value(override.get("reason", ""))
                    if isinstance(override, dict)
                    else "",
                )
                ws.cell(row=ri, column=13, value=xl_value(row.get("ra_notes", "") or ""))
                from src.utils.crossexam_export import _pipeline_status_str as _pss
                ws.cell(row=ri, column=14, value=xl_value(_pss(row.get("phase_status_summary", {}))))
                ws.cell(row=ri, column=15, value=xl_value(_x_remark))

            # Auto-width
            for idx, col in enumerate(ws.columns, 1):
                max_len = max((len(str(c.value or "")) for c in col), default=8)
                ws.column_dimensions[_get_col_letter(idx)].width = min(max_len + 2, 50)

            # Phase Progress sheet
            from src.utils.crossexam_export import _PHASE_ORDER as _po, _PHASE_LABELS as _pl, _PHASE_NAMES_ZH as _pnzh, _PHASE_NAMES_EN as _pnen
            _prog_xl = table.state.progress_summary()
            _budget_xl = _prog_xl.get("llm_budget", {})
            _phase_dist_xl = _prog_xl.get("phase_distribution", {})
            _skipped_xl = list(table.state.skipped_phases or [])
            ws_prog = wb.create_sheet(_tx["xl_sheet_pipeline"])
            _ph_font = Font(bold=True, color="FFFFFF", size=10)
            _ph_fill = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
            for ci, hdr in enumerate(_tx["phase_headers"], 1):
                c = ws_prog.cell(row=1, column=ci, value=hdr)
                c.font = _ph_font
                c.fill = _ph_fill
            for pi, ph in enumerate(_po, 2):
                is_skip = ph in _skipped_xl
                ws_prog.cell(row=pi, column=1, value=_pl[ph])
                ws_prog.cell(row=pi, column=2, value=_pnzh.get(ph, ph))
                ws_prog.cell(row=pi, column=3, value=_pnen.get(ph, ph))
                ws_prog.cell(row=pi, column=4, value=_phase_dist_xl.get(ph, 0))
                ws_prog.cell(row=pi, column=5, value=_tx["phase_skipped"] if is_skip else "✓")
            br = len(_po) + 3
            ws_prog.cell(row=br, column=1, value=_tx["token_usage"]).font = Font(bold=True)
            ws_prog.cell(row=br, column=2, value=_budget_xl.get("total_tokens_used", 0))
            ws_prog.cell(row=br+1, column=1, value=_tx["llm_calls"]).font = Font(bold=True)
            ws_prog.cell(row=br+1, column=2, value=_budget_xl.get("calls_made", 0))
            ws_prog.cell(row=br+2, column=1, value=_tx["budget_pct"]).font = Font(bold=True)
            ws_prog.cell(row=br+2, column=2, value=f"{_budget_xl.get('usage_percent', 0)}%")

            _qa_sum_xl = getattr(table.state, "qa_audit_summary", None)
            if _qa_sum_xl and not _qa_sum_xl.get("skipped"):
                ws_qa = wb.create_sheet(_tx["xl_sheet_qa"])
                qa_summary_data = [
                    (_tx["qa_score"], f"{_qa_sum_xl.get('overall_score', 0)}/100"),
                    (_tx["qa_clauses"], str(_qa_sum_xl.get("clause_count", 0))),
                    (_tx["qa_summary"], _qa_sum_xl.get("summary", "")),
                ]
                qa_recs_xl = _qa_sum_xl.get("recommendations", [])
                if qa_recs_xl:
                    qa_summary_data.append((_tx["qa_recs"], "; ".join(qa_recs_xl)))
                for ri_qa, (k, v) in enumerate(qa_summary_data, 1):
                    ws_qa.cell(row=ri_qa, column=1, value=k).font = Font(bold=True)
                    ws_qa.cell(row=ri_qa, column=2, value=xl_value(str(v)))
                ws_qa.column_dimensions["A"].width = 20
                ws_qa.column_dimensions["B"].width = 80

            try:
                from src.utils.crossexam_export import _append_crawl_status_excel, _load_crawl_results
                _append_crawl_status_excel(wb, _load_crawl_results(), lang)
            except Exception:
                pass
            try:
                from src.utils.crossref_export import append_crossref_table_excel
                append_crossref_table_excel(wb, lang=lang)
            except Exception:
                pass
            # A note / reason / title starting with "=" was stored as a formula
            # that Excel runs for whoever opens the file: every cell is data.
            neutralise_formulas(wb)
            safe_save_binary(filepath, wb.save)
    except ImportError:
        raise HTTPException(
            status_code=500,
            detail="Export utilities not available. Check regulatory_export module.",
        )
    except Exception as e:
        logger.error(f"Export failed: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")

    if not filepath.exists():
        raise HTTPException(status_code=500, detail="Export file was not created")
    return filepath


# ============================================================
# Metadata endpoints
# ============================================================


@report_router.get("/{run_id}/filters")
async def get_filter_options(run_id: str):
    """Get available filter options for the report (documents, clauses, verdicts, risks)."""
    table = await _load_table(run_id)
    flat_rows = table.to_flat_rows()

    # Unique documents
    docs = {}
    clauses = {}
    verdicts_seen = set()
    risks_seen = set()

    for r in flat_rows:
        did = r.get("doc_id", "")
        if did and did not in docs:
            docs[did] = r.get("doc_title", did)

        cid = r.get("clause_id", "")
        if cid and cid not in clauses:
            clauses[cid] = r.get("clause_title", cid)

        v = r.get("verdict")
        if v:
            verdicts_seen.add(v)

        rl = r.get("risk_level")
        if rl:
            risks_seen.add(rl)

    return JSONResponse(
        content={
            "documents": [{"id": k, "title": v} for k, v in sorted(docs.items())],
            "clauses": [
                {"id": k, "title": v}
                for k, v in sorted(
                    clauses.items(),
                    key=lambda x: [int(n) for n in x[0].split(".") if n.isdigit()],
                )
            ],
            "verdicts": [
                {"value": v, **VERDICT_DISPLAY.get(v, {})}
                for v in Verdict.ALL
                if v in verdicts_seen
            ],
            "risk_levels": [
                {"value": r, **RISK_LEVEL_DISPLAY.get(r, {})}
                for r in RiskLevel.ALL
                if r in risks_seen
            ],
        }
    )


# ============================================================
# Internal helpers
# ============================================================


def _verdict_to_risk(verdict: str, audit_impact: str) -> Optional[str]:
    """Reverse-map verdict to risk level using the risk matrix.

    When RA overrides verdict, we recalculate risk deterministically.  Delegates
    to ``risk_matrix.verdict_to_risk`` — the single mapping shared with the
    pipeline — so an overridden "partial" never lands on a non-compliance risk
    level (the old local map sent partial -> "incomplete", i.e. immediate
    correction on critical clauses) and "insufficient data" / "not applicable"
    carry no risk level (None) instead of being treated as "missing".
    """
    return verdict_to_risk(verdict, audit_impact)


def _build_export_assessment(flat_rows: list[dict], summary: dict, lang: str = "zh-TW") -> str:
    """Build a markdown assessment text from flat rows for Word/Excel export."""
    _lk = "en" if not lang.startswith("zh") and not lang.startswith("ja") else "ja" if lang.startswith("ja") else "zh"
    _is_en = _lk == "en"
    _is_ja = _lk == "ja"

    _h_title = "Compliance Analysis Report" if _is_en else "コンプライアンス分析レポート" if _is_ja else "合規性分析報告"
    _h_total = "Items Analyzed" if _is_en else "分析項目数" if _is_ja else "分析項目數"
    _h_docs = "Documents" if _is_en else "文書数" if _is_ja else "文件數"
    _h_ra = "Flagged for RA Review" if _is_en else "RAレビュー対象" if _is_ja else "需 RA 審查"
    _h_verdict_dist = "Verdict Distribution" if _is_en else "判定結果分布" if _is_ja else "判定結果分布"
    _h_risk_dist = "Risk Level Distribution" if _is_en else "リスクレベル分布" if _is_ja else "風險等級分布"
    _h_detail = "Detailed Results" if _is_en else "詳細結果" if _is_ja else "詳細結果"
    _h_doc = "Document" if _is_en else "文書" if _is_ja else "文件"
    _h_verdict = "Verdict" if _is_en else "判定" if _is_ja else "判定"
    _h_risk = "Risk" if _is_en else "リスク" if _is_ja else "風險"
    _h_remark = "Verdict Remarks" if _is_en else "判定の備考" if _is_ja else "判定說明"
    _h_impact = "Audit Impact" if _is_en else "監査影響" if _is_ja else "稽核影響"
    _h_evidence = "Evidence" if _is_en else "証拠" if _is_ja else "證據"
    _h_found = "found" if _is_en else "件が見つかりました" if _is_ja else "項找到"
    _h_remedy = "Improvement Suggestion" if _is_en else "改善提案" if _is_ja else "改善建議"
    _h_ra_override = "RA Override" if _is_en else "RAオーバーライド" if _is_ja else "RA 覆寫"
    _h_ra_notes = "RA Notes" if _is_en else "RAメモ" if _is_ja else "RA 備註"
    _incomplete = "(Pipeline incomplete)" if _is_en else "（パイプライン未完了）" if _is_ja else "（Pipeline 未完成）"
    _items = "items" if _is_en else "件" if _is_ja else "項"

    lines = [
        f"# {_h_title}",
        "",
        f"**{_h_total}**: {summary.get('total_rows', 0)}",
        f"**{_h_docs}**: {summary.get('documents_analyzed', 0)}",
        f"**{_h_ra}**: {summary.get('flagged_for_ra', 0)} {_items}",
        "",
        f"## {_h_verdict_dist}",
        "",
    ]

    # All five verdicts in their fixed order (unknown values last), then the
    # compliance rate — computed over the rows that could be judged only, so
    # "insufficient data" / "not applicable" rows neither raise nor lower it.
    vd = summary.get("verdict_distribution", {}) or {}
    ordered = [(v, vd[v]) for v in Verdict.ALL if v in vd]
    ordered += [(v, n) for v, n in vd.items() if v not in Verdict.ALL]
    for v, count in ordered:
        disp = VERDICT_DISPLAY.get(v, {})
        label = disp.get(f"label_{_lk}", disp.get("label_zh", v))
        lines.append(f"- {disp.get('icon', '')} {label}: {count} {_items}".replace("-  ", "- "))
    try:
        from src.utils.crossexam_export import summarize_verdict_tally

        tally_lines = summarize_verdict_tally(summary, flat_rows, lang)["lines"]
    except Exception as exc:  # the tally is an addition; never lose the export for it
        logger.warning("Verdict tally for the summary export failed: %s", exc)
        tally_lines = []
    if tally_lines:
        lines.append("")
        lines.extend(tally_lines)

    lines.append("")
    lines.append(f"## {_h_risk_dist}")
    lines.append("")

    rd = summary.get("risk_distribution", {})
    for r, count in rd.items():
        disp = RISK_LEVEL_DISPLAY.get(r, {})
        label = disp.get(f"label_{_lk}", disp.get("label_zh", r))
        lines.append(f"- {disp.get('icon', '')} {label}: {count} {_items}")

    lines.append("")
    lines.append(f"## {_h_detail}")
    lines.append("")

    for row in flat_rows:
        lines.append(f"### {row.get('clause_id', '')} — {row.get('clause_title', '')}")
        lines.append(
            f"- **{_h_doc}**: {row.get('doc_title', '')} ({row.get('doc_id', '')})"
        )
        _md_v, _md_r, _md_remark = _export_cells(row, lang, _incomplete)
        lines.append(f"- **{_h_verdict}**: {_md_v}")
        lines.append(f"- **{_h_risk}**: {_md_r}")
        if _md_remark:
            lines.append(f"- **{_h_remark}**: {_md_remark}")
        lines.append(f"- **{_h_impact}**: {row.get('audit_impact', '')}")
        ev_found = row.get("evidence_found", 0)
        ev_total = row.get("evidence_total", 0)
        lines.append(f"- **{_h_evidence}**: {ev_found}/{ev_total} {_h_found}")

        if row.get("remediation"):
            lines.append(f"- **{_h_remedy}**: {row['remediation']}")

        if row.get("ra_override"):
            override = row["ra_override"]
            lines.append(
                f"- **{_h_ra_override}**: {override.get('verdict', '')} — {override.get('reason', '')}"
            )

        if row.get("ra_notes"):
            lines.append(f"- **{_h_ra_notes}**: {row['ra_notes']}")

        lines.append("")

    return "\n".join(lines)


# ============================================================
# SSE Event Streaming for Real-Time Cross-Examination
# ============================================================


# Global event bus: run_id → list[asyncio.Queue]
# Each queue holds dicts like {"type": "analyzer", "content": "...", ...}
_event_queues: dict[str, list[asyncio.Queue]] = defaultdict(list)

# Event history ring buffer: run_id → deque of past events (max 1000 per run).
# Replayed to any new SSE connection so page refreshes restore the full feed.
_EVENT_HISTORY_MAX = 1000
_event_history: dict[str, deque] = {}
_event_history_lock = threading.Lock()
# At most this many runs keep a replay history, and a finished run's history is
# dropped this long after its ``pipeline_complete`` (it is not needed once the
# run is over; the stored run file is the record).
_EVENT_HISTORY_MAX_RUNS = 50
_EVENT_HISTORY_TTL_SECONDS = 3600.0
# Subscribers per run; a further connection displaces the oldest one.
_MAX_SSE_QUEUES_PER_RUN = 20


def _drop_event_history(run_id: str, completion_event: dict) -> None:
    """Forget ``run_id``'s history unless the run has produced events since."""
    with _event_history_lock:
        history = _event_history.get(run_id)
        if history and history[-1] is completion_event:
            del _event_history[run_id]


# Reference to the main event loop — stored when the first SSE connection is made
# so emit_cross_exam_event can safely call call_soon_threadsafe from worker threads.
_sse_loop: asyncio.AbstractEventLoop | None = None

# ── Pipeline Control Registry (pause/resume/inject) ──
# run_id → {"pause_event": threading.Event, "injected_messages": list}
# The pause_event is SET when running, CLEARED when paused.
_pipeline_controls: dict[str, dict] = {}
_pipeline_controls_lock = threading.Lock()


def register_pipeline_control(run_id: str) -> threading.Event:
    """Register a new pipeline run for pause/resume/inject control.

    Returns a threading.Event that is initially SET (running).
    The pipeline should call event.wait() to check for pauses.
    """
    event = threading.Event()
    event.set()  # Start in running state
    with _pipeline_controls_lock:
        _pipeline_controls[run_id] = {
            "pause_event": event,
            "injected_messages": [],
        }
    return event


def unregister_pipeline_control(run_id: str) -> None:
    """Remove pipeline control entry when run completes."""
    with _pipeline_controls_lock:
        _pipeline_controls.pop(run_id, None)


def get_pause_event(run_id: str) -> threading.Event | None:
    """Get the pause event for a run_id, or None if not registered."""
    ctrl = _pipeline_controls.get(run_id)
    return ctrl["pause_event"] if ctrl else None


def get_injected_messages(run_id: str) -> list[str]:
    """Drain and return all pending injected messages for a run.

    Thread-safe: uses lock to ensure atomic drain.
    Returns a list of message strings, clearing the buffer.
    """
    with _pipeline_controls_lock:
        ctrl = _pipeline_controls.get(run_id)
        if not ctrl:
            return []
        messages = list(ctrl["injected_messages"])
        ctrl["injected_messages"].clear()
        return messages


def emit_cross_exam_event(run_id: str, event: dict) -> None:
    """Emit an event to all SSE listeners for a given run.

    Call this from the pipeline/verifier when cross-examination
    messages are generated.

    Event types:
        - round_start: {"type": "round_start", "round": 1}
        - analyzer:    {"type": "analyzer", "round": 1, "content": "...", "regulation": "..."}
        - verifier:    {"type": "verifier", "round": 1, "content": "...", "regulation": "..."}
        - round_end:   {"type": "round_end", "round": 1, "agreed": true/false}
        - complete:    {"type": "complete", "verdict": "...", "flagged": true/false}
        - error:       {"type": "error", "message": "..."}
        - human_ack:   {"type": "human_ack", "message": "..."}
    """
    event["timestamp"] = time.time()

    # Persist event to ring buffer so new SSE connections can replay history.
    with _event_history_lock:
        if run_id not in _event_history:
            # Bound the number of runs too: the oldest run's history goes first.
            while len(_event_history) >= _EVENT_HISTORY_MAX_RUNS:
                _event_history.pop(next(iter(_event_history)), None)
            _event_history[run_id] = deque(maxlen=_EVENT_HISTORY_MAX)
        _event_history[run_id].append(event)
    if event.get("type") == "pipeline_complete":
        timer = threading.Timer(
            _EVENT_HISTORY_TTL_SECONDS, _drop_event_history, args=(run_id, event)
        )
        timer.daemon = True
        timer.start()

    queues = list(_event_queues.get(run_id, []))  # snapshot to avoid mutation during iteration
    if not queues:
        return

    loop = _sse_loop
    if loop is not None and loop.is_running():
        # Called from a worker thread (e.g., Phase 5 ThreadPoolExecutor) — use
        # call_soon_threadsafe so the asyncio.Queue wakeup is dispatched on the
        # correct event-loop thread and avoids the race condition that causes
        # missed notifications when put_nowait() is called cross-thread.
        is_terminal = event.get("type") in ("complete", "error", "pipeline_complete")
        for queue in queues:
            def _put(q=queue, ev=event, terminal=is_terminal):
                try:
                    q.put_nowait(ev)
                except asyncio.QueueFull:
                    if terminal:
                        try:
                            q.get_nowait()  # drop oldest to make room for terminal event
                        except asyncio.QueueEmpty:
                            pass
                        q.put_nowait(ev)
                    else:
                        logger.warning(f"SSE queue full for run {run_id}, dropping event")
            loop.call_soon_threadsafe(_put)
    else:
        # Called from within the event loop — direct put_nowait is safe
        is_terminal = event.get("type") in ("complete", "error", "pipeline_complete")
        for queue in queues:
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                if is_terminal:
                    try:
                        queue.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                    queue.put_nowait(event)
                else:
                    logger.warning(f"SSE queue full for run {run_id}, dropping event")


async def _sse_generator(run_id: str, queue: asyncio.Queue):
    """Async generator that yields SSE events from the queue.

    On a new connection the full event history is replayed first so that
    page refreshes restore the complete feed without losing past events.
    """
    try:
        # Send initial connection event
        yield f"data: {json.dumps({'type': 'connected', 'run_id': run_id, 'timestamp': time.time()})}\n\n"

        # Replay history so the viewer is fully populated after a page refresh.
        with _event_history_lock:
            history_snapshot = list(_event_history.get(run_id, []))
        if history_snapshot:
            yield f"data: {json.dumps({'type': 'history_start', 'count': len(history_snapshot)})}\n\n"
            for past_event in history_snapshot:
                yield f"data: {json.dumps(past_event, ensure_ascii=False)}\n\n"
            yield f"data: {json.dumps({'type': 'history_end'})}\n\n"
            if history_snapshot[-1].get("type") == "pipeline_complete":
                return  # a finished run has nothing more to stream

        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=30.0)
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

                # If complete, pipeline_complete or error, end the stream
                if event.get("type") in ("complete", "error", "pipeline_complete"):
                    break
            except asyncio.TimeoutError:
                # Send heartbeat to keep connection alive
                yield f"data: {json.dumps({'type': 'heartbeat', 'timestamp': time.time()})}\n\n"
    finally:
        # Cleanup: remove this queue from the listeners
        if run_id in _event_queues:
            try:
                _event_queues[run_id].remove(queue)
            except ValueError:
                pass
            if not _event_queues[run_id]:
                del _event_queues[run_id]


@report_router.get("/{run_id}/stream")
async def stream_cross_examination(run_id: str):
    """SSE endpoint for real-time cross-examination events.

    Client connects with EventSource and receives events as they happen.
    Events include analyzer/verifier messages, round results, and final verdict.
    """
    global _sse_loop
    # Capture the event loop on first SSE connection so worker threads can use it
    try:
        _sse_loop = asyncio.get_running_loop()
    except RuntimeError:
        pass

    _require_safe_id(run_id, "run_id")

    queue: asyncio.Queue = asyncio.Queue(maxsize=100)
    subscribers = _event_queues[run_id]
    while len(subscribers) >= _MAX_SSE_QUEUES_PER_RUN:
        oldest = subscribers.pop(0)
        try:  # tell the displaced viewer's generator to finish
            oldest.put_nowait({"type": "error", "message": "superseded by a newer connection"})
        except asyncio.QueueFull:
            pass
    subscribers.append(queue)

    return StreamingResponse(
        _sse_generator(run_id, queue),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@report_router.post("/{run_id}/inject")
async def inject_human_message(run_id: str, body: dict, request: Request):
    """Inject a human message into the cross-examination.

    The injected message steers the verifier and therefore the resulting
    verdict, so it requires an authenticated session and is attributed to that
    identity in the immutable audit log.

    Body:
        {"message": "你問錯了，應該問..."}
    """
    user_id, role = _resolve_authenticated_user(request)

    with _phoenix_report_span("report_inject_human", {"run_id": run_id}):
        message = body.get("message", "") if isinstance(body, dict) else None
        if not isinstance(message, str):
            raise HTTPException(status_code=400, detail="'message' must be a string")
        message = message.strip()

        if not message:
            raise HTTPException(status_code=400, detail="Missing 'message' field")

        _audit_report_write(
            action="RA_CROSS_EXAM_INJECTION",
            run_id=run_id,
            row_id="",
            user_id=user_id,
            role=role,
            before={},
            after={"message": message},
        )

        # Store message for the pipeline verifier to pick up
        with _pipeline_controls_lock:
            ctrl = _pipeline_controls.get(run_id)
            if ctrl:
                ctrl["injected_messages"].append(message)

        # Broadcast the human injection event to all SSE listeners
        event = {
            "type": "human_injection",
            "message": message,
            "user_id": user_id,
            "run_id": run_id,
        }
        emit_cross_exam_event(run_id, event)

        return JSONResponse(
            content={
                "success": True,
                "message": "Human injection stored and broadcast",
            }
        )


@report_router.post("/{run_id}/pause")
async def pause_cross_examination(run_id: str, request: Request):
    """Pause the pipeline/cross-examination for this run.

    No record is written (nothing to audit), but an unauthenticated caller
    could otherwise disrupt any run's pipeline, so a valid session is still
    required.
    """
    _resolve_authenticated_user(request)
    event = get_pause_event(run_id)
    if event:
        event.clear()  # Block pipeline threads waiting on this event
    emit_cross_exam_event(run_id, {"type": "pause", "run_id": run_id})
    return JSONResponse(content={"success": True, "message": "Pipeline paused"})


@report_router.post("/{run_id}/resume")
async def resume_cross_examination(run_id: str, request: Request):
    """Resume the pipeline/cross-examination for this run. See pause note above."""
    _resolve_authenticated_user(request)
    event = get_pause_event(run_id)
    if event:
        event.set()  # Unblock pipeline threads
    emit_cross_exam_event(run_id, {"type": "resume", "run_id": run_id})
    return JSONResponse(content={"success": True, "message": "Pipeline resumed"})


# ============================================================
# Cross-Examination History Endpoints
# ============================================================


@report_router.get("/crossexam/history")
async def get_crossexam_history():
    """List all cross-examination history records (pipeline P5 + daily sampling)."""
    try:
        from src.database.crossexam_store import get_crossexam_store

        store = get_crossexam_store()
        pipeline_records = store.get_all_records()
        all_records = []
        for r in pipeline_records:
            d = r.to_dict()
            d["source"] = "pipeline"
            all_records.append(d)

        try:
            from src.database.daily_crossexam_store import get_daily_crossexam_store

            daily_store = get_daily_crossexam_store()
            daily_records = daily_store.get_all_records()
            for r in daily_records:
                d = r.to_dict()
                d["source"] = "daily"
                all_records.append(d)
        except Exception:
            pass

        all_records.sort(key=lambda x: x.get("timestamp", ""), reverse=True)

        return JSONResponse(
            content={
                "records": all_records,
                "total": len(all_records),
                "needs_meta_analysis": store.needs_meta_analysis(),
            }
        )
    except Exception as e:
        logger.error(f"Failed to load crossexam history: {e}")
        raise _internal_error(e)


@report_router.get("/crossexam/history/{record_id}")
async def get_crossexam_record(record_id: str):
    """Get a single cross-examination record by ID."""
    try:
        from src.database.crossexam_store import get_crossexam_store

        store = get_crossexam_store()
        record = store.get_record(record_id)
        if not record:
            raise HTTPException(status_code=404, detail=f"Record {record_id} not found")
        return JSONResponse(content=record.to_dict())
    except HTTPException:
        raise
    except Exception as e:
        raise _internal_error(e)


@report_router.get("/crossexam/history/{record_id}/export/{fmt}")
async def export_crossexam_record(
    record_id: str,
    fmt: str,
    lang: str = Query(default=DEFAULT_LANG),
):
    """Export a single cross-exam record as Word or Excel.

    fmt: 'word' or 'excel'
    """
    if fmt not in ("word", "excel"):
        raise HTTPException(status_code=400, detail="Format must be 'word' or 'excel'")

    try:
        from src.database.crossexam_store import get_crossexam_store

        store = get_crossexam_store()
        record = store.get_record(record_id)
        if not record:
            raise HTTPException(status_code=404, detail=f"Record {record_id} not found")

        from src.utils.crossexam_export import (
            export_crossexam_record_word,
            export_crossexam_record_excel,
        )

        if fmt == "word":
            filepath = export_crossexam_record_word(record.to_dict(), lang=lang)
        else:
            filepath = export_crossexam_record_excel(record.to_dict(), lang=lang)

        content_type = (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            if fmt == "word"
            else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        return FileResponse(filepath, media_type=content_type, filename=filepath.name)

    except HTTPException:
        raise
    except ImportError:
        raise HTTPException(status_code=500, detail="Export dependencies not available")
    except Exception as e:
        raise _internal_error(e)


# ============================================================
# Deep Report Export Endpoints
# ============================================================


@report_router.get("/{run_id}/export/deep_{fmt}")
async def export_deep_report(
    run_id: str,
    fmt: str,
    lang: str = Query(default=DEFAULT_LANG),
):
    """Export a full report including ALL LLM interactions.

    This is the "完整匯出" (Full Export) — includes comparison table,
    LLM interaction logs, cross-examination dialogue, and meta analysis.

    fmt: 'word' or 'excel' (URL: /export/deep_word or /export/deep_excel)
    """
    if fmt not in ("word", "excel"):
        raise HTTPException(status_code=400, detail="Format must be 'word' or 'excel'")

    table = await _load_table(run_id)
    # Interaction log, cross-exam record and the docx / xlsx build: blocking
    # work, done in a worker thread (see export_report).
    _content, content_type, dl_filename = await asyncio.to_thread(
        _build_deep_export, table, run_id, fmt, lang
    )
    import io as _io

    return StreamingResponse(
        _io.BytesIO(_content),
        media_type=content_type,
        headers={"Content-Disposition": f'attachment; filename="{dl_filename}"'},
    )


def _build_deep_export(table: ComparisonTable, run_id: str, fmt: str, lang: str):
    """Build the full (deep) report; returns ``(bytes, content_type, filename)`` (sync)."""
    flat_rows = table.to_flat_rows(lang=lang)
    summary = table.summary()

    # Load interaction log
    interactions = None
    try:
        from src.database.interaction_log import load_interaction_log

        ilog = load_interaction_log(run_id)
        if ilog:
            interactions = ilog.get_interactions()
    except Exception:
        pass

    # Fallback: synthesize interactions from state for runs that predate log_interaction()
    if not interactions:
        try:
            interactions = _build_interactions_from_state(table._state.get_all_rows())
            logger.info(
                f"[deep_report] Synthesized {len(interactions)} interactions from state "
                f"for run {run_id} (no interaction log found)"
            )
        except Exception as _e:
            logger.warning(f"[deep_report] Could not synthesize interactions from state: {_e}")

    # Load crossexam record
    crossexam_record = None
    try:
        from src.database.crossexam_store import get_crossexam_store

        store = get_crossexam_store()
        record = store.get_record_by_run_id(run_id)
        if record:
            crossexam_record = record.to_dict()
    except Exception:
        pass

    # Load meta-analysis (if available)
    meta_analysis = None
    try:
        from src.analysis.crossexam_qa_agent import get_latest_meta_analysis

        ma = get_latest_meta_analysis()
        if ma:
            meta_analysis = ma.llm_response
    except Exception:
        pass

    qa_audit_summary = getattr(table.state, "qa_audit_summary", None)

    try:
        from src.utils.crossexam_export import (
            export_deep_report_word,
            export_deep_report_excel,
        )
        import io as _io
        import tempfile as _tempfile
        import os as _os

        _progress = table.state.progress_summary()
        _data_quality = table.state.data_quality_summary
        _source_check = table.state.source_check_summary
        _skipped_phases = list(table.state.skipped_phases or [])

        content_type = (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            if fmt == "word"
            else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        dl_filename = f"deep_report_{run_id}.{'docx' if fmt == 'word' else 'xlsx'}"

        _suffix = ".docx" if fmt == "word" else ".xlsx"
        _tmp_fd, _tmp_path = _tempfile.mkstemp(suffix=_suffix)
        _os.close(_tmp_fd)
        try:
            if fmt == "word":
                export_deep_report_word(
                    run_id, flat_rows, summary, interactions, crossexam_record,
                    meta_analysis, qa_audit_summary, lang=lang, progress=_progress,
                    data_quality=_data_quality, source_check=_source_check,
                    skipped_phases=_skipped_phases,
                    output_path=Path(_tmp_path),
                )
            else:
                export_deep_report_excel(
                    run_id, flat_rows, summary, interactions, crossexam_record,
                    meta_analysis, qa_audit_summary, lang=lang, progress=_progress,
                    data_quality=_data_quality, source_check=_source_check,
                    skipped_phases=_skipped_phases,
                    output_path=Path(_tmp_path),
                )
            with open(_tmp_path, "rb") as _f:
                _content = _f.read()
        finally:
            try:
                _os.unlink(_tmp_path)
            except OSError:
                pass

        return _content, content_type, dl_filename

    except ImportError:
        raise HTTPException(status_code=500, detail="Export dependencies not available")
    except Exception as e:
        logger.exception(f"Deep report export failed: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


# ============================================================
# Meta-Analysis Endpoints
# ============================================================


@report_router.get("/crossexam/meta-analysis")
async def get_meta_analysis():
    """Get the latest meta-analysis results."""
    try:
        from src.analysis.crossexam_qa_agent import get_latest_meta_analysis

        result = get_latest_meta_analysis()
        if not result:
            return JSONResponse(
                content={"available": False, "message": "No meta-analysis available"}
            )
        return JSONResponse(content={"available": True, **result.to_dict()})
    except Exception as e:
        raise _internal_error(e)


@report_router.get("/crossexam/meta-analysis/export/{fmt}")
async def export_meta_analysis(
    fmt: str,
    lang: str = Query(default=DEFAULT_LANG),
):
    """Export meta-analysis report as Word or Excel.

    fmt: 'word' or 'excel'
    """
    if fmt not in ("word", "excel"):
        raise HTTPException(status_code=400, detail="Format must be 'word' or 'excel'")

    try:
        from src.analysis.crossexam_qa_agent import get_latest_meta_analysis
        from src.utils.crossexam_export import (
            export_deep_report_word,
            export_deep_report_excel,
        )

        result = get_latest_meta_analysis()
        if not result:
            raise HTTPException(status_code=404, detail="No meta-analysis available")

        # Export as a standalone report with just the meta-analysis section
        meta_analysis = result.llm_response
        run_id_for_export = f"meta_analysis_{result.analysis_id}"
        if fmt == "word":
            filepath = export_deep_report_word(
                run_id_for_export, [], {}, None, None, meta_analysis, lang=lang,
            )
        else:
            filepath = export_deep_report_excel(
                run_id_for_export, [], {}, None, None, meta_analysis, lang=lang,
            )

        content_type = (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            if fmt == "word"
            else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        return FileResponse(filepath, media_type=content_type, filename=filepath.name)

    except HTTPException:
        raise
    except Exception as e:
        raise _internal_error(e)


@report_router.get("/{run_id}/interactions")
async def get_interaction_log(run_id: str):
    """Get all LLM interaction logs for a pipeline run."""
    _require_safe_id(run_id, "run_id")  # becomes <run_id>_interactions.json
    try:
        from src.database.interaction_log import load_interaction_log

        ilog = load_interaction_log(run_id)
        if not ilog:
            return JSONResponse(content={"available": False, "interactions": []})
        return JSONResponse(content={"available": True, **ilog.to_dict()})
    except Exception as e:
        raise _internal_error(e)


# ============================================================
# Phase Configuration (custom phase skip)
# ============================================================

_custom_skip_phases: list[str] = []

SKIPPABLE_PHASES = {"phase_2", "phase_4", "phase_5", "phase_6"}


@report_router.post("/phase-config")
async def set_phase_config(request: Request):
    """Set which phases to skip. Only optional phases (P2, P4, P5, P6) allowed."""
    global _custom_skip_phases
    try:
        body = await request.json()
        requested = body.get("skip_phases", []) if isinstance(body, dict) else None
        # A list of strings only: an unhashable item made "p in …" a 500.
        if not isinstance(requested, list) or not all(isinstance(p, str) for p in requested):
            raise HTTPException(status_code=400, detail="'skip_phases' must be a list of strings")
        validated = [p for p in requested if p in SKIPPABLE_PHASES]
        # Skipping phases changes how every later run is analysed.
        user_id, role = _resolve_authenticated_user(request)
        _audit_report_write(
            action="REPORT_PHASE_CONFIG_CHANGE",
            run_id="settings",
            row_id="custom_skip_phases",
            user_id=user_id,
            role=role,
            before={"skip_phases": list(_custom_skip_phases)},
            after={"skip_phases": validated},
        )
        _custom_skip_phases = validated
        try:
            from src.utils.app_settings import set_app_setting

            set_app_setting("custom_skip_phases", _custom_skip_phases)
        except Exception:
            pass
        return JSONResponse(content={"skip_phases": _custom_skip_phases})
    except HTTPException:
        raise
    except Exception as e:
        raise _internal_error(e)


@report_router.get("/phase-config")
async def get_phase_config():
    """Get current phase skip configuration."""
    return JSONResponse(content={"skip_phases": _custom_skip_phases})


def get_custom_skip_phases() -> list[str]:
    """Get current custom skip phases (for pipeline runner integration)."""
    return list(_custom_skip_phases)


# ============================================================
# MDSAP Cross-Exam Toggle
# ============================================================


# Default when the toggle was never saved.  Must equal the default every
# reader uses (app.py's daily-audit scheduler, run_daily_audit's
# mdsap_enabled=False): with True here the page showed MDSAP verification
# switched ON while every audit ran with it OFF.
_MDSAP_VERIFY_DEFAULT = False


def _load_mdsap_from_settings() -> bool:
    """Load MDSAP verify state from persisted app settings."""
    try:
        from src.utils.app_settings import get_app_setting

        return bool(get_app_setting("mdsap_verify_enabled", _MDSAP_VERIFY_DEFAULT))
    except Exception:
        return _MDSAP_VERIFY_DEFAULT


def _daily_audit_kwargs(incomplete_countries: Optional[list] = None) -> dict:
    """Settings-dependent keyword arguments of EVERY ``run_daily_audit`` call here.

    The feedback re-evaluation used to call it without ``mdsap_enabled`` /
    ``incomplete_countries``, so its score was computed under other settings
    than the audit it re-evaluated.  No ``store=``: the audit picks the daily
    cross-exam store itself (passing the pipeline store was wrong).
    """
    return {
        "incomplete_countries": list(incomplete_countries or []),
        "mdsap_enabled": _load_mdsap_from_settings(),
    }


def _is_daily_audit_error(exc: BaseException) -> bool:
    try:
        from src.analysis.daily_audit import DailyAuditError
    except Exception:  # older daily_audit without the class
        return False
    return isinstance(exc, DailyAuditError)


def _daily_audit_failure(exc: BaseException) -> Optional[JSONResponse]:
    """HTTP 502 ``{"failed": true, "error": …}`` for a failed audit / review.

    ``run_daily_audit`` / ``run_daily_sampling_crossexam`` /
    ``run_10day_meta_review`` raise ``DailyAuditError`` when the model call
    failed or its reply held no usable score: nothing was saved, and the page
    shows the reason (the message is written by daily_audit for the user and
    holds no secrets).  Any other exception → None (the caller answers 500).
    """
    if not _is_daily_audit_error(exc):
        return None
    logger.warning(f"Daily audit / meta review failed: {exc}")
    # ``detail`` is the key the page's ``apiFetch`` shows; ``error`` is kept
    # for existing callers.
    return JSONResponse(
        status_code=502,
        content={"failed": True, "error": str(exc), "detail": str(exc)},
    )


_mdsap_verify_enabled: bool = _load_mdsap_from_settings()


def _load_skip_phases_from_settings() -> list[str]:
    """Load custom skip phases from persisted app settings."""
    try:
        from src.utils.app_settings import get_app_setting

        saved = get_app_setting("custom_skip_phases", [])
        return [p for p in saved if p in SKIPPABLE_PHASES]
    except Exception:
        return []


_custom_skip_phases = _load_skip_phases_from_settings()


@report_router.post("/crossref/mdsap-verify")
async def set_mdsap_verify(request: Request):
    """Enable or disable MDSAP cross-examination verification."""
    global _mdsap_verify_enabled
    try:
        body = await request.json()
        new_value = bool(body.get("enabled", True))
        user_id, role = _resolve_authenticated_user(request)
        _audit_report_write(
            action="REPORT_MDSAP_VERIFY_TOGGLE",
            run_id="settings",
            row_id="mdsap_verify_enabled",
            user_id=user_id,
            role=role,
            before={"enabled": _mdsap_verify_enabled},
            after={"enabled": new_value},
        )
        _mdsap_verify_enabled = new_value
        try:
            from src.utils.app_settings import set_app_setting

            set_app_setting("mdsap_verify_enabled", _mdsap_verify_enabled)
        except Exception:
            pass
        return JSONResponse(content={"enabled": _mdsap_verify_enabled})
    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"MDSAP toggle failed: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


@report_router.get("/crossref/mdsap-verify")
async def get_mdsap_verify():
    """Get current MDSAP cross-examination verification state.

    Read through the same helper (same default) the daily audit uses, so the
    page never shows a state the audit does not run with.
    """
    return JSONResponse(content={"enabled": _load_mdsap_from_settings()})


# ============================================================
# Daily Audit Endpoints
# ============================================================


@report_router.get("/daily-audit/history")
async def get_daily_audit_history(limit: int = Query(30, ge=1, le=365)):
    """Get daily audit history records."""
    try:
        from src.analysis.daily_audit import get_daily_audit_history

        records = get_daily_audit_history(limit=limit)
        return JSONResponse(
            content={
                "records": [r.to_dict() for r in records],
                "count": len(records),
            }
        )
    except ImportError:
        return JSONResponse(content={"records": [], "count": 0})
    except Exception as e:
        raise _internal_error(e)


@report_router.post("/daily-audit/run")
async def run_daily_audit_endpoint(request: Request):
    """Trigger a daily audit run with pre-examination regulation freshness check.

    Flow:
      1. Freshness check (regulation versions)
      2. Read MDSAP toggle from app_settings
      3. Run daily sampling cross-exam (Phase 5 on 20% sample)
      4. Run daily audit (Dim A + Dim B evaluation)
    """
    try:
        from src.analysis.daily_audit import (
            run_daily_audit,
            run_daily_sampling_crossexam,
        )
        from src.services.regulatory_crawler import check_regulation_freshness

        # A daily audit creates new audit records: record who triggered it.
        user_id, role = _resolve_authenticated_user(request)
        _audit_report_write(
            action="REPORT_DAILY_AUDIT_RUN",
            run_id="daily-audit",
            row_id="",
            user_id=user_id,
            role=role,
            before={},
            after={"triggered": True},
        )

        # Step 0: Pre-cross-examination regulation freshness check
        # Requirement: 交叉詰問前要確認當前當作基準的ISO 13485與MDSAP為最新版
        freshness = await check_regulation_freshness()
        freshness_announcement = None
        if freshness.get("announcement_needed"):
            freshness_announcement = {
                "en": freshness.get("announcement_text", ""),
                "zh": freshness.get("announcement_text_zh", ""),
            }
            logger.warning(
                "Regulation freshness check: announcement needed. %s",
                freshness.get("announcement_text", ""),
            )

        # Get LLM completion function from app state
        llm_fn = _get_llm_completion_fn(request)

        # Get user language and model name
        lang = "zh-TW"
        model_name = "default"
        try:
            from src.utils.user_settings import load_user_settings

            settings = load_user_settings()
            lang = settings.get("language", DEFAULT_LANG)
            model_name = settings.get("model_name", "default")
        except Exception:
            pass

        # MDSAP toggle + incomplete countries: one helper for every audit call.
        country_data = freshness.get("country_completeness", {}) or {}
        audit_kwargs = _daily_audit_kwargs(country_data.get("incomplete_countries", []))
        mdsap_on = audit_kwargs["mdsap_enabled"]

        # The three steps below are synchronous and make many LLM calls (several
        # minutes).  Run directly in this coroutine they froze the whole server
        # — chat sessions, SSE streams, every other request — until the audit
        # was done, so each runs in a worker thread.

        # Step 1: Run daily sampling cross-exam (Phase 5 on 20% sample)
        # This produces fresh DailyCrossExamStore records with correct MDSAP flag
        await asyncio.to_thread(
            run_daily_sampling_crossexam,
            llm_completion_fn=llm_fn,
            model=model_name,
            mdsap_enabled=mdsap_on,
            lang=lang,
        )

        # Step 2: Run daily audit (Dim A + Dim B evaluation).  No store= here:
        # the audit reads the DAILY cross-exam store by itself; the pipeline
        # store passed before made every API-triggered audit fail.
        result = await asyncio.to_thread(
            run_daily_audit,
            llm_completion_fn=llm_fn,
            lang=lang,
            **audit_kwargs,
        )

        # Check for deviation and send Chainlit announcement if needed
        if result.deviation_detected:
            _send_deviation_announcement(result)

        # Auto-trigger meta review if 10+ daily records since last meta review
        meta_auto = None
        try:
            meta_auto = await asyncio.to_thread(
                _maybe_auto_trigger_meta_review, llm_fn, lang
            )
        except Exception as e:
            logger.warning(f"Auto meta-review trigger failed (non-fatal): {e}")

        response = result.to_dict()
        # Attach freshness check results and announcement
        response["regulation_freshness"] = freshness
        if freshness_announcement:
            response["freshness_announcement"] = freshness_announcement
        # Attach per-country upload reminders from storage layer
        try:
            from src.storage.mdsap_markdown_storage import get_mdsap_markdown_store

            upload_reminders = get_mdsap_markdown_store().get_upload_reminders()
            if upload_reminders:
                response["upload_reminders"] = upload_reminders
        except Exception:
            pass  # non-fatal
        if meta_auto:
            response["meta_review_auto_triggered"] = True
            response["meta_review_summary"] = meta_auto
        return JSONResponse(content=response)
    except HTTPException:
        raise
    except ImportError as e:
        logger.error(f"Daily audit module not available: {e}")
        raise HTTPException(status_code=501, detail="Daily audit module not available")
    except Exception as e:
        failure = _daily_audit_failure(e)
        if failure is not None:
            return failure
        logger.exception(f"Daily audit failed: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


@report_router.get("/regulation-freshness")
async def check_freshness_endpoint():
    """Check regulation freshness (ISO 13485 + MDSAP) before cross-examination."""
    try:
        from src.services.regulatory_crawler import check_regulation_freshness

        result = await check_regulation_freshness()
        return JSONResponse(content=result)
    except Exception as e:
        logger.error(f"Regulation freshness check failed: {e}")
        raise _internal_error(e)


@report_router.get("/daily-audit/meta-review")
async def get_meta_review():
    """Get the latest 10-day meta review results."""
    try:
        from src.analysis.daily_audit import get_latest_meta_review

        result = get_latest_meta_review()
        if not result:
            return JSONResponse(
                content={"available": False, "message": "No meta review available"}
            )
        return JSONResponse(content={"available": True, **result.to_dict()})
    except ImportError:
        return JSONResponse(
            content={"available": False, "message": "Module not available"}
        )
    except Exception as e:
        raise _internal_error(e)


@report_router.post("/daily-audit/meta-review")
async def run_meta_review_endpoint(request: Request):
    """Trigger a 10-day meta review."""
    try:
        from src.analysis.daily_audit import run_10day_meta_review

        user_id, role = _resolve_authenticated_user(request)
        _audit_report_write(
            action="REPORT_META_REVIEW_RUN",
            run_id="daily-audit",
            row_id="meta-review",
            user_id=user_id,
            role=role,
            before={},
            after={"triggered": True},
        )

        llm_fn = _get_llm_completion_fn(request)

        lang = "zh-TW"
        try:
            from src.utils.user_settings import load_user_settings

            settings = load_user_settings()
            lang = settings.get("language", DEFAULT_LANG)
        except Exception:
            pass

        # Synchronous LLM work → worker thread (see run_daily_audit_endpoint).
        result = await asyncio.to_thread(
            run_10day_meta_review,
            llm_completion_fn=llm_fn,
            lang=lang,
        )

        # Send announcement if deviations found
        if result.deviation_summary:
            _send_meta_review_announcement(result)

        return JSONResponse(content=result.to_dict())
    except HTTPException:
        raise
    except ImportError as e:
        logger.error(f"Daily audit module not available: {e}")
        raise HTTPException(status_code=501, detail="Daily audit module not available")
    except Exception as e:
        failure = _daily_audit_failure(e)
        if failure is not None:
            return failure
        logger.exception(f"Meta review failed: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


@report_router.get("/daily-audit/history/{audit_id}/export/{fmt}")
async def export_audit_record(audit_id: str, fmt: str, lang: str = Query(default=DEFAULT_LANG)):
    """Export a single daily audit record as Word or Excel."""
    if fmt not in ("word", "excel"):
        raise HTTPException(status_code=400, detail="Format must be 'word' or 'excel'")

    try:
        from src.analysis.daily_audit import (
            get_daily_audit_history,
            export_daily_audit_word,
            export_daily_audit_excel,
        )

        # Find the record
        records = get_daily_audit_history(limit=365)
        target = None
        for r in records:
            if r.audit_id == audit_id:
                target = r
                break

        if not target:
            raise HTTPException(
                status_code=404, detail=f"Audit record {audit_id} not found"
            )

        if fmt == "word":
            filepath = export_daily_audit_word(target, lang=lang)
        else:
            filepath = export_daily_audit_excel(target, lang=lang)

        content_type = (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            if fmt == "word"
            else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        return FileResponse(filepath, media_type=content_type, filename=filepath.name)

    except HTTPException:
        raise
    except Exception as e:
        raise _internal_error(e)


@report_router.get("/daily-audit/export/{fmt}")
async def export_latest_audit(fmt: str, lang: str = Query(default=DEFAULT_LANG)):
    """Export the latest daily audit record as Word or Excel."""
    if fmt not in ("word", "excel"):
        raise HTTPException(status_code=400, detail="Format must be 'word' or 'excel'")

    try:
        from src.analysis.daily_audit import (
            get_daily_audit_history,
            export_daily_audit_word,
            export_daily_audit_excel,
        )

        records = get_daily_audit_history(limit=1)
        if not records:
            raise HTTPException(status_code=404, detail="No audit records available")

        if fmt == "word":
            filepath = export_daily_audit_word(records[0], lang=lang)
        else:
            filepath = export_daily_audit_excel(records[0], lang=lang)

        content_type = (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            if fmt == "word"
            else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        return FileResponse(filepath, media_type=content_type, filename=filepath.name)

    except HTTPException:
        raise
    except Exception as e:
        raise _internal_error(e)


@report_router.get("/daily-audit/meta-review/export/{fmt}")
async def export_meta_review_report(fmt: str):
    """Export the latest 10-day meta review as Word or Excel."""
    if fmt not in ("word", "excel"):
        raise HTTPException(status_code=400, detail="Format must be 'word' or 'excel'")

    try:
        from src.analysis.daily_audit import (
            get_latest_meta_review,
            export_meta_review_word,
            export_meta_review_excel,
        )

        result = get_latest_meta_review()
        if not result:
            raise HTTPException(status_code=404, detail="No meta review available")

        if fmt == "word":
            filepath = export_meta_review_word(result)
        else:
            filepath = export_meta_review_excel(result)

        content_type = (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            if fmt == "word"
            else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        return FileResponse(filepath, media_type=content_type, filename=filepath.name)

    except HTTPException:
        raise
    except Exception as e:
        raise _internal_error(e)


# ============================================================
# Deviation Announcement Helpers (Chainlit push)
# ============================================================


def _get_llm_completion_fn(request: Request):
    """Extract LLM completion function from app state."""
    # Try to get from app state (set by pipeline runner)
    app = request.app
    llm_fn = getattr(app.state, "llm_completion_fn", None)
    if llm_fn:
        return llm_fn

    # Fallback: create a provider manager and use its completion method.
    # The key is the one the *requesting* user registered in their chat session
    # (llm_providers.remember_user_api_key) — never a process-wide environment
    # variable that the last user to type a key would have overwritten.  No
    # registered key -> api_key=None -> the server's own configuration.
    try:
        from src.llm_providers import (
            create_provider_manager,
            get_default_provider,
            get_user_api_key,
        )

        user_id, _role = _resolve_authenticated_user(request)
        provider_id = get_default_provider()
        api_key = get_user_api_key(user_id, provider_id) or None
        manager = create_provider_manager(provider_id, api_key=api_key)
        return manager.completion
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(
            status_code=503,
            detail="LLM completion function not available. Run an analysis first.",
        )


def _get_llm_completion_fn_standalone(user_id: Optional[str] = None):
    """Get LLM completion function without a Request object.

    Used by background schedulers that don't have an active HTTP request.
    Creates an LLMProviderManager from saved user settings.
    Returns None if no LLM function is available.

    ``user_id`` (optional): the authenticated user the work is done for; their
    registered key (``llm_providers.get_user_api_key``) is used when present.
    Otherwise ``api_key=None`` lets ``create_provider_manager`` use the key
    scoped to the calling Chainlit context, or the server's own configuration.
    """
    try:
        from src.utils.user_settings import load_user_settings
        from src.llm_providers import create_provider_manager, get_user_api_key

        settings = load_user_settings()
        provider_id = settings.get("provider_id") if settings else None
        if not provider_id:
            logger.debug("No provider_id in saved settings for standalone LLM fn")
            return None

        api_key = get_user_api_key(user_id or "", provider_id) or None
        manager = create_provider_manager(provider_id, api_key=api_key)
        return manager.completion
    except Exception as e:
        logger.debug(f"Failed to create standalone LLM fn: {e}")
        return None


def _maybe_auto_trigger_meta_review(llm_fn, lang: str = "zh-TW") -> dict | None:
    """Auto-trigger 10-day meta review if enough daily records have accumulated.

    Requirement: 10筆後的當天要顯示當天的交叉詰問與10天的交叉詰問報告
    (After 10 records, display today's cross-examination AND
     10-day cross-examination report with improvement recommendations.)

    Returns meta review summary dict, or None if not triggered.
    """
    from src.analysis.daily_audit import (
        get_daily_audit_history,
        get_latest_meta_review,
        run_10day_meta_review,
    )

    # The meta review works on one result per date (the last 10 dates that
    # have one), so the trigger counts DISTINCT audit dates: counting saved
    # files fired after one busy day with ten audits.
    daily_records = get_daily_audit_history(limit=365)
    audit_dates = {str(getattr(r, "audit_date", "") or "") for r in daily_records}
    audit_dates.discard("")
    if len(audit_dates) < 10:
        return None

    # Check if a meta review has already been run that covers recent records
    latest_meta = get_latest_meta_review()
    if latest_meta:
        # Only trigger when 10+ new audit DATES exist since the last review.
        meta_end = str(getattr(latest_meta, "period_end", "") or "")
        dates_since_meta = {d for d in audit_dates if d > meta_end}
        if len(dates_since_meta) < 10:
            return None

    logger.info(
        "Auto-triggering 10-day meta review: %d audit dates available",
        len(audit_dates),
    )

    # May raise (DailyAuditError when the model reply is unusable): the caller
    # logs it and the daily audit result is still returned.
    meta_result = run_10day_meta_review(
        llm_completion_fn=llm_fn,
        lang=lang,
    )

    # Send the meta review announcement via Chainlit
    try:
        _send_meta_review_announcement(meta_result)
    except Exception as e:
        logger.warning(f"Meta review announcement failed: {e}")

    return {
        "period_start": meta_result.period_start,
        "period_end": meta_result.period_end,
        "avg_dim_a": meta_result.avg_dim_a,
        "avg_dim_b": meta_result.avg_dim_b,
        # The model may return null for any of these (F15).
        "trend_analysis": (meta_result.trend_analysis or "")[:300],
        "recommendations": list(meta_result.recommendations or [])[:5],
        "deviation_summary": (meta_result.deviation_summary or "")[:200],
    }


# Strong references to announcement tasks that are still running.  The event
# loop only keeps a weak reference to a task, so one that nobody holds can be
# garbage-collected before it has sent its message.
_announcement_tasks: set = set()


def _announcement_done(what: str, task) -> None:
    """Done-callback: drop the reference and log a failure (never raises)."""
    _announcement_tasks.discard(task)
    try:
        if task.cancelled():
            logger.warning("%s announcement was cancelled before it was sent", what)
            return
        exc = task.exception()
    except Exception as cb_exc:  # pragma: no cover - defensive
        logger.warning("%s announcement: could not read the outcome: %s", what, cb_exc)
        return
    if exc is not None:
        logger.warning("%s announcement failed: %s", what, exc)


def _announcement_target():
    """``(loop, context)`` the registered chat sender belongs to, or ``(None, None)``.

    ``pipeline_runner`` records both when a chat session registers its
    ``send_message_fn``: the event loop the session lives on, and a copy of the
    context variables of that moment (Chainlit finds the session a message
    belongs to through a context variable, not through the function).
    """
    try:
        from src.analysis import pipeline_runner as _pr

        return (
            getattr(_pr, "_pipeline_send_loop", None),
            getattr(_pr, "_pipeline_send_context", None),
        )
    except Exception:
        return None, None


def _dispatch_announcement(send_fn, msg: str, what: str) -> bool:
    """Send a chat announcement in the background.  Returns True if scheduled.

    ``send_fn`` is the coroutine function of the Chainlit session that started
    the last pipeline run.

    The old code used ``asyncio.get_event_loop()`` + ``ensure_future()``, which
    lost the announcement in every case that matters:

    * these functions are reached from worker threads (the daily audit and the
      meta review run in ``asyncio.to_thread``), where ``get_event_loop()``
      raises — swallowed as a warning, nothing sent;
    * on the loop the task was referenced by nobody, so it could be
      garbage-collected unsent and a failure only surfaced as "Task exception
      was never retrieved";
    * from a report-API request the task ran without the chat session's
      context variables, so Chainlit could not tell which session to send to.

    Now the coroutine is started on the loop the sender belongs to (from any
    thread), inside the context recorded with it; the task is kept until it is
    done and its outcome is logged.  Without a usable loop the announcement is
    skipped with a log line — never run on a second, private event loop.
    """
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None

    loop, ctx = _announcement_target()
    if loop is None or loop.is_closed():
        loop, ctx = running, None  # nothing recorded: the loop we are on, if any
    if loop is None or (loop is not running and not loop.is_running()):
        logger.warning(
            "%s announcement not sent: the chat session's event loop is not available",
            what,
        )
        return False

    def _start() -> None:
        try:
            if ctx is not None:
                # A private copy per task: tasks must not share one Context.
                task = loop.create_task(send_fn(msg), context=ctx.copy())
            else:
                task = loop.create_task(send_fn(msg))
        except Exception as exc:
            logger.warning("%s announcement could not be started: %s", what, exc)
            return
        _announcement_tasks.add(task)
        task.add_done_callback(lambda t: _announcement_done(what, t))

    if loop is running:
        _start()
    else:
        try:
            loop.call_soon_threadsafe(_start)
        except RuntimeError as exc:  # loop closed between the check and the call
            logger.warning("%s announcement not sent: %s", what, exc)
            return False
    return True


def _send_deviation_announcement(result) -> None:
    """Send deviation alert to Chainlit (same pattern as upload reminder)."""
    try:
        from src.analysis.pipeline_runner import _pipeline_send_message_fn

        send_fn = _pipeline_send_message_fn
        if send_fn is None:
            logger.info("No Chainlit send_fn available for deviation alert")
            return

        msg = (
            f"\n\n⚠️ **稽核分數差異警告**\n\n"
            f"每日稽核分數出現偏差，請注意以下細節：\n"
            f"- 總分: {result.overall_score}/100\n"
            f"- 法規準確度 (Dim A): {result.dim_a_score}/100\n"
            f"- 交叉詰問品質 (Dim B): {result.dim_b_score}/100\n"
            f"- 偏差說明: {result.deviation_details}\n\n"
            f"系統將根據差異分析結果調整交叉詰問參數。"
            f"如您有任何意見，請在此提出。\n"
        )

        _dispatch_announcement(send_fn, msg, "Deviation")
    except Exception as e:
        logger.warning(f"Failed to send deviation announcement: {e}")


def _send_meta_review_announcement(result) -> None:
    """Send meta review deviation summary to Chainlit."""
    try:
        from src.analysis.pipeline_runner import _pipeline_send_message_fn

        send_fn = _pipeline_send_message_fn
        if send_fn is None:
            return

        msg = (
            f"\n\n🧠 **10日總檢報告**\n\n"
            f"過去 10 天的稽核結果已完成總檢：\n"
            f"- 平均 Dim A (法規準確度): {result.avg_dim_a:.0f}/100\n"
            f"- 平均 Dim B (交叉詰問品質): {result.avg_dim_b:.0f}/100\n"
            f"\n{result.deviation_summary or ''}\n\n"
            f"如您有任何意見或建議，請在此提出。\n"
        )

        _dispatch_announcement(send_fn, msg, "Meta review")
    except Exception as e:
        logger.warning(f"Failed to send meta review announcement: {e}")


# ============================================================
# User Feedback CRUD + Re-evaluation Endpoints
# ============================================================


@report_router.post("/daily-audit/feedback")
async def submit_feedback(request: Request):
    """Submit user feedback for a daily audit or meta review, then re-evaluate."""
    with _phoenix_report_span("report_submit_feedback"):
        try:
            body = await request.json()
            audit_type = body.get("audit_type", "daily")  # 'daily' | 'meta'
            target_id = body.get("target_id", "")
            feedback_text = body.get("feedback_text", "").strip()

            if not feedback_text:
                raise HTTPException(status_code=400, detail="feedback_text is required")
            if audit_type not in ("daily", "meta"):
                raise HTTPException(
                    status_code=400, detail="audit_type must be 'daily' or 'meta'"
                )

            from src.analysis.daily_audit import save_feedback

            user_id, role = _resolve_authenticated_user(request)
            _audit_report_write(
                action="REPORT_AUDIT_FEEDBACK_CREATE",
                run_id="daily-audit",
                row_id=str(target_id or ""),
                user_id=user_id,
                role=role,
                before={},
                after={"audit_type": audit_type, "feedback_text": feedback_text},
            )

            fb = save_feedback(
                audit_type=audit_type, target_id=target_id, feedback_text=feedback_text
            )

            # Trigger re-evaluation with feedback context
            re_eval_result = None
            try:
                re_eval_result = await _run_reeval_with_feedback(
                    request, audit_type, fb
                )
            except Exception as e:
                logger.warning(f"Re-evaluation failed after feedback: {e}")

            return JSONResponse(
                content={
                    "success": True,
                    "feedback": fb.to_dict(),
                    "re_evaluation": re_eval_result,
                }
            )
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Submit feedback failed: {e}")
            raise _internal_error(e)


@report_router.get("/daily-audit/feedback")
async def list_feedback():
    """List all active feedback records."""
    try:
        from src.analysis.daily_audit import get_all_feedback

        records = get_all_feedback()
        return JSONResponse(
            content={
                "records": [fb.to_dict() for fb in records],
                "total": len(records),
            }
        )
    except ImportError:
        return JSONResponse(content={"records": [], "total": 0})
    except Exception as e:
        raise _internal_error(e)


@report_router.put("/daily-audit/feedback/{feedback_id}")
async def update_feedback_endpoint(feedback_id: str, request: Request):
    """Update an existing feedback record's text."""
    try:
        body = await request.json()
        new_text = body.get("feedback_text", "").strip()
        if not new_text:
            raise HTTPException(status_code=400, detail="feedback_text is required")
        _require_safe_id(feedback_id, "feedback_id")

        from src.analysis.daily_audit import get_feedback_by_id, update_feedback

        previous = get_feedback_by_id(feedback_id)
        if previous is None or previous.status == "deleted":
            raise HTTPException(
                status_code=404, detail=f"Feedback {feedback_id} not found"
            )
        user_id, role = _resolve_authenticated_user(request)
        _audit_report_write(
            action="REPORT_AUDIT_FEEDBACK_UPDATE",
            run_id="daily-audit",
            row_id=feedback_id,
            user_id=user_id,
            role=role,
            before={"feedback_text": previous.feedback_text},
            after={"feedback_text": new_text},
        )

        fb = update_feedback(feedback_id, new_text)
        if fb is None:
            raise HTTPException(
                status_code=404, detail=f"Feedback {feedback_id} not found"
            )

        return JSONResponse(content={"success": True, "feedback": fb.to_dict()})
    except HTTPException:
        raise
    except Exception as e:
        raise _internal_error(e)


@report_router.delete("/daily-audit/feedback/{feedback_id}")
async def delete_feedback_endpoint(feedback_id: str, request: Request):
    """Delete (soft) a feedback record."""
    try:
        _require_safe_id(feedback_id, "feedback_id")
        from src.analysis.daily_audit import delete_feedback, get_feedback_by_id

        previous = get_feedback_by_id(feedback_id)
        if previous is None:
            raise HTTPException(
                status_code=404, detail=f"Feedback {feedback_id} not found"
            )
        user_id, role = _resolve_authenticated_user(request)
        _audit_report_write(
            action="REPORT_AUDIT_FEEDBACK_DELETE",
            run_id="daily-audit",
            row_id=feedback_id,
            user_id=user_id,
            role=role,
            before={"status": previous.status},
            after={"status": "deleted"},
        )

        ok = delete_feedback(feedback_id)
        if not ok:
            raise HTTPException(
                status_code=404, detail=f"Feedback {feedback_id} not found"
            )
        return JSONResponse(content={"success": True, "deleted": feedback_id})
    except HTTPException:
        raise
    except Exception as e:
        raise _internal_error(e)


@report_router.get("/daily-audit/feedback/export/{fmt}")
async def export_feedback_records(fmt: str):
    """Export all active feedback records as Word or Excel."""
    if fmt not in ("word", "excel"):
        raise HTTPException(status_code=400, detail="Format must be 'word' or 'excel'")

    try:
        from datetime import datetime
        from src.analysis.daily_audit import get_all_feedback

        records = get_all_feedback()
        if not records:
            raise HTTPException(status_code=404, detail="No feedback records available")

        EXPORT_DIR = Path("data/exports")
        EXPORT_DIR.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")

        if fmt == "word":
            from docx import Document

            doc = Document()
            doc.add_heading("使用者意見紀錄 (User Feedback Records)", level=1)
            doc.add_paragraph(f"匯出時間: {datetime.now().isoformat()[:19]}")
            doc.add_paragraph(f"總計: {len(records)} 筆紀錄")
            doc.add_paragraph("")
            for fb in records:
                doc.add_heading(
                    f"[{fb.audit_type.upper()}] {fb.feedback_id}",
                    level=2,
                )
                doc.add_paragraph(f"建立時間: {fb.created_at}")
                doc.add_paragraph(f"更新時間: {fb.updated_at}")
                doc.add_paragraph(f"狀態: {fb.status}")
                doc.add_paragraph(f"目標: {fb.target_id or 'N/A'}")
                doc.add_paragraph(f"意見內容: {fb.feedback_text}")
                if fb.re_evaluation_score is not None:
                    doc.add_paragraph(f"重新評估分數: {fb.re_evaluation_score}")
                if fb.re_evaluation_id:
                    doc.add_paragraph(f"重新評估 ID: {fb.re_evaluation_id}")
                doc.add_paragraph("")

            try:
                from src.utils.crossref_export import append_crossref_table_word
                append_crossref_table_word(doc, lang="zh-TW")
            except Exception:
                pass
            filepath = EXPORT_DIR / f"feedback_records_{ts}.docx"
            doc.save(str(filepath))
            content_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

        else:  # excel
            from openpyxl import Workbook

            wb = Workbook()
            ws = wb.active
            ws.title = "Feedback Records"
            headers = [
                "ID",
                "類型",
                "目標",
                "意見內容",
                "建立時間",
                "更新時間",
                "狀態",
                "重新評估分數",
                "重新評估 ID",
            ]
            from src.utils.export_safe import neutralise_formulas, xl_row

            ws.append(headers)
            for fb in records:
                # Feedback text is typed by users: cleaned for openpyxl here,
                # formulas neutralised for the whole workbook before saving.
                ws.append(xl_row(
                    [
                        fb.feedback_id,
                        fb.audit_type,
                        fb.target_id or "",
                        fb.feedback_text,
                        fb.created_at,
                        fb.updated_at,
                        fb.status,
                        fb.re_evaluation_score
                        if fb.re_evaluation_score is not None
                        else "",
                        fb.re_evaluation_id or "",
                    ]
                ))
            # Auto-width
            from openpyxl.utils import get_column_letter as _get_col_letter_fb
            for idx, col in enumerate(ws.columns, 1):
                max_len = 0
                for cell in col:
                    if cell.value:
                        max_len = max(max_len, len(str(cell.value)))
                ws.column_dimensions[_get_col_letter_fb(idx)].width = min(max_len + 2, 60)

            try:
                from src.utils.crossref_export import append_crossref_table_excel
                append_crossref_table_excel(wb, lang="zh-TW")
            except Exception:
                pass
            filepath = EXPORT_DIR / f"feedback_records_{ts}.xlsx"
            neutralise_formulas(wb)
            safe_save_binary(filepath, wb.save)
            content_type = (
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            )

        return FileResponse(filepath, media_type=content_type, filename=filepath.name)

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"Export feedback failed: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


async def _run_reeval_with_feedback(
    request: Request, audit_type: str, fb
) -> dict | None:
    """Re-run daily audit with user feedback context appended to prompts."""
    try:
        llm_fn = _get_llm_completion_fn(request)
        lang = "zh-TW"
        try:
            from src.utils.user_settings import load_user_settings

            settings = load_user_settings()
            lang = settings.get("language", DEFAULT_LANG)
        except Exception:
            pass

        if audit_type == "daily":
            from src.analysis.daily_audit import (
                run_daily_audit,
                get_active_feedback_context,
            )

            feedback_ctx = get_active_feedback_context()
            # Same settings as the audit being re-evaluated (F12): MDSAP
            # toggle and that audit's incomplete-country list.
            audit_kwargs = _daily_audit_kwargs(
                _audit_incomplete_countries(getattr(fb, "target_id", ""))
            )
            # Synchronous LLM work → worker thread (see run_daily_audit_endpoint).
            result = await asyncio.to_thread(
                run_daily_audit,
                llm_completion_fn=llm_fn,
                lang=lang,
                feedback_context=feedback_ctx,
                **audit_kwargs,
            )
            # Update the feedback record with re-evaluation result
            fb.re_evaluation_id = result.audit_id
            fb.re_evaluation_score = result.overall_score
            from src.analysis.daily_audit import FEEDBACK_DIR
            from src.utils.safe_io import atomic_write_json

            atomic_write_json(FEEDBACK_DIR / f"{fb.feedback_id}.json", fb.to_dict())

            return {
                "audit_id": result.audit_id,
                "overall_score": result.overall_score,
                "dim_a_score": result.dim_a_score,
                "dim_b_score": result.dim_b_score,
            }
        elif audit_type == "meta":
            from src.analysis.daily_audit import (
                run_10day_meta_review,
                get_active_feedback_context,
            )

            feedback_ctx = get_active_feedback_context()
            result = await asyncio.to_thread(
                run_10day_meta_review,
                llm_completion_fn=llm_fn,
                lang=lang,
                feedback_context=feedback_ctx,
            )
            # Update the feedback record with re-evaluation result
            fb.re_evaluation_id = f"meta_{result.period_end}"
            fb.re_evaluation_score = int((result.avg_dim_a + result.avg_dim_b) / 2)
            from src.analysis.daily_audit import FEEDBACK_DIR
            from src.utils.safe_io import atomic_write_json

            atomic_write_json(FEEDBACK_DIR / f"{fb.feedback_id}.json", fb.to_dict())

            return {
                "avg_dim_a": result.avg_dim_a,
                "avg_dim_b": result.avg_dim_b,
            }
    except Exception as e:
        # D2: the failure is returned, not swallowed into None (which the page
        # could not tell apart from "no re-evaluation").  Success keeps its
        # shape; a failure is {"failed": True, "error": <reason>}.  Only a
        # DailyAuditError message (written for the user) is passed on.
        logger.warning(f"Re-evaluation failed: {e}")
        reason = str(e) if _is_daily_audit_error(e) else "Re-evaluation failed"
        return {"failed": True, "error": reason}
    return None


def _audit_incomplete_countries(audit_id: str) -> list:
    """``incomplete_countries`` of the stored daily audit ``audit_id`` ([] if unknown)."""
    if not audit_id:
        return []
    try:
        from src.analysis.daily_audit import get_daily_audit_history

        for record in get_daily_audit_history(limit=365):
            if getattr(record, "audit_id", None) == audit_id:
                return list(getattr(record, "incomplete_countries", None) or [])
    except Exception as e:
        logger.debug(f"Could not read audit {audit_id}: {e}")
    return []


# ============================================================
# Resume Trigger — lets the HTML report signal Chainlit to
# automatically resume an incomplete pipeline run
# ============================================================

class _ResumeTriggerRequest(BaseModel):
    run_id: str


@report_router.post("/resume-trigger")
async def post_resume_trigger(body: _ResumeTriggerRequest):
    """Write a pending resume request file that on_chat_start will detect.

    The HTML report calls this endpoint when the user clicks "Resume Analysis",
    then opens Chainlit in a new tab.  on_chat_start checks for this file
    (within a 60-second window) and auto-initiates the resume flow so the user
    does not have to type anything.
    """
    # on_chat_start later opens data/analysis_pipeline/<run_id>.json for it.
    run_id = _require_safe_id(body.run_id.strip(), "run_id")
    _pending_path = Path("data/.pending_resume_request.json")
    _pending_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"run_id": run_id, "ts": time.time()}
    try:
        # Atomic: on_chat_start may read the file while it is being written.
        from src.utils.safe_io import atomic_write_json

        atomic_write_json(_pending_path, payload)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not write trigger file: {exc}")
    return {"ok": True, "run_id": payload["run_id"]}


# ============================================================
# Route order
# ============================================================
# Starlette tries routes in declaration order and takes the first whose path
# pattern matches, so a parameterised route declared earlier hides a literal
# route declared later.  That had happened three times in this file:
#
#   GET /phase-config              was answered by GET /{run_id}
#   GET /regulation-freshness      was answered by GET /{run_id}
#   GET /daily-audit/export/{fmt}  was answered by GET /{run_id}/export/{fmt}
#
# (each returned 404 "Run '<name>' not found", so e.g. "export the latest daily
# audit" in the report page never worked).  Rather than depending on where a
# handler happens to sit in a 4,000-line file, the routes are ordered once
# here: position by position, a literal path segment is tried before a partly
# literal one ("deep_{fmt}") and that before a pure parameter ("{run_id}").
# The sort is stable, so routes of equal shape keep their declaration order.


def _route_specificity(route) -> tuple:
    """Sort key for :func:`_prioritise_static_routes` (smaller = tried first)."""
    key = []
    for segment in str(getattr(route, "path", "") or "").strip("/").split("/"):
        if "{" not in segment:
            key.append(0)  # literal
        elif segment.startswith("{") and segment.endswith("}") and segment.count("{") == 1:
            key.append(2)  # pure parameter
        else:
            key.append(1)  # partly literal
    return tuple(key)


def _prioritise_static_routes(router: APIRouter) -> None:
    """Order ``router.routes`` so that no route is hidden by a more general one."""
    router.routes.sort(key=_route_specificity)


_prioritise_static_routes(report_router)
