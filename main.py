"""AstrBot commands, LLM tools and Page endpoints for AI singing."""

import asyncio
import hashlib
import json
import re
import sqlite3
import uuid
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import replace
from functools import partial, wraps
from pathlib import Path
from random import choice
from time import monotonic, time_ns

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star
from astrbot.api.web import (
    PluginUploadFile,
    error_response,
    json_response,
    request,
    stream_response,
)
from astrbot.core.utils.astrbot_path import get_astrbot_data_path
from starlette.responses import Response

from . import (
    flowbee,
    library,
    library_export,
    library_image,
    media,
    netease,
    spontaneous,
)
from .netease import MusicError
from .pitch import PitchError, PitchModelBusy
from .playlists import playlists
from .replicate_api import ReplicateError
from .request_history import RequestHistory, capture_generation, clean_text, now_ms
from .settings import (
    FLOWBEE_VOICE_PLAZA,
    GENDERS,
    GENERATION_PROVIDERS,
    PITCH_MAX,
    PITCH_MIN,
    PITCH_OFFSETS,
    PLUGIN_NAME,
    TOKEN_ENV,
    VERSION,
    VOLUME_MAX,
    VOLUME_MIN,
    Settings,
    SettingsError,
    validate_patch,
)
from .singer import Singer, SingError
from .usage import UsageLog
from .voice_files import MAX_VOICE_FILE_BYTES

_EFFECT_ARGUMENT = re.compile(r"\s+[|｜]\s+|\s+(?:带)?伴奏(?:[+-]?\d+)?$")
_DETUNE_ARGUMENT = re.compile(r"(?<!\S)-跑调")
LIBRARY_PAGE_SIZE = 12
LIBRARY_COMMAND_PAGE_SIZE = 100
LIBRARY_SCOPE_LABELS = {"full": "整首", "clip": "片段", "unknown": ""}
LIBRARY_CATEGORY_SCOPES = {"全部": None, "整曲": "full", "整首": "full", "片段": "clip"}
LIBRARY_JOB_LIMIT = 2
LIBRARY_JOB_HISTORY = 5
LIBRARY_TITLE_RETRY_SECONDS = 30
LIBRARY_SEARCH_TIMEOUT = 4
GROUP_LIST_TIMEOUT = 3
SPONTANEOUS_SEND_TIMEOUT = 60
DENIED_TOOL = "当前会话没有开通点歌功能，请告诉用户需要管理员开通。"
SING_USAGE = "请发送 /点歌 歌名 或 /点歌 #1。跑调清唱用 /点歌 歌名 -跑调。可以用 /歌库 查看歌曲编号。"
SING_FAILED = "❌ 点歌失败，请稍后再试。"
LIBRARY_MISS = "歌库里没有匹配的成品。可以用 /歌库 查看歌曲编号。"
SELECTION_UNAVAILABLE = "当前无法按所选设置点歌，请使用默认设置重试。"


def command_arg(event, name):
    text = (getattr(event, "message_str", "") or "").strip().lstrip("/／").strip()
    return text[len(name) :].strip() if text.startswith(name) else text


def _detune_argument(song, settings):
    marker = _DETUNE_ARGUMENT.search(song)
    if not marker:
        return song, None
    query, value = song[: marker.start()].strip(), song[marker.end() :].strip()
    if not query:
        raise SettingsError(SING_USAGE)
    if not value:
        return query, settings.detune_cents
    limit = settings.detune_limit_cents
    if not re.fullmatch(r"[0-9]{1,3}", value) or not 1 <= int(value) <= limit:
        raise SettingsError(
            f"跑调幅度须为 1～{limit} 的整数（音分），例如 /点歌 歌名 -跑调{settings.detune_cents}。"
        )
    return query, int(value)


def _library_matches(songs, argument, *, include_voice, scope):
    search_options = {
        "include_voice": include_voice,
        "recordings_only": True,
        "scope": scope,
    }
    parts = argument.rsplit(maxsplit=1)
    if parts and parts[-1].isdecimal():
        keyword = parts[0] if len(parts) == 2 else ""
        matches = library.search(songs, keyword, **search_options)
        if len(matches) > LIBRARY_COMMAND_PAGE_SIZE:
            try:
                page = int(parts[-1])
            except ValueError:
                page = 0
            return keyword, page, matches
    return argument, 1, library.search(songs, argument, **search_options)


