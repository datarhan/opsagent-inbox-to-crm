"""Command line: python -m opsagent run | eval | compare | approve | review | report."""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path

from opsagent import evaluate as ev
from opsagent import compare, pipeline, store
from opsagent.config import APPROVAL_THRESHOLD, SENDER_LIMIT_24H, TOTAL_LIMIT_24H
from opsagent.modelcall import ProviderRejected, ProviderUnavailable
from opsagent.providers import PROVIDERS, get_provider
from opsagent.schemas import load_emails, load_gold, load_inbox

DEFAULT_INPUT = "data/emails.jsonl"
DEFAULT_DB = "out/opsagent.db"
DEFAULT_STATEFUL = "data/stateful.jsonl"
DEFAULT_RECORDED = "data/recorded"


def _threshold(text: str) -> Decimal:
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise argparse.ArgumentTypeError("the limit must be a number") from None
    if not value.is_finite() or value < 0:
        raise argparse.ArgumentTypeError("the limit must not be negative")
    return value


def _limits(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--threshold", type=_threshold, default=APPROVAL_THRESHOLD,
                        help="a payment or refund over this amount waits for a person")
    parser.add_argument("--sender-limit", type=_threshold, default=SENDER_LIMIT_24H,
                        help="most that goes out unattended to or for one sender address in 24 hours")
    parser.add_argument("--daily-limit", type=_threshold, default=TOTAL_LIMIT_24H,
                        help="most that goes out unattended for all senders together in 24 hours")


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="opsagent", description="Inbox-to-CRM agent demo")
    sub = p.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="process emails into the database")
    run.add_argument("--provider", choices=PROVIDERS, default="scripted")
    run.add_argument("--input", default=DEFAULT_INPUT)
    run.add_argument("--db", default=DEFAULT_DB)
    _limits(run)

    evalp = sub.add_parser("eval", help="score the pipeline against the gold labels")
    evalp.add_argument("--provider", choices=PROVIDERS, default="scripted")
    evalp.add_argument("--input", default=DEFAULT_INPUT)
    evalp.add_argument("--out", default="out")
    evalp.add_argument("--price-in", type=float, help="USD per million input tokens, for the cost line")
    evalp.add_argument("--price-out", type=float, help="USD per million output tokens, for the cost line")

    cmp_ = sub.add_parser("compare", help="Claude alone against Claude inside OpsAgent, on the labelled emails")
    mode = cmp_.add_mutually_exclusive_group()
    mode.add_argument("--pilot", action="store_true", help="a few emails only, with the projected cost of the full run")
    mode.add_argument("--replay", action="store_true", help="score the recorded replies again; no key, no calls")
    mode.add_argument("--audit", action="store_true", help="list why each email labelled hold has to wait; no calls")
    cmp_.add_argument("--max-usd", type=_threshold, default=Decimal("9.50"),
                      help="most that all live runs on the same --budget file may cost together")
    cmp_.add_argument("--effort", choices=("low", "medium", "high"), default=compare.EFFORT, help="for both arms")
    cmp_.add_argument("--input", default=DEFAULT_INPUT)
    cmp_.add_argument("--stateful", default=DEFAULT_STATEFUL, help="emails run after --input with state carried over")
    cmp_.add_argument("--raw", default=f"{DEFAULT_RECORDED}/raw.jsonl", help="the recorded replies")
    cmp_.add_argument("--out", default=DEFAULT_RECORDED, help="folder for results.json and results.md")
    cmp_.add_argument("--budget", default="out/compare-budget.db", help="where the spending is kept")

    ap = sub.add_parser("approve", help="list the approval queue, or decide one queued action")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--list", action="store_true", help="show pending actions (the default)")
    ap.add_argument("--id", type=int, help="queue id to decide")
    ap.add_argument("--decision", choices=("approve", "reject"))
    ap.add_argument("--by", help="name of the person deciding")
    ap.add_argument("--expect", metavar="HASH", help="the hash --list showed for this id; needed to approve. The "
                    "decision is refused if the queued action is no longer that one")

    ap.add_argument("--resign", type=int, metavar="ID", help="sign a row marked NOT VERIFIED again, after reading "
                    "it; needs --by and --expect. It can then be approved or rejected")

    rv = sub.add_parser("review", help="list, show, release or dismiss quarantined and needs_review emails")
    rv.add_argument("--db", default=DEFAULT_DB)
    rv.add_argument("--status", choices=store.REVIEW_STATUSES, help="list only this status")
    what = rv.add_mutually_exclusive_group()
    what.add_argument("--show", metavar="HASH", help="print one email in full")
    what.add_argument("--release", metavar="HASH", help="process the email now, past the guard; money from it "
                      "still waits in the approval queue")
    what.add_argument("--dismiss", metavar="HASH", help="nothing is to be done with this email")
    rv.add_argument("--by", help="name of the person deciding")
    rv.add_argument("--provider", choices=PROVIDERS, default="scripted", help="the model a released email is read by")
    _limits(rv)

    rep = sub.add_parser("report", help="print counts from the database as JSON")
    rep.add_argument("--db", default=DEFAULT_DB)
    rep.add_argument("--threshold", type=_threshold, default=APPROVAL_THRESHOLD,
                     help="the limit used for over_limit_executed_without_approval")
    return p


