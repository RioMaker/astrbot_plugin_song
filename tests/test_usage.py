import asyncio
import json
from datetime import datetime, timezone

import pytest
from astrbot_plugin_song.settings import Settings
from astrbot_plugin_song.usage import UsageLog

BEIJING_MIDNIGHT = datetime(2026, 12, 6, 16, tzinfo=timezone.utc).timestamp()


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


async def test_cooldown_and_limits(tmp_path):
    clock = Clock()
    log = UsageLog(tmp_path / "usage.json", clock)
    settings = Settings(
        cooldown_seconds=60, per_user_daily=2, per_group_daily=3, total_daily=4
    )
    assert (await log.reserve(settings, "u1", "g"))[1]
    refusal, _ = await log.reserve(settings, "u1", "g")
    assert "秒后" in refusal
    clock.now += 61
    assert (await log.reserve(settings, "u1", "g"))[1]
    clock.now += 61
    refusal, _ = await log.reserve(settings, "u1", "g")
    assert "2 次" in refusal
    assert (await log.reserve(settings, "u2", "g"))[1]
    refusal, _ = await log.reserve(settings, "u3", "g")
    assert "本群" in refusal
    assert (await log.reserve(settings, "u3", ""))[1]
    refusal, _ = await log.reserve(settings, "u4", "h")
    assert "额度已用完" in refusal
    clock.now += 86400
    assert (await log.reserve(settings, "u1", "g"))[1]


async def test_release_and_persistence(tmp_path):
    path = tmp_path / "usage.json"
    settings = Settings(cooldown_seconds=0, per_user_daily=1)
    log = UsageLog(path, Clock())
    _, ticket = await log.reserve(settings, "u", "g")
    assert (await log.reserve(settings, "u", "g"))[0]
    assert (await log.summary())["total_24h"] == 0
    await log.release(ticket)
    assert (await log.summary())["total_24h"] == 0
    _, ticket = await log.reserve(settings, "u", "g")
    await log.commit(ticket)
    reloaded = UsageLog(path, Clock())
    assert (await reloaded.reserve(settings, "u", "g"))[0]


async def test_zero_means_unlimited(tmp_path):
    settings = Settings(
        cooldown_seconds=0, per_user_daily=0, per_group_daily=0, total_daily=0
    )
    log = UsageLog(tmp_path / "usage.json", Clock())
    for _ in range(50):
        assert (await log.reserve(settings, "u", "g"))[1]


@pytest.mark.parametrize(
    ("caps", "requests", "scope"),
    [
        ((1, 0, 0), (("u1", "g1"), ("u1", "g2")), "你"),
        ((0, 1, 0), (("u1", "g1"), ("u2", "g1")), "本群"),
        ((0, 0, 1), (("u1", "g1"), ("u2", "")), "全局"),
    ],
)
async def test_two_tiers_reserve_each_scope_separately(tmp_path, caps, requests, scope):
    path = tmp_path / "usage.json"
    clock = Clock()
    clock.now = BEIJING_MIDNIGHT - 1
    log = UsageLog(path, clock)
    user, group, total = caps
    settings = Settings(
        full_song=True,
        cooldown_seconds=0,
        per_user_daily=user,
        per_group_daily=group,
        total_daily=total,
        sing_full_limit_reply="{scope}的整首上限为 {limit}",
        sing_clip_limit_reply="{scope}的片段上限为 {limit}",
    )
    first, other = requests
    results = await asyncio.gather(
        log.reserve(settings, *first), log.reserve(settings, *other)
    )
    full_ticket, clip_ticket = (ticket for _, ticket in results)
    assert full_ticket.full_song and not clip_ticket.full_song
    assert results[1][0] == f"{scope}的整首上限为 1"
    assert (await log.reserve(settings, *other)) == (
        f"{scope}的整首上限为 1\n{scope}的片段上限为 1",
        None,
    )
    await log.release(full_ticket)
    await log.commit(clip_ticket)
    usage = await log.summary()
    assert usage["full_24h"] == 0 and usage["clip_24h"] == 1
    _, ticket = await log.reserve(settings, *other)
    assert ticket.full_song
    await log.commit(ticket)

    log = UsageLog(path, clock)
    assert (await log.reserve(settings, *other))[1] is None
    clock.now = BEIJING_MIDNIGHT
    notice, ticket = await log.reserve(settings, *other)
    assert not notice and ticket.full_song
    assert (await log.reserve(settings, *other))[1] is None
    await log.commit(ticket)
    assert (await log.reserve(settings, *other))[1] is None
    usage = await log.summary()
    assert usage["full_today"] == 1
    assert usage["full_24h"] == usage["full_total"] == 2
    assert usage["clip_24h"] == usage["clip_total"] == 1


async def test_full_generation_across_midnight_counts_on_its_request_day(tmp_path):
    clock = Clock()
    clock.now = BEIJING_MIDNIGHT - 1
    log = UsageLog(tmp_path / "usage.json", clock)
    settings = Settings(full_song=True, cooldown_seconds=2, per_user_daily=1)
    _, yesterday = await log.reserve(settings, "u", "g", allow_clip=False)

    clock.now = BEIJING_MIDNIGHT
    notice, ticket = await log.reserve(settings, "u", "g", allow_clip=False)
    assert "秒后" in notice and ticket is None
    clock.now += 1
    notice, today = await log.reserve(settings, "u", "g", allow_clip=False)
    assert not notice and today.full_song

    await log.commit(yesterday)
    usage = await log.summary()
    assert usage["full_today"] == 0 and usage["full_total"] == 1
    await log.commit(today)
    usage = await log.summary()
    assert usage["full_today"] == 1 and usage["full_total"] == 2


async def test_old_usage_is_migrated_and_rankings_keep_totals_after_24h(tmp_path):
    clock = Clock()
    path = tmp_path / "usage.json"
    path.write_text(
        json.dumps(
            {
                "users": {"11": [clock.now], "22": [clock.now - 20, clock.now - 10]},
                "groups": {"33": [clock.now], "44": [clock.now - 20, clock.now - 10]},
                "total": [clock.now - 20, clock.now - 10, clock.now],
            }
        ),
        encoding="utf-8",
    )
    UsageLog(path, clock, legacy_full_song=True)
    log = UsageLog(path, clock)
    settings = Settings(cooldown_seconds=0)
    for _ in range(3):
        _, ticket = await log.reserve(settings, "11", "33")
        await log.commit(ticket)
    usage = await log.summary()
    assert [row["id"] for row in usage["users"]] == ["11", "22"]
    assert [row["id"] for row in usage["groups"]] == ["33", "44"]
    assert usage["full_24h"] == usage["clip_24h"] == 3
    clock.now += 86400
    usage = await log.summary()
    assert usage["total_24h"] == 0
    assert usage["full_total"] == usage["clip_total"] == 3
    assert usage["users"][0] == {
        "id": "11",
        "full_24h": 0,
        "clip_24h": 0,
        "full_total": 1,
        "clip_total": 3,
    }
