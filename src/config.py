"""
AI-QMS Phase 1 Document Control - 配置檔
LLM 與系統配置
"""
import os
from typing import Literal

# ============================================================
# LLM Provider 設定
# ============================================================

LLM_PROVIDER: Literal["openai", "ollama", "lmstudio"] = os.getenv("LLM_PROVIDER", "ollama")

# OpenAI 設定
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")

# Ollama 設定 (本地 LLM)
OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")

# LM Studio 設定
LMSTUDIO_BASE_URL = os.getenv("LMSTUDIO_BASE_URL", "http://localhost:1234/v1")


# ============================================================
# 資料庫配置
# ============================================================

# ChromaDB (本地向量資料庫)
CHROMA_PERSIST_DIR = os.getenv("CHROMA_PERSIST_DIR", "./data/chroma_db")

# Weaviate (生產向量資料庫)
WEAVIATE_URL = os.getenv("WEAVIATE_URL", "http://localhost:8080")

# PostgreSQL
POSTGRES_URL = os.getenv("POSTGRES_URL", "")


# ============================================================
# 檔案上傳配置
# ============================================================

UPLOAD_FOLDER = os.getenv("UPLOAD_FOLDER", "./uploads")

# Single source of truth for allowed upload extensions (no leading dot —
# consumed by legacy src/app.py's `allowed_file()`). Mirrors what the OCR
# pipeline can actually process (see src/ocr/vision_ocr.SUPPORTED_EXTENSIONS).
# src/chainlit_app/handlers/common.py derives its dotted-extension set from
# this list — update this list only, do not maintain a separate one there.
ALLOWED_EXTENSIONS = {
    "pdf",
    "png",
    "jpg",
    "jpeg",
    "gif",
    "webp",
    "tiff",
    "tif",
    "bmp",
    "docx",
    "doc",
    "xlsx",
    "xls",
    "pptx",
    "ppt",
    "txt",
    "md",
    "csv",
    "rtf",
}
MAX_CONTENT_LENGTH = 100 * 1024 * 1024  # 100 MB


# ============================================================
# 硬體配置 (RTX 5060 Ti 16GB + 32GB RAM)
# ============================================================

HARDWARE_CONFIG = {
    "gpu": "RTX 5060 Ti",
    "vram": "16GB",
    "ram": "32GB",
    "estimated_ocr_speed": "3-5 pages/min",  # olmocr 預估
    "max_concurrent_uploads": 5,
}


# ============================================================
# Phase 2A Deployment Mode
# ============================================================

DEPLOYMENT_MODE: Literal["standalone", "server"] = os.getenv("QMS_MODE", "standalone")
"""
standalone: Single-machine mode (default) — auto-login, asyncio task management
server:     Multi-user server mode — password auth, Celery task queue
"""

# Permission matrix (Server mode)
PERMISSIONS: dict[str, list[str]] = {
    "admin":   ["upload", "delete", "create_capa", "close_capa", "manage_users", "view_all_audits", "export"],
    "auditor": ["upload",           "create_capa", "close_capa",                 "view_all_audits", "export"],
    "editor":  ["upload",                                                                             "export"],
    "viewer":  [],
}


# ============================================================
# Phase 2A SQLite Database
# ============================================================

SQLITE_DB_PATH = os.getenv("SQLITE_DB_PATH", "./data/qms.db")


# ============================================================
# 稽核紀錄鏈簽章金鑰 (21 CFR Part 11 防竄改)
# ============================================================

# HMAC-SHA256 簽章金鑰。生產環境務必以環境變數提供，切勿寫入版控檔案。
# 未設定時，系統會在 AUDIT_LOG_KEY_FILE 自動產生隨機金鑰（僅適用於單機測試）。
AUDIT_LOG_HMAC_KEY = os.getenv("AUDIT_LOG_HMAC_KEY", "")

# 自動產生金鑰的存放位置（預設 data/，已列入 .gitignore，且與被保護的
# audit_log.json 分開存放）
AUDIT_LOG_KEY_FILE = os.getenv("AUDIT_LOG_KEY_FILE", "./data/.audit_key")

