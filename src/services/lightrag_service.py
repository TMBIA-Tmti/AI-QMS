"""
LightRAG knowledge-graph service. (P1-1/P1-2)
Wraps lightrag-hku with EmbeddingProvider. Graceful degraded mode.
"""
from __future__ import annotations
import asyncio
import contextlib
import contextvars
import functools
import logging
import os
import weakref
from typing import Any, Optional

logger = logging.getLogger(__name__)

try:
    from lightrag import LightRAG, QueryParam
    from lightrag.utils import EmbeddingFunc
    _AVAILABLE = True
except ImportError:
    _AVAILABLE = False
    LightRAG = None
    QueryParam = None
    EmbeddingFunc = None
    logger.warning("lightrag-hku not installed — LightRAG in degraded mode")

_instance: Optional[Any] = None
_initialized = False
_init_failed = False
# Server-default completion function (cached).  Built WITHOUT any session's
# API key: only the operator's key from the environment may live here.
_completion_fn: Optional[Any] = None

# ── Which LLM (and therefore whose API key) LightRAG uses ────────────────────
# LightRAG runs ``llm_model_func`` inside long-lived worker tasks created by
# whichever call came first, so the session-scoped API key of the CURRENT
# caller (a context variable) never reaches it, and a manager cached at first
# use used to pin the first user's key for the whole process.  Instead:
#   * callers pass their session's manager (``insert_document`` /
#     ``query_knowledge(..., llm_manager=...)``) or set it for the current
#     context with ``llm_manager_scope(manager)`` (for callers that go through
#     ``lightrag_graph``);
#   * a query hands that function to LightRAG per call (``QueryParam.model_func``);
#   * an insert binds it module-wide for the duration of that insert; inserts
#     are serialised (LightRAG processes its pipeline one at a time anyway);
#   * without a caller manager the server's default key is used, never a
#     previous user's.
_context_llm_manager: "contextvars.ContextVar[Optional[Any]]" = contextvars.ContextVar(
    "lightrag_llm_manager", default=None
)
_bound_completion_fn: Optional[Any] = None
_insert_locks: "weakref.WeakKeyDictionary[Any, asyncio.Lock]" = weakref.WeakKeyDictionary()


@contextlib.contextmanager
def llm_manager_scope(llm_manager: Any):
    """Use ``llm_manager`` for LightRAG calls started in this context.

    ``llm_manager`` is the session's ``LLMProviderManager`` (it carries the
    user's own API key) or a plain completion callable.
    """
    token = _context_llm_manager.set(llm_manager)
    try:
        yield
    finally:
        _context_llm_manager.reset(token)


def _caller_completion_fn(llm_manager: Any = None) -> Optional[Any]:
    """Completion function of the caller (explicit manager > context scope)."""
    mgr = llm_manager if llm_manager is not None else _context_llm_manager.get()
    if mgr is None:
        return None
    fn = getattr(mgr, "completion", None)
    if callable(fn):
        return fn
    return mgr if callable(mgr) else None


def _insert_lock() -> asyncio.Lock:
    """One insert lock per event loop (an asyncio.Lock binds to its loop)."""
    loop = asyncio.get_running_loop()
    lock = _insert_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _insert_locks[loop] = lock
    return lock


async def _embed(texts: list[str]):
    """LightRAG's EmbeddingFunc wrapper validates dimensions via `result.size`,
    which only exists on numpy arrays — EmbeddingProvider returns plain
    list[list[float]], so convert before returning."""
    import numpy as np
    from src.services.embedding_provider import get_embedding_provider
    vectors = await get_embedding_provider().embed_texts(texts)
    return np.asarray(vectors, dtype=np.float32)


async def _build_embed_func() -> Optional[Any]:
    if not _AVAILABLE:
        return None
    try:
        from src.services.embedding_provider import get_embedding_provider
        provider = get_embedding_provider()
        await provider.initialize()  # populates embedding_dim from the active backend
        dim = provider.embedding_dim or 1024
    except Exception:
        dim = 1024
    return EmbeddingFunc(embedding_dim=dim, max_token_size=8192, func=_embed)


