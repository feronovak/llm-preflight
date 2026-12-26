"""Stale data warns by default; review dates are not part of a plan hash."""

import importlib.util
import json
import sys
from datetime import date, datetime
from pathlib import Path

import pytest

from llm_preflight import cli, pricing, retirements
from llm_preflight import plan as planning
from llm_preflight.approval import create_approval_receipt

TODAY = date(2026, 12, 23)
FRESH = "2026-12-20"
STALE = "2026-10-01"
URL = "https://example.test/models"
OVERLAY = ".llm-preflight/models.json"
ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def project(tmp_path, monkeypatch):
    """A project directory as the working directory, on a fixed day."""

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(TODAY.year, TODAY.month, TODAY.day, tzinfo=tz)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("llm_preflight.retirements.today_utc", lambda: TODAY)
    monkeypatch.setattr(pricing, "datetime", Clock)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    return tmp_path


def _row(status="active", as_of=STALE, **extra):
    return {"status": status, "as_of": as_of, "source_url": URL, **extra}


def _going(as_of=STALE):
    return _row(
        "deprecated", as_of, retirement_date="2027-04-01", replacement="gpt-new"
    )


def _gone(as_of=STALE):
    return _row("retired", as_of, retirement_date="2026-09-01", replacement="gpt-new")


@pytest.fixture
def table(monkeypatch):
    rows = {
        ("openai", "gpt-old-row"): _row(),
        ("openai", "gpt-going"): _going(),
        ("openai", "gpt-gone"): _gone(),
        ("openai", "gpt-new"): _row(as_of=FRESH),
    }
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", rows)
    return rows


def _set_price(monkeypatch, input_cost, as_of):
    key = ("openai", "gpt-priced")
    monkeypatch.setitem(pricing.PUBLIC_PRICING, key, (input_cost, 2.0, as_of))
    monkeypatch.setitem(pricing.PUBLIC_PRICING_SOURCES, key, URL)


def _config(root, model="gpt-old-row", **extra):
    path = root / "benchmark.json"
    config = {
        "prompt": "Reply with ok.",
        "models": [{"provider": "openai", "model": model}],
        **extra,
    }
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def _source(root, model):
    source = root / "src"
    source.mkdir(exist_ok=True)
    (source / "app.py").write_text(f'a = "{model}"\n', encoding="utf-8")
    return source


def _arguments(command, root, model):
    if command == "audit":
        return ["--audit-source", _source(root, model)]
    if command == "doctor":
        return [_config(root, model), "--doctor", "--no-env-file"]
    if command == "dry-run":
        return [_config(root, model), "--dry-run", "--no-env-file"]
    return ["migrate", _config(root, model)]


def _run(monkeypatch, capsys, *arguments):
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *map(str, arguments)])
    try:
        cli.main()
        code = 0
    except SystemExit as exc:
        code = exc.code
    captured = capsys.readouterr()
    return code, captured.out, captured.err


COMMANDS = ("audit", "doctor", "dry-run", "migrate")
STALE_WARNING = "add --require-fresh-data to exit 3"


@pytest.mark.parametrize("command", COMMANDS)
def test_stale_active_row_warns_and_exits_0(
    command, project, table, monkeypatch, capsys
):
    arguments = _arguments(command, project, "gpt-old-row")

    code, out, err = _run(monkeypatch, capsys, *arguments, "--ci")

    assert code == 0, err
    assert STALE_WARNING in out + err


@pytest.mark.parametrize("command", COMMANDS)
def test_require_fresh_data_exits_3(command, project, table, monkeypatch, capsys):
    arguments = _arguments(command, project, "gpt-old-row")

    code, out, err = _run(
        monkeypatch, capsys, *arguments, "--ci", "--require-fresh-data"
    )

    assert code == 3, err
    assert STALE_WARNING not in out + err


@pytest.mark.parametrize("command", COMMANDS)
def test_stale_retiring_row_still_exits_3(command, project, table, monkeypatch, capsys):
    arguments = _arguments(command, project, "gpt-going")

    code, out, err = _run(monkeypatch, capsys, *arguments, "--ci")

    assert code == 3, err
    assert STALE_WARNING not in out + err


