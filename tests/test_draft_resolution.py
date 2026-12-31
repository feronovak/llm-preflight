import json
import os
import shutil
import subprocess
import sys
import textwrap
import time
import tracemalloc
import warnings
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
    _rules,
    _schema,
)

from llm_preflight import cli, contract_draft, draft_classes
from llm_preflight.contract_draft import build_report


def test_an_overridden_field_takes_the_childs_rule(tmp_path):
    root = _app(
        tmp_path,
        """
        from typing import Optional
        from pydantic import BaseModel

        class Base(BaseModel):
            title: str
            score: int

        class Reply(Base):
            score: Optional[int] = None
        """,
    )

    report = build_report(root, "app.py:Reply")

    assert list(_schema(report)["properties"]) == ["title"]
    assert _schema(report)["required"] == ["title"]
    assert "$.score" not in _rules(report)


def test_an_override_appears_once_with_the_childs_type(tmp_path):
    root = _app(
        tmp_path,
        """
        from pydantic import BaseModel

        class Base(BaseModel):
            score: int

        class Reply(Base):
            score: str
        """,
    )

    report = build_report(root, "app.py:Reply")

    assert _schema(report)["properties"] == {"score": {"type": "string"}}
    assert [r["path"] for r in report["rules"]].count("$.score") == 1


_DIAMOND = """
class Root({root}):
    score: float

class Left(Root):
    pass

class Right(Root):
    score: int

class Reply(Left, Right):
    pass
"""


@pytest.mark.parametrize(
    ("header", "root", "expected"),
    [
        ("from pydantic import BaseModel", "BaseModel", "number"),
        ("from typing import TypedDict", "TypedDict", "integer"),
    ],
)
def test_a_field_two_bases_share_is_the_one_python_keeps(
    tmp_path, header, root, expected
):
    # Pydantic takes the first base's whole field set, TypedDict the last's.
    project = _app(tmp_path, header + "\n" + _DIAMOND.format(root=root))

    report = build_report(project, "app.py:Reply")

    assert _schema(report)["properties"]["score"] == {"type": expected}


def test_a_later_bases_inherited_config_wins(tmp_path):
    root = _app(
        tmp_path,
        """
        from pydantic import BaseModel, ConfigDict

        class A(BaseModel):
            model_config = ConfigDict(extra="allow")
            title: str

        class Left(A):
            model_config = ConfigDict(extra="forbid")

        class Right(A):
            pass

        class Reply(Left, Right):
            pass
        """,
    )

    report = build_report(root, "app.py:Reply")

    assert "additionalProperties" not in _schema(report)


_OWN_STATUS = """
from enum import Enum

class Status(str, Enum):
    OPEN = "open"
"""


@pytest.mark.parametrize(
    ("imported", "annotation"),
    [
        ("from vendor_sdk import Status", "Status"),
        ("import vendor_sdk", "vendor_sdk.Status"),
    ],
)
def test_an_external_name_does_not_take_an_unrelated_class(
    tmp_path, imported, annotation
):
    root = _files(
        tmp_path,
        {
            "other.py": _OWN_STATUS,
            "app.py": f"""
            from pydantic import BaseModel
            {imported}

            class Reply(BaseModel):
                title: str
                status: {annotation}
            """,
        },
    )

    report = build_report(root, "app.py:Reply")

    assert list(_schema(report)["properties"]) == ["title"]
    assert _not_inferred(report) == [annotation]
    assert "no class of this name" in report["not_inferred"][0]["reason"]


@pytest.mark.parametrize(
    ("imported", "annotation"),
    [
        ("from pkg.states import Status", "Status"),
        ("from pkg.states import Status as State", "State"),
        ("from .states import Status", "Status"),
        ("from . import states", "states.Status"),
        ("from pkg import states", "states.Status"),
        ("import pkg.states", "pkg.states.Status"),
        ("import pkg.states as s", "s.Status"),
        ("from pkg import Status", "Status"),
    ],
)
def test_an_import_picks_the_class_among_two_of_one_name(
    tmp_path, imported, annotation
):
    root = _files(
        tmp_path,
        {
            "other/states.py": _OWN_STATUS,
            "pkg/__init__.py": "from .states import Status\n",
            "pkg/states.py": _OWN_STATUS.replace("open", "closed"),
            "pkg/app.py": f"""
            from pydantic import BaseModel
            {imported}

            class Reply(BaseModel):
                status: {annotation}
            """,
        },
    )

    report = build_report(root, "pkg/app.py:Reply")

    assert _schema(report)["properties"]["status"]["enum"] == ["closed"]


def test_an_absolute_import_resolves_when_the_path_is_inside_the_package(tmp_path):
    root = _files(
        tmp_path,
        {
            "app/states.py": _OWN_STATUS,
            "app/reply.py": """
            from pydantic import BaseModel
            from app.states import Status

            class Reply(BaseModel):
                status: Status
            """,
        },
    )

    report = build_report(root / "app", "reply.py:Reply")

    assert _schema(report)["properties"]["status"]["enum"] == ["open"]


def test_an_external_base_does_not_lend_an_unrelated_classes_fields(tmp_path):
    root = _files(
        tmp_path,
        {
            "other.py": """
            from pydantic import BaseModel

            class Envelope(BaseModel):
                trace: str
            """,
            "app.py": """
            from pydantic import BaseModel, ConfigDict
            from vendor_sdk import Envelope

            class Reply(Envelope, BaseModel):
                model_config = ConfigDict(extra="forbid")
                title: str
            """,
        },
    )

    report = build_report(root, "app.py:Reply")

    assert list(_schema(report)["properties"]) == ["title"]
    assert "additionalProperties" not in _schema(report)
    assert _not_inferred(report) == ["Envelope"]


@pytest.mark.parametrize(
    "source",
    [
        """
        class Reply(BaseModel, alias_generator=to_camel):
            ticket_id: str
            title: str = Field(alias="title")
        """,
        """
        class Reply(BaseModel):
            model_config: ClassVar[ConfigDict] = ConfigDict(alias_generator=to_camel)
            ticket_id: str
            title: str = Field(alias="title")
        """,
    ],
)
def test_an_alias_generator_is_read_from_keywords_and_annotated_config(
    tmp_path, source
):
    header = "from pydantic import BaseModel, ConfigDict, Field\n"
    root = _app(tmp_path, header + textwrap.dedent(source))

    report = build_report(root, "app.py:Reply")

    assert list(_schema(report)["properties"]) == ["title"]
    assert _not_inferred(report) == ["alias_generator"]


def test_extra_forbid_is_read_from_class_keywords(tmp_path):
    root = _app(
        tmp_path,
        """
        from pydantic import BaseModel

        class Reply(BaseModel, extra="forbid"):
            title: str
        """,
    )

    report = build_report(root, "app.py:Reply")

    assert _schema(report)["additionalProperties"] is False


def test_a_deeply_nested_file_is_skipped_and_named(tmp_path):
    root = _files(
        tmp_path,
        {
            "deep.py": "TEXT = " + " + ".join(['"a"'] * 1500) + "\n",
            "app.py": """
            from pydantic import BaseModel

            class Reply(BaseModel):
                title: str
            """,
        },
    )

    report = build_report(root, "app.py:Reply")

    assert report["ok"] is True
    assert report["files"]["skipped"] == [
        {"path": "deep.py", "reason": "nested too deeply to read"}
    ]


def test_a_module_level_call_ignores_fence_handling_inside_functions(tmp_path):
    root = _app(
        tmp_path,
        """
        import json
        from pydantic import BaseModel

        class Reply(BaseModel):
            title: str

        def load_settings(reply):
            reply = reply.removeprefix("```")
            return json.loads(reply)

        reply = client.parse(response_format=Reply)
        Reply.model_validate_json(reply)
        """,
    )

    report = build_report(root)

    assert report["consumer"]["value"] == "raw_json"


def test_a_jsonl_line_holding_a_line_separator_is_one_response(tmp_path):
    path = tmp_path / "replies.jsonl"
    path.write_bytes('{"t": "a\u2028b"}\r\n{"t": "c"}\n'.encode())

    recorded = contract_draft.read_responses(path)

    assert [item["response"] for item in recorded.items] == [
        '{"t": "a\u2028b"}',
        '{"t": "c"}',
    ]


def test_negative_limits_are_kept(tmp_path):
    root = _app(
        tmp_path,
        """
        from pydantic import BaseModel, Field

        class Reply(BaseModel):
            low: int = Field(ge=-5, le=-1)
            strict: int = Field(gt=-5, lt=-1)
            ratio: float = Field(..., ge=-0.5)
        """,
    )

    properties = _schema(build_report(root, "app.py:Reply"))["properties"]

    assert properties["low"] == {"type": "integer", "minimum": -5, "maximum": -1}
    assert properties["strict"] == {"type": "integer", "minimum": -4, "maximum": -2}
    assert properties["ratio"] == {"type": "number", "minimum": -0.5}


def test_an_ellipsis_default_is_required(tmp_path):
    root = _app(
        tmp_path,
        """
        from pydantic import BaseModel

        class Reply(BaseModel):
            title: str = ...
        """,
    )

    assert _schema(build_report(root, "app.py:Reply"))["required"] == ["title"]


def test_a_parse_through_a_module_attribute_is_a_call_site(tmp_path):
    root = _files(
        tmp_path,
        {
            "models.py": """
            from pydantic import BaseModel

            class Reply(BaseModel):
                title: str
            """,
            "app.py": """
            import models

            def read(text):
                return models.Reply.model_validate_json(text)
            """,
        },
    )

    report = build_report(root)

    assert report["target"]["name"] == "Reply"
    assert report["target"]["selected_by"] == "call_site"
    assert report["consumer"]["value"] == "raw_json"


_OUTER = """
from enum import Enum

class Outer:
    class Status(str, Enum):
        OPEN = "closed"
"""


@pytest.mark.parametrize(
    ("imported", "annotation"),
    [
        ("from m import Outer", "Outer.Status"),
        ("import m", "m.Outer.Status"),
        ("from m import Child", "Child.Status"),
    ],
)
def test_a_class_nested_in_an_imported_class_is_found(tmp_path, imported, annotation):
    root = _files(
        tmp_path,
        {
            "m.py": _OUTER + "\nclass Child(Outer):\n    pass\n",
            "other.py": _OWN_STATUS,
            "app.py": f"""
            from pydantic import BaseModel
            {imported}

            class Reply(BaseModel):
                status: {annotation}
            """,
        },
    )

    report = build_report(root, "app.py:Reply")

    assert _schema(report)["properties"]["status"]["enum"] == ["closed"]


def test_a_class_nested_in_a_local_class_is_found(tmp_path):
    root = _files(
        tmp_path,
        {
            "other.py": _OWN_STATUS,
            "app.py": _OUTER
            + """
from pydantic import BaseModel

class Reply(BaseModel):
    status: Outer.Status
""",
        },
    )

    report = build_report(root, "app.py:Reply")

    assert _schema(report)["properties"]["status"]["enum"] == ["closed"]


def test_a_call_site_naming_a_nested_class_is_a_candidate(tmp_path):
    root = _files(
        tmp_path,
        {
            "m.py": """
            from pydantic import BaseModel

            class Outer:
                class Reply(BaseModel):
                    title: str
            """,
            "app.py": """
            from m import Outer

            client.parse(response_format=Outer.Reply)
            """,
        },
    )

    report = build_report(root)

    assert report["target"]["name"] == "Reply"


@pytest.mark.parametrize(
    "header",
    [
        "from vendor import VendorBase",
        "from vendor import *",
        "from mixins import Mixin as VendorBase",
    ],
)
@pytest.mark.parametrize(
    ("keywords", "body"),
    [
        (', extra="forbid"', ""),
        ("", '    model_config = ConfigDict(extra="forbid")\n'),
    ],
)
def test_an_unread_base_leaves_extra_keys_allowed(tmp_path, header, keywords, body):
    root = _files(
        tmp_path,
        {
            "mixins.py": "from vendor import VendorBase\n\n"
            "class Mixin(VendorBase):\n    pass\n",
            "app.py": f"from pydantic import BaseModel, ConfigDict\n{header}\n\n"
            f"class Reply(VendorBase, BaseModel{keywords}):\n{body}    x: str\n",
        },
    )

    report = build_report(root, "app.py:Reply")

    assert "additionalProperties" not in _schema(report)
    assert _not_inferred(report) == ["VendorBase"]


