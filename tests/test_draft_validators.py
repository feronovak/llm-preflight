import json
import textwrap
import time

import pytest
from contract_draft_helpers import _app, _not_inferred, _rules, _schema, _schema_app

from llm_preflight import contract_draft
from llm_preflight.contract_draft import build_report

_VALIDATORS = """
from typing import Annotated
from pydantic import AfterValidator, BaseModel, BeforeValidator, Field
from pydantic import PlainValidator, WrapValidator, field_validator, model_validator
from pydantic import root_validator, validator

def split(value):
    return value.split(",") if isinstance(value, str) else value

NAMES = ("tags",)
MODE = "before"
"""


def _validated(tmp_path, body):
    return _app(tmp_path, _VALIDATORS + textwrap.dedent(body))


def _reply_passes(root, reply, target="app.py:Reply"):
    """The report for `root`, after checking that `reply` does not conflict."""
    recorded = root / "reply.txt"
    recorded.write_text(json.dumps(reply), encoding="utf-8")
    report = build_report(root, target, responses=recorded)
    assert report["conflicts"] == []
    assert report["fixtures"][0]["origin"] == "responses"
    return report


@pytest.mark.parametrize(
    "decorator",
    [
        'field_validator("tags", mode="before")',
        'field_validator("tags", mode="wrap")',
        'field_validator("tags", mode="plain")',
        'validator("tags", pre=True)',
        'field_validator("*", mode="before")',
        'field_validator(*NAMES, mode="before")',
        'field_validator("tags", mode=MODE)',
        'field_validator("tags", **{"mode": "before"})',
        "validator(pre=True)",
    ],
)
def test_a_validator_that_runs_before_the_type_keeps_only_the_key(tmp_path, decorator):
    root = _validated(
        tmp_path,
        f"""
        class Reply(BaseModel, extra="forbid"):
            tags: list[str]

            @{decorator}
            @classmethod
            def parts(cls, *args):
                return split(args[0])
        """,
    )

    report = _reply_passes(root, {"tags": "a,b"})

    assert _schema(report) == {
        "type": "object",
        "properties": {},
        "required": ["tags"],
    }
    assert _not_inferred(report) == [decorator.split("(")[0]]
    assert "another shape" in report["not_inferred"][0]["reason"]
    rule = _rules(report)["$.tags"]
    assert rule["value"] == {"schema": None, "required": True}
    assert rule["status"] == "partial"
    assert "only the key" in rule["note"]


@pytest.mark.parametrize(
    "source",
    [
        """
        class Reply(BaseModel):
            tags: list[str]

            @model_validator(mode="before")
            @classmethod
            def shape(cls, data):
                return {"tags": split(data)}
        """,
        """
        class Reply(BaseModel):
            tags: list[str]

            @model_validator(mode="wrap")
            @classmethod
            def shape(cls, data, handler):
                return handler({"tags": split(data)})
        """,
        """
        class Reply(BaseModel):
            tags: list[str]

            @root_validator(pre=True)
            def shape(cls, data):
                return data
        """,
        """
        class Base(BaseModel):
            @model_validator(mode="before")
            @classmethod
            def shape(cls, data):
                return data

        class Reply(Base):
            tags: list[str]
        """,
    ],
    ids=["before", "wrap", "root-pre", "inherited"],
)
def test_a_model_validator_that_runs_first_drafts_no_rule(tmp_path, source):
    report = build_report(_validated(tmp_path, source), "app.py:Reply")

    assert report["config"] is None
    assert report["rules"] == []
    assert len(report["not_inferred"]) == 1
    assert contract_draft.exit_code(report) == 1


def test_a_nested_model_with_such_a_validator_keeps_only_its_key(tmp_path):
    root = _validated(
        tmp_path,
        """
        class Inner(BaseModel):
            x: list[str]

            @model_validator(mode="before")
            @classmethod
            def shape(cls, data):
                return {"x": split(data)}

        class Reply(BaseModel, extra="forbid"):
            inner: Inner
            many: list[Inner]
        """,
    )

    report = _reply_passes(root, {"inner": "a,b", "many": ["c"]})

    assert _schema(report) == {
        "type": "object",
        "properties": {"many": {"type": "array"}},
        "required": ["inner", "many"],
    }
    assert set(_rules(report)) == {"$", "$.inner", "$.many", "validation.consumer"}
    assert _rules(report)["$"]["status"] == "partial"
    assert set(_not_inferred(report)) == {"model_validator"}


@pytest.mark.parametrize("name", ["BeforeValidator", "WrapValidator", "PlainValidator"])
def test_an_annotated_validator_that_runs_first_drops_the_type(tmp_path, name):
    root = _validated(
        tmp_path,
        f"""
        class Reply(BaseModel):
            tags: Annotated[list[str], {name}(split)]
            rows: list[Annotated[list[str], {name}(split)]]
        """,
    )

    report = _reply_passes(root, {"tags": "a,b", "rows": ["c,d"]})

    assert _schema(report) == {
        "type": "object",
        "properties": {"rows": {"type": "array"}},
        "required": ["tags", "rows"],
    }
    assert _not_inferred(report) == [f"{name}(split)", f"{name}(split)"]


@pytest.mark.parametrize(
    "source",
    [
        'tags: list[str]\n@field_validator("tags", mode="after")',
        'tags: list[str]\n@field_validator("tags")',
        'tags: list[str]\n@validator("tags", pre=False)',
        'tags: list[str]\n@validator("tags", always=True)',
        'tags: list[str]\n@model_validator(mode="after")',
        "tags: list[str]\n@root_validator(pre=False)",
        "tags: Annotated[list[str], AfterValidator(split)]\n@staticmethod",
    ],
)
def test_an_after_validator_keeps_the_type_rule(tmp_path, source):
    body = textwrap.indent(
        f"{source}\ndef check(cls, value):\n    return value", "    "
    )
    root = _validated(tmp_path, f"\nclass Reply(BaseModel):\n{body}\n")

    report = build_report(root, "app.py:Reply")

    assert _schema(report)["properties"]["tags"] == {
        "type": "array",
        "items": {"type": "string"},
    }
    assert len(report["not_inferred"]) == 1


def test_a_plain_mixins_validator_counts(tmp_path):
    root = _validated(
        tmp_path,
        """
        class Splits:
            @field_validator("tags", mode="before", check_fields=False)
            @classmethod
            def parts(cls, value):
                return split(value)

        class Reply(Splits, BaseModel):
            tags: list[str]
        """,
    )

    report = _reply_passes(root, {"tags": "a,b"})

    assert _schema(report)["properties"] == {}
    assert _not_inferred(report) == ["field_validator"]


def test_a_covered_field_with_a_default_is_not_required(tmp_path):
    root = _validated(
        tmp_path,
        """
        class Reply(BaseModel, extra="forbid"):
            name: str
            tags: list[str] = Field([], alias="T")

            @field_validator("tags", mode="before")
            @classmethod
            def parts(cls, value):
                return split(value)
        """,
    )

    report = build_report(root, "app.py:Reply")

    assert _schema(report) == {
        "type": "object",
        "properties": {"name": {"type": "string"}},
        "required": ["name"],
    }
    assert "$.T" not in _rules(report)
    assert _not_inferred(report) == ["field_validator"]


def test_a_renamed_field_is_read(tmp_path):
    root = _app(
        tmp_path,
        """
        from dataclasses import dataclass, field as f
        from typing import Annotated
        from pydantic import BaseModel, Field as F

        @dataclass
        class Inner:
            tags: list = f(default_factory=list)

        class Reply(BaseModel):
            b: str = F(alias="B")
            c: int = F(ge=1, le=5)
            d: Annotated[int, F(alias="D")]
            e: int = F(3)
            inner: Inner
        """,
    )

    report = build_report(root, "app.py:Reply")

    schema = _schema(report)
    assert list(schema["properties"]) == ["B", "c", "D", "e", "inner"]
    assert schema["properties"]["c"] == {"type": "integer", "minimum": 1, "maximum": 5}
    assert schema["required"] == ["B", "c", "D", "inner"]
    assert "required" not in schema["properties"]["inner"]
    assert report["not_inferred"] == []


