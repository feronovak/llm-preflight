import json
import re
import resource
import subprocess
import sys
import tracemalloc
from datetime import date

import pytest

from llm_preflight import change_plan, cli, mcp, retirement_pr
from llm_preflight.retirements import retirement_verdict
from llm_preflight.scan import yaml as yaml_reader
from llm_preflight.scan.audit import audit_source, audit_source_text
from llm_preflight.scan.formats import naming_spans, scan_positions

TODAY = date(2026, 12, 23)


def _found(tmp_path, name, text):
    (tmp_path / name).write_text(text, encoding="utf-8")
    return audit_source(tmp_path, today=TODAY)


def _models(report):
    return [(item["line"], item["model"]) for item in report["references"]]


def _read(tmp_path, name, text):
    """What the reader takes from the file, before the audit withholds names.

    The audit must report the same lines.
    """
    report = _found(tmp_path, name, text)
    read = dict.fromkeys(
        (position.line, position.value)
        for position in scan_positions(text, f".{name.rpartition('.')[2]}")
        if position.kind == "reference"
    )
    assert [item["line"] for item in report["references"]] == [n for n, _ in read]
    return list(read)


def _ids(tmp_path, name, text):
    return [value for _, value in _read(tmp_path, name, text)]


def test_unquoted_yaml_model_keys_are_found_in_any_case(tmp_path):
    report = _found(
        tmp_path,
        "c.yaml",
        "default_model: claude-3-haiku-20240307\nMODEL: claude-3-sonnet-20240229\n",
    )

    assert _models(report) == [
        (1, "claude-3-haiku-20240307"),
        (2, "claude-3-sonnet-20240229"),
    ]


def test_model_argument_of_an_unlisted_family_is_unknown_not_dropped(tmp_path):
    text = (
        'create(model="text-davinci-003")\ncreate(model="zeta-large-latest")\n'
        'create(model="mistral-large-latest")\n'
    )
    report = _found(tmp_path, "app.py", text)

    assert _read(tmp_path, "app.py", text) == [
        (1, "text-davinci-003"),
        (2, "zeta-large-latest"),
        (3, "mistral-large-latest"),
    ]
    assert report["references"][0]["retirement"]["status"] == "unknown"
    assert report["coverage"]["found"] == 3


@pytest.mark.parametrize(
    "source",
    [
        'x = os.getenv("LLM_MODEL", "zeta-7b")\n',
        'x = os.environ.get("MODEL", "zeta-7b")\n',
        'model = os.getenv("X", "zeta-7b")\n',
        'model = os.getenv("X") or "zeta-7b"\n',
        'x = cfg.get("model", "zeta-7b")\n',
        'def f(model="zeta-7b"): pass\n',
        'self.model: str = "zeta-7b" if fast else None\n',
        'body = {"model": "zeta-7b"}\n',
    ],
)
def test_python_model_positions_are_references(tmp_path, source):
    assert _read(tmp_path, "app.py", source) == [(1, "zeta-7b")]


def test_getenv_of_another_setting_is_not_a_reference(tmp_path):
    report = _found(tmp_path, "app.py", 'r = os.getenv("REGION", "us-east-1")\n')

    assert report["references"] == []
    assert report["unresolved"] == []


@pytest.mark.parametrize(
    ("name", "text", "lines"),
    [
        ("c.yaml", "models:\n  - zeta-1\n  - 'zeta-2'\n", [2, 3]),
        ("c.yml", "matrix:\n  model: [zeta-1, zeta-2]\n", [2, 2]),
        ("c.json", '{"models": ["zeta-1",\n "zeta-2"]}\n', [1, 2]),
        ("c.json", '{"a":1,"modelId":"zeta-1","b":{"model":"zeta-2"}}\n', [1, 1]),
        ("c.toml", 'models = [\n  "zeta-1",  # fast\n  "zeta-2",\n]\n', [2, 3]),
        ("c.toml", 'x = { model = "zeta-1" }\nagent.model = "zeta-2"\n', [1, 2]),
        ("c.ts", "const model = 'zeta-1';\nx({ models: [`zeta-2`] });\n", [1, 2]),
        (
            "c.js",
            'm = { model: process.env.M || "zeta-1" };\nmodel = "zeta-2";\n',
            [1, 2],
        ),
    ],
)
def test_model_lists_and_keys_in_config_and_js_are_found(tmp_path, name, text, lines):
    assert _read(tmp_path, name, text) == list(
        zip(lines, ["zeta-1", "zeta-2"], strict=False)
    )
    assert _found(tmp_path, name, text)["unresolved"] == []


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("app.py", "create(model=chosen)\n"),
        ("app.py", 'create(model=f"zeta-{size}")\n'),
        ("app.py", 'create(model_name=os.getenv("M"))\n'),
        ("c.yaml", "model: ${{ vars.MODEL }}\n"),
        ("c.yaml", "model: *default\n"),
        ("c.json", '{"model": "{{ name }}"}\n'),
        ("c.ts", "x({ model: process.env.MODEL })\n"),
    ],
)
def test_runtime_built_model_is_counted_with_its_location(tmp_path, name, text):
    report = _found(tmp_path, name, text)

    assert report["references"] == []
    assert report["unresolved"] == [{"path": name, "line": 1, "kind": "runtime_built"}]
    assert report["coverage"]["runtime_built"] == 1


def test_a_family_literal_bound_to_any_name_is_not_counted_twice(tmp_path):
    report = _found(tmp_path, "app.py", 'M = "gpt-5.4-mini"\ncreate(model=M)\n')

    assert _models(report) == [(1, "gpt-5.4-mini")]
    assert report["unresolved"] == []


@pytest.mark.parametrize(
    ("source", "model"),
    [
        ('M = "command-r-plus"\ncreate(model=M)\n', "command-r-plus"),
        # A routed ID is reported as unknown, so the reference names no model.
        ('M = "azure/command-r-plus"\ncreate(model=M)\n', None),
        ('M = "command-r-plus@20250101"\ncreate(model=M)\n', "command-r-plus"),
        (
            'def f(name="command-r-plus"):\n    create(model=name)\n',
            "command-r-plus",
        ),
    ],
)
def test_a_bundled_literal_bound_to_any_name_is_not_counted_twice(
    tmp_path, source, model
):
    report = _found(tmp_path, "app.py", source)

    assert _models(report) == [(1, model)]
    assert report["unresolved"] == []


@pytest.mark.parametrize(
    "literal",
    ['"command-r-" "plus"', '"command-r-plus@latest"', '"foo/command-r-plus"'],
)
def test_a_name_bound_to_an_unreported_bundled_literal_is_counted(tmp_path, literal):
    report = _found(tmp_path, "app.py", f"M = {literal}\ncreate(model=M)\n")

    assert report["references"] == []
    assert report["coverage"]["runtime_built"] == 1


def test_an_unreported_literal_behind_another_name_counts_as_runtime_built(tmp_path):
    report = _found(tmp_path, "app.py", 'M = "zeta-1"\ncreate(model=M)\n')

    assert report["references"] == []
    assert report["coverage"]["runtime_built"] == 1


def test_a_name_bound_to_a_model_literal_is_found_once(tmp_path):
    text = 'MODEL = "zeta-1"\ncreate(model=MODEL)\n'

    assert _read(tmp_path, "app.py", text) == [(1, "zeta-1")]
    assert _found(tmp_path, "app.py", text)["unresolved"] == []


def test_non_model_keys_are_not_references(tmp_path):
    report = _found(
        tmp_path,
        "c.json",
        '{"model_type": "bert-base", "model_dir": "out-1", "model_version": "v-2",\n'
        ' "model": "auth.user", "model": "local", "model": "weights-1.bin",\n'
        ' "model": "https://x.test/m-1", "model": "1.0.0", "modeling": "a-1"}\n',
    )

    assert report["references"] == []
    assert [(item["line"], item["kind"]) for item in report["unresolved"]] == [
        (2, "skipped")
    ] * 3 + [(3, "skipped")]


def test_secret_under_a_model_key_is_never_printed(tmp_path):
    secret = "sk-" + "a1b2" * 8  # pragma: allowlist secret
    report = _found(tmp_path, "c.yaml", f"model: {secret}\n")

    assert secret not in json.dumps(report)
    assert report["unresolved"] == []


@pytest.mark.parametrize(
    "call",
    [
        'import openai\nopenai.Completion.create(engine="text-zeta-001")\n',
        'from google import generativeai as genai\ngenai.GenerativeModel("text-zeta-001")\n',
        (
            "from vertexai.generative_models import GenerativeModel\n"
            'GenerativeModel("text-zeta-001")\n'
        ),
        (
            "from langchain.chat_models import init_chat_model\n"
            'init_chat_model("text-zeta-001")\n'
        ),
    ],
)
def test_sdk_shapes_find_a_positional_or_renamed_model_argument(tmp_path, call):
    assert _read(tmp_path, "app.py", call) == [(2, "text-zeta-001")]


def test_sdk_shape_needs_the_module_import(tmp_path):
    report = _found(tmp_path, "app.py", 'x.Completion.create(engine="text-zeta-001")\n')

    assert report["references"] == []


def test_bundled_mistral_row_is_reached_by_position(tmp_path):
    report = _found(tmp_path, "c.yaml", "model: codestral-2508\n")

    assert report["references"][0]["provider"] == "mistral"
    assert report["references"][0]["retirement"]["status"] != "unknown"


def test_bedrock_id_at_a_model_position_stays_unknown(tmp_path):
    report = _found(tmp_path, "c.yaml", "model: global.amazon.ergo-1.0\n")

    assert report["references"][0]["provider"] is None
    assert report["decision"] == "none"


def test_unparsable_python_falls_back_to_the_line_rule(tmp_path):
    text = 'print "old"\ncreate(model="zeta-1")\nmodel = load()\n'

    assert _read(tmp_path, "app.py", text) == [(2, "zeta-1")]


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_python_positions_survive_unicode_form_feed_and_crlf(tmp_path, newline):
    text = newline.join(['s = "žč"; a(model="zeta-1")', "\f", 'b(model="zeta-2")', ""])

    report = audit_source_text(tmp_path / "app.py", text, today=TODAY)

    assert [item["line"] for item in report["references"]] == [1, 3]
    assert [(p.line, p.value) for p in scan_positions(text, ".py")] == [
        (1, "zeta-1"),
        (3, "zeta-2"),
    ]


def test_unknown_counts_agree_in_coverage_and_references(tmp_path):
    report = _found(
        tmp_path,
        "c.yaml",
        "model: zeta-1\nfallback_model: zeta-2\nMODEL: gpt-5.4-mini\nx_model: local\n",
    )

    assert report["coverage"] == {
        "found": 3,
        "unknown": 3,
        "runtime_built": 0,
        "skipped": 1,
    }


@pytest.fixture
def table(monkeypatch):
    rows = {
        ("openai", "gpt-gone"): {
            "status": "deprecated",
            "retirement_date": "2026-10-01",
            "replacement": "gpt-new",
            "as_of": "2026-12-20",
            "source_url": "https://example.test/d",
        }
    }
    monkeypatch.setattr("llm_preflight.retirements.PUBLIC_RETIREMENTS", rows)


def _apply(tmp_path, name, data):
    (tmp_path / name).write_bytes(data)
    swaps, _ = retirement_pr.collect_swaps(tmp_path.resolve(), TODAY, set())
    done, failed = retirement_pr.apply_swaps(tmp_path.resolve(), swaps)
    return done, failed, (tmp_path / name).read_bytes()


@pytest.mark.usefixtures("table")
def test_fix_pr_edits_unquoted_default_model_only_at_its_span(tmp_path):
    done, failed, after = _apply(
        tmp_path,
        "c.yaml",
        b"default_model: gpt-gone  # was gpt-gone\r\nnote: gpt-gone-x\r\n",
    )

    assert [len(done), failed] == [1, []]
    assert after == b"default_model: gpt-new  # was gpt-gone\r\nnote: gpt-gone-x\r\n"


@pytest.mark.usefixtures("table")
def test_fix_pr_leaves_split_string_and_longer_id_alone(tmp_path):
    source = b'a(model="gpt-" "gone")\nb = "gpt-gone-mini"\n'

    done, failed, after = _apply(tmp_path, "app.py", source)

    assert done == []
    assert [item["reason"] for item in failed] == ["token_not_found"]
    assert after == source


@pytest.mark.usefixtures("table")
@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("c.yaml", "model: ${{ inputs.model || 'gpt-gone' }}\n"),
        ("c.yaml", "model: \"${{ inputs.model || 'gpt-gone' }}\"\n"),
        ("app.py", 'create(model=resolve("gpt-gone"))\n'),
        ("app.py", 'create(model=MODELS["gpt-gone"])\n'),
        ("c.ts", "x({model: `${m || 'gpt-gone'}`})\n"),
    ],
)
def test_family_id_inside_a_runtime_built_model_keeps_its_verdict(tmp_path, name, text):
    report = _found(tmp_path, name, text)

    assert _models(report) == [(1, "gpt-gone")]
    assert report["decision"] == "fail"
    assert report["coverage"]["runtime_built"] == 1


@pytest.mark.usefixtures("table")
def test_yaml_id_with_a_version_suffix_keeps_the_stem_and_is_not_edited(tmp_path):
    source = b"model: gpt-gone@001\n"

    done, failed, after = _apply(tmp_path, "c.yaml", source)

    assert done == []
    assert [item["model"] for item in failed] == ["gpt-gone"]
    assert after == source


def test_f_string_that_names_no_model_is_not_counted(tmp_path):
    report = _found(
        tmp_path,
        "app.py",
        '# picks a model\nlog(text=f"hi {name}")\nd = {"title": f"a {b}"}\n'
        'why = f"no {x}"\n',
    )

    assert report["unresolved"] == []


@pytest.mark.parametrize(
    "source",
    [
        'model = os.getenv("MODEL")\ncreate(model=model)\n',
        'model = os.environ["MODEL"]\ncreate(model=model)\n',
        'model = cfg["model"]\ncreate(model=model)\n',
        'def f(model=""):\n    create(model=model)\n',
        '\ncreate(model=os.getenv("MODEL", ""))\n',
        '\ncreate(model=os.getenv("MODEL", None))\n',
        '\ncreate(model=cfg.get("model", ""))\n',
        'model = os.getenv("MODEL", "")\ncreate(model=model)\n',
    ],
)
def test_model_read_at_run_time_through_a_name_is_counted(tmp_path, source):
    report = _found(tmp_path, "app.py", source)

    assert report["references"] == []
    assert [(item["line"], item["kind"]) for item in report["unresolved"]] == [
        (2, "runtime_built")
    ]


@pytest.mark.parametrize(
    "source",
    [
        'CLAUDE = "claude-3-5-sonnet-v2@latest"\ncreate(model=CLAUDE)\n',
        'M = "gpt-" "4-0314"\ncreate(model=M)\n',
    ],
)
def test_a_name_bound_to_an_unreported_family_literal_is_counted(tmp_path, source):
    report = _found(tmp_path, "app.py", source)

    assert report["references"] == []
    assert report["coverage"]["runtime_built"] == 1


@pytest.mark.parametrize("fallback", ['|| ""', "?? ''", "|| ``"])
def test_script_environment_model_with_an_empty_default_is_counted(tmp_path, fallback):
    report = _found(tmp_path, "c.ts", f"x({{ model: process.env.MODEL {fallback} }})\n")

    assert report["coverage"]["runtime_built"] == 1


@pytest.mark.parametrize(
    ("name", "piece"),
    [
        ("c.json", '"model":['),
        ("c.toml", "model=["),
        ("c.yaml", '{model: "a-1"}, '),
    ],
)
def test_unclosed_lists_and_long_flow_lines_take_linear_time(
    tmp_path, assert_linear_time, name, piece
):
    assert_linear_time(
        lambda text: audit_source_text(tmp_path / name, text, today=TODAY),
        lambda size: '{"model": 1}\n' + piece * size,
        8_000,
    )


@pytest.mark.parametrize("name", ["c.ts", "c.yaml"])
def test_a_long_run_of_spaces_in_a_mapping_takes_linear_time(
    tmp_path, assert_linear_time, name
):
    assert_linear_time(
        lambda text: audit_source_text(tmp_path / name, text, today=TODAY),
        lambda size: "model: {a: b" + " " * size + "x\n",
        80_000,
    )


@pytest.mark.parametrize(
    "model",
    [
        "azure/gpt-gone",
        "vertex_ai/gpt-gone",
        "my-org/gpt-gone",
        "azure/openai/gpt-gone",
    ],
)
@pytest.mark.usefixtures("table")
def test_an_unknown_route_prefix_gets_no_verdict_and_is_not_edited(tmp_path, model):
    source = f"default_model: {model}\n".encode()

    done, failed, after = _apply(tmp_path, "c.yaml", source)
    report = audit_source(tmp_path, today=TODAY)

    assert [done, failed, after] == [[], [], source]
    assert [item["provider"] for item in report["references"]] == [None]
    assert report["decision"] == "none"


def test_models_path_prefix_keeps_its_provider(tmp_path):
    report = _found(tmp_path, "c.yaml", "model: models/gemini-2.5-pro\n")

    assert report["references"][0]["provider"] == "gemini"


@pytest.mark.parametrize(
    "key",
    [
        "MODEL_DB_PASSWORD",
        "model_passwd",
        "MODEL_API_KEY_PROD",
        "modelApiKey",
        "MODEL_SECRETS_PROD",
        "model_token_prod",
        "MODEL_AUTH_HEADER",
        "model_credentials_prod",
        "MODEL_KEYS",
        "MODEL_PRIVATE_KEY_PEM",
        "MODEL_DBPASSWORD",
        "MODEL_DB_PASS",
        "model_passphrase",
        "MODEL_DB_PASS_PROD",
        "MODEL_KEY_PROD",
        "modelKeyProd",
        "OPENAI_MODEL_KEY_2",
        "MODEL_KEY2",
        "MODEL_KEY_ID",
        "MODEL_ACCOUNT_KEY_PROD",
        "MODEL_SIGNING_KEY_PROD",
        "MODEL_ENCRYPTION_KEY_V2",
        "MODEL_JWT",
        "MODEL_BEARER",
        "MODEL_PASSCODE",
        "MODEL_DB_CREDS",
        "MODEL_TOKEN2",
        "modelToken2",
        "MODEL_TOKENS2",
        "MODEL_PASS2",
        "MODEL_ACCESSKEY",
        "MODEL_AUTHKEY",
        "DB_PASS_MODEL",
        "PASS_MODEL",
        "first_pass_model",
        "MODEL_PW",
        "MODEL_PIN",
        "MODEL_SIGNATURE",
        "MODEL_ACCESS",
        "MODEL_SAS",
        "MODEL_COOKIE",
        "MODEL_PSW",
        "DBPASS_MODEL",
        "bypass_model",
    ],
)
@pytest.mark.parametrize(
    ("name", "template"),
    [
        ("c.yaml", "{key}: hunter2-prod\n"),
        ("c.json", '{{"{key}": "hunter2-prod"}}\n'),
        ("c.toml", '{key} = "hunter2-prod"\n'),
        ("app.py", '{key} = "hunter2-prod"\n'),
        ("app.py", 'x = os.getenv("{key}", "hunter2-prod")\n'),
        ("app.py", 'model = os.getenv("{key}", "hunter2-prod")\n'),
        ("c.ts", 'x = {{ model: process.env.{key} || "hunter2-prod" }};\n'),
    ],
)
def test_a_value_under_a_secret_key_is_never_printed(tmp_path, key, name, template):
    report = _found(tmp_path, name, template.format(key=key))

    assert "hunter2" not in json.dumps(report)


@pytest.mark.parametrize(
    "source",
    [
        'parser.add_argument("--model", default="text-davinci-003")\n',
        'parser.add_argument("-m", "--llm-model", default="text-davinci-003")\n',
        'model_name: str = Field(default="text-davinci-003")\n',
        'model: str = Field("text-davinci-003", description="x")\n',
        'def f(model: str = typer.Option("text-davinci-003", "--model")): pass\n',
        'model = models.CharField(default="text-davinci-003")\n',
    ],
)
def test_a_default_declared_through_a_call_is_found(tmp_path, source):
    assert _read(tmp_path, "app.py", source) == [(1, "text-davinci-003")]


@pytest.mark.parametrize("key", ["modelname", "LLMMODEL", "chatmodels", "modelid"])
def test_model_keys_written_as_one_word_are_read(tmp_path, key):
    assert _read(tmp_path, "c.yaml", f"{key}: zeta-1\n") == [(1, "zeta-1")]


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("c.yaml", "models:\n  fast: zeta-1\n  # note\n  slow: 'zeta-2'\nx: a-1\n"),
        ("c.yaml", "models: {fast: zeta-1, slow: 'zeta-2'}\n"),
        ("c.json", '{"models": {"fast": "zeta-1", "slow": "zeta-2"}}\n'),
        ("c.toml", 'models = { fast = "zeta-1", slow = "zeta-2" }\n'),
        ("c.toml", '[models]\nfast = "zeta-1"\nslow = "zeta-2"\n[x]\na = "b-1"\n'),
        ("app.py", 'MODELS = {"fast": "zeta-1", "slow": "zeta-2"}\n'),
        ("c.ts", 'const models = { fast: "zeta-1", slow: `zeta-2` };\n'),
    ],
)
def test_values_in_a_mapping_under_a_model_key_are_counted(tmp_path, name, text):
    report = _found(tmp_path, name, text)

    assert report["references"] == []
    assert [item["kind"] for item in report["unresolved"]] == ["skipped"] * 2


def test_a_mapping_counts_neither_descriptions_nor_reported_models_twice(tmp_path):
    text = (
        '{"model": {"type": "string", "description": "a b", "name_model": "zeta-1",\n'
        ' "fast": "gpt-5.4-mini"}}\n'
    )

    assert _read(tmp_path, "c.json", text) == [(1, "zeta-1"), (2, "gpt-5.4-mini")]
    assert _found(tmp_path, "c.json", text)["unresolved"] == []


@pytest.mark.parametrize(
    "key", ["auth_model", "token_count_model", "MODEL_KEY_PROD", "secretModel"]
)
@pytest.mark.parametrize(
    "value", ["gpt-4-0314", "codestral-2501", "CODESTRAL-2501", "MiniMax-M4"]
)
def test_a_bare_bundled_id_under_a_secret_key_is_reported(tmp_path, key, value):
    report = _found(tmp_path, "c.yaml", f"{key}: {value}\n")

    assert [item["model"] for item in report["references"]] == [value]


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("c.yaml", "model2: zeta-1\n"),
        ("c.yaml", "MODELS2:\n  - zeta-1\n"),
        ("c.json", '{"llmModel2": "zeta-1"}\n'),
        ("c.toml", 'model_name2 = "zeta-1"\n'),
        ("app.py", 'model2 = "zeta-1"\n'),
        ("c.ts", 'x({ model2: "zeta-1" });\n'),
    ],
)
def test_a_numbered_model_key_is_read(tmp_path, name, text):
    assert _ids(tmp_path, name, text) == ["zeta-1"]


@pytest.mark.parametrize(
    "key", ["auth_model", "MODEL_PASSWORD", "DB_PASS_MODEL", "MODEL_PIN"]
)
@pytest.mark.parametrize("value", ["o1-Zx9qLw7", "claude-3-haiku@20240307"])
def test_a_bare_unbundled_id_under_a_secret_key_is_not_reported(tmp_path, key, value):
    report = _found(tmp_path, "c.yaml", f"{key}: {value}\n")

    assert report["references"] == []


@pytest.mark.parametrize(
    ("name", "text", "found"),
    [
        ("c.yaml", "first_pass_model: {}\n", []),
        ("c.yaml", "auth_models: [{}]\n", []),
        ("c.yaml", "model: {{password: {}}}\n", [(1, None)]),
        ("c.yaml", "model:\n  password: {}\n", [(2, None)]),
        (".env.example", "MODEL_PASSWORD={}\n", []),
    ],
)
def test_a_dated_id_a_secret_key_reads_by_position_is_unchanged(
    tmp_path, name, text, found
):
    report = _found(tmp_path, name, text.format("claude-3-haiku@20240307"))

    assert _models(report) == found


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("c.yaml", "password: {}\n"),
        ("c.yaml", "name: MODEL_PASSWORD\nvalue: {}\n"),
        (".env.example", "PASSWORD={}\n"),
    ],
)
def test_a_dated_id_under_another_secret_key_is_reported_like_the_plain_one(
    tmp_path, name, text
):
    report = _found(tmp_path, name, text.format("claude-3-haiku@20240307"))

    assert [model for _, model in _models(report)] == ["claude-3-haiku"]


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("c.yaml", 'MODEL_PASSWORD: "o1-Zx9qLw7"\n'),  # pragma: allowlist secret
        ("c.yaml", "secret-model: o1-Zx9qLw7\n"),
        ("c.json", '{"DB_PASS_MODEL": "o1-Zx9qLw7"}\n'),  # pragma: allowlist secret
        ("app.py", 'MODEL_PASSWORD = "o1-Zx9qLw7"\n'),  # pragma: allowlist secret
        ("c.ts", "const API_KEY = `o1-Zx9qLw7`;\n"),  # pragma: allowlist secret
    ],
)
def test_what_2_32_5_printed_under_a_secret_key_is_counted_without_its_name(
    tmp_path, name, text
):
    assert _models(_found(tmp_path, name, text)) == [(1, None)]


