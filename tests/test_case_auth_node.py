"""core/case_auth.py, CASE_AUTH_MODE=node: Node's verify-token decides.

Node's contract (VERIFY_TOKEN_API.md, 15 Dec 2026): POST {"userId": n} with the
token in `accesstoken`; 200 + status true = valid; 401 ACCESS_EXPIRED /
INVALID_TOKEN; 403 USER_MISMATCH / USER_BLOCKED; 404 USER_NOT_FOUND; 400 when
userId is missing; 500 on Node failures. Node is replaced by a fake here.
"""
from __future__ import annotations

import logging
import time

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from core import case_auth
from tests.case_support import FakeCaseStore, enable_feature, make_client, mint

URL = "https://node.test/v2/api/user/auths/verify-token"


def _request(headers: dict) -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    return Request({"type": "http", "method": "GET", "path": "/", "headers": raw,
                    "query_string": b"", "state": {}})


class FakeNode:
    """Records calls; answers with a fixed (status, body) or raises."""

    def __init__(self, status=200, body=None, exc=None):
        self.status, self.exc = status, exc
        self.body = body if body is not None else {"status": True, "message": "ok", "data": {"userId": 42}}
        self.calls: list[tuple[str, str, str, float]] = []

    def __call__(self, url, token, user_id, timeout_s):
        self.calls.append((url, token, user_id, timeout_s))
        if self.exc:
            raise self.exc
        return self.status, self.body


@pytest.fixture
def node(monkeypatch):
    enable_feature(monkeypatch, secret="")          # node mode needs no signing secret
    monkeypatch.setattr(case_auth._settings, "CASE_AUTH_MODE", "node", raising=False)
    monkeypatch.setattr(case_auth._settings, "CASE_NODE_VERIFY_URL", URL, raising=False)
    monkeypatch.setattr(case_auth._settings, "CASE_NODE_VERIFY_TIMEOUT_S", 5, raising=False)
    monkeypatch.setattr(case_auth._settings, "CASE_NODE_VERIFY_CACHE_S", 120, raising=False)
    case_auth._reset_node_cache()
    fake = FakeNode()
    monkeypatch.setattr(case_auth, "_node_post", fake)
    yield fake
    case_auth._reset_node_cache()


def _bearer(tok: str) -> dict:
    return {"Authorization": f"Bearer {tok}"}


def _numeric_token(uid: int = 42, **kw) -> str:
    """Node's real tokens carry a numeric userId and are signed with a secret
    this server does not have."""
    return mint(uid, secret="node-only-secret", **kw)


def _raises(headers: dict) -> HTTPException:
    with pytest.raises(HTTPException) as e:
        case_auth.resolve_case_user(_request(headers))
    return e.value


# ----------------------------------------------------------- configuration

def test_node_mode_without_url_fails_closed(node, monkeypatch):
    monkeypatch.setattr(case_auth._settings, "CASE_NODE_VERIFY_URL", "", raising=False)
    assert case_auth.verify_case_bearer(_bearer(_numeric_token()))[1] == case_auth.AUTH_UNCONFIGURED
    assert _raises(_bearer(_numeric_token())).status_code == 403
    assert node.calls == []


def test_unknown_mode_fails_closed(node, monkeypatch):
    monkeypatch.setattr(case_auth._settings, "CASE_AUTH_MODE", "trust-me", raising=False)
    assert case_auth.verify_case_bearer(_bearer(_numeric_token()))[1] == case_auth.AUTH_UNCONFIGURED
    assert node.calls == []


def test_node_mode_ignores_a_local_secret(node, monkeypatch):
    """With a secret also set, a token signed with it is still sent to Node: no
    second way in."""
    monkeypatch.setattr(case_auth._settings, "CASE_JWT_SECRET", "local-secret", raising=False)
    node.status, node.body = 401, {"status": False, "code": "INVALID_TOKEN", "message": "x"}
    tok = mint(42, secret="local-secret")
    assert case_auth.verify_case_bearer(_bearer(tok)) == ("", case_auth.AUTH_INVALID)
    assert len(node.calls) == 1


# ----------------------------------------------------------- happy path + cache

