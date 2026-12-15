"""The lawyer recommendation card: who gets it, what is on it, and that it can
never harm an answer (core/lawyer_offer.py). The model call is replaced here;
how well it reads a case is checked against the real model, not in CI."""

from __future__ import annotations

import asyncio
import json
import re
import time
from types import SimpleNamespace

import pytest

from config.case_types import CLIENT_CASE_TYPES
from core import lawyer_offer as lo
from core.lawyer_offer import CaseReading, attach_offer, offer_card

DIVORCE = "My husband has filed for divorce, what can I do?"


@pytest.fixture(autouse=True)
def _flags_on(monkeypatch):
    monkeypatch.setenv("LAWYER_OFFER", "1")
    monkeypatch.setenv("USER_ROLE_QUESTION", "1")


@pytest.fixture
def reads(monkeypatch):
    """Replace the model call; returns the calls it got."""
    calls = []

    def set_reading(has_case=True, case_type="family", error=None, delay=0.0):
        def fake(query, earlier, answer):
            calls.append((query, earlier, answer))
            time.sleep(delay)
            if error:
                raise error
            return CaseReading(has_case=has_case, case_type=case_type)
        monkeypatch.setattr(lo, "_read_case_sync", fake)
        return calls
    return set_reading


def _offer(**kw):
    args = dict(query=DIVORCE, answer="The answer.", user_role="non_lawyer", role_asked=False,
                thread_id="t-offer", is_first_turn=True)
    return asyncio.run(lo.lawyer_offer(**{**args, **kw}))


# --- Who gets it ------------------------------------------------------------

def test_non_lawyer_with_a_case_gets_the_card(reads):
    reads()
    card = _offer()
    assert [o["value"] for o in card["options"]] == ["yes", "no"]
    assert card["case_type"]["suggested"] == "family"


def test_general_question_gets_no_card(reads):
    reads(has_case=False)
    assert _offer(query="What is Section 420?") is None


def test_lawyer_is_never_offered_and_no_model_is_called(reads):
    calls = reads()
    assert _offer(user_role="lawyer") is None
    assert _offer(user_role=None, role_asked=False) is None       # clearly a lawyer, so not asked
    assert calls == []


def test_off_by_default_and_no_model_is_called(reads, monkeypatch):
    calls = reads()
    monkeypatch.delenv("LAWYER_OFFER")
    assert _offer() is None and calls == []


@pytest.mark.parametrize("query", ["", "   ", None])
def test_empty_message_gets_no_card(reads, query):
    calls = reads()
    assert _offer(query=query) is None and calls == []


def test_a_failed_reading_means_no_card(reads):
    reads(error=RuntimeError("model down"))
    assert _offer() is None


def test_a_short_follow_up_is_read_with_the_persons_earlier_words(reads, monkeypatch):
    from core import chat_store as cs
    calls = reads()

    async def load_history(thread_id, turns):
        return SimpleNamespace(chat_history=[
            SimpleNamespace(type="human", content="my tenant has not paid rent"),
            SimpleNamespace(type="ai", content="You can send a notice."),
        ])
    monkeypatch.setattr(cs, "chat_store", SimpleNamespace(load_history=load_history))
    _offer(query="how long will it take", is_first_turn=False)
    assert calls[0][1] == "my tenant has not paid rent"


# --- What is on it ----------------------------------------------------------

def test_dropdown_lists_every_case_type_with_unique_values():
    options = offer_card("family")["case_type"]["options"]
    assert [(o["value"], o["label"]) for o in options] == CLIENT_CASE_TYPES
    assert len({o["value"] for o in options}) == len(options)
    assert options[-1]["value"] == "other"


@pytest.mark.parametrize("read", ["other", "divorce", "", None])
def test_unclear_or_unknown_case_type_selects_nothing(read):
    assert offer_card(read)["case_type"]["suggested"] is None


@pytest.mark.parametrize("pin,ok", [
    ("411001", True), ("110001", True), ("011001", False), ("41100", False),
    ("4110011", False), ("41100a", False), ("", False),
])
def test_pin_code_pattern(pin, ok):
    assert bool(re.match(offer_card(None)["pin_code"]["pattern"], pin)) is ok


