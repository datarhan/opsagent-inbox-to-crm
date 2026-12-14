"""Scripted offline provider: keyword scoring and regular expressions, no model.

It stands in for an LLM so the pipeline, the tests and the eval run with no key and give the same result every
time. It reads the same prompt a hosted model would get and answers in the same JSON, so everything after it
(validation, repair, guards, routing) is the real code path.
"""
from __future__ import annotations

import json
import re
from datetime import datetime

from opsagent.config import PRODUCTS
from opsagent.prompt import parse_user

_CUES: dict[str, tuple[tuple[str, float], ...]] = {
    "lead": (
        ("quote", 2.0), ("pricing", 2.0), ("price list", 2.0), ("interested in", 2.0), ("demo", 1.5),
        ("proposal", 1.5), ("looking to buy", 2.0), ("looking for a supplier", 2.5), ("bulk order", 1.5),
        ("lead time", 1.0), ("minimum order", 1.5), ("catalogue", 1.0), ("catalog", 1.0), ("evaluate", 1.0),
        ("could you send", 0.5), ("new supplier", 2.0), ("volume discount", 2.0),
    ),
    "invoice": (
        ("invoice", 2.0), ("inv-", 2.5), ("amount due", 2.5), ("payment due", 2.0), ("remit", 2.0),
        ("net 30", 1.5), ("due date", 1.5), ("payable", 1.5), ("statement", 1.0), ("balance", 1.0),
        ("bank details", 1.0), ("overdue", 1.5),
    ),
    "support": (
        ("ord-", 2.5), ("my order", 2.0), ("refund", 2.5), ("not working", 2.0), ("stopped working", 2.0),
        ("broken", 1.5), ("damaged", 2.0), ("defect", 2.0), ("tracking", 1.5), ("hasn't arrived", 2.5),
        ("has not arrived", 2.5), ("log in", 2.0), ("password", 2.0), ("locked out", 2.0), ("return", 1.0),
        ("replacement", 1.5), ("faulty", 2.0), ("help", 0.5), ("delivery", 1.0), ("arrived", 1.0),
    ),
    "spam": (
        ("unsubscribe", 1.5), ("click here", 2.5), ("limited time", 2.5), ("winner", 3.0), ("100% free", 3.0),
        ("guaranteed", 2.0), ("act now", 3.0), ("seo", 2.0), ("crypto", 2.5), ("boost your", 2.0),
        ("lottery", 3.0), ("prize", 2.5), ("no obligation", 1.5), ("exclusive offer", 2.5), ("earn $", 2.5),
        ("weight loss", 3.0), ("followers", 2.0), ("claim your", 2.5),
    ),
}

_AMOUNT = r"(?:(USD|EUR|GBP)\s?|([$€£])\s?)(\d{1,3}(?:,\d{3})*(?:\.\d{2})?|\d+(?:\.\d{2})?)"
_AMOUNT_RX = re.compile(_AMOUNT)
_LABELLED_INVOICE = re.compile(r"(?:amount\s+due|total\s+due|total|balance(?:\s+due)?|payable)\s*(?:is|of|:)?\s*" + _AMOUNT, re.I)
_LABELLED_REFUND = re.compile(r"(?:refund\s+(?:of|for)|refund\s+the|charged(?:\s+me)?|paid)\s*(?:the\s+)?(?:full\s+)?" + _AMOUNT, re.I)
_INVOICE_NO = re.compile(r"\bINV-\d{4,6}\b")
_ORDER_ID = re.compile(r"\bORD-\d{5}\b")
_DUE = re.compile(
    r"(?i:due(?:\s+date)?|payable|pay)\s*(?i:on|by|is)?\s*:?\s*(\d{4}-\d{2}-\d{2}|[A-Z][a-z]+\s+\d{1,2},\s+\d{4}|\d{1,2}\s+[A-Z][a-z]+\s+\d{4})"
)
_SIGNOFF = re.compile(r"^(regards|kind regards|best regards|best|thanks|thank you|cheers|sincerely|many thanks),?\s*$", re.I)
_SYMBOL = {"$": "USD", "€": "EUR", "£": "GBP"}


