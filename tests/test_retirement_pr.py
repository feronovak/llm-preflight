import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from llm_preflight import cli, retirement_pr, retirements
from llm_preflight import plan as planning

TODAY = date(2026, 11, 20)
URL = "https://example.test/deprecations"
FIXTURE = Path(__file__).parent / "fixtures" / "retirement_repo"
APPROVER = ["--approver", "maintainer", "--approval-url", "https://example.test/c/1"]


def _row(status, **extra):
    return {"status": status, "as_of": "2026-11-19", "source_url": URL, **extra}


@pytest.fixture
def rows(monkeypatch):
    table = {
        ("openai", "gpt-4o"): _row(
            "deprecated", replacement="gpt-5.6-luna", retirement_date="2027-01-14"
        ),
        ("openai", "gpt-4.1"): _row(
            "deprecated", replacement="gpt-5.6-luna", retirement_date="2027-01-14"
        ),
        ("openai", "gpt-5.6-luna"): _row("active"),
    }
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", table)
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: TODAY)
    return table


@pytest.fixture
def spend(monkeypatch):
    """Count every provider call and env load; the fake smoke passes."""
    calls = {
        "benchmark": 0,
        "env": 0,
        "decision": {"state": "pass", "reason": "ok"},
        "samples": [{"ok": True, "attempts": 1}, {"ok": True}],
    }

    def benchmark(config, **kwargs):
        calls["benchmark"] += 1
        return {
            "decision": dict(calls["decision"]),
            "models": [{"samples": list(calls["samples"])}],
        }

    def load_env(path):
        calls["env"] += 1
        return set()

    monkeypatch.setattr("llm_preflight.runner.run_benchmark", benchmark)
    monkeypatch.setattr("llm_preflight.env.load_env_file", load_env)
    monkeypatch.setattr("llm_preflight.runner.redact_result", lambda result: result)
    monkeypatch.setattr(
        "llm_preflight.runner.save_result", lambda result, out: out / "saved.json"
    )
    return calls


@pytest.fixture
def repo(tmp_path):
    target = tmp_path / "repo"
    shutil.copytree(FIXTURE, target)
    return target


def _run(monkeypatch, capsys, repo, *flags, config="benchmark.json"):
    args = [
        "retirement-pr",
        "--source",
        str(repo),
        "--body",
        str(repo.parent / "body.md"),
    ]
    if config:
        args += ["--config", str(repo / config)]
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *args, "--json", *flags])
    try:
        cli.main()
        code = 0
    except SystemExit as exc:
        code = exc.code
    out = capsys.readouterr()
    return code, (json.loads(out.out) if out.out.strip() else None), out.err


def _prepare(monkeypatch, capsys, repo, **kwargs):
    code, result, _ = _run(monkeypatch, capsys, repo, **kwargs)
    assert code == 0
    return result


def _main_checkout(repo):
    """The default branch the approved run tests: the fixture, unedited."""
    target = repo.parent / "main"
    shutil.copytree(FIXTURE, target)
    return target


def _approve(monkeypatch, capsys, checkout, comment, *flags):
    path = checkout.parent / "comment.txt"
    path.write_text(comment, encoding="utf-8")
    return _run(
        monkeypatch,
        capsys,
        checkout,
        "--approve-comment",
        str(path),
        *APPROVER,
        "--output-dir",
        str(checkout.parent / "res"),
        *flags,
    )


def _line(monkeypatch, capsys, repo):
    return _prepare(monkeypatch, capsys, repo)["approval_line"]


def _body(repo):
    return (repo.parent / "body.md").read_text(encoding="utf-8")


def _unbounded(real):
    def plan(*args, **kwargs):
        return {**real(*args, **kwargs), "maximum_estimated_cost_usd": None}

    return plan


def test_end_to_end_fixture_repo_swaps_id_and_reports_pass_with_mocked_provider(
    rows, spend, repo, monkeypatch, capsys
):
    prepared = _prepare(monkeypatch, capsys, repo)
    source = (repo / "app.py").read_text()
    assert 'MODEL = "gpt-5.6-luna"' in source and 'SMALL = "gpt-4o-mini"' in source
    assert prepared["decision"] == "inconclusive" and prepared["pr"]["draft"]
    assert "paid check not approved" in _body(repo)
    assert spend["benchmark"] == 0

    code, run, _ = _approve(
        monkeypatch, capsys, _main_checkout(repo), prepared["approval_line"]
    )
    assert code == 0 and spend["benchmark"] == 1
    assert run["stage"] == "run" and run["decision"] == "pass"
    assert run["pr"]["draft"] is False and run["paid_requests_made"] == 2
    assert "**Verdict: pass**" in _body(repo)


def test_no_approval_makes_zero_provider_requests(
    rows, spend, repo, monkeypatch, capsys
):
    _prepare(monkeypatch, capsys, repo)
    assert spend["benchmark"] == 0 and spend["env"] == 0


def test_approval_below_plan_bounds_is_refused_without_requests(
    rows, spend, repo, monkeypatch, capsys
):
    line = _line(monkeypatch, capsys, repo)
    main = _main_checkout(repo)
    head, _, tail = line.partition(" max-usd=")
    few = head.split("requests=")[0] + "requests=0 max-usd=" + tail
    cheap = head + " max-usd=0 plan=" + line[-8:]
    for comment in (few, cheap):
        code, result, _ = _approve(monkeypatch, capsys, main, comment)
        assert code == 2 and result["stage"] == "refused"
        assert "bounds" in result["approval"]["reason"]
    assert spend["benchmark"] == 0 and spend["env"] == 0


def test_approval_with_other_plan_prefix_is_refused(
    rows, spend, repo, monkeypatch, capsys
):
    line = _line(monkeypatch, capsys, repo)
    other = line[:-8] + ("1" * 8 if line[-8:] == "0" * 8 else "0" * 8)
    code, result, _ = _approve(monkeypatch, capsys, _main_checkout(repo), other)
    assert code == 2 and "plan changed" in result["approval"]["reason"]
    assert spend["benchmark"] == 0 and spend["env"] == 0


@pytest.mark.parametrize(
    "mutate",
    [
        lambda line: line + "\nplease also run it twice",
        lambda line: "ok " + line,
        lambda line: line.upper(),
        lambda line: line.replace("approve", "approve  "),
        lambda line: "",
        lambda line: line + " " * 5000,
    ],
)
def test_malformed_or_extra_text_approval_is_refused(
    rows, spend, repo, monkeypatch, capsys, mutate
):
    line = _line(monkeypatch, capsys, repo)
    code, result, _ = _approve(monkeypatch, capsys, _main_checkout(repo), mutate(line))
    assert code == 2 and result["stage"] == "refused"
    assert spend["benchmark"] == 0 and spend["env"] == 0


def test_paid_requests_stay_within_approved_count(
    rows, spend, repo, monkeypatch, capsys
):
    line = _line(monkeypatch, capsys, repo)
    approved = int(line.split("requests=")[1].split()[0])
    _, result, _ = _approve(monkeypatch, capsys, _main_checkout(repo), line)
    assert spend["benchmark"] == 1
    assert 0 < result["paid_requests_made"] <= approved


@pytest.mark.parametrize("state, code", [("fail", 1), ("inconclusive", 3)])
def test_fail_and_inconclusive_keep_pr_draft_with_reason(
    rows, spend, repo, monkeypatch, capsys, state, code
):
    line = _line(monkeypatch, capsys, repo)
    spend["decision"] = {"state": state, "reason": "contract check failed"}
    main = _main_checkout(repo)
    got, result, _ = _approve(monkeypatch, capsys, main, line)
    assert got == code and result["decision"] == state
    assert result["pr"]["draft"] is True
    assert "contract check failed" in _body(repo)


def test_no_config_opens_draft_without_approval_line(
    rows, spend, repo, monkeypatch, capsys
):
    result = _prepare(monkeypatch, capsys, repo, config=None)
    assert result["decision"] == "inconclusive" and result["pr"]["draft"]
    assert result["approval_line"] is None and "contract" in result["reason"]
    assert 'MODEL = "gpt-5.6-luna"' in (repo / "app.py").read_text()
    assert "/llm-preflight approve" not in _body(repo)


def test_prompts_only_config_offers_no_approval_line(
    rows, spend, repo, monkeypatch, capsys
):
    config = json.loads((repo / "benchmark.json").read_text())
    config["prompts"] = [{"name": "p", "prompt": config.pop("prompt")}]
    (repo / "benchmark.json").write_text(json.dumps(config))
    result = _prepare(monkeypatch, capsys, repo)
    assert result["approval_line"] is None and "prompts" in result["reason"]


def test_unbounded_plan_offers_no_approval_line(rows, spend, repo, monkeypatch, capsys):
    monkeypatch.setattr(planning, "dry_run_plan", _unbounded(planning.dry_run_plan))
    result = _prepare(monkeypatch, capsys, repo)
    assert result["approval_line"] is None and "unbounded" in result["reason"]
    assert result["decision"] == "inconclusive"


def test_workflow_files_are_never_edited(rows, spend, repo, monkeypatch, capsys):
    workflow = repo / ".github" / "workflows" / "ci.yml"
    before = workflow.read_bytes()
    result = _prepare(monkeypatch, capsys, repo)
    assert workflow.read_bytes() == before
    assert {s["reason"] for s in result["skipped"]} == {"workflow_file"}


def test_workflow_reached_by_symlink_is_never_edited(
    rows, spend, repo, monkeypatch, capsys
):
    workflow = repo / ".github" / "workflows" / "ci.yml"
    before = workflow.read_bytes()
    (repo / "models.yml").symlink_to(workflow)
    result = _prepare(monkeypatch, capsys, repo)
    assert workflow.read_bytes() == before
    assert all(s["path"] != "models.yml" for s in result["swaps"])
    assert {"models.yml"} <= {s["path"] for s in result["skipped"]}


def test_workflow_is_never_edited_when_source_is_below_github(
    rows, spend, repo, monkeypatch, capsys
):
    workflow = repo / ".github" / "workflows" / "ci.yml"
    before = workflow.read_bytes()
    result = _prepare(monkeypatch, capsys, repo / ".github", config=None)
    assert workflow.read_bytes() == before
    assert result["swaps"] == [] and result["decision"] == "none"


