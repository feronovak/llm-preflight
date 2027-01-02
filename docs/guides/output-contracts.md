# Custom contract tests

Built-in tests answer whether a model is basically usable. Custom contract tests
answer the migration question that actually matters:

> Will the candidate model still satisfy the rules our feature depends on?

Write a small contract before approving a model change. Start with the outputs
your code, users, or downstream systems cannot safely handle being wrong.

```text
quick migration check → custom contract → repeated comparison → approve
```

## The smallest useful contract

A custom test has a name, one representative prompt, and a deterministic rule.
Keep it short and specific. A good first contract catches a failure that would
otherwise break production.

```json
{
  "name": "ticket-extraction",
  "description": "Extract fields required by our support workflow.",
  "system_prompt": "Return only valid JSON.",
  "prompt": "Urgent: payments are failing in Checkout.",
  "validation": {"contains": "priority"}
}
```

Put one or more of these objects in the top-level `prompts` list of your
benchmark config. Preview one by name without generation:

```bash
llm-preflight benchmark.json --tests ticket-extraction --dry-run
```

To compare a current model and a candidate, put both models in `models`. The
same contract runs against both, so the result tells you whether the candidate
can replace the incumbent for that rule.

## Start with these runnable examples

From a **source checkout**, these examples use the local `mock` provider and
make no provider requests. Each local test passes but the benchmark is
intentionally inconclusive (exit `3`). Run one to see the result:

```bash
llm-preflight examples/custom-contracts/ticket-extraction.json --no-save --no-env-file
llm-preflight examples/custom-contracts/intent-routing.json --no-save --no-env-file
llm-preflight examples/custom-contracts/content-rule.json --no-save --no-env-file
```

Each example also carries accepted and rejected fixtures, so the contract
check proves the rule without a provider:

```bash
llm-preflight examples/custom-contracts/ticket-extraction.json --contract-check
```

Then copy an example to your project, replace `local-example` with your current
and candidate models, and replace the prompt and expected rule with a real case.

| Example | Protects | Deterministic rule |
|---|---|---|
| [`ticket-extraction.json`](../../examples/custom-contracts/ticket-extraction.json) | JSON extraction for a downstream workflow | JSON shape, required fields, and allowed priority values |
| [`intent-routing.json`](../../examples/custom-contracts/intent-routing.json) | Exact routing to a queue or action | A full-response regular expression |
| [`content-rule.json`](../../examples/custom-contracts/content-rule.json) | A required term or statement in a response | Required text fragment |

## Choose the right rule

Use the strictest rule that expresses your requirement:

| Requirement | Validation |
|---|---|
| A fixed label or exactly one allowed answer | `exact` trims the response and ignores case; for strict matching, use a `regex` such as `"^billing$"` |
| A required phrase, identifier, or citation | `contains` |
| A stable structured payload | `json_schema` |
| Any JSON object or array | `json_object` or `json_array` |
| A JSON array with a fixed number of items | `json_array` plus `exact_count` |
| One of several controlled labels | `allowed_values` |
| A numeric-only output, optionally with tolerance | `numeric_answer` and `numeric_tolerance` |
| A response with a hard size limit | `max_chars` |
| Plain text without Markdown formatting | `no_markdown` |
| A flexible user-facing response | Start with `contains`, then add a human review case if wording matters |

Do not validate an open-ended answer with exact text unless the exact text is
truly a product requirement. That creates false failures from otherwise valid
wording changes. Conversely, do not use a loose `contains` rule for an output
your code parses—validate the JSON structure instead.

Rules in one `validation` object are combined: every supplied rule must pass.
Merge the following `validation` field into your existing config, keeping its
other fields. It accepts a raw JSON array with two items, at most 240 characters:

```json
{
  "validation": {
    "json_array": true,
    "exact_count": 2,
    "max_chars": 240
  }
}
```

`no_markdown` rejects fenced blocks, headings, and list formatting. `max_chars`
counts the response exactly as received, including whitespace. `allowed_values`
matches a whole response without regard to case or surrounding whitespace.
A reply whose stop or finish reason marks it as refused, cut short or filtered,
or as a tool call, is a failed request before validation (see
[results](../reference/results.md)). Every validation also rejects an empty or whitespace-only response.

## A production JSON contract

