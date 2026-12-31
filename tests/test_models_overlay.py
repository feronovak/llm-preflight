import io
import json
import os
import shlex
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from llm_preflight import cli, clock, mcp, model_data, pricing, reporting, retirements
from llm_preflight import compare as comparison
from llm_preflight import plan as planning
from llm_preflight.approval import create_approval_receipt
from llm_preflight.commands import init as init_command
from llm_preflight.commands import run as run_command
from llm_preflight.decision import build_decision, paired_by_route

TODAY = date(2026, 12, 23)
URL = "https://example.com/models"
DEFAULT = ".llm-preflight/models.json"


@pytest.fixture(autouse=True)
def project(tmp_path, monkeypatch):
    """A project directory as the working directory, on a fixed day."""

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(TODAY.year, TODAY.month, TODAY.day, tzinfo=tz)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: TODAY)
    monkeypatch.setattr(clock, "today_utc", lambda: TODAY)
    monkeypatch.setattr(clock, "datetime", Clock)
    return tmp_path


def _retirement(status="active", as_of="2026-12-20", **extra):
    return {"status": status, "as_of": as_of, "source_url": URL, **extra}


def _price(input_=7.0, output=9.0, as_of="2026-12-20", **extra):
    return {
        "input_cost_per_million": input_,
        "output_cost_per_million": output,
        "as_of": as_of,
        "source_url": URL,
        **extra,
    }


def _overlay(root, path=DEFAULT, **sections):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"schema_version": 1, **sections}))
    return target


def _config(root, *models, name="benchmark.json"):
    path = root / name
    path.write_text(
        json.dumps({"prompt": "Reply with ok.", "models": list(models)}),
        encoding="utf-8",
    )
    return path


def _model(model, provider="openai", **extra):
    return {"provider": provider, "model": model, **extra}


def _run(monkeypatch, capsys, *arguments):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *map(str, arguments)])
    try:
        cli.main()
        code = 0
    except SystemExit as exc:
        code = exc.code
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _plan(monkeypatch, capsys, config, *flags):
    code, out, err = _run(monkeypatch, capsys, config, "--dry-run", "--json", *flags)
    assert code == 0, err
    return json.loads(out)


def _verdict(plan, index=0):
    return plan["retirements"]["models"][index]


# --- the overlay wins and says so -----------------------------------------------


def test_overlay_row_wins_and_names_its_layer(project, monkeypatch, capsys):
    _overlay(
        project,
        retirements={"openai": {"gpt-4.1": _retirement("retired")}},
        prices={"openai": {"gpt-4.1": _price()}},
    )

    plan = _plan(monkeypatch, capsys, _config(project, _model("gpt-4.1")))

    assert _verdict(plan)["status"] == "retired"
    assert _verdict(plan)["data_source"] == "overlay"
    assert plan["models"][0]["input_cost_per_million"] == 7.0
    assert plan["models"][0]["pricing_metadata"] == {
        "source": "models overlay",
        "confidence": "user",
        "as_of": "2026-12-20",
        "source_url": URL,
    }


def test_the_overlay_does_not_outlive_the_command(project, monkeypatch, capsys):
    _overlay(project, retirements={"openai": {"gpt-4.1": _retirement("retired")}})

    _plan(monkeypatch, capsys, _config(project, _model("gpt-4.1")))

    assert model_data.active() is None
    assert (
        retirements.retirement_verdict("openai", "gpt-4.1", TODAY).get("data_source")
        is None
    )


def test_overlay_price_replaces_whole_row(project, monkeypatch, capsys):
    _overlay(project, prices={"anthropic": {"claude-mythos-5": _price()}})

    plan = _plan(
        monkeypatch,
        capsys,
        _config(project, _model("claude-mythos-5", "anthropic")),
    )

    assert "cached_input_cost_per_million" not in plan["models"][0]


def test_config_price_beats_overlay(project, monkeypatch, capsys):
    _overlay(project, prices={"openai": {"gpt-4.1": _price()}})
    owned = _model("gpt-4.1", input_cost_per_million=1, output_cost_per_million=2)

    plan = _plan(monkeypatch, capsys, _config(project, owned))

    assert plan["models"][0]["input_cost_per_million"] == 1
    assert plan["models"][0]["pricing_metadata"] == {"source": "user override"}


def test_overlay_price_keeps_the_custom_base_url_rule(project, monkeypatch, capsys):
    _overlay(project, prices={"openai": {"my-model": _price()}})
    routed = _model("my-model", base_url="https://proxy.example.com/v1")

    plan = _plan(monkeypatch, capsys, _config(project, routed))

    assert plan["models"][0]["pricing_metadata"] == {"source": "unknown"}


def test_overlay_price_change_applies_from_its_date(project, monkeypatch, capsys):
    change = {"from": "2026-12-23", "input_cost_per_million": 11.0}
    _overlay(project, prices={"openai": {"my-model": _price(change=change)}})

    plan = _plan(monkeypatch, capsys, _config(project, _model("my-model")))

    assert plan["models"][0]["input_cost_per_million"] == 11.0
    assert plan["models"][0]["output_cost_per_million"] == 9.0


def test_models_data_flag_replaces_the_default_file(project, monkeypatch, capsys):
    _overlay(project, prices={"openai": {"gpt-4.1": _price(input_=5.0)}})
    _overlay(project, "other.json", prices={"openai": {"gpt-5.5": _price()}})
    config = _config(project, _model("gpt-4.1"), _model("gpt-5.5"))

    plan = _plan(monkeypatch, capsys, config, "--models-data", "other.json")

    rates = {m["model"]: m["input_cost_per_million"] for m in plan["models"]}
    assert rates == {"gpt-4.1": 2.0, "gpt-5.5": 7.0}


def test_a_missing_models_data_file_exits_2(project, monkeypatch, capsys):
    config = _config(project, _model("gpt-4.1"))

    code, _, err = _run(
        monkeypatch, capsys, config, "--dry-run", "--models-data", "absent.json"
    )

    assert code == 2
    assert "absent.json" in err


def test_overlay_row_goes_stale_after_30_days(project, monkeypatch, capsys):
    _overlay(
        project,
        retirements={"openai": {"my-model": _retirement(as_of="2026-11-22")}},
    )

    plan = _plan(monkeypatch, capsys, _config(project, _model("my-model")))

    verdict = _verdict(plan)
    assert (verdict["status"], verdict["decision"]) == ("stale", "inconclusive")
    assert verdict["next_step"] == f"update {DEFAULT} or review {URL}"
    assert f"row in {DEFAULT} reviewed 2026-11-22" in verdict["reason"]


def test_expiry_notice_names_the_overlay_file(project, monkeypatch, capsys):
    _overlay(
        project,
        retirements={"openai": {"my-model": _retirement(as_of="2026-11-25")}},
    )
    config = _config(project, _model("my-model"))

    _, out, _ = _run(monkeypatch, capsys, config, "--dry-run")

    assert f"until you update {DEFAULT}" in out


def test_overlay_dated_row_joins_alias_lookup(project, monkeypatch, capsys):
    _overlay(
        project,
        retirements={"openai": {"my-model-2026-01-01": _retirement("retired")}},
    )

    plan = _plan(monkeypatch, capsys, _config(project, _model("my-model")))

    assert _verdict(plan)["status"] == "alias_unmapped"
    assert _verdict(plan)["data_source"] == "overlay"


def test_overlay_bedrock_key_matches_a_profile_id(project, monkeypatch, capsys):
    _overlay(
        project,
        retirements={"bedrock": {"US.vendor.Model-v1:0": _retirement("retired")}},
    )
    route = "https://bedrock-runtime.eu-west-1.amazonaws.com/openai/v1"
    config = _config(project, _model("eu.vendor.model-v1:0", "bedrock", base_url=route))

    plan = _plan(monkeypatch, capsys, config)

    assert _verdict(plan)["status"] == "retired"


def test_audit_skips_the_overlay_file(project, monkeypatch, capsys):
    _overlay(project, retirements={"openai": {"gpt-4-turbo": _retirement("retired")}})
    _overlay(
        project,
        "data/extra.json",
        retirements={"openai": {"gpt-4o": _retirement("retired")}},
    )
    (project / "app.py").write_text('MODEL = "gpt-4.1"\n')

    for flags in ((), ("--models-data", "data/extra.json")):
        _, out, _ = _run(monkeypatch, capsys, "--audit-source", ".", "--json", *flags)
        paths = {item["path"] for item in json.loads(out)["references"]}
        expected = {"app.py"} if flags else {"app.py", "data/extra.json"}
        assert paths == expected


def test_audit_marks_an_overlay_price(project, monkeypatch, capsys):
    _overlay(project, prices={"openai": {"gpt-9-house": _price()}})
    (project / "app.py").write_text('MODEL = "gpt-9-house"\n')

    _, out, _ = _run(monkeypatch, capsys, "--audit-source", ".", "--json")

    reference = json.loads(out)["references"][0]
    assert (reference["status"], reference["confidence"]) == (
        "pricing_known",
        "user_overlay",
    )


def test_migrate_reads_the_overlay(project, monkeypatch, capsys):
    _overlay(
        project,
        retirements={
            "openai": {"gpt-4.1": _retirement("retired", replacement="gpt-5.5")}
        },
    )
    config = _config(project, _model("gpt-4.1"))

    code, out, err = _run(monkeypatch, capsys, "migrate", config, "--json")

    assert code == 0, err
    assert json.loads(out)["decision"] == "fail"


# --- invalid overlays are never ignored ------------------------------------------


def _document(**sections):
    return json.dumps({"schema_version": 1, **sections})


def _retirement_document(model="m", **row):
    return _document(retirements={"openai": {model: {**_retirement(), **row}}})


def _price_document(model="m", provider="openai", **row):
    return _document(prices={provider: {model: {**_price(), **row}}})


def _price_tier(**more):
    return {"input_cost_per_million": 1, "output_cost_per_million": 2, **more}


def _rule_document(**fields):
    rule = {"match": "reads_first_block", "arguments": ["thinking.type"]}
    rule.update({"message": "m", "fix": "f", **fields})
    return _document(call_rules={"openai": {"responses": {"r": rule}}})


INVALID = {
    "not json": "{",
    "not an object": "[]",
    "no schema version": "{}",
    "schema version": json.dumps({"schema_version": 2}),
    "boolean schema version": json.dumps({"schema_version": True}),
    "unknown key": _document(extra={}),
    "unknown row key": _retirement_document(extra=1),
    "unknown provider": _document(prices={"nobody": {}}),
    "duplicate key": '{"schema_version": 1, "schema_version": 1}',
    "negative rate": _price_document(input_cost_per_million=-1),
    "infinite rate": _price_document(input_cost_per_million=float("inf")),
    "huge integer rate": _price_document(input_cost_per_million=10**400),
    "null input rate": _price_document(input_cost_per_million=None),
    "future as_of": _price_document(as_of="2999-01-01"),
    "compact as_of": _price_document(as_of="20261201"),
    "too large": _document() + " " * (1024 * 1024),
    "foundry price": _price_document(provider="foundry"),
    "shell characters in model": _retirement_document("a;rm"),
    "shell characters in replacement": _retirement_document(replacement="x $(touch y)"),
    "shell characters in routes_to": _retirement_document(routes_to="x`y`"),
    "http source": _retirement_document(source_url="http://example.com"),
    "source with a space": _retirement_document(source_url="https://a.com/ b"),
    "source with a control character": _retirement_document(
        source_url="https://a.com/\u001b[2J"
    ),
    "unknown status": _retirement_document(status="gone"),
    "null retirement date": _retirement_document(retirement_date=None),
    "redirected without route": _retirement_document(redirected=True),
    "colliding keys": _document(
        retirements={"openai": {"a": _retirement(), "A": _retirement()}}
    ),
    "regions outside bedrock": _retirement_document(regions=[]),
    "empty tiers": _price_document(pricing_tiers=[]),
    "tier without a limit before the last": _price_document(
        pricing_tiers=[_price_tier(), _price_tier(up_to_input_tokens=100)]
    ),
    "falling tier limits": _price_document(
        pricing_tiers=[
            _price_tier(up_to_input_tokens=200),
            _price_tier(up_to_input_tokens=100),
        ]
    ),
    "zero tier limit": _price_document(
        pricing_tiers=[_price_tier(up_to_input_tokens=0)]
    ),
    "fractional tier limit": _price_document(
        pricing_tiers=[_price_tier(up_to_input_tokens=1.5)]
    ),
    "off_only_without not an object": _rule_document(off_only_without=["a"]),
    "off_only_without not a name": _rule_document(off_only_without={"a": 1}),
    "forced_by not text": _rule_document(forced_by=1),
    "forced_values not names": _rule_document(forced_values="any"),
    "forced_with not names": _rule_document(forced_with=[]),
    "deep nesting": "[" * 100_000,
}