@pytest.mark.parametrize(
    ("name", "listed"),
    [("Mixin", "Mixin"), ("Reply", "Reply")],
)
def test_a_class_that_reuses_its_imports_name_inherits_the_import(
    tmp_path, name, listed
):
    wrapper = "" if name == "Reply" else "class Mixin(Mixin):\n    pass\n\n"
    bases = f"{name}, BaseModel"
    root = _app(
        tmp_path,
        f"from pydantic import BaseModel\nfrom vendor import {name}\n\n{wrapper}"
        f'class Reply({bases}, extra="forbid"):\n    x: str\n',
    )

    report = build_report(root, "app.py:Reply")

    assert list(_schema(report)["properties"]) == ["x"]
    assert "additionalProperties" not in _schema(report)
    assert _not_inferred(report) == [listed]


@pytest.mark.parametrize(
    "files",
    [
        {
            "lib.py": "class Task:\n    class Base:\n        pass\n",
            "extra.py": "from lib import Task\n\nclass Task(Task.Base):\n    pass\n",
        },
        {
            "a.py": "from b import B\n\nclass A(B.Base):\n    pass\n",
            "b.py": "from a import A\n\nclass B(A.Base):\n    pass\n",
        },
        {
            "a.py": "from b import B\n\nclass A(B):\n    pass\n",
            "b.py": "from a import A\n\nclass B(A):\n    pass\n",
        },
    ],
)
def test_a_cycle_of_bases_in_an_unused_file_does_not_stop_the_draft(tmp_path, files):
    reply = "from pydantic import BaseModel\n\nclass Reply(BaseModel):\n    x: str\n"
    root = _files(tmp_path, {**files, "app.py": reply})

    assert build_report(root, "app.py:Reply")["ok"] is True


@pytest.mark.parametrize(
    ("keywords", "body"),
    [
        (', extra="forbid"', ""),
        ("", '    model_config = ConfigDict(extra="forbid")\n'),
    ],
)
def test_a_plain_mixins_fields_keep_extra_keys_allowed(tmp_path, keywords, body):
    root = _app(
        tmp_path,
        "from pydantic import BaseModel, ConfigDict\n\n"
        "class Traced:\n    trace: str\n\n"
        f"class Reply(Traced, BaseModel{keywords}):\n{body}    x: str\n",
    )

    report = build_report(root, "app.py:Reply")

    assert list(_schema(report)["properties"]) == ["x"]
    assert "additionalProperties" not in _schema(report)
    assert _not_inferred(report) == ["Traced"]


def test_a_field_a_plain_mixin_may_retype_is_left_out(tmp_path):
    root = _app(
        tmp_path,
        """
        from pydantic import BaseModel

        class Traced:
            trace: str
            note: str

        class Base(BaseModel):
            trace: int
            title: str

        class Reply(Traced, Base):
            note: int
        """,
    )

    report = build_report(root, "app.py:Reply")

    assert _schema(report)["properties"] == {
        "title": {"type": "string"},
        "note": {"type": "integer"},
    }


def test_a_mixin_without_fields_leaves_extra_keys_rejected(tmp_path):
    root = _app(
        tmp_path,
        """
        from typing import ClassVar
        from pydantic import BaseModel

        class Printable:
            width: ClassVar[int] = 80

            def show(self):
                return ""

        class Reply(Printable, BaseModel, extra="forbid"):
            x: str
        """,
    )

    report = build_report(root, "app.py:Reply")

    assert _schema(report)["additionalProperties"] is False


def test_a_missing_nested_class_is_not_taken_from_elsewhere(tmp_path):
    root = _files(
        tmp_path,
        {
            "other.py": _OWN_STATUS,
            "app.py": """
            from pydantic import BaseModel
            from vendor import V

            class Outer(V):
                pass

            class Reply(BaseModel):
                title: str
                status: Outer.Status
            """,
        },
    )

    report = build_report(root, "app.py:Reply")

    assert list(_schema(report)["properties"]) == ["title"]
    assert _not_inferred(report) == ["Outer.Status"]


@pytest.mark.parametrize("attribute", ["trace: str = 'x'", "trace = None"])
def test_a_plain_mixins_class_attribute_makes_a_field_optional(tmp_path, attribute):
    # Pydantic reads the mixin's attribute as the field's default.
    root = _app(
        tmp_path,
        "from pydantic import BaseModel\n\n"
        f"class Traced:\n    {attribute}\n\n"
        "class Reply(Traced, BaseModel):\n    trace: str\n    x: str\n",
    )

    report = build_report(root, "app.py:Reply")

    assert _schema(report)["required"] == ["x"]
    assert _rules(report)["$.trace"]["status"] == "partial"


def test_a_base_name_means_what_is_bound_above_the_class(tmp_path):
    root = _files(
        tmp_path,
        {
            "lib.py": "from pydantic import BaseModel\n\n"
            "class Item(BaseModel):\n    a: int\n",
            "app.py": """
            from lib import Item

            class Reply(Item):
                pass

            class Item(Item):
                a: str
            """,
        },
    )

    report = build_report(root, "app.py:Reply")

    assert _schema(report)["properties"] == {"a": {"type": "integer"}}


def test_another_base_cannot_settle_a_type_a_mixin_may_change(tmp_path):
    # Pydantic gives `b` the mixin's float here, though Middle declares a str.
    root = _app(
        tmp_path,
        """
        from pydantic import BaseModel

        class Mixin:
            b: float

        class Model(Mixin, BaseModel):
            x: str

        class Other(Model, Mixin):
            pass

        class Middle(Model, Mixin):
            b: str

        class Reply(Other, Middle):
            pass
        """,
    )

    report = build_report(root, "app.py:Reply")

    assert list(_schema(report)["properties"]) == ["x"]


def test_a_field_a_mixin_types_the_same_way_is_kept(tmp_path):
    root = _app(
        tmp_path,
        """
        from pydantic import BaseModel

        class Traced:
            trace: str

        class Base(Traced, BaseModel):
            trace: str

        class Reply(Base):
            pass
        """,
    )

    report = build_report(root, "app.py:Reply")

    assert list(_schema(report)["properties"]) == ["trace"]


_NESTED_NAMESAKE = """
class Chat(BaseModel):
    class Message(BaseModel):
        text: str
    last: str
"""


def test_a_nested_class_is_not_a_module_level_base(tmp_path):
    root = _app(
        tmp_path,
        "from pydantic import BaseModel\n\n"
        "class Message(BaseModel):\n    role: str\n"
        + _NESTED_NAMESAKE
        + "\nclass Reply(Message):\n    x: str\n",
    )

    report = build_report(root, "app.py:Reply")

    assert list(_schema(report)["properties"]) == ["role", "x"]


@pytest.mark.parametrize(
    "reply",
    [
        "class Reply(Message):\n    x: str\n",
        "class Reply(BaseModel):\n    message: Message\n",
    ],
)
def test_a_nested_class_does_not_hide_an_imported_name(tmp_path, reply):
    root = _files(
        tmp_path,
        {
            "lib.py": "from pydantic import BaseModel\n\n"
            "class Message(BaseModel):\n    role: str\n",
            "app.py": "from pydantic import BaseModel\nfrom lib import Message\n"
            + _NESTED_NAMESAKE
            + "\n"
            + reply,
        },
    )

    schema = _schema(build_report(root, "app.py:Reply"))

    found = schema["properties"].get("message", schema)["properties"]
    assert "role" in found and "text" not in found


def test_a_call_site_takes_the_class_in_its_scope(tmp_path):
    root = _app(
        tmp_path,
        "from pydantic import BaseModel\n\n"
        "class Message(BaseModel):\n    role: str\n"
        + _NESTED_NAMESAKE
        + "\nclient.parse(response_format=Message)\n",
    )

    report = build_report(root)

    assert list(_schema(report)["properties"]) == ["role"]


def test_a_class_declared_in_the_function_shadows_the_modules(tmp_path):
    root = _app(
        tmp_path,
        """
        from pydantic import BaseModel

        class Message(BaseModel):
            role: str

        def ask(client):
            class Message(BaseModel):
                text: str

            client.parse(response_format=Message)
        """,
    )

    report = build_report(root)

    assert list(_schema(report)["properties"]) == ["text"]
    assert len(report["candidates"]) == 1


@pytest.mark.parametrize(
    ("base", "required"),
    [
        ("score: int = 0", ["x"]),
        ("score: int = field(default=0)", ["x"]),
        ("score: int = field(default_factory=int)", ["score", "x"]),
    ],
)
def test_a_redeclared_dataclass_field_keeps_the_bases_default(tmp_path, base, required):
    # Python reads the base's class attribute as the default.
    root = _app(
        tmp_path,
        "from dataclasses import dataclass, field\n\n"
        f"@dataclass\nclass A:\n    {base}\n\n"
        "@dataclass\nclass Reply(A):\n    score: int\n    x: int = field()\n",
    )

    report = build_report(root, "app.py:Reply")

    assert _schema(report)["required"] == required


def test_a_class_body_reads_the_earlier_binding_of_its_own_name(tmp_path):
    # The class is not bound while its body runs.
    root = _files(
        tmp_path,
        {
            "lib.py": "from pydantic import BaseModel\n\n"
            "class Message(BaseModel):\n    role: str\n",
            "app.py": """
            from pydantic import BaseModel
            from lib import Message

            class Message(BaseModel):
                original: Message
                note: str
            """,
        },
    )

    report = build_report(root, "app.py:Message")

    original = _schema(report)["properties"]["original"]
    assert list(original["properties"]) == ["role"]


def test_an_enclosing_class_is_not_bound_for_a_nested_base(tmp_path):
    root = _files(
        tmp_path,
        {
            "lib.py": "from pydantic import BaseModel\n\n"
            "class Message(BaseModel):\n    role: str\n",
            "app.py": """
            from pydantic import BaseModel
            from lib import Message

            class Message(Message):
                extra: str

                class Part(Message):
                    text: str

            class Reply(BaseModel):
                part: Message.Part
            """,
        },
    )

    report = build_report(root, "app.py:Reply")

    part = _schema(report)["properties"]["part"]
    assert list(part["properties"]) == ["role", "text"]


def test_an_undecorated_subclass_adds_no_dataclass_field(tmp_path):
    root = _app(
        tmp_path,
        """
        from dataclasses import dataclass

        @dataclass
        class Base:
            title: str

        class Reply(Base):
            cached: int
        """,
    )

    report = build_report(root, "app.py:Reply")

    assert list(_schema(report)["properties"]) == ["title"]


def test_a_file_that_cannot_be_opened_is_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    (tmp_path / "loop.py").symlink_to("loop.py")

    report = build_report(tmp_path)

    assert report["files"]["skipped"] == [
        {"path": "loop.py", "reason": "could not be read"}
    ]


def test_a_file_without_read_permission_is_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    locked = tmp_path / "locked.py"
    locked.write_text("x = 1\n")
    locked.chmod(0)
    try:
        if os.access(locked, os.R_OK):
            pytest.skip("this user can read a file without permission")
        report = build_report(tmp_path)
    finally:
        locked.chmod(0o644)

    assert report["files"]["skipped"] == [
        {"path": "locked.py", "reason": "could not be read"}
    ]


@pytest.mark.parametrize(("named", "code"), [("locked.py", 2), (".", 1)])
def test_exit_code_for_a_file_without_read_permission(
    tmp_path, monkeypatch, capsys, named, code
):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    locked = tmp_path / "locked.py"
    locked.write_text("x = 1\n")
    argv = ["llm-preflight", "draft-contract", str(tmp_path / named)]
    monkeypatch.setattr(sys, "argv", argv)
    locked.chmod(0)
    try:
        if os.access(locked, os.R_OK):
            pytest.skip("this user can read a file without permission")
        with pytest.raises(SystemExit) as stopped:
            cli.main()
    finally:
        locked.chmod(0o644)

    assert stopped.value.code == code
    assert ("Permission denied" in capsys.readouterr().err) is (code == 2)


