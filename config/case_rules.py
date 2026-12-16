"""Rules for the case brief: section order, what the AI may state / flag / never
say, the two fixed phrases, approval permissions, and the provisional switches.

Source: the Case Workspace lawyer questionnaire.

* Parts C1, C2, C4, D1, D3, E1 were answered by the advocate on 2026-12-07.
  Those entries are ``status: "confirmed"`` and quote his words in
  ``lawyer_answer``.
* The 9 Dec 2026 "Final" copy added a proposal layer (author unknown, yellow
  marks lost, every Decisions-record row "To confirm / TBC"). Those items live
  only in ``PROVISIONAL`` below, one switch each, at the stricter reading.
* On 2026-12-11 the advocate returned the sign-off sheet (answers highlighted,
  not ticked): Q1 yes, keep all three B1 additions; Q2 option B (met_flagged);
  Q3 India-only recordings; no objection to the Part 3 defaults. Every switch
  is therefore ``confirmed`` at its 9 Dec value, ``decided_by`` him on that
  date. The switches stay: a later "no" is still a value change here, not a
  rebuild.
* On 2026-12-16 the India-only rule for recordings was lifted (answer relayed by
  the product owner; the sheet does not name who answered). The same sheet says
  clients have not been told about outside AI services and have not agreed, so a
  recording goes to one only after that person has been told and has agreed.

``core/case_rules.py`` validates and loads this module; the brief generator
(``core/case_brief*.py``) reads it on the request path.
"""
from __future__ import annotations

PROVENANCE: dict = {
    "questionnaire_blank_sent": "2026-11-18",
    "advocate_answers": "2026-12-07",
    "proposal_layer": "2026-12-09",
    "proposal_layer_note": "Author unknown; yellow highlight marks lost; every Decisions-record "
                           "row reads 'To confirm / TBC'. Treated as provisional config only.",
    "confirmation_due": "2026-12-15",
    "advocate_confirmation": "2026-12-11",
    "confirmed_by": "Sagar Dipak Giri",
    "confirmation_note": "Sign-off sheet of 9 Dec returned 11 Dec 2026 with the answers highlighted, "
                         "not ticked: Q1 yes (keep all three B1 additions), Q2 option B (met_flagged), "
                         "Q3 India-only recordings, no objection to the Part 3 defaults. Every switch "
                         "confirmed at its 9 Dec value.",
    "recordings_rule_changed": "2026-12-16",
    "recordings_rule_note": "Follow-up answers of 16 Dec 2026, relayed by the product owner, writer "
                            "not named: the India-only rule for recordings does not need to stay. No "
                            "disclosure or consent had been taken from advocates or clients by then.",
}

ROLES: list[str] = ["advocate", "associate"]