def test_a_renamed_validator_is_read(tmp_path):
    root = _app(
        tmp_path,
        """
        from typing import Annotated
        from pydantic import BaseModel, BeforeValidator as BV, field_validator as fv

        class Reply(BaseModel):
            tags: list[str]
            other: Annotated[list[str], BV(str.split)]

            @fv("tags", mode="before")
            @classmethod
            def parts(cls, value):
                return value.split(",")
        """,
    )

    report = _reply_passes(root, {"tags": "a,b", "other": "c d"})

    assert _schema(report)["properties"] == {}
    assert _schema(report)["required"] == ["tags", "other"]
    assert _not_inferred(report) == ["field_validator", "BeforeValidator(str.split)"]


def test_a_name_imported_as_two_things_is_not_renamed(tmp_path):
    root = _app(
        tmp_path,
        """
        from pydantic import BaseModel

        def one():
            from pydantic import Field as F

        def two():
            from helpers import other as F

        class Reply(BaseModel):
            b: str = F(alias="B")
            n: int
        """,
    )

    _leaves_out(root, "F(alias='B')")


def test_a_required_only_draft_ignores_unrelated_json_files(tmp_path):
    root = _validated(
        tmp_path,
        """
        class Reply(BaseModel):
            tags: list[str]

            @field_validator("tags", mode="before")
            @classmethod
            def parts(cls, value):
                return split(value)
        """,
    )
    (root / "fixtures").mkdir()
    (root / "fixtures" / "other.json").write_text('{"unrelated": 1}', encoding="utf-8")
    (root / "fixtures" / "reply.json").write_text('{"tags": "a"}', encoding="utf-8")

    report = build_report(root, "app.py:Reply")

    assert report["conflicts"] == []
    passes = [f for f in report["fixtures"] if f["expect"] == "pass"]
    assert [f["source"] for f in passes] == ["fixtures/reply.json:1"]


@pytest.mark.parametrize(
    "annotation",
    [
        "Optional[str]",
        "str | None",
        "Union[str, None]",
        "Any",
        "object",
        "Annotated[Optional[str], Field()]",
        '"Optional[str]"',
        "Alias",
    ],
)
def test_a_covered_field_pydantic_1_does_not_require_is_not_required(
    tmp_path, annotation
):
    root = _validated(
        tmp_path,
        f"""
        from typing import Any, Optional, Union

        Alias = Optional[str]

        class Reply(BaseModel):
            name: str
            tags: {annotation}

            @validator("tags", pre=True)
            def parts(cls, value):
                return value
        """,
    )

    report = _reply_passes(root, {"name": "x"})

    assert _schema(report)["required"] == ["name"]
    assert "$.tags" not in _rules(report)


@pytest.mark.parametrize(
    "annotation",
    [
        "int",
        "typing.List[str]",
        "dict",
        'Literal["a"]',
        "Inner",
        '"list[str]"',
        "Annotated[str, Field()]",
    ],
)
def test_a_covered_field_that_is_always_required_keeps_its_key(tmp_path, annotation):
    root = _validated(
        tmp_path,
        f"""
        import typing
        from typing import Literal

        class Inner(BaseModel):
            x: str

        class Reply(BaseModel):
            tags: {annotation}

            @validator("tags", pre=True)
            def parts(cls, value):
                return value
        """,
    )

    report = build_report(root, "app.py:Reply")

    assert _schema(report)["required"] == ["tags"]


@pytest.mark.parametrize(
    "assignment",
    [
        '_split = field_validator("tags", mode="before")(split)',
        '_split = validator("tags", pre=True, allow_reuse=True)(split)',
        'split_tags = field_validator("tags", mode="wrap")(classmethod(split))',
    ],
)
def test_a_reused_validator_counts(tmp_path, assignment):
    root = _validated(
        tmp_path,
        f"""
        class Reply(BaseModel):
            tags: list[str]
            {assignment}
        """,
    )

    report = _reply_passes(root, {"tags": "a,b"})

    assert _schema(report) == {
        "type": "object",
        "properties": {},
        "required": ["tags"],
    }
    assert _not_inferred(report) == [assignment.split(" = ")[1].split("(")[0]]


def test_a_reused_model_validator_drafts_no_rule(tmp_path):
    root = _validated(
        tmp_path,
        """
        class Reply(BaseModel):
            tags: list[str]
            _shape = model_validator(mode="before")(split)
        """,
    )

    report = build_report(root, "app.py:Reply")

    assert report["config"] is None
    assert _not_inferred(report) == ["model_validator"]


def test_a_reused_after_validator_is_listed_and_keeps_the_type_rule(tmp_path):
    root = _validated(
        tmp_path,
        """
        class Reply(BaseModel):
            tags: list[str]
            _check = field_validator("tags")(split)
        """,
    )

    report = build_report(root, "app.py:Reply")

    assert _schema(report)["properties"]["tags"]["items"] == {"type": "string"}
    assert _not_inferred(report) == ["field_validator"]


def test_a_renamed_name_in_a_quoted_annotation_is_read(tmp_path):
    root = _app(
        tmp_path,
        """
        from typing import Annotated
        from pydantic import BaseModel, BeforeValidator as BV, Field as F

        class Reply(BaseModel):
            tags: "Annotated[list[str], BV(str.split)]"
            many: list["Annotated[int, F(ge=1)]"]
        """,
    )

    report = _reply_passes(root, {"tags": "a b", "many": [1]})

    assert _schema(report)["properties"] == {
        "many": {"type": "array", "items": {"type": "integer", "minimum": 1}}
    }
    assert _not_inferred(report) == ["BeforeValidator(str.split)"]


def test_oversized_bound_is_not_written(tmp_path):
    bound = "1" + "0" * 400
    text = (
        '{"type": "object", "properties": {"n": {"type": "integer", "minimum": '
        + bound
        + "}}}"
    )
    report = build_report(_schema_app(tmp_path, text), "schema.json")

    assert _schema(report)["properties"]["n"] == {"type": "integer"}
    assert any(
        "must be a finite number" in item["reason"] for item in report["not_inferred"]
    )


def test_a_quoted_annotation_gives_its_alias_default_and_source(tmp_path):
    root = _app(
        tmp_path,
        """
        from typing import Annotated
        from pydantic import BaseModel, Field as F

        class Reply(BaseModel):
            d: "Annotated[int, F(alias='D')]"
            e: "Annotated[int, F(default=3)]"
            g: "Annotated[list[str], str.strip]"
        """,
    )

    report = _reply_passes(root, {"D": 1, "g": []})

    assert list(_schema(report)["properties"]) == ["D", "e", "g"]
    assert _schema(report)["required"] == ["D", "g"]
    assert report["not_inferred"][0]["source"] == "app.py:8"


def test_a_quoted_not_required_key_is_not_required(tmp_path):
    root = _app(
        tmp_path,
        """
        from typing import NotRequired, TypedDict

        class Reply(TypedDict):
            a: str
            b: "NotRequired[str]"
        """,
    )

    report = _reply_passes(root, {"a": "x"})

    assert _schema(report)["required"] == ["a"]


@pytest.mark.parametrize(
    "block",
    [
        "if V2:\n    {0}\nelse:\n    pass",
        "if V2:\n    pass\nelse:\n    {0}",
        "try:\n    {0}\nexcept ImportError:\n    pass",
        "try:\n    pass\nexcept ImportError:\n    {0}",
        "try:\n    pass\nexcept ImportError:\n    pass\nelse:\n    {0}",
        "try:\n    pass\nfinally:\n    {0}",
        "if V2:\n    if V2:\n        {0}",
    ],
    ids=["if", "else", "try", "except", "try-else", "finally", "nested"],
)
def test_a_validator_inside_a_block_of_the_class_body_counts(tmp_path, block):
    reused = '_split = field_validator("tags", mode="before")(split)'
    body = textwrap.indent("tags: list[str]\n" + block.format(reused), "    ")
    root = _validated(tmp_path, f"\nclass Reply(BaseModel):\n{body}\n")

    report = _reply_passes(root, {"tags": "a,b"})

    assert _schema(report)["properties"] == {}
    assert _not_inferred(report) == ["field_validator"]


