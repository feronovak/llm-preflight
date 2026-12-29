"""Bundled model-retirement snapshot and the three-state verdict built on it.

Rows live in `data/models.json`, hand-reviewed against the official provider
deprecation pages. The verdict is pure: callers pass today's date. Absence from the table is not a
verdict; it is reported as unknown.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Iterable
from datetime import date, timedelta
from pathlib import Path
from typing import Any, NamedTuple

from . import clock
from .model_data import BUNDLED_RETIREMENTS, active, active_label, found, lookup_id
from .providers import bedrock_region
from .redaction import printable, redact_secrets

ANTHROPIC_DEPRECATIONS_URL = (
    "https://platform.claude.com/docs/en/about-claude/model-deprecations"
)
OPENAI_DEPRECATIONS_URL = "https://developers.openai.com/api/docs/deprecations"
GEMINI_DEPRECATIONS_URL = "https://aistudio.google.com/docs/deprecations"
FOUNDRY_RETIREMENTS_URL = (
    "https://learn.microsoft.com/en-us/azure/foundry/openai/concepts/"
    "model-retirement-schedule"
)
BEDROCK_LIFECYCLE_URL = (
    "https://docs.aws.amazon.com/bedrock/latest/userguide/model-lifecycle-legacy.html"
)
BEDROCK_ERGO_URL = "https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-amazon-ergo-1-0.html"
META_PRICING_URL = "https://dev.meta.ai/docs/pricing-rate-limits"
MINIMAX_MODELS_URL = "https://platform.minimax.io/docs/faq/models.md"
MISTRAL_MODELS_URL = "https://docs.mistral.ai/models"
RETIREMENT_PROVIDERS: tuple[str, ...] = (
    "anthropic",
    "bedrock",
    "foundry",
    "gemini",
    "meta",
    "minimax",
    "mistral",
    "openai",
)
DEFAULT_MAX_AGE_DAYS = 30
# Verdict statuses that leave a model unsettled, and those that make a finding.
UNSETTLED_STATUSES = frozenset({"retiring", "stale", "alias_unmapped"})
FINDING_STATUSES = UNSETTLED_STATUSES | {"retired"}
_MAX_WARNED_AGE_DAYS = 90  # past this, `--ci` blocks a stale row
_DATED_SUFFIX = {
    "anthropic": re.compile(r"-\d{8}$"),
    "openai": re.compile(r"-\d{4}-\d{2}-\d{2}$"),
}
_ANTHROPIC_ALIAS_TAIL = re.compile(r"-(?:latest|0)$")
EXPIRY_NOTICE_DAYS = 7
PUBLIC_RETIREMENTS: dict[tuple[str, str], dict[str, Any]] = BUNDLED_RETIREMENTS
GEMINI_MODEL_REDIRECTS = {
    model: row["routes_to"]
    for (provider, model), row in PUBLIC_RETIREMENTS.items()
    if provider == "gemini" and row.get("redirected")
}


def snapshot_summary() -> dict[str, Any]:
    """Describe the bundled snapshot so reports can state its coverage."""
    as_of_dates = sorted(row["as_of"] for row in PUBLIC_RETIREMENTS.values())
    valid_until = date.fromisoformat(as_of_dates[0]) + timedelta(
        days=DEFAULT_MAX_AGE_DAYS
    )
    return {
        "providers": list(RETIREMENT_PROVIDERS),
        "rows": len(PUBLIC_RETIREMENTS),
        "oldest_as_of": as_of_dates[0],
        "newest_as_of": as_of_dates[-1],
        "valid_until": valid_until.isoformat(),
    }


def oldest_row_age(today: date) -> str:
    """For the first line of a report: how old the bundled data is."""
    reviewed = snapshot_summary()["oldest_as_of"]
    age = (today - date.fromisoformat(reviewed)).days
    return f"Oldest bundled row reviewed {reviewed}, {age} days ago."


def selected_snapshot(
    entries: list[dict[str, Any]], max_age_days: int = DEFAULT_MAX_AGE_DAYS
) -> dict[str, Any]:
    """The snapshot summary with `valid_until` taken from the selected rows.

    The bundled-wide date can differ from the rows a config uses. A retired
    row's verdict does not change when it goes stale, so it does not count;
    with no other selected row nothing goes stale, so the key is absent.
    """
    summary = snapshot_summary()
    reviewed = [
        entry["as_of"]
        for entry in entries
        if entry.get("as_of") and entry.get("status") != "retired"
    ]
    if not reviewed:
        summary.pop("valid_until")
        return summary
    oldest = date.fromisoformat(min(reviewed))
    summary["valid_until"] = (oldest + timedelta(days=max_age_days)).isoformat()
    return summary


def expiry_notice(
    snapshot: dict[str, Any], today: date, overlay_label: str | None = None
) -> str | None:
    """Text-only warning that the rows go stale soon; never a verdict.

    `overlay_label` names the overlay file when its row is the oldest one.
    """
    valid_until = snapshot.get("valid_until")
    if not valid_until:
        return None
    days_left = (date.fromisoformat(valid_until) - today).days
    if not 0 <= days_left <= EXPIRY_NOTICE_DAYS:
        return None
    rows = f"rows in {overlay_label}" if overlay_label else "bundled retirement rows"
    return (
        f"The {rows} for these models are valid until "
        f"{valid_until} ({days_left} {'day' if days_left == 1 else 'days'} left). After that, "
        f"their review is out of date until you update {overlay_label or 'llm-preflight'}: "
        "an active model's row turns stale, which --require-fresh-data fails on; "
        "a retiring model's row stays retiring."
    )


_MODELS_DATA_OPTION = " --models-data "


def models_data_flag() -> str:
    """The `--models-data` a printed follow-up command needs to read the same rows.

    Empty without an overlay, and for the default file, which is read anyway.
    """
    overlay = active()
    if overlay is None or not overlay.explicit:
        return ""
    path = printable(redact_secrets(str(Path(overlay.label))))
    if path.startswith("-"):
        path = f"./{path}"  # else argparse reads it as an option
    return f"{_MODELS_DATA_OPTION}{shlex.quote(path)}"


def without_models_data(command: str) -> str:
    """A next command without its file path, which a plan hash leaves out."""
    return command.partition(_MODELS_DATA_OPTION)[0]


def next_command(provider: str, model: str, replacement: str) -> str:
    return (
        'llm-preflight --quick "<your prompt>" '
        f"--models {provider}:{model},{provider}:{replacement} --dry-run"
        f"{models_data_flag()}"
    )


def unique_next_commands(verdicts: Iterable[dict[str, Any]]) -> list[str]:
    """Each distinct next command in first-seen order, skipping verdicts without one."""
    return list(
        dict.fromkeys(
            verdict["next_command"] for verdict in verdicts if "next_command" in verdict
        )
    )


def _row_status(row: dict[str, Any] | None, today: date) -> str:
    """Status of a row ignoring freshness; used for the replacement look-up."""
    if row is None:
        return "unknown"
    retirement_date = row.get("retirement_date")
    if row["status"] == "retired" or (
        retirement_date and date.fromisoformat(retirement_date) <= today
    ):
        return "retired"
    if row["status"] == "deprecated":
        return "retiring"
    return "active"


def is_old_row(
    as_of: str, today: date, max_age_days: int = DEFAULT_MAX_AGE_DAYS
) -> bool:
    """Whether a data row's review date is past the limit; the last day is not."""
    return (today - date.fromisoformat(as_of)).days > max_age_days