# ============================================================
# 登入驗證開關（2026-09-04：自動判斷 — 尚未建立帳號前預設開放使用）
# ============================================================
#
# 判斷順序：
#   1. 環境變數 QMS_AUTH_ENABLED 明確設為 true/false 時，一律以它為準
#      （強制開啟或強制關閉，忽略帳號庫狀態）。
#   2. 未設定環境變數時，改為自動判斷：帳號庫（data/auth/users.json）裡
#      「目前有沒有至少一個帳號」——沒有帳號就代表沒人能登入，此時保持開放
#      使用（不顯示登入頁面）；一旦用 scripts/create_qms_user.py 建立了第一
#      個帳號，*下次啟動*就會自動要求登入，不需要手動改設定或設環境變數。
#
# 注意：Chainlit 是否顯示登入頁面，是應用程式啟動當下就決定好、不會在執行
# 期間動態切換的——也就是說「建立帳號後自動上鎖」指的是「下一次重新啟動」，
# 不是同一個執行中的程序會立刻變成需要登入。
#
# src/chainlit_app/app.py 的 password_auth_callback、src/analysis/
# report_api.py 的 _resolve_authenticated_user 都會讀這個值：關閉時報告頁面
# 的寫入端點（override／add_note／restore／evidence 相關／rerun／pause／
# resume）會以固定的 "anonymous" 身分寫入稽核紀錄，功能照常可用，只是無法
# 歸屬到真實驗證過的身分。


def _auth_effectively_enabled() -> bool:
    _forced = os.getenv("QMS_AUTH_ENABLED", "").strip().lower()
    if _forced in ("true", "1", "yes"):
        return True
    if _forced in ("false", "0", "no"):
        return False
    try:
        from src.utils.auth_store import AuthStoreCorruptError, load_users

        try:
            return bool(load_users())
        except AuthStoreCorruptError:
            # Fail closed: the accounts file exists but cannot be read. Turning
            # login OFF here would open the whole system, so keep it ON (nobody
            # can log in until the file is repaired).
            import logging as _logging

            _logging.getLogger(__name__).warning(
                "Accounts file exists but is unreadable or corrupt: login stays "
                "ENABLED and nobody can sign in. Restore the file from a backup "
                "or re-create users with scripts/create_qms_user.py. Set "
                "QMS_AUTH_ENABLED=false to override explicitly."
            )
            return True
    except Exception:
        # Unexpected error while checking the accounts: fail closed when the
        # accounts file exists (same rule as for a corrupt file), so an
        # unrelated error cannot switch login off.  No file = convenience mode.
        import logging as _logging

        try:
            from src.utils.auth_store import store_path

            exists = store_path().exists()
        except Exception:
            exists = False
        _logging.getLogger(__name__).warning(
            "Could not evaluate the accounts file (unexpected error); login is %s.",
            "kept ENABLED because the accounts file exists" if exists else "OFF (no accounts file)",
        )
        return exists


AUTH_ENABLED = _auth_effectively_enabled()


# ============================================================
# Phase 2A LightRAG
# ============================================================

LIGHTRAG_WORKING_DIR = os.getenv("LIGHTRAG_WORKING_DIR", "./data/lightrag")


# ============================================================
# Compliance-analysis pipeline tuning (2026-12 developer feedback)
# ============================================================


def _env_bool(name: str, default: bool) -> bool:
    """Read a boolean env var ("1/true/yes/on" → True, "0/false/no/off" → False)."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    """Read an integer env var; fall back to ``default`` on a bad value."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(minimum, int(raw.strip()))
    except ValueError:
        return default


# Phase 1 gap scan — how much of each document the model is shown.
# Was hard-coded to 15,000 characters, which silently cut off most long
# procedures.  Anything beyond the limit is still truncated, but the
# truncation is now recorded on the row instead of being silent.
GAP_SCAN_MAX_CONTENT_CHARS: int = _env_int("QMS_GAP_SCAN_MAX_CONTENT_CHARS", 60000, minimum=1000)

# Phase 1 gap scan — how many clauses share one model call.
# 1 = one clause per call (most accurate: asking every clause of a document in
# a single prompt was measured to miss elements that a per-clause call finds).
# 0 = legacy behaviour: all clauses of a document in one call.
GAP_SCAN_CLAUSES_PER_CALL: int = _env_int("QMS_GAP_SCAN_CLAUSES_PER_CALL", 1, minimum=0)

# Phase 1 gap scan — keyword pre-filter.  When True, clauses whose keywords do
# not match the document title are NOT sent to the model.  Off by default:
# every row is analysed.  Even when turned on, a pre-filtered row is reported
# as "not analysed / insufficient data", never as "non-compliance".
GAP_SCAN_KEYWORD_PREFILTER: bool = _env_bool("QMS_GAP_SCAN_KEYWORD_PREFILTER", False)

# Phase 5 cross-examination — write an agreed verdict back to the row.
# Off by default: the debate only RECORDS both sides' proposed verdict and
# flags the row for RA review; a human decides.  When True, the verdict is
# changed only if every guard passes (see verifier.apply_debate_writeback).
DEBATE_VERDICT_WRITEBACK: bool = _env_bool("QMS_DEBATE_VERDICT_WRITEBACK", False)