def test_a_decorated_validator_inside_a_block_counts(tmp_path):
    root = _validated(
        tmp_path,
        """
        class Reply(BaseModel):
            tags: list[str]
            if V2:
                @field_validator("tags", mode="before")
                @classmethod
                def parts(cls, value):
                    return split(value)
        """,
    )

    report = _reply_passes(root, {"tags": "a,b"})

    assert _schema(report)["properties"] == {}


def _takes_any_shape(root, listed=None):
    """Check that only the key of `tags` is kept, and a reply as text passes."""
    report = _reply_passes(root, {"tags": "a,b"})
    assert _schema(report)["properties"] == {}
    assert _schema(report)["required"] == ["tags"]
    if listed:
        assert _not_inferred(report) == listed


def _keeps_the_type(root):
    report = build_report(root, "app.py:Reply")
    assert _schema(report)["properties"]["tags"]["items"] == {"type": "string"}


def _leaves_out(root, construct):
    """`b` is left out and listed; `n` beside it is drafted."""
    report = _reply_passes(root, {"B": 1, "n": 1})
    assert list(_schema(report)["properties"]) == ["n"]
    assert _not_inferred(report) == [construct]


def _reply_class(header, body):
    return f"{header}\nclass Reply(BaseModel):\n{textwrap.indent(body, '    ')}\n"


_HELD = """
from pydantic import BaseModel, BeforeValidator, Field, field_validator

Split = BeforeValidator(split)
on = field_validator("tags", mode="before")
F = Field

def splits(*names):
    return field_validator(*names, mode="before")(split)

def splitter():
    return BeforeValidator(split)

def deco(*names):
    def wrap(function):
        return field_validator(*names, mode="before")(function)

    return wrap
"""

_PARTS = "\n@classmethod\ndef parts(cls, value):\n    return split(value)"


@pytest.mark.parametrize(
    "header, annotation",
    [
        ("Split = BeforeValidator(split)", "Annotated[list[str], Split]"),
        ("from lib import Split", "Annotated[list[str], Split]"),
        ("import lib", "Annotated[list[str], lib.Split]"),
        ("from lib import *", "Annotated[list[str], Split]"),
        ("A = BeforeValidator(split)\nSplit = A", "Annotated[list[str], Split]"),
        ("from lib import Split", '"Annotated[list[str], Split]"'),
        (
            "Split = AfterValidator(split)\nSplit = BeforeValidator(split)",
            "Annotated[list[str], Split]",
        ),
    ],
    ids=["same-file", "other-file", "dotted", "star", "alias", "quoted", "two"],
)
def test_a_validator_held_in_a_variable_drops_the_type(tmp_path, header, annotation):
    _app(tmp_path, _HELD, "lib.py")

    _takes_any_shape(_validated(tmp_path, _reply_class(header, f"tags: {annotation}")))


def test_a_held_validator_inside_a_list_drops_the_item_type(tmp_path):
    root = _validated(
        tmp_path,
        """
        Split = BeforeValidator(split)

        class Reply(BaseModel):
            rows: list[Annotated[list[str], Split]]
        """,
    )

    report = _reply_passes(root, {"rows": ["a,b"]})

    assert _schema(report)["properties"] == {"rows": {"type": "array"}}


@pytest.mark.parametrize(
    "header, body",
    [
        ('on = field_validator("tags", mode="before")', "@on"),
        ("from lib import on", "@on"),
        ("import lib", "@lib.on"),
        ("", 'on = field_validator("tags", mode="before")\n@on'),
        ("on = field_validator", '@on("tags", mode="before")'),
    ],
    ids=["same-file", "other-file", "dotted", "class-body", "renamed"],
)
def test_a_validator_decorator_held_in_a_variable_counts(tmp_path, header, body):
    _app(tmp_path, _HELD, "lib.py")

    _takes_any_shape(
        _validated(tmp_path, _reply_class(header, f"tags: list[str]\n{body}{_PARTS}"))
    )


@pytest.mark.parametrize(
    "source",
    [
        """
        on = field_validator("tags", mode="before")

        class Reply(BaseModel):
            tags: list[str]
            _split = on(split)
        """,
        """
        from lib import on

        class Base(BaseModel):
            tags: list[str]

            @on
            @classmethod
            def parts(cls, value):
                return split(value)

        class Reply(Base):
            pass
        """,
    ],
    ids=["applied", "inherited"],
)
def test_a_held_validator_applied_or_inherited_counts(tmp_path, source):
    _app(tmp_path, _HELD, "lib.py")

    _takes_any_shape(_validated(tmp_path, source))


def test_a_held_model_validator_drafts_no_rule(tmp_path):
    root = _validated(
        tmp_path,
        """
        on = model_validator(mode="before")

        class Reply(BaseModel):
            tags: list[str]

            @on
            @classmethod
            def shape(cls, data):
                return {"tags": split(data["tags"])}
        """,
    )

    report = build_report(root, "app.py:Reply")

    assert report["config"] is None
    assert contract_draft.exit_code(report) == 1


@pytest.mark.parametrize(
    "header, call",
    [
        ("from lib import splits", 'splits("tags")'),
        ("from lib import *", 'splits("tags")'),
        ("import lib", 'lib.splits("tags")'),
        ("from lib import splits\ndef two(n):\n    return splits(n)", 'two("tags")'),
        ('make = lambda n: field_validator(n, mode="before")(split)', 'make("tags")'),
    ],
    ids=["function", "star", "module", "helper-of-helper", "lambda"],
)
def test_a_validator_made_by_a_helper_counts(tmp_path, header, call):
    _app(tmp_path, _HELD, "lib.py")
    body = f"tags: list[str]\n_t = {call}"

    _takes_any_shape(_validated(tmp_path, _reply_class(header, body)))


def test_a_validator_wrapper_made_by_a_helper_counts(tmp_path):
    _app(tmp_path, _HELD, "lib.py")
    body = f'tags: list[str]\n@deco("tags"){_PARTS}'

    _takes_any_shape(_validated(tmp_path, _reply_class("from lib import deco", body)))


def test_a_validator_a_helper_makes_in_annotated_drops_the_type(tmp_path):
    _app(tmp_path, _HELD, "lib.py")
    body = "tags: Annotated[list[str], splitter()]"
    root = _validated(tmp_path, _reply_class("from lib import splitter", body))

    _takes_any_shape(root, listed=["splitter()"])


@pytest.mark.parametrize(
    "header, name",
    [
        ("F = Field", "F"),
        ("F = pydantic.Field", "F"),
        ("from lib import F", "F"),
        ("import lib", "lib.F"),
        ("from lib import *", "F"),
    ],
    ids=["assigned", "dotted", "other-file", "module", "star"],
)
def test_a_field_held_or_renamed_outside_the_import_is_left_out(tmp_path, header, name):
    _app(tmp_path, _HELD, "lib.py")
    body = f'n: int\nb: int = {name}(alias="B")'
    root = _validated(tmp_path, _reply_class(f"import pydantic\n{header}", body))

    _leaves_out(root, f"{name}(alias='B')")


_MARKER = """
class Marker:
    @classmethod
    def __get_pydantic_core_schema__(cls, source, handler): ...
"""

_CONF = """
class Conf(BaseModel):
    tags: list[str] = []

    @field_validator("tags", mode="before")
    def f(cls, value):
        return value
"""


@pytest.mark.parametrize(
    "header, metadata",
    [
        ("from pydantic import SkipValidation", "SkipValidation"),
        ("from elsewhere import Split", "Split"),
        ("import elsewhere", "elsewhere.Split"),
        (_MARKER, "Marker"),
        (_MARKER, "Marker()"),
    ],
    ids=["skip-validation", "unread", "unread-module", "marker", "marker-instance"],
)
def test_metadata_that_leads_out_of_the_files_read_drops_the_type(
    tmp_path, header, metadata
):
    body = f"tags: Annotated[list[str], {metadata}]"

    _takes_any_shape(
        _validated(tmp_path, _reply_class(header, body)), listed=[metadata]
    )


