import asyncio
import hashlib
from collections import Counter
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from astrbot_plugin_song import pitch

MODEL = b"test RMVPE weights"


@pytest.fixture(autouse=True)
def model_weights(monkeypatch):
    monkeypatch.setattr(pitch, "_MODEL_BYTES", len(MODEL))
    monkeypatch.setattr(pitch, "_MODEL_SHA256", hashlib.sha256(MODEL).hexdigest())
    monkeypatch.setenv("no_proxy", "127.0.0.1")


@pytest.fixture
def analyzer(tmp_path):
    return pitch.PitchAnalyzer(tmp_path)


def set_sources(monkeypatch, server):
    sources = tuple(str(server.make_url(path)) for path in ("/primary", "/mirror"))
    monkeypatch.setattr(pitch, "_MODEL_URLS", sources)


@pytest.mark.parametrize(
    ("status", "body"), [(503, b""), (200, MODEL[:4]), (200, b"x" * len(MODEL))]
)
async def test_mirror_recovers_and_verified_cache_works_offline(
    analyzer, monkeypatch, status, body
):
    requests = []

    async def handler(request):
        requests.append(request.path)
        if request.path == "/primary":
            return web.Response(status=status, body=body)
        return web.Response(body=MODEL)

    app = web.Application()
    app.router.add_get("/{source}", handler)
    async with TestServer(app) as server:
        set_sources(monkeypatch, server)
        await analyzer._ensure_weights()

    assert requests == ["/primary", "/mirror"]
    assert analyzer.model_path.read_bytes() == MODEL
    # A new analyzer must recognize the file even when both endpoints are down.
    await pitch.PitchAnalyzer(analyzer.model_path.parent)._ensure_weights()


async def test_invalid_weights_do_not_replace_existing_cache(analyzer, monkeypatch):
    analyzer.model_path.write_bytes(b"old cached file")
    requests = []

    async def handler(request):
        requests.append(request.path)
        return web.Response(body=b"x" * len(MODEL))

    app = web.Application()
    app.router.add_get("/{source}", handler)
    async with TestServer(app) as server:
        set_sources(monkeypatch, server)
        with pytest.raises(pitch.PitchError, match="校验"):
            await analyzer._ensure_weights()

    assert requests == ["/primary", "/mirror"]
    assert analyzer.model_path.read_bytes() == b"old cached file"
    assert list(analyzer.model_path.parent.iterdir()) == [analyzer.model_path]


async def test_model_download_uses_configured_http_proxy(analyzer, monkeypatch):
    requests = []

    async def proxy(request):
        requests.append(request.path)
        return web.Response(body=MODEL)

    app = web.Application()
    app.router.add_get("/weights", proxy)
    async with TestServer(app) as server:
        monkeypatch.setenv("http_proxy", str(server.make_url("/")))
        monkeypatch.setenv("no_proxy", "example.invalid")
        monkeypatch.setattr(pitch, "_MODEL_URLS", ("http://127.0.0.1:1/weights",))
        await analyzer._ensure_weights()

    assert requests == ["/weights"]
    assert analyzer.model_path.read_bytes() == MODEL


async def test_cache_write_failure_does_not_try_mirror(analyzer, monkeypatch):
    requests = []

    async def handler(request):
        requests.append(request.path)
        return web.Response(body=MODEL)

    # A directory at the file destination prevents the atomic installation.
    analyzer.model_path.mkdir()
    app = web.Application()
    app.router.add_get("/{source}", handler)
    async with TestServer(app) as server:
        set_sources(monkeypatch, server)
        with pytest.raises(pitch.PitchError, match="缓存"):
            await analyzer._ensure_weights()

    assert requests == ["/primary"]
    assert analyzer.model_path.is_dir()
    assert list(analyzer.model_path.parent.iterdir()) == [analyzer.model_path]


