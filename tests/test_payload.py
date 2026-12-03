from astrbot_plugin_song.replicate_api import ascii_url, describe_failure
from astrbot_plugin_song.settings import Settings, Voice
from astrbot_plugin_song.singer import build_payload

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
