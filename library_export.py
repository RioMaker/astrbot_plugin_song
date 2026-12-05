"""Portable, versioned ZIP export of the finished song library."""

import asyncio
import hashlib
import json
import re
import shutil
import tempfile
import unicodedata
from dataclasses import asdict
from datetime import datetime, timezone
from itertools import groupby
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from .library import primary_versions
from .settings import PLUGIN_NAME, VERSION, SettingsError

ARCHIVE_NAME = "astrbot-song-library"
_GUIDE = Path(__file__).with_name("assets") / "library-export-agents.md"
_CHUNK_BYTES = 1024 * 1024


def _write_json(archive, path, data):
    encoded = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    archive.writestr(
        f"{ARCHIVE_NAME}/{path}", encoded.encode("utf-8", "backslashreplace")
    )


def _recording_id(recording_key):
    platform, _, source_id = recording_key.partition(":")
    if platform == "netease" and re.fullmatch(r"[0-9]{1,20}", source_id):
        return f"netease-{source_id}"
    digest = hashlib.sha256(recording_key.encode("utf-8", "surrogatepass")).hexdigest()
    return f"local-{digest[:20]}"


def _directory_label(title):
    safe = "".join(
        " "
        if char in '<>:"/\\|?*' or unicodedata.category(char).startswith("C")
        else char
        for char in title
    )
    return " ".join(safe.split())[:28].rstrip(" .")


def _write_version(archive, catalog, directory, recording_id, song, source):
    directory = f"{directory}/versions/{song.id}"
    audio_path = f"{directory}/audio.mp3"
    audio = ZipInfo(f"{ARCHIVE_NAME}/{audio_path}")
    audio.file_size = song.size_bytes
    # MP3 is already compressed, so keep ZipInfo's default ZIP_STORED method.
    with catalog.open_audio(song) as original, archive.open(audio, "w") as output:
        shutil.copyfileobj(original, output, length=_CHUNK_BYTES)
    if not audio.file_size:
        raise SettingsError("打包时发现空音频，请刷新歌库后重试。", 409)

    voice = song.replicate_voice
    metadata_path = f"{directory}/version.json"
    entry = {
        "id": song.id,
        "number": song.version_number,
        "name": song.version_name or None,
        "scope": song.scope,
        "metadata_path": metadata_path,
    }
    _write_json(
        archive,
        metadata_path,
        {
            **entry,
            "song_id": recording_id,
            "title": song.title,
            "artist": song.artist or None,
            "title_from_query": song.title_from_query,
            "created_at_ns": str(song.created_at_ns),
            "is_default": song.is_default,
            "audio": {"path": audio_path, "size_bytes": audio.file_size},
            "source": source,
            "generation": {
                "origin": song.origin or None,
                "provider": song.provider or None,
                "voice": song.voice or None,
                "parameters": song.parameters,
                "mix": song.mix() or None,
                "pitch_result": asdict(song.pitch_result)
                if song.pitch_result
                else None,
                "replicate_voice": {
                    "name": voice.name,
                    "label": voice.label,
                    "source_type": "local" if voice.local_model_id else "zip_url",
                    "pitch": voice.pitch,
                    "index_rate": voice.index_rate,
                    "protect": voice.protect,
                    "vocal_low": voice.vocal_low or None,
                    "vocal_high": voice.vocal_high or None,
                }
                if voice
                else None,
            },
        },
    )
    return entry


def _write_song(archive, catalog, recording_key, versions):
    preferred = primary_versions(versions)[0]
    recording_id = _recording_id(recording_key)
    label = _directory_label(preferred.catalog_title)
    directory = f"songs/{recording_id}"
    if label:
        directory += f"--{label}"
    sources = {
        source_id: {
            "platform": "netease",
            "id": source_id,
            "url": f"https://music.163.com/song?id={source_id}",
        }
        for source_id in sorted(
            {song.netease_id for song in versions if song.netease_id}
        )
    }
    metadata_path = f"{directory}/song.json"
    entry = {
        "id": recording_id,
        "number": preferred.number,
        "title": preferred.title,
        "artist": preferred.artist or None,
        "remark": preferred.remark or None,
        "metadata_path": metadata_path,
    }
    _write_json(
        archive,
        metadata_path,
        {
            **entry,
            "title_from_query": preferred.title_from_query,
            "aliases": sorted({alias for song in versions for alias in song.aliases}),
            "sources": list(sources.values()),
            "playback_version_id": preferred.id,
            "versions": [
                _write_version(
                    archive,
                    catalog,
                    directory,
                    recording_id,
                    song,
                    sources.get(song.netease_id),
                )
                for song in versions
            ],
        },
    )
    return entry


def build_archive(catalog, songs):
    exported_at = datetime.now(timezone.utc)
    filename = f"{ARCHIVE_NAME}-{exported_at:%Y%m%dT%H%M%SZ}.zip"
    output = tempfile.TemporaryFile(dir=catalog.root, prefix=".export-")
    try:
        with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
            archive.write(_GUIDE, f"{ARCHIVE_NAME}/AGENTS.md")
            numbered = sorted(
                songs, key=lambda song: (song.number, song.version_number)
            )
            entries = [
                _write_song(archive, catalog, key, list(versions))
                for key, versions in groupby(
                    numbered, key=lambda song: song.recording_key
                )
            ]
            _write_json(
                archive,
                "manifest.json",
                {
                    "format": ARCHIVE_NAME,
                    "schema_version": 1,
                    "exported_at": exported_at.isoformat(timespec="seconds"),
                    "plugin": {"name": PLUGIN_NAME, "version": VERSION},
                    "counts": {"songs": len(entries), "versions": len(songs)},
                    "songs": entries,
                },
            )
        size_bytes = output.tell()
        output.seek(0)
        return output, filename, size_bytes
    except BaseException:
        output.close()
        raise


async def archive_chunks(archive):
    with archive:
        while chunk := await asyncio.to_thread(archive.read, _CHUNK_BYTES):
            yield chunk