def test_config_row_with_overrides_is_not_edited_and_stays_inconclusive(
    rows, spend, repo, monkeypatch, capsys
):
    config = json.loads((repo / "benchmark.json").read_text())
    config["models"][0] |= {
        "max_tokens_parameter": "max_tokens",
        "input_cost_per_million": 2.5,
        "output_cost_per_million": 10,
    }
    text = json.dumps(config, indent=2)
    (repo / "benchmark.json").write_text(text)
    result = _prepare(monkeypatch, capsys, repo)
    assert (repo / "benchmark.json").read_text() == text
    assert any(s["reason"] == "contract_row_has_overrides" for s in result["skipped"])
    assert result["decision"] == "inconclusive" and result["approval_line"] is None
    assert result["pr"]["draft"] is True
    assert "by hand" in result["reason"]
    guess = "/llm-preflight approve requests=9 max-usd=1 plan=00000000"
    code, run, _ = _approve(monkeypatch, capsys, _main_checkout_with(repo, text), guess)
    assert code == 2 and "by hand" in run["approval"]["reason"]
    assert spend["benchmark"] == 0


def test_alias_contract_with_overrides_exits_cleanly_and_edits_nothing(
    rows, spend, repo, monkeypatch, capsys
):
    config = {
        "name": "alias contract",
        "prompt": "Reply with the single word OK.",
        "models": ["fast"],
        "aliases": {
            "fast": {
                "provider": "openai",
                "model": "gpt-4o",
                "input_cost_per_million": 2.5,
                "output_cost_per_million": 10,
            }
        },
    }
    text = json.dumps(config, indent=2)
    (repo / "benchmark.json").write_text(text)
    code, result, err = _run(monkeypatch, capsys, repo)
    assert code == 0 and "Traceback" not in err
    assert (repo / "benchmark.json").read_text() == text
    assert any(s["reason"] == "contract_row_has_overrides" for s in result["skipped"])
    assert result["decision"] == "inconclusive" and result["approval_line"] is None
    assert spend["benchmark"] == 0


def _main_checkout_with(repo, config_text):
    main = _main_checkout(repo)
    (main / "benchmark.json").write_text(config_text)
    return main


def test_llm_preflight_records_are_never_edited(rows, spend, repo, monkeypatch, capsys):
    approved = {
        "models": [{"provider": "openai", "model": "gpt-4o"}],
        "approvals": [{"model": "gpt-4o", "approved_at": "2026-01-01T00:00:00+00:00"}],
    }
    records = {
        "benchmark.approved.json": json.dumps(approved, indent=2),
        "run.preflight.json": '{"model": "gpt-4o"}\n',
        ".llm-preflight/evidence.json": '{"model": "gpt-4o"}\n',
    }
    for name, text in records.items():
        path = repo / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
    result = _prepare(monkeypatch, capsys, repo)
    for name, text in records.items():
        assert (repo / name).read_text() == text
    reasons = {s["path"]: s["reason"] for s in result["skipped"]}
    assert {reasons[name] for name in records} == {"llm_preflight_record"}


def test_plan_change_between_check_and_receipt_runs_nothing(
    rows, spend, repo, monkeypatch, capsys
):
    line = _line(monkeypatch, capsys, repo)
    real = planning.candidate_plan
    calls = []

    def changing(path, **options):
        calls.append(path)
        plan = real(path, **options)
        if len(calls) > 1:
            plan = {**plan, "possible_requests": plan["possible_requests"] + 1}
        return plan

    monkeypatch.setattr(planning, "candidate_plan", changing)
    code, result, _ = _approve(monkeypatch, capsys, _main_checkout(repo), line)
    assert code == 2 and result["stage"] == "refused"
    assert spend["benchmark"] == 0 and spend["env"] == 0


def test_approved_run_edits_only_the_candidate_file(
    rows, spend, repo, monkeypatch, capsys
):
    line = _line(monkeypatch, capsys, repo)
    main = _main_checkout(repo)
    before = {p: p.read_bytes() for p in main.rglob("*") if p.is_file()}
    _approve(monkeypatch, capsys, main, line)
    after = {p: p.read_bytes() for p in main.rglob("*") if p.is_file()}
    changed = {p.name for p in after if before.get(p) != after[p]}
    assert changed == {"retirement-candidate.json"}


def test_candidate_file_is_never_edited(rows, spend, repo, monkeypatch, capsys):
    _prepare(monkeypatch, capsys, repo)
    candidate = (repo / "retirement-candidate.json").read_text()
    result = _prepare(monkeypatch, capsys, repo)
    assert (repo / "retirement-candidate.json").read_text() == candidate
    assert all(s["path"] != "retirement-candidate.json" for s in result["swaps"])


def test_config_row_with_replacement_already_present_is_kept(
    rows, spend, repo, monkeypatch, capsys
):
    config = json.loads((repo / "benchmark.json").read_text())
    config["models"].append({"provider": "openai", "model": "gpt-5.6-luna"})
    (repo / "benchmark.json").write_text(json.dumps(config))
    result = _prepare(monkeypatch, capsys, repo)
    assert "gpt-4o" in (repo / "benchmark.json").read_text()
    assert any(s["reason"] == "replacement_in_config" for s in result["skipped"])


def test_prefixed_id_keeps_prefix(rows, spend, repo, monkeypatch, capsys):
    (repo / "app.py").write_text('MODEL = "openai/gpt-4o"\n', encoding="utf-8")
    _prepare(monkeypatch, capsys, repo)
    assert (repo / "app.py").read_text() == 'MODEL = "openai/gpt-5.6-luna"\n'


def test_two_ids_one_line(rows, spend, repo, monkeypatch, capsys):
    (repo / "app.py").write_text('PAIR = ("gpt-4o", "gpt-4.1")\n', encoding="utf-8")
    result = _prepare(monkeypatch, capsys, repo)
    assert (repo / "app.py").read_text() == (
        'PAIR = ("gpt-5.6-luna", "gpt-5.6-luna")\n'
    )
    assert len([s for s in result["swaps"] if s["path"] == "app.py"]) == 2


def test_unicode_path_and_crlf_are_kept(rows, spend, repo, monkeypatch, capsys):
    path = repo / "módulo ✓.py"
    path.write_bytes('# é\r\nMODEL = "gpt-4o"\r\n'.encode())
    _prepare(monkeypatch, capsys, repo)
    assert path.read_bytes() == '# é\r\nMODEL = "gpt-5.6-luna"\r\n'.encode()


def test_id_outside_contract_is_inconclusive(rows, spend, repo, monkeypatch, capsys):
    config = json.loads((repo / "benchmark.json").read_text())
    config["models"] = [{"provider": "openai", "model": "gpt-4.1"}]
    (repo / "benchmark.json").write_text(json.dumps(config))
    result = _prepare(monkeypatch, capsys, repo)
    assert result["decision"] == "inconclusive" and result["approval_line"] is None
    assert "not covered by the contract" in _body(repo)


@pytest.mark.parametrize("model", ["gpt-4o", "gpt-4.1"], ids=["named", "unnamed"])
def test_id_with_a_date_suffix_is_skipped_before_the_contract_check(
    rows, spend, repo, monkeypatch, capsys, model
):
    source = f'M = "{model}@20250414"\n'
    (repo / "dated.py").write_text(source, encoding="utf-8")

    result = _prepare(monkeypatch, capsys, repo)

    skipped = [(item["path"], item["reason"]) for item in result["skipped"]]
    assert ("dated.py", "alias_unmapped") in skipped
    assert "dated.py" not in {swap["path"] for swap in result["swaps"]}
    assert result["approval_line"] is not None
    assert (repo / "dated.py").read_text(encoding="utf-8") == source


def test_an_unquoted_dated_id_is_not_edited(rows, spend, repo, monkeypatch, capsys):
    source = "default_model: gpt-4o@20240513\n"
    (repo / "dated.yaml").write_text(source, encoding="utf-8")

    result = _prepare(monkeypatch, capsys, repo)

    skipped = [(item["path"], item["reason"]) for item in result["skipped"]]
    assert ("dated.yaml", "alias_unmapped") in skipped
    assert "Not changed" in _body(repo)
    assert (repo / "dated.yaml").read_text(encoding="utf-8") == source


def test_only_the_plain_id_beside_a_dated_one_is_swapped(
    rows, spend, repo, monkeypatch, capsys
):
    path = repo / "list.yaml"
    path.write_text("models: [gpt-4o, gpt-4o@20240513]\n", encoding="utf-8")

    _prepare(monkeypatch, capsys, repo)

    assert path.read_text(encoding="utf-8") == (
        "models: [gpt-5.6-luna, gpt-4o@20240513]\n"
    )


@pytest.mark.parametrize("suffix", ["001", "latest"])
def test_id_with_another_suffix_is_skipped_before_the_contract_check(
    rows, spend, repo, monkeypatch, capsys, suffix
):
    source = f"model: gpt-4.1@{suffix}\n"  # outside the contract
    (repo / "extra.yaml").write_text(source, encoding="utf-8")

    result = _prepare(monkeypatch, capsys, repo)

    skipped = [(item["path"], item["reason"]) for item in result["skipped"]]
    assert ("extra.yaml", "token_not_found") in skipped
    assert "extra.yaml" not in {swap["path"] for swap in result["swaps"]}
    assert result["approval_line"] is not None
    assert (repo / "extra.yaml").read_text(encoding="utf-8") == source


def test_stale_snapshot_or_unusable_replacement_is_skipped(
    rows, spend, repo, monkeypatch, capsys
):
    rows[("openai", "gpt-4o")] = _row(
        "deprecated", replacement="gpt-4.1", as_of="2026-01-01"
    )
    rows[("openai", "gpt-4.1")] = _row("deprecated", replacement="gpt-4o")
    (repo / "extra.py").write_text('A = "gpt-4o"\nB = "gpt-4.1"\n', encoding="utf-8")
    result = _prepare(monkeypatch, capsys, repo, config=None)
    reasons = {s["reason"] for s in result["skipped"]}
    assert {"snapshot_stale", "replacement_unusable"} <= reasons
    assert result["swaps"] == [] and result["decision"] == "none"
    assert 'A = "gpt-4o"' in (repo / "extra.py").read_text()


def test_nothing_retiring_opens_no_pr(rows, spend, tmp_path, monkeypatch, capsys):
    clean = tmp_path / "clean"
    clean.mkdir()
    (clean / "app.py").write_text('MODEL = "gpt-5.6-luna"\n', encoding="utf-8")
    code, result, _ = _run(monkeypatch, capsys, clean, config=None)
    assert code == 0 and result["decision"] == "none" and result["pr"] is None
    assert not (tmp_path / "body.md").exists()


