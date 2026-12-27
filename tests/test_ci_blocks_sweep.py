"""No shape of a default data file makes `--ci` milder on a bundled shutdown.

Every bundled retired or retiring ID, every undated alias the bundle maps to
one, and every undated alias it cannot map is checked against every file shape
below.
"""

import json
from datetime import date, timedelta

import pytest

from llm_preflight import clock, model_data, retirements
from llm_preflight.scan.audit import audit_source

TODAY = date(2026, 12, 26)
URL = "https://example.com/models"
DEFAULT = ".llm-preflight/models.json"
TABLE = retirements.PUBLIC_RETIREMENTS
_RANK = {"fail": 3, "inconclusive": 2}


def _row(status="active", age=0, **extra):
    as_of = (TODAY - timedelta(days=age)).isoformat()
    return {"status": status, "as_of": as_of, "source_url": URL, **extra}


FRESH = _row()
STALE = _row(age=45)
RETIRING = _row("deprecated", retirement_date="2027-06-01")


def _shutdown(row):
    return retirements._row_status(row, TODAY) in {"retired", "retiring"}


def _aliases():
    """Undated names the bundle maps to a shutdown, or cannot map at all."""
    found = set()
    for provider, model in TABLE:
        suffix = retirements._DATED_SUFFIX.get(provider)
        if not suffix or not suffix.search(model):
            continue
        stem = suffix.sub("", model)
        for name in (stem, f"{stem}-latest", f"{stem}-0"):
            match = retirements._match_row(TABLE, provider, name)
            unmapped = not match.row and match.row_ids
            shutdown = match.row and _shutdown(match.row)
            if (provider, name) not in TABLE and (unmapped or shutdown):
                found.add((provider, name))
    return found


TARGETS = sorted({key for key, row in TABLE.items() if _shutdown(row)} | _aliases())


def _other(provider):
    return "anthropic" if provider == "openai" else "openai"


def _snapshot(provider, model):
    return f"{model}-2099-12-31" if provider == "openai" else f"{model}-20991231"


def _candidates(provider, model):
    return retirements._match_row(TABLE, provider, model).row_ids


# Each shape: the rows one target adds to the file, as (provider, model, row).
SHAPES = {
    "own active": lambda p, m: [(p, m, FRESH)],
    "own stale": lambda p, m: [(p, m, STALE)],
    "own retiring": lambda p, m: [(p, m, RETIRING)],
    "second provider active": lambda p, m: [(_other(p), m, FRESH)],
    "second provider stale": lambda p, m: [(_other(p), m, STALE)],
    "second provider retiring": lambda p, m: [(_other(p), m, RETIRING)],
    "both providers": lambda p, m: [(p, m, FRESH), (_other(p), m, STALE)],
    "both, second retiring": lambda p, m: [(p, m, FRESH), (_other(p), m, RETIRING)],
    "added snapshot active": lambda p, m: [(p, _snapshot(p, m), FRESH)],
    "added snapshot stale": lambda p, m: [(p, _snapshot(p, m), STALE)],
    "added snapshot retiring": lambda p, m: [(p, _snapshot(p, m), RETIRING)],
    "added snapshot, second provider": lambda p, m: [
        (p, _snapshot(p, m), FRESH),
        (_other(p), m, STALE),
    ],
    "every candidate active": lambda p, m: [
        (p, row, FRESH) for row in _candidates(p, m)
    ],
    "every candidate stale": lambda p, m: [
        (p, row, STALE) for row in _candidates(p, m)
    ],
}


def _overlay(tmp_path, shape, second_price=False):
    rows: dict = {}
    prices: dict = {}
    for provider, model in TARGETS:
        for owner, name, row in SHAPES[shape](provider, model):
            rows.setdefault(owner, {})[name] = row
        if second_price:
            prices.setdefault(_other(provider), {})[model] = {
                "input_cost_per_million": 1.0,
                "output_cost_per_million": 1.0,
                "as_of": TODAY.isoformat(),
                "source_url": URL,
            }
    path = tmp_path / "rows.json"
    path.write_text(
        json.dumps({"schema_version": 1, "retirements": rows, "prices": prices})
    )
    return model_data.load_overlay(path, DEFAULT)


@pytest.fixture(autouse=True)
def today(monkeypatch):
    monkeypatch.setattr(clock, "today_utc", lambda: TODAY)


def _rank(entry):
    return _RANK.get(retirements.ci_decision(entry["decision"], [entry]), 1)


def _scanned(root, names):
    """Each scanned ID's `--ci` rank."""
    source = "".join(f"model = {name!r}\n" for name in names)
    (root / "app.py").write_text(source)
    audit = audit_source(root / "app.py", today=TODAY)
    return {
        (item["line"]): _rank({**item, **item["retirement"]})
        for item in audit["references"]
    }


def _named(provider, model):
    """The `--ci` rank when a config names the provider, as `--doctor` reads it."""
    verdict = retirements.retirement_verdict(provider, model, TODAY)
    fields = retirements.output_fields(provider, model, verdict, TODAY)
    entry = {"provider": provider, "model": model, **verdict, **fields}
    return _rank(entry)


MODELS = [model for _, model in TARGETS]
SOURCES = {
    "plain": MODELS,
    "routed": [f"{provider}/{model}" for provider, model in TARGETS],
    "vertex": [f"{m}@20250514" for p, m in TARGETS if p == "anthropic"],
}


def test_the_sweep_has_its_targets():
    assert ("anthropic", "claude-opus-4-1") in TARGETS
    assert ("openai", "gpt-4o-search-preview") in TARGETS
    assert ("anthropic", "claude-sonnet-4-5") not in TABLE


@pytest.mark.parametrize("second_price", [False, True])
@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("source", SOURCES)
def test_a_default_file_never_makes_the_audit_milder(
    tmp_path, source, shape, second_price
):
    names = SOURCES[source]
    bundled = _scanned(tmp_path, names)

    with model_data.applied(_overlay(tmp_path, shape, second_price)):
        with_file = _scanned(tmp_path, names)

    milder = [
        (names[line - 1], rank, with_file.get(line))
        for line, rank in bundled.items()
        if with_file.get(line, 0) < rank
    ]
    assert not milder, milder[:8]


@pytest.mark.parametrize("shape", SHAPES)
def test_a_default_file_never_makes_a_named_model_milder(tmp_path, shape):
    bundled = {target: _named(*target) for target in TARGETS}

    with model_data.applied(_overlay(tmp_path, shape)):
        milder = [
            (target, rank, _named(*target))
            for target, rank in bundled.items()
            if _named(*target) < rank
        ]

    assert not milder, milder[:8]
