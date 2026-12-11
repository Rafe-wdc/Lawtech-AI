"""Agent #8 — Supreme Court of India Judgment Agent

Searches 44,000+ SC judgments using a ReAct agent with 7 specialized tools.
Unlike other domain agents that use deterministic pipelines, this agent
uses multi-step tool calling (2-4 searches + case detail reads) via
create_react_agent from langgraph.prebuilt.

Handles: "SC cases on right to privacy", "Find Supreme Court judgment by
Justice Chandrachud", "Kesavananda Bharati case details", etc.

Uses: GPT-4o (ReAct reasoning + tool calling)
Data Source: Elasticsearch "supreme_court_judgement" index
"""

from __future__ import annotations

import asyncio
import os
import re

from langchain_core.messages import SystemMessage
from langgraph.prebuilt import create_react_agent

from core.state import LegalAgentState, AgentResult, SourceMetadata
from core.clients import get_gemini_flash_full
from core.language import localize_prompt
from core.logger import get_logger, log_time, short_err
from core.progress import progress
from config.prompts import SCI_JUDGMENT_SYSTEM_PROMPT
from tools.shared import AGENT_TOOLS, search_by_topic

# The ReAct loop's wall. Prod 2026-10-21..27: 1,072 runs, 99 over 60 s, 28
# hit it. A run that hits it used to return content="" with an error, which
# synthesis dropped with a log line — the answer then presented the other
# agents' High Court cases as the whole result and told a lawyer that no
# Supreme Court judgments existed for a window where the index held 54.
# Now the searches completed before the wall are returned (see
# `_salvage_after_timeout`). Overridable so a probe can force a short run.
SCI_REACT_TIMEOUT_S = float(os.getenv("SCI_REACT_TIMEOUT_S") or 90)

log = get_logger("SCI_Judgment")


# --- case-name lookup gate ----------------------------------------------
# Cost audit 2026-10-08: a case-name lookup ("Laxman B. Kamble vs MHADA")
# whose parties are not in the Supreme Court index still ran the full ReAct
# research loop, 10 to 14 calls and $0.10 to $0.28, and produced surname
# matches. One AND-match on the `parties` field decides it for free.
_CASE_NAME_RE = re.compile(
    r"(?P<pre>(?:[^\s]+\s+){0,5}?[^\s]+)\s+(?:vs?\.?|versus|v\.)\s+(?P<post>[^\s]+(?:\s+[^\s]+){0,5})",
    re.IGNORECASE,
)
# Words that end the petitioner on the left ("Supreme Court judgment in X vs Y")
# and the respondent on the right ("X vs Y 2021 Supreme Court judgment on bail").
# Request words ("Give me the PDF of X vs Y", "judgment copy of X vs Y", "full
# text of X vs Y", "download X vs Y") end the petitioner too. Before
# 2026-11-17 they were read as part of the name: prod answered "No matching
# Supreme Court case found" for "Give me the PDF of State of Maharashtra v.
# Sitaram Popat Vetal", a judgment the index holds, because the gate searched
# `parties` for "pdf maharashtra sitaram" and the State was no longer the first
# word (so the gate keyed on "PDF of State" instead of the private party).
_REQUEST_WORDS = frozenset((
    "pdf", "pdfs", "copy", "copies", "text", "full", "download", "downloadable", "link", "links",
    "share", "send", "provide", "get", "fetch", "need", "want", "require", "required", "attach",
    "open", "view", "read", "summary", "summarise", "summarize", "summarised", "summarized", "brief",
    "details", "detail", "facts", "ratio", "held", "holding", "explain", "certified", "file",
    "document", "documents", "available", "is", "was", "are", "kindly",
))
# Question words end the petitioner too: on 2026-12-08 prod answered "No
# Supreme Court judgment titled 'Which bench decided Himanshu Chordia vs State
# of Rajasthan' was found" for a judgment the index holds (2026 INSC 778).
_QUESTION_WORDS = frozenset((
    "which", "who", "whom", "whose", "what", "when", "where", "why", "how", "whether", "did", "does",
    "do", "bench", "benches", "decided", "decide", "heard", "authored", "wrote", "written", "delivered",
    "pronounced", "hold", "holds",
))
_STOP_BEFORE = frozenset((
    "in", "judgment", "judgement", "case", "the", "court", "courts", "supreme", "high", "on",
    "regarding", "ruling", "decision", "by", "matter", "law", "laws", "citation", "cite", "find",
    "search", "about", "please", "me", "give", "show", "order", "for", "latest", "landmark", "a",
)) | _REQUEST_WORDS | _QUESTION_WORDS
_STOP_AFTER = frozenset((
    "supreme", "court", "courts", "judgment", "judgement", "on", "regarding", "about", "case", "appeal",
    "under", "section", "sections", "with", "for", "ruling", "decision", "order", "law", "laws",
    "arrest", "guidelines", "principles", "citation", "pdf", "link", "summary", "summarise", "summarize",
    # "State (NCT of Delhi) v. Ahmed Jaan Criminal Appeal No. 1262 of 2008"
    "criminal", "petition", "writ", "slp", "no", "nos", "dated", "decided",
)) | _REQUEST_WORDS
_PARTY_STOP = frozenset((
    "and", "ors", "anr", "others", "another", "the", "of", "vs", "v", "versus", "shri", "smt",
    "mr", "mrs", "ms", "dr", "m/s", "ltd", "pvt", "co", "sh", "state", "union", "india", "govt",
    "government", "through", "thr", "its", "etc", "anor", "sri", "kum", "ku",
    "judgment", "judgement", "case", "court", "supreme", "high", "ruling", "order", "decision",
    "justice", "honble", "hon", "ble", "mr", "late",
    # Generic words the index abbreviates or drops ("NEW INDIA ASSURANCE CO.
    # LTD." for "New India Assurance Company Limited", "SMT." for "Shrimati",
    # "M/S." for "Messrs", "CORPN." / "COMMNR." / "INSTT." / "W/O"). Every
    # petitioner token must match, so one of these hid 22% of the Supreme
    # Court titles written in full (3,000-title check, 2026-11-17).
    "limited", "private", "company", "corporation", "corpn", "corp", "messrs", "messers", "shrimati",
    "srimati", "kumari", "commissioner", "commr", "commnr", "institute", "instt", "industries", "inds",
    "association", "assn", "asocn", "society", "department", "dept", "deptt", "secretary", "secy",
    "director", "manager", "officer", "chairman", "registrar", "general", "chief", "executive",
    "engineer", "superintendent", "authority", "board", "council", "municipal", "municipality",
    "insurance", "brothers", "bros", "mfg", "manufacturing", "llp", "inc", "deceased", "dead", "lrs",
    "legal", "representatives", "representative", "heirs", "wife", "son", "sons", "daughter",
    "husband", "widow", "alias", "minor", "guardian", "their", "his", "her", "cetera",
    "etcetera", "etcetra", "cetara", "parties", "other", "any", "anonther", "huf", "sau", "mst", "master",
    "mis", "managing", "lieutenant", "governor", "assistant", "attorney", "power", "holder",
))
# "(Deceased) through LRs.", "(D) by LRs", and "and Others" / "& Ors." / "etc."
# right before "v." are not names; removed before the name is read so the
# six-word window holds the party itself ("Sri Marthanda Varma (Deceased)
# through LRS. and Others v. State of Kerala" read as "Varma (Deceased)
# through LRS. and Others").
_DECEASED_RE = re.compile(
    r"\s*\(\s*(?:d|dead|deceased)\s*\)(?:\s*(?:by|thr\.?|through)\s+(?:his\s+|her\s+|their\s+|its\s+)?"
    r"(?:l\.?\s*rs?\.?|legal\s+(?:heirs|representatives?))\.?)?", re.IGNORECASE)
