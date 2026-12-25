# Build quality rating

Use this rubric for every release candidate and every tagged release. It
serves maintainers; contributors are not asked to rate pull requests. It rates this project's implementation
and evidence, not model performance or market popularity.

Current rubric: `build-rating-7` (see [Rubric identifier](#rubric-identifier)).

## Scope and identity

- Record package version, Git commit, dirty-worktree state, build date,
  comparison baseline and rater. A commit alone cannot identify uncommitted
  work: retain a source archive or content manifest and its SHA-256.
- Identify the actual wheel and sdist by SHA-256. Do not rate source checks as
  proof that an installed package works.
- Use the ignored local north star and [Product decisions](../DECISIONS.md)
  as the product contract. The maintainer's private tracker supplies current priorities.
  An explicit owner decision can revise scope; record it before scoring.
- Review the complete current build, then explain changes from the previous
  rated build. Reuse evidence only when its scope, inputs and relevant content
  hashes still match. Changes invalidate affected evidence, not every check.
  Integrity checkpoints (I1–I5) are never satisfied by reused evidence: probe
  their rules again on every rated build, including paths the change did not
  touch.
- Mark each checkpoint `pass`, `fail` or `unverified`, with a file reference,
  command result or retained artifact. Missing evidence is `unverified` and
  earns no point. A plan, test count or reviewer assertion alone is insufficient.
- **Name the probe.** Every `pass` names the check that could have failed it:
  the command, input or mutant, and the result it would have produced. A
  `pass` whose evidence could not have come out differently is `unverified`.
- **Independent rater.** The rater did not author the rated change. A
  maintainer or agent session that built the change may collect evidence, but
  a self-rating is recorded as `self-rated` and cannot mark a build ready or a
  release publishable.
- Retain reports under ignored `scratchpad/build-ratings/` or another private
  owner-selected store. Keep credentials, private prompts and responses out of
  public reports and package artifacts.

## Scoring

Each dimension has five checkpoints. Its score is the count of proven passes,
from **0 to 5**. All checkpoints apply; no discretionary `N/A` points or changed
weights. A maintenance-only build passes a product checkpoint (M, V, N, S) only
with an executed probe showing the existing workflow still behaves as
documented; a statement that the build "preserves" a workflow earns no point.

`Total / 100 = sum(weight × dimension_score / 5)`

| Dimension | Weight | What it measures |
|---|---:|---|
| OSS quality | 15 | Usability, contribution and distribution |
| Code quality | 20 | Correctness, structure and reproducibility |
| Integrity | 25 | Honest evidence and dependable trust boundaries |
| Mission | 10 | Catching integration regressions before shipping |
| Vision | 5 | Reproducible evidence attached to change reviews |
| North-star alignment | 5 | Usefulness for reviewing actual project changes |
| Niche fit | 10 | Small teams maintaining concrete LLM integrations |
| Documentation quality | 10 | Accurate, usable and consistent guidance |

Scores are a maintainer rubric, not an industry certification. Keep weights
stable across builds. A rubric revision needs a recorded reason and a new
rubric identifier; do not change it merely to improve a score.

## Checkpoints

### O — OSS quality

1. **O1:** License and package metadata agree; project, documentation, issue
   and security-reporting routes exist and lead to the intended material.
2. **O2:** A fresh contributor can follow the documented development setup and
   run deterministic tests without provider keys or live calls. The suite is
   green on the build day, on the day after each distinct expiry date of the
   bundled snapshots (a snapshot row is stale once its age exceeds the 30-day
   window, i.e. from the 31st day after its `as_of` date, and the release gate
   and docs use that date; every `as_of` date counts, including example
   overrides) and one year later; a test that needs the real date belongs in the release
   gate, not the suite.
3. **O3:** A clean wheel install and a separate clean sdist install expose the
   correct version and both console entry points, on the lowest and the
   highest declared Python version. A stranger's first run works: the README
   as rendered on PyPI, followed verbatim in a clean environment with no
   checkout, reaches a working result, and every next step it or the tool
   prints is executable as written. For an unpublished build, install the
   candidate wheel where the README says `pip install`, and repeat the check
   against PyPI after publication.
4. **O4:** Runtime remains standard-library-only. Build/dev dependencies are
   declared and pinned through the established tooling; artifact metadata
   confirms no non-extra runtime dependency. Every third-party GitHub Action
   is pinned to a full commit SHA.
5. **O5:** Distribution contents, changelog and version semantics match the
   build. Private plans, study data, credentials, tests and GitHub workflows
   are excluded; required user examples and documentation are retained. The
   version and interface limits under
   [Change size and efficiency](#change-size-and-efficiency) hold.

### C — Code quality

1. **C1:** Each behavior change has meaningful assertions and retained focused
   red/green evidence that the rater makes. The rater applies the merged
   change's new or changed tests to the merge commit's parent, where they must
   fail, then runs the same tests at the merge commit, where they must pass,
   and retains both runs. Tests and code landing in one commit count once the
   rater has made both runs; build comments are not needed. For a fix, a test
   must fail on the parent on the wrong behavior: a failure only because a name
   is missing proves nothing. A behavior-preserving move is not a behavior
   change.
2. **C2:** The complete test suite passes for this source state. Provider
   changes use deterministic mocked protocol fixtures, including failures.
3. **C3:** Formatting, lint, type, security and secret checks pass. Findings
   are resolved or a tool false positive is documented narrowly and reviewed,
   with a comment saying why; a suppression whose removal leaves the tool
   green is removed.
4. **C4:** Structure stays sound. Record the size and coverage change of the
   largest touched modules and justify growth; the same logic does not live
   in two places; data that ages (price or retirement snapshots) carries its
   review date and an expiry the code enforces. Following an existing pattern
   is not enough when that pattern is the weakness. Record inspected files and
   conclusions. The size, speed, memory and duplication limits under
   [Change size and efficiency](#change-size-and-efficiency) hold.
5. **C5:** Changed branches include meaningful boundary/failure coverage. For
   every changed branch that produces a pass/fail/inconclusive verdict, an
   exit code or a cost figure (the declared critical paths and any other such
   code), show at least one boundary, branch or constant mutant that the suite
   kills, and list every surviving mutant with a decision. Review coverage deltas and explain
   decreases. Coverage percentage or more tests alone does not prove
   correctness.

### I — Integrity

1. **I1:** Unknown usage, prices and retry costs remain unknown. Known subtotal
   and complete total differ explicitly. Legacy evidence cannot substantiate
   invented savings; estimates are not presented as invoices.
2. **I2:** Every accepted output-schema constraint is enforced recursively or
   refused before provider work. List every configuration scope that accepts
   a validator or fixture (top level, per prompt, per test, preset) and show,
   for each scope, a negative fixture failing through every entry point that
   reads it (contract check, pre-run guard, change plan, MCP). Case-specific
   expectations are distinguished from generic schema validity.
3. **I3:** Strict freshness does not depend on descriptive source labels.
   Retry-expanded request/cost bounds, credential redaction, environment-file
   policy and workspace/URL restrictions remain verified.
4. **I4:** CLI, MCP, saved results, baselines and reports agree on pass/fail/
   inconclusive, exit semantics and degraded evidence. List every user surface
   (CLI, MCP, GitHub Action, plugin) for each changed capability as wired or
   not wired; an unwired surface needs a recorded owner decision and a
   documented limitation. A guidance surface (skill, workflow resource, agent
   documentation) is wired when it tells the agent to read and report the new
   result. Validator provenance and legacy comparability are
   explicit; unknown is never silently a pass.
5. **I5:** Claims are traceable to retained evidence. Synthetic fixtures,
   captured-output replay and live observations are labelled separately.
   No unsupported competitor superiority, adoption, latency or safety claim
   is added. Paid work and deployment remain owner decisions.

### M — Mission

Mission: help engineers catch LLM integration regressions before shipping.

1. **M1:** Each changed feature or fix names the integration risk it addresses;
   maintenance work identifies the existing capability it preserves.
2. **M2:** A project-specific positive and negative case demonstrates the
   expected detection, including its boundary and missing evidence.
3. **M3:** Broken requests/contracts cannot produce shipping-ready evidence;
   errors identify a safe, actionable correction without exposing content.
4. **M4:** The workflow fits pre-merge CLI/CI or agent-assisted review and
   preserves a useful no-spend validation/planning path.
5. **M5:** The build does not imply production approval or broaden its promise
   beyond tested consumer/request/provider contracts. Parser-execution limits
   remain explicit.

### V — Vision

Vision: every LLM-related pull request carries reproducible compatibility,
latency and cost evidence.

1. **V1:** Results identify workload, validator semantics, route, settings and
   relevant price evidence sufficiently for a scoped rerun.
2. **V2:** An offline review artifact can be produced and read without running
   a provider request or requiring a new hosted service.
3. **V3:** Comparable baselines show useful changes; incompatible or incomplete
   evidence is identified before drawing improvement conclusions.
4. **V4:** Compatibility, latency and cost state their measured or unavailable
   status. Local fixture checks are not presented as observed model latency.
5. **V5:** The reviewer can trace a decision back to the configuration and
   evidence. Reproducibility means a recorded procedure, not a promise of
   identical stochastic outputs or stable model aliases.

### N — North-star alignment

North star: projects using evidence to review actual LLM-related changes.
This dimension rates support for that outcome, not the number of customers.

1. **N1:** The build's change is linked to a concrete project review job;
   repository-owned cases and owner data are valid evidence for this mapping.
2. **N2:** A retained artifact lets a reviewer identify checked scope, verdict,
   unknown evidence and cost status without interpreting raw provider logs.
3. **N3:** Setup and reuse are documented for existing project configuration;
   credential references do not require copying secrets into benchmark files.
4. **N4:** Source/application alignment is tested or its limitations are
   documented; a standalone provider contract is not claimed to execute the
   application's parser automatically.
5. **N5:** Any adoption metric states its window, unique projects, reviewer use
   and evidence category. Unknown adoption remains unknown; installs, stars,
   demos and reruns are not substituted for real review use. No external
   participant count, telemetry or repeat-project threshold gates this rating.

### S — Niche fit

Primary segment: small teams changing models, routes, prompts or structured
outputs in an existing LLM feature.

1. **S1:** Changed scope names a segment job, such as routing, extraction,
   a strict JSON consumer or a provider/model migration.
2. **S2:** The supported path remains local and practical in a small team's
   existing CLI/CI workflow, without mandatory service accounts or dashboards.
3. **S3:** The tested request, consumer expectations and approved cost envelope
   are visible; model catalogue membership does not imply execution support.
4. **S4:** New scope respects the durable product boundaries. Broad RAG scoring,
   agent trajectories, leaderboards or hosted observability are not smuggled
   into an unrelated slice; a scope change needs a recorded owner decision.
5. **S5:** Competitive positioning uses an evidenced job comparison and states
   when another tool fits better. Feature parity, popularity and hypothetical
   external pilots are not treated as demand evidence or prerequisites.

### D — Documentation quality

1. **D1:** README/onboarding give a working local first run and the next
   project-specific step, with no hidden credentials or paid requests.
2. **D2:** Affected CLI, configuration, output-schema, decision, result and MCP
   references match shipped/build behavior, including nullability and limits.
3. **D3:** Examples and maintained commands have execution or fixture evidence;
   links resolve, including from the README as rendered on PyPI, and the
   generated documentation map includes new documents.
4. **D4:** Release status, installable pins, supported providers/constraints,
   source-checkout prototypes and deferred scope are consistent. Unpublished
   work is not described as an available release. Every date the docs or
   release notes give for a snapshot expiry or behavior change matches the
   code's own computation. The README `As of` stamp names the rated version,
   and `## New` and the sections it affects cover every user-facing addition
   since the baseline tag. No other page carries a version stamp. Every guide whose feature changed is updated. A
   stale stamp or a missing user-facing feature is `fail`.
5. **D5:** Guidance explains failure/inconclusive cases, privacy, pricing
   completeness and application-alignment limits in plain language. Material
   claims have supporting evidence; redundant/stale instructions are corrected.

## Change size and efficiency

Compare every release candidate with the previous release and record the table
in the report. A crossed limit fails C4, or O5 for the version rule, unless the
report names the reason and an owner decision recorded before the rating.

| Compare | Too much |
|---|---|
| Source lines added in `llm_preflight/` (data files excluded) | patch: over 300; minor: over 1,000 |
| New modules | any in a patch |
| Growth of one module | over 200 lines net, or over 100 net in a module above 2,500 lines, without a matching move out |
| Flags, options, output and MCP fields | any added or removed in a patch |
| `Breaking:` entries | each names the wrong result it corrects; otherwise the release is not a patch |
| Median time of `--audit-source` on two fixed repositories, `--dry-run`, `gate`, `verify`, MCP start and `--version` | over 1.5 times the previous release and outside the measured spread |
| Peak memory of the same commands | over 1.5 times |
| Scaling: a changed parser on 10, 20 and 40 KB of hostile input | time grows more than 3 times per doubling, or over 1 s at 40 KB |
| Duplicate logic | a rule or list that now lives in two places |

Measure both versions from installed packages on one machine, interleaved, at
least 11 runs each, and give the spread. Name the two repositories in the
report and keep them from one release to the next. For each crossed limit, say
what was removed, merged or split instead.

## Hard gates and verdict

Record each applicable gate separately as `pass`, `fail` or `unverified`:

1. Full tests and audit pass; no intentionally failing test remains.
2. No wrong pass, fabricated cost, ignored accepted constraint, freshness
   bypass, secret exposure, unauthorized spend or unjustified boundary
   weakening was found by the probes listed for this gate. List those probes;
   a gate with no listed probes is `unverified`, not `pass`.
3. Wheel/sdist build and metadata checks pass, followed by independent clean
   installs and CLI smoke, and an MCP smoke through the official TypeScript
   and Python SDK clients that lists the tools and calls each no-spend tool;
   raw JSON-RPC alone is not enough. Evidence matches the actual rated
   artifacts.
4. Public contract/version compatibility is verified and material documentation
   claims agree with the build.
5. **Before publication only:**
   - the changelog is dated and describes the tagged behavior; release
     version, artifacts and installable automation pins agree;
   - a rating under the current rubric exists for the exact tagged commit,
     made by an independent rater;
   - each bundled snapshot's age on release day is recorded with its expiry
     date and the exit-code effect users see after it; a snapshot that expires
     within 14 days of release blocks publication until refreshed or accepted
     by the owner in writing;
   - publication runs through trusted publishing behind a protected
     environment that accepts only release tags and has no required reviewers
     (`docs/DECISIONS.md`); the owner's approval is the `v*` tag for a manual
     release, and `AUTO_RELEASE` being `on` for an automatic data-only release;
   - the rollback is named: the PyPI yank procedure, the previous good version and
     the pin revert;
   - after publication, every declared channel (PyPI, GitHub release, Action
     pins, MCP Registry, agent plugin manifests) serves the version, the PyPI
     provenance attestation verifies, or publication is recorded as `partial`
     with the missing channels and an owner date. A version whose gate-2
     defect a later release fixed is marked in that later changelog.

   For a build that is not the intended release tag, mark this gate `not_due`
   and publication readiness `not_assessed`; for the intended tag, assess it
   before tagging and again after publication. This does not earn a scoring
   point or imply release approval.

Gates 1–4 decide the build verdict and gate 5 decides publication readiness; a
failed gate makes its verdict **blocked** regardless of total, and an unverified
required gate makes it **unverified**, not ready. With all applicable gates
passing:

| Total | Rating |
|---|---|
| 90–100 | Strong |
| 80–89 | Good; record improvement priorities |
| 65–79 | Needs improvement |
| Below 65 | Weak |

Mark **build ready** only with total at least 80, every dimension at least 3/5,
integrity 5/5 and an independent rater. Otherwise mark **needs improvement**.
Keep the numeric rating and readiness verdict separate. A strong average
cannot hide weak documentation or product alignment. Passing this rubric never
authorizes publication or spend.

A defect that was already present in the previous release does not block this
build on its own. It ships documented, listed under `Known issues` in the
release notes, and gets a card for the next version. A gate that fails only
because of such a defect is recorded with that defect and its card under
`Known issues` and does not make the verdict blocked. A defect the build
introduces is not covered by this rule.

## Evidence workflow for every build

1. Identify the source/artifacts and compare the diff with the baseline. Read
   the direction documents and affected user workflows before rating them.
2. Make and retain the focused red and green runs for each behavior change
   (C1). Run
   `make test`, `make coverage` and `make audit` for the completed source
   state; for a release candidate also run `make release-freshness` on the
   real clock. Run the suite again with the clock shifted (O2) and run boundary
   mutants on changed critical-path branches (C5).
3. Run `make package` and `make check-dist`. Inspect contents and dependency/
   entry-point metadata; test wheel and sdist independently outside the
   checkout on the lowest and highest declared Python versions.
4. Exercise a project-specific no-spend contract, plan and mock result, plus MCP
   initialization/workflow access. Confirm mock-only evidence is inconclusive.
   Follow the README as rendered on PyPI from a clean environment and run every
   next step it and the tool print.
5. Probe every integrity rule (I1–I5) and list the probes for gate 2. For I2 and
   I4, enumerate the configuration scopes and user surfaces first.
6. Review affected public docs, execute relevant examples and regenerate the
   index with `python3 -m scripts.project_standard.cli generate` after new docs
   are tracked. Apply the publication-only gate when preparing a release.
7. Score all 40 checkpoints, record gates, compute the total and compare each
   dimension with the baseline. Explain each decrease and the top three actions.
8. Retain the report beside its logs/hashes. After a subsequent change, invalidate
   the affected evidence and rerate it; do not label a changed artifact with an
   earlier green score. This is a review process, not an automated scoring tool.

## Per-build report template

```text
Rubric: build-rating-7
Build/version/date:
Commit + dirty state + source SHA-256:
Wheel SHA-256 / sdist SHA-256:
Baseline build (+ its rubric) / rater / independent or self-rated:
Owner scope decisions:

Checkpoint | pass/fail/unverified | evidence reference | probe that could have failed it | finding
[One row for each O1–O5, C1–C5, I1–I5, M1–M5, V1–V5, N1–N5, S1–S5, D1–D5]

Dimension | score/5 | weight | weighted points | baseline delta
OSS quality | ... | 15 | ... | ...
Code quality | ... | 20 | ... | ...
Integrity | ... | 25 | ... | ...
Mission | ... | 10 | ... | ...
Vision | ... | 5 | ... | ...
North-star alignment | ... | 5 | ... | ...
Niche fit | ... | 10 | ... | ...
Documentation | ... | 10 | ... | ...

Total: .../100
Hard gates: [each status + evidence; gate 2 lists its probes; publication gate not_due unless this is the intended release tag]
Snapshot ages and expiry dates on release day:
Channels serving the version (publication only):
Rollback (publication only):
Numeric rating: strong/good/needs improvement/weak
Build verdict: ready/needs improvement/blocked/unverified
Publication readiness: not_assessed/ready/partial/blocked/unverified
Unverified claims and known limitations:
Known issues already in the previous release: [defect + next-version card]
Change size and efficiency table, previous release against this one:
Surviving mutants and decisions:
Top three improvements: [action + evidence of completion required]
Optional adoption observations: [known/unknown; no invented project counts]
```

## Rubric identifier

The current identifier is `build-rating-7`. On December 25 it changed who
produces the C1 evidence: the rater makes the red and green runs from the merge
commit and its parent. A squash-merged change keeps no commit where the test
fails without the code, so C1 could not be scored from the history. The weights
and checkpoint set are unchanged. The revision is recorded in
[Product decisions](../DECISIONS.md#build-rating-revision-7).

`build-rating-6` revised `build-rating-5`. On December 24 it added
[Change size and efficiency](#change-size-and-efficiency), which extends C4 and
O5. The weights and checkpoint set are unchanged. The revision is recorded in
[Product decisions](../DECISIONS.md#build-rating-revision-6).

`build-rating-5` revised `build-rating-4`. On December 14 it added the
existing-defect rule to the hard gates and verdict: a defect already present in
the previous release is recorded under `Known issues` with its next-version card
and does not block the build. The weights and checkpoint set are unchanged. The
revision is recorded in
[Product decisions](../DECISIONS.md#build-rating-revision-5).

`build-rating-4` revised `build-rating-3`. On December 2 it added one rule to D4: a release
cannot rate 100/100 with a stale README, because the README `As of` stamp must
name the rated version and `## New` must cover every user-facing addition since
the baseline tag. The weights and checkpoint set are unchanged. The revision is
recorded in [Product decisions](../DECISIONS.md#build-rating-revision-4).

`build-rating-3` revised `build-rating-2` on October 11: explicit expiry
boundaries, independent installed and SDK probes, guidance-surface coverage,
and separate build verdict and publication readiness. Gate 5 calls for a PyPI
yank procedure, which uses the release-management UI, rather than assuming a
CLI command. That revision is recorded in
[Product decisions](../DECISIONS.md#build-rating-revision-3).

Historical reports retain their original identifier and verdict. Compare
`build-rating-2`, `build-rating-3`, `build-rating-4`, `build-rating-5`, `build-rating-6` and `build-rating-7` checkpoint by checkpoint, accounting for
the text of the rubric used by each report; do not silently relabel old scores.

`build-rating-2` replaced `build-rating-1`,
under which a build could score 100/100 while ignoring an accepted constraint:
that rubric checked the change rather than the rule, let the builder rate its
own work, accepted any artifact as evidence, and had no checkpoint for
structure, clock-dependent tests, test strength, the stranger's first run, or
publication channels and rollback. The reasoning is recorded in
[Product decisions](../DECISIONS.md#independent-probe-based-build-ratings).

Scores under the two identifiers are not directly comparable. When the
baseline used `build-rating-1`, compare checkpoint by checkpoint and attribute
each decrease either to the build or to the stricter rubric.
