"""Measured requests shared by cost planning and execution."""

from __future__ import annotations

from typing import Any

from .config import run_repetitions


def profile_requests(
    profile: dict[str, Any], repetitions: int
) -> list[tuple[int | None, list[dict[str, Any]]]]:
    """The cases one test sends, in order, as `(load level, cases)` groups.

    A test without load levels is one group whose level is None.
    """
    cases = profile["cases"]
    if "concurrency_levels" not in profile:
        return [(None, [case for case in cases for _ in range(repetitions)])]
    return [
        (level, [cases[index % len(cases)] for index in range(max(repetitions, level))])
        for level in profile["concurrency_levels"]
    ]


def profile_request_breakdown(
    profiles: list[dict[str, Any]], repetitions: int
) -> list[dict[str, Any]]:
    breakdown = []
    for profile in profiles:
        groups = profile_requests(profile, repetitions)
        if "concurrency_levels" in profile:
            details = "load levels: " + ", ".join(
                f"c{level}={len(cases)}" for level, cases in groups
            )
        else:
            details = f"{len(profile['cases'])} cases x {repetitions} repetitions"
        breakdown.append(
            {
                "name": profile["name"],
                "requests_per_model": sum(len(cases) for _, cases in groups),
                "details": details,
            }
        )
    return breakdown


def require_measured_requests(
    config: dict[str, Any], profiles: list[dict[str, Any]]
) -> None:
    """Refuse a run in which a prompt or test would get no measured request."""
    if run_repetitions(config, profiles):
        return
    if not profiles:
        setting, unmeasured = "repetitions", "the prompt"
    else:
        setting = "suite_repetitions"
        unmeasured = ", ".join(
            profile["name"]
            for profile in profiles
            if not any(cases for _, cases in profile_requests(profile, 0))
        )
        if not unmeasured:
            return
    raise ValueError(
        f"'{setting}' is 0, so {unmeasured} would get no measured request; "
        "set it to 1 or more"
    )
