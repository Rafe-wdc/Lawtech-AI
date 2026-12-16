"""Lists and wording for lawyers who ask to be listed (core/lawyer_routes.py).

The consent texts are our draft: an advocate must confirm them before real
users see them. Change a text and raise its version, so each saved consent
still says what the person agreed to.
"""
from __future__ import annotations

from config.case_types import CLIENT_CASE_TYPES

# What a lawyer can practise: the user's dropdown without "not sure".
PRACTICE_AREAS: list[tuple[str, str]] = [(v, label) for v, label in CLIENT_CASE_TYPES if v != "other"]

BAR_COUNCILS: list[tuple[str, str]] = [
    ("andhra_pradesh", "Andhra Pradesh"),
    ("assam_ne", "Assam, Nagaland, Mizoram, Arunachal Pradesh and Sikkim"),
    ("bihar", "Bihar"),
    ("chhattisgarh", "Chhattisgarh"),
    ("delhi", "Delhi"),
    ("gujarat", "Gujarat"),
    ("himachal_pradesh", "Himachal Pradesh"),
    ("jammu_kashmir_ladakh", "Jammu & Kashmir and Ladakh"),
    ("jharkhand", "Jharkhand"),
    ("karnataka", "Karnataka"),
    ("kerala", "Kerala"),
    ("madhya_pradesh", "Madhya Pradesh"),
    ("maharashtra_goa", "Maharashtra and Goa"),
    ("manipur", "Manipur"),
    ("meghalaya", "Meghalaya"),
    ("odisha", "Odisha"),
    ("punjab_haryana", "Punjab and Haryana"),
    ("rajasthan", "Rajasthan"),
    ("tamil_nadu_puducherry", "Tamil Nadu and Puducherry"),
    ("telangana", "Telangana"),
    ("tripura", "Tripura"),
    ("uttar_pradesh", "Uttar Pradesh"),
    ("uttarakhand", "Uttarakhand"),
    ("west_bengal", "West Bengal"),
]

LANGUAGES: list[tuple[str, str]] = [
    ("en", "English"), ("hi", "Hindi"), ("mr", "Marathi"), ("gu", "Gujarati"), ("bn", "Bengali"),
    ("ta", "Tamil"), ("te", "Telugu"), ("kn", "Kannada"), ("ml", "Malayalam"), ("pa", "Punjabi"),
    ("or", "Odia"), ("as", "Assamese"), ("ur", "Urdu"), ("kok", "Konkani"),
]

# Shown to users only with LAWYER_SHOW_CASES=1 (core/lawyer_directory.py).
TOP_CASES_MAX = 5
TOP_CASES_HINT = ("Up to 5 cases you have argued, as in the court's record. Use initials if the case is about "
                  "a child, a sexual offence or a family dispute. Do not write whether you won.")

LISTING_CONSENT_VERSION = "draft-1"
LISTING_CONSENT = ("I agree to be listed on Lawttorney. My name, phone number, email, photo (if I add one), city, "
                   "case types, languages, State Bar Council, year of enrolment and the cases I list may be shown "
                   "to signed-in users who ask for a lawyer.")

# Shown right after someone says they are a lawyer.
LISTING_CARD = {
    "question": "Do you want to be listed, so people who need a lawyer can find you?",
    "options": [
        {"value": "yes", "label": "Yes, list me"},
        {"value": "no", "label": "No, thanks"},
    ],
}

# The email code. The SMS wording is the one registered with the telecom
# operators (SMARTPING_OTP_TEMPLATE): it must be sent exactly as registered.
CODE_MINUTES = 5
CODE_EMAIL_SENDER = "Lawttorney"
CODE_EMAIL_SUBJECT = "Your Lawttorney verification code"
CODE_EMAIL_TEXT = ("Your Lawttorney verification code is {otp}. It is valid for {minutes} minutes. "
                   "Do not share it with anyone.")
CODE_EMAIL_IGNORE = "If you did not ask for this code, you can ignore this email."
CODE_SMS_TEMPLATE = ("Your Lawttorney verification code is {otp}. It is valid for 5 minutes. "
                     "Do not share it with anyone. - Lawttorney")


def options(pairs: list[tuple[str, str]]) -> list[dict]:
    return [{"value": v, "label": label} for v, label in pairs]
