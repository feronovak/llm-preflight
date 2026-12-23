"""The advisory call-site check: calls that still break after a model swap."""

import json
import os
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from llm_preflight import model_data, model_positions
from llm_preflight.source_audit import audit_source

ROOT = Path(__file__).resolve().parent.parent
TODAY = date(2026, 12, 23)
# Accepts everything but a default-breaking thinking type: rejects no rule here.
OLD = "claude-haiku-4-5-20251001"
NEW = "claude-sonnet-5-6"
USER = "[{'role': 'user', 'content': 'hi'}]"


def _source(extra="", model=NEW, after="", messages=USER):
    return (
        "import anthropic\n"
        "client = anthropic.Anthropic()\n"
        f"r = client.messages.create(model={model!r}, max_tokens=4000, "
        f"messages={messages}, {extra})\n{after}"
    )


def _audit(tmp_path, source, name="app.py"):
    (tmp_path / name).write_text(source)
    return audit_source(tmp_path, today=TODAY)


def _site(tmp_path, source):
    (site,) = _audit(tmp_path, source)["call_sites"]
    return site


def _effects(site):
    return {finding["rule"]: finding["effect"] for finding in site["findings"]}


# One positive and one negative per rule.


@pytest.mark.parametrize("argument", ["temperature=0", "top_p=0.5", "top_k=5"])
def test_sampling_parameters_breaks_on_a_model_that_rejects_it(tmp_path, argument):
    site = _site(tmp_path, _source(argument))

    assert _effects(site) == {"sampling_parameters": "breaks"}
    assert site["result"] == "still_breaks"


@pytest.mark.parametrize("argument", ["temperature=0", "top_p=0.5", "top_k=5"])
def test_sampling_parameters_is_silent_on_a_model_that_accepts_it(tmp_path, argument):
    site = _site(tmp_path, _source(argument, model=OLD))

    # Accepted today, but API version 2026-10-21 removed the parameters.
    assert _effects(site) == {"sampling_parameters": "may_break"}
    assert site["result"] == "needs_review"


@pytest.mark.parametrize("argument", ["temperature=1", "temperature=1.0", "top_p=0.99"])
def test_default_sampling_value_is_may_break(tmp_path, argument):
    assert _effects(_site(tmp_path, _source(argument))) == {
        "sampling_parameters": "may_break"
    }


def test_temperature_with_top_p_breaks_on_a_model_that_rejects_it(tmp_path):
    site = _site(tmp_path, _source("temperature=1, top_p=0.99", model=OLD))

    assert _effects(site)["temperature_with_top_p"] == "breaks"


def test_temperature_with_top_p_is_silent_on_a_model_that_accepts_it(tmp_path):
    site = _site(tmp_path, _source("temperature=1, top_k=3", model=OLD))

    assert "temperature_with_top_p" not in _effects(site)


def test_thinking_type_breaks_on_a_model_that_rejects_it(tmp_path):
    site = _site(
        tmp_path, _source("thinking={'type': 'enabled', 'budget_tokens': 2000}")
    )

    assert _effects(site)["thinking_type"] == "breaks"


def test_thinking_type_is_silent_on_a_model_that_accepts_it(tmp_path):
    source = _source("thinking={'type': 'enabled', 'budget_tokens': 2000}", model=OLD)

    assert _effects(_site(tmp_path, source)) == {}


@pytest.mark.parametrize(
    ("model", "rejected"),
    [("claude-sonnet-5-5", False), ("claude-opus-5-5", True), (NEW, True)],
)
def test_between_tools_is_accepted_only_by_sonnet_5_5(tmp_path, model, rejected):
    site = _site(tmp_path, _source("thinking={'type': 'between_tools'}", model=model))

    assert ("thinking_type" in _effects(site)) is rejected


@pytest.mark.parametrize("choice", ["{'type': 'any'}", "{'type': 'tool', 'name': 't'}"])
def test_forced_tool_choice_breaks_on_a_model_that_rejects_it(tmp_path, choice):
    site = _site(tmp_path, _source(f"tool_choice={choice}"))

    assert _effects(site) == {"forced_tool_choice": "breaks"}