_Table = dict[tuple[str, str], dict[str, Any]]
# The two most recent tables: the bundle and the rows under an overlay.
_DATED_INDEXES: list[tuple[_Table, dict[tuple[str, str], list[str]]]] = []


def _rows() -> _Table:
    """The rows a verdict reads: the bundle, under the overlay when one applies."""
    overlay = active()
    if overlay is None or not overlay.retirements:
        return PUBLIC_RETIREMENTS
    return overlay.over(PUBLIC_RETIREMENTS)


def overlay_answers(provider: str, row_ids: Iterable[str]) -> str | None:
    """The overlay file's label when it holds any of these rows."""
    overlay = active()
    if overlay and any((provider, row) in overlay.retirements for row in row_ids):
        return overlay.label
    return None


def _dated_index(table: _Table) -> dict[tuple[str, str], list[str]]:
    """Dated rows by (provider, stem), built once per table."""
    for indexed, index in _DATED_INDEXES:
        if indexed is table:
            return index
    index = {}
    for provider, row_id in table:
        suffix = _DATED_SUFFIX.get(provider)
        match = suffix and suffix.search(row_id)
        if match:
            stem = row_id[: match.start()]
            index.setdefault((provider, stem), []).append(row_id)
    _DATED_INDEXES[:] = [(table, index), *_DATED_INDEXES[:1]]
    return index


