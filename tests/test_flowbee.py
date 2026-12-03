import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from astrbot_plugin_song import flowbee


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
