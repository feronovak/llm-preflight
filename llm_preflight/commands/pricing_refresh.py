"""The `pricing-refresh` command."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from .. import catalog as model_catalog
from ..features import apply_model_aliases
from ..pricing import (
    pricing_coverage_report,
    pricing_freshness_report,
    resolve_pricing,
)
from ..runner import load_config
from . import common


def _require_alias_objects(config: dict[str, Any]) -> None:
    used = [model for model in config.get("models", []) if isinstance(model, str)]
    if not used:
        return
    aliases = config.get("aliases")
    if not isinstance(aliases, dict):
        aliases = {}
    for name in dict.fromkeys(used):
        alias = aliases.get(name)
        if not isinstance(alias, dict) or "model" not in alias:
            raise ValueError(f"aliases.{name} must be an object with 'model'")


def _with_priced_rows(
    config: dict[str, Any], priced: list[dict[str, Any]]
) -> dict[str, Any]:
    """Put each priced row back where it came from: alias definition or list slot."""
    updated = copy.deepcopy(config)
    for index, (raw, row) in enumerate(zip(config.get("models", []), priced)):
        if isinstance(raw, str):
            updated["aliases"][raw] = row
        else:
            updated["models"][index] = row
    return updated


def _pricing_refresh_main(argv: list[str]) -> None:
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
    config = load_config(args.config)
    _require_alias_objects(config)
    resolved = apply_model_aliases(config)
    providers = {args.provider} if args.provider else {"openrouter"}
    sources = [
        {**source, "limit": 1000, "api_key_env": None}
        for source in config.get("discovery", [])
        if source.get("provider") in providers
    ]
    if not sources and any(
        model.get("provider") == "openrouter" for model in resolved.get("models", [])
    ):
        sources = [{"provider": "openrouter", "limit": 1000, "api_key_env": None}]
    catalog: list[dict[str, Any]] = []
    if not args.offline:
        for source in sources:
            catalog.extend(model_catalog.discover_models(source))
    resolution = resolve_pricing(
        resolved.get("models", []),
        {
            "catalog": catalog,
            "source_url": "https://openrouter.ai/api/v1/models",
        }
        if catalog
        else None,
    )
    models = resolution["models"]
    payload = {
        "ok": True,
        "changes": resolution["changes"],
        "written": args.write,
        "offline": args.offline,
        "pricing_fingerprint": resolution["fingerprint"],
        "pricing_warnings": pricing_freshness_report(
            models,
            max_age_days=args.max_age_days,
            enforce_override_freshness=bool(config.get("require_current_pricing")),
        )["warnings"],
        "pricing_coverage": pricing_coverage_report(
            models,
            max_age_days=args.max_age_days,
            require_current_pricing=bool(config.get("require_current_pricing")),
        ),
    }
    if args.write:
        common.write_json(args.config, _with_priced_rows(config, models), force=True)
    print(
        json.dumps(payload, indent=2)
        if args.json
        else "\n".join(
            [f"Pricing changes: {len(payload['changes'])}"]
            + [
                f"- {change['provider']}:{change['model']}: "
                f"{change['before']} -> {change['after']}"
                for change in payload["changes"]
            ]
        )
    )