def _alias_candidates(table: _Table, provider: str, model_id: str) -> list[str]:
    """Dated rows that an alias without a row of its own may stand for."""
    if provider not in _DATED_SUFFIX:
        return []
    stems = {model_id}
    if provider == "anthropic":
        stems.add(_ANTHROPIC_ALIAS_TAIL.sub("", model_id))
    index = _dated_index(table)
    return sorted({row for stem in stems for row in index.get((provider, stem), [])})


class _Match(NamedTuple):
    """The row a model ID resolves to, and the rows that decided it."""

    row: dict[str, Any] | None
    matched_id: str | None
    row_ids: list[str]


def _match_row(table: _Table, provider: str, model_id: str) -> _Match:
    """The model's own row, else the one its dated rows agree on (Anthropic).

    No row and some `row_ids` means an alias without a safe mapping.
    """
    row = table.get((provider, model_id))
    if row is not None:
        return _Match(row, None, [model_id])
    candidates = _alias_candidates(table, provider, model_id)
    rows = [table[(provider, c)] for c in candidates]
    if rows and provider == "anthropic" and _same_finding(rows):
        # The newest snapshot, so a re-date never changes which page is cited;
        # the oldest review date decides staleness.
        matched = candidates[-1]
        oldest = min(row["as_of"] for row in rows)
        return _Match(
            {**table[(provider, matched)], "as_of": oldest}, matched, candidates
        )
    return _Match(None, None, candidates)


def _bundled_match(provider: str, model: str) -> _Match:
    """The bundled rows a model name resolves to, whatever a user file says."""
    return _match_row(PUBLIC_RETIREMENTS, provider, lookup_id(provider, model))


def bundled_alias(provider: str, model_id: str) -> str | None:
    """The bundled row an alias stands for, whatever a user file says."""
    return _match_row(PUBLIC_RETIREMENTS, provider, model_id).matched_id


def bundled_rows(provider: str, model: str) -> list[str]:
    """The bundled rows a name stands for, mapped or not."""
    return _bundled_match(provider, model).row_ids


def _same_finding(rows: list[dict[str, Any]]) -> bool:
    return (
        len(
            {
                (r["status"], r.get("retirement_date"), r.get("replacement"))
                for r in rows
            }
        )
        == 1
    )


def _unmapped_verdict(candidates: list[str]) -> dict[str, Any]:
    return {
        "status": "alias_unmapped",
        "decision": "inconclusive",
        "reason": "alias without a safe mapping to one snapshot row",
        "next_step": (
            "name the dated snapshot ID your provider routes this alias to; "
            f"snapshot rows that may apply: {', '.join(candidates)}"
        ),
        "alias_candidates": candidates,
    }


def _region_row(row: dict[str, Any], region: str | None) -> dict[str, Any] | None:
    """The row as the Region's group dates it, or None when no group lists it."""
    for group in row["regions"]:
        if region in group["regions"]:
            return {
                **{key: value for key, value in row.items() if key != "regions"},
                "status": group["status"],
                "retirement_date": group["retirement_date"],
            }
    return None


def _unlisted_region_verdict(row: dict[str, Any], region: str | None) -> dict[str, Any]:
    listed = sorted({r for group in row["regions"] for r in group["regions"]})
    where = f"Region {region}" if region else "a route with no known Region"
    return {
        "status": "unknown",
        "decision": "none",
        "reason": f"no retirement snapshot row for this model in {where}",
        "next_step": (
            "the provider lists an end-of-life date only in "
            f"{', '.join(listed)}; read {row['source_url']} for {where}"
        ),
    }


def _uncovered_verdict() -> dict[str, Any]:
    covered = ", ".join(RETIREMENT_PROVIDERS)
    return {
        "status": "unknown",
        "decision": "none",
        "reason": "no retirement snapshot row for this model",
        "next_step": (
            "no retirement snapshot for this provider or model; the bundled "
            f"snapshot covers {covered} text-generation models"
        ),
    }


def _row_facts(row: dict[str, Any], matched_id: str | None) -> dict[str, Any]:
    """What a verdict repeats from its row."""
    facts: dict[str, Any] = {
        key: row[key]
        for key in ("retirement_date", "replacement", "as_of", "source_url")
        if key in row
    }
    if matched_id:
        facts["matched_id"] = matched_id
    # Its own field, so the plan hash keeps it when it drops `reason`.
    if row.get("redirected"):
        facts["routes_to"] = row["routes_to"]
    return facts


