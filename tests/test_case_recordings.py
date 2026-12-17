"""Recordings: core/case_transcribe.py, the routes around it and what the brief
does with the result. The sound is made here (tones, never speech) and the model
is a fake that returns made-up words, so nothing leaves the machine. The SQL is
at the end and needs TEST_POSTGRES_URL like the other store tests."""
from __future__ import annotations

import io
import json
import logging
import time
import uuid
import wave
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import httpx
import numpy as np
import pytest

from core import case_amounts as ca
from core import case_transcribe as ct
from core import settings as _settings
from core.case_brief import generate_brief
from core.case_brief_filter import apply_filter
from core.case_brief_llm import BriefLLMResult
from core.case_brief_prompt import build_pack, render_pack
from core.case_brief_schema import BriefDraft
from core.case_extract import ExtractError, extract_document
from core.case_ingest import parse_sidecar, sidecar_bytes
from core.case_playbook import load_playbook
from core.case_rules import load_rules
from core.case_s3 import meta_key, raw_key, text_key
from tests.case_support import FakeCaseS3, FakeCaseStore, auth_headers, enable_feature, make_client
from tests.test_case_store_pg import URL, run, schema_name, store as pg_store  # noqa: F401  (fixtures)
from workers.case_worker import CaseWorker

U1 = auth_headers("u1")
W = ct.Word


def tone(seconds: float, level: int = 6000, rate: int = 16_000) -> np.ndarray:
    t = np.arange(int(seconds * rate)) / rate
    return (np.sin(2 * np.pi * 220 * t) * level).astype("<i2")