_LRS_RE = re.compile(
    r"\s+(?:by|thr\.?|through)\s+(?:his\s+|her\s+|their\s+|its\s+)?(?:l\.?\s*rs?\.?|legal\s+(?:heirs|representatives?))\.?(?=\s|$)",
    re.IGNORECASE)
_OTHERS_BEFORE_V_RE = re.compile(
    r"(?:\s*,?\s*(?:(?:and|&)\s+(?:others?|ors|anr|another|anothers|anonther|any\s+other|other\s+parties)\.?"
    r"|et\s*cet[ae]ra\.?|etcetr?a\.?|etc\.?))+(?=\s+(?:vs?\.?|versus)\s)",
    re.IGNORECASE)
# "Ravi alias Nehru", "Gyasuddin Khan @ Md. Gyasuddln Khan": the index often
# keeps only the first name, so the alias is dropped up to the separator.
_ALIAS_RE = re.compile(r"\s+(?:alias|@)\s+.*?(?=\s+(?:vs?\.?|versus)\s|$)", re.IGNORECASE)
# "Suresh Kumar Through General Power Of Attorney v.", "... Represented By
# Power Of Attorney Holder P.I Babu v."
_POA_RE = re.compile(
    r"\s+(?:through|thr\.?|represente?d\s+by|rep\.?\s+by)\s+(?:its\s+|his\s+|her\s+)?(?:general\s+)?"
    r"(?:power\s+of\s+attorney|p\.?\s*o\.?\s*a\.?|g\.?\s*p\.?\s*a\.?)(?:\s+holder)?.*?(?=\s+(?:vs?\.?|versus)\s)",
    re.IGNORECASE)
# "... v. Messrs Dinabandhu Sahu And Sons Civil Appeal No. 12 of 1970"
_PROCEEDING_TAIL_RE = re.compile(
    r"\s+(?:in\s+)?(?:civil|criminal|writ|special\s+leave|transfer)\s+(?:appeal|petition|misc\w*|case)\b.*$",
    re.IGNORECASE)


# Company suffixes are not matched (see _PARTY_STOP) and take up the six-word
# window: "Panipat Woollen And General Mills Company Limited v. UoI" lost
# "Panipat" and passed on any "WOOLLEN MILLS" v. Union of India.
_COMPANY_SUFFIX_RE = re.compile(
    r"\s+(?:(?:private|pvt\.?|\(p\))\s+)?(?:(?:company|co\.?)\s+)?(?:limited|ltd\.?)(?=[\s,.]|$)", re.IGNORECASE)


def _strip_party_furniture(query: str) -> str:
    q = _COMPANY_SUFFIX_RE.sub("", query or "")
    q = _DECEASED_RE.sub("", q)
    q = _LRS_RE.sub("", q)
    q = _POA_RE.sub("", q)
    q = _OTHERS_BEFORE_V_RE.sub("", q)
    q = _ALIAS_RE.sub("", q)
    # only a tail AFTER the "v." ("civil appeals in X v. Y" keeps the name)
    sep = re.search(r"\s(?:vs?\.?|versus)\s", q, re.IGNORECASE)
    if sep:
        q = q[:sep.end()] + _PROCEEDING_TAIL_RE.sub("", q[sep.end():])
    return re.sub(r"[ \t]{2,}", " ", q)
# Not party names: statute references and bare numbers.
_NOT_A_PARTY = re.compile(r"(?i)\b(?:section|sections|article|rule|act|ipc|crpc|bns|bnss|bsa|cpc|\d{1,4})\b")
_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")


# A High Court (on its administrative side) and its Registrar are public
# parties like the State: "Mandakini Diwan v. The High Court of Chhattisgarh"
# was read with a private respondent "The High" and failed the gate.
# "State Bank of Mysore", "State Transport Corporation" are bodies, not the
# State: read as the State, any "Krishnappa v. State of Karnataka" passed the
# gate for "State Bank of Mysore v. M.C. Krishnappa".
_NOT_THE_STATE = (r"(?!\s+(?:bank|transport|electricity|road|warehousing|trading|industrial|financial"
                  r"|co-?operative|seeds|farming|mineral|marketing|housing|handloom|textile|agro|sugar|tea)\b)")
# "UOI", "U.O.I.", "U O I"; "CBI", "C.B.I." - the index writes all of them, and
# a user typing "CBI" was not matched to a record stored as "C.B.I".
_GOVT_ACRONYMS = r"u\.?\s?o\.?\s?i|c\.?\s?b\.?\s?i"
_GOVT_PARTY_RE = re.compile(r"(?i)^\s*(?:the\s+)?(?:hon'?ble\s+)?(?:state\b" + _NOT_THE_STATE
                            + r"|union|govt|government|commissioner|collector|secretary|central bureau|"
                            + _GOVT_ACRONYMS + r"|high\s+court|registrar)\b")


def _significant_party_tokens(name: str) -> list[str]:
    toks = re.findall(r"[a-z]{3,}", (name or "").lower())
    return [t for t in toks if t not in _PARTY_STOP]


def _trim_before(words: list[str]) -> list[str]:
    """Keep the words after the last stop word ("Supreme Court judgment in X" -> X)."""
    out: list[str] = []
    for w in words:
        if w.lower().strip(".,:;") in _STOP_BEFORE:
            out = []
        else:
            out.append(w)
    while out and out[0].lower().strip(".,:;") in ("of", "the", "in", "for", "and"):
        out = out[1:]
    return out


def _trim_after(words: list[str]) -> list[str]:
    """Keep the words up to the first stop word or year ("Y 2021 Supreme Court" -> Y)."""
    out: list[str] = []
    for w in words:
        bare = w.strip(".,:;()")
        # "... v. The High Court of Chhattisgarh": "court" after "high" is
        # the party, not the "X vs Y Supreme Court judgment" tail.
        if bare.lower() == "court" and out and out[-1].strip(".,:;()'").lower() == "high":
            out.append(w)
            continue
        if bare.lower() in _STOP_AFTER:
            break
        if _YEAR_RE.fullmatch(bare):
            break
        out.append(w)
    return out


def _looks_like_a_name(part: str, has_capitals: bool) -> bool:
    if not part or _NOT_A_PARTY.search(part):
        return False
    if has_capitals and not any(w[:1].isupper() for w in part.split()):
        return False
    return True


def _case_name_lookup(query: str) -> tuple[str, str] | None:
    """Return (petitioner, respondent) when the query contains a case name.

    Works on a bare "X vs Y 2021" and on sentences such as "Supreme Court
    judgment in X vs Y on arrest guidelines" (advocate test 2026-10-09: the
    wrapped form bypassed the gate and ran 17 research calls on a case that
    does not exist). Lowercase topic phrases ("dowry death vs cruelty") and
    statute comparisons ("Section 420 vs Section 318 BNS") are not names and
    are left alone.
    """
    if not query or "\n" in query:
        return None
    query = _strip_party_furniture(query)
    m = _CASE_NAME_RE.search(query)
    if not m:
        return None
    pet = " ".join(_trim_before(m.group("pre").split())).strip(" .,:;?!")
    resp = " ".join(_trim_after(m.group("post").split())).strip(" .,:;?!")
    has_caps = any(ch.isupper() for ch in query)
    if not (_looks_like_a_name(pet, has_caps) and _looks_like_a_name(resp, has_caps)):
        return None
    if not has_caps and not _GOVT_PARTY_RE.match(resp) and not _GOVT_PARTY_RE.match(pet):
        # "dowry death vs cruelty" / "anticipatory bail vs regular bail": a
        # lowercase pair with no State / Union party is a topic, not a case.
        return None
    if len(pet.split()) > 6 or len(resp.split()) > 6:
        return None
    return pet, resp


