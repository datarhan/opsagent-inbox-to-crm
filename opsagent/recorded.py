"""Providers that keep every reply of the comparison in a file, and that answer from that file.

One JSON line per API call the model answered, a refusal or a cut-off reply included. A call that got no answer (an
outage, a rejected key, no credit left, a request the API refused) is not recorded, so the next run makes it again.
A reply is looked up by email and request; the n-th identical request for one email gets the n-th reply, because a
repair prompt can be the same twice.
"""
from __future__ import annotations

import hashlib
import json
import os
from collections import Counter
from pathlib import Path

from opsagent import store
from opsagent.budget import Budget, cost, worst_case
from opsagent.modelcall import ProviderStopped, _is_about_the_email, out_of_credit
from opsagent.providers.hosted import NoAnswer, claude_answer


def request_key(settings: dict, system: str, user: str) -> str:
    """The same for the same request: model, effort, token limit, output schema, system prompt and user message."""
    raw = json.dumps([settings["model"], settings["effort"], settings["max_tokens"], settings["schema"],
                      system + settings["system_suffix"], user], sort_keys=True)
    return hashlib.sha256(raw.encode("ascii")).hexdigest()


def _load(path: Path, arm: str) -> dict[tuple[str, str], list[dict]]:
    """The recorded replies of one arm. A line cut short by a crash is left out: that call is made again."""
    rows: dict[tuple[str, str], list[dict]] = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row["arm"] == arm:
                rows.setdefault((row["message_id"], row["key"]), []).append(row)
    return rows


def _append(path: Path, row: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "ab+") as fh:
        end = fh.seek(0, os.SEEK_END)
        if end:
            fh.seek(end - 1)
            if fh.read(1) != b"\n":                     # the last line was cut short: do not write on to it
                fh.write(b"\n")
        fh.write(json.dumps(row).encode("ascii") + b"\n")
        fh.flush()
        os.fsync(fh.fileno())


def _is_model(wanted: str, served: str | None) -> bool:
    """True for the model asked for, also under its dated name ("<model>-20260101")."""
    return served == wanted or (str(served).startswith(f"{wanted}-") and str(served)[len(wanted) + 1:].isdigit())


class _Recorded:
    """What both providers share. Call start before each email; calls then lists the answers used for it."""

    name = "claude"

    def __init__(self, path: str | Path, arm: str, settings: dict):
        self.path, self.arm, self.settings = Path(path), arm, settings
        self._rows = _load(self.path, arm)
        self.start("")

    def start(self, message_id: str) -> None:
        self.message_id = message_id
        self.calls: list[dict] = []
        self._taken: Counter = Counter()

    def complete(self, system: str, user: str) -> str:
        key = request_key(self.settings, system, user)
        at = (self.message_id, key)
        rows = self._rows.get(at, [])
        if self._taken[at] < len(rows):
            row = rows[self._taken[at]]
        else:
            row = self._new(system, user, key)
            self._rows.setdefault(at, []).append(row)
        self._taken[at] += 1
        self.calls.append({name: row[name] for name in ("stop_reason", "served_model", "usage", "ts")})
        if not _is_model(self.settings["model"], row["served_model"]):
            raise NoAnswer(f"void: answered by {row['served_model']}, not by {self.settings['model']}")
        return claude_answer(row["stop_reason"], row["reply_text"])

    def _new(self, system: str, user: str, key: str) -> dict:
        raise NotImplementedError


class RecordingProvider(_Recorded):
    """Answers from the file where it can. Every other call is reserved in the budget, made, recorded and settled."""

    def __init__(self, inner, path: str | Path, arm: str, budget: Budget):
        super().__init__(path, arm, inner.settings)
        self.inner, self.budget = inner, budget

    def _new(self, system: str, user: str, key: str) -> dict:
        s = self.settings
        worst = worst_case(system + s["system_suffix"], user, s["max_tokens"], s["schema"])
        ticket = self.budget.reserve(worst)
        if ticket is None:
            raise ProviderStopped(f"the budget of ${self.budget.limit:.2f} has no room for another call, or its file "
                                  "cannot be used; no call was made")
        paid = worst                                    # stays so when the API returns no usage
        try:
            try:
                self.inner.complete(system, user)
            except Exception as exc:
                if self.inner.last is None:             # no answer came back: nothing to record
                    if out_of_credit(exc):
                        raise ProviderStopped("the credit balance of the account is too low") from exc
                    if _is_about_the_email(exc):
                        raise ProviderStopped(f"the API refused the request itself ({type(exc).__name__}: "
                                              f"{str(exc)[:200]})") from exc
                    raise
            got = self.inner.last
            if got["usage"] is not None:
                paid = cost(got["usage"])
            row = {"arm": self.arm, "message_id": self.message_id, "key": key, "model": s["model"],
                   "effort": s["effort"], "reply_text": got["text"], "stop_reason": got["stop_reason"],
                   "usage": got["usage"], "served_model": got["model"], "ts": store.now()}
            _append(self.path, row)
            return row
        finally:
            self.budget.settle(ticket, paid)


class ReplayProvider(_Recorded):
    """Answers from the file only. It needs no key, no SDK and no budget."""

    def _new(self, system: str, user: str, key: str) -> dict:
        s = self.settings
        worst_case(system + s["system_suffix"], user, s["max_tokens"], s["schema"])     # too large: was never sent
        raise ProviderStopped(f"{self.path} has no reply for {self.message_id} in arm {self.arm} with this prompt, "
                              f"model {s['model']} and effort {s['effort']}")