SECRET_YAML = (
    "DB_PASS_MODEL: hunter2-Zx9q\nMODEL_PASSWORD: o1-Zx9qLw7\n"  # pragma: allowlist secret
    "MODEL_COOKIE: hunter2-a1\nMODEL_PSW: hunter2-b2\nDBPASS_MODEL: hunter2-c3\n"  # pragma: allowlist secret
    "secrets:\n  model: hunter2-d4\n"  # pragma: allowlist secret
)


@pytest.mark.parametrize(
    "arguments",
    [
        ["--audit-source", ".", "--all"],
        ["--audit-source", ".", "--json"],
        ["benchmark.json", "--change-plan", "HEAD", "--json"],
    ],
)
def test_no_cli_output_prints_a_secret_keyed_value(
    monkeypatch, tmp_path, capsys, arguments
):
    def git(*command):
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run(["git", *identity, *command], cwd=tmp_path, check=True)

    config = {"prompt": "x", "models": [{"provider": "mock", "model": "local"}]}
    (tmp_path / "benchmark.json").write_text(json.dumps(config))
    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "base")
    (tmp_path / "c.yaml").write_text(SECRET_YAML)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["llm-preflight", *arguments])

    cli.main()

    output = capsys.readouterr().out
    assert any(mark in output for mark in ("c.yaml", "Decision", "files_scanned"))
    assert "hunter2" not in output
    assert "Zx9qLw7" not in output


def test_the_mcp_audit_does_not_print_a_secret_keyed_value(tmp_path):
    (tmp_path / "c.yaml").write_text(SECRET_YAML)
    params = {"name": "audit_source", "arguments": {"all": True}}

    result = mcp._response(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
        tmp_path,
    )["result"]

    assert result["structuredContent"]["files_scanned"] == 1
    assert "hunter2" not in json.dumps(result)
    assert "Zx9qLw7" not in json.dumps(result)


BELOW_A_SECRET_KEY = [
    ("c.yaml", "client secrets:\n  model: VALUE\n"),
    ("c.yaml", "secrets:\n  model: VALUE\n"),
    ("c.yaml", "secrets:\n  prod:\n    # note\n\n    model: 'VALUE'\n"),
    ("c.yaml", "- secrets:\n    model: VALUE\n"),
    ("c.yaml", "credentials:\n- model: VALUE\n- model: VALUE\n"),
    ("c.yaml", "secrets: {model: VALUE}\n"),
    ("c.yaml", "secrets: {\n  model: VALUE\n}\n"),
    ("c.yaml", "secrets: &shared\n  models:\n    - VALUE\n"),
    ("c.json", '{"secrets": {"model": "VALUE"}}\n'),
    ("c.json", '{"auth": [{"a": {}}, {"model": "VALUE"}]}\n'),
    ("c.toml", '[secrets]\nx = [\n  [1]\n]\nmodel = "VALUE"\n'),
    ("c.toml", '[app.secrets.prod]\nmodel = "VALUE"\n'),
    ("c.toml", '[[credentials]]\nmodel = "VALUE"\n'),
    ("c.toml", 'secrets = { model = "VALUE" }\n'),
    ("c.toml", 'secrets.model = "VALUE"\n'),
    ("app.py", 'SECRETS = {"model": "VALUE"}\n'),
    ("app.py", 'x = {"auth": [{"model": "VALUE"}]}\n'),
    ("app.py", 'connect(credentials=dict(model="VALUE"))\n'),
    ("app.py", 'secrets.model = "VALUE"\n'),
    ("app.py", 'config["secrets"]["model"] = "VALUE"\n'),
    ("c.ts", 'const secrets = { a: "}", model: "VALUE" };\n'),
    ("c.ts", 'x({ auth: {\n  // }\n  model: "VALUE",\n} });\n'),
    ("c.ts", 'const secrets: Config = { model: "VALUE" };\n'),
    # More than one marked key on a line, or one that follows a closed collection.
    ("c.yaml", "app: {token: {ttl: 5}, api_keys: {model1: VALUE}}\n"),
    ("c.yaml", "- {auth: [basic], keys: {model1: VALUE}}\n"),
    ("c.yaml", "app: {\n  auth: {type: basic}, api_keys: {model1: VALUE}\n}\n"),
    (
        "c.yaml",
        "app: {\n  auth: {\n    type: basic }, api_keys: {model1: VALUE}\n}\n",
    ),
    ("c.yaml", '{"auth": {"type": "basic"}, "api_keys": {"model1": "VALUE"}}\n'),
    # TOML quoted names in a header, and the whole dotted key before `=`.
    (
        "c.toml",
        '[providers."https://api.example.com/v1".api_keys]\nmodel1 = "VALUE"\n',
    ),
    ("c.toml", '[projects."github.com/x/y".api_keys]\nmodel1 = "VALUE"\n'),
    ("c.toml", '[hosts."localhost:8080".secrets]\nmodel1 = "VALUE"\n'),
    ("c.toml", '[users."a@example.com".credentials]\nmodel1 = "VALUE"\n'),
    ("c.toml", '"api_keys".model1 = "VALUE"\n'),
    ("c.toml", 'api_keys."example.com".model1 = "VALUE"\n'),
    ("c.toml", 'secrets . model = "VALUE"\n'),
    # Overlapping blocks, and blocks that never close.
    ("c.json", '{"secrets": {"token": {"a": 1}, "model1": "VALUE"}}\n'),
    ("c.json", '{"secrets": {"model1": "VALUE"'),
    ("c.json", '{"secrets": /* x */ {"model1": "VALUE"}}\n'),
    ("c.yaml", "secrets: {\n  model1: VALUE\n"),
    ("c.ts", 'const secrets = {\n model1: "VALUE",\n'),
    ("c.yaml", "MODEL_COOKIES: VALUE\n"),
    # A `/*` that never closes is no comment, so later blocks are still seen.
    ("c.ts", 'const re = /[/*]/;\nconst secrets = { model: "VALUE" };\n'),
    # Quoted and spaced key names, and brackets that are only text.
    ("c.ts", 'x = { "client secrets": { model1: "VALUE" } };\n'),
    ("c.js", "x = { 'vault/secrets': { model1: 'VALUE' } };\n"),
    ("c.yaml", "app: {client secrets: {model1: VALUE}}\n"),
    ("c.yaml", "app: {a: b, client secrets: {model1: VALUE}}\n"),
    ("c.yaml", 'auth: {pattern: "x]}", model1: VALUE}\n'),
    ("c.yaml", "secrets: {\n  a: b # see }\n  model1: VALUE\n}\n"),
]


@pytest.mark.parametrize(("name", "template"), BELOW_A_SECRET_KEY)
def test_a_value_below_a_secret_key_is_not_printed(tmp_path, name, template):
    report = _found(tmp_path, name, template.replace("VALUE", "hunter2-Zx9q"))

    assert "hunter2" not in json.dumps(report)


@pytest.mark.parametrize(("name", "template"), BELOW_A_SECRET_KEY)
def test_a_bundled_id_below_a_secret_key_is_reported(tmp_path, name, template):
    report = _found(tmp_path, name, template.replace("VALUE", "codestral-2501"))

    assert {item["model"] for item in report["references"]} == {"codestral-2501"}


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("c.yaml", "secrets:\n  user: a\nmodel: zeta-1\n"),
        ("c.yaml", "- secrets:\n    user: a\n  model: zeta-1\n"),
        ("c.yaml", "secrets: inherit\njob:\n  model: zeta-1\n"),
        ("c.yaml", "secrets: {a: '}'}\njob:\n  model: zeta-1\n"),
        ("c.json", '{"secrets": {"a": "}"}, "model": "zeta-1"}\n'),
        ("c.toml", '[secrets]\nuser = "a"\n[app]\nmodel = "zeta-1"\n'),
        ("app.py", 'secrets = {"a": 1}\nmodel = "zeta-1"\n'),
        ("app.py", 'token = create(model="zeta-1")\n'),
        ("c.ts", 'const secrets = { a: "{" };\nx({ model: "zeta-1" });\n'),
        ("c.ts", 'const token = await create({ model: "zeta-1" });\n'),
        ("c.ts", 'switch (s) {\n case "auth": {\n  x({ model: "zeta-1" });\n }\n}\n'),
        (
            "c.ts",
            'switch (s) {\n case Step.Token: {\n  x({ model: "zeta-1" });\n }\n}\n',
        ),
        (
            "c.toml",
            '[secrets]\na = "b"\n[p."https://api.example.com/v1"]\nmodel = "zeta-1"\n',
        ),
        # A marked key or a bracket that is only text opens no block.
        ("c.yaml", 'note: "x, secrets: { y"\nmodel: zeta-1\n'),
        ("c.ts", '// secrets = {\nconst model = "zeta-1";\n'),
        ("c.yaml", "auth: {scope: 'read[all]'}\nname: 'app'\nmodel: zeta-1\n"),
    ],
)
def test_a_model_outside_a_secret_block_is_still_reported(tmp_path, name, text):
    assert _ids(tmp_path, name, text) == ["zeta-1"]


def test_a_quoted_family_string_below_a_secret_key_has_no_name(tmp_path):
    report = _found(tmp_path, "c.yaml", 'secrets:\n  model: "o1-Zx9qLw7"\n')

    assert _models(report) == [(2, None)]


@pytest.mark.parametrize(
    ("name", "build", "size"),
    [
        ("c.ts", lambda n: "model " + "a: b " * n, 20_000),
        ("c.yaml", lambda n: "model: a\nx" + " " * n + "y\n", 100_000),
        ("c.ts", lambda n: "model\n" + "/* " * n, 40_000),
        ("c.json", lambda n: '{"model": 1}\n' + "/* " * n, 40_000),
        ("c.toml", lambda n: "model\n" + ".=" * n, 20_000),
        ("c.yaml", lambda n: "- " * n + "x y\n", 20_000),
        ("c.yaml", lambda n: "model: {" + "!: " * n + "}\n", 20_000),
        ("c.yaml", lambda n: "env:\n" + "- name: MODEL\n" * n, 10_000),
        ("c.yaml", lambda n: "k: gpt-4\n" + "-a" * n + " x\n", 20_000),
        ("c.yaml", lambda n: "k: gpt-4\n" + "-!" * n + " x\n", 20_000),
        ("c.yaml", lambda n: "a: {" + "name: MODEL, value: x, " * n + "}\n", 3_000),
        ("c.yaml", lambda n: "r: {" + "a: [gpt-4], " * n + "}\n", 3_000),
        ("c.yaml", lambda n: "r: {" + 'a: "gpt-4", ' * n + "}\n", 3_000),
        ("c.yaml", lambda n: "r: {" + "a: $x, " * n + "b: gpt-4}\n", 40_000),
        (".env.example", lambda n: "A=" + "a" * n + " " * n + "x\n", 100_000),
        ("c.yaml", lambda n: "k: " + "{{ " * n + "\n", 20_000),
        ("c.yaml", lambda n: "k: " + "{%" * n + "\n", 30_000),
        ("c.yaml", lambda n: "k: " + "{#" * n + "\n", 30_000),
        ("c.yaml", lambda n: "k" + ":a" * n + "\n", 40_000),
        ("c.ts", lambda n: "model: a ||\n" * n, 10_000),
        ("c.ts", lambda n: "model: (" * n, 10_000),
        ("c.ts", lambda n: 'model: x || "' + '\\" model: x || ' * n, 5_000),
        ("a.yaml", lambda n: "model: gpt-4o\nz: 1\nk: a" + " " * n + "# c\n", 20_000),
        ("a.yaml", lambda n: "model: gpt-4o\nz: 1\nk: a" + " " * n + '"\n', 20_000),
        ("a.yaml", lambda n: "model: gpt-4o\nz: 1\nk: a" + "\t" * n + ",\n", 20_000),
        ("c.yaml", lambda n: "models: [" + "{a: b}, " * n + "\n", 4_000),
        ("c.ts", lambda n: "model: " + "f(a(" * n + "\n", 10_000),
        ("c.ts", lambda n: "model: " + "a && " * n + "\n", 10_000),
        (".env.example", lambda n: "MODELS=" + "a-1," * n + "\n", 10_000),
    ],
    ids=[
        "script-colons",
        "yaml-spaces",
        "script-comments",
        "json-comments",
        "dots",
        "yaml-dashes",
        "yaml-tags",
        "yaml-env-names",
        "yaml-inner-dashes",
        "yaml-inner-tags",
        "yaml-flow-pairs",
        "yaml-flow-lists",
        "yaml-flow-quoted",
        "yaml-flow-variables",
        "env-long-value",
        "yaml-open-expressions",
        "yaml-open-statements",
        "yaml-open-template-comments",
        "yaml-colons-in-a-key",
        "script-or",
        "script-parens",
        "script-escapes",
        "yaml-spaces-comment",
        "yaml-spaces-quote",
        "yaml-tabs-comma",
        "yaml-list-of-mappings",
        "script-nested-calls",
        "script-and",
        "env-long-list",
    ],
)
def test_hostile_input_takes_linear_time(
    tmp_path, assert_linear_time, name, build, size
):
    assert_linear_time(lambda text: _found(tmp_path, name, text), build, size)


@pytest.mark.parametrize(
    "text",
    [
        "r: {\n  default_model: codestral-2501,\n  x: 1\n}\n",
        "r: {\n  default_model: codestral-2501}\n",
        "r: [\n  {name: a,\n   model: codestral-2501}]\n",
        "r: {a: b,\n\n  # note\n  default_model: codestral-2501, x: 1}\n",
        "r: {\n  model:\n    codestral-2501}\n",
        "models: {\n  # note\n  fast: a-1, # note\n  other: zeta-9901 # x\n  ,x: 1}\n",
    ],
)
def test_yaml_flow_mapping_over_lines_finds_retired_id(tmp_path, text):
    report = _found(tmp_path, "c.yaml", text)

    if "other:" in text:  # an entry below a model key is counted, not named
        assert [item["line"] for item in report["unresolved"]] == [3, 4]
    else:
        assert [item["model"] for item in report["references"]] == ["codestral-2501"]
        assert report["decision"] == "fail"


def test_a_comma_after_a_closed_yaml_flow_stays_in_a_block_value(tmp_path):
    text = "a: {\n  b: 1\n}\nnote: it's [1\nmodel: zeta-1,zeta-2\n"

    report = _found(tmp_path, "c.yaml", text)

    assert [item["kind"] for item in report["unresolved"]] == ["skipped"]


@pytest.mark.parametrize(
    "text",
    [
        'const models = [\n  // primary\n  "codestral-2501",\n];\n',
        'const models = [\n  "a-1", // old\n  /* next */ "codestral-2501"\n];\n',
        'const models = ["codestral-2501" /* keep */];\n',
        'const models = [ // list\n  "codestral-2501" // last\n];\n',
        '/* keep */ model: "codestral-2501",\n',
        '  /* a */ /* b */ model: "codestral-2501",\n',
        'x({ model: /* prod */ "codestral-2501" });\n',
        '/* note\n * more\n */ const model = "codestral-2501";\n',
        'x({\n  model:\n    "codestral-2501",\n});\n',
        'const model = // why\n  "codestral-2501";\n',
    ],
)
def test_script_list_and_object_skip_comments(tmp_path, text):
    assert "codestral-2501" in [
        item["model"] for item in _found(tmp_path, "c.ts", text)["references"]
    ]


@pytest.mark.parametrize(
    "text",
    [
        'const models = {\n  // primary\n  fast: "zeta-1",\n  slow: "zeta-2",\n};\n',
        'const models = { fast: "zeta-1", // old\n  slow: /* n */ "zeta-2" };\n',
        'const models = { fast /* x */: "zeta-1" /* y */, slow: "zeta-2" };\n',
    ],
)
def test_entries_of_a_commented_script_object_are_counted(tmp_path, text):
    report = _found(tmp_path, "c.ts", text)

    assert [item["kind"] for item in report["unresolved"]] == ["skipped"] * 2


@pytest.mark.parametrize(
    "text",
    [
        '// model: "codestral-2501-x1"\n',
        '/* model: "codestral-2501-x1" */\n',
        ' * model: "codestral-2501-x1"\n',
        'const models = [\n  // "codestral-2501-x1",\n  "a-1",\n];\n',
        'const models = [\n  /* "codestral-2501-x1", */\n  "a-1",\n];\n',
    ],
)
def test_a_commented_out_script_model_is_not_reported(tmp_path, text):
    lines = [p.value for p in scan_positions(text, ".ts")]

    assert "codestral-2501-x1" not in lines


@pytest.mark.parametrize(
    "text",
    [
        "model:\n  codestral-2501\n",
        "- model:\n    # note\n\n    codestral-2501\n",
        'model:\n  "codestral-2501"\n',
        "model: &m\n  codestral-2501\n",
        "models:\n  [codestral-2501]\n",
    ],
)
def test_a_yaml_value_on_the_line_after_its_key_is_found(tmp_path, text):
    assert _ids(tmp_path, "c.yaml", text) == ["codestral-2501"]


@pytest.mark.parametrize(
    "text",
    [
        "models:\n  zeta-9901:\n    x: 1\n",
        "model:\n  name: a-1\n  zeta-9901\n",
        "model:\nzeta-9901\n",
    ],
)
def test_a_later_yaml_line_is_not_read_as_the_value(tmp_path, text):
    assert "zeta-9901" not in _ids(tmp_path, "c.yaml", text)


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("c.yaml", "first_pass_model: zeta-hidden\n"),
        ("c.json", '{"first_pass_model": "zeta-hidden"}\n'),
        ("c.toml", 'auth_model = "zeta-hidden"\n'),
        ("app.py", 'secretModel = "zeta-hidden"\n'),  # pragma: allowlist secret
        ("c.ts", 'x({ first_pass_model: "zeta-hidden" });\n'),
        ("c.yaml", "models:\n  first_pass: zeta-hidden\n"),
        ("c.yaml", "models:\n  virtual_keys: zeta-hidden\n"),
        ("c.yaml", "models: {cache_key: zeta-hidden}\n"),
        ("c.json", '{"models": {"cache_key": "zeta-hidden"}}\n'),
    ],
)
def test_unknown_model_under_secret_key_is_skipped(tmp_path, name, text):
    report = _found(tmp_path, name, text)

    assert report["references"] == []
    assert [item["kind"] for item in report["unresolved"]] == ["skipped"]
    assert "zeta-hidden" not in json.dumps(report)


def test_a_model_built_at_run_time_under_a_secret_key_is_counted(tmp_path):
    report = _found(tmp_path, "c.yaml", "auth_model: ${NAME}\n")

    assert report["coverage"]["runtime_built"] == 1


@pytest.fixture
def gemini_table(monkeypatch):
    rows = {
        ("gemini", "gemini-gone"): {
            "status": "deprecated",
            "retirement_date": "2026-10-01",
            "replacement": "gemini-new",
            "as_of": "2026-12-20",
            "source_url": "https://example.test/d",
        }
    }
    monkeypatch.setattr("llm_preflight.retirements.PUBLIC_RETIREMENTS", rows)


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("c.json", '{"model": "gemini/gemini-gone"}\n'),
        ("app.py", 'completion("gemini/gemini-gone")\n'),
        ("c.yaml", "model: gemini/gemini-gone\n"),
    ],
    ids=["key", "plain-argument", "yaml"],
)
@pytest.mark.usefixtures("gemini_table")
def test_gemini_route_gets_the_gemini_verdict(tmp_path, name, text):
    report = _found(tmp_path, name, text)

    assert [
        (item["model"], item["provider"], item["retirement"]["status"])
        for item in report["references"]
    ] == [("gemini/gemini-gone", "gemini", "retired")]


@pytest.mark.usefixtures("gemini_table")
def test_gemini_route_swap_keeps_prefix(tmp_path):
    done, failed, after = _apply(tmp_path, "c.yaml", b"model: gemini/gemini-gone\n")

    assert [len(done), failed] == [1, []]
    assert after == b"model: gemini/gemini-new\n"


@pytest.mark.usefixtures("gemini_table")
def test_vertex_route_stays_unknown(tmp_path):
    report = _found(tmp_path, "c.yaml", "model: vertex_ai/gemini-gone\n")

    assert [item["provider"] for item in report["references"]] == [None]
    assert report["decision"] == "none"


FLOW_LAYOUT = "r: {\n  default_model: codestral-2501,\n}\n"


def test_cli_ci_fails_on_a_retired_id_in_a_multi_line_flow(
    monkeypatch, tmp_path, capsys
):
    (tmp_path / "c.yaml").write_text(FLOW_LAYOUT)
    argv = ["llm-preflight", "--audit-source", str(tmp_path), "--ci"]
    monkeypatch.setattr(sys, "argv", argv)

    with pytest.raises(SystemExit) as stopped:
        cli.main()

    assert stopped.value.code == 1
    assert "codestral-2501" in capsys.readouterr().out


def test_mcp_audit_finds_a_retired_id_in_a_multi_line_flow(tmp_path):
    (tmp_path / "c.yaml").write_text(FLOW_LAYOUT)
    params = {"name": "audit_source", "arguments": {"all": True}}

    result = mcp._response(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
        tmp_path,
    )["result"]

    assert "codestral-2501" in json.dumps(result["structuredContent"])


@pytest.mark.parametrize(
    ("name", "build", "size"),
    [
        ("c.yaml", lambda n: "a: {\n" + "  model: zeta-1, x: [\n" * n, 4_000),
        ("c.yaml", lambda n: "model:\n" * n, 20_000),
        ("c.ts", lambda n: "model: [ /* c */ " * n, 4_000),
        ("c.ts", lambda n: "model: [ /*\n" * n, 4_000),
        ("c.ts", lambda n: "model: //\n" * n, 10_000),
        ("c.ts", lambda n: "/* c */ " * n + 'model: "a-1"\n', 20_000),
        ("c.ts", lambda n: "model: {a: b" + " /* c */" * n, 20_000),
    ],
    ids=[
        "open-flows",
        "empty-keys",
        "list-comments",
        "open-comments",
        "line-comments",
        "one-line-comments",
        "object-comments",
    ],
)
def test_comment_and_flow_layouts_take_linear_time(
    tmp_path, assert_linear_time, name, build, size
):
    assert_linear_time(lambda text: _found(tmp_path, name, text), build, size)


def test_an_api_key_variable_name_in_a_model_list_is_not_counted(tmp_path):
    text = 'MODELS = [{"api_key_env": "OPENAI_API_KEY", "key_file": "a b"}]\n'  # pragma: allowlist secret

    assert _found(tmp_path, "app.py", text)["unresolved"] == []


@pytest.mark.parametrize(
    "text",
    [
        "r: {a: b, model:\n  codestral-2501}\n",
        "r: {\n  model:\n  codestral-2501\n}\n",
        "r: {\n  models:\n  [\n   codestral-2501, a-1],\n}\n",
        'r: {\n  "model":\n# note\n"codestral-2501"}\n',
    ],
)
def test_a_flow_value_on_a_line_not_indented_past_its_key_is_found(tmp_path, text):
    assert "codestral-2501" in _ids(tmp_path, "c.yaml", text)


@pytest.mark.parametrize(
    "text",
    [
        'const model = process.env.MODEL ||\n  "codestral-2501";\n',
        'const model = process.env.MODEL\n  ?? "codestral-2501";\n',
        'const model = process.env.MODEL || /* d */ "codestral-2501";\n',
        'const model = process.env.MODEL /* e */ || // d\n  "codestral-2501";\n',
    ],
)
def test_an_environment_default_after_a_break_or_comment_is_found(tmp_path, text):
    assert _ids(tmp_path, "c.ts", text) == ["codestral-2501"]


