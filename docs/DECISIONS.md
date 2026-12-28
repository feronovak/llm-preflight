# Product decisions

**Last reviewed:** 2026-12-25

This is a short record of durable product boundaries. It explains the choices
that shape the public contract; implementation details belong with the code.

## Local-first execution

**Decision:** Run preflights locally against the user's configuration and
provider account; do not operate a hosted evaluation or telemetry service.

**Why:** The useful evidence is specific to the user's prompts, validators,
network, credentials, and provider access. Keeping results local also avoids a
new vendor in the decision path.

**Consequence:** Results are evidence for one environment, not universal model
rankings. Users choose whether to retain or share result artifacts.

## Standard-library runtime

**Decision:** Keep the published runtime dependency-free.

**Why:** A preflight tool should be simple to inspect, install, and run in
restricted CI and coding-agent environments.

**Consequence:** Provider clients and protocol handling are deliberately
small, and support is added only when it can be maintained without weakening
that installation and auditability property.

## Three-state decisions

**Decision:** A completed result is `pass`, `fail`, or `inconclusive`; unknown
evidence must not be represented as a pass.

**Why:** A successful request alone cannot prove the configured contract, and
missing or stale pricing prevents a reliable cost conclusion.

**Consequence:** Agents consume the schema-versioned JSON or MCP decision
object rather than parse terminal prose. See the [agent decision contract](reference/decision.md).

## Human approval for spend and promotion

**Decision:** Discovery and no-spend checks may be automated, but paid
generation, budget increases, and model approval remain explicit human
decisions.

**Why:** Account availability, acceptable cost, and production risk belong to
the person responsible for the integration.

