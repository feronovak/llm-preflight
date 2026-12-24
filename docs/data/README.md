# Data files

**Last reviewed:** 2026-12-22 · **As of:** v2.33.0

Recorded observations and ratings kept as evidence for the documentation. Nothing here is read at runtime.

| File | What it holds |
|---|---|
| `model-comparison-*.json` | One eight-case measured run per file: method, totals and one row per model (validity, latency, tokens, estimated cost). The [observed model comparison](../guides/observed-model-comparison.md) is built from them. |
| `gemini-4-hydrogen-smoke-2026-11-13.json` | One live smoke request for `gemini-4-hydrogen`: the request checks that applied and the reported cost against the bundled rates. |
| `gemini-4-neon-smoke-2026-11-19.json` | One live smoke request for `gemini-4-neon`: the request checks that applied and the reported cost against the bundled rates. |
| `gemini-helium-smoke-2026-12-19.json` | One live smoke request for `gemini-helium`: the reported cost against the bundled rates. |
| `mistral-large-4-0-greedy-sampling-400-2026-11-13.json` | The captured HTTP 400 from `mistral-large-4-0` for a request with `temperature: 0` and no `top_p`, and the same request without `temperature` passing. The [native providers guide](../guides/native-providers.md) cites it. |
| `model-comparison-2026-12-19-mistral-5-flash.json`, `model-comparison-2026-12-19-mistral-5-nano.json` | The eight-case measured runs of `mistral-5-flash` and `mistral-5-nano` on 2026-12-19, one model per file, in the same format. |
| `model-importance.json` | A tier and a one-line reason for every model in the bundled pricing and retirement data. |

## Model importance

`model-importance.json` rates each bundled model so it is clear how much each one is tested.

| Tier | Which models |
|---|---|
| 1 | Current-generation general-purpose text models a team would pick today: the flagship and main sizes of OpenAI, Anthropic, Google Gemini and xAI, and the newest flagship of each other natively supported provider. The measured comparison draws mainly on these. |
| 2 | Other generally available text models: dated snapshots, older generations still active, specialised variants. |
| 3 | Previews, restricted or invite-only access, deprecated or retiring models, and OpenRouter-only models. |

Each row has `provider`, `model`, `tier` and `reason`. A test (`tests/test_model_importance.py`) fails when a bundled model has no row or a row names a model that is not bundled.
