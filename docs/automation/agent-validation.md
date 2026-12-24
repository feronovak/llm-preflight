# AI implementation testing

Use LLM Preflight as a coding agent's validation step whenever a change may
alter an application's LLM behavior. The goal is not to let an agent approve
its own deployment; it is to give the agent and reviewer reproducible evidence
before an LLM-related change is declared complete.

## When an agent should run it

Run the no-spend checks after changes to:

- a model ID, provider, endpoint, or request option;
- a prompt, system prompt, schema, validator, or response parser;
- a tool definition or structured output expected by the application; or
- an LLM benchmark configuration or its environment overlay.

Run the paid smoke check only after the repository's owner has authorized the
reviewed request count and cost.

## Default workflow

Start from a reviewed benchmark configuration that represents the deployed
prompt and consumer contract.

```bash
# No generation request: find literal model IDs that need review.
llm-preflight --audit-source . --json

# No generation request: validate config, credentials, selected models, tests,
# retry-expanded request count, and estimated cost.
llm-preflight benchmark.json --doctor --json
llm-preflight benchmark.json --pricing-check
llm-preflight benchmark.json --tests agent-smoke --smoke --dry-run --json

# Paid request: run only after explicit authorization of the plan above.
llm-preflight benchmark.json --tests agent-smoke --smoke --json --no-save
```

Report the dry-run `retirements` decision with the plan: `fail` means a
selected model is retired, `inconclusive` means one is retiring or its
snapshot row is stale. An alias without a safe mapping to one snapshot row is
`alias_unmapped`, also `inconclusive`. Report the last day the selected rows
are valid: `retirement.snapshot.valid_until` in the `--doctor` JSON and
`retirements.snapshot.valid_until` in the `--dry-run` JSON (absent when no
selected model has a non-retired row); a dry run that breaks a limit exits 2;
report `budget_limits.violations`. Report `pricing_warnings` too, including `owner_price_ignored`: an owner price the bundled snapshot replaced, so the cost figure is not the owner's. Neither is approval, and the agent must not
choose a replacement the provider did not name.

A models data file (`.llm-preflight/models.json` or `--models-data FILE`)
replaces bundled rows, and anyone who can write to the project can change it.
This applies to the audit and to the dry run. When `models_data` in the JSON is
not null, report it, and report every model whose `bundled_status` is `retired`
or `retiring`, even when the decision is `pass`, and every model with
`data_source: "overlay"` and no `bundled_status`.

Each `--audit-source` reference carries a `retirement` object (status, date, provider-stated replacement, next step) and the payload a `decision` and `next_commands`. In a Git work tree the audit reads tracked and unignored files only; `file_selection` reports the mode, `file_selection_reason` why Git was not used, and the JSON is never capped. An audit that read no file, or in which a selected file could not be read or a folder could not be listed, is never a pass: it is `inconclusive`, or `fail` when a retired model was found. See [source audit JSON](../reference/results.md#source-audit-json). An agent may run the printed `--dry-run` commands; it must not treat `unknown` as approval or choose a replacement the provider did not name.

From 2.34.0 the audit also returns `call_sites` and `call_summary`, the [calls that still break after a swap](../guides/retirements.md#calls-that-still-break-after-a-swap). They are advisory, and no breaking call is not proof that nothing has to change.

Use `--migration-check` for a small current-versus-candidate compatibility
check, then run the task-specific contract tests that represent the affected
feature. `--smoke` is a low-cost compatibility signal, not a stable performance
ranking.

## Agent decision rules

An agent may:

- run `--audit-source` automatically to report literal model references;
- run `--doctor`, `--pricing-check`, and `--dry-run` automatically;
- report missing credentials, unknown pricing, invalid configuration, the
  dry-run `retirements` decision, and failed validation with the command
  output; and
- prepare a proposed benchmark or CI change for review.

An agent must not:

- infer an unknown model provider or model ID;
- weaken a validator, schema, or expected result merely to make a run pass;
- start paid generation, increase a budget, or approve a model without an
  explicit instruction; or
- treat API success as application correctness when validation failed.

## CI handoff

Store a reviewed baseline and fail CI on configured regressions, or when the
current result's own decision is `fail`. The first
command below makes **paid requests** for live models; use it only in a trusted
job after authorizing the same reviewed request/cost bounds:

```bash
llm-preflight benchmark.json --tests agent-smoke --smoke --json --no-save > current.json
llm-preflight --diff baseline.json current.json --json --ci > comparison.json
```

The agent should attach the JSON evidence and a short explanation of any
failure. A successful comparison is a validation signal; model promotion and
production deployment remain separate approval steps.

## Prompt an agent can follow

> If you change any LLM model ID, provider call, prompt, tool definition,
> structured-output schema, validator, or parser, run LLM Preflight's no-spend
> checks. Preserve the deployed contract. Do not make paid requests, change a
> budget, weaken validation, or approve a model unless explicitly instructed.
> Report the dry-run plan and any validation evidence with your change.

For the full command and result contract, see the
[LLM and coding-agent guide](coding-agents.md).
