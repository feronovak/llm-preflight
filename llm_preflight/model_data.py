"""Model facts as data: the bundled rows and the user's overlay.

Both use one schema-versioned JSON format. The bundle is read once; an overlay
is validated strictly before any of its rows is used.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.parse
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import date
from importlib import resources
from pathlib import Path
from typing import Any, NamedTuple, cast

from . import clock, constants
from .providers import PROVIDER_DEFAULTS, bedrock_base_model
from .redaction import redact_secrets

SCHEMA_VERSION = 1
MAX_BYTES = 1024 * 1024
# `pricing_metadata.source` of a price an overlay row answered.
OVERLAY_SOURCE = "models overlay"
Rows = dict[tuple[str, str], dict[str, Any]]
# (provider, api, rule name) -> rule.
CallRules = dict[tuple[str, str, str], dict[str, Any]]
# The generic ways `call_sites` can test a call; a rule names one.
MATCHERS = (
    "argument_values",
    "arguments_together",
    "last_message_role",
    "reads_first_block",
)
_EFFECTS = ("breaks", "may_break")
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*")

_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]*")
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_STATUSES = ("active", "deprecated", "retired")
RATE_KEYS = (
    "input_cost_per_million",
    "output_cost_per_million",
    "cached_input_cost_per_million",
    "cache_write_input_cost_per_million",
)
_REQUIRED_RATES = RATE_KEYS[:2]


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _object(value: Any, where: str, known: tuple[str, ...]) -> dict[str, Any]:
    _require(isinstance(value, dict), f"{where} must be an object")
    unknown = sorted(set(value) - set(known))
    _require(not unknown, f"{where} has unknown keys: {', '.join(unknown)!r}")
    return cast("dict[str, Any]", value)


def _model_id(value: Any, where: str) -> None:
    _require(
        isinstance(value, str) and _MODEL_ID.fullmatch(value) is not None,
        f"{where} is not a valid model ID",
    )


def _date(value: Any, where: str) -> date:
    if isinstance(value, str) and _ISO_DATE.fullmatch(value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise ValueError(f"{where} must be a date as YYYY-MM-DD")


def is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        # False for NaN, infinity and an integer too large for a float.
        and abs(value) <= sys.float_info.max
    )


def is_rate(value: Any) -> bool:
    """Whether a price is a finite number of zero or more."""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and 0 <= value <= sys.float_info.max
    )


def _rate(value: Any, where: str) -> None:
    _require(is_rate(value), f"{where} must be a non-negative finite number")


def is_token_limit(value: Any) -> bool:
    """Whether a tier limit is a whole number of one or more."""
    return is_rate(value) and value >= 1 and int(value) == value


def require_tier_limits(tiers: Any, where: str) -> None:
    """Refuse tier limits under which a later tier could be left unread."""
    listed = tiers if isinstance(tiers, list) else []
    rows = [(i, tier) for i, tier in enumerate(listed) if isinstance(tier, dict)]
    previous = 0
    for index, tier in rows:
        # The value is not shown: a key may have been pasted there.
        field = f"{where}pricing_tiers[{index}].up_to_input_tokens"
        limit = tier.get("up_to_input_tokens")
        if limit is None:
            _require(
                index == rows[-1][0], f"{field} may be left out only in the last tier"
            )
            continue
        _require(
            is_token_limit(limit), f"{field} must be a whole number of one or more"
        )
        _require(limit > previous, f"{field} must be higher than the tier before it")
        previous = limit


def _source_url(value: Any, where: str) -> None:
    valid = (
        isinstance(value, str)
        and value.isprintable()
        and not any(character.isspace() for character in value)
    )
    if valid:
        parsed = urllib.parse.urlsplit(value)
        valid = parsed.scheme == "https" and bool(parsed.netloc)
    _require(valid, f"{where} must be an https URL without spaces")


def _provenance(row: dict[str, Any], where: str, today: date) -> None:
    for key in ("as_of", "source_url"):
        _require(key in row, f"{where} needs {key}")
    _require(
        _date(row["as_of"], f"{where} as_of") <= today,
        f"{where} as_of is in the future",
    )
    _source_url(row["source_url"], f"{where} source_url")
    _require(isinstance(row.get("note", ""), str), f"{where} note must be a string")


def _status(row: dict[str, Any], where: str) -> None:
    _require(
        row.get("status") in _STATUSES,
        f"{where} status must be one of {', '.join(_STATUSES)}",
    )
    if "retirement_date" in row:
        _date(row["retirement_date"], f"{where} retirement_date")


def _region_group(group: Any, where: str) -> None:
    keys = ("regions", "status", "retirement_date")
    _object(group, where, keys)
    _require(all(key in group for key in keys), f"{where} needs {', '.join(keys)}")
    regions = group["regions"]
    _require(
        isinstance(regions, list)
        and bool(regions)
        and all(isinstance(r, str) and _MODEL_ID.fullmatch(r) for r in regions),
        f"{where} regions must be a list of Region names",
    )
    _status(group, where)


def _retirement_row(provider: str, row: Any, where: str, today: date) -> None:
    keys = (
        "status",
        "as_of",
        "source_url",
        "retirement_date",
        "replacement",
        "redirected",
        "routes_to",
        "note",
        *(("regions",) if provider == "bedrock" else ()),
    )
    _object(row, where, keys)
    _provenance(row, where, today)
    _status(row, where)
    for key in ("replacement", "routes_to"):
        if key in row:
            _model_id(row[key], f"{where} {key}")
    _require(
        isinstance(row.get("redirected", False), bool),
        f"{where} redirected must be true or false",
    )
    _require(
        not row.get("redirected") or "routes_to" in row,
        f"{where} is redirected and needs routes_to",
    )
    if "regions" in row:
        groups = row["regions"]
        _require(
            isinstance(groups, list) and bool(groups),
            f"{where} regions must be a non-empty list",
        )
        for group in groups:
            _region_group(group, f"{where} region group")


def _rates(row: dict[str, Any], where: str) -> None:
    for key in RATE_KEYS:
        # A cached or write rate may be null: published as unknown.
        if key in row and (row[key] is not None or key in _REQUIRED_RATES):
            _rate(row[key], f"{where} {key}")


def _tier(tier: Any, where: str) -> None:
    _object(tier, where, ("up_to_input_tokens", *RATE_KEYS))
    _require(
        all(key in tier for key in _REQUIRED_RATES),
        f"{where} needs input and output rates",
    )
    _rates(tier, where)


def _price_row(provider: str, row: Any, where: str, today: date) -> None:
    _require(
        provider != "foundry",
        f"{where}: Foundry prices depend on the deployment type; "
        "set the price in the config instead",
    )
    _object(
        row,
        where,
        ("as_of", "source_url", "pricing_tiers", "change", "note", *RATE_KEYS),
    )
    _provenance(row, where, today)
    _require(
        all(key in row for key in _REQUIRED_RATES),
        f"{where} needs input and output rates",
    )
    _rates(row, where)
    if "pricing_tiers" in row:
        tiers = row["pricing_tiers"]
        _require(
            isinstance(tiers, list) and bool(tiers),
            f"{where} pricing_tiers must be a non-empty list",
        )
        for tier in tiers:
            _tier(tier, f"{where} pricing tier")
        require_tier_limits(tiers, f"{where} ")
    if "change" in row:
        change = _object(row["change"], f"{where} change", ("from", *RATE_KEYS))
        _date(change.get("from"), f"{where} change from")
        _rates(change, f"{where} change")


def catalog_id(model: str) -> str:
    """A model ID without its route or author prefixes."""
    return model.rsplit("/", 1)[-1]


def lookup_id(provider: str, model: str) -> str:
    """The ID a retirement row is looked up by."""
    catalog_model = catalog_id(model).lower()
    if provider == "bedrock":
        return bedrock_base_model(catalog_model)
    return catalog_model


def _section(
    document: dict[str, Any],
    name: str,
    check: Callable[[str, Any, str, date], None],
    today: date,
    key_of: Callable[[str, str], str],
) -> Rows:
    providers = document.get(name, {})
    _require(isinstance(providers, dict), f"{name} must be an object")
    rows: Rows = {}
    for provider, models in providers.items():
        _require(provider in PROVIDER_DEFAULTS, f"unknown provider {provider!r}")
        _require(isinstance(models, dict), f"{name}.{provider} must be an object")
        for model, row in models.items():
            _model_id(model, f"{name}.{provider} key {model!r}")
            where = f"{name}.{provider}.{model}"
            check(provider, row, where, today)
            key = (provider, key_of(provider, model))
            _require(key not in rows, f"{where} names the same model as another row")
            rows[key] = row
    return rows


def _text(value: Any, where: str) -> None:
    _require(
        isinstance(value, str) and bool(value) and value.isprintable(),
        f"{where} must be a printable string",
    )


def _names(value: Any, where: str) -> None:
    _require(
        isinstance(value, list)
        and bool(value)
        and all(isinstance(v, str) and _NAME.fullmatch(v) for v in value),
        f"{where} must be a list of names",
    )


def _call_rule(rule: Any, where: str, today: date) -> None:
    keys = ("match", "arguments", "message", "fix", "effect", "accepted_effect")
    reading = ("off_values", "on_values", "off_only_without")
    forcing = ("forced_by", "forced_values", "forced_with")
    _object(rule, where, (*keys, "roles", *reading, *forcing, "turned_on"))
    _require(
        rule.get("match") in MATCHERS,
        f"{where} match must be one of {', '.join(MATCHERS)}",
    )
    _names(rule.get("arguments"), f"{where} arguments")
    for key in ("message", "fix"):
        _text(rule.get(key), f"{where} {key}")
    for key in ("effect", "accepted_effect"):
        _require(
            key not in rule or rule[key] in _EFFECTS,
            f"{where} {key} must be one of {', '.join(_EFFECTS)}",
        )
    if rule["match"] == "last_message_role":
        _names(rule.get("roles"), f"{where} roles")
    for key in ("off_values", "on_values", "forced_values", "forced_with"):
        if key in rule:
            _names(rule[key], f"{where} {key}")
    if "forced_by" in rule:
        _text(rule["forced_by"], f"{where} forced_by")
    without = rule.get("off_only_without", {})
    _require(
        isinstance(without, dict)
        and all(isinstance(v, str) and _NAME.fullmatch(v) for v in without.values()),
        f"{where} off_only_without must map a value to an argument name",
    )
    if "turned_on" in rule:
        _turned_on(rule, f"{where} turned_on", today)


def _turned_on(rule: dict[str, Any], where: str, today: date) -> None:
    """What to report when a swap turns default thinking on."""
    _require(
        rule["match"] == "reads_first_block",
        f"{where} needs a rule that matches reads_first_block",
    )
    keys = ("field", "message", "fix", "source_url", "as_of")
    wording = _object(rule["turned_on"], where, keys)
    _require(all(key in wording for key in keys), f"{where} needs {', '.join(keys)}")
    _names([wording["field"]], f"{where} field")
    for key in ("message", "fix"):
        _text(wording[key], f"{where} {key}")
    _provenance(wording, where, today)


def _call_rules(document: dict[str, Any], bundled: CallRules, today: date) -> CallRules:
    providers = document.get("call_rules", {})
    _require(isinstance(providers, dict), "call_rules must be an object")
    rules: CallRules = {}
    for provider, apis in providers.items():
        _require(provider in PROVIDER_DEFAULTS, f"unknown provider {provider!r}")
        _require(isinstance(apis, dict), f"call_rules.{provider} must be an object")
        for api, named in apis.items():
            _require(isinstance(named, dict), f"call_rules.{provider} needs objects")
            for name, rule in named.items():
                where = f"call_rules.{provider}.{api}.{name}"
                _require(
                    all(_NAME.fullmatch(part) for part in (api, name))
                    and name != "as_of",
                    f"{where!r} is not a valid rule name",
                )
                _call_rule(rule, where, today)
                shipped = bundled.get((provider, api, name), rule)
                _require(
                    all(rule[k] == shipped[k] for k in ("match", "arguments")),
                    f"{where} cannot change the bundled match or arguments",
                )
                rules[(provider, api, name)] = rule
    return rules


def _forced_by(rules: CallRules) -> None:
    """A rule that `forced_by` names must test the values of one argument."""
    for (provider, api, name), rule in rules.items():
        if "forced_by" not in rule:
            continue
        named = rules.get((provider, api, rule["forced_by"]))
        _require(
            named is not None and named["match"] == "argument_values",
            f"call_rules.{provider}.{api}.{name} forced_by must name an "
            f"argument_values rule of {provider}.{api}",
        )


def _accepts(value: Any, rule: dict[str, Any], where: str) -> None:
    if rule["match"] != "argument_values":
        _require(isinstance(value, bool), f"{where} must be true or false")
        return
    if value is True:
        return
    _object(value, where, tuple(rule["arguments"]))
    _require(
        set(value) == set(rule["arguments"])
        and all(
            isinstance(accepted, list)
            and all(isinstance(item, (str, int, float)) for item in accepted)
            for accepted in value.values()
        ),
        f"{where} must be true or list the accepted values of every argument",
    )


def _behaviour_row(
    provider: str, row: Any, where: str, today: date, rules: CallRules
) -> None:
    _require(isinstance(row, dict) and "as_of" in row, f"{where} needs as_of")
    _require(
        _date(row["as_of"], f"{where} as_of") <= today,
        f"{where} as_of is in the future",
    )
    known = {name: rule for (p, _, name), rule in rules.items() if p == provider}
    for name, entry in row.items():
        if name == "as_of":
            continue
        _require(name in known, f"{where} names the unknown rule {name!r}")
        keys = ("accepts", "source_url", "note", "refused_with", "limits")
        _object(entry, f"{where}.{name}", keys)
        _source_url(entry.get("source_url"), f"{where}.{name} source_url")
        _accepts(entry.get("accepts"), known[name], f"{where}.{name} accepts")
        if "refused_with" in entry:
            _refused_with(entry, known[name], f"{where}.{name} refused_with")
        if "limits" in entry:
            _limits(entry, known[name], f"{where}.{name} limits")


def _refused_with(entry: dict[str, Any], rule: dict[str, Any], where: str) -> None:
    """What the model refuses next to another argument: accepted values beside
    that argument's values, or a last turn beside the argument itself."""
    given = entry["refused_with"]
    by_value = isinstance(given, dict) and bool({"accepted", "values"} & given.keys())
    if rule["match"] == "last_message_role" and not by_value:
        keys: tuple[str, ...] = ("argument", "sdk_argument", "source_url")
        refusal = _object(entry["refused_with"], where, keys)
        _require("argument" in refusal, f"{where} needs argument")
        for key in ("argument", "sdk_argument"):
            if key in refusal:
                _names([refusal[key]], f"{where} {key}")
    else:
        _require(
            rule["match"] == "argument_values",
            f"{where} needs a rule that matches argument_values",
        )
        keys = ("accepted", "argument", "values", "source_url")
        refusal = _object(entry["refused_with"], where, keys)
        _names(refusal.get("accepted"), f"{where} accepted")
        _names([refusal.get("argument")], f"{where} argument")
        _names(refusal.get("values"), f"{where} values")
    _source_url(refusal.get("source_url"), f"{where} source_url")


