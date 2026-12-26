"""The YAML reader, which reads lines and not a parsed document."""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Iterator

from .positions import (
    STRING,
    YAML_NOT_TEXT,
    Hit,
    is_model_key,
    names_model,
    nested_hit,
    pair_hits,
    quoted_hit,
    split_lines,
)

# An escaped quote opens no string; trying each takes quadratic time.
_ESCAPE = r'\\[\\"]'
# An apostrophe inside a word, as in `don't`, opens no string.
_YAML_QUOTED = re.compile(rf"(?<!\w)(?:{STRING})|{_ESCAPE}")
# The first text of each line that has any.
_CONTENT_LINE = re.compile(r"^([ \t]*)(\S[^\r\n]*)", re.MULTILINE)
_YAML_COMMENT = re.compile(rf"(?P<string>{STRING}|{_ESCAPE})|(?<!\S)#")
_YAML_KEY = re.compile(
    r"(?:^[ \t]*(?:-[ \t]+)*|[{,][ \t]*)"
    r"(?P<key>\"[^\"]*\"|'[^']*'|[^\s:#{}\[\],'\"&*!|>-][^\s:#{}\[\],'\"]*)"
    r"[ \t]*:(?=\s|$|[\"'\[{])"
)
_SPACES = re.compile(r"\s*")
_FLOW_END = re.compile(r"[,}\]]")
_YAML_DECORATION = re.compile(r"(?:[&!][^\s\[\]{},]*[ \t]*)*")
# An anchor or tag with a value after it.
_DECORATION = r"(?:[&!][^\s\[\]{},]*\s+)"
_DECORATED = re.compile(rf"^{_DECORATION}+(?![|>\s])")
_YAML_ITEM = re.compile(r"(?P<indent>[ \t]*)-[ \t]+(?P<item>.*)")
_YAML_MAPPING = re.compile(r"(?:[^'\"\[{]*?|(?:" + STRING + r")[ \t]*):(?:\s|$)")
_FLOW_TOKEN = re.compile(
    r"(?P<comment>(?<!\S)#[^\n]*)|(?P<punct>[\[\]{},])"
    rf"|{_DECORATION}*(?:(?P<string>{STRING})"
    r"|(?P<bare>[^\s\[\]{},'\"#][^\[\]{},#\r\n]*))"
)
# What can open or close a flow collection or a string, or start a comment.
_NODE_TOKEN = re.compile(r"[\[\]{},\"'#]")
# A quoted string from its opening quote, and what is left of one that began on
# an earlier line. Python 3.10 has no possessive quantifiers; each pattern can
# end in one place only.
_STRING_ENDS = {
    '"': re.compile(r'[^"\\]*(?:\\.[^"\\]*)*"'),
    "'": re.compile(r"[^']*(?:''[^']*)*'(?!')"),
}
# The `|` or `>` that opens a block string.
_BLOCK_MARK = re.compile(r"[|>][-+0-9]*")
# A line's content that starts with a key, spaces and other characters included.
_KEY_LINE = re.compile(
    r"(?:(?:\"(?:[^\"\\]|\\.)*\"|'[^']*(?:''[^']*)*')[ \t]*"
    # A plain key takes the spaces before its colon itself.
    r"|[^\"'\[{%#\s](?:[^:#]|:(?!\s|$)|(?<!\s)#)*)"
    r":(?:\s|$)"
)
# The templates that open a span in a YAML file, and what closes each.
_TEMPLATE_OPEN = re.compile(r"\{[{%]|(?<!\$)\{#")  # `${#x}` is a shell length
_TEMPLATE_ENDS = {"{{": "}}", "{%": "%}", "{#": "#}"}
# Every character but the ones that end a line.
_NO_LINE_END = re.compile("[^\r\n\x0b\x0c\x1c-\x1e\x85\u2028\u2029]")
# What may follow a quoted scalar on its line. A quote inside a template ends
# no scalar, as in `"{{ include "name" . }}"`.
_SCALAR_END = re.compile(r"\s*(?:[,\]}:#]|$)")
_YAML_ENTRY = re.compile(
    r"[ \t]*(?P<key>\"[^\"]*\"|'[^']*'|[^\s:#\"'\[\]{}-][^\s:#]*)[ \t]*:[ \t]+"
    r"(?P<value>\S.*)"
)

