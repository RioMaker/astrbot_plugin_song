import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from astrbot_plugin_song import flowbee, netease
from astrbot_plugin_song.pitch import PitchResult
from astrbot_plugin_song.settings import MISAKI_VOICE, Settings
from conftest import LONG_FLOWBEE_VOICE


@pytest.mark.parametrize("job_id", ["job_1", "task_aB3D5fG7hJ9kL2mN4pQ6rS8tU0vW1xYz"])
async def test_flowbee_submits_once_and_polls_until_audio_is_ready(monkeypatch, job_id):
    methods = []
    result_url = "https://flowbee.top/example.mp3"

    async def submit(request):
        methods.append(request.method)
        assert request.headers["Authorization"] == "Bearer fake-key"
        body = await request.json()
        assert (body["model"], body["song"], body["voice"]) == (
            "sing-song",
            "晴天",
            LONG_FLOWBEE_VOICE,
        )
        assert body["instrumental_volume"] == -6
        return web.json_response({"id": job_id, "status": "queued"})

    async def poll(request):
        methods.append(request.method)
        assert request.headers["Authorization"] == "Bearer fake-key"
        assert request.match_info["job"] == job_id
        return web.json_response(
            {
                "status": "succeeded",
                "audio_url": result_url,
                "title": "晴天",
                "artist": "周杰伦",
                "duration_seconds": 24,
            }
        )

    async def download(session, url):
        assert url == result_url
        return b"MP3"

    app = web.Application()
    app.router.add_post("/jobs", submit)
    app.router.add_get("/jobs/{job}", poll)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        monkeypatch.setattr(flowbee, "JOBS_URL", str(server.make_url("/jobs")))
        monkeypatch.setattr(flowbee, "POLL_SECONDS", 0)
        monkeypatch.setattr(flowbee, "_download", download)
        monkeypatch.setattr(flowbee, "search", AsyncMock(return_value=[]))
        cover = await flowbee.generate(
            session,
            "fake-key",
            flowbee.SongQuery("晴天", LONG_FLOWBEE_VOICE),
            Settings(),
            {"instrumental_volume": -6},
        )
    assert methods == ["POST", "GET"]
    assert cover.audio == b"MP3"
    assert (cover.title, cover.artist, cover.seconds) == ("晴天", "周杰伦", 24)


@pytest.mark.parametrize("job_fields", [{}, {"id": "task_unsafe/path"}])
async def test_flowbee_invalid_job_id_reports_trace_without_resubmitting(
    monkeypatch, caplog, job_fields
):
    methods = []

    async def respond(request):
        methods.append(request.method)
        if request.method != "POST":
            return web.Response(status=404)
        return web.json_response(
            {**job_fields, "status": "queued", "extra": "raw gateway body"},
            status=202,
            headers={"X-OneAPI-Request-Id": "relay-request-id"},
        )

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", respond)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        monkeypatch.setattr(flowbee, "JOBS_URL", str(server.make_url("/jobs")))
        monkeypatch.setattr(flowbee, "POLL_SECONDS", 0)
        with pytest.raises(flowbee.FlowBeeError, match="有效的任务编号") as raised:
            await flowbee.generate(
                session,
                "fake-key",
                flowbee.SongQuery("晴天", ""),
                Settings(auto_clip_start=False),
            )
    assert methods == ["POST"]
    message = str(raised.value)
    assert "HTTP 202" in message and "请求 ID relay-request-id" in message
    assert message in caplog.text
    for unexpected in ("task_unsafe/path", "fake-key", "raw gateway body"):
        assert unexpected not in caplog.text


@pytest.mark.parametrize(
    ("status", "request_headers", "request_id"),
    [
        (503, {}, ""),
        (400, {"X-OneAPI-Request-Id": "flowbee-id_42"}, "flowbee-id_42"),
        (400, {"X-Request-Id": "proxy-request-42"}, "proxy-request-42"),
        (400, {"X-OneAPI-Request-Id": "invalid id"}, ""),
    ],
)
async def test_flowbee_reports_failure_without_resubmitting(
    monkeypatch, caplog, status, request_headers, request_id
):
    calls = 0

    async def submit(request):
        nonlocal calls
        calls += 1
        assert (await request.json())["voice"] == LONG_FLOWBEE_VOICE
        return web.json_response(
            {"detail": "unknown voice", "extra": "raw gateway body"},
            status=status,
            headers=request_headers,
        )

    app = web.Application()
    app.router.add_post("/jobs", submit)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        monkeypatch.setattr(flowbee, "JOBS_URL", str(server.make_url("/jobs")))
        with pytest.raises(flowbee.FlowBeeError, match=f"HTTP {status}") as raised:
            await flowbee.generate(
                session,
                "fake-key",
                flowbee.SongQuery("晴天", LONG_FLOWBEE_VOICE),
                Settings(auto_clip_start=False),
            )
    assert calls == 1
    if status == 400:
        message = str(raised.value)
        assert LONG_FLOWBEE_VOICE in message
        assert message in caplog.text
        assert "POST" in caplog.text and "/jobs" in caplog.text
        assert "fake-key" not in caplog.text
        assert "raw gateway body" not in caplog.text
        if request_id:
            assert f"请求 ID {request_id}" in message
        else:
            assert "请求 ID" not in message


