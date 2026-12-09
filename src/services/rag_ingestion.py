"""
RAG ingestion pipeline — scans markdown_storage/documents/ and indexes .md files. (P1-1)
Chunks documents > 2000 chars with 200-char overlap.

Vector id scheme (feedback 1207, bug 8)
---------------------------------------
    single chunk : "<doc_id>__v<version>"
    multi chunk  : "<doc_id>__v<version>__chunk<i>"

The document number is always the part before the first "__" (a "__" inside a
doc_id or version is collapsed to "_" in the id; metadata keeps the real
values).  Every vector's metadata carries:
    doc_id         document number without version (cross-WP contract)
    version        document version
    version_source "registry" | "filename" | "default"
    content_hash   "sha256:<hex>" of the whole document text
    filepath, filename, doc_type, chunk_index, total_chunks

The version comes from the storage registry entry that owns the file
(<root>/metadata/document_registry.json), else from the storage file name
"<doc_id>_v<version>.md" (``markdown_storage.parse_markdown_filename`` —
"1.0", "A", "01", "1_0", ...), else DEFAULT_VERSION ("1.0", the storage
layer's own default for an undetected version).

Ingesting a document version REPLACES what is indexed for that document: the
new vectors are written first, then every other vector of the same doc_id is
removed — other versions, surplus chunks, and the legacy un-versioned ids
("<doc_id>", "<doc_id>__chunk<N>", or any vector without ``doc_id`` metadata
whose ``filename`` belongs to the document) written by the pre-2026-12 code.
If adding fails, the vectors this call created are removed again and the old
ones stay untouched.  Re-ingesting identical content is a no-op (same id set
and content_hash).

The vector store is duck-typed (``add_document`` is the only required write
method); the listing/deleting capabilities are optional, and without them
ingestion still writes versioned vectors but cannot sweep stale ones.
"""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import os
import re
from pathlib import Path
from typing import Callable, Optional

from src.storage.markdown_storage import ARCHIVE_DIRNAME, parse_markdown_filename

logger = logging.getLogger(__name__)
CHUNK_SIZE, CHUNK_OVERLAP = 2000, 200
DEFAULT_VERSION = "1.0"
_DIR_TYPE = {"sop": "SOP", "wi": "WI", "form": "FORM", "record": "RECORD", "manual": "MANUAL"}

# Strong references to fire-and-forget tasks (asyncio keeps only weak ones).
_BACKGROUND_TASKS: set = set()

# The server's event loop, remembered when start-up indexing
# (ingest_all_documents) runs on it.  Uploads, version updates and obsoleting
# run in worker threads, which have no loop of their own;
# schedule_vector_index_sync() hands the work to this loop instead of leaving
# the index stale until the next restart.
_MAIN_LOOP: Optional[asyncio.AbstractEventLoop] = None


def _remember_running_loop() -> None:
    global _MAIN_LOOP
    try:
        _MAIN_LOOP = asyncio.get_running_loop()
    except RuntimeError:
        pass


def _forget_background(item) -> None:
    """Done-callback for tasks and concurrent futures alike."""
    _BACKGROUND_TASKS.discard(item)
    try:
        exc = None if item.cancelled() else item.exception()
    except Exception:  # pragma: no cover - defensive
        return
    if exc is not None:
        logger.error("Vector index sync failed: %s", exc)


def _docs_dir() -> Path:
    try:
        from src.config import BASE_DIR
        return Path(BASE_DIR) / "markdown_storage" / "documents"
    except Exception:
        return Path(__file__).parent.parent.parent / "markdown_storage" / "documents"


def _doc_id(p: Path) -> str:
    return parse_markdown_filename(p.name)[0]


def _version(p: Path) -> str:
    return parse_markdown_filename(p.name)[1] or DEFAULT_VERSION


def _doc_type(p: Path) -> str:
    for part in p.parts:
        for k, v in _DIR_TYPE.items():
            if part.lower().startswith(k):
                return v
    return "DOCUMENT"


