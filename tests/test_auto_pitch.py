import asyncio
from collections import Counter
from unittest.mock import AsyncMock, call

import aiohttp
import pytest
from astrbot_plugin_song import flowbee, library, netease
from astrbot_plugin_song.pitch import (
    InsufficientPitch,
    PitchError,
    PitchResult,
    _lead_register,
    choose_shift,
)
from astrbot_plugin_song.settings import (
    CLIP_START_MAX,
    MISAKI_VOICE,
    Settings,
    SettingsError,
)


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


@pytest.mark.parametrize(
    ("auto_clip_start", "expected_start"), [(False, 74), (True, 53)]
)
async def test_flowbee_auto_pitches_the_submitted_window_and_records_it_in_library(
    plugin, monkeypatch, auto_clip_start, expected_start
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
        auto_clip_start=auto_clip_start,
        auto_pitch=True,
    )
    monkeypatch.setattr(instance.singer, "session", AsyncMock(return_value=None))
    monkeypatch.setattr(plugin.main.media, "ffmpeg_path", lambda: "ffmpeg")
    monkeypatch.setattr(plugin.main.media, "validate_mp3", AsyncMock())
    monkeypatch.setattr(
        flowbee,
        "search",
        AsyncMock(return_value=[{"id": "123"}, {"id": "222"}, {"id": "456"}]),
    )
    player = AsyncMock(
        side_effect=[
            {"url": "preview", "time": 20000, "freeTrialInfo": {"start": 0, "end": 20}},
            {"url": "unavailable", "time": 100000},
            {"url": "full", "time": 100000},
        ]
    )
    monkeypatch.setattr(netease, "_player_row", player)
    monkeypatch.setattr(netease, "window_has_lyrics", AsyncMock(return_value=True))
    monkeypatch.setattr(
        netease, "lyric_timestamps", AsyncMock(return_value=(50, 54, 58, 62, 66, 70))
    )

    async def download(session, direct, path):
        if direct == "unavailable":
            raise netease.MusicError("下载歌曲失败，请稍后再试。")
        assert direct == "full"
        path.write_bytes(b"source")

    async def analyze(path, voice_range, *, start, duration, expected):
        assert path.read_bytes() == b"source"
        assert voice_range == ("F3", "D5")
        assert (start, duration, expected) == (expected_start, 25, 25)
        return PitchResult(-2, "auto")

    monkeypatch.setattr(netease, "download_audio", download)
    detect = AsyncMock(side_effect=analyze)
    monkeypatch.setattr(instance.singer.pitch_analyzer, "analyze", detect)
    render = AsyncMock(return_value={"title": "测试歌曲", "duration_seconds": 25})
    monkeypatch.setattr(flowbee, "_wait_for_result", render)
    monkeypatch.setattr(flowbee, "_download", AsyncMock(return_value=b"ID3fake"))

    plugin.request.payload = {"title": "测试歌曲"}
    assert (await plugin.route("library/generate")())["job"]["status"] == "running"
    await asyncio.gather(*list(instance._tasks))
    assert player.await_args_list == [
        call(None, "123"),
        call(None, "222"),
        call(None, "456"),
    ]
    detect.assert_awaited_once()
    render.assert_awaited_once()
    request = render.await_args.args[-1]
    assert request["url"] == "https://music.163.com/song?id=456"
    assert "song" not in request
    assert (request["start"], request["duration"]) == (expected_start, 25)
    assert (request["pitch"], request["pitch_mode"]) == (-2, "no-change")
    state = await plugin.route("library/list")()
    assert state["job"]["status"] == "succeeded"
    saved = state["songs"][0]
    assert saved["parameters"]["auto_pitch"] is True
    assert saved["parameters"]["pitch"] == 2
    assert saved["pitch_result"] == {"semitones": -2, "mode": "auto", "detail": ""}
    assert saved["pitch_label"] == "实际移调 -2 半音（自动）"


