# GitHub Marketplace Action

Use the `v2.34.1` Action with `package-version: "2.34.1"` for reproducible CI.
An immutable release tag keeps the default of the release before it. An inconclusive paid decision remains exit 3; null cost
and incomplete subtotals remain visible in attached evidence.

**Last reviewed:** 2026-12-22

`feronovak/llm-preflight` runs three no-spend checks by default: configuration
doctor, pricing coverage, and a bounded smoke dry-run. It is a local
contract-preflight gate, not an evaluation platform or deployment approval.

```yaml
steps:
  - uses: actions/checkout@34e114876b0b11c390a56381ad16ebd13914f8d5 # v4.3.1
  - uses: feronovak/llm-preflight@9d88033ba046c2b13527d4f5f04b85b204072271 # v2.34.1
    with:
      config: benchmark.json
      package-version: "2.34.1"
```

The Action installs the exact `package-version` input. If PyPI does not yet serve that version, the install step retries for about 10 minutes (30 attempts, 20 s apart), then fails with `PyPI does not yet serve llm-preflight==<version>, or its wheel does not match the pinned hash` (exit 1). The default version is installed only if its wheel matches the SHA-256 written in `action.yml`. Any other version is installed as given, with a warning that its hash was not checked. The current repository
source defaults to `2.34.1`; each release tag defaults to the package version of the release before it. The `v2.22.1` release tag retains the `2.22.0`
default, so the example sets the input explicitly. The default execution path
makes no provider generation request. For a non-mock config, the `--doctor`
step exits 1 when a model's key variable is unset, so supply each key variable
from a secret in the job's `env`; with `models` only, the checks need only the
variable to be present and send no request with it. With `discovery`, all three
checks send the key to that source's model-list endpoint (no generation
request), so the discovery `base_url` decides where the key goes. A mock config
needs no key. The action writes a
compact job summary confirming those three no-spend checks completed.

The repository's `Marketplace Action smoke` workflow passes no
`package-version`; it installs the `action.yml` default, which must be a
published package.