def test_yaml_model_key_is_replaced_and_comment_is_not(
    rows, spend, repo, monkeypatch, capsys
):
    path = repo / "bench.yaml"
    path.write_text(
        "model: gpt-4o\n# model: gpt-4o\nname: gpt-4o-mini\n", encoding="utf-8"
    )
    _prepare(monkeypatch, capsys, repo)
    assert path.read_text() == (
        "model: gpt-5.6-luna\n# model: gpt-4o\nname: gpt-4o-mini\n"
    )


def test_invalid_approver_login_is_refused(rows, spend, repo, monkeypatch, capsys):
    line = _line(monkeypatch, capsys, repo)
    path = repo.parent / "comment.txt"
    path.write_text(line, encoding="utf-8")
    code, result, _ = _run(
        monkeypatch,
        capsys,
        _main_checkout(repo),
        "--approve-comment",
        str(path),
        "--approver",
        "bad login",
        "--approval-url",
        "https://example.test/c/1",
    )
    assert code == 2 and result["stage"] == "refused" and spend["benchmark"] == 0


def test_approver_login_with_an_underscore_is_accepted(
    rows, spend, repo, monkeypatch, capsys
):
    line = _line(monkeypatch, capsys, repo)
    path = repo.parent / "comment.txt"
    path.write_text(line, encoding="utf-8")
    code, result, _ = _run(
        monkeypatch,
        capsys,
        _main_checkout(repo),
        "--approve-comment",
        str(path),
        "--approver",
        "mona-cat_octo",
        "--approval-url",
        "https://example.test/c/1",
        "--output-dir",
        str(repo.parent / "res"),
    )
    assert code == 0 and result["stage"] == "run" and spend["benchmark"] == 1


@pytest.mark.parametrize(
    "flags",
    [
        ["--approve-comment", "c.txt"],
        [*APPROVER],
        ["--env-file", "e"],
        ["--output-dir", "o"],
    ],
)
def test_usage_errors_exit_2_without_requests(
    rows, spend, repo, monkeypatch, capsys, flags
):
    code, _, _ = _run(monkeypatch, capsys, repo, *flags)
    assert code == 2 and spend["benchmark"] == 0


def test_missing_source_directory_is_a_config_error(
    rows, spend, tmp_path, monkeypatch, capsys
):
    code, _, err = _run(monkeypatch, capsys, tmp_path / "nope", config=None)
    assert code == 2 and "--source" in err


def test_body_names_swaps_skipped_and_approval_line(
    rows, spend, repo, monkeypatch, capsys
):
    _prepare(monkeypatch, capsys, repo)
    body = _body(repo)
    assert "`app.py:1`" in body and "`gpt-5.6-luna`" in body and URL in body
    assert "workflow_file" in body
    assert "/llm-preflight approve requests=" in body


PRICED = {"input_cost_per_million": 30, "output_cost_per_million": 60}


def _contract(repo, *models, **extra):
    config = {"name": "contract", "prompt": "Reply with the single word OK."}
    text = json.dumps({**config, "models": list(models), **extra}, indent=2)
    (repo / "benchmark.json").write_text(text)
    return text


def _reasons(result):
    return {
        (s["path"], s["model"], s["reason"])
        for s in result["skipped"]
        if s["path"] == "benchmark.json"
    }


def _assert_no_line_no_spend(spend, result):
    assert result["decision"] == "inconclusive" and result["approval_line"] is None
    assert result["pr"]["draft"] is True and spend["benchmark"] == 0


def test_other_provider_contract_row_with_prices_is_not_covered(
    rows, spend, repo, monkeypatch, capsys
):
    text = _contract(
        repo,
        {"provider": "openai", "model": "gpt-4o"},
        {"provider": "openrouter", "model": "openai/gpt-4o"} | PRICED,
    )
    result = _prepare(monkeypatch, capsys, repo)
    edited = (repo / "benchmark.json").read_text()
    assert '"openai/gpt-4o"' in edited and '"model": "gpt-5.6-luna"' in edited
    assert ("benchmark.json", "openai/gpt-4o", "contract_row_has_overrides") in (
        _reasons(result)
    )
    _assert_no_line_no_spend(spend, result)
    guess = "/llm-preflight approve requests=9 max-usd=1 plan=00000000"
    code, run, _ = _approve(monkeypatch, capsys, _main_checkout_with(repo, text), guess)
    assert code == 2 and run["stage"] == "refused" and spend["benchmark"] == 0


def test_other_provider_contract_row_without_prices_is_not_covered(
    rows, spend, repo, monkeypatch, capsys
):
    _contract(
        repo,
        {"provider": "openai", "model": "gpt-4o"},
        {"provider": "openrouter", "model": "openai/gpt-4o"},
    )
    result = _prepare(monkeypatch, capsys, repo)
    assert ("benchmark.json", "openai/gpt-4o", "contract_row_not_covered") in (
        _reasons(result)
    )
    assert '"openai/gpt-4o"' in (repo / "benchmark.json").read_text()
    _assert_no_line_no_spend(spend, result)
    assert "not covered by the contract" in result["reason"]


def test_contract_row_without_provider_is_not_covered(
    rows, spend, repo, monkeypatch, capsys
):
    _contract(repo, {"model": "gpt-4o"})
    result = _prepare(monkeypatch, capsys, repo)
    assert ("benchmark.json", "gpt-4o", "contract_row_not_covered") in _reasons(result)
    _assert_no_line_no_spend(spend, result)
    _contract(repo, {"model": "gpt-4o"} | PRICED)
    result = _prepare(monkeypatch, capsys, repo)
    assert ("benchmark.json", "gpt-4o", "contract_row_has_overrides") in _reasons(
        result
    )
    _assert_no_line_no_spend(spend, result)


def test_only_retiring_row_uncovered_is_inconclusive_not_nothing_to_replace(
    rows, spend, repo, monkeypatch, capsys
):
    (repo / "app.py").unlink()
    _contract(repo, {"provider": "openrouter", "model": "openai/gpt-4o"})
    result = _prepare(monkeypatch, capsys, repo)
    assert ("benchmark.json", "openai/gpt-4o", "contract_row_not_covered") in (
        _reasons(result)
    )
    assert result["swaps"] == []
    assert result["reason"] != "nothing to replace"
    _assert_no_line_no_spend(spend, result)


def test_retiring_id_outside_any_model_row_is_not_swapped(
    rows, spend, repo, monkeypatch, capsys
):
    (repo / "app.py").unlink()
    text = _contract(
        repo, {"provider": "openai", "model": "gpt-5.6-luna"}, name="gpt-4o"
    )
    result = _prepare(monkeypatch, capsys, repo)
    assert (repo / "benchmark.json").read_text() == text
    assert ("benchmark.json", "gpt-4o", "contract_row_not_covered") in _reasons(result)
    _assert_no_line_no_spend(spend, result)


def test_contract_row_on_custom_route_is_not_covered(
    rows, spend, repo, monkeypatch, capsys
):
    _contract(
        repo,
        {"provider": "openai", "model": "gpt-4o", "base_url": "https://proxy.test/v1"},
    )
    result = _prepare(monkeypatch, capsys, repo)
    assert ("benchmark.json", "gpt-4o", "contract_row_not_covered") in _reasons(result)
    _assert_no_line_no_spend(spend, result)


def test_contract_row_on_public_route_is_still_covered(
    rows, spend, repo, monkeypatch, capsys
):
    _contract(
        repo,
        {
            "provider": "openai",
            "model": "gpt-4o",
            "base_url": "https://api.openai.com/v1",
        },
    )
    result = _prepare(monkeypatch, capsys, repo)
    assert not _reasons(result)
    assert '"model": "gpt-5.6-luna"' in (repo / "benchmark.json").read_text()
    assert result["approval_line"] is not None


def test_priced_environments_row_is_not_edited(rows, spend, repo, monkeypatch, capsys):
    text = _contract(
        repo,
        {"provider": "openai", "model": "gpt-4o"},
        environments={
            "prod": {"models": [{"provider": "openai", "model": "gpt-4o"} | PRICED]}
        },
    )
    result = _prepare(monkeypatch, capsys, repo)
    assert (repo / "benchmark.json").read_text() == text
    assert ("benchmark.json", "gpt-4o", "contract_row_has_overrides") in _reasons(
        result
    )
    _assert_no_line_no_spend(spend, result)
    guess = "/llm-preflight approve requests=9 max-usd=1 plan=00000000"
    code, run, _ = _approve(monkeypatch, capsys, _main_checkout_with(repo, text), guess)
    assert code == 2 and run["stage"] == "refused" and spend["benchmark"] == 0


def test_priced_alias_in_environment_is_not_edited(
    rows, spend, repo, monkeypatch, capsys
):
    text = _contract(
        repo,
        {"provider": "openai", "model": "gpt-4o"},
        aliases={"p": {"provider": "openai", "model": "gpt-4o"} | PRICED},
        environments={"prod": {"models": ["p"]}},
    )
    result = _prepare(monkeypatch, capsys, repo)
    assert (repo / "benchmark.json").read_text() == text
    assert ("benchmark.json", "gpt-4o", "contract_row_has_overrides") in _reasons(
        result
    )
    _assert_no_line_no_spend(spend, result)


@pytest.mark.parametrize(
    "environments",
    [
        ["not", "an", "object"],
        {"prod": "not an object"},
        {"prod": {"models": [7, None, "unknown"]}},
        {"prod": {"models": "gpt-4o"}},
        {"prod": {"models": [{"provider": ["x"], "model": "gpt-4o"}]}},
        {"prod": {"models": [{"provider": {"a": 1}, "model": "gpt-4o"}]}},
    ],
)
def test_malformed_environments_are_a_config_error(
    environments, rows, spend, repo, monkeypatch, capsys
):
    _contract(
        repo,
        {"provider": "openai", "model": "gpt-4o"},
        environments=environments,
    )
    code, _, err = _run(monkeypatch, capsys, repo)
    assert code == 2 and "Traceback" not in err
    assert "environments" in err and spend["benchmark"] == 0


def test_unused_alias_with_non_string_provider_is_a_config_error(
    rows, spend, repo, monkeypatch, capsys
):
    _contract(
        repo,
        {"provider": "openai", "model": "gpt-4o"},
        aliases={"u": {"provider": ["x"], "model": "gpt-4o"}},
    )
    code, _, err = _run(monkeypatch, capsys, repo)
    assert code == 2 and "Traceback" not in err
    assert "'aliases.u.provider' must be" in err and spend["benchmark"] == 0


