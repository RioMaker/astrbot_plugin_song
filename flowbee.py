"""Submit an explicitly requested preload to FlowBee and fetch its MP3."""

import asyncio
import json
import math
import os
import re
from urllib.parse import urlsplit

import aiohttp

from . import netease
from .library import MAX_STORED_AUDIO_BYTES

KEY_ENV = "FLOWBEE_API_KEY"
JOBS_URL = "https://flowbee.top/sing/v1/jobs"
CHAT_URL = "https://flowbee.top/v1/chat/completions"
POLL_SECONDS = 3
MAX_SONG_SECONDS = 600
_JOB_ID = re.compile(r"job_[a-zA-Z0-9_-]{1,124}")
_HTTP_TIMEOUT = aiohttp.ClientTimeout(total=30, connect=15)
_AUDIO_TIMEOUT = aiohttp.ClientTimeout(total=120, connect=15)


class FlowBeeError(Exception):
    """An error safe to present in the admin page."""


def api_key():
    return os.environ.get(KEY_ENV, "").strip()


def build_payload(song, settings):
    payload = {
        "model": "sing-song",
        "start": settings.clip_start,
        "duration": settings.clip_duration,
        "pitch": settings.pitch,
        "pitch_mode": settings.pitch_mode,
        "instrumental_volume": settings.instrumental_volume,
        "backup_vocals_volume": settings.backup_vocals_volume,
    }
    if song.netease_id:
        payload["url"] = f"https://music.163.com/song?id={song.netease_id}"
    else:
        payload["song"] = " ".join(filter(None, (song.title, song.artist)))
    if song.voice:
        payload["voice"] = song.voice
    return payload


async def _json_request(session, method, url, headers, **kwargs):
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
        if response.status in (404, 405, 501) and url == JOBS_URL:
            raise FlowBeeError("FlowBee 的预生成任务接口不可用，可上传已生成的 MP3。")
        if not 200 <= response.status < 300:
            operation = "提交" if method == "POST" else "查询"
            raise FlowBeeError(f"FlowBee {operation}返回 HTTP {response.status}。")
        try:
            data = await response.json(content_type=None)
        except ValueError as exc:
            raise FlowBeeError("FlowBee 返回了无法识别的数据。") from exc
        if not isinstance(data, dict):
            raise FlowBeeError("FlowBee 返回了无法识别的数据。")
        return data


async def _full_source(session, token, song):
    exact_id = song.netease_id
    if exact_id:
        try:
            direct, total, trial = await asyncio.wait_for(
                netease.track(session, exact_id), 10
            )
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            pass
        else:
            if direct and trial is None and math.isfinite(total) and total > 0:
                return f"https://music.163.com/song?id={exact_id}", total

    search = {"query": " ".join(filter(None, (song.title, song.artist))), "limit": 5}
    if exact_id:
        search["source"] = "netease"
    response = await _json_request(
        session,
        "POST",
        CHAT_URL,
        {"Authorization": f"Bearer {token}"},
        json={
            "model": "sing-search",
            "stream": False,
            "messages": [
                {"role": "user", "content": json.dumps(search, ensure_ascii=False)}
            ],
        },
    )
    try:
        content = response["choices"][0]["message"]["content"]
        block = json.loads(content) if isinstance(content, str) else content
        candidates = block["data"]
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise FlowBeeError("FlowBee 未返回歌曲候选，无法确认原曲时长。") from exc
    for candidate in candidates if isinstance(candidates, list) else []:
        if not isinstance(candidate, dict):
            continue
        url = candidate.get("url")
        if not isinstance(url, str) or not url.startswith("https://"):
            continue
        if exact_id and netease.song_id_from_url(url) != exact_id:
            continue
        seconds = candidate.get("duration_seconds")
        if type(seconds) in (int, float) and 0 < seconds < float("inf"):
            return url, seconds
        break
    raise FlowBeeError("无法确认这首歌的原曲时长，请核对歌名、原唱或网易云链接。")


async def build_full_payload(session, token, song, settings):
    try:
        url, seconds = await _full_source(session, token, song)
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        raise FlowBeeError("连接 FlowBee 搜歌失败，未提交整首生成任务。") from exc
    if seconds > MAX_SONG_SECONDS:
        raise FlowBeeError(
            "该原曲超过 FlowBee 的 10 分钟上限，请改为生成片段或上传完整 MP3。"
        )
    # The gateway rounds candidate lengths down to seconds. Request the last fraction too.
    duration = max(5, min(MAX_SONG_SECONDS, int(seconds) + 1))
    payload = build_payload(song, settings)
    payload.pop("song", None)
    payload.update(url=url, start=0, duration=duration)
    return payload, seconds


async def _wait_for_audio(session, headers, payload):
    job = await _json_request(session, "POST", JOBS_URL, headers, json=payload)
    job_id = job.get("id")
    if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
        raise FlowBeeError("FlowBee 没有返回有效的任务编号。")
    while True:
        status = job.get("status")
        if status == "succeeded":
            return job.get("audio_url")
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
                raise FlowBeeError("FlowBee 生成的 MP3 超过歌库的 50 MiB 容量限制。")
    if not audio:
        raise FlowBeeError("FlowBee 生成的 MP3 为空。")
    return audio


async def generate(session, token, payload, timeout):
    headers = {"Authorization": f"Bearer {token}"}
    try:
        url = await asyncio.wait_for(
            _wait_for_audio(session, headers, payload), timeout
        )
        return await _download(session, url)
    except asyncio.TimeoutError as exc:
        raise FlowBeeError("等待 FlowBee 超时，请先在 FlowBee 确认任务结果。") from exc
    except aiohttp.ClientError as exc:
        raise FlowBeeError("与 FlowBee 的连接中断，请先确认任务状态。") from exc
