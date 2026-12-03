from unittest.mock import AsyncMock

import pytest
from astrbot_plugin_song import media, netease
from astrbot_plugin_song.replicate_api import ascii_url, describe_failure
from astrbot_plugin_song.settings import Settings, Voice
from astrbot_plugin_song.singer import Singer, build_payload

VOICE = Voice(
    "xue",
    "小雪",
    "https://huggingface.co/u/r/resolve/main/小雪.zip",
    pitch=3,
    index_rate=0.5,
    protect=0.2,
)
SONG = "https://api.replicate.com/v1/files/abc"


def test_payload_shape():
    payload = build_payload(Settings(), VOICE, SONG)
    assert payload["song_input"] == SONG
    assert payload["rvc_model"] == "CUSTOM"
    assert payload["custom_rvc_model_download_url"] == (
        "https://huggingface.co/u/r/resolve/main/%E5%B0%8F%E9%9B%AA.zip"
    )
    assert payload["pitch_change"] == "no-change"
    assert payload["pitch_change_all"] == 3
    assert payload["instrumental_volume_change"] == -60
    assert payload["backup_vocals_volume_change"] == -60
    assert payload["index_rate"] == 0.5
    assert payload["protect"] == 0.2
    assert payload["output_format"] == "mp3"


def test_octave_shift_and_clamp():
    settings = Settings(pitch=20, pitch_mode="male-to-female")
    assert build_payload(settings, VOICE, SONG)["pitch_change_all"] == 24
    settings = Settings(pitch_mode="female-to-male")
    assert build_payload(settings, VOICE, SONG)["pitch_change_all"] == -9


def test_user_mix_only_when_allowed():
    mix = {"instrumental_volume": -6, "backup_vocals_volume": 99}
    payload = build_payload(Settings(), VOICE, SONG, mix)
    assert payload["instrumental_volume_change"] == -6
    assert payload["backup_vocals_volume_change"] == 12
    payload = build_payload(Settings(allow_user_mix=False), VOICE, SONG, mix)
    assert payload["instrumental_volume_change"] == -60


def test_ascii_url_does_not_double_encode():
    url = "https://a.example/%E5%B0%8F.zip"
    assert ascii_url(url) == url


def test_failure_messages():
    assert ".index" in describe_failure("index 0 is out of bounds for axis 0", "")
    logs = "Downloading voice model...\nHTTP Error 404: Not Found"
    assert "HTTP 404" in describe_failure("boom", logs)


@pytest.mark.parametrize("by_link", [False, True])
async def test_full_song_uploads_the_original_audio_without_trimming(
    tmp_path, monkeypatch, by_link
):
    song = netease.Song("123", "晴天", "周杰伦", 270)
    source = netease.Song(song.id, "网易云歌曲 123", "", 0) if by_link else song
    pick = AsyncMock(return_value=netease.Pick(source, 0, 270, False))
    detail = AsyncMock(return_value=song)
    trim = AsyncMock()
    validate_mp3 = AsyncMock()

    async def download_source(session, song_id, target, *, require_full=False):
        assert require_full and song_id == "123"
        target.write_bytes(b"original MP3")

    async def upload(token, path):
        assert path.suffix == ".mp3" and path.read_bytes() == b"original MP3"
        return SONG

    async def download_cover(url, target):
        target.write_bytes(b"cover MP3")

    monkeypatch.setattr(netease, "pick", pick)
    monkeypatch.setattr(netease, "download", download_source)
    monkeypatch.setattr(netease, "detail", detail)
    monkeypatch.setattr(media, "trim", trim)
    monkeypatch.setattr(media, "validate_mp3", validate_mp3)
    singer = Singer(tmp_path)
    singer.session = AsyncMock(return_value=None)
    singer.replicate.version = AsyncMock(return_value="version")
    singer.replicate.predict = AsyncMock(return_value="https://example.com/cover.mp3")
    singer.replicate.upload = upload
    singer.replicate.download = download_cover

    query = song.url if by_link else song.title
    cover = await singer.sing(
        Settings(full_song=True, replicate_api_token="fake"), query, VOICE
    )
    assert cover.seconds == 270 and cover.path.read_bytes() == b"cover MP3"
    assert (cover.title, cover.artist, cover.title_from_query) == (
        "晴天",
        "周杰伦",
        False,
    )
    if by_link:
        detail.assert_awaited_once_with(None, song.id)
    else:
        detail.assert_not_awaited()
    assert pick.await_args.kwargs["full_song"]
    trim.assert_not_awaited()
    assert [
        call.kwargs["expected_seconds"] for call in validate_mp3.await_args_list
    ] == [270, 270]