@pytest.mark.parametrize(
    "header, metadata",
    [
        ("Check = AfterValidator(same)", "Check"),
        ("Limit = StringConstraints(min_length=1)", "Limit"),
        ("", "same"),
        ("", "str.strip"),
        ("", "len"),
        ("DOC = 'words'", "DOC"),
        ("", "StringConstraints(min_length=1)"),
    ],
    ids=["after", "held", "function", "builtin-method", "builtin", "text", "call"],
)
def test_metadata_that_is_not_an_open_validator_keeps_the_type(
    tmp_path, header, metadata
):
    header = f"def same(value):\n    return value\n{header}"
    body = f"tags: Annotated[list[str], {metadata}]"

    _keeps_the_type(_validated(tmp_path, _reply_class(header, body)))


@pytest.mark.parametrize(
    "header, body",
    [
        ("import functools", "@functools.cached_property\ndef n(self):\n    return 1"),
        ("import logging", "_log = logging.getLogger('x')"),
        (
            "def wants(*n):\n    return field_validator(*n)(split)",
            "_t = wants('tags')",
        ),
        ("def loop(n):\n    return loop(n)", "_t = loop('tags')"),
        (_CONF, "_c = Conf()"),
    ],
    ids=["property", "logger", "after-helper", "recursive", "own-model"],
)
def test_a_helper_or_decorator_that_opens_nothing_keeps_the_type(
    tmp_path, header, body
):
    body = f"tags: list[str]\n{body}"

    _keeps_the_type(_validated(tmp_path, _reply_class(header, body)))


def test_a_star_import_cycle_with_a_renamed_field_is_read_quickly(tmp_path):
    package = tmp_path / "pkg"
    package.mkdir()
    names = [f"m{number}" for number in range(300)]
    stars = "".join(f"from .{name} import *\n" for name in names)
    (package / "__init__.py").write_text(stars)
    (package / "compat.py").write_text("from pydantic import Field\nF = Field\n")
    for name in names:
        fields = "".join(f"    x{i}: int = F(alias='X{i}')\n" for i in range(5))
        (package / f"{name}.py").write_text(
            "from . import *\nfrom .compat import *\nfrom pydantic import BaseModel\n"
            "def other():\n    F = 3\n"
            f"class {name.upper()}(BaseModel):\n{fields}"
            "    @classmethod\n    def make(cls):\n        return cls\n"
        )
    started = time.monotonic()

    report = build_report(package, target="m0.py:M0")

    assert time.monotonic() - started < 5
    assert _not_inferred(report) == [f"F(alias='X{i}')" for i in range(5)]


_CLASS_HELD = """
from pydantic import BeforeValidator

class Unit:
    KG = "kg"
    split = BeforeValidator(split)
"""


@pytest.mark.parametrize(
    "header, name",
    [("", "Unit"), ("from held import Unit", "Unit"), ("import held", "held.Unit")],
    ids=["same-file", "imported", "module"],
)
def test_metadata_on_a_class_in_the_files_read_is_followed(tmp_path, header, name):
    _app(tmp_path, _CLASS_HELD, "held.py")
    header = header or _CLASS_HELD
    kept = _reply_class(header, f"tags: Annotated[list[str], {name}.KG]")
    dropped = _reply_class(header, f"tags: Annotated[list[str], {name}.split]")

    _keeps_the_type(_validated(tmp_path, kept))
    _takes_any_shape(_validated(tmp_path, dropped))


def _many(binding, use, count=2000):
    """A model that uses a name `count` times, after binding it `count` ways."""
    bound = "".join(binding.format(number) for number in range(count))
    uses = "".join(use.format(number) for number in range(count))
    body = textwrap.indent(f"tags: list[str]\n{uses}", "    ")
    return f"{bound}class Reply(BaseModel):\n{body}"


_MADE_BY_HELPER = """def on(*names):
    return field_validator("tags", "t{0}", mode="before")
"""


@pytest.mark.parametrize(
    "binding, use, first_keys",
    [
        ("F = other{0}\n", "a{0}: int = compat.F(alias='b{0}')\n", ["tags"]),
        (
            'on = field_validator("tags", "t{0}", mode="before")\n',
            "@on\ndef f{0}(cls, v):\n    return v\n",
            [],
        ),
        (_MADE_BY_HELPER, '@on("x{0}")\ndef f{0}(cls, v):\n    return v\n', []),
        ("F = Field\nF = other{0}\n", "a{0}: int = F(alias='b{0}')\n", ["tags"]),
        ("S = BeforeValidator(split, {0})\n", "a{0}: Annotated[int, S]\n", ["tags"]),
    ],
    ids=["module", "decorator", "helper", "field", "annotated"],
)
def test_a_name_bound_many_ways_is_read_quickly(tmp_path, binding, use, first_keys):
    source = _many(binding, use)
    if "compat." in use:  # the bindings are another module's
        bound, reply = source.split("class Reply", 1)
        _app(tmp_path, f"from pydantic import Field\nF = Field\n{bound}", "compat.py")
        source = f"import compat\nclass Reply{reply}"
    root = _validated(tmp_path, source)
    started = time.monotonic()

    report = build_report(root, "app.py:Reply")

    assert time.monotonic() - started < 5
    assert list(_schema(report)["properties"])[:2] == first_keys


_MADE_PAIR = """
def make():
    return field_validator("tags", mode="before"), None

on, other = make()
"""


@pytest.mark.parametrize(
    "header",
    [
        'on, other = field_validator("tags", mode="before"), None',
        '[other, on] = [None, field_validator("tags", mode="before")]',
        '(other, (on, last)) = None, (field_validator("tags", mode="before"), 1)',
        'on, *rest = field_validator("tags", mode="before"), None, None',
        'PAIR = field_validator("tags", mode="before"), None\non, other = PAIR',
        _MADE_PAIR,
    ],
    ids=["tuple", "list", "nested", "starred", "from-variable", "from-helper"],
)
def test_an_unpacked_validator_decorator_counts(tmp_path, header):
    body = f"tags: list[str]\n@on{_PARTS}"

    _takes_any_shape(_validated(tmp_path, _reply_class(header, body)))


@pytest.mark.parametrize(
    "header, body",
    [
        (
            "Split, other = BeforeValidator(split), None",
            "tags: Annotated[list[str], Split]",
        ),
        (
            "",
            'tags: list[str]\n_a, _b = field_validator("tags", mode="before")(split), 1',
        ),
    ],
    ids=["annotated", "class-body"],
)
def test_an_unpacked_validator_drops_the_type(tmp_path, header, body):
    _takes_any_shape(_validated(tmp_path, _reply_class(header, body)))


def test_an_unpacked_name_does_not_change_which_class_is_meant(tmp_path):
    _app(
        tmp_path,
        "from pydantic import BaseModel\nclass Item(BaseModel):\n    a: int\n",
        "models.py",
    )
    root = _app(
        tmp_path,
        """
        from pydantic import BaseModel
        from models import *

        Item, other = make()

        class Reply(BaseModel):
            item: Item
        """,
    )

    report = build_report(root, "app.py:Reply")

    assert list(_schema(report)["properties"]["item"]["properties"]) == ["a"]


_PAIRS = """
PAIR = (BeforeValidator(split), None)
TWO = [AfterValidator(split), BeforeValidator(split)]
BY_KEY = {"split": BeforeValidator(split)}

def pair():
    return BeforeValidator(split), None

class Held:
    PAIR = PAIR
"""


@pytest.mark.parametrize(
    "header, metadata",
    [
        ("", "PAIR[0]"),
        ("", "TWO[1]"),
        ("", "TWO[-1]"),
        ("", "BY_KEY['split']"),
        ("", "Held.PAIR[0]"),
        ("", "pair()[0]"),
        ("INDEX = 0", "PAIR[INDEX]"),
        ("Split = PAIR[0]", "Split"),
        ("Split, other = pair()", "Split"),
        ("other, Split = TWO", "Split"),
        ("*rest, Split = TWO", "Split"),
        ("NEST = (1, PAIR)\nnumber, (Split, other) = NEST", "Split"),
        ("DEEP = ((((((BeforeValidator(split),),),),),),)", "DEEP[0][0][0][0][0][0]"),
        ("ONLY = (AfterValidator(split), BeforeValidator(split))", "ONLY[0]"),
        ("Check, other = TWO", "Check"),
    ],
)
def test_a_validator_taken_by_position_drops_the_type(tmp_path, header, metadata):
    body = f"tags: Annotated[list[str], {metadata}]"

    _takes_any_shape(_validated(tmp_path, _reply_class(_PAIRS + header, body)))