@pytest.mark.parametrize(
    ("name", "build", "size"),
    [
        ("c.ts", lambda n: "model: /*\n" * n, 40_000),
        ("c.ts", lambda n: "model: /*\n" * n + "*/\n", 40_000),
        ("c.yaml", lambda n: "model:\n  a" + " " * n + "x\n", 60_000),
    ],
    ids=["unclosed-comments", "far-close", "spaces-on-the-next-line"],
)
def test_long_comments_and_next_lines_take_linear_time(
    tmp_path, assert_linear_time, name, build, size
):
    assert_linear_time(lambda text: _found(tmp_path, name, text), build, size)


@pytest.mark.parametrize(
    "text",
    [
        "r: {\n  model:\n    codestral-2501, x: 1\n}\n",
        "r: {model:\n    codestral-2501, x: 1}\n",
        "r: {model:\n  codestral-2501}\n",
        "r: {model:\n    &m codestral-2501, x: 1}\n",
    ],
)
def test_a_flow_value_on_its_own_line_may_have_entries_behind_it(tmp_path, text):
    assert _ids(tmp_path, "c.yaml", text) == ["codestral-2501"]


@pytest.mark.parametrize(
    "text",
    [
        'r: {model:\n    "a,b": zeta-9901}\n',
        "r: {model:\n    name: a-1, x: zeta-9901}\n",
    ],
)
def test_an_entry_on_the_line_after_a_key_is_not_its_value(tmp_path, text):
    assert "zeta-9901" not in _ids(tmp_path, "c.yaml", text)


def _keys_in_one_comment(size):
    return "model: /*\n" * size


@pytest.mark.parametrize(
    "build",
    [
        lambda n: _keys_in_one_comment(n) + "*/ [" + '"a-1", ' * n + "]\n",
        lambda n: _keys_in_one_comment(n) + "*/ {" + 'a: "a-1", ' * n + "}\n",
        lambda n: 'model: ["a-1", /*\n' * n + "*/ " + '"a-1", ' * n + "]\n",
        lambda n: "model = process.env.M /*\n" * n + '*/ || "a-' + "1" * 16 * n + '"\n',
        lambda n: _keys_in_one_comment(n) + "*/ " + "/* */ " * 4 * n + '"a-1"\n',
        lambda n: _keys_in_one_comment(n) + "*/\n" + "// c\n" * 4 * n + '"a-1"\n',
    ],
    ids=["list", "object", "open-lists", "env-default", "comments", "comment-lines"],
)
def test_keys_that_share_what_follows_a_comment_take_linear_time(
    tmp_path, assert_linear_time, build
):
    assert_linear_time(lambda text: _found(tmp_path, "c.ts", text), build, 1_000)


def test_a_value_shared_by_two_keys_takes_the_reading_key_verdict(tmp_path):
    text = 'auth_model: /*\nmodel: /*\n*/ ["zeta-1"]\n'

    assert _ids(tmp_path, "c.ts", text) == ["zeta-1"]


@pytest.mark.parametrize(
    "text",
    [
        "--- {\n  model: codestral-2501,\n}\n",
        "--- [\n  {model: codestral-2501}]\n",
        "--- !t {\n  model: codestral-2501, x: 1}\n",
        'r: {\n  note: "a\n  }",\n  model: codestral-2501, x: 1\n}\n',
        "r: {note: 'it''s\n  ]} # not', model:\n  codestral-2501, x: 1}\n",
        'r: {note: "a\n\n  b \\" }\n  c", model:\n  codestral-2501}\n',
    ],
)
def test_a_flow_after_a_document_mark_or_a_long_string_is_read(tmp_path, text):
    assert _ids(tmp_path, "c.yaml", text) == ["codestral-2501"]


@pytest.mark.parametrize(
    "text",
    [
        'r: {note: "a\n  model: codestral-2501\n  b"}\n',
        "r: {note: 'a,\n  model: codestral-2501,\n  b'}\n",
    ],
)
def test_a_key_in_the_text_of_a_long_yaml_string_is_named(tmp_path, text):
    # No line is left unread because a string looks open.
    assert _ids(tmp_path, "c.yaml", text) == ["codestral-2501"]


@pytest.mark.parametrize(
    "text",
    [
        'r: {note: "never closed,\n  model: codestral-2501}\n',
        "note: it's\nmodel: codestral-2501\n",
        "note: 'open in a block\nmodel: codestral-2501\n",
    ],
)
def test_a_stray_quote_hides_no_later_model(tmp_path, text):
    assert "codestral-2501" in _ids(tmp_path, "c.yaml", text)


def test_a_skipped_reading_does_not_hide_a_reference_to_the_same_value(tmp_path):
    assert _ids(tmp_path, "app.py", 'auth_model = model = "zeta-1"\n') == ["zeta-1"]


@pytest.mark.parametrize(
    "text",
    [
        'prompt: "Answer as JSON: {"\nmodel: codestral-2501\nstop: "}"\n',
        "prefix: 'Error: ['\nmodel: codestral-2501\nsuffix: ']'\n",
        '- "a: [,"\n- model: codestral-2501\n- "]"\n',
        '"a: {": 1\nmodel: codestral-2501\nb: "}"\n',
        'note: "use: [,\n  "\nmodel: codestral-2501\nstop: "]"\n',
        'note: "a\n  b: {,\n  "\nmodel: codestral-2501\nstop: "}"\n',
        "note:\n  'a: [\n  '\nmodel: codestral-2501\nstop: ']'\n",
        "r: {a: it's, b: 'x\n  }', model: codestral-2501, c: 1}\n",
        "r: {a: it's ': {', model: codestral-2501, c: 1}\n",
        # A `#` in a string after a key with an apostrophe.
        "it's: [w, '\" #: ']\nmodel: codestral-2501\n",
        # The text of a block string and the further lines of a plain value.
        "k:\n  - |\n    [\"a: [\nmodel: codestral-2501\nstop: '\"]'\n",
        "k: see\n  - 'the {\nmodel: codestral-2501\n",
        "k: {a: w|:'}\nmodel: codestral-2501\nb: \"'}\"\n",
    ],
)
def test_brackets_and_quotes_inside_a_yaml_string_hide_no_model(tmp_path, text):
    assert _ids(tmp_path, "c.yaml", text) == ["codestral-2501"]


FLOW_UNDER_LLM = "llm: {\n  model: codestral-2501,\n  x: 1\n}\n"


@pytest.mark.parametrize(
    "text",
    [
        "display name: demo\n" + FLOW_UNDER_LLM,
        (
            "steps:\n  - step name: a\n    llm: {\n      model: codestral-2501,\n"
            "      x: 1\n    }\n"
        ),
        "%YAML 1.2\n---\n" + FLOW_UNDER_LLM,
        "{{- if .Values.on }}\n" + FLOW_UNDER_LLM + "{{- end }}\n",
        (
            "spec:\n  {{- if .Values.on }}\n  llm: {\n    model: codestral-2501,\n"
            "    x: 1\n  }\n  {{- end }}\n"
        ),
        (
            "spec:\n  <% if on %>\n  llm: {\n    model: codestral-2501,\n"
            "    x: 1\n  }\n  <% end %>\n"
        ),
    ],
    ids=[
        "spaced-key",
        "spaced-key-in-an-item",
        "directive",
        "template",
        "indented-template",
        "other-template",
    ],
)
def test_a_line_that_is_no_plain_entry_hides_no_later_flow(tmp_path, text):
    assert _ids(tmp_path, "c.yaml", text) == ["codestral-2501"]


@pytest.mark.parametrize(
    "line",
    [
        '  ALLOWED_HOSTS: {{ join "," .Values.hosts }}',
        '  {{- range splitList "," .Values.hosts }}',
        '  {{- if hasPrefix "[" .Values.hosts }}',
        "  ALLOWED_HOSTS: {{ hosts | join(',') }}",
        "  {% for h in hosts.split(',') %}",
    ],
    ids=["join", "range", "prefix", "jinja-filter", "jinja-statement"],
)
@pytest.mark.parametrize(
    "model", ["gpt-4-32k", "codestral-2501", "claude-3-opus-20240229"]
)
def test_quotes_in_a_template_action_hide_no_later_model(tmp_path, line, model):
    text = f"data:\n{line}\n  DEFAULT_MODEL: {model}\n  A: \"info\"\n  B: 'x'\n"

    assert _ids(tmp_path, "c.yaml", text) == [model]


@pytest.mark.parametrize("piece", ["{{ ", "{% ", "{# "])
def test_unclosed_template_actions_take_linear_time(
    tmp_path, assert_linear_time, piece
):
    assert_linear_time(
        lambda text: _found(tmp_path, "c.yaml", text),
        lambda size: "model: x\nk: " + piece * size + "\n",
        20_000,
    )


@pytest.mark.parametrize(
    "text",
    [
        (
            'data:\n  HOSTS: {{ join ","\n    .Values.hosts }}\n'
            '  DEFAULT_MODEL: codestral-2501\n  A: "info"\n'
        ),
        '{{- /*\n it is, "x\n*/}}\nmodel: "codestral-2501"\n',
        "{% set a = join(',',\n  b) %}\nmodel: codestral-2501\nname: 'demo'\n",
        (
            "{# don't change, 'main' or 'dev', 'x #}\nmodel: codestral-2501\n"
            "name: 'demo'\n"
        ),
        "{#\n don't, 'x\n#}\nllm: {\n  model: codestral-2501,\n  x: 'y'\n}\n",
        # The length of a shell variable opens no Jinja comment.
        "a: {b: '${#', c: d}\nmodel: codestral-2501\ne: 'x #}'\n",
    ],
    ids=[
        "action",
        "comment",
        "jinja-statement",
        "jinja-comment",
        "flow-below",
        "shell-length",
    ],
)
def test_a_template_span_hides_no_later_model(tmp_path, text):
    assert _ids(tmp_path, "c.yaml", text) == ["codestral-2501"]


_BACKSLASH = "\\"


def _user_seconds():
    """CPU time in this process's own code, without the kernel's.

    Only the large input faults in fresh pages, and under memory pressure the
    kernel's time for them grows until linear code looks quadratic.
    """
    return resource.getrusage(resource.RUSAGE_SELF).ru_utime


@pytest.mark.parametrize(
    ("suffix", "build", "size"),
    [
        (".js", lambda n: "=/[" * n, 20_000),
        (".js", lambda n: (_BACKSLASH + "`") * n, 20_000),
        (".js", lambda n: (_BACKSLASH + '"') * n, 20_000),
        (".js", lambda n: (_BACKSLASH + "'") * n, 20_000),
        (".js", lambda n: "`${" * n + "}" * n + "x" * (5 * n), 20_000),
        (".py", lambda n: "p = {" + '"gpt-4": "é", ' * n + "}", 30_000),
        (".py", lambda n: "model (\n" + (_BACKSLASH + "`") * n, 20_000),
        (".yaml", lambda n: "p: {" + '"gpt-4": 1, ' * n + "}", 20_000),
        (".yaml", lambda n: " " * (5 * n) + '"gpt-4" ' * (n // 4), 20_000),
        (".yaml", lambda n: "${{ " * n + '\na: "gpt-4"', 20_000),
        (".json", lambda n: (_BACKSLASH + '"') * n, 20_000),
        (".toml", lambda n: (_BACKSLASH + '"') * n, 20_000),
        (".toml", lambda n: '"gpt-4".' * n + "a = 1", 10_000),
        (
            ".js",
            lambda n: (
                "(" * n + "[" + '"gpt-4",' * n + '"b"]' + ")" * n + ".includes(m)"
            ),
            4_000,
        ),
        (
            ".yaml",
            lambda n: "a: ${{ " + "(" * n + "'gpt-4'" + ")" * n + " }}",
            20_000,
        ),
    ],
    ids=[
        "script-regex-class",
        "script-backticks",
        "script-quotes",
        "script-single-quotes",
        "script-templates",
        "python-one-line",
        "python-unparsed",
        "yaml-one-line",
        "yaml-indent",
        "yaml-expressions",
        "json-quotes",
        "toml-quotes",
        "toml-dotted",
        "script-list-parens",
        "yaml-expression-parens",
    ],
)
def test_naming_hostile_input_takes_linear_time(
    assert_linear_time, suffix, build, size
):
    def run(text):
        spans = [match.span() for match in re.finditer("gpt-4", text)]
        naming_spans(text, suffix, spans or [(0, 1)])

    assert_linear_time(run, build, size, clock=_user_seconds)


def _named(text, suffix):
    """(all family references, those that only name a model), as (line, ID)."""
    spans = [
        (p.start, p.end) for p in scan_positions(text, suffix) if p.kind == "reference"
    ]
    named = naming_spans(text, suffix, spans)
    place = lambda s: (text.count("\n", 0, s[0]) + 1, text[s[0] : s[1]])
    return [place(s) for s in spans], [place(s) for s in spans if s in named]


@pytest.mark.parametrize(
    ("suffix", "text"),
    [
        (".py", 'PRICES = {"gpt-4": 30}'),
        (".py", 'P = {("openai", "gpt-4"): 30}'),
        (".py", 'P = {"gpt-4": n for n in range(2)}'),
        (".py", 'if m == "gpt-4":\n    pass'),
        (".py", 'x = "gpt-4" != m'),
        (".py", 'x = m in ("gpt-4", other)'),
        (".py", 'x = m not in ["gpt-4"]'),
        (".py", 'x = "gpt-4" in m'),
        (".py", 'match m:\n    case "gpt-4":\n        pass'),
        (".py", 'match m:\n    case "x" | "gpt-4":\n        pass'),
        (".py", 'match m:\n    case {"gpt-4": 1}:\n        pass'),
        (".py", 'x = P["gpt-4"]'),
        (".py", 'x = P["openai", "gpt-4"]'),
        (".py", 'x = P.get("gpt-4")'),
        (".py", 'x = P.pop("gpt-4", None)'),
        (".py", 'x = P.setdefault("gpt-4", 1)'),
        (".py", 'x = m.startswith("gpt-4")'),
        (".py", 'x = m.endswith(("gpt-4", "x"))'),
        (".py", 'x = m.index("gpt-4")'),
        (".py", 'x = m.count("gpt-4")'),
        (".py", '\ufeffx = P["gpt-4"]'),
        (".py", 'é = {"ü": 1, "gpt-4": 2}'),
        (".js", 'const p = {"gpt-4": 30};'),
        (".js", "const p = {a: 1, 'gpt-4': 30};"),
        (".ts", 'interface P {\n  a: number\n  "gpt-4"?: number\n}'),
        (".js", 'const p = {["gpt-4"]: 30};'),
        (".js", 'if (m == "gpt-4") {}'),
        (".js", 'if (m === "gpt-4") {}'),
        (".js", 'if ("gpt-4" != m) {}'),
        (".js", "if (m !== `gpt-4`) {}"),
        (".js", 'switch (m) {\n  case "gpt-4":\n}'),
        (".js", 'if (["a", "gpt-4"].includes(m)) {}'),
        (".js", 'const x = P["gpt-4"];'),
        (".js", 'const x = P?.["gpt-4"];'),
        (".js", 'const x = f()["gpt-4"];'),
        (".js", 'P.get("gpt-4");'),
        (".js", 'P.has("gpt-4");'),
        (".js", 'P.set("gpt-4", 30);'),
        (".js", 'P.delete("gpt-4");'),
        (".js", 'm.includes("gpt-4");'),
        (".js", 'm.startsWith("gpt-4");'),
        (".js", 'm?.endsWith("gpt-4");'),
        (".js", 'm.indexOf("gpt-4");'),
        (".js", 'if ("gpt-4" in PRICES) {}'),
        (".js", 'PRICES.hasOwnProperty("gpt-4");'),
        (".js", 'Object.hasOwn(PRICES, "gpt-4");'),
        (".js", 'Object.prototype.hasOwnProperty.call(f(a, b), "gpt-4");'),
        (".js", 'x = ["a", "gpt-4"].indexOf(m);'),
        (".ts", 'x = PRICES["gpt-4" as Model];'),
        (".ts", 'x = PRICES["gpt-4" satisfies keyof typeof P];'),
        (".ts", 'PRICES.get("gpt-4" as Model);'),
        (".ts", 'x = "gpt-4" as A\n  | B\n  === m;'),
        (".ts", 'x = "gpt-4" as A |\n  B === m;'),
        (".ts", 'x = "gpt-4" as A &\n  B\n  in PRICES;'),
        (".ts", 'x = "gpt-4" as Map<\n  A,\n  B\n> === m;'),
        (".ts", 'x = "gpt-4" as const\n  === m;'),
        (".ts", 'PRICES.get("gpt-4" as Map<A, B>, 1);'),
        (".ts", 'PRICES.set("gpt-4" as const, 1);'),
        (".ts", 'if ("gpt-4" as string in PRICES) {}'),
        (".ts", 'const p = {["gpt-4" as const]: 30};'),
        (".py", 'x = m in frozenset({"gpt-4"})'),
        (".py", 'x = m not in set(["gpt-4"])'),
        (".py", 'x = m in tuple(["gpt-4"])'),
        (".js", 'return />/.test(s) || P["gpt-4"] / 2;'),
        (".js", 'if (x) /`/.test(s);\nconst p = {"gpt-4": 30};\n`q`;'),
        (".js", 'while (f(x)) /"/.test(s), P["gpt-4"];'),
        (".js", 'y = i++ / 2; const p = {"gpt-4": 30}; z = w / 2;'),
        (".js", 'y = i-- / 2; const p = {"gpt-4": 30}; z = w / 2;'),
        (".ts", 'y = n! / 2; const p = {"gpt-4": 30}; z = w / 2;'),
        (".ts", 'y = a.default! / 2 + P["gpt-4"] / 2;'),
        (".js", 'const x = require("./prices").default["gpt-4"];'),
        (".js", 'const x = (await import("./p.js")).default["gpt-4"];'),
        (".js", 'const x = P?.new["gpt-4"];'),
        (".js", 'x = P.default / 2 + Q["gpt-4"] / 3;'),
        (".ts", 'P.get<Price>("gpt-4");'),
        (".ts", 'P.get<Map<string, number[]>>("gpt-4");'),
        (".ts", 'if ((["x", "gpt-4"] as string[]).includes(m)) {}'),
        (".ts", 'x = (["gpt-4"] as const).includes(m);'),
        (".ts", 'return (["gpt-4"] satisfies Array<M>)?.includes(m);'),
        (".tsx", '<A\n  a={b}\n/>{P["gpt-4"]}</div>'),
        (".tsx", '<Route default />{P["gpt-4"]}</div>'),
        (".js", 'x = (a + 1) / 2 + P["gpt-4"] / 3;'),
        (".tsx", '<A x={y} /><B k={P["gpt-4"]} />'),
        (".js", '<a>{x}</a><b>{P["gpt-4"]}</b>'),
        (".js", 'const p = {"gpt-4" /* price */ : 30};'),
        (".js", '// it\'s priced\nconst p = {\n  "gpt-4": 30,\n};'),
        (".json", '{"gpt-4": 30}'),
        (".json", '{"if": "${{ inputs.m == \'gpt-4\' }}"}'),
        (".yaml", '"gpt-4": 30'),
        (".yaml", '# note\u2028"gpt-4": 30'),
        (".yaml", "'gpt-4' : 30"),
        (".yaml", 'p: {"gpt-4":30}'),
        (".yaml", '- "gpt-4": 30'),
        (".yaml", '? "gpt-4"\n: 30'),
        (".yaml", "if: ${{ matrix.m != 'gpt-4' }}"),
        (".yml", "if: ${{ 'gpt-4' == matrix.m }}"),
        (".toml", '"gpt-4" = 30'),
        (".toml", 'prices."gpt-4" = 30'),
        (".toml", '"gpt-4".input = 30'),
        (".toml", 'p = { "gpt-4" = 30 }'),
        (".toml", '[prices."gpt-4"]\nin = 1'),
        (".toml", '[["gpt-4"]]\nin = 1'),
        (".toml", "x = \"${{ m == 'gpt-4' }}\""),
        (".js", 'const s = `price: ${P["gpt-4"]}`;'),
        (".js", 'const t = `${m === "gpt-4" ? 1 : 2}`;'),
        (".js", 't = `a ${f({b: 1})} c ${`d ${P["gpt-4"]}`}`;'),
        (".js", 'const re = /`/;\nconst p = {"gpt-4": 30};\nconst s = `x`;'),
        (".js", 'x = s.split(/["\'`]/);\nif (m === "gpt-4") {}\ny = `z`;'),
        (".js", 'function f() { return /`/.test(s) || P["gpt-4"]; }\n`z`;'),
    ],
)
def test_comparisons_and_lookups_are_kept(suffix, text):
    found, named = _named(text, suffix)
    assert found and all(item in named for item in found if item[1] == "gpt-4")
    assert any(item[1] == "gpt-4" for item in named)


@pytest.mark.parametrize(
    ("suffix", "text"),
    [
        (".py", 'MODEL = "gpt-4"'),
        (".py", 'openai("gpt-4")'),
        (".py", 'x = P.get("x", "gpt-4")'),
        (".py", 'x = m or "gpt-4"'),
        (".py", 'def f():\n    return ["gpt-4"]'),
        (".py", 'for m in ["gpt-4"]:\n    pass'),
        (".py", 'T = Literal["gpt-4", "x"]'),
        (".py", 'T = typing.Literal["gpt-4"]'),
        (".py", 'x = m == pick("gpt-4")'),
        (".py", '{"default": "gpt-4"}'),
        (".js", 'openai("gpt-4");'),
        (".js", 'selectedModel.set("gpt-4");'),
        (".ts", 'signal.set("gpt-4" as Model,);'),
        (".js", 'Object.assign(target, "gpt-4");'),
        (".js", 'Object.hasOwn("gpt-4", key);'),
        (".js", 'for (const k in PRICES) run("gpt-4");'),
        (".ts", 'run("gpt-4" as Model);'),
        (
            ".ts",
            (
                "export function pick(m: string) {\n"
                '  const fallback = "gpt-4" as Model\n'
                '  return m === "x" ? fallback : m\n}'
            ),
        ),
        (".ts", 'const d = "gpt-4" as const\nm !== d && run(d)'),
        (".ts", 'const d = "gpt-4" satisfies Model\r\nif (m === d) {}'),
        (".py", 'x = m in pick(["gpt-4"])'),
        (".py", 'x = set(["gpt-4"])'),
        (".js", 'f(["gpt-4"]).includes(m);'),
        (".ts", 'f(["gpt-4"] as string[]).includes(m);'),
        (".ts", 'run<Price>("gpt-4");'),
        (".js", 'x = a > ("gpt-4");'),
        (".js", 'const m = cfg.model || "gpt-4";'),
        (".js", 'const m = a ? "gpt-4" : "gpt-4";'),
        (".js", 'const m = a\n  ? "gpt-4"\n  : b;'),
        (".js", 'const m = a ? ["gpt-4"] : b;'),
        (".js", 'x.get("k", "gpt-4");'),
        (".js", 'function f() { return ["gpt-4"]; }'),
        (".js", 'const l = ["gpt-4"];\nfor (const m of ["gpt-4"]) {}'),
        (".ts", 'type M = "gpt-4" | "gpt-4";'),
        (".js", '// use "gpt-4"'),
        (".js", '// P["gpt-4"]'),
        (".py", '# P["gpt-4"]'),
        (".yaml", '# was "gpt-4": cheap'),
        (".js", 'f(x)\n["gpt-4"].forEach(run);'),
        (".json", '{"default": "gpt-4", "list": ["gpt-4"]}'),
        (".yaml", 'default: "gpt-4"\nlist:\n  - "gpt-4"'),
        (".yaml", "model: gpt-4"),
        (".toml", 'default = "gpt-4"\nb = 1'),
        (".toml", 'list = [\n  ["gpt-4"]\n]'),
        (".js", 'const s = `use ${"gpt-4"}`;'),
        (".js", 'const s = `${a}`;\nrun("gpt-4");'),
    ],
)
def test_values_are_still_swapped(suffix, text):
    found, named = _named(text, suffix)
    assert found and not named


@pytest.mark.parametrize(
    ("suffix", "text"),
    [
        (".py", '{"gpt-4": "gpt-4"}'),
        (".js", 'const p = {"gpt-4": "gpt-4"};'),
        (".json", '{"gpt-4": "gpt-4"}'),
        (".yaml", '"gpt-4": "gpt-4"'),
        (".toml", '"gpt-4" = "gpt-4"'),
    ],
)
def test_key_and_value_on_one_line_are_split(suffix, text):
    spans = [(p.start, p.end) for p in scan_positions(text, suffix)]
    assert len(spans) == 2
    assert naming_spans(text, suffix, spans) == {spans[0]}


@pytest.mark.parametrize(
    ("suffix", "text"),
    [
        (".py", 'x = 1\r\nP = {\r\n    "gpt-4"  # price\r\n    : 30,\r\n}\r\n'),
        (".js", 'const p = {\r\n  "gpt-4" // price\r\n  : 30,\r\n};\r\n'),
        (".py", 'print "é"\nif m == "gpt-4": pass\n'),  # Python 2: does not parse
    ],
)
def test_naming_edges(suffix, text):
    found, named = _named(text, suffix)
    assert found == named != []


@pytest.mark.parametrize(
    "text",
    [
        'stop: ["{{"]\nmodel: codestral-2501\nparams: {a: {b: 1}}\nname: "demo"\n',
        "stop: ['{{', '###']\nmodel: codestral-2501\nreply: 'Hi {{ name }}'\n",
        'stop: ["{{"]\nparams: {a: {b: 1}}\nmodels:\n  - "codestral-2501"\n',
        'stop: ["{{"]\nparams: {a: {b: 1}}\nmodel:\n  "codestral-2501"\n',
    ],
    ids=[
        "braces-in-a-string",
        "braces-in-a-list",
        "list-below",
        "value-on-the-next-line",
    ],
)
def test_template_marks_in_a_flow_string_hide_no_later_model(tmp_path, text):
    assert _ids(tmp_path, "c.yaml", text) == ["codestral-2501"]


@pytest.mark.parametrize(
    "text",
    [
        "{note: don't, default_model: codestral-2405, tags: ['x']}\n",
        "r: {a: the users' pick, model: codestral-2405, t: 'x'}\n",
        "model: >-\n  codestral-2405\n",
        "model: |\n\n  codestral-2405\n\nnext: 1\n",
        "- model: >-\n    codestral-2405\n  name: a\n",
        "args:\n  - - run\n    - {timeout: 5,\n       model: codestral-2405}\n",
        "- - - run\n    - {timeout: 5,\n       model: codestral-2405}\n",
    ],
)
def test_a_yaml_layout_that_hid_a_model_is_read(tmp_path, text):
    assert _ids(tmp_path, "c.yaml", text) == ["codestral-2405"]


@pytest.mark.parametrize(
    "text",
    [
        "model: >-\n  codestral-2405\n  and more words\n",
        "model: >-\nother: zeta-9905\n",
        "notes: >-\n  codestral-2405\n",
    ],
)
def test_a_block_string_that_is_not_one_model_id_is_not_read(tmp_path, text):
    assert _ids(tmp_path, "c.yaml", text) == []


@pytest.mark.parametrize(
    "pair",
    ["`\\", '"\\', "\\\"model={'"],
    ids=["backtick", "double-quote", "model-object"],
)
def test_escaped_quotes_in_a_script_line_take_linear_time(
    tmp_path, assert_linear_time, pair
):
    assert_linear_time(
        lambda text: _found(tmp_path, "c.js", text),
        lambda n: "/* x */ model: " + pair * n + "\n",
        10_000,
    )


@pytest.mark.parametrize(
    "line",
    [
        'a`\\`; /* x */ model: "codestral-2405"',
        "don't(); /* it's */ model: 'codestral-2405'",
    ],
)
def test_a_quote_that_never_closes_does_not_hide_a_script_model(tmp_path, line):
    assert _ids(tmp_path, "c.js", line + "\n") == ["codestral-2405"]


@pytest.mark.usefixtures("table")
def test_fix_pr_edits_a_block_string_value_only_at_its_span(tmp_path):
    done, failed, after = _apply(
        tmp_path, "c.yaml", b"model: >-\r\n  gpt-gone\r\nnote: gpt-gone-x\r\n"
    )

    assert [len(done), failed] == [1, []]
    assert after == b"model: >-\r\n  gpt-new\r\nnote: gpt-gone-x\r\n"


@pytest.mark.parametrize("item", ["--", "---", "-- # end of options"])
def test_an_item_of_dashes_does_not_hide_the_next_item(tmp_path, item):
    text = f"args:\n  - {item}\n  - {{timeout: 5,\n     model: codestral-2405}}\n"

    assert _ids(tmp_path, "c.yaml", text) == ["codestral-2405"]


def test_many_block_marks_on_one_yaml_line_take_linear_time(
    tmp_path, assert_linear_time
):
    assert_linear_time(
        lambda text: _found(tmp_path, "c.yaml", text),
        lambda n: "{" + "model: |, " * n + "model: |\n",
        4_000,
    )


@pytest.mark.parametrize(
    "text",
    [
        "model:\n  >-\n    codestral-2405\n",
        "model:\n  >-\n  codestral-2405\nnext: 1\n",
        "a:\n  model:\n    # why\n    |\n      codestral-2405\n",
        "models:\n  - >-\n    codestral-2405\n",
        "models:\n- |\n  codestral-2405\n",
    ],
)
def test_a_block_that_opens_on_its_own_line_is_read(tmp_path, text):
    assert _ids(tmp_path, "c.yaml", text) == ["codestral-2405"]


@pytest.mark.parametrize("decoration", ["&m ", "!!str ", "&m !!str ", "&m  "])
@pytest.mark.parametrize("mark", [">-", "|"])
@pytest.mark.parametrize(
    ("layout", "line"),
    [
        ("model:\n  {block}\n    codestral-2405\n", 3),
        ("models:\n  - {block}\n    codestral-2405\n", 3),
        ("models:\n  - - {block}\n      codestral-2405\n", 3),
        (
            "env:\n  - name: MODEL\n    value:\n      {block}\n        codestral-2405\n",
            5,
        ),
    ],
    ids=["next-line", "item", "nested-item", "name-value"],
)
def test_a_block_behind_an_anchor_or_tag_is_read(
    tmp_path, decoration, mark, layout, line
):
    found = _found(tmp_path, "c.yaml", layout.format(block=decoration + mark))

    assert _models(found) == [(line, "codestral-2405")]
    assert found["coverage"]["skipped"] == 0


@pytest.mark.parametrize(
    "text",
    [
        "model:\n  &m >-\n    claude-2.1\n",
        "model:\n  - !!str |\n    claude-2.1\n",
    ],
)
def test_a_retired_id_in_a_decorated_block_fails_ci(tmp_path, monkeypatch, text):
    (tmp_path / "c.yaml").write_text(text, encoding="utf-8")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path), "--ci"]
    )

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 1


