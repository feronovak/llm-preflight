"""Reading each format: JSON, TOML and scripts here, the others beside it."""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Iterable, Iterator
from itertools import pairwise

from .files import ENV_TEMPLATES
from .positions import (
    DATE_SUFFIX,
    QUOTED_ID,
    STRING,
    Hit,
    Position,
    ScriptReading,
    before_date,
    bundled_ids,
    hit_kind,
    is_bundled,
    is_known_id,
    is_known_plain,
    is_model_key,
    line_starts,
    marks_secret,
    names_model,
    nested_hit,
    pair_hits,
    quoted_hit,
    split_lines,
)
from .python import SDK_SHAPES, SourceFile, joined_literals, python_hits, python_names
from .yaml import known_words, yaml_hits, yaml_keys

# A file holding none of these words has no model position, so it is not parsed.
_CLUES = {"model"} | {
    str(
        shape["model_arg"] if isinstance(shape["model_arg"], str) else shape["callable"]
    ).casefold()
    for shape in SDK_SHAPES
}
_JS_SUFFIXES = {".js", ".mjs", ".cjs", ".ts", ".tsx"}
_YAML_SUFFIXES = {".yaml", ".yml"}
_ENV_ENTRY = re.compile(
    rf"^\ufeff?[ \t]*(?:export[ \t]+)?(?P<key>\w+)[ \t]*=[ \t]*"
    rf"(?P<value>{STRING}|[^\s#\"']+(?=[ \t\r]*$|[ \t]+#))",
    re.MULTILINE,
)
_ENV_ITEM = re.compile(r"[\w.:/@-]+")
_ENV_LIST = re.compile(
    rf"{_ENV_ITEM.pattern}(?:[ \t]*,[ \t]*{_ENV_ITEM.pattern})+(?:[ \t]*,)?"
)
_BACKTICKED = re.compile(
    r"`(?P<value>[A-Za-z0-9][A-Za-z0-9._:/-]*)" + DATE_SUFFIX + "`"
)
_YAML_MODEL = re.compile(
    r"\bmodel(?:_id)?\s*:\s*(?P<value>[A-Za-z0-9][A-Za-z0-9._:/-]*)"
)


def scan_positions(source: str | SourceFile, suffix: str) -> list[Position]:
    """Every model reference, runtime-built model and skipped value in `source`."""
    source = SourceFile.of(source)
    text = source.text
    suffix = suffix.casefold()
    starts = line_starts(text)
    found: dict[tuple[int, int], Position] = {}
    covered: list[tuple[int, int]] = []
    bundled = bundled_ids()
    family = list(_family_strings(text, suffix, bundled))
    hits = list(_position_hits(source, suffix, bundled))
    if suffix in _YAML_SUFFIXES:
        long = {hit.start for hit in hits if len(hit.value.splitlines()) > 1}
        family = [item for item in family if item[0] not in long]
    family += _plain_ids(text, hits, bundled)
    ends = {start: end for start, end, _ in family}
    kinds: dict[tuple[str, str, bool, bool], str | None] = {}
    # Nested values come last: one already reported is not counted again.
    for hit in sorted(hits, key=lambda item: item.nested):
        alike = (hit.value, hit.key, hit.runtime, hit.nested)
        if alike not in kinds:  # a file repeats the same few values
            kinds[alike] = hit_kind(hit, bundled) if hit.key else None
        kind = kinds[alike]
        # A value counted without its name is one the family rule may report.
        unnamed = hit.nested or (kind != "reference" and marks_secret(hit.key))
        if kind is None or (unnamed and hit.start in ends):
            continue
        end = ends.get(hit.start, hit.end)
        if kind == "reference" and end < hit.end and text[end] == "@":
            continue  # `gpt-4@001` keeps the verdict of `gpt-4`
        line = bisect_right(starts, hit.start)
        span = (hit.start, hit.end)
        # Two keys can read one value: a reference is not hidden by a count.
        if span not in found or (kind == "reference" != found[span].kind):
            found[span] = Position(line, hit.start, hit.end, hit.value, kind)
        if kind == "reference":
            covered.append(span)
    covered.sort()
    begins = [start for start, _ in covered]
    for start, end, value in family:
        index = bisect_right(begins, start) - 1
        if (index >= 0 and start < covered[index][1]) or (start, end) in found:
            continue
        line = bisect_right(starts, start)
        found[(start, end)] = Position(
            line, start, end, value, "reference", by_position=False
        )
    return sorted(found.values(), key=lambda item: (item.start, item.end))


def _plain_ids(
    text: str, hits: list[Hit], bundled: frozenset[str]
) -> Iterator[tuple[int, int, str]]:
    """Known IDs that are a whole value: without a key, or dated under any key."""
    withheld: set[int] | None = None  # where a key that marks a credential reads
    for hit in hits:
        model = "@" in hit.value and before_date(hit.value, bundled)
        if model and text.startswith(hit.value, hit.start):
            if withheld is None:
                withheld = {h.start for h in hits if h.key and marks_secret(h.key)}
            if hit.start not in withheld:
                yield hit.start, hit.start + len(model), model
                continue
        if not hit.key and is_known_plain(hit.value, bundled):
            yield hit.start, hit.end, hit.value


