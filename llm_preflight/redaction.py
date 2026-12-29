from __future__ import annotations

import os
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from .providers import PROVIDER_DEFAULTS

REDACTED = "[REDACTED]"

_SECRET_KEY_NAMES = {
    "api_key",
    "apikey",
    "authorization",
    "password",
    "secret",
    "token",
    "x-api-key",
}

# Schema keywords and `json_set.expected`: what they hold is compared with a
# reply or sent as data, so a credential-like name inside is not a credential.
_EXPECTED_DATA_KEYS = frozenset(
    {"enum", "const", "default", "example", "examples", "expected"}
)
# Config sections keyed by names the user chose, so `default` there is a name.
_NAMED_SECTIONS = ("aliases", "environments")

_VALUE_CHAR = r"[A-Za-z0-9._:/+=-]"
# The prefixes of the key patterns below, which need a word boundary that a
# leading `_` takes away, or a run too long for a word of a name.
_KEY_SHAPE = re.compile(r"sk-|AIza|xai-|LLM_\d+_|[A-Za-z0-9]{16,}")
_SEPARATOR = r"\s*[:=]{1,3}\s*|\s+"
# `~` is a bearer token character, so the value takes it too.
_CHAIN_CHAR = r"[A-Za-z0-9._~:/+=-]"
# A word holding `Bearer` or a header name is masked with the value behind it:
# leaving it out could print that value, or a key glued to the word. It ends at
# the word's one last character that is no `:` or `=`, so it and the separator
# cannot split a long run in many ways.
_LEAD = (
    rf"(?={_CHAIN_CHAR}*?(?:x-api-key|\bbearer)){_CHAIN_CHAR}+"
    rf"(?<![:=])(?=[:=]*(?!{_CHAIN_CHAR}))"
)
# The quote that closes a value: escaped as the opening one was, with no letter
# or digit behind it, which would leave a part of the value in clear.
_CLOSING_QUOTE = r"(?P=escape)(?P=quote)(?![A-Za-z0-9])"
# A header name or `Bearer` that ends its line has its value on the next one, so
# a quoted value stops before it and leaves it to the pattern that masks that.
_VALUE_ON_NEXT_LINE = (
    r"\\*(?:x-api-key(?:(?!x-api-key)(?:[A-Za-z0-9_-]|\[REDACTED\]))*|\bbearer)"
    r"[^\S\r\n]*[:=]{0,3}[^\S\r\n]*[\r\n]"
)
# The rest of a quoted value on its line: up to the closing quote, else to the
# end of the line, that quote being cut off. Each repeat starts a whole run of
# backslashes, so nothing is left to backtrack to.
_QUOTED_REST = (
    rf"(?:(?!{_CLOSING_QUOTE}|{_VALUE_ON_NEXT_LINE})"
    r"\\*[^\\\r\n][^\\\r\n\"'xXbB]*)+"
    rf"(?:(?P<close>{_CLOSING_QUOTE})|\\*)"
)
# A name tail and separator before a quoted or bare value, or else whatever
# touches the name. Separators alone are no value. A quoted name is followed by
# `:` or `=` and a quoted value: `"x-api-key": api_key` is code, not a key.
_X_API_KEY = re.compile(
    r"(?i)(?P<name>x-api-key)(?:"
    r"(?P<tail>[A-Za-z0-9_-]*)"
    r"(?P<name_quote>\\*[\"'](?=\s*[:=]))?"
    rf"(?P<separator>{_SEPARATOR})"
    rf"(?:(?P<opening>(?P<escape>\\*)(?P<quote>[\"'])){_QUOTED_REST}"
    # An already masked value counts, so a second pass keeps the name.
    rf"|(?(name_quote)(?!))(?P<value>(?:{_LEAD}(?:{_SEPARATOR}))*"
    rf"(?:{re.escape(REDACTED)}|[._~:/+=-]*[A-Za-z0-9]{_CHAIN_CHAR}*)))"
    rf"|(?P<attached>[._:/+=-]*[A-Za-z0-9]{_VALUE_CHAR}*))"
)