def _chunks(text: str) -> list[str]:
    if len(text) <= CHUNK_SIZE:
        return [text]
    result, start = [], 0
    while start < len(text):
        end = min(start + CHUNK_SIZE, len(text))
        result.append(text[start:end])
        if end == len(text):
            break
        start = end - CHUNK_OVERLAP
    return result


# ── ids, hashes, registry ─────────────────────────────────────────────────────

def _id_part(value) -> str:
    return re.sub(r"_{2,}", "_", str(value)) or "_"


def vector_id(doc_id: str, version: str, chunk_index: int = 0, total_chunks: int = 1) -> str:
    """Vector id of one chunk of one document version (see module docstring)."""
    base = f"{_id_part(doc_id)}__v{_id_part(version)}"
    return base if total_chunks <= 1 else f"{base}__chunk{chunk_index}"


def _content_hash(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _norm(path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _storage_root_of(filepath: Path) -> Optional[Path]:
    """<root> for a file laid out as <root>/documents/<TYPE>/<name>.md."""
    parents = filepath.parents
    if len(parents) > 2 and parents[1].name == "documents":
        return parents[2]
    return None


def _registry_view(root: Optional[Path]) -> tuple[dict, dict]:
    """Read-only view of the storage registry.

    Returns ``(by_path, by_doc)``: normalised absolute markdown path ->
    {doc_id, version, current}, and doc_id -> {status, current_version,
    current_path}.  Empty dicts when there is no readable registry.
    """
    by_path: dict = {}
    by_doc: dict = {}
    if root is None:
        return by_path, by_doc
    reg_file = Path(root) / "metadata" / "document_registry.json"
    try:
        if not reg_file.is_file():
            return by_path, by_doc
        data = json.loads(reg_file.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Cannot read document registry %s: %s", reg_file, exc)
        return by_path, by_doc
    for doc in data.get("documents", []) if isinstance(data, dict) else []:
        did = doc.get("doc_id")
        if not did:
            continue
        cur_version = doc.get("current_version")
        cur_path = None
        for ver in doc.get("versions", []):
            rel = ver.get("markdown_path")
            if not rel:
                continue
            npath = _norm(Path(root) / rel)
            is_current = ver.get("version") == cur_version and not ver.get("archived")
            by_path[npath] = {"doc_id": did, "version": str(ver.get("version") or DEFAULT_VERSION),
                              "current": is_current}
            if is_current:
                cur_path = npath
        by_doc[did] = {"status": doc.get("status", "active"),
                       "current_version": None if cur_version is None else str(cur_version),
                       "current_path": cur_path}
    return by_path, by_doc


def _identify(fp: Path, by_path: dict) -> tuple[str, str, str]:
    """(doc_id, version, version_source) of a markdown file."""
    info = by_path.get(_norm(fp))
    if info:
        return info["doc_id"], info["version"], "registry"
    did, ver = parse_markdown_filename(fp.name)
    if ver:
        return did, ver, "filename"
    return did, DEFAULT_VERSION, "default"


def _vector_doc_id(vid: str, meta: Optional[dict]) -> str:
    """Document number a stored vector belongs to (new or legacy scheme)."""
    meta = meta or {}
    if meta.get("doc_id"):
        return str(meta["doc_id"])
    if meta.get("filename"):  # legacy vectors: derive from the source file name
        return parse_markdown_filename(str(meta["filename"]))[0]
    return str(vid).split("__", 1)[0]


# ── store access (optional capabilities never raise) ──────────────────────────

async def _call_store(store, name: str, *args, **kwargs):
    fn = getattr(store, name, None)
    if not callable(fn):
        return None
    try:
        res = fn(*args, **kwargs)
        if inspect.isawaitable(res):
            res = await res
        return res
    except Exception as exc:
        logger.warning("Vector store %s failed: %s", name, exc)
        return None


async def _vector_groups(store) -> Optional[dict]:
    """{doc_id: {vector_id: metadata}} for every stored vector, None if unknown."""
    res = await _call_store(store, "get_vectors")
    if not isinstance(res, dict):
        return None
    groups: dict = {}
    for vid, meta in res.items():
        groups.setdefault(_vector_doc_id(vid, meta), {})[vid] = meta or {}
    return groups


async def _existing_for(store, doc_id: str, groups: Optional[dict]) -> Optional[dict]:
    """Vectors currently stored for ``doc_id`` ({} = none, None = unknown).

    Fresh metadata-filter query for the new scheme, plus legacy vectors (no
    ``doc_id`` metadata) from the snapshot ``groups``.
    """
    fresh = await _call_store(store, "get_vectors", where={"doc_id": doc_id})
    snapshot = (groups or {}).get(doc_id, {})
    if isinstance(fresh, dict):
        legacy = {vid: m for vid, m in snapshot.items() if not (m or {}).get("doc_id")}
        return {**legacy, **fresh}
    if groups is None:
        return None
    return dict(snapshot)


async def _delete_ids(store, ids: list, doc_id: str) -> int:
    if not ids:
        return 0
    ok = await _call_store(store, "delete_vectors", list(ids))
    if ok is True:
        return len(ids)
    logger.warning("Could not remove %d stale vector(s) of %s; next ingest retries", len(ids), doc_id)
    return 0


async def _replace_document_vectors(store, *, doc_id: str, version: str, version_source: str,
                                    content: str, filepath: Path,
                                    existing: Optional[dict]) -> tuple[str, int]:
    """Index one document version, replacing whatever is stored for doc_id.

    Returns (outcome, removed) — outcome is "skipped" (identical content
    already indexed), "indexed" (nothing was stored), "updated" or "failed".
    Order: add new vectors first, remove stale ones only after every add
    succeeded, so a failure never leaves the document without vectors.
    """
    parts = _chunks(content)
    total = len(parts)
    chash = _content_hash(content)
    ids = [vector_id(doc_id, version, i, total) for i in range(total)]
    if existing is not None and set(existing) == set(ids) and all(
        (existing[v] or {}).get("content_hash") == chash
        and str((existing[v] or {}).get("version")) == str(version)
        for v in ids
    ):
        return "skipped", 0

    base_meta = {
        "doc_id": doc_id, "version": str(version), "version_source": version_source,
        "content_hash": chash, "filepath": str(filepath), "filename": filepath.name,
        "doc_type": _doc_type(filepath), "total_chunks": total,
    }
    added: list = []
    try:
        for i, (vid, chunk) in enumerate(zip(ids, parts)):
            ok = await store.add_document(vid, chunk, {**base_meta, "chunk_index": i})
            if ok is False:
                raise RuntimeError(f"vector store did not store {vid}")
            added.append(vid)
    except Exception as exc:
        logger.error("Ingest failed for %s v%s (%s): %s — previously indexed vectors kept",
                     doc_id, version, filepath, exc)
        if existing is not None:  # only ids we know did not exist before
            await _delete_ids(store, [v for v in added if v not in existing], doc_id)
        return "failed", 0

    removed = 0
    if existing is None:
        logger.debug("Stored vectors of %s unknown — stale vectors not swept", doc_id)
    else:
        keep = set(ids)
        removed = await _delete_ids(store, [v for v in existing if v not in keep], doc_id)
    return ("updated" if existing else "indexed"), removed


# ── public API ────────────────────────────────────────────────────────────────

async def ingest_document(filepath: Path) -> bool:
    """Index one markdown file as the CURRENT version of its document,
    replacing every other vector of that document.  Returns True when the
    document is indexed (or already was, unchanged); never raises."""
    from src.services.vector_store import get_vector_store
    filepath = Path(filepath)
    store = get_vector_store()
    if not store.is_available:
        return False
    try:
        content = filepath.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        logger.error("Cannot read %s: %s", filepath, exc)
        return False
    try:
        by_path, _ = _registry_view(_storage_root_of(filepath))
        doc_id, version, source = _identify(filepath, by_path)
        existing = await _existing_for(store, doc_id, await _vector_groups(store))
        outcome, removed = await _replace_document_vectors(
            store, doc_id=doc_id, version=version, version_source=source,
            content=content, filepath=filepath, existing=existing,
        )
        if outcome != "skipped":
            logger.info("Vector index %s: %s v%s (%d stale removed)", outcome, doc_id, version, removed)
        return outcome != "failed"
    except Exception as exc:
        logger.error("Ingest failed for %s: %s", filepath, exc)
        return False


async def remove_document_vectors(doc_id: str) -> int:
    """Remove every vector of ``doc_id`` (all versions, legacy ids included),
    e.g. for an obsoleted document.  Returns the number removed; never raises."""
    try:
        from src.services.vector_store import get_vector_store
        store = get_vector_store()
        if not store.is_available:
            logger.info("Vector store unavailable — nothing to remove for %s", doc_id)
            return 0
        existing = await _existing_for(store, doc_id, await _vector_groups(store))
        removed = await _delete_ids(store, list(existing or {}), doc_id)
        if removed:
            logger.info("Removed %d vector(s) of %s from the index", removed, doc_id)
        return removed
    except Exception as exc:
        logger.error("remove_document_vectors(%s) failed: %s", doc_id, exc)
        return 0


def schedule_vector_index_sync(event: str, doc_id: str, markdown_path: Optional[str] = None) -> bool:
    """Sync entry point for the storage layer (MarkdownStorageManager hook).

    ``event`` "updated" re-indexes ``markdown_path`` (the new current
    version); "obsoleted" removes the document's vectors.  Nothing blocks and
    no loop is created: the work is scheduled on the event loop running in
    THIS thread, or — from a worker thread, where uploads and version updates
    run — on the loop ingestion last ran on (the server's).  With neither, the
    change is reconciled by the next ingest_all_documents() (app start-up).
    Returns True if scheduled.
    """
    if event == "updated" and markdown_path:
        factory = lambda: ingest_document(Path(markdown_path))  # noqa: E731
    elif event == "obsoleted":
        factory = lambda: remove_document_vectors(doc_id)  # noqa: E731
    else:
        return False
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None:
        task = loop.create_task(factory())
        _BACKGROUND_TASKS.add(task)
        task.add_done_callback(_forget_background)
        return True

    main_loop = _MAIN_LOOP
    if main_loop is not None and not main_loop.is_closed() and main_loop.is_running():
        coro = factory()
        try:
            future = asyncio.run_coroutine_threadsafe(coro, main_loop)
        except RuntimeError:  # the loop stopped between the check and the call
            coro.close()
        else:
            _BACKGROUND_TASKS.add(future)
            future.add_done_callback(_forget_background)
            return True
    logger.info("No event loop available — vector index for %s (%s) deferred "
                "to the next ingest_all_documents()", doc_id, event)
    return False


def _version_sort_key(version: str) -> tuple:
    parts = re.split(r"[._\-]", str(version).lstrip("vV"))
    return tuple((0, int(p), "") if p.isdigit() else (1, 0, p.lower()) for p in parts)


def _pick_current(items: list, info: Optional[dict]) -> tuple:
    """Choose the file of the current version among a document's files."""
    if info:
        for it in items:
            if info.get("current_path") and _norm(it[0]) == info["current_path"]:
                return it
        matches = [it for it in items if info.get("current_version") and it[1] == info["current_version"]]
        if matches:
            return matches[-1]

    def key(it):
        try:
            mtime = it[0].stat().st_mtime
        except OSError:
            mtime = 0.0
        return (_version_sort_key(it[1]), mtime)

    return max(items, key=key)


async def ingest_all_documents(progress_callback: Optional[Callable] = None) -> dict:
    """(Re)index the CURRENT version of every document under documents/.

    Unchanged documents are skipped, changed ones replaced (see module
    docstring), files of superseded versions and obsolete documents are not
    indexed, and vectors of obsolete documents (per the registry) are removed.
    Stats: total (files scanned), documents, indexed, updated, skipped,
    superseded_files, obsolete, removed_stale (vectors), failed — plus the
    legacy keys added (= indexed + updated) and errors (= failed).
    """
    from src.services.vector_store import get_vector_store
    # Start-up indexing runs on the server's event loop: remember it for
    # schedule_vector_index_sync() calls that arrive from worker threads.
    # (Only here — ingest_document() may also be run on a short-lived private
    # loop, which must not be remembered.)
    _remember_running_loop()
    stats = {"total": 0, "documents": 0, "indexed": 0, "updated": 0, "skipped": 0,
             "superseded_files": 0, "obsolete": 0, "removed_stale": 0, "failed": 0,
             "added": 0, "errors": 0}
    docs_dir = _docs_dir()
    if not docs_dir.exists():
        logger.warning("Documents dir not found: %s", docs_dir)
        return stats
    store = get_vector_store()
    if not store.is_available:
        return stats
    if (await _call_store(store, "can_embed")) is False:
        logger.warning("Embeddings unavailable — vector ingestion skipped")
        return stats

    files = sorted(p for p in docs_dir.rglob("*.md") if ARCHIVE_DIRNAME not in p.parts)
    stats["total"] = len(files)
    by_path, by_doc = _registry_view(docs_dir.parent)
    groups = await _vector_groups(store)

    candidates: dict = {}
    for fp in files:
        did, ver, src = _identify(fp, by_path)
        candidates.setdefault(did, []).append((fp, ver, src))
    stats["documents"] = len(candidates)

    counter = 0

    def progress(fp: Path) -> None:
        nonlocal counter
        counter += 1
        if progress_callback:
            try:
                progress_callback(counter, stats["total"], fp.name)
            except Exception:
                pass

    for did, items in candidates.items():
        for fp, _, _ in items:
            progress(fp)
        info = by_doc.get(did)
        if info and info.get("status") == "obsolete":
            stats["obsolete"] += 1
            existing = await _existing_for(store, did, groups)
            stats["removed_stale"] += await _delete_ids(store, list(existing or {}), did)
            continue
        fp, ver, src = _pick_current(items, info)
        stats["superseded_files"] += len(items) - 1
        try:
            content = fp.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            stats["skipped"] += 1  # moved to the archive while we were running
            continue
        except Exception as exc:
            logger.error("Cannot read %s: %s", fp, exc)
            stats["failed"] += 1
            continue
        try:
            existing = await _existing_for(store, did, groups)
            outcome, removed = await _replace_document_vectors(
                store, doc_id=did, version=ver, version_source=src,
                content=content, filepath=fp, existing=existing,
            )
        except Exception as exc:
            logger.error("Ingest failed for %s: %s", fp, exc)
            outcome, removed = "failed", 0
        stats[outcome] += 1
        stats["removed_stale"] += removed

    # Obsolete documents whose files already left documents/ (archived) but
    # whose vectors are still indexed.  Only documents the registry marks
    # obsolete are pruned — never vectors of documents it does not know.
    for did in (groups or {}):
        if did not in candidates and (by_doc.get(did) or {}).get("status") == "obsolete":
            existing = await _existing_for(store, did, groups)
            removed = await _delete_ids(store, list(existing or {}), did)
            if removed:
                stats["obsolete"] += 1
                stats["removed_stale"] += removed

    stats["added"] = stats["indexed"] + stats["updated"]
    stats["errors"] = stats["failed"]
    logger.info("Ingestion done: %s", stats)
    return stats
