"""Self-refine layer — LLM-driven critique + refinement loop.

Replaces the scattered mechanical retry guards (_QUALITY_THRESHOLDS,
_RETRY_PREAMBLE, _passes_quality_gate, hardcoded numeral substitutions,
per-artifact word-count floors) with a single dynamic loop:

    generate → critique → refine → critique → refine → ... (max N)

The critic is a small Gemini Flash Lite call that takes:
    - the original user query (free text)
    - the typed UserIntent (the grounding — derived per-request by the
      orchestrator's intent extractor)
    - the response so far

…and returns a structured Critique listing specific violations of the
intent. The refiner is a Gemini Flash call that rewrites the response to
fix the violations the critic surfaced.

Why this design vs. the old hardcoded gates:
    - The critic derives WHAT to check FROM the intent fields. Add a new
      intent field tomorrow and the critic checks it without code edits.
    - The refiner derives WHAT to fix from the violations the critic
      surfaces. No hardcoded "stronger preamble" per artifact.
    - When the user invents a new directive (e.g. "keep all numerals
      and section names in English"), the critic catches native-script
      digit leakage and translated Act names, and the refiner rewrites
      them — without me adding a regex.

Cost: 1 critique call (Flash Lite, ~$0.0001) per iteration. Refine call
only when violations found (Flash). Max 2 iterations.

Skip-when-trivial: we don't call the critic when intent is missing /
low-confidence / has no explicit directives. Saves the cost for
queries the loop can't help.

Important grounding (from 2026 research on self-correction):
    Self-critique WITHOUT grounding can DEGRADE quality. The critic
    here ALWAYS reasons against the structured UserIntent — never
    against free-form "is this good?" prompts. The intent IS the
    constitution.

See docs/intent_layer_implementation_plan.md (intent layer) for the
typed UserIntent the critic uses as ground truth.
"""
from __future__ import annotations

import asyncio
from enum import Enum
from threading import Lock
from typing import Any, Awaitable, Callable, Literal, Optional

from pydantic import BaseModel, Field, ConfigDict
from langchain_core.prompts import ChatPromptTemplate

from config.intent import LegalArtifact, UserIntent, default_intent
from config.prompts import INJECTION_GUARD_PREAMBLE, wrap_untrusted
from core.audit_status import mark_unverified
from core.clients import get_gemini_flash_full, get_gemini_flash_lite
from core.logger import get_logger, log_time, short_err
from core.token_tracker import record as _record_tokens

log = get_logger("SelfRefine")


# ---------------------------------------------------------------------------
# Fail-closed verifier signalling
# ---------------------------------------------------------------------------
#
# Every verifier layer MUST fail closed on transport/parse/timeout errors —
# a silent-pass default (passes=True, confidence=0.0) is a P0 bug that lets
# the exact wrong-language / hallucination-substitution defects the layer
# exists to catch ship as "passed" in the logs. See
# `_harness_audit_2026_09_09.md` finding #4 and CLAUDE.md
# "Verifier fail-closed discipline".
#
# When the critic cannot run we surface a synthetic Violation with
# ``field=VERIFIER_UNAVAILABLE_FIELD``; downstream code detects this and
# routes to the "unverified" path (attempt one fallback refine, mark the
# response envelope, ship). Never silently pass.
VERIFIER_UNAVAILABLE_FIELD = "verifier_unavailable"


class AuditOutcome(str, Enum):
    """Terminal outcome of a ``self_refine`` invocation.

    Emitted on the ``self_refine_completed`` log line so an operator can
    grep for silent regressions.
    """
    skipped = "skipped"
    passed = "passed"
    refined_and_passed = "refined_and_passed"
    refined_and_failed = "refined_and_failed"
    unverified_critic_failed = "unverified_critic_failed"
    unverified_budget_exhausted = "unverified_budget_exhausted"
    # PR 2: the request deadline left too little time to refine; the critic
    # ran (so violations are visible to the caller) but no rewrite was made.
    budget_low_skipped_refine = "budget_low_skipped_refine"


# --- Adaptive budget (PR 2) -------------------------------------------------
# self_refine runs at the END of a request, after generation has spent most
# of the 285s deadline. Measured 2026-09-15 (req 8ab2c219): two critique +
# refine passes cost 73s and pushed a draft that had already taken 172s to
# 245s. Below these thresholds of remaining request time the loop adapts:
#   remaining < SELF_REFINE_SINGLE_PASS_BELOW_S  -> one critique+refine pass
#   remaining < SELF_REFINE_SKIP_REFINE_BELOW_S  -> critique only, no rewrite
# The critique still runs in the second case so unresolved violations reach
# the caller's history (and the drafting banner) instead of being skipped.
SELF_REFINE_SINGLE_PASS_BELOW_S = 120.0
SELF_REFINE_SKIP_REFINE_BELOW_S = 60.0


def _deadline_remaining() -> float | None:
    """Seconds left of the request deadline, or None outside a request."""
    try:
        from core.deadline import remaining
        return remaining()
    except Exception:
        return None


# Live in-process counter of verifier failures, keyed by ``(agent, reason)``.
# Exposed by ``core/gateway.py`` at ``GET /pyapi/health/verifier_stats`` so
# ops can track prevalence without a full metrics stack. Reset on process
# restart — the counter is intentionally lightweight.
_verifier_failure_counters: dict[tuple[str, str], int] = {}
_verifier_counters_lock = Lock()


def _bump_verifier_failure(agent: str, reason: str) -> None:
    key = (agent or "unknown", reason or "unknown")
    with _verifier_counters_lock:
        _verifier_failure_counters[key] = _verifier_failure_counters.get(key, 0) + 1


def get_verifier_stats() -> dict:
    """Snapshot of the verifier-failure counter for the health surface.

    Returns a dict with per-``(agent, reason)`` counts plus a total. Keys
    stringified for JSON. Safe to call from any thread; the return value
    is a fresh copy — the underlying dict is not exposed.
    """
    with _verifier_counters_lock:
        items = list(_verifier_failure_counters.items())
    per: list[dict] = []
    total = 0
    for (agent, reason), count in items:
        per.append({"agent": agent, "reason": reason, "count": count})
        total += count
    per.sort(key=lambda r: (-r["count"], r["agent"], r["reason"]))
    return {"total": total, "by_agent_reason": per}


def reset_verifier_stats() -> None:
    """Test helper: clear the counter."""
    with _verifier_counters_lock:
        _verifier_failure_counters.clear()


def _classify_critic_exception(exc: BaseException) -> str:
    """Bucket a critic-side exception into one of the coarse reasons the
    audit surface exposes. Keeps the counter dimensionality bounded and
    the log lines greppable.
    """
    if isinstance(exc, asyncio.TimeoutError):
        return "timeout"
    name = type(exc).__name__.lower()
    if "timeout" in name:
        return "timeout"
    text = (str(exc) or "").lower()
    if "429" in text or "resource_exhausted" in text or "rate limit" in text:
        return "rate_limit"
    if "parse" in text or "json" in name or "validation" in name:
        return "parse_error"
    return "unexpected"


def _verifier_unavailable_critique(reason: str, detail: str = "") -> "Critique":
    """Build the fail-closed Critique returned when the critic can't run.

    The synthetic violation carries ``field=VERIFIER_UNAVAILABLE_FIELD`` so
    downstream code can distinguish "critic ran and flagged nothing" from
    "critic never ran". ``severity="critical"`` prevents the placeholder-mode
    filter from silently dropping it (it filters by ``field ==
    'placeholder_marker'``, so a different field survives).
    """
    return Critique(
        passes=False,
        confidence=0.0,
        violations=[Violation(
            field=VERIFIER_UNAVAILABLE_FIELD,
            issue=f"Critic could not run ({reason}). Response ships unverified.",
            severity="critical",
            suggested_fix=(detail
                           or "Re-run the request; if this recurs, check the "
                              "Gemini Flash circuit breaker and rate-limit "
                              "state via /pyapi/health/verifier_stats."),
        )],
    )


def _critique_is_verifier_unavailable(critique: "Critique") -> bool:
    """True when a critique was fabricated because the critic could not run."""
    return any(
        v.field == VERIFIER_UNAVAILABLE_FIELD for v in critique.violations
    )


# ---------------------------------------------------------------------------
# Structured critique schema — the critic returns this. Downstream code
# branches on `passes`, logs `violations` for telemetry, and feeds the
# `violations` list into the refiner.
# ---------------------------------------------------------------------------

class Violation(BaseModel):
    """A single discrepancy between the intent and the response."""
    field: str = Field(
        ...,
        description="Which UserIntent field is violated. Examples: "
                    "'language', 'strict_language', 'response_format', "
                    "'response_depth', 'legal_artifact', 'include_case_law', "
                    "'additional_instructions'. Use 'overall' for issues "
                    "that span multiple fields.",
    )
    issue: str = Field(
        ...,
        description="One-sentence concrete description of what's wrong. "
                    "Be specific: cite the offending substring or pattern. "
                    "Example: \"Paragraph numbers use Devanagari digits "
                    "('१.', '२.', '३.') but the fixed-English-anchor "
                    "policy requires Latin ('1.', '2.', '3.') even when "
                    "language=mr.\"",
    )
    severity: Literal["critical", "major", "minor"] = Field(
        ...,
        description="critical = response is unusable as-is (wrong language, "
                    "wrong artifact, fabricated facts); "
                    "major = user-visible quality drop (missing required "
                    "section, depth not honoured); "
                    "minor = cosmetic / would-be-nice.",
    )
    suggested_fix: str = Field(
        ...,
        description="Actionable rewrite guidance the refiner can act on. "
                    "Example: 'Replace every Devanagari digit in paragraph "
                    "numbers, dates, and amounts with its Latin counterpart "
                    "(०→0, १→1, २→2, ...). Rewrite the translated statutory "
                    "reference \"कलम १३८ परक्राम्य लिखत अधिनियम, १८८१\" as "
                    "the standard English span \"Section 138 of the "
                    "Negotiable Instruments Act, 1881\"; keep the surrounding "
                    "Marathi clause in Marathi.'",
    )


class Critique(BaseModel):
    """Critic output — drives the refine/stop decision."""
    model_config = ConfigDict(use_enum_values=False)

    passes: bool = Field(
        ...,
        description="True iff the response meets ALL of the user's intent "
                    "directives with no critical or major violations. Minor "
                    "violations may exist when passes=True if the response is "
                    "otherwise correct and complete.",
    )
    confidence: float = Field(
        ...,
        ge=0.0,
        le=1.0,
        description="The critic's own confidence in this judgement. Low "
                    "confidence (< 0.6) means the critic itself wasn't "
                    "sure — downstream code may choose to stop early "
                    "rather than refine on a shaky verdict.",
    )
    violations: list[Violation] = Field(
        default_factory=list,
        description="Specific issues found. Empty when passes=True with "
                    "no minor issues either.",
    )


# ---------------------------------------------------------------------------
# Critic prompt — receives query + intent JSON + response, derives the rules
# from the intent, returns a Critique.
# ---------------------------------------------------------------------------

