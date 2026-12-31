# Contributing

## From clone to one passing test

You need Python 3.10 or newer, Git and `make`. Some tests of the GitHub Action
also need `jq` on your `PATH`. Fork the repository if you plan to open a pull
request.

```bash
git clone https://github.com/feronovak/llm-preflight.git
cd llm-preflight
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -e ".[dev]"
make test-one TEST=tests/test_catalog.py::test_openrouter_normalization_and_limit
```

The last command ends with `1 passed`. Unit tests use deterministic mocked
provider responses and must not require API keys or network access.

## Development workflow

This project follows a strict red/green/refactor loop:

1. Add the smallest test describing the externally observable change.
2. Run it with `make test-one TEST=path::test_name` and confirm it fails for the
   expected reason.
3. Implement the smallest production change that makes it pass.
4. Run the tests near your change, then `make test`. CI runs the full suite and
   must be green before a merge.
5. Refactor only while the tests stay green.

Provider changes must include mocked protocol fixtures. Live requests may be
used as optional verification, but never as part of the unit suite.

Install the additional tools before audit or package checks:

```bash
python3 -m pip install -e ".[audit,release]"
make audit
make package
make check-dist
```

## Code map

- `llm_preflight/cli.py` owns the command table, the error handling every
  subcommand shares, and the main command's arguments; `commands/` holds the
  commands, with the main one in `commands/run.py`, `--audit-source` in
  `commands/audit.py`, and the helpers several use in `commands/common.py`.
- `runner.py` owns benchmark orchestration, validation application, and saved
  artifacts; `metrics.py` summarizes samples.
- `reporting.py` owns result text: run reports, audit, dry-run, `verify` and
  `gate` output and saved-result renderers.
- `client.py` owns provider adapters, request translation and reply timing.
- `transport.py` owns HTTP attempts, retries and error masking.
- `workload.py` groups and counts requests for planning and execution.
- `catalog.py` owns model discovery and resolution.
- `plan.py` owns the no-spend run plan, cost estimates and budget limits.
- `compare.py` compares a result with a baseline and rebuilds the config a
  replay runs; `commands/run.py` applies `--baseline`, `--diff`, `--ci` and
  `--replay`.
- `config.py` loads and checks settings and applies config modes: smoke,
  migration check, environments, model aliases and provider presets.
- `doctor.py` checks a config without a generation request; `constants.py` holds
  values several modules share.
- `profiles.py` defines built-in tests and deterministic evaluators;
  `pricing.py`, `presets.py`, `env.py`, `redaction.py`, and `security.py` are
  focused supporting modules.
- `data/models.json` holds the price and retirement rows; `model_data.py` loads
  and validates them and a user's overlay file.
- Matching `tests/test_*.py` files are the executable behavior contract.

## Lint and type debt

`ruff` runs its default rules plus complexity, simplification, bug-risk and
performance rules, and `mypy` runs in strict mode. New code has to pass them.
Lint findings that are still open are listed in `pyproject.toml`, and that list
only shrinks:

- `[tool.ruff.lint.per-file-ignores]` names each file and the codes it still
  breaks. `tests/test_lint_baseline.py` holds the number of findings per code and
  fails when the number changes, or when an entry is no longer needed. After a
  fix, lower the number and remove the entry. Do not raise a number.

A permanent exception is an inline `noqa` with its reason in a comment.

## Reporting a bug

Choose **Bug report** in the [issue chooser](https://github.com/feronovak/llm-preflight/issues/new/choose).
Include the version, a minimal mock example, expected behavior and redacted
output. Report suspected vulnerabilities or leaked credentials through the
[security policy](SECURITY.md).

## Pull requests

- The pull request template asks what changed, how to test it and what you ran.
- Keep changes focused and explain user-visible behavior.
- Include tests for bug fixes and behavior changes.
- Do not commit credentials, `.env.production`, benchmark results, prompts
  containing private data, or provider response payloads.
- Update public pricing and retirement rows in `llm_preflight/data/models.json`,
  each with an official `source_url` and an `as_of` date.
- Run `make audit` with the `audit` optional dependencies before submitting
  security-sensitive changes.
- Before a release, run `make release-freshness`; the
  [release workflow](docs/development/releases.md) page describes the jobs
  that run after the tag. The unit suite pins its clock
  to the snapshot review day, so only this target checks on the real date that
  the bundled examples are still priced and free of retired models.
- `python3 scripts/source_watch.py --previous snap.json --write snap.json --json`
  is the maintainer's nightly source watch. It fetches the official model list
  page of Anthropic, OpenAI, Gemini, xAI, Mistral, DeepSeek, Qwen, Moonshot,
  Z.ai, MiniMax and Cohere, the public OpenRouter model list, the deprecation or
  lifecycle page of each provider that publishes one (Anthropic, OpenAI, Gemini,
  Mistral, xAI, DeepSeek, Qwen, Moonshot, MiniMax, Cohere, Foundry, Bedrock) and
  every official pricing and retirement page the bundle cites (Google's
  client-rendered docs are read through their `.md` form), then reports new
  models, new providers, OpenRouter price signals, changed pages (changes to the
  page content that cites the bundle, not site chrome or other models' rows) and
  pages it could not read, each with a stable `key`. A new model carries a
  `source`: the official page it was listed on, or `openrouter`; for the eleven
  providers with a model page a model only OpenRouter lists is also marked
  `openrouter_only`. A `new-provider` finding is one OpenRouter author that no
  bundled provider or model page covers and that has at least one text model; it
  carries the author's `models` list and is a signal only, since rows come from
  official pages. A model page that lists no model ID counts as unreadable. It
  needs no API keys and never edits bundled data: a bundle change still comes
  from the official page through a normal pull request.

## Documentation and visual changes

Follow the [documentation writing guide](docs/development/documentation.md) and
[visual asset specification](docs/development/visual-assets.md). Supply executable
examples and evidence for displayed measurements. Regenerate images from their
source rather than changing numerical labels by hand.
