"""Persist chat song requests and their generation timelines."""

import json
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from time import time_ns

PAGE_SIZE = 25
_SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY,
    requested_at INTEGER NOT NULL,
    source TEXT NOT NULL,
    platform TEXT NOT NULL,
    user_id TEXT NOT NULL,
    user_name TEXT NOT NULL,
    group_id TEXT NOT NULL,
    group_name TEXT NOT NULL,
    query TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'received',
    title TEXT NOT NULL DEFAULT '',
    original_title TEXT NOT NULL DEFAULT '',
    artist TEXT NOT NULL DEFAULT '',
    song TEXT NOT NULL DEFAULT '{}',
    generation TEXT NOT NULL DEFAULT '{}',
    delivery TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS requests_recent ON requests (requested_at DESC, id DESC);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    request_id INTEGER NOT NULL REFERENCES requests (id),
    occurred_at INTEGER NOT NULL,
    level TEXT NOT NULL,
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_request ON events (request_id, id);
"""
_LIST_FIELDS = (
    "id, requested_at, source, platform, user_id, user_name, group_id, group_name, "
    "query, status, song, delivery"
)
_SEARCH_FIELDS = (
    "query",
    "title",
    "original_title",
    "artist",
    "user_name",
    "user_id",
    "group_name",
    "group_id",
)
_PENDING = "status IN ('received', 'queued', 'generating') OR delivery = 'pending'"
_progress_recorder = ContextVar("song_generation_recorder", default=None)


def now_ms():
    return time_ns() // 1_000_000


def clean_text(value, limit=120):
    if not isinstance(value, str):
        return ""
    text = " ".join(value.replace("\x00", "").split())[:limit]
    return text.encode("utf-8", errors="replace").decode("utf-8")


@contextmanager
def capture_generation(recorder):
    token = _progress_recorder.set(recorder)
    try:
        yield
    finally:
        _progress_recorder.reset(token)


async def generation_step(message):
    recorder = _progress_recorder.get()
    if recorder is not None:
        await recorder(message=message)


class RequestHistory:
    def __init__(self, path):
        self.path = path
        self._lock = Lock()
        self._db = None

    @contextmanager
    def _connect(self):
        with self._lock:
            if self._db is None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                db = sqlite3.connect(self.path, check_same_thread=False)
                try:
                    db.row_factory = sqlite3.Row
                    db.execute("PRAGMA journal_mode = WAL")
                    db.execute("PRAGMA synchronous = NORMAL")
                    db.execute("PRAGMA foreign_keys = ON")
                    db.executescript(_SCHEMA)
                except sqlite3.Error:
                    db.close()
                    raise
                self._db = db
            with self._db:
                yield self._db

    def close(self):
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None

    def begin(
        self,
        *,
        requested_at,
        source,
        platform,
        user_id,
        user_name,
        group_id,
        group_name,
        query,
    ):
        with self._connect() as db:
            cursor = db.execute(
                """INSERT INTO requests
                   (requested_at, source, platform, user_id, user_name, group_id,
                    group_name, query) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    requested_at,
                    source,
                    platform,
                    user_id,
                    user_name,
                    group_id,
                    group_name,
                    query,
                ),
            )
            self._event(db, cursor.lastrowid, requested_at, "info", "收到点歌请求。")
            return cursor.lastrowid

    @staticmethod
    def _event(db, request_id, occurred_at, level, message):
        db.execute(
            "INSERT INTO events (request_id, occurred_at, level, message) "
            "VALUES (?, ?, ?, ?)",
            (request_id, occurred_at, level, clean_text(message, 500)),
        )

    def update(
        self,
        request_id,
        *,
        status=None,
        group_name=None,
        song=None,
        generation=None,
        delivery=None,
        message="",
        level="info",
    ):
        timestamp = now_ms()
        fields = {
            "status": status,
            "group_name": group_name,
            "generation": json.dumps(generation) if generation is not None else None,
            "delivery": delivery,
        }
        if song is not None:
            fields["song"] = json.dumps(song)
            fields.update(
                (key, clean_text(song[key], 256))
                for key in ("title", "original_title", "artist")
            )
        values = {key: value for key, value in fields.items() if value is not None}
        with self._connect() as db:
            if values:
                assignments = ", ".join(f"{key} = ?" for key in values)
                db.execute(
                    f"UPDATE requests SET {assignments} WHERE id = ?",
                    (*values.values(), request_id),
                )
            if message:
                self._event(db, request_id, timestamp, level, message)

    @staticmethod
    def _unpack(row):
        result = dict(row)
        result["song"] = json.loads(result["song"])
        if "generation" in result:
            result["generation"] = json.loads(result["generation"])
        return result

    def list(self, page, keyword):
        if not self.path.is_file():
            return {"records": [], "total": 0, "page": 1, "pages": 1}
        with self._connect() as db:
            where, values = "", ()
            if keyword:
                db.create_function("casefold", 1, str.casefold, deterministic=True)
                search = " OR ".join(
                    f"instr(casefold({field}), ?) > 0" for field in _SEARCH_FIELDS
                )
                where = f" WHERE {search}"
                values = (keyword.casefold(),) * len(_SEARCH_FIELDS)
            db.execute("BEGIN")
            total = db.execute(
                f"SELECT COUNT(*) FROM requests{where}", values
            ).fetchone()[0]
            pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
            page = min(page, pages)
            rows = db.execute(
                f"SELECT {_LIST_FIELDS} FROM requests{where} "
                "ORDER BY requested_at DESC, id DESC LIMIT ? OFFSET ?",
                (*values, PAGE_SIZE, (page - 1) * PAGE_SIZE),
            )
            return {
                "records": [self._unpack(row) for row in rows],
                "total": total,
                "page": page,
                "pages": pages,
            }

    def detail(self, request_id):
        if not self.path.is_file():
            return None
        with self._connect() as db:
            db.execute("BEGIN")
            row = db.execute(
                f"SELECT {_LIST_FIELDS}, generation FROM requests WHERE id = ?",
                (request_id,),
            ).fetchone()
            if row is None:
                return None
            record = self._unpack(row)
            record["logs"] = [
                dict(event)
                for event in db.execute(
                    "SELECT occurred_at, level, message FROM events "
                    "WHERE request_id = ? ORDER BY id",
                    (request_id,),
                )
            ]
            return record

    def interrupt_unfinished(self):
        if not self.path.is_file():
            return
        with self._connect() as db:
            db.execute(
                "INSERT INTO events (request_id, occurred_at, level, message) "
                f"SELECT id, ?, 'warning', '插件停止，未收到任务或发送结果。' "
                f"FROM requests WHERE {_PENDING}",
                (now_ms(),),
            )
            db.execute(
                "UPDATE requests SET status = CASE WHEN status IN "
                "('received', 'queued', 'generating') THEN 'interrupted' ELSE status END, "
                "delivery = CASE WHEN delivery = 'pending' THEN 'interrupted' ELSE delivery END "
                f"WHERE {_PENDING}"
            )
