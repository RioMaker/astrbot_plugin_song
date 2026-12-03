from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest
from astrbot_plugin_song import media, netease, voice_files
from astrbot_plugin_song.library import snapshot_voice
from astrbot_plugin_song.settings import Settings, SettingsError, validate_voice
from astrbot_plugin_song.singer import Singer, SingError
from conftest import PluginUploadFile, voice_item


async def upload_weights(plugin, filename="SenrenBanka-Congyu.pth", content=b"weights"):
    plugin.request.uploads = [PluginUploadFile(filename, content)]
    return await plugin.route("voices/upload")()


def set_voice_draft(plugin, revision, model_id):
    name = "SenrenBanka-Congyu"
    plugin.request.payload = {
        "revision": revision,
        "changes": {
            "default_voice": name,
            "voices": [
                plugin.config["voices"][0],
                voice_item(name, model_url="", local_model_id=model_id),
            ],
        },
    }


@pytest.mark.parametrize("with_index", [False, True])
async def test_upload_publish_and_reload_voice(plugin, with_index):
    before = await plugin.route("state")()
    model_id = (await upload_weights(plugin))["local_model_id"]
    store = plugin.instance.singer.voice_files
    archive = store.archive(model_id)
    if with_index:
        plugin.request.uploads = [
            PluginUploadFile("SenrenBanka-Congyu.index", b"features")
        ]
        result = await plugin.route("voices/upload/<model_id>")(model_id=model_id)
        assert result == {"local_model_id": model_id}
    assert (await plugin.route("state")())["revision"] == before["revision"]
    assert not archive.exists()

    set_voice_draft(plugin, before["revision"], model_id)
    saved = await plugin.route("settings/save")()
    settings = Settings.read(plugin.config.saved, strict=True)
    voice = settings.resolve_voice()
    assert voice.name == saved["settings"]["default_voice"] == "SenrenBanka-Congyu"
    assert snapshot_voice(voice).local_model_id == model_id
    assert settings.find_voice("xue").model_url.endswith("/xue.zip")
    with ZipFile(archive) as package:
        assert package.read("voice.pth") == b"weights"
        if with_index:
            assert package.read("voice.index") == b"features"
        else:
            assert package.namelist() == ["voice.pth"]
    assert not list(store.staging.iterdir())


async def test_upload_rejects_unauthenticated_missing_and_invalid_parts(
    plugin, monkeypatch
):
    plugin.request.username = None
    assert (await upload_weights(plugin))["status"] == 401
    assert (
        await plugin.route("voices/upload/<model_id>")(model_id="a" * 32)
    )["status"] == 401
    plugin.request.username = "admin"
    plugin.request.uploads = ()
    assert (await plugin.route("voices/upload")())["status"] == 400
    assert (await upload_weights(plugin, "voice.zip"))["status"] == 400
    assert (await upload_weights(plugin, content=b""))["status"] == 400
    monkeypatch.setattr(voice_files, "MAX_VOICE_FILE_BYTES", 5)
    assert (await upload_weights(plugin, content=b"123456"))["status"] == 413
    model_id = (await upload_weights(plugin, "voice.PTH", b"12345"))["local_model_id"]
    plugin.request.uploads = [PluginUploadFile("voice.index", b"")]
    stage_index = plugin.route("voices/upload/<model_id>")
    assert (await stage_index(model_id=model_id))["status"] == 400
    assert (await stage_index(model_id="../outside"))["status"] == 404
    assert (await stage_index(model_id="a" * 32))["status"] == 404

    before = await plugin.route("state")()
    set_voice_draft(plugin, before["revision"], model_id)
    assert (await plugin.route("settings/save")())["status"] == 413
    assert not plugin.instance.singer.voice_files.archive(model_id).exists()


async def test_save_checks_uploaded_files_and_leaves_them_for_retry(plugin):
    before = await plugin.route("state")()
    set_voice_draft(plugin, before["revision"], "a" * 32)
    assert (await plugin.route("settings/save")())["status"] == 404

    model_id = (await upload_weights(plugin))["local_model_id"]
    archive = plugin.instance.singer.voice_files.archive(model_id)
    set_voice_draft(plugin, "stale", model_id)
    assert (await plugin.route("settings/save")())["status"] == 409
    set_voice_draft(plugin, before["revision"], model_id)
    plugin.config.fail_save = True
    assert (await plugin.route("settings/save")())["status"] == 500
    assert not archive.exists()
    assert (await plugin.route("state")())["revision"] == before["revision"]
    plugin.config.fail_save = False
    assert "settings" in await plugin.route("settings/save")()
    assert archive.is_file()


@pytest.mark.parametrize("model_id", ["../outside", "f" * 32])
def test_local_model_validation_rejects_bad_id_or_combined_source(model_id):
    with pytest.raises(SettingsError):
        validate_voice(voice_item(local_model_id=model_id))


async def test_singer_uploads_saved_zip_and_uses_its_returned_file_url(
    plugin, monkeypatch
):
    before = await plugin.route("state")()
    model_id = (await upload_weights(plugin))["local_model_id"]
    set_voice_draft(plugin, before["revision"], model_id)
    assert "settings" in await plugin.route("settings/save")()
    settings = Settings.read(plugin.config.saved)
    voice = settings.resolve_voice()
    singer = Singer(plugin.instance.singer.voice_files.directory.parent)
    song = netease.Song("123", "晴天", "周杰伦", 270)
    monkeypatch.setattr(
        netease, "pick", AsyncMock(return_value=netease.Pick(song, 60, 25, False))
    )
    monkeypatch.setattr(netease, "download", AsyncMock())
    monkeypatch.setattr(media, "trim", AsyncMock())
    monkeypatch.setattr(media, "validate_mp3", AsyncMock())
    singer.session = AsyncMock(return_value=None)
    song_url = "https://api.replicate.com/v1/files/audio"
    model_url = "https://api.replicate.com/v1/files/voice"
    singer.replicate.version = AsyncMock(return_value="version")
    singer.replicate.upload = AsyncMock(side_effect=[song_url, model_url])
    singer.replicate.predict = AsyncMock(return_value="https://example.com/cover.mp3")
    singer.replicate.download = AsyncMock()

    cover = await singer.sing(settings, song.title, voice)
    assert cover.voice == voice.label
    assert singer.replicate.upload.await_args_list[0].args[1].suffix == ".wav"
    assert (
        singer.replicate.upload.await_args_list[1].args[1]
        == singer.voice_files.archive(model_id)
    )
    payload = singer.replicate.predict.await_args.args[2]
    assert payload["song_input"] == song_url
    assert payload["custom_rvc_model_download_url"] == model_url
    assert voice.model_url == ""
    singer.voice_files.archive(model_id).unlink()
    with pytest.raises(SingError, match="找不到已上传的音色文件"):
        await singer.sing(settings, song.title, voice)