**Consequence:** The tool previews retry-expanded requests and pricing before
live work, and a passing preflight never authorizes deployment on its own. See
the [LLM and coding-agent guide](automation/coding-agents.md#when-an-agent-should-run-it).

## Typed-decision models stay out of text preflight

**Decision:** Keep TypeSafe Jev and similar System One routes in the catalogue
for discovery and price review. Do not treat them as LLM candidates for smoke,
probe, frontier examples, or a chat adapter. A typed-decision contract checker
is a separate product slice, not another row in a text model switch.

**Why:** This tool checks an LLM integration contract: prompt in, text or
structured text out. Jev returns declared choices, scores, and probabilities
over `POST /v1/systemone` and does not generate chat. Putting it in the same
selection as GPT-6 or Qwen would invent a request shape the model cannot
satisfy.

**Consequence:** Catalogue type `decision` is visible and priced, then marked
`incompatible_catalog_type` for generic text smoke. Native TypeSafe discovery
remains opt-in through `discovery`. Image, audio, and other non-text
catalogue types already follow the same pattern.

## Independent, probe-based build ratings

**Decision:** Every tagged release is rated under the
[build quality rating](development/build-rating.md) by a rater who did not
author the change. Each passing checkpoint names the probe that could have
failed it, integrity rules are probed again on every build, and publication
counts as complete only when every declared channel serves the version.

**Why:** A self-rated build can pass every checkpoint on evidence that could
not have come out differently. Under the earlier rubric a release scored full
marks while ignoring an accepted constraint, and its successor shipped a test
suite that fails on a calendar date. A trust tool's own releases need the same
evidence discipline it asks of its users.

**Consequence:** Releases take longer and some builds are marked `self-rated`
or `partial`. Scores under the current rubric are lower than earlier ones and
are compared checkpoint by checkpoint, not by total.

## Build rating revision 3

**Decision:** Use `build-rating-3` from 2.21.1, retaining the eight dimensions,
40 checkpoints and weights. Record future rubric revisions with a new
identifier and a dated reason; retain historical reports under their original
rubric and verdict.

**Why:** Changes made to `build-rating-2` on October 11 clarified expiry
boundaries, independent artifact and SDK checks, guidance surfaces, and the
separation of build verdict from publication readiness without assigning a new
identifier. Revision 3 records those changes and corrects the rollback wording
to describe the PyPI UI yank procedure.

**Consequence:** Reviewers compare checkpoint evidence against the rubric text
used for that build. Earlier reports and scores are not rewritten, and release
authorization remains separate from a numeric rating.

## Build rating revision 4

**Decision:** On 2026-12-02, use `build-rating-4` from the next release, retaining the eight
dimensions, 40 checkpoints and weights. D4 now fails a release whose README
`As of` stamp does not name the rated version or whose `## New` misses a
user-facing addition since the baseline tag.

**Why:** 2.27.3 rated 100/100 while the README, the project homepage, still said
`As of: v2.26.0` and listed none of the 2.27.x features. A stale README was not
a failing checkpoint.

**Consequence:** Release prep updates the README stamp and `## New` with the
version bump. Earlier reports keep `build-rating-3` and their scores.

## Build rating revision 5

**Decision:** On 2026-12-14, use `build-rating-5` from the next rating, retaining
the eight dimensions, 40 checkpoints and weights. A defect already present in
the previous release does not block a build on its own: it is recorded under
`Known issues` with a card for the next version, and a gate that fails only
because of it does not make the verdict blocked.

**Why:** The rubric had no rule for defects a build inherits: a gate-2 defect
already shipped in the previous release made every later build `blocked` until
it was fixed, although gate 5 already treats a fix in a later release as the
documented path ("A version whose gate-2 defect a later release fixed is marked
in that later changelog").

**Consequence:** Earlier reports keep `build-rating-4` and their verdicts. A
defect the build introduces still fails its gate.

## Migrate is command-line, plus one read-only MCP tool

**Decision:** Offer `migrate` through the command line and, over MCP, only the read-only `migrate_plan` tool; do not expose it as a plugin entry or GitHub Action input yet.

**Why:** It reports which provider-named replacement applies to a retired or retiring model. `migrate_plan` writes no file, runs no smoke and makes no provider request, and it always reports approval as missing. Widening the plugin and CI surfaces needs its own review of what those callers may act on.

**Consequence:** An agent connected over MCP can read the same report and save the candidate itself. `migrate --run` is command-line only and has no MCP tool, so over MCP a paid run is `run_preflight` with `confirm_paid_run` after explicit user approval. The plugin and the Action cannot run `migrate`, and the report format is not promised to them.

## draft-contract is command-line plus one read-only MCP tool

**Decision:** Offer `draft-contract` as its own subcommand and, over MCP, only the read-only `draft_contract` tool; it is not an `init` flag, a main-command flag, a plugin entry or a GitHub Action input.

**Why:** It follows `migrate`: a report that writes nothing without `--output`, never overwrites without `--replace`, and maps one to one onto a read-only tool. `init` writes a benchmark by default and already has many flag combinations, and the main command has about 40 flags that are hard to remove later.

**Consequence:** The draft is for a person to review (`review_required` is always true). Source file and line stay in the report, never in the config, so a moved line does not change a contract fingerprint. The tool writes no file, so an agent saves the config itself. The plugin and the Action cannot run it.

## Migrate runs on an approval receipt

**Decision:** `migrate --run` requires a recorded approval receipt that matches the plan rebuilt from the candidate file; `--run` is the authorizing act, and the receipt alone starts nothing.

**Why:** The receipt is the only existing artifact that binds a human review to a plan and its cost bounds. Requiring it keeps the smoke inside what was reviewed, while the explicit flag keeps authorization with the user.

**Consequence:** A receipt still has `authorizes_paid_run: false`. A missing, expired, mismatched or unbounded receipt, or a changed candidate, ends the run before any env file is loaded or provider is called.

## The Action may run migrate to open, never merge, a retirement fix PR

**Decision:** `retirement-pr` and its GitHub Action mode may run `migrate`'s bounded smoke to check a retirement fix. It opens the pull request as a draft and never merges it. The paid check runs only on a PR comment `/llm-preflight approve requests=N max-usd=X plan=<8 hex>` from a repository owner, member or collaborator whose bounds cover the plan rebuilt now. The maintainer approved this on 2026-11-30. It supersedes "The plugin and the Action cannot run `migrate`" in the entry "Migrate is command-line, plus one read-only MCP tool".

**Why:** A retired model ID becomes a checked change only if the contract is run on the replacement. A comment carries the request count and the cost ceiling, binds to one plan, and records who approved what; a label cannot. The existing receipt and `migrate --run` stay the only spend path.

**Consequence:** One comment gives one run. The command does not check the commenter; the caller must. `migrate --run` stays command-line and has no MCP tool, the receipt format and `authorizes_paid_run: false` do not change, and the plugin still cannot run `migrate`.

## Repeat migrate runs under one receipt

**Decision:** A recorded receipt bounds each `migrate --run`, not their total; repeat runs on one receipt are not limited in code.

**Why:** `--run` is the authorizing act, so each run is a separate explicit choice, as with a direct paid run or `run_preflight` with `confirm_paid_run`. A limit would need state outside the receipt format, and the receipt's expiry already bounds the window.

**Consequence:** Until the receipt expires, each `--run` on the same candidate may spend up to `maximum_estimated_cost_usd` again. For a single run, choose a short expiry or delete the receipt afterwards. The receipt format and `authorizes_paid_run: false` are unchanged.

## A fix that corrects a wrong result is a patch

**Rule:** A fix that corrects a wrong verdict, price or exit code may invalidate approval receipts or change an exit code. It ships as a patch version, and its `CHANGELOG.md` entry is marked `Breaking:` and states the old and new behaviour. A new feature or a removed capability still follows semantic versioning (minor or major).

**Consequence:** Receipts recorded for an affected configuration are recorded again.

## 2.25.0 is a minor version

**Decision:** Release 2.25.0 is a minor version although its changelog has `Breaking:` entries. The maintainer decided this on 2026-11-11.

**Scope:** This entry covers 2.25.0 only.

**Consequence:** Each 2.25.0 change that can change an exit code is marked `Breaking:` in `CHANGELOG.md`.

## 2.32.6 hides unknown model names in a patch version

**Decision:** Release 2.32.6 is a patch version although it removes output: the
source scan no longer prints a model name the bundled tables do not hold, and
the JSON and MCP `model` field can be `null`. The maintainer decided on
2026-12-23 to hide unknown names and to keep this release.

**Why:** A scanned file can hold a secret at a model key, and no list of key
names covers every layout. Printing only bundled names closes that.

**Scope:** This entry covers 2.32.6 only.

**Consequence:** The change is marked `Breaking:` in `CHANGELOG.md`.

## The pypi environment has no required reviewers

**Decision:** The `pypi` GitHub environment has no required reviewers, so no person approves the PyPI job after the tag. The owner's approval to publish is the `v*` tag for a manual release, and turning the repository variable `AUTO_RELEASE` on for an automatic data-only release, where the GitHub App creates the tag. The maintainer decided this on 2026-11-17.

**Consequence:** Build-rating gate 5 reads the owner's approval as that tag or variable. `docs/development/releases.md` states that the environment has no required reviewers.

## Claude Code plugin hook runs only change-plan and contract-check

**Decision:** The Claude Code plugin's `Stop` hook runs `--change-plan` and `--contract-check` through the installed CLI, and nothing else. It warns on a signal, blocks once on a failing contract check, and reports a check that cannot run as inconclusive without blocking.

**Why:** Both checks are local and need no credential. This is the plugin's own review of that widening: `migrate`, `draft-contract` and live runs stay out of it.

**Consequence:** The hook writes no approval receipt and starts no paid run. Its hook file is `hooks/claude-hooks.json`, named by the Claude Code manifest, because Codex loads `hooks/hooks.json` by default and the Codex plugin has no hook.

## A user's model rows do not reach the commands that judge or bind

**Decision:** `.llm-preflight/models.json` and `--models-data` replace bundled rows in the main command (audit, doctor, dry run, pricing check, runs), `migrate`, the retired-model warning of `init` (default file only), the MCP tools `audit_source`, `validate_config`, `dry_run_plan`, `migrate_plan` and `run_preflight`, and the Action's `preflight` mode. `attest`, `verify`, `gate`, `retirement-pr`, `report` and `pricing-refresh` ignore them. MCP reads the workspace file only and takes no path argument. Under `--ci`, a file found by default cannot clear a bundled retired or retiring model, or an alias the bundle cannot map to one row (`alias_unmapped`); a file named with `--models-data` can. The same holds for a call the bundled data reports as breaking, under `--fail-on-call-sites`.

**Why:** `gate` must not be cleared by a file in the pull request it judges; its contract and route hashes hold no prices. `retirement-pr` binds spend approvals, and an overlay price could understate the maximum cost. An agent must not pick the data that judges it.

**Consequence:** This can be widened later without a break. A verdict an overlay row answers is part of the dry-run plan; the age of a row is not.

## Stale data warns, and review dates are not part of the plan hash

**Decision:** A stale row on an active model, and a stale bundled or models data file price, are warnings. `--ci` exits 3 and `--pricing-check` exits 1 for them only with `--require-fresh-data`. A row with an announced retirement, and a stale models data file row over a bundled retired or retiring one, still block. From 3.0.0, `--ci` also exits 3 for a row reviewed more than 90 days ago, with no flag to turn that off; the maintainer decided this on 2026-12-25. A `.llm-preflight/models.json` found by default cannot clear it either, because any pull request can commit that file; a row in a file named with `--models-data` can. The verdict stays `stale` / `inconclusive`: unknown is never a pass. The plan hash leaves out review dates and what derives from them. The maintainer decided this on 2026-12-23.

**Why:** The age of a review says nothing about the model, so it should not fail a pipeline by default or void an approval of an unchanged plan.

**Consequence:** Paid-run results and `require_current_pricing` are unchanged: stale pricing still prevents a cost conclusion. It ships in 2.33.0 marked `Breaking:`, and every receipt is recorded again once.

## 2.33.0 is a minor version with breaking changes

**Decision:** Release 2.33.0 is a minor version although its changelog entries
include `Breaking:` changes that are not only corrections of a wrong verdict,
price or exit code.

**Scope:** This entry covers 2.33.0 only.

**Consequence:** Read the `Breaking:` entries before upgrading. The release is
tagged by hand.

## Build rating revision 6

**Decision:** On 2026-12-24, use `build-rating-6` from the next rating,
retaining the eight dimensions, 40 checkpoints and weights. Every release
candidate is compared with the previous release for size, interface, time,
memory, scaling and duplicate logic. A crossed limit fails C4, or O5 for the
version rule, unless the report names the reason and an owner decision recorded
before the rating.

**Why:** No checkpoint compared a release with the one before it, so a release
could grow or slow down without the rating showing it. The size limits come from
the releases 2.31.0 to 2.32.6. The time, memory, field and `Breaking:` limits
have not been tested against older releases.

**Consequence:** The report holds the comparison table. Earlier reports keep
their identifier and verdict.

## Build rating revision 7

**Decision:** On 2026-12-25, use `build-rating-7` from the next rating,
retaining the eight dimensions, 40 checkpoints and weights. For C1 the rater
runs each behavior change's new or changed tests at the merge commit's parent,
where they must fail, and at the merge commit, where they must pass. A fix's
test must fail on the wrong behavior, and a behavior-preserving move is not a
behavior change.

**Why:** Pull requests are squash-merged, so the history holds no commit where a
new test fails without its code, and C1 could not be scored. The bar is the
same; only who produces the evidence changes.

**Consequence:** Build comments are not needed as evidence. Earlier reports keep
their identifier and verdict.

## The version stamp is in the README only

**Decision:** On 2026-12-24, only the README names the package version a page
describes. Other pages carry the date of their last review.

**Why:** Every release edited about 30 pages to change a stamp, so a changed
page did not mean a changed statement.

**Consequence:** Release prep updates the README stamp. A page's `Last reviewed`
date moves when someone reads it against the source. Version pins that a reader
copies, such as `package-version`, still move in the pin pull request.

## The Action has no source audit and no `to` in 3.0.0

**Decision:** In 3.0.0 the GitHub Action does not run `--audit-source` and has no
`to` input. The source audit and its target model are on the CLI and, as
`audit_source` with `to`, on the MCP server. The maintainer decided this on
2026-12-25.

**Scope:** This entry covers 3.0.0.

**Consequence:** `docs/automation/github-action.md` states the limitation. Adding
a source audit to the Action needs its own decision.

## MCP saves the results of paid runs

**Decision:** A live `run_preflight` writes its result to `results/` in the
workspace, as a command-line run does, and names the file in `result_path`.
Mock runs write nothing.

**Why:** A paid result that only exists in one tool reply is lost when the
client drops it, and a stopped run would lose everything that was paid for.

**Consequence:** `run_preflight` is the one MCP tool that writes files. The
folder must resolve inside the workspace; no tool argument picks it.

## MCP keys go only where the server was started to send them

**Decision:** Over MCP a live run sends a key only to the provider's own host and
only from the provider's default variable. The start flags `--allow-host` and
`--allow-key-env` widen this; no tool argument or config does. A model may still
differ when the server asks the user, because the question names its host and
variable. A `discovery` source may not, because listing it happens first.

**Why:** An agent can set `confirm_paid_run`, and a config can come with a
cloned repository. Neither may decide where a secret goes.

**Consequence:** Proxies, gateways, Foundry, `openai_compatible` endpoints,
regional hosts and own variable names need a flag on the MCP server. The command
line is unchanged: the person who runs it chose the config.

## An MCP env file supplies keys and nothing else

**Decision:** Over MCP a live run reads its env file only to look up keys, and
none of its values enter the process environment. A file that sets a proxy or
certificate variable the server's process does not set under that exact name is
refused before anything is sent.

**Why:** The file can come with a cloned repository. A proxy and a certificate
file named there could send a provider's own key somewhere else. Ignoring them
instead would silently send requests around a proxy the user meant to use.

**Consequence:** Proxy and certificate variables belong in the MCP server's own
environment. The command line is unchanged: the person who runs it chose the
file.

## 3.0.0 ships without a change plan on MCP or the Action

**Decision:** 3.0.0 has no change plan (`--change-plan`) over MCP or in the
GitHub Action, and no contract check (`--contract-check`) in the Action. This is
a documented limit of the release.

**Consequence:** Run both on the command line. The Claude Code plugin's hook
also runs them. See the [MCP](automation/mcp.md#available-tools) and
[Action](automation/github-action.md#no-change-plan-or-contract-check) guides.

## 3.0.0 removes canary, the catalogue commands, interactive mode and the SVG card

**Decision:** 3.0.0 deletes canary with its standing approvals and ledger, the
`catalog` and `models` commands with the capability ledger, interactive mode
(`--interactive`, `--approve-to`, and the questions of `init`), the SVG card, the
`--matrix`, `--changed-since`, `--init`, `--profiles` and `--fail-fast` flags, and
the smoke-eligibility report. They are deleted, not frozen. Old names get no
alias; a removed command says that 2.x keeps it.

**Consequence:** 2.x on PyPI and the git history keep the code. The
[migration notes](reference/cli.md#removed-in-300) list every removed name.
