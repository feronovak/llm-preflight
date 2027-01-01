# Tests, pricing, and safety

**Last reviewed:** 2026-12-22

## Built-in tests and validation

Built-in packs are `quick-migration-check`, `exact-routing-check`,
`structured-output-check`, `numeric-instruction-check`,
`concurrency-health-check`, `strict-json-extraction`, `support-classification`,
`code-patch-summary`, `source-grounded-quiz`, and `refusal-boundary-check`.
The concurrency pack intentionally expands work at concurrency 1, 5, and 10;
keep it separate from normal interactive-latency comparisons.

Use `--migration-check` for the smallest real response check. It runs the three
`quick-migration-check` cases once per selected model, with no warmups and
concurrency one.
It answers “does this candidate respond and meet a basic contract here?” before
a model switch. It is not a reliable latency ranking; use several repetitions
for that, and run `concurrency-health-check` separately for concurrency behaviour.

Use `"profiles": "all"` for the full built-in suite or select a mixed subset
with `--tests`. For a low-cost production-shaped first pass, use
`--tests agent-smoke --smoke`; it selects five functional checks and excludes
load testing. The evaluator supports exact matches, controlled values, numeric
answers with tolerances, JSON object/array shape and count checks, size and
Markdown limits, regular expressions, contains checks, and a structural
`json_schema` subset. Validation failures are test failures even when the API
responded.

## Fair comparisons and retries

Keep the prompt, system prompt, temperature, and maximum output fixed. Run from
the same host and pin dated model IDs where possible. Choose repetitions based
on the variability observed and the precision your decision needs. A fixed
number of requests does not guarantee a stable latency percentile.

Retryable rate limits, selected 5xx responses, temporary network failures, and
timeouts retry once by default. Configure `request.retry` to change attempts,
backoff, and bounded jitter. Plans include every selected profile case, warmup,
request override, and retry-expanded cost ceiling; results record retry counts
and final failure categories. Latency and TTFT for a successful request measure
its final network attempt, not prior retry backoff; retry counts remain visible
so a fast recovered request is not mistaken for an uninterrupted one. Malformed
provider responses are deterministic failures and are not retried.
Socket-level connection failures are retried according to `retry_on: network`;
the classification uses the transport exception rather than provider-specific
error wording.

The maximum cost (`maximum_estimated_cost_usd`, the figure
`max_estimated_cost_usd` is checked against) counts one input token for every
UTF-8 byte of the prompt, the system prompt and the `request.provider_options`
sent to the model, which hold any tool definitions and output schemas. A text
token covers at least one byte, so that text cannot count for more. The estimated
cost is lower: it assumes four characters a token, and one for wide characters
such as Chinese or Japanese, and it leaves `provider_options` out.

The maximum is the highest cost at any input size up to that count, which is never
below the estimate's count. With `pricing_tiers`, a larger tier can be cheaper, so
each tier the count passes is also priced at its largest size. Each size is priced
at the dearest of the input, cache-write and cache-read rates. An unknown
(`null`) cache-read rate is not covered: the maximum leaves it out. A tier in
reach with no price makes the maximum unknown, and a run with a cost limit is then
refused. The estimated cost also uses the cache-read rate where it is the
dearest.

A tier has no price when its input or output rate is `null`. It also has none
when it lacks a cache-write rate that another tier states and the model itself
states none: the run is refused with `pricing is unknown`, although the tier has
input and output rates.

The maximum also adds a fixed number of input tokens a request for what a
provider adds itself:

| Provider | Tokens added a request |
|---|---|
| `xai` | 2000 |
| `minimax` | 300 |
| `moonshot` | 100 |
| `anthropic`, `gemini`, `qwen` | 64 |
| every other provider | 32 |

An `openrouter` model gets the figure of its author, from the start of its model
ID: `x-ai`, `minimax`, `moonshotai`, `anthropic`, `google` or `qwen`. Any other
author gets 32. Of these six, the token counts in `docs/data` cover only `qwen`
through OpenRouter. The figures for the other five there assume the model adds
what it adds directly.

The figures for `xai`, `minimax`, `moonshot`, `anthropic`, `gemini` and `qwen`,
and the 32 for `deepseek`, `mistral`, `openai`, `openrouter` and `zai`, come from
the [recorded runs](observed-model-comparison.md) and leave a margin over them.
No recorded run covers any other provider, so its 32 is an assumption. Another
gateway or an `openai_compatible` endpoint gets 32 and may add more, depending on
the model behind it.

A provider also adds instructions of its own when a request defines tools. A
request whose sent `provider_options` hold a non-empty `tools` or `functions`
gets 1250 more input tokens in the maximum, once a request, whatever the number
of tools, the provider or `tool_choice`. The definitions are still counted by
their bytes, and the estimated cost does not change. The recorded runs used no
tools, so this figure does not come from them:

- Published: Anthropic lists 285 to 804 tokens by model and `tool_choice`, on top
  of the definitions
  ([tool use pricing](https://platform.claude.com/docs/en/about-claude/pricing),
  read 2026-12-26). 1250 leaves half again over the most.
- Assumed: the same page has no row for the Fable and Mythos models, and no
  `any` or `tool` figure for Opus 5.5, Opus 5.6, Sonnet 5.5 and Sonnet 5.6.
- Assumed: every other provider. OpenAI says functions are added to the system
  message and billed as input, with no figure
  ([function calling](https://developers.openai.com/api/docs/guides/function-calling),
  read 2026-12-26). We found no figure for the others, so one can add more.

Some settings leave both figures unknown, and a run with
`max_estimated_cost_usd` is then refused. A dry run names the setting with or
without that limit. Gemini 4 models, `gemini-helium`
included, are the exception for two of them: they refuse an output limit of zero
or less, or above 65,536, and `cachedContent` before any request, with or
without a cost limit.

- an output limit of zero or less, or above 2^53 (`null` or text is refused
  when the config loads);
- `cachedContent`, `previous_response_id` or `conversation` in
  `request.provider_options`, which add input the prompt does not show;
- hosted search or other tools the provider runs, with fees or input that cannot
  be known: a `tools` entry that is not your own function, `web_search_options`,
  `search_parameters`, `enable_search`, `enable_code_interpreter`, `plugins`, `mcp_servers` or
  `data_sources` in `request.provider_options`, or the `:online` suffix on an
  OpenRouter model. `search_parameters` counts as not set only when it is absent, `null`
  or has `"mode": "off"`, since an empty object can search. `web_search_options`
  counts whenever it is not `null`. The others count as not set when empty or
  `false`. The results of such a run report no cost either, because the fee is
  not known, so the run is `inconclusive`. Two cases keep their result cost,
  though the maximum stays unknown: Anthropic's client tools on
  `provider: anthropic`, which you run (`bash_*`, `text_editor_*`,
  `memory_20250818`, `computer_20250124`, `computer_20251124`,
  `computer_toolset_20260801`, `browser_toolset_20260801` and `wait_20261101`),
  and OpenRouter `plugins` whose every entry has `enabled: false`;
- `request.input_images`;
- `inference_geo` in `request.provider_options` on a bundled or overlay
  `anthropic` price, with a value other than `us` or `global`;
- a model on `provider: xai` that reasons. xAI bills reasoning tokens at the
  output rate, and its documented output limits cover visible output only
  ([`max_completion_tokens`](https://docs.grok.com/developers/rest-api-reference/inference/chat-completions),
  [`max_output_tokens`](https://docs.grok.com/docs/api-reference), read
  2026-12-28). `grok-4.20-0309-non-reasoning` does not reason. `grok-4.3`
  can [turn reasoning off](https://docs.grok.com/developers/model-capabilities/text/reasoning): `reasoning_effort: "none"` in `request.provider_options`, or
  `reasoning: {"effort": "none"}` with `adapter: openai_responses`. Every other
  Grok ID, listed or not, counts as reasoning. The cost reported after a run
  still includes the reasoning tokens xAI reports;
- a service tier other than standard: `service_tier`, `serviceTier` or `speed`
  in `request.provider_options` with a value other than `null`, `auto`,
  `default`, `standard`, `standard_only` or `unspecified` (on an OpenRouter
  model, `service_tier` counts as standard only when `null` or `default`). A
  cheaper tier such as `flex` counts too. The results of such a run report no cost either. If the
  model's own prices are those of that tier, name it in
  `pricing_metadata.service_tier`, for example `"priority"`, and the cost is
  known;
- the `:nitro` suffix on an OpenRouter model, which can be served from a
  priority endpoint at its own price. Results of such a run report no cost. If
  the model's own prices are the priority ones, set
  `pricing_metadata.service_tier` to `"priority"` and the cost is known.
  Sending `service_tier: "default"` does not lift this: the cost stays unknown,
  with standard or priority prices;
- a [tier endpoint](#openrouter-tiers) in `provider.order` or `provider.only` of
  `request.provider_options` on an OpenRouter model;
- a model whose `pricing_metadata.service_tier` names a tier other than
  standard, when the request does not send that tier or, on an OpenRouter model,
  name [only endpoints of that tier](#openrouter-tiers). A `:nitro` suffix
  counts as asking for `priority`.

An OpenRouter model here is one on `provider: openrouter`, or with a `base_url`
on `openrouter.ai` or one of its subdomains. A suffix counts in any letter case.

The refusal names the setting, except on a native text route (`moonshot`,
`minimax`, `mistral`, `meta`, `cohere`, `foundry` or `bedrock`) for
`request.input_images` and for hosted tools and search keys. Such a route says it
supports text only, or that it does not execute tools or hosted retrieval. It
refuses those tool and search keys whatever their value, so a `tools` entry with
your own function is refused too.

The cost ceiling counts output at `request.max_output_tokens`, and no
output-limit key in `request.provider_options` can raise it: `max_tokens`,
`max_completion_tokens` and `max_output_tokens` there are refused on every route
before any request. A Gemini `generationConfig.maxOutputTokens` is refused when
it differs, and the snake_case `generation_config` and
`generationConfig.max_output_tokens` are refused outright.

It also counts one completion per request: `n`, `best_of` and Gemini's
`generationConfig.candidateCount` cannot ask for more, and
`generationConfig.candidate_count` is refused.

## OpenRouter tiers

OpenRouter can serve a request that names no tier from a priority or `flex`
endpoint. `service_tier: "default"` keeps both out. So on an OpenRouter model, llm-preflight adds `service_tier: "default"` to the
request body when `service_tier` is absent or `null`, `serviceTier` and `speed`
are absent or standard, and there is no `:nitro` suffix or tier endpoint. Your
config, the plan and the fingerprints do not change.

A check therefore does not reach priority or `flex` endpoints that your
application may reach. This includes a `:floor` model, which admits `flex`
endpoints when no tier is sent, and an open-weight model with two or more
providers and no suffix. Such a check uses standard endpoints, which can cost
more than `flex` ones. To test `flex`, set `service_tier: "flex"` in
`request.provider_options`, set the model's prices to the `flex` rates and name
them with `pricing_metadata.service_tier: "flex"`. Do the same with `priority`
to test priority endpoints.

Of the `service_tier` values, only `default` is documented to keep priority
and `flex` endpoints out. `auto`, `standard`, `standard_only` and `unspecified` are sent as
you wrote them, and the cost is unknown.

A tier endpoint is an entry of `provider.order` or `provider.only` with a `/`
whose last part, in any letter case, is `priority`, `fast`, `turbo`,
`highspeed`, `prime`, `flex` or `ultrafast`, such as `fireworks/fast` (endings
read from OpenRouter's endpoint list on 2026-12-27; an ending added later is
priced as standard). A bare provider name, a region or a quantization is not
one. Three endpoints listed then end in `turbo` or `fast` but report no tier
(`deepinfra/turbo` on two models and `wafer/fast`); they count as tier endpoints
too.

Such an endpoint makes the cost unknown, also with `service_tier: "default"`.
If your prices are for that tier, name it in `pricing_metadata.service_tier`.
The cost is then known when every entry in both lists is an endpoint of that
tier, and any `service_tier`, `serviceTier`, `speed` or `:nitro` suffix matches
it. `priority`, `fast`, `turbo`, `highspeed` and `prime` endpoints count as one
tier. A `flex` price with `order` and no `only` also needs
`allow_fallbacks: false`, because the fallback costs more.

A model ID with `@preset/` is [refused before any
request](../reference/configuration.md).

## Pricing confidence

OpenRouter pricing comes from its live catalog and is labelled `openrouter
routed` with authoritative confidence: it applies when the benchmark is routed
through OpenRouter. If a listing includes a separate fee for a request, web
search or internal reasoning (`request`, `web_search` or `internal_reasoning`),
the catalog supplies a token price only when each listed fee is zero. This
applies across prompt sizes and hours, even if a particular request might
avoid the fee. Refresh prices saved by earlier versions before relying on them.
`pricing-refresh --write` removes a price that a catalog saved
earlier when the catalog now lists the model without one; your own prices stay.

`pricing-refresh` treats a price as yours when its `pricing_metadata.source` is
`user override`. It also does when the source is neither a catalog label (`live
catalog`, `openrouter routed`) nor a package label (`official snapshot`, `models
overlay`), or there is no source, and the model has both `input_cost_per_million`
and `output_cost_per_million`, or, for a model without a bundled price,
`pricing_tiers` that give every input size an input and an output price. It keeps
your price with its cache rates and `pricing_tiers`. Tiers that leave some input
size unpriced, on a row without both rates of its own, are replaced by the catalog
price. To return to catalog prices, remove your prices, `pricing_tiers` included,
and their `pricing_metadata`, then run `pricing-refresh CONFIG --write`.

On a model with a bundled price, `pricing-refresh --write` leaves a row with
incomplete owner prices (`pricing_tiers`, or a rate without both
`input_cost_per_million` and `output_cost_per_million`) as it is in the file.
Where the bundled price replaces such a field, it is not used, and `--dry-run` and
`--doctor` name it (`owner_price_ignored`). An owner
`cache_write_input_cost_per_million` still applies where the bundled price has no
cache-write rate. On another `base_url` the row also stays as it is, and its
price is unknown.

OpenRouter discovery accepts zero as a number or a numeric string. A JSON
boolean in a token rate, cache-write rate or extra fee makes the catalog quote
unknown. If a listing previously appeared free, check its current rates before
using a saved quote.

Some OpenRouter models charge more above a prompt size (`pricing.overrides` in the
listing). Those prices become `pricing_tiers`, so the maximum, the estimate and
the reported cost of a longer prompt use the listed rate. A long cached prompt is
priced at that input rate, not at a `cached_input_cost_per_million` of your own,
and written cache tokens above the size cost at least that input rate, also where
your own `cache_write_input_cost_per_million` is lower.
A listing whose conditions cannot be read gets no price.

Some OpenRouter models charge more at some hours of the day, and the listing's
own price is the one in force when it is read. The catalog, `pricing-refresh` and
a live catalog price use the dearest listed rate of each kind (input, output,
cache write) for every hour and above every prompt size, so the estimate, the
maximum and the reported cost can be above the bill in cheaper hours. Such a model
always has `pricing_tiers`, and a cached prompt is priced at the input rate. It
gets no price unless its hour entries cover every minute of the week exactly once,
where a window that passes midnight covers the end and the start of each listed
day. It also gets none when an entry cannot be read, leaves out a price another
states, or adds any of the separate fees above.
`pricing_metadata.prompt_sizes` `"all"` says the prices by prompt size and hour
were read. A price
labelled `live catalog` or `openrouter routed` without it and without
`pricing_tiers`, such as one saved by an earlier version, has an unknown cost
above 32,000 input tokens, the smallest size listed: a run with a cost limit is
refused, one without a limit ends `inconclusive`, and `--pricing-check` warns
(`prompt_sizes_unread`). `pricing-refresh CONFIG --write` reads it again. It
replaces or removes `pricing_tiers` together with the rates, tiers you added by
hand too, unless the price is yours.

A price saved without that marker for `minimax/minimax-m3.1-flash`,
`deepseek/deepseek-v4.1-flash-1214` or `~deepseek/deepseek-flash-latest`, which
were priced by hour on 2026-12-27, may be the cheap one. Its cost is unknown at
every prompt size: a run with a cost limit is refused, one without a limit ends
`inconclusive`, and `--pricing-check` warns (`hours_unread`). `pricing-refresh
CONFIG --write` reads it again. For a model that becomes priced by hour later, a
price saved by an earlier version cannot be recognised: refresh it.

Some OpenRouter models charge more for writing to the cache than for input
(`input_cache_write` in the listing). When any listed write price, at any prompt
size, is above its input price, the model and each of its `pricing_tiers` carry
`cache_write_input_cost_per_million`, the listed rate and never below input, so
the maximum and the reported cost of written tokens use it. A listing whose write
price cannot be read gets no price. `pricing-refresh CONFIG --write` replaces a
saved write rate with the listed one, one you added by hand too, unless the
price is yours; where none dearer is listed, the saved rate stays, raised
to the new input price if it is below it.

For a `google/gemini-` model the listed write price is the cache storage price
alone: [OpenRouter charges](https://openrouter.ai/docs/guides/best-practices/prompt-caching)
a write as input plus storage. Its `cache_write_input_cost_per_million` is the
input rate plus the listed one, at every prompt size, and counts for every
request, also one without `cache_control`. A model that lists no write price, or
a price of 0, gets no write rate from it.

A price labelled `live catalog` or `openrouter routed` for an `openai`,
`anthropic`, `qwen` or `google/gemini-` model, with no write rate and without
`pricing_metadata.prompt_sizes` `"all"`, does not say what cache writes cost.
The cost before a run is unknown at any size: a run with a cost limit is refused
and `--pricing-check` warns (`cache_writes_unread`). A reply that reports no
written tokens is still priced, except a GPT-5.6 or later reply whose request
could write (see the GPT rule below). `pricing-refresh CONFIG --write` reads the
price again. The same holds for a `google/gemini-` price with one of these labels
whose write rate is below its input rate, such as the listed storage price added
by hand: its written tokens also have no known cost.

A write rate from a catalog, a bundled row or an overlay row is for the default
cache lifetime. One you add to a bundled or overlay row that states none is yours
and is trusted. A request can ask for a longer one: a `ttl` in `cache_control`,
`prompt_cache_options` or `prompt_cache_breakpoint`, in
`request.provider_options` or in a part of a `system_prompt` list, or
`prompt_cache_retention`, with a value other than `5m`, `30m` or `null`. On a
`google/gemini-` model, a `ttl` of `30m` in `cache_control` is a longer one too:
only `5m` or `null` is the default there. On a
model whose price states a write rate, and on any `google/gemini-` model with a
catalog price, the cost of such a request is unknown: a
run with a cost limit is refused, and without one a run whose requests write, or
do not report what they wrote, ends `inconclusive`. A `user override` price is
trusted, so state in it the write rate for the lifetime you use.

The refresh cannot help when your `discovery` filter leaves the model out, when
OpenRouter no longer lists it, or when a route other than OpenRouter carries one
of these labels. Then check the price and set `pricing_metadata.source` to
`user override`, or add `pricing_tiers`. A `--replay` takes its prices from the
saved result, so refreshing the config does not change them: run the refreshed
config again instead.

Some providers bill a cache write above the input rate. Where a bundled or
overlay price states no write rate for one of these models, a request that
writes to the cache has an unknown cost at any lifetime:

| Model | The request writes when it has |
|---|---|
| Anthropic (`anthropic`, or an overlay row behind `openrouter` or `bedrock`) | a mark: a `cache_control` with `type: "ephemeral"` or a `ttl`; behind `openrouter` also a `prompt_cache_breakpoint` |
| Qwen (`qwen`, or an overlay row behind `openrouter`) | a mark outside `tools`, where Alibaba ignores it; a `prompt_cache_breakpoint`; a `prompt_cache_options` with `mode: "implicit"`; with `adapter: openai_responses`, a `prompt_cache_options` without a `mode` (also an empty one) or the model header `x-dashscope-session-cache: enable` |
| `google/gemini-` behind `openrouter` (overlay row) | a mark or a `prompt_cache_breakpoint` |
| OpenAI GPT-5.6 and later, and the IDs listed below as counting as such (overlay row, direct or behind `openrouter` or `bedrock`) | no setting: it writes unless `prompt_cache_options` has `mode: "explicit"` and nothing sets a breakpoint (a `prompt_cache_breakpoint`; behind `openrouter` also a mark). On `bedrock` this switch counts only for [some models](native-providers.md#amazon-bedrock); any other writes whatever the request says |
| Gemini 4 and `gemini-helium` on `gemini` (overlay row), from 2027-01-12 | nothing: Google writes eligible context by default. `cacheControl` with mode `OFF` stops it, but llm-preflight does not read that setting yet, so the cost stays unknown |
| Amazon Ergo on `bedrock` (overlay row) | no setting: it caches without being asked |

A mark counts in `request.provider_options` or in a `system_prompt` part, a
breakpoint in a `system_prompt` part. A run with a cost limit is then refused.
Without one it runs and the dry run shows no estimate or maximum. A run that
reports written tokens ends `inconclusive`.

A Qwen reply can also leave out its write count. It then has an unknown cost, and
the run ends `inconclusive`, when all of this holds:

- the request asked for a write, as in the table above
- at least 1,024 tokens were sent, the smallest prompt Alibaba writes, and not all
  of them came from the cache
- a write may cost more than input: the price states a write rate above its input
  rate, or states none (except a catalog price read at every prompt size, which
  lists no dearer write price)

This also applies to your own price. To keep a known cost, keep the request from
writing, or set `input_cost_per_million` and
`cache_write_input_cost_per_million` both to the write rate, with
`output_cost_per_million`. A count of 0 is a stated count and is priced as usual.
On `openai_responses`, older Qwen models such as `qwen3.8-max` report their count
under `x_details`, which is read when `input_tokens_details` has none.

For Gemini 4, an added write rate does not help, because Google's replies report
no written count: set your own `input_cost_per_million` at the write rate, with
`output_cost_per_million` and no `cache_write_input_cost_per_million` (see
below). From 2027-01-12 a reply for such an overlay row with uncached input and no
write count also has an unknown cost.

GPT-5.6 and later also write without being asked, and a reply can leave out its
write count. With a bundled or overlay price (direct `openai` on both APIs, and
`openai` models behind `openrouter` or `bedrock`), such a reply has its uncached
input priced at the write rate, or at the input rate where that is higher;
without a stated write rate its cost is unknown. This needs a request that could
write, as in the table above, and at least 1,024 input tokens, the smallest
prompt these models cache, not all of them read from the cache. The figure can be
too high, since the provider may have written less or nothing. A count of 0 is a
stated count and is priced as usual. To turn writes off, set
`prompt_cache_options.mode` to `"explicit"` with no breakpoint, where the route
takes it (see above and below). Your own price is used as written.

These IDs count as GPT-5.6 or later:

- the OpenRouter aliases `~openai/gpt-latest`, `~openai/gpt-astra-latest`,
  `~openai/gpt-sol-latest`, `~openai/gpt-terra-latest` and
  `~openai/gpt-luna-latest`
- the OpenAI aliases `gpt-daybreak-blue-latest` and `gpt-daybreak-red-latest`,
  and `gpt-daybreak-blue-` followed by a version of 5.6 or later
- a fine-tuned `ft:gpt-` ID on a GPT-5.6 or later base. OpenAI's documentation
  does not say whether these write, so they are priced as if they may

An OpenRouter price read from its catalog follows the same rule. One case
differs: where the listing was read at every prompt size and states no write
rate, the reply is priced at the input rate. A price saved by an earlier version
that states no write rate does not say what writes cost, so the reply's cost is
unknown; `pricing-refresh CONFIG --write` reads the price again.

AWS documents no way to turn Amazon Ergo's caching off. An Ergo reply with no
write count has its uncached input priced at the write rate on a bundled or
overlay price; without a stated write rate its cost is unknown (see
[Amazon Bedrock](native-providers.md#amazon-bedrock)). To keep a known cost, add
`cache_write_input_cost_per_million` to the overlay row, or set your own
`input_cost_per_million` and `cache_write_input_cost_per_million` both to the
write rate, with `output_cost_per_million`, and `pricing_tiers` where the price
has sizes. Your own price is used as written: with an input rate below the write
rate, a reply with no write count is priced below the cost of writing it.

For an OpenAI model on `bedrock` whose switch does not count, give the model its
own rates as below: AWS documents no way to turn its caching off on the route
used.

For the other models, to keep a known cost, keep the request from writing, or
give the model its own
`input_cost_per_million`, `output_cost_per_million` and
`cache_write_input_cost_per_million` for the lifetime used, with
`pricing_tiers` where the price has sizes. The direct OpenAI
`openai_responses` route does not take `prompt_cache_options`, so only your own
price keeps it known. For such an OpenAI GPT-5.6 or later row, `init` writes
`prompt_cache_options.mode: "explicit"` into the starter, so it runs without
prompt caching. The `openai` starter for `gpt-5.6-cyber`, `gpt-6-cyber`,
`gpt-6.2-cyber`, `gpt-daybreak-blue-latest` or `gpt-daybreak-red-latest` uses
`openai_responses` and cannot take the setting: `init` still writes it and warns
on stderr that its cost limit refuses it. Add the write rate to the row and run
`init` again with `--force`. From 2027-01-12 `init` also warns for a Gemini 4
overlay row with no write rate: there, give the model in the starter its own
input rate at the write rate and its output rate, with no write rate. For an
xAI model that reasons, `init` warns the same way, since its maximum cost is
unknown: remove `max_estimated_cost_usd` from the starter, or, for `grok-4.3`,
set `reasoning_effort: "none"` in `request.provider_options`.

Selected direct OpenAI, Gemini, Anthropic, xAI, DeepSeek, Qwen, Z.ai, Moonshot,
MiniMax, Mistral, Cohere, Meta (Muse), TypeSafe and Amazon Bedrock (Ergo) prices are maintained as timestamped `official snapshot`
records. The IDs and headline rates in this package are listed in
[current snapshots](current-snapshots.md). DeepSeek snapshots use peak
rates (input, cache hit, output); off-peak is half. Gemini 3.6/3.8 Flash
(introductory rates through 2026-12-31) follow scheduled UTC price changes;
Gemini 4 Argon and Carbon carry their current rate in the snapshot.
These transitions do not refresh snapshot review dates. Redirected Gemini
3.5/3.7 aliases have unknown effective prices; saved official rates are removed,
while explicit owner overrides are preserved.
Unknown prices stay
unknown; the tool never silently treats an OpenRouter route as a direct-provider
price.
A price in use must be a finite number of zero or more, on the model and in
`pricing_tiers`. Text (also `"5"`), a negative number, `NaN`, infinity or `true`
is refused before any model request: a dry run, a run or `--pricing-check` exits 2,
`--doctor` reports it and exits 1, and `gate` exits 3. `null` means not set. An
owner price that the bundled row replaces only warns.

A misspelt or unknown key in a `pricing_tiers` entry or in `pricing_metadata`,
and a wrong type for `up_to_input_tokens` or a metadata value, are also refused
before any model request. These are config errors: a dry run, a run,
`--pricing-check` and `--doctor` exit 2, `gate` exits 3 and an MCP tool returns
an error. The [configuration schema](../reference/configuration-schema.md#models-and-discovery)
lists the keys.

In a tier list in use, only the last tier may leave out `up_to_input_tokens` or
set it to `null`, and each limit must be higher than the one before it.
Otherwise a later tier would never be read and the cost limit could pass, so the
list is refused like a wrong price, and `--doctor` exits 1. A limit that is not
a whole number of one or more, such as `0`, is a config error like a wrong type,
and `--doctor` exits 2. Above a last tier's limit, the model's own rates apply.

So when the last tier has a limit, the model needs its own input and output
prices too. Without them larger requests have no price and the model is
unpriced: `--pricing-check` reports `unknown` and exits 1,
`require_current_pricing` refuses the run with exit 2, and a record names no
price source. This holds even when every prompt fits the last tier. A run that
would otherwise pass without `require_current_pricing` ends `inconclusive`
(exit 3), and `gate` does not accept its record. To fix it, give the model its
own `input_cost_per_million` and `output_cost_per_million`, or remove the last
limit if that tier's price has no upper bound.

A `null` input or output rate in a tier leaves the model unpriced, also when the
model has its own input and output prices. `--pricing-check` reports `unknown`
and exits 1, and `require_current_pricing` refuses the run. Before, such a model
was reported `priced` and `--pricing-check` exited 0.

Explicit per-model prices override the registry. An owner price needs input and output together, and for every model with a bundled cached-input rate, that rate replaces a cached-only owner rate. If the bundled row omits the rate, the owner rate stays in effect. If the row explicitly marks it unknown (`qwen4-max`, `qwen4-35b-a3b`), the rate stays unknown. Owner `pricing_tiers` without both prices are replaced by the bundled row's tiers, or dropped where the row has none (for example `gpt-4.1`). Dry run and doctor warn when this happens. An owner `cache_write_input_cost_per_million` still applies for a model whose bundled row has no cache-write rate. The exception is `qwen4-max`, whose row marks the write rate unknown: there an owner write rate needs `input_cost_per_million` and `output_cost_per_million` with it. When a provider reports cache-hit
tokens, the estimate applies the model's cached-input rate. Gemini 3.1 Pro
Preview also uses its published per-request 200k-input tier, including thinking
tokens in output usage. Bundled OpenAI GPT-5.6, GPT-6, GPT-6.1 and GPT-6.2 rows with a cache-write
rate price writes at 1.25 times the applicable input rate, with the
full-request 272k band applied (`gpt-5.6-cyber` has no band).
GPT-6.1 Sol also prices reported cache writes at
$2.50 per million input tokens, or $5.00 above 272k total input tokens; its
cache reads cost $0.10 or $0.20 respectively. Plans include the possible write
premium. Reported writes without a reviewed write rate make cost unavailable;
configure `cache_write_input_cost_per_million` when that rate is not bundled
(for `qwen4-max`, together with the input and output prices).
From 2027-01-12 bundled Gemini 4 rows carry a cache-write rate of 1.25 times
input. Gemini does not report written tokens, so a request with uncached input
and no write count has an unknown cost from that date, on a bundled row and on an
overlay row with or without a write rate; set
`input_cost_per_million` at the write rate (5.00 argon and carbon, 1.875
hydrogen and helium, 3.75 neon) and `output_cost_per_million` to keep the run priced. Your
own prices keep the run priced only without a
`cache_write_input_cost_per_million` on the model or in a `pricing_tiers`
entry: a write rate you set does not make the
unreported write count known, so such a Gemini 4 model has the same unknown
cost. Google bills writes at 1.25 times input, so input at the write rate keeps
plans and caps an upper bound. See
[current snapshots](current-snapshots.md#gemini-4-and-flash-pricing-transitions).

**Since 2.19.1:** Claude Haiku 5.5 uses $0.10 input,
$0.01 cache reads and $0.50 output per million tokens for prompts up to
100,000 total input tokens; above that boundary all three rates are five
times higher. Claude Sonnet 5.5 cache reads use the October 7 rate of $0.10
per million tokens. Native Anthropic usage now includes cache reads and writes
in the total input count. Reported writes require a reviewed write
rate matching the cache lifetime. Among Anthropic rows only
`claude-mythos-5-1` bundles one (the 5-minute rate); for other Anthropic models
configure `cache_write_input_cost_per_million`.

Estimates still exclude taxes, cache-storage fees, tool
fees, and account-specific discounts not reported in usage.

Bundled and catalogue prices are standard-tier prices. GPT-6, GPT-6.1 and GPT-6.2
models and every OpenAI model with a bundled price refuse a non-standard
`service_tier` before any request
([configuration reference](../reference/configuration.md)).
The tier named in the response is not read, on any OpenAI model: a request served
on a faster tier, for example because the OpenAI project defaults to one, is
priced at standard rates even when the config sets no tier.

An explicit override is reviewed evidence, not a timeless number. Include a
source and date so the coverage gate can assess it. The fragment below uses
illustrative rates and a historical date; replace them with actually reviewed
evidence for your route. Do not advance the date without checking the source:

```json
{
  "provider": "openai",
  "model": "candidate-model",
  "input_cost_per_million": 2.5,
  "output_cost_per_million": 15,
  "pricing_metadata": {
    "source": "official provider pricing",
    "as_of": "2026-08-30"
  }
}
```

`migrate --run` spends only after a recorded approval receipt matches the plan built from the candidate file, the plan has a maximum cost, and the budget check passes; otherwise it loads no env file and calls no provider. The receipt bounds each run, not their total: until it expires, every `--run` on the same candidate spends up to `maximum_estimated_cost_usd` again. For a single run, choose a short `--approval-expires-at` or delete the receipt afterwards. A receipt is also unsigned: it is a record of a review, [not an authorisation control](../automation/change-plans.md#what-a-receipt-does-not-protect).

Run `--dry-run` or `--pricing-check` after pricing edits. The coverage report
lists every selected direct model and OpenRouter route as `priced`, `undated`,
`stale`, or `unknown`, together with its source and remediation. An invalid
date is `undated` and names the date correction required. Mock fixtures remain
in the report as pricing-exempt because they cannot create paid provider usage.
Treat unknown or stale prices as a reason not to compare cost rankings.
`--pricing-check` exits nonzero for an unknown price and for a stale catalog
price. A stale price from the bundled snapshot or your models data file is a
warning and exits 0; add `--require-fresh-data` to fail on it. With
`"require_current_pricing": true`, every stale or undated price fails.

That setting prevents a paid run until every billable selected route has a
current dated price. The freshness window applies to every billable source,
including user overrides and custom descriptions such as `official provider
pricing`. A description is provenance, not a freshness exemption. Future review
dates are invalid (`undated`, warning code `future_as_of`) in strict mode.
Review the price and record its actual review date; do not advance a date just
to pass the gate. Without strict mode, custom override freshness remains
advisory; official snapshots and catalogue prices retain their age checks. For a
stale direct-provider snapshot, upgrade `llm-preflight` once its official
snapshot has been refreshed, or supply reviewed override evidence; a refresh
write does not permanently freeze an older bundled snapshot.

Observed cost also requires usable provider usage. Omitted counts are not zero
tokens. Missing usage makes the run total unavailable and a passing contract
inconclusive; any known cost is displayed as an incomplete subtotal. Reports
include warmup cost, and omit cost-based recommendations for a model with
incomplete evidence. Token subtotals must be read alongside `usage_coverage`.

A price from your
[models data file](../reference/configuration.md#your-own-model-rows) replaces
the bundled row, is labelled `models overlay`, and goes stale after 30 days like
a bundled one. `retirement-pr` ignores the file, so it cannot lower
the maximum cost an approval binds.

## Snapshot verification

The bundled direct-provider snapshot is release-reviewed evidence. Each model
entry records its provider's primary `source_url` and an `as_of` review date in
the resolved `pricing_metadata`. When refreshing it, verify every retained
model's standard synchronous input and output rates against that URL, update
the value, `as_of`, and source URL together, then run the snapshot coverage
test and `--pricing-check` before release. Do not re-date an entry whose rate
or availability cannot be verified from its recorded primary source; remove it
from the snapshot so the normal unknown-price remediation is shown instead.

## Release price review

Before a release, a maintainer must review each retained bundled direct-provider
rate against its recorded primary source. Record the review date in the
snapshot's `as_of` metadata, update the deterministic snapshot test in the
same change, and run `--pricing-check` against the tracked
[`examples/approved-smoke.json`](../../examples/approved-smoke.json) cohort.
That example is the published release cohort; a user's own ignored config and
results are never treated as release evidence. The review sends no provider
request and a release does not require a paid smoke. Paid work stays a
separate, explicit decision of the owner
([human approval for spend](../DECISIONS.md#human-approval-for-spend-and-promotion)).

## Sensitive data

Secrets are read from environment variables or the selected env file. The CLI
redacts common secret names, custom headers, dry-run output, saved results, and
provider errors. It also masks the exact value of every environment variable named
by an `api_key_env` (at least eight characters) once a request or catalog discovery
reads it, so a provider error that echoes a key without a known prefix is masked in
saved results, reports and MCP output, and it masks a bare `Bearer` token of 16 or
more characters. `--dry-run --json`, the MCP `dry_run_plan` tool, run `--json`,
saved results, the MCP `run_preflight` result and `--catalog` output print a model's `base_url` as scheme and host[:port], with
any path, query, userinfo or parameter shown as `/[REDACTED]`; an exact public
provider route stays. A token in a host name stays visible. A base URL that is not http(s) with a plain host (for example
`https://host;tok=1`) prints as `[REDACTED]`. Prompts, model metadata, and retained failed responses can
still contain business data: review result artifacts before sharing them.

In the error saved for a failed request, custom header values, the API key,
and the path segments and query values of a `base_url` that is not a public
provider route are masked only when they are eight characters or longer, as
written or escaped with backslashes, `\uXXXX` or `%XX`. A provider that echoes
a shorter value, or encodes one another way (base64, HTML entities), leaves it
in the error.

Never commit `.env.production`, raw results, private prompts, or provider
responses. See [SECURITY.md](../../SECURITY.md) to report a vulnerability.

## Executive summaries

From **2.22.2**, summaries label monetary figures as estimated cost, including
warmups. A known cost subtotal is not a complete total. Mock rows are local
test data and cannot win a provider comparison. Blocking pricing, usage,
retry or legacy-evidence warnings withhold cost/value recommendations;
observed live timing can still be shown with its scope. A failing candidate
does not hide a fully evidenced passing candidate. Read the overall decision
and every warning before using a scoped comparison. Earlier versions retain the older executive-summary wording.