def test_valid_token_is_confirmed_by_node(node):
    tok = _numeric_token(42)
    assert case_auth.verify_case_bearer(_bearer(tok)) == ("42", case_auth.AUTH_OK)
    assert node.calls == [(URL, tok, "42", 5.0)]
    assert case_auth.resolve_case_user(_request(_bearer(tok))) == "42"


def test_confirmed_token_is_cached_by_hash_not_in_clear(node):
    tok = _numeric_token(42)
    for _ in range(5):
        assert case_auth.verify_case_bearer(_bearer(tok)) == ("42", case_auth.AUTH_OK)
    assert len(node.calls) == 1
    assert all(tok not in k and len(k) == 64 for k in case_auth._cache)


def test_cache_off_asks_every_time(node, monkeypatch):
    monkeypatch.setattr(case_auth._settings, "CASE_NODE_VERIFY_CACHE_S", 0, raising=False)
    tok = _numeric_token(42)
    for _ in range(3):
        case_auth.verify_case_bearer(_bearer(tok))
    assert len(node.calls) == 3


def test_cache_never_outlives_the_token(node, monkeypatch):
    tok = _numeric_token(42, ttl=1)                  # exp one second away
    assert case_auth.verify_case_bearer(_bearer(tok))[1] == case_auth.AUTH_OK
    (key, (_, deadline)), = case_auth._cache.items()
    assert deadline - time.monotonic() <= 1.05


def test_refusals_are_not_cached(node):
    tok = _numeric_token(42)
    node.status, node.body = 401, {"status": False, "code": "INVALID_TOKEN", "message": "x"}
    assert case_auth.verify_case_bearer(_bearer(tok))[1] == case_auth.AUTH_INVALID
    node.status, node.body = 200, {"status": True, "data": {"userId": 42}}
    assert case_auth.verify_case_bearer(_bearer(tok)) == ("42", case_auth.AUTH_OK)
    assert len(node.calls) == 2


def test_string_user_ids_are_sent_as_given(node):
    node.body = {"status": True, "data": {"userId": "u-9"}}
    tok = mint("u-9", secret="node-only-secret")
    assert case_auth.verify_case_bearer(_bearer(tok)) == ("u-9", case_auth.AUTH_OK)
    assert node.calls[0][2] == "u-9"


# ----------------------------------------------------------- refusals

@pytest.mark.parametrize("status,body,expected,http,code", [
    (401, {"status": False, "code": "ACCESS_EXPIRED", "message": "x"}, case_auth.AUTH_EXPIRED, 401, "token_expired"),
    (401, {"status": False, "code": "INVALID_TOKEN", "message": "x"}, case_auth.AUTH_INVALID, 401, "token_invalid"),
    (401, {"status": False, "message": "Access token is required."}, case_auth.AUTH_INVALID, 401, "token_invalid"),
    (403, {"status": False, "code": "USER_MISMATCH", "message": "x"}, case_auth.AUTH_INVALID, 401, "token_invalid"),
    (403, {"status": False, "code": "USER_BLOCKED", "message": "x"}, case_auth.AUTH_BLOCKED, 403, "user_blocked"),
    (404, {"status": False, "code": "USER_NOT_FOUND", "message": "x"}, case_auth.AUTH_INVALID, 401, "token_invalid"),
    (400, {"status": False, "message": "userId is required."}, case_auth.AUTH_INVALID, 401, "token_invalid"),
])
def test_node_refusals_map_to_codes(node, status, body, expected, http, code):
    node.status, node.body = status, body
    tok = _numeric_token(42)
    assert case_auth.verify_case_bearer(_bearer(tok)) == ("", expected)
    case_auth._reset_node_cache()
    err = _raises(_bearer(tok))
    assert err.status_code == http and err.detail["code"] == code


@pytest.mark.parametrize("status,body,exc", [
    (500, {"status": False, "message": "db down"}, None),
    (502, None, None),                                   # proxy error page
    (404, None, None),                                   # "Cannot POST" while Node deploys
    (200, {"status": False}, None),                      # 200 that is not a yes
    (200, None, None),
    (301, None, None),                                   # redirects are not followed
    (0, None, TimeoutError("read timed out")),
    (0, None, ConnectionError("refused")),
])
def test_node_unavailable_fails_closed_with_503(node, status, body, exc):
    node.status, node.body, node.exc = status, body, exc
    if body is None:
        node.body = None
    tok = _numeric_token(42)
    assert case_auth.verify_case_bearer(_bearer(tok)) == ("", case_auth.AUTH_UNAVAILABLE)
    err = _raises(_bearer(tok))
    assert err.status_code == 503 and err.detail["code"] == "auth_unavailable"
    assert case_auth._cache == {}


