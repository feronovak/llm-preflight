"""The YAML reader, which reads lines and not a parsed document."""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import NamedTuple

from .positions import (
    STRING,
    YAML_NOT_TEXT,
    Hit,
    before_date,
    is_known_plain,
    is_model_key,
    names_model,
    nested_hit,
    pair_hits,
    quoted_hit,
    split_lines,
)

# An escaped quote opens no string; trying each takes quadratic time.
_ESCAPE = r'\\[\\"]'
# An apostrophe inside a word, as in `don't` or `don''t`, opens no string, and
# two of them inside a string do not end it.
_YAML_QUOTED = re.compile(
    # The quote comes first, so that a line is searched for quotes only.
    r"\"(?<![\w']\")(?:[^\"\\]|\\.)*\"|'(?<![\w']')[^']*(?:''[^']*)*'(?!')"
    rf"|{_ESCAPE}"
)
# The first text of each line that has any.
_CONTENT_LINE = re.compile(r"^([ \t]*)(\S[^\r\n]*)", re.MULTILINE)
_YAML_COMMENT = re.compile(rf"(?P<string>{STRING}|{_ESCAPE})|(?<!\S)#")
_YAML_KEY = re.compile(
    r"(?:^[ \t]*(?:-[ \t]+)*|[{,][ \t]*)"
    r"(?P<key>\"[^\"]*\"|'[^']*'|[^\s:#{}\[\],'\"&*!|>-][^\s:#{}\[\],'\"]*)"
    r"[ \t]*:(?=\s|$|[\"'\[{])"
)
_SPACES = re.compile(r"\s*")
# The blanks after a key, then the anchors and tags of its value.
_BEFORE_VALUE = re.compile(r"\s*(?:[&!][^\s\[\]{},]*[ \t]*)*")
_NO_PLAIN = ("{", '"', "'", "$")  # what starts neither a plain value nor a list
_FLOW_END = re.compile(r"[,}\]]")
_YAML_DECORATION = re.compile(r"(?:[&!][^\s\[\]{},]*[ \t]*)*")
_DECORATION_MARKS = ("&", "!")  # what an anchor or a tag starts with
# An anchor or tag with a value after it.
_DECORATION = r"(?:[&!][^\s\[\]{},]*\s+)"
_DECORATED = re.compile(rf"^{_DECORATION}+(?![|>\s])")
_YAML_ITEM = re.compile(r"(?P<indent>[ \t]*)-[ \t]+(?:-[ \t]+)*(?P<item>.*)")
_YAML_MAPPING = re.compile(r"(?:[^'\"\[{]*?|(?:" + STRING + r")[ \t]*):(?:\s|$)")
_FLOW_TOKEN = re.compile(
    r"(?P<comment>(?<!\S)#[^\n]*)|(?P<punct>[\[\]{},])"
    rf"|{_DECORATION}*(?:(?P<string>{STRING})"
    r"|(?P<bare>[^\s\[\]{},'\"#][^\[\]{},#\r\n]*))"
)
# An item in brackets that is whole on its line, with pairs in it one deep. A quote
# counts only where a value starts and ends; any other ends the reading.
_IN_ITEM = r"[^\[\]{}\"'#\n]*"
_IN_ITEM += (
    r"(?:(?:(?<=[\[{,:])|(?<=[\[{,:] ))(?:\"(?:[^\"\\\n]|\\.)*\"|'[^'\n]*')"
    rf"(?=[ \t]*[,:\]}}]){_IN_ITEM})*"
)
_IN_ITEM += rf"(?:(?:\[{_IN_ITEM}\]|{{{_IN_ITEM}}}){_IN_ITEM})*"
_NESTED_ITEM = re.compile(rf"\[{_IN_ITEM}\]|{{{_IN_ITEM}}}")
_ITEM_LIMIT = 1000  # so that an item that does not end costs a bounded time
# What ends an item; text after a template, as in `${P}x`, is no item of its own.
_ITEM_END = re.compile(r"\s*[,\]]")
_QUOTE = re.compile("[\"']")
# A line in no flow that has no string, comment, anchor or tag, and does not end
# in a list marker: a node may start after it only when it ends in a colon.
_PLAIN_LINE = re.compile(r"[^\[\]{}\"'#&!]*[^\[\]{}\"'#&!\s?-]")
# The two patterns below keep a state for each repeat of a group, more than 100
# bytes a character, so only a line shorter than this is tried against them.
_SHORT = 4096
# Openers, then no other, no comment, anchor or tag, strings only after `: `, a comma.
_OPENERS_LINE = re.compile(r"[\[{]+(?:[^\[{\"'#&!]|(?<=: )(?:'[^']*'|\"[^\"\\]*\"))*,")
# An entry that is whole on its line: a plain value, a string, or a flow nested once
# at most. A flow without `-`, `/` and `@` holds no known ID, and `|` could open a block.
_IN_FLOW = r"[^\[\]{}\"'#&!|>/@\n-]*"
# A plain value ends on no space, so that only `\s*` takes a run of them: trying
# every split of a run between the two takes quadratic time.
_PLAIN_VALUE = r"[\w./](?:[^\[\]{},\"'#&!|>]*[^\[\]{},\"'#&!|>\s])?"
_ORDINARY = re.compile(
    r"(?P<indent>[ \t]*)(?P<item>(?:-[ \t]+)*)(?P<key>\w[\w./-]*):"
    rf"(?:[ \t]+(?:\"[^\"\\]*\"|'[^']*'|(?P<plain>{_PLAIN_VALUE})"
    rf"|(?P<flow>[\[{{]{_IN_FLOW}(?:[\[{{]{_IN_FLOW}[\]}}]{_IN_FLOW})*[\]}}])))?\s*"
)
# With its templates as letters: a line that is one word, as an item or not.
_WORD_LINE = re.compile(
    r"(?P<indent>[ \t]*)(?P<item>(?:-[ \t]+)*)(?P<word>\w[\w./-]*)\s*"
)
# A line that is one word, or a list of words in brackets.
_LONE_VALUE = re.compile(
    r"(?P<indent>[ \t]*)(?P<value>\w[\w./-]*"
    r"|\[[ \t]*\w[\w./-]*(?:[ \t]*,[ \t]*\w[\w./-]*)*[ \t]*\])[ \t]*"
)
# With its templates as letters: a key that is quotes around them.
_QUOTED_KEY = re.compile(
    r"(?P<head>[ \t]*(?:-[ \t]+)*)(?P<key>(?P<quote>[\"'])x+(?P=quote))(?=:)"
)
# The end of a templated key that began on an earlier line.
_KEY_END = re.compile(r"(?P<indent>[ \t]*)-?\}\}:\s*")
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
_STATED_INDENT = re.compile(r"[1-9]")  # the digit a block mark may state
# A line's content that starts with a key, spaces and other characters included.
_KEY_LINE = re.compile(
    r"(?:(?:\"(?:[^\"\\]|\\.)*\"|'[^']*(?:''[^']*)*')[ \t]*"
    # A plain key takes the spaces before its colon itself.
    r"|[^\"'\[{%#\s][^:#]*(?:(?::(?!\s|$)|(?<!\s)#)[^:#]*)*)"
    r":(?:\s|$)"
)
# The `?` that opens a key of a mapping written on lines of its own.
_EXPLICIT_KEY = re.compile(r"\?(?:\s|$)")
# A key that is a flow collection, as in `[a, b]:`.
_FLOW_KEY = re.compile(r"[\[{].*[\]}][ \t]*:(?:\s|$)")
# The templates that open a span in a YAML file, and what closes each.
# A template whole on its line. No `{` inside, so that a run of openers is linear.
_LINE_END = "\r\n\x0b\x0c\x1c-\x1e\x85\u2028\u2029"
_TEMPLATE = re.compile(
    rf"\{{\{{[^{{}}{_LINE_END}]*\}}\}}|\{{%[^{{%{_LINE_END}]*%\}}"
    rf"|(?<!\$)\{{#[^{{#{_LINE_END}]*#\}}|\{{[{{%]|(?<!\$)\{{#"
)
_TEMPLATE_ENDS = {"{{": "}}", "{%": "%}", "{#": "#}"}
_OPENER = len("{{")  # a match this long is an opener alone, not a whole template
# Every character but the ones that end a line.
_NO_LINE_END = re.compile(f"[^{_LINE_END}]")
# After blanks: the end of a line, or the comment that ends it.
_LINE_OVER = re.compile(rf"[{_LINE_END}]|\Z|(?<=[ \t])#")
# What may follow a quoted scalar on its line. A quote inside a template ends
# no scalar, as in `"{{ include "name" . }}"`.
_SCALAR_END = re.compile(r"\s*(?:[,\]}:#]|$)")
_YAML_ENTRY = re.compile(
    r"[ \t]*(?P<key>\"[^\"]*\"|'[^']*'|[^\s:#\"'\[\]{}-][^\s:#]*)[ \t]*:[ \t]+"
    r"(?P<value>\S.*)"
)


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


