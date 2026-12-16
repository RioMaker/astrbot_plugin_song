"""Estimate the lead vocal register with RMVPE and choose a whole-mix shift."""

import asyncio
import errno
import hashlib
import logging
import tempfile
import threading
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISREG
from time import monotonic
from urllib.parse import urlsplit

import aiohttp

from . import media
from .settings import PITCH_MAX, PITCH_MIN, PITCH_OFFSETS, PLUGIN_NAME, note_number

# The CPU ONNX export linked by RVC-WebUI, pinned to its published revision.
_MODEL_URLS = (
    "https://huggingface.co/lj1995/VoiceConversionWebUI/resolve/"
    "e6d0c1a17da07c33557852f9dfa2bd44cc75737d/rmvpe.onnx",
    "https://modelscope.cn/models/licyks/rvc-model/resolve/"
    "c443c93cffbeb98680f79607eaa9a2ff468cc450/rmvpe/rmvpe.onnx",
)
_MODEL_BYTES = 361688443
_MODEL_SHA256 = "5370e71ac80af8b4b7c793d27efd51fd8bf962de3a7ede0766dac0befa3660fd"
_MODEL_DOWNLOAD = aiohttp.ClientTimeout(total=20 * 60, connect=15, sock_read=45)
_SAMPLE_RATE = 16000
_FFT_SIZE = 1024
_HOP = 160
_MEL_BANDS = 128
_CHUNK_FRAMES = 1200
_CONTEXT_FRAMES = 48
_CONFIDENCE = 0.25
_MIN_NOTE_FRAMES = 10
_logger = logging.getLogger(f"astrbot.plugin.{PLUGIN_NAME}")


class PitchError(Exception):
    """An unavailable or unreliable automatic analysis."""


class InsufficientPitch(PitchError):
    """The analyzed window has too little reliable pitch data."""


class PitchModelBusy(PitchError):
    """The model cannot be changed while it is being prepared or used."""


@dataclass(frozen=True)
class PitchResult:
    semitones: int
    mode: str = "manual"
    detail: str = ""

    @classmethod
    def from_metadata(cls, value):
        if not isinstance(value, dict):
            return None
        semitones, mode, detail = (
            value.get("semitones"),
            value.get("mode"),
            value.get("detail", ""),
        )
        if (
            type(semitones) is int
            and PITCH_MIN <= semitones <= PITCH_MAX
            and mode in ("auto", "manual", "fallback")
            and isinstance(detail, str)
            and len(detail) <= 100
        ):
            return cls(semitones, mode, detail)
        return None

    def fallback(self, reason):
        return PitchResult(self.semitones, "fallback", reason)

    def label(self):
        shift = f"{self.semitones:+d}" if self.semitones else "0"
        mode = {"auto": "自动", "manual": "手动", "fallback": "回退手动"}[self.mode]
        detail = f"，{self.detail}" if self.detail else ""
        return f"实际移调 {shift} 半音（{mode}{detail}）"


def manual_shift(settings, voice_shift=0):
    shift = settings.pitch + PITCH_OFFSETS.get(settings.pitch_mode, 0) + voice_shift
    return max(PITCH_MIN, min(PITCH_MAX, shift))


def choose_shift(notes, vocal_range):
    """Minimize time and distance outside the range, then minimize transposition."""
    low, high = map(note_number, vocal_range)

    def score(shift):
        overflow = sum(
            count * max(low - (note + shift), (note + shift) - high, 0) ** 2
            for note, count in notes.items()
        )
        return overflow, abs(shift), shift

    shift = min(range(PITCH_MIN, PITCH_MAX + 1), key=score)
    detail = "部分持续音仍超出擅长音域" if score(shift)[0] else ""
    return PitchResult(shift, "auto", detail)