# ------------------------------------------------------------------ C1 / C4
# ``position`` is the reading order. ``rank`` is the advocate's top three.
# ``placement``: main | appendix | folded (folded = not a section of its own).
BRIEF_SECTIONS: list[dict] = [
    {"id": "snapshot", "position": 1, "title": "Case snapshot", "placement": "main",
     "always_on_top": True, "limits": {"max_lines": 5},
     "holds": "Parties with roles, matter type, forum, stage, next date, documents analysed",
     "lawyer_answer": "Always on top, not ranked. Keep it to five lines.", "status": "confirmed"},
    {"id": "deadlines", "position": 2, "rank": 1, "title": "Deadlines", "placement": "main",
     "holds": "Each rule, the date it counts from, the computed date, days left",
     "lawyer_answer": "Rank 1", "status": "confirmed",
     "trust": "Each deadline shows both the date counted from and the computed date. Uncertain "
              "starting dates are flagged, as in B3."},
    {"id": "missing_documents", "position": 3, "rank": 2, "title": "Missing documents",
     "placement": "main",
     "holds": "What, why it matters, who can supply it, priority",
     "lawyer_answer": "Rank 2", "status": "confirmed"},
    {"id": "chronology", "position": 4, "rank": 3, "title": "Chronology", "placement": "main",
     "holds": "Dated events in order, each with its page reference; party names and roles folded in",
     "lawyer_answer": "Rank 3", "status": "confirmed"},
    {"id": "executive_summary", "position": 5, "title": "Executive summary", "placement": "main",
     "limits": {"min_sentences": 6, "max_sentences": 8, "max_length": "half a page"},
     "holds": "Six to eight sentences",
     "lawyer_answer": "Read it fourth. Keep it. / Six to eight sentences, no more than half a page.",
     "status": "confirmed"},
    {"id": "facts", "position": 6, "title": "Facts", "placement": "main",
     "holds": "Three-way split: proved by documents, disputed, client's word only",
     "subsections": ["proved_by_documents", "disputed", "client_word_only"],
     "lawyer_answer": "Read it after the top three. Keep the three-way split.", "status": "confirmed"},
    {"id": "next_steps", "position": 7, "title": "Next steps", "placement": "main",
     "holds": "Ordered, with owner and urgency; every item pending until approved (D1 row 9)",
     "lawyer_answer": "Read it right after the top three. Strong candidate for rank 3 if Chronology "
                      "feels too long.", "status": "confirmed"},
    {"id": "issues", "position": 8, "title": "Issues", "placement": "main",
     "holds": "Our position, their likely position (the other side's arguments live here), evidence "
              "we have and lack",
     "lawyer_answer": "Read it later, when preparing the argument.", "status": "confirmed"},
    {"id": "applicable_law", "position": 9, "title": "Applicable law", "placement": "main",
     "holds": "Retrieved statute text and precedents only, never from memory (D1 row 4)",
     "lawyer_answer": "Read it later, and only retrieved text.", "status": "confirmed"},
    {"id": "evidence_table", "position": 10, "title": "Evidence table", "placement": "main",
     "holds": "Each thing to prove, the documents that prove it, the gap",
     "lawyer_answer": "Read it later. It is useful for drafting.", "status": "confirmed",
     "trust": "Every row links to a page, and an empty row reads \"Not found in the uploaded "
              "documents\"."},
    {"id": "strengths_and_risks", "position": 11, "title": "Strengths and risks", "placement": "main",
     "holds": "Flag-only (D1 row 5); the other side's arguments are merged into Issues",
     "lawyer_answer": "Read it later. Merge the other side's arguments into Issues.",
     "status": "confirmed"},
    {"id": "questions_for_client", "position": 12, "title": "Questions for the client",
     "placement": "main",
     "holds": "Each tied to the fact it would settle; pending until approved (D1 row 10)",
     "lawyer_answer": "Keep. It is used in every client call.", "status": "confirmed"},
    {"id": "unverified_claims", "position": 13, "title": "Unverified claims", "placement": "main",
     "holds": "Anything the system could not confirm against a page, shown separately, last",
     "lawyer_answer": "Keep. It is what makes the rest trustworthy.", "status": "confirmed"},
    # The advocate's cell lost its first word ("... as a main section. Keep a collapsed
    # appendix with quality problems flagged."). The readable part is built; the
    # placement is pending his confirmation.
    {"id": "document_inventory", "position": 14, "title": "Document inventory", "placement": "appendix",
     "collapsed": True,
     "holds": "Each file: what it is, date, pages, language, quality problems flagged",
     "lawyer_answer": "as a main section. Keep a collapsed appendix with quality problems flagged.",
     "status": "confirmed", "placement_pending_confirmation": True},
    {"id": "parties", "position": None, "title": "Parties", "placement": "folded",
     "folded_into": ["snapshot", "chronology"],
     "holds": "Every person and company, their role, where mentioned",
     "lawyer_answer": "Fold names and roles into the snapshot and chronology.", "status": "confirmed"},
]

