# Configuration

**Last reviewed:** 2026-12-22

## Models and providers

Every `models` entry has the same basic shape. Replace `provider-model-id`
with the exact reviewed ID your application uses:

```json
{
  "name": "label-in-reports",
  "provider": "openai",
  "model": "provider-model-id"
}
```

| Provider | Default API key variable |
|---|---|
| `openai` | `OPENAI_API_KEY` |
| `anthropic` | `ANTHROPIC_API_KEY` |
| `gemini` | `GEMINI_API_KEY` |
| `xai` | `XAI_API_KEY` |
| `openrouter` | `OPENROUTER_API_KEY` |
| `deepseek` | `DEEPSEEK_API_KEY` |
| `qwen` | `DASHSCOPE_API_KEY` |
| `zai` | `ZAI_API_KEY` |
| `moonshot` | `MOONSHOT_API_KEY` |
| `minimax` | `MINIMAX_API_KEY` |
| `mistral` | `MISTRAL_API_KEY` |
| `meta` | `MODEL_API_KEY` |
| `cohere` | `COHERE_API_KEY` |
| `foundry` | `FOUNDRY_API_KEY` |
| `bedrock` | `AWS_BEARER_TOKEN_BEDROCK` |
| `typesafe` | `TYPESAFE_API_KEY` |
| `openai_compatible` | configured with `api_key_env` |

Release 2.23.0 adds the `moonshot`, `minimax`, `mistral`
and `cohere` rows, and 2.29.0 adds the `meta` row. Their current native adapters
support text only. See
[native provider checks](../guides/native-providers.md) for exact IDs,
reasoning settings, public endpoint scope and bounded source examples.

