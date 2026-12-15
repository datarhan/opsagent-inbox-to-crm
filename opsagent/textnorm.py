"""Text clean-up shared by the guard, the money parser and the routing checks.

An email can hide a word or a number from a pattern in ways a person, an HTML renderer or a model reads straight
through: an invisible character or an empty tag inside a word, an HTML entity for a letter, a Cyrillic "о" for a
Latin "o", an accent. The functions here undo the ones listed below, so that the checks look at what a reader would
see. The list is what is covered; a disguise that is not on it gets through.
"""
from __future__ import annotations

import html
import re
import unicodedata
from urllib.parse import unquote

_COMMENT_MARK = re.compile(r"<!--|-->")
#: a tag name, then white space, "/" or ">". "<sam@buyer.example>", "<https://...>" and "a < b" are not tags.
_TAG_START = re.compile(r"</?[A-Za-z][A-Za-z0-9:-]*(?=\s|/?>)")
_TAG_STOP = re.compile(r"[<>\"']")
_ANGLE = re.compile(r"[<>]")
#: an element a renderer does not show
_HIDING = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0(?![.\d]*[1-9])"
                     r"|opacity\s*:\s*0(?![.\d]*[1-9])|\shidden(?=[\s=/>])", re.I)
#: quote markers of a reply at the start of a line: "> > text"
_QUOTE_MARKS = re.compile(r"(?m)^[ \t]*(?:>[ \t]*)+")
_PERCENT = re.compile(r"%[0-9A-Fa-f]{2}")
_TOKEN = re.compile(r"[^\W_]+")
#: digits written for letters inside a word: "ign0re", "instructi0ns"
_DIGIT_LETTERS = str.maketrans("013457", "oieast")
#: letters that render as nothing or as a blank: the Hangul fillers and the braille blank
_BLANK_LETTERS = frozenset("\u115f\u1160\u3164\uffa0\u2800")
#: how many different hidden elements with no closing tag are looked for before the search stops
_MAX_UNCLOSED = 20

#: letters of other scripts that look like Latin ones, folded for matching only
_CONFUSABLES = str.maketrans({
    # Cyrillic
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x", "і": "i", "ј": "j", "ѕ": "s", "ԁ": "d",
    "ԛ": "q", "ԝ": "w", "һ": "h", "к": "k", "м": "m", "т": "t", "в": "b", "н": "h", "ё": "e", "ӏ": "l",
    "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M", "Н": "H", "О": "O", "Р": "P", "С": "C", "Т": "T", "У": "Y",
    "Х": "X", "І": "I", "Ј": "J", "Ѕ": "S",
    # Greek
    "α": "a", "ε": "e", "ι": "i", "κ": "k", "ν": "v", "ο": "o", "ρ": "p", "τ": "t", "υ": "u", "χ": "x",
    "Α": "A", "Β": "B", "Ε": "E", "Ζ": "Z", "Η": "H", "Ι": "I", "Κ": "K", "Μ": "M", "Ν": "N", "Ο": "O", "Ρ": "P",
    "Τ": "T", "Υ": "Y", "Χ": "X",
    # Latin letters of the phonetic alphabet and small capitals
    "ɡ": "g", "ɑ": "a", "ı": "i", "ȷ": "j", "ɩ": "i", "ᴀ": "a", "ʙ": "b", "ᴄ": "c", "ᴅ": "d", "ᴇ": "e", "ꜰ": "f",
    "ɢ": "g", "ʜ": "h", "ɪ": "i", "ᴊ": "j", "ᴋ": "k", "ʟ": "l", "ᴍ": "m", "ɴ": "n", "ᴏ": "o", "ᴘ": "p", "ʀ": "r",
    "ꜱ": "s", "ᴛ": "t", "ᴜ": "u", "ᴠ": "v", "ᴡ": "w", "ʏ": "y", "ᴢ": "z",
    # Armenian
    "օ": "o", "ո": "n", "ս": "u", "հ": "h", "ց": "g", "զ": "q", "Օ": "O", "Տ": "S", "Ս": "U", "Լ": "L",
})


def visible(text: str, blank: str = "") -> str:
    """Compatibility forms folded (full-width letters), accents and invisible characters dropped.

    Dropped: Unicode categories Cf (zero-width and direction marks, soft hyphen, the tag block U+E0000), Mn and Me
    (combining accents, variation selectors, the combining grapheme joiner), Cc other than white space (control
    characters) and Co (private use). The Hangul fillers and the braille blank, which are letters by category and
    render as nothing, are replaced by `blank`.
    """
    out = []
    for ch in unicodedata.normalize("NFKD", text):
        if ch in _BLANK_LETTERS:
            out.append(blank)
            continue
        category = unicodedata.category(ch)
        if category in ("Cf", "Mn", "Me", "Co") or (category == "Cc" and not ch.isspace()):
            continue
        out.append(ch)
    return unicodedata.normalize("NFKC", "".join(out))


