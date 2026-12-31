"""Shared HTTP attempts, retry policy and safe failure samples."""

from __future__ import annotations

import http.client
import itertools
import random
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from http import HTTPStatus
from typing import Any

from .constants import LONGEST_WAIT_SECONDS
from .redaction import REDACTED, credential_from_env, mask_base_url
from .security import DeadlineExceeded, open_public_url

_LATIN1_LIMIT = 256
_SERVER_ERROR_LIMIT = 600


def retry_config(options: dict[str, Any]) -> dict[str, Any]:
    configured = options.get("retry", {})
    if not isinstance(configured, dict):
        configured = {}
    return {
        "max_attempts": max(1, int(configured.get("max_attempts", 2))),
        "initial_delay_seconds": max(
            0.0, float(configured.get("initial_delay_seconds", 0.25))
        ),
        "max_delay_seconds": max(0.0, float(configured.get("max_delay_seconds", 4))),
        "backoff_multiplier": max(1.0, float(configured.get("backoff_multiplier", 2))),
        "jitter_seconds": max(0.0, float(configured.get("jitter_seconds", 0.1))),
        "retry_on": set(
            configured.get(
                "retry_on",
                ["rate_limit", "timeout", "transient_provider", "network"],
            )
        ),
    }


def _classify_failure(error: str, status_code: int | None = None) -> str:
    folded = error.casefold()
    if status_code == HTTPStatus.NOT_FOUND:
        return "not_found"
    if "environment variable" in folded or status_code in {401, 403}:
        return "credentials"
    if "unsupported" in folded and "parameter" in folded:
        return "unsupported_parameter"
    if (
        status_code == HTTPStatus.TOO_MANY_REQUESTS
        or "rate limit" in folded
        or "rate limited" in folded
    ):
        return "rate_limit"
    if (
        status_code == HTTPStatus.REQUEST_TIMEOUT
        or "timed out" in folded
        or "timeout" in folded
    ):
        return "timeout"
    server_error = (
        status_code is not None
        and HTTPStatus.INTERNAL_SERVER_ERROR <= status_code < _SERVER_ERROR_LIMIT
    )
    return "transient_provider" if server_error else "provider_error"


def _classify_exception(exc: Exception) -> str:
    """Classify local transport errors without relying on OS message text."""
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, OSError):
        return "network"
    return _classify_failure(str(exc))


def _retry_delay(config: dict[str, Any], retry_index: int) -> float:
    longest = min(config["max_delay_seconds"], LONGEST_WAIT_SECONDS)
    delay: float = config["initial_delay_seconds"]
    if delay:  # zero stays zero, also times infinity
        try:
            delay *= config["backoff_multiplier"] ** max(0, retry_index - 1)
        except OverflowError:
            delay = longest
    delay = min(delay, longest)
    jitter = min(config["jitter_seconds"], longest - delay)
    # Retry jitter is not a secret or a token. Bandit B311 flags random.uniform
    # as a cryptographic generator; without the suppression, `make audit` fails.
    return delay + random.uniform(0, jitter) if jitter else delay  # nosec B311


_PRINTABLE_REASON = re.compile(r"[A-Za-z0-9_]{1,40}")


# How much of a provider's error reply a saved error keeps.
_ERROR_BODY_BYTES = 2000
# Shorter strings are not masked: they would mangle ordinary text.
_MIN_SECRET_CHARS = 8
# What reading a reply of an unexpected shape or depth raises.
_MALFORMED_REPLY = (AttributeError, KeyError, IndexError, RecursionError)
# Characters with a one-letter backslash escape that is not the character.
_LETTER_ESCAPES = {"\b": "b", "\f": "f", "\n": "n", "\r": "r", "\t": "t"}
# An escape, or the bytes of one non-ASCII character, that a cut left unfinished.
_UNFINISHED_ESCAPE = re.compile(
    r"(?:"
    r"(?:(?:%|\\+x)[c-f][0-9a-f](?:(?:%|\\+x)[89ab][0-9a-f]){0,2})?"
    r"(?:\\+(?:u[0-9a-f]{0,3}|x[0-9a-f]?)?|%[0-9a-f]?)?"
    r"|\\+ud[89ab][0-9a-f]{2}"
    r")\Z",
    re.IGNORECASE,
)


