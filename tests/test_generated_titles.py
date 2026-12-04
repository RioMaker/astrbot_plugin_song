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

    assert event.sent[0].text == (
        f"🎤 {expected_track}\n不是这首的话说一声，可以换一版。"
        "\n生成用时：42.5 秒\n实际移调 0 半音（手动）"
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
        "#1 海色（整首）\n#2 晴天（整首）\n#3 雨天（整首）\n#4 歌名待确认（整首）"
    ]
    assert [
        reply async for reply in instance.command_library(Event("/歌库 周杰伦"))
    ] == ["#2 晴天（整首）"]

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


@pytest.mark.parametrize(
    ("provider", "source_id"), [("replicate", "123"), ("flowbee", "")]
)
async def test_translated_request_replays_the_generated_audio(
    plugin, monkeypatch, tmp_path, provider, source_id
):
    instance = plugin.instance
    plugin.config.update(generation_provider=provider, flowbee_api_key="fake")
    audio = tmp_path / "cover.mp3"
    audio.write_bytes(b"ID3fake")
    sing = AsyncMock(
        return_value=plugin.singer.Cover(
            audio, "夜に駆ける", "YOASOBI", "小雪", 25, False, netease_id=source_id
        )
    )
    monkeypatch.setattr(instance.singer, "sing", sing)
    monkeypatch.setattr(instance.singer, "session", AsyncMock(return_value=None))
    search = AsyncMock(
        return_value={
            "result": {
                "songs": [
                    {
                        "id": 456,
                        "name": "夜に駆ける",
                        "alias": ["向夜晚奔去"],
                        "artists": [{"name": "其他歌手"}],
                    },
                    {
                        "id": 123,
                        "name": "夜に駆ける",
                        "transNames": ["向夜晚奔去"],
                        "artists": [{"name": "YOASOBI"}],
                    },
                ]
            }
        }
    )
    monkeypatch.setattr(plugin.main.netease, "_json", search)

    original = Event("/点歌 夜に駆ける")
    assert "生成" in [reply async for reply in instance.command_sing(original)][0]
    await asyncio.gather(*list(instance._tasks))
    (stored,) = await instance.library.songs()
    search.assert_not_awaited()

    translated = Event("/点歌 向夜晚奔去 YOASOBI")
    assert "歌库" in [reply async for reply in instance.command_sing(translated)][0]
    await asyncio.gather(*list(instance._tasks))
    (record,) = translated.sent
    assert isinstance(record, Record) and record.file == str(stored.path)

    instance.library = type(instance.library)(instance.library.root)
    assert [
        reply async for reply in instance.command_library(Event("/歌库 向夜晚奔去"))
    ] == ["#1 夜に駆ける（片段）"]
    event = Event()
    assert "歌库" in await instance.sing_song_tool(event, "向夜晚奔去")
    await asyncio.gather(*list(instance._tasks))
    (record,) = event.sent
    assert isinstance(record, Record) and record.file == str(stored.path)
    search.assert_awaited_once_with(
        None,
        plugin.main.netease.SEARCH_URL,
        {"s": "向夜晚奔去 YOASOBI", "type": "1", "limit": "8"},
    )
    sing.assert_awaited_once()
    assert (await instance.usage.summary())["total_24h"] == 1


async def test_translated_catalog_lookup_uses_the_source_id_and_default_version(
    plugin, monkeypatch, tmp_path
):
    instance = plugin.instance
    plugin.config["library_only"] = True
    audio = tmp_path / "cover.mp3"
    audio.write_bytes(b"ID3fake")
    await save_old_version(instance.library, audio, "夜に駆ける", source="123")
    default = await save_old_version(
        instance.library, audio, "夜に駆ける", source="123", full=False
    )
    await asyncio.to_thread(instance.library.set_default, default, True)
    monkeypatch.setattr(instance.singer, "session", AsyncMock(return_value=None))
    search = AsyncMock(
        return_value=[plugin.main.netease.Song("123", "夜に駆ける", "YOASOBI", 240)]
    )
    monkeypatch.setattr(plugin.main.netease, "search", search)

    event = Event("/点歌 奔向夜晚")
    assert "歌库" in [reply async for reply in instance.command_sing(event)][0]
    await asyncio.gather(*list(instance._tasks))
    (record,) = event.sent
    assert isinstance(record, Record) and record.file == str(default.path)
    assert not plugin.fake.calls
    assert (await instance.usage.summary())["total_24h"] == 0


@pytest.mark.parametrize("lookup_failed", [False, True])
async def test_search_miss_still_generates_without_reusing_a_different_source(
    plugin, monkeypatch, tmp_path, lookup_failed
):
    instance = plugin.instance
    audio = tmp_path / "old.mp3"
    audio.write_bytes(b"ID3old")
    older = instance.library.new_song(
        {"title": "夜に駆ける", "artist": "YOASOBI", "netease_id": "456"},
        origin="online",
        full_song=True,
    )
    await instance.library.save_generated(older, audio)
    monkeypatch.setattr(instance.singer, "session", AsyncMock(return_value=None))
    search = AsyncMock(
        return_value=[
            plugin.main.netease.Song(
                "123", "夜に駆ける", "YOASOBI", 240, ("向夜晚奔去",)
            ),
            plugin.main.netease.Song("456", "夜に駆ける (Live)", "YOASOBI", 245),
        ],
        side_effect=asyncio.TimeoutError if lookup_failed else None,
    )
    monkeypatch.setattr(plugin.main.netease, "search", search)

    event = Event("/点歌 向夜晚奔去")
    assert "生成" in [reply async for reply in instance.command_sing(event)][0]
    await asyncio.gather(*list(instance._tasks))
    assert len(plugin.fake.calls) == 1
    search.assert_awaited_once()