@pytest.mark.parametrize("name", sorted(INVALID))
def test_invalid_overlay_exits_2(project, monkeypatch, capsys, name):
    (project / ".llm-preflight").mkdir()
    (project / DEFAULT).write_text(INVALID[name])
    config = _config(project, _model("gpt-4.1"))

    code, out, err = _run(monkeypatch, capsys, config, "--dry-run")

    assert code == 2, out
    assert DEFAULT in err


@pytest.mark.parametrize("kind", ["directory", "dangling link", "not utf-8"])
def test_an_unreadable_overlay_exits_2(project, monkeypatch, capsys, kind):
    target = project / DEFAULT
    target.parent.mkdir()
    if kind == "directory":
        target.mkdir()
    elif kind == "dangling link":
        os.symlink("absent.json", target)
    else:
        target.write_bytes(b"\xff")
    config = _config(project, _model("gpt-4.1"))

    code, _, err = _run(monkeypatch, capsys, config, "--dry-run")

    assert code == 2
    assert DEFAULT in err


# --- commands that ignore the overlay --------------------------------------------


@pytest.mark.parametrize(
    "arguments",
    [("init", "starter.json"), ("pricing-refresh", "benchmark.json", "--offline")],
)
def test_commands_outside_the_overlay_do_not_read_it(
    project, monkeypatch, capsys, arguments
):
    (project / ".llm-preflight").mkdir()
    (project / DEFAULT).write_text("{")
    _config(project, _model("gpt-4.1"))

    code, _, err = _run(monkeypatch, capsys, *arguments)

    assert code == 0, err


# --- MCP ------------------------------------------------------------------------


def _call(workspace, name, **arguments):
    response = mcp._response(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        workspace,
    )
    return response["result"]


def test_mcp_reads_the_workspace_overlay(project):
    _overlay(project, retirements={"openai": {"gpt-4.1": _retirement("retired")}})
    _config(project, _model("gpt-4.1"))

    result = _call(project, "dry_run_plan", config="benchmark.json")

    assert result["structuredContent"]["retirements"]["decision"] == "fail"


def test_mcp_overlay_does_not_leak_between_calls(tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    for workspace in (first, second):
        workspace.mkdir()
        _config(workspace, _model("gpt-4.1"))
    _overlay(first, retirements={"openai": {"gpt-4.1": _retirement("retired")}})

    _call(first, "dry_run_plan", config="benchmark.json")
    result = _call(second, "dry_run_plan", config="benchmark.json")

    plan = result["structuredContent"]
    assert plan["models_data"] is None
    assert plan["retirements"]["models"][0]["data_source"] == "bundled"
    assert model_data.active() is None


def test_mcp_overlay_outside_workspace_is_refused(tmp_path):
    workspace = tmp_path / "workspace"
    (workspace / ".llm-preflight").mkdir(parents=True)
    _config(workspace, _model("gpt-4.1"))
    outside = _overlay(tmp_path, "outside.json")
    os.symlink(outside, workspace / DEFAULT)

    result = _call(workspace, "dry_run_plan", config="benchmark.json")

    assert result["isError"] is True
    assert "within the MCP workspace" in result["structuredContent"]["error"]


def test_mcp_invalid_overlay_is_a_tool_error(project):
    (project / ".llm-preflight").mkdir()
    (project / DEFAULT).write_text("{")
    _config(project, _model("gpt-4.1"))

    result = _call(project, "validate_config", config="benchmark.json")

    assert result["isError"] is True
    assert DEFAULT in result["structuredContent"]["error"]


# --- where the data came from, and how old it is --------------------------------


def test_overlay_clearing_a_retired_row_reports_bundled_status(
    project, monkeypatch, capsys
):
    _overlay(project, retirements={"openai": {"gpt-4-32k": _retirement()}})
    config = _config(project, _model("gpt-4-32k"))

    verdict = _verdict(_plan(monkeypatch, capsys, config))
    _, text, _ = _run(monkeypatch, capsys, config, "--dry-run")
    _, doctor, _ = _run(monkeypatch, capsys, config, "--doctor", "--json")

    assert (verdict["status"], verdict["bundled_status"]) == ("active", "retired")
    note = f"the row in {DEFAULT} overrides it"
    assert note in text
    assert any(note in c["message"] for c in json.loads(doctor)["checks"])


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        (_retirement("retired"), "retired"),
        (_retirement(as_of="2026-01-01"), "stale"),
    ],
    ids=["still-retired", "stale"],
)
def test_overlay_row_that_still_reports_a_finding_has_no_override_notice(
    project, monkeypatch, capsys, row, expected
):
    _overlay(project, retirements={"openai": {"gpt-4-32k": row}})
    config = _config(project, _model("gpt-4-32k"))

    verdict = _verdict(_plan(monkeypatch, capsys, config))
    _, text, _ = _run(monkeypatch, capsys, config, "--dry-run")
    _, doctor, _ = _run(monkeypatch, capsys, config, "--doctor", "--json")

    assert (verdict["status"], verdict["bundled_status"]) == (expected, "retired")
    assert "overrides it" not in text
    assert "overrides it" not in doctor


def test_data_source_and_age_in_each_json_output(project, monkeypatch, capsys):
    _overlay(
        project,
        retirements={"openai": {"my-model": _retirement()}},
        prices={"openai": {"my-model": _price()}},
    )
    config = _config(project, _model("my-model"), _model("gpt-4.1"))
    (project / "app.py").write_text('MODEL = "gpt-4.1"\n')
    age = (TODAY - date(2026, 12, 20)).days

    plan = _plan(monkeypatch, capsys, config)
    outputs = {
        "doctor": ["--doctor", "--json", config],
        "pricing": ["--pricing-check", config],
        "audit": ["--audit-source", ".", "--json"],
        "migrate": ["migrate", config, "--json"],
    }
    reports = {}
    for name, arguments in outputs.items():
        _, out, _ = _run(monkeypatch, capsys, *arguments)
        reports[name] = json.loads(out)

    assert plan["models_data"] == DEFAULT
    assert {r["models_data"] for r in reports.values()} == {DEFAULT}
    first, second = plan["retirements"]["models"]
    assert (first["data_source"], first["data_age_days"]) == ("overlay", age)
    assert second["data_source"] == "bundled" and second["data_age_days"] >= 0
    for coverage in (plan["pricing_coverage"], reports["pricing"]):
        layers = {m["model"]: m["data_source"] for m in coverage["models"]}
        assert layers == {"my-model": "overlay", "gpt-4.1": "bundled"}
    for verdict in (
        reports["doctor"]["retirement"]["models"][0],
        reports["migrate"]["models"][0],
    ):
        assert (verdict["data_source"], verdict["data_age_days"]) == ("overlay", age)
    assert reports["audit"]["references"][0]["retirement"]["data_source"] == "bundled"


def test_without_an_overlay_models_data_is_null(project, monkeypatch, capsys):
    plan = _plan(monkeypatch, capsys, _config(project, _model("not-a-model")))

    assert plan["models_data"] is None
    verdict = _verdict(plan)
    assert (verdict["data_source"], verdict["data_age_days"]) == (None, None)


# --- the plan hash --------------------------------------------------------------


def _hash(config_path, day=TODAY):
    config = json.loads(config_path.read_text())
    plan = planning.dry_run_plan(config, today=day)
    receipt = create_approval_receipt(
        plan, note="test", expires_at="2999-01-01T00:00:00+00:00"
    )
    return receipt["plan_sha256"]


def test_plan_hash_is_unchanged_without_an_overlay(project):
    plan = planning.dry_run_plan(
        json.loads(_config(project, _model("gpt-4.1")).read_text())
    )

    text = json.dumps(plan)
    for field in ("data_source", "data_age_days", "models_data", "replacement_chain"):
        assert field not in text


def test_receipt_survives_a_day_change_in_data_age(project, monkeypatch, capsys):
    _overlay(project, retirements={"openai": {"my-model": _retirement()}})
    config = _config(project, _model("my-model"))

    first = _plan(monkeypatch, capsys, config)
    with model_data.applied(model_data.find_overlay()):
        before = _hash(config, TODAY)
        after = _hash(config, TODAY + timedelta(days=1))

    assert _verdict(first)["data_age_days"] == 3
    assert before == after


def test_receipt_mismatches_when_an_overlay_row_answers(project):
    config = _config(project, _model("gpt-4.1"))
    bundled = _hash(config)
    row = retirements.PUBLIC_RETIREMENTS[("openai", "gpt-4.1")]
    _overlay(project, retirements={"openai": {"gpt-4.1": dict(row)}})

    with model_data.applied(model_data.find_overlay()):
        assert _hash(config) != bundled


def test_unselected_overlay_row_keeps_the_hash(project):
    config = _config(project, _model("gpt-4.1"))
    bundled = _hash(config)
    _overlay(
        project,
        retirements={"openai": {"other": _retirement("retired")}},
        prices={"openai": {"other": _price()}},
    )

    with model_data.applied(model_data.find_overlay()):
        assert _hash(config) == bundled


# --- replacement chains ---------------------------------------------------------


def _chain(project, monkeypatch, capsys, **rows):
    """Text of every surface for `old`, retired in favour of the rows given."""
    _overlay(project, retirements={"openai": rows})
    config = _config(project, _model("gpt-old"))
    (project / "app.py").write_text('MODEL = "gpt-old"\n')
    commands = {
        "audit": ["--audit-source", "."],
        "dry run": [config, "--dry-run"],
        "doctor": [config, "--doctor"],
        "migrate": ["migrate", config],
    }
    return {
        name: _run(monkeypatch, capsys, *arguments)[1]
        for name, arguments in commands.items()
    }


def _replaced_by(model):
    return _retirement("retired", replacement=model)


def test_replacement_chain_names_a_retired_replacement(project, monkeypatch, capsys):
    rows = {
        "gpt-old": _replaced_by("gpt-mid"),
        "gpt-mid": _replaced_by("gpt-new"),
        "gpt-new": _retirement(),
    }

    texts = _chain(project, monkeypatch, capsys, **rows)

    for name, text in texts.items():
        assert "gpt-mid (retired) -> gpt-new (active)" in text, name


def test_replacement_without_a_row_says_so(project, monkeypatch, capsys):
    texts = _chain(project, monkeypatch, capsys, **{"gpt-old": _replaced_by("gpt-x")})

    for name, text in texts.items():
        assert "gpt-x (no retirement row, not verified)" in text, name
        assert "gpt-x (unknown)" not in text, name


def test_replacement_cycle_stops(project):
    _overlay(
        project,
        retirements={
            "openai": {"gpt-a": _replaced_by("gpt-b"), "gpt-b": _replaced_by("gpt-a")}
        },
    )

    with model_data.applied(model_data.find_overlay()):
        chain = retirements.replacement_chain("openai", "gpt-a", "gpt-b", TODAY)

    assert chain == [{"model": "gpt-b", "status": "retired"}]


# --- aliases, profile IDs and persisted prices ----------------------------------


@pytest.mark.parametrize(
    "row_id", ["claude-opus-4-1-20250805", "claude-opus-4-1"], ids=["dated", "alias"]
)
def test_overlay_clearing_a_retired_alias_says_so(project, monkeypatch, capsys, row_id):
    _overlay(project, retirements={"anthropic": {row_id: _retirement()}})
    config = _config(project, _model("claude-opus-4-1", "anthropic"))

    verdict = _verdict(_plan(monkeypatch, capsys, config))
    _, text, _ = _run(monkeypatch, capsys, config, "--dry-run")
    _, doctor, _ = _run(monkeypatch, capsys, config, "--doctor", "--json")

    assert (verdict["status"], verdict["bundled_status"]) == ("active", "retired")
    note = f"the row in {DEFAULT} overrides it"
    assert note in text
    assert any(note in c["message"] for c in json.loads(doctor)["checks"])


