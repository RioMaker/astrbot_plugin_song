"""Search for songs and render covers using the FlowBee singing gateway."""

import asyncio
import json
import logging
import math
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp

from . import ncm_api, netease
from .library import MAX_STORED_AUDIO_BYTES
from .pitch import InsufficientPitch, PitchError, PitchResult, manual_shift
from .request_history import generation_step
from .settings import CLIP_START_MAX, PLUGIN_NAME

JOBS_URL = "https://flowbee.top/sing/v1/jobs"
CHAT_URL = "https://flowbee.top/v1/chat/completions"
POLL_SECONDS = 3
MAX_SONG_SECONDS = 600
_FULL_SONG_TITLE_ALIASES = {"尼禄的圣诞歌": "Padoru Padoru"}
# The direct gateway uses job_ IDs and FlowBee's relay exposes task_ IDs.
_JOB_ID = re.compile(r"(?:job|task)_[a-zA-Z0-9_-]{1,124}")
_REQUEST_ID = re.compile(r"[a-zA-Z0-9_.-]{1,128}")
_HTTP_TIMEOUT = aiohttp.ClientTimeout(total=30, connect=15)
_AUDIO_TIMEOUT = aiohttp.ClientTimeout(total=120, connect=15)
_logger = logging.getLogger(f"astrbot.plugin.{PLUGIN_NAME}")


class FlowBeeError(Exception):
    """An error safe to present in chat and the admin page."""


@dataclass(frozen=True)
class SongQuery:
    title: str
    voice: str
    artist: str = ""
    netease_id: str | None = None


@dataclass(frozen=True)
class RenderedSong:
    audio: bytes | bytearray
    title: str
    artist: str
    seconds: int
    expected_seconds: int | float | None = None
    title_from_query: bool = False
    netease_id: str = ""
    pitch_result: PitchResult | None = None


def build_payload(song, settings, mix=None):
    mix = mix if settings.allow_user_mix and mix else {}
    payload = {
        "model": "sing-song",
        "start": settings.clip_start,
        "duration": settings.clip_duration,
        "pitch": settings.pitch,
        "pitch_mode": settings.pitch_mode,
        "instrumental_volume": mix.get(
            "instrumental_volume", settings.instrumental_volume
        ),
        "backup_vocals_volume": mix.get(
            "backup_vocals_volume", settings.backup_vocals_volume
        ),
    }
    if song.netease_id:
        payload["url"] = f"https://music.163.com/song?id={song.netease_id}"
    else:
        payload["song"] = " ".join(filter(None, (song.title, song.artist)))
    if song.voice:
        payload["voice"] = song.voice
    return payload


def _job_response_error(response, message):
    request_id = response.headers.get("X-OneAPI-Request-Id") or response.headers.get(
        "X-Request-Id", ""
    )
    if _REQUEST_ID.fullmatch(request_id):
        message += f"请求 ID {request_id}。"
    _logger.warning("%s %s %s", response.method, response.url, message)
    return FlowBeeError(message)


async def _json_request(session, method, url, headers, **kwargs):
    submitting_job = method == "POST" and url == JOBS_URL
    async with session.request(
        method,
        url,
        headers=headers,
        timeout=_HTTP_TIMEOUT,
        allow_redirects=False,
        **kwargs,
    ) as response:
        if response.status in (401, 403):
            raise FlowBeeError("FlowBee API Key 无效或没有唱歌权限。")
        if response.status in (404, 405, 501) and submitting_job:
            raise FlowBeeError("FlowBee 的唱歌任务接口暂不可用。")
        if response.status == 400 and submitting_job:
            detail = await response.content.read(4096)
            if b"unknown voice" in detail.lower():
                voice = kwargs.get("json", {}).get("voice")
                requested = f"「{voice}」" if voice else ""
                raise _job_response_error(
                    response, f"FlowBee 唱歌接口返回 HTTP 400，找不到音色{requested}。"
                )
        if not 200 <= response.status < 300:
            operation = "提交" if method == "POST" else "查询"
            raise FlowBeeError(f"FlowBee {operation}返回 HTTP {response.status}。")
        try:
            data = await response.json(content_type=None)
        except ValueError as exc:
            raise FlowBeeError("FlowBee 返回了无法识别的数据。") from exc
        if not isinstance(data, dict):
            raise FlowBeeError("FlowBee 返回了无法识别的数据。")
        if submitting_job:
            job_id = data.get("id")
            if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
                raise _job_response_error(
                    response,
                    f"FlowBee 没有返回有效的任务编号（HTTP {response.status}）。"
                    "请先查看 FlowBee 的任务记录。",
                )
        return data


