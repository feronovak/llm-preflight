"""The advisory call-site check: calls that still break after a model swap."""

import json
import os
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from llm_preflight import call_sites, cli, model_data, retirements
from llm_preflight.scan import changes, python
from llm_preflight.scan.audit import audit_source
from llm_preflight.scan.calls import python_calls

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


# A swap that turns default thinking on: thinking counts toward `max_tokens`.


SONNET_45 = "claude-sonnet-4-5-20250929"
GUIDE = (
    "https://platform.claude.com/docs/en/models/sonnet-5-6/migration-guide"
    "#thinking-off-use-cases"
)


def _capped(model, max_tokens="256", extra=""):
    return (
        "import anthropic\nclient = anthropic.Anthropic()\n"
        f"client.messages.create(model={model!r}, max_tokens={max_tokens}, "
        f"messages=[], {extra})\n"
    )


def _cap_findings(site):
    return [item for item in site["findings"] if item["rule"] == "max_tokens"]


@pytest.mark.parametrize(
    "model", [SONNET_45, "claude-sonnet-4-5", "claude-opus-4-5-20251101"]
)
def test_a_swap_that_turns_default_thinking_on_may_cut_the_reply(tmp_path, model):
    site = _site(tmp_path, _capped(model))

    (finding,) = _cap_findings(site)
    assert (finding["effect"], finding["field"]) == ("may_break", "max_tokens")
    assert site["result"] == "needs_review"


def test_the_max_tokens_finding_cites_the_migration_guide(tmp_path):
    (finding,) = _cap_findings(_site(tmp_path, _capped(SONNET_45)))

    assert finding["source_url"] == GUIDE
    assert "1,024" in finding["fix"] and "16,000" in finding["fix"]
    # The page's own review date, not the target row's.
    assert (finding["data_source"], finding["as_of"]) == ("bundled", "2026-12-26")


@pytest.mark.parametrize("value", ["9", "256", "64000", "limit", "False"])
def test_any_max_tokens_value_warns(tmp_path, value):
    assert len(_cap_findings(_site(tmp_path, _capped(SONNET_45, value)))) == 1


def test_a_zero_max_tokens_generates_no_reply_to_cut(tmp_path):
    assert _cap_findings(_site(tmp_path, _capped(SONNET_45, "0"))) == []


def test_a_call_without_max_tokens_gets_no_max_tokens_finding(tmp_path):
    source = (
        f"import anthropic\nclient.messages.create(model={SONNET_45!r}, messages=[])\n"
    )

    assert _cap_findings(_site(tmp_path, source)) == []


@pytest.mark.parametrize(
    "extra",
    [
        "thinking={'type': 'disabled'}",
        "thinking={'type': 'between_tools'}",
        "thinking={'type': 'adaptive'}",
        "thinking=cfg",
        "**options",
        "extra_body=options",
    ],
)
def test_no_max_tokens_finding_when_thinking_is_set(tmp_path, extra):
    assert _cap_findings(_site(tmp_path, _capped(SONNET_45, extra=extra))) == []


@pytest.mark.parametrize("model", ["claude-opus-4-1-20250805", "claude-sonnet-5", NEW])
def test_no_max_tokens_finding_without_a_change_of_default(tmp_path, model):
    assert _cap_findings(_site(tmp_path, _capped(model))) == []


def test_an_unreadable_model_gets_no_max_tokens_finding(tmp_path):
    source = (
        "import anthropic\ndef ask(m):\n"
        "    client.messages.create(model=m, max_tokens=9, messages=[])\n"
    )

    assert _cap_findings(_site(tmp_path, source)) == []


def test_a_row_without_the_wording_turns_the_check_off(tmp_path):
    rule = dict(
        model_data.BUNDLED_CALL_RULES[("anthropic", "messages", "first_block_read")]
    )
    del rule["turned_on"]
    overlay = _overlay(
        tmp_path, call_rules={"anthropic": {"messages": {"first_block_read": rule}}}
    )

    with model_data.applied(overlay):
        site = _site(tmp_path, _capped(SONNET_45))

    assert _cap_findings(site) == []


@pytest.mark.usefixtures("snapshot_review_day")
def test_a_models_data_file_can_word_the_max_tokens_finding(tmp_path):
    name = ("anthropic", "messages", "first_block_read")
    rule = {**model_data.BUNDLED_CALL_RULES[name], "turned_on": TURNED_ON}
    overlay = _overlay(
        tmp_path, call_rules={"anthropic": {"messages": {"first_block_read": rule}}}
    )

    with model_data.applied(overlay):
        (finding,) = _cap_findings(_site(tmp_path, _capped(SONNET_45)))

    assert (finding["message"], finding["source_url"]) == (
        "m",
        "https://example.com/thinking",
    )
    # The rule is the file's; the target's row is still the bundled one.
    assert (finding["data_source"], finding["as_of"]) == ("overlay", "2026-12-20")


@pytest.mark.usefixtures("snapshot_review_day")
def test_a_file_row_does_not_claim_the_bundled_wording(tmp_path):
    row = model_data.BUNDLED_BEHAVIOURS[("anthropic", NEW)]
    overlay = _overlay(tmp_path, behaviours={"anthropic": {NEW: row}})

    with model_data.applied(overlay):
        (finding,) = _cap_findings(_site(tmp_path, _capped(SONNET_45)))

    assert finding["data_source"] == "bundled"


TURNED_ON = {
    "field": "max_tokens",
    "message": "m",
    "fix": "f",
    "source_url": "https://example.com/thinking",
    "as_of": "2026-12-20",
}


@pytest.mark.parametrize(
    "match, turned_on",
    [
        ("reads_first_block", {k: v for k, v in TURNED_ON.items() if k != "fix"}),
        ("reads_first_block", {**TURNED_ON, "source_url": "example"}),
        ("reads_first_block", {**TURNED_ON, "field": "max tokens"}),
        ("reads_first_block", {**TURNED_ON, "extra": "x"}),
        ("reads_first_block", {k: v for k, v in TURNED_ON.items() if k != "as_of"}),
        ("reads_first_block", {**TURNED_ON, "as_of": "20-12-2026"}),
        ("reads_first_block", {**TURNED_ON, "as_of": "2999-01-01"}),
        ("reads_first_block", "max_tokens"),
        ("arguments_together", TURNED_ON),
    ],
)
def test_turned_on_is_validated(tmp_path, match, turned_on):
    rule = {
        "match": match,
        "arguments": ["thinking.type"],
        "message": "m",
        "fix": "f",
        "turned_on": turned_on,
    }

    with pytest.raises(ValueError, match="turned_on"):
        _overlay(tmp_path, call_rules={"anthropic": {"messages": {"new": rule}}})


@pytest.mark.parametrize(
    "name", ["anthropic_no_default_thinking", "anthropic_default_thinking"]
)
def test_the_default_thinking_lists_have_no_model_with_a_row(name):
    listed = model_data.BUNDLED_REQUEST_LISTS[name]

    assert listed
    assert [m for m in listed if model_data.behaviour("anthropic", m)] == []


# Which model a call is judged against.


def test_call_on_a_retired_model_is_judged_against_its_replacement(tmp_path):
    site = _site(tmp_path, _source("temperature=0", model="claude-sonnet-4-5-20250929"))

    assert (site["model"], site["target_model"]) == (
        "claude-sonnet-4-5-20250929",
        NEW,
    )
    assert _effects(site) == {
        "sampling_parameters": "breaks",
        "max_tokens": "may_break",
    }


def test_a_clean_call_on_a_retired_model_needs_only_the_new_id(tmp_path):
    site = _site(tmp_path, _source(model="claude-opus-4-1-20250805"))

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

    assert _effects(site) == {"sampling_parameters": "may_break"}
    assert site["result"] == "needs_review"
    assert "model" in site["not_checked"]


@pytest.mark.parametrize(
    "source",
    [
        "class A:\n    model = 'x'\n    def ask(self):\n        CALL(model=self.model, EXTRA)\n",
        "def ask():\n    CALL(model=settings.MODEL, EXTRA)\n",
    ],
    ids=["class attribute", "settings"],
)
def test_an_unreadable_model_reports_what_every_model_refuses(tmp_path, source):
    source = source.replace("CALL", "client.messages.create")
    source = source.replace("EXTRA", "temperature=0, top_p=0.5")
    site = _site(tmp_path, "import anthropic\n" + source)

    assert _effects(site) == {
        "sampling_parameters": "may_break",
        "temperature_with_top_p": "may_break",
    }
    assert site["result"] == "needs_review"
    assert site["target_model"] is None
    assert "the rules every listed model shares" in site["target_reason"]


def test_an_unreadable_model_hides_what_only_some_models_refuse(tmp_path):
    source = f"import anthropic\nclient.messages.create(model=m, messages={PREFILL})\n"
    site = _site(tmp_path, source)

    assert site["findings"] == []
    assert "model" in site["not_checked"]


@pytest.mark.parametrize("model", ["MODEL", "self.model"])
def test_a_call_with_an_unreadable_model_counts_without_the_import(tmp_path, model):
    source = (
        f"from app import client\nclient.messages.create(model={model}, max_tokens=9)\n"
    )

    assert _site(tmp_path, source)["result"] == "needs_review"


@pytest.mark.parametrize("model", ["gpt-4o", "my-model"])
def test_another_providers_literal_model_is_ignored_without_the_import(tmp_path, model):
    source = f"from app import client\nclient.messages.create(model={model!r})\n"

    assert _audit(tmp_path, source)["call_sites"] == []


ENABLED = "thinking={'type': 'enabled', 'budget_tokens': 2000}"
ANY = "tool_choice={'type': 'any'}"
TOOL = "tool_choice={'type': 'tool', 'name': 't'}"


def _effort(thinking, level):
    return f"thinking={{'type': '{thinking}'}}, output_config={{'effort': '{level}'}}"


@pytest.mark.parametrize(
    ("model", "extra", "rule"),
    [
        *(
            (model, f"{ENABLED}, {choice}", "forced_tool_choice")
            for model in (
                OLD,
                "claude-opus-4-5-20251101",
                "claude-opus-4-6",
                "claude-sonnet-4-6",
            )
            for choice in (ANY, TOOL)
        ),
        *(
            (model, _effort("disabled", level), "thinking_type")
            for model in ("claude-haiku-5-5", "claude-opus-5")
            for level in ("xhigh", "max")
        ),
        ("claude-sonnet-5-5", _effort("between_tools", "xhigh"), "thinking_type"),
        ("claude-sonnet-5-5", _effort("between_tools", "max"), "thinking_type"),
    ],
)
def test_a_documented_400_combination_breaks(tmp_path, monkeypatch, model, extra, rule):
    # Each row is judged itself, also one whose model is being replaced.
    row = {"status": "active", "as_of": "2026-12-20", "source_url": "https://a.test"}
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", {("openai", "x"): row})

    site = _site(tmp_path, _source(extra, model=model))

    assert _effects(site) == {rule: "breaks"}
    assert site["result"] == "still_breaks"
    assert site["findings"][0]["source_url"].startswith("https://platform.claude.com/")


