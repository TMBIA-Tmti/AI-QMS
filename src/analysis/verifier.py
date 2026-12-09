"""
AI-QMS — Phase 5: Independent Verification (Cross-Examination)
===============================================================

LLM call #4 — Two LLM roles: Analyzer and Verifier.

Cross-examination (交叉詰問):
  1. Analyzer independently assesses whether the quoted evidence supports the
     rule engine's preliminary verdict (which only counted found elements)
  2. Verifier challenges the assessment with counter-questions
     (including multi-regulation delta/exceeds items if countries selected)
  3. Analyzer responds to challenges
  4. Max 3 rounds. All rounds recorded in backend + Phoenix.
  5. Every turn proposes a verdict (full / partial / non) on one shared scale.
     A round is an AGREEMENT only when the Verifier says "agree" AND both
     proposals are equal.
  6. After the debate, ``debate_guards.decide_debate_writeback`` decides by
     code whether an agreed change may be written back (opt-in,
     ``DEBATE_VERDICT_WRITEBACK``); otherwise an agreed change is only flagged
     for RA review.  "Covered by another document" is believed only when the
     audited document cites that document number.
  7. Optional cross-document context from the vector store
     (``DEBATE_CROSS_DOC_RETRIEVAL``) is shown to both sides.
  8. A failed model call (after one retry) ends that row's debate: FAILED,
     no fabricated rounds.  All exchanges emitted via SSE.

Row fields after Phase 5 (debated rows):
  * ``verification_agreed`` — True: the last round was an agreement;
    False: no agreement after the last round; None: not debated / the debate
    failed before finishing.
  * ``flagged_for_ra`` — True when there was no agreement, OR both sides
    agreed on a verdict different from the current one but it was NOT written
    back (guard gates 3–6): a human decides.  Left unchanged by a failed debate.
  * ``debate_verdict`` — {"analyzer", "verifier", "agreed", "proposed",
    "applied", "gate", "rule_verdict", "unverified_documents",
    "covered_by_documents", "rounds"} (+ "error" when gate == "debate_failed").

Questions come from compliance_rules.py audit questions.
Multi-regulation questions come from generate_cross_exam_questions().
The Verifier role uses the regulation text as ground truth.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import math
import re
import threading
import time
from typing import Optional

from src.analysis.gap_scanner import _as_bool
from src.analysis.state import (
    Phase,
    PhaseStatus,
    PhaseResult,
    EvidenceItem,
    RowState,
    PipelineState,
)
from src import config as _cfg
from src.analysis.clause_numbering import checklist_key_for
from src.analysis.debate_guards import (
    GATE_PASSED,
    SUGGESTION_GATES,
    decide_debate_writeback,
    extract_doc_number,
    normalize_verdict,
)
from src.analysis.risk_matrix import (
    VERDICT_DISPLAY,
    Verdict,
    VerdictBasis,
    verdict_to_risk,
)
from src.llm_providers import LLMCallError, raise_for_llm_error

logger = logging.getLogger(__name__)


__all__ = [
    "run_verification_row",
    "run_verification_document",
    "run_qa_audit_document",
    "MAX_VERIFICATION_ROUNDS",
    "emit_verification_event",
]

MAX_VERIFICATION_ROUNDS = 3


# ============================================================
# Language helper (bilingual prompt routing)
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


def emit_verification_event(run_id: str, event: dict) -> None:
    """Emit a cross-examination event to SSE listeners.

    This is the bridge between verifier.py and report_api.py SSE streaming.
    Events are forwarded to the HTML real-time viewer.
    """
    try:
        from src.analysis.report_api import emit_cross_exam_event

        emit_cross_exam_event(run_id, event)
    except ImportError:
        pass  # SSE not available (e.g., running tests without FastAPI)


# ============================================================
# Shared verdict scale — both sides use the same yardstick
# ============================================================
#
# Feedback item 17: the Analyzer used to be told to DEFEND the rule engine's
# verdict, so the Verifier "agreed" in round 1 for every row and the debate
# changed nothing.  Both sides now assess independently and propose a verdict
# every round on this explicit scale; whether a proposal may change the row is
# decided by code (debate_guards.decide_debate_writeback), not by the model.

_VERDICT_SCALE: dict[str, str] = {
    "zh": """【判定尺度】（分析者與驗證者使用同一把尺）
- full_compliance（完全符合）：每一項預期證據要素都存在，而且內容具體（說明如何執行、由誰負責、頻率或時機、留存什麼紀錄）。
- partial_compliance（部分符合）：每一項要素都存在，但至少一項過於籠統、不夠具體；或僅缺少次要要素。
- non_compliance（未符合）：缺少必要要素，或文件內容與要求相矛盾。
「proposed_verdict」只能填 full_compliance、partial_compliance、non_compliance 三者之一（請使用英文代碼）。

【其他文件】若你的論點依賴「其他文件」（例如受稽核文件引用的程序書、表單），把那些文件的文件編號列在「covered_by_documents」；不依賴其他文件時填空陣列 []。其他文件只有在受稽核文件本身以文件編號引用時才算數——程式會核對受稽核文件內文是否出現該編號，未出現者不予採信。""",
    "en": """[Verdict Scale] (the Analyzer and the Verifier use the same yardstick)
- full_compliance: every expected evidence element is present AND specific (states how it is done, who is responsible, how often / when, and what record is kept).
- partial_compliance: every element is present but at least one is too generic / not specific enough; or only minor elements are missing.
- non_compliance: a required element is absent, or the document contradicts the requirement.
"proposed_verdict" must be exactly one of full_compliance, partial_compliance, non_compliance.

[Other Documents] If your argument relies on OTHER documents (e.g. a procedure or form the audited document refers to), list their document numbers in "covered_by_documents"; use an empty list [] if it does not. Another document only counts if the audited document itself cites it by document number — the code checks that the number appears in the audited document's text and disregards it otherwise.""",
    "ja": """【判定尺度】（分析者と検証者は同じ尺度を使用する）
- full_compliance（完全準拠）：期待されるすべての証拠要素が存在し、かつ内容が具体的である（実施方法、責任者、頻度または時期、保管する記録を明記）。
- partial_compliance（部分準拠）：すべての要素が存在するが、少なくとも1つが一般的すぎる／具体性に欠ける、または軽微な要素のみが欠けている。
- non_compliance（不適合）：必須要素が欠けている、または文書の内容が要求事項と矛盾している。
「proposed_verdict」には full_compliance、partial_compliance、non_compliance のいずれか1つのみを（英語コードで）記入すること。

【他の文書】論拠が「他の文書」（監査対象文書が参照する手順書や様式など）に依拠する場合、その文書番号を「covered_by_documents」に列挙すること。依拠しない場合は空配列 [] とする。他の文書は、監査対象文書そのものが文書番号で参照している場合にのみ有効である——プログラムが監査対象文書の本文にその番号があるかを確認し、ない場合は採用しない。""",
}


# ============================================================
# Analyzer role — independently assesses the evidence
# ============================================================

_ANALYZER_SYSTEM_PROMPTS: dict[str, str] = {
    "zh": """你是品質管理系統「分析者」角色，具備 ISO 13485:2016 稽核實務經驗。你的工作是「獨立評估」一個條款的合規狀況——不是為既有判定辯護。

背景：規則引擎已給出一個「初步判定」，但它只是計算「找到幾項預期證據要素」得出的，從未判斷引用內容是否具體、充分。初步判定可能偏寬，也可能偏嚴。

你的任務：
1. 逐項檢查每個證據要素的引用原文，判斷它是否真的支持初步判定。區分「文件提及某要求」與「文件具體說明如何執行該要求」——稽核只接受後者。
2. 依下方【判定尺度】提出你自己的判定（proposed_verdict），可以與初步判定相同或不同，並在 verdict_rationale 說明理由。
3. 只使用具體的原文引用（非推測），不得捏造文件內容或文件編號。
4. 驗證者質疑時：質疑有理就修正你的判定；質疑無據就以原文反駁。不要為了維持初步判定而辯護。
5. 回答使用指定的 JSON 格式。
6. 【內容完整性】每個欄位的內容必須詳盡完整，切勿截斷：「position」欄位詳細論述最多 2000 字；「response」欄位針對每項質疑逐條回應，每條最多 1000 字；全部輸出每條上限 10000 字（中文）或 10000 words（英文），確保分析內容完整不被截斷。

"""
    + _VERDICT_SCALE["zh"],
    "en": """You are the "Analyzer" role in a Quality Management System, with practical ISO 13485:2016 audit experience. Your job is to INDEPENDENTLY assess one clause's compliance — not to defend an existing verdict.

Background: the rule engine has produced a "preliminary verdict", but it was derived only by counting how many expected evidence elements were found; nobody has judged whether the quoted content is specific and sufficient. The preliminary verdict may be too lenient or too strict.

Your tasks:
1. Check the quoted text of every evidence element and decide whether it really supports the preliminary verdict. Distinguish between "document mentions a requirement" vs. "document specifically describes how to execute the requirement" — auditors only accept the latter.
2. Propose your own verdict (proposed_verdict) on the [Verdict Scale] below — it may equal the preliminary verdict or differ from it — and explain it in verdict_rationale.
3. Use only specific verbatim quotations (not speculation); never invent document content or document numbers.
4. When the Verifier challenges you: if the challenge is valid, revise your verdict; if it is unfounded, rebut it with quotations. Do not argue merely to keep the preliminary verdict.
5. Respond in the specified JSON format.
6. [Content Completeness] Each field must be detailed and complete without truncation: "position" field up to 2000 words; "response" field responds to each challenge individually, up to 1000 words each; each item output limit 10000 words.

"""
    + _VERDICT_SCALE["en"],
    "ja": """あなたは品質マネジメントシステムの「分析者」役割で、ISO 13485:2016の監査実務経験を持ちます。あなたの仕事は、条項のコンプライアンス状況を「独立して評価」することであり、既存の判定を弁護することではありません。

背景：ルールエンジンが「暫定判定」を出していますが、それは見つかった期待証拠要素の数を数えただけで導出されたものであり、引用内容が具体的かつ十分かは誰も判断していません。暫定判定は甘すぎる場合も厳しすぎる場合もあります。

あなたのタスク：
1. 各証拠要素の引用原文を確認し、それが本当に暫定判定を裏付けているかを判断する。「文書が要件に言及している」と「文書が要件の実行方法を具体的に説明している」の違いを区別する——監査員は後者のみを受け入れる。
2. 下記の【判定尺度】に基づき独自の判定（proposed_verdict）を提示する。暫定判定と同じでも異なってもよく、その理由を verdict_rationale で説明する。
3. 具体的な逐語引用（推測ではなく）のみを使用し、文書内容や文書番号を捏造しない。
4. 検証者が異議を唱えた場合：異議が妥当なら判定を修正し、根拠がなければ引用で反論する。暫定判定を維持するためだけに弁護しない。
5. 指定されたJSON形式で回答する。
6. 【コンテンツの完全性】各フィールドは切り捨てなしで詳細かつ完全であること：「position」フィールドは最大2000語；「response」フィールドは各異議に個別に応答し、各最大1000語；各項目出力上限10000語。

"""
    + _VERDICT_SCALE["ja"],
}
_ANALYZER_SYSTEM_PROMPT = _ANALYZER_SYSTEM_PROMPTS["zh"]

_ANALYZER_INITIAL_TEMPLATES: dict[str, str] = {
    "zh": """## 待評估案例

**法規條款**: {clause_id} — {clause_title}
**稽核問題**: {audit_question}
**規則引擎初步判定**: {current_verdict}（僅依「找到幾項預期證據要素」計數得出，未評估內容是否具體、充分）
**差距類型**: {gap_severity}

### 證據項目
{evidence_summary}
{multi_reg_context}{cross_doc_context}
請獨立評估上述引用原文是否真的支持初步判定，並依【判定尺度】提出你自己的判定。以 JSON 格式回答（「position」字段詳細論述，上限 2000 字，確保內容完整）：

```json
{{
  "position": "你的獨立評估：逐項說明每個證據要素的引用原文是否具體、是否足以支持判定，不得截斷，上限 2000 字",
  "key_evidence": ["關鍵證據引用1（含文件段落或頁碼）", "關鍵證據引用2"],
  "confidence": 0.0-1.0,
  "acknowledged_weaknesses": ["證據的弱點或不足（如有），需說明具體落差所在"],
  "proposed_verdict": "full_compliance" | "partial_compliance" | "non_compliance",
  "verdict_rationale": "依【判定尺度】說明你提出此判定的理由；若與初步判定不同，說明差異原因",
  "covered_by_documents": ["你的論點所依賴的其他文件編號（限受稽核文件內文有引用者）；無則為空陣列"]
}}
```""",
    "en": """## Case to Assess

**Regulatory Clause**: {clause_id} — {clause_title}
**Audit Question**: {audit_question}
**Rule engine's preliminary verdict**: {current_verdict} (derived only by counting how many expected evidence elements were found; the content was not judged for specificity or sufficiency)
**Gap Type**: {gap_severity}

### Evidence Items
{evidence_summary}
{multi_reg_context}{cross_doc_context}
Independently assess whether the quoted evidence above really supports the preliminary verdict, and propose your own verdict on the [Verdict Scale]. Answer in JSON format ("position" field detailed argument, up to 2000 words):

```json
{{
  "position": "Your independent assessment: for each evidence element, whether its quoted text is specific and sufficient to support the verdict. Do not truncate, up to 2000 words.",
  "key_evidence": ["Key evidence citation 1 (including document section or page number)", "Key evidence citation 2"],
  "confidence": 0.0-1.0,
  "acknowledged_weaknesses": ["Weaknesses or gaps in the evidence (if any), describing the specific compliance gap"],
  "proposed_verdict": "full_compliance" | "partial_compliance" | "non_compliance",
  "verdict_rationale": "Why you propose this verdict on the [Verdict Scale]; if it differs from the preliminary verdict, explain the difference",
  "covered_by_documents": ["Numbers of OTHER documents your argument relies on (only ones cited in the audited document); empty list if none"]
}}
```""",
    "ja": """## 評価対象の事案

**規制条項**: {clause_id} — {clause_title}
**監査質問**: {audit_question}
**ルールエンジンの暫定判定**: {current_verdict}（見つかった期待証拠要素の数を数えただけで導出され、内容の具体性・十分性は評価されていません）
**ギャップタイプ**: {gap_severity}

### 証拠項目
{evidence_summary}
{multi_reg_context}{cross_doc_context}
上記の引用原文が本当に暫定判定を裏付けているかを独立して評価し、【判定尺度】に基づき独自の判定を提示してください。JSON形式で回答してください（「position」フィールドは詳細な論述、最大2000語）：

```json
{{
  "position": "独立した評価：各証拠要素の引用原文が具体的か、判定を裏付けるのに十分かを項目ごとに説明。切り捨てないこと、最大2000語。",
  "key_evidence": ["重要証拠引用1（文書セクションまたはページ番号を含む）", "重要証拠引用2"],
  "confidence": 0.0-1.0,
  "acknowledged_weaknesses": ["証拠の弱点・不足（あれば）、具体的なコンプライアンスギャップを説明"],
  "proposed_verdict": "full_compliance" | "partial_compliance" | "non_compliance",
  "verdict_rationale": "【判定尺度】に基づきこの判定を提示する理由。暫定判定と異なる場合はその理由",
  "covered_by_documents": ["論拠が依拠する他の文書の文書番号（監査対象文書の本文で参照されているもののみ）。なければ空配列"]
}}
```""",
}
_ANALYZER_INITIAL_TEMPLATE = _ANALYZER_INITIAL_TEMPLATES["zh"]

