"""Lawyer / non-lawyer: when to ask, and never to guess in place of asking.

The user's answer is the truth. It is kept on their platform profile and the
app sends it as `user_role` with every request. The classifier only decides
whether the question is worth asking: a clear lawyer signal leaves it out,
everything else (lay-sounding or signal-free, which is what a casually-typing
lawyer looks like) is asked until the app sends an answer.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from core import user_role as ur
from core.user_role import (
    ROLE_LAWYER, ROLE_NON_LAWYER, ROLE_UNKNOWN,
    guess_role, normalise_role, role_question_event, should_ask,
)


@pytest.fixture(autouse=True)
def _flag_on(monkeypatch):
    monkeypatch.setenv("USER_ROLE_QUESTION", "1")


LAWYER_QUERIES = [
    "My client is facing a criminal case under Section 420 IPC for alleged cheating. "
    "Give me arguments to defend the client.",
    "Prepare writ petition for Mandamus, refer the attached pdf and prepare drafts as Parts A to V "
    "with preliminary objections and interim relief",
    "Whether FIR u/s 420 r/w 120-B IPC can be quashed, see (2021) 14 SCC 626",
    "Draft a written statement on behalf of the defendant with para-wise reply",
    "is anticipatory bail maintainable, 2024 INSC 32 relied on by the other side",
]

NON_LAWYER_QUERIES = [
    "My tenant in Pune has not paid rent for 8 months and refuses to vacate. What can I do?",
    "my husband is threatening me, do i need a lawyer to file a complaint",
    "builder not giving possession, can i file a case? please help",
]

NO_SIGNAL_QUERIES = [
    "What is the punishment under Section 316(2) BNS?",
    "Explain the doctrine of basic structure",
    "bail chahiye 420 me kya karna hoga",          # a lawyer typing casually looks like this
    "add relevant case laws",
]


@pytest.mark.parametrize("q", LAWYER_QUERIES)
def test_clear_lawyer_is_not_asked(q):
    g = guess_role(q)
    assert g.role == ROLE_LAWYER and g.confidence >= ur.LAWYER_CONFIDENT, (g, q)
    assert role_question_event(q, None) is None


@pytest.mark.parametrize("q", NON_LAWYER_QUERIES)
def test_lay_sounding_query_is_asked(q):
    assert guess_role(q).role == ROLE_NON_LAWYER
    ev = role_question_event(q, None)
    assert ev and ev["type"] == "role_question"
    assert ev["data"]["guess"] == ROLE_NON_LAWYER


@pytest.mark.parametrize("q", NO_SIGNAL_QUERIES)
def test_query_with_no_signal_is_asked_not_guessed(q):
    assert guess_role(q).role == ROLE_UNKNOWN
    assert role_question_event(q, None)["data"]["guess"] == ROLE_UNKNOWN


def test_lawyer_describing_a_clients_family_dispute_is_a_lawyer():
    g = guess_role("My client's husband deserted her in 2019, what can I do for maintenance")
    assert g.role == ROLE_LAWYER


def test_weak_lawyer_signal_alone_still_asks():
    q = "is the suit maintainable"
    g = guess_role(q)
    assert g.role == ROLE_LAWYER and g.confidence < ur.LAWYER_CONFIDENT
    assert role_question_event(q, None) is not None


@pytest.mark.parametrize("answer", ["lawyer", "non_lawyer", "Advocate", "non-lawyer"])
def test_an_answer_from_the_profile_stops_the_question(answer):
    q = NON_LAWYER_QUERIES[0]
    assert role_question_event(q, answer) is None
    assert not should_ask(answer, guess_role(q))


@pytest.mark.parametrize("value", ["skip", "judge", "", None])
def test_anything_else_is_no_answer_and_still_asks(value):
    """There is no Skip: the question stays until the user answers it."""
    assert normalise_role(value) is None
    assert role_question_event(NON_LAWYER_QUERIES[0], value) is not None


def test_event_shape_has_two_answers_and_no_skip():
    data = role_question_event(NON_LAWYER_QUERIES[0], None)["data"]
    assert data["question"]
    assert [o["value"] for o in data["options"]] == ["lawyer", "non_lawyer"]
    assert 0 < data["confidence"] <= 1 and data["signals"]


def test_off_by_default(monkeypatch):
    monkeypatch.delenv("USER_ROLE_QUESTION", raising=False)
    assert role_question_event(NON_LAWYER_QUERIES[0], None) is None


def test_empty_query_is_safe():
    assert guess_role("").role == ROLE_UNKNOWN
    assert guess_role(None).role == ROLE_UNKNOWN


def test_request_model_accepts_user_role():
    from core.gateway import SearchRequest
    assert SearchRequest(Promptquery="hi", user_role="lawyer").user_role == "lawyer"
    assert SearchRequest(Promptquery="hi").user_role is None


# --- In the stream ----------------------------------------------------------

def _stream(monkeypatch, user_role):
    """Event types from the real run_chat_pipeline, served from the answer
    cache so that no model is called."""
    import core.chat_runner as cr
    from core.response_cache import CacheEntry

    async def nothing(*a, **k):
        return 0
    entry = CacheEntry(response="The answer.", source_metadata=[], agents_used=["Legislation"],
                       tokens_consumed=5)
    monkeypatch.setattr(cr.response_cache, "get", lambda *a, **k: entry)
    monkeypatch.setattr(cr, "chat_store", SimpleNamespace(save_turn=nothing, log_request=nothing))

    async def collect():
        i = cr.ChatRunnerInputs(agent_graph=None, query=NON_LAWYER_QUERIES[0], thread_id="t-role",
                                is_first_turn=True, endpoint_name="/pyapi/search/stream",
                                user_role=user_role)
        return [json.loads(c[6:])["type"] async for c in cr.run_chat_pipeline(
            i, None, nothing, None, {})]
    return asyncio.run(collect())


def test_stream_asks_after_the_answer_and_before_done(monkeypatch):
    types = _stream(monkeypatch, None)
    assert types.index("response") < types.index("role_question") < types.index("done")
    assert "role_question" not in _stream(monkeypatch, "non_lawyer")


@pytest.mark.parametrize("endpoint", ["/pyapi/search/stream", "/pyapi/chat"])
def test_background_run_carries_the_role_to_the_pipeline(monkeypatch, endpoint):
    """The runner rebuilds the request from the stored row: a role missing
    there would ask people who have already answered."""
    import core.chat_runner as cr
    from core.run_executor import PipelineExecutor
    seen = []

    async def fake_pipeline(inputs, **kwargs):
        seen.append(inputs.user_role)
        yield 'data: {"type": "done"}\n\n'
    monkeypatch.setattr(cr, "run_chat_pipeline", fake_pipeline)

    async def go(request):
        run = SimpleNamespace(request=request, thread_id="t-bg", user_id="u", run_id="r",
                              endpoint=endpoint)
        async for _ in PipelineExecutor(None)(SimpleNamespace(run=run, secrets=None)):
            pass
    asyncio.run(go({"query": "hi", "is_first_turn": True, "user_role": "lawyer"}))
    asyncio.run(go({"query": "hi", "is_first_turn": True}))      # a run queued before this change
    assert seen == ["lawyer", None]


def test_question_blocks_an_automatic_rerun():
    """It shows something to the user, so a run that sent it is never re-queued."""
    from core.run_store import SAFE_PRE_OUTPUT_TYPES
    assert "role_question" not in SAFE_PRE_OUTPUT_TYPES
