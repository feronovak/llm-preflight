"""`models approve`: what an approved entry keeps from the result it came from."""

import json
import sys

from llm_preflight import cli

PRICES = {
    "input_cost_per_million": 1,
    "output_cost_per_million": 2,
    "cached_input_cost_per_million": 3,
    "cache_write_input_cost_per_million": 4,
    "pricing_tiers": [{"input_cost_per_million": 5, "output_cost_per_million": 6}],
    "pricing_metadata": {"source": "config"},
}


def _approve(monkeypatch, tmp_path, result_data):
    result = tmp_path / "result.json"
    result.write_text(json.dumps(result_data), encoding="utf-8")
    approved = tmp_path / "approved.json"
    argv = ["llm-preflight", "models", "approve", "mock:m", "--from", str(result)]
    monkeypatch.setattr(sys, "argv", [*argv, "--approved", str(approved)])

    cli.main()

    (entry,) = json.loads(approved.read_text(encoding="utf-8"))["models"]
    return entry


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
    entry = _approve(monkeypatch, tmp_path, {"models": [row]})

    assert entry["pricing_tiers"] == tiers


def test_models_approve_keeps_every_price_field(monkeypatch, tmp_path):
    row = {"provider": "mock", "model": "m", **PRICES}

    entry = _approve(monkeypatch, tmp_path, {"models": [row]})

    assert list(entry.items()) == list(row.items())


def test_models_approve_drops_every_models_data_price(monkeypatch, tmp_path):
    identity = {"provider": "mock", "model": "m"}
    source = {**identity, **PRICES, "pricing_metadata": {"source": "models overlay"}}
    data = {"models": [identity], "source_config": {"models": [source]}}

    entry = _approve(monkeypatch, tmp_path, data)

    assert entry == identity