def _mask_x_api_key(match: re.Match[str]) -> str:
    """Keep the header name, its tail included, and mask the value.

    `x-api-keyabc def` cannot be split into name and value, so both are masked.
    """
    name, tail, separator = match["name"], match["tail"], match["separator"]
    if match["attached"] is not None:
        return name + REDACTED
    bare = not tail.strip("_-")
    delimited = (
        tail.startswith(("_", "-"))
        and not _KEY_SHAPE.search(tail)
        and separator.strip() in {":", "="}
        and separator.splitlines() == [separator]
        # `tail= word` can be a key with base64 padding.
        and not (separator.startswith("=") and separator != "=")
    )
    return "".join(
        (
            name,
            tail if bare or delimited else REDACTED,
            match["name_quote"] or "",
            separator,
            match["opening"] or "",
            REDACTED,
            match["close"] or "",
        )
    )


_SECRET_TEXT_PATTERNS: list[
    tuple[re.Pattern[str], str | Callable[[re.Match[str]], str]]
] = [
    (
        re.compile(rf"(?i)(authorization\s*:?\s*bearer\s+)({_VALUE_CHAR}+)"),
        rf"\g<1>{REDACTED}",
    ),
    (_X_API_KEY, _mask_x_api_key),
    (re.compile(r"(?i)(\bbearer\s+)([A-Za-z0-9._~+/=-]{16,})"), rf"\g<1>{REDACTED}"),
    (re.compile(r"\bsk-[A-Za-z0-9._-]+\b"), REDACTED),
    (re.compile(r"\bAIza[A-Za-z0-9_-]{20,}\b"), REDACTED),
    (re.compile(r"\bxai-[A-Za-z0-9_-]{16,}\b"), REDACTED),
    (re.compile(r"\bLLM_\d+_[A-Za-z0-9_-]{16,}\b"), REDACTED),
]


# `sk-SK` names the Slovak locale but reads like a key.
_LOCALE = re.compile(r"\bsk-[A-Z]{2}(?=(?:\.[a-z0-9]{1,5})?(?:[/:`]|$))")

_MIN_CREDENTIAL_LENGTH = 8
_REGISTERED_CREDENTIALS: set[str] = set()
# Keys an MCP live run reads from its env file, which never enter the process
# environment. A plain dict: requests are sent from worker threads.
FILE_CREDENTIALS: dict[str, str] = {}


def credential_from_env(name: str | None) -> str | None:
    """The value of environment variable `name`, remembered for redaction.

    The process wins over `FILE_CREDENTIALS`, also with an empty value.

    Provider keys without a known prefix (Mistral, MiniMax, Cohere, Z.ai,
    `openai_compatible`) match no pattern, so each key read for a request is
    recorded and masked wherever it is echoed. Values shorter than eight
    characters are not recorded: they would mangle ordinary text, and real
    keys are longer.
    """
    value = os.environ.get(name, FILE_CREDENTIALS.get(name)) if name else None
    if value:
        # A server or client may trim the value before echoing it.
        _REGISTERED_CREDENTIALS.update(
            candidate
            for candidate in (value, value.strip())
            if len(candidate) >= _MIN_CREDENTIAL_LENGTH
        )
    return value


_PUBLIC_BASE_URLS = {
    defaults["base_url"].rstrip("/")
    for defaults in PROVIDER_DEFAULTS.values()
    if "base_url" in defaults
}
_AUTHORITY = re.compile(
    r"(?:[A-Za-z0-9._-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?", re.ASCII
)