@pytest.mark.parametrize(
    "replacement", ["us.vendor.mid-v1:0", "Vendor.Mid-v1:0", "vendor.mid-v1:0"]
)
def test_migrate_does_not_offer_a_retired_replacement_under_another_spelling(
    project, monkeypatch, capsys, replacement
):
    _overlay(
        project,
        retirements={
            "bedrock": {
                "vendor.old-v1:0": _replaced_by(replacement),
                "vendor.mid-v1:0": _retirement("retired"),
            }
        },
    )
    route = "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1"
    config = _config(project, _model("vendor.old-v1:0", "bedrock", base_url=route))

    _, out, err = _run(monkeypatch, capsys, "migrate", config, "--json")

    entry = json.loads(out)["models"][0]
    assert (entry["outcome"], entry["replacement_status"]) == (
        "replacement_unusable",
        "retired",
    ), err


def test_replay_does_not_keep_an_overlay_rate_under_the_bundled_label():
    model = {"provider": "cohere", "model": "command-r-plus-08-2024"}
    saved = {
        **model,
        "input_cost_per_million": 7.0,
        "output_cost_per_million": 9.0,
        "cached_input_cost_per_million": 0.001,
        "pricing_metadata": {"source": model_data.OVERLAY_SOURCE},
    }
    result = {
        "source_config": {"prompt": "hi", "models": [model]},
        "models": [model],
        "pricing_ledger": [saved],
    }

    config = comparison.replay_config(result)
    priced = pricing.resolve_pricing(config["models"])["models"][0]

    assert priced["pricing_metadata"]["source"] == "official snapshot"
    assert priced["input_cost_per_million"] == 2.5
    assert "cached_input_cost_per_million" not in priced


# --- pricing a priced row again -------------------------------------------------


def _bundled_price(provider, model):
    """An overlay row carrying exactly the bundled input and output rates."""
    row = pricing.apply_public_pricing({"provider": provider, "model": model})
    return _price(row["input_cost_per_million"], row["output_cost_per_million"])


def test_overlay_keeps_an_owner_write_rate_in_the_plan_maximum(
    project, monkeypatch, capsys
):
    price = _bundled_price("anthropic", "claude-opus-4-8")
    config = _config(
        project,
        _model("claude-opus-4-8", "anthropic", cache_write_input_cost_per_million=6.25),
    )
    config.write_text(
        json.dumps({**json.loads(config.read_text()), "prompt": "word " * 5000})
    )
    bundled = _plan(monkeypatch, capsys, config)

    _overlay(project, prices={"anthropic": {"claude-opus-4-8": price}})
    overlaid = _plan(monkeypatch, capsys, config)

    assert overlaid["models"][0]["pricing_metadata"]["source"] == "models overlay"
    assert (
        overlaid["maximum_estimated_cost_usd"] == bundled["maximum_estimated_cost_usd"]
    )


def test_overlay_keeps_owner_cache_rates_in_the_run_rows(project, monkeypatch, capsys):
    model = "mistral-small-2603"
    _overlay(project, prices={"mistral": {model: _bundled_price("mistral", model)}})
    rates = {
        "cached_input_cost_per_million": 0.02,
        "cache_write_input_cost_per_million": 0.2,
    }

    def refuse(request, timeout):
        raise OSError("blocked by test")

    monkeypatch.setenv("MISTRAL_API_KEY", "fake-key-for-test")
    monkeypatch.setattr("llm_preflight.transport.open_public_url", refuse)

    _code, out, err = _run(
        monkeypatch,
        capsys,
        _config(project, _model(model, "mistral", **rates)),
        "--json",
    )

    result = json.loads(out)
    row = result["pricing_ledger"][0]
    assert row["source"] == "models overlay", err
    assert {key: row.get(key) for key in rates} == rates


def test_replay_takes_no_rate_saved_from_an_older_overlay(project):
    model = {"provider": "cohere", "model": "command-r-plus-08-2024"}
    owner = {**model, "cache_write_input_cost_per_million": 3.0}
    saved = {
        **owner,
        "input_cost_per_million": 5.0,
        "output_cost_per_million": 6.0,
        "cached_input_cost_per_million": 0.001,
        "pricing_metadata": {"source": model_data.OVERLAY_SOURCE},
    }
    result = {
        "source_config": {"prompt": "hi", "models": [owner]},
        "models": [model],
        "pricing_ledger": [saved],
    }
    overlay = _overlay(
        project, prices={model["provider"]: {model["model"]: _price(7.0, 9.0)}}
    )

    config = comparison.replay_config(result)
    with model_data.applied(model_data.find_overlay(overlay)):
        priced = pricing.resolve_pricing(config["models"])["models"][0]

    assert priced["input_cost_per_million"] == 7.0
    assert priced["cache_write_input_cost_per_million"] == 3.0
    assert "cached_input_cost_per_million" not in priced


def test_replay_prices_a_discovered_model_without_a_namesake_rate(project):
    model = {"provider": "cohere", "model": "command-r-plus-08-2024", "name": "n"}
    namesake = {
        "provider": "openai",
        "model": "gpt-4.1",
        "name": "n",
        "input_cost_per_million": 100.0,
        "output_cost_per_million": 200.0,
    }
    saved = {
        **model,
        "input_cost_per_million": 5.0,
        "output_cost_per_million": 6.0,
        "pricing_metadata": {"source": model_data.OVERLAY_SOURCE},
    }
    result = {
        "source_config": {"prompt": "hi", "models": [namesake]},
        "models": [model],
        "pricing_ledger": [saved],
    }

    config = comparison.replay_config(result)
    priced = pricing.resolve_pricing(config["models"])["models"][0]

    assert priced["pricing_metadata"]["source"] == "official snapshot"
    assert priced["input_cost_per_million"] == 2.5


# --- an overlay must not quietly drop a bundled retirement ----------------------


@pytest.mark.parametrize("flags", [["--dry-run"], ["--doctor"]])
def test_an_overlay_without_the_region_says_it_drops_a_retirement(
    project, monkeypatch, capsys, flags
):
    model = "anthropic.claude-sonnet-4-20250514-v1:0"
    other_region = {
        "regions": ["eu-west-1"],
        "status": "retired",
        "retirement_date": "2026-10-14",
    }
    _overlay(
        project,
        retirements={
            "bedrock": {model: _retirement("retired", regions=[other_region])}
        },
    )
    config = _config(
        project,
        _model(
            model,
            "bedrock",
            base_url="https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1",
        ),
    )
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "fake-key-for-test")

    _code, out, err = _run(monkeypatch, capsys, config, *flags)

    assert "is retired in the bundled snapshot" in out, err


# --- printed follow-up commands keep the models data file -----------------------


def _retiring_overlay(project, path):
    return _overlay(
        project,
        path,
        retirements={
            "openai": {"gpt-4.1": _retirement("retired", replacement="gpt-5.5")}
        },
    )


@pytest.mark.parametrize(
    "path,flag",
    [("my rows.json", " --models-data 'my rows.json'"), (DEFAULT, "")],
)
def test_migrate_commands_carry_the_models_data_file(
    project, monkeypatch, capsys, path, flag
):
    _retiring_overlay(project, path)
    flags = ["--models-data", path] if flag else []
    config = _config(project, _model("gpt-4.1"))
    output = project / "candidate.json"
    command = ["migrate", config, "--output", output, "--json", *flags]

    _code, out, err = _run(monkeypatch, capsys, *command)
    approval = json.loads(out)["approval"]
    output.write_text("{}")
    _code, changed, err = _run(
        monkeypatch,
        capsys,
        *command,
        "--verify-approval-receipt",
        project / "candidate.approval.json",
    )

    printed = [approval["record_command"], approval["run_command"]]
    printed += [s for s in json.loads(changed)["next_steps"] if "--replace" in s]
    assert len(printed) == 3, err
    for text in printed:
        assert ("--models-data" in text) == bool(flag), text
        assert flag in text


def test_dry_run_migrate_pointer_carries_the_models_data_file(
    project, monkeypatch, capsys
):
    _retiring_overlay(project, "rows.json")
    config = _config(project, _model("gpt-4.1"))

    _code, out, err = _run(
        monkeypatch, capsys, config, "--dry-run", "--models-data", "rows.json"
    )

    pointer = next(
        line for line in out.splitlines() if line.startswith("Next: preview")
    )
    assert pointer.endswith("--models-data rows.json"), err


def test_change_plan_commands_carry_the_models_data_file(project):
    overlay = model_data.find_overlay(_retiring_overlay(project, "rows.json"))
    config = _config(project, _model("gpt-4.1"))

    with model_data.applied(overlay):
        commands = run_command._change_plan_commands(
            json.loads(config.read_text()), config
        )

    assert all(f"--models-data {overlay.label}" in command for command in commands)


def _printed_commands(monkeypatch, capsys, config, *flags):
    """Every retirement next command each command prints, in text and JSON."""
    found = {}
    for name, arguments in {
        "audit": ["--audit-source", "."],
        "doctor": [config, "--doctor"],
        "dry-run": [config, "--dry-run"],
        "migrate": ["migrate", config],
    }.items():
        _, out, err = _run(monkeypatch, capsys, *arguments, "--json", *flags)
        payload = json.loads(out)
        commands = []
        _collect_commands(payload, commands)
        assert commands, (name, err)
        _, text, _ = _run(monkeypatch, capsys, *arguments, *flags)
        lines = [line for line in text.splitlines() if "llm-preflight --quick" in line]
        assert lines, (name, text)
        found[name] = commands + lines
    return found


def _collect_commands(value, found):
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        for item in value:
            _collect_commands(item, found)
    elif isinstance(value, str) and "llm-preflight --quick" in value:
        found.append(value)


@pytest.mark.parametrize(
    "path,named,flag",
    [
        ("my rows.json", True, " --models-data 'my rows.json'"),
        ("sub/rows.json", True, " --models-data sub/rows.json"),
        (DEFAULT, True, f" --models-data {DEFAULT}"),
        (DEFAULT, False, ""),
    ],
)
def test_next_command_carries_the_models_data_file(
    project, monkeypatch, capsys, path, named, flag
):
    _retiring_overlay(project, path)
    (project / "app.py").write_text('MODEL = "gpt-4.1"\n')
    config = _config(project, _model("gpt-4.1"))
    flags = ["--models-data", path] if named else []

    printed = _printed_commands(monkeypatch, capsys, config, *flags)

    for name, commands in printed.items():
        for command in commands:
            assert command.endswith(f"--dry-run{flag}"), (name, command)


def test_next_command_carries_an_absolute_models_data_path(
    project, monkeypatch, capsys
):
    rows = _retiring_overlay(project, "rows.json")
    config = _config(project, _model("gpt-4.1"))

    plan = _plan(monkeypatch, capsys, config, "--models-data", rows)

    assert _verdict(plan)["next_command"].endswith(
        f"--dry-run --models-data {shlex.quote(str(rows))}"
    )


def test_next_command_escapes_a_control_character_in_the_path(project):
    rows = _retiring_overlay(project, "ro\tws.json")

    with model_data.applied(model_data.find_overlay(Path(rows.name))):
        command = retirements.next_command("openai", "gpt-4.1", "gpt-5.5")

    assert command.endswith(" --models-data 'ro\\tws.json'")


def test_next_command_masks_a_credential_shaped_path(project, monkeypatch, capsys):
    # Built here, so the secret scan sees no credential in this file.
    credential = "sk-" + "a1b2" * 6
    path = f"{credential}.json"
    _retiring_overlay(project, path)
    (project / "app.py").write_text('MODEL = "gpt-4.1"\n')
    config = _config(project, _model("gpt-4.1"))

    printed = _printed_commands(monkeypatch, capsys, config, "--models-data", path)

    for name, commands in printed.items():
        for command in commands:
            assert credential not in command, (name, command)
            assert "[REDACTED]" in command, (name, command)