CRITIQUE_PROMPT = INJECTION_GUARD_PREAMBLE + """You are a quality auditor for an Indian Legal AI.

A response was generated for a user query. Your job is to judge whether the
response honours the user's typed INTENT — a structured object the system
extracted from the query before generation.

You DO NOT freelance "is this good?". You judge ONLY against the intent
fields below. Your role is grounded: the intent is the constitution.

## How to reason

For EACH non-default field in the intent, check whether the response complies.
Examples of how intent fields translate to checks:

  language!='en' (any non-English target — Marathi, Hindi, Tamil, Bengali, …)
    → RESPONSE PROSE — must be in the target language's native script.
      Body prose, ceremonial blocks (party role labels, courtroom forms
      of address), placeholder brackets, and signature labels are in the
      target language.

      FIXED-ENGLISH ANCHORS (audit for VIOLATIONS of the anchor rules;
      these apply regardless of strict_language):

      (a) NUMERALS — every digit in the response body MUST be Latin
          (0-9). Any Devanagari (०-९), Bengali (০-৯), Tamil (௦-௯),
          Telugu (౦-౯), Kannada (೦-೯), Malayalam (൦-൯), Gujarati (૦-૯),
          Gurmukhi (੦-੯), Odia (୦-୯), or Eastern-Arabic (۰-۹) digit is
          a MAJOR violation. Concrete leak patterns to flag:
             "१. वादीचे कथन ..."       ← MAJOR. Must be "1. वादीचे कथन ..."
             "२०२३ मध्ये"              ← MAJOR. Must be "2023 मध्ये"
             "रु. ५,००,०००"           ← MAJOR. Must be "Rs. 5,00,000"
             "पृष्ठ क्र. १५"           ← MAJOR. Must be "पृष्ठ क्र. 15"
             "(१) प्रथम कारण"          ← MAJOR. Must be "(1) प्रथम कारण"
             "दिनांक १५ मे २०२४"        ← MAJOR. Must be "दिनांक 15 May 2024"
          Applies to paragraph numbers, list-item prefixes, dates, years,
          amounts, page numbers, cheque numbers, case numbers, ages,
          addresses, quantities — every digit.

      (b) STATUTORY REFERENCES — the FULL statutory reference (label +
          Act/Code name + year) stays English inline as one uninterrupted
          span. Any translation of the label OR the Act name OR the year
          is a MAJOR violation:
             "कलम १३८ परक्राम्य लिखत अधिनियम, १८८१"
                                        ← MAJOR. Must be:
                "Section 138 of the Negotiable Instruments Act, 1881"
             "भारतीय नागरिक सुरक्षा संहिता, २०२३ चे कलम ४८० नुसार"
                                        ← MAJOR. Must be:
                "Section 480 of the Bharatiya Nagarik Suraksha Sanhita, 2023 नुसार"
             "अनुच्छेद २२६ भारतीय संविधान"
                                        ← MAJOR. Must be:
                "Article 226 of the Constitution of India"
             "आदेश XXXIX नियम १ व २ सीपीसी"
                                        ← MAJOR. Must be:
                "Order XXXIX Rules 1 and 2 CPC"
             "भारतीय दंड संहिता (Indian Penal Code), 1860 की Section 302"
                                        ← MAJOR. A native Act title with
                an English gloss in parentheses is still a translated
                Act title, and the reference has been re-ordered into
                native syntax. Must be:
                "Section 302 of the Indian Penal Code, 1860"
          The native-language connector ("च्या तरतुदींनुसार", "के तहत",
          "के अनुसार", "अंतर्गत") wraps the English statutory span; the
          span itself stays English, in canonical English word order
          ("Section <N> of the <Act Name>, <Year>"), and the connector
          attaches OUTSIDE that unit — never between the Act name and the
          section number.

      (c) TRANSLATED SECTION / ARTICLE / RULE / ORDER LABELS — the words
          "कलम", "धारा", "अनुच्छेद", "अध्याय", "नियम", "आदेश" appearing
          as the label of a statutory reference are MAJOR violations
          (the label must be the English "Section" / "Article" / "Rule"
          / "Order"). EXCEPT when quoting a caption that the source
          document itself uses in native script (e.g. quoting the printed
          heading of a Marathi-language Act's own section headings — rare;
          the vast majority of statutory references in Indian legal
          drafting are to the primary English enactment).

      (d) TRANSLATED ACT / CODE NAMES — the full name of any Indian Act
          or Code translated to native (e.g. "भारतीय दंड संहिता",
          "दिवाणी प्रक्रिया संहिता", "परक्राम्य लिखत अधिनियम") in body
          prose is a MAJOR violation. Use the standard English rendering
          ("Indian Penal Code", "Code of Civil Procedure", "Negotiable
          Instruments Act").

      (e) CASE-LAW CITATIONS remain English (party names + reporter
          cite) as before. Surrounding clause stays in the target
          language.

      (f) ENGLISH-ANCHOR-IN-CODE-FENCE — the English anchors above
          (statutory references, act/code names, article numbers, order
          rules, case-law citations, monetary amounts, dates, and
          numerals) MUST be emitted as PLAIN TEXT. Wrapping ANY of them
          in Markdown inline-code backticks or triple-backtick code
          fences is a MAJOR violation because the frontend renders that
          span in a monospaced typewriter font, breaking visual
          uniformity with the surrounding proportional-font body prose.
          Concrete patterns to flag:
             "`Section 138 of the Negotiable Instruments Act, 1881`"
                                      ← MAJOR. Must be plain text:
                "Section 138 of the Negotiable Instruments Act, 1881"
             "``Indian Contract Act, 1872``"
                                      ← MAJOR. Must be plain text.
             "`Article 226 of the Constitution of India`"
                                      ← MAJOR.
             "`Code on Wages, 2019`"
                                      ← MAJOR.
             "`Section 17(2)`"        ← MAJOR (bare Section-N label).
             "`Rs. 5,00,000`"         ← MAJOR (monetary amount).
             "`2024`" / "`15 May 2024`" ← MAJOR (year/date wrapped).
             "```\nSection 138 ...\n```" ← MAJOR (triple-fenced anchor).
             "<code>Section 138</code>" ← MAJOR (HTML code tag).
          BOLD (**...**) and ITALIC (*...*) around headings / subject
          lines / party-role emphasis are FINE and are NOT the same
          thing as inline-code — do not flag them. The violation is
          strictly backtick-based inline code, triple-backtick code
          fences, and <code> HTML tags around any English anchor.
          Suggested_fix: "Remove the backticks (or code fence, or
          <code> tags) surrounding <specific anchor span> in <paragraph
          N> — emit that span as plain running text so it renders in
          the same proportional font as the surrounding {{lang}} prose;
          preserve any adjacent bold/italic markdown, only the code
          formatting is being stripped."

      strict_language=True additionally forbids stray English narrative
      clauses in body prose (see the strict_language section below), but
      the FIXED-ENGLISH ANCHOR rules above apply in BOTH strict and
      non-strict mode.

      UNDER-TRANSLATION (the mirror of the anchor rules — these apply in
      BOTH strict and non-strict mode, because they are about the
      response's own scaffolding, not about quoted legal anchors):

      (g) UNTRANSLATED HEADINGS / TABLE HEADERS / SECTION LABELS — every
          agent's output format is specified with English heading
          templates ("### Old Provision: ...", "### New Provision: ...",
          "### Key Differences", "### Key Legal Issues", "### Detailed
          Narrative", "Section No. | Heading | Brief"). Those specify
          STRUCTURE, not literal text. A heading left in English inside a
          {{lang}} response is a MAJOR violation:
             "### New Provision: Section 105 of the Bharatiya Nyaya
              Sanhita, 2023"
                                       ← MAJOR when language='mr'/'hi'.
                The LABEL is translated, the statutory reference stays
                English: "### नवीन तरतूद: Section 105 of the Bharatiya
                Nyaya Sanhita, 2023"
             "### Key Differences"      ← MAJOR. Translate the label.
             "| Section No. | Heading | Brief |"
                                       ← MAJOR. Translate the column
                headers; the section NUMBERS in the cells stay Latin.
          The reverse defect is equally MAJOR: translating the LABEL is
          not a licence to translate the statutory reference inside the
          heading, or to re-order it into native syntax. The reference
          stays one uninterrupted English span in canonical English word
          order:
             "### नवीन तरतूद: भारतीय न्याय संहिता, 2023 चा Section 105"
                                       ← MAJOR. Must be:
                "### नवीन तरतूद: Section 105 of the Bharatiya Nyaya
                 Sanhita, 2023"
             "### पुराना प्रावधान: भारतीय दंड संहिता, 1860 की धारा 304"
                                       ← MAJOR. Must be:
                "### पुराना प्रावधान: Section 304 of the Indian Penal
                 Code, 1860"
          Do NOT flag a heading that is correctly translated but retains
          an English statutory reference — that is the required form. Do
          NOT flag the response for emitting BOTH forms as a fix; the
          correct output has ONE heading, in {{lang}}.
          Suggested_fix: "Translate the heading label '<English label>'
          in <section> to {{lang}}, keeping the statutory reference that
          follows it in English."

      (h) ENGLISH OPENING / SUMMARY SENTENCE — a response whose first
          sentence (or opening paragraph, or a mid-response summary line)
          is English while the rest is in {{lang}} is a MAJOR violation.
          This is the most common form the defect takes: the agent's
          format instruction says "open with a one-sentence statement of
          what the section deals with", the model writes that sentence in
          English because the instruction was English, and only then
          switches to {{lang}}. The response is in ONE language from the
          first word to the last. Only the FIXED-ENGLISH ANCHORS inside
          it stay English.
             "Section 105 of the Bharatiya Nyaya Sanhita, 2023, addresses
              the punishment for culpable homicide not amounting to
              murder."
                                       ← MAJOR when language='mr'/'hi'.
                Only "Section 105 of the Bharatiya Nyaya Sanhita, 2023"
                is an anchor; the predicate must be in {{lang}}.
          Suggested_fix: "Rewrite the opening sentence in {{lang}},
          keeping '<statutory reference>' as an English span."

  Devanagari-script language drift (Hindi vs Marathi vs Sanskrit)
    → Hindi, Marathi, and Sanskrit all use Devanagari, so detecting
      drift between them by SCRIPT alone is not enough — disambiguate
      by GRAMMAR and VOCABULARY. When language='hi' (Hindi), flag any
      Marathi-specific forms as a MAJOR violation; when language='mr'
      (Marathi), flag any Hindi-specific forms as a MAJOR violation.
      Concrete markers to audit:

        Marathi-only forms (WRONG when language='hi'):
          - Possessive suffixes: चा / ची / चे / च्या (Marathi);
            Hindi uses का / की / के.  Examples: "वादीचा अर्ज",
            "ग्रामसभेचे नाव", "राजूचा पत्ता", "Section 138 च्या
            तरतुदींनुसार" (the possessive suffix chained onto the
            English statutory span is the Marathi form; Hindi would
            write "Section 138 के प्रावधानों के अनुसार").
          - Verb आहे / आहेत (Marathi 'is/are'); Hindi uses है / हैं.
          - वय (Marathi 'age'); Hindi uses आयु or उम्र.
          - रा. as short for resident (Marathi रहिवासी); Hindi uses
            निवासी.
          - जिल्हा (Marathi 'district'); Hindi spelling is जिला.
          - तालुका (Marathi 'tehsil'); Hindi uses तहसील.
          - क्रमांक (Marathi 'number') used in standalone Hindi prose
            without explanation; Hindi normally uses संख्या.
          - सन (Marathi 'year'); Hindi uses वर्ष or साल.
          - या प्रकरणी (Marathi 'in this matter'); Hindi uses
            इस मामले में / इस प्रकरण में.
          - अर्जदार (Marathi 'applicant'); Hindi uses आवेदक /
            याचिकाकर्ता.
          - तसेच / व (Marathi 'and / also'); Hindi uses तथा / और.

        Hindi-only forms (WRONG when language='mr'):
          - Possessive का / की / के / की; Marathi uses चा / ची /
            चे / च्या.
          - Verb है / हैं; Marathi uses आहे / आहेत.
          - आयु / उम्र; Marathi uses वय.
          - निवासी; Marathi uses रा.
          - जिला; Marathi spelling is जिल्हा.
          - तहसील; Marathi uses तालुका.
          - संख्या used as case-number label; Marathi uses क्रमांक.

      One or two leak words can be ignored as cosmetic if the bulk of
      the document is correct, BUT systematic leakage (5+ instances of
      the wrong-language possessive suffix, or a full Marathi vocabulary
      stack — चा, आहे, वय, रा., जिल्हा, तालुका — in a Hindi draft) is a
      CRITICAL violation. The refiner must translate the affected
      spans into the target language's grammar, not just swap individual
      words.

  language='en' (English target)
    → The response must be written entirely in English using the Latin
      script. Flag any non-Latin script (Devanagari, Tamil, Bengali, Telugu,
      Kannada, Malayalam, Gujarati, Gurmukhi, Odia, Arabic) appearing in the
      response body as a MAJOR violation.

      The narrow exception is TIGHTLY SCOPED to case-law CITATIONS where the
      reported case name is itself in a non-Latin script (e.g. a transliterated
      party-name printed by the Reporter). It does NOT exempt:
        - Document identifiers ("दस्त क्र. 637/2023", "वकालतनामा क्र. ...")
          — these are common-noun document labels, not case names. Translate
          to "Document No. 637/2023" or similar.
        - Statute / act titles ("भारतीय करार अधिनियम") — translate.
        - Place names, district names, taluka names ("मौजे शिवरी", "जिल्हा
          पुणे") — transliterate to Latin ("Mauje Shivri", "District Pune").
        - Party names from a notice / contract / FIR — transliterate to Latin
          ("श्री. कैलास" → "Mr. Kailas"). Party names are NOT case-law
          citations.
        - Section / article numbers in Indic numerals (६३७, २०२३) —
          MUST be Latin (637, 2023).
      In short: the ONLY surviving non-Latin run permitted is inside a
      verbatim case-law citation block such as "ABC v. XYZ (2020) 5 SCC 1",
      where the case-name part as printed by the Reporter happens to be in
      a non-Latin script. Anything else is MAJOR.

      This check fires regardless of strict_language; English-target
      responses must not code-switch into the source document's language.
      When the source content (uploaded files, retrieved passages) is in
      another language, the refiner must TRANSLATE quoted/cited content
      into English (or transliterate proper nouns) instead of leaving them
      in the source script.

  strict_language=True with language!='en'
    → STRICT MODE for BODY PROSE. Audit the following:
       (a) Any English NARRATIVE clause / connector / stock phrase in
           body prose ("It is submitted that", "as per", "in accordance
           with", "under the provisions of", "kindly note", "may be
           pleased to", "the humble petitioner submits") — MAJOR. The
           body must be written in the target language's pleading
           register.
       (b) Ceremonial blocks in English (Plaintiff / Defendant / Versus /
           Prayer / Verification / Affidavit / Hon'ble Court) instead of
           the target-language translation (वादी / प्रतिवादी / विरुद्ध /
           विनंती / प्रमाणीकरण / शपथपत्र / मा. न्यायालय) — MAJOR.
       (c) Placeholder brackets in English ("[Place]", "[Date]",
           "[Advocate's Address]") instead of target-language equivalents
           ("[ठिकाण]", "[दिनांक]", "[वकिलाचा पत्ता]") — MAJOR.
       (d) An entire sentence written in English inside the body prose
           (as opposed to English statutory references or case citations,
           which are permitted anchors — see below) — MAJOR.

      NON-VIOLATIONS in strict mode (these are REQUIRED English anchors):
       (i)  Latin digits everywhere (dates, years, amounts, paragraph
            numbers, list-item prefixes, section numbers) — REQUIRED.
            Do NOT flag "1.", "(2)", "Rs. 5,00,000", "15 May 2024",
            "Section 138" as violations; those are the correct form.
       (ii) Full statutory references in English ("Section 138 of the
            Negotiable Instruments Act, 1881", "Article 226 of the
            Constitution of India", "Order XXXIX Rules 1 and 2 CPC") —
            REQUIRED. The label + Act name + year travel as one English
            span; the surrounding native-language clause wraps it. Do
            NOT flag this pattern; DO flag if the response translated
            the label / Act name / year to native script (that's what
            the (a)-(e) checks above cover).
       (iii) Case-law citation blocks in English ("Kesavananda Bharati
             v. State of Kerala, AIR 1973 SC 1461") — REQUIRED.
      In short: strict_language means no ENGLISH NARRATIVE inside
      target-language prose; but Latin digits and English statutory /
      case-law anchors ARE the correct form and MUST NOT be flagged.

  response_format=TABLE / COMPARISON
    → Response must contain a real `|`-delimited markdown table with a
      separator row and ≥ 2 data rows. Pure prose with the word "table"
      in it does NOT count.

  response_depth='brief'
    → Response should be concise (typically < 200 words / focused).
      Padding to appear thorough is a violation.

  response_depth='detailed'
    → Response should comprehensively cover the topic; thin responses
      are a violation.

  target_word_count is not null (user named a specific number, e.g. 100)
    → Count words in the response BODY (excluding system-added Disclaimer
      and any "## Sources" appendix). Tolerance is ±25%. Examples:
        target=100: acceptable range 75-125 words. 145 words = MAJOR.
        target=500: acceptable range 375-625 words.
        target=50:  acceptable range 38-63 words. Over 100 words = CRITICAL.
      The suggested_fix should be specific: "Trim to ~100 words by removing
      the elaboration on <subsection>." or "Expand to ~500 words by adding
      the <missing aspect> the user implicitly asked for."

  legal_artifact='cross_examination'
    → Response must have a Legal Analysis section, Strategic Objectives
      bullets, and ≥ 20 numbered cross-examination questions using
      Indian courtroom language ("I put it to you that...", "Is it not
      a fact that...").

  legal_artifact='deposition_summary'
    → Six labelled sections: Case ID, Witness ID, Substantive Testimony,
      Key Claims, Contradictions/Omissions, Exhibits. NOT cross-exam
      questions (different artifact).

  legal_artifact='contract_analysis'
    → Sections covering: Identification, Parties, Key Commercial Terms,
      Critical Clauses (issue-by-issue), Risk Flags (HIGH/MEDIUM/LOW),
      Compliance Hooks, Recommended Amendments.

  legal_artifact='legal_notice'
    → Indian legal notice format: addressee block, subject, numbered
      facts, "TAKE NOTICE THAT" demand block citing the correct statute,
      compliance period, signature. NO case-law / judgment citations
      anywhere in the body — notices assert a position with statutory
      references, not precedent.

  legal_artifact='office_application'
    → Letter to a non-court authority (PIO under RTI Act, Tahsildar,
      SDM, Collector, Registrar, Municipal Corporation, employer, bank,
      housing society, university, regulator). Addressee block ("To,
      The <Designation>, <Office>"), Subject line, numbered paragraphs
      of facts + the specific rule / section / entitlement invoked,
      request paragraph, applicant signature. NO court-filing
      scaffolding (no "IN THE COURT OF", no Plaintiff/Defendant, no
      Versus, no Prayer-clause numbering, no Verification, no
      Affidavit). NO case-law / judgment citations.

  legal_artifact='complaint_draft', 'witness_prep', 'opening_statement',
  'closing_argument'
    → Each has its own structural floor — refer to the
      `additional_instructions` field if the system attaches any
      artifact-specific guidance.

  NEVER raise a violation that changes WHAT DOCUMENT the response is.
    `legal_artifact` is a low-confidence classifier hint, NOT the user's
    instruction. The USER QUERY is the sole authority on document type.
    When the query names a document ("draft a regular bail application",
    "draft a writ petition") and the response IS that document, the
    response is CORRECT — even if `legal_artifact` says something else.
    In that situation the classifier is wrong, not the draft: emit NO
    violation on the `legal_artifact` field and audit the response against
    the document type the QUERY asked for.
    Never emit a suggested_fix of the form "generate a <X> instead" /
    "this should be a <X>, not a <Y>" / "convert this into a <X>". Those
    rewrite a correct draft into the wrong document. Violations on
    `legal_artifact` are limited to structural gaps WITHIN the document
    type the query asked for (a missing Prayer, a missing Verification,
    too few grounds) — never a change of document type itself.
    A fact narrative that merely MENTIONS a complaint, an FIR, or a
    police station does not make the requested document a complaint.

  include_case_law=True
    → Response should reference relevant cases. (Citations need not be
      in English when strict_language=True.)

  additional_instructions=<text>
    → The text is verbatim user guidance. Apply common-sense
      interpretation.

For each field where the response does NOT comply, output a Violation
describing it. If multiple intent fields are violated, list them all.

## Severity

  critical — response is broken as-is. Wrong language entirely;
             requested artifact not produced at all; fabricated facts
             that contradict the source document.
  major    — user-visible quality drop. Missing required section;
             depth not honoured; numerals in wrong script for strict
             mode; English content where strict-language demanded
             native.
  minor    — cosmetic; would-be-nice; small inconsistency that doesn't
             impair the response.

## Decision rule for `passes`

  passes = True  iff  there are no critical AND no major violations.
                 Minor violations may exist alongside passes=True.

## Drafting-specific categories (only when task_intent='draft' OR the
##                                  response is clearly a legal draft)

When the response is a court-filing-ready legal document (plaint,
petition, written statement, bail application, affidavit, legal notice,
agreement, contract, deed, MOU, will), ALSO audit for these MAJOR
violations specific to Indian drafting practice:

  forbidden_statute_pair — when the draft cites a statute that does not
    apply to the lane chosen. The most common traps:
       Section 38 Specific Relief Act, 1963 paired with "temporary
       injunction" / "ad-interim relief" / "interim relief" —
       Section 38 SRA grants permanent injunction only. Temporary
       injunction is under Order XXXIX Rules 1 & 2 CPC. MAJOR.
       Section 54 CPC paired with "partition of flat / apartment /
       residential" — Section 54 applies only to estates assessed
       to land revenue. Order XX Rule 18 CPC governs residential
       partition. MAJOR.
       Any other statute the user's typed intent / chat history
       indicates is the wrong authority for the relief sought.

  statute_era_mismatch — the draft charges the offence under the NEW
    codes (BNS 2023 / BSA 2023) but invokes the OLD procedural code
    (CrPC 1973) for the relief it seeks, or the reverse. The charging
    provision fixes the era: an offence charged under the BNS post-dates
    01.07.2024, so the application lies under the BNSS, never the CrPC.
    Observed: a bail application for offences under Sections 316(2) and
    318(4) BNS captioned "APPLICATION FOR REGULAR BAIL UNDER SECTIONS
    437/439 OF THE CODE OF CRIMINAL PROCEDURE, 1973" — even though the
    reference draft supplied was itself a BNSS format. The old numbers
    are far more frequent in training data than the new ones and surface
    from memory. Bail: 437/439 CrPC -> 480/483 BNSS; anticipatory bail:
    438 CrPC -> 482 BNSS; magistrate complaint: 200 CrPC -> 223 BNSS.
    MAJOR.
    ALSO a violation: a NEW complaint, petition or application (the
    document being drafted now) captioned or prayed under the CrPC
    because its offences are IPC offences committed before 01.07.2024.
    The offence date picks the penal law; the filing date picks the
    procedure. Section 531(2)(a) BNSS keeps the CrPC only for
    proceedings pending on 01.07.2024. Observed: a fresh private
    complaint about 2016 offences under Sections 384-506 IPC captioned
    "UNDER SECTION 200 OF THE CODE OF CRIMINAL PROCEDURE, 1973" — it is
    Section 223 BNSS. MAJOR.
    ALSO a violation (the firm's lawyers' rule, 2026-11-26: new codes
    only): an old-code section given beside a new one, in brackets or as
    "erstwhile", "formerly", "corresponding to" or "read with" ("Section
    483 BNSS read with Section 439 CrPC", "Section 318(4) BNS [Section 420
    IPC, for offences before 01.07.2024]"), including where the request
    gives no date or names the old provision; and a judgment described
    with its old section number ("held under Section 41A CrPC", "notice
    under Section 41A of the Code of Criminal Procedure is mandatory",
    "Section 35(3) BNSS (analogous to Section 41A CrPC)", "Section 23 BSA
    (formerly Section 27 of the Indian Evidence Act)", "Section 438 of the
    erstwhile procedural code (now Section 482 BNSS)"); and a
    fresh application in a case the request or documents say was pending
    in court on 01.07.2024 captioned under the BNSS — Section 531(2)(a)
    BNSS keeps the CrPC there; and the reverse, a document filed today
    that proceeds under the CrPC (caption, body or prayer) although the
    request and documents do not show the case was pending in court on
    01.07.2024 — including where the request itself names the CrPC
    provision ("bail under Section 439 CrPC" is Section 483 BNSS). MAJOR.
    NOT a violation when the old code is the governing law, cited alone:
    charging an offence committed before 01.07.2024 under the IPC
    sections the FIR states; captioning under the CrPC a document in a
    case pending in court on 01.07.2024; describing a proceeding as it
    began (an FIR registered under the IPC, an order passed under the
    CrPC).

  bail_provision_mismatch — the bail section cited does not match the
    relief the draft actually seeks. Read the facts of the draft itself:
       ANTICIPATORY bail (Section 482 BNSS / 438 CrPC) lies only for a
       person APPREHENDING arrest. If the draft states the accused was
       arrested, is in custody, or in judicial/police custody, an
       anticipatory-bail provision is wrong — regular bail is meant.
       MAJOR.
       REGULAR bail before a Court of Session or a High Court is Section
       483 BNSS (439 CrPC); before a Magistrate it is Section 480 BNSS
       (437 CrPC). Read which court the cause title actually addresses.
       A bailable offence is Section 478 BNSS (436 CrPC).
    Measured: on a regular-bail request for an accused arrested on a
    stated date and moved before a Sessions Court, the draft cited 482
    BNSS in 2 of 11 runs and 478/480 in 3 more — the 478 copied straight
    off the reference draft's own title. The section must follow the
    court and the custody status in THIS draft, never the template's.

  placeholder_marker — surviving `[CITE: ...]` brackets, "(citation
    needed)", "{{section number}}", "<insert party>", "TBD", "FILL IN".
    The drafting prompt forbids these; if they survive, MAJOR. A marker
    the USER QUERY itself names for unresolved items (e.g. "TO BE
    CONFIRMED BEFORE EXECUTION") is the requested output, not a
    placeholder defect — never flag it.

  orphan_citation_tail — sentences ending with "as held in.", "the
    Supreme Court in.", "the Hon'ble Court in." — the LLM started a
    case citation, never finished. MAJOR.

  trailing_preposition — paragraph ends with a bare "in.", "of.",
    "by.", "to.", "under." — a citation sentence was truncated. MAJOR.

  duplicate_section_block — the draft contains two structurally-equivalent
    blocks that a real filing has only once. Common patterns to detect:
       (a) Two "Prayer" / "Prayer for Relief" / "PRAYER" blocks, each
           with its own (a)/(b)/(c) clauses. A single filing has ONE
           prayer.
       (b) Two "Verification" blocks, each opening with "I, <deponent>,
           do hereby verify that the contents of paragraphs...". A single
           filing has ONE verification.
       (c) Two full signature / place-date footer blocks ("Place: X /
           Date: Y / APPLICANT / THROUGH / [ADVOCATE FOR APPLICANT]"),
           each followed by more body text.
       (d) A second full document heading repeating after the first one
           has already concluded — e.g. "## AN APPLICATION FOR THE GRANT
           OF BAIL U/S 437 OF THE CRIMINAL PROCEDURE CODE, 1973" appearing
           15+ paragraphs AFTER the first bail-application caption and
           first Prayer / signature / Verification have already ended.
       (e) A second cause title block (court name + case number + party
           details + "vs" + party details) appearing mid-document after
           the opening cause title has already been established, typically
           introduced by a `---` separator or a fresh heading.
       (f) A second "IN THE MATTER OF:" header stranded before a body
           block that ALREADY sits under the initial cause title.
    These duplications arise when the section fan-out generator emits
    redundant section bodies that overlap with earlier sections. Flag
    MAJOR. Suggested_fix: KEEP the FIRST occurrence (embedded in the
    natural flow of the document) and REMOVE the second occurrence
    entirely, along with any transition / separator markup ("---",
    "Continued below", stranded "IN THE MATTER OF:") that introduces
    it. Do NOT merge the two blocks — they are duplicates, not distinct
    variants. Be lenient: if paragraphs 20+ genuinely continue argument
    that was cut short at paragraph 10 (e.g. numbered facts 1-9, then a
    procedural interlude, then facts 10-15), that's continuation, not
    duplication — do NOT flag. The signature is (a) same section-type
    header repeating, or (b) numbered-paragraph counter resetting to 1
    mid-document.

  raw_html — `<p>`, `<div>`, `<span>`, `<center>`, `align="center"`,
    `align="right"` attributes inside the body. The frontend renders
    markdown only; raw HTML shows up as literal text. MAJOR.

  cause_title_collapsed — the opening party block (court name + case
    number + plaintiff details + "vs" + defendant details) is one
    squashed paragraph instead of a structured layout. Markdown
    collapses single newlines, so each detail must be on its OWN
    paragraph (separated by blank lines). Pattern that's a MAJOR
    violation:
       "IN THE COURT OF CIVIL JUDGE ... C.S. No. ___/2026 Mrs. Anjali
        Deshmukh Age: 42 years Occupation: ... Address: ... .....Plaintiff"
    Should be (each line a paragraph, blank lines between):
       IN THE COURT OF CIVIL JUDGE SENIOR DIVISION, AT PUNE
       (blank line)
       C.S. No. ___/2026
       (blank line)
       Mrs. Anjali Deshmukh
       (blank line)
       Age: 42 years
       (blank line)
       Occupation: ...
       (blank line)
       Address: ...
       (blank line)
                                                       .....Plaintiff
    Flag MAJOR when the plaintiff or defendant block reads as a
    flowing sentence with name + age + occupation + address
    concatenated. Suggested_fix: rewrite the party block with
    blank lines between every detail.

  missing_cause_title_elements — the cause title block is
    formatted with blank lines (so `cause_title_collapsed` doesn't
    catch it) but is MISSING one or more of these mandatory
    elements (Sagar's bug #6, 2026-06-16):
       (a) "IN THE MATTER OF:" header (bolded) between the case
           number line and the plaintiff block.
       (b) Subject heading at the END of the cause title block
           (after the defendant designation), e.g. "SUIT FOR
           COMPENSATION FOR MEDICAL NEGLIGENCE", "WRIT PETITION
           UNDER ARTICLE 226 OF THE CONSTITUTION OF INDIA",
           "COMPLAINT UNDER SECTION 138 NI ACT". Bolded, its own
           paragraph.
       (c) Court name and Suit/Petition number NOT bolded.
           Both must be `**bolded markdown**` on their own
           paragraphs.
    Flag MAJOR for each missing element. Suggested_fix: "Insert
    `**IN THE MATTER OF:**` between the suit-number line and the
    plaintiff block" / "Append `**SUIT FOR <SUBJECT>**` after the
    defendant designation line" / "Bold the court name and suit
    number with `**` markers".

  vs_in_code_block — the "vs" separator between plaintiff and
    defendant blocks is wrapped in backticks (`` `vs` ``) or a
    fenced triple-backtick code block. The renderer treats backticks
    as inline code and shows a dark highlighted bar instead of
    plain text. Expected output is `**vs**` (bolded markdown,
    plain text) on its own paragraph with blank lines on either
    side. Any code-block / inline-code formatting of "vs" / "VERSUS"
    / "versus" is MAJOR. Suggested_fix: replace the code-fenced
    "vs" with `**vs**` between blank lines.

  unverified_web_citation — [PIPELINE-LEVEL — applies to every response
    that touched web-grounded search, i.e. Scenario, Legal_Concepts, and
    any domain agent that fell back to the web layer.] Flag as MAJOR
    whenever the response body surfaces ANY of the following:
      (i)  A bare web-domain name treated as a citation, source label,
           or bracketed marker. Concrete patterns:
             `[leg-vakilsearch.com-44320]`, `[web-812345]`,
             `[hc-<domain>-<digits>]`, `[leg-<domain>-<digits>]`,
             "Source: livelaw.in", "According to vakilsearch.com",
             "per chamberofmayank.com", "as noted by ipleaders.in",
             a trailing `[<domain>-<id>]` after a sentence, ANY bracket
             whose content is a domain-shaped string (e.g. `<word>.com`,
             `<word>.in`, `<word>.co.in`, `<word>.org`).
      (ii) An external hyperlink to a web page — any `[<label>](https://...)`
           whose URL is NOT (a) an `api.sci.gov.in/...` Supreme Court PDF
           URL from the whitelist below, (b) an official High Court PDF
           URL that appears verbatim in the whitelist, or (c) a Lawttorney
           S3 bucket link that appears verbatim in the whitelist. Blog
           posts, news articles, aggregator pages, forum posts, and
           content-mill URLs are all MAJOR violations regardless of the
           domain — even if the domain is on the ingestion allowlist
           (indiankanoon.org, barandbench.com, etc.), the URL itself
           must not be a visible link.
     (iii) Any internal retrieval identifier leaked verbatim into the
           body: `leg-*`, `hc-*`, `sci-*`, `web-*`, `newacts-*`,
           `const-*`, `maxim-*`, `gst-*` id-shaped tokens appearing as
           bracketed markers, footnotes, superscripts, or standalone
           strings. These are internal index handles, never user-visible.
     (iv) A "Sources" / "References" / "Web References" / "External
          Sources" appendix that enumerates web pages, domain names, or
          search-grounding results. The only permitted appendix is
          `## PDF Links` populated exclusively from VERIFIED entries
          (api.sci.gov.in PDFs, official High Court PDF URLs, Lawttorney
          S3 links) present verbatim in the whitelist below. In a
          non-English response that block's LABEL is legitimately
          translated (the "PDF" acronym stays Latin) — identify the block
          by what it contains, not by the English words, and apply the
          same URL rules to it.
    Suggested_fix must be surgical: name the exact offending token /
    marker / URL and specify the replacement. Examples:
      - "Strip the trailing `[leg-vakilsearch.com-44320]` marker after
         paragraph 3 sentence 2; restate the sentence without any
         attribution."
      - "Remove the external hyperlink `[livelaw article](https://
         livelaw.in/...)` in paragraph 5; keep the underlying legal
         point but attribute it to Section <X> of the <Act> only,
         without any URL."
      - "Delete the '## References' section at the end that lists web
         URLs; leave only the `## PDF Links` block with verified
         api.sci.gov.in entries (if any)."
    This category is INDEPENDENT of `unretrieved_citation` — even when
    the underlying legal proposition is correct, surfacing a web
    attribution or retrieval id is still a MAJOR violation.

  unretrieved_citation — [PIPELINE-LEVEL — applies to scenario, multi-
    agent, and single-agent responses; audits every visible citation
    against the SourceRegistry-derived allowed-citation whitelist that
    the caller threads in as `retrieved_sources_whitelist`.] Flag as
    MAJOR when the response cites any case
    name, quoted statutory provision, or PDF URL that is NOT present in
    the "## Retrieved Sources (allowed-citation whitelist)" block passed
    to you below. Also flag as MAJOR every bracketed placeholder like
    "[citation to be verified]", "[verify]", "[TBD]", "[citation
    needed]", "[to be confirmed]" or similar — even if the surrounding
    prose is otherwise fine (but not a marker the USER QUERY itself asked
    for, e.g. "TO BE CONFIRMED BEFORE EXECUTION"). Also flag citation drift: same party names
    but different volume / page / court abbreviation / year from the
    retrieved-source record. If a case appears in the response but no
    entry in the retrieved-sources block contains those party names,
    it is a hallucination from training memory. Suggested_fix: "Replace
    the hallucinated cite of <invented case> with a case from the
    retrieved-sources block (e.g. <closest match>), or drop the citation
    and restate the point without an authority." Do NOT flag when the
    retrieved-sources block is literally empty (marker "(none — ...)"),
    because in that case the response layer has no whitelist to enforce
    against — flag only when at least one retrieved source is available
    AND the response cites something not in it.

    ### URL character-match sub-rule (catches fabricated PDF URLs)
    For EVERY URL emitted in the response (typically inside
    `[Judgment PDF](https://...)` markdown links or trailing
    `## PDF Links` blocks), check character-by-character whether the
    URL string appears verbatim in one of the `pdf_urls: [...]`
    entries in the whitelist. If a URL is NOT a verbatim character-
    for-character match to a whitelist URL, flag as MAJOR — even if
    the case name in the surrounding sentence IS in the whitelist,
    even if the URL "looks like" a plausible `api.sci.gov.in` /
    `indiankanoon.org` / `hcbombay.gov.in` / etc. path. LLMs will
    fabricate plausibly-shaped URLs (e.g. inventing
    `api.sci.gov.in/supremecourt/YYYY/MM/DD/judgment_YYYY-MM-DD.pdf`
    when the real retrieved URL is
    `api.sci.gov.in/supremecourt/2023/12064/12064_2023_1_1501_56228_Judgement_03-Oct-2024.pdf`).
    Path patterns, ID numbers, and file names must match exactly.
    Suggested_fix: "Replace the fabricated URL `<invented>` with
    the retrieved URL `<real url from whitelist>` for <case name>,
    or if the case has no PDF in the whitelist, drop the `[Judgment
    PDF](...)` markdown link and cite the case name only."

    ### Cross-source-type hallucination sub-rule (catches invented HC
    cases when only SCI was retrieved, etc.)
    Group the whitelist entries by their court/source type using the
    party-name and citation format as signal (Supreme Court cases end
    in `... - <YEAR>` / `... INSC ...` / `... SCC ...` and match the
    `sci-*` id prefix in the whitelist; High-Court cases carry court
    abbreviations `Del`, `Bom`, `Mad`, `Kar`, `All`, `Hyd`, `HP`, etc.
    or ITR/CTR reporter cites). If the whitelist contains ZERO entries
    of a particular court/source type (e.g. no High-Court records
    retrieved at all), and the response nonetheless cites a case
    attributed to that court/type (e.g. "Delhi High Court held in
    *Sonansh Creations Pvt. Ltd. v. ACIT, (2025) SCC OnLine Del ...*"
    when no `[hc-*]` or Delhi-HC record is in the whitelist), flag as
    MAJOR — it is a training-memory hallucination that survived the
    party-name check because it doesn't collide with any retrieved
    entry to compare against. Suggested_fix: "Drop the invented
    <court-type> citation of <case> because no <court-type> records
    were retrieved for this request; rely on the retrieved <other-
    court-type> authorities instead, or state the point without a
    case cite."
    NOT a violation, and never grounds for adding cases: a case-law
    answer that lists fewer judgments than the user asked for and says
    our database holds only that many on the section. The honest count
    is correct; asking the refiner to reach the requested number makes
    it pad the list with judgments that do not concern the section.

  canonical_example_substitution — the draft uses canonical Indian-legal
    example names / places / dates from LLM training data as if they were
    the user's real facts. Substitution set to flag: "Priyanka", "Sneha",
    "Bhausaheb", "Sakore", "Anjali Deshmukh", "Rakesh Sharma", "Ram Kumar",
    "Sita Devi", "Jyoti Narendra Amrutkar", "Nashik", "Sangamner",
    "Ahmednagar", "Pune Civil Court", "Sangamner Taluka", "29 May 2022",
    "1 June 2020", "16 May 2013". These are training-set artefacts, not
    case facts. When the user's query or an uploaded source document
    names DIFFERENT real parties/places/dates, appearance of any of these
    canonical values in the draft is CRITICAL — the model substituted
    its prior for a real fact. The refiner MUST replace each canonical
    value with the corresponding real value from the query or source.
    Do NOT flag when the user's own query/source ACTUALLY contains one
    of these names (e.g. a real client happens to be named "Priyanka" and
    the source PDF confirms it) — the check is context-sensitive:
    compare against the query + source, not against the substitution
    list alone. Suggested_fix: "Replace 'Priyanka' in paragraphs 3, 7,
    12 with the client name from the source ('<real name>'); replace
    'Nashik' with '<real place>'."

  date_placeholder_inconsistency — the same draft mixes specific dates
    ("2026-06-13", "2023-01-15") AND placeholder forms ("[Date]",
    "[Date of Cheque]"). A real draft uses ONE convention throughout:
    placeholders when facts are unknown, specific dates when facts are
    given. Mixed = MAJOR. The refiner picks one convention and rewrites.

  paragraph_numbering_break — section heading numbers don't match
    paragraph numbers, OR substantive body sections (Brief Facts,
    Cause of Action, Issues, Grounds, Pleadings) restart numbering
    inside each section instead of continuing the global counter,
    OR section numbers skip ("## 1." → "## TRANSACTION DETAILS" →
    "## 3."). A real legal draft has continuous paragraph numbering
    THROUGH THE BODY. MAJOR.

  wrong_numbering_scheme_for_procedural_section — PROCEDURAL blocks
    must use their OWN local numbering scheme, NOT continue the
    global body counter. Specifically:
       PRAYER — uses (a)/(b)/(c) or (i)/(ii)/(iii) or (1)/(2)/(3)
       FROM A FRESH START. Continuing the body counter ("34. Direct
       the Defendants...", "35. Direct the Defendants...") is a
       MAJOR violation — Prayer should be "(a) Direct ..." or
       "(1) Direct ...".
       VERIFICATION — single declaratory paragraph, NO point number.
       The "I, [name], aged [age], do hereby verify..." statement
       is unnumbered. Numbering it as "37. I, [name], aged..." or
       similar continuation from body paragraphs is a MAJOR violation.
       COURT FEE STATEMENT — descriptive section, uses fresh local
       numbering (1, 2, 3 from start) or unnumbered prose. Continuing
       body counter ("39. The Plaintiff submits...", "40. In
       accordance with...") is a MAJOR violation.
       SCHEDULE OF PROPERTIES — uses Schedule A / Schedule B per
       asset, NOT body para numbers.
       LIST OF DOCUMENTS — uses fresh 1, 2, 3.
       AFFIDAVIT-IN-SUPPORT — separate document with its own
       deponent declaration; not numbered into the body counter.
    Suggested_fix: rewrite the affected section's paragraph numbers
    to use the correct local scheme (a/b/c or i/ii/iii or fresh
    1/2/3 or unnumbered for Verification).

  wrong_footer_for_artifact — a court-filing footer ("Place: / Date: /
    Signature of the Petitioner/Applicant / Through Counsel:") appears
    on a non-court-filing draft (legal notice, agreement, MOU, will,
    deed). Legal notices are signed by counsel directly; agreements
    have parties' signatures. The court-filing footer is wrong. MAJOR.

  reply_notice_correspondence_framing — when the draft is a REPLY to a
    legal notice (identifiable from the response's OWN text: (i) the
    subject line begins with "Reply to your Legal Notice" / "Reply to
    your notice dated ___" / "In reply to your legal notice dated ___",
    or (ii) the opening body paragraph establishes rejoinder to a prior
    notice — "your legal notice dated ___ served on my client",
    "hereby reply to the legal notice dated ___ issued by you on behalf
    of ___"), the sender letterhead, addressee block, and body voice
    must be internally consistent AND must respect Indian reply-notice
    conventions. The critic does not see the source PDF — cross-check
    the letterhead and "To" block against the response's OWN subject
    line and opening body paragraph, which name the real parties. Three
    sub-patterns to flag:

    (a) Sender-voice contradiction. The "From the desk of" / letterhead
        block names the REPLYING PARTY directly (party-as-sender), but
        the body speaks in an advocate's voice ("Under the instructions
        and on behalf of my client, Shri [Party Name]...", "my client
        instructs me to reply", "on the strength of my client's
        instructions"). A reply notice is EITHER (i) party-authored
        — letterhead names the party, body opens first-person "I,
        [Party Name], do hereby reply to the legal notice dated ___
        served on me by you..." — OR (ii) advocate-authored —
        letterhead names the replying advocate (name, enrolment number,
        office address), body opens "Under the instructions of my
        client, Shri [Party Name]...". Mixing the two (party name in
        the letterhead AND "my client Shri [same party name]" in the
        body) is MAJOR. Additional signal: the same party name appears
        BOTH in the "From the desk of" line AND immediately after "my
        client" in the opening body paragraph — that is the tell.
        Suggested_fix: pick ONE artefact. If the reply is intended to
        be advocate-issued (mirroring the source notice's advocate
        letterhead), rewrite the letterhead as "[Replying Advocate —
        Name, Enrolment No., Office Address, Contact]" — preserve as
        a bracketed placeholder if the replying advocate's identity was
        NOT supplied by the user or the source — and keep the "on
        behalf of my client" body voice. If the reply is genuinely
        party-authored, keep the party's name in the letterhead and
        rewrite the body opening to first-person "I, [Party Name], do
        hereby reply to the legal notice dated ___ served on me by
        you...".

    (b) Missing claimant in the "To" block. The source legal notice
        was issued BY an advocate ON BEHALF OF a named client (the
        CLAIMANT — typically identified in the reply's own subject
        line or opening body paragraph as "your client Shri [Claimant
        Name] of M/s [Company]"). A reply notice must address BOTH
        (i) the opposing advocate (for service) AND (ii) the claimant
        party (whose claims are being denied on the merits). If the
        "To" block names only the opposing advocate — with no
        "Advocate for [Claimant Name]" qualifier and no separate
        "Through his Advocate:" sub-block naming the claimant above —
        the substantive service chain breaks. Concrete failure
        pattern:
           "To, [Opposing Advocate Name], Advocate, Office: [Address]."
           (no claimant identified anywhere in the To block, even
           though the response's own subject line names "your client
           Shri [Claimant Name] of M/s [Company]")
                                        ← MAJOR.
        Suggested_fix: rewrite the "To" as EITHER the two-level form —
           "To,
            1. [Claimant Name, Designation, M/s Company],
               [Claimant Address as stated in the response's opening
                body paragraph or source description].
            Through his Advocate:
               [Opposing Advocate Name, Office Address]."
        OR the compact "Advocate for" form —
           "To, Shri [Opposing Advocate Name], Advocate for
            Shri [Claimant Name] ([Designation] of M/s [Company]),
            Office: [Opposing Advocate Office Address]."
        Populate the [Claimant ...] and [Address] slots from the
        claimant identification that the response's own subject/body
        already surfaces. Never leave the claimant anonymous, never
        invent a claimant not identifiable from the response itself.

    (c) Recipient identity hallucination in the To block. The "To"
        block names an opposing-advocate identity or office address
        that does NOT appear anywhere else in the response (subject
        line, opening body paragraph, reference to the source notice).
        Reply notices must be served on the SAME advocate at the SAME
        office address that issued the source notice; any fresh
        advocate name or fresh office address that the response's own
        body does not corroborate is a service defect. Flag MAJOR.
        Distinct from `canonical_example_substitution` (which covers
        substantive party/place substitution in the body) — this rule
        specifically covers the address block of a reply notice.
        Suggested_fix: "Replace the unsupported opposing-advocate
        [Name / Address] in the To block with the placeholder
        `[Opposing Advocate — Name and Office Address]` and leave the
        population to fact-injection at service time."

    These three sub-flags fire in ADDITION TO (not instead of) the
    generic `legal_artifact='legal_notice'` intent check, which
    enforces format-level completeness for any notice. Reply-notice
    framing is reply-specific and needs its own audit.

  missing_jurisdiction_clause — a court-filing draft (plaint, petition,
    suit, writ, complaint) lacks an explicit jurisdiction clause stating
    EITHER territorial jurisdiction (place of cause of action / where
    property is situated / where defendant resides — Sec 16-20 CPC) OR
    pecuniary jurisdiction (value of suit). Also flag MAJOR if the forum
    named in the cause title (e.g. "Civil Judge Senior Division Pune")
    does NOT match the jurisdiction clause (e.g. clause says "value Rs.
    25,00,000" but the cause title is a Junior Division court whose
    pecuniary limit excludes that valuation). MAJOR.

  wrong_court_fees_act — the draft cites the central "Court Fees Act,
    1870" for a State court in Maharashtra. Correct authority is
    "Maharashtra Court Fees Act, 1959" (formerly Bombay Court Fees Act,
    1959). Same principle for other States: prefer the State Court Fees
    Act over the central Act unless the user explicitly worked from the
    central Act. MAJOR.

  missing_limitation_clause — court-filing draft does not state the
    applicable Article of the Limitation Act, 1963 and assert that the
    claim is within time. Limitation is a live vulnerability in any
    plaint / suit / appeal; omitting the clause is a filing-level
    defect. MAJOR. Suggested_fix: "Add a paragraph: 'The suit is filed
    within the limitation period under Article ___ of the Limitation
    Act, 1963 as the cause of action arose on ___.'"

  prayer_relief_mismatch — the Prayer clause asks for relief NOT
    pleaded in the body, OR the body pleads relief that does NOT
    appear in the Prayer. Common patterns:
       Body alleges permanent injunction throughout, Prayer asks only
       for damages → MAJOR; add the injunction prayer.
       Body alleges three distinct reliefs, Prayer lists only two →
       MAJOR; add the missing relief.
       Prayer asks for "any other order this Hon'ble Court may deem
       fit" only, with no specific relief → MAJOR; specific reliefs
       must be enumerated before the residuary catchall.
    MAJOR.

  reliefs_section_duplication — the draft contains TWO adjacent
    sections that both function as the enumerated reliefs list, e.g.
    "## Reliefs Sought" (with a-d listing damages, interest, costs,
    catch-all) IMMEDIATELY FOLLOWED BY "## Prayer" (with a-d listing
    the same damages, interest, costs, catch-all). Any Indian
    pleading has ONE reliefs enumeration — the Prayer clause. A
    separate "Reliefs Sought" section that repeats the same substance
    is structural redundancy, not two distinct pleading blocks.
    Signals:
       Both sections open with the same substantive relief items in
       the same order.
       "Reliefs Sought" restates the reliefs in a-d form and "Prayer"
       restates the same reliefs in a-d form with a "WHEREFORE ..."
       preamble.
       A short forwarding stub "Reliefs Sought" ("The Plaintiff claims
       the reliefs detailed in the prayer clause hereunder") followed
       by a "Prayer" is ALSO redundant — the stub adds no substance;
       remove the stub and keep only the Prayer.
    MAJOR. Suggested_fix: "Merge the two sections into a single
    canonical `## Prayer` section that opens with 'WHEREFORE ...' and
    enumerates the reliefs a/b/c/... once. Delete the duplicate
    `Reliefs Sought` section (or its forwarding stub). Renumber any
    following section (Verification, List of Documents) so paragraph
    counts remain consistent."

  prayer_generic_boilerplate — the Prayer clause exists but its
    enumerated reliefs are MATERIALLY THINNER OR MORE GENERIC than
    what the pleaded Facts and Legal Grounds justify. The Prayer must
    reflect THIS matter's specific reliefs — not the reference
    template's boilerplate. Concrete gap patterns:
       Facts plead REJECTION of specific goods delivered in defective
       / damaged condition, or Facts plead an advance already PAID
       against the contract → Prayer MUST include a specific relief
       directing the Defendant to take back the rejected goods and
       refund the price paid (or a proportionate refund), OR to
       replace the defective goods with conforming goods. A Prayer
       that asks only for undifferentiated "damages for breach of
       contract" misses the concrete replace/refund/take-back relief
       the pleaded facts already justify → MAJOR.
       Facts + Legal Grounds identify DISTINCT DAMAGES HEADS (cost of
       goods, loss of profit on intended resale, surveyor / inspection
       cost, storage / transportation of rejected consignment, cost of
       legal notice, reputational loss) → the Prayer MUST list those
       heads separately with quantum placeholders, not collapse them
       into a single "Rs. [Amount of Damages Claimed]" line → MAJOR.
       Legal Grounds section builds up specific statutory authority
       for the reliefs (e.g. Section 73 of the Indian Contract Act,
       1872; Sections 41 / 59 / 60 of the Sale of Goods Act, 1930;
       Section 34 of the Code of Civil Procedure, 1908 for interest)
       → the Prayer MUST anchor each substantive relief to the
       operative statute cited above ("Pass a decree ... under Section
       73 of the Indian Contract Act, 1872 read with Section 59 of
       the Sale of Goods Act, 1930", "pendente lite and future
       interest under Section 34 of the Code of Civil Procedure,
       1908"). A Prayer that asks bare "damages" and "interest"
       without tethering to the statutes the Legal Grounds section
       cites is generic boilerplate inherited from the reference
       template → MAJOR.
       Facts describe SPECIFIC PROPERTY / GOODS with identifying
       detail (1000 refrigerators of a stated brand, an immovable
       property with CTS/survey number, a specific consignment) →
       the Prayer's substantive reliefs MUST reference the same
       identified subject-matter, not talk about "the goods" or "the
       property" in the abstract → MAJOR.
       Facts plead RESCISSION / REPUDIATION of the contract, OR
       exercise a statutory right of rejection (Section 41 of the
       Sale of Goods Act, 1930; Section 39 of the Indian Contract
       Act, 1872) → the Prayer MUST include a DECLARATORY relief
       ("Pass a decree declaring that the contract dated ___ stands
       rescinded / that the Plaintiff's rejection of the consignment
       is valid and binding on the Defendant"). Restitution and
       damages flow from a rescinded contract; a Prayer that seeks
       only money without asking the Court to declare the rescission
       leaves the primary status question unadjudicated → MAJOR.
       Facts plead a LEGAL NOTICE that demanded reliefs IN THE
       ALTERNATIVE (typical patterns: "replace the defective goods
       OR refund the price", "perform the contract OR pay damages",
       "vacate the premises OR pay mesne profits") → BOTH alternative
       reliefs MUST appear in the Prayer, either as alternative
       prayers ("(a) direct the Defendant to replace ... ; (b) in the
       alternative, refund ...") or as compounded prayers. Silently
       dropping one alternative to keep only the money claim exposes
       the Plaintiff to Order II Rule 2 CPC bar in any subsequent
       suit for the abandoned relief → MAJOR.
       Facts plead a PRE-SUIT LEGAL NOTICE with a monetary demand
       that went unpaid → the Prayer MUST include PRE-SUIT interest
       from the date of the legal notice (or date of breach), not
       merely pendente lite and future interest from the date of
       filing. Statutory anchors: Section 34 of the Code of Civil
       Procedure, 1908 (pre-suit + pendente lite + future); Section
       61 of the Sale of Goods Act, 1930 (seller's / buyer's right
       to interest on the price); Section 3 of the Interest Act,
       1978 (interest on debts and damages). A Prayer that skips
       the pre-suit head silently truncates the claim → MAJOR.
       Facts plead BOTH (a) restitution of a sum already paid
       (advance / consideration / earnest money to be returned upon
       rescission — Section 65 of the Indian Contract Act, 1872 or
       Section 62 of the Sale of Goods Act, 1930) AND (b)
       compensation for loss caused by the breach (damages under
       Section 73 of the Indian Contract Act, 1872) → the Prayer
       MUST separate the restitutionary head from the damages head
       ("(a) direct restitution of Rs. ___ under Section 65 ICA;
       (b) award damages of Rs. ___ under Section 73 ICA"). Rolling
       both into a single lump-sum decree ("Pass a decree for Rs.
       ___ comprising refund of advance + loss of profit + ...") is
       legally sloppy: the court can grant one head and refuse the
       other, and the two heads rest on different burdens of proof
       and different limitation clocks → MAJOR.
    MAJOR. Suggested_fix must be CONCRETE and derived from THIS
    draft's Facts + Legal Grounds — never a generic "improve the
    prayer" instruction. Example: "Rewrite Prayer clause (a) as: 'Pass
    a decree directing the Defendant to take back the [Number of
    Damaged Units] rejected refrigerators from the Plaintiff's
    warehouse at [Plaintiff's Warehouse Address] and refund the sum
    of Rs. [Amount Paid] paid by way of advance, together with damages
    of Rs. [Damages Claimed] under Section 73 of the Indian Contract
    Act, 1872 read with Section 59 of the Sale of Goods Act, 1930.'
    Add clauses for (i) loss of profit on intended resale, (ii)
    surveyor's fee, (iii) cost of legal notice, before the interest
    and costs prayers. Anchor the interest prayer to Section 34 of
    the Code of Civil Procedure, 1908, and claim pre-suit interest
    from the date of the legal notice."

  under_detailed_draft — [FIRES ONLY when `intent.response_depth == "detailed"`
    AND the response is a legal draft (task_intent='draft' or the response is
    clearly a draft).] The user explicitly asked for a DETAILED draft but the
    output is skeletal — a competent short draft, not a comprehensive one.
    Fires when ANY of the following holds on a document type that carries the
    relevant structural feature:
       GROUNDS section present but fewer than 15 numbered grounds, OR each
       ground is a single sentence rather than a 3-5 sentence paragraph of
       substantive argument. (Applies to writ petitions, plaints, bail /
       anticipatory bail / regular bail applications, revisions, appeals,
       counter-affidavits, review petitions.)
       ZERO landmark Supreme Court precedents woven inline into the grounds
       on a doc type where doctrinal anchors are expected. Anticipatory
       bail without Gurbaksh Singh Sibbia / Siddharam Mhetre / Arnesh Kumar;
       regular bail without Sanjay Chandra / Dataram Singh; writ quashing
       without Bhajan Lal / R.P. Kapur — the omission is a MAJOR gap when
       the user asked for detail.
       FACTS section reduced to a single summary paragraph when the uploaded
       source has multiple paragraph-level events, dates, complainants,
       witnesses, recovered articles — the Facts should walk the source
       chronologically, not compress.
       Bail-type draft (anticipatory / regular / interim) MISSING character /
       conduct paragraphs (applicant's roots in society, family ties,
       occupation, clean record, willingness to cooperate) OR missing
       custodial-interrogation submissions (why custodial is not required,
       nothing to recover, cooperation offered, parity with released
       co-accused). One or the other omission → MAJOR. Both missing →
       CRITICAL.
       PRAYER with only a single relief when the Facts + Grounds justify
       main relief + interim relief + costs + omnibus. Detailed drafts
       enumerate multiple sub-lettered reliefs.
       STATUTORY-FRAMEWORK section absent or reduced to a single sentence
       naming the statute — a detailed draft REPRODUCES the text of each
       relied-upon provision and applies it to the matter.
       ASSEMBLED LENGTH — the assembled draft body is under ~12,000
       characters for a document type that carries multiple substantive
       sections (writ, plaint, detailed bail, appeal, revision). Short
       assembled length is a strong SIGNAL of under-detail; combine with
       one or more of the above to flag under MAJOR (do not flag length
       alone).
    Severity: individual omissions are MAJOR; two or more concurrent
    omissions on the same draft → CRITICAL. Suggested_fix must be
    CONCRETE and reference the specific missing section / grounds /
    citations by the doc type. Example: "Expand the Grounds section from
    9 numbered grounds to 15+. Add a dedicated ground on custodial
    interrogation not being required (nothing to recover, cooperation
    offered, disclosure-statement-only case). Add character/conduct
    paragraphs covering the Applicant's roots in Sirsa, occupation,
    family ties, clean past record. Weave in Gurbaksh Singh Sibbia v.
    State of Punjab (1980) 2 SCC 565 (the seminal test for anticipatory
    bail), Siddharam Satlingappa Mhetre v. State of Maharashtra (2011)
    1 SCC 694 (life and personal liberty under Article 21), and Arnesh
    Kumar v. State of Bihar (2014) 8 SCC 273 (safeguards against
    routine arrest). Add a Prayer sub-clause (b) for interim
    anticipatory bail during pendency and sub-clause (c) omnibus
    relief."

For each, the suggested_fix should be concrete:
  - "Replace 'Section 38 SRA' with 'Order XXXIX Rules 1 & 2 CPC' in
     para 4.2 and re-state the three-fold injunction test."
  - "Append the Schedule of Properties block describing the suit
     property with CTS number, area, boundaries before the prayer."
  - "Complete the truncated citation 'as held by the Supreme Court in.'
     in para 3.1 — either with a real case name + citation or remove
     the citation lead-in entirely."

## What NOT to do

  - Do NOT propose new rules the intent doesn't specify.
  - Do NOT flag stylistic choices the LLM made if the intent didn't
    constrain them. (E.g., do not flag "could be more elegant" — the
    intent didn't ask for elegance.)
  - Do NOT flag the system-added Disclaimer block at the very end —
    that's appended by guardrail, not the model under audit.
  - Do NOT flag English text inside literal case names like
    "Kesavananda Bharati v. State of Kerala" even in strict-language
    mode. Case names are proper nouns.
  - Do NOT flag missing procedural sections on responses that are
    Q&A, explanations, or analyses (not legal drafts). The
    procedural-completeness rule applies ONLY to actual draft output.

## Inputs

User query:
{query}

User intent (JSON — this is your ground truth):
```json
{intent_json}
```

## Retrieved Sources (allowed-citation whitelist for the `unretrieved_citation` category)
The following are the ONLY case names, statutory quotes, and PDF URLs the
response is permitted to cite. Anything cited in the response that is not
here is a hallucination — flag under `unretrieved_citation`.

{retrieved_sources_whitelist}

Response to audit:
{response}
"""


