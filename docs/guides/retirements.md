# Model retirements: the bundled snapshot and its verdict

**Last reviewed:** 2026-12-22

Providers retire models on published schedules. llm-preflight bundles a
hand-reviewed snapshot of the official Anthropic, OpenAI, selected Gemini, Foundry
(`MAI-Thinking-1`), Amazon Bedrock (Region-dated EOL rows), MiniMax (retired models) and Mistral (deprecated and retired) deprecation/model pages
and reports, for every model ID it meets, whether that page lists it as
retired or retiring, the retirement date, and the replacement the provider
names. No network request is made; the snapshot ships with the package.

Run it on any repository, with no configuration file:

```bash
llm-preflight --audit-source .
```

```text
Decision: fail — 42 files audited; 57 model references: 6 retired, 2 retiring or stale, 31 unknown. Oldest bundled row reviewed 2026-12-15, 11 days ago.
Exit 0 — add --ci to exit 1 on this decision.
Files: tracked by git, plus untracked files .gitignore does not exclude.
Coverage: 57 model references found, 31 unknown, 3 runtime-built, 1 skipped.
Retired:
  claude-3-haiku-20240307 (5 references) — retired <date>, replacement claude-haiku-4-5-20251001
    app/models.py:12
    app/summarize.py:40
    config/models.yaml:3
    2 more locations — use --all
    Next: llm-preflight --quick "<your prompt>" --models anthropic:claude-3-haiku-20240307,anthropic:claude-haiku-4-5-20251001 --dry-run
  gpt-4-32k (1 reference) — retired <date>, no single replacement recorded
    app/legacy.py:8
    Next: no single replacement recorded; read the page, choose one and preflight it (https://developers.openai.com/api/docs/deprecations)
Retiring or stale:
  gpt-4o (2 references) — retiring <date>, replacement gpt-6-luna
    app/chat.py:21
    tests/test_chat.py:9
    Next: llm-preflight --quick "<your prompt>" --models openai:gpt-4o,openai:gpt-6-luna --dry-run
Unknown (no data): 31 references, 5 also without a bundled price — use --all to list them.
```

The first line is the decision and the second the exit code it produces.
Findings follow, grouped by model ID: retired models first, then retiring or
stale ones, most-referenced first. The default output shows ten models and
three locations for each; `--all` prints every model and location, including
the unknown references, those that are active but have no bundled price, and
where each runtime-built or skipped model is. `--json` always contains every
reference.

## What the scan reads

A model is found by where it is, not only by its name:

- YAML (including workflow files), TOML and JSON: the value of a key that has
  `model` or `models` as a word, also written as one word with what precedes
  or follows it (`default_model`, `MODEL`, `modelId`, `fallback-models`,
  `llmmodel`, `modelname`, `model2`), quoted or, in YAML, bare, and the text items of a
  list under it. A direct text entry of one word in a mapping or table under
  such a key is counted as skipped. In YAML the value may be on the line after its key,
  also as a `>` or `|` block of one line, and a `{...}` or `[...]` may span
  lines. A plain value that goes on over a later line is one value: at a model key
  it is counted as skipped, or as runtime-built when it holds a template, and
  elsewhere it is not reported. A list inside a list
  (`- - ID`, `- [ID]`, `[[ID], ID]`) is read too. A list goes on after an item
  whose own model key holds a list or a later value, as `- o1` after `- model:`
  and its list. A line that holds only templates, such as `{{- if x }}`, ends
  no list, also at or left of the column of the list's key; a key after it still
  does.
  In a `[...]` list an item in brackets, such as `{id: a}`, is passed over when
  there is a `]` on the list's first line. A block of several lines is not read
  as one value, so IDs listed on unquoted lines under `models: |` are not
  read. Single lines in it can still be read, such as a quoted bundled ID or a
  `model: ID` line, but a `>` or `|` in its text opens no block. An anchor or
  tag before a value (`&a`, `!!str`) is not part of it. In YAML, `value:` beside
  `name: MODEL` (a name of one word that is a model key, as in a Kubernetes
  `env` entry, with `name` first) is read as the value of that key, also as a
  block of one line.
- JavaScript and TypeScript: the same keys, with a quoted or backtick value,
  also in parentheses or `{...}`, after `||`, `??`, `&&` or a nested call such
  as `pick(f(x)) || "..."`, or as a branch of `? :`, also behind a condition with
  `>`, `<`, `>=`, `<=`, `&&` or `!name`. A string that is compared, joined or indexed is not read, and behind a name
  that marks a secret only a bundled ID is. The value may be on a later line, and
  comments before it or inside a list or object are passed over. A list is read
  past an item that is not a plain string, such as a call, an object or a list,
  with brackets followed four deep; an item nested deeper ends the list.
- Python, read from its syntax tree without running it: keyword arguments,
  assignments, dict keys, parameter defaults, and `os.getenv`,
  `os.environ.get` and `.get` defaults under such a name, also inside `or` and
  `if`/`else`; the `default` of a `--model` command line option
  (`add_argument`, `option`) and of a `Field` or `Option` declaration. A file that does not parse is read line by line like
  JavaScript, without its `#` comments. Known SDK calls whose model is positional or has another name
  are read in files that import the SDK: `openai` `engine=`, Gemini and Vertex
  AI `GenerativeModel("...")` and LangChain `init_chat_model("...")`.
- `.env.example`, `.env.sample`, `.env.template` and `.env.dist`: `KEY=value`
  lines, also with `export`, read as above. An unquoted value is read only when
  the line ends after it or a comment follows. A comma-separated list, quoted
  (`"a, b"`, also with spaces before a comma or inside the quotes) or unquoted
  with no space (`a,b`), is read item by item; under a name that marks a secret
  it is not split. A folder scan
  reads no other env file. One given as the path is read the same way if its
  name ends in `.example`, `.sample`, `.template` or `.dist`; any other is
  searched for quoted known IDs only.
- Anywhere else, a bundled ID, or a name that starts like a known family (such
  as `gpt-` or `claude-`), when it is a whole quoted string, a whole unquoted
  YAML value (under a key, as a list item, on the line after its key, or in
  `[...]` or `{...}`, not in a `>` or `|` block) or a whole value of an env
  template. An unquoted one needs a hyphen, a route or an `@` date there, so that `O3` in
  `opt: [O1, O2, O3]` is not read as a model. It may have a route in front, such
  as `openai/`, `openrouter/…/`, `azure/`, `azure_ai/`, `bedrock/` or
  `vertex_ai/`. A bundled ID gets its row's verdict there too, except behind
  `openrouter/` and the four routes named below.