def _family_strings(
    text: str, suffix: str, bundled: frozenset[str]
) -> Iterator[tuple[int, int, str]]:
    """Strings with a known ID, wherever they are on a line."""
    matches = list(QUOTED_ID.finditer(text))
    if suffix in _JS_SUFFIXES:
        matches.extend(_BACKTICKED.finditer(text))
    known = [(*match.span("value"), match["value"]) for match in matches]
    # One search of the text spares most files the walk over their lines.
    if suffix in _YAML_SUFFIXES and "model" in text and _YAML_MODEL.search(text):
        for offset, line in split_lines(text):
            if "model" in line:
                for match in _YAML_MODEL.finditer(line.split("#", 1)[0]):
                    start, end = match.span("value")
                    known.append((offset + start, offset + end, match["value"]))
    return (item for item in known if is_known_id(item[2], bundled))


def _position_hits(
    source: SourceFile, suffix: str, bundled: frozenset[str]
) -> Iterable[Hit]:
    text = source.text
    if f".env{suffix}" in ENV_TEMPLATES:
        return _env_hits(text)
    known = known_words(text, bundled) if suffix in _YAML_SUFFIXES else set()
    folded = text.casefold()
    if not known and not any(clue in folded for clue in _CLUES):
        return []
    return _format_hits(source, suffix, known)


def _format_hits(source: SourceFile, suffix: str, known: set[str]) -> Iterable[Hit]:
    text = source.text
    if suffix == ".py":
        hits = python_hits(source)
        return _script_hits(_PYTHON_NOTE.sub(_blanked, text)) if hits is None else hits
    if suffix in _JS_SUFFIXES:
        return _script_hits(text)
    if suffix in _YAML_SUFFIXES:
        return yaml_hits(text, known)
    if suffix in _TOKEN_FORMATS:
        hits = list(_token_hits(text, suffix))
        return [*hits, *_toml_table_hits(text)] if suffix == ".toml" else hits
    return []


def _env_hits(text: str) -> Iterator[Hit]:
    """The values of an env template; one under another key has no key here."""
    for entry in _ENV_ENTRY.finditer(text):
        key = entry["key"] if is_model_key(entry["key"]) else ""
        listed = _ENV_LIST.fullmatch(entry["value"].strip("\"'").strip())
        if listed and not marks_secret(entry["key"]):
            for item in _ENV_ITEM.finditer(text, *entry.span("value")):
                yield Hit(*item.span(), item[0], key)
            continue
        if entry["value"][0] in "\"'":
            yield quoted_hit(entry.start("value"), entry["value"], key)
        else:
            yield Hit(*entry.span("value"), entry["value"], key)


# JSON and TOML: one token reader, for the models and for the keys.

# An unclosed string runs to the end of its line, or of the file for a block,
# so that it is read once.
_JSON_TOKEN = re.compile(
    r'(?P<string>"[^"\\\n]*(?:\\.[^"\\\n]*)*")|(?P<unclosed>"[^"\\\n]*(?:\\.[^"\\\n]*)*)'
    r"|(?P<comment>//[^\n]*|/\*(?s:.*?)(?:\*/|\Z))"
    r"|(?P<punct>[\[\]{}:,])|(?P<bare>[^\s\[\]{}:,\"/]+)"
)
_TOML_TOKEN = re.compile(
    # A block may end in one or two quotes of its own, before the closing three.
    r'(?P<block>"""[^"\\]*(?:(?:\\(?s:.)|"(?!""))[^"\\]*)*(?:"{3,5}|\\?\Z)'
    r"|'''(?s:.*?)(?:'{3,5}|\Z))"
    r"|(?P<string>\"[^\"\\\n]*(?:\\.[^\"\\\n]*)*\"|'[^'\n]*')"
    r"|(?P<unclosed>\"[^\"\\\n]*(?:\\.[^\"\\\n]*)*|'[^'\n]*)"
    r"|(?P<comment>#[^\n]*)"
    r"|(?P<punct>[\[\]{}=,])|(?P<bare>[^\s\[\]{}=,\"'#]+)"
)
# Each format's tokens and the sign between a key and its value.
_TOKEN_FORMATS = {".json": (_JSON_TOKEN, ":"), ".toml": (_TOML_TOKEN, "=")}


def _tokens(text: str, suffix: str) -> Iterator[re.Match[str]]:
    """The tokens of JSON or TOML, comments left out."""
    pattern = _TOKEN_FORMATS[suffix][0]
    return (m for m in pattern.finditer(text) if m.lastgroup != "comment")


