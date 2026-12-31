"""Call-site verdicts: old data, request limits, assumed calls and printed names."""

import importlib.util
import json
import os
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

from llm_preflight import call_sites, cli, clock, mcp, model_data, retirements
from llm_preflight.scan.audit import audit_source

ROOT = Path(__file__).resolve().parent.parent
BUNDLE = json.loads(model_data.bundled_text())["behaviours"]["anthropic"]
HAIKU = "claude-haiku-4-5-20251001"
OPUS = "claude-opus-4-5-20251101"
NEW = "claude-sonnet-5-6"
# The day the newest of the rows used here was reviewed.
REVIEWED = date.fromisoformat(BUNDLE[NEW]["as_of"])
USER = "[{'role': 'user', 'content': 'hi'}]"
PREFILL = "[{'role': 'user', 'content': 'a'}, {'role': 'assistant', 'content': '{'}]"
FORMAT = "output_config={'format': {'type': 'json_schema', 'schema': {}}}"


def _source(extra="", model=NEW, messages=USER):
    return (
        "import anthropic\n"
        "client = anthropic.Anthropic()\n"
        f"r = client.messages.create(model={model!r}, max_tokens=4000, "
        f"messages={messages}, {extra})\n"
    )


def _write(root, files):
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    return root


def _sites(root, files, today=REVIEWED):
    return audit_source(_write(root, files), today=today)["call_sites"]


def _site(root, source, today=REVIEWED):
    (site,) = _sites(root, {"app.py": source}, today)
    return site


def _findings(site):
    return {(item["field"], item["effect"]) for item in site["findings"]}


# The CLI on the day the rows were reviewed: `--ci` blocks them once they are old.
_AT_REVIEW = (
    "import datetime, runpy\n"
    "from llm_preflight import clock\n"
    f"clock.today_utc = lambda: datetime.date.fromisoformat('{REVIEWED}')\n"
    "runpy.run_module('llm_preflight', run_name='__main__')"
)


def _cli(root, *args):
    return subprocess.run(
        [sys.executable, "-c", _AT_REVIEW, "--no-env-file", *args],
        capture_output=True,
        text=True,
        check=False,
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
    )


def _gate(root, source):
    project = _write(root / "project", {"app.py": source})
    return _cli(
        root, "--audit-source", str(project), "--ci", "--fail-on-call-sites"
    ).returncode


def _overlay(root, **sections):
    path = root / "overlay.json"
    path.write_text(json.dumps({"schema_version": 1, **sections}))
    return model_data.load_overlay(path, "overlay.json")


# A behaviour row older than 30 days never clears a call (PREFL-1188).


@pytest.mark.parametrize("layer", ["bundled", "overlay"])
@pytest.mark.parametrize(("age", "old"), [(30, False), (31, True)])
@pytest.mark.parametrize(
    ("model", "result"), [(NEW, "ok"), ("claude-opus-4-1-20250805", "swap_only")]
)
@pytest.mark.usefixtures("snapshot_review_day")
def test_old_behaviour_row_is_never_ok(tmp_path, layer, age, old, model, result):
    target = audit_source(
        _write(tmp_path / "probe", {"app.py": _source(model=model)}), today=REVIEWED
    )["call_sites"][0]["target_model"]
    reviewed = date.fromisoformat(BUNDLE[target]["as_of"])
    overlay = None
    if layer == "overlay":
        reviewed -= timedelta(days=10)
        row = {**BUNDLE[target], "as_of": reviewed.isoformat()}
        overlay = _overlay(tmp_path, behaviours={"anthropic": {target: row}})

    with model_data.applied(overlay):
        site = _site(
            tmp_path / "app", _source(model=model), reviewed + timedelta(days=age)
        )

    if old:
        assert (site["result"], site["not_checked"]) == (
            "needs_review",
            ["behaviour data"],
        )
        assert reviewed.isoformat() in site["target_reason"]
    else:
        assert (site["result"], site["not_checked"]) == (result, [])
        assert reviewed.isoformat() not in site["target_reason"]


def test_old_row_keeps_still_breaks(tmp_path):
    site = _site(tmp_path, _source("temperature=0"), REVIEWED + timedelta(days=400))

    assert site["result"] == "still_breaks"
    assert site["not_checked"] == ["behaviour data"]


def test_text_states_why_a_call_judged_on_an_old_row_is_not_cleared(tmp_path):
    old = {**BUNDLE[NEW], "as_of": "2026-01-01"}
    _overlay(tmp_path, behaviours={"anthropic": {NEW: old}})
    project = _write(tmp_path / "project", {"app.py": _source() + _source()})
    flags = [
        "--audit-source",
        str(project),
        "--all",
        "--ci",
        "--require-fresh-data",
        "--fail-on-call-sites",
    ]

    bundled = _cli(tmp_path, *flags)
    result = _cli(tmp_path, *flags, "--models-data", "overlay.json")

    lines = result.stdout.splitlines()
    notes = [line for line in lines if line.startswith("Old behaviour data: ")]
    assert len(notes) == 1 and notes[0].startswith("Old behaviour data: 2 calls ")
    assert "Judged against claude-sonnet-5-6 (the call's own model); " in result.stdout
    assert "behaviour data reviewed 2026-01-01" in result.stdout
    # No exit code follows from the age of a behaviour row.
    assert result.returncode == bundled.returncode, result.stdout