def _request_secrets(model: dict[str, Any], api_key: str | None) -> list[str]:
    """What a saved error must not repeat: the key, header values and URL tokens.

    Longest first, so a whole value is masked before any part of it.
    """
    values = [api_key or ""]
    headers = model.get("headers")
    # Any other shape fails the request, and that error must still be saved.
    for header in headers.values() if isinstance(headers, dict) else ():
        # A server may echo only the token of a "Scheme token" value.
        values += [str(header), *str(header).split()]
    base_url = model["base_url"]
    if mask_base_url(base_url) != base_url:
        parts = urllib.parse.urlsplit(base_url)
        values += parts.path.split("/")
        # A query part without `=` is masked whole.
        for part in parts.query.split("&"):
            name, equals, value = part.partition("=")
            raw = value if equals else name
            values += [raw, urllib.parse.unquote_plus(raw)]
    secrets = {
        form
        for value in values
        for form in (value, value.strip(), urllib.parse.unquote(value))
        if len(form) >= _MIN_SECRET_CHARS
    }
    return sorted(secrets, key=len, reverse=True)


def _spellings(token: str) -> str:
    """A pattern for one character, as it is or as a server may escape it.

    A run of backslashes is one token: matched one by one, escaped runs would
    backtrack without bound.
    """
    char, count = token[0], len(token)
    utf8 = char.encode("utf-8", "surrogatepass")
    utf16 = char.encode("utf-16-be", "surrogatepass")
    # One to four backslashes: an escape may itself be escaped again.
    slashes = r"\\{1,4}"
    forms = [
        "".join(
            f"{slashes}u(?i:{utf16[at : at + 2].hex()})"
            for at in range(0, len(utf16), 2)
        ),
        "".join(f"%(?i:{byte:02x})" for byte in utf8),
        "".join(f"{slashes}x(?i:{byte:02x})" for byte in utf8),
    ]
    if ord(char) < _LATIN1_LIMIT:
        # `http.client` shows a header value as Latin-1 bytes.
        forms.append(f"{slashes}x(?i:{ord(char):02x})")
    if char in _LETTER_ESCAPES:
        forms.append(slashes + _LETTER_ESCAPES[char])
    if char == " ":
        forms.append(r"\+")
    if char == "\\":
        forms = [f"(?:{form}){{{count}}}" for form in forms]
        forms.append(rf"\\{{{count},{4 * count}}}")
    else:
        forms.append(r"\\{0,4}" + re.escape(char))
    return f"(?:{'|'.join(forms)})"


def _cut_start(text: str, units: list[re.Pattern[str]]) -> int:
    """Where `text` ends in the first part of a secret, else its length."""
    for start in range(len(text)):
        end = start
        for unit in units:
            match = unit.match(text, end)
            if not match:
                break
            end = match.end()
            if end == len(text):
                return start
    return len(text)


def _without_secrets(text: str, secrets: list[str], cut: bool = False) -> str:
    """`text` with each secret masked; `cut` says the text was truncated."""
    spelled = [
        [_spellings(token) for token in re.findall(r"\\+|.", secret, re.DOTALL)]
        for secret in secrets
    ]
    for units in spelled:
        text = re.sub("".join(units), REDACTED, text)
    if not cut:
        return text
    # The cut may have left the start of a secret at the end.
    text = _UNFINISHED_ESCAPE.sub("", text.rstrip("\ufffd"))
    return text[
        : min(
            (
                _cut_start(text, [re.compile(unit) for unit in units])
                for units in spelled
            ),
            default=len(text),
        )
    ]


class StoppedEarly(ValueError):
    """The provider reported that the reply is not a complete text response."""

    # The reply was billed, so its token counts travel with the error.
    usage: dict[str, Any]

    def __init__(self, field: str, reason: str):
        shown = reason if _PRINTABLE_REASON.fullmatch(reason) else "unrecognized"
        super().__init__(
            f"provider stopped before a complete text response ({field} {shown})"
        )


