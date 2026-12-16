"""The lawyer recommendation's own tables (PostgreSQL, all named ``lr_``).

``lr_people``    everyone who answered "Are you a lawyer?", one row per user id
``lr_lawyers``   lawyers who asked to be listed
``lr_id_cards``  the Bar Council card, kept until a month after the decision
``lr_photos``    the photo a listed lawyer wants shown (core/lawyer_photo.py)
``lr_reviews``   what our team decided, and who decided it
``lr_codes``     codes sent by email and SMS, scrambled, cleared after a day

The user id always comes from a checked sign-in token (core/lawyer_identity.py).
Name, email and phone are typed by the person: the platform's own records are
mostly not genuine, so nothing is copied from them.

A lawyer is found by the search only while approved, with email and phone both
confirmed. Changing what our team checked (name, phone, email, Bar Council
details, a new photo or past case) sends the listing back to ``draft``, to be submitted again.

Schema versioning and the pool follow core/case_store.py. Methods are sync;
routes call them in a thread.

Logging rule: ids, counts and codes only. Never a name, email, phone, pin code
or enrolment number.
"""
from __future__ import annotations

import threading
import uuid
from datetime import datetime
from typing import Any, Optional

from core.logger import get_logger

log = get_logger("LawyerStore")

DRAFT, WAITING, APPROVED, REJECTED, WITHDRAWN = "draft", "waiting", "approved", "rejected", "withdrawn"
STATUSES = (DRAFT, WAITING, APPROVED, REJECTED, WITHDRAWN)
EMAIL, SMS = "email", "sms"
CARD_KEEP_DAYS = 30

_SCHEMA_V1: list[str] = [
    """CREATE TABLE IF NOT EXISTS lr_people (
        user_id             TEXT PRIMARY KEY,
        role                TEXT NOT NULL CHECK (role IN ('lawyer', 'non_lawyer')),
        role_answered_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
        listing_answer      TEXT CHECK (listing_answer IN ('yes', 'no')),
        name                TEXT NOT NULL DEFAULT '',
        email               TEXT NOT NULL DEFAULT '',
        phone               TEXT NOT NULL DEFAULT '',
        email_confirmed_at  TIMESTAMPTZ,
        phone_confirmed_at  TIMESTAMPTZ,
        pin_code            TEXT NOT NULL DEFAULT '',
        created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
    )""",
    """CREATE TABLE IF NOT EXISTS lr_lawyers (
        user_id             TEXT PRIMARY KEY REFERENCES lr_people(user_id) ON DELETE CASCADE,
        public_id           UUID NOT NULL UNIQUE,
        bar_council         TEXT NOT NULL,
        enrolment_number    TEXT NOT NULL,
        enrolment_year      INTEGER NOT NULL,
        case_types          TEXT[] NOT NULL,
        languages           TEXT[] NOT NULL DEFAULT '{}',
        top_cases           JSONB NOT NULL DEFAULT '[]',
        office_pin_code     TEXT NOT NULL,
        office_city         TEXT NOT NULL,
        consent_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
        consent_version     TEXT NOT NULL,
        status              TEXT NOT NULL DEFAULT 'draft'
                            CHECK (status IN ('draft', 'waiting', 'approved', 'rejected', 'withdrawn')),
        submitted_at        TIMESTAMPTZ,
        decided_at          TIMESTAMPTZ,
        created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
    )""",
    # One account per enrolment. Only once submitted: a draft or a refused
    # claim must not keep the real holder of the number out.
    """CREATE UNIQUE INDEX IF NOT EXISTS uq_lr_lawyers_enrolment
         ON lr_lawyers (bar_council, enrolment_number) WHERE status IN ('waiting', 'approved')""",
    """CREATE INDEX IF NOT EXISTS idx_lr_lawyers_area
         ON lr_lawyers (left(office_pin_code, 2)) WHERE status = 'approved'""",
    """CREATE TABLE IF NOT EXISTS lr_id_cards (
        user_id             TEXT PRIMARY KEY REFERENCES lr_lawyers(user_id) ON DELETE CASCADE,
        content             BYTEA NOT NULL,
        content_type        TEXT NOT NULL,
        uploaded_at         TIMESTAMPTZ NOT NULL DEFAULT now()
    )""",
    """CREATE TABLE IF NOT EXISTS lr_photos (
        user_id             TEXT PRIMARY KEY REFERENCES lr_lawyers(user_id) ON DELETE CASCADE,
        content             BYTEA NOT NULL,
        uploaded_at         TIMESTAMPTZ NOT NULL DEFAULT now()
    )""",
    """CREATE TABLE IF NOT EXISTS lr_reviews (
        id                  BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        user_id             TEXT NOT NULL REFERENCES lr_people(user_id) ON DELETE CASCADE,
        decision            TEXT NOT NULL CHECK (decision IN ('approved', 'rejected', 'removed')),
        reason              TEXT NOT NULL DEFAULT '',
        reviewer            TEXT NOT NULL,
        called              BOOLEAN NOT NULL DEFAULT FALSE,
        created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
    )""",
    "CREATE INDEX IF NOT EXISTS idx_lr_reviews_user ON lr_reviews (user_id, id DESC)",
    """CREATE TABLE IF NOT EXISTS lr_codes (
        id                  UUID PRIMARY KEY,
        user_id             TEXT NOT NULL,
        channel             TEXT NOT NULL CHECK (channel IN ('email', 'sms')),
        sent_to_hash        TEXT NOT NULL,
        code_hash           TEXT NOT NULL,
        status              TEXT NOT NULL DEFAULT 'sent' CHECK (status IN ('sent', 'failed', 'used')),
        tries               INTEGER NOT NULL DEFAULT 0,
        expires_at          TIMESTAMPTZ NOT NULL,
        created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
    )""",
    "CREATE INDEX IF NOT EXISTS idx_lr_codes_user ON lr_codes (user_id, channel, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_lr_codes_dest ON lr_codes (sent_to_hash, created_at DESC)",
]

