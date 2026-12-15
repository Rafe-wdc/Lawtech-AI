"""Identity for the case workspace: who owns the case being touched.

The owner of every case is the ``userId`` claim of Node's access token, sent as
``Authorization: Bearer <jwt>``. How the token is checked depends on
``CASE_AUTH_MODE``:

* ``jwt`` (default): the HS256 signature is verified here with
  ``CASE_JWT_SECRET``.
* ``node``: Node's user service is asked (``CASE_NODE_VERIFY_URL``, Node's
  ``POST /v2/api/user/auths/verify-token``) whether the token is genuine,
  unexpired, issued to the ``userId`` it carries, and that user exists and is
  not blocked. Only a 200 with ``status: true`` is accepted. This server holds no
  signing secret. A confirmed token is remembered for a short while (never past
  its ``exp``) under its sha256, never in clear.

There is no bare-id or unsigned mode: if the feature is on and the chosen mode
is not configured, every case route fails closed with 403. Status contract
(the one the user-memory feature agreed with Node on 2026-10-28, plus codes):
403 = feature off or unconfigured on this server; 401 ``token_missing`` /
``token_invalid`` / ``token_expired`` (the app refreshes and retries on
``token_expired``); 403 ``user_blocked``; 503 ``auth_unavailable`` when Node
cannot be asked (fail closed, retry later; the user is not signed out).

Tokens, emails and Node's answers are never logged; user ids only.

Settings are read from ``core.settings`` at call time (not import time) so
tests can monkeypatch them the way the existing suites do.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from typing import Mapping, Optional

from fastapi import HTTPException, Request

from core import settings as _settings
from core.jwt_auth import USER_ID_RE, b64url_decode, verify_hs256
from core.logger import get_logger, short_err

log = get_logger("CaseAuth")

# Outcomes of verify_case_bearer(). Only AUTH_OK carries a user id.
AUTH_OK = "ok"
AUTH_ABSENT = "absent"              # no Authorization header -> 401 token_missing
AUTH_INVALID = "invalid"            # forged / malformed / not this user's -> 401 token_invalid
AUTH_EXPIRED = "expired"            # genuine but past exp -> 401 token_expired (refresh + retry)
AUTH_BLOCKED = "blocked"            # Node: user blocked -> 403 user_blocked
AUTH_UNAVAILABLE = "unavailable"    # Node unreachable / odd answer: fail closed -> 503
AUTH_UNCONFIGURED = "unconfigured"  # flag on, mode not configured: fail closed -> 403
AUTH_OFF = "off"                    # CASE_WORKSPACE_ENABLED not set -> 403 (router is normally not even mounted)

MODES = ("jwt", "node")

# Large enough to accept any expired-but-genuine token; used only to tell
# "expired" from "forged" after the strict check failed (jwt mode).
_EXPIRED_PROBE_LEEWAY_S = 10 * 365 * 86400.0


def feature_enabled() -> bool:
    return bool(getattr(_settings, "CASE_WORKSPACE_ENABLED", False))


def auth_mode() -> str:
    """``jwt`` | ``node``; anything else is returned as-is and fails closed."""
    return (getattr(_settings, "CASE_AUTH_MODE", "jwt") or "jwt").strip().lower()


def jwt_secret() -> str:
    return (getattr(_settings, "CASE_JWT_SECRET", "") or "").strip()


def node_verify_url() -> str:
    return (getattr(_settings, "CASE_NODE_VERIFY_URL", "") or "").strip()


def node_verify_timeout_s() -> float:
    try:
        return min(30.0, max(0.5, float(getattr(_settings, "CASE_NODE_VERIFY_TIMEOUT_S", 5))))
    except (TypeError, ValueError):
        return 5.0


def node_verify_cache_s() -> float:
    try:
        return max(0.0, float(getattr(_settings, "CASE_NODE_VERIFY_CACHE_S", 120)))
    except (TypeError, ValueError):
        return 120.0


def jwt_claims() -> tuple[str, ...]:
    raw = (getattr(_settings, "CASE_JWT_CLAIM", "") or "").strip()
    if not raw:
        return ("userId",)
    return tuple(c.strip() for c in raw.split(",") if c.strip()) or ("userId",)


def jwt_role_claim() -> str:
    return getattr(_settings, "CASE_JWT_ROLE_CLAIM", "role") or "role"


def jwt_leeway_s() -> float:
    try:
        return max(0.0, float(getattr(_settings, "CASE_JWT_LEEWAY_S", 30)))
    except (TypeError, ValueError):
        return 30.0


def auth_configured() -> bool:
    mode = auth_mode()
    if mode == "jwt":
        return bool(jwt_secret())
    if mode == "node":
        return node_verify_url().lower().startswith(("https://", "http://"))
    return False


def _header(headers: Mapping[str, str], name: str) -> str:
    # Starlette headers are case-insensitive; plain dicts (tests) may not be.
    v = headers.get(name) or headers.get(name.lower()) or headers.get(name.title())
    return (v or "").strip()


# ------------------------------------------------------------ token payload

def _payload(token: str) -> Optional[dict]:
    """The token's payload WITHOUT any signature check, or None if malformed.

    Callers either have verified the token already, or (node mode) only use it
    to learn which userId to ask Node about; Node's answer is what counts."""
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return None
        payload = json.loads(b64url_decode(parts[1]))
        return payload if isinstance(payload, dict) else None
    except Exception:
        return None