def test_forced_tool_choice_is_silent_on_a_model_that_accepts_it(tmp_path):
    source = _source("tool_choice={'type': 'any'}", model="claude-haiku-5-5")

    assert _effects(_site(tmp_path, source)) == {}


PREFILL = "[{'role': 'user', 'content': 'a'}, {'role': 'assistant', 'content': '{'}]"


def test_assistant_prefill_breaks_on_a_model_that_rejects_it(tmp_path):
    site = _site(tmp_path, _source(messages=PREFILL))

    assert _effects(site) == {"assistant_prefill": "breaks"}


def test_assistant_prefill_is_silent_on_a_model_that_accepts_it(tmp_path):
    assert _effects(_site(tmp_path, _source(messages=PREFILL, model=OLD))) == {}


@pytest.mark.parametrize(
    "messages",
    [
        "[]",
        "[{'role': 'assistant', 'content': 'a'}, {'role': 'user', 'content': 'b'}]",
        "[*history, {'role': 'user', 'content': 'b'}]",
    ],
)
def test_only_the_last_message_decides_prefill(tmp_path, messages):
    site = _site(tmp_path, _source(messages=messages))

    assert site["result"] == "ok"


def test_an_unread_last_message_is_not_checked(tmp_path):
    site = _site(tmp_path, _source(messages="[{'role': 'user'}, *history]"))

    assert site["not_checked"] == ["messages"]


@pytest.mark.parametrize(
    "after",
    [
        "print(r.content[0].text)\n",
        "block = r.content[0]\n",
        "copy = r\nprint(copy.content[0].text)\n",
    ],
)
def test_first_block_read_breaks_on_a_model_that_rejects_it(tmp_path, after):
    assert _effects(_site(tmp_path, _source(after=after))) == {
        "first_block_read": "may_break"
    }


@pytest.mark.parametrize(
    ("extra", "model", "after"),
    [
        ("", OLD, "print(r.content[0].text)\n"),
        ("", NEW, "print([b.text for b in r.content if b.type == 'text'])\n"),
        ("", NEW, "print(r.content[0].type)\n"),
        (
            "thinking={'type': 'between_tools'}",
            "claude-sonnet-5-5",
            "print(r.content[0].text)\n",
        ),
    ],
)
def test_first_block_read_is_silent_on_a_model_that_accepts_it(
    tmp_path, extra, model, after
):
    assert _effects(_site(tmp_path, _source(extra, model=model, after=after))) == {}


def test_thinking_switched_on_makes_the_first_block_a_thinking_block(tmp_path):
    source = _source(
        "thinking={'type': 'adaptive'}",
        model="claude-opus-4-6",
        after="print(r.content[0].text)\n",
    )

    assert "first_block_read" in _effects(_site(tmp_path, source))


@pytest.mark.parametrize(
    "body",
    [
        "    return client.messages.create(model=M, max_tokens=9, messages=[])\n",
        (
            "    r = client.messages.create(model=M, max_tokens=9, messages=[])\n"
            "    return r\n"
        ),
        (
            "    r = client.messages.create(model=M, max_tokens=9, messages=[])\n"
            "    handle(r.content)\n"
        ),
        "    self.last = client.messages.create(model=M, max_tokens=9, messages=[])\n",
    ],
)
def test_a_response_that_leaves_the_function_is_not_checked(tmp_path, body):
    source = f"import anthropic\ndef ask(self):\n    M = {NEW!r}\n{body}"

    assert _site(tmp_path, source)["not_checked"] == ["response"]


def test_a_response_that_leaves_is_fine_when_the_model_does_not_think(tmp_path):
    source = (
        "import anthropic\ndef ask():\n"
        f"    return client.messages.create(model={OLD!r}, max_tokens=9, messages=[])\n"
    )

    assert _site(tmp_path, source)["not_checked"] == []


