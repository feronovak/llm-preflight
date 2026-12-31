---
name: llm-preflight
description: Prepare and interpret local LLM integration preflights when a model, provider, prompt, schema, parser, or tool definition changes. Do not use for broad statistical evaluations or production observability.
---

# LLM Preflight

Use the local MCP server or CLI to gather evidence for an LLM integration
change. Keep the benchmark contract specific to the application change.

In a repository with no benchmark config, use `audit_source` first. It needs
no config and makes no provider request. Report its `decision` before anything
else: `fail` means a referenced model is retired, `inconclusive` means one is
retiring, its snapshot row is stale, it is an alias without a safe mapping to
one snapshot row (`alias_unmapped`), a selected file could not be read, a folder
could not be listed, or no file was read, `pass` means every
referenced model the snapshot lists is active, and `none` means no reference
is in the retirement snapshot, or more references have no snapshot row than
have a verdict (and none fails or is inconclusive); it is not a pass. Report
`retirement_snapshot.valid_until`, the last day before the oldest bundled row
turns stale. A list of more than 25 references or findings is cut to its 25
most severe, most severe first (a shorter list keeps the CLI order), with
totals in `counts`; pass `all: true` for every one. It covers only literal model IDs; a model chosen at run time needs
review. Report `coverage.unknown`, `runtime_built` and `skipped` with the
decision: those models got no verdict, so a `pass` says nothing about them.
An unknown model has `model: null`: read its `path` at `line` to see it.
From 3.0.0 `ok` is `true` only when `decision` is `pass`; an older server
always returns `true`, so `decision` stays the field to report. Then follow the
[project integration guide](https://github.com/feronovak/llm-preflight/blob/main/docs/getting-started/project-integration.md)
to create a benchmark. `draft_contract` needs no config and returns a draft of
one (below); no other MCP tool creates it.

Report `call_sites` with a result of `still_breaks` or `needs_review` too: an
SDK call that needs more than the new model ID. The check is advisory and reads
only Anthropic Messages calls in Python. When the user names the model they
are switching to and the `audit_source` input schema lists `to` (3.0.0 and
later), pass it as `to`: each checked call of that model's provider is judged
against it; otherwise leave `to` out, because an older server rejects it, and
say the calls were not checked against that model. Only a model with a behaviour
row, today Anthropic models, is accepted. `to` changes only `call_sites` and
`call_summary`.

Verdicts can come from the workspace's models data file
(`.llm-preflight/models.json`), which replaces bundled rows and which anyone who
can write to the workspace can change, you included. When `models_data` is not
null, report it and pass `all: true` to `audit_source`, so no replaced row is cut
from the list. Report every model whose `bundled_status` is `retired` or
`retiring`, even when the decision is `pass`: the bundled snapshot says so and
the file replaced that. Report also every model with `data_source: "overlay"`
and no `bundled_status`: the bundle has no verdict to compare the file with.
Report also every call with `bundled`: the bundled data alone says it still
breaks and the file cleared that.

When a model in the config is retired or retiring, use `migrate_plan` for the
provider-named replacement. It writes nothing and approves nothing; report its
`call_sites` too. To start an output contract from the code's own types, use
`draft_contract`; it writes no file, so save the config yourself and have a
person review it.

1. Use `validate_config` after the change.
2. Use `dry_run_plan`; report the request bound, estimated cost, pricing
   coverage, every `configuration_warnings` entry, and the `retirements` decision:
   `fail` means a selected model is retired, `inconclusive` means one is
   retiring, its snapshot row is stale, or it is an `alias_unmapped`. `ok` does
   not reflect it. `ok: false` means the plan breaks a limit: report
   `budget_limits.violations` (a request or cost cap, or incomplete pricing
   under `require_current_pricing`); a live run refuses with the same message.
   Report `retirements.snapshot.valid_until` with it: after that day the
   selected models' snapshot rows are stale and the decision turns
   `inconclusive`; it is absent when no selected model has a non-retired row.
   Report `pricing_warnings` too, including `owner_price_ignored`: an owner
   price the bundled snapshot replaced, so the cost figure is not the owner's.
3. Stop before live provider traffic. You must not infer approval from a
   configuration, a dry-run, a tool call, or a previous result.
4. Run a live preflight only after an explicit user instruction, with
   `run_preflight`. A client with `elicitation` (protocol `2026-07-28`) calls it
   without `confirm_paid_run`, and the server asks the user; only the user
   answers. Any other client sets `confirm_paid_run: true`. Preserve the
   returned structured `decision` and its blocking warnings.

After a live run, report the saved `result_path` when present. A mock run
writes no file. For `verify` and `gate`, report each recorded route's
`price_source` when available. Treat a null source as unknown.

To compare two saved result files, use `diff_baseline` and report what it says
regressed.

To check proof of preflight, use `verify` on a record CI attested, or `gate`
with the config, the downloaded records and the selection CI runs, `smoke`
included. Report the
gate's `decision`, `why` and next steps verbatim. A gate `pass` is not
approval: it shows that a fresh passing CI record matches the contract, never
that a model, a budget, a merge or paid work is approved. Never attest a
record yourself; that stays a CI step.

Source audits, mock runs, validation, planning, baseline diffs, `verify` and
`gate` do not contact providers.
Do not approve a model, raise a budget, weaken the contract, or treat a pass as
production approval. See `docs/automation/mcp.md` and
`docs/reference/decision.md` in the project for the complete contract.
