import json
import sys
from datetime import datetime, timezone

import pytest

from llm_preflight import retirement_pr
from llm_preflight.approval import (
    create_approval_receipt,
    create_standing_approval,
    load_approval_receipt,
    period_max_runs,
    reserve_and_write,
    reserve_run,
    standing_approval_sha256,
    start_ledger,
    verify_approval_receipt,
    verify_standing_approval,
    write_approval_receipt,
)

NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
PLAN = {"benchmark": "b", "possible_requests": 4, "maximum_estimated_cost_usd": 0.1}
FINGERPRINTS = {
    "contract_sha256": "c" * 64,
    "routes_sha256": "r" * 64,
    "selection_sha256": "s" * 64,
}
V1_PLAN_SHA256 = "14e582d088cd3ed97e56a7b9eb576747dc010546a7d8f53302936b64947d31b2"  # pragma: allowlist secret


def standing(**overrides):
    values = {
        "period_ceiling_usd": 1.0,
        "period_max_requests": 100,
        "note": "Reviewed.",
        "expires_at": "2027-06-01T00:00:00+00:00",
        "now": NOW,
    }
    return create_standing_approval(PLAN, FINGERPRINTS, **{**values, **overrides})


def verify(receipt, plan=PLAN, fingerprints=FINGERPRINTS, now=NOW):
    return verify_standing_approval(receipt, plan, fingerprints, now=now)


def v1_receipt():
    return create_approval_receipt(
        PLAN, note="Reviewed.", expires_at="2099-01-01T00:00:00+00:00", now=NOW
    )


def test_standing_approval_void_on_plan_contract_routes_selection_change():
    receipt = standing()
    assert verify(receipt)["state"] == "recorded"
    assert verify(receipt)["authorizes_paid_run"] is False
    for key in ("contract_sha256", "routes_sha256", "selection_sha256"):
        result = verify(receipt, fingerprints={**FINGERPRINTS, key: "0" * 64})
        assert result["state"] == "mismatch"
        assert key in result["reason"]
    assert verify(receipt, plan={**PLAN, "benchmark": "x"})["state"] == "mismatch"
    assert verify(receipt, plan={**PLAN, "possible_requests": 5})["state"] == "mismatch"
    cheaper = {**PLAN, "maximum_estimated_cost_usd": 0.05}
    assert verify(receipt, plan=cheaper)["state"] == "mismatch"
    for key, value in (("period_max_requests", 8), ("period_ceiling_usd", 9.0)):
        edited = {**receipt, "bounds": {**receipt["bounds"], key: value}}
        assert verify(edited)["state"] == "invalid"


def test_standing_approval_expiry_max_12_months():
    assert standing(expires_at="2027-11-30T12:00:00+00:00")["expires_at"]
    for late in ("2027-11-30T12:00:01+00:00", "2099-01-01T00:00:00+00:00"):
        with pytest.raises(ValueError, match="at most 12 months"):
            standing(expires_at=late)
    with pytest.raises(ValueError, match="in the future"):
        standing(expires_at="2026-11-30T12:00:00+00:00")
    with pytest.raises(ValueError, match="timezone"):
        standing(expires_at="2027-01-01T00:00:00")
    receipt = standing()
    after = datetime(2027, 6, 1, tzinfo=timezone.utc)
    assert verify(receipt, now=after)["state"] == "expired"
    stretched = {**receipt, "expires_at": "2028-06-01T00:00:00+00:00"}
    assert verify(stretched)["state"] == "invalid"
    leap = datetime(2028, 2, 29, tzinfo=timezone.utc)
    assert standing(now=leap, expires_at="2029-02-28T00:00:00+00:00")


def test_period_max_runs_from_ceiling_and_requests():
    assert period_max_runs(4, 0.1, 100, 1.0) == 10
    assert period_max_runs(4, 0.1, 20, 1.0) == 5
    assert period_max_runs(4, 0.1, 100, 0.35) == 3
    assert period_max_runs(4, 0.3, 100, 0.9) == 3
    assert standing()["bounds"] == {
        "possible_requests_per_run": 4,
        "maximum_estimated_cost_usd_per_run": 0.1,
        "period": "calendar-month-utc",
        "period_max_requests": 100,
        "period_ceiling_usd": 1.0,
        "period_max_runs": 10,
    }


