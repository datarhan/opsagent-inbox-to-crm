"""Find the amounts of money a text states. Used by the scripted provider and by the pipeline's checks.

An amount is read when a number stands next to USD, EUR, GBP, $, € or £. Only two number formats are read: plain
digits (4800, 4800.00) and comma-grouped thousands (4,800 or 4,800.00), each with no decimals or exactly two,
standing alone between spaces or ordinary punctuation. Everything else that looks like money is reported with
value None, so that the payment or refund waits for a person:

- another number format or something glued to it: "$1.250,00", "$1 250.00", "$1,25", "$5k", "-$50.00", "US$480";
- an amount wrapped in parentheses, the accounting notation for a credit: "($300.00)";
- another currency, as a code, a symbol or a word: "CHF 4,800.00", "¥48000", "4800 dollars", "300 euros";
- a second currency next to the amount that is not the one already read: "$480.00 CAD", "CAD $480.00", "$480.00 MXN",
  "$480.00 Canadian dollars", "€480.00 USD". "$" is also the sign of the peso and of a dozen other dollars, so a
  dollar amount is read as USD only when nothing next to it says otherwise ("$480.00 USD" and "USD $480.00" are read);
  A dollar-sign amount is also not read when another currency is named anywhere on its line or on the next one
  ("$480.00, payable in Canadian dollars", "$480.00" and under it "All amounts in MXN");
- a credit, a unit price or a range: "$480.00 CR", "$48.00 each", "$48.00/unit", "10 x $48.00", "$100.00 to 400.00";
- a number with no currency right after an amount label: "amount due: 4,800.00";
- an amount that goes on after the part that parses: more digits behind a separator ("$4;800.00", "$400, 000.00",
  "USD 4|800.00"), a multiplier word ("$400 thousand", "$2 million", "$5 k", "5 thousand dollars") or HTML markup
  ("$4<b>,800.00</b>", "$499<!-- -->000.00").

A number is never cut down to the part that happens to parse: a wrong, smaller amount could be paid without a
person, a missing one cannot. A line break ends a number ("$480.00" at the end of a line is read whatever the next
line starts with), except after an amount with no decimals when the next line starts with a group of three digits
("$4" and then "800.00"): that can be one number wrapped, so it is not read.

The text is read in one pass: the numbers are found first, then each is checked for a currency before or after it,
in a window of a few characters. The time taken grows in step with the length of the text; tests/test_regex_time.py
and tests/test_money.py time it on 20,000 and 100,000 characters of digits, separators and padding.
"""
from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from decimal import Decimal
from typing import NamedTuple

_READ = {"USD": "USD", "EUR": "EUR", "GBP": "GBP", "$": "USD", "€": "EUR", "£": "GBP"}
#: currencies that are recognised but not handled. Codes count in capitals only: "try 500 units" is not money.
_CODE = (r"USD|EUR|GBP|(?-i:CHF|CAD|AUD|NZD|JPY|CNY|RMB|HKD|SGD|INR|SEK|NOK|DKK|PLN|CZK|HUF|RON|TRY|ILS|AED|SAR|ZAR"
         r"|BRL|MXN|KRW|THB|RUB|UAH)")
_SIGN = r"[$€£¥₹₽₩₺₪฿₫₴₦₱]"
#: only after a number. "40 pounds of steel" is a weight.
_WORD = (r"(?:(?:US|U\.S\.|Canadian|Australian|Swiss)\s)?(?:dollars?|bucks?|euros?|pounds?(?!\s+of\b)|quid|francs?|yen"
         r"|yuan|rupees?|kron[aeo]r?|zloty|rand|won)")
