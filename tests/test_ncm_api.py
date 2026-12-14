import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from astrbot_plugin_song import flowbee, ncm_api, netease
from astrbot_plugin_song.pitch import PitchAnalyzer, PitchResult
from astrbot_plugin_song.request_history import capture_generation
from astrbot_plugin_song.settings import MISAKI_VOICE, Settings

DIRECT = "https://m701.music.126.net/example.mp3?token=private"
SONG = flowbee.SongQuery("测试歌曲", MISAKI_VOICE, netease_id="456")
META = {
    "id": 456,
    "duration": 135600,
    "hMusic": {"size": 8, "bitrate": 320000},
    "sqMusic": {"size": 20, "bitrate": 970000},
}


class AudioResponse:
    def __init__(self, data=b"abcdefgh", length=8, status=200):
        self.content_length = length
        self.status = status
        self.content = self
        self.data = data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    def raise_for_status(self):
        pass

    async def iter_chunked(self, size):
        yield self.data


@pytest.fixture
def render(monkeypatch):
    submit = AsyncMock(return_value={"title": SONG.title})
    monkeypatch.setattr(flowbee, "_wait_for_result", submit)
    monkeypatch.setattr(flowbee, "_download", AsyncMock(return_value=b"cover"))
    return submit


@pytest.mark.parametrize("full", [False, True])
async def test_restricted_track_uses_verified_mp3_for_pitch_only(
    monkeypatch, tmp_path, render, full
):
    session = Mock()
    session.get.return_value = AudioResponse()
    monkeypatch.setattr(netease, "_player_row", AsyncMock(return_value={"code": -110}))
    monkeypatch.setattr(netease, "detail_rows", AsyncMock(return_value=[META]))
    monkeypatch.setattr(
        netease, "detail", AsyncMock(return_value=netease.Song("456", "测试", "", 135))
    )
    resolve = AsyncMock(return_value=DIRECT)
    monkeypatch.setattr(ncm_api, "_resolve_url", resolve)
    analyzer = PitchAnalyzer(tmp_path)
    log = []

    async def record(*, message):
        log.append(message)

    async def analyze(path, interval, *, start, duration, expected):
        assert path.read_bytes() == b"abcdefgh"
        assert (start, duration, expected) == (
            (0, 136, 135.6) if full else (60, 25, 25)
        )
        return PitchResult(-3, "auto")

    analyzer.analyze = analyze
    with capture_generation(record):
        result = await flowbee.generate(
            session,
            "key",
            SONG,
            Settings(auto_pitch=True, full_song=full, auto_clip_start=False),
            analyzer=analyzer,
        )
    resolve.assert_awaited_once_with(tmp_path / "ncm-api", "456")
    session.get.assert_called_once_with(
        DIRECT, headers=netease.HEADERS, allow_redirects=False
    )
    render.assert_awaited_once()
    payload = render.await_args.args[-1]
    assert result.pitch_result == PitchResult(-3, "auto")
    assert payload["url"] == "https://music.163.com/song?id=456"
    assert payload["pitch"] == -3 and payload["pitch_mode"] == "no-change"
    assert "private" not in repr(payload) + repr(log)
    assert any("ncm-api" in entry and "320 kbps MP3" in entry for entry in log)


@pytest.mark.parametrize(
    ("code", "url", "auto_pitch"),
    [
        (200, "", True),
        (-200, "", True),
        (None, "", True),
        (-110, "normal", True),
        (-110, "", False),
    ],
)
async def test_ncm_requires_auto_pitch_and_minus_110_without_a_url(
    monkeypatch, tmp_path, render, code, url, auto_pitch
):
    lookup = AsyncMock()
    monkeypatch.setattr(ncm_api, "resolve", lookup)
    monkeypatch.setattr(
        netease, "_player_row", AsyncMock(return_value={"url": url, "code": code})
    )
    monkeypatch.setattr(netease, "download_audio", AsyncMock())
    analyzer = PitchAnalyzer(tmp_path)
    analyzer.analyze = AsyncMock(return_value=PitchResult(1, "auto"))
    await flowbee.generate(
        None,
        "key",
        SONG,
        Settings(auto_pitch=auto_pitch, auto_clip_start=False),
        analyzer=analyzer,
    )
    lookup.assert_not_awaited()
    render.assert_awaited_once()
    assert analyzer.analyze.await_count == int(bool(url))


