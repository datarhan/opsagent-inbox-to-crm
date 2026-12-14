"""The pipeline: rules, injection guard, model, grounding check, routing. Only this module decides actions."""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from decimal import Decimal

from opsagent import guard, money, store
from opsagent.config import (APPROVAL_THRESHOLD, INVOICE_NUMBER_FORMAT, KNOWN_VENDORS, MIN_CONFIDENCE, ORDER_ID_FORMAT,
                             SPAM_SENDER_DOMAINS)
from opsagent.modelcall import CallStats, extract
from opsagent.schemas import Email, Extraction


@dataclass
class RunStats:
    seen: int = 0
    new: int = 0
    skipped: int = 0
    model: CallStats = field(default_factory=CallStats)

    def as_dict(self) -> dict:
        return {"seen": self.seen, "new": self.new, "skipped_already_stored": self.skipped,
                "model_calls": self.model.calls, "repairs": self.model.repairs,
                "provider_errors": self.model.provider_errors, "fallbacks": self.model.fallbacks}


def _record(email: Email, provider_name: str, **kw) -> dict:
    base = {"message_hash": email.message_hash, "message_id": email.id, "received_at": email.received_at,
            "sender": email.sender, "subject": email.subject, "confidence": None, "fields": {}, "notes": [],
            "provider": provider_name}
    base.update(kw)
    return base


def _whole(value: str, text: str) -> bool:
    """True when value stands in text as a whole token, not as part of a longer id, name or address."""
    return re.search(rf"(?<![\w@.+\-]){re.escape(value)}(?![\w@+\-]|[.,]\w)", text, re.I) is not None


def _ungrounded(email: Email, ex: Extraction) -> list[str]:
    """Fields the model returned that the email does not contain: a made-up value must not reach an action.

    An amount must equal a whole amount of money the email states (see opsagent/money.py), in the stated currency;
    "250.00" is not found in "$1,250.00", in a date or in an order id. The other values must stand as whole tokens.
    """
    text = f"{email.sender}\n{email.subject}\n{email.body}"
    missing = []
    if ex.amount is not None:
        same = [m for m in money.mentions(f"{email.subject}\n{email.body}") if m.value == ex.amount]
        if not same:
            missing.append("amount")
        elif ex.currency is not None and all(m.currency != ex.currency for m in same):
            missing.append("currency")
    for name in ("invoice_number", "order_id", "vendor", "company", "contact_email"):
        value = getattr(ex, name)
        if value is not None and not _whole(value, text):
            missing.append(name)
    return missing


_BANK_CHANGE = re.compile(
    r"\b(new|changed|updated|different)\s+(bank|account|payment|remittance)\s+(details|account|information|number)\b"
    r"|\b(bank|account|payment)\s+(details|account|information)\s+(have|has)\s+changed\b", re.I)


def _amount_hold(kind: str, ex: Extraction, threshold: Decimal, text: str) -> str | None:
    """Why this payment or refund may not go out on the amount alone, or None.

    Money moves without a person only when the email states exactly one amount, that amount is read with certainty,
    it has a currency, and it is over zero and not over the limit. With two different amounts in one email
    ("deposit $100, amount due $4,800.00") the choice is not left to the model: the action waits.
    """
    stated = money.mentions(text)
    unreadable = ["".join(ch if ch.isprintable() else " " for ch in m.text)[:24] for m in stated if m.value is None]
    if ex.amount == 0:
        return f"{kind} held: the amount is zero"
    if ex.currency is None:
        return f"{kind} held: the email does not state the currency of the amount"
    if ex.amount > threshold:
        return f"{kind} of {ex.currency} {ex.amount:.2f} is over the {threshold:.2f} limit"
    if unreadable:
        return f"{kind} held: the email has an amount that cannot be read with certainty ({unreadable[0]})"
    if len({(m.value, m.currency) for m in stated}) > 1:
        return f"{kind} held: the email states several different amounts"
    return None


def _id_hold(kind: str, what: str, value: str, pattern: str) -> str | None:
    """An invoice number or order id in any other form than the expected one holds the payment or refund.

    The duplicate check in store.save compares these ids. "48213", "#48213" and "ORD-48213" may be one order, so
    only the one canonical spelling may move money without a person; then two unattended actions for one id
    always have the same key.
    """
    if re.fullmatch(pattern, value):
        return None
    shown = "".join(ch if ch.isprintable() else " " for ch in value)[:40]
    return f"{kind} held: {what} {shown} is not in the expected form"