def _draft_reply(tmp_path: Path, source: str, reply: dict) -> dict:
    root = _app(tmp_path, source, "m.py")
    recorded = tmp_path / "reply.json"
    recorded.write_text(json.dumps(reply), encoding="utf-8")
    return build_report(root, target="m.py:Reply", responses=recorded)


def _constructs(report: dict) -> list[str]:
    return [item["construct"] for item in report["not_inferred"]]


@pytest.mark.parametrize(
    ("config", "construct"),
    [
        ("model_config = ConfigDict(**COMMON)", "**COMMON"),
        ("model_config = ConfigDict(COMMON)", "COMMON"),
        ("model_config = {**COMMON}", "**COMMON"),
        ("model_config = COMMON", "COMMON"),
        ("model_config = build()", "build()"),
        ("class Config(Shared):\n        pass", "Shared"),
    ],
)
def test_config_that_cannot_be_read_leaves_the_fields_out(tmp_path, config, construct):
    source = (
        "from pydantic import BaseModel, ConfigDict\n\n"
        "class Reply(BaseModel):\n"
        f"    {config}\n"
        "    first_name: str\n"
        "    last_name: str = ''\n"
    )
    report = _draft_reply(tmp_path, source, {"firstName": "a"})

    assert report["conflicts"] == []
    assert _constructs(report) == [construct]


def test_class_keywords_that_cannot_be_read_leave_the_fields_out(tmp_path):
    source = """
        from pydantic import BaseModel

        class Base(BaseModel, **COMMON):
            pass

        class Reply(Base):
            first_name: str
    """
    report = _draft_reply(tmp_path, source, {"firstName": "a"})

    assert report["conflicts"] == []
    assert _constructs(report) == ["**COMMON"]


def test_dataclass_field_the_constructor_does_not_take_is_left_out(tmp_path):
    source = """
        from dataclasses import dataclass, field

        @dataclass
        class Reply:
            a: float
            total: float = field(init=False)
    """
    report = _draft_reply(tmp_path, source, {"a": 1.0})

    assert report["conflicts"] == []
    assert list(_schema(report)["properties"]) == ["a"]
    assert _constructs(report) == ["init=False"]


@pytest.mark.parametrize(
    "line",
    ["b: str = Field(**OPTS)", "b: Annotated[str, Field(**OPTS)]"],
)
def test_field_with_unpacked_options_is_left_out(tmp_path, line):
    source = (
        "from typing import Annotated\n"
        "from pydantic import BaseModel, Field\n\n"
        "class Reply(BaseModel):\n"
        "    a: str\n"
        f"    {line}\n"
    )
    report = _draft_reply(tmp_path, source, {"a": "q"})

    assert report["conflicts"] == []
    assert list(_schema(report)["properties"]) == ["a"]
    assert _constructs(report) == ["**OPTS"]


@pytest.mark.parametrize(
    "alias",
    [
        'Status = Literal["open", "closed"]',
        'Status: TypeAlias = Literal["open", "closed"]',
    ],
)
def test_name_the_file_assigns_is_not_taken_for_another_files_class(tmp_path, alias):
    other = """
        from dataclasses import dataclass

        @dataclass
        class Status:
            code: int
    """
    _app(tmp_path, other, "other.py")
    source = (
        "from typing import Literal, TypeAlias\n"
        "from pydantic import BaseModel\n\n"
        f"{alias}\n\n"
        "class Reply(BaseModel):\n"
        "    status: Status\n"
    )
    report = _draft_reply(tmp_path, source, {"status": "open"})

    assert report["conflicts"] == []
    assert _constructs(report) == ["Status"]


@pytest.mark.parametrize("annotation", ["list[()]", "dict[()]", "Annotated[()]"])
def test_empty_subscript_is_not_inferred(tmp_path, annotation):
    source = f"""
        from pydantic import BaseModel

        class Reply(BaseModel):
            x: {annotation}
    """
    report = build_report(_app(tmp_path, source, "m.py"), target="m.py:Reply")

    assert _constructs(report) == [annotation]


def test_a_file_repeating_a_self_based_class_is_read_quickly(tmp_path):
    header = "from pydantic import BaseModel\n"
    (tmp_path / "m.py").write_text(header + "class R(R): pass\n" * 2400)
    started = time.monotonic()

    build_report(tmp_path)
    with pytest.raises(ValueError, match="target model R not found"):
        build_report(tmp_path, target="m.py:R")

    assert time.monotonic() - started < 5


def test_the_last_of_many_redeclarations_is_the_one_meant(tmp_path):
    earlier = "class Item(BaseModel):\n    old: str\n" * 30
    last = "class Item(BaseModel):\n    new: str\n"
    reply = "class Reply(BaseModel):\n    item: Item\n"
    source = f"from pydantic import BaseModel\n{earlier}{last}{reply}"
    report = build_report(_app(tmp_path, source, "m.py"), target="m.py:Reply")

    assert list(_schema(report)["properties"]["item"]["properties"]) == ["new"]


def test_a_star_imported_alias_is_not_taken_for_another_files_class(tmp_path):
    _app(tmp_path, "Status = Literal['open']\n", "aliases.py")
    other = """
        from dataclasses import dataclass

        @dataclass
        class Status:
            code: int
    """
    _app(tmp_path, other, "other.py")
    source = """
        from pydantic import BaseModel
        from aliases import *

        class Reply(BaseModel):
            status: Status
    """
    report = _draft_reply(tmp_path, source, {"status": "open"})

    assert report["conflicts"] == []
    assert _constructs(report) == ["Status"]


def test_an_annotated_option_of_a_config_class_is_read(tmp_path):
    source = """
        from pydantic import BaseModel

        class Reply(BaseModel):
            first_name: str

            class Config:
                alias_generator: object = to_camel
    """
    report = _draft_reply(tmp_path, source, {"firstName": "a"})

    assert report["conflicts"] == []
    assert _constructs(report) == ["alias_generator"]


@pytest.mark.parametrize(
    "line",
    [
        "Config = Shared",
        "Config: ClassVar = Shared",
        "from settings import Shared as Config",
    ],
)
def test_a_config_bound_by_name_in_the_class_body_is_not_read(tmp_path, line):
    source = f"""
        from typing import ClassVar
        from pydantic import BaseModel

        class Shared:
            alias_generator = to_camel

        class Reply(BaseModel):
            {line}
            first_name: str
    """
    report = _draft_reply(tmp_path, source, {"firstName": "a"})

    assert report["conflicts"] == []
    assert _constructs(report) == ["Shared"]


@pytest.mark.parametrize(
    "types",
    [
        "from pkg import *\nStatus = Literal['open']\n",
        "from .values import Status\n",
    ],
)
def test_an_alias_behind_several_star_imports_is_followed(tmp_path, types):
    (tmp_path / "pkg").mkdir()
    _app(tmp_path, "from .types import *\n", "pkg/__init__.py")
    _app(tmp_path, types, "pkg/types.py")
    _app(tmp_path, "Status = Literal['open']\n", "pkg/values.py")
    other = """
        from dataclasses import dataclass

        @dataclass
        class Status:
            code: int
    """
    _app(tmp_path, other, "other.py")
    source = """
        from pydantic import BaseModel
        from pkg import *

        class Reply(BaseModel):
            status: Status
    """
    report = _draft_reply(tmp_path, source, {"status": "open"})

    assert report["conflicts"] == []
    assert _constructs(report) == ["Status"]


def test_a_class_behind_several_star_imports_is_drafted(tmp_path):
    (tmp_path / "pkg").mkdir()
    _app(tmp_path, "from .types import *\n", "pkg/__init__.py")
    declared = "from pydantic import BaseModel\nclass Item(BaseModel):\n    a: int\n"
    _app(tmp_path, declared, "pkg/types.py")
    _app(tmp_path, declared.replace("a: int", "b: int"), "other.py")
    source = """
        from pydantic import BaseModel
        from pkg import *

        class Reply(BaseModel):
            item: Item
    """
    report = build_report(_app(tmp_path, source, "m.py"), target="m.py:Reply")

    assert list(_schema(report)["properties"]["item"]["properties"]) == ["a"]


@pytest.mark.parametrize("taken", ["*", "AppModel"])
def test_a_package_of_modules_that_star_import_each_other_is_read_quickly(
    tmp_path, taken
):
    package = tmp_path / "pkg"
    package.mkdir()
    model = "from pydantic import BaseModel\nclass AppModel(BaseModel):\n    id: int\n"
    (package / "base.py").write_text(model)
    names = [f"m{number}" for number in range(600)]
    (package / "__init__.py").write_text(
        "".join(f"from .{name} import *\n" for name in ["base", *names])
    )
    for name in names:
        (package / f"{name}.py").write_text(
            f"from . import {taken}\nclass {name.upper()}(AppModel):\n    x: int\n"
        )
    started = time.monotonic()

    report = build_report(package, target="m0.py:M0")

    assert time.monotonic() - started < 5
    assert list(_schema(report)["properties"]) == ["id", "x"]


def test_a_class_two_star_imports_both_declare_is_not_inferred(tmp_path):
    declared = "from pydantic import BaseModel\nclass Item(BaseModel):\n    a: int\n"
    _app(tmp_path, declared, "first.py")
    _app(tmp_path, declared.replace("a: int", "b: int"), "second.py")
    source = """
        from pydantic import BaseModel
        from first import *
        from second import *

        class Reply(BaseModel):
            item: Item
    """
    report = build_report(_app(tmp_path, source, "m.py"), target="m.py:Reply")

    assert _constructs(report) == ["Item"]


ITEM = """
    from pydantic import BaseModel

    class Item(BaseModel):
        label: str
    """


def _reply_item(tmp_path, files, target="app.py"):
    """Whether `Reply.item`, typed `Item` in `target`, was inferred."""
    for name, source in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        _app(tmp_path, source, name)
    report = build_report(tmp_path, f"{target}:Reply")
    return "properties" in _schema(report)["properties"].get("item", {})


def _reply(import_line):
    return f"""
    from pydantic import BaseModel
    {import_line}

    class Reply(BaseModel):
        ok: str
        item: Item
    """


def test_an_import_above_the_read_root_names_no_file(tmp_path):
    files = {
        "a/b/app.py": _reply("from ....models import Item"),
        "a/models.py": ITEM,
    }

    assert not _reply_item(tmp_path, files, "a/b/app.py")


def test_an_import_two_modules_could_answer_is_not_followed(tmp_path):
    files = {
        "app.py": _reply("from models import Item"),
        "x/models.py": ITEM,
        "y/models.py": ITEM,
    }

    assert not _reply_item(tmp_path, files)


@pytest.mark.parametrize(
    ("models", "inferred"),
    [("", False), ("from vendor import *\n", False), ("from other import *\n", True)],
    ids=["no-import", "unread-star-import", "read-star-import"],
)
def test_only_a_read_star_import_passes_a_name_on_unnamed(tmp_path, models, inferred):
    files = {
        "app.py": _reply("from models import Item"),
        "models.py": models,
        "other.py": ITEM,
    }

    assert _reply_item(tmp_path, files) is inferred


@pytest.mark.parametrize("root", ["(BaseModel)", ""])
def test_each_base_of_a_long_chain_is_looked_up_once(tmp_path, monkeypatch, root):
    chain = "".join(f"class C{i}(C{i - 1}):\n    pass\n" for i in range(1, 200))
    source = f"from pydantic import BaseModel\nclass C0{root}:\n    a: int\n{chain}"
    looked_up = []
    base = draft_classes.base_class

    def counted(*args):
        looked_up.append(args)
        return base(*args)

    monkeypatch.setattr(draft_classes, "base_class", counted)
    reader = contract_draft._Reader(_app(tmp_path, source))

    index = draft_classes.index_classes(reader.python, reader.root)

    assert len(looked_up) <= 200
    assert index.classes["C199"][0].kind == ("pydantic" if root else "")


