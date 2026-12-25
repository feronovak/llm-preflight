"""`models approve`: what an approved entry keeps from the result it came from."""

import json
import sys

from llm_preflight import cli


def test_models_approve_copies_pricing_tiers(monkeypatch, tmp_path):
    tiers = [
        {
            "up_to_input_tokens": 200_000,
            "input_cost_per_million": 1,
            "output_cost_per_million": 2,
        },
        {"input_cost_per_million": 3, "output_cost_per_million": 4},
    ]
    row = {"provider": "mock", "model": "m", "pricing_tiers": tiers}
    result = tmp_path / "result.json"
    result.write_text(json.dumps({"models": [row]}), encoding="utf-8")
    approved = tmp_path / "approved.json"
    argv = ["llm-preflight", "models", "approve", "mock:m", "--from", str(result)]
    monkeypatch.setattr(sys, "argv", [*argv, "--approved", str(approved)])

    cli.main()

    (entry,) = json.loads(approved.read_text(encoding="utf-8"))["models"]
    assert entry["pricing_tiers"] == tiers