def test_node_confirming_another_user_is_refused(node):
    node.body = {"status": True, "data": {"userId": 43}}
    assert case_auth.verify_case_bearer(_bearer(_numeric_token(42))) == ("", case_auth.AUTH_INVALID)


def test_expired_token_is_refused_without_asking_node(node):
    tok = _numeric_token(42, ttl=-600)
    assert case_auth.verify_case_bearer(_bearer(tok)) == ("", case_auth.AUTH_EXPIRED)
    assert node.calls == []
    assert _raises(_bearer(tok)).detail["code"] == "token_expired"


@pytest.mark.parametrize("token", ["junk", "a.b", "a.b.c", "x." + "e30" + ".y"])
def test_malformed_or_idless_tokens_never_reach_node(node, token):
    assert case_auth.verify_case_bearer(_bearer(token)) == ("", case_auth.AUTH_INVALID)
    assert node.calls == []


def test_missing_token_is_token_missing(node):
    assert case_auth.verify_case_bearer({}) == ("", case_auth.AUTH_ABSENT)
    assert _raises({}).detail["code"] == "token_missing"
    assert node.calls == []


def test_x_user_id_hint_must_match(node):
    tok = _numeric_token(42)
    assert case_auth.verify_case_bearer({**_bearer(tok), "X-User-Id": "42"})[1] == case_auth.AUTH_OK
    assert case_auth.verify_case_bearer({**_bearer(tok), "X-User-Id": "43"})[1] == case_auth.AUTH_INVALID


# ----------------------------------------------------------- role

def test_role_is_read_from_the_node_confirmed_token(node):
    tok = mint(42, secret="node-only-secret", role="Advocate")
    req = _request(_bearer(tok))
    assert case_auth.resolve_case_user(req) == "42"
    assert case_auth.resolve_case_role(req) == "advocate"
    assert len(node.calls) == 1                          # the role step did not ask again


def test_no_role_when_node_refuses(node):
    node.status, node.body = 401, {"status": False, "code": "INVALID_TOKEN", "message": "x"}
    tok = mint(42, secret="node-only-secret", role="advocate")
    assert case_auth.verify_case_role(_bearer(tok)) == ""


# ----------------------------------------------------------- routes + logs

def test_routes_use_node_mode(node):
    client = make_client(FakeCaseStore())
    tok = _numeric_token(42)
    h = {"X-API-Key": "test-key", **_bearer(tok)}
    assert client.get("/pyapi/cases", headers=h).status_code == 200
    node.exc = ConnectionError("down")
    case_auth._reset_node_cache()
    assert client.get("/pyapi/cases", headers=h).status_code == 503


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record):
        kv = getattr(record, "_extra_kv", {}) or {}
        self.lines.append(record.getMessage() + " " + " ".join(f"{k}={v}" for k, v in kv.items()))


def test_tokens_and_emails_never_reach_the_logs(node):
    cap = _Capture()
    lg = logging.getLogger(case_auth.log._logger.name)
    lg.addHandler(cap)
    lg.setLevel(logging.DEBUG)
    tok = _numeric_token(42)
    try:
        node.body = {"status": True, "data": {"userId": 43, "email": "SENTINEL@example.com"}}
        case_auth.verify_case_bearer(_bearer(tok))                       # mismatch -> warning
        node.status, node.body = 502, None
        case_auth.verify_case_bearer(_bearer(tok))                       # odd answer -> warning
        node.exc = ConnectionError(f"refused while sending {tok}")       # worst case: error echoes it
        case_auth.verify_case_bearer(_bearer(tok))
    finally:
        lg.removeHandler(cap)
    text = "\n".join(cap.lines)
    assert len(cap.lines) >= 2, text
    assert "SENTINEL" not in text
    assert tok.split(".")[2] not in text, "the token signature leaked into the logs"
