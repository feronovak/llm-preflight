# Agent decision contract

**Last reviewed:** 2026-12-22

Every completed benchmark result includes an additive `decision` object. It is
the machine-readable boundary for agents: consume it from the JSON artifact or
the MCP `run_preflight` result, rather than parsing terminal output.
The terminal summary is not the decision object; agents must read JSON or MCP.

## Versioning

`decision.schema_version` is independent of the enclosing result
`schema_version`. This document defines `decision.schema_version: 1`. Consumers
must reject an unknown decision schema version rather than guess its meaning.

## Shape

```json
{
  "schema_version": 1,
  "state": "pass",
  "reason_code": "benchmark_passed",
  "reason": "All requested models passed with complete, uninterrupted evidence.",
  "safe_next_command": "llm-preflight CONFIG --doctor --json",
  "blocking_warnings": []
}
```

`state` is exactly one of:

- `pass` — every requested model passed its configured contract and no degraded
  evidence condition was found.
- `fail` — one or more requested models failed a request or configured output
  contract. A model or profile with no `requests` count, or 0, has failed.
  `fail` takes precedence over inconclusive evidence.
- `inconclusive` — no hard failure was observed, but evidence is degraded. Do
  not approve a change from an inconclusive result.

`reason_code` is `benchmark_passed`, `api_failure`, `contract_failure`,
`incompatible_catalog_type`, `degraded_evidence`, or `run_cancelled`, matching
the state. `run_cancelled` is a run that a signal stopped
([stopped runs](results.md#stopped-and-unsaved-runs)): it is `inconclusive`
also when a finished request failed.
`reason` is a concise explanation for a person. API failures and incompatible
catalogue types point to `--doctor --json`; a pure contract failure points to
`--dry-run --json` so the reviewed contract can be inspected without new
requests. When the source config path is known, `safe_next_command` quotes
that exact path; otherwise it uses the literal `CONFIG` placeholder. With a
known path, the `--dry-run` form also repeats the run's `--env`, `--smoke`,
`--migration-check`, `--prompt` and `--tests`, so it plans what ran. If one of
those names is masked, it is the `--doctor --json` form instead. With a known
path, both forms also repeat a file named with `--models-data`.

## Blocking warnings

`blocking_warnings` is an ordered array of complete human-readable strings.
Agents must report every entry verbatim before suggesting a paid run or model
approval. It may be attached to `fail` as well as `inconclusive`, and covers:

- a selected billable route with unknown or stale pricing;
- `cost_confidence` other than `complete` for a run with billable routes; or
- missing or invalid provider usage, unobserved retry usage, or unverified
  completeness in legacy schema-v1 artifacts without `cost_coverage`; or
- a mock-only run, which is useful for local validation but cannot provide
  live-provider evidence; or
- a result with no model in it, or with a `null` `valid_output_rate`.

An undated or custom hand-typed price is not on this list and does not block
unless `require_current_pricing` is true.

Final-attempt latency does not account for retry attempts. When their usage
was not retained, retries make cost evidence incomplete and prevent a billable
run from passing. Known final-response cost remains in the subtotal. A request
or contract failure still takes precedence and retains these warnings.

An `inconclusive` state is not a failed benchmark. It means the result cannot
support a safe decision until its warnings are resolved or explicitly reviewed.
Replay decisions are wall-clock dependent: rerunning a saved configuration
re-evaluates live pricing freshness and new provider behavior at replay time.

## Exit status

The normal benchmark command exits `0` only for `decision.state: "pass"`, `1`
for `fail`, and `3` for `inconclusive`. Invalid input remains `2`; cancellation
remains `130`. A run stopped by a signal saves its result and exits `130`
(Ctrl-C) or `143` (SIGTERM).

With `--ci --baseline`, a failed comparison exits `1` and leaves
`decision.state` as the run set it. The terminal line names both:
`Decision: pass; baseline comparison: fail (exit 1)`. A comparison that is not ok
only because the current run is `inconclusive` is not a failed one: the exit
code stays `3`.

`--diff --ci` follows the current result's decision too: `3` when it is
`inconclusive` and nothing else is wrong, `1` for a regression or `fail`. See
[baseline comparison JSON](results.md#baseline-comparison-json).

## Managed instruction block

The optional versioned `v1` instruction block emitted by `init` quotes this
contract. Its safe-next-command wording is: “Surface every
`blocking_warnings` entry verbatim, then run `llm-preflight CONFIG --doctor
--json` before paid work or approval.” The block adds guidance only; it never
grants paid-run approval.
