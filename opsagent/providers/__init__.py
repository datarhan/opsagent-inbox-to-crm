"""Provider layer: one small interface, a scripted offline provider and optional hosted-model adapters."""
from __future__ import annotations

from typing import Protocol


class Provider(Protocol):
    name: str

    def complete(self, system: str, user: str) -> str:
        """Return the model's raw text reply."""


PROVIDERS = ("scripted", "claude", "gpt", "gemini")


def get_provider(name: str) -> Provider:
    if name == "scripted":
        from opsagent.providers.scripted import ScriptedProvider

        return ScriptedProvider()
    if name == "claude":
        from opsagent.providers.hosted import ClaudeProvider

        return ClaudeProvider()
    if name == "gpt":
        from opsagent.providers.hosted import GPTProvider

        return GPTProvider()
    if name == "gemini":
        from opsagent.providers.hosted import GeminiProvider

        return GeminiProvider()
    raise ValueError(f"unknown provider {name!r}; choose one of {', '.join(PROVIDERS)}")
