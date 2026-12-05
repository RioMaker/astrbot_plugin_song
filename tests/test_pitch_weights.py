import asyncio
import hashlib

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from astrbot_plugin_song import pitch

MODEL = b"test RMVPE weights"


@pytest.fixture
def analyzer(tmp_path, monkeypatch):
    monkeypatch.setattr(pitch, "_MODEL_BYTES", len(MODEL))
    monkeypatch.setattr(pitch, "_MODEL_SHA256", hashlib.sha256(MODEL).hexdigest())
    monkeypatch.setenv("no_proxy", "127.0.0.1")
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