@pytest.mark.usefixtures("table")
def test_fix_pr_edits_a_decorated_block_only_at_its_span(tmp_path):
    done, failed, after = _apply(
        tmp_path, "c.yaml", b"model:\r\n  &m >-\r\n    gpt-gone\r\nnote: gpt-gone-x\r\n"
    )

    assert [len(done), failed] == [1, []]
    assert after == b"model:\r\n  &m >-\r\n    gpt-new\r\nnote: gpt-gone-x\r\n"


def _below_lone_dashes(layout, mark):
    """The layout with `{mark}` set, and the line of its `zeta-9901`."""
    text = layout.replace("{mark}", mark)
    return text, text[: text.index("zeta-9901")].count("\n") + 1


@pytest.mark.parametrize("mark", [">-", "|"])
@pytest.mark.parametrize(
    "layout",
    [
        "models:\n  -\n    {mark}\n      zeta-9901\n",
        "models:\n  -\n    &m\n    {mark}\n      zeta-9901\n",
        "models:\n  -\n    !!str\n    {mark}\n      zeta-9901\n",
        "models:\n  -\n    # why\n    {mark}\n      zeta-9901\n",
        "models:\n  -\n    &m {mark}\n      zeta-9901\n",
        "models:\n-\n  {mark}\n    zeta-9901\n",
        "models:\n  - -\n      {mark}\n        zeta-9901\n",
        "models:\n  - # c\n    {mark}\n      zeta-9901\n",
        "env:\n  - name: MODEL\n    value:\n      -\n        {mark}\n          zeta-9901\n",
    ],
    ids=[
        "indented",
        "anchor",
        "tag",
        "comment",
        "anchor-and-mark",
        "key-column",
        "nested",
        "comment-after-dash",
        "name-value",
    ],
)
def test_a_block_below_a_lone_dash_is_read(tmp_path, layout, mark):
    text, line = _below_lone_dashes(layout, mark)

    assert _read(tmp_path, "c.yaml", text) == [(line, "zeta-9901")]
    assert _found(tmp_path, "c.yaml", text)["coverage"]["skipped"] == 0


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "models:\n  -\n    >-\n      zeta-9901\n  -\n    |\n      zeta-9902\n",
            [(4, "zeta-9901"), (7, "zeta-9902")],
        ),
        (
            "models:\n  - gpt-4\n  -\n    >-\n      zeta-9901\n",
            [(2, "gpt-4"), (5, "zeta-9901")],
        ),
        (
            "models:\n-\n  gpt-4\n-\n  >-\n    zeta-9901\n",
            [(3, "gpt-4"), (6, "zeta-9901")],
        ),
    ],
    ids=["two-blocks", "after-item", "after-lone-item-at-key-column"],
)
def test_each_block_below_a_lone_dash_is_read(tmp_path, text, expected):
    assert _read(tmp_path, "c.yaml", text) == expected
    assert _found(tmp_path, "c.yaml", text)["coverage"]["skipped"] == 0


@pytest.mark.parametrize(
    "block",
    [
        "  - - >-\n      zeta-9901\n    - gpt-4\n",
        "  - - &m >-\n      zeta-9901\n    - gpt-4\n",
        "  - - &m\n      >-\n      zeta-9901\n    - gpt-4\n",
        "  - -\n      >-\n        zeta-9901\n    - gpt-4\n",
        "  - - - >-\n        zeta-9901\n      - gpt-4\n",
    ],
    ids=["mark", "anchor-and-mark", "anchor", "lone-dash", "three-dashes"],
)
def test_a_block_before_a_sibling_in_a_nested_list_is_read(tmp_path, block):
    text = "models:\n" + block

    assert sorted(_ids(tmp_path, "c.yaml", text)) == ["gpt-4", "zeta-9901"]
    assert _found(tmp_path, "c.yaml", text)["coverage"]["skipped"] == 0


@pytest.mark.parametrize(
    "text",
    [
        "models:\n  -\n    >-\n      claude-2.1\n",
        "models:\n  -\n    &m\n    |\n      claude-2.1\n",
        "models:\n  - - >-\n      claude-2.1\n    - gpt-4o\n",
    ],
    ids=["lone-dash", "anchor-below-dash", "nested-sibling"],
)
def test_a_retired_id_below_a_lone_dash_or_in_a_nested_list_fails_ci(
    tmp_path, monkeypatch, text
):
    (tmp_path / "c.yaml").write_text(text, encoding="utf-8")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path), "--ci"]
    )

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 1


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("models:\n  -\n    >-\n      zeta-9901\n      and more words\n", []),
        (
            (
                "models:\n  - - >-\n        zeta-9901\n        and more words\n"
                "    - gpt-4\n"
            ),
            [(5, "gpt-4")],
        ),
        ("notes:\n  -\n    >-\n      zeta-9901\n", []),
        ("models:\n  - name: a\n    notes:\n      -\n        >-\n          x-1\n", []),
        ("models:\n  -\n  >-\n    zeta-9901\n", []),
        ("notes: |\n  models:\n    -\n      >-\n        zeta-9901\n", []),
        ("models:\n  -\n    >-\n      - claude-2.1\n", [(4, "claude-2.1")]),
        ("models:\n  - - >-\n    claude-2.1\n", [(3, "claude-2.1")]),
    ],
    ids=[
        "several-lines",
        "several-lines-nested",
        "not-a-model-key",
        "notes-in-item",
        "mark-not-indented",
        "text-of-a-block",
        "item-like-text",
        "text-at-inner-dash",
    ],
)
def test_a_lone_dash_above_no_readable_block_reads_as_before(tmp_path, text, expected):
    assert _read(tmp_path, "c.yaml", text) == expected


def test_a_block_below_a_lone_dash_keeps_a_later_mapping_counted(tmp_path):
    text = "models:\n  -\n    >-\n      gpt-4\n  -\n    default: zeta-9901\n"

    assert _found(tmp_path, "c.yaml", text)["coverage"]["skipped"] == 1


def test_a_lone_dash_at_the_key_column_keeps_its_list(tmp_path):
    text = "models:\n-\n  gpt-4\n- zeta-9901\n"

    assert _read(tmp_path, "c.yaml", text) == [(3, "gpt-4"), (4, "zeta-9901")]


@pytest.mark.usefixtures("table")
def test_fix_pr_edits_a_block_below_a_lone_dash_only_at_its_span(tmp_path):
    done, failed, after = _apply(
        tmp_path,
        "c.yaml",
        b"models:\r\n  -\r\n    >-\r\n      gpt-gone\r\nnote: gpt-gone-x\r\n",
    )

    assert [len(done), failed] == [1, []]
    assert after == (
        b"models:\r\n  -\r\n    >-\r\n      gpt-new\r\nnote: gpt-gone-x\r\n"
    )


@pytest.mark.parametrize(
    "build",
    [
        lambda n: "models:\n" + "  -\n" * n,
        lambda n: "models:\n  -\n" + "    # c\n" * n,
    ],
    ids=["dashes", "comments-below-one"],
)
def test_many_lone_dashes_take_linear_time(tmp_path, assert_linear_time, build):
    assert_linear_time(lambda text: _found(tmp_path, "c.yaml", text), build, 20_000)


def test_a_decorated_block_holding_a_pair_is_counted_once(tmp_path):
    text = "models:\n  &m >-\n    a: zeta-9901\n"

    assert _found(tmp_path, "c.yaml", text)["coverage"]["skipped"] == 1


@pytest.mark.parametrize(
    ("text", "skipped"),
    [
        ("model:\n  &m >-\n    codestral-2405\n    and more words\n", 0),
        ("models:\n  - &m >-\n    codestral-2405\n    and more words\n", 1),
    ],
)
def test_a_decorated_block_of_several_lines_is_not_read(tmp_path, text, skipped):
    found = _found(tmp_path, "c.yaml", text)

    assert _models(found) == []
    assert found["coverage"]["skipped"] == skipped


@pytest.mark.parametrize(
    "text",
    [
        "model:\n  >-\n    codestral-2405\n    and more words\n",
        "notes:\n  >-\n    codestral-2405\n",
        "models:\n  - name: a\n    notes:\n      - >-\n        codestral-2405\n",
    ],
)
def test_a_block_on_its_own_line_that_is_no_model_is_not_read(tmp_path, text):
    assert _ids(tmp_path, "c.yaml", text) == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "models:\n\u00a0- codestral-2501\n",
            [(2, "- codestral-2501", "skipped")],
        ),
        (
            "models:\n  - codestral-2501\n  -\u00a0codestral-2502\n",
            [(2, "codestral-2501", "reference")],
        ),
        ("a: 1\x0cmodel: gpt-4o\n", [(1, "gpt-4o", "reference")]),
        ("a: 1\x85model: gpt-4o\n", [(1, "gpt-4o", "reference")]),
        ("a: 1\u2028model: gpt-4o\n", [(1, "gpt-4o", "reference")]),
        (
            "a: 1\rmodel: gpt-4o\rmodels:\r- gpt-4\r",
            [(2, "gpt-4o", "reference"), (4, "gpt-4", "reference")],
        ),
        (
            "r: {a: 'x\n  y', model: codestral-2501}\n",
            [(2, "codestral-2501", "reference")],
        ),
        (
            "{% if x %}\nmodel: gpt-4o\n{% endif %}\nmodel: {{ m }}\n",
            [(2, "gpt-4o", "reference"), (4, "{{ m }}", "runtime_built")],
        ),
        (
            "a: 'x # y'\nmodel: \"gpt-4o # z\"\nmodel: gpt-4 # c\n",
            [(2, "gpt-4o # z", "skipped"), (3, "gpt-4", "reference")],
        ),
        (
            "args:\n- --\n- --model\nmodels:\n- --\n- gpt-4o\n",
            [(6, "gpt-4o", "reference")],
        ),
        (
            "api_key_model: codestral-2501\nmodel_token: abc-1\nmodel: a-1\n",
            [(1, "codestral-2501", "reference"), (3, "a-1", "reference")],
        ),
    ],
    ids=[
        "no-break-space-before-item",
        "no-break-space-after-dash",
        "form-feed",
        "next-line",
        "line-separator",
        "carriage-return",
        "key-after-a-string-ends",
        "template-lines",
        "hash-in-a-string",
        "dash-only-items",
        "secret-marked-key",
    ],
)
def test_line_shortcuts_change_no_position(text, expected):
    found = scan_positions(text, ".yaml")

    assert [(p.line, p.value, p.kind) for p in found] == expected
    assert [text[p.start : p.end] for p in found] == [value for _, value, _ in expected]


def test_an_ordinary_large_yaml_file_takes_linear_time(tmp_path, assert_linear_time):
    block = (
        "  - model_name: route-a\n"
        "    litellm_params:\n"
        "      model: openai/gpt-5.5\n"
        "      timeout: 30  # seconds\n"
        "      description: 'Route for team'\n"
    )

    assert_linear_time(
        lambda text: _found(tmp_path, "c.yaml", text),
        lambda blocks: "model_list:\n" + block * blocks,
        2_400,
    )


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("a.json", '{"model": {"name": "My Great Model", "tag": "local"}}'),
        ("a.toml", '[model]\nname = "My Great Model"\ntag = "local"\n'),
        ("a.toml", 'model = {name = "My Great Model", tag = "local"}\n'),
        ("a.yaml", "model:\n  name: My Great Model\n  tag: local\n"),
        ("a.ts", 'const c = {model: {name: "My Great Model", tag: "local"}};'),
    ],
    ids=["json", "toml-table", "toml-inline", "yaml", "ts"],
)
def test_a_label_of_several_words_in_a_model_mapping_is_not_skipped(
    tmp_path, name, text
):
    report = _found(tmp_path, name, text)

    assert report["coverage"]["skipped"] == 1


@pytest.mark.parametrize(
    ("suffix", "text"),
    [
        (".json", '{"model": "gpt-4o", "temperature": 0},\n'),
        (".toml", '[[agents]]\nmodel = "gpt-4o"\ntemperature = 0\n'),
    ],
    ids=["json", "toml"],
)
def test_a_large_data_file_is_read_without_holding_its_tokens(suffix, text):
    rows = text * 4_000
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        found = scan_positions(rows, suffix)
        peak = tracemalloc.get_traced_memory()[1] - before
    finally:
        tracemalloc.stop()

    assert len(found) == 4_000
    assert peak < 30 * len(rows), f"{peak / len(rows):.0f} bytes per character"


_EDITED_JSON = """{
  // gpt-4 in a comment
  "gpt-4": {"model": "gpt-4", "models": ["gpt-4", {"gpt-4": "x"}]},
  "prices": {"gpt-4": 30},
  "if": "${{ inputs.model == 'gpt-4' }}",
  "modelMap": {"fast": "gpt-4"}
}
"""
_EDITED_TOML = """# model = "gpt-4"
"gpt-4" = "cheap"
[prices."gpt-4"]
model = "gpt-4"
models = ["gpt-4", ["gpt-4"]]
when = "${{ model != 'gpt-4' }}"
[models]
fast = "gpt-4"
routes = {"gpt-4" = "gpt-4", "gpt-4".input = 1}
"""


@pytest.mark.parametrize(
    ("suffix", "text", "edited"),
    [
        (".json", _EDITED_JSON, [(3, 22), (3, 42), (6, 24)]),
        (".toml", _EDITED_TOML, [(1, 11), (4, 9), (5, 11), (5, 21), (8, 8), (9, 21)]),
    ],
    ids=["json", "toml"],
)
def test_edit_positions_are_unchanged(suffix, text, edited):
    """Where `retirement-pr` may swap: never a key or a comparison."""
    spans, *_ = retirement_pr._id_spans(text, suffix)
    places = sorted(start for found in spans.values() for start, _ in found)

    assert [
        (text.count("\n", 0, start) + 1, start - text.rfind("\n", 0, start) - 1)
        for start in places
    ] == edited


def test_a_templated_label_under_a_secret_key_is_still_runtime_built(tmp_path):
    text = '{"model": {"tokens": "{{count}} tokens", "auth": "my own words"}}'

    coverage = _found(tmp_path, "a.json", text)["coverage"]

    assert (coverage["runtime_built"], coverage["skipped"]) == (1, 0)


@pytest.mark.parametrize(
    "prompt",
    [
        '"""Say "hi""""',
        '"""Say ""hi"""""',
        "'''Say 'hi''''",
        "'''Say ''hi'''''",
        r'"""a \""" b"""',
    ],
    ids=["one-quote", "two-quotes", "one-literal", "two-literal", "escaped"],
)
def test_a_toml_block_that_holds_quotes_hides_no_model_after_it(tmp_path, prompt):
    text = f"agent = {{prompt = {prompt}, model = 'codestral-2501'}}\n"

    assert _models(_found(tmp_path, "a.toml", text)) == [(1, "codestral-2501")]


def test_a_toml_block_that_ends_in_a_quote_leaves_its_list_closed(tmp_path):
    text = 'models = ["""say "hi""""]\n[other]\nname = "release-2"\n'

    assert _models(_found(tmp_path, "a.toml", text)) == []


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("a.yaml", 'model:\n  name: "{{ .Values.model }}"\n'),
        ("a.json", '{"model": {"name": "{{ .Values.model }}"}}'),
        ("a.toml", '[model]\nname = "${{ vars.MODEL }}"\n'),
        ("a.ts", 'const c = {model: {name: "{{ .Values.model }}"}};'),
        ("a.py", 'c = {"model": {"name": "{{ .Values.model }}"}}\n'),
    ],
    ids=["yaml", "json", "toml", "ts", "py"],
)
def test_a_template_with_spaces_in_a_model_mapping_is_still_counted(
    tmp_path, name, text
):
    report = _found(tmp_path, name, text)

    assert [item["kind"] for item in report["unresolved"]] == ["skipped"]


@pytest.mark.parametrize(
    "item",
    [
        "pick()",
        'pick("a", [1])',
        '{id: "x", tags: ["y"]}',
        '["nested"]',
        '"mistral-tiny" as const',
        '"mistral-tiny" satisfies Model',
        "first ?? second",
        "pick(/* ] */)",
    ],
)
def test_a_script_list_is_read_past_an_item_that_is_not_a_plain_string(tmp_path, item):
    text = f'const models = [{item}, "codestral-2501"];\n'

    assert (1, "codestral-2501") in _models(_found(tmp_path, "a.ts", text))


@pytest.mark.parametrize(
    "text",
    [
        'const models = [pick(); "release-2"];\n',
        'const models = [pick(\nconst other = "release-2";\n',
    ],
    ids=["statement", "unclosed"],
)
def test_a_script_list_that_does_not_close_is_left(tmp_path, text):
    assert _models(_found(tmp_path, "a.js", text)) == []


@pytest.mark.parametrize(
    "text",
    [
        'models = [  # first ]\n    "codestral-2501",\n]\ndef (\n',
        'models = [\n    "a",  # it\'s ]\n    "codestral-2501",\n]\ndef (\n',
        'models = [\n    pick(),  # )\n    "codestral-2501",\n]\ndef (\n',
    ],
    ids=["first", "between", "after-a-call"],
)
def test_a_comment_in_a_python_list_that_does_not_parse_hides_nothing(tmp_path, text):
    report = _found(tmp_path, "a.py", text)

    assert "codestral-2501" in [item["model"] for item in report["references"]]


@pytest.mark.parametrize(
    "text",
    [
        'if (m === ("gpt-4")) {}',
        'if (("gpt-4") === m) {}',
        'if (("gpt-4" as M) === m) {}',
        'x = m !== (("gpt-4"));',
        'x = m === ("gpt-4" satisfies M);',
        'x = ("gpt-4") in prices;',
        'switch (m) { case ("gpt-4"): break; }',
        '[("gpt-4"), "b"].includes(m);',
        '["b", ("gpt-4")].indexOf(m);',
        '[(("gpt-4"))].includes(m);',
        '[("gpt-4" as const)].includes(m);',
        '([("gpt-4")] as const).includes(m);',
        '(["gpt-4"]).includes(m);',
        '((["gpt-4"])).includes(m);',
        '(([("gpt-4")])).includes(m);',
        '(((["gpt-4", "b"]))).indexOf(m);',
        '((["gpt-4"] as const)).includes(m);',
        '((["gpt-4"]) as const).includes(m);',
        '(["gpt-4"] as const\n satisfies M[]).includes(m);',
    ],
)
def test_a_parenthesized_id_in_a_comparison_is_not_swapped(text):
    spans, *_ = retirement_pr._id_spans(text, ".ts")

    assert not any(spans.values())