def _replacement_facts(
    replacement: str, table: _Table, provider: str, model_id: str, today: date
) -> dict[str, str]:
    """The replacement's own status and the command that previews it."""
    return {
        "replacement_status": _row_status(
            table.get((provider, lookup_id(provider, replacement))), today
        ),
        "next_command": next_command(provider, model_id, replacement),
    }


def _judge(
    row: dict[str, Any],
    today: date,
    max_age_days: int,
    overlay_label: str | None,
) -> tuple[str, str, str]:
    """A row's status, decision and reason on `today`."""
    as_of = row["as_of"]
    stale = is_old_row(as_of, today, max_age_days)
    row_name = f"row in {overlay_label}" if overlay_label else "snapshot row"
    stale_note = (
        (
            f"; {row_name} reviewed {as_of} is older than {max_age_days} days, "
            f"review {row['source_url']}"
        )
        if stale
        else ""
    )
    base_status = _row_status(row, today)
    retirement_date = row.get("retirement_date")
    if base_status == "retired":
        reason = (
            f"retired on {retirement_date}" if retirement_date else "listed as retired"
        )
        return "retired", "fail", reason + stale_note
    if stale and base_status == "active":
        reason = f"{row_name} reviewed {as_of} is older than {max_age_days} days"
        return "stale", "inconclusive", reason
    if base_status == "retiring":
        if retirement_date:
            reason = f"retirement announced for {retirement_date}"
        elif row.get("redirected"):
            reason = (
                "deprecated; no shutdown date listed; "
                f"requests automatically route to {row['routes_to']}"
            )
        else:
            reason = "deprecated; retirement date to be announced"
        return "retiring", "inconclusive", reason + stale_note
    if row.get("redirected"):
        reason = (
            f"no shutdown date listed; requests automatically route to {row['routes_to']}; "
            "the endpoint is not shutting down"
        )
    else:
        reason = f"listed active as of {as_of}"
    return "active", "pass", reason


def _next_step(
    status: str,
    row: dict[str, Any],
    replacement_status: str | None,
    overlay_label: str | None,
) -> str:
    source_url = row["source_url"]
    if status == "stale":
        return f"update {overlay_label or 'llm-preflight'} or review {source_url}"
    if status not in {"retired", "retiring"}:
        return f"listed active as of {row['as_of']} ({source_url})"
    replacement = row.get("replacement")
    if not replacement:
        return f"no single replacement recorded; read the page, choose one and preflight it ({source_url})"
    step = (
        f"provider names {replacement} as the replacement; preview it with "
        f"the next command ({source_url})"
    )
    if replacement_status in {"retired", "retiring"}:
        step += f"; {replacement} is itself {replacement_status}"
    return step


def retirement_verdict(
    provider: str | None,
    model: str,
    today: date,
    max_age_days: int = DEFAULT_MAX_AGE_DAYS,
    *,
    region: str | None = None,
) -> dict[str, Any]:
    """Classify one model against the bundled snapshot for the given day.

    `region` selects the Region group of a Bedrock row; without it, a row that
    dates Regions separately is unknown.
    """
    if not provider:
        return _uncovered_verdict()
    catalog_model = lookup_id(provider, model)
    table = _rows()
    row, matched_id, answering = _match_row(table, provider, catalog_model)
    if row is None:
        if not answering:
            return _uncovered_verdict()
        return _from_layer(
            _unmapped_verdict(answering), overlay_answers(provider, answering)
        )
    overlay_label = overlay_answers(provider, answering)
    if "regions" in row:
        regional = _region_row(row, region)
        if regional is None:
            return _from_layer(_unlisted_region_verdict(row, region), overlay_label)
        row = regional
    verdict = _row_facts(row, matched_id)
    if replacement := row.get("replacement"):
        verdict |= _replacement_facts(
            replacement, table, provider, catalog_model, today
        )
    status, decision, reason = _judge(row, today, max_age_days, overlay_label)
    verdict.update(
        {
            "status": status,
            "decision": decision,
            "reason": reason,
            "next_step": _next_step(
                status, row, verdict.get("replacement_status"), overlay_label
            ),
        }
    )
    return _from_layer(verdict, overlay_label)


