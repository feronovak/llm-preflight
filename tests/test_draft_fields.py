"""Contract drafts must classify real replies correctly, including field presence."""

import json
from textwrap import dedent, indent

import pytest

from llm_preflight.contract_draft import build_report
from llm_preflight.contracts import check_contract, validation_evaluator
from llm_preflight.profiles import evaluate_response


def _draft(tmp_path, source):
    (tmp_path / "reply.py").write_text(dedent(source), encoding="utf-8")
    report = build_report(tmp_path, "reply.py:Reply")
    assert report["ok"], report["not_inferred"]
    assert check_contract(report["config"])["ok"]
    return report["config"]["prompts"][0]["validation"]


def _check_replies(validation, *, valid, invalid):
    evaluator = validation_evaluator(validation)
    for expected, examples in [(True, valid), (False, invalid)]:
        for response in examples:
            outcome = evaluate_response(json.dumps(response), evaluator)
            assert outcome["valid"] is expected, (response, outcome)


def test_typed_dict_keeps_underscore_keys(tmp_path):
    validation = _draft(
        tmp_path,
        """
        from typing import TypedDict

        class Base(TypedDict):
            _id: str

        class Reply(Base):
            ok: bool
    """,
    )
    _check_replies(
        validation,
        valid=[{"_id": "42", "ok": True}],
        invalid=[{"ok": True}, {"_id": 42, "ok": True}],
    )
    schema = validation["json_schema"]
    assert schema["properties"]["_id"] == {"type": "string"}
    assert "_id" in schema["required"]


def test_typed_dict_can_use_model_config_as_data(tmp_path):
    validation = _draft(
        tmp_path,
        """
        from typing import TypedDict

        class Reply(TypedDict, total=False):
            model_config: str
            _tag: int
            label: str
    """,
    )
    _check_replies(
        validation,
        valid=[{}, {"_tag": 1, "model_config": "text"}],
        invalid=[{"_tag": "wrong"}, {"model_config": 1}],
    )


@pytest.mark.parametrize(
    "annotation",
    [
        "Annotated[NotRequired[str], 'description']",
        "Annotated[Annotated[NotRequired[str], 'inner'], 'outer']",
        '"typing.Annotated[typing.NotRequired[str], 1]"',
    ],
)
def test_annotated_not_required_allows_omission_but_checks_value(tmp_path, annotation):
    validation = _draft(
        tmp_path,
        f"""
        import typing
        from typing import Annotated, NotRequired, TypedDict

        class Reply(TypedDict):
            title: str
            note: {annotation}
    """,
    )
    _check_replies(
        validation,
        valid=[{"title": "t"}, {"title": "t", "note": "n"}],
        invalid=[{"title": "t", "note": 42}, {"note": "n"}],
    )
    assert validation["json_schema"]["required"] == ["title"]


def test_annotated_required_overrides_total_false(tmp_path):
    validation = _draft(
        tmp_path,
        """
        from typing import Annotated, Required, TypedDict

        class Reply(TypedDict, total=False):
            title: Annotated[Required[str], 'description']
            note: str
    """,
    )
    _check_replies(validation, valid=[{"title": "t"}], invalid=[{}, {"title": 1}])
    assert validation["json_schema"]["required"] == ["title"]


@pytest.mark.parametrize(
    ("members", "values", "invalid"),
    [
        ('OPEN = "open"\nDONE: str = "done"', ["open", "done"], "other"),
        ("BAD: int = -1\nOK: int = 0", [-1, 0], 1),
        ('_ignore_ = "tmp"\ntmp: int = -1\nOK: int = 0', [0], -1),
        ("ONE: int = 1\nTWO: int = 2", [1, 2], 3),
        (
            '_ignore_: str = "tmp"\ntmp: str = "skip"\nOPEN: str = "open"\n__private: str = "private"\nhint: str',
            ["open"],
            "skip",
        ),
    ],
)
def test_enum_keeps_annotated_literal_members(tmp_path, members, values, invalid):
    body = indent(members, "    ")
    validation = _draft(
        tmp_path,
        "from enum import Enum\nfrom typing import TypedDict\n\n"
        f"class Status(Enum):\n{body}\n\n"
        "class Reply(TypedDict):\n    status: Status\n    title: str\n",
    )
    _check_replies(
        validation,
        valid=[{"title": "t", "status": value} for value in values],
        invalid=[{"title": "t", "status": invalid}, {"title": "t"}],
    )
    assert validation["json_schema"]["properties"]["status"]["enum"] == values


def test_dynamic_annotated_enum_member_prevents_partial_rule(tmp_path):
    (tmp_path / "reply.py").write_text(
        dedent("""
        from enum import Enum
        from typing import TypedDict

        class Status(Enum):
            OPEN = "open"
            DONE: str = compute_value()

        class Reply(TypedDict):
            status: Status
            title: str
    """),
        encoding="utf-8",
    )
    report = build_report(tmp_path, "reply.py:Reply")
    schema = report["config"]["prompts"][0]["validation"]["json_schema"]
    assert "status" not in schema["properties"]
    assert any(
        item["reason"] == "enum values are not literals"
        for item in report["not_inferred"]
    )


def test_typed_dict_uses_declaring_class_for_private_names(tmp_path):
    validation = _draft(
        tmp_path,
        """
        from typing import TypedDict

        class _Base(TypedDict):
            __id: str

        class Reply(_Base):
            __tag__: str
    """,
    )
    _check_replies(
        validation,
        valid=[{"_Base__id": "42", "__tag__": "label"}],
        invalid=[{"__id": "42", "__tag__": "label"}],
    )
