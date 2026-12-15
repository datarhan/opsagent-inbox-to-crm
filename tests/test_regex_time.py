"""No pattern in the package may take more than linear time on a padded email (a paste could freeze the page)."""
import importlib
import pkgutil
import re
import time

import pytest
from conftest import make_email

import opsagent
from opsagent import guard, money, pipeline, textnorm
from opsagent.providers.scripted import ScriptedProvider

PAD = 20_000


def _patterns():
    for info in pkgutil.walk_packages(opsagent.__path__, "opsagent."):
        if info.name.endswith("__main__"):
            continue
        module = importlib.import_module(info.name)
        for name, value in vars(module).items():
            values = value if isinstance(value, (tuple, list)) else (value,)
            for i, item in enumerate(v for pair in values for v in (pair if isinstance(pair, tuple) else (pair,))):
                if isinstance(item, re.Pattern):
                    yield pytest.param(item, id=f"{info.name}.{name}[{i}]")


#: patterns the code only ever tries at one known position (pattern.match(text, end_of_a_number)). An unanchored
#: search with them is quadratic by nature (white space, then something), so they are timed the way they are used.
AT_ONE_POSITION = {id(p) for p in (money._GOES_ON, money._WRAPPED, money._SUFFIX, money._MARK_AFTER)}
#: tried only on the few characters before a number: pattern.search(text, start - 24, start)
IN_A_WINDOW = {id(p): 24 for p in (money._MARK_BEFORE, money._PREFIX, money._TIMES_BEFORE)}


@pytest.mark.parametrize("pattern", list({id(p.values[0]): p for p in _patterns()}.values()))
def test_every_module_level_pattern_is_quick_on_20000_spaces_tabs_and_newlines(pattern):
    """Each literal word of the pattern, then a long run of whitespace, then a letter that fits nothing."""
    words = sorted(set(re.findall(r"[A-Za-z]{2,}", pattern.pattern)))[:60] + ["$5.00,", "5", "<a", "<!--"]
    anchored = id(pattern) in AT_ONE_POSITION
    started = time.perf_counter()
    for filler in (" ", "\t", "\n", " \n", "\u00a0"):
        pad = filler * (PAD // len(filler))
        if not anchored and id(pattern) not in IN_A_WINDOW:
            pattern.search("".join(f"{word}{pad[:PAD // len(words)]}" for word in words) + "x")
        for word in words[:8]:
            for text in (f"{word}{pad}x", f"{word} date{pad}x", f"{pad}{word}"):
                if anchored:
                    pattern.match(text)
                    pattern.match(text, len(word))
                elif id(pattern) in IN_A_WINDOW:
                    for end in range(len(word), len(text), 97):
                        pattern.search(text, max(end - IN_A_WINDOW[id(pattern)], 0), end)
                else:
                    pattern.search(text)
    assert time.perf_counter() - started < 2.0, pattern.pattern[:80]


def test_the_patterns_were_found():
    assert len(list(_patterns())) >= 25


@pytest.mark.parametrize("filler", [" ", "\t", "\n"])
def test_an_email_padded_with_whitespace_after_due_is_decided_quickly(filler):
    """Was 10.8 s at 1,600 spaces and hours at the page's limit: three adjacent \\s* groups in the date pattern."""
    body = ("Invoice INV-1234, amount due $480.00, payment due" + filler * 19_000
            + "x\n\nRegards,\nAnn\nAldergate Steel")
    email = make_email(body, subject="Invoice INV-1234", sender="Ann <ann@aldergatesteel.example>")
    started = time.perf_counter()
    pipeline.decide(email, ScriptedProvider(), pipeline.CallStats())
    assert time.perf_counter() - started < 1.0


@pytest.mark.parametrize("text", [
    "amount due" + " " * 19_000 + "x", "total" + "\t" * 19_000 + "x", "$5.00," + " " * 19_000 + "x",
    "$5.00;" + "\t" * 19_000 + "x", "refund of $5.00" + " " * 19_000 + "k", "5" + " " * 19_000 + "dollars x",
    "amount due " * 1_800, "$5.00 " + "CAD " * 4_000,
])
def test_the_money_parser_is_linear_on_padding(text):
    started = time.perf_counter()
    money.mentions(text)
    assert time.perf_counter() - started < 0.25
