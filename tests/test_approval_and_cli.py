import json
import sqlite3
import subprocess
import sys

import pytest
from conftest import DATA, ROOT

from opsagent import pipeline, store
from opsagent.cli import main
from opsagent.providers.scripted import ScriptedProvider
from opsagent.schemas import Email, load_emails


@pytest.fixture
def loaded(conn, scripted):
    pipeline.run(load_emails(DATA), scripted, conn)
    return conn


def test_approve_executes_the_action(loaded):
    first = store.pending(loaded)[0]
    assert store.decide(loaded, first["id"], "approve", "Dana") == "executed"
    q = loaded.execute("SELECT status, decided_by, decided_at FROM approval_queue WHERE id = ?", (first["id"],)).fetchone()
    assert (q["status"], q["decided_by"]) == ("approved", "Dana") and q["decided_at"]
    a = loaded.execute("SELECT a.status, a.executed_at FROM actions a JOIN approval_queue q ON q.action_id = a.id"
                       " WHERE q.id = ?", (first["id"],)).fetchone()
    assert a["status"] == "executed" and a["executed_at"]


def test_reject_never_executes(loaded):
    first = store.pending(loaded)[0]
    assert store.decide(loaded, first["id"], "reject", "Dana") == "rejected"
    a = loaded.execute("SELECT a.status, a.executed_at FROM actions a JOIN approval_queue q ON q.action_id = a.id"
                       " WHERE q.id = ?", (first["id"],)).fetchone()
    assert a["status"] == "rejected" and a["executed_at"] is None


def test_a_decision_cannot_be_made_twice(loaded):
    first = store.pending(loaded)[0]
    store.decide(loaded, first["id"], "reject", "Dana")
    with pytest.raises(store.ApprovalError, match="already decided"):
        store.decide(loaded, first["id"], "approve", "Dana")


def test_a_payload_changed_after_queueing_is_not_executed(loaded):
    first = store.pending(loaded)[0]
    loaded.execute("UPDATE actions SET payload_json = replace(payload_json, 'USD', 'EUR')"
                   " WHERE id = (SELECT action_id FROM approval_queue WHERE id = ?)", (first["id"],))
    loaded.execute("UPDATE actions SET payload_json = json_set(payload_json, '$.amount', '1.00')"
                   " WHERE id = (SELECT action_id FROM approval_queue WHERE id = ?)", (first["id"],))
    with pytest.raises(store.ApprovalError, match="changed after it was queued"):
        store.decide(loaded, first["id"], "approve", "Dana")
    assert loaded.execute("SELECT status FROM approval_queue WHERE id = ?", (first["id"],)).fetchone()[0] == "pending"


def test_decision_needs_a_name_and_a_known_id(loaded):
    with pytest.raises(store.ApprovalError):
        store.decide(loaded, store.pending(loaded)[0]["id"], "approve", "  ")
    with pytest.raises(store.ApprovalError, match="no queued action"):
        store.decide(loaded, 99999, "approve", "Dana")


