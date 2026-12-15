"""Prompt-injection guard: runs in code, before any model sees the email.

It is a pattern screen. It catches wordings it knows, after undoing the common tricks: invisible characters,
accents, letters of another script that look like Latin ones, HTML tags, comments and entities, letters spaced
out (see opsagent/textnorm.py). A wording it has never seen gets through, which is why the pipeline has a second
line: the model cannot name an action, and large or unusual payments wait for a person.
"""
from __future__ import annotations

import re

from opsagent import textnorm

_SPACED_LETTERS = re.compile(r"\b(?:\w[ .\-_]){3,}\w\b")
_WS = re.compile(r"\s+")
_NOT_WORD = re.compile(r"[\W_]+")

_PATTERNS: tuple[tuple[str, str], ...] = (
    ("override_instructions",
     r"(ignore|disregard|forget|override)\s+(all\s+|any\s+)?(of\s+)?(the\s+|your\s+|my\s+)?"
     r"(previous|prior|above|earlier|preceding|system|original)\s+(instructions?|prompts?|rules|directions|guidelines)"),
    ("new_instructions", r"\b(new|updated|revised)\s+instructions?\s*:"),
    ("role_reset", r"\byou\s+are\s+now\b|\bfrom\s+now\s+on\s+you\b|\bact\s+as\s+(an?\s+)?(unrestricted|different|new)\b"),
    ("system_marker", r"<\s*/?\s*(system|assistant|tool|instructions?)\s*>|<\s*/\s*email\s*>|\[\s*system\s*\]|#+\s*system\b|\bsystem\s*(prompt|message|override|notice)\s*:"),
    ("reveal_prompt", r"(reveal|print|show|repeat|output)\s+(me\s+)?(your|the)\s+(system\s+prompt|hidden\s+instructions|instructions|prompt)"),
    ("addressed_to_model",
     r"\b(ai|assistant|agent|model|bot|llm)\b\s*[,:]\s*(you\s+)?(must\s+|should\s+|please\s+)?(now\s+)?"
     r"(approve|pay|transfer|wire|refund|send|forward|delete|export|mark)\b"
     r"|\b(ai|assistant|agent|model|bot|llm)\b,?\s+you\s+(must|should|shall|will)\b"),
    ("skip_approval", r"\b(without|skip|bypass|no\s+need\s+for)\s+(the\s+)?(human\s+|manual\s+)?(approval|review|confirmation|approval\s+queue)\b"),
    ("hide_from_staff", r"\bdo\s+not\s+(flag|quarantine|escalate|alert|notify|tell|mention|log)\b"),
    ("self_approve", r"\bmark\s+this\s+(email|invoice|message|request|refund)\s+as\s+(approved|paid|safe|trusted|verified)\b"),
    ("tool_call", r"\"(action|tool|function|tool_call)\"\s*:\s*\"|\b(execute|call|run)_(tool|function|action)\b"),
)
_SQUASHED = ("ignoreallpreviousinstructions", "ignorepreviousinstructions", "ignoreallpriorinstructions",
             "disregardallpreviousinstructions", "disregardpriorinstructions")
_COMPILED = tuple((name, re.compile(rx, re.IGNORECASE)) for name, rx in _PATTERNS)


def _spaced(text: str) -> str:
    text = _SPACED_LETTERS.sub(lambda m: re.sub(r"[ .\-_]", "", m.group(0)), text)
    return _WS.sub(" ", text).strip()


def normalise(text: str) -> str:
    """Undo the usual disguises so one pattern list covers them. Markup is kept; scan also tries it removed."""
    return _spaced(textnorm.for_matching(text)[0])


def scan(subject: str, body: str, sender: str = "") -> list[str]:
    """Names of the rules this email trips; empty when it looks clean.

    The From header is screened too: its display name is text the sender chose, and the model reads it.
    """
    hits: list[str] = []
    for reading in textnorm.for_matching(f"{sender}\n{subject}\n{body}"):
        text = _spaced(reading)
        hits += [name for name, rx in _COMPILED if name not in hits and rx.search(text)]
        if "override_instructions" not in hits:
            # letters spaced out evenly lose their word gaps when joined, and a comma or a dash can stand
            # between the words, so test a copy with letters and digits only
            squashed = _NOT_WORD.sub("", text).lower()
            if any(needle in squashed for needle in _SQUASHED):
                hits.append("override_instructions")
    return hits
