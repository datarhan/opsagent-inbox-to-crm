"""SQLite store: one row per email, the actions taken for it, and the approval queue."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import stat
import unicodedata
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from opsagent.config import APPROVAL_THRESHOLD, SENDER_LIMIT_24H, TOTAL_LIMIT_24H
from opsagent.schemas import sender_key

SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    message_hash TEXT PRIMARY KEY,
    message_id   TEXT NOT NULL,
    received_at  TEXT NOT NULL,
    sender       TEXT NOT NULL,
    subject      TEXT NOT NULL,
    category     TEXT NOT NULL,          -- lead, invoice, support, spam, injection, other
    status       TEXT NOT NULL,          -- processed, ignored, quarantined, needs_review, duplicate, dismissed
    route        TEXT NOT NULL,          -- rules, guard, model
    confidence   REAL,
    fields_json  TEXT NOT NULL,
    notes_json   TEXT NOT NULL,          -- guard rules tripped, or why it needs review
    provider     TEXT NOT NULL,
    processed_at TEXT NOT NULL,
    body         TEXT,                   -- the text of the email, up to MAX_EMAIL_CHARS; NULL in rows from before
    sender_address TEXT,                 -- the address in the From header, for the totals per sender
    content_key  TEXT,                   -- same for a resend: sender, subject and text without case and spacing
    reviewed_by  TEXT,                   -- who released or dismissed a quarantined or needs_review record
    reviewed_at  TEXT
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
    payload_hash TEXT NOT NULL,          -- approval_hash (keyed) of what the approver is shown: action type,
                                         -- payload, message, amount, currency, reason, sender, subject and text
    status       TEXT NOT NULL,          -- pending, approved, rejected
    decided_by   TEXT,
    decided_at   TEXT,
    created_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,              -- database_id: made once; every approval hash is made for this database
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS provider_retries (
    message_hash TEXT PRIMARY KEY,       -- an email the provider gave no reply for; it has no row in records yet
    runs         INTEGER NOT NULL,       -- runs that count towards the cap (see pipeline.run)
    updated_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS briefs (
    message_hash TEXT PRIMARY KEY,
    brief_json   TEXT NOT NULL           -- what a person is shown about the email (see opsagent/brief.py)
);
"""


#: stored in PRAGMA user_version once the migration below has run. Raise it whenever the tables, dedup_key, _normal
#: or approval_hash change: every stored key and queue hash is then rebuilt, so old and new rows follow one rule.
SCHEMA_VERSION = 4
#: seconds to wait for another process that holds the write lock
BUSY_TIMEOUT_S = 5.0
#: environment variable naming the approval key file; without it the file is ~/.opsagent/approval.key
KEY_ENV = "OPSAGENT_APPROVAL_KEY_FILE"
MONEY_ACTIONS = ("schedule_payment", "issue_refund")
REVIEW_STATUSES = ("quarantined", "needs_review")
_TIME = "%Y-%m-%dT%H:%M:%SZ"


class ApprovalError(Exception):
    pass


class StoreError(Exception):
    """The database, the key file or a record is not in a state the request can work on. The message says why."""


class Connection(sqlite3.Connection):
    approval_key: bytes | None = None
    in_memory = False


def now() -> str:
    return datetime.now(timezone.utc).strftime(_TIME)


def payload_hash(payload: dict) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def key_path() -> Path:
    return Path(os.environ.get(KEY_ENV) or Path.home() / ".opsagent" / "approval.key")


def _private(path: Path, what: str) -> None:
    """Refuse a key file or its folder that someone else could have written, read or swapped for a link."""
    if not hasattr(os, "geteuid"):                  # no POSIX owner and mode to check
        return
    info = os.lstat(path)
    wanted = stat.S_ISDIR if what == "folder" else stat.S_ISREG
    if not wanted(info.st_mode):
        raise StoreError(f"the approval key {what} {path} is a link or not a plain {what}; not used")
    if info.st_uid != os.geteuid():
        raise StoreError(f"the approval key {what} {path} belongs to another user; not used")
    if info.st_mode & 0o077:
        raise StoreError(f"the approval key {what} {path} is open to other users (mode {info.st_mode & 0o777:o}); "
                         f"not used. It must be {'700' if what == 'folder' else '600'}")