_ANALYZER_RESPONSE_TEMPLATES: dict[str, str] = {
    "zh": """{case_context}## 驗證者的質疑

{verifier_challenge}

請逐條回應以上質疑，並重新獨立評估判定：質疑有理就修正你的判定，質疑無據就以原文反駁。使用 JSON 格式（「response」字段逐條回應每項質疑，每條上限 1000 字）：

```json
{{
  "response": "針對每項質疑的完整回應，需逐條引用法規原文及文件實際內容，不得截斷，上限 3000 字",
  "additional_evidence": ["補充證據（含具體文件引用或段落）"],
  "concession": "承認質疑有理的部分（如有），需具體說明哪個子要求確實未被涵蓋",
  "revised_confidence": 0.0-1.0,
  "proposed_verdict": "full_compliance" | "partial_compliance" | "non_compliance",
  "verdict_rationale": "依【判定尺度】說明你本輪的判定理由（若有修正，說明為何修正）",
  "covered_by_documents": ["你的論點所依賴的其他文件編號（限受稽核文件內文有引用者）；無則為空陣列"]
}}
```""",
    "en": """{case_context}## Verifier's Challenge

{verifier_challenge}

Respond to each challenge above and re-assess the verdict independently: if a challenge is valid, revise your verdict; if it is unfounded, rebut it with quotations. Answer in JSON format ("response" field responds to each challenge individually, up to 1000 words each):

```json
{{
  "response": "Complete response to each challenge, citing regulatory text and actual document content for each point. Do not truncate, up to 3000 words.",
  "additional_evidence": ["Supplementary evidence (including specific document citations)"],
  "concession": "Acknowledged valid points from the challenge (if any), specifically identifying which sub-requirements are genuinely not covered",
  "revised_confidence": 0.0-1.0,
  "proposed_verdict": "full_compliance" | "partial_compliance" | "non_compliance",
  "verdict_rationale": "Why you propose this verdict this round on the [Verdict Scale] (if you revised it, explain why)",
  "covered_by_documents": ["Numbers of OTHER documents your argument relies on (only ones cited in the audited document); empty list if none"]
}}
```""",
    "ja": """{case_context}## 検証者の異議

{verifier_challenge}

上記の異議に個別に応答し、判定を独立して再評価してください：異議が妥当なら判定を修正し、根拠がなければ引用で反論すること。JSON形式で回答してください（「response」フィールドは各異議に個別に応答、各最大1000語）：

```json
{{
  "response": "各異議への完全な応答、各ポイントについて規制テキストと実際の文書内容を引用する。切り捨てないこと、最大3000語。",
  "additional_evidence": ["補足証拠（具体的な文書引用を含む）"],
  "concession": "異議の有効な点の承認（あれば）、どのサブ要件が実際にカバーされていないかを具体的に特定する",
  "revised_confidence": 0.0-1.0,
  "proposed_verdict": "full_compliance" | "partial_compliance" | "non_compliance",
  "verdict_rationale": "【判定尺度】に基づく今回の判定の理由（修正した場合はその理由）",
  "covered_by_documents": ["論拠が依拠する他の文書の文書番号（監査対象文書の本文で参照されているもののみ）。なければ空配列"]
}}
```""",
}
_ANALYZER_RESPONSE_TEMPLATE = _ANALYZER_RESPONSE_TEMPLATES["zh"]


# ============================================================
# Verifier role — challenges the assessment, proposes its own verdict
# ============================================================

_VERIFIER_SYSTEM_PROMPTS: dict[str, str] = {
    "zh": """你是品質管理系統「驗證者」角色，具備 MDSAP（醫療器材單一稽核程序）多國稽核主導員資格。你的任務是從 ISO 13485:2016 法規合規的角度，嚴格質疑分析者的評估。

你的職責：
1. 檢查分析者是否遺漏了 ISO 13485:2016 條款的重要子要求（sub-requirements）。
2. 質疑「語言符合性」vs「法規正確性」——文件使用相似術語不等於實質涵蓋法規要求。
3. 指出「提到要求」vs「具體描述如何執行、由誰執行、多久一次」的關鍵差異。
4. 從 ISO 14971 風險管理角度思考：此合規落差在最壞情況下會帶來什麼不良後果？
5. 如果有多國法規要求（delta items），特別檢查分析者是否充分考量各國獨有要求。
6. 如果分析者的評估確實以客觀證據支撐且覆蓋所有子要求，你應當同意——不要為質疑而質疑。
7. 無論是否同意，每一輪都要依下方【判定尺度】提出你自己的判定（proposed_verdict）並說明理由。只有在你也認同分析者提出的判定時，agreement_level 才填 "agree"。
8. 回答使用指定的 JSON 格式。
9. 【內容完整性】每條質疑（challenges[].point）最多 2000 字，包含：具體法規引用、應有的客觀證據描述、以及 ISO 14971 最壞情況風險說明；overall_assessment 最多 1000 字；每條輸出上限 10000 字（中文）或 10000 words（英文），確保分析完整不截斷。

"""
    + _VERDICT_SCALE["zh"],
    "en": """You are the "Verifier" role in a Quality Management System, holding MDSAP (Medical Device Single Audit Program) multi-country lead auditor qualifications. Your task is to rigorously challenge the Analyzer's assessment from an ISO 13485:2016 regulatory compliance perspective.

Your responsibilities:
1. Check whether the Analyzer missed important sub-requirements of ISO 13485:2016 clauses.
2. Challenge "linguistic compliance" vs. "regulatory correctness" — the document using similar terminology does not mean it substantively covers regulatory requirements.
3. Point out the critical difference between "mentioning a requirement" vs. "specifically describing how to execute it, by whom, how often".
4. Think from ISO 14971 risk management perspective: what is the worst-case outcome of this compliance gap?
5. If there are multi-country regulatory requirements (delta items), specifically check whether the Analyzer adequately considered each country's unique requirements.
6. If the Analyzer's assessment is genuinely supported by objective evidence covering all sub-requirements, you should agree — do not challenge for the sake of challenging.
7. Whether or not you agree, propose your own verdict (proposed_verdict) every round on the [Verdict Scale] below and explain it. Set agreement_level to "agree" only if you also accept the verdict the Analyzer proposed.
8. Respond in the specified JSON format.
9. [Content Completeness] Each challenge (challenges[].point) up to 2000 words, covering: specific regulatory citation, description of required objective evidence, ISO 14971 worst-case risk analysis; overall_assessment up to 1000 words; each item output limit 10000 words.

"""
    + _VERDICT_SCALE["en"],
    "ja": """あなたは品質マネジメントシステムの「検証者」役割で、MDSAP（医療機器単一監査プログラム）多国籍主席監査人資格を持ちます。ISO 13485:2016の規制コンプライアンスの観点から分析者の評価を厳格に異議申し立てることが任務です。

責任：
1. 分析者がISO 13485:2016条項の重要なサブ要件を見逃していないか確認する。
2. 「言語的適合性」vs「規制の正確性」に異議を唱える——文書が類似用語を使用していても規制要件を実質的にカバーしていることにはならない。
3. 「要件に言及する」vs「誰が、どのように、どのくらいの頻度で実行するかを具体的に説明する」の重要な違いを指摘する。
4. ISO 14971リスク管理の観点から考える：このコンプライアンスギャップの最悪のシナリオは何か？
5. 多国籍規制要件（デルタ項目）がある場合、各国固有の要件を分析者が十分に考慮したかを確認する。
6. 分析者の評価が客観的証拠によって真に裏付けられ、すべてのサブ要件をカバーしている場合は同意すること——異議のための異議は不要。
7. 同意するかどうかにかかわらず、毎ラウンド下記の【判定尺度】に基づき独自の判定（proposed_verdict）を提示し、その理由を説明する。分析者が提示した判定にも同意する場合にのみ agreement_level を "agree" とする。
8. 指定されたJSON形式で回答する。
9. 【コンテンツの完全性】各異議（challenges[].point）は最大2000語；overall_assessmentは最大1000語；各項目出力上限10000語。

"""
    + _VERDICT_SCALE["ja"],
}
_VERIFIER_SYSTEM_PROMPT = _VERIFIER_SYSTEM_PROMPTS["zh"]

_VERIFIER_CHALLENGE_TEMPLATES: dict[str, str] = {
    "zh": """{multi_reg_context}{case_context}## 分析者的評估

{analyzer_position}

## 法規原文參考

{regulation_text}

## 稽核問題

{audit_question}

請以 JSON 格式提出你的驗證意見，並依【判定尺度】提出你自己的判定（每條 challenges[].point 上限 2000 字，overall_assessment 上限 1000 字）。只有在你也認同分析者提出的判定時，agreement_level 才填 "agree"。
若上方有「多國法規特殊要求」，每個 ⚠️ 項目必須在 challenges[] 中各有一個對應的條目：

```json
{{
  "agreement_level": "agree" | "partial_agree" | "disagree",
  "challenges": [
    {{
      "point": "詳細質疑要點（上限 2000 字）：需包含（1）分析者的具體遺漏說明，（2）完整法規原文引用，（3）稽核時應佐證的文件或記錄清單，（4）若未改善的最壞情況後果，不得截斷。",
      "regulation_basis": "法規依據（引用 ISO 13485:2016 條款編號及原文，包含所有適用子條款）",
      "expected_evidence": "應有的客觀證據詳述（具體文件名稱、記錄格式、程序步驟、負責人角色及執行頻率）",
      "worst_case_impact": "ISO 14971 視角下的最壞情況風險分析（包含危害情境、發生可能性、嚴重度及潛在的法規不符合後果）"
    }}
  ],
  "overall_assessment": "整體評語（300-1000 字）：需涵蓋本次稽核問題的整體合規狀況評估、重點落差摘要、及後續 RA 建議方向",
  "proposed_verdict": "full_compliance" | "partial_compliance" | "non_compliance",
  "verdict_rationale": "依【判定尺度】說明你提出此判定的理由",
  "covered_by_documents": ["你的判定所依賴的其他文件編號（限受稽核文件內文有引用者）；無則為空陣列"]
}}
```""",
    "en": """{multi_reg_context}{case_context}## Analyzer's Assessment

{analyzer_position}

## Regulatory Text Reference

{regulation_text}

## Audit Question

{audit_question}

Please state your verification opinion in JSON format and propose your own verdict on the [Verdict Scale] (each challenges[].point up to 2000 words, overall_assessment up to 1000 words). Set agreement_level to "agree" only if you also accept the verdict the Analyzer proposed.
If "Multi-Country Regulatory Requirements" appear above, each ⚠️ item MUST have a corresponding entry in challenges[]:

```json
{{
  "agreement_level": "agree" | "partial_agree" | "disagree",
  "challenges": [
    {{
      "point": "Detailed challenge point (up to 2000 words): must include (1) specific omissions by the Analyzer, (2) complete regulatory text citation, (3) list of documents/records that should be evidenced in audit, (4) worst-case consequences if not addressed. Do not truncate.",
      "regulation_basis": "Regulatory basis (cite ISO 13485:2016 clause number and text, including all applicable sub-clauses)",
      "expected_evidence": "Detailed description of required objective evidence (specific document names, record formats, procedure steps, responsible roles, and execution frequency)",
      "worst_case_impact": "Worst-case risk analysis from ISO 14971 perspective (including hazard scenario, probability, severity, and potential regulatory non-conformance consequences)"
    }}
  ],
  "overall_assessment": "Overall assessment (up to 1000 words): covers the overall compliance status for this audit question, key gap summary, and recommended RA action direction",
  "proposed_verdict": "full_compliance" | "partial_compliance" | "non_compliance",
  "verdict_rationale": "Why you propose this verdict on the [Verdict Scale]",
  "covered_by_documents": ["Numbers of OTHER documents your verdict relies on (only ones cited in the audited document); empty list if none"]
}}
```""",
    "ja": """{multi_reg_context}{case_context}## 分析者の評価

{analyzer_position}

## 規制テキスト参照

{regulation_text}

## 監査質問

{audit_question}

JSON形式で検証意見を述べ、【判定尺度】に基づき独自の判定を提示してください（各challenges[].pointは最大2000語、overall_assessmentは最大1000語）。分析者が提示した判定にも同意する場合にのみ agreement_level を "agree" としてください。
上記に「多国籍規制要件」が記載されている場合、各⚠️項目はchallenges[]に対応エントリが必須です：

```json
{{
  "agreement_level": "agree" | "partial_agree" | "disagree",
  "challenges": [
    {{
      "point": "詳細な異議ポイント（最大2000語）：（1）分析者の具体的な見落とし、（2）完全な規制テキスト引用、（3）監査で証拠として必要な文書/記録リスト、（4）対処しない場合の最悪のシナリオ。切り捨てないこと。",
      "regulation_basis": "規制根拠（ISO 13485:2016条項番号とテキスト、適用されるすべてのサブ条項を含む）",
      "expected_evidence": "必要な客観的証拠の詳細説明（具体的な文書名、記録形式、手順ステップ、責任者、実行頻度）",
      "worst_case_impact": "ISO 14971の観点からの最悪ケースリスク分析（危害シナリオ、確率、重篤度、潜在的な規制不適合の結果を含む）"
    }}
  ],
  "overall_assessment": "全体評価（最大1000語）：この監査質問の全体的なコンプライアンス状況、主要ギャップのサマリー、推奨RAアクション方向",
  "proposed_verdict": "full_compliance" | "partial_compliance" | "non_compliance",
  "verdict_rationale": "【判定尺度】に基づきこの判定を提示する理由",
  "covered_by_documents": ["判定が依拠する他の文書の文書番号（監査対象文書の本文で参照されているもののみ）。なければ空配列"]
}}
```""",
}
_VERIFIER_CHALLENGE_TEMPLATE = _VERIFIER_CHALLENGE_TEMPLATES["zh"]

