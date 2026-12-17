"""A second listening for amounts of money in a recording.

The transcription model can mishear an amount: in five readings of one test
recording, "₹4,500" came back as "₹45 हज़ार" three times, while another model
that listened to the same few seconds heard 4,500 three times out of three.
So every line of a transcript that names an amount is heard again:

    the line's amounts, read from its text
      - digits ("₹4,500", "₹1 लाख 50 हज़ार", "38,500", "साढ़े 4 हज़ार"): by code
      - words ("तीस हजार", "एक लाख रुपये"): by a text-only model call that
        never hears the sound ("तीस हजारी कोर्ट" is a court, not an amount)
    -> the line's own seconds of sound (a second either side), and only those,
       to a different model, which is NOT shown the transcript: it writes down
       the amounts it hears, so it cannot simply agree with the first reading
    -> every amount of the line must be among the amounts heard again:
       same | differs | not_checked (the second listening failed)

A line that ``differs`` or was ``not_checked`` is marked "Check this amount" in
the transcript and in every brief item that cites it. The words of the line
are never changed: which reading is right is for the advocate, who can listen.
Amounts heard only in the padding before or after the line are ignored.

Runs inside ``extract_recording``, so only when recordings are switched on.
Same discipline as the transcription: one model (``CASE_AMOUNT_CHECK_MODEL``,
checked against ``SUPPORTED_MODELS`` and against the model that answered),
never another one quietly, transient errors retried on it.

Logging rule: ids, counts, seconds, cost. Never an amount or a word.
"""
from __future__ import annotations

import base64
import json
import re
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Optional

from core.logger import get_logger

log = get_logger("CaseAmounts")

SAME, DIFFERS, NOT_CHECKED = "same", "differs", "not_checked"
FLAGGED = (DIFFERS, NOT_CHECKED)
CHECK_THIS = "Check this amount"

ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
# Heard 4,500 where the transcription model wrote 45 हज़ार, 3 of 3 (16 Dec 2026),
# and run on the 48-minute test recording (17 Dec). A new name needs the same.
SUPPORTED_MODELS = ("gemini-3.8-flash",)
THINKING_LEVEL = "low"
RETRY_BACKOFF_S = (5.0, 20.0, 45.0)
CALL_TIMEOUT_S = 120.0
PAD_S = 1.0                           # sound kept either side of the line, so no word is cut
TEXT_BATCH = 40                       # lines with amounts in words, per text call
PARSE_ATTEMPTS = 3                    # an answer that is not the JSON asked for is asked for again


class AmountCallError(Exception):
    def __init__(self, detail: str, permanent: bool = False):
        super().__init__(detail)
        self.permanent = permanent


# ------------------------------------------------------------ reading the text

_NUKTA = dict.fromkeys(map(ord, "़઼"))        # ज़ and ज are one letter here


def _plain(text: str) -> str:
    return unicodedata.normalize("NFC", text or "").translate(_NUKTA)


_MULT = {"thousand": 1e3, "hazaar": 1e3, "hazar": 1e3, "hajar": 1e3, "lakh": 1e5, "lac": 1e5, "crore": 1e7,
         "हजार": 1e3, "लाख": 1e5, "करोड": 1e7, "कोटी": 1e7, "હજાર": 1e3, "લાખ": 1e5, "કરોડ": 1e7}
_FRAC_N = {"साढे": 0.5, "साडे": 0.5, "સાડા": 0.5, "sadhe": 0.5, "saade": 0.5, "सवा": 0.25, "सव्वा": 0.25,
           "સવા": 0.25, "sawa": 0.25, "पौने": -0.25, "पावणे": -0.25, "પોણા": -0.25, "paune": -0.25}
_FRAC_W = {"डेढ": 1.5, "दीड": 1.5, "દોઢ": 1.5, "dedh": 1.5, "ढाई": 2.5, "अडीच": 2.5, "અઢી": 2.5,
           "dhai": 2.5, "adhai": 2.5}


def _alt(words) -> str:
    return "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True))