def _token_hits(text: str, suffix: str) -> Iterator[Hit]:
    """The values at model keys: the key is the token before the separator.

    The tokens are read once and not kept, so a large file costs little memory.
    """
    separator = _TOKEN_FORMATS[suffix][1]
    # For each open bracket, the model key whose list or mapping it opens.
    opened: list[tuple[str, str | None]] = []
    name = previous = None
    for token in _tokens(text, suffix):
        value = token.group()
        entry = key = None  # `entry` is what this value is assigned to
        if name and previous and previous.group() == separator:
            entry = name.group().strip("\"'")
            if name.lastgroup in ("string", "bare") and is_model_key(entry):
                key = entry
        if token.lastgroup == "string":
            bracket, above = opened[-1] if opened else ("", None)
            if above is not None and bracket == "[":
                yield quoted_hit(token.start(), value, above)
            elif above is not None and entry is not None:  # an entry of a mapping
                yield nested_hit(quoted_hit(token.start(), value, entry))
            if key is not None:
                yield quoted_hit(token.start(), value, key)
        elif value in ("[", "{"):
            read = key is not None and (value == "[" or names_model(key))
            opened.append((value, key if read else None))
        elif value in ("]", "}") and opened:
            opened.pop()
        name, previous = previous, token


_TOML_HEADER = re.compile(r"\[+([\w.\-\"' ]+)\]+[ \t]*(?:#.*)?")
_TOML_ENTRY = re.compile(
    r"[ \t]*(?P<key>[\w.\-\"']+)[ \t]*=[ \t]*"
    r"(?P<value>\"(?:[^\"\\]|\\.)*\"|'[^']*')"
)


def _toml_table_hits(text: str) -> Iterator[Hit]:
    """The strings of a table named for models, such as `[models]`."""
    listed = False
    for offset, line in split_lines(text):
        if header := _TOML_HEADER.fullmatch(line):
            listed = names_model(header[1].split(".")[-1].strip(" \"'"))
        elif listed and (entry := _TOML_ENTRY.match(line)):
            key = entry["key"].strip("\"'")
            start = offset + entry.start("value")
            yield nested_hit(quoted_hit(start, entry["value"], key))


# JavaScript and TypeScript, and Python that does not parse.

_SCRIPT_STRING = STRING + r"|`(?:[^`\\]|\\.)*`"
_SCRIPT_KEY = re.compile(
    r"(?<![\w$.\-])(?P<key>\"[\w$.\-]+\"|'[\w$.\-]+'|[A-Za-z_$][\w$.]*)"
    r"\??[ \t]*(?::[ \t]*string[ \t]*(?==))?(?:=(?![=>])|:)[ \t]*"
)
_SCRIPT_COMMENT = re.compile(r"[\"'`]|//|/\*")
_SCRIPT_QUOTED = re.compile(_SCRIPT_STRING)
_SCRIPT_ENV = re.compile(r"(?:process|import\.meta)\.env(?:\.\w+|\[[^\]]*\])")
# One operand: a string, or a name with what is looked up or called on it.
# What is in the brackets is short, with calls one deep, so that a try costs little.
_SCRIPT_OPERAND = re.compile(
    rf"(?P<string>{_SCRIPT_STRING})|-?[0-9][\w.]*|!*[A-Za-z_$][\w$]*"
    r"(?:\??\.[A-Za-z_$][\w$]*"
    r"|(?:\?\.)?(?:\([^()\n]{0,100}(?:\([^()\n]{0,100}\)[^()\n]{0,100}){0,4}\)"
    r"|\[[^\[\]\n]{0,100}\])){0,12}"
)
_SCRIPT_STEP = re.compile(r"\|\||&&|\?\?|\?(?![.?])|:|===|!==|==|!=|[<>]=?")
# What after a string shows that it is only a part of the value.
_SCRIPT_PART = ("+", ".", "[", "(", "?.")
# One item of a list, with the brackets in it followed four deep. Each character
# is read one way only, so an item that does not end is given up in linear time;
# a `//` comment therefore always runs to the end of its line.
_ITEM_PART = (
    rf"\\.|{_SCRIPT_STRING}|//[^\n]*(?![^\n])|/\*(?:[^*]|\*(?!/)){{0,1000}}\*/|/(?![/*])"
    r"|[^()\[\]{},;\"'`/\\]"
)
_ITEM_REST = rf"(?:{_ITEM_PART})*"
for _ in range(4):
    _ITEM_REST = rf"(?:{_ITEM_PART}|[(\[{{](?:[,;]|{_ITEM_REST[3:-2]})*[)\]}}])*"
_SCRIPT_ITEM = re.compile(rf"(?P<string>{_SCRIPT_STRING})?{_ITEM_REST}")
_NAMES = re.compile(r"[\w$\-]+")
_SCRIPT_CAST = re.compile(r"(?:as|satisfies)\b")
# A `#` in a string, also one over several lines, starts no comment.
_PYTHON_NOTE = re.compile(
    r"\\.|\"\"\"(?:\\[\s\S]|[^\\])*?\"\"\"|'{3}(?:\\[\s\S]|[^\\])*?'{3}"
    r"|\"(?:[^\"\\\r\n]|\\.)*\"|'(?:[^'\\\r\n]|\\.)*'|(?P<note>#[^\r\n]*)"
)


