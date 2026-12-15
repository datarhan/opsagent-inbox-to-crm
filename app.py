"""Streamlit demo page: run the agent on the sample emails and work the approval queue.

Runs the scripted offline provider only, so it needs no API key and costs nothing to host.
Each visitor gets a private temporary database, not shared with other visitors. It is a file in the server's
temporary folder: removed when a later visitor arrives more than SESSION_HOURS after its last use, or when the
app restarts on a fresh container. A pasted email is processed on the server that runs this page and is sent to
no third party.

    streamlit run app.py
"""
from __future__ import annotations

import json
import shutil
import tempfile
import time
from pathlib import Path

import streamlit as st

from opsagent import evaluate as ev
from opsagent import pipeline, store
from opsagent.config import MAX_EMAIL_CHARS
from opsagent.providers.scripted import ScriptedProvider
from opsagent.schemas import Email, load_emails

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data" / "emails.jsonl"

#: every session database lives in its own folder under this one
SESSIONS = Path(tempfile.gettempdir()) / "opsagent-sessions"
#: a session folder not used for this long is removed when the next session starts
SESSION_HOURS = 6


def remove_old_sessions(root: Path = SESSIONS, hours: float = SESSION_HOURS) -> int:
    """Delete session folders whose database was last used more than `hours` ago. Returns how many."""
    removed, cutoff = 0, time.time() - hours * 3600
    for folder in root.glob("session-*"):
        try:
            newest = max((f.stat().st_mtime for f in folder.iterdir()), default=folder.stat().st_mtime)
            if newest < cutoff:
                shutil.rmtree(folder)
                removed += 1
        except OSError:
            continue    # another session removed it first, or it is in use
    return removed


st.set_page_config(page_title="OpsAgent demo", layout="wide")

if "db_path" not in st.session_state:
    SESSIONS.mkdir(parents=True, exist_ok=True)
    remove_old_sessions()
    st.session_state.db_path = str(Path(tempfile.mkdtemp(prefix="session-", dir=SESSIONS)) / "session.db")
    st.session_state.custom_n = 0
conn = store.connect(st.session_state.db_path)
Path(st.session_state.db_path).touch()   # in use: keeps this session out of remove_old_sessions

st.title("OpsAgent: inbox-to-CRM agent")
st.caption(
    "Demo on 200 synthetic emails for a made-up tools distributor. The model here is a scripted, rule-based "
    "stand-in, not an LLM, so the page calls no outside service. Your session has its own temporary database, not "
    f"shared with other visitors and removed after {SESSION_HOURS} hours without use or when the app restarts. An "
    "email you paste is processed on the server that runs this page and is sent to no third party."
)

summary = store.summary(conn)
cols = st.columns(5)
cols[0].metric("Emails processed", summary["records"])
cols[1].metric("Quarantined", summary["by_status"].get("quarantined", 0))
cols[2].metric("Waiting for approval", summary["approval_queue"].get("pending", 0))
cols[3].metric("Actions executed", sum(n for k, n in summary["actions"].items() if k.endswith(":executed")))
cols[4].metric("Needs review", summary["by_status"].get("needs_review", 0))

run_tab, queue_tab, records_tab, eval_tab = st.tabs(["Run the agent", "Approval queue", "Records", "Eval report"])

