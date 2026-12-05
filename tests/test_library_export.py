import json
from dataclasses import replace
from io import BytesIO
from pathlib import PurePosixPath
from unittest.mock import AsyncMock
from zipfile import ZIP_STORED, ZipFile

from astrbot_plugin_song import library
from astrbot_plugin_song.pitch import PitchResult
from starlette.responses import StreamingResponse

ROOT = "astrbot-song-library/"


async def test_export_packages_all_versions_with_catalog_and_provenance(
    plugin, monkeypatch
):
    monkeypatch.setattr(plugin.main.media, "validate_mp3", AsyncMock())
    plugin.config["flowbee_api_key"] = "flowbee-secret-example"
    catalog = plugin.instance.library
    fields = {"title": "晴天", "artist": "周杰伦", "netease_id": "1234567890123456789"}
    settings = plugin.instance.settings()
    full = catalog.new_song(
        {**fields, "voice": "coco"},
        full_song=True,
        origin="preload",
        provider="flowbee",
        parameters=library.version_parameters(
            replace(settings, generation_provider="flowbee", full_song=True)
        ),
    )
    whole_mp3 = b"ID3" + b"A" * (2 * 1024 * 1024)
    full = await catalog.save_mp3(
        replace(full, pitch_result=PitchResult(-3)), whole_mp3
    )
    voice = replace(
        settings.find_voice("xue"),
        model_url="https://example.org/voice.zip?token=private-url",
    )
    clip = catalog.new_song(
        {**fields, "voice": voice.label, "version_name": "旧版音色"},
        origin="online",
        provider="replicate",
        parameters=library.version_parameters(
            replace(settings, generation_provider="replicate", full_song=False)
        ),
        replicate_voice=voice,
    )
    clip = await catalog.save_mp3(clip, b"ID3clip")
    legacy = await catalog.save_mp3(catalog.new_song({"title": "另一首"}), b"ID3legacy")
    remark = r"../收藏\日本:晴天?"
    catalog.set_remark(full, remark)
    catalog.set_default(clip, True)
    catalog.cache_aliases((full.recording_key,), ("Fine Day",))

    response = await plugin.route("library/export")()
    assert isinstance(response, StreamingResponse)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    assert response.headers["content-disposition"].startswith(
        'attachment; filename="astrbot-song-library-'
    )
    assert response.headers["cache-control"] == "no-store"
    chunks = [chunk async for chunk in response.body_iterator]
    assert len(chunks) >= 3
    payload = b"".join(chunks)
    assert len(payload) == int(response.headers["content-length"])

    with ZipFile(BytesIO(payload)) as bundle:
        assert bundle.testzip() is None

        def read_json(path):
            return json.loads(bundle.read(ROOT + path))

        manifest = read_json("manifest.json")
        assert manifest["format"] == "astrbot-song-library"
        assert manifest["schema_version"] == 1
        assert manifest["counts"] == {"songs": 2, "versions": 3}
        paths = {ROOT + "AGENTS.md", ROOT + "manifest.json"}
        assert b"RMVPE" in bundle.read(ROOT + "AGENTS.md")
        ids = {item["number"]: item for item in manifest["songs"]}
        track = read_json(ids[full.number]["metadata_path"])
        assert track["id"] == "netease-" + fields["netease_id"]
        assert track["remark"] == remark and track["aliases"] == ["Fine Day"]
        assert track["playback_version_id"] == clip.id
        assert track["sources"] == [
            {
                "platform": "netease",
                "id": fields["netease_id"],
                "url": f"https://music.163.com/song?id={fields['netease_id']}",
            }
        ]
        audio_by_id = {full.id: whole_mp3, clip.id: b"ID3clip", legacy.id: b"ID3legacy"}
        exported_versions = {}
        for item in manifest["songs"]:
            paths.add(ROOT + item["metadata_path"])
            for version in read_json(item["metadata_path"])["versions"]:
                metadata = read_json(version["metadata_path"])
                version_id = version["id"]
                audio_path = ROOT + metadata["audio"]["path"]
                paths.update((ROOT + version["metadata_path"], audio_path))
                assert bundle.getinfo(audio_path).compress_type == ZIP_STORED
                assert bundle.read(audio_path) == audio_by_id[version_id]
                assert metadata["audio"]["size_bytes"] == len(audio_by_id[version_id])
                exported_versions[version_id] = metadata
        assert set(bundle.namelist()) == paths
        for path in paths:
            assert ".." not in PurePosixPath(path).parts
            assert not set(path) & set('\\:<>?*|"')

        assert (
            exported_versions[full.id]["generation"]["pitch_result"]["semitones"] == -3
        )
        assert exported_versions[full.id]["scope"] == "full"
        assert exported_versions[clip.id]["scope"] == "clip"
        assert exported_versions[clip.id]["is_default"]
        assert (
            exported_versions[clip.id]["generation"]["replicate_voice"]["source_type"]
            == "zip_url"
        )
        assert exported_versions[legacy.id]["scope"] == "unknown"
        assert exported_versions[legacy.id]["source"] is None
        assert exported_versions[legacy.id]["generation"]["parameters"] is None
        metadata_text = b"\n".join(
            bundle.read(path) for path in paths if path.endswith(".json")
        )
        assert b"private-url" not in metadata_text
        assert b"flowbee-secret-example" not in metadata_text
        assert b"r8_test-not-a-real-token" not in metadata_text

    assert not list(catalog.root.glob(".export-*"))


async def test_export_requires_dashboard_login_and_a_nonempty_library(
    plugin, monkeypatch
):
    monkeypatch.setattr(plugin.request, "username", None)
    response = await plugin.route("library/export")()
    assert response["status"] == 401
    monkeypatch.setattr(plugin.request, "username", "admin")
    response = await plugin.route("library/export")()
    assert response["status"] == 404
    assert "暂无" in response["error"]


async def test_export_failure_leaves_no_partial_file_and_can_retry(plugin, monkeypatch):
    monkeypatch.setattr(plugin.main.media, "validate_mp3", AsyncMock())
    catalog = plugin.instance.library
    await catalog.save_mp3(catalog.new_song({"title": "重试歌曲"}), b"ID3retry")

    def cannot_open_audio(song):
        raise PermissionError

    with monkeypatch.context() as failed:
        failed.setattr(catalog, "open_audio", cannot_open_audio)
        response = await plugin.route("library/export")()
        assert response["status"] == 500
    assert not list(catalog.root.glob(".export-*"))

    response = await plugin.route("library/export")()
    assert response.status_code == 200
    audio_zip = b"".join([chunk async for chunk in response.body_iterator])
    with ZipFile(BytesIO(audio_zip)) as bundle:
        assert bundle.testzip() is None