def _get_completion_fn() -> Optional[Any]:
    """Resolve a `(messages, **kwargs) -> {"content": ...}` completion function.

    The function bound by the insert in progress (the uploading session's
    manager) wins; otherwise the server default (see ``_default_completion_fn``).
    """
    if _bound_completion_fn is not None:
        return _bound_completion_fn
    return _default_completion_fn()


def _default_completion_fn() -> Optional[Any]:
    """Server-default completion function (cached).

    Mirrors src.analysis.report_api._get_llm_completion_fn_standalone: prefer the
    provider saved in user settings (so LightRAG uses the same model the user
    picked in the UI), falling back to the project-wide default provider.  The
    manager is built in an EMPTY context, so it can only carry the server's own
    key — never the session key of whoever happened to trigger the first call.
    """
    global _completion_fn
    if _completion_fn is not None:
        return _completion_fn
    try:
        from src.utils.user_settings import load_user_settings
        from src.llm_providers import create_provider_manager

        settings = load_user_settings()
        provider_id = settings.get("provider_id") if settings else None
        manager = contextvars.Context().run(create_provider_manager, provider_id)
        _completion_fn = manager.completion
    except Exception as exc:
        logger.warning("LightRAG: failed to resolve LLM completion function: %s", exc)
        _completion_fn = None
    return _completion_fn


async def _default_llm_model_func(
    prompt: str,
    system_prompt: Optional[str] = None,
    history_messages: Optional[list] = None,
    **kwargs: Any,
) -> str:
    """``llm_model_func`` pinned to the server default (ignores a bound insert fn)."""
    kwargs["_qms_completion_fn"] = _default_completion_fn()
    return await _llm_model_func(prompt, system_prompt, history_messages, **kwargs)


async def _llm_model_func(
    prompt: str,
    system_prompt: Optional[str] = None,
    history_messages: Optional[list] = None,
    **kwargs: Any,
) -> str:
    """LightRAG's required `llm_model_func`.

    LightRAG calls this (async, returning plain text) for entity/relation
    extraction during ingestion and for answer generation during query — see
    lightrag.llm.openai.openai_complete_if_cache for the expected signature.
    We bridge it to the project's LLMProviderManager.completion, which already
    handles provider selection, fallback chains and local-model reconnection.

    ``_qms_completion_fn`` (internal keyword) pins the completion function of
    one query — the caller's session manager — see ``query_knowledge``.
    """
    if "_qms_completion_fn" in kwargs:
        completion_fn = kwargs.pop("_qms_completion_fn")
    else:
        completion_fn = _get_completion_fn()
    if completion_fn is None:
        # Returning "" would let LightRAG record the document as processed with
        # an empty graph and never retry it; raising marks it FAILED instead.
        raise RuntimeError("No LLM configured for LightRAG")

    messages: list[dict] = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.extend(history_messages or [])
    messages.append({"role": "user", "content": prompt})

    # Cap the output length. The provider default (32768 for local models) turns
    # one runaway extraction (e.g. endless "N/A") into a 10-minute call that
    # blocks Ollama for every other request. Entity extraction needs ~1k tokens.
    call_kwargs: dict[str, Any] = {"max_tokens": _resolve_max_tokens(kwargs)}
    if kwargs.get("temperature") is not None:
        call_kwargs["temperature"] = kwargs["temperature"]
    extract_model = os.getenv("LIGHTRAG_LLM_MODEL", "").strip()
    if extract_model:
        call_kwargs["model"] = extract_model

    # completion() is synchronous (litellm.completion under the hood) — push it
    # to a worker thread so it doesn't block the event loop during ainsert/aquery.
    result = await asyncio.to_thread(completion_fn, messages, **call_kwargs)
    # A failed call returns "[ERROR] ..." as content; handing that to LightRAG
    # would get it parsed as extraction output and cached in llm_response_cache.
    from src.llm_providers import is_llm_error_response, llm_error_message

    if is_llm_error_response(result, treat_empty_as_error=False):
        raise RuntimeError(llm_error_message(result))
    return result.get("content", "") if isinstance(result, dict) else str(result)


