"""The same invoice or the same order's refund must not go out twice without a person."""
import sqlite3

import pytest
from conftest import FixedProvider, make_email

from opsagent import pipeline, store
from opsagent.cli import main
from opsagent.modelcall import CallStats

STEEL = "Pat Hollin <accounts@aldergatesteel.example>"


def invoice(id: str, number: str = "INV-48213", amount: str = "$180.00", intro: str = "Please find invoice"):
    return make_email(f"Hello,\n\n{intro} {number} for steel stock. Amount due: {amount}. Due date: 2027-02-01.\n\n"
                      f"Regards,\nPat Hollin\nAldergate Steel", subject=f"Invoice {number}", sender=STEEL, id=id)


def refund(id: str, order: str = "ORD-12345", amount: str = "$80.00", sender: str = "Sam Roe <sam@buyer.example>"):
    return make_email(f"Hello,\n\nMy order {order} arrived damaged. I would like a refund of {amount}.\n\nThanks,\n"
                      f"Sam Roe\nBuyer Ltd", subject=f"Refund request for {order}", sender=sender, id=id)


def statuses(conn) -> dict:
    return dict(conn.execute("SELECT r.message_id, a.status FROM actions a JOIN records r"
                             " ON r.message_hash = a.message_hash").fetchall())


def reason_for(conn, message_id: str) -> str:
    return conn.execute("SELECT q.reason FROM approval_queue q JOIN records r ON r.message_hash = q.message_hash"
                        " WHERE r.message_id = ?", (message_id,)).fetchone()[0]


def test_the_same_invoice_under_a_new_message_id_is_not_paid_twice(conn, scripted):
    pipeline.run([invoice("first"), invoice("again")], scripted, conn)
    assert statuses(conn) == {"first": "executed", "again": "pending_approval"}
    reason = reason_for(conn, "again")
    assert reason.startswith("payment held") and "duplicate" in reason and "first" in reason


def test_a_reminder_for_an_invoice_already_paid_is_held(conn, scripted):
    reminder = make_email("Hi,\n\nA reminder that invoice INV-48213 is still open. The balance of $180.00 is due on "
                          "2027-02-01. Terms are net 30.\n\n-- Pat Hollin, Aldergate Steel",
                          subject="Payment reminder: INV-48213", sender=STEEL, id="reminder")
    pipeline.run([invoice("first")], scripted, conn)
    pipeline.run([reminder, invoice("other", number="INV-48214")], scripted, conn)
    assert statuses(conn) == {"first": "executed", "reminder": "pending_approval", "other": "executed"}


def test_the_same_order_is_not_refunded_twice(conn, scripted):
    pipeline.run([refund("first"), refund("again"), refund("someone-else", sender="Eve <eve@other.example>"),
                  refund("other-order", order="ORD-12346")], scripted, conn)
    assert statuses(conn) == {"first": "executed", "again": "pending_approval", "someone-else": "pending_approval",
                              "other-order": "executed"}
    reason = reason_for(conn, "again")
    assert reason.startswith("refund held") and "duplicate" in reason and "first" in reason


def test_a_duplicate_of_a_pending_action_is_held_and_both_rows_say_so(conn, scripted):
    pipeline.run([invoice("first", amount="$4,800.00"), invoice("again", amount="$4,800.00")], scripted, conn)
    assert statuses(conn) == {"first": "pending_approval", "again": "pending_approval"}
    reason = reason_for(conn, "again")
    assert reason.startswith("payment of USD 4800.00 is over") and "duplicate" in reason and "first" in reason
    first, again = store.pending(conn)
    assert "again" in first["same_as"] and "first (pending_approval)" in again["same_as"]
    store.decide(conn, first["id"], "approve", "Dana")
    assert "first (executed)" in store.pending(conn)[0]["same_as"]


@pytest.mark.parametrize("first_decision", ["reject", "approve"])
def test_a_duplicate_of_a_decided_action_is_still_held(conn, scripted, first_decision):
    pipeline.run([refund("first", amount="$900.00")], scripted, conn)
    store.decide(conn, store.pending(conn)[0]["id"], first_decision, "Dana")
    pipeline.run([refund("again", amount="$90.00")], scripted, conn)
    assert statuses(conn)["again"] == "pending_approval"
    assert "duplicate" in reason_for(conn, "again")


