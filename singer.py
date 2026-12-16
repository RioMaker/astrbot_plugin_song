"""Generate covers with the configured online singing provider."""

import asyncio
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass, replace
from importlib import import_module
from pathlib import Path

import aiohttp

from . import flowbee, media, netease
from .pitch import PitchAnalyzer, PitchError, PitchResult, manual_shift
from .replicate_api import Replicate, ReplicateError, ascii_url
from .request_history import generation_step
from .settings import VOLUME_MAX, VOLUME_MIN
from .voice_files import VoiceFiles

OUTPUT_TTL_SECONDS = 6 * 3600


class SingError(Exception):
    """A user-facing failure; the message is safe to show in chat."""


@dataclass(frozen=True)
class Cover:
    path: Path
    title: str
    artist: str
    voice: str
    seconds: int
    preview_only: bool
    title_from_query: bool = False
    netease_id: str = ""
    pitch_result: PitchResult | None = None


def _clamp(value, minimum, maximum):
    return max(minimum, min(maximum, int(value)))


def build_payload(settings, voice, song_url, mix=None):
    """Build AICoverGen input with the total semitone shift."""
    mix = mix if settings.allow_user_mix and mix else {}
    instrumental = mix.get("instrumental_volume", settings.instrumental_volume)
    backup = mix.get("backup_vocals_volume", settings.backup_vocals_volume)
    return {
        "song_input": ascii_url(song_url),
        "rvc_model": "CUSTOM",
        "custom_rvc_model_download_url": ascii_url(voice.model_url),
        "pitch_change": "no-change",
        "pitch_change_all": manual_shift(settings, voice.pitch),
        "index_rate": float(voice.index_rate),
        "filter_radius": 3,
        "rms_mix_rate": 0.25,
        "pitch_detection_algorithm": "rmvpe",
        "protect": float(voice.protect),
        "main_vocals_volume_change": 0,
        "backup_vocals_volume_change": _clamp(backup, VOLUME_MIN, VOLUME_MAX),
        "instrumental_volume_change": _clamp(instrumental, VOLUME_MIN, VOLUME_MAX),
        "reverb_size": 0.15,
        "reverb_wetness": 0.0,
        "reverb_dryness": 1.0,
        "reverb_damping": 0.7,
        "output_format": "mp3",
    }


