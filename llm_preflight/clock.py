"""The one place that reads the wall clock, in UTC.

Call through the module (`clock.today_utc()`), so one patch pins every reader.
"""

from __future__ import annotations

from datetime import date, datetime, timezone


def now_utc() -> datetime:
    """This moment."""
    return datetime.now(timezone.utc)


def today_utc() -> date:
    """Today's calendar date, the clock the pricing snapshot uses."""
    return now_utc().date()