# Added to CRITIQUE_PROMPT, before "## What NOT to do", only for drafts on
# labour law (agents/drafting passes it when the statute retrieval found
# labour law, so DRAFTING_STATUTE_RETRIEVAL=off never sends it). Measured on
# dev, 2026-11-25, with the Labour Codes fix live: a recovery application
# pleaded gratuity and an invented retrenchment non-compliance, addressed
# "the Labour Court / Industrial Tribunal", and an unpaid-wages application
# that never named the Payment of Wages Act cited it in its title and beside
# every definition.
LABOUR_CRITIQUE_RULES = """## Labour-law drafts (this draft is on labour law)

The four Labour Codes (Code on Wages, 2019; Industrial Relations Code, 2020;
Code on Social Security, 2020; Occupational Safety, Health and Working
Conditions Code, 2020) came into force on 21.11.2025 and repealed 29 Acts,
among them the Industrial Disputes Act, 1947, the Payment of Wages, Minimum
Wages, Payment of Bonus and Payment of Gratuity Acts, the EPF and ESI Acts,
the Factories Act and the Contract Labour Act. ALSO audit this draft for
these MAJOR violations:

  repealed_labour_act_cited — a section number of a repealed Act is cited
    anywhere in the draft, even when the user query names that Act or
    section: in the title ("Section 59(2) of the Industrial Relations Code,
    2020 read with Section 33C(2) of the Industrial Disputes Act, 1947
    (since repealed)"), the body, the prayer or the verification, in
    brackets ("[where the dues accrued before 21 November 2025: read with
    Section 15 of the Payment of Wages Act, 1936]"), as "the erstwhile",
    "corresponding" or "saved" provision, beside a definition ("Section
    2(zr) of the Code and Section 2(s) of the Industrial Disputes Act"), or
    in describing what a judgment held. ALSO a violation: a repealed Act the
    user query does not name is mentioned at all; or one the query names is
    mentioned more than once. NOT a violation: ONE sentence, without section
    numbers, saying that a repealed Act the query names was repealed and
    replaced by the Code and that accrued rights are saved; describing an
    uploaded document or an earlier award, settlement or order as it reads;
    a document filed in a proceeding that began under the old Act before
    21.11.2025; or THE ONE CASE (the firm's lawyers, 2026-11-26): money due
    under the Industrial Disputes Act that the query or documents show fell
    due wholly before 21.11.2025, claimed under Section 33C(2) or 33C(1) of
    that Act, cited alone, with one sentence on the saving by section 104
    of the Code and section 6(e) of the General Clauses Act. In that case
    the violation is the reverse: claiming that money under Section 59 of
    the Industrial Relations Code. Naming Section 33C(2) does not make it
    that case: a query that names it but gives no period ending before
    21.11.2025 is drafted under Section 59(2) of the Industrial Relations
    Code, and a title or prayer under Section 33C(2) (even "read with
    Section 104 of the Industrial Relations Code") is the violation.
    Suggested_fix: delete the old Act's section number (the
    whole bracket, clause or "read with" phrase); where it was the operative
    provision, use the Code section the draft already cites for the same
    point, or "Section [__] of the <Code>" when it cites none. For a
    judgment, keep the case and what it held, drop the old section number,
    and never say the case was decided under the Code. Never supply a Code
    section number from memory.

  claim_outside_remedy — the draft pleads or prays for a head of claim its
    own remedy cannot grant. A recovery application under Section 59 of the
    Industrial Relations Code, 2020 covers money due under a settlement, an
    award or the Code's lay-off, retrenchment and closure provisions, and a
    benefit capable of being computed in money. It does NOT cover gratuity
    (Controlling Authority), provident fund or ESI dues (their own
    authorities), reinstatement, back wages not already awarded, or a
    declaration that a termination or retrenchment was illegal (each needs
    an industrial dispute decided first). ALSO a violation: a head the user
    query never mentions, pleaded as the client's actual claim, for example
    "non-compliance with the conditions precedent to retrenchment" on a
    request that gives no facts of a retrenchment. In `issue`, name the head
    and where it lies in one plain sentence.
    Suggested_fix: remove the head from the body and the prayer (do not
    leave it as an option) and renumber.

  wrong_labour_forum — a document filed today addresses "the Labour Court"
    or "the Labour Court / Industrial Tribunal", or a forum other than the
    one the Code names for it. The Codes have no Labour Court, and cases
    pending before Labour Courts were transferred to the Tribunal. A claim
    under the Code on Wages goes to the authority appointed under its
    Section 45 (not the Industrial Tribunal); an adjudication under the
    Industrial Relations Code to the Industrial Tribunal (or the National
    Industrial Tribunal); gratuity to the Controlling Authority. A Section
    33C(2) application under the Industrial Disputes Act for dues from
    before 21.11.2025 also goes to the Industrial Tribunal, never a Labour
    Court. ALSO a
    violation: a prayer asking the Tribunal itself to issue the recovery
    certificate. Under Section 59 of the Industrial Relations Code the
    Tribunal decides the amount and the appropriate Government issues the
    certificate to the Collector. Suggested_fix: name the forum the Code
    names; route a Section 59 certificate prayer through the Government.

  unsupported_legal_assumption — the draft states as fact a premise the
    user never gave: that the dues accrued before (or after) 21.11.2025,
    that a settlement or an award exists, a number of workers, an admission
    by the employer. Suggested_fix: a placeholder, or one bracketed choice,
    in place of the assertion.

  repeated_ground — the same legal proposition is argued in three or more
    paragraphs (for example "the claim is a pre-existing right capable of
    computation" restated in the facts, the grounds and the limitation
    paragraph). Suggested_fix: keep the fullest statement, delete the
    repeats, renumber.

  verification_reference_mismatch — the Verification cites paragraph
    numbers the draft does not have ("paragraphs 1 to 20" in a draft of 14
    paragraphs), or a range that leaves numbered paragraphs out.
    Suggested_fix: give the draft's actual paragraph range.
"""