@pytest.mark.parametrize("seconds", [238, 601])
async def test_full_song_resolves_a_direct_recording_before_rendering(
    monkeypatch, seconds
):
    async def search(request):
        assert request.headers["Authorization"] == "Bearer fake-key"
        body = await request.json()
        assert body["model"] == "sing-search"
        params = json.loads(body["messages"][0]["content"])
        assert params["query"] == "晴天 周杰伦" and params["source"] == "netease"
        block = {
            "data": [
                {"url": "https://music.163.com/song?id=1", "duration_seconds": seconds}
            ]
        }
        return web.json_response(
            {"choices": [{"message": {"content": json.dumps(block)}}]}
        )

    app = web.Application()
    app.router.add_post("/chat/completions", search)
    song = SimpleNamespace(title="晴天", artist="周杰伦", voice="xue", netease_id="")
    settings = Settings(full_song=True, clip_start=60, clip_duration=25)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        monkeypatch.setattr(
            flowbee, "CHAT_URL", str(server.make_url("/chat/completions"))
        )
        if seconds > flowbee.MAX_SONG_SECONDS:
            with pytest.raises(flowbee.FlowBeeError, match="10 分钟"):
                await flowbee.build_full_payload(session, "fake-key", song, settings)
            return
        payload, expected = await flowbee.build_full_payload(
            session, "fake-key", song, settings
        )
    assert expected == 238
    assert payload["url"] == "https://music.163.com/song?id=1"
    assert payload["start"] == 0 and payload["duration"] == 239
    assert "song" not in payload


@pytest.mark.parametrize("by_link", [False, True])
async def test_auto_clip_submits_the_resolved_recording_and_new_window(
    monkeypatch, by_link
):
    song = flowbee.SongQuery(
        "测试歌曲", MISAKI_VOICE, netease_id="456" if by_link else None
    )
    search = AsyncMock(return_value=[{"id": "456", "duration_seconds": 140}])
    detail = AsyncMock(return_value=netease.Song("456", "测试歌曲", "", 140))
    timestamps = AsyncMock(return_value=(100.2, 104, 108, 112, 116, 120))
    render = AsyncMock(return_value={"title": "测试歌曲"})
    analyzer = AsyncMock()
    analyzer.analyze.return_value = PitchResult(-2, "auto")
    monkeypatch.setattr(flowbee, "search", search)
    monkeypatch.setattr(netease, "detail", detail)
    monkeypatch.setattr(netease, "lyric_timestamps", timestamps)
    monkeypatch.setattr(
        netease, "playback", AsyncMock(return_value=netease.Playback("full", 140, None))
    )
    monkeypatch.setattr(netease, "download_audio", AsyncMock())
    monkeypatch.setattr(flowbee, "_wait_for_result", render)
    monkeypatch.setattr(flowbee, "_download", AsyncMock(return_value=b"MP3"))

    result = await flowbee.generate(
        None, "fake", song, Settings(auto_pitch=by_link), analyzer=analyzer
    )
    timestamps.assert_awaited_once_with(None, "456")
    render.assert_awaited_once()
    payload = render.await_args.args[-1]
    assert (result.netease_id, payload["start"], payload["duration"]) == ("456", 99, 25)
    assert (
        payload["url"] == "https://music.163.com/song?id=456" and "song" not in payload
    )
    detail.assert_not_awaited()
    if by_link:
        search.assert_not_awaited()
        assert analyzer.analyze.await_args.kwargs["start"] == payload["start"]
        assert payload["pitch"] == -2
    else:
        search.assert_awaited_once_with(None, "fake", "测试歌曲", limit=1)