# Small-letter words that sit inside names ("State of Rajasthan", "Abdul bin
# Hassan", "Ram s/o Shyam"). Any other small-letter word right before a
# capitalised one is where the user's own words end and the name begins.
_NAME_PARTICLES = frozenset((
    "of", "bin", "binti", "bint", "ibn", "s/o", "d/o", "w/o", "alias", "urf", "de", "da", "das", "del",
    "della", "di", "van", "von", "der", "al", "el", "la", "le", "and", "the", "for", "&",
    # "Ram Kumar through Shyam Lal", "Bank represented by Manager"
    "through", "thr", "by", "rep", "represented", "behalf", "at", "to", "on", "in", "re",
))


def _lead_in_readings(petitioner: str) -> list[str]:
    """Shorter readings of a petitioner that may still begin with the user's
    own words, for wordings no stop list foresaw ("Key points Himanshu
    Chordia"): each tail starting at a capitalised word that follows a
    small-letter word, longest first. Only where the capitals show the
    boundary: a reading with no small-letter word before a capital gives
    none, so a name the index lacks ("Zorawar Ramesh Kumar") is never cut
    down to a different party ("Ramesh Kumar")."""
    words = (petitioner or "").split()
    out: list[str] = []
    for i in range(1, len(words)):
        prev = words[i - 1].strip(".,:;()'\"")
        cur = words[i].lstrip("(\"'")
        if prev[:1].islower() and prev.lower() not in _NAME_PARTICLES and cur[:1].isupper():
            out.append(" ".join(words[i:]))
    return out


# A neutral citation names exactly one judgment, and the judgment's own text
# opens with it ("2026 INSC 778\nCA ... of 2026"): 198 of 199 sampled
# judgments that carry one, 2026-12-08.
_INSC_RE = re.compile(r"\b((?:19|20)\d{2})\s*INSC\s*(\d{1,5})\b", re.IGNORECASE)


def _respondent_key(respondent: str) -> str | None:
    """At most ONE token from the respondent. Trailing topic words in a query
    ("State of Kerala basic structure", "CBI bail guidelines") are not part of
    the name; the index spells government parties many ways ("GOVT.OF U.P.",
    "STATE (NCT OF DELHI)", "CENTRAL BUREAU OF INVESTIGATION"). A government
    party contributes the state name after "of" when it is a real word, else
    nothing; a private party contributes its first significant token."""
    words = [w.strip(".,:;()").lower() for w in (respondent or "").split()]
    if _GOVT_PARTY_RE.match(respondent or ""):
        if "of" in words:
            for w in words[words.index("of") + 1:]:
                if len(w) >= 3 and w not in _PARTY_STOP and w not in ("nct",):
                    return w
                if len(w) >= 3:
                    break
        return None
    toks = _significant_party_tokens(respondent)
    return toks[0] if toks else None


def _other_party_is_government(parties: str, pet_tokens: list[str]) -> bool | None:
    """In an index `parties` string "A VS B", find the side that is NOT the
    petitioner and say whether it is a government party. None when unclear."""
    sides = [x.strip() for x in re.split(r"\s+v(?:s?\.?|ersus)\s+", parties or "", maxsplit=1, flags=re.IGNORECASE)]
    if len(sides) != 2:
        return None
    def has_pet(side):
        low = side.lower()
        return all(t in low for t in pet_tokens)
    other = sides[1] if has_pet(sides[0]) and not has_pet(sides[1]) else sides[0] if has_pet(sides[1]) else None
    if other is None:
        return None
    return bool(_GOVT_PARTY_RE.match(other) or re.search(
        r"(?i)\b(?:govt|government|state\b" + _NOT_THE_STATE + r"|union of india|central bureau|nct|high court|registrar|"
        + _GOVT_ACRONYMS + r")\b",
        other))


def _other_side(parties: str, pet_tokens: list[str]) -> str | None:
    """The side of an index `parties` string "A VS B" that is not the petitioner."""
    sides = [x.strip() for x in re.split(r"\s+v(?:s?\.?|ersus)\s+", parties or "", maxsplit=1, flags=re.IGNORECASE)]
    if len(sides) != 2:
        return None
    has = [all(t in side.lower() for t in pet_tokens) for side in sides]
    return sides[1] if has[0] and not has[1] else sides[0] if has[1] else None


_ACRONYM_FURNITURE_RE = re.compile(
    r"(?i)^\s*the\s+|\s*(?:,|\band\b|&)\s*(?:\d+\s+)?(?:ors?|others?|anr|another)\.?\s*$"
    r"|\s+(?:(?:pvt|private)\.?\s+)?(?:ltd|limited)\.?\s*$")


def _acronym(side: str) -> str | None:
    """The letters of a party written as an acronym ("D.T.C.", "D D A",
    "M.C.D. and Ors", "DTC" -> "dtc"); None for a name ("Union of India",
    "Ram")."""
    s = _ACRONYM_FURNITURE_RE.sub("", (side or "").strip(" .,")).strip(" .,")
    parts = [x for x in re.split(r"[.\s]+", s) if x]
    if len(parts) >= 2 and all(len(x) == 1 and x.isalpha() for x in parts):
        return "".join(parts).lower()
    if len(parts) == 1 and 2 <= len(parts[0]) <= 6 and parts[0].isalpha() and parts[0].isupper():
        return parts[0].lower()
    return None


def _same_private_party(other_side: str, respondent: str) -> bool:
    """A private respondent spelt differently in the index ("Vaidhyan" /
    "Vaidyan") still shares a 4-letter stem with it. A different person
    ("PARAMESWARAN GOVINDAN" for "Sankaran Vaidhyan Balan") shares none."""
    stems = {t[:4] for t in _significant_party_tokens(respondent) if len(t) >= 4}
    return any(t[:4] in stems for t in _significant_party_tokens(other_side) if len(t) >= 4)


def _near(a: str, b: str) -> bool:
    """Spelling variant: one edit (two from eight letters), an adjacent swap
    counting as one ("Pralhad"/"Prahlad", "Agarwal"/"Agrawal", "Surana"/
    "Suarana"). Words under five letters must be equal."""
    if a == b:
        return True
    n = min(len(a), len(b))
    if n < 5 or a[0] != b[0]:
        return False
    limit = 2 if n >= 8 else 1
    if abs(len(a) - len(b)) > limit:
        return False
    prev2, prev = None, list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        cur = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if prev2 is not None and i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        prev2, prev = prev, cur
    return prev[-1] <= limit


def _word_in(t: str, words: set[str], fuzzy: bool = False, abbrevs: frozenset[str] = frozenset()) -> bool:
    """`t` (a query token) is among an index title's words: equal, the same
    five-letter start, an abbreviation the index wrote with a full stop
    ("COOP." for cooperative, "UNIV." for university, "DEV." for
    development; a whole word such as "CONTROL" is not an abbreviation of
    "controller"), or with `fuzzy` a spelling variant."""
    if t in words:
        return True
    if len(t) >= 5 and any(w.startswith(t[:5]) for w in words):
        return True
    if any(t.startswith(a) and len(t) > len(a) for a in abbrevs):
        return True
    return fuzzy and any(_near(t, w) for w in words)


