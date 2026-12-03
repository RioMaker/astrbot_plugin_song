from astrbot_plugin_song.settings import Settings
from astrbot_plugin_song.usage import UsageLog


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
    assert (await log.consume(settings, "u1", "g"))[0] is None
    refusal, _ = await log.consume(settings, "u1", "g")
    assert "秒后" in refusal
    clock.now += 61
    assert (await log.consume(settings, "u1", "g"))[0] is None
    clock.now += 61
    refusal, _ = await log.consume(settings, "u1", "g")
    assert "2 首" in refusal
    assert (await log.consume(settings, "u2", "g"))[0] is None
    refusal, _ = await log.consume(settings, "u3", "g")
    assert "本群" in refusal
    assert (await log.consume(settings, "u3", ""))[0] is None
    refusal, _ = await log.consume(settings, "u4", "h")
    assert "额度已用完" in refusal
    clock.now += 86400
    assert (await log.consume(settings, "u1", "g"))[0] is None


async def test_release_and_persistence(tmp_path):
    path = tmp_path / "usage.json"
    settings = Settings(cooldown_seconds=0, per_user_daily=1)
    log = UsageLog(path, Clock())
    _, ticket = await log.consume(settings, "u", "g")
    assert (await log.consume(settings, "u", "g"))[0]
    await log.release("u", "g", ticket)
    assert (await log.summary())["total_24h"] == 0
    await log.consume(settings, "u", "g")
    reloaded = UsageLog(path, Clock())
    assert (await reloaded.consume(settings, "u", "g"))[0]


async def test_zero_means_unlimited(tmp_path):
    settings = Settings(
        cooldown_seconds=0, per_user_daily=0, per_group_daily=0, total_daily=0
    )
    log = UsageLog(tmp_path / "usage.json", Clock())
    for _ in range(50):
        assert (await log.consume(settings, "u", "g"))[0] is None
