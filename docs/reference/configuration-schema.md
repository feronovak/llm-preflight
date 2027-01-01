# Configuration reference

**Last reviewed:** 2026-12-22

Configurations are JSON. A config requires `models` or `discovery`, and either
one top-level `prompt` or one or more named `prompts`.

## Strict settings

Each JSON object must have unique keys, including objects inside a prompt,
environment or provider option. A duplicate key is a configuration error even
when both values are equal. Replay also checks the saved result and any current
source configuration it reads. Keep one value for each spending limit.

Every command that reads a config checks it before any request. An unknown
setting name, or a value of the wrong type, is a config error that names the
setting, such as `unknown setting 'request.max_token'` or
`'environments.ci.warmups' must be a non-negative integer, got "0"`: exit 2,
`gate` exits 3 with `config_error`, and an MCP tool returns an error. A number or
boolean written as text is the wrong type. `null` is accepted only for `name`,
`prompt`, `validation`, a model's `name`, `api_key_env`, `context_length`,
`max_output_tokens`, `created`, `owned_by` and `catalog_metadata`, a `discovery`
source's `api_key_env`, a price, `pricing_tiers` and a tier's
`up_to_input_tokens`, `pricing_metadata` and its keys, and the values `stop_on`
lists.

The settings in the tables below, and the model, discovery and prompt fields
named further down, are the whole list, together with the fields a catalog
writes on a model: `catalog_type`, `catalog_confidence`, `catalog_metadata`,
`capability_evidence`, `created`, `owned_by`, `context_length` and
`max_output_tokens`. The last two are the model's own limits: they are copied to
the result and do not limit a request. Set `request.max_output_tokens` for that.
`approvals` and `removals` are also accepted, as lists: `models approve` and
`models remove` of 2.x wrote them in a file of approved models. They approve and
change nothing in a run, and `retirement-pr` does not edit a JSON file that has
`approvals`. All `environments` and `aliases` are
checked, not only the selected ones, except that one with a name starting with
`_` is checked only when `models` or `--env` names it. Names starting with `_`
are yours, for notes, and are not checked. Nor is what is inside `headers`, `capabilities` and
`catalog_metadata`. Inside `provider_options` one thing is checked: with provider
sections, a key [beside them](configuration.md#provider-option-sections) is
refused.

With `--env`, the config with that environment over it needs the same required
settings as the file, and each of its prompts needs `name` and `prompt`;
`prompt_file` is not read inside an environment. Image paths in an environment
are read from the config file's folder, and checked only when `--env` selects
that environment.

`migrate` needs no prompt to report, so a file with only `models` is valid for it.
`pricing-refresh`, and planning a replacement in `migrate --output` or
`retirement-pr`, need a config that loads for a run. When they read the config,
all three refuse unknown settings, wrong types and the values in this list:

- `validation`, also in a prompt: an unknown rule or a wrong value
- `validation_fixtures`, also in a prompt: empty or malformed, without both a
  `pass` and a `fail` fixture, or without `validation` beside it
- `tools`: a malformed entry, or a bad or repeated name
- `stop_on`: an unknown word
- top-level `presets`: an unknown name, or a preset on a `provider_options` value
  that is not an object
- a model's `adapter`: an unknown name, or one on the
  [wrong provider](#adapter-names-by-provider)
- `request.retry.retry_on`, also in a prompt: an unknown word
- `timeout_seconds`: zero, negative, not finite or above `9223372036`
- `request.retry.initial_delay_seconds` and `jitter_seconds`, also in a prompt:
  above `9000000000` when `max_delay_seconds` is above it too and the config
  retries
- `warmups`, `repetitions` and `suite_repetitions`: negative or above `10^12`
- `max_output_tokens`, `max_tokens`, `max_attempts`, `max_requests` and a
  model's price: a whole number too large to compute with (about `1.8 × 10^308`)
- `concurrency`: below 1
- `profiles`: an unknown name
- a price in use: text, negative or not finite
- a tier list in use: a limit missing before the last tier, or not higher than
  the one before it

They leave the rest to the run, for example an unknown preset inside a prompt,
`provider_options` values such as `n: 2`, repeated model rows, `max_requests: 0`,
a negative cost limit and wrong `discovery` values.

## Top-level keys

| Key | Default | Meaning |
|---|---:|---|
| `name` | `llm-benchmark` | Label stored in results. |
| `env_file` | adjacent `.env.production` | Optional non-empty relative path to an env file within the configuration directory (a missing file loads nothing; `--doctor` reports `missing_file`). It records a path only; it never copies secrets. Shell values take precedence. |
| `prompt` | — | Single prompt when not selecting test profiles. |
| `models` | `[]` | Explicit model objects or alias strings. |
| `discovery` | `[]` | Provider-catalog sources. |
| `prompts` | `[]` | Named reusable custom prompt tests. |
| `profiles` | — | Built-in/custom test selector (string or list of strings); use `all` for built-ins. `--prompt` and `--tests` replace it. |
| `repetitions` | `5` | Measured runs per model for a single top-level prompt. Non-negative integer of at most `10^12`; a negative or larger value is a config error (exit 2; `gate` exits 3 with `config_error`). `0` loads, but a run of the top-level prompt is refused before any request, warmups included (exit 2), and `--dry-run` is refused the same way. |
| `suite_repetitions` | `1` | Repetitions of each case in selected test profiles. Non-negative integer of at most `10^12`; a negative or larger value is a config error (exit 2; `gate` exits 3 with `config_error`). `0` loads, but a run with a selected test that would get no measured request is refused before any request, warmups included (exit 2), and `--dry-run` is refused the same way. The `load` test still runs: it sends at least one request per concurrency level. |
| `warmups` | `1` | Per-model warmup calls; per profile when tests are selected. Non-negative integer of at most `10^12`; a negative or larger value is a config error (exit 2; `gate` exits 3 with `config_error`). |
| `concurrency` | `1` | Parallel calls for a top-level prompt. An integer of at least 1; 0 or less, or a value such as `null` or `"abc"`, is a config error (exit 2; `gate` exits 3 with `config_error`) before any request. |
| `timeout_seconds` | `120` | Provider connect/read timeout. A finite number above zero and at most `9223372036`. Separately, one request attempt ends as a `timeout` after 30 minutes, or after `timeout_seconds` if that is longer. |
| `request` | see below | Shared request options. |
| `validation` | non-empty | Top-level response checks. |
| `validation_fixtures` | — | Optional local accepted/rejected responses used by `--contract-check`; when set, include at least one `pass` and one `fail` expectation. |
| `tools` | `[]` | Optional canonical tool definitions checked locally for portable names, descriptions, and parameter schemas. They are not sent to providers by this release. |
| `presets` | `[]` | Shared provider-aware presets (list of strings). |
| `save_responses` | `false` | `true`, `false`, or `"failures"`. |
| `stop_on` | none | `api-error`, `test-fail`, or `any-fail`. `none`, `null`, `false`, `0` and `""` mean never stop. Any other value is refused (`gate` reports `config_error` and exits 3). |
| `fail_fast` | `false` | Legacy boolean equivalent to `stop_on: any-fail`. |
| `max_requests` | — | Reject a run whose retry-expanded request maximum exceeds this. A whole number too large to compute with is a config error. |
| `max_estimated_cost_usd` | — | Reject a run whose retry-expanded cost exceeds this. |
| `require_current_pricing` | `false` | Reject a paid run when any selected direct model or OpenRouter route has unknown, undated, or stale pricing. Mock fixtures are exempt. Use `--pricing-check` for remediation before running. |
| `aliases` | `{}` | Named model definitions. |
| `environments` | `{}` | Named shallow config overlays selected with `--env`. |
| `prompt_name` | — | Written by the tool into saved results after `--prompt`. |

## `request`

| Key | Default | Meaning |
|---|---:|---|
| `temperature` | `0` without `request` and `presets`; otherwise provider default | Sampling temperature, unless the model disables it. The value must be finite. Without `request` and `presets` a run sends temperature 0 with `max_output_tokens` 256; otherwise it is sent only when set, by the request or a preset such as `low-latency`. |
| `max_output_tokens` | `256` | Maximum generated tokens for native providers. A whole number; zero or less, or above 2^53, makes the cost unknown, and one too large to compute with is a config error. Gemini 4 models, `gemini-helium` included, instead refuse a limit of zero or less, or above 65,536, before any request. `max_tokens` is accepted for compatibility, and an explicit one wins over a preset's default. A custom prompt's limit overrides the run's limit under either spelling. Within one request, `max_output_tokens` wins. |
| `system_prompt` | — | Shared system instructions. |
| `input_images` | — | Explicit local PNG, JPEG, WEBP, or GIF fixtures for supported image-to-text routes. |
| `provider_options` | `{}` | Provider request body fields; one object or `{all, provider}` maps (`openai_compatible` is valid for a custom OpenAI-style endpoint). With such maps, any other key beside them is refused, except names starting with `_` ([how sections, `all` and presets combine](configuration.md#provider-option-sections)). On `anthropic` rows `speed` other than `standard` is refused. On `openai` rows with a bundled price, and on GPT-6, `service_tier` other than `default`, `standard` or `auto` is refused; GPT-6 and the bundled GPT-5.6 models also refuse `prompt_cache_retention` other than `30m`. On every route `max_tokens`, `max_completion_tokens` and `max_output_tokens` are refused; set `request.max_output_tokens`. A `service_tier`, `serviceTier` or `speed` that is sent and is not standard leaves the cost unknown unless `pricing_metadata.service_tier` names it. On an OpenRouter model, `service_tier: "default"` is added to a request that asks for no tier, any other `service_tier` and a tier endpoint in `provider.order` or `provider.only` count as not standard ([details](../guides/pricing-and-safety.md#openrouter-tiers)). On every route `model`, `messages`, `prompt` and `fallbacks` are refused, as are `input` and `instructions` with `adapter: openai_responses`, `system` on `anthropic`, `models` and `preset` on `openrouter` or a `base_url` on `openrouter.ai` or one of its subdomains (where a model ID with `@preset/` is refused too), and `contents`, `systemInstruction` and `system_instruction` on `gemini`: set the model in `models`, the prompt in `prompt` or your tests, and `request.system_prompt`. On every route `n` and `best_of` other than 1 are refused. On `gemini`, a `generationConfig.maxOutputTokens` that differs from it, a `generationConfig.candidateCount` other than 1, `generation_config`, `generationConfig.max_output_tokens` and `generationConfig.candidate_count` are refused too ([details](configuration.md)). |
| `retry` | two attempts | `true` (the defaults) or an object described below. |

For the `mock` provider only, `response` supplies the returned text when it is
not set on the model.

`input_images` is a non-empty list of objects with either a config-relative
`path` and matching `mime_type`, or a caller-provided base64 `data_url`. Paths cannot leave the configuration directory. The
tool checks the file header, dimensions, a 10 MiB byte limit, and a 20-million
pixel limit before sending a request. It records only the path, MIME type,
dimensions, source type, and a content hash. Printed plans never hold image
bytes. A result's `source_config` keeps a `data_url` written under
`environments` as it is, bytes included.
Use it with OpenRouter, `openai_compatible`, native OpenAI Chat Completions, xAI,
DeepSeek, Qwen, Z.ai (not `glm-5.3`) or Gemini. Anthropic, OpenAI Responses,
Moonshot, MiniMax, Mistral, Meta, Cohere, Foundry and Bedrock reject image
inputs before any request rather than silently dropping them.

`retry` accepts `max_attempts` (2), `initial_delay_seconds` (0.25),
`max_delay_seconds` (4), `backoff_multiplier` (2), `jitter_seconds` (0.1),
and `retry_on`, a list of the failures to retry. It defaults to `rate_limit`,
`timeout`, `transient_provider` and `network`, and also takes `provider_error`,
`credentials`, `not_found` and `unsupported_parameter`; any other word is
refused. `[]` retries nothing. A `max_attempts` too large to compute with is a
config error. No wait is longer than `9000000000` seconds (about 285 years),
including one the multiplier grows past that. A first wait that would be longer
is refused: `initial_delay_seconds` or `jitter_seconds` above that limit while
`max_delay_seconds` is above it too. This does not apply when `max_attempts` is
1 or less or `retry_on` is `[]`, because such a config never waits.

## `models` and `discovery`

A model requires `model`; `provider` defaults to `openai_compatible`. Useful
optional model fields are `name`, `adapter`, `base_url`, `api_key_env`, `api_version`,
`headers`, `input_cost_per_million`, `output_cost_per_million`,
`cached_input_cost_per_million`, `cache_write_input_cost_per_million`,
`pricing_tiers`, `max_tokens_parameter` (`max_tokens` or
`max_completion_tokens`, nothing else), and
`supports_temperature`. `adapter` is one of `openai_responses`,
`openai_compatible_chat`, `openrouter_chat`, `xai_chat`, `cohere_chat`,
`anthropic_messages` or `gemini_generate_content`; a chat route needs none. A price in use must be a finite number of zero or more (`null` means not set); anything else is [refused before any model request](../guides/pricing-and-safety.md). A whole number too large to compute with is refused when the config loads, even where a bundled price would replace it. An owner price needs `input_cost_per_million` and `output_cost_per_million` together. If you supply only a cached-input rate, every model with a bundled cached-input rate uses the bundled rate instead. If the bundled row omits the rate, the owner rate stays in effect. If the row explicitly marks it unknown (`qwen4-max`, `qwen4-35b-a3b`), the rate stays unknown. Owner `pricing_tiers` without both prices are replaced by the bundled row's tiers, or dropped where the row has none (for example `gpt-4.1`). Dry run and doctor warn when this happens. An owner `cache_write_input_cost_per_million` still applies for a model whose bundled row has no cache-write rate. The exception is `qwen4-max`, whose row marks the write rate unknown: there an owner write rate needs `input_cost_per_million` and `output_cost_per_million` with it. When setting explicit prices, also set
`pricing_metadata` with at least `source` and ISO-8601 `as_of`; otherwise
`--pricing-check` reports the price as undated. `pricing_metadata.service_tier` names the service tier your prices are for, such as `priority`; without it, a request for a tier other than standard has no known cost. With a tier other than standard named there, the cost is known only for requests that send that tier or, on an OpenRouter model, name [only endpoints of that tier](../guides/pricing-and-safety.md#openrouter-tiers) in `provider.order` and `provider.only`; a `flex` price for named endpoints also needs `provider.only` or `allow_fallbacks: false`. A `:nitro` suffix on an OpenRouter model counts as asking for `priority`. `pricing_tiers` is an ordered per-request price list;
a tier applies up to its `up_to_input_tokens`, and the next tier above that.
A tier takes only `up_to_input_tokens` (a whole number of one or more) and the
four `*_cost_per_million` rates. Only the last tier may leave out the limit or
set it to `null`, and each limit must be higher than the one before it. Above a
last tier's limit, the model's own rates apply, so without its own input and
output price such a model's pricing is `unknown`. `pricing_metadata` takes only `source`,
`source_url`, `as_of`, `refreshed_at`, `confidence`, `service_tier`, `scope` and
`prompt_sizes` (`"all"` on a catalog price whose
[prices by prompt size and hour](../guides/pricing-and-safety.md#pricing-confidence)
and cache-write prices were read),
each a string or `null`.
`official snapshot` is reserved tool-owned provenance: use another source label
for a user-supplied price, because a matching bundled snapshot is refreshed on
package upgrade.
`capabilities` is advanced provider metadata, and most users should not set it
manually. Mock
models also accept `response`, `latency_seconds`, and `ttft_seconds` for
deterministic local fixtures.

### Adapter names by provider

A model without `adapter` always loads. A model that names one loads only with a
provider in the same row; any other pair is a config error, refused before any
request: exit 2, `gate` exits 3 with `config_error`, and an MCP tool returns an
error.

| Provider | `adapter` names that load |
|---|---|
| `openai`, `openrouter`, `xai`, `deepseek`, `qwen`, `zai`, `openai_compatible` (or no provider) | `openai_responses`, `openai_compatible_chat`, `openrouter_chat`, `xai_chat` |
| `anthropic` | `anthropic_messages`; also `openai_responses` when `base_url` is another host |
| `gemini` | `gemini_generate_content`; also `openai_responses` when `base_url` is another host |
| `cohere` | `cohere_chat` |
| `moonshot`, `minimax`, `mistral`, `meta`, `foundry`, `bedrock` | `openai_compatible_chat` |

The three chat names send the same request on the providers in the first row.
This check does not apply to `mock`, `typesafe` or any other provider name; the
rules for provider names are above.

Several `models` entries may share a provider and model, for example one model
through the public API and through a gateway `base_url`. Each is planned,
priced and run as its own row, and the result, `--diff` and `--replay` tell
them apart by `name` (default: the model ID), so give each a distinct `name`. Two
entries with the same provider, model and `name` are refused with one `error:`
line naming both (exit 2) before any request; `gate` reports `config_error`.
The `Models:` line and the report rows add
` (name)` only to entries that share a provider and model. A `discovery` row
for a model that is already planned is skipped and adds a
`discovery_duplicate` configuration warning.

Supported provider names are `openai`, `anthropic`, `gemini`, `xai`,
`openrouter`, `deepseek`, `qwen`, `zai`, `moonshot`, `minimax`, `mistral`, `meta`, `cohere`,
`foundry`, `bedrock`, `typesafe`, `openai_compatible`, and `mock`.
A model with `adapter: openai_responses` may use any other name. Without that
adapter, live runs, `--dry-run`, `--doctor` and MCP refuse any other name.
`openai_compatible` (also the provider of a model that names none) and any other
name used with that adapter have no default `base_url`, so the model must set
one; without it, the same commands and tools refuse the config and no model is
sent a request.

Native `zai`, `foundry` and `bedrock` text runs are supported; their catalogues
are not implemented, so they cannot be `discovery` providers.
`foundry` requires `base_url` (`https`, ending `/openai/v1`) and accepts an
optional `deployment` (1-64 ASCII letters, digits, `.`, `_`, `-`; defaults to
`model`), an optional `deployment_type` (`global`, `data_zone` or `regional`;
selects which bundled price applies), and refuses `api_version`. See
[native provider checks](../guides/native-providers.md#microsoft-foundry).
`bedrock` requires `base_url` (`https://bedrock-runtime.<region>.amazonaws.com/openai/v1`)
and a `model` that is an inference-profile ID, not an ARN; its key defaults to
`AWS_BEARER_TOKEN_BEDROCK`. See
[native provider checks](../guides/native-providers.md#amazon-bedrock).
TypeSafe Jev models are catalogue-visible typed-decision routes and are not
eligible for the generic text smoke adapter. A discovery object requires
`provider` and positive `limit`; it can also set case-insensitive regex
`include`/`exclude`, `sort`, `output_modalities`, `require_parameters`,
`base_url`, `api_key_env`, `api_version`, and `headers`. `output_modalities`
and `require_parameters` are OpenRouter catalog filters.

### Unusable `base_url`

Live runs (a config, `--quick` or `--replay`) and `--dry-run` exit 2,
`--doctor` exits 1 and MCP refuses the config when a model's `base_url` is one
of these. No model is sent a request, and the message names the model without
quoting the URL:

- masked (`[REDACTED]`)
- not a valid `http` or `https` URL with a host: a bad port, or whitespace or a
  control character anywhere but at the start, included
- with a non-ASCII character in its path or query; percent-encode it (`é` is
  `%C3%A9`)
- a host name a request cannot carry: one with a character outside Latin-1
  (write its `xn--` form), an empty or over-long label, a space (a no-break
  space included), or a percent-encoded control character or stray colon
- empty, for a provider that has a default one
- with a user name or password
- a non-public IP address, `localhost` or a name ending `.localhost`
- plain `http` when a key or credential header is sent, the provider's default
  key included

A `discovery` source needs a `base_url` when its provider has no default one,
such as `openai_compatible`; an empty one counts as missing. A source whose
`base_url` is one of these is refused too, without quoting the URL. A run,
`--dry-run`, `--catalog`, `--pricing-check`, `--doctor` and MCP `run_preflight`
check every source before they read the first one, so one refused source means
that none is read; `pricing-refresh` does the same for the sources it reads.
See [configuration](configuration.md#openai-compatible-endpoints) for the exit
codes.

`mock` sends nothing, so it may name `localhost` or any port. No host name is
looked up: a name that resolves to a private address, or does not resolve,
still fails for that model only, after the other models were sent their
requests.

## `prompts`, validation, aliases, and environments

Each prompt requires a unique `name` that does not reuse a built-in test-pack
name, and either non-empty `prompt` or a relative
`prompt_file` within the config directory. Optional keys are `description`,
`system_prompt`, `request`, `validation`, `validation_fixtures`, and `presets`.

Validation supports non-empty `contains`, `regex`, `exact`, `golden`, `json_schema`,
`json_set`, `json_object`, `json_array`, `exact_count`, `allowed_values`, `numeric_answer`,
`numeric_tolerance`, `max_chars`, and `no_markdown`. `exact` is a string that is
not empty or only spaces, so write `"1"`, not `1`. `golden` and each
`allowed_values` entry must not be empty or only spaces. `numeric_answer` is a finite
number, and `numeric_tolerance` a finite number of zero or more. A prompt whose own
`validation` is absent or `null` takes the top-level `validation`, under
`--prompt`, `--tests` and `profiles` alike; with no top-level one, or with `{}`
on the prompt, it means non-empty output. Every validation rejects an empty or
whitespace-only response. `exact_count` requires `json_array`, and
`numeric_tolerance` requires `numeric_answer`. `json_schema` is strict raw JSON
by default. Set `"allow_fenced_json": true` alongside it only when the deployed
consumer accepts exactly one complete Markdown-fenced JSON block; surrounding
prose is allowed, but multiple blocks and unfenced prose objects still fail.
`consumer` may declare the deployed JSON consumer as `raw_json`, `fenced_ok`,
`prose_tolerant`, `first_fenced_block`, or `first_json_value`; it records
contract-only failures without weakening the configured validator, and rejects
a response the declared consumer cannot parse even if that validator otherwise
passes. The two `first_*` policies intentionally model consumers that choose
the first matching payload; use them only when that is the deployed behavior.
`json_set` checks an object key as an unordered array with no duplicate values,
for example `{"json_set":{"key":"exclude","expected":[2,3,4]}}`.
`golden` is a deterministic trimmed,
case-insensitive expected-answer check.
Unknown validation keys are rejected before a benchmark can run. A `regex` that
does not compile is a config error (exit 2; `gate` exits 3 with `config_error`). The supported
JSON Schema subset handles object `required`/`properties`, arrays and item
limits, primitive `type`, and `enum`. Every schema node must declare one of the
supported types; a missing or misspelled type is a configuration error rather
than a silently ignored constraint. The exact output-schema keywords are
`type`, `properties`, `required`, `items`, `minItems`, `maxItems`, `enum`,
boolean `additionalProperties`, and inclusive numeric `minimum`/`maximum`.
Unsupported keywords are rejected recursively before planning or requests,
including annotations such as `description`. Object rules require an object;
item rules require an array. Item bounds are nonnegative integers with
`minItems <= maxItems`; enums are nonempty arrays whose values satisfy the
schema. `additionalProperties: false` forbids undeclared keys at that object;
`true` or omission permits them. Schema-valued additional properties are not
supported. Numeric bounds require number/integer nodes and finite numeric
values, excluding booleans; `minimum` must not exceed `maximum`. Non-finite
numeric outputs are invalid. All rules apply recursively. References,
composition, exclusive bounds, and other keywords remain unsupported. This
is a bounded subset, not full JSON Schema compliance. Canonical tool definitions
have their own separate subset described below.

`aliases` maps a name to a model object; use its name in `models`. An
`environments` item is a shallow overlay—its top-level keys replace the base
config, including a complete `request` object when supplied. The `--env`
overlay applies before the env file is chosen, so its `env_file` replaces the
base one; `--env-file` and `--no-env-file` still override both.

See [configuration examples](configuration.md) and the checked-in example JSON
files for complete runnable examples.

## Contract fixtures and tools

`validation_fixtures` exercises the configured deterministic validator without
loading credentials or contacting a provider. Each item has exactly `name`,
`response`, and `expect`, where `expect` is `pass` or `fail`. A fixture list
must contain at least one of each expectation, so it can catch an overly weak
contract as well as an overly strict one. Put fixtures at the top level for a
top-level prompt, or beside a named custom prompt. `--contract-check` checks
them all; `--prompt` narrows it to one custom prompt. A benchmark refuses to start before provider work when any
configured fixture, top-level or in a custom prompt, fails.

`tools` is a local canonical declaration, not an implicit tool-calling request.
Each entry has exactly `name`, `description`, and object-shaped `parameters`.
The supported schema subset is `type`, `properties`, `required`, `items`,
`enum`, and boolean `additionalProperties`; unsupported keys are rejected to
avoid claiming portability the providers may not share.
A parameter `type` is one supported JSON Schema type string; a list such as
`["string", "null"]` is a config error (exit 2; `gate` exits 3 with `config_error`).

## Models data file

The [overlay file](configuration.md#your-own-model-rows) is JSON of at most
1 MiB with `schema_version` (`1`) and the optional objects `retirements` and
`prices`, each `{provider: {model: row}}`, and `behaviours` and `call_rules` for
the [call-site check](#call-rules-and-behaviours). Unknown keys, unknown
providers and duplicate keys are errors.

Every row needs `as_of` (`YYYY-MM-DD`, not in the future) and `source_url`
(`https`, no spaces), and may carry `note`, a string the tool ignores. Model
keys, `replacement` and `routes_to` match `[A-Za-z0-9][A-Za-z0-9._:/@-]*`.

| Retirement row key | Meaning |
|---|---|
| `status` | Required: `active`, `deprecated` or `retired`. |
| `retirement_date` | `YYYY-MM-DD`. |
| `replacement` | The model ID the provider names. |
| `redirected`, `routes_to` | `true` and the target ID for an alias that routes elsewhere. |
| `regions` | `bedrock` only: a list of `{regions, status, retirement_date}`, all three required. |

A retirement key is matched like a model ID: lower case, last path segment and,
for Bedrock, the base ID without its profile prefix. Two keys that match the
same model are an error. A price key is matched as written.

| Price row key | Meaning |
|---|---|
| `input_cost_per_million`, `output_cost_per_million` | Required, USD per million tokens, zero or more. |
| `cached_input_cost_per_million`, `cache_write_input_cost_per_million` | A rate, or `null` for published as unknown. An absent cached rate bills cached tokens at the input rate. |
| `pricing_tiers` | A list of rate objects, each with input and output rates and `up_to_input_tokens`, a whole number of one or more that rises from tier to tier. Only the last may leave it out. |
| `change` | Rates that apply from the date in `from`. |

`foundry` price rows are refused, because a Foundry price depends on the
deployment type; set the price in the config.

### Call rules and behaviours

A `behaviours` row says what one model accepts. It needs `as_of` and, per rule,
`accepts` and `source_url` (`note` is optional). An overlay row replaces the
whole bundled row. A rule the row leaves out is reported as not checked. An
overlay row changes the call-site check only: a paid run refuses settings by the
[bundled rows](../guides/native-providers.md#claude-request-checks).

An `argument_values` entry may also carry `refused_with` (llm-preflight 2.34.1 or
later; 2.34.0 refuses the file), for accepted values the model refuses next to
another argument:
`{"accepted": ["disabled"], "argument": "output_config.effort", "values":
["xhigh", "max"], "source_url": "https://..."}`. All four keys are required. When
the other argument cannot be read, the call is listed as not checked. An overlay
row that replaces a bundled one without it drops that check.

Three more fields need llm-preflight 3.0.0 or later; 2.34.1 and older refuse a
file that uses them. A row or rule without them keeps working, without those
checks.

- `refused_with` on a `last_message_role` entry, for a last turn the model takes
  but not beside another argument:
  `{"argument": "output_config.format", "sdk_argument": "output_format",
  "source_url": "https://..."}`. `sdk_argument` is optional and only ever
  `may_break`.
- `limits` on an `argument_values` entry, for a number that is bounded beside
  some accepted values:
  `{"accepted": ["enabled"], "argument": "thinking.budget_tokens", "minimum":
  1024, "below": "max_tokens", "source_url": "https://..."}`. These five keys are
  required. Under `minimum` is `breaks`; not below the argument `below` names is
  `may_break`. The optional `below_certain` (`true` or `false`, default `false`)
  says nothing can allow that, so it is `breaks`. When `argument` is
  `thinking.budget_tokens`, leaving it out beside an accepted value is
  `breaks`, or `may_break` when that value may change.
- `turned_on` on a `reads_first_block` rule, for the warning on a swap that turns
  default thinking on (table below). A file that redefines `first_block_read`
  without it drops that warning.

A behaviour row whose `as_of` is more than 30 days old never reports a call as
`ok` or `swap_only`.

```json
{
  "schema_version": 1,
  "behaviours": {
    "anthropic": {
      "claude-example-9": {
        "as_of": "2026-12-23",
        "assistant_prefill": {
          "accepts": false,
          "source_url": "https://platform.claude.com/docs/en/build-with-claude/working-with-messages"
        }
      }
    }
  }
}
```

`call_rules` is `{provider: {api: {rule: fields}}}`. An overlay may add a rule,
but not change the `match` or `arguments` of a bundled one. Every rule needs
`match`, `arguments` (names, or `name.key`), `message` and `fix`; `effect` is
`breaks` (default) or `may_break`.

| `match` | Reports | `accepts` in a row | Extra fields |
|---|---|---|---|
| `argument_values` | a value outside the accepted ones | `true`, or `{argument: [values]}` for every argument | `accepted_effect`, to report accepted values too |
| `arguments_together` | all arguments passed | `true` or `false` | |
| `last_message_role` | the last message has a listed role | `true` or `false` | `roles` (required) |
| `reads_first_block` | `content[0]` is read | `true` when the reply starts with text by default | `on_values`, `off_values` of the first argument; `off_only_without` (`{off value: argument}`: off only when the call does not pass it); `forced_by` (the name of the `argument_values` rule, of the same provider and API, that tests the forced choice; any other name is refused), `forced_values` and `forced_with` (thinking values under which a forced reply starts with the call); `turned_on` (`{field, message, fix, source_url, as_of}`, all required: a `may_break` reported when a swap turns default thinking on and the call passes `field`; without it there is no such finding) |

