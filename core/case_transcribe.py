"""Recordings into text: who said what, and when.

``extract_recording(path, ext, doc_id)`` is the audio and video branch of
``core.case_extract.extract_document`` and runs in the same killable child
process:

    decode the sound track (PyAV, no ffmpeg program needed) to 16 kHz mono
      -> no sound track / nothing but silence / longer than the cap: refused
      -> parts of at most 14 minutes, each sharing 2 minutes with the next
      -> one call per part to CASE_TRANSCRIBE_MODEL (word times + speakers)
      -> parts joined: the shared minutes say which voice is which
      -> one sidecar line per turn, numbered, with start, end and speaker
      -> every line that names an amount heard again by another model
         (core/case_amounts.py); a disagreement is marked, never corrected

Why parts: the model separates speakers only in audio of up to 15 minutes and
numbers them afresh in every call. In the two shared minutes both calls heard
the same words, so the labels are matched by time, in code. A voice that is
silent in those minutes cannot be matched and gets a new label
(``labels_may_repeat``): one person under two labels is a nuisance, two people
under one label would be wrong.

What the text is not: proof of who is speaking. Voices are "Speaker 1 / 2"
until the advocate names them (switch ``f3_speaker_naming``).

Sound that no words came back for is never dropped in silence: it becomes a
line of its own (``UNHEARD``), so nobody reads the transcript as complete.

Privacy: the request carries ``store: false``, so Google keeps no copy of the
interaction, and the audio goes inline, so nothing is left in its Files store.
Plain REST on purpose: the servers' SDK version does not matter.

Same discipline as the brief's call: one model, never another one quietly
(``model`` in the answer is checked), transient errors retried on it.

Logging rule: ids, counts, seconds, cost. Never a word of what was said.
"""
from __future__ import annotations

import base64
import io
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Optional

from core.case_extract import ExtractError, Line
from core.logger import get_logger

log = get_logger("CaseTranscribe")

RATE = 16_000                         # what the model listens at
PART_S = 14 * 60                      # one call; the model's limit with speakers is 15 minutes
OVERLAP_S = 2 * 60                    # shared with the next part
TAIL_S = 50                           # a last bit shorter than this joins the part before it
MP3_BITRATE = 64_000                  # 14 min is about 7 MB, 9 MB as base64; the request limit is 20 MB

TURN_MAX_S = 20.0                     # a long turn is cut at a sentence end after this, so a cite is never far off ...
TURN_MAX_CHARS = 400                  # ... or after this; at twice as much it is cut anywhere
TURN_PAUSE_S = 4.0                    # the same voice after a pause this long starts a new line
SENTENCE_END = ("।", "॥", ".", "?", "!")

HOLE_MIN_S, HOLE_MAX_S = 0.5, 600.0   # a gap in the sound track; a longer one is a broken clock, not a gap
SILENCE_PEAK = 200                    # of 32767: below this the whole file is silence
LOUD_RMS = 250                        # a second this loud has something in it
UNHEARD_MIN_S = 30                    # loud this long without one word: say so
UNHEARD_SHARE = 0.6                   # ... when at least this share of it is loud
UNHEARD = "[Sound here, but no words were written down]"

LINK_MIN_S = 1.0                      # two labels are the same voice only if they agree for this long

ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/interactions"
# Run and measured on Hindi, Marathi, Gujarati and mixed speech (16 Dec 2026).
# A new name needs the same before it is used.
SUPPORTED_MODELS = ("gemini-transcribe-1",)
RETRY_BACKOFF_S = (5.0, 20.0, 45.0)
CALL_TIMEOUT_S = 600.0


@dataclass
class Word:
    text: str
    start: float
    end: float
    speaker: str = ""                 # label inside one call, then S1, S2 ... after joining
    lang: str = ""


# ------------------------------------------------------------------ the sound