_ID = r"(?P<value>[A-Za-z0-9][A-Za-z0-9._:/-]*)"
# A word that a plain value can end with, after what can stand before one. The
# first character class lets the search pass over most of a file quickly. A `-`
# or `:` counts before a space only, which keeps the search linear.
# `model: ID` is left out: it is read by its key.
_LAST_WORD = re.compile(
    r"[\n\-:\[{,](?:(?<![-:])|(?=[ \t]))(?<![Mm]odel:)[ \t]*"
    r"(?:[&!][^\s\[\]{},:]*[ \t]+)*" + _ID + r"(?=[ \t]*(?:[#,\]}\r\n]|\Z))"
)
# A plain value that is all of its line, past list markers and a key.
_WHOLE_VALUE = re.compile(
    r"[ \t]*(?:-[ \t]+)*(?:(?:\"[^\"]*\"|'[^']*'|[^\s:#'\"\[{-][^:#]*):[ \t]+)?"
    r"(?:[&!]\S*[ \t]+)*" + _ID
)
_FLOW_VALUE = re.compile(
    r"[\[{,:][ \t]*(?:[&!][^\s\[\]{},:]*[ \t]+)*" + _ID + r"(?=[ \t]*[,\]}])"
)
# The name of a Kubernetes `env` entry, or of a like pair with `value`.
_ENV_NAME = re.compile(r"[\"']?(?P<name>[\w.\-]+)[\"']?[ \t]*(?:$|[,}])")


def _without_comment(line: str) -> str:
    if "#" not in line:
        return line
    for match in _YAML_COMMENT.finditer(line):
        if not match.group("string"):
            return line[: match.start()]
    return line


def _text_spans(text: str) -> Iterator[tuple[int, int, int]]:
    """Where strings and comments start and end, and where their lines end."""
    for offset, line in split_lines(text):
        if "{" in line and ("'" in line or '"' in line or "#" in line):
            comment = len(_without_comment(line))
            end = offset + len(line)
            for quoted in _YAML_QUOTED.finditer(line, 0, comment):
                if _SCALAR_END.match(line, quoted.end()):
                    yield offset + quoted.start(), offset + quoted.end(), end
            yield offset + comment, end, end


def _without_templates(text: str) -> str:
    """The text with each template span as plain letters, at the same offsets.

    An opener whose closer never comes is left as it is, and so is one in a
    string or comment whose closer is on a later line: it is text.
    """
    parts: list[str] = []
    copied = position = 0
    ends: dict[str, int] = {}  # the next closer of each kind; -1 when none is left
    spans: list[tuple[int, int, int]] | None = None  # for a closer on a later line
    while opener := _TEMPLATE_OPEN.search(text, position):
        start, closer = opener.start(), _TEMPLATE_ENDS[opener[0]]
        found = ends.get(closer, 0)
        if 0 <= found < start + 2:
            found = ends[closer] = text.find(closer, start + 2)
        if spans is None and len(text[start : found + 1].splitlines()) > 1:
            spans = list(_text_spans(text))
        index = bisect_right(spans or [], (start, len(text))) - 1
        _, end, line_end = spans[index] if spans and index >= 0 else (0, 0, 0)
        if found < 0 or start < end and line_end <= found:
            position = start + 1
            continue
        position = found + 2
        parts += [text[copied:start], _NO_LINE_END.sub("x", text[start:position])]
        copied = position
    return "".join(parts) + text[copied:]