_PRE = r"(?:₹|(?<![A-Za-z])(?:rs|inr)\.?|(?<![ऀ-ॿ])(?:रु|रू)\.?(?![ऀ-ॿ])|(?<![઀-૿])રૂ\.?(?![઀-૿]))"
_POST = r"(?:/-|(?<![A-Za-z])(?:rupee|rupay|rupai|rs\b)|रुपय|रुपए|रूपय|रूपए|रुपै|રૂપિય|રૂપીય)"
_NUM = r"\d+(?:,\d+)*(?:\.\d+)?"
_TAIL = r"[^\s\d,.;:!?।]*"            # "हजारांचा", "હજારનો": the amount word with its ending
_AMOUNT = re.compile(
    rf"(?:(?P<pre>{_PRE})\s*|(?<![\w.,]))"
    rf"(?:(?P<frac>{_alt(_FRAC_N)})\s*)?"
    rf"(?P<num>{_NUM})(?![A-Za-z])"
    rf"(?:\s*(?P<mult>{_alt(_MULT)}){_TAIL})?"
    rf"(?:\s*(?P<num2>{_NUM})\s*(?P<mult2>{_alt(_MULT)}){_TAIL})?"
    rf"(?:\s*(?P<post>{_POST}))?", re.I)
_WORD_FRAC = re.compile(rf"(?:(?P<pre>{_PRE})\s*)?(?<!\w)(?P<w>{_alt(_FRAC_W)})\s*(?P<mult>{_alt(_MULT)}){_TAIL}"
                        rf"(?:\s*(?P<post>{_POST}))?", re.I)
# What says "money" without a number in digits: left to the text call.
_MONEY_WORD = re.compile(rf"₹|{_POST}|(?<![A-Za-z])(?:thousand|hazaa?r|hajar|lakh|lac|crore)s?(?![A-Za-z])|"
                         r"हजार|लाख|करोड|कोटी|હજાર|લાખ|કરોડ", re.I)
_GROUPED = re.compile(r"^\d{1,3}(?:,\d{2})*,\d{3}$|^\d{1,3}(?:,\d{3})+$")


def _num(s: str) -> float:
    return float(s.replace(",", ""))


def _mult(word: Optional[str]) -> float:
    return _MULT[word.lower()] if word else 1.0


def line_amounts(text: str) -> tuple[list[float], bool]:
    """``(amounts in rupees read from the digits, whether amounts are also
    written in words)``. A number is an amount only next to a sign of money:
    ₹ / Rs, rupees, /-, thousand / lakh / crore in any of the languages, or
    grouping commas (4,500 or 1,19,700). Dates, times, cheque, phone and
    account numbers have none of these."""
    t = _plain(text)
    out: list[float] = []
    spans: list[tuple[int, int]] = []
    for m in _AMOUNT.finditer(t):
        g = m.groupdict()
        mult = _mult(g["mult"])
        money = g["pre"] or g["post"] or g["mult"] or g["frac"] or (_GROUPED.match(g["num"]) and _num(g["num"]) >= 1000)
        if not money:
            continue
        v = (_num(g["num"]) + (_FRAC_N[g["frac"].lower()] if g["frac"] else 0.0)) * mult
        if g["num2"]:
            more = _num(g["num2"]) * _mult(g["mult2"])
            if _mult(g["mult2"]) < mult:
                v += more                                    # "1 लाख 50 हज़ार"
            else:
                out.append(round(more, 2))
        out.append(round(v, 2))
        spans.append(m.span())
    for m in _WORD_FRAC.finditer(t):
        if any(a <= m.start() < b for a, b in spans):
            continue
        out.append(round(_FRAC_W[m.group("w").lower()] * _mult(m.group("mult")), 2))
        spans.append(m.span())
    words = any(not any(a <= m.start() < b for a, b in spans) for m in _MONEY_WORD.finditer(t))
    return out, words


def rupees(v: float) -> str:
    """``4500`` -> ``₹4,500``; ``150000`` -> ``₹1,50,000`` (Indian grouping)."""
    whole = int(round(v * 100)) // 100
    paise = int(round(v * 100)) % 100
    s = str(whole)
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        head = ",".join([head[max(0, i - 2):i] for i in range(len(head), 0, -2)][::-1])
        s = f"{head},{tail}"
    return f"₹{s}" + (f".{paise:02}" if paise else "")


