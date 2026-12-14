"""One guarded model call: retry on provider errors, repair invalid output, then give up safely."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

from pydantic import ValidationError

from opsagent.prompt import SYSTEM, build_user
from opsagent.schemas import Email, Extraction

MAX_PROVIDER_ATTEMPTS = 3
MAX_REPAIRS = 2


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
    """Validated extraction, or None when the provider stays down or keeps returning invalid output."""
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
            except Exception as exc:  # any SDK or network error: retry, then fall back
                stats.provider_errors += 1
                stats.notes.append(f"{email.id}: provider error {type(exc).__name__}")
                if attempt + 1 < MAX_PROVIDER_ATTEMPTS:
                    sleep(backoff_s * (2**attempt))
        if reply is None:
            break
        try:
            return Extraction.model_validate(_json_object(reply))
        except (ValueError, ValidationError) as exc:
            if repair < MAX_REPAIRS:
                stats.repairs += 1
                reason = str(exc).split("\n")[0][:200]
                prompt = f"{user}\n\nYour last reply was rejected ({reason}). Reply again with one valid JSON object."
    stats.fallbacks += 1
    return None