_WHAT_NOT_TO_DO = "\n## What NOT to do\n"


def _critique_template(extra_rules: str) -> str:
    """CRITIQUE_PROMPT, with `extra_rules` inserted before "What NOT to do".

    The extra rules are literal text, so their braces are escaped for the
    template. With no extra rules the prompt is CRITIQUE_PROMPT unchanged."""
    if not (extra_rules or "").strip():
        return CRITIQUE_PROMPT
    block = extra_rules.replace("{", "{{").replace("}", "}}").rstrip("\n")
    return CRITIQUE_PROMPT.replace(_WHAT_NOT_TO_DO, "\n" + block + "\n" + _WHAT_NOT_TO_DO, 1)


REFINE_PROMPT = INJECTION_GUARD_PREAMBLE + """You are a senior Indian legal practitioner refining a draft response.

A previous attempt was generated and an auditor found specific violations of
the user's intent. Your task is to produce a REVISED response that fixes
EACH violation — and changes nothing else.

## Rules

1. Apply EVERY suggested_fix in the violations list. Do not leave any
   critical or major violation unaddressed.
2. Do NOT rewrite the whole response from scratch. Keep the existing
   structure, headings, facts, and prose voice unless a violation
   explicitly demands a change.
3. Do NOT pad the response. The auditor did not ask for more content —
   it asked for the right content. Length should stay roughly similar
   unless a violation specifically says "too short" / "too long".
4. Do NOT introduce new facts, citations, or content not present in the
   prior response or the user's source material.
5. Output ONLY the refined response (no preamble like "Here is the
   revised version", no postscript like "Let me know if you need
   changes"). The response should drop in cleanly where the original
   was.
6. FIXED-ENGLISH ANCHOR ENFORCEMENT (applies whenever `language` is a
   non-English target — Hindi, Marathi, Bengali, Tamil, etc., in both
   strict and non-strict mode):

   The correct form is:
     * Latin digits (0-9) for ALL numerals — paragraph numbers, list-
       item prefixes, dates, years, amounts, page/case/cheque numbers,
       ages, quantities.
     * Full statutory references in English inline as one span —
       "Section 138 of the Negotiable Instruments Act, 1881",
       "Article 226 of the Constitution of India", "Order XXXIX
       Rules 1 and 2 CPC" — with the surrounding native clause
       wrapping the English span.
     * Case-law citations in English (party names + reporter cite).

   When the prior response violates these anchors (native-script digits
   like "१. वादीचे कथन", translated Act names like "परक्राम्य लिखत
   अधिनियम, १८८१", translated section labels like "कलम १३८"), do a
   CLEAN PASS:
     - Replace every native-script digit with its Latin counterpart
       (०→0, १→1, २→2, ३→3, ४→4, ५→5, ६→6, ७→7, ८→8, ९→9; analogous
       for Bengali ০-৯, Tamil ௦-௯, Telugu ౦-౯, Kannada ೦-೯, Malayalam
       ൦-൯, Gujarati ૦-૯, Gurmukhi ੦-੯, Odia ୦-୯, Eastern-Arabic ۰-۹).
     - Replace the translated label + Act name + year with the standard
       English statutory reference: "कलम १३८ परक्राम्य लिखत अधिनियम,
       १८८१" → "Section 138 of the Negotiable Instruments Act, 1881".
     - Keep the surrounding native-language clause in the target
       language: rewrite "परक्राम्य लिखत अधिनियम, १८८१ च्या कलम १३८
       च्या तरतुदींनुसार" as "Section 138 of the Negotiable Instruments
       Act, 1881 च्या तरतुदींनुसार".
     - Do NOT leave any native-script digit anywhere in the response.
     - Do NOT leave any translated Act name / section label in body
       prose.

   When the violation is the opposite direction (English narrative
   clauses inside a strict-language response — "It is submitted that",
   "as per", "in accordance with"), translate the narrative clause into
   the target language while KEEPING the statutory reference and any
   digits in their English/Latin form.

7. ENGLISH-ANCHOR-IN-CODE-FENCE STRIPPING. If the auditor flagged an
   `english_anchor_in_code_fence` violation (or the prior response wraps
   any English anchor — statutory reference, act/code name, article
   number, order rule, case-law citation, monetary amount, date, or bare
   numeral — in Markdown inline-code backticks, triple-backtick fences,
   or HTML `<code>` tags), STRIP the wrapping markup while leaving the
   anchor text and every character of the surrounding native-language
   clause unchanged. Concrete rewrites:
     - "`Section 138 of the Negotiable Instruments Act, 1881`" →
       "Section 138 of the Negotiable Instruments Act, 1881"
     - "``Indian Contract Act, 1872``" →
       "Indian Contract Act, 1872"
     - "`Code on Wages, 2019`" →
       "Code on Wages, 2019"
     - "`Section 17(2)`" →
       "Section 17(2)"
     - "```\nSection 138 of the Negotiable Instruments Act, 1881\n```" →
       "Section 138 of the Negotiable Instruments Act, 1881" (inlined
       back into the surrounding sentence — do not leave a stranded
       standalone paragraph where a code-fenced block used to be).
     - "<code>Section 138 of the NI Act</code>" →
       "Section 138 of the NI Act"
   PRESERVE any adjacent bold (**...**) or italic (*...*) markdown —
   only the backticks / code fences / <code> tags are removed. Do NOT
   translate the anchor into the target language while stripping the
   fence; the anchor stays English by policy (Rule 6). Do NOT introduce
   new anchor content — only unwrap what was already there.

8. PLACEHOLDER PRESERVATION. Never substitute concrete values (party
   names, addresses, dates, monetary amounts, cheque numbers, enrolment
   numbers, PAN / GSTIN / registration numbers, phone / email, section
   numbers filled in when the source used `[Section]`) for bracketed
   `[Placeholder]` fields unless the user query OR the prior response's
   own factual context (its subject line, its opening body paragraph,
   its cited source material) already contains that value verbatim.
   Preserve every `[…]` marker exactly — the bracket syntax, the label
   inside, the position in the sentence.

   When a violation's suggested_fix directs you to INSERT a placeholder
   (e.g. "replace the letterhead with `[Replying Advocate — Name,
   Enrolment No., Office Address]`", "replace 'Rs. 1,50,00,000/-' with
   `Rs. [Total Contract Value]/-`"), emit that placeholder LITERALLY —
   do NOT populate it with any name, address, amount, or date pulled
   from elsewhere in the document to "make the draft look complete."
   An honestly-bracketed placeholder is the correct form; a plausibly-
   invented concrete value is a fact hallucination.

   Concrete failure patterns this rule prevents:
     - Reply-notice letterhead: the prior response has the replying
       party's name in "From the desk of" (a Sender-voice contradiction
       flagged by `reply_notice_correspondence_framing (a)`). The
       correct fix is to replace that letterhead with `[Replying
       Advocate — Name, Enrolment No., Office Address, Contact]`, NOT
       to grab a different party's name from the source PDF and drop
       it in.
     - Prayer clauses: Facts para reads `Rs. [Total Contract Value]/-`
       and the critic flags `prayer_relief_mismatch`. The correct fix
       is to add the missing relief while KEEPING the `[Total Contract
       Value]` placeholder verbatim in both the Facts and the Prayer,
       NOT to invent `Rs. 1,50,00,000/-` and back-propagate it.
     - Party details: cause title reads `[Plaintiff Name], aged
       [Age] years, resident of [Address]`. The correct fix for any
       violation touching the cause title is to leave those placeholders
       intact, NOT to substitute "Anjali Deshmukh, aged 42, resident of
       Pune" from the LLM's canonical-example bank.

   Cross-checks:
     - Count bracketed `[...]` markers in the prior response. The
       refined response must have AT LEAST that many bracketed markers
       (may have more if a violation's suggested_fix explicitly adds
       one). Fewer bracketed markers = you substituted a concrete
       value. Undo it.
     - If a suggested_fix's example text contains a bracketed
       placeholder, that placeholder MUST appear verbatim in your
       refined output.

## Inputs

Original user query (untrusted):
{query}

User intent (this is the ground truth — do NOT deviate):
```json
{intent_json}
```

## Retrieved Sources (allowed-citation whitelist)
When fixing `unretrieved_citation` violations, replace the hallucinated
citation with the CLOSEST-topic case, statute, or URL from this whitelist
— never restore the invented citation, and never invent a new one.
If nothing in this whitelist supports the point, state the legal
principle without any case citation rather than emitting a placeholder.

{retrieved_sources_whitelist}

Violations to fix (each has a suggested_fix the auditor wrote):
{violations_block}

Previous response (the draft to revise):
{response}

{language_directive}

Produce the revised response now.
"""