@pytest.mark.parametrize(
    "text",
    [
        'x = m === pick("gpt-4");',
        'x = [("gpt-4"), "b"];',
        '[("gpt-4"), "b"].forEach(run);',
        '[pick("gpt-4")].includes(m);',
        '[("gpt-4") || d].includes(m);',
        'create(("gpt-4"));',
        'c.create(("gpt-4"));',
        'P.set(("gpt-4"));',
        'P.get(("gpt-4") || d);',
        'P.get(d, ("gpt-4"));',
        'P[pick("gpt-4")];',
        'x = c ? ("gpt-4") : d;',
        'x = {model: ("gpt-4")};',
        '((["gpt-4"])).forEach(run);',
        'run((["gpt-4"])).includes(m);',
    ],
)
def test_a_parenthesized_id_that_is_passed_on_is_still_swapped(text):
    spans, *_ = retirement_pr._id_spans(text, ".ts")

    assert any(spans.values())


def test_only_the_used_id_beside_a_compared_list_is_swapped():
    text = 'if ([("gpt-4"), "b"].includes(m)) run("gpt-4");'

    spans, *_ = retirement_pr._id_spans(text, ".ts")

    assert [start for found in spans.values() for start, _ in found] == [
        text.rindex("gpt-4")
    ]


@pytest.mark.parametrize(
    "text",
    [
        'P[("gpt-4")];',
        'P[(("gpt-4"))];',
        'P.get(("gpt-4"));',
        'P.get(("gpt-4" as M), d);',
        'P.get(("gpt-4") as M);',
        'P.set(("gpt-4"), 1);',
        'Object.hasOwn(P, ("gpt-4"));',
        'x = {[("gpt-4")]: 1};',
    ],
)
def test_a_parenthesized_key_or_lookup_is_not_swapped(text):
    spans, named, _ = retirement_pr._id_spans(text, ".ts")

    assert not any(spans.values())
    assert named == {(1, "gpt-4")}


def test_only_the_used_id_beside_a_parenthesized_key_is_swapped():
    text = 'P[("gpt-4")] = make(("gpt-4"));'

    spans, *_ = retirement_pr._id_spans(text, ".ts")

    assert [start for found in spans.values() for start, _ in found] == [
        text.rindex("gpt-4")
    ]


def test_a_key_in_a_script_file_with_cr_line_endings_is_not_swapped():
    text = '// a\rconst P = {"gpt-4": 1};\rconst model = "gpt-4";\r'

    spans, *_ = retirement_pr._id_spans(text, ".js")

    assert [start for found in spans.values() for start, _ in found] == [
        text.rindex("gpt-4")
    ]


def test_a_comment_ends_at_a_cr_before_a_script_value():
    text = 'const c = {model: // pick\r"codestral-2501"};\r'

    assert [place.value for place in scan_positions(text, ".js")] == ["codestral-2501"]
    assert any(place.by_position for place in scan_positions(text, ".js"))


@pytest.mark.parametrize(
    ("depth", "found"),
    [(4, ["release-2"]), (5, [])],
    ids=["four", "five"],
)
def test_brackets_in_a_script_list_item_are_followed_four_deep(depth, found):
    item = "(" * depth + "a" + ")" * depth
    text = f'const models = [{item}, "release-2"];\n'

    assert [place.value for place in scan_positions(text, ".js")] == found


def test_a_long_comment_before_a_comma_does_not_end_a_script_list():
    note = "/* " + "x" * 2_000 + " */"
    text = f'const models = ["release-2" {note}, "release-3"];\n'

    values = [place.value for place in scan_positions(text, ".js")]

    assert values == ["release-2", "release-3"]


def test_a_comment_at_a_line_end_of_python_that_does_not_parse_names_nothing(tmp_path):
    text = 'x = 1  # model: "release-2"\ndef (\n'

    assert _models(_found(tmp_path, "a.py", text)) == []


@pytest.mark.parametrize(
    "text",
    [
        'x = "#", {"model": "release-2"}\ndef (\n',
        'x = """\nissue #1""", {"model": "release-2"}\ndef (\n',
        "x = '''\nissue #1''', {'model': 'release-2'}\ndef (\n",
    ],
    ids=["string", "block", "literal-block"],
)
def test_a_hash_in_a_string_of_python_that_does_not_parse_hides_nothing(text):
    assert [place.value for place in scan_positions(text, ".py")] == ["release-2"]


def test_a_comment_in_cr_only_python_that_does_not_parse_ends_at_its_line():
    text = '# a\rmodel = "release-2"\rdef (\r'

    assert [place.value for place in scan_positions(text, ".py")] == ["release-2"]


def test_a_copy_of_a_script_already_scanned_takes_linear_time(assert_linear_time):
    def scan(text):
        scan_positions(text, ".ts")
        scan_positions((text + " ")[:-1], ".ts")  # equal, but another string

    def build(count):
        return "const models = [f(), " * count + "]" * count

    assert_linear_time(scan, build, 24_000)


@pytest.mark.parametrize(
    "line",
    ["a: { b: { c: { d: [1] } } },", 'match: /"/,'],
    ids=["five-deep", "regex-quote"],
)
def test_comment_lines_in_an_unmatched_list_item_are_read_once(line):
    notes = "".join(f"      // option {n}: note\n" for n in range(25))
    text = f'const models = [\n  pick({{\n{notes}      {line}\n  }}),\n  "gpt-4-32k",\n];\n'

    assert "gpt-4-32k" in [place.value for place in scan_positions(text, ".ts")]


@pytest.mark.parametrize(
    "text",
    [
        "models:\n  - &a codestral-2501\n",
        "models:\n  - !!str codestral-2501\n",
        'models:\n  - &a "codestral-2501"\n',
        "models: [&a codestral-2501]\n",
        "models: [!t &a 'codestral-2501', b-1]\n",
        "models: [a-1,\n  &a codestral-2501]\n",
    ],
)
def test_a_yaml_value_behind_an_anchor_or_tag_is_found(tmp_path, text):
    names = [name for name in _ids(tmp_path, "c.yaml", text) if name]

    assert "codestral-2501" in names
    assert not [name for name in names if name[0] in "&!\"'"]


@pytest.mark.parametrize(
    "text",
    [
        "models: {{a: {}zeta-9901}}\n",
        "models: {{a: {}'zeta-9901'}}\n",
        "models:\n  a: {}zeta-9901\n",
    ],
    ids=["flow-bare", "flow-quoted", "block"],
)
@pytest.mark.parametrize("decoration", ["&a ", "!t ", "!t &a "])
def test_a_yaml_entry_behind_an_anchor_or_tag_counts_as_without(
    tmp_path, text, decoration
):
    plain = _found(tmp_path, "c.yaml", text.format(""))
    decorated = _found(tmp_path, "c.yaml", text.format(decoration))

    assert plain["coverage"]["skipped"] == 1
    assert decorated["coverage"] == plain["coverage"]


@pytest.mark.parametrize(
    "flow",
    ["r: {model:\n codestral-2501}", "r: {a: b,\n  model: codestral-2501}"],
    ids=["next-line", "closing-brace"],
)
@pytest.mark.parametrize(
    "opening",
    ["a: '{{'", 'a: "{%"', "a: '{#'", "a: b  # {{"],
    ids=["expression", "statement", "template-comment", "yaml-comment"],
)
def test_a_double_brace_that_is_text_opens_no_template(tmp_path, opening, flow):
    text = f"{opening}\n{flow}\nb: '}}}} %}} #}}'\n"

    assert _ids(tmp_path, "c.yaml", text) == ["codestral-2501"]


@pytest.mark.parametrize(
    "text",
    [
        "r: {note: it's, model: 'codestral-2501'}\n",
        "[it's, {model: 'codestral-2501'}]\n",
    ],
    ids=["mapping", "list"],
)
def test_an_apostrophe_in_a_yaml_flow_hides_no_quoted_model(tmp_path, text):
    assert _ids(tmp_path, "c.yaml", text) == ["codestral-2501"]


def test_a_list_of_strings_over_two_lines_takes_linear_time(
    tmp_path, assert_linear_time
):
    assert_linear_time(
        lambda text: _found(tmp_path, "c.yaml", text),
        lambda count: "models: [\n" + ' "a\n b",\n' * count + "]\n",
        8_000,
    )


@pytest.mark.parametrize(
    "build",
    [
        lambda pairs: "model: {a: " + '"\\' * pairs + "\n",
        lambda pairs: "model: " + '\\"' * pairs + "\n",
        lambda pairs: "a: b # " + '\\"' * pairs + "\n",
    ],
    ids=["flow", "value", "comment"],
)
def test_a_yaml_line_of_escaped_quotes_takes_linear_time(
    tmp_path, assert_linear_time, build
):
    assert_linear_time(
        lambda text: _found(tmp_path, "c.yaml", text), build, 12_000, times=5.5
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('a: "x # y" # model: gpt-4\n', []),
        ('a: "it\\"s # x" # c\nmodel: gpt-4\n', ["gpt-4"]),
        ("a: \\\"x\nmodel: 'gpt-4' # \"\n", ["gpt-4"]),
    ],
    ids=["hash-in-a-string", "escaped-quote", "stray-quote"],
)
def test_a_yaml_quote_still_hides_what_is_in_its_string(tmp_path, text, expected):
    assert _ids(tmp_path, "c.yaml", text) == expected


def test_a_swap_keeps_the_anchor_and_tag_of_a_yaml_value():
    text = "models:\n  - &a codestral-2501\n  - !t 'codestral-2501'\n"

    spans, *_ = retirement_pr._id_spans(text, ".yaml")

    assert [text[a:b] for found in spans.values() for a, b in found] == [
        "codestral-2501",
        "codestral-2501",
    ]
    assert [text[a - 3 : a] for found in spans.values() for a, _ in found] == [
        "&a ",
        "t '",
    ]


@pytest.mark.parametrize(
    "value",
    [
        '"{{ include "chart.name" . }}"',
        "'{{ default 'x' .y }}'",
        '"{% if a == "b" %}x{% endif %}"',
        "'${{ a == 'b' }}'",
        '"{{ include "chart.name" .\n  }}"',
        '"{{ join " " .x\n  }}"',
    ],
    ids=["include", "default", "statement", "expression", "two-lines", "space"],
)
def test_a_template_with_its_own_quotes_stays_a_template(tmp_path, value):
    text = f"agent: {{\n  name: {value},\n  model: codestral-2501,\n  n: 2\n}}\n"

    assert _ids(tmp_path, "c.yaml", text) == ["codestral-2501"]


@pytest.mark.parametrize(
    ("text", "models"),
    [
        ("k: {{ x }}:\n    gpt-4o\n", ["gpt-4o"]),
        ("k: v\n  {% x\n  %}:\n    gpt-4o\n", []),
        ("k:\n  {# a\n}}:\ngpt-4o\n  c #}\n", []),
        ("{{a: gpt-4}{{x}}name: {{x}}\n- gpt-4\n", ["gpt-4", "gpt-4"]),
        (
            "env:\n- name: MODEL\n  {{ x }}: v\n  value: acme-large-2\n",
            ["acme-large-2"],
        ),
        (
            "env:\n- name: MODEL\n  b: {{ x }}\n  value: acme-large-2\n",
            ["acme-large-2"],
        ),
        (
            "env:\n- name: MODEL\n  {{- end }}\n  value: acme-large-2\n",
            ["acme-large-2"],
        ),
        ("env:\n  - name: MODEL\n- {{ x }}\n    value: acme-large-2\n", []),
        ("env:\n  - name: MODEL\n{{ x }}: v\n    value: acme-large-2\n", []),
        ("env:\n- name: {{ x }}\n  value: acme-large-2\n", []),
        (
            "note: |\n  {{ x }}: v\n  gpt-4o\nk: {{ x }}\nmodel: codestral-2501\n",
            ["codestral-2501"],
        ),
        ("note: |\n  a\n{{ x }}: v\n  gpt-4o\n", ["gpt-4o"]),
        (
            "{{ x }}:\r\n  gpt-4o\r\nk: {{ y }}\r\nmodel: codestral-2501\r\n",
            ["gpt-4o", "codestral-2501"],
        ),
        (
            "k: {{ x }}".ljust(4095) + "\n  gpt-4o\nmodel: codestral-2501\n",
            ["codestral-2501"],
        ),
        (
            "k: {{ x }}".ljust(4096) + "\n  gpt-4o\nmodel: codestral-2501\n",
            ["codestral-2501"],
        ),
        ("k: {{ x }} # why\n  gpt-4o\nmodel: codestral-2501\n", ["codestral-2501"]),
        ("k: {{ x }} # model: gpt-4\n", []),
        ("- {{ x }} # why\n  gpt-4o\n", []),
        ("{{ x }}: # why\n  gpt-4o\n", ["gpt-4o"]),
        ('k: "{{ x }} # no" # why\n  gpt-4o\n', []),
        (
            "env:\n- name: MODEL\n  k: {{ x }} # why\n  value: acme-large-2\n",
            ["acme-large-2"],
        ),
        ('"{{ x }}":\n  gpt-4o\n', ["gpt-4o"]),
        ('- "{{ x }}":\n  gpt-4o\n', ["gpt-4o"]),
        ('"{{ x }}": gpt-4o\n', ["gpt-4o"]),
        ('"{{ .Values.model }}":\n  acme-large-2\n', ["acme-large-2"]),
        ('"{{ .Values.model }}": acme-large-2\n', ["acme-large-2"]),
        ('"{{ include "a" . }}":\n  gpt-4o\n', ["gpt-4o"]),
        ("llm-{{ x }}:\n  gpt-4o\n", ["gpt-4o"]),
        ("- llm-{{ x }}:\n  gpt-4o\n", ["gpt-4o"]),
        ("llm-{{ x }}: gpt-4o\n", []),
        ("gpt-4o{{gpt-4}}:\n", ["gpt-4o{{gpt-4}}:"]),
        ("- gpt-4o{{x}}env:\n", ["gpt-4o{{x}}env:"]),
        ("model-{{ x }}:\n  acme-large-2\n", []),
        ("{# a\nxx#}model: codestral-2501\n", ["codestral-2501"]),
        ("{# a\nxx#}k{{ y }}:\n  gpt-4o\n", ["gpt-4o"]),
        ("{{ a\nxx}}k{{ y }}:\n  gpt-4o\n", ["gpt-4o"]),
    ],
    ids=[
        "value-ending-in-a-colon",
        "two-line-statement-key",
        "comment-over-a-key-end",
        "openers-that-do-not-close",
        "pair-around-a-templated-key",
        "pair-around-a-templated-value",
        "pair-around-a-control-line",
        "pair-ended-by-a-templated-item",
        "pair-ended-by-a-templated-key",
        "pair-with-a-templated-name",
        "block-string-above",
        "less-indented-than-a-block-string",
        "crlf",
        "line-under-the-length-limit",
        "line-at-the-length-limit",
        "comment-after-a-value",
        "model-in-a-comment",
        "comment-after-an-item",
        "comment-after-a-key",
        "hash-in-a-string",
        "pair-around-a-commented-line",
        "quoted-key",
        "quoted-key-in-an-item",
        "quoted-key-with-an-id",
        "quoted-model-key",
        "quoted-model-key-with-a-value",
        "quotes-inside-a-quoted-key",
        "prefixed-key",
        "prefixed-key-in-an-item",
        "prefixed-key-with-an-id",
        "key-that-is-read-as-a-value",
        "item-key-that-is-read-as-a-value",
        "prefixed-model-key",
        "key-after-a-comment-closer",
        "templated-key-after-a-comment-closer",
        "templated-key-after-an-expression-closer",
    ],
)
def test_lines_read_quickly_give_the_same_result(tmp_path, text, models):
    assert _ids(tmp_path, "c.yaml", text) == models


def test_a_block_mark_after_two_spaces_is_read(tmp_path):
    text = "models:\n  - &a  >-\n    codestral-2501\n"

    found = _found(tmp_path, "c.yaml", text)

    assert [model for _, model in _models(found)] == ["codestral-2501"]
    assert found["coverage"]["skipped"] == 0


def test_templates_closed_on_their_line_read_no_string_spans(tmp_path, monkeypatch):
    def read(text):
        raise AssertionError("string spans were read")

    monkeypatch.setattr(yaml_reader, "_text_spans", read)
    text = 'name: "{{ .Values.name }}"\n{% if x %} # {# c #}\nmodel: codestral-2501\n'

    assert _ids(tmp_path, "c.yaml", text) == ["codestral-2501"]


@pytest.mark.parametrize(
    "text",
    [
        "env:\n  - name: MODEL\n    value: acme-large-2\n",
        "env:\n- name: LLM_MODEL\n  value: 'acme-large-2'  # prod\n",
        'env:\n  - name: "OPENAI_MODEL_NAME"\n\n    value: acme-large-2\n',
        "env:\n  - {name: MODEL, value: acme-large-2}\n",
    ],
    ids=["plain", "quoted", "quoted-name", "flow"],
)
def test_kubernetes_env_pair_is_found(tmp_path, text):
    assert _ids(tmp_path, "d.yaml", text) == ["acme-large-2"]


@pytest.mark.parametrize(
    "text",
    [
        "env:\n  - name: MODEL_DIR\n    other: 1\n  - name: HOST\n    value: a-1\n",
        "env:\n  - name: MODEL\n    valueFrom:\n      value: a-1\n",
        "- name: MODEL\n- value: a-1\n",
        "env:\n  - name: MODEL_API_KEY\n    value: a-1\n",
        "a:\n  name: MODEL\nb:\n  value: a-1\n",
    ],
    ids=["other-item", "deeper", "next-item", "secret", "other-mapping"],
)
def test_a_value_that_is_not_paired_with_a_model_name_is_not_read(tmp_path, text):
    assert _ids(tmp_path, "d.yaml", text) == []


@pytest.mark.parametrize("suffix", ["ts", "js"])
@pytest.mark.parametrize(
    ("text", "ids"),
    [
        ('const model = options.model || "acme-1";', ["acme-1"]),
        ('call({ model: req.body?.model ?? pick(x) ?? "acme-1" });', ["acme-1"]),
        ('const model = fast ? "acme-1" : "acme-2";', ["acme-1", "acme-2"]),
        ('const model = m === "x-1" ? "acme-1" : other;', ["acme-1"]),
        ('const model = a\n  ? b\n    ? "a-1"\n    : "a-2"\n  : c;', ["a-1", "a-2"]),
        ('const model = process.env.M ? "a-1" : "a-2";', ["a-1", "a-2"]),
        ('const model = process.env.M || cfg.m || "acme-1";', ["acme-1"]),
        ('<Chat model={"acme-1"} />', ["acme-1"]),
        ('<Chat model={props.m || "acme-1"} />', ["acme-1"]),
        ('const model = ("acme-1");', ["acme-1"]),
        ('const model = (options.m || "acme-1") as string;', ["acme-1"]),
        ('const model = x || "gpt-" + size;', []),
        ('const model = x || "a-1".slice(1);', []),
        ('const model = (name) => "a-1";', []),
        ('const model = z.enum(["a-1"]);', []),
        ('const model = { kind: fast ? "a-1" : "a-2" };', []),
        ('const model = options.apiKey || "hunter-2";', []),
        ('const model = keys["API_KEY"] ?? "hunter-2";', []),
        ('const model = n > 1 ? "a-1" : "a-2";', ["a-1", "a-2"]),
        ('const model = n < 1 ? "a-1" : "a-2";', ["a-1", "a-2"]),
        ('const model = n >= 1.5 ? "a-1" : "a-2";', ["a-1", "a-2"]),
        ('const model = n <= -1 ? "a-1" : "a-2";', ["a-1", "a-2"]),
        ('const model = fast && "acme-1";', ["acme-1"]),
        ('const model = !fast ? "acme-1" : other;', ["acme-1"]),
        ('const model = x || !cfg.m && "acme-1";', ["acme-1"]),
        ('const model = pick(f(x)) || "acme-1";', ["acme-1"]),
    ],
)
def test_script_default_and_ternary_are_found(tmp_path, suffix, text, ids):
    assert _ids(tmp_path, f"a.{suffix}", text) == ids


@pytest.mark.parametrize(
    "text",
    [
        'const model = a > "x-1" ? other : b;',
        'const model = ("x-1" && y);',
        'const model = z || "x-1" && y;',
        'const model = useState<string>("x-1");',
    ],
)
def test_a_script_string_that_is_compared_is_not_read(tmp_path, text):
    assert _ids(tmp_path, "a.ts", text) == []


@pytest.mark.parametrize(
    "text",
    [
        'const model = apiKey && "hunter-2";',
        'const model = token > 1 || "hunter-2";',
        'const model = !apiKey || "hunter-2";',
    ],
)
def test_a_default_beside_a_secret_name_needs_a_bundled_id(tmp_path, text):
    assert _ids(tmp_path, "a.ts", text) == []
    assert _ids(tmp_path, "a.ts", text.replace("hunter-2", "gpt-4")) == ["gpt-4"]


@pytest.mark.parametrize(
    "line",
    [
        "MODELS=gpt-4,codestral-2405",
        'MODELS="gpt-4, codestral-2405"',
        "MODELS='gpt-4,codestral-2405,'",
        "MODELS=gpt-4,codestral-2405 # was one",
        'MODELS="gpt-4 , codestral-2405"',
        'MODELS="gpt-4,codestral-2405 "',
        'MODELS=" gpt-4, codestral-2405 , "',
    ],
)
def test_an_env_list_is_read_item_by_item(tmp_path, line):
    text = f"{line}\n"

    assert _ids(tmp_path, ".env.example", text) == ["gpt-4", "codestral-2405"]
    assert [
        text[position.start : position.end]
        for position in scan_positions(text, ".example")
        if position.kind == "reference"
    ] == ["gpt-4", "codestral-2405"]


@pytest.mark.usefixtures("table")
def test_fix_pr_swaps_one_item_of_an_env_list(tmp_path):
    done, failed, after = _apply(
        tmp_path, ".env.example", b'MODELS="gpt-gone-x, gpt-gone"\n'
    )

    assert [len(done), failed] == [1, []]
    assert after == b'MODELS="gpt-gone-x, gpt-new"\n'


def test_an_env_list_under_a_secret_key_is_not_split(tmp_path):
    text = "MODEL_API_KEY=hunter-2,zeta-9\n"  # pragma: allowlist secret

    report = _found(tmp_path, ".env.example", text)

    assert report["references"] == []
    assert "hunter-2" not in json.dumps(report)


@pytest.mark.parametrize(
    "text",
    [
        "- name: gpt-3.5-turbo\n  edit_format: diff\n",
        "- gpt-3.5-turbo\n",
        "weak: gpt-3.5-turbo  # old\n",
        "weak: &w gpt-3.5-turbo\n",
        "weak:\n  gpt-3.5-turbo\n",
        "pool: [a, gpt-3.5-turbo]\n",
        "- {name: gpt-3.5-turbo, size: 1}\n",
    ],
)
def test_an_unquoted_bundled_yaml_value_is_found_under_any_key(tmp_path, text):
    assert _ids(tmp_path, "c.yaml", text) == ["gpt-3.5-turbo"]


@pytest.mark.parametrize(
    "text",
    [
        "note: use gpt-3.5-turbo\n",
        "gpt-3.5-turbo: 1\n",
        "# gpt-3.5-turbo\n",
        "note: |\n  gpt-3.5-turbo\n  and more\n",
        "note: a long\n  gpt-3.5-turbo\n",
        'note: "a, gpt-3.5-turbo, b"\n',
        "name: acme-large-2\n",
    ],
)
def test_other_unquoted_yaml_text_is_not_a_bundled_value(tmp_path, text):
    assert _ids(tmp_path, "c.yaml", text) == []


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("a.py", 'DEFAULT_LLM = "codestral-2405"\n'),
        ("a.js", 'const DEFAULT_LLM = "codestral-2405";\n'),
        ("a.ts", "const DEFAULT_LLM = `codestral-2405`;\n"),
        ("a.json", '{"fallback": "codestral-2405"}\n'),
        ("a.toml", 'fallback = "codestral-2405"\n'),
        ("a.yaml", 'fallback: "codestral-2405"\n'),
        ("a.yaml", "fallback: codestral-2405\n"),
        ("a.yaml", "- codestral-2405\n"),
        ("a.yaml", "- &a codestral-2405\n"),
        ("a.yaml", "pool:\n  - &a codestral-2405\n"),
        ("a.yaml", "fallback:\n  codestral-2405\n"),
        ("a.yaml", "pool: [a, codestral-2405]\n"),
        ("a.yaml", "pool:\n  [a, codestral-2405]\n"),
        ("a.yaml", "pool: [\n  codestral-2405,\n  b,\n]\n"),
        ("a.yaml", "- {name: codestral-2405, size: 1}\n"),
        ("a.yaml", "r: {a: {b: codestral-2405}}\n"),
    ],
)
def test_bundled_id_is_found_under_any_key(tmp_path, name, text):
    report = _found(tmp_path, name, text)

    assert [
        (item["model"], item["retirement"]["status"]) for item in report["references"]
    ] == [("codestral-2405", "retired")]
    assert report["decision"] == "fail"


