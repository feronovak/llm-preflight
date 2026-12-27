import io
import os
import socket
import urllib.error
import urllib.request
import urllib.response
from email.message import Message

import pytest

from llm_preflight.env import load_env_file, resolve_config_env_file
from llm_preflight.security import (
    NoRedirectHandler,
    open_public_url,
    require_http_url,
)


def test_loads_production_env_without_overwriting_existing_value(tmp_path, monkeypatch):
    path = tmp_path / ".env.production"
    path.write_text(
        'OPENAI_API_KEY="from-file"\n'
        "GEMINI_API_KEY='gemini-file'\n"
        "# ignored comment\n"
    )
    monkeypatch.setenv("OPENAI_API_KEY", "already-set")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    load_env_file(path)

    assert os.environ["OPENAI_API_KEY"] == "already-set"
    assert os.environ["GEMINI_API_KEY"] == "gemini-file"


def test_missing_env_file_is_allowed(tmp_path):
    load_env_file(tmp_path / ".env.production")


def test_config_env_file_reference_is_relative_and_cannot_escape_config_directory(
    tmp_path,
):
    config = tmp_path / "bench" / "benchmark.json"
    config.parent.mkdir()

    resolved, source = resolve_config_env_file(
        config, {"env_file": "credentials/team.env"}
    )

    assert resolved == config.parent / "credentials/team.env"
    assert source == "config"
    with pytest.raises(ValueError, match="must stay within the config directory"):
        resolve_config_env_file(config, {"env_file": "../shared.env"})


def test_explicit_env_file_precedes_config_reference_and_no_env_disables_all(tmp_path):
    config = tmp_path / "benchmark.json"
    explicit = tmp_path / "selected.env"

    resolved, source = resolve_config_env_file(
        config,
        {"env_file": "credentials/team.env"},
        explicit=explicit,
    )

    assert resolved == explicit
    assert source == "explicit"
    assert resolve_config_env_file(
        config, {"env_file": "credentials/team.env"}, no_env_file=True
    ) == (None, "disabled")


def test_config_env_file_reference_rejects_symlink_escape_and_accepts_windows_separators(
    tmp_path,
):
    config = tmp_path / "benchmark.json"
    outside = tmp_path.parent / "outside.env"
    outside.write_text("KEY=value\n")
    credentials = tmp_path / "credentials"
    credentials.mkdir()
    (credentials / "escape.env").symlink_to(outside)

    with pytest.raises(ValueError, match="must stay within the config directory"):
        resolve_config_env_file(config, {"env_file": "credentials/escape.env"})

    resolved, source = resolve_config_env_file(
        config, {"env_file": r"credentials\\team.env"}
    )
    assert resolved == credentials / "team.env"
    assert source == "config"


def test_load_env_file_strips_the_export_keyword(tmp_path, monkeypatch):
    path = tmp_path / ".env.production"
    path.write_text("export EXPORTED_KEY=value\n")
    monkeypatch.delenv("EXPORTED_KEY", raising=False)

    load_env_file(path)

    assert os.environ["EXPORTED_KEY"] == "value"


def test_load_env_file_rejects_a_line_without_an_equals_sign(tmp_path):
    path = tmp_path / ".env.production"
    path.write_text("NOT_AN_ASSIGNMENT\n")

    with pytest.raises(ValueError, match="expected KEY=value"):
        load_env_file(path)


def test_load_env_file_sets_the_lines_before_a_malformed_one(tmp_path, monkeypatch):
    path = tmp_path / ".env.production"
    path.write_text("EARLIER_KEY=value\nNOT_AN_ASSIGNMENT\n")
    monkeypatch.setenv("EARLIER_KEY", "")
    monkeypatch.delenv("EARLIER_KEY")

    with pytest.raises(ValueError, match=":2: expected KEY=value"):
        load_env_file(path)

    assert os.environ["EARLIER_KEY"] == "value"


def test_load_env_file_rejects_an_invalid_variable_name(tmp_path):
    path = tmp_path / ".env.production"
    path.write_text("1INVALID=value\n")

    with pytest.raises(ValueError, match=r":1: invalid variable name$"):
        load_env_file(path)


@pytest.mark.parametrize(
    "line",
    [
        "OPENAI_API_KEY: sk-test-not-a-real-key==",
        "c2stdGVzdC1ub3QtYS1yZWFs+a2V5==",  # pragma: allowlist secret
    ],
)
def test_load_env_file_error_does_not_repeat_the_line(tmp_path, line):
    path = tmp_path / ".env.production"
    path.write_text(f"# keys\n{line}\n")

    with pytest.raises(ValueError) as exc_info:
        load_env_file(path)

    assert str(exc_info.value) == f"{path}:2: invalid variable name"


