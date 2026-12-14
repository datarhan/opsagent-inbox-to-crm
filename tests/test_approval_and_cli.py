import json
import sqlite3
import subprocess
import sys

import pytest
from conftest import DATA, ROOT

from opsagent import pipeline, store
from opsagent.cli import main
from opsagent.schemas import load_emails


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

    assert main(["approve", "--db", str(db), "--id", "1", "--decision", "approve", "--by", "Dana"]) == 0
    assert "executed" in capsys.readouterr().out
    assert main(["approve", "--db", str(db), "--id", "1", "--decision", "approve", "--by", "Dana"]) == 1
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
