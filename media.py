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


async def validate_mp3(source: Path, timeout=30, *, expected_seconds=None):
    """Decode MP3 and, for complete tracks, compare playback length to the source."""
    exe = ffmpeg_path()
    if not exe:
        raise MediaError("服务器未安装 ffmpeg，无法校验 MP3。")
    progress = ("-progress", "pipe:1") if expected_seconds is not None else ()
    process = await asyncio.create_subprocess_exec(
        exe,
        "-nostdin",
        "-loglevel",
        "error",
        *progress,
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
        stdout=asyncio.subprocess.PIPE if progress else asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    stdout, _ = await _communicate(process, timeout, "校验 MP3 超时。")
    if process.returncode != 0:
        raise MediaError("无法读取该 MP3 音频。")
    if expected_seconds is not None:
        prefix = b"out_time_us="
        elapsed = [
            line.removeprefix(prefix)
            for line in stdout.splitlines()
            if line.startswith(prefix)
        ]
        duration = (
            max((int(value) for value in elapsed if value.isdigit()), default=0) / 1e6
        )
        # Source catalogs round their duration, and an encoder can trim frame padding.
        if not duration or duration + 2 < expected_seconds:
            raise MediaError(
                "音频比原曲短，可能只取得试听片段。请选择有完整音源的歌曲。"
            )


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


async def decode_for_pitch(source: Path, start: int, duration: int):
    """Read the render window as 16 kHz mono float PCM for RMVPE."""
    exe = ffmpeg_path()
    if not exe:
        raise MediaError("服务器未安装 ffmpeg，无法分析原唱。")
    process = await asyncio.create_subprocess_exec(
        exe,
        "-nostdin",
        "-loglevel",
        "error",
        "-protocol_whitelist",
        "file",
        "-ss",
        str(start),
        "-i",
        str(source),
        "-t",
        str(duration),
        "-map",
        "0:a:0",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-f",
        "f32le",
        "pipe:1",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    audio, _ = await _communicate(process, 30, "读取原唱音频超时。")
    if process.returncode:
        raise MediaError(f"ffmpeg 解码原唱失败（退出码 {process.returncode}）。")
    if not audio:
        raise MediaError("ffmpeg 未从原唱解码出片段音频。")
    return audio


async def _voice_conversion(target, *args):
    exe = ffmpeg_path()
    if not exe:
        raise MediaError("服务器未安装 ffmpeg，无法处理跑调清唱。")
    process = await asyncio.create_subprocess_exec(
        exe,
        "-nostdin",
        "-loglevel",
        "error",
        "-xerror",
        "-protocol_whitelist",
        "file",
        *args,
        str(target),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await _communicate(process, 90, "处理跑调音频超时。")
    if process.returncode or not target.is_file() or not target.stat().st_size:
        raise MediaError("转换跑调清唱失败，请检查 ffmpeg 的 MP3 支持。")


async def detune_pcm(source, target, rate, duration):
    await _voice_conversion(
        target,
        "-f",
        "mp3",
        "-i",
        str(source),
        "-map",
        "0:a:0",
        "-t",
        str(duration),
        "-ac",
        "1",
        "-ar",
        str(rate),
        "-f",
        "f32le",
    )


async def encode_detuned(source, target, rate, gain):
    await _voice_conversion(
        target,
        "-f",
        "f32le",
        "-ar",
        str(rate),
        "-ac",
        "1",
        "-i",
        str(source),
        "-af",
        f"volume={gain:.8f}",
        "-ar",
        "48000",
        "-c:a",
        "libmp3lame",
        "-b:a",
        "160k",
    )
