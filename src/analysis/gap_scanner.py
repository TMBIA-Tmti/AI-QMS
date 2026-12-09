"""
AI-QMS — Phase 1: Gap Scan
============================

LLM call #1 — For each DOCUMENT, ask the LLM to search for evidence
of the expected_evidence items of every clause the document is mapped to.

Per-document mode (primary): the document's clauses are split into batches of
``config.GAP_SCAN_CLAUSES_PER_CALL`` clauses (default 1 = one clause per call;
0 = all clauses in one call).  Asking every clause of a document in a single
prompt was measured to miss elements that a per-clause call finds.
Per-row mode (legacy): ONE LLM call per clause×doc pair, for single-row re-run.

The LLM is a SEARCH ASSISTANT only — it finds relevant paragraphs and
quotes them. It does NOT make compliance judgments.

Output: EvidenceItem list per row (found/not found, source quote, section).
Filler items created by code (clause never sent to the model, call failed,
reply unparseable, clause/item missing from the reply) carry
``analysis_status`` so they are never read as "the evidence is missing".
All LLM interactions are emitted via SSE for real-time HTML viewing.
"""

from __future__ import annotations

import json
import re as _re
import time
import unicodedata
from typing import Any, Optional, Callable

from src import config as _cfg
from src.analysis.clause_numbering import ISO_13485_2016_CLAUSES
from src.analysis.risk_matrix import EvidenceStatus
from src.analysis.state import (
    Phase,
    PhaseStatus,
    PhaseResult,
    EvidenceItem,
    RowState,
    PipelineState,
)


import logging

logger = logging.getLogger(__name__)

__all__ = [
    "run_gap_scan_row",
    "run_gap_scan_document",
    "build_gap_scan_prompt",
    "filter_relevant_clauses",
    "gap_scan_row_result",
]


# ============================================================
# Prompt construction (bilingual: zh / en / ja)
# ============================================================


def _lang_key(lang: str) -> str:
    """Normalize a UI language code to a prompt dict key (zh / en / ja).

    Falls back to 'en' for anything other than zh/ja.
    """
    if not lang:
        return "zh"
    if lang.startswith("zh"):
        return "zh"
    if lang.startswith("ja"):
        return "ja"
    if lang.startswith("en"):
        return "en"
    return "en"


# Appended to every gap-scan system prompt.  "Not applicable" must come from an
# explicit exclusion statement in the document — never from missing evidence —
# and the quote is checked against the document text in code
# (``_parse_applicability``) before it can affect a verdict.
_APPLICABILITY_RULES: dict[str, str] = {
    "zh": """
9. 條款適用性：只有當文件本身明文聲明此條款／要求被排除或不適用時（例如品質手冊中的排除聲明），才可在該條款的結果中加入 "applicability": {"applicable": false, "reason": "…", "quote": "…"}，並將該聲明句子從文件中一字不差地複製到 quote。絕不可因為找不到證據、文件主題不同或文件未提及此條款而標示不適用——這些情況一律以 found=false 回報。其他情況請省略 applicability。""",
    "en": """
9. Clause applicability: mark a clause as not applicable ONLY when the document itself explicitly states that the clause/requirement is excluded or does not apply (e.g. an exclusion statement in a quality manual). Only then add "applicability": {"applicable": false, "reason": "...", "quote": "..."} to that clause's result and copy that statement from the document verbatim into quote. Never mark a clause not applicable because evidence is missing, because the document covers another topic, or because the document does not mention the clause — report those cases with found=false. Otherwise omit applicability.""",
    "ja": """
9. 条項の適用性：文書自体がその条項／要求事項を除外する、または適用しないと明記している場合（例：品質マニュアルの除外記述）に限り、その条項の結果に "applicability": {"applicable": false, "reason": "…", "quote": "…"} を追加し、その記述を文書から一字一句そのまま quote にコピーすること。証拠が見つからない、文書の主題が異なる、文書がその条項に言及していない、という理由で適用外としてはならない——これらは found=false で報告すること。それ以外の場合は applicability を省略すること。""",
}

_SYSTEM_PROMPTS: dict[str, str] = {
    "zh": """你是 ISO 13485:2016 稽核支援文件搜尋助手，專精於依照客觀證據原則（Objective Evidence）在品質文件中定位合規依據。

嚴格規則：
1. 你只負責「搜尋」和「精確引用」，不做合規性判斷。
2. 找到相關段落時，必須精確引用原文（quote），標明出處章節標題與段落位置。
3. 找不到時，明確標示 found=false，絕不編造、推測或補充未出現於文件的內容。
4. 區分三種結果（根據 ISO 13485 稽核實務）：
   - 充分 (found=true, is_inadequate=false)：文件明確描述「如何執行」而非僅「提及」該要求，包含程序、責任人及可量測標準。
   - 不充分 (found=true, is_inadequate=true)：文件提到此要求但缺乏具體程序、責任人、頻率或可量測標準。
   - 缺失 (found=false)：文件中完全找不到相關內容。
5. 記錄／表單類證據的判定（適用於表單、紀錄、檢查表、簽核單等 Level 4 文件；判定標準與 SOP／WI 等程序類文件不同）：
   - found=true 必須以文件中確實存在「實際填寫值」為前提——具體日期、量測數值、人員姓名、簽名、印章、已勾選的方框等真實記錄內容。
   - 僅有空白欄位名稱、表格欄標題或未填寫的格線，不足以構成證據，不得據此判定 found=true。
   - 若文件僅為未填寫的空白表單範本，應標示 found=false；或標示 found=true, is_inadequate=true，並在 reasoning 中明確寫出「表單似未填寫，未發現實際記錄值」。
   - reasoning 必須明確說明：你看到的是實際填寫值，還是僅有表單結構（欄位名稱／欄標題）。
6. 語言符合性 ≠ 法規正確性：文件使用相似術語不等於實質涵蓋法規要求，需確認實質程序內容。
7. 如發現文件版本日期或引用標準已過期（如引用 ISO 13485:2003 而非 2016 版），標示 is_outdated=true。
8. 回答必須使用指定的 JSON 格式。""" + _APPLICABILITY_RULES["zh"],
    "en": """You are an ISO 13485:2016 audit evidence search assistant, specializing in locating compliance evidence within quality documents based on the Objective Evidence principle.

Strict rules:
1. Your role is to "search" and "quote precisely" — do not make final compliance judgments.
2. When you find a relevant passage, you must quote the original text verbatim and label its section title and location.
3. When not found, clearly mark found=false; never fabricate, speculate, or add content that does not appear in the document.
4. Distinguish three outcomes (per ISO 13485 audit practice):
   - Adequate (found=true, is_inadequate=false): the document explicitly describes "how to execute" the requirement (not just "mentions" it), including procedures, responsible roles, and measurable criteria.
   - Inadequate (found=true, is_inadequate=true): the document mentions the requirement but lacks specific procedures, responsible roles, frequency, or measurable criteria.
   - Missing (found=false): no relevant content can be located in the document.
5. Records/forms evidence rule (applies to forms, records, checklists, sign-off sheets and other Level 4 documents; the criteria differ from procedural documents such as SOPs/WIs):
   - found=true requires that the document actually contains FILLED-IN VALUES — concrete dates, measurements, personnel names, signatures, stamps, ticked checkboxes, or other real recorded data.
   - The mere existence of blank field labels, table column headers, or empty ruled rows is NOT evidence and must not be reported as found=true.
   - If the document is a blank/unfilled template with no recorded values, mark found=false; or mark found=true, is_inadequate=true and state explicitly in reasoning: "template appears unfilled — no recorded values found".
   - reasoning must state explicitly whether you saw actual filled-in values or only template structure (field labels / column headers).
6. Linguistic similarity is NOT regulatory correctness: using similar terminology does not mean the regulatory requirement is substantively covered — confirm actual procedural content.
7. If the document version or referenced standard is outdated (e.g. referencing ISO 13485:2003 instead of 2016), mark is_outdated=true.
8. Respond strictly in the specified JSON format.""" + _APPLICABILITY_RULES["en"],
    "ja": """あなたは ISO 13485:2016 監査支援文書検索アシスタントです。客観的証拠（Objective Evidence）の原則に基づき、品質文書の中から適合性の根拠を特定することに特化しています。

厳格なルール：
1. あなたの役割は「検索」と「正確な引用」であり、最終的な適合性判定は行わないこと。
2. 関連する記述を見つけた場合、原文を逐語引用し、出典の章節タイトルと段落位置を明示すること。
3. 見つからない場合は found=false と明示し、文書に存在しない内容を捏造・推測・補足してはならない。
4. ISO 13485 の監査実務に従い、以下の 3 種類を区別すること：
   - 十分 (found=true, is_inadequate=false)：文書が要件の「実施方法」を明確に記述し、手順、責任者、測定可能な基準を含む。
   - 不十分 (found=true, is_inadequate=true)：文書が要件に言及しているものの、具体的な手順、責任者、頻度、測定可能な基準を欠いている。
   - 欠落 (found=false)：関連する内容が文書に一切存在しない。
5. 記録・帳票類の証拠に関する判定（帳票、記録、チェックリスト、承認書などの Level 4 文書に適用。SOP／WI などの手順書とは判定基準が異なる）：
   - found=true とするには、文書に「実際に記入された値」が存在することが前提である——具体的な日付、測定値、担当者氏名、署名、押印、チェック済みのチェックボックスなど、実際に記録されたデータ。
   - 空欄の項目名、表の列見出し、未記入の罫線のみでは証拠とならず、これらを根拠に found=true としてはならない。
   - 文書が未記入の空白帳票テンプレートに過ぎない場合は found=false とすること。あるいは found=true, is_inadequate=true とし、reasoning に「帳票が未記入と見られ、実際の記録値が確認できない」と明記すること。
   - reasoning には、実際に記入された値を確認したのか、それとも帳票の構造（項目名・列見出し）のみであったのかを明示すること。
6. 言語的類似性 ≠ 法規制上の正しさ：類似用語の使用は、規制要件を実質的にカバーしていることを意味しない。実質的な手順内容を確認すること。
7. 文書のバージョンまたは引用規格が陳腐化している場合（例：ISO 13485:2016 ではなく 2003 を引用）、is_outdated=true とマークすること。
8. 回答は必ず指定の JSON 形式で行うこと。""" + _APPLICABILITY_RULES["ja"],
}

