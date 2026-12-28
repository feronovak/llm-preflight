# Reviewable reports

**Last reviewed:** 2026-12-22

With the installed CLI, render an existing result without repeating the
benchmark or contacting a provider. Replace `results/run.json` with the actual
JSON path printed by your run:

```bash
llm-preflight report results/run.json --output report.html
```

The standalone HTML opens offline. From **2.22.2**, the terminal and
automatically saved `.md`/`.summary.md` executive summaries use corrected wording:
mock data is labelled and excluded from provider rankings, evidence warnings
withhold cost/value recommendations, and costs are labelled estimates.
Those summaries recompute the decision from the saved evidence. Earlier
versions retain the older executive-summary wording.

Automatically saved Markdown can include the local config path in a recovery
command. Review it before sharing. For a compact GitHub-flavored Markdown
export that omits local paths, use:

```bash
llm-preflight report results/run.json --format markdown
```

The report starts with the run decision and, when present, a separate baseline
comparability and regression state. It then shows contract validity, request
count, latency, token usage, estimated cost, and pricing status/source/date.
The run decision is recomputed from the saved evidence; baseline regression
does not change that run decision.

The baseline state reads `inconclusive` when the two results are not comparable
(incompatible, or without the provenance to tell), and when the comparison is
not ok only because the current run's own decision is `inconclusive`. Any
other comparison that is not ok reads `regression`, a stopped run or one with
no model in common included.

Whole-run cost includes warmups. Missing prices or usage make total cost `n/a`;
any known cost is labelled an incomplete subtotal. Token subtotals also require
coverage and are shown as unavailable when incomplete. Retry attempts without
usage prevent completeness. Legacy schema-v1 artifacts without `cost_coverage`
remain unchanged on disk, but their cost is displayed as unverified rather
than a complete zero. Read the [result fields](../reference/results.md) for
machine-readable coverage semantics.

The renderer accepts schema-version-1 results and rejects unknown major
versions. It escapes displayed values and omits prompts, responses,
credentials, raw errors, custom run labels, local paths, host information, and
pricing source URLs. The page uses only inline CSS and performs no network
requests. It describes the measured workload and route; a small sample is not
a universal ranking.

## Synthetic examples

The [report gallery](../../examples/reports/README.md) includes reproducible
fixtures for a schema regression, a cheaper candidate that fails its contract,
and a latency/cost regression against a comparable baseline. The fixtures are
source-checkout examples, are invented and labeled as synthetic, and are not
live provider evidence.

The Marketplace Action adds a no-spend check summary to each preflight-mode workflow job. If
the paid smoke is explicitly enabled, it appends the same privacy-filtered
result summary after the run.
