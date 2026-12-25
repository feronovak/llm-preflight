import json
import sys

from llm_preflight import cli


def test_interactive_doctor_loads_the_env_file(monkeypatch, tmp_path, capsys):
    (tmp_path / "team.env").write_text("TEST_OPENAI_KEY=not-for-output\n")
    config = tmp_path / "benchmark.json"
    config.write_text(
        '{"env_file":"team.env","prompt":"ok",'
        '"models":[{"provider":"openai","model":"gpt-test",'
        '"api_key_env":"TEST_OPENAI_KEY"}]}'  # pragma: allowlist secret
    )
    monkeypatch.delenv("TEST_OPENAI_KEY", raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", str(config), "--interactive", "--doctor", "--json"],
    )

    cli.main()

    report = json.loads(capsys.readouterr().out)
    assert report["environment"]["status"] == "present"
    assert report["checks"][0]["credential_source"] == "env_file"