with run_tab:
    st.subheader("Run on the sample inbox")
    if st.button("Process the 200 sample emails", key="run_all", type="primary"):
        stats = pipeline.run(load_emails(DATA), ScriptedProvider(), conn)
        st.session_state.last_run = stats.as_dict()
        st.rerun()
    if "last_run" in st.session_state:
        r = st.session_state.last_run
        st.success(f"Last run: {r['new']} new, {r['skipped_already_stored']} already stored (skipped), "
                   f"{r['model_calls']} model calls.")
        st.caption("Press the button again: every email is skipped, because each is stored under a hash of its content.")

    st.subheader("Try your own email")
    with st.form("custom"):
        sender = st.text_input("From", "Sam Roe <sam@buyer.example>", max_chars=200)
        subject = st.text_input("Subject", "Refund request for ORD-12345", max_chars=300)
        body = st.text_area("Body", "Hello,\n\nMy order ORD-12345 arrived damaged. I would like a refund of $820.00.\n\n"
                                    "Thanks,\nSam Roe\nBuyer Ltd", height=160,
                            max_chars=MAX_EMAIL_CHARS - 500)
        submitted = st.form_submit_button("Process this email")
    if submitted:
        st.session_state.custom_n += 1
        email = Email.model_validate({"id": f"custom-{st.session_state.custom_n}", "from": sender,
                                      "subject": subject, "body": body})
        record, action = pipeline.decide(email, ScriptedProvider(), pipeline.CallStats())
        stored = store.save(conn, record, action)
        # read the action back: the write can hold what the pipeline passed, for example a repeated invoice
        written = store.stored_action(conn, record["message_hash"])
        st.session_state.last_custom = {
            "stored": stored, "category": record["category"], "status": record["status"],
            "decided_by": record["route"], "notes": record["notes"], "fields": record["fields"],
            "action": None if written is None else written["action_type"],
            "action_status": None if written is None else written["status"],
            "held_because": None if written is None else written["reason"],
        }
        st.rerun()
    if "last_custom" in st.session_state:
        st.json(st.session_state.last_custom)

with queue_tab:
    rows = store.pending(conn)
    st.subheader(f"{len(rows)} action(s) waiting for a person")
    st.caption("Payments and refunds stop here when they are over 500.00; come from a vendor not on the approved "
               "list, or from a sender domain that is not the one on file for the vendor; announce changed bank "
               "details; have an invoice number or order id that is not in the expected form; state no amount, a "
               "zero amount, no currency, or an amount that cannot be read with certainty (this includes any email "
               "with HTML markup); state several different amounts; name no order for a refund; or repeat an "
               "invoice or order that already has an action. Nothing in this list has been executed.")
    if "queue_notice" in st.session_state:
        st.warning(st.session_state.pop("queue_notice"))
    name = st.text_input("Your name (stored with each decision)", "Demo visitor", key="approver")
    for row in rows[:25]:
        with st.container(border=True):
            left, right = st.columns([4, 1])
            # the reason, the sender and the subject carry text from the email: shown as plain text, never as
            # markdown, so a link or a remote image in them is not rendered
            left.markdown(f"**{row['action_type']}**")
            left.text(row["reason"])
            left.text(f"From {row['sender']} · {row['subject']}")
            if row["same_as"]:
                left.text(f"Same invoice or order as: {row['same_as']}")
            left.code(json.dumps(json.loads(row["payload_json"]), indent=2), language="json")
            for label, decision in (("Approve", "approve"), ("Reject", "reject")):
                if right.button(label, key=f"{decision}_{row['id']}"):
                    try:
                        # the hash ties the click to the row as it is shown here
                        store.decide(conn, row["id"], decision, name or "Demo visitor", expect=row["shown_hash"])
                    except store.ApprovalError as exc:
                        st.session_state.queue_notice = f"Not decided: {exc}"
                    st.rerun()
    if len(rows) > 25:
        st.caption(f"Showing the first 25 of {len(rows)}.")
    decided = conn.execute(
        "SELECT q.id, q.status, q.decided_by, q.decided_at, a.action_type, a.status AS action_status"
        " FROM approval_queue q JOIN actions a ON a.id = q.action_id WHERE q.status != 'pending' ORDER BY q.decided_at DESC"
    ).fetchall()
    if decided:
        st.subheader("Decisions")
        st.dataframe([dict(r) for r in decided], hide_index=True, width="stretch")

with records_tab:
    status = st.selectbox("Status", ["all", "processed", "quarantined", "ignored", "needs_review"], key="status_filter")
    sql = "SELECT message_id, category, status, route, sender, subject, notes_json FROM records"
    params: tuple = ()
    if status != "all":
        sql += " WHERE status = ?"
        params = (status,)
    data = [dict(r) for r in conn.execute(sql + " ORDER BY message_id", params)]
    st.caption(f"{len(data)} record(s). route says what decided: rules, the injection guard, or the model.")
    st.dataframe(data, hide_index=True, width="stretch")

with eval_tab:
    st.caption("Scored against the gold labels in data/emails.jsonl with the scripted provider.")
    st.markdown(ev.to_markdown(ev.evaluate(DATA, ScriptedProvider())))

conn.close()