def test_a_profile_pin_code_is_confirmed_not_assumed():
    """The case may be in another city than the one on the profile."""
    confirm = offer_card(None)["pin_code"]["from_profile"]
    assert confirm["question"] == "Is your case in this area?"
    assert [o["value"] for o in confirm["options"]] == ["yes", "no"]
    assert confirm["other_label"]


# --- How it reaches the app -------------------------------------------------

def test_the_card_travels_inside_the_role_question_when_both_apply():
    question, card = {"type": "role_question", "data": {"question": "q"}}, offer_card("family")
    assert attach_offer(question, card) == [
        {"type": "role_question", "data": {"question": "q", "if_non_lawyer": card}}]
    assert "if_non_lawyer" not in question["data"]
    assert attach_offer(question, None) == [question]
    assert attach_offer(None, card) == [{"type": "lawyer_offer", "data": card}]
    assert attach_offer(None, None) == []


def _stream(monkeypatch, user_role, suggestions_take=0.0):
    """Events of the real run_chat_pipeline, served from the answer cache."""
    import core.chat_runner as cr
    from core.response_cache import CacheEntry

    async def nothing(*a, **k):
        return 0

    async def suggestions(*a, **k):
        await asyncio.sleep(suggestions_take)
        return ["What next?"]
    entry = CacheEntry(response="The answer.", source_metadata=[], agents_used=["Legislation"],
                       tokens_consumed=5)
    monkeypatch.setattr(cr.response_cache, "get", lambda *a, **k: entry)
    monkeypatch.setattr(cr, "chat_store", SimpleNamespace(save_turn=nothing, log_request=nothing))

    async def collect():
        i = cr.ChatRunnerInputs(agent_graph=None, query=DIVORCE, thread_id="t-offer",
                                is_first_turn=True, endpoint_name="/pyapi/search/stream",
                                user_role=user_role)
        return [json.loads(c[6:]) async for c in cr.run_chat_pipeline(i, None, suggestions, None, {})]
    events = asyncio.run(collect())
    return [e["type"] for e in events], {e["type"]: e for e in events}


def test_stream_known_non_lawyer_gets_the_card_before_done(monkeypatch, reads):
    reads()
    types, events = _stream(monkeypatch, "non_lawyer")
    assert types.index("response") < types.index("lawyer_offer") < types.index("done")
    assert "role_question" not in types


def test_stream_unknown_role_gets_one_question_carrying_the_card(monkeypatch, reads):
    reads()
    types, events = _stream(monkeypatch, None)
    assert types.count("role_question") == 1 and "lawyer_offer" not in types
    assert events["role_question"]["data"]["if_non_lawyer"]["case_type"]["suggested"] == "family"


def test_stream_lawyer_gets_neither(monkeypatch, reads):
    reads()
    types, _ = _stream(monkeypatch, "lawyer")
    assert "role_question" not in types and "lawyer_offer" not in types


def test_stream_answer_and_role_question_survive_a_failed_reading(monkeypatch, reads):
    reads(error=RuntimeError("model down"))
    types, events = _stream(monkeypatch, None)
    assert types[-1] == "done" and events["response"]["content"] == "The answer."
    assert "if_non_lawyer" not in events["role_question"]["data"]


def test_stream_a_reading_no_slower_than_the_suggestions_is_never_cut(monkeypatch, reads):
    """15 Dec 2026: the model was slow, the reading was cut at 6 s and the card
    lost, while the stream went on waiting 28 s for the suggestions."""
    reads(delay=0.4)
    monkeypatch.setattr(lo, "EXTRA_WAIT_S", 0.1)
    types, _ = _stream(monkeypatch, "non_lawyer", suggestions_take=0.5)
    assert types.index("followup_suggestions") < types.index("lawyer_offer") < types.index("done")


def test_stream_stops_waiting_for_a_reading_that_is_too_slow(monkeypatch, reads):
    reads(delay=0.6)
    monkeypatch.setattr(lo, "EXTRA_WAIT_S", 0.05)
    types, events = _stream(monkeypatch, None)
    assert types[-1] == "done" and "if_non_lawyer" not in events["role_question"]["data"]


def test_card_blocks_an_automatic_rerun():
    """It shows something to the user, so a run that sent it is never re-queued."""
    from core.run_store import SAFE_PRE_OUTPUT_TYPES
    assert "lawyer_offer" not in SAFE_PRE_OUTPUT_TYPES