#: digit groups joined by single separators, so that "1 250.00" and "1.250,00" are seen whole and then refused. Any
#: white space joins except a line break: "$480.00" at the end of a line is not part of "30 days" on the next
_NUMBER = r"\d+(?:(?:[.,'’]|[^\S\n])\d+)*"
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
    rf"[.,;:*|/\\'’\"][^\S\n]*(?:\n[^\S\n]*)?\d|[^\S\n]{{2,}}\d|[^\S\n]*{_MULTIPLIER}"
    r"|[^\S\n]*(?:<[A-Za-z/!]|&#?\w+;)"
    # a credit or a debit ("$480.00 CR"), a unit price ("$48.00 each", "$48.00/unit", "$48.00 x 10") or a range
    # ("$100.00 to 400.00", "$100.00 - $400.00"): not the amount to pay
    r"|[^\S\n]*(?:(?-i:CR|DR)(?![A-Za-z])|(?-i:Cr|Dr)\.|credit\b|debit\b|each\b|ea\b|apiece\b|per\b|/[^\S\n]*[A-Za-z]"
    r"|[x×][^\S\n]*\d|(?:to\b|[-−–—])[^\S\n]*[$€£]?\d)", re.I)
#: a count before the amount: "10 x $48.00" is a unit price
_TIMES_BEFORE = re.compile(r"\d[^\S\n]*[x×*][^\S\n]*\Z", re.I)
#: an amount with no decimals, then a line break and a group of three digits: perhaps one number, wrapped
_WRAPPED = re.compile(r"[^\S\n]*\n[^\S\n]*\d{3}(?!\d)")
#: a number with no currency right after a label. After the weaker labels it must look like money (4,800 or 12.50),
#: so that "a total of 40 units", "Total: 2.5 kg" and "refund of 2 items" are left alone.
_LABELLED = re.compile(
    rf"\b(?:(?:amount|total|balance)\s+(?:due|payable|owed|outstanding)|(?:grand|invoice)\s+total)\s*(?:(?:is|of|:)\s*)?(?P<any>\d)"
    rf"|\b(?:total|balance|refund|charged(?:\s+me)?|paid)\s*(?:(?:is|of|:)\s*)?(?P<money>\d{{1,3}}(?:[.,]\d{{3}})+(?:[.,]\d{{2}})?(?!\d)|\d+[.,]\d{{2}}(?!\d))", re.I)
_READABLE = re.compile(r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{2})?")
#: what may stand directly before and after an amount; a letter, a minus or an invisible character may not
_BEFORE = "([{<>\"'“‘*:=|"
_AFTER = ".,;:!?)]}>\"'”’*/|"


#: every ISO 4217 code in use, and RMB. Only for the check below: a code right next to an amount that already has
#: its currency. On its own a code outside _CODE is still not recognised as money ("TOP 10" is not ten pa'anga).
_ISO = frozenset("""AED AFN ALL AMD ANG AOA ARS AUD AWG AZN BAM BBD BDT BGN BHD BIF BMD BND BOB BRL BSD BTN BWP BYN BZD
CAD CDF CHF CLP CNY COP CRC CUP CVE CZK DJF DKK DOP DZD EGP ERN ETB EUR FJD FKP GBP GEL GHS GIP GMD GNF GTQ GYD HKD
HNL HTG HUF IDR ILS INR IQD IRR ISK JMD JOD JPY KES KGS KHR KMF KPW KRW KWD KYD KZT LAK LBP LKR LRD LSL LYD MAD MDL
MGA MKD MMK MNT MOP MRU MUR MVR MWK MXN MYR MZN NAD NGN NIO NOK NPR NZD OMR PAB PEN PGK PHP PKR PLN PYG QAR RMB RON
RSD RUB RWF SAR SBD SCR SDG SEK SGD SHP SLE SLL SOS SRD SSP STN SVC SYP SZL THB TJS TMT TND TOP TRY TTD TWD TZS UAH
UGX USD UYU UZS VES VND VUV WST XAF XCD XOF XPF YER ZAR ZMW ZWL""".split())
#: codes that are also everyday words: next to an amount they count in capitals only ("$480.00 all in")
_ALSO_WORDS = frozenset("ALL ANG BAM BOB COP CUP DOP GEL LAK MAD MOP MUR PAB PEN PHP RON SOS TOP TRY YER".split())
_PLACE = (r"(?:Canadian|Australian|Mexican|New[ \u00a0]Zealand|Singapore(?:an)?|Hong[ \u00a0]Kong|Taiwan(?:ese)?|Jamaican"
          r"|Bahamian|Barbadian|Belize(?:an)?|Bermudian|Brunei|Cayman|Fijian|Guyanese|Liberian|Namibian|Surinamese"
          r"|Trinidad(?:ian)?|Argentine|Chilean|Colombian|Cuban|Dominican|Philippine|Uruguayan|Swiss|Brazilian)")
