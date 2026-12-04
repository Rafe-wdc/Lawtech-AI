"""Hinglish is never detected as Punjabi, and a long English prompt stays English.

Lawyer test report, 2026-11-25: "the tool sometimes responds in Punjabi or
another unintended language, even when the user has not requested it."

Cause: the Punjabi marker list held the ordinary Hindi words "ki", "karo",
"hai" and "nahi", so "notice ki reply draft karo, client ne payment nahi
kiya, cheque bounce case hai" scored as Punjabi and the strict Punjabi
directive forced a Gurmukhi answer. Two marker hits anywhere in the text
were also enough, so a 100-word English drafting instruction ending "client
ne kaha hai ki sale deed nahi hogi" was answered in Punjabi too.

The fix keeps only Punjabi words in the Punjabi list and requires the hits
to be at least 10 % of the distinct words.

2026-12-04, product decision (user): Hinglish with no language named is
answered in Hindi. The everyday Hindi function words (hai, ki, ke, ko, nahi,
...) now sit in the Hindi list, so every Hinglish prompt goes to Hindi —
before, the answer language depended on which words the user happened to
type. An English sentence that only quotes a few Hinglish words stays
English, and Romanized Punjabi / Marathi keep their own language.
"""

from __future__ import annotations

from core.language import _detect_romanized, detect_language

# Detected as Punjabi before 2026-11-25; Hindi since 2026-12-04.
HINGLISH_SENT_TO_PUNJABI = [
    "Draft a bail application for my client, FIR 420 IPC, accused ki age 25 hai, "
    "wo innocent hai, police ne galat case kiya",
    "Notice ki reply draft karo, client ne payment nahi kiya, cheque bounce case hai",
    "Legal notice draft karo tenant ko, rent nahi de raha hai 6 months se",
]

# Detected as Hindi throughout.
HINGLISH_DETECTED_AS_HINDI = [
    "What is the procedure for anticipatory bail? Client ko police bula rahi hai, "
    "kya karna chahiye",
    "Section 302 IPC aur BNS mein kya badlav hai",
    "mujhe kya karna chahiye bail ke liye",
]

# Answered in English until 2026-12-04, Hindi since (product decision).
HINGLISH_SHORT_QUESTIONS = [
    "anticipatory bail kaise milti hai?",
    "IPC 420 ka punishment kya hai?",
]

PUNJABI = [
    "Tusi mainu dasso ki karna chahida hai, bank ne notice bhejeya hai, tenu pata hai "
    "kithe jana hai",
    "Mainu bail application di loda hai, saanu kiwe file karni chahidi hai",
]

LONG_ENGLISH_WITH_A_HINDI_TAIL = (
    "Please draft a detailed written statement on behalf of the defendant in a suit "
    "for specific performance of an agreement to sell dated 10 March 2024 for a flat "
    "in Pune. The plaintiff paid an advance of Rs 10 lakh and alleges the defendant "
    "refused to execute the sale deed. The defendant says the plaintiff failed to pay "
    "the balance within the agreed 90 days and the agreement stood cancelled after a "
    "notice. Include preliminary objections on limitation and readiness and "
    "willingness, a para-wise reply, and a prayer. Client ne kaha hai ki sale deed "
    "nahi hogi."
)


def test_hinglish_is_never_punjabi():
    for q in HINGLISH_SENT_TO_PUNJABI:
        assert _detect_romanized(q) != "pa", q
        assert detect_language(q) == "hi", q


def test_hinglish_already_detected_as_hindi_is_unchanged():
    for q in HINGLISH_DETECTED_AS_HINDI:
        assert detect_language(q) == "hi", q


def test_short_hinglish_questions_are_hindi():
    for q in HINGLISH_SHORT_QUESTIONS:
        assert detect_language(q) == "hi", q


# The prompts from the 2026-12-03 live test: before, some came back in English
# and the first one in Punjabi on main.
HINGLISH_LIVE_2026_12_03 = [
    "notice ki reply draft karo jisme likha ho ki humne paisa nahi liya hai aur ye allegation galat hai",
    "mujhe cheque bounce ke case me accused ke liye bail application ka draft banake do, "
    "saath me ye bhi batao ki kya kya documents lagenge",
    "makan malik ko notice bhejna hai ki security deposit wapas karo, draft bana do",
    "talak ke liye petition draft kar do, pati 3 saal se alag reh raha hai",
    "ab notice ka reply bhi draft karo, humne paisa nahi liya hai",
]

ROMANIZED_MARATHI = [
    "majhya bhadekarula ghar khali karnyachi notice tayar kara, to 6 mahine bhade det nahi aahe",
    "property partition kasa karayche te sanga, majhya vadilanchi jameen aahe",
]


def test_live_hinglish_prompts_are_hindi():
    for q in HINGLISH_LIVE_2026_12_03:
        assert detect_language(q) == "hi", q


def test_romanized_marathi_is_not_hindi():
    for q in ROMANIZED_MARATHI:
        assert detect_language(q) == "mr", q


def test_english_instruction_quoting_hinglish_stays_english():
    # English grammar words outnumber the Hindi words -> English. (Half-and-
    # half prompts are decided by the same count; with more Hindi words than
    # English grammar words they are Hinglish and answered in Hindi.)
    q = ("Draft a reply to a legal notice under Section 138 of the NI Act on "
         "behalf of the accused. The client says he never took the loan; in "
         "his words, paisa nahi liya.")
    assert detect_language(q) == "en", q


def test_punjabi_markers_still_detect_punjabi():
    for q in PUNJABI:
        assert detect_language(q) == "pa", q


def test_long_english_prompt_with_a_few_hindi_words_stays_english():
    assert _detect_romanized(LONG_ENGLISH_WITH_A_HINDI_TAIL) is None
    assert detect_language(LONG_ENGLISH_WITH_A_HINDI_TAIL) == "en"


def test_plain_english_is_untouched():
    for q in (
        "Section 138 of the NI Act notice format",
        "What is the limitation period for filing a securitisation application "
        "before the DRT?",
    ):
        assert _detect_romanized(q) is None, q
        assert detect_language(q) == "en", q
