# Git-aware change plans

**Last reviewed:** 2026-12-22

Use a change plan after an agent or engineer edits an LLM integration and before
the ordinary no-spend checks:

```bash
llm-preflight benchmark.json --change-plan HEAD --json
```

The command compares the current worktree with `HEAD` (or the supplied Git
reference), includes modified, staged, deleted, and untracked files, and reports literal model IDs
([as the source audit reads them](../guides/retirements.md#what-the-scan-reads))
plus likely prompt, validation, schema, tool, or provider-option surfaces. It
uses Git argument arrays, does not execute project code, load credentials,
contact providers, or authorize paid work. Git runs with the repository's
hooks, file-system monitor, filter drivers and object fetching disabled, and
does not look inside submodules for uncommitted edits: a submodule is listed
when its recorded commit changes. Files inside an untracked nested
repository are not inspected. A repository whose filter driver name
contains `=` cannot have that driver disabled, so the change plan refuses it.

Before 2.24.0, a changed file the command may not read stopped the plan with an error.

A changed file the command cannot read does not stop the plan. That covers no
read permission, a directory it may not enter, a symlink loop, a symlink that resolves outside the repository (its target is never read), a removed submodule, and a file that
is not UTF-8 text where `--audit-source` would read it (for example a UTF-16
`.py` prompt outside skipped directories).

Other non-UTF-8 files, including files in skipped directories, do not count as
unreadable. The plan skips their current contents but still scans the old text
of a deleted file from Git. For example, deleting a Latin-1 `notes.txt` can
trigger a model ID check. A plan with `plan_incomplete: false` can still miss a
prompt in a modified non-UTF-8 file.
The JSON `change_plan` object reports `files_unreadable` (a count, named as in
`--audit-source`), `unreadable_files` (the paths), and `plan_incomplete`
(`true` when any file was unreadable). A path Git lists as deleted but the
command may not look at is reported as unreadable, not as deleted. A directory
Git could not open is listed with a trailing `/`, because the files in it were
not listed; that entry counts as one, and tracked files under it that could not be
read are listed and counted as well. Each path is listed once, however many of its
copies (reference, index, work tree) could not be read, and `files_unreadable` is the
length of `unreadable_files`. A part of a path that looks like a credential is
shown as `[REDACTED]`, in these lists, in `triggers` and, for the config path,
in the recommended commands, which then do not run as printed. The plan does not treat a file it counted as unreadable as touching no
model ID, prompt, schema or tool definition, so `requires_preflight_review` is
also `true`, and the first note says the plan is incomplete. The text output
prints the same sentence and the paths. A deleted file is read from the Git
reference, and a staged file is read from the index as well as the work tree;
triggers from either carry `change` set to `deleted` or `staged`.

A changed file also asks for a review where it names a model that cannot be
verified: a trigger of kind `runtime_built` (a model built at run time, such as
`model=f"gpt-{tier}"`) or `skipped` (a value at a model key that is not an ID).
Both are [as the source audit counts them](../guides/retirements.md#what-the-scan-reads),
carry only `path` and `line`, one per line and kind, and apply to the whole
changed file, not only its changed lines.

Its findings are deliberately incomplete: dynamic model selection and generated
prompts require human review. Model IDs are read as
[`--audit-source` reads them](../guides/retirements.md#what-the-scan-reads), so
any changed file with an ID-shaped value at a model key is flagged, also one
that names no provider's model, such as `data_model: user-v2`. It sets
`requires_preflight_review: true`, and its `provider` can be `null`. A trigger
for a model the bundled tables do not hold has `model: null`, with its path and
line: see [which model names are printed](../guides/retirements.md#which-model-names-are-printed). A Bedrock
model ID gets no retirement verdict, so review a Bedrock model change by hand.
Treat the recommended `--doctor`, optional
`--contract-check`, and `--dry-run` commands as the next no-spend steps, not as
approval for a live benchmark.

## Record a bounded review

After a person reviews a dry-run, they can preserve the decision locally:

The example below expires one hour from now; choose a duration matching the
reviewed plan. The timestamp is computed, not a historical date to copy.

```bash
receipt_expires_at=$(python3 -c 'from datetime import datetime, timedelta, timezone; print((datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())')
llm-preflight benchmark.json --dry-run --no-env-file \
  --approval-receipt .llm-preflight/approvals/checkout.json \
  --approval-note "Reviewed checkout smoke." \
  --approval-expires-at "$receipt_expires_at" --json
```

Receipts are owner-only local JSON files. They contain the plan hash, expiry,
review note, and retry-expanded request/cost bounds. Verify one against a fresh
dry-run before discussing it:

```bash
llm-preflight benchmark.json --dry-run --no-env-file \
  --verify-approval-receipt .llm-preflight/approvals/checkout.json --json
```

Verification reports `mismatch` when the plan hash differs, and also when the
receipt's request and cost bounds differ from the plan's or are missing.

### What the plan hash covers

A receipt records a hash of the no-spend plan. It covers
models, prices, price tiers and sources, retirement status, date,
replacement and redirect target, requests, costs, caps and tests. It leaves out what only a data
review date changes: the dates themselves, price freshness reports and
warnings, and the text and summary of the retirement
verdicts. It also leaves out `unknown_cost_reason`, the
[wording of why a cost is unknown](../reference/results.md#dry-run-plan-fields).
A `stale` status counts as `active`. So a release that only re-dates
rows keeps your approvals, and a changed price or retirement date voids them.

The text of a selected config prompt and the validation rule that judges it are
covered, as
[`test_breakdown[].prompt_sha256` and `validation_sha256`](../reference/results.md#dry-run-plan-fields):
a change to either voids the approval, also when no cost figure moves. A prompt
without its own rule takes the top-level `validation`, so a change there counts
for it, and does not count for a prompt with its own rule. Not covered:
`validation_fixtures` and top-level `tools`, neither of which is sent or judges a
reply, an unselected prompt and the validator version.
Built-in tests have no digests: their text and rules come with the package.

A prompt run through `profiles` or `--tests` is also bound by its own `request`,
`presets` and `system_prompt`, as
[`test_breakdown[].request_sha256`](../reference/results.md#dry-run-plan-fields):
a change to one of them voids the approval. The exceptions are a `_` note and a
changed string under a credential-like key, which still verifies. Changing
`token_type` in `provider_options` outside headers voids the approval for
both shared and prompt-specific requests.
[The field's description](../reference/results.md#dry-run-plan-fields) says which
`_` keys are notes. Under `--prompt` they are part of the plan's `request`.

The same plan has the same hash on every supported Python version.

### What a receipt does not protect

A receipt is a record of a review, not an authorisation control:

- It is unsigned. Anyone who can write the file can create or edit one, expiry
  included. The plan hash does not cover the expiry, so a receipt with a later
  `expires_at` still verifies.
- It is reusable until it expires. Using it does not consume it.

A receipt never raises a cap, promotes a model, or authorizes a provider call. It
is a required precondition of `migrate --run`, which is itself the authorizing
act; the receipt alone starts nothing; it bounds each run, not repeated runs
before it expires. A direct CLI run does not check a receipt or ask for separate
approval; authorize the reviewed plan before invoking it.
