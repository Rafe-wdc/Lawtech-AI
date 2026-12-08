"""Where judgment facts are kept: the `judgment_facts` table.

One row per opinion per extractor_version, keyed by (index_key, record_id,
opinion_no, extractor_version), so a new extractor never mixes with older
rows. Each field of core.judgment_facts has four columns: the value, the
verbatim quote, the paragraph id and quote_found. Values are plain columns
(lists as JSON text, yes/no as 0/1, dates as ISO text) so counts can be done
in SQL.

Postgres when POSTGRES_URL is set, else a local SQLite file
(JUDGMENT_FACTS_DB_PATH), the same pattern as core/run_store.py. This store
has its own connections; it uses nothing of the chat store.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator

from core.judgment_facts import FIELDS, KIND, FactRow, FieldValue, validate_row
from core.logger import get_logger

log = get_logger("JudgmentFactsStore")

TABLE = "judgment_facts"
_KEY = ("index_key", "record_id", "opinion_no", "extractor_version")
_IN_CHUNK = 500


def _field_columns(name: str) -> list[tuple[str, str]]:
    value_type = {"int": "INTEGER", "bool": "INTEGER"}.get(KIND[name], "TEXT")
    return [(name, value_type), (f"{name}_quote", "TEXT"), (f"{name}_para", "TEXT"),
            (f"{name}_quote_found", "INTEGER")]


COLUMNS: list[tuple[str, str]] = (
    [("index_key", "TEXT NOT NULL"), ("record_id", "TEXT NOT NULL"), ("opinion_no", "INTEGER NOT NULL"),
     ("extractor_version", "TEXT NOT NULL")]
    + [c for name in FIELDS for c in _field_columns(name)]
    + [("decision_year", "INTEGER"), ("decision_date_source", "TEXT"), ("decision_date_flags", "TEXT"),
       ("created_at", "TEXT NOT NULL"), ("updated_at", "TEXT NOT NULL")]
)
_NAMES = [c for c, _ in COLUMNS]

DDL = (
    f"CREATE TABLE IF NOT EXISTS {TABLE} (\n    "
    + ",\n    ".join(f"{c} {t}" for c, t in COLUMNS)
    + f",\n    PRIMARY KEY ({', '.join(_KEY)})\n)"
)
INDEXES = (
    f"CREATE INDEX IF NOT EXISTS {TABLE}_version ON {TABLE} (extractor_version, court)",
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _to_db(name: str, value):
    if value is None:
        return None
    kind = KIND[name]
    if kind == "list":
        return json.dumps(value, ensure_ascii=False)
    if kind == "bool":
        return 1 if value else 0
    return value


def _from_db(name: str, value):
    if value is None:
        return None
    kind = KIND[name]
    if kind == "list":
        return json.loads(value)
    if kind == "bool":
        return bool(value)
    if kind == "int":
        return int(value)
    return value


def _row_values(row: FactRow, created_at: str) -> list:
    row = validate_row(row)
    vals = {"index_key": row.index_key, "record_id": row.record_id, "opinion_no": int(row.opinion_no),
            "extractor_version": row.extractor_version}
    for name in FIELDS:
        fv = row.get(name)
        vals[name] = _to_db(name, fv.value)
        vals[f"{name}_quote"] = fv.quote
        vals[f"{name}_para"] = fv.para
        vals[f"{name}_quote_found"] = None if fv.quote_found is None else int(bool(fv.quote_found))
    d = row.get("decision_date").value
    vals["decision_year"] = int(d[:4]) if d else None
    vals["decision_date_source"] = row.decision_date_source
    vals["decision_date_flags"] = json.dumps(list(row.decision_date_flags or []))
    vals["created_at"] = created_at
    vals["updated_at"] = created_at
    return [vals[c] for c in _NAMES]


def _row_from_db(rec: dict) -> FactRow:
    fields = {}
    for name in FIELDS:
        qf = rec.get(f"{name}_quote_found")
        fv = FieldValue(value=_from_db(name, rec.get(name)), quote=rec.get(f"{name}_quote"),
                        para=rec.get(f"{name}_para"), quote_found=None if qf is None else bool(qf))
        if fv != FieldValue():
            fields[name] = fv
    return FactRow(index_key=rec["index_key"], record_id=rec["record_id"], opinion_no=int(rec["opinion_no"]),
                   extractor_version=rec["extractor_version"], fields=fields,
                   decision_date_source=rec.get("decision_date_source"),
                   decision_date_flags=json.loads(rec.get("decision_date_flags") or "[]"))


class JudgmentFactsStore:
    """Both backends behind one interface. Use make_facts_store() / get_facts_store()."""

    def __init__(self, *, postgres_url: str = "", sqlite_path: str = "", pool_max: int = 3):
        if not postgres_url and not sqlite_path:
            raise ValueError("JudgmentFactsStore needs postgres_url or sqlite_path")
        self.pg = bool(postgres_url)
        self._postgres_url = postgres_url
        self._sqlite_path = sqlite_path
        self._pool_max = max(1, pool_max)
        self._pool = None
        self._pool_lock = threading.Lock()
        self._schema_ok = False
        self._schema_lock = threading.Lock()

    # -- connections ---------------------------------------------------------

    def _get_pool(self):
        if self._pool is None:
            with self._pool_lock:
                if self._pool is None:
                    from psycopg.rows import dict_row
                    from psycopg_pool import ConnectionPool
                    self._pool = ConnectionPool(conninfo=self._postgres_url, min_size=1, max_size=self._pool_max,
                                                open=True, timeout=10.0, kwargs={"row_factory": dict_row},
                                                check=ConnectionPool.check_connection)
        return self._pool

    def _sqlite_connect(self) -> sqlite3.Connection:
        parent = Path(self._sqlite_path).parent
        if str(parent) not in ("", "."):
            parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self._sqlite_path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    @contextmanager
    def _cursor(self, write: bool) -> Iterator[tuple[object, str]]:
        """(cursor, placeholder) inside one transaction."""
        if self.pg:
            with self._get_pool().connection() as conn:          # commits on exit
                with conn.cursor() as cur:
                    yield cur, "%s"
            return
        conn = self._sqlite_connect()
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            cur = conn.cursor()
            try:
                yield cur, "?"
            except BaseException:
                if write:
                    conn.execute("ROLLBACK")
                raise
            if write:
                conn.execute("COMMIT")
        finally:
            conn.close()

    def ensure_schema(self) -> None:
        if self._schema_ok:
            return
        with self._schema_lock:
            if self._schema_ok:
                return
            with self._cursor(write=True) as (cur, _ph):
                cur.execute(DDL)
                for ddl in INDEXES:
                    cur.execute(ddl)
            self._schema_ok = True

    def close(self) -> None:
        if self._pool is not None:
            self._pool.close()
            self._pool = None

    # -- writes --------------------------------------------------------------

    def upsert(self, rows: Iterable[FactRow]) -> int:
        """Insert or replace rows (same key: the newer row wins, created_at kept).
        A value not allowed for its field raises ValueError before anything is written."""
        now = _now()
        prepared = [_row_values(r, now) for r in rows]
        if not prepared:
            return 0
        self.ensure_schema()
        update = [c for c in _NAMES if c not in _KEY and c != "created_at"]
        with self._cursor(write=True) as (cur, ph):
            sql = (f"INSERT INTO {TABLE} ({', '.join(_NAMES)}) VALUES ({', '.join([ph] * len(_NAMES))}) "
                   f"ON CONFLICT ({', '.join(_KEY)}) DO UPDATE SET "
                   + ", ".join(f"{c} = excluded.{c}" for c in update))
            for vals in prepared:
                cur.execute(sql, vals)
        return len(prepared)

    def delete_version(self, extractor_version: str) -> int:
        self.ensure_schema()
        with self._cursor(write=True) as (cur, ph):
            cur.execute(f"DELETE FROM {TABLE} WHERE extractor_version = {ph}", (extractor_version,))
            return cur.rowcount or 0

    # -- reads ---------------------------------------------------------------

    def _fetch(self, cur, ph, where: str, params: list) -> list[FactRow]:
        cur.execute(f"SELECT {', '.join(_NAMES)} FROM {TABLE} WHERE {where} "
                    f"ORDER BY index_key, record_id, opinion_no", params)
        out = []
        for rec in cur.fetchall():
            rec = dict(rec) if not isinstance(rec, dict) else rec
            out.append(_row_from_db(rec))
        return out

    def get(self, index_key: str, record_id: str, extractor_version: str) -> list[FactRow]:
        """Every opinion of one record under one extractor version."""
        self.ensure_schema()
        with self._cursor(write=False) as (cur, ph):
            return self._fetch(cur, ph, f"index_key = {ph} AND record_id = {ph} AND extractor_version = {ph}",
                               [index_key, record_id, extractor_version])

    def rows(self, extractor_version: str,
             records: Iterable[tuple[str, str]] | None = None) -> list[FactRow]:
        """Rows of one extractor version, all of them or those of the given
        (index_key, record_id) records."""
        self.ensure_schema()
        with self._cursor(write=False) as (cur, ph):
            if records is None:
                return self._fetch(cur, ph, f"extractor_version = {ph}", [extractor_version])
            by_index: dict[str, list[str]] = {}
            for index_key, record_id in records:
                by_index.setdefault(index_key, []).append(record_id)
            out = []
            for index_key, ids in by_index.items():
                for k in range(0, len(ids), _IN_CHUNK):
                    chunk = ids[k: k + _IN_CHUNK]
                    out += self._fetch(cur, ph, f"extractor_version = {ph} AND index_key = {ph} AND record_id IN "
                                                f"({', '.join([ph] * len(chunk))})",
                                       [extractor_version, index_key, *chunk])
            return out


def make_facts_store(**overrides) -> JudgmentFactsStore:
    """Postgres when POSTGRES_URL is set, else the local SQLite file."""
    from core import settings as S
    if overrides.get("postgres_url") or overrides.get("sqlite_path"):
        return JudgmentFactsStore(**overrides)
    if S.POSTGRES_URL:
        return JudgmentFactsStore(postgres_url=S.POSTGRES_URL, **overrides)
    return JudgmentFactsStore(sqlite_path=S.JUDGMENT_FACTS_DB_PATH, **overrides)


_store: JudgmentFactsStore | None = None
_store_lock = threading.Lock()


def get_facts_store() -> JudgmentFactsStore:
    global _store
    if _store is None:
        with _store_lock:
            if _store is None:
                _store = make_facts_store()
    return _store