def test_stale_retiring_row_reports_retiring_with_a_stale_note(table):
    verdict = retirements.retirement_verdict("openai", "gpt-going", TODAY)

    assert (verdict["status"], verdict["decision"]) == ("retiring", "inconclusive")
    assert verdict["reason"].startswith("retirement announced for 2027-04-01")
    assert verdict["reason"].endswith(f"older than 30 days, review {URL}")


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("model,expected", [("gpt-going", 3), ("gpt-gone", 1)])
def test_stale_default_overlay_cannot_clear_a_bundled_shutdown(
    command, model, expected, project, table, monkeypatch, capsys
):
    """A stale overlay row cannot clear a bundled shutdown forever."""
    overlay = project / OVERLAY
    overlay.parent.mkdir()
    overlay.write_text(
        json.dumps({"schema_version": 1, "retirements": {"openai": {model: _row()}}}),
        encoding="utf-8",
    )

    code, out, err = _run(
        monkeypatch, capsys, *_arguments(command, project, model), "--ci"
    )

    assert code == expected, err
    assert STALE_WARNING not in out + err


@pytest.mark.parametrize("command", COMMANDS)
def test_retired_row_still_exits_1(command, project, table, monkeypatch, capsys):
    arguments = _arguments(command, project, "gpt-gone")

    code, _, err = _run(monkeypatch, capsys, *arguments, "--ci")

    assert code == 1, err


def test_audit_that_read_no_file_still_exits_3(project, monkeypatch, capsys):
    empty = project / "empty"
    empty.mkdir()

    code, _, _ = _run(monkeypatch, capsys, "--audit-source", empty, "--ci")

    assert code == 3


@pytest.mark.parametrize(
    "arguments",
    [
        ["--audit-source", "."],
        ["benchmark.json", "--dry-run"],
        ["migrate", "benchmark.json"],
    ],
)
def test_require_fresh_data_without_ci_is_a_usage_error(
    arguments, project, table, monkeypatch, capsys
):
    _config(project)

    code, _, err = _run(monkeypatch, capsys, *arguments, "--require-fresh-data")

    assert code == 2
    assert "--require-fresh-data needs" in err


@pytest.fixture
def stale_price(monkeypatch):
    _set_price(monkeypatch, 1.0, STALE)


def test_pricing_check_warns_on_stale_bundled_price(
    project, stale_price, monkeypatch, capsys
):
    config = _config(project, "gpt-priced")

    code, out, err = _run(monkeypatch, capsys, config, "--pricing-check")

    assert code == 0, err
    assert json.loads(out)["summary"]["stale"] == 1
    assert "--require-fresh-data to exit 1" in err

    code, _, _ = _run(
        monkeypatch, capsys, config, "--pricing-check", "--require-fresh-data"
    )
    assert code == 1


def test_strict_pricing_still_refuses_a_stale_price(
    project, stale_price, monkeypatch, capsys
):
    config = _config(project, "gpt-priced", require_current_pricing=True)

    code, _, _ = _run(monkeypatch, capsys, config, "--pricing-check")

    assert code == 1


def test_pricing_check_still_fails_on_an_unknown_price(project, monkeypatch, capsys):
    config = _config(project, "gpt-unpriced")

    code, _, _ = _run(monkeypatch, capsys, config, "--pricing-check")

    assert code == 1


def _plan_hash(config):
    plan = planning.dry_run_plan(config, today=TODAY)
    receipt = create_approval_receipt(
        plan, note="ok", expires_at="2027-01-01T00:00:00+00:00", now=_NOW
    )
    return receipt["plan_sha256"]


_NOW = datetime.fromisoformat("2026-12-23T00:00:00+00:00")


def _dated_tables(monkeypatch, *, price_day, retirement_days):
    """One priced model and an alias of two dated rows, reviewed on given days."""
    first, second = retirement_days
    _set_price(monkeypatch, 1.0, price_day)
    monkeypatch.setattr(
        retirements,
        "PUBLIC_RETIREMENTS",
        {
            ("openai", "gpt-priced"): _row(as_of=first),
            ("openai", "gpt-going"): _going(first),
            ("openai", "gpt-gone"): _gone(first),
            ("openai", "gpt-new"): _row(as_of=first),
            ("anthropic", "claude-x-20260101"): _row(as_of=first),
            ("anthropic", "claude-x-20260201"): _row(as_of=second),
        },
    )


