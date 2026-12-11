"""A page watching a run that nobody will finish gets an answer.

Prod, 4-5 Dec 2026: the runner froze (throttled at its memory limit) with
runs in hand. Their leases expired, nothing ended them (only a live runner
sweeps), and the stream to the page sent keep-alive pings for hours: the
lawyer saw "Thinking..." until closing the tab. tail_run now ends such a run
while no runner is alive.
"""
from __future__ import annotations

import asyncio
import json
import time

import pytest

from core import run_api
from core.run_store import INTERRUPTED_MESSAGE, RunStore


@pytest.fixture
def store(tmp_path, monkeypatch):
    from core import settings as S
    s = RunStore(sqlite_path=str(tmp_path / "runs.db"), callback_enabled=lambda st: True)
    s.ensure_schema()
    monkeypatch.setattr(run_api, "_store", lambda: s)
    monkeypatch.setattr(run_api, "_turn_lookup", lambda: None)
    monkeypatch.setattr(S, "RUN_STRANDED_CHECK_S", 0.1)
    monkeypatch.setattr(S, "RUN_CALLBACK_FORMAT", "run_complete")
    yield s
    s.close()


def _runner(monkeypatch, alive: bool):
    async def available():
        return alive
    monkeypatch.setattr(run_api, "runner_available", available)


def _claimed(store, lease_s: int):
    r = store.create_run(thread_id="t1", endpoint="/pyapi/chat", request={"query": "scan the petition"})
    c = store.claim("frozen-runner", lease_s=lease_s)
    store.append_events(r.run_id, c.lease_token, [{"type": "status", "message": "Reading the file"}])
    return r


async def _read(run, seconds: float) -> tuple[list[dict], bool]:
    """Events the tail sent within `seconds`, and whether it ended by itself."""
    out: list[dict] = []

    async def consume():
        async for chunk in run_api.tail_run(run):
            for line in chunk.split("\n"):
                if line.startswith("data:"):
                    out.append(json.loads(line[5:]))
    try:
        await asyncio.wait_for(consume(), seconds)
        return out, True
    except asyncio.TimeoutError:
        return out, False


def test_expired_run_is_ended_when_no_runner_is_alive(store, monkeypatch):
    _runner(monkeypatch, alive=False)
    r = _claimed(store, lease_s=1)
    time.sleep(1.2)                                          # the frozen runner's lease runs out
    events, ended = asyncio.run(_read(store.get_run(r.run_id), 10))
    assert ended
    assert [e["type"] for e in events][-2:] == ["error", "done"]
    assert events[-2]["data"] == INTERRUPTED_MESSAGE
    assert store.get_run(r.run_id).status == "failed"


def test_run_is_left_alone_while_a_runner_is_alive(store, monkeypatch):
    _runner(monkeypatch, alive=True)                         # its sweep re-queues instead
    r = _claimed(store, lease_s=1)
    time.sleep(1.2)
    events, ended = asyncio.run(_read(store.get_run(r.run_id), 1.0))
    assert not ended and "error" not in [e["type"] for e in events]
    assert store.get_run(r.run_id).status == "running"


def test_live_lease_is_left_alone_without_a_runner(store, monkeypatch):
    """A draining runner (recycle, deploy) is not reported alive but still
    renews its runs' leases: they must finish normally."""
    _runner(monkeypatch, alive=False)
    r = _claimed(store, lease_s=60)
    events, ended = asyncio.run(_read(store.get_run(r.run_id), 1.0))
    assert not ended and "error" not in [e["type"] for e in events]
    assert store.get_run(r.run_id).status == "running"
