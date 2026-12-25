import stat
import threading
from pathlib import Path

import pytest

from llm_preflight import capability_ledger
from llm_preflight.capability_ledger import (
    apply_probe_evidence,
    load_ledger,
    record_probe,
)


def test_probe_ledger_records_account_specific_evidence(tmp_path):
    path = tmp_path / "capabilities.json"

    record_probe(
        path,
        {
            "provider": "openai",
            "model": "gpt-test",
            "adapter": "openai_responses",
            "outcome": "text-ready",
            "fingerprint": "version-1",
            "request_options": {"max_output_tokens": 32},
        },
    )

    ledger = load_ledger(path)

    assert ledger["schema_version"] == 1
    assert ledger["probes"]["openai:gpt-test"]["outcome"] == "text-ready"
    assert ledger["probes"]["openai:gpt-test"]["request_options"] == {
        "max_output_tokens": 32
    }
    assert path.stat().st_mode & 0o077 == 0


def test_load_ledger_rejects_an_unsupported_schema_version(tmp_path):
    path = tmp_path / "capabilities.json"
    path.write_text('{"schema_version": 2, "probes": {}}')

    with pytest.raises(ValueError, match="invalid capability ledger"):
        load_ledger(path)


def test_load_ledger_rejects_a_non_dict_probes_field(tmp_path):
    path = tmp_path / "capabilities.json"
    path.write_text('{"schema_version": 1, "probes": []}')

    with pytest.raises(ValueError, match="invalid capability ledger probes"):
        load_ledger(path)


def test_record_probe_requires_provider_and_model(tmp_path):
    path = tmp_path / "capabilities.json"

    with pytest.raises(ValueError, match="requires provider and model"):
        record_probe(path, {"provider": "openai"})


def test_record_probe_cleans_up_the_temp_file_when_the_payload_cannot_be_written(
    tmp_path,
):
    path = tmp_path / "capabilities.json"

    with pytest.raises(TypeError):
        record_probe(
            path,
            {
                "provider": "openai",
                "model": "gpt-test",
                "outcome": "text-ready",
                # A set is not JSON-serializable, forcing json.dump to fail mid-write.
                "request_options": {"bad", "value"},
            },
        )

    assert not any(tmp_path.glob(".*capabilities.json.*.tmp"))
    assert not path.exists()


def test_apply_probe_evidence_enriches_a_matching_probe(tmp_path):
    path = tmp_path / "capabilities.json"
    record_probe(
        path,
        {
            "provider": "openai",
            "model": "gpt-test",
            "adapter": "openai_responses",
            "outcome": "text-ready",
            "fingerprint": "version-1",
        },
    )

    models = apply_probe_evidence(
        [
            {
                "provider": "openai",
                "model": "gpt-test",
                "catalog_type": "text-candidate",
                "capabilities": {"fingerprint": "version-1"},
            }
        ],
        load_ledger(path),
    )

    model = models[0]
    assert model["catalog_type"] == "text-ready"
    assert model["catalog_confidence"] == "probe"
    assert model["capabilities"]["adapter"] == "openai_responses"
    assert model["capability_evidence"][0]["source"] == "probe"


def test_transient_probe_outcome_does_not_hide_a_model_from_retry(tmp_path):
    path = tmp_path / "capabilities.json"
    record_probe(
        path,
        {
            "provider": "openai",
            "model": "gpt-test",
            "outcome": "indeterminate",
            "error_category": "timeout",
        },
    )

    models = apply_probe_evidence(
        [{"provider": "openai", "model": "gpt-test", "catalog_type": "text-candidate"}],
        load_ledger(path),
    )

    assert models[0]["catalog_type"] == "text-candidate"


def _probe():
    return {"provider": "openai", "model": "gpt-test", "outcome": "text-ready"}


def _existing_directory(path):
    path.mkdir()
    path.chmod(0o755)
    return path


def test_record_probe_tightens_an_existing_llm_preflight_directory(tmp_path):
    directory = _existing_directory(tmp_path / ".llm-preflight")

    record_probe(directory / "capabilities.json", _probe())

    assert stat.S_IMODE(directory.stat().st_mode) == 0o700


def test_record_probe_tightens_llm_preflight_when_the_ledger_path_is_bare(
    tmp_path, monkeypatch
):
    directory = _existing_directory(tmp_path / ".llm-preflight")
    monkeypatch.chdir(directory)

    record_probe(Path("capabilities.json"), _probe())

    assert stat.S_IMODE(directory.stat().st_mode) == 0o700


def test_record_probe_keeps_the_mode_of_another_existing_ledger_parent(tmp_path):
    directory = _existing_directory(tmp_path / "evidence")

    record_probe(directory / "capabilities.json", _probe())

    assert stat.S_IMODE(directory.stat().st_mode) == 0o755


def test_record_probe_tightens_nothing_when_the_ledger_is_a_symbolic_link(tmp_path):
    directory = _existing_directory(tmp_path / ".llm-preflight")
    (directory / "capabilities.json").symlink_to(tmp_path / "target.json")

    with pytest.raises(ValueError, match="must not be a symbolic link"):
        record_probe(directory / "capabilities.json", _probe())

    assert stat.S_IMODE(directory.stat().st_mode) == 0o755


def test_a_probe_expires_when_the_provider_fingerprint_changes():
    ledger = {
        "probes": {
            "openai:gpt-test": {
                "outcome": "text-ready",
                "fingerprint": "version-1",
                "observed_at": "2026-10-01T00:00:00+00:00",
            }
        }
    }
    model = {
        "provider": "openai",
        "model": "gpt-test",
        "catalog_type": "text-candidate",
        "capabilities": {"fingerprint": "version-2"},
    }

    [enriched] = apply_probe_evidence([model], ledger)

    assert enriched["catalog_type"] == "text-candidate"
    assert "catalog_confidence" not in enriched


def test_two_probes_sharing_a_ledger_keep_every_outcome(monkeypatch, tmp_path):
    ledger = tmp_path / "capabilities.json"

    def record(model):
        capability_ledger.record_probe(
            ledger, {"provider": "openai", "model": model, "outcome": "text-ready"}
        )

    real = capability_ledger.load_ledger
    second = threading.Thread(target=record, args=("two",))

    def load(path):
        loaded = real(path)
        if not second.ident:  # the first probe has read, and not yet written
            second.start()
            second.join(0.5)
        return loaded

    monkeypatch.setattr(capability_ledger, "load_ledger", load)

    record("one")
    second.join(5)

    assert set(real(ledger)["probes"]) == {"openai:one", "openai:two"}
