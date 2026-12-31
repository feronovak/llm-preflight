import pytest

from llm_preflight.config import (
    select_test_profiles,
)
from llm_preflight.profiles import select_profiles
from llm_preflight.runner import (
    paid_run,
    profile_requests,
    run_benchmark,
)


def test_profile_requests_groups_the_cases_by_load_level():
    first, second = {"id": "a"}, {"id": "b"}

    assert profile_requests({"cases": [first, second]}, 2) == [
        (None, [first, first, second, second])
    ]
    # A load level sends at least `repetitions` requests, cycling the cases.
    assert profile_requests(
        {"cases": [first, second], "concurrency_levels": [1, 3]}, 2
    ) == [(1, [first, second]), (3, [first, second, first])]
    assert profile_requests({"cases": [first], "concurrency_levels": []}, 2) == []


def test_a_load_profile_reports_each_concurrency_level():
    config = {
        "profiles": "concurrency-health-check",
        "models": [{"provider": "mock", "model": "m", "response": "ok"}],
        "suite_repetitions": 1,
        "warmups": 0,
    }

    (profile,) = run_benchmark(config)["models"][0]["profiles"]

    levels = [entry["concurrency"] for entry in profile["by_concurrency"]]
    assert levels == select_profiles(config["profiles"])[0]["concurrency_levels"]
    assert (
        sum(entry["summary"]["requests"] for entry in profile["by_concurrency"])
        == (profile["summary"]["requests"])
    )


def test_select_test_profiles_rejects_a_custom_prompt_named_like_a_profile_alias():
    with pytest.raises(ValueError, match="collide with built-in profiles: load"):
        select_test_profiles({"prompts": [{"name": "load", "prompt": "a"}]}, "all")


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ({"repetitions": 0, "warmups": 1}, "'repetitions' is 0"),
        ({"repetitions": 0, "warmups": 0}, "'repetitions' is 0"),
        (
            {"profiles": "quick-migration-check", "suite_repetitions": 0},
            "'suite_repetitions' is 0, so quick-migration-check would",
        ),
        (
            {
                "prompts": [{"name": "mine", "prompt": "hi"}],
                "profiles": "mine",
                "suite_repetitions": 0,
            },
            "'suite_repetitions' is 0, so mine would",
        ),
        (
            {"profiles": "quick-migration-check,load", "suite_repetitions": 0},
            "'suite_repetitions' is 0, so quick-migration-check would",
        ),
    ],
)
def test_run_benchmark_refuses_a_run_with_no_measured_request(
    monkeypatch, settings, message
):
    built = []
    monkeypatch.setattr(
        "llm_preflight.runner.create_client",
        lambda *args, **kwargs: built.append(args),
    )
    config = {
        "prompt": "hi",
        "models": [{"provider": "mock", "model": "m", "response": "ok"}],
        **settings,
    }

    with pytest.raises(ValueError, match=message):
        run_benchmark(config)

    assert built == []


def test_paid_run_refuses_zero_measured_requests_before_discovery(
    tmp_path, monkeypatch
):
    discovered = []
    monkeypatch.setattr(
        "llm_preflight.runner.resolve_models",
        lambda *args, **kwargs: discovered.append(args),
    )
    config = {
        "prompt": "hi",
        "models": [],
        "discovery": [{"provider": "openai", "limit": 1}],
        "repetitions": 0,
    }

    with pytest.raises(ValueError, match="'repetitions' is 0"):
        paid_run(config, tmp_path)

    assert discovered == []
    assert list(tmp_path.iterdir()) == []


def test_load_alone_still_runs_with_zero_suite_repetitions():
    config = {
        "models": [{"provider": "mock", "model": "m", "response": "ok"}],
        "profiles": "load",
        "suite_repetitions": 0,
    }

    test = run_benchmark(config)["models"][0]["profiles"][0]

    assert [level["summary"]["requests"] for level in test["by_concurrency"]] == [
        1,
        5,
        10,
    ]


@pytest.mark.parametrize(
    "settings",
    [
        {"profiles": "quick-migration-check", "repetitions": 0},
        {"suite_repetitions": 0, "repetitions": 1},
    ],
)
def test_an_unused_zero_count_does_not_refuse_a_run(settings):
    config = {
        "prompt": "hi",
        "models": [{"provider": "mock", "model": "m", "response": "ok"}],
        **settings,
    }

    assert run_benchmark(config)["models"][0]["samples"]