async def search(session, token, query, limit=5):
    params = {"query": query, "limit": limit, "source": "netease"}
    try:
        response = await _json_request(
            session,
            "POST",
            CHAT_URL,
            {"Authorization": f"Bearer {token}"},
            json={
                "model": "sing-search",
                "stream": False,
                "messages": [
                    {"role": "user", "content": json.dumps(params, ensure_ascii=False)}
                ],
            },
        )
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        raise FlowBeeError("连接 FlowBee 搜歌失败。") from exc
    try:
        content = response["choices"][0]["message"]["content"]
        block = json.loads(content) if isinstance(content, str) else content
        candidates = block["data"]
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise FlowBeeError("FlowBee 未返回有效的歌曲候选。") from exc
    if not isinstance(candidates, list):
        raise FlowBeeError("FlowBee 未返回有效的歌曲候选。")
    songs = []
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        url = candidate.get("url")
        if not isinstance(url, str) or not url.startswith("https://"):
            continue
        song_id = netease.song_id_from_url(url)
        if not song_id:
            continue
        songs.append(
            {
                "id": song_id,
                "url": f"https://music.163.com/song?id={song_id}",
                "title": str(candidate.get("title") or ""),
                "artist": str(candidate.get("artist") or ""),
                "duration_seconds": candidate.get("duration_seconds"),
            }
        )
    return songs[:limit]


async def _full_source(session, token, song):
    exact_id = song.netease_id
    title = song.title
    if exact_id:
        url = f"https://music.163.com/song?id={exact_id}"
        try:
            direct, total, trial = await asyncio.wait_for(
                netease.track(session, exact_id), 10
            )
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            pass
        else:
            if direct and trial is None and math.isfinite(total) and total > 0:
                return url, total
        recording = await netease.detail(session, exact_id)
        if recording and recording.duration > 0:
            return url, recording.duration
    else:
        title = _FULL_SONG_TITLE_ALIASES.get(title, title)

    query = " ".join(filter(None, (title, song.artist)))
    candidates = await search(session, token, query)
    recordings = None
    for candidate in candidates:
        if exact_id and candidate["id"] != exact_id:
            continue
        seconds = candidate.get("duration_seconds")
        if type(seconds) in (int, float) and 0 < seconds < math.inf:
            return candidate["url"], seconds
        if exact_id:
            continue  # Its detail was already checked above.
        if recordings is None:
            recordings = await netease.details(
                session, [item["id"] for item in candidates]
            )
        recording = recordings.get(candidate["id"])
        if recording and recording.duration > 0:
            return candidate["url"], recording.duration
    raise FlowBeeError("无法确认这首歌的原曲时长，请核对歌名、原唱或网易云链接。")


async def build_full_payload(session, token, song, settings, mix=None):
    url, seconds = await _full_source(session, token, song)
    await generation_step(
        f"网易云 {netease.song_id_from_url(url)} 的原曲时长为 {seconds:g} 秒。"
    )
    if seconds > MAX_SONG_SECONDS:
        raise FlowBeeError(
            "该原曲超过 FlowBee 的 10 分钟上限，请改为生成片段或上传完整 MP3。"
        )
    # The gateway rounds candidate lengths down to seconds. Request the last fraction too.
    duration = max(5, min(MAX_SONG_SECONDS, int(seconds) + 1))
    payload = build_payload(song, settings, mix)
    payload.pop("song", None)
    payload.update(url=url, start=0, duration=duration)
    return payload, seconds


async def _clip_start_from_lyrics(session, song_id, payload, total, timestamps):
    if not timestamps:
        return None
    if type(total) not in (int, float) or not 0 < total < math.inf:
        recording = await netease.detail(session, song_id)
        total = recording.duration if recording else 0
    return netease.select_clip_start(
        timestamps, payload["start"], payload["duration"], total
    )


