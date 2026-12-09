"""Bench Research's model call (core/bench_research_llm.py): one setting, a
request valid on both models, no fallback, and the served model checked.
A fake client stands in for Google; nothing here calls the API."""

from __future__ import annotations

import inspect
import os
from types import SimpleNamespace

import pytest
from google.genai import errors

from core import bench_research_llm as B
from core import settings as S


def _resp(model_version="gemini-3.5-flash-lite", finish="STOP", text='{"ok": true}', thinking=0):
    return SimpleNamespace(
        model_version=model_version, text=text, response_id="r1",
        candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name=finish))],
        usage_metadata=SimpleNamespace(prompt_token_count=1000, candidates_token_count=200,
                                       thoughts_token_count=thinking),
        model_status=None)


class FakeModels:
    def __init__(self, reply):
        self.reply, self.calls = reply, []

    def generate_content(self, *, model, contents, config):
        self.calls.append((model, config))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    def get(self, *, model):
        self.calls.append((model, None))
        if isinstance(self.reply, Exception):
            raise self.reply
        return SimpleNamespace(name=f"models/{model}", display_name=model, version="x")


def _client(reply):
    return SimpleNamespace(models=FakeModels(reply))


def _api_error(cls, code, status):
    return cls(code, {"error": {"code": code, "message": f"{status} test", "status": status}})


# -- the setting ---------------------------------------------------------------

@pytest.mark.skipif("BENCH_RESEARCH_MODEL" in os.environ or "BENCH_RESEARCH_THINKING_LEVEL" in os.environ,
                    reason="the env overrides the defaults")
def test_defaults_are_flash_lite_at_low():
    assert (S.BENCH_RESEARCH_MODEL, S.BENCH_RESEARCH_THINKING_LEVEL) == ("gemini-3.5-flash-lite", "low")
    assert B.resolve() == B.BenchModel("gemini-3.5-flash-lite", "low")


def test_changing_only_the_model_setting_switches_to_38_flash(monkeypatch):
    monkeypatch.setattr(S, "BENCH_RESEARCH_MODEL", "gemini-3.8-flash")
    bm = B.resolve()
    assert bm == B.BenchModel("gemini-3.8-flash", "low")
    c = _client(_resp("gemini-3.8-flash"))
    out = B.generate(c, "x")
    assert c.models.calls[0][0] == "gemini-3.8-flash" and out.model_version == "gemini-3.8-flash"


@pytest.mark.parametrize("model", list(B.SUPPORTED))
def test_request_has_only_parameters_both_models_accept(model):
    cfg = B.generation_config(B.resolve(model, "low"), response_schema={"type": "OBJECT"})
    sent = cfg.model_dump(exclude_none=True)
    assert set(sent) == {"max_output_tokens", "thinking_config", "response_mime_type", "response_schema"}
    for removed in ("temperature", "top_p", "top_k", "candidate_count", "presence_penalty",
                    "frequency_penalty", "seed"):
        assert getattr(cfg, removed) is None
    assert cfg.thinking_config.thinking_budget is None
    assert cfg.thinking_config.thinking_level.name == "LOW"


def test_the_module_does_not_use_the_chat_tiers():
    src = inspect.getsource(B).replace(B.__doc__, "")
    assert "GEMINI_MODELS" not in src and "get_gemini_flash" not in src and "core.clients" not in src


# -- refused before any call -------------------------------------------------------

@pytest.mark.parametrize("model", ["gemini-2.5-flash", "gemini-3.5-flash", "gemini-3.6-flash", "",
                                   "anthropic:claude-sonnet-5"])
def test_a_model_not_checked_is_refused_before_any_call(model):
    c = _client(_resp())
    with pytest.raises(B.ModelNotSupported):
        B.generate(c, "x", bm=B.resolve(model, "low"))
    assert c.models.calls == []


def test_minimal_thinking_on_38_flash_is_refused_not_raised_to_low():
    with pytest.raises(B.ModelNotSupported, match="minimal"):
        B.resolve("gemini-3.8-flash", "minimal")
    assert B.resolve("gemini-3.5-flash-lite", "minimal").thinking_level == "minimal"


# -- no fallback ---------------------------------------------------------------------

def test_model_not_found_is_an_error_and_no_other_model_is_tried():
    c = _client(_api_error(errors.ClientError, 404, "NOT_FOUND"))
    with pytest.raises(B.ModelUnavailable, match="gemini-3.8-flash"):
        B.generate(c, "x", bm=B.resolve("gemini-3.8-flash", "low"))
    assert [m for m, _ in c.models.calls] == ["gemini-3.8-flash"]


def test_check_available_reports_a_missing_model():
    with pytest.raises(B.ModelUnavailable):
        B.check_available(_client(_api_error(errors.ClientError, 404, "NOT_FOUND")), B.resolve())
    assert B.check_available(_client(_resp()), B.resolve("gemini-3.8-flash", "low"))["display_name"] \
        == "gemini-3.8-flash"


@pytest.mark.parametrize("served", ["gemini-3.5-flash-lite",              # routed elsewhere
                                    "gemini-3.8-flash-preview-11-2026",    # a longer name is not the model
                                    "", None])                            # cannot tell
def test_an_answer_from_any_other_model_stops(served):
    c = _client(_resp(served))
    with pytest.raises(B.ModelMismatch) as ei:
        B.generate(c, "x", bm=B.resolve("gemini-3.8-flash", "low"))
    assert ei.value.requested == "gemini-3.8-flash"
    assert len(c.models.calls) == 1


def test_a_stop_short_of_finishing_is_an_error_not_a_result():
    with pytest.raises(B.IncompleteResponse, match="MAX_TOKENS"):
        B.generate(_client(_resp(finish="MAX_TOKENS")), "x", bm=B.resolve("gemini-3.5-flash-lite", "low"))


def test_only_rate_limits_server_errors_and_timeouts_are_retried():
    assert B.is_transient(_api_error(errors.ServerError, 503, "UNAVAILABLE"))
    assert B.is_transient(_api_error(errors.ClientError, 429, "RESOURCE_EXHAUSTED"))
    assert B.is_transient(TimeoutError())
    assert not B.is_transient(_api_error(errors.ClientError, 404, "NOT_FOUND"))
    assert not B.is_transient(_api_error(errors.ClientError, 400, "INVALID_ARGUMENT"))
    assert not B.is_transient(B.ModelMismatch("a", "b"))
    assert not B.is_transient(B.IncompleteResponse("a", "MAX_TOKENS"))


# -- what is saved ---------------------------------------------------------------------

def test_a_matching_answer_carries_model_version_thinking_level_and_cost():
    out = B.generate(_client(_resp("models/gemini-3.5-flash-lite", thinking=50)), "x",
                     bm=B.resolve("gemini-3.5-flash-lite", "low"))
    rec = out.record()
    assert rec["model_requested"] == rec["model_version"] == "gemini-3.5-flash-lite"
    assert rec["thinking_level"] == "low" and rec["finish_reason"] == "STOP"
    assert out.usage == {"input": 1000, "output": 200, "thinking": 50}
    assert out.usd == pytest.approx((1000 * 0.30 + 250 * 2.50) / 1e6)


def test_extractor_version_is_bumped():
    from core.judgment_facts import EXTRACTOR_VERSION, FactRow
    assert EXTRACTOR_VERSION == "jf-1"
    assert FactRow("judgments", "r1").model_version == ""
