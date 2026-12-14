from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from src.config import ScheduleConfig
from src.time_utils import day_window_utc, local_date, parse_github_timestamp, resolve_target_day, to_local

MANILA = ZoneInfo("Asia/Manila")
SCHEDULE = ScheduleConfig()  # 23:30, 120 min early tolerance


def test_utc_to_manila_conversion():
    dt = parse_github_timestamp("2026-12-14T01:00:00Z")
    local = to_local(dt, MANILA)
    assert local.hour == 9 and local.date() == date(2026, 12, 14)
    assert local.utcoffset() == timedelta(hours=8)


def test_parse_github_timestamp_variants():
    a = parse_github_timestamp("2026-12-14T01:00:00Z")
    b = parse_github_timestamp("2026-12-14T09:00:00+08:00")
    assert a == b and a.tzinfo is not None
    assert parse_github_timestamp(None) is None
    assert parse_github_timestamp("") is None


def test_manila_day_window_in_utc():
    start, end = day_window_utc(date(2026, 12, 14), MANILA)
    assert start == datetime(2026, 12, 13, 16, 0, tzinfo=timezone.utc)
    assert end == datetime(2026, 12, 14, 16, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    "utc_text, expected",
    [
        ("2026-12-13T15:59:59Z", date(2026, 12, 13)),  # 23:59:59 Manila, previous day
        ("2026-12-13T16:00:00Z", date(2026, 12, 14)),  # 00:00:00 Manila, new day
        ("2026-12-14T15:59:59Z", date(2026, 12, 14)),
        ("2026-12-14T16:00:00Z", date(2026, 12, 15)),
    ],
)
def test_midnight_boundary(utc_text, expected):
    assert local_date(parse_github_timestamp(utc_text), MANILA) == expected


def test_naive_datetime_rejected():
    with pytest.raises(ValueError):
        to_local(datetime(2026, 12, 14, 12, 0), MANILA)


def test_scheduled_run_on_time_targets_today():
    t = resolve_target_day(datetime(2026, 12, 14, 15, 30, tzinfo=timezone.utc), MANILA, "schedule", SCHEDULE)
    assert t.day == date(2026, 12, 14) and not t.missed_window


def test_scheduled_run_delayed_but_before_midnight_targets_today():
    t = resolve_target_day(datetime(2026, 12, 14, 15, 58, tzinfo=timezone.utc), MANILA, "schedule", SCHEDULE)
    assert t.day == date(2026, 12, 14) and not t.missed_window


def test_scheduled_run_delayed_past_midnight_is_refused():
    # 00:45 Manila on the 15th: this was the 14th's run, 75 minutes late.
    t = resolve_target_day(datetime(2026, 12, 14, 16, 45, tzinfo=timezone.utc), MANILA, "schedule", SCHEDULE)
    assert t.missed_window
    assert t.day == date(2026, 12, 14)
    assert "75 minutes late" in t.reason


def test_scheduled_run_slightly_early_targets_today():
    t = resolve_target_day(datetime(2026, 12, 14, 14, 0, tzinfo=timezone.utc), MANILA, "schedule", SCHEDULE)
    assert t.day == date(2026, 12, 14) and not t.missed_window


def test_manual_run_after_midnight_targets_new_day():
    t = resolve_target_day(datetime(2026, 12, 14, 16, 10, tzinfo=timezone.utc), MANILA, "workflow_dispatch", SCHEDULE)
    assert t.day == date(2026, 12, 15) and not t.missed_window