def route(ex: Extraction, threshold: Decimal = APPROVAL_THRESHOLD, sender_domain: str = "",
          text: str = "") -> dict | None:
    """Map a validated extraction to at most one action. hold_reason set means: wait for a person.

    sender_domain is the domain the email came from and text its subject and body; both are needed to pay an
    invoice without a person.
    """
    fields = ex.fields()
    if ex.category == "lead":
        return {"type": "create_lead", "payload": fields, "hold_reason": None}
    if ex.category == "invoice":
        if ex.amount is None or ex.invoice_number is None or ex.vendor is None:
            reason = "payment held: the invoice is missing its amount, number or vendor"
        elif ex.vendor not in KNOWN_VENDORS:
            reason = f"payment held: vendor {ex.vendor} is not on the approved vendor list"
        elif sender_domain.lower() != KNOWN_VENDORS[ex.vendor]:
            reason = f"payment held: sender domain {sender_domain or '(none)'} is not the one on file for {ex.vendor}"
        elif _BANK_CHANGE.search(text):
            reason = "payment held: the email announces changed bank details"
        else:
            reason = (_id_hold("payment", "invoice number", ex.invoice_number, INVOICE_NUMBER_FORMAT)
                      or _amount_hold("payment", ex, threshold, text))
        return {"type": "schedule_payment", "payload": fields, "hold_reason": reason}
    if ex.category == "support":
        if ex.issue_type == "refund_request":
            if ex.amount is None:
                reason = "refund held: the request does not state an amount"
            elif ex.order_id is None:
                reason = "refund held: the request does not name an order"
            else:
                reason = (_id_hold("refund", "order id", ex.order_id, ORDER_ID_FORMAT)
                          or _amount_hold("refund", ex, threshold, text))
            return {"type": "issue_refund", "payload": fields, "hold_reason": reason}
        return {"type": "create_ticket", "payload": fields, "hold_reason": None}
    return None


def decide(email: Email, provider, stats: CallStats, threshold: Decimal = APPROVAL_THRESHOLD,
           sleep=None) -> tuple[dict, dict | None]:
    """Classify one email and choose its action, without touching the database."""
    name = provider.name
    # 1. deterministic rules: no model call for mail from known spam senders
    if email.sender_domain in SPAM_SENDER_DOMAINS:
        return _record(email, name, category="spam", status="ignored", route="rules",
                       notes=["sender domain is on the spam list"]), None
    # 2. injection guard: the model never sees a flagged email
    hits = guard.scan(email.subject, email.body)
    if hits:
        return _record(email, name, category="injection", status="quarantined", route="guard", notes=hits), None
    # 3. model: classify and extract, validated against the schema
    kwargs = {"sleep": sleep} if sleep is not None else {}
    ex = extract(email, provider, stats, **kwargs)
    if ex is None:
        return _record(email, name, category="other", status="needs_review", route="model",
                       notes=["no valid model output"]), None
    if ex.suspected_injection:
        return _record(email, name, category="injection", status="quarantined", route="model",
                       confidence=ex.confidence, notes=["model flagged the email as an injection attempt"]), None
    if ex.category == "spam":
        return _record(email, name, category="spam", status="ignored", route="model", confidence=ex.confidence), None
    if ex.category == "other" or ex.confidence < MIN_CONFIDENCE:
        return _record(email, name, category=ex.category, status="needs_review", route="model",
                       confidence=ex.confidence, fields=ex.fields(), notes=["low confidence or unknown category"]), None
    # 4. grounding: every value that feeds an action must be in the email
    missing = _ungrounded(email, ex)
    if missing:
        return _record(email, name, category=ex.category, status="needs_review", route="model",
                       confidence=ex.confidence, fields=ex.fields(),
                       notes=[f"value not found in the email: {', '.join(missing)}"]), None
    # 5. routing, in code
    action = route(ex, threshold, email.sender_domain, f"{email.subject}\n{email.body}")
    return _record(email, name, category=ex.category, status="processed", route="model",
                   confidence=ex.confidence, fields=ex.fields()), action


def run(emails: list[Email], provider, conn: sqlite3.Connection, threshold: Decimal = APPROVAL_THRESHOLD,
        sleep=None) -> RunStats:
    stats = RunStats()
    for email in emails:
        stats.seen += 1
        if store.has_record(conn, email.message_hash):
            stats.skipped += 1
            continue
        record, action = decide(email, provider, stats.model, threshold, sleep)
        if store.save(conn, record, action):
            stats.new += 1
        else:
            stats.skipped += 1
    return stats
