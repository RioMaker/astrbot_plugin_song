"""Persistent catalog of finished audio."""

import asyncio
import base64
import hashlib
import json
import re
import sqlite3
import tempfile
import unicodedata
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path

from . import media
from .netease import song_id_from_url
from .settings import FLOWBEE_VOICE_MAX_LENGTH, SettingsError

MAX_AUDIO_BYTES = 10 * 1024 * 1024
MAX_STORED_AUDIO_BYTES = 50 * 1024 * 1024
_MAX_BASE64_CHARS = ((MAX_AUDIO_BYTES + 2) // 3) * 4
_ID = re.compile(r"[0-9a-f]{16}")
_NUMBER_REFERENCE = re.compile(r"#[0-9]+")
_NETEASE_ID = re.compile(r"[0-9]{1,20}")
_SEPARATORS = re.compile(r"[\s\-—–·《》]+")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def _key(text):
    return _SEPARATORS.sub("", unicodedata.normalize("NFKC", text)).casefold()


def _metadata(data):
    fields = {}
    for key, label, limit in (
        ("title", "歌名", 80),
        ("artist", "原唱", 80),
        ("voice", "音色", FLOWBEE_VOICE_MAX_LENGTH),
        ("netease_id", "网易云歌曲链接或 ID", 300),
    ):
        raw = data.get(key, "")
        if not isinstance(raw, str) or len(raw.strip()) > limit or _CONTROL.search(raw):
            raise SettingsError(f"{label}必须是最多 {limit} 字的文本。")
        fields[key] = raw.strip()
    if not _key(fields["title"]):
        raise SettingsError("请填写歌名。")
    source = fields["netease_id"]
    if source and not _NETEASE_ID.fullmatch(source):
        source = song_id_from_url(source)
        if not source:
            raise SettingsError("请填写网易云歌曲链接或数字 ID。")
    fields["netease_id"] = source
    return fields


@dataclass(frozen=True)
class StoredSong:
    id: str
    path: Path
    title: str
    artist: str
    voice: str
    netease_id: str
    full_song: bool = False
    number: int | None = None

    @property
    def reference(self):
        return f"#{self.id}"

    @property
    def command_reference(self):
        return f"#{self.number}" if self.number is not None else self.reference

    def label(self, *, include_voice=True):
        artist = f" — {self.artist}" if self.artist else ""
        voice = f" · {self.voice}" if include_voice and self.voice else ""
        scope = " · 整首" if self.full_song else ""
        return f"《{self.title}》{artist}{voice}{scope}"

    def public(self, *, include_voice=True):
        data = {
            "title": self.title,
            "artist": self.artist,
            "netease_id": self.netease_id,
            "full_song": self.full_song,
            "reference": self.reference,
            "number": self.number,
        }
        if include_voice:
            data["voice"] = self.voice
        return data


def is_reference(query):
    return query.startswith("#") and bool(
        _NUMBER_REFERENCE.fullmatch(query) or _ID.fullmatch(query[1:].lower())
    )


def search(songs, keyword, *, include_voice=True):
    key = _key(keyword)
    return [
        song
        for song in songs
        if key
        in _key(
            f"{song.title} {song.artist} {song.voice if include_voice else ''} "
            f"{song.reference}"
        )
    ]


def matches(songs, query, *, voices=(), default_voices=()):
    if is_reference(query):
        candidates = [song for song in songs if song.command_reference == query]
        if not candidates:
            candidates = [song for song in songs if song.reference == query.lower()]
    elif source := song_id_from_url(query):
        candidates = [song for song in songs if song.netease_id == source]
    else:
        key = _key(query)
        if not key:
            return []
        candidates = [
            song
            for song in songs
            if key
            in {
                _key(song.title),
                _key(f"{song.title} {song.artist}"),
                _key(f"{song.artist} {song.title}"),
            }
        ]
    if voices:
        requested = {_key(voice) for voice in voices}
        return [song for song in candidates if _key(song.voice) in requested]
    if len(candidates) > 1 and default_voices:
        recordings = {
            (_key(song.title), _key(song.artist), song.netease_id)
            for song in candidates
        }
        preferred = {_key(voice) for voice in default_voices}
        if len(recordings) == 1:
            return [
                song for song in candidates if _key(song.voice) in preferred
            ] or candidates
    return candidates


class SongLibrary:
    def __init__(self, root: Path):
        self.root = root

    def _read(self):
        songs = []
        for info in self.root.glob("*/track.json"):
            entry = info.parent
            audio = entry / "audio.mp3"
            if not _ID.fullmatch(entry.name) or entry.is_symlink() or info.is_symlink():
                continue
            try:
                if (
                    audio.is_symlink()
                    or not audio.is_file()
                    or audio.stat().st_size == 0
                ):
                    continue
                data = json.loads(info.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    songs.append(
                        StoredSong(
                            entry.name,
                            audio,
                            full_song=data.get("full_song") is True,
                            **_metadata(data),
                        )
                    )
            except (OSError, ValueError):
                continue
        songs.sort(
            key=lambda song: (
                _key(song.title),
                _key(song.artist),
                _key(song.voice),
                song.id,
            ),
        )
        return self._assign_numbers(songs)

    def _assign_numbers(self, songs):
        """Keep old numbers reserved even when a track is unavailable."""
        if not songs:
            return []
        with closing(sqlite3.connect(self.root / "song_numbers.sqlite3")) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS song_numbers ("
                "number INTEGER PRIMARY KEY, song_id TEXT NOT NULL UNIQUE)"
            )
            numbers = dict(db.execute("SELECT song_id, number FROM song_numbers"))
            missing = [song.id for song in songs if song.id not in numbers]
            if missing:
                db.executemany(
                    "INSERT INTO song_numbers (song_id) VALUES (?) "
                    "ON CONFLICT(song_id) DO NOTHING",
                    ((song_id,) for song_id in missing),
                )
                numbers = dict(db.execute("SELECT song_id, number FROM song_numbers"))
        return [replace(song, number=numbers[song.id]) for song in songs]

    async def songs(self):
        if not self.root.is_dir():
            return []
        return await asyncio.to_thread(self._read)

    async def get(self, reference):
        if isinstance(reference, str) and reference.startswith("#"):
            if _ID.fullmatch(reference[1:]):
                for song in await self.songs():
                    if song.reference == reference:
                        return song
        raise SettingsError("歌库曲目不存在。", 404)

    def _existing_directory(self, song):
        target = song.path.parent
        if (
            target.resolve() != self.root.resolve() / song.id
            or song.path.is_symlink()
            or not song.path.is_file()
        ):
            raise SettingsError("歌库曲目不存在。", 404)
        return target

    def delete(self, song):
        target = self._existing_directory(song)
        # Remove the entry from the catalog in one move before cleaning up its files.
        with tempfile.TemporaryDirectory(
            dir=self.root, prefix=".delete-", ignore_cleanup_errors=True
        ) as temp:
            try:
                target.rename(Path(temp) / song.id)
            except FileNotFoundError:
                raise SettingsError("歌库曲目不存在。", 404) from None

    def new_song(self, payload, *, full_song=False):
        fields = _metadata(payload)
        identity = [_key(field) for field in fields.values()]
        if full_song:
            identity.append("full_song")
        track_id = hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:16]
        target = self.root / track_id
        if target.exists():
            raise SettingsError("这首歌的同一版本已经入库。", 409)
        return StoredSong(track_id, target / "audio.mp3", full_song=full_song, **fields)

    async def import_mp3(self, payload):
        song = self.new_song(payload)
        encoded = payload.get("audio_base64")
        if not isinstance(encoded, str) or not encoded:
            raise SettingsError("请选择要入库的 MP3。")
        if len(encoded) > _MAX_BASE64_CHARS:
            raise SettingsError("MP3 最大为 10 MiB。", 413)
        try:
            audio = base64.b64decode(encoded, validate=True)
        except ValueError as exc:
            raise SettingsError("上传的音频数据格式无效。") from exc
        if len(audio) > MAX_AUDIO_BYTES:
            raise SettingsError("上传的 MP3 最大为 10 MiB。", 413)
        return await self.save_mp3(song, audio)

    async def save_mp3(
        self, song, audio, *, expected_seconds=None, replace_existing=False
    ):
        if len(audio) > MAX_STORED_AUDIO_BYTES:
            raise SettingsError("歌库 MP3 最大为 50 MiB。", 413)
        target = song.path.parent
        self.root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.root, prefix=".import-") as temp:
            stage = Path(temp)
            mp3 = stage / "audio.mp3"
            mp3.write_bytes(audio)
            await media.validate_mp3(mp3, expected_seconds=expected_seconds)
            if replace_existing:
                self._existing_directory(song)
                mp3.replace(song.path)
                return song
            fields = song.public()
            fields.pop("reference")
            fields.pop("number")
            try:
                (song,) = await asyncio.to_thread(self._assign_numbers, [song])
            except sqlite3.Error as exc:
                raise SettingsError("无法保存歌库序号。", 500) from exc
            (stage / "track.json").write_text(
                json.dumps(fields, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            try:
                stage.rename(target)
            except OSError as exc:
                if target.exists():
                    raise SettingsError("这首歌的同一版本已经入库。", 409) from exc
                raise
        return song
