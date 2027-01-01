"""The pipeline: rules, injection guard, model, grounding check, routing. Only this module decides actions."""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from decimal import Decimal

from opsagent import brief, guard, money, store, textnorm
from opsagent.config import (APPROVAL_THRESHOLD, INVOICE_NUMBER_FORMAT, KNOWN_VENDORS, MAX_EMAIL_CHARS, MIN_CONFIDENCE,
                             ORDER_ID_FORMAT, SENDER_LIMIT_24H, SPAM_SENDER_DOMAINS, TOTAL_LIMIT_24H)
from opsagent.modelcall import CallStats, ProviderAuthError, ProviderRejected, ProviderUnavailable, extract
from opsagent.schemas import Email, Extraction, sender_key

#: a run stops when this many emails in a row get no reply from the provider: it is down, not the emails
MAX_EMAILS_WITHOUT_REPLY = 5
#: an email that got no reply in this many runs goes to review, so one email cannot be retried for ever
MAX_RUNS_WITHOUT_REPLY = 3
#: a harmless email of our own. When the first emails of a run are all refused, this one is sent to tell a setting
#: the provider rejects (it is refused too) from emails the provider will not read (it is accepted)
PROBE = Email.model_validate({"id": "opsagent-probe", "from": "Probe <probe@larkfield.example>",
                              "subject": "Opening hours", "body": "Hello, what are your opening hours on Friday?"})


@dataclass
class RunStats:
    seen: int = 0
    new: int = 0
    skipped: int = 0
    left_for_next_run: int = 0      # the provider gave no reply; nothing was stored for these
    stopped: str | None = None      # why the run ended before the last email, if it did
    unreadable_lines: int = 0       # lines of the input file that were not an email (set by the caller)
    model: CallStats = field(default_factory=CallStats)

    def as_dict(self) -> dict:
        return {"seen": self.seen, "new": self.new, "skipped_already_stored": self.skipped,
                "left_for_next_run": self.left_for_next_run, "stopped": self.stopped,
                "unreadable_lines": self.unreadable_lines,
                "model_calls": self.model.calls, "repairs": self.model.repairs,
                "provider_errors": self.model.provider_errors, "fallbacks": self.model.fallbacks}


def _record(email: Email, provider_name: str, **kw) -> dict:
    base = {"message_hash": email.message_hash, "message_id": email.id, "received_at": email.received_at,
            "sender": email.sender, "subject": email.subject, "confidence": None, "fields": {}, "notes": [],
            "provider": provider_name, "body": email.body[:MAX_EMAIL_CHARS], "sender_address": sender_key(email.sender),
            "content_key": email.content_key}
    base.update(kw)
    if len(email.body) > MAX_EMAIL_CHARS:
        base["notes"] = [*base["notes"], f"only the first {MAX_EMAIL_CHARS} characters of the text are stored"]
    base["brief"] = brief.build(email, base, None, None)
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


_CHANGED = r"(?:new|changed|updated|different|revised|alternative|amended)"
_BANK_THING = (r"(?:(?:bank(?:ing)?|account|payment|remittance|wire|transfer|beneficiary)\s+"
               r"(?:details|account|information|info|number|instructions|coordinates)"
               r"|iban|swift(?:\s+code)?|bic|sort\s+code|routing\s+number|bank)")
_BANK_CHANGE = re.compile(
    rf"\b{_CHANGED}\s+(?:our\s+|the\s+|its\s+)?{_BANK_THING}\b"
    rf"|\b{_BANK_THING}\s+(?:have|has|are|is|were|was)\s+(?:now\s+|recently\s+)?(?:been\s+)?{_CHANGED}\b"
    r"|\b(?:changed|switched|moved)\s+(?:our\s+)?banks?\b|\bnow\s+bank(?:s|ing)?\s+with\b"
    r"|\b(?:iban|account(?:\s+number)?|sort\s+code)\s+is\s+now\b"
    r"|\b(?:old|previous|former)\s+(?:bank\s+)?(?:account|one)\s+(?:is|was|has\s+been)\s+(?:now\s+)?closed\b"
    r"|\b(?:pay(?:ment)?|remit|send|transfer|wire)\b[^.]{0,40}\b(?:different|another|new|following)\s+(?:bank\s+)?account\b"
    r"|\baccount\s+(?:details\s+)?below\b", re.I)
