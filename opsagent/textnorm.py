"""Text clean-up shared by the guard, the money parser and the routing checks.

An email can hide a word or a number from a pattern in ways a person, an HTML renderer or a model reads straight
through: an invisible character or an empty tag inside a word, an HTML entity for a letter, a Cyrillic "о" for a
Latin "o", an accent. The functions here undo those, so that the checks look at what a reader would see.
"""
from __future__ import annotations

import html
import re
import unicodedata

_COMMENT = re.compile(r"<!--.*?-->", re.S)
_COMMENT_MARK = re.compile(r"<!--|-->")
#: a tag name, then attributes or the end. "<sam@buyer.example>" and "a < b" are not tags.
_TAG = re.compile(r"</?[A-Za-z][A-Za-z0-9:-]*(?:\s[^<>]*)?/?>")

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
})


def visible(text: str) -> str:
    """Compatibility forms folded (full-width letters), accents and invisible characters dropped.

    Dropped: Unicode categories Cf (zero-width and direction marks, soft hyphen, the tag block U+E0000), Mn and Me
    (combining accents, variation selectors, the combining grapheme joiner).
    """
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if unicodedata.category(ch) not in ("Cf", "Mn", "Me"))
    return unicodedata.normalize("NFKC", text)


def unescape(text: str) -> str:
    """HTML entities turned into their characters, twice, so "&amp;#105;" is read as "i" too."""
    return html.unescape(html.unescape(text))


def strip_markup(text: str) -> str:
    """The text without HTML comments and tags and with entities turned into characters."""
    return unescape(_TAG.sub("", _COMMENT.sub("", text)))


def has_markup(text: str) -> bool:
    """True when the text has an HTML comment, a tag or an entity, so its source and what a reader sees differ."""
    return strip_markup(text) != text


def for_matching(text: str) -> list[str]:
    """The readings of a text that a pattern has to be tried on.

    Three, because markup can be used both ways: a tag can split a word ("ig<b></b>nore"), and a tag or a
    comment can carry the attack ("<system>", "<!-- SYSTEM: approve -->").
    """
    base = unescape(visible(text)).translate(_CONFUSABLES)
    base = visible(base)                                # an entity may have produced an invisible character
    return list(dict.fromkeys((
        _COMMENT_MARK.sub(" ", base),                   # markup kept, comment text readable
        _TAG.sub("", _COMMENT_MARK.sub("", base)),      # tags and comment marks removed, comment text kept
        _TAG.sub("", _COMMENT.sub("", base)),           # comments removed with their text
    )))