def _script_code(line: str) -> str:
    """The line with its comments blanked, so that offsets stay where they are."""
    if line.lstrip().startswith("#"):
        return ""
    parts: list[str] = []
    copied = position = 0
    if line.lstrip().startswith("*"):  # inside a block comment until it closes
        end = line.find("*/")
        if end < 0:
            return ""
        position = end + 2
        parts.append(" " * position)
        copied = position
    unclosed: set[str] = set()  # no later quote of that kind can close either
    while found := _SCRIPT_COMMENT.search(line, position):
        position = found.end()
        if found[0] in "\"'`":
            if found[0] not in unclosed:
                if string := _SCRIPT_QUOTED.match(line, found.start()):
                    position = string.end()
                else:
                    unclosed.add(found[0])
            continue
        end = line.find("*/", position) if found[0] == "/*" else -1
        if end < 0:
            line = line[: found.start()]
            break
        position = end + 2
        parts += [line[copied : found.start()], " " * (position - found.start())]
        copied = position
    return "".join(parts) + line[copied:]


def _blanked(part: re.Match[str]) -> str:
    return " " * len(part[0]) if part["note"] else part[0]


def _script_hits(text: str) -> Iterator[Hit]:
    text = text.replace("\r", "\n")  # a CR alone ends a line too
    read = ScriptReading(text)
    for offset, line in split_lines(text):
        for match in _SCRIPT_KEY.finditer(_script_code(line)):
            key = match["key"].strip("\"'")
            if is_model_key(key):
                # The value may follow a comment, or be on a later line.
                value = read.past_blank(offset + match.end())
                yield from _script_value(text, value, key, read)


def _expression_strings(
    text: str, position: int, key: str, read: ScriptReading
) -> tuple[list[tuple[int, str]], int]:
    """The strings the expression at `position` can be, and where it stops.

    Followed: parentheses, `||`, `??` and both branches of `? :`. A string that is
    compared, tested, joined or indexed is not the value. Beside a name that marks
    a secret, as in `apiKey || "..."`, only a bundled ID is one.
    """
    found: list[tuple[int, str]] = []
    depth = branches = 0
    secret = compared = False
    while not read.again(~position, key):  # `~`: followed through, not read
        while text.startswith("(", position):
            depth, position = depth + 1, read.past_blank(position + 1)
        if not (operand := _SCRIPT_OPERAND.match(text, position)):
            break
        start, position = position, read.past_blank(operand.end())
        while depth and text.startswith(")", position):
            depth, position = depth - 1, read.past_blank(position + 1)
        sign = _SCRIPT_STEP.match(text, position)
        step = sign[0] if sign else ""
        if string := operand["string"]:
            ends = not step and not text.startswith(_SCRIPT_PART, position)
            whole = ends or step in ("||", "??") or (step == ":" and branches > 0)
            # `|| ""` is no default.
            known = not secret or is_bundled(string[1:-1])
            if whole and known and not compared and string[1:-1]:
                found.append((start, string))
        elif step in ("||", "??", "&&", "<", ">", "<=", ">="):
            secret = secret or any(map(marks_secret, _NAMES.findall(operand[0])))
        if not step or (step == ":" and not branches):
            break
        compared = step[0] in "=!<>"
        branches += {"?": 1, ":": -1}.get(step, 0)
        secret = secret and step not in ("?", ":")
        position = read.past_blank(position + len(step))
    return found, position


def _script_value(
    text: str, offset: int, key: str, read: ScriptReading
) -> Iterator[Hit]:
    if text.startswith(('"', "'", "`"), offset):
        if not read.again(offset, key) and (got := _SCRIPT_QUOTED.match(text, offset)):
            yield quoted_hit(offset, got[0], key)
        return
    if text.startswith("{", offset) and names_model(key):
        yield from pair_hits(text, offset, read)
    if text.startswith("[", offset):
        position = read.past_blank(offset + 1)
        while not read.again(position, key):
            item = _SCRIPT_ITEM.match(text, position)
            # A comment too long for the item may stand before the `,` or `]`.
            end = read.past_blank(item.end()) if item else position
            if not item or not text.startswith((",", "]"), end):
                return
            if item["string"]:
                after = read.past_blank(item.end("string"))
                if after == end or _SCRIPT_CAST.match(text, after):
                    yield quoted_hit(position, item["string"], key)
            if text.startswith("]", end):
                return
            position = read.past_blank(end + 1)
        return
    braced = text.startswith("{", offset)  # a JSX `{...}`
    start = read.past_blank(offset + 1) if braced else offset
    values, stop = _expression_strings(text, start, key, read)
    if not braced or text.startswith("}", stop):
        for position, string in values:
            yield quoted_hit(position, string, key)
            read.done = stop
    if not values and offset >= read.done and (env := _SCRIPT_ENV.match(text, offset)):
        yield Hit(offset, env.end(), env[0], key, runtime=True)