@pytest.mark.parametrize(
    "header, metadata",
    [
        ("ONLY = (AfterValidator(split), 'x')", "ONLY[0]"),
        ("ONLY = [AfterValidator(split), 'x']\nCheck, other = ONLY", "Check"),
        ("x, y = x\nx = x[0]", "x[0]"),
    ],
    ids=["index", "unpacked", "self-referencing"],
)
def test_another_position_keeps_the_type(tmp_path, header, metadata):
    body = f"tags: Annotated[list[str], {metadata}]"

    _keeps_the_type(_validated(tmp_path, _reply_class(_PAIRS + header, body)))


def test_a_validator_bound_before_many_others_counts(tmp_path):
    others = "".join(f"on = make({number})\n" for number in range(30))
    header = f'on = field_validator("tags", mode="before")\n{others}'
    body = f"tags: list[str]\n@on{_PARTS}"

    _takes_any_shape(_validated(tmp_path, _reply_class(header, body)))


@pytest.mark.parametrize(
    "value",
    [
        "BeforeValidator(split) if V2 else AfterValidator(split)",
        "AfterValidator(split) if V2 else BeforeValidator(split)",
        "None or BeforeValidator(split)",
    ],
    ids=["if", "else", "or"],
)
def test_a_conditional_validator_drops_the_type(tmp_path, value):
    body = "tags: Annotated[list[str], S]"

    _takes_any_shape(_validated(tmp_path, _reply_class(f"S = {value}", body)))


@pytest.mark.parametrize(
    "value",
    [
        'field_validator("tags", mode="before") if V2 else None',
        'None or field_validator("tags", mode="before")',
    ],
    ids=["if", "or"],
)
def test_a_conditional_validator_decorator_counts(tmp_path, value):
    body = f"tags: list[str]\n@on{_PARTS}"

    _takes_any_shape(_validated(tmp_path, _reply_class(f"on = {value}", body)))


def test_an_assignment_to_an_attribute_binds_no_other_name(tmp_path):
    header = "split.other, flag = BeforeValidator(split), None"
    body = "tags: Annotated[list[str], split]"

    _keeps_the_type(_validated(tmp_path, _reply_class(header, body)))


@pytest.mark.parametrize(
    "header",
    [
        "from pydantic import field_validator as fv\ndef other():\n    fv = 3",
        "from pydantic import field_validator as fv\ndef other():\n    fv = make()",
        (
            "try:\n    from pydantic import field_validator as fv\n"
            "except ImportError:\n    def fv(*names, **options): ..."
        ),
        "fv = field_validator\ndef other():\n    fv = None",
        "fv = field_validator if V2 else validator",
    ],
    ids=["local", "local-call", "fallback-def", "assigned", "either"],
)
def test_another_binding_does_not_hide_a_renamed_validator(tmp_path, header):
    body = f'tags: list[str]\n@fv("tags", mode="before"){_PARTS}'

    _takes_any_shape(_validated(tmp_path, _reply_class(header, body)))


@pytest.mark.parametrize(
    "header",
    [
        "from pydantic import BeforeValidator as BV\ndef other():\n    BV = make()",
        (
            "try:\n    from pydantic import BeforeValidator as BV\n"
            "except ImportError:\n    BV = None"
        ),
        "BV = BeforeValidator if V2 else WrapValidator",
        "BV = BeforeValidator if V2 else AfterValidator",
        "BV = AfterValidator or PlainValidator",
        (
            "if V2:\n    from pydantic import BeforeValidator as BV\n"
            "else:\n    from pydantic import WrapValidator as BV"
        ),
    ],
    ids=["local", "fallback", "two-open", "one-open", "or", "two-imports"],
)
def test_a_name_that_can_be_an_open_validator_drops_the_type(tmp_path, header):
    body = "tags: Annotated[list[str], BV(split)]"

    _takes_any_shape(_validated(tmp_path, _reply_class(header, body)))


@pytest.mark.parametrize(
    "header",
    [
        "from pydantic import Field as F\ndef other():\n    F = 3",
        "from pydantic import Field as F\ndef other():\n    F = make()",
        (
            "try:\n    from pydantic import Field as F\n"
            "except ImportError:\n    def F(*names, **options): ..."
        ),
    ],
    ids=["local", "local-call", "fallback-def"],
)
def test_another_binding_does_not_hide_a_renamed_field(tmp_path, header):
    root = _validated(tmp_path, _reply_class(header, 'b: int = F(alias="B")'))

    report = _reply_passes(root, {"B": 1})

    assert _schema(report)["required"] == ["B"]


@pytest.mark.parametrize(
    "header",
    [
        "F = Field\ndef other():\n    F = 3",
        "from compat import F\ndef other():\n    F = None",
    ],
    ids=["assigned", "other-file"],
)
def test_a_held_field_bound_again_elsewhere_is_left_out(tmp_path, header):
    _app(tmp_path, "from pydantic import Field\nF = Field\n", "compat.py")
    body = 'n: int\nb: int = F(alias="B")'

    _leaves_out(_validated(tmp_path, _reply_class(header, body)), "F(alias='B')")


_MARKED = """
class Base:
    @classmethod
    def __get_pydantic_core_schema__(cls, source, handler): ...

class Middle(Base):
    pass

class Marker(Middle):
    pass
"""


@pytest.mark.parametrize("metadata", ["Marker", "Marker()"])
def test_a_marker_that_inherits_its_schema_hook_drops_the_type(tmp_path, metadata):
    body = f"tags: Annotated[list[str], {metadata}]"

    _takes_any_shape(_validated(tmp_path, _reply_class(_MARKED, body)))


def test_a_class_with_an_unread_base_keeps_the_type_as_metadata(tmp_path):
    header = "class Unit(Enum):\n    KG = 'kg'"
    body = "tags: Annotated[list[str], Unit]"

    _keeps_the_type(_validated(tmp_path, _reply_class(header, body)))


_SETTINGS = """
class Settings:
    LIMIT = 3
    split = BeforeValidator(split)

settings = Settings()
"""


@pytest.mark.parametrize(
    "header, name",
    [("", "settings"), ("from held import settings", "settings")],
    ids=["same-file", "imported"],
)
def test_an_attribute_of_an_instance_is_looked_up_on_its_class(tmp_path, header, name):
    _app(tmp_path, _VALIDATORS + _SETTINGS, "held.py")
    header = header or _SETTINGS
    kept = _reply_class(header, f"tags: Annotated[list[str], {name}.LIMIT]")
    dropped = _reply_class(header, f"tags: Annotated[list[str], {name}.split]")

    _keeps_the_type(_validated(tmp_path, kept))
    _takes_any_shape(_validated(tmp_path, dropped))


_UNRELATED = """
def make():
    return print

def unrelated():
    F = make()
    return F
"""


@pytest.mark.parametrize(
    "header, value",
    [
        ("F = Field", "int = F(alias='B')"),
        ("from compat import F", "int = F(alias='B')"),
        ("if V2:\n    F = Field", "int = F(alias='B')"),
        ("F = Field", "\"Annotated[int, F(alias='B')]\""),
    ],
    ids=["assigned", "other-file", "in-a-block", "quoted"],
)
def test_another_scope_does_not_hide_a_held_field(tmp_path, header, value):
    _app(tmp_path, "from pydantic import Field\nF = Field\n", "compat.py")
    header = f"{_UNRELATED}\n{header}"
    root = _validated(tmp_path, _reply_class(header, f"n: int\nb: {value}"))

    _leaves_out(root, "F(alias='B')")


def test_a_field_held_in_the_class_body_is_left_out(tmp_path):
    body = "F = Field\nn: int\nb: int = F(alias='B')"

    _leaves_out(_validated(tmp_path, _reply_class(_UNRELATED, body)), "F(alias='B')")