def _comment_end(
    text: str, offset: int, line: str, starts: list[int], ends: list[int]
) -> int:
    """Where on a line a `{#` comment from an earlier line ends; 0 when none does."""
    index = bisect_right(ends, offset)
    if (
        index == len(ends)
        or starts[index] >= offset
        or ends[index] > offset + len(line)
    ):
        return 0
    return ends[index] - offset if text.startswith("{#", starts[index]) else 0


def _without_templates(text: str) -> tuple[str, list[int], list[int]]:
    """The text with each template span as plain letters, at the same offsets.

    Also where each span starts, and where each ends.

    An opener whose closer never comes is left as it is, and so is one in a
    string or comment whose closer is on a later line: it is text.
    """
    parts: list[str] = []
    starts: list[int] = []
    ends_at: list[int] = []
    copied = position = 0
    ends: dict[str, int] = {}  # the next closer of each kind; -1 when none is left
    spans: list[tuple[int, int, int]] | None = None  # for a closer on a later line
    while opener := _TEMPLATE.search(text, position):
        start, position = opener.span()
        if position - start > _OPENER:
            parts += [text[copied:start], "x" * (position - start)]
            copied = position
            starts.append(start)
            ends_at.append(position)
            continue
        closer = _TEMPLATE_ENDS[opener[0]]
        found = ends.get(closer, 0)
        if 0 <= found < start + 2:
            found = ends[closer] = text.find(closer, start + 2)
        if spans is None and len(text[start : found + 1].splitlines()) > 1:
            spans = list(_text_spans(text))
        index = bisect_right(spans or [], (start, len(text))) - 1
        _, end, line_end = spans[index] if spans and index >= 0 else (0, 0, 0)
        if found < 0 or (start < end and line_end <= found):
            position = start + 1
            continue
        position = found + 2
        parts += [text[copied:start], _NO_LINE_END.sub("x", text[start:position])]
        copied = position
        starts.append(start)
        ends_at.append(position)
    return "".join(parts) + text[copied:], starts, ends_at


def known_words(text: str, bundled: frozenset[str]) -> set[str]:
    """The words of a file that are known model IDs, for the plain values."""
    bare = {word.strip("[]{}") for word in set(text.replace(",", " ").split())}
    return {
        word
        for word in bare
        if is_known_plain(word, bundled) or ("@" in word and before_date(word, bundled))
    }


# After a value: the end of a flow item, a comment, or a line with a key or an item.
_USUAL_NEXT = re.compile(r"[ \t]*(?:[,\]}#]|\r?\n(?:[ \t]*[\w.-]+:\s|([ \t]*)-[ \t]))")
_ONE_LINE = 1 << 30  # a column no line is beyond: the value ends on its line
_NOT_TEXT = ("#", "<", "%", "{{", "{%", "{#")
_REST_OF_LINE = re.compile(f"[^{_LINE_END}]*")
_REST_OF_ITEM = re.compile(r"[^\[\]{},'\"#]*")
# A line, or what it holds of a value, that is only markers, anchors and tags.
_NO_VALUE = re.compile(r"(?:[ \t]*(?:(?P<mark>[-?:])|[&!][^\s\[\]{},]*)(?!\S))+")

# A run of list markers, each with the blanks after it.
_MARKERS = re.compile(r"(?:[-?](?!\S)[ \t]*)+")
_BLANKS = re.compile(r"[ \t]*")
# In a line with its templates as letters: only templates, then a list marker.
_TEMPLATED_MARKER = re.compile(r"[ \t?-]*x[x \t?-]*(?<!\S)[-?][ \t]*")
# Where a walk over the start of a line stands: the position, the column there,
# that of the first template, of the last marker and of the last one before it.
_Walk = tuple[int, int, int | None, int | None, int | None]


def _due_columns(doc: _Document, offset: int, end: int) -> tuple[int, int, int]:
    """What the value below a line is indented beyond, where text and an item follow.

    A template that leads the line may be the start of its key, or a control tag
    that leaves no text. A further line of text is beyond the first of the two
    columns; one that is a list item is beyond the key without the template. The
    third is the last list marker before the first template, or without one the
    first column: below a marker, its item's text is beyond no more than that.

    `doc.walked` holds, for a template that goes on past a line, where the walk to
    it stood, so that the lines inside it do not walk there again.
    """
    lines, starts, ends, walked = doc.lines, doc.starts, doc.ends, doc.walked
    index = bisect_right(ends, offset)
    position = offset
    column = 0  # without the templates
    first = marker = None  # the column of the first template and the last marker
    lead = None  # the last marker before the first template
    # A line that starts in a template goes on from the line that opens it.
    while index < len(starts) and starts[index] < position:
        if index in walked:
            position, column, first, marker, lead = walked[index]
        else:
            position = lines[bisect_left(lines, (starts[index] + 1, "")) - 1][0]
        index = bisect_right(ends, position)
    last = bisect_right(ends, end)  # the template that goes on past this line
    open_at = starts[last] if last < len(starts) and starts[last] < end else None
    while True:
        # The pattern can match nothing, so `match` never returns None.
        blanks = _BLANKS.match(doc.text, position).end()  # type: ignore[union-attr]
        column, position = column + blanks - position, blanks
        if index < len(starts) and starts[index] == position:
            if position == open_at:
                walked[index] = position, column, first, marker, lead
            if first is None:
                first, lead = column, marker
            position, index = ends[index], index + 1
        elif position < end and (run := _MARKERS.match(doc.text, position)):
            marker = column + len(run[0].rstrip()) - 1  # of the last one
            column, position = column + len(run[0]), run.end()
        else:
            break
    if open_at is not None and position < open_at:  # it stopped short of it
        walked[last] = position, column, first, marker, lead
    if marker is not None and position >= end:
        column = marker
    first = column if first is None else first
    return first, column, first if lead is None else lead


