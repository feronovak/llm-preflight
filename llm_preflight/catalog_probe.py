from __future__ import annotations

import sys
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

from . import runner
from .capability_ledger import record_probe, require_writable_ledger
from .redaction import redact_secrets

_REQUEST = {"max_output_tokens": 32, "retry": {"max_attempts": 1}}


def probe_models(
    models: list[dict[str, Any]],
    ledger_path: Path,
    output_dir: Path,
    limits: dict[str, Any],
    report: Callable[[dict[str, Any]], None],
) -> None:
    """One minimal paid request per model, within `limits`.

    Only safe evidence goes to the ledger, as each reply arrives.
    """
    config = {
        **limits,
        "name": "catalog-probe",
        "prompt": "Reply with OK.",
        "models": models,
        "repetitions": 1,
        "warmups": 0,
        "timeout_seconds": 30,
        "request": _REQUEST,
    }

    failed: list[Exception] = []

    def record(
        model: dict[str, Any], _case: str, _evaluator: Any, sample: dict[str, Any]
    ) -> None:
        probe = _probe_entry(model, sample)
        try:
            record_probe(ledger_path, probe)
        except (OSError, ValueError) as exc:
            # Raising here would drop the paid reply from the saved result.
            failed.append(exc)
            print(f"warning: {redact_secrets(str(exc))}", file=sys.stderr)
        report(probe)

    _result, saved = runner.paid_run(
        config,
        output_dir,
        # The probe asks whether the model answers text, and 32 tokens can run out.
        accept_length_stop=True,
        observe_sample=record,
        before_requests=partial(require_writable_ledger, ledger_path),
    )
    if failed:
        raise ValueError(
            f"could not update the ledger: {failed[0]}; the replies are in {saved}"
        )


def _probe_entry(model: dict[str, Any], sample: dict[str, Any]) -> dict[str, Any]:
    error_category = None
    outcome = "text-ready"
    if not sample["ok"]:
        raw_category = sample.get("failure_category")
        error_category = str(raw_category) if raw_category else None
        outcome = {
            "not_found": "unavailable",
            "unsupported_parameter": "text-special",
        }.get(error_category or "", "indeterminate")
    return {
        "provider": model.get("provider", "openai_compatible"),
        "model": model["model"],
        "adapter": (model.get("capabilities") or {}).get("adapter"),
        "outcome": outcome,
        "fingerprint": (model.get("capabilities") or {}).get("fingerprint"),
        "request_options": {"max_output_tokens": 32},
        "error_category": error_category,
        # Shown to the user; the ledger does not keep it.
        "error": sample.get("error") if outcome == "indeterminate" else None,
    }
