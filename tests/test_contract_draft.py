import ast
import gc
import json
import os
import shutil
import subprocess
import sys
import textwrap
import time
import tracemalloc
import warnings
import weakref
from pathlib import Path

import pytest

from llm_preflight import cli, contract_draft, draft_classes
from llm_preflight.config import load_config
from llm_preflight.contract_draft import build_report
from llm_preflight.contracts import check_contract, validate_output_schema

FIXTURES = Path(__file__).parent / "fixtures" / "contract_draft"
ROOT = Path(__file__).resolve().parent.parent
requires_git = pytest.mark.skipif(
    shutil.which("git") is None, reason="git is not installed"
)


def _app(tmp_path: Path, source: str, name: str = "app.py") -> Path:
    (tmp_path / name).write_text(textwrap.dedent(source), encoding="utf-8")
    return tmp_path


def _schema(report):
    return report["config"]["prompts"][0]["validation"]["json_schema"]


def _rules(report):
    return {rule["path"]: rule for rule in report["rules"]}


def test_pydantic_model_maps_to_json_schema_with_sources():
    report = build_report(FIXTURES / "pydantic_app")

    assert report["ok"] is True
    assert report["review_required"] is True
    assert report["target"]["name"] == "Ticket"
    assert report["target"]["selected_by"] == "call_site"
    assert _schema(report)["required"] == [
        "product",
        "priority",
        "kind",
        "score",
        "tags",
        "address",
    ]
    assert report["rules"]
    for rule in report["rules"]:
        file, _, line = rule["source"].rpartition(":")
        assert file.endswith(".py") and line.isdigit(), rule
    assert _rules(report)["$.product"]["source"] == "app.py:21"
    assert _rules(report)["$.address.city"]["source"] == "app.py:14"


def test_dataclass_and_typeddict_map_required_and_optional(tmp_path):
    root = _app(
        tmp_path,
        """
        from dataclasses import dataclass, field
        from typing import NotRequired, TypedDict

        @dataclass
        class Verdict:
            label: str
            confidence: float
            reasons: list[str] = field(default_factory=list)

        class Summary(TypedDict):
            title: str
            body: NotRequired[str]
        """,
    )

    verdict = build_report(root, "app.py:Verdict")
    summary = build_report(root, "app.py:Summary")

    assert _schema(verdict)["required"] == ["label", "confidence"]
    assert _schema(verdict)["properties"]["reasons"] == {
        "type": "array",
        "items": {"type": "string"},
    }
    assert verdict["target"]["kind"] == "dataclass"
    assert _schema(summary)["required"] == ["title"]
    assert summary["target"]["kind"] == "typeddict"


def test_literal_and_enum_map_to_enum():
    schema = _schema(build_report(FIXTURES / "pydantic_app"))

    assert schema["properties"]["kind"] == {"type": "string", "enum": ["bug", "ask"]}
    assert schema["properties"]["priority"] == {
        "type": "string",
        "enum": ["high", "low"],
    }


def test_field_bounds_map_to_minimum_maximum():
    schema = _schema(build_report(FIXTURES / "pydantic_app"))

    assert schema["properties"]["score"] == {
        "type": "integer",
        "minimum": 1,
        "maximum": 5,
    }
    assert schema["properties"]["tags"]["minItems"] == 1
    assert schema["properties"]["tags"]["maxItems"] == 3


def test_extra_forbid_maps_additional_properties_false():
    schema = _schema(build_report(FIXTURES / "pydantic_app"))

    assert schema["additionalProperties"] is False


def test_optional_field_is_not_inferred_and_null_passes(tmp_path):
    root = _app(
        tmp_path,
        """
        from typing import Optional
        from pydantic import BaseModel

        class M(BaseModel):
            title: str
            assignee: Optional[str] = None
            tags: list[Optional[str]]

        def read(t):
            return M.model_validate_json(t)
        """,
    )

    report = build_report(root)

    schema = _schema(report)
    assert list(schema["properties"]) == ["title", "tags"]
    assert schema["properties"]["tags"] == {"type": "array"}
    assert "$.assignee" not in _rules(report)
    assert [i["construct"] for i in report["not_inferred"]] == [
        "Optional[str]",
        "Optional[str]",
    ]
    validation = report["config"]["prompts"][0]["validation"]
    evaluator = contract_draft.validation_evaluator(validation)
    assert contract_draft._accepts(
        '{"title":"a","assignee":null,"tags":[null,"x"]}', evaluator
    )


def test_nested_optional_field_is_left_out_of_the_nested_object():
    report = build_report(FIXTURES / "pydantic_app")

    address = _schema(report)["properties"]["address"]
    assert list(address["properties"]) == ["city"]
    assert any(i["construct"] == "Optional[str]" for i in report["not_inferred"])


def test_string_length_is_partial_and_keeps_the_type(tmp_path):
    root = _app(
        tmp_path,
        """
        from pydantic import BaseModel, Field

        class M(BaseModel):
            name: str = Field(min_length=3)
        """,
    )

    report = build_report(root, "app.py")

    assert _schema(report)["properties"]["name"] == {"type": "string"}
    assert _rules(report)["$.name"]["status"] == "partial"


def test_field_validator_and_union_are_not_inferred_never_guessed():
    report = build_report(FIXTURES / "unsupported_app")

    constructs = {item["construct"] for item in report["not_inferred"]}
    assert "field_validator" in constructs
    assert any(item["construct"].startswith("Union") for item in report["not_inferred"])
    assert all(item["source"].startswith("app.py:") for item in report["not_inferred"])
    assert list(_schema(report)["properties"]) == ["name"]
    assert "$.value" not in _rules(report)


def test_forbid_with_an_uninferred_field_is_partial(tmp_path):
    root = _app(
        tmp_path,
        """
        from typing import Union
        from pydantic import BaseModel, ConfigDict

        class M(BaseModel):
            model_config = ConfigDict(extra="forbid")
            a: str
            b: Union[int, str]
        """,
    )

    report = build_report(root, "app.py")

    assert "additionalProperties" not in _schema(report)
    assert _rules(report)["$"]["status"] == "partial"


def test_model_with_nothing_inferable_is_not_ok(tmp_path):
    root = _app(
        tmp_path,
        """
        from typing import Union
        from pydantic import BaseModel

        class M(BaseModel):
            a: Union[int, str]
        """,
    )

    report = build_report(root, "app.py")

    assert report["ok"] is False
    assert report["config"] is None
    assert report["not_inferred"]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("return Verdict.model_validate_json(text)", "raw_json"),
        ("return Verdict(**json.loads(text))", "raw_json"),
        (
            'text = text.strip().removeprefix("```json")\n    return json.loads(text)',
            "fenced_ok",
        ),
        (
            (
                'found = re.search(r"```json(.*?)```", text, re.S)\n'
                "    return json.loads(found.group(1))"
            ),
            "first_fenced_block",
        ),
    ],
)
def test_consumer_detected_from_call_site(tmp_path, body, expected):
    source = (
        "import json\n"
        "import re\n"
        "from pydantic import BaseModel\n\n"
        "class Verdict(BaseModel):\n"
        "    label: str\n\n"
        "def read(text, client):\n"
        "    client.create(response_format=Verdict)\n"
        f"    {body}\n"
    )
    (tmp_path / "app.py").write_text(source)

    report = build_report(tmp_path)

    assert report["consumer"]["value"] == expected
    validation = report["config"]["prompts"][0]["validation"]
    assert validation["consumer"] == expected
    assert validation.get("allow_fenced_json", False) is (expected != "raw_json")
    assert report["consumer"]["source"].startswith("app.py:")


def test_unreadable_consumer_omitted_as_partial(tmp_path):
    root = _app(
        tmp_path,
        """
        from pydantic import BaseModel

        class Verdict(BaseModel):
            label: str

        def ask(client):
            return client.create(response_format=Verdict)
        """,
    )

    report = build_report(root)

    assert report["consumer"] == {"value": None, "source": None}
    assert "consumer" not in report["config"]["prompts"][0]["validation"]
    rule = _rules(report)["validation.consumer"]
    assert rule["status"] == "partial"
    assert rule["source"] == "app.py:8"


def test_single_call_site_selects_target():
    report = build_report(FIXTURES / "pydantic_app")

    assert [item["name"] for item in report["candidates"]] == ["Ticket"]
    assert report["candidates"][0]["call_sites"] == ["app.py:32", "app.py:35"]