def test_next_command_with_a_leading_dash_path_runs(project, monkeypatch, capsys):
    _retiring_overlay(project, "-rows.json")
    config = _config(project, _model("gpt-4.1"))
    first = _plan(monkeypatch, capsys, config, "--models-data=-rows.json")

    command = _verdict(first)["next_command"]
    code, out, err = _run(monkeypatch, capsys, *shlex.split(command)[1:], "--json")

    assert command.endswith(" --models-data ./-rows.json")
    assert code == 0, err
    assert _verdict(json.loads(out))["status"] == _verdict(first)["status"]


def test_next_command_plans_on_the_same_rows(project, monkeypatch, capsys):
    _retiring_overlay(project, "my rows.json")
    config = _config(project, _model("gpt-4.1"))
    first = _plan(monkeypatch, capsys, config, "--models-data", "my rows.json")

    printed = shlex.split(_verdict(first)["next_command"])[1:]
    code, out, err = _run(monkeypatch, capsys, *printed, "--json")

    assert code == 0, err
    second = json.loads(out)
    assert second["models_data"] == first["models_data"]
    for key in ("status", "data_source"):
        assert _verdict(second)[key] == _verdict(first)[key]


def test_replacement_already_in_the_plan_still_gets_no_next_command(
    project, monkeypatch, capsys
):
    _retiring_overlay(project, "rows.json")
    config = _config(project, _model("gpt-4.1"), _model("gpt-5.5"))

    plan = _plan(monkeypatch, capsys, config, "--models-data", "rows.json")

    assert "next_command" not in _verdict(plan)


def _hash_with(config, path):
    with model_data.applied(model_data.find_overlay(path and Path(path))):
        return _hash(config)


def test_plan_hash_ignores_the_models_data_path(project):
    config = _config(project, _model("gpt-4.1"))
    for path in ("rows.json", "my rows.json", DEFAULT):
        _retiring_overlay(project, path)

    hashes = {_hash_with(config, path) for path in ("rows.json", "my rows.json", None)}

    assert len(hashes) == 1


def test_plan_hash_with_an_overlay_is_pinned(project):
    """The hash of this plan on this day; the flag adds nothing to it."""
    _retiring_overlay(project, "rows.json")
    config = _config(project, _model("gpt-4.1"))
    recorded = "4d3a3b61c183f373be602aed5046e930de8e76d75d6b5835ddac3ee7dcd30157"  # pragma: allowlist secret

    assert _hash_with(config, "rows.json") == recorded


# --- init's retired-model warning reads the overlay -----------------------------


def _init(monkeypatch, capsys, provider, model):
    return _run(
        monkeypatch,
        capsys,
        "init",
        "--template",
        "provider",
        "--provider",
        provider,
        "--model",
        model,
        "--api-key-env",
        "EXAMPLE_KEY",
    )


def test_init_warns_from_the_overlay(project, monkeypatch, capsys):
    _overlay(project, retirements={"openai": {"gpt-4.1": _retirement("retired")}})

    code, _out, err = _init(monkeypatch, capsys, "openai", "gpt-4.1")

    assert code == 0, err
    assert "Warning: openai:gpt-4.1 is retired" in err


def test_init_says_when_the_overlay_drops_a_retirement(project, monkeypatch, capsys):
    _overlay(project, retirements={"gemini": {"gemini-2.5-pro": _retirement("active")}})

    code, _out, err = _init(monkeypatch, capsys, "gemini", "gemini-2.5-pro")

    assert code == 0, err
    assert "gemini:gemini-2.5-pro is retired in the bundled snapshot" in err


def test_init_writes_nothing_with_an_invalid_overlay(project, monkeypatch, capsys):
    _overlay(project, retirements={"openai": {"gpt-4.1": {"status": "gone"}}})

    code, _out, err = _init(monkeypatch, capsys, "openai", "gpt-4.1")

    assert code == 2
    assert "models data" in err
    assert not (project / "benchmark.json").exists()


@pytest.mark.parametrize(
    "model, input_, output",
    [("gpt-6.2-cyber", 50.0, 250.0), ("gpt-6.1-sol", 60.0, 300.0)],
)
def test_init_fits_the_starter_to_the_overlay_price(
    project, monkeypatch, capsys, model, input_, output
):
    row = _price(input_, output, cache_write_input_cost_per_million=input_ * 1.25)
    _overlay(project, prices={"openai": {model: row}})

    code, _out, err = _init(monkeypatch, capsys, "openai", model)

    assert code == 0, err
    starter = json.loads((project / "benchmark.json").read_text())
    assert starter["request"]["max_output_tokens"] < 128
    plan = _plan(monkeypatch, capsys, project / "benchmark.json")
    assert plan["maximum_estimated_cost_usd"] <= 0.05


def test_init_keeps_the_default_limit_when_no_limit_fits(project, monkeypatch, capsys):
    row = _price(400.0, 2000.0, cache_write_input_cost_per_million=500.0)
    _overlay(project, prices={"openai": {"gpt-6.2-cyber": row}})

    code, _out, err = _init(monkeypatch, capsys, "openai", "gpt-6.2-cyber")

    assert code == 0, err
    starter = json.loads((project / "benchmark.json").read_text())
    assert starter["request"]["max_output_tokens"] == 128
    code, _out, err = _run(monkeypatch, capsys, "benchmark.json", "--dry-run")
    assert code == 2
    assert "exceeds max_estimated_cost_usd" in err


def _starter(root):
    return json.loads((root / "benchmark.json").read_text())


@pytest.mark.parametrize(
    "provider, model, extra",
    [
        ("openai", "gpt-6.1-sol", {}),
        ("openai", "gpt-7", {}),
        ("openrouter", "openai/gpt-6.1-sol", {}),
        ("openai", "gpt-6.1-sol", {"cache_write_input_cost_per_million": None}),
    ],
    ids=["gpt-6.1", "gpt-7", "openrouter", "null-rate"],
)
def test_init_starter_turns_off_an_unrated_write(
    project, monkeypatch, capsys, provider, model, extra
):
    _overlay(project, prices={provider: {model: _price(**extra)}})

    code, _out, err = _init(monkeypatch, capsys, provider, model)

    assert code == 0, err
    assert "Warning" not in err
    starter = _starter(project)
    assert starter["request"]["provider_options"] == {
        provider: {"prompt_cache_options": {"mode": "explicit"}}
    }
    assert starter["max_estimated_cost_usd"] == 0.05
    assert starter["max_requests"] == 3
    for flags in ((), ("--smoke",)):
        plan = _plan(monkeypatch, capsys, project / "benchmark.json", *flags)
        assert 0 < plan["maximum_estimated_cost_usd"] <= 0.05


def test_init_fits_the_limit_after_turning_off_the_write(project, monkeypatch, capsys):
    _overlay(project, prices={"openai": {"gpt-6.1-sol": _price(60.0, 300.0)}})

    code, _out, err = _init(monkeypatch, capsys, "openai", "gpt-6.1-sol")

    assert code == 0, err
    assert _starter(project)["request"]["max_output_tokens"] < 128
    plan = _plan(monkeypatch, capsys, project / "benchmark.json")
    assert plan["maximum_estimated_cost_usd"] <= 0.05


RESPONSES_ONLY = [
    "gpt-5.6-cyber",
    "gpt-6-cyber",
    "gpt-6.2-cyber",
    "gpt-daybreak-blue-latest",
    "gpt-daybreak-red-latest",
]


@pytest.mark.parametrize("model", RESPONSES_ONLY)
def test_init_says_why_a_responses_starter_is_refused(
    project, monkeypatch, capsys, model
):
    _overlay(project, prices={"openai": {model: _price()}})

    code, _out, err = _init(monkeypatch, capsys, "openai", model)

    assert code == 0, err
    assert "provider_options" not in _starter(project)["request"]
    assert f"Warning: the cost limit in this starter refuses it: openai:{model}" in err
    assert "cache_write_input_cost_per_million" in err
    assert DEFAULT in err
    assert "--force" in err
    code, _out, err = _run(monkeypatch, capsys, "benchmark.json", "--dry-run")
    assert code == 2
    assert "a cache write the model makes" in err


@pytest.mark.parametrize("model", RESPONSES_ONLY)
def test_init_follows_its_own_advice(project, monkeypatch, capsys, model):
    _overlay(project, prices={"openai": {model: _price()}})
    _init(monkeypatch, capsys, "openai", model)
    row = _price(cache_write_input_cost_per_million=8.75)
    _overlay(project, prices={"openai": {model: row}})

    code, _out, err = _run(
        monkeypatch,
        capsys,
        *("init", "--template", "provider", "--provider", "openai"),
        *("--model", model, "--api-key-env", "EXAMPLE_KEY", "--force"),
    )

    assert code == 0, err
    warnings = [line for line in err.splitlines() if "Warning" in line]
    if model.startswith("gpt-daybreak-"):
        assert len(warnings) == 1, err
        assert warnings[0].startswith(f"Warning: openai:{model} is retiring")
    else:
        assert not warnings, err
    _plan(monkeypatch, capsys, project / "benchmark.json")


@pytest.mark.parametrize(
    "provider, model, row",
    [
        ("openai", "gpt-6.1-sol", _price(cache_write_input_cost_per_million=8.75)),
        ("openai", "gpt-5.5", _price()),
        ("anthropic", "claude-sonnet-5", _price()),
        ("qwen", "qwen4-max", _price()),
        ("openai", "gpt-unpriced", None),
    ],
    ids=["rated", "gpt-5.5", "anthropic", "qwen", "unpriced"],
)
def test_init_leaves_other_starters_alone(
    project, monkeypatch, capsys, provider, model, row
):
    if row is not None:
        _overlay(project, prices={provider: {model: row}})

    code, _out, err = _init(monkeypatch, capsys, provider, model)

    assert code == 0, err
    assert "refuses it" not in err
    request = _starter(project)["request"]
    assert request == {
        "temperature": 0,
        "max_output_tokens": request["max_output_tokens"],
    }


def test_init_says_when_a_stale_overlay_row_covers_a_retirement(
    project, monkeypatch, capsys
):
    row = _retirement("active", as_of="2026-11-01")
    _overlay(project, retirements={"gemini": {"gemini-2.5-pro": row}})

    code, _out, err = _init(monkeypatch, capsys, "gemini", "gemini-2.5-pro")

    assert code == 0, err
    assert "gemini:gemini-2.5-pro is retired in the bundled snapshot" in err
    assert "stale" in err


# --- the overlay under the source scan and the unknown write rate ---------------


def test_audit_names_a_model_only_the_overlay_holds(project, monkeypatch, capsys):
    _overlay(
        project,
        retirements={"openai": {"house-model-1": _retirement("retired")}},
    )
    (project / "app.py").write_text('MODEL = "house-model-1"\n')

    code, out, err = _run(monkeypatch, capsys, "--audit-source", ".", "--json")

    assert code == 0, err
    (reference,) = json.loads(out)["references"]
    assert reference["model"] == "house-model-1"
    assert reference["provider"] == "openai"
    assert reference["retirement"]["status"] == "retired"


def test_an_overlay_null_write_rate_states_none_like_a_bundled_one(project):
    model = {"provider": "qwen", "model": "qwen4-max"}
    bundled = pricing.apply_public_pricing(model)
    path = _overlay(
        project,
        prices={
            "qwen": {
                "qwen4-max": _price(1.5, 4.5, cache_write_input_cost_per_million=None)
            }
        },
    )

    with model_data.applied(model_data.find_overlay(path)):
        overlaid = pricing.apply_public_pricing(model)

    assert pricing.sets_write_rate(overlaid) is pricing.sets_write_rate(bundled)
    assert pricing.sets_write_rate(overlaid) is False


# --- the bundle decides which provider a bare ID belongs to ---------------------


def _audit_one(project, monkeypatch, capsys, model):
    (project / "app.py").write_text(f'MODEL = "{model}"\n')
    code, out, err = _run(monkeypatch, capsys, "--audit-source", ".", "--json")
    assert code == 0, err
    report = json.loads(out)
    (reference,) = report["references"]
    return report, reference