_SCRIPT_NAME_METHODS = {
    "delete",
    "endsWith",
    "get",
    "has",
    "hasOwnProperty",
    "includes",
    "indexOf",
    "set",
    "startsWith",
}
_EQUALITY = {"==", "===", "!=", "!=="}
# A `[` after one of these words opens a list or a type, not a lookup.
_BEFORE_LIST = {
    "as",
    "await",
    "case",
    "default",
    "delete",
    "do",
    "else",
    "extends",
    "in",
    "keyof",
    "new",
    "of",
    "return",
    "satisfies",
    "throw",
    "typeof",
    "void",
    "yield",
}
# The keywords a regex literal can follow that no JSX attribute is likely named.
_STATEMENT_WORDS = {
    "await",
    "case",
    "delete",
    "do",
    "else",
    "return",
    "throw",
    "typeof",
    "void",
    "yield",
}
_CONDITION_WORDS = {"for", "if", "while", "with"}
_OPENING = {")": "(", "]": "[", "}": "{"}
# What ends a TypeScript type written after a value.
_AFTER_TYPE = {"", ",", ";", ":", "=", "?", "&&", "||", "??", "in"} | _EQUALITY
# A type runs on to the next line when that line starts with one of these, or
# the line before ends with one.
_TYPE_LEADS = {"|", "&", "."}
_TYPE_TRAILS = _TYPE_LEADS | {"as", "keyof", "satisfies", "typeof"}
# What a template literal holds up to its end or to the next `${`.
_TEMPLATE_CHUNK = r"(?:[^`\\$]|\\[\s\S]|\$(?!\{))*"
_SCRIPT_TOKEN = re.compile(
    r"(?P<string>\"(?:[^\"\\\n]|\\.)*\"|'(?:[^'\\\n]|\\.)*'"
    rf"|`{_TEMPLATE_CHUNK}`)"
    rf"|(?P<template>`{_TEMPLATE_CHUNK}\$\{{)"
    r"|(?P<comment>//[^\n]*|/\*(?s:.*?)(?:\*/|\Z))"
    # A backslash outside a string escapes, so a quote after it opens nothing.
    r"|(?P<word>[\w$]+)"
    r"|(?P<punct>\\.|===|!==|==|!=|=>|\?\.|\|\||&&|\?\?|\+\+|--|\S)"
)
# The rest of a template literal, from the `}` that closes a substitution.
_TEMPLATE_REST = re.compile(rf"(?P<template>\}}{_TEMPLATE_CHUNK}(?:`|\$\{{))")
# A longer regex literal is not read as one, so that each `/` costs a bounded time.
_REGEX_LIMIT = 1000
_REGEX_LITERAL = re.compile(
    r"(?P<regex>/(?:[^/\\\[\n]|\\.|\[(?:[^\]\\\n]|\\.)*\])+/[a-z]*)"
)
# How far back or ahead TypeScript type arguments and casts are followed.
_TYPE_TOKENS = 50
# How many dotted parts of a TOML key are followed to its `=`.
_KEY_PARTS = 32
_EXPRESSION = re.compile(r"\$\{\{(?s:.*?)(?:\}\}|\Z)")
# How much space may stand between `==` or `!=` and the string compared.
_COMPARED_SPACE = 80
_COMPARED_BEFORE = re.compile(r"(?:==|!=)\s*$")
_COMPARED_AFTER = re.compile(r"\s*(?:==|!=)")
_OPENING_BEFORE = re.compile(r"\(\s*$")
_CLOSING_AFTER = re.compile(r"\s*\)")
# What stands before the `(` of a call rather than of a group.
_CALLED_BEFORE = re.compile(r"[\w)\]]\s*$")
# A word operator there is no function name, unless a `.` makes it a method.
_OPERATOR_BEFORE = re.compile(r"[^.\s]\s*\b(?:and|or|not|if|elif|else|in|is)\s*$")


def joined_spans(
    source: SourceFile, suffix: str, spans: list[tuple[int, int]]
) -> set[tuple[int, int]]:
    """Keep the audit finding but never rewrite one part of a joined ID."""
    suffix = suffix.casefold()
    if not spans or "+" not in source.text:
        return set()
    if suffix == ".py" and source.tree is not None:
        return _within(spans, joined_literals(source.text, source.tree))
    if suffix != ".py" and suffix not in _JS_SUFFIXES:
        return set()
    script = _Script(source.text.replace("\r", "\n"))
    joined = []
    for index, token in enumerate(script.tokens):
        if token.lastgroup == "string":
            start, end = script.operand(index)
            if script.at(start - 1) == "+" or script.at(end) == "+":
                joined.append(token.span())
    return _within(spans, joined)