def _bundled_values(
    offset: int, code: str, shape: str, depth: int, bundled: frozenset[str]
) -> Iterator[Hit]:
    """The bundled IDs that are whole plain values here; `shape` has no templates."""
    whole = _WHOLE_VALUE.fullmatch(code)
    matches = [whole] if whole and whole["value"].casefold() in bundled else []
    if depth or "[" in shape or "{" in shape:
        flow = [
            match
            for match in _FLOW_VALUE.finditer(shape, 0, len(code))
            if match["value"].casefold() in bundled
        ]
        if flow:
            quoted = [m.span() for m in _YAML_QUOTED.finditer(code)]
            opens = [start for start, _ in quoted]
            for match in flow:
                inside = bisect_left(opens, match.start("value")) - 1
                if inside < 0 or match.start("value") >= quoted[inside][1]:
                    matches.append(match)
    for match in matches:
        start, end = match.span("value")
        yield Hit(offset + start, offset + end, match["value"], "", anywhere=True)


def yaml_hits(text: str, bundled: frozenset[str]) -> Iterator[Hit]:
    block: int | None = None  # indent of the key that opened a block scalar
    listing: tuple[str, int, int | None] | None = None  # key, indent, item indent
    child: int | None = None  # indent of the entries of a mapping under it
    awaiting = False  # the value of the listing key may be on the next line
    depth = 0  # flow collections still open from earlier lines
    quote = ""  # of a string that is still open
    value_due = True  # whether a node may start on the next line
    scalar: int | None = None  # indent that the rest of a scalar is beyond
    block_scalar = False  # whether that scalar is a block, which may hold `a: b`
    # The column, model name and line of a `name: MODEL` that awaits its `value`.
    env: tuple[int, str, int] | None = None
    # Flows and strings are followed without templates; keys are read with them.
    shapes = _without_templates(text)
    closing = _LastEnds(shapes)
    lines = list(split_lines(text))
    # The lines that can hold a bundled ID as a plain value; few files have many.
    starts = [offset for offset, _ in lines]
    wanted = {
        starts[bisect_right(starts, word.start("value") - 1) - 1]
        for word in _LAST_WORD.finditer("\n" + shapes)
        if word["value"].casefold() in bundled
    }
    shaped = lines if shapes == text else split_lines(shapes)
    for (offset, line), (_, shape) in zip(lines, shaped, strict=True):
        # A string that is open stops brackets being followed, not lines being read.
        rest = None  # what to follow of a line that a string reaches into
        also = ""  # the line where a string ends, read a second way
        if quote:
            end = _STRING_ENDS[quote].match(shape)
            rest = ""
            if end:
                quote = ""
                # Blanked, so that every offset on the line stays where it is.
                blanked = " " * end.end()
                rest = blanked + shape[end.end() :]
                also = blanked + line[end.end() :]
        indent = len(line) - len(line.lstrip())
        if block is not None:
            if not line.strip() or indent > block:
                continue
            block = None
        code = _without_comment(line).rstrip()
        also = _without_comment(also).rstrip() if also else also
        if not code and not also:
            continue
        structure = shape if rest is None else rest
        depth_after = depth
        if scalar is not None and (
            indent <= scalar or not block_scalar and _key_column(code) is not None
        ):
            scalar = None
        if env and indent < env[0]:
            env = None
        if offset in wanted and rest is None and scalar is None and not quote:
            yield from _bundled_values(offset, code, shape, depth, bundled)
        if scalar is None and structure.strip() and not quote:
            depth_after, opened, value_due = _follow_line(structure, depth, value_due)
            # A line deeper than one that has its value only continues that value.
            if rest is None and not depth and not depth_after and opened is None:
                same = structure == line
                value = code if same else _without_comment(structure).rstrip()
                block_scalar = _opens_block(value)
                # A line that starts in a template is no value of its own.
                templated = shape[indent : indent + 1] != line[indent : indent + 1]
                if block_scalar or not value_due and not templated:
                    scalar = _scalar_indent(value, block_scalar)
            if opened is not None:
                mark = structure[opened]
                if closing.has(mark, offset + opened + 1):
                    quote = mark
        item = _YAML_ITEM.fullmatch(code) if code.startswith("-", indent) else None
        next_line, awaiting = awaiting, False
        # A block mark alone, as a list item or on the line after its key.
        alone = item["item"] if item else code[indent:]
        if listing and (item or next_line) and _BLOCK_MARK.fullmatch(alone):
            column = indent if item else listing[1]
            if column >= listing[1] and listing[2] in (None, column):
                yield from _block_value(text, offset + len(line), column, listing[0])
        if listing and item and indent >= listing[1]:
            key, key_indent, item_indent = listing
            if item_indent in (None, indent):
                listing = (key, key_indent, indent)
                if not _YAML_MAPPING.match(item["item"]):
                    rest = _DECORATED.sub("", item["item"])
                    start = offset + item.end("item") - len(rest)
                    yield from _yaml_value(text, start, rest, key)
        elif (
            next_line
            and listing
            and (depth or indent > listing[1])
            and _is_next_line_value(code[indent:], in_flow=depth > 0)
        ):
            start = _YAML_DECORATION.match(code, indent).end()  # type: ignore[union-attr]
            value = _plain_value(code, start, in_flow=depth > 0)
            yield from _yaml_value(text, offset + start, value, listing[0])
        elif listing and indent <= listing[1]:
            listing = None
        elif listing and not item and listing[2] is None and names_model(listing[0]):
            child = indent if child is None else child
            if indent == child and (entry := _YAML_ENTRY.fullmatch(code)):
                yield from _entry_hits(offset, entry)
        for read in (code, also):
            if ":" not in read:  # no key
                continue
            strings = "'" in read or '"' in read
            quoted = [m.span() for m in _YAML_QUOTED.finditer(read)] if strings else []
            opens = [start for start, _ in quoted]
            for match in _YAML_KEY.finditer(read):
                column = match.start("key")
                inside = bisect_left(opens, column) - 1
                if inside >= 0 and column < quoted[inside][1]:
                    continue
                key = match["key"].strip("\"'")
                # Both patterns can match nothing, so `match` never returns None;
                # the type stubs cannot say so.
                after = _SPACES.match(read, match.end()).end()  # type: ignore[union-attr]
                start = _YAML_DECORATION.match(read, after).end()  # type: ignore[union-attr]
                if read.startswith(("|", ">"), start):
                    if not quote:  # in the text of a string, no block opens
                        block = column
                        if is_model_key(key) and _BLOCK_MARK.fullmatch(read, start):
                            below = offset + len(line)
                            yield from _block_value(text, below, column, key)
                elif key == "name":
                    name = _ENV_NAME.match(read, start)
                    named = name is not None and names_model(name["name"])
                    env = (column, name["name"], offset) if name and named else None
                elif not is_model_key(key) and not (
                    key == "value" and env and (column == env[0] or offset == env[2])
                ):
                    continue
                elif start == len(read):
                    listing, child, awaiting = (key, column, None), None, True
                else:
                    in_flow = depth > 0 or match.group().lstrip().startswith(("{", ","))
                    value = _plain_value(read, start, in_flow)
                    named_by = env[1] if env and key == "value" else key
                    yield from _yaml_value(text, offset + start, value, named_by)
        depth = depth_after