def test_type_adapter_list_call_site_maps_to_array(tmp_path):
    root = _app(
        tmp_path,
        """
        from pydantic import BaseModel, TypeAdapter

        class Row(BaseModel):
            id: int

        def read(text):
            return TypeAdapter(list[Row]).validate_json(text)
        """,
    )

    report = build_report(root)

    assert _schema(report)["type"] == "array"
    assert _schema(report)["items"]["required"] == ["id"]


def test_ambiguous_targets_exit_1_with_candidates():
    report = build_report(FIXTURES / "ambiguous_app")

    assert report["ok"] is False
    assert report["target"] is None
    assert report["config"] is None
    assert [item["name"] for item in report["candidates"]] == ["One", "Two"]
    assert contract_draft.exit_code(report) == 1


def test_no_call_site_lists_no_candidates(tmp_path):
    root = _app(tmp_path, "x = 1\n")

    report = build_report(root)

    assert report["ok"] is False
    assert report["candidates"] == []


def test_explicit_target_wins():
    report = build_report(FIXTURES / "ambiguous_app", "app.py:Two")

    assert report["ok"] is True
    assert report["target"]["name"] == "Two"
    assert report["target"]["selected_by"] == "target"


def test_explicit_target_must_be_a_read_file_and_known_model(tmp_path):
    with pytest.raises(ValueError, match="target file was not read"):
        build_report(FIXTURES / "ambiguous_app", "../x.py")
    with pytest.raises(ValueError, match="not found"):
        build_report(FIXTURES / "ambiguous_app", "app.py:Missing")
    with pytest.raises(ValueError, match="path does not exist"):
        build_report(tmp_path / "missing")


def test_file_without_name_and_two_models_lists_candidates():
    report = build_report(FIXTURES / "ambiguous_app", "app.py")

    assert report["ok"] is False
    assert len(report["candidates"]) == 2


def test_repo_fixture_becomes_pass_fixture():
    report = build_report(FIXTURES / "pydantic_app")

    passes = [
        item
        for item in report["config"]["prompts"][0]["validation_fixtures"]
        if item["expect"] == "pass"
    ]
    assert [item["name"] for item in passes] == ["fixtures/ticket_ok.json"]
    origins = {item["name"]: item["origin"] for item in report["fixtures"]}
    assert origins["fixtures/ticket_ok.json"] == "repo"


def test_conflicting_repo_fixture_reported_not_used():
    report = build_report(FIXTURES / "pydantic_app")

    assert report["conflicts"] == [
        {"source": "fixtures/ticket_bad.json:1", "reason": "fails the inferred schema"}
    ]
    names = [item["name"] for item in report["fixtures"]]
    assert "fixtures/ticket_bad.json" not in names


def test_synthesized_pass_fixture_when_repo_has_none():
    report = build_report(FIXTURES / "unsupported_app")

    passes = [item for item in report["fixtures"] if item["expect"] == "pass"]
    assert passes == [
        {
            "name": "synthesized pass",
            "expect": "pass",
            "origin": "synthesized",
            "source": "schema",
        }
    ]


def test_fixture_that_looks_like_a_secret_is_skipped(tmp_path):
    root = _app(
        tmp_path,
        """
        from pydantic import BaseModel

        class M(BaseModel):
            api_key: str

        def read(t):
            return M.model_validate_json(t)
        """,
    )
    (tmp_path / "fixtures").mkdir()
    leaky = "sk-ant-" + "api03-" + "abcdefghijklmnopqrstuvwxyz0123456789"
    (tmp_path / "fixtures" / "m.json").write_text(json.dumps({"api_key": leaky}))

    report = build_report(root)

    assert report["files"]["skipped"] == [
        {"path": "fixtures/m.json", "reason": "looks like it holds a secret"}
    ]
    assert "sk-ant" not in json.dumps(report)


def test_break_mutations_missing_key_wrong_label_fenced_rejected():
    report = build_report(FIXTURES / "pydantic_app")

    fails = {
        item["name"]
        for item in report["config"]["prompts"][0]["validation_fixtures"]
        if item["expect"] == "fail"
    }
    assert fails == {
        "missing required key product",
        "wrong label for priority",
        "fenced payload",
    }


def test_fenced_mutation_dropped_when_consumer_tolerates_fences(tmp_path):
    root = _app(
        tmp_path,
        """
        import json
        from pydantic import BaseModel

        class Verdict(BaseModel):
            label: str

        def read(text, client):
            client.create(response_format=Verdict)
            return json.loads(text.removeprefix("```json").removesuffix("```"))
        """,
    )

    report = build_report(root)

    fails = [item["name"] for item in report["fixtures"] if item["expect"] == "fail"]
    assert "fenced payload" not in fails
    assert fails == ["missing required key label"]


def test_a_model_with_no_breakable_rule_still_gets_a_fail_fixture(tmp_path):
    root = _app(
        tmp_path,
        """
        import json
        from pydantic import BaseModel

        class M(BaseModel):
            a: str = "x"

        def read(text, client):
            client.create(response_format=M)
            return json.loads(text.removeprefix("```json"))
        """,
    )

    report = build_report(root)

    assert [i["name"] for i in report["fixtures"] if i["expect"] == "fail"] == [
        "not json"
    ]


def test_draft_passes_contract_check(tmp_path):
    report = build_report(FIXTURES / "pydantic_app")
    path = tmp_path / "draft.json"
    contract_draft.write_config(report, path, replace=False)

    result = check_contract(load_config(path))

    assert result["ok"] is True
    assert result["prompt_fixtures"][0]["prompt"] == "ticket"
    assert {item["actual"] for item in result["prompt_fixtures"][0]["fixtures"]} == {
        "pass",
        "fail",
    }


def test_example_contract_draft_round_trip(tmp_path):
    example = ROOT / "examples" / "contract-draft"
    report = build_report(example)

    committed = json.loads((example / "benchmark.draft.json").read_text())
    assert report["config"] == committed
    path = tmp_path / "draft.json"
    contract_draft.write_config(report, path, replace=False)
    assert path.read_text() == (example / "benchmark.draft.json").read_text()
    assert check_contract(load_config(path))["ok"] is True


def test_unicode_field_names(tmp_path):
    root = _app(
        tmp_path,
        """
        from pydantic import BaseModel

        class Zákazník(BaseModel):
            meno_š: str
            město: int

        def read(t):
            return Zákazník.model_validate_json(t)
        """,
    )

    report = build_report(root)

    assert list(_schema(report)["properties"]) == ["meno_š", "město"]
    assert "Zákazník" in json.dumps(report, ensure_ascii=False)
    assert report["config"]["models"][0]["response"] == '{"meno_š":"example","město":0}'