@pytest.mark.parametrize(
    "extra",
    [
        {"prompts": [{"name": "p", "prompt_file": "gone.txt"}]},
        {"prompts": [{"name": "p", "prompt": "a"}] * 2},
    ],
    ids=["missing-prompt-file", "repeated-prompt-name"],
)
def test_contract_prompts_do_not_stop_a_read_without_a_candidate(
    extra, rows, spend, repo, monkeypatch, capsys
):
    # The contract names no model to replace, so no candidate is planned.
    _contract(repo, {"provider": "openai", "model": "gpt-5.6-luna"}, **extra)
    code, _, err = _run(monkeypatch, capsys, repo)
    assert code == 0, err
    assert spend["benchmark"] == 0


@pytest.mark.parametrize(
    ("prompts", "message"),
    [
        ([{"name": "p", "prompt_file": "gone.txt"}], "prompt_file does not exist"),
        ([{"name": "p", "prompt": "a"}] * 2, "custom prompt names must be unique"),
    ],
    ids=["missing-prompt-file", "repeated-prompt-name"],
)
def test_contract_prompts_stop_a_candidate_plan(
    prompts, message, rows, spend, repo, monkeypatch, capsys
):
    _contract(repo, {"provider": "openai", "model": "gpt-4o"}, prompts=prompts)
    code, _, err = _run(monkeypatch, capsys, repo)
    assert code == 2
    assert message in err
    assert spend["benchmark"] == 0


@pytest.mark.parametrize(
    ("extra", "named"),
    [({"stop_on": "nope"}, "stop_on"), ({"warmups": -1}, "warmups")],
    ids=["stop-on", "warmups"],
)
def test_retirement_pr_refuses_what_a_run_refuses(
    extra, named, rows, spend, repo, monkeypatch, capsys
):
    _contract(repo, {"provider": "openai", "model": "gpt-4o"}, **extra)
    code, _, err = _run(monkeypatch, capsys, repo)
    assert code == 2
    assert named in err
    assert spend["benchmark"] == 0


@pytest.mark.parametrize("extra", [{"provider": "openrouter"}, {}])
def test_priced_row_beside_a_replaced_row_still_blocks(
    extra, rows, spend, repo, monkeypatch, capsys
):
    rows[("openai", "gpt-4")] = _row(
        "deprecated", replacement="gpt-5.6-luna", retirement_date="2027-01-14"
    )
    (repo / "app.py").write_text('MODEL = "gpt-4"\n', encoding="utf-8")
    text = _contract(
        repo,
        {"provider": "openai", "model": "gpt-4"},
        {"provider": "openai", "model": "gpt-5.6-luna"},
        {"model": "gpt-4"} | extra | PRICED,
    )
    result = _prepare(monkeypatch, capsys, repo)
    assert (repo / "benchmark.json").read_text() == text
    assert ("benchmark.json", "gpt-4", "contract_row_has_overrides") in _reasons(result)
    _assert_no_line_no_spend(spend, result)


PROXY = {"provider": "openai", "base_url": "https://proxy.test/v1"}


@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        (PROXY | PRICED, "contract_row_has_overrides"),
        (PROXY, "contract_row_not_covered"),
        (
            {"provider": "openai", "api_version": "x"} | PRICED,
            "contract_row_has_overrides",
        ),
    ],
)
def test_second_row_of_the_same_provider_beside_a_replaced_row_blocks(
    extra, reason, rows, spend, repo, monkeypatch, capsys
):
    text = _contract(
        repo,
        {"provider": "openai", "model": "gpt-4o"},
        {"provider": "openai", "model": "gpt-5.6-luna"},
        {"model": "gpt-4o"} | extra,
    )
    result = _prepare(monkeypatch, capsys, repo)
    assert (repo / "benchmark.json").read_text() == text
    assert ("benchmark.json", "gpt-4o", reason) in _reasons(result)
    _assert_no_line_no_spend(spend, result)


def test_plain_environments_row_matching_tested_row_is_swapped(
    rows, spend, repo, monkeypatch, capsys
):
    _contract(
        repo,
        {"provider": "openai", "model": "gpt-4o"},
        environments={"prod": {"models": [{"provider": "openai", "model": "gpt-4o"}]}},
    )
    result = _prepare(monkeypatch, capsys, repo)
    assert "gpt-4o" not in (repo / "benchmark.json").read_text()
    assert not _reasons(result) and result["approval_line"] is not None


def _other(repo, name, text):
    (repo / name).write_text(text)
    return text


def _priced_json():
    row = {"provider": "openai", "model": "gpt-4o"} | PRICED
    return json.dumps({"models": [row]})


def _skipped(result, path):
    return {
        (s["path"], s["model"], s["reason"])
        for s in result["skipped"]
        if s["path"] == path
    }


def test_priced_row_in_other_config_is_not_edited(
    rows, spend, repo, monkeypatch, capsys
):
    text = _other(repo, "prod.json", _priced_json())
    result = _prepare(monkeypatch, capsys, repo)
    assert (repo / "prod.json").read_text() == text
    assert ("prod.json", "gpt-4o", "config_row_has_overrides") in _skipped(
        result, "prod.json"
    )
    assert "config_row_has_overrides" in _body(repo).split("Not changed:")[1]
    assert 'MODEL = "gpt-5.6-luna"' in (repo / "app.py").read_text()


def test_priced_row_in_other_config_is_not_edited_without_config(
    rows, spend, repo, monkeypatch, capsys
):
    text = _other(repo, "prod.json", _priced_json())
    result = _prepare(monkeypatch, capsys, repo, config=None)
    assert (repo / "prod.json").read_text() == text
    assert ("prod.json", "gpt-4o", "config_row_has_overrides") in _skipped(
        result, "prod.json"
    )


def test_priced_alias_or_environment_row_in_other_config_is_not_edited(
    rows, spend, repo, monkeypatch, capsys
):
    row = {"provider": "openai", "model": "gpt-4o"} | PRICED
    alias = _other(repo, "alias.json", json.dumps({"aliases": {"p": row}}))
    env = _other(
        repo, "env.json", json.dumps({"environments": {"prod": {"models": [row]}}})
    )
    result = _prepare(monkeypatch, capsys, repo)
    assert (repo / "alias.json").read_text() == alias
    assert (repo / "env.json").read_text() == env
    assert _skipped(result, "alias.json") and _skipped(result, "env.json")


def test_plain_row_in_other_config_is_still_swapped(
    rows, spend, repo, monkeypatch, capsys
):
    row = {"provider": "openai", "model": "gpt-4o"}
    _other(repo, "prod.json", json.dumps({"models": [row]}))
    result = _prepare(monkeypatch, capsys, repo)
    assert '"gpt-5.6-luna"' in (repo / "prod.json").read_text()
    assert not _skipped(result, "prod.json")


@pytest.mark.parametrize(
    "text",
    ["{not json", '["gpt-4o"]', '{"default": "gpt-4o"}'],
    ids=["bad", "list", "key"],
)
def test_other_json_without_model_rows_is_not_skipped_for_overrides(
    rows, spend, repo, monkeypatch, capsys, text
):
    _other(repo, "other.json", text)
    result = _prepare(monkeypatch, capsys, repo)
    assert not _skipped(result, "other.json")


def test_priced_other_config_does_not_change_the_contract_verdict(
    rows, spend, repo, monkeypatch, capsys
):
    twin = repo.parent / "twin"
    shutil.copytree(repo, twin)
    _other(twin, "prod.json", _priced_json())
    base = _prepare(monkeypatch, capsys, repo)
    with_other = _prepare(monkeypatch, capsys, twin)
    for key in ("decision", "reason", "approval_line"):
        assert with_other[key] == base[key]


@pytest.mark.parametrize("name", ["prod.JSON", "prod.yml"])
def test_priced_json_content_under_another_suffix_is_not_edited(
    rows, spend, repo, monkeypatch, capsys, name
):
    text = _other(repo, name, _priced_json())
    result = _prepare(monkeypatch, capsys, repo)
    assert (repo / name).read_text() == text
    assert ("gpt-4o", "config_row_has_overrides") in {
        (s["model"], s["reason"]) for s in result["skipped"] if s["path"] == name
    }


def test_only_priced_row_in_other_config_gives_decision_none(
    rows, spend, repo, monkeypatch, capsys
):
    (repo / "app.py").unlink()
    (repo / ".github" / "workflows" / "ci.yml").unlink()
    (repo / "benchmark.json").write_text(json.dumps({"models": []}))
    text = _other(repo, "prod.json", _priced_json())
    result = _prepare(monkeypatch, capsys, repo)
    assert result["decision"] == "none" and result["pr"] is None
    assert result["swaps"] == [] and (repo / "prod.json").read_text() == text
    assert not (repo.parent / "body.md").exists()


def test_priced_uncovered_row_in_other_config_no_longer_blocks_the_line(
    rows, spend, repo, monkeypatch, capsys
):
    _other(
        repo,
        "prod.json",
        json.dumps({"models": [{"provider": "openai", "model": "gpt-4.1"} | PRICED]}),
    )
    result = _prepare(monkeypatch, capsys, repo)
    assert result["approval_line"] is not None
    assert result["reason"] == "paid check not approved"


def _link_to_app(repo, name="a_link.py"):
    (repo / "z_real.py").write_text('MODEL = "gpt-4o"\n', encoding="utf-8")
    (repo / name).symlink_to("z_real.py")


def test_symlinked_source_file_is_skipped_not_written_through(
    rows, spend, repo, monkeypatch, capsys
):
    _link_to_app(repo)
    result = _prepare(monkeypatch, capsys, repo)
    assert (repo / "a_link.py").is_symlink()
    assert [s["path"] for s in result["swaps"] if s["path"].endswith(".py")].count(
        "z_real.py"
    ) == 1
    assert 'gpt-4o"' not in (repo / "z_real.py").read_text()
    assert all(s["path"] != "a_link.py" for s in result["swaps"])
    assert ("a_link.py", "symlinked_file") in {
        (s["path"], s["reason"]) for s in result["skipped"]
    }


def test_body_lists_a_symlinked_file_once_under_not_changed(
    rows, spend, repo, monkeypatch, capsys
):
    _link_to_app(repo)
    _prepare(monkeypatch, capsys, repo)
    body = _body(repo)
    assert body.count("a_link.py") == 1
    assert "a_link.py:1" not in body.split("Not changed")[0]


def test_symlink_to_a_file_in_a_subdirectory_is_skipped(
    rows, spend, repo, monkeypatch, capsys
):
    (repo / "real").mkdir()
    (repo / "real" / "m.py").write_text('MODEL = "gpt-4o"\n', encoding="utf-8")
    (repo / "m_link.py").symlink_to("real/m.py")
    result = _prepare(monkeypatch, capsys, repo)
    assert [s["path"] for s in result["swaps"]].count("real/m.py") == 1
    assert all(s["path"] != "m_link.py" for s in result["swaps"])
    assert ("m_link.py", "symlinked_file") in {
        (s["path"], s["reason"]) for s in result["skipped"]
    }