def _limits(entry: dict[str, Any], rule: dict[str, Any], where: str) -> None:
    """Bounds on a number that apply beside some accepted values."""
    _require(
        rule["match"] == "argument_values",
        f"{where} needs a rule that matches argument_values",
    )
    keys = ("accepted", "argument", "minimum", "below", "source_url")
    limits = _object(entry["limits"], where, (*keys, "below_certain"))
    _require(all(key in limits for key in keys), f"{where} needs {', '.join(keys)}")
    _require(
        isinstance(limits.get("below_certain", False), bool),
        f"{where} below_certain must be true or false",
    )
    _names(limits["accepted"], f"{where} accepted")
    _names([limits["argument"], limits["below"]], f"{where} argument and below")
    _require(type(limits["minimum"]) is int, f"{where} minimum must be an integer")
    _source_url(limits["source_url"], f"{where} source_url")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        _require(key not in result, f"duplicate key {key!r}")
        result[key] = value
    return result


class Document(NamedTuple):
    retirements: Rows
    prices: Rows
    call_rules: CallRules
    behaviours: Rows


_SECTIONS = ("schema_version", "retirements", "prices", "call_rules", "behaviours")


def parse_document(text: str, today: date | None = None) -> tuple[Rows, Rows]:
    """Validate the bundled document; return its retirement and price rows."""
    document = _parse(text, today, "request_lists", "model_families")
    return document.retirements, document.prices


