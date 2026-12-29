"""The `pricing-refresh` command."""

from __future__ import annotations

import argparse
import copy
import json
from datetime import date
from pathlib import Path
from typing import Any

from .. import catalog as model_catalog
from .. import clock
from ..config import apply_model_aliases, check_config, load_config, load_json
from ..pricing import (
    drops_owner_price,
    pricing_coverage_report,
    pricing_freshness_report,
    resolve_pricing,
)
from . import common


def _with_priced_rows(
    config: dict[str, Any], priced: list[dict[str, Any]]
) -> dict[str, Any]:
    """Put each priced row back where it came from: alias definition or list slot.

    A row whose owner price fields saving the priced row would lose stays as it was.
    """
    updated = copy.deepcopy(config)
    for index, (raw, row) in enumerate(
        zip(config.get("models", []), priced, strict=True)
    ):
        original = config["aliases"][raw] if isinstance(raw, str) else raw
        if drops_owner_price(original, row):
            continue
        if isinstance(raw, str):
            updated["aliases"][raw] = row
        else:
            updated["models"][index] = row
    return updated


def _arguments(argv: list[str]) -> argparse.Namespace:
    parser = common.Parser(prog=f"{common.display_command()} pricing-refresh")
    parser.add_argument("config", type=Path)
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--provider", choices=("openrouter",))
    parser.add_argument("--max-age-days", type=int, default=30)
    args = parser.parse_args(argv)
    if args.max_age_days < 0:
        parser.error("--max-age-days must be zero or greater")
    return args


def _discovery_sources(
    config: dict[str, Any], models: list[dict[str, Any]], provider: str | None
) -> list[dict[str, Any]]:
    """The keyless listings to read: the config's own, else the public one."""
    providers = {provider} if provider else {"openrouter"}
    sources = [
        {**source, "limit": 1000, "api_key_env": None}
        for source in config.get("discovery", [])
        if source.get("provider") in providers
    ]
    if not sources and any(model.get("provider") == "openrouter" for model in models):
        sources = [{"provider": "openrouter", "limit": 1000, "api_key_env": None}]
    return sources


def _listed_models(sources: list[dict[str, Any]], today: date) -> list[dict[str, Any]]:
    model_catalog.require_usable_sources(sources)
    catalog: list[dict[str, Any]] = []
    for source in sources:
        catalog.extend(model_catalog.discover_models(source, today))
    return catalog


def _payload(
    config: dict[str, Any],
    resolution: dict[str, Any],
    args: argparse.Namespace,
    today: date,
) -> dict[str, Any]:
    models = resolution["models"]
    return {
        "ok": True,
        "changes": resolution["changes"],
        "written": args.write,
        "offline": args.offline,
        "pricing_fingerprint": resolution["fingerprint"],
        "pricing_warnings": pricing_freshness_report(
            models,
            today,
            max_age_days=args.max_age_days,
            enforce_override_freshness=bool(config.get("require_current_pricing")),
        )["warnings"],
        "pricing_coverage": pricing_coverage_report(
            models,
            today,
            max_age_days=args.max_age_days,
            require_current_pricing=bool(config.get("require_current_pricing")),
        ),
    }


def _change_line(change: dict[str, Any]) -> str:
    line = (
        f"- {change['provider']}:{change['model']}: "
        f"{change['before']} -> {change['after']}"
    )
    if "pricing_tiers" in change:
        line += "; prices by prompt size or hour changed"
    if "cache_write_input_cost_per_million" in change:
        line += "; cache-write price changed"
    return line


def pricing_refresh_main(argv: list[str]) -> None:
    args = _arguments(argv)
    config = load_config(args.config)
    check_config(config, runnable=False)
    resolved = apply_model_aliases(config)
    sources = _discovery_sources(config, resolved.get("models", []), args.provider)
    today = clock.today_utc()
    catalog = [] if args.offline else _listed_models(sources, today)
    resolution = resolve_pricing(
        resolved.get("models", []),
        {
            "today": today,
            "catalog": catalog,
            **(
                {"source_url": "https://openrouter.ai/api/v1/models"} if catalog else {}
            ),
        },
    )
    payload = _payload(config, resolution, args, today)
    if args.write:
        updated = _with_priced_rows(load_json(args.config), resolution["models"])
        common.write_json(args.config, updated, force=True)
    print(
        json.dumps(payload, indent=2)
        if args.json
        else "\n".join(
            [f"Pricing changes: {len(payload['changes'])}"]
            + [_change_line(change) for change in payload["changes"]]
        )
    )
