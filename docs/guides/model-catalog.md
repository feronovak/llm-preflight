# Model catalogue: discover, test, and keep models

**Last reviewed:** 2026-12-22

Use the catalogue when you want a small, trusted list of models for your own
work. It is deliberately a local workflow: provider catalogues are broad;
your approved list contains only models you chose after testing.

For a dated example of selecting and checking a small cohort, see the
[model comparison](observed-model-comparison.md), including GPT-6.1 Sol's and GLM-5.3's
current evidence status. Its support-case
scores are historical evidence for that request and validator, not a ready-made
approved list for another project.

```text
provider metadata → price check → probe → bounded smoke → human approval → re-test
```

You do not need to edit the catalogue files by hand. Commands create and update
them for you. Discovery reads metadata only; a probe or benchmark is the point
where a provider may charge for a request.

## The four files, in plain English

Run this once in an empty project directory:

```bash
llm-preflight catalog init
```

Press Enter to include all supported providers (`openai`, `anthropic`,
`gemini`, `xai`, `openrouter`, `deepseek`, `qwen`, `typesafe`, `moonshot`,
`minimax`, `mistral`, `meta`, `cohere`). `meta` needs 2.29.0 or later. See
[native provider checks](native-providers.md). Z.ai is available through
configured native models and has no integrated metadata discovery. `foundry`
and `bedrock` have no discovery either, and `catalog init` refuses them. Official
direct-provider prices this package ships are listed in
[current snapshots](current-snapshots.md). The command creates:

```text
benchmarks/
├── .gitignore       # keeps the workspace out of git
├── .env.production  # your API keys (a link to a neighbouring file if one exists)
├── watch.json       # what to discover and how candidate tests should run
├── approved.json    # models you deliberately keep
├── candidates.json  # temporary test plan; created later
├── results/         # saved benchmark evidence
└── .llm-preflight/  # catalogue snapshots and probe evidence; created later
```

The key file, `watch.json` and `approved.json` are created readable by you only
(mode 0600), and a new workspace directory and `results/` as 0700. In a
directory that already holds your own files, such as `catalog init .`, the
`.gitignore` names only the workspace files and leaves your files visible.

Keep API keys in `benchmarks/.env.production`, never in JSON or Git. If your
project already has a neighbouring `.env.production`, setup reuses it rather
than copying keys. `catalog init` asks before changing an existing workspace.
`catalog init` also keeps the workspace out of git: in a new directory, or one
holding only workspace files and no `.gitignore`, it writes a `.gitignore`
containing `*` (an existing one there is left unchanged, so check it); in a
directory that already holds your own files (for example `catalog init .`) it
adds only the workspace files to `.gitignore`. The key file and workspace files
are created owner-only (mode 0600; new directories 0700).

## First time: choose models without guessing

### 1. Refresh the provider catalogues

```bash
llm-preflight catalog refresh benchmarks/watch.json
```

`catalog refresh` exits 2 unless the API key of every provider listed in
`watch.json` is available. Add the keys to `benchmarks/.env.production`, or
include only the providers you have keys for
(`llm-preflight catalog init --providers openai,anthropic`).

In a script or CI, always pass `--providers` to `catalog init`: with no terminal
and no piped answer it exits 2.

This makes metadata requests only; `catalog refresh` never runs a benchmark. It tells you what changed since the last
refresh; `Added: 0` simply means the provider IDs did not change. It does not
mean there are no models, and it never sends your benchmark prompt.

Discovered models fall into three groups. `catalog probe` prints these counts;
`catalog refresh` prints category counts (such as `text-ready` and
`text-candidate`) and a smoke-eligibility line.

| Group | Meaning | What you do |
|---|---|---|
| **Ready to benchmark** | Provider metadata, or a previous successful probe, identifies a supported text adapter. | Check current pricing and declared bounds in the dry-run before selecting it. |
| **Needs one probe** | It looks like a text model but metadata cannot safely prove the request shape. | Optionally make one small, provider-native request. |
| **Not a generic text benchmark** | It is image, audio, video, realtime, agent, a typed-decision model such as TypeSafe Jev, or another incompatible endpoint. | Leave it out of a normal text suite. |

