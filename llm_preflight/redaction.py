from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Sequence
from itertools import groupby
from operator import itemgetter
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
# The quote that closes a value: escaped as the opening one was, with no letter,
# digit or masked value behind it, which would leave a part of the value in clear.
_CLOSING_QUOTE = rf"(?P=escape)(?P=quote)(?![A-Za-z0-9]|{re.escape(REDACTED)})"
# The prefix of a bytes literal.
_BYTES_PREFIX = r"(?:br?|rb)"


def _plain_literal(group: str) -> str:
    """A quoted text that holds something and no header name, looked for ahead.

    Only before one is `b` a bytes prefix. Else its quote can be the one that
    opens the value of a header named in the text, and `b` is masked as a value,
    which leaves that header to be matched.
    """
    closing = rf"(?P={group}_escape)(?P={group})(?![A-Za-z0-9]|{re.escape(REDACTED)})"
    return (
        rf"(?P<{group}_escape>\\*)(?P<{group}>[\"'])"
        rf"(?:(?!{closing})\\*(?!x-api-key)[^\\\r\n])+"
        # It ends where `_QUOTED_VALUE` does: a backslash before a quote keeps
        # that quote from closing.
        rf"(?:{closing}|\\*(?=[\r\n])|\\*$)"
    )


# The patterns for quoted values are kept as text, which `re` compiles on first
# use and remembers: compiled here they would slow every start. Each needs an
# `x-api-key` in the text, so other text skips them.
_NAMES_X_API_KEY = re.compile(r"(?i)x-api-key")
# A bytes prefix where the bare pattern took it for a value.
_BYTES_LITERAL = rf"(?i)(?P<prefix>{_BYTES_PREFIX}){_plain_literal('literal')}"
_OPENING_QUOTE = (
    rf"(?P<opening>(?:{_BYTES_PREFIX}(?={_plain_literal('prefixed')}))?"
    r"(?P<escape>\\*)(?P<quote>[\"']))"
)
# The start of what a quoted value holds: a run of backslashes and one more.
_QUOTED_UNIT = rf"(?!{_CLOSING_QUOTE})\\*[^\\\r\n]"
# A quoted name is followed by `:` or `=`: `"x-api-key" header` is prose.
_NAME_QUOTE = r"(?P<name_quote>\\*[\"'](?=\s*[:=]))?"
# A tail ends before the next header name, so a run of names stays linear.
_TAIL_CHAR = r"(?!x-api-key)[A-Za-z0-9_-]"
# What `_QUOTED_X_API_KEY` masks, so that a name suffix is not taken for the value.
_QUOTED_AHEAD = (
    rf"(?:{_TAIL_CHAR})*{_NAME_QUOTE}(?:{_SEPARATOR}){_OPENING_QUOTE}{_QUOTED_UNIT}"
)
# A value with no quotes, with the words in front that are masked with it.
_BARE_VALUE = (
    rf"(?:{_LEAD}(?:{_SEPARATOR}))*"
    rf"(?:{re.escape(REDACTED)}|[._~:/+=-]*[A-Za-z0-9]{_CHAIN_CHAR}*)"
)
# A name tail and separator before a bare value, or else whatever touches the
# name. Separators alone are no value.
_X_API_KEY = re.compile(
    r"(?i)(?P<name>x-api-key)(?:"
    rf"(?P<tail>[A-Za-z0-9_-]*)(?P<separator>{_SEPARATOR})"
    # An already masked value counts, so a second pass keeps the name.
    rf"(?P<value>{_BARE_VALUE})"
    rf"|(?!{_QUOTED_AHEAD})(?P<attached>[._:/+=-]*[A-Za-z0-9]{_VALUE_CHAR}*))"
)
# A tail, already masked parts included.
_QUOTED_TAIL = rf"(?:{_TAIL_CHAR}|{re.escape(REDACTED)})*"
# A quoted value, up to its closing quote, else to the end of the line, that
# quote being cut off. Each repeat starts a whole run of backslashes, so nothing
# is left to backtrack to.
_QUOTED_VALUE = (
    rf"{_OPENING_QUOTE}(?:{_QUOTED_UNIT}[^\\\r\n\"']*)+"
    rf"(?:(?P<close>{_CLOSING_QUOTE})|\\*)"
)