def test_another_providers_overlay_row_keeps_a_bundled_retirement(
    project, monkeypatch, capsys
):
    _overlay(
        project,
        retirements={"openrouter": {"open-mistral-nemo": _retirement("active")}},
        prices={"openrouter": {"open-mistral-nemo": _price()}},
    )

    report, reference = _audit_one(project, monkeypatch, capsys, "open-mistral-nemo")

    assert report["decision"] == "fail"
    assert reference["provider"] == "mistral"
    assert reference["retirement"]["status"] == "retired"


def test_a_same_provider_overlay_row_still_wins_in_the_audit(
    project, monkeypatch, capsys
):
    _overlay(
        project,
        retirements={"mistral": {"open-mistral-nemo": _retirement("active")}},
    )

    _report, reference = _audit_one(project, monkeypatch, capsys, "open-mistral-nemo")

    assert reference["retirement"]["status"] == "active"
    assert reference["retirement"]["data_source"] == "overlay"


@pytest.mark.parametrize(
    "section,provider,key,written",
    [
        ("prices", "openai", "House-Model-1", "house-model-1"),
        ("prices", "bedrock", "vendor.house-v1:0", "vendor.house-v1:0"),
        ("retirements", "foundry", "house-model-1", "house-model-1"),
    ],
)
def test_audit_names_every_id_the_overlay_holds(
    project, monkeypatch, capsys, section, provider, key, written
):
    row = _price() if section == "prices" else _retirement()
    _overlay(project, **{section: {provider: {key: row}}})

    _report, reference = _audit_one(project, monkeypatch, capsys, written)

    assert reference["model"] == written


def _behaviour(rule, entry):
    row = {"as_of": "2026-12-20", rule: entry}
    return {"behaviours": {"anthropic": {"claude-x": row}}}


def _refused(rule="thinking_type", **change):
    refusal = {
        "accepted": ["disabled"],
        "argument": "output_config.effort",
        "values": ["max"],
        "source_url": URL,
        **change,
    }
    accepts = {"thinking.type": ["disabled"]} if rule == "thinking_type" else False
    entry = {"accepts": accepts, "source_url": URL, "refused_with": refusal}
    return _behaviour(rule, entry)


def test_a_refused_with_condition_is_accepted(project):
    model_data.load_overlay(_overlay(project, **_refused()), DEFAULT)


def test_a_wrong_sdk_argument_is_refused(project):
    refusal = {
        "argument": "output_config.format",
        "sdk_argument": "output format",
        "source_url": URL,
    }
    entry = {"accepts": True, "source_url": URL, "refused_with": refusal}
    path = _overlay(project, **_behaviour("assistant_prefill", entry))

    with pytest.raises(ValueError, match="sdk_argument must be a list of names"):
        model_data.load_overlay(path, DEFAULT)


def _call_rule(name, match, argument):
    rule = {"match": match, "arguments": [argument], "message": "m", "fix": "f"}
    return {"call_rules": {"anthropic": {"messages": {name: rule}}}}


@pytest.mark.parametrize(
    ("sections", "message"),
    [
        (_behaviour("nope", {}), "unknown rule"),
        (
            _behaviour(
                "sampling_parameters",
                {"accepts": {"temperature": []}, "source_url": URL},
            ),
            "every argument",
        ),
        (_behaviour("assistant_prefill", {"accepts": False}), "source_url"),
        (_refused("assistant_prefill"), "needs a rule that matches"),
        (_refused(accepted="disabled"), "must be a list of names"),
        (_refused(argument="a b"), "must be a list of names"),
        (_refused(values=[]), "must be a list of names"),
        (_refused(source_url="http://a.test"), "https URL"),
        (_refused(extra=1), "unknown keys"),
        (_call_rule("mine", "regex", "x"), "match must be one of"),
        (
            _call_rule("assistant_prefill", "arguments_together", "messages"),
            "cannot change",
        ),
    ],
)
def test_invalid_call_sections_are_refused(project, sections, message):
    path = _overlay(project, **sections)

    with pytest.raises(ValueError, match=message):
        model_data.load_overlay(path, DEFAULT)


@pytest.mark.parametrize("priced_from_bundle_first", [False, True])
def test_overlay_price_takes_no_cached_rate_from_the_bundled_row(
    priced_from_bundle_first, project
):
    model = _model("gpt-4.1")
    if priced_from_bundle_first:
        model = pricing.resolve_pricing([model])["models"][0]
    bundled = pricing.resolve_pricing([_model("gpt-4.1")])["models"][0]
    assert "cached_input_cost_per_million" in bundled
    _overlay(project, prices={"openai": {"gpt-4.1": _price()}})

    with model_data.applied(model_data.find_overlay()):
        priced = pricing.resolve_pricing([model])["models"][0]

    assert priced["input_cost_per_million"] == 7.0
    assert "cached_input_cost_per_million" not in priced


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("verify", {"record": "missing.preflight.json"}),
        ("gate", {"records": ["missing.preflight.json"], "config": "benchmark.json"}),
    ],
)
def test_mcp_judging_tools_do_not_read_the_workspace_overlay(tool, arguments, project):
    (project / ".llm-preflight").mkdir()
    (project / DEFAULT).write_text("{")
    _config(project, _model("gpt-4.1"))

    result = _call(project, tool, **arguments)

    assert "models.json" not in json.dumps(result)


@pytest.fixture
def retiring_row(monkeypatch):
    """A bundled row with an announced retirement that stays ahead of any clock."""
    row = _retirement("deprecated", retirement_date="2999-01-01")
    monkeypatch.setitem(
        retirements.PUBLIC_RETIREMENTS, ("openai", "gpt-going-test"), row
    )
    return "gpt-going-test"


@pytest.mark.parametrize(
    "command", ["audit", "dry-run", "doctor", "doctor-json", "migrate", "init"]
)
def test_overlay_clearing_a_retiring_row_says_so(
    command, project, retiring_row, monkeypatch, capsys
):
    _overlay(project, retirements={"openai": {retiring_row: _retirement()}})
    config = _config(project, _model(retiring_row))
    source = project / "src"
    source.mkdir()
    (source / "app.py").write_text(f'MODEL = "{retiring_row}"\n')
    arguments = {
        "audit": ["--audit-source", source],
        "dry-run": [config, "--dry-run"],
        "doctor": [config, "--doctor"],
        "doctor-json": [config, "--doctor", "--json"],
        "migrate": ["migrate", config],
        "init": [
            *("init", "new.json", "--template", "provider", "--provider", "openai"),
            *("--model", retiring_row, "--api-key-env", "SOME_VAR"),
        ],
    }[command]

    _, out, err = _run(monkeypatch, capsys, *arguments)

    note = (
        f"openai:{retiring_row} is retiring in the bundled snapshot; "
        f"the row in {DEFAULT} overrides it"
    )
    if command == "doctor-json":
        checks = json.loads(out)["checks"]
        assert [c["severity"] for c in checks if c["message"] == note] == ["warning"]
    else:
        assert note in out + err


def test_init_warns_when_stale_row_replaces_retiring_model(
    project, retiring_row, monkeypatch, capsys
):
    row = _retirement("active", as_of="2026-11-01")
    _overlay(project, retirements={"openai": {retiring_row: row}})

    code, _out, err = _init(monkeypatch, capsys, "openai", retiring_row)

    assert code == 0, err
    assert (
        f"openai:{retiring_row} is retiring in the bundled snapshot; "
        f"the row in {DEFAULT} is stale" in err
    )


@pytest.mark.parametrize("command", ["audit", "doctor", "dry-run", "migrate"])
def test_stale_overlay_row_keeps_an_unmapped_alias_blocking(
    command, project, monkeypatch, capsys
):
    candidates = ["claude-x-1-20260101", "claude-x-1-20260601"]
    monkeypatch.setattr(
        retirements,
        "PUBLIC_RETIREMENTS",
        {
            ("anthropic", candidates[0]): _retirement("retired"),
            ("anthropic", candidates[1]): _retirement(),
        },
    )
    monkeypatch.setenv("SOME_VAR", "dummy")
    model = _model("claude-x-1", "anthropic", api_key_env="SOME_VAR")
    config = _config(project, model)
    source = project / "src"
    source.mkdir()
    (source / "app.py").write_text('MODEL = "claude-x-1"\n')
    arguments = {
        "audit": ["--audit-source", source],
        "doctor": [config, "--doctor"],
        "dry-run": [config, "--dry-run"],
        "migrate": ["migrate", config],
    }[command]

    without_file, _, _ = _run(monkeypatch, capsys, *arguments, "--ci")
    _overlay(
        project,
        retirements={"anthropic": {"claude-x-1": _retirement(as_of="2026-11-01")}},
    )
    with_file, _, err = _run(monkeypatch, capsys, *arguments, "--ci")
    _, out, _ = _run(monkeypatch, capsys, *arguments, "--json")

    assert (without_file, with_file) == (3, 3), err
    assert "stale" not in err
    report = json.loads(out)
    verdict = {
        "audit": lambda: report["references"][0]["retirement"],
        "doctor": lambda: report["retirement"]["models"][0],
        "dry-run": lambda: report["retirements"]["models"][0],
        "migrate": lambda: report["models"][0],
    }[command]()
    assert verdict["status"] == "stale"
    assert verdict["alias_candidates"] == candidates


@pytest.mark.parametrize(
    "name,text,model,provider",
    [
        # A route's provider outweighs a row for the whole ID.
        ("app.yaml", "model: openai/house-9\n", "openai/house-9", "openai"),
        # So it does on a route without a provider, away from a model key.
        ("app.py", 'NOTE = "azure/gpt-9-house"\n', "azure/gpt-9-house", None),
        ("app.yaml", "model: azure/gpt-9-house\n", "azure/gpt-9-house", "qwen"),
    ],
    ids=["route names a provider", "family string", "model key"],
)
def test_a_row_for_a_routed_id_names_its_provider_only_at_a_model_key(
    project, monkeypatch, capsys, name, text, model, provider
):
    _overlay(project, prices={"qwen": {model: _price()}})
    (project / name).write_text(text)

    _, out, _ = _run(monkeypatch, capsys, "--audit-source", ".", "--json")

    (reference,) = json.loads(out)["references"]
    assert reference["provider"] == provider


def test_a_routed_target_needs_a_name_that_says_its_provider(
    project, monkeypatch, capsys
):
    bundled = json.loads(model_data.bundled_text())["behaviours"]["anthropic"]
    row = {**bundled["claude-sonnet-5-6"], "as_of": "2026-12-20"}
    _overlay(project, behaviours={"anthropic": {"house-model": row}})
    (project / "app.py").write_text("import anthropic\n")
    audit = ("--audit-source", ".", "--to")

    bare, _, _ = _run(monkeypatch, capsys, *audit, "house-model")
    routed, _, err = _run(monkeypatch, capsys, *audit, "models/house-model")

    assert bare == 0
    assert routed == 2
    assert "no behaviour row" in err


# --- a credential-shaped path is masked in output ---------------------------------

# Built from parts so the secret scan does not read the source as a credential.
SECRET = "sk-" + "Zz9" * 8  # pragma: allowlist secret
SECRET_PATH = f"{SECRET}/rows.json"


def _named_outputs(monkeypatch, capsys, root, path, command, *, as_of="2026-12-20"):
    """Run one command on a named file that clears a bundled retirement."""
    _overlay(
        root,
        path,
        retirements={"openai": {"gpt-4-32k": _retirement(as_of=as_of)}},
        prices={"openai": {"gpt-4-32k": _price()}},
    )
    config = _config(root, _model("gpt-4-32k"))
    (root / "app.py").write_text('MODEL = "gpt-4-32k"\n')
    arguments = {
        "doctor": [config, "--doctor"],
        "audit": ["--audit-source", "."],
        "audit-ci": ["--audit-source", ".", "--ci"],
        "dry-run": [config, "--dry-run"],
        "pricing": ["--pricing-check", config],
        "migrate": ["migrate", config],
    }[command]
    text = _run(monkeypatch, capsys, *arguments, "--models-data", path)
    as_json = _run(monkeypatch, capsys, *arguments, "--models-data", path, "--json")
    return text, as_json