_COMPAT = """
from pydantic import BeforeValidator, Field, field_validator

F = Field
Split = BeforeValidator(str.split)
on = field_validator("tags", mode="before")

def make():
    return print

def unrelated():
    F = make()
    return F
"""


@pytest.mark.parametrize(
    "header, name",
    [
        ("from compat import F", "F"),
        ("import compat", "compat.F"),
        ("from again import F", "F"),
        ("from compat import *", "F"),
        ("from onward import F", "F"),
        ("import onward", "onward.F"),
    ],
    ids=["imported", "module", "re-exported", "star", "passed-on", "module-passed-on"],
)
def test_a_rebinding_in_the_source_module_does_not_hide_a_field(tmp_path, header, name):
    _app(tmp_path, _COMPAT, "compat.py")
    _app(tmp_path, "from compat import F\n", "again.py")
    _app(tmp_path, "from compat import *\n", "onward.py")
    body = f'n: int\nb: int = {name}(alias="B")'

    _leaves_out(_validated(tmp_path, _reply_class(header, body)), f"{name}(alias='B')")


@pytest.mark.parametrize("local", ["3", "make_other()"], ids=["number", "call"])
def test_a_local_does_not_hide_a_star_imported_field(tmp_path, local):
    _app(tmp_path, _COMPAT, "compat.py")
    header = f"from compat import *\ndef other():\n    F = {local}"
    body = 'n: int\nb: int = F(alias="B")'

    _leaves_out(_validated(tmp_path, _reply_class(header, body)), "F(alias='B')")


@pytest.mark.parametrize("local", ["3", "make_other()"], ids=["number", "call"])
@pytest.mark.parametrize(
    "name, body",
    [
        ("on", f"tags: list[str]\n@on{_PARTS}"),
        ("Split", "tags: Annotated[list[str], Split]"),
    ],
    ids=["decorator", "annotated"],
)
def test_a_local_does_not_hide_a_star_imported_validator(tmp_path, name, body, local):
    _app(tmp_path, _COMPAT, "compat.py")
    header = f"from compat import *\ndef other():\n    {name} = {local}"

    _takes_any_shape(_validated(tmp_path, _reply_class(header, body)))


def test_a_name_both_star_imported_and_bound_counts_both(tmp_path):
    _app(tmp_path, _COMPAT, "compat.py")
    header = "from compat import *\nSplit = AfterValidator(split)"
    body = "tags: Annotated[list[str], Split]"

    _takes_any_shape(_validated(tmp_path, _reply_class(header, body)))


def test_a_long_chain_of_re_exports_of_a_rebound_field_is_read(tmp_path):
    _app(tmp_path, _COMPAT, "m0.py")
    for number in range(1, 1500):
        _app(tmp_path, f"from m{number - 1} import F\n", f"m{number}.py")
    body = 'n: int\nb: int = F(alias="B")'
    root = _validated(tmp_path, _reply_class("from m1499 import F", body))

    _leaves_out(root, "F(alias='B')")


def test_a_star_import_brings_a_name_a_function_binds_for_its_module(tmp_path):
    setup = "def setup():\n    global F\n    F = Field\n"
    _app(tmp_path, f"from pydantic import Field\n{setup}", "compat.py")
    body = 'n: int\nb: int = F(alias="B")'
    root = _validated(tmp_path, _reply_class("from compat import *", body))

    _leaves_out(root, "F(alias='B')")


@pytest.mark.parametrize("cycle", [False, True], ids=["from", "star-cycle"])
def test_many_modules_using_one_rebound_field_are_read_quickly(tmp_path, cycle):
    names = [f"m{number}" for number in range(600)]
    bound = "F = Field\n" + "".join(f"F = other{number}\n" for number in range(600))
    taken = "from compat import F\n"
    if cycle:
        bound = "F = Field\nF = other\n"
        taken = "from hub import *\nfrom compat import *\n"
        _app(tmp_path, "".join(f"from {name} import *\n" for name in names), "hub.py")
    _app(tmp_path, f"from pydantic import Field\n{bound}", "compat.py")
    for name in names:
        model = f"class {name.upper()}(BaseModel):\n    a: int = F(alias='A')\n"
        source = f"{taken}from pydantic import BaseModel\n{model}"
        _app(tmp_path, source, f"{name}.py")
    imports = "".join(f"from {name} import {name.upper()}\n" for name in names)
    fields = "".join(f"    {name}: {name.upper()}\n" for name in names)
    source = f"from pydantic import BaseModel\n{imports}class Reply(BaseModel):\n"
    root = _app(tmp_path, source + fields)
    started = time.monotonic()

    report = build_report(root, "app.py:Reply")

    assert time.monotonic() - started < 5
    assert len(_schema(report)["properties"]) == 600


_MADE_VALUE = '_v = field_validator("tags", mode="before")(split)'


@pytest.mark.parametrize(
    "header, value",
    [
        (_MADE_VALUE, "_v"),
        (_MADE_VALUE, "_v if V2 else None"),
        ('VS = [field_validator("tags", mode="before")(split)]', "VS[0]"),
        ("import lib", "lib.v"),
    ],
    ids=["name", "conditional", "index", "module"],
)
def test_a_class_body_value_that_can_be_a_validator_counts(tmp_path, header, value):
    _app(tmp_path, f"{_HELD}\nv = {_MADE_VALUE.partition(' = ')[2]}\n", "lib.py")
    body = f"tags: list[str]\n_split = {value}"

    _takes_any_shape(_validated(tmp_path, _reply_class(header, body)))


@pytest.mark.parametrize(
    "header, body",
    [
        ("A = BeforeValidator\nB = A", "tags: Annotated[list[str], B(split)]"),
        ("from again import BV as H", "tags: Annotated[list[str], H(split)]"),
        (
            "fv = field_validator\nfw = fv",
            f'tags: list[str]\n@fw("tags", mode="before"){_PARTS}',
        ),
    ],
    ids=["assigned", "other-file", "decorator"],
)
def test_a_validator_renamed_twice_is_not_trusted(tmp_path, header, body):
    _app(tmp_path, "from pydantic import BeforeValidator as BV\n", "again.py")

    _takes_any_shape(_validated(tmp_path, _reply_class(header, body)))


@pytest.mark.parametrize(
    "header",
    ["F = Field\nG = F", "from again import H as G"],
    ids=["assigned", "other-file"],
)
def test_a_field_renamed_twice_is_not_trusted(tmp_path, header):
    _app(tmp_path, "from pydantic import Field as H\n", "again.py")
    body = 'n: int\nb: int = G(alias="B")'

    _leaves_out(_validated(tmp_path, _reply_class(header, body)), "G(alias='B')")


@pytest.mark.parametrize(
    "header, body",
    [
        (
            "@BeforeValidator\ndef Split(value):\n    return split(value)",
            "tags: Annotated[list[str], Split]",
        ),
        (
            (
                '@field_validator("tags", mode="before")\ndef go(cls, value):\n'
                "    return split(value)"
            ),
            "tags: list[str]\n_go = go",
        ),
    ],
    ids=["annotated", "class-body"],
)
def test_a_function_decorated_with_a_validator_counts(tmp_path, header, body):
    _takes_any_shape(_validated(tmp_path, _reply_class(header, body)))


_MAKES = "    @staticmethod\n    def make():\n        return BeforeValidator(split)\n"


@pytest.mark.parametrize(
    "header, name",
    [
        (f"class P:\n{_MAKES}class K(P):\n    pass", "K.make()"),
        (
            "class K:\n    def make(self):\n        return BeforeValidator(split)",
            "K().make()",
        ),
        (f"class O:\n    class I:\n{textwrap.indent(_MAKES, '    ')}", "O.I.make()"),
        ("import lib\nm = lib", "m.Split"),
    ],
    ids=["inherited", "instance", "nested-class", "module-alias"],
)
def test_a_helper_reached_through_an_attribute_counts(tmp_path, header, name):
    _app(tmp_path, _HELD, "lib.py")
    body = f"tags: Annotated[list[str], {name}]"

    _takes_any_shape(_validated(tmp_path, _reply_class(header, body)))