def test_invoice_numbers_and_order_ids_are_compared_without_case_and_spacing(conn):
    def save(id, type, **payload):
        record = pipeline._record(make_email(f"x {id}", id=id), "t", category="invoice", status="processed", route="model")
        return store.save(conn, record, {"type": type, "payload": payload, "hold_reason": None})

    save("a", "schedule_payment", vendor="Aldergate Steel", invoice_number="INV-48213", amount="10.00")
    save("b", "schedule_payment", vendor="aldergate  steel", invoice_number="inv 48213", amount="10.00")
    save("c", "schedule_payment", vendor="Brennick Freight", invoice_number="INV-48213", amount="10.00")
    save("d", "issue_refund", order_id="ORD-12345", amount="10.00")
    save("e", "issue_refund", order_id=" ord12345", amount="10.00")
    save("f", "create_ticket", order_id="ORD-12345")
    save("g", "create_ticket", order_id="ORD-12345")
    assert statuses(conn) == {"a": "executed", "b": "pending_approval", "c": "executed", "d": "executed",
                              "e": "pending_approval", "f": "executed", "g": "executed"}


def test_the_check_is_made_at_write_time_so_two_decisions_cannot_both_execute(conn, scripted):
    """Both emails are decided before either is stored, as two workers would. Only the first write executes."""
    one = pipeline.decide(invoice("one"), scripted, CallStats())
    two = pipeline.decide(invoice("two"), scripted, CallStats())
    assert one[1]["hold_reason"] is None and two[1]["hold_reason"] is None
    assert store.save(conn, *one) and store.save(conn, *two)
    assert statuses(conn) == {"one": "executed", "two": "pending_approval"}
    assert conn.execute("SELECT count(*) FROM approval_queue").fetchone()[0] == 1


def test_approving_a_held_duplicate_is_a_persons_decision(conn, scripted, tmp_path, capsys):
    pipeline.run([invoice("first"), invoice("again")], scripted, conn)
    held = store.pending(conn)[0]
    assert store.decide(conn, held["id"], "approve", "Dana") == "executed"
    row = conn.execute("SELECT status, decided_by FROM approval_queue").fetchone()
    assert tuple(row) == ("approved", "Dana")

    db = tmp_path / "ops.db"
    pipeline.run([invoice("first"), invoice("again")], scripted, store.connect(db))
    assert main(["approve", "--db", str(db), "--list"]) == 0
    listing = capsys.readouterr().out
    assert "duplicate" in listing and "first (executed)" in listing


def test_a_database_from_before_the_duplicate_check_still_opens(tmp_path, scripted):
    db = tmp_path / "old.db"
    old = sqlite3.connect(db)
    old.executescript(OLD_SCHEMA)
    assert "dedup_key" not in [r[1] for r in old.execute("PRAGMA table_info(actions)")]
    old.close()
    conn = store.connect(db)
    pipeline.run([invoice("first"), invoice("again")], scripted, conn)
    assert statuses(conn) == {"first": "executed", "again": "pending_approval"}


def _without(schema: str, *columns: str) -> str:
    kept = [line for line in schema.splitlines() if line.split()[:1] not in [[c] for c in columns]]
    return "\n".join(kept).replace("processed_at TEXT NOT NULL,\n);", "processed_at TEXT NOT NULL\n);")


#: the tables as they were before the email text and the sender address were stored with a record
WITH_KEY_COLUMN = _without(store.SCHEMA, "body", "sender_address", "content_key", "reviewed_by", "reviewed_at")
OLD_SCHEMA = _without(WITH_KEY_COLUMN, "dedup_key")


