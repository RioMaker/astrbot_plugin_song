import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from astrbot_plugin_song.settings import Settings, SettingsError, validate_patch
from astrbot_plugin_song.spontaneous import (
    BEIJING_TIME,
    MINUTES_PER_DAY,
    claim_slot,
    due_targets,
    holiday_references,
)

MIDNIGHT = datetime(2026, 12, 4, tzinfo=BEIJING_TIME)
GROUP = "GroupMessage:42"
PRIVATE = "FriendMessage:42"


@pytest.mark.parametrize(
    "changes",
    [
        {"spontaneous_windows": "09:00-12:00"},
        {"spontaneous_windows": ["24:00-01:00"]},
        {"spontaneous_windows": ["18:00-24:01"]},
        {"spontaneous_windows": ["00:00-00:00"]},
        {"spontaneous_daily_limit": -1},
        {"spontaneous_daily_limit": 1441},
        {"spontaneous_daily_limit": True},
        {"spontaneous_group_enabled": 1},
        {"spontaneous_user_ids": [True]},
        {"spontaneous_group_ids": ["000"]},
        {"spontaneous_full_enabled": 1},
        {"spontaneous_clip_enabled": "false"},
        {"spontaneous_song_mode": "unknown"},
        {"spontaneous_song_mode": []},
        {"spontaneous_song_whitelist": "netease:123"},
        {"spontaneous_song_whitelist": [" "]},
        {"spontaneous_song_blacklist": [123]},
    ],
)
def test_spontaneous_rejects_invalid_settings(changes):
    with pytest.raises(SettingsError):
        validate_patch(changes)


def test_windows_merge_and_split_across_midnight():
    settings = Settings.read(
        {
            "spontaneous_group_enabled": True,
            "spontaneous_group_ids": ["42"],
            "spontaneous_daily_limit": 20,
            "spontaneous_windows": ["09:00-09:03", "09:02-09:04", "23:59-00:02"],
        }
    )
    scheduled = [
        minute
        for minute in range(MINUTES_PER_DAY)
        if due_targets(settings, MIDNIGHT + timedelta(minutes=minute))
    ]
    assert scheduled == [0, 1, 540, 541, 542, 543, 1439]


def test_daily_random_slots_respect_switches_and_limits():
    settings = Settings.read(
        {
            "allowed_group_ids": ["43"],
            "spontaneous_group_ids": ["42"],
            "spontaneous_user_ids": ["42"],
            "spontaneous_windows": ["00:00-24:00"],
            "spontaneous_daily_limit": 3,
        }
    )
    assert not due_targets(settings, MIDNIGHT)
    settings = replace(settings, spontaneous_group_enabled=True)
    slots = [MIDNIGHT + timedelta(minutes=minute) for minute in range(MINUTES_PER_DAY)]
    groups = [slot for slot in slots if GROUP in due_targets(settings, slot)]
    assert len(groups) == 3
    assert all(PRIVATE not in due_targets(settings, slot) for slot in slots)
    settings = replace(settings, spontaneous_private_enabled=True)
    assert [slot for slot in slots if GROUP in due_targets(settings, slot)] == groups
    assert sum(PRIVATE in due_targets(settings, slot) for slot in slots) == 3
    for paused in (
        replace(settings, enabled=False),
        replace(settings, spontaneous_windows=[]),
        replace(settings, spontaneous_daily_limit=0),
    ):
        assert all(not due_targets(paused, slot) for slot in groups)


async def test_claim_is_atomic_and_daily_limit_survives_rescheduling(tmp_path):
    db = tmp_path / "state.sqlite3"
    claims = await asyncio.gather(
        *(asyncio.to_thread(claim_slot, db, MIDNIGHT, GROUP, 2) for _ in range(4))
    )
    assert sum(claims) == 1
    later = MIDNIGHT + timedelta(minutes=1)
    assert not claim_slot(db, later, GROUP, 1)
    assert claim_slot(db, later, GROUP, 2)
    assert not claim_slot(db, later + timedelta(minutes=1), GROUP, 2)
    assert claim_slot(db, later, PRIVATE, 1)
    assert claim_slot(db, MIDNIGHT + timedelta(days=1), GROUP, 1)


@pytest.mark.parametrize(
    "change",
    [
        {"date": "2026-02-29"},
        {"date": "12-32"},
        {"date": "1224"},
        {"time": "24:00"},
        {"reference": "#12"},
        {"reference": "../song.mp3"},
        {"zone": "UTC"},
    ],
)
def test_holiday_rejects_invalid_plan(change):
    plan = {"date": "12-24", "time": "00:00", "reference": "#0123456789abcdef"}
    with pytest.raises(SettingsError):
        validate_patch({"holiday_schedules": [{**plan, **change}]})


def test_holiday_matches_calendar_date_and_time_in_beijing():
    first, second = "#0123456789abcdef", "#fedcba9876543210"
    annual = {"date": " 12-25 ", "time": "00:00", "reference": first}
    settings = Settings.read(
        {
            "holiday_enabled": True,
            "holiday_schedules": [
                annual,
                annual,
                {**annual, "date": "2026-12-25"},
                {**annual, "date": "2026-12-25", "reference": second},
                {**annual, "date": "02-29"},
            ],
        }
    )
    assert len(settings.holiday_schedules) == 4
    midnight = datetime(2026, 12, 24, 16, tzinfo=timezone.utc).astimezone(BEIJING_TIME)
    assert holiday_references(settings, midnight - timedelta(minutes=1)) == ()
    assert holiday_references(settings, midnight) == (first, second)
    assert holiday_references(settings, midnight.replace(year=2027)) == (first,)
    leap_day = datetime(2028, 2, 29, tzinfo=BEIJING_TIME)
    assert holiday_references(settings, leap_day) == (first,)
    assert holiday_references(replace(settings, enabled=False), midnight) == ()


async def test_holiday_claim_is_per_group_version_and_minute(tmp_path):
    db = tmp_path / "state.sqlite3"
    target = "holiday:42:#0123456789abcdef"
    claims = await asyncio.gather(
        *(asyncio.to_thread(claim_slot, db, MIDNIGHT, target) for _ in range(4))
    )
    assert sum(claims) == 1
    assert claim_slot(db, MIDNIGHT, "holiday:42:#fedcba9876543210")
    assert claim_slot(db, MIDNIGHT, "holiday:43:#0123456789abcdef")
    assert claim_slot(db, MIDNIGHT, GROUP, 1)
    assert claim_slot(db, MIDNIGHT + timedelta(minutes=1), target)