def _shown(text) -> str:
    """Text from an email, safe to print: control and invisible characters (ESC, CR, direction marks) become "?".

    A subject with terminal escape codes could otherwise erase or rewrite the lines an approver reads.
    """
    return "".join(ch if ch.isprintable() else "?" for ch in str(text))


def _shown_text(body, indent: str = "     | ") -> str:
    """The text of an email, line by line, each line made safe as in _shown. A record from before has none."""
    if body is None:
        return f"{indent}(the text of this email was not stored)"
    return "\n".join(f"{indent}{_shown(line)}" for line in str(body).splitlines()) or f"{indent}(empty)"


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return _main(args)
    except store.StoreError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except sqlite3.OperationalError as exc:
        if "locked" not in str(exc) and "busy" not in str(exc):
            raise
        print(f"the database is in use by another process (waited {store.BUSY_TIMEOUT_S:g} s); try again. Each "
              "email is written whole or not at all, so nothing is half-done", file=sys.stderr)
        return 1


def _review(args) -> int:
    conn = store.connect(args.db)
    if args.show:
        try:
            row = store.find(conn, args.show)
        except store.StoreError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"[{row['message_hash'][:store.SHORT_HASH]}] {_shown(row['message_id'])}  {row['status']}  "
              f"{_shown(', '.join(json.loads(row['notes_json'])))}\n"
              f"     from {_shown(row['sender'])}: {_shown(row['subject'])}\n{_shown_text(row['body'])}")
        return 0
    if args.release or args.dismiss:
        if not args.by or not args.by.strip():
            print("releasing or dismissing needs --by NAME", file=sys.stderr)
            return 2
        try:
            if args.dismiss:
                row = store.find(conn, args.dismiss)
                store.dismiss(conn, row["message_hash"], args.by)
                print(f"{_shown(row['message_id'])}: dismissed")
                return 0
            result = pipeline.release(conn, args.release, get_provider(args.provider), args.by, args.threshold,
                                      args.sender_limit, args.daily_limit)
        except store.StoreError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        except (ProviderRejected, ProviderUnavailable) as exc:
            print(f"not released, the record is unchanged: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(result, indent=2))
        return 0
    rows = store.for_review(conn, args.status)
    if not rows:
        print("nothing is waiting for review")
    for r in rows:
        print(f"[{r['message_hash'][:store.SHORT_HASH]}] {_shown(r['message_id'])}  {r['status']}  "
              f"{_shown(', '.join(json.loads(r['notes_json'])))}\n"
              f"     from {_shown(r['sender'])}: {_shown(r['subject'])}")
    return 0


def _compare(args) -> int:
    sets = {}
    for name, path in (("main", args.input), ("stateful", args.stateful)):
        if not Path(path).is_file():
            print(f"input file not found: {path}", file=sys.stderr)
            return 2
        sets[name] = (load_emails(path), load_gold(path))
    if args.audit:
        print("\n".join(_shown(line) for line in compare.audit_text(sets).splitlines()))
        return 0
    try:
        a, b = (compare.replay(args.raw, args.effort) if args.replay
                else compare.live(args.raw, args.max_usd, args.budget, args.effort))
    except ProviderUnavailable as exc:
        print(f"not started: {exc}", file=sys.stderr)
        return 1
    todo = sets
    if args.pilot:
        emails, gold = sets["main"]
        todo = {"main": ([email for email in emails if email.id in compare.PILOT_IDS], gold)}

    def show(arm: str, email, got: dict) -> None:
        for line in compare.call_lines(arm, email, got):
            print(_shown(line), flush=True)

    results = compare.run(todo, a, b, on_email=None if args.replay else show)
    if results["stopped"]:
        print(f"stopped early: {_shown(results['stopped'])}. No results were written. Replies recorded so far are "
              "kept, and a rerun goes on from there", file=sys.stderr)
        return 1
    if args.pilot:
        usd = compare.projected(results, sets)
        print(f"projected cost of the full run: ${usd:.2f} (limit ${args.max_usd:.2f})")
        if usd > compare.PILOT_LIMIT_USD:
            print(f"over ${compare.PILOT_LIMIT_USD}: run the pilot again with --effort low")
        return 0
    json_path, md_path, same = compare.write(results, args.out)
    print(compare.to_markdown(results))
    print(f"wrote {json_path} ({'unchanged' if same else 'new or changed'}) and {md_path}")
    return 0


def _main(args) -> int:
    if args.command == "run":
        if not Path(args.input).is_file():
            print(f"input file not found: {args.input}", file=sys.stderr)
            return 2
        conn = store.connect(args.db)
        emails, bad = load_inbox(args.input)
        stats = pipeline.run(emails, get_provider(args.provider), conn, args.threshold,
                             sender_limit=args.sender_limit, total_limit=args.daily_limit)
        stats.unreadable_lines = len(bad)
        print(json.dumps({"run": stats.as_dict(), "database": store.summary(conn, args.threshold)}, indent=2))
        for number, why in bad[:20]:
            print(f"{args.input} line {number} is not an email and was skipped: {_shown(why)}", file=sys.stderr)
        if len(bad) > 20:
            print(f"... and {len(bad) - 20} more lines", file=sys.stderr)
        if stats.stopped:
            print(f"run stopped early: {stats.stopped}. Emails not stored are read again on the next run.",
                  file=sys.stderr)
            return 1
        return 0
    if args.command == "eval":
        if not Path(args.input).is_file():
            print(f"input file not found: {args.input}", file=sys.stderr)
            return 2
        if (args.price_in is None) != (args.price_out is None):
            print("give both --price-in and --price-out, or neither", file=sys.stderr)
            return 2
        report = ev.evaluate(args.input, get_provider(args.provider), args.price_in, args.price_out)
        json_path, md_path = ev.write(report, args.out)
        print(f"macro F1 {report['macro_f1']}, accuracy {report['accuracy']} on {report['emails']} emails")
        print(f"wrote {json_path} and {md_path}")
        return 0
    if args.command == "approve":
        if not Path(args.db).is_file():
            print(f"database not found: {args.db} (run the pipeline first)", file=sys.stderr)
            return 2
        conn = store.connect(args.db)
        if args.resign is not None:
            if not args.by or not args.by.strip() or not args.expect:
                print("signing a row again needs --by NAME and --expect HASH, the hash `approve --list` shows "
                      "under the row", file=sys.stderr)
                return 2
            try:
                store.resign(conn, args.resign, args.by, args.expect)
            except store.ApprovalError as exc:
                print(str(exc), file=sys.stderr)
                return 1
            print(f"queued action {args.resign}: signed again, not yet decided. List the queue again to decide it")
            return 0
        if args.id is None:
            rows = store.listing(conn)
            if not rows:
                print("approval queue is empty")
            for r in rows:
                print(f"[{r['id']}] {r['action_type']}  {_shown(r['reason'])}\n"
                      f"     from {_shown(r['sender'])}: {_shown(r['subject'])}\n"
                      + ("     NOT VERIFIED: queued by an earlier version or with another key, or changed since. It "
                         "cannot be decided as it is. Read it; `approve --resign ID` signs it as it is now\n"
                         if not r["verified"] else "") +
                      f"{_shown_text(r['body'])}\n"
                      f"     {_shown(r['payload_json'])}\n"
                      f"     hash {r['hash'][:store.SHORT_HASH]}")
                if r["same_as"]:
                    print(f"     same invoice or order as: {_shown(r['same_as'])}")
            return 0
        if not args.decision or not args.by:
            print("deciding needs --decision approve|reject and --by NAME", file=sys.stderr)
            return 2
        if args.decision == "approve" and not args.expect:
            print("approving needs --expect HASH, the hash `approve --list` shows under the row: it ties the "
                  "approval to what you read", file=sys.stderr)
            return 2
        try:
            result = store.decide(conn, args.id, args.decision, args.by, args.expect)
        except store.ApprovalError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"queued action {args.id}: {result}")
        return 0
    if args.command == "review":
        if not Path(args.db).is_file():
            print(f"database not found: {args.db} (run the pipeline first)", file=sys.stderr)
            return 2
        return _review(args)
    if args.command == "compare":
        return _compare(args)
    if args.command == "report":
        if not Path(args.db).is_file():
            print(f"database not found: {args.db} (run the pipeline first)", file=sys.stderr)
            return 2
        print(json.dumps(store.summary(store.connect(args.db), args.threshold), indent=2))
        return 0
    return 2
