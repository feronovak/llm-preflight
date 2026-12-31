# Retirement fix pull request

**Last reviewed:** 2026-12-22. The Action mode needs 2.27.0.

A model ID your repository names can be retired. This workflow opens a draft
pull request that replaces it with the replacement the provider names, runs
the no-spend checks, and, only after a repository member with write access approves one bounded
paid check, runs your contract against the replacement and reports `pass`,
`fail` or `inconclusive`. It never merges anything. It runs in your own GitHub
Actions with your own keys; llm-preflight hosts no service and collects no
telemetry.

The decisions live in the [`retirement-pr` command](../reference/cli.md); the
Action mode only runs Git and `gh`. To try the edit without GitHub, run
`llm-preflight retirement-pr --config benchmark.json --body body.md` in a
checkout: it edits the files and writes the pull request body, and calls no
provider. It refuses (exit 2) a checkout with uncommitted changes to tracked
files, or a file it would edit that the repository does not track (untracked,
ignored or inside a nested repository) or that is marked `skip-worktree` or
`assume-unchanged`, changed or not; commit them first, or pass
`--allow-dirty`. A Git LFS file that still matches its committed pointer is not
a change. The Action passes the flag when the installed package has it,
so a job whose earlier step changed a tracked file still works.

During preparation the command stages the source changes, candidate and pull
request body before replacing any file. Keep their paths distinct. The command
needs writable files and directories and a filesystem that supports hard links
for backups. A read-only target stops preparation with exit 2. If a replacement
fails, the command tries to restore earlier files and remove newly created ones.
A crash, power loss or a second filesystem error can interrupt recovery. Check
`git diff` and `git status` before retrying.

## When the replacement refuses a setting

The replacement keeps your request settings, and it can refuse one of them.
With a refused setting, `retirement-pr` and `migrate --output` exit `2` and
write nothing, and the Action step fails. The message names the setting; change
or remove it and run again.

