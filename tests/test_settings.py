import pytest
from astrbot_plugin_song.settings import Settings, SettingsError, validate_patch
from conftest import voice_item


def test_defaults_deny_everything():
    settings = Settings()
    assert Settings.read({}).admin_qq_ids == []
    assert not settings.allows("123")
    assert not settings.allows("")
    assert not settings.allows(None)


def test_whitelist_and_switches():
    settings = Settings(allowed_group_ids=["123"], allow_private=True)
    assert settings.allows("123")
    assert settings.allows(123)
    assert not settings.allows("1234")
    assert settings.allows("")
    assert not Settings(enabled=False, allowed_group_ids=["123"]).allows("123")


@pytest.mark.parametrize("pitch", [-24, 0, 24])
def test_manual_pitch_uses_the_entered_semitones(pitch):
    old = {"pitch": 5, "pitch_mode": "male-to-female"}
    legacy = Settings.read({**old, "pitch_semitones": None})
    assert (legacy.pitch, legacy.pitch_mode) == (5, "male-to-female")
    manual = Settings.read({**old, "pitch_semitones": pitch})
    assert (manual.pitch, manual.pitch_mode) == (pitch, "no-change")


@pytest.mark.parametrize("key", ["allowed_group_ids", "admin_qq_ids"])
def test_qq_ids_are_normalised_and_validated(key):
    result = validate_patch({key: [123, " 456 ", "123"]})
    assert result[key] == ["123", "456"]
    with pytest.raises(SettingsError):
        validate_patch({key: ["12a"]})
    with pytest.raises(SettingsError):
        validate_patch({key: "123"})
    with pytest.raises(SettingsError):
        validate_patch({key: [True]})


@pytest.mark.parametrize(
    "bad",
    [
        {"nope": 1},
        {"clip_duration": "25"},
        {"clip_duration": 4},
        {"clip_duration": True},
        {"full_song": "true"},
        {"auto_clip_start": "true"},
        {"enabled": 1},
        {"open_library_to_all_groups": "false"},
        {"library_image_enabled": "false"},
        {"library_shorten_titles": "false"},
        {"pitch_mode": "x"},
        {"pitch_semitones": -25},
        {"pitch_semitones": 25},
        {"pitch_semitones": 1.5},
        {"pitch_semitones": True},
        {"replicate_model": "no-slash"},
        {"replicate_model_version": "abc"},
        {"replicate_api_token": "r8 x"},
        {"generation_provider": []},
        {"generation_provider": "other"},
        {"flowbee_api_key": "sk x"},
        {"sing_pending_reply": "正在生成 {title}"},
        {"sing_ready_reply": "使用{voice}翻唱"},
        {"sing_ready_reply": "播放的音色已设置"},
        {"sing_stored_reply": "{title.__class__}"},
        {"sing_stored_reply": "{title:10000000}"},
    ],
)
def test_unknown_and_mistyped_fields_rejected(bad):
    with pytest.raises(SettingsError):
        validate_patch(bad)


@pytest.mark.parametrize(
    "bad",
    [
        voice_item(model_url="http://example.com/a.zip"),
        voice_item(name="有 空格"),
        voice_item(protect=0.9),
        voice_item(gender="robot"),
        voice_item(enabled="yes"),
        voice_item(extra=1),
    ],
)
def test_voice_validation(bad):
    with pytest.raises(SettingsError):
        validate_patch({"voices": [bad]})


def test_voices_sharing_a_zip_file_name_are_rejected():
    url = "https://huggingface.co/{}/r/resolve/main/Model.zip?download=true"
    items = [
        voice_item("a", model_url=url.format("x")),
        voice_item("b", model_url=url.format("y").replace("Model", "model")),
    ]
    with pytest.raises(SettingsError, match="文件名相同"):
        validate_patch({"voices": items})
    other = voice_item("c", model_url="https://a.example/x/model.7z")
    with pytest.raises(SettingsError, match="文件名相同"):
        validate_patch({"voices": [items[0], other]})
    settings = Settings.read({"voices": items})
    assert [v.name for v in settings.voice_list()] == ["a"]


def test_runtime_read_skips_broken_voices_but_strict_rejects():
    config = {
        "voices": [voice_item("a"), voice_item("A"), {"name": ""}],
        "default_voice": "ghost",
    }
    settings = Settings.read(config)
    assert [v.name for v in settings.voice_list()] == ["a"]
    assert settings.default_voice == ""
    with pytest.raises(SettingsError):
        Settings.read(config, strict=True)


def test_voice_resolution():
    settings = Settings.read(
        {
            "voices": [voice_item("a", label="小A"), voice_item("b", enabled=False)],
            "default_voice": "b",
        }
    )
    assert settings.find_voice("小a").name == "a"
    assert settings.find_voice("b") is None
    assert settings.find_voice("b", include_disabled=True).name == "b"
    assert settings.resolve_voice().name == "a"


def test_token_from_env_and_never_public(monkeypatch):
    monkeypatch.setenv("REPLICATE_API_TOKEN", "r8_env")
    settings = Settings()
    assert settings.token() == "r8_env"
    assert settings.public()["key_source"] == "environment"
    settings = Settings(replicate_api_token="r8_cfg")
    public = settings.public()
    assert "replicate_api_token" not in public
    assert public["key_source"] == "config"
    assert "r8_cfg" not in repr(settings)


def test_flowbee_uses_its_own_key_and_default_voice(monkeypatch):
    monkeypatch.setenv("FLOWBEE_API_KEY", "sk_flowbee_env")
    assert Settings.read({}).generation_provider == "flowbee"
    old = Settings.read({"replicate_api_token": "r8_saved"})
    assert old.generation_provider == "replicate" and old.generation_key() == "r8_saved"

    settings = Settings.read(
        {"generation_provider": "flowbee", "flowbee_voice": " cirno "}
    )
    assert settings.generation_key() == "sk_flowbee_env"
    assert settings.public()["flowbee_key_source"] == "environment"
    assert settings.singing_voice() == "cirno"
    assert settings.singing_voice("keine") == "keine"


def test_flowbee_preserves_legacy_ranges_and_allows_voices_without_a_range():
    voices = [
        {"name": "legacy", "vocal_low": "F3", "vocal_high": "D5"},
        {"name": "New-Voice", "label": "新音色"},
    ]
    config = {"flowbee_voice": "new-voice", "flowbee_voice_ranges": voices}
    settings = Settings.read(config, strict=True)
    assert settings.flowbee_vocal_range("legacy") == ("F3", "D5")
    assert settings.find_flowbee_voice("legacy")["enabled"] is True
    assert settings.flowbee_vocal_range("New-Voice") == ("", "")
    assert (
        settings.singing_voice() == settings.singing_voice("new-voice") == "New-Voice"
    )

    voices[-1]["enabled"] = False
    disabled = Settings.read(config, strict=True)
    assert disabled.singing_voice() == ""
    with pytest.raises(SettingsError, match="已停用"):
        disabled.singing_voice("New-Voice")
    voices[-1]["vocal_low"] = "F3"
    with pytest.raises(SettingsError, match="同时填写"):
        Settings.read(config, strict=True)
