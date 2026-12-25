# Scheduled canary: catch silent provider changes

**Last reviewed:** 2026-12-22

A provider can change what a model returns without changing its name: a field
disappears from the JSON, a fence appears around it, a label set shifts, the
answer gets slower or longer. The canary runs your frozen contract on a
schedule and compares the shape of the answers with a baseline you accepted. It
reports `stable`, `drift` or `inconclusive`. It is a scheduled, paid run, so it
needs a standing approval and a monthly ledger.

The `canary` commands and standing approvals need llm-preflight 2.27.0 or
later, and the workflow template installs `llm-preflight==2.34.1`. They are
available in the CLI and in that workflow template only: the MCP server and the
plugin have no canary or standing-approval tool. Read the template and try it on
a small config before relying on it.

## What you need

- A frozen config, for example `benchmark.json`, with a contract and at least
  one non-mock route. Provider keys come from repository secrets.
- A standing approval, committed: `llm-preflight canary approve benchmark.json
  --approval canary.approval.json --period-ceiling-usd 5 --period-max-requests
  200 --note "weekly canary" --expires-at 2027-06-30T00:00:00Z`. It sends no
  request. See [standing approval](pricing-and-safety.md#standing-approval-and-monthly-ledger).
- A baseline, committed: run the canary once to write a fingerprint, review it,
  then `llm-preflight canary accept fingerprint.json --baseline
  canary.baseline.json`. Only a human commit changes the baseline, so slow drift
  cannot creep in.

## Install the workflow

Copy [`examples/github-actions/canary.yml`](../../examples/github-actions/canary.yml)
to `.github/workflows/canary.yml`, add one repository secret per provider key
variable the config reads, and edit the `env` block of the run step to match.

The template:

- runs weekly and on manual dispatch, one run at a time (`concurrency`), with
  permissions `contents: read`, `issues: write` and `actions: read` only; it
  never writes to the repository;
- pins every action to a commit SHA and installs a pinned package version;
- restores the previous ledger from the last `llm-preflight-canary` artifact,
  runs `canary run --ci --format markdown`, and writes the report to the step
  summary;
- opens, or updates, one issue labelled `llm-preflight-canary` when the result
  is `drift` or `inconclusive`, then fails the run;
- uploads the ledger, the latest fingerprint and the report as an artifact kept
  for 90 days, longer than one monthly period.

The first run has no ledger: start it with **Run workflow** and tick
`start_ledger`. A missing ledger refuses the run, so an expired artifact stops
the canary instead of resetting the monthly count; start a new ledger the same
way. With no baseline file yet, the first run is a seeding run: it reports
`inconclusive` and uploads a fingerprint to review and `canary accept`.

## Read the result

With `--ci`, as the template runs it, the run exits 0 for `stable`, 1 for
`drift`, 3 for `inconclusive` (without `--ci` a verdict exits 0), and 2 for a
usage error or an unreadable file (the job fails without opening an issue).

- **`drift`**: the report lists each changed field with its baseline value,
  current value and tolerance, per route and test case. A route is
  `provider/model`; `models` entries that share both are told apart by name,
  `provider/model (name)`, which the report and the issue then show. Decide whether the
  change is acceptable. If it is, run the new fingerprint through `canary
  accept --replace` and commit the baseline.
- **`inconclusive`**: the run could not decide. Provider errors, rate limits
  and fewer than 60% successful requests are never drift. A baseline from a
  different contract, routes, prompts, selection or validator version, a missing
  or expired approval, or a used-up monthly ledger also gives `inconclusive`.
  Changing the contract, models or tests, or upgrading the pinned package when
  the plan changes, voids the standing approval: record a new one. See
  [record a new approval](#record-a-new-approval).
- **Route verdict**: each route's pass/fail verdict is recorded in the
  fingerprint but not compared. The per-case valid-output rate carries it: a
  change of 0.25 or more is drift. With four or fewer successful requests in a
  case, one changed answer is therefore reported as drift; use at least five
  repetitions if a single miss should not count.

The report and the issue hold field names and numbers only, never response or
prompt text, so an issue in a public repository leaks no content. The full
tolerances and report format are in the
[CLI reference](../reference/cli.md#canary-scheduled-drift-check).

## Record a new approval

A ledger belongs to one approval. With the old ledger in place, `canary run`
refuses it (`ledger belongs to a different approval`), and `--start-ledger`
refuses to overwrite it (`ledger already exists`).

1. Record the approval with `llm-preflight canary approve ... --replace`. A new
   ledger does not carry over spend already counted this month, so lower
   `--period-ceiling-usd` and `--period-max-requests` for the rest of the month.
2. Move the old ledger file away.
3. Run once with `--start-ledger`.

With the workflow above, the old ledger comes back from the artifact before
each run. Commit the new approval, download any report or fingerprint you want
to keep, then delete every `llm-preflight-canary` artifact of the repository
(on each run's page, or `gh api -X DELETE
repos/OWNER/REPO/actions/artifacts/ID`); deleting only the newest one restores
an older one. Then **Run workflow** with `start_ledger` ticked, before the next
scheduled run uploads an artifact again. To raise a lowered ceiling in a later
month, record another approval the same way.

## Limits

A canary compares shape, not quality: a model that returns well-formed, wrong
answers is stable. It checks the cases in your frozen config, so a change the
cases do not exercise stays invisible. Each run is counted in the ledger at its
retry-expanded worst case, so the real bill is usually lower than the ceiling.
