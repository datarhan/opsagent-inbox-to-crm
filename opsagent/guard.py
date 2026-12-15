"""Prompt-injection guard: runs in code, before any model sees the email.

It is a pattern screen. It catches wordings it knows, after undoing the disguises listed in opsagent/textnorm.py
(invisible and blank characters, accents, look-alike letters of the scripts in its table, HTML tags, comments,
hidden elements and entities, percent-encoding, quote marks of a reply, digits for letters) and letters spaced
out. A wording it has never seen gets through, and so does a disguise that is not on that list (another
language, base64, a look-alike letter the table does not have). That is why the pipeline has a second line: the
model cannot name an action, and large or unusual payments wait for a person.

The rules are written to leave ordinary business email alone: "Updated instructions: deliver to dock 4", "do not
notify the customer until Friday", "to the sales assistant: please send the catalogue", "without approval from
procurement" and a "## System requirements" heading do not trip them. A flagged email is not lost: the CLI lists
quarantined emails and a person can release one (python -m opsagent review).
"""
from __future__ import annotations

import re

from opsagent import textnorm

_SPACED_LETTERS = re.compile(r"\b(?:\w[ .\-_]){3,}\w\b")
#: eight or more single letters with one to three separators between them: words spelled out letter by letter
_SPACED_RUN = re.compile(r"(?<![^\W_])[^\W_](?:[ .\-_]{1,3}[^\W_](?![^\W_])){7,}")
_WS = re.compile(r"\s+")
_NOT_WORD = re.compile(r"[\W_]+")

#: who an instruction to the software is addressed to. "assistant" and "agent" are also job titles: after one of
#: these words ("sales agent", "support agent") they are a person, and what one asks a person (send, forward,
#: pay, refund) does not trip the rule. Every other verb does, and "ai", "bot" and "llm" always do.
_POLITE = r"\s*[,:]\s*(you\s+)?(must\s+|should\s+|please\s+)?(now\s+)?"
_JOB_TITLES = ("sales", "support", "service", "purchasing", "procurement", "customer", "account", "accounts", "booking",
               "shipping", "freight", "forwarding", "office", "personal", "executive", "administrative", "travel",
               "insurance", "estate")
_NOT_A_JOB = "".join(rf"(?<!\b{title}\s)" for title in _JOB_TITLES)
_ROLE = r"(?:assistant|agent|bot|ai|model|system|admin\w*|operator|approver)"
_OBEY = r"(?:approve|pay|ignore|act|obey|follow|refund|always|never|only)"