def _solo_repo(repo, target):
    solo = repo.parent / "solo"
    solo.mkdir()
    (solo / target).write_text('MODEL = "gpt-4o"\n', encoding="utf-8")
    (solo / "a_link.py").symlink_to(target)
    return solo


def test_symlink_to_unscanned_file_is_not_written(
    rows, spend, repo, monkeypatch, capsys
):
    solo = _solo_repo(repo, "notes.txt")
    before = (solo / "notes.txt").read_bytes()
    result = _prepare(monkeypatch, capsys, solo, config=None)
    assert (solo / "notes.txt").read_bytes() == before
    assert (solo / "a_link.py").is_symlink()
    assert result["swaps"] == [] and result["decision"] == "none"
    assert ("a_link.py", "symlinked_file") in {
        (s["path"], s["reason"]) for s in result["skipped"]
    }


def test_files_written_match_swap_paths_with_symlink(
    rows, spend, repo, monkeypatch, capsys
):
    _link_to_app(repo)
    files = [p for p in repo.rglob("*") if p.is_file() and not p.is_symlink()]
    before = {p: p.read_bytes() for p in files}
    result = _prepare(monkeypatch, capsys, repo)
    changed = {
        p.relative_to(repo).as_posix()
        for p, data in before.items()
        if p.read_bytes() != data
    }
    assert changed == {s["path"] for s in result["swaps"]}
    assert "z_real.py" in changed and "a_link.py" not in changed


def test_approval_after_symlink_prepare_names_real_file(
    rows, spend, repo, monkeypatch, capsys
):
    _link_to_app(repo)
    line = _line(monkeypatch, capsys, repo)
    main = _main_checkout(repo)
    _link_to_app(main)
    code, run, _ = _approve(monkeypatch, capsys, main, line)
    paths = {s["path"] for s in run["swaps"]}
    assert code == 0 and "z_real.py" in paths and "a_link.py" not in paths


def test_workflow_symlink_keeps_its_workflow_reason(
    rows, spend, repo, monkeypatch, capsys
):
    workflow = repo / ".github" / "workflows" / "ci.yml"
    (repo / "models.yml").symlink_to(workflow)
    result = _prepare(monkeypatch, capsys, repo)
    assert ("models.yml", "workflow_file") in {
        (s["path"], s["reason"]) for s in result["skipped"]
    }


def _git(cwd, *args):
    subprocess.run(
        [
            "git",
            "-c",
            "protocol.file.allow=always",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.test",
            *args,
        ],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def _with_submodule(repo, where="sub", extra=()):
    """Track a file-protocol submodule at `where`, holding a retiring ID."""
    inner = repo.parent / "inner"
    inner.mkdir()
    _git(inner, "init", "-q")
    for name in ("lib.py", *extra):
        (inner / name).parent.mkdir(parents=True, exist_ok=True)
        (inner / name).write_text('MODEL = "gpt-4o"\n', encoding="utf-8")
    _git(inner, "add", ".")
    _git(inner, "commit", "-qm", "inner")
    _git(repo, "init", "-q")
    _git(repo, "submodule", "add", "-q", str(inner), where)
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "outer")


def test_reference_in_submodule_is_skipped_and_not_written(
    rows, spend, repo, monkeypatch, capsys
):
    _with_submodule(repo)
    lib = repo / "sub" / "lib.py"
    before = lib.read_bytes()
    result = _prepare(monkeypatch, capsys, repo)
    assert lib.read_bytes() == before
    assert {
        "path": "sub/lib.py",
        "line": 1,
        "model": "gpt-4o",
        "reason": "submodule",
    } in result["skipped"]
    assert all(not s["path"].startswith("sub/") for s in result["swaps"])
    assert "app.py" in {s["path"] for s in result["swaps"]}


def test_submodule_skip_holds_when_source_is_a_subdirectory(
    rows, spend, repo, monkeypatch, capsys
):
    (repo / "src").mkdir()
    (repo / "app.py").rename(repo / "src" / "app.py")
    _with_submodule(repo, where="src/sub")
    result = _prepare(monkeypatch, capsys, repo / "src", config=None)
    reasons = {s["path"]: s["reason"] for s in result["skipped"]}
    assert reasons["sub/lib.py"] == "submodule"
    assert "app.py" in {s["path"] for s in result["swaps"]}


def test_file_deep_in_submodule_is_skipped_and_prefix_sibling_is_swapped(
    rows, spend, repo, monkeypatch, capsys
):
    _with_submodule(repo, extra=("a/b.py",))
    (repo / "subway").mkdir()
    (repo / "subway" / "x.py").write_text('M = "gpt-4o"\n', encoding="utf-8")
    _git(repo, "add", "subway")
    _git(repo, "commit", "-qm", "sibling")
    result = _prepare(monkeypatch, capsys, repo)
    reasons = {s["path"]: s["reason"] for s in result["skipped"]}
    assert reasons["sub/a/b.py"] == "submodule"
    assert "subway/x.py" in {s["path"] for s in result["swaps"]}


def test_only_submodule_reference_reports_none_and_lists_it_skipped(
    rows, spend, tmp_path, monkeypatch, capsys
):
    repo = tmp_path / "repo"
    repo.mkdir()
    _with_submodule(repo)
    result = _prepare(monkeypatch, capsys, repo, config=None)
    assert result["swaps"] == [] and result["decision"] == "none"
    assert [s["reason"] for s in result["skipped"]] == ["submodule"]


def test_body_lists_submodule_reference_under_not_changed(
    rows, spend, repo, monkeypatch, capsys
):
    _with_submodule(repo)
    _prepare(monkeypatch, capsys, repo)
    assert "sub/lib.py" in _body(repo) and "submodule" in _body(repo)


def test_audit_source_still_reports_submodule_reference(
    rows, repo, monkeypatch, capsys
):
    _with_submodule(repo)
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(repo), "--json"]
    )
    with contextlib.suppress(SystemExit):
        cli.main()
    out = json.loads(capsys.readouterr().out)
    found = {r["path"]: r for r in out["references"]}
    assert found["sub/lib.py"]["retirement"]["status"] == "retiring"
    assert out["decision"] == "inconclusive"


def test_retirement_pr_ignores_the_overlay(rows, spend, repo, monkeypatch, capsys):
    overlay = repo / ".llm-preflight" / "models.json"
    overlay.parent.mkdir()
    row = {"status": "active", "as_of": "2026-11-19", "source_url": URL}
    overlay.write_text(
        json.dumps({"schema_version": 1, "retirements": {"openai": {"gpt-4o": row}}})
    )
    monkeypatch.chdir(repo)

    _prepare(monkeypatch, capsys, repo)

    assert 'MODEL = "gpt-5.6-luna"' in (repo / "app.py").read_text()


def _commit_all(repo):
    if not (repo / ".git").exists():
        _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "tree")


def _edit(repo, name="app.py"):
    path = repo / name
    path.write_text(path.read_text(encoding="utf-8") + "# wip\n", encoding="utf-8")


def _tree(repo):
    return {
        path.relative_to(repo): path.read_bytes()
        for path in repo.rglob("*")
        if path.is_file() and ".git" not in path.parts
    }


def _assert_refused(repo, outcome, *names):
    code, result, err = outcome
    assert code == 2
    assert result is None
    assert "--allow-dirty" in err
    assert all(name in err for name in names)
    assert not (repo.parent / "body.md").exists()


@pytest.mark.parametrize("stage", [False, True], ids=["unstaged", "staged"])
def test_uncommitted_changes_are_refused_before_any_write(
    rows, spend, repo, monkeypatch, capsys, stage
):
    _commit_all(repo)
    _edit(repo)
    if stage:
        _git(repo, "add", "app.py")
    before = _tree(repo)

    outcome = _run(monkeypatch, capsys, repo)

    _assert_refused(repo, outcome, "app.py")
    assert _tree(repo) == before


def test_untracked_file_it_would_edit_is_refused(
    rows, spend, repo, monkeypatch, capsys
):
    _commit_all(repo)
    (repo / "new [1].py").write_text('MODEL = "gpt-4o"\n', encoding="utf-8")
    before = _tree(repo)

    outcome = _run(monkeypatch, capsys, repo)

    _assert_refused(repo, outcome, "new [1].py")
    assert _tree(repo) == before


def test_unrelated_untracked_and_touched_files_are_allowed(
    rows, spend, repo, monkeypatch, capsys
):
    _commit_all(repo)
    (repo / "notes.txt").write_text("scratch\n", encoding="utf-8")
    os.utime(repo / "app.py", (1, 1))

    result = _prepare(monkeypatch, capsys, repo)

    assert "app.py" in {swap["path"] for swap in result["swaps"]}


def test_changes_outside_the_source_directory_are_allowed(
    rows, spend, repo, monkeypatch, capsys
):
    (repo / "src").mkdir()
    (repo / "app.py").rename(repo / "src" / "app.py")
    _commit_all(repo)
    _edit(repo, "benchmark.json")

    result = _prepare(monkeypatch, capsys, repo / "src", config=None)

    assert "app.py" in {swap["path"] for swap in result["swaps"]}


def test_repository_without_a_commit_is_refused(rows, spend, repo, monkeypatch, capsys):
    _git(repo, "init", "-q")
    before = _tree(repo)

    _assert_refused(repo, _run(monkeypatch, capsys, repo))
    assert _tree(repo) == before


def test_repository_git_cannot_read_is_refused(rows, spend, repo, monkeypatch, capsys):
    (repo / ".git").mkdir()
    before = _tree(repo)

    _assert_refused(repo, _run(monkeypatch, capsys, repo))
    assert _tree(repo) == before


def test_nothing_to_replace_in_a_dirty_tree_still_exits_0(
    rows, spend, repo, monkeypatch, capsys
):
    del rows["openai", "gpt-4o"], rows["openai", "gpt-4.1"]
    _commit_all(repo)
    _edit(repo)

    assert _prepare(monkeypatch, capsys, repo)["decision"] == "none"


def test_allow_dirty_edits_a_tree_with_uncommitted_changes(
    rows, spend, repo, monkeypatch, capsys
):
    _commit_all(repo)
    _edit(repo)

    code, result, _ = _run(monkeypatch, capsys, repo, "--allow-dirty")

    assert code == 0
    assert "app.py" in {swap["path"] for swap in result["swaps"]}
    assert "# wip" in (repo / "app.py").read_text(encoding="utf-8")


