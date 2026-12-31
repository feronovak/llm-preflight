import sys

import pytest
from position_helpers import TODAY, _apply, _found, _ids, _models, _read

from llm_preflight import cli
from llm_preflight.scan.audit import audit_source

_LATER_ITEMS = "models:\n  - - gpt-4\n"
_LATER_PLAIN = {
    "made-up": (_LATER_ITEMS + "    - zeta-9901\n", "- zeta-9901"),
    "o3": (_LATER_ITEMS + "    - o3\n", "- o3"),
    "quoted": (_LATER_ITEMS + '    - "zeta-9901"\n', '- "zeta-9901"'),
    "flow": (_LATER_ITEMS + "    - [a, o3]\n", "- [a, o3]"),
    "anchor": (_LATER_ITEMS + "    - &m zeta-9901\n", "- &m zeta-9901"),
    "three-levels": (
        "models:\n  - - - gpt-4\n      - zeta-9901\n",
        "- zeta-9901",
    ),
    "value-of-pair": (
        "env:\n  - name: MODEL\n    value:\n      - - gpt-4\n        - zeta-9901\n",
        "- zeta-9901",
    ),
    "outer-after": (_LATER_ITEMS + "    - b\n  - zeta-9901\n", "- b\n- zeta-9901"),
}


def _counts(report):
    models = sorted(str(item["model"]) for item in report["references"])
    return models, report["coverage"]["skipped"]


@pytest.mark.parametrize("text, items", _LATER_PLAIN.values(), ids=list(_LATER_PLAIN))
def test_a_plain_name_on_a_later_nested_item_is_counted(tmp_path, text, items):
    flat = f"models:\n- gpt-4\n{items}\n"
    expected = _counts(_found(tmp_path, "c.yaml", flat))

    assert _counts(_found(tmp_path, "c.yaml", text)) == expected


def test_a_later_nested_item_below_another_key_stays_unread(tmp_path):
    text = _LATER_ITEMS + "    - notes:\n      - zeta-9901\n"
    without = _LATER_ITEMS + "    - notes:\n"

    assert _counts(_found(tmp_path, "c.yaml", text)) == _counts(
        _found(tmp_path, "c.yaml", without)
    )


def _after(inner, later="  - o1\n", head="models:\n"):
    return head + inner + later


def _between(lines):
    """The layout with lines that hold no key between `models:` and its list."""
    return _after(lines + "  - model:\n      - zeta-1\n")


# Each list item holds a model key without a value, then the outer list goes on.
_AFTER_MODEL_ITEM = {
    "issue-example": _after("  - model:\n     - claude-2.1\n"),
    "inner-dashes-at-key": _after("  - model:\n    - claude-2.1\n"),
    "no-value": _after("  - model:\n"),
    "next-line-value": _after("  - model:\n      claude-2.1\n"),
    "column-0": "models:\n- model:\n  - claude-2.1\n- o1\n",
    "sibling-key": _after("  - model:\n      - claude-2.1\n    id: a\n"),
    "two-model-keys": _after(
        "  - model:\n      - claude-2.1\n    fallback_model:\n      - claude-2.1\n"
    ),
    "key-one-deeper": _after("  - cfg:\n    model:\n      - claude-2.1\n"),
    "nested-dashes": _after("  - - model:\n        - claude-2.1\n"),
    "three-lists": _after(
        "  - models:\n    - models:\n      - model:\n          - claude-2.1\n"
    ),
    "lone-dash": _after("  -\n    model:\n      - claude-2.1\n"),
    "comment-and-blank": _after("  - model:\n      - claude-2.1\n\n  # c\n"),
    "crlf": _after("  - model:\n      - claude-2.1\n").replace("\n", "\r\n"),
    "block-after": _after("  - model:\n      - claude-2.1\n", "  - >-\n    o1\n"),
    "two-helm-ifs": _between("  {{- if .Values.a }}\n  {{- if .Values.b }}\n"),
    "two-jinja-lines": _between("  {% if a %}\n  {% for m in b %}\n"),
    "template-over-two-lines": _between("  {{- if\n     .Values.a }}\n"),
    "jinja-comment-over-two-lines": _between("  {# see\n     below #}\n"),
    "helm-comment-over-two-lines": _between("  {{- /* see\n     below */}}\n"),
    "anchor-then-if": _between("  &a\n  {{- if .Values.a }}\n"),
    "colon-in-template": _between('  {{- if .Values.a }}\n  {{- if eq .x "a: b" }}\n'),
}