@pytest.mark.parametrize(
    "command",
    [
        "doctor",
        "audit",
        "audit-ci",
        "dry-run",
        "pricing",
        "migrate",
    ],
)
def test_output_masks_a_credential_shaped_models_data_path(
    project, monkeypatch, capsys, command
):
    text, as_json = _named_outputs(monkeypatch, capsys, project, SECRET_PATH, command)

    for _code, out, err in (text, as_json):
        assert SECRET not in out + err
    report = json.loads(as_json[1])
    assert "[REDACTED]" in report["models_data"]
    assert "[REDACTED]" in as_json[1]
    # The file was still read: its row answered.
    assert '"overlay"' in as_json[1]


@pytest.mark.parametrize("command", ["audit", "pricing"])
def test_stale_row_text_masks_the_models_data_path(
    project, monkeypatch, capsys, command
):
    text, as_json = _named_outputs(
        monkeypatch, capsys, project, SECRET_PATH, command, as_of="2026-01-01"
    )

    for _code, out, err in (text, as_json):
        assert SECRET not in out + err
    assert "[REDACTED]" in text[1]


def test_ordinary_models_data_path_is_shown_as_given(project, monkeypatch, capsys):
    text, as_json = _named_outputs(
        monkeypatch, capsys, project, "data/rows.json", "audit"
    )

    assert json.loads(as_json[1])["models_data"] == "data/rows.json"
    assert "the row in data/rows.json overrides it" in text[1]


def test_plan_hash_is_the_same_for_a_masked_path(project):
    rows = {"openai": {"gpt-4.1": _price()}}
    config = _config(project, _model("gpt-4.1"))
    hashes = set()
    for path in ("rows.json", SECRET_PATH):
        _overlay(project, path, prices=rows)
        with model_data.applied(model_data.find_overlay(project / path)):
            hashes.add(_hash(config))

    assert len(hashes) == 1


def test_missing_file_error_masks_the_path(project, monkeypatch, capsys):
    config = _config(project, _model("gpt-4.1"))

    code, out, err = _run(
        monkeypatch, capsys, config, "--dry-run", "--models-data", SECRET_PATH
    )

    assert code == 2
    assert SECRET not in out + err


def test_init_usage_error_masks_a_credential_shaped_path(project, monkeypatch, capsys):
    code, out, err = _run(
        monkeypatch, capsys, "init", "x.json", "--models-data", SECRET_PATH
    )

    assert code == 2
    assert SECRET not in out + err
    assert "unrecognized arguments: --models-data [REDACTED]" in err


def test_mcp_usage_error_masks_a_credential_shaped_path(project, capsys):
    with pytest.raises(SystemExit) as exit_info:
        mcp.main(["--workspace", ".", "--models-data", SECRET_PATH])

    err = capsys.readouterr().err
    assert exit_info.value.code == 2
    assert SECRET not in err
    assert "unrecognized arguments: --models-data [REDACTED]" in err


def _failed_on_contract(config):
    return {
        "source_config_path": str(config),
        "models": [{"name": "m", "summary": {"requests": 1, "valid_output_rate": 0}}],
    }


@pytest.mark.parametrize(
    "path",
    ["rows.json", "my rows.json", "-rows.json"],
    ids=["plain", "space", "hyphen"],
)
def test_safe_next_command_reads_the_same_models_data(
    project, monkeypatch, capsys, path
):
    _overlay(project, path, prices={"openai": {"gpt-4.1": _price()}})
    config = _config(project, _model("gpt-4.1"))
    bundled = _plan(monkeypatch, capsys, config)
    with_file = _plan(monkeypatch, capsys, config, f"--models-data=./{path}")
    with model_data.applied(model_data.find_overlay(Path(path))):
        command = build_decision(_failed_on_contract(config))["safe_next_command"]
    monkeypatch.setattr(sys, "argv", shlex.split(command))

    cli.main()

    printed = json.loads(capsys.readouterr().out)["maximum_estimated_cost_usd"]
    assert printed == with_file["maximum_estimated_cost_usd"]
    assert printed != bundled["maximum_estimated_cost_usd"]


def test_safe_next_command_does_not_name_the_default_file(project):
    _overlay(project, prices={"openai": {"gpt-4.1": _price()}})
    config = _config(project, _model("gpt-4.1"))

    with model_data.applied(model_data.find_overlay()):
        command = build_decision(_failed_on_contract(config))["safe_next_command"]

    assert command == f"llm-preflight {shlex.quote(str(config))} --dry-run --json"


# A null rate states none, so no lifetime is covered.
@pytest.mark.parametrize("rate", [None, 8.75], ids=["null", "stated"])
def test_overlay_write_rate_covers_no_longer_lifetime(
    project, monkeypatch, capsys, rate
):
    row = _price(cache_write_input_cost_per_million=rate)
    _overlay(project, prices={"anthropic": {"m": row}})
    path = project / "benchmark.json"
    control = {"type": "ephemeral", "ttl": "1h"}
    path.write_text(
        json.dumps(
            {
                "prompt": "Reply with ok.",
                "request": {"provider_options": {"cache_control": control}},
                "models": [_model("m", "anthropic")],
            }
        ),
        encoding="utf-8",
    )

    plan = _plan(monkeypatch, capsys, path)

    assert plan["maximum_estimated_cost_usd"] is None


@pytest.mark.parametrize(
    ("provider", "model", "extra"),
    [
        ("anthropic", "claude-next", {}),
        ("openrouter", "anthropic/claude-next", {}),
        ("openrouter", "qwen/qwen-next", {}),
        (
            "bedrock",
            "us.anthropic.claude-next",
            {"base_url": "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1"},
        ),
    ],
)
def test_overlay_row_without_a_write_rate_is_unknown_for_a_requested_write(
    project, monkeypatch, capsys, provider, model, extra
):
    config = _config(project, _model(model, provider, **extra))
    body = json.loads(config.read_text())
    body["request"] = {"provider_options": {"cache_control": {"type": "ephemeral"}}}
    config.write_text(json.dumps(body))
    _overlay(project, prices={provider: {model: _price()}})

    unrated = _plan(monkeypatch, capsys, config)
    _overlay(
        project,
        prices={provider: {model: _price(cache_write_input_cost_per_million=8.75)}},
    )
    rated = _plan(monkeypatch, capsys, config)

    assert unrated["estimated_cost_usd"] is None
    assert unrated["maximum_estimated_cost_usd"] is None
    assert rated["maximum_estimated_cost_usd"] is not None


_RUNTIME = "https://bedrock-runtime.us-west-2.amazonaws.com/openai/v1"
_MARK = {"type": "ephemeral"}
_BREAKPOINT = {"mode": "explicit"}
_EXPLICIT = {"provider_options": {"prompt_cache_options": {"mode": "explicit"}}}


def _part(**extra):
    return {"system_prompt": [{"type": "text", "text": "x", **extra}]}


@pytest.mark.parametrize(
    ("provider", "model", "request_fields", "known"),
    [
        (
            "openrouter",
            "anthropic/claude-next",
            _part(prompt_cache_breakpoint=_BREAKPOINT),
            False,
        ),
        (
            "openrouter",
            "Anthropic/claude-next",
            _part(cache_control=_MARK),
            False,
        ),
        ("anthropic", "claude-next", _part(prompt_cache_breakpoint=_BREAKPOINT), True),
        ("openrouter", "google/gemini-next", _part(cache_control=_MARK), False),
        (
            "openrouter",
            "google/gemini-next",
            _part(prompt_cache_breakpoint=_BREAKPOINT),
            False,
        ),
        ("openrouter", "google/gemini-next", {}, True),
        ("openai", "gpt-5.6-next", {}, False),
        ("openai", "gpt-6.2-sol", {}, False),
        ("openai", "gpt-7", _EXPLICIT, True),
        (
            "openai",
            "gpt-7",
            {**_EXPLICIT, **_part(prompt_cache_breakpoint=_BREAKPOINT)},
            False,
        ),
        (
            "openai",
            "gpt-7",
            {"provider_options": {"prompt_cache_options": {"mode": "implicit"}}},
            False,
        ),
        ("openai", "gpt-5.5", {}, True),
        ("openai", "gpt-4.1", _part(prompt_cache_breakpoint=_BREAKPOINT), True),
        ("openrouter", "openai/gpt-7", {}, False),
        ("openrouter", "openai/gpt-7", _EXPLICIT, True),
        (
            "openrouter",
            "openai/gpt-7",
            {**_EXPLICIT, **_part(cache_control=_MARK)},
            False,
        ),
        ("openrouter", "openai/gpt-5.5", {}, True),
        ("bedrock", "us.openai.gpt-6-sol", {}, False),
        ("bedrock", "openai.gpt-5.6-sol", {}, False),
        ("bedrock", "us-gov.openai.gpt-5.6-terra", {}, False),
        ("bedrock", "US.OpenAI.GPT-6-Sol", {}, False),
        ("bedrock", "us.openai.gpt-daybreak-blue-5.6-sol", {}, False),
        (
            "bedrock",
            "us.openai.gpt-6-sol",
            {"provider_options": {"prompt_cache_options": {"mode": "implicit"}}},
            False,
        ),
        (
            "bedrock",
            "us.openai.gpt-6-sol",
            {**_EXPLICIT, **_part(prompt_cache_breakpoint=_BREAKPOINT)},
            False,
        ),
        ("bedrock", "us.openai.gpt-6-sol", _EXPLICIT, True),
        ("bedrock", "us.openai.gpt-5.5", {}, True),
        ("bedrock", "openai.gpt-oss-120b-1:0", {}, True),
        ("openai", "ft:gpt-6.2-sol:org::abc", {}, False),
        ("openai", "gpt-daybreak-blue-latest", {}, False),
        ("openai", "ft:gpt-4.1-2025-04-14:org::abc", {}, True),
    ],
)
def test_overlay_price_without_a_write_rate_follows_how_the_model_writes(
    project, monkeypatch, capsys, provider, model, request_fields, known
):
    route = {"base_url": _RUNTIME} if provider == "bedrock" else {}
    config = _config(project, _model(model, provider, **route))
    body = json.loads(config.read_text())
    config.write_text(json.dumps({**body, "request": request_fields}))
    _overlay(project, prices={provider: {model: _price()}})

    plan = _plan(monkeypatch, capsys, config)

    assert (plan["maximum_estimated_cost_usd"] is not None) is known
    assert (plan["estimated_cost_usd"] is not None) is known


@pytest.mark.parametrize(
    ("provider", "model", "extra", "told_how_to_turn_off"),
    [
        ("openai", "gpt-7", {}, True),
        ("openai", "gpt-7", {"adapter": "openai_responses"}, False),
        ("bedrock", "us.openai.gpt-6-sol", {"base_url": _RUNTIME}, True),
    ],
    ids=["chat", "responses", "bedrock"],
)
def test_a_write_made_unasked_is_refused_under_a_cost_limit(
    project, monkeypatch, capsys, provider, model, extra, told_how_to_turn_off
):
    config = _config(project, _model(model, provider, **extra))
    body = json.loads(config.read_text())
    config.write_text(json.dumps({**body, "max_estimated_cost_usd": 1}))
    _overlay(project, prices={provider: {model: _price()}})

    code, _out, err = _run(monkeypatch, capsys, config, "--dry-run")

    assert code == 2
    assert "a cache write the model makes" in err
    assert ('prompt_cache_options.mode is "explicit"' in err) is told_how_to_turn_off
    assert f"'{model}'" in err


# AWS model cards, read 2026-12-28: explicit caching on Chat Completions.
_SWITCH_ON_CHAT = [
    "gpt-6-astra",
    "gpt-6-cyber",
    "gpt-6-luna",
    "gpt-6-sol",
    "gpt-6.1-sol",
    "gpt-6.2-astra",
    "gpt-6.2-cyber",
    "gpt-6.2-sol",
    "gpt-6.3-astra",
    "gpt-daybreak-blue-6-luna",
    "gpt-daybreak-blue-6-sol",
]
# "Responses API only" on the card, or no card at all.
_NO_SWITCH_ON_CHAT = [
    "gpt-5.6-cyber",
    "gpt-5.6-luna",
    "gpt-5.6-sol",
    "gpt-5.6-terra",
    "gpt-6.1-terra",
    "gpt-daybreak-blue-5.6-sol",
    "gpt-6.4-sol",
]