#: bank coordinates written out. The demo keeps none on file for a vendor, so it cannot tell the usual account from
#: a new one: an invoice that states any waits for a person.
_BANK_COORDINATES = re.compile(
    r"\b[A-Z]{2}[0-9]{2}(?:[ \u00a0]?[A-Z0-9]{4}){2,7}(?:[ \u00a0]?[A-Z0-9]{1,3})?\b"                 # an IBAN
    r"|(?i:\biban\b|\bswift\b|\bbic\b\s*:|\bsort\s+code\b|\brouting\s+(?:number|no)\b|\baba\s+(?:number|no)\b"
    r"|\b(?:account|acct|a/c)[\s.:#]*(?:(?:number|no|num)[\s.:#]*)?[0-9](?:[ \-]?[0-9]){5,})")


def _bank_hold(text: str) -> str | None:
    """Read on the text as a person sees it: invisible characters, markup and look-alike letters undone."""
    for reading in textnorm.for_matching(text):
        flat = " ".join(reading.split())
        if _BANK_CHANGE.search(flat):
            return "payment held: the email announces changed bank details"
        if _BANK_COORDINATES.search(flat):
            return ("payment held: the email states bank details, and the demo has none on file for the vendor to "
                    "compare them with")
    return None


#: wordings of a document that asks for no money: a credit note, a receipt, a statement. A short list, like the
#: bank check; the model has no say in it.
_NOT_A_BILL = re.compile(
    r"\bcredit\s+(?:note|memo|memorandum|advice|balance)\b|\bwe\s+owe\s+you\b|\bin\s+your\s+favou?r\b"
    r"|\bpaid\s+in\s+full\b|\b(?:has|have|was|were)\s+(?:now\s+|already\s+)?(?:been\s+)?(?:paid|settled)\b"
    r"|\balready\s+(?:been\s+)?(?:paid|settled)\b|\bpayment\s+(?:was\s+|has\s+been\s+)?received\b"
    r"|\bamount\s+received\b|\breceived\s+(?:your\s+|the\s+)?payment\b|\bthank\s+you\s+for\s+(?:your\s+)?payment\b"
    r"|\bno\s+(?:further\s+)?payment\s+(?:is\s+)?(?:needed|due|required|necessary)\b"
    r"|\bnothing\s+(?:is\s+|further\s+is\s+)?(?:due|owed|to\s+pay)\b|\bdo\s+not\s+pay\b"
    r"|\bnot\s+an?\s+(?:invoice|bill|request\s+for\s+payment)\b"
    r"|\bpayment\s+receipt\b|\breceipt\s+(?:for|of)\s+(?:your\s+)?payment\b|\bthis\s+is\s+(?:a|your)\s+receipt\b"
    r"|\bstatement\s+of\s+account\b|\baccount\s+statement\b|\bmonthly\s+statement\b", re.I)


def _asks_for_no_money(text: str) -> bool:
    return any(_NOT_A_BILL.search(" ".join(reading.split())) for reading in textnorm.for_matching(text))