@pytest.mark.parametrize("route", ["azure", "azure_ai", "bedrock", "vertex_ai"])
@pytest.mark.parametrize(
    ("name", "text"),
    [("a.py", 'LLM = "{}/codestral-2405"\n'), ("a.yaml", "llm: {}/codestral-2405\n")],
)
def test_routed_id_is_counted(tmp_path, route, name, text):
    report = _found(tmp_path, name, text.format(route))

    assert report["coverage"]["unknown"] == 1
    assert report["decision"] != "fail"


@pytest.mark.parametrize(
    ("name", "text"),
    [("a.py", 'LLM = "docs/codestral-2405"\n'), ("a.yaml", "a: docs/codestral-2405\n")],
)
def test_an_id_behind_another_word_is_not_found(tmp_path, name, text):
    assert _found(tmp_path, name, text)["references"] == []


@pytest.mark.parametrize(
    "name", [".env.example", ".env.sample", ".env.template", ".env.dist"]
)
def test_env_template_is_read_and_env_file_is_not(tmp_path, name):
    text = (
        "# MODEL=codestral-2405\n"
        "export LLM_MODEL=codestral-2405\n"
        'FALLBACK="codestral-2405"  # old\n'
        "OTHER_MODEL=\n"
        "MODEL_API_KEY=not-a-model-1\n"
        "SUMMARY_MODEL = 'acme-large-2'\n"
    )
    for real in (".env", ".env.local", ".env.production"):
        (tmp_path / real).write_text(text, encoding="utf-8")

    report = _found(tmp_path, name, text)

    assert _models(report) == [
        (2, "codestral-2405"),
        (3, "codestral-2405"),
        (6, None),
    ]
    assert {item["path"] for item in report["references"]} == {name}


@pytest.mark.parametrize(
    ("route", "named"), [("openrouter", True), ("openrouter/mistralai", False)]
)
@pytest.mark.parametrize(
    ("name", "text"),
    [("a.py", 'LLM = "{}/codestral-2405"\n'), ("a.yaml", "llm: {}/codestral-2405\n")],
)
def test_a_bundled_id_behind_openrouter_is_found(tmp_path, route, named, name, text):
    report = _found(tmp_path, name, text.format(route))

    expected = f"{route}/codestral-2405" if named else None
    assert [item["model"] for item in report["references"]] == [expected]


@pytest.mark.parametrize("key", ["GREETING", "MODEL"])
@pytest.mark.parametrize("end", ["\n", "\r\n"])
def test_an_env_value_with_more_words_is_not_read(tmp_path, key, end):
    text = f"{key}=codestral-2405 was replaced{end}"

    assert _found(tmp_path, ".env.example", text)["references"] == []


@pytest.mark.parametrize("tail", ["", " ", " # note", "\t# note", "\r\n", " # a\r\n"])
def test_an_env_value_before_the_line_end_or_a_comment_is_read(tmp_path, tail):
    report = _found(tmp_path, ".env.example", f"MODEL=codestral-2405{tail}")

    assert [item["model"] for item in report["references"]] == ["codestral-2405"]


def test_a_place_read_twice_is_not_also_built_at_run_time(tmp_path):
    text = 'const model = c ? x.model : process.env.M || "codestral-2405"\n'

    report = _found(tmp_path, "a.js", text)

    assert [item["model"] for item in report["references"]] == ["codestral-2405"]
    assert report["coverage"]["runtime_built"] == 0


@pytest.mark.parametrize("tail", ["process.env.M", "process.env.M || cfg.m"])
def test_an_env_value_in_a_branch_without_a_default_is_counted(tmp_path, tail):
    report = _found(tmp_path, "a.js", f"const model = c ? x.model : {tail}\n")

    assert report["references"] == []
    assert report["coverage"]["runtime_built"] == 1


def test_a_repeated_id_is_judged_once(tmp_path, monkeypatch):
    calls = []

    def counted(*args):
        calls.append(args)
        return retirement_verdict(*args)

    monkeypatch.setattr("llm_preflight.scan.audit.retirement_verdict", counted)
    _found(tmp_path, "c.yaml", "model: codestral-2405\n")
    once = len(calls)
    calls.clear()

    report = _found(tmp_path, "c.yaml", "model: codestral-2405\n" * 50)

    assert len(report["references"]) == 50
    assert len(calls) == once > 0


def test_repeated_ids_keep_their_own_line_and_verdict(tmp_path):
    lines = [
        "model: codestral-2405",
        "model: codestral-2405@20240529",
        'note: "codestral-2405"',
        'other: "codestral-2405@20240529"',
    ] * 2
    alone = []
    for number, line in enumerate(lines, 1):
        (item,) = _found(tmp_path, "c.yaml", line + "\n")["references"]
        alone.append({**item, "line": number})

    references = _found(tmp_path, "c.yaml", "\n".join(lines) + "\n")["references"]

    assert references == alone
    statuses = [item["retirement"]["status"] for item in references]
    assert statuses == ["retired", "alias_unmapped"] * 4
    references[0]["retirement"]["status"] = "changed"
    assert references[1:] == alone[1:]


def test_a_changed_env_template_asks_for_a_review(tmp_path):
    for args in (
        ["init", "-q"],
        ["config", "user.email", "a@example.test"],
        ["config", "user.name", "a"],
    ):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
    (tmp_path / "README.md").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=tmp_path, check=True)
    (tmp_path / ".env.example").write_text("MODEL=codestral-2405\n", encoding="utf-8")

    plan = change_plan.git_change_plan(tmp_path, "HEAD")

    assert plan["requires_preflight_review"] is True


@pytest.mark.parametrize(
    ("suffix", "text"),
    [
        (".py", 'PRICES = {"gpt-4": 1}\nif llm == "gpt-4":\n    pass\n'),
        (".js", 'const p = {"gpt-4": 1};\nif (llm === "gpt-4") {}\n'),
        (".json", '{"gpt-4": 1, "if": "${{ x == \'gpt-4\' }}"}\n'),
        (".toml", '"gpt-4" = 1\nif = "${{ x == \'gpt-4\' }}"\n'),
        (".yaml", "\"gpt-4\": 1\ngpt-4: 2\nif: ${{ x == 'gpt-4' }}\n"),
        (".example", "# gpt-4\nPRICE_GPT=1\n"),
    ],
)
def test_a_known_id_in_a_comparison_or_key_is_not_swapped(suffix, text):
    spans, *_ = retirement_pr._id_spans(text, suffix)

    assert spans == {}


@pytest.mark.parametrize(
    "text",
    [
        "- name: Set the model\n  value: a-1\n",
        "- name: model config\n  value: a-1\n",
    ],
)
def test_a_name_of_several_words_pairs_no_value(tmp_path, text):
    assert _ids(tmp_path, "d.yaml", text) == []


def test_retirement_pr_swaps_an_id_in_an_env_template():
    swap = {"line": 1, "model": "codestral-2405", "replacement": "codestral-2508"}

    changed, applied = retirement_pr._swap_text(
        "MODEL=codestral-2405\n", ".example", [swap]
    )

    assert (changed, applied) == ("MODEL=codestral-2508\n", [True])


def test_a_bare_id_without_a_hyphen_needs_a_model_key(tmp_path):
    text = (
        "opt: [O0, O1, O2, O3]\nprimary: o3\nflags:\n  - O3\nlevel:\n  O1\n"
        "model: o3\nmodels: [o1]\n"
    )

    assert _read(tmp_path, "c.yaml", text) == [(7, "o3"), (8, "o1")]


def test_a_bare_id_without_a_hyphen_is_not_read_from_an_env_template(tmp_path):
    text = "OPT_LEVEL=O3\nMODEL=o3\n"

    assert _read(tmp_path, ".env.example", text) == [(2, "o3")]


def test_a_doubled_apostrophe_opens_no_string(tmp_path, monkeypatch):
    text = "step: {note: don''t use, default_model: gpt-4, mode: 'fast'}\n"
    (tmp_path / "c.yaml").write_text(text, encoding="utf-8")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path), "--ci"]
    )

    with pytest.raises(SystemExit) as exit_:
        cli.main()

    assert exit_.value.code == 1
    assert _ids(tmp_path, "c.yaml", text) == ["gpt-4"]


def test_a_doubled_apostrophe_inside_a_string_ends_nothing(tmp_path):
    text = "step: {note: 'x''y, default_model: gpt-4'}\n"

    assert _ids(tmp_path, "c.yaml", text) == []


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("c.yaml", "model_version: codestral-2501\n"),
        (".env.example", "MODEL_VERSION=codestral-2501\n"),  # pragma: allowlist secret
    ],
)
def test_a_bundled_id_under_a_descriptive_model_key_is_read(tmp_path, name, text):
    assert _ids(tmp_path, name, text) == ["codestral-2501"]


def test_a_routed_bundled_id_under_a_secret_key_is_reported(tmp_path):
    text = "first_pass_model: openai/gpt-4\nsecond_pass_model: openai/zeta-9\n"

    report = _found(tmp_path, "c.yaml", text)

    assert [item["line"] for item in report["references"]] == [1]
    assert "zeta-9" not in json.dumps(report)


@pytest.mark.parametrize(
    "item", ["{id: a}", "[a]", '{id: a, match: "x]"}', '{id: a, re: "[a-z]"}']
)
def test_a_list_is_read_past_an_item_in_brackets(tmp_path, item):
    assert _ids(tmp_path, "c.yaml", f"models: [{item}, gpt-4]\n") == ["gpt-4"]
    assert _ids(tmp_path, "c.yaml", f"pool: [{item}, gpt-4]\n") == ["gpt-4"]


@pytest.mark.parametrize(
    "item",
    ["{a: [{b: c}]}", "{id: it's}", "{id: a} # note\n ", "{a: " + "b" * 1000 + "}"],
    ids=["three-deep", "apostrophe", "comment", "too-long"],
)
def test_a_list_is_not_read_past_an_item_it_cannot_follow(tmp_path, item):
    assert _ids(tmp_path, "c.yaml", f"models: [{item}, gpt-4]\n") == []


@pytest.mark.parametrize("key", ["models", "pool"])
@pytest.mark.parametrize(
    ("item", "tail"),
    [
        ("${P}gpt-4", "gpt-4"),
        ("{{ p }}gpt-4", "gpt-4"),
        ("llama-{{ s }}b-instruct", "b-instruct"),
        ("${P} gpt-4", "gpt-4"),
        ("[a]gpt-4", "gpt-4"),
        ("[[${P}gpt-4]]", "gpt-4"),
    ],
)
def test_text_after_a_template_in_a_list_is_not_an_id(tmp_path, key, item, tail):
    for items in (item, f"{item}, gpt-4"):
        assert tail not in _ids(tmp_path, "c.yaml", f"{key}: [{items}]\n")


@pytest.mark.parametrize("key", ["models", "pool"])
@pytest.mark.parametrize("item", ["{{ a }}", "${M}", "{id: a} ", "[a]\t"])
def test_an_id_after_a_whole_template_item_is_found(tmp_path, key, item):
    assert _ids(tmp_path, "c.yaml", f"{key}: [{item}, gpt-4]\n") == ["gpt-4"]


@pytest.mark.parametrize("key", ["models", "pool"])
@pytest.mark.parametrize(
    "text",
    [
        "{key}:\n  - - gpt-4\n",
        "{key}:\n  - - - gpt-4\n",
        "{key}:\n  - [gpt-4]\n",
        "{key}: [[gpt-4], b]\n",
        "{key}: [[a], gpt-4]\n",
    ],
)
def test_an_id_in_a_list_inside_a_list_is_found(tmp_path, key, text):
    assert "gpt-4" in _ids(tmp_path, "c.yaml", text.format(key=key))


@pytest.mark.parametrize("quote", ['"', "'"])
@pytest.mark.parametrize(
    "item",
    [
        "{{id: a, match: {q}x]{q}}}",
        "{{id: a, match: {q}x[{q}}}",
        "{{id: a, match: {q}x, ]{q}}}",
        "{{{q}re{q}: {q}}}{q}}}",
        "{{id: a, match: !!str {q}x]{q}}}",
        "match: {q}x]{q}",
        "match: {q}x[{q}",
        "[it's, {q}]{q}]",
        "[rock 'n roll, {q}]{q}]",
    ],
)
def test_a_bracket_in_a_quoted_string_keeps_the_list_closed(tmp_path, item, quote):
    text = (
        f"models: [{item.format(q=quote)}, b]\n"
        f"note: {quote}x{quote}\n"
        "desc: works with a, gpt-4, b\n"
    )

    report = _found(tmp_path, "c.yaml", text)

    assert report["references"] == []
    assert all(found["line"] == 1 for found in report["unresolved"])


def test_an_id_below_its_key_in_a_flow_is_read(tmp_path):
    assert _ids(tmp_path, "c.yaml", "a: {primary:\n  gpt-4, b: 2}\n") == ["gpt-4"]
    assert _ids(tmp_path, "c.yaml", "a: {note: use\n  gpt-4, b: 2}\n") == []


def test_a_block_value_beside_a_model_name_is_read(tmp_path):
    text = "env:\n  - name: MODEL\n    value: |\n      gpt-4\n"

    assert _read(tmp_path, "d.yaml", text) == [(4, "gpt-4")]


@pytest.mark.parametrize(
    ("name", "text"),
    [
        (".env.example", "\ufeffMODEL=gpt-4\n"),
        ("c.yaml", "\ufeffdefault_model: gpt-4\n"),
        ("d.yaml", "\ufeffdefault_model: o3\n"),
    ],
)
def test_a_byte_order_mark_hides_no_first_line(tmp_path, name, text):
    assert len(_ids(tmp_path, name, text)) == 1


@pytest.mark.parametrize(
    "piece",
    [
        "models: [{a: b},\n",
        "models: [{\n",
        "models: [{a: 'b'},\n",
        "{a: '",
        'models: [{id: "${MODEL}"}]\n',
        'models: [{id: a, re: "[a-z]"}]\n',
        "models: [{id: 'a[0]'}]\n",
        'models: [{a: "]\n',
        'models: [a: "[",\n',
        "[{a: b},\n",
        '[{id: "${M}"}]\n',
        '[{a: "\\"\n',
    ],
)
def test_nested_and_unclosed_lists_take_linear_time(
    tmp_path, assert_linear_time, piece
):
    assert_linear_time(
        lambda text: _found(tmp_path, "c.yaml", text), lambda n: piece * n, 4_000
    )


def test_a_line_with_many_keys_takes_linear_time(tmp_path, assert_linear_time):
    assert_linear_time(
        lambda text: _found(tmp_path, "a.yaml", text),
        lambda n: "model: gpt-4o\n" + "a: [b], " * n + "\n",
        4_000,
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "args:\n  extra: one\n    [{a: b,\n  model: gpt-4o}]\n",
            [(4, "gpt-4o"), (4, "gpt-4o}]")],
        ),
        ("note: |\n  words\nimage: app\nmodel: gpt-4o\n", [(4, "gpt-4o")]),
        ("{% if x %}\nimage: app\n{% endif %}\nmodel: gpt-4o\n", [(4, "gpt-4o")]),
        ("claude-3-opus:\n  image: app\n", [(1, "claude-3-opus:")]),
        ("models:\n  image: app\n  other: gpt-4o\n", [(2, "app"), (3, "gpt-4o")]),
        ("env:\n- name: MODEL\nimage: app\nvalue: gpt-4o\n", [(4, "gpt-4o")]),
        ("- gpt-4o:\n", [(1, "gpt-4o:")]),
        ("k: [gpt-4o]\n", [(1, "gpt-4o")]),
        ("k:\n  gpt-4o\n", [(2, "gpt-4o")]),
        ("models:\n  k: v\n", [(2, "v")]),
        ("model_x:\n  - v\n", [(2, "v")]),
        ("- k: v\n  gpt-4o\n", [(2, "gpt-4o")]),
        ("name: MODEL\nvalue: x\n", [(2, "x")]),
        ("name: MODEL\n  - - k: v\nvalue: 'gpt-4o'\n", [(3, "gpt-4o")]),
        ("  name: MODEL\nk: ''\n  value: x\n", []),
        ("  k: {a: 1,\n k: v\n  }\n- gpt-4o:\n", [(4, "gpt-4o:")]),
        ("- |\n  - k:\n  - gpt-4o:\n", []),
        ("k: 'open\nk: 'q'\n  - gpt-4o:\n", [(3, "gpt-4o:")]),
        ("k: {{ x\nk: a: b\n  - gpt-4o\n{{- if x }}\n", [(3, "gpt-4o")]),
        ("k: > y\n  k: {value: o3, z: 1}\n  model: gpt-4o\n", [(3, "gpt-4o")]),
        ("name: MODEL\n  value: gpt-4o\n", [(2, "gpt-4o")]),
        ("name: MODEL\n- value: gpt-4o\n", [(2, "gpt-4o")]),
        ("k: |\n  name: MODEL\n  value: x\n", []),
        ("name: MODEL:\nvalue: x\n", []),
        ("name: gpt-4o\nvalue: x\n", [(1, "gpt-4o")]),
        ("name: MODEL\nvalue: a\n  gpt-4o\n", [(2, "a\n  gpt-4o")]),
        ("name: MODEL\nvalue: null\n", []),
        ("- name: MODEL \t\n  value: acme/custom-1\n", [(2, "acme/custom-1")]),
        ("- name: MODEL \u00a0\n  value: acme/custom-1\n", [(2, "acme/custom-1")]),
    ],
    ids=[
        "before-a-nested-list",
        "after-a-block-string",
        "inside-a-template-span",
        "a-known-id-as-a-bare-key",
        "below-a-listing-key",
        "after-an-env-name",
        "bare-key-in-a-list",
        "known-id-in-a-flow",
        "known-id-below-a-key",
        "entry-below-models",
        "item-below-a-model-key",
        "text-below-an-item",
        "env-pair",
        "env-pair-around-nested-items",
        "env-name-left-behind",
        "after-an-open-flow",
        "inside-a-block-item",
        "after-an-open-string",
        "after-an-open-template",
        "flow-below-a-block-mark",
        "value-in-another-column",
        "value-as-a-new-item",
        "pair-inside-a-block-string",
        "name-that-ends-in-a-colon",
        "known-id-as-the-name",
        "value-over-the-next-line",
        "null-value",
        "name-before-a-space-and-a-tab",
        "name-before-a-no-break-space",
    ],
)
def test_ordinary_lines_change_no_position(text, expected):
    found = scan_positions(text, ".yaml")

    assert [(p.line, p.value) for p in found] == expected


_ENTRY = (
    '- id: item\n  tags: [x, y, {z: 1}]\n  title: "a quoted text"\n'
    "  note: some plain text\n  env:\n  port: 80\n"
)


@pytest.mark.parametrize(
    ("block", "blocks", "limit"),
    [(_ENTRY, 300, 10), ("- some text\n", 1_000, 29)],
    ids=["entries", "list-of-text"],
)
def test_an_ordinary_yaml_file_takes_few_calls_per_line(
    count_calls, block, blocks, limit
):
    text = "model: gpt-4o\n" + block * blocks
    scan_positions(text, ".yaml")  # imports and caches are not counted

    calls = count_calls(lambda: scan_positions(text, ".yaml"))

    assert calls / text.count("\n") < limit


def _calls_per_line_of(count_calls, text, only=None):
    scan_positions(text, ".yaml")  # imports and caches are not counted

    calls = count_calls(lambda: scan_positions(text, ".yaml"), only=only)

    return calls / text.count("\n")


def test_a_pair_of_name_and_value_takes_few_calls_per_line(count_calls):
    text = "- name: MODEL\n  value: gpt-4o\n" * 300

    assert _calls_per_line_of(count_calls, text) < 35


def test_a_key_before_a_bracket_is_judged_without_a_call(count_calls):
    text = "models: [{a: 'b'},\n" * 300

    assert _calls_per_line_of(count_calls, text) < 73


def test_a_yaml_file_without_a_plain_model_value_is_searched_once(count_calls):
    text = "models: [{a: 'b'},\n" * 300

    assert _calls_per_line_of(count_calls, text, only="finditer") < 2.5


def test_strings_behind_the_keys_are_not_located(count_calls):
    text = "models: [{a: 'b c'},\n" * 300
    scan_positions(text, ".yaml")

    assert count_calls(lambda: scan_positions(text, ".yaml"), only="span") == 0


def test_brackets_where_no_node_starts_are_not_walked(count_calls):
    text = "model: gpt-4o\n" + "[{a: 'b'},\n" * 300
    scan_positions(text, ".yaml")

    calls = count_calls(lambda: scan_positions(text, ".yaml"), only="finditer")

    # One search for keys, none for brackets.
    assert calls / text.count("\n") < 1.5


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("model: x\n[{a: 'b'},\n  gpt-4o\n", [(1, "x"), (3, "gpt-4o")]),
        ("k:\n[{a: 'b'},\n  model: o3}]\n", [(3, "o3")]),
        ("k: 1\n[{a: &x '['},\nmodels: [o3]\n", [(3, "o3")]),
        ("k: 1\n[{a: 'b'}, {c: '\nd', e: ']'},\nmodel: o3\n", [(4, "o3")]),
    ],
    ids=["text-below", "node-may-start", "anchored-string", "open-string"],
)
def test_lines_that_open_nothing_change_no_position(text, expected):
    found = scan_positions(text, ".yaml")

    assert [(p.line, p.value) for p in found] == expected


def test_a_list_that_opens_on_a_collection_is_not_searched(count_calls):
    text = "model: gpt-4o\nx: [\n" + "[{a: 'b'},\n" * 300
    scan_positions(text, ".yaml")

    calls = count_calls(lambda: scan_positions(text, ".yaml"), only="finditer")

    # One walk of the brackets and one search for keys, none for list items.
    assert calls / text.count("\n") < 2.5


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("x: [\n[{a: 'b'},\ngpt-4o,\n", [(3, "gpt-4o")]),
        ("k:\n[[gpt-4o], gpt-4o]\n", [(2, "gpt-4o"), (2, "gpt-4o")]),
        ("k:\n[{a: 1}, gpt-4o]\n", [(2, "gpt-4o")]),
    ],
    ids=["text-below", "nested-list", "after-a-mapping"],
)
def test_a_list_of_collections_is_read_where_it_closes(text, expected):
    found = scan_positions(text, ".yaml")

    assert [(p.line, p.value) for p in found] == expected


@pytest.mark.parametrize(
    ("head", "piece", "tail"),
    [
        ("k: model\n[", "a ", ""),
        ("k: model\n[", "1, ", "2],"),
        ("k: model\n[", "a: '', ", ""),
        ("model: m\nk: [", "{a}, ", "b]"),
    ],
    ids=["words", "numbers", "strings", "nested"],
)
def test_a_long_line_is_not_held_in_backtracking_states(head, piece, tail):
    text = head + piece * 50_000 + tail + "\n"
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        scan_positions(text, ".yaml")
        peak = tracemalloc.get_traced_memory()[1] - before
    finally:
        tracemalloc.stop()

    assert peak < 40 * len(text), f"{peak / len(text):.0f} bytes per character"


# What goes before the ID, what goes after its first line, and the further line.
_GOES_ON = {
    "block-value": ("{key}: ", "\n", "  is great\n"),
    "list-item": ("{key}:\n- ", "\n", "  is great\n"),
    "nested-item": ("{key}:\n- - ", "\n", "    is great\n"),
    "below-its-key": ("{key}:\n  ", "\n", "  is great\n"),
    "anchor": ("{key}: &a ", "\n", "  is great\n"),
    "route": ("{key}: openai/", "\n", "  is great\n"),
    "env-value": ("env:\n- name: {key}\n  value: ", "\n", "    is great\n"),
    "flow-mapping": ("x: {{{key}: ", "\n", "  is great}}\n"),
    "flow-list": ("{key}: [", "\n", "  is great]\n"),
}


@pytest.mark.parametrize("gap", ["", "\n"], ids=["next-line", "after-blank"])
@pytest.mark.parametrize("key", ["note", "model"])
@pytest.mark.parametrize("shape", _GOES_ON)
def test_a_plain_yaml_value_that_goes_on_is_not_a_model(tmp_path, shape, key, gap):
    head, end, rest = _GOES_ON[shape]
    text = head.format(key=key) + "gpt-4" + end + gap + rest.replace("}}", "}")

    assert _ids(tmp_path, "c.yaml", text) == []