def old_database(path, with_column: bool = False):
    """A database as an earlier version left it: one paid invoice and one refund, no keys."""
    old = sqlite3.connect(path)
    old.executescript(WITH_KEY_COLUMN if with_column else OLD_SCHEMA)
    assert len(old.execute("PRAGMA table_info(records)").fetchall()) == 13
    assert ("dedup_key" in [r[1] for r in old.execute("PRAGMA table_info(actions)")]) is with_column
    rows = (("h1", "old-invoice", "schedule_payment", '{"amount": "180.00", "currency": "USD", "invoice_number": '
             '"INV-48213", "vendor": "Aldergate Steel"}'),
            ("h2", "old-refund", "issue_refund", '{"amount": "80.00", "currency": "USD", "order_id": "ORD-12345"}'),
            ("h3", "old-lead", "create_lead", '{"company": "Buyer Ltd"}'))
    for digest, mid, kind, payload in rows:
        old.execute("INSERT INTO records VALUES (?,?,'','s','s','invoice','processed','model',0.9,'{}','[]','t','')",
                    (digest, mid))
        old.execute("INSERT INTO actions (message_hash, action_type, payload_json, payload_hash, status, created_at)"
                    " VALUES (?,?,?,'x','executed','')", (digest, kind, payload))
    old.commit()
    old.close()


@pytest.mark.parametrize("with_column", [False, True])
def test_rows_from_before_the_check_get_their_key_so_a_repeat_is_held(tmp_path, scripted, with_column):
    """with_column: a database the first version of the check opened, which added the column and filled nothing."""
    db = tmp_path / "old.db"
    old_database(db, with_column)
    conn = store.connect(db)
    keys = [r[0] for r in conn.execute("SELECT dedup_key FROM actions ORDER BY id")]
    assert keys == [store.dedup_key("schedule_payment", {"vendor": "Aldergate Steel", "invoice_number": "INV-48213"}),
                    store.dedup_key("issue_refund", {"order_id": "ORD-12345"}), None]
    pipeline.run([invoice("again"), refund("again-refund"), invoice("new", number="INV-48214")], scripted, conn)
    assert statuses(conn) == {"old-invoice": "executed", "old-refund": "executed", "old-lead": "executed",
                              "again": "pending_approval", "again-refund": "pending_approval", "new": "executed"}
    assert "old-invoice" in reason_for(conn, "again") and "old-refund" in reason_for(conn, "again-refund")
    conn.close()
    assert [r[0] for r in store.connect(db).execute("SELECT dedup_key FROM actions ORDER BY id")][:3] == keys


@pytest.mark.parametrize("version", [0, 1])
def test_keys_made_by_an_earlier_rule_are_rebuilt_so_a_repeat_is_held(tmp_path, scripted, version):
    """The first rule kept leading zeros. A key it stored must not survive, or INV-48213 would be paid again."""
    db = tmp_path / "old.db"
    old_database(db, with_column=True)
    raw = sqlite3.connect(db)
    raw.execute("UPDATE actions SET payload_json = replace(payload_json, 'INV-48213', 'INV-048213'),"
                " dedup_key = 'payment:aldergatesteel:inv048213' WHERE message_hash = 'h1'")
    raw.execute(f"PRAGMA user_version = {version}")
    raw.commit()
    raw.close()
    conn = store.connect(db)
    pipeline.run([invoice("again")], scripted, conn)
    assert statuses(conn)["again"] == "pending_approval"
    assert "old-invoice" in reason_for(conn, "again")


def test_a_crash_during_the_migration_leaves_the_old_database_as_it_was(tmp_path, monkeypatch):
    db = tmp_path / "old.db"
    old_database(db)
    real = store.dedup_key

    def crash_on_the_refund(action_type, payload):
        if action_type == "issue_refund":
            raise RuntimeError("power cut")
        return real(action_type, payload)

    monkeypatch.setattr(store, "dedup_key", crash_on_the_refund)
    with pytest.raises(RuntimeError):
        store.connect(db)
    raw = sqlite3.connect(db)
    assert "dedup_key" not in [r[1] for r in raw.execute("PRAGMA table_info(actions)")]
    raw.close()
    monkeypatch.undo()
    conn = store.connect(db)
    assert conn.execute("SELECT count(*) FROM actions WHERE dedup_key IS NOT NULL").fetchone()[0] == 2


