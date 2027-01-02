import json
import time

import pytest

from llm_preflight.providers import PROVIDER_DEFAULTS
from llm_preflight.redaction import (
    credential_from_env,
    mask_base_url,
    redact_as_json_writes,
    redact_except_locales,
    redact_secrets,
    without_credentials,
)


def test_redact_secrets_masks_sensitive_keys_recursively():
    value = {
        "api_key": "sk-test-redaction-secret",
        "headers": {
            "Authorization": "Bearer header-redaction-secret",
            "X-API-Key": "x-api-redaction-secret",
        },
        "models": [
            {
                "model": "private",
                "custom_token": "token-redaction-secret",
                "nested": {"password": "password-redaction-secret"},
            }
        ],
        "safe": "visible",
    }

    redacted = redact_secrets(value)
    rendered = json.dumps(redacted)

    assert "sk-test-redaction-secret" not in rendered
    assert "header-redaction-secret" not in rendered
    assert "x-api-redaction-secret" not in rendered
    assert "token-redaction-secret" not in rendered
    assert "password-redaction-secret" not in rendered
    assert redacted["safe"] == "visible"
    assert redacted["api_key"] == "[REDACTED]"


def test_redact_secrets_masks_all_custom_header_values():
    value = {
        "headers": {
            "X-Client-Credential": "custom-header-redaction-secret",
            "X-Trace-Mode": "private",
        }
    }

    redacted = redact_secrets(value)

    assert redacted["headers"] == {
        "X-Client-Credential": "[REDACTED]",
        "X-Trace-Mode": "[REDACTED]",
    }


def test_redact_secrets_masks_secret_values_inside_strings():
    redacted = redact_secrets(
        {
            "error": (
                "provider rejected Authorization: Bearer "
                "sk-test-redaction-secret in request"
            )
        }
    )

    assert redacted["error"] == (
        "provider rejected Authorization: Bearer [REDACTED] in request"
    )


def test_redact_secrets_replaces_bare_openai_style_keys():
    redacted = redact_secrets("error: invalid key sk-abc123SECRET")

    assert redacted == "error: invalid key [REDACTED]"


def test_redact_secrets_replaces_gemini_and_xai_style_keys():
    value = "AIza" + "a" * 35 + " and xai-" + "b" * 24

    assert redact_secrets(value) == "[REDACTED] and [REDACTED]"


@pytest.mark.parametrize(
    ("value", "masked"),
    [
        (
            "https://proxy.example:8443/tok/v1;p=1?q=2#f",
            "https://proxy.example:8443/[REDACTED]",
        ),
        ("https://proxy.example/tok", "https://proxy.example/[REDACTED]"),
        ("https://proxy.example/v1?key=tok", "https://proxy.example/[REDACTED]"),
        ("https://u:p@host", "https://host/[REDACTED]"),
        ("https://u:p@host/x", "https://host/[REDACTED]"),
        ("https://host#tok", "https://host"),
        ("https://host", "https://host"),
        ("https://host/", "https://host"),
        ("HTTPS://Host.Example/tok", "https://Host.Example/[REDACTED]"),
        ("http://[::1]:8080/tok", "http://[::1]:8080/[REDACTED]"),
        ("http://my_service:8080/v1", "http://my_service:8080/[REDACTED]"),
    ],
)
def test_mask_base_url_hides_everything_but_scheme_and_authority(value, masked):
    assert mask_base_url(value) == masked


@pytest.mark.parametrize(
    "url", [d["base_url"] for d in PROVIDER_DEFAULTS.values() if "base_url" in d]
)
def test_mask_base_url_keeps_exact_public_routes(url):
    assert mask_base_url(url) == url
    assert mask_base_url(url + "/") == url + "/"
    assert "tok" not in mask_base_url(url + "/tok")
    assert "tok" not in mask_base_url(url + "?key=tok")


@pytest.mark.parametrize(
    "value",
    [
        "https://host;tok=1",
        "https://ho%73t/x",
        "https://höst/tok",
        "http://[bad",
        "host/v1/tok",
        "//host/tok",
        "ftp://host/tok",
        "https://host:port/tok",
        "https://ho st/tok",
        5,
        ["https://host/tok"],
        {"u": "tok"},
    ],
)
def test_mask_base_url_redacts_what_it_cannot_parse(value):
    assert mask_base_url(value) == "[REDACTED]"


def test_mask_base_url_leaves_none_alone():
    assert mask_base_url(None) is None


def test_registered_credential_redacted_in_error_text(monkeypatch):
    key = "abcdEFGH12345678ijkl"
    monkeypatch.setenv("MISTRAL_TEST_KEY", key)
    text = f"401: Incorrect API key provided: {key}"
    assert redact_secrets(text) == text

    assert credential_from_env("MISTRAL_TEST_KEY") == key

    assert redact_secrets(text) == "401: Incorrect API key provided: [REDACTED]"
    assert key not in json.dumps(redact_secrets({"error": [text]}))


def test_credential_from_env_handles_unset_and_empty_names(monkeypatch):
    monkeypatch.delenv("UNSET_TEST_KEY", raising=False)
    assert credential_from_env("UNSET_TEST_KEY") is None
    assert credential_from_env("") is None
    assert credential_from_env(None) is None


@pytest.mark.parametrize(
    ("value", "recorded"), [("1234567", False), ("12345678", True)]
)
def test_short_value_not_registered(monkeypatch, value, recorded):
    monkeypatch.setenv("SHORT_TEST_KEY", value)
    assert credential_from_env("SHORT_TEST_KEY") == value
    text = f"the value {value} appears"
    assert (redact_secrets(text) != text) is recorded


def test_longest_registered_value_first(monkeypatch):
    monkeypatch.setenv("SHORT_TEST_KEY", "abcdefgh")
    monkeypatch.setenv("LONG_TEST_KEY", "abcdefgh12345678")
    credential_from_env("SHORT_TEST_KEY")
    credential_from_env("LONG_TEST_KEY")
    assert redact_secrets("key abcdefgh12345678 and abcdefgh") == (
        "key [REDACTED] and [REDACTED]"
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Bearer abcdefgh12345678", "Bearer [REDACTED]"),
        ("sent bearer ABCDEFGH12345678ijkl now", "sent bearer [REDACTED] now"),
        ("Bearer short", "Bearer short"),
        ("xbearer abcdefgh12345678 here", "xbearer abcdefgh12345678 here"),
    ],
)
def test_bare_bearer_token_redacted(text, expected):
    assert redact_secrets(text) == expected


@pytest.mark.parametrize("padding", [" ", "\n", "  \r\n"])
def test_value_with_surrounding_whitespace_is_masked_trimmed_and_untrimmed(
    monkeypatch, padding
):
    key = "abcdEFGH12345678ijkl"
    monkeypatch.setenv("PADDED_TEST_KEY", key + padding)
    assert credential_from_env("PADDED_TEST_KEY") == key + padding

    assert redact_secrets(f"401: bad key {key}") == "401: bad key [REDACTED]"
    raw = f"Invalid header value {(key + padding)!r}"
    assert key not in redact_secrets(raw)
    assert key not in redact_secrets(f"echo {key + padding}")