async def _set_automatic_clip_start(session, token, song, payload):
    song_id = song.netease_id
    total = None
    if not song_id:
        candidates = await search(session, token, payload["song"], limit=1)
        if not candidates:
            return False
        song_id = candidates[0]["id"]
        total = candidates[0].get("duration_seconds")
    timestamps = await netease.lyric_timestamps(session, song_id)
    start = await _clip_start_from_lyrics(session, song_id, payload, total, timestamps)
    if start is None:
        return False
    payload.pop("song", None)
    payload.update(url=f"https://music.163.com/song?id={song_id}", start=start)
    return True


def _request_error_detail(error):
    if isinstance(error, aiohttp.ClientResponseError) and error.status:
        return f"HTTP {error.status}"
    if isinstance(error, asyncio.TimeoutError):
        return "请求超时"
    return type(error).__name__


async def _log_pitch_source_issue(song_id, reason):
    detail = f"网易云 {song_id} {reason}"
    await generation_step(f"{detail}。")
    return detail


async def _source_for_pitch(
    session,
    token,
    payload,
    target,
    *,
    auto_clip_start=False,
    full_seconds=None,
    ncm_dir=None,
):
    song_id = netease.song_id_from_url(payload.get("url"))
    if song_id:
        candidates = [{"id": song_id, "duration_seconds": full_seconds}]
    else:
        candidates = await search(session, token, payload["song"])
    duration = payload["duration"]
    reason = "网易云没有返回可用于音高分析的歌曲版本"
    for candidate in candidates:
        candidate_id = candidate["id"]
        try:
            source = await asyncio.wait_for(netease.playback(session, candidate_id), 10)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            reason = await _log_pitch_source_issue(
                candidate_id, f"播放接口读取失败（{_request_error_detail(exc)}）"
            )
            continue
        sizes = None
        if not source.url and source.code == -110 and ncm_dir is not None:
            await generation_step(
                f"网易云 {candidate_id} 未提供直链（code=-110），尝试 ncm-api 备用音源。"
            )
            try:
                source, sizes = await ncm_api.resolve(session, ncm_dir, candidate_id)
            except (
                netease.MusicError,
                aiohttp.ClientError,
                asyncio.TimeoutError,
                ValueError,
                OSError,
            ) as exc:
                detail = (
                    str(exc)
                    if isinstance(exc, netease.MusicError)
                    else _request_error_detail(exc)
                )
                reason = await _log_pitch_source_issue(
                    candidate_id, f"播放受限（code=-110），ncm-api 失败（{detail}）"
                )
                continue
        if not source.url:
            code = f"（接口 code={source.code}）" if source.code is not None else ""
            reason = await _log_pitch_source_issue(
                candidate_id, f"播放接口未返回音频直链{code}"
            )
            continue

        total = source.duration
        if not 0 < total < math.inf:
            total = candidate.get("duration_seconds")
            if type(total) not in (int, float) or not 0 < total < math.inf:
                total = 0
        if source.trial is not None:
            if full_seconds is not None:
                reason = await _log_pitch_source_issue(
                    candidate_id, "只提供试听，无法分析整首"
                )
                continue
            # A preview must share the time origin used when FlowBee has the full track.
            preview_start, preview_end = source.trial
            total = min(total, preview_end) if total else preview_end
            if preview_start != 0 or total < duration:
                reason = await _log_pitch_source_issue(
                    candidate_id,
                    f"试听范围 {preview_start:g}–{preview_end:g} 秒，无法覆盖生成区间",
                )
                continue
        if 0 < total < 5:
            reason = await _log_pitch_source_issue(
                candidate_id, f"可用音频只有 {total:g} 秒"
            )
            continue

        start = payload["start"]
        timestamps = None
        if auto_clip_start:
            timestamps = await netease.lyric_timestamps(session, candidate_id)
            selected = await _clip_start_from_lyrics(
                session, candidate_id, payload, total, timestamps
            )
            if selected is not None:
                start = selected
            elif timestamps:
                reason = await _log_pitch_source_issue(
                    candidate_id, "可用音频内没有歌词时间标记"
                )
                continue
        clamped = netease.clamp_start(start, duration, total)
        if source.trial is not None and start != clamped:
            reason = await _log_pitch_source_issue(
                candidate_id,
                f"试听只有 {total:g} 秒，无法对齐所选的 {start}–{start + duration} 秒",
            )
            continue
        if (
            not auto_clip_start
            and not song_id
            and await netease.window_has_lyrics(
                session, candidate_id, clamped, duration, untimed_is_unknown=True
            )
            is False
        ):
            reason = await _log_pitch_source_issue(
                candidate_id, "指定片段内没有歌词时间标记"
            )
            continue
        try:
            options = {} if sizes is None else {"verified_sizes": sizes}
            size = await asyncio.wait_for(
                netease.download_audio(session, source.url, target, **options), 45
            )
        except (netease.MusicError, asyncio.TimeoutError) as exc:
            detail = (
                str(exc).rstrip("。")
                if isinstance(exc, netease.MusicError) and exc.__cause__ is None
                else _request_error_detail(exc.__cause__ or exc)
            )
            origin = "ncm-api 备用" if sizes is not None else ""
            reason = await _log_pitch_source_issue(
                candidate_id, f"{origin}音频下载失败（{detail}）"
            )
            continue
        if sizes is not None:
            await generation_step(
                f"网易云 {candidate_id} 已通过 ncm-api 获取原唱（{sizes[size]}），文件大小与原曲一致。"
            )
        starts = [clamped]
        if auto_clip_start and not timestamps:
            await generation_step(
                f"网易云 {candidate_id} 无歌词时间轴，按参考起点分析原唱音频。"
            )
            if total > duration:
                offset = duration // 2
                latest = netease.clamp_start(CLIP_START_MAX, duration, total)
                nearby = {
                    max(0, clamped - offset),
                    min(latest, clamped + offset),
                }
                nearby.discard(clamped)
                starts.extend(
                    sorted(nearby, key=lambda point: (abs(point - clamped), point))
                )
        return candidate_id, starts, total
    raise PitchError(reason)


