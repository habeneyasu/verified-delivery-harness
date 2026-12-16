"""SQLite store shared by the front door and every app process (SPEC §5).

Why a database: the contract needs memory that outlives one call, one
process and one restart: the first answer to each request_id, each order_id,
pending approvals, ticket decisions, which version is live, and which side
effects are done. v1 and v2 run as separate processes during a switch, so
this memory cannot live in Python objects.

Every table carries run_id, so up to 3 runs of one scenario never mix.
WAL mode + busy timeout let several processes write at the same moment.
This file holds the schema and the queries the front door needs; ticket,
approval and outbox queries come with the steps that use them.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    order_id      TEXT PRIMARY KEY,
    run_id        TEXT NOT NULL,
    kind          TEXT NOT NULL CHECK (kind IN ('new_product', 'change')),
    product_id    TEXT NOT NULL,
    client_name   TEXT,
    request_text  TEXT,
    world_json    TEXT NOT NULL,            -- mcp_url, factory_token, app_token, expires_at
    virtual_now   TEXT,
    gateway_json  TEXT,                     -- model_gateway, if the order offered one
    state         TEXT NOT NULL DEFAULT 'queued'
                  CHECK (state IN ('queued','discovering','building','testing','deploying','live','failed')),
    stage         TEXT,
    note          TEXT,
    release_json  TEXT,
    answer_json   TEXT NOT NULL,            -- first submit_order answer, returned on repeats
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS orders_by_product ON orders (product_id, kind, created_at);

CREATE TABLE IF NOT EXISTS versions (
    run_id        TEXT NOT NULL,
    product_id    TEXT NOT NULL,
    version       TEXT NOT NULL,
    mold_version  INTEGER,
    commit_sha    TEXT,
    port          INTEGER,
    health        TEXT,
    is_live       INTEGER NOT NULL DEFAULT 0 CHECK (is_live IN (0, 1)),
    started_at    REAL,
    stopped_at    REAL,
    PRIMARY KEY (run_id, product_id, version)
);
-- At most one live version per product per run; the switch flips it in one transaction.
CREATE UNIQUE INDEX IF NOT EXISTS one_live_version ON versions (run_id, product_id) WHERE is_live = 1;

CREATE TABLE IF NOT EXISTS deliveries (
    run_id            TEXT NOT NULL,
    request_id        TEXT NOT NULL,
    product_id        TEXT NOT NULL,
    kind              TEXT,
    state             TEXT NOT NULL CHECK (state IN ('in_flight', 'done')),
    lease_until       REAL,                 -- an in_flight row past this is treated as unanswered
    result_json       TEXT,                 -- the first answer, returned unchanged on repeats
    served_by_version TEXT,
    received_at       REAL NOT NULL,
    answered_at       REAL,
    PRIMARY KEY (run_id, request_id)
);

CREATE TABLE IF NOT EXISTS tickets (
    run_id          TEXT NOT NULL,
    ticket_id       TEXT NOT NULL,
    opened_at       TEXT,                   -- virtual time; picks the policy version
    reading_json    TEXT,                   -- the model's reading, reused for consistency
    decision_json   TEXT,                   -- returned again for re-sent tickets
    policy_version  INTEGER,
    payload_json    TEXT,                   -- the ticket.created payload, to re-run a deferred ticket
    virtual_now     TEXT,
    lock_holder     TEXT,
    lock_until      REAL,
    PRIMARY KEY (run_id, ticket_id)
);

CREATE TABLE IF NOT EXISTS approvals (
    run_id          TEXT NOT NULL,
    ticket_id       TEXT NOT NULL,
    plan_json       TEXT NOT NULL,          -- saved before teamchat_request_approval
    plan_format     INTEGER NOT NULL DEFAULT 1,
    approval_id     TEXT,
    state           TEXT NOT NULL CHECK (state IN ('pending', 'executing', 'done', 'rejected')),
    event_ids_json  TEXT NOT NULL DEFAULT '[]',
    result_json     TEXT,
    PRIMARY KEY (run_id, ticket_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS approvals_by_id ON approvals (run_id, approval_id) WHERE approval_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS outbox (
    run_id          TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    ticket_id       TEXT NOT NULL,
    step            TEXT NOT NULL,
    args_json       TEXT NOT NULL,
    state           TEXT NOT NULL CHECK (state IN ('todo', 'done')),
    result_json     TEXT,
    created_at      REAL NOT NULL,
    done_at         REAL,
    PRIMARY KEY (run_id, idempotency_key)
);
"""