async def _doc_reached_processed(content: str) -> bool:
    """False only when LightRAG recorded this document in a non-processed state.

    ``ainsert`` does not raise when extraction fails; the failure is only in
    ``doc_status``.  If the status cannot be looked up we do not guess.
    """
    try:
        from lightrag.utils import compute_mdhash_id, sanitize_text_for_encoding

        doc_key = compute_mdhash_id(sanitize_text_for_encoding(content), prefix="doc-")
        record = await _instance.doc_status.get_by_id(doc_key)
    except Exception as exc:
        logger.debug("LightRAG doc status lookup unavailable: %s", exc)
        return True
    if not isinstance(record, dict):
        return True
    status = record.get("status")
    status = getattr(status, "value", status)
    return status == "processed"


def _resolve_max_tokens(kwargs: dict) -> int:
    """Output cap for LightRAG LLM calls: caller kwarg > env > 4096."""
    default = int(os.getenv("LIGHTRAG_LLM_MAX_TOKENS", "4096"))
    requested = kwargs.get("max_tokens")
    try:
        requested = int(requested) if requested else default
    except (TypeError, ValueError):
        requested = default
    return max(256, min(requested, default))


def _llm_max_async() -> int:
    """LightRAG LLM concurrency; local Ollama serves requests sequentially."""
    try:
        return max(1, int(os.getenv("LIGHTRAG_LLM_MAX_ASYNC", "2")))
    except ValueError:
        return 2


_LIGHTRAG_KV_STORES = [
    "kv_store_doc_status.json",
    "kv_store_text_chunks.json",
    "kv_store_llm_response_cache.json",
    "kv_store_full_entities.json",
    "kv_store_full_relations.json",
    "kv_store_entity_chunks.json",
    "kv_store_relation_chunks.json",
]


def _repair_corrupt_lightrag_json(working_dir: str) -> list[str]:
    """Detect and remove corrupt (truncated/malformed) LightRAG JSON KV store files.

    LightRAG KV stores can be truncated on abrupt process termination. A corrupt
    file blocks all future initializations because _init_failed=True is set. This
    function scans all KV JSON files, deletes any that fail json.loads(), and
    returns the list of deleted file names so the caller can log them.
    """
    import json as _json
    from pathlib import Path as _Path

    wd = _Path(working_dir)
    deleted = []
    for fname in _LIGHTRAG_KV_STORES:
        fp = wd / fname
        if not fp.exists():
            continue
        try:
            _json.loads(fp.read_text(encoding="utf-8"))
        except (_json.JSONDecodeError, UnicodeDecodeError):
            try:
                fp.unlink()
                deleted.append(fname)
            except OSError as e:
                logger.warning(
                    "LightRAG: failed to delete corrupt KV store file %s: %s — "
                    "file will remain corrupt and may block future initialisation",
                    fname, e,
                )
    return deleted


