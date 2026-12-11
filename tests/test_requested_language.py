"""A response language the user names must be followed, with no model call.

Live 2026-12-03: the LLM intent extractor (10 s timeout) timed out on 21 of 33
dev drafts; each time a named language was lost — "Draft a legal notice in
Marathi / Punjabi / Tamil" came back in English, "notice ki reply Hindi mein
draft karo" in English (dev) or Punjabi (main).
"""
from __future__ import annotations

import pytest

from core.language import requested_language


@pytest.mark.parametrize("text, lang", [
    # English prompt naming the language
    ("Draft a legal notice in Marathi for recovery of a Rs 2 lakh hand loan.", "mr"),
    ("Draft a legal notice in Punjabi to a tenant for three months of unpaid rent.", "pa"),
    ("Draft a legal notice in Tamil for return of a security deposit of Rs 50,000.", "ta"),
    ("Please prepare a residential rent agreement in Hindi for a flat in Lucknow.", "hi"),
    ("Explain Section 138 NI Act in simple Hindi", "hi"),
    ("Write the reply into Gujarati", "gu"),
    ("Translate this agreement to Bengali", "bn"),
    ("Translate the judgment from Marathi to English", "en"),
    ("Answer only in Telugu", "te"),
    ("draft bail application in Odia language", "or"),
    ("Draft it in Kannada", "kn"),
    ("Prepare a notice in Malayalam", "ml"),
    ("Reply in Urdu please", "ur"),
    # Hinglish / Romanized postpositions
    ("notice ki reply Hindi mein draft karo jisme likha ho ki humne paisa nahi liya hai", "hi"),
    ("cheque bounce case me accused ke liye bail application hindi me banao", "hi"),
    ("isko English mein kar do", "en"),
    ("Marathi madhe notice tayar kara", "mr"),
    ("hi notice marathit tayar kara", "mr"),
    ("Tamil la reply ezhudhunga", "ta"),
    ("Telugu lo draft cheyandi", "te"),
    ("Punjabi vich notice bana do", "pa"),
    ("sirf Hindi me jawab do", "hi"),
    ("Hindi bhasha mein samjhao", "hi"),
    ("This is a plaint in Bengali, make the draft in bengali", "bn"),
    ("the said suit is not tenable and should be summarily dismissed.in marathi language", "mr"),
    ("send it in short in marathi", "mr"),
    # Native script naming the language
    ("इस नोटिस का जवाब अंग्रेज़ी में ड्राफ्ट करें, हमने कोई पैसा नहीं लिया है।", "en"),
    ("इस नोटिस का जवाब अंग्रेजी में ड्राफ्ट करें", "en"),
    ("कृपया यह याचिका हिंदी में तैयार करें", "hi"),
    ("ही नोटीस मराठीत तयार करा", "mr"),
    ("ही नोटीस इंग्रजीत तयार करा", "en"),
    ("ਇਹ ਨੋਟਿਸ ਅੰਗਰੇਜ਼ੀ ਵਿੱਚ ਤਿਆਰ ਕਰੋ", "en"),
    ("ਇਹ ਨੋਟਿਸ ਹਿੰਦੀ ਵਿੱਚ ਤਿਆਰ ਕਰੋ", "hi"),
    ("இந்த அறிவிப்பை ஆங்கிலத்தில் தயாரிக்கவும்", "en"),
    ("ఈ నోటీసును ఇంగ్లీష్‌లో తయారు చేయండి", "en"),
    ("ಈ ನೋಟಿಸ್ ಅನ್ನು ಇಂಗ್ಲಿಷ್‌ನಲ್ಲಿ ಸಿದ್ಧಪಡಿಸಿ", "en"),
    ("ഈ നോട്ടീസ് ഇംഗ്ലീഷിൽ തയ്യാറാക്കുക", "en"),
    ("આ નોટિસ અંગ્રેજીમાં તૈયાર કરો", "en"),
    ("এই নোটিশটি ইংরেজিতে তৈরি করুন", "en"),
    ("یہ نوٹس انگریزی میں تیار کریں", "en"),
    ("ଏହି ନୋଟିସ ଇଂରାଜୀରେ ପ୍ରସ୍ତୁତ କରନ୍ତୁ", "en"),
])
def test_named_language_is_read(text, lang):
    assert requested_language(text) == lang


@pytest.mark.parametrize("text", [
    # No language named at all
    "notice ki reply draft karo jisme likha ho ki humne paisa nahi liya hai aur ye allegation galat hai",
    "mujhe cheque bounce ke case me accused ke liye bail application ka draft banake do",
    "Draft a reply to a legal notice under Section 138 of the NI Act.",
    "चेक बाउंस के मामले में आरोपी की ओर से कानूनी नोटिस का जवाब ड्राफ्ट करें",
    "भाडेकरूला घर रिकामे करण्याची नोटीस तयार करा.",
    "காசோலை திரும்பிய வழக்கில் பதில் தயாரிக்கவும்.",
    # A language mentioned, but not as the answer language
    "What is the limitation period for a rent suit in Tamil Nadu?",
    "Is this doctrine recognised in English law?",
    "The notice I received is in Marathi, what should I do?",
    "The agreement was written in Gujarati. Explain clause 4.",
    "Translate this Marathi judgment",                     # target not named
    "Draft a reply to the Marathi notice",
    "Hindi Sahitya Sammelan v. State, what was held?",
    "Punjab and Haryana High Court judgments on Section 138",
    # Seen in real prompts: a department name, pasted text, a description
    "Principal Secretary, Department of Industries, Mining and Marathi Language, Mantralaya",
    "**Urdu translation of the previous request for detail**",
    "This is a plaint in Bengali, please make a draft of written statement",
    # Two different languages requested -> ambiguous, leave to other signals
    "Draft the reply in English to the notice in Marathi",
    "",
])
def test_no_or_ambiguous_request_returns_none(text):
    assert requested_language(text) is None


def test_resolver_uses_named_language_when_intent_timed_out():
    from agents.orchestrator import _resolve_user_language
    from config.intent import default_intent

    state = {"user_language": "en", "user_language_source": "detected",
             "original_query": "Draft a legal notice in Marathi for a Rs 2 lakh loan.",
             "user_intent": default_intent()}
    assert _resolve_user_language(state) == "mr"


def test_resolver_named_language_beats_client_preference():
    from agents.orchestrator import _resolve_user_language
    from config.intent import default_intent

    state = {"user_language": "hi", "user_language_source": "client",
             "original_query": "Draft this reply in English",
             "user_intent": default_intent()}
    assert _resolve_user_language(state) == "en"


def test_resolver_explicit_intent_still_wins():
    from agents.orchestrator import _resolve_user_language
    from config.intent import UserIntent

    intent = UserIntent(confidence=0.9, language="en", language_explicit=True)
    state = {"user_language": "hi", "user_language_source": "detected",
             "original_query": "Draft the reply in English to the notice in Marathi",
             "user_intent": intent}
    assert _resolve_user_language(state) == "en"


def test_resolver_without_named_language_unchanged():
    from agents.orchestrator import _resolve_user_language
    from config.intent import default_intent

    state = {"user_language": "hi", "user_language_source": "detected",
             "original_query": "notice ki reply draft karo, humne paisa nahi liya hai",
             "user_intent": default_intent()}
    assert _resolve_user_language(state) == "hi"
