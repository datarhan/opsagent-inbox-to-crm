"""SQLite store: one row per email, the actions taken for it, and the approval queue."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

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
    payload_hash TEXT NOT NULL,          -- what the approver was shown
    status       TEXT NOT NULL,          -- pending, approved, rejected
    decided_by   TEXT,
    decided_at   TEXT,
    created_at   TEXT NOT NULL
);
"""


class ApprovalError(Exception):
    pass


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def payload_hash(payload: dict) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def connect(path: str | Path) -> sqlite3.Connection:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn


def has_record(conn: sqlite3.Connection, message_hash: str) -> bool:
    return conn.execute("SELECT 1 FROM records WHERE message_hash = ?", (message_hash,)).fetchone() is not None


def save(conn: sqlite3.Connection, record: dict, action: dict | None) -> bool:
    """Write one email's record, action and approval request in one transaction. False if already stored."""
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
        if action is not None:
            held = action["hold_reason"] is not None
            digest = payload_hash(action["payload"])
            cur = conn.execute(
                "INSERT INTO actions (message_hash, action_type, payload_json, payload_hash, status, created_at,"
                " executed_at) VALUES (?,?,?,?,?,?,?)",
                (record["message_hash"], action["type"], json.dumps(action["payload"], sort_keys=True), digest,
                 "pending_approval" if held else "executed", now(), None if held else now()),
            )
            if held:
                conn.execute(
                    "INSERT INTO approval_queue (action_id, message_hash, action_type, amount, currency, reason,"
                    " payload_hash, status, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (cur.lastrowid, record["message_hash"], action["type"], action["payload"].get("amount"),
                     action["payload"].get("currency"), action["hold_reason"], digest, "pending", now()),
                )
        conn.execute("COMMIT")
        return True
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def pending(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT q.id, q.reason, q.created_at, a.action_type, a.payload_json, r.sender, r.subject, r.message_id"
        " FROM approval_queue q JOIN actions a ON a.id = q.action_id JOIN records r ON r.message_hash = a.message_hash"
        " WHERE q.status = 'pending' ORDER BY q.id"
    ).fetchall()


def decide(conn: sqlite3.Connection, queue_id: int, decision: str, by: str) -> str:
    """Approve or reject one queued action. The decision counts only for the payload that was queued."""
    if decision not in ("approve", "reject"):
        raise ApprovalError("decision must be approve or reject")
    if not by.strip():
        raise ApprovalError("a decision needs the name of the person who made it")
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT q.status, q.payload_hash, q.action_id, a.payload_json, a.status AS action_status"
            " FROM approval_queue q JOIN actions a ON a.id = q.action_id WHERE q.id = ?", (queue_id,),
        ).fetchone()
        if row is None:
            raise ApprovalError(f"no queued action with id {queue_id}")
        if row["status"] != "pending" or row["action_status"] != "pending_approval":
            raise ApprovalError(f"queued action {queue_id} was already decided ({row['status']})")
        if payload_hash(json.loads(row["payload_json"])) != row["payload_hash"]:
            raise ApprovalError(f"queued action {queue_id} changed after it was queued; not executed")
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


def summary(conn: sqlite3.Connection) -> dict:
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
    }