# ------------------------------------------------------------------ the model

def resolve_model(model: Optional[str] = None) -> str:
    if model is None:
        from core import settings as S
        model = getattr(S, "CASE_AMOUNT_CHECK_MODEL", "") or SUPPORTED_MODELS[0]
    m = (model or "").strip().lower()
    m = m[len("models/"):] if m.startswith("models/") else m
    if m not in SUPPORTED_MODELS:
        raise AmountCallError(f"CASE_AMOUNT_CHECK_MODEL={model!r} has not been tried here "
                              f"({', '.join(SUPPORTED_MODELS)})", permanent=True)
    return m


_HEAR = (
    "This is a few seconds of a conversation recorded for an Indian legal matter, in Hindi, Marathi, Gujarati, "
    "English or a mix. Listen and write down every specific amount of money that is spoken, in the order spoken. "
    "For each: rupees = the full amount in rupees as a plain number (\"साढ़े चार हज़ार\" = 4500, \"डेढ़ लाख\" = "
    "150000, \"1 लाख 50 हज़ार\" = 150000, \"forty-five thousand\" = 45000), and words = the words as spoken. "
    "Leave out dates, times, percentages, and cheque, phone, account or other code numbers, vague amounts such as "
    "\"lakhs of rupees\", and the names of places. Write only what you hear; if you cannot make an amount out, "
    "give rupees as null. Answer in JSON: {\"amounts\": [{\"rupees\": 4500, \"words\": \"...\"}]}; no amount "
    "spoken: {\"amounts\": []}.")

_READ = (
    "Each line below is from a machine transcript of a conversation for an Indian legal matter. For each line, "
    "list every specific amount of money it states, as the full amount in rupees as a plain number (\"तीस हजार\" "
    "= 30000, \"एक लाख रुपये\" = 100000, \"ढाई लाख\" = 250000, \"₹2 लाख\" = 200000). Leave out dates, times, "
    "percentages, code numbers, vague amounts (\"लाखों रुपये\") and names of places (\"तीस हजारी कोर्ट\" is a "
    "court). Answer in JSON: {\"lines\": [{\"id\": 1, \"rupees\": [30000]}]}, one entry for every line, with an "
    "empty list when it states no amount.\n\n")


def _generate(parts: list[dict], *, model: str, api_key: str, post: Optional[Callable] = None,
              sleep: Callable[[float], None] = time.sleep) -> tuple[str, dict]:
    """One call -> ``(answer text, usage)``. Retries busy and broken calls on
    the same model; refuses an answer from another model."""
    import httpx
    post = post or httpx.post
    body = {"contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"responseMimeType": "application/json", "maxOutputTokens": 4096,
                                 "thinkingConfig": {"thinkingLevel": THINKING_LEVEL}}}
    headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
    detail = ""
    for attempt in range(len(RETRY_BACKOFF_S) + 1):
        if attempt:
            sleep(RETRY_BACKOFF_S[attempt - 1])
        try:
            r = post(ENDPOINT.format(model=model), headers=headers, json=body, timeout=CALL_TIMEOUT_S)
        except httpx.HTTPError as e:
            detail = type(e).__name__               # its text can hold the URL; the name is enough
            continue
        if r.status_code == 429 or r.status_code >= 500:
            detail = f"http {r.status_code}"
            continue
        if r.status_code != 200:
            raise AmountCallError(f"http {r.status_code}", permanent=True)
        answer = r.json()
        served = str(answer.get("modelVersion") or "").lower().removeprefix("models/")
        if served != model:
            raise AmountCallError(f"asked for {model}, answered by {served or 'an unnamed model'}", permanent=True)
        cand = (answer.get("candidates") or [{}])[0]
        if cand.get("finishReason") != "STOP":
            detail = f"finish {cand.get('finishReason')}"
            continue
        text = "".join(p.get("text") or "" for p in (cand.get("content") or {}).get("parts") or []
                       if not p.get("thought"))
        u = answer.get("usageMetadata") or {}
        return text, {"input": int(u.get("promptTokenCount") or 0),
                      "output": int(u.get("candidatesTokenCount") or 0) + int(u.get("thoughtsTokenCount") or 0)}
    raise AmountCallError(detail or "no answer")


