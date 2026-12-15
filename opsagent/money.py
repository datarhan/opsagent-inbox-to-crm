"""Find the amounts of money a text states. Used by the scripted provider and by the pipeline's checks.

An amount is read when a number stands next to USD, EUR, GBP, $, € or £. Only two number formats are read: plain
digits (4800, 4800.00) and comma-grouped thousands (4,800 or 4,800.00), each with no decimals or exactly two,
standing alone between spaces or ordinary punctuation. Everything else that looks like money is reported with
value None, so that the payment or refund waits for a person:

- another number format or something glued to it: "$1.250,00", "$1 250.00", "$1,25", "$5k", "-$50.00", "US$480";
- an amount wrapped in parentheses, the accounting notation for a credit: "($300.00)";
- another currency, as a code, a symbol or a word: "CHF 4,800.00", "¥48000", "4800 dollars", "300 euros";
- a number with no currency right after an amount label: "amount due: 4,800.00";
- an amount that goes on after the part that parses: more digits behind a separator ("$4;800.00", "$400, 000.00",
  "USD 4|800.00"), a multiplier word ("$400 thousand", "$2 million", "$5 k", "5 thousand dollars") or HTML markup
  ("$4<b>,800.00</b>", "$499<!-- -->000.00").

A number is never cut down to the part that happens to parse: a wrong, smaller amount could be paid without a
person, a missing one cannot.

The text is read in one pass: the numbers are found first, then each is checked for a currency before or after it.
The time taken grows in step with the length of the text.
"""
from __future__ import annotations

import re
from bisect import bisect_right
from decimal import Decimal
from typing import NamedTuple

_READ = {"USD": "USD", "EUR": "EUR", "GBP": "GBP", "$": "USD", "€": "EUR", "£": "GBP"}
#: currencies that are recognised but not handled. Codes count in capitals only: "try 500 units" is not money.
_CODE = (r"USD|EUR|GBP|(?-i:CHF|CAD|AUD|NZD|JPY|CNY|RMB|HKD|SGD|INR|SEK|NOK|DKK|PLN|CZK|HUF|RON|TRY|ILS|AED|SAR|ZAR"
         r"|BRL|MXN|KRW|THB|RUB|UAH)")
_SIGN = r"[$€£¥₹₽₩₺₪฿₫₴₦₱]"
#: only after a number. "40 pounds of steel" is a weight.
_WORD = (r"(?:(?:US|U\.S\.|Canadian|Australian|Swiss)\s)?(?:dollars?|bucks?|euros?|pounds?(?!\s+of\b)|quid|francs?|yen"
         r"|yuan|rupees?|kron[aeo]r?|zloty)")
#: digit groups joined by single separators, so that "1 250.00" and "1.250,00" are seen whole and then refused
_NUMBER = r"\d+(?:[.,'’\s]\d+)*"
_RUN = re.compile(_NUMBER)
#: a space or a no-break space
_SP = r"[ \u00a0]"
#: a multiplier after a number: "$400 thousand" is not 400
_MULTIPLIER = r"(?:k|thousands?|grand|hundred|m|mn|mio|mil|millions?|bn|billions?|lakhs?|crores?)\b"
#: the currency right before a number. More than one space or a minus between them: seen, not read
_PREFIX = re.compile(rf"(?P<mark>(?<![A-Za-z])(?:{_CODE})|{_SIGN})(?P<gap>[ \u00a0\t]{{0,6}})(?P<minus>[-−–]?)\Z", re.I)
#: the currency right after a number, with an optional multiplier between them
_SUFFIX = re.compile(
    rf"{_SP}?(?P<times>{_MULTIPLIER}{_SP}?)?"
    rf"(?:(?P<mark>{_CODE}|{_SIGN})(?![A-Za-z]|{_SP}?\d)|(?P<word>{_WORD})(?![A-Za-z]))", re.I)
