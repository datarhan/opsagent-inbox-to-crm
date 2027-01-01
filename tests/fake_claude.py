"""A stand-in for the Anthropic client, shared by the comparison tests. Nothing here touches the network."""
from types import SimpleNamespace


def message(text="{}", stop="end_turn", model="m-1", usage=(100, 50)):
    counts = None if usage is None else SimpleNamespace(input_tokens=usage[0], output_tokens=usage[1])
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason=stop, model=model,
                           usage=counts)


class FakeClient:
    """Gives the replies in order and repeats the last one; an Exception in the list is raised instead."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests = []
        self.messages = self

    def create(self, **kw):
        self.requests.append(kw)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply


class BadRequestError(Exception):
    status_code = 400


def no_credit():
    return BadRequestError("Error code: 400 - Your credit balance is too low to access the Anthropic API.")


def no_sleep(_seconds):
    pass
