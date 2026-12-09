import asyncio
import base64
import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from threading import Event as ThreadEvent
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

from conftest import LONG_FLOWBEE_VOICE, TOKEN, Event, Image, Plain, Record
from PIL import Image as PILImage
from PIL import ImageColor
from starlette.responses import JSONResponse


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
        event = Event("/歌库", group=group)
        assert await collect(plugin.instance.command_library(event)) == []


async def test_private_chat_needs_switch(plugin):
    plugin.config["open_library_to_all_groups"] = True
    event = Event("/点歌", group="")
    assert await collect(plugin.instance.command_sing(event)) == []
    plugin.config["allow_private"] = True
    assert await collect(plugin.instance.command_sing(event)) == [
        plugin.main.SING_USAGE
    ]


async def test_qq_admin_can_use_private_commands_and_tools(plugin, monkeypatch):
    plugin.config.update(
        enabled=False,
        open_library_to_all_groups=True,
        allow_private=False,
        allowed_group_ids=[],
        admin_qq_ids=["42"],
        library_only=True,
        allow_user_mix=False,
    )
    instance = plugin.instance
    admin = Event("/点歌 晴天", group="")
    candidate = {"title": "晴天", "url": "https://music.163.com/song?id=123"}
    monkeypatch.setattr(
        instance.singer, "candidates", AsyncMock(return_value=[candidate])
    )

    assert await collect(instance.command_library(Event("/歌库"))) == []
    assert "歌库" in (await collect(instance.command_library(admin)))[0]
    assert json.loads(await instance.list_voices_tool(admin))["default"] == "xue"
    assert json.loads(await instance.list_stored_songs_tool(admin))["songs"] == []
    assert json.loads(await instance.confirm_song_tool(admin, "晴天"))[
        "candidates"
    ] == [candidate]
    assert "收到" in (await collect(instance.command_sing(admin)))[0]
    assert "已开始生成" in await instance.sing_song_tool(
        admin, "晴天", instrumental_volume=-6
    )
    await drain(instance)
    assert plugin.fake.calls == [
        ("晴天", "xue", {}),
        ("晴天", "xue", {"instrumental_volume": -6}),
    ]
    assert instance.settings().library_only


async def test_admin_private_access_is_scoped_to_qq_sender_id(plugin):
    plugin.config["admin_qq_ids"] = ["42"]
    instance = plugin.instance
    for event in (
        Event("/点歌 晴天 42", group="", sender="43"),
        Event("/点歌 晴天", group="", platform="discord"),
        Event("/点歌 晴天", group="999"),
    ):
        assert await collect(instance.command_sing(event)) == []
        assert await instance.sing_song_tool(event, "晴天") == plugin.main.DENIED_TOOL


async def test_admin_bypasses_quota_and_concurrency_without_charging_quota(
    plugin, monkeypatch
):
    plugin.config.update(
        admin_qq_ids=["42"],
        cooldown_seconds=3600,
        per_user_daily=1,
        per_group_daily=1,
        total_daily=1,
        max_concurrent=1,
        allow_user_mix=False,
    )
    instance = plugin.instance
    singer = instance.singer
    notice, ticket = await instance.usage.reserve(instance.settings(), "42", "123")
    assert not notice and ticket
    await instance.usage.commit(ticket)
    regular = Event(sender="43")
    assert "本群" in await instance.sing_song_tool(regular, "晴天")

    running = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def make_cover(session, token, settings, query, voice, mix, target):
        assert settings.allow_user_mix
        calls.append((query, mix))
        if len(calls) == 2:
            running.set()
        await release.wait()
        target.write_bytes(b"ID3fake")
        return plugin.singer.Cover(target, query, "", voice.label, 25, False)

    monkeypatch.setattr(singer, "sing", plugin.singer.Singer.sing.__get__(singer))
    monkeypatch.setattr(singer, "session", AsyncMock(return_value=None))
    monkeypatch.setattr(singer, "_sing_replicate", make_cover)
    admin_group = Event("/点歌 晴天")
    admin_private = Event(group="")
    try:
        assert "收到" in (await collect(instance.command_sing(admin_group)))[0]
        assert "已开始生成" in await instance.sing_song_tool(
            admin_private, "稻香", backup_vocals_volume=-6
        )
        await asyncio.wait_for(running.wait(), timeout=5)
        assert singer.active == 2
        assert "太多了" in await instance.sing_song_tool(regular, "晴天")
    finally:
        release.set()
        await drain(instance)
    assert sorted(calls) == [
        ("晴天", {}),
        ("稻香", {"backup_vocals_volume": -6}),
    ]
    assert isinstance(admin_group.sent[-1], Record)
    assert isinstance(admin_private.sent[-1], Record)
    assert (await instance.usage.summary())["total_24h"] == 1
    assert instance._queued == singer.active == 0


async def test_listed_group_sings_and_sends_audio(plugin):
    event = Event("/点歌 晴天")
    replies = await collect(plugin.instance.command_sing(event))
    assert replies == ["🎤 收到，Replicate 正在生成，请稍等。"]
    await drain(plugin.instance)
    assert plugin.fake.calls == [("晴天", "xue", {})]
    assert isinstance(event.sent[0], Plain) and "《晴天》" in event.sent[0].text
    assert "小雪" not in event.sent[0].text and "音色" not in event.sent[0].text
    assert isinstance(event.sent[1], Record)


async def test_voice_failure_reports_onebot_error_without_resending(plugin, caplog):
    event = Event("/点歌 晴天")
    attempted = []

    async def send(chain):
        attempted.extend(chain.chain)
        if any(isinstance(item, Record) for item in chain.chain):
            error = RuntimeError("OneBot rejected the voice message")
            error.result = {"retcode": 1200, "wording": "语音转换失败"}
            raise error
        event.sent.extend(chain.chain)

    event.send = send
    await collect(plugin.instance.command_sing(event))
    await drain(plugin.instance)
    assert [type(item) for item in attempted] == [Plain, Record, Plain]
    assert "语音发送失败" in event.sent[-1].text
    assert "retcode=1200 语音转换失败" in caplog.text


async def test_online_full_song_sends_as_private_voice(plugin):
    plugin.config.update(full_song=True, allow_private=True)
    event = Event("/点歌 晴天", group="")
    await collect(plugin.instance.command_sing(event))
    await drain(plugin.instance)
    assert isinstance(event.sent[-1], Record)
    assert Path(event.sent[-1].file).read_bytes() == b"ID3fake"


async def test_group_failure_hides_provider_details_and_refunds_usage(plugin, caplog):
    plugin.config["per_user_daily"] = 1
    plugin.fake.failure = plugin.singer.SingError("找不到音色「小雪」")
    event = Event("/点歌 晴天")
    await collect(plugin.instance.command_sing(event))
    await drain(plugin.instance)
    assert event.sent[-1].text == plugin.main.SING_FAILED
    assert "找不到音色「小雪」" in caplog.text
    assert (await plugin.instance.usage.summary())["total_24h"] == 0


async def test_tool_checks_voice_and_starts(plugin):
    event = Event()
    instance = plugin.instance
    assert (
        await instance.sing_song_tool(event, "晴天", "ghost")
        == plugin.main.SELECTION_UNAVAILABLE
    )
    assert await instance.list_voices_tool(event) == "请私聊我。"
    plugin.config["allow_private"] = True
    private = Event(group="")
    assert "没有名为" in await instance.sing_song_tool(private, "晴天", "ghost")
    assert json.loads(await instance.list_voices_tool(private))["default"] == "xue"

    result = await instance.sing_song_tool(event, "晴天", "xue", instrumental_volume=0)
    assert "已开始生成" in result
    await drain(plugin.instance)
    assert plugin.fake.calls[-1] == ("晴天", "xue", {"instrumental_volume": 0})
    assert "小雪" not in event.sent[0].text and "音色" not in event.sent[0].text


async def test_burst_is_limited_at_submit(plugin, monkeypatch):
    plugin.config["max_concurrent"] = 1
    instance = plugin.instance
    starting, logged = asyncio.Event(), asyncio.Event()
    update = instance._update_song_request

    async def delay_start_log(request_id, **changes):
        if changes.get("status") == "generating":
            starting.set()
            await logged.wait()
        await update(request_id, **changes)

    monkeypatch.setattr(instance, "_update_song_request", delay_start_log)
    events = [Event("/点歌 晴天", sender=str(i)) for i in range(3)]
    try:
        assert "收到" in (await collect(instance.command_sing(events[0])))[0]
        await asyncio.wait_for(starting.wait(), timeout=5)
        replies = [await collect(instance.command_sing(event)) for event in events[1:]]
        assert all("太多了" in reply[0] for reply in replies)
    finally:
        logged.set()
        await drain(instance)
    assert len(plugin.fake.calls) == 1
    assert instance._queued == 0


async def test_odd_gain_values_do_not_crash(plugin):
    event = Event()
    for number, value in enumerate((float("inf"), float("nan"), "x", True)):
        assert "已开始" in await plugin.instance.sing_song_tool(
            event, f"测试曲 {number}", instrumental_volume=value
        )
        await drain(plugin.instance)
    seen = []

    async def candidates(settings, query, limit):
        seen.append(limit)
        return []

    plugin.instance.singer.candidates = candidates
    await plugin.instance.confirm_song_tool(event, "稻香", float("inf"))
    assert seen == [3]
    assert "太长" in await plugin.instance.sing_song_tool(event, "晴" * 81)


async def test_chat_singing_does_not_take_effect_arguments(plugin):
    for text in (
        "/点歌 晴天 带伴奏",
        "/点歌 晴天 伴奏-6",
        "/点歌 晴天 | cirno",
        "/点歌 #1 冰精",
    ):
        reply = await collect(plugin.instance.command_sing(Event(text)))
        assert reply[0].endswith(plugin.main.SING_USAGE)
    assert not plugin.instance._tasks
    assert not plugin.fake.calls


async def test_page_requires_login(plugin):
    plugin.request.username = ""
    assert (await plugin.route("state")())["status"] == 401
    assert (await plugin.route("groups/names")())["status"] == 401
    assert (await plugin.route("settings/save")())["status"] == 401
    assert (await plugin.route("library/list")())["status"] == 401
    assert (await plugin.route("library/import")())["status"] == 401
    assert (await plugin.route("library/generate")())["status"] == 401
    assert (await plugin.route("library/regenerate")())["status"] == 401
    assert (await plugin.route("library/audio")())["status"] == 401
    assert (await plugin.route("library/default")())["status"] == 401
    assert (await plugin.route("library/delete")())["status"] == 401


async def test_state_hides_token(plugin):
    state = await plugin.route("state")()
    assert "replicate_api_token" not in state["settings"]
    assert TOKEN not in json.dumps(state, ensure_ascii=False)
    assert state["settings"]["key_configured"] is True


async def test_group_names_match_only_saved_whitelist_ids(plugin):
    plugin.config["allowed_group_ids"] = [123, "456", "789"]
    client = SimpleNamespace(
        _wsr_api_clients={"1001": object(), "1002": object(), "1003": object()},
        call_action=AsyncMock(
            side_effect=[
                [
                    {"group_id": 123, "group_name": "点歌群"},
                    {"group_id": 999, "group_name": "其他群"},
                ],
                {
                    "status": "ok",
                    "data": [{"group_id": "456", "group_name": "夜间歌房"}],
                },
                RuntimeError("disconnected"),
            ]
        ),
    )
    onebot = SimpleNamespace(
        meta=lambda: SimpleNamespace(name="aiocqhttp"), get_client=lambda: client
    )
    other = SimpleNamespace(
        meta=lambda: SimpleNamespace(name="webchat"), get_client=Mock()
    )
    plugin.instance.context.platform_manager = SimpleNamespace(
        get_insts=lambda: [other, onebot]
    )

    assert await plugin.route("groups/names")() == {
        "names": {"123": "点歌群", "456": "夜间歌房"}
    }
    client.call_action.assert_has_awaits(
        [call("get_group_list", self_id=bot_id) for bot_id in ("1001", "1002", "1003")]
    )
    other.get_client.assert_not_called()
    assert plugin.config["allowed_group_ids"] == [123, "456", "789"]


async def test_group_names_recover_after_offline_and_skip_empty_whitelist(plugin):
    action = AsyncMock(
        side_effect=[OSError("offline"), [{"group_id": 123, "group_name": "新群名"}]]
    )
    adapter = SimpleNamespace(
        meta=lambda: SimpleNamespace(name="aiocqhttp"),
        get_client=lambda: SimpleNamespace(call_action=action),
    )
    manager = SimpleNamespace(get_insts=Mock(return_value=[adapter]))
    plugin.instance.context.platform_manager = manager

    assert await plugin.route("groups/names")() == {"names": {}}
    assert await plugin.route("groups/names")() == {"names": {"123": "新群名"}}
    action.assert_has_awaits([call("get_group_list"), call("get_group_list")])

    plugin.config["allowed_group_ids"] = []
    manager.get_insts.reset_mock()
    assert await plugin.route("groups/names")() == {"names": {}}
    manager.get_insts.assert_not_called()


async def test_save_round_trip_and_stale_revision(plugin):
    state = await plugin.route("state")()
    assert state["settings"]["open_library_to_all_groups"] is False
    plugin.request.query = {"revision": state["revision"]}
    assert await plugin.route("state")() == {"revision": state["revision"]}

    # AstrBot's gear form saves to the same config the Page reads.
    plugin.config.update(
        admin_qq_ids=["45"],
        flowbee_voice=LONG_FLOWBEE_VOICE,
        clip_duration=40,
        pitch=5,
        pitch_mode="male-to-female",
    )
    plugin.config.save_config()
    external = await plugin.route("state")()
    assert external["settings"]["flowbee_voice"] == LONG_FLOWBEE_VOICE
    assert external["settings"]["admin_qq_ids"] == ["45"]
    assert external["settings"]["clip_duration"] == 40
    assert external["settings"]["pitch_mode"] == "male-to-female"
    changes = {
        "allowed_group_ids": ["123", 456],
        "open_library_to_all_groups": True,
        "admin_qq_ids": [" 42 ", "42", 1000],
        "clip_duration": 30,
        "pitch_semitones": 0,
        "replicate_api_token": "",
    }
    plugin.request.payload = {"revision": state["revision"], "changes": changes}
    assert (await plugin.route("settings/save")())["status"] == 409
    assert plugin.config["clip_duration"] == 40

    plugin.request.payload["revision"] = external["revision"]
    saved = await plugin.route("settings/save")()
    assert saved["settings"]["allowed_group_ids"] == ["123", "456"]
    assert saved["settings"]["open_library_to_all_groups"] is True
    assert plugin.config.saved["open_library_to_all_groups"] is True
    assert saved["settings"]["admin_qq_ids"] == ["42", "1000"]
    assert plugin.config.saved["admin_qq_ids"] == ["42", "1000"]
    assert saved["settings"]["flowbee_voice"] == LONG_FLOWBEE_VOICE
    assert plugin.config.saved["clip_duration"] == 30
    assert plugin.config.saved["pitch_semitones"] == saved["settings"]["pitch"] == 0
    assert saved["settings"]["pitch_mode"] == "no-change"
    assert plugin.config.saved["replicate_api_token"] == TOKEN
    assert await collect(plugin.instance.command_sing(Event("/点歌", group=""))) == [
        plugin.main.SING_USAGE
    ]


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