@pytest.mark.parametrize(
    "text", _AFTER_MODEL_ITEM.values(), ids=list(_AFTER_MODEL_ITEM)
)
def test_an_item_after_an_item_with_its_own_model_key_is_read(tmp_path, text):
    (tmp_path / "c.yaml").write_bytes(text.encode())
    found = audit_source(tmp_path, today=TODAY)

    assert _models(found)[-1] == (len(text.splitlines()), "o1")
    if "claude-2.1" in text:
        assert "claude-2.1" in [model for _, model in _models(found)]


_UNDER_ANOTHER_KEY = {
    "other-outer-key": _after("  - model:\n     - a\n", head="things:\n"),
    "notes-beside-model": _after("  - model:\n     - a\n    notes:\n", "      - o1\n"),
    "notes-in-later-item": _after("  - model:\n     - a\n  - notes:\n", "    - o1\n"),
    "mapping-around": _after("  notes:\n  - model:\n     - a\n"),
    "mapping-then-notes": _after(
        "  p:\n    - model:\n       - a\n    notes:\n", "      - o1\n"
    ),
    "mapping-at-dash-column": _after("  p:\n  - model:\n     - a\n  notes:\n"),
    "model-keys-outer": _after(
        "  p:\n    - model:\n       - a\n    notes:\n",
        "      - o1\n",
        head="model_keys:\n",
    ),
    "templated-mapping-around": _after(
        "  {{- if .Values.a }}\n  {{ .name }}:\n  - model:\n     - a\n"
    ),
    "templated-key-first": _after(
        "  {{ .name }}:\n    - model:\n       - a-1\n", "    - o1\n"
    ),
    "part-templated-key-first": _after(
        "  p{{ .name }}:\n    - model:\n       - a-1\n", "    - o1\n"
    ),
    "shell-variable-key-first": _after(
        "  ${NAME}:\n    - model:\n       - a-1\n", "    - o1\n"
    ),
    "explicit-key-first": _after(
        "  ? notes\n  :\n    - model:\n       - a-1\n", "    - o1\n"
    ),
    "explicit-key-at-dash-column": _after("  ? notes\n  :\n  - model:\n     - a\n"),
    "explicit-key-later": _after(
        "  a: b\n  ? notes\n  :\n    - model:\n       - a\n", "    - o1\n"
    ),
    "explicit-key-after-if": _after(
        "  {{- if a }}\n  ?\n    notes\n  :\n  - model:\n     - a\n"
    ),
    "new-key": _after("  - model:\n     - a\nnotes:\n"),
    "new-document": _after("  - model:\n     - a\n---\n"),
}


@pytest.mark.parametrize(
    "text", _UNDER_ANOTHER_KEY.values(), ids=list(_UNDER_ANOTHER_KEY)
)
def test_a_list_under_another_key_after_a_model_item_stays_unread(tmp_path, text):
    assert "o1" not in _ids(tmp_path, "c.yaml", text)


def test_a_retired_id_after_a_model_item_fails_ci(tmp_path, monkeypatch):
    text = _after("  - model:\n     - zeta-1\n")
    (tmp_path / "c.yaml").write_text(text, encoding="utf-8")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path), "--ci"]
    )

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 1


def test_fix_pr_edits_an_item_after_a_model_item_only_at_its_span(tmp_path):
    before = b"models:\r\n  - model:\r\n     - a\r\n  - o1  # o1\r\n"

    done, failed, after = _apply(tmp_path, "c.yaml", before)

    assert [len(done), failed] == [1, []]
    assert after == before.replace(b"- o1", b"- gpt-5.6-sol", 1)