def decode_audio(path: str, raw_path: str, *, max_s: float) -> float:
    """First sound track of any audio or video file as 16 kHz mono 16-bit PCM
    in ``raw_path``. Returns seconds. Streams, so a 1 GB video is fine. A hole
    in the sound (voice notes leave silence out) is written as silence, so a
    time in the transcript is the time the player shows."""
    import av
    from av.error import FFmpegError

    limit = int(max_s * RATE)
    n = 0
    try:
        with av.open(path) as c, open(raw_path, "wb") as out:
            if not c.streams.audio:
                raise ExtractError("no_audio_track", permanent=True)
            if c.duration and c.duration / 1_000_000 > 2 * max_s:    # the header may be a guess: refuse the clear cases
                raise ExtractError("recording_too_long", f"{int(c.duration / 60_000_000)} min", permanent=True)
            stream = c.streams.audio[0]
            zero = (c.start_time or 0) / 1_000_000

            def resampler():
                return av.AudioResampler(format="s16", layout="mono", rate=RATE)

            def put(frames) -> None:
                nonlocal n
                for f in frames:
                    a = f.to_ndarray().reshape(-1)
                    out.write(a.tobytes())
                    n += a.size
                if n > limit:
                    raise ExtractError("recording_too_long", f"over {int(max_s / 60)} min", permanent=True)

            rs = resampler()
            for packet in c.demux(stream):
                try:
                    frames = packet.decode()
                except FFmpegError:                 # one damaged packet must not lose the rest
                    continue
                for frame in frames:
                    hole = (frame.time - zero - n / RATE) if frame.time is not None else 0.0
                    if HOLE_MIN_S < hole < HOLE_MAX_S:
                        put(rs.resample(None))
                        rs = resampler()
                        pad = int(hole * RATE)
                        out.write(bytes(2 * pad))
                        n += pad
                    try:
                        got = rs.resample(frame)
                    except ValueError:              # the track changed its format half way
                        put(rs.resample(None))
                        rs = resampler()
                        got = rs.resample(frame)
                    put(got)
            put(rs.resample(None))
    except ExtractError:
        raise
    except FFmpegError as e:
        raise ExtractError("corrupt_file", type(e).__name__, permanent=True) from e
    if n < RATE // 5:
        raise ExtractError("corrupt_file", "no sound could be decoded", permanent=True)
    return n / RATE


def plan_parts(duration_s: float, part_s: float = PART_S, overlap_s: float = OVERLAP_S) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    start = 0.0
    while True:
        end = start + part_s
        if end + TAIL_S >= duration_s:
            out.append((start, duration_s))
            return out
        out.append((start, end))
        start = end - overlap_s


def to_mp3(samples) -> bytes:
    import av
    buf = io.BytesIO()
    with av.open(buf, "w", format="mp3") as c:
        s = c.add_stream("libmp3lame", rate=RATE)
        s.codec_context.layout = "mono"
        s.codec_context.bit_rate = MP3_BITRATE
        step = RATE * 10
        for i in range(0, len(samples), step):
            f = av.AudioFrame.from_ndarray(samples[i:i + step].reshape(1, -1), format="s16p", layout="mono")
            f.sample_rate = RATE
            f.pts = i
            for p in s.encode(f):
                c.mux(p)
        for p in s.encode(None):
            c.mux(p)
    return buf.getvalue()


def loudness(raw_path: str) -> tuple[list[float], int]:
    """``(RMS of every second, loudest sample of all)`` of a ``decode_audio``
    file, a second at a time: three hours of sound must not be loaded at once."""
    import numpy as np
    rms, peak = [], 0
    with open(raw_path, "rb") as f:
        while chunk := f.read(2 * RATE):
            x = np.frombuffer(chunk, "<i2").astype("float64")
            rms.append(float(np.sqrt(np.mean(x * x))))
            peak = max(peak, int(np.max(np.abs(x))))
    return rms, peak