@pytest.mark.parametrize(
    "failure", [asyncio.TimeoutError(), OSError(DIRECT), ValueError(DIRECT)]
)
async def test_ncm_failure_keeps_manual_settings_and_submits_only_once(
    monkeypatch, tmp_path, render, failure
):
    monkeypatch.setattr(netease, "_player_row", AsyncMock(return_value={"code": -110}))
    monkeypatch.setattr(ncm_api, "resolve", AsyncMock(side_effect=failure))
    result = await flowbee.generate(
        None,
        "key",
        SONG,
        Settings(auto_pitch=True, pitch=4, auto_clip_start=False),
        analyzer=PitchAnalyzer(tmp_path),
    )
    assert result.pitch_result.mode == "fallback"
    assert "code=-110" in result.pitch_result.detail
    assert "private" not in result.pitch_result.detail
    render.assert_awaited_once()
    assert render.await_args.args[-1]["pitch"] == 4


@pytest.mark.parametrize(
    "response",
    [
        AudioResponse(length=7),
        AudioResponse(data=b"short", length=None),
        AudioResponse(status=302),
        AudioResponse(status=206),
    ],
)
async def test_partial_redirect_and_wrong_size_cannot_reach_analyzer(
    tmp_path, response
):
    session = Mock()
    session.get.return_value = response
    with pytest.raises(netease.MusicError, match="不匹配"):
        await netease.download_audio(
            session, DIRECT, tmp_path / "audio", verified_sizes={8: "MP3"}
        )


@pytest.mark.parametrize(
    "record",
    [{**META, "id": 123}, {**META, "duration": 0}, {"id": 456, "duration": 150000}],
)
async def test_metadata_must_identify_the_complete_recording(
    monkeypatch, tmp_path, record
):
    monkeypatch.setattr(ncm_api, "_resolve_url", AsyncMock(return_value=DIRECT))
    monkeypatch.setattr(netease, "detail_rows", AsyncMock(return_value=[record]))
    with pytest.raises(netease.MusicError, match="无法核实"):
        await ncm_api.resolve(None, tmp_path, "456")


@pytest.fixture
def worker(tmp_path, monkeypatch):
    (tmp_path / "node_modules/@neteasecloudmusicapienhanced/api").mkdir(parents=True)
    monkeypatch.setattr(ncm_api.shutil, "which", lambda name: "node")
    proc = Mock(returncode=0, communicate=AsyncMock(), wait=AsyncMock())
    spawn = AsyncMock(return_value=proc)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    return proc, spawn


@pytest.mark.parametrize(
    "song_id,url",
    [
        ("456", DIRECT.replace("https:", "http:")),
        ("123", DIRECT),
        ("456", "http://127.0.0.1/test"),
        ("456", "https://m701.music.126.net@evil.example/file"),
        ("456", "https://m701.music.126.net.evil.example/file"),
    ],
)
async def test_worker_only_returns_the_requested_cdn_url(
    worker, monkeypatch, tmp_path, song_id, url
):
    monkeypatch.setenv("FLOWBEE_API_KEY", "secret")
    proc, spawn = worker
    answer = json.dumps({"id": song_id, "url": url}).encode()
    proc.communicate.return_value = (b"provider logs\nSONG_SOURCE " + answer, None)
    if song_id == "456" and url.startswith("http://m701."):
        assert await ncm_api._resolve_url(tmp_path, "456") == DIRECT
    else:
        with pytest.raises(netease.MusicError):
            await ncm_api._resolve_url(tmp_path, "456")
    env = spawn.await_args.kwargs["env"]
    assert "FLOWBEE_API_KEY" not in env
    assert env["DISABLE_FLAC"] == "true"
    assert "--permission" in spawn.await_args.args
    assert not Path(env["TMPDIR"]).exists()


async def test_worker_is_reaped_on_cancellation(worker, tmp_path):
    proc, _ = worker
    proc.returncode = None
    proc.communicate.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await ncm_api._resolve_url(tmp_path, "456")
    proc.kill.assert_called_once()
    proc.wait.assert_awaited_once()