AWAITED = """async def f():
    r = await client.messages.create(model=MODEL, max_tokens=9, messages=[])
    print(r.content[0].text)
"""
STREAMED = """with client.messages.stream(model=MODEL, max_tokens=9, messages=[]) as s:
    final = s.get_final_message()
    print(final.content[0].text)
"""
PARSED = """r = client.beta.messages.parse(model=MODEL, max_tokens=9, messages=[])
print(r.content[0].text)
"""


@pytest.mark.parametrize("call", [AWAITED, STREAMED, PARSED])
def test_await_stream_and_parse_calls_are_read(tmp_path, call):
    source = f"import anthropic\n{call.replace('MODEL', repr(NEW))}"

    assert "first_block_read" in _effects(_site(tmp_path, source))


# Which model a call is judged against.


def test_call_on_a_retired_model_is_judged_against_its_replacement(tmp_path):
    site = _site(tmp_path, _source("temperature=0", model="claude-sonnet-4-5-20250929"))

    assert (site["model"], site["target_model"]) == (
        "claude-sonnet-4-5-20250929",
        NEW,
    )
    assert _effects(site) == {"sampling_parameters": "breaks"}


def test_a_clean_call_on_a_retired_model_needs_only_the_new_id(tmp_path):
    site = _site(tmp_path, _source(model="claude-sonnet-4-5-20250929"))

    assert site["result"] == "swap_only"


def test_call_already_on_the_new_model_is_judged_against_itself(tmp_path):
    site = _site(tmp_path, _source("temperature=0"))

    assert site["target_model"] == NEW


def test_an_alias_reads_the_row_of_its_dated_model(tmp_path):
    site = _site(tmp_path, _source(model="claude-haiku-4-5"))

    assert (site["target_model"], site["result"]) == ("claude-haiku-4-5", "ok")


def test_unreadable_model_is_needs_review_never_swap_only(tmp_path):
    source = (
        "import anthropic\n"
        "OLD = 'claude-sonnet-4-5-20250929'\n"
        "def ask(settings):\n"
        "    client.messages.create(model=settings.MODEL, max_tokens=9, "
        "temperature=0, messages=[])\n"
        "def clean(settings):\n"
        "    client.messages.create(model=settings.MODEL, max_tokens=9, messages=[])\n"
    )
    dirty, clean = _audit(tmp_path, source)["call_sites"]

    assert _effects(dirty) == {"sampling_parameters": "may_break"}
    for site in (dirty, clean):
        assert site["result"] == "needs_review"
        assert site["model"] is None
        assert "model" in site["not_checked"]
        assert NEW in site["target_reason"]


def test_unreadable_model_without_a_named_replacement_is_not_checked(tmp_path):
    source = "import anthropic\nclient.messages.create(model=m, temperature=0)\n"
    site = _site(tmp_path, source)

    assert site["findings"] == []
    assert site["result"] == "needs_review"


def test_model_without_a_behaviour_row_is_not_checked(tmp_path):
    site = _site(tmp_path, _source("temperature=0", model="claude-unheard-of-9"))

    assert (site["findings"], site["result"]) == ([], "needs_review")
    assert "no behaviour row" in site["target_reason"]


# Reading a call.


def test_runtime_values_and_kwargs_are_not_checked(tmp_path):
    site = _site(
        tmp_path,
        _source("temperature=t, thinking=cfg, tool_choice=choice, **options"),
    )

    assert site["findings"] == []
    assert site["not_checked"] == [
        "**kwargs",
        "temperature",
        "thinking",
        "tool_choice",
    ]
    assert site["result"] == "needs_review"


def test_nested_runtime_value_is_not_checked(tmp_path):
    site = _site(tmp_path, _source("thinking={'type': mode}"))

    assert site["not_checked"] == ["thinking"]


def _in_function(body):
    return f"import anthropic\ndef ask():\n{body}"


