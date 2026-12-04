"""Prompts for the judge persona feature."""

LABEL_PROMPT = """You are reading one Indian court judgment or order to record, for statistics, \
how it ended. Read only what the text says; never guess from outside knowledge.

Court: {court}
Date: {date}
Case: {title} ({case_no})

Definitions
- The FILER is the party who brought THIS proceeding before THIS court: the appellant, \
petitioner or applicant here. In a Supreme Court appeal, the filer is whoever appealed \
against the High Court, even if they were the respondent below. "Leave granted" is not a result; \
look for what happened to the appeal.
- outcome, from the filer's point of view:
  allowed: the filer got what they asked (appeal allowed, conviction set aside, bail granted, \
writ issued, petition allowed, FIR quashed).
  partly_allowed: some of it (sentence reduced but conviction upheld, compensation raised \
but less than claimed).
  dismissed: refused (appeal dismissed, bail rejected, SLP dismissed, petition dismissed).
  remanded: the order below is set aside and the matter is sent back to be decided again.
  disposed_with_directions: closed with directions (e.g. "decide the representation within 8 \
weeks") without plainly allowing or dismissing.
  withdrawn / infructuous_or_abated: as the words say.
  settled: the result rests on a settlement or compromise between the parties, even if the \
court then formally allows, quashes or disposes of the case on that basis (e.g. a cheque bounce \
complaint quashed because the money was paid and the parties settled).
  mixed: the judgment decides several connected matters and they did not all end the same way \
(e.g. the State's appeals dismissed and the purchasers' appeals allowed). Read the whole \
operative part, not only the first appeal it mentions.
  not_final: nothing was decided yet (notice issued, adjourned, interim order only, listed later).
  unclear: the text does not show the result (cut off, unreadable).
- winner: "filer" if allowed; "other_side" if dismissed; "partly" if each side got part; \
"neither" if withdrawn, infructuous, settled or not final; "unclear" if you can't tell. \
For remanded or disposed_with_directions, say who the order mainly helps.
- operative_quote: copy the exact words of the text that state the result, usually near the end \
("The appeal is accordingly dismissed.", "The petitioner is enlarged on bail ..."). Copy, don't \
paraphrase. If the result is only in a heading or not stated, copy the closest sentence.
- deciding_factors: the facts or reasons the court actually relied on for the result, each \
marked with the side it helped. Not the parties' arguments the court rejected.
- custody_months and prior_cases: only for bail and suspension of sentence; null when the text \
doesn't say.
- judgment_date_in_text: the date this judgment or order was delivered, from the text itself \
("Dated this the 23rd day of June, 2022", "New Delhi; May 05, 2016"), not the date given above.
- confidence: low if the text is garbled, cut off, or the result is ambiguous.
Write summary and factors in English even if the judgment is in another language.

Judgment text:
<<<
{text}
>>>"""
