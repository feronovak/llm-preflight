"""Values several modules share. Imports nothing from the package."""

from __future__ import annotations

from pathlib import Path

STOP_ON_MODES = ("api-error", "test-fail", "any-fail")
DEFAULT_OVERLAY = Path(".llm-preflight") / "models.json"
RESULTS = ("still_breaks", "needs_review", "swap_only", "ok")

# What a verdict makes a command exit with; a pass is 0.
EXIT_CODES = {"fail": 1, "inconclusive": 3}
