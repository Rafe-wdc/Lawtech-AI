"""Cheque dishonour (s.138 Negotiable Instruments Act, 1881) playbook.

Source: Part B of the Case Workspace lawyer questionnaire, corrected by the
advocate on 2026-12-07 (tables B1 to B5). ``lawyer_answer`` fields quote that
document verbatim so the structured reading next to it can be checked.

``status`` says where each line comes from:

* ``confirmed``   the advocate wrote or kept it on 2026-12-07
* ``draft``       our Nov 2026 draft; the advocate left the correction cell blank
* ``provisional`` a proposal the advocate has not yet answered; carried only
                  while the named ``switch`` in ``config/case_rules.PROVISIONAL``
                  is on. The 9 Dec 2026 proposal layer (author unknown, yellow
                  marks lost) was confirmed by him on 2026-12-11, so those rows
                  are ``confirmed`` now and keep their ``switch``: a later "no"
                  is a config change, not a rebuild.

Nothing here is a legal conclusion. The playbook tells the brief what to look
for and when to flag; the D1 rules in ``config/case_rules.py`` decide what the
brief may say about it. Section numbers are references for the reader, never
quoted statute text (D1 row 4).
"""
from __future__ import annotations

# The advocate's answer on the sign-off sheet (highlighted, not ticked), 11 Dec 2026.
_Q1 = "Q1: yes, keep all three additions (sign-off sheet, highlighted, 11 Dec 2026)."
_Q2 = "Q2: option B, met but flagged (sign-off sheet, highlighted, 11 Dec 2026)."
_P3 = "Part 3 default, no objection (sign-off sheet, 11 Dec 2026)."

