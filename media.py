"""ffmpeg clip extraction."""

import asyncio
import shutil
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
    try:
        _, stderr = await asyncio.wait_for(process.communicate(), timeout)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        raise MediaError("截取歌曲片段超时。") from None
    if process.returncode != 0 or not target.exists() or target.stat().st_size < 1024:
        detail = stderr.decode("utf-8", "replace").strip()[-200:]
        raise MediaError(f"截取歌曲片段失败：{detail or '未知错误'}")