def test_a_local_of_another_function_does_not_drop_the_type(tmp_path):
    header = (
        "def mk_a():\n    v = AfterValidator(split)\n    return v\n"
        "def mk_b():\n    v = BeforeValidator(split)\n    return v"
    )
    body = "tags: Annotated[list[str], mk_a()]"

    _keeps_the_type(_validated(tmp_path, _reply_class(header, body)))


@pytest.mark.parametrize(
    "header, name",
    [
        ("P = [BeforeValidator(split)] + [1]", "P[0]"),
        ("P = [BeforeValidator(f) for f in (split,)]", "P[0]"),
        ("P = dict(a=BeforeValidator(split))", "P['a']"),
        ("P = []\nP += [BeforeValidator(split)]", "P[0]"),
        ("P = {}\nP['a'] = BeforeValidator(split)", "P['a']"),
        (
            (
                "class K:\n    def __call__(self):\n"
                "        return BeforeValidator(split)\nk = K()"
            ),
            "k()",
        ),
        ("def mk(made):\n    return made(split)", "mk(BeforeValidator)"),
    ],
    ids=["plus", "comprehension", "dict", "augmented", "item", "callable", "passed"],
)
def test_a_validator_in_a_changed_or_built_container_counts(tmp_path, header, name):
    body = f"tags: Annotated[list[str], {name}]"

    _takes_any_shape(_validated(tmp_path, _reply_class(header, body)))


@pytest.mark.parametrize(
    "header, value",
    [
        ("def F(**options):\n    return Field(**options)", "F(alias='B')"),
        ("F = lambda **options: Field(**options)", "F(alias='B')"),
        ("import functools\nF = functools.partial(Field, alias='B')", "F()"),
        ("import lib\nm = lib", "m.F(alias='B')"),
    ],
    ids=["function", "lambda", "partial", "module-alias"],
)
def test_a_wrapped_or_held_field_is_left_out_and_listed(tmp_path, header, value):
    _app(tmp_path, _HELD, "lib.py")
    body = f"n: int\nb: int = {value}"

    _leaves_out(_validated(tmp_path, _reply_class(header, body)), value)


def test_metadata_that_holds_a_field_leaves_the_field_out(tmp_path):
    header = "Named = Field(alias='B')"
    body = "n: int\nb: Annotated[int, Named]"

    _leaves_out(_validated(tmp_path, _reply_class(header, body)), "Named")


def test_a_decorator_name_bound_in_no_known_way_drops_the_type(tmp_path):
    header = 'globals()["on"] = field_validator("tags", mode="before")'
    body = f"tags: list[str]\n@on{_PARTS}"

    report = build_report(
        _validated(tmp_path, _reply_class(header, body)), "app.py:Reply"
    )

    assert not [r for r in report["rules"] if r["path"].startswith("$.")]
    assert "on" in _not_inferred(report)


def test_a_property_setter_keeps_the_type(tmp_path):
    setter = "@property\ndef n(self):\n    return 1\n@n.setter\ndef n(self, value):\n    pass"
    body = f"tags: list[str]\n{setter}"

    _keeps_the_type(_validated(tmp_path, _reply_class("", body)))


def test_many_fields_of_an_ambiguous_field_name_are_read_quickly(tmp_path):
    fields = "".join(f"    a{i}: int = F(alias='b{i}')\n" for i in range(10))
    models = "".join(f"class M{n}(BaseModel):\n{fields}" for n in range(300))
    held = "".join(f"    m{n}: M{n}\n" for n in range(300))
    header = "F = Field\ndef other():\n    F = make()\n"
    header += "".join(f"def f{n}():\n    pass\n" for n in range(6000))
    root = _validated(tmp_path, f"{header}{models}class Reply(BaseModel):\n{held}")
    started = time.monotonic()

    report = build_report(root, "app.py:Reply")

    assert time.monotonic() - started < 5
    assert len(_schema(report)["properties"]) == 300


def _two_fields(tmp_path, header, body=""):
    """A model with `n` and `tags` below `header`, and the report on it."""
    model = _reply_class(header, f"n: int\ntags: list[str]\n{body}")
    return _app(tmp_path, f"def split(value):\n    return value\n{model}")


def _drops_only_tags(root):
    report = _reply_passes(root, {"n": 1, "tags": "a,b"})
    assert list(_schema(report)["properties"]) == ["n"]


def _keeps_both(root):
    report = _reply_passes(root, {"n": 1, "tags": ["a"]})
    assert list(_schema(report)["properties"]) == ["n", "tags"]


_BEFORE_TAGS = 'field_validator("tags", mode="before")'
_AFTER_TAGS = 'field_validator("tags")'
_METHOD = "\n@classmethod\ndef parts(cls, value):\n    return split(value)"


@pytest.mark.parametrize(
    "header",
    [
        "from pydantic import *",
        "from pydantic import BaseModel, field_validator\nfrom typing import *",
    ],
    ids=["the-validators", "another-module"],
)
@pytest.mark.parametrize(
    "body",
    [f"@{_BEFORE_TAGS}{_METHOD}", f"_split = {_BEFORE_TAGS}(split)"],
    ids=["decorator", "class-body"],
)
def test_a_validator_beside_an_unread_star_import_is_read(tmp_path, header, body):
    _drops_only_tags(_two_fields(tmp_path, header, body))


@pytest.mark.parametrize(
    "header, decorator",
    [
        ("from pydantic import BaseModel\nfrom functools import *", "cached_property"),
        ("from pydantic import *", "computed_field"),
    ],
    ids=["cached-property", "computed-field"],
)
def test_a_decorator_from_an_unread_star_import_keeps_the_types(
    tmp_path, header, decorator
):
    body = f"@{decorator}\ndef size(self) -> int:\n    return 1"

    _keeps_both(_two_fields(tmp_path, header, body))


@pytest.mark.parametrize(
    "header",
    ["from common import *", "from again import *"],
    ids=["direct", "passed-on"],
)
@pytest.mark.parametrize(
    "validator, check",
    [(_AFTER_TAGS, _keeps_both), (_BEFORE_TAGS, _drops_only_tags)],
    ids=["after", "before"],
)
def test_a_validator_passed_on_by_a_star_import_is_read(
    tmp_path, header, validator, check
):
    _app(tmp_path, "from pydantic import BaseModel, field_validator\n", "common.py")
    _app(tmp_path, "from common import *\n", "again.py")

    check(_two_fields(tmp_path, header, f"@{validator}{_METHOD}"))


_FALLBACK = "try:\n    from fastlib import {0}\nexcept ImportError:\n    {1}"


@pytest.mark.parametrize(
    "header, body",
    [
        (_FALLBACK.format("on", f"on = {_BEFORE_TAGS}"), f"@on{_METHOD}"),
        (
            _FALLBACK.format(
                "tags_v", f"def tags_v():\n        return {_BEFORE_TAGS}(split)"
            ),
            "_split = tags_v()",
        ),
    ],
    ids=["assigned", "function"],
)
def test_a_fallback_for_an_imported_name_counts(tmp_path, header, body):
    header = f"from pydantic import BaseModel, field_validator\n{header}"

    _drops_only_tags(_two_fields(tmp_path, header, body))


def test_an_imported_name_bound_again_counts_both(tmp_path):
    lib = "from pydantic import AfterValidator\nSplit = AfterValidator(str.strip)\n"
    _app(tmp_path, lib, "lib.py")
    header = (
        "from typing import Annotated\n"
        "from pydantic import BaseModel, BeforeValidator\n"
        "from lib import Split\n"
        "def split(value):\n    return value\n"
        "Split = BeforeValidator(split)"
    )
    model = _reply_class(header, "n: int\ntags: Annotated[list[str], Split]")

    _drops_only_tags(_app(tmp_path, model))


_UNREAD_STAR = "from pydantic import BaseModel, BeforeValidator, field_validator\nfrom typing import *"
_MADE_BEFORE = 'def mk():\n    return field_validator("tags", mode="before")(split)'


def _drops_tags(root):
    """`tags` has no type; a `*names` helper may take `n` with it."""
    report = _reply_passes(root, {"n": 1, "tags": "a,b"})
    assert "tags" not in _schema(report)["properties"]


