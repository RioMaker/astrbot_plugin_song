import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from astrbot_plugin_song import request_history
from conftest import TOKEN, Event, Record


async def _command(instance, event):
    return [reply async for reply in instance.command_sing(event)]


async def _records(plugin, **query):
    plugin.request.query = query
    return await plugin.route("history/list")()


async def _detail(plugin, record_id):
    plugin.request.query = {"id": str(record_id)}
    return await plugin.route("history/detail")()


async def test_group_and_private_history_use_the_selected_library_version(
    plugin, monkeypatch
):
    instance = plugin.instance
    plugin.config.update(allow_private=True, library_only=True)
    monkeypatch.setattr(plugin.main.media, "validate_mp3", AsyncMock())
    songs = []
    for full, audio in ((True, b"ID3whole"), (False, b"ID3clip")):
        plugin.request.payload = {
            "title": "晴天",
            "artist": "周杰伦",
            "voice": "小雪",
            "full_song": full,
            "audio_base64": base64.b64encode(audio).decode("ascii"),
        }
        songs.append((await plugin.route("library/import")())["song"])

    plugin.request.payload = {"reference": songs[1]["reference"]}
    assert (await plugin.route("library/default")())["is_default"]
    group = Event(f"/点歌 #{songs[1]['number']}")
    group.message_obj = SimpleNamespace(
        raw_message={"sender": {"card": "群名片", "nickname": "QQ 昵称"}},
        self_id="9876",
    )
    lookup = AsyncMock(
        return_value={"status": "ok", "data": {"group_name": "测试乐园"}}
    )
    group.bot = SimpleNamespace(call_action=lookup)
    assert "晴天" in (await _command(instance, group))[0]
    private = Event(group="", sender="43")
    private.get_sender_name = lambda: "私聊用户"
    assert "晴天" in await instance.sing_song_tool(private, songs[0]["reference"])
    await asyncio.gather(*list(instance._tasks))
    lookup.assert_awaited_once_with("get_group_info", group_id=123, self_id="9876")
    assert any(isinstance(message, Record) for message in group.sent)

    grouped = (await _records(plugin, keyword="测试乐园"))["records"]
    assert len(grouped) == 1
    record = grouped[0]
    assert record["user_id"] == "42" and record["user_name"] == "群名片"
    assert record["group_id"] == "123" and record["group_name"] == "测试乐园"
    assert record["source"] == "command"
    assert record["status"] == "stored" and record["delivery"] == "sent"
    assert record["song"]["reference"] == songs[1]["reference"]
    assert record["song"]["version_number"] == songs[1]["version_number"]
    assert record["audio_available"]
    plugin.request.query = {
        "reference": record["song"]["reference"],
        "revision": record["song"]["audio_revision"],
    }
    monkeypatch.setattr(plugin.main, "json_response", lambda data, **kwargs: data)
    audio = await plugin.route("library/audio")()
    assert base64.b64decode(audio["audio_base64"]) == b"ID3clip"

    personal = (await _records(plugin, keyword="私聊用户"))["records"][0]
    assert personal["source"] == "tool" and personal["group_id"] == ""
    assert personal["song"]["reference"] == songs[0]["reference"]

    plugin.request.payload = {"reference": songs[1]["reference"]}
    await plugin.route("library/delete")()
    removed = (await _records(plugin, keyword="群名片"))["records"][0]
    assert removed["song"] == record["song"] and not removed["audio_available"]
    assert (await _detail(plugin, record["id"]))["logs"][-1][
        "message"
    ] == "音频已发到点歌会话。"

    plugin.request.username = ""
    assert (await _records(plugin))["status"] == 401
    assert (await _detail(plugin, record["id"]))["status"] == 401