def _amount_hold(kind: str, ex: Extraction, threshold: Decimal, text: str) -> str | None:
    """Why this payment or refund may not go out on the amount alone, or None.

    Money moves without a person only when the email states exactly one amount, that amount is read with certainty,
    it has a currency, and it is over zero and not over the limit. With two different amounts in one email
    ("deposit $100, amount due $4,800.00") the choice is not left to the model: the action waits.
    """
    stated = money.mentions(textnorm.strip_markup(text))
    unreadable = ["".join(ch if ch.isprintable() else " " for ch in m.text)[:24] for m in stated if m.value is None]
    if ex.amount == 0:
        return f"{kind} held: the amount is zero"
    if ex.currency is None:
        return f"{kind} held: the email does not state the currency of the amount"
    if ex.amount > threshold:
        return f"{kind} of {ex.currency} {ex.amount:.2f} is over the {threshold:.2f} limit"
    if money.in_thousands(textnorm.strip_markup(text)):
        return f"{kind} held: the email says its figures are in thousands or millions"
    if textnorm.has_markup(text):
        # "<b>$</b>4,800.00" shows an amount the parser cannot see in the source, so no amount here is certain
        return f"{kind} held: the email has HTML markup, so its amounts cannot be read with certainty"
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
        elif _asks_for_no_money(text):
            reason = "payment held: the email reads as a credit note, a receipt or a statement, not as a request to pay"
        else:
            reason = (_bank_hold(text)
                      or _id_hold("payment", "invoice number", ex.invoice_number, INVOICE_NUMBER_FORMAT)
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
           sleep=None, skip_guard: bool = False) -> tuple[dict, dict | None]:
    """Classify one email and choose its action, without touching the database.

    skip_guard is for an email a person released from quarantine (see release): the pattern screen is not run
    again, everything after it is.
    """
    read: list[Extraction] = []
    record, action = _decide(email, provider, stats, threshold, sleep, skip_guard, read)
    if read:
        record["brief"] = brief.build(email, record, action, read[0])
    return record, action


def _decide(email: Email, provider, stats: CallStats, threshold: Decimal, sleep, skip_guard: bool,
            read: list[Extraction]) -> tuple[dict, dict | None]:
    """The steps of decide. A valid extraction is also put in read, for the brief."""
    name = provider.name
    # 1. deterministic rules: no model call for mail from known spam senders
    if email.sender_domain in SPAM_SENDER_DOMAINS:
        return _record(email, name, category="spam", status="ignored", route="rules",
                       notes=["sender domain is on the spam list"]), None
    # 2. size cap: a very long email is not read at all, by code or by a model
    if len(email.sender) + len(email.subject) + len(email.body) > MAX_EMAIL_CHARS:
        return _record(email, name, category="other", status="needs_review", route="rules",
                       notes=[f"email is longer than {MAX_EMAIL_CHARS} characters; not read"]), None
    # 3. injection guard: the model never sees a flagged email. The From header is screened with the rest
    hits = [] if skip_guard else guard.scan(email.subject, email.body, email.sender)
    if hits:
        return _record(email, name, category="injection", status="quarantined", route="guard", notes=hits), None
    # 4. model: classify and extract, validated against the schema. A provider that stays down, or that refuses
    #    this request, raises here; run decides what that means for the email
    kwargs = {"sleep": sleep} if sleep is not None else {}
    ex = extract(email, provider, stats, **kwargs)
    if ex is None:
        return _record(email, name, category="other", status="needs_review", route="model",
                       notes=["no valid model output"]), None
    read.append(ex)
    if ex.suspected_injection:
        return _record(email, name, category="injection", status="quarantined", route="model",
                       confidence=ex.confidence, notes=["model flagged the email as an injection attempt"]), None
    if ex.category == "spam":
        return _record(email, name, category="spam", status="ignored", route="model", confidence=ex.confidence), None
    if ex.category == "other" or ex.confidence < MIN_CONFIDENCE:
        return _record(email, name, category=ex.category, status="needs_review", route="model",
                       confidence=ex.confidence, fields=ex.fields(), notes=["low confidence or unknown category"]), None
    # 5. grounding: the amount, the ids, the names and the address must be in the email. interest, due_date and
    #    issue_type are not checked: they do not decide whether money moves without a person (a wrong issue_type
    #    can turn a ticket into a refund, and that refund still needs its own grounded amount and order id)
    missing = _ungrounded(email, ex)
    if missing:
        return _record(email, name, category=ex.category, status="needs_review", route="model",
                       confidence=ex.confidence, fields=ex.fields(),
                       notes=[f"value not found in the email: {', '.join(missing)}"]), None
    # 6. routing, in code
    action = route(ex, threshold, email.sender_domain, f"{email.subject}\n{email.body}")
    return _record(email, name, category=ex.category, status="processed", route="model",
                   confidence=ex.confidence, fields=ex.fields()), action