@requires_git
def test_gitignored_and_skip_dirs_not_read(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    source = "from pydantic import BaseModel\nclass {0}(BaseModel):\n    a: str\n"
    (tmp_path / ".gitignore").write_text("ignored/\n")
    for directory, name in (
        ("ignored", "Hidden"),
        ("node_modules", "Vendor"),
        ("src", "Real"),
    ):
        (tmp_path / directory).mkdir()
        (tmp_path / directory / "m.py").write_text(
            source.format(name) + f"x = {name}.model_validate_json('')\n"
        )

    report = build_report(tmp_path)

    assert report["files"]["selection"] == "git"
    assert [item["name"] for item in report["candidates"]] == ["Real"]
    assert report["files"]["read"] == 1


def test_symlink_outside_root_not_read(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "m.py").write_text(
        "from pydantic import BaseModel\nclass Out(BaseModel):\n    a: str\n"
        "x = Out.model_validate_json('')\n"
    )
    root = tmp_path / "root"
    root.mkdir()
    (root / "link.py").symlink_to(outside / "m.py")

    report = build_report(root)

    assert report["files"]["read"] == 0
    assert report["candidates"] == []


@pytest.mark.parametrize(("count", "reached"), [(3, False), (4, True)])
def test_total_limit_sets_limit_reached(tmp_path, monkeypatch, count, reached):
    monkeypatch.setattr(contract_draft, "MAX_FILES", 3)
    for index in range(count):
        (tmp_path / f"f{index:03d}.json").write_text("{}")

    report = build_report(tmp_path)

    assert report["files"]["read"] == 3
    assert report["files"]["limit_reached"] is reached


@pytest.mark.parametrize(("second", "reached"), [(5, False), (6, True)])
def test_total_bytes_limit_sets_limit_reached(tmp_path, monkeypatch, second, reached):
    monkeypatch.setattr(contract_draft, "MAX_TOTAL_BYTES", 10)
    (tmp_path / "a.json").write_text("[" + " " * 3 + "]")  # 5 bytes
    (tmp_path / "b.json").write_text("[" + " " * (second - 2) + "]")

    report = build_report(tmp_path)

    assert report["files"]["limit_reached"] is reached
    assert report["files"]["read"] == (1 if reached else 2)


@pytest.mark.parametrize(("size", "skipped"), [(10, False), (11, True)])
def test_file_over_size_cap_skipped(tmp_path, monkeypatch, size, skipped):
    monkeypatch.setattr(contract_draft, "MAX_FILE_BYTES", 10)
    (tmp_path / "big.json").write_text("[" + " " * (size - 2) + "]")

    report = build_report(tmp_path)

    assert bool(report["files"]["skipped"]) is skipped
    if skipped:
        assert report["files"]["skipped"] == [
            {"path": "big.json", "reason": "larger than the 1 MiB file cap"}
        ]
    assert report["files"]["read"] == (0 if skipped else 1)


def test_documented_limits_are_the_planned_constants():
    assert contract_draft.MAX_FILE_BYTES == 1024 * 1024
    assert contract_draft.MAX_FILES == 5000
    assert contract_draft.MAX_TOTAL_BYTES == 32 * 1024 * 1024


def test_syntax_error_and_non_utf8_skipped_with_note(tmp_path):
    (tmp_path / "bad.py").write_text("def (:\n")
    (tmp_path / "latin.py").write_bytes(b"x = '\xe9'\n")
    (tmp_path / "broken.json").write_text("{")

    report = build_report(tmp_path)

    assert report["files"]["skipped"] == [
        {"path": "bad.py", "reason": "could not be parsed: SyntaxError"},
        {"path": "broken.json", "reason": "could not be parsed: JSONDecodeError"},
        {"path": "latin.py", "reason": "not valid UTF-8"},
    ]


def test_target_code_never_imported(tmp_path):
    marker = tmp_path / "imported.txt"
    root = _app(
        tmp_path,
        f"""
        from pathlib import Path
        from pydantic import BaseModel

        Path({str(marker)!r}).write_text("ran")
        raise RuntimeError("must not be imported")

        class M(BaseModel):
            a: str

        def read(t):
            return M.model_validate_json(t)
        """,
    )

    report = build_report(root)

    assert report["ok"] is True
    assert not marker.exists()


def test_report_is_deterministic():
    first = json.dumps(build_report(FIXTURES / "pydantic_app"))
    second = json.dumps(build_report(FIXTURES / "pydantic_app"))

    assert first == second


def test_refuse_output_rejects_symlink_and_existing_file(tmp_path):
    existing = tmp_path / "a.json"
    existing.write_text("{}")
    link = tmp_path / "link.json"
    link.symlink_to(existing)

    with pytest.raises(ValueError, match="symlink"):
        contract_draft.refuse_output(link, replace=True)
    with pytest.raises(ValueError, match="--replace"):
        contract_draft.refuse_output(existing, replace=False)
    contract_draft.refuse_output(existing, replace=True)
    contract_draft.refuse_output(tmp_path / "new.json", replace=False)


def test_annotated_validator_and_unmapped_constraint_are_not_guessed(tmp_path):
    root = _app(
        tmp_path,
        """
        from typing import Annotated
        from pydantic import AfterValidator, BaseModel, Field

        def _check(value):
            return value

        class Ticket(BaseModel):
            code: Annotated[str, AfterValidator(_check)]
            count: int = Field(multiple_of=5)
            size: float = Field(ge=0, strict=True, description="x")

        def read(client):
            return client.parse(text_format=Ticket)
        """,
    )

    report = build_report(root)

    skipped = report["not_inferred"]
    assert [item["construct"] for item in skipped] == ["AfterValidator(_check)"]
    assert skipped[0]["source"] == "app.py:9"
    rules = _rules(report)
    assert rules["$.code"]["status"] == "partial"
    assert "AfterValidator(_check)" in rules["$.code"]["note"]
    assert rules["$.count"]["status"] == "partial"
    assert "multiple_of" in rules["$.count"]["note"]
    assert rules["$.size"]["status"] == "partial"
    assert "strict" in rules["$.size"]["note"]
    assert "description" not in rules["$.size"]["note"]
    assert _schema(report)["properties"]["size"] == {"type": "number", "minimum": 0}


def test_field_default_ellipsis_is_required(tmp_path):
    root = _app(
        tmp_path,
        """
        from pydantic import BaseModel, Field

        class M(BaseModel):
            code: str = Field(default=..., description="x")
            note: str = Field(default="n")

        def read(t):
            return M.model_validate_json(t)
        """,
    )

    report = build_report(root)

    assert _schema(report)["required"] == ["code"]
    assert "missing required key code" in [item["name"] for item in report["fixtures"]]


def test_explicit_target_takes_the_shape_from_its_call_sites(tmp_path):
    root = _app(
        tmp_path,
        """
        from pydantic import BaseModel, TypeAdapter

        class Label(BaseModel):
            name: str

        class Other(BaseModel):
            id: int

        def read(text):
            Other.model_validate_json(text)
            return TypeAdapter(list[Label]).validate_json(text)
        """,
    )

    report = build_report(root, "app.py:Label")

    assert report["ok"] is True
    assert _schema(report)["type"] == "array"
    assert report["config"]["models"][0]["response"] == '[{"name":"example"}]'


def test_explicit_target_with_disagreeing_shapes_stops_and_lists_both(tmp_path):
    root = _app(
        tmp_path,
        """
        from pydantic import BaseModel, TypeAdapter

        class Label(BaseModel):
            name: str

        def read(text):
            Label.model_validate_json(text)
            return TypeAdapter(list[Label]).validate_json(text)
        """,
    )

    report = build_report(root, "app.py:Label")

    assert report["ok"] is False
    assert [(c["name"], c["shape"]) for c in report["candidates"]] == [
        ("Label", "list"),
        ("Label", "object"),
    ]


def test_next_commands_use_the_given_path_and_target():
    report = {"ok": True, "written": None}

    assert contract_draft.next_commands(report, "my app", "a.py:T") == [
        "llm-preflight draft-contract 'my app' --target a.py:T --output benchmark.json"
    ]
    assert contract_draft.next_commands(
        {"ok": True, "written": "d.json"}, ".", None
    ) == ["llm-preflight d.json --contract-check --no-save"]


def _drafted(tmp_path, body, target="app.py:M"):
    header = "from typing import Annotated, Tuple\nfrom pydantic import *\n"
    (tmp_path / "app.py").write_text(header + textwrap.dedent(body))
    return build_report(tmp_path, target)


def test_validation_alias_names_the_key_and_alias_choices_are_not_inferred(tmp_path):
    report = _drafted(
        tmp_path,
        """
        class M(BaseModel):
            title: str = Field(validation_alias="Title")
            both: str = Field(alias="a", validation_alias="b")
            owner: str = Field(validation_alias=AliasChoices("x", "y"))
            path: str = Field(validation_alias=AliasPath("a", 0))
        """,
    )

    assert list(_schema(report)["properties"]) == ["Title", "b"]
    constructs = [i["construct"] for i in report["not_inferred"]]
    assert constructs == ["AliasChoices('x', 'y')", "AliasPath('a', 0)"]


def test_alias_generator_is_not_inferred(tmp_path):
    report = _drafted(
        tmp_path,
        """
        class M(BaseModel):
            model_config = ConfigDict(alias_generator=str.upper)
            plain: str
            named: str = Field(alias="Named")
        """,
    )

    assert list(_schema(report)["properties"]) == ["Named"]
    assert [i["construct"] for i in report["not_inferred"]] == ["alias_generator"]


def test_fence_text_in_a_prompt_argument_does_not_set_fenced_ok(tmp_path):
    root = _app(
        tmp_path,
        """
        import textwrap
        from pydantic import BaseModel

        class Verdict(BaseModel):
            label: str

        def read(text, client):
            client.create(
                response_format=Verdict,
                prompt=textwrap.dedent("Reply with bare JSON. Never wrap it in ``` fences."),
            )
            return Verdict.model_validate_json(text)
        """,
    )

    report = build_report(root)

    assert report["consumer"]["value"] == "raw_json"
    validation = report["config"]["prompts"][0]["validation"]
    assert "allow_fenced_json" not in validation
    assert "fenced payload" in [i["name"] for i in report["fixtures"]]


def test_default_inside_annotated_field_is_not_required(tmp_path):
    report = _drafted(
        tmp_path,
        """
        class M(BaseModel):
            a: Annotated[int, Field(default=3)]
            b: Annotated[int, Field(default=...)]
            c: Annotated[int, Field(default_factory=int)]
            d: Annotated[int, Field(alias="D")] = 5
        """,
    )

    assert _schema(report)["required"] == ["b"]
    assert list(_schema(report)["properties"]) == ["a", "b", "c", "D"]


def test_only_variadic_tuples_map_to_items(tmp_path):
    report = _drafted(
        tmp_path,
        """
        class M(BaseModel):
            pair: Tuple[int, str]
            many: Tuple[int, ...]
            bare: tuple
            word: str
        """,
    )

    props = _schema(report)["properties"]
    assert "pair" not in props
    assert props["many"] == {"type": "array", "items": {"type": "integer"}}
    assert props["bare"] == {"type": "array"}
    assert [i["construct"] for i in report["not_inferred"]] == ["Tuple[int, str]"]


def test_fractional_integer_bounds_round_inward(tmp_path):
    report = _drafted(
        tmp_path,
        """
        class M(BaseModel):
            a: int = Field(ge=0.5, le=9.5)
            b: int = Field(gt=0.5, lt=3.5)
        """,
    )

    props = _schema(report)["properties"]
    assert props["a"] == {"type": "integer", "minimum": 1, "maximum": 9}
    assert props["b"] == {"type": "integer", "minimum": 1, "maximum": 3}
    assert report["ok"] is True


def test_contradictory_bounds_give_ok_false_with_a_todo_not_an_error(tmp_path):
    report = _drafted(
        tmp_path,
        """
        class M(BaseModel):
            a: int = Field(ge=5, le=1)
        """,
    )

    assert report["ok"] is False
    assert report["config"] is None
    assert "minimum must not exceed maximum" in report["todo"][0]
    assert contract_draft.exit_code(report) == 1


def test_disagreeing_shapes_say_so_and_show_the_shape(tmp_path):
    root = _app(
        tmp_path,
        """
        from pydantic import BaseModel, TypeAdapter

        class Label(BaseModel):
            name: str

        def read(text):
            Label.model_validate_json(text)
            return TypeAdapter(list[Label]).validate_json(text)
        """,
    )

    report = build_report(root, "app.py:Label")

    assert "disagree" in report["todo"][0]
    text = contract_draft.format_report(report)
    assert "candidate: Label (list)" in text
    assert "candidate: Label (object)" in text


def _consumer_of(tmp_path, body):
    source = (
        "import json\nimport re\nfrom pydantic import BaseModel\n\n"
        "FENCE = re.compile(r'^```(?:json)?\\s*|\\s*```$')\n\n"
        "class Ticket(BaseModel):\n    title: str\n\n"
        "def read(text, client):\n"
        "    client.create(response_format=Ticket)\n"
        + textwrap.indent(textwrap.dedent(body), "    ")
    )
    (tmp_path / "app.py").write_text(source)
    return build_report(tmp_path)


def test_regex_sub_that_strips_a_fence_is_fenced_ok(tmp_path):
    report = _consumer_of(
        tmp_path,
        """
        cleaned = re.sub(r"^```(?:json)?\\s*|\\s*```$", "", text.strip())
        return Ticket.model_validate_json(cleaned)
        """,
    )

    assert report["consumer"]["value"] == "fenced_ok"
    assert "fenced payload" not in [i["name"] for i in report["fixtures"]]


def test_compiled_pattern_sub_that_strips_a_fence_is_fenced_ok(tmp_path):
    report = _consumer_of(
        tmp_path,
        """
        return Ticket.model_validate_json(FENCE.sub("", text))
        """,
    )

    assert report["consumer"]["value"] == "fenced_ok"


def test_startswith_check_for_a_fence_is_not_fence_handling(tmp_path):
    report = _consumer_of(
        tmp_path,
        """
        if text.startswith("```"):
            raise ValueError("no fences")
        return Ticket.model_validate_json(text)
        """,
    )

    assert report["consumer"]["value"] == "raw_json"
    assert "fenced payload" in [i["name"] for i in report["fixtures"]]


def test_inherited_alias_generator_and_extra_forbid_are_read_from_the_base(tmp_path):
    root = _app(
        tmp_path,
        """
        from pydantic import BaseModel, ConfigDict, Field
        from pydantic.alias_generators import to_camel

        class CamelModel(BaseModel):
            model_config = ConfigDict(alias_generator=to_camel, extra="forbid")

        class Ticket(CamelModel):
            due_date: str
            named: str = Field(alias="Named")

        def read(t):
            return Ticket.model_validate_json(t)
        """,
    )

    report = build_report(root)

    assert list(_schema(report)["properties"]) == ["Named"]
    assert [i["construct"] for i in report["not_inferred"]] == ["alias_generator"]
    assert "additionalProperties" not in _schema(report)
    assert _rules(report)["$"]["status"] == "partial"


def _plain_app(tmp_path, source):
    (tmp_path / "app.py").write_text(textwrap.dedent(source))
    return build_report(tmp_path)


def test_compiled_fence_pattern_used_elsewhere_does_not_taint_other_calls(tmp_path):
    report = _plain_app(
        tmp_path,
        """
        import re
        from pydantic import BaseModel

        FENCE = re.compile(r"```json(.*?)```", re.S)

        class Ticket(BaseModel):
            title: str

        def other(text):
            return FENCE.search(text)

        def read(text, client):
            client.create(response_format=Ticket)
            first_line = text.split("\\n", 1)[0]
            return Ticket.model_validate_json(text)
        """,
    )

    assert report["consumer"]["value"] == "raw_json"
    assert "fenced payload" in [i["name"] for i in report["fixtures"]]


def test_another_compiled_pattern_sub_is_not_fence_stripping(tmp_path):
    report = _plain_app(
        tmp_path,
        """
        import re
        from pydantic import BaseModel

        FENCE = re.compile(r"```")
        SPACES = re.compile(r"\\s+")

        class Ticket(BaseModel):
            title: str

        def guard(text):
            if FENCE.search(text):
                raise ValueError("no fences")

        def read(text, client):
            client.create(response_format=Ticket)
            guard(text)
            return Ticket.model_validate_json(SPACES.sub(" ", text))
        """,
    )

    assert report["consumer"]["value"] == "raw_json"
    assert "fenced payload" in [i["name"] for i in report["fixtures"]]


_FENCE_APP = """
import json
import re
from pydantic import BaseModel

TEMPLATE = "Reply with JSON, never in ``` fences"
FENCE = re.compile(r"```")

class Ticket(BaseModel):
    title: str

def read(text, other, client):
    client.create(response_format=Ticket)
{body}
"""


def _fence_report(tmp_path, body):
    source = _FENCE_APP.format(body=textwrap.indent(textwrap.dedent(body), "    "))
    (tmp_path / "app.py").write_text(source)
    return build_report(tmp_path)


@pytest.mark.parametrize(
    "body",
    [
        'prompt = TEMPLATE.replace("```", "")\nreturn Ticket.model_validate_json(text)',
        'cleaned = other.strip("`")\nreturn Ticket.model_validate_json(text)',
        'other = other.removeprefix("```json")\nreturn Ticket.model_validate_json(text)',
        'x = FENCE.sub("", other)\nreturn Ticket.model_validate_json(text)',
        'print(re.sub(r"```", "", other))\nreturn Ticket.model_validate_json(text)',
    ],
)
def test_fence_handling_on_something_other_than_the_reply_is_ignored(tmp_path, body):
    report = _fence_report(tmp_path, body)

    assert report["consumer"]["value"] == "raw_json"
    assert "fenced payload" in [i["name"] for i in report["fixtures"]]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            (
                'cleaned = text.strip()\nbody = cleaned.removeprefix("```json")\n'
                "return Ticket.model_validate_json(body)"
            ),
            "fenced_ok",
        ),
        (
            'return Ticket.model_validate_json(re.sub(r"```", "", text))',
            "fenced_ok",
        ),
        (
            'return Ticket.model_validate_json(FENCE.sub("", text.strip()))',
            "fenced_ok",
        ),
        (
            (
                'found = re.search(r"```json(.*?)```", text, re.S)\n'
                "return json.loads(found.group(1))"
            ),
            "first_fenced_block",
        ),
    ],
)
def test_fence_handling_on_the_reply_or_a_name_derived_from_it_counts(
    tmp_path, body, expected
):
    assert _fence_report(tmp_path, body)["consumer"]["value"] == expected