@pytest.mark.parametrize(
    ("trial_start", "clip_start", "auto_clip_start", "full_song", "fallback_detail"),
    [
        (0, 3, False, False, ""),
        (0, 60, True, False, ""),
        (0, 60, False, False, "网易云 456 试听只有 30 秒，无法对齐所选的 60–85 秒"),
        (10, 10, False, False, "网易云 456 试听范围 10–40 秒，无法覆盖生成区间"),
        (0, 0, False, True, "网易云 456 只提供试听，无法分析整首"),
    ],
)
async def test_flowbee_uses_only_a_preview_that_covers_the_same_clip(
    monkeypatch, trial_start, clip_start, auto_clip_start, full_song, fallback_detail
):
    url = "https://music.163.com/song?id=456"
    search = AsyncMock()
    monkeypatch.setattr(flowbee, "search", search)
    monkeypatch.setattr(flowbee, "_full_source", AsyncMock(return_value=(url, 150)))
    monkeypatch.setattr(
        netease,
        "_player_row",
        AsyncMock(
            return_value={
                "url": "preview",
                "time": 30000,
                "freeTrialInfo": {"start": trial_start, "end": trial_start + 30},
            }
        ),
    )
    monkeypatch.setattr(
        netease, "lyric_timestamps", AsyncMock(return_value=(5, 9, 13, 17, 21, 25))
    )
    download = AsyncMock()
    monkeypatch.setattr(netease, "download_audio", download)
    render = AsyncMock(return_value={"title": "歌曲"})
    monkeypatch.setattr(flowbee, "_wait_for_result", render)
    monkeypatch.setattr(flowbee, "_download", AsyncMock(return_value=b"ID3fake"))
    analyzer = AsyncMock()
    analyzer.analyze.return_value = PitchResult(-3, "auto")

    result = await flowbee.generate(
        None,
        "key",
        flowbee.SongQuery("歌曲", MISAKI_VOICE, netease_id="456"),
        Settings(
            auto_clip_start=auto_clip_start,
            auto_pitch=True,
            clip_start=clip_start,
            full_song=full_song,
        ),
        analyzer=analyzer,
    )

    search.assert_not_awaited()
    render.assert_awaited_once()
    payload = render.await_args.args[-1]
    assert (result.netease_id, payload["url"]) == ("456", url)
    if fallback_detail:
        assert result.pitch_result == PitchResult(0, "fallback", fallback_detail)
        assert (payload["start"], payload["pitch"]) == (clip_start, 0)
        download.assert_not_awaited()
        analyzer.analyze.assert_not_awaited()
    else:
        assert result.pitch_result == PitchResult(-3, "auto")
        download.assert_awaited_once()
        analyzer.analyze.assert_awaited_once()
        assert analyzer.analyze.await_args.kwargs == {
            "start": 4 if auto_clip_start else clip_start,
            "duration": 25,
            "expected": 25,
        }
        assert (payload["start"], payload["pitch"]) == (
            analyzer.analyze.await_args.kwargs["start"],
            -3,
        )


async def test_flowbee_auto_fallback_submits_once_and_reports_manual_total(monkeypatch):
    error = "生成区间内可确认的主唱音高不足"
    analyzer = AsyncMock()
    analyzer.analyze.side_effect = PitchError(error)
    source = AsyncMock(return_value=("456", [60], 100))
    monkeypatch.setattr(flowbee, "_source_for_pitch", source)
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


