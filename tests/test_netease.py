import asyncio

import pytest
from astrbot_plugin_song import netease


class Response:
    def __init__(self, payload):
        self.payload = payload

    async def __aenter__(self):
        if isinstance(self.payload, BaseException):
            raise self.payload
        return self

    async def __aexit__(self, *exc):
        return False

    def raise_for_status(self):
        pass

    async def text(self):
        import json

        return json.dumps(self.payload)


class Session:
    """Answers NetEase API calls from per-song tables."""

    def __init__(self, songs, players, lyrics=None):
        self.songs = songs
        self.players = players
        self.lyrics = lyrics or {}

    def get(self, url, params=None, headers=None):
        if url == netease.SEARCH_URL:
            return Response({"result": {"songs": self.songs}})
        if url == netease.PLAYER_URL:
            song_id = str(params["ids"]).strip("[]")
            return Response(self.players[song_id])
        return Response(self.lyrics.get(str(params["id"]), {}))


def song(song_id, name="晴天"):
    return {"id": song_id, "name": name, "artists": [{"name": "周杰伦"}]}


def player(seconds, url="https://m.example/a.mp3", trial=None):
    row = {"url": url, "time": seconds * 1000}
    if trial:
        row["freeTrialInfo"] = trial
    return {"data": [row]}


async def test_timeout_on_one_candidate_falls_through_to_next():
    session = Session(
        [song(1), song(2)],
        {"1": asyncio.TimeoutError(), "2": player(269)},
    )
    picked = await netease.pick(session, "晴天", 60, 25)
    assert picked.song.id == "2"
    assert (picked.start, picked.duration, picked.preview_only) == (60, 25, False)


async def test_search_timeout_becomes_music_error():
    class Broken(Session):
        def get(self, url, params=None, headers=None):
            return Response(asyncio.TimeoutError())

    with pytest.raises(netease.MusicError):
        await netease.pick(Broken([], {}), "晴天", 60, 25)


async def test_song_shorter_than_clip_is_sung_whole():
    session = Session([song(1)], {"1": player(269)})
    picked = await netease.pick(session, "晴天", 60, 300)
    assert (picked.start, picked.duration) == (0, 268)
    session = Session([song(1)], {"1": player(20)})
    picked = await netease.pick(session, "晴天", 60, 25)
    assert (picked.start, picked.duration) == (0, 19)


async def test_vip_trial_is_last_resort():
    trial = {"start": 0, "end": 30000}
    session = Session([song(1)], {"1": player(269, trial=trial)})
    picked = await netease.pick(session, "晴天", 60, 25)
    assert picked.preview_only and (picked.start, picked.duration) == (0, 25)


async def test_window_without_lyrics_is_skipped():
    lyrics = {"1": {"lrc": {"lyric": "[00:10.00]作词：x\n[00:20.00]歌词"}}}
    session = Session([song(1), song(2)], {"1": player(269), "2": player(269)}, lyrics)
    picked = await netease.pick(session, "晴天", 60, 25)
    assert picked.song.id == "2"


async def test_full_song_uses_the_entire_free_recording():
    session = Session(
        [song(1), song(2)],
        {"1": player(30, trial={"start": 0, "end": 30}), "2": player(269.5)},
        {"2": {"pureMusic": True}},
    )
    picked = await netease.pick(session, "晴天", 60, 25, full_song=True)
    assert picked.song.id == "2"
    assert (picked.start, picked.duration, picked.preview_only) == (0, 269, False)


async def test_full_song_rejects_preview_only_in_both_public_steps(tmp_path):
    session = Session([song(1)], {"1": player(30, trial={"start": 0, "end": 30})})
    with pytest.raises(netease.MusicError, match="完整音源"):
        await netease.pick(session, "晴天", 60, 25, full_song=True)
    with pytest.raises(netease.MusicError, match="试听音源"):
        await netease.download(session, "1", tmp_path / "source.mp3", require_full=True)