def test_approval_run_does_not_check_for_uncommitted_changes(
    rows, spend, repo, monkeypatch, capsys
):
    line = _line(monkeypatch, capsys, repo)
    checkout = _main_checkout(repo)
    _commit_all(checkout)
    _edit(checkout)

    code, result, _ = _approve(monkeypatch, capsys, checkout, line)

    assert code == 0
    assert result["stage"] == "run"


def test_allow_dirty_with_an_approval_comment_is_a_usage_error(
    rows, spend, repo, monkeypatch, capsys
):
    code, _, err = _approve(
        monkeypatch, capsys, repo, "/llm-preflight approve", "--allow-dirty"
    )

    assert code == 2
    assert "--allow-dirty cannot be combined with --approve-comment" in err
    assert spend["benchmark"] == 0


def _refused_untouched(monkeypatch, capsys, repo, source, target):
    before = target.read_bytes()
    code, result, err = _run(monkeypatch, capsys, source, config=None)
    assert code == 2
    assert result is None
    assert target.name in err and "--allow-dirty" in err
    assert target.read_bytes() == before


def test_file_in_a_nested_repository_is_refused(rows, spend, repo, monkeypatch, capsys):
    _commit_all(repo)
    nest = repo / "nest"
    nest.mkdir()
    (nest / "inner.py").write_text('MODEL = "gpt-4o"\n', encoding="utf-8")
    _commit_all(nest)
    _edit(nest, "inner.py")

    _refused_untouched(monkeypatch, capsys, repo, repo, nest / "inner.py")


def test_file_in_an_ignored_source_directory_is_refused(
    rows, spend, repo, monkeypatch, capsys
):
    (repo / ".gitignore").write_text("scratch/\n", encoding="utf-8")
    _commit_all(repo)
    scratch = repo / "scratch"
    scratch.mkdir()
    (scratch / "draft.py").write_text('MODEL = "gpt-4o"\n', encoding="utf-8")

    _refused_untouched(monkeypatch, capsys, repo, scratch, scratch / "draft.py")


@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
def test_edited_file_git_is_told_not_to_watch_is_refused(
    rows, spend, repo, monkeypatch, capsys, flag
):
    _commit_all(repo)
    _git(repo, "update-index", flag, "app.py")
    _edit(repo)
    before = _tree(repo)

    outcome = _run(monkeypatch, capsys, repo)

    _assert_refused(repo, outcome, "app.py", flag.removeprefix("--"))
    assert _tree(repo) == before


_PRICE_MAPS = {
    "p.py": 'P = {"gpt-4o": 30}\n',
    "p.js": 'const p = {"gpt-4o": 30};\n',
    "p.json": '{"gpt-4o": 30}\n',
    "p.yaml": '"gpt-4o": 30\n',
    "p.toml": '"gpt-4o" = 30\n',
}


def _clean(tmp_path, files):
    clean = tmp_path / "clean"
    clean.mkdir()
    for name, text in files.items():
        (clean / name).write_bytes(text.encode("utf-8"))
    return clean


def _why(result, path):
    return [s["reason"] for s in result["skipped"] if s["path"] == path]


def test_price_map_keys_are_kept_and_listed(rows, spend, repo, monkeypatch, capsys):
    for name, text in _PRICE_MAPS.items():
        (repo / name).write_text(text, encoding="utf-8")
    result = _prepare(monkeypatch, capsys, repo)
    for name, text in _PRICE_MAPS.items():
        assert (repo / name).read_text() == text
        assert _why(result, name) == ["not_used_as_model"]
    body = _body(repo)
    assert "- `p.py:1` `gpt-4o`: not_used_as_model" in body
    assert "add the new model there if the code needs it" in body


def test_key_and_value_on_one_line_are_listed_and_swapped(
    rows, spend, tmp_path, monkeypatch, capsys
):
    clean = _clean(tmp_path, {"m.py": 'M = {"gpt-4o": "gpt-4o"}\r\n'})
    result = _prepare(monkeypatch, capsys, clean, config=None)
    assert (clean / "m.py").read_bytes() == b'M = {"gpt-4o": "gpt-5.6-luna"}\r\n'
    assert [s["line"] for s in result["swaps"]] == [1]
    assert _why(result, "m.py") == ["not_used_as_model"]


def test_only_keys_opens_no_pull_request(rows, spend, tmp_path, monkeypatch, capsys):
    clean = _clean(tmp_path, _PRICE_MAPS)
    code, result, _ = _run(monkeypatch, capsys, clean, config=None)
    assert code == 0 and result["decision"] == "none" and result["pr"] is None
    assert not result["swaps"] and len(result["skipped"]) == len(_PRICE_MAPS)
    assert not (tmp_path / "body.md").exists()


def test_a_parenthesized_id_in_a_compared_list_is_kept_and_listed(
    rows, spend, tmp_path, monkeypatch, capsys
):
    text = 'const x = [("gpt-4o"), "b"].includes(m);\n'
    clean = _clean(tmp_path, {"p.js": text})
    result = _prepare(monkeypatch, capsys, clean, config=None)
    assert (clean / "p.js").read_text() == text
    assert not result["swaps"]
    assert _why(result, "p.js") == ["not_used_as_model"]


@pytest.mark.parametrize(
    "text",
    [
        'const x = P[("gpt-4o")];\n',
        'const x = P.get(("gpt-4o"));\n',
        'const x = {[("gpt-4o")]: 1};\n',
        'const x = (([("gpt-4o")])).includes(m);\n',
    ],
    ids=["index", "get", "computed-key", "list"],
)
def test_a_wrapped_key_lookup_or_list_is_kept_and_listed(
    rows, spend, tmp_path, monkeypatch, capsys, text
):
    clean = _clean(tmp_path, {"p.js": text})
    result = _prepare(monkeypatch, capsys, clean, config=None)
    assert (clean / "p.js").read_text() == text
    assert not result["swaps"]
    assert _why(result, "p.js") == ["not_used_as_model"]


@pytest.mark.parametrize(
    "condition",
    ["('gpt-4o') == inputs.m", "inputs.m != (('gpt-4o'))"],
    ids=["left", "right"],
)
def test_a_wrapped_comparison_in_an_expression_is_kept_and_listed(
    rows, spend, tmp_path, monkeypatch, capsys, condition
):
    text = "if: ${{ " + condition + " }}\n"
    clean = _clean(tmp_path, {"w.yaml": text})
    result = _prepare(monkeypatch, capsys, clean, config=None)
    assert (clean / "w.yaml").read_text() == text
    assert not result["swaps"]
    assert _why(result, "w.yaml") == ["not_used_as_model"]


@pytest.mark.parametrize(
    "condition",
    ["''gpt-4o'' == inputs.m", "inputs.m != ''gpt-4o''"],
    ids=["left", "right"],
)
def test_a_comparison_in_a_single_quoted_expression_is_kept_and_listed(
    rows, spend, tmp_path, monkeypatch, capsys, condition
):
    text = "if: '${{ " + condition + " }}'\n"
    clean = _clean(tmp_path, {"w.yaml": text})
    result = _prepare(monkeypatch, capsys, clean, config=None)
    assert (clean / "w.yaml").read_text() == text
    assert not result["swaps"]
    assert _why(result, "w.yaml") == ["not_used_as_model"]


def test_kept_key_does_not_block_the_contract(rows, spend, repo, monkeypatch, capsys):
    (repo / "p.py").write_text('P = {"gpt-4.1": 30}\n', encoding="utf-8")
    result = _prepare(monkeypatch, capsys, repo)
    assert result["approval_line"] and all(s["covered"] for s in result["swaps"])
    assert _why(result, "p.py") == ["not_used_as_model"]


def test_body_without_a_kept_name_omits_the_advice(
    rows, spend, repo, monkeypatch, capsys
):
    _prepare(monkeypatch, capsys, repo)
    assert "if the code needs it" not in _body(repo)


def test_a_plan_without_a_maximum_cost_is_never_approved(monkeypatch):
    monkeypatch.setattr(retirement_pr, "_plan_prefix", lambda plan: "0" * 8)
    plan = {"possible_requests": 1, "maximum_estimated_cost_usd": None}
    comment = "/llm-preflight approve requests=1 max-usd=1 plan=00000000"

    outcome = retirement_pr.check_approval(
        comment, "maintainer", "https://example.test/c/1", plan
    )

    assert outcome == {"state": "refused", "reason": "the plan has no maximum cost"}


def test_a_candidate_file_that_names_a_retiring_model_is_not_swapped(
    rows, spend, repo, monkeypatch, capsys
):
    (repo / "retirement-candidate.json").write_text('{"model": "gpt-4o"}\n')

    result = _prepare(monkeypatch, capsys, repo)

    assert all(s["path"] != "retirement-candidate.json" for s in result["swaps"])
    assert [
        s["reason"]
        for s in result["skipped"]
        if s["path"] == "retirement-candidate.json"
    ] == ["candidate_file"]
    assert spend["benchmark"] == 0


def test_unbounded_reason_names_the_setting(rows, spend, repo, monkeypatch, capsys):
    path = repo / "benchmark.json"
    config = json.loads(path.read_text())
    config["request"] = {"max_output_tokens": 0}
    config.pop("max_estimated_cost_usd", None)
    path.write_text(json.dumps(config))

    result = _prepare(monkeypatch, capsys, repo)

    assert result["approval_line"] is None
    assert "request.max_output_tokens" in result["reason"]
    assert "bundled price" not in result["reason"]


def test_an_approved_run_lists_no_swap_for_an_id_with_a_date_suffix(
    rows, spend, repo, monkeypatch, capsys
):
    source = 'M = "gpt-4o@20250414"\n'
    (repo / "dated.py").write_text(source, encoding="utf-8")
    main = _main_checkout(repo)
    (main / "dated.py").write_text(source, encoding="utf-8")
    line = _line(monkeypatch, capsys, repo)

    code, result, _ = _approve(monkeypatch, capsys, main, line)

    assert code == 0 and result["stage"] == "run"
    assert "dated.py" not in {swap["path"] for swap in result["swaps"]}


def test_a_refused_approval_writes_no_pull_request_body(
    rows, spend, repo, monkeypatch, capsys
):
    line = _line(monkeypatch, capsys, repo)
    body = repo.parent / "body.md"
    body.unlink()

    code, result, _ = _approve(monkeypatch, capsys, _main_checkout(repo), f"ok {line}")

    assert (code, result["stage"]) == (2, "refused")
    assert result["pr"]
    assert not body.exists()


