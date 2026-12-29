# Official pricing snapshots and native routes

**Last reviewed:** 2026-12-22

This is not a ranking or a complete list of callable models. The catalogue can
discover IDs returned by supported metadata endpoints; configured native routes
are described in [native provider checks](native-providers.md).

The table records the reviewed
public-route rates, not account access or model quality.
The `gpt-5.6-sol`, `gpt-5.6-terra` rows were re-read on 2026-12-19 and
become stale on 2027-01-19. The official pages list Sol at 5.00 input and
30.00 output per million tokens and Terra at 2.00 and 12.00; both are unchanged. The `glm-5.4` row, the eight `mistral-small` and `ministral` rows and the
`glm-5.3`, `glm-5.3-flash` and `glm-5.3-flashx` rows were re-read on 2026-12-19 and become stale on 2027-01-19; all values are unchanged. The four `deepseek` rows were re-read on 2026-12-23 and become stale on 2027-01-23: prices are unchanged, and `deepseek-flash` is now served by DeepSeek-V4.1-Flash-1214. The four `minimax` rows were re-read against MiniMax's pricing page on 2026-12-23 and become stale on 2027-01-23; all values are unchanged. The `gpt-6-cyber` row was re-read on 2026-12-21 and becomes stale on 2027-01-21; all values are unchanged, including the long-context cache-write rate. The two `bedrock` rows were re-read on 2026-12-19 (stale
2027-01-19; unchanged) and the six `cohere` rows on 2026-12-21 (stale 2027-01-21; unchanged). The `kimi-k3.1-pro`, `kimi-k3.1-pro-highspeed` and `kimi-k3.2-flash` rows were reviewed on 2026-12-29 against Moonshot's [pricing page](https://platform.kimi.ai/docs/pricing/chat) and become stale on 2027-01-29; the values are unchanged. The `kimi-k3.2-flash` cache-write rate, 0.30, is the 5-minute one. Every other price row
was reviewed on 2026-12-22 and becomes stale on 2027-01-22; one value is new, the `gpt-4.1-nano` cached-input rate of 0.025.
Google's pricing page no longer has its own `gemini-4-argon` section: it bills Argon requests at the Carbon rates, which the row matches. Explicit owner overrides
retain their own evidence and review dates. The six `meta` Muse rows were re-read against Meta's pricing page on 2026-12-23 with every value unchanged, and become stale on 2027-01-23. The `claude-mythos-5`, `claude-mythos-5-1`, `claude-sonnet-5-5`, `claude-haiku-5-5` and `claude-haiku-4-5-20251001` rows were re-read against their official overview pages on 2026-12-23 and become stale on 2027-01-23. The `claude-opus-5-6`, `claude-sonnet-5-6` and `gpt-6.2-cyber` rows were read from their official pages on 2026-12-22 and become stale on 2027-01-22. The `gpt-6.3-astra` row was reviewed on 2026-12-23 and becomes stale on 2027-01-23. The five `qwen` rows were re-read on 2026-12-23 and become stale on 2027-01-23. The four `mistral-5` rows (Flash and Nano, each with its `mistral-5-0` alias) were read from Mistral's pricing page on 2026-12-18 and become stale on 2027-01-18; both models are in Public Preview and were measured live on 2026-12-19. The `gemini-helium` row was read from Google's pricing page on 2026-12-19 and becomes stale on 2027-01-19.

The [latest comparison](observed-model-comparison.md) measured 38 models with
eight cases each: 19 native routes on 2026-10-29, Claude Fable 5.2 and
Gemini 3.1 Flash-Lite on 2026-11-11, four more models on 2026-11-11 and
Gemini 4 Hydrogen on 2026-11-13, Gemini 4 Neon on 2026-11-19, Qwen4 Max on 2026-11-17, GPT-6.2 Sol and GPT-6.2 Astra on 2026-11-18, and a 2026-11-18 re-measure of the three GLM 5.3 sizes and Kimi K3.1 Pro that replaces their 2026-10-29 rows in the summary, MiniMax M4 on 2026-12-04, GLM 5.4 on 2026-12-08, GPT-6.3 Astra on 2026-12-12, Mistral 5 Flash and Mistral 5 Nano, Gemini Helium on 2026-12-19, and Claude Opus 5.6 and Claude Sonnet 5.6 on 2026-12-22.
One more route, `claude-mythos-5-2`, was attempted and returned only HTTP 404 for this account (8 calls), so it has no quality, latency or cost result. The first 20 models gave 152 of 160 validated
outputs, three contract failures and five Kimi rate-limit errors; after the GLM re-measure one of the three contract failures is gone and the Kimi rate limits remain. Historical **16/16** Gemini evidence
from October 14 is retained separately. Unmeasured added providers keep fixture-only
coverage; this pricing table does not establish access or model quality.