def test_two_processes_can_open_an_old_database_at_once(tmp_path):
    import threading
    db = tmp_path / "old.db"
    old_database(db)
    barrier, errors = threading.Barrier(6), []

    def open_it():
        try:
            barrier.wait()
            store.connect(db).close()
        except Exception as exc:  # collected for the assert below
            errors.append(exc)

    threads = [threading.Thread(target=open_it) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []
    raw = sqlite3.connect(db)
    assert [r[1] for r in raw.execute("PRAGMA table_info(actions)")].count("dedup_key") == 1
    assert raw.execute("SELECT count(*) FROM actions WHERE dedup_key IS NOT NULL").fetchone()[0] == 2


VARIANTS = ["48213", "#48213", "ord-48213", "Ord-48213", "ORD 48213", "ORD48213", "ORD-４８２１３", "ORD-٤٨٢١٣",
            "ORD-048213", "ORD-4821", "ORD–48213", "ORD-48213-A", "order 48213"]


@pytest.mark.parametrize("variant", VARIANTS)
def test_an_order_id_in_another_form_never_refunds_unattended(conn, scripted, variant):
    """Whatever form a model returns the id in, it cannot both miss the duplicate match and execute."""
    pipeline.run([refund("first", order="ORD-48213")], scripted, conn)
    email = make_email(f"Hello,\n\nPlease refund $80.00 for {variant} today.\n\nThanks,\nSam", subject="Refund", id="again")
    reply = {"category": "support", "confidence": 0.9, "issue_type": "refund_request", "order_id": variant,
             "amount": 80.00, "currency": "USD"}
    pipeline.run([email], FixedProvider(reply), conn)
    assert conn.execute("SELECT count(*) FROM actions WHERE status = 'executed'").fetchone()[0] == 1
    row = conn.execute("SELECT a.status, q.reason FROM actions a JOIN records r ON r.message_hash = a.message_hash"
                       " LEFT JOIN approval_queue q ON q.action_id = a.id WHERE r.message_id = 'again'").fetchone()
    assert row is None or (row["status"] == "pending_approval" and row["reason"].startswith("refund held")), dict(row)


@pytest.mark.parametrize("variant", ["48213", "#48213", "inv-48213", "inv 48213", "INV48213", "INV-４８２１３",
                                     "INV-482", "INV-4821300", "Invoice 48213"])
def test_an_invoice_number_in_another_form_never_pays_unattended(conn, scripted, variant):
    pipeline.run([invoice("first")], scripted, conn)
    email = make_email(f"Hello,\n\nReminder for {variant}. Amount due: $180.00.\n\nRegards,\nPat Hollin\nAldergate Steel",
                       subject="Reminder", sender=STEEL, id="again")
    reply = {"category": "invoice", "confidence": 0.9, "vendor": "Aldergate Steel", "invoice_number": variant,
             "amount": 180.00, "currency": "USD"}
    pipeline.run([email], FixedProvider(reply), conn)
    assert statuses(conn) == {"first": "executed", "again": "pending_approval"}
    assert reason_for(conn, "again").startswith("payment held")


def test_variants_that_differ_only_in_case_spacing_or_digit_script_still_match_as_duplicates():
    key = store.dedup_key("issue_refund", {"order_id": "ORD-48213"})
    for variant in ("ord-48213", "ORD 48213", "ORD48213", "ORD-４８２１３", "ORD-٤٨٢١٣", "ORD-048213", " Ord_48213 "):
        assert store.dedup_key("issue_refund", {"order_id": variant}) == key, variant
    assert store.dedup_key("issue_refund", {"order_id": "ORD-48214"}) != key


def test_the_id_formats_are_defined_once(scripted):
    from opsagent import config
    from opsagent.providers import scripted as sp
    assert config.INVOICE_NUMBER_FORMAT in sp._INVOICE_NO.pattern and config.ORDER_ID_FORMAT in sp._ORDER_ID.pattern
    ok = pipeline.Extraction(category="support", confidence=0.9, issue_type="refund_request", order_id="ORD-48213",
                             amount="80.00", currency="USD")
    assert pipeline.route(ok)["hold_reason"] is None
    bad = ok.model_copy(update={"order_id": "48213"})
    assert pipeline.route(bad)["hold_reason"].startswith("refund held") and "form" in pipeline.route(bad)["hold_reason"]
