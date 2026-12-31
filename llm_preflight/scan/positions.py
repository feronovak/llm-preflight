"""Where a source file names a model, as exact text spans.

A model is found by its position: a config key with a word such as `model`,
`models` or `modelname`, a Python model argument, assignment or default, or an SDK call shape.
Elsewhere only a known ID is reported: bundled, or of a known family. The audit and
the retirement fix read the same spans, so what is edited is what is reported.
Nothing here imports or runs the scanned code.
"""

from __future__ import annotations

import re
from bisect import bisect_left
from collections.abc import Iterator
from functools import cached_property, lru_cache, partial
from itertools import accumulate
from typing import NamedTuple

from .. import pricing, retirements
from ..model_data import BUNDLED_MODEL_FAMILIES, ROUTE_PROVIDERS
from ..redaction import redact_secrets

# Azure, Bedrock and Vertex AI retire on dates of their own: no verdict.
KNOWN_ROUTES = {*ROUTE_PROVIDERS, "azure", "azure_ai", "bedrock", "vertex_ai"}


def _model_prefix() -> re.Pattern[str]:
    """How a string that names a known family starts, on any known route."""
    routes = "|".join(map(re.escape, KNOWN_ROUTES))
    families = BUNDLED_MODEL_FAMILIES.values()
    under_models = "|".join(
        start for row in families if row.get("models_path") for start in row["names"]
    )
    names = "|".join(
        start + then for row in families for start, then in row["names"].items()
    )
    return re.compile(
        r"^(?:openrouter/(?:[A-Za-z0-9_-]+/)?)?"
        rf"(?:(?:{routes})/|models/(?={under_models}))?(?:{names})",
        re.IGNORECASE,
    )


MODEL_PREFIX = _model_prefix()
# Vertex AI writes a model's date after `@`. The value is the ID before it.
DATE_SUFFIX = r"(?:@[0-9]{8})?"
QUOTED_ID = re.compile(
    r"(?P<quote>['\"])(?P<value>[A-Za-z0-9][A-Za-z0-9._:/-]*)"
    + DATE_SUFFIX
    + r"(?P=quote)"
)
_DATED_ID = re.compile(r"(?P<value>[A-Za-z0-9][A-Za-z0-9._:/-]*)@[0-9]{8}")
# A key that ends in one of these describes a model; it does not name one.
NOT_A_NAME = {
    "class",
    "config",
    "description",
    "dir",
    "directory",
    "error",
    "family",
    "file",
    "format",
    "help",
    "kind",
    "label",
    "message",
    "path",
    "paths",
    "prompt",
    "provider",
    "size",
    "type",
    "types",
    "uri",
    "url",
    "version",
}
# A key with one of these names a credential and not a model, so only a bundled
# ID is read from it by position. This keeps `MODEL_API_KEY` out of the counts.
# It is not a safety measure: the audit names only bundled models anyway.
_SECRET_PARTS = ("apikey", "credential", "passphrase", "passwd", "password", "secret")
# Whole words.
_SECRET_WORDS = {
    "access",
    "auth",
    "authorization",
    "bearer",
    "cred",
    "creds",
    "jwt",
    "oauth",
    "pass",
    "passcode",
    "pin",
    "pw",
    "pwd",
    "sas",
    "signature",
}
# `model`, `models`, `model2` and one-word forms such as `llmmodel` or `modelname`.
MODEL_WORD = re.compile(r"[a-z0-9]*model(?:s|names?|ids?)?[0-9]*")
RUNTIME_ARGUMENTS = {"model", "model_id", "model_name"}
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]*")
_MAX_ID_LENGTH = 128
_NEWLINE = re.compile(r"\r\n|\r|\n")
_FILE_NAME = re.compile(
    r"\.(?:bin|ckpt|csv|gguf|h5|joblib|js|json|md|onnx|pkl|pt|pth|py|safetensors|"
    r"toml|ts|txt|yaml|yml)$",
    re.IGNORECASE,
)
_VARIABLE_NAME = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+")
_TEMPLATE = re.compile(r"\$\{|\{\{|\$\(|^\$[A-Za-z_]|^process\.env\b")


class Position(NamedTuple):
    line: int
    start: int
    end: int
    value: str
    kind: str  # reference, runtime_built or skipped
    by_position: bool = True


class Hit(NamedTuple):
    """A value found at a model position, before it is classed."""

    start: int
    end: int
    value: str
    key: str
    runtime: bool = False
    nested: bool = False  # a value in a mapping under a model key: counted only


@lru_cache(maxsize=4096)  # a file repeats the same few keys
def key_words(key: str) -> tuple[str, ...]:
    spaced = re.sub(r"([a-z0-9])([A-Z])|([A-Z])(?=[A-Z][a-z])", r"\1\3 \2", key)
    return tuple(word for word in re.split(r"[_\-.\s]+", spaced.casefold()) if word)


@lru_cache(maxsize=4096)
def is_model_key(key: str) -> bool:
    # The first test spares most keys the split.
    return "model" in key.casefold() and any(map(MODEL_WORD.fullmatch, key_words(key)))


