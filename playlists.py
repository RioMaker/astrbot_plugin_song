"""Dashboard playlists use stable version references, independent of display numbers."""

import sqlite3
import uuid
from contextlib import closing

from .settings import SettingsError

FAVORITES = "liked"
RESERVED_NAMES = {"全部歌曲", "仅整首", "喜欢的歌"}


def _schema(db):
    db.execute(
        "CREATE TABLE IF NOT EXISTS playlists (owner TEXT NOT NULL, id TEXT NOT NULL, "
        "name TEXT NOT NULL, PRIMARY KEY(owner, id), UNIQUE(owner, name))"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS playlist_items (position INTEGER PRIMARY KEY, "
        "owner TEXT NOT NULL, playlist TEXT NOT NULL, reference TEXT NOT NULL, "
        "UNIQUE(owner, playlist, reference))"
    )


def discard_version(db, reference):
    _schema(db)
    db.execute("DELETE FROM playlist_items WHERE reference = ?", (reference,))


def _snapshot(db, owner):
    lists = {FAVORITES: {"id": FAVORITES, "name": "喜欢的歌", "references": []}}
    for key, name in db.execute(
        "SELECT id, name FROM playlists WHERE owner = ? ORDER BY rowid", (owner,)
    ):
        lists[key] = {"id": key, "name": name, "references": []}
    for key, reference in db.execute(
        "SELECT playlist, reference FROM playlist_items WHERE owner = ? ORDER BY position",
        (owner,),
    ):
        lists[key]["references"].append(reference)
    return list(lists.values())


def _change(db, owner, payload, library):
    action = payload.get("action")
    key = payload.get("id")
    if action == "create":
        key = uuid.uuid4().hex
    elif key != FAVORITES:
        if (
            not isinstance(key, str)
            or not db.execute(
                "SELECT 1 FROM playlists WHERE owner = ? AND id = ?", (owner, key)
            ).fetchone()
        ):
            raise SettingsError("歌单不存在，请刷新后重试。", 404)
    elif action not in ("add", "remove"):
        raise SettingsError("喜欢的歌只能添加或移除歌曲。")

    if action in ("create", "rename"):
        name = payload.get("name")
        name = name.strip() if isinstance(name, str) else ""
        if not 1 <= len(name) <= 40 or not name.isprintable():
            raise SettingsError("歌单名应为 1 到 40 个可显示字符。")
        if (
            name in RESERVED_NAMES
            or db.execute(
                "SELECT 1 FROM playlists WHERE owner = ? AND name = ? AND id != ?",
                (owner, name, key),
            ).fetchone()
        ):
            raise SettingsError("这个歌单名已被使用。", 409)
        if action == "create":
            db.execute("INSERT INTO playlists VALUES (?, ?, ?)", (owner, key, name))
        else:
            db.execute(
                "UPDATE playlists SET name = ? WHERE owner = ? AND id = ?",
                (name, owner, key),
            )
    elif action == "delete":
        db.execute(
            "DELETE FROM playlist_items WHERE owner = ? AND playlist = ?", (owner, key)
        )
        db.execute("DELETE FROM playlists WHERE owner = ? AND id = ?", (owner, key))
    elif action not in ("add", "remove"):
        raise SettingsError("无效的歌单操作。")

    if action in ("add", "remove") or (action == "create" and "references" in payload):
        refs = payload.get("references")
        if (
            not isinstance(refs, list)
            or not refs
            or not all(isinstance(ref, str) for ref in refs)
        ):
            raise SettingsError("请选择歌曲版本。")
        for ref in dict.fromkeys(refs):
            if action == "remove":
                db.execute(
                    "DELETE FROM playlist_items WHERE owner = ? AND playlist = ? AND reference = ?",
                    (owner, key, ref),
                )
            else:
                library.audio_source(ref)
                db.execute(
                    "INSERT INTO playlist_items (owner, playlist, reference) VALUES (?, ?, ?) "
                    "ON CONFLICT(owner, playlist, reference) DO NOTHING",
                    (owner, key, ref),
                )
    return key


def playlists(library, owner, payload=None):
    library.root.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(library.root / "song_numbers.sqlite3")) as db, db:
        db.execute("BEGIN IMMEDIATE" if payload is not None else "BEGIN")
        _schema(db)
        key = _change(db, owner, payload, library) if payload is not None else None
        return {"playlists": _snapshot(db, owner), "id": key}
