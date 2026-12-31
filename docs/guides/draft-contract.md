# Draft an output contract from your own Python models

**Last reviewed:** 2026-12-29

You have a Pydantic model, dataclass or TypedDict that your application parses
a model reply into. `draft-contract` reads that code and drafts the output
contract for it: a `validation` with a `json_schema`, fixtures that must pass
and fixtures that must fail, and a mock model so the check runs without a key.
The code is read with `ast` and `json`; nothing from your project is imported
or run, and no provider is called.

The result is a draft for you to review, not a verified contract.
`review_required` is always `true`.

## Run it

Works from an installed package, on Python 3.10 or later. Point it at the
directory that holds your models:

```bash
llm-preflight draft-contract path/to/your/code
```

From a **source checkout**, the bundled sample is
`llm-preflight draft-contract examples/contract-draft`; the wheel does not ship
`examples/`.

With no `--output`, nothing is written: the command prints the report and the
draft config. To keep it, then check it with no key and no spend:

```bash
llm-preflight draft-contract . --output benchmark.json
llm-preflight benchmark.json --contract-check --no-save
```

Expected: `Contract check: ok`, one line per fixture. `--output` refuses an
existing file unless you add `--replace`, and refuses a symlink.

## Which model it drafts

Without `--target`, the command looks for the model at your LLM call sites:
`response_format=`, `response_model=`, `text_format=` or `output_type=` set to
a model class (or `list[Model]`), `Model.model_validate_json(...)`,
`Model.parse_raw(...)` and `TypeAdapter(Model).validate_json(...)`. It drafts
only when exactly one model is found. With none or several it exits 1, lists
the candidates and picks none. Name one with `--target FILE:NAME`, where
`FILE` is relative to `PATH`:

```bash
llm-preflight draft-contract . --target app/models.py:Ticket
```

A class name means what the file's imports say it means. An import inside a
function counts for the whole file, except that a class the file declares
itself still wins over it. When imports of one name lead to different classes,
such as `from v1 import Reply` in one function and `from v2 import Reply` in
another, neither is drafted. At a call site the command exits 1, lists the
model classes the name can mean and asks for `--target`, also when only one of
the classes is a known model. A field type or base class is listed under
`not_inferred`. An `if`/`else` pair of imports counts as two.

An import of the name that leads to no class in the files read, and an `import
*` from a module that was read and has the name, count as further meanings. An
`import *` from a module that was not read is not counted.

A fallback does not count as two: an import inside `except ImportError` or
`except ModuleNotFoundError` counts only when the body and `else` of that `try`
lead to no class, and an import that leads to no class does not count when the
other side of its `try` finds one. A fallback whose first import is `import *`
does count as two, and so does one between two classes that were read when it
is reached through `import *`. Other handlers, such as `except Exception`, are
not fallbacks.

The same holds for a nested class, `Outer.Reply`, when `Outer` is imported that
way; an `Outer` that shows no class of that name counts as a further meaning. A
class with such a name as its base is drafted without that base's fields. If
the classes the base can mean are of different kinds, such as a model and a
class whose own base was not read, and nothing else makes it a model, a call
site on it exits 1 and asks for `--target`.

With `--target`, a call site that can mean only one class sets the shape (list
or object) and the reply parser ahead of those that can mean several. Where
there are only the latter and they disagree on the shape, an object is drafted
and no parser is declared; where they disagree on the parser, none is declared.

When the file imports
it from a module that was not read, such as an installed library, a class of the
same name elsewhere in your project is not used: the field is left out and
listed under `not_inferred`. The same holds for a name the file assigns, such as
`Status = Literal["open", "closed"]`: the alias is not followed, also when `import *` brings it in. In a file with
`import *`, a class it does not declare or import by name is looked for only
through those imports, and one that they could take from two different places
is listed under `not_inferred`. Point `PATH` at
a directory that holds both files if the module is yours. Scope counts too: a class nested in another is meant
only inside it, or written as `Outer.Inner`. Of a name declared more than 20
times in one scope, only the last 20 declarations are read.

A file can declare a class and import another of the same name below it, by name
or with `import *`. A base class, a field type or a call site then takes what is
bound above it, as in Python: the imported class below the import, the declared
one between the two. The name counts as having both meanings when the import
stands in a top-level block such as `if` or `try`, when its file imports this one
back, directly or through other files, or when it stands below a function that
uses the name. An import under `if TYPE_CHECKING:` does not count here.

