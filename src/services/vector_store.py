"""
ChromaDB vector store service for QMS document semantic search. (P1-1)
Singleton with graceful degraded mode when chromadb unavailable.

Feedback 1207 (bug 8): the vector id / metadata scheme is owned by
``src.services.rag_ingestion`` (see its module docstring).  This class adds the
generic primitives it needs to replace a document's vectors — ``get_vectors``
(by ids / metadata filter / all), ``delete_vectors`` and ``can_embed`` — and
``add_document`` now reports whether the vector was stored.  Every method is a
logged no-op when ChromaDB or the embedding model is unavailable; none raises.
"""
from __future__ import annotations
import logging
from typing import Optional

logger = logging.getLogger(__name__)

try:
    import chromadb
    from chromadb.config import Settings
    _CHROMADB_AVAILABLE = True
except ImportError:
    _CHROMADB_AVAILABLE = False
    logger.warning("chromadb not installed — vector store in degraded mode")

_instance: Optional["VectorStore"] = None


class VectorStore:
    COLLECTION_NAME = "qms_documents"

    def __init__(self) -> None:
        self._client = None
        self._collection = None
        self._degraded = False
        self._embedding_provider = None
        self._embedding_unavailable_logged = False
        self._init()

    def _init(self) -> None:
        if not _CHROMADB_AVAILABLE:
            self._degraded = True
            return
        try:
            from src.config import CHROMA_PERSIST_DIR
            self._client = chromadb.PersistentClient(
                path=str(CHROMA_PERSIST_DIR),
                settings=Settings(anonymized_telemetry=False),
            )
            self._collection = self._client.get_or_create_collection(
                name=self.COLLECTION_NAME,
                metadata={"hnsw:space": "cosine"},
            )
            logger.info("ChromaDB initialised at %s", CHROMA_PERSIST_DIR)
        except Exception as exc:
            self._degraded = True
            logger.warning("ChromaDB init failed: %s", exc)

    def _provider(self):
        if self._embedding_provider is None:
            from src.services.embedding_provider import get_embedding_provider
            self._embedding_provider = get_embedding_provider()
        return self._embedding_provider

    async def _embedding_ready(self) -> bool:
        """Initialise the embedding provider and report whether it can embed text.

        Logs the "unavailable" condition exactly once per process instead of
        once per chunk — with no Ollama/sentence-transformers fallback installed,
        every add_document/search_similar call would otherwise re-attempt
        initialisation and log a fresh WARNING+ERROR pair, flooding the log
        (observed: 9k+ WARNING / 880+ ERROR lines from a single startup).
        """
        provider = self._provider()
        if not provider.is_initialized:
            await provider.initialize()
        if provider.is_available:
            return True
        if not self._embedding_unavailable_logged:
            logger.warning(
                "Vector store running without embeddings (%s) — "
                "semantic indexing/search disabled, keyword search still works",
                provider.unavailable_reason,
            )
            self._embedding_unavailable_logged = True
        return False

    async def add_document(self, doc_id: str, content: str, metadata: dict) -> bool:
        """Upsert one vector.  Returns True when it was stored, False when the
        store is degraded, embeddings are unavailable or the write failed
        (callers that ignore the result keep the old fire-and-forget usage)."""
        if self._degraded or self._collection is None:
            return False
        if not await self._embedding_ready():
            return False
        try:
            vecs = await self._provider().embed_texts([content])
            safe = {k: v if isinstance(v, (str, int, float, bool)) else str(v) for k, v in metadata.items()}
            self._collection.upsert(ids=[doc_id], embeddings=[vecs[0]], documents=[content], metadatas=[safe])
            return True
        except Exception as exc:
            logger.error("add_document failed (doc_id=%s): %s", doc_id, exc)
            return False

    async def can_embed(self) -> bool:
        """True when vectors can actually be written (ChromaDB + embeddings)."""
        if self._degraded or self._collection is None:
            return False
        try:
            return await self._embedding_ready()
        except Exception as exc:
            logger.warning("Embedding provider check failed: %s", exc)
            return False

    async def get_vectors(
        self, ids: Optional[list] = None, where: Optional[dict] = None
    ) -> Optional[dict]:
        """Return ``{vector_id: metadata}`` for the given ids, the metadata
        filter ``where`` (e.g. ``{"doc_id": "SOP-001"}``), or every vector when
        both are None.  Returns None when the store is unavailable or the query
        failed, so callers can tell "nothing stored" ({}) from "unknown"."""
        if self._degraded or self._collection is None:
            return None
        if ids is not None and not ids:
            return {}
        try:
            kwargs = {"include": ["metadatas"]}
            if ids is not None:
                kwargs["ids"] = list(ids)
            if where:
                kwargs["where"] = where
            res = self._collection.get(**kwargs)
            got_ids = list(res.get("ids") or [])
            metas = list(res.get("metadatas") or [])
            metas += [None] * (len(got_ids) - len(metas))
            return {i: dict(m or {}) for i, m in zip(got_ids, metas)}
        except Exception as exc:
            logger.error("get_vectors failed (where=%s): %s", where, exc)
            return None

    async def delete_vectors(self, ids: list) -> bool:
        """Delete the given vector ids; True on success (also for an empty
        list), False when the store is unavailable or the delete failed."""
        if self._degraded or self._collection is None:
            return False
        ids = list(ids or [])
        if not ids:
            return True
        try:
            self._collection.delete(ids=ids)
            return True
        except Exception as exc:
            logger.error("delete_vectors failed (%d ids): %s", len(ids), exc)
            return False

    async def search_similar(self, query: str, n_results: int = 5) -> list[dict]:
        if self._degraded or self._collection is None:
            return []
        if not await self._embedding_ready():
            return []
        try:
            vecs = await self._provider().embed_texts([query])
            r = self._collection.query(query_embeddings=[vecs[0]], n_results=n_results,
                                       include=["documents", "metadatas", "distances"])
            return [{"doc_id": i, "content": d, "metadata": m or {}, "score": float(1.0 - s)}
                    for i, d, m, s in zip(r["ids"][0], r["documents"][0],
                                          r["metadatas"][0], r["distances"][0])]
        except Exception as exc:
            logger.error("search_similar failed: %s", exc)
            return []

    async def delete_document(self, doc_id: str) -> None:
        if self._degraded or self._collection is None:
            return
        try:
            self._collection.delete(ids=[doc_id])
        except Exception as exc:
            logger.error("delete_document failed (doc_id=%s): %s", doc_id, exc)

    async def document_exists(self, doc_id: str) -> bool:
        if self._degraded or self._collection is None:
            return False
        try:
            return len(self._collection.get(ids=[doc_id], include=[]).get("ids", [])) > 0
        except Exception:
            return False

    @property
    def is_available(self) -> bool:
        return not self._degraded


def get_vector_store() -> VectorStore:
    global _instance
    if _instance is None:
        _instance = VectorStore()
    return _instance
