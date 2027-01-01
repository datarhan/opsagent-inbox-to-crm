"""What hosted calls may cost: a worst case before each call, the real cost after it, and a limit kept in SQLite.

A call is reserved at its worst case before it is made and settled at its real cost afterwards. A reservation that
was never settled (a crash, a timeout) goes on counting at its worst case. When the budget file cannot be read or
written, nothing is reserved, so no call is made.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from pathlib import Path

#: USD per token of claude-opus-5-6
PRICE_IN = Decimal(4) / 10**6
PRICE_OUT = Decimal(20) / 10**6
#: a request with more bytes than this (system prompt, output schema and user message) is not sent
MAX_INPUT_BYTES = 24_000
#: input tokens the API adds to a request by itself: message framing and the instructions for structured output
HIDDEN_TOKENS = 1_000
BUSY_TIMEOUT_S = 5.0

_TABLE = ("CREATE TABLE IF NOT EXISTS spend (id INTEGER PRIMARY KEY, day TEXT NOT NULL,"
          " reserved INTEGER NOT NULL, settled INTEGER)")       # both in millionths of a dollar


class RequestTooLarge(Exception):
    """The request is over MAX_INPUT_BYTES and was not sent."""

    about_the_email = True


def worst_case(system: str, user: str, max_tokens: int, schema: dict | None = None) -> Decimal:
    """The most one call can cost. A token is at least one byte, so the bytes bound the input tokens."""
    size = len((system + user).encode("utf-8", "surrogatepass"))
    if schema is not None:
        size += len(json.dumps(schema, ensure_ascii=False).encode("utf-8"))
    if size > MAX_INPUT_BYTES:
        raise RequestTooLarge(f"the request is {size} bytes, over the {MAX_INPUT_BYTES} limit; not sent")
    return (size + HIDDEN_TOKENS) * PRICE_IN + max_tokens * PRICE_OUT


def cost(usage: dict) -> Decimal:
    """The cost of one answered call from the token counts the API returned. No prompt caching is requested."""
    return usage["input_tokens"] * PRICE_IN + usage["output_tokens"] * PRICE_OUT


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _micros(usd, rounding) -> int:
    value = Decimal(str(usd))
    if not value.is_finite() or value < 0:
        raise ValueError("an amount of money must be a number that is not negative")
    return int((value * 10**6).to_integral_value(rounding))


class Budget:
    """A spending limit shared by every process and thread that opens the same file.

    per="day" counts what was reserved on the current UTC day, per="all" everything in the file. Each operation
    opens its own connection, so one Budget can be used from several threads.
    """

    def __init__(self, path: str | Path, limit_usd, per: str = "day"):
        if per not in ("day", "all"):
            raise ValueError('per must be "day" or "all"')
        self.path, self.per = Path(path), per
        self._limit = _micros(limit_usd, ROUND_FLOOR)

    @property
    def limit(self) -> Decimal:
        return Decimal(self._limit) / 10**6

    def _open(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        return sqlite3.connect(str(self.path), isolation_level=None, timeout=BUSY_TIMEOUT_S)

    def _used(self, conn: sqlite3.Connection) -> int:
        conn.execute(_TABLE)
        return conn.execute("SELECT COALESCE(SUM(COALESCE(settled, reserved)), 0) FROM spend WHERE ? = 'all' OR day = ?",
                            (self.per, _today())).fetchone()[0]

    def reserve(self, usd) -> int | None:
        """The id of a reservation, or None when it would pass the limit or the file cannot be used.

        The sum is read under the write lock, so two connections cannot both take the last of the budget.
        """
        wanted = _micros(usd, ROUND_CEILING)
        try:
            with closing(self._open()) as conn:         # closing without a commit rolls back
                conn.execute("BEGIN IMMEDIATE")
                if self._used(conn) + wanted > self._limit:
                    return None
                ticket = conn.execute("INSERT INTO spend (day, reserved) VALUES (?, ?)", (_today(), wanted)).lastrowid
                conn.execute("COMMIT")
                return ticket
        except (sqlite3.Error, OSError):
            return None

    def settle(self, ticket: int, usd) -> None:
        """Put the real cost in place of the reservation, once. If that fails, the worst case goes on counting."""
        paid = _micros(usd, ROUND_CEILING)
        try:
            with closing(self._open()) as conn:
                conn.execute("UPDATE spend SET settled = ? WHERE id = ? AND settled IS NULL", (paid, ticket))
        except (sqlite3.Error, OSError):
            pass

    def spent(self) -> Decimal:
        """Settled costs plus open reservations; the whole limit when the file cannot be read."""
        try:
            with closing(self._open()) as conn:
                return Decimal(self._used(conn)) / 10**6
        except (sqlite3.Error, OSError):
            return self.limit