def _block_value(text: str, end: int, column: int, key: str) -> Iterator[Hit]:
    """The value of the block string below `end`, if it is a single line."""
    lines = _CONTENT_LINE.finditer(text, end)
    first, second = next(lines, None), next(lines, None)
    lone = not second or len(second[1]) <= column
    if first and len(first[1]) > column and lone:
        yield from _yaml_value(text, first.start(2), first[2].rstrip(), key)


def _opens_block(code: str) -> bool:
    """Whether the line ends where a block string opens."""
    if "|" not in code and ">" not in code:
        return False
    words = code.split()
    if not words or not _BLOCK_MARK.fullmatch(words.pop()):
        return False
    while words and words[-1].startswith(("&", "!")):
        words.pop()
    return not words or words[-1].endswith((":", "?", "-"))


def _key_column(code: str) -> int | None:
    """Where the key of a line starts, past its list markers."""
    content = code.lstrip(" \t-?")
    return len(code) - len(content) if _KEY_LINE.match(content) else None


_LIST_MARKERS = re.compile(r"(?:[ \t]*[-?](?=\s|$))*")


def _scalar_indent(code: str, block: bool) -> int | None:
    """What the further lines of the scalar on this line are indented beyond."""
    column = _key_column(code)
    if column is not None:
        return column
    content = code.lstrip(" \t-?")
    # A quoted or bracketed value ends on its line, and so does no scalar at all.
    if not block and content.startswith(('"', "'", "[", "{", "%", "<")):
        return None
    indent = len(code) - len(code.lstrip())
    if markers := _LIST_MARKERS.match(code)[0]:  # type: ignore[index]
        return len(markers) - 1  # the column of the last one
    # The value of an earlier line. A line at indent 0 ends it in any case.
    return max(indent - 1, 0)


