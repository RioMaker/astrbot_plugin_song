"""Persistent catalog of finished audio imported from outside AstrBot."""

import asyncio
import base64
import hashlib
import json
import re
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from . import media
from .netease import song_id_from_url
from .settings import SettingsError

MAX_AUDIO_BYTES = 10 * 1024 * 1024
_MAX_BASE64_CHARS = ((MAX_AUDIO_BYTES + 2) // 3) * 4
_ID = re.compile(r"[0-9a-f]{16}")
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
        ("voice", "音色", 40),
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

    @property
    def reference(self):
        return f"#{self.id}"

    @property
    def label(self):
        artist = f" — {self.artist}" if self.artist else ""
        voice = f" · {self.voice}" if self.voice else ""
        return f"《{self.title}》{artist}{voice}"

    def public(self):
        return {
            "title": self.title,
            "artist": self.artist,
            "voice": self.voice,
            "netease_id": self.netease_id,
            "reference": self.reference,
        }


def is_reference(query):
    return query.startswith("#") and bool(_ID.fullmatch(query[1:].lower()))


def search(songs, keyword):
    key = _key(keyword)
    return [
        song
        for song in songs
        if key in _key(f"{song.title} {song.artist} {song.voice} {song.reference}")
    ]


def matches(songs, query, *, voices=(), default_voices=()):
    if is_reference(query):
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
                    songs.append(StoredSong(entry.name, audio, **_metadata(data)))
            except (OSError, ValueError):
                continue
        return sorted(
            songs,
            key=lambda song: (
                _key(song.title),
                _key(song.artist),
                _key(song.voice),
                song.id,
            ),
        )

    async def songs(self):
        if not self.root.is_dir():
            return []
        return await asyncio.to_thread(self._read)

    def new_song(self, payload):
        fields = _metadata(payload)
        identity = json.dumps([_key(field) for field in fields.values()])
        track_id = hashlib.sha256(identity.encode()).hexdigest()[:16]
        target = self.root / track_id
        if target.exists():
            raise SettingsError("这首歌的同一版本已经入库。", 409)
        return StoredSong(track_id, target / "audio.mp3", **fields)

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
        await self.save_mp3(song, audio)
        return song

    async def save_mp3(self, song, audio):
        if len(audio) > MAX_AUDIO_BYTES:
            raise SettingsError("MP3 最大为 10 MiB。", 413)
        target = song.path.parent
        fields = song.public()
        fields.pop("reference")
        self.root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.root, prefix=".import-") as temp:
            stage = Path(temp)
            mp3 = stage / "audio.mp3"
            mp3.write_bytes(audio)
            await media.validate_mp3(mp3)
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