@lru_cache(maxsize=4096)
def marks_secret(key: str) -> bool:
    # `token2` is `token`; a word that is only a number drops out.
    words = [w for word in key_words(key) if (w := word.rstrip("0123456789"))]
    return any(
        word in _SECRET_WORDS
        or word.endswith(("key", "keys", "token", "tokens"))
        or any(part in word for part in _SECRET_PARTS)
        for word in words
    )


def names_model(key: str) -> bool:
    return is_model_key(key) and not marks_secret(key)


@lru_cache(maxsize=1)  # the bundled tables never change while running
def bundled_ids() -> frozenset[str]:
    """Every ID a bundled price or retirement row has, case-folded."""
    return frozenset(
        model.casefold()
        for table in (pricing.PUBLIC_PRICING, retirements.PUBLIC_RETIREMENTS)
        for _, model in table
    )


def is_bundled(value: str) -> bool:
    return value.casefold() in bundled_ids()


def is_known_id(value: str, bundled: frozenset[str]) -> bool:
    """A bundled ID or a known family's name, also behind a known route."""
    return bool(MODEL_PREFIX.match(value)) or has_row(value, bundled)


def is_known_plain(value: str, bundled: frozenset[str]) -> bool:
    """A known ID that unquoted text can be: `O3` is also a compiler option."""
    return ("-" in value or "/" in value) and is_known_id(value, bundled)


def before_date(value: str, bundled: frozenset[str]) -> str | None:
    """The known ID of a whole `ID@` with eight digits, which `O3` alone is not."""
    found = _DATED_ID.fullmatch(value)
    return found["value"] if found and is_known_id(found["value"], bundled) else None


def has_row(value: str, bundled: frozenset[str]) -> bool:
    """Whether a bundled row has this ID, also behind a known route."""
    route, slash, model = value.casefold().rpartition("/")
    ok = not slash or route in KNOWN_ROUTES or re.match(r"openrouter(/[^/]*)?$", route)
    return bool(ok) and model in bundled


def _describes(key: str) -> bool:
    """Whether a key's last word says it describes a model and does not name one."""
    words = key_words(key)
    return bool(words) and words[-1] in NOT_A_NAME


def hit_kind(hit: Hit, bundled: frozenset[str]) -> str | None:
    """How a value at a model key is reported; None when it is not reported."""
    if not (is_model_key(hit.key) or hit.runtime or hit.nested):
        return None
    value = hit.value
    if redact_secrets(value) != value:
        return None
    if marks_secret(hit.key):
        return _secret_kind(hit, bundled)
    if hit.nested:
        described = _describes(hit.key)
        text = any(character.isalpha() for character in value)
        counted = text and not described and not _is_label(hit)
        return "skipped" if counted else None
    return _literal_kind(hit, bundled)


def _literal_kind(hit: Hit, bundled: frozenset[str]) -> str | None:
    """Distinguish a direct model value from a template, label or file."""
    value = hit.value
    known = is_known_id(value, bundled)
    token = bool(_TOKEN.fullmatch(value)) and len(value) <= _MAX_ID_LENGTH
    if _describes(hit.key) and not known:
        return None
    if hit.runtime or _TEMPLATE.search(value):
        return "runtime_built"
    if known and token:
        return "reference"
    if not any(character.isalpha() for character in value):
        return None
    named = any(character.isdigit() or character == "-" for character in value)
    if token and named and "://" not in value and not _FILE_NAME.search(value):
        return "reference"
    return "skipped"


def _secret_kind(hit: Hit, bundled: frozenset[str]) -> str | None:
    """The kind of a value under a secret-marked key, whose name is withheld.

    A family prefix is no proof here: `o1-…` can start a password. Quoted
    family strings are still reported by `_family_strings`. A value that is not
    reported is counted where the key holds a model: `first_pass_model`, or an
    entry below a model key.
    """
    if is_model_key(hit.key) and not hit.nested and has_row(hit.value, bundled):
        return "reference"
    if hit.nested:
        # A description, or the name of the variable that holds a credential.
        if _describes(hit.key) or _VARIABLE_NAME.fullmatch(hit.value):
            return None
    elif not MODEL_WORD.fullmatch(key_words(hit.key)[-1]):
        return None
    if hit.runtime or _TEMPLATE.search(hit.value):
        return "runtime_built"
    if _is_label(hit):
        return None
    return "skipped" if any(character.isalpha() for character in hit.value) else None


def _is_label(hit: Hit) -> bool:
    """Several words inside a mapping describe a model, unless they are a template."""
    words = len(hit.value.split())
    return hit.nested and words > 1 and not _TEMPLATE.search(hit.value)


def line_starts(text: str) -> list[int]:
    """Offsets where each line begins, counted as Python counts lines.

    A form feed or a Unicode separator ends no line.
    """
    return [0, *map(re.Match.end, _NEWLINE.finditer(text))]


