"""Drives the Streamlit page headless: run the sample inbox, then approve and reject from the queue."""
import json
import sqlite3

import pytest
from conftest import ROOT

AppTest = pytest.importorskip("streamlit.testing.v1").AppTest


def metric(at, label):
    return next(m.value for m in at.metric if m.label == label)


def test_visitor_can_run_the_agent_and_decide_queued_actions():
    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=60).run()
    assert not at.exception
    assert metric(at, "Emails processed") == "0"

    at.button(key="run_all").click().run()
    assert not at.exception
    assert metric(at, "Emails processed") == "200"
    assert metric(at, "Quarantined") == "20"
    waiting = int(metric(at, "Waiting for approval"))
    assert waiting > 0

    at.button(key="run_all").click().run()
    assert metric(at, "Emails processed") == "200"
    assert any("0 new, 200 already stored" in s.value for s in at.success)

    at.button(key="approve_1").click().run()
    at.button(key="reject_2").click().run()
    assert not at.exception
    assert int(metric(at, "Waiting for approval")) == waiting - 2

    db = sqlite3.connect(at.session_state.db_path)
    decided = dict(db.execute("SELECT q.id, a.status FROM approval_queue q JOIN actions a ON a.id = q.action_id"
                              " WHERE q.id IN (1, 2)").fetchall())
    assert decided == {1: "executed", 2: "rejected"}
    assert db.execute("SELECT decided_by FROM approval_queue WHERE id = 1").fetchone()[0] == "Demo visitor"


def test_page_does_not_use_the_deprecated_width_argument():
    assert "use_container_width" not in (ROOT / "app.py").read_text(encoding="utf-8")
    assert "streamlit>=1.49" in (ROOT / "requirements.txt").read_text(encoding="utf-8")


def test_own_email_shows_what_was_stored_not_what_was_decided_before_the_write():
    """A repeat of a small refund is held as a duplicate inside the write. The page must say so."""
    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=60).run()
    at.text_area[0].set_value("Hello,\n\nMy order ORD-12345 arrived damaged. I would like a refund of $82.00.\n\n"
                              "Thanks,\nSam Roe\nBuyer Ltd")
    submit = next(b for b in at.button if b.label == "Process this email")
    submit.click().run()
    first = json.loads(at.json[0].value)
    assert (first["action"], first["action_status"], first["held_because"]) == ("issue_refund", "executed", None)

    next(b for b in at.button if b.label == "Process this email").click().run()
    assert not at.exception
    again = json.loads(at.json[0].value)
    assert again["action_status"] == "pending_approval"
    assert again["held_because"].startswith("refund held: possible duplicate")
    assert metric(at, "Waiting for approval") == "1"