@pytest.mark.parametrize(
    ("value", "hashed"),
    [
        (
            {"api_key": "synthetic"},  # pragma: allowlist secret
            {"api_key": "[REDACTED]"},
        ),
        ({"Authorization": None}, {"Authorization": "[REDACTED]"}),
        ({"token_type": {"type": "string"}}, {"token_type": {"type": "string"}}),
        ({"password": ["user"]}, {"password": ["user"]}),
        ({"password": ("user",)}, {"password": ["user"]}),
        ({"token_budget": 2048}, {"token_budget": 2048}),
        ({"token_ratio": 0.5}, {"token_ratio": 0.5}),
        ({"password": False}, {"password": False}),
        (
            {"secret": {"value": "kept", "token": "synthetic"}},
            {"secret": {"value": "kept", "token": "[REDACTED]"}},
        ),
        (
            {
                "token": [
                    {"api_key": "synthetic", "name": "a"}  # pragma: allowlist secret
                ]
            },
            {"token": [{"api_key": "[REDACTED]", "name": "a"}]},
        ),
        (
            {"properties": {"headers": {"password": {"type": "string"}}}},
            {"properties": {"headers": {"password": {"type": "string"}}}},
        ),
        (
            {"headers": {"Authorization": "Bearer synthetic", "X-Trace": "a"}},
            {"headers": {"Authorization": "[REDACTED]", "X-Trace": "a"}},
        ),
        *(
            ({key: [{"token_type": "bearer"}]}, {key: [{"token_type": "bearer"}]})
            for key in ("enum", "const", "default", "example", "examples", "expected")
        ),
        ({"enum": [{"token": None}]}, {"enum": [{"token": None}]}),
        (
            {"default": {"auth": [{"client_secret": "a"}]}},
            {"default": {"auth": [{"client_secret": "a"}]}},
        ),
        (
            {"examples": ({"password": "a"},)},
            {"examples": ({"password": "a"},)},
        ),
        (
            {"enum": ["a"], "token": "synthetic"},
            {"enum": ["a"], "token": "[REDACTED]"},
        ),
        ({"Enum": [{"token": "synthetic"}]}, {"Enum": [{"token": "[REDACTED]"}]}),
        # An alias or environment name is the user's, not a schema keyword.
        (
            {
                "aliases": {
                    "default": {"api_key": "synthetic"}  # pragma: allowlist secret
                }
            },
            {"aliases": {"default": {"api_key": "[REDACTED]"}}},
        ),
        (
            {"environments": {"example": {"aliases": {"const": {"token": "a"}}}}},
            {
                "environments": {
                    "example": {"aliases": {"const": {"token": "[REDACTED]"}}}
                }
            },
        ),
        (
            {"environments": {"_token": "a"}},
            {"environments": {"_token": "[REDACTED]"}},
        ),
        (
            {"properties": {"environments": {"default": {"token": "a"}}}},
            {"properties": {"environments": {"default": {"token": "a"}}}},
        ),
    ],
)
def test_without_credentials_masks_only_strings_and_null_under_credential_keys(
    value, hashed
):
    assert without_credentials(value) == hashed
    assert without_credentials(without_credentials(value)) == hashed


@pytest.mark.parametrize(
    "key",
    [
        "_authorization_",
        "api_key_",
        "api-key-",
        "apikey__",
        "x-api-key_",
        "x-api-key-",
        "OPENAI_API_KEY_",
        "Authorization-_",
    ],
)
def test_trailing_separators_hide_no_credential_key(key):
    value = {key: "plainvalue123"}

    # A text pattern also masks part of an `x-api-key_` name, so only the
    # values are compared.
    assert list(redact_secrets(value).values()) == ["[REDACTED]"]
    assert without_credentials(value) == {key: "[REDACTED]"}


@pytest.mark.parametrize("key", ["token_env_", "secret_env-", "password_env__"])
def test_masked_env_name_with_a_trailing_separator_stays_masked(key):
    assert redact_secrets({key: "plainvalue123"}) == {key: "[REDACTED]"}


@pytest.mark.parametrize(
    "key", ["api_key_env", "token_env", "api_key_env_", "monkey_", "_", "-"]
)
def test_env_names_and_other_keys_stay_unmasked(key):
    value = {key: "plainvalue123"}

    assert redact_secrets(value) == value
    assert without_credentials(value) == value


@pytest.mark.parametrize(
    "key",
    [
        "-authorization",
        "-apikey",
        "--Authorization",
        "_-authorization",
        "-_apikey",
        "-authorization-",
    ],
)
def test_leading_hyphens_hide_no_credential_key(key):
    value = {key: "plainvalue123"}

    assert redact_secrets(value) == {key: "[REDACTED]"}
    assert without_credentials(value) == {key: "[REDACTED]"}


@pytest.mark.parametrize("key", ["-api_key", "-api-key", "-x-api-key", "-token"])
def test_keys_masked_with_a_leading_hyphen_stay_masked(key):
    assert redact_secrets({key: "plainvalue123"}) == {key: "[REDACTED]"}


@pytest.mark.parametrize(
    "key", ["-api_key_env", "-token_env", "_-token_env", "-monkey", "-env"]
)
def test_env_names_and_other_keys_with_a_leading_hyphen_stay_unmasked(key):
    value = {key: "plainvalue123"}

    assert redact_secrets(value) == value
    assert without_credentials(value) == value


