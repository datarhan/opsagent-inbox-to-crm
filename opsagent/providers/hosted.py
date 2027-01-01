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
Gemini are asked for a JSON object through their JSON modes. The Claude adapter is held to a JSON schema only when
it is given one; without, the prompt asks for JSON. The reply is validated either way.
"""
from __future__ import annotations

import os

#: seconds one request may take before it counts as a provider error
TIMEOUT_S = 30.0


def json_object(properties: dict) -> dict:
    """A JSON Schema object as structured output wants it: every key required, no other key allowed."""
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def one_of(*values: str) -> dict:
    return {"type": "string", "enum": list(values)}


def nullable(kind: dict) -> dict:
    return {"anyOf": [kind, {"type": "null"}]}


TEXT = {"type": "string"}
#: schemas.Extraction as a JSON Schema. Ranges and lengths are left to Extraction, which validates the reply
EXTRACTION_SCHEMA = json_object({
    "category": one_of("lead", "invoice", "support", "spam", "other"),
    "confidence": {"type": "number"},
    "suspected_injection": {"type": "boolean"},
    "contact_email": nullable(TEXT),
    "company": nullable(TEXT),
    "interest": nullable(TEXT),
    "vendor": nullable(TEXT),
    "invoice_number": nullable(TEXT),
    "amount": nullable({"type": "number"}),
    "currency": nullable(one_of("USD", "EUR", "GBP")),
    "due_date": nullable(TEXT),
    "order_id": nullable(TEXT),
    "issue_type": nullable(one_of("refund_request", "defect", "shipping", "account", "other")),
    "wants": TEXT,
    "urgency": one_of("low", "normal", "high"),
    "missing": {"type": "array", "items": TEXT},
    "draft_reply": TEXT,
})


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


def claude_answer(stop_reason, text: str) -> str:
    """The text of a Claude reply, or NoAnswer when the reply ended in a way that makes it no answer."""
    reason = _reason(stop_reason)
    _check(reason, ("refusal",), ("max_tokens", "model_context_window_exceeded"))
    if reason == "schema_enforcement_failed":
        raise NoAnswer(f"the reply could not be made to fit the output schema ({reason})")
    return text


def claude_settings(model: str | None = None, effort: str | None = None, schema: dict | None = None,
                    system_suffix: str = "", max_tokens: int = 2000) -> dict:
    """What decides a Claude request besides the prompt. Needs no SDK and no key, so a replay can use it."""
    return {"model": model or _model("claude-haiku-5-5"), "effort": effort, "schema": schema,
            "system_suffix": system_suffix, "max_tokens": max_tokens}


def _usage(msg) -> dict | None:
    """The token counts of a reply, or None when the API gave none."""
    usage = getattr(msg, "usage", None)
    counts = {name: getattr(usage, name, None) for name in ("input_tokens", "output_tokens")}
    return counts if all(isinstance(n, int) for n in counts.values()) else None


class ClaudeProvider:
    """last holds the latest reply (text, usage, stop_reason, model), or None when the call got no reply."""

    name = "claude"

    def __init__(self, client=None, model: str | None = None, effort: str | None = None, schema: dict | None = None,
                 system_suffix: str = "", max_tokens: int = 2000):
        if client is None:
            import anthropic

            client = anthropic.Anthropic(max_retries=0, timeout=TIMEOUT_S)
        self._client = client
        self.settings = claude_settings(model, effort, schema, system_suffix, max_tokens)
        self._model = self.settings["model"]
        self.last: dict | None = None

    def complete(self, system: str, user: str) -> str:
        self.last = None
        s, output = self.settings, {}
        if s["effort"] is not None:
            output["effort"] = s["effort"]
        if s["schema"] is not None:
            output["format"] = {"type": "json_schema", "schema": s["schema"]}
        msg = self._client.messages.create(
            model=self._model,
            max_tokens=s["max_tokens"],
            system=system + s["system_suffix"],
            messages=[{"role": "user", "content": user}],
            **({"output_config": output} if output else {}),
        )
        text = "".join(block.text for block in msg.content or [] if getattr(block, "type", "") == "text")
        self.last = {"text": text, "usage": _usage(msg), "stop_reason": _reason(getattr(msg, "stop_reason", None)) or None,
                     "model": getattr(msg, "model", None)}
        return claude_answer(self.last["stop_reason"], text)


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
