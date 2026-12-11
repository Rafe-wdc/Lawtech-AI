"""The brief's one model call.

Same discipline as ``core/bench_research_llm.py``, whose guard it reuses: the
model comes from ``settings.CASE_BRIEF_MODEL``, the response must come from that
model (Google routes retired names to other models without an error), the
answer must be complete (``finish_reason == STOP``) and parse under the
``BriefDraft`` schema. Nothing falls back to another model; a failure is a
failed job the advocate can see, not a quietly different brief.

Transient errors (429, 5xx, timeouts) are retried on the same model a bounded
number of times with a short backoff; everything else is raised at once.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from core.bench_research_llm import (
    BenchModel, BenchModelError, IncompleteResponse, ModelMismatch, ModelNotSupported, ModelUnavailable,
    SUPPORTED, generate, is_transient, make_client,
)
from core.case_brief_schema import BriefDraft
from core.logger import get_logger, short_err

log = get_logger("CaseBriefLLM")

TRANSIENT_RETRIES = 2
TRANSIENT_BACKOFF_S = (5.0, 20.0)


class BriefModelError(RuntimeError):
    """The configured brief model cannot be used as configured."""


class BriefParseError(RuntimeError):
    """The model answered, but not in the shape the schema demands."""


@dataclass
class BriefLLMResult:
    draft: BriefDraft
    model_requested: str
    model_version: str
    thinking_level: str
    usage: dict[str, int]
    usd: float
    finish_reason: str
    response_id: Optional[str] = None
    attempts: int = 1
    raw_chars: int = 0
    extra: dict[str, Any] = field(default_factory=dict)


def resolve_model(model: Optional[str] = None, thinking_level: Optional[str] = None) -> BenchModel:
    """``CASE_BRIEF_MODEL`` / ``CASE_BRIEF_THINKING_LEVEL`` checked against the
    models this code has been run on. Raises ``BriefModelError`` before any call."""
    if model is None or thinking_level is None:
        from core import settings as S
        model = S.CASE_BRIEF_MODEL if model is None else model
        thinking_level = S.CASE_BRIEF_THINKING_LEVEL if thinking_level is None else thinking_level
    m = (model or "").strip().lower()
    m = m[len("models/"):] if m.startswith("models/") else m
    level = (thinking_level or "").strip().lower()
    if m not in SUPPORTED:
        raise BriefModelError(
            f"CASE_BRIEF_MODEL={model!r} is not a model the brief has been run on "
            f"({', '.join(SUPPORTED)}). Add it to SUPPORTED in core/bench_research_llm.py with the "
            f"thinking levels Google lists for it. Nothing falls back to another model.")
    if level not in SUPPORTED[m]:
        raise BriefModelError(
            f"CASE_BRIEF_THINKING_LEVEL={thinking_level!r} is not accepted by {m} "
            f"(it takes {', '.join(SUPPORTED[m])}).")
    return BenchModel(m, level)


def _parse(text: str) -> BriefDraft:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise BriefParseError(f"model output is not JSON: {short_err(e)}") from e
    try:
        return BriefDraft.model_validate(data)
    except Exception as e:  # pydantic ValidationError
        raise BriefParseError(f"model output does not match the brief schema: {short_err(e)}") from e


def call_brief_model(contents: Any, *, client=None, bm: Optional[BenchModel] = None,
                     max_output_tokens: Optional[int] = None, timeout_ms: Optional[int] = None,
                     sleep: Callable[[float], None] = time.sleep) -> BriefLLMResult:
    """One brief: ``contents`` is the prompt (system text + evidence pack already
    joined by the caller). Returns the parsed draft with the model record.

    Raises ``BriefModelError`` (configuration, availability, mismatch),
    ``BriefParseError`` (shape) or the SDK's own error after the retries."""
    from core import settings as S
    bm = bm or resolve_model()
    max_out = max_output_tokens or S.CASE_BRIEF_MAX_OUTPUT_TOKENS
    if client is None:
        client = make_client(timeout_ms=timeout_ms or min(S.CASE_BRIEF_TIMEOUT_SEC, 900) * 1000)
    attempt = 0
    while True:
        attempt += 1
        try:
            resp = generate(client, contents, bm=bm, response_schema=BriefDraft, max_output_tokens=max_out)
            break
        except (ModelNotSupported, ModelUnavailable, ModelMismatch) as e:
            raise BriefModelError(str(e)) from e
        except IncompleteResponse as e:
            if e.finish_reason == "MAX_TOKENS" and attempt <= TRANSIENT_RETRIES:
                log.warning("Brief model hit the output limit; retrying once", model=bm.model, attempt=attempt)
                continue
            raise BriefModelError(str(e)) from e
        except BenchModelError as e:                          # pragma: no cover - other guard errors
            raise BriefModelError(str(e)) from e
        except Exception as e:                                # noqa: BLE001 - SDK / network
            if is_transient(e) and attempt <= TRANSIENT_RETRIES:
                delay = TRANSIENT_BACKOFF_S[min(attempt - 1, len(TRANSIENT_BACKOFF_S) - 1)]
                log.warning("Brief model call transient failure; retrying", model=bm.model,
                            attempt=attempt, retry_in_s=delay, error=short_err(e))
                sleep(delay)
                continue
            raise
    draft = _parse(resp.text)
    log.info("Brief model answered", model=resp.model_version, attempts=attempt,
             tokens_in=resp.usage.get("input"), tokens_out=resp.usage.get("output"),
             thinking=resp.usage.get("thinking"), usd=resp.usd)
    return BriefLLMResult(draft=draft, model_requested=resp.model_requested, model_version=resp.model_version,
                          thinking_level=resp.thinking_level, usage=resp.usage, usd=resp.usd,
                          finish_reason=resp.finish_reason, response_id=resp.response_id,
                          attempts=attempt, raw_chars=len(resp.text or ""))


__all__ = ["BriefLLMResult", "BriefModelError", "BriefParseError", "call_brief_model", "resolve_model"]