An `import *` replaces the declared class only if it hands the name on. A module
with an `__all__` hands on the names it lists; without one, it does not hand on
a name that starts with `_`. A name that is not handed on leaves the declared
class in place. The name counts as having both meanings when that is not
certain: `__all__` is not one plain list or tuple of strings, or there is no
`__all__` and the module binds the name only inside a block, by an assignment or
through an `import *` of its own.

An import by name from a module that was not read gives no class. Unless a later
import replaces it, a field type is listed under `not_inferred`, and so is such a
base of a class that another base makes a model. A class with no other model
base, and a call site, are not drafted.

When files import each other, which class a name means can depend on which file
is imported first. This is checked for a base class and for the type of a field.
The name is listed under `not_inferred` when a file it comes through takes it
from a `module` that declares or imports it more than once, and between those
lines `module` imports something that can run that file, except in cases that
are not followed (see below). It does not matter whether the name is written
`Base` or `a.Base`, comes through `import *`, or is passed on by other files.
Imports inside a top-level `if`, `try` or other block count, except under
`if TYPE_CHECKING:`, and so do the `__init__.py` files that an import runs. The
check can list a name that Python always takes from one place.

The check reads the files and does not run them. These are the known cases that
it does not follow, where a class that Python would not use can be drafted with
nothing listed:

- an import inside a function or a class body;
- a class that is found from the call that parses a reply, not from a base or a
  field;
- a class declared in a top-level block that stands in for an import, such as
  `class Base` under `except ImportError:` after `from a import Base` in the
  `try`: the declared class is drafted;
- an `except ImportError` fallback that runs because files import each other:
  the class that the `try` imports is drafted;
- a class declared inside a function, when it uses a name that the file imports
  and also declares as a class below that function: the imported class is
  drafted, also when no files import each other;
- a nested class reached through a base class, such as `Outer.Inner` where
  `Outer` takes `Inner` from a base it imports;
- a name that a file imports or declares and then sets by assignment, such as
  `Base = Other`: the assignment is not followed.

## What it maps

| Source | Draft rule |
|---|---|
| Pydantic `BaseModel`, `@dataclass`, `TypedDict` | `type: object` with `properties` and `required` |
| `str`, `int`, `float`, `bool`, `list[X]`, nested model | the matching type |
| `Literal[...]`, `Enum` of strings or integers | `enum`; `_ignore_` and the names its string lists, `_sunder_` and `__dunder__` names are not values; a private name (`__x`) is not a value from Python 3.11 on, unless the class name starts with `_` |
| `Field(ge=, le=)` | `minimum`, `maximum` (`gt`, `lt` on an integer too; with both limits on one side of an integer, the stricter one) |
| `Field(min_length=, max_length=)` on a list | `minItems`, `maxItems` |
| `extra="forbid"` | `additionalProperties: false`, only when every field was written |
| `list[Model]` at a call site | an `array` schema |

A `TypedDict` keeps keys such as `_id` and `model_config`. Python turns a
private key such as `__id` declared in `Base` into `_Base__id`. Keys are
required by default and optional with `total=False`. `Required` and
`NotRequired` override that default even inside `Annotated`. For example,
a reply can omit `note: Annotated[NotRequired[str], "summary"]`, but if
present its value must be a string.

An Enum member such as `DONE: str = "done"` contributes its value just like
`DONE = "done"`. A bare annotation adds no value. If a member depends on a
call, the draft lists the Enum under `not_inferred` and skips the rule so
that a partial list cannot reject valid replies.

A field that a subclass declares again takes the subclass's rule; a dataclass
field declared again without a value keeps a base's default, and one declared
with a `field()` that states no default is required, as in Python. With several
bases, fields and Pydantic config combine as Python and Pydantic combine them.
A base that was not found in the files read is listed under `not_inferred`, and
extra keys are then not rejected.

A base of a Pydantic model that is not a model itself, but annotates fields, is
listed there too: its fields are not read, extra keys are not rejected, and a
field it types differently is left out unless the drafted class declares it. A
value such a base gives a name makes that field optional, as Pydantic reads it
as the default.