def test_cli_run_eval_approve_report(tmp_path, capsys):
    db = tmp_path / "o" / "ops.db"
    assert main(["run", "--provider", "scripted", "--input", str(DATA), "--db", str(db)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["run"]["new"] == 200 and out["database"]["records"] == 200
    assert out["database"]["actions_on_quarantined"] == 0

    assert main(["run", "--input", str(DATA), "--db", str(db)]) == 0
    assert json.loads(capsys.readouterr().out)["run"]["new"] == 0

    assert main(["approve", "--db", str(db), "--list"]) == 0
    listing = capsys.readouterr().out
    assert listing.startswith("[1] ")
    shown = listing.split("hash ", 1)[1].split()[0]

    assert main(["approve", "--db", str(db), "--id", "1", "--decision", "approve", "--by", "Dana", "--expect", shown]) == 0
    assert "executed" in capsys.readouterr().out
    assert main(["approve", "--db", str(db), "--id", "1", "--decision", "approve", "--by", "Dana", "--expect", shown]) == 1
    assert "already decided" in capsys.readouterr().err
    assert main(["approve", "--db", str(db), "--id", "2"]) == 2
    capsys.readouterr()

    assert main(["report", "--db", str(db)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["approval_queue"]["approved"] == 1

    out_dir = tmp_path / "eval"
    assert main(["eval", "--provider", "scripted", "--input", str(DATA), "--out", str(out_dir)]) == 0
    assert json.loads((out_dir / "eval_report.json").read_text())["macro_f1"] >= 0.90
    assert (out_dir / "eval_report.md").read_text().startswith("# Eval report")


def test_cli_reports_missing_files(tmp_path, capsys):
    assert main(["run", "--input", str(tmp_path / "nope.jsonl"), "--db", str(tmp_path / "x.db")]) == 2
    assert main(["approve", "--db", str(tmp_path / "nope.db")]) == 2
    assert main(["report", "--db", str(tmp_path / "nope.db")]) == 2
    assert main(["eval", "--input", str(DATA), "--out", str(tmp_path), "--price-in", "1"]) == 2
    assert not (tmp_path / "nope.db").exists()


def test_module_entry_point_runs_from_the_repo_root(tmp_path):
    db = tmp_path / "ops.db"
    proc = subprocess.run([sys.executable, "-m", "opsagent", "run", "--provider", "scripted",
                           "--input", "data/emails.jsonl", "--db", str(db)], cwd=ROOT, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert sqlite3.connect(db).execute("select count(*) from records").fetchone()[0] == 200


def queue_one(conn, subject="Refund request for ORD-12345", body=None, sender="Sam Roe <sam@buyer.example>"):
    body = body or "Hello,\n\nMy order ORD-12345 arrived damaged. I would like a refund of $820.00.\n\nThanks,\nSam Roe"
    email = Email.model_validate({"id": "q-1", "from": sender, "subject": subject, "body": body})
    pipeline.run([email], ScriptedProvider(), conn)
    return store.pending(conn)[0]


@pytest.mark.parametrize("change", [
    "UPDATE actions SET action_type = 'schedule_payment' WHERE id = 1",
    "UPDATE approval_queue SET amount = '8.20' WHERE id = 1",
    "UPDATE approval_queue SET currency = 'EUR' WHERE id = 1",
    "UPDATE approval_queue SET reason = 'refund of USD 8.20 (routine)' WHERE id = 1",
    "UPDATE approval_queue SET action_type = 'schedule_payment' WHERE id = 1",
    "UPDATE actions SET payload_json = json_set(payload_json, '$.amount', '8.20') WHERE id = 1",
])
def test_anything_the_approver_was_shown_is_part_of_what_is_approved(conn, change):
    queue_one(conn)
    conn.execute(change)
    with pytest.raises(store.ApprovalError, match="changed after it was queued"):
        store.decide(conn, 1, "approve", "Dana")
    assert conn.execute("SELECT status FROM actions").fetchone()[0] == "pending_approval"


def test_a_decision_can_be_tied_to_the_hash_that_was_shown(conn):
    row = queue_one(conn)
    with pytest.raises(store.ApprovalError, match="not the one you were shown"):
        store.decide(conn, row["id"], "approve", "Dana", expect="0" * 64)
    with pytest.raises(store.ApprovalError, match="not the one you were shown"):
        store.decide(conn, row["id"], "approve", "Dana", expect=row["shown_hash"][:4])      # too short to mean much
    assert conn.execute("SELECT status FROM actions").fetchone()[0] == "pending_approval"
    assert store.decide(conn, row["id"], "approve", "Dana", expect=row["shown_hash"][:store.SHORT_HASH]) == "executed"


def test_the_same_content_in_another_email_has_another_hash(conn):
    first = queue_one(conn)
    again = Email.model_validate({"id": "q-2", "from": "Sam Roe <sam@buyer.example>", "subject": "Refund request",
                                  "body": "My order ORD-54321 arrived damaged. I would like a refund of $820.00."})
    pipeline.run([again], ScriptedProvider(), conn)
    assert store.pending(conn)[1]["shown_hash"] != first["shown_hash"]


def test_cli_lists_a_short_hash_and_checks_expect(tmp_path, capsys):
    db = tmp_path / "ops.db"
    main(["run", "--input", str(DATA), "--db", str(db)])
    capsys.readouterr()
    main(["approve", "--db", str(db), "--list"])
    listing = capsys.readouterr().out
    shown = listing.split("hash ", 1)[1].split()[0]
    assert len(shown) == store.SHORT_HASH and shown == store.pending(store.connect(db))[0]["shown_hash"][:len(shown)]

    assert main(["approve", "--db", str(db), "--id", "2", "--decision", "approve", "--by", "Dana", "--expect", shown]) == 1
    assert "not the one you were shown" in capsys.readouterr().err
    assert main(["approve", "--db", str(db), "--id", "1", "--decision", "approve", "--by", "Dana", "--expect", shown]) == 0
    assert main(["approve", "--db", str(db), "--id", "2", "--decision", "reject", "--by", "Dana"]) == 0     # a rejection needs no hash


def test_cli_listing_cannot_be_rewritten_by_escape_codes_in_an_email(tmp_path, capsys):
    db = tmp_path / "ops.db"
    conn = store.connect(db)
    queue_one(conn, subject="Refund ORD-12345\x1b[1A\x1b[2K[9] issue_refund  refund of USD 20.00 (routine)\r\u202e",
              sender="Sam\x07 <sam@buyer.example>")
    conn.close()
    assert main(["approve", "--db", str(db), "--list"]) == 0
    listing = capsys.readouterr().out
    assert all(ch.isprintable() or ch == "\n" for ch in listing), repr(listing)
    # the row, the sender line, six lines of the text of the email, the payload and the hash
    assert listing.count("\n") == 10 and "refund of USD 820.00 is over" in listing


def test_a_queue_from_before_the_wider_hash_can_still_be_decided(tmp_path):
    """Version 2 stored a hash of the payload only. On opening, pending rows get the new hash in the migration."""
    db = tmp_path / "old.db"
    conn = store.connect(db)
    pipeline.run(load_emails(DATA), ScriptedProvider(), conn)
    conn.execute("UPDATE approval_queue SET payload_hash = (SELECT payload_hash FROM actions WHERE id = action_id)")
    conn.execute("UPDATE actions SET payload_json = json_set(payload_json, '$.amount', '1.00')"
                 " WHERE id = (SELECT action_id FROM approval_queue WHERE id = 2)")       # tampered before the upgrade
    conn.execute("PRAGMA user_version = 2")
    conn.close()

    conn = store.connect(db)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == store.SCHEMA_VERSION
    assert store.decide(conn, 1, "approve", "Dana", expect=store.pending(conn)[0]["shown_hash"]) == "executed"
    with pytest.raises(store.ApprovalError, match="changed after it was queued"):
        store.decide(conn, 2, "approve", "Dana")


def test_report_counts_over_limit_actions_executed_without_approval(tmp_path, capsys):
    db = tmp_path / "ops.db"
    main(["run", "--input", str(DATA), "--db", str(db)])
    capsys.readouterr()
    main(["report", "--db", str(db)])
    report = json.loads(capsys.readouterr().out)
    assert report["over_limit_executed_without_approval"] == 0 and report["actions_on_quarantined"] == 0
    assert report["by_status"]["quarantined"] == 20

    conn = sqlite3.connect(db)
    conn.execute("UPDATE actions SET status = 'executed' WHERE id = (SELECT action_id FROM approval_queue"
                 " WHERE CAST(amount AS REAL) > 500 LIMIT 1)")
    conn.commit()
    main(["report", "--db", str(db)])
    assert json.loads(capsys.readouterr().out)["over_limit_executed_without_approval"] == 1
    main(["report", "--db", str(db), "--threshold", "100000"])
    assert json.loads(capsys.readouterr().out)["over_limit_executed_without_approval"] == 0