@pytest.mark.parametrize(
    ("redeclared", "required"),
    [
        ("x: int = field()", ["x"]),
        ("x: int = field(repr=False)", ["x"]),
        ("x: int = field(default=2)", None),
        ("x: int", None),
    ],
)
def test_a_bare_field_drops_the_default_of_the_dataclass_base(
    tmp_path, redeclared, required
):
    # Python takes field() as the class attribute, so the base's is not read.
    root = _app(
        tmp_path,
        "from dataclasses import dataclass, field\n\n"
        "@dataclass\nclass A:\n    x: int = 1\n\n"
        f"@dataclass\nclass Reply(A):\n    {redeclared}\n",
    )

    report = build_report(root, "app.py:Reply")

    assert _schema(report).get("required") == required


def test_the_class_being_defined_does_not_settle_a_star_imported_base(tmp_path):
    header = "from pydantic import BaseModel\n"
    item = "class Item(BaseModel):\n    {}: int\n"
    _app(tmp_path, header + "from a import *\n" + item.format("c"), "c.py")
    _app(tmp_path, header + item.format("b"), "b.py")
    own = "class Item(Item, BaseModel):\n    y: int\n"
    _app(tmp_path, header + "from c import *\nfrom b import *\n" + own, "a.py")

    report = build_report(tmp_path, "a.py:Item")

    assert list(_schema(report)["properties"]) == ["y"]
    assert _constructs(report) == ["Item"]


@pytest.mark.parametrize("name", ["b.py:Node", "z.py:Tree"])
def test_a_cycle_of_bases_leaves_no_class_without_its_kind(tmp_path, name):
    # Valid Python: the import that closes the cycle is inside a function.
    _app(
        tmp_path,
        "from vendor.base import Node\n\nclass Tree(Node):\n    t: int\n\n"
        "def load():\n    from b import Node\n",
        "z.py",
    )
    _app(
        tmp_path,
        "from pydantic import BaseModel\nfrom z import Tree\n\n"
        "class Mixin(BaseModel):\n    m: int\n\n"
        "class Node(Tree, Mixin):\n    n: int\n",
        "b.py",
    )

    report = build_report(tmp_path, name)

    assert "t" in _schema(report)["properties"]


def test_a_class_under_a_redeclared_base_of_a_cycle_is_still_a_model(tmp_path):
    header = "from pydantic import BaseModel\n"
    _app(
        tmp_path,
        header + "class Extra(BaseModel):\n    e: int\n\n"
        "class Base(BaseModel):\n    x: int\n\n"
        "from b import Mid\n\n"
        "class Base(Mid, Extra):\n    y: int\n",
        "a.py",
    )
    _app(tmp_path, "from a import Base\n\nclass Mid(Base):\n    z: int\n", "b.py")

    report = build_report(tmp_path, "b.py:Mid")

    assert "z" in _schema(report)["properties"]


@pytest.mark.parametrize(
    ("header", "required"),
    [
        ("class Reply(B, BaseModel):", ["y"]),
        ("@dataclass\nclass Reply(B):", ["x", "y"]),
    ],
)
def test_only_a_drafted_dataclass_hides_a_plain_bases_value(tmp_path, header, required):
    # The decorator deletes a bare field(), so Pydantic finds the value of P.
    root = _app(
        tmp_path,
        "from dataclasses import dataclass, field\nfrom pydantic import BaseModel\n\n"
        "class P:\n    x = 1\n\n"
        "@dataclass\nclass B(P):\n    x: int = field()\n\n"
        f"{header}\n    y: int\n",
    )

    report = build_report(root, "app.py:Reply")

    assert sorted(_schema(report)["required"]) == required


def _one_file_chain(length):
    classes = "".join(
        f"class C{n}(C{n - 1}):\n    f{n}: int\n\n" for n in range(1, length)
    )
    head = "from pydantic import BaseModel\n\nclass C0(BaseModel):\n    f0: int\n\n"
    return {"m.py": head + classes}


def _one_file_per_class_chain(length):
    # The last class is in the file read first, so no base is worked out before it.
    name = [f"m{length - 1 - n:04}" for n in range(length)]
    files = {
        f"{name[n]}.py": f"from {name[n - 1]} import C{n - 1}\n\n"
        f"class C{n}(C{n - 1}):\n    f{n}: int\n"
        for n in range(1, length)
    }
    files[f"{name[0]}.py"] = (
        "from pydantic import BaseModel\n\nclass C0(BaseModel):\n    f0: int\n"
    )
    return files


@pytest.mark.parametrize(
    ("files", "target"),
    [
        (_one_file_chain, "m.py:C1199"),
        (_one_file_per_class_chain, "m0000.py:C1199"),
    ],
)
def test_the_last_class_of_a_very_long_chain_is_drafted(tmp_path, files, target):
    report = build_report(_files(tmp_path, files(1200)), target=target)

    assert list(_schema(report)["properties"]) == [f"f{n}" for n in range(1200)]


def test_draft_contract_prints_no_warning_for_an_invalid_escape(tmp_path):
    root = _app(
        tmp_path,
        """
        from pydantic import BaseModel

        PATTERN = "\\d"

        class M(BaseModel):
            answer: str
        """,
    )

    with warnings.catch_warnings(record=True) as shown:
        warnings.simplefilter("always")
        report = build_report(root, target="app.py:M")

    assert list(_schema(report)["properties"]) == ["answer"]
    assert [str(warning.message) for warning in shown] == []


def _redeclared(tmp_path, between, b=None, first=None, after=""):
    first = first or _MODEL.format("x")
    _files(
        tmp_path,
        {
            "a.py": f"{_HEADER}{first}{between}\n\n" + _MODEL.format("y") + after,
            "b.py": b or f"from a import Base\n\n{_MID}",
            "c.py": "import b\n",
            "d.py": "import a\n",
            "base.py": _HEADER + _MODEL.format("x"),
        },
    )
    return build_report(tmp_path, "b.py:Mid")


@pytest.mark.parametrize(
    ("between", "first"),
    [
        ("from b import Mid", None),
        ("import b", None),
        ("import c", None),
        # The first declaration is taken from an import, not from a class.
        ("from b import Mid", "from base import Base\n\n"),
        # An earlier import that runs a file of the cycle, but not b.py.
        ("from b import Mid", "import d\n\n" + _MODEL.format("x")),
    ],
)
def test_a_base_that_depends_on_when_the_import_ran_is_not_inferred(
    tmp_path, between, first
):
    report = _redeclared(tmp_path, between, first=first)

    assert list(_schema(report)["properties"]) == ["z"]
    assert _not_inferred(report) == ["Base"]


@pytest.mark.parametrize(
    ("between", "b"),
    [
        # Nothing here runs b.py, so b.py finds the whole of a.py.
        ("import json", None),
        ("def later():\n    import b", None),
        # This import runs after both files, so it finds the last declaration.
        (
            "import b",
            "import a\n\ndef build():\n    from a import Base\n\n"
            + textwrap.indent(_MID, "    "),
        ),
    ],
)
def test_a_base_imported_after_its_file_has_run_is_the_last_one(tmp_path, between, b):
    report = _redeclared(tmp_path, between, b)

    assert list(_schema(report)["properties"]) == ["y", "z"]
    assert report["not_inferred"] == []


@pytest.mark.parametrize(
    "b",
    [
        f"from a import *\n\n{_MID}",
        # The name is bound again, below the class that takes it.
        f"from a import Base\n\n{_MID}\n\nclass Base(Base):\n    w: int\n",
        # The class body runs when the function is called, below the import.
        "def build():\n"
        + textwrap.indent(_MID, "    ")
        + "    return Mid\n\nfrom a import Base\n\nMid = build()\n",
    ],
)
def test_a_base_taken_before_the_class_depends_on_the_import_order(tmp_path, b):
    report = _redeclared(tmp_path, "from b import Mid", b)

    assert list(_schema(report)["properties"]) == ["z"]
    assert _not_inferred(report) == ["Base"]


def test_a_cycle_that_does_not_run_the_class_keeps_the_last_base(tmp_path):
    # d.py imports only a.py, so b.py first runs after both declarations.
    report = _redeclared(tmp_path, "import d", after="import b\n")

    assert list(_schema(report)["properties"]) == ["y", "z"]
    assert report["not_inferred"] == []


def test_a_base_declared_beside_the_class_is_not_the_imported_one(tmp_path):
    inner = "class Base(BaseModel):\n    w: int\n\n" + _MID
    b = f"{_HEADER}from a import Base\n\ndef build():\n" + textwrap.indent(
        inner, "    "
    )

    report = _redeclared(tmp_path, "import b", b)

    assert list(_schema(report)["properties"]) == ["w", "z"]
    assert report["not_inferred"] == []


def test_a_large_import_cycle_with_a_redeclared_base_is_read_quickly(tmp_path):
    between = _MODEL.format("x") + "import m0\n\n" + _MODEL.format("y")
    files = {"a.py": _HEADER + between}
    for n in range(800):
        classes = "".join(f"class K{k}(Base):\n    f: int\n\n" for k in range(5))
        files[f"m{n}.py"] = f"import m{(n + 1) % 800}\nfrom a import Base\n\n{classes}"
    _files(tmp_path, files)
    started = time.monotonic()

    build_report(tmp_path, "m0.py:K0")

    assert time.monotonic() - started < 5


def _twice(between):
    return _HEADER + _MODEL.format("x") + between + "\n\n" + _MODEL.format("y")


_TRY = "try:\n    {}\nexcept ImportError:\n    pass"
_ORDER = "which declaration is imported depends on which file runs first"


@pytest.mark.parametrize(
    ("files", "base"),
    [
        # `import *`, in a block and through a third file
        ({"b.py": _TRY.format("from a import *") + f"\n\n{_MID}"}, "Base"),
        (
            {"b.py": f"from c import *\n\n{_MID}", "c.py": "from a import *\n"},
            "Base",
        ),
        # the first declaration comes through `import *`
        (
            {
                "a.py": f"{_HEADER}from base import *\n\nimport b\n\n"
                + _MODEL.format("y"),
                "b.py": f"from a import Base\n\n{_MID}",
                "base.py": _HEADER + _MODEL.format("x"),
            },
            "Base",
        ),
        # the module is imported, not the class
        ({"b.py": "import a\n\n" + _MID.replace("Base", "a.Base")}, "a.Base"),
        ({"b.py": "import a as m\n\n" + _MID.replace("Base", "m.Base")}, "m.Base"),
        # a third file passes the base on, also under another name
        (
            {"b.py": f"from c import Base\n\n{_MID}", "c.py": "from a import Base\n"},
            "Base",
        ),
        (
            {
                "b.py": "from c import Other\n\n" + _MID.replace("Base", "Other"),
                "c.py": "from a import Base as Other\n",
            },
            "Other",
        ),
        # the import stands in a block
        (
            {
                "a.py": _twice(_TRY.format("from b import Mid")),
                "b.py": f"from a import Base\n\n{_MID}",
            },
            "Base",
        ),
        # the class is nested in another, and the name is bound again below
        (
            {
                "b.py": f"{_HEADER}from a import Base\n\nclass Outer:\n"
                + textwrap.indent(_MID, "    ")
                + "\nclass Base(Base):\n    w: int\n"
            },
            "Base",
        ),
    ],
)
def test_a_base_from_a_file_still_loading_is_not_inferred(tmp_path, files, base):
    _files(tmp_path, {"a.py": _twice("import b"), **files})

    report = build_report(tmp_path, "b.py:Mid")

    assert list(_schema(report)["properties"]) == ["z"]
    assert _reasons(report) == [(base, _ORDER)]


@pytest.mark.parametrize("line", ["from sub.util import helper", "import sub.util"])
def test_an_import_that_runs_the_class_through_a_package_counts(tmp_path, line):
    files = {
        "a.py": _twice(line),
        "sub/__init__.py": "from .b import Mid\n",
        "sub/util.py": "helper = 1\n",
        "sub/b.py": f"from a import Base\n\n{_MID}",
    }

    report = build_report(_files(tmp_path, files), "sub/b.py:Mid")

    assert list(_schema(report)["properties"]) == ["z"]
    assert _reasons(report) == [("Base", _ORDER)]


