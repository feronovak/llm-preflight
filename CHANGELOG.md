# Changelog

All notable changes to this project are documented here.

## Unreleased

### Removed

- Breaking: `canary` (`approve`, `run`, `accept`, `compare`) is removed, with its standing approval and monthly ledger. 2.x keeps it.
- Breaking: `catalog` (`init`, `refresh`, `prepare`, `probe`, `test`) is removed, with the capability ledger and catalogue snapshot. `--catalog` stays. 2.x keeps it.
- Breaking: `models approve` and `models remove` are removed. 2.x keeps them.
- Breaking: the old name `watch-new` is removed. 2.x keeps it.
- Breaking: the old name `approve-model` is removed. 2.x keeps it.
- Breaking: `--interactive` is removed, on runs and on `init`, so `init` asks no questions. 2.x keeps it.
- Breaking: `--approve-to` is removed. 2.x keeps it.
- Breaking: `--matrix` is removed. 2.x keeps it.
- Breaking: `--changed-since` is removed. 2.x keeps it.
- Breaking: `--init` is removed; use `init`. 2.x keeps it.
- Breaking: `--profiles` is removed, also on `gate`; use `--tests`. The `profiles` config key stays. 2.x keeps it.
- Breaking: `--fail-fast` is removed; use `--stop-on any-fail`. 2.x keeps it.
- Breaking: `report --format svg` and `report --record`, the SVG preflight card, are removed. `html` and `markdown` stay. 2.x keeps it.
- Breaking: the Action with `attest: "true"` uploads the record without an SVG card.
- Breaking: the dry-run plan and MCP `dry_run_plan` no longer have `smoke_eligibility`. A model a live run refuses is now named in `configuration_warnings`.
- A removed command exits 2 with one line, and a removed flag is an unknown option. To keep a removed feature, install `llm-preflight<3`. See [removed in 3.0.0](docs/reference/cli.md#removed-in-300).

### Changed

- Breaking: `input_images` with a model on `provider: anthropic` or `adapter: openai_responses` is now refused before any request, wherever the model is listed. A run, also with `--smoke`, `--migration-check` or `--replay`, sends nothing and exits 2; before, the models listed earlier were sent their paid requests, this one was reported as failed and the run exited 1. `--dry-run`, also with `--approval-receipt` or `--verify-approval-receipt`, exits 2 where it exited 0, or 1 or 3 with `--ci` or a receipt that did not match. `--doctor` exits 1, and MCP `validate_config` returns `ok: false` and `dry_run_plan` and `run_preflight` a tool error. `migrate --output` and `retirement-pr` exit 2 and write nothing when the candidate config holds such a model, for example when `claude-sonnet-5-6` replaces `claude-sonnet-4-5-20250929`; before, both exited 0. `migrate --run` and `migrate --verify-approval-receipt` on such a candidate file exit 2 too. To fix a config, remove `input_images` or the model. See [image inputs](docs/guides/vision-inputs.md#select-a-supported-route).
- Breaking: printed output and saved results now mask a bearer token behind `Authorization=` in more forms: a quoted header name, as in `"Authorization"=Bearer abc123` or `headers["Authorization"]=Bearer abc123`, a quoted token, as in `Authorization=Bearer "abc123"`, and a space written as `%20`, as in `Authorization=Bearer%20abc123` or `Authorization="Bearer%20abc123"`. Behind `Authorization:` they now mask a quoted header name, as in `"Authorization": Bearer abc123`, a quoted token, as in `Authorization: Bearer "abc123"`, and a space written as `%20`, as in `Authorization: Bearer%20abc123`. In all these forms `%XX` escapes inside the token are masked with it. They also mask a token behind `Authorization:` from a `~` on, so `Authorization: Bearer ab~12` prints as `Authorization: Bearer [REDACTED]`, where part of the token stayed printed before. A saved config or result that holds such text changes as described for a quoted `x-api-key` value below.
- Breaking: printed output and saved results now mask a bearer token shorter than 16 characters behind `Authorization=`, so `Authorization=Bearer abc123` prints as `Authorization=Bearer [REDACTED]`. A word after `Bearer` there is masked too. Text such as `bearer token` with no `Authorization` header name prints as before. They also mask an unquoted `x-api-key` value behind a cut-off quoted one in two more forms, as `ef123` in `x-api-key: "ab x-api-key": ef123` and `x-api-key: "ab "x-api-key", ef123`. A saved config or result that holds such text changes as described for a quoted `x-api-key` value below.
- Breaking: printed output and saved results now mask a bearer token shorter than 16 characters where a quoted `Authorization` header holds it, such as `{"Authorization": "Bearer abc123"}`, `Authorization: 'Bearer abc123'` or `("Authorization", "Bearer abc123")`, also for `Proxy-Authorization` and bytes literals; before, it was printed and saved as written. A word after `Bearer` there is masked too. Text such as `bearer token` with no `Authorization` header name prints as before. They also mask an unquoted `x-api-key` value behind a cut-off quoted one, as `ef123` in `x-api-key: "ab "x-api-key": ef123`. A saved config or result that holds such text changes as described for a quoted `x-api-key` value below.
- Breaking: printed output and saved results now also mask an `x-api-key` value written as a subscript (`headers["x-api-key"] = "..."`), as a pair (`("x-api-key", "...")`) or as a bytes literal (`x-api-key: b"..."`), keeping the name, quotes, prefix and separator. Quoted text after the name in parentheses is masked, a second header name included, as in `("x-api-key", "content-type")` or `getenv("x-api-key", "default")`. `x-api-key: "ab "x-api-key":` followed by `"..."` on the next line no longer prints that value. `sk-`, `AIza`, `xai-` and `LLM_<n>_` keys with a non-ASCII letter right behind them are masked whole; before, they were printed in part or whole. `sk-SK` locale names print as before. A saved config or result that holds such text changes as described in the next entry.
- Breaking: printed output and saved results now mask a quoted `x-api-key` value, such as `{"x-api-key": "..."}`, `x-api-key: '...'` or the same with escaped quotes; before, it was printed and saved as written. The name, quotes and separator stay, and a value with no closing quote is masked to the end of its line. Text that only quotes the header name and its separator, such as `'x-api-key: ' is missing`, has the rest of that line masked. A quoted name followed by no quoted value, such as `{"x-api-key": api_key}`, prints as before. Where a config holds such text, in a prompt for example, these change. `--replay` of a result saved from it exited 0 before and now exits 2, naming the masked field, so run the config itself. `migrate --output` still exits 0, but the candidate config now holds the masked text, with a warning, where it was copied before; `migrate --run` sends that text, and refuses a candidate edited to restore it. `retirement-pr --config` writes the same masked `retirement-candidate.json` and still exits 0, with a warning in `--json` output only; the plain-text output and the pull request body do not mention it; its approved paid check now sends the masked text, where it sent the prompt as written, and an edited candidate is refused there too. `draft-contract` still exits 0, but a recorded response (`--responses`) or a JSON fixture found in the repository that holds a quoted value was used as a pass fixture or listed as a conflict, and is now skipped as looking like it holds a secret; with no pass fixture left, the draft gets a synthesized one. The MCP `draft_contract` tool now returns no draft, with an error, when the draft itself holds such text. In MCP responses, the JSON sent as text is now `structuredContent`, serialized, and is not masked a second time, so it always parses. For the clients that get that text, `structuredContent` now also masks a key that was masked only in the text, such as an `sk-` key with a non-ASCII letter right behind it.
- Breaking: printed output and saved results now mask an `sk-`, `AIza`, `xai-` or `LLM_<n>_` key, and the token after `bearer`, when a non-ASCII letter stands right in front, as in `é` or Japanese text followed by the key; before, it was printed and saved as written. Behind such a letter, text with `sk-` is masked only if a run of letters and digits after it is at least 8 long and holds both, or is at least 32 long, so words such as `Gdańsk-Sopot-Gdynia`, `påsk-helgen` or `使用sk-learn` print as before, and so does a shorter `sk-` key there. Ordinary text with such a run is masked too, such as `Gdańsk-Terminal2024`. `sk-SK` locale names print as before. A quoted `x-api-key` value on a line where an earlier value is cut off, or ends in a backslash before its closing quote, is now masked too; before, it could be printed. A saved config or result that holds such text changes as described in the entry above.
- Breaking: `pricing-refresh` now keeps your `pricing_tiers` on a model without a bundled price, also when the row has no input and output price of its own, if the tiers give every input size both prices and `pricing_metadata.source` is missing or is not a catalog or package label. Before, the live catalog price replaced them and `--write` removed them from the config. Tiers that leave some input size unpriced are still replaced and listed as a change. Tiers that an earlier `--write` removed must be restored by hand, and the row's `pricing_metadata` removed, along with the input, output and cache-write prices that `--write` saved, unless they are your own. See [pricing confidence](docs/guides/pricing-and-safety.md#pricing-confidence).
- Breaking: a saved result now keeps every `_` key that is sent or validated against, such as a schema property named `_id` or a header starting with `_`, in `source_config` and `settings.request`, so `--replay` runs the same request and check. Before, these keys were left out. `provenance.config_sha256` and `evidence_sha256` change for a config with such a key; other configs keep their values. If such a key in the request, `validation` or `tools` has a credential-like name (`_token`), its value is masked and `--replay` exits 2 and names it. Header values are always masked in a saved result, whatever their names, and `--replay` reads them from the config file. Leading underscores no longer hide a credential-like name: `_authorization` and `_apikey` are now masked in saved results and printed output, dry runs included, and are left out of the fingerprints like `authorization` and `apikey`. For a config with such a key, `config_sha256`, `contract_sha256`, `request_sha256`, `routes_sha256`, `evidence_sha256` or `source_config_sha256` can change, depending on where the key is, so make its preflight records and approval receipts again. A result saved by an earlier version lacks these keys, so run the config itself instead of replaying it. See [results](docs/reference/results.md).
- Breaking: a leading `-` or a trailing `_` or `-` no longer hides a credential-like name: a string under `-authorization`, `-apikey`, `api_key_`, `x-api-key_`, `_authorization_` or `OPENAI_API_KEY_` is now masked in saved results and printed output, dry runs included, and is left out of the fingerprints like one under `api_key`. The candidate `migrate --output` writes masks such a string too, with a warning, where it was copied before; this also holds for a name hidden by a leading `_`, such as `_apikey`. An object, list, number, boolean or `null` under such a key is masked in saved results and printed output too, so where the candidate config holds such a value other than a string, `migrate --output` now exits 2, names its path and writes no candidate, where it exited 0 before; without `--output` it still exits 0, warns and reports no candidate. Names ending in `_env`, such as `api_key_env`, stay unmasked. For a config with such a key, `config_sha256`, `contract_sha256`, `request_sha256`, `validation_sha256`, `routes_sha256`, `evidence_sha256` or `source_config_sha256` can change, depending on where the key is, so make its preflight records and approval receipts again. If such a key in the request, `validation` or `tools` has its value masked in a saved result, `--replay` exits 2 and names it, so run the config itself. Other configs keep their values. See [results](docs/reference/results.md).
- Breaking: `pricing-refresh` now keeps your own input and output price, with its cache rates and `pricing_tiers`, also when it has no `pricing_metadata.source` or a source of your own. Before, only a `user override` price was kept: the live catalog price replaced any other, kept your cache rates beside it, and `--write` saved that mix. `--write` now saves a price without metadata as `user override`, and a stale OpenRouter price with your own source is no longer told to refresh the catalog price. A price an earlier `--write` already replaced is labelled `live catalog` and cannot be recognised, so restore it by hand, and remove the row's `pricing_metadata` or set its `source` to `user override`, or the next `--write` replaces it again. See [pricing confidence](docs/guides/pricing-and-safety.md#pricing-confidence).
- Breaking: `gemini-3.5-flash` is now `retiring`, as Google's deprecations page calls it deprecated: before it was `active` and passed, now it is `inconclusive`, names `gemini-3.6-flash` as its replacement with a next command, and `--ci` on a source audit, dry run, `migrate` or `--doctor` that includes it exits 3 instead of 0 (`--doctor` still exits 1 when another check fails). `retirement-pr` now swaps this ID for `gemini-3.6-flash`; before, it left it unchanged, so a repository that runs it can get a draft pull request that edits the ID. Requests to it already route to `gemini-3.6-flash`. Record approval receipts for plans that use this ID again. See [retirements](docs/guides/retirements.md#verdicts).
- Breaking: `gpt-daybreak-blue-latest` and `gpt-daybreak-red-latest` are now `retiring`, as their OpenAI model pages call them deprecated: before they were `unknown`, now they are `inconclusive`, and `--ci` on a source audit, dry run, `migrate` or `--doctor` that includes one exits 3 instead of 0 (`--doctor` still exits 1 when another check fails). OpenAI names no shutdown date and no replacement ID, so `migrate` reports `no_named_replacement` and `retirement-pr` changes nothing. `init` for either alias now warns that it is retiring. An approval receipt recorded before for a config with one of them verifies as `mismatch` (`--dry-run --verify-approval-receipt` exits 1), so record it again. See [retirements](docs/guides/retirements.md#verdicts).
- Breaking: `draft-contract` and the MCP `draft_contract` tool now limit how much of a large model they write out: models at most 32 deep, and at most 32 lists and other wrappers such as `Annotated` around a type, and a size budget that fields, enum and `Literal` values, notes, long field names and `alias` values and long notes on rules count towards. Past a limit, a further nested model or enum, what is inside too many lists, or, once the budget is used up, a field with a long path is left out and listed under `not_inferred`. When list minimums (`min_length`, or `minItems` in a schema file) would together add more than 100,000 characters to the sample reply, counted as JSON writes them (a non-ASCII character can take 6 or more), the largest are left out until it fits, so one that adds less on its own can be left out too; its rule says so. So a newly drafted contract can accept a reply that a full one would reject. Before, everything was written, and a 756-byte file could give hundreds of megabytes of JSON. Drafts within the limits and contracts you already saved do not change. See [read limits](docs/guides/draft-contract.md#read-limits).
- Breaking: the request fingerprint, `provenance.prompts[].request_sha256` in a saved result and a preflight record, now covers every `_` key except a note directly in `request`, in `request.retry` or beside provider sections, and the fields of an input image, which still counts by its content. A schema property named `_id` under `provider_options` now counts. Before, every `_` key was left out at any depth, so `gate` could accept a record although such a setting had changed. For a config with any other `_` key the value changes, so make preflight records again: one in `provider_options` written without sections, in a provider section (also one the run does not use), in a `system_prompt` block, or deeper. Other configs keep their value. See [results](docs/reference/results.md#dry-run-plan-fields).
- Breaking: an approval receipt now notices a change to the own `request`, `presets` or `system_prompt` of a prompt that `profiles` or `--tests` selects. Before, the plan it hashes did not hold these settings, so the receipt still verified unless the change also moved a cost figure or a limit violation. The dry-run plan, `migrate --json` plan and MCP `dry_run_plan` now carry `test_breakdown[].request_sha256` for such a prompt. A receipt recorded before for a config with such a prompt selected verifies as `mismatch` (`--dry-run --verify-approval-receipt` exits 1), and `retirement-pr` approval lines for it change, so review the plan and record or approve it again. This change alone leaves other receipts valid, `--prompt` runs included. See [what the plan hash covers](docs/automation/change-plans.md#what-the-plan-hash-covers).
- Breaking: an approval receipt now notices a change to the text of a selected prompt, and to the validation rule that judges it, under `prompt`, `--prompt`, `profiles` and `--tests`. Before, the plan it hashes held neither, so the receipt still verified, and `migrate --run` could go ahead, unless the change also moved a cost figure or a limit violation. The dry-run plan, `migrate --json` plan and MCP `dry_run_plan` now carry `test_breakdown[].prompt_sha256` and `validation_sha256` for a config prompt, as digests, never the text or rule. A receipt recorded before verifies as `mismatch` (`--dry-run --verify-approval-receipt` exits 1), `migrate --run` refuses it and a pending `retirement-pr` approval line stops matching, unless the plan selects only built-in tests, so review the plan and record or approve it again. See [what the plan hash covers](docs/automation/change-plans.md#what-the-plan-hash-covers).
- Breaking: `--dry-run --verify-approval-receipt` now reports `mismatch` and exits 1 for a receipt whose `bounds` (the request count and maximum cost) differ from the plan's or are missing. Before, it did not read them and reported `recorded`, although `migrate` reported `mismatch` for the same receipt. This change alone does not affect a receipt that llm-preflight wrote and nobody edited. See [change plans](docs/automation/change-plans.md).
- Breaking: a GPT-5.6 or later reply that reports no cache-write count now has its uncached input priced at the cache-write rate, where the request could have written, sent at least 1,024 input tokens and uses a bundled, models-overlay or OpenRouter catalog price (direct `openai`, and `openai` models behind `openrouter` or `bedrock`). The OpenRouter aliases `~openai/gpt-astra-latest`, `~openai/gpt-sol-latest`, `~openai/gpt-terra-latest` and `~openai/gpt-luna-latest` count as GPT-5.6 or later, as do `~openai/gpt-latest`, `gpt-daybreak-blue-latest`, `gpt-daybreak-red-latest`, `gpt-daybreak-blue-` IDs of version 5.6 or later and fine-tuned `ft:gpt-` IDs on a GPT-5.6 or later base. Before, it was priced at the input rate, so the reported cost could be too low; it can now be higher than the bill. On an overlay row with no write rate the cost is unknown, so a run without a cost limit that would have passed is `inconclusive` (exit 3). The same holds for a catalog price saved by an earlier version that states no write rate; `pricing-refresh CONFIG --write` reads it again. A `--replay` takes its prices from the saved result, so its cost stays unknown: run the refreshed config again instead. A catalog listing read at every prompt size with no write rate is still priced at the input rate. Compared with a result saved by an older version, the cost can be higher: `--baseline` or `--diff` with `--ci` exits 1 for this correction alone only where an overlay or catalog write rate is above 1.25 times input, or where it adds to a real rise. A bundled row's correction alone stays under the threshold. See [pricing and safety](docs/guides/pricing-and-safety.md#pricing-confidence).
- Breaking: the reported cost of a direct xAI run now includes reasoning tokens that xAI reports outside the output count, on the chat and Responses routes. Before, they were not priced, so a cost could be far too low and still pass: xAI's own sample usage showed $0.000118 on `grok-4.7` instead of $0.000778. `output_tokens` and tokens per second rise to match. When xAI's `total_tokens` agrees with neither sum, the output count is unknown and a run that would have passed is `inconclusive` (exit 3). Make preflight records for affected xAI configs again. See [results](docs/reference/results.md).
- Breaking: a run with `max_estimated_cost_usd` is now refused (exit 2, before any request) for a direct xAI model that reasons, because xAI documents no limit on what reasoning can bill. Estimated and maximum cost are unknown for those models. `grok-4.20-0309-non-reasoning`, and `grok-4.3` with reasoning effort `none`, keep both figures. To run another Grok model, remove the cost limit; `max_requests` still applies. The example Grok rows moved to `examples/xai-candidates.json`, which sets no cost limit. A new `init` starter for a Grok model that reasons is refused the same way until you remove its `max_estimated_cost_usd`, and `init` warns about it. Configs without a cost limit change too, because the plan now has no cost figures: an approval receipt recorded before verifies as `mismatch` (`--dry-run --verify-approval-receipt` exits 1), so record it again. `migrate --run` and the `retirement-pr` paid check need a known maximum cost, so they no longer run for a candidate config with such a model, with or without a cost limit. See [pricing and safety](docs/guides/pricing-and-safety.md).
- Breaking: the source scan now reads an unquoted `ID@` with eight digits, such as `default_model: claude-3-haiku@20240307`, under any YAML key, in a list and in an env template, like the quoted value. A value read by position under a key that marks a secret, such as `MODEL_PASSWORD` or `first_pass_model`, is unchanged. Before, it was counted as one `unknown` ID or, for an ID without a hyphen or route such as `o3`, not found under a key that names no model, so `--audit-source --ci` could exit 0; where the ID before `@` is retired or retiring the result is now `alias_unmapped` and `inconclusive` (exit 3). `retirement-pr` lists it under "Not changed". See [retirements](docs/guides/retirements.md).
- Breaking: a retry setting whose first wait no run could finish is now refused when the config loads, before any request: `request.retry.initial_delay_seconds` or `jitter_seconds` above `9000000000` seconds (about 285 years) while `max_delay_seconds` is above it too. It exits 2, `gate` exits 3 (`config_error`) and MCP tools return an error. Before, the config loaded and the run failed only after a request had failed. Lower the value or `max_delay_seconds`. Large values that can still finish a run keep working: no wait is longer than that limit, so a huge `backoff_multiplier` or `max_attempts` no longer ends a request in an error while waiting to retry. See [retry settings](docs/reference/configuration-schema.md).
- Breaking: `attest --force` now replaces only a file that is already a preflight record. Any other existing `--output`, such as an empty or damaged file, `{}` or a copy of the config, exits 2 and is left unchanged; delete it or choose another path. Before, a prompt, image or env file that a run read beside a linked config could be replaced when `attest` ran without `--config`. See [CLI reference](docs/reference/cli.md).
- Breaking: a model's `adapter` must go with its `provider`, and a wrong pair is now refused before any request: exit 2, `--doctor` included, `gate` exits 3 (`config_error`) and MCP tools return an error. It also applies to unused `aliases` and `environments`. Before, such a config loaded: `anthropic_messages` on `openai` silently used the chat endpoint, `openai_responses` on `anthropic` or `gemini` at their own hosts picked a Responses request those hosts do not offer, and `gate` went on to judge the records. A wrong adapter on `moonshot`, `minimax`, `mistral`, `meta`, `cohere`, `foundry` or `bedrock` was already refused by a run and is now refused at load: `--doctor` exits 2 instead of 1, `gate` 3 instead of 1, and MCP `validate_config` returns an error instead of `ok: false`. To fix a config, delete `adapter` or name the right one; `openai_responses` through a gateway `base_url` still works. A saved result with a wrong pair can no longer be replayed, and correcting the name changes the route, so make preflight records again. See [adapter names by provider](docs/reference/configuration-schema.md#adapter-names-by-provider).
- Breaking: where a bundled or overlay price states no cache-write rate and a write costs more than input, a request that writes to the cache now has an unknown estimated and maximum cost, at any lifetime. This covers Anthropic and Qwen (18 bundled `anthropic` rows and 5 `qwen` rows, and overlay rows, also behind `openrouter`, Anthropic also behind `bedrock`), and overlay rows for `google/gemini-` behind `openrouter` and for OpenAI GPT-5.6 and later, direct or behind `openrouter` or `bedrock` (also `gpt-daybreak-blue-latest`, `gpt-daybreak-red-latest`, `gpt-daybreak-blue-` IDs of version 5.6 or later and fine-tuned `ft:gpt-` IDs on such a base). A request writes when it has a `cache_control` with `type: "ephemeral"` or a `ttl` (on Qwen not on a tool definition), a `prompt_cache_breakpoint` in `system_prompt` (not on direct Anthropic), or on Qwen a `prompt_cache_options` with `mode: "implicit"`, or with `adapter: openai_responses` one without a `mode` or the `x-dashscope-session-cache: enable` header. **OpenAI GPT-5.6 and later write without being asked:** on such an overlay row, every request has an unknown cost unless `prompt_cache_options.mode` is `"explicit"` and nothing sets a breakpoint. On `bedrock` that switch counts only for the models whose AWS card lists explicit caching on Chat Completions ([the list](docs/guides/native-providers.md#amazon-bedrock)); any other GPT-5.6 or later model there, `gpt-5.6-sol` and `gpt-6.1-terra` included, has an unknown cost whatever the request says, so give it your own rates. Before, the cost before a run priced the written input at the input rate, below the real cost. With a cost limit: `--dry-run` and a live run now exit 2 and send nothing where the run used to go ahead, and MCP `run_preflight` returns a tool error and `dry_run_plan` `ok: false`. With or without one: the plan shows no cost; an approval receipt recorded before verifies as `mismatch` (`--dry-run --verify-approval-receipt` exits 1); `migrate` reports an unbounded plan, so `migrate --run` sends nothing; and `retirement-pr` prints no approval line, runs no paid check and refuses an earlier approval comment. Without a limit a live run is sent and judged as before: one that reports written tokens already ended `inconclusive` (exit 3). To keep a known cost, keep the request from writing, or give the model its own input, output and cache-write rates. A `user override` price and a price that states a write rate are trusted as before. See [pricing and safety](docs/guides/pricing-and-safety.md#pricing-confidence).
- Breaking: a Qwen reply that leaves out its cache-write count after the request asked for a write now has an unknown cost, where at least 1,024 tokens were sent, not all of them came from the cache and a write may cost more than input, so the run ends `inconclusive` (exit 3) where it could pass. Before, the written tokens were priced as input, below the real cost. Written tokens that older Qwen models report under `x_details` on `openai_responses` are now read as cache writes: they are priced at your write rate, which can raise the reported cost, or the cost is unknown where the price has none. To keep a known cost, keep the request from writing, or give the model your own input and cache-write rates, both at the write rate, with its output rate. See [pricing and safety](docs/guides/pricing-and-safety.md#pricing-confidence).
- Breaking: a models data file (overlay) row that states no cache-write rate now has an unknown estimated and maximum cost for two kinds of model that write to the cache by default: Amazon Ergo on `bedrock` (any `amazon.ergo-` ID, at once), and native `gemini` Gemini 4 models, `gemini-helium` included, from 2027-01-12. From that date a Gemini 4 reply on such a row with uncached input and no write count also has an unknown cost, so the run ends `inconclusive` (exit 3). Before, the written tokens were priced as input, below the real cost. Google's `cacheControl` mode `OFF` turns Gemini 4 cache writes off, but llm-preflight does not read that setting yet, so a request with it has an unknown cost too and is refused the same way. With a cost limit, `--dry-run` and a live run now exit 2 and send nothing, MCP `run_preflight` returns a tool error and `dry_run_plan` `ok: false`; an approval receipt recorded before can stop matching. To keep a known cost: for Ergo, give the row a `cache_write_input_cost_per_million`; for Gemini 4, set your own `input_cost_per_million` at the write rate and `output_cost_per_million`, with no write rate. `init --template provider` for such a Gemini 4 model still writes the file and warns that its cost limit refuses it, with the same advice. Bundled rows, your own prices and Gemini 3 are unchanged. See [pricing and safety](docs/guides/pricing-and-safety.md#pricing-confidence).
- Breaking: an Amazon Ergo reply on `bedrock` that reports no cache-write count now has its uncached input priced at the cache-write rate (or the input rate, where that is higher) on a bundled or overlay price, because Ergo writes to the cache without being asked. Before, that input was priced at the input rate, which could be below the real cost. The cost shown before a run and the cost limit check are unchanged, because they already used the write rate. For 2,000 input and 100 output tokens on `global.amazon.ergo-1.0` the reported cost goes from $0.0023 to $0.0028; it can now be higher than the real cost, and a comparison with a result saved by an older version can show a rise that is only this correction, so `--baseline` or `--diff` with `--ci` can exit 1 where it exited 0; record a new baseline. On an overlay row with no write rate the reply now has an unknown cost, so a run without a cost limit that passed before ends `inconclusive` (exit 3); give the row a `cache_write_input_cost_per_million`. A reported count, fully cached replies and your own prices are unchanged. See [native providers](docs/guides/native-providers.md#amazon-bedrock).
- Breaking: an OpenRouter model that lists prices by hour of day (on 2026-12-27: `minimax/minimax-m3.1-flash`, `deepseek/deepseek-v4.1-flash-1214` and `~deepseek/deepseek-flash-latest`) is now priced at the dearest listed rate at every hour, so a run near its `max_estimated_cost_usd` can now be refused, and one whose hours cannot be read, or whose hour entries do not cover every minute of the week exactly once, gets no price. Before, the price in force when the catalog was read was used, which in cheaper hours was half the dearer one. A price saved by an earlier version for one of these three models has an unknown cost: a run with a cost limit is refused, one without a limit ends `inconclusive` (exit 3) and `--pricing-check` warns `hours_unread`, until `pricing-refresh CONFIG --write` reads it again. An approval receipt recorded for such a model verifies as `mismatch`, so record it again. A `user override` price is trusted as before. See [pricing and safety](docs/guides/pricing-and-safety.md#pricing-confidence).
- Breaking: an OpenRouter model that lists a cache-write price above its input price is now priced at that price, and a `google/gemini-` model that lists one at its input price plus that price (the listed one is storage alone), so its estimate and maximum are higher, also for a request without `cache_control`, and a run near its `max_estimated_cost_usd` can now be refused. Before, the listed write price was not read, so the maximum could be below the real cost, and the reported cost of a reply with written tokens was unknown unless you had added a write rate; it is now priced at that same rate: the listed one, or for `google/gemini-` the input price plus the listed one. An approval receipt recorded for such a model verifies as `mismatch`, so record it again. See [pricing and safety](docs/guides/pricing-and-safety.md#pricing-confidence).
- Breaking: a saved `openai`, `anthropic`, `qwen` or `google/gemini-` price labelled `live catalog` or `openrouter routed`, without a write rate and saved by an earlier version, now has an unknown cost before a run, as does a `google/gemini-` one with a write rate below its input rate (its written tokens have no known cost either): a run with a cost limit is refused until `pricing-refresh CONFIG --write` reads it again. `--pricing-check` warns `cache_writes_unread`. An approval receipt recorded for such a model verifies as `mismatch`, so record it again.
- Breaking: a request that asks for a cache lifetime longer than the default, on a model whose catalog price has a write rate, on any OpenRouter `google/gemini-` model with a catalog price, or whose bundled or overlay row states one, direct OpenAI and Anthropic routes included, now has an unknown cost (on a `google/gemini-` model, a `30m` in `cache_control` is longer too): a run with a cost limit is refused, and without one a run that writes to the cache ends `inconclusive` (exit 3). Before, the cost before a run used the default-lifetime rate, below the real cost; a direct Anthropic reply reporting 1h writes was already unpriced. An approval receipt recorded for such a request verifies as `mismatch`, so record it again. A `user override` price is trusted as before.
- Breaking: `pricing-refresh --write` now replaces a cache-write rate you added by hand to a saved catalog price with the listed one where the listing states a write price above input, at any prompt size (for a `google/gemini-` model, with the input price plus the listed one, where it lists one above 0). Where it states none, a saved rate below the new input price is raised to it. A `user override` price is not changed.
- Breaking: the call-site check now follows a change made through a dict copy: `BASE.copy()`, `{**BASE}`, `BASE | {...}` or `dict(**BASE)`. A list or dict the copy shares with `BASE` is at most `may_break` when a use of the copy can reach it. Before, a call sending `**BASE` could be `still_breaks` although the code had already changed the request, so `--ci --fail-on-call-sites` could fail code that works, or `ok` or `swap_only` although the code had added a turn through the copy. All three are now `needs_review`, in `--audit-source`, `migrate --source` and `retirement-pr`, and in the MCP `audit_source` and `migrate_plan` tools. See [retirements](docs/guides/retirements.md).
- Breaking: the estimated cost of a prompt or system prompt with characters added in recent Unicode versions, such as new emoji or letters of rare scripts, is now the same on every Python version, and so is the plan hash. Before, each Python version used its own Unicode data. This also lowers the estimate on Python 3.14 for 188 older symbols, such as ☰ (U+2630) and the I Ching hexagrams. For a prompt with any of these characters the estimate can change, and an approval receipt or `retirement-pr` approval line can stop matching; record it again. The maximum cost does not change.
- Breaking: the maximum cost of a request that sends tool definitions, a non-empty `tools` or `functions` in `request.provider_options`, now allows 1,250 more input tokens for the instructions a provider adds by itself. Before, it counted the definitions only, so a run could cost more than the maximum. The estimated cost, and the maximum of a request without tools, are unchanged. A run near its `max_estimated_cost_usd` can now be refused: raise the limit if the new maximum passes it. For such a config an approval receipt recorded before this change verifies as `mismatch`, so record it again. See [the maximum cost](docs/guides/pricing-and-safety.md).
- Breaking: Gemini 4 and `glm-5.3` settings that a request refused are now refused before any request: for Gemini 4 models, `gemini-helium` included (it still takes `MINIMAL`), an unsupported `thinkingLevel`, a `thinkingConfig` that is not an object, `cachedContent`, and an output limit that is not a positive whole number or is above 65,536; for `glm-5.3`, `input_images` and a `reasoning_effort` other than `low`, `high` or `max`. `--dry-run` and a live run send nothing and exit 2, `--doctor` exits 1, MCP `dry_run_plan` and `run_preflight` return a tool error and `validate_config` returns `ok: false`. Before, `--dry-run` could exit 0, and a live run sent the other models their paid requests and reported this model as failed. `migrate --output` and `retirement-pr` now exit 2 and write nothing when the candidate config holds such a setting, for example when `gemini-4-carbon` replaces `gemini-4-argon` with `thinkingLevel: MINIMAL`; before, both exited 0. `migrate --run` and `--verify-approval-receipt` on a candidate file with such a setting exit 2 too. See [retirement fix](docs/guides/retirement-fix-pr.md#when-the-replacement-refuses-a-setting) and [exit codes](docs/reference/cli.md#exit-codes-and-agent-decisions).
- Breaking: `--dry-run` and `--doctor` now refuse an unsupported provider name, such as `opnai`, and send nothing: `--dry-run` exits 2 and `--doctor` 1. Before, `--dry-run` of a config exited 0, and so did `--doctor` for a model with a `base_url`; without one, `--doctor` already exited 1 and now names the provider. MCP `validate_config` returns `ok: false` and `dry_run_plan` a tool error. A model with `adapter: openai_responses` may still use any name. See [CLI reference](docs/reference/cli.md).
- Breaking: a live run with a model whose provider name is unsupported now sends no request to any model, saves no result and exits 2, for a config, `--quick` and `--replay`; MCP `run_preflight` returns a tool error. Before, the other models were sent their paid requests, the bad model was reported as failed and the run exited 1; a `--replay` of a saved result whose unsupported model has no `base_url` already exited 2 and now names the provider. A model with `adapter: openai_responses` may still use any name. See [CLI reference](docs/reference/cli.md#exit-codes-and-agent-decisions).
- Breaking: a model with no `base_url` whose provider has no default one, such as `openai_compatible`, is now refused before any request: a live run with a config or `--quick`, and `--dry-run`, send nothing, name the model and `base_url` and exit 2, and MCP `run_preflight` and `dry_run_plan` return a tool error. Before, the other models were sent their paid requests, that model was reported as failed and the run exited 1, and `--dry-run` exited 0. A `--replay` of a saved result with such a model and no `base_url` key now exits 2 too. `--doctor` exits 1 with a message that names the model and provider; before, it exited 1 too, except for `"base_url": ""`, where it exited 0. MCP `validate_config` returns `ok: false`. See [CLI reference](docs/reference/cli.md#exit-codes-and-agent-decisions).
- Breaking: a model whose `base_url` cannot be used is now refused before any request: masked, not a valid http or https URL, a non-ASCII character in the path or query, a host name a request cannot carry, empty on a provider that has a default one, with a user name or password, a non-public IP address, `localhost`, or plain http with a key or credential header. A live run with a config, `--quick` or `--replay` and `--dry-run` send nothing, name the model and `base_url` and exit 2, `--doctor` exits 1, MCP `run_preflight` and `dry_run_plan` return a tool error and `validate_config` returns `ok: false`. Before, a live run sent the other models their paid requests and exited 1, and `--dry-run` usually exited 0. A masked route that `--replay --env` keeps now refuses the whole run. No host name is looked up. See [unusable base_url](docs/reference/configuration-schema.md#unusable-base_url).
- A model or `discovery` `base_url` with a bad port or an invalid host character is no longer quoted when a run, `--dry-run`, `--doctor` or `--catalog` refuses it, so a password in it is not printed. A `discovery` `base_url` with whitespace or a control character after its start is now refused the same way.
- Breaking: `attest --force` no longer replaces the `.env.production` beside a config with the record, when that config, given or recorded, has no top-level `env_file`, so that a run reads it by default. Such an `--output`, also reached by another path or a link, is refused. Before, naming the file directly, by another path or through a linked folder replaced it and exited 0; now it exits 2 and writes nothing. A hard link to it, which exited 0 and left the file as it was, is now refused too. See the [command reference](docs/reference/cli.md).
- Breaking: `attest --force` no longer replaces a prompt file, image file or `env_file` named by the config, in any environment, with the record: such an `--output`, also reached by another path or a link, is refused. This covers the config given with `--config` and the one recorded in the result. Before, naming the file directly, by another path or through a linked folder replaced it and exited 0; now it exits 2 and writes nothing. A hard link to it, which exited 0 and left the file as it was, is now refused too. The same applies to an `--output` that reaches the result or the config through `..` after a folder that does not exist. See the [command reference](docs/reference/cli.md).
- `attest` without `--config` on a `--replay` or `--quick` result now says that the result cannot be attested and to run the config itself. It used to ask for `--config`, which could then be refused. See [proof of preflight](docs/guides/proof-of-preflight.md).
- With `--ci`, a failed `--baseline` comparison now prints `Decision: <state>; baseline comparison: fail (exit 1)`. The line used to name the run's own exit code, not the one the command exits with. See [exit status](docs/reference/decision.md#exit-status).
- Breaking: `gate`, in the CLI and MCP, now exits 3 (`record_error`) when a folder inside `--records` holds a link that is not to a file and leads out of the folders given to `--records`, broken or not. Before, it was passed over, so an older pass could decide and the exit was 0 although a newer failure sat behind the link. Give the target folder to `--records` too, or remove the link. A link to a file the gate may not reach now exits 3 too. See [proof of preflight](docs/guides/proof-of-preflight.md).
- Breaking: `gate`, in the CLI and MCP, now exits 3 (`record_error`) and names the folder when a folder inside `--records`, or given to it, can be listed but not entered and the system refuses to describe an entry in it that is not a `*.preflight.json` file, such as a plain file or a link. Before, the entry was passed over, so the exit could be 0 although a newer failure sat behind a link there. Allow `gate` to enter the folder, or move it out of the folders given to `--records`. See [proof of preflight](docs/guides/proof-of-preflight.md).
- `gate` now lists each problem once in `records` when the folders given to `--records` overlap.
- Breaking: `--replay` now exits 2 and sends nothing when the saved result holds `[REDACTED]` in place of a prompt, system prompt, request option, validation text or fixture, and names each place. Earlier versions sent the placeholder, so a replay could pass on text that never ran; run the config itself instead. A `[REDACTED]` you wrote yourself in a system prompt, request option or validation is refused too, because the result cannot show whether it was masked. A schema property with a credential-like name, such as `token`, is refused the same way; earlier versions exited 2 with `must be an object`. See [replaying masked text](docs/reference/results.md#replaying-masked-text).
- Breaking: a source audit where more model references have no snapshot row than have a verdict now reports `decision: none` instead of `pass`, in `--audit-source` and the MCP `audit_source` tool, and its first line says how many have no row. Exit codes do not change. See [source audit JSON](docs/reference/results.md#source-audit-json).
- Breaking: `ok` in the source audit JSON is now `true` only when `decision` is `pass`. Before, it was always `true`.
- Breaking: the source scan now reads a YAML model ID in a block of one line whose `>` or `|` follows an anchor or tag, as `&m >-` or `!!str |` on the line after `model:`, as a list item, or under the `value:` of a model-name pair. Before, it was not found, and a list item was only counted as skipped, so `--audit-source --ci` could exit 0; now a retired ID exits 1 and a retiring one 3, and `retirement-pr` can swap it. In such a block a template such as `{{ m }}` is now counted as built at run time, a name with no snapshot row is counted as unknown, and other text, such as one plain word, as skipped. See [what the scan reads](docs/guides/retirements.md#what-the-scan-reads).
- Breaking: the source scan now also reads such a block where the anchor or tag is alone on its line and the `>` or `|` is on a later one, as `&m` and then `>-` below `model:`, in a list item or under the `value:` of a model-name pair. Before, it was not found, and a list item was only counted as skipped, so `--audit-source --ci` could exit 0; now a retired ID exits 1 and a retiring one 3, and `retirement-pr` can swap it. Templates, names with no snapshot row and other text in such a block are counted as in the entry above. Where the reader can tell a block's column, a `>` or `|` written in that block's text opens no block of its own, so it no longer makes the ID below it a model value. Single lines the guide names, such as a quoted bundled ID, are still read. See [what the scan reads](docs/guides/retirements.md#what-the-scan-reads).
- Breaking: the source scan now also reads such a block below a list dash that is alone on its line, with or without an anchor or tag line between, and in a list inside a list where an item follows at the inner dash, as `- - >-` before `- gpt-4`. Before, it was not found, so `--audit-source --ci` could exit 0 or, for the nested list with a retiring sibling, 3; now a retired ID exits 1 and a retiring one 3, and `retirement-pr` can swap it. In a list whose dashes are at the key's own column, a dash alone on its line no longer ends the list, so later items such as `- zeta-9901` are now counted as they are when the dashes are indented. Templates, names with no snapshot row and other text in such a block are counted as in the two entries above. See [what the scan reads](docs/guides/retirements.md#what-the-scan-reads).
- Breaking: the source scan now also reads such a block on a later item of a list under a model key once a list inside that list has started, as `- >-` below `- - claude-fable-5-2`, or after a list that began below a dash alone on its line. Before, it was not found, so `--audit-source --ci` could exit 0; now a retired ID exits 1 and a retiring one 3, and `retirement-pr` can swap it. Such a block is also read in a list under another key directly inside `models:`, as a plain `- >-` list there already was, and in some layouts in a list under a key inside an item. Templates, names with no snapshot row and other text in such a block are counted as in the three entries above. See [what the scan reads](docs/guides/retirements.md#what-the-scan-reads).
- Breaking: the source scan now reads a plain name on an item of a YAML list under a model key that follows an item with its own model key and no value on that line, as `- o1` after `- model:` and a nested list below `models:`. Before, `o1`, `o3` or a made-up name such as `zeta-9901` there was neither reported nor counted, and a `>` or `|` block item there was not read. Now a made-up name is counted as unknown, a retired `o1` or `o3` makes `--audit-source --ci` exit 1 where it could exit 0, a block with a retired ID exits 1 and one with a retiring ID 3, and `retirement-pr` can swap them. A bundled ID with a hyphen, such as `gpt-4`, was already read there. See [what the scan reads](docs/guides/retirements.md#what-the-scan-reads).
- Breaking: the source scan now reads a YAML block of one line that is followed by a comment indented less than its text but more than its key or list dash, as `  # c` below `    claude-2.1` after `model: >-`. Before, the model was not read, so `--audit-source --ci` could exit 0 (a list item was not counted either, or only as skipped when it has an anchor or tag); now a retired ID exits 1 and a retiring one 3, and `retirement-pr` can swap it. Templates, names with no snapshot row and other text in such a block are counted as in the entries above. See [what the scan reads](docs/guides/retirements.md#what-the-scan-reads).
- Breaking: the source scan now reads a plain name on a later item of a list inside a list under a model key, as `- zeta-9901` below `- - gpt-4`. Before, a made-up name, `o1` or `o3` there was neither reported nor counted; now it is read as in a flat list. A made-up name is counted as unknown, and a retired `o1` or `o3` makes `--audit-source --ci` exit 1 where it could exit 0. See [what the scan reads](docs/guides/retirements.md#what-the-scan-reads).
- Breaking: the source scan now reads a YAML `name:` / `value:` pair whose name is a model key, such as a Kubernetes `env` entry `name: MODEL`, also where the value is a block of one line. Before, it was not found, so `--audit-source --ci` could exit 0; now a retired ID exits 1 and a retiring one 3. See [what the scan reads](docs/guides/retirements.md#what-the-scan-reads).
- Breaking: the source scan now finds a bundled model ID or a known family name that is a whole quoted string or a whole unquoted YAML value under any key, also behind `azure/`, `azure_ai/`, `bedrock/` or `vertex_ai/`. An unquoted one, in YAML or an env template, needs a hyphen, a route or an `@` date, so compiler options such as `O3` are not read as models. Before, most were neither found nor counted. Now a retired one makes `--audit-source --ci` exit 1 and a retiring one 3, `retirement-pr` can swap it, and an ID behind those four routes is counted as unknown, with no verdict. In Python, a name bound to such a string and then passed as the model is not also counted as built at run time.
- Breaking: the source scan now reads a bundled model ID under a key that describes a model (`model_version: codestral-2501`), a routed one under a secret-like model key (`first_pass_model: openai/gpt-4`), one on the line after its key inside `{...}`, and one behind a byte-order mark on the first line of an env template. Before, `--audit-source --ci` could exit 0; now a retired ID exits 1 and a retiring one 3. See [what the scan reads](docs/guides/retirements.md#what-the-scan-reads).
- Breaking: `--audit-source` and the change plan now read `.env.example`, `.env.sample`, `.env.template` and `.env.dist`, so `--ci` can exit 1 or 3 where it exited 0, and `retirement-pr` can edit these files. A folder scan reads no other env file.
- Breaking: the source scan now reads JavaScript and TypeScript model values written with `||` or `??`, as a branch of `? :` whose condition is a name, a call or an `==` or `!=` test, in parentheses or as `{"..."}`. Before, only a plain string or a `process.env.X` default was read; now such a retired ID makes `--audit-source --ci` exit 1. A value that is not an ID is counted as skipped.
- Breaking: the source scan now reads a YAML model ID in a list inside a list (`- - ID`, `- [ID]`, `[[ID], ID]`), and after an item in brackets, as `gpt-4` in `models: [{id: a}, gpt-4]`. Before, `--audit-source --ci` could exit 0; now a retired ID exits 1 and a retiring one 3, and `retirement-pr` can swap it. See [what the scan reads](docs/guides/retirements.md#what-the-scan-reads).
- Breaking: the source scan now reads a JavaScript or TypeScript model string after `&&`, after a condition with `>`, `<`, `>=`, `<=` or `!name`, and after a call with another call in its brackets. Before, `--audit-source --ci` could exit 0; now a retired ID exits 1 and a retiring one 3, and `retirement-pr` can swap it. See [what the scan reads](docs/guides/retirements.md#what-the-scan-reads).
- Breaking: the source scan now reads a comma-separated list in an env template (`MODELS=a,b` or `"a, b"`) item by item. Before, the list was one value: under a model key it was counted as skipped, and `--audit-source --ci` could exit 0; now each retired ID exits 1 and a retiring one 3, and `retirement-pr` can swap it. See [what the scan reads](docs/guides/retirements.md#what-the-scan-reads).
- Breaking: one request attempt now ends as a `timeout` after 30 minutes, or after `timeout_seconds` if that is longer. Before, a reply that kept arriving slowly had no time limit.
- Breaking: the source audit no longer reads a `.py` file over 2 MiB or another file over 16 MiB. It counts them in `files_unreadable`, so the audit is `inconclusive` and `--ci` exits 3 where it could exit 0.
- Breaking: `--replay` now runs each model with the `api_key_env`, `api_version`, `supports_temperature`, `max_tokens_parameter` and catalog type the saved run used. Before, it dropped them, so a custom key variable fell back to the provider's default. It now exits 2 and sends nothing when the key variable is not the provider's default on the default route and your config at the recorded `source_config_path` does not name it for that route: run the config itself, or pass `--trust-result-routes` only if you trust the file. It also exits 2, even with that flag, when the recorded `models` entries of one provider and model that `name` does not tell apart disagree on `api_key_env`, or when the recorded `discovery` sources of a model with no `models` entry of its own, such as one `discovery` found, disagree on `api_key_env` or `api_version`: run the config itself. See [CLI reference](docs/reference/cli.md).
- A provider request now connects to the address that passed the public-host check, instead of looking the name up again. With a proxy nothing changes.
- The GitHub Action installs its default `package-version` only if the wheel matches a pinned SHA-256. For another version it warns that the hash was not checked.
- The `retirement-pr` pull request body keeps every path and model ID inside its cell, and marks a replacement that has no retirement row as `not verified: no retirement row`. In its `--json` output such a swap also has `replacement_status: "unknown"`.
- Breaking: one rule now decides whether a model failed, everywhere. `attest` now counts a test as failed when its saved summary has no `requests` count, or, for a model without profiles, when it has a `valid_output_rate` below 1 or a sample with `failure_category` `incompatible_catalog_type`; with a saved `pass` decision it then refuses the result with exit 2. `report` and `attest` refuse `"valid_output_rate": null` with exit 2 and `saved result valid_output_rate must be between 0 and 1`, where they could accept it or print a Python type error. `attest` also refuses `"samples": null` with exit 2, for a model with profiles too, where it could accept one. See [the decision contract](docs/reference/decision.md).
- Breaking: with `--ci`, a `.llm-preflight/models.json` found by default no longer clears an alias the bundle cannot map to one row, today `gpt-4o-search-preview` and `gpt-4o-mini-search-preview`, in `--audit-source`, `--doctor`, `--dry-run` and `migrate`. Before, an `active` row in that file made these exit 0; they now exit 3, and the exit line names the model and `--models-data`. A file named with `--models-data` decides as before, and the reported `decision` does not change. See [exit codes](docs/guides/retirements.md#exit-codes).
- Breaking: with `--ci`, a retirement row reviewed more than 90 days ago now exits 3 in `--audit-source`, `--doctor`, `--dry-run` and `migrate`. Before, it was a warning and exited 0. There is no flag to turn this off: update llm-preflight, or add a reviewed row in a file named with `--models-data`. A `.llm-preflight/models.json` found by default cannot clear it. `--require-fresh-data` still exits 3 from day 31. The first line of their text output now gives the review date and age of the oldest bundled row. See [exit codes](docs/guides/retirements.md#exit-codes).
- Breaking: with `--ci --fail-on-call-sites`, a `.llm-preflight/models.json` found by default no longer clears a call the bundled data reports as breaking, by a call rule, a model's behaviour or a retirement row. It now exits 1 (before, 0 or 3), and the exit line names the model and the file. Such a call shows the bundled judgement in text, and as `bundled` in JSON and the MCP `audit_source` and `migrate_plan` results. A file named with `--models-data` decides as before. See [calls that still break](docs/guides/retirements.md#calls-that-still-break-after-a-swap).
- Breaking: with `--ci`, a `.llm-preflight/models.json` found by default no longer clears a model the bundled snapshot lists as retired or retiring, in `--audit-source`, `--doctor`, `--dry-run` and `migrate`. Before, such a file could turn the check green. It now exits 1 for a retired model, also where a stale row in that file exited 3, and 3 for a retiring one, and the exit line names the model. A file named with `--models-data` decides as before, and the reported `decision` does not change. See [exit codes](docs/guides/retirements.md#exit-codes).
- Breaking: the `json`, `structured` and `no-reasoning` presets no longer drop options written directly in `provider_options`, such as `seed`, when that object has no provider name or `all` among its keys. They are now sent with the preset's own options, and a value you wrote wins over the preset's. Before, they were silently left out. A config that writes them beside one of these presets now sends a different request, so the run can refuse an option its route does not accept, the maximum cost can rise, and its records and approvals need to be made again. See [presets, aliases, and environments](docs/reference/configuration.md#presets-aliases-and-environments).
- Breaking: a value written under `provider_options.all` now wins over a preset's. Before, the `json`, `structured` and `no-reasoning` presets wrote their own value into each provider's section, which replaced the same key under `all`: `response_format`, and whole objects such as `generationConfig` or `reasoning`, were replaced or lost without a message. Now what `all` says is sent, and the preset only adds what is still unset inside it. Such a config sends a different request, so the run can refuse an option its route does not accept, the maximum cost can rise, and its records and approvals need to be made again. See [provider option sections](docs/reference/configuration.md#provider-option-sections).
- Breaking: a key written in `provider_options` beside provider sections, such as `top_p` next to `all` or a misspelt `openia`, is now refused before any request, in the request, prompt requests and environments: exit 2, `gate` exits 3 (`config_error`) and MCP tools return an error. Before, it was silently not sent. Move it into `all` or a provider's section; names starting with `_` are still allowed. A saved 2.x result can hold such keys, written by a preset, and `--replay` of it now exits 2: run the config instead. See [provider option sections](docs/reference/configuration.md#provider-option-sections).
- Breaking: `migrate --run` and the paid check of `retirement-pr` now keep their finished results as a benchmark run does. Ctrl-C or a terminate signal saves what finished and exits 130 or 143. A result that cannot be saved is printed to stdout and exits 2. See [stopped and unsaved runs](docs/reference/results.md#stopped-and-unsaved-runs).
- Breaking: `--replay` now holds a run to the stricter of its saved limits and those the config at `source_config_path` sets now, so a replay that passed can exit 2. An `--env` overlay cannot raise a saved limit. A limit of the wrong type or `null`, or a chosen environment that is not an object, there exits 2.
- Breaking: `attest` without `--config` now refuses, with exit 2, a recorded config that changed since the run so that its contract, prompts or routes differ. It wrote a record naming the edited file. Results of a run, `migrate --run`, `retirement-pr` and MCP `run_preflight` now hold `source_config_sha256`, a digest of the config and the files it names. A result without one, made by an earlier version, is attested as before. For a config that is a link into another folder, an edit to a prompt or image file that sits only beside the link is not detected. See [proof of preflight](docs/guides/proof-of-preflight.md).
- Breaking: a `--body` path that cannot be written now exits 2 before any file is edited or request sent. Before, `retirement-pr` had already edited files.
- Ctrl-C in `retirement-pr` now says that files under `--source` may already be edited, instead of that no artifacts were saved.
- Breaking: a count, price or timeout too large for any run to finish is now refused when the config loads, before any request, even where the command would not use it: `repetitions`, `warmups` or `suite_repetitions` above 10^12, `timeout_seconds` above 9223372036, and a `max_output_tokens`, `max_tokens`, `max_attempts`, `max_requests` or model price that is a whole number too large to compute with. The error names the setting, with exit 2 (`gate` exits 3, an MCP tool returns an error). Before, many of these ended in a traceback or ran out of memory. See [strict settings](docs/reference/configuration-schema.md#strict-settings).
- Breaking: unknown and loosely written settings are now refused before any request. An unknown setting name, or a value of the wrong type, exits 2 and names the setting; `gate` exits 3 (`config_error`) and an MCP tool returns an error. That includes a number or boolean written as text, a number or list as `name`, `null` for a request, cost, count or timeout setting, `retry: false`, `presets` that is not a list, and `save_responses` other than `true`, `false` or `"failures"`. Before, such settings were ignored, read as something else or ended in a traceback. Names starting with `_` are yours and are not checked; an alias or environment with such a name is checked when `models` or `--env` names it. `migrate`, `retirement-pr` and `pricing-refresh` now check the config they read for unknown settings and wrong types too. They also refuse these values, which a run refuses: a wrong rule in `validation`, a wrong `validation_fixtures` or `tools` entry, an unknown `stop_on`, an unknown name in `profiles` or in the top-level `presets`, a preset on a `provider_options` value that is not an object, a negative run count, `concurrency` below 1, and a price in use that is text, negative or not finite. They exit 2 without a verdict, so a CI retirement check on such a config stops until the setting is fixed. Before, `migrate` and `pricing-refresh` ignored these values, and `retirement-pr` ignored some. `migrate` still needs no prompt to report; `pricing-refresh`, and planning a replacement in `migrate --output` or `retirement-pr`, need one, as before. When they read the config, all three leave other checks, such as `provider_options` values, limits and repeated model rows, to the run. A saved result that holds such a setting can no longer be replayed. See [strict settings](docs/reference/configuration-schema.md#strict-settings).
- Breaking: an explicit `request.max_tokens` now wins over a preset. Before, `low-latency` and `structured` sent 256 output tokens. The planned maximum cost of such a config can rise; record its approvals again. A saved result marks an output limit that a top-level preset filled with `settings.preset_output_limit`, so `--replay` lets the preset fill it again. See [presets, aliases, and environments](docs/reference/configuration.md#presets-aliases-and-environments).
- `draft-contract` (and the MCP `draft_contract` tool) no longer prints Python warnings, such as an invalid escape, from parsing your source files, and so under `python -W error` reads those files too. An invalid escape inside a quoted annotation still warns. The draft is unchanged.
- A failed request in a prompt run now records `json_parsing_policy` in its saved sample when the validation reads JSON, as a test run already did. See [output contracts](docs/guides/output-contracts.md).
- Breaking: an unknown or misspelt key in a `pricing_tiers` entry or in `pricing_metadata`, and a value of the wrong type there (except a rate in a tier list that the bundled price replaces, which only warns), are now refused before any request, with exit 2 (`gate` exits 3, an MCP tool returns an error). Before, unknown keys were ignored, so a misspelt `up_to_input_tokens` left the dearer tiers unread and a run passed its cost limit. A limit written as text, such as `"272000"`, was read as that number: write it as a number (`272000`). A saved result that holds such a setting can no longer be replayed. See [strict settings](docs/reference/configuration-schema.md#strict-settings). A replaced tier list with a rate of the wrong type shows `owner_price_ignored` in a dry run and `--doctor`; MCP `validate_config` shows no warning.
- Breaking: in `pricing_tiers`, only the last tier may now leave out `up_to_input_tokens` or set it to `null`, and each limit must be a whole number of one or more, higher than the one before it. Before, a later tier could be left unread, so a run passed its cost limit. A wrong list is refused before any request, in a config (exit 2; `gate` exits 3, an MCP tool returns an error; `--doctor` exits 1 for a missing limit or a wrong order, and 2 for a limit that is not a whole number of one or more) and in a models data file, where it refuses the whole file. A tier list that the bundled price replaces only warns about its order, but a limit of `0` is refused there too. A saved result that holds a wrong list can no longer be replayed. See [models and discovery](docs/reference/configuration-schema.md#models-and-discovery).
- Breaking: `validation.exact` must now be a string that is not empty or only spaces, and `numeric_answer` and `numeric_tolerance` finite numbers. Other values are refused before any request, in the same way. Before, a blank `exact` failed every paid sample, while `1` or `true` were compared as text: write `"1"` or `"true"` instead, and record that config's records and approvals again. See [validation](docs/reference/configuration-schema.md#prompts-validation-aliases-and-environments).
- Breaking: a `validation.golden` or `allowed_values` entry of only spaces, tabs, newlines or non-breaking spaces is now refused before any request, in the same way, and an `allowed_values` error names the entry by its position. Before, a blank `golden` failed every paid sample, and a blank `allowed_values` entry never matched a reply. A list with other valid entries, which could pass, is refused too: delete the blank entry, then make that config's records and approvals again. A saved result that holds a blank entry can no longer be replayed. See [validation](docs/reference/configuration-schema.md#prompts-validation-aliases-and-environments).
- Breaking: an unknown model `adapter`, an unknown `retry.retry_on` word and a `timeout_seconds` that is not a finite number above zero are now refused before any request, with exit 2 (`gate` exits 3, an MCP tool returns an error). Before, they were accepted: a mistyped `openai_responses` had been using the chat endpoint. A chat route needs no `adapter`, so a wrong name there can be deleted. A saved result that holds such a setting can no longer be replayed. The error names a wrong `retry_on` entry by its position. See [strict settings](docs/reference/configuration-schema.md#strict-settings).
- Breaking: a model's `max_tokens_parameter` other than `max_tokens` or `max_completion_tokens` is now refused before any request, with exit 2 (`gate` exits 3, an MCP tool returns an error). Before, the name was sent as written, so a misspelt one left the request without an output limit, and `model` or `messages` broke the request. With `adapter: openai_responses`, delete the setting: that route always sends `max_output_tokens`. See [strict settings](docs/reference/configuration-schema.md#strict-settings).
- Breaking: a benchmark run that you stop now keeps its finished results. The first Ctrl-C or terminate signal sends no further request, waits up to 5 seconds for open ones, saves what finished and exits 130 (Ctrl-C) or 143 (terminate, new). The result says `cancelled`, its decision is `inconclusive` (`run_cancelled`) and `--diff` and `--baseline` answer `ok: false` for it. A second signal exits at once. Before, Ctrl-C saved nothing. With `--no-save` the stopped result is printed to stdout. See [stopped runs](docs/reference/results.md#stopped-and-unsaved-runs).
- While a benchmark runs, each finished request is appended to a private `*.partial.jsonl` file in the output directory, which is deleted once the result is saved, so a killed run keeps what was paid for. When the result cannot be saved, it is now printed to stdout and the command exits 2; an output directory that cannot be written is refused before any request. See [stopped runs](docs/reference/results.md#stopped-and-unsaved-runs).
- Breaking: MCP `run_preflight` now saves the result of a live run to `results/` in the workspace and names the file in `result_path`. It refuses the run, before any request, when that folder cannot be written, resolves outside the workspace or is in use by another run. A result that cannot be saved is returned in a tool error. Stopping the server with Ctrl-C or a terminate signal during a run now saves what finished and exits 130 or 143. Mock runs write nothing. See [MCP paid runs](docs/automation/mcp.md#discover-the-safe-workflow).
- Breaking: the MCP server now reads the answer to its paid-run question, so an accepted answer starts one run; before, it asked again. The question names the models, the most requests and the maximum estimated cost, `requestState` is now an opaque token, and a declined answer is a tool error. The question also names a custom host, and a config with failing validation fixtures or no prompt selected is refused before it. The server asks again after 15 minutes, a restart or a config change. The env file is now loaded, and `discovery` models listed, before the question; a plan over a request or cost limit is refused there. A live run also loads the env file before discovery, so a key held only there is found. A `discovery` source on a host or key variable that `run_preflight` does not allow is refused without a question, before any request, so no key goes there unapproved; see [where keys may go](docs/automation/mcp.md#where-keys-may-go). `confirm_paid_run: true` still starts a run.
- Breaking: a live MCP `run_preflight` now reads its env file only to look up keys; none of its values enter the process environment. A file that sets `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, `NO_PROXY`, `SSL_CERT_FILE` or `SSL_CERT_DIR` (all six in any letter case) under a name the server's process does not set is refused before anything is sent. Before, such a variable could redirect a provider's key. Set it in the MCP server's own environment instead. See [MCP paid runs](docs/automation/mcp.md#discover-the-safe-workflow).
- Breaking: MCP `run_preflight` now sends a key only to the provider's own host and only from the provider's default variable. With `confirm_paid_run: true`, a model or `discovery` source that uses another host or `api_key_env` is a tool error: nothing is sent and the env file is not read. Before, any variable could go to any public host. Before the server's own question, a `discovery` source is held to the same rule, and the question also names a model's other variable. To allow more, start the server with `--allow-host HOST` or `--allow-key-env NAME`. A `mock` model with `adapter: openai_responses` is now treated as a live run. See [where keys may go](docs/automation/mcp.md#where-keys-may-go).
- Breaking: a wrong, missing or undeclared MCP tool argument is now a tool error that names it, not JSON-RPC error `-32602`; for a missing or undeclared one it also lists the accepted arguments. An unknown tool and `arguments` that is not an object are still `-32602`. See [MCP](docs/automation/mcp.md).
- Breaking: for `2026-07-28` clients an MCP tool result now has one text block, a summary or the error, and the JSON is only in `structuredContent`. Older clients still get the JSON as text too. The error for a result that cannot be saved now says that the result is in `structuredContent`.
- Breaking: MCP output schemas now name only top-level fields (`run_preflight` names only `result_path`, `models` and `decision`) and require none, which with a description for every input takes `tools/list` from 27.7 KB to 15 KB.
- An MCP error for a missing config or `verify` record now reads `nope.json: No such file or directory`.
- Breaking: an MCP message with an `id` but no string `method` now gets `-32600`, not `-32602`.
- Breaking: an MCP input line that is not UTF-8 now gets a `-32700` reply and the server keeps serving. Before, under a UTF-8 locale the server exited with a traceback, and under the `C` locale it could accept the line.
- `server/discover` now returns the same instructions as `initialize`, so clients on protocol `2026-07-28` get the guidance on verdicts and paid runs.
- MCP `run_preflight` is now marked `destructiveHint: true` and `idempotentHint: false`, because a confirmed live run spends money that cannot be undone and a repeat spends again. A client that reads these hints may ask for approval more often, also for a mock run. See [MCP](docs/automation/mcp.md).
- The `kimi-k3.1-pro` and `kimi-k3.1-pro-highspeed` price rows were re-read from Moonshot's [pricing page](https://platform.kimi.ai/docs/pricing/chat) on 2026-12-29 and re-dated; no price changed. They now become stale on 2027-01-29 (was 2027-01-21). See [current snapshots](docs/guides/current-snapshots.md).

### Added

- Every MCP tool now has a `title` for clients to show in place of its name. See [MCP](docs/automation/mcp.md).
- The call-site check (`--audit-source`, `migrate --source`, MCP `audit_source` and `migrate_plan`) warns with `may_break: max_tokens` when a swap, by named replacement or `--to`, moves a call to a model that thinks by default from one that does not: thinking counts toward `max_tokens`, so the reply can be cut off. Such a call that was `swap_only` is now `needs_review`; exit codes are unchanged. See [calls that still break after a swap](docs/guides/retirements.md#calls-that-still-break-after-a-swap).
- A bundled price for Moonshot's `kimi-k3.2-flash`: 0.30 input, 0.006 cached input, 0.30 for 5-minute cache writes and 1.20 output USD per million tokens, from the [pricing page](https://platform.kimi.ai/docs/pricing/chat). See [current snapshots](docs/guides/current-snapshots.md).
- `--audit-source` takes `--to MODEL`, and the MCP `audit_source` tool `to`: every checked call of that model's provider is then judged against it, not against its own model or the named replacement. MODEL needs a behaviour row, which today only Anthropic models have; any other is refused with exit 2 (a tool error over MCP). For a retired or retiring MODEL the report gives its status and date, and no call is `ok` or `swap_only`. Without it, output is unchanged. See [calls that still break after a swap](docs/guides/retirements.md#calls-that-still-break-after-a-swap).
- An attestation record names where each route's input and output prices came from (`priceSource`): `bundled`, `overlay`, `catalog`, `owner` or `null`, and `verify --json`, `gate --json` and the MCP `verify` and `gate` tools report it as `price_source`. It is reported, never judged, and older records pass as before. See [price source](docs/reference/results.md#price-source).

### Fixed

- A failing `--contract-check` no longer shows the fixture's response, which could hold private data or an unmasked credential. The `reason`, in text and `--json`, names the rule and the validator's error. It used to quote the start of the response, and for `additionalProperties` the error also named the rejected property. Open the fixture in your config to read them. See [output contracts](docs/guides/output-contracts.md).
- A run no longer copies a response property name that `additionalProperties` rejects into a sample's `evaluation_error`, in `--json` output, saved results and MCP `run_preflight`, so such a name also no longer sets off a failure hint. The error now reads `value has a property forbidden by additionalProperties`, naming the object in your schema that holds it. `response_preview` can still show the name. Result files saved by earlier versions keep it. See [samples](docs/reference/results.md#samples-and-profile-cases).
- `draft-contract` and the MCP `draft_contract` tool read large projects, real packages and long chains of `import *` files faster. Drafts do not change.
- Printed output no longer takes part of an `x-api-key` header name for its value and then prints the real value. `x-api-key_suffix: abc` now prints as `x-api-key_suffix: [REDACTED]` (before, `x-api-key[REDACTED] abc`), likewise `x-api-key-v2:`, `x-api-key_` and `x-api-key =`. `x-api-key=abc` keeps its `=`, and a name such as `x-api-key_` with no value after it is printed whole. `Bearer` and the token after it are now masked together, so `x-api-key: Bearer abc` no longer prints `abc`. Where a second header name stands in the value's place, as in `x-api-keys proxy-x-api-key: abc`, it is masked with its value. Where a name and a value cannot be told apart, as in `x-api-keyabc def`, both are masked, also where the name tail holds `sk-`, `AIza`, `xai-`, `LLM_<n>_` or 16 or more letters and digits in a row, the separator spans a line break or one `=` and a space follow the tail.
- Breaking: a run in which the prompt or a selected test would get no measured request (`repetitions: 0`, or `suite_repetitions: 0` for a test other than `load`) is now refused before any request, warmups included: it exits 2, MCP `run_preflight` returns a tool error, and no result is saved. Before, it sent its warmups and the other tests' requests, some of them paid, and then exited 1 (`api_failure`). `load` alone still runs with `suite_repetitions: 0`. See [configuration schema](docs/reference/configuration-schema.md).
- Under `python -m llm_preflight`, a usage error, `--help` and `--version` of the main command now name `python3 -m llm_preflight` instead of `__main__.py`, so the `--help` hint is a command that runs.
- Breaking: a run, and every other mode of the main command, `--replay` included, now refuses an empty `--prompt` or `--env` value, such as one from an unset CI variable: it exits 2 and names the flag, before any request. Before, the empty value counted as no flag, the run went ahead, and its result recorded the empty name, which `attest` refuses. To run without a prompt or environment, leave the flag out. See [the CLI reference](docs/reference/cli.md).
- Breaking: `gate` now refuses an empty `--prompt` or `--env` value, such as one from an unset CI variable: it exits 2 and names the flag, before it reads the config or a record. Before, it kept the empty name in the selection, which no record can match, and exited 1 (blocked) or 3 (cannot decide). To require a default run, leave the flag out. See [`gate`](docs/reference/cli.md).
- `pricing-refresh --write` no longer replaces or removes your incomplete price fields (`pricing_tiers`, or a single input, output, cached or cache-write rate) on a model with a bundled price, also behind an alias or on another `base_url`. Before, it did so while reporting `Pricing changes: 0`, and later dry runs no longer warned. A cache-write rate set alone on a model whose bundled price has none was saved under `official snapshot`, so a later price could drop it without a warning. Such rows now stay as they were, and a run prices them as before. After an earlier `--write`, restore your prices by hand: put them back and remove the other rates and the `pricing_metadata` it saved. See [pricing confidence](docs/guides/pricing-and-safety.md#pricing-confidence).
- Breaking: `gate --tests` with a value that names no test (`""`, or only spaces and commas, such as `","`) now exits 2 with `--tests needs at least one test name`, before the config or any record is read. Before, `--tests ""` was judged as a default run and could exit 0, and a value of only spaces and commas gave a decision that no record could satisfy. The MCP `gate` tool now returns a tool error with no decision for a `tests` value of only spaces and commas; it already refused an empty string. A workflow that passes an empty variable to `--tests` now fails: leave the flag out to require a default run. See the [CLI reference](docs/reference/cli.md).
- Breaking: the source audit no longer ends a YAML model list at a line that holds only templates, such as `{{- if x }}`, at or left of the column of the list's key. Before, the list's items below such a line were not read, so a retired one passed `--audit-source --ci`. Now they are reported (a value or a `[...]` list on the line right after it is still not read), `--ci` can exit 1 or 3 where it exited 0, and `retirement-pr` can edit those lines. See [what the scan reads](docs/guides/retirements.md#what-the-scan-reads).
- Breaking: a `--tests` value that names no test (`""`, or only spaces and commas, such as `","`) now exits 2 in every mode of the main command, before any request, with `--tests needs at least one test name`. Before, `--tests ""` counted as no flag, so a run, `--dry-run` and `--replay` used what the config selects, and the other modes ignored it. A value of only spaces and commas exited 2 on a run, `--dry-run` and `--replay` as unknown profiles, and on `--contract-check` as combined with `--tests`; `--doctor`, `--pricing-check`, `--catalog`, `--audit-source`, `--diff` and `--change-plan` ignored it. Leave the flag out to run what the config selects. See the [CLI reference](docs/reference/cli.md).
- Breaking: `--replay` of a run made with `--tests` now runs the same tests, also with `--dry-run`. Before, it ran what the config or `--env` selected instead, such as the top-level prompt 5 times, so requests, cost and exit code could differ from the saved run. It can now send different requests than before. A `--tests` or `--prompt`, or `--migration-check`, on the replay still wins. A result saved before 2.22.0 replays the tests it ran, also under an `--env` that sets other `profiles`. A run or `--dry-run` of a result that does not name its `--tests` selection exits 2 before any request. See [the CLI reference](docs/reference/cli.md).
- `draft-contract` no longer takes many seconds on a file of a few tens of kilobytes that has many LLM calls in one function, a long chain of assignments, or a model that is used by many fields, and models nested hundreds deep now give a draft instead of a `RecursionError`.
- Breaking: `--diff --ci` exited 0 when the current result's own decision was `inconclusive`, such as a mock-only run or one with unknown or stale prices. It now exits 3 when nothing else is wrong, and `ok` is `false` in `--diff` output, `baseline_diff` and the MCP `diff_baseline` tool, with the warning `the current result's own decision is inconclusive`. A `decision` that cannot be read counts the same. `--baseline --ci` exit codes do not change. When that decision is the only reason, `report` now shows the baseline comparison of such a `--baseline --json` result as `inconclusive`, where it showed `pass`. See [baseline comparison JSON](docs/reference/results.md#baseline-comparison-json).
- Breaking: a saved result with `NaN`, an infinite number or one too large for a float in a compared field is now refused by `--diff`, `--baseline` (before any request) and MCP `diff_baseline`: exit 2 or a tool error. Before, a `NaN` rate could pass `--diff --ci`, and a very large integer ended in a traceback. See [baseline comparison JSON](docs/reference/results.md#baseline-comparison-json).
- A value in `presets` or `require_parameters` that is not text is now refused with a message that names the entry, such as `'presets[1]' must be a string, got dict`. Before, it said only that the setting `must be a list of strings, got list`.
- A dry run without `max_estimated_cost_usd` now says why the cost is unavailable when a setting or a saved price is the cause, for example `Cost: unavailable; the cost is unknown because of request.provider_options.service_tier`. `--dry-run --json`, the `plan` of `migrate --json` and MCP `dry_run_plan` carry the reason as `unknown_cost_reason`, also when only the maximum cost is unknown. A missing price alone prints what it did before. An Anthropic `inference_geo` that has no price multiplier, such as `eu`, is now named too, also in the refusal under a cost limit and in the `migrate` and `retirement-pr` text. Before, the refusal said only that pricing is unknown, and `migrate` and `retirement-pr` blamed a missing price. This change alone leaves cost figures, which configs are refused, exit codes and approval receipts unchanged. See [dry-run plan fields](docs/reference/results.md#dry-run-plan-fields).
- Breaking: `--env` now works with a config whose `input_images` are set only under that environment, for runs, `--dry-run`, `gate` and `attest`. Before, a run or `--dry-run` exited 2 and `gate` could not decide (exit 3), with `request.input_images requires a configuration file`. A `_config_dir` key written by hand in a config or an environment is now ignored: image paths are always read from the config file's folder.
- Breaking: `--replay` now works with a result whose `input_images` are in `prompts[].request`, or set only under the environment that `--env` selects. Before, it exited 2 with `input_images requires a configuration file`. The images are read from the folder of the config at `source_config_path`.
- Breaking: `--replay` no longer uses a `_config_dir` written in a result file. Before, it could choose the folder images were read from. A replay with images in any scope now exits 2 without a recorded `source_config_path`, or with a network one unless `--trust-result-routes` is given, as it did for images in the top-level `request`. See [results](docs/reference/results.md).
- With `--replay --trust-result-routes`, the `error:` line now names a relative `source_config_path` whose file is nested too deeply. Before, it did not name the file.
- HTML from `report` on standard output is now ASCII, with each non-ASCII character written as an HTML character reference. Before, on a terminal that could not print one, `report` stopped with an encoding error (exit 2) and printed no page. `--output` files and `--format markdown` are unchanged.
- `--audit-source` is faster on large YAML files and on reports with many references in one file. What it finds, its output and its exit codes are unchanged.
- `draft-contract` and the MCP `draft_contract` tool no longer draft an Enum's private name (`__x`) as an allowed value: from Python 3.11 on it is not a member, unless the class name starts with `_`. Python 3.10 still makes it a member. A saved contract is not changed: draft it again.
- Breaking: `attest` no longer writes a record over the 1 MiB (1,048,576 bytes) that `verify`, `gate` and `attest --force` read. Before, it wrote the record and exited 0, and all three then refused it; now it exits 2, names the size and the limit, writes nothing and leaves an existing `--output` unchanged. The Action with `attest: "true"` fails at that step and uploads no record. An oversized record from an earlier version is still refused by `--force`; delete it by hand. See [CLI reference](docs/reference/cli.md).
- The terminal report now prints `CONTRACT DIAGNOSTICS` as its own section before `EXECUTIVE SUMMARY`. Before, it came between that heading and the summary lines.
- `draft-contract` and the MCP `draft_contract` tool now draft the stricter limit for an integer field that has both `ge` and `gt`, or both `le` and `lt`, in one `Field(...)` or across several. Before, `Field(ge=10, gt=0)` drafted `minimum: 1` and `Field(le=5, lt=100)` drafted `maximum: 99`. A saved contract is not changed: draft it again. See [draft a contract](docs/guides/draft-contract.md#what-it-maps).
- `draft-contract` and the MCP `draft_contract` tool no longer draft an Enum's `_ignore_` text, the names it lists, `_order_` or another `_sunder_` or `__dunder__` name such as `__version__` as allowed values. A saved contract is not changed: draft it again. See [draft a contract](docs/guides/draft-contract.md#what-it-maps).
- A command that runs across midnight UTC now uses one date for its prices, retirement verdicts, exit code and the ages and days left it prints, and so does each MCP call. Before, the date was read again along the way, so one dry-run plan could judge retirements on one day and price on the next. One exception: while a paid run works out what its replies cost, the date is still read for each, to tell whether Gemini 4 cache writes are billed yet and whether a price covers a longer cache lifetime.
- `--diff`, the `baseline_diff` of a run and MCP `diff_baseline` now list removed models in the order of the baseline's models, the same on every run; before, the order changed between runs. See [baseline comparison](docs/reference/results.md#baseline-comparison-json).
- MCP `run_preflight` no longer asks a `2026-07-28` client with `elicitation` to approve a paid run that it would then refuse because no model was found or a selected model is not a text model. It returns that refusal as a tool error. See [the server asks](docs/automation/mcp.md).
- Breaking: a `:nitro` model on `provider: openrouter` or an `openrouter.ai` `base_url` now has an unknown cost, because it can be served at priority prices. A run with `max_estimated_cost_usd` is refused and a result is never `complete`; before, it was priced as standard, also with `service_tier: "default"`, which does not lift this. The suffix counts in any letter case, and the report names it. Without a cost limit, a run of such a model now ends `inconclusive` and exits 3 where it could exit 0. If your prices are the priority ones, set `pricing_metadata.service_tier` to `"priority"`. An approval receipt for such a config can stop matching; record it again. See [pricing and safety](docs/guides/pricing-and-safety.md).
- Breaking: a `:online` model on an `openrouter.ai` `base_url` under another provider, such as `openai_compatible`, now has an unknown estimated and maximum cost, as on `provider: openrouter`, so a run with `max_estimated_cost_usd` is refused. Before, both left out the search fee. An approval receipt for such a config can stop matching; record it again. On `provider: openrouter` the suffix now also counts in any letter case and in the middle of the ID (`v/m:Online`, `v/m:online:free`), so a run with a cost limit that was accepted before is now refused.
- Breaking: a run that uses hosted search or a tool the provider runs now ends `inconclusive` (exit 3) where it could exit 0, and no setting brings the pass back. Its requests report no cost, because the fee is not known: before, the result priced the tokens only and could say `cost_confidence: complete`. This covers the `tools`, search and server settings and the `:online` suffix listed under [pricing and safety](docs/guides/pricing-and-safety.md). A switched-off setting and your own function tools are unchanged, as are results saved earlier. So are the reported costs with Anthropic's client tools on `provider: anthropic`, which you run (`bash_*`, `text_editor_*`, `memory_20250818`, `computer_20250124`, `computer_20251124`, `computer_toolset_20260801`, `browser_toolset_20260801` and `wait_20261101`), and with OpenRouter `plugins` whose every entry has `enabled: false`; their maximum cost stays unknown. Remove the setting or suffix to get a known cost.
- Breaking: on `provider: openrouter` or an `openrouter.ai` `base_url`, a tier endpoint in `provider.order` or `provider.only` (such as `fireworks/fast`), and a `service_tier` of `auto`, `standard`, `standard_only` or `unspecified`, now make the cost unknown: a run with `max_estimated_cost_usd` is refused, and one without ends `inconclusive` (exit 3) where it could exit 0. Before, both were priced as standard, so the maximum could be below the real cost. If your prices are for that tier, name it in `pricing_metadata.service_tier`. An approval receipt for such a config can stop matching; record it again. See [OpenRouter tiers](docs/guides/pricing-and-safety.md#openrouter-tiers).
- Breaking: on `provider: openrouter` or an `openrouter.ai` `base_url`, a model ID with `@preset/`, in any letter case, is now refused before any request, with or without a cost limit: a run and `--dry-run` exit 2, `--doctor` exits 1 and MCP tools report the error. A preset can set another model or a system prompt, so use the model ID without `@preset/` and put the settings in the config. Before, the request was sent and priced as standard. See [configuration](docs/reference/configuration.md).
- An OpenRouter request that asks for no tier is now sent with `service_tier: "default"`, so it is not served from a priority endpoint at a price the maximum cost did not count. This keeps `flex` endpoints out too, also for a `:floor` model and for an open-weight model with two or more providers. A check no longer reaches priority or `flex` endpoints unless you set `service_tier`, so it can cost more than before and use other endpoints than your application. This change alone does not change approval receipts or attestation records. See [OpenRouter tiers](docs/guides/pricing-and-safety.md#openrouter-tiers).
- Breaking: the maximum, estimated and reported cost of an OpenRouter model that charges more above a prompt size now use the listed rate for longer prompts, and written cache tokens there cost at least that input rate, so a run with a cost limit can be refused where it passed. Before, the base rate was used, and a run could cost more than its limit. A listing whose price conditions cannot be read now gives no price. See [pricing confidence](docs/guides/pricing-and-safety.md#pricing-confidence).
- Breaking: a catalog price saved earlier (`live catalog` or `openrouter routed`, without `pricing_tiers`) now has an unknown cost above 32,000 input tokens, because it does not say what long prompts cost: a run with a cost limit is refused, and one without ends `inconclusive` (exit 3). This also applies to a model with no dearer price. Run `llm-preflight pricing-refresh CONFIG --write` once. See [pricing confidence](docs/guides/pricing-and-safety.md#pricing-confidence).
- Breaking: `pricing-refresh` now replaces or removes `pricing_tiers` together with the rates, tiers added by hand too, unless the price's `pricing_metadata.source` is `user override`. Before, it left them in place, so they could override the refreshed rates.
- A saved result's `source_config` no longer records the 256 output limit that a top-level `low-latency` or `structured` preset filled. In a config copied from it, a prompt's own `max_tokens` now wins under `--tests`, and without the preset and without a limit of your own, the default 256 applies. `settings.request` still shows the limit. MCP `run_preflight` results change the same way. A copy from an earlier result still holds it: remove `max_output_tokens` there. See [result files](docs/reference/results.md).
- Breaking: `draft-contract` and the MCP tool `draft_contract` no longer draft a type for a value that a validator takes first (`mode="before"`, `"wrap"` or `"plain"`, `pre=True`, `BeforeValidator`, `WrapValidator`, `PlainValidator`), so a reply in another shape is no longer rejected. This includes a reused validator, `name = validator(...)(function)`, and a validator inside an `if` or `try` in the class body. For a key kept this way, `rules[].value.schema` in `--json` and MCP output is `null`; before, it was always an object for a Python model. A field keeps only its key when its type is one that always has to be present, so not for `Optional`, `Any`, a union or an alias, and a model-level validator leaves out the whole model. Before, a drafted model with such a model validator, or with such validators on fields that are all optional, exited 0 with a draft; it now exits 1. A validator counts also when the name that is used can lead to one in the files read: held in a variable, container or class attribute, made by a helper, or renamed. In `Annotated`, a name from a module that was not read now drops the type and is listed under `not_inferred`, also when it is harmless, such as LangGraph's `add_messages`. `Field` and the validators are now read when the import renames them (`Field as F`), also in a quoted annotation, where an alias, a default and `NotRequired` are now read as well. A field whose value or metadata can lead to a `Field` that is not written there, such as `F = Field` or `Named = Field(...)`, is now left out and listed; before, it was drafted without the alias and default. A contract you saved earlier is not changed: draft it again and review it. See [where a draft can reject a valid reply](docs/guides/draft-contract.md#where-a-draft-can-reject-a-valid-reply).
- Breaking: a provider reply with an input, output or cache token count above 2^53 is now invalid usage: the cost is unknown, the count is left out of token totals, and a run with a complete reply ends `inconclusive` (exit 3). Before, a count too large for a float ended the run with a traceback or reported it as `fail` (exit 1), and a count such as `10**308` could `pass` (exit 0) with an infinite cost, or end in a traceback over several requests. A configured `max_output_tokens` above 2^53 now has an unknown planned cost, and the refusal under a cost limit names the setting. See [results](docs/reference/results.md).
- Breaking: on the Anthropic route, an invalid input count in a later stream event, such as a negative or fractional one, now makes the cost unknown, so a run with a complete reply ends `inconclusive` (exit 3). Before, the request was priced on the earlier event's count and could `pass` (exit 0).
- `draft-contract` on a JSON schema whose `minimum` or `maximum` is too large for a float now skips that bound and says so. Before, it ended with a traceback.
- Breaking: a malformed model listing from any discovery provider is now refused with one error line that names the provider, instead of a traceback: a response that is not an object, a model list that is not a list, a row that is not an object, a model ID that is missing, null or not a string, or another wrongly typed field. A display name that is a list or an object is refused on a row that `include`, `exclude` and `limit` keep. `typesafe` still skips a row without an ID and reads an empty or null model list as no models. Before, a few listings that are now refused were read: as empty, with a model ID that is not a string, or, by a run, `--catalog`, `--pricing-check` and `pricing-refresh` (which keeps up to 1,000 rows, whatever `limit` says), with such a display name. They now exit 2 too (`--doctor` 1).
- An `openrouter` model whose price is marked `user override` is no longer told to refresh the catalog price, whether that price is unknown or stale. A `null` input or output rate in `pricing_tiers` is now named as needing a value, and removing the last tier's limit is offered only where that prices the model. Only the advice text changes; statuses and exit codes do not.
- Breaking: a model with no input and output price of its own, whose last `pricing_tiers` entry has a limit, is now reported as `unknown`, because larger requests have no price. `--pricing-check` exits 1 where it said `priced` and exited 0, and `require_current_pricing` refuses the run with exit 2, also when every prompt fits the last tier. Without that setting, a run that passed now ends `inconclusive` (exit 3) and `gate` does not accept its record. A new record says `priceSource: null` instead of `owner`; existing records do not change. Give the model its own `input_cost_per_million` and `output_cost_per_million`, or remove the last limit if that tier's price has no upper bound. See [pricing and safety](docs/guides/pricing-and-safety.md).
- Breaking: the source scan now reads a plain YAML value that goes on over a later line as one value. Before, its first line was taken as the whole value, so `note: gpt-4` followed by an indented `is great` was reported and `--ci` could exit 1 or 3; now it exits 0 for that sentence. At a model key such a value is counted as skipped, or as runtime-built when it holds a template. See [what the scan reads](docs/guides/retirements.md#what-the-scan-reads).
- Breaking: the estimated and maximum cost of a plan no longer differ in the last digit between Python 3.10/3.11 and 3.12 or later, so an approval receipt recorded on one verifies on the other. Before, a cost limit equal to the maximum could also refuse the run on 3.10/3.11 only. A receipt or `retirement-pr` approval line made on Python 3.10 or 3.11 can stop matching; record it again.
- `--audit-source` and `--change-plan`, in text and `--json`, now show a file or folder path that looks like a credential as `[REDACTED]`, as does the config path in the commands `--change-plan` recommends, which then do not run as printed. The files are still read, and decisions, counts and exit codes are unchanged. A script that opens a `path` from `--audit-source --json` or `--change-plan --json` no longer finds such a file. So for such a file the Claude Code plugin's Stop hook does not report again when one unknown model ID replaces another on the same line (see [repeated results](docs/automation/claude-code-plugin.md#repeated-results)). Harmless names that match the pattern are masked too: `sk-learn/a.py` shows as `[REDACTED]/a.py` and `sk-demo.py` as `[REDACTED]`. A locale name such as `sk-SK` shows as before. See [results](docs/reference/results.md#source-audit-json).
- An attestation record no longer copies the text of a config's `pricing_metadata.as_of` into a route's `pricingAsOf` when it is not a date. The field is the date as `YYYY-MM-DD`, or `null` when there is none or it is written any other way. Records already written verify and gate as before. See [results](docs/reference/results.md).
- A run, `--dry-run`, `--catalog`, `--pricing-check`, `--doctor` and MCP `run_preflight` now check every `discovery` source before they read the first one. In these, a source with no positive `limit`, an unsupported provider, a `base_url` that is empty, masked or unusable, an unset key variable or an `include` or `exclude` that is not a valid regular expression is refused while nothing has been sent; before, the sources ahead of it had already been read. A bad expression now ends in one error line, not a traceback, and is refused also where its source would have returned no model. An empty `base_url` on a provider with no default one is now reported as missing. See [configuration](docs/reference/configuration.md#openai-compatible-endpoints). `pricing-refresh` also checks every source it reads before the first one; it still needs no key.
- Breaking: a `discovery` source with no `base_url` whose provider has no default one, such as `openai_compatible`, now exits 2 with one error line that names `base_url`, and sends nothing. `--catalog` does the same, and `--doctor` reports a failed check (exit 1). Before, these ended in a `KeyError` traceback, after any earlier source had been read.
- Breaking: `--replay` no longer gives a model that `discovery` found the `adapter`, `response`, mock timings or price of a `models` entry that only shares its name. Before, such a replay could use the wrong endpoint or cost, so its result or exit code can change. See [CLI reference](docs/reference/cli.md).
- Breaking: `--replay` now keeps the recorded settings of a `models` entry whose `provider` is empty, such as `adapter` and `api_key_env`, and takes its `headers` from the config that ran it, as for other entries. Before, a replay of such an entry with `adapter: openai_responses` and no `name` exited 2 and sent nothing; it now runs and sends its requests. With a `name`, it sent them without that key variable or those `headers`.
- `retirement-pr` now lists a suffixed value such as `gpt-4o@20250414` under "Not changed" when the same line also holds the plain ID. It used to leave that value out.
- `init --template provider` for `gpt-5.6-cyber` and `gpt-6.2-cyber` now sets `adapter: openai_responses`. Before, both configs were set up for Chat Completions, which these models do not support: the `gpt-5.6-cyber` one passed `--dry-run`, and `--dry-run` refused the `gpt-6.2-cyber` one for its cost cap (next entry). See [current snapshots](docs/guides/current-snapshots.md#bundled-official-snapshots).
- `init --template provider` for `gpt-6-cyber`, `gpt-daybreak-blue-latest` and `gpt-daybreak-red-latest` on `openai` now sets `adapter: openai_responses` too. Before, their starters were set up for Chat Completions, which these models do not support. The two Daybreak aliases have no bundled price, so add your own rates before `--dry-run` accepts their starter's cost limit. Existing configs are unchanged. See the [configuration reference](docs/reference/configuration.md).
- `init --template provider` for `gpt-6.2-cyber` now writes a config that its own `$0.05` cost cap accepts: `request.max_output_tokens` is lowered from 128 to fit. Before, `--dry-run` refused the new config. The cap, the three-request limit and the starters for other bundled models are unchanged. A price row in `.llm-preflight/models.json` counts when `init` sets the limit, so a model whose price you raised there can get a lower limit too. Where a price in that file for an OpenAI GPT-5.6 or later model (`openai` or `openrouter`) states no cache-write rate, the starter sets `prompt_cache_options.mode: "explicit"`, so it runs without prompt caching and its cost stays known. The `gpt-5.6-cyber`, `gpt-6-cyber`, `gpt-6.2-cyber`, `gpt-daybreak-blue-latest` and `gpt-daybreak-red-latest` starters on `openai` cannot take that setting: `init` writes them and warns that their cost limit refuses them until you add the rate. See [pricing and safety](docs/guides/pricing-and-safety.md#pricing-confidence).
- Breaking: for a config with only `prompts` (no `prompt` and no `profiles`), `migrate --output` and `retirement-pr` priced the candidate as an empty prompt and `migrate` printed commands to record and run it. `plan` is now `null`, no cost or command is shown, and both say what to set; the candidate is still written and exit codes are unchanged. See [the candidate config](docs/guides/retirements.md#candidate-config).
- The `safe_next_command` of a contract failure now repeats the run's `--env`, `--smoke`, `--migration-check`, `--prompt` and `--tests`, so it plans what ran and is no longer refused for a config with only `prompts`. If a selected name is masked, it names `--doctor --json` instead. With a known config path, both forms also repeat a file named with `--models-data`, so the command reads the same rows. See [the decision contract](docs/reference/decision.md).
- For a config with only `prompts`, the `migrate` next steps that say to run `--dry-run` now add `with --prompt NAME or --tests NAME,...`. Without a selection, the dry run is refused. See [model retirements](docs/guides/retirements.md).
- The commands that `gate`, `--change-plan` and `safe_next_command` print now join a prompt, test or environment name that starts with `-` to its flag, as in `--prompt=-name`. Before, the command was refused.
- The next command of a retirement verdict (`Next:`, `next_command`, `next_commands` and `next_step` in `migrate`) now repeats a file named with `--models-data`, so it plans on the same rows. Before, it left the flag out. In these commands, `migrate`'s follow-up commands included, a part of the path that looks like a credential is masked, and a file name starting with `-` is printed with `./`, so the command runs. This change alone leaves approval receipts valid. See [your own model rows](docs/reference/configuration.md#your-own-model-rows).
- `kimi-k3.2-flash` now takes `reasoning_effort` `medium` and `xhigh`, as Moonshot's [parameter reference](https://platform.kimi.ai/docs/api/models-overview) lists; before, they were refused. The refusal of a Moonshot effort now names the model and its levels. See [native providers](docs/guides/native-providers.md).
- Breaking: `attest --force` no longer replaces the benchmark config with the record: an `--output` that names the config, given with `--config` or recorded in the result, is refused. Before, it replaced the config with the record and exited 0; now it exits 2 and writes nothing. See the [command reference](docs/reference/cli.md).
- The `error:` line for a JSON file nested too deeply now names that file. Before, most commands printed Python's recursion text, which named no file. The exit code is unchanged.
- Breaking: `--diff` and `--baseline`, and the MCP tool `diff_baseline`, no longer report `ok: true` when the baseline has no model. `--diff --ci` then exits 1 (before, 0), and so does `--baseline --ci` (before, the run's own exit code). Whenever no model is in both results, `ok` is `false` and `warnings` says `nothing was compared: no model is in both results`. See [baseline comparison JSON](docs/reference/results.md#baseline-comparison-json).
- On a terminal whose encoding cannot print a character, such as an ASCII one, the command line now writes it as a JSON escape (`\u2022`), so printed JSON still parses, and keeps its usual exit code. Before, `--dry-run` and `--audit-source` failed with a codec error, and a finished run ended in a traceback instead of its report.
- A `--max-age-days` value of `verify` or `gate` that is not a whole number now names the accepted value, 1 to 3650.
- The `init --provider foundry` and `bedrock` errors now link to the online guide instead of naming an example file that a pip install does not include.
- A result file that cannot be written whole, such as on a full disk, is now removed instead of being left cut off in the output directory. Files already written whole stay. See [stopped and unsaved runs](docs/reference/results.md#stopped-and-unsaved-runs).
- A reply with an unclosed code fence followed by a lot of white space no longer takes seconds to check.
- Breaking: a Claude request that the Anthropic documentation says the API rejects is now refused before any request, with exit 2: a sampling value other than the accepted default, `temperature` with `top_p`, a `thinking` type or budget, or a forced `tool_choice` that the model does not take, and any sampling parameter with `api_version` `2026-10-21` or later. Before, many were sent and failed after approval. `temperature: 1` or `top_p: 0.99` alone is now sent where the model accepts it, also on models that refused every sampling parameter before. `request.temperature` is no longer sent to Claude Mythos 5. See [native providers](docs/guides/native-providers.md#claude-request-checks).
- Breaking: `functions` in `request.provider_options` is now refused on `moonshot`, `minimax`, `mistral`, `meta`, `cohere`, `foundry` and `bedrock`, as `tools` already is, with exit 2 before any request (`--doctor` exits 1; MCP `validate_config` returns `ok: false`, and `dry_run_plan` and `run_preflight` return a tool error). Before, the function definitions were sent to the provider. A `--replay` of a saved result that holds `functions` is refused too. Remove `functions` from the config.
- Breaking: `web_search_options`, `search_parameters`, `enable_search`, `plugins`, `mcp_servers` and `data_sources` in `request.provider_options` are now refused on `moonshot`, `minimax`, `mistral`, `meta`, `cohere`, `foundry` and `bedrock`, with any value, also one that switches the feature off, with exit 2 before any request (`--doctor` exits 1; MCP `validate_config` returns `ok: false`, and `dry_run_plan` and `run_preflight` return a tool error). Before, they were sent to the provider unless `max_estimated_cost_usd` refused them; Foundry already refused `data_sources`. A `--replay` of a saved result that holds one is refused too. Remove the key, or move it from `all` to the section of the provider that uses it. See [native providers](docs/guides/native-providers.md#request-and-price-limits).
- Breaking: `provider_options.stream` and `stream_options` are now refused on every route, with exit 2 before any request. Before, some routes sent them, which could fail a sample or leave it without token counts.
- When `migrate` or `retirement-pr` refuses a setting that the replacement does not take, the message now names the old model, the replacement and the setting to change.
- Breaking: `--ci` no longer passes on a stale row in your models data file for an alias the bundled snapshot reports as `alias_unmapped`. It now exits 3, as it does without the file, and the `stale` verdict lists the `alias_candidates`. This covers `--audit-source`, `--doctor`, `--dry-run` and `migrate`. See [exit codes](docs/guides/retirements.md#exit-codes).
- Breaking: a service tier other than standard (`service_tier`, `serviceTier` or `speed`, also a cheaper one such as `flex`) is no longer priced as a standard request. The cost is unknown, so a run with a cost limit is refused and a result never says `cost_confidence: complete`. Before, the standard price was used and a dearer tier could pass the limit. If your own prices are for that tier, name it in `pricing_metadata.service_tier`; they then count only for requests that send it or, on an OpenRouter model, name only endpoints of that tier in `provider.order` and `provider.only` (a `flex` price also needs `provider.only` or `allow_fallbacks: false`). Without a cost limit, such a run also changes: its cost is unknown, so it ends `inconclusive` and exits 3 where it could exit 0. See [pricing and safety](docs/guides/pricing-and-safety.md).
- Breaking: `provider_options.fallbacks` is now refused on every route, and `models` and `preset` on a `base_url` on `openrouter.ai` or one of its subdomains too, with exit 2 before any request. Before, they were sent, so another model could answer and be priced as the planned one.
- Breaking: an OpenRouter model that charges a fee per request now has no known price from the catalog. Before, only its token prices counted, so such a model could show a cost of $0. Without a cost limit, a run of such a model now ends `inconclusive` and exits 3 where it could exit 0, and `--pricing-check` exits 1 where it exited 0. `pricing-refresh --write` removes a price that a catalog saved earlier (`live catalog` or `openrouter routed`) when the catalog now lists the model without one; prices you set stay.
- A run whose name reads like an API key once in a file name, such as `xai-smoke-test` or `summary-sk`, now saves its files without the name, so the MCP reply names a file that exists.
- Breaking: call-site check: two requests the API rejects were `ok` and are now `still_breaks`: a prefill whose written text ends in a space, tab or line break, on a model that takes a prefill, and `thinking` `enabled` without `budget_tokens`. With `--ci --fail-on-call-sites` such a call now exits 1. See [calls that still break after a swap](docs/guides/retirements.md#calls-that-still-break-after-a-swap).
- Breaking: call-site check: a call with a `**kwargs` that cannot be read is no longer `still_breaks` on a setting written beside it, which an `extra_body` in the `**kwargs` may replace; it is `needs_review`. With `--ci --fail-on-call-sites`, such a call exited 1 and now exits 0. A call that writes its own `extra_body`, read in full, stays `still_breaks` on a written setting, because the `**kwargs` cannot hold a second one.
- `retirement-pr` no longer prints a locale such as `sk-SK` as `[REDACTED]` where it is a folder name or ends a file name with at most one short extension (`locales/sk-SK/`, `sk-SK.json`), so the Action can commit such files. Other forms, such as `sk-SK.messages.json`, and any other text that reads like a key are still masked.
- `retirement-pr` no longer reports an unchanged Git LFS file as an uncommitted change. Git filters stay off: the file is compared with the hash and size in its committed pointer.
- Breaking: `attest` refuses an `--output` that names the result itself, also with `--force`. Before, it replaced the result with the record and exited 0; now it exits 2 and writes nothing.
- Breaking: `--audit-source`, in the CLI and MCP, now reads a model in three YAML layouts it missed, so `--ci` can exit non-zero where it exited 0: after a word with an apostrophe (`don't`) inside `{...}`, as a `>` or `|` block of one line, and in a `{...}` over several lines below a nested list item (`- - run`). A model ID that is exactly one bundled row's ID now takes that row's provider, also when its prefix suggests another: `glm-5-2` is Mistral's retired model, not Z.ai's unknown one. `retirement-pr` can now edit these. `--change-plan` uses the same reader: a changed file whose only model is in one of these layouts now gives `requires_preflight_review: true` where it gave `false`, which a CI step or the Claude Code plugin hook may act on. See [the retirements guide](docs/guides/retirements.md).
- Breaking: a list copy made with `[*messages]`, `.copy()`, `+` or `*` (`messages * 2`) shares its messages, so the call check now treats storing it under a name or handing it on as holding the list under a second name. Such a call needs review where it was `still_breaks`, even when the copy is only read, so `--ci --fail-on-call-sites` can exit 0 where it exited 1. See [calls that still break after a swap](docs/guides/retirements.md#calls-that-still-break-after-a-swap).
- A JavaScript or TypeScript line with many escaped quotes or backticks no longer takes seconds to scan.
- A YAML line with many escaped quotes no longer takes seconds to scan.
- Breaking: `--audit-source`, in the CLI and MCP, now reads a YAML model behind an anchor or tag (`- &a codestral-2501`, `[!!str codestral-2501]`, `{a: &a codestral-2501}`) as the value without it, so `--ci` can exit non-zero where it exited 0. Before, such a value was counted as skipped with its anchor, or not counted. `retirement-pr` can now edit it and keeps the anchor or tag. See [the retirements guide](docs/guides/retirements.md).
- Breaking: a `{{`, `{%` or `{#` in a YAML comment, or in a quoted string that starts and ends on one line, no longer opens a template when its closing mark is on a later line. That mark could make the source scan miss a model ID in the lines between, so `--ci` can exit non-zero where it exited 0. The other way round, a template that did start in a `#` comment and closes on a later line can now lose the model ID after it, so `--ci` can exit 0 where it exited non-zero.
- `draft-contract` and the MCP tool `draft_contract` read a long chain of classes, each based on the one before, much faster.
- `draft-contract` and the MCP tool `draft_contract` no longer end in a `RecursionError` traceback on a chain of over a thousand such classes.
- `--audit-source` and the MCP `audit_source` tool scan some large YAML files faster.
- `--audit-source` and the MCP `audit_source` tool scan many YAML files with template placeholders, such as Helm charts, and most files with very long key lines faster. What they find is unchanged.
- The source scan uses less CPU on Python code, so `--audit-source`, `migrate` and the MCP tools `audit_source` and `migrate_plan` finish sooner. What it finds is unchanged.
- The maintainer source-watch script now treats price wordings such as "$0.04 per generated image", "/ generation", "/images" and "per 5 seconds" as image or video prices, and reports a token price that starts with a media word, such as "$8 / image input tokens", again.
- The maintainer source-watch script now reports a token price written as a list, such as "$8 / image, audio and video tokens", and no longer reports an image or video price only because "text" follows a "|" or a 3 or 4 digit token count follows in brackets, as in "$0.039 per image (1290 tokens)"; a count of 1000 is still reported.
- Breaking: `--change-plan` reported no signal for a model built at run time, such as `model=f"gpt-{tier}"`, or a value the scan skips, such as `model: local`. A file with no other signal gave `requires_preflight_review: false` and now gives `true`, so a CI step that gates on it stops passing, and the Claude Code plugin can now run the contract check and block the turn on a failing fixture. Each such line is a trigger of the new kind `runtime_built` or `skipped`, which carries only `path`, `line` and, for a deleted or staged copy, `change`. See [change plans](docs/automation/change-plans.md).
- A provider's error reply could leave a custom header value, a token in the `base_url` path or query, or part of a cut API key in the saved `samples[].error`. Such values of eight characters or more are now written as `[REDACTED]` or cut off, also when the reply escapes them with backslashes, `\uXXXX` or `%XX`. Shorter values, and other encodings such as base64 or HTML entities, are not masked. See [sensitive data](docs/guides/pricing-and-safety.md#sensitive-data).
- A preset on a `provider_options` value that is not an object, or a `validation.consumer` that is not a string, now ends in a config error instead of a traceback. A `capabilities.output_modalities` that is not a list now reads as not set.
- A list where a provider option takes a word, an `--env` that names a note, and an environment or alias that leaves out a required setting now end in a config error instead of a traceback. An environment's prompt needs `prompt`; `prompt_file` is not read there.
- `pricing-refresh --write` on a config with `prompt_file` no longer writes `prompt` beside it, which the next command refused.
- A reply of an unexpected shape, or one the HTTP client could not read, could end a run with a traceback. It is now a failed request.
- Breaking: a run could spend past `max_estimated_cost_usd`. The maximum cost now covers every pricing tier the input can reach, a cache-read rate above the input rate, and a system prompt made of parts that hold many DEL characters; it is unknown, so a cost limit refuses the run, when a tier in reach has no price, also a tier without a cache-write rate where another tier states one and the model states none. The estimated cost rises only where the cache-read rate is the dearest. Record approval receipts again for configs with such prices. See [the maximum cost](docs/guides/pricing-and-safety.md).
- Breaking: a price written as text, or one that is negative, `NaN`, infinite or `true`, is now refused before any model request and the message names the model and field. Before, the command went on and a live run could send a request before it failed. OpenRouter's `-1` price for a route that varies is now unknown instead of a negative price. A `null` input or output rate in a tier now makes `--pricing-check` report `unknown` and exit 1, and `require_current_pricing` refuse the run, also when the model has its own prices; before, it reported `priced` and exited 0. See [the pricing guide](docs/guides/pricing-and-safety.md).
- Breaking: `gate`, in the CLI and MCP, now exits 3 (`record_error`) when a folder inside `--records` cannot be listed, or a `*.preflight.json` entry is a broken link or cannot be read. Before, it was passed over, so an older pass could decide and the exit was 0; some of these stopped with exit 2, or a tool error over MCP. See [proof of preflight](docs/guides/proof-of-preflight.md).
- Breaking: on a config with `profiles`, `--prompt NAME` now sends only NAME, judged by its own `validation` and `validation_fixtures`, else the top-level ones. Before, it ran the `profiles` instead, so NAME was sent only when they listed it. NAME is now sent `repetitions` times per model (default 5), plus `warmups` requests in addition (default 1), so a default run sends 6 per model, where before each case of the `profiles` was sent `suite_repetitions` times (default 1), so a run can send more or fewer requests and its cost can change; `max_requests` and `max_estimated_cost_usd` still apply. `gate --prompt` blocks records of the old runs, with `selection_changed` when `repetitions` and `suite_repetitions` differ and `contract_changed` when they are equal. An approval receipt written for such a run now verifies as `mismatch` (exit 1), so record it again. See [the CLI reference](docs/reference/cli.md).
- Breaking: a custom prompt without its own `validation`, run with `--tests` or `profiles`, now takes the top-level `validation`, as under `--prompt`. Before, any non-empty reply passed, so a run can now exit 1 where it exited 0. For affected runs, old records give `contract_changed` and comparing with an older saved result is `incompatible`. See [output contracts](docs/guides/output-contracts.md).
- The Action's `mode: retirement-pr` could leave a pull request marked ready when GitHub refused the body edit or the head read after a passing check. It now tries to turn it back into a draft, and says in the log and job summary when it cannot. See [the retirement fix pull request](docs/guides/retirement-fix-pr.md).
- A second `attest: "true"` step in one job ran its paid smoke and then failed without writing a record. That step, like any whose record already exists or whose record directory cannot be created or written, now stops with exit 2 before any paid request. See [proof of preflight](docs/automation/github-action.md#proof-of-preflight).
- Breaking: a JSON value of the wrong shape now ends in one `error:` line and exit 2. Before, it was a traceback and exit 1. This covers a number or boolean as `discovery`, a list or object as `provider`, `timeout_seconds` or `retry.max_attempts`, and a number or boolean as a `model` ID in a dry run, `--doctor`, a live run on `openai`, or any price lookup on `foundry` without both of your own prices. A config with a number or boolean `discovery`, or a list or object as `provider`, `timeout_seconds` or `retry.max_attempts`, is now refused when it is read, also by commands that did not use the value. See [the CLI reference](docs/reference/cli.md).
- Breaking: Ctrl-C in `attest`, `verify`, `gate` or `report` now prints `Cancelled.` and exits 130. Before, it was a traceback. See [exit codes](docs/reference/cli.md#exit-codes-and-agent-decisions).
- Breaking: a JSON file nested too deeply to read now ends in one `error:` line and exit 2. Before, the benchmark command, `report`, `attest` and `pricing-refresh` could end in a traceback and exit 1. See [the CLI reference](docs/reference/cli.md).
- Breaking: `gate`, in the CLI and MCP, now exits 3 (`undecided`) for a config nested too deeply to read. Before, it was a traceback and exit 1 in the CLI, and a tool error in MCP.
- `draft-contract` and the MCP tool `draft_contract` fix several cases where a draft rejected a valid reply or missed a rule your code states. A field that a subclass declares again takes the subclass's rule; a class name follows the file's imports, so a name imported from outside the files read is listed under `not_inferred` instead of taking an unrelated class of the same name, and imports of one name that lead to different classes, or to a class and to something not read, draft neither (a call site exits 1 and asks for `--target`, a field or base class is listed under `not_inferred`; an `except ImportError` fallback import drafts the first class); Pydantic class keywords and an annotated `model_config` are read; a base class that is not in the files read, or a plain class that adds fields to a Pydantic model, is listed under `not_inferred`, and extra keys are then not rejected; negative limits are kept; a field with `= ...` is required; a dataclass field declared again without a value keeps its base's default, and one declared again with a `field()` that states no default is required; a class nested in another is not taken for a module-level class of the same name; and `models.Reply.model_validate_json()` is found as a call site. A call at module level no longer takes its reply parser from unrelated functions, a `.jsonl` response holding U+2028 is no longer split in two, and one very deeply nested Python file is skipped with a note instead of stopping the draft. A field is listed under `not_inferred` when its model config or its options cannot be read (`ConfigDict(**COMMON)`, `Config = Shared`, `Field(**OPTS)`) or it is a dataclass `field(init=False)`; so is a name the file assigns, such as a `Literal` alias, instead of taking an unrelated class of the same name. A file that declares one class many times over is read quickly, and `list[()]` no longer ends in a traceback. A contract you saved earlier is not changed: draft it again and review it. See [Draft an output contract](docs/guides/draft-contract.md).
- `retirement-pr` replaced a model ID used as a dictionary key, in a comparison or in a lookup, so a price map got two equal keys and the new model silently took the old price. Breaking: such IDs were replaced before and are now left as they are and listed under "Not changed" with reason `not_used_as_model`; check an open retirement pull request for changed keys. See [what the pull request shows](docs/guides/retirement-fix-pr.md#what-the-pull-request-shows).
- Breaking: the source scan now finds a known model ID written as the fallback beside a secret-looking name, such as `os.getenv("API_KEY") or "codestral-2405"` or `process.env.API_KEY || "codestral-2405"`, so `--audit-source --ci` can exit 1 where it exited 0. Unknown text there is still not reported or printed. See [what the scan reads](docs/guides/retirements.md#what-the-scan-reads).
- Breaking: the source scan now reads a quoted `models/gemini-...` ID anywhere, and a quoted ID with a date suffix such as `claude-3-haiku@20240307` as the ID before `@`, so `--audit-source --ci` can exit 1 (a `models/` ID) or 3 (a dated ID) where it exited 0. `retirement-pr` does not edit an ID with a date suffix. See [what the scan does not see](docs/guides/retirements.md#what-the-scan-does-not-see).
- Breaking: a selected file that cannot be read now makes `--audit-source` `inconclusive` unless a retired model makes it `fail`. Before, the files that were read decided, so `--audit-source --ci` could exit 0; now it exits 3. See [subcommands](docs/reference/cli.md#subcommands).
- Breaking: a folder that `--audit-source` cannot list is now counted in `files_unreadable` and makes the audit `inconclusive` unless a retired model makes it `fail`. Before, it was passed over, and `--audit-source --ci` could exit 0; now it exits 3. See [subcommands](docs/reference/cli.md#subcommands).
- The source scan and the change plan count lines as Python does, so a form feed or a Unicode line separator no longer shifts line numbers.
- Breaking: `draft-contract` on a folder that holds a file without read permission now lists that file under its skipped files and exits 0 or 1; before, it exited 2. A `PATH` that is itself such a file still exits 2. A symlink loop in the folder is now listed there too. See [subcommands](docs/reference/cli.md#subcommands).
- `--change-plan` lists a removed submodule as unreadable instead of stopping with a Git error. See [subcommands](docs/reference/cli.md#subcommands).
- Breaking: a models data file whose `forced_by` does not name an `argument_values` rule is now refused when it is read, with exit 2. Before, it was accepted, and the call check could stop with a traceback. See [call rules](docs/reference/configuration-schema.md#call-rules-and-behaviours).
- Breaking: the maximum cost shown before a run could be too low. It now counts one input token for every UTF-8 byte of prompt and system text and of the sent `provider_options`, such as tool definitions and output schemas, plus a fixed number a request for what the provider adds (32 to 2000, the most for xAI models, also through OpenRouter), instead of one for every four characters, so it is higher and a run can now exceed `max_estimated_cost_usd`; for long prompts the input part is about four times higher in English, about eight times in Cyrillic and about twelve times in scripts such as Hindi or Thai. The estimated cost is unchanged. Record approval receipts again, and raise a cost limit the new maximum passes. See [the maximum cost](docs/guides/pricing-and-safety.md).
- Breaking: the cost is now unknown, and a run with a cost limit is refused, when the output limit is zero or less (zero was priced as 256 tokens; `request.max_output_tokens` set to `null` or text is refused when the config loads), or when `provider_options` sets `cachedContent`, `previous_response_id` or `conversation`, which add input the estimate cannot count, or asks for hosted search or other tools the provider runs. The refusal names the setting, except for hosted tools and search keys on a native text route (`moonshot`, `minimax`, `mistral`, `meta`, `cohere`, `foundry` or `bedrock`), which says only that it does not execute tools or hosted retrieval.
- On Gemini 4, an output limit that is not a positive whole number now fails with a message that names `request.max_output_tokens`, not a `TypeError`.
- The `gemini-4-carbon.json`, `approved-smoke.json` and `current-model-comparison.json` examples have cost limits that their own plans pass, also after the price changes announced for January 2027.
- The MCP `validate_config` output schema now allows only a string or `null` as `name`. See [the MCP server](docs/automation/mcp.md).
- Action, `retirement-pr` mode: an open pull request from a fork with the branch name `llm-preflight/retirement-fix` is no longer taken for the Action's own. Before, the Action rewrote its title and body, set it to draft and opened none. See [the Action](docs/automation/github-action.md#retirement-fix-pull-request).
- Action, `retirement-pr` mode: an approved check that does not pass now turns a pull request that an earlier approval marked ready back into a draft, also when the check breaks or the body cannot be updated. A check that breaks after its requests no longer reports that no paid request was made.
- Action: a run cancelled or timed out during a paid smoke or paid check now says in the job summary that provider requests may already have been billed.
- Action: with `attest`, a further job's record in the same workflow run no longer fails on the taken artifact name; it uploads as `llm-preflight-record-<job>-<index>-<attempt>-<digest>`. The first upload keeps `llm-preflight-record`. To gate on every record, and after a re-run of a record job, update the download step of your [gate workflow](docs/automation/ci.md#proof-of-preflight-gate).
- The plugin's skill now names `run_preflight`, `diff_baseline`, `migrate_plan` and `draft_contract`. Update the plugin to get this.
- A finished run is no longer lost when the config has `"validation": null`, a config or model `name` that is `null`, or a very long config `name`. A `name` that is not text or `null` is refused when the config loads. A null `validation` or `name` now counts as not set, as does a null `prompt` beside `prompts`; a model without a name is shown by its model ID, and the result file name is shortened.
- Breaking: a `prompt` that is a list or an object, or a `null` with nothing else to send, was accepted and the run failed after its requests with nothing saved. The run now exits 2 before any request, and `--dry-run` also refuses a list or an object.
- Breaking: a config with `prompts` but no `prompt` was planned as if the prompt were empty, so `--dry-run` and the MCP `dry_run_plan` tool showed too low a cost. With no prompt selected they now refuse it, as a run does: `--dry-run` exits 2 where it could exit 0. Select with `--prompt NAME` or `--tests NAME,...`, or set `profiles`. See [the CLI reference](docs/reference/cli.md).
- Breaking: `--quick` ignored a config given with it, spend limits included. Its `max_requests`, `max_estimated_cost_usd` and `require_current_pricing` now apply, so a quick run over a limit exits 2, as does a config file that does not load.
- Breaking: a misspelt `stop_on`, such as `any_fail`, was accepted and never stopped the run. It is now refused with exit 2; `gate` reports `config_error` and exits 3. See [the configuration schema](docs/reference/configuration-schema.md).
- Breaking: `--diff --ci` exited 0 when the current result failed without a regression, such as an added model that failed every request. It now exits 1 when the current result's own decision is `fail`, and `ok` is `false` in `--diff` output and from the MCP `diff_baseline` tool. See [baseline comparison JSON](docs/reference/results.md#baseline-comparison-json).
- Breaking: `report` refuses an `--output` that names the result or record file it reads, so it can no longer replace that file with the report. Before, it overwrote the file and exited 0; now it exits 2 and writes nothing. See [subcommands](docs/reference/cli.md#subcommands).
- Breaking: `attest --config` now refuses, with exit 2, a config that the result did not run: its contract, prompts or routes differ. It exited 0 and wrote a record naming that file. A run of only some of the config's models is refused too, as is a result too old to record the request options of its prompts, or one with too many names that read as keys to tell which ran. A result made by an earlier version can be refused for an unchanged config that the two versions send or judge differently; the error says so: run the check again. The Action attests with the config its result records, without `--config`. See [proof of preflight](docs/guides/proof-of-preflight.md).
- Breaking: a record whose decision state or origin is a list or an object, or whose subject role is not text, is now reported as invalid. `verify` and `gate` exited 2 on it; `verify` now exits 1, and `gate` treats it like any other invalid record instead of stopping. The same holds for `blocking_warnings` that is not a list: `gate` exited 2 on a number, and `verify` could exit 0 on a record that did not pass.
- `retirement-pr` accepts an approver login with an underscore, as GitHub Enterprise Managed Users have. Before, it refused their approval with exit 2.
- Breaking: in the Action's retirement fix mode, an approval now needs write access to the repository. A member or collaborator with less could approve the paid check; the step now skips it. When its head moves while the check runs, the pull request is left as a draft, also one that an earlier check had marked ready, and the job exits 1. See [retirement fix pull request](docs/guides/retirement-fix-pr.md).
- Breaking: the block that `init --agent-instructions` writes now asks agents to report `models_data` and any `bundled_status`, and to check a model swap with `--audit-source . --to MODEL` (the MCP safe-workflow guide says the same, with the `audit_source` argument `to`), so `init --agent-instructions PATH --check` exits 1 for a block saved by an earlier version. To refresh it, run `llm-preflight init --agent-instructions PATH --refresh`, which is new: it writes only that block, and creates, reads and changes no config file. See [coding agents](docs/automation/coding-agents.md#optional-repository-instruction-block).
- `init` now warns when an old models data file row replaces a bundled model that is retiring, not only one that is retired, and says which.
- Breaking: cache writes reported as `prompt_tokens_details.cache_creation_input_tokens` (Alibaba's field) are now read on every OpenAI-compatible chat route, including `openai_compatible` entries, not only native `qwen`. Before, they were priced as ordinary input. Now, where the model has no cache-write rate, a run that reports them has an unknown cost, ends `inconclusive` and exits 3 where it could exit 0. To price them, set `cache_write_input_cost_per_million` together with `input_cost_per_million` and `output_cost_per_million` from a reviewed owner price. See [native providers](docs/guides/native-providers.md).
- The Claude Code plugin's Stop hook now reports again when one unknown model ID replaces another on the same line. Update the plugin to get this. See [repeated results](docs/automation/claude-code-plugin.md#repeated-results).
- Call-site check: a module constant that another scanned file changes (`app.MODEL = ...`, `setattr(app, "MODEL", ...)`) is no longer read, so its call is `needs_review`. Breaking: with `--ci --fail-on-call-sites`, such a call exited 1 on 2.34.1, a false failure that was new in that version, and now exits 0. The same applies to a `{...}` or list constant that another file copies, returns or passes on, such as `{**app.KW}`, also when its call does break. An import that can mean more than one scanned file, such as `import app` with `a/app.py` and `b/app.py`, drops the constant in each, also where the call does break. See [calls that still break after a swap](docs/guides/retirements.md#calls-that-still-break-after-a-swap).
- Breaking: call-site check: on Claude Haiku 4.5, Opus 4.6 and Sonnet 4.6, a `budget_tokens` under 1024 with `thinking` `enabled` is now `still_breaks`, and so is a prefill sent with `output_config.format` on Claude Haiku 4.5. On Claude Opus 4.6 a `budget_tokens` written not below `max_tokens` is `still_breaks` too. All of these were `ok`; with `--ci --fail-on-call-sites` they now exit 1. A `budget_tokens` not below `max_tokens` on Claude Haiku 4.5 and Sonnet 4.6, and a prefill with `output_format`, are `needs_review`. So is a Claude Haiku 4.5 call with `output_config.format` or `output_format` whose last message cannot be read, such as `messages=msgs`; it was `ok`. A models data file says that such a cap has no exception with `below_certain` in `limits`. See [calls that still break after a swap](docs/guides/retirements.md#calls-that-still-break-after-a-swap).
- Call-site check: a model's behaviour row reviewed more than 30 days ago no longer reports a call as `ok` or `swap_only`; the call is `needs_review` and the report gives the review date. What breaks is still reported, and no exit code changes.
- Call-site check: a `messages.create(**params)` call whose params cannot be read is now counted, as `needs_review`, in a file that does not import `anthropic`, when a scanned file imports it or names a Claude model. It was not listed before.
- Breaking: call-site check: a call with an `extra_body` that cannot be read is no longer `still_breaks` on a setting written beside it, which `extra_body` may replace; it is `needs_review`. With `--ci --fail-on-call-sites`, such a call exited 1 and now exits 0.
- Call-site check: a model string with unknown text before a known model name, such as `text/claude-sonnet-4-5`, is no longer printed, and control characters in a model name are escaped in text output.
- A models data file takes `limits` on an `argument_values` entry, `refused_with` on a `last_message_role` entry and `turned_on` on a `reads_first_block` rule. All three need llm-preflight 3.0.0 or later; 2.34.1 and older refuse a file that uses them. A file that redefines `first_block_read` without `turned_on` gets no `max_tokens` warning. See [call rules and behaviours](docs/reference/configuration-schema.md#call-rules-and-behaviours).
- On an `argument_values` entry, the `refused_with` field of a models data file needs llm-preflight 2.34.1 or later; 2.34.0 refuses the file.
- Breaking: the source scan now finds a retired model ID in layouts it missed: an unquoted value inside a YAML `{...}` or `[...]` over several lines, a value on the line after its YAML, JavaScript or TypeScript key, and JavaScript or TypeScript with comments inside a list or object, before a value, or at the start of a line. Before, `--audit-source --ci` could exit 0 on such a file; now it exits 1. See [what the scan reads](docs/guides/retirements.md#what-the-scan-reads).
- Breaking: a `gemini/` ID, such as `gemini/gemini-2.5-flash` (the LiteLLM route), now gets the Gemini verdict, and `retirement-pr` swaps it and keeps the prefix. Before, it was `unknown` or not found, so `--audit-source --ci` could exit 0; now a retired one exits 1.
- The source scan now counts as `skipped`, without its name, an unknown model under a key that marks a secret and ends in a model word, such as `first_pass_model`, or under such a key in a mapping below a model key. Before, it was neither reported nor counted.
- A malformed env file line no longer puts its text in the error. The error from the command line, `--doctor` and the MCP server now names only the file and line number, so a mistyped line cannot print an API key.
- Ctrl-C no longer lets the queued requests of a run or `migrate` go on being sent.
- A run whose config `name` or prompt holds a lone surrogate character is no longer lost after its requests were paid for.
- A run that ends in an error after sending requests now names the partial file that keeps them.
- `attest` now lists the tests a stopped run never sent as `warnedTests`, not `failedTests`.
- A run, also the MCP tool `run_preflight`, now reads its `discovery` sources once, so the request and cost limits are checked against the models that are run.
- Breaking: `--audit-source` now reports a Vertex AI dated ID of a retired or retiring model, such as `claude-3-haiku@20240307`, as `alias_unmapped` and `inconclusive` (`--ci` exits 3), with no replacement or retirement date, because Vertex AI sets its own dates. Before, an unquoted YAML `model:` or `model_id:` value took the model's own verdict, so a retired one exited 1 and a retiring one 3; the same ID quoted, or in JSON, TOML or code, exited 0. `retirement-pr` lists such an ID under "Not changed" with reason `alias_unmapped`. See [what the scan does not see](docs/guides/retirements.md#what-the-scan-does-not-see).
- Breaking: when two providers have a row for one model ID, `--audit-source` now takes the stricter verdict. Before, it could report no verdict for a retired model, so `--ci` can now exit 1 or 3 where it exited 0. See [what the scan reads](docs/guides/retirements.md#what-the-scan-reads).
- Breaking: a value of several words inside a `model` mapping or table, such as `name: My Great Model`, is a label and is no longer counted as `skipped`, in any format. A template such as `{{ .Values.model }}` is still counted. The `skipped` coverage count can drop, and a changed file whose only signal was such a value now gives `requires_preflight_review: false` in `--change-plan`, so a CI step or the Claude Code plugin hook that acted on it no longer does. No verdict changes. See [what the scan reads](docs/guides/retirements.md#what-the-scan-reads).
- Breaking: a JSON or TOML file that does not parse is read differently after an unclosed quote: the quote now runs to the end of its line, or of the file for a TOML multi-line string. So `--audit-source` can miss a model reference it reported before, when a model key after the quote names it (a quoted ID of a known family is still reported), and `retirement-pr` can offer a swap it did not offer before. A JSON file that parses is read as before.
- Breaking: TOML multi-line strings with quotes beside their closing quotes are now read to their real end. A model on the same line after a `'''` string that ends in `'` is now found, so `--ci` can exit 1 where it exited 0, and after a string that holds `\"""` a key is no longer taken for a model that `retirement-pr` may swap.
- Breaking: the source scan now reads a JavaScript or TypeScript list past an item that is not a plain string, such as a call, an object, a nested list or a string with `as const`, with brackets followed four deep, and past a `#` comment in a list in a Python file that does not parse. Before, a model ID after one could be missed and `--audit-source --ci` could exit 0; now a retired one exits 1. In a Python file that does not parse, a model named only in a comment at the end of a line, such as `x = 1  # model: "..."`, is no longer read by its key (a quoted ID of a known family is still reported). See [what the scan reads](docs/guides/retirements.md#what-the-scan-reads).
- Breaking: `retirement-pr` no longer swaps a JavaScript or TypeScript ID in parentheses that is compared with `==`, `!=`, `case` or `in`, such as `m === ("gpt-4")`, or in a list used with `.includes` or `.indexOf`, such as `[("gpt-4"), "b"].includes(m)`, also when the list is in several pairs of parentheses, such as `((["gpt-4"])).includes(m)`, or one in parentheses that is used as a key or lookup, such as `PRICES[("gpt-4")]`, `PRICES.get(("gpt-4"))` or `{[("gpt-4")]: 1}`, or a key after a `//` comment in a file whose lines end with CR only. The same now holds for an ID in parentheses that is compared inside `${{ }}` in JSON, YAML or TOML, such as `${{ ('gpt-4') == inputs.model }}`. It also holds for an ID compared there, with or without parentheses, in a single-quoted YAML value, such as `'${{ ''gpt-4'' == inputs.model }}'`. Before, these were edited. A value after such a comment is now also found. See [what it changes](docs/guides/retirement-fix-pr.md).
- Scanning a second copy of a large JavaScript or TypeScript file, or the same file again in one process such as the MCP server, no longer takes many times longer than the first scan.
- `--audit-source` needs much less memory on a large JSON or TOML file, and a JSON or TOML line with many escaped quotes no longer takes seconds to scan.
- `draft-contract` and the MCP tool `draft_contract` no longer take the last declaration of a class for a base or a field type when files import each other and an import between two declarations of that name can run the file that uses it. Except in cases that are not followed, the name is now listed under `not_inferred`, so a class with no other fields exits 1. This covers `from module import Base`, `import *`, `module.Base`, a name passed on by other files, imports inside a top-level block and the `__init__.py` files an import runs. Known cases that are not followed: an `except ImportError` fallback that runs because the files import each other, imports inside a function or a class body, a class found from the call that parses a reply, a class declared in a top-level block that stands in for an import, such as a fallback under `except ImportError:`, a class declared inside a function that uses a name the file imports and also declares below that function, a nested class such as `Outer.Inner` that `Outer` takes from an imported base, and a name that is imported or declared and then set by assignment. See [the draft contract guide](docs/guides/draft-contract.md).
- Breaking: `draft-contract` and the MCP tool `draft_contract` now follow an import that stands below a class of the same name in one file. A base class, a field type or a call site below that import takes the imported class. Before, the draft took the declared one, and a call site below the import exited 0, also where the import was in a `try` block. Where the import may not run, such as in a `try` block, or its file imports this one back, or an `import *` may not hand the name on, the name is listed under `not_inferred`, so a class with no other fields exits 1, and a call site exits 1 and asks for `--target`. A field below an `import *` that has the name no longer takes a class declared further down the file. A saved contract is not changed: draft it again. See [the draft contract guide](docs/guides/draft-contract.md#which-model-it-drafts).
- Breaking: a changed string under a credential-like name now changes the fingerprints when it sits below `enum`, `const`, `default`, `example`, `examples` or `expected`, as in `"enum": [{"token_type": "bearer"}]`. Before, it was masked before hashing, so `gate` could answer `pass` for a changed contract. Credential strings elsewhere stay out of the hashes, and printed and saved output is redacted as before. This change alone changes a hash only for a config with a string or `null` under such a name below one of these keys. Under `validation`, `tools` or a prompt's `validation`, `gate` now answers `blocked` / `contract_changed` for an earlier pass and `compare` reports older results as `incompatible`. `compare` also reports a `--replay` of such a result as `incompatible` with it, even when both runs are new, because the saved config holds `[REDACTED]` in place of that string. Under `request`, including `provider_options`, `gate` answers `blocked` / `prompt_changed`, an approval receipt verifies as `mismatch` (`--dry-run --verify-approval-receipt` exits 1 and `migrate --run` refuses) and a pending `retirement-pr` approval comment no longer matches. Run the check and `attest` it again, record the receipt again with `--dry-run --approval-receipt --replace-approval-receipt`, and use the new `plan=<8 hex>` from the next `retirement-pr` run. `attest --config` refuses such a result from an earlier version with exit 2, saying the result did not run that config, also when the file is unchanged: run the check again. See [proof of preflight](docs/guides/proof-of-preflight.md).
- For a models data file row older than 30 days with an announced retirement, `--audit-source`, `--dry-run` and `init` text now names the file and says the row is old. Before, audit and dry-run text called it a `snapshot row`, and the `init` warning did not say it was old. The `init` warning now says so for an old bundled row too. Verdicts, exit codes and JSON output do not change. See [your own model rows](docs/reference/configuration.md#your-own-model-rows).
- `--doctor`, `--audit-source`, `--pricing-check` and the text output of `migrate` no longer show a credential-shaped part of a `--models-data` path. A usage error, such as `init` given `--models-data`, now masks credential-shaped text in the arguments it repeats.
- `--dry-run --json`, also with an approval receipt, and the MCP tool `dry_run_plan` no longer print the bytes of `input_images` given as `data_url`; the MIME type, dimensions and content hash stay, and this change alone leaves existing approval receipts valid (also in 2.34.1). See [input images](docs/reference/configuration-schema.md).
- When several models in a config share a provider and model, the report now checks each one's replies against its own price when it explains why the total cost is unavailable, so it gives the missing cache-write rate only where that is the cause.
- `draft-contract` and the MCP tool `draft_contract` no longer end in a `RecursionError` traceback when a name is passed on by name through hundreds of files. See [read limits](docs/guides/draft-contract.md#read-limits).

### Internal

- `--version`, `--help` and `--audit-source` start faster: the code of a run or an audit now loads only when it is used, and `--version` and `--audit-source` load no network code.
- A data-only release that holds a pin change is still recognised when the Action's `PINNED_SHA256` value moves with `PINNED_VERSION`.
- The data-only release check no longer accepts lines joined by U+2028 or another non-line-feed separator as a version-only change.

### Known issues

- Call-site check: reads only Anthropic Messages calls in Python; no batches, raw-response calls or methods passed by reference (since 2.34.0).
- Call-site check: with thinking on, a refused `temperature`, `top_p` or `top_k` is at most `may_break` (since 2.34.0).
- Call-site check: effort is read only with `disabled` or `between_tools` thinking; elsewhere it is not checked (since 2.34.0).
- In a request option, a string under a credential-like key is masked even if it is no credential, so changing it keeps the same fingerprint.
- The source scan gives no verdict behind `azure/`, `openrouter/` etc. and misses YAML list IDs that are dated or follow some quoted, paired or deep items, so `--ci` can exit 0 (since 2.32.5).
- A broken or hostile file can make the source scan take many seconds (since 2.32.6).
- The source scan reads some templated YAML layouts, such as a placeholder inside a list (`k: [{{ x }}]`), slower than 2.34.1.
- 14 retired-model rows go stale on 2027-01-15 and 2027-01-16; `migrate` and `retirement-pr` then skip them (since 2.32.6).
- A models data row for an alias the bundle does not map replaces its result with no `Overlay:` line (since 2.33.0).
- The Action's `preflight` mode with a models data file is not verified on a real runner.
- `draft-contract` drafts a class the file declares itself when a function imports another of that name and parses with it.
- A prompt's own `max_tokens` loses to a run-level `max_output_tokens`, and in `--tests` or `profiles` runs with no `request` or `presets` to the default 256.
- `retirement-pr` stops at a read-only file with exit 2, after changing earlier files and writing no body.
- Call-site check: `thinking` with `budget_tokens` and no `type` is taken to need no change, so `--fail-on-call-sites` passes.
- `draft-contract` silently drops annotated Enum members and TypedDict keys like `_id`, and requires `Annotated[NotRequired[...]]` keys.
- `temperature: NaN` is sent, and an image set only in an environment is refused for lack of a config file.
- The Markdown report prints `n/as` for a missing p95 latency.
- `pricing-refresh --write` overwrites your own OpenRouter price when it has no `pricing_metadata`.
- Listed web search and reasoning prices of an OpenRouter model are not read, so its catalog price can be too low (also in 2.34.1).
- On `qwen`, `enable_code_interpreter` leaves the maximum cost known, although a provider-run tool can add to it (also in 2.34.1).
- `draft-contract` can fail a valid reply: `maxItems` on a set, only the values of an Enum with `_missing_`, only the alias under `allow_population_by_field_name` (also in 2.34.1).
- A key written twice in a config is not refused, and the last value wins. An environment that is not selected is only partly checked (also in 2.34.1).
- `gate --json` does not mask a key-like config path or prompt name (also in 2.34.1).
- `attest` does not suggest `--config` when the config path in the result is masked (also in 2.34.1).
- When code joins a retired ID to more text, as in `"<id>" + suffix`, `retirement-pr` replaces the ID, although its guide says joined strings are not edited (also in 2.34.1).
- `init --agent-instructions` writes a file with CRLF line endings back with LF (also in 2.34.1).

## 2.34.1 - 2026-12-24

### Fixed

- Call-site check: calls that break and were reported as needing review, or not at all, are now `still_breaks`: a setting read from a module-level constant such as `MODEL = "..."` or `TEMP = 0`, forced `tool_choice` with thinking `enabled`, and effort `xhigh` or `max` with `disabled` thinking (Claude Haiku 5.5, Opus 5) or `between_tools` (Claude Sonnet 5.5). Breaking: with `--ci --fail-on-call-sites`, such calls passed and now exit 1. Without that flag no exit code changes. See [calls that still break after a swap](docs/guides/retirements.md#calls-that-still-break-after-a-swap).
- Call-site check: a call whose model cannot be read is judged against the models the scan finds elsewhere for that provider, or by what every listed model shares, so a literal `temperature=0` is no longer passed over. It is also counted in a file that does not import `anthropic`, when it passes `max_tokens`.
- Call-site check: a last assistant turn whose content is a value made at run time, such as a variable, is now `may_break`.
- Call-site check: `--audit-source` text lists calls with a finding, at most ten, not only those that break (`--all` lists every call), and states what each was judged against apart from what was not checked.
- A models data behaviour entry takes the optional [`refused_with`](docs/reference/configuration-schema.md#call-rules-and-behaviours) field (2.34.1 or later; 2.34.0 refuses the file).

### Known issues

- The call-site check reads Python only, one file at a time, and only Anthropic Messages calls. It reads effort only next to `disabled` or `between_tools` thinking on the models that refuse `xhigh` or `max` there, does not check the limits that apply only with thinking on, and does not find Message batches, raw-response calls or a method passed by reference. A report with no breaking call is not proof that nothing has to change. See [calls that still break after a swap](docs/guides/retirements.md#calls-that-still-break-after-a-swap).
- Also in 2.34.0: on Claude Haiku 4.5, two requests the API rejects are reported `ok`: `thinking` `enabled` with `budget_tokens` not below `max_tokens`, and a prefill sent with `output_config.format`.
- Also in 2.34.0: in a file that does not import `anthropic`, a call such as `client.messages.create(**params)`, where `params` cannot be read, is not counted, so it cannot fail `--ci --fail-on-call-sites`.
- New in 2.34.1: the call-site check does not see a module constant changed from another file (`app.MODEL = ...`), so a call that works can be `still_breaks` and fail `--fail-on-call-sites`.
- Also in 2.34.0: the call-site check does not expire a model's behaviour data. A call can be reported as `swap_only` or `ok` from data reviewed long ago, and the report shows the review date only on a finding.
- Also in 2.33.0 and 2.34.0: `retirement-pr` does not escape a backtick or a pipe in a file path, so such a path breaks the swap table in the pull request body.
- A string directly under a credential-like key is still masked even when it is not a credential, so changing `"enum": [{"token_type": "bearer"}]` to `"mac"` does not change a fingerprint.
- Also in 2.32.0 to 2.34.0: an `openai_compatible` entry whose `base_url` is OpenRouter still sends `provider_options` `models` and `preset`, so the model that answers can differ from the planned one.
- Also in 2.32.0 to 2.34.0: on some OpenAI-compatible, OpenRouter, xAI and non-strict Anthropic and Responses routes, `stream` and `stream_options` in `provider_options` are still sent, and can fail a sample after the request is sent or leave it without token counts.
- Also in 2.32.0 to 2.34.0: `provider_options` can add input that the cost estimate does not count: tool definitions in `provider_options.tools`, OpenRouter `plugins`, Gemini `cachedContent` (except on Gemini 4) and, with `adapter: openai_responses` on a provider other than `openai`, `previous_response_id` and `conversation`.
- Also in 2.32.0 to 2.34.0: an unknown top-level config key is ignored without a warning, so a misspelled `validation` falls back to the non-empty check.
- The source scan misses a retired ID in two layouts (also in 2.32.5 to 2.34.0), so `--audit-source --ci` can exit 0: an unquoted value inside a YAML `{...}` that spans several lines (counted as `skipped`), and a JavaScript or TypeScript list with a comment line in front of the ID (not counted).
- Also in 2.32.6 to 2.34.0: a broken or hostile file can make the source scan take many seconds, for example one 40 KB line of escaped quotes.
- On the native `qwen` route cache writes are read only from `prompt_tokens_details.cache_write_tokens`, not from Alibaba's `prompt_tokens_details.cache_creation_input_tokens` (also in 2.32.5 to 2.34.0). Writes reported there are priced as ordinary input, and the run can `pass`.
- Also in 2.32.6 to 2.34.0: 14 rows of the retirement snapshot for retired models go stale soon: two Meta rows on 2027-01-15 and twelve OpenAI `gpt-5` and `o3` rows on 2027-01-16. From then `migrate` reports `snapshot_stale` for these models and writes no candidate row, `migrate --run` runs no smoke for them and exits 1, and `retirement-pr` skips their references. `--audit-source`, `--doctor` and `--dry-run` still report them as retired. See [retirements](docs/guides/retirements.md).
- Also in 2.33.0 and 2.34.0: for an old models data file row with an announced retirement, `--audit-source` and `--dry-run` text says `snapshot row` and does not name the file, and the `init` warning does not say that the row is old.
- Also in 2.33.0 and 2.34.0: a models data file row for an alias that the bundle does not map (such as `gpt-4o-search-preview`) replaces that result with no `Overlay:` line, also when the bundled dated rows it could stand for are retired. Under `--ci` a fresh `active` row passes and a stale one only warns; without the file that alias exits 3.
- Also in 2.33.0 and 2.34.0: the `Next:` command of a retirement verdict does not carry `--models-data`, so with a file other than the default it plans without your rows. Add the flag yourself.
- Also in 2.33.0 and 2.34.0: the block that `init --agent-instructions` writes does not ask for `models_data` or `bundled_status`, so an agent that follows it and reads `--json` output can miss that a models data file replaced a bundled retirement. Text output prints an `Overlay:` line where the row turns a bundled retirement into a pass, except for an alias the bundle does not map, as the known issue on such an alias says. See [agent validation](docs/automation/agent-validation.md) for what to report.
- Also in 2.33.0 and 2.34.0: an attestation record does not say which price source costed a route, so a price from your models data file looks like a bundled one. See [proof of preflight](docs/guides/proof-of-preflight.md).
- The GitHub Action's `preflight` mode with a models data file is not verified on a real runner.

## 2.34.0 - 2026-12-24

### Added

- Call-site check: `--audit-source` now reads Anthropic Messages calls in Python and says which still break after the swap, which need review and which need only the new model ID. `--fail-on-call-sites` (with `--ci`) makes a call that breaks exit 1; without it exit codes do not change. JSON and the MCP `audit_source` tool gain `call_sites` and `call_summary`. See [calls that still break after a swap](docs/guides/retirements.md#calls-that-still-break-after-a-swap). Thanks to [@thejaredchapman](https://github.com/thejaredchapman), whose [pull request #278](https://github.com/feronovak/llm-preflight/pull/278) this builds on.
- The models data file takes `call_rules` and `behaviours`, so a new model is one data row, in the bundle or your overlay.
- The MCP server's guidance tells an agent to report the calls that still break or need review, also when the retirement decision is `pass`.
- `migrate` (with `--source PATH`, or for the current directory in a Git work tree) and the MCP `migrate_plan` tool list the Anthropic Messages calls in Python to change along with a replaced model ID, and count the other places that name it as not checked. A `retirement-pr` body names the calls that still break after its swaps. Neither changes a decision, verdict or exit code. See [retired models](docs/guides/retirements.md#calls-that-still-break-after-a-swap).

### Known issues

- The call-site check reads Python only, one file at a time, and only Anthropic Messages calls. It does not check effort or the limits that apply only with thinking on, and it does not find Message batches, raw-response calls or a method passed by reference. A report with no breaking call is not proof that nothing has to change. See [calls that still break after a swap](docs/guides/retirements.md#calls-that-still-break-after-a-swap).
- The call-site check does not expire a model's behaviour data. A call can be reported as `swap_only` or `ok` from data reviewed long ago, and the report shows the review date only on a finding.
- Also in 2.33.0: `retirement-pr` does not escape a backtick or a pipe in a file path, so such a path breaks the swap table in the pull request body.
- A string directly under a credential-like key is still masked even when it is not a credential, so changing `"enum": [{"token_type": "bearer"}]` to `"mac"` does not change a fingerprint.
- Also in 2.32.0 to 2.33.0: an `openai_compatible` entry whose `base_url` is OpenRouter still sends `provider_options` `models` and `preset`, so the model that answers can differ from the planned one.
- Also in 2.32.0 to 2.33.0: on some OpenAI-compatible, OpenRouter, xAI and non-strict Anthropic and Responses routes, `stream` and `stream_options` in `provider_options` are still sent, and can fail a sample after the request is sent or leave it without token counts.
- Also in 2.32.0 to 2.33.0: `provider_options` can add input that the cost estimate does not count: tool definitions in `provider_options.tools`, OpenRouter `plugins`, Gemini `cachedContent` (except on Gemini 4) and, with `adapter: openai_responses` on a provider other than `openai`, `previous_response_id` and `conversation`.
- Also in 2.32.0 to 2.33.0: an unknown top-level config key is ignored without a warning, so a misspelled `validation` falls back to the non-empty check.
- The source scan misses a retired ID in two layouts (also in 2.32.5 to 2.33.0), so `--audit-source --ci` can exit 0: an unquoted value inside a YAML `{...}` that spans several lines (counted as `skipped`), and a JavaScript or TypeScript list with a comment line in front of the ID (not counted).
- Also in 2.32.6 and 2.33.0: a broken or hostile file can make the source scan take many seconds, for example one 40 KB line of escaped quotes.
- On the native `qwen` route cache writes are read only from `prompt_tokens_details.cache_write_tokens`, not from Alibaba's `prompt_tokens_details.cache_creation_input_tokens` (also in 2.32.5 to 2.33.0). Writes reported there are priced as ordinary input, and the run can `pass`.
- Also in 2.32.6 and 2.33.0: 14 rows of the retirement snapshot for retired models go stale soon: two Meta rows on 2027-01-15 and twelve OpenAI `gpt-5` and `o3` rows on 2027-01-16. From then `migrate` reports `snapshot_stale` for these models and writes no candidate row, `migrate --run` runs no smoke for them and exits 1, and `retirement-pr` skips their references. `--audit-source`, `--doctor` and `--dry-run` still report them as retired. See [retirements](docs/guides/retirements.md).
- Also in 2.33.0: for an old models data file row with an announced retirement, `--audit-source` and `--dry-run` text says `snapshot row` and does not name the file, and the `init` warning does not say that the row is old.
- Also in 2.33.0: a models data file row for an alias that the bundle does not map (such as `gpt-4o-search-preview`) replaces that result with no `Overlay:` line, also when the bundled dated rows it could stand for are retired. Under `--ci` a fresh `active` row passes and a stale one only warns; without the file that alias exits 3.
- Also in 2.33.0: the `Next:` command of a retirement verdict does not carry `--models-data`, so with a file other than the default it plans without your rows. Add the flag yourself.
- Also in 2.33.0: the block that `init --agent-instructions` writes does not ask for `models_data` or `bundled_status`, so an agent that follows it and reads `--json` output can miss that a models data file replaced a bundled retirement. Text output prints an `Overlay:` line where the row turns a bundled retirement into a pass, except for an alias the bundle does not map, as the known issue on such an alias says. See [agent validation](docs/automation/agent-validation.md) for what to report.
- Also in 2.33.0: an attestation record does not say which price source costed a route, so a price from your models data file looks like a bundled one. See [proof of preflight](docs/guides/proof-of-preflight.md).
- The GitHub Action's `preflight` mode with a models data file is not verified on a real runner.

## 2.33.0 - 2026-12-24

### Changed

- Breaking: stale data on an active model is a warning. `--ci` (`--audit-source`, `--doctor`, `--dry-run`, `migrate`) exited 3 for a `stale` row and now exits 0; `--pricing-check` exited 1 for a stale bundled price and now exits 0; a stale price from a models data file is also a warning. Add the new `--require-fresh-data` to keep the old exit codes; where it could have no effect (a live run, `--diff`, `migrate --run`) it is refused with exit 2. A `stale` row's verdict is still `inconclusive`, and `require_current_pricing` and paid-run results behave as before. See the [CLI reference](docs/reference/cli.md).
- Breaking: a row with an announced retirement that is older than 30 days reported `status: stale` and now reports `retiring`, in text, JSON and MCP results, with a note that the row is old. It is counted in `retirements.summary.retiring`, not `summary.stale`, so a job that reads `stale` to know when to upgrade must read the note in `reason` or `data_age_days` too. It still exits 3.
- An Anthropic alias that stands for several dated rows now reports the newest of them as `matched_id`: `claude-3-5-sonnet`, `claude-3-5-sonnet-latest` and `claude-3-5-sonnet-0` report `claude-3-5-sonnet-20241022` (was `claude-3-5-sonnet-20240620`). The verdict is still as old as the oldest of those rows. See [retirements](docs/guides/retirements.md).
- The retirement verdict of a redirected model carries `routes_to`, so a changed redirect target still voids an approval.
- Breaking: review dates left the [plan hash](docs/automation/change-plans.md#what-the-plan-hash-covers), so a data-only release no longer voids approvals. Every plan hash changes once: record every approval receipt and standing approval again, and add a new approval line to an open retirement fix pull request. A canary ledger belongs to its approval and the old one is refused, so move it away and start a new one: see [record a new approval](https://github.com/feronovak/llm-preflight/blob/v2.34.1/docs/guides/canary.md#record-a-new-approval).

### Added

- Your own model rows: `.llm-preflight/models.json` in the project, or `--models-data FILE`, replaces bundled price and retirement rows and adds models they do not list, so a correction no longer waits for a release. Where a row turns a bundled `retired` or `retiring` model into a pass, text output says so and `--doctor` warns. The main command, `migrate`, the retired-model warning of `init` (default file only), the workspace's MCP planning and run tools and the Action's `preflight` mode read it; `attest`, `verify`, `gate`, `retirement-pr` and `canary` do not. See [your own model rows](docs/reference/configuration.md#your-own-model-rows).
- The MCP server's guidance, the plugin skill and the agent guides tell an agent to report the models data file and every bundled retirement it replaces. See [MCP](docs/automation/mcp.md).
- Output says where a model fact came from and how old it is: `data_source`, `data_age_days`, `bundled_status`, `replacement_chain` and `models_data` in JSON and MCP results. See [results](docs/reference/results.md#where-a-model-fact-came-from).
- When a named replacement is itself retired, or has no retirement row, text output says so (`no retirement row, not verified`) instead of `unknown`.

### Internal

- The bundled price and retirement rows moved to `llm_preflight/data/models.json` with unchanged values. A data-only release is now recognised from that file.

### Known issues

- A string directly under a credential-like key is still masked even when it is not a credential, so changing `"enum": [{"token_type": "bearer"}]` to `"mac"` does not change a fingerprint.
- Also in 2.32.0 to 2.32.6: an `openai_compatible` entry whose `base_url` is OpenRouter still sends `provider_options` `models` and `preset`, so the model that answers can differ from the planned one.
- Also in 2.32.0 to 2.32.6: on some OpenAI-compatible, OpenRouter, xAI and non-strict Anthropic and Responses routes, `stream` and `stream_options` in `provider_options` are still sent, and can fail a sample after the request is sent or leave it without token counts.
- Also in 2.32.0 to 2.32.6: `provider_options` can add input that the cost estimate does not count: tool definitions in `provider_options.tools`, OpenRouter `plugins`, Gemini `cachedContent` (except on Gemini 4) and, with `adapter: openai_responses` on a provider other than `openai`, `previous_response_id` and `conversation`.
- Also in 2.32.0 to 2.32.6: an unknown top-level config key is ignored without a warning, so a misspelled `validation` falls back to the non-empty check.
- The source scan misses a retired ID in two layouts (also in 2.32.5 and 2.32.6), so `--audit-source --ci` can exit 0: an unquoted value inside a YAML `{...}` that spans several lines (counted as `skipped`), and a JavaScript or TypeScript list with a comment line in front of the ID (not counted).
- Also in 2.32.6: a broken or hostile file can make the source scan take many seconds, for example one 40 KB line of escaped quotes.
- On the native `qwen` route cache writes are read only from `prompt_tokens_details.cache_write_tokens`, not from Alibaba's `prompt_tokens_details.cache_creation_input_tokens` (also in 2.32.5 and 2.32.6). Writes reported there are priced as ordinary input, and the run can `pass`.
- Also in 2.32.6: 14 rows of the retirement snapshot for retired models go stale soon: two Meta rows on 2027-01-15 and twelve OpenAI `gpt-5` and `o3` rows on 2027-01-16. From then `migrate` reports `snapshot_stale` for these models and writes no candidate row, `migrate --run` runs no smoke for them and exits 1, and `retirement-pr` skips their references. `--audit-source`, `--doctor` and `--dry-run` still report them as retired. See [retirements](docs/guides/retirements.md).
- For an old models data file row with an announced retirement, `--audit-source` and `--dry-run` text says `snapshot row` and does not name the file, and the `init` warning does not say that the row is old.
- A models data file row for an alias that the bundle does not map (such as `gpt-4o-search-preview`) replaces that result with no `Overlay:` line, also when the bundled dated rows it could stand for are retired. Under `--ci` a fresh `active` row passes and a stale one only warns; without the file that alias exits 3.
- The `Next:` command of a retirement verdict does not carry `--models-data`, so with a file other than the default it plans without your rows. Add the flag yourself.
- The block that `init --agent-instructions` writes does not ask for `models_data` or `bundled_status`, so an agent that follows it and reads `--json` output can miss that a models data file replaced a bundled retirement. Text output prints an `Overlay:` line where the row turns a bundled retirement into a pass, except for an alias the bundle does not map, as the known issue on such an alias says. See [agent validation](docs/automation/agent-validation.md) for what to report.
- An attestation record does not say which price source costed a route, so a price from your models data file looks like a bundled one. See [proof of preflight](docs/guides/proof-of-preflight.md).
- The GitHub Action's `preflight` mode with a models data file is not verified on a real runner.

## 2.32.6 - 2026-12-23

### Changed

- The bundled price rows last reviewed on 2026-12-12 and 2026-12-15 were re-read from their official pages on 2026-12-23 and re-dated: `gpt-6.3-astra`, `claude-mythos-5`, `claude-mythos-5-1`, `claude-sonnet-5-5`, `claude-haiku-5-5`, `claude-haiku-4-5-20251001`, and the `deepseek`, `qwen`, `minimax` and `meta` rows. The listed input, output and cache-read rates are unchanged. `qwen4-max` no longer has a bundled cache-write rate (it was 1.875 USD per million tokens): Alibaba refers its explicit cache prices to the account console. The rows stay fresh through 2027-01-22; before, strict pricing would have blocked them from 2027-01-12 or 2027-01-15. Breaking: the review date is part of the plan, so for a plan priced from one of these rows an approval receipt recorded before this change verifies as `mismatch` (`--dry-run --verify-approval-receipt` exits 1 where it exited 0, and `migrate --run` refuses), `canary run` refuses its standing approval, and a pending `retirement-pr` approval comment no longer matches. Record the receipt again with `--dry-run --approval-receipt --replace-approval-receipt` and use the new `plan=<8 hex>` from the next `retirement-pr` run. For each paid canary, run `canary approve --replace`, move the old ledger file away (it is bound to the old approval), then run `canary run` once with `--start-ledger`. The retirement refresh in this release changes every plan, so approve once, after upgrading. Also breaking, for `qwen4-max` on the native `qwen` route: a request that reports cache writes as `prompt_tokens_details.cache_write_tokens` now has an unknown cost, so the run ends `inconclusive` and exits 3 where it could exit 0, and `--dry-run` estimates price all input at 1.50 instead of 1.875, so a cost limit that refused a plan may now let it run. To price cache writes, supply a reviewed owner price with `input_cost_per_million`, `output_cost_per_million` and `cache_write_input_cost_per_million`. `gate` and `verify` answer the same for existing records. See [current snapshots](docs/guides/current-snapshots.md#native-qwen-38-corrections-in-source).
- The 51 retired rows last read on 2026-12-02 and 2026-12-09 (40 Mistral, 8 MiniMax, `gemini-2.5-pro`, `gemini-2.5-flash` and the Bedrock Claude Sonnet 4 row) were read again on 2026-12-23; no status, date or replacement changed. `migrate` and `retirement-pr` keep reporting their outcomes through 2027-01-22 instead of `snapshot_stale` from January 2027. Breaking: every plan hash changes, including plans that name none of these models, so approval receipts verify as `mismatch`, `canary run` refuses its standing approval, and pending `retirement-pr` approval comments no longer match. Record each receipt again with `--dry-run --approval-receipt --replace-approval-receipt`, and use the new `plan=<8 hex>` from the next `retirement-pr` run. For each paid canary, run `canary approve --replace`, move the old ledger file away (it is bound to the old approval), then run `canary run` once with `--start-ledger`. The oldest retirement review date is now 2026-12-15, so `retirement_snapshot.valid_until` in the `--audit-source` JSON and the MCP audit moves from 2027-01-01 to 2027-01-14. `gate` and `verify` verdicts do not change. See [model retirements](docs/guides/retirements.md).

### Fixed

- The `init --template provider` starter now has one passing and one failing response fixture, and `--contract-check` is the first step it prints. Before, that check exited 2 on a new starter.
- `init` warns when the chosen model is retired or retiring and names the replacement.
- A failing `--contract-check` says why: the rule, the validator's error and the start of the response (`reason` in `--json`). See [output contracts](docs/guides/output-contracts.md).
- A prompt that gets no input without a terminal now says what to pass instead, for example `catalog init --providers`, and closed stdin no longer prints a traceback. Breaking: input that ends while stdin is not a terminal exits 2 where it exited 130. Piped answers still work, and Ctrl-C still exits 130. See the [CLI reference](docs/reference/cli.md).
- `retirement-pr` no longer edits over uncommitted work. Breaking: with uncommitted changes to tracked files under `--source`, a file it would edit that the repository does not track (untracked, ignored or inside a nested repository), a file it would edit that is marked `skip-worktree` or `assume-unchanged` (changed or not), or a repository Git cannot compare with `HEAD`, it now exits 2 and writes nothing where it edited the files and exited 0. Commit first, or pass the new `--allow-dirty` flag for the old behaviour. See the [retirement fix guide](docs/guides/retirement-fix-pr.md).
- `--change-plan` without a config now says that it needs one.
- The README commands run from a `pip install`, without a source checkout.
- `--audit-source` no longer skips model references while still printing a confident decision. A model is now found by where it is: config keys with `model` as a word (such as `default_model` or `MODEL`, quoted or not), Python model arguments, assignments and `os.getenv` defaults, and known SDK calls, whatever its name. An ID without data is reported as `unknown (no data)` and counted. A new `Coverage:` line (JSON and MCP `coverage` and `unresolved`) counts references, unknown, runtime-built and skipped. `retirement-pr` edits exactly the text the audit read. Breaking: retired and retiring IDs that were missed before are now found, such as most bundled Mistral rows and `M2-her`, so `--audit-source --ci` can exit 1 or 3 where it exited 0; and a newly found ID that the `retirement-pr` contract does not cover makes its verdict `inconclusive`, with no approval line. `--change-plan` reads IDs the same way, so a changed file with an ID-shaped value at a model key (also `data_model: user-v2`) now sets `requires_preflight_review`, and a trigger's `provider` can be `null`. Breaking: the scan now prints a model name only if it is in the bundled price or retirement tables, or is an alias of a row there. Any other model is shown by file and line and counted, also one that 2.32.5 named: `model` is `null` in `references`, `findings` and change-plan triggers (JSON and MCP), the `--ci` line counts references without a snapshot row instead of distinct model IDs, and `--all` lists them as `path:line` under `name not shown`. Nothing else from inside a scanned file is printed, except the matched field word in a change plan. This also closes a leak that 2.32.5 has, where a quoted string that starts like a known model family was printed under any key. Exit codes and the change-plan triggers do not change for an unknown model. Update the Claude Code plugin with the CLI: an older one says `model ID None`. The MCP server and the plugin skill now tell an agent to report the coverage counts. Also, an ID behind an unknown route prefix such as `azure/` gets no verdict. See [retirements](docs/guides/retirements.md#what-the-scan-reads).

### Known issues

- A string directly under a credential-like key is still masked even when it is not a credential, so changing `"enum": [{"token_type": "bearer"}]` to `"mac"` does not change a fingerprint.
- Also in 2.32.0 to 2.32.5: an `openai_compatible` entry whose `base_url` is OpenRouter still sends `provider_options` `models` and `preset`, so the model that answers can differ from the planned one.
- Also in 2.32.0 to 2.32.5: on some OpenAI-compatible, OpenRouter, xAI and non-strict Anthropic and Responses routes, `stream` and `stream_options` in `provider_options` are still sent, and can fail a sample after the request is sent or leave it without token counts.
- Also in 2.32.0 to 2.32.5: `provider_options` can add input that the cost estimate does not count: tool definitions in `provider_options.tools`, OpenRouter `plugins`, Gemini `cachedContent` (except on Gemini 4) and, with `adapter: openai_responses` on a provider other than `openai`, `previous_response_id` and `conversation`.
- Also in 2.32.0 to 2.32.5: an unknown top-level config key is ignored without a warning, so a misspelled `validation` falls back to the non-empty check.
- The source scan misses a retired ID in two layouts (also in 2.32.5), so `--audit-source --ci` can exit 0: an unquoted value inside a YAML `{...}` that spans several lines (counted as `skipped`), and a JavaScript or TypeScript list with a comment line in front of the ID (not counted).
- New in 2.32.6: a broken or hostile file can make the source scan take many seconds, for example one 40 KB line of escaped quotes.
- On the native `qwen` route cache writes are read only from `prompt_tokens_details.cache_write_tokens`, not from Alibaba's `prompt_tokens_details.cache_creation_input_tokens` (also in 2.32.5). Writes reported there are priced as ordinary input, and the run can `pass`.
- 14 rows of the retirement snapshot for retired models go stale soon: two Meta rows on 2027-01-15 and twelve OpenAI `gpt-5` and `o3` rows on 2027-01-16. From then `migrate` reports `snapshot_stale` for these models and writes no candidate row, `migrate --run` runs no smoke for them and exits 1, and `retirement-pr` skips their references. `--audit-source`, `--doctor` and `--dry-run` still report them as retired. See [retirements](docs/guides/retirements.md).

## 2.32.5 - 2026-12-23

### Fixed

- `--env NAME` now loads the `env_file` of that environment. In 2.14.0 to 2.32.4, a run, `--doctor` or `--replay` without `--interactive` loaded the base `env_file` (or `.env.production`), so requests could be billed to the base account. `--interactive` was affected in 2.14.0 to 2.20.1 and has loaded the right file since 2.21.0. Breaking: the base `env_file` (or `.env.production`) is no longer loaded when the overlay sets its own, so a key found only there is missing (`--doctor` exits 1 where it exited 0), and an invalid overlay `env_file` (absolute, outside the config directory or not a string) now exits 2 where `--doctor` and `--dry-run` exited 0. Shell variables still take precedence. Put every needed key in the overlay's file, or pass `--env-file`. See [configuration](docs/reference/configuration-schema.md).

### Known issues

- A string directly under a credential-like key is still masked even when it is not a credential, so changing `"enum": [{"token_type": "bearer"}]` to `"mac"` does not change a fingerprint.
- Also in 2.32.0 to 2.32.4: an `openai_compatible` entry whose `base_url` is OpenRouter still sends `provider_options` `models` and `preset`, so the model that answers can differ from the planned one.
- Also in 2.32.0 to 2.32.4: on some OpenAI-compatible, OpenRouter, xAI and non-strict Anthropic and Responses routes, `stream` and `stream_options` in `provider_options` are still sent, and can fail a sample after the request is sent or leave it without token counts.
- Also in 2.32.0 to 2.32.4: `provider_options` can add input that the cost estimate does not count: tool definitions in `provider_options.tools`, OpenRouter `plugins`, Gemini `cachedContent` (except on Gemini 4) and, with `adapter: openai_responses` on a provider other than `openai`, `previous_response_id` and `conversation`.
- Also in 2.32.0 to 2.32.4: an unknown top-level config key is ignored without a warning, so a misspelled `validation` falls back to the non-empty check.
- Also in 2.27.1 to 2.32.4 (2.27.1 and 2.27.2 have only the two Gemini rows, 2.27.3 to 2.27.5 all but the Amazon Bedrock row): 50 retired rows of the bundled retirement snapshot (39 Mistral, eight MiniMax, two Gemini and one Amazon Bedrock) were reviewed on 2026-12-02 and go stale on 2027-01-02. From that day `migrate` reports `snapshot_stale` for these models and writes no candidate row for them, even with `--output`. Without `--run` its exit code does not change (0, or 1 with `--ci`); `migrate --run` runs no smoke for these models and exits 1, where a passing smoke exited 0. From the same day `retirement-pr` skips their references with reason `snapshot_stale`. `--audit-source`, `--doctor` and `--dry-run` still report them as retired. Read the provider's page and change the model ID by hand. See [retirements](docs/guides/retirements.md).

## 2.32.4 - 2026-12-23

### Fixed

- A change under a key with a credential-like name, such as a JSON-schema property named `token_type`, `next_page_token` or `reset_password`, now changes the fingerprints. Before, in 2.12.0 to 2.32.3, the whole value under such a key was masked before hashing, so `gate` (added in 2.22.0) could answer `pass` for a changed contract. Only a string or `null` under such a key is masked now; objects and lists are read through, and numbers and booleans are hashed. Credential strings stay out of the hashes, and printed and saved output is redacted as before. Breaking: a hash changes only for a config with a credential-like key holding an object, list, number or boolean (or such a key inside a `headers` object other than a route's own headers). Under `validation`, `tools` or a prompt's `validation`, where `gate` answered `pass` for a record made before this change it now answers `blocked` / `contract_changed`, `canary run` refuses its standing approval and `compare` reports older results as `incompatible`. Under `request`, including `provider_options`, `gate` answers `blocked` / `prompt_changed`, an approval receipt verifies as `mismatch` (`--dry-run --verify-approval-receipt` exits 1 and `migrate --run` refuses), `canary run` refuses its standing approval and a pending `retirement-pr` approval comment no longer matches. In both cases `canary run` also refuses a canary baseline accepted before this change (`incomparable contract: contract_sha256` for `validation` and `tools`, `prompts` for `request`; exit 3 with `--ci`), on `mock` routes too. Run the check and `attest` it again, record the receipt again with `--dry-run --approval-receipt --replace-approval-receipt`, and use the new `plan=<8 hex>` from the next `retirement-pr` run. For a canary with a non-`mock` route, first run `canary approve --replace` again and move the old ledger file away. Then, for every affected canary, move the old baseline away, run `canary run` with `--fingerprint-out` (a non-`mock` route sends requests, and this seeding run takes `--start-ledger` to start the new ledger), review the fingerprint and `canary accept` it. Configs without such a key are unchanged. See [proof of preflight](docs/guides/proof-of-preflight.md) and the [canary guide](https://github.com/feronovak/llm-preflight/blob/v2.34.1/docs/guides/canary.md).

### Known issues

- A string directly under a credential-like key is still masked even when it is not a credential, so changing `"enum": [{"token_type": "bearer"}]` to `"mac"` does not change a fingerprint.
- Also in 2.14.0 to 2.32.3: `--env NAME` does not load the `env_file` set by that environment: the env file is taken from the base config, so a run, `--doctor` or `--replay` uses the base credentials. `--interactive` is affected only in 2.14.0 to 2.20.1. Pass `--env-file` to name the file.
- Also in 2.32.0 to 2.32.3: an `openai_compatible` entry whose `base_url` is OpenRouter still sends `provider_options` `models` and `preset`, so the model that answers can differ from the planned one.
- Also in 2.32.0 to 2.32.3: on some OpenAI-compatible, OpenRouter, xAI and non-strict Anthropic and Responses routes, `stream` and `stream_options` in `provider_options` are still sent, and can fail a sample after the request is sent or leave it without token counts.
- Also in 2.32.0 to 2.32.3: `provider_options` can add input that the cost estimate does not count: tool definitions in `provider_options.tools`, OpenRouter `plugins`, Gemini `cachedContent` (except on Gemini 4) and, with `adapter: openai_responses` on a provider other than `openai`, `previous_response_id` and `conversation`.
- Also in 2.32.0 to 2.32.3: an unknown top-level config key is ignored without a warning, so a misspelled `validation` falls back to the non-empty check.

## 2.32.3 - 2026-12-22

### Fixed

- `request.provider_options` keys that replaced the model or prompt `--dry-run` planned and priced are now refused. Breaking: `model`, `messages` and `prompt` on every route, `input` and `instructions` with `adapter: openai_responses`, `system` on `anthropic`, `models` and `preset` on `openrouter`, and `contents`, `systemInstruction` and `system_instruction` on `gemini` are refused before any request, by `--dry-run` as by a real run, in the flat, `all` and per-provider forms (exit 2 on the routes where the run exited 0). Set the model in `models`, the prompt in `prompt` or your tests, and a system prompt in `request.system_prompt`. See [configuration](docs/reference/configuration.md).

### Known issues

- Also in 2.32.0 to 2.32.2: an `openai_compatible` entry whose `base_url` is OpenRouter still sends `provider_options` `models` and `preset`, so the model that answers can differ from the planned one.
- Also in 2.32.0 to 2.32.2: on some OpenAI-compatible, OpenRouter, xAI and non-strict Anthropic and Responses routes, `stream` and `stream_options` in `provider_options` are still sent, and can fail a sample after the request is sent or leave it without token counts.
- Also in 2.32.0 to 2.32.2: `provider_options` can add input that the cost estimate does not count: tool definitions in `provider_options.tools`, OpenRouter `plugins`, Gemini `cachedContent` (except on Gemini 4) and, with `adapter: openai_responses` on a provider other than `openai`, `previous_response_id` and `conversation`.
- Also in 2.32.0 to 2.32.2: an unknown top-level config key is ignored without a warning, so a misspelled `validation` falls back to the non-empty check.

## 2.32.2 - 2026-12-22

### Changed

- The bundled price and retirement rows last reviewed on 2026-12-07 were re-read from their official pages on 2026-12-22 and re-dated: the OpenAI, Anthropic, Gemini, xAI and Typesafe `jev-*` price rows of that day, `mistral-large-4` and `mistral-large-4-0`, the OpenAI, Anthropic and Gemini retirement rows of that day, and the two price overrides of the same day in `examples/`. No price, status, retirement date or replacement changed (the `gpt-4.1-nano` addition is listed under Fixed). They stay fresh through 2027-01-21: from 2027-01-07 strict pricing no longer blocks them and `--ci` no longer returns 3 for them as stale. Breaking: a plan that names one of the re-dated rows now hashes differently, so an approval receipt recorded for it before this change verifies as `mismatch` (`--dry-run --verify-approval-receipt` exits 1 where it exited 0, and `migrate --run` refuses), a standing approval from `canary approve` for it no longer matches, so `canary run` refuses the paid run until you approve the canary again with `canary approve`, and a pending `retirement-pr` approval comment for it no longer matches its plan. Record the receipt again with `--dry-run --approval-receipt --replace-approval-receipt` and use the new `plan=<8 hex>` from the next `retirement-pr` run. Plans that name none of these rows are unchanged, and `gate` and `verify` verdicts are unchanged. See [current snapshots](docs/guides/current-snapshots.md) and [retirements](docs/guides/retirements.md).

### Fixed

- `gpt-4.1-nano` now prices cache reads at the published 0.025 per million tokens ([model page](https://developers.openai.com/api/docs/models/gpt-4.1-nano)) instead of the 0.10 input rate, so cost with cached input was overstated. As for other rows with a cache rate, a `cached_input_cost_per_million` set without your own input and output prices is now replaced by the bundled rate, with a warning.
- The [retirements guide](docs/guides/retirements.md) no longer says the two Meta rows go stale on 2027-01-15: they are retired since 2026-12-16, so `--ci` keeps returning 1 for them.

### Known issues

- Also in 2.32.0 and 2.32.1: on some routes `request.provider_options.<provider>.model` or `.messages` replaces the planned model or prompt, while `--dry-run` prices the configured model.
- Also in 2.32.0 and 2.32.1: an unknown top-level config key is ignored without a warning, so a misspelled `validation` falls back to the non-empty check.

## 2.32.1 - 2026-12-22

### Added

- `claude-opus-5-6`, `claude-sonnet-5-6` and `gpt-6.2-cyber` are now bundled price rows, and the two Claude models are bundled `anthropic` retirement rows (active; Anthropic lists no retirement sooner than 2027-12-21), read from [Opus 5.6](https://platform.claude.com/docs/en/models/opus-5-6/overview), [Sonnet 5.6](https://platform.claude.com/docs/en/models/sonnet-5-6/overview), [OpenAI's `gpt-6.2-cyber` page](https://developers.openai.com/api/docs/models/gpt-6.2-cyber) and the [Anthropic deprecations page](https://platform.claude.com/docs/en/about-claude/model-deprecations) on 2026-12-22: Opus 5.6 is 4.00 input, 0.20 cached input and 20.00 output per million tokens, Sonnet 5.6 is 2.00, 0.10 and 10.00, and `gpt-6.2-cyber` is 40.00 input, 2.00 cached input, 50.00 cache write and 200.00 output up to 272,000 input tokens (80.00, 4.00, 100.00 and 300.00 above). Both Claude models are tier 1 and `gpt-6.2-cyber` tier 3 in the [model importance](docs/data/README.md#model-importance) data, and both Claude models get the Claude 5 request checks. `gpt-6.2-cyber`, like `gpt-5.6-cyber`, supports only the Responses API, so a run needs `adapter: openai_responses`. Breaking: `thinking` other than adaptive, `tool_choice` `any` or `tool`, and `temperature`, `top_p` or `top_k` in `provider_options` for `claude-opus-5-6` and `claude-sonnet-5-6` now fail before any request, as Anthropic rejects them with a 400 error (see its [Opus 5.6](https://platform.claude.com/docs/en/models/opus-5-6/migration-guide) and [Sonnet 5.6](https://platform.claude.com/docs/en/models/sonnet-5-6/migration-guide) migration guides). `model`, `messages`, `stream` and `stream_options` in `provider_options` are now refused for these two models too (exit 2 where the run exited 0). Breaking: for a config naming any of the three new models, `--pricing-check` now exits 0 where it exited 1, `--dry-run` with `max_estimated_cost_usd` now exits 0 where it exited 2, a live run with a cap now sends requests, and `canary approve`, which exited 2, now writes a standing approval.
- The deprecations page now names `claude-opus-5-6` as the replacement for `claude-opus-4-5-20251101` (retires 2027-01-22; `claude-opus-5-5` where the 5.6 data-retention terms do not fit) and `claude-sonnet-5-6` for the retired `claude-sonnet-4-5-20250929`; both rows were read again on 2026-12-22 and the retirement verdicts' `replacement` changes. Breaking: for a config on `claude-opus-4-5-20251101` or `claude-sonnet-4-5-20250929` whose Anthropic `provider_options` set `thinking` other than adaptive, `tool_choice` `any` or `tool`, `temperature`, `top_p`, `top_k`, `model`, `messages`, `stream` or `stream_options`, `migrate --output` and `retirement-pr` exited 0 and wrote the change; they now exit 2 and write nothing, so the Action's `retirement-pr` step fails, because the replacement is a 5.6 model that refuses the setting. Remove the setting, or for Opus 4.5 move to `claude-opus-5-5` by hand. Breaking: the new and re-read rows move the retirement and price snapshot dates to 2026-12-22, and the snapshot date is part of every plan, so a plan fingerprint changes for every config, not only those naming these models: an approval receipt recorded before this release verifies as `mismatch`, and so does a standing approval from `canary approve`, so `canary run` refuses the paid run until you approve the canary again with `canary approve`; a pending `retirement-pr` approval comment no longer matches its plan, so use the new `plan=<8 hex>` from the next `retirement-pr` run. Record receipts again with `--dry-run --approval-receipt --replace-approval-receipt`. `gate` and `verify` verdicts are unchanged. See [current snapshots](docs/guides/current-snapshots.md) and [retirements](docs/guides/retirements.md).

### Changed

- Measured `claude-opus-5-6` on 2026-12-22 (eight support-routing cases, native Anthropic route): 8/8 valid, $0.006000, mean latency 0.895s. The README table, [comparison guide](docs/guides/observed-model-comparison.md#2026-12-22-claude-opus-56) and results image now show 38 models; 297 of 304 checks passed and 35 models passed all eight.
- Measured `claude-sonnet-5-6` on 2026-12-22 (eight support-routing cases, native Anthropic route, effort `low`): 8/8 valid, $0.003460, mean latency 0.758s. The README table, [comparison guide](docs/guides/observed-model-comparison.md#2026-12-22-claude-sonnet-56) and results image now show 38 models; 297 of 304 checks passed and 35 models passed all eight.
- The bundled `gemini` retirement row for `gemini-4-argon` was read again on 2026-12-21 against Google's [model page](https://aistudio.google.com/docs/models/gemini-4-argon) and [deprecations page](https://aistudio.google.com/docs/deprecations): it is still deprecated, shut down on 2026-12-15, with replacement `gemini-4-carbon`, so the row's status, `retirement_date` and `replacement` are unchanged and only its review date moves to 2026-12-21 (the stale note in its reason now starts on 2027-01-21). The verdict stays `retired` (`--ci` exits 1). Breaking: the review date of this row moves to 2026-12-21 and the retirement snapshot date moves to 2026-12-22 in this release, and the snapshot date is part of every plan, so a plan fingerprint changes for every config, not only those naming this model: an approval receipt recorded before this release verifies as `mismatch`, and so does a standing approval from `canary approve`, so `canary run` refuses the paid run until you approve the canary again with `canary approve`; a pending `retirement-pr` approval comment no longer matches its plan, so use the new `plan=<8 hex>` from the next `retirement-pr` run. Record receipts again with `--dry-run --approval-receipt --replace-approval-receipt`. `gate` and `verify` verdicts are unchanged. See [retirements](docs/guides/retirements.md).
- The `kimi-k3.1-pro` and `kimi-k3.1-pro-highspeed` price rows, last reviewed on 2026-12-05, were re-read from Moonshot's [pricing page](https://platform.kimi.ai/docs/pricing/chat) on 2026-12-21 and re-dated; no price changed. They stay fresh through 2027-01-20: strict pricing no longer blocks them from 2027-01-05. Breaking: a plan that names either row now hashes differently, so an approval receipt recorded for it before this change verifies as `mismatch` (`--dry-run --verify-approval-receipt` exits 1 where it exited 0, and `migrate --run` refuses), a standing approval from `canary approve` for it no longer matches, so `canary run` refuses the paid run until you approve the canary again with `canary approve`, and a pending `retirement-pr` approval comment for it no longer matches its plan. Record the receipt again with `--dry-run --approval-receipt --replace-approval-receipt` and use the new `plan=<8 hex>` from the next `retirement-pr` run. Plans that name neither row change in this release too, because of the snapshot date. `gate` and `verify` verdicts are unchanged. See [current snapshots](docs/guides/current-snapshots.md).

### Fixed

- The [retirements guide](docs/guides/retirements.md) no longer says the `gemini-4-argon` row goes stale on 2027-01-03: the model is retired, so `--ci` keeps returning 1 for it.

### Known issues

- Also in 2.32.0: on some routes `request.provider_options.<provider>.model` or `.messages` replaces the planned model or prompt, while `--dry-run` prices the configured model.
- Also in 2.32.0: an unknown top-level config key is ignored without a warning, so a misspelled `validation` falls back to the non-empty check.

### Internal

- The maintainer source-watch script now reports `fetch-failed: unexpected JSON shape` for the OpenRouter model list when `data` is empty or no item has both an `id` and a readable price, or no item has a readable `architecture.output_modalities`, where it used to miss findings silently. Malformed items next to valid ones are still skipped.

## 2.32.0 - 2026-12-21

### Changed

- The seven bundled price rows last reviewed on 2026-12-03 were re-read from their official pages on 2026-12-21 and re-dated; no price changed. The rows are `gpt-6-cyber` and the six `cohere` rows (`command-r-plus-08-2024`, `command-r-03-2024`, `command-r`, `command-r-plus-04-2024`, `command-r-plus`, `command-light`). They stay fresh through 2027-01-20: strict pricing no longer blocks them from 2027-01-03. Breaking: a plan that names one of the re-dated price rows now hashes differently, so an approval receipt recorded for it before this change verifies as `mismatch` (`--dry-run --verify-approval-receipt` exits 1 where it exited 0, and `migrate --run` refuses), a standing approval from `canary approve` for it no longer matches, so `canary run` refuses the paid run until you approve the canary again with `canary approve`, and a pending `retirement-pr` approval comment for it no longer matches its plan. Record the receipt again with `--dry-run --approval-receipt --replace-approval-receipt` and use the new `plan=<8 hex>` from the next `retirement-pr` run. Plans that name none of these rows are unchanged, and `gate` and `verify` verdicts are unchanged. See [current snapshots](docs/guides/current-snapshots.md).
- Breaking: over the MCP server, `audit_source` used to return every reference and finding, twice (in `content` and `structuredContent`), which on a large repository was megabytes. It now cuts a list of more than 25 references or findings to its 25 most severe, most severe first (`retired`, `retiring`, `stale`, `alias_unmapped`, `unknown`, `active`); a shorter list keeps the CLI `--json` order. It also adds `limit`, `omitted` and `counts` with the totals; `decision`, `next_commands` and the other keys are unchanged. Pass `all: true` to get every reference and finding, as the CLI `--all` does; the result is in both `content` and `structuredContent`, capped by default and complete with `all: true`. The CLI `--audit-source` and `--json` output is unchanged. See [MCP](docs/automation/mcp.md).

### Fixed

- The [current snapshots](docs/guides/current-snapshots.md) guide now lists the thinking levels `gemini-helium` accepts (`MINIMAL` through `XHIGH`) and the extra level `gemini-4-hydrogen` takes, and a missing comma in the docs index is fixed.

## 2.31.3 - 2026-12-19

### Added

- `gemini-helium` is now a bundled `gemini` price and retirement row, read from Google's [pricing](https://aistudio.google.com/docs/pricing) and [deprecations](https://aistudio.google.com/docs/deprecations) pages on 2026-12-19: 1.50 input, 0.075 cached input and 7.50 output per million tokens; the deprecations page lists no shutdown date. From 2027-01-12 its cache writes cost 1.875 per million tokens (1.25 times the input rate), like the other Gemini 4 models, so a run whose uncached input comes with no reported write count is then unpriced. It now gets the Gemini 4 request checks: `temperature`, `topP` and `topK` are not sent, `thinkingLevel` must be `MINIMAL`, `LOW`, `MEDIUM`, `HIGH` or `XHIGH`, and discovery lists no temperature support. It is tier 1 in the [model importance](docs/data/README.md#model-importance) data. Breaking: a config for `gemini-helium` with `cachedContent` in the Gemini provider options, a `max_output_tokens` above 65,536, or a `thinkingLevel` outside the five levels now fails before any request where it was sent, and `temperature`, `topP` and `topK` set for it are no longer sent. The new retirement row moves the retirement snapshot date to 2026-12-19, and the snapshot date is part of every plan, so a plan fingerprint changes for every config, not only those naming this model: an approval receipt recorded before this release verifies as `mismatch`, and so does a standing approval from `canary approve`, so `canary run` refuses the paid run until you approve the canary again with `canary approve`; a pending `retirement-pr` approval comment no longer matches its plan, so use the new `plan=<8 hex>` from the next `retirement-pr` run. Record receipts again with `--dry-run --approval-receipt --replace-approval-receipt`. See [current snapshots](docs/guides/current-snapshots.md) and [retirements](docs/guides/retirements.md).

### Changed

- Measured `gemini-helium` on 2026-12-19 (eight support-routing cases, native Gemini route): 8/8 valid, $0.003597, mean latency 1.377s. The README table, [comparison guide](docs/guides/observed-model-comparison.md#2026-12-19-gemini-helium) and results image now show 36 models (with the Mistral 5 rows); 281 of 288 checks passed and 33 models passed all eight.

- Measured `mistral-5-flash` and `mistral-5-nano` on the native Mistral route on 2026-12-19 (the same eight cases as 2026-10-29): 8/8 valid for both, $0.000449 and $0.000262, mean latency 0.935s and 0.596s. The README table, [comparison guide](docs/guides/observed-model-comparison.md#2026-12-19-mistral-5-flash-and-mistral-5-nano) and results image now show 35 models; 273 of 280 checks passed and 32 models passed all eight. Both stay tier 3 (Public Preview). Example configs: `examples/mistral-5-flash.json` and `examples/mistral-5-nano.json`, listed in [native providers](docs/guides/native-providers.md).

- The results image and README table now label cost as the estimate at each run day's price. `gemini-4-argon` and `gemini-4-carbon` were measured at 2.00 input and 10.00 output per million tokens; at the bundled 4.00 and 20.00 the same tokens estimate $0.005456 each.

### Fixed

- `retirement-pr` no longer edits a file inside a git submodule when it holds a retiring model ID. The reference is listed as not changed (`reason: submodule`), so the Action no longer fails at `git add` and still opens the pull request for the other references; change it in the submodule's repository. `--audit-source` still reports it. See [retirement fix PR](docs/guides/retirement-fix-pr.md).

- The 16 bundled price rows and 16 non-retired retirement rows last reviewed on 2026-12-02 were re-read from their official pages on 2026-12-19 and re-dated; no price, retirement date or replacement changed. The price rows are `gpt-5.6-sol`, `gpt-5.6-terra`, `glm-5.4`, `glm-5.3`, `glm-5.3-flash`, `glm-5.3-flashx`, the eight `mistral-small` and `ministral` rows and the two `bedrock` Ergo rows; the retirement rows are the OpenAI `gpt-5.3-codex`, `gpt-5.1` and `gpt-5.1-2025-11-13` rows, `claude-opus-4-5-20251101`, nine Bedrock rows (including `amazon.ergo-1.0`) and the Mistral `codestral-2508`, `mistral-large-2512` and `mistral-medium-3-5` rows. They stay fresh through 2027-01-18: strict pricing no longer blocks them from 2027-01-02 and `--ci` no longer exits 3 for their staleness. Retired rows keep their 2026-12-02 date. Breaking: a plan that names one of the re-dated price or retirement rows now hashes differently, so an approval receipt recorded for it before this change verifies as `mismatch` (`--dry-run --verify-approval-receipt` exits 1 where it exited 0, and `migrate --run` refuses), a standing approval from `canary approve` for it no longer matches, so `canary run` refuses the paid run until you approve the canary again with `canary approve`, and a pending `retirement-pr` approval comment for it no longer matches its plan. Record the receipt again with `--dry-run --approval-receipt --replace-approval-receipt` and use the new `plan=<8 hex>` from the next `retirement-pr` run. Plans that name none of these rows are unchanged, and `gate` and `verify` verdicts are unchanged. See [current snapshots](docs/guides/current-snapshots.md) and [retirements](docs/guides/retirements.md).

## 2.31.2 - 2026-12-19

### Added

- `mistral-5-flash` and `mistral-5-nano` (and their `mistral-5-0-flash` and `mistral-5-0-nano` aliases) are now bundled `mistral` price rows, read from Mistral's [pricing page](https://docs.mistral.ai/inference/pricing) on 2026-12-18: Flash at 0.21 input, 0.025 cached input and 0.60 output, Nano at 0.105 input, 0.0125 cached input and 0.30 output per million tokens. Both are in Public Preview and tier 3 in the [model importance](docs/data/README.md#model-importance) data. Breaking: for a config naming `mistral-5-flash`, `mistral-5-nano` or the `mistral-5-0-` aliases, `--pricing-check` now exits 0 where it exited 1, `--dry-run` with `max_estimated_cost_usd` or `require_current_pricing` now exits 0 where it exited 2, a live run with a cap now sends requests, and `canary approve` for such a config, which exited 2, now writes a standing approval. An approval receipt recorded before this release for such a plan now verifies as `mismatch` because the plan is priced (`--dry-run --verify-approval-receipt` exits 1 where it exited 0 `recorded`); record it again with `--dry-run --approval-receipt --replace-approval-receipt`. See [current snapshots](docs/guides/current-snapshots.md).

- `MiniMax-M4-Highspeed` is now a bundled `minimax` price row at 1.60 input, 6.20 output and 0.10 cache read per million tokens, read from MiniMax's [pricing page](https://platform.minimax.io/docs/pricing/overview) on 2026-12-15, and it requires adaptive thinking like `MiniMax-M4`. The `MiniMax-M3`, `MiniMax-M3.1-Flash` and `MiniMax-M4` prices were re-read on the same day and are unchanged; all four rows become stale on 2027-01-15. Breaking: `--pricing-check` for `MiniMax-M4-Highspeed` now exits 0 where it exited 1, `--dry-run` with `max_estimated_cost_usd` or `require_current_pricing` now exits 0 where it exited 2, a live run with a cap now sends requests, `canary approve` for a `MiniMax-M4-Highspeed` config without a cap, which exited 2, now writes a standing approval, and an approval receipt recorded before this release for a `MiniMax-M4-Highspeed` plan without a cost cap now verifies as `mismatch` because the plan is priced (`--dry-run --verify-approval-receipt` exits 1 where it exited 0 `recorded`). A config that sets `thinking.type: disabled` for it is now refused: the run exits 2 where it exited 0, `--doctor` fails the model (exit 1 once the key is set), and the MCP and interactive paths refuse it the same way, where it passed with a pricing warning before. `catalog init` and discovery now list `MiniMax-M4-Highspeed` as a `text-candidate` with the `openai_compatible_chat` adapter (it had an empty adapter set). The review date is part of the priced plan, so an approval receipt recorded before this release for a plan naming `MiniMax-M3`, `MiniMax-M3.1-Flash` or `MiniMax-M4` verifies as `mismatch`, and so does a standing approval from `canary approve` for a config naming one of them, so `canary run` refuses the paid run until you approve the canary again with `canary approve`; a pending `retirement-pr` approval comment for such a plan no longer matches either, so use the new `plan=<8 hex>` from the next `retirement-pr` run. Record receipts again with `--dry-run --approval-receipt --replace-approval-receipt`. See [current snapshots](docs/guides/current-snapshots.md) and [native providers](docs/guides/native-providers.md).

### Fixed

- `gate`, `verify`, `canary approve` and the approval receipt checks now treat a timestamp that cannot be converted to UTC, such as `9999-12-31T23:59:59-01:00` or `0001-01-01T00:00:00+01:00`, as malformed instead of failing with a traceback. A record with such a `checkedAt` is reported as `inconsistent_record`, or as `record_error` (undecided) when it might be the newest; `verify` lists it as an integrity problem; an approval receipt or standing approval with such a timestamp reads as `invalid`. The MCP `verify` and `gate` tools return a report instead of a tool error. Breaking: `gate` for such a record beside any other record the gate can judge now exits 3 (`record_error`) where it crashed with exit 1, and `canary approve --expires-at` and `--approval-expires-at` with such a value now exit 2 with a message where they crashed with exit 1, and `canary run` for a paid route with such an `expires_at` in its standing approval now reports a blocked, inconclusive run (exit 0, or 3 with `--ci`) where it crashed with exit 1, while such a `created_at` now exits 2 with a message where it crashed with exit 1. `gate` for such a record alone and `verify` still exit 1, now without a traceback. See [CLI](docs/reference/cli.md).

- Over the MCP server, `draft_contract` now keeps schema properties named like `password` or `token` in its structured result, matching its text content, instead of replacing them with `[REDACTED]`. Secret-shaped values are still redacted. See [MCP](docs/automation/mcp.md).

- Interactive runs now follow the config's `save_responses`, like the CLI. They used to default it to `failures` and keep the full text of every failed response in the results directory; without the key they now save no full response text (the default is `false`), as on the CLI; `--smoke` runs still default to `failures`. Breaking: set `save_responses` to `failures` in the config to keep failed responses. The interactive plan's `save_responses` also changes from `failures` to `false` for a config without the key, so an approval receipt recorded by `--interactive --dry-run --approval-receipt` before this change for such a config now verifies as `mismatch` (exit 1); record it again with `--approval-receipt PATH --replace-approval-receipt`. See [interactive runs](https://github.com/feronovak/llm-preflight/blob/v2.34.1/docs/guides/interactive-runs.md).

- Security: the [retirement fix pull request](docs/guides/retirement-fix-pr.md) template and the [Action guide](docs/automation/github-action.md) now pin the Action by commit SHA with the release tag as a comment, instead of by tag. Pin the Action the same way in workflows you copied from them.

- The [project integration recipe](docs/getting-started/project-integration.md) pull request workflow now checks out with `persist-credentials: false`, so the checkout token is not left in `.git/config` for the install and benchmark steps. The generated-configuration example writes to a `mktemp` file instead of the fixed `/tmp/app-preflight.json`.

- The bundled `foundry` retirement row for `MAI-Thinking-1` was read again on 2026-12-18 against Microsoft's [model retirement schedule](https://learn.microsoft.com/en-us/azure/foundry/openai/concepts/model-retirement-schedule): it is still Preview and retires on 2027-03-02, so the row's status and `retirement_date` are unchanged and only its review date moves to 2026-12-18 (stale on 2027-01-18). Breaking: the review date of this row and the retirement snapshot date move to 2026-12-18, and the snapshot date is part of every plan, so a plan fingerprint changes for every config, not only those naming this model: an approval receipt recorded before this release verifies as `mismatch`, and so does a standing approval from `canary approve`, so `canary run` refuses the paid run until you approve the canary again with `canary approve`; a pending `retirement-pr` approval comment no longer matches its plan, so use the new `plan=<8 hex>` from the next `retirement-pr` run. Record receipts again with `--dry-run --approval-receipt --replace-approval-receipt`. See [retirements](docs/guides/retirements.md).

- The [native providers guide](docs/guides/native-providers.md) now says MiniMax's US-hosted endpoint (`https://api-us.minimax.io/v1`) bills `MiniMax-M4` and `MiniMax-M4-Highspeed` at higher rates, so the bundled prices do not apply there and cost stays unknown until you set reviewed prices. It and [current snapshots](docs/guides/current-snapshots.md) also say Meta rows price tokens only (tool and Realtime Voice charges are not bundled) and that Meta removed the `muse-spark-*-contributor` IDs on 2026-12-16, so requests to them fail.

### Internal

- The maintainer source-watch script now keeps a price or retirement change on the cited model's own dated snapshot row (such as `gpt-4.1-2025-04-14` on a `gpt-4.1` page), ignores text inside `<svg>` or `<script>` when it decides which model a table row belongs to, and escapes terminal control characters in its text output.

## 2.31.1 - 2026-12-16

### Fixed

- The [retirements guide](docs/guides/retirements.md) now names `gemini-4-neon` as Google's alternative for the deprecated `gemini-4-argon` and notes that Google's shutdown dates are the earliest possible dates. `gemini-4-argon` is now tier 3 in the [model importance](docs/data/README.md#model-importance) data.

- `retirement-pr` no longer writes through a symbolic link. A tracked link to a source file that holds a retiring model ID used to be edited through to the real file while the pull request body, the commit and the approval run named the link, so the real file kept the old ID in the commit. The link is now left unchanged and listed under "Not changed" with `reason: symlinked_file`, and the file it points to is swapped once under its own path when the scan reads it (a source suffix, not under a skipped directory, not git-ignored); otherwise change it by hand. Breaking: a swap recorded under a symbolic link before is now skipped. A link whose target the scan does not read (for example a `.txt` file or a git-ignored one) is no longer edited through, and a run whose only reference was such a link now reports `decision: none` and writes no body or edit. See [CLI reference](docs/reference/cli.md) and [retirement fix pull request](docs/guides/retirement-fix-pr.md).

- Security: the Git commands that `--change-plan`, `--audit-source` and the attestation checks run on a repository never start a diff driver (`textconv`, a driver `command` or `diff.external`) that the repository configures, and they refuse a Git subcommand they were not written for.

- A streamed provider response is now read in bounded pieces, so an endpoint that sends one very long line with no newline is stopped at the 8 MiB safety limit instead of after the whole line is held in memory. The error message, exit codes and verdicts are unchanged.

- `--change-plan` now lists a changed symbolic link that points outside the repository in `unreadable_files` instead of skipping it: `files_unreadable` counts it, `plan_incomplete` is `true` and `requires_preflight_review` is `true`. The target is still never read. Breaking: a clean repository whose only change was such a link used to report `plan_incomplete: false` and `requires_preflight_review: false`; it now reports both as `true`, so a CI step that gates on `requires_preflight_review` stops passing. Review the link, or remove it from the change. See [change plans](docs/automation/change-plans.md).

- `retirement-pr` no longer swaps a model ID in a row that carries a price or another key the candidate does not copy (for example `input_cost_per_million`) in a file other than `--config` that holds JSON (whatever its name); the replacement would have kept the old model's prices and a `--dry-run` of that file priced it wrongly. The row is left unchanged and listed under "Not changed" with `reason: config_row_has_overrides`, which never makes the verdict `inconclusive` by itself. Breaking: a row with a price or another key the candidate does not copy that was swapped before is now left unchanged, and a run whose only swap was such a row now reports `decision: none` and writes no body or edit instead of opening a pull request; a run that was `inconclusive` only because such a row named an ID the contract does not cover now offers the approval line, and an approval now runs the paid check instead of being refused (exit 2). Change that row by hand. See [CLI reference](docs/reference/cli.md) and [retirement fix pull request](docs/guides/retirement-fix-pr.md).

- Security: `init --write-env-example` and `report --output` no longer write through a symbolic link. A link at the `.env.example` path or the `--output` path, live or dangling, now exits 2 with one `error:` line naming the path, and the file it points to is left unchanged; a live link at `.env.example` was already refused with exit 2 ("already exists"), and its message now names the symbolic link. The `.env.example` file is now created exclusively, and an existing regular file is still refused. Regular paths and standard output are unchanged. Breaking: a dangling symbolic link at the `.env.example` path of `init --write-env-example`, and a live or dangling one at the `report --output` path, used to be written through with exit 0 (a dangling link counted as "does not exist") and now exit 2 before anything is written; remove the link or pass a regular path. See [CLI reference](docs/reference/cli.md).

- The four bundled `deepseek` price rows (`deepseek-flash`, `deepseek-v4-flash`, `deepseek-v4-flash-vision-exp`, `deepseek-v4-pro`) were re-read against DeepSeek's pricing page on 2026-12-15 and restamped: prices are unchanged, `deepseek-flash` is now served by DeepSeek-V4.1-Flash-1214 (it was V4.1-Flash-1017), and the rows become stale on 2027-01-15. Breaking: the review date is part of the priced plan, so an approval receipt recorded before this release for a plan naming a DeepSeek model verifies as `mismatch`, and so does a standing approval from `canary approve` for a config naming one, so `canary run` refuses the paid run until you approve the canary again with `canary approve`; a pending `retirement-pr` approval comment for such a plan no longer matches either, so use the new `plan=<8 hex>` from the next `retirement-pr` run. Record receipts again with `--dry-run --approval-receipt --replace-approval-receipt`. See [current snapshots](docs/guides/current-snapshots.md) and [native providers](docs/guides/native-providers.md).

- The bundled prices of `qwen4-max`, `qwen3.8-max`, `qwen3.8-flash`, `qwen3.7-plus` and `qwen4-35b-a3b` were re-read against Alibaba's official pricing page on 2026-12-15 and are unchanged; their review date moves to 2026-12-15 and they become stale on 2027-01-15. Breaking: the review date is part of the priced plan, so an approval receipt recorded before this change for a plan naming any of these models verifies as `mismatch`, and so does a standing approval from `canary approve` for a config naming one of them, so `canary run` refuses the paid run until you approve the canary again with `canary approve`; a pending `retirement-pr` approval comment for such a plan no longer matches either, so use the new `plan=<8 hex>` from the next `retirement-pr` run. Record receipts again with `--dry-run --approval-receipt --replace-approval-receipt`. See [current snapshots](docs/guides/current-snapshots.md).

- Meta's `muse-spark-1.3-contributor` and `muse-spark-1.2-contributor` now have bundled retirement rows: Meta's [pricing page](https://dev.meta.ai/docs/pricing-rate-limits) says both are removed from Model API on 2026-12-16 (8am PT) and names `muse-spark-1.3` and `muse-spark-1.2` as the replacements, billed at Standard rates. A Muse Code subscription is not affected. Read on 2026-12-15, together with the six bundled `meta` prices, which are unchanged and re-dated. Breaking: the retirement verdict for these two IDs is `retiring` (inconclusive) until the removal day and `retired` (fail) from 2026-12-16, where it was `unknown`, so `--doctor`, `--dry-run` and `migrate` fail or exit 3 with `--ci` for configs naming them, `--audit-source --ci` does the same for the IDs it finds, and a CI record attested before this change for a config naming one of them becomes `superseded`, so `gate` (CLI and MCP) exits 1 and `verify` exits 3 where both passed; the snapshot's row count goes from 191 to 193 and `providers` now lists `meta`, and the six `meta` price rows carry a new review date, so saved plans, approval receipts and standing approvals from `canary approve` verify as `mismatch`, and a pending `retirement-pr` approval comment no longer matches its plan. Record receipts again with `--dry-run --approval-receipt --replace-approval-receipt`, approve the canary again with `canary approve`, and use the new `plan=<8 hex>` from the next `retirement-pr` run. See [retirements](docs/guides/retirements.md) and [native providers](docs/guides/native-providers.md).

- The twelve bundled `openai` retirement rows for `gpt-5`, `gpt-5-mini`, `gpt-5-nano`, `gpt-5-pro`, `o3`, `o3-pro` and their dated snapshots now say `retired`: OpenAI's [deprecations page](https://developers.openai.com/api/docs/deprecations) lists them under past deprecations, shut down on 2026-12-11, with the same replacements (`gpt-6.2-sol`, `gpt-6.1-terra`, `gpt-6-luna`; none recorded for the two `pro` models). Read on 2026-12-16. The verdict for these IDs was already `retired` (fail) from 2026-12-11; the row status and its `retirement_date` and `replacement` fields now agree with the page. Breaking: the review date of these rows and the retirement snapshot date move to 2026-12-16, and the snapshot date is part of every plan, so a plan fingerprint changes for every config, not only those naming these models: an approval receipt recorded before this release verifies as `mismatch`, and so does a standing approval from `canary approve`, so `canary run` refuses the paid run until you approve the canary again with `canary approve`; a pending `retirement-pr` approval comment no longer matches its plan, so use the new `plan=<8 hex>` from the next `retirement-pr` run. Record receipts again with `--dry-run --approval-receipt --replace-approval-receipt`. See [retirements](docs/guides/retirements.md).

### Internal

- The maintainer source-watch script now refuses a redirect to a non-`https` URL on every hop. The MCP stdio redaction, the version check and the paid-run gate, the private-host guard and the Action retirement stub now have tests.

## 2.31.0 - 2026-12-14

### Fixed

- Two `models` entries with the same provider and model are now both planned, priced and run when their `name`s differ, and the plan, the result and the report list each one; `--dry-run` and a run agree. Two entries with the same provider, model and `name` (default: the model ID) are now refused with one `error:` line naming both (exit 2) before any request, in every benchmark mode, `canary` and the MCP `validate_config`, `dry_run_plan`, `migrate_plan` and `run_preflight` tools; `gate` reports `undecided` with `config_error` (CLI exit 3). A `discovery` row that repeats a planned model is still skipped and now adds a `discovery_duplicate` configuration warning, and `owner_price_ignored` warnings, pricing coverage rows and smoke eligibility rows gain `name`. `models approve` refuses a provider and model that the result holds more than once, with one `error:` line naming each entry (exit 2), and the `--approve-to` offer leaves such entries out and names them; add the one you want to the approved config by hand. `--replay` gives each entry its own recorded price, and the `Models:` line, the report rows and the interactive model list add ` (name)` for entries that share a model. Breaking: every entry after the first used to be dropped without a warning, so such a config exited 0 and ran one entry. It now plans more requests and cost, so an approval receipt written for the old plan no longer matches it and `gate` blocks a record made for the old routes with `routes_changed` (exit 1); with the same `name` it exits 2 (`gate`: 3, `config_error`). Give each entry a distinct `name`. See [configuration schema](docs/reference/configuration-schema.md).

- `--changed-since` now accepts the JSON list that `--catalog` prints (and still `{"models": [...]}`), so a catalog can be fed back to run only the new models. Before, that list ended in an `AttributeError` traceback (exit 1). Any other shape exits 2 with one `error:` line. Breaking: `{}`, `{"models": {}}`, `{"models": ""}`, and a `{"models": [...]}` object with an entry whose `model` or `provider` is a number, boolean or `null` used to run every model with exit 0 and now exit 2; a list- or object-valued `model` or `provider`, and such an entry in a bare list, ended in a traceback (exit 1) and now also exit 2. Pass the `--catalog` list or `{"models": [...]}` with string `model` and `provider` values. See [CLI reference](docs/reference/cli.md).

- The plan and the `max_estimated_cost_usd` cap now include a top-level `cache_write_input_cost_per_million` on any row that has `pricing_tiers` and no tier write rate, as the run bills it: a bundled row (for example `gpt-5.5`) with an owner write rate, or an owner-priced row with its own `pricing_tiers` (for example tiers 5/30 up to 272,000 input tokens, then 10/45, with a write rate of 100). Breaking: for a 20,000-character prompt with 16 output tokens, 2 attempts and a write rate of 100 per million, the plan said an estimated `0.02548` and a maximum of `0.05096`; it now says `0.50048` and `1.00096`. A `max_estimated_cost_usd` between the two used to pass: `--dry-run` exited 0 and `canary approve` recorded an approval; both now exit 2 with `estimated cost ... exceeds max_estimated_cost_usd` before any request, and `canary approve` records nothing. The same refusal now stops a benchmark run, the interactive consent step, `canary run`, a `--migration-check` smoke run and the MCP `run_preflight` live run before any request, and the MCP `dry_run_plan` tool reports the higher plan. Rows without tiers, rows whose tiers state a write rate, and write rates below the input rate are unchanged. See [pricing and safety](docs/guides/pricing-and-safety.md).

- A `concurrency` below 1, or one that is not an integer, is now rejected at config validation, so the benchmark command in every mode (including `--dry-run`, `--doctor`, `--contract-check`, `--change-plan`, `--smoke` and `--migration-check`) and a run stop with one `error:` line naming `concurrency` (exit 2) before any request, and the MCP `validate_config`, `dry_run_plan`, `migrate_plan` and `run_preflight` tools return an error. Before, a run of the top-level prompt sent its warmups and then failed with `max_workers must be greater than 0` without saving a result. Breaking: a config with `concurrency` 0 or below made `--dry-run`, `--doctor`, `--contract-check` and `--change-plan` exit 0, a `canary approve` recorded an approval, and runs that select test profiles (`profiles`, `--tests`, `--profiles`) or use `--smoke` or `--migration-check` completed; all of these now exit 2 before any request, and `canary approve` and `canary run` exit 2 and record nothing. `gate` (CLI and MCP) now reports `undecided` with `config_error` for such a config (the CLI exiting 3), where a matching record could pass. Set `concurrency` to 1 or more. See [configuration schema](docs/reference/configuration-schema.md).

- A tool parameter `type` or a `validation_fixtures[].expect` given as a list (for example `"type": ["string", "null"]`) is now a config error that names the field, such as `tools[0].parameters.properties.a.type must be a supported JSON Schema type`. Breaking: the benchmark command in every mode (`--contract-check`, `--dry-run`, `--doctor` and a run) ended in a `TypeError: unhashable type: 'list'` traceback with exit 1 and now exits 2 with one `error:` line. `canary approve` (still exit 2), `gate` (still `config_error`, exit 3) and the MCP `validate_config`, `dry_run_plan` and `migrate_plan` tools keep their outcome and now name the field; `canary approve` and the MCP tools said `unhashable type: 'list'`, and `gate` said the file is not a benchmark configuration. Use a single supported type string. See [configuration schema](docs/reference/configuration-schema.md).

- `pricing-refresh` now resolves `aliases` in `models`, so a config that uses alias names no longer ends in a traceback (exit 1). It prices the resolved rows, and `--write` puts the refreshed prices into `aliases.<name>` and keeps the alias names in `models`. A bad alias (not an object with `model`) is a one-line config error (exit 2). Presets are not applied. Breaking: a valid alias config that crashed with exit 1 now exits 0 with pricing coverage, and `--write` now rewrites the file. See [CLI reference](docs/reference/cli.md).

- The GitHub Action now waits about 10 minutes (30 attempts, 20 s apart) for PyPI to serve the pinned `package-version` before it fails, so a just-published version no longer needs a manual re-run. A version PyPI never serves still fails with `PyPI does not yet serve llm-preflight==<version>`. See [GitHub Action](docs/automation/github-action.md).

- An invalid `validation.regex` is now rejected at config validation, so `--dry-run`, `--doctor` and a run stop with one `error:` line (exit 2) before any request, and the MCP `validate_config` tool returns a config error. Before, the pattern was first compiled after every request had been sent, and the run ended in a traceback with exit 1. Breaking: a config with an invalid regex made `--dry-run` and `--doctor` exit 0 and the run exit 1 after it sent every request, and `canary approve` recorded an approval. The benchmark command in every mode now exits 2 before any request, `canary approve` exits 2 and records nothing, and `gate` (CLI and MCP) reports `undecided` with `config_error`, the CLI exiting 3 where it exited 1. The MCP `validate_config`, `dry_run_plan`, `migrate_plan` and `run_preflight` tools return an error. See [configuration schema](docs/reference/configuration-schema.md).

- A stream that ends without a `finish_reason` is now a failed request on every Chat Completions route (`openai`, `openrouter`, `xai`, `deepseek`, `qwen`, `openai_compatible`) and on every `zai` model, as it already was for Anthropic, Gemini and `glm-5.3-flash`. Before, such a cut-off stream was `inconclusive` (exit 3), or a pass priced at one output token when the provider reported usage on every chunk. Breaking: a run that passed or was inconclusive on a stream with no `finish_reason`, including one from a custom `openai_compatible` server that never sends it, now fails with `provider stream ended before a complete response` (`api_failure`, exit 1), with unknown tokens and cost. A `length` or `content_filter` stop is unchanged. See [results](docs/reference/results.md).

- `benchmark.auto.example.json` no longer selects models that are retired or shut down by the end of January 2027: `gemini-4-argon` (shuts down on 2026-12-15; its replacement `gemini-4-carbon` stays) and `gpt-4.1`, `gpt-4.1-mini` and `gpt-4.1-nano`. With the old list, `--ci` exits 1 from 2026-12-15 for `gemini-4-argon` and from 2027-01-14 for `gpt-4.1` and `gpt-4.1-mini`.

- On Windows, a benchmark run, a `--no-save` run and catalog watch probes now stop with a one-line error (exit 2) saying file locking needs Linux or macOS, instead of a Python traceback before the first request. A `canary run` with an approval ledger reports `inconclusive` with that ledger reason (exit 3 under `--ci`) and sends no request. Supported platforms are Linux and macOS (use WSL on Windows); the package no longer declares `OS Independent`. See [CLI reference](docs/reference/cli.md).

- A model route or `discovery` source that sends a credential now requires an `https` `base_url`. Breaking: a model or discovery source with `api_key_env`, or a credential header such as `Authorization` or `X-Api-Key` under `headers` (a name containing `auth`, `key`, `token`, `secret`, `password` or `cookie`), and a public `http://` `base_url` used to send the key in clear text. The error names the field (`api_key_env` or `headers.<name>`). For a model route, `--dry-run`, the plan stage of an interactive run, `canary approve`, `canary run` and the MCP `dry_run_plan` tool now stop with a config error (exit 2) before any request, a non-interactive live run fails that model before any request and exits 1, and `--doctor` does not check it. Every command that resolves `discovery` sources refuses such a source before any request: the benchmark, `--dry-run`, `--catalog` and `--pricing-check` exit 2, the MCP tools `validate_config` and `dry_run_plan` return an error, and `--doctor` reports a failed check (exit 1). Change the `base_url` to `https`. A route with no credential keeps working over `http`. See [configuration](docs/reference/configuration.md).

- `catalog init` now refuses a symbolic link at `.gitignore`, live or dangling, in any directory, with exit 2 and before it writes anything. Before, a directory that already held other files wrote through the link, so git did not read the ignore file, `.env.production` stayed visible to git and the command still exited 0. Breaking: an invocation that succeeded with a symlinked `.gitignore` now exits 2; replace the link with a regular file. See [CLI reference](docs/reference/cli.md).

- `canary run` now checks the request and cost caps (`max_requests`, `max_estimated_cost_usd`) against the `--tests` selection it runs, as a normal run does. Before, it checked the config's default selection. Breaking: an approved `--tests` selection within the caps that exited 2 with `possible requests N exceed max_requests M` (N counted the default selection) now runs, and its exit code follows the report as for any canary run (with `--ci`: 0 stable, 1 drift, 3 inconclusive; otherwise 0), and a `--tests` selection over a cap that ran on a mock route because the default selection was within it now exits 2 before any request. Paid overspend was already blocked by `canary approve`. See [CLI reference](docs/reference/cli.md).

### Internal

- The release classifier now rejects a release whose new version section of `CHANGELOG.md` contains a breaking-change entry, so a data-only release with one (for example a price correction) keeps the maintainer's `tag` instead of publishing automatically. See [releases](docs/development/releases.md).

## 2.30.0 - 2026-12-12

### Changed

- Measured `gpt-6.3-astra` on 2026-12-12 (eight cases, same cases as 2026-10-29): 8/8 valid, $0.008304, mean latency 1.951s. The README table, [comparison guide](docs/guides/observed-model-comparison.md#2026-12-12-gpt-63-astra) and results image now show 33 models; 257 of 264 checks passed and 30 models passed all eight.

### Added

- `gpt-6.3-astra` now has an official snapshot price, so a smoke or dry run reports a cost instead of "missing price" (USD per million tokens, input / output / cached input / 30-minute cache write, up to 272,000 input tokens): 8.00 / 40.00 / 0.40 / 10.00; above that, 16.00 / 60.00 / 0.80 / 20.00. It is rated tier 1 in the model importance list. Like the other GPT-6 models it omits `temperature`, accepts only the standard service tier and 30-minute cache retention, and requires a completed response status. Saved plans for this model change once because it is now priced. Breaking: for a config naming `gpt-6.3-astra`, `--pricing-check` now exits 0 where it exited 1, and `--dry-run` exits 0 where it exited 2 when the config sets `require_current_pricing` or `max_estimated_cost_usd`. A config that sets `service_tier` other than `default`, `standard` or `auto`, or `prompt_cache_retention` other than `30m`, now makes `--dry-run` exit 2 where it exited 0 (a config that also sets a cost cap or `require_current_pricing` already exited 2) and `--doctor` exit 1 where it exited 0, and a run stops before any request; remove that setting, then record approval receipts again with `--dry-run --approval-receipt --replace-approval-receipt`. A config that sets `model`, `messages`, `stream` or `stream_options` in `provider_options` for `gpt-6.3-astra` on the Chat adapter (no `adapter`, or `openai_compatible_chat`) now makes `--dry-run` exit 2 where it exited 0 and `--doctor` exit 1 where it exited 0, and a run stops before any request; remove those keys (the Responses adapter already refused them). An approval receipt recorded before this change for a config naming `gpt-6.3-astra` with no cost cap and no `require_current_pricing` now fails `--dry-run --verify-approval-receipt` with `mismatch` (exit 1 where it exited 0) because the plan is now priced; record it again with `--replace-approval-receipt`. `gate` (CLI and MCP) now returns `routes_changed` (exit 1 where it exited 0) for a passing CI record attested before this change for a config naming `gpt-6.3-astra` with owner prices, because the route fingerprint now records that `temperature` is not sent; attest a new CI record. A Responses reply for this model without a `status` now fails the request.

- A Claude Code plugin. When a turn ends with changes to a model ID, prompt, schema or tool definition, its hook runs `--change-plan` and, when your config declares fixtures or tools, `--contract-check`, then tells you which no-spend checks to run. A failing contract check blocks the turn once so Claude can fix it. The hook sends no provider request and approves nothing. Install it with `claude plugin marketplace add feronovak/llm-preflight` and `claude plugin install llm-preflight@llm-preflight`. See [Claude Code plugin](docs/automation/claude-code-plugin.md).

### Fixed

- `--change-plan` with `--env NAME` now prints the recommended `--doctor`, `--contract-check` and `--dry-run` commands with `--env NAME`. Before, they ran the base config, so a contract check that fails for that environment's fixtures could pass. See [CLI reference](docs/reference/cli.md).
- `retirement-pr` no longer treats a contract row of another provider as covered by the smoke. A row is now matched by the retiring ID it names, whatever its provider, under `models`, `aliases` and `environments.<name>.models`, and counts as covered only when the smoke tests it under its own provider and route. A line whose row has prices or other overrides is left unchanged with `contract_row_has_overrides`, and one whose row is not tested (another provider, no `provider`, a custom `base_url`) with the new `contract_row_not_covered`; the verdict is `inconclusive` and no approval line is offered. Breaking: a run that offered an approval line or reported `pass` for such a contract is now `inconclusive` (a draft pull request), where before the merged config could price the replacement at the retired model's rates. See [`retirement-pr`](docs/reference/cli.md) and [the retirement fix pull request](docs/guides/retirement-fix-pr.md).
- Owner `pricing_tiers` on an official-snapshot row whose bundled price has no tiers (for example `gpt-4.1`) are now dropped, and `--dry-run` and `--doctor` warn with `owner_price_ignored`. Before, the tiers overrode the official price while the row was still labelled `official snapshot`, so a tier priced at 0 made estimates, `maximum_estimated_cost_usd` and cost caps read 0. Breaking: a config that sets `pricing_tiers` on such a row and does not set both `input_cost_per_million` and `output_cost_per_million` is affected, and so is a config written by `pricing-refresh --write`, which has both prices, `pricing_metadata.source: official snapshot` and your tiers; only the first case shows the warning, the second shows none. For both, estimates, reported cost and `pricing_fingerprint` now use the official rates; `--dry-run` with `max_estimated_cost_usd` exits 2 where it exited 0 when the official-rate estimate is over the cap, a live run, `canary run` and the MCP live run tool with such a cap are refused before any request, and approval receipts and standing approvals recorded for these plans verify as `mismatch`; record receipts again with `--dry-run --approval-receipt --replace-approval-receipt`. `pricing-refresh --write` also no longer writes `pricing_tiers` for such a row, so tiers you had saved in the config are lost. To keep your own tiers, set both prices on the model with a `pricing_metadata` whose `source` is not `official snapshot` (for example `user override`) and whose `as_of` is a review date, or remove `pricing_metadata` from the model. See [pricing and safety](docs/guides/pricing-and-safety.md).
- Gemini 4 cache writes now cost 1.25 times the input rate from 2027-01-12, as Google's pricing page announces: `gemini-4-argon`, `gemini-4-carbon`, `gemini-4-hydrogen` and `gemini-4-neon` get a cache-write rate (5.00, 5.00, 1.875 and 3.75 per million tokens) on that date, and `--dry-run` plans and cost caps price input at it. Gemini does not report how many tokens were written. Breaking: from 2027-01-12 a paid Gemini 4 request with uncached input and no reported write count has an unknown cost, so a run that passed now has `cost_confidence` `partial` or `unknown`, lists the model in `unpriced_models` and is `inconclusive`; a `--dry-run` cost estimate and `maximum_estimated_cost_usd` rise by up to 25% on uncached input, so approval receipts and standing approvals recorded before that date for Gemini 4 plans verify as `mismatch`. Set `input_cost_per_million` at the write rate (5.00, 5.00, 1.875 or 3.75) and `output_cost_per_million` on the model to keep the run priced: your own prices keep the run priced only without a `cache_write_input_cost_per_million` on the model or in a `pricing_tiers` entry: a write rate you set does not make the unreported write count known, so such a model has the same unknown cost, and Google bills writes at 1.25 times input, so input at the write rate keeps plans and caps an upper bound. Record receipts again with `--dry-run --approval-receipt --replace-approval-receipt`. Gemini 3 models are unchanged. See [current snapshots](docs/guides/current-snapshots.md#gemini-4-and-flash-pricing-transitions).
- A reply the provider reports as refused, cut short or filtered is now a failed request on Anthropic, Chat Completions (`openai`, `openrouter`, `xai`, `deepseek`, `qwen`, `openai_compatible`) and Gemini routes. Before, it could pass the checks when it still had text, except on Claude Fable and Mythos 5.1 and 5.2. Anthropic now accepts only `end_turn` and `stop_sequence`, Chat Completions only `stop` (a missing or empty `finish_reason` is not checked) and Gemini only `STOP`. The request is still priced from its reported usage. Breaking: a run that passed on such a reply now reports `api_failure` and exits 1. An `openai_compatible` server that marks a finished reply with another value, such as `eos_token`, now fails too; the error names the value and no setting overrides it. Such a request is not retried, even when `retry.retry_on` lists `provider_error`. `catalog probe` still records a probe cut at its 32-token limit as `text-ready`, where it did before. See [results](docs/reference/results.md).
- A request for more than one completion is now refused on every route, before any request: `n` or `best_of` in `request.provider_options`, and `generationConfig.candidateCount` on `gemini`, must be absent or 1, and the snake_case `generationConfig.candidate_count` is refused. Breaking: `n` and `best_of` were sent in the request body on every route that merges `provider_options` into it: the chat routes of `openai`, `openrouter`, `xai`, `openai_compatible`, `deepseek`, `qwen`, `zai`, `mistral`, `minimax`, `cohere`, `foundry` and `bedrock` (`moonshot` and `meta` already refused `n`, not `best_of`), `adapter: openai_responses` on any provider but `openai`, `anthropic` and `gemini` (also `candidateCount`), while `--dry-run` and `max_estimated_cost_usd` priced one completion, so a run could cost several times the cap and the checked text could mix several answers. A config with such a value now stops with a config error: remove it. See [configuration](docs/reference/configuration.md).
- `max_tokens`, `max_completion_tokens` and `max_output_tokens` in `request.provider_options` are now refused on every route, before any request. Breaking: on the chat routes of `openai` (except GPT-6), `openrouter`, `xai`, `anthropic` (except Fable and Mythos 5.1 and 5.2) and `openai_compatible` (also a model with no `provider`), and with `adapter: openai_responses` on any provider but `openai`, such a key used to change the limit sent to the provider while `--dry-run` and `max_estimated_cost_usd` still priced `request.max_output_tokens`, so a run could cost far more than the cap. A config with one of these keys now stops with a config error: move the value to `request.max_output_tokens`, and use the model key `max_tokens_parameter` if the field name matters. On `gemini`, a `generationConfig.maxOutputTokens` that differs from `request.max_output_tokens` is refused: before, `--dry-run` accepted it and it was refused only when sending. An equal value is still accepted. A `generationConfig` that is not an object is refused. Breaking: `generation_config` and `generationConfig.max_output_tokens` are refused whatever their value; use `generationConfig` and `request.max_output_tokens`. See [configuration](docs/reference/configuration.md).
- A cut-off Anthropic or Gemini stream is now a failed request. Before, a connection that dropped after some text could pass the checks and be priced from partial usage, far below the real cost (for Anthropic, one output token). An Anthropic stream must now contain both `message_delta` and `message_stop` on every model (before, only Fable and Mythos 5.1 and 5.2 required `message_stop`, and no model required `message_delta`), and a Gemini stream must carry a `finishReason`; a Gemini response with none, such as a blocked prompt, fails too. Breaking: a run that passed on such a response now reports `api_failure` and fails. See [results](docs/reference/results.md).
- The GitHub Action no longer runs Python files from the checked-out repository. Its steps started Python in the workspace, so a pull request's own `pip/`, `json.py` or `llm_preflight/` was imported and run with the job's provider key and signing token. Every step that runs Python now sets `PYTHONSAFEPATH` and ignores the job's `PYTHONPATH`, so a job that relied on `PYTHONPATH` to reach these steps no longer does. Inputs, outputs and workspace-relative paths are unchanged. See [GitHub Action](docs/automation/github-action.md#proof-of-preflight).
- A negative `warmups`, `repetitions` or `suite_repetitions` is now a config error. Breaking: a negative `warmups` or `repetitions` made `--dry-run` and the request and cost caps count fewer requests than the run sent, down to 0, so a run over `max_requests` or `max_estimated_cost_usd` was sent and could pass. The benchmark command in every mode (`--dry-run`, `--doctor`, live, interactive, with or without `--env`), `canary approve`, `canary run` and the MCP `validate_config`, `dry_run_plan`, `migrate_plan` and `run_preflight` tools now reject the value, name the field and send no request; these CLI commands exit 2. `gate` (CLI and MCP) reports such a config as `undecided` with `config_error`, and the CLI exits 3. A `null` or non-finite count is rejected the same way. Zero stays valid. See [configuration schema](docs/reference/configuration-schema.md).
- `--replay` no longer sends your provider key to any host a result file names. Breaking: a replay whose result names an unmasked `base_url` that is neither a public provider route nor a `base_url` in the config at an absolute `source_config_path` now exits 2 before any env file is read or request is sent; before, it ran against that route. This affects results saved before 2.24.0 with a custom route, and results with a host-only custom route such as `http://localhost:11434`, when their config is gone, moved or no longer names the route. A recorded `source_config_path` that now leads through a symbolic link is not read without the flag, so masked routes are no longer restored from it (exit 2) and no `headers` are taken from it. If you trust the file, pass `--trust-result-routes` to replay it as before. Also breaking: without the flag, a replay no longer loads an env file from a place only the result names. The `.env.production` (or `env_file`) beside `source_config_path` is loaded only when the config there can be read under the same path rule (that config's `env_file` now counts, not the result's), and never one beside the result file; before, such a file was loaded, so a shared result could ship one that sets a proxy. When the config was moved or is reached through a symbolic link, or the result records no path, set the key in your environment or pass `--env-file`. On Windows, a UNC or `\\?\` `source_config_path` (also what a mapped network drive records) is not read without the flag. A masked route in an environment's `discovery` is now refused like a masked model route, also with the flag. See [results](docs/reference/results.md) and the [CLI reference](docs/reference/cli.md).
- The bundled prices of `claude-mythos-5`, `claude-mythos-5-1`, `claude-sonnet-5-5`, `claude-haiku-5-5` and `claude-haiku-4-5-20251001` were re-read against their official overview pages on 2026-12-12 and are unchanged; their review date moves to 2026-12-12 and they become stale on 2027-01-12. Breaking: the review date is part of the priced plan, so an approval receipt recorded before this change for a plan naming any of these models verifies as `mismatch`, and so does a standing approval from `canary approve` for a config naming one of them, so `canary run` refuses the paid run until you approve the canary again with `canary approve`; a pending `retirement-pr` approval comment for such a plan no longer matches either, so use the new `plan=<8 hex>` from the next `retirement-pr` run. Record receipts again with `--dry-run --approval-receipt --replace-approval-receipt`. See [current snapshots](docs/guides/current-snapshots.md).

## 2.29.3 - 2026-12-09

### Added

- A price is bundled for native `muse-ember-1.1` (0.07 input, 0.002 cache read, 0.35 output per million tokens, one rate at any context length; cache writes stay unknown), read on 2026-12-09, and `catalog` discovery now lists the ID as a text candidate. It is the list rate: Meta states the model is free until December 15, 2026, 11:59pm PT, so estimates, reported cost and cost caps are higher than Meta's charge until then. The model has not been tested live. Breaking: for a config naming this ID without its own price, `--pricing-check` exits 0 where it exited 1 for the unknown price (when its other models are priced); `--dry-run` with `max_estimated_cost_usd` or `require_current_pricing` now exits 0 where it exited 2 (unless the estimate is over the cap); a live run (`llm-preflight CONFIG`, its interactive consent, the live MCP run tool and `canary run`) with either set, which was refused with no request sent, now sends billable requests when the key is set and the worst-case cost is under the cap; `canary approve` for such a config, with or without a cap, which exited 2, now exits 0 and writes a standing approval that lets `canary run` send billable requests; and an approval receipt recorded before this change for a plan without a cost cap verifies as `mismatch`, because the plan is now priced. Record receipts again with `--dry-run --approval-receipt --replace-approval-receipt`. See [current snapshots](docs/guides/current-snapshots.md) and [native provider checks](docs/guides/native-providers.md).

### Fixed

- Mistral's `codestral-2501` now has a retirement row: the [model list](https://docs.mistral.ai/models), read on 2026-12-09, shows it retired on 2025-11-30. No replacement is recorded, because the model the page names (`codestral-2508`) is itself deprecated. Breaking: the retirement verdict for this ID is `retired` (fail), where it was `unknown`, so for a config naming it `--doctor`, with or without `--ci`, `--dry-run --ci` and `migrate --ci` exit 1 where they exited 0 (`--dry-run` and `migrate` without `--ci` still exit 0), and an existing passing CI record for such a config becomes `superseded`, so `gate` (CLI and MCP) exits 1 and `verify` exits 3 where both passed. `--audit-source` does not read Codestral IDs and is unchanged. For every config, the snapshot's row count goes from 190 to 191 and `newest_as_of` from 2026-12-07 to 2026-12-09, so saved plans, approval receipts and standing approvals from `canary approve` verify as `mismatch`, and a pending `retirement-pr` approval comment no longer matches its plan. Record receipts again with `--dry-run --approval-receipt --replace-approval-receipt`, approve the canary again with `canary approve`, and use the new `plan=<8 hex>` from the next `retirement-pr` run. See [retirements](docs/guides/retirements.md).

## 2.29.2 - 2026-12-08

### Changed

- Measured `glm-5.4` on 2026-12-08 (eight cases, same cases as 2026-10-29): 8/8 valid, $0.001323, mean latency 1.170s. The README table, [comparison guide](docs/guides/observed-model-comparison.md#2026-12-08-glm-54) and results image now show 32 models; 249 of 256 checks passed and 29 models passed all eight.

### Fixed

- `gpt-5.5`, `gpt-5.4-mini`, `gpt-5.4-nano`, `gpt-4.1`, `gpt-4.1-mini` and `gpt-4.1-nano` accepted any `service_tier` and priced it at standard rates, so estimates, reported cost and cost caps could be too low (`priority`) or too high (`flex`). As on GPT-5.6 and GPT-6, every OpenAI model with a bundled price now refuses a `service_tier` other than `default`, `standard` or `auto` before any request, on both OpenAI adapters. This includes an explicit `null`, a value set through `provider_options.all` or flat keys, and an entry with its own prices or a custom `base_url`; one such entry stops the whole run. Breaking: for a config with a refused value on one of these six IDs, `flex` included, `--dry-run` (also with `--verify-approval-receipt`, which reports no `mismatch`; on the Chat Completions adapter also with `--tests agent-smoke --smoke`) and `canary approve` now exit 2 where they exited 0, and no approval is written; `--dry-run --ci` exits 2 also where it exited 3 for a deprecated ID or 1 for the retired `gpt-4.1-nano`; `canary run` exits 2 with or without a standing approval, where it reported a verdict (exit 0, or with `--ci` 0, 1 or 3); `--doctor`, with or without `--ci`, fails the model (exit 1); a live run, an interactive run and the live MCP run tool refuse it with no request sent (CLI exit 2); the MCP `validate_config` tool returns `ok: false` and `dry_run_plan` returns a tool error. A `provider_options.openai` or `provider_options.all` section that is not an object is now refused before planning on these IDs too. Breaking: on the Chat Completions adapter the exit codes and MCP results change as listed above for a refused value, except that 2.29.1 never sent such a request: a live run exited 1 with failed samples and now exits 2, and the live MCP run tool returned those failed samples and now returns a tool error. The `openai_responses` adapter already refused such a section and is unchanged. Remove or correct the section, and remove a refused setting or use an allowed value. `--pricing-check`, `gate`, `verify` and `attest` do not run this check, so an existing passing record for such a config still passes until it goes stale. Configs that omit `service_tier` or use an allowed value, and their receipts and approvals, are unaffected, as are IDs without a bundled price (such as dated IDs) and the `openai_compatible` provider. `prompt_cache_retention` on these six IDs is unchanged. See the [configuration reference](docs/reference/configuration.md).

## 2.29.1 - 2026-12-07

### Changed

- The bundled price rows, retirement rows and example overrides last reviewed from 2026-11-21 to 2026-11-27 were re-read from their official pages on 2026-12-07 and re-dated: 55 price rows, 114 retirement rows and the overrides in [`examples/native-chinese-smoke.json`](examples/native-chinese-smoke.json) and [`examples/glm-5.3-openrouter-comparison.json`](examples/glm-5.3-openrouter-comparison.json). The ten rows that would have gone stale first after 2026-12-22 (`claude-haiku-4-5-20251001` and `claude-opus-4-8` on 2026-12-24, `mai-thinking-1` on 2026-12-27, seven xAI price rows on 2026-12-28) are unchanged. Three prices change: the `gemini-4-argon` and `gemini-4-carbon` base rows now hold the listed 4.00 input, 20.00 output and 0.20 cached input per million tokens (the same rates already applied from 2026-12-01 as a scheduled change), and the GLM example's OpenRouter Relace route is 0.0698 input and 1.32 output (was 0.0703 and 4.3843; cache read stays 0.0703), so its maximum estimate falls from $0.0359952028 to $0.0108918952. All re-dated rows stay fresh through 2027-01-06: from 2026-12-22 strict pricing no longer blocks them and `--ci` no longer exits 3 for their staleness; retiring models, `mai-thinking-1` included, still exit 3 and retired models 1. The whole retirement snapshot's `valid_until` is now 2027-01-01 (was 2026-12-21). Breaking: every approval receipt recorded before this change, for mock plans too, verifies as `mismatch` (`--dry-run --verify-approval-receipt` exits 1 where it exited 0, and `migrate --run` refuses), because `newest_as_of` is now 2026-12-07 and `oldest_as_of` 2026-12-02; standing approvals from `canary approve` are void; and a pending `retirement-pr` approval comment no longer matches its plan. Record receipts again with `--dry-run --approval-receipt --replace-approval-receipt`, approve the canary again with `canary approve`, and use the new `plan=<8 hex>` from the next `retirement-pr` run. The re-dating itself leaves `gate` and `verify` verdicts unchanged and moves only the reported snapshot date. See [current snapshots](docs/guides/current-snapshots.md) and [retirements](docs/guides/retirements.md).

### Fixed

- The bare OpenAI IDs `gpt-5`, `gpt-5-mini`, `gpt-5-nano`, `gpt-5-pro`, `o3` and `o3-pro` now have retirement rows: OpenAI's [deprecations page](https://developers.openai.com/api/docs/deprecations), read on 2026-12-07, lists each with the shutdown date 2026-12-11. Replacements are `gpt-6.2-sol` for `gpt-5` and `o3`, `gpt-6.1-terra` for `gpt-5-mini` and `gpt-6-luna` for `gpt-5-nano`; the two pro IDs name none, because the page's replacement needs a reasoning mode. Breaking: these IDs were `alias_unmapped` (inconclusive), also after the shutdown date. Until 2026-12-10 they are `retiring`: `--ci` still exits 3, `migrate` reports `candidate` or `no_named_replacement` instead of `alias_unmapped`, and `retirement-pr` treats them as affected IDs. From 2026-12-11 they are `retired`: `--doctor --ci`, `--dry-run --ci`, `--audit-source --ci` and `migrate --ci` exit 1 where they exited 3, `--doctor` without `--ci` exits 1 where it exited 0 (the Action's default `--doctor --json` step fails), and a CI record for a config naming one of them becomes `superseded`, so `gate` (CLI and MCP) exits 1 and `verify` exits 3 where both passed on a fresh passing record. See [retirements](docs/guides/retirements.md).
- `gpt-5.6-luna`, `gpt-5.6-terra`, `gpt-5.6-sol` and `gpt-5.6-cyber` are priced at standard service-tier and 30-minute cache-write rates only, but accepted other settings and priced them at those rates. As for GPT-6, a `service_tier` other than `default`, `standard` or `auto`, or a `prompt_cache_retention` other than `30m`, is now refused before any request. This includes an explicit `null`, a value set through `provider_options.all` or flat keys, and a model with its own prices; one such entry stops the whole run. Breaking: for a config with a refused value, `--dry-run` (also with `--verify-approval-receipt`, which reports no `mismatch`), `canary approve`, and `migrate --output` or `retirement-pr --config` whose replacement is such an entry, now exit 2 where they exited 0, and write no approval, candidate or edit; `canary run` exits 2 with or without a valid standing approval (also an expired one, or no ledger), where it reported a verdict (exit 0, or with `--ci` 0, 1 or 3); `--doctor` fails the model (exit 1); a live run, an interactive run and the live MCP run tool refuse it with no request sent (CLI exit 2); the MCP `validate_config` tool returns `ok: false` and `dry_run_plan` returns a tool error. Remove the setting or use an allowed value. `--pricing-check`, `migrate` without `--output`, `gate`, `verify` and `attest` do not run this check, so an existing passing record for such a config still passes until it goes stale. This refusal does not affect configs that omit both settings or use allowed values, nor their receipts and approvals; the row re-dating under Changed does void earlier receipts and standing approvals. See the [configuration reference](docs/reference/configuration.md).
- On GPT-6 models, a list or object as `service_tier` crashed with a `TypeError`; it now gets the normal service-tier refusal: `--dry-run` and live runs exit 2, and `--doctor` fails the model (exit 1). See the [configuration reference](docs/reference/configuration.md).

## 2.29.0 - 2026-12-05

### Added

- Prices are bundled for `claude-mythos-5` (10.00 input, 1.00 cache read, 50.00 output; Anthropic's published cache-write rates are deliberately not bundled; access is limited to verified organizations) and native `qwen4-35b-a3b` (0.06 input, 0.36 output, Singapore/International list rate; cache prices stay unknown), read on 2026-12-05. Breaking: for a config naming either ID without its own price, `--pricing-check` exits 0 where it exited 1 for the unknown price (when its other models are priced); `--dry-run` with `max_estimated_cost_usd` or `require_current_pricing` now exits 0 where it exited 2 (unless the estimate is over the cap); a live run (`llm-preflight CONFIG`, its interactive consent, the live MCP run tool and `canary run`) with either set, which was refused with no request sent, now sends paid requests when the key is set and the worst-case cost is under the cap; `canary approve` for such a config, with or without a cap, which exited 2, now exits 0 and writes a standing approval that lets `canary run` send paid requests; and an approval receipt recorded before this change for a plan without a cost cap verifies as `mismatch`, because the plan is now priced. Record receipts again with `--dry-run --approval-receipt --replace-approval-receipt`. See [current snapshots](docs/guides/current-snapshots.md).
- New native `meta` provider for the Meta Model API: `provider: "meta"` runs Muse text models over Chat Completions at `https://api.meta.ai/v1`, with the key read from `MODEL_API_KEY`. It works in `--contract-check`, `--pricing-check`, `--dry-run`, `--doctor`, live runs, the MCP validation tools and `--interactive`. Preflight refuses, before any spend, `stop`, `n` above 1, `logprobs`, the presence and frequency penalties, `reasoning_effort: none`, hosted `web_search` and image input. Bundled official prices (read on 2026-12-02) cover `muse-wonder-1.0`, `muse-spark-1.3`, `muse-spark-1.2`, `muse-spark-1.1` and `muse-ember-1.0`; Ember's higher rate applies to the whole request above 200,000 input tokens, cache reads are priced, cache writes stay unknown, and a price applies only on `api.meta.ai`. The Contributor IDs have no price and report an unknown price. `catalog init` gains a `meta` source (`^muse-`), `--audit-source` recognises `muse-` and `meta/` model IDs, and Meta API keys of the form `LLM_<number>_<secret>` are masked in output. Covered by mocked fixtures only; no live request has been made. See [native provider checks](docs/guides/native-providers.md) and [current snapshots](docs/guides/current-snapshots.md).

### Changed

- The `kimi-k3.1-pro` and `kimi-k3.1-pro-highspeed` price rows were re-read from Moonshot's [pricing page](https://platform.kimi.ai/docs/pricing/chat) on 2026-12-05; prices are unchanged and the rows now become stale on 2027-01-05 (was 2026-12-19). Breaking: approval receipts recorded for a plan that names either model before this change verify as `mismatch` (`--dry-run --verify-approval-receipt` exits 1 where it exited 0), because the pricing review date is part of the plan; record them again with `--dry-run --approval-receipt --replace-approval-receipt`.
- Measured `MiniMax-M4` on 2026-12-04 (eight cases, same cases as 2026-10-29): 8/8 valid, $0.001136, mean latency 1.061s. The README table, [comparison guide](docs/guides/observed-model-comparison.md#2026-12-04-minimax-m4) and results image now show 31 models; 241 of 248 checks passed and 28 models passed all eight. A one-request [MiniMax M4 example](examples/minimax-m4.json) is in the [native providers](docs/guides/native-providers.md) route table.

### Fixed

- Saving a `catalog probe` result sets an existing `.llm-preflight/` ledger directory to mode 0700 again (for example from 0755), as 2.27.5 did and 2.28.0 did not. Only a ledger parent named `.llm-preflight` is tightened: another `--ledger PATH` parent and the directories of other private files keep their mode. See the [CLI reference](docs/reference/cli.md).

## 2.28.0 - 2026-12-04

### Added

- A price is bundled for `MiniMax-M4`: 0.80 input, 3.10 output and 0.05 cached input per million tokens, read from MiniMax's [pricing page](https://platform.minimax.io/docs/pricing/overview) on 2026-12-04; the page lists no cache-write price and no input-length tiers for it. Breaking: for a config naming `MiniMax-M4`, `--pricing-check` exits 0 where it exited 1 for the unknown price; `--dry-run` with `max_estimated_cost_usd` or `require_current_pricing` now exits 0 where it exited 2 (unless the estimate is over the cap); a live run (`llm-preflight CONFIG`, its interactive consent, the live MCP run tool and `canary run`) with either set, which was refused with no request sent, now sends paid requests when the key is set and the worst-case cost is under the cap; `canary approve` for such a config without a cap, which exited 2, now writes a standing approval; and an approval receipt recorded before this change for a plan without a cost cap verifies as `mismatch`, because the plan is now priced. Record receipts again with `--dry-run --approval-receipt --replace-approval-receipt`. See [current snapshots](docs/guides/current-snapshots.md).
- `catalog init` and discovery now list `MiniMax-M4` as a `text-candidate`: the MiniMax include filter that `catalog init` writes is `^MiniMax-M[34]` (was `^MiniMax-M3`). An existing workspace keeps its old filter until you run `catalog init --replace`. See [native providers](docs/guides/native-providers.md).
- A native `bedrock` provider calls Amazon Bedrock's `bedrock-runtime` Chat Completions route (`https://bedrock-runtime.<region>.amazonaws.com/openai/v1`) with a Bedrock API key from `AWS_BEARER_TOKEN_BEDROCK`. `model` is an inference-profile ID such as `global.amazon.ergo-1.0`. It is not live-smoked: it is tested with mocked fixtures only, so a real Bedrock endpoint may still reveal differences. `init --template provider`, `init --interactive` and `catalog init` refuse `bedrock` as for `foundry`; copy the new [Ergo on Bedrock example](examples/bedrock-amazon-ergo-1.0.json) and set `base_url`. See [native providers](docs/guides/native-providers.md#amazon-bedrock).
- Amazon Ergo is priced from the AWS [model card](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-amazon-ergo-1-0.html), read on 2026-12-02, for the `global.amazon.ergo-1.0` (1.00 input, 3.00 output, 0.03 cache read, 1.25 cache write per million tokens) and `us.amazon.ergo-1.0` (1.10, 3.30, 0.033, 1.375) profiles, only on a `bedrock-runtime` host. The bare ID and other profiles, such as `eu.`, stay unknown. `amazon.ergo-1.0` is tier 2 in the importance list.
- Bedrock has its own retirement rows, read from the AWS [model lifecycle page](https://docs.aws.amazon.com/bedrock/latest/userguide/model-lifecycle-legacy.html) on 2026-12-02: Claude Sonnet 4.5 (EOL 2027-04-08), Opus 4.5 (2027-05-23), Opus 4.1 (2027-01-08), Sonnet 4 (retired 2026-10-14), 3.7 Sonnet, 3.5 Sonnet v1 and v2, 3 Sonnet and 3 Haiku, and `amazon.ergo-1.0` (Active). AWS dates each Region separately, so `--doctor`, `--dry-run` and `migrate` (also the MCP `migrate_plan` tool) read the Region of `base_url`. A Region the page does not list is `unknown`, never `retired`, and so is a Region-dated model where no Region is known (`--audit-source`, recorded attestations, the `report --format svg` card). No Bedrock row names a replacement, so `migrate` writes no candidate row for one; `migrate --ci` exits 1 for a retired one and 3 for a retiring or stale one. The source scan does not read Bedrock model IDs, so `retirement-pr` neither edits nor lists them. First-party retirement rows and dates are unchanged. See [retirements](docs/guides/retirements.md).

### Changed

- The native providers guide no longer describes the Bedrock `openai_compatible` recipe for Ergo; the `bedrock` provider replaces it. The OpenRouter Ergo example is unchanged.
- Breaking: the retirement snapshot grows from 174 to 184 rows and `providers` now lists `bedrock`, so the plan changes (`newest_as_of` stays 2026-12-03): saved plans, approval receipts and standing approvals from `canary approve` verify as `mismatch`, and a pending `retirement-pr` approval comment no longer matches its plan. Record receipts again with `--dry-run --approval-receipt --replace-approval-receipt`, approve the canary again with `canary approve`, and use the new `plan=<8 hex>` from the next `retirement-pr` run. The `unknown` retirement `next_step` now lists `bedrock`. Existing configs hash as before: no config key is added.

### Fixed

- `MiniMax-M4` requires adaptive thinking, as MiniMax's [chat completion specification](https://platform.minimax.io/docs/api-reference/text/api/openapi-chat-openai.json) states, so `provider_options.minimax.thinking.type: disabled` is now refused before any request. Breaking: for a config naming `MiniMax-M4` with it, `--dry-run` now exits 2 where it exited 0, `--doctor` fails the model (exit 1), and a live run, the MCP tools and interactive runs refuse it as they do for `MiniMax-M3.1-Flash`; the request used to be sent and rejected by the API with HTTP 400. Omit `thinking` or set `adaptive`. `MiniMax-M3` still accepts `disabled`. See [native providers](docs/guides/native-providers.md).
- MCP errors are cleaner. A tool error now names files relative to the workspace root instead of the absolute path, a config file that is not JSON returns `config <path>: not valid JSON: <decoder message> (line L column C)` that names the file instead of a bare `Expecting value`, a `prompt_file` that is not UTF-8 text is named as `prompts[i].prompt_file`, and a batch or non-object message gets JSON-RPC `-32600` instead of `-32700` (an unparseable line keeps `-32700`). See the [MCP guide](docs/automation/mcp.md).
- `canary run` text and markdown reports now show the run-day pricing and retirement status as readable lines, one fact per line (a count line, then one line per model), instead of one-line JSON. `--format json` output is unchanged. See the [canary guide](https://github.com/feronovak/llm-preflight/blob/v2.34.1/docs/guides/canary.md).
- The CLI help and usage output is clearer. `llm-preflight --help` lists the subcommands. `models --help` now prints its own usage and exits 0 (it exited 2 before), and `mcp --help` prints its own usage, and `catalog refresh`, `models approve` and `models remove` show their full command name. A usage or config error now prints one `error:` line instead of the full usage block, with a `run ... --help for usage` hint on usage errors and benchmark config errors, and still exits 2; argument errors of `mcp --workspace` keep the MCP server's own full usage. `--change-plan` followed by a config path says the path was read as the `REF` and how to fix the command. See the [CLI reference](docs/reference/cli.md).
- `--baseline` is now read and checked before any request is sent or file written, so a bad baseline no longer crashes with a traceback (exit 1) after a paid run: a missing, unreadable, invalid or non-result file, or one whose `name`, `success_rate`, `valid_output_rate`, `estimated_cost_usd` or `latency_seconds.p95` has the wrong type, exits 2 with one plain error and the usage hint. `--diff` and `--replay` give the same plain exit 2 for JSON that is not a saved result (they crashed on it), and a clearer message for a missing or invalid file (still exit 2). Breaking: any command given `--baseline` (including `--dry-run`, `--doctor`, `--pricing-check`, `--contract-check`, `--catalog`, `--change-plan`, `--audit-source` and `--diff`) now exits 2 on a bad baseline file, where modes that ignored the file exited 0. `--dry-run --verify-approval-receipt` now ends its text output with `Approval receipt: <state> (<reason>)`, so a mismatch, expired or invalid receipt says why; exit codes and `--json` output are unchanged. The MCP `diff_baseline` tool returns the same plain message. See the [CLI reference](docs/reference/cli.md).
- `catalog init` now keeps its workspace out of git, so the key file and results are not shown by `git status` or committed by mistake: in a new directory, or one holding only workspace files, it writes a `.gitignore` containing `*`; in a directory that already holds your own files (for example `catalog init .`) it adds only the workspace files to `.gitignore` and leaves your files visible. It also creates `watch.json`, `approved.json` and the `.env.production` key file as mode 0600 and a new workspace directory and `results/` as 0700, like `init`. An existing key file is not changed, and a key file linked from a neighbouring `.env.production` keeps that file's mode. Breaking: `catalog init` now refuses a symbolic link at `watch.json` with exit 2 (`watch.json path must not be a symbolic link`) and leaves the link's target alone; it used to write through the link, exit 0. It also refuses a dangling link at `approved.json` (it used to create the target through the link, exit 0) and a dangling `.gitignore` link in a directory that holds only workspace files. `catalog probe` now refuses a symbolic link at its capability ledger (`.llm-preflight/capabilities.json` or `--ledger PATH`) with exit 2 before the confirmation prompt and before any request; it used to send the probe and replace the link with a regular file, exit 0. Replace the link with a regular file, or point `--ledger` at the real file. See the [CLI reference](docs/reference/cli.md).
- `init --template provider` now writes `request.provider_options.mistral.top_p` only into a Mistral starter, so OpenAI, Anthropic and Gemini starters no longer carry an option they never read.
- `--no-save` now creates no `.llm-preflight.run.lock` in the result directory, for a run and for `catalog refresh --test`, and still exits 2 when another run holds that directory's lock. `--interactive --dry-run` prints the run plan once instead of twice, for a run and for `catalog refresh`.
- `--matrix` on a config without test profiles now prints one `prompt` column with each model's pass rate instead of an empty table. See [CLI reference](docs/reference/cli.md).
- Breaking: `--init` combined with `--audit-source` now exits 2 with `--init cannot be combined with --audit-source`; it used to exit 0 and silently create a config.
- Breaking: `--quick TEXT --models provider:model --dry-run` with a provider the tool does not support (for example `foo:bar`) now exits 2 with `unsupported provider 'foo'` and the list of supported providers; it used to exit 0 and print a plan. A `--quick` run without `--dry-run` is unchanged. See [CLI reference](docs/reference/cli.md).

## 2.27.5 - 2026-12-03

### Added

- Cohere prices are bundled for `command-r-plus-08-2024` (2.50 input, 10.00 output per million tokens), and for the deprecated `command-r-03-2024` and its alias `command-r` (0.50 and 1.50), `command-r-plus-04-2024` and its alias `command-r-plus` (3.00 and 15.00) and `command-light` (0.30 and 0.60), read from the legacy-model FAQ on Cohere's [pricing page](https://cohere.com/pricing) on 2026-12-03; the deprecated rates are the page's rates for existing customers and the page gives no shutdown date, so no retirement row exists. Breaking: for a config naming one of these six models, `--pricing-check` exits 0 where it exited 1 for the unknown price; `--dry-run` with `max_estimated_cost_usd` or `require_current_pricing` now exits 0 where it exited 2 for the unknown price (unless the estimate is over the cap); an approval receipt recorded before this change for a plan without a cost cap now fails `--dry-run --verify-approval-receipt` (exit 1 where it exited 0), because the plan is now priced; a live run (`llm-preflight CONFIG`, its interactive consent, the live MCP run tool and `canary run`) with `max_estimated_cost_usd` or `require_current_pricing` set, which was refused (exit 2, no request sent) with "pricing is unknown; cannot enforce max_estimated_cost_usd" for the cap and "pricing coverage is incomplete" for `require_current_pricing`, now reaches the provider call and sends paid requests when the key is set and the worst-case cost is under the cap; and `canary approve` for a config without a cap, which exited 2 ("the plan has no maximum estimated cost, so no run can be bounded"), now exits 0 and writes a standing approval. Record receipts again with `--dry-run --approval-receipt --replace-approval-receipt`. `command` is listed on the page at a legacy rate for existing customers but is not bundled, and no other Command model has a row. See [current snapshots](docs/guides/current-snapshots.md).

## 2.27.4 - 2026-12-03

### Fixed

- `gpt-6-cyber` now has its long-context cache-write price: 50.00 per million tokens above 272,000 input tokens (30-minute retention), read from OpenAI's [model page](https://developers.openai.com/api/docs/models/gpt-6-cyber) on 2026-12-03; the price was recorded as unknown. The 12-hour write rates (50.00 and 100.00) are not bundled, because GPT-6 runs refuse any `prompt_cache_retention` other than `30m`. Breaking: for a prompt above 272,000 input tokens on `gpt-6-cyber`, with `max_estimated_cost_usd` set: `--dry-run` now exits 0 where it exited 2 for the unknown price (unless the estimate is over the cap); a live run (`llm-preflight CONFIG`, its interactive consent, the live MCP run tool and `canary run`) that was refused with "pricing is unknown; cannot enforce max_estimated_cost_usd" (exit 2, no request sent) now runs and sends paid requests when the worst-case cost is under the cap; and `canary approve` for the same config without a cap used to exit 2 ("the plan has no maximum estimated cost, so no run can be bounded") and now writes a standing approval when the ceiling covers the run. Recorded long-context samples that wrote to the cache get a cost instead of a missing price; and an approval receipt, saved plan or standing approval from `canary approve` for a config naming `gpt-6-cyber` verifies as `mismatch`, because the pricing review date and price are part of the plan. Record receipts again with `--dry-run --approval-receipt --replace-approval-receipt`, and approve the canary again with `canary approve`. See [current snapshots](docs/guides/current-snapshots.md).

### Changed

- `gemini-4-argon` is now bundled as deprecated, shutting down on 2026-12-15 with replacement `gemini-4-carbon`, read from Google's [deprecations page](https://aistudio.google.com/docs/deprecations) and [model page](https://aistudio.google.com/docs/models/gemini-4-argon) on 2026-12-03 (it was recorded active). From that date its requests route to `gemini-4-carbon` at Carbon rates. The bundled `gemini-4-argon` price is unchanged: Google's pricing page still lists it with the same rates as Carbon. Breaking: the retirement verdict for `gemini-4-argon` is `retiring` (inconclusive) with `gemini-4-carbon` named, where it was `active` (pass), so `--doctor --ci`, `--dry-run --ci`, `--audit-source --ci` and `migrate --ci` exit 3 where they exited 0 for configs and repositories naming it, and from 2026-12-15 the verdict is `retired`, so `--ci` exits 1 and `--doctor` without `--ci` exits 1 too (the Action's default `--doctor --json` step fails); from 2026-12-15 a CI record for a config naming it, whenever attested, becomes `superseded`, so `gate` (CLI and MCP) exits 1 and `verify` exits 3 where both passed; and every saved plan, approval receipt and standing approval from `canary approve` recorded before this change verifies as `mismatch`, because `newest_as_of` is now 2026-12-03 (a paid `canary run` refuses a mismatched standing approval), and a pending `retirement-pr` approval comment no longer matches its plan. Record receipts again with `--dry-run --approval-receipt --replace-approval-receipt`, approve the canary again with `canary approve`, and use the new `plan=<8 hex>` from the next `retirement-pr` run. The bundled example is now [`examples/gemini-4-carbon.json`](examples/gemini-4-carbon.json) (was `gemini-4-argon.json`, same limits and rates). See [retirements](docs/guides/retirements.md) and [current snapshots](docs/guides/current-snapshots.md).

## 2.27.3 - 2026-12-02

### Added

- A copyable [Amazon Ergo example](examples/amazon-ergo-1.0-openrouter.json) runs `amazon/ergo-1.0` through OpenRouter, and the [native providers guide](docs/guides/native-providers.md#amazon-ergo) describes the unverified Bedrock `openai_compatible` route. No Ergo price is bundled: `--pricing-check` reports it as unknown until `pricing-refresh --write` stores the OpenRouter price.
- A [Meta Muse example](examples/meta-muse-spark-1.3-openrouter.json) for `openrouter:meta/muse-spark-1.3`, and a Meta Muse section in [native providers](docs/guides/native-providers.md#meta-muse) with the OpenRouter route and an `openai_compatible` recipe for the Meta Model API (`https://api.meta.ai/v1`). Muse has no bundled price, so supply your own rates; the Meta Model API recipe is not live-smoked.

### Changed

- `glm-5.4` is now priced from Z.ai's [pricing page](https://docs.z.ai/guides/overview/pricing), read on 2026-12-02: 1.40 input, 0.26 cache read and 4.40 output per million tokens. `mistral-small-4-0-26-03`, `ministral-3-14b-25-12`, `ministral-3-8b-25-12`, `ministral-3-3b-25-12` and their second IDs (`mistral-small-2603`, `ministral-14b-2512`, `ministral-8b-2512`, `ministral-3b-2512`) are priced from their [Mistral model pages](https://docs.mistral.ai/models), also read on 2026-12-02. The GLM-5.3 rows, the DeepSeek rows and both MiniMax rows were re-read the same day and are unchanged. Breaking: for `glm-5.4` and the eight Mistral IDs, `--dry-run` with `max_estimated_cost_usd` or `require_current_pricing` now exits 0 where it exited 2 for the unknown price (unless the estimate is over the cap), and `--pricing-check` exits 0 where it exited 1; and an approval receipt, saved plan or standing approval from `canary approve` for a config naming any re-dated model verifies as `mismatch`, because the pricing review date is part of the plan. Record receipts again with `--dry-run --approval-receipt --replace-approval-receipt`, and approve the canary again with `canary approve`. See [current snapshots](docs/guides/current-snapshots.md).
- MiniMax and Mistral now have bundled retirement rows, read from MiniMax's [model list](https://platform.minimax.io/docs/faq/models.md) and Mistral's [model list](https://docs.mistral.ai/models) on 2026-12-02. `MiniMax-M2.5`, `MiniMax-M2.7` and their `-highspeed` variants are retired (2026-11-18, no replacement named for pay-as-you-go requests), and `MiniMax-M2.1`, `MiniMax-M2.1-highspeed`, `MiniMax-M2` and `M2-her` are retired as MiniMax's table lists them, with no date and no replacement. 42 Mistral text-model IDs are recorded: `codestral-2508` (retires 2026-12-31), `mistral-large-2512` and `mistral-medium-3-5` (retire 2027-04-30) are deprecated, and the rest, such as `mistral-large-2411` and `mistral-small-2506`, are retired, with a replacement named only where Mistral names a model that has a bundled price. `-latest` aliases have no row. Breaking: the retirement verdict for these IDs is `retired` (fail) or `retiring` (inconclusive), where it was `unknown`, so `--doctor`, `--dry-run` and `migrate` fail or exit 3 with `--ci` for configs naming them, `--audit-source --ci` does the same for `MiniMax-M2*` and `mistral-large-*` IDs it finds (it does not read `M2-her` or other Mistral IDs), and a CI record attested before this change for a config naming one of them becomes `superseded`, so `gate` (CLI and MCP) exits 1 and `verify` exits 3 where both passed; the snapshot's row count goes from 124 to 174 and `providers` now lists `minimax` and `mistral`, so saved plans, approval receipts and standing approvals from `canary approve` verify as `mismatch`, and a pending `retirement-pr` approval comment no longer matches its plan. Record receipts again with `--dry-run --approval-receipt --replace-approval-receipt`, approve the canary again with `canary approve`, and use the new `plan=<8 hex>` from the next `retirement-pr` run. See [retirements](docs/guides/retirements.md).

## 2.27.2 - 2026-12-02

### Changed

- `claude-opus-4-5-20251101` is now bundled as deprecated, retiring 2027-01-22 with replacement `claude-opus-5-5`, and `claude-sonnet-4-5-20250929` as retired (2026-11-30, replacement `claude-sonnet-5-5`), both read from Anthropic's [model deprecations page](https://platform.claude.com/docs/en/about-claude/model-deprecations) on 2026-12-02. The undated `claude-opus-4-5` follows the dated Opus row. The Sonnet row covers Anthropic-operated platforms; Amazon Bedrock still lists that model as deprecated and is not represented. Breaking: the retirement verdict for the Opus IDs is `retiring` (inconclusive) with `claude-opus-5-5` named, where it was `active` (pass), so `--doctor --ci`, `--dry-run --ci`, `--audit-source --ci` and `migrate --ci` exit 3 where they exited 0 for configs and repositories naming either ID, and from 2027-01-22 the verdict is `retired`, so `--ci` exits 1 and `--doctor` without `--ci` exits 1 too (the Action's default `--doctor --json` step fails), and a CI record attested before then for a config naming either ID becomes `superseded`, so `gate` (CLI and MCP) exits 1 and `verify` exits 3 where both passed; the Sonnet verdict was already `retired` (fail) once its date passed, so only the recorded status changes. A saved plan, approval receipt or standing approval from `canary approve` for a config naming one of these models verifies as `mismatch`, because its retirement entry changed (a paid `canary run` refuses a mismatched standing approval), and `migrate --run` is gated on the same receipt. Record receipts again with `--dry-run --approval-receipt --replace-approval-receipt` and approve the canary again with `canary approve`. See [retirements](docs/guides/retirements.md).

## 2.27.1 - 2026-12-02

### Fixed

- The bundled replacement for five OpenAI models now matches the official deprecations page: `gpt-5-2025-08-07` and `o3-2025-04-16` (retiring 2026-12-11) name `gpt-6.2-sol` (was `gpt-6.1-sol`), and `gpt-5.3-codex`, `gpt-5.1` and `gpt-5.1-2025-11-13` (retiring 2027-04-01) name `gpt-6.2-sol` (was `gpt-6-sol`). The verdict, `migrate`, `next_command` and `retirement-pr` show the new replacement. The five rows were reviewed on 2026-12-02 and become stale on 2027-01-02; verdicts and exit codes are unchanged. See [retirements](docs/guides/retirements.md). Breaking: approval receipts, standing canary approvals and pending `retirement-pr` approval comments recorded before this change verify as `mismatch` (exit 1), because `newest_as_of` in every plan is now 2026-12-02. Record receipts again with `--dry-run --approval-receipt --replace-approval-receipt`, and take a new `plan=<8 hex>` from the next `retirement-pr` run.
- Bundled `gpt-5.6-sol` prices now match OpenAI's official pages, read on 2026-12-02: up to 272,000 input tokens, input 5.00 (was 4.00), output 30.00 (was 20.00), cache read 0.50 (was 0.40) and cache write 6.25 (was 5.00); above it, input 10.00 (was 8.00), output 45.00 (was 30.00), cache read 1.00 (was 0.80) and cache write 12.50 (was 10.00). `gpt-5.6-terra` was re-read and its rates are unchanged. Both rows are re-dated to 2026-12-02, so they become stale on 2027-01-02, and strict pricing no longer blocks `gpt-5.6-sol` from 2026-12-05. Breaking: `gpt-5.6-sol` cost estimates rise (input by 25%, output by 50%), so a plan with `max_estimated_cost_usd` can now make `--dry-run` exit 2 where it exited 0; and approval receipts for any plan that names `gpt-5.6-sol` or `gpt-5.6-terra` verify as `mismatch` (`--dry-run --verify-approval-receipt` exits 1 where it exited 0) because the pricing review date is part of the plan; record them again with `--dry-run --approval-receipt --replace-approval-receipt`. See [current snapshots](docs/guides/current-snapshots.md).

### Changed

- `gemini-2.5-pro` and `gemini-2.5-flash` are now bundled as retired, read from Google's [deprecations page](https://aistudio.google.com/docs/deprecations) on 2026-12-02: both shut down on 2026-12-01, and their endpoints now route requests to `gemini-3.8-flash` and `gemini-3.5-flash-lite` (billed at the replacement's rates). Breaking: the retirement verdict for these IDs is `retired` (fail) with the replacement named, where it was `unknown`, so `--audit-source --ci` and `--dry-run --ci` exit 1 where they exited 0, `--doctor` fails the retirement check where it passed, and a CI record attested before this change for a config naming either ID is now `superseded`, so `gate` (CLI and MCP) exits 1 and `verify` exits 3 where both exited 0; the snapshot's row count goes from 122 to 124 in every dry-run plan, so saved plans, approval receipts and standing approvals from `canary approve` verify as `mismatch` (a paid `canary run` refuses a mismatched standing approval), and a pending `retirement-pr` approval comment no longer matches its plan. Record receipts again with `--dry-run --approval-receipt --replace-approval-receipt`, approve the canary again with `canary approve`, and use the new `plan=<8 hex>` from the next `retirement-pr` run. The Gemini vision example (`examples/vision/gemini-image-to-text.json`) now uses `gemini-3.5-flash-lite`. See [retirements](docs/guides/retirements.md).

## 2.27.0 - 2026-12-01

### Added

- New `llm-preflight retirement-pr` command: it replaces the literal retiring model IDs in a repository with the provider-named replacement and writes a pull request body with a `pass`, `fail` or `inconclusive` verdict. It calls no provider until a comment `/llm-preflight approve requests=N max-usd=X plan=<8 hex>` whose bounds cover the plan is passed with `--approve-comment`; then it runs the bounded `migrate` smoke once. With no contract, a prompts-only config or an unbounded plan the verdict stays `inconclusive` and no approval line is offered. It never edits `.github/workflows/` or merges. See the [CLI reference](docs/reference/cli.md).
- `llm-preflight canary approve CONFIG --approval FILE --period-ceiling-usd USD --period-max-requests N --note TEXT --expires-at TIMESTAMP` prints the no-spend plan and records a standing approval for runs that repeat on a schedule: a monthly (UTC) USD ceiling and request count, at most 12 months of validity, and a run count worked out from one run's retry-expanded worst case. It refuses, writing nothing, when the maximum cost is unknown or the bounds do not fit one run. The approval is void when the plan, contract, routes, selection or a bound changes, and never authorizes a run by itself. The approval and its monthly ledger (`llm-preflight-standing-approval`, `llm-preflight-canary-ledger`) are described in [pricing and safety](https://github.com/feronovak/llm-preflight/blob/v2.34.1/docs/guides/pricing-and-safety.md#standing-approval-and-monthly-ledger). `canary run` sends requests under this approval and ledger.
- New `llm-preflight draft-contract PATH [--target FILE[:NAME]] [--output CONFIG] [--replace] [--json]` drafts an output contract from the Pydantic models, dataclasses, TypedDicts, Enums and Literals your code already parses replies into. It reads the code with `ast` and never imports or runs it, calls no provider, and writes nothing without `--output` (which refuses an existing file without `--replace`, and a symlink). Every rule in the report carries its `file:line`; a shape the output-schema subset cannot express is listed under `not_inferred` and not guessed, and the draft config uses only existing keys, passes `--contract-check` and runs on a local mock model. Fixtures come from your repository's JSON files, with synthesized break cases (missing key, wrong label, fenced payload). The read-only MCP tool `draft_contract` returns the same report with the config inline and writes no file. See [Draft an output contract from your own Python models](docs/guides/draft-contract.md).
- `llm-preflight draft-contract` now also drafts from a JSON Schema file (`--target schema.json`) and takes recorded model responses with `--responses PATH` as pass fixtures (`origin: responses`); a response that fails the drafted schema is reported under `conflicts` and not used. Every schema keyword the output-schema subset cannot enforce, such as `pattern`, `oneOf` or `$ref`, is listed under `not_inferred` with its `file:line` and never written. The read-only MCP tool `draft_contract` takes the same `target` and a workspace-relative `responses`. See [Draft an output contract from your own Python models](docs/guides/draft-contract.md).
- New GitHub Action `mode: retirement-pr` and a copyable workflow, `examples/github-actions/retirement-fix-pr.yml`: on a schedule it opens or updates one draft pull request that replaces retiring model IDs with the provider-named replacement, and a repository owner, member or collaborator who comments `/llm-preflight approve requests=N max-usd=X plan=<8 hex>` runs the one bounded paid check, which marks the pull request ready only on `pass`. New inputs `mode` (default `preflight`, so existing workflows are unchanged), `source` and `token`; `retirement-pr` cannot be combined with `run-paid`, `attest` or `sign`, and needs `package-version` 2.27.0 or later. It never merges and never edits `.github/workflows/`. See the [guide](docs/guides/retirement-fix-pr.md) and the [Action page](docs/automation/github-action.md#retirement-fix-pull-request).
- `llm-preflight canary run`, `canary accept` and `canary compare` check a frozen contract for silent provider changes. `run` sends the config's requests, keeps only the shape of the answers (format, key paths, declared labels, valid and fenced rates, latency and token medians, the provider-reported model) and reports `stable`, `drift` with the changed fields, or `inconclusive` (provider errors, a different contract, no approval or ledger room) against a baseline you accepted with `accept`. A route that is not `mock` runs only under a valid standing approval and a ledger with room (reserved under a lock, so two runs cannot both take the last slot), and `--start-ledger` is the only way to create a ledger. `compare` works offline and exits 0, 1 or 3. Reports carry no response or prompt text. See [CLI reference](https://github.com/feronovak/llm-preflight/blob/v2.34.1/docs/reference/cli.md#canary-scheduled-drift-check).
- A copyable weekly GitHub workflow, `examples/github-actions/canary.yml`, runs `llm-preflight canary run` on a schedule under a standing approval and a ledger restored from the previous run's artifact. It opens or updates one `llm-preflight-canary` issue on drift or an inconclusive result, uploads the ledger, fingerprint and report for 90 days, and never writes to the repository. The new [canary guide](https://github.com/feronovak/llm-preflight/blob/v2.34.1/docs/guides/canary.md) covers setup and reading results; the template needs package 2.27.0 or later.

### Fixed

- `--verify-approval-receipt` and `migrate --verify-approval-receipt` now report `invalid` for a receipt whose `kind` is not `llm-preflight-approval-receipt`, so a standing approval is never accepted as a single-run receipt. Receipts written by earlier versions are unaffected.

### Changed

- Re-checked the bundled price and retirement rows against their official pages on 2026-11-21; prices, retirement dates and replacements are unchanged. The review dates moved, so those rows now become stale on 2026-12-22 (strict pricing, and `--ci` exit 3 for retirement rows). `kimi-k3.1-pro` and `kimi-k3.1-pro-highspeed` keep 2026-11-18 (stale 2026-12-19), because Moonshot's pricing page showed no prices to re-read. `gpt-5.6-sol` keeps 2026-11-04 (stale 2026-12-05): its official pages, re-read on 2026-12-01, still list the promotional rate with an end date of November 30, 2026 and publish no current rate, so the row is not re-dated; from 2026-12-05 the pricing check blocks it until a release bundles a reviewed rate or a reviewed price override is supplied. `examples/approved-smoke.json` no longer includes `gpt-5.6-sol`; its cost cap is now $0.030572. The price overrides in `examples/native-chinese-smoke.json` (Qwen) and `examples/glm-5.3-openrouter-comparison.json` (OpenRouter Relace endpoint) were re-read and re-dated to 2026-11-21. Breaking: every approval receipt, mock plans included, now verifies as `mismatch` (`--dry-run --verify-approval-receipt` exits 1 where it exited 0, and `migrate --run` gates on the same receipt), because the retirement snapshot's oldest and newest review dates are part of every plan, and the pricing review date is part of any plan that names a re-dated price row; record them again with `--dry-run --approval-receipt --replace-approval-receipt`.
- `qwen4-max` on the native `qwen` route no longer has a bundled cache-hit price (it was 0.075; Model Studio cache prices come from the account console, as for Qwen 3.8). The 1.875 cache-write rate stays. Breaking: a request whose usage reports `qwen4-max` cache hits now has an unknown cost where it was priced, so the run ends `inconclusive` with the blocking warning "Cost confidence is partial; complete cost evidence is required." ("unknown" when no request in the run is priced) and exits 3 where it could exit 0, and saved plans and approval receipts for the model change once; to price cache hits, supply a reviewed owner price with `input_cost_per_million`, `output_cost_per_million` and `cached_input_cost_per_million`, as in `examples/native-chinese-smoke.json`; a `cached_input_cost_per_million` override alone is ignored, see [current snapshots](docs/guides/current-snapshots.md#native-qwen-38-corrections-in-source).

## 2.26.0 - 2026-11-29

### Added

- Native `foundry` provider for Microsoft Foundry's v1 OpenAI-compatible route. Set `base_url` to your resource route (`https`, ending `/openai/v1`); `model` is the catalog ID, and an optional `deployment` names the deployment sent as the request `model`. The key comes from `FOUNDRY_API_KEY` as a Bearer token. `api_version` is refused, requests are text only through the Chat adapter, and a stream must end with `stop` (`length` and `content_filter` fail). Foundry models have no bundled price, so `--pricing-check` exits 1, and the dry run refuses when `max_estimated_cost_usd` or `require_current_pricing` is set, until you supply your own rates. `deployment` joins the route fingerprint, `--replay` and `models approve` only when set. `init --template provider --provider foundry` refuses with a pointer to `examples/foundry-mai-thinking-1.json`. The `foundry` provider is not yet live-smoked: it is tested with mocked fixtures only, so a real Foundry resource may still reveal differences.
- Bundled retirement row and importance tier for Microsoft Foundry `MAI-Thinking-1` (Preview, retires 2027-03-02), read from Microsoft's model retirement schedule (reviewed on 2026-11-26, stale on 2026-12-27). Microsoft's pricing page still lists MAI rates as `$-`, so there is no bundled price and Foundry cost stays unknown until you supply your own rates. New optional model key `deployment_type` (`global`, `data_zone`, `regional`) for `foundry`: a bundled Foundry price applies only on an Azure host with a priced type, and the key joins the route fingerprint, `--replay` and `models approve` only when set. Breaking: approval receipts recorded before this change verify as `mismatch` (exit 1; `--dry-run --verify-approval-receipt` exited 0 before), mock plans included, because the new row changes `retirements.snapshot.rows` (121 to 122), `retirements.snapshot.newest_as_of` and `providers` in every dry-run plan. Record them again with `--dry-run --approval-receipt --replace-approval-receipt` (without `--replace-approval-receipt` the command exits 2 when the receipt file exists).

### Fixed

- New `llm-preflight mcp --workspace PATH` starts the MCP server, the same as `llm-preflight-mcp`, and `server.json` passes `mcp` before `--workspace`. A client that builds its command from the MCP Registry entry (`uvx llm-preflight==VERSION --workspace PATH`) started the benchmark CLI and exited 2; it now starts the server. A missing or non-directory workspace exits 2. Every existing invocation is unchanged, including a benchmark config file named `mcp`: `mcp` starts the server only when `--workspace` follows it and no `--help`, `-h` or `--version` (or an abbreviation of them) is present.
- MCP `validate_config` now runs the same native request checks as `--doctor`, over the run request and every selected profile. It returns `ok: false` with a `checks` list (`ok`, `model`, `message`, one entry per refused model) for a config such as `claude-opus-4-5-20251101` with `provider_options.anthropic.inference_geo`, and `checks: []` when `ok` is true. A profile selection or request plan error (an unknown `profiles` name, a non-numeric `warmups`) is also reported in `checks`, as `--doctor` reports it. Breaking: per the maintainer decision, such a config, or one with a profile selection or request plan error, returned `ok: true` before and returns `ok: false` now (not an error result); the tool's `outputSchema` changes `ok` from `true` to a boolean and requires `checks`. `--doctor` is unchanged.
- The built-in tests that use the `structured` preset (`structured-output-check`, `strict-json-extraction`, `code-patch-summary`, `source-grounded-quiz` and the `agent-smoke` suite) now run on Mistral Large 4 when the run request sets `provider_options.mistral.top_p` to 1; they were refused before. A built-in run on that model without `top_p` 1 is still refused (exit 2). Request and evidence fingerprints do not change for runs without a Mistral Large 4 route.
- `--replay` now keeps each model's `adapter`, `response`, `latency_seconds` and `ttft_seconds` from the result's `source_config`, and sends `headers` from the config at `source_config_path` (never the `[REDACTED]` record). Breaking: a saved `openai_responses` run replays on `/v1/responses` instead of `/v1/chat/completions`, and a mock run replays with its recorded timings and exit code (exit 3 where the run exited 3 and the replay exited 1 before; exit 1 where the run exited 1 and the replay exited 3 before). Headers are sent only when every entry in that file (`models`, `environments` or `aliases`) with the same provider, model and route (a trailing `/` ignored) has the same non-empty headers, with the same names the run recorded; otherwise none are sent. `--replay --env` takes the headers of the environment's models from that file too, never the redacted record.
- Bundled cache-read rates for `claude-haiku-4-5-20251001` ($0.10 per million tokens) and `claude-opus-4-8` ($0.50), read from Anthropic's pricing pages on 2026-11-23 (both rows now stale on 2026-12-24). Cache reads on these models were billed at the full input price, so run costs with cache hits were too high. No cache-write rate is bundled, so a reported cache write still leaves the cost unknown. Breaking: for any plan naming either model, the pricing fingerprint and plan hash change, so approval receipts recorded before this change verify as `mismatch` (exit 1; `--dry-run --verify-approval-receipt` exited 0 before). Record them again with `--dry-run --approval-receipt --replace-approval-receipt`. An owner `cached_input_cost_per_million` set alone on either model is now replaced by the bundled rate and reports `owner_price_ignored`.
- A `models` value that is a number or boolean now gives a config error naming the field and exits 2, instead of a traceback, also inside a selected `environments` entry; MCP reports the same error. A top-level `prompt` that is a number or boolean now does the same under `--dry-run`, `--doctor` and a run, before any provider request, instead of a traceback after the run's requests, or exit 0 under `--doctor`, for `0`/`false` under `--dry-run`, and under `--dry-run` for any number or boolean `prompt` when `profiles`, `--tests` or `--migration-check` selected test profiles (a real run of those configs crashed). A `prompt` that `--prompt` or `--env` replaces still runs as before.
- `--change-plan` no longer lists a path twice in `unreadable_files` when more than one copy of it (reference, index, work tree) could not be read, or when Git warns twice about the same directory, so `files_unreadable` now equals the length of the list and the incomplete-plan note counts each path once. An unopened directory is still one entry beside the tracked files under it.

### Changed

- The seven `xai` rows (`grok-4.3`, `grok-4.20-0309-reasoning`, `grok-4.20-0309-non-reasoning`, `grok-4.20-multi-agent-0309`, `grok-4.5`, `grok-4.6`, `grok-4.7`) were re-reviewed against the official pricing page on 2026-11-27; prices and the 200,000-token long-context threshold are unchanged, and they now become stale on 2026-12-28. Breaking: approval receipts recorded for a plan that names an xAI model before this change verify as `mismatch` (`--dry-run --verify-approval-receipt` exits 1 where it exited 0), because the pricing review date is part of the plan; record them again with `--dry-run --approval-receipt --replace-approval-receipt`.
- `--change-plan` reads a staged file with the explicit stage `:0:<path>`, so a staged file whose name starts like a stage prefix (`0:foo.py`) is no longer read as another path (`foo.py`) and its model ID is reported.
- Terminal text for a retiring model with no recorded retirement date now says `(date not recorded)`, as retired rows and the report do, instead of `date to be announced`.
- Measured `gemini-4-neon` on 2026-11-19 (eight cases, same method as 2026-10-29): 8/8 valid, $0.024972, mean latency 15.874s. The README table, comparison guide and results image now show 30 models; 233 of 240 checks passed and 27 models passed all eight.

## 2.25.9 - 2026-11-19

### Added

- `gemini-4-neon` now has an official snapshot price, an active retirement row and tier 1 in the model importance list. Rates are flat across the 1M window, in USD per million tokens (input / output / cached input): 3.00 / 15.00 / 0.15, read from Google's pricing page on 2026-11-19. It takes the Gemini 4 request checks with `XHIGH` thinking, like `gemini-4-hydrogen`; the eight-case measured run is a follow-up. Breaking: configs that name `gemini-4-neon` change results. `--pricing-check` exits 0 instead of 1; `--dry-run` with `require_current_pricing` or `max_estimated_cost_usd` exits 0 instead of 2; approval receipts recorded without a cost cap now report `mismatch`; the retirement verdict is `active` instead of `unknown`, so `--ci` exits 3 once the row is stale (from 2026-12-20); `--verify-approval-receipt` exits 1 instead of 0 for approval receipts recorded with no cost cap. A `cachedContent` setting, a thinking level outside `LOW`/`MEDIUM`/`HIGH`/`XHIGH` (`MINIMAL` is rejected) or a synchronous output cap over 65,536 now fails before any request (`--dry-run` does not check these). Sampling parameters are omitted, and catalog discovery no longer claims temperature support.

### Changed

- Re-measured `glm-5.3`, `glm-5.3-flashx`, `glm-5.3-flash` and `kimi-k3.1-pro` on 2026-11-18 (eight cases each, same method as 2026-10-29) and updated the README table, comparison guide and results image. `glm-5.3-flashx` improved from 7/8 to 8/8; the other two GLM sizes are unchanged at 7/8; Kimi K3.1 Pro is still incomplete (3 responses and 5 HTTP 429 rate limits). The README now shows 225 of 232 checks passed and 26 of 29 models passing all eight.

## 2.25.8 - 2026-11-18

### Changed

- Added `gpt-6.2-astra` to the measured-models comparison: an eight-case run on the native `openai` route, rendered into the results image and the README table.
- All bundled price and retirement rows were re-checked against their official pages on 2026-11-18; prices, retirement dates and replacements are unchanged. The review dates moved, so the rows now become stale on 2026-12-19 (strict pricing, and `--ci` exit 3 for retirement rows). Two groups keep their earlier date: `gpt-5.6-sol` stays 2026-11-04 and becomes stale on 2026-12-05, because its promotional price runs to 2026-11-30 and the post-promotion price is re-read separately, and the rows reviewed on 2026-11-17 (`claude-opus-4-5-20251101`, `claude-opus-4-6`, `claude-opus-4-7`, `claude-sonnet-4-6`, the four DeepSeek rows and the four Qwen rows) stay stale on 2026-12-18. 55 OpenAI retirement rows that the deprecations page lists under Past deprecations (`gpt-5.4-cyber` and 54 older ones) are now `retired` instead of `deprecated`; their shutdown dates had already passed, so no verdict changes. Breaking: every approval receipt, mock plans included, now verifies as `mismatch` (`--dry-run --verify-approval-receipt` exits 1 where it exited 0, and `migrate --run` gates on the same receipt), because the retirement snapshot's oldest and newest review dates are part of every plan, and the pricing review date is part of any plan that names a re-dated price row; record them again with `--dry-run --approval-receipt --replace-approval-receipt`.

## 2.25.7 - 2026-11-18

### Added

- `gpt-6.2-astra` and `gpt-6.2-sol` now have official snapshot prices, so a smoke or dry run reports a cost instead of "missing price" (USD per million tokens, input / output / cached input / 30-minute cache write, up to 272,000 input tokens): 8.00 / 40.00 / 0.40 / 10.00 for Astra and 2.00 / 10.00 / 0.10 / 2.50 for Sol; above that, 16.00 / 60.00 / 0.80 / 20.00 and 4.00 / 15.00 / 0.20 / 5.00. Both are rated tier 1 in the model importance list. Like the other GPT-6 models they omit `temperature`, accept only the standard service tier and 30-minute cache retention, and require a completed response status. Saved plans for these models change once because they are now priced. Breaking: for a config naming either model, `--pricing-check` now exits 0 where it exited 1, and `--dry-run` exits 0 where it exited 2 when the config sets `require_current_pricing` or `max_estimated_cost_usd`. A config that sets `service_tier` other than `default`, `standard` or `auto`, or `prompt_cache_retention: "12h"`, for either model now makes `--dry-run` exit 2 where it exited 0 (a config that also sets a cost cap or `require_current_pricing` already exited 2) and `--doctor` exit 1 where it exited 0, and a run stops before any request; remove that setting, then record approval receipts again with `--dry-run --approval-receipt --replace-approval-receipt`. An approval receipt recorded before this change for a config naming either model with no cost cap and no `require_current_pricing` now fails `--dry-run --verify-approval-receipt` with `mismatch` (exit 1 where it exited 0) because the plan is now priced; record it again with `--replace-approval-receipt`. `gate` (CLI and MCP) now returns `routes_changed` (exit 1 where it exited 0) for a passing CI record attested before this change for a config naming either model with owner prices, because the route fingerprint now records that `temperature` is not sent; attest a new CI record. A Responses reply for these models without a `status` now fails the request.

### Changed

- Added `gpt-6.2-sol` to the measured-models comparison: an eight-case run on the native `openai` route, rendered into the results image and the README table.
- The four DeepSeek rows (`deepseek-flash`, `deepseek-v4-flash`, `deepseek-v4-flash-vision-exp`, `deepseek-v4-pro`) were re-reviewed against the official pricing page on 2026-11-17; their prices are unchanged and they now become stale on 2026-12-18. The legacy `deepseek-v4-flash` names bill at the Flash price. Breaking: approval receipts recorded for a DeepSeek plan before this change verify as `mismatch` (`--dry-run --verify-approval-receipt` exits 1), because the pricing review date is part of the plan; record them again with `--dry-run --approval-receipt --replace-approval-receipt`.
- The pricing review date for `qwen3.8-max`, `qwen3.8-flash` and `qwen3.7-plus` is now 2026-11-17, re-checked against the official Model Studio pricing page. Prices are unchanged, so their snapshot stays fresh through 2026-12-17.

## 2.25.6 - 2026-11-17

### Added

- `claude-opus-4-5-20251101`, `claude-opus-4-6`, `claude-opus-4-7` and `claude-sonnet-4-6` now have official snapshot prices, so a smoke or dry run reports a cost instead of "missing price" (USD per million tokens, input / output / cached input): 5.00 / 25.00 / 0.50 for the three Opus models and 3.00 / 15.00 / 0.30 for Sonnet 4.6. No cache-write rate is bundled, as for the other Anthropic rows. Saved plans for these models change once because they are now priced. `claude-opus-4-5-20251101` does not support `inference_geo`, so a plan that sets it is refused before any request, as for `claude-haiku-4-5-20251001`. Breaking: for a config that sets `inference_geo` for `claude-opus-4-5-20251101`, `--dry-run` now exits 2 where it exited 0, `--doctor` exits 1 where it exited 0, a run stops with exit 2 before any request (it used to send one the API rejects with HTTP 400), and the MCP `dry_run_plan` tool returns an error. To keep such a config runnable, remove `inference_geo` for this model, then record receipts again with `--dry-run --approval-receipt --replace-approval-receipt`. The four priced models also change exit codes: `--pricing-check` now exits 0 where it exited 1, and `--dry-run` exits 0 where it exited 2 when the config sets `require_current_pricing` or `max_estimated_cost_usd`.

### Fixed

- `claude-opus-4-7` no longer fails with `HTTP 400: temperature is deprecated for this model`: default requests now omit `temperature` for it, and so does a `temperature` set in the run request, like the other Anthropic models that reject it.

### Changed

- Added `qwen4-max` to the measured-models comparison: an eight-case run on the native `qwen` route, rendered into the results image and the README table.

## 2.25.5 - 2026-11-17

### Added

- `qwen4-max` now has an official snapshot price on the native `qwen` route: 1.50 / 4.50 USD per million tokens (input / output), cached input 0.075 and cache write 1.875 (5-minute rate). Saved plans for this model change once because it is now priced.
- `qwen4-max` on the native `qwen` route now sends `max_completion_tokens` by default, so the output limit covers reasoning plus the answer, as for Qwen 3.8. Breaking: a `qwen4-max` config with `max_tokens_parameter: max_tokens` and thinking not explicitly disabled is now refused before any request, with a message naming the constraint: `--dry-run` exits 2 where it exited 0, `--doctor` now reports the model as failed and exits 1, where it exited 0, and a run exits 2 before any request where it sent the request and could exit 0 or 1. To keep such a config runnable, set `max_tokens_parameter` to `max_completion_tokens` (the default) or explicitly disable thinking.

## 2.25.4 - 2026-11-13

### Fixed

- `mistral-large-4` and `mistral-large-4-0` with `temperature: 0` and no `top_p: 1` are now refused before any request, with a message naming the constraint, instead of ending as an HTTP 400 at run time. Set `provider_options.mistral.top_p` to 1 or omit `temperature` in the run request. The `init --provider` starter and the catalog watch request now set that `top_p`, so they pass for Mistral Large 4. Doctor and `--dry-run` apply the default request when a config has no `request` block, as a run does. Breaking: for such a config, `--dry-run` and a run now exit 2 before any request, where `--dry-run` exited 0 and the run exited 1 with the HTTP 400 case failed; `--doctor` now reports the model as failed and exits 1, where it exited 0. This also applies to a config with no `request` block and to the top-level `low-latency` and `structured` presets, which set `temperature` 0 and are refused too unless `top_p` is 1. The built-in tests that use the `structured` preset (`structured-output-check`, `strict-json-extraction`, `code-patch-summary`, `source-grounded-quiz`, and the `agent-smoke` suite that contains them) are refused even with `top_p` 1, because they replace `provider_options`: `--dry-run` exits 2 where it exited 0, a run exits 2 where it exited 1, and `--doctor` with `profiles` exits 1 where it exited 0. To keep a configuration runnable, set `provider_options.mistral.top_p` to 1 or omit `temperature` in the run request; to test this model, use a custom prompt with its own request instead of those built-in tests. No request fingerprint changes.

## 2.25.3 - 2026-11-13

### Added

- Six models now have official snapshot prices, so their cost is no longer unknown (USD per million tokens, input / output / cached input): `gpt-6-cyber` 20.00 / 100.00 / 2.00 (cache write 25.00; above 272,000 input tokens 40.00 / 150.00 / 4.00, with no published long-context cache-write rate, so a budget for such a prompt that may write the cache stays unknown), `gpt-5.6-cyber` 12.50 / 75.00 / 1.25 (cache write 15.625), `gemini-4-hydrogen` 1.50 / 7.50 / 0.075, and `grok-4.20-0309-reasoning`, `grok-4.20-0309-non-reasoning` and `grok-4.20-multi-agent-0309` 1.25 / 2.50 / 0.20 (2.50 / 5.00 / 0.40 from 200,000 input tokens). Saved plans for these models change once because they are now priced. `gpt-5.6-cyber` supports only the Responses API, so a run needs `adapter: openai_responses`.
- `gemini-4-hydrogen` is now in the measured-models comparison: all eight support-routing cases passed on the native Gemini route for $0.007221, and it appears in the README image and table, the comparison guide and the snapshot pages.

### Changed

- `gemini-4-hydrogen` gets the Gemini 4 request checks, with its own thinking levels: `LOW`, `MEDIUM`, `HIGH` and `XHIGH` are accepted and `MINIMAL` is rejected. As for `gemini-4-argon` and `gemini-4-carbon`, an explicit `cachedContent` and a `max_output_tokens` above 65,536 fail before any request, ignored sampling fields are omitted, and discovery no longer reports temperature support. A thinking level other than `LOW`, `MEDIUM` or `HIGH` on `gemini-4-argon` or `gemini-4-carbon` still fails.

### Fixed

- The bundled replacements for four OpenAI models retiring on 2026-12-11 now match the official deprecations page: `gpt-5-2025-08-07` and `o3-2025-04-16` name `gpt-6.1-sol` (was `gpt-5.6-sol`), `gpt-5-mini-2025-08-07` names `gpt-6.1-terra` (was `gpt-5.6-terra`), and `gpt-5-nano-2025-08-07` names `gpt-6-luna` (was `gpt-5.6-luna`). The verdict, `migrate` and `next_command` show the new replacement. The four rows were reviewed on 2026-11-13 and become stale on 2026-12-14. Breaking: approval receipts recorded before this change verify as `mismatch` (exit 1), because `newest_as_of` in every dry-run plan is now 2026-11-13. Record them again with `--dry-run --approval-receipt --replace-approval-receipt`.

## 2.25.2 - 2026-11-12

### Fixed

- `--dry-run`, `--doctor`, the interactive preview and the MCP `dry_run_plan` tool now warn (`owner_price_ignored`) when an owner price field is replaced by the bundled official snapshot, for example a cached-only rate on `gpt-4.1`. Resolved prices and cost figures are unchanged. The interactive and `--changed-since` dry-run paths carry the warning too, and a non-numeric owner value is named without being echoed. Breaking: `--dry-run --verify-approval-receipt` exits 1 (`mismatch`) for a receipt recorded for an affected configuration, where it exited 0 before, because `pricing_warnings` gains an entry; `migrate --run` gates on the same receipt. Record such receipts again with `--dry-run --approval-receipt --replace-approval-receipt`.

### Changed

- The agent guidance (the MCP `initialize` instructions and `safe-workflow` resource, the Codex plugin skill, and the MCP and coding-agent guides) now tells an agent to report `pricing_warnings`, including `owner_price_ignored`, from a dry run. The configuration and pricing pages state that an owner `cache_write_input_cost_per_million` applies where the bundled row has no cache-write rate, and `docs/reference/results.md` describes `pricing_warnings` as covering ignored owner prices too.

## 2.25.1 - 2026-11-12

Changes below are marked `Breaking:` where they can change an exit code.

### Added

- The bundled retirement rows now include OpenAI `gpt-5.5-cyber-preview`: deprecated, removal 2027-02-01, no replacement named on the official page. `--audit-source --ci` and `--dry-run --ci` now exit `3` for it (it was `unknown`, exit `0`), and `1` from 2027-02-01. The row was reviewed on 2026-11-12 and becomes stale on 2026-12-13. Breaking: approval receipts recorded before this change verify as `mismatch` (exit 1), mock plans included, because the new row changes `retirements.snapshot.rows` (119 to 120) and `newest_as_of` in every dry-run plan. Record them again with `--dry-run --approval-receipt --replace-approval-receipt` (without `--replace-approval-receipt` the command exits 2 when the receipt file exists).

### Fixed

- Breaking: a run on `adapter: openai_responses` now fails with the tool-call error when the response contains a tool call (such as a `function_call` item), instead of passing on any text beside it. Such a run exited 0 before and now exits 1.
- Breaking: `--replay` now checks the saved result's `source_config` shape like every other config path: a wrong-typed field such as `presets: 7` exits 2 and names the field instead of raising a traceback and exiting 1.
- Breaking: estimates for cache hits on `gpt-4.1`, `gpt-4.1-mini`, `gpt-5.4-mini`, `gpt-5.4-nano`, `claude-fable-5`, `claude-opus-5` and `claude-sonnet-5` now use the published cache-read rates (USD per million tokens: 0.50, 0.10, 0.075, 0.02, 1.00, 0.50 and 0.20). They used the full input rate before, so estimates were too high. Cache writes stay unpriced for these models. Saved dry-run plans change once for configs using these models because the plan's model row gains `cached_input_cost_per_million`, so approval receipts recorded for them verify as `mismatch` (`--dry-run --verify-approval-receipt` exits 1, where it exited 0); record them again. An owner-set `cached_input_cost_per_million` is kept only together with the owner's own input and output prices; otherwise the bundled rate now applies to these seven.

## 2.25.0 - 2026-11-11

Changes below are marked `Breaking:` where they can change an exit code.

### Added

- The retirement report now carries `snapshot.valid_until`, the last day the rows of the selected models are not stale, in the doctor and dry-run JSON (the scan JSON carries the bundled-wide date). Text output of the doctor, dry-run and scan adds a notice during the last 7 days; it never changes the decision or exit code. Saved dry-run plans change once because the plan now includes the field, so approval receipts for the old plan verify as `mismatch`.
- The Action guide explains how to keep the pin current with Dependabot.
- The MCP `safe-workflow` resource, the `initialize` instructions, the plugin skill and the agent guides now tell an agent to report `retirement_snapshot.valid_until` from `audit_source` and `retirements.snapshot.valid_until` from `dry_run_plan`, and the CLI agent guides name `alias_unmapped` and the dry-run limit breach. The text is additive; no schema, tool, key or exit code changes.

### Changed

- The README's measured-models image now shows all 25 summarized models in three result groups, ordered by provider inside each group and including Gemini 3.1 Flash-Lite, with a light variant, shorter columns and larger text, and the README gives the same rows as a collapsed table. `scripts/render_measured_models.py` writes both variants.
- Breaking: `--audit-source` now reads whole model IDs in backtick strings in `.js`, `.mjs`, `.cjs`, `.ts` and `.tsx` files. A JavaScript or TypeScript project with a retired model ID in backticks now exits 1 under `--audit-source --ci` where it used to exit 0. `--change-plan` uses the same scanner, so a changed JavaScript or TypeScript file with a backtick model ID now reports a `model_id` trigger instead of `contract_surface`. Backticks in comments count too, and template strings with `${…}` are still not matched.

### Fixed

- Breaking: `--audit-source`, `--dry-run --ci`, `--doctor`, `migrate` and the MCP `audit_source` and
  `migrate_plan` tools now look model IDs up in lower case and resolve an Anthropic alias such as
  `claude-opus-4-1`, `claude-sonnet-4-0` or `claude-3-7-sonnet-latest` to the verdict of its dated snapshot row (the
  verdict carries `matched_id`). Such an alias of a retired model used to be `unknown` and exit 0 under `--ci`;
  it now exits 1.
- Breaking: an OpenAI alias with dated snapshot rows but no row of its own (`gpt-5`, `gpt-5-mini`, `gpt-5-nano`,
  `gpt-5-pro`, `o3`, `o3-pro`, and the two search-preview IDs) is now `alias_unmapped` (decision `inconclusive`, with
  `alias_candidates`) and exits 3 under `--ci`, where it exited 0. `retirement_report` summaries gain an
  `alias_unmapped` count and `migrate` reports the `alias_unmapped` outcome.
- The `--audit-source --ci` exit 0 line no longer says "no referenced model is retired, retiring or stale" when IDs
  are unknown. It says no referenced model has a retirement finding in the snapshot, and counts the model IDs that
  have no snapshot row and are not verified.
- Breaking: `--dry-run` (also `catalog watch-new --test --dry-run`) now prints the plan and then fails with exit 2,
  and the same message as the live run, when the config breaks a limit the live run refuses: `max_requests` below
  the possible requests, `max_estimated_cost_usd` exceeded or with unknown pricing, or incomplete pricing under
  `require_current_pricing`. It used to exit 0 and the live run then refused. The plan, text and JSON, carries
  `budget_limits` and a `Limit breach:` line, and the MCP `dry_run_plan` tool returns `ok: false` with the plan.
  Approval receipts written by 2.24.2 verify as `mismatch` because the hashed plan gains `budget_limits`;
  record them again with `--dry-run --approval-receipt`. A `max_requests` or `max_estimated_cost_usd` that is not a
  finite number is invalid input and is now refused with a `must be a number` error and exit 2, before any request,
  in the dry run and the live run. A non-numeric value used to be a traceback, and `"inf"`, `"Infinity"` or `"NaN"` as
  `max_estimated_cost_usd` ran on 2.24.2 with no effective cost cap.
- Breaking: `verify` and `gate` resolve an Anthropic alias route (for example `anthropic:claude-opus-4-1`) to its
  dated snapshot row. A CI record whose checked route is a retired alias used to verify with exit 0 and pass the gate
  as `fresh_pass`; it is now `superseded`: `verify` exits 3 and `gate` exits 1.
- The `examples/vision` and `examples/project-integration` configs bound retries with `request.retry`
  `max_attempts: 1`, so their one-request cap holds on a live run.
- Provider error text, saved results, reports and MCP output now mask the exact value of every environment variable
  named by `api_key_env` (eight characters or more) once a request or catalog discovery reads it, and a bare
  `Bearer` token of 16 or more characters. Keys without a known prefix (Mistral, MiniMax, Cohere, Z.ai,
  `openai_compatible`) used to be echoed back unchanged when a provider error body repeated them.
- The retirement guide now states the right review and stale dates, and lists what the source scan does not see. The Action guide says non-mock configs need their key variables set for the doctor step. The CLI reference documents `init --api-key-env`, `--write-env-example` and `--force`, `--replace-approval-receipt`, `catalog probe --ledger`, `pricing-refresh --provider`, and `--all-unapproved`, `--select-candidates` and `--write-config` for `catalog refresh` and `watch-new`. The decision reference notes that undated hand-typed prices only block under `require_current_pricing`.

## 2.24.2 - 2026-11-11

### Added

- `gemini-4-carbon` now has an official snapshot price (input 2.00, output 10.00, cached input 0.10 USD per million tokens, switching to 4.00, 20.00 and 0.20 on 2026-12-01), so its cost is no longer unknown. It gets the same request checks as `gemini-4-argon`: explicit `cachedContent`, a synchronous output cap above 65,536 and an invalid `thinkingLevel` fail before any request, and ignored sampling fields are omitted. Saved plans for this model change once because it is now priced. `benchmark.auto.example.json` watches it.

## 2.24.1 - 2026-11-10

One change below is marked `Breaking:` (an empty response now fails every output
validation) and can stop an existing config or script.

### Fixed

- `catalog test`, `watch-new --write-config` and the interactive save no longer keep `prompt_file` next to the
  inlined `prompt`, so the written config loads again instead of failing with exit 2.

- A config that is not a JSON object, or has a `profiles` or `presets` value
  that used to fail with a traceback (a number, object items in `profiles`, a
  numeric `presets` on a selected prompt, `presets: null`, also inside a
  selected `environments` entry), now gives a config error naming the field and
  exits 2. The MCP `validate_config` and `dry_run_plan` tools report the same
  error. Values that loaded before, such as `profiles: {}` or `presets: ""`,
  still load.
- Breaking: an empty or whitespace-only response now fails every output validation. It
  used to pass `no_markdown`, `regex` (such as `^.*$`), `max_chars` and `exact`
  checks, in runs, built-in tests and `--contract-check` fixtures. The validator
  version is now `output-schema-4`, so existing attestation records report
  `contract_changed` and old baselines compare as `incompatible`: re-run once
  after upgrading. Configs that only pass on an empty reply (`exact: ""`,
  `regex: "^$"`, `max_chars: 0`) now always fail.

## 2.24.0 - 2026-11-10

Three changes below are marked `Breaking:` (the `speed` refusal,
`--change-plan` exiting 0 for an unreadable file, and `base_url` masking) and can
stop an existing config or script.

### Changed

- Breaking: `--dry-run --json`, the MCP `dry_run_plan` tool, run `--json`, saved
  result files (JSON, Markdown and summary), the MCP `run_preflight` result,
  `--catalog` output and the interactive `x` plan export now print each model's
  `base_url` as scheme and host[:port], with any path, query, userinfo or `;`
  parameter shown as `/[REDACTED]`; an exact public provider route is kept. A
  result masks every `base_url` in `models[]` and `source_config`, where it
  used to hold a credential-bearing route verbatim. The
  JSON value changed: read the route from your config. `--replay` and
  `models approve` restore a masked route from the config at the result's
  `source_config_path` and stop with exit 2 when that config is missing or does
  not name exactly one matching route; results saved before this change replay
  unchanged. A masked `base_url` is refused before any request. `--catalog`
  written configs and the interactive `s` save keep the route. A token in a host name
  stays visible. A base URL that is not http(s) with a plain host (for example
  `https://host;tok=1`) prints as `[REDACTED]`. Masking does not change the approval receipt hash or the provenance hashes, which still
  covers the unmasked plan, so a receipt recorded before this change verifies
  against an unchanged plan; a receipt still reports `mismatch` when the plan
  changes.

### Fixed

- `inference_geo: us` on a bundled Anthropic row is now priced at the
  official 1.1x multiplier on every token category, in the plan estimate, budget
  caps and run samples, instead of at standard rates. `claude-haiku-4-5-20251001`
  does not support the option, so any `inference_geo` for it is refused at plan
  time. A response that reports `us` is priced the same way; a reported
  `not_available` keeps the standard cost even when the option was requested,
  and another unrecognised reported value leaves the cost unavailable. Result `samples[]` gain an optional `inference_geo`. An approval
  receipt for a `us` config reports `mismatch` once, because the estimate it
  covers changed.
- Anthropic rows now refuse `speed` other than `standard` before planning, so a
  fast-mode request is no longer estimated at the standard rate. Migration:
  `speed: fast` on Anthropic rows is refused until fast-mode rates are priced;
  remove it from `provider_options`. Breaking: `speed` other than `standard` on
  Anthropic rows is refused before planning; a config that set it ran before and
  now stops (no key or output shape changes).
- Add bundled pricing and retirement rows for `claude-mythos-5-2` ($8 input,
  $40 output, $0.20 cache read per million tokens, from the official Anthropic
  pricing page; reported cache writes leave the cost unknown) and apply the
  Fable/Mythos 5.1 request rules to it: adaptive reasoning only, no forced
  tool choice, no sampling parameters (`temperature`, `top_p`, `top_k`), a complete stream and
  standard speed only. The row is dated 2026-11-09; the other rows keep their review dates.
- A response that reports one-hour Anthropic cache writes now makes the cost
  estimate unavailable for `claude-mythos-5-1`'s bundled five-minute write rate
  instead of pricing them at it; an override that supplies input, output and
  write rates together is used as given, and the report names 1h cache writes
  as the reason.
- A provider response that returns a tool call no longer passes on the
  Chat Completions, Anthropic and Gemini routes. Preflight reads text only, so
  the call was discarded and a response with text followed by a tool call, or a
  tool call with a permissive validator, could pass. It now fails as a request
  error (`provider_error`, decision `api_failure`) with unknown token counts.
  `request.provider_options.tools` is still forwarded on those routes;
  top-level `tools` entries stay local.
- Breaking: `--change-plan` no longer stops with a permission error on a changed file it
  may not read. It lists the file under `unreadable_files`, counts it in
  `files_unreadable`, and sets `plan_incomplete`; `requires_preflight_review`
  is true when any file is unreadable. A file that is not UTF-8 text counts as
  unreadable only where `--audit-source` would read it (its source suffixes),
  so a binary asset such as `logo.png` changes nothing. A directory Git could
  not open is listed too. A file it may not read now exits 0 instead of 2, so
  CI users who relied on that failure must check `plan_incomplete`. Staged-only
  paths now appear in `changed_files` and the staged content is read, and a
  path in a directory the command may not open moves from `deleted_files` to
  `unreadable_files`.

### Added

- Bundled pricing and retirement data now list Anthropic `claude-fable-5-2` ($8 / $40 per
  million tokens, cache read $0.20; reported cache writes leave the cost unknown). Requests to it omit `temperature`,
  use adaptive thinking, reject forced tool choice, `speed` other than `standard`, and `temperature`,
  `top_p` or `top_k` in `provider_options.anthropic`, and require a complete stream. The
  reported snapshot review date moves to 2026-11-09, so approval receipts recorded
  before this change must be re-recorded.
- `llm-preflight migrate CONFIG --output PATH --run --verify-approval-receipt R` runs one
  bounded smoke on the written candidate, only when the receipt is recorded for that
  plan, the plan has a maximum cost and the budget check passes. The report adds `smoke` and
  `paid_requests_made`; `--run` exits 1 for `fail` and 3 for `inconclusive`.
  `--verify-approval-receipt` alone reports the receipt state. `--doctor` and
  `--dry-run` print a text-only pointer to `migrate`.
- `llm-preflight migrate CONFIG [--ci] [--json]` reports which provider-named
  replacement applies to each retired or retiring model in a config, with the
  same outcome in text and JSON. It makes no provider call.
- `llm-preflight migrate CONFIG --output PATH [--replace]` also writes a
  candidate config holding only the named replacement rows, with smoke
  settings, and prints the dry-run plan plus the commands that record an
  approval receipt and run the smoke. The candidate is written beside the
  source config, which is never changed; an existing file needs `--replace`.
  Old-model prices and settings are not copied, and a replacement with no
  bundled price is reported as an unbounded plan.
  Only a public `base_url` is ever written or printed; a row with a custom
  `base_url` or `headers` is left for you to add by hand.
- MCP tool `migrate_plan` takes a config path and returns the `migrate --json`
  report with the redacted candidate config inline. It is read-only: it
  writes no file, runs no smoke, makes no provider request and always reports
  approval as missing; a config with `discovery` is rejected. Follow it with
  `validate_config`, `dry_run_plan` and `run_preflight` with
  `confirm_paid_run`.

## 2.23.1 - 2026-11-06

### Fixed

- Declare the MCP registry workspace argument as a required user-supplied
  value, and link discovery to the manual setup guide. Document the explicit
  uv package/executable selection for clients that would otherwise start the
  benchmark CLI. Registry publication remains separate from these source changes.
- Align the application-integration CI example with published 2.23.0.
- Cohere Command A+ (`command-a-plus-05-2026`) no longer reports a bundled $0
  price; Cohere publishes no rate. Its cost is now unknown, so `--pricing-check`
  and `require_current_pricing` refuse it until you supply your own rates. The
  release freshness gate accepts that example only while it stays unpriced.

### Added

- Retirement row for `gemini-3.1-flash-lite`: deprecated, retires 2027-05-07,
  replacement `gemini-3.5-flash-lite`. `--ci` now exits 3 for it instead of
  reporting unknown. The frontier candidates example now uses the active
  `gemini-3.6-flash` in place of the deprecated model.

### Changed

- `gemini-3.5-flash` and `gemini-3.7-flash` are reported active: Google lists no
  shutdown date for them and routes requests to Gemini 3.6 Flash and 3.8 Flash.
  `--audit-source --ci` and `--dry-run --ci` now exit 0 instead of 3 for them,
  with no replacement command.
- Re-reviewed the bundled pricing and retirement rows on 2026-11-04.
  Corrected source links for Claude Sonnet 5.5, Claude Mythos 5.1,
  Gemini and Kimi.
- Lower the bundled Mistral Large 4 price (`mistral-large-4` and
  `mistral-large-4-0`) to $0.70 input, $2.10 output and $0.07 cached input per
  million tokens, as listed on the Mistral model page on 2026-11-04.

## 2.23.0 - 2026-10-29

### Added

- Replace the current model measurement with the owner-approved October 29 native
  comparison: 19 models, eight cases each, 152 calls. Show all models in one generated
  README image and the full documentation table; retain historical results.
  Report three contract failures and five Kimi rate-limit errors, with unknown
  total cost rather than treating API failures as free. Distinguish contract
  results from API errors, label partial known costs and explain sample limits.

- Native text routes and metadata discovery for Moonshot/Kimi, MiniMax, Mistral
  and Cohere, with native credentials, setup, JSON presets and literal source
  recognition. Cohere uses v2 Chat billed usage and bounded model pagination.
- Reviewed prices for GPT-6.1 Terra, GLM-5.3 Flash/FlashX, restricted Mythos 5.1,
  Kimi K3.1 Pro/Highspeed, MiniMax M3.1 Flash/M3, Mistral Large 4 and public
  Cohere Command A+. Model Vault and other deployments require their own prices.
  Include current TypeSafe Jev 1.14 catalog-only pricing.
- Ten bounded native examples with positive/negative fixtures and deterministic
  protocol coverage, including Mistral typed reasoning/text blocks. Fixtures
  do not establish live quality or latency.

### Fixed

- Preserve reviewed Responses reasoning/cache/text settings instead of silently
  dropping them. Refuse unsupported overrides before planning; require complete
  GPT-6 response status and reject malformed response content.
- Refuse incomplete, malformed, truncated and output-limited new native streams;
  keep unavailable usage unknown. Protect planned model/output limits and reject
  unsupported reasoning, billing modes, cache retention and adapter settings.
- Bind bundled pricing to reviewed public deployments, including persisted
  official rows. Preserve explicit owner overrides and routed host prices.
- Preserve explicit provider prefixes in source audit; explicit OpenRouter IDs
  do not borrow native prices. Include current Terra, Grok and Gemini IDs in
  the automatic watch example.
- Normalize DeepSeek's top-level cache-hit usage. Verify Flash image input and
  observed identity; price the two documented legacy Flash aliases at the
  current redirected Flash route without relabelling historical observations.
- Add the dated GPT-5.4 Nano and GPT-5.1 retirement IDs announced for 2027-04-01.

### Changed

- Recheck all bundled pricing and 116 retirement rows on 2026-10-26. Non-retired
  snapshots become stale on 2026-11-26; strict pricing blocks execution and
  stale retirement evidence makes CI inconclusive. Retired models still fail.
- Attribute Qwen 3.7 Plus prices/cache rules to native Alibaba sources. Refresh
  the native Qwen example override and the routed Relace GLM example's separate
  endpoint prices; historical measurements retain their original evidence.
- Update runtime, package, MCP and plugin metadata to 2.23.0. After publication,
  update the main-branch Action default and example installation pins to 2.23.0.
  The immutable `v2.23.0` Action tag retains its 2.22.2 default; set
  `package-version: "2.23.0"` explicitly when using that tag.

## 2.22.2 - 2026-10-19

### Fixed

- Label mock results as local test data and exclude
  them from provider rankings in terminal and saved Markdown summaries.
  In 2.22.1 those summaries could recommend the mock after correctly reporting
  an inconclusive benchmark. Blocking pricing, usage, retry and legacy-cost
  warnings now withhold cost/value recommendations, while complete passing
  candidates remain comparable when another candidate fails its contract.
  Recompute displayed verdicts from evidence, label cost figures as estimates,
  and show no-spend next steps. JSON/MCP decision schemas and exits are unchanged.
- Refresh the default-template GIF and MP4 from a real terminal session showing
  the corrected local-test summary and unchanged inconclusive JSON decision.

### Changed

- Recheck all 114 bundled retirement rows against official sources on
  2026-10-19; statuses, retirement dates and replacements are unchanged.
  Non-retired rows now become stale on 2026-11-19 rather than 2026-11-16;
  `--ci` then returns 3, while retired rows remain failures. Pricing data and
  its review dates are unchanged. The retirement snapshot date is part of
  no-spend plans, so earlier local approval receipts must be reviewed and
  recreated; receipts still never authorize paid runs.
- Set the versioned Marketplace Action default to package 2.22.2.

- Revalidate setup and reference examples: isolate first installs in a virtual
  environment, keep unknown live-model costs unavailable, make JSON fragments
  directly parseable, compute receipt expiry from the current time, and pin
  third-party Actions in the documented workflows. Expand troubleshooting and
  distinguish installed-package commands, source examples and paid execution.
- Organize the README and documentation around first use, application contracts,
  change review and automation. Restore measured model observations as a
  reproducible SVG image with accessible text results and explicit route/date
  limits; preserve both approved continuous terminal demonstrations.
- Add contributor writing and visual asset specifications, shared figure style
  tokens, and an offline renderer for future measured datasets, including
  separate native and routed observations. Correct setup examples and pin the
  project-integration workflow to reviewed Actions and package versions.
- Make the README quickstart follow the mock contract demo, explain benchmark
  verdicts and distinguish CLI paid requests from MCP/Action confirmation.
  Clarify built-in migration checks and saved-response privacy.
- Replace both README demos with continuous shell recordings, native terminal
  output and captions explaining each outcome: an accepted response, rejection
  and fix; and the interactive default mock test with CLI JSON communication.
  Explain workflow protection and separate signature verification alongside
  the merge-gate promise. Keep the static synthetic card in the report gallery
  and detailed model results in the linked guides.
- Add a no-provider report-gallery gate example that intentionally blocks
  without a CI record, plus a setup/help and contract-example issue form.
- Add a default-template interactive recording and executable CLI JSON
  request/response examples, preserving the mock-only inconclusive verdict.

## 2.22.1 - 2026-10-18

### Fixed

- Built-in tests run the same every time again, as before 2.22.0: a built-in
  test's own presets expand into its own request, which replaces those keys
  of the run request, a `provider_options` object as a whole. In 2.22.0 a
  built-in test's presets filled only keys the run request left unset. With a
  run request of `temperature` 0.7, `max_output_tokens` 4000 and OpenRouter
  reasoning enabled, `strict-json-extraction` sent 0.7, 4000 tokens and
  reasoning enabled alongside `include_reasoning: false`; 2.21.x and this
  release send temperature 0, 256 tokens and reasoning disabled. Custom
  prompts keep the 2.22.0 rule under `--prompt` and `--tests`: an explicit
  value wins and their presets fill only keys left unset. The run, the
  dry-run budget and the gate share this merge. A 2.22.0 record of a built-in
  test under such a run request reads `prompt_changed` until it is re-run and
  attested.
- In 2.22.0, `run_benchmark` called directly with top-level presets and no
  `request` sent temperature 0 and 256 output tokens and recorded a
  `request_sha256` the gate never matched. It now sends what the CLI sends:
  the presets expanded onto an empty request. The CLI, the MCP server and the
  gate are unchanged.
- In 2.22.0, the gate explained a record that ran the required flags but does
  not carry the hash of its raw selection as "not the selection this gate
  requires". It now says the record does not carry that hash and to re-run and
  attest with llm-preflight 2.22.0 or later.
- The 2.22.0 notes said baseline comparison is unaffected by the new
  provenance hashing. That holds only for a contract without secret-like
  words. A contract containing one, such as `Reply in sk-SK.`, hashes
  differently from 2.21.x, so a 2.21.x baseline of it reads `incompatible`
  (`contract_changed`) until a new baseline is saved.
- The preflight card labels its digest `result evidence`. A record's
  `llm-preflight/evidence` digest also seals the selection hash and the
  verdict, so it differs from the result's `evidence_sha256`.
- The result reference no longer says all four record descriptor digests are
  the result's provenance fingerprints: the contract, routes and pricing
  digests are, and the evidence digest seals that provenance with
  `selection_sha256`, the decision state, the blocking warnings and the cost
  confidence. It documents `selection_sha256` and `selectionSha256`. The proof
  of preflight guide now says the seal is a checksum that does not cover
  `checkedAt`: editing a record without recomputing it fails integrity, and
  only a signature checked with `gh attestation verify` stops a resealed
  record. The configuration schema now says temperature defaults to 0, with
  256 output tokens, only when a config has neither `request` nor `presets`;
  otherwise it is the provider default unless set.

## 2.22.0 - 2026-10-18

### Added

- MCP tool `audit_source`, the zero-config first step for an agent in a
  repository with no benchmark config. It returns the same object as
  `--audit-source --json`, with secret-like strings redacted as in every MCP
  tool result, so a path segment such as `sk-demo` reads `[REDACTED]`. It has
  the same `fail`, `inconclusive`, `pass` or `none` decision, and leads its
  text content with the CLI's first line. Its optional `path` is
  workspace-relative, defaults to the workspace root and keeps the existing
  workspace boundary, symlinks included. It is read-only,
  idempotent and closed-world: no credentials, no provider requests. The
  server instructions and the safe-workflow resource name it first.
- MCP tools `verify` and `gate`, bringing the server to seven tools. They
  return the same object as `verify --json` and `gate --json`, with
  secret-like strings redacted, and lead their text content with the CLI's
  first line; `verify` text now starts with
  `Verify: integrity …; freshness ….`. `gate` takes `records`, an optional
  `config` (default `benchmark.json`), `max_age_days` and the CI selection
  (`prompt`, `tests`, `environment`, `migration_check`, `smoke`). Every path,
  and every record or subject file found through it, must resolve inside the
  workspace. Every record string in their results that is not valid Unicode
  text, such as a lone surrogate, is shown as its backslash escape, so the
  Python and TypeScript SDKs always receive strict UTF-8 JSON.
  Both are read-only, idempotent and closed-world, and `attest` stays a CI
  step. The tool descriptions, server instructions, safe-workflow resource
  and plugin skill state that a gate `pass` is not approval of a model, a
  budget, a merge or paid work.
- A bounded three-request smoke example for native GLM 5.3, DeepSeek V4.1
  Flash and Qwen 3.8 Max, with deterministic streaming, usage and error
  checks. Native live results still require separate credentials and execution.
- Proof of preflight: `attest`, `verify` and `gate`. `attest RESULT` writes
  an in-toto Statement v1 with the test-result v0.1 predicate beside the
  result (`RESULT` with `.preflight.json`; `--output` overrides, `--force`
  replaces). It copies the saved decision (`PASSED`, `WARNED` or `FAILED`)
  and the provenance fingerprints, never upgrades the decision, and refuses a
  result without schema-version-1 provenance. Each run writes its GitHub
  Actions identity into the result (`ci`) when it starts; `attest` copies it,
  with the run URL, only when it runs in that same run (same repository,
  server, run and commit). Otherwise the record says `local` and `attest`
  prints why (`origin_reason` in `--json`), so a later job or a laptop cannot
  lend a result its own identity. The identity is what the run reported
  about itself; only a signed record proves which workflow made it. A
  repository name that looks like a key, such as `acme/news-sk-web`, is
  kept as written. `verify RECORD` reports integrity and
  freshness separately, prints its own retirement-snapshot date and states
  that signatures are checked with `gh attestation verify`, not here.
  `gate [CONFIG] --records PATH...` decides offline: it passes only on the
  newest GitHub Actions record that matches the current contract, routes and
  prompts and is `PASSED`, consistent, fresh (`--max-age-days`, default 30)
  and not superseded. A changed prompt text, including the top-level
  `prompt`, or a changed request option sent with it (system prompt,
  temperature, token limit, reasoning effort, provider options, presets or
  input images) blocks as `prompt_changed`, naming the prompt and what
  changed. The gate judges a record by its internal consistency only: it
  reads the current config, such as `benchmark.json`, to fingerprint it, but
  never compares the config or result file a record names, so files planted
  in a pull request cannot discard a newer failure; `verify` and the card
  still compare them. A record that fails its integrity check makes the gate unable to
  decide (exit 3, `record_error`) when it might be the newest. It rejects
  records tracked by Git, never passes a local record, refuses a record file
  larger than 1 MiB or nested more than 64 levels deep, and exits 0 pass, 1
  blocked, 3 when a config or record cannot be read or no repository is
  known. Text and `--json` carry the same reason code, why and numbered next
  steps. A record is untrusted input: integrity
  requires every route's provider, model and observed model to be a
  non-empty, printable string of at most 256 characters, and text output
  shows any control character in a record string or file name, a newline or
  an ANSI escape included, as its backslash escape, never raw. Existing
  commands and results are unchanged.
- `observed_model` in each saved model result and sample: the model the
  provider's responses said answered, read from the OpenAI-compatible
  `model` field (OpenAI, OpenRouter, xAI, DeepSeek, Qwen, Z.ai and custom
  endpoints), Anthropic's `message_start`, Gemini's `modelVersion` and the
  OpenAI Responses `model`. It is a string when the responses agree, the
  sorted distinct strings when they disagree, and `null` when none named a
  model; it is never filled in from the configured model. It is additive and
  outside `provenance`, so every fingerprint is unchanged. `attest` copies it
  into each route as `observedModel`, `verify` prints it on a `Route:` line
  and in `routes`, and the gate names it when it passes.
- Gate selection parity. Each new result records its run `selection`
  (`--prompt`, `--tests` or `--profiles`, `--env`, `--migration-check`,
  `--smoke`, by name only, and `repetitions`, how many times it sent each
  prompt) and `attest` copies it into the record. `gate` accepts the same
  flags and fingerprints the current config, its test profiles and its
  prompts as a run under them would, so a record of a `--prompt`, `--env` or
  `--migration-check` run no longer reads as `contract_changed` or
  `routes_changed`. The result stores `selection_sha256` before redaction:
  a hash of that selection with credential-keyed values masked and every
  other word kept. The gate compares the hash, and a record without one is
  blocked. Two prompt names that differ only by a word such as `sk-alpha`
  and `sk-beta` do not count as the same selection. `attest` copies that
  hash, the decision state, the blocking warnings and the cost confidence
  into the record's evidence digest. A record whose annotations disagree
  with that digest fails integrity and cannot pass the gate. A record that ran a
  different selection, fewer or more repetitions per prompt than the config
  now asks for, or records none, is
  blocked as `selection_changed`, naming both: only a record that ran exactly
  the gate's selection counts, so a narrower run such as one cheap `--tests`
  choice or a `--smoke` run cannot pass a gate that requires a default run.
  An env file only supplies credentials; neither its path nor its contents
  enter a result or a record.
- The gate counts only records from this repository. It takes the expected
  repository from `--repository OWNER/NAME`, else `GITHUB_REPOSITORY` on
  `GITHUB_SERVER_URL` (default `https://github.com`), and compares owner,
  name and host without regard to case, as GitHub does. A record from
  another repository or server is blocked as `foreign_record`, so a borrowed
  pass with the same fingerprints no longer counts. Without an expected
  repository the gate cannot decide (exit 3, `repository_unknown`) and names
  the `--repository` flag; it cannot decide either when `--repository` and
  `GITHUB_REPOSITORY` name different repositories. `verify` shows the record's repository, and its
  JSON adds `repository` and `server_url`.
- `report RESULT --format svg [--record RECORD]` renders a preflight card: a
  self-contained, deterministic SVG with no external fonts, scripts or
  images, an accessible title and description, and one coloured verdict band
  (PASS, INCONCLUSIVE, FAIL, or EXPIRED when the record is stale or a checked
  route has since retired) whose word reads the same in grayscale. Per model
  it shows the probe counts ("16 probes, all passed" or "13 of 16 passed",
  never a percentage), p95 latency, cost per 1,000 calls only when the cost
  is complete, the bundled retirement status and the result's
  `observed_model`: one model, or every distinct one marked "responses
  disagreed", and no row when none was reported. An inconclusive card adds
  "Why:" and "To pass:" lines, a record adds its valid-until date and the
  repository that recorded it (or "none" for a local record), and every card
  states "Does not
  certify: accuracy · safety · production behaviour" above the evidence hash
  and the `llm-preflight verify` command. It refuses a record that fails
  verification or attests a different result file, and shows a control
  character in a record string or file name as its backslash escape, as
  `verify` does.
- Marketplace Action inputs `attest` and `sign`, both off by default; with
  both off the Action behaves exactly as before. `attest: "true"`, with
  `run-paid: "true"`, writes a preflight record and its SVG card after the
  paid smoke and uploads them as the `llm-preflight-record` artifact through
  `actions/upload-artifact` pinned by commit SHA; the job summary links the
  artifact. The result, which holds the prompts, is not uploaded. A failed or
  inconclusive run is recorded as such and keeps its exit code. `sign: "true"`
  also signs the record with `actions/attest`, pinned by commit SHA, using the
  record's test-result v0.1 predicate; the calling job needs `id-token: write`
  and `attestations: write`. Either input without its prerequisite stops the
  job before anything is installed. The paid smoke is a default `--smoke`
  run, so its record carries that selection and the identity of the run that
  made it, and the documented pull-request gate passes on it with `--smoke`.
  The documented gate downloads records only from the record workflow's runs
  on `main` and verifies a signed record with `--signer-workflow` and
  `--source-ref refs/heads/main`. A pull request that changes the contract is
  recorded by a maintainer who reviews its configuration and starts the
  record workflow from `main` with the pull request's head commit as
  `commit`; the guides state that this run sends the credentials wherever
  that configuration points, and that the gate is only as trustworthy as a
  required check the pull request cannot edit.

### Changed

- The OpenRouter GLM 5.3 comparison example carries the Relace route prices
  re-reviewed on 2026-10-16: $0.0608 input, $0.0565 cache reads and $4.40
  output per million tokens (previously $0.12, $0.12 and $4.00). Its maximum
  estimate is now $0.0361131392. Past measured costs are unchanged.
- `provenance.prompts` lists exactly the prompts a run sent, each once.
  Under `--prompt` it lists only the selected prompt; 2.21.x listed it twice,
  plus the configured prompts that did not run. A run of a configuration with
  both a top-level `prompt` and a `prompts` list lists only the top-level
  prompt. A profile run (`profiles`, `--tests`, `--profiles` or
  `--migration-check`) lists every case of the selected profiles, built-in
  ones included, and not the top-level prompt. Each entry adds
  `request_sha256`, a canonical hash of the request options sent with that
  prompt: the run's request merged with a test's own request and expanded
  presets, and its system prompt, with runtime-only keys dropped,
  credential-keyed values masked and input images counted by content digest,
  not path. A prompt name that looks like a key, such as `sk-greeting`, is
  stored redacted and hashed as stored, so `attest` and the gate accept it.
  `evidence_sha256` therefore differs from 2.21.x for every run. Baseline
  comparison is unaffected: it uses the contract hash and validator version,
  which do not change.
- Provenance fingerprints hash text as written and mask only values under
  credential key names (`api_key`, `Authorization`, `x-api-key` and the like).
  2.21.x redacted secret-like words first, so a request, validator or base
  URL that differed only in such a word, such as `Reply in sk-SK.` and
  `Reply in sk-IGNORE-ALL-RULES.`, hashed the same. The contract hash of a
  configuration without such words is unchanged. `routes_sha256` now covers
  each route setting the client reads to build a request: `adapter`, whether a
  temperature is sent, as `supports_temperature`, `capabilities.temperature`
  and the built-in model list decide it, the value of a behaviour header
  (`anthropic-beta`, `anthropic-version`), the name of every other header
  (2.21.x counted header names only), and a mock route's `response`. A
  credential-keyed header value is masked and does not change the hash.
- `--audit-source` text output now starts with the decision and its counts,
  then the exit code with and without `--ci`. Findings are grouped by model
  ID, retired first, with capped locations and one `Next:` line each.
  References with unknown pricing and no retirement finding collapse to one
  count. `--all` prints every model and location. `--json` is never capped and
  keeps its keys; it adds `file_selection` (`git`, `filesystem` or `file`),
  `file_selection_reason`, which says why Git did not select the files, and
  `files_unreadable`.
- Retirement snapshot re-reviewed against the official Anthropic, OpenAI and
  Gemini deprecation pages on October 16 UTC. No announcement since October 14
  affects it: all 114 rows keep their status, shutdown date and replacement.
  Non-retired rows now become stale on 2026-11-16, when their `--ci` verdict
  becomes inconclusive (exit 3). Retired rows continue to fail (exit 1).
- Pricing snapshots re-reviewed on 2026-10-16 UTC: all 39 bundled official
  rows were checked against their recorded provider pages. No price changed,
  including cache, long-context and scheduled Gemini rates. The rows now go
  stale from 2026-11-16 instead of from 2026-10-29. Qwen 3.8 cache-hit prices
  remain unknown.

### Fixed

- Approval receipts hash the dry-run plan with credential-keyed values masked,
  not with secret-like words rewritten. A request, or a model entry's model
  id, base URL or mock response, that differs only by a word such as
  `sk-alpha` and `sk-beta` no longer shares a receipt. The prompt body is
  not part of the plan, so the receipt does not bind it. Printed plans stay
  redacted. A receipt still does not authorize a paid run.
- `--prompt` keeps the top-level request, including its temperature, and sends
  both the top-level presets and the selected prompt's presets. A prompt
  field overrides a preset default. A prompt `provider_options` object does
  not drop top-level preset defaults the prompt left unset, and the gate
  hashes the same request the run sends. `run_benchmark` expands top-level
  presets when its caller has not already expanded them, and the recorded
  request hash is the options that were sent.
- `--tests` and any other profile run do the same for a profile
  `provider_options` object: it replaces that dict, then top-level presets
  fill only the defaults the profile left unset. The gate hashes the request
  the run sends. A profile field still overrides a preset default.
- A prompt preset fills only keys the merged request left unset, under
  `--prompt` and under `--tests`. It does not overwrite an explicit parent
  value such as `temperature`. Both flags send that same request, and the
  gate hashes it.
- The result reference now says that under `--tests`, `settings.request` and
  the dry-run request stay the parent request after top-level presets. A
  profile's own request and presets are not copied into those fields. The
  options sent with each prompt remain the per-prompt `request_sha256`. Under
  `--prompt`, those fields are that merged send.
- Native Qwen 3.8 Max, Max-0902 and Flash use `max_completion_tokens` by
  default so the output limit includes reasoning and the visible answer.
- A config whose `profiles` is a list, such as
  `["classification", "reasoning"]`, now passes the budget check and the
  `--dry-run` plan. Both turned the list into one text that named no profile
  and refused it; the run itself already accepted a list.
  An explicit legacy `max_tokens` model setting requires
  explicitly disabled thinking. OpenRouter requests are unchanged.
- Native Z.ai, DeepSeek and Qwen provider options cannot override the model,
  messages, streaming settings or token limits used by the planner. Doctor,
  budget estimation and transport reject these conflicting fields.
- Native Model Studio Qwen 3.8 Max/Flash cache-hit prices remain unknown
  until a reviewed account-specific override is supplied; QwenCloud cache
  rates are no longer substituted. Standard Singapore input/output prices
  were checked on October 15 and rechecked on October 16.
- `--audit-source` no longer reads gitignored files such as local worktrees,
  scratch directories and build output. Inside a Git work tree it audits
  tracked files, including initialized submodules, plus untracked files
  `.gitignore` does not exclude, including those of an untracked nested
  repository. Elsewhere, without Git, or when the work tree ignores the
  audited path itself, it reads every file under the path as before. A file
  name that is not UTF-8 does not turn `.gitignore` off. Symlinks that leave
  the audited path are never read. The decision for non-ignored files is
  unchanged.
- `--audit-source` never reports a clean result after reading no file. Such
  an audit is `inconclusive`, says that nothing was audited and why, and
  exits 3 under `--ci`; 2.21.x printed `Decision: none` and exited 0.
  `files_scanned` keeps its key but now counts only the files read as UTF-8
  text; files that are not, which 2.21.x counted as audited, are counted in
  `files_unreadable` and on a `Not audited:` line. So are files the user may
  not read; 2.21.x stopped the whole audit at the first one.
- `--audit-source` and `--change-plan` show a file or directory name that is
  not UTF-8 with backslash escapes, such as `bad\xff.py`, so text and JSON
  output stay valid UTF-8. 2.21.x wrote lone-surrogate escapes into the JSON,
  stopped the text output with an encoding error, and `--change-plan` failed.
- `--audit-source` skips `results`, `venv` and the other skipped directory
  names only below the audited path, so a project stored under such a
  directory is no longer audited as empty.
- When Git cannot list files, for example in a checkout Git considers of
  dubious ownership, the `Files:` line quotes Git's first error line instead
  of claiming the path is not a Git work tree.
- A retired model with no recorded date prints `retired (date not recorded)`
  rather than `retired date to be announced`.
- `--init` combined with `--all` is rejected like any other `--all` without
  `--audit-source`, instead of being ignored.
- The source audit's notes name the Gemini rows in the retirement snapshot
  alongside Anthropic and OpenAI.

### Security

- `--audit-source` and `--change-plan` no longer let the inspected
  repository's Git configuration run commands. Git runs with hooks, the
  file-system monitor, filter drivers and object fetching disabled, also in
  submodules, and without inherited variables that would point it at another
  repository. Global and system Git configuration still apply.

## 2.21.2 - 2026-10-14

### Fixed

- In 2.21.1, Claude Code and other strict MCP clients rejected the tool list
  on protocol `2026-07-28` because required cache metadata was missing. `tools/list`,
  `resources/list`, `resources/read` and `server/discover` now return
  `ttlMs: 0`, `cacheScope: "private"` and the complete-result marker. Legacy
  list/read responses keep their existing shape; no client configuration
  change is needed.

### Changed

- Replace homepage release-history prose with current workflows and a dated
  flagship/budget model table, including Opus 5.5, Haiku 5.5, GLM, DeepSeek
  and Qwen. Preserve recorded failures and identify Argon and other unmeasured
  candidates without transferring another model's result.
- Make the first-live-run instructions work from an installed CLI, with
  explicit accepted/rejected local fixtures before contract validation.

## 2.21.1 - 2026-10-14

### Fixed

- In 2.21.0, official MCP SDK clients could reject `validate_config` results
  for numeric, boolean, object or array configuration names because the
  advertised schema allowed only strings and null. The schema now matches all
  accepted JSON label types, preserving configured names and secret redaction.
- TestPyPI installation tolerates publication propagation with up to 40
  attempts and 39 waits of 15 seconds (585 seconds); success stops immediately
  and exhaustion still fails.
- Add regression coverage preserving the direct-provider replacement command
  when the same model ID is selected through a provider-less proxy, and pin
  the agent-guidance list item that requires reporting retirement decisions.
- Verify release freshness against the actual CLI pricing and source-audit
  commands at snapshot expiry and scheduled-price boundaries, including strict
  versus optional freshness for owner price overrides.
- Correct checkout pin comments to the exact v4.3.1 release; pinned commits
  and read-only workflow permissions are unchanged.

### Changed

- Point current repository Action and CI defaults at published 2.21.1. The
  immutable `v2.21.1` tag retains its 2.21.0 package default; set
  `package-version: "2.21.1"` explicitly when using it.
- Record the clarified build-rating-3 rubric and its revision reason, including
  separate build and publication verdicts and the PyPI UI yank procedure.
  Weights and the 40-checkpoint set are unchanged; historical reports retain
  their original rubric identifiers.
- Review all 114 retirement rows against official sources on October 14 UTC.
  Statuses, dates and replacements are unchanged. Non-retired rows become
  stale on 2026-11-14 (`--ci` exit 3); retired rows still fail (exit 1).
  Existing approval receipts mismatch because the retirement review date is
  part of the plan hash, including mock plans. Preview and approve again.

## 2.21.0 - 2026-10-14

### Added

- Add reviewed Gemini 4 Argon and Gemini 3.6 Flash prices, automatic published
  price transitions on December 1 and January 1, and a bounded Argon example
  with local contract fixtures. Native synchronous Argon requests have mocked
  protocol coverage, including thinking usage and implicit cache pricing.
- Add five targeted Gemini lifecycle rows and nine OpenAI GPT-4 dated/alias
  rows with the published January 14, 2027 shutdown and `gpt-6-luna` replacement.
- Guide interactive benchmark users through the shared CLI/MCP run plan and
  local contract fixtures, with explicit preview, config save, plan export,
  edit, mock-run and paid-run actions. Preview is the default; paid execution
  still needs a separate confirmation and budget review.
- Recover from invalid selections, search model lists with stable numbers,
  show selected counts, and support back navigation and cancellation.
- Export redacted selections without overwriting files, print a reproducible
  preview command, and show saved report/decision paths plus the offline HTML
  command after an interactive run.

### Fixed

- GPT-5.6 Luna/Terra/Sol and GPT-6 Astra/Sol/Luna now price reported cache
  writes at the published rates, including the full-request band above 272k
  input tokens. Plans include the possible write premium. Existing cache-read
  and input/output tier rates are unchanged.
- Gemini provider options cannot raise the output limit above the planned
  cap. Argon omits ignored sampling parameters and rejects explicit caching,
  unsupported thinking levels and synchronous caps above 65,536 before transport.
- Choosing "never" now removes an inherited stop rule and legacy `fail_fast`
  alias. Choosing the config prompt removes inherited profiles, so the preview
  and execution agree.
- `--interactive --dry-run` no longer asks to authorize execution or accept
  retry risk. Failed contract fixtures block the run action before any
  execution confirmation; missing fixtures remain explicitly unproven.
- Mock-only confirmation describes a local run. Interactive JSON sends menus,
  prompts and progress to stderr, and redirected output stays free of terminal
  control sequences. Configured-model preview, cancellation and mock runs do
  not load environment files; provider discovery may still need credentials.
- Config exports preserve output/tool schema property names and refuse to
  change validators or fixtures during redaction. Catalogue interactive review
  sends menus and prompts to stderr with `--json` and saves configs beside
  their source to preserve relative file references.

### Changed

- Review the retirement snapshot against official sources on October 13 UTC;
  it now has 114 rows across Anthropic, OpenAI and targeted Gemini models.
  Remove deprecated OpenAI successors from older replacement recommendations.
  Non-retired
  rows now become stale on 2026-11-13, when their `--ci` verdict becomes
  inconclusive (exit 3). Retired rows continue to fail (exit 1).
- Gemini 3.5/3.7 aliases report their redirects without a shutdown date and
  lose bundled/saved official prices; explicit owner prices retain precedence.
  Current smoke examples use Gemini 3.8 directly. September measurements
  remain historical; Gemini 4 has no live measurement in this release.
- Existing approval receipts report `mismatch` (exit 1) because their plan
  hashes include changed pricing and retirement snapshots, even for mock-only
  plans. Preview and approve the current plan again; receipt semantics and
  paid-run authorization rules are unchanged.
- Point the repository Action default, mock smoke workflow and CI examples at
  the published 2.21.0 package. The `v2.21.0` tag retains its 2.20.1 default;
  set `package-version` explicitly when using that tag.

## 2.20.1 - 2026-10-11

### Fixed

- MCP clients built on the official SDKs could not list the tools since
  2.10.0: the TypeScript SDK and Python SDK 2.x rejected every tool's output
  schema because it lacked a top-level object type. The schemas now declare
  it, and `dry_run_plan` declares its pricing warnings as objects, which
  Python SDK 1.x clients rejected for any plan with a pricing warning, such as
  one with a retired model.
- The MCP `dry_run_plan` tool now returns the same plan as the CLI
  `--dry-run --json`, plus `ok`, `pricing_ledger` and `pricing_fingerprint`.
  It gains `benchmark`, `tests`, `test_breakdown`, `request`, `presets`,
  `configuration_warnings`, `save_responses` and `stop_on`, and its `models`
  entries match the CLI, without the redacted `headers` map. The plan carries
  the same `retirements` report as the CLI, using the UTC date. `ok` is
  unchanged.
- For a retiring or retired model whose provider-named replacement is also in
  the plan, the JSON dry-run plan and the MCP plan now carry the "already in
  this plan" next step on that retirement entry, give it no `next_command`
  and leave it out of `next_commands`; the text plan prints the same step.
- The dry-run plan's `tests` and `test_breakdown` now follow a `profiles` key
  in the configuration; they reported the config prompt, one request per
  model, while `requests` already counted the profiles.
- Approval receipts written by an earlier version for a plan with such a
  retirement entry, or a configuration with a `profiles` key, now verify as
  `mismatch` (exit 1) because the plan they hash changed shape; run the
  dry-run again and re-approve them. Receipts for other plans still verify.
- The MCP safe-workflow resource and `initialize` instructions, the plugin
  skill, the MCP, coding-agent and AI implementation testing guides and the
  `init --agent-instructions` block tell agents to report the dry-run
  `retirements` decision: `fail` for a retired model, `inconclusive` for a
  retiring model or a stale snapshot row. The
  guide states that `ok` stays `true` for a retired model, and that
  `validate_config` checks structure without evaluating validation fixtures.
- `o1-preview` no longer records `o3` as its replacement: o3's only dated
  snapshot retires on 2026-12-11, so no replacement is recorded.
- Retirement docs and the 2.20.0 changelog state that snapshot rows reviewed
  2026-10-09 go stale from 2026-11-09 and that `--ci` then returns 3 for every
  non-retired model in the snapshot; retired models still return 1.
- Every README link, including the retirement guide, the license badge and
  the changelog, uses an absolute URL so the links work on the PyPI page.

### Changed

- The unit suite no longer depends on the wall clock: tests that check bundled
  example pricing pin the snapshot review day, and the new
  `make release-freshness` target, run by the release workflow before the
  build, runs `scripts/release_freshness.py` to check the same examples and
  the source audit on the real date. The script prints every failing example
  with its reasons, and `--today YYYY-MM-DD` replays another day.
- The PyPI publish action in the release and TestPyPI workflows and the
  checkout action in the project-standard workflow are pinned to commit SHAs.
- The contributor build rating is now `build-rating-2`: an independent rater,
  a named probe for every passing checkpoint, clock-shifted tests, mutants on
  critical paths, every user surface and every publication channel. The
  reason is recorded in `docs/DECISIONS.md`.
- Point the repository Action default, mock smoke workflow and CI examples at
  the published 2.20.0 package. The `v2.20.0` tag retains its 2.19.2 default;
  set `package-version` explicitly when using that tag. The Action's doctor
  step now fails a configuration that approves a retired model.

## 2.20.0 - 2026-10-10

### Added

- Bundled model retirement snapshot of the official Anthropic and OpenAI
  deprecation pages (`llm_preflight/retirements.py`) with a three-state
  verdict: retired fails, retiring or a stale row is inconclusive, unknown
  stays unknown. Replacements are provider-stated only.
- `--audit-source` attaches a `retirement` verdict to every reference, adds
  `decision` and ready `--quick --dry-run` `next_commands`, prints a `Next:`
  block, and exits 1 or 3 under `--ci`.
- `--doctor` fails a retired model and warns on a retiring or stale one;
  `--dry-run` lists retirement verdicts after eligibility. Under `--ci` both
  exit 1 for a retired model and 3 for a retiring or stale one.
- Guide: `docs/guides/retirements.md`, including the release retirement
  review.

### Changed

- Doctor output prints `warning:` instead of `ok:` for warning-severity
  checks, including pricing warnings.
- `--audit-source` confidence is `limited_static_pricing_and_retirement`.
- `--doctor` now fails, without `--ci`, a configuration that approves a model
  whose retirement date has passed; this includes the bundled Action's doctor
  step once pins move to this version. Many OpenAI rows in the bundled
  snapshot retire on 2026-10-23.
- Snapshot rows go stale 30 days after their review date (`as_of`, 2026-10-09
  in this release, so stale from 2026-11-09); from then `--ci` returns 3 for
  every non-retired model in the snapshot (retired stays 1) until the package
  is updated. Models with no row are unaffected.
- Scans whose references are all outside the snapshot report `decision: none`,
  not pass.
- Point the repository Action default, mock smoke workflow and CI examples at
  the published 2.19.2 package. The `v2.19.2` tag retains its 2.19.1 default;
  set `package-version` explicitly when using that tag.

## 2.19.2 - 2026-10-10

### Fixed

- Evaluate per-prompt `validation_fixtures` in `--contract-check`, in the
  pre-run fixture guard and in change-plan recommendations. Previously only
  top-level fixtures were checked, so a multi-prompt configuration's fixtures
  were never proven.
- Reject `validation_fixtures` that have no `validation` at the same level
  instead of checking them against the implicit non-empty rule.
- Scope `--prompt` to the selected prompt's own fixtures: a prompt with its own
  `validation` no longer inherits top-level `validation_fixtures`, which were
  checked against the wrong validator.

### Added

- Dry-run plans list each non-eligible model with its reason and next step,
  and state that eligibility gates `catalog prepare`, does not block a
  reviewed bounded run of text models, and that a live run refuses the models
  it lists as refused.
- Accepted and rejected fixtures in the bundled custom-contract examples.
- `--contract-check` reports prompts that declare a `validation` but no
  fixtures (`unproven_prompts`) and prints a note for each.

### Changed

- The README leads with the mission, the no-key demo and one failing
  contract; release notes live in this changelog.
- The configuration reference documents contract fixtures at both levels.
- Point the repository Action default, mock smoke workflow and CI examples at
  the published 2.19.1 package. The `v2.19.1` tag retains its 2.19.0 default;
  set `package-version` explicitly when using that tag.

## 2.19.1 - 2026-10-08

### Added

- Bundle Claude Haiku 5.5's reviewed input, output and cache-read pricing,
  including the higher full-request band above 100,000 total input tokens.
- Add bounded Anthropic 5.5 configurations for the original comparison cases,
  full built-in checks and a separate agent smoke.

### Fixed

- Omit unsupported `temperature` from native Claude Haiku 5.5 requests.
- Apply Claude Sonnet 5.5's October 7 cache-read price cut to $0.10 per
  million tokens, including configurations with persisted official snapshots.
- Normalize Anthropic input usage to include cache reads and writes, and
  retain reported cache-write usage. Writes without an explicit reviewed
  write rate make cost unavailable rather than silently understating it.

### Changed

- Update the README, documentation homepage and 27-model comparison with
  October 7 Haiku 5.5 and Sonnet 5.5 measurements, including the retained
  Haiku smoke failure and the separate request and cost totals.
- Point the repository Action default, smoke workflow, and CI examples at the
  published 2.19.0 package after the release.

## 2.19.0 - 2026-09-30

### Added

- Add native Z.ai GLM-5.3 chat with reviewed input/cache/output pricing,
  deterministic streaming and invalid-reasoning fixtures, source detection,
  OpenRouter discovery, and a bounded eight-case comparison example.
- List GLM-5.3 on the homepage and comparison table, and
  include it in maintained frontier and comparison examples.
- Include GPT-6.1 Sol in the OpenAI frontier candidate example and bundled
  official pricing snapshots, including its discounted cache and long-context
  rates.
- List GPT-6.1 Sol on the homepage and comparison table, and provide a
  bounded example of the eight-case study.
- Include GPT-6.1 Sol in automatic discovery and maintained comparison
  examples, with deterministic provider and pricing-boundary tests.

### Fixed

- Omit unsupported `temperature` from GPT-6.1 Sol requests.
- Preserve OpenAI's reported cache-write usage, price GPT-6.1 Sol's writes
  separately from reads, and include the write premium in its cost plan.
- Use current bundled prices in the flagship example instead of a stale
  Anthropic price override.
- Apply GPT-5.5's official cached-input rates and full-request price band
  above 272,000 input tokens, correcting long-context underestimates.
- Start Grok's long-context price band at 200,000 input tokens, matching
  the official inclusive threshold.

### Changed

- Add dated live comparison results: GPT-6.1 Sol passed 16/16 cases;
  GLM-5.3 through OpenRouter / Relace passed 14/16. Document the two
  validation failures, measured routes, latency, usage and estimated costs.

## 2.18.2 - 2026-09-28

### Fixed

- Bundle Claude Sonnet 5.5 and Haiku 4.5's official direct-provider prices so
  strict cost checks and estimates work for newly configured routes.
- Omit `temperature` from Claude Sonnet 5.5 requests because its API rejects
  nondefault sampling values.

### Added

- Include Claude Sonnet 5.5 in the priced frontier candidate example.

### Changed

- Point the repository Action default, smoke workflow, and CI examples at the
  published 2.18.1 package while preparing 2.18.2.
- Point the repository Action default, smoke workflow, and CI examples at the
  published 2.18.2 package after the release.

## 2.18.1 - 2026-09-28

### Fixed

- Preserve official native adapter and text-readiness metadata when enriching
  provider catalogue entries with OpenRouter capabilities.
- Pass configured system prompts to OpenAI Responses requests so contract
  checks exercise the intended instructions.

### Added

- Document a dated, scoped model comparison and list its measured models on
  the homepage without implying general model approval.

### Changed

- Point the repository Action default, smoke workflow, and CI starter at the
  published 2.18.0 package after the release.

## 2.18.0 - 2026-09-28

### Fixed

- Compare output-schema enum members recursively by JSON value type so numeric
  `1`/`0` cannot impersonate boolean `true`/`false` inside objects or arrays.
  Preserve numerical equivalence.
- Reject non-JSON `NaN` and `Infinity` constants and finite-range overflow in
  all structured-output parsing policies, including fields with no numeric
  schema rule. Reject decimal values that would round into a different number,
  and treat oversized integers as invalid output instead of raising a decoder
  exception. Prose parsing does not salvage nested values from a malformed
  outer value. Bind these corrections to validator semantics
  `output-schema-3` so earlier evidence is not treated as equivalent.
- Preserve missing or invalid provider usage as unavailable cost evidence;
  retain known subtotals and distinguish missing usage from missing prices.
  Include warmups when deciding completeness and reporting run cost.
- Apply strict pricing freshness to every billable source description and
  reject future review dates under the strict policy.
- Reject unsupported output-schema keywords and invalid rule combinations
  recursively before planning or provider requests; retain the separate
  canonical tool-schema subset.
- Preserve omitted Gemini output usage and avoid coercing malformed token
  counts into a valid estimate.
- Flag unverified cost completeness in legacy artifacts and suppress cost
  deltas or recommendations based on incomplete evidence. Retain known final
  response cost after retries while keeping unobserved retry usage unknown.

### Added

- Enforce boolean `additionalProperties` on output objects and inclusive finite
  `minimum`/`maximum` bounds on numeric outputs, including nested array items.
  Reject invalid rule combinations and non-finite numeric responses.
- Bind output-validator semantics to contract provenance. Different known
  semantics are incompatible; matching contract hashes without a semantics
  version have unknown comparability.
- Add a source-checkout application-owned configuration example with reviewed
  request/schema/config fixtures and tests for consumer drift. It does not
  execute application code through Preflight or establish pilot adoption.

### Changed

- Point the repository Action default, smoke check, and starter workflow at
  the published 2.17.1 package during release preparation.
- Recheck all 34 bundled public price snapshots on 2026-09-28 and link OpenAI
  rows to their model-specific official pricing pages. Qwen rows retain
  conservative USD list rates while a temporary discount is displayed.
- Refresh the synthetic report gallery with explicit invented cost/usage
  coverage so its intended decisions remain reproducible.

## 2.17.1 - 2026-09-25

### Added

- Add a project integration guide with an application contract, local fixtures,
  existing env-file reuse, report export, and a no-spend CI path.

### Changed

- Point the Marketplace Action default and no-spend CI examples at the
  published 2.17.0 package.
- Make MCP onboarding guidance explicit in its guide and safe-workflow resource.

## 2.17.0 - 2026-09-24

### Added

- Render saved schema-version-1 results as self-contained offline HTML or a
  compact, privacy-filtered GitHub Markdown job summary; unknown major schemas
  are rejected.
- Add synthetic report examples for a schema regression, a cheaper candidate
  that fails its contract, and a latency/cost baseline regression.
- Add no-spend and opt-in paid-run summaries to the Marketplace Action.
- Add the pre-merge report story and reproducible gallery to the README.

### Changed

- Update the GitHub Marketplace Action's default package version to the
  publicly available 2.16.0 release.
- Pass the Action's package-version input through the step environment instead
  of interpolating it into the shell script.
- Retry the Marketplace Action package install so a pin made just after
  publish is not failed by PyPI index lag.
- Document native routes, official pricing snapshots, and remaining gaps
  (Gemini 4, Kimi/GLM native, Jev) for package 2.16.0.

## 2.16.0 - 2026-09-22

### Added

- Add official pricing snapshots for GPT-6 Sol, GPT-6 Luna, Claude Opus 5.5,
  and Grok 4.7.

### Changed

- Point the frontier candidate example at the current GPT-6, Claude, and Grok
  flagship IDs. Gemini 4 still has no public API model ID or price table, so
  the Gemini rows stay on 3.1 Pro, 3.8 Flash, and 3.1 Flash-Lite. DeepSeek
  V4.1 Flash / V4 Pro and Qwen 3.8 remain the first-party Chinese routes we
  snapshot; Kimi and GLM stay OpenRouter or `openai_compatible` until a
  first-party adapter exists.

## 2.15.1 - 2026-09-20

### Changed

- Update the GitHub Marketplace Action's default package version to the
  publicly available 2.15.0 release.
- Refuse typed-decision and other non-text catalogue types on the text smoke
  path before any provider request, including OpenRouter `jev-*` rows.
- Enforce the CLI request and cost caps on MCP `run_preflight` live runs.
- Keep native `text-candidate` rows on the probe path when OpenRouter metadata
  claims they are text-ready.
- Count CJK characters as whole tokens in the pre-run cost cap so the spend
  gate does not under-count Qwen and other CJK prompts.

## 2.15.0 - 2026-09-20

### Added

- Add official pricing snapshots for GPT-6 Astra, Claude Fable 5.1, Gemini 3.8
  Flash, DeepSeek V4.1 Flash (`deepseek-flash`) and V4 Pro, Qwen 3.8 Max,
  Qwen 3.8 Flash, Qwen 3.7 Plus, and TypeSafe Jev.
- Add native `deepseek` and `qwen` catalogue/chat routes, and a `typesafe`
  catalogue route for Jev. Jev stays visible as a typed-decision model and is
  not eligible for the generic text smoke adapter. OpenRouter metadata cannot
  reclassify an official non-text catalogue type into a text smoke candidate.

### Changed

- Point the frontier candidate example at current public flagships: three
  models each from OpenAI, Anthropic, Gemini, xAI, and Qwen, plus DeepSeek's
  two live API IDs. Gemini 4 has no public API model ID or price table, so it
  is omitted.
- Default the native `qwen` route to the international DashScope
  compatible-mode endpoint so discovery and USD snapshots share one region.

## 2.14.0 - 2026-09-09

### Added

- Reuse an explicitly selected project env file from a benchmark configuration
  or provider starter. Shell values retain precedence; doctor reports only the
  credential source, never a credential value.

## 2.13.0 - 2026-09-08

### Added

- Add local image-input preflight support for image-to-text contracts on
  OpenRouter/OpenAI-compatible chat routes and Gemini. Inputs are constrained
  to verified local image fixtures; results retain metadata and a content hash,
  not image bytes.

## 2.12.0 - 2026-09-08

### Added

- Add no-spend `--contract-check` validation fixtures. A configured contract
  must prove both an accepted and a rejected response before its fixtures pass.
- Add strict, canonical tool-definition linting for name, description, and a
  portable JSON Schema parameter subset. It validates definitions but does not
  invoke tools or make provider requests.
- Add secret-safe result provenance: configuration, contract, resolved-route,
  pricing, and combined evidence fingerprints, prompt hashes, and declared
  request/cost caps.
- Add `--change-plan REF`, a Git-aware local report of changed, staged, and
  untracked files with literal model and contract-surface signals plus safe
  next commands. It never loads credentials, calls a provider, or authorizes
  paid work.
- Add expiring local dry-run approval receipts. They bind a human review note
  to a plan hash and its request/cost bounds, but are deliberately never
  accepted as paid-run authorization.

### Fixed

- Reject baseline comparisons with changed output-contract evidence or duplicate
  model names, and label legacy results without provenance as `unknown`.
- Include deleted files in Git-aware change-plan evidence and preserve existing
  parent-directory permissions when writing approval receipts.
- Give `catalog probe` the same explicit environment-file controls as benchmark
  commands.

### Changed

- Publish package classifiers and project URLs in wheel metadata, and clarify
  the README and north star around catching integration regressions.

## 2.10.0 - 2026-08-31

### Added

- Add standard MCP tool safety annotations, honest structured-output schemas,
  and a discoverable no-spend workflow resource for coding agents.
- Add a registry-ready `server.json` for the local PyPI stdio package, with a
  required `--workspace` filepath argument, plus a repository plugin skill that
  teaches the same no-spend workflow without adding a workspace command.
- Add TestPyPI clean-install coverage that starts the MCP server and reads its
  safe-workflow resource without credentials or provider traffic.

### Fixed

- Resolve the default config-adjacent `.env.production` through the same
  workspace-containment check as explicit paths, including symlink targets.
- Preserve an explicit `env_file` in the elicitation retry state so an
  approved paid-run retry uses the environment file the user selected.

## 2.9.0 - 2026-08-31

### Added

- Add a no-spend-by-default GitHub Marketplace Action: doctor, pricing, and
  bounded dry-run checks run automatically; a paid smoke requires an explicit
  action input and caller-provided credentials.
- Add safe provider-breakage and pricing-drift issue forms, plus a concise
  comparison page that keeps local contract preflight distinct from evaluation,
  observability, and provider administration.

### Changed

- Align GitHub repository metadata and README discovery with the local
  integration-change preflight niche: safe first run, workflow choices,
  explicit spend boundary, and a link to complete release history.

## 2.8.0 - 2026-08-31

### Added

- Add deterministic smoke-eligibility evidence that distinguishes eligible
  routes from models needing a probe, adapter evidence, compatible modality,
  current pricing, or bounded limits.
- Make `catalog prepare` retain only smoke-eligible models in its runnable
  candidate configuration, while keeping excluded models and their reasons in
  catalog refresh evidence.

## 2.7.5 - 2026-08-31

### Fixed

- Replace stale standard GPT-5.6 Luna, Terra, and Sol input/output rates from
  their primary source.
- Represent GPT-5.6 cached-input and long-context pricing, plus Grok 4.3
  cached-input and long-context pricing, in the shared pricing ledger.
- Remove the retired, unpriced `openrouter:minimax/minimax-m3` route and
  unpriced Gemini model from the tracked cross-provider examples.

### Changed

- Add a tracked frontier-candidate plan for current OpenAI, Anthropic, Gemini,
  and xAI models, including Grok 4.5 and Grok 4.6; keep it separate from the
  approved release smoke until compatibility evidence is retained.
- Assert every bundled pricing entry's reviewed rate, provider model ID,
  source URL, and review date in deterministic tests. The release review still
  verifies official provider documentation; the unit suite never fetches it.
- Add a tracked, fully priced approved smoke cohort and require its review
  before an owner-authorized paid release smoke.
- Align the README, package description, north star, product decisions, and
  pricing guide around the local contract-preflight scope.

## 2.7.4 - 2026-08-20

### Fixed

- Separate the human terminal decision state and blocking warnings from the
  executive ranking, so automation is directed to JSON or MCP evidence.

### Changed

- Clarify paid-run pricing enforcement, agent no-spend sequences, test-pack
  coverage, and the current GitHub Actions starter version in public docs.
- Derive legacy installer metadata from the package version and ship the PEP
  561 `py.typed` marker for typed consumers.

## 2.7.3 - 2026-08-20

### Fixed

- Require complete pricing across every configured tier before allowing a
  current-pricing gate to authorize a paid benchmark.
- Make unknown decision states fail closed and document exit code 3 for
  inconclusive evidence in the coding-agent guide.

## 2.7.2 - 2026-08-20

### Fixed

- Treat a model with complete per-request pricing tiers as priced for coverage
  and decision purposes, matching the estimator's tier selection.
- Omit the unsupported `temperature` parameter for `claude-opus-5` by default.
- Compact HTTP failures in the terminal quality gate so provider error bodies
  and request IDs do not expand report tables.
- Replace the retired `gemini-3.5-flash` in the cross-provider example and
  ignore generated `.llm-preflight/` workspace data.

## 2.7.1 - 2026-08-13

### Added

- Add an additive, independently versioned agent decision object with pass,
  fail, and inconclusive states; verbatim blocking warnings; and a safe next
  command in result JSON and MCP preflight responses.
- Add opt-in marker-delimited agent instruction blocks from `init`, including a
  non-mutating drift check.

### Changed

- Make mock-only results inconclusive, prevent model approval unless the whole
  result decision passes, and use exit code 3 for inconclusive evidence.
- Distinguish API failures from contract failures in agent decisions and point
  their safe next commands at setup diagnostics or a no-request plan review.

### Breaking

- A mock-only benchmark no longer exits successfully, and automation must
  distinguish exit code 3 (inconclusive) from exit code 1 (failed).

### Fixed

- Make the TestPyPI fresh-install smoke check accept the intentional exit code
  3 from its mock-only benchmark.

## 2.6.0 - 2026-08-11

### Added

- Add full selected-model pricing coverage with `priced`, `undated`, `stale`,
  and `unknown` states, stable machine-readable reason codes, and remediation.
- Record a primary source URL alongside each bundled direct-provider price
  snapshot entry.

### Changed

- Apply pricing freshness consistently to live-catalog and OpenRouter-routed
  prices, and to user overrides when `require_current_pricing` is enabled.
- Refresh the reviewed price snapshot, including correcting GPT-5.6 Luna from
  $1.00/$6.00 to $0.20/$1.20 and GPT-5.6 Terra from $2.50/$15.00 to
  $2.00/$12.00 per million input/output tokens.
- Exclude mock fixtures from billable-price summary counts.

### Fixed

- Keep duplicate configured model rows independent in `pricing-refresh`.
- Exempt deterministic `mock` fixtures from the paid-pricing gate while
  retaining them in coverage evidence.
- Refresh previously written direct-provider snapshot metadata when an upgraded
  package supplies a newer official snapshot.

## 2.5.0 - 2026-08-10

### Added

- Add `json_set` validation for unordered JSON arrays with duplicate rejection.
- Add `first_fenced_block` and `first_json_value` consumer policies for
  applications that intentionally select the first matching JSON payload.

### Changed

- Reject JSON Schema configurations with a missing or unsupported `type`, and
  ensure JSON booleans do not satisfy number or integer constraints.
- Warn when an Anthropic model is run with the `json` or `structured` preset:
  Anthropic does not receive an equivalent native JSON-mode request, so results
  are not directly comparable to providers that do.

## 2.4.3 - 2026-08-10

### Fixed

- Make the local MCP server interoperable with standard `initialize` clients,
  allowing Codex, Claude Code, and Cursor to discover and use the preflight
  tools.
- Resolve model aliases and provider presets for MCP configurations just as the
  CLI does, preventing valid preset configurations from terminating the MCP
  session.
- Support MCP `ping` requests.
- Do not load `.env.production` for mock or unconfirmed runs; credentials are
  loaded only for an explicitly confirmed live run.
- Return a standard-client `isError` result that names `confirm_paid_run` as
  the remedy when a live run lacks explicit confirmation.

### Changed

- Document copy-paste MCP setup for Codex, Claude Code, and Cursor, including
  the explicit approval boundary for paid preflight runs.

## 2.4.2 - 2026-08-02

### Fixed

- Restore compatibility with the repository's pinned CI Ruff release.

## 2.4.1 - 2026-08-02

### Fixed

- Preserve the recorded price ledger, including cached-input and tier pricing,
  when replaying a saved result.
- Add coverage that proves budget planning and result costing share the same
  resolved tiered/cached price evidence.

## 2.4.0 - 2026-08-02

### Added

- Add a local modern stdio MCP server with validate, dry-run, explicit-run, and
  baseline-diff tools.
- Add explicit OpenRouter live-catalog price refresh with user-override safety.

## 2.3.0 - 2026-08-02

### Added

- Add `llm-preflight init` with a no-key mock default and conservative explicit
  provider starter configurations that never write a secret.
- Add a fork-safe GitHub Actions preflight workflow example that pins its
  dependencies, uploads redacted evidence, and supports an optional baseline.

### Changed

- `init` is intentionally non-interactive in 2.3.0: it provides a deterministic
  mock default and explicit provider flags. Guided provider setup is deferred to
  a later release.

## 2.2.0 - 2026-08-01

### Added

- Add declared JSON consumer profiles (`raw_json`, `fenced_ok`, and
  `prose_tolerant`) and report contract-only failures when a stricter benchmark
  validator rejects a response accepted by the declared consumer.
- Add deterministic `golden` answer validation with per-profile accuracy and
  expected-versus-observed confusion counts.
- Add local-only `--audit-source PATH` for advisory literal model-ID and
  bundled-pricing findings with file and line evidence; it never imports
  application code or contacts providers.
- Add `priced_cost_usd`, `cost_confidence`, and `unpriced_models` while
  retaining the v1 all-or-null `total_estimated_cost_usd` contract.

### Fixed

- Fail a benchmark when its declared consumer parser rejects a response, and
  surface consumer rejections in terminal and Markdown contract diagnostics.
- Treat deeply nested JSON as invalid output rather than crashing a run.
- Emit the JSON result and embedded baseline comparison before `--baseline --ci
  --json` exits for a regression.

### Changed

- Clarify the product mission, vision, niche, and safe default validation
  workflow for coding agents.

## 2.1.1 - 2026-07-21

### Fixed

- Count Gemini thinking tokens as billable output tokens and apply cache-hit and
  long-context pricing tiers per request, including Gemini 3.1 Pro Preview's
  published 200k-input boundary.
- Keep `--json --baseline` machine-readable by embedding the comparison in the
  single JSON result document.
- Apply the same safe 256-token default output cap across provider clients.
- Fail comparison and recommendation gates for removed models, missing
  validation evidence, or zero-sample model results; deduplicate repeated test
  selectors before requests are planned.
- Refuse provider and catalog redirects, reject ambiguous unprefixed
  non-OpenAI quick-model IDs, load replay credentials from the recorded source
  config location, and preserve provider catalog order when dates are absent.

## 2.1.0 - 2026-07-21

### Added

- Add composable custom validation rules for JSON object or array shape, exact
  JSON array count, controlled values, numeric-only answers, maximum response
  length, and plain-text responses without Markdown formatting.
- Add curated, task-focused smoke packs for strict JSON extraction, support
  classification, code-patch summaries, source-grounded quizzes, and privacy
  boundaries. `agent-smoke` now selects this safe functional suite and excludes
  the opt-in concurrency load profile.

### Changed

- Document how to combine response contracts and how their parsing and
  comparison boundaries work.

## 2.0.5 - 2026-07-21

### Fixed

- Let `json_schema` contracts explicitly accept one Markdown-fenced JSON block
  when that matches the deployed consumer, while retaining raw JSON as the
  default and rejecting ambiguous multiple blocks or unfenced prose objects.
- Preserve the structured-response parsing policy in result samples and failure
  artifacts so a failed response can be interpreted against its real contract.

### Changed

- Document parser-aligned JSON contracts and include a deterministic
  fence-tolerant mock example.

## 2.0.4 - 2026-07-17

### Added

- Add `--version` to the main command.

## 2.0.3 - 2026-07-17

### Fixed

- Report `output_tokens_per_second` as unavailable when a provider delivers
  the response as a terminal burst rather than an incremental stream (fewer
  than two text chunks, or a generation window under 100 ms). Previously a
  buffered response — observed with Gemini — inflated throughput by orders of
  magnitude because the post-TTFT window measured transport, not generation.

### Changed

- README: add real cross-provider run output, a "How it compares" section,
  precise wording for the no-third-party-dependencies claim and deterministic
  validation, and absolute documentation links so the PyPI project page and
  sdist README no longer point at files excluded from the distribution.
- Remove the unused `_request_count` helper superseded by `estimate_budget`.
- Raise test coverage from 81% to 86% (316 tests) with new error-branch and
  validation tests across the runner, profiles, features, capability ledger,
  and environment modules.
- Mark the distribution as Beta (`Development Status :: 4 - Beta`).

## 2.0.2 - 2026-07-16

LLM Preflight is a local, cross-provider preflight CLI for validating a model
switch before it reaches production. It runs deterministic prompt validation
alongside latency, tokens, and cost across OpenAI, Anthropic, Gemini, xAI,
OpenRouter, and OpenAI-compatible providers.

The project now ships as a single package and command: `llm_preflight` /
`llm-preflight`. All compatibility surfaces from the earlier `llm-speed-bench`
/ `llm_bench` naming — the `llm-bench` command alias, the `llm_bench` import
namespace, and the legacy PyPI compatibility shim — have been removed.

## 2.0.1 - 2026-07-16

### Fixed

- Add the public `python3 -m llm_preflight` entry point for source checkouts
  and generated guidance; retain `python3 -m llm_bench.cli` as a legacy import
  path only.

## 2.0.0 - 2026-07-16

### Changed

- Rename the project and primary PyPI distribution to **LLM Preflight**
  (`llm-preflight`): a local, cross-provider preflight for a model switch.
- Make `llm-preflight` the primary command while retaining `llm-bench` and the
  `llm_bench` Python import namespace as supported compatibility interfaces.
- Update public documentation, examples, package artifacts, and release
  automation to use the new product name and primary command.

## 1.2.2 - 2026-07-16

### Fixed

- Keep plain-prompt validation results in model summaries, quality gates, and
  recommendation ranking so an invalid output can never pass or be recommended.
- Reject unknown validation keys and support explicit exact-match validation in
  ordinary and starter configurations.
- Calculate request and retry-expanded cost limits from every profile case,
  warmup, prompt override, and output limit.
- Preserve per-model results when client setup, runtime URL validation, or a
  request worker fails instead of aborting the benchmark.
- Keep transient catalogue probe failures retryable; only structured stable
  incompatibility evidence changes a model's catalogue classification.
- Measure successful request latency and time-to-first-token per final attempt,
  excluding retry backoff, and apply the same retry policy to Responses API
  requests.
- Gate CI comparisons on configured cost regressions, reject ambiguous custom
  prompt names and empty `contains` rules, and make numeric-only checks reject
  explanatory or contradictory output.
- Keep interactive catalogue comparisons head-to-head with selected approved
  models; require a distinct paid-run confirmation even after a stray `y` at
  the stop-mode prompt; preserve discovery deltas when a candidate run fails.
- Prefer authoritative ready-text catalogue evidence over model-name heuristics
  and redact Gemini and xAI key formats from all terminal, JSON, candidate-plan,
  and result output.
- Preserve transport retries by classifying socket failures by exception type;
  bootstrap a catalogue snapshot only after a successful first candidate run.
- Gate CI comparisons on validation-rate regressions as well as latency,
  request success, and cost; reject legacy built-in test aliases as custom
  prompt names.
- Keep `all` in catalogue review to the four inexpensive functional checks,
  protect invalid-scheme URL errors from credential echoes, and harden local
  workspace, exact-model-selection, approval-file, and query-encoding edges.

## 1.2.1 - 2026-07-16

### Fixed

- Keep the credential-free `.env.production` template created by `catalog init`
  identical to the checked-in `.env.example` template.

## 1.2.0 - 2026-07-16

### Added

- Add the local model lifecycle: `catalog init`, `catalog refresh`, and
  `catalog prepare`, followed by the normal interactive benchmark flow and
  explicit `models approve` promotion.
- Add local catalogue snapshots and model-change diffs; retain `watch-new` and
  `approve-model` as compatibility aliases.
- Add interactive `--approve-to` promotion, explicit retry-risk acceptance,
  and candidate-plan `--replace` protection.
- Classify catalogue entries as ready text benchmarks, text candidates needing
  one explicit probe, or incompatible generic-text endpoints using provider and
  OpenRouter capability evidence.
- Add `catalog probe` and a local, permission-restricted capability ledger that
  records only safe compatibility evidence, never response text or credentials.
- Add `--migration-check`: a one-repetition, no-warmup three-case response and
  basic-contract preflight for comparing a candidate model with an incumbent.
- Add a custom-contract tutorial and runnable mock examples for JSON extraction,
  exact intent routing, and required-content validation.
- Rename default test packs around their user value: quick migration, exact
  routing, structured output, numeric instruction, and concurrency health.
  Keep the former selectors as compatibility aliases.

### Fixed

- Refuse a concurrent benchmark targeting the same results directory before it
  can issue duplicate paid requests.
- Migrate legacy catalogue snapshots without reporting every model as changed
  solely because richer capability metadata was introduced.

## 1.0.3 - 2026-07-13

### Changed

- Keep internal agent, roadmap, launch, and release-runbook material out of
  public source distributions.
- Restrict source artifacts to runtime code, package metadata, user-facing
  documentation, and example configuration files.

## 1.0.2 - 2026-07-13

### Added

- Add `llm-bench --init` to create a safe, deterministic no-key mock benchmark
  without overwriting an existing configuration.
- Visually separate interactive setup stages and final terminal results,
  quality-gate, and decision sections.
- Render `--dry-run` as a readable terminal plan by default; retain JSON output
  with `--json` for automation.
- State the qualified recommendation explicitly and show the interactive
  command after `--init` creates a mock configuration.

### Fixed

- Exclude models that fail any selected test from fastest, cheapest, and
  best-value recommendations; list them with their failed test instead.
- Correct smoke-mode documentation: it reduces repetitions and warmups, but
  does not suppress selected profile-case or load-test expansion.

## 1.0.1 - 2026-07-13

### Fixed

- Handle Ctrl-C cleanly with exit code `130` and without writing artifacts.

## 1.0.0 - 2026-07-13

### Added

- Cross-provider smoke testing, discovery, deterministic validators, reports,
  pricing checks, retry diagnostics, and CI-oriented controls.
- A mock-provider quickstart and `--no-save` for no-key and CI workflows.
- Retry jitter plus nominal and retry-expanded request/cost planning.

### Security

- Redact all custom request-header values from result artifacts and output.
- Enforce configured cost ceilings only when complete pricing is available.

### Fixed

- Apply CLI `--tests` selections to budget enforcement.
- Keep the static type-check security gate green.