#: what may not stand before a number that has its currency after it: part of an id, a name or a longer number
_GLUED = re.compile(r"[\w.,'’\-−–]")
#: the amount goes on after the part that parses: a separator and more digits, a multiplier word, or markup
_GOES_ON = re.compile(
    rf"[.,;:*|/\\'’\"][^\S\n]*\n?[^\S\n]*\d|[^\S\n]{{2,}}\d|[^\S\n]*{_MULTIPLIER}"
    r"|[^\S\n]*(?:<[A-Za-z/!]|&#?\w+;)", re.I)
#: a number with no currency right after a label. After the weaker labels it must look like money (4,800 or 12.50),
#: so that "a total of 40 units", "Total: 2.5 kg" and "refund of 2 items" are left alone.
_LABELLED = re.compile(
    rf"\b(?:(?:amount|total|balance)\s+(?:due|payable|owed|outstanding)|(?:grand|invoice)\s+total)\s*(?:is|of|:)?\s*(?P<any>\d)"
    rf"|\b(?:total|balance|refund|charged(?:\s+me)?|paid)\s*(?:is|of|:)?\s*(?P<money>\d{{1,3}}(?:[.,]\d{{3}})+(?:[.,]\d{{2}})?(?!\d)|\d+[.,]\d{{2}}(?!\d))", re.I)
_READABLE = re.compile(r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{2})?")
#: what may stand directly before and after an amount; a letter, a minus or an invisible character may not
_BEFORE = "([{<>\"'“‘*:=|"
_AFTER = ".,;:!?)]}>\"'”’*/|"


class Mention(NamedTuple):
    start: int
    text: str
    value: Decimal | None   # None: it looks like money but is not read with certainty
    currency: str | None


def _mention(text: str, start: int, end: int, number: str, mark: str, plain: bool) -> Mention:
    currency = _READ.get(mark.upper())
    before, after = text[max(start - 1, 0):start], text[end:end + 1]
    certain = (plain and currency and _READABLE.fullmatch(number) and (before, after) != ("(", ")")
               and (not before or before.isspace() or before in _BEFORE)
               and (not after or after.isspace() or after in _AFTER)
               and not _GOES_ON.match(text, end))
    return Mention(start, text[start:end], Decimal(number.replace(",", "")) if certain else None, currency)


def mentions(text: str) -> list[Mention]:
    """Every amount of money in the text, in order."""
    found, ends = [], {}
    free_until = -1          # end of the last number that could take a currency standing after it
    for run in _RUN.finditer(text):
        start, end = run.span()
        ends[start] = end
        prefix = _PREFIX.search(text, max(start - 12, 0), start)
        glued = bool(start and _GLUED.match(text, start - 1))
        if prefix:
            # "480 EUR 2 items": the currency could belong to either number, so the amount is not read
            taken = free_until >= 0 and text[free_until:prefix.start()] in ("", " ", "\u00a0")
            found.append(_mention(text, prefix.start(), end, run.group(0), prefix["mark"],
                                  len(prefix["gap"]) <= 1 and not prefix["minus"] and not taken))
            free_until = -1
            continue
        gap = re.search(r"\s", run.group(0))
        free_until = end if not glued or gap else -1
        if glued:
            # "INV-12345 500 USD": the id is not part of the amount; read on from the first gap
            if not gap:
                continue
            start += gap.end()
        suffix = _SUFFIX.match(text, end)
        if suffix:
            found.append(_mention(text, start, suffix.end(), text[start:end], suffix["mark"] or suffix["word"],
                                  not suffix["times"]))
    starts = [x.start for x in found]
    labelled = []
    for m in _LABELLED.finditer(text):
        group = "any" if m["any"] else "money"
        at = m.start(group)
        i = bisect_right(starts, at) - 1
        if i < 0 or at >= found[i].start + len(found[i].text):
            labelled.append(Mention(at, text[at:ends.get(at, m.end(group))], None, None))
    return sorted(found + labelled, key=lambda x: x.start)