@pytest.mark.parametrize(
    ("model", "extra"),
    [
        ("claude-opus-4-8", _effort("disabled", "max")),
        ("claude-opus-4-7", _effort("disabled", "xhigh")),
        ("claude-opus-4-6", _effort("disabled", "max")),
        ("claude-sonnet-4-6", _effort("disabled", "max")),
        ("claude-sonnet-5", _effort("disabled", "max")),
        ("claude-sonnet-5", "thinking={'type': 'disabled'}, output_config=cfg"),
        ("claude-opus-5", _effort("disabled", "high")),
        ("claude-sonnet-5-5", _effort("between_tools", "high")),
        ("claude-opus-4-6", f"thinking={{'type': 'adaptive'}}, {ANY}"),
        (OLD, f"thinking={{'type': 'disabled'}}, {ANY}"),
        (OLD, f"{ENABLED}, tool_choice={{'type': 'auto'}}"),
    ],
)
def test_a_documented_working_combination_is_ok(tmp_path, model, extra):
    site = _site(tmp_path, _source(extra, model=model))

    assert (site["result"], site["findings"], site["not_checked"]) == ("ok", [], [])


@pytest.mark.parametrize(
    ("model", "extra", "unread"),
    [
        (OLD, f"thinking=cfg, {ANY}", ["thinking", "tool_choice"]),
        (
            "claude-opus-5",
            "thinking={'type': 'disabled'}, output_config={'effort': level}",
            ["output_config", "thinking"],
        ),
        (
            "claude-haiku-5-5",
            "thinking={'type': 'disabled'}, output_config=cfg",
            ["output_config", "thinking"],
        ),
    ],
)
def test_a_combination_that_cannot_be_read_is_never_ok(tmp_path, model, extra, unread):
    site = _site(tmp_path, _source(extra, model=model))

    assert (site["result"], site["findings"]) == ("needs_review", [])
    assert site["not_checked"] == unread


def test_a_changed_combination_never_breaks(tmp_path):
    body = (
        "th = {'type': 'disabled'}\noc = {'effort': 'max'}\ntune(oc)\n"
        "client.messages.create(model='claude-opus-5', thinking=th, output_config=oc)"
    )

    assert _effects(_judged(tmp_path, body)) == {"thinking_type": "may_break"}


# A module-level constant is read like a literal.


@pytest.mark.parametrize(
    ("constants", "arguments"),
    [
        (f"MODEL = {NEW!r}", "model=MODEL, temperature=0"),
        ("TEMP = 0", f"model={NEW!r}, temperature=TEMP"),
        (f"MODEL = {NEW!r}", "**{'model': MODEL, 'temperature': 0}"),
        (f"MODEL = {NEW!r}\nKW = {{'model': MODEL}}", "**KW, temperature=0"),
    ],
    ids=["model", "value", "spread literal", "spread constant"],
)
@pytest.mark.parametrize(
    "shell",
    [
        "def ask():\n    CALL\n",
        "class A:\n    def ask(self):\n        def inner():\n            CALL\n",
    ],
    ids=["function", "nested"],
)
def test_a_module_constant_is_read_in_a_function(tmp_path, constants, arguments, shell):
    call = f"client.messages.create({arguments})"
    site = _site(
        tmp_path, f"import anthropic\n{constants}\n{shell.replace('CALL', call)}"
    )

    assert (site["target_model"], site["result"]) == (NEW, "still_breaks")


@pytest.mark.parametrize(
    "extra",
    [
        "def other(MODEL):\n    pass\n",
        "def other():\n    MODEL = 'x'\n",
        "class B:\n    MODEL = 'x'\n",
        "def other():\n    global MODEL\n    MODEL = 'x'\n",
        "def other():\n    global MODEL\n",
        "MODEL = 'x'\n",
        "from settings import MODEL\n",
        "from settings import *\n",
        "for MODEL in models:\n    pass\n",
        "MODEL += '-x'\n",
        "globals()['MODEL'] = 'x'\n",
        "globals().update(env)\n",
        "exec(code)\n",
        "locals()['MODEL'] = 'x'\n",
        "vars()['MODEL'] = 'x'\n",
        "builtins.globals()['MODEL'] = 'x'\n",
        "builtins.locals()['MODEL'] = 'x'\n",
        "builtins.vars()['MODEL'] = 'x'\n",
        "builtins.exec(code)\n",
        "setattr(sys.modules[__name__], 'MODEL', 'x')\n",
    ],
)
def test_a_rebound_or_shadowed_name_is_not_read(tmp_path, extra):
    source = (
        f"import anthropic\nMODEL = {NEW!r}\n{extra}"
        "def ask():\n    client.messages.create(model=MODEL, temperature=0)\n"
    )

    site = _site(tmp_path, source)

    assert (site["model"], site["result"]) == (None, "needs_review")


@pytest.mark.parametrize(
    "constants",
    [
        "T = 0\nKW = {'temperature': T}\ndef other(T):\n    pass\n",
        "KW = {'temperature': 0}\ndef other():\n    KW['temperature'] = 1\n",
        "KW = {'temperature': 0}\nchange(KW)\n",
    ],
    ids=["shadowed inside", "changed", "handed out"],
)
def test_a_constant_that_may_differ_never_breaks(tmp_path, constants):
    source = (
        f"import anthropic\n{constants}def ask():\n    T = 1\n"
        f"    client.messages.create(model={NEW!r}, **KW)\n"
    )

    assert _site(tmp_path, source)["result"] == "needs_review"


@pytest.mark.parametrize(
    "use",
    [
        "def base():\n    return KW\n",
        "def base():\n    p = KW.copy()\n    p['thinking']['type'] = 'adaptive'\n",
        "p = {**KW}\np['thinking']['type'] = 'adaptive'\n",
        "tune(**KW)\n",
        "p = KW or other\n",
    ],
    ids=["returned", "copied", "spread into a dict", "spread into a call", "aliased"],
)
def test_a_container_constant_other_code_can_hold_is_not_read(tmp_path, use):
    source = (
        "import anthropic\n"
        f"KW = {{'model': {NEW!r}, 'temperature': 0, 'thinking': {{'type': 'x'}}}}\n"
        f"{use}"
        "def ask():\n    client.messages.create(max_tokens=9, messages=[], **KW)\n"
    )

    site = _site(tmp_path, source)

    assert (site["model"], site["result"]) == (None, "needs_review")


def test_a_container_constant_that_is_only_sent_or_looked_at_is_read(tmp_path):
    source = (
        "import anthropic\n"
        f"KW = {{'model': {NEW!r}, 'temperature': 0}}\n"
        "print(KW)\nif KW:\n    pass\n"
        "def ask():\n    client.messages.create(max_tokens=9, messages=[], **KW)\n"
    )

    assert _site(tmp_path, source)["result"] == "still_breaks"


def test_a_returned_string_constant_is_still_read(tmp_path):
    source = (
        f"import anthropic\nMODEL = {NEW!r}\ndef name():\n    return MODEL\n"
        "def ask():\n    client.messages.create(model=MODEL, temperature=0)\n"
    )

    assert _site(tmp_path, source)["result"] == "still_breaks"


# A call whose model cannot be read is judged against the models the scan names.

UNREAD = (
    "import anthropic\ndef ask(cfg):\n"
    "    client.messages.create(model=cfg.model, temperature=0, messages=[])\n"
)


@pytest.mark.parametrize("as_of", ["2026-12-20", "2026-01-01"], ids=["active", "stale"])
def test_an_unreadable_model_is_judged_against_a_model_named_elsewhere(
    tmp_path, monkeypatch, as_of
):
    row = {"status": "active", "as_of": as_of, "source_url": "https://a.test/x"}
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", {("anthropic", NEW): row})
    (tmp_path / "config.yaml").write_text(f"model: {NEW}\n")

    site = _site(tmp_path, UNREAD)

    assert site["target_reason"] == f"model not readable; judged against {NEW}"
    assert _effects(site) == {"sampling_parameters": "may_break"}


def test_a_named_model_without_a_behaviour_row_keeps_the_shared_rules(tmp_path):
    (tmp_path / "config.yaml").write_text("model: claude-unheard-of-9\n")

    site = _site(tmp_path, UNREAD)

    assert "the rules every listed model shares" in site["target_reason"]
    assert _effects(site) == {"sampling_parameters": "may_break"}


def test_another_wrapper_without_max_tokens_is_not_counted(tmp_path):
    source = "from mylib import llm\nllm.messages.create(model=name, temperature=0)\n"

    assert _audit(tmp_path, source)["call_sites"] == []


# A first block read is reported whatever its type check says.


@pytest.mark.parametrize(
    "body",
    [
        "r = CALL\nif r.content[0].type == 'text':\n    print(r.content[0].text)",
        "r = CALL\nif r.content[0].type == 'thinking':\n    print(r.content[0].text)",
        "r = CALL\nprint(r.content[0].text if r.content[0].type == 'text' else '')",
    ],
    ids=["text check", "thinking check", "conditional"],
)
def test_a_first_block_read_behind_a_type_check_is_reported(tmp_path, body):
    assert _effects(_judged(tmp_path, body)) == {"first_block_read": "may_break"}


# A last assistant turn built at run time may be a prefill.


@pytest.mark.parametrize(
    "content",
    ["start", "cfg.start", "build()", "parts[0]", "'{' + tail", "r0.content"],
)
def test_an_assistant_turn_with_runtime_content_may_break(tmp_path, content):
    site = _site(tmp_path, _last_turn(content))

    assert _effects(site) == {"assistant_prefill": "may_break"}
    assert site["not_checked"] == ["messages"]


# Text.


def test_the_text_states_what_judged_a_call_apart_from_what_was_not_checked(tmp_path):
    lines = call_sites.text_lines(_site(tmp_path, UNREAD))

    assert lines[-1] == "    Not checked: model"
    assert lines[-2] == (
        "    Judged against the rules every listed model shares "
        "(model not readable and the scan names no model)"
    )


def test_the_text_names_the_model_that_judged_a_call(tmp_path):
    lines = call_sites.text_lines(_site(tmp_path, _source("temperature=0")))

    assert lines[-1] == f"    Judged against {NEW} (the call's own model)"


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


@pytest.mark.usefixtures("snapshot_review_day")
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


@pytest.mark.usefixtures("snapshot_review_day")
def test_overlay_adds_a_model_row(tmp_path):
    overlay = _overlay(tmp_path, behaviours={"anthropic": {NEW: ROW}})
    with model_data.applied(overlay):
        site = _site(tmp_path, _source("temperature=1"))

    # The whole bundled row is replaced.
    assert _effects(site) == {"sampling_parameters": "breaks"}
    assert "thinking_type" in site["not_checked"]


@pytest.mark.usefixtures("snapshot_review_day")
def test_second_sdk_needs_only_a_shape_and_rows(tmp_path, monkeypatch):
    shape = {
        "module": "acme",
        "callable": "chat.send",
        "model_arg": "model",
        "provider": "openai",
        "api": "chat",
    }
    monkeypatch.setattr(python, "SDK_SHAPES", (*python.SDK_SHAPES, shape))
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