def test_refuses_unbounded_or_zero_runs():
    unknown = {**PLAN, "maximum_estimated_cost_usd": None}
    with pytest.raises(ValueError, match="no maximum estimated cost"):
        create_standing_approval(
            unknown,
            FINGERPRINTS,
            period_ceiling_usd=1,
            period_max_requests=100,
            note="n",
            expires_at="2027-01-01T00:00:00+00:00",
            now=NOW,
        )
    with pytest.raises(ValueError, match="do not fit one run"):
        standing(period_ceiling_usd=0.05)
    with pytest.raises(ValueError, match="do not fit one run"):
        standing(period_max_requests=3)
    for bad in (0, -1, True, 1.5):
        with pytest.raises(ValueError, match="whole number"):
            standing(period_max_requests=bad)
    for bad in (0, -1, float("nan"), float("inf"), "x", None):
        with pytest.raises(ValueError):
            standing(period_ceiling_usd=bad)
    with pytest.raises(ValueError, match="non-empty"):
        standing(note=" ")


def spent(receipt, runs, now=NOW):
    ledger = start_ledger(standing_approval_sha256(receipt))
    for _ in range(runs):
        ledger = reserve_run(ledger, receipt, now=now)
    return ledger


def test_ledger_exhausted_refuses():
    receipt = standing(period_ceiling_usd=0.25)
    assert receipt["bounds"]["period_max_runs"] == 2
    ledger = spent(receipt, 2)
    assert ledger["months"]["2026-11"] == {
        "runs": 2,
        "requests": 8,
        "max_estimated_cost_usd": "0.2",
    }
    with pytest.raises(ValueError, match="used up"):
        reserve_run(ledger, receipt, now=NOW)
    with pytest.raises(ValueError, match="different approval"):
        reserve_run(ledger, standing(note="Another."), now=NOW)


def test_ledger_month_rollover_resets():
    receipt = standing(period_ceiling_usd=0.1)
    ledger = spent(receipt, 1)
    december = datetime(2026, 12, 1, tzinfo=timezone.utc)
    last_second = datetime(2026, 11, 30, 23, 59, 59, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match="2026-11"):
        reserve_run(ledger, receipt, now=last_second)
    rolled = reserve_run(ledger, receipt, now=december)
    assert rolled["months"]["2026-11"]["runs"] == 1
    assert rolled["months"]["2026-12"]["runs"] == 1
    assert ledger["months"].keys() == {"2026-11"}


def test_ledger_missing_fails_closed_without_start(tmp_path):
    receipt = standing()
    path = tmp_path / "canary.ledger.json"
    with pytest.raises(ValueError, match="--start-ledger"):
        reserve_and_write(path, receipt, start=False, now=NOW)
    assert not path.exists()
    reserve_and_write(path, receipt, start=True, now=NOW)
    written = json.loads(path.read_text())
    assert written["approval_sha256"] == standing_approval_sha256(receipt)
    assert written["months"]["2026-11"]["runs"] == 1
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    with pytest.raises(ValueError, match="refusing to restart"):
        reserve_and_write(path, receipt, start=True, now=NOW)
    reserve_and_write(path, receipt, start=False, now=NOW)
    assert json.loads(path.read_text())["months"]["2026-11"]["runs"] == 2
    path.write_text("[]")
    with pytest.raises(ValueError, match="not a supported"):
        reserve_and_write(path, receipt, start=False, now=NOW)
    broken = {**written, "months": {"2026-11": {"runs": "1"}}}
    path.write_text(json.dumps(broken))
    with pytest.raises(ValueError, match="malformed"):
        reserve_and_write(path, receipt, start=False, now=NOW)


def test_refused_reservation_leaves_the_ledger_file_unchanged(tmp_path):
    receipt = standing(period_ceiling_usd=0.1)
    path = tmp_path / "ledger.json"
    reserve_and_write(path, receipt, start=True, now=NOW)
    before = path.read_text()
    with pytest.raises(ValueError, match="used up"):
        reserve_and_write(path, receipt, start=False, now=NOW)
    assert path.read_text() == before