_USER_PROMPT_TEMPLATES: dict[str, str] = {
    "zh": """## 搜尋任務

**法規條款**: {clause_id} — {clause_title}
**稽核問題**: {audit_question}

**待搜尋的證據項目** (共 {evidence_count} 項):
{evidence_list}

## 公司文件內容

**文件編號**: {doc_id}
**文件標題**: {doc_title}

{doc_content}

## 回答格式

請以 JSON 格式回答，每個證據項目一個物件：

```json
{{
  "evidence_results": [
    {{
      "evidence_name": "證據項目名稱（與上方列表完全一致）",
      "found": true/false,
      "source_section": "找到的段落所在章節標題",
      "source_quote": "精確引用原文（最多200字）",
      "relevance_score": 0.0-1.0,
      "is_inadequate": true/false,
      "is_outdated": true/false,
      "reasoning": "簡述為何判定找到/未找到"
    }}
  ]
}}
```

（選填）僅當文件明文聲明此條款被排除／不適用時，才在最外層 JSON 物件加入：
`"applicability": {{"applicable": false, "reason": "排除理由", "quote": "文件中排除聲明的原文（逐字複製）"}}`。
找不到證據不是「不適用」的理由。""",
    "en": """## Search Task

**Regulatory Clause**: {clause_id} — {clause_title}
**Audit Question**: {audit_question}

**Evidence items to search for** (total: {evidence_count}):
{evidence_list}

## Company Document Content

**Document ID**: {doc_id}
**Document Title**: {doc_title}

{doc_content}

## Response Format

Respond in JSON, one object per evidence item:

```json
{{
  "evidence_results": [
    {{
      "evidence_name": "Evidence item name (must match the list above exactly)",
      "found": true/false,
      "source_section": "Section title where the passage is located",
      "source_quote": "Verbatim quotation from the document (max 200 characters)",
      "relevance_score": 0.0-1.0,
      "is_inadequate": true/false,
      "is_outdated": true/false,
      "reasoning": "Brief explanation of why it was judged as found / not found"
    }}
  ]
}}
```

(Optional) Only if the document explicitly states that this clause is excluded / does not apply, add to the top-level JSON object:
`"applicability": {{"applicable": false, "reason": "why it is excluded", "quote": "the exclusion statement copied verbatim from the document"}}`.
Missing evidence is never a reason for "not applicable".""",
    "ja": """## 検索タスク

**規制条項**: {clause_id} — {clause_title}
**監査質問**: {audit_question}

**検索対象の証拠項目**（合計 {evidence_count} 件）：
{evidence_list}

## 会社文書の内容

**文書番号**: {doc_id}
**文書タイトル**: {doc_title}

{doc_content}

## 回答形式

各証拠項目につき 1 オブジェクトを JSON 形式で回答してください：

```json
{{
  "evidence_results": [
    {{
      "evidence_name": "証拠項目名（上記リストと完全一致）",
      "found": true/false,
      "source_section": "該当箇所の章節タイトル",
      "source_quote": "原文からの逐語引用（最大200文字）",
      "relevance_score": 0.0-1.0,
      "is_inadequate": true/false,
      "is_outdated": true/false,
      "reasoning": "見つかった / 見つからないと判断した理由の簡潔な説明"
    }}
  ]
}}
```

（任意）文書がこの条項を除外する／適用しないと明記している場合に限り、最上位の JSON オブジェクトに次を追加してください：
`"applicability": {{"applicable": false, "reason": "除外の理由", "quote": "文書中の除外記述の原文（一字一句そのままコピー）"}}`。
証拠が見つからないことは「適用外」の理由になりません。""",
}

# Back-compat aliases (some callers may still reference these names)
_SYSTEM_PROMPT = _SYSTEM_PROMPTS["zh"]
_USER_PROMPT_TEMPLATE = _USER_PROMPT_TEMPLATES["zh"]