async def test_switching_providers_preserves_and_hides_both_keys(plugin, monkeypatch):
    monkeypatch.setenv("FLOWBEE_API_KEY", "environment-flowbee-key")
    state = await plugin.route("state")()
    assert state["settings"]["generation_provider"] == "replicate"
    assert state["settings"]["flowbee_key_source"] == "environment"

    plugin.request.payload = {
        "revision": state["revision"],
        "changes": {
            "generation_provider": "flowbee",
            "flowbee_api_key": "saved-flowbee-key",
        },
    }
    state = await plugin.route("settings/save")()
    assert state["settings"]["generation_provider"] == "flowbee"
    assert state["settings"]["flowbee_key_source"] == "config"
    assert "flowbee_api_key" not in state["settings"]
    assert "saved-flowbee-key" not in json.dumps(state)
    assert plugin.instance.settings().generation_key() == "saved-flowbee-key"

    plugin.request.payload = {
        "revision": state["revision"],
        "changes": {"generation_provider": "replicate", "flowbee_api_key": ""},
    }
    state = await plugin.route("settings/save")()
    assert plugin.instance.settings().generation_key() == TOKEN
    assert plugin.instance.settings().flowbee_key() == "saved-flowbee-key"
    assert state["settings"]["voices"][0]["name"] == "xue"

    plugin.request.payload = {
        "revision": state["revision"],
        "changes": {},
        "clear_flowbee_key": True,
    }
    state = await plugin.route("settings/save")()
    assert state["settings"]["flowbee_key_source"] == "environment"
    assert plugin.instance.settings().flowbee_key() == "environment-flowbee-key"


async def test_saving_whole_song_mode_keeps_previous_clip_controls(plugin):
    plugin.config.update(clip_start=42, clip_duration=50, auto_clip_start=False)
    state = await plugin.route("state")()
    assert state["settings"]["full_song"] is False
    plugin.request.payload = {
        "revision": state["revision"],
        "changes": {"full_song": True},
    }
    saved = (await plugin.route("settings/save")())["settings"]
    assert saved["full_song"] is True
    assert saved["auto_clip_start"] is False
    assert (saved["clip_start"], saved["clip_duration"]) == (42, 50)


async def test_failed_save_rolls_back(plugin):
    plugin.config.fail_save = True
    state = await plugin.route("state")()
    plugin.request.payload = {
        "revision": state["revision"],
        "changes": {"clip_duration": 30},
    }
    assert (await plugin.route("settings/save")())["status"] == 500
    assert "clip_duration" not in plugin.config


async def test_preview_reads_the_selected_version_without_generating(
    plugin, monkeypatch
):
    monkeypatch.setattr(plugin.main.media, "validate_mp3", AsyncMock())
    plugin.config.update(library_only=True, replicate_api_token="", voices=[])
    for contents, scope in ((b"ID3whole", True), (b"ID3clip", False)):
        song = (
            await add_stored(
                plugin,
                full_song=scope,
                audio_base64=base64.b64encode(contents).decode("ascii"),
            )
        )["song"]
        assert song["size_bytes"] == len(contents)
        plugin.request.query = {"reference": song["reference"]}
        audio = await plugin.route("library/audio")()
        assert audio["content_type"] == "audio/mpeg"
        assert base64.b64decode(audio["audio_base64"]) == contents
    catalog = await plugin.route("library/list")()
    assert {song["scope"]: song["size_bytes"] for song in catalog["songs"]} == {
        "full": len(b"ID3whole"),
        "clip": len(b"ID3clip"),
    }
    monkeypatch.setattr(plugin.main.library, "MAX_STORED_AUDIO_BYTES", 3)
    assert (await plugin.route("library/audio")())["status"] == 413
    plugin.request.query = {"reference": "#../song_numbers.sqlite3"}
    assert (await plugin.route("library/audio")())["status"] == 404
    assert not plugin.fake.calls
    assert (await plugin.instance.usage.summary())["total_24h"] == 0


async def test_versioned_audio_revalidates_without_reading_mp3_and_rejects_old_revision(
    plugin, monkeypatch
):
    monkeypatch.setattr(plugin.main.media, "validate_mp3", AsyncMock())
    library = plugin.instance.library
    song = await library.save_mp3(library.new_song({"title": "晴天"}), b"ID3first")
    catalog = await plugin.route("library/list")()
    assert catalog["songs"][0]["audio_revision"] == song.audio_revision
    assert song.audio_revision
    monkeypatch.setattr(plugin.main, "json_response", JSONResponse)
    read_audio = Mock(wraps=library.read_audio)
    monkeypatch.setattr(library, "read_audio", read_audio)
    plugin.request.query = {
        "reference": song.reference,
        "revision": song.audio_revision,
    }

    original = await plugin.route("library/audio")()
    assert original.status_code == 200
    assert original.headers["cache-control"] == "private, no-cache"
    assert {"Authorization", "Cookie"} <= set(original.headers["vary"].split(", "))
    assert base64.b64decode(json.loads(original.body)["audio_base64"]) == b"ID3first"
    plugin.request.headers = {"If-None-Match": original.headers["etag"]}
    unchanged = await plugin.route("library/audio")()
    assert unchanged.status_code == 304 and unchanged.body == b""
    assert unchanged.headers["etag"] == original.headers["etag"]
    assert read_audio.call_count == 1

    updated = await library.save_mp3(song, b"ID3fresh", previous=song)
    assert updated.size_bytes == song.size_bytes
    assert updated.audio_revision != song.audio_revision
    assert (await plugin.route("library/audio")())["status"] == 409
    assert read_audio.call_count == 1
    plugin.request.query["revision"] = updated.audio_revision
    refreshed = await plugin.route("library/audio")()
    assert refreshed.status_code == 200
    assert refreshed.headers["etag"] != original.headers["etag"]
    assert base64.b64decode(json.loads(refreshed.body)["audio_base64"]) == b"ID3fresh"

    plugin.request.username = ""
    plugin.request.headers = {"If-None-Match": refreshed.headers["etag"]}
    assert (await plugin.route("library/audio")())["status"] == 401


async def test_audio_cache_checks_access_and_revision_before_reusing_private_ranges(
    plugin, monkeypatch
):
    monkeypatch.setattr(plugin.main.media, "validate_mp3", AsyncMock())
    monkeypatch.setattr(plugin.main, "json_response", JSONResponse)
    monkeypatch.setattr(plugin.main.library, "AUDIO_CACHE_CHUNK_BYTES", 4)
    library = plugin.instance.library
    song = await library.save_mp3(library.new_song({"title": "晴天"}), b"ID3abcdef")
    audio = plugin.route("library/audio")
    params = {"reference": song.reference, "revision": song.audio_revision}
    read_audio = Mock(wraps=library.read_audio)
    monkeypatch.setattr(library, "read_audio", read_audio)
    plugin.request.query = {**params, "info": "1"}
    info = await audio()
    assert json.loads(info.body) == {"size_bytes": 9, "chunk_bytes": 4}
    assert info.headers["cache-control"] == "no-store"
    read_audio.assert_not_called()

    chunks = []
    etags = []
    for byte_range in ("0-3", "4-7", "8-8"):
        plugin.request.headers = {"Authorization": "Bearer test"}
        plugin.request.query = {**params, "range": byte_range}
        part = await audio()
        assert part.headers["cache-control"] == "private, max-age=2592000, immutable"
        assert set(part.headers["vary"].split(", ")) == {
            "Authorization",
            "Accept-Encoding",
        }
        etags.append(part.headers["etag"])
        chunks.append(base64.b64decode(json.loads(part.body)["audio_base64"]))
    assert b"".join(chunks) == b"ID3abcdef"
    assert len(set(etags)) == 3
    plugin.request.headers = {"If-None-Match": etags[-1]}
    unchanged = await audio()
    assert unchanged.status_code == 304 and not unchanged.body
    assert "Cookie" in unchanged.headers["vary"]
    assert read_audio.call_count == 3

    for invalid in ("0-4", "8-9", "2-1", "-1-2", "x", ""):
        plugin.request.query = {**params, "range": invalid}
        assert (await audio())["status"] == 416
    plugin.request.query = {"reference": song.reference, "range": "0-3"}
    assert (await audio())["status"] == 400
    await library.save_mp3(song, b"ID3ABCDEF", previous=song)
    for query in ({"info": "1"}, {"range": "8-8"}):
        plugin.request.query = {**params, **query}
        assert (await audio())["status"] == 409
        plugin.request.username = ""
        assert (await audio())["status"] == 401
        plugin.request.username = "admin"
    assert read_audio.call_count == 3


async def add_stored(plugin, **fields):
    plugin.request.payload = {
        "title": "晴天",
        "artist": "周杰伦",
        "voice": "冰精",
        "audio_base64": base64.b64encode(b"ID3fake").decode("ascii"),
        **fields,
    }
    return await plugin.route("library/import")()


async def check_test_audio(path, *, expected_seconds=None):
    assert path.read_bytes() == b"ID3fake"


async def test_holiday_settings_schedule_exact_versions_to_selected_groups(
    plugin, monkeypatch
):
    instance = plugin.instance
    now = datetime(2026, 12, 24, 19, 29, tzinfo=plugin.main.spontaneous.BEIJING_TIME)
    monkeypatch.setattr(plugin.main.spontaneous, "beijing_now", lambda: now)
    monkeypatch.setattr(plugin.main.media, "validate_mp3", check_test_audio)

    async def encode(record):
        return base64.b64encode(Path(record.file).parent.name.encode()).decode()

    monkeypatch.setattr(Record, "convert_to_base64", encode, raising=False)
    full = (await add_stored(plugin, netease_id="123", full_song=True))["song"]
    clip = (await add_stored(plugin, netease_id="123", full_song=False))["song"]
    finished = asyncio.Event()
    sent = []

    async def action(name, *, self_id, **payload):
        if name == "get_group_list":
            if self_id == "1001":
                return [{"group_id": 41}, {"group_id": 42}]
            return {"status": "ok", "data": [{"group_id": 41}, {"group_id": 43}]}
        assert name == "send_group_msg"
        (voice,) = payload["message"]
        assert voice["type"] == "record"
        assert voice["data"]["file"].startswith("base64://")
        track_id = base64.b64decode(voice["data"]["file"][9:]).decode()
        sent.append((payload["group_id"], self_id, f"#{track_id}"))
        if len(sent) == 2:
            finished.set()
        return {"message_id": len(sent)}

    client = SimpleNamespace(
        _wsr_api_clients={"1001": object(), "1002": object()},
        call_action=AsyncMock(side_effect=action),
    )
    platform = SimpleNamespace(
        get_client=lambda: client, meta=lambda: SimpleNamespace(name="aiocqhttp")
    )
    instance.context.platform_manager = SimpleNamespace(get_insts=lambda: [platform])

    async def save(**changes):
        state = await plugin.route("state")()
        plugin.request.payload = {"revision": state["revision"], "changes": changes}
        return (await plugin.route("settings/save")())["settings"]

    defaults = (await plugin.route("state")())["settings"]
    assert not defaults["holiday_enabled"]
    assert defaults["holiday_group_mode"] == "blacklist"
    plans = [
        {"date": "12-24", "time": "19:30", "reference": clip["reference"]},
        {"date": "2026-12-25", "time": "09:00", "reference": full["reference"]},
    ]
    saved = await save(
        holiday_enabled=True,
        holiday_group_blacklist=["0042", 42],
        holiday_schedules=plans,
    )
    assert saved["holiday_group_blacklist"] == ["42"]
    assert plugin.config.saved["holiday_schedules"] == plans

    await instance._schedule_holiday()
    client.call_action.assert_not_awaited()
    now += timedelta(minutes=1)
    await instance.initialize()
    try:
        await asyncio.wait_for(finished.wait(), timeout=5)
        await asyncio.gather(*list(instance._playing))
    finally:
        await instance.terminate()
    assert set(sent) == {
        (41, "1001", clip["reference"]),
        (43, "1002", clip["reference"]),
    }

    reloaded = plugin.main.SongPlugin(instance.context, plugin.config)
    try:
        await reloaded._schedule_holiday()
        await asyncio.gather(*list(reloaded._playing))
        assert len(sent) == 2
        now = now.replace(day=25, hour=9, minute=0)
        saved = await save(holiday_group_mode="whitelist", holiday_group_whitelist=[])
        assert saved["holiday_group_blacklist"] == ["42"]
        client.call_action.reset_mock()
        await reloaded._schedule_holiday()
        client.call_action.assert_not_awaited()
        await save(holiday_group_whitelist=[42, 999])
        await reloaded._schedule_holiday()
        await asyncio.gather(*list(reloaded._playing))
        assert sent[2:] == [(42, "1001", full["reference"])]
    finally:
        await reloaded.terminate()
    assert not plugin.fake.calls


async def test_spontaneous_page_and_scheduler_send_only_the_default_voice(
    plugin, monkeypatch
):
    instance = plugin.instance
    now = datetime(2026, 12, 4, 19, tzinfo=plugin.main.spontaneous.BEIJING_TIME)
    monkeypatch.setattr(plugin.main.spontaneous, "beijing_now", lambda: now)
    monkeypatch.setattr(plugin.main.media, "validate_mp3", check_test_audio)
    platform = SimpleNamespace(
        meta=lambda: SimpleNamespace(name="aiocqhttp", id="qq-main")
    )
    instance.context.platform_manager = SimpleNamespace(get_insts=lambda: [platform])
    sent = []
    received = asyncio.Event()

    async def send_message(session, message):
        sent.append((session, message.chain))
        if len(sent) == 2:
            received.set()
        return True

    instance.context.send_message = send_message
    state = await plugin.route("state")()
    assert not state["settings"]["spontaneous_group_enabled"]
    assert not state["settings"]["spontaneous_private_enabled"]
    changes = {
        "spontaneous_group_enabled": True,
        "spontaneous_private_enabled": True,
        "spontaneous_group_ids": ["0042", 42],
        "spontaneous_user_ids": ["42"],
        "spontaneous_windows": [" 19:00 — 19:01 ", "19:00-19:01"],
        "spontaneous_daily_limit": 1,
    }
    plugin.request.payload = {"revision": state["revision"], "changes": changes}
    saved = await plugin.route("settings/save")()
    assert saved["settings"]["spontaneous_group_ids"] == ["42"]
    assert saved["settings"]["spontaneous_windows"] == ["19:00-19:01"]
    assert plugin.config.saved["spontaneous_user_ids"] == ["42"]

    await instance._schedule_spontaneous()
    assert not instance._playing  # An empty library stays silent.
    clip = (await add_stored(plugin, netease_id="123", full_song=False))["song"]
    await add_stored(plugin, netease_id="123", full_song=True)
    plugin.request.payload = {"reference": clip["reference"], "enabled": True}
    assert (await plugin.route("library/default")())["is_default"]

    await instance.initialize()
    try:
        await asyncio.wait_for(received.wait(), timeout=5)
        await asyncio.gather(*list(instance._playing))
    finally:
        await instance.terminate()
    assert instance._spontaneous_task.cancelled()

    assert {session for session, _ in sent} == {
        "qq-main:GroupMessage:42",
        "qq-main:FriendMessage:42",
    }
    for _, components in sent:
        (record,) = components
        assert isinstance(record, Record)
        assert clip["reference"][1:] in record.file
        assert record.file == record.url
    assert not plugin.fake.calls

    reloaded = plugin.main.SongPlugin(instance.context, plugin.config)
    await reloaded._schedule_spontaneous()
    await asyncio.gather(*list(reloaded._playing))
    assert len(sent) == 2

    now += timedelta(days=1)
    plugin.config["spontaneous_private_enabled"] = False
    await reloaded._schedule_spontaneous()
    await asyncio.gather(*list(reloaded._playing))
    assert len(sent) == 3 and sent[-1][0] == "qq-main:GroupMessage:42"
    await reloaded.terminate()


