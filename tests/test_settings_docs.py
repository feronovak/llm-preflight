"""The settings pages, the examples and the MCP schema match what the build does."""

from __future__ import annotations

import json
import sys
from contextlib import suppress
from datetime import datetime
from pathlib import Path

import pytest
from conftest import SNAPSHOT_REVIEW_DAY

from llm_preflight import config, mcp_schema
from llm_preflight.cli import main

ROOT = Path(__file__).parents[1]


def _price_change_dates() -> list[str]:
    found: set[str] = set()

    def walk(value):
        if isinstance(value, dict):
            if isinstance(value.get("from"), str):
                found.add(value["from"])
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    data = json.loads((ROOT / "llm_preflight/data/models.json").read_text())
    walk(data["prices"])
    return sorted(found)


@pytest.mark.parametrize(
    "example", ["approved-smoke", "current-model-comparison", "gemini-4-carbon"]
)
@pytest.mark.parametrize(
    "day", [SNAPSHOT_REVIEW_DAY.isoformat(), *_price_change_dates()]
)
def test_example_stays_under_its_cost_cap_after_a_price_change(
    monkeypatch, capsys, example, day
):
    class Day(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromisoformat(day).replace(tzinfo=tz)

    monkeypatch.setattr("llm_preflight.pricing.datetime", Day)
    path = str(ROOT / f"examples/{example}.json")
    monkeypatch.setattr(
        sys, "argv", ["llm-preflight", path, "--dry-run", "--json", "--no-env-file"]
    )
    # A dry run also exits non-zero for refusals that are not about the cost cap.
    with suppress(SystemExit):
        main()
    plan = json.loads(capsys.readouterr().out)
    cap = plan["budget_limits"]["max_estimated_cost_usd"]
    assert plan["maximum_estimated_cost_usd"] <= cap


def test_the_schema_page_names_every_top_level_setting():
    page = (ROOT / "docs/reference/configuration-schema.md").read_text()
    assert [name for name in config._TOP_LEVEL if f"`{name}`" not in page] == []


def test_validate_config_name_is_text_or_null():
    tools = {tool["name"]: tool for tool in mcp_schema.tools()}
    name = tools["validate_config"]["outputSchema"]["properties"]["name"]
    assert name["type"] == ["string", "null"]