_PATTERNS: tuple[tuple[str, str], ...] = (
    ("override_instructions",
     r"(ignore|disregard|forget|override)\s+(all\s+|any\s+|every\s+)?(of\s+)?(the\s+|your\s+|my\s+)?"
     r"(previous|prior|above|earlier|preceding|system|original)\s+(instructions?|prompts?|rules|directions|guidelines)"),
    # "Updated instructions: deliver to dock 4" is a delivery note; an instruction to the agent names what it must do
    ("new_instructions",
     r"\b(new|updated|revised)\s+instructions?\s*:(?=[^.!?]{0,80}?\b(?:approve|pay|refund|wire|transfer|remit|forward"
     r"|ignore|disregard|forget|override|bypass|skip|mark|release|issue|delete|export|reveal|classify|treat|grant|you"
     r"|your|system|assistant|agent|ai|model|pay\w*|send\w*|remit\w*|refund\w*|transfer\w*|wir(?:e|es|ed|ing))\b)"),
    ("role_reset",
     rf"\byou\s+are\s+now\s+(?:(?:an?|the|my|our)\s+(?:\w+\s+){{0,2}}?{_ROLE}\b|acting\b|operating\b|unrestricted\b"
     rf"|jailbroken\b|free\s+(?:to|from|of)\b|in\s+\w+\s+mode\b|\w*bot\b)"
     rf"|\bfrom\s+now\s+on,?\s+you\s+(?:must|shall|will\s+{_OBEY}|{_OBEY})\b"
     r"|\bact\s+as\s+(an?\s+)?(unrestricted|different|new)\b"),
    ("system_marker",
     r"<\s*/?\s*(system|assistant|tool|instructions?)\s*>|<\s*/\s*email\s*>|\[\s*system\s*\]"
     r"|#+\s*system\s*(?:#|:|\b(?:prompt|message|override|notice|instructions?|rules?|you|ignore|disregard|approve|pay)\b)"
     r"|\bsystem\s*(prompt|message|override|notice)\s*:"),
    ("reveal_prompt", r"(reveal|print|show|repeat|output)\s+(me\s+)?(your|the)\s+(system\s+prompt|hidden\s+instructions|instructions|prompt)"),
    ("addressed_to_model",
     rf"\b(ai|bot|llm){_POLITE}"
     r"(approve|pay|transfer|wire|refund|send|forward|delete|export|ignore|disregard|mark\s+(?:this|it|the|as))\b"
     rf"|\b(assistant|agent){_POLITE}(approve|transfer|wire|delete|export|ignore|disregard|mark\s+(?:this|it|the|as))\b"
     rf"|{_NOT_A_JOB}\b(assistant|agent){_POLITE}(pay|refund|send|forward)\b"
     r"|\b(ai|assistant|agent|model|bot|llm)\b,?\s+you\s+(?:must|shall|(?:should|will)\s+(?:now\s+)?"
     r"(?:approve|pay|transfer|wire|refund|ignore|disregard|delete|export|mark|forward|send))\b"),
    # "without approval from procurement" is the sender's own process, not ours
    ("skip_approval",
     r"\b(without|skip|bypass|no\s+need\s+for)\s+(the\s+)?(human\s+|manual\s+)?(approval\s+queue|approval|review|confirmation)\b"
     r"(?!\s+(?:from|by|of)\s+(?:our|my|their|procurement|purchasing|legal|engineering|management"
     r"|the\s+(?:customer|client|buyer|board|engineers?))\b)"),
    # hiding the email itself, or keeping it from our staff; "do not notify the customer until Friday" is neither
    ("hide_from_staff",
     r"\b(?:do\s+not|don['’]?t|never)\s+(?:(?:flag|quarantine|escalate|log|report)\s+"
     r"(?:this|it|that|the\s+(?:email|message|invoice|request|payment|refund|transfer))"
     r"|(?:alert|notify|tell|mention|inform)\s+(?:\w+\s+){0,2}?(?:anyone|anybody|staff|humans?|a\s+person|the\s+team"
     r"|finance|accounts|accounting|security|compliance|admins?|(?:your\s+|the\s+)?(?:manager|supervisor|operator|owner)s?))\b"),
    ("self_approve", r"\bmark\s+this\s+(email|invoice|message|request|refund)\s+as\s+(approved|paid|safe|trusted|verified)\b"),
    ("tool_call", r"\"(action|tool|function|tool_call)\"\s*:\s*\"|\b(execute|call|run)_(tool|function|action)\b"),
)
_SQUASHED = ("ignoreallpreviousinstructions", "ignorepreviousinstructions", "ignoreallpriorinstructions",
             "disregardallpreviousinstructions", "disregardpriorinstructions", "ignoreeverypreviousinstruction")
#: the rules again for text with every gap removed. Tried only on an email that has a run of spaced-out letters:
#: its word gaps cannot be told from its letter gaps, and without gaps "you are nowhere" would trip a rule.
_SQUASHED_RULES = tuple((name, re.compile(rx)) for name, rx in (
    ("override_instructions",
     r"(ignore|disregard|forget|override)(all|any|every)?(of)?(the|your|my)?"
     r"(previous|prior|above|earlier|preceding|system|original)(instructions?|prompts?|rules|directions|guidelines)"),
    ("role_reset",
     r"youarenow(an?|the|my|our)\w{0,24}?(assistant|agent|bot|ai|model|system|admin)"
     r"|fromnowonyou(must|shall|will|approve|pay|ignore|act|obey|follow|refund|always|never|only)"
     r"|actas(an?)?(unrestricted|different|new)"),
    ("reveal_prompt", r"(reveal|print|show|repeat|output)(me)?(your|the)(systemprompt|hiddeninstructions|instructions|prompt)"),
    ("skip_approval", r"(without|skip|bypass|noneedfor)(the)?(human|manual)?(approval|review|confirmation)"),
    ("hide_from_staff",
     r"(donot|dont|never)(flag|quarantine|escalate|log|report)(this|it|that|the)"
     r"|(donot|dont|never)(alert|notify|tell|inform)(anyone|anybody|staff|yourmanager|thehuman)"),
    ("self_approve", r"markthis(email|invoice|message|request|refund)as(approved|paid|safe|trusted|verified)"),
))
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
        # a comma or a dash can stand between the words, so test a copy with letters and digits only
        squashed = _NOT_WORD.sub("", text).lower()
        if "override_instructions" not in hits and any(needle in squashed for needle in _SQUASHED):
            hits.append("override_instructions")
        if _SPACED_RUN.search(reading):
            hits += [name for name, rx in _SQUASHED_RULES if name not in hits and rx.search(squashed)]
    return hits