In Anthropic `provider_options`, `claude-opus-5-6` and `claude-sonnet-5-6`, the
replacements for `claude-opus-4-5-20251101` and `claude-sonnet-4-5-20250929`,
take less than the models they replace; see
[Claude request checks](native-providers.md#claude-request-checks). In 2.32.0
the replacements were other models and both commands exited `0`. `stream` and
`stream_options` are refused on every model.

A Gemini 4 replacement, such as `gemini-4-carbon` for `gemini-4-argon`, refuses
a `thinkingLevel` it does not list (`MINIMAL`, for one), a `thinkingConfig` that
is not an object and `cachedContent` in `provider_options`. It also refuses a
`request.max_output_tokens` that is not a positive whole number or is above
65,536.

A replacement on the Anthropic adapter or with `adapter: openai_responses`
refuses `request.input_images`.

## Set it up

1. In the repository, turn on **Settings > Actions > General > Allow GitHub
   Actions to create and approve pull requests**. Without it the pull request
   cannot be opened.
2. Copy [the template](../../examples/github-actions/retirement-fix-pr.yml) to
   `.github/workflows/retirement-fix-pr.yml`. It needs `package-version`
   `2.27.0` or later. The key goes in the `approved-check` job only; change
   `OPENAI_API_KEY` to the variables your `benchmark.json` names. The template
   pins the Action by commit SHA with the version as a comment; keep both
   when you update it.
3. Keep your contract in `benchmark.json`: the prompt, the tests and the
   models you use today. It is the contract the replacement is checked
   against. See [output contracts](output-contracts.md).

The template has two jobs.

| Job | Runs on | Can | Cannot |
|---|---|---|---|
| `prepare` | `schedule`, `workflow_dispatch` | push the `llm-preflight/retirement-fix` branch, open or update the draft pull request (`contents: write`, `pull-requests: write`) | read a secret, call a provider |
| `approved-check` | `issue_comment`, from an owner, member or collaborator with write access | run the one paid check, edit the pull request body, mark it ready (`contents: read`, `pull-requests: write`) | push, merge |

`approved-check` checks out the default branch and never the pull request
head, so the contract it runs and the key it holds are never exposed to the
changes of the pull request.

## What the pull request shows

When a Python call that uses a swapped model still breaks on the replacement, the
body starts with a "Calls that still break after this swap" table: the call, the
rule, what to change and the provider page, at most 25 rows. A line below counts
the calls that need review, and another says what the table leaves out: swapped
references no listed call covers (only Anthropic Messages calls in Python are checked),
calls with a model that cannot be read (such as `settings.MODEL`) and files that were not read. The pull request does not edit these calls, and they change
neither the verdict nor the approval line. The table covers calls whose file has
the swapped ID and whose model is written as a literal or bound once to one; run `llm-preflight --audit-source . --all` for
[every call](retirements.md#calls-that-still-break-after-a-swap). It uses the
bundled rows, not a models data file.

A replacement the provider names but the bundled tables hold no retirement row
for is still written, and its `New` cell says `not verified: no retirement row`.
In the `--json` output that entry of `swaps` also has
`replacement_status: "unknown"`; other entries do not have the key.

`prepare` replaces the literal IDs that
[`--audit-source`](retirements.md) reports as `retired` or `retiring` and
leaves every ID with no named usable replacement, every stale row and every
file under `.github/workflows/` alone, as well as the candidate file and
llm-preflight's own records (anything under `.llm-preflight/`,
`*.preflight.json` and JSON files with an `approvals` key) and a symbolic
link to another file (`reason: symlinked_file`; the file it points to is
edited under its own path when the scan reads it, and otherwise left for you to
change by hand) and a file inside a git submodule (`reason: submodule`; change it in that
submodule's repository, since the Action cannot stage it); the body lists those under "Not changed". A model row with a price or another key the candidate
does not copy (`config_row_has_overrides`) in a JSON file other than `--config`
is left alone too (in any file that holds JSON, whatever its name), because the replacement would keep the old model's prices;
change that row by hand. The skip itself never makes the verdict `inconclusive`. The source scan gives no verdict for a Bedrock model ID, so it is neither
edited nor listed. When a Python, JavaScript or TypeScript expression joins an
ID to other text with `+`, such as `"o3" + suffix`, review the complete ID by
hand. The command skips the joined literal even beside a plain ID on the same
line. An ID written as several joined strings, or only with a
suffix such as `gpt-4o@001`, is reported but not edited
(`reason: token_not_found`). With a date suffix, such as `gpt-4o@20250414`, and
a retired or retiring ID before `@`, the reason is `alias_unmapped`, since
Vertex AI sets its own dates. A suffixed value on the same line as the plain ID,
as in `["gpt-4o", "gpt-4o@20250414"]`, is listed with its own reason, also when
the plain ID is swapped. The row names the ID before `@`.

An ID that only names a model is left as it is and listed with
`reason: not_used_as_model`: a dictionary or object key (also a TOML table
header), a comparison (`==`, `!=`, `case` and `in`; JavaScript
`["..."].includes(m)` and `.indexOf(m)`; and `==` or `!=` inside `${{ }}` in
JSON, YAML and TOML), an index such as `PRICES["..."]`,
or the key argument of a lookup such as `.get`, `.startswith`, `.hasOwnProperty`, `Object.hasOwn` or
`.set` with two arguments. In Python, JavaScript and TypeScript, parentheses
around the ID, or around a list it is compared in, change nothing:
`[("...")].includes(m)`, `(["..."]).indexOf(m)` and `PRICES[("...")]` are left
as they are too. Inside `${{ }}`, parentheses around the ID change nothing
either: `('...') == inputs.model` is left as it is. The same holds in a
single-quoted YAML value, where the quotes are doubled:
`'${{ ''...'' == inputs.model }}'`. Add the new model there yourself if the
code needs it. A key and a value on one line are decided separately. A price written beside the ID as a value, as in `("gpt-4o", 30)`
or `Price("gpt-4o", 30)`, is still swapped, because it cannot be told from an
ordinary call setting. When every ID found only names a model, the decision is
`none` and no pull request is opened; `--json` lists them.

JavaScript and TypeScript are classed from their tokens, not by a full parser,
so read the diff before you merge it: an unusual construct can be classed the
wrong way. A list compared through a variable or through `new Set(["..."])` is
still swapped.

It opens one pull request for the repository and updates it on later
runs. The branch is one commit on the tip of the default branch, so do not add
commits to it by hand. A run that finds the same replacements on the same tip
changes nothing, so the verdict of an approved check stays. When the default
branch has moved or a new ID appeared, the branch and body are rebuilt, and a
pull request already marked ready goes back to draft because its content
changed. Start the workflow from the default branch: from any other branch it
exits 1.

The verdict is `inconclusive (paid check not approved)` and the pull request is
a draft until the paid check has run. With no `benchmark.json`, a config with
only `prompts`, an unbounded plan, an ID the contract does not cover, or a
contract row (found under `models`, `aliases` or `environments.<name>.models`,
whatever its provider) with settings beyond `model`, `provider`, `base_url`, `api_key_env`
and `api_version`, or one the smoke does not test (another provider, no
`provider`, a custom `base_url`; such a row is left unchanged), the body says why and offers no approval line; see
[output contracts](output-contracts.md) and `llm-preflight init`. A config with
only `prompts` also has no plan or cost: set `profiles` to the prompt names to
run, or add a `prompt`.

## Approve the paid check

The body prints one line with the request count and cost ceiling of the plan:

```text
/llm-preflight approve requests=8 max-usd=0.0040 plan=1a2b3c4d
```

A repository owner, member or collaborator with write access copies it into a
comment on the pull request. The comment must hold exactly that line. The check runs only when the
plan rebuilt from the default branch now has the same 8-hex prefix and its
possible requests and maximum cost fit inside the numbers in the comment; one
comment gives at most one run, and re-running the job does not run it again
(comment again to approve). The workflow `if:` checks the
commenter's association; the Action step checks it again, and also that the pull
request is the open `llm-preflight/retirement-fix` branch of this repository, so
a copied workflow that drops the `if:` still refuses a stranger. The step also
asks GitHub for the commenter's permission on the repository and skips unless
it is `write` or `admin` (`maintain` counts as `write`); if GitHub does not
answer, the job fails before any request. It also skips when the pull
request is not a single commit on the tip of the default branch that the check
tests; run `prepare` again, then comment.

| Result | The pull request |
|---|---|
| `pass` | the body shows the verdict, the requests made and the tested default-branch commit; it is marked ready for review |
| `pass`, but the pull request head moved during the check | the body shows the verdict; it stays a draft, or goes back to one if an earlier check had marked it ready; the job ends with exit 1 |
| `fail` or `inconclusive` | the body shows the reason; it stays a draft, or goes back to one if an earlier check had marked it ready; the job ends with exit 1 or 3 |
| GitHub refuses the body edit or the head read after the check | the step tries to leave the pull request as a draft, also one an earlier check had marked ready, and says in the log and job summary when the pull request may still be marked ready; the job ends with exit 1 |
| the paid check is interrupted (exit status 128 or higher) | the step does not touch it, so one that an earlier check had marked ready stays ready; check its state by hand. The job summary says provider requests may already have been billed; the step ends with that status |
| refused (other text, another plan, lower bounds) | nothing changes and no request is made; the job ends with exit 2 and a reason in the log |

A comment from anyone else, on another pull request, or one that does not start
with `/llm-preflight approve` is ignored: the template skips the job for a
stranger or other text, and on another pull request the step writes a notice in
the job summary.
Merging stays a human decision.

## Limits

- A pull request opened with `GITHUB_TOKEN` starts no other workflow, so your
  tests do not run on it by themselves. To have them run, pass a token of
  your own (a fine-grained personal access token or a GitHub App token with
  `contents` and `pull-requests` write) as the Action's `token` input and as
  the `token` of the `prepare` checkout step.
- `retirement-pr` cannot be combined with `run-paid`, `attest` or `sign`.
- The snapshot is the one bundled in the package version you install: a row
  older than 30 days is skipped, so keep the
  [pin current](../automation/github-action.md#keep-the-pin-current).
- The check proves your contract on the replacement for the models and
  prompts in `benchmark.json`; IDs outside it are listed as not covered.