def _parties_match_title(parties: str, pet_tokens: list[str], resp_key: str | None,
                         resp_is_govt: bool, fuzzy: bool = False) -> bool:
    """An index `parties` string names the queried title: the respondent key
    (or, for a government respondent without one, a government side) and the
    petitioner tokens, matched as words or by a five-letter prefix, one miss
    allowed from three tokens up ("CORPN" / "Corporation" are already out of
    the tokens). Two-token names must match whole: "SUNIL KUMAR VS STATE OF
    BIHAR" citing "Ram Kumar v. State of Bihar" is not that judgment."""
    low = (parties or "").lower()
    words = set(re.findall(r"[a-z]{3,}", low))
    if not words or not pet_tokens:
        return False
    abbrevs = frozenset(re.findall(r"(?<![a-z])([a-z]{3,})\.", low))

    def has(t: str) -> bool:
        return _word_in(t, words, fuzzy, abbrevs)

    matched = sum(1 for t in pet_tokens if has(t))
    if matched < (len(pet_tokens) - 1 if len(pet_tokens) >= 3 else len(pet_tokens)):
        return False
    if resp_key:
        return has(resp_key)
    if resp_is_govt:
        return bool(re.search(r"(?i)\b(?:govt|government|state\b" + _NOT_THE_STATE
                              + r"|union|nct|commissioner|collector|high court|" + _GOVT_ACRONYMS + r")\b", parties))
    return False


def _gate_parties(petitioner: str, respondent: str) -> tuple[list[str], str, str | None]:
    """(petitioner tokens, respondent, respondent key), keyed on the private
    party when the petitioner is the State."""
    pet, resp = petitioner, respondent
    if _GOVT_PARTY_RE.match(pet or "") and not _GOVT_PARTY_RE.match(resp or ""):
        pet, resp = resp, pet
    elif (_acronym(pet) and _significant_party_tokens(resp)
          and not _GOVT_PARTY_RE.match(resp or "") and not _acronym(resp)):
        # "SBI v. L. Kanniah", "HUDA v. R.S. Banga": the index writes the body
        # "S.B.I." / "H.U.D.A.", which no word search finds; key on the named
        # party and match the acronym letter by letter.
        pet, resp = resp, pet
    return _significant_party_tokens(pet), resp, _respondent_key(resp)


# Text handed to the ReAct agent for a judgment found in the general index;
# Bhaskaran is 29k chars, a long constitution-bench judgment is several times that.
_HC_INDEX_TEXT_CAP = 60_000


def _sc_judgment_in_judgements_index(petitioner: str, respondent: str) -> dict | None:
    """A Supreme Court judgment filed in the general High Court index.

    judgements_v2 holds 38,325 SC judgments (court_name "supreme court");
    the old `judgements` index had only 779 left by 2026-11-13. Several
    thousand of them absent from the SCI index: K. Bhaskaran v. Sankaran
    Vaidhyan Balan, Shreya Singhal v. UoI, Indra Sawhney v. UoI. The SCI
    tools cannot reach them, so the gate used to answer "not in the
    database" while the Judgment agent returned the PDF in the same reply.
    The `source` field is the file name, which carries both party names.
    Returns {title, text, pdf} or None (also on an ES error).
    """
    pet_tokens, _resp, resp_key = _gate_parties(petitioner, respondent)
    if not pet_tokens:
        return None
    try:
        from core import judgment_index as jx
        from core.clients import get_es_client
        from core.settings import ES_INDICES
        from tools.shared.storage_tools import generate_s3_link
        if jx.LEGACY:
            must = [{"match": {"source": {
                "query": " ".join(pet_tokens + ([resp_key] if resp_key else [])),
                "operator": "and"}}}]
        else:
            # judgements_v2 stores `source` as one exact value, so the file
            # name's words cannot be searched; the party names can.
            must = [{"match": {"petitioner_names": {"query": " ".join(pet_tokens),
                                                    "operator": "and"}}}]
            if resp_key:
                must.append({"match": {"respondent_names": {"query": resp_key,
                                                            "operator": "and"}}})
        r = get_es_client().search(index=ES_INDICES["judgments"], body={
            "size": 1,
            "_source": [jx.TEXT_FIELD, "petitioner_names", "respondent_names", *jx.LINK_FIELDS],
            "query": {"bool": {
                "filter": [{"match_phrase": {"court_name": "supreme court"}}],
                "must": must,
            }},
        }, request_timeout=15)
        hits = r["hits"]["hits"]
        if not hits:
            return None
        src = hits[0].get("_source", {})
        file_name = src.get("source") or ""
        if jx.LEGACY:
            title = re.sub(r"\.pdf$", "", os.path.basename(file_name.replace("\\", "/")),
                           flags=re.IGNORECASE)
            pdf = generate_s3_link.invoke({"court": "supreme", "file_name": file_name, "title": title})
        else:
            pets, resps = jx.names(src.get("petitioner_names")), jx.names(src.get("respondent_names"))
            title = (f"{pets[0]} vs. {resps[0]}" if pets and resps else
                     re.sub(r"\.pdf$", "", os.path.basename(file_name), flags=re.IGNORECASE))
            pdf = jx.pdf_url(src, title)
        return {"title": title, "text": jx.text(src)[:_HC_INDEX_TEXT_CAP], "pdf": pdf}
    except Exception as e:  # noqa: BLE001
        log.warning("SC lookup in judgements index skipped (ES error)", error=short_err(e))
        return None


def _hc_index_directive(found: dict) -> str:
    """Appended to the ReAct user message: the judgment's own text, so the
    answer is grounded on it rather than on later cases or memory."""
    link = f" Its PDF: {found['pdf']}" if found.get("pdf") else ""
    return (
        f"\n\n[Database note: the requested judgment, \"{found['title']}\", is in the Lawttorney "
        "judgments database but not reachable through your Supreme Court search tools. Its "
        "full text is given below. Base every statement about this judgment (facts, issues, "
        "holdings, outcome) ONLY on this text and cite its PDF link." + link + " Use the search "
        "tools only for other, related judgments, and list each PDF link under the name of the "
        "judgment it belongs to.]\n\n## TEXT OF THE REQUESTED JUDGMENT\n" + found["text"]
    )


def _party_in_sci_index(petitioner: str, respondent: str) -> tuple[bool | str | None, list[str]]:
    """The gate verdict (see _party_lookup). A title whose first party is an
    acronym ("SBI v. L. Kanniah") is looked up by the other party; that
    reading may only confirm the judgment. When it cannot, the gate stays
    open (research runs), as it did before such titles were read at all: the
    acronym's body ("Unit Trust of India") is a party to hundreds of
    judgments, and "not found" / "cited only" on it would be a guess."""
    verdict, related = _party_lookup(petitioner, respondent)
    if verdict is not True and not _GOVT_PARTY_RE.match(petitioner or "") \
            and _gate_parties(petitioner, respondent)[1] == petitioner and petitioner != respondent:
        return None, []
    return verdict, related