def _many_models(**extra):
    return {
        "prompt": "Reply with ok.",
        "models": [
            {"provider": "openai", "model": "gpt-priced"},
            {"provider": "openai", "model": "gpt-going"},
            {"provider": "openai", "model": "gpt-gone"},
            {"provider": "anthropic", "model": "claude-x"},
        ],
        **extra,
    }


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize(
    ("price_day", "retirement_days"),
    [
        ("2026-12-01", ("2026-12-01", "2026-12-02")),
        (STALE, (STALE, STALE)),
        ("2026-12-01", ("2026-12-10", "2026-12-02")),
    ],
)
def test_date_only_refresh_keeps_every_plan_hash(
    strict, price_day, retirement_days, monkeypatch
):
    config = _many_models(require_current_pricing=strict, max_estimated_cost_usd=100)
    _dated_tables(monkeypatch, price_day=price_day, retirement_days=retirement_days)
    before = _plan_hash(config)

    _dated_tables(monkeypatch, price_day=FRESH, retirement_days=(FRESH, FRESH))

    assert _plan_hash(config) == before


@pytest.mark.parametrize(
    ("table_name", "key", "value"),
    [
        ("price", None, 1.5),
        ("row", ("openai", "gpt-going"), {"replacement": "gpt-other"}),
        ("row", ("openai", "gpt-going"), {"retirement_date": "2027-05-01"}),
    ],
)
def test_price_replacement_or_retirement_date_change_changes_the_hash(
    table_name, key, value, monkeypatch
):
    config = _many_models()
    _dated_tables(monkeypatch, price_day=FRESH, retirement_days=(FRESH, FRESH))
    before = _plan_hash(config)

    if table_name == "price":
        _set_price(monkeypatch, value, FRESH)
    else:
        retirements.PUBLIC_RETIREMENTS[key].update(value)

    assert _plan_hash(config) != before


def test_unlisted_plan_field_is_hashed(monkeypatch):
    _dated_tables(monkeypatch, price_day=FRESH, retirement_days=(FRESH, FRESH))
    plan = planning.dry_run_plan(_many_models(), today=TODAY)
    receipt = create_approval_receipt(
        plan, note="ok", expires_at="2027-01-01T00:00:00+00:00", now=_NOW
    )
    changed = json.loads(json.dumps(plan))
    changed["retirements"]["models"][0]["a_new_field"] = "x"

    again = create_approval_receipt(
        changed, note="ok", expires_at="2027-01-01T00:00:00+00:00", now=_NOW
    )

    assert again["plan_sha256"] != receipt["plan_sha256"]


def test_hashing_leaves_the_printed_plan_unchanged(monkeypatch):
    _dated_tables(monkeypatch, price_day=STALE, retirement_days=(STALE, STALE))
    plan = planning.dry_run_plan(_many_models(), today=TODAY)
    original = json.loads(json.dumps(plan))

    create_approval_receipt(
        plan, note="ok", expires_at="2027-01-01T00:00:00+00:00", now=_NOW
    )

    assert plan == original


def test_release_freshness_still_blocks_stale_rows(project, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "release_freshness", ROOT / "scripts" / "release_freshness.py"
    )
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    _set_price(monkeypatch, 1.0, STALE)
    monkeypatch.setattr(
        retirements, "PUBLIC_RETIREMENTS", {("openai", "gpt-old-row"): _row()}
    )

    assert gate.pricing_reasons(_config(project, "gpt-priced"), TODAY)
    decision, _ = gate.retirement_reasons(_source(project, "gpt-old-row"), TODAY)
    assert decision == "inconclusive"


def _redirect_hash(monkeypatch, as_of=FRESH, **change):
    """The plan hash of a redirected model, its row changed as given."""
    row = _row(as_of=as_of, redirected=True, routes_to="gemini-next")
    row.update(change)
    monkeypatch.setattr(
        retirements, "PUBLIC_RETIREMENTS", {("gemini", "gemini-old"): row}
    )
    config = {
        "prompt": "Reply with ok.",
        "models": [{"provider": "gemini", "model": "gemini-old"}],
    }
    return _plan_hash(config)