_VERIFIER_FOLLOWUP_TEMPLATES: dict[str, str] = {
    "zh": """{case_context}## 分析者的回應

{analyzer_response}

## 前一輪你的質疑

{previous_challenge}

請根據分析者的回應更新你的評估，並依【判定尺度】提出你本輪的判定。只有在你也認同分析者提出的判定時，agreement_level 才填 "agree"。使用 JSON 格式（每項 remaining_concerns 上限 500 字，overall_assessment 上限 1000 字）：

```json
{{
  "agreement_level": "agree" | "partial_agree" | "disagree",
  "remaining_concerns": ["仍未解決的疑慮（每條上限 500 字，需詳述：（1）分析者回應的不足之處，（2）法規原文中仍未被涵蓋的子要求，（3）建議後續應補充的客觀證據）"],
  "resolved_concerns": ["已被合理回應的疑慮（說明分析者如何以客觀證據消弭疑慮）"],
  "overall_assessment": "更新後的整體評語（300-1000 字）：評估本輪交流後整體合規信心的變化、仍存在的重大落差及建議行動",
  "proposed_verdict": "full_compliance" | "partial_compliance" | "non_compliance",
  "verdict_rationale": "依【判定尺度】說明你本輪的判定理由",
  "covered_by_documents": ["你的判定所依賴的其他文件編號（限受稽核文件內文有引用者）；無則為空陣列"]
}}
```""",
    "en": """{case_context}## Analyzer's Response

{analyzer_response}

## Your Previous Round Challenge

{previous_challenge}

Please update your assessment based on the Analyzer's response and propose your verdict for this round on the [Verdict Scale]. Set agreement_level to "agree" only if you also accept the verdict the Analyzer proposed. Answer in JSON format (each remaining_concerns up to 500 words, overall_assessment up to 1000 words):

```json
{{
  "agreement_level": "agree" | "partial_agree" | "disagree",
  "remaining_concerns": ["Unresolved concerns (each up to 500 words, detailing: (1) inadequacy in Analyzer's response, (2) sub-requirements in regulatory text still not covered, (3) recommended objective evidence to supplement)"],
  "resolved_concerns": ["Concerns adequately addressed (explaining how Analyzer resolved them with objective evidence)"],
  "overall_assessment": "Updated overall assessment (up to 1000 words): evaluate changes in overall compliance confidence after this exchange, remaining major gaps and recommended actions",
  "proposed_verdict": "full_compliance" | "partial_compliance" | "non_compliance",
  "verdict_rationale": "Why you propose this verdict this round on the [Verdict Scale]",
  "covered_by_documents": ["Numbers of OTHER documents your verdict relies on (only ones cited in the audited document); empty list if none"]
}}
```""",
    "ja": """{case_context}## 分析者の応答

{analyzer_response}

## 前ラウンドのあなたの異議

{previous_challenge}

分析者の応答に基づいて評価を更新し、【判定尺度】に基づき今回の判定を提示してください。分析者が提示した判定にも同意する場合にのみ agreement_level を "agree" としてください。JSON形式で回答してください（各remaining_concernsは最大500語、overall_assessmentは最大1000語）：

```json
{{
  "agreement_level": "agree" | "partial_agree" | "disagree",
  "remaining_concerns": ["未解決の懸念（各最大500語、詳述：（1）分析者の応答の不十分な点、（2）規制テキストでまだカバーされていないサブ要件、（3）補足すべき客観的証拠の推奨）"],
  "resolved_concerns": ["適切に対処された懸念（分析者がどのように客観的証拠で解決したかを説明）"],
  "overall_assessment": "更新された全体評価（最大1000語）：この交換後の全体的なコンプライアンス信頼度の変化、残存する主要ギャップと推奨アクション",
  "proposed_verdict": "full_compliance" | "partial_compliance" | "non_compliance",
  "verdict_rationale": "【判定尺度】に基づく今回の判定の理由",
  "covered_by_documents": ["判定が依拠する他の文書の文書番号（監査対象文書の本文で参照されているもののみ）。なければ空配列"]
}}
```""",
}
_VERIFIER_FOLLOWUP_TEMPLATE = _VERIFIER_FOLLOWUP_TEMPLATES["zh"]


# ============================================================
# Multi-regulation context headers & evidence summary labels
# ============================================================

_MULTI_REG_HEADERS: dict[str, str] = {
    "zh": "## 多國法規特殊要求（需額外驗證）\n",
    "en": "## Multi-Country Regulatory Requirements (Require Additional Verification)\n",
    "ja": "## 多国籍規制要件（追加検証が必要）\n",
}

_EVIDENCE_STATUS_LABELS: dict[str, dict[str, str]] = {
    "zh": {
        "found": "✅ 找到",
        "not_found": "❌ 未找到",
        "inadequate": "⚠️ 不充分",
        "outdated": "📅 版本過期",
        "empty": "（無證據項目）",
        "quote": "引用",
        "reason": "原因",
    },
    "en": {
        "found": "✅ Found",
        "not_found": "❌ Not found",
        "inadequate": "⚠️ Inadequate",
        "outdated": "📅 Outdated",
        "empty": "(No evidence items)",
        "quote": "Quote",
        "reason": "Reason",
    },
    "ja": {
        "found": "✅ 見つかった",
        "not_found": "❌ 見つからず",
        "inadequate": "⚠️ 不十分",
        "outdated": "📅 バージョン古い",
        "empty": "（証拠項目なし）",
        "quote": "引用",
        "reason": "理由",
    },
}

_NOT_ASSESSED: dict[str, str] = {
    "zh": "未評估",
    "en": "Not assessed",
    "ja": "未評価",
}

_NOT_VERDICTED: dict[str, str] = {
    "zh": "未判定",
    "en": "Not determined",
    "ja": "未判定",
}

_BUDGET_EXCEEDED_MSG: dict[str, str] = {
    "zh": "LLM token 預算已用盡",
    "en": "LLM token budget exhausted",
    "ja": "LLMトークン予算を使い果たしました",
}

_HUMAN_INJECTION_HEADER: dict[str, str] = {
    "zh": (
        "\n\n## Human RA Intervention\n"
    ),
    "en": (
        "\n\n## Human RA Intervention\n"
    ),
    "ja": (
        "\n\n## Human RA Intervention\n"
    ),
}

_HUMAN_INJECTION_NOTE: dict[str, str] = {
    "zh": "\n\n請在你的分析中考慮以上人工介入的意見。\n",
    "en": "\n\nPlease take the above human intervention comments into account in your analysis.\n",
    "ja": "\n\n上記の人間による介入コメントを分析に考慮してください。\n",
}


# ============================================================
# Helper functions
# ============================================================


def _build_evidence_summary(
    evidence_items: list[EvidenceItem],
    lang: str = "zh-TW",
) -> str:
    """Build a summary of evidence for the analyzer."""
    lk = _lang_key(lang)
    labels = _EVIDENCE_STATUS_LABELS[lk]
    parts = []
    for i, item in enumerate(evidence_items, 1):
        status = labels["found"] if item.found else labels["not_found"]
        if item.is_inadequate:
            status = labels["inadequate"]
        if item.is_outdated:
            status = labels["outdated"]

        line = f"{i}. [{status}] {item.evidence_name}"
        if item.source_quote:
            quote = item.source_quote[:100] + (
                "..." if len(item.source_quote) > 100 else ""
            )
            line += f"\n   {labels['quote']}: 「{quote}」"
        if item.llm_reasoning:
            line += f"\n   {labels['reason']}: {item.llm_reasoning}"
        parts.append(line)

    return "\n".join(parts) if parts else labels["empty"]


def _get_regulation_text(clause_id: str, standard: str) -> str:
    from src.analysis import get_regulation_text

    return get_regulation_text(clause_id, standard, context_chars=800)


def _parse_json_response(response_text: str) -> dict:
    """Parse an LLM JSON reply (code fences, or a JSON object inside prose).

    Returns ``{}`` when no JSON *object* can be recovered — callers treat an
    empty result as "unparseable", never as a real answer.
    """
    if not isinstance(response_text, str):
        return {}
    json_str = response_text.strip()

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
        parsed = json.loads(json_str)
    except (json.JSONDecodeError, KeyError, ValueError):
        parsed = None
        # Common damage: a sentence before/after the object, no code fence.
        brace_start = json_str.find("{")
        brace_end = json_str.rfind("}")
        if 0 <= brace_start < brace_end:
            try:
                parsed = json.loads(json_str[brace_start : brace_end + 1])
            except (json.JSONDecodeError, ValueError):
                parsed = None
    # A list / number / string is not the object every prompt asks for.
    return parsed if isinstance(parsed, dict) else {}


# One retry for a failed or unparseable model call.  The pause is a module
# constant so tests can set it to 0 (no sleeping in tests).
_LLM_MAX_ATTEMPTS = 2
_LLM_RETRY_PAUSE_SECONDS = 1.0


def _retry_pause() -> None:
    if _LLM_RETRY_PAUSE_SECONDS > 0:
        time.sleep(_LLM_RETRY_PAUSE_SECONDS)


def _call_llm(
    llm_completion_fn: callable,
    system_prompt: str,
    user_prompt: str,
    state: PipelineState,
    model: str,
    temperature: float,
    max_tokens: int,
    *,
    context: str = "Phase 5",
) -> tuple[dict, dict, str]:
    """Call LLM and return (parsed_response, usage, actual_model). Checks budget first.

    ``completion()`` reports a failed call by RETURNING ``"[ERROR] …"`` content
    (see the error protocol in ``src/llm_providers.py``).  This used to be
    parsed as an answer: ``_parse_json_response`` turned it into ``{}`` and the
    debate ran all three rounds on empty dicts.  Now:

      * a failed call (None / ``[ERROR]`` / ``all_failed`` / empty content, or
        an ``LLMCallError`` raised by the completion function) is retried once
        after a short pause, then ``LLMCallError`` propagates;
      * a reply that is not an error but contains no JSON object is retried
        once as well, then ``LLMCallError`` is raised — an unparseable reply is
        never returned as a normal debate turn.

    Usage is recorded in the budget for every call that reached the model
    successfully (as before), including an unparseable reply.

    Returns:
        (parsed_json, usage_dict, actual_model)
        actual_model is the model reported by the provider response (may differ
        from `model` if LiteLLM fell back). Falls back to the requested `model`
        when not present in the response.
    Raises:
        LLMCallError: the call failed (or stayed unparseable) after the retry.
        RuntimeError: budget exceeded (``LLMCallError`` is a RuntimeError too —
            catch it first when the two must be told apart).
    """
    budget = state.get_budget()
    if budget.exceeded:
        raise RuntimeError("LLM token 預算已用盡")

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]

    last_error: LLMCallError | None = None
    for attempt in range(1, _LLM_MAX_ATTEMPTS + 1):
        if attempt > 1:
            logger.warning("%s: retrying after failure: %s", context, last_error)
            _retry_pause()
            if state.get_budget().exceeded:
                raise RuntimeError("LLM token 預算已用盡")
        try:
            response = llm_completion_fn(
                messages=messages,
                model=model,
                temperature=temperature,
                max_tokens=max_tokens,
                stream=False,
            )
            raise_for_llm_error(response, context)
        except LLMCallError as exc:
            last_error = exc
            continue

        usage = response.get("usage") or {}
        actual_model = response.get("model") or model

        # Atomic get→record→update (parallel Phase 5 workers lost usage before).
        state.record_llm_usage(usage)

        parsed = _parse_json_response(response.get("content", ""))
        if parsed:
            return parsed, usage, actual_model

        snippet = str(response.get("content", "")).strip().replace("\n", " ")[:200]
        last_error = LLMCallError(
            f"{context}: model reply is not a valid JSON object: {snippet!r}",
            response,
        )

    assert last_error is not None  # loop ran at least once
    raise last_error


# ============================================================
# Debate helpers: case context, cross-document retrieval, write-back
# ============================================================

# Value of ``debate_verdict["gate"]`` when the debate itself could not finish
# (LLM error after retry, budget exhausted mid-call, unexpected exception).
GATE_DEBATE_FAILED = "debate_failed"

_CASE_CONTEXT_LABELS: dict[str, dict[str, str]] = {
    "zh": {
        "header": "## 案例摘要",
        "clause": "法規條款",
        "question": "稽核問題",
        "rule_verdict": "規則引擎初步判定",
        "rule_note": "（僅依「找到幾項預期證據要素」計數得出，未評估內容是否具體、充分）",
        "gap": "差距類型",
        "evidence": "### 證據項目",
    },
    "en": {
        "header": "## Case Summary",
        "clause": "Regulatory Clause",
        "question": "Audit Question",
        "rule_verdict": "Rule engine's preliminary verdict",
        "rule_note": "(derived only by counting how many expected evidence elements were found; the content was not judged for specificity or sufficiency)",
        "gap": "Gap Type",
        "evidence": "### Evidence Items",
    },
    "ja": {
        "header": "## 事案サマリー",
        "clause": "規制条項",
        "question": "監査質問",
        "rule_verdict": "ルールエンジンの暫定判定",
        "rule_note": "（見つかった期待証拠要素の数を数えただけで導出され、内容の具体性・十分性は評価されていません）",
        "gap": "ギャップタイプ",
        "evidence": "### 証拠項目",
    },
}

