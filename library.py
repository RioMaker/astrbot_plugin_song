"""Persistent catalog of finished audio."""

import asyncio
import base64
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import unicodedata
import uuid
from contextlib import closing, suppress
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from stat import S_ISREG
from time import time_ns

from . import media
from .netease import song_id_from_url
from .pitch import PitchResult
from .playlists import discard_version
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
AUDIO_CACHE_CHUNK_BYTES = 1024 * 1024
VERSION_NAME_MAX_LENGTH = 40
SONG_REMARK_MAX_LENGTH = 80
_CLIP_PARAMETERS = ("clip_start", "clip_duration", "auto_clip_start")
VERSION_PARAMETERS = (
    "full_song",
    *_CLIP_PARAMETERS,
    "pitch",
    "pitch_mode",
    "auto_pitch",
    "instrumental_volume",
    "backup_vocals_volume",
)
_MODEL_PARAMETERS = ("replicate_model", "replicate_model_version")
_MAX_BASE64_CHARS = ((MAX_AUDIO_BYTES + 2) // 3) * 4
_ID = re.compile(r"[0-9a-f]{16}")
_AUDIO_FILE = re.compile(r"audio(?:-[0-9a-f]{32})?\.mp3")
_NUMBER_REFERENCE = re.compile(r"#[0-9]+")
_VERSION_REFERENCE = re.compile(r"#[0-9]+\.[0-9]+")
_NETEASE_ID = re.compile(r"[0-9]{1,20}")
_SEPARATORS = re.compile(r"[\s\-—–·《》]+")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_GENERATED_ORIGINS = {"online", "preload"}
_CREATE_NETEASE_TITLES = (
    "CREATE TABLE IF NOT EXISTS netease_titles ("
    "netease_id TEXT PRIMARY KEY, title TEXT NOT NULL, artist TEXT NOT NULL)"
)
_CREATE_SONG_REMARKS = (
    "CREATE TABLE IF NOT EXISTS song_remarks ("
    "recording_key TEXT PRIMARY KEY, remark TEXT NOT NULL)"
)
_CREATE_SONG_ALIASES = (
    "CREATE TABLE IF NOT EXISTS song_aliases (recording_key TEXT NOT NULL, "
    "title TEXT NOT NULL, PRIMARY KEY (recording_key, title))"
)


def text_key(text):
    return _SEPARATORS.sub("", unicodedata.normalize("NFKC", text)).casefold()


def _clean_song_text(text):
    return _CONTROL.sub(" ", text).strip()[:80].strip()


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


def version_parameters(settings, mix=None):
    keys = VERSION_PARAMETERS
    if settings.full_song:
        keys = tuple(key for key in keys if key not in _CLIP_PARAMETERS)
    if settings.generation_provider == "replicate":
        keys += _MODEL_PARAMETERS
    parameters = {key: getattr(settings, key) for key in keys}
    for key in ("auto_pitch", "auto_clip_start"):
        if parameters.get(key) is False:
            parameters.pop(key)
    if settings.allow_user_mix and mix:
        parameters.update(mix)
    return parameters


def snapshot_voice(voice):
    return replace(voice, gender="other", description="", preview_url="", enabled=True)


def _mix_key(parameters):
    return f"{parameters['instrumental_volume']},{parameters['backup_vocals_volume']}"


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


def _audio_revision(path, snapshot):
    identity = (
        f"{path.name}:{snapshot.st_ino}:{snapshot.st_mtime_ns}:{snapshot.st_size}"
    )
    return hashlib.blake2s(identity.encode("ascii"), digest_size=16).hexdigest()


@dataclass(frozen=True)
class StoredSong:
    id: str
    path: Path
    title: str
    artist: str
    voice: str
    netease_id: str
    created_at_ns: int
    full_song: bool = False
    number: int | None = None
    version_number: int | None = None
    origin: str = ""
    provider: str = ""
    query: str = ""
    mix_key: str = ""
    title_from_query: bool = False
    version_name: str = ""
    parameters: dict | None = None
    replicate_voice: Voice | None = None
    is_default: bool = False
    managed: bool = False
    size_bytes: int = 0
    audio_revision: str = ""
    remark: str = ""
    recording_group: str = ""
    aliases: tuple[str, ...] = ()
    pitch_result: PitchResult | None = None

    @property
    def recording_key(self):
        return self.recording_group or _recording_key(
            self.title, self.artist, self.netease_id
        )

    @property
    def version_signature(self):
        return (
            _recording_key(self.title, self.artist, self.netease_id),
            self.provider,
            self.voice,
            self.replicate_voice,
            self.parameters,
        )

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
            and not self.managed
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

    def with_generation(self, settings, voice, replicate_voice, version_name):
        parameters = version_parameters(settings)
        return replace(
            self,
            voice=voice,
            full_song=settings.full_song,
            origin=self.origin or "upload",
            provider=settings.generation_provider,
            mix_key=_mix_key(parameters),
            version_name=_version_name(version_name),
            parameters=parameters,
            replicate_voice=replicate_voice,
            managed=True,
        )

    def display_title(self, *, include_voice=True):
        return self.remark or (
            "点播歌曲" if self.title_from_query and not include_voice else self.title
        )

    @property
    def catalog_title(self):
        return self.remark or ("歌名待确认" if self.title_from_query else self.title)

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
            "original_title": self.title,
            "remark": self.remark,
            "recording": self.recording_key,
            "version_number": self.version_number,
            "size_bytes": self.size_bytes,
            "audio_revision": self.audio_revision,
            "is_default": self.is_default,
            "version_name": self.version_name,
            "provider": self.provider,
            "parameters": self.parameters,
            "mix": self.mix(),
            "voice_name": self.replicate_voice.name if self.replicate_voice else "",
            "voice_range": (
                [self.replicate_voice.vocal_low, self.replicate_voice.vocal_high]
                if self.replicate_voice
                else []
            ),
            "pitch_result": asdict(self.pitch_result) if self.pitch_result else None,
            "pitch_label": self.pitch_result.label() if self.pitch_result else "",
        }