async def initialize_lightrag() -> bool:
    global _instance, _initialized, _init_failed
    if _initialized:
        return _instance is not None
    if _init_failed or not _AVAILABLE:
        _init_failed = True
        return False
    try:
        from src.config import LIGHTRAG_WORKING_DIR
        from pathlib import Path
        Path(str(LIGHTRAG_WORKING_DIR)).mkdir(parents=True, exist_ok=True)
        ef = await _build_embed_func()
        if ef is None:
            raise RuntimeError("No embedding function")
        _instance = LightRAG(
            working_dir=str(LIGHTRAG_WORKING_DIR),
            embedding_func=ef,
            llm_model_func=_llm_model_func,
            llm_model_max_async=_llm_max_async(),
        )
        # lightrag-hku >= 1.4 requires explicit storage initialisation before
        # any ainsert/aquery call, otherwise JsonDocStatusStorage raises
        # "not initialized" — see HKUDS/LightRAG initialization requirements.
        await _instance.initialize_storages()
        _initialized = True
        logger.info("LightRAG initialised at %s", LIGHTRAG_WORKING_DIR)
        return True
    except (ValueError, Exception) as exc:
        import json as _json
        if isinstance(exc, _json.JSONDecodeError) or "Expecting" in str(exc) or "delimiter" in str(exc):
            # Corrupt KV store file — scan, delete bad files, and retry ONCE
            from src.config import LIGHTRAG_WORKING_DIR as _wd
            deleted = _repair_corrupt_lightrag_json(str(_wd))
            if deleted:
                logger.warning(
                    "LightRAG: removed %d corrupt KV store file(s): %s — retrying init",
                    len(deleted), deleted,
                )
                _instance = None
                try:
                    _instance = LightRAG(
                        working_dir=str(_wd),
                        embedding_func=ef if 'ef' in dir() else await _build_embed_func(),
                        llm_model_func=_llm_model_func,
                        llm_model_max_async=_llm_max_async(),
                    )
                    await _instance.initialize_storages()
                    _initialized = True
                    logger.info("LightRAG re-initialised after corrupt file repair at %s", _wd)
                    return True
                except Exception as retry_exc:
                    _init_failed = True
                    logger.warning("LightRAG init failed after repair attempt: %s", retry_exc)
                    return False
        _init_failed = True
        logger.warning("LightRAG init failed: %s", exc)
        return False


async def insert_document(doc_id: str, content: str, *, llm_manager: Any = None) -> bool:
    """Insert ``content`` into the knowledge graph.

    ``llm_manager``: the uploading session's manager (carries that user's API
    key) used for entity extraction; default: ``llm_manager_scope`` of the
    caller, else the server's default key.
    """
    global _bound_completion_fn
    if not _initialized and not await initialize_lightrag():
        return False
    completion_fn = _caller_completion_fn(llm_manager)
    try:
        # LightRAG's extraction workers read the module-level binding, so
        # inserts run one at a time with their own caller's function bound.
        async with _insert_lock():
            previous = _bound_completion_fn
            _bound_completion_fn = completion_fn
            try:
                await _instance.ainsert(content)
            finally:
                _bound_completion_fn = previous
        if not await _doc_reached_processed(content):
            logger.error("LightRAG insert did not reach 'processed' (doc_id=%s)", doc_id)
            return False
        return True
    except Exception as exc:
        logger.error("LightRAG insert failed (doc_id=%s): %s", doc_id, exc)
        return False


async def query_knowledge(
    question: str, mode: str = "hybrid", *, llm_manager: Any = None
) -> str:
    """Query the knowledge graph with the caller's LLM (see ``insert_document``)."""
    if not _initialized and not await initialize_lightrag():
        return ""
    try:
        param = None
        if QueryParam is not None:
            completion_fn = _caller_completion_fn(llm_manager)
            # Per-query model function: never the function an insert running
            # concurrently has bound for another user.
            model_func = (
                functools.partial(_llm_model_func, _qms_completion_fn=completion_fn)
                if completion_fn is not None
                else _default_llm_model_func
            )
            param = QueryParam(mode=mode, model_func=model_func)
        answer = await _instance.aquery(question, param=param) or ""
        if isinstance(answer, str) and answer.lstrip().startswith("[ERROR]"):
            logger.error("LightRAG query returned an error reply: %s", answer[:200])
            return ""
        return answer
    except Exception as exc:
        logger.error("LightRAG query failed: %s", exc)
        return ""


def get_lightrag_instance() -> Optional[Any]:
    return _instance
