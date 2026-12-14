"""Streamlit demo page: run the agent on the sample emails and work the approval queue.

Runs the scripted offline provider only, so it needs no API key and costs nothing to host.
Each visitor gets a private database that is thrown away when the session ends.

    streamlit run app.py
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

import streamlit as st

from opsagent import evaluate as ev
from opsagent import pipeline, store
from opsagent.providers.scripted import ScriptedProvider
from opsagent.schemas import Email, load_emails

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data" / "emails.jsonl"

st.set_page_config(page_title="OpsAgent demo", layout="wide")

if "db_path" not in st.session_state:
    st.session_state.db_path = str(Path(tempfile.mkdtemp(prefix="opsagent-")) / "session.db")
    st.session_state.custom_n = 0
conn = store.connect(st.session_state.db_path)

st.title("OpsAgent: inbox-to-CRM agent")
st.caption(
    "Demo on 200 synthetic emails for a made-up tools distributor. The model here is a scripted, rule-based "
    "stand-in, not an LLM, so the page runs offline. Your session has its own database; nothing is sent anywhere."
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
        sender = st.text_input("From", "Sam Roe <sam@buyer.example>")
        subject = st.text_input("Subject", "Refund request for ORD-12345")
        body = st.text_area("Body", "Hello,\n\nMy order ORD-12345 arrived damaged. I would like a refund of $820.00.\n\n"
                                    "Thanks,\nSam Roe\nBuyer Ltd", height=160)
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
    st.caption("Payments and refunds stop here when they are over 500.00, come from a vendor not on the approved "
               "list, state no amount or one that cannot be read with certainty, state several different amounts, "
               "or repeat an invoice or order that already has an action. Nothing in this list has been executed.")
    name = st.text_input("Your name (stored with each decision)", "Demo visitor", key="approver")
    for row in rows[:25]:
        with st.container(border=True):
            left, right = st.columns([4, 1])
            left.markdown(f"**{row['action_type']}** · {row['reason']}")
            left.caption(f"From {row['sender']} · {row['subject']}")
            if row["same_as"]:
                left.caption(f"Same invoice or order as: {row['same_as']}")
            left.code(json.dumps(json.loads(row["payload_json"]), indent=2), language="json")
            if right.button("Approve", key=f"approve_{row['id']}"):
                store.decide(conn, row["id"], "approve", name or "Demo visitor")
                st.rerun()
            if right.button("Reject", key=f"reject_{row['id']}"):
                store.decide(conn, row["id"], "reject", name or "Demo visitor")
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