def _lead_register(notes):
    """Exclude short sections far from the main register, often bass or octave errors."""
    ordered = sorted(notes.items())
    if not ordered:
        return notes
    total = sum(notes.values())
    cumulative = 0
    lower = upper = None
    for note, count in ordered:
        cumulative += count
        if lower is None and cumulative >= total * 0.15:
            lower = note - 7
        if cumulative >= total * 0.85:
            upper = note + 7
            break
    substantial = max(200, total * 0.10)
    if sum(count for note, count in ordered if note < lower) >= substantial:
        lower = ordered[0][0]
    if sum(count for note, count in ordered if note > upper) >= substantial:
        upper = ordered[-1][0]
    return Counter({note: count for note, count in ordered if lower <= note <= upper})


def _verified_model(path):
    if not path.is_file() or path.stat().st_size != _MODEL_BYTES:
        return False
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest() == _MODEL_SHA256


async def _download_model(session, url, path, report_progress):
    digest = hashlib.sha256()
    size = 0
    report_progress(size)
    with path.open("wb") as stream:
        async with session.get(url) as response:
            response.raise_for_status()
            async for chunk in response.content.iter_chunked(256 * 1024):
                size += len(chunk)
                if size > _MODEL_BYTES:
                    raise PitchError("音高分析模型大小校验失败")
                stream.write(chunk)
                digest.update(chunk)
                report_progress(size)
    if size != _MODEL_BYTES or digest.hexdigest() != _MODEL_SHA256:
        raise PitchError("音高分析模型校验失败")


async def _fetch_weights(path, report_progress):
    # Public weights can use the host's proxy without changing provider sessions.
    async with aiohttp.ClientSession(
        trust_env=True, timeout=_MODEL_DOWNLOAD
    ) as session:
        for url in _MODEL_URLS:
            try:
                await _download_model(session, url, path, report_progress)
            except aiohttp.ClientResponseError as exc:
                reason = f"音高分析模型下载失败（HTTP {exc.status}）"
            except asyncio.TimeoutError:
                reason = "音高分析模型下载超时"
            except aiohttp.ClientError as exc:
                reason = "音高分析模型下载连接失败"
                _logger.debug("RMVPE 网络异常类型 %s", type(exc).__name__)
            except PitchError as exc:
                reason = str(exc)
            else:
                return
            _logger.warning("%s，来源 %s", reason, urlsplit(url).hostname)
    raise PitchError(f"{reason}，可手动放置 rmvpe.onnx")


