# Release workflow

This page is for maintainers and contributors who need to know what a release
does after the tag. It covers the jobs of `.github/workflows/release.yml`, the
registry recovery path and where the pinned versions live.

## What a release runs

Publishing a GitHub release for a `v*` tag starts the `release` workflow. The
jobs run in this order:

1. `build` checks that the tag equals `v<__version__>`, runs
   `make release-freshness`, builds the wheel and sdist and uploads them.
2. `pypi-publish` publishes them to PyPI. It runs in the `pypi` environment,
   which has no required reviewers, so no person approves it after the tag (see
   [Decisions](../DECISIONS.md)): the maintainer's `v*` tag approves a manual
   release, and `AUTO_RELEASE` being `on` approves an automatic one. It is the
   only job with a PyPI trusted-publishing identity.
3. `mcp-registry-publish` publishes `server.json` to the MCP Registry. It needs
   `pypi-publish` and runs only for `v*` tags. It has no environment, so it
   adds no second approval; the `pypi-publish` job already gates it.

`mcp-registry-publish` waits until PyPI serves the released version, downloads
`mcp-publisher`, checks its SHA-256 against the value pinned in the workflow,
logs in with `mcp-publisher login github-oidc` and runs
`mcp-publisher publish server.json`. GitHub OIDC replaces a stored token: the
job alone holds `id-token: write`, and the workflow-level permission stays
`contents: read`.

## If the registry publish fails

The job turns red and PyPI stays published. Open the run and choose
**Re-run failed jobs**: that reruns only `mcp-registry-publish`, with no new
approval. The registry rejects a version it already has, so a rerun after a
successful publish fails; the job does not retry on its own. If the rerun
cannot succeed, run `mcp-publisher login github` and
`mcp-publisher publish server.json` by hand from a checkout of the tag.

## Version stamp

Release prep sets the build's version with one command:

```bash
python3 scripts/stamp_version.py X.Y.Z
```