@pytest.mark.parametrize(
    "text, printed",
    [
        ("x-api-key_: abcdef123", "x-api-key_: [REDACTED]"),
        ("x-api-key_suffix: abcdef123", "x-api-key_suffix: [REDACTED]"),
        ("x-api-key-v2: abcdef123", "x-api-key-v2: [REDACTED]"),
        ("x-api-key_ abcdef123", "x-api-key_ [REDACTED]"),
        ("x-api-key = abcdef123", "x-api-key = [REDACTED]"),
        ("X-API-Key_=abcdef123", "X-API-Key_=[REDACTED]"),
        ("x-api-key: abcdef123", "x-api-key: [REDACTED]"),
        ("x-api-key:abcdef123", "x-api-key:[REDACTED]"),
        ("x-api-key=abcdef123", "x-api-key=[REDACTED]"),
        ("x-api-key abcdef123", "x-api-key [REDACTED]"),
        ("x-api-key == abcdef123", "x-api-key == [REDACTED]"),
        ("x-api-keyabcdef", "x-api-key[REDACTED]"),
        ("x-api-key_abc123def", "x-api-key[REDACTED]"),
        ("x-api-key_abc123def==", "x-api-key[REDACTED]"),
        ("x-api-keyab.cdef", "x-api-key[REDACTED]"),
        # Name and value cannot be told apart: both are masked.
        ("x-api-key_abc123def rejected", "x-api-key[REDACTED] [REDACTED]"),
        ("x-api-keyabcdef: v1", "x-api-key[REDACTED]: [REDACTED]"),
        ("x-api-key_abc123def== v1", "x-api-key[REDACTED]== [REDACTED]"),
        ("x-api-keys x-api-key: v1", "x-api-key[REDACTED] [REDACTED]"),
        ("x-api-key: x-api-key123", "x-api-key: [REDACTED]"),
        ("x-api-key_ x-api-key v1", "x-api-key_ [REDACTED]"),
        ("x-api-key_suffix=abcdef123", "x-api-key_suffix=[REDACTED]"),
        ("x-api-key_suffix = abcdef123", "x-api-key_suffix = [REDACTED]"),
        # A tail shaped like a known key is no name.
        (
            "x-api-key_sk-ant-api03-abcdefghijkl: invalid",
            "x-api-key[REDACTED]: [REDACTED]",
        ),
        (f"x-api-key_AIza{'a' * 20}: invalid", "x-api-key[REDACTED]: [REDACTED]"),
        (f"x-api-key-xai-{'a' * 16}: invalid", "x-api-key[REDACTED]: [REDACTED]"),
        (f"x-api-key_LLM_1_{'a' * 16}: invalid", "x-api-key[REDACTED]: [REDACTED]"),
        # One `=` after the tail and then a space can be base64 padding.
        ("x-api-key_abc123def= rejected", "x-api-key[REDACTED]= [REDACTED]"),
        # A word on the next line is not known to be the value.
        ("x-api-key_abc123def:\nretrying", "x-api-key[REDACTED]:\n[REDACTED]"),
        ("x-api-key_abc123def=\nretrying", "x-api-key[REDACTED]=\n[REDACTED]"),
        ("x-api-key_abc123def\r\n: retrying", "x-api-key[REDACTED]\r\n: [REDACTED]"),
        # A long run of letters and digits can be a key glued to the name.
        ("x-api-key-abcdefgh01234567: unauthorized", "x-api-key[REDACTED]: [REDACTED]"),
        ("x-api-key-abcdefg01234567: v1", "x-api-key-abcdefg01234567: [REDACTED]"),
        # `Bearer` and its token are one value.
        ("x-api-key = Bearer abcdefghij0123456789", "x-api-key = [REDACTED]"),
        ("x-api-key= Bearer abcdefghij0123456789", "x-api-key= [REDACTED]"),
        ("x-api-key=Bearer abcdefghij0123456789", "x-api-key=[REDACTED]"),
        ("x-api-key: Bearer abcdefghij0123456789", "x-api-key: [REDACTED]"),
        ("x-api-key: Bearer v1", "x-api-key: [REDACTED]"),
        ("x-api-key_: Bearer abcdefghij0123456789", "x-api-key_: [REDACTED]"),
        ("x-api-key-v2: Bearer abcdefghij0123456789", "x-api-key-v2: [REDACTED]"),
        (
            "x-api-keys: Bearer abcdefghij0123456789",
            "x-api-key[REDACTED]: [REDACTED]",
        ),
        (
            "x-api-key-v2 Bearer abcdefghij0123456789",
            "x-api-key[REDACTED] [REDACTED]",
        ),
        ("Bearer proxy-x-api-key: v1", "Bearer proxy-x-api-key: [REDACTED]"),
        ("x-api-key: Bearer proxy-x-api-key: v1", "x-api-key: [REDACTED]"),
        # A second header name and its value are masked together.
        ("x-api-key-v2:\nproxy-x-api-key: v1", "x-api-key[REDACTED]:\n[REDACTED]"),
        ("x-api-key=\nproxy-x-api-key: v1", "x-api-key=\n[REDACTED]"),
        ("x-api-keys proxy-x-api-key: v1", "x-api-key[REDACTED] [REDACTED]"),
        ("x-api-keys proxy-x-api-key = v1", "x-api-key[REDACTED] [REDACTED]"),
        # A key glued to the next header's name stays masked.
        ("x-api-key v1_x-api-key ", "x-api-key [REDACTED] "),
        ("x-api-key v1-x-api-key:", "x-api-key [REDACTED]"),
        (
            "x-api-key_ -Bearer abcdefghij0123456789",
            "x-api-key_ [REDACTED]",
        ),
        # `~` is a bearer token character.
        ("x-api-key = Bearer abcdefgh~ijklmnop4567", "x-api-key = [REDACTED]"),
        ("x-api-key-v2: Bearer abcdefgh~ijklmnop4567", "x-api-key-v2: [REDACTED]"),
        ("x-api-key_: Bearer ~abcdefghijklmnop4567", "x-api-key_: [REDACTED]"),
        ("x-api-key: ~x-api-key-Bearer abcdefgh~ijklmnop", "x-api-key: [REDACTED]"),
    ],
)
def test_x_api_key_text_keeps_the_name_and_masks_the_value(text, printed):
    assert redact_secrets(text) == printed
    assert redact_secrets(printed) == printed


@pytest.mark.parametrize(
    "text",
    [
        "unknown header x-api-key_",
        "unknown header x-api-key-.",
        "unknown header x-api-key_: ",
    ],
)
def test_x_api_key_name_without_a_value_is_printed_whole(text):
    assert redact_secrets(text) == text


@pytest.mark.parametrize(
    "text, printed",
    [
        (
            '{"x-api-key": "synthetic-value"}',
            '{"x-api-key": "[REDACTED]"}',
        ),
        ("{'x-api-key': 'synthetic-value'}", "{'x-api-key': '[REDACTED]'}"),
        ('"x-api-key":"synthetic-value"', '"x-api-key":"[REDACTED]"'),
        (
            '{\\"x-api-key\\": \\"synthetic-value\\"}',
            '{\\"x-api-key\\": \\"[REDACTED]\\"}',
        ),
        ('x-api-key: "synthetic-value"', 'x-api-key: "[REDACTED]"'),
        ("x-api-key='synthetic-value'", "x-api-key='[REDACTED]'"),
        ('"X-API-Key" = "synthetic-value"', '"X-API-Key" = "[REDACTED]"'),
        ('"x-api-key_v2": "synthetic-value"', '"x-api-key_v2": "[REDACTED]"'),
        ('"x-api-keyabc": "synthetic-value"', '"x-api-key[REDACTED]": "[REDACTED]"'),
        # The whole quoted value is masked, whatever it holds.
        ('"x-api-key": "abc def, g!h}"', '"x-api-key": "[REDACTED]"'),
        ('"x-api-key": " abc "', '"x-api-key": "[REDACTED]"'),
        ('"x-api-key": "ab\'cd", "a": 1', '"x-api-key": "[REDACTED]", "a": 1'),
        ('"x-api-key": "ab\\"cd", "a": 1', '"x-api-key": "[REDACTED]", "a": 1'),
        # A quote with a letter or digit behind it closes nothing.
        ("x-api-key: 'abc'def' rejected", "x-api-key: '[REDACTED]' rejected"),
        (
            "'x-api-key: ' or x-api-key: 'synthetic-value'",
            "'x-api-key: '[REDACTED]'",
        ),
        (
            '{\\"x-api-key\\": \\"ab\\\\\\"cd ef\\"}',
            '{\\"x-api-key\\": \\"[REDACTED]\\"}',
        ),
        # A value whose closing quote is cut off.
        ('"x-api-key": "abc def', '"x-api-key": "[REDACTED]'),
        ('"x-api-key": "abc def\\', '"x-api-key": "[REDACTED]'),
        ('\\"x-api-key\\": \\"abc def\\', '\\"x-api-key\\": \\"[REDACTED]'),
        ('x-api-key="abc def\nretrying', 'x-api-key="[REDACTED]\nretrying'),
        # A tail shaped like a key is masked, as before a bare value.
        (
            'x-api-key-abcdefgh01234567="synthetic-value"',
            'x-api-key[REDACTED]="[REDACTED]"',
        ),
        (
            'x-api-key_AIza%s: "synthetic-value"' % ("a" * 20),
            'x-api-key[REDACTED]: "[REDACTED]"',
        ),
        # Two values on one line, the second behind a masked one.
        (
            'x-api-key: "ab cd", x-api-key: ef123',
            'x-api-key: "[REDACTED]", x-api-key: [REDACTED]',
        ),
    ],
)
def test_quoted_x_api_key_value_is_masked(text, printed):
    assert redact_secrets(text) == printed
    assert redact_secrets(printed) == printed


