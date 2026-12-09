"""
AI-QMS Phase 1 Document Control - Markdown Storage Manager
Manages converted Markdown documents with version control and registry.

v2.4.8 Updates:
- Added atomic write operations (write to .tmp then os.replace)
- Added compute_sha256(file_path) for file hash calculation
- Added save_ocr_document() for auto-save after OCR
- Added search_documents() for full-text search across documents

2026-12 (feedback 1207, bug 9) — superseded / obsolete files are ARCHIVED, never
deleted (ISO 13485:2016 4.2.4 g / 4.2.5: obsolete documents and records must be
retained and retrievable).  Layout inside the storage root::

    <base_path>/_archive/<doc_id>/v<version>/<YYYYMMDD-HHMMSS-ffffff[-n]>/
        <doc_id>_v<version>.md        (markdown, file name preserved)
        original/<upload file name>   (original upload)
        uploads/<upload file name>    (obsolete only: separate uploads/ copy)

One fresh timestamp directory per archive operation, so archiving the same
version twice or two documents sharing a file name can never collide.  The
archive lives outside ``documents/`` so the directory scanners (RAG ingestion,
LightRAG, rebuild_registry) never treat it as active content.

Version-entry fields written when a version is archived:
    archived=True, archived_at, archive_markdown_path, archived_from_markdown_path,
    markdown_path (re-pointed to the archive copy, so get_document() still reads
    it), archive_original_path / archive_uploads_path (when moved),
    archive_errors (only when a move failed — the file then stays where it was),
    files_removed=True / files_removed_at (legacy key, meaning "no longer in the
    active area"; readers use it only as a "superseded" marker).
An entry with files_removed=True but no ``archived`` flag was written by the
pre-2026-12 code that physically deleted the file: reported as unavailable.
"""

import os
import copy
import errno
import json
import hashlib
import shutil
import stat
import time
import uuid

import re
import logging
from pathlib import Path
from typing import TypedDict, Optional, Literal, List, Callable, Iterable
from datetime import datetime
from src.utils.safe_io import atomic_write_json, atomic_write_text

logger = logging.getLogger(__name__)


# ============================================================
# Archive / file-name helpers (feedback 1207, bug 9)
# ============================================================

ARCHIVE_DIRNAME = "_archive"

# Version tokens the storage layer produces in "<doc_id>_v<version>.md":
# "1.0", "2.1.3", "01", "1_0", "1a", "A", "B2", "A.1".  Deliberately strict so
# that a doc_id that merely contains "_v" (e.g. "WI_valve") is not split.
_VERSION_TOKEN_RE = re.compile(
    r"^(?:\d+(?:[._]\d+)*[A-Za-z]?|[A-Za-z]{1,2}\d*(?:[._]\d+)*)$"
)
_UNSAFE_PATH_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

_MOVE_RETRIES = 3
_MOVE_BASE_DELAY = 0.3  # seconds, multiplied by attempt number (as safe_io)
_WIN_ERROR_NOT_SAME_DEVICE = 17


def parse_markdown_filename(name: str) -> tuple:
    """Split a storage file name ``<doc_id>_v<version>.md`` into its parts.

    Returns ``(doc_id, version)``; ``version`` is None when the name carries no
    recognisable version suffix (the whole stem is then the doc_id).  The LAST
    ``_v`` wins so doc_ids containing ``_v`` survive (``WI_v2_v1.0`` ->
    ``("WI_v2", "1.0")``).
    """
    stem = Path(str(name)).name
    if stem.lower().endswith(".md"):
        stem = stem[:-3]
    idx = max(stem.rfind("_v"), stem.rfind("_V"))
    if idx > 0:
        candidate = stem[idx + 2 :]
        if _VERSION_TOKEN_RE.match(candidate):
            return stem[:idx], candidate
    return stem, None


def _safe_path_component(value: str) -> str:
    """Make a doc_id / version usable as ONE directory name (no traversal)."""
    cleaned = _UNSAFE_PATH_CHARS_RE.sub("_", str(value)).strip(" .")
    return cleaned or "_"


def _norm_path(path) -> str:
    """Comparable absolute path (case-insensitive on Windows, no resolve())."""
    return os.path.normcase(os.path.abspath(str(path)))


def _clear_readonly(path: Path) -> None:
    try:
        mode = os.stat(path).st_mode
        if not mode & stat.S_IWRITE:
            os.chmod(path, mode | stat.S_IWRITE)
    except OSError:
        pass


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _is_cross_device(exc: OSError) -> bool:
    return exc.errno == errno.EXDEV or getattr(exc, "winerror", None) == _WIN_ERROR_NOT_SAME_DEVICE


def _copy_verify_move(src: Path, dst: Path, retries: int) -> Path:
    """Cross-volume move: copy, verify the hash, then remove the source.

    If the source cannot be removed the verified copy is removed again, so the
    file always ends up in exactly one place — where it was on failure.
    """
    tmp = dst.with_name(f".{dst.name}.{uuid.uuid4().hex[:8]}.partial")
    shutil.copy2(src, tmp)
    try:
        if _file_sha256(tmp) != _file_sha256(src):
            raise OSError(f"copy verification failed for {src}")
        os.replace(tmp, dst)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    for attempt in range(retries):
        try:
            _clear_readonly(src)
            os.unlink(src)
            return dst
        except PermissionError:
            if attempt < retries - 1:
                time.sleep(_MOVE_BASE_DELAY * (attempt + 1))
                continue
            try:
                os.unlink(dst)  # our own copy; the original stays in place
            except OSError:
                logger.error("Archive copy %s left behind; original %s kept", dst, src)
            raise


def safe_move_file(src, dst, retries: int = _MOVE_RETRIES) -> Path:
    """Move ``src`` to ``dst`` without ever losing or overwriting a file.

    Same volume: a rename retried on PermissionError (antivirus / indexer
    locks on Windows NTFS), with the same back-off as ``src.utils.safe_io``.
    Different volume: copy + SHA-256 verify + remove source.  Never overwrites
    an existing ``dst``.  Raises OSError on failure; ``src`` is then untouched.
    """
    src, dst = Path(src), Path(dst)
    if not src.is_file():
        raise FileNotFoundError(str(src))
    if dst.exists():
        raise FileExistsError(str(dst))
    dst.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(retries):
        try:
            os.rename(src, dst)
            return dst
        except PermissionError:
            if attempt >= retries - 1:
                raise
            logger.warning(
                "PermissionError moving %s (attempt %d/%d), retrying...",
                src, attempt + 1, retries,
            )
            _clear_readonly(src)
            time.sleep(_MOVE_BASE_DELAY * (attempt + 1))
        except OSError as exc:
            if _is_cross_device(exc):
                return _copy_verify_move(src, dst, retries)
            raise
    raise OSError(f"could not move {src}")  # pragma: no cover - loop always returns/raises


# ============================================================
# Type Definitions
# ============================================================


class VersionEntry(TypedDict):
    """Version entry for a document"""

    version: str
    markdown_path: str
    original_file: str
    created_at: str
    created_by: str
    ocr_provider: str
    ocr_confidence: float
    hash: str


class DocumentEntry(TypedDict):
    """Document entry in registry"""

    doc_id: str
    title: str
    current_version: str
    versions: list[VersionEntry]
    doc_type: Literal["SOP", "WI", "FORM", "DHF", "OTHER"]
    status: Literal["active", "obsolete", "draft"]
    related_documents: list[str]


class DocumentRegistry(TypedDict):
    """Document registry structure"""

    registry_version: str
    last_updated: str
    document_count: int
    documents: list[DocumentEntry]


# ============================================================
# Constants
# ============================================================

DOC_TYPES = ["SOP", "WI", "FORM", "DHF", "OTHER"]
POC_DOCUMENT_LIMIT = 9999  # v2.5.0: Removed 20-file limit per user request


# ============================================================
# Markdown Storage Manager
# ============================================================