# A quoted value as far as it goes without a header name: to its closing quote,
# to the next name and the quote in front of it, or to the end of the line.
_PLAIN_OPENING = rf"(?P<opening>{_BYTES_PREFIX}?(?P<escape>\\*)(?P<quote>[\"']))"
_PLAIN_UNIT = rf"(?:(?!{_CLOSING_QUOTE}|\\*[\"']x-api-key)\\*(?!x-api-key)[^\\\r\n])"
_PLAIN_VALUE = rf"{_PLAIN_OPENING}{_PLAIN_UNIT}+"


def _quoted_x_api_key(
    between: str, before: str = "", value: str = _QUOTED_VALUE
) -> str:
    """A name, `between` it and its value, and the quoted value.

    `before` narrows what stands in front of the name.
    """
    name = rf"{before}(?P<name>x-api-key)(?P<tail>{_QUOTED_TAIL})"
    return rf"(?i){name}{between}{value}"


# Only a quoted value: `"x-api-key": api_key` is code.
_QUOTED_X_API_KEY = _quoted_x_api_key(rf"{_NAME_QUOTE}(?P<separator>{_SEPARATOR})")
# A value on a later line than its name. The value of a header further up can be
# cut off and take this name with it, so this one is masked first. Only a value
# that holds no header name: masking it takes nothing from the patterns below.
_NEXT_LINE_X_API_KEY = _quoted_x_api_key(
    r"(?:\\*[\"'](?:\s*\])?(?=\s*[:=]))?"
    r"(?=[^\S\r\n]*(?:[:=]{1,3}[^\S\r\n]*)?[\r\n])"
    rf"(?P<separator>{_SEPARATOR})"
    rf"(?={_BYTES_PREFIX}?{_plain_literal('later')})"
)
# `headers["x-api-key"] = "..."`.
_SUBSCRIPT_X_API_KEY = _quoted_x_api_key(
    r"(?P<name_quote>\\*[\"']\s*\])(?P<separator>\s*[:=]{1,3}\s*)"
)


# `("x-api-key", "...")`. The `(` tells a pair from a list of header names.
def _paired_x_api_key(
    opened: str, comma_ahead: str, value_ahead: str, value: str = _QUOTED_VALUE
) -> str:
    """A `(` as `opened`, the name, a comma and the quoted value.

    `comma_ahead` and `value_ahead` narrow what stands there.
    """
    return (
        rf"(?i)(?P<pair>{opened}\s*{_BYTES_PREFIX}?\\*[\"'])"
        rf"(?P<name>x-api-key)(?P<tail>{_QUOTED_TAIL})(?P<name_quote>\\*[\"'])"
        rf"{comma_ahead}(?P<separator>\s*,\s*){value_ahead}{value}"
    )


_PAIRED_X_API_KEY = _paired_x_api_key(r"\(", "", "")
# A pair over more than one line, masked first as `_NEXT_LINE_X_API_KEY` is. The
# pattern itself asks for the line break: a pair on one line would take the `(`
# of the next one with it.
_NEXT_LINE_PAIR = _paired_x_api_key(
    r"\((?P<broken>[^\S\r\n]*[\r\n])?",
    r"(?(broken)|(?=[^\S\r\n]*(?:,[^\S\r\n]*)?[\r\n]))",
    rf"(?={_BYTES_PREFIX}?{_plain_literal('later')})",
)


# The token below a cut-off value that ends in `bearer` behind a non-ASCII letter.
_VALUE_BEHIND_BEARER = (
    r"(?<=[^\W\x00-\x7f])(?i:bearer)\s+(?P<value>[A-Za-z0-9._~+/=-]{16,})"
)
_NON_ASCII_BEARER = re.compile(r"[^\x00-\x7f](?i:bearer)")


# What follows a mask and keeps a value closed there: a quote and what comes after
# it, or one punctuation mark. Hidden, it would let the value run on next time.
_CLOSER = re.compile(r"\\*(?:[\"'][^A-Za-z0-9]?|[^A-Za-z0-9\\\"'])?")