The output validator accepts only `type`, `properties`, `required`, `items`,
`minItems`, `maxItems`, `enum`, boolean `additionalProperties`, and inclusive
numeric `minimum`/`maximum`. Every node requires a supported type;
unsupported keywords are configuration errors, including rules inside nested
objects and arrays. On objects, `additionalProperties: false` rejects keys not
declared in `properties`; omission or `true` permits them. Numeric bounds apply
to number/integer fields, require finite values, and include both endpoints.
Schema-valued additional properties and exclusive bounds are unsupported.
Canonical tool-schema linting has a separate subset.

Enum equality follows JSON value types recursively: boolean `true` is distinct
from numeric `1`, including inside objects and arrays. Numerically equivalent
`1` and `1.0` match; object key order does not matter, and array order does.
The parser rejects non-JSON `NaN` and `Infinity` constants and exponents that
overflow the finite numeric range under every parsing policy, including when
an object field has no numeric schema rule. Decimal values that would round to
a different number are rejected; oversized integers fail safely. Prose parsing
will skip a malformed outer JSON value rather than accept one of its nested
objects as a separate result.

For a confidence field, use `{"type":"number","minimum":0,"maximum":1}`.
Pair it with positive fixtures at the boundaries and negative fixtures such as
confidence `2`. A generic schema still needs a case-specific expectation to
detect a wrong route for a particular ticket.

Use a JSON Schema subset when your code needs fields and types, not just valid
JSON. This is a complete prompt object:

```json
{
  "name": "ticket-contract",
  "description": "Production ticket extraction contract.",
  "system_prompt": "Return only valid JSON with no Markdown.",
  "prompt": "Urgent: payments are failing in Checkout.",
  "presets": ["structured"],
  "request": {"temperature": 0, "max_output_tokens": 200},
  "validation": {
    "json_schema": {
      "type": "object",
      "required": ["product", "priority"],
      "properties": {
        "product": {"type": "string"},
        "priority": {"type": "string", "enum": ["high", "medium", "low"]}
      }
    }
  }
}
```

Preview a small comparison without generation:

```bash
llm-preflight benchmark.json --tests ticket-contract --smoke --dry-run
```

**Paid requests:** after reviewing and authorizing that plan, run:

```bash
llm-preflight benchmark.json --tests ticket-contract --smoke
```

When the candidate passes, choose a reviewed repetition count and preview the
full plan before deciding whether the sample supports a cost or latency comparison:

```bash
llm-preflight benchmark.json --tests ticket-contract --dry-run
```

**Paid requests:** only after separately authorizing this plan, execute
`llm-preflight benchmark.json --tests ticket-contract`.

## Match the deployed JSON parser

The default JSON validators (`json_schema`, `json_object`, `json_array`, and
`exact_count`) require raw JSON. That is the right choice
when the application sends the model response straight to `json.loads` or an
equivalent strict parser. If the deployed consumer accepts one complete fenced
JSON block, make that acceptance explicit instead of treating a fenced response
as a model-quality failure:

```json
{
  "validation": {
    "json_schema": {
      "type": "object",
      "required": [
        "product"
      ]
    },
    "allow_fenced_json": true
  }
}
```

This mode accepts raw JSON or exactly one ` ```json ` (or untagged ` ``` `)
block, including when prose surrounds that block. It deliberately rejects
multiple blocks and unfenced JSON objects in prose, because preflight should not
guess which payload a production parser would consume. Failed-response artifacts
record `json_parsing_policy` alongside the retained response preview.

To make the deployed consumer explicit, declare its parsing profile. The
benchmark remains strict unless `allow_fenced_json` is set. Results identify
responses accepted by the consumer as contract-only failures; conversely, a
response rejected by the declared consumer fails the run even if the configured
validator accepts it:

```json
{
  "validation": {
    "consumer": "fenced_ok",
    "json_schema": {
      "type": "object",
      "required": [
        "product"
      ]
    }
  }
}
```

Supported consumers are `raw_json`, `fenced_ok`, `prose_tolerant` (exactly one
JSON value embedded in prose), `first_fenced_block`, and `first_json_value`.
The latter two intentionally select the first complete fenced block or JSON
value respectively, so use them only if the deployed consumer behaves the same
way. This is a declaration, not permission for LLM Preflight to execute
application code.