def _from_layer(verdict: dict[str, Any], overlay_label: str | None) -> dict[str, Any]:
    """Mark a verdict an overlay row answered; bundled verdicts stay unchanged.

    The mark is part of the dry-run plan, so a receipt stops matching when an
    overlay row starts or stops answering for a selected model.
    """
    if overlay_label:
        verdict["data_source"] = "overlay"
    return verdict


def replacement_chain(
    provider: str, model: str, replacement: str, today: date
) -> list[dict[str, str]]:
    """Each named replacement in turn with its row status, stopping at a repeat."""
    table = _rows()
    seen = {lookup_id(provider, model)}
    chain: list[dict[str, str]] = []
    named: str | None = replacement
    while named and (row_id := lookup_id(provider, named)) not in seen:
        seen.add(row_id)
        row = table.get((provider, row_id))
        chain.append({"model": named, "status": _row_status(row, today)})
        named = row.get("replacement") if row else None
    return chain


def chain_text(chain: list[dict[str, str]] | None) -> str | None:
    """A replacement chain worth printing: one that is retired or has no row."""
    if not chain or not any(link["status"] in {"retired", "unknown"} for link in chain):
        return None
    no_row = "no retirement row, not verified"
    return " -> ".join(
        f"{link['model']} ({no_row if link['status'] == 'unknown' else link['status']})"
        for link in chain
    )


def _bundled_status(
    provider: str, model: str, today: date, region: str | None
) -> str | None:
    """What the bundle alone says, for a verdict an overlay row answered."""
    row = _bundled_match(provider, model).row
    if row is not None and "regions" in row:
        row = _region_row(row, region)
    return None if row is None else _row_status(row, today)


def _unmapped_candidates(provider: str, model: str) -> list[str]:
    """The bundled rows an alias may stand for when the bundle cannot map it."""
    match = _bundled_match(provider, model)
    return [] if match.row else match.row_ids


def output_fields(
    provider: str | None,
    model: str,
    verdict: dict[str, Any],
    today: date,
    region: str | None = None,
) -> dict[str, Any]:
    """Where a verdict's row came from and how old it is, for printed output only.

    These never enter the dry-run plan: the age changes daily and would void
    every approval receipt.
    """
    as_of = verdict.get("as_of")
    source = verdict.get("data_source") or ("bundled" if as_of else None)
    fields: dict[str, Any] = {
        "data_source": source,
        "data_age_days": (today - date.fromisoformat(as_of)).days if as_of else None,
    }
    if provider is None:
        return fields
    if source == "overlay":
        bundled = _bundled_status(provider, model, today, region)
        if bundled:
            fields["bundled_status"] = bundled
        candidates = _unmapped_candidates(provider, model)
        if candidates and verdict["status"] == "stale":
            fields["alias_candidates"] = candidates
    if verdict.get("replacement"):
        fields["replacement_chain"] = replacement_chain(
            provider, model, verdict["replacement"], today
        )
    return fields


def is_stale_warning(verdict: dict[str, Any]) -> bool:
    """A stale row that `--ci` only warns about by default, up to 90 days old.

    A stale overlay row over a bundled retired or retiring one, or over an
    alias the bundle cannot map, still blocks, so an overlay cannot clear a
    shutdown for good. `verdict` carries `output_fields`.
    """
    return (
        verdict["status"] == "stale"
        and (verdict.get("data_age_days") or 0) <= _MAX_WARNED_AGE_DAYS
        and "alias_candidates" not in verdict
        and verdict.get("bundled_status") not in {"retired", "retiring"}
    )


_EASES_UNMAPPED = {"active", "unknown", "stale"}


def _held_without_bundled(verdict: dict[str, Any]) -> str | None:
    """No bundled row answers: an alias it cannot map, or no row."""
    eased = (
        verdict.get("data_source") == "overlay" and verdict["status"] in _EASES_UNMAPPED
    )
    if eased and _unmapped_candidates(verdict["provider"], verdict["model"]):
        return "alias_unmapped"
    return None


def _held_over_active(verdict: dict[str, Any], today: date) -> str | None:
    """A bundled active row holds only against a file when it is very old."""
    if verdict["status"] in {"retired", "retiring"}:  # the file is the stricter one
        return None
    row = _bundled_match(verdict["provider"], verdict["model"]).row
    old = row and is_old_row(row["as_of"], today, _MAX_WARNED_AGE_DAYS)
    return "more than 90 days old" if old else None


