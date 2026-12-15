"""Typed records. Everything a provider returns is validated here before code acts on it."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from email.utils import getaddresses
from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

_ADDR_SPEC = re.compile(r"[a-z0-9._%+\-]+@[a-z0-9](?:[a-z0-9\-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9\-]*[a-z0-9])?)+")

#: a float is checked in the form Python prints it, so 4800.5 and 100.0 pass and 1e+22 does not
_PLAIN_AMOUNT = re.compile(r"[0-9]{1,10}(?:\.[0-9]{1,2})?")

Category = Literal["lead", "invoice", "support", "spam", "other"]
IssueType = Literal["refund_request", "defect", "shipping", "account", "other"]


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

    @property
    def sender_address(self) -> str:
        """The one address in the From header, lower case, or "" when the header is not exactly one plain address.

        Parsed strictly because the domain decides whether an invoice may be paid unattended: a header with two
        addresses, stray brackets or anything else unusual yields no address, and so no automatic payment.
        """
        raw = self.sender
        if any(ch in raw for ch in "\r\n\x00"):
            return ""
        parsed = getaddresses([raw], strict=True)
        if len(parsed) != 1:
            return ""
        address = parsed[0][1].strip().lower()
        if not _ADDR_SPEC.fullmatch(address) or raw.count("@") != 1 or raw.count("<") != raw.count(">") or raw.count("<") > 1:
            return ""
        return address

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
        for key in ("category", "confidence", "suspected_injection"):
            data.pop(key, None)
        return data


def load_emails(path: str | Path) -> list[Email]:
    emails = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                emails.append(Email.model_validate_json(line))
    return emails


def load_gold(path: str | Path) -> dict[str, dict]:
    gold = {}
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                row = json.loads(line)
                gold[row["id"]] = row["gold"]
    return gold
