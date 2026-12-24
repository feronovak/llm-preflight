"""The `catalog` and `models` commands, and the names 3.0.0 removes for them."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from collections.abc import Callable
from contextlib import nullcontext, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .. import capability_ledger, catalog_probe, reporting, runner
from .. import catalog as model_catalog
from .. import compare as comparison
from .. import decision as decisions
from .. import plan as planning
from ..capability_ledger import load_ledger
from ..catalog import classify_catalog_model, model_label, model_name_suffix
from ..catalog_watch import (
    build_candidate_config,
    catalog_diff,
    default_snapshot_path,
    load_snapshot,
    save_snapshot,
    snapshot_catalog,
)
from ..client import PROVIDER_DEFAULTS
from ..contracts import without_prompt_files
from ..eligibility import smoke_eligibility_report
from ..features import (
    apply_model_aliases,
    apply_provider_presets,
    apply_smoke_mode,
    load_json,
)
from ..private_files import write_private_text
from ..profiles import BUILTIN_PROFILES
from ..redaction import redact_secrets
from ..runner import benchmark_run_lock, canonical_test_selector, load_config
from . import common

_ENV_TEMPLATE = """# Copy this file to .env.production beside your benchmark configuration.
# For an existing .env.production, add only missing lines; preserve populated keys.
# Fill only the providers you use. Never commit .env.production or share API keys.
# Key-management pages may require sign-in and API billing activation.

# OpenAI / GPT: https://platform.openai.com/api-keys
OPENAI_API_KEY=""

# Anthropic / Claude: https://platform.claude.com/settings/keys
ANTHROPIC_API_KEY=""

# Google Gemini via AI Studio: https://aistudio.google.com/api-keys
GEMINI_API_KEY=""

# xAI / Grok: sign in and open API keys at https://console.x.ai/
XAI_API_KEY=""

# DeepSeek: https://platform.deepseek.com/api_keys
DEEPSEEK_API_KEY=""

# Alibaba Model Studio / Qwen: use a Singapore key for the default international route.
# https://modelstudio.console.alibabacloud.com/ap-southeast-1/settings/api-key
DASHSCOPE_API_KEY=""

# Z.ai / GLM: use a key with standard API access, not only Coding Plan access.
# https://z.ai/manage-apikey/apikey-list
ZAI_API_KEY=""

# Moonshot / Kimi international API key, separate from Kimi Code subscription keys.
# https://platform.kimi.ai/console/api-keys
MOONSHOT_API_KEY=""

# MiniMax: create a pay-as-you-go API key for the standard native API route.
# https://platform.minimax.io/console/access
MINIMAX_API_KEY=""

# Mistral: create a Studio API key, not a Vibe key.
# https://console.mistral.ai/api-keys
MISTRAL_API_KEY=""

# Meta / Muse: dev.meta.ai dashboard, API keys tab; keys start with LLM_.
MODEL_API_KEY=""

# Cohere / Command: https://dashboard.cohere.com/api-keys
COHERE_API_KEY=""

# OpenRouter: routed models use this key, separately from native provider keys.
# https://openrouter.ai/settings/keys
OPENROUTER_API_KEY=""

# TypeSafe / Jev: optional catalog access; excluded from the text live run.
# Sign in and open API keys at https://console.typesafe.ai/
TYPESAFE_API_KEY=""

# Microsoft Foundry resource key, sent as a Bearer token; set base_url in the config, not here.
FOUNDRY_API_KEY=""

# Amazon Bedrock API key, sent as a Bearer token; set base_url in the config, not here.
AWS_BEARER_TOKEN_BEDROCK=""
"""


def catalog_output(models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return catalog entries safe for terminal/CI output."""
    return redact_secrets(
        [
            {key: value for key, value in model.items() if key != "headers"}
            for model in models
        ]
    )


def _format_catalog_watch(payload: dict[str, Any]) -> str:
    eligibility = payload.get("smoke_eligibility", {}).get("summary", {})
    needs_review = eligibility.get("needs_review", 0)
    review_verb = "needs" if needs_review == 1 else "need"
    eligibility_line = (
        "Smoke eligibility: "
        f"{eligibility.get('eligible', 0)} eligible; "
        f"{needs_review} {review_verb} review.\n"
        if eligibility
        else ""
    )
    if payload["initialized"]:
        categories = ", ".join(
            f"{kind}: {count}" for kind, count in payload["categories"].items()
        )
        return (
            f"Catalog snapshot initialized: {payload['snapshot']}\n"
            f"Tracked models: {payload['models']}\n"
            f"Categories: {categories}\n"
            + eligibility_line
            + "Run this command again after providers update their catalogs.\n"
        )
    lines = [f"Catalog updated: {payload['snapshot']}"]
    lines.append(
        "Categories: "
        + ", ".join(f"{kind}: {count}" for kind, count in payload["categories"].items())
    )
    if eligibility:
        lines.append(eligibility_line.rstrip())
    for label in ("added", "removed", "renamed", "changed"):
        items = payload["diff"][label]
        lines.append(f"{label.title()}: {len(items)}")
        for item in items:
            model = item.get("model", "")
            provider = item.get("provider", "")
            detail = f" ({', '.join(item['fields'])})" if item.get("fields") else ""
            lines.append(f"  {provider}:{model}{detail}")
    return "\n".join(lines) + "\n"