def load_key() -> bytes:
    """The secret the approval hashes are keyed with: a file outside the database, made on first use.

    The folder is made with mode 0700 and the file with 0600. Before every use both are checked: not a link,
    owned by this user, no permission for group or others. Anything else is refused, so a key in a folder
    others can write (a shared temporary folder) is never trusted. Someone who can write the database but not
    read this file cannot make a queued row that will be approved. Losing the file means every pending approval
    is refused, which is the safe direction.
    """
    path = key_path()
    folder = path.parent
    try:
        if not os.path.lexists(folder):
            os.makedirs(folder, mode=0o700, exist_ok=True)
        _private(folder, "folder")
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "w", encoding="ascii") as fh:
                fh.write(secrets.token_hex(32) + "\n")
        _private(path, "file")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, encoding="ascii") as fh:
            text = fh.read(4096).strip()
    except (OSError, UnicodeError) as exc:
        raise StoreError(f"the approval key file {path} cannot be made or read ({exc}); set {KEY_ENV}") from exc
    if not re.fullmatch(r"(?:[0-9a-f]{2}){32,}", text):
        raise StoreError(f"{path} does not hold an approval key (64 hexadecimal characters)")
    return bytes.fromhex(text)


def _key(conn: sqlite3.Connection) -> bytes:
    """The key for this connection. An in-memory database (the eval, the tests) gets one that lives as long as it."""
    key = getattr(conn, "approval_key", None)
    if key is None:
        key = secrets.token_bytes(32) if getattr(conn, "in_memory", False) else load_key()
        try:
            conn.approval_key = key
        except AttributeError:                      # a plain sqlite3.Connection
            pass
    return key


def database_id(conn: sqlite3.Connection) -> str:
    """A random id made when the database is created. It goes into every approval hash, so a signature made for
    one database (a session of the demo page, say) says nothing in another one under the same key."""
    row = conn.execute("SELECT value FROM meta WHERE key = 'database_id'").fetchone()
    if row is None:
        conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('database_id', ?)", (secrets.token_hex(16),))
        row = conn.execute("SELECT value FROM meta WHERE key = 'database_id'").fetchone()
    return row[0]


def approval_hash(key: bytes, database: str, action_type: str, payload: dict, message_hash: str, amount, currency,
                  reason: str, sender: str, subject: str, body: str | None, purpose: str = "approve") -> str:
    """One keyed hash (HMAC-SHA256) over everything an approver is shown for a queued action.

    The decision counts for exactly this: a row whose action type, payload, amount, currency or reason, or whose
    email's sender, subject or text, no longer gives this hash is refused. It is keyed, so that it cannot be
    made again by someone who changed the row.
    """
    shown = [purpose, database, action_type, payload, message_hash, amount, currency, reason, sender, subject, body]
    raw = json.dumps(shown, sort_keys=True, ensure_ascii=False).encode("utf-8", "surrogatepass")
    return hmac.new(key, raw, hashlib.sha256).hexdigest()


def connect(path: str | Path) -> sqlite3.Connection:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), isolation_level=None, timeout=BUSY_TIMEOUT_S, factory=Connection)
    conn.in_memory = str(path) == ":memory:"
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        conn.close()
        raise StoreError(f"{path} was written by a newer version of opsagent (schema {version}; this code knows "
                         f"up to {SCHEMA_VERSION}). It was not opened or changed")
    conn.executescript(SCHEMA)
    if version < SCHEMA_VERSION:
        _migrate(conn)
    return conn


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row["name"] for row in conn.execute(f"PRAGMA table_info({table})")]


def _rebuild_first_queue(conn: sqlite3.Connection) -> None:
    """The first two commits of this repository had a queue with no message, action type, amount or currency.
    CREATE TABLE IF NOT EXISTS keeps such a table as it is, so it is rebuilt here with every row carried over."""
    conn.execute("ALTER TABLE approval_queue RENAME TO approval_queue_first")
    conn.execute(SCHEMA[SCHEMA.index("CREATE TABLE IF NOT EXISTS approval_queue"):SCHEMA.index("CREATE TABLE IF NOT EXISTS meta")])
    for row in conn.execute("SELECT o.*, a.message_hash, a.action_type, a.payload_json FROM approval_queue_first o"
                            " JOIN actions a ON a.id = o.action_id ORDER BY o.id").fetchall():
        payload = json.loads(row["payload_json"])
        amount = payload.get("amount")
        conn.execute("INSERT INTO approval_queue (id, action_id, message_hash, action_type, amount, currency, reason,"
                     " payload_hash, status, decided_by, decided_at, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                     (row["id"], row["action_id"], row["message_hash"], row["action_type"],
                      None if amount is None else str(amount), payload.get("currency"), row["reason"],
                      row["payload_hash"], row["status"], row["decided_by"], row["decided_at"], row["created_at"]))
    conn.execute("DROP TABLE approval_queue_first")