def test_text_has_no_old_data_line_for_fresh_rows():
    assert call_sites.old_data_line([{"not_checked": ["model"]}]) is None


def test_release_freshness_fails_on_an_old_behaviour_row(capsys):
    spec = importlib.util.spec_from_file_location(
        "release_freshness", ROOT / "scripts/release_freshness.py"
    )
    assert spec is not None and spec.loader is not None
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    oldest = min(date.fromisoformat(row["as_of"]) for row in BUNDLE.values())

    script.main(["--today", (oldest + timedelta(days=30)).isoformat()])
    fresh = capsys.readouterr().out
    assert script.main(["--today", (oldest + timedelta(days=31)).isoformat()]) == 1
    old = capsys.readouterr().out

    assert "ok behaviour data" in fresh and "FAIL behaviour data" not in fresh
    assert "FAIL behaviour data" in old
    assert f"  anthropic/{HAIKU}: reviewed {BUNDLE[HAIKU]['as_of']}" in old


# Requests the provider rejects on the older models (PREFL-1196).

LIMITED = [HAIKU, OPUS, "claude-opus-4-6", "claude-sonnet-4-6"]


@pytest.fixture
def unreplaced(monkeypatch):
    """Judge each model's own row, also one whose model is being replaced."""
    row = {"status": "active", "as_of": "2026-12-20", "source_url": "https://a.test"}
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", {("openai", "x"): row})


def _budget(tokens):
    return f"thinking={{'type': 'enabled', 'budget_tokens': {tokens}}}"


# Interleaved thinking lifts the cap on these; on Opus 4.6 it has no effect.
INTERLEAVED = [HAIKU, OPUS, "claude-sonnet-4-6"]


@pytest.mark.usefixtures("unreplaced")
@pytest.mark.parametrize("tokens", [4000, 5000])
def test_budget_not_below_max_tokens_breaks_where_nothing_can_allow_it(
    tmp_path, tokens
):
    site = _site(tmp_path, _source(_budget(tokens), "claude-opus-4-6"))

    assert _findings(site) == {("thinking.budget_tokens", "breaks")}
    assert site["result"] == "still_breaks"
    assert "interleaved" not in site["findings"][0]["message"]


@pytest.mark.parametrize(
    "setup",
    [
        "th = {'type': 'enabled', 'budget_tokens': 5000}\ntune(th)\nn = 4000\n",
        "th = {'type': 'enabled', 'budget_tokens': 5000}\nkw = {'n': 4000}\n",
    ],
    ids=["budget may change", "max_tokens not read"],
)
def test_a_certain_cap_never_breaks_on_a_value_that_is_not_certain(tmp_path, setup):
    cap = "n" if "tune" in setup else "kw['n']"
    source = (
        f"import anthropic\n{setup}"
        f"client.messages.create(model='claude-opus-4-6', max_tokens={cap}, "
        "thinking=th)\n"
    )

    site = _site(tmp_path, source)

    assert "breaks" not in {effect for _, effect in _findings(site)}
    assert site["result"] == "needs_review"


@pytest.mark.parametrize("value", ["yes", 1, None])
@pytest.mark.usefixtures("snapshot_review_day")
def test_below_certain_must_be_true_or_false(tmp_path, value):
    bundled = BUNDLE["claude-opus-4-6"]
    entry = bundled["thinking_type"]
    limits = {**entry["limits"], "below_certain": value}
    row = {**bundled, "thinking_type": {**entry, "limits": limits}}

    with pytest.raises(ValueError, match="below_certain must be true or false"):
        _overlay(tmp_path, behaviours={"anthropic": {"claude-opus-4-6": row}})


@pytest.mark.parametrize("model", INTERLEAVED)
@pytest.mark.parametrize("tokens", [4000, 5000])
@pytest.mark.usefixtures("unreplaced")
def test_budget_not_below_max_tokens_needs_review(tmp_path, model, tokens):
    site = _site(tmp_path, _source(_budget(tokens), model))

    assert _findings(site) == {("thinking.budget_tokens", "may_break")}
    assert site["result"] == "needs_review"
    assert site["findings"][0]["source_url"].startswith("https://platform.claude.com/")


@pytest.mark.parametrize("model", LIMITED)
@pytest.mark.usefixtures("unreplaced")
def test_budget_under_minimum_breaks(tmp_path, model):
    site = _site(tmp_path, _source(_budget(1023), model))

    assert _findings(site) == {("thinking.budget_tokens", "breaks")}
    assert site["result"] == "still_breaks"