def _hide_values(text: str, masked: str, patterns: Sequence[str] = ()) -> str:
    """`masked`, with what it still shows of the values found in `text` hidden.

    The values are those of `patterns`, else of the ones that `text` calls for.

    `masked` is `text` with parts replaced by `REDACTED`, so each stretch between
    those is found in `text` again, in order. It is placed both as early and as
    late as it fits, and a character is hidden if either place is in a value.
    """
    if not patterns:
        patterns = []
        if _NAMES_X_API_KEY.search(text):
            patterns += [_QUOTED_NAME_X_API_KEY, _PLAIN_PAIR, _BEHIND_CUT_OFF_X_API_KEY]
        if _NON_ASCII_BEARER.search(text):
            patterns.append(_VALUE_BEHIND_BEARER)
    hidden = bytearray(len(text))
    for pattern in patterns:
        for match in re.finditer(pattern, text):
            value = match.groupdict().get("value")
            # A match looked for ahead ends where it starts: its value does not.
            start, end = (
                match.span("value") if value else (match.end("opening"), match.end())
            )
            hidden[start:end] = b"\1" * (end - start)
    if 1 not in hidden:
        return masked
    stretches = masked.split(REDACTED)
    early, late = [], []
    at = 0
    for stretch in stretches:
        early.append(text.find(stretch, at))
        at = early[-1] + len(stretch)
    at = len(text)
    for stretch in reversed(stretches):
        late.append(text.rfind(stretch, 0, at))
        at = late[-1]
    shown: list[str] = []
    for stretch, first, last in zip(stretches, early, reversed(late), strict=True):
        marks = bytearray(
            (a | b) and not char.isspace() and char not in "()[]{}"
            for char, a, b in zip(
                stretch,
                hidden[first : first + len(stretch)],
                hidden[last : last + len(stretch)],
                strict=True,
            )
        )
        closer = _CLOSER.match(stretch) if shown else None
        if closer:
            marks[: closer.end()] = bytes(closer.end())
        shown.append(
            "".join(
                REDACTED if mark else "".join(char for char, _ in run)
                for mark, run in groupby(
                    zip(stretch, marks, strict=True), key=itemgetter(1)
                )
            )
        )
    return REDACTED.join(shown)


# The value of a header further up can be cut off, or end in a backslash. It then
# takes the quote in front of a later name for its closing one, and that name with
# it, which leaves the later value in clear. So the values behind such a name, and
# in a pair, are also found in the text as it came and hidden in what the patterns
# leave of them. Nothing the patterns do changes.
_QUOTED_NAME_X_API_KEY = _quoted_x_api_key(
    r"(?:\\*[\"'](?:\s*\])?(?=\s*[:=]))?" rf"(?P<separator>{_SEPARATOR})",
    before=r"(?<=[\"'])",
    value=_PLAIN_VALUE,
)
# The `(` is looked behind for: the value in front can end in it.
_PLAIN_PAIR = _paired_x_api_key(r"(?<=\()", "", "", _PLAIN_VALUE)


# A value cut off by the quote in front of a later name takes that quote for its
# closing one. What follows the later name is then a value with no quotes, which
# no pattern finds behind a quoted name.
_BEHIND_CUT_OFF_X_API_KEY = _quoted_x_api_key(
    r"(?:\\*[\"'](?:\s*\])?(?=\s*[:=,]))?" rf"(?P<separator>\s*,\s*|{_SEPARATOR})",
    value=(
        # The value can be cut off right behind its opening quote.
        rf"{_PLAIN_OPENING}{_PLAIN_UNIT}*\\*[\"']x-api-key{_QUOTED_TAIL}\\*[\"'](?:\s*\])?"
        rf"\s*[:=]{{1,3}}\s*(?P<value>{_BARE_VALUE})"
    ),
)


# A short token is told from prose by the header name and the quote around it,
# as in `"Authorization": "Bearer abc123"`. A pair needs its `(`, and its name
# can be `Proxy-Authorization` or a bytes literal.
_QUOTED_AUTHORIZATION = (
    r"(?i)(?P<head>(?:authorization(?:\\*[\"'](?:\s*\])?)?\s*[:=]{1,3}\s*(?:\[\s*)?"
    rf"|\(\s*{_BYTES_PREFIX}?\\*[\"'](?:proxy-)?authorization\\*[\"']\s*,\s*)"
    rf"{_BYTES_PREFIX}?\\*[\"']\s*bearer\s+)(?P<value>{_CHAIN_CHAR}+)"
)


