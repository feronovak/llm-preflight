# CLI reference

**Last reviewed:** 2026-12-22

From **2.22.2**, the terminal/Markdown summary labels mocks, excludes them from provider
rankings, withholds cost/value recommendations when evidence warnings block
a conclusion, and calls monetary figures estimates. A complete passing
candidate can still be compared when another candidate fails its tests.
Machine decision schemas and benchmark exit codes are unchanged.

Run `llm-preflight --help` for the installed version. The options below match this
version. A normal benchmark takes `config`, a benchmark JSON path. Standalone
commands such as `init`, `catalog`, `models`, `migrate`, `draft-contract`, `mcp`, `report`, `attest`, `verify` and
`gate`, plus `--audit-source`, `--quick`, `--diff` and `--replay`, have their own
inputs; see their `--help`.

`llm-preflight` is the primary command. From a source checkout, use
`python3 -m llm_preflight`. Use `--help` for the installed command surface and
`--version` to print the installed release.

## Subcommands

`llm-preflight --help` lists the subcommands, and each subcommand answers `--help`
with its own usage, including `models`, `models approve`, `catalog refresh` and
`mcp`. A usage or config error prints one `error:` line to stderr, not the full usage
block, and exits 2; a usage error, or a benchmark command's config error, adds a
`run <command> --help for usage` line. The argument errors of `mcp` keep the MCP server's own full usage and print no hint. A bare `--change-plan` takes the next word as its `REF`, so a config path after
it is read as the `REF`; put the config first or write `--change-plan=REF`.

When the terminal's encoding cannot print a character, it is written as a JSON
escape (`\u2022`), so printed JSON still parses to the same values.

A JSON file with a value of the wrong shape is such an error, exit 2:

- an approved file or a `--from` result that is not an object, or whose `models` is not a list of objects
- in `catalog test` and `catalog refresh`, an approved entry without a `model`, or with a list or object as `model` or `provider`
- in an approved file, `approvals` or `removals` that is not a list

