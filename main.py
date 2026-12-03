"""AstrBot commands, LLM tools and Page endpoints for AI singing."""

import asyncio
import base64
import hashlib
import json
import re
import time
import uuid
from functools import wraps
from pathlib import Path

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star
from astrbot.api.web import error_response, json_response, request
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

from . import media
from .netease import MusicError
from .replicate_api import ReplicateError
from .settings import (
    GENDERS,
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

_MIX_TOKEN = re.compile(r"\s+((?:带)?伴奏([+-]?\d{1,3})?)\s*$")
_JOB_ID = re.compile(r"[0-9a-f]{32}")
MAX_TEST_JOBS = 20
MAX_TEST_AUDIO_BYTES = 12 * 1024 * 1024
DENIED_TOOL = "当前会话没有开通点歌功能，请告诉用户需要管理员把本群加入白名单。"
USAGE = (
    "🎤 AI 点歌\n"
    "/点歌 歌名 [音色名]　用指定音色唱一段（音色可省略）\n"
    "/点歌 歌名 [音色名] 伴奏[±dB]　带伴奏，如 伴奏、伴奏-6、伴奏+3\n"
    "/音色　查看可用音色\n"
    "也可以直接对我说「用某某的声音唱一首《歌名》」。"
)


def command_arg(event, name):
    text = (getattr(event, "message_str", "") or "").strip().lstrip("/／").strip()
    return text[len(name) :].strip() if text.startswith(name) else text


def parse_request(settings, text):
    """Split ``歌名 [音色] [伴奏±dB]``; an unknown last word stays in the title."""
    mix = {}
    match = _MIX_TOKEN.search(text)
    if match:
        gain = int(match.group(2) or 0)
        mix["instrumental_volume"] = max(VOLUME_MIN, min(VOLUME_MAX, gain))
        text = text[: match.start()].strip()
    song, voice = text, None
    parts = text.rsplit(maxsplit=1)
    if len(parts) == 2:
        voice = settings.find_voice(parts[1])
        if voice:
            song = parts[0].strip()
    return song, voice or settings.resolve_voice(), mix


def _gain(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        return max(VOLUME_MIN, min(VOLUME_MAX, int(value)))
    except (TypeError, ValueError, OverflowError):
        return None


class SongPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        data_dir = Path(get_astrbot_data_path()) / "plugin_data" / PLUGIN_NAME
        self.singer = Singer(data_dir)
        self.usage = UsageLog(data_dir / "usage.json")
        self._tasks = set()
        self._queued = 0
        self._tests = {}
        self._config_lock = asyncio.Lock()
        for path, handler, method in (
            ("state", self.page_state, "GET"),
            ("settings/save", self.page_save, "POST"),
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
        return settings if settings.allows(event.get_group_id()) else None

    @staticmethod
    def _keys(event):
        return str(event.get_sender_id() or ""), str(event.get_group_id() or "")

    def _spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _submit(self, event, settings, song, voice, mix):
        """Book a slot and start generation; returns a refusal text or ``None``."""
        if not settings.token():
            return "管理员还没有配置 Replicate API Token。"
        if voice is None:
            return "音色库还是空的，请管理员先在配置页添加音色。"
        if len(song) > 80:
            return "歌名太长了，请只写歌名和歌手。"
        if self.singer.active + self._queued >= settings.max_concurrent:
            return "正在生成的歌曲太多了，请稍后再点。"
        user, group = self._keys(event)
        refusal, ticket = await self.usage.consume(settings, user, group)
        if refusal:
            return refusal
        # Counted until the task starts, so a burst cannot all pass the check
        # above before any of them reaches Singer.sing.
        self._queued += 1
        # Generation takes minutes; running it in the background keeps it clear
        # of AstrBot's tool_call_timeout.
        self._spawn(self._generate(event, settings, song, voice, mix, ticket))
        return None

    async def _generate(self, event, settings, song, voice, mix, ticket):
        user, group = self._keys(event)
        try:
            # No await between this and Singer.sing incrementing ``active``.
            self._queued -= 1
            cover = await self.singer.sing(settings, song, voice, mix)
        except SingError as exc:
            await self.usage.release(user, group, ticket)
            await self._send_text(event, f"❌ 点歌失败：{exc}")
            return
        except Exception as exc:
            logger.warning("[点歌] 生成失败：%s", type(exc).__name__, exc_info=True)
            await self.usage.release(user, group, ticket)
            await self._send_text(event, "❌ 点歌失败，请稍后再试。")
            return
        label = f"🎤 《{cover.title}》" + (f" — {cover.artist}" if cover.artist else "")
        label += f"\n音色：{cover.voice}"
        if cover.preview_only:
            label += "（该歌曲需要 VIP，只用了试听片段）"
        await self._send_text(event, label + "\n不是这首的话说一声，可以换一版。")
        await self._send_audio(event, cover.path)

    async def _send_text(self, event, text):
        try:
            await event.send(MessageChain([Comp.Plain(text)]))
        except Exception as exc:
            logger.warning("[点歌] 文字发送失败：%s", type(exc).__name__)

    async def _send_audio(self, event, path):
        builders = (
            lambda: Comp.Record(file=str(path), url=str(path)),
            lambda: Comp.File(name=f"song_{int(time.time())}.mp3", file=str(path)),
        )
        for build in builders:
            try:
                await event.send(MessageChain([build()]))
                return
            except Exception as exc:
                logger.warning(
                    "[点歌] 音频发送失败，换一种方式：%s", type(exc).__name__
                )
        await self._send_text(event, "⚠️ 歌曲已生成，但语音和文件都发送失败了。")

    def _voice_lines(self, settings):
        lines = []
        default = settings.resolve_voice()
        for voice in settings.voice_list():
            mark = "⭐" if voice == default else "•"
            text = f"{mark} {voice.name}（{voice.label} · {GENDERS[voice.gender]}）"
            lines.append(text + (f"：{voice.description}" if voice.description else ""))
        return lines

    # ---- commands -----------------------------------------------------------

    @filter.command("点歌")
    async def command_sing(self, event: AstrMessageEvent):
        settings = self._session_settings(event)
        if settings is None:
            return
        text = command_arg(event, "点歌")
        song, voice, mix = parse_request(settings, text) if text else ("", None, {})
        if not song:
            yield event.plain_result(USAGE)
            return
        refusal = await self._submit(event, settings, song, voice, mix)
        yield event.plain_result(
            refusal
            or f"🎤 收到，正在用「{voice.label}」生成《{song}》……（冷启动最长约 4 分钟）"
        )

    @filter.command("音色")
    async def command_voices(self, event: AstrMessageEvent):
        settings = self._session_settings(event)
        if settings is None:
            return
        lines = self._voice_lines(settings)
        if not lines:
            yield event.plain_result("音色库还是空的，请管理员先在配置页添加音色。")
            return
        yield event.plain_result(
            "🎵 可用音色（⭐ 为默认）\n"
            + "\n".join(lines)
            + "\n用法：/点歌 歌名 音色名"
        )

    @filter.command("点歌帮助")
    async def command_help(self, event: AstrMessageEvent):
        if self._session_settings(event) is None:
            return
        yield event.plain_result(USAGE)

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
        """用 AI 音色翻唱一段歌曲，完成后音频会自动发送到当前会话。

        生成需要几十秒到几分钟，调用后告诉用户稍等即可，不要重复调用。
        如果用户说唱的不是这首，先用 confirm_song 获取候选让用户选择。

        Args:
            song(string): 歌曲名，可带歌手名；用户确认过的网易云歌曲链接也可以。
            voice(string): 音色名，可先调用 list_sing_voices 查看；不指定则用默认音色。
            instrumental_volume(number): 伴奏增益 dB，-60～12；仅当用户明确要伴奏时传 0，否则不传（纯人声）。
            backup_vocals_volume(number): 和声增益 dB，-60～12；仅当用户明确要和声时传 0。
        """
        settings = self._session_settings(event)
        if settings is None:
            return DENIED_TOOL
        song = (song or "").strip()
        if not song:
            return "缺少歌曲名。"
        chosen = settings.resolve_voice((voice or "").strip())
        if voice and chosen is None:
            names = "、".join(v.name for v in settings.voice_list()) or "无"
            return f"没有名为「{voice}」的音色。可用音色：{names}"
        mix = {
            key: value
            for key, value in (
                ("instrumental_volume", _gain(instrumental_volume)),
                ("backup_vocals_volume", _gain(backup_vocals_volume)),
            )
            if value is not None
        }
        refusal = await self._submit(event, settings, song, chosen, mix)
        return refusal or "已开始生成，完成后音频会自动发送到当前会话，请告诉用户稍等。"

    @filter.llm_tool(name="confirm_song")
    async def confirm_song_tool(
        self, event: AstrMessageEvent, song: str, limit: int = 3
    ) -> str:
        """搜索歌曲候选，用于用户觉得唱的不是这首、需要重新确认时（不生成音频）。

        Args:
            song(string): 用户说的歌名。
            limit(number): 候选数量，1～5，默认 3。
        """
        if self._session_settings(event) is None:
            return DENIED_TOOL
        try:
            count = max(1, min(5, int(limit)))
        except (TypeError, ValueError, OverflowError):
            count = 3
        try:
            candidates = await self.singer.candidates((song or "").strip(), count)
        except MusicError as exc:
            return str(exc)
        if not candidates:
            return f"没有搜到《{song}》，请让用户换个歌名或加上歌手名。"
        return json.dumps(
            {
                "candidates": candidates,
                "next": "把候选报给用户；用户选定后，把那条的 url 作为 song 传给 sing_song。",
            },
            ensure_ascii=False,
        )

    @filter.llm_tool(name="list_sing_voices")
    async def list_voices_tool(self, event: AstrMessageEvent) -> str:
        """列出可用于唱歌的音色名称、显示名和简介。"""
        settings = self._session_settings(event)
        if settings is None:
            return DENIED_TOOL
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
            except (SingError, ReplicateError, MusicError) as exc:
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
        return {
            "settings": settings.public(),
            "revision": self._revision(),
            "config_error": config_error,
            "version": VERSION,
            "token_env": TOKEN_ENV,
            "pitch_modes": PITCH_MODES,
            "genders": GENDERS,
            "volume_range": [VOLUME_MIN, VOLUME_MAX],
            "runtime": {**self.singer.status, "ffmpeg": bool(media.ffmpeg_path())},
            "usage": await self.usage.summary(),
        }

    async def page_state(self):
        return await self._state()

    async def page_save(self):
        payload = await self._body()
        async with self._config_lock:
            if payload.get("revision") != self._revision():
                raise SettingsError("配置已在别处变更，请刷新页面后重新修改。", 409)
            changes = validate_patch(payload.get("changes"))
            clear_token = payload.get("clear_token", False)
            if type(clear_token) is not bool:
                raise SettingsError("清除密钥选项无效。")
            if clear_token and changes.get("replicate_api_token"):
                raise SettingsError("不能同时填写新 Token 和清除 Token。")
            if not changes.get("replicate_api_token"):
                changes.pop("replicate_api_token", None)
            if clear_token:
                changes["replicate_api_token"] = ""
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
        song = payload.get("song")
        if not isinstance(song, str) or not 0 < len(song.strip()) <= 80:
            raise SettingsError("试唱歌名需为 1～80 个字符。")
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
            "voice": voice.label,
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
        await self.singer.close()
