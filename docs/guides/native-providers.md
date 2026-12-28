# Check current native models

**Last reviewed:** 2026-12-22

Version 2.23.0 adds native Kimi, MiniMax, Mistral and
Cohere text routes, GPT-6.1 Terra pricing, GLM Flash siblings and restricted
Mythos pricing. Install `llm-preflight>=2.23.0` to use these additions.
The `bedrock` provider needs 2.28.0 or later.
The `meta` provider needs 2.29.0 or later.

The [October 29 comparison](observed-model-comparison.md) now supplies live
observations for 19 native routes, including Terra, Kimi K3.1 Pro and GLM Flash/FlashX.
It does not establish native MiniMax, Mistral or Cohere access; their keys were
unavailable. [Later runs](observed-model-comparison.md) measured `MiniMax-M3`,
`mistral-large-4`, `MiniMax-M4`, and on 2026-12-19 `mistral-5-flash` and `mistral-5-nano`. Restricted Mythos and Kimi Highspeed were not accessible in the
preceding smoke, so neither appears as a successful measurement.

Use a local contract to define the response your application needs, then
preview the actual provider request and estimated cost. Passing local fixtures
verifies the validator. It does not measure a model, run your application's
parser or grant approval for a live request.

## Choose the route and example

| Provider | Model ID | Default credential | Bounded source example |
|---|---|---|---|
| `openai` | `gpt-6.1-terra` | `OPENAI_API_KEY` | [Terra](../../examples/gpt-6.1-terra.json) |
| `zai` | `glm-5.3-flash` | `ZAI_API_KEY` | [GLM Flash](../../examples/glm-5.3-flash.json) |
| `zai` | `glm-5.3-flashx` | `ZAI_API_KEY` | [GLM FlashX](../../examples/glm-5.3-flashx.json) |
| `moonshot` | `kimi-k3.1-pro` | `MOONSHOT_API_KEY` | [Kimi Pro](../../examples/kimi-k3.1-pro.json) |
| `moonshot` | `kimi-k3.1-pro-highspeed` | `MOONSHOT_API_KEY` | [Kimi Highspeed](../../examples/kimi-k3.1-pro-highspeed.json) |
| `minimax` | `MiniMax-M4` | `MINIMAX_API_KEY` | [MiniMax M4](../../examples/minimax-m4.json) |
| `minimax` | `MiniMax-M3.1-Flash` | `MINIMAX_API_KEY` | [MiniMax Flash](../../examples/minimax-m3.1-flash.json) |
| `minimax` | `MiniMax-M3` | `MINIMAX_API_KEY` | [MiniMax M3](../../examples/minimax-m3.json) |
| `mistral` | `mistral-large-4` | `MISTRAL_API_KEY` | [Mistral Large 4](../../examples/mistral-large-4.json) |
| `mistral` | `mistral-5-flash` | `MISTRAL_API_KEY` | [Mistral 5 Flash](../../examples/mistral-5-flash.json) |
| `mistral` | `mistral-5-nano` | `MISTRAL_API_KEY` | [Mistral 5 Nano](../../examples/mistral-5-nano.json) |
| `meta` | `muse-spark-1.3` | `MODEL_API_KEY` | none yet; set `provider: "meta"` and the model ID |
| `cohere` | `command-a-plus-05-2026` | `COHERE_API_KEY` | [Cohere Command A+](../../examples/cohere-command-a-plus.json) |
| `anthropic` | `claude-mythos-5-1` | `ANTHROPIC_API_KEY` | [Restricted Mythos](../../examples/mythos-5.1-restricted.json) |
| `foundry` | `MAI-Thinking-1` | `FOUNDRY_API_KEY` | [Foundry MAI](../../examples/foundry-mai-thinking-1.json) |
| `bedrock` | `global.amazon.ergo-1.0` | `AWS_BEARER_TOKEN_BEDROCK` | [Bedrock Ergo](../../examples/bedrock-amazon-ergo-1.0.json) |

