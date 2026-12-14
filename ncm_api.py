"""Optional, isolated ncm-api resolver for FlowBee's local pitch analysis."""

import asyncio
import json
import os
import re
import shutil
import tempfile
from contextlib import suppress
from pathlib import Path

from . import netease

_WORKER = Path(__file__).resolve().parent / "assets" / "ncm_resolve.cjs"
_CDN = re.compile(r"https?://[a-z0-9-]+\.music\.126\.net/[!-~]{1,4096}")
_QUALITIES = ("hMusic", "mMusic", "lMusic", "bMusic", "sqMusic", "hrMusic")


async def _resolve_url(directory, song_id):
    node = shutil.which("node")
    modules = directory.resolve() / "node_modules"
    if not node or not (modules / "@neteasecloudmusicapienhanced" / "api").is_dir():
        raise netease.MusicError("未安装 Node.js 或 ncm-api")
    # Do not inherit bot credentials, NODE_OPTIONS, proxies or user cookies.
    with tempfile.TemporaryDirectory(prefix="song-ncm-") as tmp:
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
        env.update(
            HOME=tmp,
            USERPROFILE=tmp,
            TMP=tmp,
            TEMP=tmp,
            TMPDIR=tmp,
            DISABLE_FLAC="true",
            DOTENV_CONFIG_QUIET="true",
            LOG_LEVEL="silent",
        )
        process = await asyncio.create_subprocess_exec(
            node,
            "--permission",
            f"--allow-fs-read={modules}",
            f"--allow-fs-read={_WORKER}",
            f"--allow-fs-read={tmp}",
            f"--allow-fs-write={tmp}",
            str(_WORKER),
            song_id,
            cwd=modules.parent,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            output, _ = await asyncio.wait_for(process.communicate(), 12)
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
    # A provider may write its own log records directly to stdout.
    _, marker, data = output.rpartition(b"\nSONG_SOURCE ")
    if process.returncode or not marker or len(data) > 8192:
        raise netease.MusicError("未取得完整音源")
    result = json.loads(data)
    if not isinstance(result, dict) or result.get("id") != song_id:
        raise netease.MusicError("返回的歌曲 ID 不匹配")
    url = result.get("url")
    if not isinstance(url, str) or not _CDN.fullmatch(url):
        raise netease.MusicError("音源不在网易云音乐 CDN")
    return "https://" + url.split("://", 1)[1]


async def resolve(session, directory, song_id):
    """Require a complete file listed for this exact ID, even for clip analysis."""
    if not re.fullmatch(r"[0-9]{1,20}", song_id):
        raise netease.MusicError("无效的歌曲 ID")
    url = await _resolve_url(directory, song_id)
    rows = await netease.detail_rows(session, [int(song_id)])
    row = next(
        (r for r in rows if isinstance(r, dict) and str(r.get("id")) == song_id), {}
    )
    # ncm-api may label MP3 as FLAC and omit the actual duration. Verify
    # against NetEase's own list of encodings before accepting a match.
    sizes = {}
    for key in _QUALITIES:
        file = row.get(key)
        if not isinstance(file, dict):
            continue
        size = file.get("size")
        if type(size) is int and 0 < size <= netease.MAX_SOURCE_BYTES:
            bitrate = file.get("bitrate")
            quality = "FLAC" if key in ("sqMusic", "hrMusic") else "MP3"
            if quality == "MP3" and type(bitrate) is int and bitrate > 0:
                quality = f"{bitrate // 1000} kbps MP3"
            sizes[size] = quality
    duration = row.get("duration") or row.get("dt")
    if type(duration) is not int or duration <= 0 or not sizes:
        raise netease.MusicError("无法核实原曲时长或文件大小")
    return netease.Playback(url, duration / 1000, None), sizes