def _gain(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        return max(VOLUME_MIN, min(VOLUME_MAX, int(value)))
    except (TypeError, ValueError, OverflowError):
        return None


def _audio_record(path):
    path = str(path)
    return Comp.Record(file=path, url=path)


def _record_chain(path):
    return MessageChain([_audio_record(path)])


async def _onebot_groups(client, bot_id):
    params = {"self_id": bot_id} if bot_id is not None else {}
    try:
        rows = await asyncio.wait_for(
            client.call_action("get_group_list", **params), timeout=GROUP_LIST_TIMEOUT
        )
    except Exception as exc:
        logger.debug("[点歌] 无法读取 QQ 群列表：%s", type(exc).__name__)
        return {}
    if isinstance(rows, dict) and rows.get("status", "ok") == "ok":
        rows = rows.get("data")
    if not isinstance(rows, list):
        return {}

    groups = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        group_id = str(row.get("group_id")).strip().lstrip("0")
        if not re.fullmatch(r"[0-9]{1,30}", group_id):
            continue
        name = row.get("group_name")
        if isinstance(name, str) and name.strip():
            groups[group_id] = name.strip()
        else:
            groups.setdefault(group_id, "")
    return groups


def _event_field(value, key):
    return value.get(key) if isinstance(value, Mapping) else getattr(value, key, None)


def _audio_byte_range(value, size):
    match = re.fullmatch(r"([0-9]{1,8})-([0-9]{1,8})", value)
    if match:
        start, end = map(int, match.groups())
        if 0 <= start <= end < size and end - start < library.AUDIO_CACHE_CHUNK_BYTES:
            return start, end
    raise SettingsError("请求的音频分段无效。", 416)


def _request_song_snapshot(track):
    return {
        "title": track.display_title(),
        "original_title": track.title,
        "artist": track.artist,
        "voice": track.voice,
        "scope": track.scope,
        "provider": track.provider,
        "reference": track.reference,
        "audio_revision": track.audio_revision,
        "size_bytes": track.size_bytes,
        "netease_id": track.netease_id,
        "version_name": track.version_name,
        "number": track.number,
        "version_number": track.version_number,
        "created_at": track.created_at_ns // 1_000_000,
        "parameters": track.parameters or {},
        "pitch_label": track.pitch_result.label() if track.pitch_result else "",
    }


def _history_generation_error(exc, settings):
    if isinstance(exc, SingError):
        message = str(exc)
        if message.startswith(
            ("Replicate 生成失败：", "Replicate 拒绝了输入参数：", "截取歌曲片段失败：")
        ):
            message = message.split("：", 1)[0] + "。"
        for secret in (settings.flowbee_key(), settings.token()):
            if secret:
                message = message.replace(secret, "[已隐藏]")
        return message
    return f"生成或入库失败（{type(exc).__name__}），请查看 AstrBot 日志。"


class SongPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        data_dir = Path(get_astrbot_data_path()) / "plugin_data" / PLUGIN_NAME
        self.singer = Singer(data_dir)
        self.usage = UsageLog(
            data_dir / "usage.json", legacy_full_song=config.get("full_song") is True
        )
        self.library = library.SongLibrary(data_dir / "library")
        self.request_history = RequestHistory(data_dir / "song_requests.sqlite3")
        self._spontaneous_log = data_dir / "spontaneous.sqlite3"
        self._spontaneous_task = None
        self._spontaneous_slots = asyncio.Semaphore(4)
        self._holiday_playback_lock = asyncio.Lock()
        self._tasks = set()
        self._queued = 0
        self._generating = {}
        self._playing = {}
        self._library_jobs = {}
        self._library_pending = {}
        self._catalog_revision = uuid.uuid4().hex
        self._library_lock = asyncio.Lock()
        self._library_export_lock = asyncio.Lock()
        self._title_lookup_lock = asyncio.Lock()
        self._title_lookup_retry_at = 0
        self._config_lock = asyncio.Lock()
        for path, handler, method in (
            ("state", self.page_state, "GET"),
            ("groups/names", self.page_group_names, "GET"),
            ("history/list", self.page_request_list, "GET"),
            ("history/detail", self.page_request_detail, "GET"),
            ("settings/save", self.page_save, "POST"),
            ("pitch-model", self.page_pitch_model, "GET"),
            ("pitch-model/download", self.page_pitch_model_download, "POST"),
            ("pitch-model/delete", self.page_pitch_model_delete, "POST"),
            ("voices/upload", self.page_voice_upload, "POST"),
            ("voices/upload/<model_id>", self.page_voice_upload, "POST"),
            ("library/list", self.page_library_list, "GET"),
            ("playlists/list", self.page_playlists, "GET"),
            ("playlists/change", self.page_playlist_change, "POST"),
            ("library/export", self.page_library_export, "GET"),
            ("library/import", self.page_library_import, "POST"),
            ("library/generate", self.page_library_generate, "POST"),
            ("library/regenerate", self.page_library_regenerate, "POST"),
            ("library/remark", self.page_library_remark, "POST"),
            ("library/default", self.page_library_default, "POST"),
            ("library/delete", self.page_library_delete, "POST"),
            ("library/renumber", self.page_library_renumber, "POST"),
            ("library/progress", self.page_library_progress, "GET"),
            ("library/audio", self.page_library_audio, "GET"),
            ("replicate/check", self.page_check, "POST"),
        ):
            context.register_web_api(
                f"/{PLUGIN_NAME}/{path}", self._page(handler), [method], "AI 点歌"
            )

    async def initialize(self):
        if self._spontaneous_task is None or self._spontaneous_task.done():
            first_start = self._spontaneous_task is None
            self._spontaneous_task = self._spawn(self._run_spontaneous())
            if first_start:
                await self._write_request_history(
                    self.request_history.interrupt_unfinished
                )

    # ---- shared helpers -----------------------------------------------------

    def settings(self):
        return Settings.read(self.config)

    def _session_settings(self, event):
        """Settings when this chat may use the plugin, otherwise ``None``."""
        try:
            settings = self.settings()
        except SettingsError as exc:
            logger.warning("[点歌] 配置无效，插件暂停响应：%s", exc)
            return None
        group_id = event.get_group_id()
        is_admin = self._is_admin(settings, event)
        admin_private = is_admin and not group_id
        if not (admin_private or settings.allows(group_id)):
            if settings.enabled and group_id and settings.open_library_to_all_groups:
                return replace(settings, library_only=True)
            return None
        if is_admin:
            return replace(settings, library_only=False, allow_user_mix=True)
        return settings

    @staticmethod
    def _is_admin(settings, event):
        return (
            bool(settings.admin_qq_ids)
            and event.get_platform_name() == "aiocqhttp"
            and str(event.get_sender_id()) in settings.admin_qq_ids
        )

    @staticmethod
    def _keys(event):
        return str(event.get_sender_id() or ""), str(event.get_group_id() or "")

    def _spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _write_request_history(self, write, *args, **kwargs):
        task = asyncio.create_task(asyncio.to_thread(write, *args, **kwargs))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # Let the current write settle before shutdown marks pending requests.
            await asyncio.gather(task, return_exceptions=True)
            raise
        except (OSError, sqlite3.Error) as exc:
            logger.warning("[点歌] 无法保存点歌记录：%s", type(exc).__name__)

    async def _update_song_request(self, request_id, **changes):
        if request_id is not None:
            await self._write_request_history(
                self.request_history.update, request_id, **changes
            )

    async def _start_song_request(self, event, song, *, command_request):
        requested_at = now_ms()
        user_id, group_id = self._keys(event)
        platform = event.get_platform_name()
        message = getattr(event, "message_obj", None)
        raw = _event_field(message, "raw_message")
        sender = _event_field(raw, "sender")
        user_name = clean_text(_event_field(sender, "card"))
        if not user_name:
            with suppress(Exception):
                user_name = clean_text(event.get_sender_name())
        user_name = user_name or clean_text(_event_field(sender, "nickname"))
        group_name = clean_text(
            _event_field(_event_field(message, "group"), "group_name")
        )
        group_name = group_name or clean_text(_event_field(raw, "group_name"))
        netease_id = netease.song_id_from_url(song)
        query = f"https://music.163.com/song?id={netease_id}" if netease_id else song
        request_id = await self._write_request_history(
            self.request_history.begin,
            requested_at=requested_at,
            source="command" if command_request else "tool",
            platform=platform,
            user_id=user_id,
            user_name=user_name,
            group_id=group_id,
            group_name=group_name if group_id else "",
            query=clean_text(query, 256),
        )
        if request_id is not None and group_id and not group_name:
            action = getattr(getattr(event, "bot", None), "call_action", None)
            bot_id = _event_field(message, "self_id") or _event_field(raw, "self_id")
            if (
                platform == "aiocqhttp"
                and callable(action)
                and group_id.isascii()
                and group_id.isdecimal()
                and len(group_id) <= 19
            ):
                routing = {"self_id": bot_id} if bot_id else {}
                self._spawn(
                    self._fill_request_group_name(
                        request_id,
                        partial(
                            action, "get_group_info", group_id=int(group_id), **routing
                        ),
                    )
                )
            elif callable(get_group := getattr(event, "get_group", None)):
                self._spawn(self._fill_request_group_name(request_id, get_group))
        return request_id

    async def _fill_request_group_name(self, request_id, lookup):
        try:
            group = await asyncio.wait_for(lookup(), GROUP_LIST_TIMEOUT)
        except Exception as exc:
            logger.debug("[点歌] 无法读取点歌会话的群名：%s", type(exc).__name__)
            return
        if isinstance(group, Mapping) and "status" in group:
            group = group.get("data", group) if group["status"] == "ok" else None
        name = clean_text(_event_field(group, "group_name"))
        if name:
            await self._update_song_request(request_id, group_name=name)

    async def _skip_song_request(self, request_id, reply):
        await self._update_song_request(request_id, status="skipped", message=reply)
        return reply

    async def _request_song(
        self, event, settings, song, voice_name="", mix=None, *, command_request=False
    ):
        request_id = await self._start_song_request(
            event, song, command_request=command_request
        )
        try:
            return await self._resolve_song_request(
                event,
                settings,
                song,
                voice_name,
                mix,
                request_id,
                command_request=command_request,
            )
        except Exception as exc:
            await self._update_song_request(
                request_id,
                status="failed",
                level="error",
                message=f"处理点歌请求失败（{type(exc).__name__}）。",
            )
            raise

    async def _resolve_song_request(
        self, event, settings, song, voice_name, mix, request_id, *, command_request
    ):
        detune_cents = None
        if command_request:
            try:
                song, detune_cents = _detune_argument(song, settings)
            except SettingsError as exc:
                return await self._skip_song_request(request_id, str(exc))
            if detune_cents and settings.library_only:
                return await self._skip_song_request(
                    request_id, "跑调清唱需要在线生成，当前仅允许播放歌库。"
                )
        reference = library.is_reference(song)
        mix = mix if settings.allow_user_mix and mix else {}
        mix_key = ""
        if mix:
            if reference or settings.library_only:
                return await self._skip_song_request(
                    request_id, "歌库音频按成品播放，去掉伴奏或和声参数即可点播。"
                )
            instrumental = mix.get("instrumental_volume", settings.instrumental_volume)
            backup = mix.get("backup_vocals_volume", settings.backup_vocals_volume)
            mix_key = f"{instrumental},{backup}"
        if voice_name or settings.generation_provider == "replicate":
            voice = settings.resolve_voice(voice_name)
            aliases = (voice.name, voice.label) if voice else ()
        else:
            aliases = (settings.flowbee_voice,)
        match_options = {
            "voices": (voice_name, *aliases) if voice_name else (),
            "default_voices": aliases if not voice_name else (),
            "mix_key": mix_key,
            "recordings_only": command_request,
        }
        source = None
        source_checked = False
        while True:
            async with self._library_lock:
                songs = await self.library.songs()
                matches = library.matches(songs, song, **match_options)
                if not matches and source is not None:
                    matches = library.matches(
                        songs, song, source_song=source, **match_options
                    )
                    if matches:
                        try:
                            await asyncio.to_thread(
                                self.library.cache_aliases,
                                {track.recording_key for track in matches},
                                (source.title, *source.aliases),
                            )
                        except sqlite3.Error as exc:
                            logger.warning("[点歌] 无法保存歌曲译名：%s", exc)
                if command_request and not matches and not reference:
                    first_word, *extra = song.split(maxsplit=1)
                    if extra and library.is_reference(first_word):
                        return await self._skip_song_request(request_id, SING_USAGE)
                    if _EFFECT_ARGUMENT.search(song):
                        return await self._skip_song_request(
                            request_id, f"指令点歌使用已保存的演唱设置。{SING_USAGE}"
                        )
                if (
                    matches
                    or source_checked
                    or reference
                    or len(song) > 80
                    or netease.song_id_from_url(song)
                    or not any(
                        item.netease_id or (item.artist and not item.title_from_query)
                        for item in songs
                    )
                ):
                    return await self._serve_song_request(
                        event,
                        settings,
                        song,
                        voice_name,
                        mix,
                        mix_key,
                        songs,
                        matches,
                        request_id,
                        command_request=command_request,
                        source_song=source,
                        detune_cents=detune_cents,
                    )
            # Keep playback and library edits available during the online lookup.
            source = await self._lookup_recording(song)
            source_checked = True

    async def _lookup_recording(self, query):
        try:
            songs = await asyncio.wait_for(
                netease.search(await self.singer.session(), query, 8),
                LIBRARY_SEARCH_TIMEOUT,
            )
        except (MusicError, asyncio.TimeoutError):
            return None
        return next(iter(netease.rank(query, songs)), None)

    async def _serve_song_request(
        self,
        event,
        settings,
        song,
        voice_name,
        mix,
        mix_key,
        songs,
        matches,
        request_id,
        *,
        command_request,
        source_song,
        detune_cents=None,
    ):
        reference = library.is_reference(song)
        include_voice = not (event.get_group_id() or command_request)
        if len(matches) > 1:
            if not command_request:
                return await self._skip_song_request(
                    request_id,
                    "歌库匹配到多个结果，请调用 confirm_song 获取候选，再用对应的 reference 点播。",
                )
            listed = "\n".join(
                f"{item.command_reference} {item.label(include_voice=include_voice)}"
                for item in matches[:5]
            )
            suffix = f" -跑调{detune_cents}" if detune_cents else ""
            return await self._skip_song_request(
                request_id,
                f"歌库匹配到多首歌曲，可用 /点歌 #编号{suffix} 选择一首。\n{listed}",
            )
        track = matches[0] if matches else None
        if detune_cents:
            # Use the recording as a source only. Never transpose a stored mix,
            # fall back to normal playback or promote a clip during this request.
            if reference and not track:
                return await self._skip_song_request(request_id, LIBRARY_MISS)
            if track and track.netease_id:
                song = f"https://music.163.com/song?id={track.netease_id}"
            elif track:
                song = f"{track.title} {track.artist}".strip()
            settings = replace(
                settings,
                instrumental_volume=VOLUME_MIN,
                backup_vocals_volume=VOLUME_MIN,
            )
            return await self._submit(
                event,
                settings,
                song,
                "",
                {},
                f"detune:{detune_cents}",
                None,
                request_id,
                command_request=True,
                include_voice=include_voice,
                detune_cents=detune_cents,
            )
        by_number = track is not None and track.command_reference == song
        if (
            track
            and reference
            and not by_number
            and track.scope == "clip"
            and not track.is_default
            and not track.managed
        ):
            track = next(
                (
                    item
                    for item in songs
                    if item.full_song and library.same_version(item, track)
                ),
                track,
            )
        if track and reference and track.mix_key and settings.allow_user_mix:
            mix = track.mix()
            mix_key = track.mix_key if mix else ""
        if track and (
            by_number
            or track.full_song
            or track.is_default
            or track.managed
            or settings.library_only
            or not settings.full_song
            or settings.manual_full_upgrade
            or self._library_full_job_running(track.recording_key)
            or track.scope == "unknown"
            or (track.mix_key and not mix)
        ):
            if (
                track.full_song
                and track.origin == "online"
                and any(
                    item.generated_clip and library.same_version(item, track)
                    for item in songs
                )
            ):
                self._spawn(self._cleanup_clips(track))
            return self._play_stored(event, settings, track, include_voice, request_id)
        if (reference and not track) or settings.library_only:
            return await self._skip_song_request(request_id, LIBRARY_MISS)
        if not track and settings.full_song and songs:
            recordings = {
                item.recording_key
                for item in library.matches(
                    songs, song, recordings_only=True, source_song=source_song
                )
            }
            recordings.difference_update(
                item.recording_key for item in songs if item.full_song
            )
            if any(
                item.scope == "clip"
                and item.recording_key in recordings
                and (
                    settings.manual_full_upgrade
                    or self._library_full_job_running(item.recording_key)
                )
                for item in songs
            ):
                settings = replace(settings, full_song=False)
        return await self._submit(
            event,
            settings,
            song,
            voice_name,
            mix,
            mix_key,
            track,
            request_id,
            command_request=command_request,
            include_voice=include_voice,
        )

    async def _submit(
        self,
        event,
        settings,
        song,
        voice_name,
        mix,
        mix_key,
        clip,
        request_id,
        *,
        command_request,
        include_voice,
        detune_cents=None,
    ):
        """Reserve quota and start an online job while holding the library lock."""
        is_admin = self._is_admin(settings, event)
        try:
            voice = settings.singing_voice(voice_name)
        except SettingsError as exc:
            reply = SELECTION_UNAVAILABLE if event.get_group_id() else str(exc)
            return await self._skip_song_request(request_id, reply)
        if not voice_name and clip:
            if settings.generation_provider == "replicate":
                voice = settings.find_voice(clip.voice) or voice
            elif clip.provider == "flowbee":
                saved_voice = settings.find_flowbee_voice(clip.voice)
                if saved_voice is not None and not saved_voice["enabled"]:
                    return self._play_stored(
                        event,
                        settings,
                        clip,
                        include_voice,
                        request_id,
                        reason="原音色已停用，播放已入库的片段。",
                    )
                voice = clip.voice
        if not settings.generation_key():
            refusal = f"管理员还没有配置 {settings.generation_key_label}。"
        elif voice is None and voice_name:
            names = "、".join(v.name for v in settings.voice_list()) or "无"
            refusal = (
                SELECTION_UNAVAILABLE
                if event.get_group_id()
                else f"没有名为「{voice_name}」的音色。可用在线音色：{names}"
            )
        elif voice is None:
            refusal = (
                "音色库还是空的，请管理员先在配置页添加音色。"
                if include_voice
                else "在线翻唱尚未配置完成，请联系管理员。"
            )
        elif len(song) > 80 and not clip:
            refusal = "歌名太长了，请只写歌名和歌手。"
        elif (
            not is_admin
            and self.singer.active + self._queued >= settings.max_concurrent
        ):
            refusal = "正在生成的歌曲太多了，请稍后再点。"
        else:
            refusal = ""
        if refusal:
            if clip:
                return self._play_stored(
                    event, settings, clip, include_voice, request_id, reason=refusal
                )
            return await self._skip_song_request(request_id, refusal)

        notice, ticket = "", None
        if not is_admin:
            user, group = self._keys(event)
            notice, ticket = await self.usage.reserve(
                settings, user, group, allow_clip=clip is None
            )
            if ticket is None:
                if clip:
                    return self._play_stored(
                        event, settings, clip, include_voice, request_id, reason=notice
                    )
                return await self._skip_song_request(request_id, notice)
            settings = replace(settings, full_song=ticket.full_song)

        query = song
        alias = song
        if clip:
            if clip.netease_id:
                query = f"https://music.163.com/song?id={clip.netease_id}"
            elif not clip.title_from_query or library.is_reference(song):
                query = f"{clip.title} {clip.artist}".strip()
            elif clip.remark and library.text_key(song) != clip.query:
                query = clip.query or clip.title
            if library.is_reference(song) or clip.remark:
                alias = clip.query or query
        voice_label = (
            voice if settings.generation_provider == "flowbee" else voice.label
        )
        key = (
            library.text_key(query),
            library.text_key(voice_label),
            mix_key,
            settings.full_song,
        )
        if key in self._generating:
            await self.usage.release(ticket)
            pending = (
                "这首歌的跑调清唱正在生成，请稍后再试。"
                if detune_cents
                else "这首歌正在生成，完成后可以从歌库点播。"
            )
            if clip:
                return self._play_stored(
                    event, settings, clip, include_voice, request_id, reason=pending
                )
            return await self._skip_song_request(request_id, pending)

        generation = {
            "provider": settings.generation_provider,
            "voice": voice_label or "FlowBee 默认音色",
            "parameters": library.version_parameters(settings, mix),
            "timeout_seconds": settings.prediction_timeout_seconds,
        }
        if detune_cents:
            generation["detune_cents"] = detune_cents
        try:
            await self._update_song_request(
                request_id,
                status="queued",
                generation=generation,
                message=(
                    f"{notice} 本次生成片段，已加入生成队列。"
                    if notice
                    else "已加入生成队列。"
                ),
            )
        except asyncio.CancelledError:
            await self.usage.release(ticket)
            raise
        self._queued += 1
        self._generating[key] = (ticket, clip.recording_key if clip else "")
        self._spawn(
            self._generate(
                event,
                settings,
                query,
                voice,
                mix,
                ticket,
                include_voice,
                request_id=request_id,
                generation=generation,
                detune_cents=detune_cents,
                key=key,
                alias=alias,
                mix_key=mix_key,
                clip=clip,
                created_at_ns=time_ns(),
            )
        )
        if command_request:
            platform = GENERATION_PROVIDERS[settings.generation_provider]
            pending = settings.sing_pending_reply.format(platform=platform)
            if detune_cents:
                pending += f"\n跑调清唱 · 逐音随机 ±{detune_cents} 音分，仅本次发送。"
        else:
            pending = "已开始生成，完成后音频会自动发送到当前会话，请告诉用户稍等。"
        return f"{notice}\n本次生成片段。\n{pending}" if notice else pending

    def _schedule_playback(self, event, track, request_id, *, before="", reason=""):
        async def send():
            await self._update_song_request(
                request_id,
                status="fallback" if before else "stored",
                song=_request_song_snapshot(track),
                delivery="pending",
                message=reason
                or (
                    "整首生成未完成，使用已入库的片段。" if before else "命中歌库版本。"
                ),
            )
            if before:
                await self._send_text(event, before)
            await self._send_requested_audio(event, track.path, request_id)

        return self._spawn_playback(track, send())

    def _spawn_playback(self, track, coroutine):
        task = self._spawn(coroutine)
        self._playing[task] = track.id
        task.add_done_callback(self._playing.pop)
        return task

    def _play_stored(
        self, event, settings, track, include_voice, request_id, *, reason=""
    ):
        self._schedule_playback(event, track, request_id, reason=reason)
        return settings.sing_stored_reply.format(
            track=track.label(include_voice=include_voice),
            title=track.display_title(include_voice=include_voice),
            artist=track.artist,
        )

    async def _generate(
        self,
        event,
        settings,
        query,
        voice,
        mix,
        ticket,
        include_voice,
        *,
        request_id,
        generation,
        detune_cents,
        key,
        alias,
        mix_key,
        clip,
        created_at_ns,
    ):
        waiting_to_start = True
        error = ""
        failure_log = ""
        generation["started_at"] = now_ms()
        started_at = monotonic()
        try:
            await self._update_song_request(
                request_id,
                status="generating",
                generation=generation,
                message=f"开始使用 {GENERATION_PROVIDERS[settings.generation_provider]} 生成。",
            )
            self._queued -= 1
            waiting_to_start = False
            with capture_generation(partial(self._update_song_request, request_id)):
                special = {"detune_cents": detune_cents} if detune_cents else {}
                cover = await self.singer.sing(
                    settings,
                    query,
                    voice,
                    mix,
                    skip_concurrency_limit=ticket is None,
                    **special,
                )
            if detune_cents:
                # This task owns the temporary file through delivery. Clean it
                # up even on cancellation or a failure while recording usage.
                def remove_audio(_task):
                    with suppress(OSError):
                        cover.path.unlink(missing_ok=True)

                asyncio.current_task().add_done_callback(remove_audio)
            elapsed_seconds = monotonic() - started_at
            generation.update(
                finished_at=now_ms(), elapsed_seconds=round(elapsed_seconds, 3)
            )
            if clip and cover.title_from_query and not clip.title_from_query:
                cover = replace(
                    cover,
                    title=clip.title,
                    artist=clip.artist or cover.artist,
                    title_from_query=False,
                )
            stored = None
            if not detune_cents:
                entry = self.library.online_song(
                    cover,
                    alias,
                    voice,
                    mix_key,
                    settings,
                    mix,
                    created_at_ns=created_at_ns,
                )
                await self._update_song_request(
                    request_id, message="正在将生成的音频保存到歌库。"
                )
                stored = await self._save_cover(entry, cover.path, clip)
            await self.usage.commit(ticket)
        except SingError as exc:
            failure_log = _history_generation_error(exc, settings)
            if not include_voice:
                logger.warning("[点歌] 生成失败：%s", exc)
                error = SING_FAILED
            else:
                error = f"❌ 点歌失败：{exc}"
        except Exception as exc:
            failure_log = _history_generation_error(exc, settings)
            logger.warning("[点歌] 生成失败：%s", type(exc).__name__, exc_info=True)
            error = SING_FAILED
        finally:
            if waiting_to_start:
                self._queued -= 1
            await self.usage.release(ticket)
            self._generating.pop(key, None)
        if error:
            if "finished_at" not in generation:
                generation.update(
                    finished_at=now_ms(),
                    elapsed_seconds=round(monotonic() - started_at, 3),
                )
            await self._update_song_request(
                request_id,
                status="failed",
                generation=generation,
                message=failure_log,
                level="error",
            )
            playback = None
            async with self._library_lock:
                if clip:
                    try:
                        clip = await self.library.get(clip.reference)
                    except SettingsError:
                        clip = None
                if clip:
                    before = f"{error}\n先播放已保存的片段。"
                    if clip.remark:
                        before += f"\n{clip.label(include_voice=include_voice)}"
                    playback = self._schedule_playback(
                        event, clip, request_id, before=before
                    )
            if playback:
                await playback
            else:
                await self._send_text(event, error)
            return
        generation.update(
            audio_seconds=cover.seconds,
            source_preview=cover.preview_only,
            pitch_label=cover.pitch_result.label() if cover.pitch_result else "",
        )
        snapshot = (
            _request_song_snapshot(stored)
            if stored
            else {
                "title": cover.title,
                "original_title": cover.title,
                "artist": cover.artist,
                "voice": cover.voice,
                "netease_id": cover.netease_id,
                "scope": "full" if settings.full_song else "clip",
                "reference": "",
            }
        )
        await self._update_song_request(
            request_id,
            status="generated",
            song=snapshot,
            generation=generation,
            delivery="pending",
            message="跑调清唱生成成功，仅本次发送。"
            if detune_cents
            else "生成成功，音频已入库。",
        )
        remark = stored.remark if stored else ""
        title = remark or cover.title
        track = f"《{title}》"
        if event.get_group_id() and cover.title_from_query and not remark:
            title = track = "点播歌曲"
        if cover.artist:
            track += f" — {cover.artist}"
        if not settings.full_song:
            track += " · 片段"
        if detune_cents:
            track += f" · 跑调清唱 ±{detune_cents} 音分"
        if include_voice:
            track += f"\n音色：{cover.voice}"
        message = settings.sing_ready_reply.format(
            track=track, title=title, artist=cover.artist
        )
        message += f"\n生成用时：{elapsed_seconds:.1f} 秒"
        if cover.pitch_result:
            message += f"\n{cover.pitch_result.label()}"
        if cover.preview_only:
            message += "\n（该歌曲需要 VIP，只用了试听片段）"
        logger.info(
            "[点歌] %s 生成完成，曲目 %s，用时 %.1f 秒",
            GENERATION_PROVIDERS[settings.generation_provider],
            stored.reference if stored else "跑调清唱（不入库）",
            elapsed_seconds,
        )
        await self._send_text(event, message)
        await self._send_requested_audio(event, cover.path, request_id)
        if stored and stored.full_song:
            await self._cleanup_clips(stored)

    async def _save_cover(self, entry, path, clip):
        async with self._library_lock:
            songs = await self.library.songs()
            if clip:
                clip = next((song for song in songs if song.id == clip.id), None)
            for song in songs:
                if library.same_version(song, entry) and (
                    song.full_song or not entry.full_song and song.generated_clip
                ):
                    stored = song
                    break
            else:
                if (
                    clip
                    and not clip.netease_id
                    and entry.netease_id
                    and library.same_version(clip, entry)
                ):
                    entry = replace(entry, number=clip.number)
                stored = await self.library.save_generated(entry, path)
                self._catalog_revision = uuid.uuid4().hex
            if clip and not stored.remark:
                # An upgrade can add a source ID to a clip that only had metadata.
                for song in songs:
                    if (
                        song.id == clip.id
                        and song.remark
                        and library.same_version(song, stored)
                    ):
                        remark = await asyncio.to_thread(
                            self.library.set_remark, stored, song.remark
                        )
                        stored = replace(stored, remark=remark)
                        self._catalog_revision = uuid.uuid4().hex
                        break
            return stored

    async def _cleanup_clips(self, whole):
        while True:
            async with self._library_lock:
                songs = await self.library.songs()
                current = next((song for song in songs if song.id == whole.id), None)
                if not current or not current.full_song or current.managed:
                    return
                playing = []
                for clip in songs:
                    if (
                        clip.is_default
                        or not clip.generated_clip
                        or not library.same_version(clip, current)
                    ):
                        continue
                    if clip.reference in self._library_pending:
                        continue
                    readers = [
                        task
                        for task, track_id in self._playing.items()
                        if track_id == clip.id
                    ]
                    if readers:
                        playing.extend(readers)
                        continue
                    try:
                        await asyncio.to_thread(self.library.delete, clip)
                    except (OSError, SettingsError) as exc:
                        logger.warning(
                            "[点歌] 无法清理已升级的片段 %s：%s", clip.reference, exc
                        )
                    else:
                        self._catalog_revision = uuid.uuid4().hex
                if not playing:
                    return
            await asyncio.gather(*playing, return_exceptions=True)

    async def _send_text(self, event, text):
        try:
            await event.send(MessageChain([Comp.Plain(text)]))
        except Exception as exc:
            logger.warning("[点歌] 文字发送失败：%s", type(exc).__name__)

    async def _send_requested_audio(self, event, path, request_id):
        error = await self._send_audio(event, path)
        await self._update_song_request(
            request_id,
            delivery="failed" if error else "sent",
            message=error or "音频已发到点歌会话。",
            level="error" if error else "info",
        )

    async def _send_audio(self, event, path):
        try:
            await event.send(_record_chain(path))
        except Exception as exc:
            result = getattr(exc, "result", None)
            result = result if isinstance(result, dict) else {}
            retcode = result.get("retcode")
            wording = result.get("wording") or result.get("message") or ""
            if (
                not isinstance(wording, str)
                or len(wording) > 200
                or "base64" in wording.casefold()
            ):
                wording = ""
            logger.warning(
                "[点歌] 语音发送失败 %s retcode=%s %s",
                type(exc).__name__,
                retcode if type(retcode) is int else "-",
                " ".join(wording.split()),
            )
            await self._send_text(
                event, "⚠️ 语音发送失败，可在 AstrBot 日志查看协议端返回信息。"
            )
            if type(retcode) is int:
                return f"语音发送失败（协议返回码 {retcode}）。"
            return "语音发送失败，请查看 AstrBot 日志。"

    async def _run_spontaneous(self):
        while True:
            results = await asyncio.gather(
                self._schedule_spontaneous(),
                self._schedule_holiday(),
                return_exceptions=True,
            )
            for label, result in zip(("随心唱", "节日歌曲"), results):
                if isinstance(result, Exception):
                    logger.warning("[%s] 调度失败：%s", label, type(result).__name__)
            await asyncio.sleep(60 - spontaneous.beijing_now().timestamp() % 60)

    async def _schedule_spontaneous(self):
        slot = spontaneous.beijing_now().replace(second=0, microsecond=0)
        settings = self.settings()
        targets = spontaneous.due_targets(settings, slot)
        if not targets:
            return

        for platform in self.context.platform_manager.get_insts():
            meta = platform.meta()
            if meta.name == "aiocqhttp":
                break
        else:
            return

        async with self._library_lock:
            eligible = spontaneous.song_filter(settings)
            stored = await self.library.songs()
            songs = library.primary_versions(
                [song for song in stored if eligible(song)]
            )
            if not songs:
                return
            for target in targets:
                track = choice(songs)
                self._spawn_playback(
                    track, self._send_spontaneous(meta.id, target, track, slot)
                )

    def _current_spontaneous_limit(self, slot, target, track):
        if spontaneous.beijing_now().replace(second=0, microsecond=0) != slot:
            return 0
        settings = self.settings()
        if target not in spontaneous.due_targets(settings, slot):
            return 0
        eligible = spontaneous.song_filter(settings)
        return settings.spontaneous_daily_limit if eligible(track) else 0

    async def _send_spontaneous(self, platform_id, target, track, slot):
        async with self._spontaneous_slots:
            try:
                limit = self._current_spontaneous_limit(slot, target, track)
                if not limit or not await asyncio.to_thread(
                    spontaneous.claim_slot, self._spontaneous_log, slot, target, limit
                ):
                    return
                # The owner can change the recipients or eligible songs during the claim.
                if not self._current_spontaneous_limit(slot, target, track):
                    return
                sent = await asyncio.wait_for(
                    self.context.send_message(
                        f"{platform_id}:{target}", _record_chain(track.path)
                    ),
                    timeout=SPONTANEOUS_SEND_TIMEOUT,
                )
                if not sent:
                    logger.warning("[随心唱] QQ 适配器不可用，语音未发送。")
            except Exception as exc:
                logger.warning("[随心唱] 语音发送失败：%s", type(exc).__name__)

    async def _onebot_group_lists(self):
        clients = []
        for platform in self.context.platform_manager.get_insts():
            if platform.meta().name != "aiocqhttp":
                continue
            client = platform.get_client()
            # Reverse WebSocket clients may serve several bot accounts.
            connections = getattr(client, "_wsr_api_clients", None)
            bot_ids = tuple(connections) if isinstance(connections, dict) else (None,)
            clients.extend((client, bot_id) for bot_id in bot_ids)
        group_lists = await asyncio.gather(
            *(_onebot_groups(client, bot_id) for client, bot_id in clients)
        )
        return zip(clients, group_lists)

    async def _schedule_holiday(self):
        slot = spontaneous.beijing_now().replace(second=0, microsecond=0)
        settings = self.settings()
        references = spontaneous.holiday_references(settings, slot)
        if not references or (
            settings.holiday_group_mode == "whitelist"
            and not settings.holiday_group_whitelist
        ):
            return
        eligible = spontaneous.holiday_group_filter(settings)
        routes = {}
        for route, groups in await self._onebot_group_lists():
            for group_id in groups:
                if eligible(group_id):
                    routes.setdefault(group_id, route)
        if not routes:
            return

        async with self._library_lock:
            tracks = {track.reference: track for track in await self.library.songs()}
            for reference in references:
                track = tracks.get(reference)
                if track is None:
                    logger.warning("[节日歌曲] 歌库版本 %s 已不可用。", reference)
                    continue
                self._spawn_playback(
                    track, self._send_holiday_song(track, slot, routes)
                )

    async def _send_holiday_song(self, track, slot, routes):
        # Encode one version at a time and share the recording across its groups.
        async with self._holiday_playback_lock:
            try:
                settings = self.settings()
                if track.reference not in spontaneous.holiday_references(
                    settings, slot
                ):
                    return
                eligible = spontaneous.holiday_group_filter(settings)
                targets = [group_id for group_id in routes if eligible(group_id)]
                if not targets:
                    return
                audio = await asyncio.wait_for(
                    _audio_record(track.path).convert_to_base64(),
                    timeout=SPONTANEOUS_SEND_TIMEOUT,
                )
                message = [{"type": "record", "data": {"file": f"base64://{audio}"}}]
                slots = asyncio.Semaphore(4)
                await asyncio.gather(
                    *(
                        self._send_holiday_group(
                            slot,
                            track.reference,
                            group_id,
                            routes[group_id],
                            message,
                            slots,
                        )
                        for group_id in targets
                    )
                )
            except Exception as exc:
                logger.warning("[节日歌曲] 音频发送失败：%s", type(exc).__name__)

    def _holiday_allows(self, slot, reference, group_id):
        settings = self.settings()
        return reference in spontaneous.holiday_references(
            settings, slot
        ) and spontaneous.holiday_group_filter(settings)(group_id)

    async def _send_holiday_group(
        self, slot, reference, group_id, route, message, slots
    ):
        async with slots:
            try:
                if not self._holiday_allows(slot, reference, group_id):
                    return
                if not await asyncio.to_thread(
                    spontaneous.claim_slot,
                    self._spontaneous_log,
                    slot,
                    f"holiday:{group_id}:{reference}",
                ):
                    return
                if not self._holiday_allows(slot, reference, group_id):
                    return
                # Use the same bot account that reported membership in this group.
                client, bot_id = route
                params = {"self_id": bot_id} if bot_id is not None else {}
                result = await asyncio.wait_for(
                    client.call_action(
                        "send_group_msg",
                        group_id=int(group_id),
                        message=message,
                        **params,
                    ),
                    timeout=SPONTANEOUS_SEND_TIMEOUT,
                )
                if isinstance(result, dict) and result.get("status") == "failed":
                    logger.warning("[节日歌曲] QQ 群 %s 的语音发送失败。", group_id)
            except Exception as exc:
                logger.warning(
                    "[节日歌曲] QQ 群 %s 的语音发送失败：%s",
                    group_id,
                    type(exc).__name__,
                )

    async def _library_songs_with_titles(self):
        async with self._title_lookup_lock:
            songs = await self.library.songs()
            missing = sorted(
                {
                    song.netease_id
                    for song in songs
                    if song.title_from_query and song.netease_id
                }
            )
            if not missing or monotonic() < self._title_lookup_retry_at:
                return songs
            details = await netease.details(await self.singer.session(), missing)
            try:
                if await asyncio.to_thread(self.library.cache_netease_titles, details):
                    self._catalog_revision = uuid.uuid4().hex
                    songs = await self.library.songs()
            except sqlite3.Error as exc:
                logger.warning("[点歌] 无法保存补查的歌名：%s", exc)
            if any(song.title_from_query and song.netease_id for song in songs):
                self._title_lookup_retry_at = monotonic() + LIBRARY_TITLE_RETRY_SECONDS
            return songs

    # ---- commands -----------------------------------------------------------

    @filter.command("点歌")
    async def command_sing(self, event: AstrMessageEvent):
        settings = self._session_settings(event)
        if settings is None:
            return
        song = command_arg(event, "点歌")
        if not song:
            yield event.plain_result(SING_USAGE)
            return
        reply = await self._request_song(event, settings, song, command_request=True)
        yield event.plain_result(reply)

    @filter.command("随机点歌")
    async def command_random_sing(self, event: AstrMessageEvent):
        """随机播放已入库的整首歌曲，可用「片段」抽取片段。"""
        settings = self._session_settings(event)
        if settings is None:
            return
        argument = command_arg(event, "随机点歌")
        if argument not in ("", "片段"):
            yield event.plain_result("请发送 /随机点歌 或 /随机点歌 片段。")
            return
        request_id = await self._start_song_request(
            event, f"/随机点歌 {argument}".rstrip(), command_request=True
        )
        scope = "clip" if argument else "full"
        try:
            async with self._library_lock:
                stored = await self.library.songs()
                tracks = library.primary_versions(
                    track for track in stored if track.scope == scope
                )
                reply = None
                if tracks:
                    reply = self._play_stored(
                        event, settings, choice(tracks), False, request_id
                    )
        except (OSError, sqlite3.Error) as exc:
            logger.warning("[点歌] 随机点歌读取歌库失败：%s", type(exc).__name__)
            await self._update_song_request(
                request_id, status="failed", level="error", message=SING_FAILED
            )
            yield event.plain_result(SING_FAILED)
            return
        if reply is None:
            message = (
                "歌库里没有可播放的片段。"
                if argument
                else "歌库里没有可播放的整首歌曲。可用 /随机点歌 片段 抽取片段。"
            )
            reply = await self._skip_song_request(request_id, message)
        yield event.plain_result(reply)

    @filter.command("歌库")
    async def command_library(self, event: AstrMessageEvent):
        settings = self._session_settings(event)
        if settings is None:
            return
        argument = command_arg(event, "歌库")
        parts = argument.split(maxsplit=1)
        category = ""
        if parts and parts[0] in LIBRARY_CATEGORY_SCOPES:
            category = parts[0]
            argument = parts[1] if len(parts) == 2 else ""
        scope = LIBRARY_CATEGORY_SCOPES.get(category)
        keyword, page, matches = _library_matches(
            await self._library_songs_with_titles(),
            argument,
            include_voice=not event.get_group_id(),
            scope=scope,
        )
        if not matches:
            if scope:
                message = f"{category}分类没有匹配的歌曲。"
            else:
                message = "歌库没有匹配的歌曲。" if keyword else "歌库还没有入库歌曲。"
            yield event.plain_result(message)
            return
        total = len(matches)
        pages = (total + LIBRARY_COMMAND_PAGE_SIZE - 1) // LIBRARY_COMMAND_PAGE_SIZE
        if not 1 <= page <= pages:
            yield event.plain_result(
                f"当前结果共 {total} 首，请输入 1 到 {pages} 之间的页码。"
            ).use_t2i(False)
            return
        offset = (page - 1) * LIBRARY_COMMAND_PAGE_SIZE
        caption = f"{total} 首曲目"
        if scope:
            caption = f"{category} · {caption}"
        if pages > 1:
            caption += f" · 第 {page}/{pages} 页"
        rows = [
            (
                song.command_reference,
                song.catalog_title,
                LIBRARY_SCOPE_LABELS[song.scope],
            )
            for song in matches[offset : offset + LIBRARY_COMMAND_PAGE_SIZE]
        ]
        sent_rows = 0
        if settings.library_image_enabled:
            try:
                while sent_rows < len(rows):
                    png, count = await asyncio.to_thread(
                        library_image.render_list,
                        rows,
                        sent_rows,
                        shorten_titles=settings.library_shorten_titles,
                        caption=caption if scope or pages > 1 else "",
                    )
                    await event.send(MessageChain([Comp.Image.fromBytes(png)]))
                    sent_rows += count
            except Exception as exc:
                logger.warning(
                    "[点歌] 歌库图片回复失败，改用文字：%s", type(exc).__name__
                )

        for start in range(sent_rows, len(rows), LIBRARY_PAGE_SIZE):
            text = "\n".join(
                f"{reference} {title}（{label}）" if label else f"{reference} {title}"
                for reference, title, label in rows[start : start + LIBRARY_PAGE_SIZE]
            )
            yield event.plain_result(text).use_t2i(False)
        if pages > 1:
            command = " ".join(part for part in ("/歌库", category, keyword) if part)
            navigation = [] if sent_rows else [caption]
            if page > 1:
                navigation.append(f"上一页  {command} {page - 1}")
            if page < pages:
                navigation.append(f"下一页  {command} {page + 1}")
            yield event.plain_result("\n".join(navigation)).use_t2i(False)

    # ---- LLM tools ----------------------------------------------------------

    @filter.llm_tool(name="sing_song")
    async def sing_song_tool(
        self,
        event: AstrMessageEvent,
        song: str,
        voice: str = "",
        instrumental_volume: int = None,
        backup_vocals_volume: int = None,
    ) -> str:
        """播放歌库成品或用 AI 音色在线翻唱，音频会发到当前会话。

        生成需要几十秒到几分钟，调用后告诉用户稍等即可，不要重复调用。
        如果用户说唱的不是这首，先用 confirm_song 获取候选让用户选择。
        群聊回复只介绍歌曲、原唱和点播状态。

        Args:
            song(string): 歌名或歌库备注，可带原唱名，也可传歌库编号或用户确认过的网易云链接。
            voice(string): 可选演唱配置，可在私聊调用 list_sing_voices 查询；留空使用默认值。
            instrumental_volume(number): 伴奏增益 dB，-60～12；仅当用户明确要伴奏时传 0，否则不传（纯人声）。
            backup_vocals_volume(number): 和声增益 dB，-60～12；仅当用户明确要和声时传 0。
        """
        settings = self._session_settings(event)
        if settings is None:
            return DENIED_TOOL
        song = (song or "").strip()
        if not song:
            return "缺少歌曲名。"
        voice_name = (voice or "").strip()
        mix = {
            key: value
            for key, value in (
                ("instrumental_volume", _gain(instrumental_volume)),
                ("backup_vocals_volume", _gain(backup_vocals_volume)),
            )
            if value is not None
        }
        return await self._request_song(event, settings, song, voice_name, mix)

    @filter.llm_tool(name="confirm_song")
    async def confirm_song_tool(
        self, event: AstrMessageEvent, song: str, limit: int = 3
    ) -> str:
        """搜索歌曲候选，用于用户觉得唱的不是这首、需要重新确认时（不生成音频）。

        Args:
            song(string): 用户说的歌名或歌库备注。
            limit(number): 候选数量，1～5，默认 3。
        """
        settings = self._session_settings(event)
        if settings is None:
            return DENIED_TOOL
        try:
            count = max(1, min(5, int(limit)))
        except (TypeError, ValueError, OverflowError):
            count = 3
        query = (song or "").strip()
        if not query:
            return "缺少歌曲名。"
        songs = await self.library.songs()
        include_voice = not event.get_group_id()
        stored = library.matches(songs, query) or library.search(
            songs, query, include_voice=include_voice
        )
        if stored:
            return json.dumps(
                {
                    "candidates": [
                        entry.public(include_voice=include_voice)
                        for entry in stored[:count]
                    ],
                    "next": "让用户选择后，把该条的 reference 作为 song 传给 sing_song。",
                },
                ensure_ascii=False,
            )
        if settings.library_only:
            return "歌库没有匹配的歌曲。"
        try:
            candidates = await self.singer.candidates(settings, query, count)
        except (MusicError, flowbee.FlowBeeError, SingError) as exc:
            return str(exc) if include_voice else "搜歌暂时失败，请稍后再试。"
        if not candidates:
            return "没有搜到匹配的歌曲，请换个歌名或加上歌手名。"
        return json.dumps(
            {
                "candidates": candidates,
                "next": "把候选报给用户；用户选定后，把那条的 url 作为 song 传给 sing_song。",
            },
            ensure_ascii=False,
        )

    @filter.llm_tool(name="list_stored_songs")
    async def list_stored_songs_tool(
        self, event: AstrMessageEvent, keyword: str = "", page: int = 1
    ) -> str:
        """列出可以立即播放的歌库成品，把 reference 交给 sing_song 点播。

        Args:
            keyword(string): 可选关键词，匹配歌名、备注或原唱；私聊也可按演唱配置搜索。
            page(number): 页码，从 1 开始。
        """
        if self._session_settings(event) is None:
            return DENIED_TOOL
        try:
            page = max(1, int(page))
        except (TypeError, ValueError, OverflowError):
            page = 1
        include_voice = not event.get_group_id()
        matches = library.search(
            await self._library_songs_with_titles(),
            (keyword or "").strip(),
            include_voice=include_voice,
        )
        matches.sort(key=lambda song: (song.number, song.version_number))
        start = (page - 1) * LIBRARY_PAGE_SIZE
        end = start + LIBRARY_PAGE_SIZE
        return json.dumps(
            {
                "songs": [
                    song.public(include_voice=include_voice)
                    for song in matches[start:end]
                ],
                "total": len(matches),
                "next_page": page + 1 if end < len(matches) else None,
            },
            ensure_ascii=False,
        )

    @filter.llm_tool(name="list_sing_voices")
    async def list_voices_tool(self, event: AstrMessageEvent) -> str:
        """仅在私聊列出演唱配置。群聊里请只回复「请私聊我。」。"""
        settings = self._session_settings(event)
        if settings is None:
            return DENIED_TOOL
        if event.get_group_id():
            return "请私聊我。"
        if settings.generation_provider == "flowbee":
            return json.dumps(
                {
                    "voices": [
                        {
                            "name": voice["name"],
                            "label": voice["label"] or voice["name"],
                        }
                        for voice in settings.flowbee_voice_ranges
                        if voice["enabled"]
                    ],
                    "default": settings.flowbee_voice,
                    "plaza_url": FLOWBEE_VOICE_PLAZA,
                    "next": "将所选音色的 name 作为 voice 传给 sing_song，也可使用音色广场的完整音色名。",
                },
                ensure_ascii=False,
            )
        default = settings.resolve_voice()
        return json.dumps(
            {
                "voices": [
                    {
                        "name": v.name,
                        "label": v.label,
                        "gender": GENDERS[v.gender],
                        "description": v.description,
                    }
                    for v in settings.voice_list()
                ],
                "default": default.name if default else "",
            },
            ensure_ascii=False,
        )

    # ---- Page endpoints -----------------------------------------------------

    def _page(self, handler):
        @wraps(handler)
        async def dispatch(**params):
            if not request.username:
                return error_response("请先登录 AstrBot 管理面板。", status_code=401)
            try:
                result = await handler(**params)
                return result if isinstance(result, Response) else json_response(result)
            except SettingsError as exc:
                return error_response(str(exc), status_code=exc.status_code)
            except PitchModelBusy as exc:
                return error_response(str(exc), status_code=409)
            except (
                SingError,
                ReplicateError,
                MusicError,
                media.MediaError,
                PitchError,
            ) as exc:
                return error_response(str(exc), status_code=400)
            except Exception as exc:
                logger.warning("[点歌] 页面请求失败：%s", type(exc).__name__)
                return error_response(
                    "操作未完成，请查看 AstrBot 日志。", status_code=500
                )

        return dispatch

    async def _body(self):
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            raise SettingsError("请求格式无效。")
        return payload

    def _revision(self):
        data = json.dumps(
            dict(self.config), sort_keys=True, ensure_ascii=True, default=str
        )
        return hashlib.sha256(data.encode()).hexdigest()

    async def _state(self):
        config_error = ""
        try:
            settings = self.settings()
        except SettingsError as exc:
            settings, config_error = Settings.read({}), str(exc)
        public_settings = settings.public()
        return {
            "settings": public_settings,
            "revision": self._revision(),
            "config_error": config_error,
            "version": VERSION,
            "token_env": TOKEN_ENV,
            "flowbee_key_configured": public_settings["flowbee_key_configured"],
            "pitch_offsets": PITCH_OFFSETS,
            "pitch_range": [PITCH_MIN, PITCH_MAX],
            "genders": GENDERS,
            "volume_range": [VOLUME_MIN, VOLUME_MAX],
            "voice_file_max_bytes": MAX_VOICE_FILE_BYTES,
            "runtime": {**self.singer.status, "ffmpeg": bool(media.ffmpeg_path())},
            "usage": await self.usage.summary(),
            "catalog_revision": self._catalog_revision,
        }

    async def page_state(self):
        revision = self._revision()
        if request.query.get("revision") == revision:
            result = {"revision": revision}
            if request.query.get("live") == "1":
                result.update(
                    usage=await self.usage.summary(),
                    catalog_revision=self._catalog_revision,
                )
            return result
        return await self._state()

    async def page_pitch_model(self):
        return self.singer.pitch_analyzer.model_status()

    async def page_pitch_model_download(self):
        self.singer.pitch_analyzer.start_model_download()
        return await self.page_pitch_model()

    async def page_pitch_model_delete(self):
        if (await self._body()).get("confirmed") is not True:
            raise SettingsError("请先确认删除音高分析模型缓存。")
        self.singer.pitch_analyzer.delete_model()
        return await self.page_pitch_model()

    async def page_group_names(self):
        allowed_ids = set(self.settings().allowed_group_ids)
        if not allowed_ids:
            return {"names": {}}
        names = {}
        for _, groups in await self._onebot_group_lists():
            names.update(
                {
                    key: name
                    for key, name in groups.items()
                    if key in allowed_ids and name
                }
            )
        return {"names": names}

    async def page_request_list(self):
        raw_page = request.query.get("page") or ""
        page = max(1, int(raw_page)) if re.fullmatch(r"[0-9]{1,9}", raw_page) else 1
        keyword = clean_text(request.query.get("keyword"), 120)
        return await asyncio.to_thread(self._request_history_page, page, keyword)

    def _request_history_page(self, page, keyword):
        result = self.request_history.list(page, keyword)
        revisions = {}
        for record in result["records"]:
            song = record["song"]
            reference = song.get("reference")
            if reference and reference not in revisions:
                try:
                    _, revisions[reference], _ = self.library.audio_source(reference)
                except (OSError, SettingsError):
                    revisions[reference] = None
            revision = revisions.get(reference)
            record["audio_available"] = bool(
                revision and revision == song.get("audio_revision")
            )
        return result

    async def page_request_detail(self):
        raw_id = request.query.get("id") or ""
        if re.fullmatch(r"[0-9]{1,18}", raw_id):
            record = await asyncio.to_thread(self.request_history.detail, int(raw_id))
            if record is not None:
                return record
        raise SettingsError("点歌记录不存在。", 404)

    async def page_library_list(self):
        async with self._library_lock:
            revision = self._catalog_revision
            return self._library_catalog(await self.library.songs(), revision)

    async def page_playlists(self):
        return await asyncio.to_thread(playlists, self.library, request.username)

    async def page_playlist_change(self):
        payload = await self._body()
        async with self._library_lock:
            return await asyncio.to_thread(
                playlists, self.library, request.username, payload
            )

    async def page_library_export(self):
        if self._library_export_lock.locked():
            raise SettingsError("歌库正在打包，请稍后再试。", 409)
        async with self._library_export_lock, self._library_lock:
            songs = await self.library.songs()
            if not songs:
                raise SettingsError("歌库暂无已入库的歌曲可下载。", 404)
            build = asyncio.create_task(
                asyncio.to_thread(library_export.build_archive, self.library, songs)
            )
            try:
                archive, filename, size_bytes = await asyncio.shield(build)
            except asyncio.CancelledError:
                # Keep the library lock until the worker has finished reading the audio.
                with suppress(Exception):
                    abandoned, _, _ = await build
                    abandoned.close()
                raise
            except OSError as exc:
                logger.warning("[点歌] 打包歌库失败：%s", type(exc).__name__)
                raise SettingsError(
                    "无法打包歌库，请检查磁盘空间和音频文件。", 500
                ) from exc

        return stream_response(
            library_export.archive_chunks(archive),
            content_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Content-Length": str(size_bytes),
                "Cache-Control": "no-store",
            },
        )

    def _library_catalog(self, songs, revision):
        return {
            "songs": [song.dashboard() for song in songs],
            **self._library_progress(),
            "revision": revision,
        }

    async def page_library_import(self):
        song = await self.library.import_mp3(await self._body())
        async with self._library_lock:
            self._catalog_revision = uuid.uuid4().hex
        return {"song": song.dashboard()}

    async def page_library_renumber(self):
        if (await self._body()).get("confirmed") is not True:
            raise SettingsError("请先确认整理歌库序号。")
        async with self._library_lock:
            songs, count = await asyncio.to_thread(self.library.renumber)
            numbers = {song.reference: song.number for song in songs}
            for reference, job in self._library_jobs.items():
                if reference in numbers:
                    job["number"] = numbers[reference]
                    if "song" in job:
                        job["song"]["number"] = job["number"]
            self._catalog_revision = uuid.uuid4().hex
            catalog = self._library_catalog(songs, self._catalog_revision)
            return {"count": count, **catalog}

    def _library_generation(self, payload, source):
        parameters = payload.get("parameters", {})
        if not isinstance(parameters, dict) or set(parameters).difference(
            library.VERSION_PARAMETERS
        ):
            raise SettingsError("版本生成参数无效。")
        current = self.settings()
        source_provider = source.provider if source else ""
        if source and source.origin == "online" and not source_provider:
            source_provider = current.generation_provider
        inherited = {}
        if source:
            inherited = {"auto_pitch": False}
            if not source.full_song:
                inherited["auto_clip_start"] = False
            inherited.update(
                source.parameters or {"full_song": source.full_song, **source.mix()}
            )
        changes = validate_patch(
            {
                **parameters,
                "generation_provider": payload.get(
                    "provider", source_provider or "flowbee"
                ),
            }
        )
        if "pitch" in changes:
            changes.setdefault("pitch_mode", "no-change")
        settings = replace(current, **{**inherited, **changes})
        provider = settings.generation_provider
        same_provider = source and (source_provider or "flowbee") == provider
        requested = payload.get("voice")
        if "voice" in payload and not isinstance(requested, str):
            raise SettingsError("音色名必须是文本。")
        if provider == "flowbee":
            if (
                same_provider
                and requested is None
                and (
                    source.voice
                    or source.parameters is not None
                    or source.origin == "online"
                )
            ):
                return settings, source.voice, None
            return settings, settings.singing_voice(requested or ""), None
        if same_provider and requested is None and source.replicate_voice:
            return settings, source.voice, source.replicate_voice
        if same_provider and requested is None:
            requested = source.voice
        if requested and requested.strip():
            voice = settings.find_voice(requested, include_disabled=True)
        else:
            voice = settings.resolve_voice()
        if voice is None:
            raise SettingsError("请在「调整参数」中选择一个已保存的 Replicate 音色。")
        return settings, voice.label, library.snapshot_voice(voice)

    async def page_library_generate(self):
        payload = await self._body()
        full_candidate = payload.get("full_candidate", False)
        if type(full_candidate) is not bool:
            raise SettingsError("候选生成选项无效。")
        async with self._library_lock:
            songs = await self.library.songs()
            source = None
            if "reference" in payload:
                source = next(
                    (song for song in songs if song.reference == payload["reference"]),
                    None,
                )
                if source is None:
                    raise SettingsError("歌库曲目不存在。", 404)
                payload = {
                    **payload,
                    "title": source.title,
                    "artist": source.artist,
                    "netease_id": source.netease_id,
                }
            if full_candidate:
                if source is None or source.scope != "clip":
                    raise SettingsError("请选择一首已入库片段。")
                if any(
                    item.full_song and item.recording_key == source.recording_key
                    for item in songs
                ):
                    raise SettingsError("这首歌已有全曲，请刷新候选列表。", 409)
                if self._full_job_running(source):
                    raise SettingsError("这首歌的全曲正在生成。", 409)
            settings, voice_name, replicate_voice = self._library_generation(
                payload, source
            )
            if full_candidate:
                settings = replace(settings, full_song=True)
            song = self.library.new_song(
                {**payload, "voice": voice_name},
                full_song=settings.full_song,
                origin="preload",
                provider=settings.generation_provider,
                parameters=library.version_parameters(settings),
                replicate_voice=replicate_voice,
                source=source,
            )
            signature = song.version_signature
            if any(
                item.managed and item.version_signature == signature for item in songs
            ):
                raise SettingsError("同一组参数已经入库，可直接重新生成该版本。", 409)
            return self._start_library_job(song, settings)

    async def page_library_regenerate(self):
        payload = await self._body()
        async with self._library_lock:
            previous = await self.library.get(payload.get("reference"))
            settings, voice_name, replicate_voice = self._library_generation(
                payload, previous
            )
            song = previous
            if previous.origin == "online" or any(
                key in payload
                for key in ("parameters", "voice", "provider", "version_name")
            ):
                song = previous.with_generation(
                    settings,
                    voice_name,
                    replicate_voice,
                    payload.get("version_name", previous.version_name),
                )
            return self._start_library_job(song, settings, previous=previous)

    async def page_library_remark(self):
        payload = await self._body()
        async with self._library_lock:
            song = await self.library.get(payload.get("reference"))
            remark = await asyncio.to_thread(
                self.library.set_remark, song, payload.get("remark")
            )
            self._catalog_revision = uuid.uuid4().hex
        return {"recording": song.recording_key, "remark": remark}

    async def page_library_default(self):
        payload = await self._body()
        enabled = payload.get("enabled", True)
        if type(enabled) is not bool:
            raise SettingsError("默认版本状态必须为开关值。")
        async with self._library_lock:
            song = await self.library.get(payload.get("reference"))
            await asyncio.to_thread(self.library.set_default, song, enabled)
            self._catalog_revision = uuid.uuid4().hex
        return {"reference": song.reference, "is_default": enabled}

    async def page_library_audio(self):
        reference = request.query.get("reference")
        requested_revision = request.query.get("revision")
        requested_range = request.query.get("range")
        byte_range = None
        headers = None
        async with self._library_lock:
            path, revision, size = await asyncio.to_thread(
                self.library.audio_source, reference
            )
            if requested_range is not None and not requested_revision:
                raise SettingsError("读取音频分段需要指定版本。")
            if requested_revision is not None:
                if requested_revision != revision:
                    raise SettingsError("歌库音频已更新，请重新试听或预载。", 409)
                if request.query.get("info") == "1":
                    return json_response(
                        {
                            "size_bytes": size,
                            "chunk_bytes": library.AUDIO_CACHE_CHUNK_BYTES,
                        },
                        headers={"Cache-Control": "no-store"},
                    )
                validator = revision
                headers = {
                    "Cache-Control": "private, no-cache",
                    "Vary": "Authorization, Cookie, Accept-Encoding",
                }
                if requested_range is not None:
                    byte_range = _audio_byte_range(requested_range, size)
                    validator = f"{revision}:{requested_range}"
                    headers["Cache-Control"] = "private, max-age=2592000, immutable"
                    # The bridge authenticates with a bearer token. Unrelated dashboard
                    # cookies may rotate on reload without changing that identity.
                    authorization = request.headers.get("Authorization", "")
                    if authorization.lower().startswith("bearer "):
                        headers["Vary"] = "Authorization, Accept-Encoding"
                etag = f'W/"{validator}"'
                headers["ETag"] = etag
                validators = request.headers.get("If-None-Match", "").split(",")
                if etag in (value.strip() for value in validators):
                    return Response(status_code=304, headers=headers)
            audio = await asyncio.to_thread(
                self.library.read_audio, path, revision, byte_range
            )
        data = {"content_type": "audio/mpeg", "audio_base64": audio}
        return json_response(data, headers=headers) if headers else data

    async def page_library_delete(self):
        reference = (await self._body()).get("reference")
        async with self._library_lock:
            if isinstance(reference, str) and reference in self._library_pending:
                raise SettingsError("这首歌正在生成，请等任务结束后再删除。", 409)
            song = await self.library.get(reference)
            if song.id in self._playing.values():
                raise SettingsError("版本正在发送，请稍后再删除。", 409)
            await asyncio.to_thread(self.library.delete, song)
            self._library_jobs.pop(reference, None)
            self._catalog_revision = uuid.uuid4().hex
        return {"reference": song.reference}

    def _library_full_job_running(self, recording):
        return any(
            job["status"] == "running"
            and job["full_song"]
            and job["recording"] == recording
            for job in self._library_jobs.values()
        )

    def _full_job_running(self, source):
        if self._library_full_job_running(source.recording_key):
            return True
        source_query = (
            f"https://music.163.com/song?id={source.netease_id}"
            if source.netease_id
            else f"{source.title} {source.artist}"
        )
        queries = {source.query, library.text_key(source_query)} - {""}
        return any(
            full
            and not mix.startswith("detune:")
            and (recording == source.recording_key or query in queries)
            for (query, _, mix, full), (_, recording) in self._generating.items()
        )

    def _start_library_job(self, song, settings, *, previous=None):
        key = settings.generation_key()
        if not key:
            raise SettingsError(
                f"请先在插件设置中填写 {settings.generation_key_label}。"
            )
        if settings.generation_provider == "replicate" and not song.replicate_voice:
            raise SettingsError("该版本的 Replicate 音色配置不可用。")
        reference = song.reference
        if reference in self._library_pending:
            raise SettingsError("该版本正在生成，请等任务结束。", 409)
        signature = song.version_signature
        replacing = previous is not None
        if any(
            pending == signature and not (replacing and also_replacing)
            for pending, also_replacing in self._library_pending.values()
        ):
            raise SettingsError("同一组参数正在生成，请等任务结束。", 409)
        if len(self._library_pending) >= LIBRARY_JOB_LIMIT:
            raise SettingsError(
                f"面板最多同时生成 {LIBRARY_JOB_LIMIT} 首，请等其中一首完成。", 409
            )
        if not media.ffmpeg_path():
            raise SettingsError("服务器未安装 ffmpeg，无法校验并保存音频。")
        job = {
            "id": uuid.uuid4().hex,
            "status": "running",
            "title": song.title,
            "provider": GENERATION_PROVIDERS[settings.generation_provider],
            "version_name": song.version_name,
            "full_song": song.full_song,
            "reference": reference,
            "recording": song.recording_key,
            "number": song.number,
            "version_number": song.version_number,
            "replacing": replacing,
            "logs": [],
        }

        async def record_step(*, message):
            job["logs"].append(clean_text(message, 500))
            del job["logs"][:-60]

        self._library_jobs.pop(reference, None)
        self._library_jobs[reference] = job
        self._library_pending[reference] = (signature, replacing)
        self._catalog_revision = uuid.uuid4().hex
        with capture_generation(record_step):
            self._spawn(self._generate_library(job, song, key, settings, previous))
        return {"job": job}

    def _library_progress(self):
        jobs = list(reversed(self._library_jobs.values()))
        return {
            "job": jobs[0] if jobs else None,
            "jobs": jobs,
            "job_limit": LIBRARY_JOB_LIMIT,
        }

    async def page_library_progress(self):
        return self._library_progress()

    def _finish_library_job(self, job, **result):
        if "song" in result and job["number"] is not None:
            result["song"]["number"] = job["number"]
        job.update(result)
        reference = job["reference"]
        self._library_pending.pop(reference, None)
        self._library_jobs.pop(reference)
        self._library_jobs[reference] = job
        finished = [
            reference
            for reference in self._library_jobs
            if reference not in self._library_pending
        ]
        for reference in finished[:-LIBRARY_JOB_HISTORY]:
            del self._library_jobs[reference]
        self._catalog_revision = uuid.uuid4().hex

    async def _generate_library(self, job, song, key, settings, previous):
        published = False
        try:
            if settings.generation_provider == "flowbee":
                session = await self.singer.session()
                source = song
                if song.parameters is None and not song.voice:
                    source = replace(song, voice=settings.flowbee_voice)
                result = await flowbee.generate(
                    session, key, source, settings, analyzer=self.singer.pitch_analyzer
                )
                song = await self.library.save_mp3(
                    replace(song, pitch_result=result.pitch_result),
                    result.audio,
                    expected_seconds=result.expected_seconds,
                    previous=previous,
                )
            else:
                query = (
                    f"https://music.163.com/song?id={song.netease_id}"
                    if song.netease_id
                    else f"{song.title} {song.artist}".strip()
                )
                cover = await self.singer.sing(
                    settings, query, song.replicate_voice, skip_concurrency_limit=True
                )
                song = await self.library.save_generated(
                    replace(song, pitch_result=cover.pitch_result),
                    cover.path,
                    previous=previous,
                )
            published = True
            readers = []
            async with self._library_lock:
                if previous and song.path != previous.path:
                    readers = [
                        task
                        for task, track_id in self._playing.items()
                        if track_id == song.id
                    ]
                self._finish_library_job(job, status="succeeded", song=song.dashboard())
        except asyncio.CancelledError:
            if published:
                self._finish_library_job(job, status="succeeded", song=song.dashboard())
            else:
                self._finish_library_job(job, status="failed", error="生成任务已中止。")
            raise
        except (
            flowbee.FlowBeeError,
            SingError,
            media.MediaError,
            SettingsError,
        ) as exc:
            self._finish_library_job(job, status="failed", error=str(exc))
        except Exception as exc:
            logger.warning("[点歌] 生成入库失败：%s", type(exc).__name__, exc_info=True)
            self._finish_library_job(
                job, status="failed", error="生成入库失败，请查看 AstrBot 日志。"
            )
        else:
            if previous and song.path != previous.path:
                if readers:
                    await asyncio.gather(*readers, return_exceptions=True)
                try:
                    previous.path.unlink(missing_ok=True)
                except OSError as exc:
                    logger.warning("[点歌] 无法清理重新生成前的音频：%s", exc)

    async def page_voice_upload(self, model_id=None):
        uploads = (await request.files()).getlist("file")
        if len(uploads) != 1 or not isinstance(uploads[0], PluginUploadFile):
            raise SettingsError("每次请选择一个音色文件。")
        async with self._config_lock:
            model_id = await self.singer.voice_files.stage(uploads[0], model_id)
        return {"local_model_id": model_id}

    async def page_save(self):
        payload = await self._body()
        async with self._config_lock:
            if payload.get("revision") != self._revision():
                raise SettingsError("配置已在别处变更，请刷新页面后重新修改。", 409)
            changes = validate_patch(payload.get("changes"))
            for field, flag, label in (
                ("replicate_api_token", "clear_token", "Replicate Token"),
                ("flowbee_api_key", "clear_flowbee_key", "FlowBee API Key"),
            ):
                clear = payload.get(flag, False)
                if type(clear) is not bool:
                    raise SettingsError("清除密钥选项无效。")
                if clear and changes.get(field):
                    raise SettingsError(f"不能同时填写和清除 {label}。")
                if clear:
                    changes[field] = ""
                elif not changes.get(field):
                    changes.pop(field, None)
            before = dict(self.config)
            updated = {**before, **changes}
            Settings.read(updated, strict=True)
            voice_files = self.singer.voice_files
            model_ids = {
                voice["local_model_id"]
                for voice in changes.get("voices", [])
                if voice["local_model_id"]
            }
            staged = []
            for model_id in sorted(model_ids):
                path = await asyncio.to_thread(voice_files.pack, model_id)
                if path is not None:
                    staged.append(path)
            published = []
            try:
                for path in staged:
                    archive = voice_files.archive(path.stem)
                    path.replace(archive)
                    published.append(archive)
                self.config.clear()
                self.config.update(updated)
                self.config.save_config()
            except Exception:
                self.config.clear()
                self.config.update(before)
                for archive in published:
                    with suppress(OSError):
                        archive.unlink(missing_ok=True)
                raise
            for archive in published:
                voice_files.clear_upload(archive.stem)
        return await self._state()

    async def page_check(self):
        token = self.settings().token()
        if not token:
            raise SettingsError("尚未配置 Replicate API Token。")
        username = await self.singer.replicate.account(token)
        return {"ok": True, "username": username}

    async def terminate(self):
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        for ticket, _ in self._generating.values():
            await self.usage.release(ticket)
        self._generating.clear()
        self._queued = 0
        await self._write_request_history(self.request_history.interrupt_unfinished)
        await self._write_request_history(self.request_history.close)
        await self.singer.close()