def held_as(verdict: dict[str, Any], today: date) -> str | None:
    """What the bundle says that a default data file may not clear, else None.

    `verdict` carries `output_fields`, `provider` and `model`.
    """
    bundled, status = verdict.get("bundled_status"), verdict["status"]
    if not found():
        return None
    if not bundled:
        return _held_without_bundled(verdict)
    if bundled == "active":
        return _held_over_active(verdict, today)
    # One candidate beside a bundled status is a Vertex AI date: the bundle cannot
    # map that. A file that unmaps a bundled alias leaves two or more.
    if len(verdict.get("alias_candidates", ())) == 1:
        return "alias_unmapped" if status in _EASES_UNMAPPED else None
    if bundled == "retired":
        return "retired" if status != "retired" else None
    return "retiring" if status in {"active", "unknown", "alias_unmapped"} else None


def held_note(entries: Iterable[dict[str, Any]], today: date) -> str | None:
    """The exit line's part on the models a default data file may not clear."""
    held = sorted(
        {
            f"{entry['provider']}:{entry['model']} is {why}"
            for entry in entries
            if (why := held_as(entry, today))
        }
    )
    if not held:
        return None
    label = active_label()
    return (
        f"{', '.join(held)} in the bundled snapshot; {label} was found by default "
        f"and cannot clear that under --ci, --models-data {label} can"
    )


def ci_decision(
    decision: str,
    verdicts: list[dict[str, Any]],
    require_fresh: bool = False,
    today: date | None = None,
) -> str:
    """The decision `--ci` exits on; the reported decision does not change.

    A shutdown that a data file found by default does not report still counts.
    `inconclusive` turns into `pass` when warnings are its only cause.
    """
    today = today or clock.today_utc()
    if held := {why for v in verdicts if (why := held_as(v, today))}:
        return worst_decision(
            [decision, "fail" if "retired" in held else "inconclusive"]
        )
    if require_fresh or decision != "inconclusive":
        return decision
    warned = [is_stale_warning(verdict) for verdict in verdicts]
    blocked = any(
        verdict["status"] in UNSETTLED_STATUSES and not warning
        for verdict, warning in zip(verdicts, warned, strict=True)
    )
    return "pass" if any(warned) and not blocked else decision


def cleared_retirement(name: str, verdict: dict[str, Any]) -> str | None:
    """Text for an overlay row that leaves a bundled retirement not reported."""
    overlay = active()
    bundled = verdict.get("bundled_status")
    if (
        overlay is None
        or bundled not in {"retired", "retiring"}
        or verdict["status"] not in {"active", "unknown"}
    ):
        return None
    return (
        f"{name} is {bundled} in the bundled snapshot; "
        f"the row in {overlay.label} overrides it"
    )


# Bandit B105 misreads the "pass" key as a hard-coded password; without the
# suppression, `make audit` fails.
_DECISION_RANK = {"fail": 3, "inconclusive": 2, "pass": 1}  # nosec B105


def strictness(verdict: dict[str, Any]) -> tuple[int, bool]:
    """Sorts verdicts: fail, inconclusive, a stale warning, pass, then none."""
    rank = _DECISION_RANK.get(verdict["decision"], 0)
    return rank, not is_stale_warning(verdict)


def worst_decision(decisions: Iterable[str]) -> str:
    """Worst of fail > inconclusive > pass; "none" when nothing was verified."""
    ranked = [decision for decision in decisions if decision in _DECISION_RANK]
    if not ranked:
        return "none"
    return max(ranked, key=_DECISION_RANK.__getitem__)


def retirement_report(
    models: list[dict[str, Any]],
    today: date,
    max_age_days: int = DEFAULT_MAX_AGE_DAYS,
) -> dict[str, Any]:
    """Verdicts for a selected model list, for the doctor and the dry-run."""
    entries = []
    for model in models:
        provider = model.get("provider", "openai_compatible")
        verdict = retirement_verdict(
            provider,
            model["model"],
            today,
            max_age_days,
            region=bedrock_region(model.get("base_url")),
        )
        entries.append({"provider": provider, "model": model["model"], **verdict})
    summary = {
        status: sum(entry["status"] == status for entry in entries)
        for status in (
            "retired",
            "retiring",
            "stale",
            "active",
            "alias_unmapped",
            "unknown",
        )
    }
    return {
        "decision": worst_decision(entry["decision"] for entry in entries),
        "summary": summary,
        "models": entries,
        "next_commands": unique_next_commands(entries),
        "snapshot": selected_snapshot(entries, max_age_days),
    }