def test_fence_handling_without_a_parser_call_gives_no_consumer(tmp_path):
    report = _fence_report(tmp_path, 'return text.removeprefix("```")')

    assert report["consumer"] == {"value": None, "source": None}


def test_populate_by_name_makes_an_aliased_field_not_inferred(tmp_path):
    report = _drafted(
        tmp_path,
        """
        class Base(BaseModel):
            model_config = ConfigDict(populate_by_name=True)

        class M(Base):
            title: str = Field(alias="Title")
            plain: str

        class N(BaseModel):
            model_config = ConfigDict(validate_by_name=True, validate_by_alias=True)
            title: str = Field(validation_alias="Title")
            plain: str
        """,
        "app.py:M",
    )
    other = build_report(tmp_path, "app.py:N")

    for result in (report, other):
        assert list(_schema(result)["properties"]) == ["plain"]
        assert [i["construct"] for i in result["not_inferred"]] == [
            "populate_by_name" if result is report else "validate_by_name"
        ]


def _sent_prompt_app(tmp_path, prompt_line, after=""):
    source = (
        "import re\nfrom pydantic import BaseModel\n\n"
        'TEMPLATE = "Reply with JSON, never in ``` fences"\n\n'
        "class Ticket(BaseModel):\n    title: str\n\n"
        "def read(client, note, ticket_text):\n"
        f"    {prompt_line}\n"
        "    reply = client.responses.create(model='x', input=prompt).output_text\n"
        f"{after}"
        "    return Ticket.model_validate_json(reply)\n"
    )
    (tmp_path / "app.py").write_text(source)
    return build_report(tmp_path, "app.py:Ticket")