async def test_cancelled_download_cleans_up_and_skips_mirror(analyzer, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()
    requests = []

    async def handler(request):
        requests.append(request.path)
        response = web.StreamResponse()
        await response.prepare(request)
        await response.write(MODEL[:4])
        started.set()
        await release.wait()
        return response

    app = web.Application()
    app.router.add_get("/{source}", handler)
    async with TestServer(app) as server:
        set_sources(monkeypatch, server)
        download = asyncio.create_task(analyzer._ensure_weights())
        try:
            await asyncio.wait_for(started.wait(), 5)
        finally:
            download.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await download

    assert requests == ["/primary"]
    assert not list(analyzer.model_path.parent.iterdir())


async def test_page_starts_one_download_and_reports_progress(plugin, monkeypatch):
    analyzer = plugin.instance.singer.pitch_analyzer
    release = asyncio.Event()
    requests = []

    async def handler(request):
        requests.append(request.path)
        response = web.StreamResponse()
        await response.prepare(request)
        await response.write(MODEL[:4])
        await release.wait()
        await response.write(MODEL[4:])
        return response

    async def wait_for_chunk():
        while True:
            status = await plugin.route("pitch-model")()
            if status["downloaded_bytes"] == 4:
                return status
            await asyncio.sleep(0.01)

    app = web.Application()
    app.router.add_get("/{source}", handler)
    async with TestServer(app) as server:
        set_sources(monkeypatch, server)
        start = plugin.route("pitch-model/download")
        assert (await start())["activity"] == "checking"
        task = analyzer._download_task
        try:
            status = await asyncio.wait_for(wait_for_chunk(), 5)
            assert status["activity"] == "downloading"
            assert status["cached_bytes"] is None
            assert (await start())["activity"] == "downloading"
            assert analyzer._download_task is task
            plugin.request.payload = {"confirmed": True}
            assert (await plugin.route("pitch-model/delete")())["status"] == 409
        finally:
            release.set()
            await asyncio.wait_for(task, 5)

    assert requests == ["/primary"]
    assert (await plugin.route("pitch-model")()) == {
        "size_bytes": len(MODEL),
        "cached_bytes": len(MODEL),
        "activity": "",
        "downloaded_bytes": None,
        "error": "",
    }


async def test_delete_requires_confirmation_and_next_auto_analysis_reloads(
    plugin, monkeypatch
):
    analyzer = plugin.instance.singer.pitch_analyzer
    analyzer.model_path.parent.mkdir(parents=True)
    analyzer.model_path.write_bytes(MODEL)
    other = analyzer.model_path.with_name("other-model.onnx")
    other.write_bytes(b"keep")
    loaded = []

    class Model:
        def __init__(self, path):
            loaded.append(path.read_bytes())

        def notes(self, pcm, cancel):
            return Counter({60: 160})

    monkeypatch.setattr(pitch, "_Rmvpe", Model)
    monkeypatch.setattr(
        pitch.media,
        "decode_for_pitch",
        AsyncMock(return_value=b"\0" * (4 * pitch._SAMPLE_RATE)),
    )

    async def analyze():
        return await analyzer.analyze(
            None, ("F3", "D5"), start=0, duration=1, expected=1
        )

    requests = []

    async def handler(request):
        requests.append(request.path)
        return web.Response(body=MODEL)

    app = web.Application()
    app.router.add_get("/{source}", handler)
    async with TestServer(app) as server:
        set_sources(monkeypatch, server)
        assert (await analyze()).mode == "auto"
        assert not requests
        delete = plugin.route("pitch-model/delete")
        plugin.request.payload = {"confirmed": "true"}
        assert (await delete())["status"] == 400
        assert analyzer.model_path.is_file()
        plugin.request.payload = {"confirmed": True}
        plugin.request.username = None
        assert (await delete())["status"] == 401
        plugin.request.username = "admin"
        async with analyzer._lock:
            assert (await delete())["status"] == 409
        assert (await delete())["cached_bytes"] is None
        assert not analyzer.model_path.exists()
        assert other.read_bytes() == b"keep"
        assert analyzer._rmvpe is None
        assert (await analyze()).mode == "auto"

    assert requests == ["/primary"]
    assert loaded == [MODEL, MODEL]


async def test_background_download_failure_can_be_retried(plugin, monkeypatch):
    analyzer = plugin.instance.singer.pitch_analyzer
    available = False

    async def handler(request):
        if available:
            return web.Response(body=MODEL)
        return web.Response(status=503)

    app = web.Application()
    app.router.add_get("/{source}", handler)
    async with TestServer(app) as server:
        set_sources(monkeypatch, server)
        start = plugin.route("pitch-model/download")
        status = plugin.route("pitch-model")
        await start()
        await asyncio.wait_for(analyzer._download_task, 5)
        failed = await status()
        assert not failed["activity"] and failed["cached_bytes"] is None
        assert "HTTP 503" in failed["error"]
        available = True
        assert not (await start())["error"]
        await asyncio.wait_for(analyzer._download_task, 5)
        ready = await status()
        assert ready["cached_bytes"] == len(MODEL) and not ready["error"]


async def test_unloading_plugin_stops_model_download(plugin, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()
    analyzer = plugin.instance.singer.pitch_analyzer

    async def handler(request):
        response = web.StreamResponse()
        await response.prepare(request)
        await response.write(MODEL[:4])
        started.set()
        await release.wait()
        return response

    app = web.Application()
    app.router.add_get("/{source}", handler)
    async with TestServer(app) as server:
        set_sources(monkeypatch, server)
        await plugin.route("pitch-model/download")()
        try:
            await asyncio.wait_for(started.wait(), 5)
            await asyncio.wait_for(plugin.instance.terminate(), 5)
        finally:
            release.set()

    assert analyzer._download_task.cancelled()
    assert not list(analyzer.model_path.parent.iterdir())