def _value_end(text: str, end: int, column: int | None, item: int = 0) -> int:
    """Where a plain value ends whose first line ends at `end`, with its next line.

    `column` is what a further line is indented beyond; None in a flow. One that
    starts with a list marker is beyond `item` too. A next line that may be no text
    (a comment, a key, a template) leaves the value as it is.
    """
    if usual := _USUAL_NEXT.match(text, end):
        dash = usual.end(1)
        if dash < 0 or column is None or dash - usual.start(1) <= max(column, item):
            return end
    # The pattern can match nothing, so `match` never returns None.
    more = _SPACES.match(text, end).end()  # type: ignore[union-attr]
    gap = (text[end:more] + "x").splitlines()
    if len(gap) == 1 or more == len(text) or text.startswith(_NOT_TEXT, more):
        return end
    # The pattern can match nothing, so `match` never returns None.
    line = _REST_OF_LINE.match(text, more)[0]  # type: ignore[index]
    if column is None:
        line = _FLOW_END.split(line, maxsplit=1)[0]
        if not line or line[0] in "[{:" or line.startswith("- "):
            return end
    elif len(gap[-1]) - 1 <= (max(column, item) if _MARKERS.match(line) else column):
        return end
    line = _without_comment(line).rstrip()
    return end if _KEY_LINE.match(line) else more + len(line)


def _no_items(value: str) -> bool:
    """Whether a list opens on a collection and does not close, with no own item."""
    return value.startswith(("[{", "[[")) and "]" not in value


def _bare_hits(
    doc: _Document, at: int, value: str, column: int | None, item: int = 0
) -> Iterator[Hit]:
    """The known IDs that a plain value or a `[...]` list holds, without a key."""
    if _no_items(value):
        return
    if value.startswith("["):
        found = _flow_hits(doc.text, at + 1, "", "]" in value)
        yield from (h for h in found if h.value in doc.known)
    elif value in doc.known:
        end = at + len(value)
        if _value_end(doc.text, end, column, item) == end:
            yield Hit(at, end, value, "")


# The column, the line and the model `name:` of a pair of `name:` and `value:`.
_Env = tuple[int, int, str]
# What a line read quickly leaves: the indent its scalar goes on beyond, the column
# a value below it is beyond when one is due, and whether it ends the pair of
# `name:` and `value:`.
_Left = tuple[int | None, int | None, bool]


class _Document(NamedTuple):
    """What stays as it is while one file is read."""

    text: str
    # The text with its templates as letters: flows and strings are followed
    # without templates; keys are read with them.
    shapes: str
    known: set[str]
    lines: list[tuple[int, str]]
    starts: list[int]  # where each template starts
    ends: list[int]  # and where it ends
    opens_at: set[int]  # `starts`, for a lookup
    closing: _LastEnds
    walked: dict[int, _Walk]  # see `_due_columns`


def _document(text: str, known: set[str]) -> _Document:
    shapes, starts, ends = _without_templates(text)
    lines = list(split_lines(text))
    closing = _LastEnds(shapes)
    opens_at = set(starts)
    return _Document(text, shapes, known, lines, starts, ends, opens_at, closing, {})


@dataclass(slots=True)
class _State:
    """The line being read, and what the lines so far leave open."""

    block: int | None = None  # indent of the key that opened a block scalar
    listing: tuple[str, int, int | None] | None = None  # key, indent, item indent
    dashes: tuple[int, ...] = ()  # columns of the lists open under it, outer first
    child: int | None = None  # indent of the entries of a mapping under it
    mapped: bool = False  # it holds a mapping, so a list in it is another key's
    # The lists, with their dashes and the two marks of their keys below, that a
    # later model key set aside.
    outer: list[tuple[tuple[str, int, int | None], tuple[int, ...], bool, int]] = field(
        default_factory=list
    )
    # Where the templates last judged end, and whether they fill their lines.
    templates: tuple[int, bool] = (0, False)
    passed: bool = False  # such a line stood below the listing key
    held: int = 0  # where the template that the listing key stands in ends
    awaiting: bool = False  # the value of the listing key may be on the next line
    # A dash, anchor or tag stands alone: a plain value beyond this column is its.
    lone: int | None = None
    depth: int = 0  # flow collections still open from earlier lines
    quote: str = ""  # of a string that is still open
    value_due: bool = True  # whether a node may start on the next line
    below: int = 0  # the column of the last key whose value is on a later line
    item_below: int = 0  # what a list item is beyond too, after a template
    scalar: int | None = None  # indent that the rest of a scalar is beyond
    block_scalar: bool = False  # whether that scalar is a block, which may hold `a: b`
    env: _Env | None = None
    # The line being read in full.
    in_list: bool = False  # it is an item of one of the lists in `dashes`
    offset: int = 0
    raw: str = ""  # as it is written
    shape: str = ""  # with its templates as letters
    rest: str | None = None  # what to follow of it, when a string reaches into it
    indent: int = 0
    code: str = ""  # without its comment
    # The column that the text of the open block is beyond, where it is certain.
    text_beyond: int | None = None
    in_text: bool = False  # it is that text: no mark in it opens a block
    # It only closes a comment from an earlier line, so it ends no list and no pair.
    closes: bool = False
    # Collected here: passing each up through every phase would slow the scan.
    hits: list[Hit] = field(default_factory=list)


def _cut_comment(line: str, shape: str) -> tuple[str, str]:
    """A templated line and its shape, both without the comment that ends them.

    As they are unless both start that comment at the same place: a `#` may be
    a template's own, and then the line is read in full.
    """
    end = shape.find("#")
    # With no quote before it, a `#` after a blank in both is the comment.
    if not (
        end > 0
        and end == line.find("#")
        and shape[end - 1] in " \t"
        and not _QUOTE.search(shape, 0, end)
    ):
        end = len(_without_comment(shape))
        if end == len(shape) or len(_without_comment(line)) != end:
            return line, shape
    return line[:end].rstrip(), shape[:end].rstrip()


def _templated_key(
    offset: int, line: str, key: tuple[int, int], quoted: bool, opens_at: set[int]
) -> bool:
    """Whether the key at `key` is templated in a way that names no model.

    It starts with a template, in quotes or not, or with text before one that
    opens on this line.
    """
    start, end = key
    if quoted:
        name = line[start + 1 : end - 1]
        return offset + start + 1 in opens_at and not (
            ":" in name or is_model_key(name)
        )
    if offset + start in opens_at:
        return True
    brace = line.find("{", start, end)
    # A `}` before it may close a template from an earlier line.
    return offset + brace in opens_at and "}" not in line[:brace]


def _quick_word(
    doc: _Document, state: _State, offset: int, line: str, word: re.Match[str]
) -> _Left | None:
    """`_quick` for a line that is one word, as an item or not."""
    scalar, block, env = state.scalar, state.block, state.env
    indent, start = word.end("indent"), word.start("word")
    if (
        (block is not None and indent > block)
        or (scalar is not None and indent > scalar)
        or word["word"] in doc.known
        or (":" in line and _YAML_KEY.search(line))
    ):
        return None
    # Only a list item may be a word as written: any other is a whole template.
    if (word.string != line or not word["item"]) and (
        offset + start not in doc.opens_at or word["word"].strip("x")
    ):
        return None
    ends_pair = bool(word["item"]) or (env is not None and indent < env[0])
    column = line.rindex("-", 0, start) if word["item"] else None
    return column, None, ends_pair


