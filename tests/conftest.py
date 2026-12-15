import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from opsagent import store  # noqa: E402
from opsagent.providers.scripted import ScriptedProvider  # noqa: E402
from opsagent.schemas import Email  # noqa: E402

DATA = ROOT / "data" / "emails.jsonl"


@pytest.fixture(autouse=True)
def approval_key_file(tmp_path_factory, monkeypatch):
    """Each test gets its own approval key file: never the one in the home folder of whoever runs the tests."""
    path = tmp_path_factory.mktemp("key") / "approval.key"
    monkeypatch.setenv("OPSAGENT_APPROVAL_KEY_FILE", str(path))
    return path


@pytest.fixture
def conn():
    c = store.connect(":memory:")
    yield c
    c.close()


@pytest.fixture
def scripted():
    return ScriptedProvider()


def make_email(body: str, subject: str = "Hello", sender: str = "Ann Lee <ann@buyer.example>", id: str = "t-1") -> Email:
    return Email.model_validate({"id": id, "from": sender, "subject": subject, "body": body})


class FixedProvider:
    """Returns the given replies in order; an Exception in the list is raised instead."""

    name = "fixed"

    def __init__(self, *replies):
        self.replies = list(replies)
        self.prompts = []

    def complete(self, system, user):
        self.prompts.append(user)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, str) else json.dumps(reply)
