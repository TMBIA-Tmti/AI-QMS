"""
AI-QMS Chainlit - Common Utilities
===================================
Shared helper functions for both Main Agent and Doc Control profiles.
"""

import asyncio
import functools
import logging
import sys
import hashlib
import threading
from pathlib import Path



# Ensure project root is in path
PROJECT_ROOT = Path(__file__).parent.parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from src.config import ALLOWED_EXTENSIONS as _RAW_ALLOWED_EXTENSIONS
from src.llm_providers import (
    DEFAULT_PROVIDERS,
    create_provider_manager,
    remember_user_api_key,
    set_scoped_api_key,
)
from src.storage.markdown_storage import MarkdownStorageManager, POC_DOCUMENT_LIMIT

_logger = logging.getLogger(__name__)







# ============================================================
# Constants
# ============================================================

UPLOAD_FOLDER = Path("./uploads")

# Dotted-extension form of the single source of truth in src/config.py
# (which matches what the OCR pipeline can process — see
# src/ocr/vision_ocr.SUPPORTED_EXTENSIONS). Do not hardcode a separate list.
ALLOWED_EXTENSIONS = {f".{ext}" for ext in _RAW_ALLOWED_EXTENSIONS}


# ============================================================
# Helper Functions
# ============================================================


def ensure_upload_folder():
    """Ensure upload folder exists"""
    UPLOAD_FOLDER.mkdir(parents=True, exist_ok=True)


def calculate_file_hash(file_path: str) -> str:
    """Calculate SHA-256 hash of a file"""
    sha256 = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(4096), b""):
            sha256.update(chunk)
    return sha256.hexdigest()


# ============================================================
# Background coroutines started from worker threads
# ============================================================
#
# Upload processing runs in a worker thread (``asyncio.to_thread``), which has
# no running event loop, so ``asyncio.create_task`` there raises
# ``RuntimeError: no running event loop``.  That used to abort the upload right
# after the document was saved: it was never indexed in ChromaDB / LightRAG.
# ``run_coroutine_in_background`` hands the coroutine to the main loop
# (captured by the async caller with ``asyncio.get_running_loop()``) instead.

# Strong references to in-flight background work: the event loop keeps only
# weak references to tasks, so an otherwise unreferenced task can be garbage
# collected before it finishes.
_background_futures: set = set()
_background_futures_lock = threading.Lock()


def _forget_background_future(future) -> None:
    with _background_futures_lock:
        _background_futures.discard(future)


def _log_background_outcome(description: str, future) -> None:
    """Done-callback: a failed background coroutine must never vanish silently."""
    _forget_background_future(future)
    try:
        if future.cancelled():
            _logger.warning("Background task cancelled: %s", description)
            return
        exc = future.exception()
    except Exception as cb_exc:  # pragma: no cover — defensive
        _logger.error("Background task %s: could not read outcome: %s", description, cb_exc)
        return
    if exc is not None:
        _logger.error(
            "Background task failed: %s",
            description,
            exc_info=(type(exc), exc, exc.__traceback__),
        )


def run_coroutine_in_background(
    coro_factory,
    loop=None,
    *,
    description: str = "background coroutine",
):
    """Run ``coro_factory()`` in the background without blocking the caller.

    Safe to call from a worker thread.  ``coro_factory`` is a zero-argument
    callable returning the coroutine; it is only invoked once the execution
    path is chosen, so a coroutine object is never created and then dropped
    un-awaited.

    Paths (the one taken is logged):

    * ``loop`` is running in another thread (the normal case: the Chainlit
      main loop handed down by the async caller) → scheduled there with
      ``asyncio.run_coroutine_threadsafe``.
    * the caller itself runs on a running loop → ``create_task`` on it.
    * no usable loop (``loop`` missing, closed or not running) → the coroutine
      is run to completion in the calling thread with ``asyncio.run``.

    A failure of the coroutine is logged with its traceback and never raised
    to the caller (indexing must not break an upload that already succeeded).

    Returns the ``concurrent.futures.Future`` / ``asyncio.Task`` when the work
    was scheduled, or ``None`` when it ran inline.
    """
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None

    target = loop if loop is not None else current_loop
    if target is not None and (target.is_closed() or not target.is_running()):
        target = current_loop if target is not current_loop else None

    on_done = functools.partial(_log_background_outcome, description)

    if target is not None and target is current_loop:
        task = target.create_task(coro_factory())
        with _background_futures_lock:
            _background_futures.add(task)
        task.add_done_callback(on_done)
        _logger.info("Background task scheduled on the running loop: %s", description)
        return task

    if target is not None:
        coro = coro_factory()
        try:
            future = asyncio.run_coroutine_threadsafe(coro, target)
        except RuntimeError as exc:
            # The loop was closed between the check above and the call.
            coro.close()
            _logger.warning(
                "Main event loop unavailable (%s); running %s in the worker thread",
                exc,
                description,
            )
        else:
            with _background_futures_lock:
                _background_futures.add(future)
            future.add_done_callback(on_done)
            _logger.info("Background task scheduled on the main event loop: %s", description)
            return future
    else:
        _logger.warning(
            "No usable main event loop (not provided, closed or not running); "
            "running %s to completion in the calling thread",
            description,
        )

    try:
        asyncio.run(coro_factory())
    except Exception:
        _logger.exception("Background task failed (inline run): %s", description)
    return None