def _number(x: Any) -> Optional[float]:
    if isinstance(x, bool) or x is None:
        return None
    if isinstance(x, (int, float)):
        return round(float(x), 2)
    try:
        return round(float(re.sub(r"[₹,\s]", "", unicodedata.normalize("NFKC", str(x)))), 2)
    except ValueError:
        return None


def hear_amounts(mp3: bytes, *, model: str, api_key: str, post: Optional[Callable] = None,
                 sleep: Callable[[float], None] = time.sleep) -> tuple[list[float], dict]:
    """The amounts another model hears in a clip. It gets the sound only."""
    parts = [{"inlineData": {"mimeType": "audio/mp3", "data": base64.b64encode(mp3).decode("ascii")}},
             {"text": _HEAR}]
    items, usage = _ask(parts, "amounts", model=model, api_key=api_key, post=post, sleep=sleep)
    out = [_number(x.get("rupees") if isinstance(x, dict) else x) for x in items]
    return [v for v in out if v is not None], usage


def _ask(parts: list[dict], key: str, **kw) -> tuple[list, dict]:
    """``_generate`` and the list under ``key`` in its JSON answer. An answer
    that is not that shape is asked for again (2 of 91 lines in the first real
    run came back malformed once and fine the second time)."""
    usage = {"input": 0, "output": 0}
    why = ""
    for _ in range(PARSE_ATTEMPTS):
        text, u = _generate(parts, **kw)
        for k in usage:
            usage[k] += u.get(k, 0)
        try:
            got = json.loads(text)
        except ValueError:
            why = "answer is not JSON"
            continue
        items = got.get(key) if isinstance(got, dict) else got
        if isinstance(items, list):
            return items, usage
        why = f"answer has no list of {key}"
    raise AmountCallError(why)


def read_written_amounts(texts: list[str], *, model: str, api_key: str, post: Optional[Callable] = None,
                         sleep: Callable[[float], None] = time.sleep) -> tuple[list[Optional[list[float]]], dict]:
    """Amounts in the words of each line, read by a text-only call (no sound).
    ``None`` for a line the answer leaves out."""
    lines = "\n".join(f"{i + 1}. {t}" for i, t in enumerate(texts))
    items, usage = _ask([{"text": _READ + lines}], "lines", model=model, api_key=api_key, post=post, sleep=sleep)
    got: dict[int, list[float]] = {}
    for x in items:
        if isinstance(x, dict) and isinstance(x.get("rupees"), list):
            try:
                got[int(x.get("id"))] = [v for v in map(_number, x["rupees"]) if v is not None]
            except (TypeError, ValueError):
                continue
    return [got.get(i + 1) for i in range(len(texts))], usage


# -------------------------------------------------------------- the check

def compare(first: list[float], second: list[float]) -> str:
    """Every amount of the first reading must be heard again. More heard is
    fine: the clip has a second of the lines either side."""
    heard = set(second)
    return SAME if all(v in heard for v in first) else DIFFERS