PLAYBOOK: dict = {
    "id": "cheque_dishonour_ni138",
    "matter_types": ["cheque_dishonour_ni138"],
    "title": "Cheque dishonour (Section 138, Negotiable Instruments Act, 1881)",
    "answers_dated": "2026-12-07",
    "proposals_dated": "2026-12-09",
    "confirmation_due": "2026-12-15",
    "confirmed_on": "2026-12-11",
    "confirmed_by": "Sagar Dipak Giri",
    # Rendering rules the advocate asked for in B3 and C2.
    "display": {
        "always_show_counted_from_and_computed": True,
        "deadline_statement_rule": "d1_01",  # computed deadlines are flag-only
        "absent_document_phrase": "absent_document",  # key into case_rules.PHRASES
    },
    # ----------------------------------------------------------------- B1
    "elements": [
        {
            "id": "debt",
            "order": 1,
            "text": "The cheque was issued for a legally enforceable debt or liability.",
            "draft_text": "The cheque was issued for a legally enforceable debt or liability",
            "lawyer_answer": None,
            "status": "draft",
            "proof": "documents",
            "law": ["NI Act s.138", "NI Act s.139"],
            "flags": [
                {
                    "text": "Only the client's word supports the debt: no document behind it.",
                    "status": "confirmed",
                    "switch": "b1_row1_presumption_gloss",
                },
            ],
            "notes": [
                {
                    "text": "The payee has a rebuttable presumption of debt (s.139). Show the documents "
                            "that prove the debt; never conclude that the debt is enforceable.",
                    "status": "confirmed",
                    "switch": "b1_row1_presumption_gloss",
                },
            ],
        },
        {
            "id": "presented_in_time",
            "order": 2,
            "text": "The cheque was presented to the bank within its validity period: "
                    "3 months from the date on the cheque.",
            "draft_text": "The cheque was presented to the bank within its validity period",
            "lawyer_answer": "Keep. Validity is 3 months from the date on the cheque.",
            "status": "confirmed",
            "proof": "deadline",
            "deadline": "validity",
            "law": ["NI Act s.138(a)"],
        },
        {
            "id": "dishonoured",
            "order": 3,
            "text": "The cheque was returned unpaid and the bank's return memo states the reason.",
            "draft_text": "The cheque was returned unpaid (insufficient funds, or similar)",
            "lawyer_answer": "the return memo must state the reason, and not every reason qualifies "
                             "(for example \"signature differs\" or \"account closed\" are treated "
                             "differently). Flag the reason for review.",
            "status": "confirmed",
            "proof": "document_field",
            "field": "return_memo.reason",
            "law": ["NI Act s.138"],
            "flags": [
                {
                    "text": "Always: the return reason exactly as written on the memo, with its page, "
                            "for advocate review.",
                    "status": "confirmed",
                },
                {
                    "text": "The return reason cannot be read from the memo.",
                    "status": "confirmed",
                    "switch": "b1a_return_reason_mode",
                },
            ],
            "notes": [
                {
                    "text": "A reason other than insufficient funds (for example \"signature differs\" "
                            "or \"account closed\") is treated as met-but-flagged (B1a option B): the "
                            "brief quotes the reason verbatim with its page and never says whether "
                            "s.138 applies. Option A would report a gap instead.",
                    "status": "confirmed",
                    "switch": "b1a_return_reason_mode",
                },
            ],
        },
        {
            "id": "notice_in_time",
            "order": 4,
            "text": "A written demand notice was sent within 30 days of the payee's receipt of "
                    "information from the bank about the dishonour.",
            "draft_text": "A written demand notice was sent within 30 days of receiving the bank's "
                          "return memo",
            "lawyer_answer": "Within 30 days of the payee's receipt of information from the bank",
            "status": "confirmed",
            "proof": "deadline",
            "deadline": "notice_30_days",
            "law": ["NI Act s.138(b)"],
        },
        {
            "id": "not_paid_in_15_days",
            "order": 5,
            "text": "The drawer failed to pay within 15 days of receipt of the notice.",
            "draft_text": "The notice was delivered, and 15 days passed without payment",
            "lawyer_answer": "The drawer failed to pay within 15 days of receipt of the notice",
            "status": "confirmed",
            "proof": "deadline",
            "deadline": "payment_15_days",
            "law": ["NI Act s.138(c)"],
        },
        {
            "id": "complaint_in_time",
            "order": 6,
            "text": "The complaint was filed within one month of the date the cause of action arose, "
                    "which is the day after the 15 days expire.",
            "draft_text": "The complaint is filed within one month after those 15 days end",
            "lawyer_answer": "Complaint filed within one month of the date the cause of action arose, "
                             "which is the day after the 15 days expire (Section 142(1)(b)). The court "
                             "may condone delay on sufficient cause",
            "status": "confirmed",
            "proof": "deadline",
            "deadline": "complaint_1_month",
            "law": ["NI Act s.142(1)(b)"],
            "notes": [
                {"text": "The court may condone delay on sufficient cause.", "status": "confirmed"},
            ],
        },
        # "Anything missing?" was answered "NA" on 2026-12-07. The three rows below
        # come from the 9 Dec proposal layer; they are review prompts (no document
        # list was given for them), not missing-document rows. Confirmed by the
        # advocate on 2026-12-11 (Q1: yes).
        {
            "id": "territorial_jurisdiction",
            "order": 7,
            "text": "The court has territorial jurisdiction over the complaint.",
            "draft_text": None,
            "lawyer_answer": _Q1,
            "status": "confirmed",
            "switch": "b1_additions",
            "proof": "advocate_review",
            "law": ["NI Act s.142(2)"],
        },
        {
            "id": "complainant_standing",
            "order": 8,
            "text": "The complaint is made by the payee or the holder in due course, with an "
                    "authority letter if the complainant is a company.",
            "draft_text": None,
            "lawyer_answer": _Q1,
            "status": "confirmed",
            "switch": "b1_additions",
            "proof": "advocate_review",
            "law": ["NI Act s.142(1)(a)"],
        },
        {
            "id": "company_drawer_persons",
            "order": 9,
            "text": "Where the drawer is a company, the persons in charge of its business are "
                    "identified and named.",
            "draft_text": None,
            "lawyer_answer": _Q1,
            "status": "confirmed",
            "switch": "b1_additions",
            "proof": "advocate_review",
            "law": ["NI Act s.141"],
            "notes": [
                {"text": "Applies only when the drawer is a company.", "status": "confirmed",
                 "switch": "b1_additions"},
            ],
        },
    ],
    # ----------------------------------------------------------------- B2
    # Draft items and the advocate's additions are both kept, each labelled, so
    # the advocate can strike ours at sign-off. ``often_missing`` is his word.
    "documents": [
        {
            "proves": ["debt"],
            "lawyer_answer": "Bank statement of the payee, ITR or GST entries, emails or WhatsApp "
                             "acknowledging the debt. Often missing: a signed written agreement.",
            "items": [
                {"name": "Signed written agreement", "status": "confirmed", "often_missing": True},
                {"name": "Invoice", "status": "draft"},
                {"name": "Ledger or account statement", "status": "draft"},
                {"name": "Bank statement of the payee", "status": "confirmed"},
                {"name": "ITR or GST entries showing the transaction", "status": "confirmed"},
                {"name": "Emails or WhatsApp messages acknowledging the debt", "status": "confirmed"},
            ],
        },
        {
            "proves": ["presented_in_time", "dishonoured"],
            "lawyer_answer": "The original cheque or a copy, and the payee's deposit slip or bank "
                             "statement showing the date of presentation. Often missing: the "
                             "covering letter.",
            "items": [
                {"name": "The cheque (original or copy)", "status": "confirmed"},
                {"name": "Bank return memo stating the reason", "status": "draft"},
                {"name": "Payee's deposit slip or bank statement showing the date of presentation",
                 "status": "confirmed"},
                {"name": "Bank's covering letter", "status": "confirmed", "often_missing": True},
            ],
        },
        {
            "proves": ["notice_in_time"],
            "lawyer_answer": "a copy of the notice with the postal receipt, and the email or WhatsApp "
                             "copy if sent that way. Often missing: the postal receipt.",
            "items": [
                {"name": "Copy of the demand notice", "status": "confirmed"},
                {"name": "Postal receipt showing the date sent", "status": "confirmed",
                 "often_missing": True},
                {"name": "Email or WhatsApp copy of the notice, if sent that way", "status": "confirmed"},
            ],
        },
        {
            "proves": ["not_paid_in_15_days"],
            "lawyer_answer": "They signed an AD card, the \"refused\" or \"unclaimed\" endorsement, and "
                             "the tracking printout. Often missing: the AD card, which can take weeks "
                             "to return",
            "items": [
                {"name": "Signed acknowledgement due (AD) card", "status": "confirmed",
                 "often_missing": True},
                {"name": "Postal endorsement \"refused\" or \"unclaimed\"", "status": "confirmed"},
                {"name": "India Post tracking printout", "status": "confirmed"},
                {"name": "Reply from the drawer or their advocate", "status": "draft"},
            ],
        },
        {
            "proves": ["complaint_in_time"],
            "lawyer_answer": "The verification of affidavit, the authority letter (for a company) and "
                             "the list of documents.",
            "items": [
                {"name": "The complaint as filed, with the filing date", "status": "draft"},
                {"name": "Verification affidavit", "status": "confirmed"},
                {"name": "Authority letter (if the complainant is a company)", "status": "confirmed"},
                {"name": "List of documents", "status": "confirmed"},
            ],
        },
    ],
    # Not legal content: how the code recognises the same paper when a later
    # brief words its name differently, so a decision on it is not asked twice.
    # First match wins; a name that matches nothing is compared as written.
    "paper_sorts": [
        {"id": "presentation_proof", "pattern": r"deposit slip|date of presentation"},
        {"id": "debt_accounts", "pattern": r"\bledgers?\b|books? of account|account books?|\bdiary\b"
                                           r"|bank (account )?statements?"},
        {"id": "returned_cover", "pattern": r"\b(envelopes?|covers?)\b"},
        {"id": "postal_receipt", "pattern": r"\b(postal|booking|speed post|registered post)( booking)? receipts?\b"},
        {"id": "return_memo", "pattern": r"\b(return|dishonou?r) memo\b", "reference": r"\b\d{1,2}[./-]\d{1,2}[./-]\d{4}\b"},
        {"id": "cheque", "pattern": r"^((the|original|physical|scanned|copy|of)\s+)*cheque\b(?!.*\bmemo\b)",
         "reference": r"\b\d{6}\b"},
    ],
    # ----------------------------------------------------------------- B3
    # Every deadline shows the date counted from and the computed date, and is
    # flag-only in the brief (D1 row 1). ``when_unknown`` is what the advocate
    # does when the start date is not in the file.
    "deadlines": [
        {
            "id": "validity",
            "order": 1,
            "rule": "Present the cheque within its validity period",
            "period": {"months": 3},
            "counts_from": "The date written on the cheque.",
            "lawyer_answer": "Date on the cheque. If the memo shows presentation was after 3 months, "
                             "flag it.",
            "when_unknown": "Flag: the date on the cheque could not be read.",
            "flags": ["The return memo shows presentation more than 3 months after the cheque date."],
            "anchor": "cheque_date",
            "check_against": "presentation_date",
            "check_fallback": "memo_date",
            "element": "presented_in_time",
            "status": "confirmed",
        },
        {
            "id": "notice_30_days",
            "order": 2,
            "rule": "Send the demand notice within 30 days",
            "period": {"days": 30},
            "counts_from": "The date the payee received the return memo or information of the "
                           "dishonour from the bank.",
            "lawyer_answer": "Date the payee received the return memo or information. If unknown, use "
                             "the memo date and flag it as uncertain.",
            "when_unknown": "Use the date on the return memo and flag the start date as uncertain.",
            "flags": ["The notice was sent after the 30-day window computed here."],
            "anchor": "memo_receipt_date",
            "fallback_anchor": "memo_date",
            "check_against": "notice_sent_date",
            "element": "notice_in_time",
            "status": "confirmed",
        },
        {
            "id": "payment_15_days",
            "order": 3,
            "rule": "The drawer has 15 days to pay after receiving the notice",
            "period": {"days": 15},
            "counts_from": "The date the drawer received the notice.",
            "lawyer_answer": "Date of receipt of the notice. Refusal as a service. If the AD card is "
                             "missing, use the tracking delivery date. If there is nothing, flag it.",
            "when_unknown": "Flag: no proof of when the notice was received.",
            "service_rules": [
                "Refusal to accept the notice counts as service.",
                "If the AD card is missing, use the delivery date from the tracking record.",
            ],
            "flags": [],
            "anchor": "notice_receipt_date",
            "element": "not_paid_in_15_days",
            "status": "confirmed",
        },
        {
            "id": "complaint_1_month",
            "order": 4,
            "rule": "File the complaint within 1 month",
            "period": {"months": 1},
            "counts_from": "The day after the 15-day period ends (the cause of action; the first day "
                           "is excluded).",
            "lawyer_answer": "The day after the 15 days end (first day excluded). Always show both the "
                             "date counted from and the computed date.",
            "when_unknown": "Flag: the end of the 15-day period could not be fixed.",
            "flags": ["The complaint date is after the computed window (condonation may be sought)."],
            "derived_from": {"deadline": "payment_15_days", "offset_days": 1},
            "check_against": "complaint_filed_date",
            "court_filing": True,
            "element": "complaint_in_time",
            "status": "confirmed",
        },
    ],
    # ----------------------------------------------------------------- B4
    "defences": [
        {"id": "security_cheque", "text": "The cheque was given as security, not for a debt",
         "frequency": "common", "status": "confirmed"},
        {"id": "no_debt", "text": "No legally enforceable debt existed",
         "frequency": "common", "status": "confirmed"},
        {"id": "notice_not_served", "text": "The notice was never served, or went to the wrong address",
         "frequency": "common", "status": "confirmed"},
        {"id": "time_barred", "text": "The debt was time-barred",
         "frequency": "occasional", "status": "confirmed"},
        {"id": "blank_cheque_misused", "text": "A blank signed cheque was misused",
         "frequency": "common", "status": "confirmed"},
        {"id": "altered_after_signing", "text": "The cheque was altered after signing",
         "frequency": "rare", "status": "confirmed"},
        {"id": "amount_exceeds_debt", "text": "The amount claimed exceeds the debt",
         "frequency": "occasional", "status": "confirmed"},
        # The advocate's "Other" row, rated occasional as a group.
        {"id": "not_signed_by_drawer", "text": "The cheque was not signed by the drawer",
         "frequency": "occasional", "group": "other", "status": "confirmed"},
        {"id": "stop_payment_or_account_closed",
         "text": "Stop-payment instruction or account closed before presentation",
         "frequency": "occasional", "group": "other", "status": "confirmed"},
        {"id": "company_director_liability",
         "text": "Company or director liability issues (Section 141)",
         "frequency": "occasional", "group": "other", "status": "confirmed"},
        {"id": "notice_defects", "text": "Defects in the notice",
         "frequency": "occasional", "group": "other", "status": "confirmed"},
    ],
    # ----------------------------------------------------------------- B5
    # ``stage_hint`` maps to config/case_types.STAGES where one fits.
    "stages": [
        {"id": "bounced_no_notice", "order": 1, "name": "Cheque bounced, no notice yet",
         "stage_hint": "pre_litigation",
         "lawyer_answer": "Gather the cheque and memo, verify the drawer's address, send notice (RPAD "
                          "plus email) within 30 days.",
         "next_actions": ["Gather the cheque and the return memo", "Verify the drawer's address",
                          "Send the demand notice by RPAD and email within 30 days"],
         "status": "confirmed"},
        {"id": "notice_sent", "order": 2, "name": "Notice sent", "stage_hint": "notice_sent",
         "lawyer_answer": "Get proof of service, diarise the 15 days, track delivery.",
         "next_actions": ["Get proof of service", "Diarise the 15 days", "Track delivery"],
         "status": "confirmed"},
        {"id": "notice_served", "order": 3, "name": "Notice served, within the 15 days",
         "stage_hint": "notice_sent",
         "lawyer_answer": "Wait out the period, prepare the complaint and affidavit.",
         "next_actions": ["Wait out the 15-day period", "Prepare the complaint and the affidavit"],
         "status": "confirmed"},
        {"id": "window_open", "order": 4, "name": "15 days over, complaint not yet filed",
         "stage_hint": "pre_litigation",
         "lawyer_answer": "File within 1 month. Check jurisdiction. If late, prepare a condonation "
                          "application.",
         "next_actions": ["File within 1 month", "Check jurisdiction",
                          "If late, prepare a condonation application"],
         "status": "confirmed"},
        {"id": "complaint_filed", "order": 5, "name": "Complaint filed", "stage_hint": "filed",
         "lawyer_answer": "Verify the complaint, follow up on summons, consider an interim "
                          "compensation application (Section 143A).",
         "next_actions": ["Verify the complaint", "Follow up on summons",
                          "Consider an interim compensation application (Section 143A)"],
         "status": "confirmed"},
        {"id": "summons_issued", "order": 6, "name": "Summons issued", "stage_hint": "pleadings",
         "lawyer_answer": "Track service, watch for the accused's appearance and bail.",
         "next_actions": ["Track service of the summons", "Watch for the accused's appearance and bail"],
         "status": "confirmed"},
        {"id": "evidence", "order": 7, "name": "Evidence", "stage_hint": "evidence",
         "lawyer_answer": "Evidence affidavit (Section 145), exhibit the documents, prepare for "
                          "cross-examination.",
         "next_actions": ["File the evidence affidavit (Section 145)", "Exhibit the documents",
                          "Prepare for cross-examination"],
         "status": "confirmed"},
    ],
}
