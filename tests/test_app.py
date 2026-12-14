"""Drives the Streamlit page headless: run the sample inbox, then approve and reject from the queue."""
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
