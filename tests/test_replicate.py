import types

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from astrbot_plugin_song.replicate_api import Replicate, ReplicateError


@pytest.fixture
async def api():
    state = {
        "statuses": ["processing", "succeeded"],
        "final": {},
        "fail": {},
        "hits": [],
        "cancelled": False,
    }

    def failure(name):
        queue = state["fail"].get(name)
        if queue:
            return web.json_response({"detail": "x"}, status=queue.pop(0))
        return None

    async def account(request):
        state["hits"].append("account")
        state["auth"] = request.headers.get("Authorization")
        failed = failure("account")
        if failed is not None:
            return failed
        return web.json_response({"username": "rio"})

    async def model(request):
        state["hits"].append("model")
        return web.json_response({"latest_version": {"id": "a" * 64}})

    async def files(request):
        form = await request.post()
        uploaded = form["content"]
        state["upload"] = uploaded.file.read()
        state["file_type"] = uploaded.content_type
        failed = failure("files")
        if failed is not None:
            return failed
        return web.json_response({"urls": {"get": "https://api.replicate.com/f"}})

    async def create(request):
        state["hits"].append("create")
        state["body"] = await request.json()
        failed = failure("create")
        if failed is not None:
            return failed
        return web.json_response({"id": "p1", "status": "starting"})

    async def poll(request):
        status = state["statuses"].pop(0)
        body = {"id": "p1", "status": status}
        if status == "succeeded":
            body["output"] = str(request.url.with_path("/out.mp3"))
        body.update(state["final"])
        return web.json_response(body)

    async def cancel(request):
        state["cancelled"] = True
        return web.json_response({"id": "p1", "status": "canceled"})

    async def output(request):
        return web.Response(body=b"ID3" + b"0" * 100, content_type="audio/mpeg")

    app = web.Application()
    app.router.add_get("/account", account)
    app.router.add_get("/models/o/m", model)
    app.router.add_post("/files", files)
    app.router.add_post("/predictions", create)
    app.router.add_get("/predictions/p1", poll)
    app.router.add_post("/predictions/p1/cancel", cancel)
    app.router.add_get("/out.mp3", output)
    server = TestServer(app)
    await server.start_server()
    session = aiohttp.ClientSession()
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)

    async def factory():
        return session

    client = Replicate(factory, str(server.make_url("")), sleep)
    yield types.SimpleNamespace(client=client, state=state, sleeps=sleeps)
    await session.close()
    await server.close()


async def test_account_and_auth_errors(api):
    assert await api.client.account("r8_t") == "rio"
    assert api.state["auth"] == "Bearer r8_t"
    api.state["fail"]["account"] = [401]
    with pytest.raises(ReplicateError, match="Token 无效"):
        await api.client.account("r8_t")


async def test_reads_retry_transient_errors(api):
    api.state["fail"]["account"] = [503, 429]
    assert await api.client.account("r8_t") == "rio"
    assert len(api.sleeps) == 2


async def test_create_prediction_is_not_retried_on_5xx(api):
    api.state["fail"]["create"] = [503]
    with pytest.raises(ReplicateError):
        await api.client.predict("r8_t", "v", {}, 60)
    assert api.state["hits"].count("create") == 1


async def test_full_prediction_flow(api, tmp_path):
    version = await api.client.version("r8_t", "o/m")
    assert version == "a" * 64
    assert await api.client.version("r8_t", "o/m") == version
    assert api.state["hits"].count("model") == 1
    assert await api.client.version("r8_t", "o/m", "f" * 64) == "f" * 64

    clip = tmp_path / "clip.wav"
    clip.write_bytes(b"RIFFdata")
    url = await api.client.upload("r8_t", clip)
    assert api.state["upload"] == b"RIFFdata"

    statuses = []
    output = await api.client.predict(
        "r8_t", version, {"song_input": url}, 60, statuses.append
    )
    assert statuses == ["starting", "processing", "succeeded"]
    assert api.state["body"] == {"version": version, "input": {"song_input": url}}

    target = tmp_path / "out.mp3"
    await api.client.download(output, target)
    assert target.read_bytes().startswith(b"ID3")


async def test_zip_upload_reopens_file_on_retry(api, tmp_path):
    path = tmp_path / "model.zip"
    path.write_bytes(b"zip archive")
    api.state["fail"]["files"] = [503]
    assert await api.client.upload("r8_t", path) == "https://api.replicate.com/f"
    assert api.state["file_type"] == "application/zip"
    assert api.state["upload"] == b"zip archive"
    assert len(api.sleeps) == 1


async def test_failed_prediction_is_explained(api):
    api.state["statuses"] = ["failed"]
    api.state["final"] = {"error": "index 0 is out of bounds for axis 0", "logs": ""}
    with pytest.raises(ReplicateError, match="index"):
        await api.client.predict("r8_t", "v", {}, 60)


async def test_timeout_cancels_prediction(api):
    with pytest.raises(ReplicateError, match="超时"):
        await api.client.predict("r8_t", "v", {}, 0)
    assert api.state["cancelled"]
