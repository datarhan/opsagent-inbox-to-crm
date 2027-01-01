"""The brief a person reads next to an email: who it is from, what they want, the task, what is missing, a draft.

Who and task always come from code. The rest is the model's when it gave it, and a template otherwise. Nothing is
decided on a brief, and its draft is never sent: there is no code that sends mail.
"""
from __future__ import annotations

from opsagent.schemas import BRIEF_FIELDS, Email, Extraction

_TASKS = {
    "create_lead": "Add a lead",
    "create_ticket": "Open a support ticket",
    "schedule_payment": "Pay a supplier invoice",
    "issue_refund": "Refund an order",
}
_NO_ACTION = {
    "ignored": "None",
    "quarantined": "Check by hand: flagged as an injection attempt",
}
_WANTS = {
    "lead": "Prices or product information",
    "invoice": "Payment of an invoice",
    "support": "Help with an order or an account",
    "spam": "Nothing for us: spam",
    "injection": "Not summarised: flagged as an injection attempt",
}
_DRAFTS = {
    "create_lead": "Thank you for your enquiry. A colleague will reply with the details.",
    "create_ticket": "Thank you for telling us. We have opened a ticket and a colleague will look into it.",
    "schedule_payment": "Thank you, we have received your email about this invoice and will check it.",
    "issue_refund": "Thank you, we have received your refund request and will check the order.",
}
#: what has to be known for an action: key in the payload, and its name for a person
_NEEDED = {
    "create_lead": (("interest", "the product"),),
    "schedule_payment": (("vendor", "the vendor"), ("invoice_number", "the invoice number"), ("amount", "the amount"),
                         ("currency", "the currency")),
    "issue_refund": (("order_id", "the order id"), ("amount", "the amount"), ("currency", "the currency")),
}


def _task(record: dict, action: dict | None) -> str:
    """What is to be done, not whether it was: the action and the approval queue say that."""
    if action is None:
        return _NO_ACTION.get(record["status"], "Read it and decide by hand")
    payload = action["payload"]
    details = [payload.get(key) for key in ("company", "interest", "vendor", "invoice_number", "order_id")]
    if payload.get("amount") is not None:
        details.append(f"{payload.get('currency') or ''} {payload['amount']}".strip())
    shown = ", ".join(str(value) for value in details if value)
    return _TASKS[action["type"]] + (f": {shown}" if shown else "")


def build(email: Email, record: dict, action: dict | None, ex: Extraction | None) -> dict:
    """The brief of one email. The model's words about ignored or quarantined mail are not used."""
    closed = record["status"] in _NO_ACTION
    said = {} if ex is None or closed else {name: getattr(ex, name) for name in BRIEF_FIELDS}
    said = {name: value for name, value in said.items() if value is not None}
    kind = action["type"] if action else ""
    wants = "A refund" if kind == "issue_refund" else _WANTS.get(record["category"], "Not clear")
    missing = [name for key, name in _NEEDED.get(kind, ()) if action["payload"].get(key) is None]
    draft = "" if closed else _DRAFTS.get(kind, "Thank you for your email. A colleague will read it and reply.")
    if draft and missing:
        draft += f" Please also send us: {', '.join(missing)}."
    return {"from": " ".join(email.sender.split())[:200], "task": _task(record, action),
            "wants": wants, "urgency": "normal", "missing": missing, "draft_reply": draft,
            **said, "written_by": "model" if said else "template"}