def get_document_count() -> tuple:
    """Get current document count and limit"""
    try:
        storage = MarkdownStorageManager()
        stats = storage.get_storage_stats()
        return stats.get("total_documents", 0), stats.get("limit", POC_DOCUMENT_LIMIT)
    except Exception:
        return 0, POC_DOCUMENT_LIMIT


def get_provider_choices() -> list:
    """Get list of (display_name, provider_id) tuples"""
    if not DEFAULT_PROVIDERS:
        return [("Ollama (Local)", "ollama")]

    choices = []
    for provider_id, config in DEFAULT_PROVIDERS.items():
        display_name = config.get("display_name", provider_id)
        if config.get("is_local"):
            display_name += " (Local)"
        choices.append((display_name, provider_id))
    return choices


def get_model_choices(provider_id: str) -> list:
    """Get available models for a provider"""
    import requests

    if not DEFAULT_PROVIDERS or provider_id not in DEFAULT_PROVIDERS:
        return ["default"]

    config = DEFAULT_PROVIDERS[provider_id]

    # For Ollama: dynamically fetch installed models
    if provider_id == "ollama":
        try:
            api_base = config.get("api_base_url", "http://localhost:11434")
            response = requests.get(f"{api_base}/api/tags", timeout=3)
            if response.status_code == 200:
                data = response.json()
                models = [m["name"] for m in data.get("models", [])]
                if models:
                    return models
        except Exception:
            pass

    # For LM Studio: dynamically fetch loaded models
    elif provider_id == "lmstudio":
        try:
            api_base = config.get("api_base_url", "http://localhost:1234/v1")
            response = requests.get(f"{api_base}/models", timeout=3)
            if response.status_code == 200:
                data = response.json()
                models = [m["id"] for m in data.get("data", [])]
                if models:
                    return models
        except Exception:
            pass

    return config.get("available_models", [config.get("default_model", "default")])


def get_provider_id_from_display(display_name: str) -> str:
    """Convert display name to provider ID"""
    if not DEFAULT_PROVIDERS:
        return "ollama"

    for provider_id, config in DEFAULT_PROVIDERS.items():
        display = config.get("display_name", provider_id)
        if config.get("is_local"):
            display += " (Local)"
        if display == display_name:
            return provider_id

    return "ollama"


def current_user_id() -> str:
    """Identity under which the current chat session's API key is registered.

    Must match ``src.analysis.report_api._resolve_authenticated_user`` so the
    report routes find the key of the user who calls them: ``"anonymous"``
    while authentication is disabled, otherwise the Chainlit user's
    ``identifier`` (``""`` when there is no authenticated user — nothing is
    registered then).
    """
    from src.config import AUTH_ENABLED

    if not AUTH_ENABLED:
        return "anonymous"
    try:
        import chainlit as cl

        user = cl.user_session.get("user")
    except Exception:
        user = None
    return (getattr(user, "identifier", "") or "").strip()


def setup_api_key(provider_id: str, api_key: str, user_id: str | None = None) -> str:
    """Bind a user's API key to the current session context; return it cleaned.

    The key used to be written to ``os.environ`` — shared by every user of the
    server, so the last key typed replaced everyone else's.  Now it is:

    * bound to the current execution context (``set_scoped_api_key``) — this
      Chainlit handler invocation and the threads / tasks it starts;
    * registered in memory for the session's user (``remember_user_api_key``)
      so report routes that run outside the chat session can use it.

    Local providers need no key and are skipped.  ``os.environ`` is never
    touched.  ``user_id`` defaults to ``current_user_id()``.
    """
    key = (api_key or "").strip()
    if not provider_id or DEFAULT_PROVIDERS.get(provider_id, {}).get("is_local"):
        return key
    set_scoped_api_key(provider_id, key)
    if key:
        uid = current_user_id() if user_id is None else user_id
        remember_user_api_key(uid, provider_id, key)
    return key


def test_llm_connection(
    provider_id: str, model_name: str, api_key: str = "", lang: str = "zh-TW"
) -> str:
    from src.chainlit_app.i18n import I18N

    def _t(key, **kwargs):
        """Local translation without cl.user_session."""
        text = I18N.get(lang, I18N.get("zh-TW", {})).get(
            key, I18N.get("zh-TW", {}).get(key, key)
        )
        if kwargs:
            try:
                text = text.format(**kwargs)
            except (KeyError, IndexError):
                pass
        return text

    try:
        # The key is handed to the manager directly (no environment, no
        # registry write: this may run in a worker thread).
        mgr = create_provider_manager(provider_id, api_key=(api_key or "").strip() or None)
        res = mgr.test_connection(model=model_name if model_name else None)
        if res.get("success"):
            return _t(
                "test.success",
                provider=res["provider"],
                model=res["model"],
                latency=res["latency_ms"],
            )
        else:
            return _t(
                "test.failed",
                model=res.get("model", "N/A"),
                error=redact_api_key(res.get("error", ""), api_key),
            )
    except Exception as e:
        return _t("test.error", error=redact_api_key(str(e), api_key))


def redact_api_key(text: str, api_key: str = "") -> str:
    """Remove ``api_key`` from text that is shown to the user or logged.

    Provider error messages occasionally echo the credential that was sent;
    the result of a connection test is displayed in the chat.
    """
    text = "" if text is None else str(text)
    key = (api_key or "").strip()
    if key and len(key) >= 4 and key in text:
        text = text.replace(key, "••••••••")
    return text