MIGRATIONS: list[tuple[int, list[str]]] = [(1, _SCHEMA_V1)]
SCHEMA_VERSION = MIGRATIONS[-1][0]


class StoreRefusal(Exception):
    """The request does not fit the saved state. ``code`` goes to the client."""

    def __init__(self, code: str, **extra: Any):
        super().__init__(code)
        self.code = code
        self.extra = extra


class LawyerStore:
    def __init__(self, postgres_url: str, schema: Optional[str] = None, min_size: int = 1, max_size: int = 4):
        if not postgres_url:
            raise RuntimeError("The lawyer tables need POSTGRES_URL")
        self._url = postgres_url
        self._schema = schema          # tests: a throwaway schema
        self._size = (min_size, max_size)
        self._pool = None
        self._lock = threading.Lock()
        self._schema_ok = False

    # ------------------------------------------------------------ connection

    def _configure(self, conn) -> None:
        from psycopg.rows import dict_row
        conn.row_factory = dict_row
        if self._schema:
            conn.execute(f'SET search_path TO "{self._schema}", public')
            conn.commit()

    def _connection(self):
        """A pooled connection: commits when the block ends, rolls back on an error."""
        if self._pool is None or not self._schema_ok:
            with self._lock:
                if self._pool is None:
                    from psycopg_pool import ConnectionPool
                    self._pool = ConnectionPool(conninfo=self._url, min_size=self._size[0], max_size=self._size[1],
                                                open=True, timeout=10.0, configure=self._configure)
                if not self._schema_ok:
                    self._migrate()
                    self._schema_ok = True
        return self._pool.connection()

    def _migrate(self) -> None:
        with self._pool.connection() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtext('lawtech.lawyer_schema'))")
            conn.execute("""CREATE TABLE IF NOT EXISTS lr_schema_version (
                                version INTEGER PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
            current = conn.execute("SELECT COALESCE(MAX(version), 0) AS v FROM lr_schema_version").fetchone()["v"]
            for version, statements in MIGRATIONS:
                if version > current:
                    for statement in statements:
                        conn.execute(statement)
                    conn.execute("INSERT INTO lr_schema_version (version) VALUES (%s)", (version,))
                    log.info("Lawyer schema migrated", version=version)

    def close(self) -> None:
        if self._pool is not None:
            self._pool.close()
            self._pool = None

    # ---------------------------------------------------------------- person

    def get_role(self, user_id: str) -> Optional[str]:
        with self._connection() as conn:
            row = conn.execute("SELECT role FROM lr_people WHERE user_id = %s", (user_id,)).fetchone()
        return row["role"] if row else None

    def set_role(self, user_id: str, role: str) -> None:
        """The answer, or a later correction. A lawyer who turns out not to be
        one is taken off the list in the same step."""
        with self._connection() as conn:
            conn.execute("""INSERT INTO lr_people (user_id, role) VALUES (%s, %s)
                            ON CONFLICT (user_id) DO UPDATE
                               SET role = EXCLUDED.role, role_answered_at = now(), updated_at = now()
                             WHERE lr_people.role <> EXCLUDED.role""", (user_id, role))
            if role != "lawyer":
                self._withdraw(conn, user_id)
        log.info("Role saved", user=user_id[:8], role=role)

    def get_me(self, user_id: str) -> Optional[dict]:
        with self._connection() as conn:
            person = conn.execute("SELECT * FROM lr_people WHERE user_id = %s", (user_id,)).fetchone()
            if person is None:
                return None
            listing = conn.execute(
                """SELECT l.*, EXISTS (SELECT 1 FROM lr_id_cards c WHERE c.user_id = l.user_id) AS has_id_card,
                          (SELECT f.content FROM lr_photos f WHERE f.user_id = l.user_id) AS photo,
                          (SELECT r.reason FROM lr_reviews r WHERE r.user_id = l.user_id ORDER BY r.id DESC LIMIT 1)
                              AS last_reason
                     FROM lr_lawyers l WHERE l.user_id = %s""", (user_id,)).fetchone()
        return {**person, "listing": listing}

    @staticmethod
    def _person_for_update(conn, user_id: str) -> dict:
        # NO KEY: our team's decision writes a row that points here while holding the lawyer row;
        # a plain FOR UPDATE would make the two wait for each other.
        row = conn.execute("SELECT * FROM lr_people WHERE user_id = %s FOR NO KEY UPDATE", (user_id,)).fetchone()
        if row is None:
            raise StoreRefusal("role_not_answered")
        return row

    @classmethod
    def _lawyer_for_update(cls, conn, user_id: str) -> dict:
        person = cls._person_for_update(conn, user_id)
        if person["role"] != "lawyer":
            raise StoreRefusal("not_a_lawyer")
        return person

    @staticmethod
    def _back_to_draft(conn, user_id: str, statuses: tuple[str, ...] = (WAITING, APPROVED)) -> None:
        conn.execute("""UPDATE lr_lawyers SET status = 'draft', updated_at = now()
                         WHERE user_id = %s AND status = ANY(%s)""", (user_id, list(statuses)))

    def set_contact(self, user_id: str, name: str, email: str, phone: str) -> None:
        with self._connection() as conn:
            old = self._person_for_update(conn, user_id)
            same_email = old["email"].lower() == email.lower()
            same_phone = old["phone"] == phone
            conn.execute("""UPDATE lr_people SET name = %s, email = %s, phone = %s,
                                   email_confirmed_at = CASE WHEN %s THEN email_confirmed_at END,
                                   phone_confirmed_at = CASE WHEN %s THEN phone_confirmed_at END,
                                   updated_at = now()
                             WHERE user_id = %s""", (name, email, phone, same_email, same_phone, user_id))
            if not (same_email and same_phone and old["name"] == name):
                self._back_to_draft(conn, user_id)

    def save_own_pin_code(self, user_id: str, pin_code: str) -> None:
        """The first one given for the person's own area is kept."""
        with self._connection() as conn:
            conn.execute("""UPDATE lr_people SET pin_code = %s, updated_at = now()
                             WHERE user_id = %s AND pin_code = ''""", (pin_code, user_id))

    def delete_person(self, user_id: str) -> None:
        with self._connection() as conn:
            conn.execute("DELETE FROM lr_codes WHERE user_id = %s", (user_id,))
            conn.execute("DELETE FROM lr_people WHERE user_id = %s", (user_id,))
        log.info("Person deleted", user=user_id[:8])

    # --------------------------------------------------------------- listing

    @staticmethod
    def _withdraw(conn, user_id: str) -> None:
        conn.execute("DELETE FROM lr_id_cards WHERE user_id = %s", (user_id,))
        conn.execute("DELETE FROM lr_photos WHERE user_id = %s", (user_id,))
        conn.execute("UPDATE lr_lawyers SET status = 'withdrawn', updated_at = now() WHERE user_id = %s", (user_id,))

    def set_listing_answer(self, user_id: str, answer: str) -> None:
        """"no" also takes a listed lawyer off the list."""
        with self._connection() as conn:
            self._lawyer_for_update(conn, user_id)
            conn.execute("UPDATE lr_people SET listing_answer = %s, updated_at = now() WHERE user_id = %s",
                         (answer, user_id))
            if answer == "no":
                self._withdraw(conn, user_id)

    def save_listing(self, user_id: str, data: dict, consent_version: str) -> None:
        from psycopg.types.json import Jsonb
        checked = ("bar_council", "enrolment_number", "enrolment_year")      # what our team compares with the card
        with self._connection() as conn:
            self._lawyer_for_update(conn, user_id)
            old = conn.execute("SELECT * FROM lr_lawyers WHERE user_id = %s FOR UPDATE", (user_id,)).fetchone()
            keep = (bool(old) and old["status"] == APPROVED and all(old[c] == data[c] for c in checked)
                    and all(case in old["top_cases"] for case in data["top_cases"]))     # dropping one is fine
            conn.execute(
                """INSERT INTO lr_lawyers (user_id, public_id, bar_council, enrolment_number, enrolment_year,
                                           case_types, languages, top_cases, office_pin_code, office_city,
                                           consent_version)
                   VALUES (%(user_id)s, %(public_id)s, %(bar_council)s, %(enrolment_number)s, %(enrolment_year)s,
                           %(case_types)s, %(languages)s, %(cases_json)s, %(office_pin_code)s, %(office_city)s,
                           %(consent_version)s)
                   ON CONFLICT (user_id) DO UPDATE SET
                       bar_council = EXCLUDED.bar_council, enrolment_number = EXCLUDED.enrolment_number,
                       enrolment_year = EXCLUDED.enrolment_year, case_types = EXCLUDED.case_types,
                       languages = EXCLUDED.languages, top_cases = EXCLUDED.top_cases,
                       office_pin_code = EXCLUDED.office_pin_code, office_city = EXCLUDED.office_city, consent_version = EXCLUDED.consent_version,
                       consent_at = now(), updated_at = now(), status = %(status)s""",
                {**data, "cases_json": Jsonb(data["top_cases"]), "user_id": user_id, "public_id": uuid.uuid4(), "consent_version": consent_version,
                 "status": APPROVED if keep else DRAFT})
            conn.execute("UPDATE lr_people SET listing_answer = 'yes', updated_at = now() WHERE user_id = %s",
                         (user_id,))

    def save_id_card(self, user_id: str, content: bytes, content_type: str) -> None:
        with self._connection() as conn:
            self._lawyer_for_update(conn, user_id)
            row = conn.execute("SELECT status FROM lr_lawyers WHERE user_id = %s FOR UPDATE", (user_id,)).fetchone()
            if row is None:
                raise StoreRefusal("listing_missing")
            if row["status"] == APPROVED:
                raise StoreRefusal("already_approved")
            conn.execute("""INSERT INTO lr_id_cards (user_id, content, content_type) VALUES (%s, %s, %s)
                            ON CONFLICT (user_id) DO UPDATE SET content = EXCLUDED.content,
                                content_type = EXCLUDED.content_type, uploaded_at = now()""",
                         (user_id, content, content_type))
            self._back_to_draft(conn, user_id, (WAITING,))

    def save_photo(self, user_id: str, content: Optional[bytes]) -> None:
        """A new photo has to be looked at by our team first; None removes it."""
        with self._connection() as conn:
            self._lawyer_for_update(conn, user_id)
            if conn.execute("SELECT 1 AS x FROM lr_lawyers WHERE user_id = %s FOR UPDATE", (user_id,)).fetchone() is None:
                raise StoreRefusal("listing_missing")
            if content is None:
                conn.execute("DELETE FROM lr_photos WHERE user_id = %s", (user_id,))
                return
            conn.execute("""INSERT INTO lr_photos (user_id, content) VALUES (%s, %s)
                            ON CONFLICT (user_id) DO UPDATE SET content = EXCLUDED.content, uploaded_at = now()""",
                         (user_id, content))
            self._back_to_draft(conn, user_id)

    def submit(self, user_id: str) -> None:
        from psycopg.errors import UniqueViolation
        try:
            with self._connection() as conn:
                person = self._lawyer_for_update(conn, user_id)
                row = conn.execute("SELECT status FROM lr_lawyers WHERE user_id = %s FOR UPDATE",
                                   (user_id,)).fetchone()
                if row and row["status"] in (WAITING, APPROVED):
                    return
                card = conn.execute("SELECT 1 AS x FROM lr_id_cards WHERE user_id = %s", (user_id,)).fetchone()
                # Withdrawn or refused: the form must be saved again, with its consent, before it can be submitted.
                missing = [what for what, there in (
                    ("contact", person["name"] and person["email"] and person["phone"]),
                    ("email_code", person["email_confirmed_at"]),
                    ("sms_code", person["phone_confirmed_at"]),
                    ("listing", row and row["status"] == DRAFT),
                    ("id_card", card)) if not there]
                if missing:
                    raise StoreRefusal("not_complete", missing=missing)
                conn.execute("""UPDATE lr_lawyers SET status = 'waiting', submitted_at = now(), updated_at = now()
                                 WHERE user_id = %s""", (user_id,))
        except UniqueViolation:
            raise StoreRefusal("enrolment_already_listed") from None
        log.info("Listing submitted", user=user_id[:8])

    _LISTED = ("l.status = 'approved' AND p.role = 'lawyer' "
               "AND p.email_confirmed_at IS NOT NULL AND p.phone_confirmed_at IS NOT NULL")

    def find_approved(self, case_type: Optional[str], pin_prefix: str) -> list[dict]:
        """Lawyers who may be shown, in this part of the country. ``case_type``
        None: any practice."""
        with self._connection() as conn:
            return conn.execute(
                f"""SELECT l.public_id, p.name, l.case_types, l.languages, l.office_pin_code, l.office_city,
                          l.bar_council, l.enrolment_year, l.top_cases
                     FROM lr_lawyers l JOIN lr_people p USING (user_id)
                    WHERE {self._LISTED} AND left(l.office_pin_code, 2) = %(area)s
                      AND (%(case_type)s::text IS NULL OR %(case_type)s::text = ANY (l.case_types))""",
                {"area": pin_prefix, "case_type": case_type}).fetchall()

    def contacts(self, public_ids: list[str]) -> dict[str, dict]:
        """How to reach the lawyers about to be shown, by public id. One who
        left the list a moment ago is missing."""
        with self._connection() as conn:
            rows = conn.execute(
                f"""SELECT l.public_id, p.phone, p.email, f.content AS photo
                      FROM lr_lawyers l JOIN lr_people p USING (user_id) LEFT JOIN lr_photos f USING (user_id)
                     WHERE {self._LISTED} AND l.public_id = ANY(%s::uuid[])""", (public_ids,)).fetchall()
        return {str(r["public_id"]): {k: r[k] for k in ("phone", "email", "photo")} for r in rows}

    # ----------------------------------------------------------------- codes

    def reserve_code(self, *, user_id: str, channel: str, sent_to_hash: str, code_hash: str, valid_s: int,
                     gap_s: int, per_hour: int, per_day_all: int) -> str:
        """Writes the code down before it is sent, within the limits: one a
        minute, ``per_hour`` for this person and for this address, and
        ``per_day_all`` for the whole service (0: no cap)."""
        code_id = uuid.uuid4()
        with self._connection() as conn:
            # Two taps at once, or two accounts on one number, wait for each other here.
            for key in (f"lr_code:{user_id}", f"lr_code:{sent_to_hash}"):
                conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (key,))
            conn.execute("DELETE FROM lr_codes WHERE created_at < now() - interval '24 hours'")
            n = conn.execute(
                """SELECT COUNT(*) FILTER (WHERE user_id = %(u)s AND channel = %(c)s
                                             AND created_at > now() - interval '1 hour')      AS person,
                          COUNT(*) FILTER (WHERE sent_to_hash = %(d)s
                                             AND created_at > now() - interval '1 hour')      AS address,
                          COUNT(*) FILTER (WHERE channel = %(c)s AND status <> 'failed')      AS service,
                          COALESCE(EXTRACT(EPOCH FROM now() - MAX(created_at) FILTER (
                              WHERE user_id = %(u)s AND channel = %(c)s AND status <> 'failed')), 1e9) AS last_s
                     FROM lr_codes""", {"u": user_id, "c": channel, "d": sent_to_hash}).fetchone()
            if n["last_s"] < gap_s:
                raise StoreRefusal("wait_before_resend", retry_after=max(1, int(gap_s - n["last_s"]) + 1))
            if n["person"] >= per_hour or n["address"] >= per_hour:
                raise StoreRefusal("too_many_codes", retry_after=3600)
            if per_day_all and n["service"] >= per_day_all:
                log.error("Daily code limit reached for the whole service", channel=channel, limit=per_day_all)
                raise StoreRefusal("codes_paused", retry_after=3600)
            conn.execute("""INSERT INTO lr_codes (id, user_id, channel, sent_to_hash, code_hash, expires_at)
                            VALUES (%s, %s, %s, %s, %s, now() + make_interval(secs => %s))""",
                         (code_id, user_id, channel, sent_to_hash, code_hash, valid_s))
        return str(code_id)

    def code_not_sent(self, code_id: str) -> None:
        """It never left: it cannot be used and does not hold up the next one.
        It still counts towards the hourly limit."""
        with self._connection() as conn:
            conn.execute("UPDATE lr_codes SET status = 'failed' WHERE id = %s", (code_id,))

    def check_code(self, *, user_id: str, channel: str, sent_to: str, sent_to_hash: str, code_hash: str,
                   max_tries: int) -> None:
        """Only the newest code sent to the address on file counts. Confirms the
        address, or refuses with the reason."""
        column, stamp = (("email", "email_confirmed_at") if channel == EMAIL else ("phone", "phone_confirmed_at"))
        refusal: Optional[StoreRefusal] = None
        with self._connection() as conn:
            self._person_for_update(conn, user_id)
            row = conn.execute(
                """SELECT id, code_hash, tries, status, expires_at > now() AS valid FROM lr_codes
                    WHERE user_id = %s AND channel = %s AND sent_to_hash = %s AND status <> 'failed'
                    ORDER BY created_at DESC LIMIT 1 FOR UPDATE""", (user_id, channel, sent_to_hash)).fetchone()
            if row is None or row["status"] != "sent" or not row["valid"]:
                refusal = StoreRefusal("code_expired")
            elif row["tries"] >= max_tries:
                refusal = StoreRefusal("too_many_tries")
            elif row["code_hash"] != code_hash:
                conn.execute("UPDATE lr_codes SET tries = tries + 1 WHERE id = %s", (row["id"],))
                left = max_tries - row["tries"] - 1
                refusal = StoreRefusal("wrong_code", tries_left=left) if left else StoreRefusal("too_many_tries")
            else:
                conn.execute("UPDATE lr_codes SET status = 'used' WHERE id = %s", (row["id"],))
                conn.execute(f"""UPDATE lr_people SET {stamp} = now(), updated_at = now()
                                  WHERE user_id = %s AND {column} = %s""", (user_id, sent_to))
        if refusal is not None:              # after the block: the wrong try must stay counted
            raise refusal

    # -------------------------------------------------------------- our team

    def review_list(self, status: str, limit: int, offset: int) -> dict:
        with self._connection() as conn:
            counts = conn.execute("SELECT status, COUNT(*) AS n FROM lr_lawyers GROUP BY status").fetchall()
            rows = conn.execute(
                """SELECT l.public_id, p.name, l.bar_council, l.office_city, l.status, l.submitted_at, l.decided_at
                     FROM lr_lawyers l JOIN lr_people p USING (user_id) WHERE l.status = %s
                    ORDER BY l.submitted_at NULLS LAST, l.user_id LIMIT %s OFFSET %s""",
                (status, limit, offset)).fetchall()
        return {"counts": {s: 0 for s in STATUSES} | {c["status"]: c["n"] for c in counts}, "items": rows}

    def review_get(self, public_id: str) -> Optional[dict]:
        with self._connection() as conn:
            row = conn.execute(
                """SELECT l.*, p.name, p.email, p.phone, p.email_confirmed_at, p.phone_confirmed_at,
                          (SELECT f.content FROM lr_photos f WHERE f.user_id = l.user_id) AS photo,
                          EXISTS (SELECT 1 FROM lr_id_cards c WHERE c.user_id = l.user_id) AS has_id_card
                     FROM lr_lawyers l JOIN lr_people p USING (user_id) WHERE l.public_id = %s""",
                (public_id,)).fetchone()
            if row is None:
                return None
            row["history"] = conn.execute(
                """SELECT decision, reason, reviewer, called, created_at FROM lr_reviews
                    WHERE user_id = %s ORDER BY id DESC LIMIT 20""", (row["user_id"],)).fetchall()
        return row

    def review_card(self, public_id: str) -> Optional[dict]:
        with self._connection() as conn:
            return conn.execute("""SELECT c.content, c.content_type FROM lr_id_cards c
                                     JOIN lr_lawyers l USING (user_id) WHERE l.public_id = %s""",
                                (public_id,)).fetchone()

    def decide(self, public_id: str, *, decision: str, reviewer: str, reason: str, called: bool,
               submitted_at: Optional[datetime]) -> str:
        """``approved`` / ``rejected`` a waiting lawyer, or ``removed`` a listed
        one. ``submitted_at`` is what the reviewer had on screen: if the lawyer
        has sent something newer, the decision is refused."""
        with self._connection() as conn:
            row = conn.execute("SELECT user_id, status, submitted_at FROM lr_lawyers WHERE public_id = %s FOR UPDATE",
                               (public_id,)).fetchone()
            if row is None:
                raise StoreRefusal("not_found")
            if row["status"] != (APPROVED if decision == "removed" else WAITING):
                raise StoreRefusal("status_changed", status=row["status"])
            if decision != "removed" and row["submitted_at"] != submitted_at:
                raise StoreRefusal("changed_since_opened")
            conn.execute("""INSERT INTO lr_reviews (user_id, decision, reason, reviewer, called)
                            VALUES (%s, %s, %s, %s, %s)""", (row["user_id"], decision, reason, reviewer, called))
            status = APPROVED if decision == "approved" else REJECTED
            conn.execute("""UPDATE lr_lawyers SET status = %s, decided_at = now(), updated_at = now()
                             WHERE public_id = %s""", (status, public_id))
        log.info("Listing decided", user=row["user_id"][:8], decision=decision)
        return status

    def tidy(self) -> dict:
        """Cards nobody needs to look at any more, and old codes."""
        with self._connection() as conn:
            cards = conn.execute(
                """DELETE FROM lr_id_cards c USING lr_lawyers l
                    WHERE l.user_id = c.user_id AND l.status <> 'waiting'
                      AND GREATEST(c.uploaded_at, l.decided_at) < now() - make_interval(days => %s)""",
                (CARD_KEEP_DAYS,)).rowcount
            codes = conn.execute("DELETE FROM lr_codes WHERE created_at < now() - interval '24 hours'").rowcount
        return {"cards": cards, "codes": codes}


_store: Optional[LawyerStore] = None
_store_lock = threading.Lock()


def get_lawyer_store() -> LawyerStore:
    global _store
    if _store is None:
        with _store_lock:
            if _store is None:
                from core.settings import POSTGRES_URL
                _store = LawyerStore(POSTGRES_URL)
    return _store
