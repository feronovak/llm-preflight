# LLM Preflight

<!-- mcp-name: io.github.feronovak/llm-preflight -->

**Last reviewed:** 2026-12-31 · **As of:** v3.0.0 (unreleased)

[![PyPI](https://img.shields.io/pypi/v/llm-preflight)](https://pypi.org/project/llm-preflight/)
[![Tests](https://github.com/feronovak/llm-preflight/actions/workflows/tests.yml/badge.svg)](https://github.com/feronovak/llm-preflight/actions/workflows/tests.yml)
[![License](https://img.shields.io/github/license/feronovak/llm-preflight)](https://github.com/feronovak/llm-preflight/blob/main/LICENSE)

**Check LLM responses against the output rules your application depends on—before changing a model, prompt, schema, or provider.**

Define the JSON shape, routing labels, or exact output your feature needs.
Check responses against those rules, preview provider requests and estimated
cost, and keep the decision, latency and cost as evidence for the change review.
It also tells you which literal model IDs in your code are retired or retiring
(Anthropic, OpenAI and selected Gemini models; MiniMax's retired models and Mistral's deprecated
and retired text models; Foundry `MAI-Thinking-1` and Amazon Bedrock Region-dated rows for
configured models, not the source scan).

A passing run is evidence for your account, prompts and validators. It is not
production approval.

Built for engineers maintaining an LLM feature. Runs locally as a CLI, GitHub
Action, or MCP server. Python 3.10+ on Linux and macOS (on Windows, use WSL); no third-party
runtime dependencies.

[Audit your code](#audit-your-code) · [Try it](#try-it-in-60-seconds) · [Use your own contract](#first-live-run) · [Observed models](#observed-results-on-a-support-routing-contract) · [CI and agents](#cli-ci-and-mcp)

## Audit your code

In the root of your project, install the tool and scan it. No config, API key
or provider request is needed:

```bash
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install llm-preflight
llm-preflight --audit-source .
```

The activation command is for POSIX shells; PowerShell uses
`.\.venv\Scripts\Activate.ps1`.

The scan reports literal model IDs marked retired or retiring in the bundled
snapshot. It also names the Python Claude calls that
[still break after a model swap](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/retirements.md#calls-that-still-break-after-a-swap)
(2.34.0 or later). Real output from a one-file fixture repo whose `app.py` names
`claude-3-opus-20240229` (complete output):

```text
Decision: fail — 1 file audited; 1 model reference: 1 retired, 0 retiring or stale, 0 unknown. Oldest bundled row reviewed 2026-12-15, 11 days ago.
Exit 0 — add --ci to exit 1 on this decision.
Files: tracked by git, plus untracked files .gitignore does not exclude.
Coverage: 1 model reference found, 0 unknown, 0 runtime-built, 0 skipped.
Retired:
  claude-3-opus-20240229 (1 reference) — retired 2026-01-05, replacement claude-opus-4-8
    app.py:3
    Next: llm-preflight --quick "<your prompt>" --models anthropic:claude-3-opus-20240229,anthropic:claude-opus-4-8 --dry-run
```

Bundled rows go stale 30 days after review. A stale row on an active model is a
warning until it is more than 90 days old, then `--ci` exits 3; add `--require-fresh-data`
to fail from day 31. Doctor and dry-run JSON show the
end of the selected models' window as `snapshot.valid_until` (scan JSON:
`retirement_snapshot.valid_until`). To correct or add a row for your project,
write a [models data file](https://github.com/feronovak/llm-preflight/blob/main/docs/reference/configuration.md#your-own-model-rows)
(2.33.0 or later).

## Try it in 60 seconds

Why not just a pytest assert? A pytest assert checks one reply inside your test
suite. This adds a merge gate tied to a fresh CI record of the contract check;
see [How it compares](#how-it-compares).

Check an output rule with the tool you just installed. Work in a new directory,
so the demo files stay out of your project:

```bash
mkdir ../preflight-demo
cd ../preflight-demo
```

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
fails and exits `1`. Restore `billing` and it passes again. The 30-second
session below runs the same validator (`allowed_values` `billing`, `technical`,
`account`) and the same two fixtures through the same pass, fail, pass flow, with
its own prompt and file name:

![Real terminal session: billing passes, sales fails the same validator with the reason shown, and restoring billing passes again](https://raw.githubusercontent.com/feronovak/llm-preflight/main/docs/images/contract-check-session.gif)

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
Follow the [text walkthrough](https://github.com/feronovak/llm-preflight/blob/main/docs/getting-started/safe-demo.md) for the same steps with their output.

### Read the decision

For benchmark runs, read the decision before acting:

- **`pass`, exit `0`:** the configured checks passed with the required evidence.
- **`fail`, exit `1`:** a configured check failed; inspect the cause.
- **`inconclusive`, exit `3`:** evidence is insufficient; read the blocking warnings.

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

The starter asks for exactly `ok` and has two response fixtures, `ok` (must
pass) and `not ok` (must fail), so `--contract-check` checks the validator
locally. Change both when you change the rule.

Microsoft Foundry has no starter, because every resource has its own URL: copy
[`foundry-mai-thinking-1.json`](https://github.com/feronovak/llm-preflight/blob/main/examples/foundry-mai-thinking-1.json)
and set `base_url` to your resource's
`/openai/v1` route (key in `FOUNDRY_API_KEY`). The `foundry` provider is not yet
live-smoked: it is tested with mocked fixtures only.

Amazon Bedrock has no starter either, because every Region has its own URL: copy
[`bedrock-amazon-ergo-1.0.json`](https://github.com/feronovak/llm-preflight/blob/main/examples/bedrock-amazon-ergo-1.0.json)
and set `base_url` to your Region's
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
To try it without a key, save a run of the mock `benchmark.json` from
[step 2](#2-now-a-mock-benchmark-run) in a new `demo/` directory and render it:

```bash
llm-preflight benchmark.json --output-dir demo --no-env-file
llm-preflight report demo/*.json --format markdown
```

The mock run exits `3` (`inconclusive`), as above. After a second run, name one
of the JSON paths instead of `demo/*.json`. The
[report gallery](https://github.com/feronovak/llm-preflight/tree/main/examples/reports)
shows a passing result, a contract failure and a gate blocked with `no_record`
(exit `1`). Its fixtures make no provider calls and cannot supply attested CI
evidence.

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
  replace a retired model, inspect pricing, review Git changes, discover
  candidate models with `--catalog`, and change a model safely:
  [common jobs](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/model-change.md#common-jobs)
  and [change a model safely](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/model-change.md#change-a-model-safely).

## New

### Upgrading from 2.34.1 to 3.0.0

This checkout contains the unreleased 3.0.0 build. To try it locally, run
`python3 -m pip install .` in a fresh virtual environment from the repository
root. The PyPI install below the introduction and CI examples still use the
published release.

1. Check scripts against the [removed commands and flags](https://github.com/feronovak/llm-preflight/blob/main/docs/reference/cli.md#removed-in-300).
   Replace `--profiles` with `--tests` and `--fail-fast` with `--stop-on any-fail`.
   Workflows that need canaries or catalog management can pin
   `llm-preflight==2.34.1` in a separate environment.
2. For configs with validation fixtures or tools, run
   `llm-preflight CONFIG --contract-check`. Then run
   `llm-preflight CONFIG --dry-run --json` on a local config without discovery.
   Review the request count, cost limits and validation changes. Regenerate
   approval receipts and CI records after reviewing the new plan. The
   `profiles` configuration key still works.
3. In CI, expect exit 2 for removed options and exit 3 for inconclusive
   evidence, including mock-only runs. Remove dependencies on the SVG card
   and the plan's `smoke_eligibility` field. Keep the published package pin
   until the new version is available and your upgrade checks pass.

Use `--audit-source . --to MODEL` or MCP `audit_source` with `to` to check
calls against a specific target with a behavior row. Review `max_tokens`
warnings when switching to a model that thinks by default. Records now
include the price source for each route. Use
`init --agent-instructions PATH --refresh` to update the managed block
without writing a config. The bundle adds pricing for
`kimi-k3.2-flash`, and MCP tools have display titles.

Approved live MCP runs now save evidence under `results/` and return
`result_path`. Mock runs stay local and write no file. With
`confirm_paid_run: true`, review custom hosts and key variable names before
starting the server with `--allow-host` or `--allow-key-env`. MCP reads key
files for credentials only. Configure proxies in the server environment.
See [where keys may go](https://github.com/feronovak/llm-preflight/blob/main/docs/automation/mcp.md#where-keys-may-go).
An interrupted paid run keeps finished samples. A crash may leave a
private `*.partial.jsonl` file. Treat it as sensitive, incomplete evidence.

See the [unreleased changes and known issues](https://github.com/feronovak/llm-preflight/blob/main/CHANGELOG.md#unreleased).

### Published version 2.34.1

Fixes to the call-site check of `--audit-source`, which reads the Anthropic
Messages calls in your Python files. The same results reach the MCP
`audit_source` and `migrate_plan` tools, `migrate` and the `retirement-pr` body.

- With `--ci --fail-on-call-sites`, some calls that break and passed before now
  exit 1: a setting read from a module-level constant, forced `tool_choice` with
  thinking `enabled`, and effort `xhigh` or `max` with `disabled` or
  `between_tools` thinking on the models that refuse it. Without that flag no
  exit code changes.
- A call whose model cannot be read is judged against the models the scan finds
  elsewhere, or by what every listed model shares, also in a file that does not
  import `anthropic` when the call passes `max_tokens`.
- A last assistant turn whose content is a value made at run time is `may_break`.
- Text output lists calls with a finding, at most ten, not only those that
  break. `--all` lists every call.
- A behaviour entry in your models data file takes `refused_with`, for a value
  the model refuses next to another argument (2.34.1 or later; 2.34.0 refuses
  the file).

Since 2.34.0 the MCP server's guidance also tells an agent to report the calls
that still break or need review, also when the retirement decision is `pass`.

See [calls that still break after a swap](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/retirements.md#calls-that-still-break-after-a-swap).
No model is new in this release.

See the [CHANGELOG](https://github.com/feronovak/llm-preflight/blob/main/CHANGELOG.md) for the full 2.34.1 entries, including
the known issues.

Everything else is on the [releases page](https://github.com/feronovak/llm-preflight/releases).

## Observed results on a support-routing contract

We ran **38 native model routes** through eight synthetic support-routing and
strict JSON cases each. **297 of 304 checks passed**: two outputs failed their
contract and five Kimi calls returned HTTP 429. **35 models passed all eight
checks.** These are observations for this workload as of 2026-12-22, not a
ranking of general intelligence or production approval.

<a href="https://github.com/feronovak/llm-preflight/blob/main/docs/guides/observed-model-comparison.md">
<picture>
<source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/feronovak/llm-preflight/main/docs/images/measured-models-2026-11-11-light.svg">
<img src="https://raw.githubusercontent.com/feronovak/llm-preflight/main/docs/images/measured-models-2026-11-11.svg" alt="38 models attempted on 8 checks: 35 passed 8/8, 2 passed 7/8, Kimi 3 responses and 5 rate limits" width="830">
</picture>
</a>

Each request used a 1,024-token output allowance and one attempt, with no
retries. Passed counts valid outputs out of API responses; API errors are
separate, so Kimi's 3/3 with 5 errors is an incomplete evaluation. Latency
averages API responses only. The known token-cost subtotal is **$0.16303969**
across 299 calls with usage; the total is unknown because the five error
responses supplied no usage. Routes and settings differ, so read the
[comparison guide](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/observed-model-comparison.md)
before comparing rows. It has the method and the failure analysis. Costs are
estimated at each model's price on its measurement day; Gemini 4 Argon and
Carbon were measured at 2.00 input and 10.00 output per million tokens, and the
bundled rate has been 4.00 and 20.00 since 2026-12-01, so the same tokens now
estimate $0.005456 for each.

<details>
<summary>The same 38 rows as a table</summary>

| Model | Route | Group | Contract passed | API errors | Latency | Run-day cost | Measured | Against 2026-10-29 |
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
| Claude Opus 5.6 | Anthropic | Passed 8/8 | 8/8 | 0 | 0.895s | $0.006000 | 2026-12-22 | — |
| Claude Opus 5.5 | Anthropic | Passed 8/8 | 8/8 | 0 | 1.497s | $0.005740 | 2026-10-29 | — |
| Claude Sonnet 5.6 | Anthropic | Passed 8/8 | 8/8 | 0 | 0.758s | $0.003460 | 2026-12-22 | — |
| Claude Sonnet 5.5 | Anthropic | Passed 8/8 | 8/8 | 0 | 1.421s | $0.002870 | 2026-10-29 | — |
| Claude Haiku 5.5 | Anthropic | Passed 8/8 | 8/8 | 0 | 1.758s | $0.000150 | 2026-10-29 | — |
| Gemini Helium | Gemini | Passed 8/8 | 8/8 | 0 | 1.377s | $0.003597 | 2026-12-19 | — |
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
| Mistral 5 Flash | Mistral | Passed 8/8 | 8/8 | 0 | 0.935s | $0.000449 | 2026-12-19 | — |
| Mistral 5 Nano | Mistral | Passed 8/8 | 8/8 | 0 | 0.596s | $0.000262 | 2026-12-19 | — |
| GLM 5.4 | Z.ai | Passed 8/8 | 8/8 | 0 | 1.170s | $0.001323 | 2026-12-08 | — |
| GLM 5.3 | Z.ai | Contract failures | 7/8 · 1 wrong queue | 0 | 1.511s | $0.001327 | 2026-11-18 | Same: invoice-request still fails |
| GLM 5.3 FlashX | Z.ai | Passed 8/8 | 8/8 | 0 | 1.067s | $0.000372 | 2026-11-18 | Improved: ticket-extraction now passes |
| GLM 5.3 Flash | Z.ai | Contract failures | 7/8 · 1 fenced JSON | 0 | 1.226s | $0.000162 | 2026-11-18 | Same: ticket-extraction still fenced JSON |
| Kimi K3.1 Pro | Moonshot/Kimi | Incomplete | 3/3 | 5 rate limits | 1.930s | $0.001778 known | 2026-11-18 | Same: the same five cases hit HTTP 429, again on a retry 10 minutes later |

"Against 2026-10-29" compares the four models measured again on 2026-11-18 with their earlier row; a dash means the row was not measured again.

</details>

The Grok 4.7 cost was computed without the reasoning tokens xAI reports
separately, so the real cost may be higher.

Your model is not here? Check it against your own contract:
[use the result in your own project](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/observed-model-comparison.md#use-the-result-in-your-own-project)
or start with the [first live run](#first-live-run).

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

**Automated checks.** [`retirement-pr`](https://github.com/feronovak/llm-preflight/blob/main/docs/guides/retirement-fix-pr.md)
replaces retiring model IDs with the provider-named replacement and writes a
pull request body, which names the calls that still break after the swaps; the Action's `mode: retirement-pr` opens the draft pull
request. It never merges.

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
| `audit_source` | Find literal model IDs in workspace files, report retirement and pricing verdicts, and name the calls that still break after a swap | no |
| `validate_config` | Validate a benchmark config locally | no |
| `dry_run_plan` | Return a redacted run and cost plan | no |
| `run_preflight` | Run a preflight; a live run needs your approval or `confirm_paid_run`, and saves its result in `results/` | **yes** |
| `diff_baseline` | Compare two saved result files | no |
| `verify` | Report a proof-of-preflight record's integrity and freshness | no |
| `gate` | Decide offline whether a fresh passing CI record covers the contract | no |
| `migrate_plan` | Report the provider-named replacement for each retired model and the calls to change with it | no |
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
The [coding-agent guide](https://github.com/feronovak/llm-preflight/blob/main/docs/automation/coding-agents.md#when-an-agent-should-run-it)
says when an agent should run these checks.

Release notes for every version are in the [changelog](https://github.com/feronovak/llm-preflight/blob/main/CHANGELOG.md).

See [Contributing](https://github.com/feronovak/llm-preflight/blob/main/CONTRIBUTING.md)
for development and documentation standards. Released under the
[MIT License](https://github.com/feronovak/llm-preflight/blob/main/LICENSE).
