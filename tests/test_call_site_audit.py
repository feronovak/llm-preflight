import json
import subprocess
import sys
from datetime import date

import pytest

from llm_preflight.call_site_audit import RULES, audit_call_sites
from llm_preflight.source_audit import audit_source

TODAY = date(2026, 12, 18)
SONNET = "claude-sonnet-5-5"
OPUS = "claude-opus-5-5"
HAIKU = "claude-haiku-5-5"


def _call(extra="", model="claude-haiku-4-5", max_tokens=4000):
    return (
        "import anthropic\n"
        f"r = client.messages.create(model='{model}', max_tokens={max_tokens}, {extra})\n"
    )


def _rules(source):
    return {
        finding["rule"]
        for site in audit_call_sites(source, "app.py")
        for finding in site["findings"]
    }


def _applies(source, rule):
    for site in audit_call_sites(source, "app.py"):
        for finding in site["findings"]:
            if finding["rule"] == rule:
                return set(finding["applies_to"])
    return set()


def test_a_call_site_reports_its_location_model_and_no_findings_when_clean():
    (site,) = audit_call_sites(_call(), "app.py")

    assert (site["path"], site["line"], site["model"]) == (
        "app.py",
        2,
        "claude-haiku-4-5",
    )
    assert site["findings"] == []
    assert site["not_checked"] == []


@pytest.mark.parametrize("name", ["temperature", "top_p", "top_k"])
def test_sampling_parameters_are_rejected_by_every_5_5_model(name):
    assert _applies(_call(f"{name}=0"), "sampling_parameters") == {SONNET, OPUS, HAIKU}


def test_thinking_budget_is_rejected_by_every_5_5_model():
    source = _call("thinking={'type': 'enabled', 'budget_tokens': 2000}")

    assert _applies(source, "thinking_budget") == {SONNET, OPUS, HAIKU}


def test_disabled_thinking_is_rejected_by_sonnet_and_opus_only():
    assert _applies(_call("thinking={'type': 'disabled'}"), "thinking_disabled") == {
        SONNET,
        OPUS,
    }


@pytest.mark.parametrize("choice", ["{'type': 'any'}", "{'type': 'tool', 'name': 't'}"])
def test_forced_tool_choice_is_rejected_by_sonnet_and_opus_but_not_haiku(choice):
    assert _applies(_call(f"tool_choice={choice}"), "forced_tool_choice") == {
        SONNET,
        OPUS,
    }


def test_auto_tool_choice_is_fine():
    assert "forced_tool_choice" not in _rules(_call("tool_choice={'type': 'auto'}"))


def test_assistant_prefill_is_rejected_by_every_5_5_model():
    source = _call(
        "messages=[{'role': 'user', 'content': 'a'}, {'role': 'assistant', 'content': '{'}]"
    )

    assert _applies(source, "assistant_prefill") == {SONNET, OPUS, HAIKU}


def test_a_conversation_ending_with_a_user_turn_is_not_prefill():
    source = _call(
        "messages=[{'role': 'assistant', 'content': 'a'}, {'role': 'user', 'content': 'b'}]"
    )

    assert "assistant_prefill" not in _rules(source)


def test_reading_the_first_content_block_is_flagged_when_it_comes_from_the_call():
    source = _call() + "text = r.content[0].text\n"
    inline = "import anthropic\nt = client.messages.create(model='m', max_tokens=9).content[0].text\n"

    assert "first_block_read" in _rules(source)
    assert "first_block_read" in _rules(inline)


def test_selecting_text_blocks_by_type_is_not_flagged():
    source = _call() + "text = ''.join(b.text for b in r.content if b.type == 'text')\n"

    assert "first_block_read" not in _rules(source)


def test_a_small_max_tokens_is_flagged_but_a_larger_one_is_not():
    assert "small_max_tokens" in _rules(_call(max_tokens=16))
    assert "small_max_tokens" not in _rules(_call(max_tokens=1024))


def test_every_rule_names_its_sources_and_review_date():
    for rule in RULES.values():
        assert rule["as_of"] == "2026-12-18"
        assert set(rule["sources"]) >= set(rule["applies_to"])
        assert all(
            url.startswith("https://platform.claude.com/docs/")
            for url in rule["sources"].values()
        )


def test_values_that_cannot_be_read_are_listed_as_not_checked():
    (site,) = audit_call_sites(
        _call("**options, thinking=cfg, tool_choice=choice"), "app.py"
    )

    assert site["not_checked"] == ["**kwargs", "thinking", "tool_choice"]


def test_other_sdks_with_a_messages_create_are_ignored():
    assert (
        audit_call_sites("twilio.messages.create(body='hi', to='x')\n", "app.py") == []
    )


def test_source_that_does_not_parse_yields_no_call_sites():
    assert audit_call_sites("def broken(:\n", "app.py") == []


def test_audit_source_omits_call_sites_unless_asked(tmp_path):
    (tmp_path / "app.py").write_text(_call("temperature=0"))

    assert "call_sites" not in audit_source(tmp_path, today=TODAY)
    report = audit_source(tmp_path, today=TODAY, call_sites=True)
    assert [site["findings"][0]["rule"] for site in report["call_sites"]] == [
        "sampling_parameters"
    ]


def test_call_sites_do_not_change_the_decision_or_the_references(tmp_path):
    (tmp_path / "app.py").write_text(_call("temperature=0"))
    plain = audit_source(tmp_path, today=TODAY)
    with_sites = audit_source(tmp_path, today=TODAY, call_sites=True)

    assert {k: v for k, v in with_sites.items() if k != "call_sites"} == plain


def test_python_files_only_and_paths_are_relative(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text(_call("top_k=1"))
    (tmp_path / "b.ts").write_text(
        "client.messages.create({ model: 'm', temperature: 0 })\n"
    )

    report = audit_source(tmp_path, today=TODAY, call_sites=True)

    assert [site["path"] for site in report["call_sites"]] == ["pkg/a.py"]


def _cli(*args):
    return subprocess.run(
        [sys.executable, "-m", "llm_preflight", *args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_cli_prints_call_site_findings_and_keeps_the_exit_code(tmp_path):
    (tmp_path / "app.py").write_text(_call("temperature=0") + "x = r.content[0].text\n")

    plain = _cli("--audit-source", str(tmp_path), "--no-env-file")
    result = _cli(
        "--audit-source", str(tmp_path), "--call-sites", "--no-env-file", "--ci"
    )

    assert plain.returncode == result.returncode == 0
    assert "Call sites:" in result.stdout
    assert "app.py:2" in result.stdout
    assert "sampling_parameters" in result.stdout
    assert "Call sites:" not in plain.stdout


def test_cli_json_includes_call_sites(tmp_path):
    (tmp_path / "app.py").write_text(_call("temperature=0"))

    result = _cli(
        "--audit-source", str(tmp_path), "--call-sites", "--json", "--no-env-file"
    )

    assert (
        json.loads(result.stdout)["call_sites"][0]["findings"][0]["rule"]
        == "sampling_parameters"
    )


def test_call_sites_requires_audit_source():
    result = _cli("--call-sites")

    assert result.returncode == 2
    assert "--call-sites requires --audit-source" in result.stderr