# ------------------------------------------------------------------ the model

def resolve_model(model: Optional[str] = None) -> str:
    if model is None:
        from core import settings as S
        model = S.CASE_TRANSCRIBE_MODEL
    m = (model or "").strip().lower()
    m = m[len("models/"):] if m.startswith("models/") else m
    if m not in SUPPORTED_MODELS:
        raise ExtractError("transcribe_model", f"CASE_TRANSCRIBE_MODEL={model!r} has not been tried here "
                                               f"({', '.join(SUPPORTED_MODELS)})", permanent=True)
    return m


def request_body(mp3: bytes, model: str) -> dict:
    return {
        "model": model,
        "store": False,               # Google keeps no copy of the request or the answer
        "input": [{"type": "audio", "data": base64.b64encode(mp3).decode("ascii"), "mime_type": "audio/mp3"}],
        "generation_config": {"transcription_config": {"mode": {
            "type": "verbatim",       # what was said, not a tidied version
            "diarization_mode": "speaker", "timestamp_granularities": ["word"]}}},
    }


def _secs(v: Any) -> Optional[float]:
    try:
        return float(str(v).rstrip("s"))
    except (TypeError, ValueError):
        return None


def parse_words(answer: dict) -> list[Word]:
    """The words of one answer. No ``steps`` at all is how the model says that
    nobody spoke. Text without word times cannot be cited: an error."""
    words: list[Word] = []
    text = False
    for step in answer.get("steps") or []:
        for part in step.get("content") or []:
            text = text or bool((part.get("text") or "").strip())
            for a in part.get("annotations") or []:
                if a.get("type") != "word_info" or not (a.get("text") or "").strip():
                    continue
                s, e = _secs(a.get("start_offset")), _secs(a.get("end_offset"))
                if s is None:
                    continue
                words.append(Word(a["text"].strip(), s, max(s, e if e is not None else s),
                                  str(a.get("speaker") or ""), str(a.get("language_code") or "")))
    if text and not words:
        raise ExtractError("transcribe_error", "text without word times", permanent=False)
    words.sort(key=lambda w: (w.start, w.end))
    if not any(w.speaker for w in words):           # no labels at all: the model heard one voice
        for w in words:
            w.speaker = "one"
    return words


def call_model(mp3: bytes, *, model: str, api_key: str, post: Optional[Callable] = None,
               sleep: Callable[[float], None] = time.sleep) -> tuple[list[Word], dict]:
    """One part -> ``(words, usage)``. ``post(url, headers=, json=, timeout=)``
    is ``httpx.post`` unless a test passes its own."""
    import httpx
    post = post or httpx.post
    headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
    body = request_body(mp3, model)
    detail = ""
    for attempt in range(len(RETRY_BACKOFF_S) + 1):
        if attempt:
            sleep(RETRY_BACKOFF_S[attempt - 1])
        try:
            r = post(ENDPOINT, headers=headers, json=body, timeout=CALL_TIMEOUT_S)
        except httpx.HTTPError as e:
            detail = type(e).__name__               # its text can hold the URL; the name is enough
            log.warning("Transcription call failed; retrying", attempt=attempt + 1, error=detail)
            continue
        if r.status_code == 429 or r.status_code >= 500:
            detail = f"http {r.status_code}"
            log.warning("Transcription call refused for now; retrying", attempt=attempt + 1, status=r.status_code)
            continue
        if r.status_code != 200:                    # wrong key, wrong model, bad request: same answer every time
            raise ExtractError("transcribe_model", f"http {r.status_code}", permanent=True)
        answer = r.json()
        served = str(answer.get("model") or model).lower().removeprefix("models/")
        if served != model:
            raise ExtractError("transcribe_model", f"asked for {model}, answered by {served}", permanent=True)
        if answer.get("status") not in (None, "completed"):
            detail = f"status {answer.get('status')}"
            continue
        u = answer.get("usage") or {}
        return parse_words(answer), {"input": int(u.get("total_input_tokens") or 0),
                                     "output": int(u.get("total_output_tokens") or 0)}
    raise ExtractError("transcribe_error", detail or "no answer", permanent=False)


