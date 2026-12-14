"""Optional adapters for hosted models. None is needed for the demo, the tests or the eval.

Each needs its SDK (`pip install -r requirements-llm.txt`) and an API key in the environment. The SDK is imported
only when the provider is built, and a client can be passed in, which is how the tests cover the adapters
without a network.
"""
from __future__ import annotations

import os


def _model(default: str | None) -> str:
    model = os.environ.get("OPSAGENT_MODEL") or default
    if not model:
        raise RuntimeError("set OPSAGENT_MODEL to the model id to use with this provider")
    return model


class ClaudeProvider:
    name = "claude"

    def __init__(self, client=None, model: str | None = None):
        if client is None:
            import anthropic

            client = anthropic.Anthropic()
        self._client = client
        self._model = model or _model("claude-haiku-5-5")

    def complete(self, system: str, user: str) -> str:
        msg = self._client.messages.create(
            model=self._model,
            max_tokens=400,
            system=system,
            messages=[{"role": "user", "content": user}],
        )
        return "".join(block.text for block in msg.content if getattr(block, "type", "") == "text")


class GPTProvider:
    name = "gpt"

    def __init__(self, client=None, model: str | None = None):
        if client is None:
            import openai

            client = openai.OpenAI()
        self._client = client
        self._model = model or _model(None)

    def complete(self, system: str, user: str) -> str:
        resp = self._client.chat.completions.create(
            model=self._model,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        )
        return resp.choices[0].message.content or ""


class GeminiProvider:
    name = "gemini"

    def __init__(self, client=None, model: str | None = None):
        if client is None:
            from google import genai

            client = genai.Client()
        self._client = client
        self._model = model or _model(None)

    def complete(self, system: str, user: str) -> str:
        resp = self._client.models.generate_content(model=self._model, contents=f"{system}\n\n{user}")
        return resp.text or ""
