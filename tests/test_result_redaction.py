import json

import pytest

from llm_preflight.runner import (
    run_benchmark,
)

_MOCK_RUN = {
    "prompt": "Reply with ok.",
    "models": [{"provider": "mock", "model": "local", "response": "ok"}],
    "warmups": 0,
    "repetitions": 1,
}


def test_saved_result_keeps_sent_underscore_keys():
    request = {
        "system_prompt": [{"type": "text", "text": "Be brief.", "_id": "a"}],
        "provider_options": {"mock": {"response_format": {"_id": "b"}}},
    }

    result = run_benchmark({**_MOCK_RUN, "request": request})

    for saved in (result["source_config"]["request"], result["settings"]["request"]):
        assert saved["system_prompt"] == request["system_prompt"]
        assert saved["provider_options"] == request["provider_options"]


def test_saved_result_leaves_out_notes_and_runtime_values():
    noted = {
        "_note": "x",
        "retry": {"_note": "x", "max_attempts": 1},
        "provider_options": {"_note": "x", "mock": {}},
    }
    public = {"retry": {"max_attempts": 1}, "provider_options": {"mock": {}}}
    config = {
        **_MOCK_RUN,
        "_config_dir": "/workspace",
        "request": noted,
        "models": [{**_MOCK_RUN["models"][0], "_note": "x"}],
        "environments": {"tools": {"_note": "x", "request": noted}, "_note": "x"},
    }

    result = run_benchmark(config)

    assert result["settings"]["request"] == public
    assert result["source_config"] == {
        **_MOCK_RUN,
        "request": public,
        "environments": {"tools": {"request": public}},
    }


@pytest.mark.parametrize("name", ["_authorization", "_apikey", "__Authorization"])
@pytest.mark.parametrize(
    "place",
    [
        lambda sent: {"provider_options": {"mock": {"extra": sent}}},
        lambda sent: {"provider_options": {"extra": sent}},
        lambda sent: {"system_prompt": [{"type": "text", "text": "x", **sent}]},
    ],
    ids=["provider section", "without sections", "system prompt block"],
)
def test_saved_result_masks_a_credential_name_behind_underscores(name, place):
    request = place({name: "plainvalue123"})

    result = run_benchmark({**_MOCK_RUN, "request": request})

    assert "plainvalue123" not in json.dumps(result)
    assert result["settings"]["request"] == place({name: "[REDACTED]"})


@pytest.mark.parametrize("name", ["_authorization", "_apikey"])
def test_saved_result_masks_an_underscore_credential_in_a_tool_schema(name):
    value = {"type": "string", "enum": ["plainvalue123"]}
    parameters = {"type": "object", "properties": {name: value}}
    tool = {"name": "t", "description": "d", "parameters": parameters}

    result = run_benchmark({**_MOCK_RUN, "tools": [tool]})

    assert "plainvalue123" not in json.dumps(result)
    saved = result["source_config"]["tools"][0]["parameters"]["properties"]
    assert saved == {name: "[REDACTED]"}
