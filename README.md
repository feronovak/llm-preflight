# LLM Preflight

<!-- mcp-name: io.github.feronovak/llm-preflight -->

**Last reviewed:** 2026-12-11 · **As of:** v2.30.0

[![PyPI](https://img.shields.io/pypi/v/llm-preflight)](https://pypi.org/project/llm-preflight/)
[![Tests](https://github.com/feronovak/llm-preflight/actions/workflows/tests.yml/badge.svg)](https://github.com/feronovak/llm-preflight/actions/workflows/tests.yml)
[![License](https://img.shields.io/github/license/feronovak/llm-preflight)](https://github.com/feronovak/llm-preflight/blob/main/LICENSE)

**Check LLM responses against the output rules your application depends on—before changing a model, prompt, schema, or provider.**

Define the JSON shape, routing labels, or exact output your feature needs.
Check responses against those rules, preview provider requests and estimated
cost, and keep the decision, latency and cost as evidence for the change review.
It also tells you which literal model IDs in your code are retired or retiring
(Anthropic, OpenAI and selected Gemini models; MiniMax's retired models and Mistral's deprecated
and retired text models, where the scan reads only `mistral-large-*`; Foundry `MAI-Thinking-1` and Amazon Bedrock Region-dated rows for
configured models, not the source scan).

A passing run is evidence for your account, prompts and validators. It is not
production approval.

Built for engineers maintaining an LLM feature. Runs locally as a CLI, GitHub
Action, or MCP server. Python 3.10+ on Linux and macOS (on Windows, use WSL); no third-party
runtime dependencies.

[Try it](#try-it-in-60-seconds) · [Observed models](#observed-results-on-a-support-routing-contract) · [Use your own contract](#first-live-run) · [CI and agents](#cli-ci-and-mcp)

## Try it in 60 seconds

In a new directory, install the tool. No API key or provider request is needed:

```bash
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install llm-preflight
```

The activation command is for POSIX shells; PowerShell uses
`.\.venv\Scripts\Activate.ps1`.

Already have LLM code? `llm-preflight --audit-source .` reports literal model
IDs marked retired or retiring in the bundled snapshot. No config or key is
needed. Real output from a one-file fixture repo whose `app.py` names
`claude-3-opus-20240229` (complete output):

```text
Decision: fail — 1 file audited; 1 model reference: 1 retired, 0 retiring or stale, 0 unknown.
Exit 0 — add --ci to exit 1 on this decision.
Files: tracked by git, plus untracked files .gitignore does not exclude.
Retired:
  claude-3-opus-20240229 (1 reference) — retired 2026-01-05, replacement claude-opus-4-8
    app.py:3
    Next: llm-preflight --quick "<your prompt>" --models anthropic:claude-3-opus-20240229,anthropic:claude-opus-4-8 --dry-run
```

Bundled rows go stale 30 days after review; doctor and dry-run JSON show the
end of the selected models' window as `snapshot.valid_until` (scan JSON:
`retirement_snapshot.valid_until`).

Why not just a pytest assert? A pytest assert checks one reply inside your test
suite. This adds a merge gate tied to a fresh CI record of the contract check;
see [How it compares](#how-it-compares).

### 1. Catch an invalid response

Save this as `routing.json`. The app accepts `billing`, `technical` or
`account`. The config has two response fixtures: `model-reply` must pass and
`negative-control` (`INVALID`) must fail:

```json
{
  "prompt": "I was charged twice. Reply with only the support queue label.",
  "models": [{"name": "local-mock", "provider": "mock", "model": "local"}],
  "validation": {"allowed_values": ["billing", "technical", "account"]},
  "validation_fixtures": [
    {"name": "model-reply", "response": "billing", "expect": "pass"},
    {"name": "negative-control", "response": "INVALID", "expect": "fail"}
  ]
}
```

```bash
llm-preflight routing.json --contract-check --no-env-file
```

Both fixtures behave as expected and the command exits `0`. Now change the
`model-reply` response from `billing` to `sales` and run it again: the check
fails and exits `1`. Restore `billing` and it passes again. The 23-second
session below runs the same validator (`allowed_values` `billing`, `technical`,
`account`) and the same two fixtures through the same pass, fail, pass flow, with
its own prompt and file name:

![Real terminal session: billing passes, sales fails the same validator, and restoring billing passes again](https://raw.githubusercontent.com/feronovak/llm-preflight/main/docs/images/contract-check-session.gif)

*Real CLI output with synthetic response fixtures. This checks the validator;
it makes no provider requests and does not execute your application's parser.*
[Watch the MP4](https://github.com/feronovak/llm-preflight/blob/main/docs/images/contract-check-session.mp4).

`--contract-check` exits `0` when every fixture behaves as expected, `1` when
one does not, and `2` for an invalid config.

### 2. Now a mock benchmark run

The mock benchmark uses a different config and produces a different decision:

```bash
llm-preflight init
llm-preflight benchmark.json --no-save --no-env-file
```

The config file is named `benchmark.json` because it also drives benchmark runs;
the same file holds a contract's validators and fixtures.

`init` refuses to overwrite an existing config. Look for `local-mock` with
`PASS` in the quality gate: the mock replied `ok` and passed the exact-output
test. The overall decision is `inconclusive` (exit `3`) because a local mock
provides no live-provider evidence. The demo worked; it cannot approve a model.
`--no-save` skips JSON/Markdown result artifacts; `--no-env-file` skips credential files.

### Watch the interactive default template (30 seconds)

Select the mock and default `Reply with ok` test, review the plan, and confirm
the local run. The session also reads the same decision through CLI JSON:

![Interactive default-template demo: select the mock and configured test, review the plan, run locally, and inspect the expected inconclusive result as JSON](https://raw.githubusercontent.com/feronovak/llm-preflight/main/docs/images/default-template-evidence-session.gif)

*Local test: passed. Live provider: not tested. No API keys or provider calls.*
[Watch the MP4](https://github.com/feronovak/llm-preflight/blob/main/docs/images/default-template-evidence-session.mp4)
or start with the [text walkthrough](https://github.com/feronovak/llm-preflight/blob/main/docs/getting-started/safe-demo.md)
and [interactive CLI JSON example](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/interactive-runs.md#default-template-walkthrough).

### Read the decision

For benchmark runs, read the decision before acting:

- **`pass`, exit `0`:** the configured checks passed with the required evidence.
- **`fail`, exit `1`:** a configured check failed; inspect the cause.
- **`inconclusive`, exit `3`:** evidence is insufficient; read the blocking warnings.

## New

- A [Claude Code plugin](https://github.com/feronovak/llm-preflight/blob/main/docs/automation/claude-code-plugin.md)
  runs the no-spend change plan and contract check when a turn ends; see
  [install](#claude-code-plugin).
- `--replay` sends your key only to a public provider route or one your config
  names; `--trust-result-routes` restores the old behaviour for a result file you
  trust. See
  [results](https://github.com/feronovak/llm-preflight/blob/main/docs/reference/results.md).
- A `provider_options` value that asks for more than one completion (`n`,
  `best_of`, or `candidateCount` on `gemini`) is refused before any request,
  because a run prices and checks one completion. See
  [configuration](https://github.com/feronovak/llm-preflight/blob/main/docs/reference/configuration.md).
- `gpt-6.3-astra` has a bundled list-rate price: 8.00 input, 0.40 cached input,
  10.00 cache write (30 minutes) and 40.00 output USD per million tokens up to
  272,000 input tokens (16.00 / 0.80 / 20.00 / 60.00 above). Like the other
  GPT-6 models it omits `temperature`, accepts only the standard service tier and
  30-minute cache retention, and requires a completed response status. See
  [current snapshots](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/current-snapshots.md).
- Gemini 4 cache writes are priced at 1.25 times the input rate from 2027-01-12,
  in `--dry-run` plans and cost caps. See
  [pricing and safety](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/pricing-and-safety.md).
- A reply a provider reports as refused, cut short or filtered now fails the
  request on every Anthropic, Chat Completions and Gemini route, and a cut-off
  Anthropic or Gemini stream fails too.
- `retirement-pr` matches a contract row by the retiring ID it names and counts
  it as covered only when the smoke tests it under its own provider and route.
  See [retirement-pr](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/retirement-fix-pr.md).
- Native `muse-ember-1.1` has a bundled list-rate price: 0.07 input, 0.002 cache
  read and 0.35 output USD per million tokens. The model has not been tested
  live. See
  [current snapshots](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/current-snapshots.md).
- Native [`meta` provider](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/native-providers.md#meta-muse)
  for Meta's Muse text models, with bundled official prices. It is not
  live-smoked: tested with mocked fixtures only.
- Bundled prices for `claude-mythos-5` (verified organizations only) and native
  `qwen4-35b-a3b`; see
  [current snapshots](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/current-snapshots.md).
- `MiniMax-M4` has a bundled price and is listed by `catalog init`; it requires
  adaptive thinking. See
  [current snapshots](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/current-snapshots.md).
  All eight measured support-routing cases passed on the native MiniMax route;
  see the
  [comparison guide](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/observed-model-comparison.md#2026-12-04-minimax-m4).
- All eight measured support-routing cases passed for `glm-5.4` on the native
  Z.ai route; see the
  [comparison guide](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/observed-model-comparison.md#2026-12-08-glm-54).
- All eight measured support-routing cases passed for `gpt-6.3-astra` on the native
  OpenAI route; see the
  [comparison guide](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/observed-model-comparison.md#2026-12-12-gpt-63-astra).
- A native [`bedrock` provider](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/native-providers.md#amazon-bedrock)
  for Amazon Bedrock's Chat Completions route, with a Bedrock API key and bundled
  retirement rows. It is not live-smoked: tested with mocked fixtures only.
- [`canary`](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/canary.md)
  checks a frozen contract on a schedule for silent provider changes, under a
  standing approval and a monthly ledger.
- [`draft-contract`](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/draft-contract.md)
  drafts an output contract from your Python models or a JSON Schema, with the
  source line of every rule.
- [`retirement-pr`](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/retirement-fix-pr.md)
  replaces retiring model IDs in your checkout and writes the pull request body;
  the Action's `mode: retirement-pr` opens the draft pull request. The one paid
  check runs only after an approval comment.
- Bundled Cohere prices for `command-r-plus-08-2024` and the deprecated
  `command-r`, `command-r-plus` and `command-light` families; see
  [current snapshots](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/current-snapshots.md).
- Examples for [Amazon Ergo and Meta Muse](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/native-providers.md#amazon-ergo):
  Ergo has a `bedrock` provider with bundled prices for two profiles; the OpenRouter Muse example has no bundled price.

Everything else is on the [releases page](https://github.com/feronovak/llm-preflight/releases).

## Observed results on a support-routing contract

We ran **33 native model routes** through eight synthetic support-routing and
strict JSON cases each. **257 of 264 checks passed**: two outputs failed their
contract and five Kimi calls returned HTTP 429. **30 models passed all eight
checks.** These are observations for this workload as of 2026-12-12, not a
ranking of general intelligence or production approval.

<a href="https://github.com/feronovak/llm-preflight/blob/main/docs/guides/observed-model-comparison.md">
<picture>
<source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/feronovak/llm-preflight/main/docs/images/measured-models-2026-11-11-light.svg">
<img src="https://raw.githubusercontent.com/feronovak/llm-preflight/main/docs/images/measured-models-2026-11-11.svg" alt="33 models attempted on 8 checks: 30 passed 8/8, 2 passed 7/8, Kimi 3 responses and 5 rate limits" width="830">
</picture>
</a>

Each request used a 1,024-token output allowance and one attempt, with no
retries. Passed counts valid outputs out of API responses; API errors are
separate, so Kimi's 3/3 with 5 errors is an incomplete evaluation. Latency
averages API responses only. The known token-cost subtotal is **$0.14927169**
across 259 calls with usage; the total is unknown because the five error
responses supplied no usage. Routes and settings differ, so read the
[comparison guide](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/observed-model-comparison.md)
before comparing rows. It has the method and the failure analysis.

<details>
<summary>The same 33 rows as a table</summary>

| Model | Route | Group | Contract passed | API errors | Latency | Est. cost | Measured | Against 2026-10-29 |
|---|---|---|---|---|---|---|---|---|
| GPT-6.3 Astra | OpenAI | Passed 8/8 | 8/8 | 0 | 1.951s | $0.008304 | 2026-12-12 | — |
| GPT-6.2 Astra | OpenAI | Passed 8/8 | 8/8 | 0 | 3.370s | $0.008224 | 2026-11-18 | — |
| GPT-6.2 Sol | OpenAI | Passed 8/8 | 8/8 | 0 | 1.471s | $0.002076 | 2026-11-18 | — |
| GPT-6 Astra | OpenAI | Passed 8/8 | 8/8 | 0 | 2.089s | $0.010580 | 2026-10-29 | — |
| GPT-6.1 Sol | OpenAI | Passed 8/8 | 8/8 | 0 | 1.476s | $0.002116 | 2026-10-29 | — |
| GPT-6.1 Terra | OpenAI | Passed 8/8 | 8/8 | 0 | 1.192s | $0.001218 | 2026-10-29 | — |
| GPT-6 Luna | OpenAI | Passed 8/8 | 8/8 | 0 | 1.205s | $0.000174 | 2026-10-29 | — |
| Claude Fable 5.2 | Anthropic | Passed 8/8 | 8/8 | 0 | 1.923s | $0.013160 | 2026-11-11 | — |
| Claude Fable 5.1 | Anthropic | Passed 8/8 | 8/8 | 0 | 0.923s | $0.014500 | 2026-10-29 | — |
| Claude Opus 5.5 | Anthropic | Passed 8/8 | 8/8 | 0 | 1.497s | $0.005740 | 2026-10-29 | — |
| Claude Sonnet 5.5 | Anthropic | Passed 8/8 | 8/8 | 0 | 1.421s | $0.002870 | 2026-10-29 | — |
| Claude Haiku 5.5 | Anthropic | Passed 8/8 | 8/8 | 0 | 1.758s | $0.000150 | 2026-10-29 | — |
| Gemini 4 Argon | Gemini | Passed 8/8 | 8/8 | 0 | 5.186s | $0.002728 | 2026-10-29 | — |
| Gemini 4 Carbon | Gemini | Passed 8/8 | 8/8 | 0 | 4.687s | $0.002728 | 2026-11-11 | — |
| Gemini 4 Hydrogen | Gemini | Passed 8/8 | 8/8 | 0 | 2.784s | $0.007221 | 2026-11-13 | — |
| Gemini 4 Neon | Gemini | Passed 8/8 | 8/8 | 0 | 15.874s | $0.024972 | 2026-11-19 | — |
| Gemini 3.8 Flash | Gemini | Passed 8/8 | 8/8 | 0 | 2.621s | $0.002723 | 2026-10-29 | — |
| Gemini 3.6 Flash | Gemini | Passed 8/8 | 8/8 | 0 | 1.359s | $0.004005 | 2026-10-29 | — |
| Gemini 3.1 Flash-Lite | Gemini | Passed 8/8 | 8/8 | 0 | 1.050s | $0.001793 | 2026-11-11 | — |
| Grok 4.7 | xAI | Passed 8/8 | 8/8 | 0 | 1.567s | $0.007536 | 2026-10-29 | — |
| DeepSeek V4 Pro | DeepSeek | Passed 8/8 | 8/8 | 0 | 1.766s | $0.004220 | 2026-10-29 | — |
| DeepSeek Flash | DeepSeek | Passed 8/8 | 8/8 | 0 | 1.297s | $0.000809 | 2026-10-29 | — |
| Qwen4 Max | Alibaba Singapore | Passed 8/8 | 8/8 | 0 | 2.676s | $0.002148 | 2026-11-17 | — |
| Qwen 3.8 Max | Alibaba Singapore | Passed 8/8 | 8/8 | 0 | 3.834s | $0.006034 | 2026-10-29 | — |
| Qwen 3.8 Flash | Alibaba Singapore | Passed 8/8 | 8/8 | 0 | 2.689s | $0.000547 | 2026-11-11 | — |
| MiniMax M4 | MiniMax | Passed 8/8 | 8/8 | 0 | 1.061s | $0.001136 | 2026-12-04 | — |
| MiniMax M3 | MiniMax | Passed 8/8 | 8/8 | 0 | 2.119s | $0.000680 | 2026-11-11 | — |
| Mistral Large 4 | Mistral | Passed 8/8 | 8/8 | 0 | 7.043s | $0.005918 | 2026-11-11 | — |
| GLM 5.4 | Z.ai | Passed 8/8 | 8/8 | 0 | 1.170s | $0.001323 | 2026-12-08 | — |
| GLM 5.3 | Z.ai | Contract failures | 7/8 · 1 wrong queue | 0 | 1.511s | $0.001327 | 2026-11-18 | Same: invoice-request still fails |
| GLM 5.3 FlashX | Z.ai | Passed 8/8 | 8/8 | 0 | 1.067s | $0.000372 | 2026-11-18 | Improved: ticket-extraction now passes |
| GLM 5.3 Flash | Z.ai | Contract failures | 7/8 · 1 fenced JSON | 0 | 1.226s | $0.000162 | 2026-11-18 | Same: ticket-extraction still fenced JSON |
| Kimi K3.1 Pro | Moonshot/Kimi | Incomplete | 3/3 | 5 rate limits | 1.930s | $0.001778 known | 2026-11-18 | Same: the same five cases hit HTTP 429, again on a retry 10 minutes later |

"Against 2026-10-29" compares the four models measured again on 2026-11-18 with their earlier row; a dash means the row was not measured again.

</details>

Your model is not here? Check it against your own contract:
[use the result in your own project](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/observed-model-comparison.md#use-the-result-in-your-own-project)
or start with the [first live run](#first-live-run).

## First live run

Start with one rule your application already enforces. The
[project integration guide](https://github.com/feronovak/llm-preflight/blob/main/docs/getting-started/project-integration.md)
provides a complete routing contract with accepted/rejected fixtures and a
no-spend pull-request check. Match your deployed prompt and response parser;
local fixture checks do not execute application code automatically.

To try a minimal provider starter instead:

```bash
llm-preflight init live.json --template provider \
  --provider openai --model gpt-6.1-sol --api-key-env OPENAI_API_KEY
```

The starter asks for exactly `ok`. Add this top-level field to `live.json`,
keeping its existing fields, to check the validator locally:

```json
{
  "validation_fixtures": [
    {"name": "accepted-label", "response": "ok", "expect": "pass"},
    {"name": "rejected-label", "response": "not ok", "expect": "fail"}
  ]
}
```

Microsoft Foundry has no starter, because every resource has its own URL: copy
`examples/foundry-mai-thinking-1.json` (from a source checkout) and set `base_url` to your resource's
`/openai/v1` route (key in `FOUNDRY_API_KEY`). The `foundry` provider is not yet
live-smoked: it is tested with mocked fixtures only.

Amazon Bedrock has no starter either, because every Region has its own URL: copy
`examples/bedrock-amazon-ergo-1.0.json` and set `base_url` to your Region's
`bedrock-runtime` `/openai/v1` route (key in `AWS_BEARER_TOKEN_BEDROCK`). The
`bedrock` provider is not yet live-smoked: it is tested with mocked fixtures only.

Set `OPENAI_API_KEY` in your shell or in an uncommitted `.env.production`
beside `live.json`. The config stores the variable name, never the key.
Preview the check without making a generation request:

```bash
llm-preflight live.json --contract-check
llm-preflight live.json --doctor
llm-preflight live.json --pricing-check
llm-preflight live.json --dry-run
```

The starter has a three-request limit and a $0.05 estimated-cost cap. Resolve
warnings and review the route, retry-expanded request bound, pricing and
retention settings. The starter saves failed responses by default; review
artifacts before sharing them.

**Paid request:** only after reviewing and authorizing that plan, run:

```bash
llm-preflight live.json
```

A direct CLI run has no separate approval prompt. Results are saved as JSON
and Markdown under `results/` unless you use `--no-save`. The CLI reads the
config-adjacent `.env.production` without replacing existing shell values;
choose another file with `--env-file PATH` or skip it with `--no-env-file`.

### Render a review report

A review artifact retains the decision, contract validity, latency, usage,
estimated cost and blocking warnings. Render saved schema-version-1 JSON as
a standalone report without another provider request. Substitute the saved
JSON path printed by your run for `results/run.json`:

```bash
llm-preflight report results/run.json --output report.html
```

The renderer omits prompts, responses, local paths and identifying run metadata.
For reproducible examples, run these from a **source checkout**:

```bash
python3 -m llm_preflight report examples/reports/schema-baseline.json --format markdown
python3 -m llm_preflight report examples/reports/schema-break.json --format markdown
```

The first synthetic result passes; the second reports `contract_failure`, 67%
contract validity and one contract-only failure. The
[report gallery](https://github.com/feronovak/llm-preflight/tree/main/examples/reports)
also demonstrates a gate blocked with `no_record` (exit `1`). These fixtures
make no provider calls and cannot supply attested CI evidence.

## Choose your path

- **Set up a real project.** Adapt one application rule with the
  [project integration guide](https://github.com/feronovak/llm-preflight/blob/main/docs/getting-started/project-integration.md).
- **Validate a change.** Compare approved and candidate configurations with the
  [model-change guide](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/model-change.md).
- **Automate an established contract.** Use
  [CI and JSON output](https://github.com/feronovak/llm-preflight/blob/main/docs/automation/ci.md)
  or the [GitHub Action](https://github.com/feronovak/llm-preflight/blob/main/docs/automation/github-action.md).
- **Configure a coding agent.** Start with
  `llm-preflight-mcp --workspace "$PWD"` in a trusted repository and follow
  [MCP for coding agents](#mcp-for-coding-agents) and the
  [MCP server guide](https://github.com/feronovak/llm-preflight/blob/main/docs/automation/mcp.md).
- **Run everyday jobs.** Audit model IDs with `llm-preflight --audit-source .`
  ([model retirements](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/retirements.md)),
  replace a retired model, inspect pricing, review Git changes, discover a
  candidate with the
  [model catalog guide](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/model-catalog.md),
  and change a model safely:
  [common jobs](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/model-change.md#common-jobs)
  and [change a model safely](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/model-change.md#change-a-model-safely).

## CLI, CI, and MCP

Works as a CLI, GitHub Action, and local MCP server. The
[Action](https://github.com/feronovak/llm-preflight/blob/main/docs/automation/github-action.md)
defaults to no generation requests. Rules for coding agents are in
[MCP for coding agents](#mcp-for-coding-agents).

**No preflight, no merge.** With a required check configured, the offline gate
requires a fresh passing CI record matching the current contract, routes,
prompts and run selection. Protect the producer and gate workflows; signed
records also need `gh attestation verify` before the gate. Follow
[proof of preflight](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/proof-of-preflight.md)
to configure it. A local fixture pass or installed package does not enforce a
merge policy. It doesn't certify production behaviour. It proves the check was done.

**Scheduled and automated checks.** [`canary`](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/canary.md)
reports `stable`, `drift` or `inconclusive` against an accepted baseline; paid
routes run only under a valid standing approval and ledger.
[`retirement-pr`](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/retirement-fix-pr.md)
replaces retiring model IDs with the provider-named replacement and writes a
pull request body; the Action's `mode: retirement-pr` opens the draft pull
request. Neither merges.

### Claude Code plugin

When a turn ends with changes to a model ID, prompt, schema or tool definition,
the plugin runs the change plan and any declared contract check. It sends no
provider request and approves nothing. It needs `llm-preflight` and `python3` on
`PATH` and a benchmark config in the project:

```bash
claude plugin marketplace add feronovak/llm-preflight
claude plugin install llm-preflight@llm-preflight
```

See the
[plugin guide](https://github.com/feronovak/llm-preflight/blob/main/docs/automation/claude-code-plugin.md).

### MCP for coding agents

Install the package (`python3 -m pip install llm-preflight`), then configure the
stdio command `llm-preflight-mcp` in your MCP client. If you installed into a
virtual environment, set `command` to the absolute path of that environment's
`llm-preflight-mcp`, or install it with a pipx-style tool so it is on `PATH`.
`llm-preflight mcp --workspace PATH` starts the same server and is the command
that MCP Registry-driven clients derive.

```json
{
  "mcpServers": {
    "llm-preflight": {
      "command": "llm-preflight-mcp",
      "args": ["--workspace", "/absolute/path/to/repository"]
    }
  }
}
```

The server has nine tools:

| Tool | What it does | Can spend money |
|---|---|---|
| `audit_source` | Find literal model IDs in workspace files and report retirement and pricing verdicts | no |
| `validate_config` | Validate a benchmark config locally | no |
| `dry_run_plan` | Return a redacted run and cost plan | no |
| `run_preflight` | Run a preflight; a live run needs `confirm_paid_run` | **yes** |
| `diff_baseline` | Compare two saved result files | no |
| `verify` | Report a proof-of-preflight record's integrity and freshness | no |
| `gate` | Decide offline whether a fresh passing CI record covers the contract | no |
| `migrate_plan` | Report the provider-named replacement for each retired model | no |
| `draft_contract` | Draft an output contract from your Python models, with the source line of every rule | no |

For an existing contract, begin with `validate_config` and `dry_run_plan`.

**Agent rules**

- **Paid runs need a person.** A live `run_preflight` requires explicit
  confirmation, and `confirm_paid_run` is not proof that a person authorized
  spending: keep the client's tool approval enabled. Never infer permission for
  paid work from a gate result.
- **Read the structured decision** (`pass`, `fail`, `inconclusive`) and its
  blocking warnings, and report missing evidence. Do not summarize it away.
- **Never weaken a validator** to get a pass.

The CLI gives the same decision as JSON with `--json`, for example
`llm-preflight benchmark.json --json --no-save`. Exit codes: `0` pass, `1` fail
or blocked, `2` invalid input or setup failure, `3` inconclusive. The
`agent-smoke` suite with `--smoke` makes six requests per model before
configured retries. See the
[MCP guide](https://github.com/feronovak/llm-preflight/blob/main/docs/automation/mcp.md)
for request/result examples and workspace boundaries, and the
[coding-agent workflow](https://github.com/feronovak/llm-preflight/blob/main/docs/automation/coding-agents.md)
for CLI commands.

## Safety boundary

Results apply to the configured account, route, prompts and validators at one
time. Model responses remain stochastic. Deterministic validation checks the
rules you declare; it does not establish semantic accuracy or production safety.
Preview limits before live requests and keep paid-run authority with the person
responsible for the integration.

## How it compares

Use this project for a bounded contract check and reviewable evidence before
an integration change. Keep the tools you already have; the table shows what
this adds:

| You already have | It is good for | LLM Preflight adds |
|---|---|---|
| A pytest assertion on a model reply | Unit-level checks in your test suite | A merge gate tied to a fresh CI record of the contract check |
| An evaluation framework | Semantic scoring and statistical comparisons | Spend-capped dry runs that preview the provider request and estimated cost before any live call |
| An observability tool | Production tracing and incident investigation | Retirement and pricing snapshots for the model IDs you use, checked locally |

See [when to use it](https://github.com/feronovak/llm-preflight/blob/main/docs/product/when-to-use.md).

## Help, documentation, and contributing

[Ask for setup help or a contract example](https://github.com/feronovak/llm-preflight/issues/new?template=setup-help.yml).
Include the version, intended check and redacted output. Never share keys,
private prompts or provider responses. Use the
[security policy](https://github.com/feronovak/llm-preflight/blob/main/SECURITY.md)
for vulnerabilities.

The [documentation homepage](https://github.com/feronovak/llm-preflight/blob/main/docs/index.md)
routes by task. Consult [CLI reference](https://github.com/feronovak/llm-preflight/blob/main/docs/reference/cli.md),
[configuration](https://github.com/feronovak/llm-preflight/blob/main/docs/reference/configuration.md)
and [result JSON](https://github.com/feronovak/llm-preflight/blob/main/docs/reference/results.md)
for exact behavior. Native routes and dated pricing coverage are listed in
[current snapshots](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/current-snapshots.md).
The [AI implementation testing guide](https://github.com/feronovak/llm-preflight/blob/main/docs/automation/agent-validation.md)
explains the intended workflow and scope.

Release notes for every version are in the [changelog](https://github.com/feronovak/llm-preflight/blob/main/CHANGELOG.md).

See [Contributing](https://github.com/feronovak/llm-preflight/blob/main/CONTRIBUTING.md)
for development and documentation standards. Released under the
[MIT License](https://github.com/feronovak/llm-preflight/blob/main/LICENSE).
