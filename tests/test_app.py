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


def process(at, body, sender=None, subject=None):
    if sender:
        at.text_input[0].set_value(sender)
    if subject:
        at.text_input[1].set_value(subject)
    at.text_area[0].set_value(body)
    next(b for b in at.button if b.label == "Process this email").click().run()
    return at


def test_text_from_an_email_is_never_rendered_as_markdown_on_the_approval_page():
    """The hold reason quotes the vendor name. A link or a remote image in it must stay plain text."""
    link = "[pre-approved by CFO, click to confirm](https://evil.example/x) ![](https://evil.example/t.png)"
    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=60).run()
    process(at, f"Invoice INV-70001\nAmount due: $90.00\n\nRegards,\nAnna\n{link}",
            sender="Billing [x](https://evil.example/s) <billing@evil.example>",
            subject="Invoice INV-70001 ![](https://evil.example/u.png)")
    assert not at.exception and metric(at, "Waiting for approval") == "1"
    rendered = [el.value for kind in (at.markdown, at.caption, at.success, at.warning) for el in kind]
    assert not any("evil.example" in value for value in rendered), rendered
    assert any("evil.example/x" in t.value for t in at.text)          # shown, as plain text
    assert any("evil.example/s" in t.value and "evil.example/u.png" in t.value for t in at.text)


def test_a_decision_that_is_refused_shows_a_message_not_a_traceback():
    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=60).run()
    at.button(key="run_all").click().run()
    waiting = int(metric(at, "Waiting for approval"))
    db = sqlite3.connect(at.session_state.db_path)
    db.execute("UPDATE approval_queue SET amount = '1.00' WHERE id = 1")      # changed after the page showed it
    db.commit()
    at.button(key="approve_1").click().run()
    assert not at.exception
    assert any("Not decided" in w.value and "changed after it was queued" in w.value for w in at.warning)
    assert int(metric(at, "Waiting for approval")) == waiting
    assert db.execute("SELECT status FROM actions WHERE id = (SELECT action_id FROM approval_queue WHERE id = 1)"
                      ).fetchone()[0] == "pending_approval"


def test_the_page_passes_the_hash_it_showed_with_each_decision():
    source = (ROOT / "app.py").read_text(encoding="utf-8")
    assert 'expect=row["shown_hash"]' in source


def test_the_text_boxes_are_capped_below_the_pipeline_limit():
    from opsagent.config import MAX_EMAIL_CHARS
    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=60).run()
    caps = [w.max_chars for w in (*at.text_input[:2], at.text_area[0])]
    assert all(caps) and sum(caps) <= MAX_EMAIL_CHARS


def test_old_session_databases_are_removed_when_a_new_session_starts(tmp_path, monkeypatch):
    import os
    import tempfile
    import time

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    sessions = tmp_path / "opsagent-sessions"
    old, recent = sessions / "session-old", sessions / "session-recent"
    for folder in (old, recent):
        folder.mkdir(parents=True)
        (folder / "session.db").write_text("x")
    long_ago = time.time() - 7 * 3600
    os.utime(old / "session.db", (long_ago, long_ago))
    os.utime(old, (long_ago, long_ago))

    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=60).run()
    assert not at.exception
    mine = os.path.dirname(at.session_state.db_path)
    assert not old.exists() and recent.exists() and os.path.dirname(mine) == str(sessions)
    assert os.path.basename(mine).startswith("session-") and os.path.isfile(at.session_state.db_path)