@pytest.mark.parametrize("as_of", [FRESH, STALE])
@pytest.mark.parametrize(
    "change", [{"routes_to": "gemini-other"}, {"redirected": False}]
)
def test_changed_or_removed_redirect_changes_the_hash(as_of, change, monkeypatch):
    before = _redirect_hash(monkeypatch, as_of)

    assert _redirect_hash(monkeypatch, as_of, **change) != before


def test_redated_redirected_row_keeps_the_hash(monkeypatch):
    assert _redirect_hash(monkeypatch, STALE) == _redirect_hash(monkeypatch, FRESH)


def test_redated_alias_rows_citing_different_pages_keep_the_hash(monkeypatch):
    """The alias row is chosen without dates, so its `source_url` stays put."""

    def hashed(first, second):
        monkeypatch.setattr(
            retirements,
            "PUBLIC_RETIREMENTS",
            {
                ("anthropic", "claude-x-20260101"): _row(as_of=first),
                ("anthropic", "claude-x-20260201"): {
                    **_row(as_of=second),
                    "source_url": f"{URL}/newer",
                },
            },
        )
        return _plan_hash(
            {
                "prompt": "Reply with ok.",
                "models": [{"provider": "anthropic", "model": "claude-x"}],
            }
        )

    assert hashed("2026-12-10", "2026-12-02") == hashed("2026-12-01", FRESH)


def test_migrate_json_says_why_a_stale_row_passed(project, table, monkeypatch, capsys):
    code, out, err = _run(
        monkeypatch, capsys, "migrate", _config(project), "--ci", "--json"
    )

    assert code == 0
    assert json.loads(out)["decision"] == "inconclusive"
    assert STALE_WARNING in err


@pytest.mark.parametrize("command", ["audit", "dry-run"])
def test_old_retiring_row_text_says_the_row_is_old(
    command, project, table, monkeypatch, capsys
):
    arguments = _arguments(command, project, "gpt-going")

    _, out, _ = _run(monkeypatch, capsys, *arguments)

    assert f"snapshot row reviewed {STALE} is older than 30 days" in out


@pytest.mark.parametrize(
    "arguments",
    [
        ["benchmark.json", "--ci"],
        ["--diff", "a.json", "b.json", "--ci"],
        ["benchmark.json", "--doctor", "--pricing-check"],
        ["benchmark.json", "--dry-run", "--catalog", "--ci"],
        ["benchmark.json", "--contract-check", "--ci"],
        ["migrate", "benchmark.json", "--output", "c.json", "--run", "--ci"],
    ],
)
def test_require_fresh_data_where_it_has_no_effect_is_a_usage_error(
    arguments, project, table, monkeypatch, capsys
):
    _config(project)

    code, _, err = _run(monkeypatch, capsys, *arguments, "--require-fresh-data")

    assert code == 2
    assert "--require-fresh-data needs" in err


def test_require_fresh_exit_line_names_the_stale_row_beside_an_unmapped_alias(
    project, table, monkeypatch, capsys
):
    table[("openai", "gpt-dated-2026-01-01")] = _row(as_of=FRESH)
    source = _source(project, "gpt-old-row")
    (source / "other.py").write_text('b = "gpt-dated"\n', encoding="utf-8")

    code, out, _ = _run(
        monkeypatch,
        capsys,
        "--audit-source",
        source,
        "--ci",
        "--require-fresh-data",
    )

    assert code == 3
    assert "its snapshot row is stale; 1 alias could not be mapped" in out


def test_expiry_notice_does_not_call_a_retiring_row_stale():
    notice = retirements.expiry_notice({"valid_until": "2026-12-25"}, TODAY)

    assert "an active model's row turns stale" in notice
    assert "a retiring model's row stays retiring" in notice


@pytest.mark.parametrize("other", ["gpt-going", "gpt-dated"])
def test_ci_still_blocks_a_finding_beside_a_stale_active_row(
    other, project, table, monkeypatch, capsys
):
    table[("openai", "gpt-dated-2026-01-01")] = _row(as_of=FRESH)
    source = _source(project, "gpt-old-row")
    (source / "other.py").write_text(f'b = "{other}"\n', encoding="utf-8")

    code, _, _ = _run(monkeypatch, capsys, "--audit-source", source, "--ci")

    assert code == 3