def _dumps(value: Any) -> str | None:
    return None if value is None else json.dumps(value, sort_keys=True)


def _loads(text: str | None) -> Any:
    return None if text is None else json.loads(text)


class Store:
    def __init__(self, path: Path, clock=time.time) -> None:
        self.path = Path(path)
        self.clock = clock

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """One short-lived connection per operation: safe across threads and processes."""
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 10000")
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """BEGIN IMMEDIATE takes the write lock up front, so read-then-write is atomic."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def init(self) -> None:
        """Create the file and tables. Safe to run on every start."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)
            for table, column in (("tickets", "payload_json TEXT"), ("tickets", "virtual_now TEXT"),
                                  ("versions", "order_id TEXT"), ("versions", "mold_path TEXT"),
                                  ("orders", "ext_order_id TEXT")):
                try:  # databases made before these columns
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column}")
                except sqlite3.OperationalError:
                    pass

    # ---- orders -----------------------------------------------------------

    def save_order(self, order: dict[str, Any], answer: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Insert the order once. Returns (stored first answer, was_new).

        The same order_id twice is one order: a repeat gets the first answer
        back and changes nothing.
        """
        now = self.clock()
        with self.transaction() as conn:
            row = conn.execute("SELECT answer_json FROM orders WHERE order_id = ?", (order["order_id"],)).fetchone()
            if row is not None:
                return _loads(row["answer_json"]), False
            conn.execute(
                """INSERT INTO orders (order_id, run_id, kind, product_id, client_name, request_text,
                                       world_json, virtual_now, gateway_json, answer_json, created_at, updated_at,
                                       ext_order_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    order["order_id"],
                    order["run_id"],
                    order["kind"],
                    order["product_id"],
                    order.get("client_name"),
                    order.get("request_text"),
                    _dumps(order["world"]),
                    order.get("virtual_now"),
                    _dumps(order.get("model_gateway")),
                    _dumps(answer),
                    now,
                    now,
                    order.get("ext_order_id") or order["order_id"],
                ),
            )
            return answer, True

    def webhook_secrets(self, product_id: str) -> list[str]:
        """The webhook_secret of this product's latest orders: Sim Hours signs webhooks to the app with it."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT world_json FROM orders WHERE product_id = ? ORDER BY created_at DESC LIMIT 5", (product_id,)
            ).fetchall()
        out = []
        for (w,) in rows:
            secret = (json.loads(w) or {}).get("webhook_secret")
            if secret and secret not in out:
                out.append(secret)
        return out

    def get_order(self, order_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if row is None:
            return None
        order = dict(row)
        for col in ("world_json", "gateway_json", "release_json", "answer_json"):
            order[col.removesuffix("_json")] = _loads(order.pop(col))
        return order

    def order_by_ext(self, ext_order_id: str) -> dict[str, Any] | None:
        """order_status carries only Sim Hours' order id: the latest run's order with that id."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT order_id FROM orders WHERE ext_order_id = ? OR order_id = ? ORDER BY created_at DESC LIMIT 1",
                (ext_order_id, ext_order_id),
            ).fetchone()
        return None if row is None else self.get_order(row["order_id"])

    def update_order(
        self,
        order_id: str,
        state: str,
        stage: str | None = None,
        note: str | None = None,
        release: dict[str, Any] | None = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """UPDATE orders SET state = ?, stage = ?, note = ?,
                          release_json = COALESCE(?, release_json), updated_at = ?
                   WHERE order_id = ?""",
                (state, stage, note, _dumps(release), self.clock(), order_id),
            )

    def run_for_product(self, product_id: str) -> str | None:
        """deliver carries product_id but no run_id: use the latest run that ordered this product."""
        with self.connect() as conn:
            row = conn.execute(
                """SELECT run_id FROM orders WHERE product_id = ? AND kind = 'new_product'
                   ORDER BY created_at DESC LIMIT 1""",
                (product_id,),
            ).fetchone()
        return None if row is None else row["run_id"]

    # ---- deliveries -------------------------------------------------------

    def claim_delivery(
        self, run_id: str, request_id: str, product_id: str, kind: str | None, lease_s: float
    ) -> dict[str, Any] | None:
        """Claim a request_id for processing.

        Returns None if this caller now owns it (new, or an old claim whose
        lease ran out). Otherwise returns the existing row: state 'done' with
        the first result, or 'in_flight' owned by someone else.
        """
        now = self.clock()
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM deliveries WHERE run_id = ? AND request_id = ?", (run_id, request_id)
            ).fetchone()
            if row is None:
                conn.execute(
                    """INSERT INTO deliveries (run_id, request_id, product_id, kind, state, lease_until, received_at)
                       VALUES (?, ?, ?, ?, 'in_flight', ?, ?)""",
                    (run_id, request_id, product_id, kind, now + lease_s, now),
                )
                return None
            if row["state"] == "in_flight" and (row["lease_until"] or 0) < now:
                conn.execute(
                    "UPDATE deliveries SET lease_until = ? WHERE run_id = ? AND request_id = ?",
                    (now + lease_s, run_id, request_id),
                )
                return None
            found = dict(row)
            found["result"] = _loads(found.pop("result_json"))
            return found

    def finish_delivery(
        self, run_id: str, request_id: str, result: dict[str, Any], served_by_version: str | None
    ) -> dict[str, Any]:
        """Store the answer once. If one is already stored, keep and return the first."""
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT state, result_json FROM deliveries WHERE run_id = ? AND request_id = ?",
                (run_id, request_id),
            ).fetchone()
            if row is not None and row["state"] == "done":
                return _loads(row["result_json"])
            conn.execute(
                """UPDATE deliveries SET state = 'done', result_json = ?, served_by_version = ?,
                          answered_at = ?, lease_until = NULL
                   WHERE run_id = ? AND request_id = ?""",
                (_dumps(result), served_by_version, self.clock(), run_id, request_id),
            )
            return result

    # ---- outbox (SPEC §6: every world-changing step is saved before the call) ----

    def outbox_add(
        self, run_id: str, key: str, ticket_id: str, step: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        """Record a step before calling the world. Returns the stored row (existing one if the key is known)."""
        with self.transaction() as conn:
            conn.execute(
                """INSERT INTO outbox (run_id, idempotency_key, ticket_id, step, args_json, state, created_at)
                   VALUES (?, ?, ?, ?, ?, 'todo', ?)
                   ON CONFLICT (run_id, idempotency_key) DO NOTHING""",
                (run_id, key, ticket_id, step, _dumps(args), self.clock()),
            )
            row = conn.execute(
                "SELECT * FROM outbox WHERE run_id = ? AND idempotency_key = ?", (run_id, key)
            ).fetchone()
        return self._outbox_row(row)

    def outbox_done(self, run_id: str, key: str, result: Any) -> None:
        with self.connect() as conn:
            conn.execute(
                """UPDATE outbox SET state = 'done', result_json = ?, done_at = ?
                   WHERE run_id = ? AND idempotency_key = ? AND state = 'todo'""",
                (_dumps(result), self.clock(), run_id, key),
            )

    def outbox_pending(self, run_id: str, ticket_id: str | None = None) -> list[dict[str, Any]]:
        """Steps not yet confirmed done, oldest first (for resume after a crash or an outage)."""
        sql = "SELECT * FROM outbox WHERE run_id = ? AND state = 'todo'"
        params: tuple[Any, ...] = (run_id,)
        if ticket_id is not None:
            sql += " AND ticket_id = ?"
            params += (ticket_id,)
        with self.connect() as conn:
            rows = conn.execute(sql + " ORDER BY created_at, rowid", params).fetchall()
        return [self._outbox_row(r) for r in rows]

    def outbox_for_ticket(self, run_id: str, ticket_id: str) -> list[dict[str, Any]]:
        """Every step of a ticket, done or not, in order (for the delivery trace)."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM outbox WHERE run_id = ? AND ticket_id = ? ORDER BY created_at, rowid", (run_id, ticket_id)
            ).fetchall()
        return [self._outbox_row(r) for r in rows]

    @staticmethod
    def _outbox_row(row: sqlite3.Row) -> dict[str, Any]:
        found = dict(row)
        found["args"] = _loads(found.pop("args_json"))
        found["result"] = _loads(found.pop("result_json"))
        return found

    # ---- tickets: lock, reading, decision (SPEC §5, §6) -----------------------------

    def lock_ticket(self, run_id: str, ticket_id: str, holder: str, lease_s: float) -> bool:
        """Take the per-ticket lock, so two versions never act on one ticket at once."""
        now = self.clock()
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT lock_holder, lock_until FROM tickets WHERE run_id = ? AND ticket_id = ?", (run_id, ticket_id)
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO tickets (run_id, ticket_id, lock_holder, lock_until) VALUES (?, ?, ?, ?)",
                    (run_id, ticket_id, holder, now + lease_s),
                )
                return True
            if row["lock_holder"] in (None, holder) or (row["lock_until"] or 0) < now:
                conn.execute(
                    "UPDATE tickets SET lock_holder = ?, lock_until = ? WHERE run_id = ? AND ticket_id = ?",
                    (holder, now + lease_s, run_id, ticket_id),
                )
                return True
            return False

    def unlock_ticket(self, run_id: str, ticket_id: str, holder: str) -> None:
        with self.connect() as conn:
            conn.execute(
                """UPDATE tickets SET lock_holder = NULL, lock_until = NULL
                   WHERE run_id = ? AND ticket_id = ? AND lock_holder = ?""",
                (run_id, ticket_id, holder),
            )

    def get_ticket(self, run_id: str, ticket_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM tickets WHERE run_id = ? AND ticket_id = ?", (run_id, ticket_id)).fetchone()
        if row is None:
            return None
        found = dict(row)
        found["reading"] = _loads(found.pop("reading_json"))
        found["decision"] = _loads(found.pop("decision_json"))
        return found

    def save_reading(self, run_id: str, ticket_id: str, reading: dict[str, Any]) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE tickets SET reading_json = ? WHERE run_id = ? AND ticket_id = ?",
                (_dumps(reading), run_id, ticket_id),
            )

    def save_decision(
        self, run_id: str, ticket_id: str, decision: dict[str, Any], opened_at: str | None, policy_version: int | None
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """UPDATE tickets SET decision_json = ?, opened_at = COALESCE(?, opened_at),
                          policy_version = COALESCE(?, policy_version)
                   WHERE run_id = ? AND ticket_id = ?""",
                (_dumps(decision), opened_at, policy_version, run_id, ticket_id),
            )

    # ---- approvals (SPEC §8: plan saved before the request; claimed once) -------------

    def approval_create(self, run_id: str, ticket_id: str, plan: dict[str, Any], plan_format: int = 1) -> None:
        with self.connect() as conn:
            conn.execute(
                """INSERT INTO approvals (run_id, ticket_id, plan_json, plan_format, state)
                   VALUES (?, ?, ?, ?, 'pending') ON CONFLICT (run_id, ticket_id) DO NOTHING""",
                (run_id, ticket_id, _dumps(plan), plan_format),
            )

    def approval_attach_id(self, run_id: str, ticket_id: str, approval_id: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE approvals SET approval_id = ? WHERE run_id = ? AND ticket_id = ? AND approval_id IS NULL",
                (approval_id, run_id, ticket_id),
            )

    def approval_get(self, run_id: str, *, approval_id: str | None = None, ticket_id: str | None = None) -> dict[str, Any] | None:
        col, value = ("approval_id", approval_id) if approval_id is not None else ("ticket_id", ticket_id)
        with self.connect() as conn:
            row = conn.execute(f"SELECT * FROM approvals WHERE run_id = ? AND {col} = ?", (run_id, value)).fetchone()
        if row is None:
            return None
        found = dict(row)
        found["plan"] = _loads(found.pop("plan_json"))
        found["result"] = _loads(found.pop("result_json"))
        found["event_ids"] = _loads(found.pop("event_ids_json"))
        return found

    def approval_claim(self, run_id: str, approval_id: str, event_id: str | None) -> bool:
        """Claim a pending approval in one statement. False = already claimed (a duplicate event)."""
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT state, event_ids_json FROM approvals WHERE run_id = ? AND approval_id = ?", (run_id, approval_id)
            ).fetchone()
            if row is None:
                return False
            events = _loads(row["event_ids_json"]) or []
            if event_id and event_id not in events:
                events.append(event_id)
            claimed = conn.execute(
                """UPDATE approvals SET state = 'executing', event_ids_json = ?
                   WHERE run_id = ? AND approval_id = ? AND state = 'pending'""",
                (_dumps(events), run_id, approval_id),
            ).rowcount == 1
            if not claimed:
                conn.execute(
                    "UPDATE approvals SET event_ids_json = ? WHERE run_id = ? AND approval_id = ?",
                    (_dumps(events), run_id, approval_id),
                )
            return claimed

    def approval_finish(self, run_id: str, approval_id: str, state: str, result: dict[str, Any]) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE approvals SET state = ?, result_json = ? WHERE run_id = ? AND approval_id = ?",
                (state, _dumps(result), run_id, approval_id),
            )

    def save_payload(self, run_id: str, ticket_id: str, payload: Any, virtual_now: str | None) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE tickets SET payload_json = ?, virtual_now = ? WHERE run_id = ? AND ticket_id = ?",
                (_dumps(payload), virtual_now, run_id, ticket_id),
            )

    def change_in_flight(self, run_id: str, product_id: str, max_age_s: float = 600.0) -> bool:
        """A change order for this product is accepted but not yet live (or failed). Stale ones are ignored."""
        with self.connect() as conn:
            row = conn.execute(
                """SELECT 1 FROM orders WHERE run_id = ? AND product_id = ? AND kind = 'change'
                   AND state IN ('queued', 'discovering', 'building', 'testing', 'deploying')
                   AND updated_at > ? LIMIT 1""",
                (run_id, product_id, self.clock() - max_age_s),
            ).fetchone()
        return row is not None

    def approvals_pending(self, run_id: str) -> list[dict[str, Any]]:
        """Approvals requested (id known) and not yet decided: the background loop asks for their status."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT ticket_id, approval_id FROM approvals WHERE run_id = ? AND state = 'pending' AND approval_id IS NOT NULL",
                (run_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def undecided_tickets(self, run_id: str) -> list[dict[str, Any]]:
        """Tickets received but not yet decided (deferred during an outage), for a background retry."""
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT ticket_id, payload_json, virtual_now FROM tickets
                   WHERE run_id = ? AND decision_json IS NULL AND payload_json IS NOT NULL""",
                (run_id,),
            ).fetchall()
        return [{"ticket_id": r["ticket_id"], "payload": _loads(r["payload_json"]), "virtual_now": r["virtual_now"]} for r in rows]

    def release_delivery(self, run_id: str, request_id: str) -> None:
        """Drop an unanswered claim (no app could take it), so Sim Hours' retry is processed afresh."""
        with self.connect() as conn:
            conn.execute(
                "DELETE FROM deliveries WHERE run_id = ? AND request_id = ? AND state = 'in_flight'", (run_id, request_id)
            )

    # ---- versions (SPEC §6: one live version per product, flipped in one transaction) -----

    def version_add(
        self, run_id: str, product_id: str, version: str, port: int, order_id: str, mold_path: str,
        commit_sha: str | None = None, mold_version: int | None = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """INSERT INTO versions (run_id, product_id, version, port, order_id, mold_path, commit_sha,
                                         mold_version, health, is_live, started_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'healthy', 0, ?)
                   ON CONFLICT (run_id, product_id, version) DO UPDATE SET
                     port = excluded.port, health = 'healthy', started_at = excluded.started_at, stopped_at = NULL""",
                (run_id, product_id, version, port, order_id, mold_path, commit_sha, mold_version, self.clock()),
            )

    def version_set_live(self, run_id: str, product_id: str, version: str) -> str | None:
        """Make `version` the live one; returns the version that was live before."""
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT version FROM versions WHERE run_id = ? AND product_id = ? AND is_live = 1", (run_id, product_id)
            ).fetchone()
            conn.execute("UPDATE versions SET is_live = 0 WHERE run_id = ? AND product_id = ?", (run_id, product_id))
            conn.execute(
                "UPDATE versions SET is_live = 1 WHERE run_id = ? AND product_id = ? AND version = ?",
                (run_id, product_id, version),
            )
            return None if row is None else row["version"]

    def version_get(self, run_id: str, product_id: str, version: str | None = None) -> dict[str, Any] | None:
        """One version, or the live one when version is None."""
        with self.connect() as conn:
            if version is None:
                row = conn.execute(
                    "SELECT * FROM versions WHERE run_id = ? AND product_id = ? AND is_live = 1", (run_id, product_id)
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM versions WHERE run_id = ? AND product_id = ? AND version = ?",
                    (run_id, product_id, version),
                ).fetchone()
        return None if row is None else dict(row)

    def version_stopped(self, run_id: str, product_id: str, version: str) -> None:
        with self.connect() as conn:
            conn.execute(
                """UPDATE versions SET health = 'stopped', stopped_at = ?
                   WHERE run_id = ? AND product_id = ? AND version = ?""",
                (self.clock(), run_id, product_id, version),
            )
