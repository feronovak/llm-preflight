import ast
import gc
import json
import subprocess
import sys
import weakref
from pathlib import Path

import pytest
from contract_draft_helpers import (
    _HEADER,
    _MID,
    _MODEL,
    _OWN,
    ROOT,
    _app,
    _files,
    _from_base,
    _not_inferred,
    _schema,
)

from llm_preflight import contract_draft, draft_classes, draft_fixtures, draft_rules
from llm_preflight.config import load_config
from llm_preflight.contract_draft import build_report
from llm_preflight.contracts import check_contract

_HEAD = "from pydantic import BaseModel\n"


def _class(name, *lines, base="BaseModel"):
    return f"class {name}({base}):\n" + "".join(f"    {line}\n" for line in lines)


def _lines(size, line):
    """Numbered copies of `line` until they hold `size` characters."""
    found, held = [], 0
    while held < size:
        found.append(line.format(len(found)))
        held += len(found[-1]) + 5
    return found


def _many_call_sites(size):
    calls = _lines(size, "client.create(response_format=M)")
    body = "".join(f"    {call}\n" for call in calls)
    return f"{_HEAD}{_class('M', 'name: str')}def run(client):\n{body}"


def _assignment_chain(size):
    links = len(_lines(size, "a{0} = b{0}"))
    body = "".join(f"    a{i + 1} = a{i}\n" for i in range(links))
    return (
        f"{_HEAD}{_class('M', 'name: str')}def run(client):\n"
        f"    a0 = client.create(response_format=M)\n{body}"
        f"    return M.model_validate_json(a{links})\n"
    )