@pytest.mark.parametrize(
    "bind",
    [
        f"    kw = {{'model': {NEW!r}, 'temperature': 0}}\n",
        f"    kw = dict(model={NEW!r}, temperature=0)\n",
    ],
)
def test_kwargs_bound_once_to_a_literal_are_read(tmp_path, bind):
    source = _in_function(f"{bind}    client.messages.create(**kw)\n")
    site = _site(tmp_path, source)

    assert _effects(site) == {"sampling_parameters": "breaks"}
    assert site["not_checked"] == []


@pytest.mark.parametrize(
    "change",
    [
        "    kw['temperature'] = 1\n",
        "    kw.pop('temperature')\n",
        "    del kw['temperature']\n",
        "    kw |= other\n",
        "    clean(kw)\n",
    ],
)
def test_kwargs_changed_after_binding_never_breaks(tmp_path, change):
    source = _in_function(
        f"    kw = {{'model': {NEW!r}, 'temperature': 0}}\n{change}"
        "    client.messages.create(**kw)\n"
    )
    site = _site(tmp_path, source)

    assert "breaks" not in _effects(site).values()
    assert "**kwargs" in site["not_checked"]


def test_a_changed_message_list_never_breaks(tmp_path):
    source = _in_function(
        f"    history = {PREFILL}\n    history.append(more)\n"
        f"    client.messages.create(model={NEW!r}, messages=history)\n"
    )
    site = _site(tmp_path, source)

    assert _effects(site) == {"assistant_prefill": "may_break"}
    assert site["not_checked"] == ["messages"]


def test_a_name_bound_twice_is_not_read(tmp_path):
    source = _in_function(
        "    t = 0\n    t = 1\n"
        f"    client.messages.create(model={NEW!r}, temperature=t)\n"
    )

    assert _site(tmp_path, source)["not_checked"] == ["temperature"]


def test_a_parameter_is_not_read(tmp_path):
    source = (
        "import anthropic\ndef ask(t):\n"
        f"    client.messages.create(model={NEW!r}, temperature=t)\n"
        "    t = 0\n"
    )

    assert _site(tmp_path, source)["not_checked"] == ["temperature"]


def test_twilio_messages_create_is_ignored(tmp_path):
    source = (
        "from twilio.rest import Client\nclient.messages.create(body='x', to='1')\n"
    )

    assert _audit(tmp_path, source)["call_sites"] == []


def test_a_call_without_a_model_is_ignored(tmp_path):
    source = "import anthropic\nsms.messages.create(body='x', to='1')\n"

    assert _audit(tmp_path, source)["call_sites"] == []


def test_a_claude_model_counts_without_the_import(tmp_path):
    source = f"from app import client\nclient.messages.create(model={NEW!r})\n"

    assert _site(tmp_path, source)["result"] == "ok"


@pytest.mark.parametrize("source", ["def create(:\n", "create = " + "[" * 100000])
def test_python_that_does_not_parse_is_counted(tmp_path, source):
    report = _audit(tmp_path, source)

    assert report["call_summary"]["files_not_parsed"] == 1
    assert report["call_sites"] == []


def test_syntax_warnings_of_scanned_code_are_not_printed(tmp_path, recwarn):
    _audit(tmp_path, _source(after="x = '\\d'\n"))

    assert not [w for w in recwarn if issubclass(w.category, SyntaxWarning)]


# Rows are data.


def _overlay(tmp_path, **sections):
    path = tmp_path / "models.json"
    path.write_text(json.dumps({"schema_version": 1, **sections}))
    return model_data.load_overlay(path, "models.json")


ROW = {
    "as_of": "2026-12-23",
    "sampling_parameters": {
        "accepts": {"temperature": [], "top_p": [], "top_k": []},
        "source_url": "https://example.com/params",
    },
}