def _quick_entry(
    doc: _Document, state: _State, offset: int, line: str, shape: str
) -> _Left | None:
    """`_quick` for a templated line with a key."""
    scalar, block, env = state.scalar, state.block, state.env
    quoted = _QUOTED_KEY.match(shape) if '"' in shape or "'" in shape else None
    if quoted:  # read as letters, so that it is an entry like any other
        letters = "x" * len(quoted["key"])
        entry = _ORDINARY.fullmatch(quoted["head"] + letters + shape[quoted.end() :])
    else:
        entry = _ORDINARY.fullmatch(shape)
    if not entry or entry["flow"]:
        return None
    indent, start, colon = entry.end("indent"), entry.start("key"), entry.end("key")
    due = shape.rstrip()[-1] == ":"
    plain = line[start:colon] == shape[start:colon]  # the template is in the value
    if (
        (block is not None and indent > block)
        # It is the value that ends in a colon.
        or (due and shape[colon + 1 :].strip())
        # A quoted key is one that this finds; `_templated_key` says what it names.
        or _YAML_KEY.search(line, colon if plain or quoted else 0)
    ):
        return None
    ends_pair = bool(entry["item"]) or (env is not None and indent < env[0])
    if plain:
        named = (
            is_model_key(entry["key"])
            or (
                entry["key"] in ("name", "value")
                and (env or "model" in line.casefold())
            )
            or line[colon + 1 :].strip() in doc.known
        )
        return None if named else (start, None, ends_pair)
    if (
        not _templated_key(offset, line, (start, colon), bool(quoted), doc.opens_at)
        # A known ID is read where the line is one word, or after a quoted key.
        or line[start:].rstrip() in doc.known
        or (quoted and line[colon + 1 :].strip() in doc.known)
        or (scalar is not None and indent > scalar)
    ):
        return None
    if due:
        return None, start, ends_pair
    # A line that starts in a template is no value of its own.
    return None if shape[indent] != line[indent] else start, None, ends_pair


def _quick(
    doc: _Document, state: _State, offset: int, line: str, shape: str
) -> _Left | None:
    """What a line that names no model leaves behind; None to read it in full."""
    # A word has no colon, and a quoted key has a quote: most lines try neither.
    word = None if ":" in shape else _WORD_LINE.fullmatch(shape)
    if word:
        return _quick_word(doc, state, offset, line, word)
    if shape == line:
        return None
    return _quick_entry(doc, state, offset, line, shape)


def yaml_hits(text: str, known: set[str]) -> Iterator[Hit]:
    """The values at model keys and, without a key, the `known` ones elsewhere."""
    doc, state = _document(text, known), _State()
    shaped = doc.lines if doc.shapes == text else split_lines(doc.shapes)
    for (offset, line), (_, shape) in zip(doc.lines, shaped, strict=True):
        if state.lone is not None and _lone_word(doc, state, offset, line, shape):
            continue
        # Most lines name no model and change nothing: they are not read further.
        if not (
            state.depth
            or state.quote
            or state.listing
            or (state.block_scalar and state.scalar is not None)
        ):
            short = len(line) < _SHORT
            entry = short and shape == line and _ORDINARY.fullmatch(line)
            if (
                entry
                and (state.block is None or entry.end("indent") <= state.block)
                and not is_model_key(entry["key"])
                and (entry["plain"] or line[entry.start("key") :]).strip() not in known
                # A pair of `name:` and `value:`, or a key in a flow, may name one.
                and not (
                    (entry["flow"] or entry["key"] in ("name", "value"))
                    and (state.env or "model" in line.casefold())
                )
            ):
                state.block, state.block_scalar = None, False
                state.value_due = line.rstrip()[-1] == ":"
                if state.value_due:
                    state.below, state.item_below = entry.start("key"), 0
                state.scalar = None if state.value_due else entry.start("key")
                if state.env and (entry["item"] or entry.end("indent") < state.env[0]):
                    state.env = None
                continue
            if entry and entry["plain"] and _read_pair(doc, state, offset, entry):
                continue
            if short and not entry:
                code, letters = line, shape
                if shape != line:
                    key_end = _KEY_END.fullmatch(line)
                    if key_end and _read_key_end(doc, state, offset, key_end, shape):
                        continue
                    if "#" in line:
                        code, letters = _cut_comment(line, shape)
                if "#" not in code and (
                    quick := _quick(doc, state, offset, code, letters)
                ):
                    _apply_quick(state, quick)
                    continue
        state.offset, state.raw, state.shape = offset, line, shape
        _read_line(doc, state)
    return iter(state.hits)


def _lone_word(
    doc: _Document, state: _State, offset: int, line: str, shape: str
) -> bool:
    """Read a plain value below a lone marker; False to read the line in full.

    A file may hold thousands, and reading one in full takes several times as long.
    It reports what `_read_line` would, a known ID only once, and leaves the same open.
    """
    found = len(line) < _SHORT and shape == line and _LONE_VALUE.fullmatch(line)
    if not found:
        return False
    value, indent = found["value"], found.end("indent")
    column, listing = state.lone, state.listing
    assert column is not None  # nosec B101  # the caller asked
    # What else is open may give the line another reading.
    busy = state.depth or state.quote or state.held or state.mapped or state.outer
    scalar_or_block = state.scalar is not None or state.block is not None
    if not listing or indent <= column or busy or scalar_or_block or state.env:
        return False
    key, _, item_indent = listing
    # Under a key like a credential's, only the read without a key takes an alias.
    if not names_model(key):
        return False
    if item_indent is None:  # as `_mapping_entry_hits` notes
        state.child = indent if state.child is None else state.child
    at = offset + indent
    state.hits.extend(_yaml_value(doc.text, at, value, key, column))
    state.lone, state.awaiting, state.text_beyond = None, False, None
    state.block_scalar, state.value_due = False, False
    # A list ends on its line; a word may go on.
    state.scalar = None if value[0] == "[" else max(indent - 1, 0)
    return True


def _read_pair(
    doc: _Document, state: _State, offset: int, entry: re.Match[str]
) -> bool:
    """Read a plain `name:` that starts a pair, or the `value:` of a model's.

    False, with nothing noted, when the line is to be read in full.
    """
    key, plain, env = entry["key"], entry["plain"], state.env
    indent, column = entry.end("indent"), entry.start("key")
    if plain[-1] == ":" or (state.block is not None and indent > state.block):
        return False
    if env and (entry["item"] or indent < env[0]):
        env = None
    if key == "name" and plain not in doc.known:
        _note_name(state, plain, 0, column)
    elif key == "value" and env and column == env[0]:
        state.env = None
        at = offset + entry.start("plain")
        state.hits.extend(_yaml_value(doc.text, at, plain, env[2], column))
    else:
        return False
    state.block, state.block_scalar = None, False
    state.scalar, state.value_due = column, False
    return True


def _read_key_end(
    doc: _Document, state: _State, offset: int, key_end: re.Match[str], shape: str
) -> bool:
    """Read the end of a templated key, with its value on a later line."""
    indent = key_end.end("indent")
    if shape.rstrip()[-2:] != "x:" or (
        state.block is not None and indent > state.block
    ):
        return False
    state.block, state.block_scalar = None, False
    state.scalar, state.value_due = None, True
    code_end = offset + len(key_end.string.rstrip())
    state.below, state.item_below, _ = _due_columns(doc, offset, code_end)
    if state.env and indent < state.env[0]:
        state.env = None
    return True


def _apply_quick(state: _State, quick: _Left) -> None:
    """Note what a line that was read quickly leaves open."""
    state.block, state.block_scalar = None, False
    state.scalar, due_at, ends_pair = quick
    state.value_due = due_at is not None
    if due_at is not None:
        state.below = state.item_below = due_at
    if ends_pair:
        state.env = None