def _migrate(conn: sqlite3.Connection) -> None:
    """Create the tables, or bring a database of any earlier commit up to date:

    - the queue of the first two commits is rebuilt with the columns it lacks;
    - actions.dedup_key is added and (re)built for every stored payment and refund, so that a repeat of an
      invoice paid earlier is still recognised;
    - records gets the columns for the email text, the sender address, the content key and the reviewer. Old
      rows have no text; their sender address is filled in;
    - queue rows are left as they are. A row queued before approvals were keyed has no valid keyed hash and
      is refused until a person reads it and signs it again (resign). Nothing here signs a row: the schema
      version is stored in the database, and whoever can change a row can lower the version too.

    One transaction: after a crash the database is as it was. The version is read again under the write lock, so
    a second process that opens the same file at the same moment waits, then finds the work done.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version < SCHEMA_VERSION:
            if "message_hash" not in _columns(conn, "approval_queue"):
                _rebuild_first_queue(conn)
            if "dedup_key" not in _columns(conn, "actions"):
                conn.execute("ALTER TABLE actions ADD COLUMN dedup_key TEXT")
            have = _columns(conn, "records")
            for column in ("body", "sender_address", "content_key", "reviewed_by", "reviewed_at"):
                if column not in have:
                    conn.execute(f"ALTER TABLE records ADD COLUMN {column} TEXT")
            for row in conn.execute("SELECT id, action_type, payload_json FROM actions").fetchall():
                conn.execute("UPDATE actions SET dedup_key = ? WHERE id = ?",
                             (dedup_key(row["action_type"], json.loads(row["payload_json"])), row["id"]))
            for row in conn.execute("SELECT message_hash, sender FROM records WHERE sender_address IS NULL").fetchall():
                conn.execute("UPDATE records SET sender_address = ? WHERE message_hash = ?",
                             (sender_key(row["sender"]), row["message_hash"]))
            conn.execute("CREATE INDEX IF NOT EXISTS actions_dedup_key ON actions (dedup_key)")
            conn.execute("CREATE INDEX IF NOT EXISTS records_content_key ON records (content_key)")
            conn.execute("CREATE INDEX IF NOT EXISTS actions_money_executed ON actions (executed_at)"
                         " WHERE status = 'executed' AND action_type IN ('schedule_payment', 'issue_refund')")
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


def _resend_of(conn: sqlite3.Connection, record: dict, action: dict | None) -> str | None:
    """The message id of an earlier email with the same sender, subject and text that already made this lead or
    ticket, or None. Payments and refunds are not looked at here: a repeat of those is held, not dropped."""
    if action is None or action["type"] not in ("create_lead", "create_ticket") or not record.get("content_key"):
        return None
    earlier = conn.execute(
        "SELECT r.message_id FROM records r JOIN actions a ON a.message_hash = r.message_hash"
        " WHERE r.content_key = ? AND a.action_type = ? AND r.message_hash != ? ORDER BY a.id LIMIT 1",
        (record["content_key"], action["type"], record["message_hash"])).fetchone()
    return earlier["message_id"] if earlier else None


def _over_a_total(conn: sqlite3.Connection, kind: str, sender: str, amount, sender_limit: Decimal,
                  total_limit: Decimal) -> str | None:
    """Why this payment or refund would take what went out unattended in the last 24 hours past a limit, or None.

    Counted: payments and refunds that were executed without a person (no row in the queue), at face value.
    Read inside the write transaction, so two processes cannot both take the last of the allowance.
    """
    cutoff = (datetime.strptime(now(), _TIME) - timedelta(hours=24)).strftime(_TIME)
    amount_sql = "CAST(json_extract(a.payload_json, '$.amount') AS REAL)"
    row = conn.execute(
        f"SELECT COALESCE(SUM({amount_sql}), 0), COALESCE(SUM(CASE WHEN r.sender_address = ? THEN {amount_sql} END), 0)"
        " FROM actions a JOIN records r ON r.message_hash = a.message_hash"
        " WHERE a.status = 'executed' AND a.action_type IN ('schedule_payment', 'issue_refund') AND a.executed_at > ?"
        " AND NOT EXISTS (SELECT 1 FROM approval_queue q WHERE q.action_id = a.id)", (sender, cutoff)).fetchone()
    total, mine = (Decimal(str(round(value, 2))) for value in row)
    amount = Decimal(str(amount))
    if mine + amount > sender_limit:
        return (f"{kind} held: unattended payments and refunds from this sender would pass {sender_limit:.2f} "
                "in 24 hours")
    if total + amount > total_limit:
        return (f"{kind} held: unattended payments and refunds from all senders would pass {total_limit:.2f} "
                "in 24 hours")
    return None


def _write_action(conn: sqlite3.Connection, record: dict, action: dict, sender_limit: Decimal,
                  total_limit: Decimal) -> None:
    """The action row, and the queue row when it has to wait. Called inside the caller's write transaction."""
    reason, key = action["hold_reason"], dedup_key(action["type"], action["payload"])
    money = action["type"] in MONEY_ACTIONS
    kind = "payment" if action["type"] == "schedule_payment" else "refund"
    earlier = key and conn.execute(
        "SELECT r.message_id FROM actions a JOIN records r ON r.message_hash = a.message_hash"
        " WHERE a.dedup_key = ? ORDER BY a.id LIMIT 1", (key,)).fetchone()
    if earlier:
        same = "vendor and invoice number" if action["type"] == "schedule_payment" else "order"
        duplicate = f"possible duplicate, same {same} as {earlier['message_id']}"
        reason = f"{reason}; {duplicate}" if reason else f"{kind} held: {duplicate}"
    if money and reason is None:
        reason = _over_a_total(conn, kind, record["sender_address"], action["payload"]["amount"], sender_limit,
                               total_limit)
    held = reason is not None
    cur = conn.execute(
        "INSERT INTO actions (message_hash, action_type, payload_json, payload_hash, dedup_key, status,"
        " created_at, executed_at) VALUES (?,?,?,?,?,?,?,?)",
        (record["message_hash"], action["type"], json.dumps(action["payload"], sort_keys=True),
         payload_hash(action["payload"]), key, "pending_approval" if held else "executed", now(),
         None if held else now()),
    )
    if held:
        amount, currency = action["payload"].get("amount"), action["payload"].get("currency")
        conn.execute(
            "INSERT INTO approval_queue (action_id, message_hash, action_type, amount, currency, reason,"
            " payload_hash, status, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (cur.lastrowid, record["message_hash"], action["type"], amount, currency, reason,
             approval_hash(_key(conn), database_id(conn), action["type"], action["payload"], record["message_hash"], amount, currency,
                           reason, record["sender"], record["subject"], record["body"]),
             "pending", now()),
        )