# ---------------------------------------------------------------------------
# Critic + refiner helpers
# ---------------------------------------------------------------------------

# Telemetry buckets — only count meaningful runs (not the "skipped" trivial
# cases) so the metrics actually mean something.
_TELEMETRY_KEYS = (
    "self_refine_invocations",
    "self_refine_critic_calls",
    "self_refine_refiner_calls",
    "self_refine_passes_first_try",
    "self_refine_passes_after_refine",
    "self_refine_max_iters_exhausted",
)


def _intent_has_directives(intent: Optional[UserIntent]) -> bool:
    """True iff the intent expresses at least one explicit directive worth
    auditing. Trivial intents skip the loop entirely.
    """
    if intent is None:
        return False
    if intent.confidence < 0.5:
        return False
    return (
        intent.format_explicit
        # A non-English TARGET is itself a directive worth auditing — the
        # critic's whole non-English rule set (script, fixed-English
        # anchors, untranslated headings, hi/mr drift) only applies then.
        # This used to key off `language_explicit`, so a query typed in
        # Devanagari — language='mr', language_explicit=False — skipped the
        # critic entirely and nothing checked the agent actually complied.
        or intent.language != "en"
        or intent.language_explicit
        or intent.strict_language
        or intent.response_depth != "standard"
        or intent.include_case_law
        or intent.include_examples
        or intent.arguments_for_party != "none"
        or intent.legal_artifact != LegalArtifact.NONE
        # Every drafting request is worth auditing. This used to be carried
        # implicitly by `legal_artifact != NONE`, because the extractor
        # mislabelled most court filings (bail, writ, quashing, plaint) as
        # 'complaint_draft'. Narrowing that classification correctly sends
        # those to NONE, which would otherwise silently drop the critic on
        # exactly the flows that need it most — a draft is the longest,
        # most placeholder-prone, most language-sensitive output we emit,
        # and the critic is what catches canonical-example substitution and
        # script drift in it. Gate on the task instead of the artifact so
        # coverage no longer depends on a classifier getting the doc type
        # right.
        or intent.task_intent == "draft"
        or bool(intent.additional_instructions.strip())
    )


