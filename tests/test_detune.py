import asyncio
import base64
import json
import threading
from pathlib import Path
from unittest.mock import AsyncMock

import numpy as np
import pytest
from astrbot_plugin_song import detune, flowbee, media, singer
from astrbot_plugin_song.pitch import PitchError
from astrbot_plugin_song.settings import Settings, SettingsError
from conftest import Event, Record


async def command(plugin, event):
    return [message async for message in plugin.instance.command_sing(event)]


async def drain(plugin):
    await asyncio.gather(*list(plugin.instance._tasks))


@pytest.fixture
def online(plugin, monkeypatch):
    """Run the normal singer lifecycle without calling a provider or downloading weights."""
    instance = plugin.instance
    plugin.config.update(
        generation_provider="flowbee",
        flowbee_api_key="test",
        instrumental_volume=-6,
        backup_vocals_volume=-12,
        allow_user_mix=False,
    )
    service = instance.singer
    service.sing = singer.Singer.sing.__get__(service)
    monkeypatch.setattr(service.pitch_analyzer, "prepare_detune", AsyncMock())
    monkeypatch.setattr(service, "session", AsyncMock(return_value=None))
    monkeypatch.setattr(media, "ffmpeg_path", lambda: "ffmpeg")
    monkeypatch.setattr(media, "validate_mp3", AsyncMock())
    generated = AsyncMock(
        return_value=flowbee.RenderedSong(b"dry", "晴天", "周杰伦", 25)
    )
    monkeypatch.setattr(flowbee, "generate", generated)

    async def process(path, analyzer, settings, cents):
        assert path.read_bytes() == b"dry"
        path.write_bytes(f"changed {cents}".encode())

    monkeypatch.setattr(detune, "process", AsyncMock(side_effect=process))
    return generated


class Playback(Event):
    async def send(self, chain):
        for component in chain.chain:
            if isinstance(component, Record):
                self.audio = Path(component.file).read_bytes()
        await super().send(chain)


async def test_detune_settings_command_and_single_use_override(plugin, online):
    state = await plugin.route("state")()
    assert state["settings"]["detune_cents"] == 100
    changes = dict(
        detune_cents=73,
        detune_limit_cents=121,
        detune_drift_percent=18,
        detune_transition_ms=80,
        detune_reverb=False,
    )
    plugin.request.payload = {"revision": state["revision"], "changes": changes}
    updated = await plugin.route("settings/save")()
    for k, v in changes.items():
        assert updated["settings"][k] == v
    for suffix, amount in [
        ("-跑调", 73),
        ("-跑调100", 100),
        ("-跑调1", 1),
        ("-跑调121", 121),
        ("-跑调", 73),
    ]:
        event = Playback(f"/点歌 晴天 {suffix}")
        result = await command(plugin, event)
        assert f"±{amount} 音分" in result[0]
        await drain(plugin)
        _, _, song, settings, mix = online.await_args.args
        assert song.title == "晴天"
        assert (settings.instrumental_volume, settings.backup_vocals_volume) == (
            -60,
            -60,
        )
        assert settings.detune_transition_ms == 80 and not settings.detune_reverb
        assert mix == {}
        assert event.audio == f"changed {amount}".encode()
        assert f"±{amount} 音分" in event.sent[0].text
        assert not Path(event.sent[-1].file).exists()
    assert online.await_count == 5
    assert not await plugin.instance.library.songs()
    assert plugin.config["instrumental_volume"] == -6
    assert (await plugin.instance.usage.summary())["total_24h"] == 5
    latest = (await plugin.route("history/list")())["records"][0]
    assert not latest["audio_available"] and latest["delivery"] == "sent"
    plugin.request.query = {"id": str(latest["id"])}
    detail = await plugin.route("history/detail")()
    assert detail["generation"]["detune_cents"] == 73
    assert not detail["song"]["reference"]


