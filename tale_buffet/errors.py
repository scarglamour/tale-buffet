"""Errors shown to the user by the session (and turned into HTTP errors by the server),
and the classification of provider errors (docs/SPEC.md section 7, Busy provider).

`classify_provider_error` is pure: it reads a status, the response headers and
the body, and says what kind of refusal it was, how long the provider asks to
wait, and how to explain it."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Any, Mapping


class SessionError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# --------------------------------------------------------------------------- #
# Provider errors (2026-12-11)
# --------------------------------------------------------------------------- #

# Kinds. `capacity` and `concurrency` are retried automatically (section 7).
CAPACITY, CONCURRENCY, MODEL_SWITCHING, COLD, OTHER = "capacity", "concurrency", "model_switching", "cold", "other"
BUSY_KINDS = (CAPACITY, CONCURRENCY)

# Featherless's 429 codes ("Error codes" page, checked 2026-12-11).
CODE_KINDS = {
    "capacity_exhausted": CAPACITY,
    "request_throttled": CAPACITY,
    "concurrency_limit_exceeded": CONCURRENCY,
    "model_switching_limit_exceeded": MODEL_SWITCHING,
}
# Any provider: "busy, try again" without a code we know.
BUSY_STATUSES = (503, 529)
# Featherless: 400 "The model `…` is not available for inference." (seen 2026-12-17).
_COLD = re.compile(r"(?i)cold|not loaded|loading|warm|not available for inference")

EXPLANATIONS = {
    CAPACITY: "The model is busy at the provider (other users' requests). Your request was fine.",
    CONCURRENCY: (
        "The provider's concurrency limit is reached. An earlier request is probably still running on"
        " its side: a dropped or aborted connection does not stop the generation there, it runs until it"
        " finishes or hits max output. Try again in a minute or two."
    ),
    MODEL_SWITCHING: ("Too many different models were used in the last minute. Use one from the last minute, "
                      "or try again within a minute."),
    # A story request uses cold_message instead (2026-12-18).
    COLD: ("The provider has not loaded this model yet; that is on its side, not a problem with your story or "
           "settings. It usually becomes available after a few minutes; try again, or choose another model."),
}


@dataclass
class ProviderError:
    kind: str  # CAPACITY / CONCURRENCY / MODEL_SWITCHING / COLD / OTHER
    code: str | None  # the body's code, when it has one
    message: str | None  # the provider's message, when it has one
    retry_after_s: float | None  # Retry-After (header) or retry_after (body); None: no estimate
    status: int | None = None  # None: an error event inside a stream (HTTP 200)

    @property
    def busy(self) -> bool:
        return self.kind in BUSY_KINDS

    @property
    def explanation(self) -> str | None:
        return EXPLANATIONS.get(self.kind)

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "code": self.code, "message": self.message,
                "retry_after_s": self.retry_after_s, "status": self.status}


def _error_object(body: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """(the top-level object, its `error` object) of a body: text or parsed."""
    if isinstance(body, (str, bytes)):
        try:
            body = json.loads(body)
        except (ValueError, RecursionError):
            return {}, {}
    if not isinstance(body, dict):
        return {}, {}
    err = body.get("error")
    return body, err if isinstance(err, dict) else {}


def _seconds(value: Any, now: float | None = None) -> float | None:
    """A wait in seconds: a number, a numeric string, or an HTTP-date."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if value >= 0 else None
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        n = float(text)
        return n if n >= 0 else None
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None:
        return None
    return max(0.0, when.timestamp() - (time.time() if now is None else now))


def _header(headers: Mapping[str, str] | None, name: str) -> str | None:
    if not headers:
        return None
    for k, v in headers.items():
        if k.lower() == name.lower():
            return v
    return None


def classify_provider_error(status: int | None, headers: Mapping[str, str] | None, body: Any, *,
                            now: float | None = None) -> ProviderError:
    """What a provider's error was (section 7, Busy provider). `status` None:
    an error object that arrived inside a stream (HTTP 200); the body is then
    that event's data. The code is read leniently: `error.code`, then a
    top-level `code`."""
    top, err = _error_object(body)
    code = err.get("code") if isinstance(err.get("code"), str) else top.get("code")
    code = code if isinstance(code, str) and code else None
    message = err.get("message") or top.get("message") or (top.get("error") if isinstance(top.get("error"), str) else None)
    message = message if isinstance(message, str) and message.strip() else None
    retry_after = _seconds(_header(headers, "Retry-After"), now)
    if retry_after is None:
        retry_after = _seconds(err.get("retry_after", top.get("retry_after")), now)
    if code in CODE_KINDS:
        kind = CODE_KINDS[code]
    elif status in BUSY_STATUSES or status == 429:
        kind = CAPACITY
    elif status == 400 and (_COLD.search(code or "") or _COLD.search(message or "")):
        kind = COLD
    else:
        kind = OTHER
    return ProviderError(kind, code, message, retry_after, status)


def cold_message(model: str, where: str, provider_message: str | None, *,
                 featherless: bool = False) -> tuple[str, str]:
    """(heading, text) for a cold model (2026-12-18): in plain words, the
    provider has not loaded the model yet, on its side, quoting what it said.
    `where`: the connection's name. Featherless gets a sentence on how it
    loads models."""
    head = f"{model} isn't ready on {where} yet."
    quote = (provider_message or "").strip().rstrip(".")
    said = f' ({where} says: "{quote}")' if quote else ""
    if featherless:
        first = f"Featherless loads less-used models on demand; this one is not loaded right now{said}."
    else:
        first = f"This model is not loaded there right now{said}."
    return head, (f"{first} It is not a problem with your story or settings. "
                  "It usually becomes available after a few minutes.")


def explain(error: ProviderError | None) -> str:
    """The text added after an error message: " — <explanation>" or ""."""
    text = error.explanation if error is not None else None
    return f" — {text}" if text else ""
