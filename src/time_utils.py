"""Timezone and calendar-day helpers.

All comparisons are done on timezone-aware UTC datetimes. A "day" is the
calendar day in the configured timezone (Asia/Manila by default), expressed
as a half-open UTC window ``[start, end)``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional, Tuple
from zoneinfo import ZoneInfo

from .config import ScheduleConfig


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def ensure_aware_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        raise ValueError("naive datetime; a timezone is required")
    return dt.astimezone(timezone.utc)


def parse_github_timestamp(value: Optional[str]) -> Optional[datetime]:
    """Parse an ISO-8601 timestamp from the GitHub API into aware UTC."""
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:  # GitHub always sends UTC; be defensive.
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def to_local(dt: datetime, tz: ZoneInfo) -> datetime:
    return ensure_aware_utc(dt).astimezone(tz)


def local_date(dt: datetime, tz: ZoneInfo) -> date:
    return to_local(dt, tz).date()


def day_window_utc(day: date, tz: ZoneInfo) -> Tuple[datetime, datetime]:
    """UTC ``[start, end)`` of the calendar ``day`` in ``tz``."""
    start_local = datetime.combine(day, time.min, tzinfo=tz)
    end_local = datetime.combine(day + timedelta(days=1), time.min, tzinfo=tz)
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


@dataclass(frozen=True)
class TargetDay:
    day: date
    missed_window: bool = False
    reason: str = ""


def resolve_target_day(now: datetime, tz: ZoneInfo, trigger: str, schedule: ScheduleConfig) -> TargetDay:
    """Decide which calendar day this run is responsible for.

    Manual and local runs always act on *today* (local time).

    Scheduled runs are expected at ``schedule.hour:minute``. GitHub may start
    scheduled workflows late; if the delay pushes the run past local midnight
    the run belongs to *yesterday*, whose window has closed. Such a run is
    reported as ``missed_window`` so the caller stops safely instead of
    creating a backdated or wrong-day commit.
    """
    local_now = to_local(now, tz)
    today = local_now.date()
    if trigger != "schedule":
        return TargetDay(today)

    slot_today = datetime.combine(today, time(schedule.hour, schedule.minute), tzinfo=tz)
    earliest_accepted = slot_today - timedelta(minutes=schedule.early_tolerance_minutes)
    if local_now >= earliest_accepted:
        return TargetDay(today)

    yesterday = today - timedelta(days=1)
    slot_yesterday = slot_today - timedelta(days=1)
    delay = local_now - slot_yesterday
    return TargetDay(
        yesterday,
        missed_window=True,
        reason=(
            f"Scheduled run for {yesterday.isoformat()} started {int(delay.total_seconds() // 60)} "
            f"minutes late, after local midnight. GitStreak never backdates commits, so "
            f"{yesterday.isoformat()} was not processed."
        ),
    )