def _read_line(doc: _Document, state: _State) -> None:
    """Read the line the state holds in full."""
    line = state.raw
    rest, also = _string_end(state) if state.quote else (None, "")
    indent = len(line) - len(line.lstrip())
    if state.block is not None and (not line.strip() or indent > state.block):
        return  # text of the block
    state.block = None
    code = (_without_comment(line) if "#" in line else line).rstrip()
    read, closes = code, False  # what keys are read in
    if rest is None and "#}" in line and (tail := _comment_tail(doc, state)):
        code, read, closes = line[: len(tail)], tail, True
    if not code and not also:
        return
    state.rest, state.indent, state.code, state.closes = rest, indent, code, closes
    if state.scalar is not None and (
        indent <= state.scalar
        or (not state.block_scalar and _key_column(code) is not None)
    ):
        state.scalar = None
    _note_block_text(state)
    # Whether the line may hold a plain value without a key.
    begins = doc.known and state.scalar is None and rest is None and not state.quote
    due = state.value_due
    depth_after = _follow_structure(doc, state)
    item = _YAML_ITEM.fullmatch(code) if code.startswith("-", indent) else None
    if state.held:
        _end_held(state)
    next_line, state.awaiting = state.awaiting, False
    # A block mark alone, as a list item or on the line after its key.
    alone = item["item"] if item else code[indent:]
    if state.env and not closes and (item or indent < state.env[0]):
        state.env = None
    # A list item, or a value below its key; few lines can hold one.
    if begins and alone and (state.depth or alone[0] in "&![" or alone in doc.known):
        _unkeyed_hits(doc, state, item, due)
    if state.listing and not _is_template_line(doc, state):
        _take_up_outer(state, next_line)
        state.in_list = _in_open_list(state, item, alone == "-", due)
        _note_mapping(state, item)
        _lone_hits(doc, state, item, alone)
        _listed_hits(doc, state, item, alone, next_line)
        while state.outer and not state.listing:  # the line may go on with it
            _pop_outer(state)
            state.in_list = _in_open_list(state, item, alone == "-", due)
            _listed_hits(doc, state, item, alone, next_line=False)
    if ":" in read:  # a key
        _keyed_hits(doc, state, read)
    if ":" in also:
        _keyed_hits(doc, state, also)
    if state.value_due or state.shape != line:
        _note_due(doc, state, depth_after)
    state.depth = depth_after


def _note_block_text(state: _State) -> None:
    """Say whether the line is text of a block, and note one that it opens.

    A doubtful line leaves it unsaid: a mark below it is then read, which may
    report block text but hides no model.
    """
    ended = state.scalar is None or not state.block_scalar
    if ended or (state.text_beyond is not None and state.indent <= state.text_beyond):
        state.text_beyond = None
    state.in_text = state.text_beyond is not None
    # Not in a string or a flow, and not templated: a template may hide the column.
    plain = state.rest is None and not (state.quote or state.depth)
    if not state.in_text and plain and state.shape == state.raw:
        state.text_beyond = _text_column(state.code)


def _string_end(state: _State) -> tuple[str, str]:
    """What follows an open string on the line: as its shape, and as it is written.

    A string that is open stops brackets being followed, not lines being read.
    """
    end = _STRING_ENDS[state.quote].match(state.shape)
    if not end:
        return "", ""
    state.quote = ""
    # Blanked, so that every offset on the line stays where it is.
    blanked = " " * end.end()
    also = _without_comment(blanked + state.raw[end.end() :]).rstrip()
    return blanked + state.shape[end.end() :], also


def _comment_tail(doc: _Document, state: _State) -> str:
    """The line past a `{#` comment from an earlier line, when it holds a key.

    A comment's closer is no YAML comment, so a key after it is read.
    """
    offset, line = state.offset, state.raw
    if state.shape == line:
        return ""
    at = _comment_end(doc.text, offset, line, doc.starts, doc.ends)
    tail = _without_comment(" " * at + line[at:]).rstrip() if at else ""
    return tail if ":" in tail else ""


def _follow_structure(doc: _Document, state: _State) -> int:
    """Follow the flows and strings of the line; the flows open after it.

    Also notes a scalar that further lines may go on with.
    """
    structure = state.shape if state.rest is None else state.rest
    if state.scalar is not None or not structure.strip() or state.quote:
        return state.depth
    depth_after, opened, state.value_due = _follow_line(
        structure, state.depth, state.value_due
    )
    # A line deeper than one that has its value only continues that value.
    if state.rest is None and not state.depth and not depth_after and opened is None:
        code, indent = state.code, state.indent
        value = code if structure == state.raw else _without_comment(structure).rstrip()
        state.block_scalar = _opens_block(value)
        # A line that starts in a template is no value of its own.
        templated = (
            state.shape != state.raw
            and state.shape[indent : indent + 1] != state.raw[indent : indent + 1]
        )
        # Nor is one with a list marker after a template: a value may follow.
        if state.block_scalar or (
            not state.value_due
            and not templated
            and not (value != code and _TEMPLATED_MARKER.fullmatch(value))
        ):
            state.scalar = _scalar_indent(value, state.block_scalar)
    if opened is not None:
        mark = structure[opened]
        if doc.closing.has(mark, state.offset + opened + 1):
            state.quote = mark
    return depth_after


def _unkeyed_hits(
    doc: _Document, state: _State, item: re.Match[str] | None, due: bool
) -> None:
    """The known IDs the line holds as a list item, or as a value below its key."""
    code = state.code
    alone = item["item"] if item else code[state.indent :]
    value = _DECORATED.sub("", alone) if alone[:1] in "&!" else alone
    at = state.offset + len(code) - len(value)
    if state.depth:  # in a flow, a line may only go on with a plain value
        value = _plain_value(value, 0, in_flow=True) if due else ""
    if value in doc.known or (value[:1] == "[" and not _no_items(value)):
        beyond = None if state.depth else state.below
        beyond_item = state.item_below
        if item and not state.depth:  # the column of the last `-`
            beyond, beyond_item = code.rfind("-", 0, item.start("item")), 0
        state.hits.extend(_bare_hits(doc, at, value, beyond, beyond_item))


def _in_open_list(
    state: _State, item: re.Match[str] | None, lone_dash: bool, due: bool
) -> bool:
    """Whether the line is an item of a list the listing key holds, at any depth.

    Notes the columns of its dashes. A list below another key is not one of them.
    """
    code, indent, dashes = state.code, state.indent, state.dashes
    if state.in_text or state.depth or state.rest is not None:
        return False
    index = bisect_left(dashes, indent)
    if not (item or lone_dash):
        if index < len(dashes) and _KEY_LINE.match(code, indent):
            state.dashes = dashes[:index]  # a key ends the lists it is not inside
        return False
    if not dashes:  # the first list, or one below another key of a mapping
        if state.listing and state.listing[2] not in (None, indent):
            return False
    elif dashes[index : index + 1] != (indent,):
        # Not beside an open list; one starts here only below a dash left alone.
        above = bisect_left(dashes, state.below)
        if not (due and above < index and dashes[above] == state.below):
            return False
    end = item.start("item") if item and not lone_dash else len(code)
    own, at = [], indent
    while at >= 0:
        own.append(at)
        at = code.find("-", at + 1, end)
    state.dashes = (*dashes[:index], *own)
    return True


def _pop_outer(state: _State) -> None:
    """Take up the last list that was set aside."""
    state.listing, state.dashes, passed, state.held = state.outer.pop()
    state.passed = state.passed or passed
    state.mapped = False


def _end_held(state: _State) -> None:
    """End the list of a key inside a template, where the template ends by this line.

    By position, as a line such as `#}` alone is never judged as a list's line.
    """
    end = state.offset + len(state.raw)
    while state.listing and 0 < state.held <= end:
        state.awaiting = False
        if state.outer:
            _pop_outer(state)
        else:
            state.listing, state.held = None, 0