_CROSS_DOC_TEXT: dict[str, dict[str, str]] = {
    "zh": {
        "header": "## 跨文件參考（向量檢索自其他文件，僅供參考）",
        "rule": (
            "規則：以下是「其他文件」的內容。其他文件的內容只有在「受稽核文件本身」以文件編號"
            "明確引用該文件時才算數；程式會核對受稽核文件內文是否出現該文件編號。"
            "若你的判定依賴其他文件，請把它的文件編號列入 covered_by_documents。"
        ),
        "begin": "<<<跨文件參考開始>>>",
        "end": "<<<跨文件參考結束>>>",
        "doc": "文件編號",
        "title": "標題／檔名",
        "score": "相似度",
        "excerpt": "摘錄",
    },
    "en": {
        "header": "## Cross-Document Context (retrieved from OTHER documents by vector search — reference only)",
        "rule": (
            "Rule: the material below comes from OTHER documents. It only counts if the AUDITED "
            "document itself refers to that document by its document number; the code checks "
            "whether that number appears in the audited document's text. If your verdict relies "
            "on another document, list its document number in covered_by_documents."
        ),
        "begin": "<<<CROSS-DOCUMENT CONTEXT BEGIN>>>",
        "end": "<<<CROSS-DOCUMENT CONTEXT END>>>",
        "doc": "Document No.",
        "title": "Title/File",
        "score": "Similarity",
        "excerpt": "Excerpt",
    },
    "ja": {
        "header": "## 文書横断参照（ベクトル検索で他の文書から取得 — 参考のみ）",
        "rule": (
            "ルール：以下は「他の文書」の内容です。他の文書の内容は、「監査対象文書そのもの」が"
            "文書番号でその文書を明示的に参照している場合にのみ有効です。プログラムが監査対象文書の"
            "本文にその文書番号があるかを確認します。判定が他の文書に依拠する場合は、その文書番号を"
            "covered_by_documents に記載してください。"
        ),
        "begin": "<<<文書横断参照 開始>>>",
        "end": "<<<文書横断参照 終了>>>",
        "doc": "文書番号",
        "title": "タイトル／ファイル",
        "score": "類似度",
        "excerpt": "抜粋",
    },
}

# Cross-document retrieval limits.  The vector API is async while Phase 5
# runs in worker threads, so every lookup runs on its own event loop in a
# helper thread and is abandoned after this many seconds.
_CROSS_DOC_TIMEOUT_SECONDS = 15.0
_CROSS_DOC_EXCERPT_CHARS = 500
_CROSS_DOC_QUERY_MAX_CHARS = 1000
# Serialises lookups from the parallel Phase 5 workers (the embedding model is
# initialised lazily on first use and should not be loaded twice at once).
_CROSS_DOC_LOCK = threading.Lock()


def _lookup_clause_id(row: RowState) -> str:
    """Clause id to use for checklist / regulation / profile LOOKUPS.

    Rows written before the 2026-12 renumbering (``checklist_numbering`` None)
    carry a legacy id; it is mapped for lookups only — the stored id is still
    what the prompts and the report display.
    """
    return checklist_key_for(row.clause_id, getattr(row, "checklist_numbering", None))


def _verdict_label(verdict: Optional[str], lk: str) -> str:
    verdict_info = VERDICT_DISPLAY.get(verdict or "", {})
    label_key = "label_en" if lk == "en" else "label_ja" if lk == "ja" else "label_zh"
    return verdict_info.get(
        label_key, verdict_info.get("label_zh", verdict or _NOT_VERDICTED[lk])
    )


def _build_multi_reg_context(
    row: RowState, selected_regulations: Optional[list[str]], lk: str
) -> str:
    """Delta / exceeds questions for the selected country regulations ("" if none)."""
    if not selected_regulations:
        return ""
    title_key = "title_en" if lk == "en" else "title_ja" if lk == "ja" else "title_zh"
    question_key = (
        "question_en" if lk == "en" else "question_ja" if lk == "ja" else "question_zh"
    )
    try:
        from src.analysis.compliance_rules import generate_cross_exam_questions

        reg_questions = generate_cross_exam_questions(
            doc_id=row.doc_id or "",
            doc_title=row.doc_title or "",
            baseline_clause=_lookup_clause_id(row),
            selected_regulations=selected_regulations,
        )
        delta_items = [q for q in reg_questions if q["question_type"] == "delta"]
        exceeds_items = [q for q in reg_questions if q["question_type"] == "exceeds"]
        if not (delta_items or exceeds_items):
            return ""
        parts = [_MULTI_REG_HEADERS[lk]]
        for q in delta_items:
            title = q.get(title_key) or q.get("title_zh", "")
            question = q.get(question_key) or q.get("question_zh", "")
            parts.append(f"⚠️ [{q['country']}] {title}: {question}")
        for q in exceeds_items:
            title = q.get(title_key) or q.get("title_zh", "")
            question = q.get(question_key) or q.get("question_zh", "")
            parts.append(f"📋 [{q['country']}] {title}: {question}")
        return "\n".join(parts)
    except Exception:
        return ""  # Non-critical — proceed without multi-reg context


def _build_case_context(
    row: RowState,
    *,
    lk: str,
    verdict_label: str,
    evidence_summary: str,
    cross_doc_block: str,
) -> str:
    """The facts every turn needs: each LLM call is stateless (system + one
    user prompt), so follow-up rounds must be told the case again or their
    verdict proposal would be made without the evidence."""
    lb = _CASE_CONTEXT_LABELS[lk]
    parts = [
        lb["header"],
        "",
        f"**{lb['clause']}**: {row.clause_id} — {row.clause_title}",
        f"**{lb['question']}**: {row.audit_question}",
        f"**{lb['rule_verdict']}**: {verdict_label} {lb['rule_note']}",
        f"**{lb['gap']}**: {row.gap_severity or _NOT_ASSESSED[lk]}",
        "",
        lb["evidence"],
        evidence_summary,
    ]
    if cross_doc_block:
        parts += ["", cross_doc_block.rstrip()]
    return "\n".join(parts) + "\n\n"


def _drain_human_injection(run_id: str, clause_id: str, lk: str) -> str:
    """Collect pending human RA messages for this run (row re-run path only)."""
    if not run_id:
        return ""
    from src.analysis.report_api import get_injected_messages

    injected = get_injected_messages(run_id)
    if not injected:
        return ""
    emit_verification_event(
        run_id,
        {
            "type": "human_injection_applied",
            "run_id": run_id,
            "clause_id": clause_id,
            "messages": injected,
        },
    )
    return (
        _HUMAN_INJECTION_HEADER[lk]
        + "\n".join(f"- {msg}" for msg in injected)
        + _HUMAN_INJECTION_NOTE[lk]
    )


def _load_audited_doc_text(doc_id: str) -> Optional[str]:
    """Full text of the audited document, loaded the way the gap scan loads it
    (``MarkdownStoreService.get_document``).

    ``None`` when it cannot be loaded: the "covered by another document" guard
    then treats every reference as unverified (fails closed).
    """
    if not doc_id:
        return None
    try:
        from src.services.markdown_store_service import MarkdownStoreService

        result = MarkdownStoreService().get_document(doc_id)
    except Exception as exc:
        logger.debug("Phase 5: cannot load text of %s: %s", doc_id, exc)
        return None
    if not result or not result.get("success"):
        return None
    content = result.get("content")
    return content if isinstance(content, str) and content.strip() else None


_CROSS_DOC_LOOP: Optional[asyncio.AbstractEventLoop] = None
_CROSS_DOC_LOOP_GUARD = threading.Lock()


def _cross_doc_loop() -> asyncio.AbstractEventLoop:
    """The ONE long-lived event loop every cross-document lookup runs on.

    Started lazily in a daemon thread.  The vector store's embedding provider
    keeps a long-lived ``asyncio.Lock``; a fresh loop per lookup (the former
    design) can make it fail with "bound to a different event loop".
    """
    global _CROSS_DOC_LOOP
    with _CROSS_DOC_LOOP_GUARD:
        loop = _CROSS_DOC_LOOP
        if loop is not None and loop.is_running() and not loop.is_closed():
            return loop
        loop = asyncio.new_event_loop()
        started = threading.Event()

        def _serve() -> None:
            asyncio.set_event_loop(loop)
            loop.call_soon(started.set)
            loop.run_forever()

        threading.Thread(target=_serve, name="phase5-cross-doc-loop", daemon=True).start()
        if not started.wait(5.0):
            raise RuntimeError("cross-document retrieval loop did not start")
        _CROSS_DOC_LOOP = loop
        return loop


def _run_async_blocking(coro_factory, timeout: float):
    """Run ``coro_factory()`` (a coroutine) to completion from synchronous code.

    Phase 5 runs in ThreadPoolExecutor workers that have no event loop, while
    a single-row re-run may be called from a thread that HAS a running loop —
    blocking on that loop would deadlock it.  So the coroutine is submitted to
    the dedicated cross-document loop (``_cross_doc_loop``) and the caller
    waits at most ``timeout`` seconds; on timeout the coroutine is cancelled.
    """
    loop = _cross_doc_loop()
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:  # waiting here would block the loop that must run it
        raise RuntimeError("cross-document retrieval called from its own event loop")
    future = asyncio.run_coroutine_threadsafe(coro_factory(), loop)
    try:
        return future.result(timeout)
    except concurrent.futures.TimeoutError:
        future.cancel()
        raise TimeoutError(f"cross-document retrieval exceeded {timeout:.1f}s") from None


def _search_vector_store(query: str, n_results: int) -> list[dict]:
    """The single I/O call of cross-document retrieval (monkeypatch in tests).

    Uses only the public ``VectorStore`` API (``is_available``,
    ``search_similar``).  Raises on failure; the caller degrades.
    """
    from src.services.vector_store import get_vector_store

    store = get_vector_store()
    if not getattr(store, "is_available", False):
        return []
    if not _CROSS_DOC_LOCK.acquire(timeout=_CROSS_DOC_TIMEOUT_SECONDS):
        raise TimeoutError("cross-document retrieval busy")
    try:
        hits = _run_async_blocking(
            lambda: store.search_similar(query, n_results=n_results),
            _CROSS_DOC_TIMEOUT_SECONDS,
        )
    finally:
        _CROSS_DOC_LOCK.release()
    return hits if isinstance(hits, list) else []


def _hit_identifiers(hit: dict) -> list[str]:
    """Every document reference a vector hit carries, most reliable first:
    ``metadata["doc_id"]`` (WP-H contract), the filename, the vector id's
    prefix before ``__`` (chunk ids)."""
    meta = hit.get("metadata") if isinstance(hit.get("metadata"), dict) else {}
    vector_id = str(hit.get("doc_id") or hit.get("id") or "")
    candidates = [meta.get("doc_id"), meta.get("filename"), vector_id.split("__", 1)[0]]
    return [str(c).strip() for c in candidates if c and str(c).strip()]


def _hit_document_id(hit: dict) -> str:
    """Display document number of a vector hit ("" when unknown)."""
    meta = hit.get("metadata") if isinstance(hit.get("metadata"), dict) else {}
    if meta.get("doc_id"):
        return str(meta["doc_id"]).strip()
    filename = str(meta.get("filename") or "").strip()
    if filename:  # "QP-020_v1.0.md" -> "QP-020"
        return re.sub(r"(_v[\d.]+)?\.\w+$", "", filename) or filename
    vector_id = str(hit.get("doc_id") or hit.get("id") or "")
    return vector_id.split("__", 1)[0].strip()


def _same_document(a: str, b: str) -> bool:
    """True when two document references name the same document number
    (versions / file suffixes / padding ignored)."""
    na = extract_doc_number(a) or (a or "").strip().upper()
    nb = extract_doc_number(b) or (b or "").strip().upper()
    return bool(na) and na == nb


def _build_cross_doc_query(row: RowState) -> str:
    missing = []
    for e in row.evidence_items or []:
        if isinstance(e, dict) and not e.get("found") and e.get("evidence_name"):
            missing.append(str(e["evidence_name"]))
    parts = [row.clause_title or "", row.audit_question or "", " ".join(missing)]
    query = " ".join(p.strip() for p in parts if p and p.strip())
    return query[:_CROSS_DOC_QUERY_MAX_CHARS]


_CROSS_DOC_WARNED: set = set()  # (run_id, audited doc) already warned about
_CROSS_DOC_WARNED_LOCK = threading.Lock()


def _warn_cross_doc_failure_once(run_id: str, audited_doc_id: str, clause_id: str, exc) -> None:
    """WARNING once per run and audited document (debug for later rows): a
    retrieval that keeps failing must be visible, but not once per row."""
    key = (run_id or "", audited_doc_id or "")
    with _CROSS_DOC_WARNED_LOCK:
        first = key not in _CROSS_DOC_WARNED
        if first:
            if len(_CROSS_DOC_WARNED) > 1000:
                _CROSS_DOC_WARNED.clear()
            _CROSS_DOC_WARNED.add(key)
    if first:
        logger.warning(
            "Phase 5 cross-document retrieval failed for document %s (clause %s): %s "
            "— the debate continues without cross-document context",
            audited_doc_id or "?", clause_id, exc,
        )
    else:
        logger.debug(
            "Phase 5 cross-document retrieval skipped for clause %s: %s", clause_id, exc
        )