def split_lines(text: str) -> Iterator[tuple[int, str]]:
    starts = accumulate(map(len, text.splitlines(keepends=True)), initial=0)
    # There is one start more than there are lines: where the text ends.
    return zip(starts, text.splitlines(), strict=False)


def nested_hit(hit: Hit) -> Hit:
    return hit._replace(nested=True)


def quoted_hit(offset: int, quoted: str, key: str) -> Hit:
    return Hit(offset + 1, offset + len(quoted) - 1, quoted[1:-1], key)


# YAML: line by line, since a bare value ends with its line.

STRING = r"\"(?:[^\"\\]|\\.)*\"|'[^']*'"
_YAML_BLANK = re.compile(r"(?:\s+|#[^\n]*)*")
YAML_NOT_TEXT = {"", "~", "null", "true", "false"}
# The key and the value of one entry of an object written as `{...}`. A bare
# value ends where a comment starts.
_PAIR_KEY = re.compile(r"\"[^\"\n]*\"|'[^'\n]*'|[\w$.\-]+")
_PAIR_STRING = r"(?P<string>" + STRING + r"|`[^`]*`)"
_YAML_PAIR_VALUE = re.compile(
    _PAIR_STRING + r"|(?P<bare>[^\s,{}\[\]\"'`#](?:(?![ \t]#)[^,{}\[\]\n])*)"
)
_SCRIPT_PAIR_VALUE = re.compile(
    _PAIR_STRING + r"|(?P<bare>[^\s,{}\[\]\"'`](?:(?!//|/\*)[^,{}\[\]\n])*)"
)


def _past_yaml_blank(text: str, position: int) -> int:
    """The first offset from `position` that is no space and no YAML comment."""
    # The pattern can match nothing, so `match` never returns None.
    return _YAML_BLANK.match(text, position).end()  # type: ignore[union-attr]


def pair_hits(
    text: str, offset: int, read: ScriptReading | None = None
) -> Iterator[Hit]:
    """The entries of the `{...}` at `offset`, up to the first nested value.

    `read` is given for a script. A bare value is text in YAML only; in a script
    it is a name.
    """
    yaml = read is None
    past = partial(_past_yaml_blank, text) if read is None else read.past_blank
    pattern = _YAML_PAIR_VALUE if yaml else _SCRIPT_PAIR_VALUE
    position = past(offset + 1)
    while entry := _PAIR_KEY.match(text, position):
        # The key of the mapping does not change how its entries are read.
        if read and read.again(position, "model"):
            return
        colon = past(entry.end())
        # Asked first: a value read for every key takes quadratic time.
        if not text.startswith(":", colon):
            return
        found = pattern.match(text, past(colon + 1))
        if not found:
            return
        position = past(found.end())
        if not text.startswith((",", "}"), position):
            return
        key = entry[0].strip("\"'")
        if string := found["string"]:
            yield nested_hit(quoted_hit(found.start("string"), string, key))
        elif yaml:
            value = found["bare"].rstrip()
            if value.casefold() not in YAML_NOT_TEXT:
                start = found.start("bare")
                yield nested_hit(Hit(start, start + len(value), value, key))
        if text.startswith("}", position):
            return
        position = past(position + 1)


_SCRIPT_BLANK = re.compile(r"(?:\s+|//[^\n]*)*")


def _reads_like(key: str) -> tuple[bool, bool, bool]:
    """What of a model key decides how its value is reported."""
    last = key_words(key)[-1]
    return marks_secret(key), _describes(key), bool(MODEL_WORD.fullmatch(last))


class ScriptReading:
    """One script as it is read: its comments, and the places values were read from.

    Keys inside one comment go on at the same place, and reading it again for
    each takes time with the square of the file, for the same result.
    """

    def __init__(self, text: str) -> None:
        self.text = text
        self.places: set[tuple[int, tuple[bool, bool, bool]]] = set()
        self.done = 0  # where the last expression with a string stopped
        # Where reading goes on after the comments passed so far.
        self._landed: dict[int, int] = {}

    @cached_property
    def _closes(self) -> list[int]:
        """Where each `*/` is."""
        return [match.start() for match in re.finditer(r"\*/", self.text)]

    def past_blank(self, position: int) -> int:
        """The first offset from `position` that is no space and no comment.

        A `/*` that never closes is no comment. Searching and passing over the
        same comments for every key is too slow.
        """
        text, landed = self.text, self._landed
        passed = []
        while True:
            # The pattern can match nothing, so `match` never returns None.
            position = _SCRIPT_BLANK.match(text, position).end()  # type: ignore[union-attr]
            if not text.startswith("/*", position):
                break
            closes = self._closes
            index = bisect_left(closes, position + 2)
            if index == len(closes):
                break
            position = closes[index] + 2
            if position in landed:
                position = landed[position]
                break
            passed.append(position)
        for after in passed:
            landed[after] = position
        return position

    def again(self, position: int, key: str) -> bool:
        place = (position, _reads_like(key))
        if place in self.places:
            return True
        self.places.add(place)
        return False