When an object contains an unordered list whose values must be unique, use
`json_set` instead of comparing array order:

```json
{
  "validation": {
    "json_set": {
      "key": "exclude",
      "expected": [
        2,
        3,
        4
      ]
    }
  }
}
```

## Golden answers

Use `golden` for a deterministic known-answer case when structure alone is not
enough to rank candidates:

```json
{
  "validation": {
    "golden": "billing"
  }
}
```

It compares case-insensitively after trimming whitespace, then reports
per-profile `golden_accuracy` and expected-versus-observed confusion counts.
Use it for stable labels and known answers; open-ended semantic grading remains
outside the deterministic preflight contract.

## Prove the contract locally

Add accepted and rejected response fixtures to test a deterministic validator
before spending on a provider. This catches a contract that is too weak to
reject a known bad response, or too strict to accept the response your consumer
needs. The command does not load credentials or contact a provider.

```json
{
  "validation": {"json_object": true},
  "validation_fixtures": [
    {"name": "object is accepted", "response": "{}", "expect": "pass"},
    {"name": "array is rejected", "response": "[]", "expect": "fail"}
  ]
}
```

```bash
llm-preflight benchmark.json --contract-check
```

When a fixture expected to pass fails, the output names the fixture, the rule
that rejected it and the validator's error, for example
`allowed_values: response was not an allowed value`. It does not show the
fixture's response, nor the name of a property that `additionalProperties`
rejects; for that error it names the object in your schema that holds the
property. Open the fixture in your config to read them. The error can quote your
own rule, such as the text `contains` requires.

If the integration declares callable tools, add canonical `tools` entries with
`name`, `description`, and object-shaped `parameters`. `--contract-check`
rejects names and JSON Schema features that are not portable in this local
subset. It validates declarations only; it does not exercise a tool call.

Top-level `tools` entries stay local and are never sent to a provider.
`request.provider_options` is different. The `moonshot`, `minimax`, `mistral`,
`meta`, `cohere`, `foundry` and `bedrock` routes, and `provider: openai` with
`adapter: openai_responses`, refuse these keys there before any request,
whatever their value: `tools`, `functions`, `web_search_options`,
`search_parameters`, `enable_search`, `plugins`, `mcp_servers` and
`data_sources`. Other routes forward `provider_options.tools`, among them the
generic, `anthropic` and `gemini` routes, `openai` Chat Completions, `zai`,
`deepseek`, `qwen` and Responses on a provider other than `openai`, so a model
that answers in text is still checked. Preflight reads text only and never runs
tools: a response that returns a tool call fails as a request error, even when
it also carries text.

A prompt without its own `validation` takes the top-level one, also when it is
run with `--tests` or listed in `profiles`. Write `"validation": {}` on a prompt
that should only return some text.

For a configuration with a `prompts` list, put the fixtures inside the prompt
they test, beside that prompt's `validation`. Fixtures at the top level test
only the top-level `validation`, and a fixture list with no validator at its
own level is rejected.

## Keep generated contracts in sync

When an application assembles prompts dynamically, keep the prompt builder and
its parser contract in that application. A small application-owned generator can
write an ordinary LLM Preflight JSON config from those sources, then commit the
generated config for review. LLM Preflight intentionally does not import or run
arbitrary application code.

Treat the generated JSON like any other config: validate it without generation
before a paid run, and add a project test that regenerates it in a temporary
path and compares it with the committed file.

```bash
python scripts/generate_benchmark.py
llm-preflight generated-benchmark.json --dry-run --json
```

Use `prompt_file` for large static prompt text. For dynamic prompts, let the
application generator own fixture selection and any mapping from its parser to
the JSON Schema subset. This preserves one source of truth without giving the
CLI permission to execute project code.

## Keep contracts useful

- Use real but non-sensitive examples drawn from production failure modes.
- Keep prompts and expected output in version control when they are safe to
  share; otherwise keep the config and result directory private.
- Add a case when a real incident reveals a missing rule.
- Do not promote a model merely because it passes `--migration-check`; that
  verifies basic response behaviour, not your feature contract.
- Use `--dry-run` before every paid test and `--pricing-check` when cost matters.

See [Configuration](../reference/configuration.md) for every supported field and
[Tests, pricing, and safety](pricing-and-safety.md) for validation and data
handling guidance.