@pytest.mark.parametrize(
    "build",
    [
        lambda n: "models:\n" + "  - model:\n     - a\n" * n + "  - o1\n",
        lambda n: (
            (
                "models:\n"
                + "".join(f"{' ' * i}- model:\n" for i in range(1, 60))
                + f"{' ' * 61}- a\n  - o1\n"
            )
            * (n // 60)
        ),
    ],
    ids=["many-items", "many-closed-at-once"],
)
def test_many_model_items_take_linear_time(tmp_path, assert_linear_time, build):
    assert_linear_time(lambda text: _found(tmp_path, "c.yaml", text), build, 4_000)


_TEMPLATE_LINE = {
    "expression": "models:\n  - a-1\n{{- if x }}\n  - o1\n",
    "statement": "models:\n  - a-1\n{% if x %}\n  - o1\n",
    "comment": "models:\n  - a-1\n{# note #}\n  - o1\n",
    "crlf": "models:\r\n  - a-1\r\n{{- if x }}\r\n  - o1\r\n",
    "first-under-key": "models:\n{{- if x }}\n  - a-1\n  - o1\n",
    "dashes-at-key-column": "models:\n- a-1\n{{- if x }}\n- o1\n",
    "nested-key": "a:\n  models:\n    - a-1\n{{- if x }}\n    - o1\n",
    "two-on-a-line": "models:\n  - a-1\n{{ end }} {{ if x }}\n  - o1\n",
    "trailing-comment": "models:\n  - a-1\n{{ end }} # c\n  - o1\n",
    "colon-inside": 'models:\n  - a-1\n{{ f "a: b" }}\n  - o1\n',
    "over-lines": "models:\n  - a-1\n{{ if or .a\n   .b }}\n  - o1\n",
}


@pytest.mark.parametrize("text", _TEMPLATE_LINE.values(), ids=list(_TEMPLATE_LINE))
def test_a_template_line_at_the_key_column_does_not_end_the_list(tmp_path, text):
    assert "o1" in _ids(tmp_path, "c.yaml", text)


@pytest.mark.parametrize(
    ("text", "ids"),
    [
        ("- model:\n   - a-1\n  {{- if x }}\n   - b-2\n", ["a-1", "b-2"]),
        (
            "models:\n  - model:\n      - a-1\n{{- if x }}\n      - b-2\n  - o1\n",
            ["a-1", "b-2", "o1"],
        ),
    ],
    ids=["inner-key-column", "left-of-inner-key"],
)
def test_an_inner_model_list_goes_on_past_a_template_line(tmp_path, text, ids):
    assert _ids(tmp_path, "c.yaml", text) == ids


def _other_keys():
    """A list under another key, in each layout, below a template line."""
    keys = {
        "plain": "notes:",
        "templated": "{{ .name }}:",
        "part-templated": "x-{{ .name }}:",
        "quoted-templated": '"{{ .name }}":',
        "templated-space-colon": "{{ n }} :",
        "templated-hash": "{{ n }}#b:",
        "explicit": "? notes\n  :",
        "flow-sequence": "[a, b]:",
        "flow-mapping": "{a: b}:",
    }
    for name, key in keys.items():
        yield name, f"models:\n  - a-1\n{{{{- if x }}}}\n  {key}\n  - o1\n"
        yield f"{name}-first", f"models:\n{{{{- if x }}}}\n  {key}\n  - o1\n"
        yield (
            f"{name}-at-dash-column",
            f"models:\n  - a-1\n{{{{- else }}}}\n  {key}\n  - o1\n",
        )
    yield "key-over-lines", "models:\n  - a-1\n{{ .name\n}}:\n  - o1\n"
    yield "key-over-lines-deeper", "models:\n  - a-1\n{{ .name\n   }}:\n  - o1\n"
    yield "mapping-before", "models:\n  a: b\n{{- if x }}\n  - o1\n"
    yield (
        "mapping-after-inner-list",
        "models:\n  - model:\n     - a-1\n{{- else }}\n  notes:\n  - o1\n",
    )
    yield "new-document", "models:\n  - a-1\n{{- if x }}\n---\n- o1\n"


_OTHER_AFTER_TEMPLATE = dict(_other_keys())


@pytest.mark.parametrize(
    "text", _OTHER_AFTER_TEMPLATE.values(), ids=list(_OTHER_AFTER_TEMPLATE)
)
def test_a_list_under_another_key_after_a_template_line_stays_unread(tmp_path, text):
    assert "o1" not in _ids(tmp_path, "c.yaml", text)


@pytest.mark.parametrize(
    "text",
    [
        "models:\n  - a-1\n{{/*\n  - o1\n*/}}\n",
        "models:\n  - a-1\n{#\n  - o1\n#}\n",
    ],
    ids=["expression", "comment"],
)
def test_an_item_in_a_template_comment_at_the_key_column_stays_unread(tmp_path, text):
    assert "o1" not in _ids(tmp_path, "c.yaml", text)


def test_a_retired_id_after_a_template_line_fails_ci(tmp_path, monkeypatch):
    text = "models:\n  - claude-opus-4-8\n{{- if x }}\n  - o1\n"
    (tmp_path / "c.yaml").write_text(text, encoding="utf-8")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path), "--ci"]
    )

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 1