@pytest.mark.parametrize(
    "prompt_line",
    [
        'prompt = TEMPLATE.replace("```", "code fences") + ticket_text',
        'prompt = note.strip("`") + ticket_text',
        'prompt = re.sub(r"```", "", TEMPLATE) + ticket_text',
    ],
)
def test_fence_handling_on_the_prompt_sent_to_the_llm_is_ignored(tmp_path, prompt_line):
    report = _sent_prompt_app(tmp_path, prompt_line)

    assert report["consumer"]["value"] == "raw_json"
    assert "allow_fenced_json" not in report["config"]["prompts"][0]["validation"]
    assert "fenced payload" in [i["name"] for i in report["fixtures"]]


def test_fence_strip_on_the_llm_reply_still_counts(tmp_path):
    report = _sent_prompt_app(
        tmp_path,
        "prompt = ticket_text",
        '    reply = reply.strip().removeprefix("```json")\n',
    )

    assert report["consumer"]["value"] == "fenced_ok"


def test_flow_does_not_pass_through_other_calls(tmp_path):
    source = (
        "from pydantic import BaseModel\n\n"
        "class Ticket(BaseModel):\n    title: str\n\n"
        "def read(text, client):\n"
        "    client.create(response_format=Ticket)\n"
        "    text.removeprefix('```')\n"
        "    cleaned = clean(text)\n"
        "    return Ticket.model_validate_json(cleaned)\n"
    )
    (tmp_path / "app.py").write_text(source)

    report = build_report(tmp_path)

    assert report["consumer"]["value"] == "raw_json"


# --- JSON Schema file target and --responses ---------------------------------

SCHEMA_FILE = """\
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "Ticket",
  "type": "object",
  "required": ["product", "priority"],
  "additionalProperties": false,
  "properties": {
    "product": {"type": "string", "description": "what broke"},
    "priority": {"type": "string", "enum": ["low", "high"]},
    "score": {"type": "number", "minimum": 0, "maximum": 1},
    "tags": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 4}
  }
}
"""


def _schema_app(tmp_path, text=SCHEMA_FILE, name="schema.json"):
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / name).write_text(text, encoding="utf-8")
    return tmp_path


def _skipped(report):
    return {
        (item["construct"], item["source"].rpartition(":")[2])
        for item in report["not_inferred"]
    }


def test_json_schema_file_target_maps_the_subset_with_sources(tmp_path):
    report = build_report(_schema_app(tmp_path), "schema.json")

    assert report["ok"] is True
    assert report["target"] == {
        "file": "schema.json",
        "line": 1,
        "name": "Ticket",
        "kind": "json_schema",
        "selected_by": "target",
    }
    assert _schema(report) == {
        "type": "object",
        "properties": {
            "product": {"type": "string"},
            "priority": {"type": "string", "enum": ["low", "high"]},
            "score": {"type": "number", "minimum": 0, "maximum": 1},
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "maxItems": 4,
            },
        },
        "required": ["product", "priority"],
        "additionalProperties": False,
    }
    assert report["not_inferred"] == []
    rules = _rules(report)
    assert rules["$.product"]["source"] == "schema.json:8"
    assert rules["$.priority"]["status"] == "inferred"
    assert rules["$.tags[]"]["source"] == "schema.json:11"
    assert rules["$"]["source"] == "schema.json:1"
    for rule in report["rules"]:
        assert rule["source"].startswith("schema.json:"), rule
    assert report["fixtures"][0]["origin"] == "synthesized"


def test_draft_contract_writes_every_keyword_the_validator_accepts_and_no_other(
    tmp_path,
):
    keywords = {
        "type",
        "properties",
        "required",
        "items",
        "minItems",
        "maxItems",
        "enum",
        "additionalProperties",
        "minimum",
        "maximum",
    }
    text = SCHEMA_FILE.replace('"what broke"}', '"what broke", "pattern": "a"}')
    schema = _schema(build_report(_schema_app(tmp_path, text), "schema.json"))

    def written(node):
        children = [*node.get("properties", {}).values()]
        children += [node["items"]] if "items" in node else []
        return set(node).union(*map(written, children))

    assert written(schema) == keywords
    validate_output_schema(schema, "schema")
    with pytest.raises(ValueError, match="unsupported output-schema keywords: pattern"):
        validate_output_schema({"type": "string", "pattern": "a"}, "schema")


def test_schema_draft_passes_contract_check(tmp_path):
    report = build_report(_schema_app(tmp_path), "schema.json")
    path = tmp_path / "draft.json"
    path.write_text(json.dumps(report["config"]))

    assert check_contract(load_config(path))["ok"] is True


def test_unsupported_keywords_are_reported_with_file_and_line(tmp_path):
    text = """\
{
  "type": "object",
  "required": ["a"],
  "patternProperties": {"^x": {"type": "string"}},
  "properties": {
    "a": {"type": "string", "pattern": "^a", "minLength": 2, "format": "email"},
    "b": {"const": "fixed"},
    "c": {"oneOf": [{"type": "string"}, {"type": "integer"}]},
    "d": {"$ref": "#/$defs/d"},
    "e": {"type": "integer", "exclusiveMinimum": 0, "multipleOf": 2},
    "f": {"type": "array", "items": {"type": "string"}, "uniqueItems": true},
    "g": {"type": "string", "x-vendor": 1}
  },
  "allOf": [{"required": ["b"]}],
  "if": {"properties": {}},
  "$defs": {"d": {"type": "string"}}
}
"""
    report = build_report(_schema_app(tmp_path, text), "schema.json")

    assert report["ok"] is True
    assert _skipped(report) >= {
        ("patternProperties", "4"),
        ("pattern", "6"),
        ("minLength", "6"),
        ("format", "6"),
        ("const", "7"),
        ("oneOf", "8"),
        ("$ref", "9"),
        ("exclusiveMinimum", "10"),
        ("multipleOf", "10"),
        ("uniqueItems", "11"),
        ("x-vendor", "12"),
        ("allOf", "14"),
        ("if", "15"),
    }
    assert "$defs" not in {item["construct"] for item in report["not_inferred"]}
    assert _schema(report)["properties"].keys() == {"a", "e", "f", "g"}
    assert _schema(report)["required"] == ["a"]
    assert _rules(report)["$.a"]["status"] == "partial"
    assert "pattern" in _rules(report)["$.a"]["note"]