def is_reference(query):
    return query.startswith("#") and bool(
        _NUMBER_REFERENCE.fullmatch(query)
        or _VERSION_REFERENCE.fullmatch(query)
        or _ID.fullmatch(query[1:].lower())
    )


def primary_versions(songs):
    selected = {}
    for song in sorted(
        songs,
        key=lambda song: (not song.is_default, not song.full_song, song.version_number),
    ):
        selected.setdefault(song.recording_key, song)
    return sorted(selected.values(), key=lambda song: song.number)


def search(songs, keyword, *, include_voice=True, recordings_only=False, scope=None):
    if recordings_only:
        songs = primary_versions(songs)
    if scope is not None:
        songs = [song for song in songs if song.scope == scope]
    if recordings_only and is_reference(keyword):
        return [song for song in songs if song.command_reference == keyword]
    key = text_key(keyword)
    return [
        song
        for song in songs
        if key
        in text_key(
            f"{song.title} {song.artist} {song.voice if include_voice else ''} "
            f"{'' if recordings_only else song.reference}"
        )
        or any(
            key in text_key(f"{title} {song.artist}")
            for title in (song.remark, *song.aliases)
        )
    ]


def _source_candidates(songs, source):
    by_id = [song for song in songs if song.netease_id == source.id]
    artist = text_key(source.artist)
    if by_id or not artist:
        return by_id
    # Old entries can lack an ID. Require confirmed recording metadata there.
    titles = {text_key(title) for title in (source.title, *source.aliases)}
    return [
        song
        for song in songs
        if not song.netease_id
        and not song.title_from_query
        and text_key(song.artist) == artist
        and text_key(song.title) in titles
    ]


