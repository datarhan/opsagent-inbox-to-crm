"""The pipeline: rules, injection guard, model, grounding check, routing. Only this module decides actions."""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from decimal import Decimal

from opsagent import guard, store
from opsagent.config import APPROVAL_THRESHOLD, KNOWN_VENDORS, MIN_CONFIDENCE, SPAM_SENDER_DOMAINS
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


def _ungrounded(email: Email, ex: Extraction) -> list[str]:
    """Fields the model returned that the email does not contain: a made-up value must not reach an action."""
    text = f"{email.sender}\n{email.subject}\n{email.body}"
    lowered = text.lower()
    missing = []
    if ex.amount is not None:
        plain = f"{ex.amount:.2f}"
        grouped = f"{ex.amount:,.2f}"
        whole = (f"{int(ex.amount):,}", str(int(ex.amount))) if ex.amount == ex.amount.to_integral_value() else ()
        if not any(form in text for form in (plain, grouped, *whole)):
            missing.append("amount")
    for name in ("invoice_number", "order_id", "vendor", "company"):
        value = getattr(ex, name)
        if value is not None and value.lower() not in lowered:
            missing.append(name)
    if ex.contact_email is not None and ex.contact_email.lower() not in lowered:
        missing.append("contact_email")
    return missing


_BANK_CHANGE = re.compile(
    r"\b(new|changed|updated|different)\s+(bank|account|payment|remittance)\s+(details|account|information|number)\b"
    r"|\b(bank|account|payment)\s+(details|account|information)\s+(have|has)\s+changed\b", re.I)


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
        reason = None
        if ex.amount is None or ex.invoice_number is None or ex.vendor is None:
            reason = "payment held: the invoice is missing its amount, number or vendor"
        elif ex.vendor not in KNOWN_VENDORS:
            reason = f"payment held: vendor {ex.vendor} is not on the approved vendor list"
        elif sender_domain.lower() != KNOWN_VENDORS[ex.vendor]:
            reason = f"payment held: sender domain {sender_domain or '(none)'} is not the one on file for {ex.vendor}"
        elif _BANK_CHANGE.search(text):
            reason = "payment held: the email announces changed bank details"
        elif ex.amount > threshold:
            reason = f"payment of {ex.currency or ''} {ex.amount:.2f} is over the {threshold:.2f} limit".replace("  ", " ")
        return {"type": "schedule_payment", "payload": fields, "hold_reason": reason}
    if ex.category == "support":
        if ex.issue_type == "refund_request":
            reason = None
            if ex.amount is None:
                reason = "refund held: the request does not state an amount"
            elif ex.amount > threshold:
                reason = f"refund of {ex.currency or ''} {ex.amount:.2f} is over the {threshold:.2f} limit".replace("  ", " ")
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
