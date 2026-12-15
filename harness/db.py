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
                                       world_json, virtual_now, gateway_json, answer_json, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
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
                ),
            )
            return answer, True

    def get_order(self, order_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if row is None:
            return None
        order = dict(row)
        for col in ("world_json", "gateway_json", "release_json", "answer_json"):
            order[col.removesuffix("_json")] = _loads(order.pop(col))
        return order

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

    @staticmethod
    def _outbox_row(row: sqlite3.Row) -> dict[str, Any]:
        found = dict(row)
        found["args"] = _loads(found.pop("args_json"))
        found["result"] = _loads(found.pop("result_json"))
        return found