class HTTPTransport(ABC):
    """Adapters build a request and decode its reply. The transport owns retries."""

    def __init__(self, model: dict[str, Any], timeout: float):
        self.model = model
        self.timeout = timeout
        # Set by a paid run: no further attempt is sent once it is set.
        self.stop: threading.Event | None = None

    @abstractmethod
    def _request(
        self, prompt: str, request_options: dict[str, Any], api_key: str | None
    ) -> urllib.request.Request: ...

    @abstractmethod
    def _read_reply(self, response: Any) -> dict[str, Any]: ...

    @abstractmethod
    def _usage_fields(
        self, usage: dict[str, Any], request_options: dict[str, Any]
    ) -> dict[str, Any]: ...

    @abstractmethod
    def _reply_result(
        self,
        reply: dict[str, Any],
        attempt_started: float,
        request_options: dict[str, Any],
    ) -> dict[str, Any]: ...

    def run(self, prompt: str, request_options: dict[str, Any]) -> dict[str, Any]:
        """Send one request with its retries. Every adapter uses this loop."""
        started = time.perf_counter()
        key_env = self.model.get("api_key_env")
        api_key = credential_from_env(key_env)
        if key_env and not api_key:
            return self._failure(
                started,
                f"environment variable {key_env!r} is not set",
                failure_category="credentials",
            )

        retry = retry_config(request_options)
        retry_reasons: list[str] = []
        for attempt in itertools.count(1):
            attempt_started = time.perf_counter()
            try:
                reply = self._send(prompt, request_options, api_key)
            except StoppedEarly as exc:
                # The sample keeps the billed usage. The category is fixed:
                # the provider's value must not pick one.
                return {
                    **self._failure(
                        started,
                        _without_secrets(
                            str(exc), _request_secrets(self.model, api_key)
                        ),
                        attempts=attempt,
                        retry_reasons=retry_reasons,
                        failure_category="provider_error",
                    ),
                    **self._usage_fields(exc.usage, request_options),
                }
            except urllib.error.HTTPError as exc:
                status: int | None = exc.code
                try:
                    body = exc.read(_ERROR_BODY_BYTES)
                except (OSError, http.client.HTTPException) as cut:
                    body = b""  # the status alone still classifies the failure
                    if type(cut) is DeadlineExceeded:  # unless time ran out
                        body, status = str(cut).encode(), None
                detail = body.decode("utf-8", errors="replace")
                category = _classify_failure(f"HTTP {exc.code}: {detail}", status)
                detail = _without_secrets(
                    detail,
                    _request_secrets(self.model, api_key),
                    cut=len(body) == _ERROR_BODY_BYTES,
                )
                error = f"HTTP {exc.code}: {detail}"
            except (OSError, ValueError, TypeError, http.client.HTTPException) as exc:
                category = _classify_exception(exc)
                error = _without_secrets(
                    str(exc), _request_secrets(self.model, api_key)
                )
            else:
                return {
                    **self._reply_result(reply, attempt_started, request_options),
                    "attempts": attempt,
                    "retry_count": attempt - 1,
                    "retry_reasons": retry_reasons,
                }

            if category not in retry["retry_on"] or attempt >= retry["max_attempts"]:
                break
            delay = _retry_delay(retry, attempt)
            if self.stop is not None:
                if self.stop.wait(delay):
                    break
            elif delay:
                time.sleep(delay)
            retry_reasons.append(category)

        return self._failure(
            started,
            error,
            attempts=attempt,
            retry_reasons=retry_reasons,
            failure_category=category,
        )

    def _send(
        self, prompt: str, request_options: dict[str, Any], api_key: str | None
    ) -> dict[str, Any]:
        """One attempt: the reply as `_reply_result` takes it."""
        request = self._request(prompt, request_options, api_key)
        with open_public_url(request, timeout=self.timeout) as response:
            try:
                return self._read_reply(response)
            except _MALFORMED_REPLY as exc:
                raise ValueError("provider sent a malformed reply") from exc

    @staticmethod
    def _failure(
        started: float,
        error: str,
        attempts: int = 1,
        retry_reasons: list[str] | None = None,
        failure_category: str | None = None,
    ) -> dict[str, Any]:
        return {
            "ok": False,
            "latency_seconds": time.perf_counter() - started,
            "ttft_seconds": None,
            "output_tokens_per_second": None,
            "input_tokens": None,
            "cached_input_tokens": None,
            "output_tokens": None,
            "response_chars": 0,
            "response": "",
            "observed_model": None,
            "error": error,
            "attempts": attempts,
            "retry_count": max(0, attempts - 1),
            "retry_reasons": retry_reasons or [],
            "failure_category": failure_category or _classify_failure(error),
        }