def _follow_line(code: str, depth: int, node: bool) -> tuple[int, int | None, bool]:
    """Walk the flows, strings and comment of a line.

    A quote or a bracket counts where a node starts; in a plain value it is text.
    Returns the flows open after the line, where it opens a string it does not
    close, and whether a node may start on the next line.
    """
    end = 0  # of the last token; `node` says whether a node may start there
    closed = 0  # where the last quoted string ends
    for token in _NODE_TOKEN.finditer(code):
        position, character = token.start(), token[0]
        if position < end:  # inside a string
            continue
        if character == "#":
            if position and not code[position - 1].isspace():
                continue
            code = code[:position].rstrip()
            break
        gap = code[end:position]
        starts = _starts_node(
            gap, node, first=not end, in_flow=depth > 0, keyed=end == closed > 0
        )
        # A string that opens a block line may be a key, whatever came before.
        key = not end and not gap.strip()
        end, node = position + 1, False
        if character in "\"'":
            if starts or key:
                if string := _STRING_ENDS[character].match(code, end):
                    end = closed = string.end()
                elif starts:
                    return depth, position, False
        elif character in "[{":
            if depth or starts:
                depth, node = depth + 1, True
        elif character in "]}":
            depth = max(depth - 1, 0)
        else:
            node = depth > 0
    last = _starts_node(
        code[end:] + " ", node, first=not end, in_flow=depth > 0, keyed=False
    )
    return depth, None, last


def _starts_node(gap: str, node: bool, first: bool, in_flow: bool, keyed: bool) -> bool:
    """Whether a node may start after `gap`, the text that follows a token."""
    words = gap.split()
    while words and words[-1].startswith(("&", "!")):  # anchors and tags
        words.pop()
    if not words:
        return node
    markers = ("?",) if in_flow else ("-", "---", "?")
    # A document marker is one only at the start of its line.
    marked = first and words[0] in markers
    if marked and all(word in markers for word in words) and gap.rfind("---") <= 0:
        return True
    # In a flow, a value may touch the colon only after a quoted key.
    return words[-1].endswith(":") and (gap[-1].isspace() or keyed and gap == ":")


