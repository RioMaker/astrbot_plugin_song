import asyncio
from collections import Counter
from unittest.mock import AsyncMock

import pytest
from astrbot_plugin_song import flowbee
from astrbot_plugin_song.pitch import (
    PitchError,
    PitchResult,
    _lead_register,
    choose_shift,
)
from astrbot_plugin_song.settings import MISAKI_VOICE, Settings, SettingsError


def test_automatic_pitch_uses_the_stable_range_and_keeps_a_fitting_original_key():
    notes = _lead_register(Counter({43: 100, 57: 100, 65: 400, 69: 300, 76: 20}))
    assert notes == Counter({57: 100, 65: 400, 69: 300, 76: 20})
    assert choose_shift(notes, ("F3", "D5")) == PitchResult(-2, "auto")
    assert choose_shift(notes, ("E3", "F5")) == PitchResult(0, "auto")
    assert choose_shift(notes, ("C3", "C4")).detail


def test_each_flowbee_voice_has_its_own_normalized_range():
    assert Settings.read({}).flowbee_vocal_range(MISAKI_VOICE) == ("F3", "D5")
    ranges = [
        {"name": MISAKI_VOICE, "vocal_low": "Gb3", "vocal_high": "C5"},
        {"name": "另一音色", "vocal_low": "C3", "vocal_high": "C4"},
    ]
    settings = Settings.read({"flowbee_voice_ranges": ranges}, strict=True)
    assert settings.flowbee_vocal_range(MISAKI_VOICE.upper()) == ("F#3", "C5")
    assert settings.flowbee_vocal_range("另一音色") == ("C3", "C4")
    assert settings.flowbee_vocal_range("") == ("", "")
    with pytest.raises(SettingsError, match="每个音色只能配置一次"):
        Settings.read({"flowbee_voice_ranges": ranges + ranges}, strict=True)


async def test_flowbee_auto_pitches_the_submitted_window_and_records_it_in_library(
    plugin, monkeypatch
):
    instance = plugin.instance
    plugin.config.update(
        generation_provider="flowbee",
        flowbee_api_key="flowbee-test",
        flowbee_voice=MISAKI_VOICE,
        pitch=2,
        pitch_mode="male-to-female",
        clip_start=90,
        clip_duration=25,
        auto_clip_start=False,
        auto_pitch=True,
    )
    monkeypatch.setattr(instance.singer, "session", AsyncMock(return_value=None))
    monkeypatch.setattr(plugin.main.media, "ffmpeg_path", lambda: "ffmpeg")
    monkeypatch.setattr(plugin.main.media, "validate_mp3", AsyncMock())
    monkeypatch.setattr(
        flowbee,
        "search",
        AsyncMock(return_value=[{"id": "123"}, {"id": "456"}]),
    )
    monkeypatch.setattr(
        flowbee.netease,
        "track",
        AsyncMock(side_effect=[("preview", 100, 30), ("full", 100, None)]),
    )
    monkeypatch.setattr(
        flowbee.netease, "window_has_lyrics", AsyncMock(return_value=True)
    )

    async def download(session, song_id, path, *, require_full):
        assert require_full and song_id == "456"
        path.write_bytes(b"source")

    async def analyze(path, voice_range, *, start, duration, expected):
        assert path.read_bytes() == b"source"
        assert voice_range == ("F3", "D5")
        assert (start, duration, expected) == (74, 25, 25)
        return PitchResult(-2, "auto")

    monkeypatch.setattr(flowbee.netease, "download", download)
    detect = AsyncMock(side_effect=analyze)
    monkeypatch.setattr(instance.singer.pitch_analyzer, "analyze", detect)
    render = AsyncMock(return_value={"title": "测试歌曲", "duration_seconds": 25})
    monkeypatch.setattr(flowbee, "_wait_for_result", render)
    monkeypatch.setattr(flowbee, "_download", AsyncMock(return_value=b"ID3fake"))

    plugin.request.payload = {"title": "测试歌曲"}
    assert (await plugin.route("library/generate")())["job"]["status"] == "running"
    await asyncio.gather(*list(instance._tasks))
    detect.assert_awaited_once()
    render.assert_awaited_once()
    request = render.await_args.args[-1]
    assert request["url"] == "https://music.163.com/song?id=456"
    assert "song" not in request
    assert (request["start"], request["duration"]) == (74, 25)
    assert (request["pitch"], request["pitch_mode"]) == (-2, "no-change")
    state = await plugin.route("library/list")()
    assert state["job"]["status"] == "succeeded"
    saved = state["songs"][0]
    assert saved["parameters"]["auto_pitch"] is True
    assert saved["parameters"]["pitch"] == 2
    assert saved["pitch_result"] == {"semitones": -2, "mode": "auto", "detail": ""}
    assert saved["pitch_label"] == "实际移调 -2 半音（自动）"


async def test_flowbee_auto_fallback_submits_once_and_reports_manual_total(monkeypatch):
    error = "生成区间内可确认的主唱音高不足"
    analyzer = AsyncMock()
    analyzer.analyze.side_effect = PitchError(error)
    source = AsyncMock(return_value=("456", 60, 100))
    monkeypatch.setattr(flowbee, "_source_for_pitch", source)
    monkeypatch.setattr(flowbee.netease, "download", AsyncMock())
    render = AsyncMock(return_value={"title": "歌曲"})
    monkeypatch.setattr(flowbee, "_wait_for_result", render)
    monkeypatch.setattr(flowbee, "_download", AsyncMock(return_value=b"ID3fake"))
    settings = Settings(
        auto_clip_start=False, auto_pitch=True, pitch=-2, pitch_mode="male-to-female"
    )
    result = await flowbee.generate(
        None,
        "key",
        flowbee.SongQuery("歌曲", MISAKI_VOICE),
        settings,
        analyzer=analyzer,
    )

    render.assert_awaited_once()
    request = render.await_args.args[-1]
    assert (request["song"], request["pitch"], request["pitch_mode"]) == (
        "歌曲",
        -2,
        "male-to-female",
    )
    assert result.pitch_result == PitchResult(10, "fallback", error)
