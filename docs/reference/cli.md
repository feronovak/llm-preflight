# CLI reference

**Last reviewed:** 2026-12-26

From **2.22.2**, the terminal/Markdown summary labels mocks, excludes them from provider
rankings, withholds cost/value recommendations when evidence warnings block
a conclusion, and calls monetary figures estimates. A complete passing
candidate can still be compared when another candidate fails its tests.
Machine decision schemas and benchmark exit codes are unchanged.

Run `llm-preflight --help` for the installed version. The options below match this
version. A normal benchmark takes `config`, a benchmark JSON path. Standalone
commands such as `init`, `migrate`, `draft-contract`, `mcp`, `report`, `attest`, `verify` and
`gate`, plus `--audit-source`, `--quick`, `--diff` and `--replay`, have their own
inputs; see their `--help`.

`llm-preflight` is the primary command. From a source checkout, use
`python3 -m llm_preflight`. Use `--help` for the installed command surface and
`--version` to print the installed release.

## Subcommands

`llm-preflight --help` lists the subcommands, and each subcommand answers `--help`
with its own usage, including `report`, `gate` and `mcp`. A usage or config error prints one `error:` line to stderr, not the full usage
block, and exits 2; a usage error, or a benchmark command's config error, adds a
`run <command> --help for usage` line. The argument errors of `mcp` keep the MCP server's own full usage and print no hint. A bare `--change-plan` takes the next word as its `REF`, so a config path after
it is read as the `REF`; put the config first or write `--change-plan=REF`.

When the terminal's encoding cannot print a character, it is written as a JSON
escape (`\u2022`), so printed JSON still parses to the same values. HTML from
`report` is the exception: it uses HTML character references.