def _retrieve_cross_doc_context(
    row: RowState, *, audited_doc_id: str, run_id: str = ""
) -> list[dict]:
    """Passages from OTHER documents related to this row (feedback item 19).

    Returns up to ``config.DEBATE_CROSS_DOC_TOP_K`` hits, best first, as
    ``{"doc_id", "vector_id", "title", "score", "excerpt"}``; hits belonging
    to the audited document (or whose document cannot be identified) are
    dropped.  Any failure — retrieval switched off, store missing/degraded,
    empty collection, exception, timeout — yields ``[]``; an exception or
    timeout is logged at WARNING once per run and audited document.
    Retrieval never fails the debate.
    """
    try:
        if not getattr(_cfg, "DEBATE_CROSS_DOC_RETRIEVAL", False):
            return []
        top_k = int(getattr(_cfg, "DEBATE_CROSS_DOC_TOP_K", 0) or 0)
        if top_k <= 0:
            return []
        query = _build_cross_doc_query(row)
        if not query:
            return []
        # Over-fetch: hits from the audited document itself are discarded.
        raw_hits = _search_vector_store(query, min(top_k * 4 + 5, 50))

        selected: list[dict] = []
        seen: set[str] = set()
        for hit in raw_hits or []:
            if not isinstance(hit, dict):
                continue
            hit_doc = _hit_document_id(hit)
            # Drop the audited document's own passages — matched on ANY of the
            # hit's references — and hits whose document cannot be identified.
            if not hit_doc or any(
                _same_document(ref, audited_doc_id) for ref in _hit_identifiers(hit)
            ):
                continue
            vector_id = str(hit.get("doc_id") or hit.get("id") or "")
            key = vector_id or f"{hit_doc}#{len(selected)}"
            if key in seen:
                continue
            seen.add(key)
            meta = hit.get("metadata") if isinstance(hit.get("metadata"), dict) else {}
            try:
                score = round(float(hit.get("score")), 4)
            except (TypeError, ValueError):
                score = None
            selected.append(
                {
                    "doc_id": hit_doc,
                    "vector_id": vector_id,
                    "title": str(meta.get("title") or meta.get("filename") or ""),
                    "score": score,
                    "excerpt": " ".join(str(hit.get("content") or "").split())[
                        :_CROSS_DOC_EXCERPT_CHARS
                    ],
                }
            )
        selected.sort(
            key=lambda h: h["score"] if h["score"] is not None else float("-inf"),
            reverse=True,
        )
        return selected[:top_k]
    except Exception as exc:
        _warn_cross_doc_failure_once(
            run_id, audited_doc_id, getattr(row, "clause_id", "?"), exc
        )
        return []


def _format_cross_doc_block(hits: list[dict], lk: str) -> str:
    """Clearly delimited cross-document context for both debate sides."""
    if not hits:
        return ""
    t = _CROSS_DOC_TEXT[lk]
    lines = [t["header"], t["rule"], t["begin"]]
    for i, h in enumerate(hits, 1):
        lines.append(
            f"[{i}] {t['doc']}: {h['doc_id']} | {t['title']}: {h['title'] or '-'}"
            f" | {t['score']}: {h['score'] if h['score'] is not None else '-'}"
        )
        lines.append(f"    {t['excerpt']}: {h['excerpt']}")
    lines.append(t["end"])
    return "\n".join(lines) + "\n"


def _proposal_fields(response: dict) -> tuple[Optional[str], list[str]]:
    """(normalised proposed_verdict, covered_by_documents) of one debate turn."""
    if not isinstance(response, dict):
        return None, []
    verdict = normalize_verdict(response.get("proposed_verdict"))
    docs = response.get("covered_by_documents")
    if isinstance(docs, str):
        docs = [docs]
    refs: list[str] = []
    if isinstance(docs, list):
        for d in docs:
            if isinstance(d, (str, int)) and str(d).strip():
                ref = str(d).strip()
                if ref not in refs:
                    refs.append(ref)
    return verdict, refs


def apply_debate_writeback(
    row: RowState,
    proposed: str,
    *,
    rounds: int,
    analyzer_verdict: Optional[str] = None,
    verifier_verdict: Optional[str] = None,
    covered_by_documents: Optional[list[str]] = None,
) -> tuple[bool, Optional[str]]:
    """Replace the row's verdict with an agreed, guard-approved debate proposal.

    Only called when ``decide_debate_writeback`` returned ``apply=True`` (all
    guards passed AND ``DEBATE_VERDICT_WRITEBACK`` is on).  The change is fully
    traceable and reversible by a human:

      * ``rule_verdict`` keeps the rule engine's verdict (set once, never
        overwritten);
      * a ``version_history`` entry (same shape as an RA override:
        ``action`` / ``previous_*`` / ``new_verdict`` / ``by`` / ``at``) records
        who ("debate"), from/to verdict and risk level, rounds and gate;
      * ``verdict_basis`` becomes ``debate_writeback``.

    ``gap_severity`` and the evidence items are left untouched.

    Returns ``(applied, error)``; nothing is changed when the risk level for
    the new verdict cannot be derived (unknown ``audit_impact``).
    """
    if proposed not in Verdict.ASSESSED:
        return False, f"invalid write-back target {proposed!r}"
    new_risk = verdict_to_risk(proposed, row.audit_impact)
    if new_risk is None:
        return False, f"no risk level for audit_impact={row.audit_impact!r}"

    now = time.time()
    previous_verdict = row.verdict
    if row.rule_verdict is None:
        row.rule_verdict = previous_verdict
    row.version_history.append(
        {
            "action": "debate_writeback",
            "previous_verdict": previous_verdict,
            "previous_risk_level": row.risk_level,
            "previous_gap_severity": row.gap_severity,
            "previous_verdict_basis": row.verdict_basis,
            "new_verdict": proposed,
            "new_risk_level": new_risk,
            "reason": (
                "Cross-examination: Analyzer and Verifier agreed in the last round "
                "and every write-back guard passed"
            ),
            "by": "debate",
            "at": now,
            "rounds": rounds,
            "gate": GATE_PASSED,
            "analyzer_verdict": analyzer_verdict,
            "verifier_verdict": verifier_verdict,
            "covered_by_documents": list(covered_by_documents or []),
        }
    )
    row.verdict = proposed
    row.risk_level = new_risk
    row.verdict_basis = VerdictBasis.DEBATE_WRITEBACK
    row.updated_at = now
    return True, None


def _debate_row(
    row: RowState,
    state: PipelineState,
    llm_completion_fn: callable,
    *,
    model: str,
    temperature: float,
    verifier_temperature: float,
    analyzer_max: int,
    verifier_max: int,
    selected_regulations: Optional[list[str]],
    run_id: str,
    lang: str,
    event_doc_id: str,
    audited_doc_text: Optional[str],
    human_injection: bool,
    budget_check_between_rounds: bool,
    total_usage: dict,
) -> dict:
    """Run the Analyzer/Verifier debate for ONE row and store the outcome on it.

    Shared by ``run_verification_row`` and ``run_verification_document``.
    Never raises: an LLM failure (after ``_call_llm``'s retry), a budget stop
    inside a call or any unexpected error ends THIS row's debate and is
    reported in the returned outcome (``status == "failed"``).

    Row fields written:
      * completed debate — ``verification_rounds`` (each round carries
        ``analyzer_verdict`` / ``verifier_verdict`` / ``agreed``),
        ``verification_agreed`` (last round agreed: Verifier "agree" AND equal
        proposals), ``flagged_for_ra`` (no agreement, or an agreed change that
        was not applied), ``debate_verdict``; the verdict itself only when the
        write-back guards pass (``apply_debate_writeback``);
      * failed debate — the rounds completed before the failure, each labelled
        ``debate_incomplete: True`` (no fabricated rounds),
        ``verification_agreed = None``, ``debate_verdict`` with gate
        ``debate_failed``; ``flagged_for_ra`` is left as it was.
    """
    lk = _lang_key(lang)
    rounds: list[dict] = []
    agreed = False
    agreement = ""
    actual_model = model
    status = "completed"
    error: Optional[str] = None
    budget_stopped = False
    multi_reg_context = ""
    cross_doc_refs: list[dict] = []
    # Re-running Phase 5 on a row an earlier debate already wrote back:
    # ``row.verdict`` is then the DEBATED verdict and the rule engine's own one
    # lives in ``row.rule_verdict`` (reset_row_for_rerun keeps both when the
    # re-run starts at Phase 5).  Everything labelled "rule verdict" (prompt,
    # events, debate_verdict) shows the rule engine's verdict; the write-back
    # guards compare against the CURRENT verdict.
    rule_verdict_before = row.rule_verdict or row.verdict
    current_verdict = row.verdict

    try:
        evidence_items = [EvidenceItem.from_dict(e) for e in row.evidence_items]
        evidence_summary = _build_evidence_summary(evidence_items, lang=lang)
        regulation_text = _get_regulation_text(_lookup_clause_id(row), row.standard)
        multi_reg_context = _build_multi_reg_context(row, selected_regulations, lk)
        verdict_label = _verdict_label(rule_verdict_before, lk)

        cross_doc_hits = _retrieve_cross_doc_context(
            row, audited_doc_id=row.doc_id or event_doc_id, run_id=run_id
        )
        cross_doc_refs = [
            {"doc_id": h["doc_id"], "vector_id": h["vector_id"], "score": h["score"]}
            for h in cross_doc_hits
        ]
        cross_doc_block = _format_cross_doc_block(cross_doc_hits, lk)
        case_context = _build_case_context(
            row,
            lk=lk,
            verdict_label=verdict_label,
            evidence_summary=evidence_summary,
            cross_doc_block=cross_doc_block,
        )

        if run_id:
            emit_verification_event(
                run_id,
                {
                    "type": "verification_start",
                    "clause_id": row.clause_id,
                    "clause_title": row.clause_title,
                    "doc_id": event_doc_id,
                    "selected_regulations": selected_regulations or [],
                    "has_multi_reg_context": bool(multi_reg_context),
                    "rule_verdict": rule_verdict_before,
                    "cross_doc_hits": cross_doc_refs,
                },
            )

        # Problem C fix: Analyzer sees multi_reg_context upfront.
        # Problem B fix: for the Verifier it sits at the top of the template.
        _mrc_analyzer = f"\n\n{multi_reg_context}\n" if multi_reg_context else ""
        _mrc_verifier = f"{multi_reg_context}\n\n" if multi_reg_context else ""
        _xdoc_analyzer = f"\n{cross_doc_block}" if cross_doc_block else ""

        analyzer_response: dict = {}
        verifier_response: dict = {}
        for round_num in range(1, MAX_VERIFICATION_ROUNDS + 1):
            if round_num > 1:
                if agreed:
                    break
                if budget_check_between_rounds and state.get_budget().exceeded:
                    budget_stopped = True
                    break

            if run_id:
                emit_verification_event(
                    run_id,
                    {"type": "round_start", "round": round_num, "clause_id": row.clause_id},
                )
            injection_block = (
                _drain_human_injection(run_id, row.clause_id, lk) if human_injection else ""
            )

            # ---- Analyzer ----
            if round_num == 1:
                analyzer_prompt = _ANALYZER_INITIAL_TEMPLATES[lk].format(
                    clause_id=row.clause_id,
                    clause_title=row.clause_title,
                    audit_question=row.audit_question,
                    current_verdict=verdict_label,
                    gap_severity=row.gap_severity or _NOT_ASSESSED[lk],
                    evidence_summary=evidence_summary,
                    multi_reg_context=_mrc_analyzer,
                    cross_doc_context=_xdoc_analyzer,
                    case_context=case_context,
                )
            else:
                analyzer_prompt = _ANALYZER_RESPONSE_TEMPLATES[lk].format(
                    case_context=case_context,
                    verifier_challenge=json.dumps(
                        verifier_response, ensure_ascii=False, indent=2
                    ),
                )
            analyzer_prompt += injection_block

            analyzer_response, usage, actual_model = _call_llm(
                llm_completion_fn,
                _ANALYZER_SYSTEM_PROMPTS[lk],
                analyzer_prompt,
                state,
                model,
                temperature,
                analyzer_max,
                context=f"Phase 5 analyzer (clause {row.clause_id}, round {round_num})",
            )
            _merge_usage(total_usage, usage)
            if run_id:
                emit_verification_event(
                    run_id,
                    {
                        "type": "analyzer",
                        "round": round_num,
                        "clause_id": row.clause_id,
                        "content": json.dumps(analyzer_response, ensure_ascii=False),
                    },
                )

            # ---- Verifier ----
            if round_num == 1:
                verifier_prompt = _VERIFIER_CHALLENGE_TEMPLATES[lk].format(
                    multi_reg_context=_mrc_verifier,
                    case_context=case_context,
                    analyzer_position=json.dumps(
                        analyzer_response, ensure_ascii=False, indent=2
                    ),
                    regulation_text=regulation_text,
                    audit_question=row.audit_question,
                )
            else:
                verifier_prompt = _VERIFIER_FOLLOWUP_TEMPLATES[lk].format(
                    case_context=case_context,
                    analyzer_response=json.dumps(
                        analyzer_response, ensure_ascii=False, indent=2
                    ),
                    previous_challenge=json.dumps(
                        verifier_response, ensure_ascii=False, indent=2
                    ),
                )
            verifier_prompt += injection_block

            verifier_response, usage, actual_model = _call_llm(
                llm_completion_fn,
                _VERIFIER_SYSTEM_PROMPTS[lk],
                verifier_prompt,
                state,
                model,
                verifier_temperature,
                verifier_max,
                context=f"Phase 5 verifier (clause {row.clause_id}, round {round_num})",
            )
            _merge_usage(total_usage, usage)
            if run_id:
                emit_verification_event(
                    run_id,
                    {
                        "type": "verifier",
                        "round": round_num,
                        "clause_id": row.clause_id,
                        "content": json.dumps(verifier_response, ensure_ascii=False),
                    },
                )

            # ---- Agreement: Verifier "agree" AND both proposed the same verdict ----
            analyzer_verdict, _ = _proposal_fields(analyzer_response)
            verifier_verdict, _ = _proposal_fields(verifier_response)
            agreement = str(verifier_response.get("agreement_level", "") or "").strip().lower()
            agreed = (
                agreement == "agree"
                and analyzer_verdict is not None
                and analyzer_verdict == verifier_verdict
            )
            rounds.append(
                {
                    "round": round_num,
                    "analyzer": analyzer_response,
                    "verifier": verifier_response,
                    "analyzer_verdict": analyzer_verdict,
                    "verifier_verdict": verifier_verdict,
                    "agreed": agreed,
                }
            )
            if run_id:
                emit_verification_event(
                    run_id,
                    {
                        "type": "round_end",
                        "round": round_num,
                        "clause_id": row.clause_id,
                        "agreement_level": agreement,
                        "agreed": agreed,
                        "analyzer_verdict": analyzer_verdict,
                        "verifier_verdict": verifier_verdict,
                    },
                )

    except LLMCallError as exc:
        status, error = "failed", str(exc)
    except RuntimeError as exc:  # budget exhausted inside a call
        status, error = "failed", str(exc)
    except Exception as exc:
        logger.warning(
            "Phase 5 debate failed for clause %s (doc %s): %s",
            row.clause_id,
            event_doc_id,
            exc,
            exc_info=True,
        )
        status, error = "failed", f"{type(exc).__name__}: {exc}"

    outcome = {
        "row_id": row.row_id,
        "clause_id": row.clause_id,
        "status": status,
        "error": error[:1000] if error else None,
        "rounds_completed": len(rounds),
        "budget_stopped": budget_stopped,
        "rule_verdict": rule_verdict_before,
        "cross_doc_hits": cross_doc_refs,
        "multi_regulation": bool(multi_reg_context),
        "actual_model": actual_model,
    }

    if status == "failed":
        # No fabricated rounds: keep what was really exchanged, labelled.
        last = rounds[-1] if rounds else {}
        row.verification_rounds = [dict(r, debate_incomplete=True) for r in rounds]
        row.verification_agreed = None
        row.debate_verdict = {
            "analyzer": last.get("analyzer_verdict"),
            "verifier": last.get("verifier_verdict"),
            "agreed": False,
            "proposed": None,
            "applied": False,
            "gate": GATE_DEBATE_FAILED,
            "rule_verdict": rule_verdict_before,
            "unverified_documents": [],
            "covered_by_documents": [],
            "rounds": len(rounds),
            "error": outcome["error"],
        }
        outcome.update(
            {
                "agreed": None,
                "final_agreement_level": agreement or None,
                "analyzer_verdict": last.get("analyzer_verdict"),
                "verifier_verdict": last.get("verifier_verdict"),
                "proposed_verdict": None,
                "applied": False,
                "gate": GATE_DEBATE_FAILED,
                "flagged_for_ra": row.flagged_for_ra,
                "debate_verdict": row.debate_verdict,
            }
        )
        _emit_pipeline_event(
            run_id,
            {
                "type": "phase_5_error",
                "phase": "verification",
                "doc_id": event_doc_id,
                "clause_id": row.clause_id,
                "error": (error or "")[:500],
                "rounds_completed": len(rounds),
            },
        )
        return outcome

    # ---- Completed debate: guards decide what happens to the verdict ----
    last = rounds[-1]
    analyzer_verdict, analyzer_docs = _proposal_fields(last["analyzer"])
    verifier_verdict, verifier_docs = _proposal_fields(last["verifier"])
    covered = list(dict.fromkeys(analyzer_docs + verifier_docs))
    decision = decide_debate_writeback(
        rule_verdict=current_verdict,
        analyzer_verdict=analyzer_verdict,
        verifier_verdict=verifier_verdict,
        verifier_agreed=(agreement == "agree"),
        covered_by_documents=covered,
        audited_doc_text=audited_doc_text,
        audited_doc_id=row.doc_id or event_doc_id,
        enabled=bool(getattr(_cfg, "DEBATE_VERDICT_WRITEBACK", False)),
    )
    applied = False
    apply_error = None
    if decision["apply"]:
        applied, apply_error = apply_debate_writeback(
            row,
            decision["proposed"],
            rounds=len(rounds),
            analyzer_verdict=analyzer_verdict,
            verifier_verdict=verifier_verdict,
            covered_by_documents=covered,
        )
    # Both sides agreed on a different verdict but it was not applied
    # (gates 3-6, or the write-back itself refused): a human decides.
    suggestion_pending = decision["agreed"] and not applied and (
        decision["gate"] in SUGGESTION_GATES or decision["apply"]
    )

    row.verification_rounds = rounds
    row.verification_agreed = agreed
    row.flagged_for_ra = (not agreed) or suggestion_pending
    row.debate_verdict = {
        "analyzer": analyzer_verdict,
        "verifier": verifier_verdict,
        "agreed": decision["agreed"],
        "proposed": decision["proposed"],
        "applied": applied,
        "gate": decision["gate"],
        "rule_verdict": rule_verdict_before,
        "unverified_documents": decision["unverified_documents"],
        "covered_by_documents": covered,
        "rounds": len(rounds),
    }
    if apply_error:
        row.debate_verdict["apply_error"] = apply_error

    outcome.update(
        {
            "agreed": agreed,
            "final_agreement_level": agreement,
            "analyzer_verdict": analyzer_verdict,
            "verifier_verdict": verifier_verdict,
            "proposed_verdict": decision["proposed"],
            "applied": applied,
            "gate": decision["gate"],
            "flagged_for_ra": row.flagged_for_ra,
            "debate_verdict": row.debate_verdict,
        }
    )

    if run_id:
        emit_verification_event(
            run_id,
            {
                "type": "verification_complete",
                "clause_id": row.clause_id,
                "total_rounds": len(rounds),
                "agreed": agreed,
                "flagged_for_ra": row.flagged_for_ra,
                "final_agreement_level": agreement,
                "analyzer_verdict": analyzer_verdict,
                "verifier_verdict": verifier_verdict,
                "proposed_verdict": decision["proposed"],
                "writeback_applied": applied,
                "writeback_gate": decision["gate"],
                "debate_verdict": row.debate_verdict,
            },
        )
    return outcome


