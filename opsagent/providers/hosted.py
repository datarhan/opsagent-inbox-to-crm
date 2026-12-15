"""Optional adapters for hosted models. None is needed for the demo, the tests or the eval.

Each needs its SDK (`pip install -r requirements-llm.txt`) and an API key in the environment. The SDK is imported
only when the provider is built, and a client can be passed in, which is how the tests cover the adapters
without a network.

modelcall.extract already retries a failed call three times with backoff, so the SDKs' own retries are switched off:
left on, one email could cost up to nine requests. Each call has a timeout. Temperature is 0 where the service
takes it. The Claude adapter sends none: the current Claude models reject a non-default sampling value, and
claude-haiku-5-5 thinks before it answers, so its token limit leaves room for that.

Every adapter looks at why the reply ended before it returns the text. A reply the model declined to give, or one
that was cut off at the token limit, is not handed on as if it were an answer: NoAnswer is raised, modelcall sends
the email to review with the reason, and nothing is retried (the next reply would end the same way). GPT and
Gemini are asked for a JSON object through their JSON modes. The Claude adapter is not: the prompt asks for JSON
and the reply is validated, as before.
"""
from __future__ import annotations

import os

#: seconds one request may take before it counts as a provider error
TIMEOUT_S = 30.0


class NoAnswer(Exception):
    """The provider answered, but not with an extraction: it declined, or the reply was cut off."""

    about_the_email = True


def _reason(value) -> str:
    """A finish reason as lower-case text, whether the SDK gives a string or an enum."""
    return str(getattr(value, "name", value) or "").lower()


def _check(reason: str, declined: tuple[str, ...], cut_off: tuple[str, ...]) -> None:
    if reason in declined:
        raise NoAnswer(f"the model declined to answer for this email ({reason})")
    if reason in cut_off:
        raise NoAnswer(f"the reply was cut off at the token limit ({reason})")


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
        _check(_reason(getattr(msg, "stop_reason", None)), ("refusal",), ("max_tokens",))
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
            response_format={"type": "json_object"},
            **sampling,
        )
        _check(_reason(getattr(resp.choices[0], "finish_reason", None)), ("content_filter",), ("length",))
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
        config = {"system_instruction": system, "response_mime_type": "application/json"}
        if self._temperature is not None:
            config["temperature"] = self._temperature
        resp = self._client.models.generate_content(model=self._model, contents=user, config=config)
        candidates = getattr(resp, "candidates", None) or []
        _check(_reason(getattr(candidates[0], "finish_reason", None)) if candidates else "",
               ("safety", "recitation", "blocklist", "prohibited_content", "spii"), ("max_tokens",))
        return resp.text or ""