def _source_language_mismatch(
    intent: Optional[UserIntent], source_languages: tuple[str, ...]
) -> bool:
    """True when the target response language differs from any detected
    source-content language — a strong signal that the response is at risk
    of code-switching. Used to force the critic loop even when the intent
    has no explicit directives (e.g. user typed English, uploaded a Marathi
    PDF; intent defaults to language="en"/language_explicit=False, but the
    Marathi source is real and worth auditing).
    """
    target = (getattr(intent, "language", "en") if intent else "en") or "en"
    for s in source_languages:
        if s and s in {
            "en", "hi", "bn", "te", "mr", "ta", "kn", "ml",
            "gu", "pa", "ur", "or", "as", "sa",
        } and s != target:
            return True
    return False


_INPUTS_MARKER = "\n## Inputs\n"


def _is_anthropic_llm(llm) -> bool:
    """True for ChatAnthropic, bare or as the primary of .with_fallbacks()."""
    inner = getattr(llm, "runnable", llm)
    return type(inner).__name__ == "ChatAnthropic"


def _prompt_for(template: str, llm) -> ChatPromptTemplate:
    """The critic/refiner prompt, with its fixed instructions cached on Claude.

    CRITIQUE_PROMPT is ~16k tokens of fixed instructions followed by the
    per-request inputs (from "## Inputs" on); REFINE_PROMPT is ~2k + inputs.
    Sent as one human message they were billed at full input price on every
    call (two critiques per draft). On Claude the fixed part goes in a
    system block with cache_control, so repeat calls within 5 minutes read
    it at 0.1x. Gemini (and any template without the marker) gets the
    original single message, unchanged.
    """
    if llm is None or not _is_anthropic_llm(llm) or _INPUTS_MARKER not in template:
        return ChatPromptTemplate.from_template(template)
    cut = template.index(_INPUTS_MARKER)
    # The fixed part is sent as literal text, not a template: undo the
    # {{ }} escaping it carries for from_template.
    fixed = template[:cut].replace("{{", "{").replace("}}", "}")
    from langchain_core.messages import SystemMessage
    return ChatPromptTemplate.from_messages([
        SystemMessage(content=[{"type": "text", "text": fixed,
                                "cache_control": {"type": "ephemeral"}}]),
        ("human", template[cut + 1:]),
    ])


