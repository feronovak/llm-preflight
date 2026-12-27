# Claude Code plugin

**Last reviewed:** 2026-12-22

The plugin runs two local checks when a Claude Code turn ends: the
[change plan](../reference/cli.md) and, when your config declares validation
fixtures or tools, the contract check. It sends no provider request, writes no
approval receipt and approves nothing. It also ships the same safe-preflight
skill as the Codex plugin.

## Install

Requirements:

- the `llm-preflight` command on `PATH` (`pip install llm-preflight` or
  `uv tool install llm-preflight`)
- `python3` on `PATH`, which runs the hook script
- a benchmark config in the project, by default `benchmark.json`
  (`llm-preflight init benchmark.json` creates one)

```bash
claude plugin marketplace add feronovak/llm-preflight
claude plugin install llm-preflight@llm-preflight
```

The plugin option `config` names the config file, relative to the project
directory. Without that file the hook prints nothing and gives no verdict.

## What happens when a turn ends

The `Stop` hook runs, in the project directory:

```bash
llm-preflight benchmark.json --change-plan=HEAD --json --no-env-file
llm-preflight benchmark.json --contract-check --json --no-env-file
```

The second command runs only when the change plan reports a signal or is
incomplete, and recommends the contract check. The scope is the work tree
against `HEAD`, including staged and untracked files.

| Result | What you see |
|---|---|
| No changed file touches a model ID, a model built at run time or skipped, a prompt, schema or tool definition | nothing |
| A signal, with the contract check passing or not declared | a warning to you with the signals and the recommended no-spend commands |
| The contract check fails | the turn is blocked once, and Claude reads the failing fixtures |
| A check cannot run or cannot be read | a warning that starts `llm-preflight hook: inconclusive:` |

A block asks Claude to treat the failure as evidence, keep validators and
fixtures as strict as they are, fix the integration or report the failure, and
start no paid run. The hook does not block while Claude is already continuing
from a stop hook; it warns you instead.

An inconclusive result is never a pass and never blocks: the command is not on
`PATH`, it exits with an error, it takes longer than 25 seconds, its output is
not a JSON report, or a changed file cannot be read.

The warning names a model only when the bundled tables hold it. For any other
model ID it says `an unknown model ID at <path>:<line>`. A plugin from before
2.32.6 with a newer CLI says `model ID None` there; update the plugin.

For a model built at run time, or a model value the scan skipped, the warning
gives only the path and line. An older plugin with a newer CLI says
`None in <path>` there; update the plugin. Another value on the same line is
not a new result.

## Repeated results

A session hears about one result once. The hook keeps a digest of each reported
result for the last 100 sessions in `stop-hook-state.json` in the plugin's data
directory. If that file cannot be written, the hook reports on every turn.

For a model ID the bundled tables do not hold, the digest also covers a hash of
its source line, so another unknown ID on the same line is a new result. The
line itself is not stored or printed. A deleted or staged-only copy of a file,
and a line that cannot be read, add no hash. Nor does a file whose path looks like
a credential, such as `sk-learn/app.py`: the change plan shows that path as
`[REDACTED]`, so the hook cannot open it, and another unknown ID on the same line
is not a new result.

## Limits

- The checks see uncommitted changes only. A change committed during the turn is
  not in scope.
- The signals are static. Where the scan counts a model built at run time, the
  warning gives its place and does not identify the model. Some forms give no
  such signal: a variable or mapping key set from a function call, such as
  `model = choose_model(tier)`, from a concatenation or from a Python
  environment read without a default, and a model chosen by a JavaScript or
  TypeScript call.
- A passing contract check tests the validator against your fixtures. It does
  not execute your application or prove how a live model behaves.
- The hook is for Claude Code. The Codex plugin has the skill only.