`typesafe` discovers Jev for catalogue review. Jev returns typed decisions
rather than generated text, so it is not eligible for a generic text smoke.
Use `qwen` for Alibaba Model Studio's OpenAI-compatible chat route. The
default endpoint is the international compatible-mode URL, which matches the
bundled USD snapshots. A China Beijing endpoint remains valid by setting
`base_url`; the checked-in Qwen-VL example does that. Bundled public-route
prices do not apply to a different endpoint; supply reviewed deployment prices
when a cost gate requires them. The existing
`openai_compatible` plus `DASHSCOPE_API_KEY` form also remains valid.
For account-specific Qwen endpoints, reasoning limits and a bounded native
smoke, see [direct GLM, DeepSeek and Qwen checks](../guides/native-providers.md#direct-glm-deepseek-and-qwen-checks).

Use `zai` for GLM-5.3 on the standard Z.ai Chat Completion endpoint,
`https://api.z.ai/api/paas/v4`. Its native price snapshot does not apply to
Coding Plan quotas or OpenRouter's `z-ai/glm-5.3` route. Reasoning is always
enabled; select `low`, `high`, or `max` through
`request.provider_options.zai.reasoning_effort`. The native adapter rejects
unsupported efforts and image inputs for this text-only model.

Override endpoint and authentication details with `base_url`, `api_key_env`,
and `headers`. Use `provider_options` inside `request` only when normalized
settings such as temperature and system prompt are insufficient.

Set the output limit with `request.max_output_tokens` only, as a positive whole
number; zero, a negative number or a number above 2^53 makes the cost unknown, and anything that is not
a whole number, `null` included, is [refused](configuration-schema.md#strict-settings). Gemini 4
models, `gemini-helium` included, instead refuse a limit of zero or less, or
above 65,536, before any request. On Chat Completions
routes, a model's `max_tokens_parameter` chooses the field name it is sent as:
`max_tokens` or `max_completion_tokens`. Any other value is refused before any
request. With `adapter: openai_responses` the limit is always sent as
`max_output_tokens`, so leave the setting out. `max_tokens`,
`max_completion_tokens` and `max_output_tokens` in `provider_options` are
refused on every route before any request, because the cost estimate would not
count them. On `gemini`, `generationConfig.maxOutputTokens` is refused unless it
equals `request.max_output_tokens`, and `generationConfig` must be an object. The
snake_case `generation_config`, `generationConfig.max_output_tokens` and
`generationConfig.candidate_count` are refused.

Some `provider_options` keys would replace the planned model or prompt, so they
are refused before any request: `model`, `messages`, `prompt` and `fallbacks`
(fallback models) on every route,
`input` and `instructions` with `adapter: openai_responses`, `system` on
`anthropic`, `models` (fallback models) and `preset` (which can set a model or
system prompt) on `openrouter` or a `base_url` on `openrouter.ai` or one of its
subdomains, and `contents`, `systemInstruction` and
`system_instruction` on `gemini`. On those OpenRouter routes a model ID with
`@preset/`, in any letter case, is refused too, because it names the same kind of
preset. Set the model in `models`, the prompt in `prompt` or your tests, and the
system prompt in `request.system_prompt`.

A request asks for one completion. `n` and `best_of` in `provider_options`, and
`generationConfig.candidateCount` on `gemini`, are refused before any request
unless they equal 1, because only one completion is priced and checked. `meta`
refuses any other `n` too, and `moonshot` refuses `n` entirely.

For normal benchmarks, enter only the provider and model ID you intend to use.
Do not copy catalogue internals such as `catalog_type`, `catalog_confidence`,
or `adapter` into your JSON. Set `adapter` only where a route needs it:
`gpt-5.6-cyber`, `gpt-6-cyber`, `gpt-6.2-cyber`, `gpt-daybreak-blue-latest` and
`gpt-daybreak-red-latest` are served only on the Responses API, so they need
`"adapter": "openai_responses"`.

Bundled prices are resolved when available. An unlisted model stays unpriced
until reviewed rate evidence is supplied; do not copy zero prices into a live
model merely to silence a warning. See [pricing and safety](../guides/pricing-and-safety.md).

## Your own model rows

The prices and retirement rows are data shipped with the package. To correct a
row, or add a model it does not list, write `.llm-preflight/models.json` in the
directory you run in, or pass `--models-data FILE`, which replaces that default
file. No parent directory is searched. With `--ci`, only a file named with
`--models-data` can clear a bundled [retirement](../guides/retirements.md#exit-codes)
or a [breaking call](../guides/retirements.md#calls-that-still-break-after-a-swap),
or re-date a bundled row reviewed more than 90 days ago.

```json
{
  "schema_version": 1,
  "retirements": {
    "openai": {
      "my-model": {
        "status": "deprecated",
        "retirement_date": "2027-03-01",
        "replacement": "my-next-model",
        "as_of": "2026-12-23",
        "source_url": "https://example.com/deprecations"
      }
    }
  },
  "prices": {
    "openai": {
      "my-model": {
        "input_cost_per_million": 1.0,
        "output_cost_per_million": 4.0,
        "as_of": "2026-12-23",
        "source_url": "https://example.com/pricing"
      }
    }
  }
}
```

The [schema](configuration-schema.md#models-data-file) lists every key.

- A row here replaces the whole bundled row with the same provider and model.
  Retirement and price rows are separate, and no field is merged.
- A price in the config, or from a live catalog, still wins over a price row. A
  custom `base_url` voids a price row as it voids a bundled price.
- A row goes stale 30 days after its `as_of`, like a bundled row, so an override
  cannot last silently. The text about a stale row names this file, as does the
  note on an old row with an announced retirement, which stays `retiring`.
- Output says which layer answered (`data_source`). Where a row turns a bundled
  `retired` or `retiring` into a pass, text output says so and `--doctor` warns. An alias
  that the bundle does not map (such as `gpt-4o-search-preview`) is the
  exception: a row for it replaces that result with no `Overlay:` line, also
  when the dated rows it could stand for are retired. Under `--ci`, an `active`
  row, fresh or stale, in the default file still exits 3, and the exit line names
  the model; in a file named with `--models-data` a fresh `active` row exits 0
  and a stale one exits 3.
- The `next_command` of a retirement verdict, the follow-up commands
  `migrate` prints, and a result's `safe_next_command` when the config path is
  known, repeat a file named with `--models-data`, so running one reads
  the same rows. The default file found by itself is not named. A part of the
  path that looks like a credential is masked there, and that command does not
  run as printed. The path is not part of an approval receipt.
- Other output that names it as the models data file, and a usage error that
  repeats it, show such a part as `[REDACTED]` too; the file is still read.
- An invalid file exits 2 (an MCP tool returns an error). It is never ignored.
- An approval receipt stops matching when a row starts or stops answering for a
  selected model. Rows for other models do not change the receipt, with two
  exceptions: a row for a selected model's named replacement changes it when it
  changes that replacement's status, and the dated rows a selected alias
  resolves through count as that model's rows.
- The main command (audit, doctor, dry run, pricing check, runs),
  `migrate`, the retired-model warning of `init` (the default file only), the
  MCP tools `audit_source`, `validate_config`, `dry_run_plan`,
  `migrate_plan` and `run_preflight`, and the Action's `preflight` mode read it.
  `attest`, `verify`, `gate`, `retirement-pr`, `report` and
  `pricing-refresh` do not: a file in a pull request
  must not clear the gate that judges it, or lower the cost an approval binds.
  Those commands keep the bundled rows. `attest` still seals results of a run
  that was costed with the file.
- `--diff` reads no model rows.

For CI to see the file, commit it. If `.llm-preflight` is in your `.gitignore`,
run `git add -f .llm-preflight/models.json`.

## Reuse an existing project env file

Set a config-relative `env_file` to reference an existing local file without
copying credentials. The reference cannot escape the configuration directory;
shell values still take precedence. `--env-file PATH` explicitly overrides it,
and `--no-env-file` disables all env-file loading. `--doctor --json` reports
credential provenance as `shell`, `env_file`, or `missing`, plus the selected
file status: `present`, `missing_file`, or `not_checked` when file loading was
disabled. It never prints credential values.

```json
{
  "env_file": "credentials/team.env",
  "models": [{"provider": "openai", "model": "gpt-5.4-mini", "api_key_env": "TEAM_OPENAI_KEY"}]
}
```

### OpenAI-compatible endpoints

For vLLM, LiteLLM, a hosted Ollama service, or another OpenAI-style proxy, use
the `openai_compatible` provider and supply its endpoint explicitly. Keep a
key in an environment variable when the proxy requires one.

```json
{
  "prompt": "Reply with exactly: ok",
  "models": [{
    "name": "local-llama",
    "provider": "openai_compatible",
    "model": "llama3.1",
    "base_url": "https://llm.example.com/v1"
  }],
  "validation": {"exact": "ok"},
  "warmups": 0,
  "repetitions": 1
}
```

If the endpoint needs a key, add `"api_key_env": "PROXY_API_KEY"` and set it
in `.env.production` or your shell. The endpoint must be an HTTP(S) URL on a
public host and is checked before requests are made; direct loopback and private
network endpoints are intentionally rejected. A route that sends a credential
must use `https`: that is `api_key_env`, or a `headers` entry whose name contains
`auth`, `key`, `token`, `secret`, `password` or `cookie` (for example
`Authorization`, `X-Api-Key` or `X-Trace-Token`). The error names the field. A
model route that breaks the rule is an
[unusable `base_url`](configuration-schema.md#unusable-base_url): a live run and
`--dry-run` exit 2, `--doctor` reports a failed check (exit 1), MCP refuses the
config, and no model is sent a request. A `discovery` source that breaks the
rule is refused as described below. A route with no credential may still use
`http`.

A `discovery` source needs a `base_url` when its provider has no default one,
such as `openai_compatible`; an empty one counts as missing. A source is refused
when its provider cannot be discovered, its `limit` is missing or below 1, its
`base_url` is missing or
[unusable](configuration-schema.md#unusable-base_url), the variable that holds
its key is not set (`api_key_env`, or the provider's default one; a `gemini`
source always needs a key), or its `include` or `exclude` is not a valid regular
expression. The benchmark, `--dry-run`, `--catalog`, `--pricing-check`,
`--doctor` and the MCP `run_preflight` tool check every `discovery` source before
they read the first one. When one is refused, no source is read and nothing is
sent: the benchmark, `--dry-run`, `--catalog` and `--pricing-check` exit 2,
`run_preflight` returns an error, and `--doctor` reports a failed check (exit 1).
`pricing-refresh` also checks every source it reads before the first one and
exits 2 for a refusal; it reads them without a key, so an unset key variable does
not refuse one. The read-only MCP tools `validate_config` and `dry_run_plan`
return an error for any config with `discovery`.

A `discovery` row for a provider and model that `models` or an earlier source
already plans is skipped, whatever its `name`, and the plan and the result carry
a `discovery_duplicate` configuration warning naming the entry that keeps the
model. Only `models` entries can share a provider and model; see
[configuration schema](configuration-schema.md).

## Image-to-text input fixtures

Use `request.input_images` to preflight an existing text or JSON response
contract that depends on a supplied image. This checks the integration shape;
it does not rate image quality, prompt faithfulness, or models.

```json
{
  "prompt": "Read the order number and return JSON.",
  "request": {
    "input_images": [
      {"path": "fixtures/order.png", "mime_type": "image/png"}
    ],
    "max_output_tokens": 100
  },
  "models": [{
    "name": "qwen-vl",
    "provider": "openai_compatible",
    "model": "qwen3-vl-plus",
    "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "api_key_env": "DASHSCOPE_API_KEY"
  }],
  "validation": {
    "json_schema": {
      "type": "object",
      "required": ["order_number"],
      "properties": {"order_number": {"type": "string"}}
    }
  }
}
```

The path must be relative to the config and cannot escape its directory. PNG,
JPEG, WEBP, and GIF inputs are supported up to 10 MiB and 20 million pixels.
The declared MIME type must match the file header. LLM Preflight stores a
content hash and dimensions, never image bytes, in results. OpenRouter and
OpenAI-compatible chat routes receive OpenAI multipart image content; Gemini
receives inline image data. Unsupported adapters refuse the run before any
request rather than ignoring an image. The pre-run cost plan reports image-input cost as unavailable because
providers meter images differently; completed runs use provider-reported token
usage when it is available. See [image-to-text contract inputs](../guides/vision-inputs.md)
for the integration boundaries.

## Custom prompts

Custom prompts are named, reusable tests:

```json
{
  "prompts": [{
    "name": "csv-review",
    "system_prompt": "Return concise JSON.",
    "prompt": "Find invalid rows in this CSV:\\norder_id,total\\nA-1,20\\nA-2,-5",
    "request": {"temperature": 0, "max_output_tokens": 500},
    "validation": {"contains": "A-2"}
  }]
}
```

**Paid requests:** the following commands can contact every selected provider.
Preview each selection with `--dry-run` and authorize its bounds first.

```bash
llm-preflight benchmark.json --prompt csv-review
llm-preflight benchmark.json --tests exact-routing-check,csv-review
```

Both `--prompt` and `--tests` replace configured `profiles`. `--prompt` sends only
the named prompt, judged by its own `validation` and `validation_fixtures`, else
the top-level ones, and each model gets `repetitions` requests. `warmups` requests
are sent in addition to those, so a default run sends 6 per model.

For long content, use `prompt_file` relative to the config file. It must remain
inside that directory; paths that resolve outside it are rejected. Use `prompt` or `prompt_file`,
not both, and do not commit sensitive fixture data.

For a migration-focused tutorial and runnable JSON, routing, and content-rule
examples, see [Custom contract tests](../guides/output-contracts.md).

## Contract fixtures

`validation_fixtures` lists responses that the configured validator must accept
or reject, so `--contract-check` can prove the rule locally before any paid
request. Each fixture has exactly `name`, `response`, and `expect` (`pass` or
`fail`), and a list needs at least one of each.

Fixtures live at the same level as the `validation` they test. For a single
top-level `prompt`, put them at the top level beside `validation`. For a custom
prompt in `prompts`, put them inside that prompt beside its `validation`:

```json
{
  "prompts": [{
    "name": "routing",
    "prompt": "I was charged twice for the same subscription.",
    "validation": {"exact": "billing"},
    "validation_fixtures": [
      {"name": "expected queue", "response": "billing", "expect": "pass"},
      {"name": "wrong queue", "response": "technical", "expect": "fail"}
    ]
  }]
}
```

A fixture list without a `validation` at its own level is a configuration
error, because there would be no rule to test. `--contract-check` reports
top-level fixtures first and then each prompt's fixtures by prompt name. A
benchmark refuses to start before provider work when any configured fixture
disagrees with its validator. When a prompt repeats the top-level fixtures,
both validators must agree with the expectations. For example, an enum
containing `true` is distinct from one containing `1`, even inside an object.

## Presets, aliases, and environments

Presets translate intent into provider-aware options. Available presets are
`json`, `no-reasoning`, `low-latency`, and `structured`. Explicit request values, `max_tokens` included, win over top-level and prompt preset defaults. When a `provider_options` object has no provider name or `all` among its keys, the options in it are sent with what the `json`, `structured` and `no-reasoning` presets add. A config with neither `request` nor `presets` sends temperature 0 and 256 output tokens; with presets and no `request`, presets expand onto an empty request, so temperature is the provider default unless a preset such as `low-latency` sets it. A prompt preset fills only keys left unset, under both `--prompt` and `--tests`. A prompt `provider_options` object replaces that dict; top-level presets then fill only the defaults that object left unset. A built-in test runs the same every time: its own presets expand into its own request, which replaces those keys of the run request, a `provider_options` object as a whole. So `strict-json-extraction` sends temperature 0 and 256 output tokens, turns reasoning off on OpenRouter and hides returned thoughts on Gemini, whatever the run request sets; it leaves other providers' reasoning settings as they are. One exception: when the run has a Mistral Large 4 route, a built-in test that sets `provider_options` also keeps the run request's `provider_options.mistral.top_p` (its own preset value wins), because that model refuses temperature 0 without `top_p` 1. Nothing else carries over, and runs without that route are unchanged.

All native providers use a safe default output limit of 256 tokens when neither
`max_output_tokens` nor `max_tokens` is set. Set an explicit limit for tasks
that need longer responses; this makes cost comparisons intentional and fair.

For a custom prompt, either `max_tokens` or `max_output_tokens` overrides the
run's limit. For example, a prompt with `"request": {"max_tokens": 8}` gets
eight output tokens even if the run sets `max_output_tokens` to 1024. This
applies to `--prompt`, `--tests` and `profiles`. If both names occur at the
same level, `max_output_tokens` wins.

### Provider option sections

`provider_options` is either one object of request body fields, sent to every
route, or a map of sections: `all` and provider names such as `openai` or
`gemini`. With sections, a route is sent `all` and then its own section. A key in
the route's section replaces the same key under `all` as a whole object; the two
are not merged. So with `all.generationConfig.topP` and
`gemini.generationConfig.seed`, Gemini is sent `seed` and not `topP`.

A preset starts from what you wrote. Where `all` holds a key a preset fills
(`response_format`, `generationConfig`, `reasoning` or `include_reasoning`) and
the route's section does not, your whole value is sent and the preset only adds
what is still unset inside it. For example, `all.generationConfig.topP` with
`json` sends `topP` and `responseMimeType`, and `all.reasoning.effort` with
`no-reasoning` sends your effort, not `{"enabled": false}`. A key in the route's
section still replaces the one under `all`, with or without presets.

A key beside sections, such as `top_p` next to `all`, is refused before any
request. Names starting with `_` are yours, for notes.

### Structured contracts by provider

Use the same JSON Schema contract for every candidate model, but keep the
acceptance boundary aligned with the application that consumes its response.

| Provider family | `structured` preset behavior | Contract guidance |
|---|---|---|
| OpenAI / Codex models | On Chat Completions, requests `json_object` response format. With `adapter: openai_responses` the request is refused (`response_format` is unsupported there), including in built-in tests that use this preset. | Keep raw JSON validation unless the deployed parser deliberately accepts fenced JSON. |
| Claude | Uses the prompt and validator; no Anthropic-specific JSON field is forced. | Use `json_schema` plus a clear JSON-only instruction. Set `allow_fenced_json` only when the deployed parser accepts one fenced block. |
| Gemini | Requests `application/json` MIME output and suppresses returned thoughts. | Keep the schema strict and inspect failed responses for safety or format changes. |
| Meta (`meta`) | The `json` and `structured` presets set no `response_format`. | Rely on the prompt and validator; see [Meta Muse](../guides/native-providers.md#meta-muse). |

For a low-cost, production-shaped functional check, select the recommended
suite with `--tests agent-smoke --smoke`. It covers strict JSON extraction,
support classification, a code-patch summary, a source-grounded quiz, and a
privacy boundary. It deliberately excludes the opt-in `load` concurrency
profile.

```json
{
  "aliases": {"fast": {"provider": "openai", "model": "gpt-5.4-mini"}},
  "environments": {
    "ci": {"repetitions": 1, "warmups": 0},
    "deep": {"profiles": "all", "suite_repetitions": 20}
  },
  "models": ["fast"]
}
```

Run an overlay with `llm-preflight benchmark.json --env ci`. An overlay may set
its own `env_file`, which then replaces the base one. See
[tests, pricing, and safety](../guides/pricing-and-safety.md) for validation choices and
data handling. See the [complete configuration reference](configuration-schema.md)
for every supported key and default.

### Responses request options in 2.23.0

Which providers take `adapter: openai_responses` is listed under
[adapter names by provider](configuration-schema.md#adapter-names-by-provider).

With `provider: openai` and `adapter: openai_responses`, the supported
`request.provider_options.openai` fields are `reasoning`, `text`, `service_tier`,
`prompt_cache_retention` and `prompt_cache_key`. The adapter forwards these
fields to Responses. Other fields are refused before planning; set the prompt,
system prompt and output allowance through the normal configuration fields.
On any other provider, the adapter forwards `request.provider_options` (the
`all` and `openai` sections, or flat keys) without this allowlist, and a
returned tool call fails the request.
The adapter uses `store: false`. GPT-6 Responses require completed response
status; partial text from an incomplete or failed response cannot count as a
success.

GPT-6 models and every OpenAI model with a bundled price are priced at standard
service-tier rates only, on either OpenAI adapter. When set, `service_tier` must
be `default`, `standard` or `auto`. GPT-6 models and `gpt-5.6-luna`,
`gpt-5.6-terra`, `gpt-5.6-sol` and `gpt-5.6-cyber` are also priced at 30-minute
cache-write rates only: when set, `prompt_cache_retention` must be `30m`. Any
other value of these settings, including `null`, is refused before any request.
The checks read the `all` and `openai` sections or flat keys, apply to a model
with its own prices or a custom `base_url` too, and one refused entry stops the
whole run. Remove the setting or use an allowed value.

On routes that do not refuse it, a `service_tier`, `serviceTier` or `speed` that
is not standard is sent, but the cost is unknown unless
`pricing_metadata.service_tier` names it. A price declared for such a tier is
used only for requests that send that tier or, on an OpenRouter model, name only
endpoints of that tier in `provider.order` and `provider.only`. A `flex` price
for named endpoints also needs `provider.only` or `allow_fallbacks: false`. The
`:nitro` suffix on an OpenRouter model counts as asking for `priority`.

On an OpenRouter model, a request that asks for no tier is sent with
`service_tier: "default"`, a `service_tier` other than `default` leaves the cost
unknown, and so does a tier endpoint such as `fireworks/fast` in
`provider.order` or `provider.only`. See [OpenRouter
tiers](../guides/pricing-and-safety.md#openrouter-tiers) and [pricing and
safety](../guides/pricing-and-safety.md).

Where a route does not refuse it, a request for a longer cache lifetime, such as
a `ttl` of `1h`, also has an unknown cost on a model whose catalog price has a
cache-write rate, on any `google/gemini-` model with a catalog price (where a
`30m` in `cache_control` is longer too), or whose bundled or overlay row states one.
A request that writes to the cache at any lifetime also has an unknown cost where
a bundled or overlay price states no cache-write rate and the write costs more
than input: Anthropic, Qwen, OpenRouter `google/gemini-`, OpenAI GPT-5.6 and
later, which writes unless the request turns writes off (on `bedrock` only
[some models](../guides/native-providers.md#amazon-bedrock) can), and, without being
asked, Amazon Ergo on `bedrock` and native `gemini` Gemini 4 models from
2027-01-12. See
[pricing and safety](../guides/pricing-and-safety.md#pricing-confidence).
