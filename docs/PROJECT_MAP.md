# Code map

**Last reviewed:** 2026-12-31

Where code lives, and what each area is responsible for.

| Path | Responsibility |
|---|---|
| `llm_preflight/` | the package: change planning, contract checks, providers, reporting, machine decisions, and the two console entry points |
| `llm_preflight/commands/` | the subcommands and the main command, with shared helpers in `common.py` |
| `llm_preflight/plan.py` | the no-spend run plan, cost estimates and budget limits |
| `llm_preflight/client.py` | select an adapter and check its route |
| `llm_preflight/request_options.py` | validate provider options and flag settings that affect billing |
| `llm_preflight/adapter_base.py`, `llm_preflight/adapter_*.py` | shared stream and usage handling, with request building and reply parsing in each protocol adapter |
| `llm_preflight/pricing.py`, `llm_preflight/price_sources.py` | resolve prices, record provenance and check coverage against snapshot and owner rates |
| `llm_preflight/catalog.py`, `llm_preflight/openrouter_catalog.py` | discover models and normalize OpenRouter capabilities, fees and pricing tiers |
| `llm_preflight/providers.py`, `llm_preflight/route_urls.py` | apply provider routing policy and validate HTTP URLs offline |
| `llm_preflight/catalog_refresh.py`, `llm_preflight/costing.py` | apply catalog quotes and compute per-request costs, respectively |
| `llm_preflight/transport.py` | shared HTTP sending, retry policy and error masking |
| `llm_preflight/workload.py` | group test cases by load level, count requests and check that every selected test gets a measurement |
| `llm_preflight/runner.py` | execute the planned workload, collect samples and save results |
| `llm_preflight/compare.py` | compare a result with a baseline and rebuild the config a replay runs |
| `llm_preflight/reporting.py` | format run, audit, dry-run, `verify` and `gate` output |
| `llm_preflight/result_validation.py`, `llm_preflight/saved_reports.py` | validate saved results before rendering job summaries or HTML |
| `llm_preflight/doctor.py` | check a configuration without a generation request |
| `llm_preflight/data/models.json`, `llm_preflight/model_data.py` | the bundled price and retirement rows, and the loader, validator and user overlay that read them |
| `llm_preflight/images.py` | validate and materialize bounded local or caller-supplied image inputs without retaining bytes in results |
| `llm_preflight/env.py` | resolve and load one explicitly selected project env file without executing shell code or overwriting shell values |
| `llm_preflight/approval.py` | expiring local approval receipts; they never authorize provider work by themselves |
| `llm_preflight/private_files.py` | atomic owner-only (0600) file writes that refuse a symbolic link |
| `llm_preflight/record_format.py`, `llm_preflight/gate_explanations.py` | define record identifiers and explain gate decisions with next steps |
| `llm_preflight/attestation.py` | proof-of-preflight: attest a saved result, verify a record, gate a tree |
| `llm_preflight/contract_draft.py` | draft an output contract from a project's Python models or a JSON Schema file, reading the code with `ast` only |
| `llm_preflight/draft_annotations.py`, `llm_preflight/draft_schema.py`, `llm_preflight/draft_rules.py` | map Python annotations and JSON Schema constraints to rules with source locations |
| `llm_preflight/draft_fixtures.py`, `llm_preflight/draft_presentation.py` | generate sample replies and format draft reports, respectively |
| `llm_preflight/draft_classes.py` | index the classes a project declares and work out which one a name means, for `draft-contract` |
| `llm_preflight/migrate.py` | provider-named replacements for retired models, a candidate config and one bounded smoke |
| `llm_preflight/retirement_edits.py` | stage retirement edits and restore earlier files if a replacement fails |
| `llm_preflight/retirement_pr.py` | replace retiring literal model IDs in a repository and write the pull request body with a verdict |
| `llm_preflight/scan/` | the source scan: which files are read (`files`), the audit (`audit`), where a model is named (`positions`, `formats`, `yaml`, `python`), the SDK calls (`calls`) and the constants other files change (`changes`) |
| `llm_preflight/call_sites.py`, `llm_preflight/argument_rules.py` | which SDK calls still break after a model swap, judged by rules held as data |
| `llm_preflight/github_actions.py` | the GitHub Actions run identity a result and its record carry |
| `tests/` | the suite; every behaviour change starts here per the development contract in [`AGENTS.md`](../AGENTS.md) |
| `docs/` | published documentation — guides, reference, operations, automation |
| `scripts/` | maintainer tooling: release checks, source watch, image rendering and the project standard |
| `examples/` | runnable configuration samples referenced by the guides |
| `requirements/` | pinned dependency sets for development and CI |
| `.github/` | CI workflows and safe issue forms for provider breakage and pricing drift |
| `action.yml` | GitHub Marketplace composite action; no-spend preflight checks by default |
| `server.json` | MCP Registry metadata for the PyPI-distributed local stdio server |
| `plugins/llm-preflight/` | repository-contained Codex and Claude Code plugin: safe-preflight skill, and the Claude Code `Stop` hook |
| `.claude-plugin/marketplace.json` | Claude Code marketplace entry for that plugin |

Entry points, declared in `pyproject.toml`:

| Command | Module |
|---|---|
| `llm-preflight` | `llm_preflight.__main__:main` |
| `llm-preflight-mcp` | `llm_preflight.mcp:main` |