async def test_spontaneous_song_lists_and_scopes_filter_before_version_selection(
    plugin, monkeypatch
):
    instance = plugin.instance
    now = datetime(2026, 12, 4, 19, tzinfo=plugin.main.spontaneous.BEIJING_TIME)
    monkeypatch.setattr(plugin.main.spontaneous, "beijing_now", lambda: now)
    monkeypatch.setattr(plugin.main.media, "validate_mp3", check_test_audio)
    platform = SimpleNamespace(
        meta=lambda: SimpleNamespace(name="aiocqhttp", id="qq-main")
    )
    instance.context.platform_manager = SimpleNamespace(get_insts=lambda: [platform])
    send = AsyncMock(return_value=True)
    instance.context.send_message = send
    choices = []

    def choose(songs):
        choices.append([song.reference for song in songs])
        return songs[0]

    monkeypatch.setattr(plugin.main, "choice", choose)

    async def save(**changes):
        state = await plugin.route("state")()
        plugin.request.payload = {"revision": state["revision"], "changes": changes}
        return (await plugin.route("settings/save")())["settings"]

    async def schedule():
        await instance._schedule_spontaneous()
        await drain(instance)

    retired = (await add_stored(plugin, title="旧曲"))["song"]
    clip = (await add_stored(plugin, netease_id="123", full_song=False))["song"]
    full = (await add_stored(plugin, netease_id="123", full_song=True))["song"]
    recording = full["recording"]
    other = (await add_stored(plugin, title="另一首", full_song=False))["song"]
    legacy = (await add_stored(plugin, title="未标注"))["song"]
    plugin.request.payload = {"reference": clip["reference"], "enabled": True}
    assert (await plugin.route("library/default")())["is_default"]

    await save(
        spontaneous_group_enabled=True,
        spontaneous_group_ids=["42"],
        spontaneous_windows=["19:00-19:01"],
        spontaneous_song_mode="whitelist",
        spontaneous_song_blacklist=[recording],
        spontaneous_clip_enabled=False,
    )
    await schedule()
    send.assert_not_awaited()
    assert not instance._spontaneous_log.exists()

    saved = await save(spontaneous_song_whitelist=[recording, recording])
    assert saved["spontaneous_song_whitelist"] == [recording]
    assert plugin.config.saved["spontaneous_song_whitelist"] == [recording]
    plugin.request.payload = {"reference": retired["reference"]}
    assert (await plugin.route("library/delete")())["reference"] == retired["reference"]
    plugin.request.payload = {"confirmed": True}
    renumbered = await plugin.route("library/renumber")()
    assert any(
        song["reference"] == full["reference"] and song["number"] != full["number"]
        for song in renumbered["songs"]
    )
    await schedule()
    send.assert_awaited_once()
    assert full["reference"][1:] in send.await_args.args[1].chain[0].file

    now += timedelta(days=1)
    saved = await save(
        spontaneous_song_mode="blacklist",
        spontaneous_full_enabled=False,
        spontaneous_clip_enabled=True,
    )
    assert saved["spontaneous_song_blacklist"] == saved["spontaneous_song_whitelist"]
    await schedule()
    assert send.await_count == 2
    assert other["reference"][1:] in send.await_args.args[1].chain[0].file

    now += timedelta(days=1)
    await save(spontaneous_song_mode="all", spontaneous_clip_enabled=False)
    await schedule()
    assert send.await_count == 2
    await save(
        spontaneous_song_mode="whitelist",
        spontaneous_full_enabled=True,
        spontaneous_clip_enabled=True,
        spontaneous_song_whitelist=[legacy["recording"]],
    )
    await schedule()
    assert send.await_count == 3
    assert legacy["reference"][1:] in send.await_args.args[1].chain[0].file
    assert choices == [[full["reference"]], [other["reference"]], [legacy["reference"]]]
    assert not plugin.fake.calls


async def test_spontaneous_rechecks_the_song_list_after_claiming_slot(
    plugin, monkeypatch
):
    instance = plugin.instance
    now = datetime(2026, 12, 4, 19, tzinfo=plugin.main.spontaneous.BEIJING_TIME)
    monkeypatch.setattr(plugin.main.spontaneous, "beijing_now", lambda: now)
    monkeypatch.setattr(plugin.main.media, "validate_mp3", check_test_audio)
    platform = SimpleNamespace(
        meta=lambda: SimpleNamespace(name="aiocqhttp", id="qq-main")
    )
    instance.context.platform_manager = SimpleNamespace(get_insts=lambda: [platform])
    send = AsyncMock(return_value=True)
    instance.context.send_message = send
    plugin.config.update(
        spontaneous_group_enabled=True,
        spontaneous_group_ids=["42"],
        spontaneous_windows=["19:00-19:01"],
    )
    song = (await add_stored(plugin, full_song=True))["song"]
    state = await plugin.route("state")()
    loop = asyncio.get_running_loop()
    claiming = asyncio.Event()
    release = ThreadEvent()

    def claim(*args):
        loop.call_soon_threadsafe(claiming.set)
        return release.wait(timeout=5)

    monkeypatch.setattr(plugin.main.spontaneous, "claim_slot", claim)
    await instance._schedule_spontaneous()
    playback = next(iter(instance._playing))
    try:
        await asyncio.wait_for(claiming.wait(), timeout=5)
        plugin.request.payload = {
            "revision": state["revision"],
            "changes": {
                "spontaneous_song_mode": "blacklist",
                "spontaneous_song_blacklist": [song["recording"]],
            },
        }
        assert (await plugin.route("settings/save")())["settings"][
            "spontaneous_song_mode"
        ] == "blacklist"
    finally:
        release.set()
        await asyncio.wait_for(playback, timeout=5)
    send.assert_not_awaited()


async def test_saved_reply_templates_apply_and_can_reset(plugin, monkeypatch):
    monkeypatch.setattr(plugin.main.media, "validate_mp3", check_test_audio)
    monkeypatch.setattr(plugin.main, "monotonic", Mock(side_effect=[100.0, 107.0]))
    instance = plugin.instance
    state = await plugin.route("state")()
    changes = {
        "sing_pending_reply": "{platform} 已接单，请稍等。",
        "sing_ready_reply": "来听{artist}的《{title}》\r\n请收听。",
        "sing_stored_reply": "歌库播放 {track}",
    }
    plugin.request.payload = {"revision": state["revision"], "changes": changes}
    saved = await plugin.route("settings/save")()
    assert (
        saved["settings"]["sing_ready_reply"] == "来听{artist}的《{title}》\n请收听。"
    )
    assert plugin.config.saved["sing_pending_reply"] == changes["sing_pending_reply"]

    event = Event("/点歌 晴天")
    assert await collect(instance.command_sing(event)) == ["Replicate 已接单，请稍等。"]
    await drain(instance)
    assert event.sent[0].text == "来听周杰伦的《晴天》\n请收听。\n生成用时：7.0 秒"
    assert isinstance(event.sent[-1], Record)

    imported = (await add_stored(plugin))["song"]
    plugin.request.payload = {"reference": imported["reference"]}
    assert (await plugin.route("library/default")())["is_default"]
    assert await collect(
        instance.command_sing(Event(f"/点歌 #{imported['number']}"))
    ) == ["歌库播放 《晴天》 — 周杰伦"]
    await drain(instance)

    plugin.request.payload = {
        "revision": saved["revision"],
        "changes": {"sing_stored_reply": " "},
    }
    reset = await plugin.route("settings/save")()
    assert (
        reset["settings"]["sing_stored_reply"] == state["settings"]["sing_stored_reply"]
    )


async def test_flowbee_handles_chat_confirmation_and_dashboard_generation(
    plugin, monkeypatch
):
    music = plugin.main.flowbee
    patch = monkeypatch.setattr
    singer = plugin.instance.singer
    patch(singer, "sing", plugin.singer.Singer.sing.__get__(singer))
    patch(singer, "session", AsyncMock(return_value=None))
    patch(
        singer.replicate,
        "version",
        AsyncMock(side_effect=AssertionError("用了 Replicate")),
    )
    patch(plugin.main.media, "ffmpeg_path", lambda: "ffmpeg")
    patch(plugin.main.media, "validate_mp3", check_test_audio)
    patch(music, "_download", AsyncMock(return_value=b"ID3fake"))
    render = AsyncMock(
        return_value={"title": "晴天", "artist": "周杰伦", "duration_seconds": 25}
    )
    patch(music, "_wait_for_result", render)
    choice = {
        "id": "123",
        "title": "晴天",
        "url": "https://music.163.com/song?id=123",
        "duration_seconds": 140,
    }
    search = AsyncMock(return_value=[choice])
    patch(music, "search", search)

    plugin.config.update(
        generation_provider="flowbee",
        flowbee_voice=LONG_FLOWBEE_VOICE,
        instrumental_volume=-6,
        voices=[],
    )
    event = Event("/点歌 晴天 周杰伦")
    assert "FlowBee API Key" in (await collect(plugin.instance.command_sing(event)))[0]
    render.assert_not_called()

    plugin.config["flowbee_api_key"] = "fake-flowbee"
    candidates = json.loads(await plugin.instance.confirm_song_tool(event, "晴天"))
    assert candidates["candidates"] == [choice]
    search.assert_awaited_once_with(None, "fake-flowbee", "晴天", 3)

    replies = await collect(plugin.instance.command_sing(event))
    assert replies == ["🎤 收到，FlowBee 正在生成，请稍等。"]
    await drain(plugin.instance)
    assert isinstance(event.sent[-1], Record)
    assert LONG_FLOWBEE_VOICE not in event.sent[0].text
    _, headers, payload = render.await_args.args
    assert headers["Authorization"] == "Bearer fake-flowbee"
    assert (payload["song"], payload["voice"], payload["instrumental_volume"]) == (
        "晴天 周杰伦",
        LONG_FLOWBEE_VOICE,
        -6,
    )

    candidates = json.loads(await plugin.instance.confirm_song_tool(event, "晴天"))
    assert candidates["candidates"][0]["scope"] == "clip"
    assert "已开始生成" in await plugin.instance.sing_song_tool(
        event, choice["url"], "keine"
    )
    await drain(plugin.instance)
    payload = render.await_args.args[-1]
    assert payload["url"] == choice["url"] and payload["voice"] == "keine"
    assert "keine" not in event.sent[-2].text

    plugin.config["flowbee_voice"] = ""
    plugin.request.payload = {"title": "晴天", "artist": "周杰伦"}
    job = (await plugin.route("library/generate")())["job"]
    assert job["provider"] == "FlowBee"
    await drain(plugin.instance)
    assert "voice" not in render.await_args.args[-1]
    plugin.request.query = {"reference": job["reference"]}
    audio = await plugin.route("library/audio")()
    assert base64.b64decode(audio["audio_base64"]) == b"ID3fake"

    alternate = f"{LONG_FLOWBEE_VOICE}-2"
    plugin.config.update(
        flowbee_voice=LONG_FLOWBEE_VOICE,
        flowbee_voice_ranges=[{"name": LONG_FLOWBEE_VOICE}, {"name": alternate}],
    )
    plugin.request.payload = {"reference": job["reference"], "voice": alternate}
    assert (await plugin.route("library/generate")())["job"]["status"] == "running"
    await drain(plugin.instance)
    assert render.await_args.args[-1]["voice"] == alternate
    assert plugin.config["flowbee_voice"] == LONG_FLOWBEE_VOICE

    render.return_value = {}
    no_title = Event("/点歌 晴天 音色示例")
    await collect(plugin.instance.command_sing(no_title))
    await drain(plugin.instance)
    assert render.await_args.args[-1]["voice"] == LONG_FLOWBEE_VOICE
    assert "点播歌曲" in no_title.sent[0].text and "音色" not in no_title.sent[0].text


async def test_flowbee_voice_management_applies_to_new_tasks_and_preserves_saved_versions(
    plugin, monkeypatch
):
    async def save(changes):
        state = await plugin.route("state")()
        plugin.request.payload = {"revision": state["revision"], "changes": changes}
        return (await plugin.route("settings/save")())["settings"]

    voices = [{"name": LONG_FLOWBEE_VOICE, "label": "美咲"}]
    replicate_voices = plugin.config["voices"]
    settings = await save(
        {
            "generation_provider": "flowbee",
            "flowbee_api_key": "fake-flowbee",
            "flowbee_voice": LONG_FLOWBEE_VOICE,
            "flowbee_voice_ranges": voices,
            "allow_private": True,
        }
    )
    assert settings["flowbee_voice"] == LONG_FLOWBEE_VOICE
    assert plugin.config["voices"] == replicate_voices
    assert plugin.config["replicate_api_token"] == TOKEN
    private = Event(group="")
    listed = json.loads(await plugin.instance.list_voices_tool(private))
    assert listed["voices"] == [{"name": LONG_FLOWBEE_VOICE, "label": "美咲"}]
    assert listed["default"] == LONG_FLOWBEE_VOICE
    assert await plugin.instance.list_voices_tool(Event()) == "请私聊我。"

    flowbee = plugin.main.flowbee
    render = AsyncMock(return_value={"title": "晴天", "artist": "周杰伦"})
    monkeypatch.setattr(plugin.instance.singer, "session", AsyncMock(return_value=None))
    monkeypatch.setattr(plugin.main.media, "ffmpeg_path", lambda: "ffmpeg")
    monkeypatch.setattr(plugin.main.media, "validate_mp3", check_test_audio)
    monkeypatch.setattr(flowbee, "_wait_for_result", render)
    monkeypatch.setattr(flowbee, "_download", AsyncMock(return_value=b"ID3fake"))
    monkeypatch.setattr(flowbee, "search", AsyncMock(return_value=[]))

    request = {"title": "晴天", "voice": LONG_FLOWBEE_VOICE.upper()}
    plugin.request.payload = request
    job = (await plugin.route("library/generate")())["job"]
    await drain(plugin.instance)
    assert job["status"] == "succeeded" and job["song"]["voice"] == LONG_FLOWBEE_VOICE
    assert render.await_args.args[-1]["voice"] == LONG_FLOWBEE_VOICE

    settings = await save({"flowbee_voice_ranges": [{**voices[0], "enabled": False}]})
    assert settings["flowbee_voice"] == ""
    assert json.loads(await plugin.instance.list_voices_tool(private))["voices"] == []
    plugin.request.payload = request
    assert (await plugin.route("library/generate")())["status"] == 400
    assert "已停用" in await plugin.instance.sing_song_tool(
        private, "另一首歌", LONG_FLOWBEE_VOICE
    )
    assert render.await_count == 1

    plugin.request.payload = {"reference": job["song"]["reference"]}
    regenerated = (await plugin.route("library/regenerate")())["job"]
    await drain(plugin.instance)
    assert regenerated["status"] == "succeeded"
    assert render.await_args.args[-1]["voice"] == LONG_FLOWBEE_VOICE


