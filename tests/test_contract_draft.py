import json
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

from llm_preflight import contract_draft
from llm_preflight.contract_draft import build_report
from llm_preflight.contracts import check_contract
from llm_preflight.runner import load_config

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
