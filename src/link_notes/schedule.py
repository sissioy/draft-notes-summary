from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class Period:
    id: str
    frequency: str
    cutoff: datetime


def due_period(now: datetime, frequency: str, timezone: str = "Asia/Shanghai") -> Period | None:
    local = now.astimezone(ZoneInfo(timezone))
    if frequency == "weekly":
        days_since_friday = (local.weekday() - 4) % 7
        cutoff = local.replace(hour=20, minute=0, second=0, microsecond=0) - timedelta(days=days_since_friday)
        if cutoff > local:
            cutoff -= timedelta(days=7)
        year, week, _ = cutoff.isocalendar()
        return Period(f"{year}-W{week:02d}", frequency, cutoff)
    if frequency == "monthly":
        last_day = calendar.monthrange(local.year, local.month)[1]
        cutoff = local.replace(day=last_day, hour=20, minute=0, second=0, microsecond=0)
        if cutoff > local:
            month = local.month - 1 or 12
            year = local.year - 1 if local.month == 1 else local.year
            cutoff = cutoff.replace(year=year, month=month, day=calendar.monthrange(year, month)[1])
        return Period(f"{cutoff.year}-{cutoff.month:02d}", frequency, cutoff)
    raise ValueError(f"invalid frequency: {frequency}")