@pytest.mark.parametrize("tokens", [1024, 3999])
def test_budget_within_the_limits_is_ok(tmp_path, tokens):
    assert _site(tmp_path, _source(_budget(tokens), HAIKU))["result"] == "ok"


@pytest.mark.parametrize(
    ("extra", "unread"),
    [
        (_budget("n"), ["thinking"]),
        ("thinking={'type': 'enabled', 'budget_tokens': '9'}", ["thinking"]),
    ],
)
def test_a_budget_that_cannot_be_read_is_not_checked(tmp_path, extra, unread):
    site = _site(tmp_path, _source(extra, HAIKU))

    assert (site["result"], site["not_checked"]) == ("needs_review", unread)


def test_a_max_tokens_that_cannot_be_read_is_not_checked(tmp_path):
    source = _source(_budget(2000), HAIKU).replace("max_tokens=4000", "max_tokens=n")

    site = _site(tmp_path, source)

    assert (site["result"], site["not_checked"]) == ("needs_review", ["max_tokens"])


def test_a_budget_that_may_change_never_breaks(tmp_path):
    source = (
        "import anthropic\n"
        "th = {'type': 'enabled', 'budget_tokens': 100}\n"
        "tune(th)\n"
        f"client.messages.create(model={HAIKU!r}, max_tokens=4000, thinking=th)\n"
    )

    assert ("thinking.budget_tokens", "may_break") in _findings(_site(tmp_path, source))


@pytest.mark.parametrize("thinking", ["disabled", "adaptive"])
def test_the_budget_limits_apply_only_to_enabled_thinking(tmp_path, thinking):
    extra = f"thinking={{'type': '{thinking}', 'budget_tokens': 5}}"

    assert _findings(_site(tmp_path, _source(extra, "claude-opus-4-6"))) == set()


@pytest.mark.parametrize("model", [HAIKU, OPUS])
@pytest.mark.usefixtures("unreplaced")
def test_prefill_with_output_format_breaks(tmp_path, model):
    site = _site(tmp_path, _source(FORMAT, model, PREFILL))

    assert _findings(site) == {("messages", "breaks")}
    assert site["result"] == "still_breaks"
    assert "output_config.format" in site["findings"][0]["message"]


@pytest.mark.parametrize(
    "extra",
    [
        "output_format=Answer",
        "output_config={'format': shape}",
        "extra_body=body, " + FORMAT,
    ],
)
def test_prefill_with_a_format_that_is_not_certain_may_break(tmp_path, extra):
    site = _site(tmp_path, _source(extra, HAIKU, PREFILL))

    assert _findings(site) == {("messages", "may_break")}


@pytest.mark.parametrize(
    "extra",
    [
        "",
        "output_config={'effort': 'high'}",
        "output_config={'format': None}",
        "output_format=None",
    ],
)
def test_prefill_without_a_format_is_ok(tmp_path, extra):
    assert _site(tmp_path, _source(extra, HAIKU, PREFILL))["result"] == "ok"


def test_prefill_beside_an_unreadable_output_config_is_not_checked(tmp_path):
    site = _site(tmp_path, _source("output_config=cfg", HAIKU, PREFILL))

    assert (site["result"], site["not_checked"]) == ("needs_review", ["output_config"])


def test_a_format_without_a_prefill_is_ok(tmp_path):
    assert _site(tmp_path, _source(FORMAT, HAIKU))["result"] == "ok"


@pytest.mark.parametrize(
    ("source", "code"),
    [
        (_source(FORMAT, HAIKU, PREFILL), 1),
        (_source(_budget(100), HAIKU), 1),
        (_source(_budget(5000), HAIKU), 0),
        (_source(_budget(5000), "claude-opus-4-6"), 1),
    ],
    ids=[
        "prefill and format",
        "budget under minimum",
        "budget above max_tokens",
        "budget above a certain cap",
    ],
)
def test_the_new_limits_under_fail_on_call_sites(tmp_path, source, code):
    assert _gate(tmp_path, source) == code


def test_mcp_reports_a_prefill_with_output_format(tmp_path, monkeypatch):
    monkeypatch.setattr(clock, "today_utc", lambda: REVIEWED)
    _write(tmp_path, {"app.py": _source(FORMAT, HAIKU, PREFILL)})
    params = {"name": "audit_source", "arguments": {}}

    content = mcp._response(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
        tmp_path,
    )["result"]["structuredContent"]

    assert content["call_sites"][0]["result"] == "still_breaks"


@pytest.mark.parametrize(
    ("rule", "entry", "message"),
    [
        ("thinking_type", {"limits": {}}, "limits needs"),
        ("assistant_prefill", {"limits": {}}, "argument_values"),
        ("assistant_prefill", {"refused_with": {}}, "refused_with needs"),
        ("first_block_read", {"refused_with": {}}, "argument_values"),
    ],
)
@pytest.mark.usefixtures("snapshot_review_day")
def test_an_incomplete_limit_or_refusal_is_refused(tmp_path, rule, entry, message):
    bundled = BUNDLE[HAIKU][rule]
    row = {**BUNDLE[HAIKU], rule: {**bundled, **entry}}

    with pytest.raises(ValueError, match=message):
        _overlay(tmp_path, behaviours={"anthropic": {HAIKU: row}})