async def test_library_replays_the_import_without_an_online_token(plugin, monkeypatch):
    monkeypatch.setattr(plugin.main.media, "validate_mp3", check_test_audio)
    song = (await add_stored(plugin, netease_id="https://music.163.com/#/song?id=123"))[
        "song"
    ]
    assert (await plugin.route("library/list")())["songs"] == [song]
    assert song["netease_id"] == "123"
    assert "path" not in song

    plugin.config["full_song"] = True
    event = Event("/点歌 晴天")
    replies = await collect(plugin.instance.command_sing(event))
    assert "歌库" in replies[0] and "冰精" not in replies[0]
    await drain(plugin.instance)
    assert isinstance(event.sent[-1], Record)
    assert song["reference"][1:] in event.sent[-1].file

    plugin.config["replicate_api_token"] = ""
    plugin.config["voices"] = []
    response = await plugin.instance.sing_song_tool(
        event, "https://music.163.com/song?id=123", "冰精"
    )
    assert "歌库" in response and "冰精" not in response
    await drain(plugin.instance)
    assert not plugin.fake.calls
    assert (await plugin.instance.usage.summary())["total_24h"] == 0


async def test_random_sing_draws_one_full_version_per_song_and_records_playback(
    plugin, monkeypatch
):
    monkeypatch.setattr(plugin.main.media, "validate_mp3", check_test_audio)
    instance = plugin.instance
    clip = (await add_stored(plugin, full_song=False))["song"]
    first = (await add_stored(plugin, full_song=True))["song"]
    await add_stored(plugin, full_song=True, voice="另一种音色")
    second = (await add_stored(plugin, title="稻香", full_song=True))["song"]
    await add_stored(plugin, title="只有片段", full_song=False)
    await add_stored(plugin, title="未标注的旧曲")
    plugin.request.payload = {"reference": clip["reference"]}
    assert (await plugin.route("library/default")())["is_default"]
    plugin.config["full_song"] = False

    def choose(tracks):
        assert [track.reference for track in tracks] == [
            first["reference"],
            second["reference"],
        ]
        return tracks[0]

    monkeypatch.setattr(plugin.main, "choice", choose)
    event = Event("/随机点歌")
    (reply,) = await collect(instance.command_random_sing(event))
    assert "晴天" in reply and "整首" in reply and "冰精" not in reply
    await drain(instance)
    (audio,) = event.sent
    assert isinstance(audio, Record) and first["reference"][1:] in audio.file
    (record,) = (await plugin.route("history/list")())["records"]
    assert record["query"] == "/随机点歌" and record["source"] == "command"
    assert record["status"] == "stored" and record["delivery"] == "sent"
    assert record["song"]["reference"] == first["reference"]
    assert not plugin.fake.calls
    assert (await instance.usage.summary())["total_24h"] == 0


async def test_random_sing_only_plays_clips_on_request_in_allowed_chats(
    plugin, monkeypatch
):
    monkeypatch.setattr(plugin.main.media, "validate_mp3", check_test_audio)
    instance = plugin.instance
    default = Event("/随机点歌", group="999")
    assert await collect(instance.command_random_sing(default)) == []

    plugin.config["open_library_to_all_groups"] = True
    clip = (await add_stored(plugin, full_song=False))["song"]
    (reply,) = await collect(instance.command_random_sing(default))
    assert "没有可播放的整首" in reply
    assert not default.sent and not instance._tasks

    await add_stored(plugin, full_song=True)
    event = Event("/随机点歌 片段", group="999")
    (reply,) = await collect(instance.command_random_sing(event))
    assert "晴天" in reply and "片段" in reply
    await drain(instance)
    (audio,) = event.sent
    assert isinstance(audio, Record) and clip["reference"][1:] in audio.file
    assert not plugin.fake.calls


async def test_library_lists_and_disambiguates_recordings(plugin, monkeypatch):
    monkeypatch.setattr(plugin.main.media, "validate_mp3", check_test_audio)
    first = (await add_stored(plugin))["song"]
    other = (await add_stored(plugin, artist="另一位歌手"))["song"]
    assert (first["number"], other["number"]) == (1, 2)
    event = Event("/点歌 晴天")
    replies = await collect(plugin.instance.command_sing(event))
    assert "#1 《晴天》" in replies[0] and "#2 《晴天》" in replies[0]
    assert "冰精" not in replies[0]
    assert not event.sent and not plugin.fake.calls

    assert await collect(plugin.instance.command_library(Event("/歌库"))) == [
        "#1 晴天\n#2 晴天"
    ]
    event.message_str = "/歌库 周杰伦"
    assert await collect(plugin.instance.command_library(event)) == ["#1 晴天"]
    selection = Event("/点歌 #2", sender="43")
    replies = await collect(plugin.instance.command_sing(selection))
    assert "另一位歌手" in replies[0]
    await drain(plugin.instance)
    assert isinstance(selection.sent[-1], Record)
    assert other["reference"][1:] in selection.sent[-1].file

    missing = Event("/点歌 #99")
    assert "没有匹配" in (await collect(plugin.instance.command_sing(missing)))[0]
    assert not plugin.instance._tasks and not plugin.fake.calls

    instance = plugin.instance
    matches = json.loads(await instance.list_stored_songs_tool(event, "晴天"))
    assert matches["total"] == 2
    assert all("voice" not in song for song in matches["songs"])
    candidates = json.loads(await instance.confirm_song_tool(event, "晴天"))
    assert len(candidates["candidates"]) == 2
    assert all("voice" not in song for song in candidates["candidates"])
    assert (
        json.loads(await instance.list_stored_songs_tool(event, "冰精"))["total"] == 0
    )
    assert (
        "没有匹配" in (await collect(instance.command_library(Event("/歌库 冰精"))))[0]
    )
    plugin.config["allow_private"] = True
    private = Event(group="")
    private_matches = json.loads(await instance.list_stored_songs_tool(private, "冰精"))
    assert [song["voice"] for song in private_matches["songs"]] == ["冰精", "冰精"]
    assert "歌库" in await plugin.instance.sing_song_tool(event, other["reference"])
    await drain(plugin.instance)
    assert other["reference"][1:] in event.sent[-1].file
    assert (
        await collect(plugin.instance.command_library(Event("/歌库", group="999")))
        == []
    )


async def test_library_default_packs_many_tracks_into_one_png(plugin, monkeypatch):
    plugin.config.pop("library_image_enabled")
    monkeypatch.setattr(plugin.main.media, "validate_mp3", check_test_audio)
    for number in range(1, 37):
        title = f"曲目 {number}"
        if number == 5:
            title = "那些年我们一起听过的歌（深夜电台现场版）"
        stored = await add_stored(plugin, title=title, full_song=True)
        assert stored["song"]["number"] == number

    render = Mock(wraps=plugin.main.library_image.render_list)
    monkeypatch.setattr(plugin.main.library_image, "render_list", render)
    event = Event("/歌库")
    assert await collect(plugin.instance.command_library(event)) == []
    [reply] = event.sent
    assert isinstance(reply, Image)
    with PILImage.open(BytesIO(reply.data)) as png:
        assert png.format == "PNG"
        assert png.height < 1400
        png.verify()
    render.assert_called_once()
    rows, offset = render.call_args.args
    assert offset == 0
    assert [reference for reference, _, _ in rows] == [f"#{n}" for n in range(1, 37)]

    lookup = Event("/歌库 #36")
    render.reset_mock()
    assert await collect(plugin.instance.command_library(lookup)) == []
    render.assert_called_once_with(
        [("#36", "曲目 36", "整首")], 0, shorten_titles=True, caption=""
    )
    assert len(lookup.sent) == 1 and isinstance(lookup.sent[0], Image)


async def test_library_only_paginates_above_100_matches(plugin, monkeypatch, tmp_path):
    plugin.config["library_image_enabled"] = True
    titles = [f"收藏曲目 {number}" for number in range(1, 101)]
    titles.extend(("收藏加曲一", "收藏加曲二", "其他歌曲"))
    songs = [
        plugin.main.library.StoredSong(
            id=f"{number:016x}",
            path=tmp_path / f"{number}.mp3",
            title=title,
            artist="",
            voice="",
            netease_id="",
            created_at_ns=number,
            full_song=True,
            number=number,
            version_number=1,
        )
        for number, title in enumerate(titles, 1)
    ]
    load = AsyncMock(return_value=songs)
    monkeypatch.setattr(plugin.instance, "_library_songs_with_titles", load)
    render = Mock(wraps=plugin.main.library_image.render_list)
    monkeypatch.setattr(plugin.main.library_image, "render_list", render)
    command = plugin.instance.command_library

    exact = Event("/歌库 收藏曲目")
    assert await collect(command(exact)) == []
    [reply] = exact.sent
    with PILImage.open(BytesIO(reply.data)) as png:
        assert png.format == "PNG"
        png.verify()
    assert len(render.call_args.args[0]) == 100
    assert render.call_args.kwargs["caption"] == ""

    first = Event("/歌库")
    assert await collect(command(first)) == ["下一页  /歌库 2"]
    assert len(first.sent) == 1
    assert [row[0] for row in render.call_args.args[0]] == [
        f"#{number}" for number in range(1, 101)
    ]
    assert render.call_args.kwargs["caption"] == "103 首曲目 · 第 1/2 页"
    next_page = Event("/歌库 2")
    assert await collect(command(next_page)) == ["上一页  /歌库 1"]
    assert [row[0] for row in render.call_args.args[0]] == ["#101", "#102", "#103"]
    assert len(next_page.sent) == 1

    filtered_first = Event("/歌库 收藏")
    assert await collect(command(filtered_first)) == ["下一页  /歌库 收藏 2"]
    second = Event("/歌库 收藏 2")
    assert await collect(command(second)) == ["上一页  /歌库 收藏 1"]
    assert [row[0] for row in render.call_args.args[0]] == ["#101", "#102"]
    assert render.call_args.kwargs["caption"] == "102 首曲目 · 第 2/2 页"
    assert len(second.sent) == 1

    for page_number in (0, 3):
        invalid = Event(f"/歌库 收藏 {page_number}")
        assert await collect(command(invalid)) == [
            "当前结果共 102 首，请输入 1 到 2 之间的页码。"
        ]
        assert not invalid.sent

    plugin.config["library_image_enabled"] = False
    text = Event("/歌库 收藏 2")
    assert await collect(command(text)) == [
        "#101 收藏加曲一（整首）\n#102 收藏加曲二（整首）",
        "102 首曲目 · 第 2/2 页\n上一页  /歌库 收藏 1",
    ]
    assert not text.sent
    numeric_match = "\n".join(await collect(command(Event("/歌库 收藏曲目 2"))))
    assert numeric_match.splitlines()[0] == "#2 收藏曲目 2（整首）"
    assert "页" not in numeric_match

    load.return_value = songs[:100]
    numeric_match = "\n".join(await collect(command(Event("/歌库 2"))))
    assert numeric_match.splitlines()[0] == "#2 收藏曲目 2（整首）"
    assert "页" not in numeric_match


async def test_library_categories_follow_the_default_playback_version(
    plugin, monkeypatch
):
    plugin.config["library_image_enabled"] = False
    monkeypatch.setattr(plugin.main.media, "validate_mp3", check_test_audio)
    await add_stored(plugin, full_song=True)
    clip = (await add_stored(plugin, full_song=False))["song"]
    await add_stored(plugin, title="稻香", full_song=False)
    await add_stored(plugin, title="整曲")
    command = plugin.instance.command_library

    assert await collect(command(Event("/歌库 整曲 周杰伦"))) == ["#1 晴天（整首）"]
    assert await collect(command(Event("/歌库 整首 #1"))) == ["#1 晴天（整首）"]
    assert await collect(command(Event("/歌库 片段"))) == ["#2 稻香（片段）"]
    assert await collect(command(Event("/歌库 全部 整曲"))) == ["#3 整曲"]

    plugin.request.payload = {"reference": clip["reference"], "enabled": True}
    assert (await plugin.route("library/default")())["is_default"]
    assert await collect(command(Event("/歌库 片段 #1"))) == ["#1 晴天（片段）"]
    assert await collect(command(Event("/歌库 整曲"))) == ["整曲分类没有匹配的歌曲。"]


async def test_library_category_pagination_keeps_the_category_and_search(
    plugin, monkeypatch
):
    plugin.config["library_image_enabled"] = True
    monkeypatch.setattr(plugin.main.media, "validate_mp3", check_test_audio)
    monkeypatch.setattr(plugin.main, "LIBRARY_COMMAND_PAGE_SIZE", 2)
    await add_stored(plugin, title="收藏片段", full_song=False)
    for title in ("收藏一", "收藏二", "收藏三", "其他歌曲"):
        await add_stored(plugin, title=title, full_song=True)
    render = Mock(wraps=plugin.main.library_image.render_list)
    monkeypatch.setattr(plugin.main.library_image, "render_list", render)
    command = plugin.instance.command_library

    event = Event("/歌库 整曲 收藏 2")
    assert await collect(command(event)) == ["上一页  /歌库 整曲 收藏 1"]
    assert len(event.sent) == 1 and isinstance(event.sent[0], Image)
    render.assert_called_once_with(
        [("#4", "收藏三", "整首")],
        0,
        shorten_titles=True,
        caption="整曲 · 3 首曲目 · 第 2/2 页",
    )

    plugin.config["library_image_enabled"] = False
    event = Event("/歌库 整曲 收藏")
    assert await collect(command(event)) == [
        "#2 收藏一（整首）\n#3 收藏二（整首）",
        "整曲 · 3 首曲目 · 第 1/2 页\n下一页  /歌库 整曲 收藏 2",
    ]