def _is_template_line(doc: _Document, state: _State) -> bool:
    """Whether the line leaves the lists as they are: it holds only templates.

    For a line no deeper than the listing key, and for the lines inside such a
    template. One that starts in a template is judged with what follows the
    template's end, which may make it a key. In a mapping, a template line ends
    the listing: a list after it may be another key's.
    """
    assert state.listing  # nosec B101  # the caller asked
    # A line that equals its shape has no template, unless it is all `x`: the
    # letters that stand for a template, which a line inside one may hold itself.
    if state.mapped or (state.shape == state.raw and state.raw.strip("x")):
        return False
    at = state.offset + state.indent
    judged_to, alone = state.templates
    if at >= judged_to:
        if state.indent > state.listing[1]:
            return False
        index = bisect_right(doc.ends, at)
        if index == len(doc.starts) or doc.starts[index] > at:
            return False
        while index < len(doc.starts) and doc.starts[index] <= at:
            # The pattern can match nothing, so `match` never returns None.
            at = _BLANKS.match(doc.text, doc.ends[index]).end()  # type: ignore[union-attr]
            index += 1
        alone = bool(_LINE_OVER.match(doc.text, at))
        state.templates = at, alone
    state.passed = state.passed or alone
    state.lone = None if alone else state.lone  # the name below stays unread
    return alone


def _take_up_outer(state: _State, next_line: bool) -> None:
    """Take up a list set aside, where the line is left of the inner list's key.

    The line is then read once, as an item or a key of that list.
    """
    while state.outer and state.listing and state.indent < state.listing[1]:
        if state.closes or next_line:
            return
        _pop_outer(state)


def _note_mapping(state: _State, item: re.Match[str] | None) -> None:
    """Note a key of a mapping under the listing key: a list in it is its own.

    A template or an anchor on a line of its own is no key.
    """
    assert state.listing  # nosec B101  # the caller asked
    shape, indent, dashes = state.shape, state.indent, state.dashes
    if state.passed:  # a key beside the list's dashes may be of another branch
        dashes = dashes[: bisect_left(dashes, indent)]
    elif state.listing[2] is not None:
        return
    if not (item or dashes or state.depth):
        keyed = _KEY_LINE.match(shape, indent) or _EXPLICIT_KEY.match(shape, indent)
        # Told apart only below a template line, where the list may be its own.
        flow_key = state.passed and _FLOW_KEY.match(shape, indent)
        state.mapped = state.mapped or bool(keyed or flow_key)


def _lone_hits(
    doc: _Document, state: _State, item: re.Match[str] | None, alone: str
) -> None:
    """The plain value on a line below a dash, anchor or tag alone.

    `state.awaiting` is not kept on for it: a block mark there is read from the
    marker's line, and would be read twice.
    """
    column, state.lone = state.lone, None
    if column is None:
        return
    assert state.listing  # nosec B101  # the caller asked
    code, indent, in_flow = state.code, state.indent, state.depth > 0
    # The pattern can match nothing, so `match` never returns None.
    mark = _YAML_DECORATION.match(alone).end()  # type: ignore[union-attr]
    if (
        item
        or alone == "-"
        or state.in_text
        or _BLOCK_MARK.fullmatch(alone, mark)
        or not (in_flow or indent > column)
    ):
        return
    if mark == len(alone):  # one more anchor or tag alone
        state.lone = column
    elif _is_next_line_value(code[indent:], in_flow):
        # The pattern can match nothing, so `match` never returns None.
        start = _YAML_DECORATION.match(code, indent).end()  # type: ignore[union-attr]
        value = _plain_value(code, start, in_flow)
        at, beyond = state.offset + start, None if in_flow else column
        state.hits.extend(_yaml_value(doc.text, at, value, state.listing[0], beyond))


def _listed_hits(
    doc: _Document,
    state: _State,
    item: re.Match[str] | None,
    alone: str,
    next_line: bool,
) -> None:
    """What a line below a model key without a value holds for that key."""
    assert state.listing  # nosec B101  # the caller asked
    key, key_indent, item_indent = state.listing
    code, indent, offset = state.code, state.indent, state.offset
    block: list[Hit] = []
    # The pattern can match nothing, so `match` never returns None.
    mark = _YAML_DECORATION.match(alone).end()  # type: ignore[union-attr]
    lone_dash = alone == "-"  # its value is on a later line
    column = indent if item or lone_dash else key_indent
    # In a list inside a list, the block is beyond the last dash.
    inner = len(code) - 1 if lone_dash else column
    if item and not lone_dash:
        inner = code.rfind("-", 0, item.start("item"))
    if (
        (item or lone_dash or next_line)
        and not state.in_text
        and column >= key_indent
        and (state.in_list or item_indent in (None, column))
        and (lone_dash or 0 < mark == len(alone) or _BLOCK_MARK.fullmatch(alone, mark))
    ):
        line_end = offset + len(state.raw)
        # Below a dash, an anchor or a tag alone, the block mark is on a later line.
        above = inner if lone_dash else column
        lone = lone_dash or mark == len(alone)
        end = _mark_below(doc.text, line_end, above) if lone else line_end
        # Inside a string that is open, a dash or an anchor is its text.
        state.lone = inner if lone and state.rest is None and not state.quote else None
        if end is not None:
            block += _block_value(doc, end, above, key, inner)
            # Below a dash alone, text that looks like an item is read as one.
            if lone_dash and block and _MARKERS.match(block[0].value):
                block.clear()
            state.hits.extend(block)
    if lone_dash and indent == key_indent and item_indent in (None, indent):
        state.listing = (key, key_indent, indent)
    elif item and indent >= key_indent:
        if state.in_list or item_indent in (None, indent):
            # A deeper item does not replace the list's own column.
            own = indent if item_indent is None else item_indent
            state.listing = (key, key_indent, own)
            # A block that was read is not counted at its mark too.
            if not block and not _YAML_MAPPING.match(item["item"]):
                rest = _DECORATED.sub("", item["item"])
                start = offset + item.end("item") - len(rest)
                dash = code.rfind("-", 0, item.start("item"))
                state.hits.extend(_yaml_value(doc.text, start, rest, key, dash))
    elif (
        next_line
        and (lone_dash or not block)  # a lone dash is not the block's line
        and (state.depth or indent > key_indent)
        and _is_next_line_value(code[indent:], in_flow=state.depth > 0)
    ):
        # The pattern can match nothing, so `match` never returns None.
        start = _YAML_DECORATION.match(code, indent).end()  # type: ignore[union-attr]
        value = _plain_value(code, start, in_flow=state.depth > 0)
        beyond = None if state.depth else key_indent
        found = _yaml_value(doc.text, offset + start, value, key, beyond)
        state.hits.extend(found)
    elif (not state.closes and indent <= key_indent) or (state.mapped and state.passed):
        state.listing = None
    elif not item and item_indent is None and names_model(key):
        _mapping_entry_hits(doc, state)


def _mapping_entry_hits(doc: _Document, state: _State) -> None:
    """What a line of a mapping under a model key holds, at its entries' indent."""
    code, indent = state.code, state.indent
    state.child = indent if state.child is None else state.child
    if indent == state.child and (entry := _YAML_ENTRY.fullmatch(code)):
        state.hits.extend(_entry_hits(doc.text, state.offset, entry))