@pytest.mark.usefixtures("snapshot_review_day")
def test_a_row_without_limits_keeps_working(tmp_path):
    row = {
        key: (
            {k: v for k, v in value.items() if k not in {"limits", "refused_with"}}
            if isinstance(value, dict)
            else value
        )
        for key, value in BUNDLE[HAIKU].items()
    }
    overlay = _overlay(tmp_path, behaviours={"anthropic": {HAIKU: row}})

    with model_data.applied(overlay):
        site = _site(tmp_path / "app", _source(_budget(100), HAIKU))

    assert site["result"] == "ok"


# An unreadable `**params` call in a file without the import (PREFL-1209).

SEND = "def ask(client, params):\n    return client.messages.create(**params)\n"


@pytest.mark.parametrize(
    "evidence",
    [
        {"client.py": "import anthropic\nclient = anthropic.Anthropic()\n"},
        {"client.py": "from anthropic import Anthropic\n"},
        {"config.yaml": f"model: {NEW}\n"},
        {"config.py": f"MODEL = {NEW!r}\n"},
    ],
    ids=["import", "from import", "yaml model", "python model"],
)
def test_unreadable_params_counted_only_with_anthropic_evidence(tmp_path, evidence):
    other = {"other.py": "import openai\nMODEL = 'gpt-5.5'\n"}

    assert _sites(tmp_path / "alone", {"send.py": SEND, **other}) == []
    (site,) = _sites(tmp_path / "with", {"send.py": SEND, **evidence})

    assert (site["path"], site["result"]) == ("send.py", "needs_review")
    assert "**kwargs" in site["not_checked"]


@pytest.mark.parametrize(
    "call",
    [
        "client.messages.create(to=number, **params)",
        "client.messages.create(from_=number, **params)",
        "client.messages.create(body=text, **params)",
        "client.messages.create(thread_id=thread, **params)",
        "client.beta.threads.messages.create(thread, **params)",
        "client.threads.messages.create(**params)",
    ],
)
def test_another_sdks_unreadable_call_is_not_counted(tmp_path, call):
    files = {"send.py": f"{call}\n", "a.py": "import anthropic\n"}

    assert _sites(tmp_path, files) == []


def test_an_assumed_call_never_breaks(tmp_path):
    send = "client.messages.create(temperature=0, top_p=0.5, **params)\n"

    (site,) = _sites(tmp_path, {"send.py": send, "a.py": f"MODEL = {NEW!r}\n"})

    assert site["result"] == "needs_review"
    assert {item["effect"] for item in site["findings"]} == {"may_break"}


def test_an_assumed_call_keeps_the_exit_code(tmp_path):
    project = _write(
        tmp_path / "project", {"send.py": SEND, "a.py": "import anthropic"}
    )

    result = _cli(
        tmp_path, "--audit-source", str(project), "--ci", "--fail-on-call-sites"
    )

    assert result.returncode == 0
    assert "1 needs review" in result.stdout


def test_an_assumed_call_is_kept_when_another_file_changes_a_constant(tmp_path):
    send = (
        "import os\nMODE = 'a'\n"
        "def ask(client, params):\n"
        "    client.messages.create(temperature=MODE, **params)\n"
    )
    files = {
        "send.py": send,
        "set.py": "import send\nsend.MODE = 'b'\n",
        "a.py": "import anthropic\n",
    }

    assert [site["path"] for site in _sites(tmp_path, files)] == ["send.py"]


# Only a known route stands before a printed model name (PREFL-1216).

HOSTILE = f"SECRET-TEXT/x\x1b[2J/{NEW}"


def test_text_before_a_known_model_name_is_never_printed(tmp_path):
    project = _write(tmp_path / "project", {"app.py": _source(model=HOSTILE)})

    for flags in (["--all"], ["--json"]):
        result = _cli(tmp_path, "--audit-source", str(project), *flags)

        assert result.returncode == 0, result.stderr
        assert "SECRET-TEXT" not in result.stdout
        assert "\x1b" not in result.stdout and "\\u001b" not in result.stdout


@pytest.mark.parametrize("model", [f"anthropic/{NEW}", f"openrouter/anthropic/{NEW}"])
def test_a_known_route_is_still_printed(tmp_path, model):
    assert _site(tmp_path, _source(model=model))["model"] == model


def test_text_escapes_a_model_name():
    site = {
        "path": "app.py",
        "line": 1,
        "model": "a\x1b[2J",
        "target_model": "b\nDecision: pass",
        "target_reason": "the call's own model",
        "result": "needs_review",
        "findings": [],
        "not_checked": ["model"],
    }

    text = call_sites.text_lines(site)

    assert all(line.isprintable() for line in text), text