def test_new_model_needs_only_a_data_row(tmp_path):
    overlay = _overlay(tmp_path, behaviours={"anthropic": {"claude-next-9": ROW}})
    with model_data.applied(overlay):
        site = _site(tmp_path, _source("temperature=1", model="claude-next-9"))

    finding = site["findings"][0]
    assert (finding["effect"], finding["data_source"], finding["source_url"]) == (
        "breaks",
        "overlay",
        "https://example.com/params",
    )
    # A rule the row does not name is not checked, never accepted.
    assert "forced_tool_choice" in site["not_checked"]


def test_overlay_adds_a_model_row(tmp_path):
    overlay = _overlay(tmp_path, behaviours={"anthropic": {NEW: ROW}})
    with model_data.applied(overlay):
        site = _site(tmp_path, _source("temperature=1"))

    # The whole bundled row is replaced.
    assert _effects(site) == {"sampling_parameters": "breaks"}
    assert "thinking_type" in site["not_checked"]


def test_second_sdk_needs_only_a_shape_and_rows(tmp_path, monkeypatch):
    shape = {
        "module": "acme",
        "callable": "chat.send",
        "model_arg": "model",
        "provider": "openai",
        "api": "chat",
    }
    monkeypatch.setattr(
        model_positions, "SDK_SHAPES", (*model_positions.SDK_SHAPES, shape)
    )
    overlay = _overlay(
        tmp_path,
        call_rules={
            "openai": {
                "chat": {
                    "no_seed": {
                        "match": "argument_values",
                        "arguments": ["options.seed"],
                        "message": "seed is rejected.",
                        "fix": "Remove seed.",
                    }
                }
            }
        },
        behaviours={
            "openai": {
                "acme-2": {
                    "as_of": "2026-12-23",
                    "no_seed": {
                        "accepts": {"options.seed": []},
                        "source_url": "https://example.com/seed",
                    },
                }
            }
        },
    )
    with model_data.applied(overlay):
        site = _site(
            tmp_path,
            "import acme\nacme.chat.send(model='acme-2', options={'seed': 4})\n",
        )

    assert (site["provider"], _effects(site)) == ("openai", {"no_seed": "breaks"})


# Output.


def test_call_summary_counts_add_up(tmp_path):
    source = (
        "import anthropic\n"
        f"client.messages.create(model={NEW!r}, temperature=0)\n"
        f"client.messages.create(model={NEW!r}, temperature=1)\n"
        "client.messages.create(model='claude-sonnet-4-5-20250929')\n"
        f"client.messages.create(model={NEW!r})\n"
    )
    report = _audit(tmp_path, source)

    assert report["call_summary"] == {
        "found": 4,
        "still_breaks": 1,
        "needs_review": 1,
        "swap_only": 1,
        "ok": 1,
        "files_not_parsed": 0,
    }


def test_call_findings_keep_the_decision(tmp_path):
    assert _audit(tmp_path, _source("temperature=0"))["decision"] == "pass"


def test_finding_never_prints_the_argument_value(tmp_path):
    source = _source(
        "thinking={'type': 'zq-secret-type'}, top_k=987123, tool_choice={'type': 'any'}"
    )
    report = _audit(tmp_path, source)

    printed = json.dumps(report["call_sites"])
    assert "zq-secret-type" not in printed and "987123" not in printed
    assert len(report["call_sites"][0]["findings"]) == 3


def test_every_behaviour_has_an_https_source_and_date():
    bundle = json.loads(model_data.bundled_text())
    rows = bundle["behaviours"]["anthropic"]

    assert len(rows) == 19
    for row in rows.values():
        date.fromisoformat(row["as_of"])
        rules = [value for key, value in row.items() if key != "as_of"]
        assert len(rules) == len(bundle["call_rules"]["anthropic"]["messages"])
        assert all(rule["source_url"].startswith("https://") for rule in rules)


def test_every_named_claude_replacement_has_a_behaviour_row():
    bundle = json.loads(model_data.bundled_text())
    named = {
        row["replacement"]
        for row in bundle["retirements"]["anthropic"].values()
        if "replacement" in row
    }

    assert named <= set(bundle["behaviours"]["anthropic"])


# Command line.