class _LastEnds:
    """Whether a quote is closed later, so a stray one does not hide a file."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.last: dict[str, int] = {}

    def has(self, quote: str, position: int) -> bool:
        if quote not in self.last:
            self.last[quote] = self.text.rfind(quote)
        return self.last[quote] >= position


def _is_next_line_value(body: str, in_flow: bool) -> bool:
    """Whether a line under a key with nothing after it holds its value."""
    if body.startswith(("|", ">", "?", "]", "}")):
        return False
    # In a flow, entries may follow the value: only its own text can be a key.
    return not _YAML_MAPPING.match(_plain_value(body, 0, in_flow))


def _plain_value(code: str, start: int, in_flow: bool) -> str:
    """What a line holds of the value at `start`: in a flow, up to its end."""
    stop = None
    if in_flow and not code.startswith(("'", '"', "[", "{", "$"), start):
        stop = _FLOW_END.search(code, start)
    return code[start : stop.start() if stop else None].rstrip()


def _pair_values(text: str, offset: int) -> Iterator[Hit]:
    """The entries of a `{...}`, without the anchors and tags of bare ones."""
    for hit in pair_hits(text, offset, yaml=True):
        rest = _DECORATED.sub("", hit.value)
        if rest == hit.value or text[hit.start - 1] in "\"'":
            yield hit
        else:
            found = _yaml_value(text, hit.end - len(rest), rest, hit.key)
            yield from map(nested_hit, found)


def _entry_hits(offset: int, entry: re.Match[str]) -> Iterator[Hit]:
    value = _DECORATED.sub("", entry["value"])
    key, start = entry["key"].strip("\"'"), offset + entry.end("value") - len(value)
    if value.startswith(("'", '"')):
        if quoted := re.match(STRING, value):
            yield nested_hit(quoted_hit(start, quoted[0], key))
    elif value[0] not in "[{|>&*!$" and value.casefold() not in YAML_NOT_TEXT:
        yield nested_hit(Hit(start, start + len(value), value, key))


def _yaml_value(text: str, offset: int, rest: str, key: str) -> Iterator[Hit]:
    """The value that starts at `offset`; `rest` is what its line holds of it."""
    if rest.startswith(("${", "{{", "*")):
        yield Hit(offset, offset + len(rest), rest, key, runtime=True)
    elif rest.startswith(("'", '"')):
        quoted = re.match(STRING, rest)
        if quoted:
            yield quoted_hit(offset, quoted[0], key)
    elif rest.startswith("["):
        yield from _flow_hits(text, offset + 1, key)
    elif rest.startswith("{"):
        if names_model(key):
            yield from _pair_values(text, offset)
    elif rest.casefold() not in YAML_NOT_TEXT:
        yield Hit(offset, offset + len(rest), rest, key)


def _flow_hits(text: str, offset: int, key: str) -> Iterator[Hit]:
    """The scalar items of a `[...]` list, which may span lines."""
    for token in _FLOW_TOKEN.finditer(text, offset):
        if token.lastgroup == "punct" and token.group() != ",":
            return
        if token.lastgroup == "string":
            yield quoted_hit(token.start("string"), token["string"], key)
        elif token.lastgroup == "bare":
            value, start = token["bare"].rstrip(), token.start("bare")
            if value.casefold() not in YAML_NOT_TEXT:
                yield Hit(start, start + len(value), value, key)


_YAML_EXPLICIT_KEY = re.compile(r"[ \t]*(?:-[ \t]+)*\?[ \t]+['\"]")
_YAML_COLON = re.compile(r"[ \t]*:")


def yaml_keys(text: str, spans: Iterable[tuple[int, int]]) -> set[tuple[int, int]]:
    """The quoted keys, written `"a":` or `? "a"`."""
    split = list(split_lines(text))  # as the YAML reader splits them
    starts = [offset for offset, _ in split]
    lines: dict[int, tuple[int, int]] = {}  # where code ends, and a `? "` key starts
    keys = set()
    for start, end in spans:
        number = bisect_right(starts, start) - 1
        if number not in lines:
            begin, line = split[number]
            explicit = _YAML_EXPLICIT_KEY.match(line)
            lines[number] = (
                begin + len(_without_comment(line)),
                begin + explicit.end() if explicit else -1,
            )
        code_end, explicit_start = lines[number]
        quote = text[start - 1 : start]
        if end > code_end or quote not in ("'", '"') or text[end : end + 1] != quote:
            continue
        if start == explicit_start or _YAML_COLON.match(text, end + 1):
            keys.add((start, end))
    return keys
