"""Find the amounts of money a text states. Used by the scripted provider and by the pipeline's checks.

An amount is read when a number stands next to USD, EUR, GBP, $, € or £. Only two number formats are read: plain
digits (4800, 4800.00) and comma-grouped thousands (4,800 or 4,800.00), each with no decimals or exactly two,
standing alone between spaces or ordinary punctuation. Everything else that looks like money is reported with
value None, so that the payment or refund waits for a person:

- another number format or something glued to it: "$1.250,00", "$1 250.00", "$1,25", "$5k", "-$50.00", "US$480";
- an amount wrapped in parentheses, the accounting notation for a credit: "($300.00)";
- another currency, as a code, a symbol or a word: "CHF 4,800.00", "¥48000", "4800 dollars", "300 euros";
- a number with no currency right after an amount label: "amount due: 4,800.00".

A number is never cut down to the part that happens to parse: a wrong, smaller amount could be paid without a
person, a missing one cannot.
"""
from __future__ import annotations

import re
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
_MENTION = re.compile(
    rf"(?P<mark>(?<![A-Za-z])(?:{_CODE})|{_SIGN})[  ]?(?P<number>[-−–]?{_NUMBER})"
    rf"|(?<![\w.,'’\-−–])(?P<number2>{_NUMBER})[  ]?"
    rf"(?:(?P<mark2>{_CODE}|{_SIGN})(?![A-Za-z]|[  ]?\d)|(?P<word>{_WORD})(?![A-Za-z]))", re.I)
#: a number with no currency right after a label. After the weaker labels it must look like money (4,800 or 12.50),
#: so that "a total of 40 units", "Total: 2.5 kg" and "refund of 2 items" are left alone.
_LABELLED = re.compile(
    rf"\b(?:(?:amount|total|balance)\s+(?:due|payable|owed|outstanding)|(?:grand|invoice)\s+total)\s*(?:is|of|:)?\s*(?P<any>{_NUMBER})"
    rf"|\b(?:total|balance|refund|charged(?:\s+me)?|paid)\s*(?:is|of|:)?\s*(?P<money>\d{{1,3}}(?:[.,]\d{{3}})+(?:[.,]\d{{2}})?(?!\d)|\d+[.,]\d{{2}}(?!\d))", re.I)
_READABLE = re.compile(r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{2})?")
#: what may stand directly before and after an amount; a letter, a minus or an invisible character may not
_BEFORE = "([{<>\"'“‘*:=|"
_AFTER = ".,;:!?)]}<>\"'”’*/|"


class Mention(NamedTuple):
    start: int
    text: str
    value: Decimal | None   # None: it looks like money but is not read with certainty
    currency: str | None


def mentions(text: str) -> list[Mention]:
    """Every amount of money in the text, in order."""
    found = []
    for m in _MENTION.finditer(text):
        mark, number = m["mark"] or m["mark2"] or m["word"], m["number"] or m["number2"]
        currency = _READ.get(mark.upper())
        before, after = text[max(m.start() - 1, 0):m.start()], text[m.end():m.end() + 1]
        certain = (currency and _READABLE.fullmatch(number) and (before, after) != ("(", ")")
                   and (not before or before.isspace() or before in _BEFORE)
                   and (not after or after.isspace() or after in _AFTER))
        found.append(Mention(m.start(), m.group(0), Decimal(number.replace(",", "")) if certain else None, currency))
    for m in _LABELLED.finditer(text):
        group = "any" if m["any"] else "money"
        if not any(x.start <= m.start(group) < x.start + len(x.text) for x in found):
            found.append(Mention(m.start(group), m[group], None, None))
    return sorted(found, key=lambda x: x.start)