def _select_row_content(
    doc_content: str,
    candidate_sections: Optional[list[dict]],
    max_content_chars: int,
    lk: str,
) -> str:
    """Document text shown to the model for one row (at most ~max_content_chars).

    A document that fits is sent whole.  A longer one is cut down to the
    Phase 0.5 candidate sections first, then the document head.  Deterministic,
    so the caller can rebuild exactly the text that was sent (needed to verify
    an applicability quote).
    """
    if not (candidate_sections and len(doc_content) > max_content_chars):
        return doc_content[:max_content_chars]

    _unknown_section = {"zh": "未知章節", "en": "Unknown Section", "ja": "不明な章節"}[lk]
    _other_content = {
        "zh": "其他文件內容",
        "en": "Other Document Content",
        "ja": "その他の文書内容",
    }[lk]

    # Use start_pos + text_length to extract full section text (not just the
    # 200-char text_preview stored in state), staying within the total budget.
    # Phase 0.5 keeps at most 5 candidate sections; each gets an equal share of
    # the limit (at least 3,000 chars, the old fixed cap) so one long section
    # can't crowd out the others.
    per_section_share = max(3000, max_content_chars // 5)
    prioritized_parts = []
    remaining_budget = max_content_chars

    for cs in candidate_sections:
        if remaining_budget <= 0:
            break
        start = cs.get("start_pos", -1)
        length = cs.get("text_length", 0)
        if start >= 0 and length > 0:
            full_text = doc_content[start : start + length]
        else:
            full_text = cs.get("text_preview", "")
        chunk = full_text[: min(remaining_budget, per_section_share)]
        if chunk:
            prioritized_parts.append(f"### {cs.get('heading', _unknown_section)}\n{chunk}")
            remaining_budget -= len(chunk)

    # Fill remaining budget with document head if there is room
    if remaining_budget > 500:
        prioritized_parts.append(f"\n### {_other_content}\n{doc_content[:remaining_budget]}")

    return "\n\n".join(prioritized_parts)


def build_gap_scan_prompt(
    row: RowState,
    doc_content: str,
    candidate_sections: Optional[list[dict]] = None,
    max_content_chars: Optional[int] = None,
    lang: str = "zh-TW",
) -> list[dict]:
    """Build the LLM prompt for gap scanning a single row.

    If candidate_sections from Phase 0.5 exist, prioritize those sections
    in the document content to stay within token limits.

    Args:
        row: The row being scanned
        doc_content: Full document content
        candidate_sections: From Phase 0.5 reference mapping
        max_content_chars: Maximum chars of doc content to include
            (default: ``config.GAP_SCAN_MAX_CONTENT_CHARS``)

    Returns:
        List of message dicts for LLM completion
    """
    if max_content_chars is None:
        max_content_chars = _cfg.GAP_SCAN_MAX_CONTENT_CHARS

    # Build evidence list
    evidence_lines = []
    for i, ev in enumerate(row.expected_evidence, 1):
        evidence_lines.append(f"{i}. {ev}")
    evidence_list = "\n".join(evidence_lines)

    lk = _lang_key(lang)
    final_content = _select_row_content(doc_content, candidate_sections, max_content_chars, lk)

    user_prompt = _USER_PROMPT_TEMPLATES[lk].format(
        clause_id=row.clause_id,
        clause_title=row.clause_title,
        audit_question=row.audit_question,
        evidence_count=len(row.expected_evidence),
        evidence_list=evidence_list,
        doc_id=row.doc_id,
        doc_title=row.doc_title,
        doc_content=final_content,
    )

    return [
        {"role": "system", "content": _SYSTEM_PROMPTS[lk]},
        {"role": "user", "content": user_prompt},
    ]


_PARSE_ERROR_MSGS = {
    "parse_failed": {
        "zh": "LLM 回應格式錯誤，無法解析",
        "en": "LLM response format error; could not be parsed",
        "ja": "LLM 応答の形式が不正で解析できません",
    },
    "item_missing": {
        "zh": "LLM 回應中未包含此項目",
        "en": "LLM response did not include this item",
        "ja": "LLM の応答にこの項目が含まれていません",
    },
    "clause_missing": {
        "zh": "LLM 回應中未包含此條款的結果",
        "en": "LLM response did not include results for this clause",
        "ja": "LLM の応答にこの条項の結果が含まれていません",
    },
    # Pre-filtered rows were never shown to the model: the wording must not
    # read as "not found" (the former "document scope does not cover this
    # clause" text did, and the rule engine then reported the row as
    # non-compliance).
    "not_analyzed_prefilter": {
        "zh": "未分析：關鍵字預篩選判定此條款不在本文件範疇內，因此未送交模型分析（不代表「未找到」證據）",
        "en": "Not analysed: the keyword pre-filter judged this clause to be outside the document's scope, "
        "so it was never sent to the model (this does not mean the evidence was not found)",
        "ja": "未分析：キーワード事前フィルタがこの条項を文書の範囲外と判断したため、モデルに送られていません"
        "（証拠が「見つからない」という意味ではありません）",
    },
    "llm_call_failed": {
        "zh": "分析失敗：LLM 呼叫失敗，此項目未經模型判斷",
        "en": "Analysis failed: the LLM call failed, so this item was not judged by the model",
        "ja": "分析失敗：LLM 呼び出しに失敗したため、この項目はモデルによって判定されていません",
    },
    "budget_exhausted": {
        "zh": "分析失敗：LLM 預算已用盡，此條款尚未送交模型分析",
        "en": "Analysis failed: the LLM budget was exhausted before this clause could be sent to the model",
        "ja": "分析失敗：この条項をモデルに送る前に LLM 予算を使い切りました",
    },
}

# ============================================================
# Shared parsing helpers
# ============================================================


def _load_json_block(text: str) -> Any:
    """Parse the JSON payload of a model reply (bare or inside a ``` fence).

    Raises ``ValueError`` (``json.JSONDecodeError`` is a subclass) when the
    reply holds no valid JSON.
    """
    json_str = (text or "").strip()
    if "```json" in json_str:
        start = json_str.index("```json") + 7
        end = json_str.index("```", start) if "```" in json_str[start:] else len(json_str)
        json_str = json_str[start:end].strip()
    elif "```" in json_str:
        start = json_str.index("```") + 3
        end = json_str.index("```", start) if "```" in json_str[start:] else len(json_str)
        json_str = json_str[start:end].strip()
    return json.loads(json_str)


def _filler_items(
    expected_evidence: list[str],
    status: str,
    reason: str,
    relevance_score: Optional[float] = None,
) -> list[EvidenceItem]:
    """Code-made evidence items for elements the model never judged."""
    return [
        EvidenceItem(
            evidence_name=ev,
            found=False,
            relevance_score=relevance_score,
            llm_reasoning=reason,
            analysis_status=status,
        )
        for ev in expected_evidence
    ]


_TRUE_STRINGS = frozenset({"true", "yes", "y", "1", "是", "有", "はい"})


def _as_bool(value: Any) -> bool:
    """Read a model's yes/no field.  ``bool("false")`` is True, so a model that
    quotes its booleans would otherwise record every element as "found".

    bool → itself; number → ``bool(number)``; string → True only for an
    explicit yes ("true", "yes", "1", "是", …, case/width-insensitive,
    trailing punctuation ignored); anything else → False.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = unicodedata.normalize("NFKC", value).strip().casefold()
        return text.strip(" .。!！\"'") in _TRUE_STRINGS
    return False


# Leading enumeration / bullet a model puts before an element name:
# "1. ", "2) ", "(3)", "（4）", "1.2. ", "- ", "• ", "・".  A number counts as
# list numbering ONLY when a delimiter follows it ("3 months training record"
# and "21 CFR 820" keep their numbers); the delimiter must not be followed by
# another digit ("1.5 months" is not "1." + "5 months").
_EVIDENCE_NAME_PREFIX_RE = _re.compile(
    r"^\s*(?:[-–—*•·・▪●○◦‣]+|[(\[]?\s*\d{1,3}(?:\.\d{1,3})*\s*[)\].、:](?!\d))\s*"
)
# Compared after NFKC, so full-width ：；， are already their ASCII forms.
_EVIDENCE_NAME_EDGE_CHARS = " \t\"'`「」『』“”‘’.:;,。"


def _evidence_name_key(name: Any, strip_numbering: bool = False) -> str:
    """Comparison key for an evidence element name (NFKC, casefold, collapsed
    whitespace, edge punctuation removed).  With ``strip_numbering`` leading
    list numbering / bullets are removed too (second matching pass only)."""
    text = " ".join(unicodedata.normalize("NFKC", str(name or "")).casefold().split())
    if strip_numbering:
        for _ in range(3):  # "- 1. Name" carries two prefixes
            stripped = _EVIDENCE_NAME_PREFIX_RE.sub("", text, count=1)
            if stripped == text:
                break
            text = stripped
    return text.strip(_EVIDENCE_NAME_EDGE_CHARS)


def _evidence_items_from_results(
    results: Any, expected_evidence: list[str], lk: str
) -> list[EvidenceItem]:
    """Build EvidenceItems from a model's ``evidence_results`` list.

    Returns exactly ONE item per expected element, in the expected order and
    under the expected (canonical) name — ``risk_matrix.evaluate_evidence``
    counts items, so an extra or duplicated item changes the verdict.

    * Model answers are matched to expected elements by normalised name
      (``_evidence_name_key``) in two passes: first without touching leading
      numbers; then, for what is still unmatched, with list numbering removed
      ("1. Quality policy" == "quality policy") — and only when that key is
      unique among the remaining answers AND the remaining elements (an
      ambiguous key matches nothing; the element gets the filler).
    * When names still do not match but the model returned exactly as many
      answers as there are elements AND every name-matched answer sits at its
      element's position (the model kept the order), the unmatched answers
      are matched by position.
    * The first usable answer for an element wins; repeated answers and
      answers that match nothing are dropped (debug log).
    * Expected elements left without an answer get an ``analysis_failed``
      filler item (the model did not say "not found" — it said nothing).
    """
    answers = [r for r in results if isinstance(r, dict)] if isinstance(results, list) else []
    keys = [_evidence_name_key(ev) for ev in expected_evidence]
    chosen: list[Optional[dict]] = [None] * len(expected_evidence)
    unmatched: list[int] = []  # positions in ``answers``
    in_order = True
    for pos, answer in enumerate(answers):
        key = _evidence_name_key(answer.get("evidence_name"))
        slots = [i for i, k in enumerate(keys) if key and k == key]
        if not slots:
            unmatched.append(pos)
            continue
        free = [i for i in slots if chosen[i] is None]
        if not free:
            in_order = False
            logger.debug("Gap scan: repeated answer for %r dropped", answer.get("evidence_name"))
            continue
        chosen[free[0]] = answer
        if free[0] != pos:
            in_order = False
    if unmatched:
        # Pass 2: numbering-stripped keys, unique-only (never guess).
        keys2 = [_evidence_name_key(ev, True) for ev in expected_evidence]
        akeys2 = {pos: _evidence_name_key(answers[pos].get("evidence_name"), True) for pos in unmatched}
        still: list[int] = []
        for pos in unmatched:
            k2 = akeys2[pos]
            slots2 = [i for i, k in enumerate(keys2) if k2 and k == k2 and chosen[i] is None]
            n_answers = sum(1 for p in unmatched if akeys2[p] == k2)
            if len(slots2) == 1 and n_answers == 1:
                chosen[slots2[0]] = answers[pos]
                if slots2[0] != pos:
                    in_order = False
                continue
            if k2 and k2 in keys2:  # ambiguous or repeated: no positional guess
                in_order = False
            still.append(pos)
        unmatched = still
    if unmatched and in_order and len(answers) == len(expected_evidence):
        for pos in unmatched:
            chosen[pos] = answers[pos]  # free: in_order guarantees no other answer took it
        unmatched = []
    for pos in unmatched:
        logger.debug(
            "Gap scan: answer %r matches no expected element; dropped",
            answers[pos].get("evidence_name"),
        )

    items: list[EvidenceItem] = []
    for ev, answer in zip(expected_evidence, chosen):
        if answer is None:
            items.extend(
                _filler_items(
                    [ev],
                    EvidenceStatus.ANALYSIS_FAILED,
                    _PARSE_ERROR_MSGS["item_missing"][lk],
                )
            )
            continue
        items.append(
            EvidenceItem(
                evidence_name=ev,
                found=_as_bool(answer.get("found", False)),
                source_section=answer.get("source_section"),
                source_quote=answer.get("source_quote"),
                relevance_score=answer.get("relevance_score"),
                is_inadequate=_as_bool(answer.get("is_inadequate", False)),
                is_outdated=_as_bool(answer.get("is_outdated", False)),
                llm_reasoning=answer.get("reasoning"),
            )
        )
    return items


# A "not applicable" claim only counts when the quoted exclusion statement is
# really in the text the model was shown.  Comparison ignores whitespace,
# case, full-width/half-width differences and Markdown emphasis/table marks
# (the converted document and the model's copy often differ only in those).
_APPLICABILITY_MIN_QUOTE_CHARS = 8
_QUOTE_NOISE_RE = _re.compile(r"[\s*_`#>|~]+")


def _normalize_for_quote_match(text: str) -> str:
    text = unicodedata.normalize("NFKC", str(text or "")).casefold()
    return _QUOTE_NOISE_RE.sub("", text)


def _parse_applicability(raw: Any, sent_content: str) -> Optional[dict]:
    """Turn a model's ``applicability`` object into ``RowState.applicability``.

    Only an explicit ``applicable: false`` is recorded (``true`` / absent is
    ignored).  ``verified`` is True only when the quote is at least
    ``_APPLICABILITY_MIN_QUOTE_CHARS`` characters long (after normalisation)
    and occurs in the document text that was actually sent to the model.
    """
    if not isinstance(raw, dict):
        return None
    applicable = raw.get("applicable")
    if isinstance(applicable, str):
        applicable = False if applicable.strip().lower() in ("false", "no") else None
    if applicable is not False:
        return None
    reason = str(raw.get("reason") or "").strip()
    quote = str(raw.get("quote") or "").strip()
    norm_quote = _normalize_for_quote_match(quote)
    verified = (
        len(norm_quote) >= _APPLICABILITY_MIN_QUOTE_CHARS
        and norm_quote in _normalize_for_quote_match(sent_content)
    )
    return {"applicable": False, "reason": reason, "quote": quote, "verified": verified}


def _parse_gap_scan_response(
    response_text: str,
    expected_evidence: list[str],
    lang: str = "zh-TW",
    *,
    sent_content: str = "",
) -> tuple[list[EvidenceItem], Optional[dict], bool]:
    """Parse the per-row LLM reply.

    Returns ``(evidence_items, applicability, parsed_ok)``.  When the reply
    holds no usable JSON every expected element gets an ``analysis_failed``
    filler item and ``parsed_ok`` is False.  ``applicability`` is the
    code-verified "not applicable" claim (see ``_parse_applicability``) or
    None.
    """
    lk = _lang_key(lang)
    try:
        data = _load_json_block(response_text)
    except ValueError:
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("evidence_results"), list):
        return (
            _filler_items(
                expected_evidence,
                EvidenceStatus.ANALYSIS_FAILED,
                _PARSE_ERROR_MSGS["parse_failed"][lk],
            ),
            None,
            False,
        )
    items = _evidence_items_from_results(data["evidence_results"], expected_evidence, lk)
    return items, _parse_applicability(data.get("applicability"), sent_content), True


def _evidence_counts(items: list[EvidenceItem]) -> dict:
    """found / model-judged not found / inadequate / code-made filler counts."""
    return {
        "found": sum(1 for e in items if e.found),
        "not_found": sum(1 for e in items if not e.found and not e.analysis_status),
        "inadequate": sum(1 for e in items if e.found and e.is_inadequate),
        "not_analyzed": sum(
            1 for e in items if not e.found and e.analysis_status == EvidenceStatus.NOT_ANALYZED
        ),
        "analysis_failed": sum(
            1 for e in items if not e.found and e.analysis_status == EvidenceStatus.ANALYSIS_FAILED
        ),
    }


def _content_limit_info(doc_content: str, chars_sent: int, max_content_chars: int) -> dict:
    """Truncation facts recorded on the phase output and in the SSE start event."""
    return {
        "content_truncated": len(doc_content) > max_content_chars,
        "content_chars_total": len(doc_content),
        "content_chars_sent": chars_sent,
        "content_limit_chars": max_content_chars,
    }


# ============================================================
# Phase execution
# ============================================================


def run_gap_scan_row(
    row_state: RowState,
    state: PipelineState,
    llm_completion_fn: callable,
    model: str = "default",
    temperature: float = 0.1,
    max_tokens: int = 8192,
    lang: str = "zh-TW",
) -> PhaseResult:
    """Execute Phase 1 gap scan for a single row.

    Args:
        row_state: The row to scan
        state: Pipeline state (for budget tracking)
        llm_completion_fn: Function matching LLMProviderManager.completion() signature
        model: LLM model name
        temperature: LLM temperature (low for precision)
        max_tokens: Max tokens for response

    Returns:
        PhaseResult with evidence items in output
    """
    from src.llm_providers import is_llm_error_response, llm_error_message

    phase_result = PhaseResult(
        phase=Phase.GAP_SCAN.value,
        started_at=time.time(),
    )

    try:
        # Get document content
        from src.services.markdown_store_service import MarkdownStoreService

        service = MarkdownStoreService()
        doc_result = service.get_document(row_state.doc_id)

        lk = _lang_key(lang)
        _err_read = {
            "zh": f"無法讀取文件 {row_state.doc_id}",
            "en": f"Could not read document {row_state.doc_id}",
            "ja": f"文書 {row_state.doc_id} を読み込めません",
        }[lk]
        _err_budget = {
            "zh": "LLM token 預算已用盡",
            "en": "LLM token budget exhausted",
            "ja": "LLM トークン予算を使い切りました",
        }[lk]
        _err_call_prefix = {
            "zh": "LLM 呼叫失敗",
            "en": "LLM call failed",
            "ja": "LLM 呼び出しに失敗しました",
        }[lk]

        if not doc_result or not doc_result.get("success"):
            phase_result.status = PhaseStatus.FAILED.value
            phase_result.error = _err_read
            phase_result.completed_at = time.time()
            return phase_result

        doc_content = doc_result.get("content", "") or ""
        max_content_chars = _cfg.GAP_SCAN_MAX_CONTENT_CHARS

        # Get candidate sections from Phase 0.5
        ref_result = row_state.get_phase_result(Phase.REFERENCE_MAPPING)
        candidate_sections = None
        if ref_result and ref_result.output:
            candidate_sections = ref_result.output.get("candidate_sections")

        # Build prompt.  ``sent_content`` is exactly the document text inside
        # the prompt — an applicability quote is verified against it.
        sent_content = _select_row_content(doc_content, candidate_sections, max_content_chars, lk)
        messages = build_gap_scan_prompt(
            row_state,
            doc_content,
            candidate_sections,
            max_content_chars=max_content_chars,
            lang=lang,
        )
        content_info = _content_limit_info(doc_content, len(sent_content), max_content_chars)
        if content_info["content_truncated"]:
            logger.warning(
                "Phase 1 gap scan: document %s has %d chars; only %d (limit %d) were sent to the model",
                row_state.doc_id, len(doc_content), len(sent_content), max_content_chars,
            )
        row_state.applicability = None

        # Check budget
        budget = state.get_budget()
        if budget.exceeded:
            row_state.evidence_items = [
                item.to_dict()
                for item in _filler_items(
                    row_state.expected_evidence,
                    EvidenceStatus.ANALYSIS_FAILED,
                    _PARSE_ERROR_MSGS["budget_exhausted"][lk],
                )
            ]
            phase_result.status = PhaseStatus.FAILED.value
            phase_result.error = _err_budget
            phase_result.output = {"budget_exhausted": True, **content_info}
            phase_result.completed_at = time.time()
            return phase_result

        # Call LLM (non-streaming)
        response = llm_completion_fn(
            messages=messages,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            stream=False,
        )
        if not isinstance(response, dict):
            response = None

        # Extract response
        response_text = (response or {}).get("content") or ""
        usage = (response or {}).get("usage") or {}
        llm_model = (response or {}).get("model", model)

        # Track budget — atomically: other documents record usage in parallel
        # threads, and a separate get → record → update lost their updates.
        state.record_llm_usage(usage)

        # LLM error detection
        if is_llm_error_response(response):
            error_detail = llm_error_message(response)[:200]
            row_state.evidence_items = [
                item.to_dict()
                for item in _filler_items(
                    row_state.expected_evidence,
                    EvidenceStatus.ANALYSIS_FAILED,
                    f"{_PARSE_ERROR_MSGS['llm_call_failed'][lk]}: {error_detail}",
                )
            ]
            phase_result.status = PhaseStatus.FAILED.value
            phase_result.error = f"{_err_call_prefix}: {error_detail}"
            phase_result.output = dict(content_info)
            phase_result.completed_at = time.time()
            return phase_result

        # Parse evidence items
        evidence_items, applicability, parsed_ok = _parse_gap_scan_response(
            response_text,
            row_state.expected_evidence,
            lang=lang,
            sent_content=sent_content,
        )

        # Store results
        row_state.evidence_items = [item.to_dict() for item in evidence_items]
        row_state.applicability = applicability

        counts = _evidence_counts(evidence_items)
        phase_result.status = (
            PhaseStatus.COMPLETED.value if parsed_ok else PhaseStatus.FAILED.value
        )
        if not parsed_ok:
            phase_result.error = _PARSE_ERROR_MSGS["parse_failed"][lk]
        phase_result.output = {
            "evidence_count": len(evidence_items),
            "found_count": counts["found"],
            "not_found_count": counts["not_found"],
            "inadequate_count": counts["inadequate"],
            "analysis_failed_count": counts["analysis_failed"],
            "raw_response_length": len(response_text),
            "applicability": applicability,
            **content_info,
        }
        phase_result.llm_usage = usage
        phase_result.llm_model = llm_model

    except Exception as e:
        phase_result.status = PhaseStatus.FAILED.value
        phase_result.error = str(e)

    phase_result.completed_at = time.time()
    return phase_result


# ============================================================
# SSE event emission
# ============================================================


def _emit_pipeline_event(run_id: str, event: dict) -> None:
    """Emit pipeline event to SSE listeners for real-time HTML viewing."""
    if not run_id:
        return
    try:
        from src.analysis.report_api import emit_cross_exam_event

        emit_cross_exam_event(run_id, event)
    except ImportError:
        pass


# ============================================================
# Clause relevance pre-filter (Phase 0.5)
# ============================================================

# ---------------------------------------------------------------------------
# Static keyword → clause mapping (zero tokens, instant)
# Keys are regex patterns matched against "<doc_id> <doc_title>" (lowercase).
# Each entry is a tuple of (pattern, [clause_ids]).
# Multiple patterns can match; results are unioned.
#
# Only used when ``config.GAP_SCAN_KEYWORD_PREFILTER`` is on.  Every clause id
# must be an ISO 13485:2016 clause (``clause_numbering.ISO_13485_2016_CLAUSES``)
# — ``_validate_keyword_clause_rules()`` enforces that at import time.  The
# table used to mix ISO 13485:2003 / legacy-checklist numbers (e.g. internal
# audit → 8.2.1/8.2.2, customer property → 7.5.4), so the pre-filter kept the
# wrong clauses.
# ---------------------------------------------------------------------------
_KEYWORD_CLAUSE_RULES: list[tuple[str, list[str]]] = [
    # ── Document / Record Control / Medical Device File ───────────────────
    (r"document.control|document.review|document.numbering|external.document"
     r"|文件管制|文件控制|文件編號|numbering.system",
     ["4.2.1", "4.2.4", "4.2.5"]),
    (r"record.control|record.retention|electronic.record|記錄管制|記錄控制",
     ["4.2.5"]),
    (r"quality.manual|品質手冊|qm-",
     ["4.1", "4.2.1", "4.2.2", "5.1", "5.3"]),

    # ── QMS General Requirements ──────────────────────────────────────────
    (r"general.require|general.document|documentation.require|general_require",
     ["4.1", "4.2.1", "4.2.2", "4.2.3", "4.2.4", "4.2.5"]),

    # ── Management ────────────────────────────────────────────────────────
    (r"management.review|管理審查|管理評審",
     ["5.1", "5.2", "5.6.1", "5.6.2", "5.6.3", "8.4", "8.5.1"]),
    (r"management.responsib|management.commit|management_responsib|management_commit",
     ["5.1", "5.2", "5.3", "5.4.1", "5.4.2", "5.5.1", "5.5.2", "5.5.3",
      "5.6.1", "5.6.2", "5.6.3"]),
    (r"quality.policy|品質政策|quality.objective|品質目標",
     ["5.1", "5.2", "5.3", "5.4.1", "5.4.2"]),
    (r"planning(?!.of.product)|計畫|規劃",
     ["5.4.1", "5.4.2"]),
    (r"responsibility.authority|responsibility_authority|¾responsibility",
     ["5.5.1", "5.5.2", "5.5.3"]),
    (r"organization|組織|organ.chart|組織圖",
     ["5.5.1", "5.5.2", "5.5.3", "6.1"]),
    (r"customer.focus|customer_focus",
     ["5.2", "7.2.1"]),

    # ── Human Resources / Infrastructure ──────────────────────────────────
    (r"resource.management|resource_management|provision.of.resource|provision_of_resource",
     ["6.1", "6.2", "6.3", "6.4.1", "6.4.2"]),
    (r"training|訓練|培訓|教育訓練|competenc|onboard|human.resource|human_resource",
     ["6.2"]),
    (r"infrastruct|基礎設施|facility|設施|環境|work.environment|equipment.mainten"
     r"|backup|pest.control|temperature.monitor|waste.disposal|cleanroom|gown",
     ["6.3", "6.4.1", "6.4.2"]),

    # ── Product Realization Planning ──────────────────────────────────────
    (r"product.realiz|產品實現|realiz.planning",
     ["7.1"]),
    (r"customer.require|顧客要求|customer.review|合約審查|order.review"
     r"|order.entry|order_entry|customer.related|customer_related",
     ["7.2.1", "7.2.2", "7.2.3"]),
    (r"customer.communicat|顧客溝通|customer.feedback",
     ["7.2.3", "8.2.1"]),

    # ── Design & Development ──────────────────────────────────────────────
    # 7.3.1 General … 7.3.10 Design and development files; the design
    # procedure also controls its documents (4.2.4) and records (4.2.5).
    (r"design.develop|design.and.develop|設計開發|design.control|design.plan"
     r"|design.verif|design.histor|clinical.eval",
     ["7.3.1", "7.3.2", "7.3.3", "7.3.4", "7.3.5",
      "7.3.6", "7.3.7", "7.3.8", "7.3.9", "7.3.10",
      "4.2.4", "4.2.5"]),

    # ── Purchasing / Supplier ─────────────────────────────────────────────
    (r"purchas|採購|procure|supplier.eval|供應商評估|vendor",
     ["7.4.1", "7.4.2", "7.4.3", "4.2.4", "4.2.5"]),

    # ── Production & Service ──────────────────────────────────────────────
    # 7.5.1 production control, 7.5.2 cleanliness, 7.5.3 installation,
    # 7.5.4 servicing, 7.5.6 validation of processes for production and
    # service provision.
    (r"production.control|production.and.service|production.setup|production_setup"
     r"|service.provision|生產管制|manufactur|製造|process.control|製程"
     r"|line.clearance|line_clearance",
     ["7.5.1", "7.5.2", "7.5.3", "7.5.4", "7.5.6", "4.2.4", "4.2.5"]),
    (r"rework|重工",
     ["8.3.4"]),
    (r"process.validation|validation.of.process|製程確效|製程驗證",
     ["7.5.6"]),
    (r"installation|安裝",
     ["7.5.3"]),
    (r"servicing|維修|after.sales|售後服務",
     ["7.5.4"]),
    # Packaging: labelling/packaging operations (7.5.1) and protective
    # packaging / shipping containers (7.5.11 Preservation of product).
    (r"packaging|包裝",
     ["7.5.1", "7.5.11", "4.2.5"]),
    (r"preservation|storage|warehous|倉儲|倉庫|儲存|product.handling|搬運",
     ["7.5.11"]),
    (r"clean.room|cleanroom|潔淨室|contamination|污染控制",
     ["6.4.1", "6.4.2", "7.5.1", "7.5.2"]),
    (r"steril|滅菌|灭菌",
     ["7.5.2", "7.5.5", "7.5.7", "4.2.4", "4.2.5"]),
    (r"label|標示|標籤|marking",
     ["7.5.1", "7.5.8"]),
    # Identification incl. UDI is 7.5.8; traceability 7.5.9.1 (general) and
    # 7.5.9.2 (implantable devices).
    (r"product.identif|product_identif|identification|traceab|可追溯|追溯"
     r"|lot.control|批號管制|(?<![a-z])udi(?![a-z])|unique.device",
     ["7.5.8", "7.5.9.1", "7.5.9.2"]),
    (r"implant|植入|active.implant",
     ["7.5.9.2"]),
    (r"customer.property|顧客財產|customer.supplied",
     ["7.5.10"]),

    # ── Calibration / Measurement Equipment ──────────────────────────────
    (r"calibrat|校準|校正|instrument.control|caliper|thermometer|scale"
     r"|measuring.equipment|monitoring.and.measuring.equipment"
     r"|control.of.monitoring|量測設備",
     ["7.6", "4.2.5"]),

    # ── Monitoring & Measurement ──────────────────────────────────────────
    (r"internal.audit|內部稽核|audit.checklist|auditor.qualif|audit.procedure",
     ["8.2.4", "4.2.4", "4.2.5"]),
    (r"customer.satisf|顧客滿意|satisfaction.survey|customer.survey|feedback|回饋",
     ["8.2.1"]),
    (r"monitoring.and.measurement.of.process|monitoring.measurement.of.process"
     r"|process.monitor|製程監控|statistical|sampling",
     ["8.2.5"]),
    (r"monitoring.and.measurement.of.product|monitoring.measurement.of.product"
     r"|product.inspect|產品檢驗|incoming.inspect|進料检验|ipqc|oqc|iqc",
     ["8.2.6", "4.2.5"]),

    # ── Nonconforming Product ─────────────────────────────────────────────
    (r"nonconform|不合格|不符合|ncr|deviation|偏差",
     ["8.3.1", "8.3.2", "8.3.3", "8.3.4", "8.5.2", "4.2.5"]),
    # Advisory notices / recalls: actions after delivery (8.3.3) and
    # reporting to regulatory authorities (8.2.3).
    (r"advisory.notice|安全通報|field.safety|recall|回收",
     ["8.2.3", "8.3.3"]),

    # ── Data Analysis / Improvement ───────────────────────────────────────
    (r"data.analysis|data.trend|data_trend|數據分析|資料分析|statistical|general.measurement|general_measurement",
     ["8.4"]),
    (r"improvement|改進|改善|continual.improv|持續改善",
     ["8.5.1"]),
    (r"corrective.action|矯正措施|capa|root.cause|root_cause",
     ["8.5.1", "8.5.2", "8.3.1", "4.2.5"]),
    (r"preventive.action|預防措施|preventive|fmea",
     ["8.5.1", "8.5.3", "4.2.5"]),
    (r"risk.manag|risk.analysis|risk_analysis|風險管理|風險分析|risk.assessment|風險評估",
     ["7.1"]),
    (r"technical.file|technical_file|medical.device.file|醫療器材檔案",
     ["4.2.3", "7.3.10"]),

    # ── Complaint Handling ────────────────────────────────────────────────
    (r"complaint|客訴|抱怨|customer.complaint",
     ["8.2.1", "8.2.2", "8.2.3", "8.5.2", "4.2.5"]),

    # ── Regulatory / MDR / Post-market ───────────────────────────────────
    (r"regulatory|法規|mdr|fda|post.market|上市後",
     ["8.2.1", "8.2.3", "8.3.3"]),
    (r"vigilance|警戒|adverse.event|不良事件",
     ["8.2.2", "8.2.3", "8.3.3"]),
]


def _validate_keyword_clause_rules(
    rules: Optional[list[tuple[str, list[str]]]] = None,
) -> None:
    """Fail loudly when a pre-filter rule names a clause that is not an
    ISO 13485:2016 clause or carries a broken regex.

    Runs at import time: a typo in the table would otherwise silently drop
    (or keep) the wrong clauses whenever the pre-filter is switched on.
    """
    problems: list[str] = []
    for pattern, clause_ids in _KEYWORD_CLAUSE_RULES if rules is None else rules:
        try:
            _re.compile(pattern)
        except _re.error as exc:
            problems.append(f"invalid regex {pattern!r}: {exc}")
        unknown = [cid for cid in clause_ids if cid not in ISO_13485_2016_CLAUSES]
        if unknown:
            problems.append(f"{pattern!r} → unknown clause id(s) {unknown}")
    if problems:
        raise ValueError(
            "gap_scanner._KEYWORD_CLAUSE_RULES must use ISO 13485:2016 clause ids: "
            + "; ".join(problems)
        )


_validate_keyword_clause_rules()

_FILTER_LLM_SYSTEM_PROMPTS: dict[str, str] = {
    "zh": """你是 ISO 13485:2016 稽核範疇分析師，負責判斷哪些條款與指定文件「直接相關」。

直接相關的定義：稽核員審查此文件時，預期能在文件內容中找到該條款要求的程序、責任人或可量測標準。

排除條件（符合任一即排除）：
- 條款屬於完全不同的業務功能
- 文件只「引用」或「提及」該條款，但不負責描述其執行程序
- 條款的主責部門與此文件無直接關係

只回傳 JSON 陣列，不附加說明。每份文件預期涵蓋 3-15 個條款。""",
    "en": """You are an ISO 13485:2016 audit scope analyst responsible for determining which clauses are "directly relevant" to the specified document.

Definition of directly relevant: When an auditor reviews this document, they would expect to find the procedures, responsible parties, or measurable criteria required by the clause within the document content.

Exclusion criteria (exclude if any apply):
- The clause belongs to a completely different business function
- The document only "references" or "mentions" the clause but does not describe its execution procedures
- The clause's primary responsible department has no direct relationship to this document

Return only a JSON array, no additional explanation. Each document is expected to cover 3–15 clauses.""",
    "ja": """あなたはISO 13485:2016の監査範囲アナリストであり、指定された文書に「直接関連する」条項を判定する責任があります。

直接関連の定義：監査員がこの文書を審査する際、その条項が要求する手順、責任者、または測定可能な基準が文書内容に含まれていると期待できる場合。

除外基準（いずれかに該当する場合は除外）：
- 条項が全く異なる業務機能に属する
- 文書がその条項を「引用」または「言及」するだけで、実行手順を説明していない
- 条項の主責任部門がこの文書と直接関係がない

JSONアレイのみを返し、説明は付加しないこと。各文書は3〜15条項をカバーすることが期待されます。""",
}

_FILTER_LLM_USER_TEMPLATES: dict[str, str] = {
    "zh": """文件編號: {doc_id}
文件標題: {doc_title}

文件前 1500 字:
{doc_excerpt}

---
請從以下條款中，選出與此文件直接相關的條款編號：

{clause_list}

```json
["條款編號1", ...]
```""",
    "en": """Document ID: {doc_id}
Document Title: {doc_title}

First 1500 characters of document:
{doc_excerpt}

---
From the following clauses, select the clause IDs directly relevant to this document:

{clause_list}

```json
["clause_id_1", ...]
```""",
    "ja": """文書ID: {doc_id}
文書タイトル: {doc_title}

文書の先頭1500文字:
{doc_excerpt}

---
以下の条項から、この文書に直接関連する条項IDを選択してください：

{clause_list}

```json
["条項ID1", ...]
```""",
}


def filter_relevant_clauses(
    doc_id: str,
    doc_title: str,
    doc_content: str,
    rows: list[RowState],
    llm_completion_fn: Callable,
    model: str = "default",
    lang: str = "zh-TW",
    state: Optional[PipelineState] = None,
) -> list[str]:
    """Pre-filter: return only clause IDs relevant to this document.

    Strategy (in order):
    1. Match doc_id + doc_title against static keyword rules (zero tokens).
       If ≥1 rule matches, union all matched clause sets and return.
    2. If no keyword match, fall back to a cheap LLM call (max_tokens=512).
       Its token usage is recorded in the run budget when ``state`` is given
       (it used to be the one model call the budget never saw).
    3. If LLM call fails, return all clause IDs (safe fallback).

    ``run_gap_scan_document`` only calls this when
    ``config.GAP_SCAN_KEYWORD_PREFILTER`` is on, and labels every dropped row
    "not analysed" (never "not found").

    Returns:
        List of clause_ids that should be included in the full gap scan.
    """
    all_clause_ids = [row.clause_id for row in rows]
    valid_ids = set(all_clause_ids)
    search_text = f"{doc_id} {doc_title}".lower()

    # ── Step 1: static keyword matching ────────────────────────────────────
    matched: set[str] = set()
    for pattern, clause_ids in _KEYWORD_CLAUSE_RULES:
        if _re.search(pattern, search_text):
            matched.update(c for c in clause_ids if c in valid_ids)

    if matched:
        result = [cid for cid in all_clause_ids if cid in matched]
        logger.info(
            "filter_relevant_clauses [keyword]: %s → %d/%d clauses (patterns matched)",
            doc_id, len(result), len(all_clause_ids),
        )
        return result

    # ── Step 2: LLM fallback for unrecognised documents ────────────────────
    logger.info("filter_relevant_clauses [llm]: %s — no keyword match, calling LLM", doc_id)
    clause_lines = [f"{row.clause_id}: {row.clause_title}" for row in rows]
    clause_list = "\n".join(clause_lines)

    _lk = _lang_key(lang)
    user_prompt = _FILTER_LLM_USER_TEMPLATES[_lk].format(
        doc_id=doc_id,
        doc_title=doc_title,
        doc_excerpt=doc_content[:1500],
        clause_list=clause_list,
    )

    try:
        response = llm_completion_fn(
            messages=[
                {"role": "system", "content": _FILTER_LLM_SYSTEM_PROMPTS[_lk]},
                {"role": "user", "content": user_prompt},
            ],
            model=model,
            temperature=0.0,
            max_tokens=512,
            stream=False,
        )
        from src.llm_providers import is_llm_error_response

        if state is not None and isinstance(response, dict):
            state.record_llm_usage(response.get("usage") or {})

        if is_llm_error_response(response):
            logger.warning("filter_relevant_clauses [llm]: call failed, using all clauses")
            return all_clause_ids

        relevant = _load_json_block(response.get("content", ""))
        if not isinstance(relevant, list) or not relevant:
            return all_clause_ids

        filtered = [cid for cid in all_clause_ids if cid in set(relevant) & valid_ids]
        if not filtered:
            return all_clause_ids

        logger.info(
            "filter_relevant_clauses [llm]: %s → %d/%d clauses retained",
            doc_id, len(filtered), len(all_clause_ids),
        )
        return filtered

    except Exception as exc:
        logger.warning("filter_relevant_clauses [llm] exception: %s — using all clauses", exc)
        return all_clause_ids


# ============================================================
# Per-document prompt construction
# ============================================================

_DOC_SYSTEM_PROMPTS: dict[str, str] = {
    "zh": """你是 ISO 13485:2016 稽核支援文件搜尋助手，專精於依照客觀證據原則（Objective Evidence）在品質文件中定位多個法規條款的合規依據。

嚴格規則：
1. 你只負責「搜尋」和「精確引用」，不做合規性判斷。
2. 找到相關段落時，必須精確引用原文（quote），標明出處章節標題與段落位置。
3. 找不到時，明確標示 found=false，絕不編造、推測或補充未出現於文件的內容。
4. 區分三種結果（根據 ISO 13485:2016 稽核實務）：
   - 充分 (found=true, is_inadequate=false)：文件明確描述「如何執行」而非僅「提及」該要求，包含程序、責任人及可量測標準。
   - 不充分 (found=true, is_inadequate=true)：文件提到此要求但缺乏具體程序、責任人、頻率或可量測標準。
   - 缺失 (found=false)：文件中完全找不到相關內容。
5. 記錄／表單類證據的判定（適用於表單、紀錄、檢查表、簽核單等 Level 4 文件；判定標準與 SOP／WI 等程序類文件不同）：
   - found=true 必須以文件中確實存在「實際填寫值」為前提——具體日期、量測數值、人員姓名、簽名、印章、已勾選的方框等真實記錄內容。
   - 僅有空白欄位名稱、表格欄標題或未填寫的格線，不足以構成證據，不得據此判定 found=true。
   - 若文件僅為未填寫的空白表單範本，應標示 found=false；或標示 found=true, is_inadequate=true，並在 reasoning 中明確寫出「表單似未填寫，未發現實際記錄值」。
   - reasoning 必須明確說明：你看到的是實際填寫值，還是僅有表單結構（欄位名稱／欄標題）。
6. 語言符合性 ≠ 法規正確性：文件使用相似術語不等於實質涵蓋法規要求，需確認實質程序內容。
7. 如發現文件版本日期或引用標準已過期，標示 is_outdated=true。
8. 回答必須使用指定的 JSON 格式，按條款編號分組。""" + _APPLICABILITY_RULES["zh"],
    "en": """You are an ISO 13485:2016 audit evidence search assistant, specializing in locating compliance evidence for multiple regulatory clauses within a quality document, based on the Objective Evidence principle.

Strict rules:
1. Your role is to "search" and "quote precisely" — do not make final compliance judgments.
2. When you find a relevant passage, you must quote the original text verbatim and label its section title and location.
3. When not found, clearly mark found=false; never fabricate, speculate, or add content that does not appear in the document.
4. Distinguish three outcomes (per ISO 13485:2016 audit practice):
   - Adequate (found=true, is_inadequate=false): the document explicitly describes how to execute the requirement, including procedures, responsible roles, and measurable criteria.
   - Inadequate (found=true, is_inadequate=true): the document mentions the requirement but lacks specific procedures, responsible roles, frequency, or measurable criteria.
   - Missing (found=false): no relevant content is found in the document.
5. Records/forms evidence rule (applies to forms, records, checklists, sign-off sheets and other Level 4 documents; the criteria differ from procedural documents such as SOPs/WIs):
   - found=true requires that the document actually contains FILLED-IN VALUES — concrete dates, measurements, personnel names, signatures, stamps, ticked checkboxes, or other real recorded data.
   - The mere existence of blank field labels, table column headers, or empty ruled rows is NOT evidence and must not be reported as found=true.
   - If the document is a blank/unfilled template with no recorded values, mark found=false; or mark found=true, is_inadequate=true and state explicitly in reasoning: "template appears unfilled — no recorded values found".
   - reasoning must state explicitly whether you saw actual filled-in values or only template structure (field labels / column headers).
6. Linguistic similarity is NOT regulatory correctness — confirm actual procedural content.
7. If the document version or referenced standard is outdated, mark is_outdated=true.
8. Respond in the specified JSON format, grouped by clause ID.""" + _APPLICABILITY_RULES["en"],
    "ja": """あなたは ISO 13485:2016 監査支援文書検索アシスタントです。客観的証拠（Objective Evidence）の原則に基づき、単一の品質文書の中で複数の規制条項に対する適合性の根拠を特定することに特化しています。

厳格なルール：
1. あなたの役割は「検索」と「正確な引用」であり、最終的な適合性判定は行わないこと。
2. 関連する記述を見つけた場合、原文を逐語引用し、出典の章節タイトルと段落位置を明示すること。
3. 見つからない場合は found=false と明示し、文書に存在しない内容を捏造・推測・補足してはならない。
4. ISO 13485:2016 の監査実務に従い、以下の 3 種類を区別すること：
   - 十分 (found=true, is_inadequate=false)：文書が要件の実施方法を明確に記述し、手順、責任者、測定可能な基準を含む。
   - 不十分 (found=true, is_inadequate=true)：文書が要件に言及しているものの、具体的な手順、責任者、頻度、測定可能な基準を欠いている。
   - 欠落 (found=false)：関連する内容が文書に一切存在しない。
5. 記録・帳票類の証拠に関する判定（帳票、記録、チェックリスト、承認書などの Level 4 文書に適用。SOP／WI などの手順書とは判定基準が異なる）：
   - found=true とするには、文書に「実際に記入された値」が存在することが前提である——具体的な日付、測定値、担当者氏名、署名、押印、チェック済みのチェックボックスなど、実際に記録されたデータ。
   - 空欄の項目名、表の列見出し、未記入の罫線のみでは証拠とならず、これらを根拠に found=true としてはならない。
   - 文書が未記入の空白帳票テンプレートに過ぎない場合は found=false とすること。あるいは found=true, is_inadequate=true とし、reasoning に「帳票が未記入と見られ、実際の記録値が確認できない」と明記すること。
   - reasoning には、実際に記入された値を確認したのか、それとも帳票の構造（項目名・列見出し）のみであったのかを明示すること。
6. 言語的類似性 ≠ 法規制上の正しさ：実質的な手順内容を確認すること。
7. 文書のバージョンまたは引用規格が陳腐化している場合は is_outdated=true とマークすること。
8. 回答は必ず指定の JSON 形式で、条項 ID ごとにグループ化して行うこと。""" + _APPLICABILITY_RULES["ja"],
}

_DOC_USER_PROMPT_TEMPLATES: dict[str, str] = {
    "zh": """## 搜尋任務

你需要在以下品質文件中，針對 {clause_count} 個法規條款搜尋對應的證據項目。

### 法規條款清單

{clauses_section}

## 公司文件內容

**文件編號**: {doc_id}
**文件標題**: {doc_title}

{doc_content}

## 回答格式

請以 JSON 格式回答，按條款編號分組：

```json
{{
  "clause_results": {{
    "條款編號": {{
      "evidence_results": [
        {{
          "evidence_name": "證據項目名稱（與上方列表完全一致）",
          "found": true/false,
          "source_section": "找到的段落所在章節標題",
          "source_quote": "精確引用原文（最多200字）",
          "relevance_score": 0.0-1.0,
          "is_inadequate": true/false,
          "is_outdated": true/false,
          "reasoning": "簡述為何判定找到/未找到"
        }}
      ]
    }}
  }}
}}
```

（選填）僅當文件明文聲明某條款被排除／不適用時，才在該條款物件中（與 evidence_results 同層）加入：
`"applicability": {{"applicable": false, "reason": "排除理由", "quote": "文件中排除聲明的原文（逐字複製）"}}`。
找不到證據不是「不適用」的理由。""",
    "en": """## Search Task

Within the quality document below, search for evidence items covering {clause_count} regulatory clauses.

### List of Regulatory Clauses

{clauses_section}

## Company Document Content

**Document ID**: {doc_id}
**Document Title**: {doc_title}

{doc_content}

## Response Format

Respond in JSON, grouped by clause ID:

```json
{{
  "clause_results": {{
    "clause_id": {{
      "evidence_results": [
        {{
          "evidence_name": "Evidence item name (must match the list exactly)",
          "found": true/false,
          "source_section": "Section title where the passage is located",
          "source_quote": "Verbatim quotation from the document (max 200 characters)",
          "relevance_score": 0.0-1.0,
          "is_inadequate": true/false,
          "is_outdated": true/false,
          "reasoning": "Brief explanation of the judgment"
        }}
      ]
    }}
  }}
}}
```

(Optional) Only if the document explicitly states that a clause is excluded / does not apply, add to that clause's object (next to evidence_results):
`"applicability": {{"applicable": false, "reason": "why it is excluded", "quote": "the exclusion statement copied verbatim from the document"}}`.
Missing evidence is never a reason for "not applicable".""",
    "ja": """## 検索タスク

以下の品質文書の中から、{clause_count} 個の規制条項に対応する証拠項目を検索してください。

### 規制条項一覧

{clauses_section}

## 会社文書の内容

**文書番号**: {doc_id}
**文書タイトル**: {doc_title}

{doc_content}

## 回答形式

条項 ID ごとにグループ化した JSON 形式で回答してください：

```json
{{
  "clause_results": {{
    "条項ID": {{
      "evidence_results": [
        {{
          "evidence_name": "証拠項目名（上記リストと完全一致）",
          "found": true/false,
          "source_section": "該当箇所の章節タイトル",
          "source_quote": "原文からの逐語引用（最大200文字）",
          "relevance_score": 0.0-1.0,
          "is_inadequate": true/false,
          "is_outdated": true/false,
          "reasoning": "判断理由の簡潔な説明"
        }}
      ]
    }}
  }}
}}
```

（任意）文書がある条項を除外する／適用しないと明記している場合に限り、その条項のオブジェクト内（evidence_results と同じ階層）に次を追加してください：
`"applicability": {{"applicable": false, "reason": "除外の理由", "quote": "文書中の除外記述の原文（一字一句そのままコピー）"}}`。
証拠が見つからないことは「適用外」の理由になりません。""",
}

# Back-compat aliases
_DOC_SYSTEM_PROMPT = _DOC_SYSTEM_PROMPTS["zh"]
_DOC_USER_PROMPT_TEMPLATE = _DOC_USER_PROMPT_TEMPLATES["zh"]


_CLAUSE_ID_IN_KEY_RE = _re.compile(r"\d+(?:\.\d+)+")


def _parse_doc_gap_scan_response(
    response_text: str,
    rows: list[RowState],
    lang: str = "zh-TW",
    *,
    sent_content: str = "",
) -> tuple[dict[str, list[EvidenceItem]], dict[str, dict], Optional[set[str]]]:
    """Parse a per-document (batch) LLM reply into per-clause evidence items.

    Returns ``(clause_evidence, applicability, answered)``:

    * ``clause_evidence`` — clause_id → EvidenceItems, for EVERY row.  A clause
      the reply does not cover gets ``analysis_failed`` "clause missing"
      filler; when the reply holds no usable JSON every clause gets
      ``analysis_failed`` "parse failed" filler.
    * ``applicability`` — clause_id → code-verified "not applicable" claim
      (see ``_parse_applicability``); only clauses with a claim are present.
    * ``answered`` — clause ids the reply actually covered, or ``None`` when
      the reply could not be parsed at all.
    """
    lk = _lang_key(lang)
    try:
        data = _load_json_block(response_text)
    except ValueError:
        data = None

    blocks: Optional[dict] = None  # reply key → clause object
    if isinstance(data, dict):
        clause_results = data.get("clause_results")
        if isinstance(clause_results, dict):
            blocks = clause_results
        elif isinstance(clause_results, list):
            blocks = {
                str(entry.get("clause_id", "")): entry
                for entry in clause_results
                if isinstance(entry, dict)
            }
        elif isinstance(data.get("evidence_results"), list) and len(rows) == 1:
            # A one-clause batch answered in the per-row format.
            blocks = {rows[0].clause_id: data}

    if blocks is None:
        logger.warning("Per-document gap scan JSON parse failed")
        return (
            {
                row.clause_id: _filler_items(
                    row.expected_evidence,
                    EvidenceStatus.ANALYSIS_FAILED,
                    _PARSE_ERROR_MSGS["parse_failed"][lk],
                )
                for row in rows
            },
            {},
            None,
        )

    # Line reply keys up with the batch's clause ids: exact key first, else the
    # clause number inside the key ("Clause 4.2.4 — Control of documents").  A
    # one-clause batch also accepts a single entry under any key.
    wanted = {row.clause_id for row in rows}
    by_clause: dict[str, Any] = {}
    for key, block in blocks.items():
        key = str(key).strip()
        if key in wanted:
            by_clause.setdefault(key, block)
            continue
        match = _CLAUSE_ID_IN_KEY_RE.search(key)
        if match and match.group(0) in wanted:
            by_clause.setdefault(match.group(0), block)
    if len(rows) == 1 and not by_clause and len(blocks) == 1:
        by_clause[rows[0].clause_id] = next(iter(blocks.values()))

    result: dict[str, list[EvidenceItem]] = {}
    applicability: dict[str, dict] = {}
    answered: set[str] = set()
    for row in rows:
        block = by_clause.get(row.clause_id)
        # A clause counts as answered only with a usable ``evidence_results``
        # LIST (same rule as the per-row parser): ``{"foo": 1}`` or
        # ``{"evidence_results": null}`` must stay a failed, retriable row.
        if not isinstance(block, dict) or not isinstance(block.get("evidence_results"), list):
            result[row.clause_id] = _filler_items(
                row.expected_evidence,
                EvidenceStatus.ANALYSIS_FAILED,
                _PARSE_ERROR_MSGS["clause_missing"][lk],
            )
            continue
        answered.add(row.clause_id)
        result[row.clause_id] = _evidence_items_from_results(
            block.get("evidence_results"), row.expected_evidence, lk
        )
        claim = _parse_applicability(block.get("applicability"), sent_content)
        if claim:
            applicability[row.clause_id] = claim

    return result, applicability, answered


def _sum_usage(total: dict, usage: Any) -> None:
    """Add the numeric token counters of ``usage`` into ``total`` (in place)."""
    if isinstance(usage, dict):
        for key, value in usage.items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                total[key] = total.get(key, 0) + value


def gap_scan_row_result(doc_result: PhaseResult, row: RowState) -> PhaseResult:
    """Per-row view of the document-level result of ``run_gap_scan_document``.

    With one model call per clause, some rows of a document can fail while the
    others succeed, but ``run_gap_scan_document`` returns ONE PhaseResult for
    the whole document.  Its ``output["failed_row_ids"]`` lists the rows that
    got no model answer (call failed, reply unparseable, clause missing from the
    reply, budget exhausted).  This returns a copy of the document result whose
    ``status`` / ``error`` are the row's own:

    * row in ``failed_row_ids`` → FAILED (+ its error) — stays at gap_scan, so
      ``retry_failed_phase1_docs`` re-scans just these rows;
    * any other row (answered, or pre-filtered = not analysed) → COMPLETED.

    A result without ``failed_row_ids`` (unreadable document, crash, results
    written before this change) is returned unchanged.
    """
    output = doc_result.output or {}
    if "failed_row_ids" not in output:
        return doc_result
    data = doc_result.to_dict()
    if row.row_id in output["failed_row_ids"]:
        data["status"] = PhaseStatus.FAILED.value
        data["error"] = (output.get("row_errors") or {}).get(row.row_id) or doc_result.error
    else:
        data["status"] = PhaseStatus.COMPLETED.value
        data["error"] = None
    return PhaseResult.from_dict(data)


# ============================================================
# Per-document Phase execution (PRIMARY)
# ============================================================


def _run_gap_scan_batch(
    *,
    doc_id: str,
    doc_title: str,
    batch_rows: list[RowState],
    batch_index: int,
    batch_count: int,
    total_clause_count: int,
    prefiltered_count: int,
    final_content: str,
    content_info: dict,
    state: PipelineState,
    llm_completion_fn: Callable,
    model: str,
    temperature: float,
    max_tokens: int,
    is_local: bool,
    run_id: str,
    lang: str,
) -> dict:
    """One model call (plus rate-limit retries) for one batch of clauses.

    Writes ``evidence_items`` / ``applicability`` onto the batch's rows, records
    LLM usage in the pipeline budget after every call, and emits the batch's
    SSE events and interaction-log entry.

    Returns a dict with ``status`` ("ok" | "failed" | "budget"), ``error``,
    ``usage`` (summed over attempts), ``model``, ``llm_calls``,
    ``raw_response_length``, ``row_ok`` (row_id → model answered the clause)
    and ``row_error`` (row_id → reason, failed rows only).
    """
    from src.llm_providers import is_llm_error_response, llm_error_message

    lk = _lang_key(lang)
    started = time.time()
    clause_ids = [r.clause_id for r in batch_rows]
    batch_tag = {"batch_index": batch_index, "batch_count": batch_count}
    _err_call_prefix = {
        "zh": "LLM 呼叫失敗",
        "en": "LLM call failed",
        "ja": "LLM 呼び出しに失敗しました",
    }[lk]
    _err_budget = {
        "zh": "LLM token 預算已用盡",
        "en": "LLM token budget exhausted",
        "ja": "LLM トークン予算を使い切りました",
    }[lk]
    _audit_question_label = {"zh": "稽核問題", "en": "Audit Question", "ja": "監査質問"}[lk]
    _evidence_to_search_label = {
        "zh": "待搜尋證據",
        "en": "Evidence to search",
        "ja": "検索対象の証拠",
    }[lk]

    # Build the prompt for this batch only (same template / reply format as
    # the former one-call-per-document scan).
    clauses_parts = []
    for i, row in enumerate(batch_rows, 1):
        ev_text = "\n".join(f"   {j}. {ev}" for j, ev in enumerate(row.expected_evidence, 1))
        clauses_parts.append(
            f"{i}. **{row.clause_id}** — {row.clause_title}\n"
            f"   {_audit_question_label}: {row.audit_question}\n"
            f"   {_evidence_to_search_label}:\n{ev_text}"
        )
    user_prompt = _DOC_USER_PROMPT_TEMPLATES[lk].format(
        clause_count=len(batch_rows),
        clauses_section="\n\n".join(clauses_parts),
        doc_id=doc_id,
        doc_title=doc_title,
        doc_content=final_content,
    )
    messages = [
        {"role": "system", "content": _DOC_SYSTEM_PROMPTS[lk]},
        {"role": "user", "content": user_prompt},
    ]

    # Localized conversation summaries (live report page + interaction log)
    _ids = ", ".join(clause_ids)
    if lk == "ja":
        _question_summary = f"文書「{doc_title}」({doc_id}) 内で、ISO 13485 条項 {_ids} に対する適合性証拠を検索してください"
        if batch_count > 1:
            _question_summary += f"（バッチ {batch_index}/{batch_count}）"
        if prefiltered_count:
            _question_summary += f"（全 {total_clause_count} 条項中、{prefiltered_count} 条項は事前フィルタにより未分析）"
        _question_summary += "。"
    elif lk == "en":
        _question_summary = (
            f"Please search document \"{doc_title}\" ({doc_id}) for compliance evidence "
            f"covering ISO 13485 clause(s) {_ids}"
        )
        if batch_count > 1:
            _question_summary += f" (batch {batch_index}/{batch_count})"
        if prefiltered_count:
            _question_summary += (
                f" ({total_clause_count} clauses in total; {prefiltered_count} not analysed "
                f"because of the pre-filter)"
            )
        _question_summary += "."
    else:
        _question_summary = f"請在文件「{doc_title}」({doc_id}) 中搜尋 ISO 13485 條款 {_ids} 的合規證據"
        if batch_count > 1:
            _question_summary += f"（第 {batch_index}/{batch_count} 批）"
        if prefiltered_count:
            _question_summary += f"（共 {total_clause_count} 條款，{prefiltered_count} 條因預篩選未分析）"
        _question_summary += "。"

    def _log_interaction(answer: str, llm_model: str, usage: dict, evidence_summary: dict) -> None:
        if not run_id:
            return
        try:
            from src.database.interaction_log import get_interaction_log

            get_interaction_log(run_id).log_interaction(
                phase="gap_scan",
                phase_label="Phase 1 - Gap Scan",
                doc_id=doc_id,
                doc_title=doc_title,
                clause_id=clause_ids[0] if len(clause_ids) == 1 else "",
                clause_title=batch_rows[0].clause_title if len(batch_rows) == 1 else "",
                system_prompt=_DOC_SYSTEM_PROMPTS[lk],
                user_prompt=_question_summary,
                llm_response=answer,
                model=llm_model,
                usage=usage,
                duration_seconds=round(time.time() - started, 2),
                extra={
                    "clause_ids": clause_ids,
                    "evidence_summary": evidence_summary,
                    **batch_tag,
                    **content_info,
                },
            )
        except Exception:
            pass

    usage_total: dict = {}
    llm_calls = 0

    def _fail(status: str, reason: str, error: str, llm_model: str, extra_event: Optional[dict] = None) -> dict:
        """Mark every row of the batch as not judged and report the failure."""
        for row in batch_rows:
            row.evidence_items = [
                item.to_dict()
                for item in _filler_items(row.expected_evidence, EvidenceStatus.ANALYSIS_FAILED, reason)
            ]
            row.applicability = None
        _emit_pipeline_event(
            run_id,
            {
                "type": "phase_1_error",
                "phase": "gap_scan",
                "doc_id": doc_id,
                "doc_title": doc_title,
                "clause_ids": clause_ids,
                "error": error[:500],
                **batch_tag,
                **(extra_event or {}),
            },
        )
        if llm_calls:
            _log_interaction(error, llm_model, usage_total, {"analysis_failed": sum(len(r.expected_evidence) for r in batch_rows)})
        return {
            "status": status,
            "error": error,
            "usage": usage_total,
            "model": llm_model,
            "llm_calls": llm_calls,
            "raw_response_length": 0,
            "row_ok": {row.row_id: False for row in batch_rows},
            "row_error": {row.row_id: error for row in batch_rows},
        }

    # SSE: emit before the LLM call
    _emit_pipeline_event(
        run_id,
        {
            "type": "phase_1_start",
            "phase": "gap_scan",
            "doc_id": doc_id,
            "doc_title": doc_title,
            "clause_ids": clause_ids,
            "clause_count": len(batch_rows),
            "prompt_preview": user_prompt[:500],
            **batch_tag,
            **content_info,
        },
    )

    # Call LLM with retry for rate limit / transient errors
    response = None
    last_error = ""
    budget_hit = False
    _retry_waits = [60, 90, 120]  # seconds to wait on rate limit
    for _wait in [0] + _retry_waits:
        if _wait:
            time.sleep(_wait)
            if state.get_budget().exceeded:
                budget_hit = True
                break
        # For cloud providers, honour remaining time budget as per-call timeout.
        # For local providers, pass no timeout (永久 — user requirement).
        _budget_timeout_kwargs: dict = {}
        if not is_local:
            _remaining = state.get_budget().remaining_seconds
            if _remaining != float("inf") and _remaining > 10:
                _budget_timeout_kwargs = {"timeout": min(180, int(_remaining))}
        response = llm_completion_fn(
            messages=messages,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            stream=False,
            **_budget_timeout_kwargs,
        )
        llm_calls += 1
        if not isinstance(response, dict):
            response = None
        usage = (response or {}).get("usage") or {}
        _sum_usage(usage_total, usage)
        # Record atomically: other documents are scanned in parallel threads
        # and record their own usage (a separate get → record → update lost
        # whichever update came first).
        state.record_llm_usage(usage)
        if not is_llm_error_response(response):
            break
        last_error = llm_error_message(response)[:300]
        is_rate_limit = "rate_limit" in last_error.lower() or "429" in last_error
        # Connection errors on local providers are handled by llm_providers
        # (_wait_for_local_service_ready + one retry inside completion()).
        # If we still got [ERROR] after that reconnect cycle, no further
        # outer retry will help — break immediately.
        if not is_rate_limit:
            break  # non-rate-limit error — no point retrying

    llm_model = response.get("model", model) if response else model

    if is_llm_error_response(response):
        if budget_hit:
            return _fail(
                "budget",
                _PARSE_ERROR_MSGS["budget_exhausted"][lk],
                _err_budget,
                llm_model,
                {"budget_exhausted": True},
            )
        error_detail = (last_error or llm_error_message(response))[:200]
        return _fail(
            "failed",
            f"{_PARSE_ERROR_MSGS['llm_call_failed'][lk]}: {error_detail}",
            f"{_err_call_prefix}: {error_detail}",
            llm_model,
        )

    response_text = response.get("content") or ""

    clause_evidence, applicability, answered = _parse_doc_gap_scan_response(
        response_text, batch_rows, lang=lang, sent_content=final_content
    )
    if not answered:
        # Unparseable reply, or a reply that covers none of the batch's clauses.
        reason_key = "parse_failed" if answered is None else "clause_missing"
        return _fail(
            "failed",
            _PARSE_ERROR_MSGS[reason_key][lk],
            _PARSE_ERROR_MSGS[reason_key][lk],
            llm_model,
            {"llm_response": response_text[:2000]},
        )

    # Distribute results back to the batch's rows
    row_ok: dict[str, bool] = {}
    row_error: dict[str, str] = {}
    batch_items: list[EvidenceItem] = []
    clause_details = []
    for row in batch_rows:
        items = clause_evidence[row.clause_id]
        row.evidence_items = [item.to_dict() for item in items]
        row.applicability = applicability.get(row.clause_id)
        row_ok[row.row_id] = row.clause_id in answered
        if not row_ok[row.row_id]:
            row_error[row.row_id] = _PARSE_ERROR_MSGS["clause_missing"][lk]
        batch_items.extend(items)
        detail = {"clause_id": row.clause_id, **_evidence_counts(items)}
        if row.applicability:
            detail["applicability"] = row.applicability
        clause_details.append(detail)
    counts = _evidence_counts(batch_items)
    evidence_summary = {
        "found": counts["found"],
        "not_found": counts["not_found"],
        "inadequate": counts["inadequate"],
        "analysis_failed": counts["analysis_failed"],
    }

    # SSE: emit after the LLM call
    _emit_pipeline_event(
        run_id,
        {
            "type": "phase_1_result",
            "phase": "gap_scan",
            "doc_id": doc_id,
            "doc_title": doc_title,
            "clause_ids": clause_ids,
            "llm_response": response_text[:2000],
            "evidence_summary": evidence_summary,
            "usage": usage_total,
            **batch_tag,
        },
    )

    if lk == "ja":
        _answer_summary = (
            f"スキャン完了：{len(batch_rows)} 条項、発見 {counts['found']} 件 ✅、"
            f"未発見 {counts['not_found']} 件 ❌"
            + (f"、不十分 {counts['inadequate']} 件 ⚠️" if counts["inadequate"] else "")
            + (f"、分析失敗 {counts['analysis_failed']} 件 ⬜" if counts["analysis_failed"] else "")
            + "。"
        )
    elif lk == "en":
        _answer_summary = (
            f"Scan complete: {len(batch_rows)} clause(s), found {counts['found']} ✅, "
            f"not found {counts['not_found']} ❌"
            + (f", inadequate: {counts['inadequate']} ⚠️" if counts["inadequate"] else "")
            + (f", analysis failed: {counts['analysis_failed']} ⬜" if counts["analysis_failed"] else "")
            + "."
        )
    else:
        _answer_summary = (
            f"掃描完成：{len(batch_rows)} 條款，找到 {counts['found']} 項 ✅、"
            f"未找到 {counts['not_found']} 項 ❌"
            + (f"、不充分 {counts['inadequate']} 項 ⚠️" if counts["inadequate"] else "")
            + (f"、分析失敗 {counts['analysis_failed']} 項 ⬜" if counts["analysis_failed"] else "")
            + "。"
        )

    # SSE: conversation-style event for human-readable display
    _emit_pipeline_event(
        run_id,
        {
            "type": "phase_1_conversation",
            "doc_id": doc_id,
            "clause_ids": clause_ids,
            "question_summary": _question_summary,
            "answer_summary": _answer_summary,
            "details": {"clauses": clause_details},
            **batch_tag,
        },
    )

    # Interaction log: human-readable summaries instead of the raw JSON blob
    _log_interaction(_answer_summary, llm_model, usage_total, evidence_summary)

    return {
        "status": "ok",
        "error": None,
        "usage": usage_total,
        "model": llm_model,
        "llm_calls": llm_calls,
        "raw_response_length": len(response_text),
        "row_ok": row_ok,
        "row_error": row_error,
    }


def run_gap_scan_document(
    doc_id: str,
    rows: list[RowState],
    state: PipelineState,
    llm_completion_fn: Callable,
    model: str = "default",
    temperature: float = 0.1,
    max_tokens: int = 8192,
    run_id: str = "",
    lang: str = "zh-TW",
) -> PhaseResult:
    """Execute Phase 1 gap scan for the clauses of one document.

    The rows are scanned in batches of ``config.GAP_SCAN_CLAUSES_PER_CALL``
    clauses, one model call per batch (0 = all clauses in one call).  The
    document text sent is capped at ``config.GAP_SCAN_MAX_CONTENT_CHARS``; a
    cut is recorded in the output (``content_truncated`` …), never silent.
    The keyword pre-filter only runs when ``config.GAP_SCAN_KEYWORD_PREFILTER``
    is on, and the rows it drops are labelled "not analysed".

    A failed batch (LLM error after retries, unparseable reply, budget
    exhausted) marks only its own rows ``analysis_failed``; the scan goes on
    with the next batch.

    Status of the returned (document-level) PhaseResult:
      * COMPLETED — at least one scanned row got a model answer, or nothing
        had to be scanned (every row pre-filtered);
      * FAILED — no scanned row got a model answer (every batch failed, or
        the budget was exhausted before the first call), or the document
        could not be read.
    The per-row outcome is in ``output["failed_row_ids"]`` / ``["row_errors"]``;
    ``gap_scan_row_result()`` turns it into each row's own PhaseResult.

    Args:
        doc_id: Document ID
        rows: All RowState objects for this document
        state: Pipeline state (for budget tracking)
        llm_completion_fn: LLM completion function (returns dict)
        model: LLM model name
        temperature: LLM temperature
        max_tokens: Max tokens for response
        run_id: Pipeline run ID for SSE emission

    Returns:
        PhaseResult with per-clause evidence breakdown
    """
    phase_result = PhaseResult(
        phase=Phase.GAP_SCAN.value,
        started_at=time.time(),
    )

    try:
        lk = _lang_key(lang)
        _err_read = {
            "zh": f"無法讀取文件 {doc_id}",
            "en": f"Could not read document {doc_id}",
            "ja": f"文書 {doc_id} を読み込めません",
        }[lk]
        _err_budget = {
            "zh": "LLM token 預算已用盡",
            "en": "LLM token budget exhausted",
            "ja": "LLM トークン予算を使い切りました",
        }[lk]
        _note_all_skipped = {
            "zh": "全部條款均被預篩選排除（未分析）",
            "en": "All clauses were excluded by pre-filtering (not analysed)",
            "ja": "すべての条項が事前フィルタで除外されました（未分析）",
        }[lk]

        # Get document content (once for all clauses)
        from src.services.markdown_store_service import MarkdownStoreService

        service = MarkdownStoreService()
        doc_result = service.get_document(doc_id)

        if not doc_result or not doc_result.get("success"):
            phase_result.status = PhaseStatus.FAILED.value
            phase_result.error = _err_read
            phase_result.completed_at = time.time()
            return phase_result

        doc_content = doc_result.get("content", "") or ""
        doc_title = rows[0].doc_title if rows else doc_id
        max_content_chars = _cfg.GAP_SCAN_MAX_CONTENT_CHARS
        final_content = doc_content[:max_content_chars]
        content_info = _content_limit_info(doc_content, len(final_content), max_content_chars)
        if content_info["content_truncated"]:
            logger.warning(
                "Phase 1 gap scan: document %s has %d chars; only the first %d were sent to the model",
                doc_id, len(doc_content), max_content_chars,
            )

        # Applicability always reflects the latest scan of the row.
        for row in rows:
            row.applicability = None

        # --- Optional keyword pre-filter (off by default) ---
        prefilter_applied = bool(_cfg.GAP_SCAN_KEYWORD_PREFILTER)
        if prefilter_applied:
            relevant_id_set = set(
                filter_relevant_clauses(
                    doc_id=doc_id,
                    doc_title=doc_title,
                    doc_content=doc_content,
                    rows=rows,
                    llm_completion_fn=llm_completion_fn,
                    model=model,
                    lang=lang,
                    state=state,
                )
            )
            scan_rows = [r for r in rows if r.clause_id in relevant_id_set]
            skipped_rows = [r for r in rows if r.clause_id not in relevant_id_set]
            # Never shown to the model → "not analysed", never "not found".
            for row in skipped_rows:
                row.evidence_items = [
                    item.to_dict()
                    for item in _filler_items(
                        row.expected_evidence,
                        EvidenceStatus.NOT_ANALYZED,
                        _PARSE_ERROR_MSGS["not_analyzed_prefilter"][lk],
                    )
                ]
            _emit_pipeline_event(
                run_id,
                {
                    "type": "phase_1_filter",
                    "doc_id": doc_id,
                    "total_clauses": len(rows),
                    "scan_clauses": len(scan_rows),
                    "skipped_clauses": len(skipped_rows),
                    "skipped_ids": [r.clause_id for r in skipped_rows],
                },
            )
        else:
            scan_rows, skipped_rows = list(rows), []

        clauses_per_call = _cfg.GAP_SCAN_CLAUSES_PER_CALL
        batch_size = clauses_per_call if clauses_per_call > 0 else max(1, len(scan_rows))
        batches = [scan_rows[i : i + batch_size] for i in range(0, len(scan_rows), batch_size)]

        failed_rows: list[RowState] = []
        row_errors: dict[str, str] = {}
        batch_errors: list[dict] = []
        usage_total: dict = {}
        llm_model = model
        llm_calls = 0
        raw_response_length = 0
        batches_succeeded = 0
        budget_exhausted = False

        _is_local = False
        if batches:
            # Register run_id on this thread so _wait_for_local_service_ready can
            # emit llm_reconnecting SSE events to the correct HTML viewer.
            if run_id:
                try:
                    from src.llm_providers import set_llm_run_context
                    set_llm_run_context(run_id)
                except Exception:
                    pass

            try:
                _mgr = getattr(llm_completion_fn, "__self__", None)
                if _mgr and hasattr(_mgr, "current_provider"):
                    _is_local = _mgr.current_provider.get("is_local", False)
            except Exception:
                pass

        for batch_index, batch_rows in enumerate(batches, 1):
            # Budget check before every call.  Once exhausted, stop cleanly:
            # the rows not scanned yet are "analysis failed", not "not found".
            if state.get_budget().exceeded:
                pending = [r for b in batches[batch_index - 1 :] for r in b]
                for row in pending:
                    row.evidence_items = [
                        item.to_dict()
                        for item in _filler_items(
                            row.expected_evidence,
                            EvidenceStatus.ANALYSIS_FAILED,
                            _PARSE_ERROR_MSGS["budget_exhausted"][lk],
                        )
                    ]
                    failed_rows.append(row)
                    row_errors[row.row_id] = _err_budget
                budget_exhausted = True
                pending_ids = [r.clause_id for r in pending]
                batch_errors.append(
                    {"batch_index": batch_index, "clause_ids": pending_ids, "error": _err_budget}
                )
                logger.warning(
                    "Phase 1 gap scan: LLM budget exhausted in document %s — %d clause(s) not scanned",
                    doc_id, len(pending),
                )
                _emit_pipeline_event(
                    run_id,
                    {
                        "type": "phase_1_error",
                        "phase": "gap_scan",
                        "doc_id": doc_id,
                        "doc_title": doc_title,
                        "clause_ids": pending_ids,
                        "error": _err_budget,
                        "budget_exhausted": True,
                        "batch_index": batch_index,
                        "batch_count": len(batches),
                    },
                )
                break

            outcome = _run_gap_scan_batch(
                doc_id=doc_id,
                doc_title=doc_title,
                batch_rows=batch_rows,
                batch_index=batch_index,
                batch_count=len(batches),
                total_clause_count=len(rows),
                prefiltered_count=len(skipped_rows),
                final_content=final_content,
                content_info=content_info,
                state=state,
                llm_completion_fn=llm_completion_fn,
                model=model,
                temperature=temperature,
                max_tokens=max_tokens,
                is_local=_is_local,
                run_id=run_id,
                lang=lang,
            )
            _sum_usage(usage_total, outcome["usage"])
            llm_calls += outcome["llm_calls"]
            raw_response_length += outcome["raw_response_length"]
            if outcome["status"] == "ok":
                batches_succeeded += 1
                llm_model = outcome["model"] or llm_model
            else:
                batch_errors.append(
                    {
                        "batch_index": batch_index,
                        "clause_ids": [r.clause_id for r in batch_rows],
                        "error": outcome["error"],
                    }
                )
                if outcome["status"] == "budget":
                    budget_exhausted = True
            for row in batch_rows:
                if not outcome["row_ok"].get(row.row_id):
                    failed_rows.append(row)
                    row_errors[row.row_id] = outcome["row_error"].get(row.row_id) or outcome["error"] or ""

        # --- Aggregate ---
        all_items = [EvidenceItem.from_dict(e) for r in rows for e in r.evidence_items]
        counts = _evidence_counts(all_items)
        claims = [r.applicability for r in rows if r.applicability]
        answered_rows = len(scan_rows) - len(failed_rows)

        phase_result.output = {
            "doc_id": doc_id,
            "clause_count": len(rows),
            "scan_clause_count": len(scan_rows),
            "skipped_clause_count": len(skipped_rows),
            "prefilter_applied": prefilter_applied,
            "total_found": counts["found"],
            "total_not_found": counts["not_found"],
            "total_inadequate": counts["inadequate"],
            "total_not_analyzed": counts["not_analyzed"],
            "total_analysis_failed": counts["analysis_failed"],
            "raw_response_length": raw_response_length,
            "clauses_per_call": clauses_per_call,
            "batch_count": len(batches),
            "batches_succeeded": batches_succeeded,
            "batches_failed": len(batch_errors),
            "llm_calls": llm_calls,
            "budget_exhausted": budget_exhausted,
            "batch_errors": batch_errors,
            "failed_row_ids": [r.row_id for r in failed_rows],
            "failed_clause_ids": [r.clause_id for r in failed_rows],
            "row_errors": row_errors,
            "not_analyzed_clause_ids": [r.clause_id for r in skipped_rows],
            "applicability_claims": len(claims),
            "applicability_verified": sum(1 for c in claims if c.get("verified")),
            **content_info,
        }
        if not scan_rows:
            phase_result.output["note"] = _note_all_skipped

        if scan_rows and answered_rows <= 0:
            # Every failed row comes with a batch error (an "ok" batch has at
            # least one answered clause).
            phase_result.status = PhaseStatus.FAILED.value
            phase_result.error = batch_errors[0]["error"] if batch_errors else None
        else:
            phase_result.status = PhaseStatus.COMPLETED.value
        phase_result.llm_usage = usage_total
        phase_result.llm_model = llm_model

    except Exception as e:
        phase_result.status = PhaseStatus.FAILED.value
        phase_result.error = str(e)
        _emit_pipeline_event(
            run_id,
            {
                "type": "phase_1_error",
                "phase": "gap_scan",
                "doc_id": doc_id,
                "error": str(e)[:500],
            },
        )

    phase_result.completed_at = time.time()
    return phase_result
