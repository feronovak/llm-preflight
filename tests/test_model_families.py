"""Model families come from the bundled data, and what the scan makes of them."""

import json
import sys
from datetime import date

import pytest

from llm_preflight import cli, mcp, model_data, retirement_pr, retirements
from llm_preflight.scan.audit import audit_source
from llm_preflight.scan.formats import scan_positions
from llm_preflight.scan.positions import MODEL_PREFIX, bundled_ids

TODAY = date(2026, 12, 23)

# One name per family and per other route word, with the provider it means.
FAMILIES = [
    ("kimi-k9", "moonshot"),
    ("minimax-m9", "minimax"),
    ("muse-new-9", "meta"),
    ("mistral-large-9", "mistral"),
    ("command-a-plus-9", "cohere"),
    ("gpt-9", "openai"),
    ("o9-mini", "openai"),
    ("claude-new-9", "anthropic"),
    ("gemini-9", "gemini"),
    ("grok-9", "xai"),
    ("deepseek-v9", "deepseek"),
    ("qwen9-max", "qwen"),
    ("glm-9", "zai"),
    ("jev-9", "typesafe"),
    ("google/gemini-9", "gemini"),
    ("models/gemini-9", "gemini"),
    ("x-ai/grok-9", "xai"),
    ("alibaba/qwen9-max", "qwen"),
    ("z-ai/glm-9", "zai"),
    ("openrouter/openai/gpt-9", "openrouter"),
]


def _audit(tmp_path, name, text):
    (tmp_path / name).write_text(text, encoding="utf-8")
    return audit_source(tmp_path, today=TODAY)


@pytest.mark.parametrize(("model", "provider"), FAMILIES)
def test_same_verdict_from_data(tmp_path, model, provider):
    report = _audit(tmp_path, "c.yaml", f'note: "{model}"\n')

    assert MODEL_PREFIX.match(model)
    assert model_data.provider_for(model) == provider
    assert [item["provider"] for item in report["references"]] == [provider]


def test_every_family_in_the_data_is_covered():
    covered = {provider for _, provider in FAMILIES} - {"openrouter"}

    assert covered == set(model_data.BUNDLED_MODEL_FAMILIES)


@pytest.mark.parametrize(
    "model", ["azure/gpt-9", "vertex_ai/gemini-9", "models/x/y", "zeta-1", "o10"]
)
def test_another_route_or_name_has_no_provider(model):
    assert model_data.provider_for(model) is None


@pytest.mark.parametrize("section", ["model_families", "request_lists"])
def test_user_data_cannot_set_rules(tmp_path, section):
    path = tmp_path / "models.json"
    path.write_text(json.dumps({"schema_version": 1, section: {}}), encoding="utf-8")

    with pytest.raises(ValueError, match=section):
        model_data.load_overlay(path, "models.json")


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("c.yaml", "model: claude-3-haiku-20240307@20240307\n"),
        ("c.yaml", 'note: "claude-3-haiku@20240307"\n'),
        ("c.json", '{"model": "claude-3-haiku@20240307"}\n'),
        ("app.py", 'create(model="claude-3-haiku@20240307")\n'),
        ("c.ts", 'x({model: "claude-3-haiku@20240307"})\n'),
        ("c.yaml", 'note: "claude-opus-4-5@20251101"\n'),  # retiring, not retired
        ("c.yaml", "default_model: claude-3-haiku@20240307\n"),
        ("c.yaml", "note: claude-3-haiku@20240307\n"),
        ("c.yaml", "- claude-3-haiku@20240307\n"),
        ("c.yaml", "x: [claude-3-haiku@20240307]\n"),
        ("c.yaml", "x: {y: claude-3-haiku@20240307}\n"),
        ("c.yaml", "note:\n  claude-3-haiku@20240307\n"),
        ("c.yaml", "name: LLM\nvalue: claude-3-haiku@20240307\n"),
        (".env.example", "MODEL=claude-3-haiku@20240307\n"),
        (".env.example", "X=claude-3-haiku@20240307\n"),
        (".env.example", "X=a,claude-3-haiku@20240307\n"),
        (".env.example", 'X="a,claude-3-haiku@20240307"\n'),
    ],
)
def test_vertex_dated_id_is_inconclusive(tmp_path, monkeypatch, capsys, name, text):
    report = _audit(tmp_path, name, text)
    argv = ["llm-preflight", "--audit-source", str(tmp_path), "--ci"]
    monkeypatch.setattr(sys, "argv", argv)

    with pytest.raises(SystemExit) as stopped:
        cli.main()

    verdict = report["references"][0]["retirement"]
    assert (verdict["status"], verdict["decision"]) == (
        "alias_unmapped",
        "inconclusive",
    )
    assert "Vertex" in verdict["reason"]
    assert "replacement" not in verdict and "next_command" not in verdict
    assert "retirement_date" not in verdict
    assert verdict["alias_candidates"][0][-8:].isdigit()  # the row, not the alias
    assert report["decision"] == "inconclusive"
    assert stopped.value.code == 3
    assert "alias_unmapped" in capsys.readouterr().out