The rows live in `llm_preflight/data/models.json`. You can replace or add rows
for your own project with a
[models data file](../reference/configuration.md#your-own-model-rows).

## Native routes

| Provider | Default key | Role |
|---|---|---|
| `openai` | `OPENAI_API_KEY` | Text chat / Responses |
| `anthropic` | `ANTHROPIC_API_KEY` | Text chat |
| `gemini` | `GEMINI_API_KEY` | Text chat |
| `xai` | `XAI_API_KEY` | Text chat |
| `deepseek` | `DEEPSEEK_API_KEY` | Text chat (OpenAI-compatible) |
| `qwen` | `DASHSCOPE_API_KEY` | Text chat (international DashScope) |
| `zai` | `ZAI_API_KEY` | Text chat (standard Z.ai API) |
| `moonshot` | `MOONSHOT_API_KEY` | Kimi native text chat |
| `minimax` | `MINIMAX_API_KEY` | MiniMax native text chat |
| `mistral` | `MISTRAL_API_KEY` | Mistral native text chat |
| `meta` | `MODEL_API_KEY` | Meta Model API (Muse) native text chat; fixed `https://api.meta.ai/v1` |
| `cohere` | `COHERE_API_KEY` | Cohere native v2 text Chat |
| `foundry` | `FOUNDRY_API_KEY` | Microsoft Foundry v1 text chat; your resource `base_url`; a retirement row for `MAI-Thinking-1`, no bundled price |
| `bedrock` | `AWS_BEARER_TOKEN_BEDROCK` | Amazon Bedrock `bedrock-runtime` Chat Completions text chat; your Region's `base_url`; Ergo prices for the `global.` and `us.` profiles and Region-dated retirement rows |
| `openrouter` | `OPENROUTER_API_KEY` | Routed catalog; live prices when present |
| `openai_compatible` | `api_key_env` | Caller-supplied OpenAI-compatible base URL |
| `typesafe` | `TYPESAFE_API_KEY` | Catalogue-only typed-decision (Jev); not text smoke |
| `mock` | — | Local fixtures; no provider call |

`discovery` can use `openai`, `anthropic`, `gemini`, `xai`, `openrouter`,
`deepseek`, `qwen`, `typesafe`, `moonshot`, `minimax`, `mistral`, `meta`, and `cohere`.
Z.ai supports configured native models; no documented metadata discovery
endpoint is integrated. `foundry` and `bedrock` have no default URL and no discovery.

Bundled native prices apply to the reviewed default base URL. A different
endpoint leaves the price unknown, including persisted official snapshots;
supply an explicitly reviewed override for that deployment. OpenRouter keeps
its own route prices, including for Meta Muse (`meta/muse-spark-1.3`), which takes
no bundled price on that route; see [Meta Muse](native-providers.md#meta-muse). Kimi Highspeed
is priced separately from standard Kimi.

The bundled retirement rows have a visible end date. The doctor and dry-run
report `snapshot.valid_until` for the selected models' rows (absent when none
has a non-retired row); the scan JSON reports `retirement_snapshot.valid_until`
for the whole snapshot. Price rows follow the same 30-day rule;
see [model retirements](retirements.md#exit-codes).

## Bundled official snapshots

Rates are USD per million tokens. `as_of` is the actual review date. Long-context
bands and cache rates are recorded in the bundled ledger. The DeepSeek rows
use peak rates; Qwen uses Singapore/International list rates. Cohere
publishes no per-token price for Command A+, so it has no row: its cost is
unknown until you supply your own rates. `gpt-5.6-cyber`, `gpt-6-cyber` and
`gpt-6.2-cyber` support only the Responses API, so a run needs `adapter: openai_responses`. The provider starter
sets it.

| Provider | Model ID | Input | Output | Last checked |
|---|---|---:|---:|---|
| `openai` | `gpt-6-astra` | 10.00 | 50.00 | 2026-12-22 |
| `openai` | `gpt-6.1-sol` | 2.00 | 10.00 | 2026-12-22 |
| `openai` | `gpt-6.1-terra` | 1.00 | 5.00 | 2026-12-22 |
| `openai` | `gpt-6.2-astra` | 8.00 | 40.00 | 2026-12-22 |
| `openai` | `gpt-6.2-sol` | 2.00 | 10.00 | 2026-12-22 |
| `openai` | `gpt-6.3-astra` | 8.00 | 40.00 | 2026-12-23 |
| `openai` | `gpt-6-sol` | 2.00 | 10.00 | 2026-12-22 |
| `openai` | `gpt-6-luna` | 0.10 | 0.50 | 2026-12-22 |
| `openai` | `gpt-6-cyber` | 20.00 | 100.00 | 2026-12-21 |
| `openai` | `gpt-6.2-cyber` | 40.00 | 200.00 | 2026-12-22 |
| `openai` | `gpt-5.6-cyber` | 12.50 | 75.00 | 2026-12-22 |
| `openai` | `gpt-5.6-sol` | 5.00 | 30.00 | 2026-12-19 |
| `openai` | `gpt-5.6-terra` | 2.00 | 12.00 | 2026-12-19 |
| `openai` | `gpt-5.6-luna` | 0.20 | 1.20 | 2026-12-22 |
| `openai` | `gpt-5.5` | 5.00 | 30.00 | 2026-12-22 |
| `openai` | `gpt-5.4-mini` | 0.75 | 4.50 | 2026-12-22 |
| `openai` | `gpt-5.4-nano` | 0.20 | 1.25 | 2026-12-22 |
| `openai` | `gpt-4.1` | 2.00 | 8.00 | 2026-12-22 |
| `openai` | `gpt-4.1-mini` | 0.40 | 1.60 | 2026-12-22 |
| `openai` | `gpt-4.1-nano` | 0.10 | 0.40 | 2026-12-22 |
| `anthropic` | `claude-fable-5-2` | 8.00 | 40.00 | 2026-12-22 |
| `anthropic` | `claude-mythos-5-2` | 8.00 | 40.00 | 2026-12-22 |
| `anthropic` | `claude-fable-5-1` | 10.00 | 50.00 | 2026-12-22 |
| `anthropic` | `claude-fable-5` | 10.00 | 50.00 | 2026-12-22 |
| `anthropic` | `claude-opus-5-6` | 4.00 | 20.00 | 2026-12-22 |
| `anthropic` | `claude-opus-5-5` | 4.00 | 20.00 | 2026-12-22 |
| `anthropic` | `claude-opus-5` | 5.00 | 25.00 | 2026-12-22 |
| `anthropic` | `claude-opus-4-8` | 5.00 | 25.00 | 2026-12-22 |
| `anthropic` | `claude-opus-4-7` | 5.00 | 25.00 | 2026-12-22 |
| `anthropic` | `claude-opus-4-6` | 5.00 | 25.00 | 2026-12-22 |
| `anthropic` | `claude-opus-4-5-20251101` | 5.00 | 25.00 | 2026-12-22 |
| `anthropic` | `claude-sonnet-4-6` | 3.00 | 15.00 | 2026-12-22 |
| `anthropic` | `claude-sonnet-5` | 2.00 | 10.00 | 2026-12-22 |
| `anthropic` | `claude-sonnet-5-6` | 2.00 | 10.00 | 2026-12-22 |
| `anthropic` | `claude-sonnet-5-5` | 2.00 | 10.00 | 2026-12-23 |
| `anthropic` | `claude-haiku-5-5` | 0.10 | 0.50 | 2026-12-23 |
| `anthropic` | `claude-haiku-4-5-20251001` | 1.00 | 5.00 | 2026-12-23 |
| `gemini` | `gemini-4-argon` | 4.00 | 20.00 | 2026-12-22 |
| `gemini` | `gemini-4-carbon` | 4.00 | 20.00 | 2026-12-22 |
| `gemini` | `gemini-4-hydrogen` | 1.50 | 7.50 | 2026-12-22 |
| `gemini` | `gemini-4-neon` | 3.00 | 15.00 | 2026-12-22 |
| `gemini` | `gemini-helium` | 1.50 | 7.50 | 2026-12-19 |
| `gemini` | `gemini-3.8-flash` | 0.75 | 3.75 | 2026-12-22 |
| `gemini` | `gemini-3.6-flash` | 0.75 | 3.75 | 2026-12-22 |
| `gemini` | `gemini-3.1-pro-preview` | 2.00 | 12.00 | 2026-12-22 |
| `gemini` | `gemini-3.1-flash-lite` | 0.25 | 1.50 | 2026-12-22 |
| `xai` | `grok-4.7` | 2.00 | 6.00 | 2026-12-22 |
| `xai` | `grok-4.6` | 2.00 | 6.00 | 2026-12-22 |
| `xai` | `grok-4.5` | 2.00 | 6.00 | 2026-12-22 |
| `xai` | `grok-4.3` | 1.25 | 2.50 | 2026-12-22 |
| `xai` | `grok-4.20-0309-reasoning` | 1.25 | 2.50 | 2026-12-22 |
| `xai` | `grok-4.20-0309-non-reasoning` | 1.25 | 2.50 | 2026-12-22 |
| `xai` | `grok-4.20-multi-agent-0309` | 1.25 | 2.50 | 2026-12-22 |
| `deepseek` | `deepseek-flash` | 0.30 | 1.20 | 2026-12-23 |
| `deepseek` | `deepseek-v4-flash` | 0.30 | 1.20 | 2026-12-23 |
| `deepseek` | `deepseek-v4-flash-vision-exp` | 0.30 | 1.20 | 2026-12-23 |
| `deepseek` | `deepseek-v4-pro` | 1.32 | 3.96 | 2026-12-23 |
| `qwen` | `qwen4-max` | 1.50 | 4.50 | 2026-12-23 |
| `qwen` | `qwen3.8-max` | 2.00 | 6.00 | 2026-12-23 |
| `qwen` | `qwen3.8-flash` | 0.15 | 0.47 | 2026-12-23 |
| `qwen` | `qwen3.7-plus` | 0.40 | 1.60 | 2026-12-23 |
| `zai` | `glm-5.4` | 1.40 | 4.40 | 2026-12-19 |
| `zai` | `glm-5.3` | 1.40 | 4.40 | 2026-12-19 |
| `zai` | `glm-5.3-flash` | 0.15 | 0.50 | 2026-12-19 |
| `zai` | `glm-5.3-flashx` | 0.37 | 1.25 | 2026-12-19 |
| `anthropic` | `claude-mythos-5-1` | 10.00 | 50.00 | 2026-12-23 |
| `moonshot` | `kimi-k3.1-pro` | 2.00 | 10.00 | 2026-12-29 |
| `moonshot` | `kimi-k3.1-pro-highspeed` | 4.00 | 20.00 | 2026-12-29 |
| `moonshot` | `kimi-k3.2-flash` | 0.30 | 1.20 | 2026-12-29 |
| `minimax` | `MiniMax-M3.1-Flash` | 0.15 | 0.60 | 2026-12-23 |
| `minimax` | `MiniMax-M3` | 0.30 | 1.20 | 2026-12-23 |
| `minimax` | `MiniMax-M4` | 0.80 | 3.10 | 2026-12-23 |
| `minimax` | `MiniMax-M4-Highspeed` | 1.60 | 6.20 | 2026-12-23 |
| `mistral` | `mistral-large-4` | 0.70 | 2.10 | 2026-12-22 |
| `mistral` | `mistral-large-4-0` | 0.70 | 2.10 | 2026-12-22 |
| `mistral` | `mistral-small-4-0-26-03` | 0.15 | 0.60 | 2026-12-19 |
| `mistral` | `mistral-small-2603` | 0.15 | 0.60 | 2026-12-19 |
| `mistral` | `ministral-3-14b-25-12` | 0.20 | 0.20 | 2026-12-19 |
| `mistral` | `ministral-14b-2512` | 0.20 | 0.20 | 2026-12-19 |
| `mistral` | `ministral-3-8b-25-12` | 0.15 | 0.15 | 2026-12-19 |
| `mistral` | `ministral-8b-2512` | 0.15 | 0.15 | 2026-12-19 |
| `mistral` | `ministral-3-3b-25-12` | 0.10 | 0.10 | 2026-12-19 |
| `mistral` | `ministral-3b-2512` | 0.10 | 0.10 | 2026-12-19 |
| `mistral` | `mistral-5-flash` | 0.21 | 0.60 | 2026-12-18 |
| `mistral` | `mistral-5-0-flash` | 0.21 | 0.60 | 2026-12-18 |
| `mistral` | `mistral-5-nano` | 0.105 | 0.30 | 2026-12-18 |
| `mistral` | `mistral-5-0-nano` | 0.105 | 0.30 | 2026-12-18 |
| `bedrock` | `global.amazon.ergo-1.0` | 1.00 | 3.00 | 2026-12-19 |
| `bedrock` | `us.amazon.ergo-1.0` | 1.10 | 3.30 | 2026-12-19 |
| `anthropic` | `claude-mythos-5` | 10.00 | 50.00 | 2026-12-23 |
| `qwen` | `qwen4-35b-a3b` | 0.06 | 0.36 | 2026-12-23 |
| `cohere` | `command-r-plus-08-2024` | 2.50 | 10.00 | 2026-12-21 |
| `cohere` | `command-r-03-2024` | 0.50 | 1.50 | 2026-12-21 |
| `cohere` | `command-r` | 0.50 | 1.50 | 2026-12-21 |
| `cohere` | `command-r-plus-04-2024` | 3.00 | 15.00 | 2026-12-21 |
| `cohere` | `command-r-plus` | 3.00 | 15.00 | 2026-12-21 |
| `cohere` | `command-light` | 0.30 | 0.60 | 2026-12-21 |
| `meta` | `muse-wonder-1.0` | 4.00 | 20.00 | 2026-12-23 |
| `meta` | `muse-spark-1.3` | 1.25 | 4.25 | 2026-12-23 |
| `meta` | `muse-spark-1.2` | 1.25 | 4.25 | 2026-12-23 |
| `meta` | `muse-spark-1.1` | 1.25 | 4.25 | 2026-12-23 |
| `meta` | `muse-ember-1.0` | 0.10 | 0.50 | 2026-12-23 |
| `meta` | `muse-ember-1.1` | 0.07 | 0.35 | 2026-12-23 |
| `typesafe` | `jev-latest` | 0.042 | 0.00 | 2026-12-22 |
| `typesafe` | `jev-1.13.0` | 0.042 | 0.00 | 2026-12-22 |
| `typesafe` | `jev-1.14.0` | 0.042 | 0.00 | 2026-12-22 |

Meta rows are the standard Model API rates from Meta's
[pricing page](https://dev.meta.ai/docs/pricing-rate-limits), read on
2026-12-23, and apply only on
`https://api.meta.ai/v1`. The `muse-ember-1.0` input, cache and output rates
triple above 200,000 input tokens, for the whole request; `muse-ember-1.1` has
one rate at any length. The `muse-ember-1.1` row is the list rate (0.002 cache
read) that applies after Meta's free period (December 8 to December 15, 2026,
11:59pm PT), which is not bundled. This model has not been tested live.
Cache reads are priced and cache writes stay unknown. Meta rows price tokens
only; Meta's web search, code execution and Realtime Voice session charges are
not bundled, and native `meta` preflight sends no tools. The Contributor IDs
(`muse-spark-1.3-contributor`, `muse-spark-1.2-contributor`) have no row, so
their price is unknown. Meta removed both from Model API on 2026-12-16 and requests to them fail,
so they are bundled as two `meta` retirement rows naming the Standard ID as the
replacement, billed at Standard rates (see [retirements](retirements.md)). A Muse
Code subscription is not affected.

The `claude-mythos-5` row comes from its
[model page](https://platform.claude.com/docs/en/models/mythos-5/overview),
read on 2026-12-23: 10.00 input, 1.00 cache read and 50.00 output. Anthropic
publishes cache-write rates for this model, 12.50 (5-minute) and 20.00 (1-hour)
per million tokens, but they are not bundled on purpose. A run that reports
cache writes therefore has an unknown cost, and its decision is `inconclusive`
(exit 3) instead of `pass`. A request that asks for a write also has no cost
before the run. Access is limited to verified organizations.

The `qwen4-35b-a3b` row is the Singapore/International list rate on
[Alibaba's pricing page](https://www.alibabacloud.com/help/en/model-studio/model-pricing),
read on 2026-12-23, one band up to 1M input tokens; the free quota is excluded.
Its cache prices are shown only in the account console, so reported cache hits
or writes leave cost unknown. No Qwen retirement rows are bundled. Two live
requests on the native route on 2026-12-05 reported usage the bundled rates
price; with `max_output_tokens` 8 the reply reported 8 output tokens and no
visible text, so allow room above the expected answer.

DeepSeek rows use peak rates (input, cache hit, output); off-peak is half. The Bedrock rows are keyed by the inference-profile ID, apply only on a `bedrock-runtime` host and include the AWS 30-minute cache write rate; the bare `amazon.ergo-1.0` and an `eu.` profile have no row. DeepSeek's pricing page lists `deepseek-v4-flash` and
`deepseek-v4-flash-vision-exp` as retired legacy names that `deepseek-flash` (V4.1-Flash-1214) serves at the Flash price; it gives no retirement date, so those rows stay priced. Mistral prints two non-alias IDs for Small 4 and each Ministral 3 size; a one-request smoke on 2026-12-02 showed the API accepts `mistral-small-2603`, `ministral-14b-2512`, `ministral-8b-2512` and `ministral-3b-2512` and rejects the longer versioned IDs (`Invalid model`), which keep their price rows because the model pages print them. Cohere rows come from the legacy-model FAQ on `cohere.com/pricing`; it states the deprecated rates (`command-r`, `command-r-plus` as the aliases of the 03-2024 and 04-2024 models, and `command-light`) for existing customers, gives no shutdown date, and lists `command` at a legacy rate for existing customers without a bundled row; no other Command model has a row. Z.ai rows use input, cache read and output rates. The Z.ai page re-read on 2026-12-03 matches all four rows and lists cached-input storage as limited-time free; storage is not priced here. Qwen rows use USD list rates; the
Qwen 3.7 Plus source currently shows a temporary 20% discount, so this snapshot
is a conservative estimate for that model. It has a higher band above 256k
input. GPT-5.5, GPT-6 and several Grok/Gemini IDs have long-context bands.
Grok's higher rate applies to the whole request once the prompt, cached
tokens included, reaches 200,000 input tokens. GPT-6.1 Sol
has a $0.10 cached-input rate for up to 272k input tokens and $0.20 above
that threshold. See
[`data/models.json`](../../llm_preflight/data/models.json) and
[pricing and safety](pricing-and-safety.md).

### GPT-6.1 Terra

The [official model page](https://developers.openai.com/api/docs/models/gpt-6.1-terra)
lists `gpt-6.1-terra` with a 1,050,000-token context window, up to 128,000
output tokens, text/image input and text output. Reasoning efforts are `none`,
`low`, `medium` (default), `high`, `xhigh` and `max`. Tool calling requires
Responses. This tool checks canonical tool definitions locally; it does not
execute tool calls or computer-use workflows.

The pricing row uses standard synchronous USD rates per million
tokens: $1 input, $0.05 cache reads, $1.25 cache writes (30-minute retention),
and $5 output. Above 272,000 total input tokens, input and cache rates double
and output costs $7.50 for the whole request. Twelve-hour cache writes, Fast,
Batch/Flex and regional processing require their own reviewed overrides.
The row becomes stale on 2027-01-22; strict pricing then blocks execution.
OpenAI retirement status remains unknown when its deprecations page does not
list an ID, except `gpt-daybreak-blue-latest` and `gpt-daybreak-red-latest`,
which their own model pages call deprecated (`retiring`, no date). Pricing coverage does not establish account access or approval.

The automatic discovery example includes Terra and recommends the Responses
adapter. Deterministic Chat Completions and Responses fixtures verify text
transport, configured Responses reasoning effort, complete response status,
cache usage and cost estimates. Terra and Sol each passed 8/8 cases in the
October 29 native comparison. Earlier Sol observations retain their original
route, settings and date.

### Native Qwen 3.8 corrections in source

The Qwen 4 Max, Qwen 3.8 Max and Flash rows use Model Studio Singapore/International standard
input/output prices, rechecked against [Alibaba's pricing page](https://www.alibabacloud.com/help/en/model-studio/model-pricing)
on December 23. Other regions and deployment scopes require their own reviewed
overrides. For these models, [cache prices](https://www.alibabacloud.com/help/en/model-studio/context-cache)
must come from the account console. The source defaults their cache-hit rate
to `null`, so reported cache hits leave cost unknown until an explicit reviewed
override is supplied. `qwen4-max` has no bundled cache-write rate either (it was
1.875), so writes reported as `cache_write_tokens`, or as Alibaba's
`prompt_tokens_details.cache_creation_input_tokens`, also leave cost unknown,
as can a reply that
[leaves out the count](pricing-and-safety.md#pricing-confidence) after the request
asked for a write.
Plan estimates price the input of a request that asks for no cache write at the
standard rate; one that asks for a write has an
[unknown cost](pricing-and-safety.md#pricing-confidence), and so does one on
every other Qwen row without a write rate. QwenCloud cache prices are
not substituted.

2.22.0 also uses `max_completion_tokens` for native Qwen 3.8
Max, Max-0902 and Flash, covering reasoning plus answer; `qwen4-max` uses it
too. Planner, doctor and
transport reject token-limit fields in provider options. An explicit legacy
`max_tokens` setting requires explicitly disabled thinking. The
[native smoke guide](native-providers.md#direct-glm-deepseek-and-qwen-checks) supplies an example usable with
installed 2.21.2 by setting the combined-limit parameter and pricing override
explicitly. These fixes do not change OpenRouter requests or prior results.

### Gemini 4 and Flash pricing transitions

Google's [October changelog](https://ai.google.dev/gemini-api/docs/changelog)
announces GA of `gemini-4-argon` on October 13. The
[migration guide](https://ai.google.dev/gemini-api/docs/latest-model) and
[pricing page](https://aistudio.google.com/docs/pricing) document these
standard synchronous USD rates per million tokens. The Argon and Carbon rates
were read again on 2026-12-22; the Flash rates were rechecked on the same day:

| Model | Period | Input | Cached input | Output, including thinking |
|---|---|---:|---:|---:|
| `gemini-4-argon`, `gemini-4-carbon` | Current (introductory rates ended 2026-11-30) | 4.00 | 0.20 | 20.00 |
| `gemini-3.6-flash`, `gemini-3.8-flash` | Through 2026-12-31 | 0.75 | 0.075 | 3.75 |
| `gemini-3.6-flash`, `gemini-3.8-flash` | From 2027-01-01 | 1.50 | 0.15 | 7.50 |

From 2027-01-12 Google charges cache writes on every Gemini 4 model at 1.25
times the Standard input rate (Gemini 3 and earlier are unchanged), per the
[pricing page](https://aistudio.google.com/docs/pricing) and
[caching page](https://aistudio.google.com/docs/caching#gemini-4-caching-pricing-changes):

| Model | From | Cache write |
|---|---|---:|
| `gemini-4-argon`, `gemini-4-carbon` | 2027-01-12 | 5.00 |
| `gemini-4-hydrogen`, `gemini-helium` | 2027-01-12 | 1.875 |
| `gemini-4-neon` | 2027-01-12 | 3.75 |

Google's responses report no count of written tokens, so from that date the
cost of a Gemini 4 request with uncached input and no reported write count is
unknown: the run is `inconclusive` and lists the model under `unpriced_models`.
Plans and cost caps price input at the write rate. A models data file (overlay)
row follows the same rule; one that states no write rate also has an unknown
estimate and maximum before the run, so a run with a cost limit is refused. To
keep the run priced, set
`input_cost_per_million` at the write rate (5.00 for `gemini-4-argon` and
`gemini-4-carbon`, 1.875 for `gemini-4-hydrogen` and `gemini-helium`, 3.75 for `gemini-4-neon`)
together with `output_cost_per_million` on the model yourself. A model with your
own prices stays priced only without a `cache_write_input_cost_per_million` on the model or in a
`pricing_tiers` entry: a write rate you set does not make the unreported write count known, so the cost
is unknown as for the bundled row. Google bills writes at 1.25 times input, so
input at the write rate keeps plans and caps an upper bound.

The tool selects these published rates using the current UTC date. A scheduled
price change does not renew snapshot freshness: strict pricing checks still
require a recent review. Explicit owner prices retain precedence.

`gemini-3.5-flash` and `gemini-3.7-flash` are no longer available in Google AI
Studio; their endpoints are not shutting down and requests route to 3.6 and 3.8
respectively. Google calls `gemini-3.5-flash` deprecated, with no shutdown
date, so the tool reports it as `retiring` with `gemini-3.6-flash` as the
replacement; it reports `gemini-3.7-flash` as active. Both verdicts name the
route. The tool still leaves their effective price unknown, including saved
official prices. Use the direct model or supply an explicitly reviewed owner
rate. The September comparison remains historical evidence.

Gemini 3.6 Flash and later ignore `temperature` and `topP` values that are in
range, so the default `temperature: 0` does not make their replies repeatable;
see Google's
[deprecations page](https://aistudio.google.com/docs/deprecations) for 3.6 Flash
and its
[Gemini 3.6 notes](https://aistudio.google.com/docs/whats-new-gemini-3.6#api-changes-and-parameter-updates)
for later models. The tool sends these values unchanged to 3.6 and 3.8 Flash,
so an out-of-range value gets Google's own HTTP 400.

Argon shares a 1,048,576-token window across input, thinking and output.
The native GenerateContent adapter supports synchronous requests capped at
65,536 thinking-plus-output tokens. It omits ignored sampling parameters,
accepts `thinkingConfig.thinkingLevel` values `LOW`, `MEDIUM`, `HIGH`, and
rejects explicit `cachedContent` because only implicit caching is supported.
Carbon takes the same request shape and the same checks, per Google's
[Gemini 4 Carbon notes](https://aistudio.google.com/docs/whats-new-gemini-4-carbon);
its prices above were read from the official pricing page on 2026-12-22.
Neon takes the Argon checks plus `XHIGH`; `MINIMAL` is rejected, per Google's
[Gemini 4 Neon notes](https://aistudio.google.com/docs/whats-new-gemini-4-neon).
Neon's rates are flat across the whole window: 3.00 input, 0.15 cached input and
15.00 output (USD per million tokens), read from the official pricing page on
2026-11-19.
Helium takes the Argon checks plus `MINIMAL` and `XHIGH`, so it accepts
`MINIMAL` through `XHIGH`; Hydrogen takes the Argon checks plus `XHIGH`.
Provider options cannot override the output cap used in the plan. Background
long decode and server-managed conversation state are outside this adapter.

The tool keeps its existing 256-token default and any explicit output cap.
Google recommends at least 32,768 for existing applications with smaller caps;
review that increase against your own budget. The bounded
[`gemini-4-carbon.json`](../../examples/gemini-4-carbon.json) example explicitly
chooses 32,768 tokens, `LOW` thinking, one request, no retries and a $0.66
estimated-cost ceiling. Preview and check its local fixtures without spending, from a **source
checkout** (the wheel does not ship `examples/`):

```bash
llm-preflight examples/gemini-4-carbon.json --contract-check --json
llm-preflight examples/gemini-4-carbon.json --dry-run --json
```

`gemini-4-argon` is deprecated and shuts down on 2026-12-15, when its requests
route to `gemini-4-carbon` at the same standard rates, so the example names
`gemini-4-carbon`.

Implicit cache discounts are applied only when usage reports a cache hit.

### Anthropic pricing and request updates in 2.19.1

Reviewed on **2026-10-07** and rechecked unchanged on 2026-10-26. The
[Haiku 5.5 model page](https://platform.claude.com/docs/en/models/haiku-5-5/overview)
documents `claude-haiku-5-5` with these standard synchronous USD rates per
million tokens:

| Total input length | Input | Cached input | Output |
|---|---:|---:|---:|
| Up to 100,000 tokens | 0.10 | 0.01 | 0.50 |
| Above 100,000 tokens | 0.50 | 0.05 | 2.50 |

The band applies to the full request, including cached input. Haiku 5.5 has
a 1M-token context window, up to 128K output tokens and adaptive thinking with
`medium` effort by default. The native text adapter omits `temperature`;
configure effort through `request.provider_options.anthropic.output_config`.
The model accepts images, but this project's Anthropic adapter remains text-only.

The [October 7 announcement](https://www.anthropic.com/claude-haiku-5-5)
also cuts `claude-sonnet-5-5` cache reads from $0.20 to **$0.10** per million
tokens. Its input and output rates remain $2 and $10. The announcement is
the updated snapshot source because the older Sonnet overview still lists
the previous cache-read rate.

Anthropic reports uncached input, cache reads and cache writes separately.
The adapter now sums them into total input and retains the cache-write count.
Five-minute and one-hour writes have different prices. Only
`claude-mythos-5-1` bundles the five-minute write rate. On every other
Anthropic row, a request with `cache_control` has an
[unknown cost](pricing-and-safety.md#pricing-confidence) before the run. When a response
reports one-hour writes (`cache_creation.ephemeral_1h_input_tokens` above
zero), its cost estimate is unavailable. An owner override that supplies
input, output and write rates together keeps precedence and is used as given;
a write rate alone does not replace the bundled one. `speed` other than `standard` is refused on
every Anthropic row, because fast mode has its own rates. `inference_geo: us` in
`provider_options.anthropic` multiplies every token category by 1.1 on bundled
Anthropic rows, as the official pricing page lists; `claude-haiku-4-5-20251001`
and `claude-opus-4-5-20251101` do not support the option and refuse any `inference_geo` at plan time.
`global` or no option is the standard cost, a reported `not_available` is the
standard cost even when `us` was requested, any other requested value leaves the
cost unavailable, and an owner override is used as given. A response that
reports `us` is priced the same way.
A workspace `default_inference_geo` is not visible to the plan estimate, so the estimate stays about 9% low there until the run reports its actual cost. For any Anthropic row other than `claude-mythos-5-1`, supply a reviewed
`cache_write_input_cost_per_million` matching the configured cache lifetime,
including any applicable input tiers, or reported writes make the cost
estimate unavailable.

### OpenAI cache-write pricing correction

Rechecked October 16 UTC against each model's official page. Version 2.21.0
adds the published cache-write rate for the first six models below; their
cache-read rates and long-context input/output tiers were already bundled. The
`gpt-6-cyber` row was read on 2026-12-21. Standard USD write rates per million
tokens:

| Model | Up to 272,000 total input tokens | Above 272,000 total input tokens |
|---|---:|---:|
| [`gpt-5.6-luna`](https://developers.openai.com/api/docs/models/gpt-5.6-luna) | 0.25 | 0.50 |
| [`gpt-5.6-terra`](https://developers.openai.com/api/docs/models/gpt-5.6-terra) | 2.50 | 5.00 |
| [`gpt-5.6-sol`](https://developers.openai.com/api/docs/models/gpt-5.6-sol) | 6.25 | 12.50 |
| [`gpt-6-astra`](https://developers.openai.com/api/docs/models/gpt-6-astra) | 12.50 | 25.00 |
| [`gpt-6-sol`](https://developers.openai.com/api/docs/models/gpt-6-sol) | 2.50 | 5.00 |
| [`gpt-6-luna`](https://developers.openai.com/api/docs/models/gpt-6-luna) | 0.125 | 0.25 |
| [`gpt-6-cyber`](https://developers.openai.com/api/docs/models/gpt-6-cyber) | 25.00 | 50.00 |

Only the 30-minute write rates are bundled. OpenAI also lists 12-hour write rates
(50.00 and 100.00 for `gpt-6-cyber`), which are not stored because GPT-6,
`gpt-5.6-luna`, `gpt-5.6-terra`, `gpt-5.6-sol` and `gpt-5.6-cyber` runs refuse
`prompt_cache_retention` other than `30m`.

The adapter already retains reported cache-write counts. Cost accounting now
prices those counts and the no-spend budget includes the possible write
premium, 1.25 times the applicable input rate. Cache writes count toward the
full request's 272k threshold. GPT-6.1 Sol's write rates remain as below.
GPT-5.6 Sol's rates rose after its promotional pricing ended. On 2026-12-02
the official model and pricing pages list, per million tokens, input 5.00,
output 30.00, cache read 0.50 and cache write 6.25 up to 272,000 input tokens,
and 10.00, 45.00, 1.00 and 12.50 above it; the table above shows the new write
rates. GPT-5.6 Terra's rates were re-read and are unchanged.

### Cache-read rates for older OpenAI and Claude rows

Checked 2026-11-12 against each model's official pricing page; the rows in the table above were reviewed again on 2026-12-22, when
`gpt-4.1-nano` gained its published cache-read rate of 0.025. These eight
rows now price cache reads at the published rate instead of the full input
rate. Standard USD rates per million tokens:

| Model | Input | Cache read |
|---|---:|---:|
| [`gpt-4.1`](https://developers.openai.com/api/docs/models/gpt-4.1) | 2.00 | 0.50 |
| [`gpt-4.1-mini`](https://developers.openai.com/api/docs/models/gpt-4.1-mini) | 0.40 | 0.10 |
| [`gpt-4.1-nano`](https://developers.openai.com/api/docs/models/gpt-4.1-nano) | 0.10 | 0.025 |
| [`gpt-5.4-mini`](https://developers.openai.com/api/docs/models/gpt-5.4-mini) | 0.75 | 0.075 |
| [`gpt-5.4-nano`](https://developers.openai.com/api/docs/models/gpt-5.4-nano) | 0.20 | 0.02 |
| [`claude-fable-5`](https://platform.claude.com/docs/en/about-claude/pricing) | 10.00 | 1.00 |
| [`claude-opus-5`](https://platform.claude.com/docs/en/about-claude/pricing) | 5.00 | 0.50 |
| [`claude-sonnet-5`](https://platform.claude.com/docs/en/about-claude/pricing) | 2.00 | 0.20 |

Cache writes stay unbundled for these rows, so a result that reports cache
writes still has no cost estimate.

### GPT-6.1 Sol pricing and request limits

The [official model page](https://developers.openai.com/api/docs/models/gpt-6.1-sol)
was rechecked on 2026-10-26. Standard synchronous USD rates per million tokens:

| Input length | Input | Cached input | Cache writes | Output |
|---|---:|---:|---:|---:|
| Up to 272,000 tokens | 2.00 | 0.10 | 2.50 | 10.00 |
| Above 272,000 tokens | 4.00 | 0.20 | 5.00 | 15.00 |

The band applies to the full request, using total input tokens before cache
discounts. Reported cache reads and writes are priced separately; the no-spend
plan includes the possible write premium. Fast mode, Batch/Flex, regional
premiums, and tool charges require rates appropriate to those services.

The model has a 1,050,000-token context window and a 128,000-token maximum
output. Reasoning efforts are `low`, `medium` (default), `high`, `xhigh`, and
`max`; `none` and `minimal` are unsupported. The project omits `temperature`.
Chat Completions supports text requests; tool calling requires Responses.
The project's minimal Responses adapter currently accepts text requests.

### GLM-5.3 pricing and request limits

The [official Z.ai pricing page](https://docs.z.ai/guides/overview/pricing)
was rechecked on 2026-10-26: $1.40 input, $0.26 cached input and $4.40 output
per million tokens for the standard native API. Cache storage is temporarily
free; estimates exclude storage charges if that offer changes.
The route is `https://api.z.ai/api/paas/v4/chat/completions`, with
`provider: "zai"` and `ZAI_API_KEY`. Coding Plan subscription quotas and
OpenRouter routed prices are separate from these standard API rates.

[GLM-5.3's model guide](https://docs.z.ai/guides/llm/glm-5.3) documents
text-only input, a 1M-token context and up to 128K output tokens. Reasoning
is always enabled: `low`, `high`, and `max` are supported, with `max` the
default. The native adapter rejects disabled reasoning and unsupported
efforts before transport. Use `request.provider_options.zai.reasoning_effort`
to select `low` for the bounded comparison. Reported completion usage is
priced in full, including reasoning; internal reasoning text is excluded from
response validation.

The [dated comparison](observed-model-comparison.md) now includes native Z.ai
GLM-5.3, Flash and FlashX observations from October 29: each passed 7/8 cases.
The invoice-label or raw-JSON contract failures remain visible. Historical
OpenRouter/Relace measurements retain that host's separate route and prices.

Native Z.ai catalogue discovery is not implemented. Enter `glm-5.3` explicitly
for native runs, or discover `z-ai/glm-5.3` through OpenRouter using its live
route prices. A successful discovery is not an access or compatibility probe.

### Amazon Ergo through OpenRouter

No official snapshot row covers the OpenRouter ID `amazon/ergo-1.0`, which the
`openrouter` route reaches. Its price stays `unknown` until `pricing-refresh --write`
stores the price from OpenRouter's public catalog with the source
`live catalog`, which needs no key; a native or Bedrock rate is never applied to it.
See [Amazon Ergo](native-providers.md#amazon-ergo) for this example and the native `bedrock` provider.

## Gaps vs this documentation version

These IDs are **not** in the snapshot table because they are not public
first-party routes we can price honestly:

| Gap | Status |
|---|---|
| Z.ai native catalogue | Native `glm-5.3` chat is supported; discovery uses OpenRouter or explicit model entries. |
| TypeSafe Jev as a chat model | Catalogue-visible typed-decision route only. |

The [GitHub Marketplace Action guide](../automation/github-action.md) shows
how to use a published package with its release-tag Action.

See [`examples/frontier-candidates.json`](../../examples/frontier-candidates.json)
for a current flagship example set, and
[`examples/xai-candidates.json`](../../examples/xai-candidates.json) for the
Grok models, which run without a cost limit.