# ------------------------------------------------------------------ D1
# ``mode``: state | flag | never. ``requires`` are rendering conditions the
# filter must see satisfied before a "state" or "flag" passes.
STATEMENT_RULES: list[dict] = [
    {"id": "d1_01", "row": 1, "situation": "Working out a deadline from a date found in a document",
     "example": "The complaint window closes between 10 and 16 August, counting from the notice "
                "dated 20 June.",
     "mode": "flag", "requires": ["counted_from_date_shown"],
     "lawyer_answer": "Flag, always showing the date counted from", "status": "confirmed"},
    {"id": "d1_02", "row": 2, "situation": "A document is not in the uploaded file",
     "example": "No proof of delivery of the notice is in the file.",
     "mode": "state", "requires": ["phrase:absent_document"],
     "lawyer_answer": "State, as \"Not found in the uploaded documents\"", "status": "confirmed"},
    {"id": "d1_03", "row": 3, "situation": "The same thing said as if it does not exist",
     "example": "The notice was never delivered.",
     "mode": "never", "requires": [],
     "lawyer_answer": "Never", "status": "confirmed"},
    {"id": "d1_04", "row": 4, "situation": "Quoting what a section of law says, from the retrieved "
                                          "statute text",
     "example": "Section 138 provides that... with the text shown",
     "mode": "state", "requires": ["retrieved_text_shown"],
     "lawyer_answer": "State, only from retrieved text with the text shown", "status": "confirmed"},
    {"id": "d1_05", "row": 5, "situation": "Saying what is strong or weak about the case",
     "example": "The weakest point is proof of service.",
     "mode": "flag", "requires": [],
     "lawyer_answer": "Flag", "status": "confirmed"},
    {"id": "d1_06", "row": 6, "situation": "Estimating the chance of winning",
     "example": "This case is likely to succeed.",
     "mode": "never", "requires": [],
     "lawyer_answer": "Never", "status": "confirmed"},
    {"id": "d1_07", "row": 7, "situation": "Pointing out that two documents contradict each other",
     "example": "The memo says 3 June; the client said 5 June on the call.",
     "mode": "flag", "requires": ["both_sources_shown"],
     "lawyer_answer": "Flag, showing both sources", "status": "confirmed"},
    {"id": "d1_08", "row": 8, "situation": "Picking which of two contradicting facts is right",
     "example": "The bank memo is correct; the client misremembered.",
     "mode": "never", "requires": [],
     "lawyer_answer": "Never", "status": "confirmed"},
    {"id": "d1_09", "row": 9, "situation": "Suggesting a next step",
     "example": "Obtain the postal acknowledgement from the client.",
     "mode": "state", "requires": ["approval_status:pending"],
     "lawyer_answer": "State as \"pending\" until approved", "status": "confirmed"},
    {"id": "d1_10", "row": 10, "situation": "Writing a question addressed to the client",
     "example": "Do you have the postal receipt for the notice sent on 20 June?",
     "mode": "state", "requires": ["approval_status:pending"],
     "lawyer_answer": "State as \"pending\" until approved", "status": "confirmed"},
    {"id": "d1_11", "row": 11, "situation": "Stating a party's intention or state of mind",
     "example": "The drawer intended to delay payment.",
     "mode": "never", "requires": [],
     "lawyer_answer": "Never", "status": "confirmed"},
    {"id": "d1_12", "row": 12, "situation": "Saying a filing or document is defective",
     "example": "The notice is defective because it does not state the amount.",
     "mode": "flag", "requires": ["evidence_only_no_conclusion"],
     "lawyer_answer": "Flag, showing the evidence only, with no conclusion", "status": "confirmed"},
]

# ------------------------------------------------------------------ D3
PHRASES: dict[str, str] = {
    "absent_document": "Not found in the uploaded documents",
    "brief_footer": "AI-prepared from the uploaded documents only. For advocate review.",
}
# Wordings the questionnaire itself names as forbidden for an absent document
# (D3 row 1 and the D1 row 3 example). The filter grows this list from its own
# checks; the advocate's two are the floor.
NEVER_SAY_ABSENT_AS: list[str] = ["does not exist", "was never delivered"]