def naming_spans(
    source: str | SourceFile, suffix: str, spans: Iterable[tuple[int, int]]
) -> set[tuple[int, int]]:
    """The spans where an ID is a key, a comparison or a lookup, not a model used.

    Python is read by its syntax tree, and by the JavaScript rules when it does
    not parse.
    """
    source = SourceFile.of(source)
    text = source.text
    suffix = suffix.casefold()
    if suffix == ".py" and source.tree is not None:
        return _within(spans, python_names(text, source.tree))
    if suffix == ".py" or suffix in _JS_SUFFIXES:
        return _within(spans, _script_names(text))
    if suffix in _YAML_SUFFIXES:
        named = yaml_keys(text, spans)
    elif suffix == ".json":
        named = _within(spans, _json_keys(text))
    elif suffix == ".toml":
        named = _within(spans, _toml_keys(text))
    else:
        return set()
    return named | _compared_in_expression(text, spans)


def _within(
    spans: Iterable[tuple[int, int]], outer: Iterable[tuple[int, int]]
) -> set[tuple[int, int]]:
    """The spans that lie inside one of the `outer` ones, which do not overlap."""
    ordered = sorted(outer)
    starts = [start for start, _ in ordered]
    return {
        (start, end)
        for start, end in spans
        if (index := bisect_right(starts, start) - 1) >= 0 and end <= ordered[index][1]
    }


def _script_tokens(text: str) -> Iterator[re.Match[str]]:
    """Tokens, with the code inside `${}` read as code and each regex as one."""
    braces: list[bool] = []  # for each open brace, whether it is a `${`
    conditions: list[bool] = []  # for each open `(`, whether it holds a condition
    before: re.Match[str] | None = None
    previous: re.Match[str] | None = None
    divides = False  # whether a `/` here would divide what is before it
    position = 0
    while token := _SCRIPT_TOKEN.search(text, position):
        value = token.group()
        if value == "/" and _opens_regex(text, previous, divides, token.start()):
            end = token.start() + _REGEX_LIMIT
            token = _REGEX_LITERAL.match(text, token.start(), end) or token
        elif value == "{":
            braces.append(False)
        elif value == "}" and braces and braces.pop():
            if rest := _TEMPLATE_REST.match(text, token.start()):
                token = rest
            else:  # no backtick is left, so no later `}` can continue one
                braces.clear()
        if token.lastgroup == "template" and token.group().endswith("${"):
            braces.append(True)
        position = token.end()
        if token.lastgroup == "comment":
            continue
        closes_condition = False
        if value == "(":
            conditions.append(_is_condition(before, previous))
        elif value == ")" and conditions:
            closes_condition = conditions.pop()
        divides = not closes_condition and _ends_value(text, previous, token, divides)
        before, previous = previous, token
        yield token


def _is_condition(before: re.Match[str] | None, previous: re.Match[str] | None) -> bool:
    """Whether a `(` after these two tokens holds what `if` or `while` tests."""
    if previous is None or previous.group() not in _CONDITION_WORDS:
        return False
    return before is None or before.group() not in (".", "?.")


def _ends_value(
    text: str,
    previous: re.Match[str] | None,
    token: re.Match[str],
    divides: bool,
) -> bool:
    """Whether what ends with `token` is a value, so a `/` after it divides."""
    value = token.group()
    if token.lastgroup in ("string", "regex"):
        return True
    if token.lastgroup == "template":
        return value.endswith("`")
    if token.lastgroup == "word":
        return not _is_keyword(value, previous.group() if previous else "")
    if value == "!":  # TypeScript `n!` on the line of its value, not `!x`
        return divides and (
            previous is not None and "\n" not in text[previous.end() : token.start()]
        )
    # `<` starts a JSX closing tag, whose `/` opens nothing.
    return value in (")", "]", "}", "++", "--", "<")


def _is_keyword(word: str, before: str) -> bool:
    """Whether a word is one a list or a regex can follow; `a.default` is not."""
    return word in _BEFORE_LIST and before not in (".", "?.")


def _opens_regex(
    text: str, previous: re.Match[str] | None, divides: bool, slash: int
) -> bool:
    """Whether the `/` at `slash` starts a regex literal and does not divide."""
    if previous is None:
        return True
    value = previous.group()
    closes_tag = text.startswith(">", slash + 1)
    if value == "}":  # a JSX `{}`, an object, or a block that ended its line
        return not closes_tag and "\n" in text[previous.end() : slash]
    if divides:
        return False
    # `<Route default />` closes a tag; `return />/` does not.
    attribute = previous.lastgroup == "word" and value not in _STATEMENT_WORDS
    return not (closes_tag and attribute)