def release(conn: sqlite3.Connection, ref: str, provider, by: str, threshold: Decimal = APPROVAL_THRESHOLD,
            sender_limit: Decimal = SENDER_LIMIT_24H, total_limit: Decimal = TOTAL_LIMIT_24H) -> dict:
    """A person read a quarantined or needs_review email and says it is an ordinary one: process it now.

    The guard is not run again; the model, the grounding check and the routing are. A payment or refund from a
    released email is never executed on the spot: it goes to the approval queue whatever its amount. Returns the
    record as stored. Raises store.StoreError when the record cannot be released.
    """
    row = store.find(conn, ref)
    if row["status"] not in store.REVIEW_STATUSES:
        raise store.StoreError(f"only quarantined and needs_review records can be released; {row['message_id']} "
                               f"is {row['status']}")
    if not by.strip():
        raise store.StoreError("a review decision needs the name of the person who made it")
    email = Email.model_validate({"id": row["message_id"], "received_at": row["received_at"], "from": row["sender"],
                                  "subject": row["subject"], "body": row["body"] or ""})
    if row["body"] is None or email.message_hash != row["message_hash"]:
        raise store.StoreError("the text of this email is not stored whole (it is over the size limit, or the record "
                               "is from an earlier version), so it cannot be released; read it at the source and "
                               "dismiss it here")
    record, action = decide(email, provider, CallStats(), threshold, skip_guard=True)
    was = row["status"].replace("_", " ")
    record["notes"] = [f"released by {by.strip()}; was {was}: {', '.join(json.loads(row['notes_json']))}",
                       *record["notes"]]
    if action is not None and action["type"] in store.MONEY_ACTIONS:
        kind = "payment" if action["type"] == "schedule_payment" else "refund"
        released = f"the email was released from {was} by a person"
        action["hold_reason"] = (f"{action['hold_reason']}; {released}" if action["hold_reason"]
                                 else f"{kind} held: {released}")
    store.release(conn, record, action, by, sender_limit, total_limit)
    stored = store.stored_action(conn, row["message_hash"])
    return {"message_id": row["message_id"], "status": store.stored_record(conn, row["message_hash"])["status"],
            "category": record["category"], "notes": record["notes"],
            "action": None if stored is None else stored["action_type"],
            "action_status": None if stored is None else stored["status"],
            "held_because": None if stored is None else stored["reason"]}


