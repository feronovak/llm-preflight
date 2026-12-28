"""Values several modules share. Imports nothing from the package."""

from __future__ import annotations

from pathlib import Path

STOP_ON_MODES = ("api-error", "test-fail", "any-fail")
DEFAULT_OVERLAY = Path(".llm-preflight") / "models.json"
RESULTS = ("still_breaks", "needs_review", "swap_only", "ok")

# What a verdict makes a command exit with; a pass is 0.
EXIT_CODES = {"fail": 1, "inconclusive": 3}

# The longest retry wait, about 285 years. A sleep refuses a longer one than
# the clock can hold once the machine's uptime is added.
LONGEST_WAIT_SECONDS = 9_000_000_000
