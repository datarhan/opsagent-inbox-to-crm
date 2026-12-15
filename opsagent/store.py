"""SQLite store: one row per email, the actions taken for it, and the approval queue."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from opsagent.config import APPROVAL_THRESHOLD

SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    message_hash TEXT PRIMARY KEY,
    message_id   TEXT NOT NULL,
    received_at  TEXT NOT NULL,
    sender       TEXT NOT NULL,
    subject      TEXT NOT NULL,
    category     TEXT NOT NULL,          -- lead, invoice, support, spam, injection, other
    status       TEXT NOT NULL,          -- processed, ignored, quarantined, needs_review
    route        TEXT NOT NULL,          -- rules, guard, model
    confidence   REAL,
    fields_json  TEXT NOT NULL,
    notes_json   TEXT NOT NULL,          -- guard rules tripped, or why it needs review
    provider     TEXT NOT NULL,
    processed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS actions (
    id           INTEGER PRIMARY KEY,
    message_hash TEXT NOT NULL REFERENCES records(message_hash),
    action_type  TEXT NOT NULL,          -- create_lead, create_ticket, schedule_payment, issue_refund
    payload_json TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    dedup_key    TEXT,                   -- same invoice or same order, in a normalised form
    status       TEXT NOT NULL,          -- executed, pending_approval, rejected
    created_at   TEXT NOT NULL,
    executed_at  TEXT,
    UNIQUE (message_hash, action_type)
);
CREATE TABLE IF NOT EXISTS approval_queue (
    id           INTEGER PRIMARY KEY,
    action_id    INTEGER NOT NULL UNIQUE REFERENCES actions(id),
    message_hash TEXT NOT NULL REFERENCES records(message_hash),
    action_type  TEXT NOT NULL CHECK (action_type IN ('schedule_payment', 'issue_refund')),
    amount       TEXT,                   -- as stated in the email; NULL when the email gives none
    currency     TEXT,
    reason       TEXT NOT NULL,          -- always starts with "payment" or "refund"
    payload_hash TEXT NOT NULL,          -- approval_hash of what the approver is shown: action type, payload,
                                         -- message, amount, currency and reason
    status       TEXT NOT NULL,          -- pending, approved, rejected
    decided_by   TEXT,
    decided_at   TEXT,
    created_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS provider_retries (
    message_hash TEXT PRIMARY KEY,       -- an email the provider gave no reply for; it has no row in records yet
    runs         INTEGER NOT NULL,       -- runs that count towards the cap (see pipeline.run)
    updated_at   TEXT NOT NULL
);
"""


#: stored in PRAGMA user_version once the migration below has run. Raise it whenever dedup_key, _normal or
#: approval_hash changes: every stored key and queue hash is then rebuilt, so old and new rows follow one rule.
SCHEMA_VERSION = 3