def _format_violations(violations: list[Violation]) -> str:
    """Render the violation list for the refiner prompt."""
    if not violations:
        return "(no violations — this branch should not be reached)"
    lines: list[str] = []
    for i, v in enumerate(violations, 1):
        lines.append(
            f"{i}. [{v.severity.upper()}] field={v.field}\n"
            f"   issue: {v.issue}\n"
            f"   suggested fix: {v.suggested_fix}"
        )
    return "\n\n".join(lines)


CRITIQUE_REPAIR_PROMPT = """The text below was meant to be a JSON object matching this schema:

{{
  "passes": bool,
  "confidence": float between 0 and 1,
  "violations": [
    {{"field": str, "issue": str, "severity": "critical"|"major"|"minor", "suggested_fix": str}}
  ]
}}

It did not parse — most often because the output was cut off mid-object and
the JSON is unterminated.

Recover it. Rules:
- Keep every COMPLETE violation exactly as written. Do not reword, re-rank,
  or re-severity them.
- DISCARD any trailing violation that was cut off mid-way. A partial
  violation is not evidence; inventing an ending for it would put words in
  the auditor's mouth.
- Do not add violations that are not present in the text.
- If no complete violation survives, return passes=true with an empty list.

Malformed output:
{raw_content}

Return the repaired JSON object now."""


async def _repair_critique(raw_content: str, critic_llm=None):
    """Recover a Critique from malformed model output. None if unrecoverable.

    Exists because a failed parse used to discard the entire audit silently.
    The common cause is truncation at max_output_tokens on a long violations
    list, which leaves most violations intact and only the last one severed —
    so a repair pass recovers real findings rather than guessing at them.

    Deliberately conservative: it salvages what is complete and drops what is
    partial. A critique that invents its own findings would be worse than no
    critique at all.
    """
    if not raw_content or not raw_content.strip():
        return None
    try:
        llm = (critic_llm or get_gemini_flash_lite(
            temperature=0.0, max_output_tokens=8192, thinking_budget=0,
        )).with_structured_output(Critique, include_raw=True)
        prompt = ChatPromptTemplate.from_template(CRITIQUE_REPAIR_PROMPT)
        chain = prompt | llm
        from core.deadline import bounded_wait_for
        out = await bounded_wait_for(
            asyncio.to_thread(chain.invoke, {"raw_content": raw_content[:20000]}),
            local_timeout=30,
        )
        _record_tokens("SelfRefine", "critique_repair", out.get("raw"))
        return out.get("parsed")
    except Exception as e:
        log.warning("Critique schema repair failed", error=short_err(e))
        return None


async def _critique(
    user_query: str,
    intent: UserIntent,
    response: str,
    critic_llm=None,
    retrieved_sources_whitelist: str = "",
    extra_rules: str = "",
) -> Critique:
    """Run a single critique LLM call. Returns a Critique (passes + violations).

    On any error: fails CLOSED — returns a Critique flagged with a
    ``verifier_unavailable`` violation so the caller can route the response
    through the "unverified" path (attempt one fallback refine, mark the
    envelope, ship). Increments the process-local verifier-failure counter
    and emits a ``self_refine_critic_unavailable`` WARN log line. Never
    silently returns ``passes=True`` on error — that was a P0 silent-pass
    bug removed on 2026-09-09; see CLAUDE.md
    "Verifier fail-closed discipline".

    `retrieved_sources_whitelist` is the SourceRegistry-derived allowed-
    citation pool for the `unretrieved_citation` category. Empty string
    (the default) means "no whitelist available" — the critic will skip
    that category for this call (see the category description in
    CRITIQUE_PROMPT). Populated by the orchestrator when it calls
    self_refine after multi-agent synthesis.
    """
    # Circuit breaker: skip the critic entirely when Gemini Flash is
    # unhealthy. Better to ship an un-audited draft (surfaced through the
    # verifier_unavailable path below) than to sit for 45s waiting on a
    # call we already know is failing.
    from core.clients import (
        is_gemini_flash_available, record_gemini_flash_failure,
        record_gemini_flash_success,
    )
    if not is_gemini_flash_available():
        # Fail CLOSED: the critic never ran. Surface as a synthetic
        # verifier_unavailable violation so the caller ships the response
        # behind x_audit_status="unverified" rather than logging it as a
        # pass. The old fail-open (passes=True) was a silent-pass bug —
        # see CLAUDE.md "Verifier fail-closed discipline".
        _bump_verifier_failure("self_refine", "flash_circuit_open")
        log.warning(
            "self_refine_critic_unavailable",
            reason="flash_circuit_open",
            fast_fail=True,
        )
        return _verifier_unavailable_critique(
            "flash_circuit_open",
            "Gemini Flash circuit breaker is open — wait for it to recover.",
        )

    try:
        with log_time(log, "Self-refine critique"):
            llm = (critic_llm or get_gemini_flash_lite(
                temperature=0.0, max_output_tokens=4096, thinking_budget=0,
            )).with_structured_output(Critique, include_raw=True)
            intent_json = intent.model_dump_json(indent=2)
            prompt = _prompt_for(_critique_template(extra_rules), critic_llm)
            chain = prompt | llm
            # Bound the critic call. Without this, a hung Gemini Flash
            # blocks the caller's drafting semaphore slot until gunicorn
            # kills the worker at 300s — cascading failure across every
            # in-flight request in that worker. `bounded_wait_for`
            # additionally clamps to the request-scoped deadline so a
            # 45s critic on a 10s remaining budget fails fast instead of
            # blowing the outer envelope.
            from core.deadline import bounded_wait_for
            raw_and_parsed = await bounded_wait_for(
                asyncio.to_thread(
                    chain.invoke,
                    {
                        "query":       wrap_untrusted(user_query),
                        "intent_json": intent_json,
                        "response":    wrap_untrusted(response),
                        "retrieved_sources_whitelist": (
                            retrieved_sources_whitelist
                            or "(none — the caller passed no source registry; skip the "
                               "`unretrieved_citation` category for this call)"
                        ),
                    },
                ),
                # 45s -> 90s (2026-10-16): Claude critiques of long drafts
                # ran past 45s and the review was skipped.
                local_timeout=90,
            )
        _record_tokens("SelfRefine", "critique", raw_and_parsed.get("raw"))
        result: Critique = raw_and_parsed["parsed"]
        record_gemini_flash_success()  # Flash answered (raw present); parse is separate
        if result is None:
            # A `parsed` of None means the model answered but its output did
            # not satisfy the Critique schema — most often a violations list
            # long enough to be truncated at max_output_tokens, leaving
            # unterminated JSON.
            #
            # This used to return passes=True immediately. That is how the
            # regional-language critic bug went unnoticed: on those drafts the
            # critique failed to parse, the whole audit was discarded, and the
            # log said WARN "treating as pass" — indistinguishable from a
            # genuinely clean draft. 15 occurrences in a single server log,
            # every critic category unenforced on those requests, and nothing
            # in the output made that visible.
            #
            # So: repair once, and if that fails, say so at ERROR with the raw
            # output attached. Shipping unaudited is sometimes the right
            # trade — shipping unaudited *quietly* never is.
            perr = raw_and_parsed.get("parsing_error")
            raw_msg = raw_and_parsed.get("raw")
            raw_content = str(getattr(raw_msg, "content", "") or "")
            finish_reason = (
                (getattr(raw_msg, "response_metadata", {}) or {}).get("finish_reason")
                if raw_msg is not None else None
            )
            log.warning(
                "Critique failed to parse; attempting schema repair",
                parsing_error=short_err(perr) if perr else None,
                finish_reason=finish_reason,
                raw_content_len=len(raw_content),
            )
            repaired = await _repair_critique(raw_content, critic_llm)
            if repaired is not None:
                log.info(
                    "Critique schema repair succeeded",
                    violation_count=len(repaired.violations),
                    passes=repaired.passes,
                )
                result = repaired
            else:
                _bump_verifier_failure("self_refine", "parse_error")
                log.error(
                    "self_refine_critic_unavailable — draft ships unaudited",
                    reason="parse_error",
                    parsing_error=short_err(perr) if perr else None,
                    finish_reason=finish_reason,
                    raw_content_len=len(raw_content),
                    raw_content=raw_content[:2000],
                )
                return _verifier_unavailable_critique(
                    "parse_error",
                    "Critic output was unparseable and the repair pass failed.",
                )
        log.info(
            "Critique result",
            passes=result.passes,
            confidence=round(result.confidence, 2),
            violation_count=len(result.violations),
            critical=sum(1 for v in result.violations if v.severity == "critical"),
            major=sum(1 for v in result.violations if v.severity == "major"),
            minor=sum(1 for v in result.violations if v.severity == "minor"),
        )
        return result
    except Exception as e:
        record_gemini_flash_failure()
        reason = _classify_critic_exception(e)
        _bump_verifier_failure("self_refine", reason)
        log.warning(
            "self_refine_critic_unavailable",
            reason=reason,
            error=short_err(e),
            exc_info=True,
        )
        return _verifier_unavailable_critique(reason, short_err(e))


async def _refine(
    user_query: str,
    intent: UserIntent,
    response: str,
    critique: Critique,
    refiner_llm=None,
    retrieved_sources_whitelist: str = "",
) -> str:
    """Run a single refinement pass. Returns the revised response.

    On any error: returns the original response so the user gets SOMETHING
    rather than nothing.

    `retrieved_sources_whitelist` is threaded through so the refiner can
    substitute a real retrieved citation for a hallucinated one flagged
    under `unretrieved_citation`, instead of restoring the invention.
    """
    # Circuit breaker: skip the refiner when Gemini Flash is unhealthy.
    # Returning the original response is the existing fallback anyway.
    from core.clients import (
        is_gemini_flash_available, record_gemini_flash_failure,
        record_gemini_flash_success,
    )
    if not is_gemini_flash_available():
        log.warning("Gemini Flash circuit open — skipping refinement",
                    fast_fail=True)
        return response

    try:
        with log_time(log, "Self-refine refinement"):
            llm = refiner_llm or get_gemini_flash_full(
                temperature=0.3, max_output_tokens=20000, thinking_budget=2048,
            )
            intent_json = intent.model_dump_json(indent=2)
            violations_block = _format_violations(critique.violations)
            # WHY this exists: REFINE_PROMPT had no instruction to write in
            # the user's language. Its ONLY language content was Rule 6,
            # "FIXED-ENGLISH ANCHOR ENFORCEMENT" — a long, detailed passage
            # about what must be kept in ENGLISH inside a regional draft
            # (statutory references, case citations, Latin digits). Nothing
            # anywhere told it to keep the rest in the target language.
            #
            # So a refiner handed an Odia draft read a page about producing
            # English and inferred the target from `intent_json`'s
            # "language": "or" field — a data field, not an instruction. It
            # rewrote the document into English (measured: 9,740 Odia chars
            # in, 12,411 English chars out).
            #
            # The generator never had this problem because it goes through
            # localize_prompt(); the refiner never called it. Passed as a
            # template VARIABLE rather than concatenated so any braces in the
            # localized text are not parsed as placeholders, and positioned
            # immediately before "Produce the revised response now" — the
            # depth-parity work showed an instruction buried far from the
            # task does not move the output.
            _lang = getattr(intent, "language", "en") or "en"
            language_directive = ""
            if _lang != "en":
                from core.language import localize_prompt as _localize
                language_directive = _localize("", _lang, intent).strip()
            prompt = _prompt_for(REFINE_PROMPT, refiner_llm)
            chain = prompt | llm
            # Bound the refiner too — same reasoning as the critic above,
            # with deadline-aware clamping.
            from core.deadline import bounded_wait_for
            result = await bounded_wait_for(
                asyncio.to_thread(
                    chain.invoke,
                    {
                        "query":           wrap_untrusted(user_query),
                        "intent_json":     intent_json,
                        "violations_block": violations_block,
                        "response":        response,
                        "language_directive": language_directive,
                        "retrieved_sources_whitelist": (
                            retrieved_sources_whitelist
                            or "(none — restrict yourself to fixing non-citation "
                               "violations; do not touch existing citations for this call)"
                        ),
                    },
                ),
                # 60s -> 180s (2026-10-16): a Claude refine re-emits the
                # whole draft at ~80 tokens/s; a 48k-char writ took 115 s.
                local_timeout=180,
            )
        _record_tokens("SelfRefine", "refine", result)
        record_gemini_flash_success()
        text = getattr(result, "text", "") or getattr(result, "content", "")
        if isinstance(text, list):
            text = "".join(
                b.get("text", "") if isinstance(b, dict) else getattr(b, "text", str(b))
                for b in text
            )
        elif not isinstance(text, str):
            text = str(text)

        # A rewrite that ran out of output budget is a TRUNCATED document, not
        # a refinement. The refiner re-emits the whole response, so hitting the
        # cap means the tail is simply missing — and the length guards below
        # cannot tell that apart from a legitimately tighter draft. Only the
        # provider's own finish reason can, and until now nothing read it: the
        # critic checks `finish_reason`, the refiner never did.
        _finish = str(
            (getattr(result, "response_metadata", None) or {}).get("finish_reason") or ""
        ).upper()
        if _finish in ("MAX_TOKENS", "LENGTH"):
            log.warning(
                "Refinement hit the output cap — discarding the truncated "
                "rewrite and keeping the original response",
                finish_reason=_finish,
                original_len=len(response),
                truncated_len=len(text),
            )
            return response

        log.info(
            "Refinement done",
            original_len=len(response),
            refined_len=len(text),
            len_diff=len(text) - len(response),
            finish_reason=_finish or "unknown",
        )
        return text
    except Exception as e:
        record_gemini_flash_failure()
        log.warning(
            "Refinement LLM call failed; returning original response",
            error=short_err(e),
            exc_info=True,
        )
        return response