async def _set_automatic_pitch(
    session, token, song, settings, payload, analyzer, *, auto_clip_start, full_seconds
):
    voice_range = settings.flowbee_vocal_range(song.voice)
    if not all(voice_range):
        raise PitchError("该 FlowBee 音色没有配置擅长音域")
    if analyzer is None:
        raise PitchError("本地音高分析不可用")
    duration = payload["duration"]
    try:
        with tempfile.TemporaryDirectory(prefix="astrbot-song-pitch-") as work:
            original = Path(work) / "source.mp3"
            song_id, starts, total = await asyncio.wait_for(
                _source_for_pitch(
                    session,
                    token,
                    payload,
                    original,
                    auto_clip_start=auto_clip_start,
                    full_seconds=full_seconds,
                    ncm_dir=analyzer.ncm_api_dir,
                ),
                75,
            )
            for index, start in enumerate(starts):
                expected = min(duration, total - start) if total else duration
                await generation_step(
                    f"分析网易云 {song_id} 的 {start}–{start + expected:g} 秒原唱。"
                )
                try:
                    result = await analyzer.analyze(
                        original,
                        voice_range,
                        start=start,
                        duration=duration,
                        expected=expected,
                    )
                except InsufficientPitch as exc:
                    await generation_step(f"{exc}。")
                    if index == len(starts) - 1:
                        raise
                else:
                    break
    except FlowBeeError as exc:
        detail = (
            _request_error_detail(exc.__cause__)
            if exc.__cause__
            else str(exc).rstrip("。")
        )
        raise PitchError(f"FlowBee 搜歌失败（{detail}）") from exc
    except asyncio.TimeoutError:
        raise PitchError("查找和下载原唱音频超过 75 秒") from None
    except OSError as exc:
        raise PitchError(f"暂存原唱音频失败（{type(exc).__name__}）") from exc
    payload.pop("song", None)
    payload.update(
        url=f"https://music.163.com/song?id={song_id}",
        start=start,
        pitch=result.semitones,
        pitch_mode="no-change",
    )
    return result


async def _wait_for_result(session, headers, payload):
    job = await _json_request(session, "POST", JOBS_URL, headers, json=payload)
    job_id = job["id"]
    await generation_step(f"已提交 FlowBee 任务 {job_id}。")
    states = {
        "queued": "排队中",
        "pending": "等待处理",
        "running": "生成中",
        "processing": "处理中",
        "succeeded": "生成成功",
        "failed": "生成失败",
        "canceled": "已取消",
        "cancelled": "已取消",
        "expired": "已过期",
    }
    previous = None
    while True:
        status = job.get("status")
        label = states.get(status) if isinstance(status, str) else None
        if label and label != previous:
            await generation_step(f"FlowBee 任务状态为{label}。")
            previous = label
        if status == "succeeded":
            return job
        if status in ("failed", "canceled", "cancelled", "expired"):
            raise FlowBeeError(f"FlowBee 生成未完成，可在 FlowBee 查看任务 {job_id}。")
        await asyncio.sleep(POLL_SECONDS)
        job = await _json_request(session, "GET", f"{JOBS_URL}/{job_id}", headers)


