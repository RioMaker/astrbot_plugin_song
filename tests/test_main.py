import asyncio
import base64
import json

from conftest import TOKEN, Event, File, Plain, Record


async def collect(generator):
    return [item async for item in generator]


async def drain(instance):
    await asyncio.gather(*list(instance._tasks))


async def test_unlisted_group_is_silently_ignored(plugin):
    event = Event("/点歌 晴天", group="999")
    assert await collect(plugin.instance.command_sing(event)) == []
    result = await plugin.instance.sing_song_tool(event, "晴天")
    assert result == plugin.main.DENIED_TOOL
    assert plugin.fake.calls == []


async def test_empty_whitelist_denies_everything(plugin):
    plugin.config["allowed_group_ids"] = []
    for group in ("123", ""):
        event = Event("/音色", group=group)
        assert await collect(plugin.instance.command_voices(event)) == []


async def test_private_chat_needs_switch(plugin):
    event = Event("/点歌帮助", group="")
    assert await collect(plugin.instance.command_help(event)) == []
    plugin.config["allow_private"] = True
    assert await collect(plugin.instance.command_help(event)) == [plugin.main.USAGE]


async def test_listed_group_sings_and_sends_audio(plugin):
    event = Event("/点歌 晴天 小雪 伴奏-6")
    replies = await collect(plugin.instance.command_sing(event))
    assert "小雪" in replies[0] and "晴天" in replies[0]
    await drain(plugin.instance)
    assert plugin.fake.calls == [("晴天", "xue", {"instrumental_volume": -6})]
    assert isinstance(event.sent[0], Plain) and "《晴天》" in event.sent[0].text
    assert isinstance(event.sent[1], Record)


async def test_audio_falls_back_to_file(plugin):
    event = Event("/点歌 晴天")
    event.fail_record = True
    await collect(plugin.instance.command_sing(event))
    await drain(plugin.instance)
    assert isinstance(event.sent[-1], File)


async def test_failure_refunds_usage(plugin):
    plugin.config["per_user_daily"] = 1
    plugin.fake.failure = plugin.singer.SingError("模型坏了")
    event = Event("/点歌 晴天")
    await collect(plugin.instance.command_sing(event))
    await drain(plugin.instance)
    assert "模型坏了" in event.sent[-1].text
    assert (await plugin.instance.usage.summary())["total_24h"] == 0


async def test_tool_checks_voice_and_starts(plugin):
    event = Event()
    assert "没有名为" in await plugin.instance.sing_song_tool(event, "晴天", "ghost")
    result = await plugin.instance.sing_song_tool(event, "晴天", instrumental_volume=0)
    assert "已开始生成" in result
    await drain(plugin.instance)
    assert plugin.fake.calls[-1][2] == {"instrumental_volume": 0}


async def test_burst_is_limited_at_submit(plugin):
    plugin.config["max_concurrent"] = 1
    events = [Event("/点歌 晴天", sender=str(i)) for i in range(3)]
    replies = [await collect(plugin.instance.command_sing(e)) for e in events]
    assert "收到" in replies[0][0]
    assert all("太多了" in r[0] for r in replies[1:])
    await drain(plugin.instance)
    assert len(plugin.fake.calls) == 1
    assert plugin.instance._queued == 0


async def test_odd_gain_values_do_not_crash(plugin):
    event = Event()
    for value in (float("inf"), float("nan"), "x", True):
        assert "已开始" in await plugin.instance.sing_song_tool(
            event, "晴天", instrumental_volume=value
        )
        await drain(plugin.instance)
    seen = []

    async def candidates(query, limit):
        seen.append(limit)
        return []

    plugin.instance.singer.candidates = candidates
    await plugin.instance.confirm_song_tool(event, "晴天", float("inf"))
    assert seen == [3]
    song, _, mix = plugin.main.parse_request(
        plugin.instance.settings(), "晴天 伴奏-" + "9" * 5000
    )
    assert mix == {} and song.startswith("晴天 伴奏")
    assert "太长" in await plugin.instance.sing_song_tool(event, "晴" * 81)


def test_parse_request(plugin):
    settings = plugin.instance.settings()
    parse = plugin.main.parse_request
    song, voice, mix = parse(settings, "晴天 周杰伦")
    assert song == "晴天 周杰伦" and voice.name == "xue" and mix == {}
    song, voice, mix = parse(settings, "晴天 xue 带伴奏")
    assert song == "晴天" and mix == {"instrumental_volume": 0}
    _, _, mix = parse(settings, "晴天 伴奏+99")
    assert mix == {"instrumental_volume": 12}


async def test_page_requires_login(plugin):
    plugin.request.username = ""
    assert (await plugin.route("state")())["status"] == 401


async def test_state_hides_token(plugin):
    state = await plugin.route("state")()
    assert "replicate_api_token" not in state["settings"]
    assert TOKEN not in json.dumps(state, ensure_ascii=False)
    assert state["settings"]["key_configured"] is True


async def test_save_round_trip_and_stale_revision(plugin):
    state = await plugin.route("state")()
    changes = {
        "allowed_group_ids": ["123", 456],
        "clip_duration": 30,
        "replicate_api_token": "",
    }
    plugin.request.payload = {"revision": state["revision"], "changes": changes}
    saved = await plugin.route("settings/save")()
    assert saved["settings"]["allowed_group_ids"] == ["123", "456"]
    assert plugin.config.saved["replicate_api_token"] == TOKEN
    plugin.request.payload = {
        "revision": state["revision"],
        "changes": {"clip_duration": 40},
    }
    assert (await plugin.route("settings/save")())["status"] == 409


async def test_save_rejects_bad_input_and_clears_token(plugin):
    state = await plugin.route("state")()
    plugin.request.payload = {
        "revision": state["revision"],
        "changes": {"allowed_group_ids": ["abc"]},
    }
    assert (await plugin.route("settings/save")())["status"] == 400
    plugin.request.payload = {
        "revision": state["revision"],
        "changes": {},
        "clear_token": True,
    }
    saved = await plugin.route("settings/save")()
    assert saved["settings"]["key_configured"] is False


async def test_failed_save_rolls_back(plugin):
    plugin.config.fail_save = True
    state = await plugin.route("state")()
    plugin.request.payload = {
        "revision": state["revision"],
        "changes": {"clip_duration": 30},
    }
    assert (await plugin.route("settings/save")())["status"] == 500
    assert "clip_duration" not in plugin.config


async def test_test_singing_job(plugin):
    plugin.request.payload = {"voice": "xue", "song": "晴天"}
    job = await plugin.route("test/start")()
    await drain(plugin.instance)
    status = await plugin.route("test/<job_id>")(job_id=job["id"])
    assert status["status"] == "succeeded" and "path" not in status
    audio = await plugin.route("test/<job_id>/audio")(job_id=job["id"])
    assert base64.b64decode(audio["audio_base64"]) == b"ID3fake"
    missing = await plugin.route("test/<job_id>")(job_id="../etc")
    assert missing["status"] == 404
