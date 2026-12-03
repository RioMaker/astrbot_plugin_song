"""FFmpeg operations for source clips and imported audio."""

import asyncio
import shutil
from contextlib import suppress
from pathlib import Path


class MediaError(Exception):
    pass


def ffmpeg_path():
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg
    except ImportError:
        return None
    try:
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


async def _communicate(process, timeout, error):
    try:
        return await asyncio.wait_for(process.communicate(), timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        with suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise MediaError(error) from None


async def validate_mp3(source: Path, timeout=30):
    """Decode the uploaded MP3 before making it visible in the catalog."""
    exe = ffmpeg_path()
    if not exe:
        raise MediaError("服务器未安装 ffmpeg，无法校验 MP3。")
    process = await asyncio.create_subprocess_exec(
        exe,
        "-nostdin",
        "-loglevel",
        "error",
        "-xerror",
        "-protocol_whitelist",
        "file",
        "-f",
        "mp3",
        "-i",
        str(source),
        "-map",
        "0:a:0",
        "-f",
        "null",
        "-",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await _communicate(process, timeout, "校验 MP3 超时。")
    if process.returncode != 0:
        raise MediaError("无法读取该 MP3，请重新导出音频后再上传。")


async def trim(source: Path, target: Path, start: int, duration: int, timeout=180):
    """Cut a stereo PCM wav clip; the source is already lossy, so no re-encode."""
    exe = ffmpeg_path()
    if not exe:
        raise MediaError("服务器未安装 ffmpeg，请先安装并加入 PATH。")
    process = await asyncio.create_subprocess_exec(
        exe,
        "-y",
        "-loglevel",
        "error",
        "-ss",
        str(start),
        "-t",
        str(duration),
        "-i",
        str(source),
        "-vn",
        "-ac",
        "2",
        "-c:a",
        "pcm_s16le",
        str(target),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await _communicate(process, timeout, "截取歌曲片段超时。")
    if process.returncode != 0 or not target.exists() or target.stat().st_size < 1024:
        detail = stderr.decode("utf-8", "replace").strip()[-200:]
        raise MediaError(f"截取歌曲片段失败：{detail or '未知错误'}")