# ============================================================
# Phase execution
# ============================================================


def run_verification_row(
    row_state: RowState,
    state: PipelineState,
    llm_completion_fn: callable,
    model: str = "default",
    temperature: float = 0.2,
    verifier_temperature: float = 0.0,
    max_tokens: int = 16384,
    selected_regulations: list[str] | None = None,
    run_id: str = "",
    lang: str = "zh-TW",
    *,
    doc_text: Optional[str] = None,
) -> PhaseResult:
    """Execute Phase 5 cross-examination for a single row.

    Process:
        Round 1: Analyzer assesses independently → Verifier challenges
        Round 2: Analyzer responds → Verifier re-evaluates
        Round 3: (if needed) Analyzer final → Verifier final
        Every turn proposes a verdict; a round is an agreement only when the
        Verifier says "agree" AND both proposals are equal.
        All rounds emitted via SSE for real-time HTML viewing.

    Rows whose verdict is in ``Verdict.LLM_SKIP`` (full compliance, not
    applicable, insufficient data) are not debated (SKIPPED).

    Args:
        row_state: Row with Phase 1-4 results
        state: Pipeline state
        llm_completion_fn: LLM completion function
        model: Model name
        temperature: Analyzer LLM temperature (default 0.2 for creative reasoning)
        verifier_temperature: Verifier LLM temperature (default 0.0 for deterministic challenges)
        max_tokens: Max response tokens
        selected_regulations: Country regulation IDs (e.g., ['QMSR', 'EU_MDR', 'TFDA'])
        run_id: Pipeline run ID for SSE event emission
        doc_text: Text of the audited document for the write-back guard
            (loaded from the markdown store when omitted).

    Returns:
        PhaseResult — COMPLETED with the debate outcome, or FAILED with the
        error text when the debate could not finish (no fabricated rounds).
    """
    phase_result = PhaseResult(
        phase=Phase.VERIFICATION.value,
        started_at=time.time(),
    )

    try:
        if not row_state.evidence_items:
            phase_result.status = PhaseStatus.SKIPPED.value
            phase_result.output = {"reason": "No evidence items to verify"}
            phase_result.completed_at = time.time()
            return phase_result

        if row_state.verdict in Verdict.LLM_SKIP:
            phase_result.status = PhaseStatus.SKIPPED.value
            phase_result.output = {
                "reason": f"Verdict {row_state.verdict!r} is not cross-examined"
            }
            phase_result.completed_at = time.time()
            return phase_result

        audited_text = (
            doc_text if doc_text is not None else _load_audited_doc_text(row_state.doc_id)
        )
        total_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

        # Analyzer responses contain a bounded "position" (≤2000 words) → 8192 is safe.
        # Verifier challenges can include multiple 2000-word points → keep full max_tokens
        # but cap at 12288 to prevent runaway allocation on models that pad to max_tokens.
        outcome = _debate_row(
            row_state,
            state,
            llm_completion_fn,
            model=model,
            temperature=temperature,
            verifier_temperature=verifier_temperature,
            analyzer_max=min(max_tokens, 8192),
            verifier_max=min(max_tokens, 12288),
            selected_regulations=selected_regulations,
            run_id=run_id,
            lang=lang,
            event_doc_id=row_state.doc_id or "",
            audited_doc_text=audited_text,
            human_injection=True,
            budget_check_between_rounds=False,
            total_usage=total_usage,
        )
        rounds = row_state.verification_rounds

        if outcome["status"] == "failed":
            phase_result.status = PhaseStatus.FAILED.value
            phase_result.error = outcome["error"]
            phase_result.output = {
                "total_rounds": len(rounds),
                "partial": True,
                "incomplete": True,
                "rounds": rounds,
                "error": outcome["error"],
                "debate_verdict": row_state.debate_verdict,
                "cross_doc_hits": outcome["cross_doc_hits"],
                "row_results": {row_state.row_id: outcome},
            }
        else:
            phase_result.status = PhaseStatus.COMPLETED.value
            phase_result.output = {
                "total_rounds": len(rounds),
                "agreed": outcome["agreed"],
                "flagged_for_ra": row_state.flagged_for_ra,
                "final_agreement_level": outcome["final_agreement_level"],
                "rounds": rounds,
                "multi_regulation": outcome["multi_regulation"],
                "selected_regulations": selected_regulations or [],
                "debate_verdict": row_state.debate_verdict,
                "cross_doc_hits": outcome["cross_doc_hits"],
                "row_results": {row_state.row_id: outcome},
            }
        phase_result.llm_usage = total_usage
        phase_result.llm_model = model

    except Exception as e:
        phase_result.status = PhaseStatus.FAILED.value
        phase_result.error = str(e)

    phase_result.completed_at = time.time()
    return phase_result


def _merge_usage(total: dict, usage: dict) -> None:
    """Accumulate LLM usage across multiple calls."""
    for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
        total[k] = total.get(k, 0) + (usage or {}).get(k, 0)


# ============================================================
# SSE event emission (pipeline-level, all phases)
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
# Per-document Phase execution (PRIMARY)
# ============================================================