def test_v1_and_standing_receipts_not_interchangeable():
    v1 = v1_receipt()
    assert verify_approval_receipt(v1, PLAN, now=NOW)["state"] == "recorded"
    assert verify(v1)["state"] == "invalid"
    assert verify_approval_receipt(standing(), PLAN, now=NOW)["state"] == "invalid"
    for other in ({**v1, "kind": None}, {k: v for k, v in v1.items() if k != "kind"}):
        assert verify_approval_receipt(other, PLAN, now=NOW)["ok"] is False


def test_existing_v1_receipt_bytes_and_verify_unchanged(tmp_path):
    receipt = v1_receipt()
    assert receipt == {
        "schema_version": 1,
        "kind": "llm-preflight-approval-receipt",
        "created_at": "2026-11-30T12:00:00+00:00",
        "expires_at": "2099-01-01T00:00:00+00:00",
        "note": "Reviewed.",
        "plan_sha256": V1_PLAN_SHA256,
        "bounds": {"possible_requests": 4, "maximum_estimated_cost_usd": 0.1},
        "recorded_human_approval": True,
        "authorizes_paid_run": False,
    }
    path = tmp_path / "v1.json"
    write_approval_receipt(path, receipt, replace=False)
    assert path.read_text() == json.dumps(receipt, indent=2) + "\n"
    assert verify_approval_receipt(receipt, PLAN, now=NOW) == {
        "ok": True,
        "state": "recorded",
        "reason": "receipt matches the current no-spend plan and has not expired",
        "authorizes_paid_run": False,
    }
    changed = verify_approval_receipt(receipt, {**PLAN, "benchmark": "x"}, now=NOW)
    assert changed["state"] == "mismatch"


def test_ledger_refuses_negative_counts(tmp_path):
    receipt = standing(period_ceiling_usd=0.1)
    path = tmp_path / "ledger.json"
    reserve_and_write(path, receipt, start=True, now=NOW)
    ledger = json.loads(path.read_text())
    for field in ("runs", "requests"):
        entry = {"runs": 0, "requests": 0, "max_estimated_cost_usd": "0"}
        ledger["months"]["2026-11"] = {**entry, field: -50}
        path.write_text(json.dumps(ledger))
        with pytest.raises(ValueError, match="malformed"):
            reserve_and_write(path, receipt, start=False, now=NOW)


def test_standing_approval_created_in_the_future_is_invalid():
    receipt = standing()
    future = {
        **receipt,
        "created_at": "2030-01-01T00:00:00+00:00",
        "expires_at": "2030-12-01T00:00:00+00:00",
    }
    assert verify(future)["state"] == "invalid"
    assert verify(receipt)["state"] == "recorded"


def test_standing_approval_plan_date_is_utc():
    from datetime import date

    from llm_preflight.approval import standing_approval_plan_date

    receipt = {"created_at": "2026-11-30T23:30:00-02:00"}
    assert standing_approval_plan_date(receipt) == date(2026, 12, 1)
    for bad in ({}, {"created_at": "yesterday"}, {"created_at": "2026-11-30"}):
        with pytest.raises(ValueError):
            standing_approval_plan_date(bad)


def test_unrepresentable_period_bounds_are_a_value_error():
    with pytest.raises(ValueError, match="too large"):
        period_max_runs(1, 0.0001, 10**9, 1e300)
    huge = standing()
    huge["bounds"] = {**huge["bounds"], "period_ceiling_usd": 1e300}
    assert verify(huge)["state"] == "invalid"


def test_replace_hint_names_the_flag_of_the_command(tmp_path):
    path = tmp_path / "a.json"
    receipt = standing()
    write_approval_receipt(path, receipt, replace=False, replace_flag="--replace")
    with pytest.raises(ValueError, match="use --replace$"):
        write_approval_receipt(path, receipt, replace=False, replace_flag="--replace")
    with pytest.raises(ValueError, match="use --replace-approval-receipt$"):
        write_approval_receipt(path, receipt, replace=False)


