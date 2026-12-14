"""Typed records. Everything a provider returns is validated here before code acts on it."""
from __future__ import annotations

import hashlib
import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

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
        s = self.sender
        if "<" in s and ">" in s:
            s = s[s.index("<") + 1 : s.rindex(">")]
        return s.strip().lower()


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

    @field_validator("contact_email", "company", "interest", "vendor", "invoice_number", "order_id")
    @classmethod
    def _short_text(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if not v:
            return None
        if len(v) > 120 or "\n" in v:
            raise ValueError("field must be one short line")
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