def check_amounts(rows: list[dict], clip: Callable[[float, float], bytes], *, doc_id: str = "",
                  model: Optional[str] = None, api_key: Optional[str] = None, parallel: int = 4,
                  hear: Optional[Callable] = None, read_words: Optional[Callable] = None) -> dict:
    """Adds ``amount_check = {status, first, second}`` to every row that names
    an amount and returns what was done. ``clip(start, end)`` gives the MP3 of
    those seconds; ``hear(mp3)`` and ``read_words(texts)`` replace the model
    calls in tests. Never raises: what could not be checked is marked so."""
    t0 = time.monotonic()
    usage = {"input": 0, "output": 0}
    try:
        model = resolve_model(model)
        failed_setup = ""
    except AmountCallError as e:
        failed_setup = str(e)
    if api_key is None:
        from core import settings as S
        api_key = str(getattr(S, "GOOGLE_API_KEY", "") or "")
    hear = hear or (lambda mp3: hear_amounts(mp3, model=model, api_key=api_key))
    read_words = read_words or (lambda texts: read_written_amounts(texts, model=model, api_key=api_key))

    def add(u: dict) -> None:
        for k in usage:
            usage[k] += int(u.get(k) or 0)

    first: dict[int, Optional[list[float]]] = {}
    in_words: list[int] = []
    for i, r in enumerate(rows):
        values, words = line_amounts(r["text"])
        if words:
            in_words.append(i)
        elif values:
            first[i] = values
    if in_words and not failed_setup:
        for k in range(0, len(in_words), TEXT_BATCH):
            batch = in_words[k:k + TEXT_BATCH]
            try:
                got, u = read_words([rows[i]["text"] for i in batch])
                add(u)
            except AmountCallError as e:
                log.warning("Amounts in words not read", doc=doc_id[:8], lines=len(batch), error=str(e)[:80])
                got = [None] * len(batch)
            for i, values in zip(batch, got):
                if values is None:
                    first[i] = None                 # not read: cannot be checked, so it is marked
                elif values:
                    first[i] = values
    elif in_words:
        for i in in_words:
            first[i] = None

    def one(i: int) -> tuple[int, Optional[list[float]]]:
        if failed_setup or first[i] is None:
            return i, None
        r = rows[i]
        try:
            heard, u = hear(clip(max(0.0, float(r["start"]) - PAD_S), float(r["end"]) + PAD_S))
            add(u)
            return i, heard
        except AmountCallError as e:
            log.warning("Second listening failed", doc=doc_id[:8], line=i + 1, error=str(e)[:80])
            return i, None
        except Exception as e:                      # noqa: BLE001 - one line must not lose the recording
            log.warning("Second listening failed", doc=doc_id[:8], error=type(e).__name__)
            return i, None

    with ThreadPoolExecutor(max_workers=max(1, int(parallel)), thread_name_prefix="case-amounts") as ex:
        heard_by_row = dict(ex.map(one, sorted(first)))
    counts = {SAME: 0, DIFFERS: 0, NOT_CHECKED: 0}
    for i in sorted(first):
        values, heard = first[i], heard_by_row.get(i)
        status = NOT_CHECKED if values is None or heard is None else compare(values, heard)
        counts[status] += 1
        rows[i]["amount_check"] = {"status": status, "first": values or [], "second": heard or []}
    usd = 0.0
    if not failed_setup and (usage["input"] or usage["output"]):
        from core.token_tracker import _estimate_cost_usd
        usd = round(_estimate_cost_usd(model, usage["input"], usage["output"]), 6)
    if failed_setup and first:
        log.warning("Second listening not set up; amounts marked", doc=doc_id[:8], lines=len(first),
                    error=failed_setup[:120])
    log.info("Amounts heard again", doc=doc_id[:8], lines=len(first), in_words=len(in_words), same=counts[SAME],
             differs=counts[DIFFERS], not_checked=counts[NOT_CHECKED], usd=usd,
             ms=int((time.monotonic() - t0) * 1000))
    return {"lines": len(first), "differs": counts[DIFFERS], "not_checked": counts[NOT_CHECKED],
            "model": None if failed_setup else model, "usage": usage, "usd": usd}


def mark(check: Optional[dict]) -> Optional[dict]:
    """What the screen gets for one line: ``None`` for a line with no amount."""
    if not check:
        return None
    status = check.get("status")
    return {"status": status, "note": CHECK_THIS if status in FLAGGED else "",
            "second_listening": [rupees(v) for v in check.get("second") or []]}


def flag_text(check: dict, where: str) -> str:
    """The brief's flag for an item that cites a marked line."""
    heard = ", ".join(rupees(v) for v in check.get("second") or [])
    if check.get("status") == NOT_CHECKED:
        return f"{CHECK_THIS}: {where} could not be listened to a second time."
    if not heard:
        return f"{CHECK_THIS}: a second listening of {where} heard no amount."
    return f"{CHECK_THIS}: a second listening of {where} heard {heard}."


__all__ = ["CHECK_THIS", "DIFFERS", "FLAGGED", "NOT_CHECKED", "SAME", "SUPPORTED_MODELS", "AmountCallError",
           "check_amounts", "compare", "flag_text", "hear_amounts", "line_amounts", "mark",
           "read_written_amounts", "resolve_model", "rupees"]