@pytest.mark.parametrize(
    ("line", "name"),
    [("from a import Base", "Base"), ("import a", "a.Base")],
)
def test_a_field_typed_from_a_file_still_loading_is_not_inferred(tmp_path, line, name):
    files = {
        "a.py": _twice("import b"),
        "b.py": f"{_HEADER}{line}\n\nclass Mid(BaseModel):\n    z: int\n    f: {name}\n",
    }

    report = build_report(_files(tmp_path, files), "b.py:Mid")

    assert "f" not in _schema(report)["properties"]
    assert _reasons(report) == [(name, _ORDER)]


@pytest.mark.parametrize(
    ("files", "target"),
    [
        # Nothing runs b.py between the declarations.
        ({"a.py": _twice("import json")}, "b.py:Mid"),
        (
            {
                "a.py": _twice(
                    "from typing import TYPE_CHECKING\n\n"
                    "if TYPE_CHECKING:\n    import b"
                )
            },
            "b.py:Mid",
        ),
        # The package started before p/a.py, so importing p.util runs only that.
        (
            {
                "p/__init__.py": "from .b import Mid\n",
                "p/a.py": _twice("import p.util"),
                "p/util.py": "",
                "p/b.py": f"from p.a import Base\n\n{_MID}",
            },
            "p/b.py:Mid",
        ),
    ],
)
def test_a_base_whose_file_has_finished_is_the_last_one(tmp_path, files, target):
    b = "import a\n\n" + _MID.replace("Base", "a.Base")
    _files(tmp_path, {"b.py": b, **files})

    report = build_report(tmp_path, target)

    assert list(_schema(report)["properties"]) == ["y", "z"]
    assert report["not_inferred"] == []


@pytest.mark.parametrize(
    ("line", "name"),
    [("import a", "a.Base"), ("from a import Base as Old", "Old")],
)
def test_a_name_that_comes_back_to_its_own_file_is_not_inferred(tmp_path, line, name):
    files = {
        "a.py": "from b import Base\n",
        "b.py": _twice(line) + _MID.replace("Base", name),
    }

    report = build_report(_files(tmp_path, files), "b.py:Mid")

    assert list(_schema(report)["properties"]) == ["z"]
    assert _reasons(report) == [(name, _ORDER)]


def test_a_field_typed_by_a_name_that_comes_back_is_not_inferred(tmp_path):
    files = {
        "a.py": "from b import Base\n",
        "b.py": _twice("import a")
        + "class Mid(BaseModel):\n    z: int\n    f: a.Base\n",
    }

    report = build_report(_files(tmp_path, files), "b.py:Mid")

    assert list(_schema(report)["properties"]) == ["z"]
    assert _reasons(report) == [("a.Base", _ORDER)]


def test_a_name_passed_back_through_the_declaring_file_is_not_inferred(tmp_path):
    files = {
        "a.py": _twice("from c import Other"),
        "b.py": "from a import Other\n\n" + _MID.replace("Base", "Other"),
        "c.py": "from a import Base as Other\n",
    }

    report = build_report(_files(tmp_path, files), "b.py:Mid")

    assert list(_schema(report)["properties"]) == ["z"]
    assert _reasons(report) == [("Other", _ORDER)]


@pytest.mark.parametrize(
    "files",
    [
        # passed on by another file, with no cycle
        {"a.py": "from c import Base\n", "c.py": _twice("import json")},
        # passed out and back, declared once
        {
            "a.py": "from b import Base\n",
            "b.py": _HEADER
            + _MODEL.format("y")
            + "from a import Base as Old\n\n"
            + _MID.replace("Base", "Old"),
        },
        # the file's own declaration, after an import of the same name
        {
            "a.py": _twice("import b"),
            "b.py": "from a import Base\n\n" + _HEADER + _MODEL.format("y") + _MID,
        },
        # a class declared inside a function, beside an import of the same name
        {
            "a.py": _twice("import b"),
            "b.py": "from a import Base\n\ndef make():\n"
            + textwrap.indent(_HEADER + _MODEL.format("y") + _MID, "    "),
        },
    ],
)
def test_an_ordinary_re_export_is_still_inferred(tmp_path, files):
    _files(tmp_path, {"b.py": f"from a import Base\n\n{_MID}", **files})

    report = build_report(tmp_path, "b.py:Mid")

    assert list(_schema(report)["properties"]) == ["y", "z"]
    assert report["not_inferred"] == []


@pytest.mark.parametrize(
    "first",
    [
        "from .Reply import Reply",
        "from p.Reply import Reply",
        "from . import fast\n    from .fast import *",
    ],
)
def test_a_package_that_imports_a_missing_module_of_the_same_name_ends(tmp_path, first):
    files = {
        "p/__init__.py": f"try:\n    {first}\n"
        "except ImportError:\n    from .slow import Reply\n",
        "p/slow.py": _HEADER + "class Reply(BaseModel):\n    x: int\n",
        "b.py": "from p import Reply\n\nclass Mid(Reply):\n    z: int\n",
    }
    code = (
        "import json, pathlib, sys\n"
        "from llm_preflight.contract_draft import build_report\n"
        "print(json.dumps(build_report(pathlib.Path(sys.argv[1]), 'b.py:Mid')))\n"
    )

    # A child process, so that a walk that never ends fails instead of hanging.
    done = subprocess.run(
        [sys.executable, "-c", code, str(_files(tmp_path, files))],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )

    report = json.loads(done.stdout)
    assert list(_schema(report)["properties"]) == ["x", "z"]
    assert report["not_inferred"] == []


def test_a_chain_of_classes_in_a_star_import_ring_is_read_quickly(tmp_path):
    files = {"a.py": _twice("import m0")}
    for n in range(800):
        base = f"K{n + 1}" if n < 799 else "Base"
        files[f"m{n}.py"] = (
            f"from m{(n + 1) % 800} import *\nfrom m{(n + 7) % 800} import *\n"
            f"from a import *\n\nclass K{n}({base}):\n    f{n}: int\n"
        )
    _files(tmp_path, files)
    started = time.monotonic()

    report = build_report(tmp_path, "m0.py:K0")

    assert time.monotonic() - started < 5
    assert _reasons(report) == [("Base", _ORDER)]


_TYPED = "class Mid(BaseModel):\n    z: int\n    f: Base\n"
_LISTED = "its imports lead to more than one class of this name"


@pytest.mark.parametrize("use", [_MID, _TYPED])
@pytest.mark.parametrize(
    "line",
    [
        "from a import Base",
        "from a import *",
        # The `import *` of a file without the name changes nothing.
        "from a import Base\nfrom empty import *",
        # An import that runs last wins over one that may not run.
        _TRY.format("from c import Base") + "\nfrom a import Base",
    ],
)
def test_a_class_imported_below_a_declaration_is_the_one_meant(tmp_path, line, use):
    files = {
        "a.py": _HEADER + _MODEL.format("x"),
        "c.py": _HEADER + _MODEL.format("y"),
        "empty.py": "",
        "b.py": f"{_OWN}{line}\n\n{use}",
    }

    report = build_report(_files(tmp_path, files), "b.py:Mid")

    assert _from_base(report) == ["x"]
    assert report["not_inferred"] == []


@pytest.mark.parametrize("line", ["from b import Base", "from b import *", "import b"])
def test_a_later_import_counts_for_a_file_that_takes_the_name(tmp_path, line):
    files = {
        "a.py": _HEADER + _MODEL.format("x"),
        "b.py": f"{_OWN}from a import Base\n",
        "d.py": f"{line}\n\n"
        + _MID.replace("Base", "b.Base" if line[0] == "i" else "Base"),
    }

    report = build_report(_files(tmp_path, files), "d.py:Mid")

    assert _from_base(report) == ["x"]
    assert report["not_inferred"] == []


@pytest.mark.parametrize("use", [_MID, _TYPED])
@pytest.mark.parametrize(
    ("a", "b"),
    [
        # The import may not run.
        ("", _OWN + _TRY.format("from a import Base") + "\n\n{}"),
        ("", _OWN + "if DEBUG:\n    from a import Base\n\n{}"),
        # It comes from a file that was not read, and may not run.
        ("", _OWN + _TRY.format("from missing import Base") + "\n\n{}"),
        # The files import each other.
        ("import b\n", _OWN + "from a import Base\n\n{}"),
        ("from b import *\n", _OWN + "from a import Base\n\n{}"),
        ("from b import *\n", _OWN + "from a import *\n\n{}"),
    ],
)
def test_an_import_that_may_replace_a_declaration_is_not_inferred(tmp_path, a, b, use):
    files = {"a.py": _HEADER + _MODEL.format("x") + a, "b.py": b.format(use)}

    report = build_report(_files(tmp_path, files), "b.py:Mid")

    assert list(_schema(report)["properties"]) == ["z"]
    assert _reasons(report) == [("Base", _LISTED)]


@pytest.mark.parametrize(
    "line",
    [
        "if DEBUG: from a import Base",
        "try: from a import Base\nexcept ImportError:\n    pass",
    ],
)
def test_an_import_on_the_line_of_its_block_may_not_run(tmp_path, line):
    files = {"a.py": _HEADER + _MODEL.format("x"), "b.py": f"{_OWN}{line}\n\n{_MID}"}

    report = build_report(_files(tmp_path, files), "b.py:Mid")

    assert list(_schema(report)["properties"]) == ["z"]
    assert _reasons(report) == [("Base", _LISTED)]


@pytest.mark.parametrize("above", [False, True])
@pytest.mark.parametrize(
    ("name", "listed"), [("_Base", ""), ("Base", '__all__ = ["Other"]\n')]
)
def test_a_star_import_that_does_not_hand_on_a_name_keeps_the_own_class(
    tmp_path, name, listed, above
):
    own = f"class {name}(BaseModel):\n    own: int\n"
    use = (_TYPED if above else _MID).replace("Base\n", f"{name}\n")
    use = use.replace("(Base)", f"({name})")
    b = (
        f"{_HEADER}from a import *\n\n{use}\n{own}"
        if above
        else f"{_HEADER}{own}\nfrom a import *\n\n{use}"
    )
    a = _HEADER + listed + _MODEL.format("x").replace("class Base", f"class {name}")

    report = build_report(_files(tmp_path, {"a.py": a, "b.py": b}), "b.py:Mid")

    assert _from_base(report) == ["own"]
    assert report["not_inferred"] == []


@pytest.mark.parametrize(
    "a",
    [
        '__all__ = ["Base"]\n' + _MODEL.format("x"),
        '__all__ = ("Other", "Base")\n' + _MODEL.format("x"),
    ],
)
def test_a_star_import_of_a_listed_name_replaces_the_declaration(tmp_path, a):
    files = {"a.py": _HEADER + a, "b.py": f"{_OWN}from a import *\n\n{_MID}"}

    report = build_report(_files(tmp_path, files), "b.py:Mid")

    assert _from_base(report) == ["x"]
    assert report["not_inferred"] == []


@pytest.mark.parametrize(
    "a",
    [
        "__all__ = []\n__all__ += NAMES\n" + _MODEL.format("x"),
        '__all__ = ["Other"]\n__all__.append("Base")\n' + _MODEL.format("x"),
        "from c import __all__\n" + _MODEL.format("x"),
        # passed on from a file that may hold it back
        "from c import *\n",
    ],
)
def test_a_star_import_that_may_not_hand_on_a_name_is_not_inferred(tmp_path, a):
    files = {
        "a.py": _HEADER + a,
        "c.py": _HEADER + '__all__ = ["Base"]\n' + _MODEL.format("y"),
        "b.py": f"{_OWN}from a import *\n\n{_MID}",
    }

    report = build_report(_files(tmp_path, files), "b.py:Mid")

    assert list(_schema(report)["properties"]) == ["z"]
    assert _reasons(report) == [("Base", _LISTED)]


