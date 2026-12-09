"""
AI-QMS — Phase 4: Remediation Suggestions
==========================================

LLM call #3 — Only invoked for findings (verdict partial / non-compliance).

The LLM receives:
  - The gap analysis results (what's missing/inadequate)
  - The regulation clause text (from crawled data)
  - The audit question and expected evidence

Output: Specific remediation suggestions citing regulation text,
        with priority and actionable steps.

SKIPPED (no model call) for every verdict in ``Verdict.LLM_SKIP``:
  - full_compliance   → no gaps to fix;
  - insufficient_data → there is no finding to fix; the row gets a short
                        localized note telling the user what to do instead
                        (provide the document / re-run the analysis);
  - not_applicable    → nothing to do; a short note says so.
"""

from __future__ import annotations

import json
import re
import time
from typing import Optional

from src.analysis.checklist_verifier import (
    _clause_key_map,
    _lookup_clause_id,
    _match_clause_key,
)
from src.analysis.risk_matrix import EvidenceStatus, Verdict, VerdictBasis
from src.analysis.state import (
    Phase,
    PhaseStatus,
    PhaseResult,
    EvidenceItem,
    RowState,
    PipelineState,
)
from src.llm_providers import is_llm_error_response


__all__ = [
    "run_remediation_row",
    "run_remediation_document",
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


# ============================================================
# Notes for rows that are not findings (no model call)
# ============================================================

# Keyed by verdict_basis for "insufficient_data" rows (fallback: "default"),
# plus one note for "not_applicable".  Shown in place of a remediation
# suggestion: an unassessed row has no finding, so there is nothing to "fix" —
# the user is told what to do to obtain a judgement.
_UNASSESSED_NOTES: dict[str, dict[str, str]] = {
    "zh": {
        VerdictBasis.NO_CONTENT: "資料不足：文件不存在、已作廢或內容為空，無法判定。請上傳或更新此文件的有效版本後重新分析。",
        VerdictBasis.CONVERSION_LOSS: "資料不足：文件轉檔後內容大量遺失，缺少證據不代表不符合。請上傳可正確轉換的檔案（例如原始文字版 Word／PDF），再重新分析此條款。",
        VerdictBasis.BLANK_TEMPLATE: "資料不足：文件為空白表單／範本，沒有可供判定的填寫內容。請提供規定此要求的程序文件或已填寫的紀錄，再重新分析。",
        VerdictBasis.ANALYSIS_FAILED: "資料不足：模型呼叫或回應解析失敗，此條款未能判定。請確認模型連線正常後重新執行此列的分析。",
        "default": "資料不足：此條款未經模型分析，無法判定。請重新執行此列的分析。",
        Verdict.NOT_APPLICABLE: "不適用：文件已明載此條款不適用（排除聲明已於內文核對），無需改善行動。請確認品質手冊（4.2.2）已記載排除理由。",
    },
    "en": {
        VerdictBasis.NO_CONTENT: "Insufficient data: the document is missing, obsolete or empty, so this clause cannot be judged. Upload or update a valid version of the document and re-run the analysis.",
        VerdictBasis.CONVERSION_LOSS: "Insufficient data: most of the document was lost in conversion; missing evidence does not prove non-compliance. Upload a file that converts correctly (e.g. the original text-based Word/PDF) and re-run the analysis for this clause.",
        VerdictBasis.BLANK_TEMPLATE: "Insufficient data: the document is a blank form/template with no filled-in content to judge. Provide the procedure that defines this requirement or a completed record, then re-run the analysis.",
        VerdictBasis.ANALYSIS_FAILED: "Insufficient data: the model call or response parsing failed, so this clause was not judged. Check the model connection and re-run the analysis for this row.",
        "default": "Insufficient data: this clause was not analysed by the model, so it cannot be judged. Re-run the analysis for this row.",
        Verdict.NOT_APPLICABLE: "Not applicable: the document states that this clause does not apply (exclusion statement verified in the text). No remediation is needed; make sure the quality manual (4.2.2) records the justification.",
    },
    "ja": {
        VerdictBasis.NO_CONTENT: "データ不足：文書が存在しない、廃止済み、または内容が空のため、この条項は判定できません。有効な版の文書をアップロード／更新してから再分析してください。",
        VerdictBasis.CONVERSION_LOSS: "データ不足：変換時に文書内容の大部分が失われました。証拠の欠如は不適合を意味しません。正しく変換できるファイル（元のテキスト形式の Word／PDF など）をアップロードし、この条項を再分析してください。",
        VerdictBasis.BLANK_TEMPLATE: "データ不足：文書は未記入の様式／テンプレートで、判定できる記入内容がありません。この要求事項を定める手順書または記入済みの記録を提供し、再分析してください。",
        VerdictBasis.ANALYSIS_FAILED: "データ不足：モデル呼び出しまたは応答の解析に失敗したため、この条項は判定されていません。モデルの接続を確認し、この行の分析を再実行してください。",
        "default": "データ不足：この条項はモデルで分析されておらず、判定できません。この行の分析を再実行してください。",
        Verdict.NOT_APPLICABLE: "適用外：文書にこの条項が適用外である旨が明記されています（除外記述を本文で確認済み）。是正処置は不要です。品質マニュアル（4.2.2）に除外の正当性が記載されていることを確認してください。",
    },
}


def _unassessed_note(row_state: RowState, lk: str) -> Optional[str]:
    """Localized note for an insufficient-data / not-applicable row, else None."""
    notes = _UNASSESSED_NOTES.get(lk, _UNASSESSED_NOTES["en"])
    if row_state.verdict == Verdict.NOT_APPLICABLE:
        return notes[Verdict.NOT_APPLICABLE]
    if row_state.verdict == Verdict.INSUFFICIENT_DATA:
        return notes.get(row_state.verdict_basis or "", notes["default"])
    return None


def _is_unassessed_item(item: EvidenceItem) -> bool:
    """True for a filler item the gap scan never judged (not "missing")."""
    return (not item.found) and item.analysis_status in EvidenceStatus.UNASSESSED


_SYSTEM_PROMPTS: dict[str, str] = {
    "zh": """你是品質管理系統改善建議助手。你的任務是根據差距分析結果，提供具體的品質文件改善建議。

嚴格規則：
1. 每項建議必須引用對應的法規條文原文作為依據。
2. 建議必須具體可執行，包含「修改哪份文件」「修改哪個段落」「建議修改方向」。
3. 不提供模糊的方向性建議（如「應加強管理」），每項都要可操作。
4. 如果法規條文不可用，以稽核問題本身作為改善依據。
5. 回答必須使用指定的 JSON 格式。
6. 【內容完整性】每條建議（suggestions[]）的 action 及 example_content 字段最多 2000 字，詳細說明修改步驟與具體範例內容；summary 最多 500 字；每條輸出上限 10000 字（中文）或 10000 words（英文），確保建議內容完整不截斷。""",
    "en": """You are a Quality Management System improvement recommendation assistant. Your task is to provide specific, actionable document improvement recommendations based on gap analysis results.

Strict Rules:
1. Each recommendation must cite the corresponding regulatory text as its basis.
2. Recommendations must be specific and actionable: include "which document to modify", "which section to modify", "recommended direction of change".
3. Do not provide vague directional recommendations (e.g., "strengthen management") — every item must be operable.
4. If regulatory text is unavailable, use the audit question itself as the improvement basis.
5. Respond in the specified JSON format.
6. [Content Completeness] Each recommendation's action and example_content fields up to 2000 words each; summary up to 500 words; each item output limit 10000 words. Do not truncate.""",
    "ja": """あなたは品質マネジメントシステム改善提案アシスタントです。ギャップ分析結果に基づき、具体的で実行可能な文書改善提案を提供することが任務です。

厳格なルール：
1. 各提案は対応する規制条文を根拠として引用しなければならない。
2. 提案は具体的で実行可能であること：「どの文書を修正するか」「どのセクションを修正するか」「推奨変更方向」を含む。
3. 曖昧な方向性の提案（例：「管理を強化する」）は提供しない。各項目は実行可能でなければならない。
4. 規制テキストが利用できない場合、監査質問自体を改善の根拠として使用する。
5. 指定されたJSON形式で回答する。
6. 【コンテンツの完全性】各提案のactionとexample_contentフィールドはそれぞれ最大2000語；summaryは最大500語；各項目の出力上限は10000語。切り捨てないこと。""",
}

# Backward-compatible alias removed — language is routed via _SYSTEM_PROMPTS[lk] at call site.
# _SYSTEM_PROMPT = _SYSTEM_PROMPTS["zh"]

_USER_PROMPT_TEMPLATES: dict[str, str] = {
    "zh": """## 改善建議任務

**法規條款**: {clause_id} — {clause_title}
**稽核問題**: {audit_question}
**風險等級**: {risk_level}
**差距類型**: {gap_severity}

## 差距分析結果

{gap_analysis_section}

## 法規參考資料（如有）

{regulation_text}

## 公司文件資訊

**文件編號**: {doc_id}
**文件標題**: {doc_title}

## 回答格式

請以 JSON 格式回答（每條建議的 action 和 example_content 上限 2000 字，summary 上限 500 字，確保內容完整）：

```json
{{
  "remediation": {{
    "summary": "改善方向總述（上限 500 字）：概述本文件的整體合規落差及改善優先序",
    "priority": "high" | "medium" | "low",
    "suggestions": [
      {{
        "action": "具體修改動作（上限 2000 字）：詳述（1）需修改的確切段落或新增的章節，（2）修改的具體步驟及負責角色，（3）修改後應達到的合規標準，（4）驗證改善成效的方法。不得截斷。",
        "target_section": "建議修改的文件段落/章節（含文件編號、章節號碼及現有標題）",
        "regulation_basis": "法規依據（引用 ISO 13485:2016 條款編號、條文原文及所有適用子條款）",
        "example_content": "建議新增或修改的內容範例（上限 2000 字）：提供可直接複製使用的完整文字範本，包含必要的欄位、記錄格式或程序步驟，反映法規實質要求，不得截斷。"
      }}
    ],
    "regulation_citation": "最相關的法規條文完整引用（含所有子條款原文）"
  }}
}}
```""",
    "en": """## Improvement Recommendation Task

**Regulatory Clause**: {clause_id} — {clause_title}
**Audit Question**: {audit_question}
**Risk Level**: {risk_level}
**Gap Type**: {gap_severity}

## Gap Analysis Results

{gap_analysis_section}

## Regulatory Reference (if available)

{regulation_text}

## Company Document Information

**Document ID**: {doc_id}
**Document Title**: {doc_title}

## Response Format

Please respond in JSON format (action and example_content up to 2000 words each, summary up to 500 words):

```json
{{
  "remediation": {{
    "summary": "Overall improvement direction (up to 500 words): summarize compliance gaps and improvement priorities",
    "priority": "high" | "medium" | "low",
    "suggestions": [
      {{
        "action": "Specific modification action (up to 2000 words): detail (1) exact paragraph or section to modify/add, (2) specific steps and responsible roles, (3) compliance standard to achieve, (4) method to verify improvement. Do not truncate.",
        "target_section": "Recommended section to modify (include document ID, section number, current title)",
        "regulation_basis": "Regulatory basis (cite ISO 13485:2016 clause number, text, and all applicable sub-clauses)",
        "example_content": "Recommended content example (up to 2000 words): complete text template ready to use, including necessary fields, record formats, or procedure steps. Do not truncate."
      }}
    ],
    "regulation_citation": "Most relevant regulatory text complete citation (including all sub-clause text)"
  }}
}}
```""",
    "ja": """## 改善提案タスク

**規制条項**: {clause_id} — {clause_title}
**監査質問**: {audit_question}
**リスクレベル**: {risk_level}
**ギャップタイプ**: {gap_severity}

## ギャップ分析結果

{gap_analysis_section}

## 規制参照資料（利用可能な場合）

{regulation_text}

## 会社文書情報

**文書番号**: {doc_id}
**文書タイトル**: {doc_title}

## 回答形式

JSON形式で回答してください（actionとexample_contentは各最大2000語、summaryは最大500語）：

```json
{{
  "remediation": {{
    "summary": "改善方向の概要（最大500語）：文書の全体的なコンプライアンスギャップと改善優先順位",
    "priority": "high" | "medium" | "low",
    "suggestions": [
      {{
        "action": "具体的な修正アクション（最大2000語）：（1）修正または追加する正確な段落またはセクション、（2）具体的な手順と責任者、（3）達成すべきコンプライアンス基準、（4）改善効果の検証方法。切り捨てないこと。",
        "target_section": "修正推奨セクション（文書番号、セクション番号、現在のタイトルを含む）",
        "regulation_basis": "規制根拠（ISO 13485:2016条項番号、テキスト、適用されるすべてのサブ条項を引用）",
        "example_content": "推奨コンテンツ例（最大2000語）：直接使用可能な完全なテキストテンプレート（必要なフィールド、記録形式、または手順ステップを含む）。切り捨てないこと。"
      }}
    ],
    "regulation_citation": "最も関連性の高い規制テキストの完全引用（すべてのサブ条項テキストを含む）"
  }}
}}
```""",
}

# Backward-compatible alias
_USER_PROMPT_TEMPLATE = _USER_PROMPT_TEMPLATES["zh"]


# ============================================================
# Gap analysis section headers (bilingual)
# ============================================================

_GAP_SECTION_HEADERS: dict[str, dict[str, str]] = {
    "zh": {
        "not_found": "### 未找到的證據項目",
        "inadequate": "\n### 內容不充分的證據項目",
        "outdated": "\n### 版本過期的項目",
        "reason": "原因",
        "current_content": "現有內容",
        "no_quote": "無引用",
        "inadequate_reason": "不足原因",
        "source": "出處",
        "unknown": "未知",
        "none_explained": "未說明",
        "empty_notice": "（無具體差距項目，但整體判定為非完全符合）",
        "not_analyzed": "\n### 未分析的項目（模型未判定，不代表缺少證據，請勿針對其提出改善）",
    },
    "en": {
        "not_found": "### Evidence Items Not Found",
        "inadequate": "\n### Evidence Items with Insufficient Content",
        "outdated": "\n### Outdated Version Items",
        "reason": "Reason",
        "current_content": "Current content",
        "no_quote": "No quote",
        "inadequate_reason": "Inadequacy reason",
        "source": "Source",
        "unknown": "Unknown",
        "none_explained": "Not explained",
        "empty_notice": "(No specific gap items, but overall verdict is not full compliance)",
        "not_analyzed": "\n### Items Not Analysed (never judged by the model — not missing evidence; do not write remediation for them)",
    },
    "ja": {
        "not_found": "### 見つからなかった証拠項目",
        "inadequate": "\n### 内容が不十分な証拠項目",
        "outdated": "\n### バージョンが古い項目",
        "reason": "理由",
        "current_content": "現在の内容",
        "no_quote": "引用なし",
        "inadequate_reason": "不十分な理由",
        "source": "出典",
        "unknown": "不明",
        "none_explained": "説明なし",
        "empty_notice": "（具体的なギャップ項目はないが、全体判定は完全適合ではない）",
        "not_analyzed": "\n### 未分析の項目（モデルが判定しておらず、証拠の欠如ではありません。改善提案の対象にしないこと）",
    },
}


def _build_gap_analysis_section(
    evidence_items: list[EvidenceItem],
    verdict: str,
    lang: str = "zh-TW",
) -> str:
    """Format gap analysis results for the remediation prompt."""
    lk = _lang_key(lang)
    h = _GAP_SECTION_HEADERS[lk]
    parts = []

    # Group by status.  Filler items the gap scan never judged are NOT "not
    # found" — they are listed separately so the model does not write a fix
    # for evidence nobody looked for.
    not_found = [
        e for e in evidence_items if not e.found and not _is_unassessed_item(e)
    ]
    not_analyzed = [e for e in evidence_items if _is_unassessed_item(e)]
    inadequate = [e for e in evidence_items if e.found and e.is_inadequate]
    outdated = [e for e in evidence_items if e.found and e.is_outdated]

    if not_found:
        parts.append(h["not_found"])
        for item in not_found:
            parts.append(
                f"- **{item.evidence_name}**\n  {h['reason']}: {item.llm_reasoning or h['none_explained']}"
            )

    if not_analyzed:
        parts.append(h["not_analyzed"])
        for item in not_analyzed:
            parts.append(f"- **{item.evidence_name}**")

    if inadequate:
        parts.append(h["inadequate"])
        for item in inadequate:
            parts.append(
                f"- **{item.evidence_name}**\n"
                f"  {h['current_content']}: {item.source_quote or h['no_quote']}\n"
                f"  {h['inadequate_reason']}: {item.llm_reasoning or h['none_explained']}"
            )

    if outdated:
        parts.append(h["outdated"])
        for item in outdated:
            parts.append(
                f"- **{item.evidence_name}**\n  {h['source']}: {item.source_section or h['unknown']}"
            )

    if not parts:
        parts.append(h["empty_notice"])

    return "\n".join(parts)


def _get_regulation_text(clause_id: str, standard: str) -> str:
    from src.analysis import get_regulation_text

    return get_regulation_text(clause_id, standard, context_chars=800)


def _suggestion_count(remediation: dict) -> int:
    """Number of suggestions (a non-list "suggestions" counts as none)."""
    suggestions = remediation.get("suggestions")
    return len(suggestions) if isinstance(suggestions, list) else 0


def _parse_remediation_response(response_text: str) -> dict:
    """Parse LLM remediation response JSON."""
    json_str = response_text.strip()

    # Handle markdown code blocks
    if "```json" in json_str:
        start = json_str.index("```json") + 7
        end = (
            json_str.index("```", start) if "```" in json_str[start:] else len(json_str)
        )
        json_str = json_str[start:end].strip()
    elif "```" in json_str:
        start = json_str.index("```") + 3
        end = (
            json_str.index("```", start) if "```" in json_str[start:] else len(json_str)
        )
        json_str = json_str[start:end].strip()

    try:
        data = json.loads(json_str)
    except (json.JSONDecodeError, KeyError):
        return {}
    # A wrong-typed reply (bare list, "remediation" not an object) is a parse
    # failure (→ parse_warning), not an AttributeError that fails the phase.
    remediation = data.get("remediation") if isinstance(data, dict) else None
    return remediation if isinstance(remediation, dict) else {}


# ============================================================
# Phase execution
# ============================================================


def run_remediation_row(
    row_state: RowState,
    state: PipelineState,
    llm_completion_fn: callable,
    model: str = "default",
    temperature: float = 0.3,
    max_tokens: int = 0,
    lang: str = "zh-TW",
) -> PhaseResult:
    """Execute Phase 4 remediation suggestions for a single row.

    SKIPPED (no model call) when:
    - verdict == "full_compliance" (no gaps)
    - verdict is "insufficient_data" / "not_applicable" (no finding — the row
      gets a localized note in ``remediation_suggestion`` instead)
    - No evidence items from earlier phases

    Args:
        row_state: Row with Phase 1-3 results
        state: Pipeline state
        llm_completion_fn: LLM completion function
        model: Model name
        temperature: LLM temperature (slightly higher for creative suggestions)
        max_tokens: Max response tokens
        lang: UI language code (e.g., 'zh-TW', 'en', 'ja')

    Returns:
        PhaseResult with remediation suggestions
    """
    lk = _lang_key(lang)
    phase_result = PhaseResult(
        phase=Phase.REMEDIATION.value,
        started_at=time.time(),
    )

    # Localized static strings
    _reason_full_compliance = {
        "zh": "完全符合，無需改善建議",
        "en": "Full compliance — no remediation needed",
        "ja": "完全適合——改善提案は不要",
    }[lk]
    _not_assessed = {"zh": "未評估", "en": "Not assessed", "ja": "未評価"}[lk]
    _budget_exceeded_msg = {
        "zh": "LLM token 預算已用盡",
        "en": "LLM token budget exhausted",
        "ja": "LLMトークン予算を使い果たしました",
    }[lk]
    _llm_empty_msg = {
        "zh": "LLM 回應為空",
        "en": "LLM response was empty",
        "ja": "LLM応答が空でした",
    }[lk]
    _llm_call_failed = {
        "zh": "LLM 呼叫失敗",
        "en": "LLM call failed",
        "ja": "LLM呼び出し失敗",
    }[lk]
    _parse_warning = {
        "zh": "LLM 回應格式無法解析，但已完成呼叫",
        "en": "LLM response format could not be parsed, but call completed",
        "ja": "LLM応答形式を解析できませんでしたが、呼び出しは完了しました",
    }[lk]

    try:
        # Skip if fully compliant — no remediation needed
        if row_state.verdict == Verdict.FULL_COMPLIANCE:
            phase_result.status = PhaseStatus.SKIPPED.value
            phase_result.output = {"reason": _reason_full_compliance}
            phase_result.completed_at = time.time()
            return phase_result

        # Insufficient data / not applicable: no finding, so no "fix" and no
        # model call — the row gets a short note on what to do instead.
        if row_state.verdict in Verdict.LLM_SKIP:
            note = _unassessed_note(row_state, lk) or ""
            row_state.remediation_suggestion = note
            phase_result.status = PhaseStatus.SKIPPED.value
            phase_result.output = {
                "reason": note,
                "verdict": row_state.verdict,
                "verdict_basis": row_state.verdict_basis,
            }
            phase_result.completed_at = time.time()
            return phase_result

        # Reconstruct evidence items
        evidence_items = [EvidenceItem.from_dict(e) for e in row_state.evidence_items]

        if not evidence_items:
            phase_result.status = PhaseStatus.SKIPPED.value
            phase_result.output = {"reason": "No evidence items from earlier phases"}
            phase_result.completed_at = time.time()
            return phase_result

        # Auto-size max_tokens based on gap count: more gaps → longer suggestions needed.
        # Floor at 8192 to guarantee complete output; ceiling at 16384 for very large gaps.
        if max_tokens == 0:
            gap_count = sum(
                1 for e in evidence_items
                if (not e.found and not _is_unassessed_item(e))
                or e.is_inadequate
                or e.is_outdated
            )
            max_tokens = max(8192, min(16384, gap_count * 2000 + 4096))

        # Build gap analysis section
        gap_section = _build_gap_analysis_section(
            evidence_items, row_state.verdict or "", lang=lang
        )

        # Get regulation text for citation
        regulation_text = _get_regulation_text(_lookup_clause_id(row_state), row_state.standard)

        # Import risk display for context
        from src.analysis.risk_matrix import RISK_LEVEL_DISPLAY

        risk_display = RISK_LEVEL_DISPLAY.get(row_state.risk_level or "", {})
        label_key = "label_en" if lk == "en" else "label_ja" if lk == "ja" else "label_zh"
        risk_label = risk_display.get(
            label_key, risk_display.get("label_zh", row_state.risk_level or _not_assessed)
        )

        user_prompt = _USER_PROMPT_TEMPLATES[lk].format(
            clause_id=row_state.clause_id,
            clause_title=row_state.clause_title,
            audit_question=row_state.audit_question,
            risk_level=risk_label,
            gap_severity=row_state.gap_severity or _not_assessed,
            gap_analysis_section=gap_section,
            regulation_text=regulation_text,
            doc_id=row_state.doc_id,
            doc_title=row_state.doc_title,
        )

        messages = [
            {"role": "system", "content": _SYSTEM_PROMPTS[lk]},
            {"role": "user", "content": user_prompt},
        ]

        # Check budget
        budget = state.get_budget()
        if budget.exceeded:
            phase_result.status = PhaseStatus.FAILED.value
            phase_result.error = _budget_exceeded_msg
            phase_result.completed_at = time.time()
            return phase_result

        # Call LLM
        response = llm_completion_fn(
            messages=messages,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            stream=False,
        )

        response_text = (response or {}).get("content", "") or ""
        usage = (response or {}).get("usage", {}) or {}

        # Detect LLM error responses (None / all_failed / "[ERROR]…" / empty)
        if is_llm_error_response(response):
            error_detail = response_text[:200] if response_text else _llm_empty_msg
            phase_result.status = PhaseStatus.FAILED.value
            phase_result.error = f"{_llm_call_failed}: {error_detail}"
            phase_result.completed_at = time.time()
            return phase_result

        # Track budget (atomic: documents run in parallel threads)
        state.record_llm_usage(usage)

        # Parse remediation
        remediation = _parse_remediation_response(response_text)

        if remediation:
            # Store key results in row state — always coerce to str to guard
            # against LLMs that return regulation_citation as a nested dict
            # e.g. {"primary": "...", "supplementary": {"ISO 13485:2016": "..."}}.
            _summary_raw = remediation.get("summary", "")
            row_state.remediation_suggestion = (
                str(_summary_raw) if _summary_raw else ""
            )
            _reg_cite_raw = remediation.get("regulation_citation", "")
            if isinstance(_reg_cite_raw, dict):
                _primary = _reg_cite_raw.get("primary", "")
                _supp = _reg_cite_raw.get("supplementary", {})
                if isinstance(_supp, dict) and _supp:
                    _supp_str = "\n".join(
                        f"• {k}: {v}" for k, v in _supp.items()
                    )
                    _reg_cite_raw = (
                        f"{_primary}\n【補充參考】\n{_supp_str}"
                        if _primary
                        else _supp_str
                    )
                else:
                    _reg_cite_raw = str(_primary)
            elif isinstance(_reg_cite_raw, list):
                _reg_cite_raw = "\n".join(str(x) for x in _reg_cite_raw)
            row_state.remediation_regulation_cite = (
                str(_reg_cite_raw) if _reg_cite_raw else ""
            )

            phase_result.status = PhaseStatus.COMPLETED.value
            phase_result.output = {
                "remediation": remediation,
                "suggestion_count": _suggestion_count(remediation),
                "priority": remediation.get("priority", "medium"),
            }
        else:
            phase_result.status = PhaseStatus.COMPLETED.value
            phase_result.output = {
                "remediation": {},
                "suggestion_count": 0,
                "parse_warning": _parse_warning,
            }

        phase_result.llm_usage = usage
        phase_result.llm_model = response.get("model", model)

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
# Per-document prompt construction
# ============================================================

_DOC_REMEDIATION_SYSTEM_PROMPTS: dict[str, str] = {
    "zh": """你是品質管理系統改善建議助手。你的任務是根據差距分析結果，針對一份文件的多個法規條款提供具體的改善建議。

嚴格規則：
1. 每項建議必須引用對應的法規條文原文作為依據。
2. 建議必須具體可執行，包含「修改哪個段落」「建議修改方向」。
3. 不提供模糊的方向性建議。
4. 如果法規條文不可用，以稽核問題本身作為改善依據。
5. 回答必須使用指定的 JSON 格式，按條款編號分組。""",
    "en": """You are a Quality Management System improvement recommendation assistant. Your task is to provide specific improvement recommendations for multiple regulatory clauses of a single document based on gap analysis results.

Strict Rules:
1. Each recommendation must cite the corresponding regulatory text as its basis.
2. Recommendations must be specific and actionable — include "which section to modify" and "recommended direction".
3. Do not provide vague directional recommendations.
4. If regulatory text is unavailable, use the audit question itself as the improvement basis.
5. Respond in the specified JSON format, grouped by clause ID.""",
    "ja": """あなたは品質マネジメントシステム改善提案アシスタントです。ギャップ分析結果に基づき、1つの文書の複数の規制条項に対して具体的な改善提案を提供することが任務です。

厳格なルール：
1. 各提案は対応する規制条文を根拠として引用しなければならない。
2. 提案は具体的で実行可能であること：「どのセクションを修正するか」「推奨変更方向」を含む。
3. 曖昧な方向性の提案は提供しない。
4. 規制テキストが利用できない場合、監査質問自体を改善の根拠として使用する。
5. 指定されたJSON形式で、条項番号ごとにグループ化して回答する。""",
}

# _DOC_REMEDIATION_SYSTEM_PROMPT alias removed — language routed via _DOC_REMEDIATION_SYSTEM_PROMPTS[lk] at call site.
# _DOC_REMEDIATION_SYSTEM_PROMPT = _DOC_REMEDIATION_SYSTEM_PROMPTS["zh"]

_DOC_REMEDIATION_USER_TEMPLATES: dict[str, str] = {
    "zh": """## 改善建議任務

你需要針對以下 {clause_count} 個法規條款的差距提供改善建議。

**文件編號**: {doc_id}
**文件標題**: {doc_title}

### 各條款的差距分析

{clauses_gap_section}

## 回答格式

請以 JSON 格式回答，按條款編號分組；key 必須是上方「條款 X.X」的編號本身（例如 "{example_clause_id}"），不要加上標題或其他文字：

```json
{{
  "clause_results": {{
    "{example_clause_id}": {{
      "remediation": {{
        "summary": "改善方向總述（一句話）",
        "priority": "high" | "medium" | "low",
        "suggestions": [
          {{
            "action": "具體修改動作",
            "target_section": "建議修改的文件段落",
            "regulation_basis": "法規依據",
            "example_content": "建議內容範例"
          }}
        ],
        "regulation_citation": "最相關的法規條文完整引用"
      }}
    }}
  }}
}}
```""",
    "en": """## Improvement Recommendation Task

Provide improvement recommendations for the gaps in the following {clause_count} regulatory clauses.

**Document ID**: {doc_id}
**Document Title**: {doc_title}

### Gap Analysis for Each Clause

{clauses_gap_section}

## Response Format

Respond in JSON format, grouped by clause ID; each key must be the bare clause number from the "Clause X.X" headings above (e.g. "{example_clause_id}"), without a title or other text:

```json
{{
  "clause_results": {{
    "{example_clause_id}": {{
      "remediation": {{
        "summary": "Overall improvement direction (one sentence)",
        "priority": "high" | "medium" | "low",
        "suggestions": [
          {{
            "action": "Specific modification action",
            "target_section": "Recommended section to modify",
            "regulation_basis": "Regulatory basis",
            "example_content": "Recommended content example"
          }}
        ],
        "regulation_citation": "Most relevant regulatory text complete citation"
      }}
    }}
  }}
}}
```""",
    "ja": """## 改善提案タスク

以下の{clause_count}個の規制条項のギャップに対する改善提案を提供してください。

**文書番号**: {doc_id}
**文書タイトル**: {doc_title}

### 各条項のギャップ分析

{clauses_gap_section}

## 回答形式

条項番号ごとにグループ化してJSON形式で回答してください。キーは上記「条項 X.X」の番号そのもの（例："{example_clause_id}"）とし、タイトルなどは付けないでください：

```json
{{
  "clause_results": {{
    "{example_clause_id}": {{
      "remediation": {{
        "summary": "改善方向の概要（一文）",
        "priority": "high" | "medium" | "low",
        "suggestions": [
          {{
            "action": "具体的な修正アクション",
            "target_section": "修正推奨セクション",
            "regulation_basis": "規制根拠",
            "example_content": "推奨コンテンツ例"
          }}
        ],
        "regulation_citation": "最も関連性の高い規制テキストの完全引用"
      }}
    }}
  }}
}}
```""",
}

_DOC_REMEDIATION_USER_TEMPLATE = _DOC_REMEDIATION_USER_TEMPLATES["zh"]


def _parse_doc_remediation_response(
    response_text: str,
    rows: list,
) -> dict[str, dict]:
    """Parse per-document remediation LLM response into per-clause results.

    Returns:
        Dict mapping clause_id -> remediation dict
    """
    json_str = response_text.strip()

    # Handle markdown code blocks
    if "```json" in json_str:
        start = json_str.index("```json") + 7
        end = (
            json_str.index("```", start) if "```" in json_str[start:] else len(json_str)
        )
        json_str = json_str[start:end].strip()
    elif "```" in json_str:
        start = json_str.index("```") + 3
        end = (
            json_str.index("```", start) if "```" in json_str[start:] else len(json_str)
        )
        json_str = json_str[start:end].strip()

    result: dict[str, dict] = {}
    # Keys are matched to the rows' clause ids exactly first, then with the
    # same normalisation as Phase 2 ("Clause 7.3.4", "7.3.4 — Title" → 7.3.4);
    # an exact key wins over a fuzzy one, and the first fuzzy one over later ones.
    key_map = _clause_key_map(rows)
    row_clause_ids = {row.clause_id for row in rows}
    exact: set[str] = set()

    try:
        data = json.loads(json_str)
    except (json.JSONDecodeError, KeyError, TypeError):
        data = None
    # A wrong-typed reply (e.g. a bare JSON list) is a parse failure for this
    # document's rows (they get {} below), not an AttributeError.
    clause_results = None
    if isinstance(data, dict):
        # Try multiple common top-level key names LLMs use
        clause_results = (
            data.get("clause_results")
            or data.get("clauses")
            or data.get("results")
            or data.get("remediation_results")
            or {}
        )
    if isinstance(clause_results, dict):
        for clause_id, clause_data in clause_results.items():
            if not isinstance(clause_data, dict):
                continue
            # Accept nested {"remediation": {...}} or flat remediation dict
            rem = clause_data.get("remediation") or clause_data
            if not (isinstance(rem, dict) and ("summary" in rem or "suggestions" in rem)):
                continue
            canonical = _match_clause_key(clause_id, row_clause_ids, key_map)
            if canonical is None:
                result[clause_id] = rem  # unmatched — kept, as before
            elif canonical == clause_id:
                result[canonical] = rem
                exact.add(canonical)
            elif canonical not in exact and not result.get(canonical):
                result[canonical] = rem  # first non-empty fuzzy entry kept

    # Ensure all clauses have entries
    for row in rows:
        if row.clause_id not in result:
            result[row.clause_id] = {}

    return result


# ============================================================
# Per-document Phase execution (PRIMARY)
# ============================================================


def run_remediation_document(
    doc_id: str,
    rows: list[RowState],
    state: PipelineState,
    llm_completion_fn: callable,
    model: str = "default",
    temperature: float = 0.3,
    max_tokens: int = 0,
    run_id: str = "",
    lang: str = "zh-TW",
) -> PhaseResult:
    """Execute Phase 4 remediation for ALL clauses of one document.

    ONE LLM call covers all clauses this document maps to.
    Rows whose verdict is in ``Verdict.LLM_SKIP`` are left out of the call:
    full compliance needs nothing; insufficient data / not applicable rows get
    a localized note (``remediation_suggestion``) instead of a fix.

    Args:
        doc_id: Document ID
        rows: All RowState objects for this document
        state: Pipeline state (for budget tracking)
        llm_completion_fn: LLM completion function (returns dict)
        model: LLM model name
        temperature: LLM temperature (slightly higher for creative suggestions)
        max_tokens: Max tokens for response
        run_id: Pipeline run ID for SSE emission

    Returns:
        PhaseResult with per-clause remediation breakdown
    """
    lk = _lang_key(lang)
    phase_result = PhaseResult(
        phase=Phase.REMEDIATION.value,
        started_at=time.time(),
    )

    _reason_all_compliant = {
        "zh": "所有條款完全符合，無需改善建議",
        "en": "All clauses fully compliant — no remediation needed",
        "ja": "すべての条項が完全適合のため改善提案は不要",
    }[lk]
    _not_assessed = {"zh": "未評估", "en": "Not assessed", "ja": "未評価"}[lk]
    _budget_exceeded_msg = {
        "zh": "LLM token 預算已用盡",
        "en": "LLM token budget exhausted",
        "ja": "LLMトークン予算を使い果たしました",
    }[lk]
    _llm_empty_msg = {
        "zh": "LLM 回應為空",
        "en": "LLM response was empty",
        "ja": "LLM応答が空でした",
    }[lk]
    _llm_call_failed = {
        "zh": "LLM 呼叫失敗",
        "en": "LLM call failed",
        "ja": "LLM呼び出し失敗",
    }[lk]
    _clause_header_tpl = {
        "zh": (
            "### {i}. 條款 {clause_id} — {clause_title}\n"
            "**稽核問題**: {audit_question}\n"
            "**風險等級**: {risk_label}\n"
            "**差距類型**: {gap_severity}\n\n"
            "**差距分析**:\n{gap_section}\n\n"
            "**法規參考**: {regulation_text}"
        ),
        "en": (
            "### {i}. Clause {clause_id} — {clause_title}\n"
            "**Audit Question**: {audit_question}\n"
            "**Risk Level**: {risk_label}\n"
            "**Gap Type**: {gap_severity}\n\n"
            "**Gap Analysis**:\n{gap_section}\n\n"
            "**Regulatory Reference**: {regulation_text}"
        ),
        "ja": (
            "### {i}. 条項 {clause_id} — {clause_title}\n"
            "**監査質問**: {audit_question}\n"
            "**リスクレベル**: {risk_label}\n"
            "**ギャップタイプ**: {gap_severity}\n\n"
            "**ギャップ分析**:\n{gap_section}\n\n"
            "**規制参照**: {regulation_text}"
        ),
    }[lk]

    _reason_nothing_to_fix = {
        "zh": "沒有需要改善建議的條款（完全符合／不適用／資料不足）",
        "en": "No clause needs remediation (full compliance / not applicable / insufficient data)",
        "ja": "改善提案が必要な条項はありません（完全適合／適用外／データ不足）",
    }[lk]

    try:
        # Only findings (partial / non-compliance) get a model-written fix.
        # Verdict.LLM_SKIP rows: full compliance needs nothing; insufficient
        # data / not applicable have no finding — they get a short localized
        # note instead, without calling the model.
        unassessed_notes: dict[str, str] = {}
        for r in rows:
            if r.verdict in Verdict.LLM_SKIP and r.verdict != Verdict.FULL_COMPLIANCE:
                note = _unassessed_note(r, lk) or ""
                r.remediation_suggestion = note
                unassessed_notes[r.clause_id] = note
        rows_needing_remediation = [r for r in rows if r.verdict not in Verdict.LLM_SKIP]

        if not rows_needing_remediation:
            phase_result.status = PhaseStatus.SKIPPED.value
            phase_result.output = {
                "reason": _reason_nothing_to_fix if unassessed_notes else _reason_all_compliant,
                "unassessed_notes": unassessed_notes,
            }
            phase_result.completed_at = time.time()
            return phase_result

        # Auto-size max_tokens: base per clause + per gap item.
        # Floor at 8192; ceiling at 16384 to guarantee no truncation.
        if max_tokens == 0:
            total_gap_items = sum(
                sum(
                    1 for e in [EvidenceItem.from_dict(ei) for ei in row.evidence_items]
                    if (not e.found and not _is_unassessed_item(e))
                    or e.is_inadequate
                    or e.is_outdated
                )
                for row in rows_needing_remediation
            )
            n_clauses = len(rows_needing_remediation)
            max_tokens = max(8192, min(16384, n_clauses * 1200 + total_gap_items * 400))

        # Import risk display for context
        from src.analysis.risk_matrix import RISK_LEVEL_DISPLAY

        label_key = "label_en" if lk == "en" else "label_ja" if lk == "ja" else "label_zh"

        # Build per-clause gap sections
        clauses_parts = []
        for i, row in enumerate(rows_needing_remediation, 1):
            evidence_items = [EvidenceItem.from_dict(e) for e in row.evidence_items]
            gap_section = _build_gap_analysis_section(
                evidence_items, row.verdict or "", lang=lang
            )
            regulation_text = _get_regulation_text(_lookup_clause_id(row), row.standard)
            risk_display = RISK_LEVEL_DISPLAY.get(row.risk_level or "", {})
            risk_label = risk_display.get(
                label_key,
                risk_display.get("label_zh", row.risk_level or _not_assessed),
            )

            clauses_parts.append(
                _clause_header_tpl.format(
                    i=i,
                    clause_id=row.clause_id,
                    clause_title=row.clause_title,
                    audit_question=row.audit_question,
                    risk_label=risk_label,
                    gap_severity=row.gap_severity or _not_assessed,
                    gap_section=gap_section,
                    regulation_text=regulation_text[:400],
                )
            )

        clauses_gap_section = "\n\n".join(clauses_parts)
        doc_title = rows[0].doc_title if rows else doc_id

        user_prompt = _DOC_REMEDIATION_USER_TEMPLATES[lk].format(
            clause_count=len(rows_needing_remediation),
            doc_id=doc_id,
            doc_title=doc_title,
            clauses_gap_section=clauses_gap_section,
            example_clause_id=rows_needing_remediation[0].clause_id,
        )

        messages = [
            {"role": "system", "content": _DOC_REMEDIATION_SYSTEM_PROMPTS[lk]},
            {"role": "user", "content": user_prompt},
        ]

        # Check budget
        budget = state.get_budget()
        if budget.exceeded:
            phase_result.status = PhaseStatus.FAILED.value
            phase_result.error = _budget_exceeded_msg
            phase_result.completed_at = time.time()
            return phase_result

        # SSE: emit before LLM call
        _emit_pipeline_event(
            run_id,
            {
                "type": "phase_4_start",
                "phase": "remediation",
                "doc_id": doc_id,
                "doc_title": doc_title,
                "clause_ids": [r.clause_id for r in rows_needing_remediation],
                "clause_count": len(rows_needing_remediation),
                "prompt_preview": user_prompt[:500],
            },
        )

        # Call LLM
        response = llm_completion_fn(
            messages=messages,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            stream=False,
        )

        response_text = (response or {}).get("content", "") or ""
        usage = (response or {}).get("usage", {}) or {}

        # Detect LLM error responses (None / all_failed / "[ERROR]…" / empty)
        if is_llm_error_response(response):
            error_detail = response_text[:200] if response_text else _llm_empty_msg
            phase_result.status = PhaseStatus.FAILED.value
            phase_result.error = f"{_llm_call_failed}: {error_detail}"
            phase_result.completed_at = time.time()
            _emit_pipeline_event(
                run_id,
                {
                    "type": "phase_4_error",
                    "phase": "remediation",
                    "doc_id": doc_id,
                    "error": f"{_llm_call_failed}: {error_detail}",
                },
            )
            return phase_result

        # Track budget (atomic: documents run in parallel threads)
        state.record_llm_usage(usage)

        # Parse per-clause remediation results
        clause_remediation = _parse_doc_remediation_response(
            response_text, rows_needing_remediation
        )

        # Distribute remediation results back to individual rows
        total_suggestions = 0
        for row in rows_needing_remediation:
            remediation = clause_remediation.get(row.clause_id, {})
            if remediation:
                _s = remediation.get("summary", "")
                row.remediation_suggestion = str(_s) if _s else ""
                _rc = remediation.get("regulation_citation", "")
                if isinstance(_rc, dict):
                    _p = _rc.get("primary", "")
                    _sv = _rc.get("supplementary", {})
                    if isinstance(_sv, dict) and _sv:
                        _sv_str = "\n".join(f"• {k}: {v}" for k, v in _sv.items())
                        _rc = f"{_p}\n【補充參考】\n{_sv_str}" if _p else _sv_str
                    else:
                        _rc = str(_p)
                elif isinstance(_rc, list):
                    _rc = "\n".join(str(x) for x in _rc)
                row.remediation_regulation_cite = str(_rc) if _rc else ""
                total_suggestions += _suggestion_count(remediation)

        # A row needing a fix that the "successful" reply gave nothing for
        # must say so (it used to be COMPLETED with no suggestion and no
        # warning).  ``row_results`` has the same shape as Phase 5's; the
        # pipeline turns it into each row's own result.
        _no_suggestion = {
            "zh": "模型回覆中沒有條款 {clause_id} 的改善建議（回覆無法對應到此條款）",
            "en": "The model's reply contained no remediation suggestion for clause {clause_id} (nothing in the reply could be matched to it)",
            "ja": "モデルの応答に条項 {clause_id} の改善提案が含まれていませんでした（応答をこの条項に対応付けできません）",
        }[lk]
        row_results: dict[str, dict] = {}
        missing_clause_ids: list[str] = []
        for row in rows_needing_remediation:
            if clause_remediation.get(row.clause_id):
                row_results[row.row_id] = {"status": "completed", "error": None}
            else:
                missing_clause_ids.append(row.clause_id)
                row_results[row.row_id] = {
                    "status": "failed",
                    "error": _no_suggestion.format(clause_id=row.clause_id),
                }

        if len(missing_clause_ids) == len(rows_needing_remediation):
            # Nothing in the reply could be used for any clause.
            phase_result.status = PhaseStatus.FAILED.value
            phase_result.error = {
                "zh": "模型回覆無法解析或對應到任何條款，未產生改善建議",
                "en": "The model's reply could not be parsed or matched to any clause; no remediation suggestion was produced",
                "ja": "モデルの応答を解析できないか、どの条項にも対応付けできなかったため、改善提案は生成されませんでした",
            }[lk]
        else:
            phase_result.status = PhaseStatus.COMPLETED.value
        # Store per-clause remediation summaries for recovery via to_flat_rows fallback
        clause_summary = {
            cid: {"summary": rd.get("summary",""), "regulation_citation": rd.get("regulation_citation","")}
            for cid, rd in clause_remediation.items()
            if rd and (rd.get("summary") or rd.get("regulation_citation"))
        }
        phase_result.output = {
            "doc_id": doc_id,
            "clause_count": len(rows_needing_remediation),
            "skipped_count": len(rows) - len(rows_needing_remediation),
            "total_suggestions": total_suggestions,
            "clause_remediation": clause_summary,
            "unassessed_notes": unassessed_notes,
            "row_results": row_results,
            "missing_clause_ids": missing_clause_ids,
        }
        phase_result.llm_usage = usage
        phase_result.llm_model = response.get("model", model)

        # SSE: emit after LLM call
        _emit_pipeline_event(
            run_id,
            {
                "type": "phase_4_result",
                "phase": "remediation",
                "doc_id": doc_id,
                "doc_title": doc_title,
                "clause_ids": [r.clause_id for r in rows_needing_remediation],
                "llm_response": response_text[:2000],
                "total_suggestions": total_suggestions,
                "usage": usage,
            },
        )

        # Interaction log: persist full LLM call for deep report export
        if run_id:
            try:
                from src.database.interaction_log import get_interaction_log
                get_interaction_log(run_id).log_interaction(
                    phase="remediation",
                    phase_label="Phase 4 - Remediation Suggestions",
                    doc_id=doc_id,
                    doc_title=doc_title,
                    system_prompt=_DOC_REMEDIATION_SYSTEM_PROMPTS[lk],
                    user_prompt=user_prompt,
                    llm_response=response_text,
                    model=response.get("model", model) if response else model,
                    usage=usage,
                    duration_seconds=round(time.time() - phase_result.started_at, 2),
                    extra={"clause_ids": [r.clause_id for r in rows_needing_remediation]},
                )
            except Exception:
                pass

        # SSE: conversation-style event
        _r_details = []
        for row in rows_needing_remediation:
            rem = clause_remediation.get(row.clause_id, {})
            _r_details.append(
                {
                    "clause_id": row.clause_id,
                    "suggestion": str(rem.get("summary") or "")[:300],
                    "regulation": rem.get("regulation_citation", ""),
                }
            )
        _skipped = len(rows) - len(rows_needing_remediation)

        if lk == "en":
            _question_summary = (
                f"For document \"{doc_title}\" ({doc_id}), please provide specific "
                f"improvement recommendations and regulatory citations for the "
                f"{len(rows_needing_remediation)} non-fully-compliant clauses."
                + (
                    f" ({_skipped} clauses without a finding skipped — full compliance, "
                    f"not applicable or insufficient data.)"
                    if _skipped
                    else ""
                )
            )
            _answer_summary = (
                f"Generated {total_suggestions} improvement recommendations covering "
                f"{len(rows_needing_remediation)} clauses."
            )
        elif lk == "ja":
            _question_summary = (
                f"文書「{doc_title}」({doc_id}) 内の{len(rows_needing_remediation)}個の"
                "完全適合ではない条項について、具体的な改善提案と規制引用を提供してください。"
                + (
                    f"（指摘事項のない{_skipped}個の条項はスキップ：完全適合／適用外／データ不足）"
                    if _skipped
                    else ""
                )
            )
            _answer_summary = (
                f"{len(rows_needing_remediation)}個の条項を対象に、"
                f"{total_suggestions}件の改善提案を生成しました。"
            )
        else:
            _question_summary = (
                f"針對文件「{doc_title}」({doc_id}) 中 {len(rows_needing_remediation)} 個"
                f"未完全符合的條款，請提供具體的改善建議與法規引用。"
                + (
                    f"（{_skipped} 個無缺失的條款已跳過：完全符合／不適用／資料不足）"
                    if _skipped
                    else ""
                )
            )
            _answer_summary = (
                f"已產生 {total_suggestions} 條改善建議，涵蓋 {len(rows_needing_remediation)} 個條款。"
            )

        _emit_pipeline_event(
            run_id,
            {
                "type": "phase_4_conversation",
                "doc_id": doc_id,
                "clause_ids": [r.clause_id for r in rows_needing_remediation],
                "question_summary": _question_summary,
                "answer_summary": _answer_summary,
                "details": {"clauses": _r_details},
            },
        )

    except Exception as e:
        phase_result.status = PhaseStatus.FAILED.value
        phase_result.error = str(e)
        _emit_pipeline_event(
            run_id,
            {
                "type": "phase_4_error",
                "phase": "remediation",
                "doc_id": doc_id,
                "error": str(e)[:500],
            },
        )

    phase_result.completed_at = time.time()
    return phase_result
