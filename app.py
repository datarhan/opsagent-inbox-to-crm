"""Streamlit demo page: run the agent on the sample emails and work the approval queue.

Runs the scripted offline provider only, so it needs no API key and costs nothing to host.
Each visitor gets a private temporary database, not shared with other visitors. It is a file in the server's
temporary folder: removed when a later visitor arrives more than SESSION_HOURS after its last use, when more than
MAX_SESSIONS folders exist (the ones unused for longest go first), or when the app restarts on a fresh container. A pasted email is processed on the server that runs this page and is sent to
no third party.

    streamlit run app.py
"""
from __future__ import annotations

import json
import os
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
#: at most this many session folders are kept; a loop that opens sessions cannot fill the disk
MAX_SESSIONS = 200
#: emails one session may paste; with the 200 of the sample inbox that bounds the size of a session database
MAX_PASTED = 100

# The page signs its queue rows with a key of its own, in a folder of its own (made 0700 on first use), never
# with the command line's key: what a visitor can get signed here must mean nothing for an operator's database.
os.environ.setdefault(store.KEY_ENV, str(Path.home() / ".opsagent-page" / "approval.key"))


def remove_old_sessions(root: Path = SESSIONS, hours: float = SESSION_HOURS, keep: int = MAX_SESSIONS) -> int:
    """Delete session folders whose database was last used more than `hours` ago, then the ones unused for
    longest until at most `keep` are left. Returns how many were removed."""
    removed, cutoff, used = 0, time.time() - hours * 3600, []
    for folder in root.glob("session-*"):
        try:
            newest = max((f.stat().st_mtime for f in folder.iterdir()), default=folder.stat().st_mtime)
            if newest < cutoff:
                shutil.rmtree(folder)
                removed += 1
            else:
                used.append((newest, folder))
        except OSError:
            continue    # another session removed it first, or it is in use
    for _, folder in sorted(used)[:max(len(used) - keep, 0)]:
        shutil.rmtree(folder, ignore_errors=True)
        removed += 1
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
    if submitted and st.session_state.custom_n >= MAX_PASTED:
        st.warning(f"This session has processed {MAX_PASTED} pasted emails, which is its limit. Reload the page "
                   "for a fresh session.")
    elif submitted:
        st.session_state.custom_n += 1
        # the boxes cap the length in the browser; cut here too, for a client that does not
        email = Email.model_validate({"id": f"custom-{st.session_state.custom_n}", "from": sender[:200],
                                      "subject": subject[:300], "body": body[:MAX_EMAIL_CHARS - 500]})
        record, action = pipeline.decide(email, ScriptedProvider(), pipeline.CallStats())
        stored = store.save(conn, record, action)
        # read back what was written: the write can hold what the pipeline passed (a repeated invoice, a total
        # over the 24-hour limit) and stores a resend of a lead or ticket as a duplicate with no action
        written = store.stored_action(conn, record["message_hash"])
        as_stored = store.stored_record(conn, record["message_hash"])
        st.session_state.last_custom = {
            "stored": stored, "category": record["category"], "status": as_stored["status"],
            "decided_by": record["route"], "notes": json.loads(as_stored["notes_json"]), "fields": record["fields"],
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
               "with HTML markup, a second currency, a credit, a unit price or a range); state several different "
               "amounts; read as a credit note, a receipt or a statement; state bank details; name no order for a "
               "refund; repeat an invoice or order that already has an action; or would take what went out "
               "unattended in 24 hours past 1,500.00 for one sender or 10,000.00 in all. Nothing in this list has "
               "been executed. The name below is stored as typed: this demo does not check who you are.")
    if "queue_notice" in st.session_state:
        st.warning(st.session_state.pop("queue_notice"))
    name = st.text_input("Your name (stored with each decision)", "Demo visitor", key="approver", max_chars=80)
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
            with left.expander("The email"):
                st.text(row["body"] if row["body"] is not None else "(the text of this email was not stored)")
            left.code(json.dumps(json.loads(row["payload_json"]), indent=2), language="json")
            for label, decision in (("Approve", "approve"), ("Reject", "reject")):
                if right.button(label, key=f"{decision}_{row['id']}"):
                    try:
                        # the hash ties the click to the row as it is shown here
                        store.decide(conn, row["id"], decision, name[:80] or "Demo visitor", expect=row["shown_hash"])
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
    status = st.selectbox("Status", ["all", "processed", "quarantined", "ignored", "needs_review", "duplicate", "dismissed"], key="status_filter")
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