@pytest.mark.parametrize(
    ("model", "known"),
    [(f"us.openai.{name}", True) for name in _SWITCH_ON_CHAT]
    + [(f"us.openai.{name}", False) for name in _NO_SWITCH_ON_CHAT]
    + [("US.OpenAI.GPT-6-Sol", True), ("openai.gpt-6-sol", True)],
)
def test_bedrock_switch_counts_only_where_aws_lists_it_for_chat(
    project, monkeypatch, capsys, model, known
):
    config = _config(project, _model(model, "bedrock", base_url=_RUNTIME))
    body = json.loads(config.read_text())
    config.write_text(json.dumps({**body, "request": _EXPLICIT}))
    _overlay(project, prices={"bedrock": {model: _price()}})

    plan = _plan(monkeypatch, capsys, config)

    assert (plan["maximum_estimated_cost_usd"] is not None) is known
    assert (plan["estimated_cost_usd"] is not None) is known


@pytest.mark.parametrize("request_fields", [{}, _EXPLICIT], ids=["none", "explicit"])
def test_bedrock_gpt_without_the_switch_is_not_offered_it(
    project, monkeypatch, capsys, request_fields
):
    model = "us.openai.gpt-6.1-terra"
    config = _config(project, _model(model, "bedrock", base_url=_RUNTIME))
    body = json.loads(config.read_text())
    body.update(max_estimated_cost_usd=1, request=request_fields)
    config.write_text(json.dumps(body))
    _overlay(project, prices={"bedrock": {model: _price()}})

    code, _out, err = _run(monkeypatch, capsys, config, "--dry-run")

    assert code == 2
    assert "a cache write the model makes without being asked" in err
    assert "cache_write_input_cost_per_million" in err
    assert "explicit" not in err
    assert "keep the request from writing" not in err


def test_overlay_bedrock_gpt_with_a_write_rate_prices_the_write(
    project, monkeypatch, capsys
):
    model = "us.openai.gpt-6-sol"
    config = _config(project, _model(model, "bedrock", base_url=_RUNTIME))

    def maximum(write_rate):
        rated = _price(cache_write_input_cost_per_million=write_rate)
        _overlay(project, prices={"bedrock": {model: rated}})
        return _plan(monkeypatch, capsys, config)["maximum_estimated_cost_usd"]

    assert maximum(8.75) > maximum(7.0)


# --- writes a model makes without being asked, on a row with no write rate -------

_BEFORE_GEMINI_WRITES = date(2027, 1, 11)
_GEMINI_WRITES = date(2027, 1, 12)
_GEMINI_4 = ["gemini-4-carbon", "gemini-helium", "gemini-4-next"]
_REPLY = {"input_tokens": 1000, "output_tokens": 10}


def _on(monkeypatch, day):
    monkeypatch.setattr(clock, "today_utc", lambda: day)


def _overlaid(project, provider, model, row, **extra):
    path = _overlay(project, prices={provider: {model: row}})
    with model_data.applied(model_data.find_overlay(path)):
        return pricing.apply_public_pricing(
            {"provider": provider, "model": model, **extra}
        )


def _capped(project, model):
    config = _config(project, model)
    body = json.loads(config.read_text())
    config.write_text(json.dumps({**body, "max_estimated_cost_usd": 1}))
    return config


@pytest.mark.parametrize("rate", [{}, {"cache_write_input_cost_per_million": None}])
@pytest.mark.parametrize("model", _GEMINI_4)
@pytest.mark.parametrize(
    ("day", "known"), [(_BEFORE_GEMINI_WRITES, True), (_GEMINI_WRITES, False)]
)
def test_overlay_gemini_4_without_a_write_rate_is_unknown_from_the_billing_date(
    project, monkeypatch, capsys, model, rate, day, known
):
    _on(monkeypatch, day)
    config = _config(project, _model(model, "gemini"))
    _overlay(project, prices={"gemini": {model: _price(**rate)}})

    plan = _plan(monkeypatch, capsys, config)

    assert (plan["maximum_estimated_cost_usd"] is not None) is known
    assert (plan["estimated_cost_usd"] is not None) is known


def test_overlay_gemini_4_without_a_write_rate_is_refused_under_a_cost_limit(
    project, monkeypatch, capsys
):
    _on(monkeypatch, _GEMINI_WRITES)
    _overlay(project, prices={"gemini": {"gemini-4-carbon": _price()}})
    config = _capped(project, _model("gemini-4-carbon", "gemini"))

    code, _out, err = _run(monkeypatch, capsys, config, "--dry-run")

    assert code == 2
    assert "'gemini-4-carbon'" in err
    assert "input_cost_per_million at the write rate" in err
    assert "no cache_write_input_cost_per_million" in err
    assert "keep the request from writing" not in err

    owned = _model(
        "gemini-4-carbon",
        "gemini",
        input_cost_per_million=8.75,
        output_cost_per_million=9.0,
    )
    plan = _plan(monkeypatch, capsys, _capped(project, owned))

    assert plan["maximum_estimated_cost_usd"] is not None
    assert pricing.estimate_sample_cost(_REPLY, owned) is not None


@pytest.mark.parametrize("model", _GEMINI_4)
def test_overlay_gemini_4_reply_without_a_write_count_is_unknown_from_the_billing_date(
    project, monkeypatch, model
):
    priced = _overlaid(project, "gemini", model, _price())
    cached = {**_REPLY, "cached_input_tokens": 1000}
    counted = {**_REPLY, "cache_write_input_tokens": 0}

    _on(monkeypatch, _BEFORE_GEMINI_WRITES)
    assert pricing.estimate_sample_cost(_REPLY, priced) is not None
    _on(monkeypatch, _GEMINI_WRITES)
    assert pricing.estimate_sample_cost(_REPLY, priced) is None
    assert pricing.estimate_sample_cost(cached, priced) is not None
    assert pricing.estimate_sample_cost(counted, priced) is not None


@pytest.mark.parametrize(
    "row",
    [
        _price(cache_write_input_cost_per_million=8.75),
        _price(
            change={
                "from": "2027-01-12",
                "input_cost_per_million": 7.0,
                "output_cost_per_million": 9.0,
                "cache_write_input_cost_per_million": 8.75,
            }
        ),
    ],
    ids=["on the row", "through change"],
)
def test_overlay_gemini_4_with_a_write_rate_keeps_a_known_maximum(
    project, monkeypatch, capsys, row
):
    _on(monkeypatch, _GEMINI_WRITES)
    _overlay(project, prices={"gemini": {"gemini-4-carbon": row}})
    config = _capped(project, _model("gemini-4-carbon", "gemini"))

    plan = _plan(monkeypatch, capsys, config)

    assert plan["maximum_estimated_cost_usd"] is not None


_ERGO = ["eu.amazon.ergo-1.0", "amazon.ergo-1.0", "EU.Amazon.Ergo-1.0"]


@pytest.mark.parametrize("model", _ERGO)
def test_overlay_ergo_without_a_write_rate_is_unknown(
    project, monkeypatch, capsys, model
):
    entry = _model(model, "bedrock", base_url=_RUNTIME)
    _overlay(project, prices={"bedrock": {model: _price()}})
    unrated = _plan(monkeypatch, capsys, _config(project, entry))

    code, _out, err = _run(monkeypatch, capsys, _capped(project, entry), "--dry-run")

    assert unrated["estimated_cost_usd"] is None
    assert unrated["maximum_estimated_cost_usd"] is None
    assert code == 2
    assert "a cache write the model makes without being asked" in err
    assert "add cache_write_input_cost_per_million to its models data file" in err
    assert "cache_write_input_cost_per_million both to the write rate" in err
    assert "keep the request from writing" not in err

    rated = _price(cache_write_input_cost_per_million=8.75)
    _overlay(project, prices={"bedrock": {model: rated}})
    plan = _plan(monkeypatch, capsys, _capped(project, entry))

    assert plan["maximum_estimated_cost_usd"] is not None


_OWNER = {"input_cost_per_million": 7.0, "output_cost_per_million": 9.0}


@pytest.mark.parametrize(
    ("entry", "overlaid"),
    [
        (_model("gemini-4-carbon", "gemini", **_OWNER), False),
        (
            _model("eu.amazon.ergo-1.0", "bedrock", base_url=_RUNTIME, **_OWNER),
            False,
        ),
        (_model("gemini-3.6-flash", "gemini"), True),
        (_model("amazon.nova-pro-v1:0", "bedrock", base_url=_RUNTIME), True),
        (_model("us.amazon.ergo-1.0", "bedrock", base_url=_RUNTIME), False),
        (_model("google/gemini-4-carbon", "openrouter"), True),
        (
            _model("us.openai.gpt-6-sol", "bedrock", base_url=_RUNTIME, **_OWNER),
            False,
        ),
    ],
    ids=[
        "owner gemini",
        "owner ergo",
        "gemini 3",
        "nova",
        "bundled ergo",
        "router",
        "owner bedrock gpt",
    ],
)
def test_rows_outside_the_rule_keep_their_cost(
    project, monkeypatch, capsys, entry, overlaid
):
    _on(monkeypatch, _GEMINI_WRITES)
    if overlaid:
        _overlay(project, prices={entry["provider"]: {entry["model"]: _price()}})

    plan = _plan(monkeypatch, capsys, _config(project, entry))

    assert plan["maximum_estimated_cost_usd"] is not None


@pytest.mark.parametrize(
    ("day", "known"), [(_BEFORE_GEMINI_WRITES, True), (_GEMINI_WRITES, False)]
)
def test_plan_uses_the_date_it_was_given_for_gemini_writes(project, day, known):
    model = _overlaid(project, "gemini", "gemini-4-carbon", _price())
    config = {"prompt": "Reply with ok.", "models": [model]}

    reason = planning.unknown_cost_reason(config, [model], day)

    assert (reason is None) is known
    if reason:
        assert "input_cost_per_million at the write rate" in reason


def test_init_gives_gemini_4_advice_that_keeps_its_starter_priced(
    project, monkeypatch, capsys
):
    _on(monkeypatch, _GEMINI_WRITES)
    _overlay(project, prices={"gemini": {"gemini-4-carbon": _price()}})

    code, _out, err = _init(monkeypatch, capsys, "gemini", "gemini-4-carbon")

    assert code == 0, err
    assert "refuses it: gemini:gemini-4-carbon" in err
    assert "input_cost_per_million at the write rate" in err
    assert "no cache_write_input_cost_per_million" in err
    assert "Add cache_write_input_cost_per_million" not in err
    starter = _starter(project)
    starter["models"][0].update(
        input_cost_per_million=8.75, output_cost_per_million=9.0
    )
    (project / "benchmark.json").write_text(json.dumps(starter))
    plan = _plan(monkeypatch, capsys, project / "benchmark.json")
    assert plan["maximum_estimated_cost_usd"] is not None


def test_init_judges_unrated_writes_on_the_date_it_was_given(project, monkeypatch):
    path = _overlay(project, prices={"gemini": {"gemini-4-carbon": _price()}})
    config = {
        "prompt": "Reply with ok.",
        "models": [_model("gemini-4-carbon", "gemini")],
        "request": {},
    }
    _on(monkeypatch, _BEFORE_GEMINI_WRITES)

    with model_data.applied(model_data.find_overlay(path)):
        assert init_command._unrated_writes(config, _GEMINI_WRITES)
        assert not init_command._unrated_writes(config, _BEFORE_GEMINI_WRITES)


def _overlay_reply_cost(project, model_id, row, **usage):
    path = _overlay(project, prices={"bedrock": {model_id: row}})
    with model_data.applied(model_data.find_overlay(path)):
        model = pricing.apply_public_pricing(
            _model(model_id, "bedrock", base_url=_RUNTIME)
        )
        sample = {"input_tokens": 1000, "output_tokens": 0, **usage}
        return pricing.sample_cost_evidence(sample, model)