@pytest.mark.parametrize(
    "a",
    [
        # The class stands in a block, so `import *` may bring nothing.
        "if DEBUG:\n" + textwrap.indent(_MODEL.format("x"), "    "),
        # The name is set by assignment.
        "class Other(BaseModel):\n    x: int\n\nBase = Other\n",
    ],
)
def test_a_star_import_that_may_bring_another_thing_is_not_inferred(tmp_path, a):
    files = {"a.py": _HEADER + a, "b.py": f"{_OWN}from a import *\n\n{_MID}"}

    report = build_report(_files(tmp_path, files), "b.py:Mid")

    assert list(_schema(report)["properties"]) == ["z"]
    assert _reasons(report) == [("Base", _LISTED)]


@pytest.mark.parametrize(
    ("init", "b"),
    [
        # The package has not run its own `Base` yet, or has: p/b.py cannot tell.
        ("from .b import Mid\n" + _OWN, f"{_OWN}from . import *\n\n{_MID}"),
        # The package hands p/b.py its own class back.
        (
            _MODEL.format("x") + "from .b import Base\n",
            f"{_OWN}from . import *\n\n{_MID}",
        ),
    ],
)
def test_a_package_that_imports_its_module_back_is_not_inferred(tmp_path, init, b):
    files = {"p/__init__.py": _HEADER + init, "p/b.py": b}

    report = build_report(_files(tmp_path, files), "p/b.py:Mid")

    assert list(_schema(report)["properties"]) == ["z"]
    assert _reasons(report) == [("Base", _LISTED)]


@pytest.mark.parametrize("line", ["from c import Base", "from c import *"])
def test_a_star_import_below_a_named_import_counts_in_the_file_passed_through(
    tmp_path, line
):
    files = {
        "a.py": _HEADER + _MODEL.format("x"),
        "x.py": _HEADER + _MODEL.format("y"),
        "c.py": "from x import Base\nfrom a import *\n",
        "b.py": f"{_OWN}{line}\n\n{_MID}",
    }

    report = build_report(_files(tmp_path, files), "b.py:Mid")

    assert list(_schema(report)["properties"]) == ["z"]
    assert _reasons(report) == [("Base", _LISTED)]


@pytest.mark.parametrize(
    "c",
    [
        "from a import *\nfrom x import Base\n",
        "from a import *; from x import Base\n",
        # `a` does not hand the name on
        "from x import Base\nfrom empty import *\n",
    ],
)
def test_a_named_import_below_a_star_import_wins_in_the_file_passed_through(
    tmp_path, c
):
    files = {
        "a.py": _HEADER + _MODEL.format("y"),
        "x.py": _HEADER + _MODEL.format("x"),
        "empty.py": "",
        "c.py": c,
        "b.py": f"{_OWN}from c import Base\n\n{_MID}",
    }

    report = build_report(_files(tmp_path, files), "b.py:Mid")

    assert _from_base(report) == ["x"]
    assert report["not_inferred"] == []


@pytest.mark.parametrize("use", [_MID, _TYPED])
@pytest.mark.parametrize(
    "c",
    [
        "try:\n    from a import *\nexcept ImportError:\n    from x import Base\n",
        "FLAG = True\nif FLAG:\n    from a import *\nelse:\n    from x import Base\n",
        "DEBUG = False\nfrom a import *\nif DEBUG:\n    from x import Base\n",
    ],
)
def test_a_named_import_that_may_not_run_does_not_replace_a_star_import(
    tmp_path, c, use
):
    files = {
        "a.py": _HEADER + _MODEL.format("x"),
        "x.py": _HEADER + _MODEL.format("y"),
        "c.py": c,
        "b.py": f"{_OWN}from c import Base\n\n{use}",
    }

    report = build_report(_files(tmp_path, files), "b.py:Mid")

    assert list(_schema(report)["properties"]) == ["z"]
    assert _reasons(report) == [("Base", _LISTED)]


@pytest.mark.parametrize("line", ["from c import Base", "from c import *"])
def test_a_declared_name_read_back_through_an_import_cycle_is_not_inferred(
    tmp_path, line
):
    b = _HEADER + _MODEL.format("own1") + "import c\n\n" + _MODEL.format("own2")
    files = {"b.py": f"{b}{line}\n\n{_MID}", "c.py": "from b import Base\n"}

    report = build_report(_files(tmp_path, files), "b.py:Mid")

    assert list(_schema(report)["properties"]) == ["z"]
    assert _not_inferred(report) == ["Base"]


@pytest.mark.parametrize(
    "line",
    [
        "from a import Base; from x import Base",
        "from a import *; from x import Base",
        "from a import Base; from x import *",
        "from a import *; from x import *",
    ],
)
def test_the_later_of_two_imports_on_one_line_is_the_one_meant(tmp_path, line):
    files = {
        "a.py": _HEADER + _MODEL.format("y"),
        "x.py": _HEADER + _MODEL.format("x"),
        "b.py": f"{_OWN}{line}\n\n{_MID}",
    }

    report = build_report(_files(tmp_path, files), "b.py:Mid")

    assert _from_base(report) == ["x"]
    assert report["not_inferred"] == []


@pytest.mark.parametrize("empty", ["__all__ = []\n", "__all__ = ()\n"])
def test_an_empty_all_hands_nothing_on(tmp_path, empty):
    files = {
        "a.py": _HEADER + empty + _MODEL.format("x"),
        "b.py": f"{_OWN}from a import *\n\n{_MID}",
    }

    report = build_report(_files(tmp_path, files), "b.py:Mid")

    assert _from_base(report) == ["own"]
    assert report["not_inferred"] == []


@pytest.mark.parametrize("reached", [False, True])
def test_a_later_import_in_a_project_of_like_named_modules_is_read_quickly(
    tmp_path, reached
):
    apps = 1500
    files = {"a.py": _HEADER + _MODEL.format("x")}
    for n in range(apps):
        files[f"app{n}/models.py"] = f"class M{n}:\n    pass\n"
        files[f"app{n}/views.py"] = "".join(
            f"from app{m % apps}.models import M{m % apps}\n" for m in range(n, n + 20)
        )
    every = "".join(f"import app{n}.views\n" for n in range(apps) if reached)
    files["b.py"] = f"{every}{_OWN}from a import Base\n\n{_MID}"
    _files(tmp_path, files)
    started = time.monotonic()

    report = build_report(tmp_path, "b.py:Mid")

    assert time.monotonic() - started < 5
    assert _from_base(report) == ["x"]


@pytest.mark.parametrize("use", [_MID, _TYPED])
@pytest.mark.parametrize("line", ["from c import Base", "from c import *"])
def test_a_named_import_from_a_file_still_loading_keeps_the_star_import(
    tmp_path, line, use
):
    files = {
        "a.py": _HEADER + _MODEL.format("x"),
        "c.py": "from a import *\nfrom b import Base\n",
        "b.py": f"{_OWN}{line}\n\n{use}",
    }

    report = build_report(_files(tmp_path, files), "b.py:Mid")

    assert list(_schema(report)["properties"]) == ["z"]
    assert _not_inferred(report) == ["Base"]


@pytest.mark.parametrize(
    ("d", "base"),
    [
        ("from b import Base\n", "Base"),
        ("from b import *\n", "Base"),
        ("import b\n", "b.Base"),
        ("from e import Base\n", "Base"),
    ],
)
def test_a_name_passed_on_from_an_import_cycle_is_not_inferred(tmp_path, d, base):
    b = _HEADER + _MODEL.format("own1") + "import c\n\n" + _MODEL.format("own2")
    files = {
        "b.py": f"{b}from c import Base\n",
        "c.py": "from b import Base\n",
        "e.py": "from b import Base\n",
        "d.py": f"{_HEADER}{d}\n\n{_MID.replace('Base', base)}",
    }

    report = build_report(_files(tmp_path, files), "d.py:Mid")

    assert list(_schema(report)["properties"]) == ["z"]
    assert _not_inferred(report) == [base]


@pytest.mark.parametrize(
    "listed", ["__all__ = []\n", '__all__ = ["Other"]\nOther = 1\n']
)
def test_an_all_set_after_the_cycle_starts_is_not_certain(tmp_path, listed):
    files = {
        "a.py": _HEADER + _MODEL.format("x") + "import b\n\n" + listed,
        "b.py": f"{_OWN}from a import *\n\n{_MID}",
    }

    report = build_report(_files(tmp_path, files), "b.py:Mid")

    assert list(_schema(report)["properties"]) == ["z"]
    assert _not_inferred(report) == ["Base"]


def test_a_very_long_module_name_does_not_cost_a_table_for_each_part(tmp_path):
    files = {f"m{n}.py": "" for n in range(1000)}
    files["a.py"] = _HEADER + _MODEL.format("x")
    files["b.py"] = (
        f"import {'.'.join(['p'] * 1000)}\n{_OWN}from a import Base\n\n{_MID}"
    )
    _files(tmp_path, files)
    tracemalloc.start()

    report = build_report(tmp_path, "b.py:Mid")

    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert peak < 80_000_000
    assert _from_base(report) == ["x"]


@pytest.mark.parametrize(
    ("line", "read"),
    [
        ("from b import Base; from d import Base", "from a import Base"),
        ("from b import Base; from d import *", "from a import Base"),
        ("from b import *; from d import *", "from a import *"),
        ("import b; from d import Base", "from a import Base"),
        ("import b; from d import *", "from a import Base"),
    ],
)
def test_a_cycle_started_on_the_line_of_a_later_import_is_not_inferred(
    tmp_path, line, read
):
    files = {
        "a.py": _HEADER + _MODEL.format("own") + f"{line}\n",
        "d.py": _HEADER + _MODEL.format("x"),
        "b.py": f"{_HEADER}{read}\n\n{_MID}",
    }

    report = build_report(_files(tmp_path, files), "b.py:Mid")

    assert list(_schema(report)["properties"]) == ["z"]
    assert _not_inferred(report) == ["Base"]


def test_a_later_import_that_was_not_read_is_not_inferred(tmp_path):
    root = _files(tmp_path, {"b.py": f"{_OWN}from missing import Base\n\n{_TYPED}"})

    report = build_report(root, "b.py:Mid")

    assert list(_schema(report)["properties"]) == ["z"]
    assert _not_inferred(report) == ["Base"]


def test_a_class_in_a_function_may_read_the_later_import(tmp_path):
    inner = "def make():\n" + textwrap.indent(_MID, "    ")
    files = {
        "a.py": _HEADER + _MODEL.format("x"),
        "b.py": f"{_OWN}{inner}\nfrom a import Base\n",
    }

    report = build_report(_files(tmp_path, files), "b.py:Mid")

    assert list(_schema(report)["properties"]) == ["z"]
    assert _reasons(report) == [("Base", _LISTED)]


@pytest.mark.parametrize("use", [_MID, _TYPED])
@pytest.mark.parametrize("cycle", ["", "import b\n"])
@pytest.mark.parametrize(
    "b",
    [
        # between the declaration and the import
        _OWN + "{}\nfrom a import Base\n",
        _OWN + "{}\nfrom a import *\n",
        # declared again below the import
        _HEADER
        + _MODEL.format("old")
        + "from a import Base\n\n"
        + _MODEL.format("own")
        + "{}",
        # an import inside a function, or for a type checker only
        _OWN + "def later():\n    from a import Base\n\n{}",
        _OWN + "if TYPE_CHECKING:\n    from a import Base\n\n{}",
    ],
)
def test_a_declared_class_still_wins_where_no_import_replaces_it(
    tmp_path, b, cycle, use
):
    files = {"a.py": _HEADER + _MODEL.format("x") + cycle, "b.py": b.format(use)}

    report = build_report(_files(tmp_path, files), "b.py:Mid")

    assert _from_base(report) == ["own"]
    assert report["not_inferred"] == []


