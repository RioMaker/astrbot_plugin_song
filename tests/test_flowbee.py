import json
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from astrbot_plugin_song import flowbee
from astrbot_plugin_song.settings import Settings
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
                session, "fake-key", flowbee.SongQuery("晴天", ""), Settings()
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
                Settings(),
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