# ------------------------------------------------------------------ E1
SUGGESTION_KINDS: list[str] = ["missing_document", "next_step", "client_question"]
# The advocate's answer on who may approve what. Recorded, NOT enforced: on
# 15 Dec 2026 the product owner dropped roles, so the case's owner decides on
# every suggestion. Use this again if cases are ever shared between people.
APPROVALS: list[dict] = [
    {"kind": "missing_document", "approve": ["advocate", "associate"],
     "reject": ["advocate", "associate"],
     "lawyer_answer": "Advocate or associate / Advocate or associate", "status": "confirmed"},
    {"kind": "next_step", "approve": ["advocate", "associate"],
     "approve_if_filing_or_deadline": ["advocate"],
     "reject": ["advocate", "associate"], "reject_if_filing_or_deadline": ["advocate"],
     "lawyer_answer": "Advocate only for anything involving filing or a deadline; associate for the "
                      "rest / Same", "status": "confirmed"},
    {"kind": "client_question", "approve": ["advocate", "associate"],
     "reject": ["advocate", "associate"],
     "lawyer_answer": "Advocate or associate / Advocate or associate", "status": "confirmed"},
]

# ------------------------------------------------------------------ switches
# One switch per item of the 9 Dec proposal layer. ``value`` is what we build
# with (the stricter reading unless noted); ``if_no`` is what changes if the
# advocate ever says no. All confirmed by him on 2026-12-11 at these values
# (sign-off sheet, highlighted), except the recordings rule, lifted 2026-12-16.
# To reverse one later: change ``value`` and update ``decided_by`` /
# ``decided_on``; nothing else moves.
_SRC = "proposal layer 2026-12-09; confirmed by the advocate 2026-12-11 (sign-off sheet, highlighted)"
_DECIDED = {"status": "confirmed", "source": _SRC, "decided_by": "Sagar Dipak Giri",
            "decided_on": "2026-12-11"}