# An unreadable `extra_body` can replace what is written out (PREFL-1213).


@pytest.mark.parametrize(
    "call",
    [
        "def ask(body):\n    CALL(temperature=0, extra_body=body)\n",
        "def ask(more):\n    CALL(temperature=0, extra_body={**more})\n",
        "body = {}\ntune(body)\nCALL(temperature=0, extra_body=body)\n",
    ],
    ids=["parameter", "spread", "changed"],
)
def test_an_unread_extra_body_never_leaves_still_breaks(tmp_path, call):
    call = call.replace("CALL(", f"client.messages.create(model={NEW!r}, ")

    site = _site(tmp_path, f"import anthropic\n{call}")

    assert _findings(site) == {("temperature", "may_break")}
    assert (site["result"], site["not_checked"]) == ("needs_review", ["extra_body"])


def test_a_body_another_file_changes_never_leaves_still_breaks(tmp_path):
    app = (
        "import anthropic\nBODY = {}\n"
        "def ask(client):\n"
        f"    client.messages.create(model={NEW!r}, temperature=0, extra_body=BODY)\n"
    )
    other = "import app\napp.BODY = {'temperature': 1}\n"

    (site,) = _sites(tmp_path, {"app.py": app, "other.py": other})

    assert site["result"] == "needs_review"
    assert _findings(site) == {("temperature", "may_break")}


def test_a_readable_extra_body_still_breaks(tmp_path):
    source = _source("temperature=1, extra_body={'metadata': {}, 'temperature': 0}")

    assert _site(tmp_path, source)["result"] == "still_breaks"


def test_text_says_a_call_with_a_hidden_model_name_was_judged(tmp_path):
    source = _source("temperature=0", model=f"gateway/{NEW}")
    project = _write(tmp_path / "project", {"app.py": source})

    output = _cli(tmp_path, "--audit-source", str(project), "--all").stdout

    assert "Not judged" not in output
    assert "Judged against a model not shown (the call's own model)" in output


def test_migrate_still_lists_a_replaced_call_whose_name_is_hidden(
    tmp_path, monkeypatch, capsys
):
    row = {"as_of": REVIEWED.isoformat(), "source_url": "https://a.test"}
    table = {
        ("anthropic", "claude-old"): {**row, "status": "retired", "replacement": NEW},
        ("anthropic", NEW): {**row, "status": "active"},
    }
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", table)
    monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: REVIEWED)
    model = {"provider": "anthropic", "model": "claude-old"}
    project = _write(
        tmp_path / "project",
        {
            "app.py": _source(model="gateway/claude-old"),
            "bench.json": json.dumps(
                {"name": "bench", "prompt": "hi", "models": [model]}
            ),
        },
    )
    argv = ["llm-preflight", "migrate", str(project / "bench.json"), "--json"]
    monkeypatch.setattr(sys, "argv", [*argv, "--source", str(project)])

    try:
        cli.main()
    except SystemExit as exc:
        assert exc.code == 0

    sites = json.loads(capsys.readouterr().out)["call_sites"]
    assert [(site["path"], site["model"]) for site in sites] == [("app.py", None)]


@pytest.mark.parametrize("model", [NEW, f"vertex_ai/{NEW}"], ids=["shown", "hidden"])
@pytest.mark.usefixtures("snapshot_review_day")
def test_the_overlay_line_counts_a_call_whose_model_name_is_hidden(tmp_path, model):
    entry = {**BUNDLE[NEW]["sampling_parameters"], "accepts": True}
    row = {**BUNDLE[NEW], "sampling_parameters": entry}
    _overlay(tmp_path, behaviours={"anthropic": {NEW: row}})
    source = _source("temperature=0", model=model)
    project = _write(tmp_path / "project", {"app.py": source})

    output = _cli(
        tmp_path, "--audit-source", str(project), "--models-data", "overlay.json"
    ).stdout

    assert "Overlay: overlay.json" in output
    assert "judged 1 call;" in output
    assert "vertex_ai" not in output


# A prefill the model takes, but not ending in whitespace (PREFL-1256).


def _prefill(content):
    return (
        "[{'role': 'user', 'content': 'a'}, "
        f"{{'role': 'assistant', 'content': {content}}}]"
    )


@pytest.mark.parametrize(
    "content",
    [
        "'{ '",
        "'{\\n'",
        "'{\\t'",
        "f'{x} '",
        "[{'type': 'text', 'text': 'a'}, {'type': 'text', 'text': 'b '}]",
    ],
    ids=["space", "newline", "tab", "f-string", "last text block"],
)
def test_a_prefill_ending_in_whitespace_breaks(tmp_path, content):
    site = _site(tmp_path, _source("", HAIKU, _prefill(content)))

    assert _findings(site) == {("messages", "breaks")}
    assert site["result"] == "still_breaks"
    assert "whitespace" in site["findings"][0]["message"]