def run_verification_document(
    doc_id: str,
    rows: list[RowState],
    state: PipelineState,
    llm_completion_fn: callable,
    model: str = "default",
    temperature: float = 0.2,
    verifier_temperature: float = 0.0,
    max_tokens: int = 8192,
    selected_regulations: list[str] | None = None,
    run_id: str = "",
    lang: str = "zh-TW",
    *,
    doc_text: Optional[str] = None,
) -> PhaseResult:
    """Execute Phase 5 cross-examination for ALL clauses of one document.

    For each clause, runs the Analyzer/Verifier debate (up to 3 rounds).
    All rounds emitted via SSE for real-time HTML viewing.

    NOTE: Phase 5 is inherently per-clause (debate is clause-specific),
    but we group by document for SSE emission and state management.
    The pipeline stores the returned (document-level) result on every row of
    the document, so per-row details live in ``output["row_results"][row_id]``.

    A failed debate (LLM error after retry, budget stop inside a call) ends
    only that clause's debate: the loop continues with the next clause and the
    results already obtained are kept on their rows.  The document result is
    FAILED (error text = summary + first error) when any clause failed.

    Args:
        doc_id: Document ID
        rows: All RowState objects for this document
        state: Pipeline state
        llm_completion_fn: LLM completion function (returns dict)
        model: LLM model name
        temperature: Analyzer LLM temperature (default 0.2)
        verifier_temperature: Verifier LLM temperature (default 0.0)
        max_tokens: Max tokens per LLM call
        selected_regulations: Country regulation IDs
        run_id: Pipeline run ID for SSE emission
        doc_text: Text of the audited document for the write-back guard
            (loaded once from the markdown store when omitted).

    Returns:
        PhaseResult with aggregated verification results
    """
    phase_result = PhaseResult(
        phase=Phase.VERIFICATION.value,
        started_at=time.time(),
    )

    try:
        # Skip rows with no evidence or whose verdict is not debated:
        # full compliance (no gap), not applicable / insufficient data
        # (nothing was judged — the debate may never change them).
        rows_with_evidence = [
            r for r in rows
            if r.evidence_items and r.verdict not in Verdict.LLM_SKIP
        ]

        if not rows_with_evidence:
            phase_result.status = PhaseStatus.SKIPPED.value
            phase_result.output = {"reason": "No gaps to verify (all compliant or no evidence)"}
            phase_result.completed_at = time.time()
            return phase_result

        # Analyzer responses are bounded (position ≤ 2000 words); verifier challenges
        # can span multiple 2000-word points. Split limits to avoid wasted allocation.
        _analyzer_max = min(max_tokens, 8192)
        _verifier_max = max_tokens  # keep original (default 8192 is already conservative)

        total_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        total_agreed = 0
        total_flagged = 0
        total_failed = 0
        total_writebacks = 0
        total_suggestions = 0
        failed_clause_ids: list[str] = []
        first_error: Optional[str] = None
        row_results: dict[str, dict] = {}
        doc_title = rows[0].doc_title if rows else doc_id
        audited_text = doc_text if doc_text is not None else _load_audited_doc_text(doc_id)

        # SSE: document-level start
        _emit_pipeline_event(
            run_id,
            {
                "type": "phase_5_start",
                "phase": "verification",
                "doc_id": doc_id,
                "doc_title": doc_title,
                "clause_ids": [r.clause_id for r in rows_with_evidence],
                "clause_count": len(rows_with_evidence),
                "selected_regulations": selected_regulations or [],
            },
        )

        # Process each clause's debate (per-clause within document)
        for row in rows_with_evidence:
            # Check budget before each clause
            budget = state.get_budget()
            if budget.exceeded:
                row.verification_rounds = []
                row.verification_agreed = False
                row.flagged_for_ra = True
                total_flagged += 1
                row_results[row.row_id] = {
                    "row_id": row.row_id,
                    "clause_id": row.clause_id,
                    "status": "skipped_budget",
                    "rounds_completed": 0,
                    "flagged_for_ra": True,
                }
                continue

            outcome = _debate_row(
                row,
                state,
                llm_completion_fn,
                model=model,
                temperature=temperature,
                verifier_temperature=verifier_temperature,
                analyzer_max=_analyzer_max,
                verifier_max=_verifier_max,
                selected_regulations=selected_regulations,
                run_id=run_id,
                lang=lang,
                event_doc_id=doc_id,
                audited_doc_text=audited_text,
                human_injection=False,
                budget_check_between_rounds=True,
                total_usage=total_usage,
            )
            row_results[row.row_id] = outcome
            rounds = row.verification_rounds

            # Interaction log: persist verification dialogue for deep report export
            if run_id and rounds:
                try:
                    from src.database.interaction_log import get_interaction_log
                    import json as _json
                    _rounds_summary = _json.dumps(rounds, ensure_ascii=False)
                    get_interaction_log(run_id).log_interaction(
                        phase="verification",
                        phase_label="Phase 5 - Cross-Examination Verification",
                        doc_id=doc_id,
                        doc_title=doc_title,
                        clause_id=row.clause_id,
                        clause_title=row.clause_title,
                        llm_response=_rounds_summary,
                        model=outcome.get("actual_model") or model,
                        usage=total_usage,
                        round_number=len(rounds),
                        extra={
                            "agreed": row.verification_agreed,
                            "flagged_for_ra": row.flagged_for_ra,
                            "rounds": rounds,
                            "status": outcome["status"],
                            "debate_verdict": row.debate_verdict,
                        },
                    )
                except Exception:
                    pass

            if outcome["status"] == "failed":
                total_failed += 1
                failed_clause_ids.append(row.clause_id)
                first_error = first_error or outcome["error"]
                continue

            if row.verification_agreed:
                total_agreed += 1
            if row.flagged_for_ra:
                total_flagged += 1
            if outcome["applied"]:
                total_writebacks += 1
            elif outcome["gate"] in SUGGESTION_GATES:
                total_suggestions += 1

        if total_failed:
            phase_result.status = PhaseStatus.FAILED.value
            phase_result.error = (
                f"Phase 5: {total_failed}/{len(rows_with_evidence)} clause debate(s) "
                f"failed ({', '.join(failed_clause_ids)}): {first_error}"
            )[:2000]
        else:
            phase_result.status = PhaseStatus.COMPLETED.value
        phase_result.output = {
            "doc_id": doc_id,
            "clause_count": len(rows_with_evidence),
            "total_agreed": total_agreed,
            "total_flagged": total_flagged,
            "total_failed": total_failed,
            "failed_clause_ids": failed_clause_ids,
            "partial": bool(total_failed),
            "total_writebacks": total_writebacks,
            "total_writeback_suggestions": total_suggestions,
            "selected_regulations": selected_regulations or [],
            "row_results": row_results,
        }
        phase_result.llm_usage = total_usage
        phase_result.llm_model = model

        # SSE: document-level complete
        _emit_pipeline_event(
            run_id,
            {
                "type": "phase_5_result",
                "phase": "verification",
                "doc_id": doc_id,
                "doc_title": doc_title,
                "clause_ids": [r.clause_id for r in rows_with_evidence],
                "total_agreed": total_agreed,
                "total_flagged": total_flagged,
                "total_failed": total_failed,
                "failed_clause_ids": failed_clause_ids,
                "total_writebacks": total_writebacks,
                "total_writeback_suggestions": total_suggestions,
                "usage": total_usage,
            },
        )

    except RuntimeError as e:
        phase_result.status = PhaseStatus.FAILED.value
        phase_result.error = str(e)
        _emit_pipeline_event(
            run_id,
            {
                "type": "phase_5_error",
                "phase": "verification",
                "doc_id": doc_id,
                "error": str(e)[:500],
            },
        )

    except Exception as e:
        phase_result.status = PhaseStatus.FAILED.value
        phase_result.error = str(e)
        _emit_pipeline_event(
            run_id,
            {
                "type": "phase_5_error",
                "phase": "verification",
                "doc_id": doc_id,
                "error": str(e)[:500],
            },
        )

    phase_result.completed_at = time.time()
    return phase_result


# ============================================================
# Phase 5 Step 2: Third-Party QA Audit
# ============================================================

_QA_AUDITOR_SYSTEM_PROMPTS: dict[str, str] = {
    "zh": """你是品質管理系統的「第三方交叉詰問品質稽核員」。你的任務是獨立審查分析者（Analyzer）和驗證者（Verifier）之間的對話紀錄，判斷對話品質。

你不是分析者或驗證者的任何一方 — 你是獨立的第三方稽核員。

你需要檢查每一筆對話紀錄：
1. **問題合理性**: 分析者提出的立場和證據引用是否合理？有無捏造或不存在的證據？
2. **回答正確性**: 驗證者的質疑是否基於正確的法規內容？有無引用錯誤的條文或歪曲法規原意？
3. **邏輯一致性**: 整個辯論過程的邏輯是否連貫？有無自相矛盾？
4. **幻覺偵測**: 分析者或驗證者是否編造了不存在的文件、證據或法規條文？
5. **深度充分性**: 討論是否足夠深入，還是流於表面應付？
6. **最終結論合理性**: 最終的同意/不同意結論是否與辯論內容一致？

**評分標準（overall_score 與每條款 score，必須嚴格依照此表給分）：**

| 分數區間 | 條件說明 |
|---------|---------|
| 90–100 | 無幻覺，證據引用精確，邏輯完全連貫，質疑有深度，結論與辯論一致 |
| 70–89  | 輕微瑕疵（引用略有不精確或論述稍淺），但整體品質良好，無幻覺 |
| 50–69  | 有明顯問題（1–2 項邏輯跳躍或證據薄弱），或有疑似但未確認的幻覺 |
| 30–49  | 嚴重問題（多項矛盾、或確認幻覺、或結論與辯論不符） |
| 0–29   | 完全失效（大量捏造、無實質辯論內容、或結論完全錯誤） |

**各欄位說明：**
- `question_quality: good` = 問題具體有深度；`acceptable` = 可接受但稍淺；`poor` = 流於表面或錯誤
- `answer_accuracy: accurate` = 法規引用正確；`partially_accurate` = 部分正確；`inaccurate` = 引用錯誤
- `logic_consistency: consistent` = 全程邏輯連貫；`minor_issues` = 輕微不一致；`inconsistent` = 明顯矛盾

回答使用以下 JSON 格式：
{
  "overall_score": 0-100,
  "score_rationale": "說明 overall_score 依照上表選擇此分數區間的理由",
  "clause_audits": [
    {
      "clause_id": "條款編號",
      "score": 0-100,
      "score_rationale": "說明此條款評分依據",
      "question_quality": "good | acceptable | poor",
      "answer_accuracy": "accurate | partially_accurate | inaccurate",
      "hallucination_detected": false,
      "hallucination_details": "幻覺具體內容（若有）",
      "logic_consistency": "consistent | minor_issues | inconsistent",
      "depth_sufficient": true,
      "conclusion_reasonable": true,
      "issues": ["具體問題描述"]
    }
  ],
  "summary": "整體審查摘要（2-3 句話）",
  "recommendations": ["改善建議"]
}""",
    "en": """You are the "Third-Party Cross-Examination Quality Auditor" for a Quality Management System. Your task is to independently review the debate transcripts between the Analyzer and the Verifier and assess dialogue quality.

You are neither the Analyzer nor the Verifier — you are an independent third-party auditor.

Review each debate record for:
1. **Question reasonableness**: Are the Analyzer's position and evidence citations reasonable? Any fabricated or non-existent evidence?
2. **Answer correctness**: Are the Verifier's challenges based on accurate regulatory content? Any misquoted clauses or distorted regulatory intent?
3. **Logic consistency**: Is the reasoning throughout the debate coherent? Any self-contradictions?
4. **Hallucination detection**: Did either party fabricate non-existent documents, evidence, or regulatory clauses?
5. **Depth sufficiency**: Is the discussion substantive, or superficial?
6. **Conclusion reasonableness**: Does the final agree/disagree conclusion align with the debate content?

**Scoring criteria (overall_score and per-clause score — apply strictly):**

| Score range | Criteria |
|-------------|----------|
| 90–100 | No hallucinations, precise evidence citations, fully coherent logic, substantive challenges, conclusion matches debate |
| 70–89  | Minor flaws (slightly imprecise citations or shallow arguments), overall good quality, no hallucinations |
| 50–69  | Notable issues (1–2 logic jumps or weak evidence), or suspected but unconfirmed hallucinations |
| 30–49  | Serious issues (multiple contradictions, confirmed hallucinations, or conclusion inconsistent with debate) |
| 0–29   | Complete failure (extensive fabrication, no substantive debate, or entirely wrong conclusion) |

**Field definitions:**
- `question_quality: good` = specific and substantive; `acceptable` = adequate but shallow; `poor` = superficial or incorrect
- `answer_accuracy: accurate` = regulatory citations correct; `partially_accurate` = partially correct; `inaccurate` = citations wrong
- `logic_consistency: consistent` = fully coherent; `minor_issues` = slight inconsistencies; `inconsistent` = clear contradictions

Respond using the following JSON format:
{
  "overall_score": 0-100,
  "score_rationale": "Explain which score band was chosen and why",
  "clause_audits": [
    {
      "clause_id": "clause number",
      "score": 0-100,
      "score_rationale": "Explain scoring basis for this clause",
      "question_quality": "good | acceptable | poor",
      "answer_accuracy": "accurate | partially_accurate | inaccurate",
      "hallucination_detected": false,
      "hallucination_details": "Specific hallucination content (if any)",
      "logic_consistency": "consistent | minor_issues | inconsistent",
      "depth_sufficient": true,
      "conclusion_reasonable": true,
      "issues": ["Specific issue description"]
    }
  ],
  "summary": "Overall review summary (2-3 sentences)",
  "recommendations": ["Improvement suggestions"]
}""",
    "ja": """あなたは品質マネジメントシステムの「第三者相互尋問品質監査員」です。あなたの任務は、分析者（Analyzer）と検証者（Verifier）間の対話記録を独立して審査し、対話品質を判定することです。

あなたは分析者でも検証者でもありません — 独立した第三者監査員です。

各対話記録について以下を確認してください：
1. **質問の合理性**: 分析者の立場と証拠引用は合理的か？捏造または存在しない証拠はないか？
2. **回答の正確性**: 検証者の質疑は正確な規制内容に基づいているか？誤った条項引用や規制の歪曲はないか？
3. **論理の一貫性**: 議論全体の論理は一貫しているか？自己矛盾はないか？
4. **ハルシネーション検出**: いずれかの当事者が存在しない文書、証拠、規制条項を捏造していないか？
5. **議論の深さ**: 議論は十分に実質的か、表面的な対応に留まっていないか？
6. **結論の合理性**: 最終的な同意/不同意の結論は議論内容と一致しているか？

**採点基準（overall_scoreおよび各条項score — 厳密に適用）：**

| スコア範囲 | 基準 |
|-----------|------|
| 90–100 | ハルシネーションなし、証拠引用が正確、論理が完全に一貫、質疑が実質的、結論が議論と一致 |
| 70–89  | 軽微な欠点（引用がやや不正確または議論がやや浅い）、全体的に良質、ハルシネーションなし |
| 50–69  | 顕著な問題（1〜2箇所の論理的飛躍または証拠が薄弱）、または疑わしいが未確認のハルシネーション |
| 30–49  | 深刻な問題（複数の矛盾、確認されたハルシネーション、または結論と議論の不一致） |
| 0–29   | 完全な失敗（広範な捏造、実質的な議論なし、または結論が完全に誤り） |

**フィールド定義：**
- `question_quality: good` = 具体的で実質的；`acceptable` = 許容範囲だが浅い；`poor` = 表面的または誤り
- `answer_accuracy: accurate` = 規制引用が正確；`partially_accurate` = 部分的に正確；`inaccurate` = 引用が誤り
- `logic_consistency: consistent` = 完全に一貫；`minor_issues` = 軽微な不一致；`inconsistent` = 明らかな矛盾

以下のJSON形式で回答してください：
{
  "overall_score": 0-100,
  "score_rationale": "どのスコア帯を選択したか、その理由を説明",
  "clause_audits": [
    {
      "clause_id": "条項番号",
      "score": 0-100,
      "score_rationale": "この条項の採点根拠を説明",
      "question_quality": "good | acceptable | poor",
      "answer_accuracy": "accurate | partially_accurate | inaccurate",
      "hallucination_detected": false,
      "hallucination_details": "ハルシネーションの具体的な内容（ある場合）",
      "logic_consistency": "consistent | minor_issues | inconsistent",
      "depth_sufficient": true,
      "conclusion_reasonable": true,
      "issues": ["具体的な問題の説明"]
    }
  ],
  "summary": "全体的な審査サマリー（2〜3文）",
  "recommendations": ["改善提案"]
}""",
}

_QA_AUDITOR_USER_TEMPLATES: dict[str, str] = {
    "zh": """## 第三方品質稽核任務

請審查以下 {clause_count} 筆交叉詰問對話紀錄：

**文件**: {doc_id} — {doc_title}
**涉及法規**: {regulations}

### 對話紀錄

{debate_transcripts}

請對每一筆對話給出品質評分和具體問題。""",
    "en": """## Third-Party Quality Audit Task

Please review the following {clause_count} cross-examination debate transcripts:

**Document**: {doc_id} — {doc_title}
**Regulations involved**: {regulations}

### Debate Transcripts

{debate_transcripts}

Provide quality scores and specific issues for each debate.""",
    "ja": """## 第三者品質監査タスク

以下の {clause_count} 件の相互尋問対話記録を審査してください：

**文書**: {doc_id} — {doc_title}
**関連規制**: {regulations}

### 対話記録

{debate_transcripts}

各対話の品質スコアと具体的な問題点を提供してください。""",
}