def matches(
    songs,
    query,
    *,
    voices=(),
    default_voices=(),
    mix_key="",
    recordings_only=False,
    source_song=None,
):
    reference = is_reference(query)
    if reference:
        candidates = primary_versions(
            song for song in songs if song.command_reference == query
        )
        if recordings_only:
            return candidates
        if not candidates:
            candidates = [song for song in songs if song.reference == query.lower()]
    elif source := song_id_from_url(query):
        candidates = [song for song in songs if song.netease_id == source]
    elif source_song is not None:
        candidates = _source_candidates(songs, source_song)
    else:
        key = text_key(query)
        if not key:
            return []
        candidates = [
            song
            for song in songs
            if key == song.query
            or any(
                key
                in (
                    text_key(title),
                    text_key(f"{title} {song.artist}"),
                    text_key(f"{song.artist} {title}"),
                )
                for title in (song.title, song.remark, *song.aliases)
                if title
            )
        ]
    if recordings_only:
        recordings = {song.recording_key for song in candidates}
        return primary_versions(
            song for song in songs if song.recording_key in recordings
        )
    defaults = {}
    if not (reference or voices or mix_key):
        defaults = {song.recording_key: song for song in songs if song.is_default}
    if not reference:
        candidates = [
            song
            for song in candidates
            if song.mix_key == mix_key
            or not mix_key
            and (song.managed or song.recording_key in defaults)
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
    if first.managed or second.managed:
        return False
    if first.parameters is not None and second.parameters is not None:
        keys = first.parameters.keys() | second.parameters.keys()
        if first.full_song != second.full_song:
            keys.difference_update(("full_song", *_CLIP_PARAMETERS))
        if first.replicate_voice != second.replicate_voice or any(
            first.parameters.get(key) != second.parameters.get(key) for key in keys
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

    def _audio_entry(self, info):
        entry = info.parent
        if entry.is_symlink() or info.is_symlink():
            return None
        data = json.loads(info.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        filename = data.get("audio", "audio.mp3")
        if not isinstance(filename, str) or not _AUDIO_FILE.fullmatch(filename):
            return None
        audio = entry / filename
        snapshot = audio.lstat()
        if S_ISREG(snapshot.st_mode) and snapshot.st_size:
            return data, audio, snapshot
        return None

    def _stored_songs(self):
        songs = []
        for info in self.root.glob("*/track.json"):
            entry = info.parent
            if not _ID.fullmatch(entry.name):
                continue
            try:
                stored = self._audio_entry(info)
                if stored is None:
                    continue
                data, audio, audio_stat = stored
                created_at_ns = data.get("created_at_ns")
                if type(created_at_ns) is not int or not 0 < created_at_ns < 2**63:
                    directory = entry.stat()
                    directory_time = (
                        directory.st_ctime_ns
                        if os.name == "nt"
                        else directory.st_mtime_ns
                    )
                    created_at_ns = min(
                        getattr(directory, "st_birthtime_ns", directory_time),
                        info.stat().st_mtime_ns,
                        audio_stat.st_mtime_ns,
                    )
                parameters = data.get("parameters")
                if isinstance(parameters, dict):
                    parameters = validate_patch(
                        {
                            key: value
                            for key, value in parameters.items()
                            if key in VERSION_PARAMETERS + _MODEL_PARAMETERS
                        }
                    )
                    for key in ("auto_pitch", "auto_clip_start"):
                        if parameters.get(key) is False:
                            parameters.pop(key)
                else:
                    parameters = None
                origin = data.get("origin")
                voice = data.get("replicate_voice")
                songs.append(
                    StoredSong(
                        entry.name,
                        audio,
                        created_at_ns=created_at_ns,
                        size_bytes=audio_stat.st_size,
                        audio_revision=_audio_revision(audio, audio_stat),
                        full_song=data.get("full_song") is True,
                        origin=origin
                        if origin in ("online", "preload", "upload")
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
                        pitch_result=PitchResult.from_metadata(
                            data.get("pitch_result")
                        ),
                        replicate_voice=Voice(
                            **{
                                key: value
                                for key, value in validate_voice(voice).items()
                                if key != "__template_key"
                            }
                        )
                        if isinstance(voice, dict)
                        else None,
                        managed=data.get(
                            "managed", origin == "preload" and parameters is not None
                        )
                        is True,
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
        return songs

    def _read(self):
        index = self.root / "song_numbers.sqlite3"
        if not index.exists() and not any(self.root.glob("*/track.json")):
            return []
        with closing(sqlite3.connect(index)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return self._assign_numbers(db, self._stored_songs())

    def _catalog_numbers(self, db, songs):
        db.execute(
            "CREATE TABLE IF NOT EXISTS song_numbers ("
            "number INTEGER PRIMARY KEY, song_id TEXT NOT NULL UNIQUE)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS recording_numbers ("
            "number INTEGER PRIMARY KEY, recording_key TEXT NOT NULL UNIQUE)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS recording_aliases ("
            "recording_key TEXT PRIMARY KEY, recording_number INTEGER NOT NULL)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS recording_versions ("
            "recording_number INTEGER NOT NULL, song_id TEXT NOT NULL, "
            "version_number INTEGER NOT NULL, PRIMARY KEY (recording_number, song_id), "
            "UNIQUE (recording_number, version_number))"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS recording_times ("
            "recording_key TEXT PRIMARY KEY, first_version_at_ns INTEGER NOT NULL)"
        )
        legacy = dict(db.execute("SELECT song_id, number FROM song_numbers"))
        recordings = dict(
            db.execute("SELECT recording_key, number FROM recording_numbers")
        )
        keys_by_number = {number: key for key, number in recordings.items()}
        recordings.update(
            db.execute("SELECT recording_key, recording_number FROM recording_aliases")
        )
        last_number = max(set(keys_by_number).union(legacy.values()), default=0)
        versions, last_versions = {}, {}
        for number, song_id, version in db.execute(
            "SELECT recording_number, song_id, version_number FROM recording_versions"
        ):
            versions[number, song_id] = version
            last_versions[number] = max(last_versions.get(number, 0), version)

        # Migrate old audio numbers in order. The first version keeps its old
        # number for the recording, and retired numbers stay reserved.
        numbers, first_times = {}, {}
        for song in sorted(
            songs, key=lambda song: (song.id not in legacy, legacy.get(song.id, 0))
        ):
            key = song.recording_key
            if key not in recordings:
                if song.number in keys_by_number:
                    # A confirmed source ID can be added when upgrading a clip.
                    number = song.number
                    db.execute(
                        "INSERT INTO recording_aliases VALUES (?, ?)", (key, number)
                    )
                else:
                    number = legacy.get(song.id)
                    if number is None or number in keys_by_number:
                        last_number += 1
                        number = last_number
                    db.execute(
                        "INSERT INTO recording_numbers (number, recording_key) VALUES (?, ?)",
                        (number, key),
                    )
                    keys_by_number[number] = key
                recordings[key] = number

            number = recordings[key]
            version_key = (number, song.id)
            if version_key not in versions:
                version = last_versions.get(number, 0) + 1
                db.execute(
                    "INSERT INTO recording_versions VALUES (?, ?, ?)",
                    (number, song.id, version),
                )
                last_versions[number] = versions[version_key] = version
            recording = keys_by_number[number]
            numbers[song.id] = (number, versions[version_key], recording)
            first_times[recording] = min(
                first_times.get(recording, song.created_at_ns), song.created_at_ns
            )
        db.executemany(
            "INSERT INTO recording_times VALUES (?, ?) "
            "ON CONFLICT(recording_key) DO UPDATE SET "
            "first_version_at_ns = excluded.first_version_at_ns "
            "WHERE excluded.first_version_at_ns < recording_times.first_version_at_ns",
            first_times.items(),
        )
        return numbers

    def _assign_numbers(self, db, songs):
        numbers = self._catalog_numbers(db, songs)
        db.execute(
            "CREATE TABLE IF NOT EXISTS song_defaults ("
            "recording_key TEXT PRIMARY KEY, song_id TEXT NOT NULL)"
        )
        defaults = dict(db.execute("SELECT recording_key, song_id FROM song_defaults"))
        db.execute(_CREATE_SONG_REMARKS)
        remarks = dict(db.execute("SELECT recording_key, remark FROM song_remarks"))
        db.execute(_CREATE_SONG_ALIASES)
        aliases = {}
        for recording_key, title in db.execute(
            "SELECT recording_key, title FROM song_aliases"
        ):
            aliases.setdefault(recording_key, []).append(title)
        titles = {}
        if any(song.title_from_query and song.netease_id for song in songs):
            db.execute(_CREATE_NETEASE_TITLES)
            titles = {
                song_id: (title, artist)
                for song_id, title, artist in db.execute(
                    "SELECT netease_id, title, artist FROM netease_titles"
                )
            }
        numbered = []
        for song in songs:
            number, version_number, recording_key = numbers[song.id]
            if song.title_from_query and song.netease_id in titles:
                title, artist = titles[song.netease_id]
                song = replace(
                    song,
                    title=title,
                    artist=song.artist or artist,
                    title_from_query=False,
                )
            numbered.append(
                replace(
                    song,
                    number=number,
                    version_number=version_number,
                    recording_group=recording_key,
                    is_default=defaults.get(recording_key) == song.id,
                    remark=remarks.get(recording_key, ""),
                    aliases=tuple(aliases.get(recording_key, ())),
                )
            )
        return numbered

    def renumber(self):
        if not self.root.is_dir():
            return [], 0
        with closing(sqlite3.connect(self.root / "song_numbers.sqlite3")) as db, db:
            db.execute("BEGIN IMMEDIATE")
            songs = self._assign_numbers(db, self._stored_songs())
            active = {song.number for song in songs}
            ordered = [
                (number, key)
                for number, key in db.execute(
                    "SELECT r.number, r.recording_key FROM recording_numbers AS r "
                    "JOIN recording_times AS t USING (recording_key) "
                    "ORDER BY t.first_version_at_ns, r.number"
                )
                if number in active
            ]
            numbers = {old: new for new, (old, _) in enumerate(ordered, 1)}
            aliases = [
                (key, numbers[old])
                for key, old in db.execute(
                    "SELECT recording_key, recording_number FROM recording_aliases"
                )
                if old in numbers
            ]
            versions = [
                (numbers[old], song_id, version)
                for old, song_id, version in db.execute(
                    "SELECT recording_number, song_id, version_number FROM recording_versions"
                )
                if old in numbers
            ]

            # Rebuild the index in one transaction so swapped numbers cannot collide.
            db.execute("DELETE FROM song_numbers")
            db.execute("DELETE FROM recording_aliases")
            db.execute("DELETE FROM recording_versions")
            db.execute("DELETE FROM recording_numbers")
            db.executemany(
                "INSERT INTO recording_numbers VALUES (?, ?)",
                ((numbers[old], key) for old, key in ordered),
            )
            db.executemany("INSERT INTO recording_aliases VALUES (?, ?)", aliases)
            db.executemany("INSERT INTO recording_versions VALUES (?, ?, ?)", versions)
        numbered = [replace(song, number=numbers[song.number]) for song in songs]
        return numbered, len(numbers)

    def cache_netease_titles(self, details):
        titles = []
        for song_id, track in details.items():
            title = _clean_song_text(track.title)
            if text_key(title):
                titles.append((song_id, title, _clean_song_text(track.artist)))
        if not titles:
            return False
        with closing(sqlite3.connect(self.root / "song_numbers.sqlite3")) as db, db:
            db.execute(_CREATE_NETEASE_TITLES)
            db.executemany(
                "INSERT INTO netease_titles (netease_id, title, artist) VALUES (?, ?, ?) "
                "ON CONFLICT(netease_id) DO NOTHING",
                titles,
            )
        return True

    def cache_aliases(self, recording_keys, titles):
        cleaned = [
            title
            for text in titles
            if (title := _clean_song_text(text)) == text and text_key(title)
        ]
        if cleaned:
            with closing(sqlite3.connect(self.root / "song_numbers.sqlite3")) as db, db:
                db.execute(_CREATE_SONG_ALIASES)
                db.executemany(
                    "INSERT INTO song_aliases (recording_key, title) VALUES (?, ?) "
                    "ON CONFLICT(recording_key, title) DO NOTHING",
                    ((key, title) for key in recording_keys for title in cleaned),
                )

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

    def set_remark(self, song, remark):
        if not isinstance(remark, str):
            raise SettingsError("备注必须为文本。")
        remark = remark.strip()
        if len(remark) > SONG_REMARK_MAX_LENGTH or _CONTROL.search(remark):
            raise SettingsError(
                f"备注须为不超过 {SONG_REMARK_MAX_LENGTH} 字的单行文本。"
            )
        self._existing_directory(song)
        with closing(sqlite3.connect(self.root / "song_numbers.sqlite3")) as db, db:
            db.execute(_CREATE_SONG_REMARKS)
            if remark:
                db.execute(
                    "INSERT INTO song_remarks (recording_key, remark) VALUES (?, ?) "
                    "ON CONFLICT(recording_key) DO UPDATE SET remark = excluded.remark",
                    (song.recording_key, remark),
                )
            else:
                db.execute(
                    "DELETE FROM song_remarks WHERE recording_key = ?",
                    (song.recording_key,),
                )
        return remark

    def set_default(self, song, enabled):
        self._existing_directory(song)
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

    def open_audio(self, song):
        self._existing_directory(song)
        return song.path.open("rb")

    def audio_source(self, reference):
        if not isinstance(reference, str) or not reference.startswith("#"):
            raise SettingsError("歌库曲目不存在。", 404)
        song_id = reference[1:]
        entry = self.root / song_id
        if (
            not _ID.fullmatch(song_id)
            or entry.resolve() != self.root.resolve() / song_id
        ):
            raise SettingsError("歌库曲目不存在。", 404)
        try:
            stored = self._audio_entry(entry / "track.json")
        except (OSError, ValueError):
            stored = None
        if stored is None:
            raise SettingsError("歌库音频不存在。", 404)
        _, path, snapshot = stored
        if snapshot.st_size > MAX_STORED_AUDIO_BYTES:
            raise SettingsError("歌库音频超过 50 MiB，无法预览。", 413)
        return path, _audio_revision(path, snapshot), snapshot.st_size

    def read_audio(self, path, revision, byte_range=None):
        try:
            with path.open("rb") as audio:
                length = MAX_STORED_AUDIO_BYTES + 1
                if byte_range is not None:
                    start, end = byte_range
                    audio.seek(start)
                    length = end - start + 1
                data = audio.read(length)
                snapshot = os.fstat(audio.fileno())
        except FileNotFoundError:
            raise SettingsError("歌库音频不存在。", 404) from None
        if max(snapshot.st_size, len(data)) > MAX_STORED_AUDIO_BYTES:
            raise SettingsError("歌库音频超过 50 MiB，无法预览。", 413)
        if revision != _audio_revision(path, snapshot):
            raise SettingsError("歌库音频已更新，请重新试听或预载。", 409)
        if byte_range is not None and len(data) != length:
            raise SettingsError("歌库音频分段不完整，请重新读取。", 409)
        if not data:
            raise SettingsError("歌库音频为空。", 404)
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
            try:
                with (
                    closing(sqlite3.connect(self.root / "song_numbers.sqlite3")) as db,
                    db,
                ):
                    discard_version(db, song.reference)
                    if song.is_default:
                        db.execute(
                            "DELETE FROM song_defaults WHERE song_id = ?", (song.id,)
                        )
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
        track_id = (
            uuid.uuid4().hex[:16]
            if parameters is not None
            else hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:16]
        )
        target = self.root / track_id
        if target.exists():
            raise SettingsError("这首歌的同一版本已经入库。", 409)
        return StoredSong(
            track_id,
            target / "audio.mp3",
            created_at_ns=time_ns(),
            full_song=full_song,
            origin=origin,
            provider=provider or ("flowbee" if origin == "preload" else ""),
            query=(
                (source.query if source else "")
                or text_key(f"{fields['title']} {fields['artist']}")
            )
            if origin == "preload"
            else "",
            mix_key=_mix_key(parameters) if parameters is not None else "",
            title_from_query=source.title_from_query if source else False,
            version_name=version_name,
            parameters=parameters,
            replicate_voice=replicate_voice,
            managed=parameters is not None,
            recording_group=source.recording_key if source else "",
            **fields,
        )

    def online_song(
        self, cover, query, voice, mix_key, settings, mix, *, created_at_ns
    ):
        title = _clean_song_text(cover.title)
        if not text_key(title):
            title = "点播歌曲"
        artist = _clean_song_text(cover.artist)
        source = cover.netease_id or song_id_from_url(query) or ""
        track_id = uuid.uuid4().hex[:16]
        replicate_voice = (
            snapshot_voice(voice)
            if settings.generation_provider == "replicate"
            else None
        )
        fields = _metadata(
            {
                "title": title,
                "artist": artist,
                "voice": voice.label if replicate_voice else voice,
                "netease_id": source,
            }
        )
        return StoredSong(
            track_id,
            self.root / track_id / "audio.mp3",
            created_at_ns=created_at_ns,
            full_song=settings.full_song,
            origin="online",
            provider=settings.generation_provider,
            query=text_key(query),
            mix_key=mix_key,
            title_from_query=cover.title_from_query,
            parameters=version_parameters(settings, mix),
            replicate_voice=replicate_voice,
            pitch_result=cover.pitch_result,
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

    async def save_mp3(self, song, audio, *, expected_seconds=None, previous=None):
        if len(audio) > MAX_STORED_AUDIO_BYTES:
            raise SettingsError("歌库 MP3 最大为 50 MiB。", 413)
        self.root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.root, prefix=".import-") as temp:
            stage = Path(temp)
            mp3 = stage / "audio.mp3"
            mp3.write_bytes(audio)
            await media.validate_mp3(mp3, expected_seconds=expected_seconds)
            return await self._save_audio(song, stage, previous)

    async def save_generated(self, song, audio_path, *, previous=None):
        """Store the validated output from Singer before it can be reused."""
        if not 0 < audio_path.stat().st_size <= MAX_STORED_AUDIO_BYTES:
            raise SettingsError("生成音频为空或超过 50 MiB。")
        self.root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.root, prefix=".import-") as temp:
            stage = Path(temp)
            shutil.copyfile(audio_path, stage / "audio.mp3")
            return await self._save_audio(song, stage, previous)

    async def _save_audio(self, song, stage, previous):
        audio = stage / "audio.mp3"
        snapshot = audio.stat()
        song = replace(song, size_bytes=snapshot.st_size)
        if previous is None:
            song = replace(song, audio_revision=_audio_revision(song.path, snapshot))
            return await asyncio.to_thread(self._publish, song, stage)
        target = self._existing_directory(previous)
        if song.parameters is None:
            audio.replace(previous.path)
            return replace(
                song,
                path=previous.path,
                audio_revision=_audio_revision(previous.path, snapshot),
            )

        # Publish the new audio and its parameters together through the track index.
        updated = replace(
            song,
            path=target / f"audio-{uuid.uuid4().hex}.mp3",
            created_at_ns=previous.created_at_ns,
        )
        self._write_track(updated, stage)
        audio.replace(updated.path)
        try:
            (stage / "track.json").replace(target / "track.json")
        except OSError:
            with suppress(OSError):
                updated.path.unlink()
            raise
        return replace(updated, audio_revision=_audio_revision(updated.path, snapshot))

    def _write_track(self, song, stage):
        fields = {
            key: getattr(song, key)
            for key in (
                "title",
                "artist",
                "voice",
                "netease_id",
                "created_at_ns",
                "full_song",
                "origin",
                "provider",
                "query",
                "mix_key",
                "title_from_query",
                "version_name",
                "parameters",
                "managed",
            )
        }
        fields["audio"] = song.path.name
        if song.replicate_voice:
            fields["replicate_voice"] = asdict(song.replicate_voice)
        if song.pitch_result:
            fields["pitch_result"] = asdict(song.pitch_result)
        (stage / "track.json").write_text(
            json.dumps(fields, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    def _publish(self, song, stage):
        target = song.path.parent
        published = False
        try:
            with closing(sqlite3.connect(self.root / "song_numbers.sqlite3")) as db, db:
                db.execute("BEGIN IMMEDIATE")
                *_, song = self._assign_numbers(db, [*self._stored_songs(), song])
                self._write_track(song, stage)
                try:
                    stage.rename(target)
                except OSError as exc:
                    if target.exists():
                        raise SettingsError("这首歌的同一版本已经入库。", 409) from exc
                    raise
                published = True
        except sqlite3.Error as exc:
            if published:
                target.rename(stage)
            raise SettingsError("无法保存歌库序号。", 500) from exc
        return song
