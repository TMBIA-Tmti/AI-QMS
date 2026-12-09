/**
 * AI-QMS Report — verdict display helpers (pure functions, no DOM access)
 * =======================================================================
 *
 * The pipeline produces five verdicts (risk_matrix.Verdict):
 *   assessed       — full_compliance / partial_compliance / non_compliance
 *   cannot judge   — insufficient_data / not_applicable
 * plus a machine-readable reason per row (risk_matrix.VerdictBasis).
 *
 * Everything that labels, colours, counts or summarises verdicts on the
 * report page goes through this file so the five verdicts are handled the
 * same way everywhere (table, detail panel, SSE feed, summary cards).
 *
 * Kept free of DOM access so it can be loaded by Node for tests:
 *   const RV = require("./report_verdicts.js");
 * In the browser it is exposed as window.__reportVerdicts.
 *
 * Every function that needs text takes the page's translate function
 * `t(key, params)` (window.__i18n.t) — it returns the key itself when a
 * translation is missing, which is detected and replaced by a fallback.
 */

(function (root, factory) {
    "use strict";
    const api = factory();
    if (typeof module === "object" && module && module.exports) {
        module.exports = api;
    }
    if (root) {
        root.__reportVerdicts = api;
    }
})(typeof window !== "undefined" ? window : null, function () {
    "use strict";

    // Mirrors risk_matrix.Verdict.ASSESSED / UNASSESSED.
    const ASSESSED = ["full_compliance", "partial_compliance", "non_compliance"];
    const UNASSESSED = ["insufficient_data", "not_applicable"];
    const ALL = ASSESSED.concat(UNASSESSED);

    // Mirrors risk_matrix.VERDICT_DISPLAY icons.
    const ICONS = {
        full_compliance: "✅",
        partial_compliance: "⚠️",
        non_compliance: "❌",
        insufficient_data: "⬜",
        not_applicable: "➖",
    };

    // CSS badge class per verdict.  The two "cannot judge" verdicts get
    // neutral (grey) styles that are distinct from pass / partial / fail.
    const BADGE_CLASS = {
        full_compliance: "badge-full",
        partial_compliance: "badge-partial",
        non_compliance: "badge-non",
        insufficient_data: "badge-insufficient",
        not_applicable: "badge-na",
    };

    // English fallbacks used only when no translation is available at all.
    const FALLBACK_LABELS = {
        full_compliance: "Full Compliance",
        partial_compliance: "Partial Compliance",
        non_compliance: "Non-Compliance",
        insufficient_data: "Insufficient Data",
        not_applicable: "Not Applicable",
    };

    // Mirrors risk_matrix.VerdictBasis.ALL.
    const BASES = [
        "rule_engine",
        "not_analyzed",
        "analysis_failed",
        "no_content",
        "conversion_loss",
        "blank_template",
        "no_evidence_items",
        "not_applicable",
        "debate_writeback",
    ];

    // Outcomes of the cross-examination write-back guard (debate_verdict.gate).
    // (src/analysis/debate_guards.py GATE_* plus "debate_failed" from verifier.py)
    const GATES = [
        "debate_failed",
        "passed",
        "not_agreed",
        "same_as_rule",
        "rule_verdict_locked",
        "invalid_target",
        "covered_by_unverified",
        "writeback_disabled",
    ];

    // Values of EvidenceItem.analysis_status for items the model never judged.
    const EVIDENCE_UNASSESSED = ["not_analyzed", "analysis_failed"];

    const DASH = "—";

    function isKnownVerdict(verdict) {
        return ALL.indexOf(verdict) !== -1;
    }

    function isAssessed(verdict) {
        return ASSESSED.indexOf(verdict) !== -1;
    }

    function isUnassessed(verdict) {
        return UNASSESSED.indexOf(verdict) !== -1;
    }

    /**
     * Translate `key`; return `fallback` when there is no translation
     * (window.__i18n.t returns the key itself for a missing entry).
     */
    function translate(t, key, params, fallback) {
        if (typeof t !== "function") return fallback;
        let s;
        try {
            s = t(key, params || undefined);
        } catch (_) {
            return fallback;
        }
        return (typeof s === "string" && s && s !== key) ? s : fallback;
    }

    /** Remove a leading icon from a translated label (some locales embed it). */
    function stripIcon(label, icon) {
        let s = String(label == null ? "" : label).trim();
        if (icon) {
            const bare = icon.replace(/️/g, "");
            if (s.indexOf(icon) === 0) s = s.slice(icon.length);
            else if (bare && s.indexOf(bare) === 0) s = s.slice(bare.length);
            s = s.replace(/^️/, "").trim();
        }
        return s;
    }

    /**
     * Describe a verdict for display.
     * @returns {{known:boolean, missing:boolean, icon:string, label:string,
     *            cls:string, title:string, raw:string}}
     *   missing — no verdict yet (null / "")
     *   unknown — label is a dash and the raw value goes into `title`
     */
    function describeVerdict(verdict, t) {
        if (verdict == null || verdict === "") {
            return { known: false, missing: true, icon: "", label: DASH, cls: "badge-insufficient", title: "", raw: "" };
        }
        const raw = String(verdict);
        if (!isKnownVerdict(raw)) {
            return {
                known: false,
                missing: false,
                icon: "",
                label: DASH,
                cls: "badge-unknown",
                title: translate(t, "verdictInfo.unknownValue", { value: raw }, raw),
                raw: raw,
            };
        }
        const icon = ICONS[raw];
        const label = stripIcon(translate(t, "verdict." + raw, null, FALLBACK_LABELS[raw]), icon) || FALLBACK_LABELS[raw];
        return { known: true, missing: false, icon: icon, label: label, cls: BADGE_CLASS[raw], title: "", raw: raw };
    }

    /** "✅ Full Compliance" — or a dash for a missing / unknown verdict. */
    function verdictText(verdict, t) {
        const d = describeVerdict(verdict, t);
        return d.known ? (d.icon + " " + d.label) : d.label;
    }

    /** True when the basis is worth showing next to the verdict. */
    function shouldShowBasis(basis) {
        return !!basis && basis !== "rule_engine";
    }

    /**
     * Human-readable verdict basis.
     * @param {boolean} short — short tag for table cells; long sentence otherwise
     */
    function basisLabel(basis, t, short) {
        if (!basis) return "";
        const raw = String(basis);
        if (BASES.indexOf(raw) === -1) return raw;
        const key = (short ? "verdictBasisShort." : "verdictBasis.") + raw;
        return translate(t, key, null, raw);
    }

    /** Label for doc_content_status ("no_content" | "conversion_loss" | "blank_template"). */
    function contentStatusLabel(status, t) {
        if (!status) return "";
        return basisLabel(status, t, false);
    }

    /**
     * Count verdicts.  Compliance rate and findings are computed over the
     * ASSESSED verdicts only; the two "cannot judge" verdicts are reported
     * separately and never counted as findings.
     *
     * @param {Object} distribution — {verdict: count} (summary.verdict_distribution)
     * @param {number} total — total number of rows (rows without a verdict are "pending")
     */
    function tally(distribution, total) {
        const d = distribution || {};
        const n = (k) => Math.max(0, Number(d[k]) || 0);
        const full = n("full_compliance");
        const partial = n("partial_compliance");
        const non = n("non_compliance");
        const insufficient = n("insufficient_data");
        const notApplicable = n("not_applicable");
        let other = 0;
        Object.keys(d).forEach((k) => {
            if (!isKnownVerdict(k)) other += n(k);
        });
        const assessed = full + partial + non;
        const unassessed = insufficient + notApplicable;
        const judged = assessed + unassessed + other;
        const tot = Math.max(Number(total) || 0, judged);
        return {
            full: full,
            partial: partial,
            non: non,
            insufficient: insufficient,
            notApplicable: notApplicable,
            other: other,
            assessed: assessed,
            unassessed: unassessed,
            pending: tot - judged,
            findings: partial + non,
            rate: assessed > 0 ? full / assessed : null,
            total: tot,
        };
    }

    /** Build a verdict distribution from flat rows and tally it. */
    function tallyRows(rows) {
        const dist = {};
        let total = 0;
        (rows || []).forEach((r) => {
            total += 1;
            const v = r && r.verdict;
            if (v) dist[v] = (dist[v] || 0) + 1;
        });
        return tally(dist, total);
    }

    /** 0.625 → "62.5%"; null → "—". */
    function formatRate(rate) {
        if (rate == null || !isFinite(rate)) return DASH;
        return (Math.round(rate * 1000) / 10) + "%";
    }

    /**
     * Compact description of the cross-examination verdict proposal.
     * @returns {{sides:string, agreement:string, outcome:string, text:string}}
     */
    function debateSummary(dv, t) {
        if (!dv || typeof dv !== "object") return { sides: "", agreement: "", outcome: "", text: "" };
        const none = translate(t, "verdictInfo.noProposal", null, "no proposal");
        const side = (v) => (v ? verdictText(v, t) : none);
        const sides = translate(
            t, "verdictInfo.debateLine",
            { analyzer: side(dv.analyzer), verifier: side(dv.verifier) },
            "Analyzer: " + side(dv.analyzer) + " · Verifier: " + side(dv.verifier)
        );
        const proposed = dv.proposed || (dv.agreed ? dv.analyzer : null);
        const agreement = dv.agreed === true
            ? translate(t, "verdictInfo.debateAgreed", { proposed: side(proposed) }, "both sides agreed on " + side(proposed))
            : translate(t, "verdictInfo.debateNotAgreed", null, "the two sides did not agree");
        let outcome = "";
        if (dv.gate) {
            const gate = String(dv.gate);
            const docs = Array.isArray(dv.unverified_documents) && dv.unverified_documents.length
                ? dv.unverified_documents.join(", ")
                : DASH;
            outcome = GATES.indexOf(gate) !== -1
                ? translate(t, "debateGate." + gate, { docs: docs }, gate)
                : translate(t, "debateGate.unknown", { gate: gate }, gate);
        } else if (dv.applied === true) {
            outcome = translate(t, "debateGate.passed", null, "applied");
        }
        // Applied, then undone through "restore original" (applied is false again).
        if (dv.reverted === true) {
            outcome = translate(t, "debateGate.reverted", null, "written back, then reverted");
        }
        const err = dv.error || dv.apply_error;
        if (err) outcome = [outcome, String(err)].filter(Boolean).join(": ");
        const text = [sides, [agreement, outcome].filter(Boolean).join(" — ")].filter(Boolean).join("; ");
        return { sides: sides, agreement: agreement, outcome: outcome, text: text };
    }

    /**
     * Classify an evidence item for display.
     * @returns {"found"|"inadequate"|"not_analyzed"|"analysis_failed"|"missing"}
     */
    function evidenceStatus(item) {
        if (!item) return "missing";
        if (item.found) return item.is_inadequate ? "inadequate" : "found";
        if (EVIDENCE_UNASSESSED.indexOf(item.analysis_status) !== -1) return item.analysis_status;
        return "missing";
    }

    return {
        ASSESSED: ASSESSED,
        UNASSESSED: UNASSESSED,
        ALL: ALL,
        ICONS: ICONS,
        BADGE_CLASS: BADGE_CLASS,
        BASES: BASES,
        GATES: GATES,
        DASH: DASH,
        isKnownVerdict: isKnownVerdict,
        isAssessed: isAssessed,
        isUnassessed: isUnassessed,
        translate: translate,
        stripIcon: stripIcon,
        describeVerdict: describeVerdict,
        verdictText: verdictText,
        shouldShowBasis: shouldShowBasis,
        basisLabel: basisLabel,
        contentStatusLabel: contentStatusLabel,
        tally: tally,
        tallyRows: tallyRows,
        formatRate: formatRate,
        debateSummary: debateSummary,
        evidenceStatus: evidenceStatus,
    };
});