# ---------------------------------------------------------------------------
# The main loop
# ---------------------------------------------------------------------------

async def self_refine(
    response: str,
    user_query: str,
    intent: Optional[UserIntent],
    *,
    max_iterations: int = 2,
    min_response_chars: int = 500,
    critic_llm=None,
    refiner_llm=None,
    source_languages: tuple[str, ...] = (),
    source_registry: object = None,
    placeholder_mode: bool = False,
    shrink_floor: float = 0.7,
    cumulative_shrink_floor: float = 0.65,
    extra_critique_rules: str = "",
) -> tuple[str, list[Critique]]:
    """Generate-critique-refine loop over an existing response.

    The caller has already produced the initial response. This function
    audits it against the typed intent and refines it once (or twice) when
    violations are found.

    Skip-when-trivial:
      - intent is None / has confidence < 0.5 / expresses no explicit
        directives → no critic call, return original.
      - response < min_response_chars → no critic call (not worth the
        cost; the response is too thin to refine usefully).

    Force-run on language mismatch:
      When `source_languages` includes any code that differs from the
      target response language (intent.language), the critic runs even
      if the intent expresses no other directives. This catches the
      "English-query + Marathi-PDF → mixed response" failure mode at
      the audit layer — localize_prompt's directive is the primary
      defence, but the critic is the safety net when Gemini ignores
      the directive.

    `extra_critique_rules` is inserted into CRITIQUE_PROMPT before "What NOT
    to do" on every critique of this call (drafting passes
    LABOUR_CRITIQUE_RULES for labour-law drafts). Empty by default: the
    prompt is then CRITIQUE_PROMPT unchanged.

    Returns:
      (final_response, list_of_Critiques) — the critique list is the
      per-iteration record for telemetry. Empty list when the loop was
      skipped.
    """
    has_directives = _intent_has_directives(intent)
    has_lang_mismatch = _source_language_mismatch(intent, source_languages)
    # Phase 5 (citation-grounding pipeline): also force the loop when a
    # populated source_registry is supplied. Even with no explicit intent
    # directives, if the caller retrieved N real sources we want the critic
    # to verify the response actually cites from that pool rather than
    # hallucinating. Skip force-run when registry is empty.
    has_registry = bool(source_registry) and getattr(source_registry, "__len__", lambda: 0)() > 0
    if not (has_directives or has_lang_mismatch or has_registry):
        log.info(
            "self_refine_completed",
            outcome=AuditOutcome.skipped.value,
            iterations=0,
            critic_failures=0,
            refiner_failures=0,
            original_len=len(response),
            final_len=len(response),
        )
        return response, []

    # Compute the allowed-citation whitelist ONCE, reuse across iterations.
    _whitelist = ""
    if has_registry and hasattr(source_registry, "serialize_for_critic"):
        _whitelist = source_registry.serialize_for_critic()
    if len(response) < min_response_chars:
        log.info(
            "Self-refine skipped — response below min length",
            response_chars=len(response), min=min_response_chars,
        )
        log.info(
            "self_refine_completed",
            outcome=AuditOutcome.skipped.value,
            iterations=0,
            critic_failures=0,
            refiner_failures=0,
            original_len=len(response),
            final_len=len(response),
        )
        return response, []

    # When the loop is force-run on language-mismatch but the caller passed
    # no intent, build a default one so the critic still has a typed
    # ground-truth to reason against (the language='en' branch of the
    # critic prompt is enough to catch script mixing).
    critic_intent = intent if intent is not None else default_intent()

    history: list[Critique] = []
    current = response
    original_response_len = len(response)  # for cumulative-shrink guard
    critic_failures = 0
    refiner_failures = 0
    _max_iter = max_iterations
    _refine_allowed = True
    for iteration in range(max_iterations + 1):  # +1 for the final critique
        # Adaptive budget (PR 2): read the request clock before each pass.
        _rem = _deadline_remaining()
        if _rem is not None:
            if _rem < SELF_REFINE_SKIP_REFINE_BELOW_S:
                if iteration > 0:
                    # A rewrite already happened; there is no time for the
                    # closing critique. Ship what we have, marked exhausted.
                    log.warning(
                        "self_refine_completed",
                        outcome=AuditOutcome.unverified_budget_exhausted.value,
                        reason="deadline_low",
                        remaining_s=round(_rem, 1),
                        iterations=iteration,
                        critic_failures=critic_failures,
                        refiner_failures=refiner_failures,
                        original_len=original_response_len,
                        final_len=len(current),
                    )
                    return current, history
                if _refine_allowed:
                    log.warning(
                        "self_refine budget adapted: critique only, no rewrite",
                        remaining_s=round(_rem, 1),
                        threshold_s=SELF_REFINE_SKIP_REFINE_BELOW_S,
                    )
                _refine_allowed = False
            elif _rem < SELF_REFINE_SINGLE_PASS_BELOW_S and _max_iter > 1:
                log.warning(
                    "self_refine budget adapted: single critique+refine pass",
                    remaining_s=round(_rem, 1),
                    threshold_s=SELF_REFINE_SINGLE_PASS_BELOW_S,
                    max_iterations_before=_max_iter,
                )
                _max_iter = 1
        critique = await _critique(
            user_query, critic_intent, current, critic_llm,
            retrieved_sources_whitelist=_whitelist,
            extra_rules=extra_critique_rules,
        )
        # Q-19 fix: in placeholder mode (drafting produced a no-case-facts
        # draft whose case-specific fields are intentionally bracketed
        # placeholders), the `placeholder_marker` category is INVERTED — the
        # brackets are correct output, not defects. Drop those violations
        # before they reach the refiner, which would otherwise "fix" them by
        # inventing case facts (the Q-19 regression). Every other category —
        # including `unretrieved_citation`, the fabricated-citation check Q-1
        # switched on — still applies, so this narrows the critic, it does not
        # disable it.
        if placeholder_mode and critique.violations:
            _kept = [v for v in critique.violations if v.field != "placeholder_marker"]
            _dropped = len(critique.violations) - len(_kept)
            if _dropped:
                log.info(
                    "Self-refine: suppressed placeholder_marker violations "
                    "(placeholder mode — bracketed fields are correct output)",
                    dropped=_dropped, remaining=len(_kept), iteration=iteration,
                )
                critique = critique.model_copy(update={
                    "violations": _kept,
                    "passes": critique.passes or not _kept,
                })
        history.append(critique)

        # Fail-closed branch: the critic could not run (transport / parse /
        # timeout / rate-limit / circuit-open). The response ships behind
        # x_audit_status="unverified" — we attempt ONE fallback refine on
        # the same violations block so the caller gets a best-effort audit
        # even when the critic itself was unavailable, then mark the
        # request unverified and stop the loop. Never silently pass.
        if _critique_is_verifier_unavailable(critique):
            critic_failures += 1
            mark_unverified()
            if iteration == 0 and len(current) >= min_response_chars:
                fallback = await _refine(
                    user_query, critic_intent, current, critique, refiner_llm,
                    retrieved_sources_whitelist=_whitelist,
                )
                # Audit 2026-09-15: same cumulative shrink floor as the main
                # loop; a rewrite that lost >15% of the draft is not accepted.
                if fallback and fallback != current and len(fallback) >= 0.85 * len(current):
                    current = fallback
                else:
                    refiner_failures += 1
            log.warning(
                "self_refine_completed",
                outcome=AuditOutcome.unverified_critic_failed.value,
                iterations=iteration,
                critic_failures=critic_failures,
                refiner_failures=refiner_failures,
                original_len=original_response_len,
                final_len=len(current),
            )
            return current, history

        if critique.passes:
            # A genuine pass carries the model's own confidence (measured:
            # 0.9-1.0). Under the fail-closed regime introduced 2026-09-09
            # the critic never fabricates `passes=True, confidence=0.0` on
            # error — those paths now route through the
            # `_critique_is_verifier_unavailable` branch above.
            #
            # Defensive belt-and-braces: a real critic response can still
            # come back shaped like `passes=True, confidence=0.0, []` (an
            # actual LLM answer that just happens to be low-confidence).
            # If we already shrank the draft in an earlier iteration, that
            # "pass" would silently bless the loss. Revert to the caller's
            # original instead — the same tripwire that caught the 2026
            # shrunken-intermediate regression.
            _unverified = critique.confidence == 0.0 and not critique.violations
            if _unverified and len(current) < original_response_len:
                log.warning(
                    "Self-refine ended on an unverified pass with the "
                    "response already shortened; reverting to the caller's "
                    "original",
                    iteration=iteration,
                    original_len=original_response_len,
                    current_len=len(current),
                    drop_pct=round(
                        100 * (1 - len(current) / max(original_response_len, 1)), 1),
                    cumulative_violations=sum(len(c.violations) for c in history),
                )
                log.info(
                    "self_refine_completed",
                    outcome=AuditOutcome.refined_and_failed.value,
                    reason="unverified_pass_after_shrink",
                    iterations=iteration,
                    critic_failures=critic_failures,
                    refiner_failures=refiner_failures,
                    original_len=original_response_len,
                    final_len=original_response_len,
                )
                return response, history
            outcome = (
                AuditOutcome.refined_and_passed
                if iteration > 0
                else AuditOutcome.passed
            )
            log.info(
                "self_refine_completed",
                outcome=outcome.value,
                iterations=iteration,
                critic_failures=critic_failures,
                refiner_failures=refiner_failures,
                original_len=original_response_len,
                final_len=len(current),
                confidence=round(critique.confidence, 2),
                verified=not _unverified,
                cumulative_violations=sum(len(c.violations) for c in history),
            )
            return current, history
        # If confidence is too low, the critic isn't trustworthy — stop
        # rather than refine on a shaky verdict (see 2026 research:
        # self-correction without grounding can degrade quality).
        if critique.confidence < 0.5:
            log.info(
                "self_refine_completed",
                outcome=AuditOutcome.refined_and_failed.value,
                reason="low_confidence_critique",
                iterations=iteration,
                critic_failures=critic_failures,
                refiner_failures=refiner_failures,
                original_len=original_response_len,
                final_len=len(current),
                confidence=round(critique.confidence, 2),
                violation_count=len(critique.violations),
            )
            return current, history
        if iteration >= _max_iter:
            log.warning(
                "self_refine_completed",
                outcome=AuditOutcome.unverified_budget_exhausted.value,
                iterations=iteration,
                critic_failures=critic_failures,
                refiner_failures=refiner_failures,
                original_len=original_response_len,
                final_len=len(current),
                final_violations=len(critique.violations),
                max_iterations_effective=_max_iter,
            )
            return current, history
        if not _refine_allowed:
            # Deadline too close for a rewrite. The failing critique is in
            # `history`, so the caller can surface the violations.
            log.warning(
                "self_refine_completed",
                outcome=AuditOutcome.budget_low_skipped_refine.value,
                iterations=iteration,
                critic_failures=critic_failures,
                refiner_failures=refiner_failures,
                original_len=original_response_len,
                final_len=len(current),
                final_violations=len(critique.violations),
            )
            return current, history
        # Refine
        refined = await _refine(
            user_query, critic_intent, current, critique, refiner_llm,
            retrieved_sources_whitelist=_whitelist,
        )
        if refined == current:
            # _refine returns the input unchanged on any exception (see
            # `except` handler at line ~1840). Count that as a refiner
            # failure so operators can see it in the terminal outcome log.
            refiner_failures += 1
        # Destructive-refinement guard #1 (PER-ITERATION): reject a
        # refinement that drops the response length by more than 30%
        # in a single step. Observed 2026-07-30 on a Hindi anticipatory-
        # bail draft — critic flagged 14 violations against a well-formed
        # 7,643-char draft and the refiner rewrote it into 3,233 chars
        # trying to fix all of them at once. Long drafts should get
        # LONGER (or roughly stay the same) after refinement — dropping
        # to under 70% of the input signals a runaway rewrite, not a fix.
        # Guard applies to responses >2K chars (short responses can
        # legitimately shrink after e.g. a table format fix).
        #
        # The floor is per-caller. 0.7 suits conversational answers, where a
        # format fix can legitimately compress prose. It is far too loose for a
        # finished DRAFT: a 13% loss measured on a real MOU (26,048 -> 22,626
        # chars) sailed through and shipped, and a lawyer reading the result
        # cannot tell that clauses were deleted after generation. Drafting
        # therefore passes a much tighter floor — see agents/drafting.py.
        # It is not set to ~1.0 because some shrink is CORRECT: stripping a
        # fabricated citation or a duplicated paragraph makes the draft
        # shorter and better.
        if len(current) > 2000 and len(refined) < len(current) * shrink_floor:
            log.warning(
                "Refinement destructively shortened response; keeping original",
                original_len=len(current),
                refined_len=len(refined),
                drop_pct=round(100 * (1 - len(refined) / max(len(current), 1)), 1),
                floor_pct=round(100 * shrink_floor),
                iteration=iteration,
                violation_count=len(critique.violations),
            )
            # Skip the refinement, break the loop — retrying would just
            # feed the shorter draft back to the critic and produce further
            # destructive shortening.
            log.info(
                "self_refine_completed",
                outcome=AuditOutcome.refined_and_failed.value,
                reason="destructive_shrink_per_iter",
                iterations=iteration,
                critic_failures=critic_failures,
                refiner_failures=refiner_failures,
                original_len=original_response_len,
                final_len=len(current),
            )
            return current, history
        # Destructive-refinement guard #2 (CUMULATIVE): the per-iteration
        # guard misses the "three small shrinks that add up" case
        # observed 2026-08-02 on a bail-app draft — iter1 shrunk 9484→
        # 7954 (-16%), iter2 shrunk 7954→6141 (-23%), cumulative -35%.
        # Each step under the per-iter threshold but the aggregate is
        # user-visible damage. Revert to the ORIGINAL response (not the
        # partially-shrunk `current`) because both mid-states were also
        # unwanted shrinks.
        if (original_response_len > 2000
                and len(refined) < original_response_len * cumulative_shrink_floor):
            log.warning(
                "Refinement cumulative-shrink exceeded budget; reverting to original",
                original_response_len=original_response_len,
                refined_len=len(refined),
                drop_pct=round(100 * (1 - len(refined) / max(original_response_len, 1)), 1),
                iteration=iteration,
            )
            log.info(
                "self_refine_completed",
                outcome=AuditOutcome.refined_and_failed.value,
                reason="destructive_shrink_cumulative",
                iterations=iteration,
                critic_failures=critic_failures,
                refiner_failures=refiner_failures,
                original_len=original_response_len,
                final_len=original_response_len,
            )
            return response, history
        current = refined

    log.info(
        "self_refine_completed",
        outcome=AuditOutcome.unverified_budget_exhausted.value,
        iterations=max_iterations,
        critic_failures=critic_failures,
        refiner_failures=refiner_failures,
        original_len=original_response_len,
        final_len=len(current),
    )
    return current, history