async def test_invalid_arguments_never_reserve_search_or_submit(
    plugin, online, monkeypatch
):
    plugin.config.update(detune_limit_cents=125)
    songs = AsyncMock(side_effect=AssertionError("unexpected search"))
    monkeypatch.setattr(plugin.instance.library, "songs", songs)
    for value in (
        "0",
        "126",
        "999999999999",
        "-10",
        "100.5",
        "+20",
        "abc",
        "100 -跑调",
    ):
        result = await command(plugin, Event(f"/点歌 晴天 -跑调{value}"))
        assert "1～125" in result[0] and "整数" in result[0]
    assert await command(plugin, Event("/点歌 -跑调")) == [plugin.main.SING_USAGE]
    assert await command(plugin, Event("/点歌 晴天 -跑调999", group="999")) == []
    assert not plugin.instance.usage.pending
    assert not (await plugin.instance.usage.summary())["total_24h"]
    online.assert_not_called()
    songs.assert_not_called()


@pytest.mark.parametrize(
    "bad",
    [
        {"detune_cents": 0},
        {"detune_cents": True},
        {"detune_cents": 100.5},
        {"detune_limit_cents": 201},
        {"detune_limit_cents": 80, "detune_cents": 81},
        {"detune_reverb": 1},
        {"detune_transition_ms": 19},
        {"detune_transition_ms": 151},
        {"detune_drift_percent": -1},
        {"detune_drift_percent": 51},
    ],
)
def test_special_parameters_are_validated(bad):
    with pytest.raises(SettingsError):
        Settings.read(bad)


async def test_existing_mix_identifies_source_but_never_replaces_it(plugin, online):
    lib = plugin.instance.library
    item = await lib.import_mp3(
        dict(
            title="晴天",
            artist="周杰伦",
            voice="原版",
            full_song=True,
            netease_id="98765",
            audio_base64=base64.b64encode(b"saved mix").decode(),
        )
    )
    track = (await lib.songs())[0]
    for query in (track.command_reference, "晴天"):
        e = Playback(f"/点歌 {query} -跑调100")
        await command(plugin, e)
        await drain(plugin)
        assert e.audio == b"changed 100"
        assert online.await_args.args[2].netease_id == "98765"
    normal = Playback("/点歌 晴天")
    await command(plugin, normal)
    await drain(plugin)
    assert normal.audio == b"saved mix"
    assert online.await_count == 2
    assert len(await lib.songs()) == 1
    assert item.path.read_bytes() == b"saved mix"
    missing = await command(plugin, Playback("/点歌 #2000 -跑调"))
    assert missing == [plugin.main.LIBRARY_MISS]
    assert online.await_count == 2


async def test_detune_obeys_permissions_and_quota(plugin, online):
    plugin.config.update(library_only=True, open_library_to_all_groups=True)
    for group in ("123", "321"):
        reply = await command(plugin, Playback("/点歌 晴天 -跑调", group=group))
        assert "仅允许" in reply[0]
    online.assert_not_called()
    plugin.config.update(library_only=False, clip_per_user_daily=1)
    await command(plugin, Playback("/点歌 晴天 -跑调"))
    await drain(plugin)
    result = await command(plugin, Playback("/点歌 晴天 -跑调99"))
    assert "额度" in result[0]
    online.assert_awaited_once()


async def test_full_detune_shares_cooldown_and_falls_back_to_clip(plugin, online):
    plugin.config.update(full_song=True, cooldown_seconds=60, per_user_daily=1)
    await command(plugin, Playback("/点歌 晴天 -跑调"))
    await drain(plugin)
    assert online.await_args.args[3].full_song
    reply = await command(plugin, Event("/点歌 普通点歌"))
    assert "秒后再试" in reply[0]
    plugin.config.update(cooldown_seconds=0)
    reply = await command(plugin, Playback("/点歌 晴天 -跑调60"))
    assert "本次生成片段" in reply[0] and "±60 音分" in reply[0]
    await drain(plugin)
    assert not online.await_args.args[3].full_song
    usage = await plugin.instance.usage.summary()
    assert usage["full_24h"] == usage["clip_24h"] == 1
    assert not await plugin.instance.library.songs()


async def test_detune_failure_does_not_deliver_normal_audio(plugin, online):
    instance = plugin.instance
    instance.singer.pitch_analyzer.prepare_detune.side_effect = PitchError(
        "model unavailable"
    )
    event = Playback("/点歌 晴天 -跑调")
    await command(plugin, event)
    await drain(plugin)
    online.assert_not_called()
    instance.singer.pitch_analyzer.prepare_detune.side_effect = None
    detune.process.side_effect = PitchError("no voiced notes")
    await command(plugin, event)
    await drain(plugin)
    online.assert_awaited_once()
    assert not hasattr(event, "audio")
    assert not list(instance.singer.output_dir.glob("*.mp3"))
    assert not instance.usage.pending and not instance._generating
    assert (await instance.usage.summary())["total_24h"] == 0
    assert not await instance.library.songs()