# The forms below are hidden only once everything above has run, and each match is
# looked for ahead, so one that takes a header name for its value takes nothing
# from the mask or the match that finds what stands behind that name.
#
# `Authorization=Bearer abc123`: the `=` tells a header from prose, as a quoted
# name or token and a space written as `%20` do behind `:`, where the token holds
# `%` escapes too. The first lookahead leaves `Authorization: Bearer abc123`,
# with none of these, to the first pattern.
_LATE_AUTHORIZATION = (
    rf"(?i)(?=(?!authorization\s*(?::\s*)?bearer\s+{_CHAIN_CHAR})"
    r"authorization(?:\\*[\"'](?:\s*\])?)?\s*[:=]{1,3}\s*(?:\[\s*)?"
    rf"(?:{_BYTES_PREFIX}?\\*[\"']\s*)?bearer(?:\s|%20)+(?:\\*[\"'])?"
    rf"(?P<value>(?:{_CHAIN_CHAR}|%(?!20)[0-9a-f]{{2}})+))"
)
# Behind a cut-off value: a later name with `,` behind its quote, or one with the
# cutting quote only behind it and then `:` or `=`.
_LATER_NAME_X_API_KEY = _quoted_x_api_key(
    r"(?:\\*[\"'](?:\s*\])?(?=\s*[:=,]))?" rf"(?P<separator>\s*,\s*|{_SEPARATOR})",
    value=(
        rf"{_PLAIN_OPENING}{_PLAIN_UNIT}*"
        rf"(?:\\*[\"']x-api-key{_QUOTED_TAIL}\\*[\"'](?:\s*\])?\s*,"
        rf"|x-api-key{_QUOTED_TAIL}\\*[\"'](?:\s*\])?\s*[:=]{{1,3}})"
        rf"\s*(?P<value>{_BARE_VALUE})"
    ),
)
_LATER_NAME_X_API_KEY = f"(?i)(?={_LATER_NAME_X_API_KEY.removeprefix('(?i)')})"


# The pattern for `Authorization:` takes no `~`, so it leaves the token from there
# on. Removed once the other patterns have run, so the header names in what is
# removed have had their values masked.
_BEARER_TAIL = (
    rf"(?i)(?P<head>authorization\s*(?::\s*)?bearer\s+)(?:{re.escape(REDACTED)})?"
    rf"(?:~(?:{_VALUE_CHAR}|{re.escape(REDACTED)})*)+"
)


def _name_and_separator(match: re.Match[str]) -> str:
    """The header name, its tail where that is part of the name, and separator."""
    name, tail, separator = match["name"], match["tail"], match["separator"]
    bare = not tail.strip("_-")
    delimited = (
        tail.startswith(("_", "-"))
        and not _KEY_SHAPE.search(tail)
        and separator.strip() in {":", "="}
        and separator.splitlines() == [separator]
        # `tail= word` can be a key with base64 padding.
        and not (separator.startswith("=") and separator != "=")
    )
    kept = tail if bare or delimited else REDACTED
    return name + kept + (match.groupdict().get("name_quote") or "") + separator


def _mask_x_api_key(match: re.Match[str]) -> str:
    """Keep the header name, its tail included, and mask the value.

    `x-api-keyabc def` cannot be split into name and value, so both are masked.
    """
    if match["attached"] is not None:
        return match["name"] + REDACTED
    value = match["value"]
    is_prefix = re.compile(_BYTES_LITERAL).match(match.string, match.start("value"))
    if is_prefix and is_prefix["prefix"] == value:
        return _name_and_separator(match) + value
    return _name_and_separator(match) + REDACTED


# The words the later patterns need to mask a token on the next line.
_ENDS_IN_AUTH_WORD = re.compile(
    r"(?i)(?:bearer[:=]*|authorization(?:[^\S\r\n]*:)?)[^\S\r\n]*\Z"
)


def _mask_later_value(match: re.Match[str]) -> str:
    """Mask what the quotes hold and leave the rest to the patterns that follow.

    A value cut off behind `Bearer` or `Authorization` is left to them whole:
    they mask the token on the next line, which they can only tell by that word.
    """
    if not match["close"] and _ENDS_IN_AUTH_WORD.search(match[0]):
        return match[0]
    name_to_value = match.string[match.start() : match.start("opening")]
    return name_to_value + match["opening"] + REDACTED + (match["close"] or "")


