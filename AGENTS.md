# Development Contract

This project uses test-driven development with a strict red/green/refactor loop.

For every behavior change:

1. Red: add or modify the smallest test that describes the desired externally
   observable behavior. Run that focused test and confirm it fails for the
   expected reason.
2. Green: implement the smallest production change that makes the focused test
   pass. Do not weaken assertions to obtain a passing result.
3. Verify: run the affected tests locally; CI runs the full suite and must be
   green before merge.
4. Refactor: improve structure only while the affected tests stay green and CI
   stays green.

Bug fixes must begin with a regression test that reproduces the bug. Provider
integrations must use deterministic mocked protocol fixtures; live API calls are
optional integration verification and must never be required by the unit suite.

Commands (run them inside the dev venv; setup is in `CONTRIBUTING.md`:
`python3 -m venv .venv && . .venv/bin/activate && python3 -m pip install -e ".[dev]"`):

```bash
make test-one TEST=tests/test_catalog.py::test_openrouter_normalization_and_limit
make test
```

Never leave intentionally failing tests in the completed work. Record the red
test result during development, not as committed broken code.

## Planning

Product planning and the version plan live in the maintainer's private tracker
and are not part of this repository. Contributors do not need them; the
tracked docs, `CHANGELOG.md` and open issues are enough to work from. Do not
add planning files to Git or package artifacts.

Use semantic versioning: `major.minor.bugfix`. Increase `major` for breaking
changes, `minor` for backward-compatible product features, and `bugfix` for
backward-compatible fixes and release-only corrections. A fix that corrects a wrong
verdict, price or exit code is a patch even when it invalidates receipts or changes an
exit code; its changelog entry is marked `Breaking:` and states the old and new
behaviour (see `docs/DECISIONS.md`). A new feature or a removed capability follows the
rule above.

## Release Documentation Rule

When preparing any release, review public documentation and any maintained
operational material affected by the release. Do not retain repository files
solely to guide an agent: private roadmap, launch, and maintainer runbook
material belongs outside the public repository unless it intentionally serves
contributors. GitHub Actions workflows remain versioned in the repository for
reproducibility, but must not be included in published package artifacts.

The release preflight must also verify that package artifacts contain only
user-facing documentation and required examples: `README.md`, `LICENSE`,
`CHANGELOG.md`, `SECURITY.md` when applicable, and example configuration files.

Before creating or pushing a release tag, or merging a release commit that the
auto-release workflow may tag, finalize `CHANGELOG.md`: replace the
`Unreleased` placeholder for that version with the release date, verify the
entries describe the shipped behavior, and include the finalized file in the
release commit. Never publish a release whose tagged changelog still labels
that version `Unreleased`.

## What this is

`llm-preflight` runs local, cross-provider preflight checks before an LLM model
switch. It ships to PyPI as a console tool with two entry points,
`llm-preflight` and `llm-preflight-mcp`, and takes no runtime dependencies.

## Running it

```bash
make test        # the full suite
make coverage    # suite with coverage
make package     # build the distribution
make audit       # dependency and security audit
```

For every release candidate, apply the contributor-facing
[build quality rating](docs/development/build-rating.md) and retain its evidence
locally. Scores do not replace verification gates or owner release decisions.

## Git hygiene

No AI assistant is recorded as a contributor: no `Co-Authored-By` trailer
naming one, no session reference, no generation notice in a pull request body,
and no commit authored under an assistant identity.

Internal planning stays out of the published repository: planning lives in
the maintainer's private tracker, and the local roadmap file stays gitignored
and declared local below, as do the release runbook and the PRDs. The north star and the product positioning page are gitignored too.
The technical reference under `docs/reference/` stays public. Everything else
a contributor needs is tracked.

## Where things are

Every tracked document is indexed in [`docs/DOCMAP.md`](docs/DOCMAP.md).

## project-standard