def _claim_user_id(payload: dict) -> str:
    """Same rule as ``verify_hs256``: first present claim, cast to str, checked."""
    for claim in jwt_claims():
        v = payload.get(claim)
        if v is None or v == "" or isinstance(v, bool):
            continue
        v = str(v)  # numeric primary key -> string user id
        return v if USER_ID_RE.match(v) else ""
    return ""


def _number(v) -> Optional[float]:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v)


# ------------------------------------------------------------ node mode

_cache: dict[str, tuple[str, float]] = {}   # sha256(token) -> (user_id, monotonic deadline)
_cache_lock = threading.Lock()
_CACHE_MAX = 10_000

_client = None
_client_lock = threading.Lock()


def _reset_node_cache() -> None:
    """Tests only."""
    with _cache_lock:
        _cache.clear()


def _cache_get(key: str) -> str:
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[1] > now:
            return hit[0]
        if hit:
            _cache.pop(key, None)
    return ""


def _cache_put(key: str, user_id: str, ttl_s: float) -> None:
    if ttl_s <= 0:
        return
    now = time.monotonic()
    with _cache_lock:
        if len(_cache) >= _CACHE_MAX:
            for k in [k for k, (_, dl) in _cache.items() if dl <= now]:
                _cache.pop(k, None)
            if len(_cache) >= _CACHE_MAX:
                _cache.clear()
        _cache[key] = (user_id, now + ttl_s)


def _http_client():
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                import httpx
                _client = httpx.Client(follow_redirects=False)
    return _client


def _node_post(url: str, token: str, user_id: str, timeout_s: float) -> tuple[int, object]:
    """POST to Node's verify-token. (http status, parsed JSON or None).
    Raises on network errors. Replaced in tests."""
    body_uid: object = int(user_id) if user_id.isdigit() and len(user_id) < 19 else user_id
    r = _http_client().post(
        url,
        headers={"accesstoken": token, "Content-Type": "application/json"},
        json={"userId": body_uid},
        timeout=timeout_s,
    )
    try:
        body = r.json()
    except Exception:
        body = None
    return r.status_code, body


def _ask_node(token: str, user_id: str) -> str:
    try:
        code, body = _node_post(node_verify_url(), token, user_id, node_verify_timeout_s())
    except Exception as e:
        # The error's type only: a message could echo request headers (the token).
        log.warning("Node token check unreachable", user=user_id[:8], error=type(e).__name__)
        return AUTH_UNAVAILABLE
    if code == 200:
        if isinstance(body, dict) and body.get("status") is True:
            data = body.get("data")
            got = data.get("userId") if isinstance(data, dict) else None
            if got is not None and str(got) != user_id:
                log.warning("Node confirmed a different userId than the token's", user=user_id[:8])
                return AUTH_INVALID
            return AUTH_OK
        log.warning("Node token check: 200 without status true", user=user_id[:8])
        return AUTH_UNAVAILABLE
    # Only Node's own structured refusals count as a verdict on the token; an
    # HTML 404 during a Node deploy, a proxy error or a 5xx is "cannot ask".
    if not (isinstance(body, dict) and body.get("status") is False):
        log.warning("Node token check gave an unexpected answer", user=user_id[:8], http=code)
        return AUTH_UNAVAILABLE
    node_code = str(body.get("code") or "")
    if code == 401:
        return AUTH_EXPIRED if node_code == "ACCESS_EXPIRED" else AUTH_INVALID
    if code == 403:
        return AUTH_BLOCKED if node_code == "USER_BLOCKED" else AUTH_INVALID
    if code in (400, 404):
        return AUTH_INVALID
    log.warning("Node token check failed", user=user_id[:8], http=code)
    return AUTH_UNAVAILABLE


def _verify_with_node(token: str) -> tuple[str, str]:
    payload = _payload(token)
    if payload is None:
        return "", AUTH_INVALID
    uid = _claim_user_id(payload)
    if not uid:
        return "", AUTH_INVALID
    now = time.time()
    exp = _number(payload.get("exp"))
    if exp is not None and exp + jwt_leeway_s() < now:
        return "", AUTH_EXPIRED  # no need to ask Node
    key = hashlib.sha256(token.encode("utf-8")).hexdigest()
    if _cache_get(key) == uid:
        return uid, AUTH_OK
    status = _ask_node(token, uid)
    if status != AUTH_OK:
        return "", status
    ttl = node_verify_cache_s()
    if exp is not None:
        ttl = min(ttl, exp - now)
    _cache_put(key, uid, ttl)
    return uid, AUTH_OK


# ------------------------------------------------------------ both modes