def _party_lookup(petitioner: str, respondent: str) -> tuple[bool | str | None, list[str]]:
    """(present, related). present is True / False when the index can answer,
    "cited" when the title is not a judgment in the index but its name occurs
    in the text of other judgments, None when the index cannot answer (fail
    open). related lists up to three real cases that share the distinctive
    party when the title is absent.

    Stage 1: petitioner tokens AND the respondent key. Stage 2 on a miss:
    petitioner tokens alone; a matching case counts as the title when its
    other party is the same kind as the query's respondent (government
    spelling variants such as "GOVT.OF U.P.") or, for a private respondent,
    the same person spelt differently. Every stage-2 hit is checked, not a
    top few, because hits sharing a surname tie on score and come back in
    arbitrary order (K. Bhaskaran v. Sankaran Vaidhyan Balan passed the gate
    on 5 of 8 runs through "PARAMESWARAN GOVINDAN VS KRISHNAN BHASKARAN").
    """
    pet_tokens, resp, resp_key = _gate_parties(petitioner, respondent)
    if not pet_tokens:
        return None, []
    resp_is_govt = bool(_GOVT_PARTY_RE.match(resp or ""))
    try:
        from core.clients import get_es_client
        from core.settings import ES_INDICES
        es = get_es_client()
        index = ES_INDICES["sci_judgments"]

        def _hits(tokens, size):
            r = es.search(index=index, body={
                "size": size, "_source": ["parties", "judgment_date", "case_no"],
                "query": {"match": {"parties": {"query": " ".join(tokens), "operator": "and"}}},
            }, request_timeout=15)
            return r["hits"]["hits"]

        def _glued(tokens, size):
            # "C.C.ALAVI HAJI" indexes "c.c.alavi" as one word and names are
            # stemmed ("palapetty" -> "palapetti"), so a word match misses the
            # party; a five-letter infix finds it. The infix must start a word
            # ("shrey" is not Shreya in "RAM ASHREY SINGH").
            r = es.search(index=index, body={
                "size": size, "_source": ["parties", "judgment_date", "case_no"],
                "query": {"bool": {"filter": [{"wildcard": {"parties": {"value": f"*{t[:5]}*"}}} for t in tokens]}},
            }, request_timeout=15)
            return [h for h in r["hits"]["hits"]
                    if all(re.search(rf"(?<![a-z]){re.escape(t[:5])}", (h.get("_source", {}).get("parties") or "").lower())
                           for t in tokens)]

        def _text_hits(tokens, slop, size=3):
            r = es.search(index=index, body={"size": size, "_source": ["parties"],
                "query": {"match_phrase": {"full_text": {"query": " ".join(tokens), "slop": slop}}}}, request_timeout=15)
            return r["hits"]["hits"]

        def _own_text(hits):
            # A judgment whose text carries the title AND whose own `parties`
            # name the same sides is the title itself, abbreviated in the
            # index ("NEW INDIA ASSURANCE CO. LTD. VS C. PADMA"), not a later
            # judgment citing it.
            return any(_parties_match_title(h.get("_source", {}).get("parties") or "",
                                            pet_tokens, resp_key, resp_is_govt) for h in hits)

        if resp_key and _hits(pet_tokens + [resp_key], 1):
            return True, []
        related = []
        resp_acronym = _acronym(resp)
        # A respondent that is only an acronym ("L.I.C") gives no word to
        # check, so a hit whose sides cannot be told apart ("KUNTI DEVI VS
        # SOM RAJ" for "L.I.C v. Raj Devi") must not pass on the petitioner's
        # words alone; only the acronym itself can confirm it.
        acronym_only = bool(resp_acronym and not resp_key and not resp_is_govt)

        def _same_title(hit_list) -> bool:
            for h in hit_list:
                src = h.get("_source", {})
                parties = (src.get("parties") or "").strip()
                kind = _other_party_is_government(parties, pet_tokens)
                if (kind is None and not acronym_only) or (
                        kind is not None and kind == resp_is_govt and (kind or _same_private_party(parties, resp))):
                    return True                                 # same title, variant spelling
                # "M.P. MATHUR VS D.T.C." asked as "M.P. Mathur v. DTC"
                if resp_acronym and _acronym(_other_side(parties, pet_tokens) or "") == resp_acronym:
                    return True
                if len(related) < 3:
                    tail = ", ".join(x for x in (src.get("case_no"), src.get("judgment_date")) if x)
                    related.append(parties + (f" ({tail})" if tail else ""))
            return False

        hits = _hits(pet_tokens, 10)
        if _same_title(hits):
            return True, []
        if not hits:
            hits = _glued(pet_tokens, 10)
            if _same_title(hits):
                return True, []
        # "D.STEPHEN JOSEPH VS UNION OF INDIA": the index glues initials to the
        # name, so the word search finds nobody or only other people called
        # Stephen Joseph. A hit of the initials search counts only when it names
        # both sides AND carries the user's initials (a looser check passed 17%
        # more absent titles, 2026-12-08 sweep).
        pet_name = petitioner if resp == respondent else respondent
        initials = [i.lower() for i in re.findall(r"(?<![A-Za-z])([A-Za-z])(?=[.\s])", pet_name or "")]
        if initials:
            # One search, three spellings of "M.C. Sharma" in `parties`:
            # "M C SHARMA" (words), "M.C.SHARMA" (one glued word),
            # "...SHARMA" anywhere. Common surnames bring dozens of
            # namesakes, so the initials are part of the search.
            seen = {(h.get("_source") or {}).get("parties") for h in hits}
            wild = lambda v: {"wildcard": {"parties": {"value": v}}}  # noqa: E731
            cand = es.search(index=index, body={
                "size": 20, "_source": ["parties", "judgment_date", "case_no"],
                # The exact spellings rank first; the bare surname matches
                # thousands of records that would otherwise tie with them.
                # The index stems words ("RIYAS" is stored as "riya"): the
                # name as typed goes through the same analyzer, and the
                # infix patterns use four letters.
                "query": {"bool": {"should": [
                    {"constant_score": {"boost": 4, "filter": {
                        "match": {"parties": {"query": pet_name, "operator": "and"}}}}},
                    {"constant_score": {"boost": 4, "filter": {
                        "match": {"parties": {"query": " ".join(initials + pet_tokens), "operator": "and"}}}}},
                    {"constant_score": {"boost": 4, "filter": {"bool": {"filter": [
                        wild("*".join(initials) + "*" + pet_tokens[0][:4] + "*")]
                        + [wild(f"*{t[:4]}*") for t in pet_tokens[1:]]}}}},
                    {"constant_score": {"boost": 1, "filter": {"bool": {"filter": [
                        wild(f"*{t[:5]}*") for t in pet_tokens]}}}},
                ], "minimum_should_match": 1}},
            }, request_timeout=15)["hits"]["hits"]
            for h in cand:
                parties = (h.get("_source") or {}).get("parties") or ""
                if parties in seen:
                    continue
                side = (_other_side(parties, [resp_key]) if resp_key else None) or parties
                names_both = _parties_match_title(parties, pet_tokens, resp_key, resp_is_govt) or bool(
                    resp_acronym and _acronym(_other_side(parties, pet_tokens) or "") == resp_acronym)
                if names_both and all(re.search(rf"(?<![a-z]){i}[.\s]", side.lower()) for i in initials):
                    return True, []
        if resp_key and _glued(pet_tokens + [resp_key], 1):
            return True, []
        # The title is not a judgment in the index. If later judgments cite it
        # by name (a landmark the corpus lacks), research can report what they
        # say; the caller tells the user the judgment itself is absent. Slop 4
        # spans "v. the State of". A party-less name occurring anywhere in
        # judgment text counts too (the pre-existing rule). A name that occurs
        # nowhere gates.
        # Every text hit is first checked for being the title itself.
        title_tokens = pet_tokens + ([resp_key] if resp_key else [])
        cited = _text_hits(title_tokens, 4)
        if _own_text(cited):
            return True, []
        # The judgment's own cause title, where the full names sit further
        # apart ("NEW INDIA ASSURANCE COMPANY LIMITED ... Appellant VERSUS
        # C. PADMA AND ANOTHER").
        if not cited and resp_key and _own_text(_text_hits(title_tokens, 15)):
            return True, []
        pet_only = [] if (cited or hits) else _text_hits(pet_tokens, 1)
        if _own_text(pet_only):
            return True, []
        if cited or pet_only:
            return "cited", []
        # Last: the same title spelt one letter differently ("Kedar Nath
        # Motani v. Pralhad Rai" is "PRAHLAD RAI" in the index), each word
        # checked against the hit, so a different person does not pass.
        if resp_key or resp_is_govt:
            fuzzy_hits = es.search(index=index, body={
                "size": 5, "_source": ["parties"],
                "query": {"match": {"parties": {"query": " ".join(title_tokens), "operator": "and",
                                                "fuzziness": "AUTO:5,8", "prefix_length": 1}}},
            }, request_timeout=15)["hits"]["hits"]
            if any(_parties_match_title(h.get("_source", {}).get("parties") or "", pet_tokens,
                                        resp_key, resp_is_govt, fuzzy=True) for h in fuzzy_hits):
                return True, []
        return False, related
    except Exception as e:  # noqa: BLE001
        log.warning("Case-name party gate skipped (ES error)", error=short_err(e))
        return None, []


