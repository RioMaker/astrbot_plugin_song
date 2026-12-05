import asyncio
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from astrbot_plugin_song.settings import Settings, SettingsError, validate_patch
from astrbot_plugin_song.spontaneous import (
    BEIJING_TIME,
    MINUTES_PER_DAY,
    claim_slot,
    due_targets,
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