def _parse(text: str, today: date | None = None, *bundled_only: str) -> Document:
    """Validate every section of one data document."""
    try:
        document = json.loads(text, object_pairs_hook=_unique_object)
    except RecursionError:
        raise ValueError("the JSON is nested too deeply") from None
    _object(document, "the document", (*_SECTIONS, *bundled_only))
    version = document.get("schema_version")
    _require(
        type(version) is int and version == SCHEMA_VERSION,
        f"schema_version must be {SCHEMA_VERSION}",
    )
    current = today or clock.today_utc()
    retirements = _section(document, "retirements", _retirement_row, current, lookup_id)
    prices = _section(document, "prices", _price_row, current, lambda _, model: model)
    call_rules = _call_rules(document, BUNDLED_CALL_RULES, current)
    in_effect = {**BUNDLED_CALL_RULES, **call_rules}
    _forced_by(in_effect)
    behaviours = _section(
        document,
        "behaviours",
        lambda provider, row, where, today: _behaviour_row(
            provider, row, where, today, in_effect
        ),
        current,
        lookup_id,
    )
    return Document(
        {key: runtime_row(row) for key, row in retirements.items()},
        {key: runtime_row(row) for key, row in prices.items()},
        call_rules,
        behaviours,
    )


def runtime_row(row: dict[str, Any]) -> dict[str, Any]:
    """A row as the code reads it: without its note, Region groups as tuples."""
    result = {key: value for key, value in row.items() if key != "note"}
    if "regions" in result:
        result["regions"] = tuple(
            {**group, "regions": tuple(group["regions"])} for group in result["regions"]
        )
    return result