@pytest.mark.parametrize("automatic", [True, False])
async def test_flowbee_keeps_the_fixed_start_when_lyrics_are_unavailable(
    monkeypatch, automatic
):
    timestamps = AsyncMock(return_value=None)
    monkeypatch.setattr(netease, "lyric_timestamps", timestamps)
    render = AsyncMock(return_value={"title": "测试歌曲"})
    monkeypatch.setattr(flowbee, "_wait_for_result", render)
    monkeypatch.setattr(flowbee, "_download", AsyncMock(return_value=b"MP3"))
    song = flowbee.SongQuery("测试歌曲", "", netease_id="456")
    settings = Settings(auto_clip_start=automatic, clip_start=44)
    await flowbee.generate(None, "fake", song, settings)
    assert timestamps.await_count == int(automatic)
    render.assert_awaited_once()
    assert render.await_args.args[-1]["start"] == 44


async def test_full_song_prefers_the_supplied_netease_id(monkeypatch):
    async def track(session, song_id):
        assert song_id == "123"
        return "https://cdn.example/audio.mp3", 242.5, None

    monkeypatch.setattr(flowbee.netease, "track", track)
    song = SimpleNamespace(title="自用歌名", artist="", voice="", netease_id="123")
    payload, seconds = await flowbee.build_full_payload(
        None, "fake-key", song, Settings()
    )
    assert seconds == 242.5
    assert payload["url"] == "https://music.163.com/song?id=123"
    assert payload["duration"] == 243 and payload["start"] == 0


@pytest.mark.parametrize(
    "playback", [("", 0, None), ("preview", 30, 30), ("full", 0, None)]
)
async def test_full_song_uses_exact_recording_details_if_playback_has_no_full_length(
    monkeypatch, playback
):
    recording = netease.Song("123", "原曲名", "", 138)
    detail = AsyncMock(return_value=recording)
    search = AsyncMock(return_value=[])
    monkeypatch.setattr(netease, "track", AsyncMock(return_value=playback))
    monkeypatch.setattr(netease, "detail", detail)
    monkeypatch.setattr(flowbee, "search", search)
    song = flowbee.SongQuery("歌库里的自定义歌名", "", netease_id="123")

    payload, seconds = await flowbee.build_full_payload(
        None, "fake-key", song, Settings()
    )

    detail.assert_awaited_once_with(None, "123")
    search.assert_not_awaited()
    assert payload["url"] == recording.url
    assert (payload["start"], payload["duration"], seconds) == (0, 139, 138)


async def test_full_song_resolves_nero_alias_and_fills_in_missing_duration(monkeypatch):
    recording = netease.Song("1911478715", "Padoru Padoru (Remix)", "Mr. Stefan I", 138)

    async def search(session, token, query):
        if query != "Padoru Padoru":
            return []
        return [
            {"id": recording.id, "url": recording.url, "duration_seconds": None},
            {
                "id": "456",
                "url": "https://music.163.com/song?id=456",
                "duration_seconds": 110,
            },
        ]

    details = AsyncMock(return_value={recording.id: recording})
    submit = AsyncMock(return_value={"title": recording.title})
    monkeypatch.setattr(flowbee, "search", search)
    monkeypatch.setattr(netease, "details", details)
    monkeypatch.setattr(flowbee, "_wait_for_result", submit)
    monkeypatch.setattr(flowbee, "_download", AsyncMock(return_value=b"MP3"))

    result = await flowbee.generate(
        None,
        "fake-key",
        flowbee.SongQuery("尼禄的圣诞歌", ""),
        Settings(full_song=True),
    )

    details.assert_awaited_once()
    assert recording.id in details.await_args.args[1]
    submit.assert_awaited_once()
    payload = submit.await_args.args[-1]
    assert payload["url"] == recording.url and "song" not in payload
    assert (payload["start"], payload["duration"], result.expected_seconds) == (
        0,
        139,
        138,
    )


async def test_full_song_keeps_exact_id_when_no_duration_is_available(monkeypatch):
    monkeypatch.setattr(netease, "track", AsyncMock(return_value=("", 0, None)))
    monkeypatch.setattr(netease, "detail", AsyncMock(return_value=None))
    monkeypatch.setattr(
        flowbee,
        "search",
        AsyncMock(
            return_value=[
                {
                    "id": "456",
                    "url": "https://music.163.com/song?id=456",
                    "duration_seconds": 110,
                }
            ]
        ),
    )
    submit = AsyncMock()
    monkeypatch.setattr(flowbee, "_wait_for_result", submit)

    with pytest.raises(flowbee.FlowBeeError, match="无法确认这首歌的原曲时长"):
        await flowbee.generate(
            None,
            "fake-key",
            flowbee.SongQuery("同名歌曲", "", netease_id="123"),
            Settings(full_song=True),
        )

    submit.assert_not_awaited()