def _verify_locally(token: str) -> tuple[str, str]:
    secret = jwt_secret()
    uid = verify_hs256(token, secret, jwt_claims(), jwt_leeway_s())
    if uid:
        return uid, AUTH_OK
    if verify_hs256(token, secret, jwt_claims(), _EXPIRED_PROBE_LEEWAY_S):
        return "", AUTH_EXPIRED  # genuine signature, only the clock failed
    return "", AUTH_INVALID


def verify_case_bearer(headers: Mapping[str, str]) -> tuple[str, str]:
    """(user_id, status) for this request's identity headers."""
    if not feature_enabled():
        return "", AUTH_OFF
    if not auth_configured():
        return "", AUTH_UNCONFIGURED
    auth = _header(headers, "Authorization")
    if not auth:
        return "", AUTH_ABSENT
    if not auth.lower().startswith("bearer "):
        return "", AUTH_INVALID
    token = auth[7:].strip()
    if not token:
        return "", AUTH_INVALID
    if auth_mode() == "node":
        uid, status = _verify_with_node(token)
    else:
        uid, status = _verify_locally(token)
    if status != AUTH_OK:
        return "", status
    hinted = _header(headers, "X-User-Id")
    if hinted and hinted != uid:
        log.warning("X-User-Id does not match the token's userId", user=uid[:8])
        return "", AUTH_INVALID
    return uid, AUTH_OK


_warned_unconfigured = False

_401 = {
    AUTH_ABSENT: ("token_missing", "Access token missing (Authorization: Bearer <token>)"),
    AUTH_INVALID: ("token_invalid", "Access token invalid; sign in again"),
    AUTH_EXPIRED: ("token_expired", "Access token expired; refresh it and retry"),
}


def resolve_case_user(request: Request) -> str:
    """FastAPI dependency: the verified owner id, or an HTTP error. Never ''."""
    global _warned_unconfigured
    try:
        user_id, status = verify_case_bearer(request.headers)
    except Exception as e:  # defensive: header parsing must never 500
        log.warning("Case identity resolution failed", error=short_err(e))
        user_id, status = "", AUTH_INVALID
    if status == AUTH_OK and user_id:
        try:
            request.state.case_user_id = user_id
        except Exception:
            pass
        return user_id
    if status == AUTH_OFF:
        raise HTTPException(status_code=403, detail="Case workspace is not enabled on this server")
    if status == AUTH_UNCONFIGURED:
        if not _warned_unconfigured:
            _warned_unconfigured = True
            log.error("CASE_WORKSPACE_ENABLED=1 but the sign-in check is not configured "
                      "(CASE_AUTH_MODE=jwt needs CASE_JWT_SECRET; node needs CASE_NODE_VERIFY_URL): "
                      "case routes fail closed", mode=auth_mode()[:16])
        raise HTTPException(status_code=403, detail="Case workspace is enabled but its sign-in check "
                                                    "is not configured on this server")
    if status == AUTH_BLOCKED:
        raise HTTPException(status_code=403, detail={"code": "user_blocked",
                                                     "message": "This account is blocked"})
    if status == AUTH_UNAVAILABLE:
        raise HTTPException(status_code=503, detail={"code": "auth_unavailable",
                                                     "message": "Sign-in check unavailable; retry shortly"})
    code, message = _401.get(status, _401[AUTH_INVALID])
    raise HTTPException(status_code=401, detail={"code": code, "message": message})


# ---------------------------------------------------------------- role (E1)

def _bearer_token(headers: Mapping[str, str]) -> str:
    auth = _header(headers, "Authorization")
    return auth[7:].strip() if auth.lower().startswith("bearer ") else ""


def role_from_token(token: str, claim: str) -> str:
    """The role claim of an ALREADY VERIFIED token, lower-cased, or ''.

    Called only after the same token was verified (here in jwt mode, by Node in
    node mode), so reading the payload without re-checking the signature is
    safe. Unknown values are returned as-is for the caller to reject; nothing is
    inferred."""
    payload = _payload(token)
    if payload is None:
        return ""
    v = payload.get(claim)
    if v is None or isinstance(v, bool):
        return ""
    return str(v).strip().lower()


def verify_case_role(headers: Mapping[str, str]) -> str:
    """The verified caller's role (``advocate`` | ``associate``) or ''. A missing
    or unknown role is '' (the approval routes answer 403 for it); it never
    defaults to a role."""
    user_id, status = verify_case_bearer(headers)
    if status != AUTH_OK or not user_id:
        return ""
    return _known_role(_bearer_token(headers))


def _known_role(token: str) -> str:
    from config.case_rules import ROLES
    role = role_from_token(token, jwt_role_claim())
    return role if role in ROLES else ""


def resolve_case_role(request: Request) -> str:
    """FastAPI dependency: the caller's role or ''. Use after ``resolve_case_user``
    (which has already turned an invalid token into 401/403/503 and recorded the
    verified user on ``request.state``, so the token is not checked twice)."""
    try:
        if getattr(request.state, "case_user_id", ""):
            return _known_role(_bearer_token(request.headers))
        return verify_case_role(request.headers)
    except Exception as e:  # defensive: never 500 on a header
        log.warning("Case role resolution failed", error=short_err(e))
        return ""