def bundled_text() -> str:
    """The bundled data file as shipped."""
    return (
        resources.files(__package__)
        .joinpath("data/models.json")
        .read_text(encoding="utf-8")
    )


# The shipped file, parsed once; the sections below are read from it.
_BUNDLED = json.loads(bundled_text())


def _bundled_call_rules() -> CallRules:
    return {
        (provider, api, name): rule
        for provider, apis in _BUNDLED["call_rules"].items()
        for api, rules in apis.items()
        for name, rule in rules.items()
    }


def _bundled_rows(section: str) -> Rows:
    # Not validated here: an import must not depend on the machine's clock.
    # The test suite runs the validator over the shipped file.
    return {
        (provider, model): runtime_row(row)
        for provider, models in _BUNDLED[section].items()
        for model, row in models.items()
    }


class Overlay:
    """One validated overlay file; its rows replace bundled rows of the same key."""

    def __init__(self, label: str, path: Path, document: Document) -> None:
        # `label` is for output only; `path` is what is read.
        self.label = str(redact_secrets(label))
        self.path = path
        self.retirements = document.retirements
        self.prices = document.prices
        self.call_rules = document.call_rules
        self.behaviours = document.behaviours
        self.explicit = False  # named with `--models-data`, not found by default
        self._merged: tuple[Mapping[Any, Any], Rows] | None = None

    def over(self, bundled: Rows) -> Rows:
        """The retirement rows in effect, merged once per bundled table."""
        if self._merged is None or self._merged[0] is not bundled:
            self._merged = (bundled, {**bundled, **self.retirements})
        return self._merged[1]


