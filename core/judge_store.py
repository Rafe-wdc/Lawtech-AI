"""Stored judgment labels and judge profiles.

Labels are kept per judgment, not per judge: a judgment two profiled judges
sat on together is read once. A label is keyed by (index, id, label
version), so a new labelling prompt never mixes with old labels.

Like core.artifact_store, the tables are created on first use through the
chat store's own connection (SQLite file or Postgres pool), so the chat
history schema is not touched.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
from typing import Iterable

from core.judge_profile_schema import LABEL_VERSION, StoredLabel
from core.logger import get_logger

log = get_logger("JudgeStore")

_DDL = (
    """
    CREATE TABLE IF NOT EXISTS judge_judgment_labels (
        index_key      TEXT    NOT NULL,
        db_id          TEXT    NOT NULL,
        label_version  TEXT    NOT NULL,
        status         TEXT    NOT NULL,
        model          TEXT    NOT NULL DEFAULT '',
        cost_usd       REAL    NOT NULL DEFAULT 0,
        label_json     TEXT    NOT NULL,
        created_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (index_key, db_id, label_version)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS judge_profiles (
        judge_id       TEXT    PRIMARY KEY,
        label_version  TEXT    NOT NULL,
        profile_json   TEXT    NOT NULL,
        built_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
)

_IN_CHUNK = 500     # ids per IN (...) query


class _Store:
    def __init__(self):
        self._ready = False
        self._lock = threading.Lock()

    # -- connection plumbing -------------------------------------------------

    def _backend(self):
        from core import chat_store as cs
        store = cs.chat_store
        return store, isinstance(store, cs._PostgresChatHistoryStore)

    def _run(self, fn):
        """Run fn(cursor, ph) in one transaction. `ph` is the placeholder."""
        store, is_pg = self._backend()
        if is_pg:
            from psycopg.rows import tuple_row
            with store._get_pool().connection() as conn:
                # pooled connections can carry the chat store's dict_row;
                # rows here are read by position
                with conn.cursor(row_factory=tuple_row) as cur:
                    self._ensure(cur)
                    out = fn(cur, "%s")
                conn.commit()
                return out
        db_dir = os.path.dirname(store._db_path)
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
        conn = store._get_connection()
        try:
            with store._write_lock:
                cur = conn.cursor()
                self._ensure(cur)
                out = fn(cur, "?")
                conn.commit()
                return out
        finally:
            conn.close()

    def _ensure(self, cur) -> None:
        if self._ready:
            return
        with self._lock:
            if not self._ready:
                for ddl in _DDL:
                    cur.execute(ddl)
                self._ready = True

    # -- labels --------------------------------------------------------------

    def get_labels(self, keys: Iterable[tuple[str, str]],
                   label_version: str = LABEL_VERSION) -> dict[tuple[str, str], StoredLabel]:
        """Stored labels for (index_key, db_id) pairs; missing ones are absent."""
        by_index: dict[str, list[str]] = {}
        for index_key, db_id in keys:
            by_index.setdefault(index_key, []).append(db_id)

        def op(cur, ph):
            out = {}
            for index_key, ids in by_index.items():
                for k in range(0, len(ids), _IN_CHUNK):
                    chunk = ids[k: k + _IN_CHUNK]
                    marks = ", ".join([ph] * len(chunk))
                    cur.execute(
                        f"SELECT db_id, label_json FROM judge_judgment_labels WHERE index_key = {ph} "
                        f"AND label_version = {ph} AND db_id IN ({marks})",
                        (index_key, label_version, *chunk))
                    for db_id, raw in cur.fetchall():
                        out[(index_key, db_id)] = StoredLabel.model_validate(json.loads(raw))
            return out
        return self._run(op)

    def save_labels(self, labels: Iterable[StoredLabel]) -> int:
        rows = [(s.index_key, s.db_id, s.label_version, s.status, s.model, float(s.cost_usd),
                 s.model_dump_json()) for s in labels]
        if not rows:
            return 0

        def op(cur, ph):
            for r in rows:
                cur.execute(
                    f"INSERT INTO judge_judgment_labels (index_key, db_id, label_version, status, model, "
                    f"cost_usd, label_json) VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}) "
                    f"ON CONFLICT (index_key, db_id, label_version) DO UPDATE SET "
                    f"status = excluded.status, model = excluded.model, cost_usd = excluded.cost_usd, "
                    f"label_json = excluded.label_json, created_at = CURRENT_TIMESTAMP", r)
            return len(rows)
        return self._run(op)

    # -- profiles ------------------------------------------------------------

    def save_profile(self, judge_id: str, profile: dict, label_version: str = LABEL_VERSION) -> None:
        raw = json.dumps(profile, ensure_ascii=False, default=str)

        def op(cur, ph):
            cur.execute(
                f"INSERT INTO judge_profiles (judge_id, label_version, profile_json) VALUES ({ph}, {ph}, {ph}) "
                f"ON CONFLICT (judge_id) DO UPDATE SET label_version = excluded.label_version, "
                f"profile_json = excluded.profile_json, built_at = CURRENT_TIMESTAMP",
                (judge_id, label_version, raw))
        self._run(op)

    def get_profile(self, judge_id: str) -> dict | None:
        def op(cur, ph):
            cur.execute(f"SELECT profile_json, built_at FROM judge_profiles WHERE judge_id = {ph}",
                        (judge_id,))
            row = cur.fetchone()
            if not row:
                return None
            d = json.loads(row[0])
            d["built_at"] = str(row[1]) if row[1] is not None else None
            return d
        return self._run(op)

    def list_profiles(self) -> list[dict]:
        def op(cur, ph):
            cur.execute("SELECT judge_id, label_version, built_at FROM judge_profiles ORDER BY judge_id")
            return [{"judge_id": r[0], "label_version": r[1], "built_at": str(r[2]) if r[2] else None}
                    for r in cur.fetchall()]
        return self._run(op)

    # -- async wrappers --------------------------------------------------------

    async def aget_labels(self, keys, label_version: str = LABEL_VERSION):
        return await asyncio.to_thread(self.get_labels, list(keys), label_version)

    async def asave_labels(self, labels) -> int:
        return await asyncio.to_thread(self.save_labels, list(labels))


judge_store = _Store()