def wav(*pieces: np.ndarray, rate: int = 16_000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(np.concatenate(pieces).tobytes())
    return buf.getvalue()


def talk(*turns: tuple[float, float, str, str]) -> list[W]:
    """(start, end, speaker, words) -> evenly spread words."""
    out = []
    for start, end, who, text in turns:
        ws = text.split()
        step = (end - start) / len(ws)
        out += [W(w, start + i * step, start + (i + 1) * step, who, "hi") for i, w in enumerate(ws)]
    return out


CALL = talk((0.5, 3.0, "spk:1", "Cheque kab diya tha?"), (3.2, 8.0, "spk:0", "12 June 2026 ko 4,50,000 ka cheque diya."))
USAGE = {"input": 250, "output": 40}


@pytest.fixture
def on(monkeypatch):
    enable_feature(monkeypatch)
    monkeypatch.setattr(_settings, "CASE_RECORDINGS_ENABLED", True, raising=False)
    monkeypatch.setattr(_settings, "CASE_TRANSCRIBE_MODEL", "gemini-transcribe-1", raising=False)
    monkeypatch.setattr(_settings, "CASE_RECORDING_MAX_MINUTES", 180, raising=False)
    calls = []

    def fake(mp3, **kw):
        calls.append(mp3)
        return [W(w.text, w.start, w.end, w.speaker, w.lang) for w in CALL], dict(USAGE)
    monkeypatch.setattr(ct, "call_model", fake)
    monkeypatch.setattr(ca, "hear_amounts", lambda mp3, **kw: (list(HEARD_AGAIN), {"input": 90, "output": 20}))
    return calls


HEARD_AGAIN = [450000.0]        # what the second listening hears in CALL's money line, unless a test says otherwise


# ------------------------------------------------------------------ parts

def test_parts_cover_everything_stay_under_the_limit_and_overlap():
    assert ct.plan_parts(59) == [(0.0, 59)]
    assert len(ct.plan_parts(ct.PART_S + ct.TAIL_S)) == 1          # a short tail does not become a part of its own
    for total in (900, 2884, 3 * 3600):
        parts = ct.plan_parts(total)
        assert parts[0][0] == 0 and parts[-1][1] == total
        assert all(b - a < 15 * 60 for a, b in parts)              # the model separates voices up to 15 minutes
        assert all(x[1] - y[0] == ct.OVERLAP_S for x, y in zip(parts, parts[1:]))


def _meeting(total: float) -> list[W]:
    """Two voices in turns of ten seconds, one word a second, all different."""
    return [W(f"w{i}", i + 0.1, i + 0.8, "A" if (i // 10) % 2 else "B", "hi") for i in range(int(total))]


def _cut(words, span, names):
    a, b = span
    return [W(w.text, w.start - a, w.end - a, names[w.speaker], w.lang) for w in words if w.start >= a and w.end <= b]


def test_joined_parts_lose_no_word_repeat_none_and_keep_each_voice():
    total = 2 * ct.PART_S
    words = _meeting(total)
    spans = ct.plan_parts(total)
    # every call numbers the voices its own way
    per_call = [{"A": "spk:0", "B": "spk:1"}, {"A": "spk:1", "B": "spk:0"}, {"A": "spk:5", "B": "spk:3"}]
    out, unsure = ct.join_parts([(sp, _cut(words, sp, per_call[i % 3])) for i, sp in enumerate(spans)])
    assert [w.text for w in out] == [w.text for w in words]
    assert [round(w.start, 1) for w in out] == [round(w.start, 1) for w in words]        # times from the start
    assert {(w.speaker, x.speaker) for w, x in zip(out, words)} == {("S1", "B"), ("S2", "A")}     # S1 spoke first
    assert unsure is False


def test_a_voice_that_cannot_be_matched_gets_a_new_label_and_is_said_so():
    total = ct.PART_S + 600
    a, b = ct.plan_parts(total)
    first = talk((10, 20, "spk:0", "one two three"), (b[0] + 10, b[0] + 30, "spk:0", "four five six"))
    second = talk((10, 30, "spk:0", "four five six"), (400, 420, "spk:1", "seven eight nine"))
    out, unsure = ct.join_parts([(a, first), (b, second)])
    assert [(w.text, w.speaker) for w in out][-3:] == [("seven", "S2"), ("eight", "S2"), ("nine", "S2")]
    assert unsure is True                                      # perhaps someone from the first part: the screen says so
    one, unsure = ct.join_parts([(a, first), (b, second[:3])])
    assert {w.speaker for w in one} == {"S1"} and unsure is False


def test_two_voices_of_one_call_never_fall_on_the_same_label():
    a, b = ct.plan_parts(ct.PART_S + 600)
    first = talk((b[0] + 5, b[0] + 60, "spk:0", "a b c d e f g h"))
    second = talk((5, 40, "spk:0", "a b c d e"), (40, 60, "spk:1", "f g h"))
    tail, _ = ct.join_parts([(a, first), (b, second + talk((200, 210, "spk:0", "x y"), (210, 220, "spk:1", "z q")))])
    by = {w.text: w.speaker for w in tail}
    assert by["x"] == by["y"] != by["z"] == by["q"]


# ---------------------------------------------------------------- the answer

def _answer(words, **over) -> dict:
    ann = [{"type": "word_info", "text": w.text, "start_offset": f"{w.start:.3f}s", "end_offset": f"{w.end:.3f}s",
            **({"speaker": w.speaker} if w.speaker else {}), "language_code": w.lang} for w in words]
    return {"status": "completed", "model": "gemini-transcribe-1",
            "usage": {"total_input_tokens": 250, "total_output_tokens": 40},
            "steps": [{"content": [{"type": "text", "text": " ".join(w.text for w in words), "annotations": ann}]}],
            **over}


def test_words_are_read_with_times_and_voices():
    ws = ct.parse_words(_answer(CALL))
    assert [w.text for w in ws] == [w.text for w in CALL]
    assert ws[0].speaker == "spk:1" and ws[0].start == 0.5 and ws[0].lang == "hi"
    assert ct.parse_words({"status": "completed"}) == []                      # nobody spoke: no steps at all
    alone = ct.parse_words(_answer(talk((0, 5, "", "just one person speaking"))))
    assert {w.speaker for w in alone} == {"one"}                              # one voice can be named too
    with pytest.raises(ExtractError) as e:                                    # text nobody could cite
        ct.parse_words({"steps": [{"content": [{"text": "words without times"}]}]})
    assert e.value.code == "transcribe_error" and e.value.permanent is False


class Server:
    def __init__(self, *replies):
        self.replies, self.requests = list(replies), []

    def __call__(self, url, *, headers, json, timeout):
        self.requests.append(SimpleNamespace(url=url, headers=headers, json=json))
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        code, body = r
        return httpx.Response(code, json=body, request=httpx.Request("POST", url))


def _call(server):
    waits = []
    out = ct.call_model(b"ID3sound", model="gemini-transcribe-1", api_key="k-secret", post=server, sleep=waits.append)
    return out, waits


def test_the_request_asks_google_to_keep_nothing_and_hides_the_key():
    server = Server((200, _answer(CALL)))
    (words, usage), waits = _call(server)
    req = server.requests[0]
    assert req.json["store"] is False and req.json["model"] == "gemini-transcribe-1"
    assert "k-secret" not in req.url and "k-secret" not in json.dumps(req.json)
    cfg = req.json["generation_config"]["transcription_config"]["mode"]
    assert cfg == {"type": "verbatim", "diarization_mode": "speaker", "timestamp_granularities": ["word"]}
    assert len(words) == len(CALL) and usage == USAGE and waits == []


def test_busy_and_broken_connections_are_tried_again_wrong_requests_are_not():
    server = Server((429, {}), (503, {}), httpx.ConnectError("no route"), (200, _answer(CALL)))
    (words, _), waits = _call(server)
    assert len(words) == len(CALL) and waits == list(ct.RETRY_BACKOFF_S)
    with pytest.raises(ExtractError) as e:
        _call(Server(*[(503, {})] * 4))
    assert e.value.code == "transcribe_error" and not e.value.permanent      # the job comes back later
    server = Server((400, {"error": "bad"}))
    with pytest.raises(ExtractError) as e:
        _call(server)
    assert e.value.code == "transcribe_model" and e.value.permanent and len(server.requests) == 1


def test_an_answer_from_another_model_is_refused_and_so_is_an_untried_name(monkeypatch):
    with pytest.raises(ExtractError) as e:
        _call(Server((200, _answer(CALL, model="models/gemini-3.5-flash-lite"))))
    assert e.value.code == "transcribe_model" and e.value.permanent
    monkeypatch.setattr(_settings, "CASE_TRANSCRIBE_MODEL", "some-new-model", raising=False)
    with pytest.raises(ExtractError):
        ct.resolve_model()


# ------------------------------------------------------------------- lines

def test_turns_follow_the_voice_the_pause_and_the_sentence():
    rows = ct.to_turns(CALL)
    assert [(r["speaker"], r["text"]) for r in rows] == [
        ("spk:1", "Cheque kab diya tha?"), ("spk:0", "12 June 2026 ko 4,50,000 ka cheque diya.")]
    paused = ct.to_turns(talk((0, 2, "A", "one two"), (2 + ct.TURN_PAUSE_S, 9, "A", "three four")))
    assert len(paused) == 2
    long = ct.to_turns(talk(*[(i * 8, i * 8 + 7.9, "A", "यह एक वाक्य है।") for i in range(20)]))
    assert len(long) > 1 and all(r["text"].endswith("।") for r in long)
    assert " ".join(r["text"] for r in long).split() == ("यह एक वाक्य है। " * 20).split()
    assert all(r["end"] - r["start"] < 2 * ct.TURN_MAX_S for r in long)
    endless = ct.to_turns([W("word", i, i + 0.9, "A") for i in range(200)])    # nobody ends a sentence
    assert all(r["end"] - r["start"] <= 2 * ct.TURN_MAX_S + 1 for r in endless) and len(endless) >= 5


def test_sound_without_words_is_marked_silence_is_not():
    words = talk((0, 5, "A", "start here"), (100, 105, "A", "and go on"))
    loud = [3000.0] * 5 + [2000.0] * 60 + [0.0] * 35 + [3000.0] * 5
    assert ct.unheard_spans(words, loud) == [(6.0, 100.0)]
    assert ct.unheard_spans(words, [3000.0] * 5 + [0.0] * 95 + [3000.0] * 5) == []


def test_clock():
    assert [ct.clock(x) for x in (0, 7.9, 750, 3729)] == ["0:00", "0:07", "12:30", "1:02:09"]


# ------------------------------------------------------------------- files

def test_a_wav_becomes_lines_with_times_and_voices(on, tmp_path):
    f = tmp_path / "x.wav"
    f.write_bytes(wav(tone(9, rate=8000), rate=8000))
    out = extract_document(str(f), "wav", "doc-1")
    assert [(ln["unit"], ln["page"], ln["speaker"], ln["source"]) for ln in out["lines"]] == [
        ("segment", 1, "S1", "asr"), ("segment", 2, "S2", "asr")]
    assert out["lines"][1]["start"] == 3.2 and out["extractor"] == "asr" and out["page_count"] is None
    rec = out["recording"]
    assert rec["duration_s"] == 9 and rec["languages"] == ["hi"] and rec["labels_may_repeat"] is False
    assert [(s["label"], s["name"], s["first_at"]) for s in rec["speakers"]] == [("Speaker 1", "", 0.5), ("Speaker 2", "", 3.2)]
    assert rec["usd"] > 0 and len(on) == 1
    assert on[0][:3] == b"ID3" or on[0][0] == 0xFF                           # an MP3 is what is sent
    assert [p.name for p in tmp_path.iterdir()] == ["x.wav"]                 # the raw sound is gone


def _refused(path: Path, ext: str) -> ExtractError:
    with pytest.raises(ExtractError) as e:
        extract_document(str(path), ext, "doc-1")
    assert [p for p in path.parent.iterdir() if p.suffix == ".pcm"] == []
    return e.value


def test_what_cannot_be_read_is_refused_with_its_own_reason(on, tmp_path, monkeypatch):
    f = tmp_path / "x.wav"
    f.write_bytes(wav(tone(20, level=0)))
    assert _refused(f, "wav").code == "no_speech" and on == []               # silence is not sent anywhere
    f.write_bytes(b"RIFF" + bytes(range(256)) * 20)
    assert _refused(f, "wav").code == "corrupt_file"
    monkeypatch.setattr(_settings, "CASE_RECORDING_MAX_MINUTES", 1, raising=False)
    f.write_bytes(wav(tone(70)))
    e = _refused(f, "wav")
    assert e.code == "recording_too_long" and e.permanent and on == []
    monkeypatch.setattr(ct, "call_model", lambda mp3, **kw: ([], dict(USAGE)))
    f.write_bytes(wav(tone(20)))
    assert _refused(f, "wav").code == "no_speech"


def _video(path: Path, sound: bool) -> None:
    import av
    with av.open(str(path), "w") as c:
        v = c.add_stream("mpeg4", rate=10)
        v.codec_context.width, v.codec_context.height, v.codec_context.pix_fmt = 64, 64, "yuv420p"
        a = c.add_stream("aac", rate=16_000) if sound else None
        if a:
            a.codec_context.layout = "mono"
        for i in range(50):
            for p in v.encode(av.VideoFrame.from_ndarray(np.full((64, 64, 3), i, np.uint8), format="rgb24")):
                c.mux(p)
        for p in v.encode(None):
            c.mux(p)
        if a:
            rs = av.AudioResampler(format="fltp", layout="mono", rate=16_000, frame_size=1024)
            fr = av.AudioFrame.from_ndarray(tone(5).reshape(1, -1), format="s16", layout="mono")
            fr.sample_rate = 16_000
            for g in rs.resample(fr) + rs.resample(None):
                for p in a.encode(g):
                    c.mux(p)
            for p in a.encode(None):
                c.mux(p)


def test_a_video_is_read_by_its_sound_and_refused_without_one(on, tmp_path):
    f = tmp_path / "x.mp4"
    _video(f, sound=True)
    out = extract_document(str(f), "mp4", "doc-1")
    assert out["recording"]["duration_s"] == 5 and len(out["lines"]) == 2
    assert any("picture was not looked at" in n for n in ct.recording_notes(out["recording"], "mp4"))
    _video(f, sound=False)
    assert _refused(f, "mp4").code == "no_audio_track"


def test_a_long_recording_goes_in_parts(on, tmp_path, monkeypatch):
    monkeypatch.setattr(ct, "PART_S", 20)
    monkeypatch.setattr(ct, "plan_parts", lambda d: [(0.0, 20.0), (15.0, 35.0), (30.0, d)])
    f = tmp_path / "x.wav"
    f.write_bytes(wav(tone(45)))
    out = extract_document(str(f), "wav", "doc-1")
    assert len(on) == 3 and out["recording"]["parts"] == 3
    assert out["recording"]["usage"] == {"input": 750, "output": 120}        # every part is counted


# --------------------------------------------------------------- the switch

def test_recordings_stay_off_without_the_switch_and_when_the_rule_says_india_only(on, monkeypatch, tmp_path):
    assert ct.recordings_on() is True
    real = load_rules()
    monkeypatch.setattr("core.case_rules.load_rules", lambda: SimpleNamespace(
        provisional_enabled=lambda sid: sid == "h3_recordings_india_only" or real.provisional_enabled(sid)))
    assert ct.recordings_on() is False
    monkeypatch.undo()
    monkeypatch.setattr(_settings, "CASE_RECORDINGS_ENABLED", False, raising=False)
    assert ct.recordings_on() is False
    f = tmp_path / "x.wav"
    f.write_bytes(wav(tone(5)))
    assert _refused(f, "wav").code == "unsupported_type"                     # a job that waited through the switch-off


# ------------------------------------------------------------ routes + worker

@pytest.fixture
def env(on, tmp_path, monkeypatch):
    store, s3 = FakeCaseStore(), FakeCaseS3()
    worker = CaseWorker(store, s3, worker_id="w1", tmp_root=str(tmp_path / "t"), in_process=True, backoff_s=(0,),
                        shutdown_grace_s=0, poll_s=0.1)
    worker.startup()
    client = make_client(store, s3)
    cid = client.post("/pyapi/cases", json={"title": "Shah v. Rao", "matter_type": "cheque_dishonour_ni138"},
                      headers=U1).json()["case_id"]
    return SimpleNamespace(store=store, s3=s3, client=client, worker=worker, cid=cid, calls=on, mp=monkeypatch)


def _upload(env, name="call.wav", data=None) -> dict:
    data = data or wav(tone(9))
    p = env.client.post(f"/pyapi/cases/{env.cid}/documents/presign", json={"filename": name, "size_bytes": len(data)},
                        headers=U1).json()
    env.s3.put_object(raw_key(env.cid, p["doc_id"], p["ext"]), data, p["upload"]["headers"]["Content-Type"])
    r = env.client.post(f"/pyapi/cases/{env.cid}/documents/{p['doc_id']}/complete", headers=U1)
    assert r.status_code == 200, r.text
    return r.json()


def _url(env, did, tail="") -> str:
    return f"/pyapi/cases/{env.cid}/documents/{did}{tail}"


def test_from_upload_to_transcript_to_names(env, caplog):
    assert env.client.get("/pyapi/cases/meta", headers=U1).json()["limits"]["recordings"] == {"max_minutes": 180}
    doc = _upload(env)
    did = doc["doc_id"]
    assert doc["status"] == "queued" and doc["recording"] is None
    assert env.client.get(_url(env, did, "/transcript"), headers=U1).status_code == 409        # not read yet
    with caplog.at_level(logging.DEBUG):
        assert env.worker.run_once() == "ready"
    assert "4,50,000" not in caplog.text and "Cheque kab" not in caplog.text and "call.wav" not in caplog.text

    doc = env.client.get(_url(env, did), headers=U1).json()
    assert doc["status"] == "ready" and doc["page_count"] is None and doc["recording"]["duration_s"] == 9
    assert "usd" not in doc["recording"] and "gemini" not in json.dumps(doc)     # the provider stays off the screen
    t = env.client.get(_url(env, did, "/transcript"), headers=U1).json()
    assert [(x["n"], x["at"], x["speaker"], x["text"]) for x in t["lines"]] == [
        (1, "0:00", "S1", "Cheque kab diya tha?"), (2, "0:03", "S2", "12 June 2026 ko 4,50,000 ka cheque diya.")]
    assert t["names_in_case"] == [] and "machine" in t["notes"][0]

    r = env.client.put(_url(env, did, "/speakers"), json={"names": {"S2": "  Ramesh \n Verma ]"}}, headers=U1)
    assert r.status_code == 200 and [s["name"] for s in r.json()["recording"]["speakers"]] == ["", "Ramesh Verma"]
    t = env.client.get(_url(env, did, "/transcript"), headers=U1).json()
    assert t["names_in_case"] == ["Ramesh Verma"]                                # offered for the next recording
    r = env.client.put(_url(env, did, "/speakers"), json={"names": {"S2": ""}}, headers=U1)
    assert [s["name"] for s in r.json()["recording"]["speakers"]] == ["", ""]
    actions = [a["action"] for a in env.store.audit]
    assert actions.count("doc_transcript") == 2 and actions.count("doc_speakers") == 2
    assert not [a for a in env.store.audit if "Verma" in str(a.get("object_id"))]


def test_naming_refuses_unknown_voices_long_names_and_other_peoples_cases(env):
    did = _upload(env)["doc_id"]
    assert env.client.put(_url(env, did, "/speakers"), json={"names": {"S1": "X"}}, headers=U1).status_code == 409
    env.worker.run_once()
    put = lambda names, h=U1: env.client.put(_url(env, did, "/speakers"), json={"names": names}, headers=h)
    r = put({"S9": "X"})
    assert r.status_code == 422 and r.json()["detail"] == {"code": "unknown_speaker", "speakers": ["S9"]}
    assert put({"S1": "x" * 121}).status_code == 422 and put({}).status_code == 422
    other = auth_headers("u2")
    assert put({"S1": "X"}, other).status_code == 404
    assert env.client.get(_url(env, did, "/transcript"), headers=other).status_code == 404
    assert env.client.post(_url(env, did, "/read"), headers=other).status_code == 404


def test_a_recording_stored_before_the_switch_is_read_when_asked(env):
    env.mp.setattr(_settings, "CASE_RECORDINGS_ENABLED", False, raising=False)
    did = _upload(env)["doc_id"]
    assert env.store.documents[did]["status"] == "unsupported" and env.worker.run_once() is None
    assert env.client.get("/pyapi/cases/meta", headers=U1).json()["limits"]["recordings"] is None
    r = env.client.post(_url(env, did, "/read"), headers=U1)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "recordings_off"
    env.mp.setattr(_settings, "CASE_RECORDINGS_ENABLED", True, raising=False)
    assert env.client.post(_url(env, did, "/read"), headers=U1).json()["status"] == "queued"
    assert env.client.post(_url(env, did, "/read"), headers=U1).json()["status"] == "queued"
    assert len(env.store.jobs_for(doc_id=did, type="ingest")) == 1               # asked twice, queued once
    assert env.worker.run_once() == "ready"
    assert env.client.post(_url(env, did, "/read"), headers=U1).json()["status"] == "ready"
    assert [a["action"] for a in env.store.audit].count("doc_read") == 1


def test_only_stored_recordings_can_be_read_again(env):
    doc = _upload(env, "note.txt", b"plain words in a text file")
    r = env.client.post(_url(env, doc["doc_id"], "/read"), headers=U1)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "not_a_recording"
    p = env.client.post(f"/pyapi/cases/{env.cid}/documents/presign", json={"filename": "a.mp3", "size_bytes": 9},
                        headers=U1).json()
    r = env.client.post(_url(env, p["doc_id"], "/read"), headers=U1)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "not_stored"


def test_a_failed_reading_is_retried_then_shown_then_read_again(env):
    def down(mp3, **kw):
        raise ExtractError("transcribe_error", "http 503", permanent=False)
    good = ct.call_model
    env.mp.setattr(ct, "call_model", down)
    env.mp.setattr(_settings, "CASE_JOB_MAX_ATTEMPTS", 2, raising=False)
    did = _upload(env)["doc_id"]
    assert env.worker.run_once() == "retry" and env.worker.run_once() == "failed"
    doc = env.client.get(_url(env, did), headers=U1).json()
    assert doc["status"] == "failed" and doc["error_code"] == "transcribe_error" and doc["stored"] is True
    env.mp.setattr(ct, "call_model", good)
    assert env.client.post(_url(env, did, "/read"), headers=U1).json()["error_code"] is None
    assert env.worker.run_once() == "ready"


def test_the_same_recording_twice_is_read_once(env):
    data = wav(tone(9))
    a, b = _upload(env, "a.wav", data)["doc_id"], _upload(env, "b.wav", data)["doc_id"]
    assert env.worker.run_once() == "ready" and env.worker.run_once() == "duplicate"
    assert len(env.calls) == 1
    t = env.client.get(_url(env, b, "/transcript"), headers=U1).json()
    assert len(t["lines"]) == 2 and t["lines"][1]["speaker"] == "S2"
    assert json.loads(env.s3.get_bytes(meta_key(env.cid, b)))["recording"]["duration_s"] == 9
    assert parse_sidecar(env.s3.get_bytes(text_key(env.cid, b)))[0]["doc_id"] == b
    assert env.store.documents[a]["recording"]["model"] == "gemini-transcribe-1"    # kept for us, never sent out


def test_a_recording_gets_its_own_time_limit(env, monkeypatch):
    seen = {}
    monkeypatch.setattr("workers.case_worker.run_ingest_job",
                        lambda job, doc, **kw: seen.setdefault(doc["ext"], kw["timeout_s"]) and "ready")
    env.worker.ingest_timeout_s, env.worker.recording_timeout_s = 900, 3600
    _upload(env)
    _upload(env, "note.txt", b"plain words in a text file")
    env.worker.run_once(), env.worker.run_once()
    assert seen == {"wav": 3600, "txt": 900}


# ---------------------------------------------------------------- the brief

def _seg(n, start, speaker, text):
    return {"unit": "segment", "page": n, "index": n - 1, "text": text, "source": "asr", "confidence": None,
            "chars": len(text), "heading": None, "start": start, "end": start + 8, "speaker": speaker}


REC = {"duration_s": 1500, "labels_may_repeat": True, "unheard_s": 50, "languages": ["hi"],
       "speakers": [{"id": "S1", "label": "Speaker 1", "name": "", "first_at": 2, "seconds": 60},
                    {"id": "S2", "label": "Speaker 2", "name": "Ramesh Verma", "first_at": 10, "seconds": 90}]}


def _pack(max_chars=600_000, segs=None):
    page = {"unit": "page", "page": 1, "index": 0, "heading": None, "text": "Cheque no. 003412 for Rs 4,50,000",
            "source": "text", "confidence": None, "chars": 33}
    segs = segs or [_seg(1, 2.0, "S1", "चेक कब दिया था?"), _seg(2, 10.4, "S2", "मैंने 5 अगस्त को चेक दिया था।"),
                    _seg(3, 750.9, "S1", "नोटिस भेजा?"), _seg(4, 3729.0, "S2", "हां, 11 अगस्त को।")]
    docs = [{"doc_id": "a", "ext": "pdf", "status": "ready", "created_at": "1", "page_count": 1, "ocr_pages": 0},
            {"doc_id": "b", "ext": "mp4", "status": "ready", "created_at": "2", "page_count": None, "ocr_pages": 0,
             "recording": REC}]
    return build_pack(docs, {"a": [page], "b": segs}, max_chars=max_chars)


def _filtered(draft: dict, pack=None, playbook="cheque_dishonour_ni138"):
    out = apply_filter(BriefDraft.model_validate(draft), pack=pack or _pack(), rules=load_rules(),
                       playbook=load_playbook(playbook), today=date(2026, 12, 16))
    return out, {s["id"]: s["content"] for s in out["sections"]}


def test_the_pack_shows_the_model_times_voices_and_given_names():
    text = render_pack(_pack())
    assert "### D2 | RECORDING | type=mp4 | length=25:00 | voices: Speaker 1 (not named), Speaker 2 (Ramesh Verma)" in text
    assert "[D2 p.2 0:10 Speaker 2 (Ramesh Verma)] मैंने 5 अगस्त को चेक दिया था।" in text
    assert "[D2 p.4 1:02:09 Speaker 2 (Ramesh Verma)]" in text and "[D1 p.1] Cheque" in text


def test_a_cite_to_a_recording_becomes_a_time_and_is_flagged():
    _, sec = _filtered({"chronology": [
        {"date": "2026-08-05", "event": "Speaker 2 says a cheque was given.",
         "cites": [{"doc": "D2", "page": 2, "quote": "5 अगस्त को चेक दिया"}]},
        {"date": "2026-08-11", "event": "Speaker 2 says a notice went.",
         "cites": [{"doc": "D2", "page": 3, "quote": "11 अगस्त को"}]},
        {"date": "2026-08-12", "event": "Cited to a place that is not there.", "cites": [{"doc": "D2", "page": 40}]}]})
    first, second = sec["chronology"]["events"]
    c = first["cites"][0]
    assert c["page"] is None and c["recording"] is True and (c["at"], c["at_seconds"], c["segment"]) == ("0:10", 10, 2)
    assert c["speaker"] == "Speaker 2 (Ramesh Verma)" and c["quote_check"] == "found"
    assert first["flags"] == ["From a recording: check the words, the amounts and who is speaking."]
    c = second["cites"][0]
    assert c["quote_check"] == "other_page" and c["quote_found_on"] is None and c["quote_found_at"] == "1:02:09"
    assert "Cited to a place" in json.dumps(sec["unverified_claims"])


def test_a_saying_under_proved_facts_is_marked_as_only_said():
    _, sec = _filtered({"facts": {"proved_by_documents": [
        {"statement": "Speaker 2 says a cheque was given.", "cites": [{"doc": "D2", "page": 2, "quote": "चेक दिया"}]},
        {"statement": "The cheque is for Rs 4,50,000 and was spoken of.",
         "cites": [{"doc": "D1", "page": 1, "quote": "Rs 4,50,000"}, {"doc": "D2", "page": 2, "quote": "चेक दिया"}]}]}})
    heard, both = sec["facts"]["proved_by_documents"]
    assert "Heard in a recording: this shows it was said, not that it is true." in heard["flags"]
    assert both["flags"] == ["From a recording: check the words, the amounts and who is speaking."]


def test_line_numbers_in_the_models_own_words_become_times_dates_do_not():
    out, sec = _filtered({
        "executive_summary": "Speaker 2 gave a cheque [D2 p.2]. The cheque is on record [D1 p.1]. The notice followed "
                             "[D2 p.3, 4]. It was said twice (D2, pp. 2-3). See D2 p.3 12:30 for more.",
        "next_steps": [{"action": "Ask about D2 p.3, 12 June 2026, again.", "owner": "advocate", "urgency": "this_week",
                        "basis": "[D2 p.4]"}],
        "facts": {"client_word_only": [{"statement": "Heard at [D2 p.99].", "cites": []}]}})
    s = sec["executive_summary"]["text"]
    assert "[D2 at 0:10]" in s and "[D1 p.1]" in s and "[D2 at 12:30, 1:02:09]" in s and "(D2 at 0:10-12:30)" in s
    assert "See D2 at 12:30 for more." in s
    step = sec["next_steps"]["items"][0]
    assert step["action"] == "Ask about D2 at 12:30, 12 June 2026, again." and step["basis"] == "[D2 at 1:02:09]"
    assert [x["payload"]["action"] for x in out["suggestions"] if x["kind"] == "next_step"] == [step["action"]]
    assert "[D2 p.99]" in json.dumps(sec["facts"])                     # not a place: left as it was


def test_a_deadline_counted_from_a_date_only_heard_is_uncertain():
    cite = {"doc": "D2", "page": 2}
    heard, _ = _filtered({"anchors": [{"kind": "cheque_date", "date": "2026-11-20", "cites": [cite]}]})
    both, _ = _filtered({"anchors": [{"kind": "cheque_date", "date": "2026-11-20",
                                      "cites": [cite, {"doc": "D1", "page": 1}]}]})
    assert heard["anchors"][0]["certainty"] == "recording" and both["anchors"][0]["certainty"] == "document"
    row = next(r for r in heard["deadlines"] if r["counted_from_date"] == "2026-11-20")
    assert row["status"] == "computed_uncertain" and "only heard in a recording" in " ".join(row["flags"])
    row = next(r for r in both["deadlines"] if r["counted_from_date"] == "2026-11-20")
    assert row["status"] == "computed"


def test_the_inventory_says_what_was_and_was_not_read():
    out, sec = _filtered({})
    row = next(r for r in sec["document_inventory"]["rows"] if r["label"] == "D2")
    flags = " ".join(row["quality_flags"])
    assert row["recording"] is True and row["length"] == "25:00" and row["pages"] is None and row["unread_from"] is None
    for words in ("by a machine", "picture was not looked at", "two speaker numbers", "0:50 of sound",
                  "Not named yet: Speaker 1."):
        assert words in flags
    assert [c["detail"] for c in out["checks"] if c["rule"] == "c3_speaker"] == ["D2: not named by the advocate: Speaker 1"]


def test_a_recording_too_long_for_the_brief_says_from_where_it_was_not_read():
    segs = [_seg(i + 1, i * 10.0, "S1", "शब्द " * 100) for i in range(60)]
    pack = _pack(max_chars=9_000, segs=segs)
    d = pack.by_label()["D2"]
    assert d.unread_from and d.unread_pages == [] and pack.unread_pages_total == 0 and pack.recordings_cut == 1
    assert f"NOT READ from {d.unread_from} on" in render_pack(pack)
    _, sec = _filtered({"chronology": [{"date": None, "event": "Late words.", "cites": [{"doc": "D2", "page": 60}]}]}, pack)
    assert any("recording(s) not read to the end" in x for x in sec["snapshot"]["lines"])
    assert sec["chronology"]["events"] == []                           # a place that was not read cannot be cited


def test_the_prompt_explains_recordings_only_when_there_is_one():
    seen = []

    def llm(prompt):
        seen.append(prompt)
        return BriefLLMResult(draft=BriefDraft(), model_requested="m", model_version="m", thinking_level="medium",
                              usage={}, usd=0.0, finish_reason="STOP")
    case = {"case_id": "c", "title": "T", "matter_type": "cheque_dishonour_ni138"}
    generate_brief(case, _pack(), llm=llm, today=date(2026, 12, 16))
    paper = _pack()
    paper.docs = paper.docs[:1]
    generate_brief(case, paper, llm=llm, today=date(2026, 12, 16))
    assert "Never work out who is speaking" in seen[0] and "RECORDINGS." not in seen[1]


def test_paper_lines_keep_their_old_shape():
    line = {"unit": "page", "page": 1, "index": 0, "text": "x", "source": "text", "chars": 1}
    assert set(json.loads(sidecar_bytes([line], "d"))) == {"doc_id", "unit", "page", "index", "heading", "text",
                                                           "source", "confidence", "chars"}


# --------------------------------------------------- amounts heard again

@pytest.mark.parametrize("text, amounts, in_words", [
    ("इसके अलावा ₹45 हज़ार की मंथली मेंटेनेंस फीस", [45000], False),
    ("इसके अलावा ₹4,500 की मंथली मेंटेनेंस फीस", [4500], False),
    ("₹1 लाख 50 हज़ार का पुराना डिपॉजिट। 50 हज़ार एडिशनल, टोटल 2 लाख हो जाएगा।", [150000, 50000, 200000], False),
    ("15 मार्च, 2021 को चेक नंबर 402155 से ₹1,50,000 दिए थे।", [150000], False),
    ("जिसमें 38,500 का ख़र्चा आया था", [38500], False),
    ("Rs. 5,000/- only, then Rs 4.5 lakh and INR 25000", [5000, 450000, 25000], False),
    ("साढ़े 4 हज़ार रुपये, डेढ़ लाख और ढाई लाख रुपए", [4500, 150000, 250000], False),
    ("50 हजारांचा चेक; ૫૦ હજારનો ચેક; रु 5000", [50000, 50000, 5000], False),
    ("I paid 45 thousand rupees. 12 June 2026 ko 4,50,000 ka cheque diya.", [45000, 450000], False),
    # no sign of money: dates, times, percentages and code numbers are never amounts
    ("यूटीआर 98234110, रसीद ED459821034IN, 10 अगस्त, 2023 को 11:00 बजे, 10% सालाना, शुरु 5000 से", [], False),
    ("the place was 5 km away, hours 5 later", [], False),
    # amounts in words, and words that only look like money, go to the text reader
    ("अनामत रक्कम एक लाख रुपये घेतली होती.", [], True),
    ("तीस हजारी कोर्ट में", [], True),
    ("₹2 लाख का डिपॉजिट, और मुझे लाखो का नुकसान", [200000], True),
])
def test_amounts_are_read_from_a_line_by_their_sign_of_money(text, amounts, in_words):
    assert ca.line_amounts(text) == ([float(x) for x in amounts], in_words)


def test_amounts_are_written_the_indian_way():
    assert [ca.rupees(x) for x in (999, 4500, 150000, 12345678, 4500.5)] == [
        "₹999", "₹4,500", "₹1,50,000", "₹1,23,45,678", "₹4,500.50"]


def _rows():
    return [{"start": 0.5, "end": 3.0, "speaker": "S1", "text": "Cheque kab diya tha?"},
            {"start": 3.2, "end": 8.0, "speaker": "S2", "text": "इसके अलावा ₹45 हज़ार की मंथली फीस"},
            {"start": 9.0, "end": 12.0, "speaker": "S1", "text": "तीस हजारी कोर्ट में, एक लाख रुपये"},
            {"start": 12.0, "end": 40.0, "speaker": "", "text": ct.UNHEARD}]


def test_only_lines_with_amounts_are_heard_again_each_from_its_own_seconds():
    rows, clips, texts = _rows(), [], []

    def read_words(t):
        texts.extend(t)
        return [[100000.0]], {"input": 40, "output": 5}
    out = ca.check_amounts(rows, lambda a, b: clips.append((a, b)) or b"ID3", model="gemini-3.8-flash", api_key="k",
                           hear=lambda mp3: ([4500.0, 9.0], {"input": 90, "output": 20}), read_words=read_words)
    assert sorted((round(a, 2), round(b, 2)) for a, b in clips) == [(2.2, 9.0), (8.0, 13.0)]   # lines 2 and 3 only,
    # each with a second either side
    assert texts == ["तीस हजारी कोर्ट में, एक लाख रुपये"]          # words go to the text reader, never the sound
    assert rows[1]["text"] == "इसके अलावा ₹45 हज़ार की मंथली फीस"       # the words are never changed
    assert rows[1]["amount_check"] == {"status": "differs", "first": [45000.0], "second": [4500.0, 9.0]}
    assert rows[2]["amount_check"]["status"] == "differs" and "amount_check" not in rows[0]
    assert (out["lines"], out["differs"], out["not_checked"], out["model"]) == (2, 2, 0, "gemini-3.8-flash")
    assert out["usage"] == {"input": 220, "output": 45} and out["usd"] > 0
    assert ca.mark(rows[1]["amount_check"]) == {"status": "differs", "note": "Check this amount",
                                                "second_listening": ["₹4,500", "₹9"]}

    rows = _rows()
    ca.check_amounts(rows, lambda a, b: b"ID3", model="gemini-3.8-flash", api_key="k",
                     hear=lambda mp3: ([45000.0, 100000.0], {}), read_words=lambda t: ([[]], {}))
    assert rows[1]["amount_check"]["status"] == "same" and ca.mark(rows[1]["amount_check"])["note"] == ""
    assert "amount_check" not in rows[2]                            # the court's name is not an amount


def test_what_could_not_be_heard_again_is_marked_too(monkeypatch):
    def broken(mp3):
        raise ca.AmountCallError("http 503")
    rows = _rows()
    out = ca.check_amounts(rows, lambda a, b: b"ID3", model="gemini-3.8-flash", api_key="k", hear=broken,
                           read_words=lambda t: (_ for _ in ()).throw(ca.AmountCallError("http 503")))
    assert [r.get("amount_check", {}).get("status") for r in rows] == [None, "not_checked", "not_checked", None]
    assert out["not_checked"] == 2 and ca.mark(rows[1]["amount_check"])["note"] == "Check this amount"
    # a model this code has not been run with is not used, and nothing else is used in its place
    monkeypatch.setattr(_settings, "CASE_AMOUNT_CHECK_MODEL", "some-other-model", raising=False)
    rows, heard = _rows(), []
    out = ca.check_amounts(rows, lambda a, b: b"ID3", api_key="k", hear=lambda mp3: heard.append(mp3) or ([], {}))
    assert heard == [] and out["model"] is None and rows[1]["amount_check"]["status"] == "not_checked"


def _gen_answer(text, model="gemini-3.8-flash", finish="STOP"):
    return {"candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": finish}],
            "modelVersion": model, "usageMetadata": {"promptTokenCount": 120, "candidatesTokenCount": 9,
                                                     "thoughtsTokenCount": 30}}


def test_the_second_listening_hears_the_sound_alone_and_only_from_its_own_model():
    server = Server((503, {}), (200, _gen_answer('{"amounts": [{"rupees": 4500, "words": "साढ़े चार हज़ार"}, '
                                                  '{"rupees": "1,50,000"}, {"rupees": null}]}')))
    waits = []
    heard, usage = ca.hear_amounts(b"ID3clip", model="gemini-3.8-flash", api_key="k-secret", post=server,
                                   sleep=waits.append)
    assert heard == [4500.0, 150000.0] and usage == {"input": 120, "output": 39} and waits == [5.0]
    req = server.requests[-1]
    assert req.url.endswith("/models/gemini-3.8-flash:generateContent") and "k-secret" not in req.url
    parts = req.json["contents"][0]["parts"]
    assert parts[0]["inlineData"]["mimeType"] == "audio/mp3" and parts[1]["text"] == ca._HEAR
    assert len(parts) == 2                                         # nothing of the transcript goes with the sound
    assert req.json["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "low"}
    with pytest.raises(ca.AmountCallError) as e:
        ca.hear_amounts(b"x", model="gemini-3.8-flash", api_key="k",
                        post=Server((200, _gen_answer('{"amounts": []}', model="gemini-3.5-flash-lite"))))
    assert e.value.permanent                                       # another model answered: refused, not used
    # an answer that is not the JSON asked for is asked for again, then given up on
    server = Server((200, _gen_answer('{"amounts": [{"rupees": 45')), (200, _gen_answer('[{"rupees": 4500}]')))
    assert ca.hear_amounts(b"x", model="gemini-3.8-flash", api_key="k", post=server)[0] == [4500.0]
    with pytest.raises(ca.AmountCallError) as e:
        ca.hear_amounts(b"x", model="gemini-3.8-flash", api_key="k",
                        post=Server(*[(200, _gen_answer('{"heard": "4500"}'))] * ca.PARSE_ATTEMPTS))
    assert not e.value.permanent and "no list" in str(e.value)
    texts = ["एक लाख रुपये", "तीस हजारी कोर्ट"]
    server = Server((200, _gen_answer('{"lines": [{"id": 1, "rupees": [100000]}, {"id": 2, "rupees": []}]}')))
    got, _ = ca.read_written_amounts(texts, model="gemini-3.8-flash", api_key="k", post=server)
    assert got == [[100000.0], []]
    assert "inlineData" not in json.dumps(server.requests[0].json)   # the text reader never hears the sound


def test_a_misheard_amount_is_marked_in_the_transcript_and_kept_as_written(env, caplog):
    env.mp.setattr(ca, "hear_amounts", lambda mp3, **kw: ([45000.0], {"input": 90, "output": 20}))
    did = _upload(env)["doc_id"]
    with caplog.at_level(logging.DEBUG):
        assert env.worker.run_once() == "ready"
    assert "45,000" not in caplog.text and "45000" not in caplog.text and "4,50,000" not in caplog.text
    doc = env.client.get(_url(env, did), headers=U1).json()
    assert doc["recording"]["amounts_to_check"] == 1 and "gemini" not in json.dumps(doc)
    t = env.client.get(_url(env, did, "/transcript"), headers=U1).json()
    first, money = t["lines"]
    assert first["amount_check"] is None
    assert money["text"] == "12 June 2026 ko 4,50,000 ka cheque diya."
    assert money["amount_check"] == {"status": "differs", "note": "Check this amount", "second_listening": ["₹45,000"]}
    assert any('1 line(s) marked "Check this amount"' in n for n in t["notes"])
    kept = parse_sidecar(env.s3.get_bytes(text_key(env.cid, did)))
    assert kept[1]["amount_check"] == {"status": "differs", "first": [450000.0], "second": [45000.0]}


def test_a_brief_item_citing_a_marked_line_says_check_this_amount(monkeypatch):
    segs = [_seg(1, 2.0, "S1", "चेक कब दिया था?"), _seg(2, 10.4, "S2", "मैंने ₹45 हज़ार का चेक दिया था।"),
            _seg(3, 750.9, "S1", "नोटिस भेजा?"), _seg(4, 3729.0, "S2", "हां, ₹4,500 भेजे।")]
    segs[1]["amount_check"] = {"status": "differs", "first": [45000.0], "second": [4500.0]}
    segs[3]["amount_check"] = {"status": "same", "first": [4500.0], "second": [4500.0]}
    draft = {"chronology": [{"date": "2026-08-05", "event": "Speaker 2 says a cheque was given.",
                             "cites": [{"doc": "D2", "page": 2, "quote": "चेक दिया"}]},
                            {"date": "2026-08-11", "event": "Speaker 2 says money was sent.",
                             "cites": [{"doc": "D2", "page": 4, "quote": "भेजे"}]}],
             "strengths_and_risks": [{"kind": "risk", "point": "The cheque amount rests on a recording.",
                                      "cites": [{"doc": "D2", "page": 2}]}],
             "parties": [{"name": "Speaker 2", "role": "drawer", "cites": [{"doc": "D2", "page": 2}]}]}
    flag = "Check this amount: a second listening of D2 at 0:10 heard ₹4,500."
    for c3 in (True, False):
        rules = load_rules()
        if not c3:
            monkeypatch.setattr(type(rules), "provisional_enabled",
                                lambda self, key, _orig=type(rules).provisional_enabled: key != "c3_never_trust"
                                and _orig(self, key))
        out = apply_filter(BriefDraft.model_validate(draft), pack=_pack(segs=segs), rules=load_rules(),
                           playbook=load_playbook("cheque_dishonour_ni138"), today=date(2026, 12, 16))
        sec = {s["id"]: s["content"] for s in out["sections"]}
        marked, same = sec["chronology"]["events"]
        assert flag in marked["flags"] and not any("Check this amount" in f for f in same["flags"])
        assert marked["cites"][0]["amount_check"] == {"status": "differs", "note": "Check this amount",
                                                      "second_listening": ["₹4,500"]}
        assert "amount_check" not in same["cites"][0]
        assert flag in sec["strengths_and_risks"]["items"][0]["flags"]
        assert sec["snapshot"]["parties"][0]["cites"][0]["amount_check"]["note"] == "Check this amount"
        assert any(c["rule"] == "amount_differs" for c in out["checks"])
    monkeypatch.undo()


# ------------------------------------------------------------------ postgres

@pytest.mark.skipif(not URL, reason="TEST_POSTGRES_URL not set (local run without Postgres)")
def test_the_store_keeps_names_queues_again_and_forgets_on_purge(pg_store):
    from core.case_store import DOC_FAILED, DOC_READY, DOC_UNSUPPORTED
    st = pg_store
    cid = run(st.create_case("o", {"title": "T", "client_name": "C"}))["case_id"]

    def stored(ext="mp3"):
        did = str(uuid.uuid4())
        run(st.create_document(cid, "o", did, {"filename": "f", "ext": ext, "size_bytes": 5,
                                               "s3_key": f"cases/{cid}/raw/{did}.{ext}"}, 50, 10**9))
        run(st.finish_complete(cid, did, "o", outcome=DOC_UNSUPPORTED, sse="AES256", version_id="v", etag="e"))
        return did
    did = stored()
    assert run(st.requeue_document(cid, did, "someone-else", max_attempts=3)) is None
    assert run(st.requeue_document(cid, did, "o", max_attempts=3))["status"] == "queued"
    assert run(st.requeue_document(cid, did, "o", max_attempts=3))["status"] == "queued"
    assert [j["type"] for j in st.list_jobs_sync(cid, did)] == ["ingest"]
    assert st.mark_processing_sync(did, cid)
    st.finish_document_sync(did, cid, status=DOC_FAILED, error_code="transcribe_error")
    again = run(st.requeue_document(cid, did, "o", max_attempts=3))
    assert again["status"] == "queued" and again["error_code"] is None and again["stored"] is True

    assert run(st.name_speakers(cid, did, "o", {"S1": "X"})) is None              # nothing read yet
    st.mark_processing_sync(did, cid)
    row = st.finish_document_sync(did, cid, status=DOC_READY, extractor="asr", text_key="t", meta_key="m", recording=REC)
    assert row["recording"] == REC
    assert run(st.name_speakers(cid, did, "someone-else", {"S1": "X"})) is None
    named = run(st.name_speakers(cid, did, "o", {"S1": "आशा देशमुख"}))
    assert [s["name"] for s in named["recording"]["speakers"]] == ["आशा देशमुख", "Ramesh Verma"]
    assert set(run(st.speaker_names(cid, "o"))) == {"आशा देशमुख", "Ramesh Verma"}
    assert run(st.speaker_names(cid, "someone-else")) == []
    stored("pdf")                                                                  # a row without a recording is no trouble
    assert len(run(st.speaker_names(cid, "o"))) == 2

    run(st.soft_delete_document(cid, did, "o", 7))
    assert st.purge_document_row_sync(did, cid) and st.get_document_for_job_sync(did, cid)["recording"] is None
    assert run(st.speaker_names(cid, "o")) == []