# ------------------------------------------------------------- joining parts

def _shared_seconds(a: list[Word], b: list[Word], lo: float, hi: float) -> dict[tuple[str, str], float]:
    """Seconds for which a label of ``a`` and a label of ``b`` speak together
    inside [lo, hi]: the same audio, heard by two calls."""
    out: dict[tuple[str, str], float] = {}
    aa = [w for w in a if w.end > lo and w.start < hi and w.speaker]
    bb = [w for w in b if w.end > lo and w.start < hi and w.speaker]
    j = 0
    for x in aa:
        while j < len(bb) and bb[j].end <= x.start:
            j += 1
        k = j
        while k < len(bb) and bb[k].start < x.end:
            both = min(x.end, bb[k].end) - max(x.start, bb[k].start)
            if both > 0:
                key = (x.speaker, bb[k].speaker)
                out[key] = out.get(key, 0.0) + both
            k += 1
    return out


def _cut_point(words: list[Word], lo: float, hi: float) -> float:
    """Where one part hands over to the next: the longest pause near the middle
    of the shared minutes, so no word is cut in two."""
    mid, best, at = (lo + hi) / 2, 0.0, (lo + hi) / 2
    third = (hi - lo) / 3
    near = [w for w in words if lo + third <= w.start <= hi - third]
    for x, y in zip(near, near[1:]):
        if y.start - x.end > best:
            best, at = y.start - x.end, (x.end + y.start) / 2
    return at if best > 0 else mid


def join_parts(parts: list[tuple[tuple[float, float], list[Word]]]) -> tuple[list[Word], bool]:
    """Parts (with word times counted from each part's start) -> one list with
    times from the start of the recording and labels S1, S2 ... in order of
    appearance. The flag is true when a voice of a later part could not be
    matched, so one person may have two labels."""
    out: list[Word] = []
    unmatched: set[str] = set()
    fresh = 0
    prev_abs: list[Word] = []
    prev_end = 0.0
    for i, ((start, end), words) in enumerate(parts):
        cur = [Word(w.text, w.start + start, w.end + start, w.speaker, w.lang) for w in words]
        names: dict[str, str] = {}
        if i:
            shared = sorted(_shared_seconds(prev_abs, cur, start, prev_end).items(), key=lambda kv: -kv[1])
            taken: set[str] = set()
            for (known, label), secs in shared:
                if secs >= LINK_MIN_S and label not in names and known not in taken:
                    names[label] = known
                    taken.add(known)
        for w in cur:
            if w.speaker and w.speaker not in names:
                fresh += 1
                names[w.speaker] = f"v{fresh}"
                if i:
                    unmatched.add(f"v{fresh}")
            w.speaker = names.get(w.speaker, "")
        if i:
            cut = _cut_point(prev_abs or cur, start, prev_end)
            out = [w for w in out if (w.start + w.end) / 2 < cut] + [w for w in cur if (w.start + w.end) / 2 >= cut]
        else:
            out = list(cur)
        prev_abs, prev_end = cur, end
    order: dict[str, str] = {}
    for w in out:
        if w.speaker:
            w.speaker = order.setdefault(w.speaker, f"S{len(order) + 1}")
    return out, len(order) > 1 and any(v in unmatched for v in order)


# ---------------------------------------------------------------------- lines