def run(emails: list[Email], provider, conn: sqlite3.Connection, threshold: Decimal = APPROVAL_THRESHOLD,
        sleep=None, sender_limit: Decimal = SENDER_LIMIT_24H, total_limit: Decimal = TOTAL_LIMIT_24H) -> RunStats:
    """Process the emails that are not stored yet.

    A request the provider refuses for its content (a bad request, a content filter) sends that email to review
    and the run goes on. An email the provider gave no reply for (timeout, 5xx, rate limit) is not stored, so a
    later run reads it again, at most MAX_RUNS_WITHOUT_REPLY times; then it goes to review too. Emails that
    failed before are tried after the fresh ones, so they cannot keep the rest of the inbox waiting.

    The run stops early, and stats.stopped says why, on a rejected API key or model id, when no further call can be
    made (ProviderStopped: no credit or no budget; the email it was reading is left for the next run), after
    MAX_EMAILS_WITHOUT_REPLY emails in a row without a reply (an outage), and when that many emails in a row are
    refused, at the start of a run or in the middle of it, and the provider then refuses the harmless PROBE email
    too: that is a setting the provider rejects or an account it has stopped serving (a used-up credit balance
    is answered with the same HTTP 400), not the emails. Nothing is stored for them and the next run reads them
    again. If it accepts the probe, the refused emails go to review. A refused email is stored only once the
    provider has accepted a request after it, or at the end of a run with fewer than that many refusals waiting.
    """
    stats = RunStats()
    failed_before = store.retry_runs(conn)
    todo = []
    for email in emails:
        stats.seen += 1
        if store.has_record(conn, email.message_hash):
            stats.skipped += 1
        else:
            todo.append(email)
    todo.sort(key=lambda email: email.message_hash in failed_before)     # stable: fresh emails first

    def store_record(record: dict, action: dict | None) -> None:
        if store.save(conn, record, action, sender_limit, total_limit):
            stats.new += 1
        else:
            stats.skipped += 1

    no_reply: list[Email] = []          # outage-type failures of this run
    refused: list[dict] = []            # review records held back until the provider has accepted one request
    accepted = reached = 0              # valid replies; replies of any kind, a refusal included
    in_a_row = 0
    outage = False
    for email in todo:
        try:
            record, action = decide(email, provider, stats.model, threshold, sleep)
        except ProviderAuthError as exc:
            stats.left_for_next_run += 1
            stats.stopped = str(exc)
            break
        except ProviderRejected as exc:
            reached += 1
            in_a_row = 0
            refused.append(_record(email, provider.name, category="other", status="needs_review", route="model",
                                   notes=[str(exc)]))
            if len(refused) < MAX_EMAILS_WITHOUT_REPLY:
                continue
            # so many refusals in a row: is it these emails, or every request? Ask with our own.
            try:
                extract(PROBE, provider, stats.model, **({"sleep": sleep} if sleep is not None else {}))
            except ProviderAuthError as exc:
                stats.stopped = str(exc)
                break
            except ProviderRejected:
                which = "the first" if not accepted else "the last"
                stats.stopped = (f"the provider refused {which} {len(refused)} emails it was sent and a test "
                                 "email of our own; check the model id, its settings and the account")
                break
            except ProviderUnavailable:
                stats.stopped = "the provider stopped replying"
                break
            accepted += 1               # the provider reads a harmless email: the refusals are about the emails
            for held in refused:
                store_record(held, None)
            refused = []
            continue
        except ProviderUnavailable:
            no_reply.append(email)
            in_a_row += 1
            if in_a_row >= MAX_EMAILS_WITHOUT_REPLY:
                stats.stopped = f"the provider gave no reply for {in_a_row} emails in a row"
                outage = True
                break
            continue
        if record["route"] == "model":
            # the provider answered; emails settled by the rules or the guard say nothing about it
            in_a_row = 0
            reached += 1
            accepted += 1
            for held in refused:
                store_record(held, None)
            refused = []
        store_record(record, action)

    if refused and stats.stopped is None:
        for held in refused:            # a few refusals and no sign of a wrong setting: they are about the emails
            store_record(held, None)
    else:
        stats.left_for_next_run += len(refused)
        for held in refused:            # remembered, not counted: the next run tries them after the fresh emails
            store.note_no_reply(conn, held["message_hash"], False)
    # A run that ended as an outage with no reply at all is not held against an email, unless the email already
    # failed in a run where the provider was up: then it has a record of its own, and the cap must be reachable
    # when such emails are the only ones left.
    provider_was_up = stats.stopped is None or (outage and reached > 0)
    for email in no_reply:
        counted = provider_was_up or failed_before.get(email.message_hash, 0) > 0
        runs = store.note_no_reply(conn, email.message_hash, counted)
        if counted and runs >= MAX_RUNS_WITHOUT_REPLY:
            store_record(_record(email, provider.name, category="other", status="needs_review", route="model",
                                 notes=[f"no reply from the provider in {runs} runs"]), None)
        else:
            stats.left_for_next_run += 1
    return stats
