"""Typed records. Everything a provider returns is validated here before code acts on it."""
from __future__ import annotations

import hashlib
import inspect
import json
import re
import unicodedata
from datetime import date
from email.utils import getaddresses
from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

if "strict" not in inspect.signature(getaddresses).parameters:      # pragma: no cover
    raise RuntimeError("opsagent needs a Python whose email.utils.getaddresses takes strict=True "
                       "(a current patch release of 3.12 or later): the From header decides who gets paid")

_ADDR_SPEC = re.compile(r"[a-z0-9._%+\-]+@[a-z0-9](?:[a-z0-9\-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9\-]*[a-z0-9])?)+")

#: a float is checked in the form Python prints it, so 4800.5 and 100.0 pass and 1e+22 does not
_PLAIN_AMOUNT = re.compile(r"[0-9]{1,10}(?:\.[0-9]{1,2})?")

Category = Literal["lead", "invoice", "support", "spam", "other"]
IssueType = Literal["refund_request", "defect", "shipping", "account", "other"]
Urgency = Literal["low", "normal", "high"]

#: fields of Extraction written for the person who reads the email. No code decides anything on them
BRIEF_FIELDS = ("wants", "urgency", "missing", "draft_reply")
MAX_BRIEF_LINE, MAX_MISSING, MAX_DRAFT = 200, 5, 1500


def parse_address(raw: str) -> str:
    """The one address in a From header, lower case, or "" when the header is not exactly one plain address.

    Parsed strictly because the domain decides whether an invoice may be paid unattended: a header with two
    addresses, stray brackets or anything else unusual yields no address, and so no automatic payment.
    """
    if any(ch in raw for ch in "\r\n\x00"):
        return ""
    parsed = getaddresses([raw], strict=True)
    if len(parsed) != 1:
        return ""
    address = parsed[0][1].strip().lower()
    if not _ADDR_SPEC.fullmatch(address) or raw.count("@") != 1 or raw.count("<") != raw.count(">") or raw.count("<") > 1:
        return ""
    return address


def sender_key(raw: str) -> str:
    """Who an email is from, for counting: the address, or the whole header in lower case when it has no one address."""
    return parse_address(raw) or " ".join(raw.lower().split())


def _brief_line(text: str) -> str:
    return "".join(ch for ch in " ".join(text.split()) if ch.isprintable())[:MAX_BRIEF_LINE]


def _flat(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


class Email(BaseModel):
    """One inbound email. Gold labels in the dataset are never part of this model."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    id: str
    received_at: str = ""
    sender: str = Field(alias="from")
    subject: str
    body: str

    @property
    def message_hash(self) -> str:
        raw = json.dumps([self.id, self.sender, self.subject, self.body], ensure_ascii=False)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @field_validator("id", "received_at", "sender", "subject", "body")
    @classmethod
    def _storable(cls, v: str) -> str:
        try:
            v.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("text has a character that cannot be stored (a lone surrogate)") from None
        return v

    @property
    def content_key(self) -> str:
        """The same for a resend of this email: sender address, subject and text without case and spacing.

        The message id is left out on purpose. Mail servers deliver again under a new id and clients re-wrap
        white space; that must not make a second lead or ticket.
        """
        raw = json.dumps([sender_key(self.sender), _flat(self.subject), _flat(self.body)], ensure_ascii=False)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @property
    def sender_address(self) -> str:
        """See parse_address."""
        return parse_address(self.sender)

    @property
    def sender_domain(self) -> str:
        address = self.sender_address
        return address.rsplit("@", 1)[1] if address else ""


class Extraction(BaseModel):
    """What the model may say about an email. It names no action: routing is code."""

    model_config = ConfigDict(extra="forbid")

    category: Category
    confidence: float = Field(ge=0.0, le=1.0)
    suspected_injection: bool = False
    contact_email: str | None = None
    company: str | None = None
    interest: str | None = None
    vendor: str | None = None
    invoice_number: str | None = None
    amount: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    currency: Literal["USD", "EUR", "GBP"] | None = None
    due_date: date | None = None
    order_id: str | None = None
    issue_type: IssueType | None = None
    wants: str | None = None
    urgency: Urgency | None = None
    missing: list[str] | None = None
    draft_reply: str | None = None

    # The brief is cut to size, not refused: a long draft must not cost the email its extraction.
    @field_validator("wants")
    @classmethod
    def _short_wants(cls, v: str | None) -> str | None:
        return None if v is None else _brief_line(v) or None

    @field_validator("missing")
    @classmethod
    def _short_list(cls, v: list[str] | None) -> list[str] | None:
        return None if v is None else [line for line in map(_brief_line, v) if line][:MAX_MISSING]

    @field_validator("draft_reply")
    @classmethod
    def _plain_draft(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return "".join(ch for ch in v if ch.isprintable() or ch == "\n").strip()[:MAX_DRAFT] or None

    @field_validator("confidence", mode="before")
    @classmethod
    def _a_number(cls, v):
        if isinstance(v, bool):
            raise ValueError("confidence must be a number from 0 to 1")
        return v

    @field_validator("amount", mode="before")
    @classmethod
    def _plain_decimal(cls, v):
        """Digits with at most two decimals. "1e2", "NaN", true and "1,250.00" are refused, not interpreted."""
        if v is None:
            return None
        if isinstance(v, bool) or not isinstance(v, (int, float, str, Decimal)):
            raise ValueError("amount must be a plain decimal number")
        text = v.strip() if isinstance(v, str) else (repr(v) if isinstance(v, float) else str(v))
        if not _PLAIN_AMOUNT.fullmatch(text):
            raise ValueError("amount must be a plain decimal number, for example 1250.00")
        return Decimal(text)

    @field_validator("contact_email", "company", "interest", "vendor", "invoice_number", "order_id")
    @classmethod
    def _short_text(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if not v:
            return None
        if len(v) > 120 or not v.isprintable():
            raise ValueError("field must be one short line of printable characters")
        return v

    def fields(self) -> dict:
        data = self.model_dump(mode="json", exclude_none=True)
        for key in ("category", "confidence", "suspected_injection", *BRIEF_FIELDS):
            data.pop(key, None)
        return data


def load_inbox(path: str | Path) -> tuple[list[Email], list[tuple[int, str]]]:
    """The emails of a JSON Lines file, and the lines that are not one: (line number, what is wrong with it).

    A bad line is skipped, not fatal: a byte-order mark at the start is fine, and a line that is not UTF-8, not
    JSON, not an object or without one of id, from, subject and body is reported. No text of the line is repeated.
    """
    emails, bad = [], []
    with open(path, "rb") as fh:
        for number, raw in enumerate(fh, 1):
            try:
                line = raw.decode("utf-8-sig" if number == 1 else "utf-8")
            except UnicodeDecodeError:
                bad.append((number, "not UTF-8 text"))
                continue
            if not line.strip():
                continue
            try:
                emails.append(Email.model_validate_json(line))
            except ValidationError as exc:
                first = exc.errors(include_input=False, include_url=False)[0]
                where = ".".join(str(part) for part in first["loc"])
                bad.append((number, f"{where}: {first['msg']}" if where else first["msg"]))
    return emails, bad


def load_emails(path: str | Path) -> list[Email]:
    """The emails of a file; lines that are not an email are left out (load_inbox says which)."""
    return load_inbox(path)[0]


def load_gold(path: str | Path) -> dict[str, dict]:
    gold = {}
    with open(path, encoding="utf-8-sig") as fh:
        for line in fh:
            if line.strip():
                row = json.loads(line)
                gold[row["id"]] = row["gold"]
    return gold