async def test_online_steps_are_persisted_before_the_song_finishes(plugin, monkeypatch):
    instance = plugin.instance
    plugin.config.update(
        generation_provider="flowbee",
        flowbee_api_key="sample-flowbee",
        auto_clip_start=False,
        clip_start=20,
        clip_duration=25,
        instrumental_volume=-6,
        backup_vocals_volume=-3,
    )
    singer = instance.singer
    monkeypatch.setattr(singer, "sing", plugin.singer.Singer.sing.__get__(singer))
    monkeypatch.setattr(singer, "session", AsyncMock(return_value=None))
    monkeypatch.setattr(plugin.main.media, "ffmpeg_path", lambda: "ffmpeg")
    monkeypatch.setattr(plugin.main.media, "validate_mp3", AsyncMock())
    flowbee = plugin.main.flowbee
    monkeypatch.setattr(flowbee, "POLL_SECONDS", 0)
    statuses = iter(("queued", "running", "running", "succeeded"))
    gateway = AsyncMock(
        side_effect=lambda *args, **kwargs: {
            "id": "job_history",
            "status": next(statuses),
            "title": "稻香",
            "artist": "周杰伦",
            "duration_seconds": 25,
        }
    )
    monkeypatch.setattr(flowbee, "_json_request", gateway)
    downloading, release = asyncio.Event(), asyncio.Event()

    async def download(*_args):
        downloading.set()
        await release.wait()
        return b"ID3generated"

    monkeypatch.setattr(flowbee, "_download", download)
    event = Event("/点歌 稻香")
    event.message_obj = SimpleNamespace(
        group=SimpleNamespace(group_name="音乐群"),
        raw_message={"sender": {"nickname": "点歌用户"}},
    )
    event.fail_record = True
    try:
        assert "正在生成" in (await _command(instance, event))[0]
        await asyncio.wait_for(downloading.wait(), timeout=5)
        row = (await _records(plugin))["records"][0]
        assert row["status"] == "generating" and not row["audio_available"]
        record = await _detail(plugin, row["id"])
        assert record["group_name"] == "音乐群" and record["user_name"] == "点歌用户"
        assert record["generation"]["started_at"] >= record["requested_at"]
        assert "finished_at" not in record["generation"]
        messages = [item["message"] for item in record["logs"]]
        assert "已提交 FlowBee 任务 job_history。" in messages
        assert messages.count("FlowBee 任务状态为生成中。") == 1
        assert messages[-1] == "正在下载 FlowBee 返回的 MP3。"
    finally:
        release.set()
        await asyncio.gather(*list(instance._tasks))

    reloaded = plugin.main.SongPlugin(instance.context, plugin.config)
    assert reloaded.request_history.path == instance.request_history.path
    row = (await _records(plugin))["records"][0]
    record = await _detail(plugin, row["id"])
    assert row["status"] == "generated" and row["delivery"] == "failed"
    assert row["audio_available"] and record["song"]["artist"] == "周杰伦"
    generation = record["generation"]
    assert generation["provider"] == "flowbee"
    assert generation["parameters"]["clip_start"] == 20
    assert generation["parameters"]["instrumental_volume"] == -6
    assert generation["audio_seconds"] == 25 and generation["elapsed_seconds"] >= 0
    assert generation["finished_at"] >= generation["started_at"]
    assert "实际移调" in generation["pitch_label"]
    assert [item["message"] for item in record["logs"]][-3:] == [
        "正在将生成的音频保存到歌库。",
        "生成成功，音频已入库。",
        "语音发送失败，请查看 AstrBot 日志。",
    ]
    assert "sample-flowbee" not in json.dumps(record)


async def test_failures_and_interruptions_keep_their_history(plugin, monkeypatch):
    instance = plugin.instance
    await _command(instance, Event("/点歌 不记录", group="321"))
    assert (await _records(plugin))["total"] == 0

    plugin.fake.failure = plugin.singer.SingError(f"生成失败 {TOKEN}")
    await _command(instance, Event("/点歌 失败"))
    await asyncio.gather(*list(instance._tasks))
    row = (await _records(plugin))["records"][0]
    record = await _detail(plugin, row["id"])
    assert record["status"] == "failed" and not row["audio_available"]
    assert record["logs"][-1]["level"] == "error"
    assert "[已隐藏]" in record["logs"][-1]["message"]
    assert TOKEN not in json.dumps(record)

    started = asyncio.Event()

    async def block(*args, **kwargs):
        await request_history.generation_step("模拟生成进度。")
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(instance.singer, "sing", block)
    await _command(instance, Event("/点歌 中断"))
    await asyncio.wait_for(started.wait(), timeout=5)
    await instance.terminate()
    row = (await _records(plugin, keyword="中断"))["records"][0]
    record = await _detail(plugin, row["id"])
    assert record["status"] == "interrupted"
    assert [item["level"] for item in record["logs"]][-2:] == ["info", "warning"]
    reload_history = request_history.RequestHistory(instance.request_history.path)
    reload_history.interrupt_unfinished()
    assert reload_history.detail(row["id"]) == record
    assert (await _detail(plugin, "../library"))["status"] == 404


def test_history_search_and_pagination(tmp_path):
    history = request_history.RequestHistory(tmp_path / "requests.sqlite3")
    for index in range(request_history.PAGE_SIZE + 1):
        history.begin(
            requested_at=10,
            source="command",
            platform="aiocqhttp",
            user_id=str(index),
            user_name="Töm",
            group_id="123",
            group_name="Music",
            query="100% 晴天" if index == 0 else "晴天",
        )
    first, last = history.list(1, "music"), history.list(99, "TÖM")
    assert first["pages"] == last["page"] == 2
    assert first["records"][0]["id"] == request_history.PAGE_SIZE + 1
    assert [row["id"] for row in last["records"]] == [1]
    assert [row["id"] for row in history.list(1, "%")["records"]] == [1]
