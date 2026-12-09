"""Bench Research's Gemini call: the bail form extractor and its pilot.

The model is set in ONE place, core/settings.py: BENCH_RESEARCH_MODEL
(default gemini-3.5-flash-lite) and BENCH_RESEARCH_THINKING_LEVEL (default
low). It is separate from the chat's Gemini tiers (GEMINI_MODELS,
get_gemini_flash), which this module does not use. Switching to
gemini-3.8-flash is a change of that one setting: the request built here is
valid on both models.

No fallback, ever:
- a model not in SUPPORTED, or a thinking level that model does not take,
  fails before any call (ModelNotSupported);
- a model Google reports as not found fails (ModelUnavailable); nothing
  retries it with another model;
- every response's model_version must equal the model asked for, else
  ModelMismatch. Google can answer a retired name with another model and no
  error: since 1 Dec 2026 requests to "gemini-2.5-flash" are routed to
  gemini-3.5-flash-lite (that is how the 9 Dec 2026 pilot got Flash-Lite).

Request parameters (Google's docs, read 9 Dec 2026):
- temperature, top_p, top_k: ignored by the backend on Gemini 3.x; not sent.
- candidate_count, presence_penalty, frequency_penalty: an API error on
  3.8 Flash; not sent.
- thinking_budget: replaced by thinking_level on 3.x; not sent.
- thinking_level: 3.5 Flash-Lite takes minimal|low|medium|high (Google's
  default minimal); 3.8 Flash takes low|medium|high (default medium;
  minimal is an error). Always sent explicitly.
- max_output_tokens counts thinking tokens as well as the answer.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from core.logger import get_logger

log = get_logger("BenchResearchLLM")

# Models Bench Research has been checked against, with the thinking levels
# Google lists for each. A new model needs an entry here (and a smoke test)
# before it can be used: its parameters are not assumed.
SUPPORTED: dict[str, tuple[str, ...]] = {
    "gemini-3.5-flash-lite": ("minimal", "low", "medium", "high"),
    "gemini-3.8-flash": ("low", "medium", "high"),
}
DEFAULT_MAX_OUTPUT_TOKENS = 16384


class BenchModelError(RuntimeError):
    """The model setting cannot be honoured. Never retried, never worked around."""


class ModelNotSupported(BenchModelError):
    pass


class ModelUnavailable(BenchModelError):
    pass


class ModelMismatch(BenchModelError):
    def __init__(self, requested: str, served: str):
        self.requested, self.served = requested, served
        super().__init__(
            f"Asked for {requested}, but the response came from "
            f"{served or 'a model the API did not name'}. Stopping: Bench Research never "
            f"uses an answer from another model. Google may be routing {requested} to "
            f"another model (it routes retired names, e.g. gemini-2.5-flash -> "
            f"gemini-3.5-flash-lite since 1 Dec 2026). Set BENCH_RESEARCH_MODEL to a "
            f"model that answers as itself.")


class IncompleteResponse(RuntimeError):
    """The model stopped before finishing (output limit, safety, ...)."""

    def __init__(self, model: str, finish_reason: str):
        self.model, self.finish_reason = model, finish_reason
        super().__init__(f"{model} stopped with finish_reason={finish_reason}, not STOP")


@dataclass(frozen=True)
class BenchModel:
    model: str
    thinking_level: str


@dataclass
class BenchResponse:
    text: str
    model_requested: str
    model_version: str                      # as the API reported it; equal to model_requested
    thinking_level: str
    finish_reason: str
    usage: dict[str, int]                   # input, output, thinking tokens
    usd: float                              # thinking billed as output
    model_status: dict[str, Any] | None = None
    response_id: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def record(self) -> dict[str, Any]:
        """What to save next to every result."""
        return {"model_requested": self.model_requested, "model_version": self.model_version,
                "thinking_level": self.thinking_level, "finish_reason": self.finish_reason,
                "model_status": self.model_status, "response_id": self.response_id}


def _bare(name: str | None) -> str:
    n = (name or "").strip().lower()
    return n[len("models/"):] if n.startswith("models/") else n


def resolve(model: str | None = None, thinking_level: str | None = None) -> BenchModel:
    """The model and thinking level to use: the arguments, else core/settings.py.
    Raises ModelNotSupported before any call if the pair is not valid."""
    if model is None or thinking_level is None:
        from core import settings as S
        model = S.BENCH_RESEARCH_MODEL if model is None else model
        thinking_level = S.BENCH_RESEARCH_THINKING_LEVEL if thinking_level is None else thinking_level
    m, level = _bare(model), (thinking_level or "").strip().lower()
    if m not in SUPPORTED:
        raise ModelNotSupported(
            f"BENCH_RESEARCH_MODEL={model!r} is not a model Bench Research has been checked "
            f"against ({', '.join(SUPPORTED)}). Add it to SUPPORTED in "
            f"core/bench_research_llm.py with the thinking levels Google lists for it. "
            f"Nothing falls back to another model.")
    if level not in SUPPORTED[m]:
        raise ModelNotSupported(
            f"BENCH_RESEARCH_THINKING_LEVEL={thinking_level!r} is not accepted by {m} "
            f"(it takes {', '.join(SUPPORTED[m])}).")
    return BenchModel(m, level)


def generation_config(bm: BenchModel, *, response_schema: Any = None,
                      max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS):
    """The request config. Only parameters both supported models accept: no
    temperature / top_p / top_k / candidate_count / penalties / seed /
    thinking_budget."""
    from google.genai import types
    kw: dict[str, Any] = {
        "max_output_tokens": max_output_tokens,
        "thinking_config": types.ThinkingConfig(thinking_level=bm.thinking_level.upper()),
    }
    if response_schema is not None:
        kw["response_mime_type"] = "application/json"
        kw["response_schema"] = response_schema
    return types.GenerateContentConfig(**kw)


def make_client(api_key: str | None = None, timeout_ms: int = 180_000):
    from google import genai
    from google.genai import types
    if api_key is None:
        from core import settings as S
        api_key = str(S.GOOGLE_API_KEY)
    return genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=timeout_ms))


def _is_not_found(exc: Exception) -> bool:
    code = getattr(exc, "code", None)
    status = str(getattr(exc, "status", "") or "")
    return code == 404 or status == "NOT_FOUND"


def check_available(client, bm: BenchModel) -> dict[str, Any]:
    """Ask Google whether the model exists for this key; ModelUnavailable if not.
    A listed model can still be routed elsewhere, so generate() checks every
    response as well."""
    try:
        info = client.models.get(model=bm.model)
    except Exception as e:                                   # noqa: BLE001 - re-raised below
        if _is_not_found(e):
            raise ModelUnavailable(
                f"Google says {bm.model} is not available to this API key ({e}). "
                f"Not switching to another model.") from e
        raise
    return {"name": getattr(info, "name", None), "display_name": getattr(info, "display_name", None),
            "version": getattr(info, "version", None)}


def is_transient(exc: Exception) -> bool:
    """Worth retrying on the SAME model: rate limit, server error, timeout.
    Never a BenchModelError or an IncompleteResponse."""
    if isinstance(exc, (BenchModelError, IncompleteResponse)):
        return False
    try:
        from google.genai import errors
    except ImportError:                                      # pragma: no cover
        errors = None
    if errors is not None:
        if isinstance(exc, errors.ServerError):
            return True
        if isinstance(exc, errors.ClientError):
            return getattr(exc, "code", None) == 429
    name = type(exc).__name__.lower()
    return "timeout" in name or isinstance(exc, TimeoutError)


def _model_status(resp) -> dict[str, Any] | None:
    ms = getattr(resp, "model_status", None)
    if not ms:
        return None
    stage = getattr(ms, "model_stage", None)
    ret = getattr(ms, "retirement_time", None)
    return {"stage": getattr(stage, "name", None) or (str(stage) if stage else None),
            "retirement_time": ret.isoformat() if hasattr(ret, "isoformat") else ret,
            "message": getattr(ms, "message", None)}


def _usd(model: str, usage: dict[str, int]) -> float:
    from core.token_tracker import _estimate_cost_usd
    return round(_estimate_cost_usd(model, usage["input"], usage["output"] + usage["thinking"]), 6)


def generate(client, contents, *, bm: BenchModel | None = None, response_schema: Any = None,
             max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS) -> BenchResponse:
    """One call on the configured model. Raises ModelUnavailable, ModelMismatch,
    IncompleteResponse, or the SDK's own error; never calls another model."""
    bm = bm or resolve()
    cfg = generation_config(bm, response_schema=response_schema, max_output_tokens=max_output_tokens)
    try:
        resp = client.models.generate_content(model=bm.model, contents=contents, config=cfg)
    except Exception as e:                                   # noqa: BLE001 - re-raised below
        if _is_not_found(e):
            raise ModelUnavailable(
                f"Google says {bm.model} is not available ({e}). Not switching to another model.") from e
        raise
    served = _bare(getattr(resp, "model_version", None))
    if served != bm.model:
        log.warning("bench_model_mismatch", requested=bm.model, served=served or None)
        raise ModelMismatch(bm.model, served)
    cands = getattr(resp, "candidates", None) or []
    fr = getattr(cands[0], "finish_reason", None) if cands else None
    finish = getattr(fr, "name", None) or (str(fr) if fr else "NONE")
    u = getattr(resp, "usage_metadata", None)
    usage = {"input": getattr(u, "prompt_token_count", 0) or 0,
             "output": getattr(u, "candidates_token_count", 0) or 0,
             "thinking": getattr(u, "thoughts_token_count", 0) or 0}
    if finish != "STOP":
        raise IncompleteResponse(bm.model, finish)
    return BenchResponse(text=resp.text or "", model_requested=bm.model, model_version=served,
                         thinking_level=bm.thinking_level, finish_reason=finish, usage=usage,
                         usd=_usd(served, usage), model_status=_model_status(resp),
                         response_id=getattr(resp, "response_id", None))