Pydantic settings are read from `model_config`, a `Config` class and class
keywords such as `class Reply(BaseModel, extra="forbid")`. A config that
cannot be read may rename any key, so the model's fields are then listed under
`not_inferred` and left out: `**` unpacking, a `model_config` that is a variable
or a call other than `ConfigDict`, `SettingsConfigDict` or `dict`, a `Config`
class with a base, or a `Config` that is assigned or imported. A field with unpacked options, such as `Field(**OPTS)`, and a
dataclass `field(init=False)` are left out the same way.

The reply parser is read from the function around the call site (for a call at
module level, from the module's code outside its functions):
`json.loads`, `model_validate_json`, `parse_raw` and `validate_json` give
`raw_json`. A call counts as fence handling only when it acts on the reply. The
reply is what the parser call reads, followed back through assignments, but only
through string transforms: a name, an attribute or subscript of it, `+`, a
method such as `strip()` or `removeprefix()` on it, and the text argument of
`re.sub`, `re.search` or the `sub` or `search` of a compiled pattern that has a fence in it. The flow stops
at any other call, so the prompt passed to the LLM call (`input=prompt`) and a
helper's arguments (`clean(text)`) are never the reply. On the reply, a string
method that strips a fence (`strip`, `removeprefix`, `replace`, a regex `sub`, or
`sub` on a name assigned from `re.compile` with a fence in its pattern) gives
`fenced_ok`, and a regex or split on a fence gives `first_fenced_block`. A fence
mentioned in a prompt, a fence strip on another variable, a `startswith` check,
and fence handling inside a helper function are not counted. With no parser call
in the function, `consumer` is left out.

## Where a draft can reject a valid reply

The draft reads types as written, so check these before you rely on it:

- Pydantic converts values by default, such as `"5"` for an `int` field. The
  drafted type rejects the unconverted reply. If your model sends such values,
  edit the rule by hand.
- These validators are not found, and the field's type rule is still drafted.
  Used as a decorator or a class-body value, nothing is listed for them:
  - a decorator or helper from a module that was not read, such as a library,
    or one of a base class that was not read;
  - a validator that is only a default argument of a helper;
  - a validator added to a list or dict inside a call it is passed to, such as
    `list.append(P, v)` or `add(P)`;
  - a name made at run time: `getattr` with a built string, or `setattr` and
    then used as a decorator.
- A validator of a base that was not found in the files read is unknown. The
  base is listed under `not_inferred`.
- `SkipValidation()` and `ValidateAs(...)` in `Annotated` can accept another
  shape too, and the field's type rule is still drafted.

## From a JSON Schema file

If the contract already lives in a JSON Schema file, name it with `--target`,
relative to `PATH`:

```bash
llm-preflight draft-contract . --target schemas/ticket.json
```

The file is read as data: nothing is fetched, and `$ref` is not followed. A
schema file has no call site, so no `consumer` is declared. The target takes
the file only, with no `:NAME`.

| JSON Schema | Draft rule |
|---|---|
| `type` `object`, `array`, `string`, `number`, `integer`, `boolean` | the same type |
| `properties`, `required`, `items`, `minItems`, `maxItems` | the same keyword |
| `minimum`, `maximum` | the same keyword, on a number or integer |
| `enum` | `enum`; with no `type`, strings give `string` and whole numbers `integer` |
| `additionalProperties: false` | the same, only when every property and required key was written |

Every other keyword is listed under `not_inferred` with its `file:line` and is
never written: `pattern`, `minLength`, `format`, `const`, `oneOf`, `anyOf`,
`allOf`, `not`, `if`, `$ref`, `exclusiveMinimum`, `multipleOf`, `uniqueItems`,
`patternProperties`, an `additionalProperties` schema, a fixed-length `items`
list, and any keyword the command does not know. A type the subset cannot say
(`null`, `["string", "null"]`) or a node with no type leaves the property out
of `properties`; its name stays in `required`, so the key must be present.
Annotations (`title`, `description`, `default`, `examples`, `$schema`, `$id`,
`$comment`, `$defs`, `definitions`, `deprecated`, `readOnly`, `writeOnly`)
carry no constraint and are not listed. A keyword that does not apply to its
type (`minimum` on a string), a malformed value, and a node the validator
refuses (`minItems` above `maxItems`) are listed too.

Dropping a constraint only makes the draft weaker, except where one keyword
widens what another means. Three such cases are handled: `additionalProperties:
false` is dropped, with a `not_inferred` entry, when a property, a required key
or `patternProperties` was not written; `items` is not written beside
`prefixItems` (it applies only after those positions); and the keywords next to
a `$ref` are not written unless `$schema` is 2019-09 or 2020-12, because older
drafts ignore them. An `integer` rule is `partial`: JSON Schema accepts `1.0`,
this validator rejects it. A schema stops at 32 levels of nested properties (64 of nested `items`), with a note.

## Recorded responses

`--responses PATH` adds responses you recorded from the model as pass fixtures:

```bash
llm-preflight draft-contract . --target schemas/ticket.json --responses recorded/
```

`PATH` is a file or a folder (read in name order). Each file is one response,
kept exactly as recorded; a `.jsonl` file is one response per line. At most 20
responses are read. A response that satisfies the drafted schema, under the
consumer the draft declares, becomes a pass fixture with `origin: responses`,
placed before fixtures from your repository. A response that fails it is listed
under `conflicts` with its `file:line` and is not used: the draft never turns a
real response into a fail fixture. Symlinks inside a folder, hidden files, files
over 1 MiB, files that are not UTF-8 or empty, and anything that looks like a
secret are skipped and listed under `files.skipped`. It works with a Python
model as well as a schema file. With the MCP tool, `responses` is relative to
the workspace, not to `path`.

## How doubt is shown

Every rule in the report has a `source` of `file:line`. That detail stays in
the report, not in the config, so a moved line never changes a contract
fingerprint.

- `status: inferred` is a rule the code states.
- `status: partial` is a weaker rule than the code enforces, and `note` says
  what was dropped. A string `min_length` or `pattern` keeps only the type;
  any other constraint it does not map (`multiple_of`, `strict`, ...) is named
  in the note; a missing parser is a partial `validation.consumer`. A bound
  that is not a whole number on an integer field is rounded inward (the rule
  stays `inferred`).
- `not_inferred` lists what could not be expressed, with `source`, `construct`
  and `reason`, and the construct is never written to the config. That covers
  a model or enum past the [size limits](#read-limits),
  a `@field_validator`, an `Annotated` validator such as `AfterValidator`, a
  `Union`, a custom `__get_validators__`, and an `Optional[X]` field: it
  accepts `null`, which the subset cannot say, so the field is left out of
  `properties` rather than drafted as a non-null type. Likewise an
  `AliasChoices`, an `AliasPath` or an `alias_generator`, also one set on a base class, hides the key a field
  is read from, and an aliased field under `populate_by_name` or
  `validate_by_name` is read by two keys, and a fixed-length tuple such as `Tuple[int, str]` has no
  equivalent; only `Tuple[X, ...]` maps to an array. A string `alias` or
  `validation_alias` names the key.
- A field whose value or `Annotated` metadata can lead to a `Field` that is not
  written there is left out and listed, because its key and default are unknown:
  `F = Field`, a function that returns `Field(...)`, or
  `Named = Field(alias="B")`. `Field` itself, and a rename of it in the same
  file's `import` line (`Field as F`), are read.
- A validator that runs before the type does can accept a value of another
  shape: a `field_validator` with `mode` `before`, `wrap` or `plain`,
  `validator(pre=True)`, and `BeforeValidator`, `WrapValidator` or
  `PlainValidator` in `Annotated`. A reused one, `name = validator(...)(function)`
  in the class body, counts too, as does a validator inside an `if` or `try`
  there. The draft does not work out what a name is, only what it can lead to:
  if any binding or change of that name in the files read can give such a
  validator, whatever the order or scope, it counts. That covers a validator
  held in a variable, container or class attribute, made by a helper, or renamed
  more than once. So a harmless value can lose its type when another object in
  those files has an attribute of the same name that holds a validator. In
  `Annotated`, a name used without a call that comes from a module that was not
  read can be anything, so it counts too, such as LangGraph's `add_messages`. In a
  file with an `import *` from a module that was not read, a held name can come
  from there, so it counts in the same way, also when the file binds it itself. No type is drafted for
  what such a validator or name covers. A name that a file gets from `import *`
  and also binds itself counts both, in either order. A
  required field keeps only its key in `required` (a `partial` rule with
  `"schema": null`), an optional one gets no rule, and extra keys are not
  rejected. Pydantic 1 does not require an `Optional` or `Any` field without a
  default, so a covered field keeps its key only when its type is `str`, `int`,
  `float`, `bool`, a list, tuple or dict, a `Literal`, a model or an enum; with
  any other type, such as a union or an alias, it gets no rule. A `model_validator` with `mode` `before` or `wrap`, or
  `root_validator(pre=True)`, leaves out the whole model. When that model is the
  one you draft, or when only optional fields are left, the command exits 1:
  write the contract as a JSON Schema file and name it with `--target`.

## Fixtures

- Pass fixtures come from `--responses` and from JSON files in your repository, only from paths that
  look like fixtures or samples and that share a property name with the model,
  and only when the response satisfies the drafted schema. A file that shares
  property names but fails the schema is reported under `conflicts` and not
  used. A file that looks like it holds a secret is skipped. With none, one
  pass fixture is synthesized from the schema (`origin: synthesized`).
- Fail fixtures are mutations of the first pass fixture: a missing required
  key, a wrong enum label and a fenced payload. A fenced payload is kept only
  when your consumer rejects it. If no mutation applies, a plain `not json`
  response is the fail fixture.

The prompt is a placeholder (`TODO: replace ...`) listed under `todo`, and the
model is a local `mock` that returns a pass fixture. Replace both before a
benchmark.

## Read limits

Files are chosen as `--audit-source` chooses them: tracked and unignored files
under a git work tree, otherwise the filesystem, with `.git`, `.venv`, `venv`,
`node_modules`, `__pycache__` and `results` skipped and symlinks followed only
inside `PATH`. Only `.py` and `.json` files are read. A file over 1 MiB is
skipped, and reading stops at 5,000 files or 32 MiB, with
`files.limit_reached: true`. A Python file with a syntax error, a JSON file
that does not parse, a Python file whose syntax tree is more than 200 levels
deep (a very long chain of `+` or `elif`), a file that cannot be read and a
file that is not UTF-8 are skipped and listed under `files.skipped`.

A nested model or enum is written out at every place that uses it, so a small
file can ask for a very large draft. These limits apply:

- Models are written out at most 32 deep, counting the one you draft.
- At most 32 wrappers are written around a type, added up over all the nested
  models: `list`, `set`, `tuple` and other sequences, `Annotated`, `Required`
  and `NotRequired`.
- A budget of 10,000: each field and each enum or `Literal` value counts once
  per level of nesting, so deeper ones cost more, and each `not_inferred` note
  counts 1. The third and every further level of lists inside lists counts too.
  Long text counts extra: annotations, field paths with the key as it is written
  (the `alias`, if there is one), and the text of a rule's note past its first
  240 characters.

Past a limit, this is left out and listed under `not_inferred` at the line of
its field:

- a further nested model or enum;
- what is inside the 33rd wrapper;
- once the budget is used up, a field whose path, such as `$.items[].name`, is
  longer than 80 characters as JSON writes it (a non-ASCII character can take
  6). Fields with a shorter path are still drafted.

As for any field left out, the object that lacks it does not get
`additionalProperties: false`, so the draft can accept a reply that the full
model rejects. To check such a part, write it into the contract yourself.

The sample reply used as a pass fixture repeats a list item as often as the
list's `min_length` (`minItems` in a schema file) asks. When those extra items
would together add more than 100,000 characters, counted as JSON writes them (a
non-ASCII character can take 6 or more), minimums are left out of the draft, the
largest number first, until the sample fits, also when you give `--responses`.
So a minimum that adds less than that on its own can be left out too. Its rule
becomes `partial` and its note names the number, so you can add it to the
contract by hand; the contract's own pass fixture then needs a reply that long.

## Exit status

`0` a draft was produced; `1` nothing could be inferred, or the model is
ambiguous; `2` a usage error, an unreadable path, or a refused `--output`.

## Related

- [CLI reference](../reference/cli.md)
- [Output contracts](output-contracts.md)
- [MCP server](../automation/mcp.md): the read-only `draft_contract` tool