def to_turns(words: list[Word]) -> list[dict]:
    """Consecutive words of one voice; long turns are cut at a sentence end."""
    out: list[dict] = []
    cur: list[Word] = []

    def flush() -> None:
        if cur:
            out.append({"start": round(cur[0].start, 2), "end": round(cur[-1].end, 2), "speaker": cur[0].speaker,
                        "text": " ".join(w.text for w in cur)})
            cur.clear()

    for w in words:
        if cur:
            size = max((cur[-1].end - cur[0].start) / TURN_MAX_S, sum(len(x.text) + 1 for x in cur) / TURN_MAX_CHARS)
            if (w.speaker != cur[0].speaker or w.start - cur[-1].end >= TURN_PAUSE_S
                    or (size >= 1 and cur[-1].text.endswith(SENTENCE_END)) or size >= 2):
                flush()
        cur.append(w)
    flush()
    return out


def unheard_spans(words: list[Word], loud: list[float]) -> list[tuple[float, float]]:
    """Stretches with plenty of sound and not one word."""
    total = float(len(loud))
    edges = [0.0] + [t for w in words for t in (w.start, w.end)] + [total]
    out = []
    for a, b in zip(edges[::2], edges[1::2]):
        lo, hi = int(a) + 1, int(b)
        if hi - lo < UNHEARD_MIN_S:
            continue
        if sum(1 for x in loud[lo:hi] if x >= LOUD_RMS) >= UNHEARD_SHARE * (hi - lo):
            out.append((float(lo), float(hi)))
    return out


def clock(seconds: float) -> str:
    """``4:07`` or ``1:02:09``: how a place in a recording is written."""
    s = int(seconds)
    h, m, s = s // 3600, s % 3600 // 60, s % 60
    return f"{h}:{m:02}:{s:02}" if h else f"{m}:{s:02}"


def speaker_label(speaker_id: Optional[str]) -> str:
    """``S2`` -> ``Speaker 2``; nothing for a line nobody was heard on."""
    s = speaker_id or ""
    return f"Speaker {s[1:]}" if s[:1] == "S" and s[1:].isdigit() else ""


def recording_notes(recording: dict, ext: str) -> list[str]:
    """What a reader must know before relying on the words."""
    from core.case_sniff import canonical_mime
    out = ["Written down by a machine from the sound: check the words, the amounts and who is speaking against the recording."]
    if canonical_mime(ext).startswith("video/"):
        out.append("Only the sound was read; the picture was not looked at.")
    if recording.get("labels_may_repeat"):
        out.append("One person may appear under two speaker numbers.")
    if recording.get("unheard_s"):
        out.append(f"{clock(recording['unheard_s'])} of sound has no words written down; those places are marked.")
    return out


def recordings_on() -> bool:
    """Recordings are read only when the switch is on and the advocate's rule
    allows a provider outside India."""
    from core import settings as S
    from core.case_rules import load_rules
    return bool(getattr(S, "CASE_RECORDINGS_ENABLED", False)) and \
        not load_rules().provisional_enabled("h3_recordings_india_only")


def max_minutes() -> int:
    from core import settings as S
    return max(1, int(getattr(S, "CASE_RECORDING_MAX_MINUTES", 180)))


# ----------------------------------------------------------------- the branch