@pytest.mark.usefixtures("retired_gpt_table")
def test_fix_pr_edits_an_item_after_a_template_line_only_at_its_span(tmp_path):
    before = b"models:\r\n  - a\r\n{{- if x }}\r\n  - gpt-gone  # gpt-gone\r\n"

    done, failed, after = _apply(tmp_path, "c.yaml", before)

    assert [len(done), failed] == [1, []]
    assert after == before.replace(b"- gpt-gone", b"- gpt-new", 1)


@pytest.mark.parametrize(
    "build",
    [
        lambda n: "models:\n" + "  - a-1\n{{ x }}\n" * n,
        lambda n: "models:\n" + "{{ a\n" + "}}{{ b\n" * n + "}}\n",
        lambda n: "models:\n" + "{{ a\n" + "}}{{ b\n" * n + "}}:\n",
        lambda n: "models:\n" + "{{ x }}" * n + "\n",
    ],
    ids=["item-and-template", "chain", "chain-to-a-key", "many-on-one-line"],
)
def test_many_template_lines_in_a_list_take_linear_time(
    tmp_path, assert_linear_time, build
):
    assert_linear_time(lambda text: _found(tmp_path, "c.yaml", text), build, 8_000)


@pytest.mark.parametrize(
    "text",
    [
        "args:\n{{- /*\n  models:\n*/}}\n  - o1\n",
        "args:\n{{- /*\n  models:\n   */}}\n{{- if x }}\n  - o1\n",
        "args:\n{#\nmodels:\nx\n#}\n- o1\n",
    ],
    ids=["closed-at-key-column", "closed-deeper", "letters-inside"],
)
def test_a_model_key_inside_a_template_ends_with_it(tmp_path, text):
    assert "o1" not in _ids(tmp_path, "c.yaml", text)


def test_a_list_goes_on_past_a_model_key_inside_a_template(tmp_path):
    text = "models:\n  - a-1\n{{/*\n  - model:\n     - b-2\n*/}}\n  - o1\n"

    assert "o1" in _ids(tmp_path, "c.yaml", text)


@pytest.mark.parametrize("opener", ["{{/*", "  {{/*"], ids=["at-key", "deeper"])
def test_a_line_of_template_letters_inside_a_comment_ends_no_list(tmp_path, opener):
    text = f"models:\n  - a-1\n{opener}\nx\n*/}}}}\n  - o1\n"

    assert "o1" in _ids(tmp_path, "c.yaml", text)


_COMMENTED_KEY = {
    "key-column": ("models:\n  - a-1\n{{- /*\nmodels:\n  - old-model\n*/}}\n  - o1\n"),
    "dash-column": (
        "models:\n  - a-1\n{{- /*\n  models:\n  - old-model\n*/}}\n  - o1\n"
    ),
    "hash-closer": "models:\n  - a-1\n{#\nmodels:\n#}\n  - o1\n",
    "deeper-closer": "models:\n  - a-1\n{{/*\nmodels:\n    */}}\n  - o1\n",
    "before-the-first-item": "models:\n{{/*\nmodels:\n*/}}\n  - o1\n",
    "two-keys": "models:\n  - a-1\n{{/*\nmodels:\nmodel:\n*/}}\n  - o1\n",
}