@pytest.mark.parametrize("gap", ["", "\n"], ids=["next-line", "after-blank"])
@pytest.mark.parametrize("shape", _GOES_ON)
def test_a_value_that_goes_on_at_a_model_key_is_skipped(tmp_path, shape, gap):
    head, end, rest = _GOES_ON[shape]
    key = "MODEL" if shape == "env-value" else "model"
    text = head.format(key=key) + "gpt-4" + end + gap + rest.replace("}}", "}")

    report = _found(tmp_path, "c.yaml", text)

    assert (report["references"], report["coverage"]["skipped"]) == ([], 1)


@pytest.mark.parametrize(
    "text",
    [
        "note: gpt-4\n  # about it\nx: 1\n",
        "note: gpt-4 # about it\n  is great\n",
        "note: gpt-4\n  # about it\n",
        "model: gpt-4\nother: 1\n",
        "a:\n  model: gpt-4\n  other: 1\n",
        "models:\n- gpt-4\n- b\n",
        "a:\n  models:\n    - gpt-4\nb: 1\n",
        "model: gpt-4\n---\nx: 1\n",
        "model: gpt-4",
        "model: gpt-4\n\n\n",
        "model: gpt-4\r\nother: 1\r\n",
        "x: {model: gpt-4\n  , y: 1}\n",
        "x: {model: gpt-4\n  }\n",
        "model: [gpt-4\n  , b]\n",
        "note: gpt-4\n  {{- if .x }}\n",
        "note: gpt-4\n  {% if x %}\n",
        "note: gpt-4\n  deeper: 1\n",
        "note: gpt-4\n  <<: *a\n",
        "model:\n  gpt-4\nother: 1\n",
        "models:\n  -\n    gpt-4\n  - b\n",
        "notes:\n  -\n    gpt-4\n  - b\n",
        "models:\n  - &a\n    gpt-4\n  - b\n",
        "models:\n  - !!str\n    gpt-4\n  - b\n",
        "models:\n  - -\n      gpt-4\n    - b\n",
        "models:\n-\n  gpt-4\n- b\n",
        "m:\n  ? a\n  :\n    gpt-4\n  ? b\n  : c\n",
        "m:\n  ?\n    gpt-4\n  : c\n",
        "m:\n  - {{ x }}:\n      gpt-4\n  - b\n",
        "models:\n  - {{ x }}:\n      gpt-4\n  - b\n",
        "m:\n  - {{ x }}: &a\n      gpt-4\n  - b\n",
        "m:\n  - {{ x # y }}:\n      gpt-4\n  - b\n",
        "m:\n  - {{ x }}: # {{ y }}: z\n      gpt-4\n  - b\n",
        "m:\n  - {{ x }}:\n\n      gpt-4\n\n  - b\n",
        "m:\n  - {{ x\n     }}:\n      gpt-4\n  - b\n",
        "m:\n  - a:\n      c\n{{ if x }}  - k:\n      gpt-4\n  - b\n",
        "m:\n  b:\n{{ if x }}  - k:\n      gpt-4\n  - b\n",
        "m:\n  b:\n{% if x %}  - k:\n      gpt-4\n  - b\n",
        "a:\n    b:\n{{ if x }}    - k:\n        gpt-4\n    - b\n",
        "m:\n  b:\n{{ if x }}- k:\n      gpt-4\n  - b\n",
        "m:\n  - a:\n      c\n{{ if x }}    k:\n      gpt-4\n  - b\n",
        "m:\n  - {{ x }} k:\n      gpt-4\n  - b\n",
        "m:\n  - {{ x }} {{ y }}:\n      gpt-4\n  - b\n",
        "m:\n  - {{ x }}:v1:\n      gpt-4\n  - b\n",
        "m:\n  - {{ x }}:{{ y }}:\n      gpt-4\n  - b\n",
        "m:\n  - a: 1\n    {{ x }} k:\n      gpt-4\n  - b\n",
        "m:\n  b:\n  {{ if x }}  - k:\n      gpt-4\n  - b\n",
        "m:\n  - a:\n      c\n  {{ if x }}- k:\n      gpt-4\n  - b\n",
        "m:\n  - model: |\n      t\n{{ if x }}  - k:\n      gpt-4\n  - b\n",
        "a:\n    - c:\n        1\n  {% if x %}    k:\n        gpt-4\n    - b\n",
        "m:\n    - model: |\n        t\n  {{ if x }}    k:\n        gpt-4\n    - b\n",
        "a:\n    - c:\n        1\n  {% if x %}  {% if y %}  k:\n        gpt-4\n    - b\n",
        "m:\n  - [a]:\n      gpt-4\n  - b\n",
        "m:\n  - [[ x ]]:\n      gpt-4\n  - b\n",
        "m:\n  - {a: b}:\n      gpt-4\n  - b\n",
        "m:\n  - [a]: &x\n      gpt-4\n  - b\n",
        "m:\n  - [a]:\n\n      gpt-4\n\n  - b\n",
        "m:\n  - a: 1\n{{ if x }}  - k:\n      gpt-4\n  - b\n",
        "m:\n  - a: 1\n{{ if x }}  - k:\n      gpt-4\n\n  - b\n",
        "m:\n  - a: 1\n{{ if x }}  -\n      gpt-4\n  - b\n",
        "m:\n  - model: |\n      t\n  - {{ if x }}  - k:\n          gpt-4\n      - b\n",
        "m:\n  - {{ x\n}}:\n      gpt-4\n  - b\n",
        "m:\n  - {{ x\n}} k:\n      gpt-4\n  - b\n",
        "m:\n  - {{ x\n  y\n}}:\n      gpt-4\n  - b\n",
        "m:\n{{ if x\n}}  - k:\n      gpt-4\n  - b\n",
        "m:\r\n  - {{ x\r\n}}:\r\n      gpt-4\r\n  - b\r\n",
        "m:\n  - {# note\n#} k:\n      gpt-4\n  - b\n",
        "m:\n  - {# note\n#}:\n      gpt-4\n  - b\n",
        "m:\r\n  - {# note\r\n#} k:\r\n      gpt-4\r\n  - b\r\n",
        "{# note\n#} model: gpt-4\n",
        "{# note\n  x #} model: gpt-4\n",
        "{# note\n#} {model: gpt-4}\n",
        "models:\n  {# note\n#}\n  - gpt-4\n",
        "m:\n  - {{ if x }} -\n      gpt-4\n  - b\n",
        "m:\n  - {{ x }} ?\n      gpt-4\n  - b\n",
        "m:\n  - {{ if x }} - # c\n      gpt-4\n  - b\n",
        "m:\n  - a: 1\n{{ if x }}  - # c\n      gpt-4\n  - b\n",
    ],
)
def test_a_whole_id_before_another_line_is_still_reported(tmp_path, text):
    assert _ids(tmp_path, "c.yaml", text) == ["gpt-4"]


@pytest.mark.parametrize("key", ["models", "notes"])
@pytest.mark.parametrize("first", ["-", "- # first", "- &a", "- !!str", "- -"])
def test_each_id_below_a_lone_marker_is_reported(tmp_path, key, first):
    pad = "      " if first == "- -" else "    "
    text = f"{key}:\n  {first}\n{pad}gpt-4\n  {first}\n{pad}gpt-5\n"

    assert _ids(tmp_path, "c.yaml", text) == ["gpt-4", "gpt-5"]


@pytest.mark.parametrize(
    "text",
    [
        "models:\n  -\n    gpt-4\nx: 1\n",
        "models:\n  -\n    gpt-4\n  - gpt-5\n",
    ],
)
def test_a_lone_marker_is_no_value_that_goes_on(tmp_path, text):
    report = _found(tmp_path, "c.yaml", text)

    assert report["coverage"]["skipped"] == 0


@pytest.mark.parametrize("first", ["- &a", "- !!str"])
def test_an_anchor_or_tag_alone_does_not_take_the_id_below(tmp_path, first):
    text = f"models:\n  {first}\n    gpt-4\n"

    values = [p.value for p in scan_positions(text, ".yaml")]

    assert values == [first[2:], "gpt-4"]


@pytest.mark.parametrize("marker", ["-", "- &a", "?"])
def test_a_value_below_a_lone_marker_that_goes_on_is_not_a_model(tmp_path, marker):
    text = f"notes:\n  {marker}\n    gpt-4\n    is great\n"

    assert _ids(tmp_path, "c.yaml", text) == []


@pytest.mark.parametrize(
    "text",
    [
        "a:\n      deep:\n        1\n{{ x }}:\n  gpt-4\n  is great\n",
        "m:\n  - {{ x }}:\n      gpt-4\n      is great\n  - b\n",
        "a:\n      deep:\n        1\n  {{ x }} name:\n    gpt-4\n    is great\n",
        "model: |\n  foo\n{{ if x }}  - k:\n      gpt-4\n      is great\n",
        "a:\n      deep:\n        1\n{{ x }} name:\n  gpt-4\n  is great\n",
        "a:\n      deep:\n        1\n[a]:\n  gpt-4\n  is great\n",
        "a:\n      deep:\n        1\n{{ x\n      }}:\n  gpt-4\n  is great\n",
        "m:\n  - [a]:\n      gpt-4\n      is great\n  - b\n",
        "m:\n{{ if x }}  - k:\n      gpt-4\n      is great\n",
        "m:\n  - {{ x\n}}:\n      gpt-4\n      is great\n",
        "{{ x }}    name:\n  gpt-4\n  is great\n",
        "m:\n  - {{ x }} -\n      gpt-4\n      is great\n  - b\n",
        "{# note\n#} # model: gpt-4\n",
        "m:\n  - a:\n      deep:\n        1\n  - {{ if x }} -\n      gpt-4\n      is great\n",
        "m:\n  - a:\n      deep:\n        1\n  - {{ x }} ?\n      gpt-4\n      is great\n",
        "m:\n  - a:\n      deep:\n        1\n  - {{ if x }} - # c\n      gpt-4\n      is great\n",
        "m:\n  - a:\n      deep:\n        1\n{{ if x }}  -\n      gpt-4\n      is great\n",
        "m:\n  - a:\n      deep:\n        1\n  - {# c\n#} - &a\n      gpt-4\n      is great\n",
        "m:\n  - a:\n      deep:\n        1\n  - {{ x }} -\n    gpt-4\n    is great\n",
        "m:\n  - a:\n      deep:\n        1\n  - {{ x }} ?\n   gpt-4\n   is great\n",
        "m:\n  - a:\n      deep:\n        1\n  - - {{ x }} -\n      gpt-4\n      is great\n",
        "m:\n  - a:\n      deep:\n        1\n  - {{ x\n}} -\n    gpt-4\n    is great\n",
    ],
    ids=[
        "after-a-deeper-key",
        "list-item",
        "indented-gap",
        "after-a-block",
        "spaced-key",
        "bracket-key",
        "two-line-key-after-deeper",
        "bracket-key-item",
        "marker-after-template",
        "two-line-key-item",
        "wide-gap",
        "marker-after-template-in-an-item",
        "comment-after-a-closer",
        "item-marker-after-a-deeper-key",
        "item-question-mark-after-a-deeper-key",
        "item-marker-and-comment-after-a-deeper-key",
        "line-start-marker-after-a-deeper-key",
        "anchor-after-a-closer-after-a-deeper-key",
        "less-indented-after-a-marker",
        "less-indented-after-a-question-mark",
        "less-indented-after-two-markers",
        "less-indented-after-a-two-line-template",
    ],
)
def test_a_value_below_a_templated_key_that_goes_on_is_not_a_model(tmp_path, text):
    assert _ids(tmp_path, "c.yaml", text) == []


def test_the_rest_of_a_list_item_is_no_item(tmp_path):
    assert _ids(tmp_path, "c.yaml", "models: [we use\n  gpt-4, b]\n") == []


@pytest.mark.parametrize(
    "text",
    ["note: gpt-gone\n  is great\n", "model: gpt-gone\n  is great\n"],
    ids=["other-key", "model-key"],
)
@pytest.mark.usefixtures("table")
def test_retirement_pr_leaves_a_value_that_goes_on(tmp_path, text):
    done, _, data = _apply(tmp_path, "c.yaml", text.encode())

    assert not done and data == text.encode()


@pytest.mark.parametrize(
    ("build", "size"),
    [
        (lambda size: "note: gpt-4\n  is great\n" * size, 4_000),
        (lambda size: "note: gpt-4\n" + "\n" * size + "  is great\n", 80_000),
        (lambda size: "k: model\nmodel: [a\n" + "  b\n" * size + "]\n", 8_000),
        (lambda size: "model: {a: b\n" + "  c\n" * size + "}\n", 8_000),
        (lambda size: "- {{ x }}:\n    gpt-4\n" * size, 4_000),
        (lambda size: "- {{ x }} k:\n    gpt-4\n" * size, 4_000),
        (lambda size: "{{ x }}" + ":a" * size + ":\n  gpt-4\n", 40_000),
        (lambda size: "- {{ x\n}}:\n    gpt-4\n- b\n" * size, 4_000),
        (lambda size: "- {{ x\r}}:\r    gpt-4\r- b\r" * size, 4_000),
        (lambda size: "{{ a\n}} " * size + "k:\n  gpt-4\n", 20_000),
        (lambda size: "{{ x }}" + " -" * size + "\n  gpt-4\n", 40_000),
        (lambda size: "&{{ a\n" + "}}: &{{ a\n" * size + "}}:\n  gpt-4\n", 1_000),
        (lambda size: "!{{ a\n" + "}}: !{{ a\n" * size + "}}:\n  gpt-4\n", 1_000),
        (
            lambda size: "&{{ a\n" + "}} {{ b\n}}: &{{ a\n" * size + "}}:\n  gpt-4\n",
            1_000,
        ),
    ],
    ids=[
        "many-values",
        "blank-run",
        "list-without-commas",
        "mapping-without-commas",
        "templated-keys",
        "spaced-templated-keys",
        "colons-in-a-templated-key",
        "two-line-templated-keys",
        "two-line-keys-with-cr",
        "chained-openers",
        "markers-after-a-template",
        "anchors-between-templates",
        "tags-between-templates",
        "anchors-on-every-other-line",
    ],
)
def test_values_that_go_on_take_linear_time(tmp_path, assert_linear_time, build, size):
    assert_linear_time(lambda text: _found(tmp_path, "c.yaml", text), build, size)


@pytest.mark.parametrize(
    "text",
    [
        "models:\n  - {# note\n#} k: v\n  - my-model-9\n",
        "models:\n  -\n  {# note\n#} k: v\n  - my-model-9\n",
        "env:\n  - name: MODEL\n    {# note\n#} k: v\n    value: my-model-9\n",
    ],
    ids=["list", "list-after-a-marker", "env-pair"],
)
def test_the_line_that_closes_a_comment_ends_nothing(tmp_path, text):
    assert _ids(tmp_path, "c.yaml", text) == ["my-model-9"]


def _expression(condition):
    return "if: ${{ " + condition + " }}\n"


@pytest.mark.parametrize(
    "suffix, text",
    [
        (".yaml", _expression("('gpt-4') == m")),
        (".yaml", _expression("m == ('gpt-4')")),
        (".yaml", _expression("m != (('gpt-4'))")),
        (".yaml", _expression("( ( 'gpt-4' ) ) != m")),
        (".yaml", _expression("!('gpt-4') == m")),
        (".yaml", _expression("a && ('gpt-4') == m")),
        (".yaml", _expression("(('gpt-4') == m)")),
        (".yaml", _expression("a and ('gpt-4') == m")),
        (".yaml", _expression("a or (('gpt-4')) == m")),
        (".yaml", _expression("not ('gpt-4') == m")),
        (".yaml", _expression("'x' if ('gpt-4') == m else 'y'")),
        (".yaml", "if: \"${{ ('gpt-4') == m }}\"\n"),
        (".yaml", "if: >-\n  ${{ m == (\n    'gpt-4'\n  ) }}\n"),
        (".json", '{"if": "${{ (\'gpt-4\') == m }}"}'),
        (".toml", "if = \"${{ m == ('gpt-4') }}\"\n"),
    ],
)
def test_a_parenthesized_id_compared_in_an_expression_is_not_swapped(suffix, text):
    spans, named, _ = retirement_pr._id_spans(text, suffix)

    assert not any(spans.values())
    assert {model for _, model in named} == {"gpt-4"}


@pytest.mark.parametrize(
    "condition",
    [
        "('gpt-4')",
        "m == 'x' && ('gpt-4') || 'b'",
        "('gpt-4') || m == 'x'",
        "(a || 'gpt-4') == m",
        "m == ('gpt-4' || a)",
        "f('gpt-4') == m",
        "f ('gpt-4') == m",
        "m == f(('gpt-4'))",
        "contains('gpt-4', m) == true",
        "land('gpt-4') == m",
        "x.is('gpt-4') == m",
        "x. not ('gpt-4') == m",
        "a and ('gpt-4')",
    ],
)
def test_a_parenthesized_id_used_in_an_expression_is_still_swapped(condition):
    spans, *_ = retirement_pr._id_spans(_expression(condition), ".yaml")

    assert any(spans.values())


def test_only_the_used_id_beside_a_parenthesized_comparison_is_swapped():
    text = "model: ${{ m == ('gpt-4') && 'gpt-4' || 'b' }}\n"

    spans, *_ = retirement_pr._id_spans(text, ".yaml")

    assert [start for found in spans.values() for start, _ in found] == [
        text.rindex("gpt-4")
    ]


def _quoted_expression(condition):
    """An expression in a single-quoted YAML value, its quotes doubled."""
    return "if: '${{ " + condition.replace("'", "''") + " }}'\n"


@pytest.mark.parametrize(
    "text",
    [
        _quoted_expression("'gpt-4' == m"),
        _quoted_expression("m == 'gpt-4'"),
        _quoted_expression("m != 'gpt-4'"),
        _quoted_expression("'gpt-4' != m"),
        _quoted_expression("'gpt-4'==m"),
        _quoted_expression("('gpt-4') == m"),
        _quoted_expression("m != (('gpt-4'))"),
        _quoted_expression("'gpt-4' == ''"),
        _quoted_expression("'' == 'gpt-4'"),
        _quoted_expression("a && 'gpt-4' == m"),
        "- '${{ m == ''gpt-4'' }}'\n",
        "on: {if: '${{ m == ''gpt-4'' }}'}\n",
        "if: '${{ m ==\n  ''gpt-4'' }}'\n",
    ],
)
def test_an_id_compared_in_a_single_quoted_expression_is_not_swapped(text):
    spans, named, _ = retirement_pr._id_spans(text, ".yaml")

    assert not any(spans.values())
    assert {model for _, model in named} == {"gpt-4"}


@pytest.mark.parametrize(
    "condition",
    [
        "'gpt-4'",
        "m == 'x' && 'gpt-4' || 'b'",
        "'gpt-4' || m == 'x'",
        "f('gpt-4') == m",
        "contains('gpt-4', m) == true",
        "(a || 'gpt-4') == m",
        "m == ('gpt-4' || a)",
    ],
)
def test_an_id_used_in_a_single_quoted_expression_is_still_swapped(condition):
    spans, *_ = retirement_pr._id_spans(_quoted_expression(condition), ".yaml")

    assert any(spans.values())


def test_only_the_used_id_beside_a_single_quoted_comparison_is_swapped():
    text = "model: '${{ m == ''gpt-4'' && ''gpt-4'' || ''b'' }}'\n"

    spans, *_ = retirement_pr._id_spans(text, ".yaml")

    assert [start for found in spans.values() for start, _ in found] == [
        text.rindex("gpt-4")
    ]


@pytest.mark.parametrize(
    ("call", "found"),
    [
        ('m = settings.get("model", "zeta-7b")', [(2, None)]),
        ('m = settings.get("model")', []),
        # Only a lookup's first argument says what its default is.
        ('m = field("model", default="zeta-7b")', []),
    ],
)
def test_the_default_of_a_model_lookup_is_read_only_when_there_is_one(
    tmp_path, call, found
):
    assert _models(_found(tmp_path, "app.py", f"import os\n{call}\n")) == found


def test_an_sdk_model_call_without_its_argument_does_not_stop_the_reader(tmp_path):
    source = (
        "import google.generativeai as genai\n"
        "a = genai.GenerativeModel()\n"
        'b = genai.GenerativeModel("gemini-2.5-flash")\n'
    )

    assert _models(_found(tmp_path, "app.py", source)) == [(3, "gemini-2.5-flash")]


@pytest.mark.parametrize(
    ("text", "lines"),
    [
        # The next line, indented deeper, makes one value of both.
        ("gpt-4.1\n - a\n", []),
        (" [a,\n-\n - gpt-4.1\n", []),
        ("model: {{\n {{ x }}model: gpt-4.1\n gpt-4.1\n", [2]),
        # A `}}:` inside a block scalar is its text, and so is what follows.
        ("  {{\nk: >\n    -}}:\n  gpt-4.1\n", []),
        # A key that only ends a template does not stop the reader.
        ("{{\n}}:\nmodel: gpt-4.1\n", [3]),
    ],
)
def test_yaml_text_that_holds_no_model_of_its_own_reports_none(tmp_path, text, lines):
    report = _found(tmp_path, "values.yaml", text)

    found = [item for item in report["references"] if item["model"] == "gpt-4.1"]
    assert [item["line"] for item in found] == lines


@pytest.mark.parametrize(
    "lone",
    [["&m"], ["!!str"], ["&m !!str"], ["&m # c"], ["&m", "!!str"]],
    ids=["anchor", "tag", "both", "comment", "two-lines"],
)
@pytest.mark.parametrize("mark", [">-", "|"])
@pytest.mark.parametrize(
    ("head", "first", "column"),
    [
        ("model:\n", "  ", 2),
        ("models:\n", "  - ", 4),
        ("models:\n", "  - - ", 6),
        ("env:\n  - name: MODEL\n    value:\n", "      ", 6),
    ],
    ids=["next-line", "item", "nested-item", "name-value"],
)
def test_a_block_below_a_lone_anchor_or_tag_is_read(
    tmp_path, lone, mark, head, first, column
):
    rest = [" " * column + line for line in [*lone[1:], mark]]
    lines = [first + lone[0], *rest, " " * (column + 2) + "codestral-2405"]
    text = head + "\n".join(lines) + "\n"

    found = _found(tmp_path, "c.yaml", text)

    assert _models(found) == [(len(text.splitlines()), "codestral-2405")]
    assert found["coverage"]["skipped"] == 0


@pytest.mark.parametrize(
    ("text", "line"),
    [
        ("model:\n  &m\n\n  # why\n  >-\n    codestral-2405\n", 6),
        ("model: &m\n  !!str\n  >-\n    codestral-2405\n", 4),
    ],
    ids=["blank-and-comment", "anchor-after-key"],
)
def test_a_block_further_below_a_lone_anchor_is_read(tmp_path, text, line):
    found = _found(tmp_path, "c.yaml", text)

    assert _models(found) == [(line, "codestral-2405")]
    assert found["coverage"]["skipped"] == 0


@pytest.mark.parametrize(
    "text",
    [
        "model:\n  &m\n  >-\n    claude-2.1\n",
        "model:\n  !!str\n  >-\n    claude-2.1\n",
        "model:\n  &m\n  |\n    claude-2.1\n",
        "models:\n  - &m\n    >-\n      claude-2.1\n",
    ],
    ids=["anchor", "tag", "literal", "item"],
)
def test_a_retired_id_below_a_lone_anchor_or_tag_fails_ci(tmp_path, monkeypatch, text):
    (tmp_path / "c.yaml").write_text(text, encoding="utf-8")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path), "--ci"]
    )

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 1


@pytest.mark.usefixtures("table")
def test_fix_pr_edits_a_block_below_a_lone_anchor_only_at_its_span(tmp_path):
    before = b"model:\r\n  &m\r\n  >-\r\n    gpt-gone\r\nnote: gpt-gone-x\r\n"

    done, failed, after = _apply(tmp_path, "c.yaml", before)

    assert [len(done), failed] == [1, []]
    assert after == before.replace(b"    gpt-gone\r\n", b"    gpt-new\r\n")


@pytest.mark.parametrize(
    ("text", "skipped"),
    [
        ("model:\n  &m\n  >-\n    codestral-2405\n    and more words\n", 0),
        ("models:\n  - &m\n    >-\n      codestral-2405\n      and more words\n", 1),
        ("notes:\n  &m\n  >-\n    codestral-2405\n", 0),
        ("model:\n  &m\n>-\n  codestral-2405\n", 0),
    ],
    ids=["several-lines", "several-lines-item", "no-model", "mark-outside"],
)
def test_a_lone_anchor_above_no_readable_block_reads_as_before(tmp_path, text, skipped):
    found = _found(tmp_path, "c.yaml", text)

    assert _models(found) == []
    assert found["coverage"]["skipped"] == skipped