# Phase 5 cross-examination — look up related passages from OTHER documents in
# the vector store and hand them to both sides as cross-document context.
# Degrades to "no extra context" when the vector store is unavailable.
DEBATE_CROSS_DOC_RETRIEVAL: bool = _env_bool("QMS_DEBATE_CROSS_DOC_RETRIEVAL", True)
DEBATE_CROSS_DOC_TOP_K: int = _env_int("QMS_DEBATE_CROSS_DOC_TOP_K", 3, minimum=0)


# ============================================================
# Phase 2A Docling Settings（Tier 3 最後手段）
# ============================================================

import multiprocessing as _mp

DOCLING_ENABLED: bool = os.getenv("DOCLING_ENABLED", "true").lower() == "true"

# Half of CPU cores to avoid blocking the system
DOCLING_NUM_THREADS: int = int(
    os.getenv("DOCLING_NUM_THREADS", str(max(1, _mp.cpu_count() // 2)))
)

# "fast" = TableFormerMode.FAST (CPU optimized), "accurate" = TableFormerMode.ACCURATE
DOCLING_TABLE_MODE: str = os.getenv("DOCLING_TABLE_MODE", "fast")

# Documents smaller than this use MarkItDown (milliseconds); larger use Docling (high quality)
DOCLING_SIZE_THRESHOLD_BYTES: int = int(
    os.getenv("DOCLING_SIZE_THRESHOLD_BYTES", str(100 * 1024))  # Default 100KB
)


# ============================================================
# GPU / CPU 模式
# ============================================================

# 強制所有 ML 引擎使用 CPU（適用於：CUDA 不匹配、Blackwell 新 GPU、記憶體不足）
# 設定方式：python scripts/setup_models.py --cpu  → 自動寫入此值
FORCE_CPU: bool = os.getenv("FORCE_CPU", "false").lower() == "true"


# ============================================================
# OCR 引擎設定
# ============================================================

# EasyOCR（Tier 1）
EASYOCR_ENABLED: bool = os.getenv("EASYOCR_ENABLED", "true").lower() == "true"

# EasyOCR 語系分組（用於 setup_models.py 預下載）
# 注意：CJK 語言不能混合在同一個 Reader，各自與 English 配對
EASYOCR_LANGUAGE_GROUPS: list[list[str]] = [
    ["ch_tra", "en"],   # 繁體中文（台灣/香港）
    ["ch_sim", "en"],   # 簡體中文（中國/新加坡）
    ["ja", "en"],       # 日文
    ["ko", "en"],       # 韓文
    ["en", "de", "fr", "it", "es", "pt", "nl", "pl", "vi", "id", "ms", "cs", "tr"],  # 拉丁系
    ["ar", "en"],       # 阿拉伯文
    ["hi", "en"],       # 天城文（印地文）
    ["th", "en"],       # 泰文
    ["ru", "en"],       # 西里爾（俄文）
]

# 國家代碼 → EasyOCR 語系清單
# 調度引擎根據文件來源國選擇最適合的語系
COUNTRY_TO_EASYOCR_LANGS: dict[str, list[str]] = {
    # CJK
    "tw": ["ch_tra", "en"],
    "cn": ["ch_sim", "en"],
    "hk": ["ch_tra", "en"],
    "mo": ["ch_tra", "en"],
    "jp": ["ja", "en"],
    "kr": ["ko", "en"],
    "sg": ["ch_sim", "en"],
    # 特殊文字
    "in": ["hi", "en"],
    "sa": ["ar", "en"],
    "ae": ["ar", "en"],
    "eg": ["ar", "en"],
    "th": ["th", "en"],
    "ru": ["ru", "en"],
    # 拉丁系
    "us": ["en"],
    "gb": ["en"],
    "uk": ["en"],
    "au": ["en"],
    "ca": ["fr", "en"],
    "de": ["de", "en"],
    "fr": ["fr", "en"],
    "it": ["it", "en"],
    "es": ["es", "en"],
    "pt": ["pt", "en"],
    "br": ["pt", "en"],
    "nl": ["nl", "en"],
    "be": ["fr", "nl", "en"],
    "ch": ["de", "fr", "it", "en"],
    "at": ["de", "en"],
    "pl": ["pl", "en"],
    "cz": ["cs", "en"],
    "se": ["en"],
    "dk": ["en"],
    "no": ["en"],
    "tr": ["tr", "en"],
    "vn": ["vi", "en"],
    "id": ["id", "en"],
    "my": ["ms", "en"],
    "mx": ["es", "en"],
    "co": ["es", "en"],
}