@pytest.mark.parametrize(
    "messages",
    [
        _prefill("'a b'"),
        _prefill("''"),
        _prefill("f'a {x}'"),
        _prefill("[{'type': 'text', 'text': 'a '}, {'type': 'text', 'text': 'b'}]"),
        _prefill("[{'type': 'text', 'text': word}]"),
        "[{'role': 'user', 'content': 'a '}]",
    ],
    ids=["inner", "empty", "value last", "earlier block", "value block", "user turn"],
)
def test_a_prefill_not_written_ending_in_whitespace_is_ok(tmp_path, messages):
    assert _site(tmp_path, _source("", HAIKU, messages))["result"] == "ok"


def test_whitespace_in_a_list_that_may_change_needs_review(tmp_path):
    source = (
        "import anthropic\n"
        "client = anthropic.Anthropic()\n"
        f"msgs = {_prefill(repr('{ '))}\n"
        "tune(msgs)\n"
        f"client.messages.create(model={HAIKU!r}, max_tokens=9, messages=msgs)\n"
    )

    assert _findings(_site(tmp_path, source)) == {("messages", "may_break")}


def test_whitespace_breaks_beside_a_format_that_is_not_certain(tmp_path):
    source = _source("output_format=fmt", HAIKU, _prefill("'{ '"))

    assert _findings(_site(tmp_path, source)) == {("messages", "breaks")}


def test_a_refused_prefill_is_reported_once_whatever_it_ends_with(tmp_path):
    site = _site(tmp_path, _source("", NEW, _prefill("'{ '")))

    (finding,) = site["findings"]
    assert "whitespace" not in finding["message"]


# `thinking` `enabled` needs `budget_tokens` (PREFL-1256).


@pytest.mark.parametrize("model", [HAIKU, "claude-opus-4-6", "claude-sonnet-4-6"])
def test_enabled_thinking_without_a_budget_breaks(tmp_path, model):
    site = _site(tmp_path, _source("thinking={'type': 'enabled'}", model))

    assert ("thinking.budget_tokens", "breaks") in _findings(site)
    assert site["result"] == "still_breaks"


@pytest.mark.parametrize(
    "setup",
    ["th = {'type': 'enabled'}\ntune(th)\n", "th = {'type': 'enabled', **more}\n"],
    ids=["changed", "spread"],
)
def test_a_budget_that_may_be_added_is_not_a_break(tmp_path, setup):
    source = (
        "import anthropic\n"
        "client = anthropic.Anthropic()\n"
        f"{setup}client.messages.create(model={HAIKU!r}, max_tokens=9, thinking=th)\n"
    )

    site = _site(tmp_path, source)

    assert ("thinking.budget_tokens", "breaks") not in _findings(site)
    assert "thinking" in site["not_checked"]


def test_disabled_thinking_needs_no_budget(tmp_path):
    source = _source("thinking={'type': 'disabled'}", HAIKU)

    assert _site(tmp_path, source)["result"] == "ok"


# An unreadable `**kwargs` can hold an `extra_body` too (PREFL-1247).


@pytest.mark.parametrize(
    "call",
    [
        "def ask(kw):\n    CALL(temperature=0, **kw)\n",
        "def ask(more):\n    kw = {'temperature': 0, **more}\n    CALL(**kw)\n",
        "kw = {}\ntune(kw)\nCALL(temperature=0, **kw)\n",
    ],
    ids=["parameter", "spread", "changed"],
)
def test_an_unread_argument_list_never_leaves_still_breaks(tmp_path, call):
    call = call.replace("CALL(", f"client.messages.create(model={NEW!r}, ")

    site = _site(tmp_path, f"import anthropic\n{call}")

    assert _findings(site) == {("temperature", "may_break")}
    assert site["result"] == "needs_review"
    assert "**kwargs" in site["not_checked"]


def test_an_unread_argument_list_keeps_the_exit_code(tmp_path):
    source = (
        "import anthropic\n"
        "def ask(client, kw):\n"
        f"    client.messages.create(model={NEW!r}, temperature=0, **kw)\n"
    )

    assert _gate(tmp_path, source) == 0


def test_a_readable_argument_list_still_breaks(tmp_path):
    source = (
        "import anthropic\n"
        "kw = {'temperature': 0}\n"
        f"client.messages.create(model={NEW!r}, **kw)\n"
    )

    assert _site(tmp_path, source)["result"] == "still_breaks"


# Python refuses an argument passed twice, so beside an `extra_body` read in full
# the `**kwargs` only adds arguments the call does not write (PREFL-1379).


def _kwargs_call(written, model=NEW, setup="", max_tokens=9):
    return (
        "import anthropic\n"
        "client = anthropic.Anthropic()\n"
        f"{setup}def ask(kw, body, more):\n"
        f"    client.messages.create(model={model!r}, max_tokens={max_tokens}, "
        f"{written}, **kw)\n"
    )


