# Result JSON schema

**Last reviewed:** 2026-12-22

`llm-preflight CONFIG --json` writes one result object to standard output. Saved
`results/*.json` files use the same schema. The current `schema_version` is
`1`; integrations should reject an unknown major schema version rather than
guessing its meaning.

## Offline reports

Render a saved result without contacting a provider:

```bash
llm-preflight report results/run.json --output report.html
llm-preflight report results/run.json --format markdown
```

The renderer supports schema version 1 and rejects unknown major versions, an
empty `models` list and a `null` `valid_output_rate` with exit 2. It
recomputes the run decision from the result evidence, shows baseline
comparability separately, and reports contract validity, request count,
latency, usage, estimated cost, and pricing status/source/date. It never embeds
prompts, responses, credentials, local paths, host details, raw error text, or
custom run labels. Model identifiers are escaped and constrained before display.
The HTML uses inline CSS only; it makes no network requests. Small samples are
directional and do not establish a universal model ranking.

## Stopped and unsaved runs

This applies to the benchmark command (`llm-preflight CONFIG`, also with
`--quick` and `--replay`), `migrate --run`, the paid check of `retirement-pr`
and a live MCP `run_preflight`. A stopped or unsaved paid check writes no pull
request body. Over MCP the output directory is `results/` in
the workspace, and a result that cannot be saved comes back in a tool error, not
on standard output with exit 2; see
[MCP paid runs](../automation/mcp.md#discover-the-safe-workflow).

While requests are sent, each finished one, warmups included, is appended to
`<time>-<name>-<id>.partial.jsonl` in the output directory (`<name>` is left out
of the result and partial file names when it would read like a key): one JSON
object per
line with `model`, `provider`, `phase` (`warmup` or `measured`), `profile` for a
test profile, and `sample`. The file is readable by you only, is redacted like a
result and keeps a response only where `save_responses` would. It is deleted once
the result is saved. A run that ends in an error after sending requests keeps it
and names it on stderr. It is not a result: no command reads it. `--no-save` writes
no such file.

The first Ctrl-C (SIGINT) or SIGTERM stops new attempts, also during a retry
wait. The run waits up to 5 seconds for open requests, saves the result and exits
130 or 143. A second signal exits at once and leaves the partial file. A stopped
result adds:

| Field | Meaning |
|---|---|
| `cancelled.signal` | `SIGINT` or `SIGTERM`. |
| `cancelled.planned`, `cancelled.finished` | Requests planned and finished, warmups included, retries not counted. |
| `cancelled.unanswered` | Requests sent that got no reply within the wait. The provider may still bill them. |

Its `decision` is `inconclusive` with `reason_code` `run_cancelled`, and
`cost_confidence` is never `complete`. Finished samples are recorded as usual. A
model that no request was sent to can be missing from `models`. `--diff` and
`--baseline` answer `ok: false` for a stopped result. A signal that arrives after the last reply is still recorded when it
comes before the result is built. A later one is not recorded; the command still
exits 130 or 143.

With `--no-save`, a stopped run prints the result JSON to stdout. When the result
cannot be saved, the run prints it to stdout too and exits 2. It keeps the
partial file, and names it in the error only when every finished request was
written to it. A result file that could not be written whole is removed; one
already written whole stays. A process killed while it writes can still leave a
cut-off file.

## Dry-run plan fields

`llm-preflight CONFIG --dry-run --json` prints a plan instead of a result and
does not create an artifact. A model that is not a text model gets a
`configuration_warnings` entry, because a live run refuses it. The plan's `budget_limits` object holds the configured `max_requests`
and `max_estimated_cost_usd` (each `null` when unset) and `violations`, the
refusals the paid-run budget gate would give for this config, in its order:
incomplete pricing under `require_current_pricing`, possible requests above
`max_requests`, an unknown cost under a cost cap, and a maximum estimated cost
above the cap. With a violation, `--dry-run` prints the plan, then exits 2 with
the first one's message, and writes no approval receipt; the MCP
`dry_run_plan` tool returns the plan with `ok: false`. `budget_limits` is part of the plan an approval
receipt hashes.

`unknown_cost_reason` is a string that names what leaves the cost unknown, such
as a setting (`request.provider_options.service_tier`) or a saved price that
does not say what cache writes cost. It is present only when
`maximum_estimated_cost_usd` is `null` and a cause is known, with or without a
cost limit; when only a price is missing the key is absent. An approval receipt
does not hash it, so this key alone does not stop an earlier receipt from
matching.

The `test_breakdown` row of a config prompt (the top-level `prompt`, the one
`--prompt` selects, or a custom prompt that `profiles` or `--tests` selects)
carries `prompt_sha256`, the same value a saved result records as
`provenance.prompts[].sha256`, and `validation_sha256`, a hash of the validation
rule that judges its replies, with credential strings masked. A prompt without
its own rule takes the top-level `validation`; no rule, `null` and `{}` hash
alike. `prompt_sha256` is absent when the prompt is not a string. Rows of
built-in tests have neither key. The plan prints neither the text nor the rule.
An approval receipt hashes both.

Where `profiles` or `--tests` selects a custom prompt that has its own
`request`, `presets` or `system_prompt`, its `test_breakdown` row carries
`request_sha256`: a hash of the request options sent with that prompt, after
merging. It is the same value a saved result records as
`provenance.prompts[].request_sha256`, so a reviewed plan can be matched to its
run. The plan prints no setting from it. A `_` note directly in `request`, in
`request.retry` or beside provider sections does not count, and neither does a
string under a credential-like key. The exact key `token_type` in
`provider_options` outside headers is an exception. Its string value counts
towards the fingerprint even though the output masks it. Every other `_` key counts: one in
`provider_options` written without sections, in a provider section (also one the
run does not use), in a `system_prompt` block, or deeper, such as a schema
property named `_id`. An input image counts by its content only. An
approval receipt hashes it. Under `--prompt` the key is absent, because the
prompt's settings are already part of the plan's `request`.

The plan's `pricing_warnings` list also carries `owner_price_ignored`, one entry per model whose owner price field the bundled official snapshot replaced (the same warning appears in `--doctor`); a saved run result's `pricing_warnings` does not.

Each `models[].base_url` in this JSON prints
only scheme and host[:port]. A path, query, userinfo or `;` parameter prints as
`/[REDACTED]`, because a token cannot be told apart from a path; an exact public
provider route stays. A token in a host name stays visible. A base URL that is not http(s) with a plain host (for example `https://host;tok=1`) prints as `[REDACTED]`. Read the route from
the config. Masking does not change the approval receipt hash, which still
covers the unmasked plan; a receipt still reports `mismatch` when the plan
changes.

### Where a model fact came from

Printed JSON and MCP results add these fields. They are not part of the plan an
approval receipt hashes, except `data_source: "overlay"` on a retirement verdict
an [overlay row](configuration.md#your-own-model-rows) answered.

| Field | Where | Meaning |
|---|---|---|
| `data_source` | retirement verdicts (audit, doctor, dry run, migrate) and `pricing_coverage.models[]` (dry run, `--pricing-check`) | `bundled`, `overlay`, or `null` when neither answered (no row, or a config or catalog price). |
| `data_age_days` | the same | Days since the row's `as_of`, or `null`. |
| `bundled_status` | retirement verdicts | What the bundled row says, when an overlay row replaces it. |
| `alias_candidates` | `alias_unmapped` verdicts, `stale` ones from an overlay row on an alias the bundle cannot map, and any verdict of a Vertex AI dated ID that an overlay row answered where the bundled row is retired or retiring | The dated snapshot rows the alias may stand for. For a Vertex AI dated ID such as `claude-3-haiku@20240307`, the snapshot row of the ID before `@`, which may be undated. |
| `replacement_chain` | retirement verdicts naming a replacement | `[{model, status}]`, following each row's replacement and stopping at a repeat. `unknown` means no retirement row, so it is not verified. |
| `models_data` | top level of the same outputs | The overlay file in use, or `null`. |

A retirement verdict of a redirected model also carries `routes_to`, the model
that answers its requests. It is part of the plan an approval receipt hashes.

An overlay price has `pricing_metadata.source` `models overlay`.

A result masks every `base_url` the same way: `models[].base_url` and each
`base_url` under `source_config` (run `--json`, the saved result files and the MCP
`run_preflight` result). A host-name token stays visible, so keep credentials
in environment variables. `provenance.routes_sha256` and the other hashes are
computed from the unmasked route, so two routes that mask alike still differ.
`--replay` copies a route from a result into a runnable
config: when a result masks it, it is restored from the config named by
`source_config_path` as that file is now, not as it ran (an edited route with
the same masked value is used as written), and stop with exit 2 when that config is missing or does
not name exactly one matching route. A result saved before 2.24.0 holds the
route as run. A masked route never reaches a provider: a `base_url` containing
`[REDACTED]` refuses the whole run before any request, for example one an
`--env` overlay carries.

A replayed result chooses where your keys go. `--replay` therefore exits 2,
before any env file is read or request is sent, when an unmasked `base_url` in
the replayed models, `environments` or `aliases` is neither a public provider
route nor a `base_url` in the config at an absolute `source_config_path` (a
trailing `/` is ignored). Without the flag, a relative `source_config_path` or
one that leads elsewhere when followed (such as a symbolic link) is not read:
the config counts as missing, so masked routes are not restored and no headers
are taken from it. A Windows UNC or `\\?\` path is treated the same way. An
env file can redirect traffic, so without the flag one is loaded only from
beside a recorded config that can be read this way (or from `--env-file`),
never from the result's own directory. Which file that is comes from the
recorded config's `env_file`, not the result's. `--trust-result-routes` skips the checks,
reads that path and its env file as before and makes the file trusted input,
like a config.

A replay runs each model with the `api_key_env`, `api_version`,
`supports_temperature`, `max_tokens_parameter` and catalog type that the
result's `source_config` records. The result only proposes a key variable: it
must be the provider's default on the default route, or one that the config at
`source_config_path` names for the same provider and route, else the command
exits 2 before any env file is read or request is sent.

A replay with `input_images`, in the `request`, in `prompts[].request` or under
the environment `--env` selects, reads them from the folder of the config at
`source_config_path`. It exits 2 when the result records no such path, or a
Windows UNC or `\\?\` path without `--trust-result-routes`. A `_config_dir` in the
result file is ignored.

### Replaying masked text

A saved result masks credential-like text, and `--replay` never sends
`[REDACTED]` in its place. It exits 2, before any env file is read or request is
sent, names every masked place (such as `request.system_prompt`) and asks you to
run the config itself. This covers prompts, system prompts, request options,
validation, fixtures and masked key names, in every mode (`--dry-run`,
`--doctor`, `--contract-check` and the others). With `--env`, or a recorded
environment, only the config as that environment leaves it is checked. These
places are not part of this check: the config name, model names, prompt names
(`prompt_name` too), prompt descriptions, `approvals`, `removals`, `discovery`,
`profiles`, `aliases`, and model `headers` and `base_url`. The route rules above
cover routes and headers.

A prompt whose text matches its own recorded hash was not masked, so one that
says `[REDACTED]` as written still replays. For the top-level `prompt` that hash
is `prompt_sha256`; for a `prompts` entry of a run that used `--prompt` or test
profiles it is the `sha256` of the `provenance.prompts` row with the same name.
The result cannot show this for other text, so `[REDACTED]` that you wrote in a
system prompt, request option or validation is refused too. So is a `prompts`
entry that holds it and did not run in the saved run, also when `--prompt` or
`--tests` picks another one.

## Top-level fields

| Field | Meaning |
|---|---|
| `run_id`, `timestamp`, `benchmark` | Unique run identifier, UTC timestamp, and config name. |
| `prompt_name`, `prompt_sha256`, `prompt_chars` | Selected custom-prompt name when applicable, plus safe prompt identity metadata. |
| `selection` | The run flags that shaped the config, by name only: `prompt` (`--prompt`), `tests` (`--tests`, with legacy names mapped, each once, sorted and comma-joined), `environment` (`--env`), `migration_check` (`--migration-check`) and `smoke` (`--smoke`), plus `repetitions`, how many times the run sent each prompt (`suite_repetitions` for test profiles, `repetitions` otherwise; 1 under `--smoke`). Unused flags are `null` or `false`. An env file only supplies credentials, so neither its path nor its contents appear. Results written before 2.22.0 do not have it. |
| `selection_sha256` | The hash of the raw selection, taken before the result is redacted: the same flags and `repetitions`, with strings under credential names masked and every other word kept. The gate compares this hash, not the stored names, so prompt names such as `sk-alpha` and `sk-beta` do not match. Results written before 2.22.0 do not have it. |
| `ci` | The GitHub Actions run the check ran in, read from the environment when the run started: `repository`, `workflow`, `runId`, `runAttempt`, `commit` and `serverUrl`, from `GITHUB_REPOSITORY`, `GITHUB_WORKFLOW`, `GITHUB_RUN_ID`, `GITHUB_RUN_ATTEMPT`, `GITHUB_SHA` and `GITHUB_SERVER_URL`. Names and numbers only, never a token. `null` outside GitHub Actions or when the set is incomplete or malformed. Results written before 2.22.0 do not have it. |
| `settings` | Repetitions, warmups, concurrency, timeout, selected profiles, and `request`. Under `--tests`, `settings.request` and the dry-run request stay the parent request after top-level presets. A profile's own request and presets are not copied into those fields. The options sent with each prompt are the per-prompt `request_sha256`. Under `--prompt`, `settings.request` and the dry-run request are that merged send. `preset_output_limit` is `true` when a top-level preset filled `request.max_output_tokens`, so `--replay` lets the preset fill it again. When a prompt sets `max_tokens` and the run supplies `max_output_tokens` explicitly or by default, `prompt_limit_precedence: true` tells replay to prefer the prompt's limit. For earlier results without either marker, replay preserves the recorded run limit. `request` keeps the `_` keys that are sent and leaves out notes, as `source_config` does. |
| `environment` | Hostname and Python version that produced the evidence. |
| `models` | One result object per attempted model, in run order. |
| `total_input_tokens`, `total_output_tokens`, `total_estimated_cost_usd` | Reported token subtotals including warmups. Total cost is `null` whenever any represented request lacks usable usage or pricing. |
| `priced_cost_usd`, `cost_confidence`, `unpriced_models` | Known cost subtotal (`null` if none is known), coverage (`complete`, `partial`, or `unknown`), and models with missing usable prices. Missing usage alone does not make a model unpriced. |
| `cost_coverage` | Additive counts across measured and warmup samples: `known_requests`, `missing_usage_requests`, `missing_price_requests`, and `unobserved_retry_requests`. Missing usage includes malformed counts. A request for a service tier that is not priced has `unpriced_tier: true` on its sample and counts in `missing_price_requests`; a summary with such requests also counts them in `unpriced_tier_requests`. A request that used [hosted search or a tool the provider runs](../guides/pricing-and-safety.md#fair-comparisons-and-retries) has `unpriced_hosted_tool: true` and is counted the same way, in `unpriced_hosted_tool_requests`. A request that asked for a longer cache lifetime than its [write rate](../guides/pricing-and-safety.md#pricing-confidence) covers, and did not report zero written tokens, has `unpriced_cache_lifetime: true` and is counted the same way, in `unpriced_cache_lifetime_requests`. A Qwen request that asked for a cache write and got no write count has `unreported_cache_write: true` on its sample; where that leaves the cost unknown (see [pricing confidence](../guides/pricing-and-safety.md#pricing-confidence)), it counts in `missing_price_requests` and `unreported_cache_write_requests`. A GPT-5.6 or later reply with no write count, to a request that could write, has `possible_cache_write: true` on its sample; [pricing confidence](../guides/pricing-and-safety.md#pricing-confidence) says how it is priced. The two missing-evidence counts can overlap on one request. Retry attempts have no retained usage and prevent a complete total; known final-response cost remains in the subtotal. |
| `usage_coverage` | Counts of requests reporting usable `input_tokens` and `output_tokens`, separately. Compare each with the sum of measured and warmup request counts before treating its token subtotal as complete. |
| `pricing_warnings` | Pricing freshness or availability warnings. |
| `pricing_coverage` | Coverage for every selected direct model and OpenRouter route, including `priced`, `undated`, `stale`, or `unknown` status, source, source URL, as-of date, stable warning code, remediation, and whether a mock fixture is pricing-exempt. The summary separates all `selected` rows from `billable` rows and `exempt` mock fixtures, so `priced` never counts a mock. `ok` is false for stale or unknown pricing; `enforcement_ok` additionally becomes false for undated pricing when `require_current_pricing` is enabled. It is the paid-run gate under that setting. `--pricing-check` exits on it only with `require_current_pricing` or `--require-fresh-data`; otherwise a stale bundled or models data file price leaves `enforcement_ok` false and exits 0. |
| `configuration_warnings` | Non-blocking comparability warnings implied by the selected configuration, such as including Anthropic with the `json` preset. Anthropic receives no equivalent native JSON-mode request, so those results are not directly comparable to providers that do. A `discovery_duplicate` entry (`provider`, `model`, `code`, `message`) says a `discovery` row repeated a model that was already planned and was skipped. |
| `pricing_ledger`, `pricing_fingerprint` | Redacted resolved per-model prices/provenance used by this run and their stable SHA-256 identity. These are additive fields in schema version 1. |
| `provenance` | Secret-safe evidence identity. It includes versioned hashes of the effective configuration, contract, and resolved routes; reuses the pricing fingerprint; records per-prompt hashes and declared request/cost caps; and combines these in `evidence_sha256`. It never exposes routes, headers, prompts, or secrets through this field. `config_sha256` covers the configuration as `source_config` keeps its `_` keys: one that is sent or validated against counts, a note does not. `provenance.prompts` lists the prompts the run sent, each once, and nothing else. A profile run lists every case of the selected profiles (a custom prompt is one case under its own name) and not the top-level prompt. Any other run lists only its top-level prompt, or under `--prompt` only the selected prompt; the configured `prompts` list is not listed when it did not run. Each entry has `name`, `sha256` and `chars` of the prompt text, and `request_sha256`, a canonical hash of the request options sent with it: the run's `request` (or the default `temperature` 0 and `max_output_tokens` 256), merged with a test's own `request` and expanded `presets`. A built-in test's presets expand into its own request, which replaces those keys of the run request, a `provider_options` object as a whole, except that a run with a Mistral Large 4 route keeps the run request's `provider_options.mistral.top_p` in it. A custom prompt's request replaces those keys, then its presets fill only keys left unset. A custom prompt's `provider_options` object replaces that dict, and top-level presets fill only the defaults the prompt left unset. The hash also includes its `system_prompt`. Runtime-only keys are left out, strings (and `null`) under credential key names such as `api_key` or `Authorization`, with or without leading or trailing `_` or `-`, are masked, everything else, including an object, list, number or boolean under such a name, is hashed as written. Everything below `enum`, `const`, `default`, `example`, `examples` or `expected` is hashed as written too, strings under those names included. Each input image counts by its content digest and MIME type, never its path. A `name` that looks like a key, such as `sk-greeting`, is stored redacted and hashed as stored. |
| `decision` | Additive agent decision object with its own `decision.schema_version`. It exposes `pass`, `fail`, or `inconclusive`, an exact safe next command, and verbatim blocking warnings. See [Agent decision contract](decision.md). |
| `source_config` | Redacted input configuration, retained for replay and audit. A `request.max_output_tokens` that a top-level preset filled is left out, so in a copy the preset fills it again; `settings.request` shows the limit. The `temperature` and `provider_options` a preset filled stay, so removing the preset from a copy keeps them. Results of earlier versions hold the filled limit too. A `_` key that is sent or validated against is kept at any depth, such as a schema property named `_id`, everything in `validation`, `tools`, `headers` and a prompt's `system_prompt` included. Left out are your notes (a `_` key that no request or check reads, such as one directly in the config, a model or `request`) and runtime-only values such as the config's folder and image data. Results of earlier versions lack every `_` key, so run the config itself instead of replaying one that used such a key. `--replay` refuses a result whose masked text it would have to use: see [replaying masked text](#replaying-masked-text). |
| `source_config_path` | Absolute source configuration path when available; `--replay` uses its adjacent `.env.production` by default when the config there can be read (see above). |
| `source_config_sha256` | Digest of that config as written when the run read it, with the bytes of each `prompt_file` and input image path it names inside its folder. For a symbolic link, the digest resolves these paths relative to the target config. Edits to separate copies beside the link can go undetected even if files with the same names exist beside the target. Credential strings are masked, except below `enum`, `const`, `default`, `example`, `examples` or `expected`, which is hashed as written (an alias or environment with one of those names is not). Formatting and key order do not change it. `attest` uses it to see whether the file changed since the run. Absent from a result without a recorded config and from results of earlier versions. |

## Model result

Since 2.18.0, `provenance.validator_version` identifies the output-schema
enforcement semantics. From 2.24.1 it is `output-schema-4`: revision 4 fails an empty or
whitespace-only response under every validation; earlier records report
`contract_changed` and earlier baselines compare as `incompatible`. Revision 3
distinguishes JSON
booleans from numbers recursively in object/array enum members; numerical
equivalents such as `1` and `1.0` remain equal. All structured-output parsing
policies reject non-JSON `NaN` and `Infinity` constants and numbers whose
exponent overflows the finite numeric range, even in fields without numeric
schema rules. Decimal values that would round into a different number are
rejected rather than compared inaccurately; oversized integers produce an
invalid-JSON result instead of a decoder error. Prose parsing skips malformed
outer values without accepting their nested objects as separate results. The
identifier is independent
of the package
version and is included in contract/evidence fingerprints. A semantics change
requires a new identifier. Baselines with different known identifiers are
incompatible; matching contract hashes without known semantics are `unknown`.
Different contract hashes remain incompatible, including comparisons with
legacy artifacts. Older artifacts are never backfilled with the new identifier.

Each `models[]` object identifies the resolved provider/model and includes:

| Field | Meaning |
|---|---|
| `name`, `provider`, `model` | Human label and resolved model identity. |
| `observed_model` | The model the provider's responses said answered, across measured and warmup requests: a string when they agree, the sorted distinct strings when they disagree, and `null` when no response named one. It is read from the OpenAI-compatible `model` field (OpenAI, OpenRouter, xAI, DeepSeek, Qwen, Z.ai, Moonshot, MiniMax, Mistral, Meta, Foundry, Bedrock and custom endpoints), the Anthropic `message_start` message's `model`, the Gemini `modelVersion` and the OpenAI Responses `model`. A value that is not a non-empty printable string of at most 256 characters is ignored, never repaired. It is a measurement, not configuration: it is not part of `provenance`, so no fingerprint depends on it. Results written before 2.22.0 do not have it. |
| `summary` | Measured requests, validation, timing, usage, cost, retries, and failures. |
| `warmup_summary` | The same metrics for warmup requests; exclude it from your quality gate. |
| `samples` | Per-request observations, subject to `save_responses`. |
| `profiles` | Per-test-pack results when using test profiles; `samples` then holds the same cases flattened. |

`summary` fields include `requests`, `successful`, `failed`, `success_rate`,
and `valid_output_rate`. The last field is the application-quality gate: a
response can be successful at HTTP/API level yet invalid for its evaluator.
`latency_seconds`, `ttft_seconds`, and `output_tokens_per_second` are objects
with `mean`, `min`, `p50`, `p95`, and `max` (except where a metric only has a
meaningful subset). They are `null` when unavailable. `estimated_cost_usd` is
`null` when any sample lacks usable usage or pricing. Each summary also includes
`priced_cost_usd`, `cost_coverage`, and `usage_coverage` with the same meanings
as the run fields, scoped to that summary. `cost_coverage.unpriced_one_hour_requests`
is summary-only (also on `warmup_summary`) and present only when above zero: it
counts requests whose one-hour cache writes the bundled five-minute write rate
cannot price. A zero-request summary has a zero
cost and zero coverage counts; it creates no missing-evidence warning.
Token fields sum only valid reported counts; a partial subtotal is not a full
usage total. Summaries also include `cached_input_tokens` for cache reads and
`cache_write_input_tokens` for reported cache writes. These counts partition
total input tokens, rather than adding to them; output usage includes billable
reasoning tokens. The pricing ledger retains
`cache_write_input_cost_per_million` and any applicable per-request tiers.

Absent usage is distinct from explicitly reported zero usage. Usable counts are
nonnegative finite integral numbers of at most 2^53, excluding booleans and
numeric strings.
Missing or invalid input/output counts make cost unavailable; an explicitly
reported invalid cache read/write count, or a combined cache count above total
input, also makes it unavailable. Reported writes need a known write price.
Missing optional cache
counts use the ordinary uncached rate, except a missing GPT-5.6 or later
[write count](../guides/pricing-and-safety.md#pricing-confidence) with a bundled,
overlay or catalog price, a missing Qwen
[write count](../guides/pricing-and-safety.md#pricing-confidence) after the
request asked for a write, which can leave the cost unknown, and a missing
Amazon Ergo [write count](../guides/native-providers.md#amazon-bedrock) on
`bedrock`: with a bundled or overlay price, uncached input then costs the write
rate, or the cost is unknown. Gemini requires a reported candidate
count and adds a valid reported reasoning count; an omitted optional reasoning
count adds nothing. On `provider: xai`, `total_tokens` decides for each reply:
when it equals input plus output, the output count already holds the reasoning;
when it equals input plus output plus reasoning, the reasoning count is added to
`output_tokens`. A reply with no total and no reasoning count keeps its output
count. Any other combination leaves the output count unknown.

A billable run that passes its output contract but lacks complete cost evidence
is `inconclusive`. Request or contract failures retain their failure verdict
and include evidence warnings. Complete zero-token evidence remains a known
zero estimate. Mixed evidence preserves the known subtotal and never implies
that the unavailable total is zero.

Legacy schema-v1 artifacts without `cost_coverage` cannot establish cost
completeness. Readers retain the saved data, mark its cost evidence unverified,
and show cost as unavailable in reports. A billable result with unverified
legacy evidence is inconclusive unless a failure takes precedence. Baseline
comparisons suppress cost deltas and expose `cost_comparability: unknown` for
legacy or incomplete saved evidence, independently of contract comparability.

`output_tokens_per_second` is also `null` when the stream was not observably
incremental — fewer than two text chunks, or a generation window under 100 ms.
Some providers buffer the whole response server-side and burst it at the end;
the post-TTFT window then measures transport, not generation, and reporting a
rate would inflate throughput by orders of magnitude.

Failure and retry diagnostics are safe aggregates: `failure_reasons`,
`failure_categories`, `retry_count`, `retry_reasons`, and `failure_hints`.
Every summary includes `contract_only_failures`, `consumer_rejections`,
`golden_accuracy`, and `golden_confusion`. The latter two are `null`/empty when
the run has no golden cases. A consumer rejection fails the benchmark even when
the configured validator otherwise passes; a contract-only failure is rejected
by the configured contract but accepted by the declared consumer parser.

A response that contains a tool call is a failed request, not a text answer:
the sample has `ok` false, `failure_category` `provider_error` and unknown
token counts, and the decision is `fail` with `api_failure`. This applies to
the Chat Completions, Responses (tool-call output items such as `function_call`), Anthropic and Gemini routes, including a tool call that
follows text. The error text never names the tool or its arguments.

A cut-off stream is also a failed request with unknown token counts, even when
text had arrived. An Anthropic stream must contain both `message_delta` and
`message_stop`. A Gemini stream must carry a `finishReason`. A Chat Completions
stream (`openai`, `openrouter`, `xai`, `deepseek`, `qwen`, `openai_compatible`)
and a `zai` stream must carry a non-empty `finish_reason`. The error is
`provider stream ended before a complete response`.

A reply the provider reports as refused, cut short or filtered is a failed
request too, even when it has text. Only these values pass:

| route | field | passes | no value |
|---|---|---|---|
| Anthropic, every model | `stop_reason` | `end_turn`, `stop_sequence` | fails |
| `openai`, `openrouter`, `xai`, `deepseek`, `qwen`, `openai_compatible` Chat Completions | `finish_reason` | `stop` | fails as a cut-off stream, also when empty |
| Gemini | `finishReason` | `STOP` | fails as a cut-off stream |

Tool-call values report the tool-call error above. The error here is
`provider stopped before a complete text response (<field> <value>)`. The value
reads `missing` when Anthropic sends none, and `unrecognized` when it is not
1 to 40 letters, digits or underscores. Unlike the other failed requests, this
one keeps the reported token counts, so it is priced like a completed request.
It is not retried.

Golden samples include normalized `golden_expected`, `golden_observed`, and
`golden_valid`. Consumer-profile samples include `consumer_valid_output`,
`contract_only_failure`, and `consumer_rejection`.

## Samples and profile cases

A plain-prompt `samples[]` entry includes `ok`, `valid_output`,
`evaluation_error`, `failure_category`, `attempts`,
`retry_count`, `retry_reasons`, timing, token counts, cost inputs,
`inference_geo` (only when the route was not `global`: `us`, as reported by
the response or requested; any other reported value is stored as-is and leaves
the cost unavailable, except `not_available`, which is omitted), `observed_model` (that request's reported model, with the same string, list or
`null` rule as the model result), and an optional `response`
according to `save_responses`. A failed sample with response text also has a
`response_preview` of up to 240 characters, whatever `save_responses` says.

For a profile run, `profiles[]` contains `name`, `description`, `summary`, and
per-case `samples`. Each sample has `case_id` and `quality_score`; concurrency-health samples also
have `concurrency`. Each profile also has `dataset_version`, and a concurrency
profile adds `by_concurrency` (one `concurrency` and `summary` per level).

Do not parse terminal tables. Prefer `valid_output_rate` for application
quality, `success_rate` for transport reliability, and `failure_category` for
automation decisions. Treat absent optional fields and `null` metrics as
unknown rather than zero.

## Baseline comparison JSON

`llm-preflight --diff BASELINE CURRENT --json --ci` writes a separate comparison
object: `ok`, `comparability`, `cost_comparability`, `warnings` and `models[]`. A compared row exposes
`latency_p95_delta_seconds`, `success_rate_delta`, `valid_output_rate_delta`,
`cost_delta_usd`, and `regressions`. An added model has `status: "added"` and
no regression by itself. A removed model has `status: "removed"` and counts as a
regression. Removed models come first in `models`, in the order of the baseline's
`models`. Incompatible results mark every row `incompatible`. A non-empty
`regressions` list makes `--ci` exit 1. So does a current result whose own decision is `fail`, for example because an added
model failed: `ok` is then `false` and `warnings` says so. When no model is in
both results, `warnings` holds `nothing was compared: no model is in both
results` and `ok` is `false`.

A current result whose own decision is `inconclusive` is not `ok` either:
`warnings` holds `the current result's own decision is inconclusive`, and `--ci`
exits 3 when nothing else is wrong, or 1 when something above also applies. A
`decision` that is not an object, or holds no known `state`, counts as
`inconclusive`. A result without a `decision` key, from an older version, is
compared on its metrics alone. A mock-only run is always `inconclusive`.

`NaN`, an infinite number or one too large for a float in `success_rate`,
`valid_output_rate`, `estimated_cost_usd` or `latency_seconds.p95`, in either
file, is refused: exit 2, or a tool error over MCP, and nothing is compared.

## Source audit JSON

`llm-preflight --audit-source PATH --json` writes a separate, uncapped audit
object. `root` is the resolved path; in it and in each reference `path`, a
byte of a name that is not UTF-8 is written as a backslash escape such as
`\xff`. A part of a path that looks like a credential, in `root` or any
`path`, is shown as `[REDACTED]`, so such a path does not open the file; a
locale name such as `sk-SK` is kept. `network_accessed` is always `false`,
`files_scanned` counts the selected files that were read as UTF-8 text,
`files_unreadable` the selected files that were not (such as UTF-16 files,
files the user may not read, or files over the size limit: 2 MiB for a `.py`
file, 16 MiB for any other) plus the folders that could not be listed, outside
the skipped ones, and `file_selection` names how
they were selected: `git` (tracked files, including initialized submodules,
plus untracked files `.gitignore` does not exclude, including those of an
untracked nested repository), `filesystem` (every file under the path) or
`file` (the named file). `file_selection_reason` is `null` except in
`filesystem` mode, where it says why Git did not select the files: Git is not
installed, Git could not list files (with Git's first error line, such as
"not a git repository"), or the path is ignored by its enclosing repository.
`coverage` holds the counts `found` (the length of `references`), `unknown`
(references with no snapshot row), `runtime_built` and `skipped`;
`unresolved[]` lists the runtime-built and skipped ones as `path`, `line`,
and `kind` (`runtime_built` or `skipped`), without their keys or values. Neither
changes `decision`. See
[what the scan reads](../guides/retirements.md#what-the-scan-reads).
Each `references[]` entry has `path`, `line`,
`provider`, `model`, pricing `status` and `confidence`, and a `retirement`
verdict. `model` is `null` when neither the bundled tables nor your overlay hold the name (see
[which model names are printed](../guides/retirements.md#which-model-names-are-printed)).
`confidence` is `official_snapshot`, `user_overlay` for a price from
your [overlay file](configuration.md#your-own-model-rows), or `unknown`; that
file itself is not audited. `findings` lists the references with unknown pricing or a retired,
retiring, stale or `alias_unmapped` verdict (an alias such as `gpt-4o-search-preview` with
dated snapshot rows but no safe single mapping, with its `alias_candidates`). `decision` (`fail`, `inconclusive`, `pass` or
`none`) is the worst retirement decision across all references and drives
the `--ci` exit code. A `pass` becomes `none` when the references with no
snapshot row outnumber those with a verdict; the exit code stays 0, and the
text report's first line says how many have no row. When a selected file could not be read or a folder could not be listed, it is
`inconclusive`, unless a retired model makes it `fail`. One exception applies
to the exit code when `files_unreadable` is 0: an `inconclusive` caused only by
`stale` rows on active models exits 0 unless you add `--require-fresh-data`
or one of those rows was reviewed more than 90 days ago
(a stale models data file row over a bundled retired or retiring one, or over
an ID the bundle reports as `alias_unmapped`, still exits 3). When `files_scanned` is 0, including when every
selected file was unreadable, the decision is `inconclusive`: an audit that read nothing has no evidence. `ok`
is `true` only when `decision` is `pass`. `next_commands`,
`retirement_snapshot`, `confidence` and `notes` complete the object.
`retirement_snapshot.valid_until` is the oldest bundled row's review date plus
30 days. The doctor `retirement.snapshot.valid_until` and the dry-run
`retirements.snapshot.valid_until` are the same calculation over the rows of
the selected models, and are absent when none has a non-retired row.

`call_sites` lists each [checked SDK call](../guides/retirements.md#calls-that-still-break-after-a-swap):
`path`, `line`, `provider`, `model`, `target_model` (both `null` when not
readable or not a listed model; `target_model` is also `null` when the call is
judged against several; with `--to` or the MCP `to`, a call of that provider
with an unreadable model has the chosen model as `target_model`), `target_reason`, `result` (`still_breaks`,
`needs_review`, `swap_only` or `ok`), `findings` and `not_checked`. A behaviour
row more than 30 days old adds `behaviour data` to `not_checked` and its review
date to `target_reason`. A finding
has `rule`, `effect` (`breaks` or `may_break`), `field`, `message`, `fix`,
`source_url`, `as_of` and `data_source`; it never holds the argument's value.
`call_summary` counts `found`, the four results, which add up to `found`, and
`files_not_parsed`. Neither changes `decision`.

A call also has `bundled` when a models data file is in effect, the bundled data
alone says `still_breaks` and the file says otherwise. It holds `target_model`,
`target_reason`, `result`, `findings` and `not_checked` as the bundle judges
them. `result` and `call_summary` follow the file.

## Preflight record

`llm-preflight attest RESULT` writes a portable record of a saved
schema-version-1 result. The record is an
[in-toto Statement v1](https://github.com/in-toto/attestation/blob/main/spec/v1/statement.md)
with the
[test-result v0.1 predicate](https://github.com/in-toto/attestation/blob/main/spec/predicates/test-result.md),
so `actions/attest` can sign it unchanged. It proves that a named check ran on
a contract and its routes; it does not certify production behaviour.

| Field | Meaning |
|---|---|
| `_type`, `predicateType` | `https://in-toto.io/Statement/v1` and `https://in-toto.io/attestation/test-result/v0.1`. |
| `subject` | Two ResourceDescriptors with a `sha256` digest: the benchmark config (`annotations.role: "config"`) and the saved result (`"result"`). A name is relative to the working directory, or the bare file name for a file outside it. |
| `predicate.result` | The saved decision, copied and never recomputed: `pass` is `PASSED`, `inconclusive` is `WARNED`, `fail` is `FAILED`. |
| `predicate.passedTests`, `warnedTests`, `failedTests` | One name per model and test, such as `openai:gpt-4.1-mini/strict-json-extraction`, or per model and prompt without tests (`provider:model/config-prompt`). In an inconclusive run every test that did not fail is listed as warned. |
| `predicate.url` | The GitHub Actions run attempt, `SERVER/OWNER/REPO/actions/runs/ID/attempts/N`. Absent for a local record. |
| `predicate.configuration` | Four ResourceDescriptors: `llm-preflight/contract` (`annotations.validatorVersion`), `llm-preflight/routes` (`annotations.routes`: `provider`, `model`, `pricingAsOf`, `observedModel` and `priceSource` for each resolved route; `observedModel` is the result's `observed_model` for that route, and `null` for a result without one; `pricingAsOf` is the review date of the route's price as `YYYY-MM-DD`, and `null` when there is none or the config's `as_of` is written any other way; `priceSource` is described in [price source](#price-source)), `llm-preflight/pricing`, and `llm-preflight/evidence`. The `llm-preflight/contract`, `llm-preflight/routes` and `llm-preflight/pricing` digests are the result's `provenance` fingerprints. The `llm-preflight/evidence` digest seals that provenance with the result's `selection_sha256`, `decision_state`, `blocking_warnings` and `cost_confidence`, so it differs from the result's `evidence_sha256`. |
| `llm-preflight/evidence` annotations | `checkedAt` (the run's timestamp, which freshness counts from), `runId`, `decision` (the result's decision without `safe_next_command`, which names a local path), `provenance` (the result's provenance with the sealed `selection_sha256`, `decision_state`, `blocking_warnings` and `cost_confidence`, and its `evidence_sha256` recomputed over them), `requests`, `selection` (the result's `selection` as `prompt`, `tests`, `environment`, `migrationCheck`, `smoke` and `repetitions`; `null` for a result without one), `selectionSha256` (the result's `selection_sha256`; `null` for a result without one), `costUsd`, `costConfidence`, `retirementSnapshot`, `claimsNotMade` (production behaviour, accuracy beyond the declared validators, safety, other accounts or regions), `origin` (`github-actions` or `local`), `ci` and `attestedBy`. |
| `ci` | The result's run-time `ci`, copied only when `attest` runs in the same GitHub Actions run: the same `repository`, `serverUrl`, `runId` and `commit` in its own environment. Otherwise `null`, the origin is `local`, and `attest` says why: no identity at all, a result that records none (run outside GitHub Actions or before 2.22.0), a malformed one, another run, or an `attest` outside the run. `attest` refuses a partial or malformed set of `GITHUB_*` variables in its own environment. |

`attest` refuses a result without schema-version-1 provenance, provenance that
does not match its `evidence_sha256`, and a result it could not attest
consistently, such as a `pass` decision without complete cost confidence or with
a failed test. It also refuses a `null` `valid_output_rate`, and a result whose
record would be larger than `verify` and `gate` read (below), writing nothing.
With `--config`, it also refuses a config
[the result did not run](../guides/proof-of-preflight.md). Without it, the
recorded config gets the same check once its `source_config_sha256` no longer
matches.
`attest --json` prints `path`, `record` and `origin_reason`, which says why
a record is local and is `null` for a GitHub Actions record.

`verify` and `gate` read a record file of at most 1 MiB, nested at
most 64 levels deep; any other file is refused before it is judged. 1 MiB is
1,048,576 bytes, counted as the file lies on disk.

### Verify JSON

`llm-preflight verify RECORD --json` reports integrity and freshness as
separate objects; neither implies the other.

- `integrity.ok` and `integrity.problems`: statement type, predicate type,
  subject and descriptor shape, the descriptor digests against the embedded
  provenance and its `evidence_sha256`, the result against the decision,
  the GitHub identity against `predicate.url`, and a `checkedAt` that is not
  after today. A `PASSED` record must come from a `pass` decision with
  complete cost confidence, no blocking warnings, and passed tests only.
  Each route's `provider`, `model` and `observedModel` must be a non-empty,
  printable string of at most 256 characters. A record is untrusted input,
  so text output shows any non-printable character in a record string or
  file name as its backslash escape (`\x1b`, `\n`), even when integrity
  fails; JSON output keeps the value, JSON-escaped. A string that is not
  valid Unicode text, such as a lone surrogate written as `\udcff` or a file
  name that is not UTF-8, is shown as its backslash escape in text, JSON and
  MCP output alike, so every report encodes as strict UTF-8.
- `integrity.subjects[]`: `name`, `role` and `state` (`matches`, `differs` or
  `absent`). Each subject is looked up relative to the working directory, then
  beside the record. A result that `differs` breaks integrity; a config that
  differs is reported only, because a later edit does not make the record
  dishonest. Only `verify`, which asks about a specific result
  file, compares subjects; the gate never reads them, because a pull request
  controls the files in its tree.
- `freshness`: `state` (`fresh`, `stale`, `superseded` or `unknown`),
  `checked_at`, `age_days`, `max_age_days`, `valid_until` and
  `retired_routes`. A record stays fresh through `valid_until`, `checkedAt`
  plus `--max-age-days` (default 30). It is `superseded` once the verifier's
  own retirement snapshot lists a checked route as retired. A Region-dated
  Bedrock model never supersedes a record, because the record's Region is not
  read.
- `routes[]`: `provider`, `model`, `observed_model` and `price_source` for
  each recorded route; `observed_model` is `null` when the record has none.
  `price_source` is the record's [price source](#price-source), and `null`
  when the record has none or holds a value not listed there.
- `repository` and `server_url`: the record's GitHub Actions repository and
  server, `null` for a local record.
- `retirement_snapshot` (the newest review date in the verifier's own snapshot), `result`,
  `record` (the record path), `origin`, `url` and `signature`, which is always "not checked here — use gh
  attestation verify".

### Price source

`priceSource` in a record, and `price_source` in verify and gate JSON, say
where a route's input and output prices came from. It is one of these fixed
values; the text in a config's `pricing_metadata.source` is never copied.

| Value | The input and output prices came from |
|---|---|
| `bundled` | the price table shipped with llm-preflight |
| `overlay` | a [models data file](configuration.md#your-own-model-rows) |
| `catalog` | a provider's live catalog |
| `owner` | the config: any other source, or none; also `pricing_tiers` on a route labelled `live catalog` or `openrouter routed` without `prompt_sizes` `"all"` |
| `null` | no usable price (also a price that leaves some input sizes unpriced), or a price labelled `official snapshot` for a model the attesting version does not bundle |

The value does not cover cache rates. A config's own cache rate that applies
on top of a bundled or models data row (see
[configuration schema](configuration-schema.md)) is not shown: the route still
reads `bundled` or `overlay`, although that rate can lower the cost, or make
known a cost that was unknown without it.

The value is written by `attest` from the result's pricing ledger, and a
config can set the ledger's label. `live catalog` or `openrouter routed`
written by a config reads `catalog` for any model, bundled ones too, unless
the route has `pricing_tiers` without `pricing_metadata.prompt_sizes` `"all"`:
tiers apply before the catalog rates, so it reads `owner`, even if calls above
the last tier's limit pay the catalog rate. With `"all"`, the tiers are taken as
the catalog's own.
`models overlay` written by a config reads `overlay` only for an unbundled
model, because `attest` does not read the models data file. No fingerprint
covers the value, so only a signature protects it. It never changes a `verify`
or `gate` outcome.

### Gate JSON

`llm-preflight gate [CONFIG] --records PATH... --json` decides offline whether
the current tree has a fresh passing record. It fingerprints `CONFIG` as a run
under the gate's selection flags would record it (`--env`, `--smoke`,
`--prompt`, `--tests`, `--migration-check`; by default a
default run),
with no credentials and no provider request, and reads each record file and
every `*.preflight.json` under each directory. It never follows a linked folder
there: when a link that is not to a file leads out of the given directories,
broken or not, the decision is `undecided` with `record_error`, also when its
target holds no records. The same holds for a link to a file the gate may not
reach, and for a folder that can be listed but not entered when the system
refuses to describe an entry in it that is not a `*.preflight.json` file.

| Field | Meaning |
|---|---|
| `decision` | `pass` (exit 0), `blocked` (exit 1) or `undecided` (exit 3). |
| `reason_code` | `fresh_pass`; when blocked, `no_record`, `foreign_record`, `selection_changed`, `contract_changed`, `routes_changed`, `prompt_changed`, `stale`, `superseded`, `inconclusive_record`, `failed_record`, `inconsistent_record`, `committed_record` or `local_record`; when undecided, `config_error`, `repository_unknown` or `record_error`. |
| `why`, `next` | The reason in one sentence and the numbered next steps, identical to the text output. |
| `records[]` | One entry per record with its own `verdict` (`pass` or a reason code), `reason`, `path`, `result`, `origin`, `run_id`, `repository`, `server_url`, `checked_at`, `age_days`, `valid_until`, `tests`, `blocking_warnings`, `retired_routes`, `routes` (as in verify JSON), `selection` (the record's, `null` when it has none), `selection_sha256` (the hash of that raw selection, `null` when the record has none), `contract_sha256` and `routes_sha256`. Fields the gate could not read are `null`, or empty lists. |
| `selection` | The selection the gate requires, in the record's form, with `repetitions` from the current config under it (`null` when the config cannot be fingerprinted). |
| `repository`, `server_url` | The repository whose records count, from `--repository OWNER/NAME`, else `GITHUB_REPOSITORY`, and its server, from `GITHUB_SERVER_URL`, else `https://github.com`. Both are `null` when no repository is known, or when `--repository` and `GITHUB_REPOSITORY` name different repositories; the gate is then `undecided` with `repository_unknown`. |
| `contract_sha256`, `routes_sha256` | The current tree's fingerprints under that selection; `null` when the config cannot be fingerprinted. |
| `config`, `max_age_days`, `retirement_snapshot`, `signature`, `network_accessed` | Inputs and the verifier's snapshot; `network_accessed` is always `false`. |

The newest record by `checkedAt` that comes from the expected repository,
ran the gate's selection, matches both fingerprints and the prompts the
config sends now (names, text and request options, in any order), and
carries a GitHub Actions identity decides; on equal age a non-passing record
wins. A record tracked by Git, a local record, a record from another
repository or server (`foreign_record`; owner, name and host compare without
regard to case, as GitHub does), an inconsistent record, a record for
another selection or another number of repetitions per prompt (or one that
records none), a record for other fingerprints and a record for other
prompts (`prompt_changed`, also for a record whose prompts carry no
`request_sha256`) never decides. The gate names the selection, and only a
record that ran exactly that selection counts: a record of a narrower run,
such as `--tests` with one cheap test or a `--smoke` run, cannot pass a gate
that requires a default run. The gate judges a record by its internal
consistency only, never by the files it names. One unreadable record makes
the gate `undecided`, because it could have been the newest; so does a
record that fails its integrity check when its unproven `checkedAt` is
missing or not older than the record that would decide. A config with `discovery`
cannot be fingerprinted offline and is `config_error`, as is a gate
selection the config cannot satisfy, such as an unknown `--prompt`. Give the
gate the selection flags CI passes to the run; an env file is not a selection
and needs no flag.
