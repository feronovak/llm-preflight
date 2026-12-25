# Product map

**Last reviewed:** 2026-12-22

What this tool does today. Present tense only — what is open belongs in the
maintainer's private planning, what shipped belongs in [`CHANGELOG.md`](../CHANGELOG.md).

Every row was read against the source at the version above, not inferred from
module names.

| Feature | State | Verified against |
|---|---|---|
| Cross-provider preflight run against a set of models before a switch | live | `config.py`, `runner.py`, `client.py` |
| Strict settings — one loader for the run, `gate`, `migrate`, `canary`, `catalog` and MCP; an unknown or wrong-typed setting is refused by name before any request | live | `config.py`, `tests/test_settings.py` |
| CLI, as `llm-preflight` and `python -m llm_preflight` | live | `cli.py`, `commands/`, `__main__.py`, `tests/test_module_rules.py` (which modules may import which, and no private names between them); see `--help` for installed flags |
| Local stdio MCP server, `llm-preflight-mcp` — standard/2026 handshakes, a zero-config `audit_source` tool, offline `verify` and `gate` tools for proof-of-preflight records (a gate pass is not approval), no-spend tool hints and workflow resource, honest structured-output schemas, symlink-safe workspace credentials, and a safe live-run gate; registry manifest and repository plugin skill | live | `mcp.py`, `mcp_schema.py`, `reporting.py`, `server.json`, `plugins/llm-preflight/`, `docs/automation/mcp.md` |
| Claude Code plugin — a `Stop` hook runs `--change-plan` and, when declared, `--contract-check` on the turn's changes; it warns, blocks once on a failing contract check, and never sends a provider request | live | `plugins/llm-preflight/hooks/`, `.claude-plugin/marketplace.json`, `docs/automation/claude-code-plugin.md` |
| `--doctor` — validate config, keys, model resolution, redacted credential provenance, and pricing coverage without a run | live | `cli.py`, `commands/run.py`, `doctor.py` |
| Project configuration reuse — a config-relative env-file reference or explicit override loads existing credentials without copying values; MCP keeps the same workspace boundary | live | `env.py`, `commands/common.py`, `commands/run.py`, `mcp.py` |
| `--audit-source` — audit literal model IDs in a repository with pricing and retirement snapshot verdicts, no provider requests | live | `source_audit.py`, `model_positions.py`, `git.py`, `retirements.py`, `reporting.py`, `cli.py`, `commands/audit.py` |
| Bundled model retirement snapshot of official Anthropic, OpenAI, selected Gemini, Meta (Contributor-mode removals), MiniMax (retired models), Mistral (deprecated and retired), Foundry (`MAI-Thinking-1`) and Amazon Bedrock (Region-dated EOL rows) sources, including Gemini aliases with no shutdown date that route to a newer model (recorded active), with a three-state verdict in the scan, doctor and dry-run | live | `retirements.py`, `doctor.py`, `plan.py`, `reporting.py`, `commands/run.py`, `commands/audit.py`, `docs/guides/retirements.md` |
| Model rows as package data, a user overlay (`.llm-preflight/models.json`, `--models-data`), data source and age in output, and replacement chains | 2.33.0 | `data/models.json`, `model_data.py`, `retirements.py`, `pricing.py`, `docs/reference/configuration.md` |
| Call-site check in `--audit-source` and MCP `audit_source`: which Anthropic Messages calls in Python still break after a model swap, by rules and per-model behaviour held as data; `--to MODEL` (MCP `to`) judges them against a model you choose; `--fail-on-call-sites` is opt-in; `migrate`, `migrate_plan` and the `retirement-pr` body list the calls to change with the ID | 2.34.0 | `call_sites.py`, `migrate.py`, `retirement_pr.py`, `model_positions.py`, `data/models.json`, `docs/guides/retirements.md` |
| `--change-plan [REF]` — inspect tracked, staged, and untracked Git changes for static LLM contract signals and recommend no-spend checks | live | `change_plan.py`, `git.py`, `source_audit.py`, `commands/run.py` |
| `--contract-check` — local accepted/rejected validator fixtures, local image-fixture safety checks, and canonical tool-definition linting, without provider requests | live | `contracts.py`, `images.py`, `config.py`, `commands/run.py` |
| `--baseline` / `--ci` — compare against a previous result, fail when thresholds regress | live | `compare.py`, `cli.py`, `commands/run.py` |
| `--changed-since` — run only models absent from a catalog snapshot | live | `catalog_watch.py`, `commands/run.py` |
| `--interactive` with `--approve-to` — review a saved run, promote models only when the whole result decision passes | live | `commands/run.py`, `commands/catalog.py`, `commands/common.py` |
| Model catalog — `catalog init`, `refresh` (provider metadata only, no generation request), `prepare`, `probe` (a confirmed paid request) and `test`; their model lists and `--interactive` read a selection the same way | live | `commands/catalog.py`, `catalog.py`, `catalog_watch.py`, `interactive.py` |
| Capability ledger — what each model was observed to support | live | `capability_ledger.py` |
| Catalog-to-smoke eligibility — classify each discovered model as eligible or requiring catalogue, probe, adapter, pricing, or bounds evidence, or as an incompatible type; `catalog prepare` writes the approved models, then adds only eligible candidates | live | `eligibility.py`, `catalog.py`, `catalog_watch.py`, `cli.py`, `commands/catalog.py` |
| GitHub Marketplace Action — doctor, pricing, and dry-run checks without provider generation by default; adds a privacy-filtered job summary; an explicitly set input is required for a paid smoke; opt-in `attest` and `sign` inputs upload and sign a preflight record of that smoke | live | `action.yml`, `.github/workflows/action-smoke.yml` |
| Safe provider-breakage and pricing-drift issue intake | live | `.github/ISSUE_TEMPLATE/` |
| Product comparison guide — local contract preflight versus evaluation, observability, and provider administration | live | `docs/product/when-to-use.md` |
| Stopped and unsaved paid runs — one entry checks the budget, locks, runs and saves; Ctrl-C or SIGTERM keeps finished results, never as a pass, and a partial file covers a killed run | live | `runner.py`, `private_files.py`, `client.py`, `decision.py`, `commands/common.py`, `commands/run.py`, `commands/canary.py`, `commands/migrate.py`, `catalog_probe.py` |
| Pricing and cost reporting plus reviewed-snapshot and current-price coverage gates | live | `pricing.py`, `plan.py`, `runner.py`, `commands/run.py` |
| Native Kimi, MiniMax, Mistral and Cohere text routes, metadata discovery, reviewed price/setting guards and bounded fixture examples; Mistral Large 4, 5 Flash and 5 Nano are live-measured | live | `providers.py`, `client.py`, `catalog.py`, `docs/guides/native-providers.md` |
| Native Meta Model API route (`meta`, Muse text models) on its default public URL, with bundled prices and request checks; tested with mocked fixtures only, not live-smoked | live | `providers.py`, `client.py`, `pricing.py`, `docs/guides/native-providers.md` |
| Official pricing snapshots for named public model IDs, listed for the installed package version | live | `pricing.py`, `docs/guides/current-snapshots.md` |
| Gemini 4 Argon and Carbon synchronous GenerateContent requests, thinking/cache accounting, explicit output bounds; deterministic protocol evidence | live | `client.py`, `pricing.py`, `tests/test_clients.py`, `examples/gemini-4-carbon.json` |
| Named profiles, presets, and strict JSON/consumer contracts for repeatable runs | live | `profiles.py`, `presets.py`, `config.py`, `runner.py` |
| Image-to-text contract inputs — verified local paths or caller data URLs become OpenAI-compatible multipart content or Gemini inline data; image generation remains catalog-only | live | `images.py`, `client.py`, `config.py`, `runner.py` |
| JSON-preset comparability warnings for Anthropic results | live | `presets.py`, `commands/run.py`, `runner.py` |
| Secret redaction in output | live | `redaction.py`, `security.py` |
| `--json` output contract, consumed by CI and the MCP server | live | `commands/run.py`, `commands/audit.py`, `docs/reference/results.md` |
| Schema-versioned agent decision contract — pass, fail, or inconclusive with remediation and blocking warnings | live | `decision.py`, `runner.py`, `mcp.py` |
| Secret-safe result provenance — configuration, contract, route, pricing, and combined evidence fingerprints with prompt hashes and spend limits | live | `contracts.py`, `runner.py` |
| `migrate` — report provider-named replacements for retired models, write a candidate config, and run one bounded smoke with `--run` after a recorded approval receipt | live | `migrate.py`, `commands/migrate.py`, `approval.py` |
| `draft-contract` — draft an output contract from a project's Pydantic, dataclass and TypedDict models or a JSON Schema file, with recorded responses as pass fixtures, with the source line of every rule and no import or run of the code; read-only MCP tool `draft_contract` | live | `contract_draft.py`, `commands/draft_contract.py`, `mcp.py` |
| `retirement-pr` — replace retiring literal model IDs in a repository with the provider-named replacement and write a pull request body with a `pass`, `fail` or `inconclusive` verdict; the GitHub Action `mode: retirement-pr` opens or updates one draft pull request on a schedule | live | `retirement_pr.py`, `commands/retirement_pr.py`, `action.yml`, `docs/guides/retirement-fix-pr.md` |
| `canary run`, `accept` and `compare` — check a frozen contract for silent provider changes from the shape of the answers, never their text | live | `canary.py`, `commands/canary.py`, `docs/guides/canary.md` |
| `canary approve` — a standing approval with a monthly USD ceiling and request cap for repeated runs, with a ledger; recorded approval, not a paid-run authority by itself | live | `approval.py`, `canary.py`, `commands/canary.py`, `docs/reference/results.md` |
| Native Microsoft Foundry route for the v1 OpenAI-compatible endpoint, with an optional `deployment` | live | `providers.py`, `client.py`, `docs/reference/cli.md` |
| Native Amazon Bedrock `bedrock-runtime` Chat Completions route with a Bedrock API key and a Region `base_url`; tested with mocked fixtures only, not live-smoked | live | `providers.py`, `client.py`, `docs/guides/native-providers.md` |
| `llm-preflight mcp --workspace PATH` — start the MCP server from the main command, the same as `llm-preflight-mcp` | live | `cli.py`, `mcp.py`, `docs/automation/mcp.md` |
| Expiring local approval receipts — bind a review note to one dry-run plan and its bounds, without granting paid-run authority | live | `approval.py`, `plan.py`, `commands/run.py` |
| Terminal report — label local mock evidence, exclude mock rankings, suppress incomplete-evidence value recommendations, and label estimated costs | live | `reporting.py`, `runner.py`, `docs/reference/decision.md` |
| `report` — render saved schema-version-1 evidence as offline HTML or a privacy-filtered Markdown summary | live | `reporting.py`, `commands/report.py`, `action.yml` |
| `report --format svg` — a deterministic, self-contained preflight card of a result and, optionally, its record: one verdict band, probe counts, latency, cost when complete, retirement status, and what it does not certify | live | `reporting.py`, `commands/report.py` |
| Proof of preflight — `attest` writes an in-toto test-result record of a saved result, `verify` reports its integrity and freshness separately, and `gate` decides offline whether a fresh, passing CI record matches the current contract, routes and prompts; a config nested too deeply to read is undecided | live | `attestation.py`, `github_actions.py`, `git.py`, `reporting.py`, `commands/attest.py`, `commands/verify.py`, `commands/gate.py`, `docs/guides/proof-of-preflight.md` |
| Opt-in, versioned agent-instruction block with drift detection | live | `commands/init.py`, `docs/automation/coding-agents.md` |

Nothing listed here is gated, partial or deprecated. Work proposed but not
built lives in the maintainer's private planning, which is not published — see
[`AGENTS.md`](../AGENTS.md).