An unknown or wrong-typed setting in a config is an error of the same kind and
names the setting; see [strict settings](configuration-schema.md#strict-settings).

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
```

The HTML is self-contained and opens offline. Every report format accepts only
schema-version-1 results and omits prompt/response content, local paths, and
identifying run metadata.

Unsupported output-schema keywords stop validation
before requests. Missing usage or unobserved retry usage keeps billable cost
incomplete and the decision inconclusive. Reports and comparisons flag legacy
artifacts without coverage; they do not convert missing cost into zero or
claim savings. Strict pricing freshness checks every source description.

| Option | Default | Purpose |
|---|---:|---|
| `mcp --workspace PATH` | required | Start the local [MCP server](../automation/mcp.md) on stdio, the same server as `llm-preflight-mcp`. `PATH` must be an existing directory, else exit 2. `mcp` starts the server only when `--workspace` follows it; otherwise it is read as a config file named `mcp`. It is the command the MCP Registry manifest derives, `uvx llm-preflight==VERSION mcp --workspace PATH`. It also takes the repeatable `--allow-host HOST` and `--allow-key-env NAME` ([where keys may go](../automation/mcp.md#where-keys-may-go)). No provider request. |
| `report RESULT [--format html\|markdown] [--output PATH]` | HTML to stdout | Render saved schema-version-1 evidence offline; this command runs no benchmark. HTML on standard output is ASCII: other characters are written as HTML character references, while `--output` writes UTF-8. An `--output` that names the result file is refused (exit 2). `--output` refuses (exit 2) a symbolic link at PATH, live or dangling, before anything is written. |
| `attest RESULT [--config PATH] [--output PATH] [--force] [--json]` | `RESULT` with `.preflight.json` | Write an in-toto record that this result's check ran, with its decision copied, never upgraded. It refuses a result without schema-version-1 provenance and never replaces a record without `--force`. A record over the 1 MiB (1,048,576 bytes) that `verify` and `gate` read is refused (exit 2) with its size: nothing is written and an existing `--output` is left unchanged. With `--force` it replaces only an existing preflight record: any other file, an empty or damaged one included, is refused (exit 2) and left unchanged, so delete it or choose another path. An `--output` that is the result itself, the benchmark config (given with `--config` or recorded in the result), a prompt file, image file or `env_file` that config names in any environment, or the `.env.production` beside it that a run reads by default when the config has no top-level `env_file`, is refused (exit 2) even with it. `--config` defaults to the result's recorded `source_config_path`; a result that records none, as after `--replay` or `--quick`, cannot be attested without it (exit 2): run the config itself and attest that result. That config is compared the same way only when it, or a prompt file or image it names, changed since the run (a result without `source_config_sha256` is not compared). A config given with `--config` is refused (exit 2) unless its contract, prompts and routes are the ones the result ran (for a `discovery` config, routes are not compared; each model it lists must be among the recorded ones). The record carries the GitHub Actions run identity the result recorded when it ran, only when `attest` runs in that same run; otherwise its origin is `local` and `attest` prints why (`origin_reason` in `--json`). No provider request. |
| `verify RECORD [--max-age-days DAYS] [--json]` | 30 days | Report a record's integrity and freshness separately, with this verifier's retirement-snapshot date. Exit 0 intact and fresh, 1 integrity broken, 3 intact but stale or superseded. Signatures are not checked here; use `gh attestation verify`. |
| `gate [CONFIG] --records PATH... [--repository OWNER/NAME] [--env NAME] [--smoke] [--prompt NAME \| --tests LIST \| --migration-check] [--max-age-days DAYS] [--json]` | `benchmark.json`, `GITHUB_REPOSITORY`, a default run, 30 days | Decide offline whether a fresh, passing GitHub Actions record from this repository ran the same selection flags, as many times per prompt as the config asks, and matches the current contract, routes and prompts under them. Exit 0 pass, 1 blocked, 3 cannot decide, including when no repository is known or `--repository` contradicts `GITHUB_REPOSITORY`. A `--tests` value that names no test exits 2, and so does an empty `--env` or `--prompt` value. It never fetches artifacts, loads credentials, reads the files a record names or contacts a provider. |
| `--output-dir PATH` | `results` | Directory for saved result artifacts. |
| `--no-save` | off | Do not create result artifacts; a run that is stopped prints its result to stdout. It creates no run lock in the result directory, but still exits 2 while another run holds one. Run locks need `fcntl`: where it is missing (Windows), a run exits 2 with a one-line message; use Linux, macOS or WSL. |
| `--json` | off | Print the full result, plan, doctor report, or diff as JSON. |
| `--env NAME` | — | Apply a named configuration overlay. An `env_file` it sets replaces the base one; `--env-file` and `--no-env-file` still override both. An empty value exits 2 before any request, in every mode of the main command and on `gate`. |
| `--smoke` | off | Set one repetition, no warmups, and concurrency one. It still makes paid requests; use `--dry-run` first. |
| `--migration-check` | off | Run the three-case `quick-migration-check` response-contract preflight once per selected model. |
| `--audit-source PATH` | — | Statically find literal model IDs in a repository, with no provider request or application-code execution. Models are read by position (config keys with `model` as a word, Python model arguments, assignments and defaults, known SDK calls) and elsewhere as a bundled ID or a known family name; see [what the scan reads](../guides/retirements.md#what-the-scan-reads). The text output counts references, unknown, runtime-built and skipped on a `Coverage:` line. Only a model the bundled tables hold is named; any other is shown by file and line (`model: null` in JSON), see [which model names are printed](../guides/retirements.md#which-model-names-are-printed). Pricing findings are advisory. Each ID also gets a retirement verdict from the bundled snapshot of official deprecation pages, with date, provider-stated replacement and a ready `--quick --dry-run` command; `unknown` is not a verdict. An alias of a dated row takes that row's verdict (Anthropic, when all its dated rows agree) or is `alias_unmapped` (an OpenAI alias with dated rows and no row of its own, such as `gpt-4o-search-preview`). For a directory, it reads source files (`.py`, `.js`, `.mjs`, `.cjs`, `.ts`, `.tsx`, `.json`, `.yaml`, `.yml`, `.toml`) and env templates (`.env.example`, `.env.sample`, `.env.template`, `.env.dist`) outside `.git`, `.venv`, `venv`, `node_modules`, `__pycache__` and `results`: in a Git work tree tracked and unignored ones only; elsewhere, or when the work tree ignores `PATH`, all of them. A file given as `PATH` is read even when Git ignores it. Git runs with repository-configured commands disabled. The text output starts with the decision and the exit code, then groups findings by model ID, retired first, capped at ten models and three locations each; `--all` lists models without a printed name under `name not shown`. An audit that reads no file is `inconclusive` and says why. A selected file that cannot be read, or a folder that cannot be listed, also makes it `inconclusive`, unless a retired model makes it `fail`. Exit 0 unless `--ci`. |
| `--all` | off | With `--audit-source`, print every model and location, including references with unknown pricing and no retirement finding, and every checked call. `--json` is never capped. |
| `--to MODEL` | — | With `--audit-source`, judge every checked call of MODEL's provider against MODEL instead of its own model or the named replacement; see [calls that still break after a swap](../guides/retirements.md#calls-that-still-break-after-a-swap). MODEL needs a behaviour row, which today only Anthropic models have; any other exits 2 and the message lists the choices. A retired or retiring MODEL is accepted, but the report names its status and date and no call is `ok` or `swap_only`. It changes only `call_sites` and `call_summary`, and so what `--fail-on-call-sites` exits on. |
| `--fail-on-call-sites` | off | With `--audit-source --ci`, exit 1 when a call [still breaks after the swap](../guides/retirements.md#calls-that-still-break-after-a-swap). A call that needs review never changes the exit code; the exit line counts them. A break the bundled data reports also exits 1 when a models data file found by default cleared it; `--models-data` lets the file decide. |
| `--change-plan [REF]` | `HEAD` | Inspect local Git changes against `REF`, including staged and untracked files, for literal model IDs, models built at run time or skipped, and likely contract surfaces. A changed file it cannot read (no permission, a loop) is listed as unreadable and marks the plan incomplete instead of stopping it; so is a non-UTF-8 file where `--audit-source` would read it, and a removed submodule. Other non-UTF-8 files do not count as unreadable. For deleted files in that group, the plan still scans the old text from Git. It recommends no-spend commands, each with the `--env NAME` you passed; it never loads credentials, contacts a provider, or authorizes paid work. |
| `--contract-check` | off | Run configured accepted/rejected response fixtures, local image-fixture safety checks, and canonical tool-schema linting. It needs `validation_fixtures` (top level or inside a custom prompt) or `tools`; it never loads credentials or contacts a provider. A fixture expected to pass that fails names the rule, the validator's error and the first 80 characters of the response (`reason` with `--json`). |
| `--doctor` | off | Validate configuration, keys, model resolution, redacted credential provenance, and selected-model pricing coverage; no generation. It does not by itself block a benchmark. Reports each selected model's retirement status: a retired model is a failed check (exit 1 even without `--ci`), and so is an unsupported provider name (allowed with `adapter: openai_responses`), a model with no `base_url` whose provider has no default one, or one with an [unusable `base_url`](configuration-schema.md#unusable-base_url); retiring, stale or an `alias_unmapped` model is a warning. An owner price the bundled snapshot replaces (for example a cached-only rate) is also a warning. |
| `--pricing-check` | off | Report selected direct models and OpenRouter routes with priced, undated, stale, or unknown pricing plus remediation; no generation. It prints the coverage report as JSON. Its `ok` is false for stale or unknown prices. A stale price from the bundled snapshot or your models data file is a warning and exits 0; it exits 1 with `--require-fresh-data`. An unknown price or a stale catalog price exits 1. With `require_current_pricing: true`, the exit follows `enforcement_ok`, which also fails stale and undated prices. |
| `pricing-refresh CONFIG [--write] [--offline] [--provider openrouter] [--max-age-days DAYS] [--json]` | off | Propose or atomically write refreshed OpenRouter catalog prices and return full selected-model coverage; no generation. `--provider` names the catalog to read; `openrouter` is the only choice and the default. A price that a catalog saved earlier is removed when the catalog now lists the model without one; your own prices stay: a price labelled `user override`, or one whose `pricing_metadata.source` is missing or is not a catalog or package label and that has an input and output price together or, for a model without a bundled price, `pricing_tiers` pricing every input size ([pricing confidence](../guides/pricing-and-safety.md#pricing-confidence)). Prices by prompt size are saved as `pricing_tiers`, replaced or removed with the rates; a change to them alone is listed too, with `pricing_tiers` `before` and `after` in `--json`. A listed cache-write price above input is saved as `cache_write_input_cost_per_million` (for a `google/gemini-` model, the input price plus the listed one, which is storage alone); where none is, a saved rate below the input price is raised to it. A change to the rate is listed with `before` and `after` too. `--write` leaves a row with incomplete prices of your own as it is on a model priced by the bundle, also when the only one is a cache-write rate, and any row where pricing it would drop or change a price field of yours with no catalog change listed. Aliases in `models` are resolved; `--write` updates the alias definition and keeps the alias names. |
| `--baseline PATH` | — | Compare a completed run with a saved result. With `--json`, embeds `baseline_diff` in one JSON document. Results with different output-contract evidence are incompatible; legacy artifacts without provenance are labelled `unknown`. The file is read and checked before any request or file write; a missing, unreadable or non-result file, or one with a non-finite number in a compared field, exits 2. |
| `--ci` | off | Return exit code 1 if a requested baseline/diff regression fails; `--diff` exits 3 when the current result is only `inconclusive`. With `--audit-source`, `--doctor` or `--dry-run`: 1 for a retired model, 3 retiring, or an alias that could not be mapped (`alias_unmapped`); `--audit-source` also exits 3 when a selected file could not be read, a folder could not be listed, or no file was read. A `stale` row (an active model whose row is old) is a warning and exits 0 unless you add `--require-fresh-data` or the row was reviewed more than 90 days ago, which exits 3; a stale models data file row over an ID the bundle reports as `alias_unmapped` still exits 3. A `.llm-preflight/models.json` found by default cannot clear a bundled retired or retiring model (exit 1 or 3) or an alias the bundle reports as `alias_unmapped` (exit 3, [details](../guides/retirements.md#exit-codes)); nor can it re-date a bundled row reviewed more than 90 days ago (exit 3); a file named with `--models-data` decides. The `--audit-source --ci` line for exit 0 says no referenced model has a retirement finding in the snapshot, and the line counts the references that have no snapshot row and the runtime-built references, which are not verified and do not change the exit code. |
| `--require-fresh-data` | off | Fail on stale data instead of warning: with `--ci`, a `stale` retirement row exits 3 from day 31 (without the flag, from day 91); with `--pricing-check`, a stale bundled or models data file price exits 1. It needs `--pricing-check`, or `--ci` with `--audit-source`, `--doctor` or `--dry-run`; anywhere else it could have no effect (a live run, `--diff`, `migrate --run`), so it exits 2. |
| `--quick TEXT` | — | Run one ad hoc prompt; requires `--models`. A config given with it supplies only its spend limits. |
| `init [PATH] [--force]` | `benchmark.json` | Create a mock config, or use `--template provider` with explicit `--provider`, `--model`, `--api-key-env` (the name of the key environment variable, never its value), and optional config-relative `--env-file` reference. The provider starter includes one passing and one failing response fixture, so `--contract-check` works on it at once. It caps the run at three requests and `$0.05`; where 128 output tokens would put the planned maximum over that cap, `init` writes a lower `request.max_output_tokens`. Where the price of an OpenAI GPT-5.6 or later model (`openai` or `openrouter`) states no cache-write rate, so that the writes it makes unasked would have an unknown cost, `init` sets `prompt_cache_options.mode: "explicit"` in the starter. Where the starter cannot take that setting (`adapter: openai_responses`), `init` still writes the file and warns on stderr that its cost limit refuses it, and what to add. From 2027-01-12 it does the same for a Gemini 4 model whose models data file price states no cache-write rate. For an xAI model that reasons, whose maximum cost is unknown, `init` also writes the file and warns on stderr that its cost limit refuses it: remove `max_estimated_cost_usd` from the starter, or, for `grok-4.3`, set `reasoning_effort: "none"` in `request.provider_options`. For `gpt-5.6-cyber`, `gpt-6-cyber`, `gpt-6.2-cyber`, `gpt-daybreak-blue-latest` and `gpt-daybreak-red-latest` on `openai`, which OpenAI serves only on the Responses API, it also sets `adapter: openai_responses`. A price row in the default [models data file](configuration.md#your-own-model-rows) of the directory you run in counts for this limit. For a retired or retiring model, `init` still writes the file and prints a warning with the replacement on stderr. It also warns when an old models data file row replaces a bundled `retired` or `retiring` one. The warning reads the default [models data file](configuration.md#your-own-model-rows) of the directory you run in. `init` refuses to overwrite an existing file unless you pass `--force`; `--force` still refuses a symbolic link. `--write-env-example` (provider template only) also writes `.env.example` next to the config with that variable name and no value, and refuses (exit 2) to replace an existing `.env.example` or to write through a symbolic link at that path, live or dangling, before anything is written. `--provider foundry` is refused with a link to [Microsoft Foundry](../guides/native-providers.md#microsoft-foundry), because every Foundry resource has its own `base_url`. `--provider bedrock` is refused with a link to [Amazon Bedrock](../guides/native-providers.md#amazon-bedrock), because every Bedrock Region has its own `base_url`. `--agent-instructions PATH` opt-in writes only the marker-delimited managed block in that file. `--check` requires that flag and exits nonzero when the block is missing or drifted, and prints the `--refresh` command (for a `.json` file it says that `--refresh` does not write to it); it writes nothing. `--refresh` requires that flag too, rewrites a drifted block or adds a missing one, keeps the text outside the markers byte for byte, writes the block with the file's first line ending (CRLF or LF, defaulting to LF for new files and existing files without a line ending), and creates, reads and changes no config file. A block whose text is already current is left as it is, whatever its line endings. It exits 2 and writes nothing with `--check`, `--force`, a config path or an option that creates a config, and on a symbolic-link target or a `.json` file. |
| `--models LIST` | — | Comma-separated `provider:model` list for `--quick`. An unprefixed ID is accepted only for recognizable OpenAI IDs; an unsupported provider exits 2 and no model is sent a request. So does `openai_compatible`, which needs a `base_url` that only a config can set. |
| `--diff BASELINE CURRENT` | — | Compare two saved JSON result files; no benchmark run. If either result is stopped (`cancelled`), the comparison returns `ok: false`. With `--ci`, exit 1 for a stopped run, on a regression, when no model is in both results, or when the current result's own decision is `fail`; exit 3 when its decision is `inconclusive` and nothing else is wrong. A `nothing was compared` warning says that no model is in both results. Either file missing, unreadable, not a saved result or holding a non-finite number in a compared field: exit 2, nothing compared. |
| `--replay PATH` | — | Re-run the saved source configuration in a result artifact. A run made with `--tests` replays the same tests in the order they ran, also with `--dry-run`, and they replace the `profiles` of the config or of `--env`. `--tests`, `--prompt` or `--migration-check` on the replay wins over the saved tests; an empty `--prompt` or `--env`, or a `--tests` that names no test, is refused. `--contract-check`, `--doctor`, `--pricing-check` and `--catalog` ignore them. A result saved before 2.22.0 does not record whether its tests came from `--tests` or from `profiles`, so the tests it ran are replayed in both cases. A result that says `--tests` was used but does not name the tests exits 2 before any request, on a run or `--dry-run`: add `--tests`. A saved test that no longer exists exits 2 as an unknown profile. `max_requests`, `max_estimated_cost_usd` and `require_current_pricing` are the stricter of the saved ones and those the config at `source_config_path` sets now, with the `--env` or recorded environment; an `--env` overlay cannot raise a saved limit. That config is read under the rules below, and a limit of the wrong type or `null`, or a chosen environment that is not an object, exits 2. A route the result masks is restored from the config at its `source_config_path` as that file is now, not as it ran; without that config the command exits 2. A file that is missing, unreadable or not a saved result also exits 2. So does a result that holds `[REDACTED]` in place of a prompt, system prompt, request option, validation text or fixture, in every mode: see [results](results.md#replaying-masked-text). The replay keeps each model's `adapter`, `response`, `latency_seconds`, `ttft_seconds`, `api_key_env` (an explicit `null` included), `api_version`, `supports_temperature`, `max_tokens_parameter`, `catalog_type` and `catalog_confidence` from the result's `source_config` (matched by provider and model, narrowed by `name` when several share them). An entry that shares only the `name` lends nothing. A model with no entry of its provider and model, such as one `discovery` found, takes `api_key_env` and `api_version` from the recorded `discovery` sources with its provider and route, and the command exits 2 when those sources disagree on either. Several `models` entries of one provider and model add only the `api_key_env` they agree on; when they disagree on it, the command exits 2. It also exits 2, before any env file is read or request is sent, when a replayed model or discovery source would send a key variable that is not the provider's default on the default route and that no entry of the config at `source_config_path` (models, aliases, discovery, any environment) names for the same provider and route. It takes `headers` only from the config at `source_config_path`, never the redacted record: every entry in its `models`, `environments` or `aliases` with the same provider, model and route (base URL, a trailing `/` ignored) must carry the same non-empty headers, with the names the run recorded; otherwise, or without the file, a model replays without headers. With `--env`, the environment's models take their headers from the file the same way, but a masked route in them is not restored: it refuses the whole run (exit 2, no request is sent), also with `--trust-result-routes`. A replayed result chooses where your keys go, so an unmasked `base_url` in the replayed models, `environments` (models, aliases, discovery) or `aliases` must be a public provider route or a `base_url` in the config at `source_config_path` (a trailing `/` is ignored), else the command exits 2 before any env file is read or request is sent and names each route in masked form. Without `--trust-result-routes`, `source_config_path` is read only when it is absolute and does not lead elsewhere when followed (symbolic link, `..`); otherwise the config counts as missing, so masked routes are not restored and no `headers` are taken from it. An env file can redirect traffic (for example with a proxy variable), so without the flag the `.env.production` (or the `env_file` that config names; the result's own `env_file` is ignored) beside `source_config_path` is loaded only when that config can be read under these rules, and no env file is taken from the result's own directory; `--env-file` still applies. On Windows a UNC or `\\?\` path (also what a mapped network drive records) is not read without the flag. |
| `--trust-result-routes` | off | With `--replay` only (otherwise exit 2): skip the route and key variable checks and send the keys the result names to the routes it names, read the config at `source_config_path` however the path is recorded, and load the env file beside it, or beside the result when it records none. The file then is trusted input, like a config. |
| `--catalog` | off | Discover and print selected models; no generation. Each `base_url` prints as scheme and host[:port], as in `--dry-run --json`. |
| `--tests LIST` | — | Comma-separated built-in/custom test selector; `agent-smoke` is the recommended five-check suite. A value that names no test (empty, or only spaces and commas) exits 2 before any request, in every mode of the main command, also those that run no tests, and on `gate`. |
| `--dry-run` | off | Safe preview: print resolved work and cost estimate; no generation. A model that is not a text model gets a configuration warning, because a live run refuses it. A prompt or selected test that would get [no measured request](configuration-schema.md) exits 2 with the live run's error and no plan. An unsupported provider name exits 2, as in a live run, unless the model sets `adapter: openai_responses`. A model with no `base_url` whose provider has no default one also exits 2, and so does one with an [unusable `base_url`](configuration-schema.md#unusable-base_url). Lists retirement verdicts and next commands. The plan carries `budget_limits` (`max_requests`, `max_estimated_cost_usd` and `violations`), and the text plan prints `Limits:` and `Limit breach:` lines. When the cost is unknown for a known cause, the plan carries `unknown_cost_reason`; without a cost limit the text `Cost:` line gives it too when the estimated cost is unknown as well. A dry run that breaks a limit prints the plan, then fails with the message and exit code 2 the live run gives for the same config (a request cap below the possible requests, a cost cap the estimate exceeds or with unknown pricing, or a `require_current_pricing` coverage gap); it writes no approval receipt. When an owner price is ignored because it lacks `input_cost_per_million` and `output_cost_per_million` together, `pricing_warnings` carries an `owner_price_ignored` entry and the text plan prints it. With `--json`, each `models[].base_url` prints only scheme and host[:port]; a path, query, userinfo or `;` parameter prints as `/[REDACTED]`, and an exact public provider route stays. A token in a host name stays visible. A base URL that is not http(s) with a plain host (for example `https://host;tok=1`) prints as `[REDACTED]`. Masking does not change the approval receipt hash, which still covers the unmasked plan; a receipt still reports `mismatch` when the plan changes. |
| `--approval-receipt PATH` | — | With `--dry-run`, write an expiring private local receipt bound to that exact plan. Requires a review note and timezone-qualified expiry; never authorizes paid work. The receipt is unsigned and reusable until it expires: a record of a review, [not an authorisation control](../automation/change-plans.md#what-a-receipt-does-not-protect). |
| `--replace-approval-receipt` | off | Replace a receipt that already exists at the `--approval-receipt` path; without it an existing receipt is never overwritten. Requires `--approval-receipt`. |
| `--verify-approval-receipt PATH` | — | With `--dry-run`, verify a receipt’s plan hash, request and cost bounds, and expiry. A valid receipt is recorded evidence, not authorization. Text output ends with `Approval receipt: <state> (<reason>)`; exit 0 for `recorded`, 1 for `mismatch`, `expired` or `invalid`, 2 for an unreadable receipt file. |
| `--no-env-file` | off | Do not load an env file. |
| `--env-file PATH` | — | Load this selected env file instead of a config reference or adjacent default. |
| `--stop-on MODE` | — | Stop after `api-error`, `test-fail`, or `any-fail`. |
| `--prompt NAME` | — | Run one named custom prompt from the config. It replaces configured `profiles` for a run, `--dry-run`, `--contract-check` and `gate`, and each model gets `repetitions` requests, not `suite_repetitions`, plus `warmups` requests in addition: 6 per model by default. An empty value exits 2 before any request, in every mode of the main command and on `gate`. |
| `--models-data FILE` | `.llm-preflight/models.json` in the current directory, when present | Price and retirement rows that replace bundled ones for this command; the flag replaces the default file. `--diff` reads no model rows. An invalid or unreadable file exits 2. See [your own model rows](configuration.md#your-own-model-rows). |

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
- `--diff` runs alone; it compares its two positional JSON files.
- `--migration-check` cannot be combined with `--tests` or `--prompt`.
- `--contract-check` cannot be combined with `--tests` or
  `--migration-check`; it may use `--prompt` to check one named custom prompt.
- `--change-plan` requires a configuration rather than `--quick` or `--replay`.
- `--trust-result-routes` requires `--replay`.
- `--approval-receipt` and `--verify-approval-receipt` each require `--dry-run`
  and cannot be combined. Writing also requires `--approval-note` and
  `--approval-expires-at`.
- `--tests` cannot be combined with `--prompt`.
- `--no-env-file` and `--env-file` are mutually exclusive.

With no saved stop rule, omit `--stop-on` to run every selected model.

For configured models, preview and mock execution do not load environment files;
provider discovery may need credentials.

## Exit codes and agent decisions

For a completed benchmark, exit code `0` means `decision.state` is `pass`;
`1` means `fail`; and `3` means `inconclusive`. With `--ci`, a failed
`--baseline` comparison exits `1` whatever the state, and the printed line says
so: `Decision: pass; baseline comparison: fail (exit 1)`. An `inconclusive` run
with nothing else wrong in the comparison still exits `3`, although
`baseline_diff.ok` is `false`. `--diff --ci` exits `3` in the same case. Read the result's
`blocking_warnings` verbatim before proposing paid work or approval. Exit code
`2` remains invalid input or operational setup failure, including an
unsupported provider name in any model (a config, `--quick` or `--replay`; no
request is sent and no result is saved) or a model with no `base_url` whose
provider has no default one (the same, naming the model and `base_url`) or one
with an [unusable `base_url`](configuration-schema.md#unusable-base_url) (the
same), a prompt or selected test that would get no measured request because
`repetitions` or `suite_repetitions` is `0` (a live run or `--dry-run`; no
request is sent), a request setting
the model's provider route refuses, such as an unsupported Gemini 4
`thinkingLevel`, GLM-5.3 `reasoning_effort` or `input_images` on a route that
takes text only (no request is sent), a missing,
unreadable or non-result file passed to `--baseline`, `--diff` or `--replay`, a
`--replay` result that names an unlisted route or holds masked text, and `130` remains a
cancelled operation (Ctrl-C). Ctrl-C ends `attest`, `verify`, `gate` and
`report` with `Cancelled.` and `130`. A paid run (a benchmark, `migrate --run`
or the `retirement-pr` paid check) that Ctrl-C or SIGTERM stops while it sends
requests saves what finished and exits `130` or `143`; a result that cannot be
saved is printed to stdout and exits `2`, see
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
uses (`--env`, `--smoke`, `--prompt`, `--tests`,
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

## Contract and migration commands

| Command | Purpose |
|---|---|
| `draft-contract PATH [--target FILE[:NAME]] [--responses PATH] [--output CONFIG [--replace]] [--json]` | Read the Python models or a JSON Schema file under `PATH` (a directory, or one file) and print a draft output contract: a `validation` with a `json_schema`, pass and fail `validation_fixtures`, and a local `mock` model, using only existing config keys. The code is read with `ast` and never imported or run, and no provider is called. The model is found from LLM call sites, or named with `--target`; none or several exit 1 with the candidates listed. `--target` also takes a JSON Schema file relative to `PATH` (no `:NAME`): the keywords the output-schema subset enforces are written, every other constraint keyword is listed under `not_inferred` with its `file:line` (annotations such as `title`, `description` and `default` are not), and nothing is fetched or resolved (`$ref` is not followed). `--responses PATH` is a file or folder of recorded model responses: each file is one response (a `.jsonl` file is one per line), at most 20 are read, and one that satisfies the drafted schema becomes a pass fixture with `origin: responses`, while one that fails it is listed under `conflicts` and not used; symlinks inside a folder, hidden files, files over 1 MiB and anything that looks like a secret are skipped, and listed under `files.skipped` when a draft is produced. Without `--output` nothing is written. `--output` writes the config only when a draft was produced, refuses an existing file unless `--replace` is given, and refuses a symlink; `--replace` without `--output` is a usage error. Every rule in the report carries its `file:line`; what cannot be expressed is listed under `not_inferred`, never guessed. `--json` keys: `schema_version`, `ok`, `review_required` (always `true`), `target`, `candidates`, `consumer`, `rules`, `not_inferred`, `fixtures`, `conflicts`, `files`, `todo`, `config`, `written`, `next_commands`. Exit 0 a draft was produced, 1 nothing could be inferred or the model is ambiguous, 2 a usage error, an unreadable path or a refused `--output`. See [Draft an output contract](../guides/draft-contract.md). |
| `migrate CONFIG [--output PATH [--replace]] [--run] [--verify-approval-receipt PATH] [--output-dir DIR] [--env-file PATH \| --no-env-file] [--models-data FILE] [--ci [--require-fresh-data]] [--source PATH] [--json]` | Report, for each explicit `models` entry, whether the bundled retirement row names a provider replacement. No provider is called without `--run` and `discovery` is ignored with a warning. Without `--output` no file is written. With `--output`, which must be in the config's directory and cannot be the source config, the replacement rows are written as a candidate config (one row per replacement; a new row copies only `provider`, public `base_url`, `api_key_env` and `api_version`; a replacement already in your config is written as your own row, with its prices, unless it sets `headers` or a custom `base_url`, so only a public `base_url` is ever written or printed; smoke settings are included; an existing file needs `--replace`) and the report adds the dry-run `plan`, `approval` (state `missing`) and the commands to record a receipt and run the smoke. With `--run`, which needs `--output` pointing at the candidate already written, `migrate` runs the bounded smoke once, only if all hold: the candidate re-derived now equals the file on disk; the plan is rebuilt from that file the way `--dry-run` loads it; the receipt named by `--verify-approval-receipt` verifies as `recorded` with `bounds` equal to the plan's; `maximum_estimated_cost_usd` is not null; the budget check passes. Otherwise no env file is loaded and no provider is called. `--run` is the authorizing act: the receipt is a required precondition only and still has `authorizes_paid_run: false`. `--verify-approval-receipt` without `--run` only reports `approval.state` (`missing`, `recorded`, `expired`, `mismatch`, `invalid`, `candidate_changed` or `unbounded`); a missing or unreadable receipt is reported, not raised. After a smoke the report adds `smoke` and `paid_requests_made`, and the run's decision replaces the decision of each row whose replacement was written on the same route; a row that kept its own route (custom `base_url` or `headers`) keeps its decision. `--run` exits 1 for `fail`, 3 for `inconclusive`, including one caused by a stale row. `--env-file`, `--no-env-file` and `--output-dir` apply to `--run` only; `--replace` cannot be combined with `--run`. Once the receipt verifies as `recorded`, a budget excess stops with exit 2 and no report (nothing is printed under `--json`). For a config with only `prompts` (no `prompt` and no `profiles`) the candidate is written, `plan` is `null`, `approval` has no commands and a `reason`, and no smoke runs. Without a recorded receipt the report is printed as usual. A config value of the wrong type also exits 2 with no report. `paid_requests_made` counts provider attempts sent, retries included, including a request the provider rejected with 401 or 403, and not a request that stopped for a missing API key. After a smoke, `next_steps` no longer offer the record or run commands: a `pass` says that adopting the replacement is your step, while `fail` or `inconclusive` give the reason and the saved result and say not to adopt it. The smoke writes only its result files and a run lock in the output directory. A candidate file that is absent or differs from the derived one reports `candidate_changed` and `next_steps` give the rewrite command (`migrate CONFIG --output PATH --replace`) instead. Per model the `outcome` is `candidate`, `replacement_in_config`, `no_named_replacement`, `replacement_unusable` (the replacement is itself retired or retiring; the chain is not followed), `alias_unmapped` (the ID is an alias without a safe mapping to one snapshot row), `snapshot_stale`, `route_base_url` (the row sets a custom `base_url`), `route_headers` (the row sets `headers`; add the replacement by hand) or `not_affected`. A replacement with status `unknown` is reported as `unknown`, never active. The decision is the worst row decision. Exit 0 unless `--ci`: then 1 for `fail`, 3 for `inconclusive`, except that a `stale` row on an active model reviewed at most 90 days ago only warns unless you add `--require-fresh-data` (which needs `--ci` and no `--run`; a stale models data file row over an ID the bundle reports as `alias_unmapped` exits 3 without it, and a file found by default cannot clear a bundled retired or retiring model, or an `alias_unmapped` one, under `--ci`); 2 for a usage or config error. Secret-shaped text is redacted; with `--output`, a redaction that would replace a non-string value (for example a schema property named `token`) is a config error naming the path, and without `--output` it is a warning and no candidate. Control characters in names are escaped. `--json` keys: `schema_version`, `kind`, `decision`, `models`, `candidate_config`, `plan`, `approval`, `smoke`, `paid_requests_made`, `warnings`, `next_steps`, `call_sites`, `call_sites_scan`. `call_sites` lists the [calls that may need more than the new ID](../guides/retirements.md#calls-that-still-break-after-a-swap) among those whose literal model is one `migrate` replaces (`candidate` or `replacement_in_config`), as `--audit-source` reports them; calls whose model cannot be read and Python files that do not parse are not in it and are counted in `warnings`. Without a scan, text output says so. It scans `--source PATH`, or else the current directory when that is in a Git work tree; otherwise it is `null` and `next_steps` says how to get it. Only Anthropic Messages calls in Python are checked: `warnings` counts the references to a replaced model that no listed call covers (the migrated config is not counted), and text output names the scanned path and the files read, as `call_sites_scan` does (`path`, `files_scanned`). With no file read, `call_sites` is `null`, not empty. It never changes the decision or the exit code. With `--run` or `--verify-approval-receipt` nothing is scanned, `call_sites` is `null` and `--source` exits 2. |
| `retirement-pr --body PATH [--config PATH] [--source DIR] [--approve-comment FILE --approver LOGIN --approval-url URL] [--output-dir DIR] [--env-file PATH \| --no-env-file] [--allow-dirty] [--json]` | Replace the literal retiring model IDs that `--audit-source` finds under `--source` (default `.`) with the replacement the bundled row names, and write the pull request body to `--body`. Only the exact text the audit read the ID from is replaced (quoted, or a bare YAML value), an ID that merely contains it or is written as several joined strings is not, and a prefix such as `openai/` is kept. An ID used as a dictionary key, in a comparison or as a lookup is not replaced (`reason: not_used_as_model`); see [the guide](../guides/retirement-fix-pr.md#what-the-pull-request-shows). A reference is skipped, with a reason in `skipped`, when its row is stale, has no named replacement or a replacement that is itself retired or retiring, is under `.github/workflows/`, is inside a git submodule (`reason: submodule`; change it in that submodule's repository), or is the candidate file `retirement-candidate.json` written beside `--config`; a `--config` line is left alone when its replacement is already in the config. The rows it names are found by the literal ID, whatever their provider: under `models`, `aliases` and `environments.<name>.models`. A line is also left alone, with `reason: contract_row_has_overrides`, when one of those rows has keys beyond `provider`, `base_url`, `api_key_env` and `api_version` (overrides, prices), which the tested candidate would not carry, and with `reason: contract_row_not_covered` when the smoke does not test one of them: a row with no ID match, another provider than the one smoked, no `provider` (it counts as `openai_compatible`), or a custom `base_url`. The verdict is then `inconclusive`, with no approval line, until you change that row by hand. In every other file that holds JSON, a row naming the ID that has such keys is left alone with `reason: config_row_has_overrides`, which never makes the verdict `inconclusive` by itself, because the replacement would keep the old model's prices. llm-preflight's own records are skipped too (`reason: llm_preflight_record`): a JSON file with `approvals`, `*.preflight.json` and anything under `.llm-preflight/`. A path that is a symbolic link to another file, or reached through one, is skipped with `reason: symlinked_file`; the file it points to is edited under its own path when the scan reads it (a source suffix, not under a skipped directory, not git-ignored); otherwise change it by hand. Without `--approve-comment` no provider is called, the tree is edited, and the candidate and plan are built from `--config` (the contract, read before the edit) the way `migrate --output` builds them. The verdict is `inconclusive` with a reason until the paid check runs: with no `--config`, a config with only `prompts` (`plan` is `null`), an unbounded plan, or an ID the contract does not cover, the body says so and offers no approval line; otherwise the body prints one line, `/llm-preflight approve requests=N max-usd=X plan=<8 hex>`. With `--approve-comment FILE`, `--approver` and `--approval-url` (an `https` URL), the tree is not edited except that `retirement-candidate.json` beside `--config` is rewritten; the file must hold exactly that line, whose `plan` is the first 8 hex of the plan rebuilt now and whose `requests` and `max-usd` are at least the plan's `possible_requests` and `maximum_estimated_cost_usd`. Anything else (extra text, another plan, lower bounds, an unbounded plan) is refused with exit 2 and no request. A valid line writes a 15-minute approval receipt in a private temporary directory, removed afterwards, and runs the same bounded smoke as `migrate --run` once; the verdict is the smoke's `pass`, `fail` or `inconclusive`, and the exit code is 0, 1 or 3. The command never checks who wrote the comment: the caller must accept it only from a repository owner, member or collaborator. It never merges or pushes. With nothing to replace it writes no body and reports `decision: none`. Before it edits, it exits 2 and writes nothing when a tracked file under `--source` has uncommitted changes, when a file it would edit is not tracked by that repository (untracked, ignored, or inside a nested repository) or is marked `skip-worktree` or `assume-unchanged` (even if unchanged, because Git hides edits to it), or when `--source` is in a Git repository that Git cannot compare with `HEAD` (for example one without a commit). `--allow-dirty` edits anyway; it cannot be combined with `--approve-comment`. A Git LFS file whose content matches the hash and size in its committed pointer is not a change. Outside Git there is no such check. Submodule changes and other untracked files are ignored. A `--body` path that cannot be written is refused (exit 2) before any edit or request. `--env-file`, `--no-env-file` and `--output-dir` (default `results`) apply to `--approve-comment` only. `--json` keys: `schema_version`, `kind`, `decision`, `reason`, `stage` (`prepared`, `run` or `refused`), `swaps`, `skipped`, `plan`, `approval_line`, `approval`, `pr` (`branch`, `title`, `draft`; null when `decision` is `none`), `paid_requests_made`, `tested_ref`, `warnings`, `call_sites` (the checked calls under `--source` that use a model swapped in their own file), `call_sites_note` (how many swapped references no listed call covers, the `--config` file aside, how many calls of a swapped provider have a model that cannot be read and how many files were not read, or null; the body prints it). The body names those that still break in a table of at most 25 rows above the replacements and counts those that need review; neither changes the verdict, the draft state, the approval line or the edits. Exit 2 for a usage or config error. |

## Removed in 3.0.0

3.0.0 removes these features. 2.x keeps all of them: install
`pip install "llm-preflight<3"` to go on using them. This removal does not
change how config files, saved results and records are read, or the receipt hash
of a plan that can run, and the catalogue keys such as `catalog_type` stay valid
in a config.

Other 3.0.0 changes do reach files written by 2.x: record approval receipts
again, and expect some configs and replays that 2.x accepted to be refused. See
the [changelog](../../CHANGELOG.md).

A removed command exits 2 with one line that links here. A removed flag gets the
ordinary unknown-option error and exits 2. Nothing has an alias.

| Removed command | What it did | In 3.0.0 |
|---|---|---|
| `canary` (`approve`, `run`, `accept`, `compare`) | Scheduled drift check with a standing approval and monthly ledger | No replacement for `--approval`, `--period-ceiling-usd`, `--period-max-requests`, `--note`, `--expires-at`, `--ledger`, `--start-ledger` or `--fingerprint-out` |
| `catalog` (`init`, `refresh`, `prepare`, `probe`, `test`) | Watched provider catalogues and wrote candidate plans with `--providers`, `--snapshot`, `--write-config`, `--all-unapproved`, `--select-candidates`, `--test`, `--against`, `--ledger` or `--approved` | `--catalog` still lists discovered models; write the run config yourself |
| `models` (`approve`, `remove`) | Kept a file of approved models with `--from`, `--approved` or `--note` | Edit that file yourself |
| `watch-new` | Old name of `catalog refresh` | As for `catalog` |
| `approve-model` | Old name of `models approve` | As for `models` |

| Removed flag | In 3.0.0 |
|---|---|
| `--interactive` (runs and `init`) | Name models in the config and preview with `--dry-run`; give `init --template provider` its `--provider`, `--model` and `--api-key-env` |
| `--approve-to` | No replacement |
| `--matrix` | The normal report |
| `--changed-since` | No replacement |
| `--init` | `init` |
| `--profiles` (also on `gate`) | `--tests` |
| `--fail-fast` | `--stop-on any-fail` |

Also removed:

- `report --format svg` and `report --record`, which made the SVG card. `html`
  and `markdown` stay. The GitHub Action with `attest: "true"` uploads the record
  without a card.
- `smoke_eligibility` in `--dry-run --json` and MCP `dry_run_plan`, and the
  eligibility lines of the text plan.
- The canary fingerprint, standing approval, monthly ledger, capability ledger
  and catalogue snapshot files are no longer read or written.
