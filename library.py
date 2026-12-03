"""Persistent catalog of finished audio."""

import asyncio
import base64
import hashlib
import json
import re
import shutil
import sqlite3
import tempfile
import unicodedata
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from . import media
from .netease import song_id_from_url
from .settings import (
    FLOWBEE_VOICE_MAX_LENGTH,
    VOLUME_MAX,
    VOLUME_MIN,
    SettingsError,
    Voice,
    validate_patch,
    validate_voice,
)

MAX_AUDIO_BYTES = 10 * 1024 * 1024
MAX_STORED_AUDIO_BYTES = 50 * 1024 * 1024
VERSION_NAME_MAX_LENGTH = 40
VERSION_PARAMETERS = (
    "full_song",
    "clip_start",
    "clip_duration",
    "pitch",
    "pitch_mode",
    "instrumental_volume",
    "backup_vocals_volume",
)
_MODEL_PARAMETERS = ("replicate_model", "replicate_model_version")
_MAX_BASE64_CHARS = ((MAX_AUDIO_BYTES + 2) // 3) * 4
_ID = re.compile(r"[0-9a-f]{16}")
_NUMBER_REFERENCE = re.compile(r"#[0-9]+")
_NETEASE_ID = re.compile(r"[0-9]{1,20}")
_SEPARATORS = re.compile(r"[\s\-—–·《》]+")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_GENERATED_ORIGINS = {"online", "preload"}


def text_key(text):
    return _SEPARATORS.sub("", unicodedata.normalize("NFKC", text)).casefold()


def _recording_key(title, artist, netease_id):
    if netease_id:
        return f"netease:{netease_id}"
    return json.dumps([text_key(title), text_key(artist)], ensure_ascii=False)


def _version_name(value):
    if not isinstance(value, str) or _CONTROL.search(value):
        raise SettingsError("版本名称必须为文本，且不能包含控制字符。")
    name = value.strip()
    if len(name) > VERSION_NAME_MAX_LENGTH:
        raise SettingsError(f"版本名称最多 {VERSION_NAME_MAX_LENGTH} 个字符。")
    return name


def version_parameters(settings):
    keys = VERSION_PARAMETERS
    if settings.full_song:
        keys = tuple(key for key in keys if key not in ("clip_start", "clip_duration"))
    if settings.generation_provider == "replicate":
        keys += _MODEL_PARAMETERS
    return {key: getattr(settings, key) for key in keys}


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
    if not text_key(fields["title"]):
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
    origin: str = ""
    provider: str = ""
    query: str = ""
    mix_key: str = ""
    title_from_query: bool = False
    version_name: str = ""
    parameters: dict | None = None
    replicate_voice: Voice | None = None
    is_default: bool = False

    @property
    def recording_key(self):
        return _recording_key(self.title, self.artist, self.netease_id)

    @property
    def reference(self):
        return f"#{self.id}"

    @property
    def command_reference(self):
        return f"#{self.number}" if self.number is not None else self.reference

    @property
    def scope(self):
        return "full" if self.full_song else "clip" if self.origin else "unknown"

    @property
    def generated_clip(self):
        return (
            not self.full_song
            and self.parameters is None
            and self.origin in _GENERATED_ORIGINS
        )

    def mix(self):
        if not self.mix_key:
            return {}
        try:
            instrumental, backup = map(int, self.mix_key.split(","))
        except ValueError:
            return {}
        if not all(VOLUME_MIN <= gain <= VOLUME_MAX for gain in (instrumental, backup)):
            return {}
        return {"instrumental_volume": instrumental, "backup_vocals_volume": backup}

    def display_title(self, *, include_voice=True):
        return "点播歌曲" if self.title_from_query and not include_voice else self.title

    def label(self, *, include_voice=True):
        artist = f" — {self.artist}" if self.artist else ""
        voice = f" · {self.voice}" if include_voice and self.voice else ""
        scope = {"full": " · 整首", "clip": " · 片段", "unknown": ""}[self.scope]
        return f"《{self.display_title(include_voice=include_voice)}》{artist}{voice}{scope}"

    def public(self, *, include_voice=True):
        data = {
            "title": self.display_title(include_voice=include_voice),
            "artist": self.artist,
            "netease_id": self.netease_id,
            "full_song": self.full_song,
            "scope": self.scope,
            "online": self.origin == "online",
            "custom_mix": bool(self.mix_key),
            "reference": self.reference,
            "number": self.number,
        }
        if include_voice:
            data["voice"] = self.voice
        return data

    def dashboard(self):
        return {
            **self.public(),
            "recording": self.recording_key,
            "is_default": self.is_default,
            "version_name": self.version_name,
            "provider": self.provider,
            "parameters": self.parameters,
            "voice_name": self.replicate_voice.name if self.replicate_voice else "",
        }


def is_reference(query):
    return query.startswith("#") and bool(
        _NUMBER_REFERENCE.fullmatch(query) or _ID.fullmatch(query[1:].lower())
    )


def search(songs, keyword, *, include_voice=True):
    key = text_key(keyword)
    return [
        song
        for song in songs
        if key
        in text_key(
            f"{song.title} {song.artist} {song.voice if include_voice else ''} "
            f"{song.reference}"
        )
    ]


def matches(songs, query, *, voices=(), default_voices=(), mix_key=""):
    reference = is_reference(query)
    if reference:
        candidates = [song for song in songs if song.command_reference == query]
        if not candidates:
            candidates = [song for song in songs if song.reference == query.lower()]
    elif source := song_id_from_url(query):
        candidates = [song for song in songs if song.netease_id == source]
    else:
        key = text_key(query)
        if not key:
            return []
        candidates = [
            song
            for song in songs
            if key
            in {
                text_key(song.title),
                text_key(f"{song.title} {song.artist}"),
                text_key(f"{song.artist} {song.title}"),
                song.query,
            }
        ]
    defaults = {}
    if not (reference or voices or mix_key):
        defaults = {song.recording_key: song for song in songs if song.is_default}
    if not reference:
        candidates = [
            song
            for song in candidates
            if song.mix_key == mix_key
            or not mix_key
            and (song.parameters is not None or song.recording_key in defaults)
        ]
    if voices:
        requested = {text_key(voice) for voice in voices}
        candidates = [
            song
            for song in candidates
            if text_key(song.voice) in requested
            or song.replicate_voice
            and text_key(song.replicate_voice.name) in requested
        ]
    if defaults and any(song.recording_key in defaults for song in candidates):
        selected = (defaults.get(song.recording_key, song) for song in candidates)
        return list({song.id: song for song in selected}.values())
    candidates = [song for song in candidates if song.full_song] or candidates
    if len(candidates) > 1 and default_voices:
        recordings = {
            (text_key(song.title), text_key(song.artist), song.netease_id)
            for song in candidates
        }
        preferred = {text_key(voice) for voice in default_voices}
        if len(recordings) == 1:
            return [
                song for song in candidates if text_key(song.voice) in preferred
            ] or candidates
    return candidates


def same_version(first, second):
    if (
        first.parameters != second.parameters
        or first.replicate_voice != second.replicate_voice
    ):
        return False
    if first.mix_key != second.mix_key or text_key(first.voice) != text_key(
        second.voice
    ):
        return False
    if first.provider and second.provider and first.provider != second.provider:
        return False
    if first.netease_id and second.netease_id:
        return first.netease_id == second.netease_id
    first_artist, second_artist = text_key(first.artist), text_key(second.artist)
    if first_artist and second_artist:
        if first_artist != second_artist:
            return False
        if not (first.title_from_query or second.title_from_query):
            return text_key(first.title) == text_key(second.title)
    return bool(first.query and first.query == second.query)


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
                    parameters = data.get("parameters")
                    if isinstance(parameters, dict):
                        parameters = validate_patch(
                            {
                                key: value
                                for key, value in parameters.items()
                                if key in VERSION_PARAMETERS + _MODEL_PARAMETERS
                            }
                        )
                    else:
                        parameters = None
                    voice = data.get("replicate_voice")
                    songs.append(
                        StoredSong(
                            entry.name,
                            audio,
                            full_song=data.get("full_song") is True,
                            origin=data.get("origin")
                            if data.get("origin") in ("online", "preload", "upload")
                            else "",
                            provider=data.get("provider")
                            if data.get("provider") in ("replicate", "flowbee")
                            else "",
                            query=data.get("query")
                            if isinstance(data.get("query"), str)
                            else "",
                            mix_key=data.get("mix_key")
                            if isinstance(data.get("mix_key"), str)
                            else "",
                            title_from_query=data.get("title_from_query") is True,
                            version_name=_version_name(data.get("version_name", "")),
                            parameters=parameters,
                            replicate_voice=Voice(
                                **{
                                    key: value
                                    for key, value in validate_voice(voice).items()
                                    if key != "__template_key"
                                }
                            )
                            if isinstance(voice, dict)
                            else None,
                            **_metadata(data),
                        )
                    )
            except (OSError, ValueError):
                continue
        songs.sort(
            key=lambda song: (
                text_key(song.title),
                text_key(song.artist),
                text_key(song.voice),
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
            db.execute(
                "CREATE TABLE IF NOT EXISTS song_defaults ("
                "recording_key TEXT PRIMARY KEY, song_id TEXT NOT NULL)"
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
            defaults = dict(
                db.execute("SELECT recording_key, song_id FROM song_defaults")
            )
        return [
            replace(
                song,
                number=numbers[song.id],
                is_default=defaults.get(song.recording_key) == song.id,
            )
            for song in songs
        ]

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

    def set_default(self, song, enabled):
        self._existing_directory(song)
        self._write_default(song, enabled)

    def _write_default(self, song, enabled):
        with closing(sqlite3.connect(self.root / "song_numbers.sqlite3")) as db, db:
            if enabled:
                db.execute(
                    "INSERT INTO song_defaults (recording_key, song_id) VALUES (?, ?) "
                    "ON CONFLICT(recording_key) DO UPDATE SET song_id = excluded.song_id",
                    (song.recording_key, song.id),
                )
            else:
                db.execute(
                    "DELETE FROM song_defaults WHERE recording_key = ? AND song_id = ?",
                    (song.recording_key, song.id),
                )

    def _existing_directory(self, song):
        target = song.path.parent
        if (
            target.resolve() != self.root.resolve() / song.id
            or song.path.is_symlink()
            or not song.path.is_file()
        ):
            raise SettingsError("歌库曲目不存在。", 404)
        return target

    def read_audio(self, song):
        self._existing_directory(song)
        try:
            with song.path.open("rb") as audio:
                data = audio.read(MAX_STORED_AUDIO_BYTES + 1)
        except FileNotFoundError:
            raise SettingsError("歌库音频不存在。", 404) from None
        if not data:
            raise SettingsError("歌库音频为空。", 404)
        if len(data) > MAX_STORED_AUDIO_BYTES:
            raise SettingsError("歌库音频超过 50 MiB，无法预览。", 413)
        return base64.b64encode(data).decode("ascii")

    def delete(self, song):
        target = self._existing_directory(song)
        # Remove the entry from the catalog in one move before cleaning up its files.
        with tempfile.TemporaryDirectory(
            dir=self.root, prefix=".delete-", ignore_cleanup_errors=True
        ) as temp:
            removed = Path(temp) / song.id
            try:
                target.rename(removed)
            except FileNotFoundError:
                raise SettingsError("歌库曲目不存在。", 404) from None
            if song.is_default:
                try:
                    self._write_default(song, False)
                except sqlite3.Error:
                    removed.rename(target)
                    raise

    def new_song(
        self,
        payload,
        *,
        full_song=False,
        origin="",
        provider="",
        parameters=None,
        replicate_voice=None,
        source=None,
    ):
        fields = _metadata(payload)
        version_name = _version_name(payload.get("version_name", ""))
        identity = [text_key(field) for field in fields.values()]
        if full_song:
            identity.append("full_song")
        if parameters is not None:
            identity = [
                "preload",
                _recording_key(fields["title"], fields["artist"], fields["netease_id"]),
                provider,
                fields["voice"],
                parameters,
                asdict(replicate_voice) if replicate_voice else None,
            ]
        track_id = hashlib.sha256(
            json.dumps(identity, sort_keys=True).encode()
        ).hexdigest()[:16]
        target = self.root / track_id
        if target.exists():
            raise SettingsError("这首歌的同一版本已经入库。", 409)
        return StoredSong(
            track_id,
            target / "audio.mp3",
            full_song=full_song,
            origin=origin,
            provider=provider or ("flowbee" if origin == "preload" else ""),
            query=(
                (source.query if source else "")
                or text_key(f"{fields['title']} {fields['artist']}")
            )
            if origin == "preload"
            else "",
            mix_key=f"{parameters['instrumental_volume']},{parameters['backup_vocals_volume']}"
            if parameters is not None
            else "",
            title_from_query=source.title_from_query if source else False,
            version_name=version_name,
            parameters=parameters,
            replicate_voice=replicate_voice,
            **fields,
        )

    def online_song(self, cover, query, voice, mix_key, *, full_song, provider):
        title = _CONTROL.sub(" ", cover.title).strip()[:80].strip()
        if not text_key(title):
            title = "点播歌曲"
        artist = _CONTROL.sub(" ", cover.artist).strip()[:80].strip()
        source = cover.netease_id or song_id_from_url(query) or ""
        query_key = text_key(query)
        if source:
            recording = ["netease", source]
        elif artist and not cover.title_from_query:
            recording = ["title", text_key(title), text_key(artist)]
        else:
            recording = ["query", query_key]
        identity = ["online", provider, recording, text_key(voice), mix_key, full_song]
        track_id = hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:16]
        fields = _metadata(
            {"title": title, "artist": artist, "voice": voice, "netease_id": source}
        )
        return StoredSong(
            track_id,
            self.root / track_id / "audio.mp3",
            full_song=full_song,
            origin="online",
            provider=provider,
            query=query_key,
            mix_key=mix_key,
            title_from_query=cover.title_from_query,
            **fields,
        )

    async def import_mp3(self, payload):
        full_song = payload.get("full_song", False)
        if type(full_song) is not bool:
            raise SettingsError("请选择上传的是整首歌曲还是片段。")
        song = self.new_song(
            payload,
            full_song=full_song,
            origin="upload" if "full_song" in payload else "",
        )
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
        self.root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.root, prefix=".import-") as temp:
            stage = Path(temp)
            mp3 = stage / "audio.mp3"
            mp3.write_bytes(audio)
            await media.validate_mp3(mp3, expected_seconds=expected_seconds)
            return await self._save_audio(song, stage, replace_existing)

    async def save_generated(self, song, audio_path, *, replace_existing=False):
        """Store the validated output from Singer before it can be reused."""
        if not 0 < audio_path.stat().st_size <= MAX_STORED_AUDIO_BYTES:
            raise SettingsError("生成音频为空或超过 50 MiB。")
        self.root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.root, prefix=".import-") as temp:
            stage = Path(temp)
            shutil.copyfile(audio_path, stage / "audio.mp3")
            return await self._save_audio(song, stage, replace_existing)

    async def _save_audio(self, song, stage, replace_existing):
        if replace_existing:
            self._existing_directory(song)
            (stage / "audio.mp3").replace(song.path)
            return song
        return await self._publish(song, stage)

    async def _publish(self, song, stage):
        fields = {
            key: getattr(song, key)
            for key in (
                "title",
                "artist",
                "voice",
                "netease_id",
                "full_song",
                "origin",
                "provider",
                "query",
                "mix_key",
                "title_from_query",
                "version_name",
                "parameters",
            )
        }
        if song.replicate_voice:
            fields["replicate_voice"] = asdict(song.replicate_voice)
        try:
            (song,) = await asyncio.to_thread(self._assign_numbers, [song])
        except sqlite3.Error as exc:
            raise SettingsError("无法保存歌库序号。", 500) from exc
        (stage / "track.json").write_text(
            json.dumps(fields, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        target = song.path.parent
        try:
            stage.rename(target)
        except OSError as exc:
            if target.exists():
                raise SettingsError("这首歌的同一版本已经入库。", 409) from exc
            raise
        return song