def _write_brief(conn: sqlite3.Connection, record: dict) -> None:
    """Called inside the caller's write transaction. A released email gets a new brief."""
    if record.get("brief") is not None:
        conn.execute("INSERT OR REPLACE INTO briefs (message_hash, brief_json) VALUES (?,?)",
                     (record["message_hash"], json.dumps(record["brief"], sort_keys=True)))


def stored_brief(conn: sqlite3.Connection, message_hash: str) -> dict | None:
    """The brief of one email, or None for a record from before briefs were kept."""
    row = conn.execute("SELECT brief_json FROM briefs WHERE message_hash = ?", (message_hash,)).fetchone()
    return None if row is None else json.loads(row[0])


def save(conn: sqlite3.Connection, record: dict, action: dict | None, sender_limit: Decimal = SENDER_LIMIT_24H,
         total_limit: Decimal = TOTAL_LIMIT_24H) -> bool:
    """Write one email's record, action and approval request in one transaction. False if already stored.

    Three checks run here, inside the write transaction, so that two copies or two processes cannot both pass:

    - a payment for an invoice, or a refund for an order, that already has an action (executed, waiting or
      rejected) is held for a person whatever the pipeline decided;
    - a payment or refund that would take the unattended total of the last 24 hours past the limit for its
      sender, or for all senders, is held;
    - a lead or a ticket for an email with the same sender, subject and text as one that already made it is not
      made again: the record is stored with status duplicate and no action.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        status, notes = record["status"], list(record["notes"])
        resend = _resend_of(conn, record, action)
        if resend is not None:
            status, action = "duplicate", None
            notes.append(f"same sender, subject and text as {resend}: no second action")
        cur = conn.execute(
            "INSERT OR IGNORE INTO records (message_hash, message_id, received_at, sender, subject, category, status,"
            " route, confidence, fields_json, notes_json, provider, processed_at, body, sender_address, content_key)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (record["message_hash"], record["message_id"], record["received_at"], record["sender"], record["subject"],
             record["category"], status, record["route"], record["confidence"],
             json.dumps(record["fields"], sort_keys=True), json.dumps(notes), record["provider"], now(),
             record["body"], record["sender_address"], record["content_key"]),
        )
        if cur.rowcount == 0:
            conn.execute("ROLLBACK")
            return False
        conn.execute("DELETE FROM provider_retries WHERE message_hash = ?", (record["message_hash"],))
        _write_brief(conn, record)
        if action is not None:
            _write_action(conn, record, action, sender_limit, total_limit)
        conn.execute("COMMIT")
        return True
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def for_review(conn: sqlite3.Connection, status: str | None = None) -> list[sqlite3.Row]:
    """Records no action was taken for and that a person should look at: quarantined, or sent to review."""
    wanted = (status,) if status else REVIEW_STATUSES
    return conn.execute(
        f"SELECT * FROM records WHERE status IN ({','.join('?' * len(wanted))}) ORDER BY processed_at, rowid",
        wanted).fetchall()


def find(conn: sqlite3.Connection, ref: str) -> sqlite3.Row:
    """One record by the hash the review list shows (its first SHORT_HASH characters or more)."""
    ref = ref.strip().lower().lstrip("#")
    if len(ref) < SHORT_HASH or not re.fullmatch(r"[0-9a-f]+", ref):
        raise StoreError(f"give the hash from the review list, at least its first {SHORT_HASH} characters")
    rows = conn.execute("SELECT * FROM records WHERE substr(message_hash, 1, ?) = ?", (len(ref), ref)).fetchall()
    if len(rows) != 1:
        raise StoreError(f"no record with hash {ref}" if not rows else f"more than one record starts with {ref}")
    return rows[0]


def _reviewable(conn: sqlite3.Connection, message_hash: str, by: str, verb: str) -> sqlite3.Row:
    if not by.strip():
        raise StoreError("a review decision needs the name of the person who made it")
    row = conn.execute("SELECT * FROM records WHERE message_hash = ?", (message_hash,)).fetchone()
    if row is None or row["status"] not in REVIEW_STATUSES:
        raise StoreError(f"only quarantined and needs_review records can be {verb}"
                         + ("" if row is None else f"; {row['message_id']} is {row['status']}"))
    return row


def dismiss(conn: sqlite3.Connection, message_hash: str, by: str) -> None:
    """A person looked at a quarantined or needs_review record and nothing is to be done with it."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = _reviewable(conn, message_hash, by, "dismissed")
        notes = [*json.loads(row["notes_json"]), f"dismissed by {by.strip()}; was {row['status']}"]
        conn.execute("UPDATE records SET status = 'dismissed', notes_json = ?, reviewed_by = ?, reviewed_at = ?"
                     " WHERE message_hash = ?", (json.dumps(notes), by.strip(), now(), message_hash))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def release(conn: sqlite3.Connection, record: dict, action: dict | None, by: str,
            sender_limit: Decimal = SENDER_LIMIT_24H, total_limit: Decimal = TOTAL_LIMIT_24H) -> None:
    """Replace a quarantined or needs_review record by what the pipeline made of it once a person released it,
    with its action, in one transaction. The same checks as in save apply."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        _reviewable(conn, record["message_hash"], by, "released")
        status, notes = record["status"], list(record["notes"])
        resend = _resend_of(conn, record, action)
        if resend is not None:
            status, action = "duplicate", None
            notes.append(f"same sender, subject and text as {resend}: no second action")
        conn.execute(
            "UPDATE records SET category = ?, status = ?, route = ?, confidence = ?, fields_json = ?, notes_json = ?,"
            " provider = ?, reviewed_by = ?, reviewed_at = ? WHERE message_hash = ?",
            (record["category"], status, record["route"], record["confidence"],
             json.dumps(record["fields"], sort_keys=True), json.dumps(notes), record["provider"], by.strip(), now(),
             record["message_hash"]))
        _write_brief(conn, record)
        if action is not None:
            _write_action(conn, record, action, sender_limit, total_limit)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def stored_action(conn: sqlite3.Connection, message_hash: str) -> sqlite3.Row | None:
    """The action as it was written for one email, with the reason it waits. save can hold what the pipeline
    passed as free to execute (a duplicate), so this, not the pipeline's decision, is what happened."""
    return conn.execute(
        "SELECT a.action_type, a.status, q.reason FROM actions a LEFT JOIN approval_queue q ON q.action_id = a.id"
        " WHERE a.message_hash = ?", (message_hash,)).fetchone()


