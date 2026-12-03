import asyncio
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