@pytest.mark.parametrize(
    "line", ["from a import *", "from empty import *\nfrom a import *"]
)
def test_a_field_takes_the_star_import_above_it_not_the_class_below(tmp_path, line):
    files = {
        "a.py": _HEADER + _MODEL.format("x"),
        "empty.py": "",
        "b.py": f"{_HEADER}{line}\n\n{_TYPED}\n" + _MODEL.format("own"),
    }

    report = build_report(_files(tmp_path, files), "b.py:Mid")

    assert _from_base(report) == ["x"]
    assert report["not_inferred"] == []


def test_a_field_keeps_the_class_below_when_no_star_import_has_it(tmp_path):
    b = f"{_HEADER}from empty import *\n\n{_TYPED}\n" + _MODEL.format("own")

    report = build_report(_files(tmp_path, {"empty.py": "", "b.py": b}), "b.py:Mid")

    assert _from_base(report) == ["own"]
    assert report["not_inferred"] == []


@pytest.mark.parametrize(
    ("line", "found"),
    [("from a import Base", ["x"]), (_TRY.format("from a import Base"), None)],
)
def test_a_call_site_takes_the_class_imported_below_a_declaration(
    tmp_path, line, found
):
    files = {
        "a.py": _HEADER + _MODEL.format("x"),
        "b.py": f"{_OWN}{line}\n\nclient.parse(response_format=Base)\n",
    }

    report = build_report(_files(tmp_path, files))

    assert report["ok"] is (found is not None)
    if found:
        assert list(_schema(report)["properties"]) == found
    else:
        assert {item["file"] for item in report["candidates"]} == {"a.py", "b.py"}


@pytest.mark.parametrize(
    ("m", "listed"),
    [
        (
            "{own}from m{next} import Base\n\nclass K{n}(Base):\n    z: int\n",
            ["Base"],
        ),
        (
            "{own}from m{next} import *\nfrom a import *\n\nclass K{n}(Base):\n    z: int\n",
            ["Base"],
        ),
        # The `import *` lines stand below the class.
        (
            "{own}class K{n}({base}):\n    z: int\n\nfrom m{next} import *\nfrom a import *\n",
            [],
        ),
    ],
)
def test_a_ring_of_files_that_import_over_a_declaration_is_read_quickly(
    tmp_path, m, listed
):
    files = {"a.py": _OWN + "import m0\n"}
    for n in range(800):
        files[f"m{n}.py"] = m.format(
            own=_OWN, n=n, next=(n + 1) % 800, base=f"K{n + 1}" if n < 799 else "Base"
        )
    _files(tmp_path, files)
    started = time.monotonic()

    report = build_report(tmp_path, "m0.py:K0")

    assert time.monotonic() - started < 5
    assert _not_inferred(report) == listed


_PYDANTIC = "from pydantic import BaseModel\n\n"
_V1 = _PYDANTIC + "class Reply(BaseModel):\n    old: str\n"
_V2 = _PYDANTIC + "class Reply(BaseModel):\n    new: str\n"


def _parses(function: str, imported: str, name: str = "Reply") -> str:
    return (
        f"def {function}(text):\n    {imported}\n"
        f"    return {name}.model_validate_json(text)\n\n"
    )


def _listed(report):
    return sorted(f"{item['file']}:{item['line']}" for item in report["candidates"])


def _reasons(report):
    return [(item["construct"], item["reason"]) for item in report["not_inferred"]]


_SEVERAL = "its imports lead to more than one class of this name"


def _versions(tmp_path: Path, app: str, extra: dict[str, str] | None = None) -> Path:
    return _files(
        tmp_path, {"v1.py": _V1, "v2.py": _V2, "app.py": app, **(extra or {})}
    )


@pytest.mark.parametrize(
    "app",
    [
        (
            "from v1 import Reply\nfrom v2 import Reply\n\n"
            "def read(text):\n    return Reply.model_validate_json(text)\n"
        ),
        _parses("one", "from v1 import Reply") + _parses("two", "from v2 import Reply"),
        (
            "import sys\n\nif sys.argv:\n    from v1 import Reply\n"
            "else:\n    from v2 import Reply\n\n"
            "def read(text):\n    return Reply.model_validate_json(text)\n"
        ),
        _parses("one", "import v1 as m", "m.Reply")
        + _parses("two", "import v2 as m", "m.Reply"),
        (
            "from pkg import Reply\n\n"
            "def read(text):\n    return Reply.model_validate_json(text)\n"
        ),
    ],
    ids=["one-file", "two-functions", "if-else", "module-alias", "package"],
)
def test_imports_of_one_name_that_lead_to_two_classes_draft_neither(tmp_path, app):
    root = _versions(
        tmp_path,
        app,
        {"pkg/__init__.py": "from v1 import Reply\nfrom v2 import Reply\n"},
    )

    report = build_report(root)

    assert report["ok"] is False
    assert report["config"] is None
    assert _listed(report) == ["v1.py:3", "v2.py:3"]
    assert "--target FILE:NAME" in report["todo"][0]
    assert contract_draft.exit_code(report) == 1


def test_a_target_keeps_the_list_shape_when_its_name_is_imported_twice(tmp_path):
    parse = "    return TypeAdapter(list[Reply]).validate_json(text)\n\n"
    header = "from pydantic import TypeAdapter\n\n"
    root = _versions(
        tmp_path,
        header
        + f"def one(text):\n    from v1 import Reply\n{parse}"
        + f"def two(text):\n    from v2 import Reply\n{parse}",
    )

    report = build_report(root, "v2.py:Reply")

    assert _schema(report)["type"] == "array"
    assert _schema(report)["items"]["required"] == ["new"]


_HOLDER = "class Holder(BaseModel):\n    item: Status\n"
_STATUS = "from enum import Enum\n\nclass Status(str, Enum):\n    {0} = '{0}'\n"


@pytest.mark.parametrize(
    "app",
    [
        "from s1 import Status\nfrom s2 import Status\n" + _PYDANTIC + _HOLDER,
        "from s1 import Status\n" + _PYDANTIC + _HOLDER + "\n"
        "def other():\n    from s2 import Status\n",
    ],
    ids=["one-file", "module-and-function"],
)
def test_a_field_type_two_imports_answer_is_not_inferred(tmp_path, app):
    root = _files(
        tmp_path,
        {"s1.py": _STATUS.format("a"), "s2.py": _STATUS.format("b"), "app.py": app},
    )

    report = build_report(root, "app.py:Holder")

    assert _reasons(report) == [("Status", _SEVERAL)]


def test_a_base_two_imports_answer_is_not_inferred(tmp_path):
    app = (
        "from v1 import Reply\nfrom v2 import Reply\n\n"
        "class Holder(Reply, BaseModel):\n    item: str\n"
    )
    root = _versions(tmp_path, _PYDANTIC + app)

    report = build_report(root, "app.py:Holder")

    assert _reasons(report) == [("Reply", _SEVERAL)]


def test_one_model_beside_a_class_of_no_known_kind_is_not_drafted(tmp_path):
    root = _versions(
        tmp_path,
        _parses("one", "from v1 import Reply") + _parses("two", "from v3 import Reply"),
        {"v3.py": "class Reply(Unread):\n    new: str\n"},
    )

    report = build_report(root)

    assert report["ok"] is False
    assert _listed(report) == ["v1.py:3"]
    assert "--target FILE:NAME" in report["todo"][0]


def _fallback(body: str, caught: str, handler: str, tail: str = "") -> str:
    return (
        f"try:\n{textwrap.indent(body, '    ')}\n"
        f"except {caught}:\n{textwrap.indent(handler, '    ')}\n{tail}\n"
        "def read(text):\n    return Reply.model_validate_json(text)\n"
    )


_FIRST = "from v1 import Reply"
_SECOND = "from v2 import Reply"


@pytest.mark.parametrize(
    "app",
    [
        _fallback(_FIRST, "ImportError", _SECOND),
        _fallback(_FIRST, "(ImportError, KeyError)", _SECOND),
        _fallback(_FIRST, "ModuleNotFoundError", _SECOND),
        (
            "try:\n    from v1 import Reply\nexcept ImportError:\n"
            "    try:\n        from v2 import Reply\n"
            "    except ImportError:\n        from v2 import Reply\n\n"
            "def read(text):\n    return Reply.model_validate_json(text)\n"
        ),
        _fallback("pass", "ImportError", _SECOND, f"else:\n    {_FIRST}\n"),
        _fallback("from gone import Reply", "ImportError", _FIRST),
        _fallback("from empty import Reply", "ImportError", _FIRST),
    ],
    ids=[
        "import-error",
        "tuple",
        "module-not-found",
        "nested",
        "else",
        "unread",
        "no-such-class",
    ],
)
def test_an_import_error_fallback_keeps_the_first_class(tmp_path, app):
    root = _versions(tmp_path, app, {"empty.py": "x = 1\n"})

    report = build_report(root)

    assert report["target"]["name"] == "Reply"
    assert list(_schema(report)["properties"]) == ["old"]


@pytest.mark.parametrize("second", ["v1", "again"])
def test_the_same_class_imported_twice_is_drafted(tmp_path, second):
    root = _versions(
        tmp_path,
        _parses("one", "from v1 import Reply")
        + _parses("two", f"from {second} import Reply"),
        {"again.py": "from v1 import Reply\n"},
    )

    report = build_report(root)

    assert list(_schema(report)["properties"]) == ["old"]


def test_one_import_repeated_in_many_functions_is_read_quickly(tmp_path):
    app = "".join(_parses(f"f{n}", "from v1 import Reply") for n in range(1000))
    root = _versions(tmp_path, app)
    started = time.monotonic()

    build_report(root)

    assert time.monotonic() - started < 5


def _outer(field: str) -> str:
    return (
        _PYDANTIC + f"class Outer:\n    class Reply(BaseModel):\n        {field}: str\n"
    )


_OTHER = (
    _PYDANTIC + "class Other(BaseModel):\n    z: str\n\n"
    "def other(text):\n    return Other.model_validate_json(text)\n\n"
)
_TWO_OUTERS = "from v1 import Outer\nfrom v2 import Outer\n"


def _outers(tmp_path: Path, app: str) -> Path:
    return _files(
        tmp_path, {"v1.py": _outer("old"), "v2.py": _outer("new"), "app.py": app}
    )


@pytest.mark.parametrize(
    ("others", "listed"),
    [("", ["v1.py:4", "v2.py:4"]), (_OTHER, ["app.py:5", "v1.py:4", "v2.py:4"])],
    ids=["alone", "beside-another-model"],
)
def test_a_class_nested_in_a_twice_imported_name_drafts_neither(
    tmp_path, others, listed
):
    parse = "def read(text):\n    return Outer.Reply.model_validate_json(text)\n"
    root = _outers(tmp_path, _TWO_OUTERS + others + parse)

    report = build_report(root)

    assert report["ok"] is False
    assert report["config"] is None
    assert _listed(report) == listed


def test_a_target_keeps_the_list_shape_of_a_nested_twice_imported_name(tmp_path):
    app = (
        _TWO_OUTERS + "from pydantic import TypeAdapter\n\n"
        "def read(text):\n"
        "    return TypeAdapter(list[Outer.Reply]).validate_json(text)\n"
    )

    report = build_report(_outers(tmp_path, app), "v1.py:Reply")

    assert _schema(report)["type"] == "array"


def test_a_field_typed_by_a_nested_twice_imported_name_is_not_inferred(tmp_path):
    app = _TWO_OUTERS + _PYDANTIC + "class Holder(BaseModel):\n    r: Outer.Reply\n"

    report = build_report(_outers(tmp_path, app), "app.py:Holder")

    assert _reasons(report) == [("Outer.Reply", _SEVERAL)]


_TWO_REPLIES = "from v1 import Reply\nfrom v2 import Reply\n\n"
_SUB = "class Sub(Reply):\n    own: str\n\n"
_PARSE_SUB = "def read(text):\n    return Sub.model_validate_json(text)\n"


def test_a_class_on_a_twice_imported_base_can_be_targeted(tmp_path):
    root = _versions(tmp_path, _TWO_REPLIES + _SUB)

    report = build_report(root, "app.py:Sub")

    assert list(_schema(report)["properties"]) == ["own"]
    assert _reasons(report) == [("Reply", _SEVERAL)]