@pytest.mark.parametrize("text", _COMMENTED_KEY.values(), ids=list(_COMMENTED_KEY))
def test_a_model_key_inside_a_template_discards_no_open_list(tmp_path, text):
    assert "o1" in _ids(tmp_path, "c.yaml", text)


@pytest.mark.parametrize(
    "text",
    [
        "args:\n{#\n  models:\n#}\n  - o1\n",
        "tags:\n  {{/*\nmodels:\n  */}}\n- o1\n",
        "args:\n{{/*\n  models:\n    */}}\n  - o1\n",
    ],
    ids=["hash-closer", "deeper-closer", "closer-below-the-key"],
)
def test_a_model_key_inside_a_template_ends_where_the_template_does(tmp_path, text):
    assert "o1" not in _ids(tmp_path, "c.yaml", text)


@pytest.mark.parametrize(
    "text",
    [
        'model:\n  "a\n  -\n    zeta-1"\n',
        "model:\n  'a\n  &m\n    zeta-1'\n",
    ],
    ids=["dash", "anchor"],
)
def test_a_marker_inside_a_string_takes_no_value_below_it(tmp_path, text):
    found = _found(tmp_path, "c.yaml", text)

    assert _models(found) == []
    assert found["coverage"]["skipped"] == 0


@pytest.mark.parametrize(
    ("after", "expected", "skipped"),
    [
        ("  - gpt-4\n", [(3, "zeta-9901"), (4, "gpt-4")], 0),
        ("  -\n    o3\n", [(3, "zeta-9901"), (5, "o3")], 0),
        ("    default: zeta-2\n", [(3, "zeta-9901")], 1),
        ("      and more words\n", [], 1),
        ("x: 1\nmodel: o3\n", [(3, "zeta-9901"), (5, "o3")], 0),
    ],
    ids=["item", "lone-item", "mapping-entry", "goes-on", "next-key"],
)
def test_what_follows_a_word_below_a_lone_dash_is_read(
    tmp_path, after, expected, skipped
):
    text = f"models:\n  -\n    zeta-9901\n{after}"

    assert _read(tmp_path, "c.yaml", text) == expected
    assert _found(tmp_path, "c.yaml", text)["coverage"]["skipped"] == skipped


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("gpt-4", ["gpt-4"]),
        ("[gpt-4]", ["gpt-4"]),
        ("[zeta-9901, gpt-4]", ["zeta-9901", "gpt-4"]),
        ("[ o3 , o1 ]", ["o3", "o1"]),
    ],
    ids=["known", "known-list", "mixed-list", "spaced-list"],
)
@pytest.mark.parametrize("marker", ["-", "&m"])
def test_a_known_id_or_list_below_a_lone_marker_is_read_once(
    tmp_path, marker, value, expected
):
    text = f"models:\n  {marker}\n    {value}\nmodel: gpt-5\n"

    found = _found(tmp_path, "c.yaml", text)

    assert _ids(tmp_path, "c.yaml", text) == [*expected, "gpt-5"]
    assert len(found["references"]) == len(expected) + 1
    assert found["coverage"]["skipped"] == 0


@pytest.mark.parametrize("key", ["first_pass_model", "MODEL_API_KEY"])
@pytest.mark.parametrize(
    "value",
    [
        "claude-sonnet-4-latest",
        "claude-sonnet-4-0",
        "claude-3-5-sonnet-latest",
        "claude-3-opus-latest",
        "gpt-9-tune",
    ],
)
@pytest.mark.parametrize("form", ["{}", "[{}]"], ids=["plain", "list"])
def test_an_alias_below_a_marker_under_a_credential_like_key_is_reported(
    tmp_path, key, value, form
):
    text = f"{key}:\n  -\n    {form.format(value)}\n"

    assert _ids(tmp_path, "c.yaml", text) == [value]