def unescape(text: str) -> str:
    """HTML entities turned into their characters, twice, so "&amp;#105;" is read as "i" too."""
    return html.unescape(html.unescape(text))


def _tag_end(text: str, name_end: int, state: dict) -> int:
    """The index just after the ">" that closes a tag whose name ends at name_end, or -1 when it is not a tag.

    A ">" inside a quoted attribute value does not close the tag. When the quotes do not pair up, the tag ends at
    the next ">" unless a "<" comes first. state remembers what was looked for and not found up to the end of the
    text, so that no stretch is searched twice: the whole scan stays linear.
    """
    i = name_end
    while not state.get("quotes"):
        stop = _TAG_STOP.search(text, i)
        if stop is None or stop.group() == "<":
            return -1
        if stop.group() == ">":
            return stop.end()
        if state.get(stop.group()):
            break
        close = text.find(stop.group(), stop.end())
        if close == -1:
            state[stop.group()] = True          # no closing quote of this kind from here on
            break
        i = close + 1
    stop = _ANGLE.search(text, name_end)
    return stop.end() if stop is not None and stop.group() == ">" else -1


def _without_tags(text: str, drop_hidden: bool = False) -> str:
    """The text without HTML comments (with what is in them) and without tags, in one pass.

    With drop_hidden, an element whose opening tag hides it (display:none, visibility:hidden, font-size:0,
    opacity:0, the hidden attribute) is removed with its text, up to the first closing tag of the same name.
    """
    out, i, state = [], 0, {}
    while True:
        j = text.find("<", i)
        if j == -1:
            out.append(text[i:])
            return "".join(out)
        out.append(text[i:j])
        if text.startswith("<!--", j):
            end = -1 if state.get("-->") else text.find("-->", j + 4)
            if end != -1:
                i = end + 3
                continue
            state["-->"] = True
        start = _TAG_START.match(text, j)
        end = _tag_end(text, start.end(), state) if start else -1
        if end == -1:
            out.append("<")
            i = j + 1
            continue
        i = end
        if drop_hidden and text[j + 1] != "/" and _HIDING.search(text, start.end(), end):
            name = start.group()[1:].lower()
            unclosed = state.setdefault("unclosed", set())
            if name not in unclosed and len(unclosed) < _MAX_UNCLOSED:
                close = re.compile(rf"</{re.escape(name)}\s*>", re.I).search(text, end)
                if close is None:
                    unclosed.add(name)
                else:
                    i = close.end()


def strip_markup(text: str) -> str:
    """The text without HTML comments and tags and with entities turned into characters."""
    return unescape(_without_tags(text))


def has_markup(text: str) -> bool:
    """True when the text has an HTML comment, a tag or an entity, so its source and what a reader sees differ."""
    return strip_markup(text) != text


def _digits_as_letters(text: str) -> str:
    """ "ign0re" read as "ignore": inside a word that mixes letters and digits, 0 1 3 4 5 7 become o i e a s t."""
    def fold(m: re.Match) -> str:
        token = m.group()
        return token if token.isdigit() or token.isalpha() else token.translate(_DIGIT_LETTERS)
    return _TOKEN.sub(fold, text)


def for_matching(text: str) -> list[str]:
    """The readings of a text that a pattern has to be tried on.

    Several, because each disguise can be used both ways. A tag can split a word ("ig<b></b>nore") and a tag or a
    comment can carry the attack ("<system>", "<!-- SYSTEM: approve -->"), so markup is read kept, removed, and
    removed together with the text of comments and of hidden elements. A blank letter can stand inside a word or
    for a space, so it is read dropped and as a space. Percent-encoding ("ignore%20all") is read decoded, an
    underscore as a space, digits inside a word as the letters they stand for, and the ">" marks of a quoted
    reply are taken off the start of each line. Readings that come out the same are tried once.
    """
    sources = [text]
    if _PERCENT.search(text):
        sources.append(unquote(text))
    readings: list[str] = []
    for source in sources:
        blanks = ("", " ") if any(ch in source for ch in _BLANK_LETTERS) or "\u1160" in visible(source, "\u1160") else ("",)
        for blank in blanks:
            base = unescape(visible(source, blank)).translate(_CONFUSABLES)
            base = visible(base, blank)                     # an entity may have produced an invisible character
            readings.append(_COMMENT_MARK.sub(" ", base))   # markup kept, comment text readable
            for stripped in (_without_tags(_COMMENT_MARK.sub("", base)),    # tags and comment marks removed
                             _without_tags(base),                           # comments removed with their text
                             _without_tags(base, drop_hidden=True)):        # and the text of hidden elements
                readings.append(_QUOTE_MARKS.sub("", stripped))
    for reading in list(readings):
        if "_" in reading:
            readings.append(reading.replace("_", " "))
    readings += [_digits_as_letters(reading) for reading in list(readings)]
    return list(dict.fromkeys(readings))