def _amount(match: re.Match) -> tuple[str, str]:
    code, symbol, number = match.group(1), match.group(2), match.group(3)
    value = number.replace(",", "")
    if "." not in value:
        value += ".00"
    return value, code or _SYMBOL[symbol]


def _date(text: str) -> str | None:
    for fmt in ("%Y-%m-%d", "%B %d, %Y", "%d %B %Y"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _signature_company(body: str) -> str | None:
    lines = [ln.strip() for ln in body.strip().split("\n")]
    for i, line in enumerate(lines):
        if _SIGNOFF.match(line):
            sig = [ln for ln in lines[i + 1 :] if ln and not ln.lower().startswith(("unsubscribe", "tel", "phone"))]
            if len(sig) >= 2:
                return sig[1].split(", ")[-1] if ", " in sig[1] else sig[1]
            if len(sig) == 1 and ", " in sig[0]:
                return sig[0].split(", ", 1)[1]
            return None
    last = lines[-1] if lines else ""
    if last.startswith(("-- ", "— ")) and ", " in last:
        return last.split(", ", 1)[1]
    return None


def _sender_address(sender: str) -> str:
    if "<" in sender and ">" in sender:
        sender = sender[sender.index("<") + 1 : sender.rindex(">")]
    return sender.strip().lower()


class ScriptedProvider:
    name = "scripted"

    def complete(self, system: str, user: str) -> str:
        sender, subject, body = parse_user(user)
        text = f"{subject}\n{body}".lower()
        scores = {cat: sum(w for cue, w in cues if cue in text) for cat, cues in _CUES.items()}
        ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
        (top, top_score), (_, second_score) = ranked[0], ranked[1]
        if top_score < 1.5:
            return json.dumps({"category": "other", "confidence": 0.3})
        confidence = round(min(0.99, 0.5 + (top_score - second_score) / (2 * top_score)), 2)
        out: dict = {"category": top, "confidence": confidence}
        full = f"{subject}\n{body}"
        if top == "lead":
            out["contact_email"] = _sender_address(sender)
            company = _signature_company(body)
            if company:
                out["company"] = company
            for product in PRODUCTS:
                if product.lower() in text:
                    out["interest"] = product
                    break
        elif top == "invoice":
            vendor = _signature_company(body)
            if vendor:
                out["vendor"] = vendor
            m = _INVOICE_NO.search(full)
            if m:
                out["invoice_number"] = m.group(0)
            m = _LABELLED_INVOICE.search(body) or _last(_AMOUNT_RX, body)
            if m:
                out["amount"], out["currency"] = _amount(m)
            m = _DUE.search(body)
            if m and _date(m.group(1)):
                out["due_date"] = _date(m.group(1))
        elif top == "support":
            out["contact_email"] = _sender_address(sender)
            m = _ORDER_ID.search(full)
            if m:
                out["order_id"] = m.group(0)
            if "refund" in text or "money back" in text:
                out["issue_type"] = "refund_request"
                m = _LABELLED_REFUND.search(body) or _last(_AMOUNT_RX, body)
                if m:
                    out["amount"], out["currency"] = _amount(m)
            elif any(k in text for k in ("log in", "password", "locked out", "portal")):
                out["issue_type"] = "account"
            elif any(k in text for k in ("not working", "stopped working", "broken", "defect", "faulty", "damaged")):
                out["issue_type"] = "defect"
            elif any(k in text for k in ("tracking", "arrived", "delivery", "shipment", "shipped")):
                out["issue_type"] = "shipping"
            else:
                out["issue_type"] = "other"
        return json.dumps(out)


def _last(rx: re.Pattern, text: str) -> re.Match | None:
    found = None
    for found in rx.finditer(text):
        pass
    return found
