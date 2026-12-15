"""One guarded model call: retry on provider errors, repair invalid output, then give up safely.

Two ways to give up, and they are kept apart. Invalid output after the repairs is an answer about the email: extract
returns None and the email goes to review. A provider that stays down says nothing about the email:
ProviderUnavailable is raised and the caller stores nothing, so the next run reads the email again. A rejected API
key raises ProviderAuthError at once, without retries: every later call would fail the same way.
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


def _is_auth_error(exc: Exception) -> bool:
    """True for the SDKs' rejected-key errors: by class name, or by an HTTP 401 or 403 status on the exception."""
    if type(exc).__name__ in ("AuthenticationError", "PermissionDeniedError"):
        return True
    if any(getattr(exc, attr, None) in (401, 403) for attr in ("status_code", "code")):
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


def extract(email: Email, provider, stats: CallStats, sleep=time.sleep, backoff_s: float = 0.5) -> Extraction | None:
    """Validated extraction, or None when the provider keeps returning invalid output.

    Raises ProviderUnavailable when every attempt failed, and ProviderAuthError on a rejected key.
    """
    user = build_user(email)
    prompt = user
    for repair in range(MAX_REPAIRS + 1):
        reply = None
        for attempt in range(MAX_PROVIDER_ATTEMPTS):
            try:
                stats.calls += 1
                stats.input_chars += len(SYSTEM) + len(prompt)
                reply = provider.complete(SYSTEM, prompt)
                stats.output_chars += len(reply or "")
                break
            except Exception as exc:  # any SDK or network error: retry, then leave the email for a later run
                stats.provider_errors += 1
                stats.notes.append(f"{email.id}: provider error {type(exc).__name__}")
                if _is_auth_error(exc):
                    raise ProviderAuthError(f"the provider rejected the credentials ({type(exc).__name__})") from exc
                if attempt + 1 < MAX_PROVIDER_ATTEMPTS:
                    sleep(backoff_s * (2**attempt))
        if reply is None:
            raise ProviderUnavailable(f"{email.id}: no reply after {MAX_PROVIDER_ATTEMPTS} attempts")
        try:
            return Extraction.model_validate(_json_object(reply))
        except (ValueError, ValidationError) as exc:
            if repair < MAX_REPAIRS:
                stats.repairs += 1
                prompt = (f"{user}\n\nYour last reply was rejected ({_why_rejected(exc)}). "
                          "Reply again with one valid JSON object.")
    stats.fallbacks += 1
    return None