# Gate verdicts from best to worst for the user: the title is a judgment in
# the index; the index could not answer (research runs); only cited by other
# judgments; absent.
_GATE_RANK = {True: 3, None: 2, "cited": 1, False: 0}


def _judgment_by_neutral_citation(query: str, petitioner: str, respondent: str) -> bool:
    """The user gave a neutral citation ("2026 INSC 778") and the judgment
    whose text opens with it is in the index, sharing a party word with the
    title asked for on either side (a citation of a different case does not
    count; a petitioner spelt past recognition does not block it)."""
    m = _INSC_RE.search(query or "")
    if not m:
        return False
    pet_tokens, _resp, resp_key = _gate_parties(petitioner, respondent)
    want = pet_tokens + ([resp_key] if resp_key else [])
    if not want:
        return False
    try:
        from core.clients import get_es_client
        from core.settings import ES_INDICES
        hits = get_es_client().search(index=ES_INDICES["sci_judgments"], body={
            "size": 3, "_source": ["parties"],
            "query": {"span_first": {"match": {"span_near": {"clauses": [
                {"span_term": {"full_text": m.group(1)}},
                {"span_term": {"full_text": "insc"}},
                {"span_term": {"full_text": m.group(2)}},
            ], "slop": 0, "in_order": True}}, "end": 60}},
        }, request_timeout=15)["hits"]["hits"]
    except Exception as e:  # noqa: BLE001
        log.warning("Neutral-citation lookup skipped (ES error)", error=short_err(e))
        return False
    for h in hits:
        low = (h.get("_source", {}).get("parties") or "").lower()
        words = set(re.findall(r"[a-z]{3,}", low))
        abbrevs = frozenset(re.findall(r"(?<![a-z])([a-z]{3,})\.", low))
        if any(_word_in(t, words, abbrevs=abbrevs) for t in want):
            return True
    return False


def _recheck_absent_title(lookup: tuple[str, str], present, related: list[str],
                          query_text: str) -> tuple[tuple[str, str], bool | str | None, list[str]]:
    """Before answering "not found" or "cited only": the petitioner read
    without the user's own lead-in words, then the neutral citation the user
    gave. Returns the reading and verdict to use."""
    pet, resp = lookup
    for reading in _lead_in_readings(pet):
        if not _gate_parties(reading, resp)[0]:
            continue
        verdict, rel = _party_in_sci_index(reading, resp)
        if verdict is not None and _GATE_RANK[verdict] > _GATE_RANK[present]:
            log.info("Case-name lookup: title found without the lead-in words",
                     first=pet[:60], reading=reading[:60], verdict=str(verdict))
            return (reading, resp), verdict, rel
    if _judgment_by_neutral_citation(query_text, pet, resp):
        log.info("Case-name lookup: title found by its neutral citation",
                 petitioner=pet[:60], citation=_INSC_RE.search(query_text).group(0))
        return lookup, True, []
    return lookup, present, related


def _not_found_result(petitioner: str, respondent: str, related: list[str] | None = None) -> AgentResult:
    msg = (
        f"No Supreme Court judgment titled \"{petitioner} vs {respondent}\" was found in the "
        "Lawttorney database. The party names may be spelt differently on the record, or the "
        "matter may be a High Court or unreported order. A case number, citation or date would "
        "allow an exact lookup."
    )
    if related:
        msg += "\n\nSupreme Court cases in the database with the same party name:\n" + "\n".join(f"- {r}" for r in related)
    return AgentResult(agent_name="SCI_Judgment", content=msg, sources=[], tokens_consumed=0)


def _cited_only_directive(petitioner: str, respondent: str) -> str:
    """Appended to the ReAct user message when the title is cited by other
    judgments but is not itself in the index. Without it the agent wrote a
    full summary of the absent judgment from memory and listed the citing
    judgments' PDFs under it as if they were its source."""
    return (
        f"\n\n[Database note: no judgment titled \"{petitioner} vs {respondent}\" is in the "
        "Supreme Court database; its name occurs only in the text of other judgments. Do not "
        "write a summary of that judgment as if you had read it, and do not present any PDF as "
        "its judgment. Find the judgments that cite or discuss it, read them, and report what "
        "THEY say about it, attributing each point to the citing judgment by name. List each PDF "
        "link only under the name of the judgment it belongs to.]"
    )


def _cited_only_notice(petitioner: str, respondent: str) -> str:
    return (
        f"> **Note:** The judgment *{petitioner} vs {respondent}* is not in the Lawttorney "
        "database, so its own judgment PDF is not available here. The discussion "
        "below is drawn from other Supreme Court judgments that cite it, and each PDF link "
        "belongs to the judgment named with it.\n\n"
    )


def _salvage_after_timeout(sources: list, timeout_s: float) -> str:
    """The agent's answer when the wall was hit: what was retrieved, and a
    plain statement that the research stopped early — never a finding."""
    head = ("**Supreme Court research was cut short.** The search reached its "
            f"time limit ({int(timeout_s)} s) before the analysis could be written. ")
    if not sources:
        return head + ("No judgment had been retrieved by then. This is a temporary "
                       "limit, not a finding that no Supreme Court judgment exists; "
                       "retry the query.")
    lines = []
    for src in sources[:10]:
        bits = [f"**{src.parties or src.title}**"]
        if src.case_no:
            bits.append(src.case_no)
        if src.judgment_date:
            bits.append(f"decided {src.judgment_date}")
        line = "- " + ", ".join(bits)
        if src.doc_link and src.doc_link != "N/A":
            line += f" ([Judgment PDF]({src.doc_link}))"
        lines.append(line)
    return head + ("The judgments retrieved before the limit are listed below; the "
                   "analysis of each could not be completed in this run, and the list "
                   "is not exhaustive. Retry the query for the full analysis.\n\n"
                   + "\n".join(lines))