class PitchAnalyzer:
    def __init__(self, data_dir):
        self.model_path = data_dir / "rmvpe.onnx"
        self.ncm_api_dir = data_dir / "ncm-api"
        self._lock = asyncio.Lock()
        self._rmvpe = None
        self._download_task = None
        self._preparing_model = False
        self._downloaded_bytes = None
        self._model_error = ""

    def model_status(self):
        cached_bytes = None
        error = self._model_error
        try:
            cached = self.model_path.stat()
            if S_ISREG(cached.st_mode):
                cached_bytes = cached.st_size
            else:
                error = "音高分析模型缓存路径指向了非文件对象"
        except FileNotFoundError:
            pass
        except OSError:
            error = "无法读取音高分析模型缓存状态"
        if self._downloaded_bytes is not None:
            activity = "downloading"
        elif self._preparing_model or self._download_running():
            activity = "checking"
        elif self._lock.locked():
            activity = "analyzing"
        else:
            activity = ""
        return {
            "size_bytes": _MODEL_BYTES,
            "cached_bytes": cached_bytes,
            "activity": activity,
            "downloaded_bytes": self._downloaded_bytes,
            "error": error,
        }

    def _download_running(self):
        return self._download_task is not None and not self._download_task.done()

    def start_model_download(self):
        if self._download_running() or self._preparing_model:
            return
        if self._lock.locked():
            raise PitchModelBusy("正在分析原唱音高，请等分析结束后再下载模型。")
        self._model_error = ""
        self._download_task = asyncio.create_task(self._prepare_model())

    async def _prepare_model(self):
        try:
            async with self._lock:
                await self._ensure_weights()
        except PitchError:
            # _ensure_weights records the reason for the management page.
            pass
        except Exception as exc:
            _logger.warning("RMVPE 后台准备失败（%s）", type(exc).__name__)
            self._model_error = "音高分析模型准备失败，请查看 AstrBot 日志"

    def delete_model(self):
        if self._lock.locked() or self._download_running():
            raise PitchModelBusy("模型正在准备或分析原唱，请等当前操作结束后再删除。")
        self._rmvpe = None
        try:
            self.model_path.unlink(missing_ok=True)
        except OSError as exc:
            raise self._cache_error(exc) from exc
        self._model_error = ""

    async def close(self):
        if self._download_running():
            self._download_task.cancel()
            await asyncio.gather(self._download_task, return_exceptions=True)

    def _report_download(self, size):
        self._downloaded_bytes = size

    async def _ensure_weights(self):
        self._model_error = ""
        self._preparing_model = True
        try:
            if await asyncio.to_thread(_verified_model, self.model_path):
                return
            self.model_path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=self.model_path.parent) as work:
                path = Path(work) / self.model_path.name
                await _fetch_weights(path, self._report_download)
                path.replace(self.model_path)
        except PitchError as exc:
            self._model_error = str(exc)
            raise
        except OSError as exc:
            error = self._cache_error(exc)
            self._model_error = str(error)
            raise error from exc
        finally:
            self._preparing_model = False
            self._downloaded_bytes = None

    def _cache_error(self, exc):
        _logger.warning("无法读写 RMVPE 缓存 %s：%s", self.model_path, exc)
        if exc.errno == errno.ENOSPC:
            return PitchError("音高分析模型缓存磁盘空间不足")
        if exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
            return PitchError("音高分析模型缓存无法读写，请检查目录权限")
        return PitchError("音高分析模型缓存读写失败，请检查缓存路径")

    async def _load_model(self):
        if self._rmvpe is None:
            await self._ensure_weights()
            self._rmvpe = await asyncio.to_thread(_Rmvpe, self.model_path)

    async def prepare_detune(self):
        """Fail before paying for a cover if local pitch detection is unavailable."""
        async with self._lock:
            try:
                await self._load_model()
            except PitchError:
                raise
            except Exception as exc:
                raise PitchError(f"无法加载 RMVPE（{type(exc).__name__}）") from exc

    async def _extract(self, path, start, duration, expected, *, contour=False):
        async with self._lock:
            try:
                pcm = await media.decode_for_pitch(path, start, duration)
                decoded_seconds = len(pcm) / (4 * _SAMPLE_RATE)
                if decoded_seconds < expected - 2:
                    raise PitchError(
                        f"原唱片段只解码出 {decoded_seconds:g} 秒，需要 {expected:g} 秒音频"
                    )
                await self._load_model()
                cancel = threading.Event()
                extract = self._rmvpe.contour if contour else self._rmvpe.notes
                work = asyncio.create_task(asyncio.to_thread(extract, pcm, cancel))
                try:
                    return await asyncio.shield(work), len(pcm) // (4 * _HOP)
                except asyncio.CancelledError:
                    cancel.set()
                    await asyncio.gather(work, return_exceptions=True)
                    raise
            except PitchError:
                raise
            except media.MediaError as exc:
                raise PitchError(str(exc).rstrip("。")) from exc
            except ImportError as exc:
                raise PitchError(
                    f"无法加载音高分析依赖（{type(exc).__name__}）"
                ) from exc
            except Exception as exc:
                _logger.warning("RMVPE 运行失败（%s）", type(exc).__name__)
                raise PitchError(f"RMVPE 音高分析失败（{type(exc).__name__}）") from exc

    async def vocal_contour(self, path, duration):
        contour, _ = await self._extract(path, 0, duration, 0, contour=True)
        return contour

    async def analyze(self, path, vocal_range, *, start, duration, expected):
        notes, total = await self._extract(path, start, duration, expected)
        frames = sum(notes.values())
        minimum = max(100, total * 0.035)
        if frames < minimum:
            frame_seconds = _HOP / _SAMPLE_RATE
            raise InsufficientPitch(
                f"{start:g}–{start + expected:g} 秒内检出 {frames * frame_seconds:.2f} 秒"
                f"可靠音高，至少需要 {minimum * frame_seconds:.2f} 秒"
            )
        return choose_shift(notes, vocal_range)