Model IDs are case-sensitive. The `moonshot` provider names Kimi's native API;
it uses `https://api.moonshot.ai/v1`. MiniMax uses `https://api.minimax.io/v1`.
MiniMax's US-hosted endpoint `https://api-us.minimax.io/v1` bills MiniMax-M4 and
MiniMax-M4-Highspeed at higher rates, so bundled prices do not apply there and
cost stays unknown; set reviewed `input_cost_per_million`,
`output_cost_per_million` and `cached_input_cost_per_million` from MiniMax's
pricing page for that deployment. Mistral uses `https://api.mistral.ai/v1`, and Cohere uses
`https://api.cohere.com/v2`. Each route authenticates with its own environment
variable. Provider credentials and output caps never come from discovery.

## Direct GLM, DeepSeek and Qwen checks

These direct routes bypass OpenRouter. Their deterministic protocol fixtures
pass. The [dated comparison](observed-model-comparison.md) distinguishes native
and routed observations; those observations apply to their recorded date and
route. DeepSeek's current Flash alias changed after the October 14 observation.
GLM Flash and FlashX have their own examples in
[the table above](#choose-the-route-and-example).

| Model | Provider | Native API model ID | Credential |
|---|---|---|---|
| GLM 5.3 | `zai` | `glm-5.3` | `ZAI_API_KEY` |
| DeepSeek V4.1 Flash | `deepseek` | `deepseek-flash` | `DEEPSEEK_API_KEY` |
| Qwen 3.8 Max | `qwen` | `qwen3.8-max` | `DASHSCOPE_API_KEY` |

Z.ai uses its dedicated adapter at `https://api.z.ai/api/paas/v4`.
DeepSeek uses the shared OpenAI-compatible adapter at
`https://api.deepseek.com/v1`. Qwen uses the same wire protocol with a
Model Studio endpoint and native credentials. Sharing an adapter does not
send traffic through OpenRouter.

### Configure the actual account

Copy [the three-model smoke example](../../examples/native-chinese-smoke.json)
to `native-smoke.json` in your project. Put the native keys in your shell or
`.env.production` beside that copy. An OpenRouter key cannot authenticate
these routes.

For Qwen, set the model's `base_url` to the endpoint shown by your Model Studio
workspace. Current [Alibaba documentation](https://www.alibabacloud.com/help/en/model-studio/qwen-api-via-openai-chat-completions)
uses workspace-scoped URLs, for example
`https://WORKSPACE_ID.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1`
for Singapore. Replace `WORKSPACE_ID`; other regions use different hosts.
The package's legacy international default remains available for accounts
that use it. Confirm the account endpoint before a live run.

The example's Qwen override records Singapore/International list prices.
Review the account's region and deployment scope against
[Model Studio pricing](https://www.alibabacloud.com/help/en/model-studio/model-pricing).
Its cache-hit rate is deliberately `null`: Alibaba directs Qwen 3.8 and
Qwen 4 Max cache prices to the account console, so `qwen4-max` has no bundled
cache-hit or cache-write rate either. Copy the reviewed rates into
`cached_input_cost_per_million` and `cache_write_input_cost_per_million` in your
local configuration, together with `input_cost_per_million` and
`output_cost_per_million`, before relying on cached cost figures. Otherwise
requests that report cache hits, or writes as `cache_write_tokens` or Alibaba's
`prompt_tokens_details.cache_creation_input_tokens`, retain unknown cost;
neither OpenRouter nor QwenCloud cache rates are substituted. So does a reply
that [leaves out the count](pricing-and-safety.md#pricing-confidence) after the
request asked for a write. A request that
asks for a cache write on a Qwen model without a write rate has an
[unknown cost](pricing-and-safety.md#pricing-confidence) before the run.

### Validate the three routes locally

```bash
llm-preflight native-smoke.json --contract-check --json
llm-preflight native-smoke.json --doctor --json
llm-preflight native-smoke.json --pricing-check --json
llm-preflight native-smoke.json --dry-run --json
```

These commands do not generate model responses. Missing keys fail doctor;
expired review dates fail strict price checks. Confirm the selected endpoint (a custom `base_url` shows only its host after
`--dry-run --json`; read the full route in the config),
prices and three-request plan before approving live execution.

The example uses one request per model, no retries or warmups, low reasoning,
a 4,096-token combined output setting and a $0.10 estimated-cost cap. It sets
Qwen's `max_tokens_parameter` explicitly to `max_completion_tokens`, so that
setting also works with installed 2.21.2. The automatic Qwen default correction
ships in 2.22.0.
In that release, planner, doctor and transport also reject overrides of
model, messages, streaming and token-limit fields in provider options for all
three native routes. Set `request.max_output_tokens` instead. On Qwen, a legacy
`max_tokens` model parameter is accepted only with explicitly disabled thinking.

[GLM 5.3](https://docs.z.ai/guides/llm/glm-5.3) requires reasoning enabled.
[DeepSeek](https://api-docs.deepseek.com/quick_start/pricing/) names V4.1 Flash
`deepseek-flash`. Native Model Studio uses `enable_thinking` and
`reasoning_effort`; OpenRouter's `reasoning.enabled` field is a different
request format. The earlier routed Qwen rejection does not establish whether
the native request will work for your account.

Provider limits and token-based estimates are not an invoice guarantee;
Alibaba documents possible overrun of the combined limit by up to ten tokens.
A successful synthetic protocol fixture is not a live model result. Keep new
native observations separate from the [recorded routed comparison](observed-model-comparison.md).

## Meta Muse

`provider: "meta"` calls the Meta Model API at the default route
`https://api.meta.ai/v1` (Chat Completions, streamed), with the key from
`MODEL_API_KEY`; keys start with `LLM_`. The output cap is sent as
`max_completion_tokens`. This route is covered by mocked protocol fixtures
only; no live request has been made against it.

- Priced IDs: `muse-wonder-1.0`, `muse-spark-1.3`, `muse-spark-1.2`,
  `muse-spark-1.1`, `muse-ember-1.1` and `muse-ember-1.0`, at Meta's standard
  rates (see [current snapshots](current-snapshots.md)). The higher
  `muse-ember-1.0` rates apply to the whole request once input passes 200,000
  tokens; `muse-ember-1.1` has one rate at any length. Cache reads are priced;
  cache writes are unknown. The price applies only on `https://api.meta.ai/v1`.
- `muse-ember-1.1` is priced at its list rate, which applies after Meta's free
  period (December 8 to December 15, 2026, 11:59pm PT); the free period is not
  bundled. It has not been tested live.
- The Contributor IDs (`muse-spark-1.3-contributor`,
  `muse-spark-1.2-contributor`) are not priced and report an unknown price.
  Meta removed both from Model API on 2026-12-16 and requests to them fail, so
  they are bundled as retirement rows that name the Standard ID (`muse-spark-1.3`, `muse-spark-1.2`)
  as the replacement, billed at Standard rates. A Muse Code subscription is not
  covered.
- Preflight refuses, before any spend, `stop`, `n` above 1, `logprobs`, the
  presence and frequency penalties, `reasoning_effort: none`, `functions`,
  `tools` (such as hosted `web_search`), the
  [hosted-search keys](#request-and-price-limits) and image input (text only).
  Meta answers the first five with an error or does not support them. Tool and
  Realtime Voice charges are not priced.
- The `json` and `structured` presets set no `response_format` for `meta`, so
  a built-in test such as `strict-json-extraction` runs on Muse without JSON
  mode. For your own prompts, set
  `request.provider_options.meta.response_format`; that setting does not reach a
  built-in test with its own `provider_options`.
- A `discovery` source with provider `meta` lists models from `GET /v1/models`;
  `"include": "^muse-"` keeps the Muse models.
- A Muse model reached through OpenRouter or `openai_compatible` is not priced
  from this snapshot, and the Meta request checks above do not apply to it.

**OpenRouter.** [Muse Spark 1.3 on OpenRouter](../../examples/meta-muse-spark-1.3-openrouter.json)
uses `openrouter:meta/muse-spark-1.3`. The price comes from the live OpenRouter
catalog and is reported as `openrouter routed`; offline it is unknown, so
`--pricing-check` exits 1 until the catalog is refreshed or you supply your own
rates. The example sets no cost ceiling and does not require current pricing,
so its dry run stays available offline.

## Microsoft Foundry

`provider: "foundry"` calls the keyed v1 OpenAI-compatible route of your own
Foundry resource, so it has no default URL. Set `base_url` to the resource
route, which must be `https` and end `/openai/v1`, for example
`https://<resource>.services.ai.azure.com/openai/v1` (a project path such as
`.../api/projects/<project>/openai/v1` also works). Requests go to
`<base_url>/chat/completions` with `Authorization: Bearer` and the key from
`FOUNDRY_API_KEY`.

- `model` is the catalog ID. The optional `deployment` names your deployment
  and is sent as the request `model`; it defaults to `model`. It must be 1-64
  ASCII letters, digits, `.`, `_` or `-`, starting with a letter or digit.
- `api_version` is refused: the v1 route takes no version query.
- Only the Chat adapter is supported (`openai_responses` is refused), text
  only. `tools`, `functions`, `documents`, `connectors`, `web_search` and the
  [hosted-search keys](#request-and-price-limits) in `provider_options` are
  refused, as is a `service_tier` other than `standard` or `auto`.
- The output cap is sent as `max_completion_tokens`, which bounds reasoning and
  answer together. Set `max_tokens_parameter` to `max_tokens` to use the other
  name.
- A stream must end with `finish_reason: stop`; `length` and `content_filter`
  fail, and the error names the content filter. Azure's leading
  `prompt_filter_results` chunk is accepted. Usage comes from the final chunk.
- `MAI-Thinking-1` has a bundled retirement row (Preview, retires 2027-03-02)
  and an importance tier, but no bundled price: Microsoft's pricing page lists
  its rates as `$-`. Cost is unknown, so `--pricing-check` exits 1, and the dry run
  refuses when `max_estimated_cost_usd` or `require_current_pricing` is set,
  until you supply your own rates. `MAI-Code-2` and `MAI-Code-2-Flash` are not
  on Microsoft's pages and have no row. A `foundry:gpt-*` model does not
  reuse OpenAI prices, retirement rows or GPT-6 checks.
- Microsoft's
  [prompt caching page](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/prompt-caching)
  says cache writes can incur charges from GPT-5.6 (read 2026-12-28). For such a
  deployment, include `cache_write_input_cost_per_million` in your own price, or
  set `prompt_cache_options.mode` to `"explicit"`, which Microsoft documents for
  Standard pay-as-you-go.
- A bundled Foundry price applies only on an Azure host
  (`https://<name>.services.ai.azure.com/.../openai/v1` or
  `https://<name>.openai.azure.com/openai/v1`) and only when `deployment_type`
  (`global`, `data_zone` or `regional`) names a type the row prices. A gateway
  host or a missing or other type leaves the price unknown.
- Entra ID sign-in is not supported; use a resource key.
- The `foundry` provider is not yet live-smoked: it is tested with mocked
  fixtures only, so a real Foundry resource may still reveal differences.
- `init --template provider --provider foundry` refuses,
  because a starter cannot know your resource URL; copy
  [the example](../../examples/foundry-mai-thinking-1.json) and set
  `base_url`.
- `deployment` and `deployment_type`, when set, are part of the route
  fingerprint and `--replay`; configs without it hash as before.

## Amazon Bedrock

`provider: "bedrock"` calls the keyed Chat Completions route of one Region's
`bedrock-runtime` endpoint, so it has no default URL. Set `base_url` to
`https://bedrock-runtime.<region>.amazonaws.com/openai/v1` (https, no port,
credentials or query; FIPS, China and `bedrock-mantle` hosts are refused).
Requests go to `<base_url>/chat/completions` with `Authorization: Bearer` and
the Bedrock API key from `AWS_BEARER_TOKEN_BEDROCK`. There is no SigV4 signing
and no model listing, so the model ID is entered explicitly.

- `model` is the inference-profile ID, for example `global.amazon.ergo-1.0`,
  sent unchanged as the request `model`. An ARN is refused.
- Only the Chat adapter is supported (`openai_responses` is refused), text
  only. `tools`, `functions`, `documents`, `connectors`, `web_search` and the
  [hosted-search keys](#request-and-price-limits) in `provider_options` are
  refused, as is a `service_tier` other than `standard` or `auto`.
- The output cap is sent as `max_completion_tokens`, the parameter AWS's
  [Ergo model card](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-amazon-ergo-1-0.html)
  uses in its Chat Completions sample (AWS's
  [Chat Completions page](https://docs.aws.amazon.com/bedrock/latest/userguide/inference-chat-completions.html)
  names neither parameter). Ergo reasons within that cap, and the card advises
  keeping it at 8192 or more. Set `max_tokens_parameter` to `max_tokens` to use
  the other name.
- A stream must end with `finish_reason: stop`; `length` fails. Usage comes
  from the final chunk.
- Ergo is priced for two profiles from the model card: `global.amazon.ergo-1.0`
  (input 1.00, output 3.00, cache read 0.03, 30-minute cache write 1.25 per
  million tokens) and `us.amazon.ergo-1.0` (1.10, 3.30, 0.033, 1.375). The bare
  `amazon.ergo-1.0` and any other profile, such as `eu.`, have no bundled
  price, so cost is unknown until you supply your own rates. A bundled price
  applies only on a `bedrock-runtime` host; the same ID under `openai_compatible`
  or behind a gateway host is never priced from the snapshot.
- Ergo caches without being asked: the model card says "Implicit prompt
  caching — Yes", and AWS's
  [prompt caching page](https://docs.aws.amazon.com/bedrock/latest/userguide/prompt-caching.html)
  says no cache controls are required and that written tokens are billed at the
  cache-write rate (both read 2026-12-28). So when a reply reports no write
  count, a bundled or overlay price charges its uncached input at the write rate,
  or at the input rate where that is higher; the figure can then be too high.
  Cached tokens keep the read rate, a reported count (0 included) is used as it
  is, and your own price is used as you wrote it. A models data file (overlay) row
  with no `cache_write_input_cost_per_million` has an unknown cost: a run with a
  cost limit is refused, and without one a reply with uncached input and no write
  count ends the run `inconclusive`. Unconfirmed: no sentence about Ergo itself
  states the charge, and AWS names no write-count field or off switch for Ergo on
  Chat Completions. The caching page states a minimum of 1,024 tokens for explicit
  cache checkpoints and none for implicit caching, so for a short prompt the write
  rate may be too high (read 2026-12-28).
- OpenAI GPT-5.6 and later (`openai.` IDs, with any profile prefix) also write
  without being asked: AWS's
  [prompt caching page](https://docs.aws.amazon.com/bedrock/latest/userguide/prompt-caching.html)
  says `implicit` caching is their default and bills written tokens at 1.25 times
  the uncached input rate (read 2026-12-28). So an overlay row with no
  `cache_write_input_cost_per_million` has an unknown cost, and a run with a cost
  limit is refused. To keep a known cost, state the rate. With the rate stated, a
  reply with no write count has its uncached input
  [priced at that rate](pricing-and-safety.md#pricing-confidence) where the
  request could write and sent at least 1,024 tokens. For the models below
  you can instead set
  `request.provider_options.prompt_cache_options.mode` to `"explicit"` with no
  breakpoint, because their AWS model cards list explicit caching on Chat
  Completions, the only route used (read 2026-12-28): `gpt-6-astra`,
  `gpt-6-cyber`, `gpt-6-luna`, `gpt-6-sol`, `gpt-6.1-sol`, `gpt-6.2-astra`,
  `gpt-6.2-cyber`, `gpt-6.2-sol`, `gpt-6.3-astra`, `gpt-daybreak-blue-6-luna`
  and `gpt-daybreak-blue-6-sol`.
- For every other GPT-5.6 or later model the setting does not make the cost
  known. That includes a model not listed here, and `gpt-5.6-cyber`,
  `gpt-5.6-luna`, `gpt-5.6-sol`, `gpt-5.6-terra`, `gpt-6.1-terra` and
  `gpt-daybreak-blue-5.6-sol`, whose cards call explicit caching "Responses API
  only". The caching page lists breakpoints on Chat Completions for GPT-5.6 Sol,
  Terra and Luna, against their cards. No live request has settled it.
- Bedrock has its own retirement rows (see [retirements](retirements.md)). The
  verdict reads the Region of `base_url`; a Region the AWS page does not list is
  `unknown`.
- A short-term Bedrock key works only in the Region that issued it, so the
  Region in `base_url` must match.
- The `bedrock` provider is not yet live-smoked: it is tested with mocked
  fixtures only, so a real Bedrock endpoint may still reveal differences.
- `init --template provider --provider bedrock` refuses,
  because a starter cannot know your Region; copy
  [the example](../../examples/bedrock-amazon-ergo-1.0.json) and set
  `base_url`.

## Amazon Ergo

Amazon Ergo (`amazon.ergo-1.0`) has a native route through the
[`bedrock` provider](#amazon-bedrock) and an OpenRouter route.

**Amazon Bedrock (not live-smoked, mocked fixtures only).** Copy
[Ergo on Bedrock](../../examples/bedrock-amazon-ergo-1.0.json), set `base_url`
to your Region's `bedrock-runtime` route and keep `model` as the `global.` or
`us.` inference-profile ID. Both profiles have bundled prices from the AWS model
card; the bare ID and other profiles are unknown. `--contract-check`,
`--pricing-check` and `--dry-run` need no key.

**OpenRouter (checked in the example).** Copy
[Ergo through OpenRouter](../../examples/amazon-ergo-1.0-openrouter.json),
which uses `provider: "openrouter"` and `model: "amazon/ergo-1.0"` with
`OPENROUTER_API_KEY`, which a run needs. `--contract-check` and `--dry-run`
need no key. The price stays `unknown` whether or not a key is set, and
`--dry-run` cannot enforce a cost cap while it is unknown, so the example
bounds the run with `max_requests`. To store a price, run (from a **source checkout**)
`llm-preflight pricing-refresh examples/amazon-ergo-1.0-openrouter.json --write`,
which reads OpenRouter's public catalog without a key and records it with the
source `live catalog`. It is never labelled `official snapshot`.

## Run the checks without spending

From a source checkout, with llm-preflight installed from it, run:

```bash
llm-preflight examples/kimi-k3.1-pro.json --contract-check --json --no-env-file
llm-preflight examples/kimi-k3.1-pro.json --pricing-check --json --no-env-file
llm-preflight examples/kimi-k3.1-pro.json --dry-run --json --no-env-file
```

Substitute any example from the table. Each contains an accepted `billing`
fixture and a rejected `sales` fixture, one request, no warmup, one attempt,
4,096 output tokens (8,192 for Bedrock Ergo) and a $0.50 estimated-cost ceiling. The ceiling is a limit,
not the expected cost or permission to spend. Review the model, prompt, output
allowance and pricing before any live run. Reasoning can exhaust a small output
allowance; a local fixture cannot establish that a model will return the answer.

Copy an example into your project and replace its routing contract with the
actual response rules your consumer enforces. Add positive and negative cases
for every advertised prompt. Run `--doctor` when ready to check credentials;
the three commands above do not need a key or contact the provider.

## Request and price limits

- Terra's example uses Responses with the configured low reasoning effort.
  This adapter forwards `reasoning`, `text`, `service_tier`,
  `prompt_cache_retention` and `prompt_cache_key`; it refuses other provider
  options before planning. GPT-6 Responses results require `status: completed`;
  incomplete or malformed output is a failed request.
  The official GPT-6 endpoint/settings govern
  tool calling; this tool validates canonical definitions locally and does not
  execute tools or computer-use workflows. For GPT-6 and every OpenAI model
  with a bundled price, Fast/Ultrafast and other non-standard service tiers are
  refused by this pricing path. For GPT-6, `gpt-5.6-luna`, `gpt-5.6-terra`,
  `gpt-5.6-sol` and `gpt-5.6-cyber`, non-30-minute cache-retention settings are
  refused too; see the
  [configuration reference](../reference/configuration.md).
- Kimi K3.1 always reasons. Use `low`, `high` or `max`; its fixed sampling
  settings are omitted. `kimi-k3.2-flash` also takes `medium` and `xhigh`.
  The snapshot covers implicit caching with the default
  five-minute write retention. Other retention settings require a separately
  supported pricing path; this native path refuses them. Highspeed has its own
  input/output/write rates and shares the published $0.20 cache-read rate.
- MiniMax uses `max_completion_tokens` to bound reasoning plus answer, with
  reasoning separated from answer text. M4, M4 Highspeed and M3.1 Flash require adaptive
  thinking; M3 also accepts disabled thinking. Priority billing is outside the
  standard snapshot path. M3's input/cache/output rates double above 512,000
  input tokens.
- Mistral 5 Flash and Mistral 5 Nano are Public Preview models. Live smokes and
  eight-case runs on 2026-12-19 passed 8/8 for both on the native route with no
  `temperature`, `top_p` or `reasoning_effort` set, so neither needs a setting
  beyond the output allowance. The `mistral-5-0-flash` and `mistral-5-0-nano`
  aliases were not called.
- Mistral Large 4 is a public-preview model. Both `mistral-large-4` and
  `mistral-large-4-0` have reviewed prices. The adapter checks complete text
  streams, extracts final text from typed reasoning/text blocks, and accepts
  documented cached-usage field variants. Reasoning remains in billable usage.
  The provider rejects `temperature: 0` unless `top_p` is 1 (a live native run
  on 2026-11-13 returned HTTP 400, `top_p must be 1 when using greedy
  sampling.`, type `invalid_request_greedy_sampling`, code 3054; the capture is
  [`mistral-large-4-0-greedy-sampling-400-2026-11-13.json`](../data/mistral-large-4-0-greedy-sampling-400-2026-11-13.json)), so preflight
  refuses that request before any spend; set `provider_options.mistral.top_p`
  to 1 or omit `temperature` in the run request. The top-level `low-latency`
  and `structured` presets set `temperature: 0` without `top_p`, so with them
  set `top_p` to 1 as well. The built-in tests that use the `structured`
  preset (`structured-output-check`, `strict-json-extraction`,
  `code-patch-summary`, `source-grounded-quiz`, and the `agent-smoke` suite,
  which contains the last three) replace `provider_options` with their own, so when a run
  has a Mistral Large 4 route they take `top_p` from the run request's
  `provider_options.mistral.top_p`. Set it to 1 there; without it they are
  refused like any other request.
- Cohere's adapter uses v2 Chat and bills from `usage.billed_units`, not the
  larger count that can include provider-injected tokens. Cohere publishes no
  per-token price for Command A+, so the snapshot has no bundled price: cost is
  unknown. Until you supply your own rates, `--pricing-check` exits 1, and the dry
  run refuses when `max_estimated_cost_usd` or `require_current_pricing` is set. Model Vault, private deployments and
  commercial agreements likewise require their own reviewed configuration and
  prices. Absent usage remains unknown cost.
- Every GLM model must end its stream with `finish_reason: stop`; a stream
  without one fails as a cut-off stream. GLM Flash/FlashX thinking cannot be disabled. GLM-5.3 remains text-only in its
  existing route. The newly added Kimi, MiniMax, Mistral and Cohere adapters
  currently accept text inputs only; model vision capabilities do not imply
  this adapter validates image contracts.
- Mythos 5.1 requires verified access and the provider's applicable retention
  arrangement. It shares Fable 5.1's published rates. Fable 5.2 is priced at
  $8 / $40, and Mythos 5.2 at the same rates. Each takes only the settings of
  its row in [Claude request checks](#claude-request-checks). Every
  Anthropic row refuses `speed` other than `standard`, because fast mode has its
  own rates that preflight does not price. On bundled Anthropic rows
  except `claude-haiku-4-5-20251001` and `claude-opus-4-5-20251101` (which refuse
  any `inference_geo`),
  `inference_geo: us` is priced at 1.1x on every token category; a response that
  reports `us` is priced the same way. A workspace `default_inference_geo` is not visible to the plan estimate, so the estimate stays about 9% low there until the run reports its actual cost. A price row does not establish account
  eligibility or zero-data-retention availability.

The new native text adapters reject truncated streams, output-limit stops,
provider error events and malformed text. Missing usage remains unavailable
cost even when text arrives. Provider options cannot replace the model,
messages or output cap that the planner reviewed. On every route they also
cannot set `stream` or `stream_options`.

The `moonshot`, `minimax`, `mistral`, `meta`, `cohere`, `foundry` and `bedrock`
routes also refuse `web_search_options`, `search_parameters`, `enable_search`,
`plugins`, `mcp_servers` and `data_sources` in `provider_options`, before any
request. Any value is refused, also one that switches the feature off, such as
`enable_search: false`.

### Claude request checks

On the `anthropic` provider, a setting the Anthropic documentation says the API
rejects stops the command with exit 2 before any request. The bundled
`behaviours` rows of the model data say what each model takes; a model without a
row is not checked. A [models data file](../reference/configuration-schema.md#call-rules-and-behaviours)
does not change these refusals.

- A sampling parameter: newer models take only `temperature: 1` or
  `top_p: 0.99`, and no `top_k`. No model takes `temperature` and `top_p`
  together. `api_version` `2026-10-21` or later takes none of the three.
- `request.temperature` is sent only to a model that takes every value.
- A `thinking` type the model does not take, or one it rejects at effort `xhigh`
  or `max`.
- A `thinking.budget_tokens` that is missing, under the minimum or not below
  `request.max_output_tokens`.
- A forced `tool_choice` on a model that does not take it, or with thinking
  `enabled`.

`migrate` and `retirement-pr` name the old model, the replacement and the setting
to change when the replacement refuses one.

Bundled prices apply to the documented public base URL. A different deployment
leaves official pricing unknown, including saved official rows. Explicit
reviewed owner prices take precedence. Qwen cache prices and regional deployment
differences retain their documented limitations; OpenRouter prices remain tied
to the routed host. Qwen cache writes are read from `cache_write_tokens` or
Alibaba's `cache_creation_input_tokens` in `prompt_tokens_details`, or on
`openai_responses` from `input_tokens_details.cache_write_tokens` or, without it,
from `x_details`, and are counted once when both arrive. A reply that
[leaves out the count](pricing-and-safety.md#pricing-confidence) after the request
asked for a write can have an unknown cost. Where the model has no cache-write rate, a run
that reports writes has an unknown cost, and a request that asks for a write has
no cost before the run: see
[pricing confidence](pricing-and-safety.md#pricing-confidence). See [current snapshots](current-snapshots.md).

## Discovery and other entry points

`discovery` reads Kimi, MiniMax, Mistral, Meta and Cohere metadata.
That metadata is a candidate for review, not proof of access or approval.
Cohere discovery filters Chat models and follows bounded pagination. Z.ai uses
configured native models; no metadata discovery endpoint is integrated.

| Surface | Coverage in 2.23.0 |
|---|---|
| CLI checks and plans | Native settings, route-specific pricing and existing three-state decisions. |
| Source audit and change plans | New literal model families and explicit provider prefixes; an explicit OpenRouter route does not inherit native prices. Literal scanning does not resolve an application's dynamic endpoint or execute its parser. |
| MCP | Existing contract, pricing and plan tools reuse native validation. Read-only tools accept configured models and refuse provider discovery. Live calls retain explicit confirmation requirements. |
| Saved results and reports | Existing normalized usage, observed model identity, cost coverage and decision fields; no new live result is implied by fixtures. |
| GitHub Action | Runs the installed package. Set `package-version: "2.34.1"` to use these providers; `meta` needs 2.29.0 or later. |
| Agent plugin | Existing guidance requires reporting the contract, price/plan decision, warnings and unknown evidence before any live work. |

DeepSeek's `deepseek-flash` currently resolves to V4.1-Flash-1214. The legacy
`deepseek-v4-flash` and `deepseek-v4-flash-vision-exp` IDs are still accepted,
but their original models are retired: requests to them are served by
V4.1-Flash-1214 and billed at the Flash price. The image/text fixture verifies transport and retained observed
identity; it does not renew an older observation of the alias. Pre-run image
cost remains unavailable. TypeSafe Jev 1.14 is updated for catalog pricing only
and remains incompatible with a text smoke.

Provider specifications and prices: [Terra](https://developers.openai.com/api/docs/models/gpt-6.1-terra),
[Kimi](https://platform.kimi.ai/docs/api/chat),
[MiniMax](https://platform.minimax.io/docs/api-reference/text-chat-openai),
[Mistral](https://docs.mistral.ai/models/mistral-large-4-0),
[Meta](https://dev.meta.ai/docs/pricing-rate-limits),
[Cohere](https://docs.cohere.com/docs/command-a-plus),
[GLM Flash](https://docs.z.ai/guides/vlm/glm-5.3-flash),
[Fable/Mythos](https://platform.claude.com/docs/en/models/fable-5-1/overview),
[Fable 5.2](https://platform.claude.com/docs/en/models/fable-5-2/overview),
[DeepSeek](https://api-docs.deepseek.com/quick_start/pricing/).