def extract_recording(path: str, ext: str, doc_id: str, *, call: Optional[Callable] = None,
                      hear: Optional[Callable] = None) -> dict:
    """One recording -> the same result shape as ``extract_document`` plus
    ``recording`` (length, speakers, languages, amounts to check). ``call(mp3)
    -> (words, usage)`` and ``hear(mp3) -> (amounts, usage)`` replace the
    models in tests."""
    import numpy as np
    from core import settings as S
    from core.case_amounts import check_amounts

    t0 = time.monotonic()
    model = resolve_model()
    if call is None:
        key = str(S.GOOGLE_API_KEY)

        def call(mp3: bytes):
            return call_model(mp3, model=model, api_key=key)

    raw = f"{path}.pcm"
    try:
        duration = decode_audio(path, raw, max_s=max_minutes() * 60.0)
        loud, peak = loudness(raw)
        if peak < SILENCE_PEAK:
            raise ExtractError("no_speech", "silence", permanent=True)
        spans = plan_parts(duration)

        def one(span: tuple[float, float]):
            a, b = int(span[0] * RATE), int(span[1] * RATE)
            return call(to_mp3(np.fromfile(raw, "<i2", count=b - a, offset=2 * a)))

        with ThreadPoolExecutor(max_workers=max(1, int(S.CASE_TRANSCRIBE_PARALLEL)),
                                thread_name_prefix="case-asr") as ex:
            answers = list(ex.map(one, spans))

        words, unsure = join_parts([(span, w) for span, (w, _) in zip(spans, answers)])
        if not words:
            raise ExtractError("no_speech", "no words heard", permanent=True)
        unheard = unheard_spans(words, loud)
        rows = to_turns(words) + [{"start": a, "end": b, "speaker": "", "text": UNHEARD} for a, b in unheard]
        rows.sort(key=lambda r: r["start"])

        def clip(lo: float, hi: float) -> bytes:
            a, b = int(lo * RATE), int(min(hi, duration) * RATE)
            return to_mp3(np.fromfile(raw, "<i2", count=max(0, b - a), offset=2 * a))

        # Every line that names an amount is heard again (core/case_amounts.py), from the sound, before it goes.
        amounts = check_amounts(rows, clip, doc_id=doc_id, parallel=int(S.CASE_TRANSCRIBE_PARALLEL),
                                **({"hear": hear} if hear else {}))
    finally:
        try:
            os.remove(raw)
        except OSError:
            pass

    lines = [Line("segment", i + 1, i, r["text"], "asr", None, len(r["text"]), start=r["start"], end=r["end"],
                  speaker=r["speaker"], amount_check=r.get("amount_check")) for i, r in enumerate(rows)]

    speakers: dict[str, dict] = {}
    for r in rows:
        if r["speaker"]:
            sp = speakers.setdefault(r["speaker"], {"id": r["speaker"], "label": speaker_label(r["speaker"]),
                                                    "name": "", "first_at": r["start"], "seconds": 0.0})
            sp["seconds"] = round(sp["seconds"] + r["end"] - r["start"], 1)
    talk: dict[str, float] = {}
    for w in words:
        if w.lang:
            talk[w.lang] = talk.get(w.lang, 0.0) + (w.end - w.start)
    tokens = {k: sum(u.get(k, 0) for _, u in answers) for k in ("input", "output")}
    from core.token_tracker import _estimate_cost_usd
    usd = round(_estimate_cost_usd(model, tokens["input"], tokens["output"]) + amounts["usd"], 6)
    to_check = amounts["differs"] + amounts["not_checked"]
    log.info("Recording transcribed", doc=doc_id[:8], ext=ext, seconds=int(duration), parts=len(spans),
             words=len(words), lines=len(lines), speakers=len(speakers), unheard=len(unheard),
             amount_lines=amounts["lines"], amounts_to_check=to_check, usd=usd, ms=int((time.monotonic() - t0) * 1000))
    return {
        "lines": lines, "extractor": "asr", "page_count": None,
        "recording": {
            "duration_s": int(round(duration)), "speakers": list(speakers.values()),
            "languages": [k for k, v in sorted(talk.items(), key=lambda kv: -kv[1]) if v >= 0.05 * sum(talk.values())],
            "labels_may_repeat": unsure, "unheard_s": int(sum(b - a for a, b in unheard)),
            "amounts_to_check": to_check,
            "parts": len(spans), "model": model, "usage": tokens, "usd": usd, "second_listening": amounts,
        },
    }


__all__ = ["SUPPORTED_MODELS", "UNHEARD", "Word", "call_model", "clock", "decode_audio", "extract_recording",
           "join_parts", "max_minutes", "parse_words", "plan_parts", "recording_notes", "recordings_on", "request_body", "resolve_model",
           "speaker_label", "to_mp3", "to_turns", "unheard_spans"]