@pytest.mark.parametrize(
    "text",
    [
        '{"x-api-key": api_key}',
        '"x-api-key": os.environ["KEY"]',
        '{"x-api-key": ""}',
        '{\\"x-api-key\\": \\"\\"}',
        "x-api-key: ''",
        'Missing "x-api-key" header',
        "the \"x-api-key\" 'header'",
    ],
)
def test_quoted_x_api_key_name_without_a_quoted_value_is_printed_whole(text):
    assert redact_secrets(text) == text


@pytest.mark.parametrize(
    "run", ['"', "'", "\\", ":", "=", " ", '\\"', "a\\", "x-api-key", "bearer "]
)
def test_long_run_after_x_api_key_is_masked_in_linear_time(run):
    long_run = run * 200_000
    for prefix in (
        "x-api-key",
        'x-api-key"',
        'x-api-key: "',
        'x-api-key: \\\\"',
        'x-api-key: "bearer',
        'x-api-key: "ab x-api-key',
    ):
        text = prefix + long_run + "z"
        started = time.perf_counter()
        printed = redact_secrets(text)
        # Linear work takes about a second here; quadratic work takes minutes.
        assert time.perf_counter() - started < 20
        if prefix == 'x-api-key: "':
            # A second quote right behind the first closes an empty value.
            assert printed == (text if run == '"' else prefix + "[REDACTED]")


@pytest.mark.parametrize(
    "text",
    [
        "Header 'x-api-key: ' is wrong, got x-api-key: Bearer\nef123",
        'x-api-key: "ab x-api-key: Bearer\nef123',
        'x-api-key: "ab x-api-key: Bearer.\nef123',
        'x-api-key: "ab x-api-key: x-api-key.\nef123',
        'x-api-key: "ab x-api-key:\nef123',
        'x-api-key: "ab Bearer\nabcdefghij0123456789',
        'x-api-key: "ab x-api-key_sk-ant-api03-abcdefghijkl="ef123"',
    ],
)
def test_value_behind_an_unclosed_quoted_x_api_key_value_stays_masked(text):
    printed = redact_secrets(text)
    assert "ef123" not in printed
    assert "abcdefghij0123456789" not in printed
    assert redact_secrets(printed) == printed


@pytest.mark.parametrize(
    "text, printed",
    [
        ('headers["x-api-key"] = "v"', 'headers["x-api-key"] = "[REDACTED]"'),
        ("headers['x-api-key'] = 'v'", "headers['x-api-key'] = '[REDACTED]'"),
        ('headers[ "x-api-key" ]="v"', 'headers[ "x-api-key" ]="[REDACTED]"'),
        ('h[\\"x-api-key\\"] = \\"v\\"', 'h[\\"x-api-key\\"] = \\"[REDACTED]\\"'),
        ('h["x-api-key_v2"] = "v"', 'h["x-api-key[REDACTED]"] = "[REDACTED]"'),
        ('("x-api-key", "v")', '("x-api-key", "[REDACTED]")'),
        ("('x-api-key', 'v')", "('x-api-key', '[REDACTED]')"),
        ('add_header("X-API-Key","v", 1)', 'add_header("X-API-Key","[REDACTED]", 1)'),
        ('(b"x-api-key", b"v")', '(b"x-api-key", b"[REDACTED]")'),
        ('(\n "x-api-key",\n "v",\n)', '(\n "x-api-key",\n "[REDACTED]",\n)'),
        ('(\\"x-api-key\\", \\"v\\")', '(\\"x-api-key\\", \\"[REDACTED]\\")'),
        ('("x-api-keyabc", "v")', '("x-api-key[REDACTED]", "[REDACTED]")'),
        ('x-api-key: b"v"', 'x-api-key: b"[REDACTED]"'),
        ("x-api-key: b'v'", "x-api-key: b'[REDACTED]'"),
        ('x-api-key=b"v"', 'x-api-key=b"[REDACTED]"'),
        ('x-api-key:b"v"', 'x-api-key:b"[REDACTED]"'),
        ("x-api-key b'v'", "x-api-key b'[REDACTED]'"),
        ('x-api-key: rb"v"', 'x-api-key: rb"[REDACTED]"'),
        ('x-api-key_v2: b"v"', 'x-api-key_v2: b"[REDACTED]"'),
        ('{"x-api-key": b"v"}', '{"x-api-key": b"[REDACTED]"}'),
        ('headers[b"x-api-key"] = b"v"', 'headers[b"x-api-key"] = b"[REDACTED]"'),
        # A bare `b` is a value.
        ("x-api-key: b", "x-api-key: [REDACTED]"),
        ('x-api-key: b""', 'x-api-key: [REDACTED]""'),
    ],
)
def test_x_api_key_value_in_code_forms_is_masked(text, printed):
    assert redact_secrets(text) == printed
    assert redact_secrets(printed) == printed


@pytest.mark.parametrize(
    "text",
    [
        'headers["x-api-key"] = api_key',
        '("x-api-key", api_key)',
        'headers["x-api-key"]',
        '("x-api-key", "")',
        'Missing "x-api-key" header',
        'allow = ["x-api-key", "content-type"]',
    ],
)
def test_x_api_key_code_without_a_quoted_value_is_printed_whole(text):
    assert redact_secrets(text) == text