def test_an_undated_use_on_the_same_line_still_fails(tmp_path):
    text = 'a = ["claude-3-haiku@20240307", "claude-3-haiku"]\n'

    assert _audit(tmp_path, "app.py", text)["decision"] == "fail"


def test_vertex_dated_id_of_an_active_model_is_unchanged(tmp_path):
    report = _audit(tmp_path, "c.yaml", 'note: "claude-sonnet-5-6@20260101"\n')

    assert report["references"][0]["retirement"]["status"] == "active"


def _verdicts(report):
    return [
        (item["line"], item["model"], item["retirement"]["status"])
        for item in report["references"]
    ]


@pytest.mark.parametrize(
    "text",
    [
        "note: {}@20240307\n",
        "x: [{}@20240307]\n",
        "x: [a, {}@20250416]\n",
    ],
)
@pytest.mark.parametrize(
    "model",
    [
        "claude-3-haiku",
        "codestral-2405",
        "o3",
        "openai/gpt-4o",
        "vertex_ai/claude-3-haiku",
        "claude-sonnet-5-6",
    ],
)
def test_an_unquoted_dated_id_reads_like_the_quoted_one(tmp_path, text, model):
    bare = _audit(tmp_path, "c.yaml", text.format(model))
    quoted = _audit(
        tmp_path,
        "c.yaml",
        text.replace("{}", '"{}')
        .replace("]", '"]')
        .replace("7\n", '7"\n')
        .format(model),
    )

    read = scan_positions(text.format(model), ".yaml")
    assert [position.value for position in read] == [model]
    assert _verdicts(bare) == _verdicts(quoted)
    assert bare["decision"] == quoted["decision"]


def test_two_current_models_do_not_hide_an_unquoted_dated_one(tmp_path):
    text = (
        "a:\n  model: claude-sonnet-5-6\nb:\n  model: claude-sonnet-5-6\n"
        "default_model: claude-3-haiku@20240307\n"
    )

    assert _audit(tmp_path, "c.yaml", text)["decision"] == "inconclusive"


def test_a_list_reads_an_id_and_its_dated_form(tmp_path):
    read = scan_positions("models: [gpt-4, gpt-4@20240229]\n", ".yaml")

    assert [position.value for position in read] == ["gpt-4", "gpt-4"]


@pytest.mark.parametrize(
    "value", ["gpt-4@001", "gpt-4@202402290", "my-tune-7b@20240307"]
)
def test_other_suffixes_stay_unknown(tmp_path, value):
    report = _audit(tmp_path, "c.yaml", f"default_model: {value}\n")

    assert [item["model"] for item in report["references"]] == [None]


@pytest.mark.parametrize(
    "text",
    [
        "note: claude-3-haiku@20240307 is old\n",
        "note: |\n  claude-3-haiku@20240307\n",
        "note: claude-3-haiku@20240307\n  and more\n",
    ],
)
def test_a_dated_id_in_text_is_not_read(tmp_path, text):
    assert _audit(tmp_path, "c.yaml", text)["references"] == []