def test_annotation_keywords_are_not_reported(tmp_path):
    text = """\
{"$schema": "x", "$id": "y", "$comment": "c", "title": "T", "description": "d",
 "type": "object", "examples": [{}], "deprecated": false,
 "properties": {"a": {"type": "string", "default": "z", "readOnly": true,
                      "writeOnly": false, "examples": ["q"]}},
 "definitions": {"unused": {"type": "string"}}}
"""
    report = build_report(_schema_app(tmp_path, text), "schema.json")

    assert report["ok"] is True
    assert report["not_inferred"] == []
    assert _schema(report)["properties"] == {"a": {"type": "string"}}


@pytest.mark.parametrize(
    "prop",
    [
        '{"type": "null"}',
        '{"type": ["string", "null"]}',
        '{"anyOf": [{"type": "string"}, {"type": "null"}]}',
        '{"properties": {"x": {"type": "string"}}}',
        "true",
        '{"type": "any"}',
    ],
)
def test_null_unions_and_untyped_nodes_leave_the_property_out(tmp_path, prop):
    text = (
        '{"type": "object", "required": ["n", "k"], "properties": '
        '{"k": {"type": "string"}, "n": ' + prop + "}}"
    )
    report = build_report(_schema_app(tmp_path, text), "schema.json")

    assert report["ok"] is True
    assert _schema(report)["properties"] == {"k": {"type": "string"}}
    assert _schema(report)["required"] == ["n", "k"]
    assert report["not_inferred"]
    assert _rules(report)["$"]["status"] == "partial"
    assert "$.n" not in _rules(report)


def test_additional_properties_false_is_dropped_when_a_property_is_not_written(
    tmp_path,
):
    text = (
        '{"type": "object", "additionalProperties": false, "properties": '
        '{"a": {"type": "string"}, "b": {"$ref": "#/x"}}}'
    )
    report = build_report(_schema_app(tmp_path, text), "schema.json")

    assert report["ok"] is True
    assert "additionalProperties" not in _schema(report)
    assert ("additionalProperties", "1") in _skipped(report)
    assert any("extra keys" in item["reason"] for item in report["not_inferred"])


def test_additional_properties_false_is_dropped_when_a_required_key_has_no_property(
    tmp_path,
):
    text = (
        '{"type": "object", "required": ["a", "ghost"], "additionalProperties": '
        'false, "properties": {"a": {"type": "string"}}}'
    )
    report = build_report(_schema_app(tmp_path, text), "schema.json")

    assert report["ok"] is True
    assert "additionalProperties" not in _schema(report)
    assert _schema(report)["required"] == ["a", "ghost"]


@pytest.mark.parametrize(
    ("value", "kept"), [("true", True), ('{"type": "string"}', False), ("1", False)]
)
def test_additional_properties_other_forms(tmp_path, value, kept):
    text = (
        '{"type": "object", "properties": {"a": {"type": "string"}}, '
        f'"additionalProperties": {value}}}'
    )
    report = build_report(_schema_app(tmp_path, text), "schema.json")

    assert "additionalProperties" not in _schema(report)
    assert bool(report["not_inferred"]) is (not kept)


def test_integer_is_partial_because_the_validator_rejects_1_0(tmp_path):
    text = '{"type": "object", "properties": {"n": {"type": "integer"}}}'
    root = _schema_app(tmp_path / "app", text)
    responses = tmp_path / "recorded"
    responses.mkdir()
    (responses / "a.json").write_text('{"n": 1}')
    (responses / "b.json").write_text('{"n": 1.0}')

    report = build_report(root, "schema.json", responses)

    assert _rules(report)["$.n"]["status"] == "partial"
    assert "1.0" in _rules(report)["$.n"]["note"]
    assert [c["source"] for c in report["conflicts"]] == ["b.json:1"]


@pytest.mark.parametrize(
    ("node", "expected"),
    [
        ('{"enum": ["a", "b"]}', {"type": "string", "enum": ["a", "b"]}),
        ('{"enum": [1, 2]}', {"type": "integer", "enum": [1, 2]}),
        ('{"type": "number", "enum": [1, 2.5]}', {"type": "number", "enum": [1, 2.5]}),
        ('{"enum": ["a", 1]}', None),
        ('{"enum": ["a", null]}', None),
        ('{"type": "string", "enum": ["a", null]}', None),
        ('{"enum": []}', None),
        ('{"enum": "a"}', None),
        ('{"enum": [true]}', None),
    ],
)
def test_enum_is_mapped_only_when_the_validator_can_enforce_it(
    tmp_path, node, expected
):
    text = (
        '{"type": "object", "properties": {"k": {"type": "string"}, "e": ' + node + "}}"
    )
    report = build_report(_schema_app(tmp_path, text), "schema.json")

    assert report["ok"] is True
    assert _schema(report)["properties"].get("e") == expected
    assert bool(report["not_inferred"]) is (expected is None)


@pytest.mark.parametrize(
    "node",
    [
        '{"type": "string", "minimum": 1}',
        '{"type": "integer", "items": {"type": "string"}}',
        '{"type": "string", "required": ["a"]}',
        '{"type": "array", "maximum": 3}',
        '{"type": "boolean", "properties": {}}',
    ],
)
def test_keyword_that_does_not_apply_to_the_type_is_reported(tmp_path, node):
    text = (
        '{"type": "object", "properties": {"k": {"type": "string"}, "x": ' + node + "}}"
    )
    report = build_report(_schema_app(tmp_path, text), "schema.json")

    assert report["ok"] is True
    assert any("does not apply" in i["reason"] for i in report["not_inferred"])
    contract_draft.validate_output_schema(_schema(report), "schema")


@pytest.mark.parametrize(
    "node",
    [
        '{"type": "array", "minItems": 3, "maxItems": 1}',
        '{"type": "integer", "minimum": 5, "maximum": 1}',
        '{"type": "array", "minItems": -1}',
        '{"type": "array", "minItems": 1.5}',
        '{"type": "array", "minItems": true}',
        '{"type": "number", "minimum": "1"}',
        '{"type": "number", "maximum": true}',
        '{"type": "array", "items": [{"type": "string"}]}',
        '{"type": "array", "items": false}',
        '{"type": "object", "required": ["a", "a"]}',
        '{"type": "object", "required": "a"}',
        '{"type": "object", "required": [""]}',
        '{"type": "object", "properties": []}',
    ],
)
def test_malformed_or_contradictory_constraints_never_break_the_draft(tmp_path, node):
    text = (
        '{"type": "object", "properties": {"k": {"type": "string"}, "x": ' + node + "}}"
    )
    report = build_report(_schema_app(tmp_path, text), "schema.json")

    assert report["ok"] is True, report["todo"]
    assert report["not_inferred"]
    contract_draft.validate_output_schema(_schema(report), "schema")


@pytest.mark.parametrize(
    "text",
    ["[]", "true", '{"$ref": "#/x"}', '{"type": "object"}', '{"type": "string"}'],
)
def test_non_object_or_unusable_schema_files_are_not_ok(tmp_path, text):
    report = build_report(_schema_app(tmp_path, text), "schema.json")

    assert report["ok"] is False
    assert report["config"] is None
    assert report["todo"]


def test_array_root_and_scalar_enum_root(tmp_path):
    array = build_report(
        _schema_app(
            tmp_path / "a",
            '{"type": "array", "items": {"type": "object", "required": ["a"], '
            '"properties": {"a": {"type": "string"}}}}',
        ),
        "schema.json",
    )
    scalar = build_report(
        _schema_app(tmp_path / "b", '{"enum": ["yes", "no"]}'), "schema.json"
    )

    assert array["ok"] is True
    assert _schema(array)["type"] == "array"
    assert scalar["ok"] is True
    assert _schema(scalar) == {"type": "string", "enum": ["yes", "no"]}
    assert [f["name"] for f in scalar["fixtures"] if f["expect"] == "fail"]


def test_schema_target_takes_the_file_only(tmp_path):
    root = _schema_app(tmp_path)

    with pytest.raises(ValueError, match="no :NAME"):
        build_report(root, "schema.json:Ticket")


