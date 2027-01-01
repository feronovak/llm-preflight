# LLM and coding-agent guide

**Last reviewed:** 2026-12-22

Use this tool to collect evidence for a model change. It validates explicit
output contracts, measures requests from the current host, and estimates cost.
It does not judge semantic quality or authorize a production rollout.

## When an agent should run it

Run the no-spend checks after changes to:

- a model ID, provider, endpoint, or request option;
- a prompt, system prompt, schema, validator, or response parser;
- a tool definition or structured output expected by the application; or
- an LLM benchmark configuration or its environment overlay.

Run the paid smoke check only after the repository's owner has authorized the
reviewed request count and cost.

## Operating rules

1. Read the benchmark configuration before changing it. Preserve the deployed
   prompt, request settings, and validators unless the user explicitly asks to
   change the contract.
2. Run `--doctor`, `--pricing-check`, and `--dry-run` before a live benchmark.
   When the config declares validation fixtures or tools, run
   `--contract-check` too; it is local and sends no provider request.
   They make no generation requests. For a candidate cohort, report every
   `configuration_warnings` entry before proposing paid work.
   Report the dry-run `retirements` decision too: `fail` means a selected
   model is retired, `inconclusive` means one is retiring or its snapshot row
   is stale. An alias without a safe mapping to one snapshot row is
   `alias_unmapped`, also `inconclusive`. Report the last day the selected rows are valid:
   `retirement.snapshot.valid_until` in the `--doctor` JSON and
   `retirements.snapshot.valid_until` in the `--dry-run` JSON (absent when no
   selected model has a non-retired row); a dry run that breaks a limit exits
   2; report `budget_limits.violations`. Report `pricing_warnings` too, including `owner_price_ignored`: an owner price the bundled snapshot replaced, so the cost figure is not the owner's.
   A models data file (`.llm-preflight/models.json` or `--models-data FILE`)
   replaces bundled rows, and anyone who can write to the project can change it.
   When `models_data` in the JSON is not null, report it, and report every model
   whose `bundled_status` is `retired` or `retiring`, even when the decision is
   `pass`, and every model with `data_source: "overlay"` and no
   `bundled_status`. `--audit-source --json` lists every reference; the MCP
   `audit_source` tool needs `all: true` for that. Report also every call with
   `bundled`: the bundled data alone says it still breaks and the file cleared that.
   From 2.34.0 the source audit also returns `call_sites` and `call_summary`:
   report the [calls that still break after a swap](../guides/retirements.md#calls-that-still-break-after-a-swap)
   and those that need review. No breaking call is not proof that nothing has to
   change.
3. Treat a validator failure as evidence, not a reason to weaken the validator.
   Inspect a saved response or add an explicitly approved contract change.
4. Do not infer a provider for an unknown model ID. Use explicit
   `provider:model` syntax, especially with `--quick`.
5. Do not approve a model, raise a spend limit, or start a paid run without an
   explicit instruction. Unknown pricing is not zero cost.

In Claude Code, the [plugin](claude-code-plugin.md) runs the no-spend change
plan and contract check when a turn ends.

## Agent decision rules

After a live run, report the saved `result_path` when present. A mock run
writes no file. For `verify` and `gate`, report each recorded route's
`price_source` when available. Treat a null source as unknown.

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

## Optional repository instruction block

To add these rules to a repository without replacing its own instructions, opt
in explicitly when initializing a benchmark:

```bash
llm-preflight init benchmark.json --agent-instructions AGENTS.md
```

The command manages only its marker-delimited block. It never enables this by
default, preserves user content outside the markers, and refuses a symbolic-link
target. Check committed instructions in CI without changing files:

```bash
llm-preflight init --agent-instructions AGENTS.md --check
```

`--check` exits 1 when the block is missing or differs from the one below, which
a new version can change, and prints the command that rewrites it:

```bash
llm-preflight init --agent-instructions AGENTS.md --refresh
```

`--refresh` writes only the managed block: it adds a missing one, keeps the text
outside the markers byte for byte, and creates, reads and changes no config file.
The block uses the file's first line ending (CRLF or LF). New files and existing
files without a line ending use LF. A block whose text is already current
keeps its line endings.
It takes no config path, `--check`, `--force` or option that creates a config,
and refuses a `.json` file as its target.

The managed `v1` content is intentionally kept in sync with the CLI:

```markdown
<!-- llm-preflight:agent-instructions:v1:start -->
## LLM preflight operating rules

Before changing a model ID, provider call, prompt, parser, or tool definition:

1. Read the benchmark configuration and preserve the deployed contract unless a
   contract change is explicitly approved.
2. Run `--doctor`, `--pricing-check`, and `--dry-run` before any live benchmark.
   When the config declares response fixtures or tools, also run
   `--contract-check` without provider access.
   Report the dry-run `retirements` decision with the plan.
   Report `models_data` and any `bundled_status` or `bundled` from the `--json` output.
   Before moving Anthropic calls in Python to another model, run
   `llm-preflight --audit-source . --to MODEL` and report the calls that still
   break or need review.
3. Treat a validator failure as evidence, not a reason to weaken the validator.
   Inspect a saved response or make an explicitly approved contract change.
4. Do not infer a provider for an unknown model ID; use `provider:model`.
5. Do not approve a model, raise a spend limit, or start paid work without
   explicit user approval.
6. Surface every `blocking_warnings` entry verbatim, then run
   `llm-preflight CONFIG --doctor --json` before paid work or approval.

This block is managed by `llm-preflight init --agent-instructions PATH`.
<!-- llm-preflight:agent-instructions:v1:end -->
```

## Safe command sequence

Start with the recommended `agent-smoke` suite: strict JSON extraction,
support classification, code-patch summary, source-grounded quiz, and refusal
boundary. It is production-shaped and excludes load testing.

```bash
# If local Git changes may affect an LLM integration, inspect them first.
llm-preflight benchmark.json --change-plan --json

# Validate configuration, available credentials, and model resolution.
llm-preflight benchmark.json --doctor --json

# Enforce complete current pricing before approving paid work.
llm-preflight benchmark.json --pricing-check

# If configured, prove the validator rejects known bad responses and lint tools.
llm-preflight benchmark.json --contract-check

# Inspect exact models, tests, retry-expanded request count, estimated cost,
# and configuration warnings.
llm-preflight benchmark.json --tests agent-smoke --smoke --dry-run --json

# Make paid requests only after the plan is accepted.
llm-preflight benchmark.json --tests agent-smoke --smoke --json --no-save
```

`--smoke` means one repetition, no warmups, and concurrency one. It is a
low-cost compatibility check, not a performance ranking. Use task-specific
tests and more repetitions before a consequential model switch.

`llm-preflight --audit-source . --json` makes no generation request: it finds
literal model IDs that need review.

Each `--audit-source` reference carries a `retirement` object (status, date, provider-stated replacement, next step) and the payload a `decision` and `next_commands`. In a Git work tree the audit reads tracked and unignored files only; `file_selection` reports the mode, `file_selection_reason` why Git was not used, and the JSON is never capped. An audit that read no file, or in which a selected file could not be read or a folder could not be listed, is never a pass: it is `inconclusive`, or `fail` when a retired model was found. See [source audit JSON](../reference/results.md#source-audit-json). An agent may run the printed `--dry-run` commands; it must not treat `unknown` as approval or choose a replacement the provider did not name.

Use `--migration-check` for a small current-versus-candidate compatibility
check, then run the task-specific contract tests that represent the affected
feature. `--smoke` is a low-cost compatibility signal, not a stable performance
ranking.

Use the project's reviewed prompt or custom tests when checking its consumer
contract; `agent-smoke` is an explicit additional compatibility suite.

## Change plans and approval receipts

`--change-plan` is a local static Git review. It includes modified, staged, and
untracked files, then reports literal model IDs, models built at run time or
skipped (by path and line), and likely prompt/schema/tool surface changes. It
gives Bedrock model IDs no verdict. It does not identify a model chosen at run
time, and misses some forms altogether, such as `model = choose_model(tier)`.
It imports no application code, loads no credentials, and never authorizes paid
work. Check `plan_incomplete`:
when it is `true`, some changed files could not be read and need human review.

```bash
llm-preflight benchmark.json --change-plan HEAD --json
```

After reviewing a dry-run plan, record—not grant—a bounded human decision in a
private local receipt. The receipt contains a review note, expiry, exact plan
hash, and retry-expanded request/cost bounds. The hash covers that plan with
strings under credential names masked, except in schema data such as `enum`
([what is hashed](../guides/proof-of-preflight.md)), including the request,
each model's id, base URL and mock response, and digests of each selected config
prompt's text and of the validation rule that judges it. The plan prints neither
the text nor the rule. [What the plan hash covers](change-plans.md#what-the-plan-hash-covers)
lists what is left out. Printed plans stay redacted. No CLI or MCP command accepts the
receipt as paid-run authorization; the user must still explicitly authorize a
live run. `migrate --run` is the one command that requires a recorded receipt first, and it
still only runs because you passed `--run`. A receipt is unsigned and reusable
until it expires: a record of a review,
[not an authorisation control](change-plans.md#what-a-receipt-does-not-protect).

The example below expires one hour from now; choose a duration matching the
reviewed plan. The timestamp is computed, not a historical date to copy.

```bash
receipt_expires_at=$(python3 -c 'from datetime import datetime, timedelta, timezone; print((datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())')
llm-preflight benchmark.json --dry-run --no-env-file \
  --approval-receipt .llm-preflight/approvals/checkout.json \
  --approval-note "Reviewed checkout smoke." \
  --approval-expires-at "$receipt_expires_at" --json
llm-preflight benchmark.json --dry-run --no-env-file \
  --verify-approval-receipt .llm-preflight/approvals/checkout.json --json
```

## Configuration contract

Keep the config close to the consumer's actual contract. This minimal example
expects a raw JSON object with a known routing label and caps output:

```json
{
  "prompt": "Classify this support request. Return JSON only.",
  "models": [{"provider": "openai", "model": "your-reviewed-model"}],
  "request": {"temperature": 0, "max_output_tokens": 256},
  "validation": {
    "json_schema": {
      "type": "object",
      "required": ["route"],
      "properties": {
        "route": {"type": "string", "enum": ["billing", "technical", "account"]}
      }
    }
  },
  "max_requests": 12
}
```

Use `allow_fenced_json` only if the real consumer accepts exactly one complete
Markdown-fenced JSON block. Do not enable it merely because a model returned
fences during a preflight. See [Configuration reference](../reference/configuration-schema.md)
for all validation and pricing fields. Add `max_estimated_cost_usd` only after
every selected model has known pricing (or an explicit reviewed price); an
unknown price cannot safely enforce a cost ceiling.

## Read results correctly

For the normal benchmark, `--json` writes one JSON document to stdout. Status
and saved-result notices go to stderr. With `--baseline BASELINE --json`, the
comparison is included in `baseline_diff` in that same JSON document.

Key distinctions:

- `success_rate` means requests completed successfully.
- `valid_output_rate` means completed responses met the configured contract.
- A response can have API success but fail validation; it is not a passing
  model result.
- Cost is an estimate from known pricing and reported usage. Cached input,
  reasoning output where the provider reports it, and configured pricing tiers
  are included. Unknown pricing remains unknown.

Read `decision` before acting. `pass` is complete passing evidence; `fail` is
evidence of a request or contract failure and takes precedence over degraded
evidence; `inconclusive` means no hard failure was observed but the evidence is
degraded by unknown/stale pricing, incomplete cost evidence, or a mock-only
run. Cost confidence is blocking only for runs with billable routes, and so is
retry usage that was not observed. Surface every `blocking_warnings` entry
verbatim, then run `llm-preflight CONFIG --doctor --json` before paid work or
approval. See [Agent decision contract](../reference/decision.md).

Exit codes are `0` for a passing requested operation, `1` for benchmark or CI
failure, `2` for invalid input or operational setup error, `130` for a
cancelled run and `143` for a run that SIGTERM stops while it sends requests. Use exit code `3` for inconclusive evidence.

## Automation pattern

Keep a reviewed baseline and compare a separately saved current result. The
first command below makes **paid requests** for live models; use it only in a
trusted job after authorizing the same reviewed request and cost bounds:

```bash
llm-preflight benchmark.json --tests agent-smoke --smoke --json --no-save > current.json
llm-preflight --diff baseline.json current.json --json --ci > comparison.json
```

The comparison gate uses fixed default thresholds. If either the baseline or
the current run was stopped (`cancelled`), the command above exits 1. Rerun
the incomplete check before comparing. Missing validation evidence, a removed
model, no shared models or a current decision of `fail` also fail the gate.
If the only issue is an `inconclusive` current decision, the command exits 3.

Keep catalog discovery and new-model approval separate from the benchmark
gate. Discovery lists available models. Record user approval separately even
when the comparison passes.

## Prompt an agent can follow

> If you change any LLM model ID, provider call, prompt, tool definition,
> structured-output schema, validator, or parser, run LLM Preflight's no-spend
> checks. Preserve the deployed contract. Do not make paid requests, change a
> budget, weaken validation, or approve a model unless explicitly instructed.
> Report the dry-run plan and any validation evidence with your change.