async def _download(session, url):
    if not isinstance(url, str):
        raise FlowBeeError("FlowBee 没有返回可下载的 MP3。")
    try:
        location = urlsplit(url)
        if location.scheme != "https" or not location.hostname or location.username:
            raise ValueError
    except ValueError as exc:
        raise FlowBeeError("FlowBee 返回的 MP3 地址无效。") from exc

    audio = bytearray()
    async with session.get(
        url, timeout=_AUDIO_TIMEOUT, allow_redirects=False
    ) as response:
        if response.status != 200:
            raise FlowBeeError(f"下载 FlowBee 音频失败（HTTP {response.status}）。")
        async for chunk in response.content.iter_chunked(65536):
            audio.extend(chunk)
            if len(audio) > MAX_STORED_AUDIO_BYTES:
                raise FlowBeeError("FlowBee 生成的 MP3 超过 50 MiB 容量限制。")
    if not audio:
        raise FlowBeeError("FlowBee 生成的 MP3 为空。")
    return audio


async def generate(session, token, song, settings, mix=None, *, analyzer=None):
    auto_clip_start = settings.auto_clip_start and not settings.full_song
    if settings.full_song:
        await generation_step("正在查找原曲并确认整首时长。")
        payload, expected_seconds = await build_full_payload(
            session, token, song, settings, mix
        )
    else:
        payload, expected_seconds = build_payload(song, settings, mix), None
    pitch_result = PitchResult(manual_shift(settings))
    if settings.auto_pitch:
        await generation_step("正在分析原唱音高。")
        try:
            pitch_result = await _set_automatic_pitch(
                session,
                token,
                song,
                settings,
                payload,
                analyzer,
                auto_clip_start=auto_clip_start,
                full_seconds=expected_seconds,
            )
        except PitchError as exc:
            _logger.warning("FlowBee 自动移调回退（%s）", exc)
            pitch_result = pitch_result.fallback(str(exc))
    if auto_clip_start and pitch_result.mode != "auto":
        await generation_step("正在根据歌词时间轴选择翻唱片段。")
        clip_selected = False
        try:
            clip_selected = await asyncio.wait_for(
                _set_automatic_clip_start(session, token, song, payload), 12
            )
        except (FlowBeeError, asyncio.TimeoutError):
            pass
        if not clip_selected:
            await generation_step("未能从歌词自动选段，使用设置中的参考起点。")
    await generation_step(
        f"生成区间从第 {payload['start']} 秒开始，时长 {payload['duration']} 秒。"
    )
    await generation_step(pitch_result.label())
    headers = {"Authorization": f"Bearer {token}"}
    try:
        await generation_step("正在向 FlowBee 提交生成请求。")
        result = await asyncio.wait_for(
            _wait_for_result(session, headers, payload),
            settings.prediction_timeout_seconds,
        )
        await generation_step("正在下载 FlowBee 返回的 MP3。")
        audio = await _download(session, result.get("audio_url"))
    except asyncio.TimeoutError as exc:
        raise FlowBeeError("等待 FlowBee 超时，请先在 FlowBee 确认任务结果。") from exc
    except aiohttp.ClientError as exc:
        raise FlowBeeError("与 FlowBee 的连接中断，请先确认任务状态。") from exc
    title = result.get("title")
    title = title.strip() if isinstance(title, str) else ""
    seconds = result.get("duration_seconds")
    return RenderedSong(
        audio=audio,
        title=title or song.title,
        artist=str(result.get("artist") or song.artist),
        seconds=seconds
        if type(seconds) is int and seconds > 0
        else payload["duration"],
        expected_seconds=expected_seconds,
        title_from_query=not bool(title),
        netease_id=netease.song_id_from_url(payload.get("url")) or "",
        pitch_result=pitch_result,
    )