class Singer:
    def __init__(self, data_dir: Path):
        self.pitch_analyzer = PitchAnalyzer(data_dir / "pitch")
        self.work_dir = data_dir / "work"
        self.output_dir = data_dir / "output"
        self.voice_files = VoiceFiles(data_dir / "voices")
        self._session = None
        self.replicate = Replicate(self.session)
        self.active = 0
        self.status = {"last_error": "", "last_success_at": 0, "active": 0}

    async def session(self):
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=180, connect=20)
            )
        return self._session

    def busy(self, settings):
        return self.active >= settings.max_concurrent

    async def candidates(self, settings, query, limit=3):
        if settings.generation_provider == "flowbee":
            key = settings.flowbee_key()
            if not key:
                raise SingError("管理员还没有配置 FlowBee API Key。")
            return await flowbee.search(await self.session(), key, query, limit)
        songs = await netease.search(await self.session(), query, 8)
        return [song.public() for song in netease.rank(query, songs)[:limit]]

    def _cleanup(self):
        cutoff = time.time() - OUTPUT_TTL_SECONDS
        for folder in (self.output_dir, self.work_dir):
            if not folder.exists():
                continue
            for item in folder.iterdir():
                try:
                    if item.is_file() and item.stat().st_mtime < cutoff:
                        item.unlink()
                except OSError:
                    pass

    async def sing(
        self,
        settings,
        query,
        voice,
        mix=None,
        *,
        skip_concurrency_limit=False,
        detune_cents=None,
    ):
        token = settings.generation_key()
        if not token:
            raise SingError(f"管理员还没有配置 {settings.generation_key_label}。")
        if voice is None:
            raise SingError("音色库为空或音色不存在，请先在配置页添加音色。")
        if not skip_concurrency_limit and self.busy(settings):
            raise SingError("正在生成的歌曲太多了，请稍后再点。")
        self.active += 1
        self.status["active"] = self.active
        job = uuid.uuid4().hex
        target = self.output_dir / f"{job}.mp3"
        ready = False
        try:
            self.output_dir.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(self._cleanup)
            if detune_cents:
                await generation_step("正在准备跑调清唱所需的音高分析模型。")
                try:
                    # SciPy's first import can take seconds on the bot host.
                    detune = await asyncio.to_thread(
                        import_module, ".detune", __package__
                    )
                except ImportError as exc:
                    raise SingError(
                        "无法加载跑调依赖，请检查 NumPy、SciPy 安装。"
                    ) from exc
                if not media.ffmpeg_path():
                    raise SingError("服务器未安装 ffmpeg，无法生成跑调清唱。")
                await self.pitch_analyzer.prepare_detune()
            session = await self.session()
            if settings.generation_provider == "flowbee":
                cover = await self._sing_flowbee(
                    session, token, settings, query, voice, mix, target
                )
            else:
                cover = await self._sing_replicate(
                    session, token, settings, query, voice, mix, target
                )
            if detune_cents:
                await detune.process(
                    target, self.pitch_analyzer, settings, detune_cents
                )
            if cover.title_from_query and cover.netease_id:
                song = await netease.detail(session, cover.netease_id)
                if song:
                    cover = replace(
                        cover,
                        title=song.title,
                        artist=cover.artist or song.artist,
                        title_from_query=False,
                    )
            ready = True
        except (
            netease.MusicError,
            media.MediaError,
            ReplicateError,
            flowbee.FlowBeeError,
            PitchError,
        ) as exc:
            self.status["last_error"] = str(exc)
            raise SingError(str(exc)) from exc
        finally:
            self.active -= 1
            self.status["active"] = self.active
            if not ready:
                with suppress(OSError):
                    target.unlink(missing_ok=True)
        self.status["last_error"] = ""
        self.status["last_success_at"] = int(time.time())
        return cover

    async def _sing_flowbee(self, session, key, settings, query, voice, mix, target):
        song = flowbee.SongQuery(
            query, voice, netease_id=netease.song_id_from_url(query)
        )
        if not media.ffmpeg_path():
            raise media.MediaError("服务器未安装 ffmpeg，无法校验生成的 MP3。")
        result = await flowbee.generate(
            session, key, song, settings, mix, analyzer=self.pitch_analyzer
        )
        await generation_step("正在校验生成的 MP3。")
        target.write_bytes(result.audio)
        await media.validate_mp3(target, expected_seconds=result.expected_seconds)
        return Cover(
            path=target,
            title=result.title,
            artist=result.artist,
            voice=voice or "FlowBee 默认音色",
            seconds=result.seconds,
            preview_only=False,
            title_from_query=result.title_from_query,
            netease_id=result.netease_id,
            pitch_result=result.pitch_result,
        )

    async def _sing_replicate(
        self, session, token, settings, query, voice, mix, target
    ):
        voice_archive = None
        if voice.local_model_id:
            voice_archive = self.voice_files.archive(voice.local_model_id)
            if not voice_archive.is_file():
                raise ReplicateError("找不到已上传的音色文件，请在配置页重新上传。")
        self.work_dir.mkdir(parents=True, exist_ok=True)
        source = self.work_dir / target.name
        clip = source.with_suffix(".wav")
        try:
            await generation_step("正在查找网易云音源。")
            pick = await netease.pick(
                session,
                query,
                settings.clip_start,
                settings.clip_duration,
                full_song=settings.full_song,
                auto_clip_start=settings.auto_clip_start,
            )
            await generation_step(
                f"已匹配《{pick.song.title}》，从第 {pick.start} 秒开始，"
                f"时长 {pick.duration} 秒。正在下载原唱音频。"
            )
            await netease.download(
                session, pick.song.id, source, require_full=settings.full_song
            )
            if settings.full_song:
                await media.validate_mp3(source, expected_seconds=pick.duration)
                model_input = source
            else:
                await media.trim(source, clip, pick.start, pick.duration)
                model_input = clip
            pitch_result = PitchResult(manual_shift(settings, voice.pitch))
            if settings.auto_pitch:
                await generation_step("正在分析原唱音高。")
                try:
                    if not (voice.vocal_low and voice.vocal_high):
                        raise PitchError("该 Replicate 音色没有配置擅长音域")
                    pitch_result = await self.pitch_analyzer.analyze(
                        model_input,
                        (voice.vocal_low, voice.vocal_high),
                        start=0,
                        duration=pick.duration,
                        expected=pick.duration,
                    )
                except PitchError as exc:
                    pitch_result = pitch_result.fallback(str(exc))
            await generation_step(pitch_result.label())
            await generation_step("正在准备 Replicate 模型并上传输入音频。")
            version = await self.replicate.version(
                token, settings.replicate_model, settings.replicate_model_version
            )
            song_url = await self.replicate.upload(token, model_input)
            if voice_archive is not None:
                model_url = await self.replicate.upload(token, voice_archive)
                voice = replace(voice, model_url=model_url)
            payload = build_payload(settings, voice, song_url, mix)
            payload["pitch_change_all"] = pitch_result.semitones
            await generation_step("正在向 Replicate 提交生成请求。")
            output_url = await self.replicate.predict(
                token,
                version,
                payload,
                settings.prediction_timeout_seconds,
            )
            await generation_step("正在下载 Replicate 返回的 MP3。")
            await self.replicate.download(output_url, target)
            await generation_step("正在校验生成的 MP3。")
            await media.validate_mp3(
                target, expected_seconds=pick.duration if settings.full_song else None
            )
        finally:
            for path in (source, clip):
                with suppress(OSError):
                    path.unlink(missing_ok=True)
        return Cover(
            path=target,
            title=pick.song.title,
            artist=pick.song.artist,
            voice=voice.label,
            seconds=pick.duration,
            preview_only=pick.preview_only,
            title_from_query=bool(netease.song_id_from_url(query)),
            netease_id=pick.song.id,
            pitch_result=pitch_result,
        )

    async def close(self):
        await self.pitch_analyzer.close()
        if self._session is not None and not self._session.closed:
            await self._session.close()
