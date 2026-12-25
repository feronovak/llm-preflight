from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .approval import ledger_lock
from .private_files import write_private_text


def load_ledger(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"schema_version": 1, "probes": {}}
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise ValueError(f"invalid capability ledger: {path}")
    if not isinstance(payload.get("probes"), dict):
        raise ValueError(f"invalid capability ledger probes: {path}")  # noqa: TRY004
    return payload


def record_probe(path: Path, probe: dict[str, Any]) -> None:
    provider = str(probe.get("provider", ""))
    model = str(probe.get("model", ""))
    if not provider or not model:
        raise ValueError("probe requires provider and model")
    allowed = {
        "adapter",
        "outcome",
        "fingerprint",
        "request_options",
        "error_category",
        "observed_at",
    }
    entry = {key: value for key, value in probe.items() if key in allowed}
    entry["observed_at"] = (
        entry.get("observed_at") or datetime.now(timezone.utc).isoformat()
    )
    # Probes that share the ledger must not overwrite each other's outcomes.
    with ledger_lock(path):
        ledger = load_ledger(path)
        ledger["probes"][f"{provider}:{model}"] = entry
        _write_private_json(path, ledger)


def require_writable_ledger(path: Path) -> None:
    """Rewrite the ledger as it is: proof, before paying, that it takes outcomes."""
    with ledger_lock(path):
        _write_private_json(path, load_ledger(path))


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    write_private_text(
        path, json.dumps(payload, indent=2) + "\n", label="capability ledger"
    )
    _tighten_workspace_directory(path)


def _tighten_workspace_directory(ledger: Path) -> None:
    """Make a ``.llm-preflight`` ledger directory owner-only, even if it existed."""
    directory = ledger.absolute().parent
    if directory.name == ".llm-preflight":
        directory.chmod(0o700)


def apply_probe_evidence(
    models: list[dict[str, Any]], ledger: dict[str, Any]
) -> list[dict[str, Any]]:
    """Apply only matching local probe evidence; a changed fingerprint expires it."""
    probes = ledger.get("probes", {})
    enriched = []
    for model in models:
        copy = dict(model)
        key = f"{copy.get('provider', 'openai_compatible')}:{copy['model']}"
        probe = probes.get(key)
        fingerprint = (copy.get("capabilities") or {}).get("fingerprint")
        if (
            probe
            and probe.get("outcome") != "indeterminate"
            and (
                not probe.get("fingerprint") or probe.get("fingerprint") == fingerprint
            )
        ):
            copy["catalog_type"] = probe["outcome"]
            copy["catalog_confidence"] = "probe"
            copy["capabilities"] = {
                **(copy.get("capabilities") or {}),
                **({"adapter": probe["adapter"]} if probe.get("adapter") else {}),
            }
            copy["capability_evidence"] = [
                *(copy.get("capability_evidence") or []),
                {
                    "source": "probe",
                    "confidence": "high",
                    "observed_at": probe["observed_at"],
                },
            ]
        enriched.append(copy)
    return enriched