The third group remains visible. It is not silently deleted or treated as a
failed chat model. Refresh also returns `smoke_eligibility` in JSON: every
model is either `eligible` or has one stable reason explaining the next review
step. A model can be text-ready yet still need pricing, declared limits, or
adapter evidence before it is eligible for a paid smoke.

### 2. Probe only the text candidates you care about

If refresh counts `text-candidate` models, review those models first. This
**potentially paid** command sends a request only after selection and confirmation:

```bash
llm-preflight catalog probe benchmarks/watch.json
```

Select one or a few model numbers, then confirm. The probe sends one minimal
request per model and may be billable. The capability ledger stores no response
text, only the outcome, adapter, safe request settings, and a provider
fingerprint when available. The probe also saves a
[result](../reference/results.md#stopped-and-unsaved-runs) in `results/` beside
the watch config. It only asks whether a model answers, so it is always
`inconclusive` and `models approve` refuses it.

The watch config's `max_requests`, `max_estimated_cost_usd` and
`require_current_pricing` apply, and a probe over a limit sends nothing and
exits 2. `catalog init` sets `max_estimated_cost_usd`, so a candidate with no
known price is refused. To probe it anyway, remove `max_estimated_cost_usd` from
`watch.json` for that run: `max_requests` still applies and each probe asks for
at most 32 output tokens, but no cost limit is checked.

Successful models become **Ready to benchmark** locally. A reply cut at the
probe's 32-token limit still counts as success, except on Claude Fable and
Mythos 5.1 and 5.2 and on routes that already failed a cut reply. When the
provider supplies a fingerprint (currently xAI), a change expires that evidence and asks
for a new probe; providers without one keep their evidence until you probe
again.

Do not probe everything merely because it is listed. Use it for models you are
actually considering. Account access, regions, and provider rollouts can make a
model available to one user and unavailable to another.

### 3. Make a temporary candidate plan and inspect its evidence

```bash
llm-preflight catalog prepare benchmarks/watch.json \
  --against benchmarks/approved.json \
  --output benchmarks/candidates.json
```

`catalog prepare` asks two questions, providers and then models. Run it in a
terminal, or pipe both answers; with no terminal and no piped answer it exits 2:

```bash
printf 'all\nall\n' | llm-preflight catalog prepare benchmarks/watch.json \
  --against benchmarks/approved.json \
  --output benchmarks/candidates.json
```

The selector shows only smoke-eligible, text-ready models. Pick the few models you
want to compare; `all` means all displayed compatible text models, never every
ID in every provider catalogue. The resulting `candidates.json` is temporary.
It does not change your approved list or authorize a request. Preview the exact
selection before any paid work:

```bash
llm-preflight benchmarks/candidates.json --migration-check --smoke --dry-run --json
```

Read `smoke_eligibility.models[]` before authorizing a run. Only an
`eligible: true` row has compatible text type, provider-adapter evidence,
current pricing, and both a request and cost bound. The stable reasons are:

| Reason | Required next step |
|---|---|
| `catalog_evidence_required` | Discover through a supported catalogue or add reviewed catalogue evidence. |
| `probe_required` | Explicitly run one minimal `catalog probe` request for the selected text candidate. |
| `adapter_evidence_required` | Retain compatible provider-adapter evidence; do not guess a request shape. |
| `incompatible_catalog_type` | Keep it out of the generic text smoke cohort. |
| `unknown_pricing`, `undated_pricing`, `stale_pricing` | Review the direct-provider price evidence. |
| `bounded_limits_required` | Declare both `max_requests` and `max_estimated_cost_usd`. |

Do not change a reason by editing a result. Fix the evidence in the candidate
configuration or local probe ledger, then preview again. A dry run prints the
reason and next step for each model that needs review; eligibility gates
`catalog prepare` and does not block a reviewed bounded run of text models.
A live run refuses the models the dry run lists as refused.

The plan also holds every approved model, so one run compares the candidates
with them; the approved models are called and count toward both caps.

`catalog prepare` adds only candidates that are already smoke-eligible; models
needing a probe, price review, catalogue/adapter evidence, or bounds remain in
the refresh output rather than being smuggled into a runnable candidate file.
Eligibility confirms that both caps are declared; immediately before any paid
catalog run, the existing budget gate recalculates the retry-expanded request
count and maximum estimated cost and refuses a plan that exceeds either cap.

If you intentionally want a fresh temporary plan, make replacement explicit:

```bash
llm-preflight catalog prepare benchmarks/watch.json \
  --against benchmarks/approved.json \
  --output benchmarks/candidates.json --replace
```

### 4. Run the response-and-contract comparison

Start with the three-case migration check. It makes the smallest useful paid
comparison through your account, using a capital-city answer, summary and
rewrite. These generic cases do not substitute for the application contract.

```bash
llm-preflight benchmarks/candidates.json --migration-check --dry-run
```

**Paid requests:** after reviewing and authorizing that plan, execute:

```bash
llm-preflight benchmarks/candidates.json --migration-check \
  --output-dir benchmarks/results
```

Then use interactive mode for the application contract. It previews the work
and asks for confirmation before any **paid requests**:

```bash
llm-preflight benchmarks/candidates.json --interactive \
  --approve-to benchmarks/approved.json \
  --output-dir benchmarks/results
```

Interactive mode has one clear job: select the benchmark work, preview its
maximum request count and estimated cost, then confirm the run. A compatibility
screen with one repetition answers “does this model work for this suite?” It is
not enough evidence for a stable latency ranking. See [Interactive mode](interactive-runs.md).

### 5. Keep only passing models

At the end, the command lists passing models that are not already approved.
Choose the ones you want, confirm, and they are added to `approved.json` with
the saved result as evidence. Skipping a model is fine: it remains only in the
result history, not in your permanent set.

To promote a passing model later, use its saved result:

```bash
llm-preflight models approve openai:MODEL_ID \
  --from benchmarks/results/RUN.json \
  --approved benchmarks/approved.json \
  --note "Passed our candidate review."
```

## Routine maintenance

### A provider announces a model

Repeat this short loop:

```text
refresh → price check → probe only candidates you want → bounded smoke → contract test → approve
```

Existing approvals do not change during discovery. If a selected model returns
404, it is not available to your account or has been retired; do not approve it.

### Re-test the models you already use

`approved.json` is a record of decisions, not a runnable benchmark. Build a
test plan from it, then run that plan:

```bash
llm-preflight catalog test benchmarks/watch.json \
  --approved benchmarks/approved.json \
  --output benchmarks/approved-tests.json
llm-preflight benchmarks/approved-tests.json --interactive \
  --output-dir benchmarks/results
```

Use the tests that resemble your workload. For a performance conclusion, use
several repetitions from the same host; one repetition is a cheap compatibility
check only.

### Remove a model you no longer want

```bash
llm-preflight models remove PROVIDER:MODEL_ID \
  --approved benchmarks/approved.json \
  --note "Retired by provider."
```

The command confirms the change and preserves old result files as history.

## Useful checks

Before any paid run, inspect it without sending requests:

```bash
llm-preflight benchmarks/candidates.json --dry-run
llm-preflight benchmarks/candidates.json --pricing-check
```

Unknown pricing is shown as `n/a`, not free. Keep `max_requests` and, where
pricing is complete, `max_estimated_cost_usd` in `watch.json` to limit risk.

For the complete command forms, see the [CLI reference](../reference/cli.md). For
common problems, see [Troubleshooting](../operations/troubleshooting.md).

`watch-new` and `approve-model` remain compatibility aliases for older scripts
until 3.0.0, which [removes them](../reference/cli.md#removed-in-300).
Use the `catalog` and `models` commands in new work.