```yaml
adopted: 6e43dbdffdaeed0e7c0bd573a8e5ce13a48a1ce2
next-steps: local     # internal prioritisation; not published
release-flow: local   # release runbook; not published
prds: local           # PRD-*.md, gitignored
critical-paths:       # a wrong verdict here ships a cost or trust figure users act on
  - llm_preflight/data/models.json # every bundled price and retirement row
  - llm_preflight/model_data.py # it validates and picks the rows a verdict or cost reads
  - llm_preflight/pricing.py
  - llm_preflight/price_sources.py
  - llm_preflight/catalog_refresh.py
  - llm_preflight/openrouter_catalog.py
  - llm_preflight/route_urls.py
  - llm_preflight/costing.py
  - llm_preflight/clock.py # the date it gives decides which rate, retirement and staleness verdict applies
  - llm_preflight/config.py # what it loads and fills in decides what a paid run sends and a receipt hashes
  - llm_preflight/plan.py # its budget and plan bound what a paid run may spend and what a receipt hashes
  - llm_preflight/compare.py # a wrong comparison passes a regression through --ci; replay picks where keys are sent
  - llm_preflight/runner.py # it sends the paid requests, applies the stop rules and validations, and saves the result
  - llm_preflight/client.py
  - llm_preflight/request_options.py
  - llm_preflight/adapter_base.py
  - llm_preflight/adapter_chat.py
  - llm_preflight/adapter_responses.py
  - llm_preflight/adapter_native.py
  - llm_preflight/adapter_cohere.py
  - llm_preflight/adapter_foundry.py
  - llm_preflight/adapter_anthropic.py
  - llm_preflight/adapter_gemini.py
  - llm_preflight/adapter_mock.py
  - llm_preflight/contract_draft.py # it writes the contract later runs validate against and sets an exit code
  - llm_preflight/draft_annotations.py
  - llm_preflight/draft_schema.py
  - llm_preflight/draft_rules.py
  - llm_preflight/draft_fixtures.py
  - llm_preflight/draft_presentation.py
  - llm_preflight/draft_classes.py # which class a name means decides the contract draft-contract writes
  - llm_preflight/decision.py # a wrong pass/inconclusive verdict ships a trust or cost decision users act on
  - llm_preflight/reporting.py # its --audit-source exit code and the gate and dry-run text are what a user acts on
  - llm_preflight/result_validation.py
  - llm_preflight/saved_reports.py
  - llm_preflight/retirements.py # a wrong retirement verdict fails or passes a user's CI gate
  - llm_preflight/scan/audit.py # its decision drives the --audit-source --ci exit code
  - llm_preflight/scan/files.py # a file it leaves out is never checked
  - llm_preflight/scan/positions.py # what counts as a model sets that exit code and what retirement_pr edits
  - llm_preflight/scan/formats.py # what it finds in JSON, TOML and scripts is reported and edited
  - llm_preflight/scan/yaml.py # what it finds in YAML is reported and edited
  - llm_preflight/scan/python.py # what it finds in Python is reported and edited
  - llm_preflight/scan/calls.py # a wrong "nothing to change" ships a call that fails after the swap
  - llm_preflight/scan/changes.py # a missed change to a constant judges a call by the wrong value
  - llm_preflight/call_sites.py # a wrong "nothing to change" ships a call that fails after the swap
  - llm_preflight/argument_rules.py
  - llm_preflight/migrate.py # its report names the replacement a user adopts for a retired model
  - llm_preflight/retirement_pr.py # it edits a user repo to a replacement ID and gates the one paid check
  - llm_preflight/mcp.py # agents act on its verdicts and schemas without a human reading them
  - llm_preflight/mcp_schema.py # agents read its schemas and tool descriptions without a human reading them
  - llm_preflight/attestation.py # a wrong gate verdict lets a stale, borrowed or forged pass reach main
  - llm_preflight/record_format.py
  - llm_preflight/gate_explanations.py
  - llm_preflight/github_actions.py # the CI identity it records decides whether the gate accepts a record
  - llm_preflight/doctor.py # it sets the --doctor exit code and the MCP validate_config verdict
  - llm_preflight/constants.py # where the model overlay is read from and the order migrate results rank in
  - llm_preflight/commands/run.py # it starts the main paid run and sets the --ci, --doctor, --dry-run and comparison exit codes
  - llm_preflight/commands/audit.py # it sets the --audit-source --ci exit code
  - llm_preflight/commands/common.py # it maps a decision to an exit code
  - llm_preflight/commands/draft_contract.py # it sets the draft-contract exit code
  - llm_preflight/commands/gate.py # it sets the gate exit code
  - llm_preflight/commands/init.py # the request and cost caps it writes bound later paid runs; --check sets an exit code
  - llm_preflight/commands/migrate.py # it starts the paid candidate run and sets the migrate exit code
  - llm_preflight/commands/pricing_refresh.py # it writes the prices later cost figures read
  - llm_preflight/commands/retirement_pr.py # it wires the one paid check and sets the exit code
  - llm_preflight/commands/verify.py # it sets the verify exit code
```
