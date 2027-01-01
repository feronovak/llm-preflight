# MCP server for coding agents

**Last reviewed:** 2026-12-22

Connect a coding agent to an existing project contract, validate it without
provider access, then review a bounded plan. The local stdio server exposes
structured results without granting arbitrary shell execution. A live run
requires explicit confirmation; keep client-side tool approval enabled.

Missing usage remains unavailable cost. A passing contract with incomplete
cost can be inconclusive; read the decision and coverage fields. Supported
output-schema constraints are enforced recursively, and strict price evidence
uses its review date. Local image inputs are checked without credentials;
pre-run image cost stays unavailable and image generation is outside this workflow.

## Configure a workspace

Configure your MCP client to start the installed command with the repository
that contains the benchmark configuration:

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

The server accepts only workspace-relative paths. It supports the standard MCP
initialization flow used by current coding agents (protocol version
`2025-06-18`) as well as its existing `2026-07-28` discovery flow.

### Run with uv without a separate installation

If your client can run [uv](https://docs.astral.sh/uv/guides/tools/#commands-with-different-package-names),
select the MCP executable explicitly from the published package:

```json
{
  "mcpServers": {
    "llm-preflight": {
      "command": "uvx",
      "args": [
        "--from", "llm-preflight==2.34.1",
        "llm-preflight-mcp",
        "--workspace", "/absolute/path/to/repository"
      ]
    }
  }
}
```

Replace the workspace path with the repository the server may read; a live paid
run also writes its result to `results/` inside it. The PyPI
package and MCP executable have different names, so this form selects the
executable explicitly. The same server also starts as
`uvx llm-preflight==VERSION mcp --workspace /absolute/path/to/repository` with a
release that includes the `mcp` subcommand, which is the command a registry-driven client derives from `server.json`. Keep the
workspace argument and client-side tool approval enabled.

`validate_config` returns the configuration `name` as a string, or `null` when
it is not set, with secrets redacted. A `name` of another type is refused.

For `2026-07-28` requests, `server/discover`, `tools/list`, `resources/list`
and `resources/read` return `resultType: "complete"`, `ttlMs: 0` and
`cacheScope: "private"`. This follows the protocol's conservative cache policy:
results are immediately stale and never shared across authorization contexts.
The required fields let Claude Code and other strict clients validate the
responses. Standard `2025-06-18` list/read responses retain their legacy shape.
See the [MCP cache-field migration guide](https://ts.sdk.modelcontextprotocol.io/v2/migration/support-2026-07-28#cache-fields-and-cache-hints).

## Try a local planning request

In a new directory, run `llm-preflight init` to create the default mock config,
then use that directory as the server workspace. After the client initializes
the MCP connection, call:

```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "method": "tools/call",
  "params": {
    "name": "dry_run_plan",
    "arguments": {"config": "benchmark.json"}
  }
}
```

The response's `result.structuredContent` includes these fields (an excerpt):

```json
{
  "ok": true,
  "tests": ["config prompt"],
  "requests": 1,
  "possible_requests": 2,
  "budget_limits": {"max_requests": null, "max_estimated_cost_usd": null, "violations": []}
}
```

This built a plan without reading credentials or calling a provider. `ok`
means the plan was produced and breaks no limit in `budget_limits.violations`
(a request or cost cap, or incomplete pricing under `require_current_pricing`);
it does not mean a model passed. To exercise the mock,
call `run_preflight` with the same config and inspect its structured decision:
its local test passes, but `decision.state` remains `inconclusive` because no
live provider was tested.

## Start in a repository with no benchmark config

`audit_source` is the zero-config first step. Its `call_sites` and
`call_summary` say [which SDK calls still break after the swap](../guides/retirements.md#calls-that-still-break-after-a-swap);
`call_sites` is cut to the 25 worst, counted in `omitted.call_sites`. Pass `to`
with a model ID to judge every checked call of its provider against that model,
as the CLI `--to` does; a model without a behaviour row is a tool error that
lists the choices, and for a retired or retiring one each `target_reason` gives
its status and date and no call is `ok` or `swap_only`. It returns the object of
`llm-preflight --audit-source PATH --json`, with secret-like strings redacted
as in every MCP tool result, so a path segment such as `sk-demo` reads
`[REDACTED]`. The CLI masks such a path too; MCP also masks a locale name such
as `sk-SK`, which the CLI keeps. The object holds the literal model IDs in the workspace's
source files (`model` is `null` for one the bundled tables do not hold) with a
pricing status and a retirement verdict (capped, see
below), plus the
`decision`, `next_commands`, and how the files were selected. Its optional
`path` is workspace-relative and defaults to the workspace root; like every
other path argument, it must resolve (after symlinks) inside the workspace.
It needs no config, loads no credentials, and makes no provider request; in a
Git work tree it lists files through the same hardened Git call as the CLI,
which disables repository-configured hooks, filters, and transports. Report
`retirement_snapshot.valid_until`, the last day before the oldest bundled row
turns stale.

```json
{"jsonrpc": "2.0", "id": 2, "method": "tools/call",
 "params": {"name": "audit_source", "arguments": {"path": "src"}}}
```

For `2026-07-28` requests every tool result has one text block, a one-line
summary or the error, and the JSON is only in `structuredContent`. Older
clients get the serialized JSON as a text block too, after the summary if the
tool has one in the CLI. The protocol recommends repeating the JSON; this
server does not for `2026-07-28` clients, so a result is sent once.

For this tool the text leads with the decision, as the CLI's first line does:

```text
Decision: fail — 1 file audited; 2 model references: 1 retired, 0 retiring or stale, 1 unknown. Oldest bundled row reviewed 2026-12-15, 11 days ago.
```

The object in `structuredContent` is capped: `references`, `findings` and `call_sites` each list at most the first 25 entries,
when more than 25, sorted by status (`retired`, `retiring`, `stale`, `alias_unmapped`, `unknown`,
`active`) and by file and line within a status. `decision`, `next_commands`,
`files_scanned` and `retirement_snapshot` always cover the full audit. Three keys
say what was cut: `limit` (25, or `null` with `all`), `omitted` (`references`,
`findings`, `unresolved` and `call_sites` left out; `unresolved` is cut to 25 too) and `counts` (`references`, `findings` and
`by_status` over the full audit; `by_status` counts references, not models).
Pass `"all": true` to get every reference and finding, in the order of the CLI
`--json`; then `structuredContent` holds the
complete object. `all` must be a boolean. Report
the `decision`: `fail` means a referenced model is retired, `inconclusive`
means one is retiring, its snapshot row is stale, it is an alias without a safe mapping to one snapshot row (`alias_unmapped`, with `alias_candidates`), a selected file could not be read, a folder could not be listed, or no file was read, `pass`
means every referenced model the snapshot lists is active, and `none` means
no reference is in the retirement snapshot, or more references have no snapshot
row than have a verdict (and none fails or is inconclusive), which is not a
pass. It covers
only literal model IDs; a model chosen at run time needs review and is counted
in `coverage.runtime_built`. Report `coverage.unknown`, `runtime_built` and
`skipped` with the decision: those models got no verdict, so a `pass` says
nothing about them. A Bedrock model ID gets no verdict.
A model the bundled tables do not hold has `model: null` in `references` and
`findings`; its `path` and `line` say where it is. See
[which model names are printed](../guides/retirements.md#which-model-names-are-printed).
`ok` is `true` only when `decision` is `pass`. See
[source audit JSON](../reference/results.md#source-audit-json) for each field.

Verdicts can come from the workspace's models data file
(`.llm-preflight/models.json`), which replaces bundled rows and which anyone who
can write to the workspace can change, you included. When `models_data` is not
null, report it and pass `all: true` to `audit_source`, so no replaced row is cut
from the list. Report every model whose `bundled_status` is `retired` or
`retiring`, even when the decision is `pass`: the bundled snapshot says so and
the file replaced that. Report also every model with `data_source: "overlay"`
and no `bundled_status`: the bundle has no verdict to compare the file with.
Report also every call with `bundled`: the bundled data alone says it still
breaks and the file cleared that.

## Start with a project contract

`validate_config`, `dry_run_plan`, `run_preflight`, `migrate_plan` and `gate`
read an existing benchmark config; they do not create a
project contract. `draft_contract` drafts one from the application's Python
models or a JSON Schema file for a person to review; it writes no file. Use the [project integration guide](../getting-started/project-integration.md)
to adapt one representative request, the application's response rule, accepted
and rejected fixtures, an existing env-file reference, and request bounds.
Run `llm-preflight benchmark.json --contract-check` to test those fixtures
locally without loading credentials or contacting a provider. Then give the
MCP server the workspace and pass the config's workspace-relative path to
`validate_config` and `dry_run_plan`.

`run_preflight` returns a structured decision. To export a saved result as
offline HTML or Markdown, use the CLI's `llm-preflight report` command; to
add a pull-request check, use the [CI guide](ci.md). Report export and CI setup
are not MCP tools.

## Check proof of preflight

`verify` and `gate` read records that CI attested and that the workflow
downloaded into the workspace; they never fetch artifacts, load credentials
or contact a provider, and `attest` stays a CI step. `verify` takes a
workspace-relative `record` and an optional `max_age_days` (1 to 3650,
default 30). `gate` takes `records` (one or more workspace-relative files or
directories), an optional `config` (default `benchmark.json`),
`max_age_days`, the selection CI runs (`prompt`, `tests`, `environment`,
`migration_check` and `smoke`, with the same exclusions as the CLI flags; a
`tests` value that names no test, or an empty `prompt` or `environment`, is a
tool error with no decision) and
the `repository` (OWNER/NAME) the workspace belongs to. Without `repository`
or `GITHUB_REPOSITORY` in the server's environment, or when the two name
different repositories, the gate is undecided (`repository_unknown`): a
record from another repository can carry the same fingerprints. Every path,
and every record file found under a directory, must resolve inside the
workspace; a record file linked from outside makes the gate undecided. So does
a link found under a directory that is not to a file and leads out of the
directories in `records`, broken or not; the gate never follows it. A target
outside the workspace cannot be added to `records`, so copy its records in and
remove the link. A link to a file the gate may not reach makes the gate
undecided too. So does a folder that can be listed but not entered, when the
system refuses to describe an entry in it that is not a record file.
`verify` also compares the subject files a record names, and one linked
from outside counts as absent; the gate never reads them. A record string
that is not valid Unicode text, such as a lone surrogate, reaches the result
as its backslash escape, so every message is strict UTF-8 JSON.

Each returns the same object as `llm-preflight verify --json` or
`llm-preflight gate --json` for the same absolute paths, with secret-like
strings redacted, and leads its text content with the CLI's first line:

```text
Gate: blocked — no fresh passing preflight for this contract.
```

Report the gate's `decision`, `why` and each `next` step. A gate `pass` is
not approval: it shows that a fresh passing CI record matches this contract
under this selection, never that a model, a budget, a merge or paid work is
approved. A blocked or undecided gate is a normal result, not a tool error;
`isError` is reserved for arguments the tool cannot use, such as a path
outside the workspace or, for `verify`, a record that is not JSON; `gate`
reports such a record as `record_error`.

Tool errors name files relative to the workspace root, and the root itself
reads `.`; success results keep their absolute paths. A config file that is
not JSON returns `config <path>: not valid JSON: <decoder message> (line L
column C)`, with no position when the file is not UTF-8 text; a `prompt_file`
that is not UTF-8 text is named as `prompts[i].prompt_file`. A line the server cannot parse, or that
is not UTF-8, gets JSON-RPC error `-32700`; a JSON array (batching is not
supported), any other non-object message and a message with an `id` but no
string `method` get `-32600`. A wrong argument value, such as an empty path or
`max_age_days: 0`, is a tool error (`isError: true`) that names the argument.
A missing or undeclared argument is a tool error that names it and lists the
accepted ones, such as `unknown argument: output; validate_config accepts:
config`. A missing config or `verify` record reads `nope.json: No such file or
directory`. An unknown tool, or `arguments` that is not an object, is JSON-RPC error `-32602`.

For a live run, a benchmark's relative `env_file` reference is
accepted only when its resolved path remains within that workspace. An explicit
MCP `env_file` argument has the same boundary. The server never returns a key
or env-file contents.

## Registry discovery

[`server.json`](../../server.json) is the versioned manifest for the official
MCP Registry. It identifies the public PyPI package and its local stdio
transport, including a required `--workspace` filepath argument; the registry
stores metadata, not the server artifact. The manifest is published only after
the matching package version is available on PyPI.

The manifest passes the fixed argument `mcp` before the required `--workspace`
value, so a client that builds its command from the registry runs
`uvx llm-preflight==VERSION mcp --workspace PATH`. `llm-preflight mcp` with
`--workspace` starts the same server as `llm-preflight-mcp`, with the same
arguments and exit codes, except that `--version` keeps the benchmark CLI's
behaviour. `mcp --help` and `mcp -h` print the MCP server's usage; otherwise,
without `--workspace`, `mcp` is read as a config path.
A test builds that command from `server.json` and drives the handshake. The
installed MCP command and explicit uv configuration above work too. Registry
entries are immutable: an entry published before the `mcp` subcommand keeps the
older command, which starts the benchmark CLI.

The repository also includes a small Codex plugin at
`plugins/llm-preflight/`. Its skill teaches the no-spend workflow but
deliberately does not bundle an MCP command: choosing the workspace remains an
explicit, project-local setup decision.
For Claude Code, the same folder is a
[Claude Code plugin](claude-code-plugin.md) that also runs the no-spend checks
when a turn ends.

On both protocol paths, `tools/list` returns a title and client-visible safety
hints for every tool, a description for every input and a JSON output schema for
its structured result. An output schema names the top-level fields,
except `run_preflight`, which names only `result_path`, `models` and `decision`,
and requires none: a tool error holds `error`, and after a failed save the
result too. The
[results reference](../reference/results.md) lists the rest and describes the
nested fields of
`audit_source`, `dry_run_plan`, `run_preflight`, `diff_baseline`, `verify` and
`gate`; for `migrate_plan` see the
[migrate report](../guides/retirements.md#migrate-report), and for
`draft_contract` the [draft-contract guide](../guides/draft-contract.md).
`audit_source`, `validate_config`, `dry_run_plan`, `diff_baseline`,
`verify`, `gate`, `migrate_plan` and `draft_contract` are read-only and closed to the external world;
`audit_source`, `verify`, `gate` and `draft_contract` are also marked idempotent.
`run_preflight` is marked as external-world capable, destructive and not
idempotent: a confirmed live run spends money that cannot be undone, and a repeat
spends it again. It does not overwrite or delete files. Hints describe a tool and
not one call, so they apply to mock runs too. They do not replace
`confirm_paid_run` or elicitation.

## Connect common coding agents

Install the package in an environment whose `llm-preflight-mcp` command the
agent can run, then choose the matching local MCP setup below. Keep the
workspace path absolute. The server reads only paths below it.
Restart the server after you upgrade the package: a running server loads tool
code on first use, so it can otherwise mix the old and new versions.

### Codex

The [official MCP setup](https://learn.chatgpt.com/docs/extend/mcp?surface=cli)
and [configuration reference](https://learn.chatgpt.com/docs/config-file/config-reference)
describe the CLI, project config and approval settings.

From the repository you want to validate:

```bash
codex mcp add llm-preflight -- llm-preflight-mcp --workspace "$PWD"
codex mcp list
```

This configures the Codex CLI. The IDE extension also accepts a local stdio
command through its MCP servers settings. To make the CLI setup project-scoped,
add this to `.codex/config.toml` in a trusted repository:

```toml
[mcp_servers.llm-preflight]
command = "llm-preflight-mcp"
args = ["--workspace", "/absolute/path/to/repository"]
default_tools_approval_mode = "prompt"
```

The official Codex MCP configuration supports the `prompt` approval mode. Keep
that mode: the server’s read-only hints can streamline no-spend tools, while a
live preflight remains visible for review.

### Claude Code

See the [official MCP guide](https://code.claude.com/docs/en/mcp) for scope
and project approval behavior.

From the repository you want to validate, add a project-scoped server:

```bash
claude mcp add llm-preflight --scope project -- \
  llm-preflight-mcp --workspace "$PWD"
claude mcp list
```

Claude Code records project-scoped servers in `.mcp.json`; review the resulting
configuration before committing it. Use `--scope user` instead when the same
server should be available across projects.

### Cursor

See the [official MCP guide](https://cursor.com/docs/mcp) for configuration
locations and client controls.

Create `.cursor/mcp.json` in the repository (or `~/.cursor/mcp.json` for a
personal global installation):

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

Restart Cursor, enable the server in the MCP tools list, and ask the agent to
use `validate_config` or `dry_run_plan` by name. Leave tool approval enabled.

## Clean-install verification

The TestPyPI validation workflow installs the exact published package in a new
virtual environment, starts `llm-preflight-mcp`, and verifies `initialize` plus
the safe-workflow resource without credentials or provider traffic. The three
client setups above all invoke that same local stdio command; client UI setup
remains a user-controlled workspace decision.

## Available tools

The server exposes nine tools.

For `validate_config`, `dry_run_plan` and `migrate_plan`, use an explicit
`models` list and omit `discovery`. A nonempty `discovery` list causes a tool
error even when the config also lists models. An incompatible provider and
adapter, such as `openai` with `anthropic_messages`, also causes a tool error.
In both cases the reply sets `isError: true` and the structured result contains
only `error`. Fix the config before looking for per-model `checks` from
`validate_config`.

| Tool | What it does | Provider access |
|---|---|---|
| `audit_source` | Audits literal model IDs under an optional workspace-relative `path` (default: the workspace) and returns the CLI `--audit-source --json` object with secret-like strings redacted, the decision as the first text line, `references`, `findings` and `call_sites` each cut to the 25 most severe and `unresolved` to 25 when longer than 25; `all: true` returns every one; an optional `to` model ID judges every checked call of its provider against that model. See [Start in a repository with no benchmark config](#start-in-a-repository-with-no-benchmark-config). Needs no benchmark config. | Never contacts a provider or loads credentials. |
| `validate_config` | Validates one benchmark configuration's structure and runs the same native request checks as the CLI `--doctor`. It returns `ok: false` and a `checks` entry (`ok`, `model`, `message`) for each model whose planned request a native check refuses, such as `claude-opus-4-5-20251101` with `inference_geo`, or for an unsupported provider name, which `dry_run_plan` returns as a tool error (a model with `adapter: openai_responses` may use any name). The same holds for a model with no `base_url` whose provider has no default one, or with an [unusable `base_url`](../reference/configuration-schema.md#unusable-base_url). A profile selection or request plan error (such as an unknown `profiles` name) is also reported in `checks`, as `--doctor` reports it; `checks` is empty when `ok` is true. An incompatible adapter or nonempty `discovery` list raises a tool error before these checks. A `warmups`, `repetitions` or `suite_repetitions` that is negative, `null` or not a number is a tool error that names the field. Like `--doctor`, it does not evaluate `validation_fixtures`; prove them with the CLI `--contract-check`. `run_preflight` refuses a config whose fixtures fail. | Never contacts a provider or loads credentials. |
| `dry_run_plan` | A nonempty `discovery` list or incompatible adapter raises a tool error. Otherwise returns the same plan as the CLI `--dry-run --json` (models, tests, redacted request, cost plan, `models[].base_url` masked to scheme and host[:port] with any path, query or userinfo shown as `/[REDACTED]` and an exact public provider route kept (a base URL that is not http(s) with a plain host prints as `[REDACTED]`), `retirements`, `configuration_warnings`, `pricing_warnings` including `owner_price_ignored` for an owner price the snapshot replaced, `unknown_cost_reason` when the cost is unknown for a known cause, `test_breakdown[].prompt_sha256` and `validation_sha256` for a [config prompt](../reference/results.md#dry-run-plan-fields), digests only, and `test_breakdown[].request_sha256` for a selected custom prompt with [its own request settings](../reference/results.md#dry-run-plan-fields)) plus `ok`, `pricing_ledger`, and `pricing_fingerprint`. A model with no `base_url` whose provider has no default one is a tool error, and so is one with an [unusable `base_url`](../reference/configuration-schema.md#unusable-base_url), and a config in which a prompt or selected test would get no measured request (`repetitions` or `suite_repetitions` of `0`), as `run_preflight` refuses it. A config with `prompts` but no `prompt` and no `profiles` is a tool error (`select a custom prompt before running the benchmark`): no tool takes a prompt name, so set `profiles` to the prompts to run. | Never contacts a provider or loads credentials. |
| `run_preflight` | Runs the configured benchmark. An unsupported provider name in any model is a tool error and no request is sent (a model with `adapter: openai_responses` may use any name). So is a model with no `base_url` whose provider has no default one, or with an [unusable `base_url`](../reference/configuration-schema.md#unusable-base_url). A run in which the prompt or a selected test would get no measured request ([`repetitions`, `suite_repetitions`](../reference/configuration-schema.md)) is a tool error before any request or approval question. The result masks each `base_url` as `--dry-run --json` does. A live run is saved in the workspace and `result_path` names the file. | A live-provider run requires explicit paid-run confirmation. |
| `diff_baseline` | Compares two saved result artifacts. `ok` is `false` if either the baseline or the current run was stopped (`cancelled`), a regression occurred, no model appears in both results, or the current decision is `fail` or `inconclusive`. See `warnings` for the reasons. A `nothing was compared` warning says that no model is in both results. A non-finite number in a compared field is a tool error. | Never contacts a provider. |
| `verify` | Reports a record's integrity and freshness separately and returns the CLI `verify --json` object, with its first text line. | Never contacts a provider or loads credentials. |
| `gate` | Decides whether the workspace has a fresh passing CI record for its contract under the given selection and returns the CLI `gate --json` object, with its first text line. A gate `pass` is not approval. | Never contacts a provider or loads credentials. |
| `migrate_plan` | Takes `config` and returns the CLI `migrate --json` report: the provider-named replacement for each retired or retiring model, an inline redacted `candidate_config` (`path: null`; the whole object is `null` when there is nothing safe to write), `smoke: null` and `approval.state: missing`, with the decision as the first text line. `call_sites` lists the workspace's Anthropic Messages calls in Python that use a replaced model, worst first and at most 25 (a warning counts the rest), and `call_sites_scan` names the path and files read. Other SDKs and languages are not checked: references to a replaced model that no listed call covers, and calls whose model cannot be read, are only counted in `warnings`. Writes no file and runs no smoke. A nonempty `discovery` list or incompatible adapter raises a tool error. The candidate is inline only and `next_steps` uses CLI wording (`--output PATH`), which this tool has no argument for: save `candidate_config.config` as a workspace file beside the source config, then run `validate_config`, `dry_run_plan` and, after explicit approval, `run_preflight` ([how a paid run is approved](#discover-the-safe-workflow)). | Never contacts a provider or loads credentials. |
| `draft_contract` | Takes a workspace-relative `path`, an optional `target` (`FILE` or `FILE:NAME` relative to `path`, or a JSON Schema file relative to `path`) and an optional workspace-relative `responses` (a file or folder of recorded responses, added as pass fixtures) and returns the CLI `draft-contract --json` report: the Python model it drafted a contract for, every inferred rule with its `file:line`, what was `not_inferred`, the fixtures and the draft `config` inline, with the target as the first text line. It reads the project's `.py` and `.json` files statically (and the `responses` files, of any suffix) and never imports or runs them, writes no file (`written` is `null`, `next_commands` is empty) and reports `ok: false` with the candidates when no single model is found. Property names such as `password` are kept as written; only text values are redacted, and a draft whose `config` holds a value that looks like a secret returns an error naming its path instead of an altered draft. `review_required` is always `true`: save `config` as a workspace file yourself, have a person review it, then run `validate_config`. | Never contacts a provider or loads credentials. |

`audit_source`, `validate_config`, `dry_run_plan`, `migrate_plan` and
`run_preflight` read the workspace's `.llm-preflight/models.json`
([your own model rows](../reference/configuration.md#your-own-model-rows)). No
tool accepts a path for it, but an agent that can write files in the workspace
can create or change that file.
`verify` and `gate` ignore it.

In 3.0.0 no tool makes a [change plan](change-plans.md). Run
`llm-preflight CONFIG --change-plan` on the command line.

## Discover the safe workflow

Clients that support MCP resources can read
`llm-preflight://guides/safe-workflow`. It is a short, static checklist:
run `audit_source` when there is no config (with `to` to check a planned model swap), validate, inspect the dry-run plan, stop for explicit user approval, then use
`run_preflight`: a client with `elicitation` calls it without
`confirm_paid_run` and the server asks the user; other clients set
`confirm_paid_run: true` once the user approved. It also says how to
use `verify` and `gate`, and that a gate `pass` is not approval. Reading this
resource never accesses the workspace, loads credentials, or contacts a
provider.

After a live run, report the saved `result_path` when present. A mock run
writes no file. For `verify` and `gate`, report each recorded route's
`price_source` when available. Treat a null source as unknown.

`run_preflight` can run a mock benchmark without credentials; it writes no
file. It checks the same budget limits as the plan. A request cap breach
or a cost cap that cannot be enforced returns a tool error before the
first mock request. A live run needs approval in one of two ways:

- **The server asks.** A `2026-07-28` client that declares `elicitation` and
  calls without `confirm_paid_run` gets `resultType: "input_required"`. The
  question names the models, the most requests the run can send (retries
  included) and the maximum estimated cost, or `unknown`. The client repeats
  the call with `requestState` and `inputResponses.paid_run` set to
  `{"action": "accept", "content": {"confirm": true}}`. One answer starts at
  most one run. The server asks again when 15 minutes have passed, when the
  config, env-file path, models or maximum cost changed, and after a restart.
  Any other answer sends no model request and is a tool error; with
  `discovery`, the question itself has already sent catalog requests with the
  provider key, so a `discovery` source needs the
  [server's start flags](#where-keys-may-go) for another host or key variable.
  A model gets the question anyway, which names its masked host when it is not
  its provider's own and the variable its `api_key_env` names when that is not
  the provider's default. A config that a run would refuse for its validation
  fixtures or a missing prompt selection is refused without a question, and so
  is one for which no model is found or a model is not a text model.
- **`confirm_paid_run: true`.** It starts the run without a question, so both
  models and `discovery` sources are held to
  [where keys may go](#where-keys-may-go). On
  standard `2025-06-18` clients it is the only way. It is an
  agent-supplied boolean, not proof of user approval. Keep client-side tool
  approval enabled and require an explicit user instruction in the agent's
  operating rules.

A live run reads the config-adjacent `.env.production` or an explicit
workspace-relative environment file, and both resolved paths must remain
inside the workspace (including after symlink resolution). With the server's
own question, the file is also read before the question, because listing a
config's `discovery` models needs the provider key. It is not read, and nothing
is sent, when the run is refused for [where keys may go](#where-keys-may-go). Keys already supplied to
the MCP client process remain available. Mock runs, and standard-protocol
calls without `confirm_paid_run`, do not load environment files.

The server reads that file only to look up keys. None of its values enter the
process environment, so other names in it have no effect. A proxy or
certificate variable (`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, `NO_PROXY`,
`SSL_CERT_FILE`, `SSL_CERT_DIR`, all six in any letter case) refuses the run
before anything is sent, unless the server's process already sets that exact
name; then the server's value applies. The reply names the variables, never their values.
To use a proxy or certificate, set it in the MCP server's own environment.

### Where keys may go

A config in the workspace picks each `base_url` and `api_key_env`, so the server
does not take them on trust. With `confirm_paid_run: true` every model and
`discovery` source, and before the server's own question every `discovery`
source, must use:

- **The provider's own host.** For Bedrock that is an exact
  `https://bedrock-runtime.<region>.amazonaws.com/openai/v1` route. Foundry and
  `openai_compatible` have no host of their own. Another provider's host, or a
  regional host that is not the default (such as Qwen's in China), is not its
  own.
- **The provider's default key variable**, or none (`api_key_env` absent, `null`
  or empty). `openai_compatible` has no default variable.

Otherwise the reply is a tool error that names each masked host and variable,
nothing is sent and the env file is not read. Only the person who starts the
server can allow more, with two repeatable flags in the server's `args`:

```json
"args": ["--workspace", "/absolute/path/to/repository",
         "--allow-host", "llm.example.com",
         "--allow-key-env", "TEAM_OPENAI_KEY"]
```

`--allow-host` takes an exact host name, without scheme, port or path.
`--allow-key-env` takes a variable name. An allowed host or variable counts for
every provider and config the server runs, so an allowed host can receive any
provider's default key. No tool argument or config can add to either list.

A live run's result is saved to `results/` in the workspace, in the same
files a command-line run writes, and `result_path` in the reply names the JSON
file relative to the workspace; pass it to `diff_baseline`. `results/` must
resolve inside the workspace and no other run may be using it. If the result
cannot be saved, the reply is a tool error that still holds the result in
`structuredContent`, and its text says so.

To cancel a running paid run, stop the server with Ctrl-C (`SIGINT`) or
`SIGTERM`. The server handles one message at a time, so it does not read
`notifications/cancelled` while a run is in progress, and closing its input
does not stop the run. On the first signal it sends no further request, waits
up to 5 seconds for open ones, saves what finished to `results/`, names the
file on standard error and exits 130 or 143; see
[stopped runs](../reference/results.md#stopped-and-unsaved-runs). A second
signal exits at once and leaves the `*.partial.jsonl` file. If the stopped
result cannot be saved, the server first sends the tool error that holds it,
then exits with the same code.

For a completed run, `run_preflight` returns the same `decision` object as the
saved JSON artifact. Agents must consume that structured object instead of
parsing terminal text. A `decision.state` of `inconclusive` requires reporting
each `blocking_warnings` entry verbatim before proposing paid work or approval.
See [Agent decision contract](../reference/decision.md).

## Safe agent workflow

In a repository with no benchmark config, ask the agent to run `audit_source`
first and report its `decision`. When `omitted` is not zero, either call it
again with `"all": true` before listing retired or retiring models, or report the
totals from `counts` and say the list is cut.

1. Select an existing benchmark that reflects the application's deployed
   prompt and response contract. Prove its fixtures with `--contract-check`.
2. Ask the agent to run `validate_config` after an LLM-related change. It checks structure and runs the native request checks `--doctor` runs; report `checks` when `ok` is false.
3. Ask it to run `dry_run_plan` and report models, request count, estimated
   cost, every `configuration_warnings` entry, and the `retirements`
   decision: `fail` means a selected model is retired, `inconclusive` means one is retiring, its snapshot row is stale, or it is an `alias_unmapped`. The tool's `ok` stays `true` for a
   retired model; it only says the plan breaks no limit, so read
   `retirements.decision` instead. `ok: false` means a limit is broken: report
   `budget_limits.violations`. Report `retirements.snapshot.valid_until` with
   it: after that day the selected models' snapshot rows are stale and the
   decision turns `inconclusive`; it is absent when no selected model has a
   non-retired row. Report `pricing_warnings` too, including `owner_price_ignored`: an owner price the bundled snapshot replaced, so the cost figure is not the owner's.
4. Review the plan and explicitly authorize a paid run only after the intended
   smoke cohort is eligible and bounded.
5. Use `run_preflight`, then retain the returned evidence or compare it with a
   reviewed baseline using `diff_baseline`.

An agent must not infer model IDs, weaken the application contract, approve a
model, increase a budget, or turn a paid run into an implicit action. See
[Coding agents](coding-agents.md) for the corresponding CLI workflow and
[CI and JSON output](ci.md) for baseline gates.

## Native providers in 2.23.0

Release 2.23.0 adds native model routes and reviewed prices;
[native provider checks](../guides/native-providers.md) lists coverage and
settings. Contract, pricing and plan tools use the same validation as the CLI.
Report missing usage/prices, retirement unknowns and every blocking warning.
Discovery membership and successful fixtures do not establish a live result,
account access, tool execution or permission to spend. Read-only MCP tools use
configured models and do not resolve provider discovery. Use package 2.23.0
or newer for these additions.