@pytest.mark.parametrize(
    ("extra", "usage", "cost"),
    [
        ({"cache_write_input_cost_per_million": 8.75}, {}, 0.00875),
        ({}, {}, None),
        ({"cache_write_input_cost_per_million": None}, {}, None),
        ({}, {"cached_input_tokens": 1000}, 0.007),
        ({"cache_write_input_cost_per_million": 5.0}, {}, 0.007),
        (
            {
                "pricing_tiers": [
                    {
                        "up_to_input_tokens": 2000,
                        "input_cost_per_million": 7.0,
                        "output_cost_per_million": 9.0,
                        "cache_write_input_cost_per_million": 9.5,
                    },
                    {"input_cost_per_million": 7.0, "output_cost_per_million": 9.0},
                ]
            },
            {},
            0.0095,
        ),
    ],
    ids=["rate", "no rate", "null rate", "fully cached", "cheap rate", "tier rate"],
)
def test_overlay_ergo_reply_without_a_write_count(project, extra, usage, cost):
    priced, missing_usage, missing_price = _overlay_reply_cost(
        project, "eu.amazon.ergo-1.0", _price(**extra), **usage
    )

    assert missing_usage is False
    assert missing_price is (cost is None)
    assert priced == (None if cost is None else pytest.approx(cost))


@pytest.mark.parametrize(
    "entry",
    [
        _model("eu.amazon.ergo-1.0", "bedrock", base_url=_RUNTIME, **_OWNER),
        _model(
            "eu.amazon.ergo-1.0",
            "bedrock",
            base_url=_RUNTIME,
            cache_write_input_cost_per_million=20.0,
            **_OWNER,
        ),
    ],
    ids=["no write rate", "write rate"],
)
def test_owner_ergo_price_ignores_an_unreported_write_count(entry):
    sample = {"input_tokens": 1000, "output_tokens": 0}

    cost = pricing.estimate_sample_cost(sample, pricing.apply_public_pricing(entry))

    assert cost == pytest.approx(0.007)


def test_overlay_nova_reply_ignores_an_unreported_write_count(project):
    row = _price(cache_write_input_cost_per_million=8.75)

    priced, _, _ = _overlay_reply_cost(project, "amazon.nova-pro-v1:0", row)

    assert priced == pytest.approx(0.007)


def test_expiry_notice_does_not_name_an_overlay_that_is_not_the_oldest(
    project, monkeypatch, capsys
):
    bundled = retirements.PUBLIC_RETIREMENTS[("anthropic", "claude-fable-5-2")]
    today = date.fromisoformat(bundled["as_of"]) + timedelta(days=28)
    monkeypatch.setattr(clock, "today_utc", lambda: today)
    _overlay(
        project,
        retirements={"openai": {"my-model": _retirement(as_of=today.isoformat())}},
    )
    config = _config(
        project, _model("claude-fable-5-2", "anthropic"), _model("my-model")
    )

    _, out, _ = _run(monkeypatch, capsys, config, "--dry-run")

    assert "The bundled retirement rows for these models are valid until" in out


# --- GPT-5.6 and later: a reply that reports no write count ----------------------

_GPT_REPLY = {"input_tokens": 2000, "output_tokens": 100, "possible_cache_write": True}


@pytest.mark.parametrize(
    ("rates", "cost"),
    [
        ({"cache_write_input_cost_per_million": 8.75}, 0.0184),
        ({"cache_write_input_cost_per_million": 5.0}, 0.0149),
        ({"cache_write_input_cost_per_million": None}, None),
        ({}, None),
        (
            {"pricing_tiers": [_price_tier(cache_write_input_cost_per_million=8.75)]},
            0.0177,
        ),
    ],
    ids=["rate", "rate below input", "null rate", "no rate", "rate in a tier"],
)
@pytest.mark.parametrize(
    ("provider", "model"),
    [
        ("openai", "gpt-6.9-sol"),
        ("openrouter", "openai/gpt-6.9-sol"),
        ("bedrock", "us.openai.gpt-6.9-sol"),
    ],
)
def test_overlay_gpt_reply_without_a_write_count(project, provider, model, rates, cost):
    route = {"base_url": _RUNTIME} if provider == "bedrock" else {}
    priced = _overlaid(project, provider, model, _price(**rates), **route)

    assert pricing.estimate_sample_cost(_GPT_REPLY, priced) == (
        cost and pytest.approx(cost)
    )


def test_overlay_claude_reply_is_not_priced_as_a_gpt_write(project):
    priced = _overlaid(
        project,
        "openrouter",
        "anthropic/claude-next",
        _price(cache_write_input_cost_per_million=8.75),
    )
    sample = {k: v for k, v in _GPT_REPLY.items() if k != "possible_cache_write"}

    assert pricing.estimate_sample_cost(sample, priced) == pytest.approx(0.0149)


def test_gpt_run_under_a_cost_limit_costs_the_write_rate(project, monkeypatch, capsys):
    choice = {"delta": {"content": "ok"}, "finish_reason": "stop"}
    usage = {"prompt_tokens": 2000, "completion_tokens": 100}
    body = f"data: {json.dumps({'choices': [choice], 'usage': usage})}\n\n".encode()
    monkeypatch.setenv("OPENAI_API_KEY", "fake-key")
    monkeypatch.setattr(
        "llm_preflight.transport.open_public_url", lambda *_a, **_k: io.BytesIO(body)
    )
    monkeypatch.setattr(
        "llm_preflight.security.socket.getaddrinfo",
        lambda *args: [(2, 1, 6, "", ("8.8.8.8", 443))],
    )
    config = _capped(project, _model("gpt-6.2-sol", adapter="openai_compatible_chat"))

    code, out, err = _run(monkeypatch, capsys, config, "--json")

    assert code == 0, err
    result = json.loads(out)
    assert result["cost_confidence"] == "complete"
    assert result["total_estimated_cost_usd"] == pytest.approx(6 * 0.006)


_NO_WRITE_RATE_REASON = (
    "unavailable; the reply gave no cache-write count and the price states no "
    "write rate; add `cache_write_input_cost_per_million`"
)


@pytest.mark.parametrize(
    ("provider", "key_env", "model", "route"),
    [
        (
            "openai",
            "OPENAI_API_KEY",
            "gpt-6.9-sol",
            {"adapter": "openai_compatible_chat"},
        ),
        (
            "bedrock",
            "AWS_BEARER_TOKEN_BEDROCK",
            "eu.amazon.ergo-1.0",
            {"base_url": _RUNTIME},
        ),
    ],
    ids=["gpt", "ergo"],
)
def test_report_names_the_missing_write_rate(
    project, monkeypatch, capsys, provider, key_env, model, route
):
    choice = {"delta": {"content": "ok"}, "finish_reason": "stop"}
    usage = {"prompt_tokens": 2000, "completion_tokens": 100}
    body = f"data: {json.dumps({'choices': [choice], 'usage': usage})}\n\n".encode()
    monkeypatch.setenv(key_env, "fake-key")
    monkeypatch.setattr(
        "llm_preflight.transport.open_public_url", lambda *_a, **_k: io.BytesIO(body)
    )
    monkeypatch.setattr(
        "llm_preflight.security.socket.getaddrinfo",
        lambda *args: [(2, 1, 6, "", ("8.8.8.8", 443))],
    )
    _overlay(project, prices={provider: {model: _price()}})
    config = _config(project, _model(model, provider, **route))

    code, out, err = _run(monkeypatch, capsys, config, "--json")

    assert code == 3, err
    assert _NO_WRITE_RATE_REASON in reporting.report(json.loads(out))


def _shared_model_run(project, monkeypatch, capsys, entries, tokens):
    """Run `entries` against replies with those input counts, in model order."""
    replies = iter(tokens)

    def send(*_args, **_kwargs):
        choice = {"delta": {"content": "ok"}, "finish_reason": "stop"}
        usage = {"prompt_tokens": next(replies), "completion_tokens": 100}
        event = {"choices": [choice], "usage": usage}
        return io.BytesIO(f"data: {json.dumps(event)}\n\n".encode())

    monkeypatch.setenv("OPENAI_API_KEY", "fake-key")
    monkeypatch.setattr("llm_preflight.transport.open_public_url", send)
    monkeypatch.setattr(
        "llm_preflight.security.socket.getaddrinfo",
        lambda *args: [(2, 1, 6, "", ("8.8.8.8", 443))],
    )
    _overlay(project, prices={"openai": {"gpt-6.9-sol": _price()}})
    config = _config(project, *entries)
    body = json.loads(config.read_text())
    config.write_text(json.dumps({**body, "warmups": 0, "repetitions": 1}))

    code, out, err = _run(monkeypatch, capsys, config, "--json")

    assert code == 3, err
    return json.loads(out)


_BARE = _model("gpt-6.9-sol", name="bare")
_OWNER = _model(
    "gpt-6.9-sol",
    name="owner",
    input_cost_per_million=1.0,
    output_cost_per_million=2.0,
)


@pytest.mark.parametrize(
    "entries", [(_BARE, _OWNER), (_OWNER, _BARE)], ids=["bare first", "owner first"]
)
def test_report_names_the_missing_write_rate_of_a_shared_model(
    project, monkeypatch, capsys, entries
):
    result = _shared_model_run(project, monkeypatch, capsys, entries, [2000, 2000])

    assert _NO_WRITE_RATE_REASON in reporting.report(result)
    # The owner's reply alone: 2000 input at $1 and 100 output at $2 per million.
    assert result["priced_cost_usd"] == pytest.approx(0.0022)


@pytest.mark.parametrize(
    ("entries", "tokens"),
    [((_OWNER, _BARE), [2000, 10]), ((_BARE, _OWNER), [10, 2000])],
    ids=["owner first", "bare first"],
)
def test_report_checks_each_shared_entry_against_its_own_price(
    project, monkeypatch, capsys, entries, tokens
):
    """A long reply on the owner's price is no write-rate gap of the other entry."""
    unpriced = _model("gpt-unlisted", name="unpriced")

    result = _shared_model_run(
        project, monkeypatch, capsys, (*entries, unpriced), [*tokens, 10]
    )

    assert "unavailable; one or more models lack pricing" in reporting.report(result)


def test_paired_by_route_gives_the_nth_row_the_nth_entry_of_its_route():
    first = {"model": "a", "n": 1}
    between = {"provider": "openai", "model": "a", "n": 2}
    second = {"provider": "openai_compatible", "model": "a", "n": 3}
    third = {"model": "a", "n": 4}
    others = [
        {"provider": "openai_compatible", "model": "a", "n": "x"},
        {"provider": "openai", "model": "a", "n": "y"},
        {"model": "a", "n": "z"},
    ]

    pairs = paired_by_route([first, between, second, third], others)

    assert [(row["n"], other and other["n"]) for row, other in pairs] == [
        (1, "x"),
        (2, "y"),
        (3, "z"),
        (4, None),
    ]


def _saved_openrouter_gpt(project, monkeypatch):
    """A config with an older saved GPT price, and a reply with no write count."""
    choice = {"delta": {"content": "ok"}, "finish_reason": "stop"}
    usage = {"prompt_tokens": 2000, "completion_tokens": 100}
    body = f"data: {json.dumps({'choices': [choice], 'usage': usage})}\n\n".encode()
    requests = []

    def send(*_args, **_kwargs):
        requests.append(1)
        return io.BytesIO(body)

    monkeypatch.setenv("OPENROUTER_API_KEY", "fake-key")
    monkeypatch.setattr("llm_preflight.transport.open_public_url", send)
    monkeypatch.setattr(
        "llm_preflight.security.socket.getaddrinfo",
        lambda *args: [(2, 1, 6, "", ("8.8.8.8", 443))],
    )
    saved = _model(
        "openai/gpt-6.2-sol",
        "openrouter",
        input_cost_per_million=2.0,
        output_cost_per_million=10.0,
        pricing_metadata={"source": "live catalog"},
    )
    return saved, requests


def test_cost_limit_refuses_an_older_saved_gpt_price(project, monkeypatch, capsys):
    saved, requests = _saved_openrouter_gpt(project, monkeypatch)
    config = _capped(project, saved)

    code, _, err = _run(monkeypatch, capsys, config, "--json")

    assert code == 2, err
    assert requests == []


def test_report_names_the_write_rate_an_older_saved_price_lacks(
    project, monkeypatch, capsys
):
    saved, _requests = _saved_openrouter_gpt(project, monkeypatch)

    code, out, err = _run(monkeypatch, capsys, _config(project, saved), "--json")

    assert code == 3, err
    assert _NO_WRITE_RATE_REASON in reporting.report(json.loads(out))
