"""Persist RVC archives assembled from files uploaded through the settings page."""

import asyncio
import time
import uuid
from contextlib import suppress
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from .settings import SettingsError, is_local_model_id

MAX_VOICE_FILE_BYTES = 100_000_000
UPLOAD_TTL_SECONDS = 24 * 3600


class VoiceFiles:
    def __init__(self, directory: Path):
        self.directory = directory
        self.staging = directory / "uploads"

    def archive(self, model_id):
        if not is_local_model_id(model_id):
            raise SettingsError("本地音色标识无效。")
        return self.directory / f"{model_id}.zip"

    async def stage(self, upload, model_id=None):
        suffix = ".pth" if model_id is None else ".index"
        if not (upload.filename or "").lower().endswith(suffix):
            raise SettingsError(f"请选择 {suffix} 文件。")
        if model_id is None:
            self.staging.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(self._prune)
            model_id = uuid.uuid4().hex
        elif not is_local_model_id(model_id) or not self._has_weights(model_id):
            raise SettingsError("找不到对应的 .pth 上传，请重新选择两个文件。", 404)

        target = self.staging / f"{model_id}{suffix}"
        temporary = target.with_suffix(f"{suffix}.part")
        try:
            try:
                size = await upload.save(temporary, max_bytes=MAX_VOICE_FILE_BYTES)
            except ValueError as exc:
                raise SettingsError("单个音色文件最多 100 MB。", 413) from exc
            if size == 0:
                raise SettingsError(f"{suffix} 文件为空，请重新选择。")
            temporary.replace(target)
        finally:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
        return model_id

    def _has_weights(self, model_id):
        return (self.staging / f"{model_id}.pth").is_file()

    def _prune(self):
        cutoff = time.time() - UPLOAD_TTL_SECONDS
        for file in self.staging.iterdir():
            with suppress(OSError):
                if file.is_file() and file.stat().st_mtime < cutoff:
                    file.unlink()

    def pack(self, model_id):
        """Build a staged ZIP. The settings save publishes it with the new reference."""
        archive = self.archive(model_id)
        if archive.is_file():
            return None
        if not self._has_weights(model_id):
            raise SettingsError("找不到上传的 .pth 文件，请重新上传音色。", 404)
        staged = self.staging / archive.name
        temporary = staged.with_suffix(f".{uuid.uuid4().hex}.part")
        weights = self.staging / f"{model_id}.pth"
        index = weights.with_suffix(".index")
        try:
            with ZipFile(temporary, "w", ZIP_DEFLATED, compresslevel=3) as package:
                package.write(weights, "voice.pth")
                if index.is_file():
                    package.write(index, "voice.index")
            if temporary.stat().st_size > MAX_VOICE_FILE_BYTES:
                raise SettingsError(
                    "音色打包后超过 100 MB。请去掉 .index 后重试，或使用模型 zip 直链。",
                    413,
                )
            temporary.replace(staged)
        finally:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
        return staged

    def clear_upload(self, model_id):
        for suffix in (".pth", ".index"):
            with suppress(OSError):
                (self.staging / f"{model_id}{suffix}").unlink(missing_ok=True)