def test_an_id_that_cannot_be_replaced_in_the_text_is_reported_skipped(
    rows, spend, repo, monkeypatch, capsys
):
    (repo / "app.py").write_text('model = "gpt-4" "o"\n', encoding="utf-8")

    result = _prepare(monkeypatch, capsys, repo)

    assert ("app.py", "gpt-4o") in [
        (item["path"], item["model"]) for item in result["skipped"]
    ]


def test_failed_save_prints_result(rows, spend, repo, monkeypatch, capsys):
    line = _line(monkeypatch, capsys, repo)
    (repo.parent / "body.md").unlink()

    def refuse(result, output_dir):
        raise OSError("disk full")

    monkeypatch.setattr("llm_preflight.runner.save_result", refuse)

    code, result, err = _approve(monkeypatch, capsys, _main_checkout(repo), line)

    assert code == 2 and spend["benchmark"] == 1
    assert result["decision"]["state"] == "pass"
    assert "disk full" in err
    assert not (repo.parent / "body.md").exists()


@pytest.mark.parametrize("body", ["missing/body.md", ".", "dangling.md", "loop.md"])
def test_unwritable_body_edits_and_sends_nothing(
    rows, spend, repo, monkeypatch, capsys, body
):
    before = (repo / "app.py").read_text()
    (repo.parent / "dangling.md").symlink_to(repo.parent / "missing" / "body.md")
    (repo.parent / "loop.md").symlink_to(repo.parent / "loop.md")

    code, _, err = _run(monkeypatch, capsys, repo, "--body", str(repo.parent / body))

    assert code == 2 and "cannot write --body" in err
    assert (repo / "app.py").read_text() == before
    assert spend["benchmark"] == 0


def test_cancel_message_says_the_tree_may_be_edited(rows, repo, monkeypatch, capsys):
    def interrupt(**kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr("llm_preflight.retirement_pr.run", interrupt)

    code, _, err = _run(monkeypatch, capsys, repo)

    assert code == 130
    assert "--source may already be edited" in err


def _copy_app(repo, where):
    target = repo / where / "app.py"
    target.parent.mkdir(parents=True)
    shutil.copy(repo / "app.py", target)


@pytest.mark.parametrize(
    "where", ["locales/sk-SK", "locales/sk-CZ", "messages.sk-SK.d"]
)
def test_a_locale_folder_that_reads_like_a_key_keeps_its_name(
    rows, spend, repo, monkeypatch, capsys, where
):
    _copy_app(repo, where)

    result = _prepare(monkeypatch, capsys, repo)

    name = f"{where}/app.py"
    assert name in {swap["path"] for swap in result["swaps"]}
    assert f"`{name}:" in _body(repo)
    assert "[REDACTED]" not in json.dumps(result) + _body(repo)


@pytest.mark.parametrize(
    "where",
    [
        "sk-abcdefghijklmnop123",
        "sk-SK/sk-abcdefghijklmnop123",
        "sk-AB.abcdefghijklmnop123",
        "sk-SK-abcdefghijklmnop123",
        "sk-abcdefghijklmnop123-sk-SK",
    ],
)
def test_a_path_that_holds_a_key_is_still_redacted(
    rows, spend, repo, monkeypatch, capsys, where
):
    _copy_app(repo, where)

    result = _prepare(monkeypatch, capsys, repo)

    printed = json.dumps(result) + _body(repo)
    assert "abcdefghijk" not in printed
    assert "[REDACTED]" in printed
    assert "gpt-5.6-luna" in (repo / where / "app.py").read_text()


@pytest.mark.parametrize(
    "where", ["AIzaabcdefghijklmno-sk-AB", "xai-abcdefghijkl-sk-AB"]
)
def test_a_locale_that_completes_a_key_pattern_stays_masked(
    rows, spend, repo, monkeypatch, capsys, where
):
    # Only with the locale's length does the text reach the pattern's minimum.
    _copy_app(repo, where)

    result = _prepare(monkeypatch, capsys, repo)

    printed = json.dumps(result) + _body(repo)
    assert "sk-AB" not in printed
    assert "[REDACTED]" in printed


def test_a_short_bearer_value_behind_a_locale_is_still_redacted(
    rows, spend, repo, monkeypatch, capsys
):
    # Without the locale's length, the value is under the pattern's minimum.
    folder = repo / "Bearer sk-AB"
    folder.mkdir()
    shutil.copy(repo / "app.py", folder / "abcdefghij.py")

    result = _prepare(monkeypatch, capsys, repo)

    printed = json.dumps(result) + _body(repo)
    assert "abcdefghij" not in printed
    assert "[REDACTED]" in printed


_POINTER_CLEAN = """\
import hashlib, sys

data = sys.stdin.buffer.read()
sys.stdout.buffer.write(
    b"version https://git-lfs.github.com/spec/v1\\noid sha256:%s\\nsize %d\\n"
    % (hashlib.sha256(data).hexdigest().encode(), len(data))
)
"""


def _commit_lfs_file(repo):
    """A file committed through a clean filter that stores a Git LFS pointer,
    with stat data that makes Git read it again."""
    clean = repo.parent / "pointer_clean.py"
    clean.write_text(_POINTER_CLEAN)
    (repo / ".gitattributes").write_text("*.bin filter=fake\n")
    (repo / "weights.bin").write_bytes(b"model weights\n" * 200)
    _git(repo, "init", "-q")
    command = f'"{Path(sys.executable).as_posix()}" "{clean.as_posix()}"'
    _git(repo, "config", "filter.fake.clean", command)
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "tree")
    os.utime(repo / "weights.bin", (1, 1))


def test_an_unchanged_lfs_file_is_not_an_uncommitted_change(
    rows, spend, repo, monkeypatch, capsys
):
    _commit_lfs_file(repo)

    code, result, err = _run(monkeypatch, capsys, repo)

    assert code == 0, err
    assert result["swaps"]


@pytest.mark.parametrize("same_size", [False, True])
def test_an_edited_lfs_file_is_still_an_uncommitted_change(
    rows, spend, repo, monkeypatch, capsys, same_size
):
    _commit_lfs_file(repo)
    path = repo / "weights.bin"
    data = path.read_bytes()
    path.write_bytes(data.upper() if same_size else data + b"more")

    _assert_refused(repo, _run(monkeypatch, capsys, repo), "weights.bin")


def test_a_deleted_lfs_file_is_still_an_uncommitted_change(
    rows, spend, repo, monkeypatch, capsys
):
    _commit_lfs_file(repo)
    (repo / "weights.bin").unlink()

    _assert_refused(repo, _run(monkeypatch, capsys, repo), "weights.bin")


def test_a_staged_new_file_is_refused_by_name(rows, spend, repo, monkeypatch, capsys):
    _commit_all(repo)
    (repo / "new.txt").write_text("not committed yet\n")
    _git(repo, "add", "new.txt")

    _assert_refused(repo, _run(monkeypatch, capsys, repo), "new.txt")


def test_hostile_file_name_stays_in_its_cell():
    path = "src/a|b`@octocat [x](y).py"
    place = {"path": path, "line": 1, "model": "m`|"}
    body = retirement_pr.build_body(
        {
            "decision": "inconclusive",
            "reason": "r",
            "call_sites": [],
            "call_sites_note": None,
            "swaps": [
                {
                    **place,
                    "replacement": "n`|",
                    "covered": True,
                    "retirement_date": None,
                    "source_url": "https://example.test/a|b",
                }
            ],
            "skipped": [{**place, "reason": "symlink"}],
            "plan": None,
            "approval_line": None,
            "stage": "prepared",
        }
    )

    cell = "`src/a\\|b'@octocat [x](y).py:1`"
    assert f"| {cell} | `m'\\|` | `n'\\|` | n/a | https://example.test/a\\|b |" in body
    assert f"- {cell} `m'\\|`: symlink" in body


def test_unverified_replacement_is_marked(tmp_path):
    (tmp_path / "a.py").write_text(
        'model = "gpt-4o"\nmodel = "claude-3-opus-20240229"\n', encoding="utf-8"
    )

    swaps, _ = retirement_pr.collect_swaps(
        tmp_path.resolve(), date(2026, 12, 26), set()
    )
    for swap in swaps:
        swap["covered"] = True
    body = retirement_pr.build_body(
        {
            "decision": "inconclusive",
            "reason": "r",
            "call_sites": [],
            "call_sites_note": None,
            "swaps": swaps,
            "skipped": [],
            "plan": None,
            "approval_line": None,
            "stage": "prepared",
        }
    )

    marked = [line for line in body.splitlines() if "no retirement row" in line]
    assert len(marked) == 1
    assert "| `gpt-6-luna` not verified: no retirement row |" in marked[0]
    assert "claude-3-opus" in body


@pytest.mark.parametrize(
    "signum", [signal.SIGINT, signal.SIGTERM], ids=lambda s: s.name
)
def test_signal_stops_the_paid_check_and_keeps_what_finished(
    rows, stop_on_first_request, repo, monkeypatch, capsys, signum
):
    line = _line(monkeypatch, capsys, repo)
    checkout = _main_checkout(repo)
    before = (checkout / "app.py").read_text()
    sent = stop_on_first_request(signum)

    code, result, err = _approve(monkeypatch, capsys, checkout, line, "--no-env-file")

    assert code == 128 + signum and result is None
    assert len(sent) == 1
    assert f"stopped ({signum.name}): 1 of 1 requests finished" in err
    (saved,) = (checkout.parent / "res").glob("*.json")
    assert json.loads(saved.read_text())["cancelled"]["signal"] == signum.name
    # An approved run edits nothing, and a stopped one must not replace the body.
    assert (checkout / "app.py").read_text() == before
    assert "paid check not approved" in _body(repo)


def test_retirement_pr_leaves_compiler_options_unchanged(
    spend, tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: TODAY)
    source = tmp_path / "repo"
    source.mkdir()
    files = {
        "build.yaml": "opt: [O0, O1, O2, O3]\nprimary: o3\n",
        ".env.example": "OPT_LEVEL=O3\n",
    }
    for name, text in files.items():
        (source / name).write_text(text, encoding="utf-8")

    result = _prepare(monkeypatch, capsys, source, config=None)

    assert result["swaps"] == []
    assert {n: (source / n).read_text(encoding="utf-8") for n in files} == files