# The CLI on the day the rows were reviewed: `--ci` blocks them once they are old.
_AT_TODAY = (
    "import datetime, runpy\n"
    "from llm_preflight import clock\n"
    f"clock.today_utc = lambda: datetime.date.fromisoformat('{TODAY}')\n"
    "runpy.run_module('llm_preflight', run_name='__main__')"
)


def _cli(tmp_path, *args):
    return subprocess.run(
        [sys.executable, "-c", _AT_TODAY, "--no-env-file", *args],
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


@pytest.mark.parametrize(
    "source",
    [
        (
            "from app import client\n"
            "client.messages.create(model=m, max_tokens=9, temperature=0)\n"
        ),
        "import anthropic\nclient.messages.create(model=m, temperature=0)\n",
        _source("thinking=cfg, tool_choice={'type': 'any'}", model=OLD),
    ],
    ids=["no import", "unreadable model", "unreadable combination"],
)
def test_fail_on_call_sites_ignores_unreadable_and_unchecked_calls(tmp_path, source):
    project = _project(tmp_path, source)

    result = _cli(tmp_path, "--audit-source", project, "--ci", "--fail-on-call-sites")

    assert result.returncode == 0
    assert "1 needs review" in result.stdout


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


# A call that is not read in full is never `ok`.

MODEL = "'claude-sonnet-5-6'"
CALL = f"client.messages.create(model={MODEL}, max_tokens=9, messages=[])"
STREAM = f"client.messages.stream(model={MODEL}, max_tokens=9, messages=[])"


def _judged(tmp_path, body):
    """The one call of `body`, with CALL, STREAM and MODEL filled in."""
    for name, code in (("CALL", CALL), ("STREAM", STREAM), ("MODEL", MODEL)):
        body = body.replace(name, code)
    return _site(tmp_path, f"import anthropic\n{body}\n")


UNFOLLOWED = {
    "list comprehension": "rs = [CALL for p in ps]\nprint(rs[0].content[0].text)",
    "returned comprehension": "def f(ps):\n    return [CALL for p in ps]",
    "gather": (
        "async def f(ps):\n    rs = await asyncio.gather(*(CALL for p in ps))\n"
        "    return [r.content[0].text for r in rs]"
    ),
    "dict comprehension": "d = {p: CALL for p in ps}",
    "model_dump": "r = CALL\nprint(r.model_dump()['content'][0]['text'])",
    "content pop": "r = CALL\nprint(r.content.pop(0).text)",
    "content slice": "r = CALL\nprint(r.content[:1])",
    "content alias passed on": "r = CALL\nblocks = r.content\nshow(blocks)",
    "iteration without a type check": "r = CALL\nprint([b.text for b in r.content])",
    "stream snapshot": (
        "with STREAM as s:\n    print(s.current_message_snapshot.content[0].text)"
    ),
    "class attribute": "class A:\n    r = CALL",
}


@pytest.mark.parametrize("body", UNFOLLOWED.values(), ids=list(UNFOLLOWED))
def test_a_response_the_reader_cannot_follow_is_not_checked(tmp_path, body):
    site = _judged(tmp_path, body)

    assert (site["result"], site["not_checked"]) == ("needs_review", ["response"])


FIRST_BLOCK = {
    "walrus": "print((r := CALL).content[0].text)",
    "loop reads above the call": (
        "r = None\nfor p in ps:\n    if r:\n        print(r.content[0].text)\n"
        "    r = CALL"
    ),
    "content alias": "r = CALL\nblocks = r.content\nprint(blocks[0].text)",
}


@pytest.mark.parametrize("body", FIRST_BLOCK.values(), ids=list(FIRST_BLOCK))
def test_a_first_block_read_is_found_however_it_is_written(tmp_path, body):
    assert _effects(_judged(tmp_path, body)) == {"first_block_read": "may_break"}


SAFE = {
    "discarded": "CALL",
    "other fields": "r = CALL\nif r.stop_reason == 'end_turn':\n    print(r.usage)",
    "last block": "r = CALL\nprint(r.content[-1].text)",
    "loop by type": (
        "r = CALL\nfor b in r.content:\n    if b.type == 'text':\n        print(b.text)"
    ),
    "loop by class": (
        "r = CALL\nprint([b.text for b in r.content if isinstance(b, TextBlock)])"
    ),
    "text stream": "with STREAM as s:\n    for t in s.text_stream:\n        print(t)",
}


@pytest.mark.parametrize("body", SAFE.values(), ids=list(SAFE))
def test_a_safe_use_of_a_response_stays_ok(tmp_path, body):
    assert _judged(tmp_path, body)["result"] == "ok"


@pytest.mark.parametrize(
    ("argument", "field"),
    [
        ("thinking={'type': 'adaptive', **extra}", "thinking"),
        ("messages=[{'role': 'user', **m}]", "messages"),
    ],
)
def test_a_spread_that_can_replace_a_key_is_not_checked(tmp_path, argument, field):
    site = _judged(tmp_path, f"client.messages.create(model=MODEL, {argument})")

    assert (site["result"], site["not_checked"]) == ("needs_review", [field])


def test_a_spread_in_bound_kwargs_never_breaks(tmp_path):
    body = (
        "kw = {'model': MODEL, 'temperature': 0, **extra}\nclient.messages.create(**kw)"
    )

    assert "breaks" not in _effects(_judged(tmp_path, body)).values()


SECOND_NAME = {
    "removed through an alias": ("'temperature': 0", "a = kw\na.pop('temperature')"),
    "added through an alias": ("", "a = kw\na['temperature'] = 0"),
    "stored in a container": ("", "box = [kw]\nbox[0]['temperature'] = 0"),
    "stored on an object": ("", "self.kw = kw"),
}


@pytest.mark.parametrize(
    ("entry", "change"), SECOND_NAME.values(), ids=list(SECOND_NAME)
)
def test_a_change_through_a_second_name_is_seen(tmp_path, entry, change):
    body = f"kw = {{'model': MODEL, {entry}}}\n{change}\nclient.messages.create(**kw)"
    site = _judged(tmp_path, body)

    assert site["result"] == "needs_review"
    assert "**kwargs" in site["not_checked"]


@pytest.mark.parametrize(
    "rebinding",
    [
        "from cfg import t",
        "import t",
        "from cfg import *",
        "def t():\n    pass",
        "class t:\n    pass",
        "try:\n    pass\nexcept Exception as t:\n    pass",
        "match x:\n    case t:\n        pass",
    ],
)
def test_every_binding_form_counts(tmp_path, rebinding):
    body = f"t = 0\n{rebinding}\nclient.messages.create(model=MODEL, temperature=t)"
    site = _judged(tmp_path, body)

    assert (site["result"], site["not_checked"]) == ("needs_review", ["temperature"])


@pytest.mark.parametrize(
    "use", ["print(kw)", "if kw:\n    pass", "print(kw['model'])", "b = kw.copy()"]
)
def test_looking_at_bound_kwargs_keeps_them_read(tmp_path, use):
    body = (
        f"kw = {{'model': MODEL, 'temperature': 0}}\n{use}\n"
        "client.messages.create(**kw)"
    )

    assert _judged(tmp_path, body)["result"] == "still_breaks"


@pytest.mark.parametrize(
    "arguments",
    [
        "extra_body={'temperature': 0}",
        "temperature=1, extra_body={'temperature': 0}",
    ],
)
def test_a_literal_extra_body_is_read_as_the_request(tmp_path, arguments):
    site = _judged(tmp_path, f"client.messages.create(model=MODEL, {arguments})")

    assert _effects(site) == {"sampling_parameters": "breaks"}


@pytest.mark.parametrize("body", ["extra_body=body", "extra_body={**body}"])
def test_an_unread_extra_body_is_not_checked(tmp_path, body):
    site = _judged(tmp_path, f"client.messages.create(model=MODEL, {body})")

    assert (site["result"], site["not_checked"]) == ("needs_review", ["extra_body"])


# The exit line states the code the process returns, and why.


@pytest.fixture
def exit_lines(tmp_path, monkeypatch, capsys):
    """In process with a pinned day: a stale row would add to the exit line."""

    def run(source):
        project = _project(tmp_path, source)
        argv = ["llm-preflight", "--no-env-file", "--audit-source", project]
        monkeypatch.setattr(sys, "argv", [*argv, "--ci", "--fail-on-call-sites"])
        monkeypatch.setattr("llm_preflight.clock.today_utc", lambda: TODAY)
        with pytest.raises(SystemExit) as stopped:
            cli.main()
        out = capsys.readouterr().out
        return stopped.value.code, [
            x for x in out.splitlines() if x.startswith("Exit ")
        ]

    return run


def test_a_breaking_call_gives_one_exit_line(exit_lines):
    assert exit_lines(_source("temperature=0")) == (
        1,
        ["Exit 1 (--fail-on-call-sites): 1 call still breaks."],
    )


def test_a_retired_model_is_the_stated_cause_of_its_exit(exit_lines):
    source = _source(model="claude-opus-4-1-20250805")

    assert exit_lines(source) == (
        1,
        ["Exit 1 (--ci): a referenced model is retired."],
    )


def test_both_causes_share_the_exit_line(exit_lines):
    source = _source("temperature=0", model="claude-sonnet-4-5-20250929")

    assert exit_lines(source) == (
        1,
        [
            (
                "Exit 1 (--ci): a referenced model is retired; "
                "1 call still breaks (--fail-on-call-sites)."
            )
        ],
    )


DELTAS = "        if e.type == 'content_block_delta':\n            print(e.delta.text)"
STREAMED_DIRECTLY = (
    "def f():\n    for e in client.messages.create(model=MODEL, messages=[], "
    f"stream=True):\n{DELTAS}"
)
STREAMED_BY_NAME = (
    "def f():\n    st = client.messages.create(model=MODEL, messages=[], stream=True)\n"
    f"    for e in st:\n{DELTAS}"
)
STREAMED_IN_WITH = f"def f():\n    with STREAM as s:\n     for e in s:\n{DELTAS}"


@pytest.mark.parametrize(
    "body",
    [STREAMED_DIRECTLY, STREAMED_BY_NAME, STREAMED_IN_WITH],
    ids=["create", "bound name", "stream manager"],
)
def test_iterating_a_stream_of_events_is_not_checked(tmp_path, body):
    site = _judged(tmp_path, body)

    assert (site["result"], site["not_checked"]) == ("needs_review", ["response"])


ADDED_LATER = {
    "item": (
        "thinking",
        (
            "th = {}\nth['type'] = 'enabled'\n"
            "client.messages.create(model=MODEL, thinking=th)"
        ),
    ),
    "conditional item": (
        "tool_choice",
        (
            "tc = dict()\nif x:\n    tc['type'] = 'any'\n"
            "client.messages.create(model=MODEL, tool_choice=tc)"
        ),
    ),
    "update": (
        "thinking",
        (
            "th = {'budget_tokens': 2000}\nth.update(type='enabled')\n"
            "client.messages.create(model=MODEL, thinking=th)"
        ),
    ),
}


@pytest.mark.parametrize(("field", "body"), ADDED_LATER.values(), ids=list(ADDED_LATER))
def test_a_key_added_after_the_literal_is_not_checked(tmp_path, field, body):
    site = _judged(tmp_path, body)

    assert (site["result"], site["not_checked"]) == ("needs_review", [field])


@pytest.mark.usefixtures("snapshot_review_day")
def test_a_key_added_later_is_seen_by_a_together_rule_too(tmp_path):
    rule = {
        "match": "arguments_together",
        "arguments": ["options.a", "options.b"],
        "message": "m",
        "fix": "f",
    }
    row = {
        "as_of": "2026-12-23",
        "both": {"accepts": False, "source_url": "https://example.com/both"},
    }
    overlay = _overlay(
        tmp_path,
        call_rules={"anthropic": {"messages": {"both": rule}}},
        behaviours={"anthropic": {NEW: row}},
    )
    body = (
        "o = {}\no['a'] = 1\no['b'] = 2\nclient.messages.create(model=MODEL, options=o)"
    )
    with model_data.applied(overlay):
        site = _judged(tmp_path, body)

    assert "options" in site["not_checked"]


def _looped(role, body):
    return (
        f"h = [{{'role': '{role}', 'content': 'x'}}]\nfor m in h:\n    {body}\n"
        "client.messages.create(model=MODEL, messages=h)"
    )


@pytest.mark.parametrize("role", ["assistant", "user"])
@pytest.mark.parametrize(
    "body",
    [
        "m['role'] = other",
        "m.update(role=other)",
        "change(m)",
        "keep.append(m)",
        "m['content'].append(other)",
    ],
)
def test_a_loop_that_can_change_the_items_leaves_the_list_unread(tmp_path, role, body):
    site = _judged(tmp_path, _looped(role, body))

    assert site["result"] == "needs_review"
    assert site["not_checked"] == ["messages"]


@pytest.mark.parametrize("body", ["print(m)", "if m['role'] == 'user':\n        pass"])
def test_a_loop_that_only_looks_keeps_the_list_read(tmp_path, body):
    assert _judged(tmp_path, _looped("assistant", body))["result"] == "still_breaks"


def test_a_loop_over_its_own_name_ends(tmp_path):
    body = "h = []\nfor h in h:\n    for m in h:\n        for h in m:\n            pass"

    assert _judged(tmp_path, f"{body}\nCALL")["result"] == "ok"


def test_a_long_chain_of_loops_does_not_crash_the_audit(tmp_path):
    chain = "".join(f"for a{i + 1} in a{i}:\n    pass\n" for i in range(3000))

    assert _judged(tmp_path, f"a0 = []\n{chain}CALL")["result"] == "ok"


# The provider's own way of continuing a paused turn replays `response.content`.
PAUSE_TURN = """
response = client.messages.create(
    model="claude-opus-5-6",
    max_tokens=4096,
    tools=[{"type": "web_search_20250305", "name": "web_search"}],
    messages=[{"role": "user", "content": "Search for latest AI news"}],
)

if response.stop_reason == "pause_turn":
    messages = [
        {"role": "user", "content": "Search for latest AI news"},
        {"role": "assistant", "content": response.content},
    ]
    continuation = client.messages.create(
        model="claude-opus-5-6",
        max_tokens=4096,
        messages=messages,
        tools=[{"type": "web_search_20250305", "name": "web_search"}],
    )
"""


def test_continuing_a_paused_turn_never_breaks(tmp_path):
    sites = _audit(tmp_path, f"import anthropic\n{PAUSE_TURN}")["call_sites"]

    continuation = max(sites, key=lambda site: site["line"])
    assert _effects(continuation) == {"assistant_prefill": "may_break"}
    assert continuation["not_checked"] == ["messages"]
    assert continuation["result"] == "needs_review"


def _last_turn(content, before=""):
    messages = f"[{{'role': 'assistant', 'content': {content}}}]"
    return before + _source(messages=messages)


@pytest.mark.parametrize(
    ("content", "before"),
    [
        ("'{'", ""),
        ("f'id: {n}'", ""),
        ("prefix", "prefix = '{'\n"),
        ("[{'type': 'text', 'text': '{'}]", ""),
        ("[dict(type='text', text=start)]", ""),
    ],
)
def test_a_written_out_last_assistant_turn_breaks(tmp_path, content, before):
    site = _site(tmp_path, _last_turn(content, before))

    assert _effects(site) == {"assistant_prefill": "breaks"}


@pytest.mark.parametrize(
    "content",
    [
        "[]",
        "[block]",
        "[{'type': 'tool_use', 'id': 'a', 'name': 'n', 'input': {}}]",
        "[{'type': 'text', 'text': 'a'}, *rest]",
    ],
)
def test_a_last_assistant_turn_that_may_be_a_replay_is_not_checked(tmp_path, content):
    site = _site(tmp_path, _last_turn(content))

    assert (_effects(site), site["not_checked"]) == ({}, ["messages"])


@pytest.mark.parametrize(
    ("content", "before"),
    [
        ("blocks", "blocks = [{'type': 'text', 'text': 'a'}]\nblocks.clear()\n"),
        ("[block]", "block = {'type': 'text'}\nblock['type'] = other\n"),
    ],
)
def test_a_last_assistant_turn_changed_later_is_not_checked(tmp_path, content, before):
    site = _site(tmp_path, _last_turn(content, before))

    assert (_effects(site), site["not_checked"]) == ({}, ["messages"])


@pytest.mark.parametrize(
    "extra",
    [
        "thinking={'type': 'between_tools'}, tools=tools",
        "thinking={'type': 'between_tools'}, **options",
        "thinking={'type': 'between_tools'}, extra_body=body",
    ],
)
def test_between_tools_with_tools_can_still_start_with_thinking(tmp_path, extra):
    source = _source(extra, "claude-sonnet-5-5", after="print(r.content[0].text)\n")

    assert _effects(_site(tmp_path, source)) == {"first_block_read": "may_break"}


TOOL_INPUT = "print(r.content[0].input)\n"


@pytest.mark.parametrize("choice", ["{'type': 'any'}", "{'type': 'tool', 'name': 'n'}"])
@pytest.mark.parametrize(
    ("model", "thinking"),
    [
        ("claude-opus-5", ""),
        ("claude-sonnet-5", ""),
        ("claude-haiku-5-5", "thinking={'type': 'adaptive'}, "),
        ("claude-fable-5", ""),
    ],
)
def test_an_accepted_forced_tool_choice_starts_with_the_call(
    tmp_path, model, thinking, choice
):
    source = _source(f"{thinking}tool_choice={choice}", model, after=TOOL_INPUT)

    assert _effects(_site(tmp_path, source)) == {}


@pytest.mark.parametrize(
    ("extra", "model"),
    [
        ("tool_choice={'type': 'auto'}", "claude-opus-5"),
        ("tool_choice=choice", "claude-opus-5"),
        ("tool_choice={'type': 'any'}", NEW),
        ("tool_choice={'type': 'any'}, thinking=cfg", "claude-opus-5"),
        (
            "tool_choice={'type': 'any'}, thinking={'type': 'enabled'}",
            "claude-opus-4-6",
        ),
    ],
)
def test_other_tool_choices_leave_the_first_block_read_reported(tmp_path, extra, model):
    source = _source(extra, model, after=TOOL_INPUT)

    assert "first_block_read" in _effects(_site(tmp_path, source))


def test_the_parsed_output_of_a_reply_reads_no_block(tmp_path):
    body = "r = client.messages.parse(model=MODEL, messages=[])\nprint(r.parsed_output)"

    assert _judged(tmp_path, body)["result"] == "ok"


@pytest.mark.parametrize("signs", [1500, 1501])
def test_a_deeply_negated_argument_does_not_crash_the_audit(tmp_path, signs):
    body = f"client.messages.create(model=MODEL, temperature={'-' * signs}1)"

    assert "sampling_parameters" in _effects(_judged(tmp_path, body))


@pytest.mark.parametrize("role", ["assistant", "user"])
def test_merging_into_a_loop_item_leaves_the_list_unread(tmp_path, role):
    site = _judged(tmp_path, _looped(role, "m |= {'role': other}"))

    assert (site["result"], site["not_checked"]) == ("needs_review", ["messages"])


# Guards on what is printed and on when a finding may say `breaks`.


def test_an_unlisted_model_name_is_never_printed(tmp_path):
    name = "claude-internal-codename"

    audit = _audit(tmp_path, _source(model=name))

    (site,) = audit["call_sites"]
    assert (site["model"], site["target_model"]) == (None, None)
    assert site["target_reason"] == "no behaviour row for this model"
    assert name not in json.dumps(audit["call_sites"])


def test_a_changed_nested_value_never_breaks(tmp_path):
    site = _judged(
        tmp_path,
        "thinking = {'type': 'enabled', 'budget_tokens': 2000}\n"
        "thinking['budget_tokens'] = 3000\n"
        "client.messages.create(model=MODEL, thinking=thinking)",
    )

    assert _effects(site) == {"thinking_type": "may_break"}


def test_changed_arguments_sent_together_never_break(tmp_path):
    site = _judged(
        tmp_path,
        "kw = {'temperature': 1, 'top_p': 0.99}\nclean(kw)\n"
        f"client.messages.create(model={OLD!r}, **kw)",
    )

    assert _effects(site)["temperature_with_top_p"] == "may_break"


def test_a_retiring_model_without_a_replacement_is_not_judged(tmp_path, monkeypatch):
    row = {
        "status": "deprecated",
        "retirement_date": "2027-06-01",
        "as_of": "2026-12-20",
        "source_url": "https://example.test/deprecations",
    }
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", {("anthropic", NEW): row})

    site = _site(tmp_path, _source("temperature=0"))

    assert (site["result"], site["findings"]) == ("needs_review", [])
    assert site["target_model"] is None
    assert site["target_reason"] == (
        "retired or retiring with no single replacement named"
    )


def test_a_change_inside_a_function_reaches_the_outer_name(tmp_path):
    site = _judged(
        tmp_path,
        "t = 0\n"
        "def tune():\n    global t\n    t = 1\n"
        "client.messages.create(model=MODEL, temperature=t)",
    )

    assert _effects(site) == {"sampling_parameters": "may_break"}


def test_a_block_other_than_the_first_or_last_is_not_followed(tmp_path):
    site = _judged(tmp_path, "r = CALL\nprint(r.content[1].text)")

    assert (site["result"], site["not_checked"]) == ("needs_review", ["response"])


# A module constant that another scanned file changes.

CALLER = (
    "import anthropic\nMODEL = 'claude-sonnet-5-6'\nTEMP = 0\nKW = {'temperature': 0}\n"
)
ASKS = {
    "model": "model=MODEL, temperature=0",
    "number": "model='claude-sonnet-5-6', temperature=TEMP",
    "dict": "model='claude-sonnet-5-6', **KW",
}


def _caller(arguments):
    return f"{CALLER}def ask():\n    client.messages.create({arguments})\n"


def _results(tmp_path, files):
    """Each call's result, by path, after writing the files."""
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    audit = audit_source(tmp_path, today=TODAY)
    return {site["path"]: site["result"] for site in audit["call_sites"]}


@pytest.mark.parametrize(
    ("kind", "change"),
    [
        ("model", "import app\napp.MODEL = 'x'\n"),
        ("number", "import app\napp.TEMP = 1\n"),
        ("dict", "import app\napp.KW = {}\n"),
        ("number", "import app\napp.TEMP += 1\n"),
        ("number", "import app\ndel app.TEMP\n"),
        ("number", "import app\napp.TEMP: int = 1\n"),
        ("number", "import app\nfor app.TEMP in values:\n    pass\n"),
        ("number", "import app\nsetattr(app, 'TEMP', 1)\n"),
        ("number", "import app\ndelattr(app, 'TEMP')\n"),
        ("number", "import app\nsetattr(app, name, 1)\n"),
        ("number", "import app\nbuiltins.setattr(app, 'TEMP', 1)\n"),
        ("number", "import app as settings\nsettings.TEMP = 1\n"),
        ("number", "from . import app\napp.TEMP = 1\n"),
        ("number", "from pkg import app\napp.TEMP = 1\n"),
        ("number", "from app import *\nimport app\napp.TEMP = 1\n"),
        (
            "number",
            "import importlib\nimportlib.import_module('app').TEMP = 1\n",
        ),
        (
            "number",
            (
                "from importlib import import_module\n"
                "settings = import_module('app')\nsettings.TEMP = 1\n"
            ),
        ),
        ("number", "import sys\nsys.modules['app'].TEMP = 1\n"),
        ("number", "import app\nsettings = app\nsettings.TEMP = 1\n"),
        ("number", "import app\nsettings: object = app\nsettings.TEMP = 1\n"),
        ("number", "import app\nif (settings := app):\n    settings.TEMP = 1\n"),
        ("number", "def patch():\n    import app\n    app.TEMP = 1\n"),
        ("dict", "import app\napp.KW['temperature'] = 1\n"),
        ("dict", "import app\napp.KW.update(temperature=1)\n"),
        ("dict", "import app\ntune(app.KW)\n"),
        ("dict", "import app\np = {**app.KW}\n"),
        ("dict", "from app import KW\nKW['temperature'] = 1\n"),
        ("dict", "from app import KW as options\ntune(options)\n"),
        ("dict", "from app import *\nKW['temperature'] = 1\n"),
        ("dict", "from app import KW\nKW |= {'temperature': 1}\n"),
    ],
)
def test_a_constant_another_file_changes_never_breaks(tmp_path, kind, change):
    files = {"app.py": _caller(ASKS[kind]), "other.py": change}

    assert _results(tmp_path, files) == {"app.py": "needs_review"}


@pytest.mark.parametrize(
    "change",
    [
        "import a.app\na.app.TEMP = 1\n",
        "import a.app as settings\nsettings.TEMP = 1\n",
        "from a import app\napp.TEMP = 1\n",
        "from a.app import *\nimport a\na.app.TEMP = 1\n",
    ],
    ids=["plain", "as", "from", "star"],
)
def test_a_change_drops_only_the_module_it_names(tmp_path, change):
    files = {
        "a/app.py": _caller(ASKS["number"]),
        "b/app.py": _caller(ASKS["number"]),
        "other.py": change,
    }

    assert _results(tmp_path, files) == {
        "a/app.py": "needs_review",
        "b/app.py": "still_breaks",
    }


def test_a_name_two_files_share_drops_both(tmp_path):
    files = {
        "a/app.py": _caller(ASKS["number"]),
        "b/app.py": _caller(ASKS["number"]),
        "other.py": "import app\napp.TEMP = 1\n",
    }

    assert set(_results(tmp_path, files).values()) == {"needs_review"}


@pytest.mark.parametrize(
    "other",
    [
        "import app\nprint(app.MODEL, app.TEMP, app.KW)\n",
        "import app\nnames = [app.MODEL, app.TEMP]\nsend(app.MODEL, app.TEMP)\n",
        "from app import MODEL, TEMP\nMODEL = 'x'\nTEMP += 1\n",
        "from app import KW\nKW = {}\n",
        "import app\nargs.MODEL = args.TEMP = args.KW = 1\n",
        "import app\nself.TEMP = 1\nother.KW = {}\n",
        "import app\nsetattr(other, 'TEMP', 1)\n",
        "import app\nsetattr(app, 'OTHER', 1)\n",
        "import app\nmonkeypatch.setattr(app, 'TEMP', 1)\n",
        "from elsewhere import app\nTEMP = 1\n",
        "from app import KW\nprint(KW)\nclient.messages.create(**KW)\n",
    ],
)
def test_a_constant_no_file_changes_still_breaks(tmp_path, other):
    files = {f"{kind}/app.py": _caller(ASKS[kind]) for kind in ASKS}
    files["other.py"] = other

    results = _results(tmp_path, files)

    # A `**KW` call in the other file itself cannot be read, so it needs review.
    assert results.pop("other.py", "needs_review") == "needs_review"
    assert set(results.values()) == {"still_breaks"}


def test_a_module_level_call_keeps_its_verdict(tmp_path):
    files = {
        "app.py": f"{CALLER}client.messages.create({ASKS['number']})\n",
        "other.py": "import app\napp.TEMP = 1\n",
    }

    assert _results(tmp_path, files) == {"app.py": "still_breaks"}


@pytest.mark.parametrize(
    ("package", "change"),
    [
        ("pkg", "import pkg\npkg.TEMP = 1\n"),
        ("pkg", "from pkg import sub\nimport pkg\npkg.TEMP = 1\n"),
        ("pkg", "from . import TEMP, pkg\npkg.TEMP = 1\n"),
        ("", "import project\nproject.TEMP = 1\n"),
    ],
    ids=["import", "beside a submodule", "relative", "scan root"],
)
def test_a_constant_of_a_package_init_can_be_changed(tmp_path, package, change):
    root = tmp_path / "project"
    name = f"{package}/__init__.py".lstrip("/")
    files = {name: _caller(ASKS["number"]), "other.py": change}

    assert _results(root, files) == {name: "needs_review"}


def test_a_dict_of_the_scan_root_package_can_be_held(tmp_path):
    files = {
        "__init__.py": _caller(ASKS["dict"]),
        "other.py": "from . import KW\ntune(KW)\n",
    }

    assert _results(tmp_path, files) == {"__init__.py": "needs_review"}


def test_a_package_can_change_its_own_submodule(tmp_path):
    files = {
        "pkg/app.py": _caller(ASKS["number"]),
        "pkg/__init__.py": "from . import app\napp.TEMP = 1\n",
    }

    assert _results(tmp_path, files) == {"pkg/app.py": "needs_review"}


def test_a_changing_file_that_does_not_parse_is_only_counted(tmp_path):
    (tmp_path / "app.py").write_text(_caller(ASKS["number"]))
    (tmp_path / "other.py").write_text("import app\napp.TEMP = 1\nif\n")

    audit = audit_source(tmp_path, today=TODAY)

    assert audit["call_summary"]["still_breaks"] == 1


def test_calls_keep_their_order_when_a_file_is_read_again(tmp_path):
    files = {
        "app.py": _caller(ASKS["number"]),
        "a.py": _caller(ASKS["model"]),
        "z.py": _caller(ASKS["dict"]),
        "other.py": "import app\napp.TEMP = 1\n",
    }

    assert list(_results(tmp_path, files).items()) == [
        ("a.py", "still_breaks"),
        ("app.py", "needs_review"),
        ("z.py", "still_breaks"),
    ]


def test_fail_on_call_sites_passes_a_constant_another_file_changes(tmp_path):
    project = _project(tmp_path, _caller(ASKS["model"]))
    (tmp_path / "project" / "other.py").write_text("import app\napp.MODEL = 'x'\n")

    result = _cli(tmp_path, "--audit-source", project, "--ci", "--fail-on-call-sites")

    assert result.returncode == 0
    assert "1 needs review" in result.stdout


@pytest.mark.parametrize(
    "change",
    [
        "from elsewhere import app\napp.TEMP = 1\n",
        "from elsewhere import app\nfor k, v in items:\n    setattr(app, k, v)\n",
        "import elsewhere.app\nelsewhere.app.TEMP = 1\n",
        (
            "from importlib import import_module\n"
            "import_module('.app', 'elsewhere').TEMP = 1\n"
        ),
    ],
    ids=["from", "setattr", "plain", "relative name"],
)
def test_a_module_of_another_package_leaves_the_verdict(tmp_path, change):
    files = {"b/app.py": _caller(ASKS["number"]), "other.py": change}

    assert _results(tmp_path, files) == {"b/app.py": "still_breaks"}


@pytest.mark.parametrize(
    "arguments",
    [
        "'.app', 'pkg'",
        "'.app', package='pkg'",
        "'..app', 'pkg.sub'",
        "'.app', __package__",
    ],
    ids=["positional", "keyword", "two levels", "package built at run time"],
)
def test_a_module_looked_up_by_a_relative_name_can_be_changed(tmp_path, arguments):
    change = f"import importlib\nimportlib.import_module({arguments}).TEMP = 1\n"
    files = {"pkg/app.py": _caller(ASKS["number"]), "other.py": change}

    assert _results(tmp_path, files) == {"pkg/app.py": "needs_review"}


def test_a_file_with_an_odd_name_does_not_stop_the_audit(tmp_path):
    files = {"app.py": _caller(ASKS["number"]), "..py": "x = 1\n"}

    assert _results(tmp_path, files) == {"app.py": "still_breaks"}


# Which scanned file an import means.


def _two(tmp_path, change, *, first, second, extra=None):
    files = {
        first: _caller(ASKS["number"]),
        second: _caller(ASKS["number"]),
        **change,
        **(extra or {}),
    }
    results = _results(tmp_path, files)
    return results[first], results[second]


def test_a_module_beside_the_importer_wins(tmp_path):
    change = {"a/main.py": "import config\nconfig.TEMP = 1\n"}

    assert _two(tmp_path, change, first="a/config.py", second="b/config.py") == (
        "needs_review",
        "still_breaks",
    )


def test_a_module_at_the_root_beside_the_importer_wins(tmp_path):
    change = {"main.py": "import config\nconfig.TEMP = 1\n"}

    assert _two(tmp_path, change, first="config.py", second="b/config.py") == (
        "needs_review",
        "still_breaks",
    )


def test_an_import_from_a_package_can_mean_its_sibling_or_the_root(tmp_path):
    change = {"pkg/x.py": "import config\nconfig.TEMP = 1\n"}

    assert _two(
        tmp_path,
        change,
        first="config.py",
        second="pkg/config.py",
        extra={"pkg/__init__.py": ""},
    ) == ("needs_review", "needs_review")


def test_a_relative_name_of_an_unknown_package_drops_both(tmp_path):
    change = {
        "a/x.py": "import importlib\nimportlib.import_module('.app', name).TEMP = 1\n"
    }

    assert _two(tmp_path, change, first="a/app.py", second="b/app.py") == (
        "needs_review",
        "needs_review",
    )


@pytest.mark.parametrize(
    ("importer", "change"),
    [
        ("main.py", "from main import app\napp.TEMP = 1\n"),
        ("main.py", "import main\nmain.app.TEMP = 1\n"),
        ("main/__init__.py", "from main import app\napp.TEMP = 1\n"),
    ],
    ids=["from", "attribute", "package"],
)
def test_a_name_in_a_scanned_module_is_not_a_root_file(tmp_path, importer, change):
    files = {"app.py": _caller(ASKS["number"]), importer: "", "other.py": change}

    assert _results(tmp_path, files) == {"app.py": "still_breaks"}


def test_a_scan_inside_a_package_still_matches_its_name(tmp_path):
    root = tmp_path / "project"
    files = {
        "app.py": _caller(ASKS["number"]),
        "__init__.py": "",
        "other.py": "from project import app\napp.TEMP = 1\n",
    }

    assert _results(root, files) == {"app.py": "needs_review"}


def test_a_name_is_searched_only_in_texts_that_hold_the_module(monkeypatch):
    searched = []
    compile_ = changes.re.compile

    class Spy:
        def __init__(self, pattern):
            self.real = compile_(pattern)

        def search(self, text):
            searched.append(text)
            return self.real.search(text)

    monkeypatch.setattr(changes.re, "compile", Spy)
    spells = changes._spells("config.py", ("config",), {"TEMP"})

    assert not spells("TEMP = 1\n")
    assert spells("import config\nconfig.TEMP = 1\n")
    assert "TEMP = 1\n" not in searched


# Another file reads an item of a dict or list.

NESTED = (
    "import anthropic\n"
    "KW = {'temperature': 0, 'metadata': {'user_id': 'a'}}\n"
    "def ask():\n"
    "    client.messages.create(model='claude-sonnet-5-6', **KW)\n"
)


@pytest.mark.parametrize(
    "read",
    [
        "print(app.KW['temperature'])\n",
        "app.KW.get('temperature')\n",
        "t = app.KW['temperature']\n",
        "tune(app.KW.get('temperature', 1))\n",
        "for key in app.KW:\n    pass\n",
        "for key, value in app.KW.items():\n    pass\n",
        "names = list(app.KW.keys())\n",
        "from app import KW\nt = KW['temperature']\n",
    ],
)
def test_reading_an_item_of_a_flat_constant_keeps_the_verdict(tmp_path, read):
    files = {"app.py": _caller(ASKS["dict"]), "other.py": f"import app\n{read}"}

    assert _results(tmp_path, files) == {"app.py": "still_breaks"}


@pytest.mark.parametrize(
    "read",
    [
        "print(app.KW['metadata']['user_id'])\n",
        "if app.KW.get('metadata'):\n    pass\n",
    ],
)
def test_looking_at_a_nested_item_keeps_the_verdict(tmp_path, read):
    files = {"app.py": NESTED, "other.py": f"import app\n{read}"}

    assert _results(tmp_path, files) == {"app.py": "still_breaks"}


@pytest.mark.parametrize(
    "use",
    [
        "app.KW['metadata']['user_id'] = 'b'\n",
        "meta = app.KW['metadata']\n",
        "app.KW.get('metadata').clear()\n",
        "for value in app.KW.values():\n    value.clear()\n",
        "p = app.KW.copy()\n",
        "app.KW.pop('temperature')\n",
        "del app.KW['temperature']\n",
        "app.KW['temperature'] += 1\n",
    ],
)
def test_a_use_that_may_change_a_nested_constant_drops_it(tmp_path, use):
    files = {"app.py": NESTED, "other.py": f"import app\n{use}"}

    assert _results(tmp_path, files) == {"app.py": "needs_review"}


@pytest.mark.parametrize(
    ("constant", "use", "result"),
    [
        ("dict(temperature=0)", "x = app.KW['temperature']\n", "still_breaks"),
        ("{'temperature': ZERO}", "x = app.KW['temperature']\n", "still_breaks"),
        ("{'temperature': -0}", "x = app.KW['temperature']\n", "still_breaks"),
        ("{'temperature': 0}", "x = app.KW[:]\n", "needs_review"),
        ("{'temperature': 0, **more}", "x = app.KW['a']\n", "needs_review"),
        ("{'temperature': 0, 'stop': ['a']}", "x = app.KW['stop']\n", "needs_review"),
    ],
    ids=["dict call", "named number", "signed", "slice", "spread", "nested list"],
)
def test_an_item_read_depends_on_what_the_constant_holds(
    tmp_path, constant, use, result
):
    source = (
        f"import anthropic\nZERO = 0\nKW = {constant}\ndef ask():\n"
        "    client.messages.create(model='claude-sonnet-5-6', **KW)\n"
    )
    files = {"app.py": source, "other.py": f"import app\n{use}"}

    assert _results(tmp_path, files) == {"app.py": result}


# Reading a changed file again never adds a failure.


def _body(body, extra="temperature=0"):
    return (
        f"import anthropic\nBODY = {body}\ndef ask():\n"
        f"    client.messages.create(model={NEW!r}, {extra}, extra_body=BODY)\n"
    )


@pytest.mark.parametrize(
    "change", ["p = {**app.BODY}\n", "app.BODY = {}\n"], ids=["held", "rebound"]
)
@pytest.mark.parametrize(
    "source",
    [
        _body("{'temperature': 1}"),
        (
            "import anthropic\nKW = {'extra_body': {'temperature': 1}}\ndef ask():\n"
            f"    client.messages.create(model={NEW!r}, temperature=0, **KW)\n"
        ),
    ],
    ids=["extra_body", "spread"],
)
def test_an_unread_body_of_another_file_adds_no_failure(tmp_path, change, source):
    change = change.replace("BODY", "KW") if "KW" in source else change
    files = {"app.py": source, "other.py": f"import app\n{change}"}

    assert _results(tmp_path, files) == {"app.py": "needs_review"}


def test_a_changed_spread_may_replace_a_literal_break(tmp_path):
    source = (
        "import anthropic\nKW = {'top_k': 5}\ndef ask():\n"
        f"    client.messages.create(model={NEW!r}, temperature=0, **KW)\n"
    )
    files = {"app.py": source, "other.py": "import app\napp.KW = {}\n"}

    # `KW` is not read, so it may hold an `extra_body` (PREFL-1247).
    assert _results(tmp_path, files) == {"app.py": "needs_review"}


def test_a_call_counted_by_its_model_stays_listed(tmp_path):
    source = (
        f"MODEL = {NEW!r}\ndef ask():\n"
        "    client.messages.create(model=MODEL, temperature=0)\n"
    )
    files = {"app.py": source, "other.py": "import app\napp.MODEL = 'x'\n"}

    assert _results(tmp_path, files) == {"app.py": "needs_review"}


@pytest.mark.parametrize(
    ("importer", "packages"),
    [
        ("src/pkg/x.py", ["src/pkg/__init__.py"]),
        ("src/pkg/sub/x.py", ["src/pkg/__init__.py", "src/pkg/sub/__init__.py"]),
    ],
    ids=["package", "nested package"],
)
def test_an_import_from_a_package_can_mean_a_module_above_it(
    tmp_path, importer, packages
):
    beside = str(Path(importer).with_name("config.py"))
    files = {
        "src/config.py": _caller(ASKS["number"]),
        beside: "X = 1\n",
        **{name: "" for name in packages},
        importer: "import config\nconfig.TEMP = 1\n",
    }

    assert _results(tmp_path, files) == {"src/config.py": "needs_review"}


@pytest.mark.parametrize(
    "change", ["p = {**app.BODY}\n", "app.BODY = {}\n"], ids=["held", "rebound"]
)
def test_a_body_that_named_another_model_adds_no_failure(tmp_path, change):
    files = {
        "app.py": _body("{'model': 'claude-haiku-4-5'}"),
        "other.py": f"import app\n{change}",
    }

    assert _results(tmp_path, files) == {"app.py": "needs_review"}


# A module looked up by name and then bound to a name.

LOOKUPS = [
    "cfg = importlib.import_module('.app', __package__)\n",
    "cfg = importlib.import_module('.app', name)\n",
    "cfg: object = importlib.import_module('.app', package=__package__)\n",
    "if (cfg := importlib.import_module('.app', __package__)):\n    pass\n",
    "cfg = importlib.import_module('.app', 'pkg')\n",
    "cfg = importlib.import_module('pkg.app')\n",
    "cfg = sys.modules['pkg.app']\n",
]
LOOKUP_IDS = ["run time", "variable", "annotated", "walrus", "literal", "full", "sys"]


@pytest.mark.parametrize(
    ("use", "result"),
    [
        ("cfg.TEMP = 1\n", "needs_review"),
        ("setattr(cfg, 'TEMP', 1)\n", "needs_review"),
        ("print(cfg.TEMP)\n", "still_breaks"),
        ("tune(cfg)  # TEMP\n", "still_breaks"),
    ],
    ids=["changed", "setattr", "read", "passed on"],
)
@pytest.mark.parametrize("lookup", LOOKUPS, ids=LOOKUP_IDS)
def test_a_looked_up_module_bound_to_a_name(tmp_path, lookup, use, result):
    files = {
        "pkg/app.py": _caller(ASKS["number"]),
        "pkg/other.py": f"import importlib\nimport sys\n{lookup}{use}",
    }

    assert _results(tmp_path, files) == {"pkg/app.py": result}


@pytest.mark.parametrize(
    "lookup",
    [
        "cfg = importlib.import_module(name)\n",
        "cfg = importlib.import_module('.', __package__)\n",
        "cfg = importlib.import_module('..', 'pkg.sub')\n",
        "cfg = sys.modules[__name__]\n",
    ],
    ids=["unknown", "package itself", "parent", "own module"],
)
def test_a_lookup_that_names_no_module_leaves_the_verdict(tmp_path, lookup):
    other = f"import importlib\nimport sys\n{lookup}cfg.TEMP = 1\ntune(cfg)\n"
    files = {"pkg/app.py": _caller(ASKS["number"]), "pkg/other.py": other}

    assert _results(tmp_path, files) == {"pkg/app.py": "still_breaks"}


@pytest.mark.parametrize("top", ["", "src/"], ids=["scan root", "between"])
def test_a_module_above_the_importer_can_be_meant_beside_its_sibling(tmp_path, top):
    change = {f"{top}a/main.py": "import config\nconfig.TEMP = 1\n"}

    assert _two(
        tmp_path, change, first=f"{top}config.py", second=f"{top}a/config.py"
    ) == ("needs_review", "needs_review")


# Cases that a one-line change to the reader could otherwise break unnoticed.


def test_an_effort_that_may_change_is_not_checked_beside_disabled_thinking(tmp_path):
    body = (
        "oc = {'effort': 'high'}\ntune(oc)\n"
        "client.messages.create(model='claude-opus-5', "
        "thinking={'type': 'disabled'}, output_config=oc)"
    )

    site = _judged(tmp_path, body)

    assert (site["result"], site["findings"]) == ("needs_review", [])
    assert site["not_checked"] == ["output_config", "thinking"]


def test_a_thinking_value_that_may_change_never_breaks(tmp_path):
    body = (
        "th = {'type': 'disabled'}\ntune(th)\n"
        "client.messages.create(model='claude-opus-5', thinking=th, "
        "output_config={'effort': 'max'})"
    )

    assert _effects(_judged(tmp_path, body)) == {"thinking_type": "may_break"}


def test_a_constant_holding_a_name_that_is_local_elsewhere_is_not_read(tmp_path):
    source = (
        "import anthropic\n"
        "client = anthropic.Anthropic()\n"
        "KIND = 'enabled'\n"
        "THINKING = {'type': KIND}\n"
        "def ask():\n"
        "    KIND = 'disabled'\n"
        "    print(KIND)\n"
        f"    client.messages.create(model={NEW!r}, thinking=THINKING)\n"
    )

    site = _site(tmp_path, source)

    assert (site["findings"], site["not_checked"]) == ([], ["thinking"])


def test_a_retiring_model_without_a_replacement_judges_no_unread_call(
    tmp_path, monkeypatch
):
    row = {
        "status": "deprecated",
        "retirement_date": "2027-06-01",
        "as_of": "2026-12-20",
        "source_url": "https://example.test/deprecations",
    }
    monkeypatch.setattr(retirements, "PUBLIC_RETIREMENTS", {("anthropic", NEW): row})
    (tmp_path / "config.py").write_text(f"MODEL = {NEW!r}\n")
    source = (
        "import anthropic\ndef ask(m):\n    client.messages.create(model=m, top_k=5)\n"
    )

    site = _site(tmp_path, source)

    assert site["target_reason"].startswith("model not readable and the scan names no")


@pytest.mark.usefixtures("snapshot_review_day")
def test_an_overlay_only_model_counts_among_the_rules_every_model_shares(tmp_path):
    accepting = {
        "as_of": "2026-12-23",
        "temperature_with_top_p": {
            "accepts": True,
            "source_url": "https://example.com/params",
        },
    }
    overlay = _overlay(
        tmp_path, behaviours={"anthropic": {"claude-example-9": accepting}}
    )
    source = (
        "import anthropic\ndef ask(m):\n"
        "    client.messages.create(model=m, temperature=1, top_p=0.99)\n"
    )

    bundled = _site(tmp_path, source)
    with model_data.applied(overlay):
        overlaid = _site(tmp_path, source)

    assert "temperature_with_top_p" in _effects(bundled)
    assert "temperature_with_top_p" not in _effects(overlaid)


@pytest.mark.usefixtures("snapshot_review_day")
def test_a_budget_in_a_changed_argument_never_breaks(tmp_path):
    # Only an overlay can bound a number outside the argument that selects the rule.
    rule = {
        "match": "argument_values",
        "arguments": ["mode"],
        "message": "m",
        "fix": "f",
    }
    limits = {
        "accepted": ["on"],
        "argument": "options.budget",
        "minimum": 1024,
        "below": "max_tokens",
        "source_url": "https://example.com/limits",
    }
    row = {
        "as_of": "2026-12-23",
        "budgeted": {
            "accepts": {"mode": ["on"]},
            "limits": limits,
            "source_url": "https://example.com/budgeted",
        },
    }
    overlay = _overlay(
        tmp_path,
        call_rules={"anthropic": {"messages": {"budgeted": rule}}},
        behaviours={"anthropic": {NEW: row}},
    )
    body = (
        "o = {'budget': 500}\ntune(o)\n"
        "client.messages.create(model=MODEL, mode='on', options=o)"
    )

    with model_data.applied(overlay):
        site = _judged(tmp_path, body)

    assert _effects(site) == {"budgeted": "may_break"}


def test_a_certain_budget_limit_on_a_changed_value_never_breaks(tmp_path):
    body = (
        "th = {'type': 'enabled', 'budget_tokens': 8000}\ntune(th)\n"
        "client.messages.create(model='claude-opus-4-6', thinking=th, "
        "max_tokens=4000, messages=[])"
    )

    assert _effects(_judged(tmp_path, body)) == {"thinking_type": "may_break"}


def test_an_output_format_that_may_change_never_breaks(tmp_path):
    body = (
        "oc = {'format': {'type': 'json_schema'}}\ntune(oc)\n"
        "client.messages.create(model='claude-haiku-4-5-20251001', max_tokens=9, "
        "output_config=oc, "
        "messages=[{'role': 'assistant', 'content': '{'}])"
    )

    assert _effects(_judged(tmp_path, body)) == {"assistant_prefill": "may_break"}


@pytest.mark.parametrize(
    ("value", "result"),
    [
        ("{'temperature': 0}", "still_breaks"),
        ("{'a': {'temperature': 0}}", "needs_review"),
    ],
    ids=["flat", "nested"],
)
def test_a_loop_over_an_imported_dict_only_reads_its_items(tmp_path, value, result):
    caller = _caller("model='claude-sonnet-5-6', **KW").replace(
        "KW = {'temperature': 0}", f"KW = {value}"
    )
    files = {"app.py": caller, "other.py": "import app\nfor k in app.KW:\n    pass\n"}

    assert _results(tmp_path, files) == {"app.py": result}


def _trimmed(change):
    return (
        "h = [{'role': 'user', 'content': 'a'}, "
        "{'role': 'assistant', 'content': '{'}]\n"
        f"{change}\nclient.messages.create(model=MODEL, messages=h)"
    )


@pytest.mark.parametrize(
    "change",
    [
        "t = [*h]\nt[-1]['role'] = 'user'",
        "t = h.copy()\nt[-1]['role'] = 'user'",
        "t = h + []\nt[-1]['role'] = 'user'",
        "t = [] + h\nt[-1].update(role='user')",
        "[*h][-1]['role'] = 'user'",
        "for m in [*h]:\n    m['role'] = 'user'",
        "t = [*h]\nu = [*t]\nu[-1]['role'] = 'user'",
        "t = (*h,)\nchange(t)",
        "t = [*h]\nfor m in t:\n    m['role'] = 'user'",
        "t = [*h]\nprint(len(t))",
        "t = [*h]\nt.append({})",
        "t = h.copy()\nt[-1] = {'role': 'user'}",
        "t = h + [q]\nclient.messages.create(model='claude-sonnet-5-6', messages=t)",
        "t: list = [*h]\nt[-1]['role'] = 'user'",
        "d = {'m': [*h]}\nd['m'][-1]['role'] = 'user'",
        "t = h * 1\nt[-1]['role'] = 'user'",
        "t = 1 * h\nt[-1]['role'] = 'user'",
        "t = [*h] * 1\nt[-1]['role'] = 'user'",
        "for m in h * 1:\n    m['role'] = 'user'",
        "t = h * 1\nprint(len(t))",
        "change(h * 1)",
    ],
)
def test_a_stored_copy_is_never_a_certain_break(tmp_path, change):
    body = _trimmed(change).replace("MODEL", repr(NEW))
    sites = _audit(tmp_path, f"import anthropic\n{body}\n")["call_sites"]

    assert _effects(sites[-1]) == {"assistant_prefill": "may_break"}


@pytest.mark.parametrize(
    "change",
    [
        "client.messages.create(model=MODEL, messages=[*h, q])",
        "h2 = [*h2, q]",
        "client.messages.create(model=MODEL, messages=h * 1)",
        "client.messages.create(model=MODEL, messages=2 * h)",
        "print(h * 2)",
    ],
)
def test_a_copy_that_leaves_the_messages_alone_keeps_the_break(tmp_path, change):
    body = _trimmed(change).replace("MODEL", repr(NEW))
    sites = _audit(tmp_path, f"import anthropic\n{body}\n")["call_sites"]

    assert _effects(sites[-1]) == {"assistant_prefill": "breaks"}


@pytest.mark.parametrize(
    "change",
    [
        "t = h + [q]" + " + [q]" * 1000,  # 3.11 cannot parse 3000
        "t = h" + " * 1" * 1000,
        "t = q + h\nfor m in h:\n    print(m)\nm = h + []\nm[0] = q",
    ],
    ids=["long-concatenation", "long-repetition", "name-reused"],
)
def test_a_copy_of_any_shape_is_judged(tmp_path, change):
    site = _judged(tmp_path, _trimmed(change))

    assert site["result"] in {"still_breaks", "needs_review"}


def test_a_loop_variable_reused_for_a_copy_still_counts_as_a_change(tmp_path):
    change = "m = h + []\nm[0] = q\nfor m in h:\n    m['role'] = 'user'"

    site = _judged(tmp_path, _trimmed(change))

    assert _effects(site) == {"assistant_prefill": "may_break"}


@pytest.mark.parametrize(
    "change",
    [
        "t = [*h]\nt[-1] |= {'role': 'user'}",
        "t = h.copy()\nt[-1] |= {'role': 'user'}",
        "t = h + []\nt[-1] |= {'role': 'user'}",
        "def f():\n    global t\n    t = [*h]\nf()\nt[-1]['role'] = 'user'",
        (
            "def f():\n    t = 0\n    def g():\n        nonlocal t\n        t = [*h]\n"
            "    g()\n    t[-1]['role'] = 'user'"
        ),
    ],
    ids=["star-ior", "copy-ior", "add-ior", "global", "nonlocal"],
)
def test_a_shared_message_changed_elsewhere_is_never_a_certain_break(tmp_path, change):
    site = _judged(tmp_path, _trimmed(change))

    assert _effects(site) == {"assistant_prefill": "may_break"}


@pytest.mark.parametrize(
    "use",
    [
        "kw.update(max_tokens=5)",
        "kw.pop('temperature')",
        "kw.get('x')",
        "x = kw.pop('temperature', None)",
        "for k, v in kw.items():\n    print(k)",
        "send(kw)",
    ],
)
def test_a_copy_of_a_dict_leaves_its_break_certain(tmp_path, use):
    body = (
        "BASE = {'messages': [], 'max_tokens': 9, 'temperature': 0}\n"
        f"kw = BASE.copy()\n{use}\n"
        "client.messages.create(model='claude-sonnet-5-6', **BASE)"
    )

    site = _judged(tmp_path, body)

    assert _effects(site) == {"sampling_parameters": "breaks"}


DICT_COPIES = {
    "copy method": "BASE.copy()",
    "spread": "{**BASE}",
    "union": "BASE | {'max_tokens': 5}",
    "dict call": "dict(**BASE)",
}
SEND_BASE = "client.messages.create(model=MODEL, **BASE)"


def _based(tmp_path, body, messages=PREFILL, call=SEND_BASE):
    """The call sending `BASE`, after `body` has used it."""
    base = f"BASE = {{'messages': {messages}, 'max_tokens': 9}}"
    return _judged(tmp_path, f"{base}\n{body}\n{call}")


@pytest.mark.parametrize("copy", DICT_COPIES.values(), ids=list(DICT_COPIES))
def test_a_change_through_a_dict_copy_is_never_a_certain_break(tmp_path, copy):
    site = _based(tmp_path, f"kw = {copy}\nkw['messages'].pop()")

    assert _effects(site) == {"assistant_prefill": "may_break"}
    assert site["result"] == "needs_review"


REACHING = {
    "item assigned": "kw['messages'][-1] = turn",
    "nested item assigned": "kw['messages'][-1]['role'] = 'user'",
    "extended in place": "kw['messages'] += [turn]",
    "got then changed": "kw.get('messages').pop()",
    "popped then changed": "m = kw.pop('messages')\nm.pop()",
    "setdefault then changed": "kw.setdefault('messages', []).pop()",
    "alias": "other = kw\nother['messages'].pop()",
    "loop over an entry": "for m in kw['messages']:\n    m['role'] = 'user'",
    "handed on": "send(kw)",
    "entry handed on": "send(kw['messages'])",
    "stored": "box = [kw]",
    "annotated": "kw2: dict = BASE.copy()\nkw2['messages'].pop()",
    "changed unnamed": "BASE.copy()['messages'].pop()",
    "handed on unnamed": "send({**BASE})",
}


@pytest.mark.parametrize("use", REACHING.values(), ids=list(REACHING))
def test_a_dict_copy_that_can_reach_the_messages_is_never_a_certain_break(
    tmp_path, use
):
    site = _based(tmp_path, f"kw = BASE.copy()\n{use}")

    assert _effects(site) == {"assistant_prefill": "may_break"}


HELD = {
    "returned": "def f():\n    kw = BASE.copy()\n    return kw",
    "class": "class A:\n    kw = BASE.copy()",
    "global": "def f():\n    global kw\n    kw = BASE.copy()",
    "nested function": (
        "def f():\n    kw = BASE.copy()\n    def g():\n        kw['messages'].pop()"
    ),
    "spread before and after": "send({**BASE, 'messages': [], **BASE})",
}


@pytest.mark.parametrize("body", HELD.values(), ids=list(HELD))
def test_a_dict_copy_held_elsewhere_is_never_a_certain_break(tmp_path, body):
    site = _based(tmp_path, body)

    assert _effects(site) == {"assistant_prefill": "may_break"}


UNREACHING = {
    "other key updated": "kw.update(max_tokens=5)",
    "other key popped": "kw.pop('temperature')",
    "other key got": "kw.get('x')",
    "cleared": "kw.clear()",
    "keys": "kw.keys()",
    "entry replaced": "kw['messages'] = []",
    "entry deleted": "del kw['messages']",
    "entry printed": "print(kw['messages'])",
    "copy printed": "print(kw)",
    "keys looped": "for k in kw:\n    print(k)",
}


@pytest.mark.parametrize("use", UNREACHING.values(), ids=list(UNREACHING))
def test_a_dict_copy_that_cannot_reach_the_messages_keeps_the_break(tmp_path, use):
    site = _based(tmp_path, f"kw = BASE.copy()\n{use}")

    assert _effects(site) == {"assistant_prefill": "breaks"}


@pytest.mark.parametrize(
    "body",
    [
        "kw = {**BASE, 'messages': []}\nsend(kw)",
        "kw = BASE | {'messages': []}\nsend(kw)",
    ],
    ids=["spread", "union"],
)
def test_an_entry_a_dict_copy_writes_anew_keeps_its_break(tmp_path, body):
    site = _based(tmp_path, body)

    assert _effects(site) == {"assistant_prefill": "breaks"}


@pytest.mark.parametrize("copy", DICT_COPIES.values(), ids=list(DICT_COPIES))
def test_a_change_through_a_dict_copy_is_never_ok(tmp_path, copy):
    site = _based(tmp_path, f"kw = {copy}\nkw['messages'].append(turn)", USER)

    assert site["result"] == "needs_review"


@pytest.mark.parametrize(
    "send", ["messages=kw['messages']", "**kw"], ids=["entry", "copy"]
)
def test_sending_a_dict_copy_keeps_the_break(tmp_path, send):
    source = (
        "import anthropic\n"
        f"BASE = {{'messages': {PREFILL}}}\n"
        "kw = BASE.copy()\n"
        f"client.messages.create(model={NEW!r}, {send})\n"
        f"client.messages.create(model={NEW!r}, **BASE)\n"
    )

    sites = _audit(tmp_path, source)["call_sites"]

    assert _effects(sites[-1]) == {"assistant_prefill": "breaks"}


def test_a_change_through_a_dict_copy_reaches_an_extra_body(tmp_path):
    site = _judged(
        tmp_path,
        "X = {'thinking': {'type': 'enabled', 'budget_tokens': 2000}}\n"
        "kw = {**X}\nkw['thinking']['type'] = 'adaptive'\n"
        "client.messages.create(model=MODEL, extra_body=X)",
    )

    assert _effects(site)["thinking_type"] == "may_break"


NESTED_COPIES = {
    "union": "eb = kw['extra_body'] | {}",
    "union on the right": "eb = {} | kw['extra_body']",
    "dict call": "eb = dict(**kw['extra_body'])",
    "handed on": "send(**kw['extra_body'])",
}


@pytest.mark.parametrize("copy", NESTED_COPIES.values(), ids=list(NESTED_COPIES))
def test_a_dict_copied_out_of_a_dict_copy_is_never_a_certain_break(tmp_path, copy):
    site = _judged(
        tmp_path,
        "BASE = {'extra_body': {'thinking': "
        "{'type': 'enabled', 'budget_tokens': 2000}}}\n"
        f"kw = BASE.copy()\n{copy}\neb['thinking']['type'] = 'adaptive'\n"
        f"{SEND_BASE}",
    )

    assert _effects(site)["thinking_type"] == "may_break"


BOUND_COPIES = {
    "stored": "make = BASE.copy\nmake()['messages'].pop()",
    "handed on": "d = defaultdict(BASE.copy)\nd['x']['messages'].pop()",
    "keyword": "d = build(factory=BASE.copy)",
}


@pytest.mark.parametrize("body", BOUND_COPIES.values(), ids=list(BOUND_COPIES))
def test_a_copy_method_that_is_not_called_is_never_a_certain_break(tmp_path, body):
    site = _based(tmp_path, body)

    assert _effects(site) == {"assistant_prefill": "may_break"}


@pytest.mark.parametrize("use", ["print(BASE.copy)", "make = BASE.copy"])
def test_a_copy_method_that_cannot_reach_the_messages_keeps_the_break(tmp_path, use):
    site = _based(tmp_path, use)

    assert _effects(site) == {"assistant_prefill": "breaks"}


def test_a_change_through_a_dict_copy_reaches_a_nested_argument(tmp_path):
    site = _judged(
        tmp_path,
        "BASE = {'thinking': {'type': 'disabled'}, "
        "'output_config': {'effort': 'max'}}\n"
        "kw = BASE.copy()\nkw['output_config']['effort'] = 'low'\n"
        "client.messages.create(model='claude-opus-5', **BASE)",
    )

    assert _effects(site) == {"thinking_type": "may_break"}


@pytest.mark.parametrize("copy", ["h.copy()", "[*h]", "h + []", "h * 1"])
def test_a_returned_copy_is_never_a_certain_break(tmp_path, copy):
    change = f"def f():\n    return {copy}\nt = f()\nt[-1]['role'] = 'user'"

    site = _judged(tmp_path, _trimmed(change))

    assert _effects(site) == {"assistant_prefill": "may_break"}


@pytest.mark.parametrize(
    "use",
    [
        "for k in KW:\n    x = k * 2",
        "for k in KW:\n    x = (k + 'a') * 2",
        "x = [k * 2 for k in KW]",
        "N = 2\nx = N * 2",
    ],
    ids=["loop-item", "loop-item-joined", "comprehension-item", "number"],
)
def test_a_multiplied_number_or_text_keeps_the_break(tmp_path, use):
    body = (
        f"KW = {{'temperature': 0}}\n{use}\n"
        "client.messages.create(model='claude-sonnet-5-6', messages=[], "
        "max_tokens=9, **KW)"
    )

    site = _judged(tmp_path, body)

    assert _effects(site) == {"sampling_parameters": "breaks"}


def test_a_name_means_the_modules_beside_and_above_the_importer(tmp_path):
    files = {
        "a/b/config.py": _caller(ASKS["number"]),
        "a/config.py": _caller(ASKS["number"]),
        "c/config.py": _caller(ASKS["number"]),
        "a/b/main.py": "import config\nconfig.TEMP = 1\n",
    }

    assert _results(tmp_path, files) == {
        "a/b/config.py": "needs_review",
        "a/config.py": "needs_review",
        "c/config.py": "still_breaks",
    }


@pytest.mark.parametrize(
    "module", ["main.py", "sub/main.py"], ids=["at-the-root", "beside-the-importer"]
)
def test_a_name_in_either_scanned_module_is_not_a_root_file(tmp_path, module):
    files = {
        "app.py": _caller(ASKS["number"]),
        module: "",
        "sub/other.py": "from main import app\napp.TEMP = 1\n",
    }

    assert _results(tmp_path, files) == {"app.py": "still_breaks"}


def test_the_text_states_what_judged_a_call_only_when_review_is_all_it_needs(
    tmp_path,
):
    site = _site(tmp_path, _source("temperature=0"))
    clean = {**site, "findings": [], "not_checked": []}

    review = call_sites.text_lines({**clean, "result": "needs_review"})
    passed = call_sites.text_lines({**clean, "result": "ok"})

    assert review[1:] == [f"    Judged against {NEW} (the call's own model)"]
    assert passed[1:] == []


def test_a_change_through_a_directory_name_reads_that_package_again(tmp_path):
    # No import spells `settings`: the changing file's own directory does.
    files = {
        "app/__init__.py": "",
        "app/settings/__init__.py": _caller(ASKS["number"]),
        "app/settings/override.py": "import app\napp.settings.TEMP = 1\n",
    }

    assert _results(tmp_path, files) == {"app/settings/__init__.py": "needs_review"}


@pytest.mark.parametrize(
    ("broken", "read"),
    [("def ask(:\n", []), ("client.messages.create(\n", None)],
    ids=["no call named", "call named"],
)
def test_a_file_that_does_not_parse_matters_only_if_it_names_a_call(broken, read):
    assert python_calls(broken) == read


@pytest.mark.parametrize(
    "use", ["read = s.get_final_message", "print(s.final_message)"]
)
def test_a_stream_passed_on_without_reading_its_message_leaves_unchecked(tmp_path, use):
    source = (
        "import anthropic\ndef ask():\n"
        f"    with client.messages.stream(model={NEW!r}, max_tokens=9, "
        "messages=[]) as s:\n"
        f"        {use}\n"
    )

    assert _site(tmp_path, source)["not_checked"] == ["response"]