# Process-wide because the runner prices results on worker threads; set only
# through `applied`, which always restores it.
_ACTIVE: Overlay | None = None


def active() -> Overlay | None:
    """The overlay in effect, if any."""
    return _ACTIVE


def found() -> Overlay | None:
    """The overlay in effect when nobody named it: under `--ci` it clears nothing."""
    return _ACTIVE if _ACTIVE and not _ACTIVE.explicit else None


def active_label() -> str | None:
    """The overlay file's name for output, or None when only the bundle answers."""
    return _ACTIVE.label if _ACTIVE else None


@contextmanager
def applied(overlay: Overlay | None) -> Iterator[None]:
    """Put an overlay in effect for the duration of one command or tool call."""
    global _ACTIVE
    previous, _ACTIVE = _ACTIVE, overlay
    try:
        yield
    finally:
        _ACTIVE = previous


def load_overlay(path: Path, label: str) -> Overlay:
    """Read and validate one overlay file; raise ValueError naming it."""
    try:
        if not path.is_file():
            raise ValueError("not a readable file")
        with path.open("rb") as handle:
            data = handle.read(MAX_BYTES + 1)
        _require(len(data) <= MAX_BYTES, "the file is larger than 1 MiB")
        document = _parse(data.decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"models data {label}: {exc}") from None
    return Overlay(label, path.resolve(), document)