It writes `llm_preflight/__init__.py`, `pyproject.toml`, `server.json` and both
plugin manifests under `plugins/llm-preflight/`. If one of them lacks its version
line, it writes nothing. It leaves the changelog, the README and the
[published-version pins](#where-the-pins-live) alone.

Only the README names the version it describes, in its `As of` line. The release
prep updates that line. Other pages carry `Last reviewed` alone, and its date
moves when someone reads the page against the source.

Every release candidate is rated with the
[build quality rating](build-rating.md). Keep the report and its evidence
locally; contributors are not asked to rate their pull requests.

## Where the pins live

- `MCP_PUBLISHER_VERSION` and `MCP_PUBLISHER_SHA256` in the
  `mcp-registry-publish` job. To update the tool, download the release asset,
  compute its `sha256sum` yourself and change both values in one commit.
- `requirements/ci.lock` and `requirements/release.lock`: exact pins with a
  sha256 for every file PyPI lists, installed with `--require-hashes`. After
  changing a pin, run
  `python3 scripts/lock_hashes.py requirements/ci.lock requirements/release.lock`.
  Both locks pin the same `setuptools` as `[build-system]` in
  `pyproject.toml`, because builds run with `--no-isolation`; change all three
  together.
- The published package version, every site below. A pin PR changes all of
  them; `tests/test_distribution.py` fails when one disagrees with the
  `action.yml` default. Find them again after a release with
  `grep -rn "<current version>" --exclude-dir=.git .`.
  - `action.yml` (`package-version` default, and `PINNED_VERSION` with
    `PINNED_SHA256` in the install step). The hash is the wheel's, from
    `https://pypi.org/pypi/llm-preflight/<version>/json` after `published`;
  - `examples/github-actions/preflight.yml` and
    `examples/github-actions/retirement-fix-pr.yml`;
  - `docs/automation/github-action.md`, `docs/automation/ci.md` and
    `docs/automation/mcp.md`;
  - the Action commit SHA in `examples/github-actions/retirement-fix-pr.yml`
    and `docs/automation/github-action.md`: the pin PR changes it together with
    the `# vX.Y.Z` comment, taking it from `git rev-parse vX.Y.Z^{commit}`
    after `published`;
  - `docs/getting-started/project-integration.md`;
  - `docs/guides/native-providers.md`;
  - the pinned-version assertions in `tests/test_distribution.py` and
    `tests/test_package.py`; `tests/test_documentation.py` reads the pin from
    `action.yml`.

  `docs/guides/observed-model-comparison.md` names an older version on purpose
  (a past measured run); leave it. The release-tag history in
  `docs/automation/github-action.md` is prose, so the test ignores it.

The Action smoke workflow (`.github/workflows/action-smoke.yml`) passes no
version. It installs the `action.yml` default, so a pin PR changes nothing
under `.github/`.

## Automatic maintenance releases

A release that only refreshes model data is tagged and published without a
manual step. This section describes the two release paths and the check that
chooses between them.

### Two paths

- **Data-only release.** `.github/workflows/auto-release.yml` classifies the
  range, tags it and publishes it, as described below. It acts only while the
  repository variable `AUTO_RELEASE` is `on`; otherwise it reports its verdict
  in the run summary and stops.
- **Any other release.** No tag is created. The maintainer tags the release and
  publishes it as before, and `release.yml` runs after the GitHub release.

### What qualifies

A release qualifies when every change since the previous `v*` tag is one of:

- rows and review dates in `llm_preflight/data/models.json`, modified in place
  (not added or renamed), as strict JSON with the same `schema_version` and only
  known row keys and types. A change to `pricing.py`, `retirements.py` or
  `model_data.py` needs a manual tag;
- the version files, as a patch bump of the previous tag: `pyproject.toml`,
  `llm_preflight/__init__.py`, `server.json` and the Codex and Claude Code plugin manifests,
  all naming the same version, with a dated `CHANGELOG.md` heading for it;
- the data documentation: `docs/data/`, the measured-model images and guides
  (`observed-model-comparison.md`, `current-snapshots.md`), `visual-assets.md`,
  `docs/DOCMAP.md`, `docs/index.md`, `README.md` and the data tests
  (`test_pricing.py`, `test_retirements.py`, `test_model_updates.py`,
  `test_documentation.py`, `test_package.py`);
- substituting the previous release's version in `action.yml`, `examples/`,
  other documentation pages and `tests/test_distribution.py`, and the
  `PINNED_SHA256` value in `action.yml` that moves with a pin.

A pin PR must stay a pure substitution. Each changed line differs from the
base only in versions and, on the Action's own pin
line, its 40-hex commit SHA. Every new version equals the version of the tag
the range starts from, every new SHA equals the commit of that tag, and on
that line the SHA and the `# vX.Y.Z` comment move together: changing one
without the other, or changing any other action's SHA, falls back to a manual
tag. The one other value that may change is the 64-hex `PINNED_SHA256` in
`action.yml`, and only when `PINNED_VERSION` changes too; the classifier does
not check that it is the wheel's hash. Write pinned text so it names the current
pin and nothing else: do not add or move an older version (for example a history
of earlier release defaults), because that would make the next range fail the
check.

Any other change does not qualify, including a new feature, a `Breaking:`
change of behaviour, anything under `.github/` or `scripts/`, and a dependency
change. The classifier reads the new version's section of `CHANGELOG.md` and
rejects a `Breaking:` entry anywhere in it, even for a pure data change such as
a price correction; an entry in an older section does not matter. Such a
release keeps the maintainer's `tag`.

### How the check works

`scripts/release_classify.py --base <tag> --head <sha>` decides from the diff,
without judgement. It prints JSON with `qualifies`, `base`, `head`, `version`
and `reasons`, and exits 0 when the range qualifies, 1 when it does not and 2
on an error such as an unreadable range or a file that does not parse.

It reads the base and head versions of the data file as strict JSON (no
duplicate keys, no `NaN`) and checks every key and value type against the row
shapes written in the script. A deleted, added or renamed data file does not
qualify.

The workflow runs the classifier from the base tag, never from the head, so a
range cannot approve its own rules. The first release that contains the
classifier is therefore still tagged by the maintainer.

### What the workflow does

1. It starts when the `tests` workflow succeeds for a push to `main`. Its
   first step requires the commit to be an ancestor of `refs/remotes/origin/main`, because a
   tag or branch named `main` would otherwise match the trigger. It continues
   only when that commit changed the `pyproject.toml` version: the merged
   release-prep commit, which has already passed review.
2. It waits up to 20 minutes for the seven required checks on that commit.
3. It runs the base tag's classifier. A base tag that has no classifier, or a
   range that does not qualify, ends the run with the reasons in the summary
   and no tag.
4. For a qualifying range, the `release` job runs in the `auto-release`
   environment, which only `main` can use. It mints a short-lived token from
   the maintainer's GitHub App (`contents: write` only) and uses it for one
   thing: creating the tag `vX.Y.Z` at that exact commit; an existing tag that
   points elsewhere fails the job. Every other step uses the workflow token.
   The job then dispatches `testpypi.yml` and waits for it, creates the GitHub
   release from the `CHANGELOG.md` section, and dispatches `release.yml` on the
   tag. `release.yml` publishes to PyPI and the MCP Registry as for a manual
   release. A release or a run created with the workflow token does not start
   other workflows by itself, which is why the two dispatches exist. Only the
   App can create the tag, so only code on `main` can start this path.

`release.yml` runs from a manual dispatch only on a `v*` tag; on a branch its
`build` job is skipped. A dispatched run also fails before it builds anything
unless two guards hold: the tagged commit is an ancestor of `main`, and a
GitHub release exists for the tag (a read-only check with the workflow's
`contents: read` token). The workflow that creates the release does so before
it dispatches. A release published on GitHub is not subject to these guards.
Both paths still check that the tag equals the package version.

The first release that contains the classifier is tagged by the maintainer,
because its base tag has no classifier. Automatic releases start with the one
after it.

### If an automatic release fails

A failure after the tag leaves the tag in place and publishes nothing more.
Do not re-run the `release` job after `testpypi.yml` has uploaded: it
dispatches `testpypi.yml` again, and that upload fails because the version
already exists. Recover by the step that failed:

- `testpypi.yml` red: re-run its failed jobs. Once it is green, continue with
  the next item.
- TestPyPI green but no GitHub release or no `release.yml` run: create the
  GitHub release for the tag by hand. Publishing it starts `release.yml`
  through the release event, as for a manual release.
- `release.yml` red: re-run its failed jobs; the registry step has its own
  recovery path above.

A failed job before the tag (checks not green, classifier error) creates
nothing: fix the cause and re-run the failed `auto-release` run, or tag by
hand.

### Maintainer steps

These are settings the workflow cannot change and this page does not verify.
They are the maintainer's own steps:

- Create a GitHub App with the repository permission `contents: write` and
  nothing else, and install it on this repository only.
- Add the App as a bypass actor on the ruleset that restricts `v*` tag
  creation. Update and deletion stay blocked for everyone, so release tags stay
  immutable. Do not give any other identity, including the GitHub Actions app,
  a creation bypass.
- Create the `auto-release` environment, restrict its deployment branches to
  `main`, and store the App's client ID and private key in it as the secrets
  `AUTO_RELEASE_APP_CLIENT_ID` and `AUTO_RELEASE_APP_PRIVATE_KEY`.
- Set the repository variable `AUTO_RELEASE` to `on`. Until then the workflow
  only reports its verdict.
- The `pypi` environment has no required reviewers by design; an environment
  reviewer would stop an automatic release at the PyPI job waiting for
  approval.