@pytest.mark.parametrize(
    ("setup", "written"),
    [
        ("", "temperature=0, extra_body={'metadata': {}}"),
        ("", "temperature=0, extra_body={}"),
        ("", "temperature=0, extra_body=None"),
        ("BODY = {'metadata': {}}\n", "temperature=0, extra_body=BODY"),
        ("", "extra_body={'temperature': 0}"),
        ("KW = {'extra_body': {}}\n", "temperature=0, **KW"),
    ],
    ids=["written", "empty", "none", "constant", "inside", "readable spread"],
)
def test_a_read_extra_body_beside_unread_kwargs_still_breaks(tmp_path, setup, written):
    site = _site(tmp_path, _kwargs_call(written, setup=setup))

    assert _findings(site) == {("temperature", "breaks")}
    assert (site["result"], site["not_checked"]) == ("still_breaks", ["**kwargs"])


@pytest.mark.parametrize(
    ("written", "model", "field"),
    [
        ("top_p=0.5", NEW, "top_p"),
        ("top_k=5", NEW, "top_k"),
        ("thinking={'type': 'enabled', 'budget_tokens': 2000}", NEW, "thinking.type"),
        ("tool_choice={'type': 'any'}", NEW, "tool_choice.type"),
        ("temperature=1, top_p=0.99", NEW, "temperature, top_p"),
        (f"messages={PREFILL}", NEW, "messages"),
        (f"messages={PREFILL}, {FORMAT}", HAIKU, "messages"),
        ("thinking={'type': 'enabled'}", HAIKU, "thinking.budget_tokens"),
        (_budget(9000), "claude-opus-4-6", "thinking.budget_tokens"),
    ],
    ids=[
        "top_p",
        "top_k",
        "thinking type",
        "tool choice",
        "both sampling",
        "prefill",
        "prefill with format",
        "missing budget",
        "budget over the cap",
    ],
)
@pytest.mark.usefixtures("unreplaced")
def test_each_written_break_beside_unread_kwargs_still_breaks(
    tmp_path, written, model, field
):
    source = _kwargs_call(f"{written}, extra_body={{}}", model)

    site = _site(tmp_path, source)

    assert (field, "breaks") in _findings(site)
    assert site["result"] == "still_breaks"


def test_a_read_extra_body_beside_unread_kwargs_fails_the_gate(tmp_path):
    source = _kwargs_call("temperature=0, extra_body={}")

    assert _gate(tmp_path, source) == 1


@pytest.mark.parametrize(
    ("setup", "written"),
    [
        ("", "extra_body=body"),
        ("", "extra_body={**more}"),
        ("", "**{'extra_body': None, **more}"),
    ],
    ids=["parameter", "spread", "none in a spread"],
)
def test_an_extra_body_not_read_in_full_stays_in_review(tmp_path, setup, written):
    source = _kwargs_call(f"temperature=0, {written}", setup=setup)

    site = _site(tmp_path, source)

    assert _findings(site) == {("temperature", "may_break")}
    assert site["result"] == "needs_review"


@pytest.mark.parametrize("body", ["{}", "None"])
def test_an_extra_body_another_file_rebinds_stays_in_review(tmp_path, body):
    app = (
        f"import anthropic\nBODY = {body}\n"
        "def ask(client, kw):\n"
        f"    client.messages.create(model={NEW!r}, temperature=0, "
        "extra_body=BODY, **kw)\n"
    )
    other = "import app\napp.BODY = {'temperature': 1}\n"

    (site,) = _sites(tmp_path, {"app.py": app, "other.py": other})

    assert _findings(site) == {("temperature", "may_break")}
    assert site["result"] == "needs_review"


@pytest.mark.parametrize(
    "written",
    ["messages=[]", "thinking={'type': 'between_tools'}"],
    ids=["no thinking", "between tools"],
)
def test_a_first_block_read_kwargs_may_lift_stays_in_review(tmp_path, written):
    # The one model that accepts `between_tools`.
    source = _kwargs_call(f"{written}, extra_body={{}}", "claude-sonnet-5-5").replace(
        "    client.", "    r = client."
    )

    site = _site(tmp_path, source + "    print(r.content[0].text)\n")

    assert _findings(site) == {("content", "may_break")}
    assert site["result"] == "needs_review"


def test_a_max_tokens_on_a_swap_beside_unread_kwargs_stays_in_review(tmp_path):
    site = _site(tmp_path, _kwargs_call("extra_body={}", OPUS))

    assert site["result"] == "needs_review"


_FIRST_BLOCK = ("anthropic", "messages", "first_block_read")


def _breaking_first_block():
    rule = {**model_data.BUNDLED_CALL_RULES[_FIRST_BLOCK], "effect": "breaks"}
    return {"call_rules": {"anthropic": {"messages": {"first_block_read": rule}}}}