def test_a_call_site_on_a_twice_imported_base_is_drafted_without_it(tmp_path):
    root = _versions(tmp_path, _TWO_REPLIES + _SUB + _PARSE_SUB)

    report = build_report(root)

    assert report["target"]["name"] == "Sub"
    assert list(_schema(report)["properties"]) == ["own"]
    assert _reasons(report) == [("Reply", _SEVERAL)]


def test_a_class_on_a_twice_imported_base_is_not_skipped(tmp_path):
    root = _versions(tmp_path, _TWO_REPLIES + _OTHER + _SUB + _PARSE_SUB)

    report = build_report(root)

    assert report["ok"] is False
    assert [item["name"] for item in report["candidates"]] == ["Other", "Sub"]


@pytest.mark.parametrize("others", ["", _OTHER], ids=["alone", "beside-another-model"])
@pytest.mark.parametrize("order", [("v1", "v3"), ("v3", "v1")], ids=["13", "31"])
def test_a_base_that_may_not_be_a_model_is_not_drafted_for_the_user(
    tmp_path, order, others
):
    imports = "".join(f"from {module} import Reply\n" for module in order)
    below = "class Below(Sub):\n    more: str\n\n"
    parse = "def read(text):\n    return Below.model_validate_json(text)\n"
    root = _versions(
        tmp_path,
        imports + others + _SUB + below + parse,
        {"v3.py": "class Reply(Unread):\n    new: str\n"},
    )

    report = build_report(root)

    assert report["ok"] is False
    assert report["config"] is None
    assert "Below" in [item["name"] for item in report["candidates"]]
    assert "--target FILE:NAME" in report["todo"][0]


def test_a_class_nested_in_a_twice_imported_base_is_not_skipped(tmp_path):
    app = (
        "from v1 import Outer\nfrom v2 import Outer\n\n"
        "class Mine(Outer):\n    pass\n\n"
        "def read(text):\n    return Mine.Reply.model_validate_json(text)\n"
    )

    report = build_report(_outers(tmp_path, app))

    assert report["ok"] is False
    assert _listed(report) == ["v1.py:4", "v2.py:4"]


def test_a_nested_class_is_found_up_a_long_chain_of_bases(tmp_path):
    chain = "".join(f"class C{n}(C{n - 1}):\n    pass\n" for n in range(1, 700))
    app = (
        _PYDANTIC
        + "class C0:\n    class Reply(BaseModel):\n        a: str\n"
        + chain
        + "def read(text):\n    return C699.Reply.model_validate_json(text)\n"
    )

    report = build_report(_files(tmp_path, {"app.py": app}))

    assert report["target"]["name"] == "Reply"


_STRIPPED = 'text.removeprefix("```json").removesuffix("```")'


def _parsing(function: str, module: str, reply: str = "text") -> str:
    return (
        f"def {function}(text):\n    from {module} import Reply\n"
        f"    return Reply.model_validate_json({reply})\n\n"
    )


def _listing(function: str, imported: str, name: str = "Reply") -> str:
    return (
        f"def {function}(text):\n    {imported}\n"
        f"    return TypeAdapter(list[{name}]).validate_json(text)\n\n"
    )


_ADAPTER = "from pydantic import TypeAdapter\n\n"


@pytest.mark.parametrize("target", ["v1.py:Reply", "v2.py:Reply"])
def test_a_target_drafts_when_ambiguous_call_sites_disagree_on_shape(tmp_path, target):
    app = _ADAPTER + _listing("one", "from v1 import Reply") + _parsing("two", "v2")
    root = _versions(tmp_path, app)

    report = build_report(root, target)

    assert report["ok"] is True
    assert _schema(report)["type"] == "object"


def test_a_call_site_of_one_class_sets_the_shape_over_ambiguous_ones(tmp_path):
    app = (
        _ADAPTER
        + _listing("first", "from v1 import Reply as First", "First")
        + _parsing("one", "v1")
        + _parsing("two", "v2")
    )

    report = build_report(_versions(tmp_path, app), "v1.py:Reply")

    assert _schema(report)["type"] == "array"


@pytest.mark.parametrize(
    ("first", "second", "consumer"),
    [
        (_STRIPPED, "text", None),
        ("text", _STRIPPED, None),
        (_STRIPPED, _STRIPPED, "fenced_ok"),
    ],
    ids=["first-strips", "second-strips", "both-strip"],
)
def test_a_target_takes_a_parser_only_when_ambiguous_call_sites_agree(
    tmp_path, first, second, consumer
):
    app = _parsing("one", "v1", first) + _parsing("two", "v2", second)

    report = build_report(_versions(tmp_path, app), "v2.py:Reply")

    assert report["ok"] is True
    assert report["consumer"]["value"] == consumer


_PARSE = "def read(text):\n    return Reply.model_validate_json(text)\n"


@pytest.mark.parametrize(
    ("imports", "listed"),
    [
        ("from v2 import Reply\nfrom v1 import *\n", ["v1.py:3", "v2.py:3"]),
        ("from v1 import Reply\nfrom lib import Reply\n", ["v1.py:3"]),
        ("from lib import Reply\nfrom v1 import *\n", ["v1.py:3"]),
        ("from v1 import Reply\nfrom empty import Reply\n", ["v1.py:3"]),
        (
            (
                "try:\n    from v1 import *\nexcept ImportError:\n"
                "    from v2 import Reply\n"
            ),
            ["v1.py:3", "v2.py:3"],
        ),
    ],
    ids=["star", "unread", "unread-and-star", "no-such-class", "star-first"],
)
def test_an_unread_or_star_import_is_another_meaning(tmp_path, imports, listed):
    root = _versions(tmp_path, imports + _PARSE, {"empty.py": "x = 1\n"})

    report = build_report(root)

    assert report["ok"] is False
    assert _listed(report) == listed
    assert "--target FILE:NAME" in report["todo"][0]


@pytest.mark.parametrize(
    "imports",
    [
        "from s1 import Status\nfrom lib import Status\n",
        "from s1 import Status\nfrom s2 import *\n",
    ],
    ids=["unread", "star"],
)
def test_a_field_type_with_an_unread_or_star_meaning_is_not_inferred(tmp_path, imports):
    root = _files(
        tmp_path,
        {
            "s1.py": _STATUS.format("a"),
            "s2.py": _STATUS.format("b"),
            "app.py": imports + _PYDANTIC + _HOLDER,
        },
    )

    report = build_report(root, "app.py:Holder")

    assert _reasons(report) == [("Status", _SEVERAL)]


def test_a_base_that_an_unread_import_may_mean_is_not_drafted(tmp_path):
    imports = "from v1 import Reply\nfrom lib import Reply\n\n"
    root = _versions(tmp_path, imports + _SUB + _PARSE_SUB)

    report = build_report(root)

    assert report["ok"] is False
    assert [item["name"] for item in report["candidates"]] == ["Sub"]


def test_a_nested_class_of_a_name_also_imported_unread_is_not_drafted(tmp_path):
    app = (
        "from v1 import Outer\nfrom lib import Outer\n\n"
        "def read(text):\n    return Outer.Reply.model_validate_json(text)\n"
    )

    report = build_report(_outers(tmp_path, app))

    assert report["ok"] is False
    assert _listed(report) == ["v1.py:4"]


@pytest.mark.parametrize(
    "imports",
    [
        "from v1 import *\nfrom v1 import Reply\n",
        "from typing import *\nfrom v1 import Reply\n",
        "from empty import *\nfrom v1 import Reply\n",
        "try:\n    from v1 import Reply\nexcept ImportError:\n    from v2 import *\n",
        (
            "try:\n    from v1 import Reply\nexcept ImportError:\n"
            "    from lib import Reply\n"
        ),
        "from v1 import Reply\nfrom back import Reply\n",
    ],
    ids=[
        "same-class",
        "unread-star",
        "star-without-it",
        "star-fallback",
        "unread-fallback",
        "import-cycle",
    ],
)
def test_one_class_behind_a_name_is_still_drafted(tmp_path, imports):
    root = _versions(
        tmp_path,
        imports + _PARSE,
        {"empty.py": "x = 1\n", "back.py": "from app import Reply\n"},
    )

    report = build_report(root)

    assert list(_schema(report)["properties"]) == ["old"]


def test_a_fallback_import_in_every_function_is_read_quickly(tmp_path):
    app = "".join(
        f"def f{n}(text):\n    try:\n        from v1 import Reply\n"
        "    except ImportError:\n        from v2 import Reply\n"
        "    return Reply.model_validate_json(text)\n\n"
        for n in range(2000)
    )
    root = _versions(tmp_path, app)
    started = time.monotonic()

    report = build_report(root)

    assert time.monotonic() - started < 5
    assert list(_schema(report)["properties"]) == ["old"]


_BARE_OUTER = "from lib import Base\n\nclass Outer(Base):\n    pass\n"
_PARSE_NESTED = "def read(text):\n    return Outer.Reply.model_validate_json(text)\n"


@pytest.mark.parametrize("through", ["direct", "base"])
def test_an_outer_that_shows_no_nested_class_is_another_meaning(tmp_path, through):
    files = {"v1.py": _outer("old"), "v2.py": _BARE_OUTER}
    app = _TWO_OUTERS + _PARSE_NESTED
    line = "v1.py:4"
    if through == "base":
        app = (
            _TWO_OUTERS
            + "class Mine(Outer):\n    pass\n\n"
            + _PARSE_NESTED.replace("Outer.", "Mine.")
        )
    root = _files(tmp_path, {**files, "app.py": app})

    report = build_report(root)

    assert report["ok"] is False
    assert _listed(report) == [line]
    assert "--target FILE:NAME" in report["todo"][0]


def test_a_field_of_an_outer_that_shows_no_nested_class_is_not_inferred(tmp_path):
    app = _TWO_OUTERS + _PYDANTIC + "class Holder(BaseModel):\n    r: Outer.Reply\n"
    root = _files(
        tmp_path, {"v1.py": _outer("old"), "v2.py": _BARE_OUTER, "app.py": app}
    )

    report = build_report(root, "app.py:Holder")

    assert _reasons(report) == [("Outer.Reply", _SEVERAL)]


@pytest.mark.parametrize("base", ["Mid", "Root"], ids=["chain", "direct"])
def test_outers_that_share_the_base_of_a_nested_class_draft_it(tmp_path, base):
    shared = (
        _outer("old").replace("class Outer:", "class Root:")
        + "\nclass Mid(Root):\n    pass\n"
    )
    outer = f"from shared import {base}\n\nclass Outer({base}):\n    pass\n"
    root = _files(
        tmp_path,
        {
            "shared.py": shared,
            "v1.py": outer,
            "v2.py": outer,
            "app.py": _TWO_OUTERS + _PARSE_NESTED,
        },
    )

    report = build_report(root)

    assert list(_schema(report)["properties"]) == ["old"]


_TWO_STARS = "from v1 import *\nfrom w import *\n"


@pytest.mark.parametrize(
    "starred",
    [
        "from lib import Reply\n",
        "Reply = None\n",
        "from v1 import Reply\nfrom lib import Reply\n",
    ],
    ids=["unread", "assigned", "read-then-unread"],
)
@pytest.mark.parametrize("others", ["", _OTHER], ids=["alone", "beside-another-model"])
def test_a_star_import_of_something_else_is_another_meaning(tmp_path, starred, others):
    root = _versions(tmp_path, _TWO_STARS + others + _PARSE, {"w.py": starred})

    report = build_report(root)

    assert report["ok"] is False
    assert "v1.py:3" in _listed(report)
    assert "--target FILE:NAME" in report["todo"][0]


def test_a_fallback_reached_through_a_star_keeps_its_one_class(tmp_path):
    compat = (
        "try:\n    from v1 import Reply\nexcept ImportError:\n"
        "    from lib import Reply\n"
    )
    root = _versions(tmp_path, "from w import *\n" + _PARSE, {"w.py": compat})

    report = build_report(root)

    assert list(_schema(report)["properties"]) == ["old"]
