from llm_preflight.catalog_watch import (
    build_candidate_config,
    catalog_diff,
    snapshot_catalog,
)


def test_catalog_init_writes_a_watch_request_valid_for_mistral_large_4(
    monkeypatch, tmp_path
):
    import json
    import sys

    from llm_preflight import cli

    monkeypatch.chdir(tmp_path)
    workspace = tmp_path / "benchmarks"
    monkeypatch.setattr(
        sys,
        "argv",
        ["llm-preflight", "catalog", "init", str(workspace), "--providers", "mistral"],
    )
    cli.main()
    watch = json.loads((workspace / "watch.json").read_text())
    assert watch["request"]["provider_options"]["mistral"]["top_p"] == 1


def _model(provider, model, **extra):
    return {"provider": provider, "model": model, "name": model, **extra}


def test_catalog_diff_groups_added_removed_renamed_and_changed_entries():
    previous = snapshot_catalog(
        [
            _model("openai", "old"),
            _model("openai", "same", input_cost_per_million=1),
            _model("openai", "named", name="Old display name"),
        ]
    )
    current = snapshot_catalog(
        [
            _model("openai", "same", input_cost_per_million=2),
            _model("openai", "named", name="New display name"),
            _model("openai", "new"),
        ]
    )

    diff = catalog_diff(previous, current)

    assert [(item["provider"], item["model"]) for item in diff["added"]] == [
        ("openai", "new")
    ]
    assert [(item["provider"], item["model"]) for item in diff["removed"]] == [
        ("openai", "old")
    ]
    assert diff["renamed"] == [
        {
            "provider": "openai",
            "model": "named",
            "before": "Old display name",
            "after": "New display name",
        }
    ]
    assert diff["changed"][0]["fields"] == ["input_cost_per_million"]


def test_catalog_diff_ignores_first_time_capability_classification():
    diff = catalog_diff(
        [_model("openai", "model")],
        [
            _model(
                "openai",
                "model",
                catalog_type="text-chat",
                catalog_confidence="aggregator",
            )
        ],
    )

    assert diff["changed"] == []


def test_catalog_diff_ignores_capability_metadata_when_migrating_legacy_snapshot():
    previous = [
        _model(
            "openai",
            "model",
            input_cost_per_million=1,
            capabilities={"text_generation": "candidate"},
        )
    ]
    current = snapshot_catalog(
        [
            _model(
                "openai",
                "model",
                input_cost_per_million=2,
                capabilities={"text_generation": "ready", "adapter": "responses"},
                catalog_type="text-ready",
                catalog_confidence="official",
            )
        ]
    )

    diff = catalog_diff(previous, current)

    assert diff["changed"] == [
        {
            "provider": "openai",
            "model": "model",
            "fields": ["input_cost_per_million"],
        }
    ]


def test_candidate_config_combines_new_candidates_with_approved_models():
    config = {
        "prompt": "hello",
        "models": [{"provider": "openai", "model": "candidate"}],
        "discovery": [{"provider": "openai", "limit": 10}],
    }
    approved = {
        "models": [{"provider": "openai", "model": "incumbent"}],
    }

    candidate = build_candidate_config(
        config,
        approved,
        [{"provider": "openai", "model": "candidate"}],
    )

    assert candidate["models"] == [
        {"provider": "openai", "model": "incumbent"},
        {"provider": "openai", "model": "candidate"},
    ]
    assert candidate["discovery"] == []


def test_shipped_default_requests_pass_the_budget_check_for_mistral_large_4(
    monkeypatch,
):
    from llm_preflight.commands.common import SMOKE_REQUEST
    from llm_preflight.commands.init import _provider_starter_config
    from llm_preflight.plan import check_budget

    monkeypatch.setenv("MISTRAL_API_KEY", "test")
    starter = _provider_starter_config(
        "mistral", "mistral-large-4-0", "MISTRAL_API_KEY"
    )
    check_budget(starter)
    watch = {"prompt": "Reply with ok.", "request": dict(SMOKE_REQUEST)}
    mixed = build_candidate_config(
        watch,
        {"models": []},
        [
            {"provider": "openai", "model": "gpt-5.5"},
            {"provider": "mistral", "model": "mistral-large-4-0"},
        ],
    )
    check_budget(mixed)