@pytest.mark.parametrize(
    "text",
    [
        'x-api-key: "ab "x-api-key":\n"ef123"',
        "x-api-key: 'ab 'x-api-key':\n'ef123'",
        'x-api-key: "ab "x-api-key"\n: "ef123"',
        'x-api-key: "ab x-api-key\n"ef123"',
        'x-api-key: "ab "x-api-key":\r\n  b"ef123"',
        'x-api-key: "ab "x-api-key"] =\n"ef123"',
        'x-api-key: "ab "x-api-key_zz999":\n"ef123"',
        '("x-api-key", "ab "x-api-key":\n"ef123"',
        'x-api-key: "ab x-api-key: "ab x-api-key:\n"ef123"',
        'x-api-key: "ab "x-api-key":\n"Bearer ef123"',
    ],
)
def test_cut_off_quoted_value_leaves_no_next_line_value_readable(text):
    printed = redact_secrets(text)
    for secret in ("ab", "zz999", "ef123"):
        assert secret not in printed
    assert redact_secrets(printed) == printed


@pytest.mark.parametrize(
    "key",
    [
        "sk-proj-Zq9vVALUE",
        "AIza" + "Zq9v" * 6,
        "xai-" + "Zq9v" * 5,
        "LLM_1_" + "Zq9v" * 5,
    ],
)
@pytest.mark.parametrize("behind", ["é", "です"])
def test_key_before_a_non_ascii_letter_is_masked_whole(key, behind):
    printed = redact_secrets(f"bad key {key}{behind}")

    assert printed == f"bad key [REDACTED]{behind}"
    assert redact_secrets(printed) == printed


def test_a_hyphen_before_a_non_ascii_letter_stays_masked():
    key = "AIza" + "a" * 19 + "-"

    assert redact_secrets(f"{key}é") == "[REDACTED]é"


@pytest.mark.parametrize("text", ["sk-SKé", "ロケール sk-SKの設定", "sk-CZčina"])
def test_locale_name_before_a_non_ascii_letter_prints_as_before(text):
    assert redact_secrets(text) == text


@pytest.mark.parametrize(
    "prefix, run",
    [
        ('headers["x-api-key"', " "),
        ('headers["x-api-key"', "]"),
        ('("x-api-key"', " "),
        ('("x-api-key",', " "),
        ('("x-api-key", "', "a"),
        ("", '("x-api-key",'),
        ("x-api-key: b", '"'),
        ("x-api-key: ", "b"),
        ('x-api-key: "', "x"),
        ('x-api-key: "ab x-api-key', " "),
        ('x-api-key: "ab ', "x-api-key:"),
        ('x-api-key: "ab ', "x-api-key\n"),
        ("sk-", "a-"),
        ("sk-", "é"),
        ('x-api-key=b"', "\\"),
        ('x-api-key=b"', '\\"'),
        ("x-api-key=", 'b"'),
        ("", 'x-api-key=b"a'),
        ('x-api-key:\n"', "bearer "),
        ('x-api-key:\n"bearer', ":"),
        ('x-api-key:\n"', "\\"),
        ("", 'x-api-key:\n"'),
        ('x-api-key"]', " "),
        ('x-api-key:\n"authorization', " "),
        ('x-api-key:\n"', "authorization "),
        ("", '("x-api-key",\n"'),
        ('("x-api-key",', "\n"),
        ("(", "\n"),
        ("", "("),
        ("", "(\n"),
        ('x-api-key=b"', "a\\\\"),
        ('x-api-key:\n"', "a\\\\"),
        ("", 'x-api-key=b"a\\\\" '),
    ],
)
def test_long_run_in_code_forms_is_masked_in_linear_time(prefix, run):
    text = prefix + run * 200_000 + "z"
    started = time.perf_counter()
    redact_secrets(text)
    assert time.perf_counter() - started < 20


@pytest.mark.parametrize(
    "text",
    [
        'x-api-key=b"x-api-key: "ef123',
        'x-api-key: b"ab x-api-key: ":ef123',
        "x-api-key: b'x-api-key_v2 'ef123'",
        'x-api-key=b",x-api-key: ", b"ef123"',
    ],
)
def test_a_quote_that_opens_the_next_value_ends_no_bytes_literal(text):
    printed = redact_secrets(text)
    assert "ef123" not in printed
    assert redact_secrets(printed) == printed


def test_a_token_behind_a_cut_off_bearer_on_a_later_line_stays_masked():
    text = 'x-api-key:\n"authorizationbearer\r\nabcdef123'

    assert "abcdef123" not in redact_secrets(text)  # pragma: allowlist secret


def test_two_bytes_values_on_one_line_are_both_masked():
    assert redact_secrets('x-api-key: b"ab", x-api-key: b"cd"') == (
        'x-api-key: b"[REDACTED]", x-api-key: b"[REDACTED]"'
    )


@pytest.mark.parametrize(
    "cut_off",
    ["authorization", "Authorization:", "authorization :", "Authorization: Bearer"],
)
def test_a_cut_off_authorization_value_keeps_the_token_below_masked(cut_off):
    token = "ef123" if cut_off.endswith("Bearer") else "bearer ef123"

    printed = redact_secrets(f'x-api-key:\n"{cut_off}\n{token}')

    assert "ef123" not in printed
    assert redact_secrets(printed) == printed


@pytest.mark.parametrize(
    "text",
    [
        '("x-api-key", "ab ("x-api-key",\n "ef123")',
        '("x-api-key", "ab ("x-api-key"\n, "ef123")',
        '("x-api-key", "ab (\n"x-api-key", "ef123")',
        '("x-api-key", "ab (b"x-api-key",\n b"ef123")',
        'x-api-key: "ab ("x-api-key",\n "ef123")',
    ],
)
def test_cut_off_quoted_value_leaves_no_later_line_pair_readable(text):
    printed = redact_secrets(text)

    assert "ef123" not in printed
    assert redact_secrets(printed) == printed


def test_a_bytes_value_behind_a_nested_name_is_masked_in_one_pass():
    printed = redact_secrets('x-api-key_x-api-keyab =b"ef123"')

    assert printed == 'x-api-key[REDACTED] =b"[REDACTED]"'
    assert redact_secrets(printed) == printed


@pytest.mark.parametrize(
    "text",
    [
        r"""headers={'x-api-key': b'ab\\'}, retry={'x-api-key': 'ef123'}""",
        'h["x-api-key"] =\n         "ab\\\\", {"x-api-key": "ef123"}',
        '("x-api-key",\n "ab\\\\", {"x-api-key": "ef123"}',
        r'''x-api-key: b"ab\\", x-api-key: "ef123"''',
    ],
)
def test_a_backslash_before_a_closing_quote_leaves_the_next_value_masked(text):
    printed = redact_secrets(text)

    assert "ef123" not in printed
    assert redact_secrets(printed) == printed


@pytest.mark.parametrize(
    "key",
    [
        "sk-proj-Zq9vVALUE",
        "sk-ant-Zq9vVALUE",
        "AIza" + "Zq9v" * 6,
        "xai-" + "Zq9v" * 5,
        "LLM_1_" + "Zq9v" * 5,
    ],
)
@pytest.mark.parametrize("before", ["é", "キー"])
def test_key_after_a_non_ascii_letter_is_masked_whole(key, before):
    printed = redact_secrets(f"bad key {before}{key}")

    assert printed == f"bad key {before}[REDACTED]"
    assert redact_secrets(printed) == printed