async def test_detune_delivery_failure_cleans_audio_and_counts_generation(
    plugin, online
):
    event = Event("/点歌 晴天 -跑调200")
    event.fail_record = True
    await command(plugin, event)
    await drain(plugin)
    online.assert_awaited_once()
    assert not list(plugin.instance.singer.output_dir.glob("*.mp3"))
    assert not await plugin.instance.library.songs()
    assert (await plugin.instance.usage.summary())["total_24h"] == 1
    record = (await plugin.route("history/list")())["records"][0]
    assert record["delivery"] == "failed" and not record["audio_available"]


async def test_cancel_after_detuning_deletes_temporary_audio(
    plugin, online, monkeypatch
):
    started = asyncio.Event()

    async def blocked(_ticket):
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(plugin.instance.usage, "commit", blocked)
    await command(plugin, Event("/点歌 晴天 -跑调"))
    await asyncio.wait_for(started.wait(), 5)
    tasks = list(plugin.instance._tasks)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    assert not list(plugin.instance.singer.output_dir.glob("*.mp3"))
    assert not plugin.instance.usage.pending and not plugin.instance._generating


async def test_normal_requests_stay_unchanged(plugin, online):
    normal = Playback("/点歌 My-Song")
    await command(plugin, normal)
    await drain(plugin)
    assert online.await_args.args[2].title == "My-Song"
    assert online.await_args.args[3].instrumental_volume == -6
    assert normal.audio == b"dry"
    detune.process.assert_not_called()
    plugin.instance.singer.pitch_analyzer.prepare_detune.assert_not_called()
    assert len(await plugin.instance.library.songs()) == 1


def test_note_detection_randomness_and_limits():
    pitches = np.repeat([60.0, 64.0, 67.0, 67.0, 62.0], 30)
    energy = np.full(len(pitches), -20.0)
    energy[90] = -40
    edges = detune._note_edges(pitches, energy)
    assert len(edges) == 6 and np.allclose(edges, np.arange(0, 151, 30), atol=3)
    rng = np.random.default_rng(41)
    cfg = Settings(detune_drift_percent=14)
    a = detune._deviations(edges, cfg, 100, rng)
    b = detune._deviations(edges, cfg, 100, rng)
    assert max(abs(a)) <= 100 and min(a) < 0 < max(a)
    assert not np.array_equal(a, b)
    assert np.std(a[6:24]) > 0.001
    stable = detune._deviations(
        np.array([0, 50]), Settings(detune_drift_percent=0), 200, rng
    )
    assert np.ptp(stable) < 1e-9


def test_pitch_shift_tracks_opposite_offsets_at_constant_duration():
    rate = detune._RATE
    audio = 0.4 * np.sin(2 * np.pi * 440 * np.arange(rate) / rate)
    detune._shift_run(
        audio, np.full(100, 69.0), np.repeat([100.0, -100.0], 50), lambda: None
    )
    assert len(audio) == rate and np.isfinite(audio).all()
    for half, expected in zip(np.split(audio, 2), [466.16, 415.30]):
        hz = np.argmax(abs(np.fft.rfft(half * np.hanning(len(half)), rate)))
        assert abs(hz - expected) < 1.2


def test_silence_is_rejected_and_pcm_is_released(tmp_path):
    path = tmp_path / "dry.f32"
    np.zeros(44100, dtype="<f4").tofile(path)
    with pytest.raises(PitchError, match="人声音高不足"):
        detune._render(path, np.full(100, np.nan), Settings(), 100, threading.Event())
    path.unlink()


def test_schema_matches_defaults():
    schema = json.loads(
        (Path(__file__).parents[1] / "_conf_schema.json").read_text(encoding="utf8")
    )
    defaults = Settings().public()
    keys = [key for key in defaults if key.startswith("detune_")]
    assert len(keys) == 5
    assert all(schema[k]["default"] == defaults[k] for k in keys)