def test_pricing_check_fails_on_a_stale_catalog_price(project, monkeypatch, capsys):
    model = {
        "provider": "openrouter",
        "model": "example/model",
        "input_cost_per_million": 1.0,
        "output_cost_per_million": 2.0,
        "pricing_metadata": {"source": "live catalog", "as_of": STALE},
    }
    config = project / "benchmark.json"
    config.write_text(json.dumps({"prompt": "Reply with ok.", "models": [model]}))

    code, out, _ = _run(monkeypatch, capsys, config, "--pricing-check")

    assert json.loads(out)["summary"]["stale"] == 1
    assert code == 1


def test_a_limit_breach_stays_in_the_plan_hash(project):
    plan = planning.dry_run_plan(_many_models(max_requests=1), today=TODAY)
    assert plan["budget_limits"]["violations"]
    cleared = {**plan, "budget_limits": {**plan["budget_limits"], "violations": []}}

    hashes = {
        create_approval_receipt(
            item, note="ok", expires_at="2027-01-01T00:00:00+00:00", now=_NOW
        )["plan_sha256"]
        for item in (plan, cleared)
    }

    assert len(hashes) == 2


def test_a_stale_row_beside_an_unreadable_file_exits_3(
    project, table, monkeypatch, capsys
):
    source = _source(project, "gpt-old-row")
    (source / "bad.py").write_bytes(b"\xff\xfe\x00 = 1\n")

    code, out, err = _run(monkeypatch, capsys, "--audit-source", source, "--ci")

    assert code == 3, out + err


def _write_overlay(path, model="gpt-going"):
    path.parent.mkdir(exist_ok=True)
    document = {"schema_version": 1, "retirements": {"openai": {model: _going()}}}
    path.write_text(json.dumps(document), encoding="utf-8")


def _model_line(out, model="gpt-going"):
    (line,) = [
        line for line in out.splitlines() if model in line and "retiring 2027" in line
    ]
    return line


@pytest.mark.parametrize("name", [OVERLAY, "my-models.json"])
@pytest.mark.parametrize("command", ["audit", "dry-run"])
def test_old_retiring_overlay_row_text_names_the_file(
    command, name, project, table, monkeypatch, capsys
):
    _write_overlay(project / name)
    named = [] if name == OVERLAY else ["--models-data", name]

    _, out, _ = _run(
        monkeypatch, capsys, *_arguments(command, project, "gpt-going"), *named
    )

    line = _model_line(out)
    assert f"; row in {name} reviewed {STALE} is older than 30 days" in line
    assert "snapshot row" not in line


def _init(monkeypatch, capsys, model="gpt-going"):
    arguments = ["init", "new.json", "--template", "provider", "--provider", "openai"]
    arguments += ["--api-key-env", "OPENAI_API_KEY"]
    code, _, err = _run(monkeypatch, capsys, *arguments, "--model", model)
    assert code == 0, err
    return err


INIT_WARNING = "Warning: openai:gpt-going is retiring 2027-04-01, replacement gpt-new"


@pytest.mark.parametrize(
    ("overlay", "row"), [(False, "snapshot row"), (True, f"row in {OVERLAY}")]
)
def test_init_warning_says_an_old_retiring_row_is_old(
    overlay, row, project, table, monkeypatch, capsys
):
    if overlay:
        _write_overlay(project / OVERLAY)

    err = _init(monkeypatch, capsys)

    note = f"; {row} reviewed {STALE} is older than 30 days"
    assert f"{INIT_WARNING}{note}" in err.splitlines()


@pytest.mark.parametrize(
    ("as_of", "noted"), [("2026-11-23", False), ("2026-11-22", True)]
)
def test_init_warning_has_no_age_note_at_30_days(
    as_of, noted, project, table, monkeypatch, capsys
):
    table[("openai", "gpt-going")] = _going(as_of)

    err = _init(monkeypatch, capsys)

    assert ("is older than 30 days" in err) is noted


def test_old_bundled_row_keeps_its_text_beside_an_overlay(
    project, table, monkeypatch, capsys
):
    _write_overlay(project / OVERLAY, model="gpt-other")

    _, out, _ = _run(monkeypatch, capsys, *_arguments("audit", project, "gpt-going"))

    line = _model_line(out)
    assert f"; snapshot row reviewed {STALE} is older than 30 days" in line