@pytest.mark.parametrize("name", ["zeta-9901", "o1", "o3"])
@pytest.mark.parametrize("marker", ["-", "&m", "!!str", "- &m", "- !!str", "- -"])
def test_a_plain_name_below_a_lone_marker_is_reported(tmp_path, marker, name):
    text = f"models:\n  {marker}\n      {name}\n"

    assert _read(tmp_path, "c.yaml", text) == [(3, name)]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("models:\n  -\n    &m\n    !!str\n    o3\n", [(5, "o3")]),
        ("model:\n  &m\n  zeta-9901\n", [(3, "zeta-9901")]),
        ("models:\n-\n  o3\n", [(3, "o3")]),
        ("models:\n  -\n    # c\n\n    o3\n", [(5, "o3")]),
        ("env:\n  - name: MODEL\n    value:\n      &m\n      o3\n", [(5, "o3")]),
        ('models:\n  -\n    "o3"\n', [(3, "o3")]),
        ("models:\n  -\n    [a-1, o3]\n", [(3, "a-1"), (3, "o3")]),
        ("models:\r\n  -\r\n    o3\r\n", [(3, "o3")]),
        ("models:\n  -\n    o1\n  -\n    o3\n", [(3, "o1"), (5, "o3")]),
        ("models: [\n  &m\n  o3]\n", [(3, "o3")]),
    ],
    ids=[
        "dash-anchor-tag",
        "anchor-under-key",
        "dash-at-key-column",
        "comment-and-blank",
        "value-of-a-pair",
        "quoted",
        "flow-list",
        "crlf",
        "two-in-one-list",
        "in-a-flow",
    ],
)
def test_other_layouts_below_a_lone_marker_are_read(tmp_path, text, expected):
    assert _read(tmp_path, "c.yaml", text) == expected


@pytest.mark.parametrize("marker", ["-", "&m", "!!str"])
@pytest.mark.parametrize("value", ["*m", "{{ .Values.m }}", "several plain words"])
def test_any_value_below_a_lone_marker_is_counted_as_without_it(
    tmp_path, marker, value
):
    without = _found(tmp_path, "c.yaml", f"models:\n    {value}\n")["coverage"]

    found = _found(tmp_path, "c.yaml", f"models:\n  {marker}\n    {value}\n")

    assert found["coverage"] == without


@pytest.mark.parametrize("marker", ["- &m", "- !!str"])
def test_an_item_with_a_lone_anchor_or_tag_keeps_its_own_skip(tmp_path, marker):
    found = _found(tmp_path, "c.yaml", f"models:\n  {marker}\n    o3\n")

    assert _models(found) == [(3, "o3")]
    assert found["coverage"]["skipped"] == 1


@pytest.mark.parametrize("marker", ["-", "&m", "!!str"])
def test_a_retired_o3_below_a_lone_marker_fails_ci(tmp_path, monkeypatch, marker):
    (tmp_path / "c.yaml").write_text(f"models:\n  {marker}\n    o3\n", "utf-8")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path), "--ci"]
    )

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 1


@pytest.mark.parametrize("marker", ["-", "&m", "!!str", "- &m"])
def test_a_known_id_below_a_lone_marker_is_reported_once(tmp_path, marker):
    found = _found(tmp_path, "c.yaml", f"models:\n  {marker}\n    gpt-4\n")

    assert _models(found) == [(3, "gpt-4")]


@pytest.mark.parametrize(
    "text",
    [
        "models:\n  -\n  zeta-9901\n",
        "notes:\n  -\n    zeta-9901\n",
        "models:\n  - name: a\n    notes:\n      -\n        zeta-9901\n",
        "notes: |\n  models:\n    -\n      zeta-9901\n",
        "models:\n  -\n{{ if x }}\n    zeta-9901\n",
        "models:\n  -\n    {{ x }}\n    zeta-9901\n",
    ],
    ids=[
        "at-marker-column",
        "no-model",
        "notes-in-item",
        "text-of-a-block",
        "template-line-left",
        "template-line-deeper",
    ],
)
def test_a_name_not_below_the_marker_stays_unread(tmp_path, text):
    assert _read(tmp_path, "c.yaml", text) == []


@pytest.mark.parametrize("marker", ["-", "&m"])
def test_a_value_of_several_lines_below_a_lone_marker_is_skipped(tmp_path, marker):
    text = f"models:\n  {marker}\n    zeta-9901\n    and more words\n"

    found = _found(tmp_path, "c.yaml", text)

    assert _models(found) == []
    assert found["coverage"]["skipped"] == 1


@pytest.mark.parametrize("mark", [">-", "&m >-", "!!str |"])
def test_a_block_mark_below_a_lone_dash_is_read_once(tmp_path, mark):
    text = f"models:\n  -\n    {mark}\n      zeta-9901\n"

    found = _found(tmp_path, "c.yaml", text)

    assert _read(tmp_path, "c.yaml", text) == [(4, "zeta-9901")]
    assert found["coverage"]["skipped"] == 0


@pytest.mark.usefixtures("table")
def test_fix_pr_edits_a_name_below_a_lone_marker_only_at_its_span(tmp_path):
    before = b"models:\r\n  -\r\n    gpt-gone\r\nnote: gpt-gone-x\r\n"

    done, failed, after = _apply(tmp_path, "c.yaml", before)

    assert [len(done), failed] == [1, []]
    assert after == before.replace(b"    gpt-gone\r\n", b"    gpt-new\r\n")


@pytest.mark.parametrize(
    "build",
    [
        lambda n: "models:\n" + "  -\n    zeta-9901\n" * n,
        lambda n: "models:\n" + "  &m\n  zeta-9901\n" * n,
        lambda n: "models:\n" + "  &m\n" * n + "  zeta-9901\n",
    ],
    ids=["dashes", "anchors", "many-anchors"],
)
def test_many_names_below_lone_markers_take_linear_time(
    tmp_path, assert_linear_time, build
):
    assert_linear_time(lambda text: _found(tmp_path, "c.yaml", text), build, 4_000)


@pytest.mark.parametrize(
    "build",
    [
        lambda n: "models:\n" + "  - &m\n" * n,
        lambda n: "models:\n  - &m\n" + "    # c\n" * n,
    ],
    ids=["items", "comments"],
)
def test_many_lone_anchors_take_linear_time(tmp_path, assert_linear_time, build):
    assert_linear_time(lambda text: _found(tmp_path, "c.yaml", text), build, 4_000)


@pytest.mark.parametrize(
    "text",
    [
        "models:\n  |\n    - >-\n      codestral-2405\n",
        "notes:\n  |\n    model: >-\n      codestral-2405\n",
        "notes:\n  |\n    model:\n    >-\n      codestral-2405\n",
        "models:\n  |\n    - &m >-\n      codestral-2405\n",
        "models:\n  |\n    - &m\n      >-\n        codestral-2405\n",
        "models:\n  &a |\n    - >-\n      codestral-2405\n",
        "models:\n  &a\n  |\n    - >-\n      codestral-2405\n",
        "models:\n  - |\n    - >-\n      codestral-2405\n",
        "--- |\n  model: >-\n    codestral-2405\n",
        "my notes: |\n  model: >-\n    codestral-2405\n",
        "env:\n  |\n    - name: MODEL\n      value: >-\n        codestral-2405\n",
    ],
    ids=[
        "item",
        "key",
        "two-lines",
        "decorated-item",
        "lone-anchor-item",
        "anchor-before-mark",
        "anchor-above-mark",
        "block-item",
        "document",
        "spaced-key",
        "name-value",
    ],
)
def test_a_block_mark_in_the_text_of_a_block_opens_none(tmp_path, text):
    assert _ids(tmp_path, "c.yaml", text) == []


@pytest.mark.parametrize(
    "text",
    [
        "models:\n  |\n    - >-\n      claude-2.1\n",
        "notes:\n  |\n    model: >-\n      claude-2.1\n",
    ],
    ids=["item", "key"],
)
def test_a_block_mark_in_the_text_of_a_block_passes_ci(tmp_path, monkeypatch, text):
    (tmp_path / "c.yaml").write_text(text, encoding="utf-8")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path), "--ci"]
    )

    assert cli.main() is None  # no SystemExit: exit 0


@pytest.mark.parametrize(
    ("text", "line"),
    [
        ("notes:\n  |\n    model: codestral-2405\n", 3),
        ('notes:\n  |\n    "codestral-2405"\n', 3),
        ('notes:\n  |\n    model: >-\n      "codestral-2405"\n', 4),
        ("models:\n  |\n    - codestral-2405\n", 3),
    ],
    ids=["model-line", "quoted", "quoted-below-a-mark", "item"],
)
def test_single_lines_in_a_block_are_still_read(tmp_path, text, line):
    assert _read(tmp_path, "c.yaml", text) == [(line, "codestral-2405")]


@pytest.mark.parametrize(
    ("text", "line"),
    [
        ("notes:\n  |\n    - >-\n      text\nmodel: >-\n  codestral-2405\n", 6),
        (
            "models:\n  - |\n    - >-\n      text\n  - &m\n    >-\n    codestral-2405\n",
            7,
        ),
    ],
    ids=["key-after", "next-item"],
)
def test_a_block_after_a_block_with_a_mark_in_its_text_is_read(tmp_path, text, line):
    assert _read(tmp_path, "c.yaml", text) == [(line, "codestral-2405")]


# A block mark after an explicit `:` or a template, then what stands beside it.
_BESIDE_A_MARK = {
    "explicit-value": "a:\n  ? foo\n  : |\n    text\n  model: >-\n    codestral-2405\n",
    "explicit-item": "- ? foo\n  : |\n    text\n  model: >-\n    codestral-2405\n",
    "list-sibling": "a:\n  ? foo\n  : |\n    text\n  models:\n    - >-\n      codestral-2405\n",
    "explicit-list": "? foo\n: - |\n    text\n  - model: >-\n      codestral-2405\n",
    "explicit-mapping": (
        "? foo\n: notes: |\n    text\n  model: >-\n    codestral-2405\n"
    ),
    "templated-item": (
        "x:\n  {{ if a }}- |\n    text\n  {{ end }}\n  - model: >-\n"
        "      codestral-2405\n"
    ),
    "templated-nested-item": (
        "x:\n  {{ if a }}- - |\n        text\n  {{ end }}\n    - model: >-\n"
        "        codestral-2405\n"
    ),
}


@pytest.mark.parametrize("text", _BESIDE_A_MARK.values(), ids=list(_BESIDE_A_MARK))
def test_a_block_beside_a_block_after_a_marker_is_read(tmp_path, text):
    line = len(text.splitlines())

    assert _read(tmp_path, "c.yaml", text) == [(line, "codestral-2405")]


@pytest.mark.parametrize("name", ["explicit-value", "templated-item"])
def test_a_retired_id_beside_a_block_after_a_marker_fails_ci(
    tmp_path, monkeypatch, name
):
    text = _BESIDE_A_MARK[name].replace("codestral-2405", "claude-2.1")
    (tmp_path / "c.yaml").write_text(text, encoding="utf-8")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path), "--ci"]
    )

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 1


# A block mark after an anchored or tagged key, or a template and blanks, then
# the real block beside it.
_BESIDE_A_KEY = {
    "anchored-key": "a:\n  &k notes: |\n    text\n  model: >-\n    codestral-2405\n",
    "tagged-key-item": (
        "a:\n  - !!str notes: |\n        text\n    model: >-\n      codestral-2405\n"
    ),
    "explicit-anchored-key": (
        "a:\n  ? foo\n  : &k notes: |\n        text\n    model: >-\n"
        "      codestral-2405\n"
    ),
    "anchored-quoted-key": (
        'a:\n  &k "b #c": |\n    text\n  model: >-\n    codestral-2405\n'
    ),
    "templated-item-after-blanks": (
        "x:\n  {{ if a }}  - |\n        text\n    - model: >-\n        codestral-2405\n"
    ),
    "templated-explicit-key": (
        '? foo\n: {{ if a }}!!str "b #c": |\n      text\n  model: >-\n    codestral-2405\n'
    ),
    "templated-key-after-blanks": (
        "x:\n  {{ if a }}  notes: |\n        text\n    model: >-\n"
        "      codestral-2405\n"
    ),
}


@pytest.mark.parametrize("text", _BESIDE_A_KEY.values(), ids=list(_BESIDE_A_KEY))
def test_a_block_beside_a_block_at_a_decorated_or_templated_key_is_read(tmp_path, text):
    line = len(text.splitlines())

    assert _read(tmp_path, "c.yaml", text) == [(line, "codestral-2405")]


@pytest.mark.parametrize("name", ["anchored-key", "tagged-key-item"])
def test_a_retired_id_beside_a_block_at_a_decorated_key_fails_ci(
    tmp_path, monkeypatch, name
):
    text = _BESIDE_A_KEY[name].replace("codestral-2405", "claude-2.1")
    (tmp_path / "c.yaml").write_text(text, encoding="utf-8")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path), "--ci"]
    )

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 1


def test_a_plain_value_that_ends_like_a_block_mark_opens_no_key(tmp_path):
    # One plain value in YAML: `foo - | codestral-2405`.
    assert _ids(tmp_path, "c.yaml", "- foo - |\n  codestral-2405\n") == []


# A block whose column the reader cannot tell, then the real block beside it.
_BESIDE_AN_UNSURE_COLUMN = {
    "two-line-template-key": (
        "data:\n  {{ .Values.noteKey |\n     lower }}: |\n    text\n"
        "  model: >-\n    codestral-2405\n"
    ),
    "two-line-comment-item": (
        "data:\n  {{/* a\n  b */}}- |\n    text\n  - model: >-\n      codestral-2405\n"
    ),
    "two-line-comment-key": (
        "data:\n  {# a\n  b #}notes: |\n    text\n  model: >-\n    codestral-2405\n"
    ),
    "templated-key-over-two-lines": (
        "a:\n  {{ k\n  }}: |\n    text\n  model: >-\n    codestral-2405\n"
    ),
    "flow-list-key": "a:\n  [b, c]: |\n    text\n  model: >-\n    codestral-2405\n",
    "flow-mapping-key": "a:\n  {b: c}: |\n    text\n  model: >-\n    codestral-2405\n",
    "nested-below-a-sibling": (
        "a:\n  ? foo\n  : |\n    text\n  other:\n    model: >-\n      codestral-2405\n"
    ),
}


@pytest.mark.parametrize(
    "text", _BESIDE_AN_UNSURE_COLUMN.values(), ids=list(_BESIDE_AN_UNSURE_COLUMN)
)
def test_a_block_beside_a_block_of_an_unsure_column_is_read(tmp_path, text):
    line = len(text.splitlines())

    assert _read(tmp_path, "c.yaml", text) == [(line, "codestral-2405")]


@pytest.mark.parametrize(
    ("head", "tail"),
    [("a", ": b: |"), ("a", ": b - |")],
    ids=["second-colon", "before-a-marker"],
)
def test_blanks_on_a_line_that_is_no_block_opening_take_linear_time(
    tmp_path, assert_linear_time, head, tail
):
    # With no model ID in the file, the reader does not run.
    assert_linear_time(
        lambda text: audit_source_text(tmp_path / "c.yaml", text, today=TODAY),
        lambda size: head + " " * size + tail + "\n  text\nmodel: codestral-2405\n",
        16_000,
    )


def test_blanks_after_a_document_mark_take_linear_time(tmp_path, assert_linear_time):
    assert_linear_time(
        lambda text: audit_source_text(tmp_path / "c.yaml", text, today=TODAY),
        lambda size: "---" + " " * size + "a: b - |\n  text\nmodel: codestral-2405\n",
        1_600,
    )


@pytest.mark.parametrize("end", list("\r\n\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"))
def test_each_line_end_ends_a_plain_value_and_survives_a_template(end):
    value = f"a\n  b{end}c: 1\n"
    template = f"{{# a{end}b #}}"

    assert yaml_reader._value_end(value, 1, 0) == len("a\n  b")
    assert yaml_reader._without_templates(template)[0] == f"xxxx{end}xxxx"


# `models:` opening on a list inside a list, so that a later item is deeper than
# the first dash.
_NESTED = "models:\n  - - claude-fable-5-2\n"
_LATER_NESTED = {
    "folded": _NESTED + "    - >-\n      codestral-2405\n",
    "literal": _NESTED + "    - |\n      codestral-2405\n",
    "anchor": _NESTED + "    - &m >-\n      codestral-2405\n",
    "tag": _NESTED + "    - !!str |\n      codestral-2405\n",
    "lone-anchor": _NESTED + "    - &m\n      >-\n        codestral-2405\n",
    "lone-dash": _NESTED + "    -\n      >-\n        codestral-2405\n",
    "three-middle": (
        "models:\n  - - - claude-fable-5-2\n    - >-\n      codestral-2405\n"
    ),
    "three-inner": (
        "models:\n  - - - claude-fable-5-2\n      - >-\n        codestral-2405\n"
    ),
    "key-column": "models:\n- - claude-fable-5-2\n  - >-\n    codestral-2405\n",
    "value-of-pair": (
        "env:\n  - name: MODEL\n    value:\n      - - claude-fable-5-2\n"
        "        - >-\n          codestral-2405\n"
    ),
}


@pytest.mark.parametrize("text", _LATER_NESTED.values(), ids=list(_LATER_NESTED))
def test_a_block_on_a_later_item_of_a_nested_list_is_read(tmp_path, text):
    found = _found(tmp_path, "c.yaml", text)

    assert _models(found)[-1] == (len(text.splitlines()), "codestral-2405")
    assert found["coverage"]["skipped"] == 0


def test_two_later_blocks_of_a_nested_list_are_read(tmp_path):
    text = _NESTED + "    - >-\n      codestral-2405\n    - |\n      zeta-9901\n"

    assert _ids(tmp_path, "c.yaml", text) == [
        "claude-fable-5-2",
        "codestral-2405",
        "zeta-9901",
    ]


@pytest.mark.parametrize(
    "head",
    [
        "models:\n  -\n    - claude-fable-5-2\n",
        "models:\n  - &a\n    - claude-fable-5-2\n",
        "models:\n  -\n    - claude-fable-5-2\n  -\n    - claude-fable-5-2\n",
    ],
    ids=["lone-dash", "anchor", "second-list"],
)
def test_a_block_after_a_list_below_a_lone_dash_is_read(tmp_path, head):
    text = head + "  - >-\n    codestral-2405\n"

    found = _found(tmp_path, "c.yaml", text)

    assert _models(found)[-1] == (len(text.splitlines()), "codestral-2405")


def test_a_retired_id_on_a_later_nested_item_fails_ci(tmp_path, monkeypatch):
    text = _NESTED + "    - >-\n      claude-2.1\n"
    (tmp_path / "c.yaml").write_text(text, encoding="utf-8")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path), "--ci"]
    )

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 1


@pytest.mark.parametrize(
    "text",
    [
        _NESTED + "    - notes:\n      - >-\n        codestral-2405\n",
        (
            "models:\n  - id: a\n    notes:\n      - - gpt-4\n"
            "        - >-\n          codestral-2405\n"
        ),
        (
            "models:\n  -\n    notes:\n      - - gpt-4\n"
            "        - >-\n          codestral-2405\n"
        ),
        _NESTED + "    - >-\n      codestral-2405\n      and more words\n",
        "notes:\n  |\n    - - a\n      - >-\n        codestral-2405\n",
    ],
    ids=["notes-item", "notes-in-item", "notes-below-dash", "several-lines", "text"],
)
def test_a_block_away_from_the_nested_list_stays_unread(tmp_path, text):
    assert "codestral-2405" not in _ids(tmp_path, "c.yaml", text)


@pytest.mark.usefixtures("table")
def test_fix_pr_edits_a_later_nested_block_only_at_its_span(tmp_path):
    before = (
        b"models:\r\n  - - gpt-new\r\n    - >-\r\n      gpt-gone\r\n"
        b"note: gpt-gone-x\r\n"
    )

    done, failed, after = _apply(tmp_path, "c.yaml", before)

    assert [len(done), failed] == [1, []]
    assert after == before.replace(b"      gpt-gone\r\n", b"      gpt-new\r\n")


@pytest.mark.parametrize(
    "build",
    [
        lambda n: _NESTED + "    - >-\n      codestral-2405\n" * n,
        lambda n: "models:\n  " + "- " * n + "x\n" + "   - y\n" * n,
        lambda n: _NESTED + "    - zeta-9901\n" * n,
    ],
    ids=["later-blocks", "many-dashes", "later-items"],
)
def test_many_nested_items_take_linear_time(tmp_path, assert_linear_time, build):
    assert_linear_time(lambda text: _found(tmp_path, "c.yaml", text), build, 4_000)


_LOW_COMMENT = {
    "folded": "model: >-\n    claude-2.1\n  # c\n",
    "literal": "model: |\n    claude-2.1\n  # c\n",
    "two-comments": "model: >-\n    claude-2.1\n  # c\n # d\n",
    "blank-before": "model: |\n    claude-2.1\n\n  # c\n",
    "key-after": "model: >-\n    claude-2.1\n  # c\nnote: a\n",
    "item": "models:\n  - >-\n      claude-2.1\n    # c\n",
    "nested-item": "models:\n  - - >-\n        claude-2.1\n     # c\n",
    "lone-dash": "models:\n  -\n    >-\n      claude-2.1\n    # c\n",
    "next-line": "model:\n  >-\n    claude-2.1\n  # c\n",
    "value-of-pair": (
        "env:\n  - name: MODEL\n    value: >-\n        claude-2.1\n      # c\n"
    ),
    "stated-indent": "model: >2-\n    claude-2.1\n # c\n",
    "column-0": "model: >-\n    claude-2.1\n# c\n",
    # The word before the `#}` that ends a template comment is no block mark.
    "template-comment": (
        "{# see\n v2 #}model: >-\n          claude-2.1\n        # c\n"
    ),
}


@pytest.mark.parametrize("text", _LOW_COMMENT.values(), ids=list(_LOW_COMMENT))
def test_a_low_comment_ends_a_block_of_one_line(tmp_path, text):
    line = 1 + text[: text.index("claude-2.1")].count("\n")

    assert _read(tmp_path, "c.yaml", text) == [(line, "claude-2.1")]


@pytest.mark.parametrize("mark", [">-", "|"])
def test_a_retired_id_above_a_low_comment_fails_ci(tmp_path, monkeypatch, mark):
    text = f"model: {mark}\n    claude-2.1\n  # c\n"
    (tmp_path / "c.yaml").write_text(text, encoding="utf-8")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", "--audit-source", str(tmp_path), "--ci"]
    )

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 1


@pytest.mark.parametrize(
    "text",
    [
        "model: >-\n    claude-2.1\n    # c\n",
        "model: >-\n    claude-2.1\n      # c\n",
        "model: >-\n    claude-2.1\n    more\n  # c\n",
        "model: |2\n    claude-2.1\n  # c\n",
        "model: |2-\n    claude-2.1\n   # c\n",
        "model: >2 # 9\n    claude-2.1\n  # c\n",
        "models:\n  - - |2\n        claude-2.1\n      # c\n",
    ],
    ids=["at-indent", "deeper", "third-line", "stated", "beyond", "comment", "dash"],
)
def test_a_hash_line_in_block_text_keeps_the_block_unread(tmp_path, text):
    assert _ids(tmp_path, "c.yaml", text) == []


def test_a_low_comment_away_from_a_model_key_reads_nothing(tmp_path):
    assert _ids(tmp_path, "c.yaml", "notes: >-\n    claude-2.1\n  # c\n") == []


@pytest.mark.usefixtures("table")
def test_fix_pr_edits_a_block_above_a_low_comment_only_at_its_span(tmp_path):
    before = b"model: >-\r\n    gpt-gone\r\n  # gpt-gone\r\nnote: gpt-gone-x\r\n"

    done, failed, after = _apply(tmp_path, "c.yaml", before)

    assert [len(done), failed] == [1, []]
    assert after == before.replace(b"    gpt-gone\r\n", b"    gpt-new\r\n", 1)


@pytest.mark.parametrize(
    "build",
    [
        lambda n: "model: >-\n    codestral-2405\n" + "  # c\n" * n,
        lambda n: "model: >-\n    codestral-2405\n  # c\n" * n,
        lambda n: "model: |2\n    a\n" + "  # c\n" * n,
    ],
    ids=["one-block", "many-blocks", "stated"],
)
def test_many_low_comments_take_linear_time(tmp_path, assert_linear_time, build):
    assert_linear_time(lambda text: _found(tmp_path, "c.yaml", text), build, 4_000)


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


@pytest.mark.usefixtures("table")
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