async def test_library_title_shortening_can_be_turned_off(plugin, monkeypatch):
    plugin.config["library_image_enabled"] = True
    title = "那些年我们在晚风里一起听过的歌曲" * 4
    track = plugin.main.library.StoredSong(
        id="0000000000000001",
        path=Path("sample.mp3"),
        title=title,
        artist="",
        voice="",
        netease_id="",
        created_at_ns=1,
        full_song=True,
        number=1,
        version_number=1,
    )
    monkeypatch.setattr(
        plugin.instance, "_library_songs_with_titles", AsyncMock(return_value=[track])
    )
    state = await plugin.route("state")()
    assert state["settings"]["library_shorten_titles"] is True

    renderer = plugin.main.library_image
    draw = Mock(wraps=renderer._draw_column)
    monkeypatch.setattr(renderer, "_draw_column", draw)
    event = Event(f"/歌库 {title}")
    assert await collect(plugin.instance.command_library(event)) == []
    assert len(event.sent) == 1
    [shortened] = draw.call_args.args[1][0].title_lines
    assert shortened.endswith("...")
    assert title.startswith(shortened.removesuffix("..."))

    plugin.request.payload = {
        "revision": state["revision"],
        "changes": {"library_shorten_titles": False},
    }
    saved = await plugin.route("settings/save")()
    assert saved["settings"]["library_shorten_titles"] is False
    assert plugin.config.saved["library_shorten_titles"] is False

    event = Event(f"/歌库 {title}")
    assert await collect(plugin.instance.command_library(event)) == []
    assert len(event.sent) == 1
    wrapped = draw.call_args.args[1][0]
    assert len(wrapped.title_lines) > 1
    assert "".join(wrapped.title_lines) == title
    assert wrapped.height == len(wrapped.title_lines) * renderer._ROW_HEIGHT

    plugin.config.update(library_image_enabled=False, library_shorten_titles=True)
    assert await collect(plugin.instance.command_library(event)) == [
        f"#1 {title}（整首）"
    ]


def test_wrapped_library_titles_keep_both_columns_on_the_same_grid(plugin, monkeypatch):
    renderer = plugin.main.library_image
    draw = Mock(wraps=renderer._draw_column)
    monkeypatch.setattr(renderer, "_draw_column", draw)
    title = "那些年我们在晚风里一起听过的歌曲" * 3
    rows = [
        (f"#{number}", title if number == 2 else "晴天", "整首")
        for number in range(1, 15)
    ]
    png, count = renderer.render_list(rows, shorten_titles=False)
    assert count == len(rows)
    assert draw.call_count == 2

    rule = ImageColor.getrgb(renderer._RULE)
    with PILImage.open(BytesIO(png)) as image:
        bottom = image.height - renderer._FOOTER_HEIGHT
        expected = list(
            range(
                renderer._ROWS_TOP + renderer._ROW_HEIGHT,
                bottom + 1,
                renderer._ROW_HEIGHT,
            )
        )
        for column in draw.call_args_list:
            left = column.args[2]
            gridlines = [
                y
                for y in range(renderer._ROWS_TOP, bottom + 1)
                if image.getpixel((left + 3, y)) == rule
            ]
            assert gridlines == expected


async def test_library_page_can_disable_image_replies(plugin, monkeypatch):
    plugin.config["library_image_enabled"] = True
    monkeypatch.setattr(plugin.main.media, "validate_mp3", check_test_audio)
    await add_stored(plugin, full_song=False)
    state = await plugin.route("state")()
    assert state["settings"]["library_image_enabled"] is True
    plugin.request.payload = {
        "revision": state["revision"],
        "changes": {"library_image_enabled": False},
    }
    saved = await plugin.route("settings/save")()
    assert saved["settings"]["library_image_enabled"] is False
    assert plugin.config.saved["library_image_enabled"] is False

    render = Mock()
    monkeypatch.setattr(plugin.main.library_image, "render_list", render)
    event = Event("/歌库 晴天")
    [reply] = await collect(plugin.instance.command_library(event))
    assert reply == "#1 晴天（片段）"
    assert reply.use_t2i_ is False
    assert not event.sent
    render.assert_not_called()


async def test_library_render_failure_falls_back_to_text(plugin, monkeypatch, tmp_path):
    plugin.config["library_image_enabled"] = True
    monkeypatch.setattr(plugin.main.media, "validate_mp3", check_test_audio)
    await add_stored(plugin)
    monkeypatch.setattr(plugin.main.library_image, "_ASSETS", tmp_path / "missing")

    event = Event("/歌库")
    [reply] = await collect(plugin.instance.command_library(event))
    assert reply == "#1 晴天"
    assert reply.use_t2i_ is False
    assert not event.sent


async def test_library_sends_overflow_in_order_and_falls_back_for_unsent_rows(
    plugin, monkeypatch
):
    plugin.config["library_image_enabled"] = True
    monkeypatch.setattr(plugin.main.media, "validate_mp3", check_test_audio)
    renderer = plugin.main.library_image
    limit = renderer._ROWS_TOP + renderer._FOOTER_HEIGHT + 2 * renderer._ROW_HEIGHT
    monkeypatch.setattr(renderer, "_MAX_HEIGHT", limit)
    render = Mock(wraps=renderer.render_list)
    monkeypatch.setattr(renderer, "render_list", render)
    for number in range(1, 18):
        await add_stored(plugin, title=f"曲目 {number}", full_song=True)

    complete = Event("/歌库")
    assert await collect(plugin.instance.command_library(complete)) == []
    expected_offsets = [0, 4, 8, 10, 12, 14, 16]
    assert [attempt.args[1] for attempt in render.call_args_list] == expected_offsets
    assert len(complete.sent) == len(expected_offsets)
    for reply in complete.sent:
        assert isinstance(reply, Image)
        with PILImage.open(BytesIO(reply.data)) as png:
            assert png.height <= limit

    event = Event("/歌库")
    send = AsyncMock(side_effect=[None, RuntimeError("image refused")])
    monkeypatch.setattr(event, "send", send)
    replies = await collect(plugin.instance.command_library(event))
    assert "\n".join(replies).splitlines() == [
        f"#{number} 曲目 {number}（整首）" for number in range(5, 18)
    ]
    assert all(reply.use_t2i_ is False for reply in replies)
    assert send.await_count == 2
    assert all(
        isinstance(sent.args[0].chain[0], Image) for sent in send.await_args_list
    )


async def test_song_remark_updates_playback_and_lists_until_cleared(
    plugin, monkeypatch
):
    monkeypatch.setattr(plugin.main.media, "validate_mp3", check_test_audio)
    plugin.config.update(library_only=True, sing_stored_reply="{title} · {track}")
    instance = plugin.instance
    whole = (await add_stored(plugin, full_song=True, netease_id="123"))["song"]
    clip = (await add_stored(plugin, full_song=False, netease_id="123"))["song"]
    other = (await add_stored(plugin, title="稻香"))["song"]
    revision = (await plugin.route("library/list")())["revision"]
    remark = plugin.route("library/remark")
    plugin.request.payload = {"reference": clip["reference"], "remark": "  晚安曲  "}
    with monkeypatch.context() as patch:
        patch.setattr(plugin.request, "username", "")
        assert (await remark())["status"] == 401
    assert await remark() == {"recording": whole["recording"], "remark": "晚安曲"}
    assert (await plugin.route("library/list")())["revision"] != revision

    for invalid in (None, "字" * 81, "多\n行"):
        plugin.request.payload["remark"] = invalid
        assert (await remark())["status"] == 400
    plugin.request.payload = {"reference": "#0000000000000000", "remark": "晚安曲"}
    assert (await remark())["status"] == 404

    instance.library = type(instance.library)(instance.library.root)
    songs = {
        song["reference"]: song
        for song in (await plugin.route("library/list")())["songs"]
    }
    for original in (whole, clip):
        assert songs[original["reference"]] == {
            **original,
            "title": "晚安曲",
            "original_title": "晴天",
            "remark": "晚安曲",
        }
    assert songs[other["reference"]] == other

    for keyword in ("晴天", "晚安", "晚安曲 周杰伦"):
        assert await collect(instance.command_library(Event(f"/歌库 {keyword}"))) == [
            "#1 晚安曲（整首）"
        ]
        listed = json.loads(await instance.list_stored_songs_tool(Event(), keyword))
        assert [song["title"] for song in listed["songs"]] == ["晚安曲", "晚安曲"]
    candidates = json.loads(await instance.confirm_song_tool(Event(), "晚安曲"))
    assert candidates["candidates"][0]["title"] == "晚安曲"

    for query in ("晴天", "晚安曲", "晚安曲 周杰伦", "#1"):
        event = Event(f"/点歌 {query}")
        assert await collect(instance.command_sing(event)) == [
            "晚安曲 · 《晚安曲》 — 周杰伦 · 整首"
        ]
        await drain(instance)
        assert whole["reference"][1:] in event.sent[-1].file
    assert "《晚安曲》" in await instance.sing_song_tool(Event(), "晚安曲")
    await drain(instance)

    plugin.request.payload = {"reference": whole["reference"], "remark": "  "}
    assert (await remark())["remark"] == ""
    assert await collect(instance.command_library(Event("/歌库 晴天"))) == [
        "#1 晴天（整首）"
    ]
    assert await collect(instance.command_sing(Event("/点歌 #1"))) == [
        "晴天 · 《晴天》 — 周杰伦 · 整首"
    ]
    assert await collect(instance.command_sing(Event("/点歌 晚安曲"))) == [
        plugin.main.LIBRARY_MISS
    ]
    await drain(instance)
    assert not plugin.fake.calls


async def test_legacy_songs_get_persistent_numbers_concurrently(plugin, monkeypatch):
    monkeypatch.setattr(plugin.main.media, "validate_mp3", check_test_audio)
    catalog = plugin.instance.library
    old = catalog.new_song({"title": "旧歌"})
    old.path.parent.mkdir(parents=True)
    old.path.write_bytes(b"ID3fake")
    old.path.with_name("track.json").write_text(
        json.dumps({"title": old.title}), encoding="utf-8"
    )

    another_catalog = type(catalog)(catalog.root)
    for tracks in await asyncio.gather(catalog.songs(), another_catalog.songs()):
        assert [(song.id, song.number) for song in tracks] == [(old.id, 1)]
    assert (await add_stored(plugin, title="1989"))["song"]["number"] == 2

    plugin.instance.library = another_catalog
    assert await collect(plugin.instance.command_library(Event("/歌库"))) == [
        "#1 旧歌\n#2 1989"
    ]
    listed = json.loads(await plugin.instance.list_stored_songs_tool(Event()))
    assert [song["number"] for song in listed["songs"]] == [1, 2]
    numeric_title = Event("/点歌 1989")
    assert "《1989》" in (await collect(plugin.instance.command_sing(numeric_title)))[0]
    await drain(plugin.instance)
    assert isinstance(numeric_title.sent[-1], Record)


async def test_migrate_legacy_version_numbers_before_the_first_import(
    plugin, monkeypatch
):
    monkeypatch.setattr(plugin.main.media, "validate_mp3", check_test_audio)
    instance = plugin.instance
    catalog = instance.library
    fields = {"title": "晴天", "artist": "周杰伦", "netease_id": "123"}
    clip = catalog.new_song(fields, origin="upload")
    whole = catalog.new_song(fields, origin="upload", full_song=True)
    other = catalog.new_song({"title": "雨天"})
    for track in (clip, whole, other):
        track.path.parent.mkdir(parents=True)
        track.path.write_bytes(b"ID3fake")
        catalog._write_track(track, track.path.parent)
    db_path = catalog.root / "song_numbers.sqlite3"
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute(
            "CREATE TABLE song_numbers (number INTEGER PRIMARY KEY, song_id TEXT NOT NULL UNIQUE)"
        )
        db.executemany(
            "INSERT INTO song_numbers VALUES (?, ?)",
            [(3, clip.id), (7, whole.id), (5, other.id), (9, "0000000000000000")],
        )

    new_version = (await add_stored(plugin, **fields, full_song=True))["song"]
    new_recording = (await add_stored(plugin, title="稻香"))["song"]
    assert (new_version["number"], new_version["version_number"]) == (3, 3)
    assert (new_recording["number"], new_recording["version_number"]) == (10, 1)

    instance.library = type(catalog)(catalog.root)
    recordings = {
        song.reference: (song.number, song.version_number)
        for song in await instance.library.songs()
    }
    assert recordings[clip.reference] == (3, 1)
    assert recordings[whole.reference] == (3, 2)
    assert recordings[other.reference] == (5, 1)
    assert await collect(instance.command_library(Event("/歌库"))) == [
        "#3 晴天（整首）\n#5 雨天\n#10 稻香"
    ]
    assert await collect(instance.command_sing(Event("/点歌 #7"))) == [
        plugin.main.LIBRARY_MISS
    ]


async def test_library_renumber_keeps_first_version_time_and_playback(
    plugin, monkeypatch
):
    monkeypatch.setattr(plugin.main.media, "validate_mp3", check_test_audio)
    monkeypatch.setattr(
        plugin.main.library, "time_ns", Mock(side_effect=[10, 30, 20, 40, 50])
    )
    removed = (await add_stored(plugin, title="已删除"))["song"]
    later = (await add_stored(plugin, title="稻香"))["song"]
    original = (await add_stored(plugin, netease_id="123", full_song=False))["song"]
    preferred = (await add_stored(plugin, netease_id="123", full_song=True))["song"]
    plugin.request.payload = {"reference": preferred["reference"]}
    assert (await plugin.route("library/default")())["is_default"]
    plugin.request.payload["remark"] = "晚安曲"
    assert (await plugin.route("library/remark")())["remark"] == "晚安曲"
    for song in (removed, original):
        reference = song["reference"]
        plugin.request.payload = {"reference": reference}
        assert (await plugin.route("library/delete")()) == {"reference": reference}

    before = await plugin.route("library/list")()
    renumber = plugin.route("library/renumber")
    plugin.request.payload = {"confirmed": "true"}
    assert (await renumber())["status"] == 400
    plugin.request.payload = {"confirmed": True}
    with monkeypatch.context() as patch:
        patch.setattr(plugin.request, "username", "")
        assert (await renumber())["status"] == 401

    catalog = plugin.instance.library
    with closing(sqlite3.connect(catalog.root / "song_numbers.sqlite3")) as db, db:
        db.execute(
            "CREATE TRIGGER fail_renumber BEFORE INSERT ON recording_numbers "
            "BEGIN SELECT RAISE(ABORT, 'test failure'); END"
        )
        assert (await renumber())["status"] == 500
        assert await plugin.route("library/list")() == before
        db.execute("DROP TRIGGER fail_renumber")

    result = await renumber()
    assert result["count"] == 2
    assert result["revision"] != before["revision"]
    assert (await renumber())["songs"] == result["songs"]
    instance = plugin.instance
    instance.library = type(catalog)(catalog.root)
    songs = {
        song["reference"]: song
        for song in (await plugin.route("library/list")())["songs"]
    }
    assert songs[later["reference"]] == {**later, "number": 2}
    assert songs[preferred["reference"]] == {
        **preferred,
        "number": 1,
        "title": "晚安曲",
        "remark": "晚安曲",
        "is_default": True,
    }
    assert await collect(instance.command_library(Event("/歌库"))) == [
        "#1 晚安曲（整首）\n#2 稻香"
    ]
    event = Event("/点歌 #1")
    assert "《晚安曲》" in (await collect(instance.command_sing(event)))[0]
    await drain(instance)
    assert preferred["reference"][1:] in event.sent[-1].file
    assert (await add_stored(plugin, title="新歌"))["song"]["number"] == 3