@pytest.mark.parametrize("auto_clip_start", [True, False])
async def test_library_regenerate_analyzes_recording_without_timed_lyrics(
    plugin, monkeypatch, auto_clip_start
):
    instance = plugin.instance
    plugin.config.update(flowbee_api_key="flowbee-test")
    settings = Settings(auto_pitch=True, auto_clip_start=auto_clip_start)
    song = instance.library.new_song(
        {"title": "地獄の大王", "voice": MISAKI_VOICE},
        provider="flowbee",
        origin="preload",
        parameters=library.version_parameters(settings),
    )
    monkeypatch.setattr(plugin.main.media, "ffmpeg_path", lambda: "ffmpeg")
    monkeypatch.setattr(plugin.main.media, "validate_mp3", AsyncMock())
    await instance.library.save_mp3(song, b"saved version")
    monkeypatch.setattr(instance.singer, "session", AsyncMock(return_value=None))
    monkeypatch.setattr(flowbee, "search", AsyncMock(return_value=[{"id": "4917021"}]))
    monkeypatch.setattr(
        netease, "_player_row", AsyncMock(return_value={"url": "full", "time": 142445})
    )
    monkeypatch.setattr(netease, "_json", AsyncMock(return_value={"pureMusic": True}))
    monkeypatch.setattr(netease, "download_audio", AsyncMock())
    error = "60–85 秒内检出 0.00 秒可靠音高，至少需要 1.00 秒"
    detect = AsyncMock(side_effect=[InsufficientPitch(error), PitchResult(0, "auto")])
    monkeypatch.setattr(instance.singer.pitch_analyzer, "analyze", detect)
    render = AsyncMock(return_value={"title": song.title})
    monkeypatch.setattr(flowbee, "_wait_for_result", render)
    monkeypatch.setattr(
        flowbee, "_download", AsyncMock(return_value=b"updated version")
    )

    plugin.request.payload = {"reference": song.reference}
    assert (await plugin.route("library/regenerate")())["job"]["status"] == "running"
    await asyncio.gather(*list(instance._tasks))

    job = (await plugin.route("library/progress")())["job"]
    assert job["status"] == "succeeded"
    assert f"{error}。" in job["logs"]
    render.assert_awaited_once()
    payload = render.await_args.args[-1]
    starts = [call.kwargs["start"] for call in detect.await_args_list]
    if auto_clip_start:
        assert starts == [60, 48]
        assert payload["url"] == "https://music.163.com/song?id=4917021"
        assert payload["start"] == 48
        assert job["song"]["pitch_label"] == "实际移调 0 半音（自动）"
    else:
        assert starts == [60]
        assert payload["start"] == 60
        assert job["song"]["pitch_label"] == f"实际移调 0 半音（回退手动，{error}）"


@pytest.mark.parametrize(
    ("missing_url", "expected"),
    [
        (True, "网易云 456 播放接口未返回音频直链（接口 code=-110）"),
        (False, "网易云 456 音频下载失败（HTTP 403）"),
    ],
)
async def test_source_failure_keeps_provider_code_without_exposing_audio_url(
    monkeypatch, tmp_path, missing_url, expected
):
    direct = "https://audio.example/source?token=temporary"
    monkeypatch.setattr(
        netease,
        "_json",
        AsyncMock(
            return_value={
                "data": [{"code": -110, "url": None if missing_url else direct}]
            }
        ),
    )

    async def download(*args):
        response_error = aiohttp.ClientResponseError(
            None, (), status=403, message=direct
        )
        raise netease.MusicError("下载歌曲失败，请稍后再试。") from response_error

    monkeypatch.setattr(netease, "download_audio", download)
    payload = {"url": "https://music.163.com/song?id=456", "start": 60, "duration": 25}
    with pytest.raises(PitchError) as raised:
        await flowbee._source_for_pitch(None, "key", payload, tmp_path / "source.mp3")
    assert str(raised.value) == expected


async def test_nearby_analysis_stays_within_the_flowbee_start_limit(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(
        netease,
        "playback",
        AsyncMock(return_value=netease.Playback("full", 4000, None)),
    )
    monkeypatch.setattr(netease, "lyric_timestamps", AsyncMock(return_value=()))
    monkeypatch.setattr(netease, "download_audio", AsyncMock())
    payload = {
        "url": "https://music.163.com/song?id=456",
        "start": CLIP_START_MAX,
        "duration": 25,
    }
    _, starts, _ = await flowbee._source_for_pitch(
        None, "key", payload, tmp_path / "source.mp3", auto_clip_start=True
    )
    assert starts == [CLIP_START_MAX, CLIP_START_MAX - 12]
