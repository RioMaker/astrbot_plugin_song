"""AstrBot commands, LLM tools and Page endpoints for AI singing."""

import asyncio
import base64
import hashlib
import json
import re
import time
import uuid
from dataclasses import replace
from functools import wraps
from pathlib import Path
from time import monotonic

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star
from astrbot.api.web import error_response, json_response, request
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

from . import flowbee, library, media
from .netease import MusicError
from .replicate_api import ReplicateError
from .settings import (
    FLOWBEE_VOICE_PLAZA,
    GENDERS,
    GENERATION_PROVIDERS,
    PITCH_MODES,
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

_EFFECT_ARGUMENT = re.compile(r"\s+[|｜]\s+|\s+(?:带)?伴奏(?:[+-]?\d+)?$")
_JOB_ID = re.compile(r"[0-9a-f]{32}")
MAX_TEST_JOBS = 20
MAX_TEST_AUDIO_BYTES = 12 * 1024 * 1024
LIBRARY_PAGE_SIZE = 12
GROUP_LIST_TIMEOUT = 3
DENIED_TOOL = "当前会话没有开通点歌功能，请告诉用户需要管理员开通。"
SING_USAGE = "请发送 /点歌 歌名 或 /点歌 #1。可以用 /歌库 查看序号。"
SING_FAILED = "❌ 点歌失败，请稍后再试。"
LIBRARY_MISS = "歌库里没有匹配的成品。可以用 /歌库 查看序号。"
SELECTION_UNAVAILABLE = "当前无法按所选设置点歌，请使用默认设置重试。"


def command_arg(event, name):
    text = (getattr(event, "message_str", "") or "").strip().lstrip("/／").strip()
    return text[len(name) :].strip() if text.startswith(name) else text


def _gain(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        return max(VOLUME_MIN, min(VOLUME_MAX, int(value)))
    except (TypeError, ValueError, OverflowError):
        return None


def _voice_label(settings, voice):
    if settings.generation_provider == "flowbee":
        return voice or "FlowBee 默认音色"
    return voice.label


async def _onebot_group_names(client, bot_id, allowed_ids):
    params = {"self_id": bot_id} if bot_id is not None else {}
    try:
        rows = await asyncio.wait_for(
            client.call_action("get_group_list", **params), timeout=GROUP_LIST_TIMEOUT
        )
    except Exception as exc:
        logger.debug("[点歌] 无法读取 QQ 群名：%s", type(exc).__name__)
        return {}
    if isinstance(rows, dict) and rows.get("status", "ok") == "ok":
        rows = rows.get("data")
    if not isinstance(rows, list):
        return {}

    names = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        group_id = str(row.get("group_id")).strip()
        name = row.get("group_name")
        if group_id in allowed_ids and isinstance(name, str) and name.strip():
            names[group_id] = name.strip()
    return names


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
        self._tasks = set()
        self._queued = 0
        self._generating = {}
        self._playing = {}
        self._tests = {}
        self._library_job = None
        self._catalog_revision = uuid.uuid4().hex
        self._library_lock = asyncio.Lock()
        self._config_lock = asyncio.Lock()
        for path, handler, method in (
            ("state", self.page_state, "GET"),
            ("groups/names", self.page_group_names, "GET"),
            ("settings/save", self.page_save, "POST"),
            ("library/list", self.page_library_list, "GET"),
            ("library/import", self.page_library_import, "POST"),
            ("library/generate", self.page_library_generate, "POST"),
            ("library/regenerate", self.page_library_regenerate, "POST"),
            ("library/delete", self.page_library_delete, "POST"),
            ("library/progress", self.page_library_progress, "GET"),
            ("replicate/check", self.page_check, "POST"),
            ("test/start", self.page_test_start, "POST"),
            ("test/<job_id>", self.page_test_status, "GET"),
            ("test/<job_id>/audio", self.page_test_audio, "GET"),
        ):
            context.register_web_api(
                f"/{PLUGIN_NAME}/{path}", self._page(handler), [method], "AI 点歌"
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

    async def _request_song(
        self, event, settings, song, voice_name="", mix=None, *, command_request=False
    ):
        reference = library.is_reference(song)
        include_voice = not (event.get_group_id() or command_request)
        mix = mix if settings.allow_user_mix and mix else {}
        mix_key = ""
        if mix:
            if reference or settings.library_only:
                return "歌库音频按成品播放，去掉伴奏或和声参数即可点播。"
            instrumental = mix.get("instrumental_volume", settings.instrumental_volume)
            backup = mix.get("backup_vocals_volume", settings.backup_vocals_volume)
            mix_key = f"{instrumental},{backup}"
        if voice_name or settings.generation_provider == "replicate":
            voice = settings.resolve_voice(voice_name)
            aliases = (voice.name, voice.label) if voice else ()
        else:
            aliases = (settings.flowbee_voice,)
        async with self._library_lock:
            songs = await self.library.songs()
            matches = library.matches(
                songs,
                song,
                voices=(voice_name, *aliases) if voice_name else (),
                default_voices=aliases if not voice_name else (),
                mix_key=mix_key,
            )
            if len(matches) > 1:
                listed = "\n".join(
                    f"{item.command_reference} {item.label(include_voice=include_voice)}"
                    for item in matches[:5]
                )
                return f"歌库匹配到多个版本，可用 /点歌 #编号 选中一首。\n{listed}"
            track = matches[0] if matches else None
            if track and reference and track.scope == "clip":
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
                track.full_song
                or settings.library_only
                or not settings.full_song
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
                return self._play_stored(event, settings, track, include_voice)
            if reference and not track:
                return LIBRARY_MISS
            if command_request and not track:
                first_word, *extra = song.split(maxsplit=1)
                if extra and library.is_reference(first_word):
                    return SING_USAGE
                if _EFFECT_ARGUMENT.search(song):
                    return f"指令点歌使用已保存的演唱设置。{SING_USAGE}"
            if settings.library_only:
                return LIBRARY_MISS
            return await self._submit(
                event,
                settings,
                song,
                voice_name,
                mix,
                mix_key,
                track,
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
        *,
        command_request,
        include_voice,
    ):
        """Reserve quota and start an online job while holding the library lock."""
        is_admin = self._is_admin(settings, event)
        try:
            voice = settings.singing_voice(voice_name)
        except SettingsError as exc:
            return SELECTION_UNAVAILABLE if event.get_group_id() else str(exc)
        if not voice_name and clip:
            if settings.generation_provider == "replicate":
                voice = settings.find_voice(clip.voice) or voice
            elif clip.provider == "flowbee":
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
            return (
                self._play_stored(event, settings, clip, include_voice)
                if clip
                else refusal
            )

        notice, ticket = "", None
        if not is_admin:
            user, group = self._keys(event)
            notice, ticket = await self.usage.reserve(
                settings, user, group, allow_clip=clip is None
            )
            if ticket is None:
                return (
                    self._play_stored(event, settings, clip, include_voice)
                    if clip
                    else notice
                )
            settings = replace(settings, full_song=ticket.full_song)

        query = song
        alias = song
        if clip:
            if clip.netease_id:
                query = f"https://music.163.com/song?id={clip.netease_id}"
            elif not clip.title_from_query or library.is_reference(song):
                query = f"{clip.title} {clip.artist}".strip()
            if library.is_reference(song):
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
            if clip:
                return self._play_stored(event, settings, clip, include_voice)
            return "这首歌正在生成，完成后可以从歌库点播。"

        self._queued += 1
        self._generating[key] = ticket
        self._spawn(
            self._generate(
                event,
                settings,
                query,
                voice,
                mix,
                ticket,
                include_voice,
                key=key,
                alias=alias,
                mix_key=mix_key,
                clip=clip,
            )
        )
        if command_request:
            platform = GENERATION_PROVIDERS[settings.generation_provider]
            pending = settings.sing_pending_reply.format(platform=platform)
        else:
            pending = "已开始生成，完成后音频会自动发送到当前会话，请告诉用户稍等。"
        return f"{notice}\n本次生成片段。\n{pending}" if notice else pending

    def _schedule_playback(self, event, track, *, before=""):
        async def send():
            if before:
                await self._send_text(event, before)
            await self._send_audio(event, track.path)

        task = self._spawn(send())
        self._playing[task] = track.id
        task.add_done_callback(self._playing.pop)
        return task

    def _play_stored(self, event, settings, track, include_voice):
        self._schedule_playback(event, track)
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
        key,
        alias,
        mix_key,
        clip,
    ):
        self._queued -= 1
        error = ""
        try:
            started_at = monotonic()
            cover = await self.singer.sing(
                settings, query, voice, mix, skip_concurrency_limit=ticket is None
            )
            elapsed_seconds = monotonic() - started_at
            if clip and cover.title_from_query and not clip.title_from_query:
                cover = replace(
                    cover,
                    title=clip.title,
                    artist=clip.artist or cover.artist,
                    title_from_query=False,
                )
            entry = self.library.online_song(
                cover,
                alias,
                voice if settings.generation_provider == "flowbee" else voice.label,
                mix_key,
                full_song=settings.full_song,
                provider=settings.generation_provider,
            )
            whole = await self._save_cover(entry, cover.path)
            await self.usage.commit(ticket)
        except SingError as exc:
            if not include_voice:
                logger.warning("[点歌] 生成失败：%s", exc)
                error = SING_FAILED
            else:
                error = f"❌ 点歌失败：{exc}"
        except Exception as exc:
            logger.warning("[点歌] 生成失败：%s", type(exc).__name__, exc_info=True)
            error = SING_FAILED
        finally:
            await self.usage.release(ticket)
            self._generating.pop(key, None)
        if error:
            playback = None
            async with self._library_lock:
                if clip and clip.path.is_file():
                    playback = self._schedule_playback(
                        event, clip, before=f"{error}\n先播放已保存的片段。"
                    )
            if playback:
                await playback
            else:
                await self._send_text(event, error)
            return
        title = cover.title
        track = f"《{title}》"
        if event.get_group_id() and cover.title_from_query:
            title = track = "点播歌曲"
        if cover.artist:
            track += f" — {cover.artist}"
        if not settings.full_song:
            track += " · 片段"
        if include_voice:
            track += f"\n音色：{cover.voice}"
        message = settings.sing_ready_reply.format(
            track=track, title=title, artist=cover.artist
        )
        message += f"\n生成用时：{elapsed_seconds:.1f} 秒"
        if cover.preview_only:
            message += "\n（该歌曲需要 VIP，只用了试听片段）"
        logger.info(
            "[点歌] %s 生成完成，曲目 %s，用时 %.1f 秒",
            GENERATION_PROVIDERS[settings.generation_provider],
            entry.reference,
            elapsed_seconds,
        )
        await self._send_text(event, message)
        await self._send_audio(event, cover.path)
        if whole:
            await self._cleanup_clips(whole)

    async def _save_cover(self, entry, path):
        async with self._library_lock:
            songs = await self.library.songs()
            for song in songs:
                if (
                    song.id == entry.id
                    or library.same_version(song, entry)
                    and (song.full_song or not entry.full_song and song.generated_clip)
                ):
                    return song if entry.full_song else None
            stored = await self.library.save_generated(entry, path)
            self._catalog_revision = uuid.uuid4().hex
            return stored if stored.full_song else None

    async def _cleanup_clips(self, whole):
        while True:
            async with self._library_lock:
                songs = await self.library.songs()
                if not any(song.id == whole.id for song in songs):
                    return
                active = self._library_job or {}
                playing = []
                for clip in songs:
                    if not clip.generated_clip or not library.same_version(clip, whole):
                        continue
                    if (
                        active.get("reference") == clip.reference
                        and active.get("status") == "running"
                    ):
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

    async def _send_audio(self, event, path):
        try:
            record = Comp.Record(file=str(path), url=str(path))
            await event.send(MessageChain([record]))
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

    @filter.command("歌库")
    async def command_library(self, event: AstrMessageEvent):
        if self._session_settings(event) is None:
            return
        keyword = command_arg(event, "歌库")
        include_voice = not event.get_group_id()
        matches = library.search(
            await self.library.songs(), keyword, include_voice=include_voice
        )
        if not matches:
            yield event.plain_result(
                "歌库没有匹配的歌曲。" if keyword else "歌库还没有入库歌曲。"
            )
            return
        matches.sort(key=lambda song: song.number)
        for start in range(0, len(matches), LIBRARY_PAGE_SIZE):
            page = matches[start : start + LIBRARY_PAGE_SIZE]
            tags = {"full": "（整首）", "clip": "（片段）", "unknown": ""}
            yield event.plain_result(
                "\n".join(
                    f"{song.command_reference} {song.display_title(include_voice=include_voice)}{tags[song.scope]}"
                    for song in page
                )
            )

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
            song(string): 歌名，可带原唱名，也可传歌库编号或用户确认过的网易云链接。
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
            song(string): 用户说的歌名。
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
            keyword(string): 可选关键词，匹配歌名或原唱；私聊也可按演唱配置搜索。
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
            await self.library.songs(),
            (keyword or "").strip(),
            include_voice=include_voice,
        )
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
                    "voices": [],
                    "default": settings.flowbee_voice,
                    "plaza_url": FLOWBEE_VOICE_PLAZA,
                    "next": "请用户从音色广场复制音色名，再把它作为 voice 传给 sing_song。",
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
                return json_response(await handler(**params))
            except SettingsError as exc:
                return error_response(str(exc), status_code=exc.status_code)
            except (SingError, ReplicateError, MusicError, media.MediaError) as exc:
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
            settings, config_error = Settings(), str(exc)
        public_settings = settings.public()
        return {
            "settings": public_settings,
            "revision": self._revision(),
            "config_error": config_error,
            "version": VERSION,
            "token_env": TOKEN_ENV,
            "flowbee_key_configured": public_settings["flowbee_key_configured"],
            "pitch_modes": PITCH_MODES,
            "genders": GENDERS,
            "volume_range": [VOLUME_MIN, VOLUME_MAX],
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

    async def page_group_names(self):
        allowed_ids = set(self.settings().allowed_group_ids)
        if not allowed_ids:
            return {"names": {}}
        clients = []
        for platform in self.context.platform_manager.get_insts():
            if platform.meta().name != "aiocqhttp":
                continue
            client = platform.get_client()
            # Reverse WebSocket clients may serve several bot accounts.
            connections = getattr(client, "_wsr_api_clients", None)
            bot_ids = tuple(connections) if isinstance(connections, dict) else (None,)
            clients.extend((client, bot_id) for bot_id in bot_ids)
        results = await asyncio.gather(
            *(
                _onebot_group_names(client, bot_id, allowed_ids)
                for client, bot_id in clients
            )
        )
        names = {}
        for result in results:
            names.update(result)
        return {"names": names}

    async def page_library_list(self):
        revision = self._catalog_revision
        return {
            "songs": [song.public() for song in await self.library.songs()],
            "job": self._library_job,
            "revision": revision,
        }

    async def page_library_import(self):
        song = await self.library.import_mp3(await self._body())
        self._catalog_revision = uuid.uuid4().hex
        return {"song": song.public()}

    async def page_library_generate(self):
        settings = self.settings()
        payload = await self._body()
        voice = payload.get("voice", "")
        if isinstance(voice, str) and not voice.strip():
            payload = {**payload, "voice": settings.flowbee_voice}
        song = self.library.new_song(
            payload, full_song=settings.full_song, origin="preload"
        )
        return self._start_library_job(song, settings)

    async def page_library_regenerate(self):
        reference = (await self._body()).get("reference")
        async with self._library_lock:
            song = await self.library.get(reference)
            if song.origin == "online":
                raise SettingsError("在线点歌成品使用点歌时的生成平台与混音设置。")
            settings = replace(self.settings(), full_song=song.full_song)
            return self._start_library_job(song, settings, replacing=True)

    async def page_library_delete(self):
        reference = (await self._body()).get("reference")
        async with self._library_lock:
            job = self._library_job
            if job and job["reference"] == reference and job["status"] == "running":
                raise SettingsError("这首歌正在生成，请等任务结束后再删除。", 409)
            song = await self.library.get(reference)
            await asyncio.to_thread(self.library.delete, song)
            self._catalog_revision = uuid.uuid4().hex
            if job and job is self._library_job and job["reference"] == reference:
                self._library_job = None
        return {"reference": song.reference}

    def _start_library_job(self, song, settings, *, replacing=False):
        key = settings.flowbee_key()
        if not key:
            raise SettingsError("请先在插件设置中填写 FlowBee API Key。")
        if self._library_job and self._library_job["status"] == "running":
            raise SettingsError("已有一首歌正在生成，请等任务结束。", 409)
        if not media.ffmpeg_path():
            raise SettingsError("服务器未安装 ffmpeg，无法校验并保存音频。")
        job = {
            "status": "running",
            "title": song.title,
            "full_song": song.full_song,
            "reference": song.reference,
            "replacing": replacing,
        }
        self._library_job = job
        self._spawn(self._generate_library(job, song, key, settings))
        return {"job": job}

    async def page_library_progress(self):
        return {"job": self._library_job}

    async def _generate_library(self, job, song, key, settings):
        try:
            session = await self.singer.session()
            source = song if song.voice else replace(song, voice=settings.flowbee_voice)
            result = await flowbee.generate(session, key, source, settings)
            song = await self.library.save_mp3(
                song,
                result.audio,
                expected_seconds=result.expected_seconds,
                replace_existing=job["replacing"],
            )
        except (flowbee.FlowBeeError, media.MediaError, SettingsError) as exc:
            job.update(status="failed", error=str(exc))
        except Exception as exc:
            logger.warning("[点歌] FlowBee 入库失败：%s", type(exc).__name__)
            job.update(status="failed", error="FlowBee 入库失败，请查看 AstrBot 日志。")
        else:
            self._catalog_revision = uuid.uuid4().hex
            job.update(status="succeeded", song=song.public())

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
            try:
                self.config.clear()
                self.config.update(updated)
                self.config.save_config()
            except Exception:
                self.config.clear()
                self.config.update(before)
                raise
        return await self._state()

    async def page_check(self):
        token = self.settings().token()
        if not token:
            raise SettingsError("尚未配置 Replicate API Token。")
        username = await self.singer.replicate.account(token)
        return {"ok": True, "username": username}

    async def page_test_start(self):
        payload = await self._body()
        settings = self.settings()
        if settings.library_only:
            raise SettingsError("当前仅播放已入库歌曲，请先关闭该设置再在线试唱。")
        song = payload.get("song")
        if not isinstance(song, str) or not 0 < len(song.strip()) <= 80:
            raise SettingsError("试唱歌名需为 1～80 个字符。")
        if not settings.generation_key():
            raise SettingsError(f"请先配置 {settings.generation_key_label}。")
        if settings.generation_provider == "flowbee":
            voice = settings.singing_voice(payload.get("voice", ""))
        else:
            voice = settings.find_voice(
                str(payload.get("voice") or ""), include_disabled=True
            )
        if voice is None:
            raise SettingsError("请选择音色库中已保存的音色。")
        if any(job["status"] == "running" for job in self._tests.values()):
            raise SettingsError("已有试唱任务在进行，请等待它完成。", 409)
        job_id = uuid.uuid4().hex
        job = {
            "id": job_id,
            "status": "running",
            "voice": _voice_label(settings, voice),
            "provider": GENERATION_PROVIDERS[settings.generation_provider],
            "song": song.strip(),
            "started_at": int(time.time()),
        }
        for old in list(self._tests)[: max(0, len(self._tests) - MAX_TEST_JOBS + 1)]:
            self._tests.pop(old, None)
        self._tests[job_id] = job
        self._spawn(self._run_test(job, settings, voice))
        return self._test_public(job)

    async def _run_test(self, job, settings, voice):
        try:
            cover = await self.singer.sing(settings, job["song"], voice)
        except SingError as exc:
            job.update(status="failed", error=str(exc))
        except Exception as exc:
            logger.warning("[点歌] 试唱失败：%s", type(exc).__name__, exc_info=True)
            job.update(status="failed", error="试唱失败，请查看 AstrBot 日志。")
        else:
            job.update(
                status="succeeded",
                path=cover.path,
                title=cover.title,
                artist=cover.artist,
                seconds=cover.seconds,
                preview_only=cover.preview_only,
            )
        job["finished_at"] = int(time.time())

    @staticmethod
    def _test_public(job):
        return {key: value for key, value in job.items() if key != "path"}

    def _test_job(self, job_id):
        job = self._tests.get(job_id) if _JOB_ID.fullmatch(job_id or "") else None
        if job is None:
            raise SettingsError("试唱任务不存在或已过期。", 404)
        return job

    async def page_test_status(self, job_id):
        return self._test_public(self._test_job(job_id))

    async def page_test_audio(self, job_id):
        job = self._test_job(job_id)
        path = job.get("path")
        if job["status"] != "succeeded" or path is None or not path.exists():
            raise SettingsError("试唱音频不可用，可能已被清理。", 404)
        data = await asyncio.to_thread(path.read_bytes)
        if len(data) > MAX_TEST_AUDIO_BYTES:
            raise SettingsError("试唱音频过大，无法在页面播放。")
        return {
            "content_type": "audio/mpeg",
            "audio_base64": base64.b64encode(data).decode("ascii"),
        }

    async def terminate(self):
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        for ticket in self._generating.values():
            await self.usage.release(ticket)
        self._generating.clear()
        self._queued = 0
        await self.singer.close()