def _keyed_hits(doc: _Document, state: _State, read: str) -> None:
    """The values of the keys of one line."""
    quote_mark = _QUOTE.search(read)
    quoted: list[tuple[int, int]] | None = None
    for match in _YAML_KEY.finditer(read):
        column = match.start("key")
        # Only a key after a quote can be the text of a string.
        if quoted is None and quote_mark and quote_mark.start() < column:
            quoted = [m.span() for m in _YAML_QUOTED.finditer(read)]
            opens = [start for start, _ in quoted]
        if quoted:
            inside = bisect_left(opens, column) - 1
            if inside >= 0 and column < quoted[inside][1]:
                continue
        key = match["key"].strip("\"'\ufeff")
        # The pattern can match nothing, so `match` never returns None.
        start = _BEFORE_VALUE.match(read, match.end()).end()  # type: ignore[union-attr]
        # Such a value matters only at these keys: most end here, without a call.
        if (
            read.startswith(_NO_PLAIN, start)
            and key not in ("name", "value")
            and not is_model_key(key)
        ):
            continue
        _key_hits(doc, state, match, key, start)


def _template_end(doc: _Document, at: int) -> int:
    """Where a template that opens before `at` and is still open there ends, or 0."""
    index = bisect_right(doc.ends, at)
    inside = index < len(doc.starts) and doc.starts[index] < at
    return doc.ends[index] if inside else 0


def _key_hits(
    doc: _Document,
    state: _State,
    match: re.Match[str],
    key: str,
    start: int,
) -> None:
    """The value of one key, noting what the key leaves for later lines."""
    read, offset, column = match.string, state.offset, match.start("key")
    # Siblings share a column, or in a flow their line.
    env = state.env
    if key == "value" and env and (env[1] == offset or column == env[0]):
        key, state.env = env[2], None
    if read.startswith(("|", ">"), start):
        if state.quote:  # in the text of a string, no block opens
            return
        state.block = column
        if (
            not state.in_text
            and is_model_key(key)
            and _BLOCK_MARK.fullmatch(read, start)
        ):
            state.below, state.item_below = column, 0  # the text is below
            block = _block_value(doc, offset + len(state.raw), column, key)
            state.hits.extend(block)
        return
    model_key = is_model_key(key)
    if model_key and start == len(read):
        # Only a list right below its key: one below another key is not its own.
        # A key inside a template takes the place of no list, at any column.
        held = _template_end(doc, offset + column)
        dashes = state.dashes
        inside = dashes and dashes[-1] < column
        if state.listing and not state.mapped and (held or inside):
            item_indent = dashes[0] if dashes else state.listing[2]
            listing = (*state.listing[:2], item_indent)
            state.outer.append((listing, dashes, state.passed, state.held))
        state.mapped, state.passed, state.held = False, False, held
        state.listing, state.child, state.awaiting = (key, column, None), None, True
        state.dashes, state.lone = (), None
        return
    if not model_key:
        if key == "name":
            _note_name(state, read, start, column)
        if not doc.known or read.startswith(_NO_PLAIN, start):
            return
    in_flow = state.depth > 0 or read[match.start()] in "{,"
    # What keys are read in ends on no space.
    value = _plain_value(read, start, in_flow) if in_flow else read[start:]
    beyond = _ONE_LINE if state.quote else None if in_flow else column
    if model_key:
        state.hits.extend(_yaml_value(doc.text, offset + start, value, key, beyond))
    elif value in doc.known or value[:1] == "[":
        state.hits.extend(_bare_hits(doc, offset + start, value, beyond))


def _note_name(state: _State, read: str, start: int, column: int) -> None:
    """Note `name:` with a model key as its value, for the `value:` beside it."""
    # Cut, so that a long line is not copied.
    name = _FLOW_END.split(read[start : start + 200])[0].strip("\"' ")
    named = " " not in name and names_model(name)
    state.env = (column, state.offset, name) if named else None


def _note_due(doc: _Document, state: _State, depth_after: int) -> None:
    """Note what a value on a later line is indented beyond."""
    offset, raw, shape, code = state.offset, state.raw, state.shape, state.code
    if state.value_due:
        index = bisect_right(doc.ends, offset) if shape != raw else len(doc.ends)
        inside = index < len(doc.ends) and doc.starts[index] < offset
        at_key = None if inside else _key_column(code)
        if at_key is not None:
            state.below, state.item_below = at_key, 0
        elif not inside and (bare := _NO_VALUE.fullmatch(code)):
            if bare["mark"]:  # of the last marker
                state.below, state.item_below = bare.start("mark"), 0
        elif not state.depth and not depth_after:  # after a template, or in brackets
            end = offset + len(code)
            state.below, state.item_below, _ = _due_columns(doc, offset, end)
    elif (
        shape != raw
        and ("-" in raw or "?" in raw)
        and _TEMPLATED_MARKER.fullmatch(_without_comment(shape).rstrip())
    ):
        _, state.item_below, limit = _due_columns(doc, offset, offset + len(code))
        state.below = min(state.below, limit)  # a deeper key above is no longer it


def _mark_below(text: str, end: int, column: int) -> int | None:
    """Where the line of a lone block mark ends, below a dash, anchor or tag alone.

    Only comments and more anchors and tags may stand between the two.
    """
    for line in _CONTENT_LINE.finditer(text, end):
        code = _without_comment(line[2]).rstrip()
        if not code:
            continue
        # The pattern can match nothing, so `match` never returns None.
        mark = _YAML_DECORATION.match(code).end()  # type: ignore[union-attr]
        if len(line[1]) <= column:
            return None
        if mark < len(code):
            return line.end() if _BLOCK_MARK.fullmatch(code, mark) else None
    return None


def _stated_indent(lines: list[tuple[int, str]], end: int) -> int | None:
    """The indent that the block mark on the line ending at `end` states."""
    words = _without_comment(lines[bisect_left(lines, (end, "")) - 1][1]).split()
    # After a template comment, the last word may be the comment's and no mark.
    if not (words and _BLOCK_MARK.fullmatch(words[-1])):
        return None
    digit = _STATED_INDENT.search(words[-1])
    return int(digit[0]) if digit else None


def _block_value(
    doc: _Document, end: int, column: int, key: str, inner: int = 0
) -> Iterator[Hit]:
    """The value of the block string below `end`, if it is a single line.

    Its text is beyond `column`. Text beyond `inner` too, the last dash of a list
    inside a list, ends at a line that is not, and so does a `#` line that is
    indented less than the text.
    """
    lines = _CONTENT_LINE.finditer(doc.text, end)
    first, second = next(lines, None), next(lines, None)
    if not first or len(first[1]) <= column:
        return
    limit = inner if column < inner < len(first[1]) else column
    if second and len(second[1]) > limit:
        if not second[2].startswith("#"):
            return
        stated = _stated_indent(doc.lines, end)
        text_column = len(first[1]) if stated is None else max(column, inner) + stated
        if len(second[1]) >= text_column:
            return
    value = first[2].rstrip()
    yield from _yaml_value(doc.text, first.start(2), value, key, _ONE_LINE)


def _opens_block(code: str) -> bool:
    """Whether the line ends where a block string opens."""
    if "|" not in code and ">" not in code:
        return False
    words = code.split()
    if not words or not _BLOCK_MARK.fullmatch(words.pop()):
        return False
    while words and words[-1].startswith(_DECORATION_MARKS):
        words.pop()
    return not words or words[-1].endswith((":", "?", "-"))