_MONEY_WORD = (r"(?:dollars?|bucks?|euros?|pounds?(?![ \u00a0]of\b)(?:[ \u00a0]sterling)?|sterling|quid|francs?|yen|yuan"
               r"|renminbi|rupees?|pesos?|reais|rand|kron[aeo]r?|zloty|baht|dirhams?|riyals?|shekels?|lira|rubles?|roubles?")
#: "won" is a currency right after an amount ("$480.00 won") and a verb anywhere else on the line
_MONEY_WORD_AFTER = _MONEY_WORD + "|won)"
_MONEY_WORD += ")"
#: short forms of a country in front of or behind a dollar amount: "CA $480.00", "$480.00 CDN"
_SHORT = r"(?:CA|CAN|CDN|AU|AUS|NZ|HK|MX|SG|NT|TW)"
#: a second currency right before the currency sign or code of an amount: "CAD $480.00", "Canadian $480.00"
_MARK_BEFORE = re.compile(
    rf"(?:(?<![A-Za-z])(?:(?P<us>US|U\.S\.)|(?P<place>{_PLACE}(?:[ \u00a0]dollars?)?|{_SHORT})"
    rf"|(?P<code>[A-Za-z]{{3}}))|(?P<sign>{_SIGN}))[)\]]?[ \u00a0\t]{{0,2}}\Z", re.I)
#: a second currency right after the number: "$480.00 CAD", "$480.00 (CAD)", "$480.00 in AUD", "$480.00 pesos"
_MARK_AFTER = re.compile(
    rf"[ \u00a0\t]{{0,2}}[(\[]?(?:in[ \u00a0])?(?:(?P<word>(?:(?P<us>US|U\.S\.)[ \u00a0])?(?:(?P<place>{_PLACE})[ \u00a0])?"
    rf"(?P<unit>{_MONEY_WORD_AFTER})|(?P<bare>{_PLACE})|(?P<short>{_SHORT}))(?![A-Za-z])|(?P<code>[A-Za-z]{{3}})(?![A-Za-z])"
    rf"|(?P<sign>{_SIGN}))", re.I)
#: any currency marker, wherever it stands. A dollar amount is read as USD only when no other currency is named on
#: its line or on the next one ("$480.00, payable in Canadian dollars", "$480.00" and below it "All amounts in MXN").
#: The short forms are left out here: "CA" two words on is California.
_ANY_MARK = re.compile(
    rf"(?<![A-Za-z])(?:(?P<word>(?:(?P<us>US|U\.S\.)[ \u00a0])?(?:(?P<place>{_PLACE})[ \u00a0])?(?P<unit>{_MONEY_WORD})"
    rf"|(?P<bare>{_PLACE}))|(?P<code>[A-Za-z]{{3}}))(?![A-Za-z])|(?P<sign>{_SIGN})", re.I)
_WORD_CURRENCY = {"dollar": "USD", "buck": "USD", "euro": "EUR", "pound": "GBP", "sterling": "GBP", "quid": "GBP"}
#: figures given in thousands or millions: "(all figures in thousands)", "in $000s", "(000s)"
_SCALE = re.compile(
    r"\bin\s+(?:(?:USD|EUR|GBP|US\s?dollars?|dollars?|euros?|pounds?|[$€£])\s*)?(?:thousands?|millions?|billions?|'?000s?)"
    r"(?![\w.,]*\d)|\(\s*[$€£]?\s*'?000s?\s*\)|[$€£]\s?'?000s?\b(?![.,]?\d)", re.I)