def _cli(tmp_path, *args):
    return subprocess.run(
        [sys.executable, "-m", "llm_preflight", "--no-env-file", *args],
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
    )


def _project(tmp_path, source):
    project = tmp_path / "project"
    project.mkdir()
    (project / "app.py").write_text(source)
    return str(project)


def test_call_findings_keep_the_exit_code(tmp_path):
    project = _project(tmp_path, _source("temperature=0"))

    result = _cli(tmp_path, "--audit-source", project, "--ci")

    assert result.returncode == 0
    assert "Calls: 1 found; 1 still breaks, 0 need review" in result.stdout
    assert "app.py:3" in result.stdout
    assert "sampling_parameters" in result.stdout


def test_fail_on_call_sites_exits_1_only_on_breaks(tmp_path):
    breaking = _project(tmp_path, _source("temperature=0"))
    flags = ("--ci", "--fail-on-call-sites")

    failed = _cli(tmp_path, "--audit-source", breaking, *flags)
    (tmp_path / "project" / "app.py").write_text(_source("temperature=1, **kw"))
    passed = _cli(tmp_path, "--audit-source", breaking, *flags)

    assert (failed.returncode, passed.returncode) == (1, 0)
    assert "Exit 1 (--fail-on-call-sites): 1 call still breaks" in failed.stdout
    assert "1 call needs review" in passed.stdout


@pytest.mark.parametrize(
    "arguments",
    [
        ("--fail-on-call-sites",),
        ("--audit-source", ".", "--fail-on-call-sites"),
        ("--ci", "--fail-on-call-sites"),
    ],
)
def test_fail_on_call_sites_requires_ci_and_audit_source(tmp_path, arguments):
    result = _cli(tmp_path, *arguments)

    assert result.returncode == 2
    assert "--fail-on-call-sites requires" in result.stderr


def test_json_lists_the_call_sites(tmp_path):
    project = _project(tmp_path, _source("temperature=0"))

    result = _cli(tmp_path, "--audit-source", project, "--json")

    report = json.loads(result.stdout)
    assert report["call_sites"][0]["findings"][0]["field"] == "temperature"


def test_text_caps_breaking_calls_until_all(tmp_path):
    calls = f"client.messages.create(model={NEW!r}, temperature=0)\n" * 30
    project = _project(tmp_path, f"import anthropic\n{calls}")

    capped = _cli(tmp_path, "--audit-source", project)
    everything = _cli(tmp_path, "--audit-source", project, "--all")

    assert "app.py:31" not in capped.stdout and "use --all" in capped.stdout
    assert "app.py:31" in everything.stdout


CLASS_ATTRIBUTE = """class Settings:
    t = 0

client.messages.create(model='claude-sonnet-5-6', temperature=t)
"""
THROUGH_GLOBAL = """t = 0
def reset():
    global t
    t = 1

client.messages.create(model='claude-sonnet-5-6', temperature=t)
"""


@pytest.mark.parametrize(
    "source",
    [CLASS_ATTRIBUTE, THROUGH_GLOBAL],
    ids=["class attribute", "rebound through global"],
)
def test_a_value_from_another_scope_never_breaks(tmp_path, source):
    site = _site(tmp_path, f"import anthropic\nfrom app import t\n{source}")

    assert "breaks" not in _effects(site).values()
    assert "temperature" in site["not_checked"]


READ_IN_CLOSURE = """def show():
    print(r.content[0].text)

r = client.messages.create(model='claude-sonnet-5-6', messages=[])
"""
STORED_GLOBALLY = """def ask():
    global r
    r = client.messages.create(model='claude-sonnet-5-6', messages=[])
"""


@pytest.mark.parametrize(
    "source",
    [READ_IN_CLOSURE, STORED_GLOBALLY],
    ids=["read in a nested function", "stored in a global"],
)
def test_a_response_used_in_another_scope_is_never_ok(tmp_path, source):
    site = _site(tmp_path, f"import anthropic\n{source}")

    assert site["result"] == "needs_review"
