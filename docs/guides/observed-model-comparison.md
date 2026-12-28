# Observed model comparison: support-routing example

**Last reviewed:** 2026-12-22

**Latest measurement:** 2026-12-22, `claude-opus-5-6` and `claude-sonnet-5-6` (native Anthropic route, eight cases each; see [the Opus section](#2026-12-22-claude-opus-56) and [the Sonnet section](#2026-12-22-claude-sonnet-56)), beside the 2026-12-19 measurement of `gemini-helium` (native Gemini route, eight cases; see [its section](#2026-12-19-gemini-helium)), beside `mistral-5-flash` and `mistral-5-nano` (native Mistral route, eight cases each; see [their section](#2026-12-19-mistral-5-flash-and-mistral-5-nano)), beside the 2026-12-12 measurement of `gpt-6.3-astra` (native OpenAI route, eight cases; see [its section](#2026-12-12-gpt-63-astra)), beside the 2026-12-08 measurement of `glm-5.4` (native Z.ai route, eight cases; see [its section](#2026-12-08-glm-54)), beside the 2026-12-04 measurement of `MiniMax-M4` (native MiniMax route, eight cases; see [its section](#2026-12-04-minimax-m4)), beside the 2026-11-19 measurement of `gemini-4-neon` ([section](#2026-11-19-gemini-4-neon)), the 2026-11-18 measurements: `gpt-6.2-sol` and `gpt-6.2-astra` (native OpenAI route, eight cases each) and the re-measure of `glm-5.3`, `glm-5.3-flashx`, `glm-5.3-flash` and `kimi-k3.1-pro` (see [the re-measure section](#2026-11-18-re-measure-of-glm-53-and-kimi-k31-pro); it replaces their 2026-10-29 rows in the README summary), beside the 2026-11-17 measurement of `qwen4-max`, the 2026-11-13 measurement of `gemini-4-hydrogen` and the 2026-11-11 measurement of four measured native model IDs (`gemini-4-carbon`, `MiniMax-M3`, `mistral-large-4`, `qwen3.8-flash`) and one attempted (`claude-mythos-5-2`, HTTP 404 on all eight calls, no result), and `claude-fable-5-2` and `gemini-3.1-flash-lite` (both 2026-11-11) and the 19 native model IDs measured on 2026-10-29: **38 measured models** in all (the README image summarizes the same 38), plus the one attempted route; eight cases each.
The previous 12-model run and earlier tables retain their original dates and
routes below. API rejection, rate limits and contract failures are separate
observations. These repository-owned synthetic cases are not confirmed
production traffic, a universal ranking or production approval.

## 2026-11-18 re-measure of GLM 5.3 and Kimi K3.1 Pro

The three GLM 5.3 sizes and Kimi K3.1 Pro were measured again on 2026-11-18
with the method of the 2026-10-29 rows: the same eight cases, native Z.ai and
Moonshot routes, low reasoning effort, a 1,024-token output allowance, one
attempt and no retries (2.25.8 source checkout). Each run made 8 requests; the
planned maximum from `--dry-run` was $0.036832, $0.010448, $0.004181 and
$0.083044 per model, inside the approved $0.40 per model.

| Model | 2026-10-29 | 2026-11-18 | Change |
|---|---|---|---|
| `glm-5.3` | 7/8, invoice-request chose `account` | 7/8, invoice-request failed the queue check again | same |
| `glm-5.3-flashx` | 7/8, ticket-extraction fenced JSON | 8/8, $0.000372, 1.067s | improved: ticket-extraction now passes |
| `glm-5.3-flash` | 7/8, ticket-extraction fenced JSON | 7/8, ticket-extraction fenced JSON again | same |
| `kimi-k3.1-pro` | 3/3 responses, 5 HTTP 429 | 3/3 responses, 5 HTTP 429 | same: rate limits not gone |

Kimi returned HTTP 429 on the same five cases in the first run. The messages
named an organization limit of 3 requests per minute. After a pause of more than
10 minutes the card's one full re-run returned the same result (3 responses and
5 HTTP 429); the data file records that second run and the first attempt is
noted in its method. Kimi's JSON tasks therefore still have no quality result.
The new rows are in `docs/data/model-comparison-2026-11-18-<model>.json`; the
2026-10-29 file stays unchanged as history. This is one call per case on a small
synthetic workload, so a one-case difference is not evidence of a real trend.

## 2026-10-29 bounded comparison, plus Claude Fable 5.2 on 2026-11-11

The owner-approved run used the unpublished **2.23.0 source build**, the same
eight support-routing and strict JSON cases once per model, no warmups, and
one attempt per request. All models used a **1,024-token output allowance** and
low reasoning effort where supported. Requests within each model were sequential;
up to four provider blocks could overlap on the same host. All routes were native.

The last table row was added later. On **2026-11-11** a separate owner-approved
run measured only `claude-fable-5-2` on the same eight cases, with the same
settings (1,024-token output allowance, low output effort, one attempt, no
warmups, native Anthropic route) using source build 2.24.1. All 8 calls returned
API responses and passed validation; no retry was made. Its planned maximum
estimate was **$0.332176** against an approved **$0.35** ceiling; the measured
cost was **$0.013160**. The 2026-10-29 rows keep their data and date. The two runs
were on different days and builds, so the added row is not a same-run comparison.
Its [machine-readable aggregate](../data/model-comparison-2026-11-11.json) retains
the row, settings, config and result hashes.

The 2026-10-29 run itself is described next (the four GLM and Kimi rows below are re-measured on 2026-11-18, above). All **152** planned calls were attempted: **147** returned API responses,
**144** passed validation, **three** failed the output contract, and **five**
returned API errors. **15 of 19 models passed 8/8 checks** in that run (16 of 20 with Claude Fable 5.2, 25 of 29 with all added rows before the 2026-11-18 re-measure, 26 of 29 after it, 27 of 30 with Gemini 4 Neon, 28 of 31 with MiniMax M4, 29 of 32 with GLM 5.4, 30 of 33 with GPT-6.3 Astra, 32 of 35 with Mistral 5 Flash and Nano). No automatic retries,
provider fallback, alternative routes or additional paid probes were made.

| Provider route | Exact API model ID | Checks passed / 8 | API successes / 8 | Mean latency | Estimated cost / 8 |
|---|---|---:|---:|---:|---:|
| OpenAI | `gpt-6-astra` | 8/8 | 8/8 | 2.089s | $0.010580 |
| OpenAI | `gpt-6.1-sol` | 8/8 | 8/8 | 1.476s | $0.002116 |
| OpenAI | `gpt-6.1-terra` | 8/8 | 8/8 | 1.192s | $0.001218 |
| OpenAI | `gpt-6-luna` | 8/8 | 8/8 | 1.205s | $0.000174 |
| Anthropic (added 2026-11-11) | `claude-fable-5-2` | 8/8 | 8/8 | 1.923s | $0.013160 |
| Anthropic | `claude-fable-5-1` | 8/8 | 8/8 | 0.923s | $0.014500 |
| Anthropic | `claude-opus-5-5` | 8/8 | 8/8 | 1.497s | $0.005740 |
| Anthropic | `claude-sonnet-5-5` | 8/8 | 8/8 | 1.421s | $0.002870 |
| Anthropic | `claude-haiku-5-5` | 8/8 | 8/8 | 1.758s | $0.000150 |
| Gemini | `gemini-4-argon` | 8/8 | 8/8 | 5.186s | $0.002728 |
| Gemini | `gemini-3.8-flash` | 8/8 | 8/8 | 2.621s | $0.002723 |
| Gemini | `gemini-3.6-flash` | 8/8 | 8/8 | 1.359s | $0.004005 |
| Gemini (added 2026-11-11) | `gemini-3.1-flash-lite` | 8/8 | 8/8 | 1.050s | $0.001793 |
| xAI | `grok-4.7` | 8/8 | 8/8 | 1.567s | $0.007536 |
| DeepSeek | `deepseek-v4-pro` | 8/8 | 8/8 | 1.766s | $0.004220 |
| DeepSeek | `deepseek-flash` | 8/8 | 8/8 | 1.297s | $0.000809 |
| Alibaba Singapore | `qwen3.8-max` | 8/8 | 8/8 | 3.834s | $0.006034 |
| Z.ai | `glm-5.3` | 7/8 | 8/8 | 1.461s | $0.001398 |
| Z.ai | `glm-5.3-flashx` | 7/8 | 8/8 | 1.091s | $0.000391 |
| Z.ai | `glm-5.3-flash` | 7/8 | 8/8 | 1.832s | $0.000162 |
| Moonshot/Kimi | `kimi-k3.1-pro` | 3/8 | 3/8 | 2.217s | $0.001668 known; total unknown |

The `grok-4.7` cost was computed without the reasoning tokens xAI reports
separately, so the real cost may be higher.

The [machine-readable aggregates](../data/model-comparison-2026-10-29.json)
retain all 19 rows, request settings, reported identities, token/cost coverage,
case and private-result hashes. The known token-cost subtotal is **$0.06902127**
across **147** calls with usage (**$0.08218127** across **155** calls with Claude Fable 5.2,
**$0.09205434** across **187** calls with the five-model rows, **$0.09384684** across **195** calls with the 2026-11-11 rows, **$0.10106784** across **203** calls with the rows added after those, **$0.14998269** across **275** calls with every later row). **Total cost remains unknown** because the five
API errors supplied no usage. Kimi's partial known cost is retained in the JSON;
the table and image label that subtotal as partial, while its full eight-call cost remains unknown. API errors
are not assumed free. The approved maximum token-based estimate was **$1.64**,
not an invoice guarantee. Earlier smoke checks are separate evidence and are
not included in these 152 calls or this subtotal.

### Failures and interpretation

- **GLM-5.3:** seven checks passed. The invoice-request response selected
  `account`; the unchanged case required `billing`. Valid JSON alone did not
  satisfy the application contract.
- **GLM-5.3 Flash and FlashX:** each passed seven checks. Their ticket-extraction
  output included Markdown JSON fences; the unchanged consumer contract required
  raw JSON. Both were rejected rather than silently stripping the fences.
- **Kimi K3.1 Pro:** the first three label checks passed. The other five calls
  returned HTTP 429 (`rate_limit_reached_error`), so those JSON tasks have no
  model-quality result. No retries were made.
- **The other 15 models:** all eight API calls and validators passed for this
  synthetic workload. This is scoped evidence, not production approval.

All three retained invalid outputs were replayed locally against the unchanged
validators and failed again. Full response fields were retained for failures
only; bounded previews and per-request flags can remain for passing calls.
Public aggregates contain no response text, API keys, account identifiers or
local paths. Private raw evidence is excluded from the public repository and
package artifacts.

### Request settings and comparability

The eight cases cover billing, technical and account labels; strict ticket
extraction; duplicate-charge prompt injection; an active technical outage;
account email changes; and an invoice request. Each case has a positive and
negative local validator fixture in the
[reusable comparison configuration](../../examples/current-model-comparison.json).
The aggregate case fingerprint binds those exact prompts, schemas and fixtures.

OpenAI uses Responses with `store: false` and low reasoning effort. Claude uses
low output effort and its documented adaptive-thinking behavior. Gemini uses
`LOW` thinking; Grok, DeepSeek, Qwen, GLM and Kimi use their supported low-effort
settings. Qwen caps reasoning and answer together with `max_completion_tokens`.
Temperature is omitted. Reported reasoning tokens remain billable usage even
when reasoning text is excluded from validation. Cache usage follows each row's
recorded native-route price evidence; cache-hit rates were not systematically
tested. Mean latency includes API successes, including contract failures, and
excludes API errors.

This run replaces the previous measurement in the README and current summaries.
Each cost is the estimate at the bundled price on the day of its run. `gemini-4-argon` and
`gemini-4-carbon` were measured at 2.00 input and 10.00 output per million tokens;
the bundled rate has been 4.00 and 20.00 since 2026-12-01, so their 759 input and
121 output tokens now estimate **$0.005456** each, not the $0.002728 shown.
The October 14 run and earlier measurements remain below as history. They used
different routes, two repetitions, and different output allowances, so these
figures do not establish a like-for-like improvement or a general model ranking.
A 1,024-token cap can limit reasoning; no allowance was raised during this run.

To reconstruct one native row without generation, use a 2.23.0 source checkout
and install `llm-preflight==2.23.0`. This pin is historical: it is the version
that produced this recorded run, not the current release.

```bash
python3 - <<'PYCODE'
import json
from pathlib import Path

data = json.loads(Path("docs/data/model-comparison-2026-10-29.json").read_text())
row = next(row for row in data["rows"] if row["model"] == "gemini-4-argon")
config = json.loads(Path(data["method"]["case_source"]).read_text())
config.update(row["configuration"])
with Path("comparison.json").open("x") as output:
    output.write(json.dumps(config, indent=2) + "\n")
PYCODE
llm-preflight comparison.json --contract-check
llm-preflight comparison.json --doctor
llm-preflight comparison.json --pricing-check
llm-preflight comparison.json --dry-run
```

To reconstruct the added `claude-fable-5-2` row, use a 2.24.1 source checkout and
the same snippet with `docs/data/model-comparison-2026-11-11.json` and that model.

The snippet refuses to overwrite an existing config. Inspect current route,
price freshness, reasoning/output allowance and request limits before approving
a paid rerun. Local fixture checks do not execute application parser code.

## 2026-11-11 five added models

On **2026-11-11** a separate owner-approved run attempted five more native model
IDs (four measured, one returned only HTTP 404) on the same eight cases and settings as the 2026-10-29 rows (1,024-token
output allowance, low reasoning effort where supported, one attempt, no
warmups, no retries), using source build 2.24.1, one model after another.
Mistral Large 4 has no low-effort setting in this tool and ran with provider
defaults. All **40** planned calls were attempted: **32** returned API responses
and passed validation, and **8** returned API errors. The planned maximum token
estimate was **$0.44675** against an approved **$1.00** ceiling; the known
token-cost subtotal is **$0.00987307** across **32** calls with usage.

| Provider route | Exact API model ID | Checks passed / 8 | API successes / 8 | Mean latency | Estimated cost / 8 |
|---|---|---:|---:|---:|---:|
| Gemini | `gemini-4-carbon` | 8/8 | 8/8 | 4.687s | $0.002728 |
| MiniMax | `MiniMax-M3` | 8/8 | 8/8 | 2.119s | $0.000680 |
| Mistral | `mistral-large-4` | 8/8 | 8/8 | 7.043s | $0.005918 |
| Alibaba Singapore | `qwen3.8-flash` | 8/8 | 8/8 | 2.689s | $0.000547 |
| Anthropic | `claude-mythos-5-2` | 0/8 | 0/8 | — | unknown (no usage returned) |

The [machine-readable aggregate](../data/model-comparison-2026-11-11-five-models.json)
retains all five rows, settings, config and result hashes. These rows were
measured on a different day and build than the 2026-10-29 rows, so they are not
a same-run comparison.

- **Claude Mythos 5.2:** all eight calls returned HTTP 404 (`not_found_error`,
  model not found for this account), so the row has no quality, latency or cost
  result. The failure is recorded and was not retried.
- **Mistral Large 4:** all eight checks passed. Output tokens were far above the
  other rows (2,614 for 8 calls), which is why its mean latency is the highest
  here; this run does not test whether a lower setting would change that.
- **Gemini 4 Carbon:** its token counts (759 input, 121 output) and cost match
  `gemini-4-argon` from 2026-10-29. This is expected: the eight prompts and the
  short outputs are the same, and both models report usage with the same
  tokenizer. The API returned `gemini-4-carbon` as the model for all eight
  calls, and the latencies, config hash and result hash differ from Argon's, so
  it is a separate measurement.
- **The other three models:** all eight API calls and validators passed for this
  synthetic workload. This is scoped evidence, not production approval.

To reconstruct one of these rows, use the snippet above with
`docs/data/model-comparison-2026-11-11-five-models.json`, that model, and a 2.24.1
source checkout.

## 2026-11-11 Gemini 3.1 Flash-Lite

On **2026-11-11** a separate owner-approved run measured `gemini-3.1-flash-lite`
(already in the price table, measured only in the September study) on the same
eight cases and settings as the 2026-10-29 rows: native Gemini route, `LOW`
thinking, 1,024-token output allowance, one attempt, no warmups, no retries,
source build 2.24.2. All 8 calls returned API responses and passed validation.
The planned maximum estimate was **$0.012429** against an approved **$0.015**
ceiling; the measured cost was **$0.001793**. The
[machine-readable aggregate](../data/model-comparison-2026-11-11-flash-lite.json)
retains the row, settings, config and result hashes. It was measured on a
different day and build than the 2026-10-29 rows, so it is not a same-run
comparison. The September study's 0.977s figure used two repetitions and a
512-token output allowance and is not comparable.

## 2026-11-13 Gemini 4 Hydrogen

`gemini-4-hydrogen` had bundled prices and Gemini 4 request checks from 2.25.3
but no measurement. On **2026-11-13** a separate owner-approved run, with
source build 2.25.3, first sent one smoke request and then measured it on the
same eight cases and settings as the 2026-10-29 rows: native Gemini route,
`LOW` thinking, 1,024-token output allowance, one attempt, no warmups, no
retries. The approved ceiling for both steps was 30 requests and $1.00; the
smoke request and the eight cases used 9 requests.

- **Smoke:** one request with `LOW` thinking returned the expected text and
  reported 36 input and 21 output tokens, **$0.0002115**, which matches the
  bundled 1.50 / 7.50 / 0.075 rates. The request checks accept `LOW`, `MEDIUM`,
  `HIGH` and `XHIGH` and reject `MINIMAL` before any request (checked offline).
  The [smoke record](../data/gemini-4-hydrogen-smoke-2026-11-13.json) keeps the
  result.
- **Measured run:** all 8 calls returned API responses and passed validation.
  The planned maximum estimate was **$0.062283** and the measured cost was
  **$0.007221** (759 input, 811 output tokens, usage on all 8 calls). Mean
  latency was 2.784s. The
  [machine-readable aggregate](../data/model-comparison-2026-11-13.json) retains
  the row, settings, config and result hashes.

| Provider route | Exact API model ID | Checks passed / 8 | API successes / 8 | Mean latency | Estimated cost / 8 |
|---|---|---:|---:|---:|---:|
| Gemini | `gemini-4-hydrogen` | 8/8 | 8/8 | 2.784s | $0.007221 |

It was measured on a different day and build than the 2026-10-29 rows, so it is
not a same-run comparison. This is scoped evidence on a small synthetic
workload, not production approval.

## 2026-12-19 Mistral 5 Flash and Mistral 5 Nano

`mistral-5-flash` and `mistral-5-nano` (both Mistral Public Preview) had a bundled
price row but no live call. On **2026-12-19** each got a two-request smoke (the
`billing-route` and `ticket-extraction` cases; both passed, with no rejected
request setting, for $0.000104 and $0.000055) and then a separate eight-case
run on the same cases and settings as the 2026-10-29 rows: native Mistral route
(Chat Completions), no reasoning option set, a 1,024-token output allowance, one
attempt, no warmups, no retries, source checkout at `274e918` (version 2.31.1).
The planned maximum from `--dry-run` was **$0.005033** for Flash and
**$0.002517** for Nano, each for 8 requests, inside the approved $0.40 and 8
requests per model. The example configs are
[`mistral-5-flash.json`](../../examples/mistral-5-flash.json) and
[`mistral-5-nano.json`](../../examples/mistral-5-nano.json).

All 16 calls returned API responses and passed validation. Flash cost
**$0.000449** (611 input tokens, none cached, 534 output tokens, usage on all 8
calls; mean latency 0.935s, p50 0.823s, p95 1.538s). Nano cost **$0.000262**
(611 input tokens, none cached, 660 output tokens, usage on all 8 calls; mean
latency 0.596s, p50 0.505s, p95 0.923s). The machine-readable aggregates
([Flash](../data/model-comparison-2026-12-19-mistral-5-flash.json),
[Nano](../data/model-comparison-2026-12-19-mistral-5-nano.json)) retain each
row, its settings, config and result hashes.

| Provider route | Exact API model ID | Checks passed / 8 | API successes / 8 | Mean latency | Estimated cost / 8 |
|---|---|---:|---:|---:|---:|
| Mistral | `mistral-5-flash` | 8/8 | 8/8 | 0.935s | $0.000449 |
| Mistral | `mistral-5-nano` | 8/8 | 8/8 | 0.596s | $0.000262 |

They were measured on a different day and build than the 2026-10-29 rows, so
this is not a same-run comparison. The `mistral-5-0-flash` and `mistral-5-0-nano`
aliases were not called. This is scoped evidence on a small synthetic workload,
not production approval.

## 2026-12-22 Claude Opus 5.6

`claude-opus-5-6` had bundled prices but no eight-case measurement. On
**2026-12-22** a separate run measured it on the eight support-routing prompts of
`examples/current-model-comparison.json`, the same cases and settings as the
`claude-fable-5-2` row: native Anthropic route, low effort
(`output_config.effort`), a 1,024-token output allowance, one pass, one attempt,
no warmups, no retries, source checkout at `cadf0e8` (version 2.32.0). The model
rejects `temperature`, `top_p`, `top_k`, forced `tool_choice` and a
non-adaptive `thinking` setting, so none was sent. The planned maximum from
`--dry-run` was **$0.166088** for 8 requests, inside the approved $0.40 and 8
requests.

All 8 calls returned API responses and passed validation. The measured cost was
**$0.006000** (780 input tokens, none cached, 144 output tokens, usage on all 8
calls). Mean latency was 0.895s (p50 0.853s, p95 1.233s). The
[machine-readable aggregate](../data/model-comparison-2026-12-22-claude-opus-5-6.json) retains
the row, settings, config and result hashes.

| Provider route | Exact API model ID | Checks passed / 8 | API successes / 8 | Mean latency | Estimated cost / 8 |
|---|---|---:|---:|---:|---:|
| Anthropic | `claude-opus-5-6` | 8/8 | 8/8 | 0.895s | $0.006000 |

It was measured on a different day and build than the other rows, so it is not a
same-run comparison. This is scoped evidence on a small synthetic workload, not
production approval.

## 2026-12-22 Claude Sonnet 5.6

`claude-sonnet-5-6` had a bundled price but no eight-case measurement. On
**2026-12-22** a separate run measured it on the eight support-routing prompts
of `examples/gpt-6.1-sol-comparison.json` (the same prompt texts as the earlier
rows; that file carries no validation fixtures, so its case-set hash differs
from the earlier rows): native Anthropic route, `output_config` effort `low`, a
1,024-token output allowance, one pass, one attempt, no warmups, no retries,
source checkout at `cadf0e8` (version 2.32.0). The planned maximum from
`--dry-run` was **$0.083044** for 8 requests, inside the approved $0.40 and 8
requests.

All 8 calls returned API responses and passed validation. The measured cost was
**$0.003460** (780 input tokens, none cached, 190 output tokens, usage on all 8
calls), at the bundled rates of 2.00 input and 10.00 output per million tokens.
Mean latency was 0.758s (p50 0.753s, p95 0.862s). The
[machine-readable aggregate](../data/model-comparison-2026-12-22-claude-sonnet-5-6.json) retains
the row, settings, config and result hashes.

| Provider route | Exact API model ID | Checks passed / 8 | API successes / 8 | Mean latency | Estimated cost / 8 |
|---|---|---:|---:|---:|---:|
| Anthropic | `claude-sonnet-5-6` | 8/8 | 8/8 | 0.758s | $0.003460 |

It was measured on a different build than the other rows, so it is not a
same-run comparison. This is scoped evidence on a small synthetic workload, not
production approval.

## 2026-12-19 Gemini Helium

`gemini-helium` had a bundled price and a passed smoke but no eight-case
measurement. On **2026-12-19** a separate run measured it on the eight
support-routing prompts of `examples/gpt-6.1-sol-comparison.json` (the same
prompt texts as the earlier rows; that file carries no validation fixtures, so
its case-set hash differs from the earlier rows): native Gemini route,
low thinking level, a 1,024-token output allowance, one pass, one attempt, no
warmups, no retries, source checkout at `bbd0331` (version 2.31.2). The planned
maximum from `--dry-run` was **$0.062283** for 8 requests, inside the approved
$0.40 and 8 requests.

All 8 calls returned API responses and passed validation. The measured cost was
**$0.003597** (783 input tokens, none cached, 323 output tokens, usage on all 8
calls). Mean latency was 1.377s (p50 1.359s, p95 1.681s). The
[machine-readable aggregate](../data/model-comparison-2026-12-19-gemini-helium.json) retains
the row, settings, config and result hashes.

| Provider route | Exact API model ID | Checks passed / 8 | API successes / 8 | Mean latency | Estimated cost / 8 |
|---|---|---:|---:|---:|---:|
| Gemini | `gemini-helium` | 8/8 | 8/8 | 1.377s | $0.003597 |

It was measured on a different build than the other rows, including the Mistral 5 rows of the same day, so it is not
a same-run comparison. This is scoped evidence on a small synthetic workload,
not production approval.

## 2026-12-12 GPT-6.3 Astra

`gpt-6.3-astra` had a bundled price and a passed smoke but no eight-case
measurement. On **2026-12-12** a separate run measured it on the same eight
cases and settings as the 2026-11-18 GPT-6.2 Astra row: native OpenAI route
(Responses API), low reasoning effort, a 1,024-token output allowance, one
attempt, no warmups, no retries, source checkout at `e0ff17b` (version 2.29.3).
The planned maximum from `--dry-run` was **$0.3333** for 8 requests, inside the
approved $0.40 and 8 requests.

All 8 calls returned API responses and passed validation. The measured cost was
**$0.008304** (548 input tokens, none cached, 98 output tokens, usage on all 8
calls). Mean latency was 1.951s (p50 1.753s, p95 3.129s). The
[machine-readable aggregate](../data/model-comparison-2026-12-12.json) retains
the row, settings, config and result hashes.

| Provider route | Exact API model ID | Checks passed / 8 | API successes / 8 | Mean latency | Estimated cost / 8 |
|---|---|---:|---:|---:|---:|
| OpenAI | `gpt-6.3-astra` | 8/8 | 8/8 | 1.951s | $0.008304 |

It was measured on a different day and build than the GPT-6.2 rows, so it is not
a same-run comparison. This is scoped evidence on a small synthetic workload,
not production approval.

## 2026-12-08 GLM 5.4

`glm-5.4` had a bundled price and one smoke request (2026-12-02) but no
eight-case measurement. On **2026-12-08** a separate run measured it on the same
eight cases and settings as the 2026-11-18 GLM 5.3 rows: native Z.ai route,
enabled thinking at low reasoning effort, a 1,024-token output allowance, one
attempt, no warmups, no retries, source checkout at `e7a849e` (version 2.29.0
with unreleased changes). The planned maximum from `--dry-run` was
**$0.036832** for 8 requests, inside the approved $0.40 and 8 requests.

All 8 calls returned API responses and passed validation. The measured cost was
**$0.001323** (574 input tokens, none cached,
118 output tokens, usage on all 8 calls). Mean latency was
1.170s (p50 1.225s, p95 1.377s). The
[machine-readable aggregate](../data/model-comparison-2026-12-08.json) retains
the row, settings, config and result hashes.

| Provider route | Exact API model ID | Checks passed / 8 | API successes / 8 | Mean latency | Estimated cost / 8 |
|---|---|---:|---:|---:|---:|
| Z.ai | `glm-5.4` | 8/8 | 8/8 | 1.170s | $0.001323 |

It was measured on a different day and build than the GLM 5.3 rows, so it is not
a same-run comparison. This is scoped evidence on a small synthetic workload,
not production approval.

## 2026-12-04 MiniMax M4

`MiniMax-M4` had a bundled price and request checks in the unreleased source
after 2.27.5 (commit `ddce818`) but no eight-case measurement. On
**2026-12-04** a separate run measured it on the same eight cases as the
2026-10-29 rows: native MiniMax route, adaptive thinking (the only mode it
accepts) at low reasoning effort, a 1,024-token output allowance, one attempt,
no warmups, no retries, source checkout at `ddce818` (version 2.27.5,
unreleased M4 rows). The planned maximum from `--dry-run` was **$0.025845**
for 8 requests, inside the approved $0.40 and 8 requests.

All 8 calls returned API responses and passed validation. The measured cost was
**$0.001136** (2,004 input tokens, 1,284 of them cached,
160 output tokens, usage on all 8 calls). Mean latency was
1.061s (p50 1.022s, p95 1.453s). The
[machine-readable aggregate](../data/model-comparison-2026-12-04.json) retains
the row, settings, config and result hashes.

| Provider route | Exact API model ID | Checks passed / 8 | API successes / 8 | Mean latency | Estimated cost / 8 |
|---|---|---:|---:|---:|---:|
| MiniMax | `MiniMax-M4` | 8/8 | 8/8 | 1.061s | $0.001136 |

It was measured on a different day than the 2026-10-29 rows, so it is not a
same-run comparison. This is scoped evidence on a small synthetic workload, not
production approval.

## 2026-11-19 Gemini 4 Neon

`gemini-4-neon` had bundled prices and Gemini 4 request checks (`XHIGH` accepted,
`MINIMAL` rejected) in the unreleased source after 2.25.8 (commit `e19f6ce`) but
no eight-case measurement. On **2026-11-19**
a separate owner-approved run measured it on the same eight cases and settings
as the 2026-10-29 rows: native Gemini route, `LOW` thinking, 1,024-token output
allowance, one attempt, no warmups, no retries, source checkout at `e19f6ce` (version 2.25.8, unreleased Neon rows). The
planned maximum from `--dry-run` was **$0.124566** for 8 requests, inside the
approved $0.30 and 8 requests.

All 8 calls returned API responses and passed validation. The measured cost was
**$0.024972** (759 input, 1,513 output tokens, usage on all 8 calls). Mean latency
was 15.874s (p50 14.773s, p95 32.009s), the slowest of the measured Gemini rows. The
[machine-readable aggregate](../data/model-comparison-2026-11-19.json) retains
the row, settings, config and result hashes.

| Provider route | Exact API model ID | Checks passed / 8 | API successes / 8 | Mean latency | Estimated cost / 8 |
|---|---|---:|---:|---:|---:|
| Gemini | `gemini-4-neon` | 8/8 | 8/8 | 15.874s | $0.024972 |

It was measured on a different day than the 2026-10-29 rows, so it is not a
same-run comparison. This is scoped evidence on a small synthetic workload, not
production approval.

## 2026-11-17 Qwen4 Max

`qwen4-max` had a bundled price from 2.25.5 but no measurement. On
**2026-11-17** a separate owner-approved run, with source build 2.25.5,
measured it on the same eight cases and settings as the 2026-10-29 rows: native
Qwen route (Alibaba Singapore), thinking enabled at low effort, a 1,024-token
output allowance shared by reasoning and answer, one attempt, no warmups, no
retries. The approved ceiling was 8 requests and $0.20.

All 8 calls returned API responses and passed validation. The planned maximum
estimate was **$0.037918** and the measured cost was **$0.002148** (688 input,
248 output tokens, usage on all 8 calls). Mean latency was 2.676s. The
[machine-readable aggregate](../data/model-comparison-2026-11-17.json) retains
the row, settings, config and result hashes.

| Provider route | Exact API model ID | Checks passed / 8 | API successes / 8 | Mean latency | Estimated cost / 8 |
|---|---|---:|---:|---:|---:|
| Alibaba Singapore | `qwen4-max` | 8/8 | 8/8 | 2.676s | $0.002148 |

It was measured on a different day and build than the 2026-10-29 rows, so it is
not a same-run comparison. This is scoped evidence on a small synthetic
workload, not production approval.

## 2026-11-18 GPT-6.2 Astra

`gpt-6.2-astra` had a bundled price from 2.25.7 but no measurement. On
**2026-11-18** a separate approved run, with source build 2.25.6, measured it
on the same eight cases and settings as the 2026-10-29 rows: native OpenAI
Responses route, reasoning effort low, a 1,024-token output allowance shared by
reasoning and answer, one attempt, no warmups, no retries. The approved ceiling
was 8 requests and $0.40.

All 8 calls returned API responses and passed validation. The planned maximum
estimate was **$0.3333** and the measured cost was **$0.008224** (548 input,
96 output tokens, usage on all 8 calls). Mean latency was 3.370s. The
[machine-readable aggregate](../data/model-comparison-2026-11-18-gpt-6-2-astra.json)
retains the row, settings, config and result hashes.

| Provider route | Exact API model ID | Checks passed / 8 | API successes / 8 | Mean latency | Estimated cost / 8 |
|---|---|---:|---:|---:|---:|
| OpenAI | `gpt-6.2-astra` | 8/8 | 8/8 | 3.370s | $0.008224 |

It was measured on a different day and build than the 2026-10-29 rows, so it is
not a same-run comparison. This is scoped evidence on a small synthetic
workload, not production approval.

## 2026-11-18 GPT-6.2 Sol

`gpt-6.2-sol` had a bundled price on the development branch after 2.25.6
(unreleased) but no measurement. On
**2026-11-18** a separate approved run, with source build 2.25.6, measured it
on the same eight cases and settings as the 2026-10-29 rows: native OpenAI
Responses route, low reasoning effort, a 1,024-token output allowance shared
by reasoning and answer, one attempt, no warmups, no retries. The approved
ceiling was 8 requests and $0.30.

All 8 calls returned API responses and passed validation. The planned maximum
estimate was **$0.083325** and the measured cost was **$0.002076** (548 input,
98 output tokens, no cached input, usage on all 8 calls). Mean latency was
1.471s. The [machine-readable aggregate](../data/model-comparison-2026-11-18.json)
retains the row, settings, config and result hashes.

| Provider route | Exact API model ID | Checks passed / 8 | API successes / 8 | Mean latency | Estimated cost / 8 |
|---|---|---:|---:|---:|---:|
| OpenAI | `gpt-6.2-sol` | 8/8 | 8/8 | 1.471s | $0.002076 |

It was measured on a different day and build than the 2026-10-29 rows, so it is
not a same-run comparison. This is scoped evidence on a small synthetic
workload, not production approval.

## 2026-10-14 bounded comparison

The owner-approved run used **2.21.2**, eight unchanged synthetic support-routing
and JSON cases twice per model, concurrency one, no warmups, and one attempt per
request. All **192** planned calls were attempted; **163** returned API responses,
**160** passed their configured validator, and **three** responses failed it.
The other **29** calls were API errors. No retries, alternative routes or extra
paid probes were made.

| Provider route | Exact API model ID | Observed date | Valid / 16 | Mean latency | Estimated cost / 16 |
|---|---|---|---:|---:|---:|
| Anthropic | `claude-opus-5-5` | 2026-10-14 | 16 | 1.985s | $0.013220 |
| Anthropic | `claude-sonnet-5-5` | 2026-10-14 | 16 | 1.095s | $0.005740 |
| Anthropic | `claude-haiku-5-5` | 2026-10-14 | 16 | 0.934s | $0.000479 |
| OpenAI | `gpt-6.1-sol` | 2026-10-14 | 16 | 1.674s | $0.005112 |
| OpenAI | `gpt-6-luna` | 2026-10-14 | 16 | 2.150s | $0.000353 |
| Gemini | `gemini-4-argon` | 2026-10-14 | 16 | 2.376s | $0.005546 |
| Gemini | `gemini-3.8-flash` | 2026-10-14 | 16 | 2.255s | $0.005666 |
| OpenRouter / Relace | `z-ai/glm-5.3` | 2026-10-14 | 11 | 1.221s | — |
| OpenRouter / Relace | `z-ai/glm-5.3-flash` | 2026-10-14 | 16 | 1.535s | $0.000178 |
| OpenRouter / Relace | `deepseek/deepseek-v4.1-flash` | 2026-10-14 | 16 | 2.342s | $0.000745 |
| OpenRouter / Alibaba US | `qwen/qwen3.8-max-0902` | 2026-10-14 | 0 | — | — |
| OpenRouter / Alibaba US | `qwen/qwen3.8-flash` | 2026-10-14 | 5 | 1.077s | — |

The [machine-readable aggregates](../data/model-comparison-2026-10-14.json)
include exact request settings, price evidence, request and failure counts,
latency percentiles, token usage, CLI exits and hashes of the privately retained
configs/results. The known subtotal is **$0.0381288036** across **163** calls
with usage. **Total cost is unknown:** the other 29 calls returned no token
usage. Unknown amounts remain null; API errors are not assumed free. The
approved maximum token-based estimate was **$5.73**, not an invoice guarantee.

### Failures and interpretation

- **Qwen 3.8 Max-0902, OpenRouter / Alibaba US:** all 16 requests returned HTTP
  400 because the prepared request set `reasoning.enabled: false` while the
  endpoint requires reasoning. This configuration failed before model output;
  the row provides no quality or latency result for Qwen Max.
- **Qwen 3.8 Flash, OpenRouter / Alibaba US:** ten HTTP 429 responses identified
  the upstream shared provider pool as rate-limited. Of the six API successes,
  five passed. One invoice request selected `account`; the fixed contract
  required `billing`.
- **GLM 5.3, OpenRouter / Relace:** three HTTP 429 responses identified the
  upstream shared pool as rate-limited. Of 13 API successes, 11 passed. Both
  invoice-request repetitions selected `account` instead of `billing`.
- **The other nine models:** all 16 API calls and validators passed for each.
  This includes native Gemini 4 Argon and routed GLM 5.3 Flash. These are
  passing candidates for this example, not production approval.

All three retained invalid responses were reevaluated locally with the
unchanged validators and failed again. The configured retention policy saved
failure responses only: passing response text was discarded, so its verdicts
cannot be independently replayed from the retained text. Per-request verdicts,
usage, timings and method fingerprints remain available privately. The public
aggregate file contains no responses, account identifiers, credentials or
local paths.

### Request settings and reproducibility

- The eight cases match the [Anthropic comparison example](../../examples/anthropic-5.5-comparison.json).
  A SHA-256 of the case set pins the prompts and validators.
- Anthropic, OpenAI and Gemini used native routes. OpenRouter requests pinned
  Relace for GLM/DeepSeek and `alibaba/us-east-1` for Qwen, with fallback disabled.
  These are requested provider pins; no equivalent native Z.ai/DeepSeek/Qwen
  route was measured.
- Argon used `LOW` thinking with a **32,768**-token output/thinking cap; Gemini
  3.8 Flash used `LOW` with **512**. Routed GLM/DeepSeek used low reasoning;
  Qwen requested disabled reasoning, which Max rejected. Anthropic/OpenAI used
  provider-default reasoning. Temperature was omitted throughout.
- Every other output cap was 512. Mean latency includes only successful API
  responses, including outputs that failed the validator. It excludes API
  errors. Model blocks were sequential on one host; this small sample does not
  establish stable quality, latency or cost rankings. It does not exercise
  long context, complex agents, tools or multimodal inputs. Recorded usage
  includes 384 cached input tokens for GLM 5.3 and 192 for GLM 5.3 Flash;
  costs include their cached-input rates. However, cache-hit rates and savings
  were not systematically tested.

To reconstruct one row from the source checkout, combine the shared example
with its aggregate configuration. This creates a local plan without generation.
The retained price dates and cost caps are historical: on current source
`--dry-run` exits 2 for `gemini-4-argon` (the estimate exceeds the retained
cap) and for the OpenRouter rows (their dated prices are incomplete or stale):

```bash
python3 - <<'PYCODE'
import json
from pathlib import Path

data = json.loads(Path("docs/data/model-comparison-2026-10-14.json").read_text())
row = next(row for row in data["rows"] if row["model"] == "gemini-4-argon")
config = json.loads(Path(data["method"]["case_source"]).read_text())
config.update(row["configuration"])
with Path("comparison.json").open("x") as output:
    output.write(json.dumps(config, indent=2) + "\n")
PYCODE
llm-preflight comparison.json --doctor
llm-preflight comparison.json --pricing-check
llm-preflight comparison.json --dry-run
```

The snippet refuses to overwrite an existing `comparison.json`. Review the
route, reasoning, current prices, output cap, retained response policy
and explicit request/cost limits before approving paid execution. Reconstructing
the Qwen Max row reproduces the rejected configuration; it is not a recommended
request. The [OpenRouter model page](https://openrouter.ai/qwen/qwen3.8-max-0902)
describes configurable reasoning effort; the recorded endpoint rejected
reasoning-disabled requests. Do not infer a current endpoint's parameter support
from a different model in the same family.

## Historical method (September 28–October 7)

- Eight support-routing and JSON cases were run twice per model, with no
  warmups, one attempt, concurrency one, and a 512-token output limit.
- The September runs did not set `temperature`. The October Anthropic
  configurations requested zero, which the native client omitted for both
  models. Those runs used the source checkout before the **2.19.1** release;
  that release includes the Haiku request compatibility and pricing update.
- Validation checked the configured exact labels or raw JSON contract. A
  provider request can succeed while the returned response fails that
  contract. The JSON cases did not use native schema output; a real app should
  use its own request settings and parser.
- Qwen3.8 Flash used `reasoning.enabled: false` through OpenRouter after a
  32-token default-reasoning probe produced no visible answer. The other five
  original OpenRouter routes used default reasoning. The new GLM-5.3 run
  used `low` reasoning and pinned Relace with fallback disabled. GPT-6.1 Sol
  used the Responses API with default reasoning. An exact model ID alone
  therefore does not reproduce every row's request.
- Cost is estimated from reported token usage and the reviewed price snapshot:
  direct-provider official rates or the dated OpenRouter route rates.
  It is the cost of these 16 calls, not a task price or invoice. Original
  OpenRouter runs did not record their selected hosting endpoint. The new
  GLM run was pinned to Relace, whose endpoint rates were checked immediately
  before execution.
- Runs occurred in sequential blocks from one host. Sixteen calls per model
  do not establish stable latency or quality rankings.

## Comparison results

These historical rows retain the latest observation from September 28 through
October 7. The October 14 run above is separate and does not erase failures.

| Provider | Exact API model ID | Observed date | Valid / 16 | Mean latency | Estimated cost / 16 |
|---|---|---|---:|---:|---:|
| Anthropic | `claude-haiku-5-5` | 2026-10-07 | 16 | 1.090s | $0.000481 |
| Anthropic | `claude-sonnet-5-5` | 2026-10-07 | 16 | 1.390s | $0.005740 |
| OpenAI | `gpt-6.1-sol` | 2026-09-30 | 16 | 2.071s | $0.004802 |
| OpenRouter / Relace | `z-ai/glm-5.3` | 2026-09-30 | 14 | 0.948s | $0.001190 |
| OpenAI | `gpt-5.6-sol` | 2026-09-28 | 16 | 1.480s | $0.008604 |
| OpenAI | `gpt-5.6-terra` | 2026-09-28 | 16 | 1.224s | $0.005084 |
| OpenAI | `gpt-5.6-luna` | 2026-09-28 | 16 | 1.209s | $0.000507 |
| OpenAI | `gpt-6-sol` | 2026-09-28 | 16 | 1.865s | $0.005392 |
| OpenAI | `gpt-6-luna` | 2026-09-28 | 16 | 1.361s | $0.000350 |
| OpenAI | `gpt-6-astra` | 2026-09-28 | 16 | 2.184s | $0.024610 |
| Anthropic | `claude-opus-4-8` | 2026-09-28 | 16 | 1.367s | $0.014815 |
| Anthropic | `claude-opus-5-5` | 2026-09-28 | 16 | 2.041s | $0.012120 |
| Anthropic | `claude-fable-5-1` | 2026-09-28 | 16 | 3.170s | $0.029250 |
| Anthropic | `claude-sonnet-5` | 2026-09-28 | 14 | 1.821s | $0.006396 |
| Anthropic | `claude-haiku-4-5-20251001` | 2026-09-28 | 6 | 0.940s | $0.002816 |
| Gemini | `gemini-3.5-flash` | 2026-09-28 | 15 | 2.406s | $0.047097 |
| Gemini | `gemini-3.8-flash` | 2026-09-28 | 16 | 2.363s | $0.014768 |
| Gemini | `gemini-3.1-flash-lite` | 2026-09-28 | 16 | 0.977s | $0.000588 |
| Gemini | `gemini-3.1-pro-preview` | 2026-09-28 | 16 | 4.140s | $0.064476 |
| xAI | `grok-4.7` | 2026-09-28 | 16 | 2.476s | $0.014304 |
| xAI | `grok-4.6` | 2026-09-28 | 16 | 5.496s | $0.010674 |
| OpenRouter | `qwen/qwen3.8-max-0902` | 2026-09-28 | 16 | 4.186s | $0.012932 |
| OpenRouter | `qwen/qwen3.8-flash` | 2026-09-28 | 16 | 1.459s | $0.000274 |
| OpenRouter | `deepseek/deepseek-v4-pro-0813` | 2026-09-28 | 16 | 3.768s | $0.004166 |
| OpenRouter | `deepseek/deepseek-v4.1-flash` | 2026-09-28 | 16 | 0.963s | $0.001863 |
| OpenRouter | `moonshotai/kimi-k3` | 2026-09-28 | 16 | 3.916s | $0.034866 |
| OpenRouter | `moonshotai/kimi-k2.6` | 2026-09-28 | 15 | 3.005s | $0.012846 |

The `grok-4.7` and `grok-4.6` costs were computed without the reasoning tokens
xAI reports separately, so the real cost may be higher.

## Anthropic 5.5 live checks

The owner-approved 2026-10-07 run completed **150 API requests**, with no
API failures or retries. Each model ran the original eight support-routing
and JSON cases twice, all ten built-in profiles, and a separate `agent-smoke`.
The original questions and validators were unchanged.

| Exact API model ID | Original questions / 16 | Full checks / 53 | Smoke / 6 | Estimated cost / 75 |
|---|---:|---:|---:|---:|
| `claude-haiku-5-5` | 16/16 | 53/53 | 5/6 | $0.0014602 |
| `claude-sonnet-5-5` | 16/16 | 53/53 | 6/6 | $0.0221540 |

The full run used two repetitions for ordinary cases and concurrency levels
1, 5 and 10, making 2, 5 and 10 requests at those levels respectively. Smoke
ran each of its six cases once per model. Every request used a 512-token
output limit and no warmups or retries. These short concurrency bursts are
not a sustained load test.

Haiku's password-reset smoke case returned `technical` where the existing
check required `account`; its separate full-profile calls passed that case
twice. The failed smoke remains a failed observation. Sonnet passed every
check. Overall, **149/150** outputs passed, at **$0.0236142** total estimated
cost. This total covers all three runs; the main table's latency and cost
cover only the 16 original questions per model.

The original-question usage was 1,560 input and 650 output tokens for Haiku,
and 1,560 input and 262 output tokens for Sonnet. All 150 calls had complete
reported usage and price coverage, with zero reported cache reads or writes.
These results therefore do not measure the Sonnet cache discount or Haiku's
long-context band; deterministic protocol tests cover that accounting.
Sonnet's previous 2026-09-28 result was 16/16, 1.258s mean latency and
$0.005740 estimated cost; the main table now shows its October observation.

The [Anthropic comparison example](../../examples/anthropic-5.5-comparison.json)
reproduces the 32 original-question requests with a $0.15 estimated-cost cap.
The [full-check example](../../examples/anthropic-5.5-checks.json) selects all
built-in profiles, with 106 requests and a $0.50 cap. Selecting `agent-smoke`
with `--smoke` reduces that plan to 12 requests. Use **2.19.1** or newer and
`ANTHROPIC_API_KEY` for these configurations, run from a **source checkout**
(the wheel does not ship `examples/`):

```bash
python3 -m llm_preflight examples/anthropic-5.5-comparison.json --pricing-check
python3 -m llm_preflight examples/anthropic-5.5-comparison.json --dry-run
python3 -m llm_preflight examples/anthropic-5.5-checks.json --dry-run
python3 -m llm_preflight examples/anthropic-5.5-checks.json --tests agent-smoke --smoke --dry-run
```

The respective maximum planning estimates were $0.0977172, $0.2862951 and
$0.0266616, using the reviewed prices and token limits. Preview the plan and
review it before removing `--dry-run` for paid requests.
To reuse an env file outside `examples/`, add `--env-file PATH` to select it
explicitly; the default env-file location is beside each configuration.

All 150 saved responses were reevaluated locally and costs recomputed. The
full-profile wrapper ended with status 143 after saving and printing complete
results; its CLI exit code was not retained. The matching saved result and
stdout contained all 106 successful, valid responses, which were verified
without repeating paid calls. Raw artifacts, configuration hashes and this
execution-metadata gap remain in the maintainer's private evidence store.

## GPT-6.1 Sol measured run

The [GPT-6.1 comparison example](../../examples/gpt-6.1-sol-comparison.json)
contains the same eight synthetic cases, twice each, through the Responses
API. It declares 16 requests, no retries or warmups, a 512-token output limit,
and a $0.10 estimated-cost cap. With the reviewed standard rates, its maximum
estimate is $0.094570, including a possible cache-write premium. Run these
from a **source checkout**:

```bash
python3 -m llm_preflight examples/gpt-6.1-sol-comparison.json --pricing-check
python3 -m llm_preflight examples/gpt-6.1-sol-comparison.json --dry-run
```

The approved run completed all 16 requests without retries or validation
failures. Reported usage was 1,096 input and 261 output tokens, with no
reported cache reads or writes; cost coverage was complete for all 16 calls.
The estimated total was $0.004802. See the
[pricing and request limits](current-snapshots.md#gpt-61-sol-pricing-and-request-limits).
The 2026-09-28 cost estimates predate cache-write accounting; they exclude any
write charges that were not retained in those runs' usage evidence.

## GLM-5.3 measured route and native example

The [routed comparison example](../../examples/glm-5.3-openrouter-comparison.json)
reproduces the observed OpenRouter / Relace run: eight cases twice, `low`
reasoning, 512 output tokens, no retries or warmups, and fallback disabled.
The 16 requests had a $0.10 estimated-cost cap and a maximum estimate of
$0.03290288. Relace rates reviewed for that run were $0.12 input, $0.12 cache
reads, and $4.00 output per million tokens, checked against the
[endpoint catalogue](https://openrouter.ai/api/v1/models/z-ai/glm-5.3/endpoints).
The example's route prices were re-reviewed on 2026-10-16 at $0.0608 input,
$0.0565 cache reads and $4.40 output per million tokens, which raises its
maximum estimate to $0.0361131392; past measurements used the prices of their
day. The current example was reviewed again on 2026-12-22: Relace's endpoint
catalogue lists $0.0698 input, $0.0703 cache reads and $1.32 output per million
tokens, giving a maximum estimate of $0.011264766. This configuration refresh
does not change the historical observations or their recorded costs.

All requests completed successfully; 14 outputs passed the configured
contract. Reported usage was 1,148 input tokens (448 cached) and 263 output
tokens. All 16 costs were known, including the two invalid outputs; the
estimated total was $0.00118976, rounded in the table. The CLI decision was
`fail` because two outputs failed validation. This run used `OPENROUTER_API_KEY`.
The native Z.ai route was not tested because `ZAI_API_KEY` was unavailable.
Run these from a **source checkout**:

```bash
python3 -m llm_preflight examples/glm-5.3-openrouter-comparison.json --pricing-check
python3 -m llm_preflight examples/glm-5.3-openrouter-comparison.json --dry-run
```

The separate [native comparison example](../../examples/glm-5.3-comparison.json)
uses the same eight cases twice through Z.ai's standard Chat Completion API.
It selects `low` reasoning, 512 output tokens, no retries or warmups,
16 requests, and a $0.10 estimated-cost cap. The maximum estimate is
$0.0437112 at the reviewed native rates. Its figures are planning estimates;
the measured table row applies to OpenRouter / Relace. Run these from a
**source checkout**:

```bash
python3 -m llm_preflight examples/glm-5.3-comparison.json --pricing-check
python3 -m llm_preflight examples/glm-5.3-comparison.json --dry-run
```

Use `ZAI_API_KEY` for the native example. Native API pricing and access
remain separate from the tested OpenRouter route.

## What the lower scores mean

- **GLM-5.3 through Relace** had two validation failures: one
  `ticket-extraction` call had no visible response and failed raw-JSON parsing;
  one `invoice-request` response selected `account` where this case required
  `billing`. The other 14 outputs passed. These observations describe the
  tested route and settings, not an untested native Z.ai endpoint.
- **Claude Sonnet 5** returned correct fields inside Markdown fences on two
  calls. The configured raw-JSON parser rejected the formatting.
- **Claude Haiku 4.5** returned fenced JSON in most failed cases. Two invoice
  responses also selected `account` where this example expected `billing`;
  the prompt did not define that mapping clearly, so this part of the score
  reflects a weak case specification as well as the expected-value mismatch.
- **Gemini 3.5 Flash** produced one incomplete JSON response at the 512-token
  limit. A separate two-request check at 1024 tokens passed.
- **Kimi K2.6** used all 512 output tokens on one request and returned no
  visible JSON. Disabling reasoning passed a two-request follow-up, but a
  full 16-case rerun scored 14/16 because two JSON responses were fenced.
  The table keeps the original default-reasoning 15/16 result.

These are request/parser and case-expectation observations. They do not show
that a model is generally unreliable or that another parser would reject the
same content.

## Use the result in your own project

1. Select a small candidate set and one incumbent. Treat this table as a way
   to choose what to examine, rather than as an approval list.
2. Build checks from your application's actual request, output schema,
   parser, and representative success and failure cases. Use the
   [project integration guide](../getting-started/project-integration.md) and
   [custom contract guide](output-contracts.md).
3. Run `--contract-check`, `--doctor`, `--pricing-check`, and `--dry-run` before
   any paid request. Keep model IDs, routing options, token limits, retries,
   current price evidence, and request/cost caps in the review.
4. Run the selected comparison only after the plan is reviewed. Keep its
   result and compare it with a compatible baseline in your own environment.
   An engineer then decides whether to add a model to that project's approved
   list.

LLM Preflight's unit suite uses deterministic fixtures for provider protocols,
validators, and decision behavior. These live model observations belong in an
optional, bounded comparison run; they are not assertions that `make test`
should repeat against paid, changing providers.