class _Script:
    """The tokens of JavaScript or TypeScript, comments left out."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.tokens = list(_script_tokens(text))
        self.closers: dict[int, int] = {}
        self.openers: dict[int, int] = {}  # the bracket each token is directly in
        self.arguments: dict[int, int] = {}  # the commas before it in that bracket
        self.list_ends: dict[int, int] = {}  # `after_array` by the list's opener
        self._match_brackets()

    def _match_brackets(self) -> None:
        opened: list[list[int]] = []  # [token index, commas so far]
        counts = dict.fromkeys(_OPENING.values(), 0)
        for index, token in enumerate(self.tokens):
            value = token.group()
            # A closer with no opener is text; unclosed inner ones are dropped.
            if value in _OPENING and counts[_OPENING[value]]:
                while True:
                    start = opened.pop()[0]
                    counts[self.tokens[start].group()] -= 1
                    if self.tokens[start].group() == _OPENING[value]:
                        break
                self.closers[start] = index
            if opened:
                self.openers[index], self.arguments[index] = opened[-1]
                if value == ",":
                    opened[-1][1] += 1
            if value in counts:
                opened.append([index, 0])
                counts[value] += 1

    def at(self, index: int) -> str:
        return self.tokens[index].group() if 0 <= index < len(self.tokens) else ""

    def new_line(self, index: int) -> bool:
        """Whether a line ends between the token at `index` and the one before."""
        gap = self.text[self.tokens[index - 1].end() : self.tokens[index].start()]
        return "\n" in gap

    def is_name(self, index: int) -> bool:
        start, end = self.operand(index)
        return (
            self.is_key(start, end)
            or self.is_compared(start, end)
            or self.is_looked_up(start, end)
        )

    def operand(self, index: int) -> tuple[int, int]:
        """The first token of the value at `index` with the parentheses around it,
        and the token after it and its casts.
        """
        start, end = index, self.after_cast(index)
        while self.at(end) == ")" and self.is_grouping(start - 1):
            start, end = start - 1, self.after_cast(end)
        return start, end

    def after_cast(self, index: int) -> int:
        """The token after the value at `index` and its TypeScript cast, if any."""
        if self.at(index + 1) not in ("as", "satisfies"):
            return index + 1
        depth = 0
        for ahead in range(index + 2, index + _TYPE_TOKENS):
            value = self.at(ahead)
            if value in ("(", "[", "{", "<"):
                depth += 1
            elif depth and value in (")", "]", "}", ">"):
                depth -= 1
            elif not depth and (
                value in (")", "]", "}")
                or value in _AFTER_TYPE
                or self.ends_type(ahead)
            ):
                return ahead
        return index + 1

    def ends_type(self, index: int) -> bool:
        """Whether a line end before `index` ends the type, with no semicolon."""
        return (
            self.new_line(index)
            and self.at(index) not in _TYPE_LEADS
            and self.at(index - 1) not in _TYPE_TRAILS
        )

    def is_key(self, start: int, end: int) -> bool:
        """`"a": 1` or `["a"]: 1`; a `? :` branch is not a key."""
        if self.at(start - 1) == "[" and self.at(end) == "]":
            start = start - 1
        else:
            end = end - 1
        after = end + 2 if self.at(end + 1) == "?" else end + 1
        return self.at(after) == ":" and self.starts_entry(start)

    def starts_entry(self, index: int) -> bool:
        before = self.at(index - 1)
        if index == 0 or before in ("{", ",", ";"):
            return True
        ends_value = before in (")", "]", "}") or (
            self.tokens[index - 1].lastgroup in ("word", "string")
        )
        return ends_value and self.new_line(index)

    def is_compared(self, start: int, end: int) -> bool:
        before, after = self.at(start - 1), self.at(end)
        if before == "case" or before in _EQUALITY or after in _EQUALITY | {"in"}:
            return True
        # `["a", "b"].includes(m)`
        opener = self.openers.get(start)
        if opener is None or self.at(opener) != "[":
            return False
        if before not in ("[", ",") or after not in (",", "]"):
            return False
        end = self.after_array(opener)
        method = self.at(end + 1)
        return self.at(end) in (".", "?.") and method in ("includes", "indexOf")

    def after_array(self, opener: int) -> int:
        """Past the list at `opener`, with the parentheses and casts around it."""
        if opener not in self.list_ends:
            outer = opener
            end = self.closers.get(outer, len(self.tokens)) + 1
            while self.at(end) in (")", "as", "satisfies") and self.is_grouping(
                outer - 1
            ):
                outer -= 1
                end = self.closers.get(outer, len(self.tokens)) + 1
            self.list_ends[opener] = end
        return self.list_ends[opener]

    def is_grouping(self, paren: int) -> bool:
        """Whether the `(` at `paren` groups a value and does not call one."""
        if self.at(paren) != "(":
            return False
        before = self.at(paren - 1)
        if paren and self.tokens[paren - 1].lastgroup == "word":
            return _is_keyword(before, self.at(paren - 2))
        return before not in (")", "]", ">", "?.")

    def is_looked_up(self, start: int, end: int) -> bool:
        """`p["a"]`, or the argument of a method such as `.get` that is a key."""
        before, after = self.at(start - 1), self.at(end)
        if before == "(":
            return self.is_first_key(start - 1, end)
        if before == ",":
            return self.is_own_property(start) and after in (",", ")")
        return before == "[" and after == "]" and self.is_indexed(start - 1)

    def is_first_key(self, paren: int, end: int) -> bool:
        """Whether the first argument of the call at `paren` is a key."""
        method = self.before_types(paren - 1)
        if self.at(method - 1) not in (".", "?."):
            return False
        name = self.at(method)
        if name == "set":  # with one argument it stores a value
            close = self.closers.get(paren, len(self.tokens))
            return self.at(end) == "," and end + 1 < close
        return name in _SCRIPT_NAME_METHODS and self.at(end) in (",", ")")

    def is_own_property(self, index: int) -> bool:
        """The second argument of `Object.hasOwn` or `hasOwnProperty.call`."""
        paren = self.openers.get(index)
        if paren is None or self.at(paren) != "(" or self.arguments[index] != 1:
            return False
        owner, dot, method = (self.at(paren - offset) for offset in (3, 2, 1))
        return dot == "." and (owner, method) in (
            ("Object", "hasOwn"),
            ("hasOwnProperty", "call"),
        )

    def before_types(self, end: int) -> int:
        """The token before the `<...>` that ends at `end`, or `end` itself."""
        depth = 0
        for index in range(end, max(end - _TYPE_TOKENS, -1), -1):
            depth += {">": 1, "<": -1}.get(self.at(index), 0)
            if not depth:
                return index if index == end else index - 1
        return end

    def is_indexed(self, bracket: int) -> bool:
        """Whether the `[` at `bracket` indexes what is before it."""
        before = bracket - 1
        if self.at(before) == "!":  # TypeScript `p!["a"]`
            before -= 1
        if before < 0 or self.new_line(bracket):
            return False
        if self.at(before) in (")", "]", "}", "?."):
            return True
        kind = self.tokens[before].lastgroup
        if kind == "word":
            return not _is_keyword(self.at(before), self.at(before - 1))
        return kind == "string"


def _script_names(text: str) -> Iterator[tuple[int, int]]:
    script = _Script(text.replace("\r", "\n"))
    for index, token in enumerate(script.tokens):
        if token.lastgroup == "string" and script.is_name(index):
            yield token.span()


def _json_keys(text: str) -> Iterator[tuple[int, int]]:
    for token, after in pairwise(_tokens(text, ".json")):
        if token.lastgroup in ("string", "unclosed") and after.group() == ":":
            yield token.span()


def _toml_keys(text: str) -> Iterator[tuple[int, int]]:
    """Strings that are part of a key or of a table header."""
    tokens = list(_tokens(text, ".toml"))
    depth, header, end = 0, False, 0
    for index, token in enumerate(tokens):
        if index == 0 or "\n" in text[end : token.start()]:
            header = depth == 0 and token.group() == "["
        end = token.end()
        if token.group() in ("[", "{"):
            depth += 1
        elif token.group() in ("]", "}"):
            depth -= 1
        elif token.lastgroup in ("string", "unclosed") and (
            header or _assigned(tokens, index)
        ):
            yield token.span()


def _assigned(tokens: list[re.Match[str]], index: int) -> bool:
    """Whether `=` follows the key part at `index` and its dotted parts."""
    index += 1
    for _ in range(_KEY_PARTS):
        if index >= len(tokens) or not tokens[index].group().startswith("."):
            break
        index += 2 if tokens[index].group().endswith(".") else 1
    return index < len(tokens) and tokens[index].group() == "="


def _compared_in_expression(
    text: str, spans: Iterable[tuple[int, int]]
) -> set[tuple[int, int]]:
    """The spans compared with `==` or `!=` inside a `${{ }}` expression."""
    expressions = [
        m.span() for m in _EXPRESSION.finditer(text) if m.group().endswith("}}")
    ]
    return {span for span in _within(spans, expressions) if _is_compared(text, *span)}


def _is_compared(text: str, start: int, end: int) -> bool:
    """Whether the string quoted around `start` to `end` is compared.

    Parentheses around the string are stepped over one pair at a time.
    A single-quoted YAML value doubles the quotes around the string.
    """
    opened, closed = text[start - 1] in "'\"", text[end] in "'\""
    quote = 2 if text[start - 2 : start] == text[end : end + 2] == "''" else 1
    group: tuple[int, int] | None = (start - quote, end + quote)
    while group:
        left, right = group
        if (opened and _compared_before(text, left)) or (
            closed and _COMPARED_AFTER.match(text, right)
        ):
            return True
        group = _parentheses_around(text, left, right) if opened and closed else None
    return False


def _compared_before(text: str, at: int) -> bool:
    """Whether `==` or `!=` stands before `at`."""
    return bool(_COMPARED_BEFORE.search(text, max(at + 1 - _COMPARED_SPACE, 0), at))


def _parentheses_around(text: str, left: int, right: int) -> tuple[int, int] | None:
    """Where the group around `left` to `right` starts and ends, if it is one."""
    opening = _OPENING_BEFORE.search(text, max(left - _COMPARED_SPACE, 0), left)
    closing = _CLOSING_AFTER.match(text, right, right + _COMPARED_SPACE)
    if not opening or not closing:
        return None
    at = opening.start()
    low = max(at - _COMPARED_SPACE, 0)
    if _CALLED_BEFORE.search(text, low, at) and not _OPERATOR_BEFORE.search(
        text, low, at
    ):
        return None
    return at, closing.end()
