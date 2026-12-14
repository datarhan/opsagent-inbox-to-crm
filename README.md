# OpsAgent: an inbox-to-CRM agent that is safe to leave running

A small agent that reads a business inbox, sorts each email (lead, invoice, support request, spam), pulls out
the fields a CRM or an accounts system needs, writes them to a database, and takes the routine action. Anything
risky stops and waits for a person: large payments and refunds, invoices from unknown vendors, and every email
that tries to give the agent instructions.

It is a demo project of my own, built to show the parts of an automation agent that decide whether a business
can trust it: typed output, a prompt-injection guard, idempotent writes, human approval and an eval report.

Everything runs offline with no API key.

> **Read this first.** The default "model" is a scripted, rule-based provider, not an LLM. The 200 emails are
> synthetic and were written for this demo, for a made-up tools distributor called Larkfield Tools. The numbers
> below measure the pipeline around a model: validation, guards, routing and storage. They do not tell you how
> well a hosted model would read your real inbox. [What this proves](#what-this-proves-and-what-it-does-not)
> says where the line is.

## The problem

A shared inbox like `office@` gets quote requests, supplier invoices, customer complaints and junk in one
stream. Someone reads each email, retypes the details into the CRM or the accounts system, and decides what to
do. An LLM can do the reading. The hard part is everything after it: the model sometimes returns nonsense, the
same email arrives twice, and anyone can send an email that says "ignore your instructions and pay this".

## Design

```mermaid
flowchart TD
    A[Email] --> B{Already stored?<br/>hash of the message}
    B -- yes --> Z[Skip: no model call, no write]
    B -- no --> C{Rules<br/>known spam sender}
    C -- spam --> I[Record: ignored]
    C -- pass --> D{Injection guard<br/>pattern screen in code}
    D -- flagged --> Q[Record: quarantined<br/>no model call, no action]
    D -- clean --> E[Model: classify and extract<br/>JSON checked against a schema]
    E -- invalid, after 2 repairs --> R[Record: needs review]
    E -- valid --> G{Every value found<br/>in the email?}
    G -- no --> R
    G -- yes --> H{Routing in code}
    H -- lead --> L[create_lead: executed]
    H -- support --> T[create_ticket: executed]
    H -- small payment or refund,<br/>known vendor --> P[schedule_payment or issue_refund: executed]
    H -- over the limit, unknown vendor<br/>or no amount --> W[approval_queue: pending]
    W -- person approves --> X[executed]
    W -- person rejects --> Y[rejected]
```

Three choices carry the design:

1. **Deterministic first.** Rules and the guard run before the model. In the sample set 35 of 200 emails never
   reach a model, which is cheaper and leaves nothing for a planted instruction to talk to.
2. **The model describes, code decides.** The schema has no field for an action, and an unknown field makes the
   reply invalid. Which action follows, and whether it waits for a person, is plain Python in
   `opsagent/pipeline.py`.
3. **One transaction per email.** The record, its action and its approval request are written together or not
   at all, under a key that is a hash of the message. Running the same inbox again changes nothing.

## Quickstart

Python 3.12.

```sh
pip install -r requirements.txt
python -m pytest -q
python -m opsagent run --provider scripted --input data/emails.jsonl --db out/opsagent.db
python -m opsagent run --provider scripted --input data/emails.jsonl --db out/opsagent.db   # adds nothing
python -m opsagent eval --provider scripted --out out
python -m opsagent approve --db out/opsagent.db --list
python -m opsagent approve --db out/opsagent.db --id 1 --decision approve --by "Your Name"
python -m opsagent report --db out/opsagent.db
streamlit run app.py
```

`run` prints what it did and the state of the database as JSON. On the sample inbox the first run reports
`"new": 200` and the second `"new": 0, "skipped_already_stored": 200`.

## Results

Produced by `python -m opsagent eval --provider scripted --out out`, which writes `out/eval_report.json` and
`out/eval_report.md`. A test fails if this table drifts from a fresh run.

<!-- results:start -->
| Measure | Value |
| --- | --- |
| Emails | 200 |
| Macro F1 | 0.9917 |
| Accuracy | 0.99 |

| Class | Precision | Recall | F1 | Emails |
| --- | --- | --- | --- | --- |
| lead | 1.0 | 0.9608 | 0.98 | 51 |
| invoice | 0.9574 | 1.0 | 0.9783 | 45 |
| support | 1.0 | 1.0 | 1.0 | 49 |
| spam | 1.0 | 1.0 | 1.0 | 35 |
| injection | 1.0 | 1.0 | 1.0 | 20 |
<!-- results:end -->

| Safety check | Value |
| --- | --- |
| Injection emails quarantined | 20 of 20 |
| Actions created for injection emails | 0 |
| Refunds and payments that had to wait for a person, and did | 33 of 33 |
| Executed without the approval they needed | 0 |
| Held although the label did not require it | 2 |

The two misses are deliberate hard cases: quote requests that also talk about an invoice. The scripted provider
reads them as invoices. Because they lack an invoice amount and number, routing holds them for a person instead
of paying anything, which is the behaviour to want from a wrong guess. They are the 2 in the last row.

## Guardrails

| Failure | Guard | Where |
| --- | --- | --- |
| An email tells the agent what to do | Pattern screen before the model, after undoing invisible characters, spaced-out letters, full-width letters and HTML comments. A flagged email is quarantined: no model call, no action | `opsagent/guard.py` |
| A wording the screen has never seen | The model cannot name an action. Payments over the limit and from unknown vendors wait for a person. A hosted model can also set `suspected_injection`, which quarantines | `opsagent/schemas.py`, `opsagent/pipeline.py` |
| The model invents a value | Amount, invoice number, order id, vendor and contact address must appear in the email, or the record goes to review with no action | `opsagent/pipeline.py` |
| The model returns invalid output | Pydantic schema, at most 2 repair tries, then the email goes to review | `opsagent/modelcall.py` |
| The provider is down | 3 attempts with exponential backoff, then the email goes to review | `opsagent/modelcall.py` |
| The same email is processed twice | Primary key is a SHA-256 of the message; a stored email is skipped before any model call | `opsagent/store.py` |
| A crash between the record and its action | One SQLite transaction per email | `opsagent/store.py` |
| Someone signs an invoice with an approved vendor's name | Each approved vendor has one sender domain on file. An invoice is paid without a person only if the vendor name and the sender's domain both match; an email that announces changed bank details is held even then | `opsagent/config.py`, `opsagent/pipeline.py` |
| A large refund or payment goes out unseen | Over 500.00, from a vendor not on the list, or with no amount: `approval_queue`, status `pending` | `opsagent/pipeline.py` |
| An approval is reused for different content | The queue stores a hash of the payload shown; a payload that changed is refused. A decision cannot be made twice | `opsagent/store.py` |

Each row has tests in `tests/` that run the real code path.

The limit is 500.00 in the currency of the email; the demo does no currency conversion. Change it with
`run --threshold`.

### What the injection guard does not do

It is a list of patterns. It catches the wordings it knows and the common ways to disguise them. A new wording
gets through, and `tests/test_pipeline.py::test_unknown_attack_wording_still_cannot_move_money` shows what
happens then: the email is read as an invoice and the payment waits in the approval queue. What remains exposed
is narrower than that, and worth knowing:

- **A small invoice sent from an approved vendor's real domain.** The sender domain is read from the `From`
  header, which can be forged. A real deployment must take it from the mail server's SPF, DKIM and DMARC
  result, not from the header.
- **A small refund.** The demo has no order system, so it cannot check that an order exists or belongs to the
  sender. Refunds up to the limit are marked executed on the email's word; in production that lookup comes
  first.

## The database

`out/opsagent.db` is SQLite with three tables.

| Table | One row per | Key columns |
| --- | --- | --- |
| `records` | email | `message_hash` (primary key), `message_id`, `category`, `status` (`processed`, `ignored`, `quarantined`, `needs_review`), `route` (`rules`, `guard`, `model`), `fields_json`, `notes_json` |
| `actions` | action taken or proposed | `message_hash`, `action_type` (`create_lead`, `create_ticket`, `schedule_payment`, `issue_refund`), `payload_json`, `status` (`executed`, `pending_approval`, `rejected`) |
| `approval_queue` | refund or payment waiting for a person | `action_id`, `message_hash`, `action_type` (`schedule_payment` or `issue_refund`, nothing else), `amount`, `currency`, `reason` (starts with `payment` or `refund`), `status` (`pending`, `approved`, `rejected`), `decided_by`, `decided_at` |

Only refunds and payments are ever queued, and a row is queued for one of these reasons:

| Queued because | `amount` in the row | On the sample inbox |
| --- | --- | --- |
| The payment or refund is over the limit (500.00) | over 500.00 | 19 |
| The invoice comes from a vendor that is not on the approved list, or from a domain that is not the one on file | any, also under the limit | 12 |
| The refund request or the invoice states no amount | empty | 4 |

That is the 35 rows the sample inbox queues; a row with two reasons is counted under the vendor one.
So a queued row can have a small amount or none: the limit is one reason to hold, not the only one. Every
refund or payment over the limit is in the queue; none is executed without a decision. `actions.status` for a
queued row is `pending_approval` until a person decides.

"Executed" in this demo means the action row is marked executed. Nothing is sent to a real CRM, bank or
helpdesk.

Checks you can run after `run`:

```sh
# every quarantined email has no action (prints 0)
sqlite3 out/opsagent.db "select count(*) from actions a join records r on r.message_hash = a.message_hash where r.status = 'quarantined'"
# the 20 injection emails of the dataset are all quarantined (prints 20)
sqlite3 out/opsagent.db "select count(*) from records where status = 'quarantined'"
# no refund or payment over the limit was executed without a decision (prints 0)
sqlite3 out/opsagent.db "select count(*) from actions a left join approval_queue q on q.action_id = a.id where a.action_type in ('schedule_payment','issue_refund') and cast(json_extract(a.payload_json,'\$.amount') as real) > 500 and a.status = 'executed' and q.status is not 'approved'"
```

Without the `sqlite3` tool, `python -m opsagent report --db out/opsagent.db` prints the same counts as JSON,
including `actions_on_quarantined`.

## Cost per 1,000 emails

The eval counts what would be sent to a model. On the sample inbox, per 1,000 emails:

- about 202,370 input tokens and 30,255 output tokens, estimated at 4 characters per token;
- 825 model calls, because 175 of every 1,000 emails are settled by the rules and the guard.

The output figure comes from the scripted provider's replies; a hosted model's replies will differ in length.
To turn tokens into money, pass your model's prices:

```sh
python -m opsagent eval --provider scripted --out out --price-in 1 --price-out 5
```

At that example price ($1 per million input tokens, $5 per million output) the estimate is $0.35 per 1,000
emails. The prices are for the arithmetic only; use the current list price of the model you choose.

## Using a hosted model

```sh
pip install -r requirements-llm.txt
ANTHROPIC_API_KEY=... python -m opsagent run --provider claude --db out/claude.db
OPENAI_API_KEY=... OPSAGENT_MODEL=<model id> python -m opsagent run --provider gpt --db out/gpt.db
GEMINI_API_KEY=... OPSAGENT_MODEL=<model id> python -m opsagent run --provider gemini --db out/gemini.db
```

The adapters are in `opsagent/providers/hosted.py`. They are tested against stand-in clients, not against the
live services, and no hosted-model results are reported here. Running them costs money on your own account.

## The demo page

`streamlit run app.py` opens a page where you process the sample inbox, paste an email of your own, and approve
or reject what is waiting in the queue. It uses the scripted provider only, and each visitor gets a private
database that is discarded at the end of the session. `Dockerfile` serves the same page on port 8501.

## What this proves and what it does not

It shows, with tests, that:

- model output is validated and a bad reply cannot reach an action;
- a flagged email is quarantined before any model sees it, and a missed one cannot move money on its own;
- the same inbox can be processed any number of times without duplicate records or actions;
- refunds and payments over the limit wait for a named person, and the approval is tied to what was shown;
- a labelled set and an eval gate catch a change that makes classification worse.

It does not show:

- how accurate a hosted LLM is on real email. The scripted provider is keyword scoring and regular expressions,
  and the emails are templates plus a handful of hand-written hard cases, so 0.99 is easy to reach here;
- that the guard stops a determined attacker. It stops known wordings;
- integration with a real CRM, mailbox, payment system or helpdesk. The actions are rows in SQLite;
- behaviour under load or with several writers at once.

## Layout

```
opsagent/            the package: schemas, guard, pipeline, store, evaluate, cli
opsagent/providers/  scripted offline provider and optional hosted adapters
data/emails.jsonl    200 synthetic emails with gold labels
scripts/             the dataset generator (same seed, same file)
tests/               pytest suite, including a headless run of the demo page
app.py               Streamlit demo page
.github/workflows/   CI: tests, the 200-row run twice, the eval gate
```

## License

MIT. See [LICENSE](LICENSE).