def test_a_quoted_dated_env_value_is_counted_once(tmp_path):
    report = _audit(tmp_path, ".env.example", 'X="claude-3-haiku@20240307"\n')

    assert [item["model"] for item in report["references"]] == ["claude-3-haiku"]


def _row(status):
    return {
        "status": status,
        "as_of": "2026-12-20",
        "source_url": "https://example.test/d",
    }


@pytest.mark.parametrize(
    ("statuses", "provider", "decision"),
    [
        ({"openai": "active", "mistral": "retired"}, "mistral", "fail"),
        ({"openai": "retired", "mistral": "active"}, "openai", "fail"),
        ({"openai": "active", "mistral": "deprecated"}, "mistral", "inconclusive"),
        ({"openai": "active", "mistral": "active"}, "openai", "pass"),
        ({"cohere": "active", "mistral": "retired"}, "mistral", "fail"),
    ],
)
def test_two_providers_give_the_stricter_verdict(
    tmp_path, monkeypatch, statuses, provider, decision
):
    bundled_ids()  # built from the shipped tables, before they are replaced
    rows = {(owner, "gpt-4o"): _row(status) for owner, status in statuses.items()}
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", rows)

    report = _audit(tmp_path, "c.yaml", "model: gpt-4o\n")

    assert [item["provider"] for item in report["references"]] == [provider]
    assert report["decision"] == decision


def test_a_second_provider_with_only_a_price_keeps_an_alias_retirement(
    tmp_path, monkeypatch
):
    """The retirement comes from Anthropic's dated row, not a row for this ID."""
    listed = bundled_ids() | {"claude-3-haiku"}
    monkeypatch.setattr("llm_preflight.scan.audit.bundled_ids", lambda: listed)
    monkeypatch.setattr(
        "llm_preflight.scan.audit.PUBLIC_PRICING", {("openai", "claude-3-haiku"): {}}
    )

    report = _audit(tmp_path, "c.yaml", "model: claude-3-haiku\n")

    assert [item["provider"] for item in report["references"]] == ["anthropic"]
    assert report["decision"] == "fail"


def test_a_second_provider_with_only_a_price_keeps_the_retirement(
    tmp_path, monkeypatch
):
    bundled_ids()
    monkeypatch.setattr(
        retirements, "PUBLIC_RETIREMENTS", {("mistral", "gpt-4o"): _row("retired")}
    )

    report = _audit(tmp_path, "c.yaml", "model: gpt-4o\n")

    assert [item["provider"] for item in report["references"]] == ["mistral"]
    assert report["decision"] == "fail"


@pytest.mark.parametrize(
    "text", ['note: "claude-3-haiku@20240307"\n', "note: claude-3-haiku@20240307\n"]
)
def test_mcp_audit_reports_a_vertex_dated_id_as_inconclusive(tmp_path, text):
    (tmp_path / "c.yaml").write_text(text)
    params = {"name": "audit_source", "arguments": {"path": "."}}

    result = mcp._response(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
        tmp_path,
    )["result"]

    assert result["structuredContent"]["decision"] == "inconclusive"


def test_retirement_pr_swaps_the_undated_id_beside_a_dated_one(tmp_path):
    source = 'a = ["claude-3-haiku-20240307@20240307", "claude-3-haiku-20240307"]\n'
    (tmp_path / "a.py").write_text(source, encoding="utf-8")

    swaps, _ = retirement_pr.collect_swaps(tmp_path.resolve(), TODAY, set())
    done, failed = retirement_pr.apply_swaps(tmp_path.resolve(), swaps)

    assert [len(done), failed] == [1, []]
    after = (tmp_path / "a.py").read_text(encoding="utf-8")
    assert '"claude-3-haiku-20240307@20240307"' in after
    assert '"claude-3-haiku-20240307"]' not in after