class _Rmvpe:
    def __init__(self, path):
        import numpy as np
        import onnxruntime as ort

        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        options.inter_op_num_threads = 1
        options.enable_cpu_mem_arena = False
        self.session = ort.InferenceSession(
            str(path), sess_options=options, providers=["CPUExecutionProvider"]
        )
        self.input = self.session.get_inputs()[0].name
        self.np = np
        self.window = np.hanning(_FFT_SIZE + 1)[:-1].astype(np.float32)
        self.mel = self._mel_filters()

    def _mel_filters(self):
        np = self.np
        # Match RMVPE's HTK mel scale and area-normalized triangular filters.
        top, bottom = 8000, 30
        mel_hz = 2595 * np.log10(1 + np.array([bottom, top]) / 700)
        edges = 700 * (10 ** (np.linspace(*mel_hz, _MEL_BANDS + 2) / 2595) - 1)
        fft_hz = np.fft.rfftfreq(_FFT_SIZE, d=1 / _SAMPLE_RATE)
        slopes = fft_hz - edges[:, None]
        widths = np.diff(edges)[:, None]
        triangles = np.minimum(slopes[:-2] / widths[:-1], -slopes[2:] / widths[1:])
        return (
            np.maximum(triangles, 0) * (2 / (edges[2:] - edges[:-2]))[:, None]
        ).astype(np.float32)

    def _estimate(self, samples):
        np = self.np
        centered = np.pad(samples, _FFT_SIZE // 2, mode="reflect")
        frames = np.lib.stride_tricks.sliding_window_view(centered, _FFT_SIZE)[::_HOP]
        spectra = np.abs(np.fft.rfft(frames * self.window)).astype(np.float32)
        mel = np.log(np.maximum(self.mel @ spectra.T, 1e-5))
        frame_count = mel.shape[-1]
        features = np.pad(mel, ((0, 0), (0, -frame_count % 32)))
        salience = self.session.run(None, {self.input: features[None]})[0][
            0, :frame_count
        ]
        peak = salience.argmax(axis=1)
        neighbors = peak[:, None] + np.arange(-4, 5)
        bounded = neighbors.clip(0, salience.shape[1] - 1)
        weight = np.take_along_axis(salience, bounded, axis=1) * (neighbors == bounded)
        center = (weight * bounded).sum(axis=1) / weight.sum(axis=1).clip(1e-6)
        # The 360 output bins are spaced 20 cents apart from about 31.7 Hz.
        midi = 69 + 12 * np.log2(10 / 440) + (1997.3794 + 20 * center) / 100
        return np.where(salience.max(axis=1) >= _CONFIDENCE, midi, np.nan)

    def contour(self, pcm, cancel):
        np = self.np
        audio = np.frombuffer(pcm, dtype="<f4")
        frames = len(audio) // _HOP
        deadline = monotonic() + 180
        contour = []
        for start in range(0, frames, _CHUNK_FRAMES):
            if cancel.is_set() or monotonic() > deadline:
                raise PitchError("原唱音高分析超时")
            end = min(frames, start + _CHUNK_FRAMES)
            left = max(0, start - _CONTEXT_FRAMES)
            right = min(frames, end + _CONTEXT_FRAMES)
            estimate = self._estimate(audio[left * _HOP : right * _HOP])
            contour.append(estimate[start - left : end - left])
        return np.concatenate(contour) if contour else np.empty(0)

    def notes(self, pcm, cancel):
        np = self.np
        contour = self.contour(pcm, cancel)
        voiced = np.isfinite(contour)
        continuous = voiced[:-1] & voiced[1:] & (np.abs(np.diff(contour)) <= 1.5)
        segments = np.split(contour, np.flatnonzero(~continuous) + 1)
        notes = Counter()
        for segment in segments:
            if len(segment) >= _MIN_NOTE_FRAMES:
                notes.update(np.rint(segment).astype(int).tolist())
        return _lead_register(notes)
