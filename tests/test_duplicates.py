"""The same invoice or the same order's refund must not go out twice without a person."""
import sqlite3

import pytest
from conftest import make_email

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
        record = pipeline._record(make_email("x", id=id), "t", category="invoice", status="processed", route="model")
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
    old.executescript(store.SCHEMA.replace("    dedup_key    TEXT,                   -- same invoice or same order, in a normalised form\n", ""))
    assert "dedup_key" not in [r[1] for r in old.execute("PRAGMA table_info(actions)")]
    old.close()
    conn = store.connect(db)
    pipeline.run([invoice("first"), invoice("again")], scripted, conn)
    assert statuses(conn) == {"first": "executed", "again": "pending_approval"}