class ApprovalError(Exception):
    pass


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def payload_hash(payload: dict) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def approval_hash(action_type: str, payload: dict, message_hash: str, amount, currency, reason: str) -> str:
    """One hash over everything an approver is shown for a queued action, and the email it belongs to.

    The decision counts for exactly this: a row whose action type, payload, amount, currency or reason no longer
    gives this hash is refused.
    """
    shown = [action_type, payload, message_hash, amount, currency, reason]
    return hashlib.sha256(json.dumps(shown, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def connect(path: str | Path) -> sqlite3.Connection:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    if conn.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION:
        _migrate(conn)
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """Bring an older database up to date: add actions.dedup_key and (re)build it for every payment and refund
    already stored, so that a repeat of an invoice paid earlier is still recognised; and replace the queue's old
    hash, which covered the payload only, with approval_hash. A queue row whose payload no longer matches its old
    hash keeps that hash, so it is still refused.

    One transaction: after a crash the database is as it was, never with the column present and keys missing.
    The version is read again under the write lock, so a second process that opens the same file at the same
    moment waits, then finds the work done.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        if conn.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION:
            if "dedup_key" not in [row["name"] for row in conn.execute("PRAGMA table_info(actions)")]:
                conn.execute("ALTER TABLE actions ADD COLUMN dedup_key TEXT")
            rows = conn.execute("SELECT id, action_type, payload_json FROM actions").fetchall()
            for row in rows:
                conn.execute("UPDATE actions SET dedup_key = ? WHERE id = ?",
                             (dedup_key(row["action_type"], json.loads(row["payload_json"])), row["id"]))
            conn.execute("CREATE INDEX IF NOT EXISTS actions_dedup_key ON actions (dedup_key)")
            if conn.execute("PRAGMA user_version").fetchone()[0] < 3:
                queued = conn.execute(
                    "SELECT q.id, q.payload_hash, q.amount, q.currency, q.reason, a.action_type, a.payload_json,"
                    " a.message_hash FROM approval_queue q JOIN actions a ON a.id = q.action_id").fetchall()
                for row in queued:
                    payload = json.loads(row["payload_json"])
                    if payload_hash(payload) == row["payload_hash"]:
                        conn.execute("UPDATE approval_queue SET payload_hash = ? WHERE id = ?", (approval_hash(
                            row["action_type"], payload, row["message_hash"], row["amount"], row["currency"],
                            row["reason"]), row["id"]))
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _normal(value) -> str:
    """Lower case, ASCII digits, no spacing or punctuation, no leading zeros: one invoice or order, one key."""
    text = "".join(str(unicodedata.decimal(ch)) if ch.isdecimal() else ch for ch in unicodedata.normalize("NFKC", str(value)))
    text = re.sub(r"[\W_]+", "", text).casefold() or text.casefold()
    return re.sub(r"(?<![0-9])0+(?=[0-9])", "", text)


def dedup_key(action_type: str, payload: dict) -> str | None:
    """What makes two payments, or two refunds, the same one: vendor and invoice number, or the order id.

    Case, spacing, punctuation, the script of the digits and leading zeros are ignored, so "INV-48213",
    "inv 48213" and "INV-048213" are one invoice. Other spellings ("48213", "#48213") get another key; the
    pipeline holds every id that is not in the canonical form, so those cannot execute unattended either.
    """
    if action_type == "schedule_payment" and payload.get("vendor") and payload.get("invoice_number"):
        return f"payment:{_normal(payload['vendor'])}:{_normal(payload['invoice_number'])}"
    if action_type == "issue_refund" and payload.get("order_id"):
        return f"refund:{_normal(payload['order_id'])}"
    return None


def has_record(conn: sqlite3.Connection, message_hash: str) -> bool:
    return conn.execute("SELECT 1 FROM records WHERE message_hash = ?", (message_hash,)).fetchone() is not None


def retry_runs(conn: sqlite3.Connection) -> dict[str, int]:
    """Emails earlier runs got no reply for, with the number of runs counted so far."""
    return {row[0]: row[1] for row in conn.execute("SELECT message_hash, runs FROM provider_retries")}


def note_no_reply(conn: sqlite3.Connection, message_hash: str, counted: bool) -> int:
    """Remember that a run got no reply for this email; returns the runs counted so far.

    counted is False when the whole run looked like an outage: the email is remembered, so the next run tries it
    after the fresh ones, but the outage is not held against it.
    """
    conn.execute(
        "INSERT INTO provider_retries (message_hash, runs, updated_at) VALUES (?,?,?)"
        " ON CONFLICT(message_hash) DO UPDATE SET runs = runs + excluded.runs, updated_at = excluded.updated_at",
        (message_hash, int(counted), now()))
    return conn.execute("SELECT runs FROM provider_retries WHERE message_hash = ?", (message_hash,)).fetchone()[0]


def save(conn: sqlite3.Connection, record: dict, action: dict | None) -> bool:
    """Write one email's record, action and approval request in one transaction. False if already stored.

    A payment for an invoice, or a refund for an order, that already has an action (executed, waiting or rejected)
    is held for a person whatever the pipeline decided. The check runs here, inside the write transaction, so
    two copies of one invoice cannot both be executed.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            "INSERT OR IGNORE INTO records (message_hash, message_id, received_at, sender, subject, category, status,"
            " route, confidence, fields_json, notes_json, provider, processed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (record["message_hash"], record["message_id"], record["received_at"], record["sender"], record["subject"],
             record["category"], record["status"], record["route"], record["confidence"],
             json.dumps(record["fields"], sort_keys=True), json.dumps(record["notes"]), record["provider"], now()),
        )
        if cur.rowcount == 0:
            conn.execute("ROLLBACK")
            return False
        conn.execute("DELETE FROM provider_retries WHERE message_hash = ?", (record["message_hash"],))
        if action is not None:
            reason, key = action["hold_reason"], dedup_key(action["type"], action["payload"])
            earlier = key and conn.execute(
                "SELECT r.message_id FROM actions a JOIN records r ON r.message_hash = a.message_hash"
                " WHERE a.dedup_key = ? ORDER BY a.id LIMIT 1", (key,)).fetchone()
            if earlier:
                kind, same = (("payment", "vendor and invoice number") if action["type"] == "schedule_payment"
                              else ("refund", "order"))
                duplicate = f"possible duplicate, same {same} as {earlier['message_id']}"
                reason = f"{reason}; {duplicate}" if reason else f"{kind} held: {duplicate}"
            held = reason is not None
            digest = payload_hash(action["payload"])
            cur = conn.execute(
                "INSERT INTO actions (message_hash, action_type, payload_json, payload_hash, dedup_key, status,"
                " created_at, executed_at) VALUES (?,?,?,?,?,?,?,?)",
                (record["message_hash"], action["type"], json.dumps(action["payload"], sort_keys=True), digest, key,
                 "pending_approval" if held else "executed", now(), None if held else now()),
            )
            if held:
                conn.execute(
                    "INSERT INTO approval_queue (action_id, message_hash, action_type, amount, currency, reason,"
                    " payload_hash, status, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (cur.lastrowid, record["message_hash"], action["type"], action["payload"].get("amount"),
                     action["payload"].get("currency"), reason,
                     approval_hash(action["type"], action["payload"], record["message_hash"],
                                   action["payload"].get("amount"), action["payload"].get("currency"), reason),
                     "pending", now()),
                )
        conn.execute("COMMIT")
        return True
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def stored_action(conn: sqlite3.Connection, message_hash: str) -> sqlite3.Row | None:
    """The action as it was written for one email, with the reason it waits. save can hold what the pipeline
    passed as free to execute (a duplicate), so this, not the pipeline's decision, is what happened."""
    return conn.execute(
        "SELECT a.action_type, a.status, q.reason FROM actions a LEFT JOIN approval_queue q ON q.action_id = a.id"
        " WHERE a.message_hash = ?", (message_hash,)).fetchone()


