import asyncio
import json
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest
from conftest import Event, Record

SOURCE_URL = "https://music.163.com/song?id=123"


@pytest.mark.parametrize(
    ("song_query", "job_title", "detail_available", "expected_track"),
    [
        ("晴天 周杰伦", "", True, "《晴天》 — 周杰伦"),
        (SOURCE_URL, "  ", True, "《晴天》 — 周杰伦"),
        (SOURCE_URL, "晴天 (Live)", False, "《晴天 (Live)》"),
        (SOURCE_URL, "", False, "点播歌曲"),
    ],
)
async def test_group_ready_reply_uses_the_recording_title(
    plugin, monkeypatch, caplog, song_query, job_title, detail_available, expected_track
):
    instance = plugin.instance
    singer = instance.singer
    flowbee = plugin.main.flowbee
    caplog.set_level("INFO", logger=plugin.main.logger.name)
    monkeypatch.setattr(plugin.main, "monotonic", Mock(side_effect=[100.0, 142.5]))
    monkeypatch.setattr(singer, "sing", plugin.singer.Singer.sing.__get__(singer))
    monkeypatch.setattr(singer, "session", AsyncMock(return_value=None))
    monkeypatch.setattr(plugin.main.media, "ffmpeg_path", lambda: "ffmpeg")
    monkeypatch.setattr(plugin.main.media, "validate_mp3", AsyncMock())
    monkeypatch.setattr(flowbee, "_download", AsyncMock(return_value=b"ID3fake"))
    render = AsyncMock(return_value={"title": job_title})
    monkeypatch.setattr(flowbee, "_wait_for_result", render)
    monkeypatch.setattr(
        flowbee,
        "search",
        AsyncMock(return_value=[{"url": SOURCE_URL, "duration_seconds": 240}]),
    )
    monkeypatch.setattr(
        flowbee.netease,
        "track",
        AsyncMock(return_value=("https://example.com/a.mp3", 240, None)),
    )
    detail = AsyncMock(
        return_value={
            "songs": [{"id": 123, "name": "晴天", "artists": [{"name": "周杰伦"}]}]
        },
        side_effect=None if detail_available else asyncio.TimeoutError,
    )
    monkeypatch.setattr(flowbee.netease, "_json", detail)
    plugin.config.update(
        generation_provider="flowbee", flowbee_api_key="fake", full_song=True
    )

    event = Event(f"/点歌 {song_query}")
    assert [reply async for reply in instance.command_sing(event)]
    await asyncio.gather(*list(instance._tasks))

    assert (
        event.sent[0].text
        == f"🎤 {expected_track}\n不是这首的话说一声，可以换一版。\n生成用时：42.5 秒"
    )
    assert "FlowBee 生成完成" in caplog.text and "用时 42.5 秒" in caplog.text
    assert isinstance(event.sent[1], Record)
    assert render.await_args.args[-1]["url"] == SOURCE_URL
    if job_title.strip():
        detail.assert_not_awaited()
    else:
        detail.assert_awaited_once_with(
            None, flowbee.netease.DETAIL_URL, {"id": "123", "ids": "[123]"}
        )


async def save_old_version(
    catalog, audio, title, *, source="", full=True, unconfirmed=False
):
    song = catalog.new_song(
        {"title": title, "voice": "测试音色", "netease_id": source},
        origin="online",
        full_song=full,
    )
    return await catalog.save_generated(
        replace(song, title_from_query=unconfirmed), audio
    )


async def test_library_recovers_old_titles_by_exact_id(plugin, monkeypatch, tmp_path):
    instance = plugin.instance
    catalog = instance.library
    audio = tmp_path / "cover.mp3"
    audio.write_bytes(b"ID3fake")
    await save_old_version(catalog, audio, "海色", source="456")
    whole = await save_old_version(
        catalog, audio, SOURCE_URL, source="123", unconfirmed=True
    )
    clip = await save_old_version(
        catalog, audio, "点播歌曲", source="123", full=False, unconfirmed=True
    )
    await save_old_version(
        catalog, audio, "未确认的入库名称", source="789", unconfirmed=True
    )
    await save_old_version(catalog, audio, "原始点播文字", unconfirmed=True)
    original_track = whole.path.with_name("track.json").read_bytes()
    await asyncio.to_thread(catalog.set_default, whole, True)
    monkeypatch.setattr(instance.singer, "session", AsyncMock(return_value=None))
    music = plugin.main.netease
    detail = AsyncMock(
        return_value={
            "songs": [
                {"id": 789, "name": "雨天"},
                {"id": 123, "name": "晴天", "artists": [{"name": "周杰伦"}]},
            ]
        }
    )
    monkeypatch.setattr(music, "_json", detail)

    assert [reply async for reply in instance.command_library(Event("/歌库"))] == [
        "#1 海色（整首）\n#2 晴天（整首）\n#3 晴天（片段）\n#4 雨天（整首）\n#5 歌名待确认（整首）"
    ]
    assert [
        reply async for reply in instance.command_library(Event("/歌库 周杰伦"))
    ] == ["#2 晴天（整首）\n#3 晴天（片段）"]

    instance.library = type(catalog)(catalog.root)
    stored = await instance.library.get(whole.reference)
    assert stored.is_default and stored.number == whole.number
    assert stored.path == whole.path and stored.path.read_bytes() == b"ID3fake"
    assert stored.path.with_name("track.json").read_bytes() == original_track
    results = json.loads(await instance.list_stored_songs_tool(Event(), "晴天"))
    assert [song["reference"] for song in results["songs"]] == [
        whole.reference,
        clip.reference,
    ]
    assert all("voice" not in song for song in results["songs"])
    playback = Event("/点歌 #2")
    assert "晴天" in [reply async for reply in instance.command_sing(playback)][0]
    await asyncio.gather(*list(instance._tasks))
    assert isinstance(playback.sent[-1], Record)
    detail.assert_awaited_once_with(
        None, music.DETAIL_URL, {"id": "123", "ids": "[123, 789]"}
    )


async def test_library_retries_an_unavailable_title_lookup(
    plugin, monkeypatch, tmp_path
):
    instance = plugin.instance
    audio = tmp_path / "cover.mp3"
    audio.write_bytes(b"ID3fake")
    await save_old_version(
        instance.library, audio, SOURCE_URL, source="123", unconfirmed=True
    )
    monkeypatch.setattr(instance.singer, "session", AsyncMock(return_value=None))
    detail = AsyncMock(
        side_effect=[asyncio.TimeoutError, {"songs": [{"id": 123, "name": "晴天"}]}]
    )
    monkeypatch.setattr(plugin.main.netease, "_json", detail)
    now = 100.0
    monkeypatch.setattr(plugin.main, "monotonic", lambda: now)
    event = Event("/歌库")

    for _ in range(2):
        assert [reply async for reply in instance.command_library(event)] == [
            "#1 歌名待确认（整首）"
        ]
    assert detail.await_count == 1
    now += plugin.main.LIBRARY_TITLE_RETRY_SECONDS
    assert [reply async for reply in instance.command_library(event)] == [
        "#1 晴天（整首）"
    ]
    assert detail.await_count == 2