async def sci_judgment_node(state: LegalAgentState) -> dict:
    """Search Supreme Court of India judgments using ReAct agent.

    Flow:
    1. Build ReAct sub-agent with 7 SCI tools + system prompt
    2. Invoke with user query (agent decides which tools to call)
    3. Agent performs multi-step research (2-4 searches + case reads)
    4. Extract final response and wrap in AgentResult
    """
    agent_queries = state.get("agent_queries", {})
    # Prefer agent-specific query > normalized English query > original (for multilingual support)
    query = agent_queries.get("SCI_Judgment", state.get("query", state.get("original_query", "")))
    user_context = state.get("user_context", "")
    user_language = state.get("user_language", "en")
    log.info("Agent started", query=query[:100],
             has_user_context=bool(user_context),
             using_agent_query="SCI_Judgment" in agent_queries)
    # For long queries: include pasted content for the ReAct agent
    if user_context:
        query = f"User's document/context:\n{user_context}\n\nUser's question:\n{query}"

    try:
        # Build ReAct agent with SCI tools
        progress("sci_judgment", "Preparing Supreme Court search...", step="prepare")
        _lookup = None if user_context else (
            _case_name_lookup(state.get("original_query") or "") or _case_name_lookup(query)
        )
        _cited_only = None
        _in_hc_index = None
        if _lookup:
            _present, _related = await asyncio.to_thread(_party_in_sci_index, *_lookup)
            # The per-agent rewritten query often names the case more cleanly
            # than the user's sentence; before answering "not found" (or
            # "cited only") check that reading of the title too.
            _alt = _case_name_lookup(query) if _present is False or _present == "cited" else None
            if _alt and _alt != _lookup:
                _alt_present, _alt_related = await asyncio.to_thread(_party_in_sci_index, *_alt)
                if _GATE_RANK[_alt_present] > _GATE_RANK[_present]:
                    log.info("Case-name lookup: rewritten query found the title",
                             first=f"{_lookup[0][:40]} vs {_lookup[1][:40]}",
                             rewritten=f"{_alt[0][:40]} vs {_alt[1][:40]}", verdict=str(_alt_present))
                    _lookup, _present, _related = _alt, _alt_present, _alt_related
            if _present is False or _present == "cited":
                _lookup, _present, _related = await asyncio.to_thread(
                    _recheck_absent_title, _lookup, _present, _related,
                    " ".join(x for x in (state.get("original_query") or "", query) if x))
            if _present is False or _present == "cited":
                _in_hc_index = await asyncio.to_thread(_sc_judgment_in_judgements_index, *_lookup)
            if _in_hc_index:
                log.info("Case-name lookup: title absent from SCI index, found in judgements index",
                         title=_in_hc_index["title"][:80], has_pdf=bool(_in_hc_index["pdf"]),
                         text_chars=len(_in_hc_index["text"]))
            elif _present is False:
                log.info("Case-name lookup: parties absent from SCI index, skipping research",
                         petitioner=_lookup[0][:60], respondent=_lookup[1][:60])
                progress("sci_judgment", "No matching Supreme Court case found", step="results")
                return {"agent_results": {"SCI_Judgment": _not_found_result(*_lookup, related=_related)}}
            elif _present == "cited":
                log.info("Case-name lookup: title absent from SCI index but cited in judgment text",
                         petitioner=_lookup[0][:60], respondent=_lookup[1][:60])
                _cited_only = _lookup
        # max_output_tokens capped at 8192 (~32k chars) to bound the ReAct
        # agent's final response and prevent runaway markdown-table padding.
        llm = get_gemini_flash_full(temperature=0, max_output_tokens=8192)
        tools = AGENT_TOOLS["sci_judgment"]
        log.debug("Building ReAct agent", tools_count=len(tools))

        # Gap #1: append uploaded-document text to the ReAct agent's system
        # prompt so SCI_Judgment sees the user's matter (upload SCI order +
        # ask "cases citing this?" — the order text now influences retrieval
        # tool selection). Empty when no files attached — flow unchanged.
        from core.state import FileContextData as _FileContextData
        from core.file_context import format_file_context_prefix as _fmt_files
        _sci_system_prompt = localize_prompt(
            SCI_JUDGMENT_SYSTEM_PROMPT,
            user_language,
            state.get("user_intent"),
        )
        _file_prefix = _fmt_files(_FileContextData.from_state(state))
        if _file_prefix:
            _sci_system_prompt = _sci_system_prompt + "\n\n" + _file_prefix
            log.info("SCI_Judgment: uploaded file context injected",
                     prefix_len=len(_file_prefix))
        # Case sheet: the user's matter facts from earlier turns (core/case_sheet.py).
        from core.case_sheet import conversation_context_block as _conv_block
        _conv = _conv_block(state)
        if _conv:
            _sci_system_prompt = _sci_system_prompt + "\n\n" + _conv
        agent = create_react_agent(
            llm,
            tools,
            prompt=SystemMessage(content=_sci_system_prompt),
        )

        # Invoke the ReAct sub-agent. Bounded because a hung ReAct
        # trajectory can otherwise consume the whole 180-300s gateway
        # budget with no local ceiling.
        react_query = query + (_cited_only_directive(*_cited_only) if _cited_only else "")
        if _in_hc_index:
            react_query = query + _hc_index_directive(_in_hc_index)
        progress("sci_judgment", "Running multi-step research (ReAct agent)...", step="react")
        # The trajectory is streamed, state by state, so that when the wall
        # is hit the searches already completed are still in hand.
        _seen: dict = {"messages": []}

        async def _run_react() -> None:
            async for _st in agent.astream(
                {"messages": [("user", react_query)]}, stream_mode="values",
            ):
                _seen["messages"] = list(_st.get("messages") or [])

        timed_out = False
        with log_time(log, "ReAct agent execution"):
            try:
                await asyncio.wait_for(_run_react(), timeout=SCI_REACT_TIMEOUT_S)
            except asyncio.TimeoutError:
                timed_out = True
                from core.metrics import record_agent_error
                # Still counted as a timeout on the prod dashboard.
                record_agent_error("SCI_Judgment", TimeoutError(
                    f"ReAct agent exceeded {SCI_REACT_TIMEOUT_S:.0f} s"))
                log.warning("ReAct agent timed out — returning the searches completed so far",
                            timeout_s=SCI_REACT_TIMEOUT_S,
                            messages_seen=len(_seen["messages"]))
        result = _seen

        # Extract final AI message content and tools used
        messages = result.get("messages", [])
        answer = ""
        tools_used = []
        sources = []

        for msg in messages:
            # Track tool calls
            if hasattr(msg, "tool_calls") and msg.tool_calls:
                for tc in msg.tool_calls:
                    name = tc.get("name", "") if isinstance(tc, dict) else getattr(tc, "name", "")
                    if name:
                        tools_used.append(name)

            # Get the last AI message with content as the answer
            if hasattr(msg, "type") and msg.type == "ai" and msg.text:
                raw = msg.text
                # Gemini may return content as list of parts; normalize to string
                if isinstance(raw, list):
                    answer = "\n".join(
                        p.get("text", str(p)) if isinstance(p, dict) else str(p)
                        for p in raw
                    )
                else:
                    answer = raw

        if not answer and messages:
            last_msg = messages[-1]
            if hasattr(last_msg, "content") and last_msg.text:
                raw = last_msg.text
                if isinstance(raw, list):
                    answer = "\n".join(
                        p.get("text", str(p)) if isinstance(p, dict) else str(p)
                        for p in raw
                    )
                else:
                    answer = raw

        if tools_used:
            progress("sci_judgment", f"Completed {len(tools_used)} search steps", found=len(tools_used), substep=True, step="react")
        log.info("ReAct agent completed",
                 tools_used=tools_used, tool_calls=len(tools_used),
                 response_len=len(answer),
                 total_messages=len(messages))

        # Fallback: if ReAct agent didn't call any tools, force a semantic search
        # Not when the requested judgment's text was supplied: answering from
        # it without a search is correct, and the forced topic search only
        # added unrelated sources (and its retry is rejected by Gemini: a
        # request ending on an assistant turn returns 400).
        if not tools_used and not _in_hc_index and not timed_out:
            log.warning("ReAct agent returned 0 tool calls, forcing semantic search fallback",
                        query=query[:100])
            try:
                fallback_result = await asyncio.to_thread(
                    search_by_topic.invoke, {"query": query}
                )
                if fallback_result and "No matching" not in fallback_result:
                    # Parse sources from the direct fallback result
                    fallback_text = fallback_result
                    case_blocks = re.split(r'\n\n(?=\*\*)', fallback_text)
                    for block in case_blocks:
                        if not block.strip() or "No matching" in block:
                            continue
                        parties_m = re.search(r'\*\*(.+?)\*\*\s*\(DB ID:\s*(\S+)\)', block)
                        case_no_m = re.search(r'Case No:\s*(.+)', block)
                        date_m = re.search(r'Date:\s*(.+)', block)
                        bench_m = re.search(r'Bench:\s*(.+)', block)
                        judge_m = re.search(r'Judgment By:\s*(.+)', block)
                        pdf_m = re.search(r'PDF:\s*(https?://\S+)', block)
                        if parties_m:
                            p_title = parties_m.group(1).strip()
                            p_dbid = parties_m.group(2).strip()
                            pdf_url = pdf_m.group(1).strip() if pdf_m else None
                            sources.append(SourceMetadata(
                                source_type="sci_judgment",
                                title=p_title,
                                db_id=p_dbid,
                                parties=p_title,
                                case_no=case_no_m.group(1).strip() if case_no_m else None,
                                judgment_date=date_m.group(1).strip() if date_m else None,
                                bench=bench_m.group(1).strip() if bench_m else None,
                                judgment_by=judge_m.group(1).strip() if judge_m else None,
                                doc_link=pdf_url,
                                pdf_links=[{"label": "Judgment PDF", "url": pdf_url}] if pdf_url and pdf_url != "N/A" else [],
                                agent_name="SCI_Judgment",
                            ))
                    log.info("Fallback sources parsed", source_count=len(sources))

                    # Re-invoke ReAct with the search results as context
                    with log_time(log, "ReAct retry with fallback results"):
                        retry_result = await asyncio.wait_for(
                            agent.ainvoke(
                                {"messages": [
                                    ("user", react_query),
                                    ("assistant", f"I searched for cases and found these results:\n\n{fallback_result}\n\nLet me present these findings to the user."),
                                ]}
                            ),
                            timeout=60,
                        )
                    retry_messages = retry_result.get("messages", [])
                    # Fold the retry trajectory into `messages` so the token-
                    # summing loop below feeds BOTH ReAct calls into the
                    # tracker. Without this, retry LLM calls were silently
                    # dropped from `token_usage.total_tokens`, under-charging
                    # the user's wallet on every fallback-triggered request.
                    messages = list(messages) + list(retry_messages)
                    answer = ""
                    tools_used = ["search_by_topic (fallback)"]
                    for msg in retry_messages:
                        if hasattr(msg, "type") and msg.type == "ai" and msg.text:
                            answer = msg.text
                    if not answer:
                        answer = f"Here are relevant Supreme Court cases found:\n\n{fallback_result}"
                    log.info("Fallback search completed",
                             response_len=len(answer))
            except Exception as fb_err:
                log.error("Fallback search failed", error=short_err(fb_err))

        # Sum token usage across the ReAct trajectory's AI messages
        from core.token_tracker import record as _record_tokens
        tokens = 0
        for i, msg in enumerate(messages):
            tokens += _record_tokens("SCI_Judgment", f"react_msg_{i}", msg)

        # Parse tool response messages to extract structured case data
        for msg in messages:
            if hasattr(msg, "type") and msg.type == "tool" and msg.text:
                text = msg.text
                # Split on case headers: **Parties** (DB ID: 123)
                case_blocks = re.split(r'\n\n(?=\*\*)', text)
                for block in case_blocks:
                    if not block.strip() or "No matching" in block:
                        continue
                    parties_m = re.search(r'\*\*(.+?)\*\*\s*\(DB ID:\s*(\S+)\)', block)
                    case_no_m = re.search(r'Case No:\s*(.+)', block)
                    date_m = re.search(r'Date:\s*(.+)', block)
                    bench_m = re.search(r'Bench:\s*(.+)', block)
                    judge_m = re.search(r'Judgment By:\s*(.+)', block)
                    pdf_m = re.search(r'PDF:\s*(https?://\S+)', block)

                    if parties_m:
                        p_title = parties_m.group(1).strip()
                        p_dbid = parties_m.group(2).strip()
                        pdf_url = pdf_m.group(1).strip() if pdf_m else None
                        sources.append(SourceMetadata(
                            source_type="sci_judgment",
                            title=p_title,
                            db_id=p_dbid,
                            parties=p_title,
                            case_no=case_no_m.group(1).strip() if case_no_m else None,
                            judgment_date=date_m.group(1).strip() if date_m else None,
                            bench=bench_m.group(1).strip() if bench_m else None,
                            judgment_by=judge_m.group(1).strip() if judge_m else None,
                            doc_link=pdf_url,
                            pdf_links=[{"label": "Judgment PDF", "url": pdf_url}] if pdf_url and pdf_url != "N/A" else [],
                            agent_name="SCI_Judgment",
                        ))

        # Deduplicate by db_id
        seen_ids = set()
        unique_sources = []
        for s in sources:
            if s.db_id and s.db_id in seen_ids:
                continue
            if s.db_id:
                seen_ids.add(s.db_id)
            unique_sources.append(s)
        sources = unique_sources
        if _in_hc_index:
            # The requested judgment leads the source list with its own PDF.
            sources.insert(0, SourceMetadata(
                source_type="sci_judgment",
                title=_in_hc_index["title"],
                parties=_in_hc_index["title"],
                doc_link=_in_hc_index["pdf"],
                pdf_links=[{"label": "Judgment PDF", "url": _in_hc_index["pdf"]}] if _in_hc_index["pdf"] else [],
                agent_name="SCI_Judgment",
            ))

        if sources:
            progress("sci_judgment", f"Found {len(sources)} Supreme Court judgments", found=len(sources), step="results")
        progress("sci_judgment", "Generating response...", step="generate")
        log.info("Sources parsed from tool messages",
                 source_count=len(sources))

        if timed_out:
            answer = _salvage_after_timeout(sources, SCI_REACT_TIMEOUT_S)
            progress("sci_judgment",
                     f"Search cut short at the time limit; returning {len(sources)} judgment(s) found so far",
                     found=len(sources), step="results")

        # Web-search last-resort. The SC corpus is broad but not
        # exhaustive; when the ReAct trajectory returns empty content
        # and topic-search also produced nothing, fall to Gemini +
        # Google Search grounding so the user sees a scoped answer with
        # citations instead of a blank content field (which then trips
        # the orchestrator's all-empty branch → generic web fallback).
        if (not answer or not answer.strip()) and not sources:
            progress("sci_judgment",
                     "No corpus results — falling back to web search...",
                     step="fallback", substep=True)
            try:
                from core.agent_fallback import web_search_fallback
                # RAW prompt — web_search_fallback localizes the assembled
                # prompt itself, so localizing here too just duplicates the
                # (long) directive block.
                fb = await web_search_fallback(
                    query,
                    "SCI_Judgment",
                    SCI_JUDGMENT_SYSTEM_PROMPT,
                    user_language=user_language,
                    intent=state.get("user_intent"),
                    file_context_prefix=_file_prefix,
                )
                if fb.content:
                    log.info("SCI web fallback produced answer",
                             answer_len=len(fb.content),
                             fb_sources=len(fb.sources or []))
                    result = AgentResult(
                        agent_name="SCI_Judgment",
                        content=fb.content,
                        sources=fb.sources or [],
                        tokens_consumed=(tokens or 0) + (fb.tokens_consumed or 0),
                        fallback_used=True,
                    )
                    return {"agent_results": {"SCI_Judgment": result}}
            except Exception as web_err:
                log.warning("SCI web fallback failed",
                            error=short_err(web_err))

        if _cited_only and answer and answer.strip():
            answer = _cited_only_notice(*_cited_only) + answer

        result = AgentResult(
            agent_name="SCI_Judgment",
            content=answer,
            sources=sources,
            tokens_consumed=tokens,
        )

    except Exception as e:
        from core.metrics import record_agent_error
        record_agent_error("SCI_Judgment", e)
        log.error("Agent failed", error=short_err(e), exc_info=True)
        result = AgentResult(
            agent_name="SCI_Judgment",
            content="",
            sources=[],
            tokens_consumed=0,
            error=short_err(e),
        )

    return {"agent_results": {"SCI_Judgment": result}}