def in_thousands(text: str) -> bool:
    """True when the text says its figures are in thousands or millions: no amount in it is the amount to pay."""
    return _SCALE.search(text) is not None


def _named(m: re.Match) -> str | None:
    """The currency a marker next to an amount names: a code, "other", or None when it names none."""
    groups = m.groupdict()
    if groups.get("code"):
        code = groups["code"]
        upper = code.upper()
        if upper not in _ISO or (upper in _ALSO_WORDS and not code.isupper()):
            return None                             # an ordinary word: "the", "for", "Ron", "all"
        return upper
    if groups.get("short"):
        return None if groups["short"] == "can" else "other"    # "$480.00 can be paid by card"
    if groups.get("sign"):
        return _READ.get(groups["sign"], "other")
    if groups.get("place") or groups.get("bare"):
        return "other"
    if groups.get("us"):
        return "USD"
    unit = (groups.get("unit") or "").lower().replace("\u00a0", " ")
    return next((cur for word, cur in _WORD_CURRENCY.items() if unit.startswith(word)), "other")


def _second_currency(text: str, start: int, end: int, currency: str | None) -> bool:
    """True when a currency other than the one read stands right before the mark at start or right after end."""
    before = _MARK_BEFORE.search(text, max(start - 24, 0), start)
    after = _MARK_AFTER.match(text, end)
    return any(m is not None and _named(m) not in (None, currency) for m in (before, after))


class _Nearby:
    """Where the text names a currency other than USD, found once, so that each dollar amount is checked without
    reading the text again: is one of them on the amount's line or on the next?"""

    def __init__(self, text: str):
        self.text = text
        self.marks: list[int] | None = None
        self.breaks: list[int] = []

    def other_currency(self, start: int) -> bool:
        if self.marks is None:
            self.marks = [m.start() for m in _ANY_MARK.finditer(self.text) if _named(m) not in (None, "USD")]
            self.breaks = [m.start() for m in re.finditer("\n", self.text)]
        if not self.marks:
            return False
        line = bisect_right(self.breaks, start)
        first = self.breaks[line - 1] + 1 if line else 0
        last = self.breaks[line + 1] if line + 1 < len(self.breaks) else len(self.text)
        i = bisect_left(self.marks, first)
        return i < len(self.marks) and self.marks[i] < last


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
               and not _GOES_ON.match(text, end)
               and not ("." not in number and _WRAPPED.match(text, end)))
    return Mention(start, text[start:end], Decimal(number.replace(",", "")) if certain else None, currency)


def mentions(text: str) -> list[Mention]:
    """Every amount of money in the text, in order."""
    found, ends = [], {}
    nearby = _Nearby(text)
    free_until = -1          # end of the last number that could take a currency standing after it
    for run in _RUN.finditer(text):
        start, end = run.span()
        ends[start] = end
        prefix = _PREFIX.search(text, max(start - 12, 0), start)
        glued = bool(start and _GLUED.match(text, start - 1))
        if prefix:
            # "480 EUR 2 items": the currency could belong to either number, so the amount is not read
            taken = free_until >= 0 and text[free_until:prefix.start()] in ("", " ", "\u00a0")
            plain = (len(prefix["gap"]) <= 1 and not prefix["minus"] and not taken
                     and not _TIMES_BEFORE.search(text, max(prefix.start() - 8, 0), prefix.start())
                     and not _second_currency(text, prefix.start(), end, _READ.get(prefix["mark"].upper()))
                     and not (prefix["mark"] == "$" and nearby.other_currency(prefix.start())))
            found.append(_mention(text, prefix.start(), end, run.group(0), prefix["mark"], plain))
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
