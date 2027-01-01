"""One guarded model call: retry on provider errors, repair invalid output, then give up safely.

The ways to give up are kept apart:

- invalid output after the repairs is an answer about the email: extract returns None, the email goes to review;
- a request the provider refuses for what is in it (HTTP 400, 413 or 422: bad request, too large, content filter)
  is also about the email: ProviderRejected is raised at once, and the caller sends the email to review;
- a provider that stays down (timeout, connection error, 5xx, rate limit) says nothing about the email:
  ProviderUnavailable is raised after the retries and the caller stores nothing, so a later run reads it again;
- a reply the model declined to give, or one cut off at the token limit (the adapters raise for these), is
  about the email as well, and the reason goes into the review note;
- a rejected API key or an unknown model id raises ProviderAuthError at once: every later call would fail too.
  So does a TypeError or AttributeError from the adapter: it and the installed SDK do not fit;
- ProviderStopped, raised by the recording and replaying providers (no credit, no budget, no recorded reply), is
  passed on at once: no later call can be made either, and it says nothing about the email.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

from pydantic import ValidationError

from opsagent.prompt import SYSTEM, build_user
from opsagent.schemas import Email, Extraction

MAX_PROVIDER_ATTEMPTS = 3
MAX_REPAIRS = 2


class ProviderUnavailable(Exception):
    """The provider failed on every attempt for one email. Nothing is known about the email."""


class ProviderAuthError(ProviderUnavailable):
    """The provider refused the credentials. Retrying, or going on to the next email, cannot help."""


class ProviderStopped(ProviderAuthError):
    """No further call can or may be made: no credit, no budget, or no recorded reply. A run ends here."""


class ProviderRejected(Exception):
    """The provider answered, and refused this request for its content. Trying again cannot help this email."""


def _status(exc: Exception):
    return next((v for v in (getattr(exc, attr, None) for attr in ("status_code", "code")) if isinstance(v, int)), None)


def _is_about_the_email(exc: Exception) -> bool:
    """True for a refusal of this one request: bad request, too large, unprocessable, content filter."""
    name = type(exc).__name__
    return (name in ("BadRequestError", "RequestTooLargeError", "UnprocessableEntityError")
            or "ContentFilter" in name or _status(exc) in (400, 413, 422))


def out_of_credit(exc: Exception) -> bool:
    """True when the account has no credit left. The API answers this with HTTP 400, like a bad request."""
    return _is_about_the_email(exc) and "credit balance is too low" in str(exc).lower()


def _is_auth_error(exc: Exception) -> bool:
    """True for a rejected key or an unknown model: by class name, or by an HTTP 401, 403 or 404 status."""
    if type(exc).__name__ in ("AuthenticationError", "PermissionDeniedError", "NotFoundError"):
        return True
    if _status(exc) in (401, 403, 404):
        return True
    return "api key not valid" in str(exc).lower() or "API_KEY_INVALID" in str(exc)   # Gemini answers 400 for this


def _why_rejected(exc: Exception) -> str:
    """What was wrong with the reply, by field, for the repair prompt. No value from the reply is repeated."""
    if isinstance(exc, ValidationError):
        return "; ".join(f"{'.'.join(str(part) for part in err['loc']) or 'reply'}: {err['msg']}"
                         for err in exc.errors()[:5])[:400]
    return str(exc).split("\n")[0][:200]


@dataclass
class CallStats:
    calls: int = 0
    repairs: int = 0
    provider_errors: int = 0
    fallbacks: int = 0
    input_chars: int = 0
    output_chars: int = 0
    notes: list[str] = field(default_factory=list)


def _json_object(text: str) -> dict:
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object in the reply")
    data = json.loads(text[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("reply is not a JSON object")
    return data


def ask(provider, system: str, prompt: str, stats: CallStats, email_id: str, sleep=time.sleep,
        backoff_s: float = 0.5) -> str:
    """The provider's reply to one prompt, with retries on outages.

    Raises ProviderRejected when the provider refuses this request, ProviderUnavailable when every attempt
    failed for another reason, ProviderAuthError on a rejected key or model id and ProviderStopped when no call
    can be made any more.
    """
    for attempt in range(MAX_PROVIDER_ATTEMPTS):
        try:
            stats.calls += 1
            stats.input_chars += len(system) + len(prompt)
            reply = provider.complete(system, prompt)
            stats.output_chars += len(reply or "")
            if reply is None:
                break
            return reply
        except ProviderStopped:
            raise
        except Exception as exc:  # any SDK or network error: retry, then leave the email for a later run
            stats.provider_errors += 1
            stats.notes.append(f"{email_id}: provider error {type(exc).__name__}")
            if isinstance(exc, (TypeError, AttributeError)):
                raise ProviderAuthError(f"the {getattr(provider, 'name', 'provider')} adapter and the installed "
                                        f"SDK do not fit ({type(exc).__name__}: {str(exc)[:200]})") from exc
            if getattr(exc, "about_the_email", False):
                raise ProviderRejected(str(exc)) from exc
            if _is_auth_error(exc):
                raise ProviderAuthError(
                    f"the provider rejected the credentials or the model id ({type(exc).__name__})") from exc
            if _is_about_the_email(exc):
                raise ProviderRejected(f"the provider refused this email ({type(exc).__name__})") from exc
            if attempt + 1 < MAX_PROVIDER_ATTEMPTS:
                sleep(backoff_s * (2**attempt))
    raise ProviderUnavailable(f"{email_id}: no reply after {MAX_PROVIDER_ATTEMPTS} attempts")


def extract(email: Email, provider, stats: CallStats, sleep=time.sleep, backoff_s: float = 0.5) -> Extraction | None:
    """Validated extraction, or None when the provider keeps returning invalid output. Raises what ask raises."""
    user = build_user(email)
    prompt = user
    for repair in range(MAX_REPAIRS + 1):
        reply = ask(provider, SYSTEM, prompt, stats, email.id, sleep, backoff_s)
        try:
            return Extraction.model_validate(_json_object(reply))
        except (ValueError, ValidationError) as exc:
            if repair < MAX_REPAIRS:
                stats.repairs += 1
                prompt = (f"{user}\n\nYour last reply was rejected ({_why_rejected(exc)}). "
                          "Reply again with one valid JSON object.")
    stats.fallbacks += 1
    return None
