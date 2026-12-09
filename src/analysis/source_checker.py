"""
AI-QMS — Phase 6: Source Verification
======================================

Batch URL re-verification at the end of the pipeline.

After Phase 5 completes, this phase re-fetches all URLs referenced
in the regulatory data used during analysis and verifies:
  1. URL is still accessible (any 2xx, after redirects)
  2. Content has changed since the previous check — only when a like-for-like
     comparison exists (see ``verify_url``); otherwise "not verified"
  3. Flags any broken or changed sources

No LLM involved — pure HTTP verification.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Optional

from src.analysis.state import (
    Phase,
    PhaseStatus,
    PhaseResult,
    PipelineState,
)


logger = logging.getLogger(__name__)

__all__ = [
    "run_source_check",
    "verify_url",
]


# Validators (ETag / Last-Modified / SHA-256 of the raw bytes) recorded by the
# previous check of each URL.  The regulatory store's ``content_hash`` is a
# hash of the CONVERTED MARKDOWN ("sha256:…"), not of the HTTP bytes, so it can
# never be compared with a fresh download — comparing them reported every
# source as "changed".  Change detection therefore compares a URL with its own
# previous check.
SOURCE_BASELINE_FILE = Path("data/source_check/url_baselines.json")

# Bodies are hashed up to this size: bounded memory and time per URL; the
# same cap is used on every check, so the hashes stay comparable.
MAX_CONTENT_BYTES = 2 * 1024 * 1024

# Many regulator sites answer HEAD with one of these although GET works.
_HEAD_RETRY_WITH_GET = frozenset({400, 403, 405, 406, 501})

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)

_BARE_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


# ============================================================
# URL verification
# ============================================================


def _compare_content(
    current: dict, baseline: Optional[dict], expected_hash: Optional[str]
) -> tuple[Optional[bool], str]:
    """(content_changed, basis) — None / "not_verified" without a like-for-like pair.

    Evidence of EQUALITY wins over evidence of difference: the same bytes with
    a different ETag (load-balanced servers hand out per-backend ETags, some
    append an encoding suffix) are not a change, and neither is an unchanged
    ETag on a page whose bytes carry a per-request token.  "Changed" is
    reported only when every validator both checks have in common differs.

    Two cases are NOT decided (None, "not_verified"): differing hashes with
    no ETag pair but an EQUAL Last-Modified on both sides (the evidence
    contradicts itself), and two downloads cut at the size cap whose prefixes
    are equal when no equal ETag / Last-Modified pair backs it up (only the
    first part was compared).  With such a pair the answer is
    (False, "etag") / (False, "last_modified").
    """
    prev = baseline if isinstance(baseline, dict) else {}
    cur_hash = current.get("current_hash")
    etag_pair = bool(prev.get("etag") and current.get("etag"))
    lm_pair = bool(prev.get("last_modified") and current.get("last_modified"))
    same_cut = bool(prev.get("truncated")) == bool(current.get("truncated")) and (
        not current.get("truncated") or prev.get("bytes_read") == current.get("bytes_read")
    )
    hash_pair = bool(cur_hash and prev.get("sha256") and same_cut)

    if hash_pair and prev["sha256"] == cur_hash:
        if not current.get("truncated"):
            return False, "sha256"
        # Equal PREFIXES of two over-long bodies prove nothing about the rest.
        if etag_pair and prev["etag"] == current["etag"]:
            return False, "etag"
        if lm_pair and prev["last_modified"] == current["last_modified"]:
            return False, "last_modified"
        return None, "not_verified"
    if etag_pair and prev["etag"] == current["etag"]:
        return False, "etag"
    if hash_pair and not etag_pair and lm_pair and prev["last_modified"] == current["last_modified"]:
        return None, "not_verified"
    if hash_pair:
        return True, "sha256"
    if etag_pair:
        return True, "etag"
    if cur_hash and expected_hash and not current.get("truncated"):
        return expected_hash.lower() != cur_hash, "sha256"
    if lm_pair:
        return prev["last_modified"] != current["last_modified"], "last_modified"
    return None, "not_verified"


def verify_url(
    url: str,
    expected_hash: Optional[str] = None,
    timeout: int = 15,
    *,
    baseline: Optional[dict] = None,
    verify_content: Optional[bool] = None,
    max_bytes: int = MAX_CONTENT_BYTES,
) -> dict:
    """Verify a single URL is accessible and whether its content changed.

    ``content_changed`` is three-valued: True / False only when a
    like-for-like comparison exists (``content_check`` names it: "etag",
    "sha256" or "last_modified"), otherwise None = not verified.

    Args:
        url: URL to verify
        expected_hash: bare SHA-256 hex of the raw response bytes from an
            earlier check (the ``current_hash`` this returns).  A
            "sha256:"-prefixed store hash of converted markdown is a different
            thing and is ignored.
        timeout: HTTP request timeout in seconds (per request)
        baseline: validators recorded by an earlier check of this URL
            ({"etag", "last_modified", "sha256", "bytes_read", "truncated"}).
        verify_content: fetch the body to compare it; default: when there is
            something to compare with.
        max_bytes: read at most this many bytes of the body.

    Returns:
        dict with verification results
    """
    import urllib.request
    import urllib.error
    from src.utils.url_guard import (
        UrlNotAllowedError,
        build_guarded_opener,
        check_http_url_syntax,
    )

    result = {
        "url": url,
        "accessible": False,
        "status_code": None,
        "content_changed": None,
        "content_check": "not_verified",
        "error": None,
        "checked_at": time.time(),
    }

    comparable_hash = (
        expected_hash
        if isinstance(expected_hash, str) and _BARE_SHA256_RE.match(expected_hash)
        else None
    )
    want_body = (
        bool(verify_content)
        if verify_content is not None
        else bool(comparable_hash or baseline)
    )

    # URLs come from crawled / uploaded text: only http(s) to public addresses,
    # every connection (redirect hops included) vetted at connect time.
    opener = build_guarded_opener()

    def _open(method: str):
        req = urllib.request.Request(
            url, headers={"User-Agent": _USER_AGENT}, method=method
        )
        return opener.open(req, timeout=timeout)

    try:
        ok_syntax, syntax_reason = check_http_url_syntax(url)
        if not ok_syntax:
            raise UrlNotAllowedError(syntax_reason)
        # A body is needed → one GET.  Otherwise HEAD (cheaper), retried
        # once with GET when the server rejects HEAD itself: those used to
        # be reported as broken sources.
        try:
            response = _open("GET" if want_body else "HEAD")
        except urllib.error.HTTPError as e:
            if want_body or e.code not in _HEAD_RETRY_WITH_GET:
                raise
            try:
                e.close()  # the rejected HEAD response holds a socket
            except Exception:
                pass
            response = _open("GET")

        with response as resp:
            status = getattr(resp, "status", None)
            if status is None:
                status = resp.getcode()
            result["status_code"] = status
            # Any 2xx is reachable (urlopen has already followed redirects).
            result["accessible"] = status is not None and 200 <= int(status) < 300
            if not result["accessible"]:
                result["error"] = f"HTTP {status}"
            try:
                final_url = resp.geturl()
            except Exception:
                final_url = None
            if final_url and final_url != url:
                result["final_url"] = final_url
            headers = getattr(resp, "headers", None)
            if headers is not None:
                result["etag"] = headers.get("ETag") or None
                result["last_modified"] = headers.get("Last-Modified") or None

            if result["accessible"] and want_body:
                try:
                    body = resp.read(max_bytes + 1)
                    truncated = len(body) > max_bytes
                    body = body[:max_bytes]
                    result["current_hash"] = hashlib.sha256(body).hexdigest()
                    result["bytes_read"] = len(body)
                    result["truncated"] = truncated
                except Exception as read_err:
                    # Reachable, but the content could not be read: unverified.
                    result["content_error"] = str(read_err)[:200]

        if result["accessible"]:
            changed, basis = _compare_content(result, baseline, comparable_hash)
            result["content_changed"] = changed
            result["content_check"] = basis

    except UrlNotAllowedError as e:
        # Refused before / while connecting: nothing was fetched.
        result["accessible"] = False
        result["status_code"] = None
        result["blocked"] = True
        result["error"] = f"blocked: {e.reason}"

    except urllib.error.HTTPError as e:
        result["status_code"] = e.code
        result["accessible"] = False
        result["error"] = f"HTTP {e.code}: {e.reason}"

    except urllib.error.URLError as e:
        result["accessible"] = False
        result["error"] = f"URL Error: {str(e.reason)}"

    except Exception as e:
        result["accessible"] = False
        result["error"] = str(e)

    return result


def _collect_urls_from_pipeline(state: PipelineState) -> list[dict]:
    """Collect all unique URLs referenced in the pipeline's regulatory data.

    Returns:
        List of {url, doc_id, content_hash} dicts
    """
    try:
        from src.storage.regulatory_markdown_storage import (
            get_regulatory_markdown_store,
        )

        store = get_regulatory_markdown_store()
        all_docs = store.list_documents(status="active")

        # Collect unique URLs with their metadata
        seen_urls: set[str] = set()
        url_entries: list[dict] = []

        for doc in all_docs:
            url = doc.get("url", "")
            if url and url.startswith("http") and url not in seen_urls:
                seen_urls.add(url)
                url_entries.append(
                    {
                        "url": url,
                        "doc_id": doc.get("doc_id", ""),
                        "content_hash": doc.get("content_hash", ""),
                        "region": doc.get("region", ""),
                        "agency": doc.get("agency", ""),
                    }
                )

        return url_entries

    except Exception:
        return []


def _load_baselines() -> dict:
    """url → validators recorded by the previous check ({} when none / unreadable)."""
    try:
        data = json.loads(SOURCE_BASELINE_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        logger.warning("Source-check baselines unreadable (%s): starting afresh", exc)
        return {}
    urls = data.get("urls") if isinstance(data, dict) else None
    return urls if isinstance(urls, dict) else {}


def _save_baselines(baselines: dict) -> None:
    from src.utils.safe_io import atomic_write_json

    try:
        SOURCE_BASELINE_FILE.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(SOURCE_BASELINE_FILE, {"version": 1, "urls": baselines})
    except Exception as exc:
        # Losing the baselines only means the next check cannot compare.
        logger.warning("Could not save source-check baselines: %s", exc)


_BASELINE_LOCK = threading.Lock()


def _merge_save_baselines(updated: dict) -> None:
    """Re-load the file and merge in only the URLs this run checked, under a
    lock: two concurrent runs would otherwise overwrite each other's
    baselines (in-process only; no cross-process locking)."""
    if not updated:
        return
    with _BASELINE_LOCK:
        current = _load_baselines()
        current.update(updated)
        _save_baselines(current)


def _baseline_from(verification: dict, previous: Optional[dict] = None) -> Optional[dict]:
    """The validators of a successful check, to compare against next time.

    When the body could not be read this time (no hash) the hash fields of the
    ``previous`` record are kept: replacing a record that held a sha256 with an
    ETag-only one would throw away the only like-for-like comparison.
    """
    record = {
        "etag": verification.get("etag"),
        "last_modified": verification.get("last_modified"),
        "sha256": verification.get("current_hash"),
        "bytes_read": verification.get("bytes_read"),
        "truncated": verification.get("truncated"),
        "checked_at": verification.get("checked_at"),
    }
    if not record["sha256"] and isinstance(previous, dict) and previous.get("sha256"):
        record["sha256"] = previous.get("sha256")
        record["bytes_read"] = previous.get("bytes_read")
        record["truncated"] = previous.get("truncated")
    if not (record["etag"] or record["last_modified"] or record["sha256"]):
        return None
    return record


# ============================================================
# Phase execution
# ============================================================


from src.chainlit_app.lang_config import lang_key as _lang_key  # noqa: E402


def run_source_check(
    state: PipelineState,
    max_urls: int = 500,
    timeout_per_url: int = 15,
    skip_content_verify: bool = False,
    lang: str = "zh-TW",
) -> PhaseResult:
    """Execute Phase 6 source verification — batch URL re-check.

    Runs after all other phases complete. Verifies that the crawled
    regulatory data sources are still accessible.

    Args:
        state: Pipeline state
        max_urls: Maximum number of URLs to verify (to avoid excessive requests)
        timeout_per_url: HTTP timeout per URL in seconds
        skip_content_verify: If True, only check accessibility (HEAD), skip content hash
        lang: UI language code (e.g., 'zh-TW', 'en', 'ja')

    Returns:
        PhaseResult with verification summary.  ``content_changed`` counts
        only VERIFIED changes; ``content_not_verified`` counts reachable URLs
        with nothing like-for-like to compare (e.g. the first check of a URL).
    """
    lk = _lang_key(lang)
    _no_urls_msg = {
        "zh": "No regulatory URLs found to verify",
        "en": "No regulatory URLs found to verify",
        "ja": "検証対象の規制URLが見つかりませんでした",
    }[lk]

    phase_result = PhaseResult(
        phase=Phase.SOURCE_CHECK.value,
        started_at=time.time(),
    )

    try:
        # Collect URLs
        url_entries = _collect_urls_from_pipeline(state)

        if not url_entries:
            phase_result.status = PhaseStatus.SKIPPED.value
            phase_result.output = {"reason": _no_urls_msg}
            phase_result.completed_at = time.time()
            return phase_result

        # Limit to max_urls
        if len(url_entries) > max_urls:
            url_entries = url_entries[:max_urls]

        # Verify each URL.  The store's content_hash (hash of the converted
        # markdown) is deliberately NOT passed: it is not comparable with the
        # downloaded bytes and made every source count as "changed".
        baselines = _load_baselines() if not skip_content_verify else {}
        updated_baselines: dict = {}  # only the URLs this run checked
        results: list[dict] = []
        accessible_count = 0
        broken_count = 0
        changed_count = 0
        unchanged_count = 0
        not_verified_count = 0

        for entry in url_entries:
            verification = verify_url(
                url=entry["url"],
                timeout=timeout_per_url,
                baseline=baselines.get(entry["url"]),
                verify_content=not skip_content_verify,
            )
            verification["doc_id"] = entry.get("doc_id", "")
            verification["region"] = entry.get("region", "")
            verification["agency"] = entry.get("agency", "")
            results.append(verification)

            if verification["accessible"]:
                accessible_count += 1
                changed = verification.get("content_changed")
                if changed is True:
                    changed_count += 1
                elif changed is False:
                    unchanged_count += 1
                else:
                    not_verified_count += 1
                if not skip_content_verify:
                    new_baseline = _baseline_from(
                        verification, baselines.get(entry["url"])
                    )
                    if new_baseline is not None:
                        updated_baselines[entry["url"]] = new_baseline
            else:
                broken_count += 1

        if not skip_content_verify:
            _merge_save_baselines(updated_baselines)

        # Build summary
        summary = {
            "total_urls": len(results),
            "accessible": accessible_count,
            "broken": broken_count,
            "content_changed": changed_count,
            "content_unchanged": unchanged_count,
            "content_not_verified": not_verified_count,
            "verification_results": results,
        }

        # Store summary in pipeline state
        state.source_check_summary = summary

        phase_result.status = PhaseStatus.COMPLETED.value
        phase_result.output = summary

    except Exception as e:
        phase_result.status = PhaseStatus.FAILED.value
        phase_result.error = str(e)

    phase_result.completed_at = time.time()
    return phase_result