def _mask_quoted_x_api_key(match: re.Match[str]) -> str:
    """Mask what the quotes hold and keep them."""
    pair = match.groupdict().get("pair") or ""
    opening, close = match["opening"], match["close"] or ""
    return pair + _name_and_separator(match) + opening + REDACTED + close


# Where a key ends. A non-ASCII letter behind it is no part of it, which `\b`
# alone does not see; `\b` stays for a `-` in front of such a letter.
_KEY_END = r"(?:(?a:\b)|\b)"
# In front of a key or `bearer`, `\b` does not see where a non-ASCII letter ends.
_BEHIND_LETTER = r"(?<=[^\W\x00-\x7f])"
# Behind a non-ASCII letter `sk-` also ends words, as in `Gdańsk-Sopot` or
# `使用sk-learn`. There it starts a key only if a run of letters and digits in it
# is 8 long and holds both, or is 32 long. `sk-SK.ISO88592` is still a locale.
_LOOKS_LIKE_A_KEY = (
    r"(?=sk-(?![A-Z]{2}\.(?i:iso|windows)[0-9]{4,6}(?![A-Za-z0-9_-]))"
    r"(?:[A-Za-z0-9]*[._-])*?"
    r"(?:(?=[A-Za-z0-9]{8})(?=[A-Za-z]*[0-9])(?=[0-9]*[A-Za-z])|[A-Za-z0-9]{32}))"
)
# Two capitals and then non-ASCII text are a locale name, not a key.
_SK_KEY = rf"sk-(?![A-Z]{{2}}[^\W\x00-\x7f])[A-Za-z0-9._-]+{_KEY_END}"
_KEYS = (
    _SK_KEY,
    rf"AIza[A-Za-z0-9_-]{{20,}}{_KEY_END}",
    rf"xai-[A-Za-z0-9_-]{{16,}}{_KEY_END}",
    rf"LLM_\d+_[A-Za-z0-9_-]{{16,}}{_KEY_END}",
)
_BEARER_VALUE = r"([A-Za-z0-9._~+/=-]{16,})"


_SECRET_TEXT_PATTERNS: list[
    tuple[re.Pattern[str], str | Callable[[re.Match[str]], str]]
] = [
    (
        re.compile(rf"(?i)(authorization\s*(?::\s*)?bearer\s+)({_VALUE_CHAR}+)"),
        rf"\g<1>{REDACTED}",
    ),
    (_X_API_KEY, _mask_x_api_key),
    (re.compile(rf"(?i)(\bbearer\s+){_BEARER_VALUE}"), rf"\g<1>{REDACTED}"),
    *((re.compile(rf"\b{key}"), REDACTED) for key in _KEYS),
]
# Masked last, and kept as text, which only non-ASCII text has `re` compile:
# a key can hold a header name, and masked earlier it would take the name from
# the patterns that mask the value behind it.
_BEHIND_LETTER_PATTERNS = (
    (rf"{_BEHIND_LETTER}((?i:bearer)\s+){_BEARER_VALUE}", rf"\g<1>{REDACTED}"),
    *(
        (rf"{_BEHIND_LETTER}{shape}{key}", REDACTED)
        for shape, key in zip((_LOOKS_LIKE_A_KEY, "", "", ""), _KEYS, strict=True)
    ),
)
# The patterns above, between those for quoted values: what runs after them only
# masks more.
_ALL_TEXT_PATTERNS: list[
    tuple[re.Pattern[str] | str, str | Callable[[re.Match[str]], str]]
] = [
    (_NEXT_LINE_X_API_KEY, _mask_later_value),
    (_NEXT_LINE_PAIR, _mask_later_value),
    *_SECRET_TEXT_PATTERNS,
    (_QUOTED_X_API_KEY, _mask_quoted_x_api_key),
    # Again: a `b` kept above lets the quoted pattern mask the name behind it,
    # and only then is the tail holding that name seen to be no part of a name.
    (_X_API_KEY, _mask_x_api_key),
    (_QUOTED_X_API_KEY, _mask_quoted_x_api_key),
    (_PAIRED_X_API_KEY, _mask_quoted_x_api_key),
    (_SUBSCRIPT_X_API_KEY, _mask_quoted_x_api_key),
]


# `sk-SK` names the Slovak locale but reads like a key.
_LOCALE = re.compile(r"(?a:\b)sk-[A-Z]{2}(?=(?:\.[a-z0-9]{1,5})?(?:[/:`]|$))")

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