def test_concurrent_reservations_cannot_both_take_the_last_slot(tmp_path):
    import threading

    receipt = standing()
    path = tmp_path / "ledger.json"
    reserve_and_write(path, receipt, start=True, now=NOW)
    total = receipt["bounds"]["period_max_runs"]
    outcomes = []

    def take():
        try:
            reserve_and_write(path, receipt, start=False, now=NOW)
            outcomes.append("ok")
        except ValueError:
            outcomes.append("refused")

    threads = [threading.Thread(target=take) for _ in range(total + 4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert outcomes.count("ok") == total - 1
    assert json.loads(path.read_text())["months"]["2026-11"]["runs"] == total


def test_verify_accepts_expiry_exactly_12_months_after_creation_and_refuses_later():
    exact = standing(expires_at="2027-11-30T12:00:00+00:00")
    one_second_later = {**exact, "expires_at": "2027-11-30T12:00:01+00:00"}

    assert verify(exact)["state"] == "recorded"
    result = verify(one_second_later)
    assert result["state"] == "invalid"
    assert result["reason"] == "standing approval is malformed"


def test_ledger_lock_refuses_without_fcntl(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "fcntl", None)
    path = tmp_path / "ledgers" / "canary.ledger.json"

    with pytest.raises(ValueError, match="Linux or macOS"):
        reserve_and_write(path, standing(), start=True, now=NOW)

    assert not path.parent.exists()


EDGE_TIMESTAMPS = ["9999-12-31T23:59:59-01:00", "0001-01-01T00:00:00+01:00"]


@pytest.mark.parametrize("value", EDGE_TIMESTAMPS)
def test_verify_approval_receipt_reads_an_unconvertible_expiry_as_invalid(value):
    receipt = {**v1_receipt(), "expires_at": value}

    assert verify_approval_receipt(receipt, PLAN, now=NOW)["state"] == "invalid"


@pytest.mark.parametrize("field", ["expires_at", "created_at"])
@pytest.mark.parametrize("value", EDGE_TIMESTAMPS)
def test_verify_standing_approval_reads_an_unconvertible_timestamp_as_invalid(
    field, value
):
    receipt = {**standing(), field: value}

    assert verify(receipt)["state"] == "invalid"


@pytest.mark.parametrize("value", EDGE_TIMESTAMPS)
def test_create_approval_refuses_an_unconvertible_expiry(value):
    with pytest.raises(ValueError, match="outside the supported date range"):
        create_approval_receipt(PLAN, note="Reviewed.", expires_at=value, now=NOW)
    with pytest.raises(ValueError, match="outside the supported date range"):
        standing(expires_at=value)


def test_a_symlinked_approval_receipt_is_not_read(tmp_path):
    real = tmp_path / "real.json"
    real.write_text("{}")
    link = tmp_path / "receipt.json"
    link.symlink_to(real)

    with pytest.raises(ValueError, match="must not be a symbolic link"):
        load_approval_receipt(link)


@pytest.mark.parametrize(
    ("linked", "message"),
    [
        ("ledger.json", "ledger path must not be a symbolic link"),
        (".ledger.json.lock", "ledger lock path must not be a symbolic link"),
    ],
)
def test_a_symlinked_ledger_or_lock_stops_the_reservation(tmp_path, linked, message):
    outside = tmp_path / "outside"
    (tmp_path / linked).symlink_to(outside)

    with pytest.raises(ValueError, match=message):
        reserve_and_write(tmp_path / "ledger.json", standing(), start=True)

    assert not outside.exists()
    if linked == "ledger.json":
        assert not (tmp_path / ".ledger.json.lock").exists()


def test_a_plan_with_a_nan_maximum_cost_is_never_approved():
    plan = {**PLAN, "maximum_estimated_cost_usd": float("nan")}
    # The line the plan itself prints, so only the cost bound can refuse it.
    line = retirement_pr._approval_line(plan)

    outcome = retirement_pr.check_approval(
        line.replace("max-usd=NaN", "max-usd=1000000"),
        "maintainer",
        "https://example.test/c/1",
        plan,
    )

    assert outcome == {
        "state": "refused",
        "reason": "the approved bounds do not cover the plan",
    }