# A line that opens a block and leaves no doubt about its column: list markers
# and the `:` of an explicit value, then a key or not, then the block mark.
_DECORATIONS = r"(?:[&!][^\s\[\]{},]*[ \t]+)*"
_BLOCK_OPENING = re.compile(
    r"(?P<document>---(?=[ \t]))?(?P<lead>[ \t]*(?:[-?:][ \t]+)*)"
    rf"(?P<key>{_DECORATIONS}(?:(?:\"(?:[^\"\\]|\\.)*\"|'[^']*(?:''[^']*)*')[ \t]*"
    # A plain key ends at its first colon before a blank, and takes the
    # blanks before it itself.
    r"|(?![-?:](?:\s|$))[^\s\"'\[\]{}&!|>][^:]*(?::(?!\s)[^:]*)*):[ \t]+)?"
    rf"{_DECORATIONS}[|>][-+0-9]*"
)


def _text_column(code: str) -> int | None:
    """What the text of the block that this line opens is beyond; None in doubt."""
    if not (_opens_block(code) and (opening := _BLOCK_OPENING.fullmatch(code))):
        return None
    if opening["document"]:
        return 0
    lead = opening["lead"]
    if opening["key"]:
        return len(lead)  # where the key, or its anchor or tag, starts
    if before := lead.rstrip():
        return len(before) - 1  # the column of the last marker
    # A mark alone, or behind only anchors and tags: its key is on an earlier line.
    return max(len(lead) - 1, 0)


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
    # The pattern can match nothing, so `match` never returns None.
    if markers := _LIST_MARKERS.match(code)[0]:  # type: ignore[index]
        return len(markers) - 1  # the column of the last one
    indent = len(code) - len(code.lstrip())
    # The value of an earlier line. A line at indent 0 ends it in any case.
    return max(indent - 1, 0)


def _follow_line(code: str, depth: int, node: bool) -> tuple[int, int | None, bool]:
    """Walk the flows, strings and comment of a line.

    A quote or a bracket counts where a node starts; in a plain value it is text.
    Returns the flows open after the line, where it opens a string it does not
    close, and whether a node may start on the next line.
    """
    if not depth and _PLAIN_LINE.fullmatch(code):
        return 0, None, code[-1] == ":"
    # Where no node may start, those openers open nothing.
    if not (depth or node) and len(code) < _SHORT and _OPENERS_LINE.fullmatch(code):
        return 0, None, False
    return _follow_tokens(code, depth, node)


def _follow_tokens(code: str, depth: int, node: bool) -> tuple[int, int | None, bool]:
    """Track node boundaries on lines that need a token scan."""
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
        # A closing bracket and a comma are read alike wherever they are.
        if character in "]},":
            depth = depth if character == "," else max(depth - 1, 0)
            end, node = position + 1, character == "," and depth > 0
            continue
        gap, starts = code[end:position], node
        if gap:
            # After a key with no anchor or tag, as most text is, without a call.
            starts = (
                gap[-2:] == ": " and "&" not in gap and "!" not in gap
            ) or _starts_node(gap, node, not end, depth > 0, end == closed > 0)
        # A string that opens a block line may be a key, whatever came before.
        key = not end and not gap.strip()
        end, node = position + 1, False
        if character in "\"'":
            if starts or key:
                if string := _STRING_ENDS[character].match(code, end):
                    end = closed = string.end()
                elif starts:
                    return depth, position, False
        elif depth or starts:
            depth, node = depth + 1, True
    if end < len(code):
        node = _starts_node(code[end:] + " ", node, not end, depth > 0, False)
    return depth, None, node


def _starts_node(gap: str, node: bool, first: bool, in_flow: bool, keyed: bool) -> bool:
    """Whether a node may start after `gap`, the text that follows a token."""
    if not gap or gap.isspace():
        return node
    words = gap.split()
    while words and words[-1].startswith(_DECORATION_MARKS):
        words.pop()
    if not words:
        return node
    markers = ("?",) if in_flow else ("-", "---", "?")
    # A document marker is one only at the start of its line.
    marked = first and words[0] in markers
    if marked and all(word in markers for word in words) and gap.rfind("---") <= 0:
        return True
    # In a flow, a value may touch the colon only after a quoted key.
    return words[-1].endswith(":") and (gap[-1].isspace() or (keyed and gap == ":"))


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
    for hit in pair_hits(text, offset):
        rest = _DECORATED.sub("", hit.value)
        if rest == hit.value or text[hit.start - 1] in "\"'":
            yield hit
        else:
            found = _yaml_value(text, hit.end - len(rest), rest, hit.key, None)
            yield from map(nested_hit, found)


def _entry_hits(text: str, offset: int, entry: re.Match[str]) -> Iterator[Hit]:
    value = _DECORATED.sub("", entry["value"])
    key, start = entry["key"].strip("\"'"), offset + entry.end("value") - len(value)
    if value.startswith(("'", '"')):
        if quoted := re.match(STRING, value):
            yield nested_hit(quoted_hit(start, quoted[0], key))
    elif value[0] not in "[{|>&*!$" and value.casefold() not in YAML_NOT_TEXT:
        end = _value_end(text, start + len(value), entry.start("key"))
        yield nested_hit(Hit(start, end, text[start:end], key))


def _yaml_value(
    text: str, offset: int, rest: str, key: str, column: int | None
) -> Iterator[Hit]:
    """The value that starts at `offset`; `rest` is what its line holds of it."""
    if rest.startswith(("${", "{{", "*")):
        yield Hit(offset, offset + len(rest), rest, key, runtime=True)
    elif rest.startswith(("'", '"')):
        quoted = re.match(STRING, rest)
        if quoted:
            yield quoted_hit(offset, quoted[0], key)
    elif rest.startswith("["):
        if not _no_items(rest):
            yield from _flow_hits(text, offset + 1, key, "]" in rest)
    elif rest.startswith("{"):
        if names_model(key):
            yield from _pair_values(text, offset)
    elif rest:
        # A block mark, or a marker, anchor or tag alone, starts no plain value.
        if _opens_block(rest) or _NO_VALUE.fullmatch(rest):
            column = _ONE_LINE
        end = _value_end(text, offset + len(rest), column)
        if (value := text[offset:end]).casefold() not in YAML_NOT_TEXT:
            yield Hit(offset, end, value, key)


def _flow_hits(text: str, offset: int, key: str, closes: bool) -> Iterator[Hit]:
    """The scalar items of a `[...]` list, which may span lines, and of lists in it.

    An item in brackets is read past only where the list `closes` on its first line:
    in a file of lists that never close, each would read on into the next.
    """
    keyed = False  # whether the last token is a key, whose list is read on its own
    while token := _FLOW_TOKEN.search(text, offset):
        offset = token.end()
        if token.lastgroup == "punct" and token[0] != ",":
            if keyed or not closes or token[0] in "]}":
                return
            start = token.start()
            item = _NESTED_ITEM.match(text, start, start + _ITEM_LIMIT)
            if not item or not _ITEM_END.match(text, item.end()):
                return
            if token[0] == "[":
                yield from _flow_hits(text, offset, key, closes)
            offset = item.end()
        elif token.lastgroup == "string":
            yield quoted_hit(token.start("string"), token["string"], key)
        elif token.lastgroup == "bare":
            value, start = token["bare"].rstrip(), token.start("bare")
            end = _value_end(text, start + len(value), None)
            if end > start + len(value):
                value = text[start:end]
                # The pattern can match nothing, so `match` never returns None.
                offset = _REST_OF_ITEM.match(text, end).end()  # type: ignore[union-attr]
            if value.casefold() not in YAML_NOT_TEXT:
                yield Hit(start, start + len(value), value, key)
            keyed = value[-1] == ":"
            continue
        keyed = False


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