def _redact_text(
    value: str,
    patterns: Sequence[
        tuple[re.Pattern[str] | str, str | Callable[[re.Match[str]], str]]
    ] = _ALL_TEXT_PATTERNS,
) -> str:
    redacted = value
    for credential in sorted(_REGISTERED_CREDENTIALS, key=len, reverse=True):
        redacted = redacted.replace(credential, REDACTED)
    masked = _redact_until_stable(redacted, patterns)
    if patterns is not _ALL_TEXT_PATTERNS:
        return masked
    later = []
    if _NAMES_X_API_KEY.search(redacted):
        later.append(_LATER_NAME_X_API_KEY)
    if "authorization" in redacted.casefold():
        later.append(_LATE_AUTHORIZATION)
    # A mask, theirs or one from above, can let these and the patterns above
    # reach further, so each round reads what the last one printed, until a round
    # finds nothing new, three times at most. With no pattern `_hide_values`
    # would pick its own.
    text = redacted
    # Also before the late patterns: one can mask the header name a tail is found by.
    masked = _without_bearer_tails(text, masked)
    for _ in range(3 if later else 0):
        wider = _hide_values(text, masked, later)
        if wider == text:
            break
        if wider != masked:
            wider = _redact_until_stable(wider, patterns)
        text = masked = wider
    return _without_bearer_tails(text, masked)


def _without_bearer_tails(text: str, masked: str) -> str:
    """`masked` without what `_BEARER_TAIL` finds in it, if `text` has a header."""
    if "authorization" not in text.casefold():
        return masked
    return re.sub(_BEARER_TAIL, rf"\g<head>{REDACTED}", masked)


def _redact_until_stable(
    text: str,
    patterns: Sequence[
        tuple[re.Pattern[str] | str, str | Callable[[re.Match[str]], str]]
    ],
) -> str:
    redacted, more = _redact_once(text, patterns)
    # What the patterns and `_hide_values` masked can let them reach further, so a
    # second pass would change the text: run again until it does not, three times at
    # most.
    for _ in range(3 if more else 0):
        previous = redacted
        redacted, _more = _redact_once(previous, patterns)
        if redacted == previous:
            break
    return redacted


def _redact_once(
    text: str,
    patterns: Sequence[
        tuple[re.Pattern[str] | str, str | Callable[[re.Match[str]], str]]
    ],
) -> tuple[str, bool]:
    """`text` masked once, and whether another run could mask more."""
    redacted = text
    named = _NAMES_X_API_KEY.search(redacted)
    for pattern, replacement in patterns:
        if named or not isinstance(pattern, str):
            redacted = re.sub(pattern, replacement, redacted)
    masked = redacted
    # Not in the JSON form, where a value would run past an escaped newline.
    hides = patterns is _ALL_TEXT_PATTERNS and (named or not text.isascii())
    if hides:
        redacted = _hide_values(text, redacted)
    if not redacted.isascii():
        for behind, replacement in _BEHIND_LETTER_PATTERNS:
            redacted = re.sub(behind, replacement, redacted)
    # Last, so that it only adds to what is masked: run earlier, it would change
    # which characters `_hide_values` leaves in front of a value.
    if patterns is _ALL_TEXT_PATTERNS and "authorization" in text.casefold():
        redacted = re.sub(_QUOTED_AUTHORIZATION, rf"\g<head>{REDACTED}", redacted)
        # Another mask can take the header name, so the value is found in `text` too.
        redacted = _hide_values(text, redacted, [_QUOTED_AUTHORIZATION])
    more = redacted != masked or (
        hides and _hide_values(redacted, redacted) != redacted
    )
    return redacted, more


def redact_as_json_writes(text: str) -> str:
    """`text` with what only its JSON form shows to be a key masked too.

    JSON writes `é` as `\\u00e9`, which ends a word where `é` does not. The
    quoted `x-api-key` patterns are left to the plain text: escaped newlines
    would carry them past the end of their line.
    """
    written = json.dumps(text)[1:-1]
    masked = _redact_text(written, _SECRET_TEXT_PATTERNS)
    if masked == written:
        return text
    try:
        return str(json.loads(f'"{masked}"'))
    except ValueError:
        return REDACTED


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