async def test_library_renumber_uses_legacy_file_times(plugin):
    catalog = plugin.instance.library
    newer = catalog.new_song({"title": "后点的歌"})
    earlier = catalog.new_song({"title": "先点的歌"})
    for song, second in ((newer, 1_700_000_020), (earlier, 1_700_000_010)):
        song.path.parent.mkdir(parents=True)
        song.path.write_bytes(b"ID3fake")
        info = song.path.with_name("track.json")
        info.write_text(json.dumps({"title": song.title}), encoding="utf-8")
        for path in (song.path, info):
            os.utime(path, (second, second))
    with closing(sqlite3.connect(catalog.root / "song_numbers.sqlite3")) as db, db:
        db.execute(
            "CREATE TABLE song_numbers (number INTEGER PRIMARY KEY, song_id TEXT NOT NULL UNIQUE)"
        )
        db.executemany(
            "INSERT INTO song_numbers VALUES (?, ?)",
            [(7, newer.id), (9, earlier.id), (99, "0000000000000000")],
        )

    plugin.request.payload = {"confirmed": True}
    result = await plugin.route("library/renumber")()
    assert {song["reference"]: song["number"] for song in result["songs"]} == {
        earlier.reference: 1,
        newer.reference: 2,
    }


async def test_library_only_blocks_online_generation_on_a_miss(plugin):
    plugin.config["library_only"] = True
    response = await plugin.instance.sing_song_tool(Event(), "晴天")
    assert "歌库里没有匹配" in response
    assert not plugin.fake.calls


async def test_all_groups_can_play_the_library_without_upgrading_clips(
    plugin, monkeypatch
):
    plugin.config.update(
        open_library_to_all_groups=True,
        allowed_group_ids=[],
        admin_qq_ids=["42"],
        full_song=True,
    )
    monkeypatch.setattr(plugin.main.media, "validate_mp3", check_test_audio)
    song = (await add_stored(plugin, full_song=False))["song"]
    instance = plugin.instance
    member = Event("/歌库 周杰伦", group="999", sender="43")
    assert await collect(instance.command_library(member)) == ["#1 晴天（片段）"]
    listed = json.loads(await instance.list_stored_songs_tool(member, "晴天"))
    assert [entry["reference"] for entry in listed["songs"]] == [song["reference"]]
    candidates = json.loads(await instance.confirm_song_tool(member, "晴天"))
    assert candidates["candidates"] == listed["songs"]

    member.message_str = "/点歌 晴天"
    admin = Event("/点歌 #1", group="999")
    for event in (member, admin):
        assert "歌库" in (await collect(instance.command_sing(event)))[0]
    ai_request = Event(group="999")
    assert "歌库" in await instance.sing_song_tool(ai_request, song["reference"])
    await drain(instance)
    for event in (member, admin, ai_request):
        assert isinstance(event.sent[-1], Record)
        assert song["reference"][1:] in event.sent[-1].file
    assert not plugin.fake.calls
    assert (await instance.usage.summary())["total_24h"] == 0


async def test_open_library_keeps_generation_in_whitelisted_groups(plugin, monkeypatch):
    plugin.config.update(open_library_to_all_groups=True, admin_qq_ids=["42"])
    instance = plugin.instance
    candidates = AsyncMock(return_value=[])
    monkeypatch.setattr(instance.singer, "candidates", candidates)
    miss = plugin.main.LIBRARY_MISS
    for sender in ("42", "43"):
        outsider = Event("/点歌 晴天", group="999", sender=sender)
        assert await collect(instance.command_sing(outsider)) == [miss]
        assert await instance.sing_song_tool(outsider, "晴天") == miss
        assert "没有匹配" in await instance.confirm_song_tool(outsider, "晴天")
    candidates.assert_not_awaited()
    assert not instance._tasks

    listed = Event("/点歌 晴天", group="123", sender="43")
    assert "收到" in (await collect(instance.command_sing(listed)))[0]
    await drain(instance)
    assert plugin.fake.calls == [("晴天", "xue", {})]


async def test_import_rejects_invalid_and_duplicate_audio(plugin, monkeypatch):
    async def reject_audio(path, *, expected_seconds=None):
        raise plugin.main.media.MediaError("无法读取该 MP3")

    monkeypatch.setattr(plugin.main.media, "validate_mp3", reject_audio)
    assert (await add_stored(plugin))["status"] == 400
    assert not list(plugin.instance.library.root.iterdir())
    assert (await add_stored(plugin, audio_base64="!"))["status"] == 400

    monkeypatch.setattr(plugin.main.media, "validate_mp3", check_test_audio)
    assert "song" in await add_stored(plugin)
    assert (await add_stored(plugin))["status"] == 409


async def test_flowbee_admin_preload_uses_saved_settings_and_enters_library(
    plugin, monkeypatch
):
    received = []
    started = asyncio.Event()
    finish = asyncio.Event()

    async def wait_for_result(session, headers, payload):
        received.append((headers, payload))
        started.set()
        await finish.wait()
        return {}

    async def session():
        return None

    monkeypatch.setenv("FLOWBEE_API_KEY", "test-flowbee-key")
    monkeypatch.setattr(plugin.instance.singer, "session", session)
    monkeypatch.setattr(plugin.main.flowbee, "_wait_for_result", wait_for_result)
    monkeypatch.setattr(
        plugin.main.flowbee, "_download", AsyncMock(return_value=b"ID3fake")
    )
    monkeypatch.setattr(plugin.main.media, "ffmpeg_path", lambda: "ffmpeg")
    monkeypatch.setattr(plugin.main.media, "validate_mp3", check_test_audio)
    plugin.config.update(
        library_only=True,
        flowbee_voice=LONG_FLOWBEE_VOICE,
        auto_clip_start=False,
        clip_start=0,
        clip_duration=180,
    )
    plugin.request.payload = {"title": "晴天", "netease_id": "123"}
    assert (await plugin.route("library/generate")())["job"]["status"] == "running"
    await started.wait()
    assert (await plugin.route("library/generate")())["status"] == 409
    assert (await plugin.route("library/list")())["songs"] == []
    finish.set()
    await drain(plugin.instance)

    catalog = await plugin.route("library/list")()
    assert catalog["job"]["status"] == "succeeded"
    assert catalog["songs"] == [catalog["job"]["song"]]
    assert catalog["songs"][0]["voice"] == LONG_FLOWBEE_VOICE
    assert received[0][1]["voice"] == LONG_FLOWBEE_VOICE
    assert received[0][1]["model"] == "sing-song"
    assert received[0][1]["duration"] == 180
    assert received[0][1]["url"] == "https://music.163.com/song?id=123"
    assert "test-flowbee-key" not in json.dumps(await plugin.route("state")())
    assert (await plugin.route("library/generate")())["status"] == 409

    first = catalog["songs"][0]
    plugin.request.payload = {
        "reference": first["reference"],
        "title": "尝试覆盖歌名",
        "netease_id": "987",
        "version_name": "带伴奏版",
        "parameters": {
            "clip_start": 6,
            "clip_duration": 30,
            "pitch": -4,
            "pitch_mode": "female-to-male",
            "instrumental_volume": -8,
            "backup_vocals_volume": -18,
        },
    }
    alternative = (await plugin.route("library/generate")())["job"]
    await drain(plugin.instance)
    second = alternative["song"]
    assert second["reference"] != first["reference"]
    assert second["recording"] == first["recording"]
    assert second["title"] == "晴天" and second["netease_id"] == "123"
    assert second["version_name"] == "带伴奏版"
    assert second["parameters"] == {
        "full_song": False,
        **plugin.request.payload["parameters"],
    }
    assert (
        received[-1][1]["start"] == 6 and received[-1][1]["instrumental_volume"] == -8
    )
    assert len((await plugin.route("library/list")())["songs"]) == 2
    plugin.request.payload["version_name"] = "同一组参数的另一个名字"
    assert (await plugin.route("library/generate")())["status"] == 409

    plugin.config.update(
        full_song=True,
        auto_clip_start=True,
        flowbee_voice="其他音色",
        pitch=12,
        instrumental_volume=-40,
    )
    plugin.request.payload = {"reference": second["reference"]}
    assert (await plugin.route("library/regenerate")())["job"]["replacing"]
    await drain(plugin.instance)
    assert received[1][1] == received[2][1]
    regenerated = (await plugin.route("library/progress")())["job"]["song"]
    assert regenerated["audio_revision"] != second["audio_revision"]
    assert regenerated == {**second, "audio_revision": regenerated["audio_revision"]}

    plugin.request.payload = {
        "reference": second["reference"],
        "parameters": {"pitch": -24},
    }
    adjusted = (await plugin.route("library/regenerate")())["job"]
    await drain(plugin.instance)
    sent = received[-1][1]
    assert (sent["pitch"], sent["pitch_mode"]) == (-24, "no-change")
    assert adjusted["song"]["number"] == second["number"]
    assert adjusted["song"]["parameters"]["pitch_mode"] == "no-change"


async def test_replicate_library_version_reuses_saved_parameters(plugin, monkeypatch):
    monkeypatch.setattr(plugin.main.media, "validate_mp3", check_test_audio)
    monkeypatch.setattr(plugin.main.media, "ffmpeg_path", lambda: "ffmpeg")
    instance = plugin.instance
    sing = AsyncMock(wraps=instance.singer.sing)
    monkeypatch.setattr(instance.singer, "sing", sing)
    original = (await add_stored(plugin, netease_id="123"))["song"]
    plugin.config.update(
        generation_provider="flowbee", replicate_model_version="0" * 64
    )
    plugin.request.payload = {
        "reference": original["reference"],
        "provider": "replicate",
        "voice": "xue",
        "parameters": {"pitch": -7, "clip_duration": 22, "instrumental_volume": -12},
    }
    job = (await plugin.route("library/generate")())["job"]
    await drain(instance)
    song = job["song"]
    assert song["provider"] == "replicate" and song["voice_name"] == "xue"
    assert song["recording"] == original["recording"]
    assert "model_url" not in json.dumps(song)
    used, query, voice = sing.await_args.args
    assert query == "https://music.163.com/song?id=123"
    assert (
        used.generation_provider == "replicate"
        and used.replicate_model_version == "0" * 64
    )
    assert (used.pitch, used.clip_duration, used.instrumental_volume) == (-7, 22, -12)
    assert voice.name == "xue"

    plugin.config.update(replicate_model_version="1" * 64, voices=[], pitch=10)
    plugin.request.payload = {"reference": song["reference"]}
    assert (await plugin.route("library/regenerate")())["job"]["replacing"]
    await drain(instance)
    assert (await plugin.route("library/progress")())["job"]["status"] == "succeeded"
    reused, repeated_query, repeated_voice = sing.await_args.args
    assert song["parameters"] == plugin.main.library.version_parameters(reused)
    assert (repeated_query, repeated_voice) == (query, voice)


async def test_library_main_number_plays_the_selected_default(plugin, monkeypatch):
    monkeypatch.setattr(plugin.main.media, "validate_mp3", AsyncMock())
    instance = plugin.instance
    clip = (await add_stored(plugin, netease_id="123", full_song=False))["song"]
    whole = (await add_stored(plugin, netease_id="123", full_song=True))["song"]
    assert (clip["number"], clip["version_number"]) == (1, 1)
    assert (whole["number"], whole["version_number"]) == (1, 2)
    plugin.config["full_song"] = True
    assert await collect(instance.command_library(Event("/歌库"))) == [
        "#1 晴天（整首）"
    ]
    first_play = Event("/点歌 #1")
    assert "整首" in (await collect(instance.command_sing(first_play)))[0]
    await drain(instance)
    assert whole["reference"][1:] in first_play.sent[-1].file

    plugin.request.payload = {"reference": clip["reference"], "enabled": "true"}
    assert (await plugin.route("library/default")())["status"] == 400
    plugin.request.payload["enabled"] = True
    assert (await plugin.route("library/default")())["is_default"]
    instance.library = type(instance.library)(instance.library.root)
    catalog = await plugin.route("library/list")()
    assert [song["reference"] for song in catalog["songs"] if song["is_default"]] == [
        clip["reference"]
    ]
    for command in ("/歌库", "/歌库 #1"):
        assert await collect(instance.command_library(Event(command))) == [
            "#1 晴天（片段）"
        ]

    for query in ("晴天", "晴天 周杰伦", "https://music.163.com/song?id=123", "#1"):
        event = Event(f"/点歌 {query}")
        assert "歌库" in (await collect(instance.command_sing(event)))[0]
        await drain(instance)
        assert clip["reference"][1:] in event.sent[-1].file
    for query in ("#1.2", whole["reference"]):
        assert await collect(instance.command_sing(Event(f"/点歌 {query}"))) == [
            plugin.main.LIBRARY_MISS
        ]
        assert await collect(instance.command_library(Event(f"/歌库 {query}"))) == [
            "歌库没有匹配的歌曲。"
        ]
    assert not plugin.fake.calls

    unrelated = (await add_stored(plugin, netease_id="987", full_song=True))["song"]
    assert unrelated["recording"] != clip["recording"]
    reply = (await collect(instance.command_sing(Event("/点歌 晴天"))))[0]
    assert "多首歌曲" in reply and f"#{unrelated['number']}" in reply
    assert unrelated["number"] == 2

    plugin.request.payload = {"reference": whole["reference"]}
    assert (await plugin.route("library/default")())["is_default"]
    plugin.request.payload = {"reference": clip["reference"], "enabled": False}
    assert not (await plugin.route("library/default")())["is_default"]
    catalog = await plugin.route("library/list")()
    assert [song["reference"] for song in catalog["songs"] if song["is_default"]] == [
        whole["reference"]
    ]
    playback = Event("/点歌 #1")
    assert "整首" in (await collect(instance.command_sing(playback)))[0]
    await drain(instance)
    assert whole["reference"][1:] in playback.sent[-1].file

    plugin.request.payload = {"reference": whole["reference"]}
    assert (await plugin.route("library/delete")())["reference"] == whole["reference"]
    assert await collect(instance.command_library(Event("/歌库 #1"))) == [
        "#1 晴天（片段）"
    ]
    readded = (await add_stored(plugin, netease_id="123", full_song=True))["song"]
    assert readded["reference"] == whole["reference"] and not readded["is_default"]
    assert (readded["number"], readded["version_number"]) == (1, 2)