@pytest.mark.parametrize(
    "header, body",
    [
        (f"on = {_BEFORE_TAGS}", f"@on{_METHOD}"),
        (
            'def on(*names):\n    return field_validator(*names, mode="before")',
            f'@on("tags"){_METHOD}',
        ),
        (_MADE_BEFORE, "_x = mk()"),
    ],
    ids=["held", "helper", "made-value"],
)
def test_a_call_under_an_unread_star_import_is_followed(tmp_path, header, body):
    header = f"{_UNREAD_STAR}\n{header}"

    _drops_tags(_two_fields(tmp_path, header, body))


def test_a_helper_in_annotated_under_an_unread_star_import_is_followed(tmp_path):
    header = f"{_UNREAD_STAR}\ndef mk():\n    return BeforeValidator(split)"
    model = _reply_class(header, "n: int\ntags: Annotated[list[str], mk()]")

    _drops_only_tags(_app(tmp_path, f"def split(value):\n    return value\n{model}"))


@pytest.mark.parametrize(
    "header",
    ["F = Field", "def F(**options):\n    return Field(**options)"],
    ids=["held", "wrapped"],
)
def test_a_field_under_an_unread_star_import_is_left_out(tmp_path, header):
    header = f"from pydantic import BaseModel, Field\nfrom typing import *\n{header}"
    root = _app(tmp_path, _reply_class(header, 'n: int\nb: int = F(alias="B")'))

    _leaves_out(root, "F(alias='B')")


@pytest.mark.parametrize(
    "header",
    ["from common import field_validator", "from common import *"],
    ids=["named", "star"],
)
def test_a_wrapper_under_the_name_of_a_validator_is_followed(tmp_path, header):
    wrapper = (
        "import pydantic\n"
        "def field_validator(*names):\n"
        '    return pydantic.field_validator(*names, mode="before")\n'
    )
    _app(tmp_path, wrapper, "common.py")
    header = f"from pydantic import BaseModel\n{header}"
    body = f"@{_AFTER_TAGS}{_METHOD}"

    _drops_tags(_two_fields(tmp_path, header, body))


def _model_properties(tmp_path, line):
    source = (
        "from typing import Annotated\n"
        "from pydantic import BaseModel, Field\n\n"
        f"class M(BaseModel):\n    {line}\n"
    )
    return _schema(build_report(_app(tmp_path, source), "app.py:M"))["properties"]


@pytest.mark.parametrize(
    ("limits", "target", "expected"),
    [
        ("ge=10, gt=0", "minimum", 10),
        ("gt=0, ge=10", "minimum", 10),
        ("ge=0, gt=10", "minimum", 11),
        ("le=5, lt=100", "maximum", 5),
        ("lt=100, le=5", "maximum", 5),
        ("le=100, lt=5", "maximum", 4),
        ("ge=10, gt=9.5", "minimum", 10),
    ],
)
def test_the_stricter_of_two_limits_on_one_side_is_drafted(
    tmp_path, limits, target, expected
):
    drafted = _model_properties(tmp_path, f"a: int = Field({limits})")

    assert drafted["a"][target] == expected


@pytest.mark.parametrize(
    ("line", "target", "expected"),
    [
        ("a: Annotated[int, Field(gt=20), Field(ge=10)]", "minimum", 21),
        ("a: Annotated[int, Field(ge=10), Field(gt=20)]", "minimum", 21),
        ("a: Annotated[int, Field(ge=10)] = Field(gt=0)", "minimum", 10),
        ("a: Annotated[int, Field(gt=20)] = Field(ge=10)", "minimum", 21),
        ("a: Annotated[int, Field(lt=5), Field(le=100)]", "maximum", 4),
        ("a: Annotated[int, Field(le=5)] = Field(lt=100)", "maximum", 5),
    ],
)
def test_two_limits_from_separate_field_metadata_draft_the_stricter(
    tmp_path, line, target, expected
):
    assert _model_properties(tmp_path, line)["a"][target] == expected


def test_two_limits_on_a_list_item_draft_the_stricter(tmp_path):
    line = "a: list[Annotated[int, Field(ge=10), Field(gt=0)]]"

    assert _model_properties(tmp_path, line)["a"]["items"]["minimum"] == 10


def test_a_limit_given_twice_keeps_the_last_value(tmp_path):
    line = "a: Annotated[int, Field(ge=10), Field(ge=0)]"

    assert _model_properties(tmp_path, line)["a"]["minimum"] == 0


def _enum_report(tmp_path, *body, name="Kind"):
    source = (
        "from enum import Enum\n"
        "from pydantic import BaseModel\n\n"
        f"class {name}(str, Enum):\n"
        + "".join(f"    {line}\n" for line in body)
        + f"\nclass M(BaseModel):\n    kind: {name}\n    n: int\n"
    )
    return build_report(_app(tmp_path, source), "app.py:M")


@pytest.mark.parametrize(
    ("body", "values"),
    [
        (('_ignore_ = "tmp"', 'tmp = "x"', 'A = "a"'), ["a"]),
        (('_ignore_ = "tmp, u"', 'tmp = "x"', 'u = "y"', 'A = "a"'), ["a"]),
        (('_ignore_ = "tmp"', 'tmp = B = "x"', 'A = "a"'), ["x", "a"]),
        (('_order_ = "A B"', 'A = "a"', 'B = "b"'), ["a", "b"]),
        (('__version__ = "1"', 'A = "a"'), ["a"]),
        (('__version__ = B = "1"', 'A = "a"'), ["1", "a"]),
    ],
)
def test_enum_settings_are_not_drafted_as_values(tmp_path, body, values):
    report = _enum_report(tmp_path, *body)

    assert _schema(report)["properties"]["kind"]["enum"] == values


def test_an_ignored_name_built_at_run_time_leaves_the_enum_not_inferred(tmp_path):
    report = _enum_report(tmp_path, '_ignore_ = "P"', "P = vars()", 'A = "a"')

    assert "kind" not in _schema(report)["properties"]
    assert [i["reason"] for i in report["not_inferred"]] == [
        "enum values are not literals"
    ]


@pytest.mark.parametrize(
    "line", ['__p = "x"', '__p_ = "x"', '___p = "x"', '__p = __q = "x"']
)
def test_enum_private_names_are_not_drafted_as_values(tmp_path, line):
    report = _enum_report(tmp_path, line, 'A = "a"')

    assert _schema(report)["properties"]["kind"]["enum"] == ["a"]


def test_a_private_name_built_at_run_time_keeps_the_enum_members(tmp_path):
    report = _enum_report(tmp_path, "__p = dict(a=1)", 'A = "a"')

    assert _schema(report)["properties"]["kind"]["enum"] == ["a"]


@pytest.mark.parametrize("line", ['_x = "x"', '___p__ = "x"', '__p = B = "x"'])
def test_enum_names_python_makes_members_are_still_drafted(tmp_path, line):
    report = _enum_report(tmp_path, line, 'A = "a"')

    assert _schema(report)["properties"]["kind"]["enum"] == ["x", "a"]


def test_a_private_name_in_an_underscored_enum_is_drafted(tmp_path):
    report = _enum_report(tmp_path, '__p = "x"', 'A = "a"', name="_Kind")

    assert _schema(report)["properties"]["kind"]["enum"] == ["x", "a"]


def test_an_enum_of_only_private_names_is_not_inferred(tmp_path):
    report = _enum_report(tmp_path, '__p = "x"')

    assert "kind" not in _schema(report)["properties"]
    assert [i["reason"] for i in report["not_inferred"]] == [
        "enum values are not literals"
    ]


@pytest.mark.parametrize(("files", "drafted"), [(1, True), (2, False)])
def test_a_class_named_without_an_import_is_read_only_when_one_has_the_name(
    tmp_path, files, drafted
):
    model = "from pydantic import BaseModel\nclass Item(BaseModel):\n    name: str\n"
    for number in range(files):
        (tmp_path / f"items{number}.py").write_text(model)

    (tmp_path / "app.py").write_text(
        'from pydantic import BaseModel\nclass M(BaseModel):\n    item: "Item"\n'
    )

    report = build_report(tmp_path, "app.py:M")

    if drafted:
        assert "name" in _schema(report)["properties"]["item"]["properties"]
    else:
        assert report["config"] is None
