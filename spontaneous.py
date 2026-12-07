"""Schedule matching and durable claims for proactive song delivery."""

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from random import Random

MINUTES_PER_DAY = 24 * 60
BEIJING_TIME = timezone(timedelta(hours=8))


def beijing_now():
    return datetime.now(BEIJING_TIME)


def song_filter(settings):
    full = settings.spontaneous_full_enabled
    clip = settings.spontaneous_clip_enabled
    # Old imports may have no scope metadata. Keep them when both are allowed.
    scopes = {"full": full, "clip": clip, "unknown": full and clip}
    if settings.spontaneous_song_mode == "whitelist":
        allowed = set(settings.spontaneous_song_whitelist)
        return lambda song: scopes[song.scope] and song.recording_key in allowed
    if settings.spontaneous_song_mode == "blacklist":
        blocked = set(settings.spontaneous_song_blacklist)
        return lambda song: scopes[song.scope] and song.recording_key not in blocked
    return lambda song: scopes[song.scope]


def _parse_minute(clock_time):
    hour, minute = map(int, clock_time.split(":"))
    return hour * 60 + minute


@lru_cache(maxsize=1)
def _daily_schedule(day, windows, limit, targets):
    minutes = set()
    for window in windows:
        start, end = map(_parse_minute, window.split("-"))
        if start < end:
            minutes.update(range(start, end))
        else:
            minutes.update(range(start, MINUTES_PER_DAY))
            minutes.update(range(end))
    available = sorted(minutes)
    count = min(limit, len(available))
    schedule = {}
    for target in targets:
        # Keep each chat's picks stable through reloads and restarts on the same day.
        for minute in Random(f"{day}:{target}").sample(available, count):
            schedule.setdefault(minute, []).append(target)
    return schedule


def due_targets(settings, now):
    limit = settings.spontaneous_daily_limit
    windows = settings.spontaneous_windows
    if not settings.enabled or not limit or not windows:
        return ()
    targets = []
    if settings.spontaneous_group_enabled:
        targets.extend(f"GroupMessage:{qq}" for qq in settings.spontaneous_group_ids)
    if settings.spontaneous_private_enabled:
        targets.extend(f"FriendMessage:{qq}" for qq in settings.spontaneous_user_ids)
    if not targets:
        return ()
    schedule = _daily_schedule(now.date(), tuple(windows), limit, tuple(targets))
    return schedule.get(now.hour * 60 + now.minute, ())


def holiday_references(settings, now):
    if not settings.enabled or not settings.holiday_enabled:
        return ()
    day = now.date().isoformat()
    time = now.strftime("%H:%M")
    return tuple(
        dict.fromkeys(
            plan["reference"]
            for plan in settings.holiday_schedules
            if plan["time"] == time and plan["date"] in (day, day[5:])
        )
    )


def holiday_group_filter(settings):
    if settings.holiday_group_mode == "whitelist":
        allowed = set(settings.holiday_group_whitelist)
        return lambda group_id: group_id in allowed
    blocked = set(settings.holiday_group_blacklist)
    return lambda group_id: group_id not in blocked


def claim_slot(path, slot, target, limit=None):
    """Charge an attempt before dispatch so a reload cannot repeat an uncertain send."""
    day = slot.date().isoformat()
    minute = slot.hour * 60 + slot.minute
    cutoff = (slot.date() - timedelta(days=7)).isoformat()
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS attempts (
            day TEXT NOT NULL, target TEXT NOT NULL, minute INTEGER NOT NULL,
            PRIMARY KEY (day, target, minute)
        )""")
        db.execute("DELETE FROM attempts WHERE day < ?", (cutoff,))
        result = db.execute(
            """INSERT OR IGNORE INTO attempts (day, target, minute)
               SELECT ?, ?, ? WHERE ? IS NULL OR (
                   SELECT COUNT(*) FROM attempts WHERE day = ? AND target = ?
               ) < ?""",
            (day, target, minute, limit, day, target, limit),
        )
        return result.rowcount == 1