async def test_library_regeneration_replaces_only_the_selected_audio(
    plugin, monkeypatch
):
    started = asyncio.Event()
    finish = asyncio.Event()
    new_audio = b"ID3replacement"

    async def generate(session, key, track, settings, *, analyzer=None):
        started.set()
        await finish.wait()
        assert (track.netease_id, track.voice) == ("123", "冰精")
        assert settings.full_song and settings.instrumental_volume == -6
        assert settings.backup_vocals_volume == -60
        return plugin.main.flowbee.RenderedSong(
            new_audio, track.title, track.artist, 240, 240
        )

    validate = AsyncMock()
    monkeypatch.setattr(plugin.main.media, "validate_mp3", validate)
    monkeypatch.setattr(plugin.main.media, "ffmpeg_path", lambda: "ffmpeg")
    monkeypatch.setattr(plugin.main.flowbee, "generate", generate)
    monkeypatch.setattr(plugin.instance.singer, "session", AsyncMock())
    monkeypatch.setenv("FLOWBEE_API_KEY", "test-flowbee-key")
    plugin.config.update(
        full_song=False, flowbee_voice="其他音色", instrumental_volume=-6
    )
    catalog = plugin.instance.library
    metadata = {
        "title": "晴天",
        "artist": "周杰伦",
        "voice": "冰精",
        "netease_id": "123",
    }
    clip = await catalog.save_mp3(catalog.new_song(metadata), b"ID3clip")
    original = await catalog.save_mp3(
        catalog.new_song(metadata, full_song=True), b"ID3old"
    )

    plugin.request.payload = {"reference": original.reference}
    job = (await plugin.route("library/regenerate")())["job"]
    assert job["status"] == "running" and job["replacing"] and job["full_song"]
    await asyncio.wait_for(started.wait(), timeout=2)
    try:
        assert original.path.read_bytes() == b"ID3old"
        assert (await plugin.route("library/regenerate")())["status"] == 409
        assert (await plugin.route("library/delete")())["status"] == 409
    finally:
        finish.set()
        await drain(plugin.instance)

    state = await plugin.route("library/list")()
    assert state["job"]["status"] == "succeeded"
    revision = state["job"]["song"]["audio_revision"]
    assert revision != original.audio_revision
    updated = {
        **original.dashboard(),
        "size_bytes": len(new_audio),
        "audio_revision": revision,
    }
    assert state["job"]["song"] == updated
    assert len(state["songs"]) == 2 and updated in state["songs"]
    assert original.path.read_bytes() == new_audio
    assert clip.path.read_bytes() == b"ID3clip"
    assert validate.await_args.kwargs == {"expected_seconds": 240}

    assert await plugin.route("library/delete")() == {"reference": original.reference}
    remaining = await plugin.route("library/list")()
    assert remaining["songs"] == [clip.dashboard()] and remaining["job"] is None
    assert remaining["revision"] != state["revision"]
    assert not original.path.parent.exists()


async def test_library_regeneration_keeps_old_audio_if_new_mp3_is_invalid(
    plugin, monkeypatch
):
    async def validate(path, *, expected_seconds=None):
        if path.read_bytes() != b"ID3fake":
            raise plugin.main.media.MediaError("无法读取该 MP3")

    async def generate(session, key, track, settings, *, analyzer=None):
        assert track.voice == "默认音色" and not settings.full_song
        return plugin.main.flowbee.RenderedSong(b"invalid", track.title, "", 25)

    monkeypatch.setattr(plugin.main.media, "validate_mp3", validate)
    monkeypatch.setattr(plugin.main.media, "ffmpeg_path", lambda: "ffmpeg")
    monkeypatch.setattr(plugin.main.flowbee, "generate", generate)
    monkeypatch.setattr(plugin.instance.singer, "session", AsyncMock())
    monkeypatch.setenv("FLOWBEE_API_KEY", "test-flowbee-key")
    plugin.config.update(full_song=True, flowbee_voice="默认音色")
    original = (await add_stored(plugin, voice=""))["song"]
    track = await plugin.instance.library.get(original["reference"])

    plugin.request.payload = {"reference": original["reference"]}
    assert (await plugin.route("library/regenerate")())["job"]["status"] == "running"
    await drain(plugin.instance)

    state = await plugin.route("library/list")()
    assert state["songs"] == [original]
    assert state["job"]["status"] == "failed"
    assert state["job"]["error"] == "无法读取该 MP3"
    assert track.path.read_bytes() == b"ID3fake"


async def test_library_generations_overlap_and_release_the_failed_slot(
    plugin, monkeypatch
):
    first_id, second_id, third_id = "123", "234", "345"
    releases = {song_id: asyncio.Event() for song_id in (first_id, second_id, third_id)}
    started = asyncio.Queue()

    async def generate(session, key, track, settings, *, analyzer=None):
        song_id = track.netease_id
        await started.put((song_id, settings.pitch, asyncio.current_task()))
        await releases[song_id].wait()
        if song_id == second_id:
            raise plugin.main.flowbee.FlowBeeError("测试生成失败")
        return plugin.main.flowbee.RenderedSong(b"ID3new", track.title, "", 25)

    async def submit(endpoint, song, pitch):
        plugin.request.payload = {
            "reference": song["reference"],
            "parameters": {"pitch": pitch},
        }
        return await plugin.route(endpoint)()

    monkeypatch.setattr(plugin.main.media, "validate_mp3", AsyncMock())
    monkeypatch.setattr(plugin.main.media, "ffmpeg_path", lambda: "ffmpeg")
    monkeypatch.setattr(plugin.main.flowbee, "generate", generate)
    monkeypatch.setattr(plugin.instance.singer, "session", AsyncMock())
    monkeypatch.setenv("FLOWBEE_API_KEY", "test-flowbee-key")

    first = (await add_stored(plugin, title="晴天", netease_id=first_id))["song"]
    second = (await add_stored(plugin, title="雨天", netease_id=second_id))["song"]
    third = (await add_stored(plugin, title="阴天", netease_id=third_id))["song"]
    before = await plugin.route("library/list")()

    try:
        first_job = (await submit("library/regenerate", first, 2))["job"]
        first_source, first_pitch, _ = await asyncio.wait_for(started.get(), timeout=2)
        assert (first_source, first_pitch) == (first_id, 2)

        second_job = (await submit("library/regenerate", second, -3))["job"]
        second_source, second_pitch, second_task = await asyncio.wait_for(
            started.get(), timeout=2
        )
        assert (second_source, second_pitch) == (second_id, -3)
        progress = await plugin.route("library/progress")()
        assert progress["job_limit"] == 2
        assert [job["id"] for job in progress["jobs"]] == [
            second_job["id"],
            first_job["id"],
        ]
        assert all(job["status"] == "running" for job in progress["jobs"])
        running = await plugin.route("library/list")()
        assert running["revision"] != before["revision"]
        assert running["songs"] == before["songs"]

        duplicate = await submit("library/regenerate", first, 9)
        assert duplicate["status"] == 409 and "该版本正在生成" in duplicate["error"]
        assert (await plugin.route("library/delete")())["status"] == 409
        full = await submit("library/generate", third, 5)
        assert full["status"] == 409 and "最多同时生成 2 首" in full["error"]

        releases[second_id].set()
        await asyncio.wait_for(second_task, timeout=2)
        failed = await plugin.route("library/list")()
        assert failed["revision"] != running["revision"]
        assert first_job["status"] == "running" and second_job["status"] == "failed"
        assert second_job["error"] == "测试生成失败"

        copy = (await submit("library/generate", third, 5))["job"]
        third_source, third_pitch, _ = await asyncio.wait_for(started.get(), timeout=2)
        assert (third_source, third_pitch) == (third_id, 5)
        assert not copy["replacing"] and copy["reference"] != third["reference"]
        assert first_job["status"] == copy["status"] == "running"
    finally:
        for release in releases.values():
            release.set()
        await drain(plugin.instance)

    assert first_job["status"] == copy["status"] == "succeeded"
    assert first_job["song"]["number"] == first["number"]
    assert copy["song"]["number"] == third["number"]
    assert copy["song"]["version_number"] == third["version_number"] + 1
    for song, audio in ((first, b"ID3new"), (second, b"ID3fake"), (third, b"ID3fake")):
        track = await plugin.instance.library.get(song["reference"])
        assert track.path.read_bytes() == audio
    assert len((await plugin.route("library/list")())["songs"]) == 4


async def test_library_delete_validates_reference_and_reserves_numbers(
    plugin, monkeypatch
):
    monkeypatch.setattr(plugin.main.media, "validate_mp3", check_test_audio)
    first = (await add_stored(plugin))["song"]
    second = (await add_stored(plugin, title="另一首歌"))["song"]
    plugin.request.payload = {"reference": "#../song_numbers.sqlite3"}
    assert (await plugin.route("library/delete")())["status"] == 404
    assert (await plugin.route("library/regenerate")())["status"] == 404

    plugin.request.payload = {"reference": first["reference"]}
    assert await plugin.route("library/delete")() == {"reference": first["reference"]}
    assert (await plugin.route("library/delete")())["status"] == 404
    assert (await plugin.route("library/list")())["songs"] == [second]
    assert (await add_stored(plugin, title="新歌"))["song"]["number"] == 3


async def test_group_song_can_regenerate_edit_and_select_another_version(
    plugin, monkeypatch, tmp_path
):
    instance = plugin.instance
    calls = []

    async def sing(settings, query, voice, mix=None, *, skip_concurrency_limit=False):
        calls.append((settings, query, voice, mix))
        output = tmp_path / f"take-{len(calls)}.mp3"
        output.write_bytes(f"ID3take-{len(calls)}".encode())
        return plugin.singer.Cover(
            output, "晴天", "周杰伦", voice.label, 20, False, netease_id="123"
        )

    monkeypatch.setattr(instance.singer, "sing", sing)
    monkeypatch.setattr(plugin.main.media, "ffmpeg_path", lambda: "ffmpeg")
    plugin.config.update(clip_start=8, clip_duration=18, pitch=-2)
    assert "已开始" in await instance.sing_song_tool(
        Event(group="123"), "晴天", instrumental_volume=-9
    )
    await drain(instance)
    (original,) = (await plugin.route("library/list")())["songs"]
    reference = original["reference"]
    assert original["online"] and original["voice_name"] == "xue"
    assert original["parameters"]["instrumental_volume"] == -9
    assert original["parameters"]["clip_start"] == 8
    assert original["parameters"]["auto_clip_start"] is True
    assert original["parameters"]["pitch"] == -2
    plugin.request.payload = {"reference": reference}
    assert (await plugin.route("library/default")())["is_default"]

    plugin.config.update(
        generation_provider="flowbee",
        voices=[],
        pitch=10,
        full_song=True,
        auto_clip_start=False,
    )
    job = (await plugin.route("library/regenerate")())["job"]
    await drain(instance)
    assert job["status"] == "succeeded" and job["provider"] == "Replicate"
    settings, query, voice, mix = calls[1]
    assert query == "https://music.163.com/song?id=123"
    assert voice.name == "xue" and mix is None
    assert settings.auto_clip_start
    assert (settings.full_song, settings.pitch, settings.instrumental_volume) == (
        False,
        -2,
        -9,
    )
    previous = await instance.library.get(reference)

    sending, finish = asyncio.Event(), asyncio.Event()

    async def hold_playback(chain):
        sending.set()
        await finish.wait()
        assert Path(chain.chain[-1].file).read_bytes() == b"ID3take-2"

    event = Event("/点歌 晴天")
    event.send = hold_playback
    assert "歌库" in (await collect(instance.command_sing(event)))[0]
    await asyncio.wait_for(sending.wait(), timeout=3)
    try:
        plugin.request.payload = {
            "reference": reference,
            "version_name": "新版整首",
            "parameters": {"full_song": True, "pitch": 3, "instrumental_volume": -6},
        }
        edited = (await plugin.route("library/regenerate")())["job"]

        async def wait_for_publish():
            while edited["status"] == "running":
                await asyncio.sleep(0.01)

        await asyncio.wait_for(wait_for_publish(), timeout=5)
        updated = edited["song"]
        assert (updated["reference"], updated["number"], updated["version_number"]) == (
            reference,
            original["number"],
            original["version_number"],
        )
        assert updated["is_default"] and updated["full_song"] and updated["online"]
        assert updated["parameters"]["pitch"] == 3
        assert updated["parameters"]["instrumental_volume"] == -6
        assert previous.path.is_file()
        plugin.request.query = {"reference": reference}
        audio = await plugin.route("library/audio")()
        assert base64.b64decode(audio["audio_base64"]) == b"ID3take-3"
    finally:
        finish.set()
        await drain(instance)
    assert not previous.path.exists()

    plugin.request.payload = {
        "reference": reference,
        "version_name": "另存片段",
        "parameters": {
            "full_song": False,
            "auto_clip_start": True,
            "clip_start": 14,
            "clip_duration": 20,
        },
    }
    copied = (await plugin.route("library/generate")())["job"]
    await drain(instance)
    alternate = copied["song"]
    assert alternate["recording"] == original["recording"]
    assert alternate["number"] == original["number"]
    assert alternate["version_number"] == original["version_number"] + 1
    assert alternate["reference"] != reference and not alternate["full_song"]
    assert alternate["parameters"]["clip_start"] == 14
    assert alternate["parameters"]["auto_clip_start"] is True
    plugin.request.payload = {"reference": alternate["reference"]}
    assert (await plugin.route("library/default")())["is_default"]

    for text, contents in (
        ("/点歌 晴天", b"ID3take-4"),
        (f"/点歌 #{original['number']}", b"ID3take-4"),
    ):
        event = Event(text)
        assert "歌库" in (await collect(instance.command_sing(event)))[0]
        await drain(instance)
        assert Path(event.sent[-1].file).read_bytes() == contents
    exact = Event()
    assert "歌库" in await instance.sing_song_tool(exact, reference)
    await drain(instance)
    assert Path(exact.sent[-1].file).read_bytes() == b"ID3take-3"
    assert (await plugin.route("library/delete")())["reference"] == alternate[
        "reference"
    ]
    assert len(calls) == 4 and (await instance.usage.summary())["total_24h"] == 1