def _select_numbered_models(
    models: list[dict[str, Any]], answer: str, default_all: bool
) -> list[dict[str, Any]]:
    answer = answer.strip().casefold()
    if not answer:
        return list(models) if default_all else []
    if answer == "all":
        return list(models)
    indexes = set()
    for item in [part.strip() for part in answer.split(",") if part.strip()]:
        if item.isdigit():
            indexes.update(common.selected_numbers(item, len(models)))
            continue
        provider, separator, family = item.partition("/")
        provider_matches = {
            index
            for index, model in enumerate(models)
            if model.get("provider", "openai_compatible").casefold()
            == provider.casefold()
        }
        exact_matches = {
            index
            for index in provider_matches
            if separator and models[index]["model"].casefold() == family.casefold()
        }
        matches = exact_matches or {
            index
            for index in provider_matches
            if not separator
            or models[index]["model"].casefold().startswith(family.casefold() + "/")
            or models[index]["model"].casefold().startswith(family.casefold() + "-")
        }
        if not matches:
            raise ValueError(
                "select model numbers, a provider, provider/family, or all"
            )
        indexes.update(matches)
    return [model for index, model in enumerate(models) if index in indexes]


def interactive_catalog_candidate_selection(
    candidates: list[dict[str, Any]],
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> list[dict[str, Any]]:
    """Choose a small text-generation candidate set in two readable stages."""
    eligible = [
        model
        for model in candidates
        if classify_catalog_model(model)["catalog_type"] in {"text-ready", "text-chat"}
    ]
    if not eligible:
        output_fn("No text-generation candidates are available.")
        return []
    providers = list(
        dict.fromkeys(model.get("provider", "openai_compatible") for model in eligible)
    )
    output_fn("=== Choose a provider ===")
    output_fn(
        "Only text-ready models are shown; candidates need a separate one-request probe."
    )
    for index, provider in enumerate(providers, 1):
        count = sum(
            model.get("provider", "openai_compatible") == provider for model in eligible
        )
        label = "model" if count == 1 else "models"
        output_fn(f"  {index}. {provider} — {count} text-generation {label}")
    provider_answer = input_fn("Choose provider numbers/names, or Enter to cancel: ")
    selected_providers = _select_numbered_models(
        [{"provider": provider, "model": provider} for provider in providers],
        provider_answer,
        default_all=False,
    )
    if not selected_providers:
        output_fn("Cancelled.")
        return []
    provider_names = {item["provider"] for item in selected_providers}
    visible = [
        model
        for model in eligible
        if model.get("provider", "openai_compatible") in provider_names
    ]
    output_fn("")
    output_fn("=== Choose models to test ===")
    for index, model in enumerate(visible, 1):
        output_fn(f"  {index}. {model['provider']}:{model['model']}")
    return _select_numbered_models(
        visible,
        input_fn("Choose model numbers, provider/family, or Enter to cancel: "),
        default_all=False,
    )


def interactive_watch_selection(
    watch_config: dict[str, Any],
    approved_config: dict[str, Any],
    candidates: list[dict[str, Any]],
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> tuple[dict[str, Any], str | None, bool] | None:
    """Choose models to try and compare without modifying approval state."""
    output_fn("=== Models to try ===")
    for index, model in enumerate(candidates, 1):
        output_fn(
            f"  {index}. {model.get('provider', 'openai_compatible')}:{model['model']}"
        )
    selected_candidates = _select_numbered_models(
        candidates,
        input_fn(
            "Choose models to try (numbers, provider, provider/family, or all) "
            "or Enter to cancel: "
        ),
        default_all=False,
    )
    if not selected_candidates:
        output_fn("Cancelled.")
        return None

    incumbents = approved_config.get("models", [])
    output_fn("")
    output_fn("=== Your current models ===")
    output_fn("These are not changed; they are only used for comparison.")
    for index, model in enumerate(incumbents, 1):
        output_fn(
            f"  {index}. {model.get('provider', 'openai_compatible')}:{model['model']}"
        )
    selected_incumbents = _select_numbered_models(
        incumbents,
        input_fn(
            "Choose models to compare against "
            "(numbers, provider, provider/family, or all) [all]: "
        ),
        default_all=True,
    )

    output_fn("")
    output_fn("=== Tests ===")
    output_fn(
        "  Recommended: agent-smoke — five production-shaped functional checks; "
        "excludes load."
    )
    tests = [(profile["name"], profile["description"]) for profile in BUILTIN_PROFILES]
    tests.extend(
        (prompt["name"], prompt.get("description", "Custom prompt test."))
        for prompt in watch_config.get("prompts", [])
    )
    for index, (name, description) in enumerate(tests, 1):
        output_fn(f"  {index}. {name} — {description}")
    answer = input_fn(
        "Select tests (numbers/names/agent-smoke/all) or Enter for the config prompt: "
    ).strip()
    if answer.casefold() == "all":
        selected_tests = ",".join(
            profile["name"]
            for profile in BUILTIN_PROFILES
            if "concurrency_levels" not in profile
        )
    elif answer:
        selected_names: list[str] = []
        for item in [part.strip() for part in answer.split(",") if part.strip()]:
            if item.isdigit():
                selected_names.extend(
                    tests[index][0]
                    for index in common.selected_numbers(item, len(tests))
                )
            else:
                selected_names.append(item)
        selected_tests = ",".join(selected_names)
    else:
        selected_tests = None
        if "prompt" not in watch_config:
            raise ValueError("select a test or configure a top-level prompt")
    smoke = input_fn("Use smoke mode? [Y/n]: ").strip().casefold() not in {"n", "no"}
    selected_approved = {"models": selected_incumbents}
    config = build_candidate_config(
        watch_config, selected_approved, selected_candidates
    )
    return config, selected_tests, smoke


def _missing_discovery_keys(config: dict[str, Any]) -> list[str]:
    """Return every configured discovery credential that is not available."""
    missing = []
    for source in config.get("discovery", []):
        provider = source.get("provider", "openai_compatible")
        key_env = source.get(
            "api_key_env", PROVIDER_DEFAULTS.get(provider, {}).get("api_key_env")
        )
        if key_env and not os.environ.get(key_env) and key_env not in missing:
            missing.append(key_env)
    return missing


_CATALOG_WORKSPACE_ENTRIES = (
    "watch.json",
    "approved.json",
    ".env.production",
    "results",
    "candidates.json",
    ".llm-preflight",
)


def _ignore_catalog_workspace(directory: Path) -> None:
    """Keep a catalog workspace out of git without hiding the user's own files.

    A directory that is new, or holds only workspace files, ignores everything.
    Any other directory gets a ``.gitignore`` naming only the workspace files.
    """
    gitignore = directory / ".gitignore"
    if gitignore.is_symlink():
        raise ValueError(".gitignore path must not be a symbolic link")
    others = (
        {entry.name for entry in directory.iterdir()}
        - set(_CATALOG_WORKSPACE_ENTRIES)
        - {".gitignore"}
        if directory.is_dir()
        else set()
    )
    if not others:
        if not gitignore.exists():
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            write_private_text(gitignore, "*\n", label=".gitignore")
        return
    existing = gitignore.read_text(encoding="utf-8") if gitignore.exists() else ""
    present = {line.strip() for line in existing.splitlines()}
    missing = [
        f"/{name}"
        for name in _CATALOG_WORKSPACE_ENTRIES
        if f"/{name}" not in present and f"/{name}/" not in present
    ]
    if missing:
        separator = "" if not existing or existing.endswith("\n") else "\n"
        gitignore.write_text(
            existing + separator + "\n".join(missing) + "\n", encoding="utf-8"
        )


def _create_catalog_env_file(env_path: Path) -> None:
    """Reuse a project-level env file instead of copying credentials."""
    shared_env = env_path.parent.parent / ".env.production"
    if env_path.is_symlink() and not env_path.exists():
        env_path.unlink()
    if shared_env.is_file():
        env_path.symlink_to(os.path.relpath(shared_env, env_path.parent))
        return
    write_private_text(env_path, _ENV_TEMPLATE, label=".env.production")


def _refresh_removal_notice(args: argparse.Namespace) -> None:
    """Name the paid flags of `catalog refresh` that were given, and the way on."""
    given = {
        "--test": args.test,
        "--interactive": args.interactive,
        "--smoke": args.smoke,
        "--tests": args.tests is not None,
        "--dry-run": args.dry_run,
        "--no-save": args.no_save,
        "--output-dir": args.output_dir is not None,
    }
    removed = [flag for flag, used in given.items() if used]
    if not removed:
        return
    command = common.display_command()
    run = [command, "CANDIDATES"]
    if args.interactive:
        run.append("--interactive")
        if not args.no_save:  # a run refuses --approve-to without a saved result
            run += ["--approve-to", "APPROVED"]
    if args.smoke:
        run.append("--smoke")
    if args.tests is not None and not args.interactive:  # the session asks
        run += ["--tests", "LIST"]
    if args.dry_run:
        run.append("--dry-run")
    if args.no_save:
        run.append("--no-save")
    if args.output_dir is not None:
        run += ["--output-dir", "DIR"]
    common.removal_notice(
        f"{', '.join(removed)} from catalog refresh",
        f"{command} catalog prepare WATCH_CONFIG --against APPROVED "
        f"--output CANDIDATES, then {' '.join(run)}",
    )


def _watch_new_main(
    argv: list[str], prog: str | None = None, *, include_approved: bool = False
) -> None:
    parser = common.Parser(
        prog=prog, description="Watch provider catalogs for new models"
    )
    parser.add_argument("config", type=Path, help="watch benchmark JSON configuration")
    parser.add_argument("--snapshot", type=Path, help="local catalog snapshot path")
    parser.add_argument(
        "--write-config",
        type=Path,
        help="write a regular benchmark config for newly discovered models",
    )
    parser.add_argument(
        "--replace",
        action="store_true",
        help="replace an existing candidate config (only with --write-config)",
    )
    parser.add_argument(
        "--all-unapproved",
        action="store_true",
        help="with --write-config, include all currently unapproved models",
    )
    parser.add_argument(
        "--select-candidates",
        action="store_true",
        help="choose a small text-generation candidate set before writing config",
    )
    parser.add_argument("--test", action="store_true", help="compare new candidates")
    parser.add_argument(
        "--against", type=Path, help="approved benchmark JSON configuration"
    )
    parser.add_argument("--tests", help="comma-separated built-in or custom tests")
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--interactive", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--no-save", action="store_true")
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--no-env-file", action="store_true")
    parser.add_argument("--env-file", type=Path)
    args = parser.parse_args(argv)
    _refresh_removal_notice(args)
    args.output_dir = args.output_dir or Path("results")
    if args.no_env_file and args.env_file:
        parser.error("--no-env-file cannot be combined with --env-file")
    if (args.test or args.interactive or args.write_config) and not args.against:
        parser.error("--test, --interactive, and --write-config require --against")

    def ui_output(message: str) -> None:
        print(redact_secrets(message), file=sys.stderr if args.json else sys.stdout)

    def ui_input(prompt: str) -> str:
        return common.interactive_input(redact_secrets(prompt), json_output=args.json)

    common.load_config_env_file(args.config, args)
    watch_config = apply_provider_presets(apply_model_aliases(load_config(args.config)))
    missing_keys = _missing_discovery_keys(watch_config)
    if missing_keys:
        keys = ", ".join(missing_keys)
        raise ValueError(
            f"catalog refresh needs these API keys: {keys}. Add them to "
            f"{args.config.parent / '.env.production'} and run refresh again"
        )
    ledger_path = args.config.parent / ".llm-preflight" / "capabilities.json"
    models = capability_ledger.apply_probe_evidence(
        model_catalog.resolve_models(watch_config), load_ledger(ledger_path)
    )
    snapshot_path = args.snapshot or default_snapshot_path(args.config)
    previous = load_snapshot(snapshot_path)
    current = snapshot_catalog(models)
    diff = catalog_diff(previous, current) if previous is not None else None
    payload = {
        "snapshot": str(snapshot_path),
        "models": len(current),
        "categories": dict(
            sorted(
                Counter(
                    model.get("catalog_type", "unknown") for model in current
                ).items()
            )
        ),
        "initialized": previous is None,
        "diff": diff,
        "smoke_eligibility": smoke_eligibility_report(models, watch_config),
    }
    if not args.test and not args.interactive and not args.write_config:
        save_snapshot(snapshot_path, models)
        print(
            json.dumps(payload, indent=2)
            if args.json
            else _format_catalog_watch(payload)
        )
        return
    approved_config = _load_approved_routes(args.against)
    if any(
        not isinstance(model["model"], str)
        for model in approved_config.get("models", [])
    ):
        raise ValueError(_APPROVED_NEEDS_MODEL)
    approved_models = approved_config.setdefault("models", [])
    if args.write_config:
        if args.all_unapproved:
            approved_keys = {
                (item.get("provider", "openai_compatible"), item["model"])
                for item in approved_config.get("models", [])
            }
            candidates = [
                model
                for model in models
                if (model.get("provider", "openai_compatible"), model["model"])
                not in approved_keys
            ]
        else:
            candidate_keys = {
                (item.get("provider", "openai_compatible"), item["model"])
                for item in (diff["added"] if diff is not None else [])
            }
            candidates = [
                model
                for model in models
                if (model.get("provider", "openai_compatible"), model["model"])
                in candidate_keys
            ]
        eligibility = smoke_eligibility_report(candidates, watch_config)
        eligible_keys = {
            (entry["provider"], entry["model"])
            for entry in eligibility["models"]
            if entry["eligible"]
        }
        candidates = [
            model
            for model in candidates
            if (model.get("provider", "openai_compatible"), model["model"])
            in eligible_keys
        ]
        if not candidates:
            print(
                "No smoke-eligible models to write; review catalog refresh JSON for reasons.",
                file=sys.stderr,
            )
            return
        if args.select_candidates:
            candidates = interactive_catalog_candidate_selection(
                candidates, input_fn=common.interactive_input
            )
            if not candidates:
                return
        if args.write_config.exists() and not args.replace:
            raise ValueError(
                f"{args.write_config} already exists; use --replace to update it"
            )
        config = without_prompt_files(watch_config)
        config["models"] = catalog_output(candidates)
        config["discovery"] = []
        plan = redact_secrets(config)
        if include_approved:
            # As written in APPROVED: a masked header value would be sent as is.
            plan["models"] = approved_models + plan["models"]
        args.write_config.write_text(
            json.dumps(plan, indent=2) + "\n", encoding="utf-8"
        )
        print(f"Wrote candidate benchmark config to {args.write_config}")
        return
    if args.interactive:
        approved_keys = {
            (item.get("provider", "openai_compatible"), item["model"])
            for item in approved_config.get("models", [])
        }
        candidates = [
            model
            for model in models
            if (model.get("provider", "openai_compatible"), model["model"])
            not in approved_keys
        ]
        ui_output(
            f"Catalog refreshed: {len(models)} discovered; "
            f"{len(approved_keys)} approved; {len(candidates)} available for review."
        )
        if not candidates:
            ui_output("Every discovered model is already approved.")
            return
        selection = interactive_watch_selection(
            watch_config,
            approved_config,
            candidates,
            input_fn=ui_input,
            output_fn=ui_output,
        )
        if selection is None:
            return
        config, args.tests, smoke = selection
        config["_source_config_path"] = str(args.config.resolve())
        config["_config_dir"] = str(args.config.resolve().parent)
        if smoke or args.smoke:
            args.smoke = True
            config = apply_smoke_mode(config)
            config.setdefault("save_responses", "failures")
        final_selection = common.interactive_selection(
            config,
            input_fn=ui_input,
            output_fn=ui_output,
            color=sys.stdout.isatty() and not args.json,
            clear_fn=common.clear_screen
            if sys.stdout.isatty() and not args.json
            else None,
            selected_models=config["models"],
            selected_profile_selector=args.tests if args.tests is not None else "",
            prepare_only=args.dry_run,
            workflow=True,
        )
        if final_selection is None:
            return
        config, args.tests = final_selection
        if config.pop("_interactive_action", None) == "preview":
            args.dry_run = True
    else:
        candidate_keys = {
            (item.get("provider", "openai_compatible"), item["model"])
            for item in (diff["added"] if diff is not None else models)
        }
        candidates = [
            model
            for model in models
            if (model.get("provider", "openai_compatible"), model["model"])
            in candidate_keys
        ]
        if not candidates:
            print("No new catalog candidates to test.", file=sys.stderr)
            return
        config = build_candidate_config(watch_config, approved_config, candidates)
    if args.smoke and not args.interactive:  # the session applied it already
        config = apply_smoke_mode(config)
        config.setdefault("save_responses", "failures")
    if args.dry_run:
        plan = planning.dry_run_plan(config, args.tests)
        plan["catalog_candidates"] = catalog_output(candidates)
        if args.json:
            print(json.dumps(redact_secrets(planning.dry_run_output(plan)), indent=2))
        elif not args.interactive:  # an interactive session already printed the plan
            print(redact_secrets(reporting.format_dry_run_plan(plan)))
        if not args.interactive:
            common.raise_limit_breach(plan)
        return
    if not args.interactive:
        planning.check_budget(planning._budget_config(config, args.tests))
    with common.result_dir_lock(args.output_dir, enabled=not args.no_save):
        result = runner.redact_result(
            runner.run_benchmark(
                config,
                profile_selector=args.tests,
                selection={
                    "tests": canonical_test_selector(args.tests)
                    if args.tests
                    else None,
                    "smoke": bool(args.smoke),
                },
            )
        )
    path = None if args.no_save else runner.save_result(result, args.output_dir)
    print(
        json.dumps(result, indent=2) if args.json else reporting.console_report(result)
    )
    if path is not None:
        print(f"Saved raw result to {path}", file=sys.stderr)
    save_snapshot(snapshot_path, models)
    if args.interactive and path is not None and common.result_exit_code(result) == 0:
        candidate_keys = {
            (model.get("provider", "openai_compatible"), model["model"])
            for model in candidates
        }
        passing = [
            model
            for model in result["models"]
            if common.result_exit_code(result) == 0
            and (model.get("provider", "openai_compatible"), model["model"])
            in candidate_keys
            and not decisions.model_failed(model)
        ]
        if passing:
            ui_output("Passing candidates:")
            for index, model in enumerate(passing, 1):
                ui_output(f"  {index}. {model['provider']}:{model['model']}")
            answer = ui_input("Approve a candidate number, or Enter to skip: ").strip()
            if answer.isdigit() and 1 <= int(answer) <= len(passing):
                model = passing[int(answer) - 1]
                answer = (
                    ui_input(f"Approve {model['provider']}:{model['model']}? [y/N]: ")
                    .strip()
                    .casefold()
                )
                if answer in {"y", "yes"}:
                    with redirect_stdout(sys.stderr) if args.json else nullcontext():
                        _approve_model_main(
                            [
                                f"{model['provider']}:{model['model']}",
                                "--from",
                                str(path),
                                "--approved",
                                str(args.against),
                            ]
                        )
    if exit_code := common.result_exit_code(result):
        raise SystemExit(exit_code)


_PRICE_KEYS = (
    "input_cost_per_million",
    "output_cost_per_million",
    "cached_input_cost_per_million",
    "cache_write_input_cost_per_million",
    "pricing_tiers",
    "pricing_metadata",
)


def _configured_settings(model: dict[str, Any], source_config: Any) -> dict[str, Any]:
    """What the config that ran set for a result model, which its row may drop.

    The route stays the row's, and prices from models data are left for the
    next run to read again, as `--replay` does.
    """
    entry = comparison._matching_source_model(model, source_config)
    # It also matches by name alone, which can be another provider's model.
    if (entry.get("provider") or "openai_compatible", entry.get("model")) != (
        model.get("provider"),
        model.get("model"),
    ):
        return {}
    dropped = {
        "base_url",
        *(_PRICE_KEYS if comparison._priced_by_overlay(entry) else ()),
    }
    return {key: value for key, value in entry.items() if key not in dropped}


def _load_model_file(path: Path) -> dict[str, Any]:
    """Read an approved file or saved result whose `models` can be walked."""
    data = load_json(path)
    if not isinstance(data, dict):
        raise ValueError(f"{path} must be a JSON object")  # noqa: TRY004
    models = data.get("models", [])
    if not isinstance(models, list) or not all(isinstance(m, dict) for m in models):
        raise ValueError(f"{path}: 'models' must be a list of objects")
    return data


_APPROVED_NEEDS_MODEL = "approved configuration requires models as objects with model"


def _load_approved_routes(path: Path) -> dict[str, Any]:
    """Read an approved file whose entries become the models of a run."""
    approved = _load_model_file(path)
    for model in approved.get("models", []):
        if isinstance(model.get("provider"), (list, dict)):
            raise ValueError(f"{path}: 'provider' must be a string")  # noqa: TRY004
        if "model" not in model or isinstance(model["model"], (list, dict)):
            raise ValueError(_APPROVED_NEEDS_MODEL)
    return approved


def _approve_model_main(argv: list[str]) -> None:
    parser = common.Parser(
        prog=f"{common.display_command()} models approve",
        description="Approve a tested model locally",
    )
    parser.add_argument("model", help="provider:model")
    parser.add_argument("--from", dest="result_path", required=True, type=Path)
    parser.add_argument(
        "--approved", type=Path, default=Path("benchmark.approved.json")
    )
    parser.add_argument("--note")
    args = parser.parse_args(argv)
    provider, separator, model_id = args.model.partition(":")
    if not separator or not provider or not model_id:
        parser.error("model must use provider:model")
    result = _load_model_file(args.result_path)
    if common.result_exit_code(result) != 0:
        state = result.get("decision", {}).get("state", "failing")
        parser.error(f"refusing to approve a result with decision state {state}")
    entries = [
        item
        for item in result.get("models", [])
        if item.get("provider") == provider and item.get("model") == model_id
    ]
    if len(entries) > 1:
        names = ", ".join(str(item.get("name", model_id)) for item in entries)
        parser.error(
            f"source result has {len(entries)} entries for {provider}:{model_id} "
            f"({names}); approving one by name is not supported yet, add it to "
            "the approved config by hand"
        )
    match = entries[0] if entries else None
    if match is None:
        parser.error("source result does not contain the requested model")
    if decisions.model_failed(match):
        parser.error("refusing to approve a model with API or validation failures")
    approved = (
        _load_model_file(args.approved) if args.approved.exists() else {"models": []}
    )
    models = approved.setdefault("models", [])
    if any(
        item.get("provider") == provider and item.get("model") == model_id
        for item in models
    ):
        parser.error("model is already approved")
    model_keys = (
        "provider",
        "model",
        "name",
        "adapter",
        "base_url",
        "api_key_env",
        "api_version",
        "deployment",
        "deployment_type",
        "max_tokens_parameter",
        "capabilities",
        "supports_temperature",
        *_PRICE_KEYS,
    )
    recorded = {**_configured_settings(match, result.get("source_config")), **match}
    approved_model = {key: recorded[key] for key in model_keys if key in recorded}
    if "base_url" in approved_model:
        try:
            approved_model["base_url"] = comparison.restored_base_url(
                match,
                comparison.load_source_config(result.get("source_config_path")),
                "approving",
            )
        except ValueError as exc:
            parser.error(str(exc))
    models.append(approved_model)
    approvals = approved.setdefault("approvals", [])
    approvals.append(
        {
            "provider": provider,
            "model": model_id,
            "approved_at": datetime.now(timezone.utc).isoformat(),
            "source_result": str(args.result_path),
            **({"note": args.note} if args.note else {}),
        }
    )
    args.approved.parent.mkdir(parents=True, exist_ok=True)
    args.approved.write_text(json.dumps(approved, indent=2) + "\n", encoding="utf-8")
    print(f"Approved {provider}:{model_id} in {args.approved}")


def _catalog_main(argv: list[str]) -> None:
    if not argv or argv[0] in {"-h", "--help"}:
        print(
            f"usage: {common.display_command()} catalog {{init,refresh,prepare,probe,test}} ...\n\n"
            "init [DIRECTORY] [--providers PROVIDERS] [--replace]\n"
            "refresh WATCH_CONFIG [watch options]\n"
            "prepare WATCH_CONFIG --against APPROVED --output CONFIG [--replace]\n"
            "probe WATCH_CONFIG [--models LIST] [--ledger PATH]\n"
            "test WATCH_CONFIG --approved APPROVED --output CONFIG [--replace]"
        )
        return
    action, *rest = argv
    if action == "init":
        parser = common.Parser(prog=f"{common.display_command()} catalog init")
        parser.add_argument(
            "directory", nargs="?", type=Path, default=Path("benchmarks")
        )
        parser.add_argument(
            "--providers",
            help="comma-separated providers to watch; skips the setup question",
        )
        parser.add_argument(
            "--replace",
            action="store_true",
            help="rewrite watch settings but keep approved models, keys, and results",
        )
        args = parser.parse_args(rest)
        sources = {
            "openai": {"provider": "openai", "include": "^gpt-", "limit": 50},
            "anthropic": {"provider": "anthropic", "limit": 30},
            "gemini": {"provider": "gemini", "include": "^gemini-", "limit": 30},
            "xai": {"provider": "xai", "include": "^grok-", "limit": 30},
            "openrouter": {
                "provider": "openrouter",
                "output_modalities": "text",
                "limit": 50,
            },
            "deepseek": {"provider": "deepseek", "include": "^deepseek-", "limit": 30},
            "qwen": {"provider": "qwen", "include": "qwen", "limit": 30},
            "typesafe": {"provider": "typesafe", "include": "^jev-", "limit": 10},
            "moonshot": {"provider": "moonshot", "include": "^kimi-k3", "limit": 20},
            "minimax": {
                "provider": "minimax",
                "include": "^MiniMax-M[34]",
                "limit": 20,
            },
            "mistral": {
                "provider": "mistral",
                "include": "^mistral-large-4",
                "limit": 20,
            },
            "meta": {"provider": "meta", "include": "^muse-", "limit": 20},
            "cohere": {
                "provider": "cohere",
                "include": "^command-a-plus-",
                "limit": 20,
            },
        }
        watch_path = args.directory / "watch.json"
        approved_path = args.directory / "approved.json"
        existing_workspace = watch_path.exists() or approved_path.exists()
        if existing_workspace and not args.replace:
            if args.providers is not None:
                raise ValueError(
                    f"{args.directory} already contains a catalog workspace; "
                    "use --replace to rewrite its watch settings"
                )
            answer = (
                common.interactive_input(
                    "A catalog workspace already exists. Rewrite watch settings and keep "
                    "approved models, keys, and results? [y/N]: "
                )
                .strip()
                .casefold()
            )
            if answer not in {"y", "yes"}:
                print(f"Kept existing catalog workspace in {args.directory}")
                return

        provider_answer = args.providers
        if provider_answer is None:
            print("=== Catalog setup ===")
            print("Choose provider catalogues now; this does not make paid requests.")
            provider_answer = common.interactive_input(
                f"Providers to include ({', '.join(sources)}, or all) [all]: "
            ).strip()
        if not provider_answer or provider_answer.casefold() == "all":
            names = list(sources)
        else:
            names = [
                name.strip() for name in provider_answer.split(",") if name.strip()
            ]
        unknown = sorted(set(names) - set(sources))
        if unknown:
            parser.error(f"unknown providers: {', '.join(unknown)}")
        _ignore_catalog_workspace(args.directory)
        args.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        watch = {
            "name": "model-catalog-watch",
            "prompt": "Reply with ok.",
            "repetitions": 1,
            "warmups": 0,
            "concurrency": 1,
            "max_requests": 100,
            "max_estimated_cost_usd": 0.05,
            "request": dict(common.SMOKE_REQUEST),
            "discovery": [sources[name] for name in names],
        }
        write_private_text(
            watch_path, json.dumps(watch, indent=2) + "\n", label="watch.json"
        )
        if not approved_path.exists():
            write_private_text(
                approved_path,
                '{"models": [], "approvals": []}\n',
                label="approved.json",
            )
        env_path = args.directory / ".env.production"
        if not env_path.exists():
            _create_catalog_env_file(env_path)
        (args.directory / "results").mkdir(mode=0o700, exist_ok=True)
        print(
            f"{'Updated' if existing_workspace else 'Created'} catalog workspace in {args.directory}"
        )
        print(f"Next: {common.display_command()} catalog refresh {watch_path}")
        return
    if action == "refresh":
        _watch_new_main(rest, prog=f"{common.display_command()} catalog refresh")
        return
    if action == "probe":
        parser = common.Parser(prog=f"{common.display_command()} catalog probe")
        parser.add_argument("config", type=Path)
        parser.add_argument("--models", help="numbers, provider/family, or all")
        parser.add_argument("--ledger", type=Path)
        parser.add_argument(
            "--no-env-file",
            action="store_true",
            help="do not load .env.production next to the config",
        )
        parser.add_argument(
            "--env-file",
            type=Path,
            help="load environment variables from this file instead of .env.production",
        )
        args = parser.parse_args(rest)
        if args.no_env_file and args.env_file:
            parser.error("--no-env-file cannot be combined with --env-file")
        common.load_config_env_file(args.config, args)
        config = apply_provider_presets(apply_model_aliases(load_config(args.config)))
        models = capability_ledger.apply_probe_evidence(
            model_catalog.resolve_models(config),
            load_ledger(args.config.parent / ".llm-preflight" / "capabilities.json"),
        )
        ready = [model for model in models if model.get("catalog_type") == "text-ready"]
        candidates = [
            model for model in models if model.get("catalog_type") == "text-candidate"
        ]
        other = len(models) - len(ready) - len(candidates)
        print("=== Catalogue capability review ===")
        print(f"Ready to benchmark: {len(ready)}")
        print(f"Needs one probe: {len(candidates)}")
        print(f"Not a generic text benchmark: {other}")
        if not candidates:
            return
        ledger = (
            args.ledger or args.config.parent / ".llm-preflight" / "capabilities.json"
        )
        if ledger.is_symlink():
            raise ValueError("capability ledger path must not be a symbolic link")
        for index, model in enumerate(candidates, 1):
            print(f"  {index}. {model['provider']}:{model['model']}")
        answer = args.models
        if answer is None:
            answer = common.interactive_input(
                "Select text models to probe (numbers/provider/family/all), or Enter to cancel: "
            )
        selected = _select_numbered_models(candidates, answer, default_all=False)
        if not selected:
            print("Cancelled.")
            return
        print(f"This makes {len(selected)} minimal paid compatibility request(s).")
        if common.interactive_input("Run probes? [y/N]: ").strip().casefold() not in {
            "y",
            "yes",
        }:
            print("Cancelled.")
            return
        with benchmark_run_lock(ledger.parent):
            for model in selected:
                probe = catalog_probe.probe_model(model, ledger)
                print(f"{model['provider']}:{model['model']} → {probe['outcome']}")
        return
    if action == "test":
        parser = common.Parser(prog=f"{common.display_command()} catalog test")
        parser.add_argument("config", type=Path)
        parser.add_argument("--approved", type=Path, required=True)
        parser.add_argument("--output", type=Path, required=True)
        parser.add_argument("--replace", action="store_true")
        args = parser.parse_args(rest)
        if args.output.exists() and not args.replace:
            raise ValueError(
                f"{args.output} already exists; use --replace to update it"
            )
        watch_config = apply_provider_presets(
            apply_model_aliases(load_config(args.config))
        )
        approved_config = _load_approved_routes(args.approved)
        if not approved_config.get("models"):
            raise ValueError(f"{args.approved} has no approved models yet")
        config = without_prompt_files(
            build_candidate_config(watch_config, approved_config, [])
        )
        args.output.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
        print(f"Wrote approved-model benchmark config to {args.output}")
        return
    parser = common.Parser(prog=f"{common.display_command()} catalog {action}")
    parser.add_argument("config", type=Path)
    parser.add_argument("--against", type=Path, required=True)
    if action == "prepare":
        parser.add_argument("--output", type=Path, required=True)
        parser.add_argument(
            "--replace", action="store_true", help="replace an existing candidate plan"
        )
        args = parser.parse_args(rest)
        forwarded = [
            str(args.config),
            "--against",
            str(args.against),
            "--write-config",
            str(args.output),
            "--all-unapproved",
            "--select-candidates",
        ]
        if args.replace:
            forwarded.append("--replace")
        _watch_new_main(forwarded, include_approved=True)
        return
    parser.error("choose refresh or prepare")


_MODELS_USAGE = (
    "approve PROVIDER:MODEL --from RESULT [--approved PATH] [--note TEXT]\n"
    "remove PROVIDER:MODEL [--approved PATH] [--note TEXT]"
)


def _models_main(argv: list[str]) -> None:
    if argv and argv[0] in {"-h", "--help"}:
        print(
            f"usage: {common.display_command()} models {{approve,remove}} ...\n\n{_MODELS_USAGE}"
        )
        return
    if argv and argv[0] == "approve":
        _approve_model_main(argv[1:])
        return
    if argv and argv[0] == "remove":
        _remove_model_main(argv[1:])
        return
    common.Parser(prog=f"{common.display_command()} models").error(
        "models command requires: approve PROVIDER:MODEL --from RESULT, or remove PROVIDER:MODEL"
    )


def _remove_model_main(argv: list[str]) -> None:
    parser = common.Parser(
        prog=f"{common.display_command()} models remove",
        description="Remove a permanent approved model",
    )
    parser.add_argument("model", help="provider:model")
    parser.add_argument(
        "--approved", type=Path, default=Path("benchmark.approved.json")
    )
    parser.add_argument("--note")
    args = parser.parse_args(argv)
    provider, separator, model_id = args.model.partition(":")
    if not separator or not provider or not model_id:
        parser.error("model must use provider:model")
    approved = _load_model_file(args.approved)
    models = approved.get("models", [])
    matching = [
        model
        for model in models
        if model.get("provider") == provider and model.get("model") == model_id
    ]
    if not matching:
        parser.error("model is not approved")
    answer = (
        common.interactive_input(
            f"Remove {provider}:{model_id} from {args.approved}? [y/N]: "
        )
        .strip()
        .casefold()
    )
    if answer not in {"y", "yes"}:
        print("Cancelled.")
        return
    approved["models"] = [model for model in models if model not in matching]
    approved.setdefault("removals", []).append(
        {
            "provider": provider,
            "model": model_id,
            "removed_at": datetime.now(timezone.utc).isoformat(),
            **({"note": args.note} if args.note else {}),
        }
    )
    args.approved.write_text(json.dumps(approved, indent=2) + "\n", encoding="utf-8")
    print(f"Removed {provider}:{model_id} from {args.approved}")


def interactive_promote_models(
    result: dict[str, Any],
    result_path: Path,
    approved_path: Path,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> None:
    if common.result_exit_code(result) != 0:
        return
    approved = (
        _load_approved_routes(approved_path)
        if approved_path.exists()
        else {"models": []}
    )
    approved_keys = {
        (item.get("provider", "openai_compatible"), item["model"])
        for item in approved.get("models", [])
    }
    all_models = result.get("models", [])
    candidates = [
        model
        for model in all_models
        if not decisions.model_failed(model)
        and (model.get("provider", "openai_compatible"), model["model"])
        not in approved_keys
    ]
    shared = [model for model in candidates if model_name_suffix(model, all_models)]
    passing = [model for model in candidates if model not in shared]
    if shared:
        labels = ", ".join(model_label(model, all_models) for model in shared)
        output_fn(
            f"Not offered (entries share a provider and model): {labels}; "
            f"add one to {approved_path} by hand"
        )
    if not passing:
        return
    output_fn("Passing models available to add to permanent approved tests:")
    for index, model in enumerate(passing, 1):
        output_fn(f"  {index}. {model['provider']}:{model['model']}")
    selected = _select_numbered_models(
        passing,
        input_fn("Add model numbers, or Enter to skip: "),
        default_all=False,
    )
    if not selected:
        return
    names = ", ".join(f"{model['provider']}:{model['model']}" for model in selected)
    if input_fn(f"Add {names} to {approved_path}? [y/N]: ").strip().casefold() not in {
        "y",
        "yes",
    }:
        output_fn("Cancelled.")
        return
    for model in selected:
        _approve_model_main(
            [
                f"{model['provider']}:{model['model']}",
                "--from",
                str(result_path),
                "--approved",
                str(approved_path),
            ]
        )


def _watch_new_alias(argv: list[str]) -> None:
    _watch_new_main(argv, prog=f"{common.display_command()} watch-new")