def find_overlay(explicit: Path | None = None) -> Overlay | None:
    """The `--models-data` file, else the project file in the current directory."""
    if explicit is not None:
        overlay = load_overlay(explicit, str(explicit))
        overlay.explicit = True
        return overlay
    # lexists: a dangling link is an overlay that cannot be read, not no overlay.
    if not os.path.lexists(constants.DEFAULT_OVERLAY):
        return None
    return load_overlay(constants.DEFAULT_OVERLAY, constants.DEFAULT_OVERLAY.as_posix())


def call_rules() -> CallRules:
    """The call rules in effect: the bundled ones and those the overlay adds."""
    added = _ACTIVE.call_rules if _ACTIVE else {}
    return {**BUNDLED_CALL_RULES, **added}


def behaviour(provider: str, model: str) -> tuple[dict[str, Any], str] | None:
    """A model's behaviour row and the layer it came from; None without one."""
    key = (provider, lookup_id(provider, model))
    if _ACTIVE and key in _ACTIVE.behaviours:
        return _ACTIVE.behaviours[key], "overlay"
    row = BUNDLED_BEHAVIOURS.get(key)
    return (row, "bundled") if row else None


def behaviour_models(provider: str) -> set[str]:
    """Every model of a provider with a behaviour row, bundled or overlay."""
    added = _ACTIVE.behaviours if _ACTIVE else {}
    rows = {**BUNDLED_BEHAVIOURS, **added}
    return {model for owner, model in rows if owner == provider}


BUNDLED_CALL_RULES = _bundled_call_rules()
# The model lists of the request checks and the model families the scan knows;
# bundled only, so no file can set them.
BUNDLED_REQUEST_LISTS = _BUNDLED["request_lists"]
BUNDLED_MODEL_FAMILIES = _BUNDLED["model_families"]
# The word before `/` that names a provider, as in `google/gemini-...`.
ROUTE_PROVIDERS: dict[str, str] = {
    word: provider
    for provider, family in BUNDLED_MODEL_FAMILIES.items()
    for word in family["routes"]
}
_FAMILY_NAMES = [
    (re.compile("|".join(family["names"])), provider)
    for provider, family in BUNDLED_MODEL_FAMILIES.items()
]
BUNDLED_BEHAVIOURS = _bundled_rows("behaviours")
BUNDLED_RETIREMENTS = _bundled_rows("retirements")
BUNDLED_PRICES = _bundled_rows("prices")


def provider_for(model: str) -> str | None:
    """The provider a model's route word or family name means; None if neither."""
    if model.casefold().startswith("openrouter/"):
        return "openrouter"
    prefix, separator, _ = model.partition("/")
    if separator and prefix.casefold() in ROUTE_PROVIDERS:
        return ROUTE_PROVIDERS[prefix.casefold()]
    # Another route (`azure/`, `vertex_ai/`) follows dates of its own.
    if separator and prefix.casefold() != "models":
        return None
    name = catalog_id(model).casefold()
    return next((owner for start, owner in _FAMILY_NAMES if start.match(name)), None)
