# Reviewable report gallery

Run these commands from the root of a repository checkout. These
schema-version-1 result fixtures are synthetic. They contain no prompts,
responses, credentials, or live provider measurements. Rebuild the offline HTML
reports with the installed CLI:

```bash
python3 -m llm_preflight report examples/reports/schema-baseline.json \
  --output /tmp/schema-baseline.html
python3 -m llm_preflight report examples/reports/schema-break.json \
  --output /tmp/schema-break.html
python3 -m llm_preflight report examples/reports/cheaper-candidate-fails.json \
  --output /tmp/cheaper-candidate-fails.html
python3 -m llm_preflight report examples/reports/latency-cost-change.json \
  --output /tmp/latency-cost-change.html
```

Open each file in a browser. The first pair shows an accepted output changing
into a schema failure. The candidate report compares an incumbent with a
cheaper candidate that fails the same contract. The final report shows a
compatible baseline comparison that flags latency and cost regressions.

All values are invented to demonstrate report behavior. They are not model
rankings, provider claims, or evidence from a paid run.

## Try the merge gate without a provider

From the repository root, run this offline check. It reads the example
configuration and searches the gallery for CI records; it does not load
credentials or contact a provider:

```bash
python3 -m llm_preflight gate examples/project-integration/support-routing.json \
  --repository "${GITHUB_REPOSITORY:-acme/app}" --records examples/reports --json
```

Expected result: `decision: blocked`, `reason_code: no_record`, exit code `1`.
This nonzero exit is intentional. In a shell with `set -e`, run the command
on its own or handle that expected status before continuing.

A passing rendered report does not make this gate pass. These synthetic
fixtures carry no provenance and cannot be attested. A mock run also stays
inconclusive; neither is a substitute for a fresh passing CI record.

For a real contract, follow [proof of preflight](../../docs/guides/proof-of-preflight.md):
review the no-spend plan, explicitly approve the bounded live check, and
generate the record in the same CI run. Protect the record and gate workflows.
For signed records, run `gh attestation verify` before `gate`; the gate itself
does not authenticate signatures. No live run or CI setup is performed by
this gallery.