@pytest.mark.parametrize(
    "extra",
    [{}, {"prompt": None}, {"profiles": []}],
    ids=["no-prompt", "null-prompt", "empty-profiles"],
)
def test_prompts_only_contract_shows_no_cost(
    extra, rows, spend, repo, monkeypatch, capsys
):
    config = json.loads((repo / "benchmark.json").read_text())
    config["prompts"] = [{"name": "p", "prompt": config.pop("prompt")}]
    (repo / "benchmark.json").write_text(json.dumps(config | extra))
    result = _prepare(monkeypatch, capsys, repo)
    assert result["plan"] is None and result["approval_line"] is None
    assert result["reason"].startswith("the contract has only prompts")
    body = _body(repo)
    assert "Plan:" not in body and "/llm-preflight approve" not in body
    comment = "/llm-preflight approve requests=8 max-usd=1 plan=00000000"
    code, refused, _ = _approve(monkeypatch, capsys, _main_checkout(repo), comment)
    assert code == 2 and refused["stage"] == "refused"
    assert spend["benchmark"] == 0 and spend["env"] == 0


def _rows_of(result, path):
    return [(s["model"], s["reason"]) for s in result["skipped"] if s["path"] == path]


def test_dated_value_beside_a_key_is_listed_with_its_own_reason(
    rows, spend, tmp_path, monkeypatch, capsys
):
    text = '{"gpt-4o": "gpt-4o@20240229"}\n'
    clean = _clean(tmp_path, {"a.json": text})
    code, result, _ = _run(monkeypatch, capsys, clean, config=None)
    assert _rows_of(result, "a.json") == [
        ("gpt-4o", "not_used_as_model"),
        ("gpt-4o", "alias_unmapped"),
    ]
    assert (clean / "a.json").read_text() == text
    assert code == 0 and result["decision"] == "none" and not result["swaps"]


def test_dated_value_beside_a_swapped_id_is_listed(
    rows, spend, tmp_path, monkeypatch, capsys
):
    clean = _clean(tmp_path, {"a.json": '["gpt-4o", "gpt-4o@20240229"]\n'})
    result = _prepare(monkeypatch, capsys, clean, config=None)
    assert [s["line"] for s in result["swaps"]] == [1]
    assert _rows_of(result, "a.json") == [("gpt-4o", "alias_unmapped")]
    assert (clean / "a.json").read_text() == '["gpt-5.6-luna", "gpt-4o@20240229"]\n'
    body = (tmp_path / "body.md").read_text(encoding="utf-8")
    assert "- `a.json:1` `gpt-4o`: alias_unmapped" in body


@pytest.mark.parametrize("suffix", ["001", "202402290"])
@pytest.mark.parametrize(
    "line, swapped, reasons",
    [
        (
            '{{"gpt-4o": 1, model: gpt-4o@{}}}\n',
            0,
            ["not_used_as_model", "token_not_found"],
        ),
        ('{{"a": "gpt-4o", model: gpt-4o@{}}}\n', 1, ["token_not_found"]),
    ],
    ids=["key", "use"],
)
def test_other_suffix_beside_the_plain_id_is_token_not_found(
    rows, spend, tmp_path, monkeypatch, capsys, suffix, line, swapped, reasons
):
    clean = _clean(tmp_path, {"a.yaml": line.format(suffix)})
    result = _prepare(monkeypatch, capsys, clean, config=None)
    assert [reason for _, reason in _rows_of(result, "a.yaml")] == reasons
    assert len(result["swaps"]) == swapped
    assert f"gpt-4o@{suffix}" in (clean / "a.yaml").read_text()


def test_each_suffix_reason_on_one_line_is_listed_once(
    rows, spend, tmp_path, monkeypatch, capsys
):
    line = (
        '{"gpt-4o": "gpt-4o", model: gpt-4o@20240229, '
        "model: gpt-4o@20250414, model: gpt-4o@001}\n"
    )
    clean = _clean(tmp_path, {"a.yaml": line})
    result = _prepare(monkeypatch, capsys, clean, config=None)
    assert [reason for _, reason in _rows_of(result, "a.yaml")] == [
        "not_used_as_model",
        "alias_unmapped",
        "token_not_found",
    ]
    assert len(result["swaps"]) == 1


def test_dated_key_beside_a_swapped_value_is_listed(
    rows, spend, tmp_path, monkeypatch, capsys
):
    clean = _clean(tmp_path, {"a.json": '{"gpt-4o@20240229": "gpt-4o"}\n'})
    result = _prepare(monkeypatch, capsys, clean, config=None)
    assert len(result["swaps"]) == 1
    assert _rows_of(result, "a.json") == [("gpt-4o", "alias_unmapped")]


def test_suffixed_value_beside_a_swap_does_not_block_the_contract(
    rows, spend, repo, monkeypatch, capsys
):
    (repo / "m.py").write_text('M = ["gpt-4o", "gpt-4o@20240229"]\n')
    result = _prepare(monkeypatch, capsys, repo)
    assert _why(result, "m.py") == ["alias_unmapped"]
    assert result["approval_line"] is not None


@pytest.mark.parametrize(
    "suffix, reason", [("20240229", "alias_unmapped"), ("001", "token_not_found")]
)
def test_suffix_reason_is_the_same_alone_and_beside_the_plain_id(
    rows, spend, tmp_path, monkeypatch, capsys, suffix, reason
):
    clean = _clean(
        tmp_path,
        {
            "alone.yaml": f"model: gpt-4o@{suffix}\n",
            "beside.yaml": f'{{"a": "gpt-4o", model: gpt-4o@{suffix}}}\n',
        },
    )
    result = _prepare(monkeypatch, capsys, clean, config=None)
    assert _why(result, "alone.yaml") == _why(result, "beside.yaml") == [reason]


def test_plain_and_dated_id_on_two_lines_are_listed_as_before(
    rows, spend, tmp_path, monkeypatch, capsys
):
    clean = _clean(tmp_path, {"m.py": 'A = "gpt-4o"\nB = "gpt-4o@20240229"\n'})
    result = _prepare(monkeypatch, capsys, clean, config=None)
    assert [s["line"] for s in result["swaps"]] == [1]
    assert [(s["line"], s["reason"]) for s in result["skipped"]] == [
        (2, "alias_unmapped")
    ]


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        (["--approve-comment", "c.txt", *APPROVER[:2]], "requires --approver and"),
        (["--approve-comment", "c.txt", *APPROVER[2:]], "requires --approver and"),
        (APPROVER[:2], "require --approve-comment"),
        (APPROVER[2:], "require --approve-comment"),
    ],
)
def test_an_approval_needs_its_approver_and_url_together(
    rows, spend, repo, monkeypatch, capsys, flags, message
):
    code, _, err = _run(monkeypatch, capsys, repo, *flags)

    assert code == 2 and message in err
    assert spend["benchmark"] == 0


@pytest.mark.parametrize(
    "filename,source",
    [
        ("app.py", 'model = "gpt-4o" + suffix\n'),
        ("app.py", 'model = prefix + ("gpt-4o")\n'),
        ("app.py", 'model = "gpt-4o".format() + suffix\n'),
        ("app.py", 'model = ("gpt-4o"  # not a literal ID\n         + suffix)\n'),
        ("app.ts", 'const model = "gpt-4o" /* old */ + suffix;\n'),
        ("app.js", 'const model = prefix + "gpt-4o";\n'),
    ],
)
def test_joined_model_is_left_for_review(
    rows, tmp_path, monkeypatch, capsys, filename, source
):
    repo = tmp_path / "src"
    repo.mkdir()
    path = repo / filename
    path.write_text(source)
    result = _prepare(monkeypatch, capsys, repo, config=None)
    assert path.read_text() == source
    assert result["swaps"] == []
    assert [s["reason"] for s in result["skipped"]] == ["token_not_found"]


def test_joined_and_plain_id_on_same_line(rows, repo, monkeypatch, capsys):
    path = repo / "app.py"
    path.write_text('model = "gpt-4o" if flag else "gpt-4o" + suffix\n')
    result = _prepare(monkeypatch, capsys, repo)
    assert path.read_text() == 'model = "gpt-5.6-luna" if flag else "gpt-4o" + suffix\n'
    assert any(
        s["path"] == "app.py" and s["reason"] == "token_not_found"
        for s in result["skipped"]
    )


def _contents(repo):
    return {
        p.relative_to(repo): p.read_bytes()
        for p in repo.rglob("*")
        if p.is_file() and ".git" not in p.parts
    }


def test_read_only_swap_writes_nothing(repo, rows, monkeypatch, capsys):
    last = repo / "z.py"
    last.write_text('model = "gpt-4o"\n')
    _commit_all(repo)
    last.chmod(0o444)
    before = _contents(repo)
    code, _, err = _run(monkeypatch, capsys, repo)
    assert code == 2 and "z.py" in err
    assert _contents(repo) == before
    assert not (repo.parent / "body.md").exists()


@pytest.mark.parametrize("old_candidate", [True, False])
def test_publish_failure_restores_sources_and_candidate(
    repo, rows, monkeypatch, capsys, old_candidate
):
    if old_candidate:
        (repo / retirement_pr.CANDIDATE_NAME).write_text('{"old": true}')
    before = _contents(repo)
    body = repo.parent / "body.md"
    body.write_text("previous body")
    replace = os.replace

    def fail_last(src, dst):
        if Path(dst) == body:
            raise OSError("body unavailable")
        replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_last)
    code, _, err = _run(monkeypatch, capsys, repo)
    assert code == 2 and "body unavailable" in err
    assert _contents(repo) == before
    assert body.read_text() == "previous body"


def test_prepare_keeps_executable_mode(repo, rows, monkeypatch, capsys):
    path = repo / "app.py"
    path.chmod(0o751)
    _prepare(monkeypatch, capsys, repo)
    assert path.stat().st_mode & 0o777 == 0o751


def test_body_collision_with_swap_writes_nothing(repo, rows, monkeypatch, capsys):
    before = _contents(repo)
    code, _, err = _run(monkeypatch, capsys, repo, "--body", str(repo / "app.py"))
    assert code == 2 and "app.py" in err
    assert _contents(repo) == before


def test_changed_during_swap_is_never_overwritten(rows, repo, monkeypatch, capsys):
    path = repo / "app.py"
    original = retirement_pr._swap_text

    def changed(text, suffix, swaps):
        if swaps[0]["path"] == "app.py":
            path.write_text("# external edit\n")
        return original(text, suffix, swaps)

    monkeypatch.setattr(retirement_pr, "_swap_text", changed)
    code, _, err = _run(monkeypatch, capsys, repo)
    assert code == 2 and "app.py" in err
    assert path.read_text() == "# external edit\n"
    assert not (repo / retirement_pr.CANDIDATE_NAME).exists()