async def test_old_online_version_keeps_audio_and_parameters_if_publication_fails(
    plugin, monkeypatch
):
    instance = plugin.instance
    catalog = instance.library
    validate = AsyncMock()
    monkeypatch.setattr(plugin.main.media, "validate_mp3", validate)
    monkeypatch.setattr(plugin.main.media, "ffmpeg_path", lambda: "ffmpeg")
    monkeypatch.setattr(instance.singer, "session", AsyncMock())
    result = plugin.main.flowbee.RenderedSong(b"ID3new", "晴天", "周杰伦", 20)
    generate = AsyncMock(return_value=result)
    monkeypatch.setattr(plugin.main.flowbee, "generate", generate)
    plugin.config.update(
        flowbee_api_key="fake-flowbee", full_song=True, pitch=7, instrumental_volume=-40
    )
    legacy = await catalog.save_mp3(
        catalog.new_song(
            {"title": "晴天", "artist": "周杰伦", "voice": "冰精", "netease_id": "123"},
            origin="online",
            provider="flowbee",
        ),
        b"ID3old",
    )
    track = legacy.path.with_name("track.json")
    track.write_text(
        json.dumps(
            {
                "title": legacy.title,
                "artist": legacy.artist,
                "voice": legacy.voice,
                "netease_id": legacy.netease_id,
                "origin": "online",
                "provider": "flowbee",
                "mix_key": "-12,-26",
            }
        ),
        encoding="utf-8",
    )
    original = await catalog.get(legacy.reference)
    original_index = track.read_bytes()
    real_replace = Path.replace

    def fail_track_rename(path, target):
        if Path(target) == track:
            raise OSError("cannot replace track index")
        return real_replace(path, target)

    plugin.request.payload = {
        "reference": legacy.reference,
        "version_name": "替换失败的版本",
        "parameters": {"pitch": -3},
    }
    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_track_rename)
        job = (await plugin.route("library/regenerate")())["job"]
        await drain(instance)
        assert job["status"] == "failed"
    assert (await catalog.get(legacy.reference)) == original
    assert (
        track.read_bytes() == original_index and legacy.path.read_bytes() == b"ID3old"
    )
    assert list(legacy.path.parent.glob("*.mp3")) == [legacy.path]

    plugin.request.payload = {"reference": legacy.reference}
    succeeded = (await plugin.route("library/regenerate")())["job"]
    await drain(instance)
    assert succeeded["status"] == "succeeded"
    saved = await catalog.get(legacy.reference)
    assert saved.number == legacy.number and saved.managed and saved.origin == "online"
    assert saved.parameters["pitch"] == 7 and not saved.full_song
    assert saved.parameters["instrumental_volume"] == -12
    assert saved.parameters["backup_vocals_volume"] == -26
    _, _, source, settings = generate.await_args.args
    assert source.netease_id == "123" and source.voice == legacy.voice
    assert settings.instrumental_volume == -12 and not settings.full_song
    assert saved.path.read_bytes() == b"ID3new" and not legacy.path.exists()


async def test_candidate_full_song_is_a_separate_version_and_sends_as_voice(
    plugin, monkeypatch
):
    checked = []
    finish = asyncio.Event()
    fail_generation = True

    async def validate(path, *, expected_seconds=None):
        assert path.read_bytes() == b"ID3fake"
        checked.append(expected_seconds)

    async def session():
        return None

    async def full_source(session, key, song):
        assert song.full_song
        return "https://music.163.com/song?id=123", 240

    async def wait_for_result(session, headers, payload):
        assert payload["start"] == 0 and payload["duration"] == 241
        await finish.wait()
        if fail_generation:
            raise plugin.main.flowbee.FlowBeeError("生成失败")
        return {}

    monkeypatch.setenv("FLOWBEE_API_KEY", "test-flowbee-key")
    monkeypatch.setattr(plugin.instance.singer, "session", session)
    monkeypatch.setattr(plugin.main.flowbee, "_full_source", full_source)
    monkeypatch.setattr(plugin.main.flowbee, "_wait_for_result", wait_for_result)
    monkeypatch.setattr(
        plugin.main.flowbee, "_download", AsyncMock(return_value=b"ID3fake")
    )
    monkeypatch.setattr(plugin.main.media, "ffmpeg_path", lambda: "ffmpeg")
    monkeypatch.setattr(plugin.main.media, "validate_mp3", validate)
    legacy = (await add_stored(plugin, title="旧曲目"))["song"]
    clip = (await add_stored(plugin, netease_id="123", full_song=False))["song"]
    other = (
        await add_stored(plugin, netease_id="123", full_song=False, voice="另一个音色")
    )["song"]
    generate = plugin.route("library/generate")
    plugin.request.payload = {"reference": legacy["reference"], "full_candidate": True}
    assert (await generate())["status"] == 400
    payload = {"reference": clip["reference"], "full_candidate": True}
    plugin.request.payload = payload
    job = (await generate())["job"]
    try:
        assert job["full_song"] and job["recording"] == clip["recording"]
        plugin.request.payload = {**payload, "reference": other["reference"]}
        assert (await generate())["status"] == 409
    finally:
        finish.set()
        await drain(plugin.instance)

    failed = await plugin.route("library/list")()
    assert failed["job"]["status"] == "failed"
    assert {song["reference"] for song in failed["songs"]} == {
        clip["reference"],
        other["reference"],
        legacy["reference"],
    }
    fail_generation = False
    plugin.request.payload = payload
    assert (await generate())["job"]["full_song"]
    await drain(plugin.instance)

    catalog = await plugin.route("library/list")()
    whole = catalog["job"]["song"]
    assert catalog["job"]["status"] == "succeeded"
    assert clip in catalog["songs"] and whole in catalog["songs"]
    assert whole["full_song"] and whole["reference"] != clip["reference"]
    assert whole["number"] == clip["number"]
    assert checked == [None, None, None, 240]
    assert (await generate())["status"] == 409
    assert not (await plugin.instance.usage.summary())["full_total"]

    event = Event()
    assert "整首" in await plugin.instance.sing_song_tool(event, whole["reference"])
    await drain(plugin.instance)
    assert len(event.sent) == 1 and isinstance(event.sent[0], Record)
    assert Path(event.sent[0].file).read_bytes() == b"ID3fake"

    named = Event("/点歌 晴天")
    assert "整首" in (await collect(plugin.instance.command_sing(named)))[0]
    await drain(plugin.instance)
    assert whole["reference"][1:] in named.sent[-1].file


async def test_online_quota_fallback_replays_and_upgrades_the_saved_clip(
    plugin, tmp_path
):
    plugin.config.update(
        full_song=True,
        per_user_daily=1,
        per_group_daily=1,
        total_daily=1,
        clip_per_user_daily=1,
        clip_per_group_daily=1,
        clip_total_daily=1,
        clip_start=12,
        clip_duration=18,
        admin_qq_ids=["99"],
        sing_full_limit_reply="{scope}的整首额度是 {limit} 首，已用完。",
        sing_clip_limit_reply="{scope}的片段额度是 {limit} 次，已用完。",
    )
    instance = plugin.instance
    midnight = datetime(2026, 12, 6, 16, tzinfo=timezone.utc).timestamp()
    now = midnight - 1
    instance.usage.clock = lambda: now
    calls = []
    source_ids = {"稻香": "11", "晴天": "22", "七里香": "33"}

    async def sing(settings, query, voice, mix, *, skip_concurrency_limit):
        calls.append(
            (
                query,
                settings.full_song,
                settings.clip_start,
                settings.clip_duration,
                skip_concurrency_limit,
            )
        )
        title = "晴天" if query.endswith("id=22") else query
        path = tmp_path / f"song-{len(calls)}.mp3"
        path.write_bytes(b"ID3whole" if settings.full_song else b"ID3clip")
        return plugin.singer.Cover(
            path, title, "周杰伦", voice.label, 25, False, netease_id=source_ids[title]
        )

    instance.singer.sing = sing
    assert "收到" in (await collect(instance.command_sing(Event("/点歌 稻香"))))[0]
    await drain(instance)
    fallback = await instance.sing_song_tool(Event(), "晴天")
    assert "你的整首额度是 1 首，已用完。" in fallback and "本次生成片段" in fallback
    await drain(instance)
    assert calls == [("稻香", True, 12, 18, False), ("晴天", False, 12, 18, False)]
    songs = await instance.library.songs()
    clip = next(song for song in songs if song.title == "晴天")
    assert clip.scope == "clip" and clip.path.read_bytes() == b"ID3clip"

    rejected = await instance.sing_song_tool(Event(), "七里香")
    assert "整首额度是 1 首" in rejected and "片段额度是 1 次" in rejected
    assert len(calls) == 2
    for title, scope in (("稻香", "整首"), ("晴天", "片段")):
        event = Event(f"/点歌 {title}")
        reply = (await collect(instance.command_sing(event)))[0]
        assert "歌库" in reply and scope in reply
        await drain(instance)
        assert isinstance(event.sent[-1], Record)
    assert len(calls) == 2

    assert "已开始" in await instance.sing_song_tool(Event(sender="99"), "七里香")
    await drain(instance)
    assert calls[-1] == ("七里香", True, 12, 18, True)
    state = await plugin.route("state")()
    plugin.request.query = {"revision": state["revision"], "live": "1"}
    counts = (await plugin.route("state")())["usage"]
    assert counts["full_24h"] == counts["clip_24h"] == 1
    assert counts["groups"] == [
        {"id": "123", "full_24h": 1, "clip_24h": 1, "full_total": 1, "clip_total": 1}
    ]
    assert [row["id"] for row in counts["users"]] == ["42"]

    now = midnight
    refreshed = (await plugin.route("state")())["usage"]
    assert refreshed["full_today"] == 0 and refreshed["full_24h"] == 1
    numbered = Event(f"/点歌 {clip.command_reference}")
    assert "片段" in (await collect(instance.command_sing(numbered)))[0]
    await drain(instance)
    assert Path(numbered.sent[-1].file) == clip.path
    replay = Event("/点歌 晴天")
    assert "片段" in (await collect(instance.command_sing(replay)))[0]
    await drain(instance)
    assert Path(replay.sent[-1].file) == clip.path
    assert len(calls) == 3

    plugin.config["manual_full_upgrade"] = False
    upgrade = Event("/点歌 晴天")
    assert "收到" in (await collect(instance.command_sing(upgrade)))[0]
    await drain(instance)
    assert calls[-1] == ("https://music.163.com/song?id=22", True, 12, 18, False)
    assert not clip.path.exists()
    replacement = next(
        song for song in await instance.library.songs() if song.title == "晴天"
    )
    assert replacement.full_song and replacement.path.read_bytes() == b"ID3whole"
    assert replacement.command_reference == clip.command_reference
    assert "整首" in await instance.sing_song_tool(Event(), "晴天")
    await drain(instance)
    assert len(calls) == 4
    updated = (await plugin.route("state")())["usage"]
    assert updated["full_today"] == 1 and updated["full_24h"] == 2
    assert updated["full_total"] == 2 and updated["clip_total"] == 1


async def test_manual_full_upgrade_keeps_a_new_mix_in_clip_scope(plugin):
    instance = plugin.instance
    await collect(instance.command_sing(Event("/点歌 晴天")))
    await drain(instance)
    plugin.config["full_song"] = True

    result = await instance.sing_song_tool(Event(), "晴天", instrumental_volume=-10)
    assert "已开始" in result
    await drain(instance)

    songs = await instance.library.songs()
    assert {song.scope for song in songs} == {"clip"}
    assert {song.mix_key for song in songs} == {"", "-10,-60"}
    counts = await instance.usage.summary()
    assert counts["full_total"] == 0 and counts["clip_total"] == 2


async def test_failed_full_upgrade_refunds_and_keeps_the_playable_clip(plugin):
    instance = plugin.instance
    await collect(instance.command_sing(Event("/点歌 晴天")))
    await drain(instance)
    (clip,) = await instance.library.songs()
    plugin.config.update(full_song=True, manual_full_upgrade=False)
    plugin.fake.failure = plugin.singer.SingError("没有完整音源")
    upgrade = Event("/点歌 晴天")
    assert "收到" in (await collect(instance.command_sing(upgrade)))[0]
    await drain(instance)
    assert "先播放已保存的片段" in upgrade.sent[0].text
    assert Path(upgrade.sent[-1].file) == clip.path
    assert (await instance.library.songs()) == [clip]
    counts = await instance.usage.summary()
    assert counts["full_24h"] == 0 and counts["clip_24h"] == 1


async def test_song_remark_follows_an_upgrade_that_adds_a_source_id(
    plugin, monkeypatch, tmp_path
):
    monkeypatch.setattr(plugin.main.media, "validate_mp3", check_test_audio)
    instance = plugin.instance
    removed = (await add_stored(plugin, title="已删除"))["song"]
    await collect(instance.command_sing(Event("/点歌 晴天")))
    await drain(instance)
    clip = next(
        song for song in await instance.library.songs() if song.origin == "online"
    )
    assert not clip.netease_id
    plugin.request.payload = {"reference": removed["reference"]}
    await plugin.route("library/delete")()
    other = (await add_stored(plugin, title="稻香"))["song"]
    plugin.request.payload = {"reference": clip.reference, "remark": "晚安曲"}
    assert (await plugin.route("library/remark")())["remark"] == "晚安曲"
    plugin.config.update(full_song=True, manual_full_upgrade=False)

    audio = tmp_path / "whole.mp3"
    audio.write_bytes(b"ID3whole")
    release = asyncio.Event()

    async def finish_upgrade(*args, **kwargs):
        await release.wait()
        return plugin.singer.Cover(
            audio, "晴天", "周杰伦", "小雪", 25, False, netease_id="123"
        )

    sing = AsyncMock(side_effect=finish_upgrade)
    monkeypatch.setattr(instance.singer, "sing", sing)
    event = Event("/点歌 晚安曲")
    assert "收到" in (await collect(instance.command_sing(event)))[0]
    renumber = plugin.route("library/renumber")
    try:
        plugin.request.payload = {"reference": clip.reference, "full_candidate": True}
        assert (await plugin.route("library/generate")())["status"] == 409
        plugin.request.payload = {"confirmed": True}
        assert (await renumber())["count"] == 2
    finally:
        release.set()
        await drain(instance)

    assert sing.await_args.args[1] == "晴天 周杰伦"
    assert "《晚安曲》" in event.sent[0].text
    assert (await renumber())["count"] == 2
    instance.library = type(instance.library)(instance.library.root)
    tracks = {song.reference: song for song in await instance.library.songs()}
    whole = next(song for song in tracks.values() if song.netease_id == "123")
    assert whole.full_song and whole.netease_id == "123"
    assert (whole.title, whole.remark) == ("晴天", "晚安曲")
    assert whole.recording_key == clip.recording_key
    assert (whole.number, tracks[other["reference"]].number) == (1, 2)
    assert whole.version_number == clip.version_number + 1
    assert await collect(
        instance.command_library(Event(f"/歌库 {whole.command_reference}"))
    ) == [f"{whole.command_reference} 晚安曲（整首）"]
    assert not clip.path.exists()


async def test_clip_cleanup_waits_for_an_active_playback(plugin):
    instance = plugin.instance
    await collect(instance.command_sing(Event("/点歌 晴天")))
    await drain(instance)
    (clip,) = await instance.library.songs()
    playing, finish, upgraded = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def replay(chain):
        playing.set()
        await finish.wait()
        assert clip.path.is_file()

    async def send_full(chain):
        if isinstance(chain.chain[-1], Record):
            upgraded.set()

    replay_event = Event("/点歌 晴天")
    replay_event.send = replay
    await collect(instance.command_sing(replay_event))
    await asyncio.wait_for(playing.wait(), timeout=3)
    plugin.config.update(full_song=True, manual_full_upgrade=False)
    upgrade_event = Event("/点歌 晴天")
    upgrade_event.send = send_full
    try:
        await collect(instance.command_sing(upgrade_event))
        await asyncio.wait_for(upgraded.wait(), timeout=3)
        assert clip.path.is_file()
        assert any(song.full_song for song in await instance.library.songs())
    finally:
        finish.set()
        await drain(instance)
    assert not clip.path.exists()