def mask_base_url(value: Any) -> Any:
    """Keep only scheme and host[:port] of a base URL meant for output.

    A path, query, userinfo or parameter can carry a token and cannot be told
    apart from a harmless path, so each is masked whole. An exact public
    provider route is kept. Anything that does not parse as an http(s) URL
    with a plain authority is masked entirely. Never use this on a value that
    is hashed or written back to a config.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        return REDACTED
    if value.rstrip("/") in _PUBLIC_BASE_URLS:
        return value
    return mask_unlisted_base_url(value)


def mask_unlisted_base_url(value: str) -> str:
    """`mask_base_url` for a route that is not an exact public provider route."""
    try:
        parts = urlsplit(value)
    except ValueError:
        return REDACTED
    scheme = parts.scheme.lower()
    authority = parts.netloc.rpartition("@")[2]
    if scheme not in {"http", "https"} or not _AUTHORITY.fullmatch(authority):
        return REDACTED
    hidden = "@" in parts.netloc or parts.query or parts.path.strip("/")
    return f"{scheme}://{authority}" + (f"/{REDACTED}" if hidden else "")


def mask_base_urls(value: Any) -> Any:
    """Copy of `value` with every `base_url` entry masked by `mask_base_url`."""
    if isinstance(value, dict):
        return {
            key: mask_base_url(item) if key == "base_url" else mask_base_urls(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [mask_base_urls(item) for item in value]
    return value


def _is_sensitive_key(key: str) -> bool:
    # Leading and trailing `_` / `-` are sent as part of the name; they hide no
    # credential.
    name = key.casefold().lstrip("_-")
    # Tested before the trailing ones are cut: `token_env_` is no `_env` name.
    if name.replace("-", "_").endswith("_env"):
        return False
    name = name.rstrip("_-")
    normalized = name.replace("-", "_")
    parts = set(normalized.split("_"))
    return (
        name in _SECRET_KEY_NAMES
        or normalized in _SECRET_KEY_NAMES
        or bool(parts & {"token", "secret", "password"})
        or normalized.endswith("_api_key")
    )


def _redact_text(value: str) -> str:
    redacted = value
    for credential in sorted(_REGISTERED_CREDENTIALS, key=len, reverse=True):
        redacted = redacted.replace(credential, REDACTED)
    for pattern, replacement in _SECRET_TEXT_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


def _redact_headers(value: Any) -> Any:
    if not isinstance(value, dict):
        return REDACTED
    return {
        _redact_text(str(key)) if isinstance(key, str) else key: REDACTED
        for key in value
    }


def redact_secrets(value: Any) -> Any:
    if isinstance(value, dict):
        redacted: dict[Any, Any] = {}
        for key, item in value.items():
            safe_key = _redact_text(str(key)) if isinstance(key, str) else key
            if isinstance(key, str) and key.casefold() == "headers":
                redacted[safe_key] = _redact_headers(item)
            elif isinstance(key, str) and _is_sensitive_key(key):
                redacted[safe_key] = REDACTED
            else:
                redacted[safe_key] = redact_secrets(item)
        return redacted
    if isinstance(value, list):
        return [redact_secrets(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_secrets(item) for item in value)
    if isinstance(value, str):
        return _redact_text(value)
    return value


def redact_except_locales(text: str) -> str:
    """`redact_secrets`, unless locale names are all that it would mask."""
    # Same length, so a pattern's minimum still counts what follows the locale.
    rest = _LOCALE.sub("local", text)
    return text if redact_secrets(rest) == rest else str(redact_secrets(text))


def _mask_credential_strings(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: REDACTED
            if isinstance(key, str)
            and _is_sensitive_key(key)
            and (item is None or isinstance(item, str))
            else item
            if key in _EXPECTED_DATA_KEYS
            else _mask_credential_strings(item)
            for key, item in value.items()
        }
    if isinstance(value, list | tuple):
        return [_mask_credential_strings(item) for item in value]
    return value


def without_credentials(value: Any) -> Any:
    """`value` with each credential string masked, for a fingerprint.

    Keys are matched as by `redact_secrets`. Under such a key only a string
    or `null` is masked: an object or list is descended into and a number or
    boolean is kept, so a schema property named `token_type` or a
    `token_budget` still counts. `null` stands for a header value that the
    route hash already dropped. A value under `_EXPECTED_DATA_KEYS` is kept as
    written, strings included, except where that key is an alias or environment
    name of a config passed as `value`. Text is never matched: a digest of it
    leaks nothing, and texts that differ only in a secret-like word, such as
    `sk-SK` and `sk-IGNORE`, must hash apart.
    """
    hashed = _mask_credential_strings(value)
    if isinstance(value, dict):
        for section in _NAMED_SECTIONS:
            entries = value.get(section)
            if isinstance(entries, dict):
                for name, entry in entries.items():
                    # A `_` comment entry may be text: it stays as masked above.
                    if isinstance(entry, dict):
                        hashed[section][name] = without_credentials(entry)
    return hashed


def without_private_fields(value: Any) -> Any:
    """Remove every `_` key, at any depth, such as an input image's data.

    Not for a config or request that is saved or hashed: a deeper `_` key can
    be one that is sent (see `contracts.config_without_notes`).
    """
    if isinstance(value, dict):
        return {
            key: without_private_fields(item)
            for key, item in value.items()
            if not key.startswith("_")
        }
    if isinstance(value, list):
        return [without_private_fields(item) for item in value]
    return value


def printable(text: str) -> str:
    """Text safe for a terminal or CI log: a record is untrusted input, so every
    non-printable character, a newline or an escape sequence included, is
    shown as its backslash escape instead of being emitted."""
    return "".join(
        char if char.isprintable() else char.encode("unicode_escape").decode("ascii")
        for char in text
    )