A value at a model key is a reference when it is one word with a letter and
either a digit or a hyphen, and is not a URL or a file name. A key that ends in
a word such as `type`, `dir`, `path`, `url`, `version`, `provider` or `config`
does not name a model, unless its value has a known family prefix or is a
bundled ID. A key with a
word that marks a secret (`password`, `passwd`, `pass`, `pw`, `pwd`, `pin`,
`secret`, `token`, `key`, `auth`, `access`, `sas`, `signature`, `credential`,
`jwt`, `bearer` and the like) does not name a model, whatever else it says:
`MODEL_DB_PASSWORD` does not. `pass` counts only as a whole word, so
`DBPASS_MODEL` and `bypass_model` do name one. By position, only an ID that has a
bundled price or retirement row is reported under such a key. The same holds for
a fallback beside a lookup of such a name, such as
`os.getenv("API_KEY") or "..."` or `process.env.API_KEY || "..."`. Another value
under such a key is counted as skipped, without its name, when the key ends in a
model word (`first_pass_model`) or is an entry of a mapping below a model key;
`MODEL_API_KEY` is not counted. None of this decides which names are printed.
A reference with no snapshot row is `unknown (no data)`: it is counted, never
dropped. An ID that is exactly one bundled row's ID takes that row's
provider, except Bedrock and Foundry IDs, which stay `unknown`. When rows of two
providers hold that ID, the stricter verdict counts. An ID behind `azure/`,
`azure_ai/`, `bedrock/` or `vertex_ai/` is counted as unknown, with no provider
and no verdict, and `retirement-pr` leaves it alone: that route follows dates of
its own. An ID behind `openrouter/` is counted as unknown too: the snapshot has
no OpenRouter rows. `models/` is not such a prefix, and neither is a provider word such as
`gemini/` (the LiteLLM route): it gets that provider's verdict. An ID behind a
prefix that is not a known route is not named.

The `Coverage:` line counts the rest. A model is runtime-built when it is a
`${...}` or `{{...}}` template, a YAML alias, `process.env.X` without a
default, a Python f-string at a model key, or a `model`, `model_id` or
`model_name` argument that is not a literal. A value at a model key that is not
an ID, such as `local`, is skipped. Neither changes the decision or the exit
code. A known family ID quoted inside a runtime-built value, such as
`${{ inputs.model || 'gpt-4o' }}`, is still a reference with its verdict. A
value that the redaction rules recognize as a secret is not reported.

Inside a Git work tree the scan reads the files Git considers part of the
project: tracked files, including those of initialized submodules, plus
untracked files that `.gitignore` does not exclude. An untracked nested
repository that is not ignored is read as the filesystem walk would read it.
Outside a work tree, without Git, or when the work tree ignores the path
itself (a project inside a dotfiles repository that ignores `*`), it reads
every file under the path. Both modes skip `.git`, `.venv`, `venv`,
`node_modules`, `__pycache__` and `results` directories below the path; the
path itself may sit inside one. They read only `.py`, `.js`, `.mjs`, `.cjs`,
`.ts`, `.tsx`, `.json`, `.yaml`, `.yml` and `.toml` files and the four env
templates above, and never follow a
symlink out of the path. The `Files:` line and the JSON `file_selection` field
(`git`, `filesystem` or `file`) report the mode used; in `filesystem` mode the
line and `file_selection_reason` say why Git was not used.

Git runs without letting the audited repository run a command: its hooks,
file-system monitor, filter drivers and object fetching are disabled,
including in submodules. Global and system Git configuration still apply.

The same verdict appears in `--doctor` and `--dry-run` for the models a
configuration approves.

Bundled retirement rows were rechecked on **2026-12-22**, except three OpenAI
rows, the nine non-retired Bedrock rows and the three deprecated Mistral rows (**2026-12-19**), the nine Gemini rows that cite the deprecations page and the two Daybreak alias rows (**2026-12-29**), the retired Bedrock Sonnet 4 row and the MiniMax and other Mistral rows (**2026-12-23**; retired, so `--ci` keeps returning `1`, while `migrate` and `retirement-pr` report them `snapshot_stale` from day 31 after that review), the
`gemini-4-argon` row (**2026-12-21**; retired since 2026-12-15, so `--ci` keeps returning `1` and the 2027-01-21 age limit never applies), the two Meta rows (**2026-12-15**; retired since 2026-12-16, so `--ci` keeps returning `1` and the 2027-01-15 age limit never applies), the twelve retired OpenAI gpt-5 and o3 rows (**2026-12-16**), and the `MAI-Thinking-1` row (**2026-12-18**).
Non-retired rows become stale on **2027-01-22** (day 31; the three OpenAI rows, the non-retired Bedrock rows and the three deprecated Mistral rows on
2027-01-19, the `MAI-Thinking-1` row on 2027-01-18, the non-retired Gemini rows and the two Daybreak alias rows on 2027-01-29). `--ci` then warns for active models and exits 3 only with `--require-fresh-data`, or once the row is more than 90 days old; retiring models still return `3` and retired models `1`. Pricing snapshots have their own review dates and expiry.

To turn the findings into a draft pull request that swaps the IDs and checks
the replacement, see the [retirement fix pull request](retirement-fix-pr.md).