def _forced_choice_needs_budget():
    entry = BUNDLE[NEW]["forced_tool_choice"]
    limits = {
        "accepted": ["auto"],
        "argument": "thinking.budget_tokens",
        "minimum": 1024,
        "below": "max_tokens",
        "source_url": "https://a.test",
    }
    row = {**BUNDLE[NEW], "forced_tool_choice": {**entry, "limits": limits}}
    return {"behaviours": {"anthropic": {NEW: row}}}


@pytest.mark.parametrize(
    ("sections", "written", "field"),
    [
        (_breaking_first_block(), "messages=[]", "content"),
        (
            _forced_choice_needs_budget(),
            "tool_choice={'type': 'auto'}",
            "thinking.budget_tokens",
        ),
    ],
    ids=["first block read", "missing budget"],
)
@pytest.mark.usefixtures("snapshot_review_day")
def test_a_break_on_a_missing_argument_stays_in_review(
    tmp_path, sections, written, field
):
    source = _kwargs_call(f"{written}, extra_body={{}}").replace(
        "    client.", "    r = client."
    )
    source += "    print(r.content[0].text)\n"

    with model_data.applied(_overlay(tmp_path, **sections)):
        readable = _site(tmp_path / "plain", source.replace(", **kw)", ")"))
        site = _site(tmp_path / "kwargs", source)

    assert (field, "breaks") in _findings(readable)
    assert (field, "may_break") in _findings(site)
    assert site["result"] == "needs_review"


# A value that may change is never more than `may_break`.


@pytest.mark.parametrize(
    "block",
    [
        "{'type': 'text', 'text': t}",
        "{'type': 'text', 'text': 'a ', **w}",
        "dict(type='text', text='a ', **w)",
    ],
    ids=["text grows", "spread in a block", "spread in a dict call"],
)
def test_whitespace_in_a_block_that_may_change_needs_review(tmp_path, block):
    source = (
        "import anthropic\n"
        "def ask(client, w):\n"
        "    t = 'Answer: '\n"
        "    t += w\n"
        f"    client.messages.create(model={HAIKU!r}, max_tokens=9, messages=["
        "{'role': 'user', 'content': 'a'}, "
        f"{{'role': 'assistant', 'content': [{block}]}}])\n"
    )

    site = _site(tmp_path, source)

    assert _findings(site) == {("messages", "may_break")}
    assert (site["result"], site["not_checked"]) == ("needs_review", ["messages"])


def test_a_missing_budget_for_a_type_that_may_change_needs_review(tmp_path):
    source = (
        "import anthropic\n"
        "def ask(client, w):\n"
        "    t = 'enabled'\n"
        "    t += w\n"
        f"    client.messages.create(model={HAIKU!r}, max_tokens=9, "
        "thinking={'type': t})\n"
    )

    site = _site(tmp_path, source)

    assert ("thinking.budget_tokens", "may_break") in _findings(site)
    assert ("thinking.budget_tokens", "breaks") not in _findings(site)
    assert site["result"] == "needs_review"
    assert "thinking" in site["not_checked"]


# Two findings on one field: the certain break is the one reported.


@pytest.mark.parametrize(
    "block",
    ["{'type': 'text', 'text': t}", "{'type': 'text', 'text': 'a ', **w}"],
    ids=["text grows", "spread in a block"],
)
def test_an_unsure_whitespace_finding_hides_no_refused_prefill(tmp_path, block):
    source = (
        "import anthropic\n"
        "def ask(client, w):\n"
        "    t = 'Answer: '\n"
        "    t += w\n"
        f"    client.messages.create(model={HAIKU!r}, max_tokens=9, {FORMAT}, "
        "messages=[{'role': 'user', 'content': 'a'}, "
        f"{{'role': 'assistant', 'content': [{block}]}}])\n"
    )

    site = _site(tmp_path, source)

    assert _findings(site) == {("messages", "breaks")}
    assert site["result"] == "still_breaks"
    assert "output_config.format" in site["findings"][0]["message"]


def test_a_missing_budget_links_the_page_that_requires_it(tmp_path):
    site = _site(tmp_path, _source("thinking={'type': 'enabled'}", HAIKU))

    (finding,) = site["findings"]
    assert finding["source_url"] == BUNDLE[HAIKU]["thinking_type"]["source_url"]


@pytest.mark.parametrize("model", [NEW, HAIKU])
def test_thinking_budget_without_type_breaks(tmp_path, model):
    source = _source("thinking={'budget_tokens': 5000}", model)
    site = _site(tmp_path / "sample", source)
    assert ("thinking.type", "breaks") in _findings(site)
    assert "requires thinking.type" in site["findings"][0]["message"]
    assert _gate(tmp_path, source) == 1


def test_a_spread_may_supply_the_thinking_type(tmp_path):
    site = _site(tmp_path, _source("thinking={'budget_tokens': 2000, **options}"))
    assert site["result"] == "needs_review"
    assert "thinking" in site["not_checked"]
