"""Optional adapters for hosted models. None is needed for the demo, the tests or the eval.

Each needs its SDK (`pip install -r requirements-llm.txt`) and an API key in the environment. The SDK is imported
only when the provider is built, and a client can be passed in, which is how the tests cover the adapters
without a network.

modelcall.extract already retries a failed call three times with backoff, so the SDKs' own retries are switched off:
left on, one email could cost up to nine requests. Each call has a timeout. Temperature is 0 where the service
takes it. The Claude adapter sends none: the current Claude models reject a non-default sampling value, and
claude-haiku-5-5 thinks before it answers, so its token limit leaves room for that.
"""
from __future__ import annotations

import os

#: seconds one request may take before it counts as a provider error
TIMEOUT_S = 30.0


def _model(default: str | None) -> str:
    model = os.environ.get("OPSAGENT_MODEL") or default
    if not model:
        raise RuntimeError("set OPSAGENT_MODEL to the model id to use with this provider")
    return model


def _temperature() -> float | None:
    """0 unless OPSAGENT_TEMPERATURE says otherwise; "default" leaves it out, for a model that rejects the setting."""
    raw = os.environ.get("OPSAGENT_TEMPERATURE", "0").strip().lower()
    return None if raw in ("", "default", "none") else float(raw)


class ClaudeProvider:
    name = "claude"

    def __init__(self, client=None, model: str | None = None):
        if client is None:
            import anthropic

            client = anthropic.Anthropic(max_retries=0, timeout=TIMEOUT_S)
        self._client = client
        self._model = model or _model("claude-haiku-5-5")

    def complete(self, system: str, user: str) -> str:
        msg = self._client.messages.create(
            model=self._model,
            max_tokens=2000,
            system=system,
            messages=[{"role": "user", "content": user}],
        )
        return "".join(block.text for block in msg.content if getattr(block, "type", "") == "text")


class GPTProvider:
    name = "gpt"

    def __init__(self, client=None, model: str | None = None):
        if client is None:
            import openai

            client = openai.OpenAI(max_retries=0, timeout=TIMEOUT_S)
        self._client = client
        self._model = model or _model(None)
        self._temperature = _temperature()

    def complete(self, system: str, user: str) -> str:
        sampling = {} if self._temperature is None else {"temperature": self._temperature}
        resp = self._client.chat.completions.create(
            model=self._model,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            **sampling,
        )
        return resp.choices[0].message.content or ""


class GeminiProvider:
    name = "gemini"

    def __init__(self, client=None, model: str | None = None):
        if client is None:
            from google import genai

            # timeout in milliseconds; one attempt, no SDK retries
            client = genai.Client(http_options={"timeout": int(TIMEOUT_S * 1000), "retry_options": {"attempts": 1}})
        self._client = client
        self._model = model or _model(None)
        self._temperature = _temperature()

    def complete(self, system: str, user: str) -> str:
        config = {"system_instruction": system}
        if self._temperature is not None:
            config["temperature"] = self._temperature
        resp = self._client.models.generate_content(model=self._model, contents=user, config=config)
        return resp.text or ""