`preflight` mode applies a committed `.llm-preflight/models.json` from the
checkout ([your own model rows](../reference/configuration.md#your-own-model-rows));
there is no input for it. Gate and retirement-PR modes ignore it. This
needs `package-version` 2.33.0 or later.

## No source audit

The Action has no source audit: it does not run `--audit-source`, and it has no
`to` input. Its [retirement fix mode](#retirement-fix-pull-request) replaces
retiring model IDs and does not judge calls against a model you choose. To check
your calls against one, run
[`llm-preflight --audit-source . --to MODEL`](../reference/cli.md) in a step of
your own with a package that has `--to` (3.0.0 or later), or use the
[MCP server](mcp.md)'s `audit_source` tool with `to`.

## No change plan or contract check

In 3.0.0 the Action makes no [change plan](change-plans.md) and has no
contract check step. Run `llm-preflight CONFIG --change-plan` and
`llm-preflight CONFIG --contract-check` in a step of your own that installs the
package.

## Keep the pin current

The bundled retirement rows go stale 30 days after their review date, and
official price rows follow the same rule from their own review dates. Stale
data is a warning: `--ci` exits 3 and `--pricing-check` exits 1 for it only
with `--require-fresh-data`, but from day 91 after its review a retirement row
makes `--ci` exit 3 without the flag. The Action runs the doctor and dry-run with
`--json` and without `--ci`, so it prints no expiry notice and never exits 3
for a stale retirement row. With a `package-version` up to 2.32.6, a stale
price row turns it red through the `--pricing-check` step (exit 1). Run
`llm-preflight benchmark.json --doctor` locally or in your own CI to read
`snapshot.valid_until` (the oldest selected row's review date plus 30 days)
and the notice printed during its last 7 days.

Pin the Action by commit SHA with the release tag as a trailing comment, because a tag is a moving reference. Dependabot moves the SHA and its tag comment together but not the `package-version` input. A tag's
`action.yml` defaults to the package version of the release before it
(for example `v2.34.1` defaults to the release before it), so a pin without `package-version` installs the previous
release and its data expires a release earlier. Keep `package-version` in
your workflow, set to the tag's version, and bump both together:

```yaml
# .github/dependabot.yml
version: 2
updates:
  - package-ecosystem: github-actions
    directory: /
    schedule:
      interval: weekly
```

```yaml
steps:
  - uses: feronovak/llm-preflight@9d88033ba046c2b13527d4f5f04b85b204072271 # v2.34.1
    with:
      config: benchmark.json
      package-version: "2.34.1"
```

Dependabot's pull request changes the tag; edit `package-version` in that pull
request to the same version.

## Paid smoke is opt-in

The action's dry-run step fails when a configured limit is broken, as the
CLI `--dry-run` exits 2 with the live run's error. It also fails for a config with
`prompts` but no `prompt` and no `profiles`, such as a `draft-contract` draft: the
action takes no prompt name, so set `profiles` to the prompts to run. Only set `run-paid: "true"`
after a person has reviewed the dry-run bounds and approved the spend. Supply credentials through GitHub Secrets or an approved
environment; do not commit an environment file or put a key in action inputs.

The optional `env-file` input names an environment file for the paid smoke and
is passed to `--env-file`. It has no effect on the no-spend checks; keep the
credentials in GitHub Secrets rather than in a file in the repository.

```yaml
steps:
  - uses: actions/checkout@34e114876b0b11c390a56381ad16ebd13914f8d5 # v4.3.1
  - uses: feronovak/llm-preflight@9d88033ba046c2b13527d4f5f04b85b204072271 # v2.34.1
    with:
      config: benchmark.json
      package-version: "2.34.1"
      run-paid: "true"
    env:
      OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}
```

If the run is cancelled or times out during the paid smoke, the job summary
says that provider requests may already have been billed.

The paid path is a one-repetition smoke with no saved result. The action
temporarily captures its JSON result, appends the privacy-filtered report to
the GitHub job summary, then removes the temporary file. The summary omits
prompts, responses, credentials, paths, host details, and custom run labels.
Read the [agent decision contract](../reference/decision.md)
and [pricing and safety guide](../guides/pricing-and-safety.md) before using it
for a live integration change.

## Retirement fix pull request

`mode: retirement-pr` (from 2.27.0) turns a retiring model ID into a draft
pull request instead of running the preflight checks. Set up and approval are
in the [retirement fix pull request guide](../guides/retirement-fix-pr.md); the
[workflow template](../../examples/github-actions/retirement-fix-pr.yml) has
two jobs, `prepare` and `approved-check`. Bedrock model IDs are neither edited
nor listed.

| Input | Default | In mode `retirement-pr` |
|---|---|---|
| `mode` | `preflight` | `retirement-pr`; any other value exits 1 |
| `source` | `.` | directory whose literal model IDs are replaced |
| `token` | `${{ github.token }}` | the token `gh` uses to read, open and update the pull request |
| `config` | `benchmark.json` | the contract the replacement is checked against; a missing file leaves the pull request an inconclusive draft |
| `env-file` | empty | passed to `--env-file` for the approved check; empty loads no env file |
| `package-version` | see above | must be 2.27.0 or later |

`run-paid`, `attest` and `sign` with `retirement-pr` exit 1. In the default
mode, every other input keeps the meaning described above. Turn on **Allow GitHub
Actions to create and approve pull requests** in the repository settings. A
pull request opened with `GITHUB_TOKEN` starts no other workflow. The
`prepare` job passes `--allow-dirty` when the installed package has it, so a
file changed by an earlier step does not stop it. The paid
check runs only on a comment `/llm-preflight approve requests=N max-usd=X
plan=<8 hex>` from an owner, member or collaborator with write access to the
repository, on the open `llm-preflight/retirement-fix` pull request of the same
repository; the Action never merges. A pull request from a fork is never taken
for that one, even with the same branch name. A later approved check that does
not pass, or during which that head moves, turns a ready pull request back into
a draft; a moved head ends the job with exit 1. So does a failed pull request
edit or head read after the check: the step tries to turn the pull request back
into a draft, and says in the log and job summary when the pull request may
still be marked ready. A cancelled check says in the
job summary that provider requests may already have been billed. An interrupted
paid check (exit status 128 or higher) ends the step with that status before it
touches the pull request, so a pull request that an earlier approval marked
ready is not turned back into a draft. Check its state by hand.

## Proof of preflight

From 2.22.0, two more inputs, both off by default, turn the paid smoke into a
record that a merge gate can check. With both off the Action behaves as
described above.

- `attest: "true"` needs `run-paid: "true"`. After the paid smoke it writes a
  [preflight record](../guides/proof-of-preflight.md) of the result, uploads
  it as the `llm-preflight-record` artifact, and links the
  artifact from the job summary. The result, which holds the prompts, is not
  uploaded. An artifact name is taken once per run attempt, so a further job's
  record uploads as `llm-preflight-record-<job>-<index>-<attempt>-<digest>`,
  and the failed first upload shows as an error in the log. A gate workflow
  copied from an earlier version downloads only `llm-preflight-record`;
  [update its download step](ci.md#proof-of-preflight-gate) if a run records
  more than once or you re-run record jobs. A job holds one `attest` step: a
  second one stops with exit 2 before any paid request, as does a step whose
  record already exists or whose record directory cannot be created or written. A failed or
  inconclusive run whose record is written is recorded as such, and the step
  keeps the run's exit code. If `attest` refuses to write the record after the
  paid smoke, the step exits 2 whatever the smoke's exit code was, and no record
  is uploaded or signed. The paid smoke is a default `--smoke` run, one
  repetition per prompt, so the record's selection is `--smoke` and a gate
  for it takes `--smoke`. The record names the GitHub Actions run that made
  the result, and this repository is the only one whose gate counts it. Use
  `package-version` 2.22.0 or later: an older package's result records
  neither its selection nor its run, so the record is local and the gate
  never passes it.
- `sign: "true"` needs `attest: "true"`. It also signs the record with
  `actions/attest`, using the record's test-result predicate, so
  `gh attestation verify --signer-workflow` can check that this workflow, on
  the branch it ran on, produced it. The job needs `id-token: write` and `attestations: write`. Signing is
  available for public repositories, and for private or internal ones on
  GitHub Enterprise Cloud.

The Action pins `actions/upload-artifact` and `actions/attest` to commit
SHAs. This workflow records the contract on each push to `main`. For a pull
request that changes the contract, a maintainer starts it from `main` with
the pull request's head commit as `commit`; it then checks that commit's
configuration with the workflow and credentials of `main`. The protected
environment's required reviewers approve each paid run.

The workflow below uses `v2.34.1` with `package-version` `2.34.1`. The older `v2.22.1` release tag retains the `2.22.0` default; explicit package pins also make older tag behavior clear.

```yaml
name: LLM preflight record
on:
  push:
    branches: [main]
    paths: [benchmark.json]
  workflow_dispatch:
    inputs:
      commit:
        description: "Pull request head commit to record (empty: main)"
        required: false
permissions:
  contents: read
  id-token: write      # sign: "true" only
  attestations: write  # sign: "true" only
jobs:
  record:
    runs-on: ubuntu-latest
    environment: llm-preflight-paid  # required reviewers approve the spend
    steps:
      - uses: actions/checkout@34e114876b0b11c390a56381ad16ebd13914f8d5 # v4.3.1
        with:
          ref: ${{ inputs.commit || github.sha }}
          persist-credentials: false
      - uses: feronovak/llm-preflight@9d88033ba046c2b13527d4f5f04b85b204072271 # v2.34.1
        with:
          config: benchmark.json
          package-version: "2.34.1"
          run-paid: "true"
          attest: "true"
          sign: "true"
        env:
          OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}
```

Save it as `.github/workflows/llm-preflight-record.yml`; the
[gate workflow](ci.md#proof-of-preflight-gate) looks for that file name and
counts only its runs on `main`. List every file that shapes the contract
under `paths`, such as prompt or schema files, or drop the filter. Drop `sign`
and both write permissions on a private repository without GitHub Enterprise
Cloud.

Review a pull request's configuration before you start a run with its
`commit`: that run sends the provider credentials wherever the pull request's
routes point. A changed `base_url` sends the key to another host, and a
changed `api_key_env` can send any variable of the job, such as the token the
signing step uses. Approve the environment only for a diff you have read.

The run also trusts the code in the checkout, which sits in the job that holds
those credentials. Action versions up to 2.29.3 run Python from the checkout,
so a pull request's own `json.py`, `pip/` or `llm_preflight/` runs with them
and can write a passing record that the job then signs. Later versions keep the
checkout off Python's import path: every Python step runs with
`PYTHONSAFEPATH` set and ignores the job's `PYTHONPATH`. Any other step you add
that runs files from the checkout still runs the pull request's code, so read
the whole diff, not only the configuration.

A record is only as trustworthy as the workflow that produced it: whoever can
edit this workflow or approve the environment can produce a passing record.
Verify signed records with `gh attestation verify RECORD --repo OWNER/REPO
--signer-workflow OWNER/REPO/.github/workflows/llm-preflight-record.yml
--source-ref refs/heads/main --predicate-type
https://in-toto.io/attestation/test-result/v0.1`, as the
[gate workflow](ci.md#proof-of-preflight-gate) does; a dispatched run for a
pull request also runs from `main`.

It doesn't certify production behaviour. It proves the check was done.