def test_token_behind_a_bearer_after_a_non_ascii_letter_is_masked():
    token = "Zq9v" * 5

    assert redact_secrets(f"ébearer {token}") == "ébearer [REDACTED]"


@pytest.mark.parametrize(
    "text",
    [
        "ésk-SK",
        "言語はsk-SK",
        "ésk-SK.",
        "ésk-SK, then",
        "ésk-SK/app.py",
        "ésk-SK.UTF-8",
        "ésk-SKの設定",
    ],
)
def test_locale_name_after_a_non_ascii_letter_prints_as_before(text):
    assert redact_secrets(text) == text
    assert redact_except_locales(text) == text


@pytest.mark.parametrize(
    "key", ["sk-SK-Zq9vZq9vZq9v", "sk-AB.Zq9vZq9vZq9v", "sk-SKZq9vZq9vZq9v"]
)
def test_key_shaped_like_a_locale_after_a_non_ascii_letter_is_masked(key):
    assert redact_secrets(f"é{key}") == "é[REDACTED]"
    assert redact_except_locales(f"é{key}") == "é[REDACTED]"


def test_a_key_beside_a_locale_after_a_non_ascii_letter_is_masked():
    printed = redact_except_locales("ésk-SK/sk-Zq9vZq9vZq9v")

    assert "Zq9v" not in printed


@pytest.mark.parametrize("glued", ["a", "7", "_"])
def test_key_after_an_ascii_word_character_prints_as_before(glued):
    text = f"{glued}sk-Zq9vZq9vZq9v"

    assert redact_secrets(text) == text


@pytest.mark.parametrize(
    "text",
    [
        # A value cut off before the next header name.
        'x-api-key: "ab "x-api-key": "ef123"',
        'x-api-key: "ab "x-api-key_zz999": "ef123"',
        '{"x-api-key": "ab "x-api-key": "ef123"}',
        '{\\"x-api-key\\": \\"ab \\"x-api-key\\": \\"ef123\\"}',
        'x-api-key: "ab "x-api-key": b"ef123"',
        # A backslash before the closing quote.
        r"""{'x-api-key': 'ab\\'} {'x-api-key': 'ef123'}""",
        r"""{'x-api-key': b'ab\\'} {'x-api-key': 'ef123'}""",
        r"""{'x-api-key': 'ab\'} {'x-api-key': 'ef123'}""",
        r"""("x-api-key", "ab\\") ("x-api-key", "ef123")""",
        r"""h["x-api-key"] = "ab\\"; h["x-api-key"] = "ef123" """,
    ],
)
def test_a_value_running_into_the_next_name_leaves_no_value_readable(text):
    printed = redact_secrets(text)

    for secret in ("ab", "zz999", "ef123"):
        assert secret not in printed
    assert redact_secrets(printed) == printed


@pytest.mark.parametrize(
    "prefix, run",
    [
        ('x-api-key: "ab ', '"x-api-key'),
        ("", 'x-api-key: "ab "'),
        ('x-api-key: "', 'a"'),
        ('("x-api-key", "', 'a"'),
        ("é", "sk-SK."),
        ("", "ésk-SK"),
        ("", "ébearer "),
    ],
)
def test_long_run_of_cut_off_values_is_masked_in_linear_time(prefix, run):
    text = prefix + run * 50_000 + "z"
    started = time.perf_counter()
    redact_secrets(text)
    assert time.perf_counter() - started < 20


@pytest.mark.parametrize(
    "text",
    [
        'x-api-key: "ab "x-api-key": "cd123 "x-api-key": "ef456"',
        r"""{'x-api-key': 'ab\\'} {'x-api-key': 'cd123\\'} {'x-api-key': 'ef456'}""",
        r"""{'x-api-key': b'ab\\'} {'x-api-key': b'cd123\\'} {'x-api-key': 'ef456'}""",
        r"""{'x-api-key': 'ab\\'} {'x-api-key': 'cd123\\'} {"x-api-key": "ef456"}""",
        r"""h["x-api-key"]="ab\\"; h["x-api-key"]="cd123\\"; h["x-api-key"]="ef456" """,
        r"""("x-api-key", "ab\\") ("x-api-key", "cd123\\") ("x-api-key", "ef456")""",
        'x-api-key: "ab "x-api-key": "cd123 Bearer "x-api-key": "ef456"',
    ],
)
def test_every_value_in_a_chain_of_cut_off_values_is_masked(text):
    printed = redact_secrets(text)

    for secret in ("ab", "cd123", "ef456"):
        assert secret not in printed
    assert redact_secrets(printed) == printed


def test_a_cut_off_bearer_behind_a_bytes_value_is_masked_in_one_pass():
    printed = redact_secrets('"x-api-key": b"ab07"h["x-api-key"] = "cd17 Bearer')

    assert "ab07" not in printed
    assert "cd17" not in printed
    assert redact_secrets(printed) == printed


def test_a_token_below_a_bearer_after_a_non_ascii_letter_is_masked():
    token = "Zq9v" * 5

    printed = redact_secrets(f'x-api-key:\n"abc ébearer\n{token}')

    assert token not in printed
    assert redact_secrets(printed) == printed


@pytest.mark.parametrize(
    "prefix, run",
    [
        ("", '"x-api-key": "ab '),
        ("", '("x-api-key", "ab '),
        ('"x-api-key": "', '"x-api-keyx'),
        ('"x-api-key": "a', " " * 3 + '"x-api-key" '),
        ("x-api-key ", "ébearer\n"),
    ],
)
def test_long_chain_of_cut_off_values_is_masked_in_linear_time(prefix, run):
    text = prefix + run * 20_000 + "z"
    started = time.perf_counter()
    redact_secrets(text)
    assert time.perf_counter() - started < 20


@pytest.mark.parametrize(
    "text",
    [
        # A pair behind a cut-off bytes value.
        '"x-api-key"=b\'ab07("x-api-key", b\'cd17\\\'é',
        # A value ending in `Bearer` does not leave the one behind it readable.
        "'x-api-key'='ab07'x-api-key'='cd17 Bearer ",
        # Quotes of both kinds and escaped ones.
        (
            '"X-Api-Key": \'ab07"), "X-Api-Key"=b"cd17\'; x-api-key:\n'
            '"ef27 ébearer, \\"x-api-key\\": b\'gh37\',  Bearer'
        ),
        (
            'x-api-key_v2\n\'ab07") ("X-Api-Key" = \\"cd17\'éx-api-key_v2\n'
            "b'ef27 ébearer Bearer"
        ),
    ],
)
def test_values_behind_a_quoted_name_are_hidden_in_mixed_text(text):
    printed = redact_secrets(text)

    for secret in ("ab07", "cd17", "ef27", "gh37"):
        assert secret not in printed
    assert redact_secrets(printed) == printed