The replacements `claude-opus-5-6` and `claude-sonnet-5-6` refuse some request
settings the older models took, so `retirement-pr` and `migrate --output` can
exit `2` and write nothing: see
[when the replacement refuses a setting](retirement-fix-pr.md#when-the-replacement-refuses-a-setting).

## Which model names are printed

The scan prints a model name only if it is in the bundled price or retirement
tables, or is an alias of a row there, or has a row in your
[models data file](../reference/configuration.md#your-own-model-rows). Any
other model is shown by file and line and counted. Nothing else from inside a scanned file is printed, except
the matched field word in a change plan.

A name is printed when the last part of the ID, in any letter case, has a
bundled price or retirement row, or is an alias the retirement table resolves
(such as `claude-sonnet-4-latest`), and any text before it is only known
provider words, `openrouter` or `models`. So `openrouter/openai/gpt-4o` is
named, and `openai/<other text>/gpt-4o` gets no name and no verdict. A model
without a name is listed as `path:line`, under `name not shown` with `--all`,
and has `model: null` in JSON: open the file at that line to read it. This
covers `--audit-source`, `--change-plan`, the MCP `audit_source` result,
`retirement-pr` and the Claude Code plugin's Stop message. File paths are
printed as they are.

## What the scan does not see

The scan reads what [What the scan reads](#what-the-scan-reads) lists. It reads
comments and documentation strings for quoted known IDs too, so an ID named
only in a comment counts. It does not see:

- away from a model key or argument, a made-up name, such as
  `LLM = "my-tune-7b"`, or an ID with a prefix that is not a route above, such as
  `openai:gpt-4o` or a Bedrock `anthropic.claude-…` ID with no bundled row (a
  bundled one is counted, with no verdict);
- away from a model key or argument, an unquoted `o1` or `o3` in YAML or an env
  template, such as `primary: o3`;
- a JavaScript or TypeScript string after `!(…)`, `typeof` or arithmetic in the
  same expression, or after calls nested more than one deep (`f(g(h(x)))`),
  brackets over several lines or more than 100 characters in them;
- in an env template, the IDs of an unquoted list with a space after a comma,
  of a list with an empty item or with one item and a trailing comma
  (`a,,b`, `a,`), and of a list with an item that holds other characters than
  letters, digits and `_ . : / @ -`, such as `+gpt-4`: it is not split;
- in a YAML `[...]` list, an unquoted ID after an item that has brackets more
  than two deep, an apostrophe as in `it's`, a `#` outside quotes or more than
  1,000 characters, or after a pair whose value is a list or mapping
  (`[a: [x], ID]`, `[a: {x: y}, ID]`);
- in a YAML `[...]` list, an unquoted ID after an item in brackets with a quote
  that does not start a value right after `[`, `{`, `,` or `:` and at most one
  space, such as `{id:  'x'}` (two spaces), `{id: !!str "x"}` or
  `{{ .Values.m | default "a" }}`;
- in a YAML `[...]` list, an unquoted ID after an item in brackets that has
  anything but `,` or `]` after it, such as `${P}gpt-4` or `{{ p }}gpt-4`;
- in a YAML list over several lines with no `]` on its first line, a made-up
  name, `o1` or `o3` in or after an item in brackets, and an ID after such an
  item on the same line; a known ID with a hyphen that starts its own line, or
  is in such an item, is still found;
- unquoted text in other formats than YAML and env templates;
- the values of a mapping under a model key, such as `model:` with `name: …`
  below it: they get no verdict, unless the value is a known ID, as above. A value of one word is counted as skipped; a label of several
  words is not counted, unless it is a template such as `{{ .Values.model }}`. Deeper levels, and lists of mappings,
  are read only at their own model keys;
- in a YAML list under a model key, an item on a template's own line, as in
  `{{ if x }}  - o3`, at any column; where that line is at or left of the column
  of the key, the items after it too;
- in YAML, a value or a `[...]` list on the line after a template line that is
  at or left of the column of its model key, as in `model:`, `{{- if x }}`,
  `o1` or `models:`, `{{- if x }}`, `[o1, o3]`;
- in YAML, a list under a model key in one template branch after a mapping in
  the other, as in `models:`, `a: b`, `{{- else }}`, `- o1`;
- in YAML, what follows the first `}}` inside a `{{/* */}}` comment that holds
  another `{{ }}`: the rest of the comment is read as YAML, which can end a
  model list or start one;
- in a YAML list under a model key, items at another column than that of a
  commented-out item, where a `{# #}` or `{{/* */}}` comment that opens right of
  the key's column holds that item: it counts as an item of the list, as in
  `models:`, then an indented `{#`, `- old`, `#}`, then `- o1` at a deeper
  column;
- shell text inside a workflow `run:` block, and JavaScript and TypeScript
  variables;
- a Python name's value: a model passed by a name is counted as runtime-built
  unless the literal bound to it is itself reported;
- IDs built by concatenation or chosen at run time, which get no verdict;
- in a folder scan, other files (`.env`, `.go`, `.md` and so on).

It can also report too much. In YAML, the first line of a value that goes on is
still reported when the next line looks like something else: a comment or a key;
a line that starts with `<`, `%` or a template; inside `[...]` or `{...}`, a line
that starts with `- `, `[`, `{` or `:`. So is an ID on the second line of a value
below its key when that line is indented less than the first, and an ID below a
`>` or `|` in block text that is indented less than the block's own `>` or `|`,
or that follows a template line at the start of a line. Block text is also still
read so where the block's column is in doubt: its `>` or `|` shares a line with a
template or follows a flow key such as `[a, b]:`, and in rarer layouts, such as a
second `? :` pair in one mapping or a `>` or `|` below a quoted key that holds
` #` and has an anchor or tag. In an env template,
a quoted sentence with a comma, such as `NOTE="gpt-4, really"`, is read as a
list, so `gpt-4` is reported. In TypeScript, type arguments are read as
comparisons, so `t<string>(x ? "label-1" : "label-2")` at a model key reports
both strings.

An ID of a known family with a date suffix, such as `claude-3-haiku@20240307`,
is reported as `claude-3-haiku` with that verdict, and `retirement-pr` does not
edit it. This covers a quoted value, an unquoted YAML value after a `model:`
or `model_id:` key, and an unquoted `@` and eight digits that end a whole YAML
value or env template value under any key, or an item of an env list. An
unquoted dated ID that a key marking a secret reads by position gets no verdict:
under `MODEL_PASSWORD` it is not counted, under `first_pass_model` or
`auth_models` it is counted as skipped, and under `password` below `model:` as
one `unknown` ID without its name (skipped for an ID such as `o3`).
The snapshot holds no Vertex AI rows. The verdict is the one of the ID before
`@`, except when that ID is retired or retiring and `@` is followed by eight digits: Vertex AI
sets its own dates, so the result is then `alias_unmapped` and `inconclusive`
(`--ci` exits 3), with no replacement or retirement date. A use of the same ID
without the suffix on the same line keeps its own verdict.

A model ID in one of the unseen forms gets no retirement verdict from the scan,
and an exit 0 is not evidence that none is in use.

## Calls that still break after a swap

The call check covers Anthropic Messages calls in Python, and no other provider
or language. Code in another language, and calls to other providers, get the
model ID audit only.

Swapping the model ID is not always enough: the new model may refuse a setting
the old one took. `--audit-source` reads the calls of your Python files and
prints, after `Coverage:`, a line such as:

```text
Calls: 6 found; 3 still break, 1 needs review, 2 need only the new ID.
```

The calls with a finding follow, those that break first and at most ten, with the
rule, what to change and the provider page it comes from. A call with nothing but
unchecked values is only counted; `--all` lists every call. When rules or model rows of a models data
file judged a call, an `Overlay:` line above them names the file. The check is
offline and advisory: it runs no code and leaves the decision and exit code as
they are. Add
`--fail-on-call-sites` to `--ci` to exit 1 on a call that breaks.

A models data file can change the rules, a model's behaviour or its retirement
row. When that clears a call the bundled data alone reports as breaking, the call
also shows the bundled judgement. With `--fail-on-call-sites` it still exits 1
if the file was `.llm-preflight/models.json`, found by default, and the exit line
names the model and the file. A file named with `--models-data` decides. A file
can always make the check stricter.

Each call is judged against:

1. the named replacement, when its model is retired or retiring;
2. otherwise its own model, which catches an ID that was swapped while
   `temperature=0` stayed;
3. when the model cannot be read (`settings.MODEL`), the models this scan finds
   for the provider anywhere else: the named replacement of a retired or retiring
   one, and any other that has a behaviour row. Nothing is then more than
   `may_break`, and the call needs review;
4. when the model cannot be read and the scan names none, every model with a
   behaviour row. Only what all of them report is shown, as `may_break`.

To ask about one model instead, pass `--to MODEL` with `--audit-source` (`to`
for the MCP `audit_source` tool). Every checked call of MODEL's provider is then
judged against MODEL, whatever its own model or named replacement is. A call
whose model cannot be read is still no more than `may_break` and needs review.
MODEL needs a behaviour row, which today only Anthropic models have; any other is
refused with exit 2, and the message lists the models that can be chosen. An
alias or a known prefix such as `anthropic/` is accepted, and the new ID is
reported without the prefix and in lower case. A call already on MODEL under
another spelling, such as its alias, keeps its own ID and is never `swap_only`;
it is `ok` when nothing else is found. A MODEL that is retired or retiring is
accepted, but no call judged against it is `ok` or `swap_only`: it is at least
`needs_review`, and its `target_reason` and the text output give the status and
date. Retirement verdicts and the decision do not change.

A string, number, `{...}` or list that a module assigns to a name once is read
where a function uses that name. A name that is bound anywhere else in the file
(a second assignment, an import, a parameter, a local, `global`), or that is
changed, is not read. A `{...}` or list is read only when every use of it,
in any scanned file, passes it to an SDK call, or only tests or prints it: one
that is returned, copied, stored or handed to other code is not. In a function,
a name that another scanned file binds or deletes (`app.MODEL = ...`) is not read
either. Another file may
read an item of a `{...}` or list (`app.KW["a"]`, `.get`, a loop) when it holds
only strings and numbers, or when the item is only tested, printed or sent. No name is read in a file that
uses `globals`, `locals`, `vars` or `exec`, also as an attribute such as
`builtins.globals`, or `sys.modules[__name__]`.

| Rule | Reported when |
|---|---|
| `sampling_parameters` | `temperature`, `top_p` or `top_k` is set to a value the model refuses. An accepted value is `may_break`: API version `2026-10-21` removed all three |
| `temperature_with_top_p` | both are sent |
| `thinking_type` | A literal thinking budget without `thinking.type` is `still_breaks`. If a runtime update could supply the type, the check requests review. `thinking.type` is one the model does not accept, or effort is `xhigh` or `max` with `disabled` on Claude Haiku 5.5 or Opus 5, or with `between_tools` on Claude Sonnet 5.5. With thinking `enabled` on Claude Haiku 4.5, Opus 4.5, Opus 4.6 or Sonnet 4.6, also a `budget_tokens` under 1024, or a `budget_tokens` not below `max_tokens`. Thinking `enabled` with no `budget_tokens` at all is `still_breaks`. A budget not below `max_tokens` is `still_breaks` on Opus 4.6, where nothing allows it, and `may_break` on the others: interleaved thinking allows it there, and the header that turns it on may be set where the scan cannot see it. An Opus 4.5 call is judged against its replacement, so these budget limits do not decide its result unless `--to` names Opus 4.5 |
| `forced_tool_choice` | `tool_choice` forces a tool and the model refuses that, or refuses it with thinking `enabled` |
| `assistant_prefill` | the last message is an assistant turn with its text written out and the model refuses prefill. Content that is a value made at run time, such as a variable or a reply sent back to continue it, is `may_break`. A list written out that holds anything but text blocks, such as `[block]`, gets no finding: `messages` is listed as not checked. Claude Haiku 4.5 and Opus 4.5 take a prefill, but not one whose written text ends in a space, tab or line break (`still_breaks`), and not with `output_config.format`: `still_breaks` when both are written out, else `may_break`, as with the SDK's `output_format`. An Opus 4.5 call is judged against its replacement, so this limit does not decide its result unless `--to` names Opus 4.5 |
| `first_block_read` | `content[0]` is read and the reply can start with a thinking block (`may_break`). Not reported with thinking `disabled`, with `between_tools` and no `tools`, or with a forced `tool_choice` the model accepts and thinking `adaptive` or unset |
| `max_tokens` | the target thinks when `thinking` is omitted, the current model does not, and the call passes `max_tokens` with no `thinking` (`may_break`). Thinking counts toward `max_tokens`, so the reply can be cut off. Every value but a literal `0` is reported, because the [Sonnet 5.6 migration guide](https://platform.claude.com/docs/en/models/sonnet-5-6/migration-guide#thinking-off-use-cases) says only how much to add: at `low` effort, about 1,024 for classifiers and chat and about 16,000 for coding, agents and documents. Above 21,333 the Python SDK requires streaming. Not reported with a forced `tool_choice` the target accepts. When the current model's default is unknown, as for Claude 3 Opus, Claude 3 Haiku, Claude 3.5 Haiku and Claude 2, `model` is listed as not checked instead |

A result is `still_breaks`, `needs_review`, `swap_only` or `ok`. A call that
could not be read in full is never `ok`: its `not_checked` list names the value
built at run time, the `**kwargs`, an `extra_body` that is not a literal, the
response, the model with no behaviour row, or `behaviour data` (below). A literal
`extra_body` is read as part of the request. One that is not read in full can
replace any argument, so nothing in that call is then more than `may_break`. The
same holds for a `**kwargs` that cannot be read, which may hold an `extra_body`,
unless the call writes its own `extra_body` and it is read in full. Python refuses
an argument passed twice, so such a `**kwargs` only adds arguments the call does
not write: a break on the written ones stays certain, and a finding that depends
on a missing argument is `may_break`. A name or `**kwargs` is read when the same function, or the
module as above, binds it once to a literal; if it may change afterwards, is held under a second name or is
handed to other code, nothing from it is more than `may_break`. A list copy made
with `[*name]`, `name.copy()`, `+` or `*` (`name * 2`) shares its messages, so
storing it under a name or handing it on counts as a second name. A dict copy
made with `name.copy()`, `{**name}`, `name | {...}` or `dict(**name)` shares only
the lists and dicts inside the original. Such an entry counts as changed, and is
at most `may_break`, when a use of the copy can reach it: changing, storing,
returning or handing on the copy or anything inside it. A literal key limits this
to that entry. `update`, `clear` and `keys`, replacing or deleting an entry of the
copy, printing it or passing it to an SDK call, and an entry written again after a
leading `**name` do not count. Strings and numbers in the original stay certain.

A model's behaviour row has a review date. More than 30 days after it, the row
never clears a call: a call that would be `ok` or `swap_only` is `needs_review`,
`not_checked` names `behaviour data`, `target_reason` ends with the date, and the
text output counts such calls on an `Old behaviour data:` line. What breaks on
the old row is still `still_breaks`. No exit code depends on the age, also with
`--require-fresh-data`. Update llm-preflight, or add a reviewed row of your own.

Only a model the bundled tables or your models data know is printed, and only
when nothing but known route words, such as `anthropic/`, stands before it.

`response` means the check could not see every use of the reply. It follows
reading fields such as `usage`, `stop_reason` or `parsed_output`, `content[-1]`, a loop over
`content` that checks each block's type, and a stream's `text_stream`. A loop
over the stream's events, returning
the reply, passing it on, `model_dump()` and anything else it does not follow
are reported as not checked, on models whose reply can start with a thinking
block.

A call counts when its file imports the SDK, its literal model is that
provider's, or it passes `max_tokens` and a `model` that cannot be read. Without
the import, a call whose `model` or `max_tokens` arrives only in a `**kwargs`
that cannot be read, or whose literal model is not a recognized Claude ID, is not
counted, with one exception. A call with a `**kwargs` that cannot be read and no
literal model counts when a scanned file imports `anthropic` or names a Claude
model. It is never more than `needs_review`. A call that passes `to`, `from_`,
`body` or `thread_id`, or goes through `threads`, is another SDK's and stays out.
The limits:

- Python only, and Anthropic Messages (`create`, `stream`, `parse`, also under
  `beta`) only. Each call is read from its own file. Other scanned files are
  read only to see whether they change a module constant it uses
  (`app.MODEL = ...`, `setattr(app, "MODEL", ...)`); that constant is then not
  read.
- An import is matched to scanned files by its dotted name. A module beside the
  importing file comes before a same-named one elsewhere, except one in a
  directory above it, such as at the scan root or in `src/`, which can be meant
  too. When an import can mean more than one scanned file, such as `import app`
  with `a/app.py` and `b/app.py`, the constant is not read in any of them, so a
  call that breaks there is `needs_review`.
- Not every change is seen, and a call that works can then be `still_breaks`.
  It is missed, for example, when it comes from a file outside the scan or one
  that does not parse, through `app.__dict__`, `vars(app)` or
  `getattr(app, "KW")`, through a name another module re-exports, from code that
  is handed the module or given `**name`, as in `send(**BASE)`, or in a module
  reached through `__import__`, a loop, a second alias, an attribute
  (`self.cfg = app`) or a tuple assignment
  (`a, b = app, 1`). `monkeypatch.setattr` and `mock.patch` are not counted.
- Message batches are not read.
- `messages.with_raw_response.create` and `with_streaming_response` calls are
  not read at all, and not counted.
- A call made through a reference to the method, as with
  `asyncio.to_thread(client.messages.create, ...)`, `functools.partial` or
  `create = client.messages.create`, is not found and not counted.
- Effort is read only in the three combinations of the `thinking_type` rule. A
  level or a `thinking.type` that cannot be read there is listed as not checked.
- A type check before `content[0]` changes nothing: a reply that thinks starts
  with a thinking block, so code that expects text there finds none.
- Limits that apply only with thinking on are not checked: Opus 4.6, Sonnet 4.6,
  Opus 4.5 and Haiku 4.5 then refuse any `temperature` but 1, any `top_p`
  outside 0.95 to 1 and any `top_k`, which this reports only as `may_break`.
- Whitespace at the end of a prefill is seen only in text written out. A prefill
  that ends in a value made at run time, such as `f"Answer: {start}"`, can be
  `ok`.
- In a repository that uses Claude, another SDK's `messages.create(**kwargs)`
  is counted too, as `needs_review`.
- A model's behaviour is data with its source and date. Add or replace a row in
  [your own model rows](../reference/configuration-schema.md#models-data-file).

## Verdicts

| Status | Meaning | Decision |
|---|---|---|
| `retired` | The retirement date is today (UTC) or earlier, or the page lists the model as retired. | fail |
| `retiring` | A future retirement or deprecation is announced. A row older than 30 days stays `retiring`, with a note in its reason. An alias redirected to another model with no shutdown date is `active`, unless the page also calls it deprecated. | inconclusive |
| `stale` | The row lists the model as active and was reviewed more than 30 days ago, counted in UTC days like the pricing snapshot. Update llm-preflight or read the official page. | inconclusive |
| `active` | The official page lists the model as active and the row is fresh. | pass |
| `alias_unmapped` | An ID with no row of its own that could stand for one or more dated snapshot rows, and no safe single mapping: an OpenAI alias without a row of its own, such as `gpt-4o-search-preview` (OpenAI moves aliases to new snapshots), or an Anthropic alias whose candidate rows disagree, or a Vertex AI dated ID such as `claude-3-haiku@20240307` whose ID before `@` is retired or retiring. The verdict lists `alias_candidates`; name the dated snapshot ID your provider routes to (for a Vertex AI ID, check its date there). | inconclusive |
| `unknown` | No snapshot row. Absence is not evidence. | none |

An ID is first looked up in lower case. An Anthropic alias without a row of its own (`claude-opus-4-1`, `claude-sonnet-4-0`, `claude-3-7-sonnet-latest`) takes the verdict of the dated rows `<alias>-YYYYMMDD` when every one of them has the same status, retirement date and replacement; the verdict then carries `matched_id`, the newest of those rows, and is as old as the oldest of them. OpenAI aliases are never derived that way: an OpenAI alias has a verdict only through a row of its own, recorded when OpenAI's pages tie the alias to a retirement date, or when the alias's own model page calls it deprecated. `gpt-5`, `gpt-5-mini`, `gpt-5-nano`, `gpt-5-pro`, `o3` and `o3-pro` have such rows because the deprecations page lists each with the shutdown date 2026-12-11. With `--audit-source --ci`, `alias_unmapped` exits 3 where such an alias used to be `unknown` and exit 0.

A stale row with a past retirement date is still `retired`; a date does not
age. Unknown is never a verdict: it covers every provider without a bundled
snapshot and every ID the pages do not list.

When no model is in the snapshot the aggregate decision is `none` and the exit
is 0; the scan prints `Decision: none` rather than pass, because nothing was
verified. The same applies to what would be a `pass` when more references have
no snapshot row than have a verdict: too little was verified.

When the scan reads no file at all, the decision is `inconclusive` and
`--ci` exits 3: an audit that read nothing has no evidence. A selected file
that is not UTF-8 text, that the user may not read, or that is over the size
limit (2 MiB for a `.py` file, 16 MiB for any other) is not audited, and
neither is anything in a folder that cannot be listed; the output counts such
files and folders on a `Not audited:` line. Either makes the
decision `inconclusive`, unless a retired model already makes it `fail`, and
`--ci` then exits 3, also when stale rows would only warn. When no file was
read, the first line says so and why, for example:

```text
Decision: inconclusive — nothing was audited: the path holds no source file outside skipped directories. Oldest bundled row reviewed 2026-12-15, 11 days ago.
```

When the provider names a replacement that is itself retired, or that has no
retirement row, text output follows the chain, for example
`replacement old-mid (retired) -> old-new (no retirement row, not verified)`.
No row is not a fault: it means the replacement's status was not verified.

A row can be corrected or added in your own
[models data file](../reference/configuration.md#your-own-model-rows).

## Exit codes

Without `--ci` the scan and the dry-run exit 0 whatever they find, and the
doctor fails only on a `retired` model, as it does for any failed check. With
`--ci`, a `retired` model exits 1 and a `retiring` or `alias_unmapped` model
exits 3 in all three commands, and a scan that read no file, or could not read
a selected file or list a folder, exits 3 unless a retired model makes it exit 1. A `stale`
model is a warning and exits 0; add `--require-fresh-data` to exit 3. A row
reviewed more than 90 days ago exits 3 without it, and no flag turns that off:
update llm-preflight, or add a reviewed row in a file named with
`--models-data`. The first line of the audit,
`--doctor`, `--dry-run` and `migrate` text gives the review date and age of the
oldest bundled row. One more case
exits 3 without the flag: a stale row in your models data file over an ID the bundle
reports as `alias_unmapped`; the `stale` verdict lists the bundle's
`alias_candidates`.

`.llm-preflight/models.json`, found by default, cannot clear a model the bundled
snapshot lists as `retired` or `retiring`: with `--ci` the command still exits 1
or 3, as without the file. Nor can it re-date a model whose bundled row was
reviewed more than 90 days ago: that still exits 3. Rows for the same ID under
another provider, or for new dated snapshots of an alias, do not clear it either.
The same holds for an alias the bundle reports as `alias_unmapped`: an `active`
row for it still exits 3, while a `deprecated` or `retired` row decides.
A model only your file holds follows the file. The exit line (stderr with `--json`, `--doctor` and
`--dry-run`) names the model. The reported `decision` follows your row. To let
your row decide the exit code, name the file with `--models-data FILE`; a stale
row in it over such a model still blocks.

The doctor fails a retired model without `--ci`, as it fails any configuration
check; pipelines running `--doctor` turn red on the retirement date. Rows go
stale 30 days after their review date (most bundled rows are
stale from the 31st day after the 2026-12-22 review date, later-reviewed rows
from the 31st day after their own), after which every active model in the
snapshot reports `stale` until the package is updated. `--ci` warns about it,
and exits 3 with `--require-fresh-data` or from the 91st day after the review.

The doctor and the dry-run report the end of that window as
`snapshot.valid_until`: the oldest review date among the rows of the models in
the config, plus 30 days (the last day those rows still pass). A retired row
does not count, because staleness never changes its verdict. With no such row
there is no `valid_until`. The scan JSON carries the bundled-wide date in
`retirement_snapshot.valid_until`. In text output the doctor, dry-run and scan
print a notice during the last 7 days of the window of the rows they used, and
none when no row matches. The notice never changes the decision or the exit
code.

## Next steps

For a retired or retiring model with a provider-stated replacement, the output
prints one ready command that previews the switch without spending:

```text
Next:
  llm-preflight --quick "<your prompt>" --models openai:gpt-5.1,openai:gpt-6.2-sol --dry-run
```

Replace the prompt with the one your application sends. The replacement is
always the provider's own recommendation; llm-preflight never chooses one for
you. When the provider names none, names several, or names a model that is
itself being retired, no single replacement is recorded: the output says so
and points at the page instead of printing a command.

The doctor and the dry-run print the `Next:` block; the scan prints the same
command, or the page to read, as a `Next:` line under each model. The doctor
and the dry-run judge each model under the provider the configuration names, so
a routed ID under `openrouter` is unknown there; the scan infers the provider
from the ID.

## What the snapshot covers

- Anthropic: the model status table on the
  [model deprecations page](https://platform.claude.com/docs/en/about-claude/model-deprecations).
  Active models are listed, so `active` is evidence. `claude-opus-4-5-20251101`
  is deprecated and retires on 2027-01-22 (replacement `claude-opus-5-6`, or `claude-opus-5-5` where the 5.6 data-retention terms do not fit); the
  undated `claude-opus-4-5` follows that row. `claude-sonnet-4-5-20250929` is
  retired (2026-11-30, replacement `claude-sonnet-5-6`). Amazon Bedrock sets
  its own schedule, recorded in the `bedrock` rows below; Vertex is not
  represented.
- OpenAI: the model entries on the
  [deprecations page](https://developers.openai.com/api/docs/deprecations).
  The model pages of
  [`gpt-daybreak-blue-latest`](https://developers.openai.com/api/docs/models/gpt-daybreak-blue-latest)
  and
  [`gpt-daybreak-red-latest`](https://developers.openai.com/api/docs/models/gpt-daybreak-red-latest)
  call those aliases deprecated, with no shutdown date and no replacement ID,
  so their rows cite those pages. OpenAI publishes no active list, so an OpenAI
  ID with no row is `unknown`, not `active`.
- Gemini: ten targeted rows from Google's
  [deprecations page](https://aistudio.google.com/docs/deprecations) and
  [Gemini 4 Argon model page](https://aistudio.google.com/docs/models/gemini-4-argon).
  Gemini 4 Neon, `gemini-helium`, 3.6 Flash and 3.8 Flash are active.
  `gemini-4-argon` is deprecated. Its listed shutdown date, 2026-12-15, has
  passed; Google's page said that its requests would then route to
  `gemini-4-carbon` at Carbon rates, and named it as the replacement
  (`gemini-4-neon` is its alternative for faster responses). Google's page
  says shutdown dates are the earliest possible dates and that it announces
  the exact date in advance, so a model can keep serving after its listed
  date. The snapshot still records the listed date as the retirement date.
  `gemini-3.5-flash` and
  `gemini-3.7-flash` are no longer available in Google AI Studio, but their
  endpoints are not shutting down: requests route to 3.6 Flash and 3.8 Flash.
  `gemini-3.5-flash` is deprecated with no shutdown date: its verdict is
  `retiring`, names the route, and names `gemini-3.6-flash` as the replacement
  with a next command. `gemini-3.7-flash` is recorded active; its verdict names
  the route and has no replacement. `gemini-3.1-flash-lite` is
  deprecated and retires on 2027-05-07; Google names `gemini-3.5-flash-lite`
  as its replacement. `gemini-2.5-pro` and `gemini-2.5-flash` retired on
  2026-12-01: their endpoints now route to `gemini-3.8-flash` and
  `gemini-3.5-flash-lite`, and the verdict names that replacement.
  `gemini-3.1-pro-preview` has no row because the page
  states no shutdown date or replacement. Other Gemini IDs remain unknown;
  this is partial coverage.
- Foundry: one row, `MAI-Thinking-1`, from the Microsoft table of the
  [model retirement schedule](https://learn.microsoft.com/en-us/azure/foundry/openai/concepts/model-retirement-schedule).
  It is Preview and retires on 2027-03-02; the page names no replacement.
  Azure OpenAI models, other MAI models and `MAI-Code-2` are not in the
  snapshot, so a Foundry model without a row is `unknown`, which is also how
  the source scan counts one it reads.
- Bedrock: ten `bedrock` rows from the
  [model lifecycle page](https://docs.aws.amazon.com/bedrock/latest/userguide/model-lifecycle-legacy.html)
  and the
  [Amazon Ergo model card](https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-amazon-ergo-1-0.html),
  last read on 2026-12-19 (the Sonnet 4 row on 2026-12-23), keyed by the base model ID the page prints. AWS dates each
  Region group separately and lists only the Regions an EOL date covers, so
  `--doctor`, `--dry-run` and `migrate` (also the MCP `migrate_plan` tool) read
  the Region of the `bedrock-runtime` `base_url`. The verdict strips an
  inference-profile prefix (`us.`, `eu.`, `apac.`, `jp.`, `au.`, `ca.`,
  `us-gov.`, `global.`) to the base ID. A Region the page does not list for a
  model is `unknown`, never `retired`, and so is a Region-dated model where no
  Region is known: `--audit-source` and recorded attestations. No Bedrock row names a replacement, so `migrate`
  reports a retired or retiring one as `no_named_replacement` (`snapshot_stale`
  once the row is stale) and writes no candidate row for it. Rows: Claude
  Sonnet 4.5 (EOL 2027-04-08, or 2027-04-27 in `us-gov-east-1` and
  `us-gov-west-1`), Opus 4.5 (2027-05-23), Opus 4.1 (2027-01-08 in `us-east-1`,
  `us-east-2` and `us-west-2`), Sonnet 4 (retired 2026-10-14), 3.7 Sonnet, 3.5
  Sonnet v1 and v2, 3 Sonnet and 3 Haiku (dates from 2026-09-10 to 2026-11-27,
  by Region), and `amazon.ergo-1.0`, listed Active with no EOL date. The page
  names no replacement. Nova Premier, Omni, Pro, Lite and Micro have no AWS
  lifecycle row and are not in the snapshot. The source scan gives no verdict
  for a Bedrock model ID (it is counted as `unknown`), so
  `retirement-pr` neither edits nor lists one.
- MiniMax: eight rows from the LLM entries of the "Retired Models" table on the
  [model list](https://platform.minimax.io/docs/faq/models.md). `minimax-m2.5`,
  `minimax-m2.5-highspeed`, `minimax-m2.7` and `minimax-m2.7-highspeed` retired
  on 2026-11-18, the date of the retirement notice. `minimax-m2.1`,
  `minimax-m2.1-highspeed`, `minimax-m2` and `m2-her` are listed as retired with
  no date, so their verdict reads "listed as retired". The page names no
  replacement for pay-as-you-go requests (the plans route to M3.1 Flash), so
  the verdict names none. Music models are not in the snapshot, and every
  other MiniMax ID, including `MiniMax-M3`, is `unknown`. The source scan reads
  the bundled IDs, `M2-her` included, anywhere it reads a known ID.
- Mistral: 43 rows for the text models in the "Deprecated & retired models"
  table of the [model list](https://docs.mistral.ai/models), keyed by each API ID
  the table prints. `codestral-2508` (retires 2026-12-31) and `mistral-large-2512`
  and `mistral-medium-3-5` (retire 2027-04-30) are deprecated; the rest are
  retired. A replacement is recorded only when the table names a model with a
  bundled price, such as `mistral-large-4-0` or `mistral-small-2603`; the
  others name none. `-latest` aliases and table rows with no API ID have no
  row, and current Mistral models carry no row, so any other Mistral ID is
  `unknown`. The source scan reads the bundled IDs anywhere it reads a known
  ID; outside a model key or argument it reads other Mistral IDs only as
  `mistral-large-*`. `--doctor` and `--dry-run` look up any configured ID.
- Text-generation models only. Audio, realtime, image, transcription,
  embedding and fine-tuning retirements are not in the snapshot.
- A page entry that names more than one replacement, a replacement that
  needs a request setting such as a reasoning mode, or a replacement that is
  itself deprecated or retired, is recorded without one.

## Release retirement review

The snapshot contains 198 rows: 40 Anthropic, ten Bedrock, 84 OpenAI, ten Gemini,
one Foundry, two Meta, eight MiniMax and 43 Mistral.
107 rows were reviewed on 2026-12-22, and the non-retired ones become stale on 2027-01-22; three
OpenAI rows (`gpt-5.3-codex`, `gpt-5.1`, `gpt-5.1-2025-11-13`), the nine non-retired Bedrock rows and the three deprecated Mistral rows were re-read on 2026-12-19 and become stale on
2027-01-19; the retired Bedrock Sonnet 4 row, the eight MiniMax rows and 40 retired Mistral rows (including `codestral-2501`) were reviewed on 2026-12-23;
the nine Gemini rows that cite the deprecations page were reviewed on 2026-12-29, and the non-retired ones become stale on 2027-01-29;
the two Daybreak alias rows were read on their model pages on 2026-12-29 and become stale on 2027-01-29;
the `gemini-4-argon` row was reviewed on 2026-12-21; it is retired (since 2026-12-15),
so `--ci` keeps returning `1` for it (retired rows remain failures, they never go stale); the two Meta rows (the Contributor-mode variants of Muse Spark, removed from Model API on 2026-12-16) were reviewed on 2026-12-15; they are retired since 2026-12-16, so `--ci` keeps returning `1` for them; the `MAI-Thinking-1` row was reviewed on 2026-12-18 and becomes stale on 2027-01-18; the twelve OpenAI `gpt-5`, `gpt-5-mini`, `gpt-5-nano`, `gpt-5-pro`, `o3` and `o3-pro` rows with their dated snapshots are retired (shut down 2026-12-11) and were reviewed on 2026-12-16. The added dated OpenAI IDs
`gpt-5.4-nano-2026-03-17` and `gpt-5.1-2025-11-13` share the published
2027-04-01 retirement date of their aliases. The GPT-4o, GPT-4o mini, GPT-4.1 and
GPT-4.1 mini aliases follow the schedule of the dated snapshots their official
model pages name, and name `gpt-6-luna` as the page does. No row names the
retiring `gpt-4.1` or `gpt-4o` as a successor.

Before a release, a maintainer reads the official sources against
`llm_preflight/data/models.json`, updates changed rows, sets each reviewed row's
`as_of` to the review date, and updates the pinned rows and counts in
`tests/test_retirements.py` in the same change. The 30-day window is shorter
than Anthropic's 60-day minimum notice, so a fresh snapshot can vouch that no
retirement was announced before its review date.

To add a row, copy an existing one under `retirements` in that file,
use the ID exactly as the page prints it, and record only a replacement the
page names on its own.

## Migrate report

`llm-preflight migrate CONFIG [--output PATH [--replace]] [--run] [--verify-approval-receipt PATH] [--ci] [--json]` reads the explicit `models` of a
benchmark config and reports which provider-named replacement applies to each
retired or retiring model. It never edits your config and makes no provider
request unless you pass `--run` with a recorded approval receipt; without `--output` it writes nothing. `discovery` is ignored with a
warning. Adopting a
replacement stays your step.

| Outcome | Meaning |
|---|---|
| `candidate` | One named replacement applies; use the printed `--quick --dry-run` command. A custom `api_key_env` is named, not copied: keep it when you add the model. |
| `replacement_in_config` | The replacement is already listed in your config on the same route (`base_url`). Run `--dry-run` on that config; if it has only `prompts`, add `--prompt NAME` or `--tests NAME,...`. |
| `no_named_replacement` | The row names none, or only one that needs a mode setting. Read the page. |
| `replacement_unusable` | The replacement is itself retired or retiring; the chain is not followed. |
| `snapshot_stale` | The row is older than 30 days, even when retired; update llm-preflight. The replacement's status is not reported. |
| `route_base_url` | The row sets a custom `base_url`. The provider names the replacement for its public route only, so add it by hand with your own prices and run `--dry-run` on that config, with `--prompt NAME` or `--tests NAME,...` if it has only `prompts`. |
| `route_headers` | The row sets `headers`; add the replacement by hand and run `--dry-run` on that config, with `--prompt NAME` or `--tests NAME,...` if it has only `prompts`. |
| `alias_unmapped` | The ID is an alias with no safe mapping to one snapshot row; the next step lists the candidate rows. Name the dated snapshot ID, then run `migrate` again. |
| `not_affected` | Active or unknown. |

### Candidate config

With `--output PATH`, `migrate` writes a candidate config next to the source
config (`PATH` must be in the same directory, so `prompt_file` and image paths
still resolve). It holds one row per replacement, deduplicated. A replacement
you already list is written as your own row, verbatim with your prices, unless
it sets `headers` or a custom `base_url` (a warning says to add it by hand).
Only a public `base_url` ever reaches the candidate, so a gateway row is never
copied or printed; write that config by hand. A new row copies only `provider`,
`base_url`, `api_key_env` and `api_version` from the old row, and a custom
`base_url` stops it as `route_base_url`. A warning names rows that share a
replacement but differ in `api_key_env` or `api_version`; the first row wins.
The `base_url` promise covers that field only: a URL in `name`, a prompt or
another setting is copied as written. Prices,
capabilities and token settings of the old model are dropped, `aliases`,
`environments` and `discovery` are left out, and the smoke settings, including
`save_responses`, are written into the file. Secret-shaped text is redacted.
A redaction that would replace a non-string value (for example a schema
property named `token` or `password`) is a config error with `--output`: the
command exits 2 and names the JSON path. Without `--output` it is a warning and
no candidate is written. To get past it, rename the property or write the
candidate config by hand. If two old rows share a replacement but name
different `api_key_env` values, the first row's key is used and a warning says
so. An existing `PATH` needs `--replace`, and `PATH` cannot be the source
config.

The report then adds the dry-run plan for the candidate, `approval` with state
`missing`, and the commands to record an approval receipt and to run the smoke.
Nothing is run and no provider is called yet. An `unbounded` plan has no maximum
cost, and the report says why: either a replacement has no bundled price (add it
to your config with your own rates), or a setting leaves the cost unknown (change
the setting it names). See
[the maximum cost](pricing-and-safety.md). Then run `migrate` again.

A config with only `prompts` (no `prompt` and no `profiles`) does not say what a
run would send. The candidate is still written, but `plan` is `null` and no cost,
record command or run command is shown. In the source config, set `profiles` to
the prompt names to run, or add a `prompt`, then run `migrate` again with
`--replace`.

### Run the smoke

1. `migrate CONFIG --output migrate.json` writes the candidate and prints the plan.
2. Record approval with the printed command (`--dry-run --approval-receipt ...`).
3. `migrate CONFIG --output migrate.json --run --verify-approval-receipt R` runs the smoke.

With `--run`, which needs `--output` pointing at the candidate already written, `migrate` runs the bounded smoke once per invocation, only if all hold: the candidate re-derived now equals the file on disk; the plan is rebuilt from that file the way `--dry-run` loads it; the receipt named by `--verify-approval-receipt` verifies as `recorded` with `bounds` equal to the plan's; `maximum_estimated_cost_usd` is not null; the budget check passes. Otherwise no env file is loaded and no provider is called. `--run` is the authorizing act: the receipt is a required precondition only and still has `authorizes_paid_run: false`. The receipt bounds each run, not their total: until it expires, every `--run` on the same candidate spends up to `maximum_estimated_cost_usd` again. For a single run, choose a short `--approval-expires-at` or delete the receipt afterwards. `--verify-approval-receipt` without `--run` only reports `approval.state` (`missing`, `recorded`, `expired`, `mismatch`, `invalid`, `candidate_changed` or `unbounded`); a missing or unreadable receipt is reported, not raised. After a smoke the report adds `smoke` and `paid_requests_made`, and the run's decision replaces the decision of each row whose replacement was written on the same route; a row that kept its own route (custom `base_url` or `headers`) keeps its decision. `--run` exits 1 for `fail`, 3 for `inconclusive`, including one caused by a stale row. `--env-file`, `--no-env-file` and `--output-dir` apply to `--run` only; `--replace` cannot be combined with `--run`. Once the receipt verifies as `recorded`, a budget excess stops with exit 2 and no report (nothing is printed under `--json`). A config with only `prompts` has no plan, so its receipt never verifies as `recorded`. Without a recorded receipt the report is printed as usual. A config value of the wrong type also exits 2 with no report. `paid_requests_made` counts provider attempts sent, retries included, including a request the provider rejected with 401 or 403, and not a request that stopped for a missing API key. After a smoke, `next_steps` no longer offer the record or run commands: a `pass` says that adopting the replacement is your step, while `fail` or `inconclusive` give the reason and the saved result and say not to adopt it. The smoke writes only its result files and a run lock in the output directory. A candidate file that is absent or differs from the derived one reports `candidate_changed` and `next_steps` give the rewrite command (`migrate CONFIG --output PATH --replace`) instead.

`--doctor` and `--dry-run` print one `Next:` line pointing at `migrate` when they name a replacement to preview; it is text only and no JSON key changes.

A replacement the snapshot has no row for is reported as `unknown`, never as
active. With `--ci`, `migrate` exits 1 for a retired model and 3 for retiring
or `alias_unmapped`; a `stale` row on an active model reviewed at most 90 days
ago only warns unless you add `--require-fresh-data`, with the
[models data file exceptions](#exit-codes). Without `--ci` it exits 0. A bad
config exits 2.

`migrate` also lists the calls to change with the model ID, under `call_sites`
(see [calls that still break after a swap](#calls-that-still-break-after-a-swap)):
those under `--source PATH`, or else the current directory when it is in a Git
work tree, whose literal model it replaces. Run from a subdirectory, it reads
only that directory; the output names the path and the files read.
Only Anthropic Messages calls in Python are checked. A list without a call is not proof that
nothing has to change: `warnings` counts the references to a replaced model that
no listed call covers, such as other SDKs and languages, and the calls whose
model cannot be read.

Over MCP, the read-only `migrate_plan` tool returns the same report with the
candidate config inline and redacted. It writes no file and runs no smoke, so an
agent saves `candidate_config.config` beside the source config before it uses
`validate_config`, `dry_run_plan` and, after approval, `run_preflight`. The
plugin entry and GitHub Action input do not offer `migrate`.
