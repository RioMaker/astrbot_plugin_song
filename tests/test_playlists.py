from unittest.mock import AsyncMock

import pytest


async def change(plugin, action, **fields):
    plugin.request.payload = {"action": action, **fields}
    return await plugin.route("playlists/change")()


async def tracks(plugin, monkeypatch):
    monkeypatch.setattr(plugin.main.media, "validate_mp3", AsyncMock())
    refs = []
    for full in (True, False):
        plugin.request.payload = {
            "title": "晴天",
            "artist": "周杰伦",
            "audio_base64": "SUQzZmFrZQ==",
            "full_song": full,
        }
        song = (await plugin.route("library/import")())["song"]
        refs.append(song["reference"])
    return refs


async def test_version_order_likes_renumber_and_delete(plugin, monkeypatch):
    full, clip = await tracks(plugin, monkeypatch)
    created = await change(plugin, "create", name=" 路上 ", references=[clip])
    key = created["id"]
    await change(plugin, "add", id=key, references=[clip, full, full])
    await change(plugin, "add", id="liked", references=[full])
    await change(plugin, "rename", id=key, name="通勤")
    plugin.request.payload = {"confirmed": True}
    await plugin.route("library/renumber")()
    get = plugin.route("playlists/list")
    assert (await get())["playlists"] == [
        {"id": "liked", "name": "喜欢的歌", "references": [full]},
        {"id": key, "name": "通勤", "references": [clip, full]},
    ]
    plugin.request.payload = {"reference": full, "enabled": True}
    await plugin.route("library/default")()
    await plugin.route("library/delete")()
    assert [p["references"] for p in (await get())["playlists"]] == [[], [clip]]
    removed = await change(plugin, "remove", id=key, references=[clip])
    assert removed["playlists"][1]["references"] == []
    assert len((await change(plugin, "delete", id=key))["playlists"]) == 1
    assert (await plugin.route("library/list")())["songs"][0]["reference"] == clip


async def test_playlists_belong_to_authenticated_account(plugin, monkeypatch):
    refs = await tracks(plugin, monkeypatch)
    key = (await change(plugin, "create", name="路上", references=refs))["id"]
    await change(plugin, "add", id="liked", references=refs)
    plugin.request.username = "other"
    assert (await plugin.route("playlists/list")())["playlists"] == [
        {"id": "liked", "name": "喜欢的歌", "references": []}
    ]
    assert (await change(plugin, "delete", id=key, owner="admin"))["status"] == 404
    assert (await change(plugin, "create", name="路上"))["id"] != key
    plugin.request.username = ""
    assert (await plugin.route("playlists/list")())["status"] == 401
    assert (await change(plugin, "create", name="路上"))["status"] == 401


@pytest.mark.parametrize(
    "name", ["", " ", "喜欢的歌", "全部歌曲", "仅整首", "x" * 41, 5]
)
async def test_reject_invalid_playlist_names(plugin, name):
    result = await change(plugin, "create", name=name)
    assert result["status"] in (400, 409)


async def test_playlist_changes_are_atomic(plugin, monkeypatch):
    refs = await tracks(plugin, monkeypatch)
    bad = [*refs, "#../outside"]
    assert (await change(plugin, "create", name="歌单", references=bad))[
        "status"
    ] == 404
    created = await change(plugin, "create", name="歌单")
    key = created["id"]
    assert (await change(plugin, "create", name=" 歌单 "))["status"] == 409
    assert (await change(plugin, "add", id=key, references=bad))["status"] == 404
    for invalid in ([], [None], "song"):
        assert (await change(plugin, "add", id=key, references=invalid))[
            "status"
        ] == 400
    assert (await change(plugin, "rename", id="liked", name="改名"))["status"] == 400
    assert (await change(plugin, "delete", id="liked"))["status"] == 400
    assert (await change(plugin, "add", id="all", references=refs))["status"] == 404
    assert (await plugin.route("playlists/list")())["playlists"] == created["playlists"]