@pytest.mark.parametrize("run", [".", "é", "a.", "\\", "bearer", "[REDACTED]"])
def test_long_value_behind_a_quoted_name_is_masked_in_linear_time(run):
    text = '"x-api-key": "a' + run * 200_000
    started = time.perf_counter()
    redact_secrets(text)
    assert time.perf_counter() - started < 20


@pytest.mark.parametrize(
    "text",
    [
        '"x-api-key":b"$;|<>Bearer zzzzzzzx-api-key',
        '"x-api-key"=b"éüñ Bearer zzzzzzzx-api-key',
    ],
)
def test_symbols_before_a_cut_off_bearer_stay_masked(text):
    printed = redact_secrets(text)

    for marker in ("$;|<>", "éüñ", "zzzzzzz"):
        assert marker not in printed
    assert redact_secrets(printed) == printed


def test_the_json_form_hides_no_value_behind_a_quoted_name():
    text = '"x-api-key": "[REDACTED]"\n"x-api-key": "[REDACTED]\\"\nnext'

    assert redact_as_json_writes(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "Zaplanuj trasę Gdańsk-Sopot-Gdynia.",
        "påsk-helgen",
        "使用sk-learn",
        "Gdańsk-Gdynia-S6, autostrada Gdańsk-A1",
        "Gdańsk-2024-2025",
        "ésk-SK.ISO8859-2",
        "ésk-SK.ISO88592",
        "ésk-SK.windows1250",
        "ésk-SK.properties",
        "設定sk-SK.strings",
    ],
)
def test_words_and_locale_names_after_a_non_ascii_letter_print_as_before(text):
    assert redact_secrets(text) == text
    assert redact_except_locales(text) == text


@pytest.mark.parametrize(
    "key",
    [
        "sk-Zq9vZq9v",
        "sk-" + "AbCdEfGh" * 6,
        "sk-proj-Ab_Zq9vZq9vZq-9v",
        "sk-ant-api03-Zq9vZq9vZq9v",
        "sk-SK.Zq9vZq9vZq9v",
    ],
)
def test_text_shaped_like_a_key_after_a_non_ascii_letter_is_masked(key):
    assert redact_secrets(f"é{key}") == "é[REDACTED]"


def test_a_word_with_digits_after_a_non_ascii_letter_is_masked():
    assert redact_secrets("Gdańsk-Terminal2024") == "Gdań[REDACTED]"


@pytest.mark.parametrize(
    "text",
    [
        'x-api-key: "ab "x-api-key": ef123',
        "x-api-key: 'ab 'x-api-key': ef123",
        r"x-api-key: \"ab \"x-api-key\": ef123",
        'x-api-key: "ab "x-api-key_2": ef123',
        'x-api-key: "ab "x-api-key":\nef123',
        'x-api-key: "ab "x-api-key": "cd "x-api-key": ef123',
        'x-api-key: b"ab "x-api-key": ef123',
        'x-api-key: "ab "x-api-key"] = ef123',
        '("x-api-key", "ab "x-api-key": ef123',
        'x-api-key: "ab "x-api-key": Bearer ef123',
        # Cut off right behind its opening quote.
        'x-api-key: ""x-api-key": ef123',
        r"x-api-key: \"\"x-api-key\": ef123",
        'x-api-key: "ab "x-api-key": ""x-api-key": ef123',
        # Another mask takes the `Authorization` name in front of the token.
        'x-api-key: "ab "x-api-key": Authorization: "Bearer ef123"',
        'x-api-key: "ab "x-api-key": "cd "Authorization": "Bearer ef123"',
        'x-api-key "x-api-key ""Authorization":"Bearer ef123',
    ],
)
def test_bare_value_behind_a_cut_off_quoted_one_is_masked(text):
    printed = redact_secrets(text)

    assert "ef123" not in printed
    assert redact_secrets(printed) == printed


@pytest.mark.parametrize(
    "text",
    [
        '{"x-api-key": api_key}',
        '"x-api-key": "[REDACTED]", "x-api-key": api_key',
    ],
)
def test_a_name_behind_a_closed_value_keeps_the_code_after_it(text):
    assert redact_secrets(text) == text


@pytest.mark.parametrize(
    ("text", "printed"),
    [
        (
            '{"Authorization": "Bearer abcdef123"}',
            '{"Authorization": "Bearer [REDACTED]"}',
        ),
        (
            r"{\"authorization\":\"bearer ab~12\"}",
            r"{\"authorization\":\"bearer [REDACTED]\"}",
        ),
        ("Authorization: 'Bearer abc123'", "Authorization: 'Bearer [REDACTED]'"),
        ('Authorization="Bearer abc123"', 'Authorization="Bearer [REDACTED]"'),
        (
            'headers["Authorization"] = "Bearer abc123"',
            'headers["Authorization"] = "Bearer [REDACTED]"',
        ),
        (
            '("Authorization", "Bearer abc123")',
            '("Authorization", "Bearer [REDACTED]")',
        ),
        (
            '{"Authorization": ["Bearer abc123"]}',
            '{"Authorization": ["Bearer [REDACTED]"]}',
        ),
        (
            '"Proxy-Authorization": b"Bearer abc123"',
            '"Proxy-Authorization": b"Bearer [REDACTED]"',
        ),
        (
            "[(b'Authorization', b'Bearer abc123')]",
            "[(b'Authorization', b'Bearer [REDACTED]')]",
        ),
        (
            '("Proxy-Authorization", "Bearer abc123")',
            '("Proxy-Authorization", "Bearer [REDACTED]")',
        ),
        (
            "(b'proxy-authorization', b'Bearer abc123')",
            "(b'proxy-authorization', b'Bearer [REDACTED]')",
        ),
    ],
)
def test_short_bearer_value_in_a_quoted_authorization_header_is_masked(text, printed):
    assert redact_secrets(text) == printed
    assert redact_secrets(printed) == printed


@pytest.mark.parametrize(
    "text",
    [
        "bearer token",
        'the "bearer token" scheme',
        '{"note": "Bearer token"}',
        '"authorization" "bearer token"',
        '["authorization", "bearer token"]',
        "Authorization uses a bearer token",
    ],
)
def test_prose_after_bearer_without_a_header_name_prints_as_before(text):
    assert redact_secrets(text) == text


@pytest.mark.parametrize(
    "text, printed",
    [
        ("Authorization=Bearer abc123", "Authorization=Bearer [REDACTED]"),
        ("authorization = bearer abc123", "authorization = bearer [REDACTED]"),
        ("Proxy-Authorization:=Bearer ab~12", "Proxy-Authorization:=Bearer [REDACTED]"),
        ("Authorization==Bearer\nabc123", "Authorization==Bearer\n[REDACTED]"),
        # The value can hold a header name, whose own value stays masked.
        (
            "Authorization=Bearer x-api-key: ef123",
            "Authorization=Bearer [REDACTED] [REDACTED]",
        ),
    ],
)
def test_short_bearer_value_behind_authorization_equals_is_masked(text, printed):
    assert redact_secrets(text) == printed
    assert redact_secrets(printed) == printed