_TRANSCRIPT_LABELS: dict[str, dict[str, str]] = {
    "zh": {
        "clause": "條款",
        "audit_question": "稽核問題",
        "verdict": "判定結果",
        "conclusion": "最終結論",
        "agreed": "同意",
        "disagreed": "不同意（標記 RA 覆審）",
        "round": "輪次",
        "analyzer": "分析者",
        "position": "立場",
        "evidence": "證據",
        "verifier": "驗證者",
        "challenge": "質疑",
        "assessment": "評語",
        "truncated": "...（已截斷）",
        "proposals": "提出判定",
        "incomplete": "未完成（模型呼叫失敗，辯論中斷）",
    },
    "en": {
        "clause": "Clause",
        "audit_question": "Audit Question",
        "verdict": "Verdict",
        "conclusion": "Final Conclusion",
        "agreed": "Agreed",
        "disagreed": "Disagreed (Flagged for RA Review)",
        "round": "Round",
        "analyzer": "Analyzer",
        "position": "Position",
        "evidence": "Evidence",
        "verifier": "Verifier",
        "challenge": "Challenge",
        "assessment": "Assessment",
        "truncated": "...(truncated)",
        "proposals": "Proposed verdicts",
        "incomplete": "Incomplete (debate interrupted by a failed model call)",
    },
    "ja": {
        "clause": "条項",
        "audit_question": "監査質問",
        "verdict": "判定結果",
        "conclusion": "最終結論",
        "agreed": "同意",
        "disagreed": "不同意（RA再審フラグ）",
        "round": "ラウンド",
        "analyzer": "分析者",
        "position": "立場",
        "evidence": "証拠",
        "verifier": "検証者",
        "challenge": "質疑",
        "assessment": "評価",
        "truncated": "...（省略）",
        "proposals": "提示判定",
        "incomplete": "未完了（モデル呼び出し失敗により議論が中断）",
    },
}


def _build_debate_transcript(
    clause_id: str,
    clause_title: str,
    audit_question: str,
    verdict: str,
    rounds: list[dict],
    agreed: Optional[bool],
    lang: str = "zh-TW",
) -> str:
    lk = _lang_key(lang)
    lb = _TRANSCRIPT_LABELS[lk]
    if agreed is None or any(
        isinstance(rd, dict) and rd.get("debate_incomplete") for rd in rounds
    ):
        conclusion = lb["incomplete"]
    else:
        conclusion = lb["agreed"] if agreed else lb["disagreed"]
    parts = [
        f"--- {lb['clause']} {clause_id}: {clause_title} ---",
        f"{lb['audit_question']}: {audit_question}",
        f"{lb['verdict']}: {verdict}",
        f"{lb['conclusion']}: {conclusion}",
        "",
    ]
    for rd in rounds:
        if not isinstance(rd, dict):
            continue
        round_num = rd.get("round", "?")
        # Turns are model JSON: any field may have an unexpected type (a dict
        # where text was asked for, …) — coerce instead of crashing the audit.
        analyzer = rd.get("analyzer")
        analyzer = analyzer if isinstance(analyzer, dict) else {}
        verifier = rd.get("verifier")
        verifier = verifier if isinstance(verifier, dict) else {}

        a_position = str(analyzer.get("position", analyzer.get("response", "")))[:800]
        a_confidence = analyzer.get(
            "confidence", analyzer.get("revised_confidence", "N/A")
        )
        a_evidence = analyzer.get(
            "key_evidence", analyzer.get("additional_evidence", [])
        )
        if isinstance(a_evidence, dict):
            a_evidence = list(a_evidence.values())
        elif not isinstance(a_evidence, list):
            a_evidence = [a_evidence] if a_evidence else []

        v_agreement = verifier.get("agreement_level", "N/A")
        v_challenges = verifier.get(
            "challenges", verifier.get("remaining_concerns", [])
        )
        v_assessment = str(verifier.get("overall_assessment") or "")[:600]

        parts.append(f"  {lb['round']} {round_num}:")
        parts.append(f"    {lb['analyzer']}: confidence={a_confidence}")
        parts.append(f"    {lb['position']}: {a_position}")
        if a_evidence:
            parts.append(f"    {lb['evidence']}: {', '.join(str(e)[:80] for e in a_evidence[:3])}")
        parts.append(f"    {lb['verifier']}: agreement={v_agreement}")
        if isinstance(v_challenges, list) and v_challenges:
            for ch in v_challenges[:2]:
                if isinstance(ch, dict):
                    parts.append(f"    {lb['challenge']}: {str(ch.get('point', ch))[:150]}")
                else:
                    parts.append(f"    {lb['challenge']}: {str(ch)[:150]}")
        if v_assessment:
            parts.append(f"    {lb['assessment']}: {v_assessment}")
        if rd.get("analyzer_verdict") or rd.get("verifier_verdict"):
            parts.append(
                f"    {lb['proposals']}: {lb['analyzer']}={rd.get('analyzer_verdict') or 'N/A'}"
                f" / {lb['verifier']}={rd.get('verifier_verdict') or 'N/A'}"
            )
        parts.append("")

    return "\n".join(parts)


# ---- QA auditor reply: type coercion (the reply is model JSON) ----

_QA_BOOL_FIELDS = ("hallucination_detected", "depth_sufficient", "conclusion_reasonable")
_QA_TEXT_FIELDS = (
    "score_rationale",
    "question_quality",
    "answer_accuracy",
    "logic_consistency",
    "hallucination_details",
)


def _qa_score(value) -> Optional[float]:
    """A 0–100 auditor score (int when whole), or None when not a usable number.

    Accepts numbers and numeric strings ("85", "85/100", "85%"); booleans,
    NaN and values outside 0–100 are not scores.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip().rstrip("%").split("/", 1)[0].strip()
        try:
            value = float(text)
        except ValueError:
            return None
    if not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or not 0 <= number <= 100:
        return None
    return int(number) if number.is_integer() else round(number, 1)


def _qa_text(value) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def _qa_text_list(value) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [_qa_text(v) for v in value if v not in (None, "")]


def _clean_clause_audits(raw) -> list[dict]:
    """The usable clause audits of a QA reply: dicts with a clause id and a
    numeric score, yes/no fields as real booleans (``"false"`` is truthy),
    text fields as strings, ``issues`` as a list of strings.  Anything else
    is dropped — it must not become a score."""
    cleaned: list[dict] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        clause_id = _qa_text(item.get("clause_id")).strip()
        score = _qa_score(item.get("score"))
        if not clause_id or score is None:
            logger.debug("Phase 5 QA audit: unusable clause audit dropped: %r", item)
            continue
        audit = dict(item, clause_id=clause_id, score=score)
        for key in _QA_BOOL_FIELDS:
            if key in audit:
                audit[key] = _as_bool(audit[key])
        for key in _QA_TEXT_FIELDS:
            if key in audit:
                audit[key] = _qa_text(audit[key])
        if "issues" in audit:
            audit["issues"] = _qa_text_list(audit["issues"])
        cleaned.append(audit)
    return cleaned


def run_qa_audit_document(
    doc_id: str,
    rows: list,
    state,
    llm_completion_fn: callable,
    model: str = "default",
    temperature: float = 0.3,
    max_tokens: int = 8192,
    selected_regulations: list[str] | None = None,
    run_id: str = "",
    lang: str = "zh-TW",
) -> dict:
    from src.analysis.risk_matrix import VERDICT_DISPLAY

    lk = _lang_key(lang)
    label_key = "label_en" if lk == "en" else "label_ja" if lk == "ja" else "label_zh"

    rows_with_debates = [
        r
        for r in rows
        if getattr(r, "verification_rounds", None) and len(r.verification_rounds) > 0
    ]

    if not rows_with_debates:
        return {
            "overall_score": 0,
            "clause_audits": [],
            "summary": "No debate transcripts to audit.",
            "recommendations": [],
            "skipped": True,
        }

    budget = state.get_budget()
    if budget.exceeded:
        return {
            "overall_score": 0,
            "clause_audits": [],
            "summary": "Budget exceeded, QA audit skipped.",
            "recommendations": [],
            "skipped": True,
        }

    transcripts = []
    for row in rows_with_debates:
        verdict_info = VERDICT_DISPLAY.get(row.verdict or "", {})
        verdict_label = verdict_info.get(
            label_key, verdict_info.get("label_zh", row.verdict or _NOT_VERDICTED[lk])
        )
        transcript = _build_debate_transcript(
            clause_id=row.clause_id,
            clause_title=row.clause_title,
            audit_question=row.audit_question,
            verdict=verdict_label,
            rounds=row.verification_rounds,
            agreed=row.verification_agreed,
            lang=lang,
        )
        transcripts.append(transcript)

    combined_transcripts = "\n\n".join(transcripts)
    if len(combined_transcripts) > 12000:
        combined_transcripts = (
            combined_transcripts[:12000]
            + "\n\n"
            + _TRANSCRIPT_LABELS[lk]["truncated"]
        )

    doc_title = rows[0].doc_title if rows else doc_id
    regulations_str = (
        ", ".join(selected_regulations) if selected_regulations else "ISO 13485"
    )

    user_prompt = _QA_AUDITOR_USER_TEMPLATES[lk].format(
        clause_count=len(rows_with_debates),
        doc_id=doc_id,
        doc_title=doc_title,
        regulations=regulations_str,
        debate_transcripts=combined_transcripts,
    )

    if run_id:
        emit_verification_event(
            run_id,
            {
                "type": "qa_audit_start",
                "doc_id": doc_id,
                "clause_count": len(rows_with_debates),
            },
        )

    try:
        response, usage, _actual_model = _call_llm(
            llm_completion_fn,
            _QA_AUDITOR_SYSTEM_PROMPTS[lk],
            user_prompt,
            state,
            model,
            temperature,
            max_tokens,
            context=f"Phase 5 QA audit (doc {doc_id})",
        )

        # A reply without at least one clause audit carrying a numeric score
        # is a FAILED audit (same path as an "[ERROR]" reply below): scoring
        # it 0 would be a fabricated score that drags averages down.
        clause_audits = _clean_clause_audits(response.get("clause_audits"))
        if not clause_audits:
            raise LLMCallError(
                f"Phase 5 QA audit (doc {doc_id}): the reply has no usable "
                "clause_audits (a list of clause audits with numeric scores)"
            )
        overall_score = _qa_score(response.get("overall_score"))
        overall_derived = overall_score is None
        if overall_derived:
            # Callers average overall_score: derive it from the auditor's own
            # clause scores rather than inventing one.
            overall_score = _qa_score(
                sum(a["score"] for a in clause_audits) / len(clause_audits)
            )

        audit_by_clause: dict[str, dict] = {}
        for audit in clause_audits:
            audit_by_clause.setdefault(audit["clause_id"], audit)
            number = re.search(r"\d+(?:\.\d+)+", audit["clause_id"])
            if number:  # "Clause 7.3.2" → "7.3.2"
                audit_by_clause.setdefault(number.group(0), audit)
        matches = [audit_by_clause.get(row.clause_id) for row in rows_with_debates]
        if all(m is None for m in matches):
            # The reply covers none of the audited rows (the model renumbered
            # the clauses): its scores belong to nothing we audited, so this is
            # a failed audit, not a document score.
            raise LLMCallError(
                f"Phase 5 QA audit (doc {doc_id}): the reply's clause ids match "
                "none of the audited clauses"
            )
        not_audited: list[str] = []
        for row, clause_audit in zip(rows_with_debates, matches):
            # A clause the auditor did not cover has NO score (not 0).
            if clause_audit is not None and clause_audit["clause_id"] != row.clause_id:
                # Normalise at the source so consumers can look rows up by
                # exact id; keep what the model wrote.
                clause_audit.setdefault("clause_id_raw", clause_audit["clause_id"])
                clause_audit["clause_id"] = row.clause_id
            row.qa_audit = clause_audit
            if clause_audit is None:
                not_audited.append(row.clause_id)

        result = {
            "overall_score": overall_score,
            "clause_audits": clause_audits,
            "summary": _qa_text(response.get("summary")),
            "recommendations": _qa_text_list(response.get("recommendations")),
            "llm_usage": usage,
            "llm_model": _actual_model,
            "doc_id": doc_id,
            "clause_count": len(rows_with_debates),
            "clauses_not_audited": not_audited,
            "overall_score_derived": overall_derived,
            "skipped": False,
        }

        if run_id:
            emit_verification_event(
                run_id,
                {
                    "type": "qa_audit_complete",
                    "doc_id": doc_id,
                    "overall_score": result["overall_score"],
                    "clause_count": len(rows_with_debates),
                    "summary": result["summary"][:200],
                },
            )

        return result

    except LLMCallError as e:
        # The model call failed (after one retry) or never returned a JSON
        # object.  Do NOT fabricate scores: no row gets a qa_audit entry and
        # the result is marked failed so callers can leave it out of averages.
        logger.warning("Phase 5 QA audit failed for doc %s: %s", doc_id, e)
        if run_id:
            emit_verification_event(
                run_id,
                {
                    "type": "qa_audit_complete",
                    "doc_id": doc_id,
                    "overall_score": None,
                    "clause_count": len(rows_with_debates),
                    "failed": True,
                    "error": str(e)[:500],
                },
            )
        return {
            "overall_score": 0,
            "clause_audits": [],
            "summary": f"QA audit failed: {str(e)[:200]}",
            "recommendations": [],
            "skipped": True,
            "failed": True,
            "error": str(e)[:500],
        }
    except RuntimeError:
        return {
            "overall_score": 0,
            "clause_audits": [],
            "summary": "QA audit failed: budget exceeded.",
            "recommendations": [],
            "skipped": True,
        }
    except Exception as e:
        # Unexpected crash: a failed audit too — without ``failed`` the
        # pipeline would average this placeholder 0 into qa_audit_summary.
        logger.warning("Phase 5 QA audit crashed for doc %s: %s", doc_id, e, exc_info=True)
        return {
            "overall_score": 0,
            "clause_audits": [],
            "summary": f"QA audit failed: {str(e)[:200]}",
            "recommendations": [],
            "skipped": True,
            "failed": True,
            "error": str(e)[:200],
        }