def test_load_env_file_strips_unquoted_inline_comments(tmp_path, monkeypatch):
    path = tmp_path / ".env.production"
    path.write_text('PLAIN_KEY=value # comment\nQUOTED_KEY="value # not comment"\n')
    monkeypatch.delenv("PLAIN_KEY", raising=False)
    monkeypatch.delenv("QUOTED_KEY", raising=False)

    load_env_file(path)

    assert os.environ["PLAIN_KEY"] == "value"
    assert os.environ["QUOTED_KEY"] == "value # not comment"


@pytest.mark.parametrize(
    "url", ["http://127.0.0.1/v1", "http://[::1]/v1", "http://169.254.169.254/"]
)
def test_require_http_url_rejects_private_ip_targets(url):
    with pytest.raises(ValueError, match="public host"):
        require_http_url(url)


def test_invalid_scheme_does_not_echo_embedded_credentials():
    with pytest.raises(ValueError, match="embedded credentials") as exc_info:
        require_http_url("file://user:super-secret@example.com/path")

    assert "super-secret" not in str(exc_info.value)


def test_require_http_url_rejects_hostname_resolving_to_private_address(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(socket.AF_INET, 0, 0, "", ("10.0.0.7", 443))],
    )

    with pytest.raises(ValueError, match="public host"):
        require_http_url("https://provider.example/v1")


def _answer(*addresses):
    return lambda *args, **kwargs: [
        (
            socket.AF_INET6 if ":" in address else socket.AF_INET,
            0,
            0,
            "",
            (address, 443),
        )
        for address in addresses
    ]


def test_require_http_url_rejects_mixed_public_and_private_answer(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", _answer("8.8.8.8", "10.0.0.7"))

    with pytest.raises(ValueError, match="public host"):
        require_http_url("https://provider.example/v1")


def test_require_http_url_accepts_all_public_answer(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", _answer("8.8.8.8", "1.1.1.1"))

    require_http_url("https://provider.example/v1")


def test_require_http_url_turns_resolve_failure_into_value_error(monkeypatch):
    def fail(*args, **kwargs):
        raise socket.gaierror("no such host")

    monkeypatch.setattr(socket, "getaddrinfo", fail)

    with pytest.raises(ValueError, match="could not be resolved") as exc_info:
        require_http_url("https://provider.example/v1")

    assert isinstance(exc_info.value.__cause__, OSError)


def test_require_http_url_rejects_empty_answer(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [])

    with pytest.raises(ValueError, match="public host"):
        require_http_url("https://provider.example/v1")


def test_require_http_url_rejects_ipv4_mapped_ipv6_literal():
    with pytest.raises(ValueError, match="public host"):
        require_http_url("http://[::ffff:10.0.0.7]/v1")


def test_require_http_url_rejects_ipv4_mapped_ipv6_resolved_answer(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", _answer("::ffff:10.0.0.7"))

    with pytest.raises(ValueError, match="public host"):
        require_http_url("https://provider.example/v1")


def test_require_http_url_without_resolve_host_never_resolves(monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("must not resolve")

    monkeypatch.setattr(socket, "getaddrinfo", fail)

    require_http_url("https://provider.example/v1", resolve_host=False)


def test_require_http_url_without_resolve_host_still_rejects_private_literal():
    with pytest.raises(ValueError, match="public host"):
        require_http_url("http://10.0.0.7/v1", resolve_host=False)


def test_provider_requests_refuse_redirects_instead_of_following_to_another_host():
    handler = NoRedirectHandler()
    request = urllib.request.Request("https://provider.example/v1")

    with pytest.raises(urllib.error.HTTPError, match="redirects are not allowed"):
        handler.redirect_request(request, None, 302, "Found", {}, "http://127.0.0.1/")


def test_config_env_file_reference_refuses_an_absolute_path(tmp_path):
    config = tmp_path / "benchmark.json"

    with pytest.raises(ValueError, match="must be relative to the config directory"):
        resolve_config_env_file(config, {"env_file": str(tmp_path / "team.env")})


def test_open_public_url_does_not_follow_a_redirect(monkeypatch):
    requested = []

    def redirect(_handler, request):
        requested.append(request.full_url)
        headers = Message()
        headers["Location"] = "https://9.9.9.9/elsewhere"
        response = urllib.response.addinfourl(
            io.BytesIO(), headers, request.full_url, code=302
        )
        response.msg = "Found"
        return response

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", redirect)
    request = urllib.request.Request("https://8.8.8.8/v1")

    with pytest.raises(urllib.error.HTTPError, match="redirects are not allowed"):
        open_public_url(request, timeout=1)

    assert requested == ["https://8.8.8.8/v1"]


@pytest.mark.parametrize("reference", ["", "   ", 7, ["team.env"]])
def test_config_env_file_reference_must_be_a_non_empty_path(tmp_path, reference):
    config = tmp_path / "benchmark.json"

    with pytest.raises(ValueError, match="must be a non-empty relative path"):
        resolve_config_env_file(config, {"env_file": reference})
