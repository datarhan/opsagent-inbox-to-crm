"""Command line: python -m opsagent run | eval | approve | report."""
from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path

from opsagent import evaluate as ev
from opsagent import pipeline, store
from opsagent.config import APPROVAL_THRESHOLD
from opsagent.providers import PROVIDERS, get_provider
from opsagent.schemas import load_emails

DEFAULT_INPUT = "data/emails.jsonl"
DEFAULT_DB = "out/opsagent.db"


def _threshold(text: str) -> Decimal:
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise argparse.ArgumentTypeError("threshold must be a number") from None
    if value < 0:
        raise argparse.ArgumentTypeError("threshold must not be negative")
    return value


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="opsagent", description="Inbox-to-CRM agent demo")
    sub = p.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="process emails into the database")
    run.add_argument("--provider", choices=PROVIDERS, default="scripted")
    run.add_argument("--input", default=DEFAULT_INPUT)
    run.add_argument("--db", default=DEFAULT_DB)
    run.add_argument("--threshold", type=_threshold, default=APPROVAL_THRESHOLD)

    evalp = sub.add_parser("eval", help="score the pipeline against the gold labels")
    evalp.add_argument("--provider", choices=PROVIDERS, default="scripted")
    evalp.add_argument("--input", default=DEFAULT_INPUT)
    evalp.add_argument("--out", default="out")
    evalp.add_argument("--price-in", type=float, help="USD per million input tokens, for the cost line")
    evalp.add_argument("--price-out", type=float, help="USD per million output tokens, for the cost line")

    ap = sub.add_parser("approve", help="list the approval queue, or decide one queued action")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--list", action="store_true", help="show pending actions (the default)")
    ap.add_argument("--id", type=int, help="queue id to decide")
    ap.add_argument("--decision", choices=("approve", "reject"))
    ap.add_argument("--by", help="name of the person deciding")
    ap.add_argument("--expect", metavar="HASH", help="the hash --list showed for this id; the decision is refused "
                    "if the queued action is no longer that one")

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


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "run":
        if not Path(args.input).is_file():
            print(f"input file not found: {args.input}", file=sys.stderr)
            return 2
        conn = store.connect(args.db)
        stats = pipeline.run(load_emails(args.input), get_provider(args.provider), conn, args.threshold)
        print(json.dumps({"run": stats.as_dict(), "database": store.summary(conn, args.threshold)}, indent=2))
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
        if args.id is None:
            rows = store.pending(conn)
            if not rows:
                print("approval queue is empty")
            for r in rows:
                print(f"[{r['id']}] {r['action_type']}  {_shown(r['reason'])}\n"
                      f"     from {_shown(r['sender'])}: {_shown(r['subject'])}\n"
                      f"     {_shown(r['payload_json'])}\n     hash {r['shown_hash'][:store.SHORT_HASH]}")
                if r["same_as"]:
                    print(f"     same invoice or order as: {_shown(r['same_as'])}")
            return 0
        if not args.decision or not args.by:
            print("deciding needs --decision approve|reject and --by NAME", file=sys.stderr)
            return 2
        try:
            result = store.decide(conn, args.id, args.decision, args.by, args.expect)
        except store.ApprovalError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"queued action {args.id}: {result}")
        return 0
    if args.command == "report":
        if not Path(args.db).is_file():
            print(f"database not found: {args.db} (run the pipeline first)", file=sys.stderr)
            return 2
        print(json.dumps(store.summary(store.connect(args.db), args.threshold), indent=2))
        return 0
    return 2