def test_schema_file_is_not_used_as_its_own_fixture(tmp_path):
    root = _schema_app(tmp_path, name="sample_schema.json")

    report = build_report(root, "sample_schema.json")

    assert [f["origin"] for f in report["fixtures"] if f["expect"] == "pass"] == [
        "synthesized"
    ]
    assert report["conflicts"] == []


def test_schema_line_numbers_survive_crlf_unicode_and_duplicate_keys(tmp_path):
    text = (
        '{\r\n  "type": "object",\r\n  "properties": {\r\n'
        '    "naïve": {"type": "string", "pattern": "é"},\r\n'
        '    "x": {"type": "string", "pattern": "a", "pattern": "b"}\r\n  }\r\n}\r\n'
    )
    (tmp_path / "schema.json").write_bytes(text.encode("utf-8"))

    report = build_report(tmp_path, "schema.json")

    assert [i["source"] for i in report["not_inferred"]] == [
        "schema.json:4",
        "schema.json:5",
    ]
    assert "$.naïve" in _rules(report)


def test_deeply_nested_schema_stops_at_a_depth_cap_instead_of_crashing(tmp_path):
    text = '{"type": "array", "items": ' * 500 + '{"type": "string"}' + "}" * 500
    report = build_report(_schema_app(tmp_path, text), "schema.json")

    assert any("nested too deeply" in i["reason"] for i in report["not_inferred"])


def test_schema_target_is_found_through_a_single_file_path(tmp_path):
    root = _schema_app(tmp_path)

    report = build_report(root / "schema.json", "schema.json")

    assert report["ok"] is True


# --- responses ---------------------------------------------------------------


def _responses(tmp_path, files):
    folder = tmp_path / "recorded"
    folder.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        target = folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text if isinstance(text, bytes) else text.encode())
    return folder


GOOD = '{"product": "kettle", "priority": "high"}'


def test_responses_become_pass_fixtures_with_origin_responses(tmp_path):
    root = _schema_app(tmp_path / "app")
    folder = _responses(tmp_path, {"one.json": GOOD, "sub/two.txt": GOOD})

    report = build_report(root, "schema.json", folder)

    passes = [f for f in report["fixtures"] if f["expect"] == "pass"]
    assert [(f["origin"], f["source"]) for f in passes] == [
        ("responses", "one.json:1"),
        ("responses", "sub/two.txt:1"),
    ]
    fixtures = report["config"]["prompts"][0]["validation_fixtures"]
    assert fixtures[0] == {
        "name": "responses:one.json",
        "response": GOOD,
        "expect": "pass",
    }
    assert report["config"]["models"][0]["response"] == GOOD
    assert report["conflicts"] == []
    assert check_contract(report["config"])["ok"] is True


def test_a_response_that_fails_the_schema_is_a_conflict_not_a_fixture(tmp_path):
    root = _schema_app(tmp_path / "app")
    folder = _responses(
        tmp_path,
        {"ok.json": GOOD, "bad.json": '{"product": "x", "priority": "urgent"}'},
    )

    report = build_report(root, "schema.json", folder)

    assert report["conflicts"] == [
        {"source": "bad.json:1", "reason": "fails the inferred schema"}
    ]
    names = [f["name"] for f in report["config"]["prompts"][0]["validation_fixtures"]]
    assert "responses:bad.json" not in names


def test_jsonl_responses_are_one_fixture_per_line(tmp_path):
    root = _schema_app(tmp_path / "app")
    lines = GOOD + "\n\n" + '{"product": 1}' + "\n" + GOOD.replace("kettle", "lamp")
    file = _responses(tmp_path, {"run.jsonl": lines}) / "run.jsonl"

    report = build_report(root, "schema.json", file)

    assert [f["source"] for f in report["fixtures"] if f["origin"] == "responses"] == [
        "run.jsonl:1",
        "run.jsonl:4",
    ]
    assert [c["source"] for c in report["conflicts"]] == ["run.jsonl:3"]
    names = [f["name"] for f in report["config"]["prompts"][0]["validation_fixtures"]]
    assert len(names) == len(set(names))


def test_responses_for_a_python_model(tmp_path):
    shutil.copytree(FIXTURES / "pydantic_app", tmp_path / "app")
    base = build_report(tmp_path / "app")
    sample = next(
        f
        for f in base["config"]["prompts"][0]["validation_fixtures"]
        if f["expect"] == "pass"
    )["response"]
    folder = _responses(tmp_path, {"r.json": sample})

    report = build_report(tmp_path / "app", None, folder)

    assert report["ok"] is True
    assert report["fixtures"][0]["origin"] == "responses"


_TOLERANT_APP = """
import json
from pydantic import BaseModel

class Verdict(BaseModel):
    label: str

def read(text, client):
    client.create(response_format=Verdict)
    return json.loads(text.removeprefix("```json").removesuffix("```"))
"""


def test_fenced_recorded_response_passes_only_a_fence_tolerant_consumer(tmp_path):
    folder = _responses(tmp_path, {"f.txt": '```json\n{"label": "a"}\n```'})
    tolerant = tmp_path / "tolerant"
    tolerant.mkdir()
    (tolerant / "app.py").write_text(_TOLERANT_APP)
    strict = tmp_path / "strict"
    strict.mkdir()
    (strict / "app.py").write_text(
        _TOLERANT_APP.replace(
            'text.removeprefix("```json").removesuffix("```")', "text"
        )
    )

    accepted = build_report(tolerant, None, folder)
    refused = build_report(strict, None, folder)

    assert accepted["conflicts"] == []
    assert accepted["fixtures"][0]["origin"] == "responses"
    assert [c["source"] for c in refused["conflicts"]] == ["f.txt:1"]


def test_fenced_only_responses_still_get_break_fixtures(tmp_path):
    root = tmp_path / "app"
    root.mkdir()
    (root / "app.py").write_text(_TOLERANT_APP)
    folder = _responses(tmp_path, {"f.txt": '```json\n{"label": "a"}\n```'})

    report = build_report(root, None, folder)

    assert report["ok"] is True
    assert "missing required key label" in [f["name"] for f in report["fixtures"]]
    assert check_contract(report["config"])["ok"] is True


def test_responses_that_look_like_secrets_or_are_unreadable_are_skipped(tmp_path):
    root = _schema_app(tmp_path / "app")
    secret = (
        '{"product": "sk-ant-api03-' + "a" * 40 + '", "priority": "low"}'
    )  # pragma: allowlist secret
    folder = _responses(
        tmp_path,
        {
            "ok.json": GOOD,
            "secret.json": secret,
            "latin.json": b"\xff\xfe",
            "empty.txt": "  \n",
            ".hidden.json": GOOD,
        },
    )

    report = build_report(root, "schema.json", folder)

    skipped = {item["path"]: item["reason"] for item in report["files"]["skipped"]}
    assert skipped["secret.json:1"] == "looks like it holds a secret"
    assert skipped["latin.json"] == "not valid UTF-8"
    assert skipped["empty.txt"] == "empty"
    assert skipped[".hidden.json"] == "hidden"
    assert "sk-ant" not in json.dumps(report)
    assert [f["source"] for f in report["fixtures"] if f["origin"] == "responses"] == [
        "ok.json:1"
    ]


def test_response_files_over_the_cap_are_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(contract_draft, "MAX_FILE_BYTES", 100)
    small = '{"type": "object", "properties": {"product": {"type": "string"}}}'
    root = _schema_app(tmp_path / "app", small)
    folder = _responses(tmp_path, {"a.json": GOOD, "b.json": GOOD + " " * 100})

    report = build_report(root, "schema.json", folder)

    assert [f["source"] for f in report["fixtures"] if f["origin"] == "responses"] == [
        "a.json:1"
    ]
    skipped = report["files"]["skipped"]
    assert {"path": "b.json", "reason": "larger than the 1 MiB file cap"} in skipped


@pytest.mark.parametrize(("count", "noted"), [(3, False), (4, True)])
def test_response_count_is_capped(tmp_path, monkeypatch, count, noted):
    monkeypatch.setattr(contract_draft, "MAX_RESPONSES", 3)
    root = _schema_app(tmp_path / "app")
    folder = _responses(tmp_path, {f"r{i}.json": GOOD for i in range(count)})

    report = build_report(root, "schema.json", folder)

    kept = [f for f in report["fixtures"] if f["origin"] == "responses"]
    assert len(kept) == 3
    reasons = [s["reason"] for s in report["files"]["skipped"]]
    assert any("more than 3 responses" in reason for reason in reasons) is noted