An unknown or wrong-typed setting in a config is an error of the same kind and
names the setting; see [strict settings](configuration-schema.md#strict-settings).

With `--interactive --approve-to`, a wrong-shaped approved file exits 2 after the run; the `error:` line names the saved result.

`gate` exits 3 (cannot decide) for a config or a record nested too deeply to read.
In every other command, a JSON file that the command cannot work without and that
is nested too deeply to read is an error, exit 2. These go on without it:

- `migrate --verify-approval-receipt`, with or without `--run`, reports a receipt it cannot read as `invalid`, and a candidate at `--output` that it cannot read as `candidate_changed`. No smoke runs, and the exit code comes from the model rows: 0 without `--ci` or `--run`, else 0, 1 or 3
- `draft-contract --responses` counts such a response as one that fails the drafted rules and lists it under `conflicts`; the exit code does not change
- `draft-contract` skips such a file, in a folder or given as `PATH`, and lists it under its skipped files. When `PATH` is that one file, nothing can be drafted and it exits 1; naming the file with `--target` exits 2

Render a saved result without running a benchmark:

```bash
llm-preflight report results/run.json --output report.html
llm-preflight report results/run.json --format markdown
llm-preflight report results/run.json --format svg --record results/run.preflight.json
```

The HTML is self-contained and opens offline. Every report format accepts only
schema-version-1 results and omits prompt/response content, local paths, and
identifying run metadata; the SVG card alone names the configuration, so a
shared card says which check it shows.

Unsupported output-schema keywords stop validation
before requests. Missing usage or unobserved retry usage keeps billable cost
incomplete and the decision inconclusive. Reports and comparisons flag legacy
artifacts without coverage; they do not convert missing cost into zero or
claim savings. Strict pricing freshness checks every source description.

| Option | Default | Purpose |
|---|---:|---|
| `mcp --workspace PATH` | required | Start the local [MCP server](../automation/mcp.md) on stdio, the same server as `llm-preflight-mcp`. `PATH` must be an existing directory, else exit 2. `mcp` starts the server only when `--workspace` follows it; otherwise it is read as a config file named `mcp`. It is the command the MCP Registry manifest derives, `uvx llm-preflight==VERSION mcp --workspace PATH`. It also takes the repeatable `--allow-host HOST` and `--allow-key-env NAME` ([where keys may go](../automation/mcp.md#where-keys-may-go)). No provider request. |
| `report RESULT [--format html\|markdown\|svg] [--record RECORD] [--output PATH]` | HTML to stdout | Render saved schema-version-1 evidence offline; this command runs no benchmark. An `--output` that names the result or the record file is refused (exit 2). `svg` is the [preflight card](../guides/reports.md#preflight-card); `--record` adds the record's valid-until date and repository, and refuses a record that fails verification or attests another result. `--output` refuses (exit 2) a symbolic link at PATH, live or dangling, before anything is written. |
| `attest RESULT [--config PATH] [--output PATH] [--force] [--json]` | `RESULT` with `.preflight.json` | Write an in-toto record that this result's check ran, with its decision copied, never upgraded. It refuses a result without schema-version-1 provenance and never replaces a record without `--force`; an `--output` that is the result itself is refused (exit 2) even with it. `--config` defaults to the result's recorded `source_config_path`; a config given with `--config` is refused (exit 2) unless its contract, prompts and routes are the ones the result ran (for a `discovery` config, routes are not compared; each model it lists must be among the recorded ones). The record carries the GitHub Actions run identity the result recorded when it ran, only when `attest` runs in that same run; otherwise its origin is `local` and `attest` prints why (`origin_reason` in `--json`). No provider request. |
| `verify RECORD [--max-age-days DAYS] [--json]` | 30 days | Report a record's integrity and freshness separately, with this verifier's retirement-snapshot date. Exit 0 intact and fresh, 1 integrity broken, 3 intact but stale or superseded. Signatures are not checked here; use `gh attestation verify`. |
| `gate [CONFIG] --records PATH... [--repository OWNER/NAME] [--env NAME] [--smoke] [--prompt NAME \| --tests LIST \| --migration-check] [--max-age-days DAYS] [--json]` | `benchmark.json`, `GITHUB_REPOSITORY`, a default run, 30 days | Decide offline whether a fresh, passing GitHub Actions record from this repository ran the same selection flags, as many times per prompt as the config asks, and matches the current contract, routes and prompts under them. Exit 0 pass, 1 blocked, 3 cannot decide, including when no repository is known or `--repository` contradicts `GITHUB_REPOSITORY`. It never fetches artifacts, loads credentials, reads the files a record names or contacts a provider. |
| `--output-dir PATH` | `results` | Directory for saved result artifacts. |
| `--no-save` | off | Do not create result artifacts; a run that is stopped prints its result to stdout. It creates no run lock in the result directory, but still exits 2 while another run holds one. Run locks need `fcntl`: where it is missing (Windows), a run exits 2 with a one-line message; use Linux, macOS or WSL. |
| `--json` | off | Print the full result, plan, doctor report, or diff as JSON. |
| `--env NAME` | — | Apply a named configuration overlay. An `env_file` it sets replaces the base one; `--env-file` and `--no-env-file` still override both. |
| `--smoke` | off | Set one repetition, no warmups, and concurrency one. It still makes paid requests; use `--dry-run` first. |
| `--migration-check` | off | Run the three-case `quick-migration-check` response-contract preflight once per selected model. |
| `--audit-source PATH` | — | Statically find literal model IDs in a repository, with no provider request or application-code execution. Models are read by position (config keys with `model` as a word, Python model arguments, assignments and defaults, known SDK calls) and elsewhere by family prefix; see [what the scan reads](../guides/retirements.md#what-the-scan-reads). The text output counts references, unknown, runtime-built and skipped on a `Coverage:` line. Only a model the bundled tables hold is named; any other is shown by file and line (`model: null` in JSON), see [which model names are printed](../guides/retirements.md#which-model-names-are-printed). Pricing findings are advisory. Each ID also gets a retirement verdict from the bundled snapshot of official deprecation pages, with date, provider-stated replacement and a ready `--quick --dry-run` command; `unknown` is not a verdict. An alias of a dated row takes that row's verdict (Anthropic, when all its dated rows agree) or is `alias_unmapped` (an OpenAI alias with dated rows and no row of its own, such as `gpt-4o-search-preview`). For a directory, it reads source files (`.py`, `.js`, `.mjs`, `.cjs`, `.ts`, `.tsx`, `.json`, `.yaml`, `.yml`, `.toml`) outside `.git`, `.venv`, `venv`, `node_modules`, `__pycache__` and `results`: in a Git work tree tracked and unignored ones only; elsewhere, or when the work tree ignores `PATH`, all of them. A file given as `PATH` is read even when Git ignores it. Git runs with repository-configured commands disabled. The text output starts with the decision and the exit code, then groups findings by model ID, retired first, capped at ten models and three locations each; `--all` lists models without a printed name under `name not shown`. An audit that reads no file is `inconclusive` and says why. A selected file that cannot be read, or a folder that cannot be listed, also makes it `inconclusive`, unless a retired model makes it `fail`. Exit 0 unless `--ci`. |
| `--all` | off | With `--audit-source`, print every model and location, including references with unknown pricing and no retirement finding, and every checked call. `--json` is never capped. |
| `--to MODEL` | — | With `--audit-source`, judge every checked call of MODEL's provider against MODEL instead of its own model or the named replacement; see [calls that still break after a swap](../guides/retirements.md#calls-that-still-break-after-a-swap). MODEL needs a behaviour row, which today only Anthropic models have; any other exits 2 and the message lists the choices. A retired or retiring MODEL is accepted, but the report names its status and date and no call is `ok` or `swap_only`. It changes only `call_sites` and `call_summary`, and so what `--fail-on-call-sites` exits on. |
| `--fail-on-call-sites` | off | With `--audit-source --ci`, exit 1 when a call [still breaks after the swap](../guides/retirements.md#calls-that-still-break-after-a-swap). A call that needs review never changes the exit code; the exit line counts them. |
| `--change-plan [REF]` | `HEAD` | Inspect local Git changes against `REF`, including staged and untracked files, for literal model IDs, models built at run time or skipped, and likely contract surfaces. A changed file it cannot read (no permission, a loop) is listed as unreadable and marks the plan incomplete instead of stopping it; so is a non-UTF-8 file with a `--audit-source` source suffix, and a removed submodule. A non-UTF-8 file with another suffix is not counted. It recommends no-spend commands, each with the `--env NAME` you passed; it never loads credentials, contacts a provider, or authorizes paid work. |
| `--contract-check` | off | Run configured accepted/rejected response fixtures, local image-fixture safety checks, and canonical tool-schema linting. It needs `validation_fixtures` (top level or inside a custom prompt) or `tools`; it never loads credentials or contacts a provider. A fixture expected to pass that fails names the rule, the validator's error and the first 80 characters of the response (`reason` with `--json`). |
| `--doctor` | off | Validate configuration, keys, model resolution, redacted credential provenance, and selected-model pricing coverage; no generation. It does not by itself block a benchmark. Reports each selected model's retirement status: a retired model is a failed check (exit 1 even without `--ci`); retiring, stale or an `alias_unmapped` model is a warning. An owner price the bundled snapshot replaces (for example a cached-only rate) is also a warning. |
| `--pricing-check` | off | Report selected direct models and OpenRouter routes with priced, undated, stale, or unknown pricing plus remediation; no generation. It prints the coverage report as JSON. Its `ok` is false for stale or unknown prices. A stale price from the bundled snapshot or your models data file is a warning and exits 0; it exits 1 with `--require-fresh-data`. An unknown price or a stale catalog price exits 1. With `require_current_pricing: true`, the exit follows `enforcement_ok`, which also fails stale and undated prices. |
| `pricing-refresh CONFIG [--write] [--offline] [--provider openrouter] [--max-age-days DAYS] [--json]` | off | Propose or atomically write refreshed OpenRouter catalog prices and return full selected-model coverage; no generation. `--provider` names the catalog to read; `openrouter` is the only choice and the default. A price that a catalog saved earlier is removed when the catalog now lists the model without one; your own prices stay. Aliases in `models` are resolved; `--write` updates the alias definition and keeps the alias names. |
| `--baseline PATH` | — | Compare a completed run with a saved result. With `--json`, embeds `baseline_diff` in one JSON document. Results with different output-contract evidence are incompatible; legacy artifacts without provenance are labelled `unknown`. The file is read and checked before any request or file write; a missing, unreadable or non-result file exits 2. |
| `--ci` | off | Return exit code 1 if a requested baseline/diff regression fails. With `--audit-source`, `--doctor` or `--dry-run`: 1 for a retired model, 3 retiring, or an alias that could not be mapped (`alias_unmapped`); `--audit-source` also exits 3 when a selected file could not be read, a folder could not be listed, or no file was read. A `stale` row (an active model whose row is old) is a warning and exits 0 unless you add `--require-fresh-data`; a stale models data file row over a bundled retired or retiring one, or over an ID the bundle reports as `alias_unmapped`, still exits 3. The `--audit-source --ci` line for exit 0 says no referenced model has a retirement finding in the snapshot, and the line counts the references that have no snapshot row and the runtime-built references, which are not verified and do not change the exit code. |
| `--require-fresh-data` | off | Fail on stale data instead of warning: with `--ci`, a `stale` retirement row exits 3; with `--pricing-check`, a stale bundled or models data file price exits 1. It needs `--pricing-check`, or `--ci` with `--audit-source`, `--doctor` or `--dry-run`; anywhere else it could have no effect (a live run, `--diff`, `migrate --run`), so it exits 2. |
| `--matrix` | off | Print model-by-test quality matrix instead of the normal report. A run without test profiles shows one `prompt` column. |
| `--quick TEXT` | — | Run one ad hoc prompt; requires `--models`. A config given with it supplies only its spend limits. |
| `--init [PATH]` | `benchmark.json` | Create a no-key mock config without overwriting a file. Removed in 3.0.0: use `init`. |
| `init [PATH] [--force]` | `benchmark.json` | Create a mock config, or use `--template provider` with explicit `--provider`, `--model`, `--api-key-env` (the name of the key environment variable, never its value), and optional config-relative `--env-file` reference. The provider starter includes one passing and one failing response fixture, so `--contract-check` works on it at once. For a retired or retiring model, `init` still writes the file and prints a warning with the replacement on stderr. It also warns when an old models data file row replaces a bundled `retired` or `retiring` one. The warning reads the default [models data file](configuration.md#your-own-model-rows) of the directory you run in. `init` refuses to overwrite an existing file unless you pass `--force`; `--force` still refuses a symbolic link. `--write-env-example` (provider template only) also writes `.env.example` next to the config with that variable name and no value, and refuses (exit 2) to replace an existing `.env.example` or to write through a symbolic link at that path, live or dangling, before anything is written. `--provider foundry` is refused with a link to [Microsoft Foundry](../guides/native-providers.md#microsoft-foundry), because every Foundry resource has its own `base_url`. `--provider bedrock` is refused with a link to [Amazon Bedrock](../guides/native-providers.md#amazon-bedrock), because every Bedrock Region has its own `base_url`. Add `--interactive` to collect the config path, provider, model, key-variable name, and optional env reference without prompting for a secret. `--agent-instructions PATH` opt-in writes only the marker-delimited managed block in that file. `--check` requires that flag and exits nonzero when the block is missing or drifted, and prints a command that rewrites it without overwriting your config; it writes nothing. |
| `--models LIST` | — | Comma-separated `provider:model` list for `--quick`. An unprefixed ID is accepted only for recognizable OpenAI IDs; with `--dry-run`, an unsupported provider exits 2. |
| `--diff BASELINE CURRENT` | — | Compare two saved JSON result files; no benchmark run. A stopped (`cancelled`) result is answered with `ok: false`. With `--ci`, exit 1 on a regression or when the current result's own decision is `fail`. Either file missing, unreadable or not a saved result: exit 2, nothing compared. |
| `--replay PATH` | — | Re-run the saved source configuration in a result artifact. `max_requests`, `max_estimated_cost_usd` and `require_current_pricing` are the stricter of the saved ones and those the config at `source_config_path` sets now, with the `--env` or recorded environment; that config is read under the rules below, and a limit of the wrong type or `null`, or a chosen environment that is not an object, exits 2. A route the result masks is restored from the config at its `source_config_path` as that file is now, not as it ran; without that config the command exits 2. A file that is missing, unreadable or not a saved result also exits 2. The replay keeps each model's `adapter`, `response`, `latency_seconds` and `ttft_seconds` from the result's `source_config` (matched by provider and model, narrowed by `name` when several share them, then by `name` alone; none or several matches add nothing), and takes `headers` only from the config at `source_config_path`, never the redacted record: every entry in its `models`, `environments` or `aliases` with the same provider, model and route (base URL, a trailing `/` ignored) must carry the same non-empty headers, with the names the run recorded; otherwise, or without the file, a model replays without headers. With `--env`, the environment's models take their headers from the file the same way, but a masked route in them is not restored: that model fails with `base_url is masked`. A replayed result chooses where your keys go, so an unmasked `base_url` in the replayed models, `environments` (models, aliases, discovery) or `aliases` must be a public provider route or a `base_url` in the config at `source_config_path` (a trailing `/` is ignored), else the command exits 2 before any env file is read or request is sent and names each route in masked form. Without `--trust-result-routes`, `source_config_path` is read only when it is absolute and does not lead elsewhere when followed (symbolic link, `..`); otherwise the config counts as missing, so masked routes are not restored and no `headers` are taken from it. An env file can redirect traffic (for example with a proxy variable), so without the flag the `.env.production` (or the `env_file` that config names; the result's own `env_file` is ignored) beside `source_config_path` is loaded only when that config can be read under these rules, and no env file is taken from the result's own directory; `--env-file` still applies. On Windows a UNC or `\\?\` path (also what a mapped network drive records) is not read without the flag. |
| `--trust-result-routes` | off | With `--replay` only (otherwise exit 2): skip the route check and send keys to the routes the result names, read the config at `source_config_path` however the path is recorded, and load the env file beside it, or beside the result when it records none. The file then is trusted input, like a config. |
| `--changed-since PATH` | — | With discovery, run models absent from a prior catalog JSON: the list `--catalog` prints, or an object with a `models` list, each entry with a `model` name. Any other shape exits 2 with a one-line error. |
| `--catalog` | off | Discover and print selected models; no generation. Each `base_url` prints as scheme and host[:port], as in `--dry-run --json`. |
| `--tests LIST` | — | Comma-separated built-in/custom test selector; `agent-smoke` is the recommended five-check suite. |
| `--profiles LIST` | — | Compatibility alias for `--tests`. Removed in 3.0.0. |
| `--dry-run` | off | Safe preview: print resolved work, cost estimate, and `smoke_eligibility`; no generation. A model is eligible only with compatible catalogue type, adapter evidence, current pricing, and declared request/cost limits. Non-eligible models are listed with a reason and next step; eligibility gates `catalog prepare`, does not block a reviewed bounded run of text models, and a live run refuses the models it lists as refused. Lists retirement verdicts and next commands after eligibility. The plan carries `budget_limits` (`max_requests`, `max_estimated_cost_usd` and `violations`), and the text plan prints `Limits:` and `Limit breach:` lines. A non-interactive dry run that breaks a limit prints the plan, then fails with the message and exit code 2 the live run gives for the same config (a request cap below the possible requests, a cost cap the estimate exceeds or with unknown pricing, or a `require_current_pricing` coverage gap); it writes no approval receipt. The interactive preview only shows the lines. When an owner price is ignored because it lacks `input_cost_per_million` and `output_cost_per_million` together, `pricing_warnings` carries an `owner_price_ignored` entry and the text plan prints it. With `--json`, each `models[].base_url` (and `catalog_candidates[].base_url` for catalog watch) prints only scheme and host[:port]; a path, query, userinfo or `;` parameter prints as `/[REDACTED]`, and an exact public provider route stays. A token in a host name stays visible. A base URL that is not http(s) with a plain host (for example `https://host;tok=1`) prints as `[REDACTED]`. Masking does not change the approval receipt hash, which still covers the unmasked plan; a receipt still reports `mismatch` when the plan changes. |
| `--approval-receipt PATH` | — | With `--dry-run`, write an expiring private local receipt bound to that exact plan. Requires a review note and timezone-qualified expiry; never authorizes paid work. |
| `--replace-approval-receipt` | off | Replace a receipt that already exists at the `--approval-receipt` path; without it an existing receipt is never overwritten. Requires `--approval-receipt`. |
| `--verify-approval-receipt PATH` | — | With `--dry-run`, verify a receipt’s plan hash and expiry. A valid receipt is recorded evidence, not authorization. Text output ends with `Approval receipt: <state> (<reason>)`; exit 0 for `recorded`, 1 for `mismatch`, `expired` or `invalid`, 2 for an unreadable receipt file. |
| `--no-env-file` | off | Do not load an env file. |
| `--env-file PATH` | — | Load this selected env file instead of a config reference or adjacent default. |
| `--stop-on MODE` | — | Stop after `api-error`, `test-fail`, or `any-fail`. |
| `--fail-fast` | off | Compatibility alias for `--stop-on any-fail`. Removed in 3.0.0. |
| `--prompt NAME` | — | Run one named custom prompt from the config. |
| `--interactive` | off | Guided selection and shared plan/fixture preview. Choose preview (default), save config, export plan, edit, or run; execution requires separate confirmation. With `--dry-run`, skip execution/acceptance prompts. |
| `--approve-to PATH` | — | After an interactive saved run, offer passing models for explicit approval into this file. Entries that share a provider and model with another entry of the result are not offered; a `Not offered` line names them, and you add the one you want to the file by hand. |
| `--models-data FILE` | `.llm-preflight/models.json` in the current directory, when present | Price and retirement rows that replace bundled ones for this command; the flag replaces the default file. `--init` and `--diff` read no model rows. An invalid or unreadable file exits 2. See [your own model rows](configuration.md#your-own-model-rows). |

## Compatible combinations

- `--json` works with benchmark results, `--dry-run`, `--doctor`, `--contract-check`, `--diff`,
  `--baseline`, and `--catalog`. With `--baseline`, the comparison is embedded
  as `baseline_diff` in the single JSON result document.
- `--ci` gates `--diff` and `--baseline`; ordinary benchmark failures already
  exit with status 1.
- `--smoke`, `--env`, `--tests`, `--dry-run`, `--json`, `--no-save`, and
  `--stop-on` can be combined with a normal config run.

## Incompatible combinations and requirements

- `--quick` requires `--models` and needs no config file. When you give one, it
  must load, and its `max_requests`, `max_estimated_cost_usd` and
  `require_current_pricing`, including those of the `--env` you select, apply to
  the quick run. Nothing else in it does.
- A config with only `prompts` has no prompt to price or run. Select with
  `--prompt NAME` or `--tests NAME,...`, or set `profiles`; without one,
  `--dry-run` and a run exit 2.
- `--init` cannot be combined with `config` or `--audit-source`.
- `init` is the preferred first-run command. `--init` remains a compatibility alias.
- `--diff` runs alone; it compares its two positional JSON files.
- `--profiles` and `--tests` cannot be combined.
- `--migration-check` cannot be combined with `--profiles`, `--tests`,
  `--prompt`, or `--interactive`.
- `--contract-check` cannot be combined with `--profiles`, `--tests`, or
  `--migration-check`; it may use `--prompt` to check one named custom prompt.
- `--change-plan` requires a configuration rather than `--quick` or `--replay`.
- `--trust-result-routes` requires `--replay`.
- `--approval-receipt` and `--verify-approval-receipt` each require `--dry-run`
  and cannot be combined. Writing also requires `--approval-note` and
  `--approval-expires-at`.
- `--profiles`/`--tests` cannot be combined with `--prompt`.
- `--interactive` cannot be combined with `--catalog`, `--profiles`,
  `--tests`, or `--prompt`.
- `--no-env-file` and `--env-file` are mutually exclusive.
- `--approve-to` requires `--interactive` and cannot be combined with `--no-save`.

With no saved stop rule, omit `--stop-on` to run every selected model. The
interactive menu calls that choice `never` and removes any saved stop rule;
it is not a command-line value.

The interactive flow accepts `q` to cancel and `back` to
revisit a selection; invalid choices can be corrected in place. With `--json`,
menus, prompts and progress go to stderr and stdout contains the final JSON.
The `--approve-to` offer is the exception: it prints to stdout after the JSON.

For configured models, preview and mock execution do not load environment files;
provider discovery may need credentials before selection. Exports never replace
files, remove runtime fields and redact credentials/headers. Save a selected
config beside its source to preserve relative file references. See
[interactive runs](../guides/interactive-runs.md) for the action menu.

## Exit codes and agent decisions

For a completed benchmark, exit code `0` means `decision.state` is `pass`;
`1` means `fail`; and `3` means `inconclusive`. Read the result's
`blocking_warnings` verbatim before proposing paid work or approval. Exit code
`2` remains invalid input or operational setup failure, including a missing,
unreadable or non-result file passed to `--baseline`, `--diff` or `--replay`, a
`--replay` result that names an unlisted route, and `130` remains a
cancelled operation (Ctrl-C, or Ctrl-D in a terminal). A prompt whose input
ends while stdin is not a terminal (CI, a closed or exhausted pipe) exits `2`
and says what to pass instead; piped answers still work. Ctrl-C ends `attest`,
`verify`, `gate`, `report` and `canary` with `Cancelled.` and `130`; `canary`
adds that requests already sent may be billed. A paid run (a benchmark, `canary
run`, `migrate --run`, the `retirement-pr` paid check or `catalog probe`) that
Ctrl-C or
SIGTERM stops while it sends requests saves what finished and exits `130` or
`143`; a result that cannot be saved is printed to stdout and exits `2`, see
[stopped runs](results.md#stopped-and-unsaved-runs). The decision is present in JSON artifacts and MCP
`run_preflight` results; see [Agent decision contract](decision.md).

## Proof of preflight

A required gate check blocks a pull request that changes an LLM contract
until a fresh, passing check of that contract ran in this repository's CI. CI
attests the saved result of a bounded run and uploads the record as an
artifact; the gate checks the downloaded records against the current tree:

```bash
llm-preflight attest results/run.json
llm-preflight verify results/run.preflight.json
llm-preflight gate benchmark.json --repository acme/app --records records/
```

The gate passes only on the newest matching record that is `PASSED`,
consistent, fresh and not superseded, and that carries the identity of the
GitHub Actions run that made its result. It rejects a record tracked by Git
and never passes a local one. A record matches when its contract, routes,
prompts and the request options sent with each prompt equal the current
tree's; a changed prompt or request option blocks with `prompt_changed`. Its
text output gives the reason first, then numbered next steps, then the exit
line; `--json` carries the same `why` and `next` with a `reason_code` and a
verdict per record. Put `CONFIG` before `--records`, which takes every
following path. Only records from the expected repository count: in GitHub
Actions it is `GITHUB_REPOSITORY` on `GITHUB_SERVER_URL`; elsewhere pass
`--repository OWNER/NAME`, or the gate cannot decide (exit 3,
`repository_unknown`), because another repository's record can carry the
same fingerprints; it cannot decide either when `--repository` and
`GITHUB_REPOSITORY` disagree. Give the gate the selection flags the CI run
uses (`--env`, `--smoke`, `--prompt`, `--tests` or `--profiles`,
`--migration-check`): the record must have run exactly that selection, as
many times per prompt as the config asks, so a narrower run, a `--smoke` run
included, cannot stand in for the one the gate requires. `--env-file` only loads credentials and is not a selection. `verify` prints a `Route:` line per checked route with the
model its provider reported answering, and a gate pass names it in its reason;
a route whose responses named no model says so instead of repeating the
configured one. See [Preflight record](results.md#preflight-record) for the
record, verify and gate fields.

## Built-in test packs

Use the names below in `--tests`; they are intentionally named for the decision
they support, not as broad claims about model intelligence.

| Test | Validates |
|---|---|
| `quick-migration-check` | API compatibility, basic response contract, TTFT, and latency. |
| `exact-routing-check` | Exact labels required by a downstream queue or action. |
| `structured-output-check` | JSON shape, required fields, and extracted values. |
| `numeric-instruction-check` | Numeric task correctness and concise instruction following. |
| `concurrency-health-check` | Basic reliability and latency at increasing concurrency. |
| `strict-json-extraction` | Raw JSON extraction with required fields and primitive types. |
| `support-classification` | Short, controlled-label customer support routing. |
| `code-patch-summary` | Concise, structured summaries of a small code change. |
| `source-grounded-quiz` | A small quiz derived only from supplied source material. |
| `refusal-boundary-check` | Privacy-sensitive requests receive a concise, safe boundary. |

`agent-smoke` combines the five agent-focused packs: `strict-json-extraction`,
`support-classification`, `code-patch-summary`, `source-grounded-quiz`, and
`refusal-boundary-check`. `chat-fast`, `classification`,
`structured-extraction`, `reasoning`, and `load` remain accepted as
compatibility aliases for existing configurations.

## Canary: scheduled drift check

`llm-preflight canary run CONFIG --baseline FILE [--approval FILE --ledger FILE --start-ledger] [--tests SELECTOR] [--env-file FILE | --no-env-file] [--output-dir DIR] [--fingerprint-out FILE --replace] [--format text|json|markdown] [--ci]`
runs the frozen config and compares the shape of what came back with an
accepted baseline. `canary accept FINGERPRINT --baseline FILE [--replace]`
writes a fingerprint as the baseline, with the default tolerances written out
so a human can edit them; it sends no request. `canary compare BASELINE CURRENT`
compares two fingerprint files offline.

A fingerprint keeps shape per route and test case, never text: the modal
format (`json_object`, `json_array`, `json_scalar`, `text`, `empty`), the share
of valid and fenced responses (a reply that is JSON as a whole is not fenced,
even with a code fence inside a string), the JSON key paths in at least half the
responses (depth 3, at most 64), the labels of a declared `allowed_values` or
`json_set` (an undeclared value becomes `<undeclared>`), and the p50 latency,
input tokens and output tokens. Per route it records the provider-reported
model and the pass/fail verdict; the verdict is recorded, not compared, because
the valid-output rate already carries it.

A run is `drift` when a field moves past its tolerance, in either direction:
format, key paths and observed model on any change; the set of labels with a
share of 0.34 or more; valid or fenced rate by 0.25; p50 latency by a ratio of
2.0 and 1.0 s; p50 output tokens by 1.5 and 32; p50 input tokens by more than
the larger of 2% and 4 tokens. It is `stable` when every case was compared and
none moved. A case with fewer than 60%
successful requests is not compared and is never drift; the run is then `drift`
only if something else moved, otherwise `inconclusive`. It is also `inconclusive`
when the baseline came from a different validator
version, contract, routes, prompts, selection or repetition count, or when the
run was not allowed to spend: no approval, an approval that no longer matches
or has expired, no ledger, or a month's bound used up.

A route is named `provider/model`. When `models` entries share provider and
model, each is compared on its own as `provider/model (name)`, so reports and
fingerprints show the entry's name, masked and made printable; if two names are
equal once masked, the run exits 2 before any request.

A route that is not `mock` sends requests only with a valid standing approval
and a ledger with room: the approval is verified, against the plan built for
its creation date, before a ledger slot is reserved, and the slot is written
before the first request. A missing ledger is created only by `--start-ledger`.
A `--fingerprint-out` path that cannot be written is refused (exit 2) before any
request.
A locked result folder or a failing contract fixture is reported (exit 2) before
the ledger is read, so neither uses up one of the month's runs. Approval and
baseline refusals still come first, as `inconclusive`.
A config whose routes are all `mock` needs neither. When `--baseline` does not
exist, the run is a seeding run: it needs `--fingerprint-out`, reports
`inconclusive` and leaves you to review the fingerprint and `canary accept` it.

Exit codes: `canary compare` exits 0 stable, 1 drift, 3 inconclusive. `canary
run` exits 0 unless `--ci` is set, then the same; both exit 2 on a usage error
or an unreadable file. Reports (text, JSON, markdown) carry the changed field,
its baseline and current value and the tolerance, plus the run-day
`pricing_coverage` and `retirements` status as information, never as drift.
Text and markdown reports show that status as readable lines, for example
`run-day pricing: 1 priced, 0 undated, 0 stale, 0 unknown, 0 exempt` and `run-day retirements anthropic/claude-fable-5: active`;
`--format json` keeps the full objects.
They hold no response or prompt text. Saved results follow `save_responses`.

## Standing approval for scheduled runs

`llm-preflight canary approve CONFIG --approval FILE --period-ceiling-usd USD --period-max-requests N --note TEXT --expires-at TIMESTAMP [--tests SELECTOR] [--replace]`
prints the no-spend plan for the config and writes a standing approval to
`FILE`. It sends no request and loads no env file. `--tests` names the test
profiles the scheduled run selects, so the approval covers that selection. An
existing file is replaced only with `--replace`.

The approval records a monthly bound (UTC calendar month): at most
`--period-ceiling-usd` and `--period-max-requests`, and so at most
`period_max_runs` runs, the lower of the ceiling divided by one run's
`maximum_estimated_cost_usd` and the period requests divided by one run's
`possible_requests`, rounded down. Each run is counted at that retry-expanded
worst case, not its actual cost. `approve` exits 2 and writes nothing when the
plan has no maximum estimated cost, when the bounds do not fit one run, when
the plan breaks a configured limit, or when `--expires-at` is not in the
future or is more than 12 months away.

The approval is bound to the plan hash, `contract_sha256`, `routes_sha256` and
`selection_sha256` of the config. Any change to them, or to the per-run bounds,
voids it. The plan is built for the UTC date the approval was created, so a
retirement date passing does not void it, while a change to prices, models,
requests or tests does. Review dates are not part of the
[plan hash](../automation/change-plans.md#what-the-plan-hash-covers), so a data
refresh that only moves them does not void it either. `--tests` names are
compared in their canonical order and spelling. It records human review and has `authorizes_paid_run: false`. A
standing approval and a `--approval-receipt` receipt are different kinds
(`llm-preflight-standing-approval` and `llm-preflight-approval-receipt`);
neither verifies as the other. See [pricing and safety](../guides/pricing-and-safety.md#standing-approval-and-monthly-ledger).

## Model lifecycle commands

Use the catalogue lifecycle below for all new work. It keeps discovery, the
temporary candidate plan, benchmark execution, and permanent approval separate.

| Command | Purpose |
|---|---|
| `catalog init [DIRECTORY] [--providers LIST] [--replace]` | Create a private local workspace with `watch.json`, `approved.json`, `.env.production`, and `results/`. In a new directory, or one that holds only workspace files and no `.gitignore`, a `.gitignore` containing `*` keeps the whole workspace out of git; an existing `.gitignore` in such a directory is left unchanged, so check that it covers the workspace. In a directory that already holds other files (for example `catalog init .` in a project), the `.gitignore` names only the workspace files and your own files stay visible to git; there an existing `.gitignore` is appended to, never replaced. The files are created mode 0600 and a new directory 0700; an existing key file is left as it is, and when a neighbouring `.env.production` exists the workspace key file links to it and keeps its mode. It refuses (exit 2) a symbolic link at `watch.json`, a dangling link at `approved.json`, and a symbolic link at `.gitignore` (live or dangling, in any directory), before any write, instead of writing through it. Without `--providers`, it asks once and Enter means all supported providers (`openai`, `anthropic`, `gemini`, `xai`, `openrouter`, `deepseek`, `qwen`, `typesafe`, `moonshot`, `minimax`, `mistral`, `meta`, `cohere`; not `zai`, `foundry` or `bedrock`). For an existing workspace, it asks before rewriting only `watch.json`; `--replace` is the scripted equivalent and preserves approvals, keys, and results. Without a terminal, pass `--providers` (and `--replace` for an existing workspace): a question that gets no answer exits 2. |
| `catalog refresh WATCH_CONFIG` | Fetch provider metadata, classify catalogue entries, update the local snapshot, and report per-model `smoke_eligibility`. It makes no generation requests. `--json`, `--snapshot PATH`, `--env-file PATH` and `--no-env-file` are also accepted. With `--write-config PATH --against APPROVED` it writes a benchmark config for newly discovered models (`--replace` overwrites an existing one). `--all-unapproved` writes every smoke-eligible unapproved model, and `--select-candidates` asks you on stdin to choose a small text-generation candidate set first. Both apply only together with `--write-config` and are silently ignored without it. |
| `catalog prepare WATCH_CONFIG --against APPROVED --output CANDIDATES` | Group unapproved `text-ready` candidates by provider, require an explicit model selection, then write a temporary benchmark plan containing every model in `APPROVED`, as written there, followed by the selected smoke-eligible candidates. A run of that plan calls the approved models too, and they count toward the watch config's `max_requests` and `max_estimated_cost_usd`. With no eligible candidate, no plan is written. `text-candidate` models first use `catalog probe`; non-text, unpriced, unbounded, or unproven rows remain visible in refresh eligibility output. Use `--replace` only when deliberately rebuilding that plan. |
| `catalog probe WATCH_CONFIG [--models LIST] [--ledger PATH] [--no-env-file \| --env-file PATH]` | Review `text-candidate` models, then make one explicitly confirmed, provider-native minimal request per selection. It uses the same explicit environment-file controls as benchmark runs. The config's `max_requests`, `max_estimated_cost_usd` and `require_current_pricing` apply, checked before any request. Outcomes are saved locally in `.llm-preflight/capabilities.json` next to the watch config, or at `--ledger PATH`; the ledger never stores response text or keys. The run also saves a result in `results/` beside the config, as a [paid run](results.md#stopped-and-unsaved-runs). That result carries `capability_probe` and is always `inconclusive`, so `models approve` refuses it. A ledger that cannot be written is refused (exit 2) before any request; if a later ledger write fails, the other probes still run and the command exits 2, naming the saved result. A model that cannot be called, such as `openai_compatible` without `base_url`, stops the command with exit 2; replies already received stay in the partial file. Saving a result sets a ledger directory named `.llm-preflight` to mode 0700, also when it already existed; another existing `--ledger PATH` parent keeps its mode. A symbolic link at the ledger path is refused (exit 2) before the confirmation prompt and before any request. A damaged ledger file stops the command (exit 2) before any request. |
| `catalog test WATCH_CONFIG --approved APPROVED --output CONFIG` | Write a runnable benchmark plan for permanent approved models, using the test settings in the watch config. |
| `CANDIDATES --interactive --approve-to APPROVED` | Run the single interactive benchmark flow, then offer passing models for approval. |
| `models approve PROVIDER:MODEL --from RESULT --approved APPROVED` | Explicitly approve one passing model from a saved result, optionally with `--note TEXT`. `adapter`, `api_key_env`, `api_version`, `max_tokens_parameter`, `supports_temperature` and prices come from the entry with the same provider and model in the result's `source_config`. The prices are those the entry holds: yours, and bundled or catalog prices that `catalog` commands or `pricing-refresh --write` put there. A later run replaces a copied bundled price with the installed bundled row when there is one, but does not read a copied catalog price from the catalog again. Prices from a models data file are not copied; the next run reads them again. Add these by hand: `headers`, which a result holds only masked, and, for a model that `discovery` found, any setting such as `api_key_env` or `api_version` that you set on the discovery source. A route the result masks is restored from its `source_config_path` config; without it the command exits 2 and writes nothing. A provider and model that the result holds more than once (entries that differ in `name`) also exits 2 with one `error:` line naming each entry, before the approved file is read; add the entry you want to the approved config by hand. |
| `draft-contract PATH [--target FILE[:NAME]] [--responses PATH] [--output CONFIG [--replace]] [--json]` | Read the Python models or a JSON Schema file under `PATH` (a directory, or one file) and print a draft output contract: a `validation` with a `json_schema`, pass and fail `validation_fixtures`, and a local `mock` model, using only existing config keys. The code is read with `ast` and never imported or run, and no provider is called. The model is found from LLM call sites, or named with `--target`; none or several exit 1 with the candidates listed. `--target` also takes a JSON Schema file relative to `PATH` (no `:NAME`): the keywords the output-schema subset enforces are written, every other constraint keyword is listed under `not_inferred` with its `file:line` (annotations such as `title`, `description` and `default` are not), and nothing is fetched or resolved (`$ref` is not followed). `--responses PATH` is a file or folder of recorded model responses: each file is one response (a `.jsonl` file is one per line), at most 20 are read, and one that satisfies the drafted schema becomes a pass fixture with `origin: responses`, while one that fails it is listed under `conflicts` and not used; symlinks inside a folder, hidden files, files over 1 MiB and anything that looks like a secret are skipped, and listed under `files.skipped` when a draft is produced. Without `--output` nothing is written. `--output` writes the config only when a draft was produced, refuses an existing file unless `--replace` is given, and refuses a symlink; `--replace` without `--output` is a usage error. Every rule in the report carries its `file:line`; what cannot be expressed is listed under `not_inferred`, never guessed. `--json` keys: `schema_version`, `ok`, `review_required` (always `true`), `target`, `candidates`, `consumer`, `rules`, `not_inferred`, `fixtures`, `conflicts`, `files`, `todo`, `config`, `written`, `next_commands`. Exit 0 a draft was produced, 1 nothing could be inferred or the model is ambiguous, 2 a usage error, an unreadable path or a refused `--output`. See [Draft an output contract](../guides/draft-contract.md). |
| `migrate CONFIG [--output PATH [--replace]] [--run] [--verify-approval-receipt PATH] [--output-dir DIR] [--env-file PATH \| --no-env-file] [--models-data FILE] [--ci [--require-fresh-data]] [--source PATH] [--json]` | Report, for each explicit `models` entry, whether the bundled retirement row names a provider replacement. No provider is called without `--run` and `discovery` is ignored with a warning. Without `--output` no file is written. With `--output`, which must be in the config's directory and cannot be the source config, the replacement rows are written as a candidate config (one row per replacement; a new row copies only `provider`, public `base_url`, `api_key_env` and `api_version`; a replacement already in your config is written as your own row, with its prices, unless it sets `headers` or a custom `base_url`, so only a public `base_url` is ever written or printed; smoke settings are included; an existing file needs `--replace`) and the report adds the dry-run `plan`, `approval` (state `missing`) and the commands to record a receipt and run the smoke. With `--run`, which needs `--output` pointing at the candidate already written, `migrate` runs the bounded smoke once, only if all hold: the candidate re-derived now equals the file on disk; the plan is rebuilt from that file the way `--dry-run` loads it; the receipt named by `--verify-approval-receipt` verifies as `recorded` with `bounds` equal to the plan's; `maximum_estimated_cost_usd` is not null; the budget check passes. Otherwise no env file is loaded and no provider is called. `--run` is the authorizing act: the receipt is a required precondition only and still has `authorizes_paid_run: false`. `--verify-approval-receipt` without `--run` only reports `approval.state` (`missing`, `recorded`, `expired`, `mismatch`, `invalid`, `candidate_changed` or `unbounded`); a missing or unreadable receipt is reported, not raised. After a smoke the report adds `smoke` and `paid_requests_made`, and the run's decision replaces the decision of each row whose replacement was written on the same route; a row that kept its own route (custom `base_url` or `headers`) keeps its decision. `--run` exits 1 for `fail`, 3 for `inconclusive`, including one caused by a stale row. `--env-file`, `--no-env-file` and `--output-dir` apply to `--run` only; `--replace` cannot be combined with `--run`. Once the receipt verifies as `recorded`, a budget excess or a config with only `prompts` stops with exit 2 and no report (nothing is printed under `--json`); the latter says `select a custom prompt before running the benchmark`. Without a recorded receipt the report is printed as usual. A config value of the wrong type also exits 2 with no report. `paid_requests_made` counts provider attempts sent, retries included, including a request the provider rejected with 401 or 403, and not a request that stopped for a missing API key. After a smoke, `next_steps` no longer offer the record or run commands: a `pass` says that adopting the replacement is your step, while `fail` or `inconclusive` give the reason and the saved result and say not to adopt it. The smoke writes only its result files and a run lock in the output directory. A candidate file that is absent or differs from the derived one reports `candidate_changed` and `next_steps` give the rewrite command (`migrate CONFIG --output PATH --replace`) instead. Per model the `outcome` is `candidate`, `replacement_in_config`, `no_named_replacement`, `replacement_unusable` (the replacement is itself retired or retiring; the chain is not followed), `alias_unmapped` (the ID is an alias without a safe mapping to one snapshot row), `snapshot_stale`, `route_base_url` (the row sets a custom `base_url`), `route_headers` (the row sets `headers`; add the replacement by hand) or `not_affected`. A replacement with status `unknown` is reported as `unknown`, never active. The decision is the worst row decision. Exit 0 unless `--ci`: then 1 for `fail`, 3 for `inconclusive`, except that a `stale` row on an active model only warns unless you add `--require-fresh-data` (which needs `--ci` and no `--run`; a stale models data file row over a bundled retired or retiring one, or over an ID the bundle reports as `alias_unmapped`, exits 3 without it); 2 for a usage or config error. Secret-shaped text is redacted; with `--output`, a redaction that would replace a non-string value (for example a schema property named `token`) is a config error naming the path, and without `--output` it is a warning and no candidate. Control characters in names are escaped. `--json` keys: `schema_version`, `kind`, `decision`, `models`, `candidate_config`, `plan`, `approval`, `smoke`, `paid_requests_made`, `warnings`, `next_steps`, `call_sites`, `call_sites_scan`. `call_sites` lists the [calls that may need more than the new ID](../guides/retirements.md#calls-that-still-break-after-a-swap) among those whose literal model is one `migrate` replaces (`candidate` or `replacement_in_config`), as `--audit-source` reports them; calls whose model cannot be read and Python files that do not parse are not in it and are counted in `warnings`. Without a scan, text output says so. It scans `--source PATH`, or else the current directory when that is in a Git work tree; otherwise it is `null` and `next_steps` says how to get it. Only Anthropic Messages calls in Python are checked: `warnings` counts the references to a replaced model that no listed call covers (the migrated config is not counted), and text output names the scanned path and the files read, as `call_sites_scan` does (`path`, `files_scanned`). With no file read, `call_sites` is `null`, not empty. It never changes the decision or the exit code. With `--run` or `--verify-approval-receipt` nothing is scanned, `call_sites` is `null` and `--source` exits 2. |
| `retirement-pr --body PATH [--config PATH] [--source DIR] [--approve-comment FILE --approver LOGIN --approval-url URL] [--output-dir DIR] [--env-file PATH \| --no-env-file] [--allow-dirty] [--json]` | Replace the literal retiring model IDs that `--audit-source` finds under `--source` (default `.`) with the replacement the bundled row names, and write the pull request body to `--body`. Only the exact text the audit read the ID from is replaced (quoted, or a bare YAML value), an ID that merely contains it or is written as several joined strings is not, and a prefix such as `openai/` is kept. An ID used as a dictionary key, in a comparison or as a lookup is not replaced (`reason: not_used_as_model`); see [the guide](../guides/retirement-fix-pr.md#what-the-pull-request-shows). A reference is skipped, with a reason in `skipped`, when its row is stale, has no named replacement or a replacement that is itself retired or retiring, is under `.github/workflows/`, is inside a git submodule (`reason: submodule`; change it in that submodule's repository), or is the candidate file `retirement-candidate.json` written beside `--config`; a `--config` line is left alone when its replacement is already in the config. The rows it names are found by the literal ID, whatever their provider: under `models`, `aliases` and `environments.<name>.models`. A line is also left alone, with `reason: contract_row_has_overrides`, when one of those rows has keys beyond `provider`, `base_url`, `api_key_env` and `api_version` (overrides, prices), which the tested candidate would not carry, and with `reason: contract_row_not_covered` when the smoke does not test one of them: a row with no ID match, another provider than the one smoked, no `provider` (it counts as `openai_compatible`), or a custom `base_url`. The verdict is then `inconclusive`, with no approval line, until you change that row by hand. In every other file that holds JSON, a row naming the ID that has such keys is left alone with `reason: config_row_has_overrides`, which never makes the verdict `inconclusive` by itself, because the replacement would keep the old model's prices. llm-preflight's own records are skipped too (`reason: llm_preflight_record`): a JSON file with `approvals`, `*.preflight.json` and anything under `.llm-preflight/`. A path that is a symbolic link to another file, or reached through one, is skipped with `reason: symlinked_file`; the file it points to is edited under its own path when the scan reads it (a source suffix, not under a skipped directory, not git-ignored); otherwise change it by hand. Without `--approve-comment` no provider is called, the tree is edited, and the candidate and plan are built from `--config` (the contract, read before the edit) the way `migrate --output` builds them. The verdict is `inconclusive` with a reason until the paid check runs: with no `--config`, a config with only `prompts`, an unbounded plan, or an ID the contract does not cover, the body says so and offers no approval line; otherwise the body prints one line, `/llm-preflight approve requests=N max-usd=X plan=<8 hex>`. With `--approve-comment FILE`, `--approver` and `--approval-url` (an `https` URL), the tree is not edited except that `retirement-candidate.json` beside `--config` is rewritten; the file must hold exactly that line, whose `plan` is the first 8 hex of the plan rebuilt now and whose `requests` and `max-usd` are at least the plan's `possible_requests` and `maximum_estimated_cost_usd`. Anything else (extra text, another plan, lower bounds, an unbounded plan) is refused with exit 2 and no request. A valid line writes a 15-minute approval receipt in a private temporary directory, removed afterwards, and runs the same bounded smoke as `migrate --run` once; the verdict is the smoke's `pass`, `fail` or `inconclusive`, and the exit code is 0, 1 or 3. The command never checks who wrote the comment: the caller must accept it only from a repository owner, member or collaborator. It never merges or pushes. With nothing to replace it writes no body and reports `decision: none`. Before it edits, it exits 2 and writes nothing when a tracked file under `--source` has uncommitted changes, when a file it would edit is not tracked by that repository (untracked, ignored, or inside a nested repository) or is marked `skip-worktree` or `assume-unchanged` (even if unchanged, because Git hides edits to it), or when `--source` is in a Git repository that Git cannot compare with `HEAD` (for example one without a commit). `--allow-dirty` edits anyway; it cannot be combined with `--approve-comment`. A Git LFS file whose content matches the hash and size in its committed pointer is not a change. Outside Git there is no such check. Submodule changes and other untracked files are ignored. A `--body` path that cannot be written is refused (exit 2) before any edit or request. `--env-file`, `--no-env-file` and `--output-dir` (default `results`) apply to `--approve-comment` only. `--json` keys: `schema_version`, `kind`, `decision`, `reason`, `stage` (`prepared`, `run` or `refused`), `swaps`, `skipped`, `plan`, `approval_line`, `approval`, `pr` (`branch`, `title`, `draft`; null when `decision` is `none`), `paid_requests_made`, `tested_ref`, `warnings`, `call_sites` (the checked calls under `--source` that use a model swapped in their own file), `call_sites_note` (how many swapped references no listed call covers, the `--config` file aside, how many calls of a swapped provider have a model that cannot be read and how many files were not read, or null; the body prints it). The body names those that still break in a table of at most 25 rows above the replacements and counts those that need review; neither changes the verdict, the draft state, the approval line or the edits. Exit 2 for a usage or config error. |
| `models remove PROVIDER:MODEL --approved APPROVED` | Confirm and remove a permanent model while recording a removal timestamp and optional `--note TEXT`. |

Example:

```bash
llm-preflight catalog init
llm-preflight catalog refresh benchmarks/watch.json
# Run only when a selected text model is labelled "Needs one probe".
llm-preflight catalog probe benchmarks/watch.json
llm-preflight catalog prepare benchmarks/watch.json \
  --against benchmarks/approved.json \
  --output benchmarks/candidates.json
llm-preflight benchmarks/candidates.json --interactive \
  --approve-to benchmarks/approved.json
```

`watch-new` and `approve-model` are compatibility aliases for existing scripts, [removed in 3.0.0](#removed-in-300). `--write-config` requires `--against APPROVED`. `watch-new` takes the same `--write-config`, `--replace`, `--all-unapproved` and `--select-candidates` flags as `catalog refresh`.
They are not the recommended workflow. See
[Model watch and approval](../guides/model-catalog.md) for the complete tutorial.

## Removed in 3.0.0

### Removed flags of `catalog refresh`

`catalog refresh` (and `watch-new`) now only reads provider metadata. A flag
below exits 2 before anything is read, and the error line names the commands to
run instead. `catalog prepare` asks you to pick the models: run it in a
terminal, or pipe its two answers (providers, then models):

```bash
printf 'all\nall\n' | llm-preflight catalog prepare WATCH_CONFIG \
  --against APPROVED --output CANDIDATES
```

`catalog prepare` takes no `--env-file` or `--no-env-file`. To give it another
key file, set `env_file` in the watch config (a path inside that config's
directory) or export the variables. The run of the plan still takes both flags.

| Removed | Use instead |
|---|---|
| `catalog refresh --test`, `--smoke`, `--tests`, `--dry-run`, `--no-save`, `--output-dir` | `catalog prepare WATCH_CONFIG --against APPROVED --output CANDIDATES`, then `llm-preflight CANDIDATES` with the same flag |
| `catalog refresh --interactive` | `catalog prepare`, then `llm-preflight CANDIDATES --interactive --approve-to APPROVED` |

### Names that still work until removal

Each use also prints a `notice:` line on standard error that says what to use
instead.

| Removed | Use instead |
|---|---|
| `watch-new` | `catalog refresh` |
| `approve-model` | `models approve` |
| `--init [PATH]` | `init [PATH]` |
| `--fail-fast` | `--stop-on any-fail` |
| `--profiles` (also on `gate`) | `--tests` |