def _reused_model(size):
    inner = _class("Inner", *_lines(size // 2, "f{0}: str"))
    return _HEAD + inner + _class("M", *_lines(size // 2, "g{0}: Inner"))


def _doubling_models(count):
    models = [_class(f"M{i}", f"x: M{i - 1}", f"y: M{i - 1}") for i in range(1, count)]
    return _HEAD + _class("M0", "a: str") + "".join(models)


def _shared_base(size):
    base = _class("Base", *_lines(size // 3, "f{0}: str"))
    fields = _lines(size // 3, "g{0}: C{0}")
    children = "".join(_class(f"C{i}", "pass", base="Base") for i in range(len(fields)))
    return _HEAD + base + children + _class("M", *fields)


def _many_methods(size):
    methods = _lines(size // 2, "def m{0}(self): pass")
    inner = _class("Inner", "a: str", *methods)
    return _HEAD + inner + _class("M", *_lines(size // 2, "g{0}: Inner"))


def _large_enum(size):
    values = _class("Color", *_lines(size // 2, 'V{0} = "v{0}"'), base="Enum")
    model = _class("M", *_lines(size // 2, "g{0}: Color"))
    return f"from enum import Enum\n{_HEAD}{values}{model}"


def _used_by_many(size, name, *lines, base="BaseModel"):
    """Half the size is one class, half the fields of `M` that use it."""
    used = _class(name, *lines, base=base)
    uses = _class("M", *_lines(size // 2, "g{0}: " + name))
    return f"from enum import Enum, auto\n{_HEAD}{used}{uses}"


def _names(size):
    return ", ".join(_lines(size // 2, "x{0}"))


def _enum_without_literals(size):
    values = _lines(size // 2, "V{0} = auto()")
    return _used_by_many(size, "Color", *values, base="Enum")


def _large_default(size):
    return _used_by_many(size, "Inner", f"a: list = [{_names(size)}]")


def _long_quoted_annotation(size):
    return _used_by_many(size, "Inner", f'a: "dict[{_names(size)}]"')


def _long_quoted_item(size):
    return _used_by_many(size, "Inner", f'a: list["dict[{_names(size)}]"]')


_FIELD = "from pydantic import Field\n"


def _lists(item, depth=90):
    return "list[" * depth + item + "]" * depth


def _long_alias(size, char="x"):
    line = f'a: str = Field(alias="{char * (size // 2)}")'
    return _FIELD + _used_by_many(size, "Inner", line)


def _long_name(size):
    return _used_by_many(size, "Inner", f"{'x' * (size // 2)}: str")


def _long_parent_name(size):
    inner = _class("Inner", *_lines(size // 2, "f{0}: str"))
    return _HEAD + inner + _class("M", f"{'x' * (size // 2)}: Inner")


def _many_options(size):
    options = ", ".join(_lines(size // 2, "o{0}=1"))
    return _FIELD + _used_by_many(size, "Inner", f"a: str = Field({options})")


def _listed_model(size):
    return _used_by_many(size, "Inner", f"a: {_lists('str')}")


def _many_minimums(size):
    lines = _lines(size, "g{0}: list[str] = Field(min_length=1000)")
    return _HEAD + _FIELD + _class("M", *lines)


def _takes_linear_time(tmp_path, assert_linear_time, build, target=None):
    """Under 3x per doubling up to 40 KB, and under 1 s of CPU at 40 KB."""

    def app(size):
        root = tmp_path / str(size)
        root.mkdir()
        (root / "app.py").write_text(build(size))
        return root

    def run(root):
        report = build_report(root, target and target(root))
        json.dumps(report)
        contract_draft.format_report(report)

    assert_linear_time(run, app, size=40_000, times=8)
    largest = tmp_path / "40000"
    name = target(largest) if target else ""
    assert min(_untraced_seconds(largest, name) for _ in range(3)) < 1


# CI runs the tests under coverage, whose tracer slows the code several times,
# so the limit in seconds is measured in a process of its own.
_TIMED_DRAFT = """
import json, pathlib, sys, time
from llm_preflight import contract_draft

start = time.process_time()
report = contract_draft.build_report(pathlib.Path(sys.argv[1]), sys.argv[2] or None)
json.dumps(report)
contract_draft.format_report(report)
print(time.process_time() - start)
"""


def _untraced_seconds(root, target):
    done = subprocess.run(
        [sys.executable, "-c", _TIMED_DRAFT, str(root), target],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return float(done.stdout)


def test_many_call_sites_in_one_function_take_linear_time(tmp_path, assert_linear_time):
    _takes_linear_time(tmp_path, assert_linear_time, _many_call_sites)


def test_a_long_assignment_chain_takes_linear_time(tmp_path, assert_linear_time):
    _takes_linear_time(tmp_path, assert_linear_time, _assignment_chain)


@pytest.mark.parametrize(
    "build",
    [
        _reused_model,
        lambda size: _doubling_models(size // 50),
        _shared_base,
        _many_methods,
        _large_enum,
        _enum_without_literals,
        _large_default,
        _long_quoted_annotation,
        _long_quoted_item,
        _long_alias,
        _long_name,
        _long_parent_name,
        _many_options,
        _listed_model,
        _many_minimums,
    ],
    ids=[
        "reused",
        "doubling",
        "shared-base",
        "many-methods",
        "large-enum",
        "auto-enum",
        "large-default",
        "long-quoted",
        "long-quoted-item",
        "long-alias",
        "long-name",
        "long-parent-name",
        "many-options",
        "nested-lists",
        "many-minimums",
    ],
)
def test_reused_nested_models_take_linear_time(tmp_path, assert_linear_time, build):
    def last_model(root):
        source = (root / "app.py").read_text()
        return "app.py:" + source.rsplit("\nclass ", 1)[1].split("(")[0]

    _takes_linear_time(tmp_path, assert_linear_time, build, last_model)


def _sum(names):
    """A sum of the names as a balanced tree, so the file is not too deep."""
    if len(names) == 1:
        return names[0]
    half = len(names) // 2
    return f"({_sum(names[:half])} + {_sum(names[half:])})"


def _shared_value(size):
    targets = _lines(size // 4, "a{0}")
    calls = "".join(f"    M.model_validate_json({name})\n" for name in targets)
    return (
        f"{_HEAD}{_class('M', 'name: str')}def run(client):\n"
        "    client.create(response_format=M)\n"
        f"    {', '.join(targets)} = {_sum(_lines(size // 4, 'x{0}'))}\n{calls}"
    )


def test_a_value_assigned_to_many_names_takes_linear_time(tmp_path, assert_linear_time):
    _takes_linear_time(tmp_path, assert_linear_time, _shared_value)


def test_a_small_file_of_doubling_models_gives_a_bounded_draft(tmp_path):
    source = _doubling_models(17)
    (tmp_path / "app.py").write_text(source)

    report = build_report(tmp_path, "app.py:M16")

    assert len(source) < 800
    assert len(json.dumps(report)) < 5_000_000
    assert report["ok"] is True
    left_out = [i for i in report["not_inferred"] if "too long" in i["reason"]]
    lines = source.splitlines()
    assert left_out
    for note in left_out:
        line = lines[int(note["source"].rpartition(":")[2]) - 1]
        assert line.endswith(f": {note['construct']}"), note
    path = tmp_path / "draft.json"
    contract_draft.write_config(report, path, replace=False)
    assert check_contract(load_config(path))["ok"] is True


def _nested_models(count):
    models = [_class(f"M{i}", "name: str", f"child: M{i - 1}") for i in range(1, count)]
    return _HEAD + _class("M0", "name: str") + "".join(models)


@pytest.mark.parametrize("count", [33, 200])
def test_models_nested_past_the_limit_are_left_out_and_named(tmp_path, count):
    (tmp_path / "app.py").write_text(_nested_models(count))

    report = build_report(tmp_path, f"app.py:M{count - 1}")

    schema, drafted = _schema(report), 1
    while "child" in schema["properties"]:
        schema, drafted = schema["properties"]["child"], drafted + 1
    assert drafted == 32
    assert [(i["construct"], i["reason"]) for i in report["not_inferred"]] == [
        (f"M{count - 33}", "it is nested more than 32 models deep, so it is left out")
    ]


def _past_the_cap(tmp_path, *more):
    values = _class("Big", *(f"V{i} = {i}" for i in range(10_001)), base="Enum")
    model = _class(
        "M",
        'model_config = ConfigDict(extra="forbid")',
        "first: Big",
        "inner: Inner",
        "after: str",
        *more,
    )
    (tmp_path / "app.py").write_text(
        "from enum import Enum\nfrom pydantic import BaseModel, ConfigDict\n"
        + values
        + _class("Inner", "a: str")
        + model
    )
    return build_report(tmp_path, "app.py:M")


def test_a_model_with_a_field_past_the_cap_does_not_reject_extra_keys(tmp_path):
    report = _past_the_cap(tmp_path)

    assert "inner" not in _schema(report)["properties"]
    assert "additionalProperties" not in _schema(report)


def test_plain_fields_after_the_cap_are_still_drafted(tmp_path):
    report = _past_the_cap(tmp_path)

    assert _schema(report)["properties"]["after"] == {"type": "string"}
    assert "after" in _schema(report)["required"]


def _nested_functions(size):
    """90 functions, each with a call site, around a body that grows with `size`."""
    functions = "".join(
        f"{' ' * depth}def f{depth}(client):\n"
        f"{' ' * (depth + 1)}client.create(response_format=M)\n"
        for depth in range(90)
    )
    body = f"{' ' * 90}x = [{'a,' * (size // 2)}]\n"
    return _HEAD + _class("M", "name: str") + functions + body


def test_functions_nested_90_deep_take_linear_time(tmp_path, assert_linear_time):
    _takes_linear_time(tmp_path, assert_linear_time, _nested_functions)


def _saved_draft_passes(tmp_path, report):
    path = tmp_path / "draft.json"
    contract_draft.write_config(report, path, replace=False)
    return check_contract(load_config(path))["ok"]


@pytest.mark.parametrize(
    "build",
    [
        _long_alias,
        _long_name,
        _long_parent_name,
        lambda size: _long_alias(size // 2, "\u00e9"),
        _many_options,
        _listed_model,
    ],
    ids=["alias", "name", "parent-name", "non-ascii-alias", "options", "lists"],
)
def test_long_text_gives_a_bounded_draft(tmp_path, build):
    (tmp_path / "app.py").write_text(build(40_000), encoding="utf-8")

    report = build_report(tmp_path, "app.py:M")

    assert len(json.dumps(report)) < 5_000_000
    assert _saved_draft_passes(tmp_path, report) is True


def test_ninety_nested_lists_in_many_models_give_a_note(tmp_path):
    models = [_class(f"M{i}", f"child: {_lists(f'M{i - 1}')}") for i in range(1, 32)]
    (tmp_path / "app.py").write_text(_HEAD + _class("M0", "a: str") + "".join(models))

    report = build_report(tmp_path, f"app.py:M{31}")

    assert report["ok"] is True
    assert "it is inside more than 32 lists or annotations, so it is left out" in [
        i["reason"] for i in report["not_inferred"]
    ]


def test_a_field_with_a_long_path_past_the_cap_is_left_out_and_named(tmp_path):
    name = "x" * 80
    report = _past_the_cap(tmp_path, f"{name}: str")

    assert name not in _schema(report)["properties"]
    assert "additionalProperties" not in _schema(report)
    assert (name, draft_rules.DRAFT_TOO_LONG) in [
        (i["construct"], i["reason"]) for i in report["not_inferred"]
    ]


_HUGE = "Field(min_length=1000000)"
_HUGE_SCHEMA = {
    "type": "object",
    "properties": {
        "a": {"type": "array", "minItems": 1_000_000, "items": {"type": "string"}}
    },
    "required": ["a"],
}


def _listed_app(tmp_path, *lines):
    head = (
        "from typing import Annotated\n"
        "from pydantic import BaseModel, Field, field_validator\n"
    )
    (tmp_path / "app.py").write_text(head + _class("M", *lines))
    return build_report(tmp_path, "app.py:M")


@pytest.mark.parametrize(
    "annotation",
    [
        f"list[str] = {_HUGE}",
        (
            "Annotated[list[Annotated[list[str], Field(min_length=1000)]], "
            "Field(min_length=1000)]"
        ),
        f"list[Annotated[list[str], {_HUGE}]]",
        None,
    ],
    ids=["model", "nested-lists", "list-in-list", "schema-file"],
)
def test_a_huge_min_length_is_left_out_and_named(tmp_path, annotation):
    if annotation:
        report = _listed_app(tmp_path, f"a: {annotation}")
    else:
        (tmp_path / "schema.json").write_text(json.dumps(_HUGE_SCHEMA))
        report = build_report(tmp_path, "schema.json")

    assert len(json.dumps(report)) < 5_000_000
    (rule,) = [r for r in report["rules"] if "is not enforced" in r["note"]]
    assert rule["status"] == "partial"
    assert "at least 1000" in rule["note"]
    assert _saved_draft_passes(tmp_path, report) is True


def test_a_small_min_length_next_to_a_huge_one_is_kept(tmp_path):
    report = _listed_app(
        tmp_path, "a: list[str] = Field(min_length=3)", f"b: list[str] = {_HUGE}"
    )

    properties = _schema(report)["properties"]
    assert properties["a"]["minItems"] == 3
    assert "minItems" not in properties["b"]


def test_only_as_many_large_minimums_as_needed_are_left_out(tmp_path):
    fields = ["identifier", "description", "category", "explanation", "recommendation"]
    source = _HEAD + _FIELD + _class("Item", *(f"{name}: str" for name in fields))
    source += _class(
        "M",
        "rows: list[Item] = Field(min_length=1000)",
        "tags: list[str] = Field(min_length=101)",
    )
    (tmp_path / "app.py").write_text(source)

    report = build_report(tmp_path, "app.py:M")

    properties = _schema(report)["properties"]
    assert "minItems" not in properties["rows"]
    assert properties["tags"]["minItems"] == 101
    assert _saved_draft_passes(tmp_path, report) is True


def test_one_of_two_equal_large_minimums_is_kept(tmp_path):
    line = "list[str] = Field(min_length=6000)"
    report = _listed_app(tmp_path, f"a: {line}", f"b: {line}")

    properties = _schema(report)["properties"].values()
    assert sorted(p.get("minItems", 0) for p in properties) == [0, 6000]
    assert _saved_draft_passes(tmp_path, report) is True


@pytest.mark.parametrize("item", ["'Inner'", "Inner | None"])
def test_a_type_inside_too_many_lists_is_named_as_written(tmp_path, item):
    model = _class("M", f"a: {_lists(item, 33)}")
    (tmp_path / "app.py").write_text(_HEAD + _class("Inner", "a: str") + model)

    report = build_report(tmp_path, "app.py:M")

    assert [i["construct"] for i in report["not_inferred"]] == [item]


def test_a_deep_union_under_many_nested_lists_gives_a_note(tmp_path):
    models = [_class(f"M{i}", f"child: list[M{i - 1}]") for i in range(2, 32)]
    deep = _class("M1", f"child: list[M0] | {_lists('str', 150)}")
    last = _class("M0", "a: str")
    (tmp_path / "app.py").write_text(_HEAD + last + deep + "".join(models))
    (tmp_path / "wrapped.py").write_text(
        _HEAD
        + _class("M0", f"a: list[list[{_lists('str', 150)} | None]]")
        + "".join(_class(f"M{i}", f"child: list[M{i - 1}]") for i in range(1, 31))
    )

    for target in ("app.py:M31", "wrapped.py:M30"):
        assert build_report(tmp_path, target)["ok"] is True


def test_a_huge_min_length_next_to_a_field_a_validator_opens(tmp_path):
    report = _listed_app(
        tmp_path,
        "a: str",
        f"b: list[str] = {_HUGE}",
        '@field_validator("a", mode="before")',
        "def check(cls, value):",
        "    return value",
    )

    assert "minItems" not in _schema(report)["properties"]["b"]
    assert _saved_draft_passes(tmp_path, report) is True


def test_a_sample_under_the_limit_keeps_min_length(tmp_path):
    report = _listed_app(tmp_path, "a: list[str] = Field(min_length=1000)")

    assert _schema(report)["properties"]["a"]["minItems"] == 1000


def _required_only_schema(tmp_path, key, count):
    """A schema file whose items require a key that has no property."""
    items = {"type": "object", "required": [key]}
    schema = {"type": "array", "minItems": count, "items": items}
    (tmp_path / "schema.json").write_text(json.dumps(schema))
    return build_report(tmp_path, "schema.json")


def _required_only_model(tmp_path, key, count):
    """A model whose validator opens every field, so only the keys are required."""
    fields = [f"{key}{i}: str" for i in range(5)]
    validator = [
        '@field_validator("*", mode="before")',
        "def check(cls, value):",
        "    return value",
    ]
    source = "from pydantic import BaseModel, Field, field_validator\n"
    source += _class("Item", *fields, *validator)
    source += _class("M", f"rows: list[Item] = Field(min_length={count})")
    (tmp_path / "app.py").write_text(source, encoding="utf-8")
    return build_report(tmp_path, "app.py:M")


@pytest.mark.parametrize(
    "build, key, count",
    [
        (_required_only_schema, "k" * 20, 90_000),
        (_required_only_model, "explanation", 50_000),
        (_required_only_schema, "é" * 20, 2_000),
    ],
    ids=["schema-file", "opened-fields", "escaped-key"],
)
def test_required_keys_without_a_property_count_in_the_sample(
    tmp_path, build, key, count
):
    report = build(tmp_path, key, count)

    assert len(json.dumps(report)) < 1_000_000
    (rule,) = [r for r in report["rules"] if "is not enforced: a sample" in r["note"]]
    assert rule["status"] == "partial"
    assert f"at least {count} items" in rule["note"]
    assert _saved_draft_passes(tmp_path, report) is True


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "string"},
        {"type": "boolean"},
        {"type": "integer", "minimum": 10**20},
        {"type": "number", "maximum": -1.5},
        {"type": "string", "enum": ['é"\n']},
        {"type": "array", "enum": [["é", 1]]},
        {"type": "object", "enum": [{"é": [1, 2]}]},
        {"type": "array"},
        {"type": "array", "minItems": 3},
        {"type": "array", "items": {"type": "object"}, "minItems": 3},
        {"type": "array", "items": {"type": "array", "maxItems": 0}},
        {"type": "object"},
        {
            "type": "object",
            "properties": {"é": {"type": "string"}, "b": {"type": "integer"}},
            "required": ["é", "no property", "ü"],
        },
    ],
)
def test_the_sample_size_is_the_length_of_the_sample_as_json_escapes_it(schema):
    written = json.dumps(draft_fixtures.synthesize(schema), separators=(",", ":"))

    assert draft_fixtures.sample_size(schema, frozenset()) == len(written)


def test_a_reused_model_lists_its_validator_and_base_notes_at_each_use(tmp_path):
    root = _app(
        tmp_path,
        """
        from pydantic import BaseModel, field_validator
        from elsewhere import Missing

        class Item(Missing, BaseModel):
            name: str

            @field_validator("name")
            def check(cls, value):
                return value

        class M(BaseModel):
            first: Item
            second: Item
        """,
    )

    report = build_report(root, "app.py:M")

    notes = [i["construct"] for i in report["not_inferred"]]
    assert notes.count("Missing") == 2
    assert notes.count("field_validator") == 2


def test_the_parser_is_found_in_a_later_function(tmp_path):
    root = _app(
        tmp_path,
        """
        from pydantic import BaseModel

        class M(BaseModel):
            name: str

        def first(client):
            client.create(response_format=M)

        def second(client):
            reply = client.create(response_format=M)
            return M.model_validate_json(reply)
        """,
    )

    report = build_report(root)

    consumer = report["config"]["prompts"][0]["validation"]["consumer"]
    assert consumer == "raw_json"


def _counted(monkeypatch, name):
    """Records what each call of the `draft_classes` function `name` returns."""
    results = []
    original = getattr(draft_classes, name)

    def counted(*args):
        results.append(original(*args))
        return results[-1]

    monkeypatch.setattr(draft_classes, name, counted)
    return results


def test_a_long_star_chain_is_not_listed_for_every_file(tmp_path, monkeypatch):
    header = "from pydantic import BaseModel\n"
    (tmp_path / "base.py").write_text(header + "class Base(BaseModel):\n    a: int\n")
    for number in range(300):
        star = f"from m{number + 1} import *\n" if number < 299 else ""
        (tmp_path / f"m{number}.py").write_text(
            f"from base import Base\n{star}class K{number}(Base):\n    b: int\n"
        )
    bound = _counted(monkeypatch, "_binds")

    report = build_report(tmp_path, "m0.py:K0")

    assert list(_schema(report)["properties"]) == ["a", "b"]
    assert sum(len(sources) for _, sources in bound) < 10 * 300


def test_star_meanings_are_not_looked_up_when_nothing_runs_between(
    tmp_path, monkeypatch
):
    _app(tmp_path, "x = 1\n", "b.py")
    _app(tmp_path, "from b import *\n\nclass Item:\n    a: int\n", "a.py")
    python = {
        name: ast.parse((tmp_path / name).read_text()) for name in ("a.py", "b.py")
    }
    index = draft_classes.index_classes(python, tmp_path)
    looked_up = _counted(monkeypatch, "_starred")

    assert draft_classes._run_between(index, "a.py", "Item") == set()
    assert looked_up == []


def test_candidates_of_an_ambiguous_star_name_keep_their_order(tmp_path):
    item = "from pydantic import BaseModel\nclass Item(BaseModel):\n    a: int\n"
    _app(tmp_path, "from d import *\nfrom c import *\n", "a.py")
    _app(tmp_path, "from e import *\nfrom b import *\n", "c.py")
    for name in ("b.py", "d.py", "e.py"):
        _app(tmp_path, item, name)
    _app(tmp_path, item, "f.py")
    source = "from f import *\nfrom a import *\nItem.model_validate_json('')\n"

    report = build_report(_app(tmp_path, source, "m.py"))

    assert [found["file"] for found in report["candidates"]] == [
        "f.py",
        "b.py",
        "d.py",
        "e.py",
    ]


@pytest.mark.parametrize(
    ("source", "depth"),
    [("a\n", 4), ("1\n", 3), ("f(a)\n", 5), ("a + b\n", 5)],
)
def test_depth_limit_counts_names_and_constants(tmp_path, monkeypatch, source, depth):
    _app(tmp_path, source)
    monkeypatch.setattr(contract_draft, "MAX_DEPTH", depth)

    at_limit = build_report(tmp_path)
    monkeypatch.setattr(contract_draft, "MAX_DEPTH", depth - 1)
    over = build_report(tmp_path)

    assert at_limit["files"]["skipped"] == []
    assert [item["reason"] for item in over["files"]["skipped"]] == [
        "nested too deeply to read"
    ]


def test_all_spelled_in_other_letters_is_read(tmp_path):
    letters = "__\uff41\uff4c\uff4c__"
    a = _HEADER + f'{letters} = ["Other"]\n' + _MODEL.format("x")
    b = f"{_OWN}from a import *\n\n{_MID}"

    report = build_report(_files(tmp_path, {"a.py": a, "b.py": b}), "b.py:Mid")

    assert _from_base(report) == ["own"]
    assert report["not_inferred"] == []


@pytest.mark.parametrize("above", [False, True])
def test_a_chain_with_an_imported_base_is_walked_once(tmp_path, monkeypatch, above):
    header = "from pydantic import BaseModel\n"
    (tmp_path / "base.py").write_text(header + "class Base(BaseModel):\n    a: int\n")
    for number in range(100):
        star = f"from m{number + 1} import *\n" if number < 99 else ""
        own = f"class K{number}(Base):\n    b: int\n"
        body = own + star if above else star + own
        (tmp_path / f"m{number}.py").write_text("from base import Base\n" + body)
    ran = []
    run_between = draft_classes._run_between

    def counted(index, source, name):
        # A set's order decides how often `base.py` is asked: count the chain only.
        if source != "base.py":
            ran.append(source)
        return run_between(index, source, name)

    monkeypatch.setattr(draft_classes, "_run_between", counted)
    built = []
    original = contract_draft.index_classes
    monkeypatch.setattr(
        contract_draft,
        "index_classes",
        lambda *args: built.append(original(*args)) or built[-1],
    )

    report = build_report(tmp_path, "m0.py:K0")

    assert list(_schema(report)["properties"]) == ["a", "b"]
    assert len(ran) < 2 * 100
    assert len(built[0].rings) < 10  # `base.py` does not lead back to the chain


def _chain_with_an_imported_base(tmp_path, above=False):
    """A chain of 100 `import *` files, each with a class based on an imported one."""
    header = "from pydantic import BaseModel\n"
    (tmp_path / "base.py").write_text(header + "class Base(BaseModel):\n    a: int\n")
    for number in range(100):
        star = f"from m{number + 1} import *\n" if number < 99 else ""
        own = f"class K{number}(Base):\n    b: int\n"
        body = own + star if above else star + own
        (tmp_path / f"m{number}.py").write_text("from base import Base\n" + body)


def test_only_the_classes_a_draft_uses_get_a_kind(tmp_path, monkeypatch):
    _chain_with_an_imported_base(tmp_path)
    resolved = _counted(monkeypatch, "_resolve_kind")

    report = build_report(tmp_path, "m0.py:K0")

    assert list(_schema(report)["properties"]) == ["a", "b"]
    assert 0 < len(resolved) < 10


def test_several_meanings_settle_every_kind_in_reading_order(tmp_path, monkeypatch):
    header = "from pydantic import BaseModel\n"
    item = header + "class Item(BaseModel):\n    {}: int\n"
    _app(tmp_path, item.format("a"), "a.py")
    _app(tmp_path, item.format("b"), "b.py")
    first = (
        header + "class First(BaseModel):\n    x: int\nFirst.model_validate_json('')\n"
    )
    _app(tmp_path, first, "c.py")
    _app(tmp_path, "from b import *\nfrom a import *\n", "d.py")
    _app(tmp_path, "from d import *\nItem.model_validate_json('')\n")
    settled = _counted(monkeypatch, "_settle_kinds")

    report = build_report(tmp_path)

    assert [(c["name"], c["file"]) for c in report["candidates"]] == [
        ("Item", "a.py"),
        ("Item", "b.py"),
        ("First", "c.py"),
    ]
    assert len(settled) == 1


def test_a_cycle_of_bases_keeps_its_kinds(tmp_path):
    source = """
        from pydantic import BaseModel

        class A(B):
            x: int

        class B(A, BaseModel):
            y: int

        A.model_validate_json('')
    """

    report = build_report(_app(tmp_path, source))

    assert report["target"]["kind"] == "pydantic"
    assert list(_schema(report)["properties"]) == ["y", "x"]
    assert report["not_inferred"] == []


def test_the_index_is_freed_with_the_report(tmp_path, monkeypatch):
    _chain_with_an_imported_base(tmp_path)
    built = []
    original = contract_draft.index_classes

    def kept(*args):
        index = original(*args)
        built.append(weakref.ref(index))
        return index

    monkeypatch.setattr(contract_draft, "index_classes", kept)
    gc.disable()
    try:
        build_report(tmp_path, "m0.py:K0")

        assert built[0]() is None
    finally:
        gc.enable()


def test_lookups_made_before_every_kind_is_settled_are_made_again(tmp_path):
    item = "class Item(Item):\n    {}: int\n"
    call = "Item.model_validate_json('')\n"
    files = {
        "m01.py": "from m10 import Item\n",
        "m02.py": "from m03 import Item\nfrom m05 import *\n" + item.format("x2"),
        "m03.py": "from m06 import *\n" + call,
        "m04.py": "from m06 import *\nfrom m07 import *\n" + item.format("y6"),
        "m05.py": "class Item(BaseModel):\n    x5: int\nfrom m04 import *\n" + call,
        "m06.py": "from m01 import *\n",
        "m07.py": "from m10 import *\nfrom m02 import *\n",
        "m10.py": item.format("x10"),
    }
    for name, text in files.items():
        (tmp_path / name).write_text(text)

    report = build_report(tmp_path)

    assert [found["file"] for found in report["candidates"]] == ["m05.py"]
    with pytest.raises(ValueError, match=r"target model Item not found in m02\.py"):
        build_report(tmp_path, "m02.py:Item")


def _passed_on(tmp_path: Path, count: int, reader: str, last: str) -> Path:
    """`m0.py` reads `Item`; `count` further files pass the name on to `last`."""
    files = {f"m{i}.py": f"from m{i + 1} import Item\n" for i in range(1, count)}
    files["m0.py"] = f"from pydantic import BaseModel\nfrom m1 import Item\n{reader}"
    files[f"m{count}.py"] = last
    return _files(tmp_path, files)


_ITEM = "from pydantic import BaseModel\n\nclass Item(BaseModel):\n    title: str\n"
_FIELD_READER = "class Reply(BaseModel):\n    item: Item\n"


# 200 files fit in Python's stack and guard the draft; 1,200 do not.
@pytest.mark.parametrize("count", [200, 1200])
@pytest.mark.parametrize(
    "reader, target",
    [
        ("Item.model_validate_json('')\n", None),
        ("class Reply(Item):\n    pass\n", "m0.py:Reply"),
        (_FIELD_READER, "m0.py:Reply"),
    ],
    ids=["call site", "base class", "field type"],
)
def test_a_name_passed_on_through_many_files_is_drafted(
    tmp_path, count, reader, target
):
    root = _passed_on(tmp_path, count, reader, _ITEM)

    report = build_report(root, target)

    schema = _schema(report)
    if reader == _FIELD_READER:
        schema = schema["properties"]["item"]
    assert schema["properties"] == {"title": {"type": "string"}}
    assert report["not_inferred"] == []


def test_a_name_no_file_declares_is_not_inferred_through_many_files(tmp_path):
    last = "from vendor_sdk import Item\n"
    root = _passed_on(tmp_path, 1200, _FIELD_READER, last)

    report = build_report(root, "m0.py:Reply")

    assert _not_inferred(report) == ["Item"]


@pytest.mark.parametrize("count", [3, 1200])
def test_a_long_import_cycle_ends(tmp_path, count):
    last = "from m0 import Item\n"
    root = _passed_on(tmp_path, count, _FIELD_READER, last)

    report = build_report(root, "m0.py:Reply")

    assert _not_inferred(report) == ["Item"]
