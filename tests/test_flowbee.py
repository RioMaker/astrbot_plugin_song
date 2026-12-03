import json
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from astrbot_plugin_song import flowbee
from astrbot_plugin_song.settings import Settings


async def test_flowbee_submits_once_and_polls_until_audio_is_ready(monkeypatch):
    methods = []
    result_url = "https://flowbee.top/example.mp3"

    async def submit(request):
        methods.append(request.method)
        assert request.headers["Authorization"] == "Bearer fake-key"
        assert await request.json() == {"model": "sing-song", "song": "晴天"}
        return web.json_response({"id": "job_1", "status": "queued"})

    async def poll(request):
        methods.append(request.method)
        assert request.headers["Authorization"] == "Bearer fake-key"
        assert request.match_info["job"] == "job_1"
        return web.json_response({"status": "succeeded", "audio_url": result_url})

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
        audio = await flowbee.generate(
            session, "fake-key", {"model": "sing-song", "song": "晴天"}, 5
        )
    assert methods == ["POST", "GET"]
    assert audio == b"MP3"


async def test_flowbee_reports_failure_without_resubmitting(monkeypatch):
    calls = 0

    async def submit(request):
        nonlocal calls
        calls += 1
        return web.json_response({}, status=503)

    app = web.Application()
    app.router.add_post("/jobs", submit)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        monkeypatch.setattr(flowbee, "JOBS_URL", str(server.make_url("/jobs")))
        with pytest.raises(flowbee.FlowBeeError, match="HTTP 503"):
            await flowbee.generate(session, "fake-key", {"model": "sing-song"}, 5)
    assert calls == 1


@pytest.mark.parametrize("seconds", [238, 601])
async def test_full_song_resolves_a_direct_recording_before_rendering(
    monkeypatch, seconds
):
    async def search(request):
        assert request.headers["Authorization"] == "Bearer fake-key"
        body = await request.json()
        assert body["model"] == "sing-search"
        assert json.loads(body["messages"][0]["content"])["query"] == "晴天 周杰伦"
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