@pytest.mark.parametrize(
    "text, printed",
    [
        ('"Authorization"=Bearer abc123', '"Authorization"=Bearer [REDACTED]'),
        (
            'headers["Authorization"]=Bearer abc123',
            'headers["Authorization"]=Bearer [REDACTED]',
        ),
        (
            r"{\"Authorization\"=Bearer abc123",
            r"{\"Authorization\"=Bearer [REDACTED]",
        ),
        ('Authorization=Bearer "abc123"', 'Authorization=Bearer "[REDACTED]"'),
        ("Authorization=Bearer 'ab~12'", "Authorization=Bearer '[REDACTED]'"),
        ("Authorization=Bearer%20abc123", "Authorization=Bearer%20[REDACTED]"),
        ("Authorization=Bearer%20abc%2F123%3D", "Authorization=Bearer%20[REDACTED]"),
        (
            "Authorization=Bearer%20abc123%20next",
            "Authorization=Bearer%20[REDACTED]%20next",
        ),
    ],
)
def test_quoted_and_encoded_bearer_forms_behind_authorization_equals_are_masked(
    text, printed
):
    assert redact_secrets(text) == printed
    assert redact_secrets(printed) == printed


@pytest.mark.parametrize(
    "text, printed",
    [
        ('Authorization="Bearer%20abc123"', 'Authorization="Bearer%20[REDACTED]"'),
        ("Authorization='Bearer%20abc123'", "Authorization='Bearer%20[REDACTED]'"),
        (
            '{"Authorization": "Bearer%20abc123"}',
            '{"Authorization": "Bearer%20[REDACTED]"}',
        ),
        (
            '{"Authorization": ["Bearer%20abc123"]}',
            '{"Authorization": ["Bearer%20[REDACTED]"]}',
        ),
        ('"Authorization": Bearer abc123', '"Authorization": Bearer [REDACTED]'),
        (
            'headers["Authorization"]: Bearer abc123',
            'headers["Authorization"]: Bearer [REDACTED]',
        ),
        ('Authorization: Bearer "abc123"', 'Authorization: Bearer "[REDACTED]"'),
        ("Authorization: Bearer%20abc123", "Authorization: Bearer%20[REDACTED]"),
        ("Authorization:Bearer%20ab~12%3D", "Authorization:Bearer%20[REDACTED]"),
    ],
)
def test_quoted_and_encoded_bearer_forms_behind_authorization_are_masked(text, printed):
    assert redact_secrets(text) == printed
    assert redact_secrets(printed) == printed


@pytest.mark.parametrize(
    "text, printed",
    [
        ("Authorization: Bearer ab~12", "Authorization: Bearer [REDACTED]"),
        ("authorization bearer ab~12~", "authorization bearer [REDACTED]"),
        ("Authorization: Bearer ~abc123", "Authorization: Bearer [REDACTED]"),
        (
            "Proxy-Authorization:Bearer abcdefghijklmnop~zz, next",
            "Proxy-Authorization:Bearer [REDACTED], next",
        ),
        # What stands behind a header name in the token stays masked.
        (
            "Authorization: Bearer ab~x-api-key: ef123",
            "Authorization: Bearer [REDACTED] [REDACTED]",
        ),
        (
            "Authorization: Bearer ab~Authorization=Bearer abc123",
            "Authorization: Bearer [REDACTED] [REDACTED]",
        ),
    ],
)
def test_bearer_token_behind_authorization_is_masked_past_a_tilde(text, printed):
    assert redact_secrets(text) == printed
    assert redact_secrets(printed) == printed


@pytest.mark.parametrize(
    "text",
    [
        'x-api-key: "ab x-api-key": ef123',
        "x-api-key: 'ab x-api-key'= ef123",
        'x-api-key: "ab x-api-key_v2": ef123',
        'x-api-key: "ab "x-api-key", ef123',
        "x-api-key: 'ab 'x-api-key', ef123",
        '{\\"x-api-key\\": \\"ab \\"x-api-key\\", ef123',
    ],
)
def test_bare_value_behind_a_cut_off_x_api_key_value_is_masked(text):
    printed = redact_secrets(text)
    assert "ef123" not in printed
    assert redact_secrets(printed) == printed


@pytest.mark.parametrize(
    "text",
    [
        'Authorization=Bearer Authorization: "Bearer abc123"',
        'Authorization=Bearer\nauthorization = "Bearer abc123"',
        'Authorization=Bearer ("Authorization", "Bearer abc123")',
        "Authorization=Bearer Authorization=Bearer abc123",
        'x-api-key: "ab "x-api-key",\nx-api-key: "cd "x-api-key": gh456',
        'x-api-key: "ab x-api-key": x-api-key: "cd "x-api-key": gh456',
        'x-api-key: "ab x-api-key": x-api-key: "cd x-api-key": gh456',
    ],
)
def test_a_new_form_does_not_take_the_next_header_name_from_its_value(text):
    printed = redact_secrets(text)
    assert "abc123" not in printed
    assert "gh456" not in printed
    assert redact_secrets(printed) == printed


@pytest.mark.parametrize(
    "text",
    [
        '["x-api-key", "~bearer :]Authorization=Bearer x-api-key"x-api-key", gh456',
        # The later name can be seen only once the first name's tail is masked.
        'x-api-key.value, "x-api-key": gh456',
    ],
)
def test_a_mask_that_uncovers_another_value_is_followed_up_in_the_same_pass(text):
    printed = redact_secrets(text)

    assert "gh456" not in printed
    assert redact_secrets(printed) == printed


def test_prose_behind_a_value_that_holds_a_header_name_is_printed():
    printed = redact_secrets('x-api-key: "ab x-api-key" header is missing')

    assert printed == 'x-api-key: "[REDACTED]" header is missing'


@pytest.mark.parametrize(
    "run",
    [
        " ",
        "\\",
        '"',
        "[",
        ":",
        "a",
        'authorization":',
        'x-api-key: "a ',
        'authorization: "bearer a" ',
        "%20",
        "~",
        "~a",
        "%2F",
    ],
)
@pytest.mark.parametrize(
    "prefix",
    [
        "authorization",
        'x-api-key: "a "x-api-key"',
        "authorization=bearer",
        "authorization: bearer ",
        'authorization: "bearer%20',
        '"authorization": bearer',
    ],
)
def test_long_run_behind_a_header_name_is_masked_in_linear_time(prefix, run):
    text = prefix + run * 100_000
    started = time.perf_counter()
    redact_secrets(text)
    assert time.perf_counter() - started < 20


def test_a_tail_stays_masked_when_the_header_name_in_front_of_it_is_masked():
    text = 'Authorization:"Bearer%20ab.Authorization:Bearer cd~34"'
    printed = redact_secrets(text)

    assert "cd" not in printed
    assert "34" not in printed
    assert redact_secrets(printed) == printed