class MarkdownStorageManager:
    """
    Manages Markdown document storage with version control.
    Enforces POC document limit of 20 documents.
    """

    def __init__(
        self,
        base_path: str = "markdown_storage",
        index_sync: Optional[Callable] = None,
    ):
        """
        Initialize the Markdown Storage Manager.

        Args:
            base_path: Base directory for markdown storage
            index_sync: Optional callback ``(event, doc_id, markdown_path)``
                invoked after a version update (event "updated") or an obsolete
                (event "obsoleted") so the search index can follow.  Must not
                block; failures are logged and ignored.  The production
                singleton (markdown_store_service.get_markdown_store) wires the
                vector-index hook; ad-hoc instances (tests, scripts) do not.
        """
        self.base_path = Path(base_path)
        self.documents_path = self.base_path / "documents"
        self.metadata_path = self.base_path / "metadata"
        self.ocr_artifacts_path = self.base_path / "ocr_artifacts"
        self.index_path = self.base_path / "index"
        self.archive_path = self.base_path / ARCHIVE_DIRNAME
        self.index_sync = index_sync

        self.registry_file = self.metadata_path / "document_registry.json"

        self._ensure_directories()
        self._load_registry()

    def _ensure_directories(self) -> None:
        """Create directory structure if not exists"""
        # Document type directories
        for doc_type in DOC_TYPES:
            (self.documents_path / doc_type).mkdir(parents=True, exist_ok=True)

        # Metadata directory
        self.metadata_path.mkdir(parents=True, exist_ok=True)

        # OCR artifacts directories
        (self.ocr_artifacts_path / "images").mkdir(parents=True, exist_ok=True)
        (self.ocr_artifacts_path / "tables").mkdir(parents=True, exist_ok=True)
        (self.ocr_artifacts_path / "stamps").mkdir(parents=True, exist_ok=True)

        # Index directory
        (self.index_path / "vector_embeddings").mkdir(parents=True, exist_ok=True)

    def _load_registry(self) -> None:
        """Load document registry from file"""
        if self.registry_file.exists():
            with open(self.registry_file, "r", encoding="utf-8") as f:
                self.registry: DocumentRegistry = json.load(f)
        else:
            self.registry = DocumentRegistry(
                registry_version="1.0",
                last_updated=datetime.now().isoformat(),
                document_count=0,
                documents=[],
            )
            self._save_registry()

    def _save_registry(self) -> None:
        """Save document registry to file with atomic write"""
        self.registry["last_updated"] = datetime.now().isoformat()
        self.registry["document_count"] = len(self.registry["documents"])

        # Atomic write: write to temp file then replace
        atomic_write_json(self.registry_file, self.registry)

    def _calculate_hash(self, content: str) -> str:
        """Calculate SHA-256 hash of content"""
        return f"sha256:{hashlib.sha256(content.encode('utf-8')).hexdigest()}"

    def _get_next_version(self, current_version: str) -> str:
        """
        Calculate next version number.

        Args:
            current_version: Current version string (e.g., "1.0", "2.1")

        Returns:
            Next version string
        """
        try:
            parts = current_version.replace("v", "").split(".")
            major = int(parts[0])
            minor = int(parts[1]) if len(parts) > 1 else 0
            return f"{major}.{minor + 1}"
        except (ValueError, IndexError):
            return "1.1"

    def get_document_count(self) -> int:
        """Get total number of documents in registry"""
        return len(self.registry["documents"])

    def check_document_limit(self, limit: int = POC_DOCUMENT_LIMIT) -> bool:
        """
        Check if under document limit.

        Args:
            limit: Maximum document count (default: 20 for POC)

        Returns:
            True if under limit, False if at or over limit
        """
        return self.get_document_count() < limit

    def get_remaining_slots(self, limit: int = POC_DOCUMENT_LIMIT) -> int:
        """Get number of remaining document slots"""
        return max(0, limit - self.get_document_count())

    def document_exists(self, doc_id: str) -> bool:
        """Check if document exists in registry"""
        return any(doc["doc_id"] == doc_id for doc in self.registry["documents"])

    def save_document(
        self,
        doc_id: str,
        title: str,
        doc_type: str,
        markdown_content: str,
        original_file: str,
        ocr_provider: str = "unknown",
        ocr_confidence: float = 0.0,
        user_id: str = "system",
        initial_version: str = None,
    ) -> dict:
        """
        Save a new document to storage.

        Args:
            doc_id: Document identifier (e.g., "SOP-001")
            title: Document title
            doc_type: Document type (SOP, WI, FORM, DHF, OTHER)
            markdown_content: Markdown content to save
            original_file: Path to original uploaded file
            ocr_provider: OCR provider used
            ocr_confidence: OCR confidence score
            user_id: User who created the document
            initial_version: OCR-detected version (e.g., "1", "2", "1.1").
                If provided, used instead of default "1.0".

        Returns:
            Dict with 'success', 'path', 'version' keys
        """
        # Check document limit
        if not self.check_document_limit():
            return {
                "success": False,
                "error": f"Document limit reached ({POC_DOCUMENT_LIMIT}). Cannot add new documents.",
                "remaining_slots": 0,
            }

        # Check if document already exists
        if self.document_exists(doc_id):
            return {
                "success": False,
                "error": f"Document {doc_id} already exists.",
            }

        # Validate doc_type
        if doc_type not in DOC_TYPES:
            doc_type = "OTHER"

        # Create markdown file — use OCR-detected version if provided
        version = initial_version if initial_version else "1.0"
        filename = f"{doc_id}_v{version}.md"
        file_path = self.documents_path / doc_type / filename

        # Write markdown content with atomic write
        atomic_write_text(file_path, markdown_content)

        # Calculate hash
        content_hash = self._calculate_hash(markdown_content)

        # Create version entry
        version_entry = VersionEntry(
            version=version,
            markdown_path=str(file_path.relative_to(self.base_path)),
            original_file=original_file,
            created_at=datetime.now().isoformat(),
            created_by=user_id,
            ocr_provider=ocr_provider,
            ocr_confidence=ocr_confidence,
            hash=content_hash,
        )

        # Create document entry
        doc_entry = DocumentEntry(
            doc_id=doc_id,
            title=title,
            current_version=version,
            versions=[version_entry],
            doc_type=doc_type,
            status="active",
            related_documents=[],
        )

        # Add to registry
        self.registry["documents"].append(doc_entry)
        self._save_registry()

        return {
            "success": True,
            "path": str(file_path),
            "version": version,
            "hash": content_hash,
            "remaining_slots": self.get_remaining_slots(),
        }

    def update_document(
        self,
        doc_id: str,
        markdown_content: str,
        original_file: str,
        ocr_provider: str = "unknown",
        ocr_confidence: float = 0.0,
        user_id: str = "system",
        explicit_version: str = None,
        new_title: str = None,
    ) -> dict:
        """
        Add a new version to an existing document.

        Args:
            doc_id: Document identifier
            markdown_content: New markdown content
            original_file: Path to original uploaded file
            ocr_provider: OCR provider used
            ocr_confidence: OCR confidence score
            user_id: User who updated the document
            explicit_version: v2.5.2 - If provided, use this version instead of auto-incrementing
                              (from OCR-detected version number on the document)
            new_title: If provided, update the document title to this value
                       (so the registry reflects the latest version's title)

        Returns:
            Dict with 'success', 'path', 'version', 'previous_version' keys
        """
        # Find document
        doc_entry = None
        doc_index = -1
        for i, doc in enumerate(self.registry["documents"]):
            if doc["doc_id"] == doc_id:
                doc_entry = doc
                doc_index = i
                break

        if doc_entry is None:
            return {
                "success": False,
                "error": f"Document {doc_id} not found. Use save_document() for new documents.",
            }

        # Calculate new version
        previous_version = doc_entry["current_version"]
        # v2.5.2: Use OCR-detected version if provided, otherwise auto-increment
        if explicit_version:
            new_version = explicit_version.replace("v", "").replace("V", "")
        else:
            new_version = self._get_next_version(previous_version)

        # Create markdown file
        doc_type = doc_entry["doc_type"]
        filename = f"{doc_id}_v{new_version}.md"
        file_path = self.documents_path / doc_type / filename

        # A record must never be overwritten (ISO 13485 4.2.5).  If the target
        # file already exists (same version string submitted again, or a file
        # left behind earlier) move it into the archive first; if that is not
        # possible, refuse the update instead of destroying the old content.
        if file_path.exists():
            pre_error = self._archive_colliding_file(doc_entry, file_path, new_version)
            if pre_error:
                return {"success": False, "error": pre_error}

        # Write markdown content with atomic write
        atomic_write_text(file_path, markdown_content)

        # Calculate hash
        content_hash = self._calculate_hash(markdown_content)

        # Create version entry
        version_entry = VersionEntry(
            version=new_version,
            markdown_path=str(file_path.relative_to(self.base_path)),
            original_file=original_file,
            created_at=datetime.now().isoformat(),
            created_by=user_id,
            ocr_provider=ocr_provider,
            ocr_confidence=ocr_confidence,
            hash=content_hash,
        )

        # Update document entry
        doc_entry["versions"].append(version_entry)
        doc_entry["current_version"] = new_version
        # Update title if a new title is provided from the new version
        if new_title:
            doc_entry["title"] = new_title
        self.registry["documents"][doc_index] = doc_entry
        self._save_registry()

        # The new version is committed.  Superseded versions are now moved
        # into the archive (v2.6.0 deleted them — that destroyed controlled
        # records).  Archive problems never fail the update: the file stays
        # where it was, the entry records the error, a warning is logged, and
        # the next update/obsolete retries.
        protected = self._protected_paths(extra=[file_path, original_file])
        archive = self._archive_versions(
            doc_id, doc_entry.get("versions", [])[:-1], protected
        )
        if archive["snapshots"]:
            try:
                self._save_registry()
            except Exception as exc:
                logger.warning(
                    "Registry save after archiving %s failed (%s) — moving files back",
                    doc_id, exc,
                )
                self._rollback_archive(archive)
                archive["errors"].append(f"registry save failed, archive rolled back: {exc}")
                archive["files"] = []

        self._notify_index("updated", doc_id, str(file_path))

        return {
            "success": True,
            "path": str(file_path),
            "version": new_version,
            "previous_version": previous_version,
            "hash": content_hash,
            "files_archived": archive["files"],
            "files_archived_count": len(archive["files"]),
            "archive_path": self._doc_archive_path_if_any(doc_id),
            "archive_errors": archive["errors"],
        }

    # ------------------------------------------------------------------
    # Archive helpers (feedback 1207, bug 9) — files are moved, never deleted
    # ------------------------------------------------------------------

    def _doc_archive_root(self, doc_id: str) -> Path:
        return self.archive_path / _safe_path_component(doc_id)

    def _doc_archive_path_if_any(self, doc_id: str) -> Optional[str]:
        root = self._doc_archive_root(doc_id)
        return str(root) if root.is_dir() else None

    def _new_archive_dir(self, doc_id: str, version: str) -> Path:
        """Create a fresh, never-reused directory for one archive operation."""
        base = self._doc_archive_root(doc_id) / f"v{_safe_path_component(version)}"
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        n = 0
        while True:
            candidate = base / (stamp if n == 0 else f"{stamp}-{n}")
            try:
                candidate.mkdir(parents=True, exist_ok=False)
                return candidate
            except FileExistsError:
                n += 1

    @staticmethod
    def _resolve_original_path(original_file: str) -> Optional[Path]:
        """Same resolution the v2.6.0/v2.7.0 cleanup used (cwd-relative)."""
        if not original_file:
            return None
        path = Path(original_file)
        if not path.is_absolute():
            path = Path.cwd() / original_file
        return path if path.is_file() else None

    @staticmethod
    def _find_version_entry(doc_entry: dict, version: Optional[str]) -> Optional[dict]:
        """Latest version entry with this version string (None if absent)."""
        for ver in reversed(doc_entry.get("versions", [])):
            if ver.get("version") == version:
                return ver
        return None

    def _protected_paths(
        self, exclude_doc_id: Optional[str] = None, extra: Iterable = ()
    ) -> set:
        """Files that must stay in the active area: the current version of
        every non-obsolete document (a shared upload must not be archived away
        from under another document) plus ``extra``."""
        out = set()
        for doc in self.registry.get("documents", []):
            if doc.get("doc_id") == exclude_doc_id or doc.get("status") == "obsolete":
                continue
            cur = self._find_version_entry(doc, doc.get("current_version"))
            if not cur or cur.get("archived"):
                continue
            if cur.get("markdown_path"):
                out.add(_norm_path(self.base_path / cur["markdown_path"]))
            orig = self._resolve_original_path(cur.get("original_file", ""))
            if orig is not None:
                out.add(_norm_path(orig))
        for item in extra:
            if item:
                out.add(_norm_path(item))  # relative -> cwd, as _resolve_original_path
        return out

    def _move_to_archive(self, src: Path, dst: Path, errors: list, label: str) -> bool:
        try:
            safe_move_file(src, dst)
            return True
        except Exception as exc:
            logger.warning("Archive move failed (%s): %s -> %s: %s", label, src, dst, exc)
            errors.append(f"{label} {src}: {exc}")
            return False

    def _archive_version_files(
        self,
        doc_id: str,
        ver: dict,
        protected: set,
        include_uploads_copy: bool = False,
    ) -> dict:
        """Move whatever of ONE version is still in the active area into a
        fresh archive directory and record it in ``ver`` (mutated in place).

        Each file is handled independently; a failed move leaves that file in
        place and is recorded in ``ver["archive_errors"]``.
        """
        moved: list = []
        errors: list = []
        now = datetime.now().isoformat()
        version = str(ver.get("version") or "unknown")
        archive_dir: Optional[Path] = None

        def target_dir() -> Path:
            nonlocal archive_dir
            if archive_dir is None:
                archive_dir = self._new_archive_dir(doc_id, version)
            return archive_dir

        # 1. Markdown conversion (the controlled content itself)
        md_rel = ver.get("markdown_path") or ""
        if md_rel and not ver.get("archived"):
            md_src = self.base_path / md_rel
            if md_src.is_file():
                if _norm_path(md_src) in protected:
                    logger.info("Archive: %s is used by a current version — left in place", md_src)
                else:
                    dst = target_dir() / md_src.name
                    if self._move_to_archive(md_src, dst, errors, "markdown"):
                        rel = str(dst.relative_to(self.base_path))
                        ver["archived_from_markdown_path"] = md_rel
                        ver["markdown_path"] = rel
                        ver["archive_markdown_path"] = rel
                        ver["archived"] = True
                        ver["archived_at"] = now
                        # Legacy key: "no longer in the active area" (readers use it
                        # only as a superseded marker).  NOT "gone": see `archived`.
                        ver["files_removed"] = True
                        ver["files_removed_at"] = now
                        moved.append((md_src, dst))

        # 2. Original upload
        orig_src = None
        if not ver.get("archive_original_path"):
            orig_src = self._resolve_original_path(ver.get("original_file", ""))
            if orig_src is not None and _norm_path(orig_src) in protected:
                logger.info("Archive: %s is used by a current version — left in place", orig_src)
                orig_src = None
            if orig_src is not None:
                dst = target_dir() / "original" / orig_src.name
                if self._move_to_archive(orig_src, dst, errors, "original"):
                    ver["archive_original_path"] = str(dst.relative_to(self.base_path))
                    moved.append((orig_src, dst))

        # 3. Separate uploads/ copy (obsolete only, as v2.7.0 handled it)
        orig_name = Path(ver.get("original_file") or "").name
        if include_uploads_copy and orig_name and not ver.get("archive_uploads_path"):
            up_src = Path("uploads") / orig_name
            already = {_norm_path(s) for s, _ in moved}
            if (
                up_src.is_file()
                and _norm_path(up_src) not in already
                and _norm_path(up_src) not in protected
            ):
                dst = target_dir() / "uploads" / up_src.name
                if self._move_to_archive(up_src, dst, errors, "upload copy"):
                    ver["archive_uploads_path"] = str(dst.relative_to(self.base_path))
                    moved.append((up_src, dst))

        if errors:
            ver["archive_errors"] = errors
            ver["archive_errors_at"] = now
        elif moved:
            ver.pop("archive_errors", None)
            ver.pop("archive_errors_at", None)

        # Do not leave an empty timestamp directory behind when nothing moved.
        if archive_dir is not None and not moved:
            try:
                for sub in ("original", "uploads"):
                    if (archive_dir / sub).is_dir() and not any((archive_dir / sub).iterdir()):
                        (archive_dir / sub).rmdir()
                if not any(archive_dir.iterdir()):
                    archive_dir.rmdir()
            except OSError:
                pass
        return {"moved": moved, "errors": errors}

    def _archive_versions(
        self,
        doc_id: str,
        versions: list,
        protected: set,
        include_uploads_copy: bool = False,
    ) -> dict:
        """Archive several version entries; returns what is needed to report
        the result or roll it back (``moved`` pairs + entry snapshots)."""
        result = {"moved": [], "snapshots": [], "files": [], "errors": []}
        for ver in versions:
            snapshot = copy.deepcopy(ver)
            r = self._archive_version_files(doc_id, ver, protected, include_uploads_copy)
            if ver != snapshot:
                result["snapshots"].append((ver, snapshot))
            result["moved"].extend(r["moved"])
            result["files"].extend(str(dst) for _, dst in r["moved"])
            result["errors"].extend(r["errors"])
        return result

    def _rollback_archive(self, archive: dict) -> None:
        """Undo an archive pass whose registry update could not be persisted,
        so the index on disk never points at a file that is not there."""
        for src, dst in reversed(archive.get("moved", [])):
            try:
                safe_move_file(dst, src)
            except Exception as exc:
                logger.error(
                    "Rollback failed: archived file %s could not be moved back to %s: %s",
                    dst, src, exc,
                )
        for ver, snapshot in archive.get("snapshots", []):
            ver.clear()
            ver.update(snapshot)

    def _archive_colliding_file(
        self, doc_entry: dict, file_path: Path, new_version: str
    ) -> Optional[str]:
        """Move an existing file at the new version's target path into the
        archive before it would be overwritten.  Returns an error string when
        that is not possible (the caller then refuses the update)."""
        doc_id = doc_entry["doc_id"]
        target = _norm_path(file_path)
        owners = [
            v for v in doc_entry.get("versions", [])
            if v.get("markdown_path") and _norm_path(self.base_path / v["markdown_path"]) == target
        ]
        label_version = str(owners[-1].get("version")) if owners else f"{new_version}-unregistered"
        snapshots = [(v, copy.deepcopy(v)) for v in owners]
        errors: list = []
        dst = self._new_archive_dir(doc_id, label_version) / file_path.name
        if not self._move_to_archive(file_path, dst, errors, "existing file"):
            try:
                dst.parent.rmdir()
            except OSError:
                pass
            return (
                f"Cannot add version {new_version} of {doc_id}: {file_path.name} already "
                f"exists and could not be archived ({'; '.join(errors)}). Nothing was overwritten."
            )
        now = datetime.now().isoformat()
        rel = str(dst.relative_to(self.base_path))
        for v in owners:
            v["archived_from_markdown_path"] = v.get("markdown_path")
            v["markdown_path"] = rel
            v["archive_markdown_path"] = rel
            v["archived"] = True
            v["archived_at"] = now
            v["files_removed"] = True
            v["files_removed_at"] = now
        if owners:
            try:
                self._save_registry()
            except Exception as exc:
                self._rollback_archive({"moved": [(file_path, dst)], "snapshots": snapshots})
                return f"Cannot add version {new_version} of {doc_id}: registry update failed ({exc})."
        else:
            logger.warning(
                "Unregistered file %s was in the way of %s v%s — archived to %s",
                file_path, doc_id, new_version, dst,
            )
        return None

    def get_version_file_state(self, ver_entry: dict) -> str:
        """Where a version's markdown is: "active", "archived", "removed"
        (physically deleted by the pre-2026-12 cleanup) or "missing"."""
        md = ver_entry.get("markdown_path")
        exists = bool(md) and (self.base_path / md).is_file()
        if ver_entry.get("archived"):
            return "archived" if exists else "missing"
        if exists:
            return "active"
        if ver_entry.get("files_removed"):
            return "removed"
        return "missing"

    def _notify_index(self, event: str, doc_id: str, markdown_path: Optional[str] = None) -> None:
        """Tell the search index about a version change; never raises."""
        hook = getattr(self, "index_sync", None)
        if hook is None:
            return
        try:
            hook(event, doc_id, markdown_path)
        except Exception as exc:
            logger.warning("Index sync hook failed (%s %s): %s", event, doc_id, exc)

    def get_document(self, doc_id: str, version: Optional[str] = None) -> dict:
        """
        Get document content.

        Args:
            doc_id: Document identifier
            version: Specific version (uses current if None)

        Returns:
            Dict with 'success', 'content', 'metadata' keys
        """
        # Find document
        doc_entry = None
        for doc in self.registry["documents"]:
            if doc["doc_id"] == doc_id:
                doc_entry = doc
                break

        if doc_entry is None:
            return {"success": False, "error": f"Document {doc_id} not found"}

        # Find version — the LATEST entry with that version string, so a
        # re-submitted version (whose older entry was archived) reads current.
        target_version = version or doc_entry["current_version"]
        version_entry = self._find_version_entry(doc_entry, target_version)

        if version_entry is None:
            return {
                "success": False,
                "error": f"Version {target_version} not found for {doc_id}",
            }

        # Read content.  Archived versions keep a readable markdown_path that
        # points into <base_path>/_archive, so superseded and obsolete
        # versions stay retrievable (ISO 13485 4.2.5).
        file_path = self.base_path / version_entry["markdown_path"]
        if not file_path.exists():
            file_state = self.get_version_file_state(version_entry)
            error = f"Markdown file not found: {file_path}"
            if file_state == "removed":
                error += " (physically deleted by the pre-2026-12 version cleanup)"
            return {"success": False, "error": error, "file_state": file_state}

        with open(file_path, "r", encoding="utf-8") as f:
            content = f.read()

        return {
            "success": True,
            "content": content,
            "metadata": {
                "doc_id": doc_id,
                "title": doc_entry["title"],
                "version": target_version,
                "doc_type": doc_entry["doc_type"],
                "status": doc_entry["status"],
                "created_at": version_entry["created_at"],
                "created_by": version_entry["created_by"],
                "ocr_provider": version_entry["ocr_provider"],
                "ocr_confidence": version_entry["ocr_confidence"],
                "hash": version_entry["hash"],
                "archived": bool(version_entry.get("archived")),
                "archived_at": version_entry.get("archived_at"),
            },
        }

    def list_documents(self, doc_type: Optional[str] = None) -> list[dict]:
        """
        List all documents in registry.

        Args:
            doc_type: Filter by document type (optional)

        Returns:
            List of document summaries
        """
        documents = []
        for doc in self.registry["documents"]:
            if doc_type is None or doc["doc_type"] == doc_type:
                documents.append(
                    {
                        "doc_id": doc["doc_id"],
                        "title": doc["title"],
                        "doc_type": doc["doc_type"],
                        "current_version": doc["current_version"],
                        "status": doc["status"],
                        "version_count": len(doc["versions"]),
                    }
                )
        return documents

    def get_version_history(self, doc_id: str) -> list[dict]:
        """
        Get version history for a document.

        Args:
            doc_id: Document identifier

        Returns:
            List of version entries
        """
        for doc in self.registry["documents"]:
            if doc["doc_id"] == doc_id:
                return doc["versions"]
        return []

    def set_document_status(self, doc_id: str, status: str) -> bool:
        """
        Set document status.

        Args:
            doc_id: Document identifier
            status: New status (active, obsolete, draft)

        Returns:
            True if successful
        """
        if status not in ["active", "obsolete", "draft"]:
            return False

        for i, doc in enumerate(self.registry["documents"]):
            if doc["doc_id"] == doc_id:
                self.registry["documents"][i]["status"] = status
                self._save_registry()
                return True
        return False

    def obsolete_document(
        self,
        doc_id: str,
        reason: str = "",
        user_id: str = "system",
    ) -> dict:
        """
        v2.7.0: Mark a document as obsolete (作廢).
        - Sets status to 'obsolete'
        - 2026-12: MOVES every version's markdown, original upload and the
          uploads/ copy into <base_path>/_archive/<doc_id>/... (v2.7.0 deleted
          them, destroying controlled records — ISO 13485 4.2.4 g / 4.2.5)
        - Keeps the registry entry as an audit record
        - Records obsolete metadata (reason, who, when)

        Args:
            doc_id: Document identifier (e.g., "OTHER-016")
            reason: Reason for obsoleting the document
            user_id: User who performed the action

        Returns:
            Dict with 'success', 'doc_id', 'title', 'doc_type', 'version',
            'reason', 'files_archived', 'files_archived_count', 'archive_path',
            'archive_errors'.  Legacy keys 'files_deleted' / 'files_deleted_count'
            are kept for callers but are always [] / 0: nothing is deleted.
        """
        # Find document
        doc_entry = None
        doc_index = -1
        for i, doc in enumerate(self.registry["documents"]):
            if doc["doc_id"] == doc_id:
                doc_entry = doc
                doc_index = i
                break

        if doc_entry is None:
            return {"success": False, "error": f"文件 {doc_id} 不存在"}

        if doc_entry.get("status") == "obsolete":
            return {"success": False, "error": f"文件 {doc_id} 已經是作廢狀態"}

        # Collect info before archiving
        title = doc_entry.get("title", "")
        doc_type = doc_entry.get("doc_type", "OTHER")
        current_version = doc_entry.get("current_version", "")
        doc_snapshot = copy.deepcopy(doc_entry)

        # Move every version's files (markdown + original + uploads/ copy) that
        # is still in the active area into the archive.  A failed move leaves
        # that file in place and is recorded on the version entry; the
        # document is obsoleted regardless (status is what blocks its use).
        protected = self._protected_paths(exclude_doc_id=doc_id)
        archive = self._archive_versions(
            doc_id, doc_entry.get("versions", []), protected, include_uploads_copy=True
        )

        # Update document status to obsolete
        doc_entry["status"] = "obsolete"
        doc_entry["obsoleted_at"] = datetime.now().isoformat()
        doc_entry["obsoleted_by"] = user_id
        doc_entry["obsolete_reason"] = reason
        self.registry["documents"][doc_index] = doc_entry
        try:
            self._save_registry()
        except Exception:
            # Keep disk and memory consistent: files back, entry restored.
            self._rollback_archive(archive)
            doc_entry.clear()
            doc_entry.update(doc_snapshot)
            raise

        if archive["errors"]:
            logger.warning(
                "Obsolete %s: %d file(s) could not be archived and stay in place: %s",
                doc_id, len(archive["errors"]), archive["errors"],
            )
        self._notify_index("obsoleted", doc_id, None)

        return {
            "success": True,
            "doc_id": doc_id,
            "title": title,
            "doc_type": doc_type,
            "version": current_version,
            # Nothing is deleted any more; keys kept for existing callers.
            "files_deleted": [],
            "files_deleted_count": 0,
            "files_archived": archive["files"],
            "files_archived_count": len(archive["files"]),
            "archive_path": self._doc_archive_path_if_any(doc_id),
            "archive_errors": archive["errors"],
            "reason": reason,
        }

    def add_related_document(self, doc_id: str, related_doc_id: str) -> bool:
        """
        Add a related document reference.

        Args:
            doc_id: Document identifier
            related_doc_id: Related document identifier

        Returns:
            True if successful
        """
        for i, doc in enumerate(self.registry["documents"]):
            if doc["doc_id"] == doc_id:
                if related_doc_id not in doc["related_documents"]:
                    self.registry["documents"][i]["related_documents"].append(
                        related_doc_id
                    )
                    self._save_registry()
                return True
        return False

    def get_storage_stats(self) -> dict:
        """Get storage statistics"""
        total_versions = sum(len(doc["versions"]) for doc in self.registry["documents"])

        type_counts = {}
        for doc_type in DOC_TYPES:
            type_counts[doc_type] = sum(
                1 for doc in self.registry["documents"] if doc["doc_type"] == doc_type
            )

        return {
            "total_documents": self.get_document_count(),
            "total_versions": total_versions,
            "remaining_slots": self.get_remaining_slots(),
            "limit": POC_DOCUMENT_LIMIT,
            "by_type": type_counts,
            "registry_version": self.registry["registry_version"],
            "last_updated": self.registry["last_updated"],
        }

    # ============================================================
    # v2.4.8 New Methods - OCR Auto-Save & Search
    # ============================================================

    @staticmethod
    def compute_sha256(file_path: str) -> str:
        """
        Compute SHA-256 hash of a file.

        Args:
            file_path: Path to the file

        Returns:
            SHA-256 hash string with 'sha256:' prefix
        """
        sha256_hash = hashlib.sha256()
        with open(file_path, "rb") as f:
            for chunk in iter(lambda: f.read(8192), b""):
                sha256_hash.update(chunk)
        return f"sha256:{sha256_hash.hexdigest()}"

    def save_ocr_document(
        self,
        markdown_content: str,
        source_filename: str,
        source_sha256: Optional[str] = None,
        title: Optional[str] = None,
        doc_id: Optional[str] = None,
        doc_type: str = "OTHER",
        tags: Optional[List[str]] = None,
        ocr_provider: str = "unknown",
        ocr_confidence: float = 0.0,
        user_id: str = "system",
        source_file_path: Optional[str] = None,
        detected_version: Optional[str] = None,
        sig_result: Optional[dict] = None,
    ) -> dict:
        """
        Save OCR-processed document to Markdown storage.

        Args:
            markdown_content: OCR result in Markdown format
            source_filename: Original filename that was OCR'd
            source_sha256: SHA-256 hash of source file (optional)
            title: Document title (extracted from content if not provided)
            doc_id: Document ID extracted from filename (e.g., "QM-001").
                If provided, used instead of auto-generating a sequential ID.
            doc_type: Document type (SOP, WI, FORM, DHF, OTHER)
            tags: Optional list of tags for categorization
            ocr_provider: OCR provider used (e.g., "gpt-4o", "claude-3")
            ocr_confidence: OCR confidence score (0.0-1.0)
            user_id: User who uploaded the document
            source_file_path: Full path to the uploaded file (with timestamp prefix).
                If provided, stored as original_file for reliable retrieval.
            detected_version: OCR-detected version string (e.g., "1", "2", "1.1").
                If provided, used as initial version instead of default "1.0".

        Returns:
            Dict with 'success', 'doc_id', 'path', 'version' keys
        """
        # Check document limit
        if not self.check_document_limit():
            return {
                "success": False,
                "error": f"Document limit reached ({POC_DOCUMENT_LIMIT}). Cannot add new documents.",
                "remaining_slots": 0,
            }

        # Validate doc_type
        if doc_type not in DOC_TYPES:
            doc_type = "OTHER"

        # v3.1.0: Use provided doc_id (extracted from filename) if available,
        # otherwise fall back to auto-generated sequential ID
        if not doc_id:
            doc_id = self._generate_doc_id(doc_type)

        # Extract title from content if not provided
        if not title:
            title = self._extract_title_from_markdown(markdown_content, source_filename)

        # Add metadata header to markdown content
        metadata_header = self._create_metadata_header(
            doc_id=doc_id,
            title=title,
            source_filename=source_filename,
            source_sha256=source_sha256,
            doc_type=doc_type,
            tags=tags or [],
            ocr_provider=ocr_provider,
            ocr_confidence=ocr_confidence,
        )
        full_content = metadata_header + markdown_content

        # Save using existing method
        # v3.1.0: Use source_file_path (full path with timestamp) if provided,
        # so get_original_file_path() can reliably find the uploaded file.
        original_file_value = source_file_path if source_file_path else source_filename
        result = self.save_document(
            doc_id=doc_id,
            title=title,
            doc_type=doc_type,
            markdown_content=full_content,
            original_file=original_file_value,
            ocr_provider=ocr_provider,
            ocr_confidence=ocr_confidence,
            user_id=user_id,
            initial_version=detected_version,
        )

        if result.get("success"):
            result["doc_id"] = doc_id
            result["title"] = title
            result["source_sha256"] = source_sha256
            # Persist signature detection result in registry
            if sig_result is not None:
                for doc in self.registry["documents"]:
                    if doc["doc_id"] == doc_id:
                        doc["sig_result"] = sig_result
                        break
                self._save_registry()

        return result

    def _generate_doc_id(self, doc_type: str) -> str:
        """
        Generate a unique document ID based on doc_type.
        Format: {DOC_TYPE}-{SEQUENCE:03d}
        """
        # Count existing documents of this type
        existing_count = sum(
            1 for doc in self.registry["documents"] if doc["doc_type"] == doc_type
        )
        sequence = existing_count + 1
        return f"{doc_type}-{sequence:03d}"

    def _extract_title_from_markdown(self, content: str, fallback: str) -> str:
        """
        Extract title from Markdown content.
        Looks for first H1 heading or uses fallback.
        """
        # Look for # Title pattern
        match = re.search(r"^#\s+(.+)$", content, re.MULTILINE)
        if match:
            return match.group(1).strip()

        # Look for first non-empty line
        for line in content.split("\n"):
            line = line.strip()
            if line and not line.startswith("---"):
                return line[:100]  # Limit title length

        # Use filename without extension as fallback
        return Path(fallback).stem

    def _create_metadata_header(
        self,
        doc_id: str,
        title: str,
        source_filename: str,
        source_sha256: Optional[str],
        doc_type: str,
        tags: List[str],
        ocr_provider: str,
        ocr_confidence: float,
    ) -> str:
        """Create YAML frontmatter metadata header for Markdown document."""
        tags_str = ", ".join(tags) if tags else ""
        return f"""---
doc_id: {doc_id}
title: {title}
source_file: {source_filename}
source_sha256: {source_sha256 or "N/A"}
doc_type: {doc_type}
tags: [{tags_str}]
ocr_provider: {ocr_provider}
ocr_confidence: {ocr_confidence:.2f}
created_at: {datetime.now().isoformat()}
---

"""

    def search_documents(
        self,
        query: str,
        doc_type: Optional[str] = None,
        latest_only: bool = True,
        limit: int = 10,
        include_archived: bool = False,
    ) -> List[dict]:
        """
        Full-text search across all Markdown documents.

        Args:
            query: Search query string (case-insensitive)
            doc_type: Filter by document type (optional)
            latest_only: Only search latest version of each document
            limit: Maximum number of results to return
            include_archived: Also search obsolete documents and archived
                (superseded) versions.  Off by default: before 2026-12 those
                files were deleted, so search never returned them, and ISO
                13485 4.2.4 requires preventing unintended use of obsolete
                documents.

        Returns:
            List of matching documents with snippets
        """
        import re as _re

        results = []
        query_lower = query.lower()

        # Improved tokenization: split on whitespace AND extract
        # alphanumeric tokens (e.g. "QP-423") separately from CJK text.
        # This handles Chinese queries like "QP-423文件的目的是什麼？"
        # by extracting ["qp-423", "文件的目的是什麼"] as search tokens.
        raw_words = query_lower.split()
        query_tokens = []
        for w in raw_words:
            # Split each word into alphanumeric parts and CJK parts
            parts = _re.findall(
                r"[a-z0-9][\w\-]*[a-z0-9]|[a-z0-9]+|[\u4e00-\u9fff\u3400-\u4dbf]+", w
            )
            if parts:
                query_tokens.extend(parts)
            else:
                query_tokens.append(w)
        # Remove very short CJK tokens (single chars that are likely particles)
        query_tokens = [
            t for t in query_tokens if len(t) > 1 or _re.match(r"[a-z0-9]", t)
        ]
        if not query_tokens:
            query_tokens = [query_lower]

        for doc in self.registry["documents"]:
            # Filter by doc_type if specified
            if doc_type and doc["doc_type"] != doc_type:
                continue
            if not include_archived and doc.get("status") == "obsolete":
                continue

            # Get versions to search
            if latest_only:
                versions_to_search = [doc["versions"][-1]] if doc["versions"] else []
            else:
                versions_to_search = doc["versions"]

            for version_entry in versions_to_search:
                if not include_archived and version_entry.get("archived"):
                    continue
                file_path = self.base_path / version_entry["markdown_path"]
                if not file_path.exists():
                    continue

                try:
                    with open(file_path, "r", encoding="utf-8") as f:
                        content = f.read()
                except Exception:
                    continue

                content_lower = content.lower()

                # Also search in doc_id and title (metadata match)
                meta_text = f"{doc.get('doc_id', '')} {doc.get('title', '')}".lower()
                searchable = content_lower + "\n" + meta_text

                # Check if any query token is present (OR-based for better recall)
                matched = any(token in searchable for token in query_tokens)
                if not matched:
                    continue

                # Find snippet around first match
                first_token = next(
                    (t for t in query_tokens if t in content_lower), query_tokens[0]
                )
                snippet = self._extract_snippet(content, first_token, context_chars=150)

                results.append(
                    {
                        "doc_id": doc["doc_id"],
                        "title": doc["title"],
                        "doc_type": doc["doc_type"],
                        "version": version_entry["version"],
                        "status": doc["status"],
                        "snippet": snippet,
                        "path": str(file_path),
                        "created_at": version_entry["created_at"],
                    }
                )

                if len(results) >= limit:
                    return results

        return results

    def _extract_snippet(
        self, content: str, query_word: str, context_chars: int = 150
    ) -> str:
        """Extract a snippet of text around the first occurrence of query word."""
        content_lower = content.lower()
        pos = content_lower.find(query_word.lower())

        if pos == -1:
            # Return beginning of content if word not found
            return content[: context_chars * 2] + "..."

        # Calculate start and end positions
        start = max(0, pos - context_chars)
        end = min(len(content), pos + len(query_word) + context_chars)

        # Adjust to word boundaries
        if start > 0:
            # Find next space after start
            space_pos = content.find(" ", start)
            if space_pos != -1 and space_pos < pos:
                start = space_pos + 1

        if end < len(content):
            # Find last space before end
            space_pos = content.rfind(" ", pos, end)
            if space_pos != -1:
                end = space_pos

        snippet = content[start:end].strip()

        # Add ellipsis
        if start > 0:
            snippet = "..." + snippet
        if end < len(content):
            snippet = snippet + "..."

        return snippet

    def find_referencing_documents(self, doc_id: str) -> List[dict]:
        """
        Find all documents that reference the given doc_id in their content.
        Used after version updates to notify users of affected documents.

        Args:
            doc_id: Document identifier to search for references

        Returns:
            List of documents that reference this doc_id
        """
        referencing = []
        doc_id_lower = doc_id.lower()

        for doc in self.registry["documents"]:
            # Skip the document itself
            if doc["doc_id"] == doc_id:
                continue

            # Check related_documents field first
            if doc_id in doc.get("related_documents", []):
                referencing.append(
                    {
                        "doc_id": doc["doc_id"],
                        "title": doc["title"],
                        "doc_type": doc["doc_type"],
                        "current_version": doc["current_version"],
                        "reference_type": "explicit",
                    }
                )
                continue

            # Search latest version content for references.  Obsolete /
            # archived content is not a live reference (before 2026-12 those
            # files were deleted, so they were never reported either).
            if doc["versions"] and doc.get("status") != "obsolete":
                latest_version = doc["versions"][-1]
                if latest_version.get("archived"):
                    continue
                file_path = self.base_path / latest_version["markdown_path"]
                if file_path.exists():
                    try:
                        with open(file_path, "r", encoding="utf-8") as f:
                            content = f.read().lower()
                        if doc_id_lower in content:
                            referencing.append(
                                {
                                    "doc_id": doc["doc_id"],
                                    "title": doc["title"],
                                    "doc_type": doc["doc_type"],
                                    "current_version": doc["current_version"],
                                    "reference_type": "content",
                                }
                            )
                    except Exception:
                        continue

        return referencing

    def get_document_by_source_hash(self, source_sha256: str) -> Optional[dict]:
        """
        Find a document by its source file SHA-256 hash.
        Useful for detecting duplicate uploads.

        Args:
            source_sha256: SHA-256 hash of the source file

        Returns:
            Document entry if found, None otherwise
        """
        for doc in self.registry["documents"]:
            if doc.get("status") == "obsolete":
                continue  # pre-2026-12 these files were deleted; keep that behaviour
            for version in doc["versions"]:
                if version.get("archived"):
                    continue
                # Check if the version's markdown file contains this hash
                file_path = self.base_path / version["markdown_path"]
                if file_path.exists():
                    try:
                        with open(file_path, "r", encoding="utf-8") as f:
                            content = f.read(500)  # Only read header
                            if source_sha256 in content:
                                return {
                                    "doc_id": doc["doc_id"],
                                    "title": doc["title"],
                                    "version": version["version"],
                                    "doc_type": doc["doc_type"],
                                }
                    except Exception:
                        continue
        return None

    def get_original_file_path(
        self, doc_id: str, version: str = None, include_archived: bool = False
    ) -> Optional[str]:
        """
        v2.5.4: Resolve the original uploaded file path for a document.
        Searches multiple locations: direct path, uploads/, mock-data/.

        Args:
            doc_id: Document identifier
            version: Specific version (None = latest)
            include_archived: Return the archived original of a superseded
                version / obsolete document.  Off by default so download
                listings keep offering only current, non-obsolete files
                (ISO 13485 4.2.4 g: prevent unintended use of obsolete documents).

        Returns:
            Absolute path to the original file if found, None otherwise
        """
        doc_entry = None
        for doc in self.registry["documents"]:
            if doc["doc_id"] == doc_id:
                doc_entry = doc
                break

        if not doc_entry or not doc_entry["versions"]:
            return None

        # Find the requested version
        if version:
            ver_entry = self._find_version_entry(doc_entry, version)
            if not ver_entry:
                return None
        else:
            # v2.6.0: Get latest version that hasn't been cleaned up
            ver_entry = doc_entry["versions"][-1]

        # 2026-12: archived originals live under <base_path>/_archive.
        if ver_entry.get("archive_original_path"):
            if not include_archived:
                return None
            archived = self.base_path / ver_entry["archive_original_path"]
            return str(archived.resolve()) if archived.is_file() else None
        # v2.6.0/v2.7.0 legacy entry: the file was physically deleted.
        if ver_entry.get("files_removed") and not ver_entry.get("archived"):
            return None
        # Superseded / obsolete whose original could not be moved: still not
        # offered as a current file unless explicitly requested.
        if not include_archived and (
            ver_entry.get("archived") or doc_entry.get("status") == "obsolete"
        ):
            return None

        original_file = ver_entry.get("original_file", "")
        if not original_file:
            return None

        # Try multiple resolution strategies
        search_paths = [
            Path(
                original_file
            ),  # Direct path (v3.1.0: may be full path with timestamp)
            Path("uploads") / Path(original_file).name,  # uploads/ folder
            Path("mock-data") / Path(original_file).name,  # mock-data/ folder
        ]

        for p in search_paths:
            if p.exists():
                return str(p.resolve())

        # v3.1.0: Fallback — search uploads/ for timestamp-prefixed files
        # matching the bare filename (for old registry entries that stored
        # only the original filename without the timestamp prefix)
        bare_name = Path(original_file).name
        try:
            uploads_dir = Path("uploads")
            if uploads_dir.exists():
                for f in sorted(uploads_dir.iterdir(), reverse=True):
                    # Match files ending with _<bare_name> (timestamp prefix pattern)
                    if f.name.endswith(f"_{bare_name}") or f.name == bare_name:
                        return str(f.resolve())
        except Exception:
            pass

        return None

    def list_documents_with_files(self) -> list:
        """
        v2.5.4: List all documents with original file availability info.

        Returns:
            List of dicts with doc_id, title, doc_type, version, has_original_file
        """
        result = []
        for doc in self.registry["documents"]:
            doc_id = doc["doc_id"]
            file_path = self.get_original_file_path(doc_id)
            result.append(
                {
                    "doc_id": doc_id,
                    "title": doc["title"],
                    "doc_type": doc["doc_type"],
                    "current_version": doc["current_version"],
                    "has_original_file": file_path is not None,
                    "original_file_path": file_path,
                    "file_extension": Path(file_path).suffix if file_path else None,
                }
            )
        return result

    def scan_regulatory_references(self) -> dict:
        """
        v3.0.0: Scan all documents for regulatory standard references.
        Comprehensive coverage of global medical device regulatory standards
        across all major markets and standards bodies.

        Returns:
            Dict with:
                'by_document': list of {doc_id, title, doc_type, version, standards: [str]}
                'aggregate': list of {standard, version, referenced_by: [doc_id]}
        """
        import re as _re

        # Comprehensive regex patterns for global regulatory standards
        patterns = [
            # ==========================================
            # International Standards Organizations
            # ==========================================
            # ISO: ISO 13485:2016, ISO 14971:2019, ISO/IEC 27001, ISO/TR 80002-2
            r"ISO(?:/(?:IEC|TR|TS|PAS))?\s*\d{4,5}(?:[-–]\d+)*(?:\s*:\s*\d{4})?",
            # IEC: IEC 62304:2006, IEC 60601-1-2:2014, IEC/TR 80002-1
            r"IEC(?:/(?:TR|TS|PAS))?\s*\d{4,5}(?:[-–]\d+)*(?:\s*:\s*\d{4})?",
            # ASTM: ASTM F2761, ASTM D4169, ASTM E2500
            r"ASTM\s*[A-Z]\s*\d{3,5}(?:[-–]\d+)?(?:\s*:\s*\d{4})?",
            # IEEE: IEEE 11073, IEEE 802.11
            r"IEEE\s*\d{3,5}(?:\.\d+)?(?:[-–]\d+)?(?:\s*:\s*\d{4})?",
            # CLSI: CLSI EP05, CLSI M100
            r"CLSI\s*[A-Z]{1,3}\s*\d{2,3}(?:[-–][A-Z]?\d*)?",
            # ICH: ICH Q7, ICH E6(R2), ICH Q10
            r"ICH\s*[QESM]\d{1,2}(?:\s*\([Rr]\d\))?",
            # WHO: WHO TRS (Technical Report Series)
            r"WHO\s+TRS\s*\d{3,4}",
            # ==========================================
            # United States (FDA / AAMI)
            # ==========================================
            # FDA 21 CFR: 21 CFR Part 820, 21 CFR Part 11, 21 CFR 820.30
            r"(?:FDA\s+)?21\s*CFR\s*(?:Part\s*|§\s*)?\d+(?:\.\d+)?",
            # AAMI: AAMI TIR45, AAMI ST79, AAMI/IEC 62304
            r"AAMI(?:/(?:IEC|ISO|ANSI))?\s*(?:TIR|ST|HE|SW|BI|EQ)?\s*\d{2,5}(?:[-–]\d+)?(?:\s*:\s*\d{4})?",
            # ANSI/AAMI: ANSI/AAMI ST79, ANSI/AAMI/IEC 62304
            r"ANSI(?:/AAMI)?(?:/(?:IEC|ISO))?\s*(?:TIR|ST|HE|SW|BI|EQ)?\s*\d{2,5}(?:[-–]\d+)?(?:\s*:\s*\d{4})?",
            # FDA Guidance documents (keyword match)
            r"FDA\s+(?:Guidance|Draft\s+Guidance|Final\s+Guidance)",
            # UL standards: UL 60601-1, UL 2900
            r"UL\s*\d{3,5}(?:[-–]\d+)*(?:\s*:\s*\d{4})?",
            # NIST: NIST SP 800-series
            r"NIST\s*(?:SP|IR|FIPS)?\s*\d{3,4}(?:[-–]\d+)?",
            # USP: USP <71>, USP <85>
            r"USP\s*(?:<\d+>|\d+)",
            # QSR (Quality System Regulation)
            r"QSR",
            # QMSR (Quality Management System Regulation - FDA final rule 2024)
            r"QMSR",
            # ==========================================
            # European Union
            # ==========================================
            # EU MDR / IVDR: EU MDR 2017/745, IVDR 2017/746
            r"(?:EU\s+)?(?:MDR|IVDR)\s*\d{4}/\d{3,4}",
            # MDD (Medical Device Directive): MDD 93/42/EEC
            r"MDD\s*\d{2}/\d{2,3}/(?:EEC|EC)",
            # AIMD Directive: 90/385/EEC
            r"AIMD\s*\d{2}/\d{2,3}/(?:EEC|EC)",
            # IVDD: 98/79/EC
            r"IVDD\s*\d{2}/\d{2,3}/(?:EEC|EC)",
            # EN standards: EN 60601-1, EN ISO 13485:2016
            r"EN\s+(?:ISO\s+)?\d{4,5}(?:[-–]\d+)*(?:\s*:\s*\d{4})?",
            # BS EN: BS EN ISO 13485, BS EN 60601-1
            r"BS\s+EN\s+(?:ISO\s+)?\d{4,5}(?:[-–]\d+)*(?:\s*:\s*\d{4})?",
            # DIN EN: DIN EN ISO 13485, DIN EN 62304
            r"DIN\s+(?:EN\s+)?(?:ISO\s+)?\d{4,5}(?:[-–]\d+)*(?:\s*:\s*\d{4})?",
            # NF: NF EN ISO 13485 (French)
            r"NF\s+(?:EN\s+)?(?:ISO\s+)?\d{4,5}(?:[-–]\d+)*(?:\s*:\s*\d{4})?",
            # UNI: UNI EN ISO 13485 (Italian)
            r"UNI\s+(?:EN\s+)?(?:ISO\s+)?\d{4,5}(?:[-–]\d+)*(?:\s*:\s*\d{4})?",
            # MDCG guidance: MDCG 2019-16, MDCG 2020-5
            r"MDCG\s*\d{4}[-–]\d{1,3}(?:\s*(?:rev|Rev|REV)\.?\s*\d+)?",
            # MEDDEV guidance: MEDDEV 2.7/1, MEDDEV 2.12-1
            r"MEDDEV\s*\d+\.?\d*(?:/\d+)?(?:[-–]\d+)?(?:\s*(?:rev|Rev|REV)\.?\s*\d+)?",
            # EU Directive numbers: 2017/745, 93/42/EEC
            r"\d{2,4}/\d{2,4}/(?:EU|EEC|EC)",
            # MDSAP
            r"MDSAP",
            # ==========================================
            # United Kingdom (post-Brexit)
            # ==========================================
            # UKCA marking / UK MDR
            r"UK(?:CA|\s+MDR)",
            # BS (British Standard): BS 5724, BS EN ISO 13485
            # (BS EN already covered above)
            # ==========================================
            # China (NMPA / CFDA / SFDA)
            # ==========================================
            # GB/T, GB: GB/T 42062, GB 9706.1
            r"GB(?:/T)?\s*\d{4,5}(?:\.\d+)?(?:[-–]\d{4})?",
            # YY/T, YY: YY/T 0287, YY 0505 (medical device industry standards)
            r"YY(?:/T)?\s*\d{4,5}(?:\.\d+)?(?:[-–]\d{4})?",
            # NMPA / CFDA / SFDA regulatory orders
            r"(?:NMPA|CFDA|SFDA)\s*(?:Order|令|公告)?\s*(?:No\.?\s*)?\d*",
            # ==========================================
            # Japan (PMDA / MHLW)
            # ==========================================
            # JIS: JIS T 0601-1, JIS Q 13485
            r"JIS\s*[A-Z]?\s*\d{4,5}(?:[-–]\d+)*(?:\s*:\s*\d{4})?",
            # JMDN (Japanese Medical Device Nomenclature)
            r"JMDN",
            # J-PAL / PMDA guidance
            r"PMDA\s+(?:Guidance|通知|通達)",
            # ==========================================
            # South Korea (MFDS / KFDA)
            # ==========================================
            # KS standards: KS P ISO 13485, KS C IEC 62304
            r"KS\s+[A-Z]\s+(?:ISO\s+|IEC\s+)?\d{4,5}(?:[-–]\d+)*(?:\s*:\s*\d{4})?",
            # MFDS / KFDA
            r"(?:MFDS|KFDA)\s*(?:Notification|고시)?\s*(?:No\.?\s*)?\d*",
            # ==========================================
            # Taiwan (TFDA)
            # ==========================================
            # CNS: CNS 13485, CNS 14971
            r"CNS\s*\d{4,5}(?:\s*:\s*\d{4})?",
            # TFDA
            r"TFDA",
            # ==========================================
            # Australia / New Zealand (TGA)
            # ==========================================
            # AS/NZS: AS/NZS ISO 13485
            r"AS(?:/NZS)?\s+(?:ISO\s+|IEC\s+)?\d{4,5}(?:[-–]\d+)*(?:\s*:\s*\d{4})?",
            # TGA
            r"TGA",
            # ==========================================
            # Canada (Health Canada)
            # ==========================================
            # CAN/CSA: CAN/CSA-ISO 13485, CSA C22.2 No. 60601
            r"(?:CAN/)?CSA[-–\s]+(?:ISO\s+|IEC\s+|C\d+\.\d+\s+(?:No\.\s*)?)?\d{3,5}(?:[-–]\d+)*(?:\s*:\s*\d{4})?",
            # SOR (Statutory Orders and Regulations)
            r"SOR/\d{2,4}[-–]\d+",
            # ==========================================
            # Brazil (ANVISA)
            # ==========================================
            # ANVISA RDC: RDC No. 185/2001
            r"(?:ANVISA\s+)?RDC\s*(?:No?\.?\s*)?\d+(?:/\d{4})?",
            # ABNT NBR: ABNT NBR ISO 13485
            r"ABNT\s+NBR\s+(?:ISO\s+|IEC\s+)?\d{4,5}(?:[-–]\d+)*(?:\s*:\s*\d{4})?",
            # ==========================================
            # India (CDSCO)
            # ==========================================
            # IS (Indian Standard): IS 13485, IS/ISO 14971
            r"IS(?:/ISO)?\s*\d{4,5}(?:[-–]\d+)*(?:\s*:\s*\d{4})?",
            # BIS
            r"BIS\s*\d{4,5}(?:\s*:\s*\d{4})?",
            # CDSCO / MDR 2017 (India)
            r"CDSCO",
            # ==========================================
            # Russia / EAEU (Eurasian Economic Union)
            # ==========================================
            # GOST R: GOST R ISO 13485, GOST R 51609
            r"GOST\s*(?:R\s+)?(?:ISO\s+|IEC\s+)?\d{4,5}(?:[-–]\d+)*(?:\s*:\s*\d{4})?",
            # EAEU TR (Technical Regulation)
            r"(?:EAEU|EAC)\s+TR\s*\d{3}/\d{4}",
            # ==========================================
            # Other Regional / Specific Standards
            # ==========================================
            # IMDRF guidance
            r"IMDRF(?:/\w+)?\s*(?:N\d+)?",
            # GHTF (predecessor to IMDRF)
            r"GHTF(?:/SG\d)?\s*(?:N\d+)?",
            # MIL-STD (US Military): MIL-STD-810, MIL-STD-461
            r"MIL[-–]STD[-–]\d{3,4}[A-Z]?",
            # IPC standards (electronics): IPC-A-610, IPC J-STD-001
            r"IPC[-–]?(?:[A-Z][-–])?\d{3,4}(?:[-–]\d+)?",
            # SAE (aerospace/automotive): SAE AS9100
            r"SAE\s*(?:AS|AMS|ARP|J)\s*\d{3,5}(?:[A-Z])?",
            # SEMI standards (semiconductor)
            r"SEMI\s*[A-Z]\d{1,3}(?:[-–]\d+)?",
            # OIML (metrology)
            r"OIML\s*[A-Z]\s*\d{1,3}",
            # Pharmacopoeia: Ph. Eur. only (EP/BP/JP/CP removed — too many false positives)
            r"Ph\.\s*Eur\.(?:\s*\d+(?:\.\d+)?)?",
        ]
        combined_pattern = "|".join(f"({p})" for p in patterns)

        by_document = []
        aggregate_map = {}  # standard_normalized -> {standard, referenced_by: set}

        for doc in self.registry["documents"]:
            if doc["status"] != "active":
                continue
            if not doc["versions"]:
                continue

            latest_version = doc["versions"][-1]
            if latest_version.get("archived"):
                continue  # superseded content is not an active reference
            file_path = self.base_path / latest_version["markdown_path"]
            if not file_path.exists():
                continue

            try:
                with open(file_path, "r", encoding="utf-8") as f:
                    content = f.read()
            except Exception:
                continue

            # Find all matches
            found_standards = set()
            for match in _re.finditer(combined_pattern, content, _re.IGNORECASE):
                raw = match.group(0).strip()
                # Normalize whitespace
                normalized = _re.sub(r"\s+", " ", raw).upper()
                found_standards.add(normalized)

            if found_standards:
                sorted_standards = sorted(found_standards)
                by_document.append(
                    {
                        "doc_id": doc["doc_id"],
                        "title": doc["title"],
                        "doc_type": doc["doc_type"],
                        "current_version": doc["current_version"],
                        "standards": sorted_standards,
                    }
                )

                for std in sorted_standards:
                    if std not in aggregate_map:
                        aggregate_map[std] = {
                            "standard": std,
                            "referenced_by": set(),
                        }
                    aggregate_map[std]["referenced_by"].add(doc["doc_id"])

        # Convert sets to sorted lists for JSON serialization
        aggregate = []
        for std_key in sorted(aggregate_map.keys()):
            entry = aggregate_map[std_key]
            aggregate.append(
                {
                    "standard": entry["standard"],
                    "referenced_by": sorted(entry["referenced_by"]),
                }
            )

        return {
            "by_document": by_document,
            "aggregate": aggregate,
        }


# ============================================================
# Module Test
# ============================================================

if __name__ == "__main__":
    print("Markdown Storage Manager Test")
    print("=" * 50)

    manager = MarkdownStorageManager()

    # Show stats
    stats = manager.get_storage_stats()
    print(f"Total documents: {stats['total_documents']}")
    print(f"Remaining slots: {stats['remaining_slots']}")
    print(f"Limit: {stats['limit']}")

    # Test save document
    if manager.check_document_limit():
        result = manager.save_document(
            doc_id="TEST-001",
            title="Test Document",
            doc_type="SOP",
            markdown_content="# Test Document\n\nThis is a test.",
            original_file="test.pdf",
            ocr_provider="test",
            ocr_confidence=0.95,
            user_id="test_user",
        )
        print(f"\nSave result: {result}")

    # List documents
    docs = manager.list_documents()
    print(f"\nDocuments: {docs}")