def stored_record(conn: sqlite3.Connection, message_hash: str) -> sqlite3.Row | None:
    """The record as it was written: save can store a resend as a duplicate where the pipeline said processed."""
    return conn.execute("SELECT status, notes_json FROM records WHERE message_hash = ?", (message_hash,)).fetchone()


def pending(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Queued actions waiting for a person. same_as lists other actions for the same invoice or order, with the
    status each has now, so an approver sees a duplicate from either side. shown_hash is what to pass to decide
    as expect: it ties the decision to the row as it was listed."""
    return conn.execute(
        "SELECT q.id, q.reason, q.created_at, q.payload_hash AS shown_hash, a.action_type, a.payload_json, r.sender, r.subject,"
        " r.message_id, r.body,"
        " (SELECT group_concat(r2.message_id || ' (' || a2.status || ')', ', ') FROM actions a2"
        "  JOIN records r2 ON r2.message_hash = a2.message_hash"
        "  WHERE a2.dedup_key = a.dedup_key AND a2.id != a.id) AS same_as"
        " FROM approval_queue q JOIN actions a ON a.id = q.action_id JOIN records r ON r.message_hash = a.message_hash"
        " WHERE q.status = 'pending' ORDER BY q.id"
    ).fetchall()


_QUEUED = ("SELECT q.id, q.status, q.payload_hash, q.reason, q.action_id, q.amount, q.currency,"
           " q.action_type AS queued_type, q.message_hash AS queued_message, a.payload_json, a.action_type,"
           " a.message_hash, a.status AS action_status, r.sender, r.subject, r.body FROM approval_queue q"
           " JOIN actions a ON a.id = q.action_id JOIN records r ON r.message_hash = a.message_hash")


def _content(conn: sqlite3.Connection, row: sqlite3.Row) -> tuple:
    return (_key(conn), database_id(conn), row["action_type"], json.loads(row["payload_json"]), row["message_hash"],
            row["amount"], row["currency"], row["reason"], row["sender"], row["subject"], row["body"])


def _verifies(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    return (hmac.compare_digest(approval_hash(*_content(conn, row)), str(row["payload_hash"]))
            and row["queued_type"] == row["action_type"] and row["queued_message"] == row["message_hash"])


def _as_it_is(conn: sqlite3.Connection, row: sqlite3.Row) -> str:
    """A digest of a row's content as it is now, for signing it again. Made from the content and the key, never
    from the stored hash, which whoever changed the row may have written. It is not an approval hash."""
    return approval_hash(*_content(conn, row), purpose=f"sign again {row['queued_type']} {row['queued_message']}")


def unverified(conn: sqlite3.Connection) -> dict[int, str]:
    """Pending queue rows that would be refused (queued by a version before the key, with another key, for
    another database, or changed since): id -> the digest of the row as it is now, to pass to resign."""
    return {row["id"]: _as_it_is(conn, row)
            for row in conn.execute(_QUEUED + " WHERE q.status = 'pending'").fetchall() if not _verifies(conn, row)}


def listing(conn: sqlite3.Connection) -> list[dict]:
    """The pending queue for a person to read: each row with `verified` and `hash`, all from one read.

    hash is what to pass back as expect: the approval hash of a row that verifies, and for one that does not the
    digest of its content as read here. Content and hash come from the same row of the same query, so what is
    printed is what was hashed.
    """
    rows = conn.execute(
        _QUEUED.replace(" FROM approval_queue q", ", r.message_id, q.created_at,"
                        " (SELECT group_concat(r2.message_id || ' (' || a2.status || ')', ', ') FROM actions a2"
                        "  JOIN records r2 ON r2.message_hash = a2.message_hash"
                        "  WHERE a2.dedup_key = a.dedup_key AND a2.id != a.id) AS same_as FROM approval_queue q", 1)
        + " WHERE q.status = 'pending' ORDER BY q.id").fetchall()
    out = []
    for row in rows:
        verified = _verifies(conn, row)
        out.append({**dict(row), "verified": verified,
                    "hash": row["payload_hash"] if verified else _as_it_is(conn, row)})
    return out


def resign(conn: sqlite3.Connection, queue_id: int, by: str, expect: str) -> None:
    """A person has read a pending row that does not verify, as it is now, and signs it with the key.

    This is the only way such a row becomes approvable, and only a person at the command line starts it. expect
    is the digest the list showed for the row: it is made from the row's content, and it is made again here,
    under the write lock, so what is signed is what was read. The reason records who signed. Nothing is
    returned: the approval is a separate step that starts with a fresh listing.
    """
    if not by.strip():
        raise ApprovalError("signing a row again needs the name of the person who read it")
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(_QUEUED + " WHERE q.id = ?", (queue_id,)).fetchone()
        if row is None:
            raise ApprovalError(f"no queued action with id {queue_id}")
        if row["status"] != "pending" or row["action_status"] != "pending_approval":
            raise ApprovalError(f"queued action {queue_id} was already decided ({row['status']})")
        if _verifies(conn, row):
            raise ApprovalError(f"queued action {queue_id} verifies as it is; nothing to sign again")
        expect = (expect or "").strip().lower().lstrip("#")
        if len(expect) < SHORT_HASH or not _as_it_is(conn, row).startswith(expect):
            raise ApprovalError(f"queued action {queue_id} is not, or no longer, what you were shown; "
                                "list the queue again")
        payload = json.loads(row["payload_json"])
        amount, currency = payload.get("amount"), payload.get("currency")
        amount = None if amount is None else str(amount)
        reason = (f"{row['reason']}; signed again by {by.strip()} on {now()[:10]}: it did not verify "
                  "(queued by an earlier version or with another key, or changed since)")
        signed = approval_hash(_key(conn), database_id(conn), row["action_type"], payload, row["message_hash"], amount,
                               currency, reason, row["sender"], row["subject"], row["body"])
        conn.execute("UPDATE approval_queue SET payload_hash = ?, reason = ?, amount = ?, currency = ?, action_type = ?,"
                     " message_hash = ? WHERE id = ?",
                     (signed, reason, amount, currency, row["action_type"], row["message_hash"], queue_id))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


#: shortest prefix of the hash that decide accepts as expect; the CLI lists this many characters
SHORT_HASH = 12


def decide(conn: sqlite3.Connection, queue_id: int, decision: str, by: str, expect: str | None = None) -> str:
    """Approve or reject one queued action. The decision counts only for what was queued and shown.

    expect is the shown_hash the approver saw (or its first SHORT_HASH characters or more). When given, a row that
    is not that one is refused: the id now points at something else than what the person looked at. The CLI
    asks for it with every approval and the page always passes it. `by` is recorded as given: nothing here checks
    who the person is.
    """
    if decision not in ("approve", "reject"):
        raise ApprovalError("decision must be approve or reject")
    if not by.strip():
        raise ApprovalError("a decision needs the name of the person who made it")
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(_QUEUED + " WHERE q.id = ?", (queue_id,)).fetchone()
        if row is None:
            raise ApprovalError(f"no queued action with id {queue_id}")
        if row["status"] != "pending" or row["action_status"] != "pending_approval":
            raise ApprovalError(f"queued action {queue_id} was already decided ({row['status']})")
        current = approval_hash(*_content(conn, row))
        if not _verifies(conn, row):
            raise ApprovalError(f"queued action {queue_id} changed after it was queued, or the approval key is not "
                                "the one it was queued with; not executed")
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