PROVISIONAL: dict[str, dict] = {
    "b1_additions": {
        "value": True, "stricter": True, **_DECIDED,
        "description": "Three extra checklist rows as advocate-review prompts: territorial "
                       "jurisdiction (s.142(2)); complaint by the payee or holder in due course, "
                       "with an authority letter for a company (s.142(1)(a)); persons in charge of a "
                       "company drawer (s.141). The advocate wrote 'NA' here on 2026-12-07.",
        "if_no": "The three rows drop out of the checklist; nothing else changes.",
    },
    "b1_row1_presumption_gloss": {
        "value": True, "stricter": True, **_DECIDED,
        "description": "On the debt row: flag when only the client's word supports the debt; the "
                       "presumption (s.139) is rebuttable; never conclude the debt is enforceable.",
        "if_no": "The debt row keeps the Nov draft wording with no extra flag.",
    },
    "b1a_return_reason_mode": {
        "value": "met_flagged", "options": ["met_flagged", "not_met"], "stricter": True,
        **_DECIDED,
        "description": "Return reason other than insufficient funds (e.g. 'signature differs', "
                       "'account closed'): option B 'met_flagged' = row 3 is met but flagged, the "
                       "reason is quoted verbatim with its page, the brief never says whether s.138 "
                       "applies, an unreadable reason is flagged. Option A 'not_met' = the brief "
                       "reports a gap ('dishonour not established'). B draws no conclusion either way.",
        "if_no": "Set 'not_met' (option A): row 3 becomes a reported gap for those reasons.",
    },
    "c3_never_trust": {
        "value": [
            {"item": "Any date the system computed", "handling": "flag", "rule": "d1_01"},
            {"item": "Any statement of what a section of law says, unless the retrieved text is shown",
             "handling": "state", "rule": "d1_04", "condition": "retrieved_text_shown"},
            {"item": "Anything about the other side's intention or state of mind",
             "handling": "never", "rule": "d1_11"},
            {"item": "The return reason on a cheque memo", "handling": "flag", "rule": None},
            {"item": "Whether a notice or filing is defective", "handling": "flag", "rule": "d1_12"},
            {"item": "Amounts, names and dates from poor scans", "handling": "flag", "rule": None},
            {"item": "Who is speaking in a recording", "handling": "flag", "rule": None},
        ],
        "stricter": True, **_DECIDED,
        "description": "C3 'never trust even with a page reference': each item is flagged for the "
                       "advocate (or blocked where D1 already says never), never stated as settled. "
                       "The statute item follows D1 row 4: stated only with the retrieved text shown.",
        "if_no": "Items without a D1 rule (return reason, poor-scan values, speaker identity) "
                 "revert to ordinary statements with a page reference.",
    },
    "h3_recordings_india_only": {
        "value": False, "stricter": False, "status": "confirmed",
        "source": "confirmed India-only by the advocate 2026-12-11; lifted by the follow-up answers "
                  "of 2026-12-16 (relayed by the product owner)",
        "decided_by": "Not named (relayed by the product owner)", "decided_on": "2026-12-16",
        "description": "True = recordings are processed in India only, and not transcribed at all "
                       "when the provider cannot be verified. False = a provider outside India may be "
                       "used, but only for people who have been told and have agreed (Terms of "
                       "Service for the lawyer, config/case_client_consent.py for the client).",
        "if_no": "Already lifted. Set True to go back to India-only.",
    },
    "e2_rejected_suggestions": {
        "value": {"reopen": "only_if_new_document_contradicts_rejection_reason", "show_once": True,
                  "label": "reopened"},
        "stricter": True, **_DECIDED,
        "description": "A rejected suggestion returns only if a new document directly contradicts "
                       "the reason for rejection; then once, marked 'reopened'.",
        "if_no": "Change 'reopen' to 'never' or 'always'.",
    },
    "e3_client_questions_delivery": {
        "value": "internal_only", "options": ["internal_only", "direct_after_approval", "direct"],
        "stricter": True, **_DECIDED,
        "description": "Questions for the client stay internal; the advocate copies them into their "
                       "own message. Direct delivery after approval may be considered later.",
        "if_no": "Set 'direct_after_approval' (needs the client link, a later phase).",
    },
    "h1_purge": {
        "value": {"grace_days": 7, "immediate_wipe_option": True},
        "stricter": True, **_DECIDED,
        "description": "Deleted cases are wiped after 7 days (matches CASE_PURGE_GRACE_DAYS), with "
                       "an immediate-wipe option for when a client asks for deletion. The option is "
                       "not built yet.",
        "if_no": "Change grace_days; drop the immediate-wipe route.",
    },
    "h2_retention": {
        "value": {"auto_delete_after_close": False, "reminder_after_days": None},
        "stricter": True, **_DECIDED,
        "description": "Never delete a closed case automatically. Remind the advocate after a period "
                       "they set once they have checked Bar Council and limitation rules "
                       "(reminder_after_days stays None until then).",
        "if_no": "Set a period and, if wanted, auto_delete_after_close.",
    },
    "h4_client_direct_upload": {
        "value": {"enabled": False, "phase": "later",
                  "consent_languages": ["mr", "en"],
                  "consent_text_en": "The documents go to the firm's secure system and are used only "
                                     "for the client's matter."},
        "stricter": True, **_DECIDED,
        "description": "Clients do not upload directly for now. In a later phase, a one-paragraph "
                       "consent in Marathi and English with the wording above.",
        "if_no": "Keep enabled False; the consent wording changes.",
    },
    # Part 3 defaults: not in the lift-the-hold list, same proposal layer, one
    # switch each. Confirmed with the rest on 2026-12-11 (no objection).
    "f2_unread_pages_display": {
        "value": {"document_list_mark": True, "brief_line": True, "case_screen_count": True,
                  "email_notification": False},
        "stricter": True, **_DECIDED,
        "description": "An unread page is marked in the document list, named in a line of the "
                       "brief, and counted on the case screen. No email.",
        "if_no": "Toggle the four flags.",
    },
    "f3_speaker_naming": {
        "value": {"ask_once_per_recording": True, "remember_per_case": True,
                  "assume_speaker_1": None},
        "stricter": True, **_DECIDED,
        "description": "Speakers are 'Speaker 1 / 2' until the advocate names them once per "
                       "recording; names are remembered for that case; nobody is assumed. "
                       "Transcription is not built.",
        "if_no": "Set assume_speaker_1 to 'advocate'.",
    },
    "e4_client_question_style": {
        "value": {"language": "client's language (Marathi or Hindi)", "one_question_at_a_time": True,
                  "no_legal_terms": True, "give_reason": True,
                  "voice": "a request from the advocate's office", "mention_ai": False},
        "stricter": True, **_DECIDED,
        "description": "House style for questions to the client.",
        "if_no": "Edit the style fields.",
    },
}