def test_symlinked_response_files_are_not_read(tmp_path):
    root = _schema_app(tmp_path / "app")
    outside = tmp_path / "outside.json"
    outside.write_text(GOOD)
    folder = _responses(tmp_path, {"ok.json": GOOD})
    (folder / "link.json").symlink_to(outside)

    report = build_report(root, "schema.json", folder)

    assert [f["source"] for f in report["fixtures"] if f["origin"] == "responses"] == [
        "ok.json:1"
    ]
    assert {"path": "link.json", "reason": "is a symlink"} in report["files"]["skipped"]


def test_missing_responses_path_is_an_error(tmp_path):
    with pytest.raises(ValueError, match="responses path does not exist"):
        build_report(_schema_app(tmp_path), "schema.json", tmp_path / "nope")


def test_empty_responses_folder_keeps_the_synthesized_fixture(tmp_path):
    folder = _responses(tmp_path, {})

    report = build_report(_schema_app(tmp_path / "app"), "schema.json", folder)

    assert [f["origin"] for f in report["fixtures"] if f["expect"] == "pass"] == [
        "synthesized"
    ]


def test_enum_of_objects_does_not_break_the_mutations(tmp_path):
    text = (
        '{"type": "object", "required": ["k"], "properties": {"k": '
        '{"type": "object", "enum": [{"a": 1}, {"b": 2}]}}}'
    )
    report = build_report(_schema_app(tmp_path, text), "schema.json")

    assert report["ok"] is True
    assert not any("wrong label" in f["name"] for f in report["fixtures"])


@pytest.mark.parametrize(
    "bounds",
    ['"minimum": 1.5', '"maximum": -2.5', '"minimum": 0.5, "maximum": 3.5'],
)
def test_integer_with_fractional_bounds_gets_an_integer_fixture(tmp_path, bounds):
    text = (
        '{"type": "object", "required": ["n"], "properties": '
        '{"n": {"type": "integer", ' + bounds + "}}}"
    )
    report = build_report(_schema_app(tmp_path, text), "schema.json")

    assert report["ok"] is True, report["todo"]


def test_schema_and_responses_report_is_deterministic(tmp_path):
    root = _schema_app(tmp_path / "app")
    folder = _responses(tmp_path, {"a.json": GOOD, "b.json": GOOD})

    first = json.dumps(build_report(root, "schema.json", folder))
    second = json.dumps(build_report(root, "schema.json", folder))

    assert first == second


def test_next_commands_keep_the_responses_option():
    report = {"ok": True, "written": None}

    assert contract_draft.next_commands(report, "app", "schema.json", "recorded") == [
        (
            "llm-preflight draft-contract app --target schema.json "
            "--responses recorded --output benchmark.json"
        )
    ]


def _accepts_response(report, value):
    evaluator = contract_draft.validation_evaluator(
        report["config"]["prompts"][0]["validation"]
    )
    return contract_draft._accepts(json.dumps(value), evaluator)


def test_pattern_properties_keep_additional_properties_false_from_rejecting_keys(
    tmp_path,
):
    text = (
        '{"type": "object", "properties": {"label": {"type": "string", '
        '"enum": ["a", "b"]}}, "patternProperties": {"^x_": {"type": "string"}}, '
        '"required": ["label"], "additionalProperties": false}'
    )
    report = build_report(_schema_app(tmp_path, text), "schema.json")

    assert "additionalProperties" not in _schema(report)
    assert {"patternProperties", "additionalProperties"} <= {
        i["construct"] for i in report["not_inferred"]
    }
    assert _accepts_response(report, {"label": "a", "x_1": "t"}) is True


def test_items_beside_prefix_items_is_not_written(tmp_path):
    text = (
        '{"type": "object", "properties": {"k": {"type": "array", '
        '"prefixItems": [{"type": "string"}], "items": {"type": "integer"}, '
        '"minItems": 1}}}'
    )
    report = build_report(_schema_app(tmp_path, text), "schema.json")

    assert _schema(report)["properties"]["k"] == {"type": "array", "minItems": 1}
    assert {"prefixItems", "items"} <= {i["construct"] for i in report["not_inferred"]}
    assert _accepts_response(report, {"k": ["a", 1]}) is True


@pytest.mark.parametrize(
    ("dialect", "written"),
    [
        ("http://json-schema.org/draft-07/schema#", False),
        ("http://json-schema.org/draft-04/schema#", False),
        ("", False),
        ("https://json-schema.org/draft/2019-09/schema", True),
        ("https://json-schema.org/draft/2020-12/schema", True),
    ],
)
def test_keywords_next_to_ref_are_written_only_where_the_draft_applies_them(
    tmp_path, dialect, written
):
    schema = {
        "type": "object",
        "properties": {
            "k": {"type": "string"},
            "r": {"$ref": "#/$defs/x", "type": "object", "required": ["label"]},
        },
        "$defs": {"x": {"type": "string"}},
    }
    if dialect:
        schema["$schema"] = dialect
    report = build_report(_schema_app(tmp_path, json.dumps(schema)), "schema.json")

    assert ("r" in _schema(report)["properties"]) is written
    assert any(i["construct"] == "$ref" for i in report["not_inferred"])
    if not written:
        assert _accepts_response(report, {"k": "v", "r": "x"}) is True


def test_hidden_files_and_folders_in_responses_are_listed_as_hidden(tmp_path):
    root = _schema_app(tmp_path / "app")
    folder = _responses(
        tmp_path, {"ok.json": GOOD, ".git/x.json": GOOD, "sub/.n.json": GOOD}
    )

    report = build_report(root, "schema.json", folder)

    skipped = {item["path"]: item["reason"] for item in report["files"]["skipped"]}
    assert skipped[".git"] == "hidden"
    assert skipped["sub/.n.json"] == "hidden"
    assert [f["source"] for f in report["fixtures"] if f["origin"] == "responses"] == [
        "ok.json:1"
    ]


def test_terminal_text_escapes_control_characters_but_json_does_not(tmp_path):
    schema = {
        "title": "T\x1b[2J\rX",
        "type": "object",
        "properties": {"k\x1b[31m": {"type": "string", "pattern": "a\rb"}},
    }
    report = build_report(_schema_app(tmp_path, json.dumps(schema)), "schema.json")

    text = contract_draft.format_report(report)

    assert report["ok"] is True
    assert "\x1b" not in text
    assert "\r" not in text
    assert "T\\x1b[2J\\rX" in text
    assert "$.k\\x1b[31m" in text
    assert report["target"]["name"] == "T\x1b[2J\rX"
    properties = _schema(report)["properties"]
    assert "k\x1b[31m" in properties
    assert "\x1b" not in json.dumps(report)


def test_terminal_text_escapes_python_model_names(tmp_path):
    root = _app(
        tmp_path,
        "from dataclasses import dataclass\n\n@dataclass\nclass Ticket:\n    ok: str\n",
    )
    report = build_report(root, "app.py:Ticket")
    report["rules"][0]["path"] = "$.bad\x1b[0m"

    assert "\x1b" not in contract_draft.format_report(report)


def _files(tmp_path: Path, files: dict[str, str]) -> Path:
    for name, source in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        _app(tmp_path, source, name)
    return tmp_path


def _not_inferred(report):
    return [item["construct"] for item in report["not_inferred"]]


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


_HEADER = "from pydantic import BaseModel\n\n"
_MODEL = "class Base(BaseModel):\n    {}: int\n\n"
_MID = "class Mid(Base):\n    z: int\n"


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


_OWN = _HEADER + _MODEL.format("own")
_TYPED = "class Mid(BaseModel):\n    z: int\n    f: Base\n"
_LISTED = "its imports lead to more than one class of this name"


def _from_base(report):
    """What the draft of Mid takes from Base, through its base or its field."""
    found = _schema(report)["properties"]
    return [
        *found.get("f", {}).get("properties", {}),
        *(k for k in found if k not in "zf"),
    ]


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
    assert (name, contract_draft._TOO_LONG) in [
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
    written = json.dumps(contract_draft._synth(schema), separators=(",", ":"))

    assert contract_draft._sample_size(schema, frozenset()) == len(written)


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