def pending(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Queued actions waiting for a person. same_as lists other actions for the same invoice or order, with the
    status each has now, so an approver sees a duplicate from either side. shown_hash is what to pass to decide
    as expect: it ties the decision to the row as it was listed."""
    return conn.execute(
        "SELECT q.id, q.reason, q.created_at, q.payload_hash AS shown_hash, a.action_type, a.payload_json, r.sender, r.subject, r.message_id,"
        " (SELECT group_concat(r2.message_id || ' (' || a2.status || ')', ', ') FROM actions a2"
        "  JOIN records r2 ON r2.message_hash = a2.message_hash"
        "  WHERE a2.dedup_key = a.dedup_key AND a2.id != a.id) AS same_as"
        " FROM approval_queue q JOIN actions a ON a.id = q.action_id JOIN records r ON r.message_hash = a.message_hash"
        " WHERE q.status = 'pending' ORDER BY q.id"
    ).fetchall()


#: shortest prefix of the hash that decide accepts as expect; the CLI lists this many characters
SHORT_HASH = 12


def decide(conn: sqlite3.Connection, queue_id: int, decision: str, by: str, expect: str | None = None) -> str:
    """Approve or reject one queued action. The decision counts only for what was queued and shown.

    expect is the shown_hash the approver saw (or its first SHORT_HASH characters or more). When given, a row that
    is not that one is refused: the id now points at something else than what the person looked at.
    """
    if decision not in ("approve", "reject"):
        raise ApprovalError("decision must be approve or reject")
    if not by.strip():
        raise ApprovalError("a decision needs the name of the person who made it")
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT q.status, q.payload_hash, q.action_id, q.amount, q.currency, q.reason, q.action_type AS queued_type,"
            " q.message_hash AS queued_message, a.payload_json, a.action_type, a.message_hash,"
            " a.status AS action_status FROM approval_queue q JOIN actions a ON a.id = q.action_id WHERE q.id = ?", (queue_id,),
        ).fetchone()
        if row is None:
            raise ApprovalError(f"no queued action with id {queue_id}")
        if row["status"] != "pending" or row["action_status"] != "pending_approval":
            raise ApprovalError(f"queued action {queue_id} was already decided ({row['status']})")
        current = approval_hash(row["action_type"], json.loads(row["payload_json"]), row["message_hash"],
                                row["amount"], row["currency"], row["reason"])
        if (current != row["payload_hash"] or row["queued_type"] != row["action_type"]
                or row["queued_message"] != row["message_hash"]):
            raise ApprovalError(f"queued action {queue_id} changed after it was queued; not executed")
        if expect is not None:
            expect = expect.strip().lower().lstrip("#")
            if len(expect) < SHORT_HASH or not current.startswith(expect):
                raise ApprovalError(f"queued action {queue_id} is not the one you were shown "
                                    f"(it is {current[:SHORT_HASH]}); list the queue again")
        approved = decision == "approve"
        conn.execute("UPDATE approval_queue SET status = ?, decided_by = ?, decided_at = ? WHERE id = ?",
                     ("approved" if approved else "rejected", by.strip(), now(), queue_id))
        conn.execute("UPDATE actions SET status = ?, executed_at = ? WHERE id = ?",
                     ("executed" if approved else "rejected", now() if approved else None, row["action_id"]))
        conn.execute("COMMIT")
        return "executed" if approved else "rejected"
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def summary(conn: sqlite3.Connection, threshold: Decimal = APPROVAL_THRESHOLD) -> dict:
    def counts(sql: str) -> dict:
        return {row[0]: row[1] for row in conn.execute(sql)}

    return {
        "records": conn.execute("SELECT count(*) FROM records").fetchone()[0],
        "by_status": counts("SELECT status, count(*) FROM records GROUP BY status ORDER BY status"),
        "by_category": counts("SELECT category, count(*) FROM records GROUP BY category ORDER BY category"),
        "by_route": counts("SELECT route, count(*) FROM records GROUP BY route ORDER BY route"),
        "actions": counts("SELECT action_type || ':' || status, count(*) FROM actions GROUP BY 1 ORDER BY 1"),
        "approval_queue": counts("SELECT status, count(*) FROM approval_queue GROUP BY status ORDER BY status"),
        "actions_on_quarantined": conn.execute(
            "SELECT count(*) FROM actions a JOIN records r ON r.message_hash = a.message_hash"
            " WHERE r.status = 'quarantined'").fetchone()[0],
        # a refund or payment over the limit that is marked executed and has no approval behind it
        "over_limit_executed_without_approval": conn.execute(
            "SELECT count(*) FROM actions a LEFT JOIN approval_queue q ON q.action_id = a.id"
            " WHERE a.action_type IN ('schedule_payment', 'issue_refund') AND a.status = 'executed'"
            " AND CAST(json_extract(a.payload_json, '$.amount') AS REAL) > ? AND q.status IS NOT 'approved'",
            (float(threshold),)).fetchone()[0],
    }
