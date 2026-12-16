"""Time-varying pitch shifts on an isolated lead vocal, preserving timing and formants."""

import asyncio
import math
import mmap
import tempfile
import threading
from pathlib import Path
from time import monotonic

import numpy as np
from scipy import ndimage, signal
from scipy.interpolate import PchipInterpolator

from . import media
from .pitch import PitchError
from .request_history import generation_step

_RATE = 44100
_HOP = _RATE // 100  # RMVPE supplies one MIDI pitch estimate per 10 ms.
_MAX_SECONDS = 602  # Match the online 10-minute ceiling, allowing MP3 padding.
_PAD = 2205


def _runs(mask):
    return np.flatnonzero(np.diff(np.pad(mask.astype(np.int8), 1))).reshape(-1, 2)


def _note_edges(midi, levels):
    """Look for stable pitch changes and re-attacks inside a voiced run."""
    smooth = ndimage.median_filter(midi, size=5, mode="nearest")
    padded = np.pad(smooth, 3, mode="edge")
    change = np.abs(padded[6:] - padded[:-6])
    # A short amplitude dip can separate two syllables on the same note.
    dips = ndimage.grey_closing(levels, size=11) - levels
    score = np.maximum(change, np.maximum(0, dips - 6) / 10)
    peaks, _ = signal.find_peaks(score, height=0.62, prominence=0.32, distance=9)
    return np.r_[0, peaks[(peaks >= 6) & (peaks <= len(midi) - 6)], len(midi)]


def _deviations(edges, settings, cents, rng):
    # Reserve a fraction of the bound for smooth within-note drift. The convex
    # interpolation and Gaussian transition cannot overshoot the requested range.
    drift = settings.detune_drift_percent / 100
    values = np.empty(edges[-1])
    for start, stop in zip(edges, edges[1:]):
        length = stop - start
        center = rng.uniform(-1 + drift, 1 - drift)
        knots = np.linspace(0, length - 1, max(2, round(length / 13) + 1))
        wiggle = rng.uniform(-drift, drift, len(knots))
        values[start:stop] = center + PchipInterpolator(knots, wiggle)(
            np.arange(length)
        )
    # A Gaussian-smoothed step reaches 10–90% in about 2.56 standard deviations.
    return cents * ndimage.gaussian_filter1d(
        values, settings.detune_transition_ms / 25.6, mode="nearest"
    )


def _pitch_marks(audio, periods, check):
    """Walk both ways from a strong cycle, refining each period by correlation."""
    filtered = signal.sosfiltfilt(signal.butter(3, 2900, fs=_RATE, output="sos"), audio)
    anchor = _PAD + int(np.argmax(np.abs(filtered[_PAD:-_PAD])))

    def walk(direction):
        pos = float(anchor)
        marks = []
        while _PAD <= pos < len(audio) - _PAD:
            if len(marks) % 256 == 0:
                check()
            period = periods[round(pos) - _PAD]
            half, radius = round(period * 0.69), max(4, round(period * 0.14))
            origin = round(pos)
            estimate = direction * round(period)
            predicted = origin + estimate
            ref = filtered[origin - half : origin + half + 1]
            block = filtered[predicted - half - radius : predicted + half + radius + 1]
            energy = np.r_[0.0, np.cumsum(block * block)]
            energy = np.maximum(0, energy[len(ref) :] - energy[: -len(ref)])
            offsets = np.arange(-radius, radius + 1) + estimate
            score = np.correlate(block, ref, mode="valid") / np.sqrt(
                energy * ref.dot(ref) + 1e-15
            )
            score -= 12 * ((offsets - direction * period) / period) ** 2
            k = int(score.argmax())
            fraction = 0.0
            if 0 < k < len(score) - 1:
                curvature = 2 * score[k] - score[k - 1] - score[k + 1]
                fraction = 0.5 * (score[k + 1] - score[k - 1]) / max(curvature, 1e-12)
            pos += offsets[k] + fraction
            marks.append(pos)
        return marks

    return np.array(walk(-1)[::-1] + [anchor] + walk(1))


def _shift_run(samples, midi, deviation, check):
    """Pitch-synchronous overlap/add. Move cycles, without stretching syllables."""
    audio = np.pad(samples.astype(float), _PAD, mode="reflect")
    t = np.arange(len(samples))
    frames = np.arange(len(midi)) * _HOP + _HOP // 2
    hz = 440 * np.exp2((ndimage.gaussian_filter1d(midi, 0.55) - 69) / 12)
    periods = np.interp(t, frames, _RATE / hz)
    marks = _pitch_marks(audio, np.r_[periods, periods[-1]], check) - _PAD
    original = np.interp(t, marks, np.arange(len(marks)))
    ratio = np.exp2(np.interp(t, frames, deviation) / 1200)
    phase = (
        original[0]
        + np.r_[0.0, np.cumsum(np.diff(original) * (ratio[1:] + ratio[:-1]) / 2)]
    )
    targets = np.interp(np.arange(np.ceil(phase[0]), phase[-1]), phase, t)
    if len(targets) < 2:
        return
    sources = marks[np.rint(np.interp(targets, t, original)).astype(int)]
    periods = np.pad(np.diff(targets), 1, mode="edge")
    signal_out = np.zeros(len(samples))
    for i, (target, source) in enumerate(zip(targets, sources)):
        if i % 256 == 0:
            check()
        left, right = periods[i : i + 2]
        start = max(0, math.ceil(target - left))
        stop = min(len(samples), math.ceil(target + right))
        offset = np.arange(start, stop) - target
        window = 0.5 + 0.5 * np.cos(np.pi * offset / np.where(offset < 0, left, right))
        # Cubic fractional delay keeps upper harmonics when a mark is between samples.
        shift = math.floor(source - target)
        u = source - target - shift
        g = audio[_PAD + start + shift - 1 : _PAD + stop + shift + 2]
        a, b, c, d = g[:-3], g[1:-2], g[2:-1], g[3:]
        grain = b + 0.5 * u * (
            c - a + u * (2 * a - 5 * b + 4 * c - d + u * (3 * (b - c) + d - a))
        )
        signal_out[start:stop] += grain * window
    # Preserve the original consonants and breaths on both edges.
    ramp = np.clip(np.minimum(t, len(samples) - 1 - t) / (0.012 * _RATE), 0, 1)
    samples += (signal_out - samples) * np.sin(np.pi * ramp / 2) ** 2


def _ambience(audio, check):
    """Add a short, quiet room tail in bounded blocks, with no extra silence."""
    t = np.arange(_RATE // 2) / _RATE
    impulse = np.random.default_rng(823).normal(size=len(t))
    impulse = signal.sosfilt(
        signal.butter(2, [240, 5800], fs=_RATE, btype="bandpass", output="sos"), impulse
    )
    impulse *= np.clip((t - 0.009) / 0.016, 0, 1) ** 2 * np.exp(-6.908 * t / 0.47)
    impulse *= 0.085 / np.linalg.norm(impulse)
    # Work backwards so the overlap still contains the unprocessed vocal.
    end = len(audio)
    while end:
        check()
        start = max(0, end - 8 * _RATE)
        offset = max(0, start - len(impulse))
        wet = signal.oaconvolve(audio[offset:end], impulse)
        audio[start:end] += wet[start - offset : end - offset]
        end = start


def _transform(audio, contour, settings, cents, cancel):
    deadline = monotonic() + 240

    def check():
        if cancel.is_set() or monotonic() > deadline:
            raise PitchError("跑调处理已取消或超时")

    count = min(len(contour), len(audio) // _HOP)
    if not count:
        raise PitchError("没有可分析的清唱音频")
    midi = contour[:count]
    levels = np.empty(count)
    for start in range(0, count, 1000):
        block = audio[start * _HOP : min(start + 1000, count) * _HOP].reshape(-1, _HOP)
        levels[start : start + len(block)] = 10 * np.log10(
            np.mean(block**2, axis=1) + 1e-14
        )
    valid = np.isfinite(midi) & (midi >= 42) & (midi <= 84) & (levels > -48)
    voiced = ndimage.binary_closing(valid, structure=np.ones(3))
    voiced = ndimage.binary_opening(voiced, structure=np.ones(5))
    if np.count_nonzero(voiced) < 30:
        raise PitchError("可靠的人声音高不足，无法生成跑调清唱")
    reliable = np.flatnonzero(valid)
    pitches = np.interp(np.arange(count), reliable, midi[reliable])
    notes = 0
    rng = np.random.default_rng()
    for first, last in _runs(voiced):
        check()
        # Bound working memory even for an unusually long, uninterrupted vocal.
        for a in range(first, last, 1200):
            b = min(a + 1200, last)
            if b - a < 5:
                continue
            edges = _note_edges(pitches[a:b], levels[a:b])
            deviation = _deviations(edges, settings, cents, rng)
            samples = audio[a * _HOP - _HOP // 2 : b * _HOP - _HOP // 2]
            _shift_run(samples, pitches[a:b], deviation, check)
            notes += len(edges) - 1
    if settings.detune_reverb:
        _ambience(audio, check)
    return notes


def _render(path, contour, settings, cents, cancel):
    # Close the mapping even if a traceback retains views into the PCM file.
    with path.open("r+b") as file, mmap.mmap(file.fileno(), 0) as mapping:
        audio = np.ndarray(len(mapping) // 4, dtype="<f4", buffer=mapping)
        notes = _transform(audio, contour, settings, cents, cancel)
        peak = max(float(audio.max()), -float(audio.min()))
        if not np.isfinite(peak) or not peak:
            raise PitchError("跑调音频无效")
        return notes, min(1.0, 0.90 / peak), len(audio) / _RATE


async def process(path, analyzer, settings, cents):
    """Replace only the new temporary cover, never a library file."""
    await generation_step(f"正在分析清唱并逐音随机跑调，最大偏差 ±{cents} 音分。")
    contour = await analyzer.vocal_contour(path, _MAX_SECONDS + 1)
    if len(contour) > _MAX_SECONDS * 100:
        raise PitchError("清唱超出跑调处理时长上限")
    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        pcm = Path(folder) / "lead.f32"
        target = Path(folder) / "detuned.mp3"
        await media.detune_pcm(path, pcm, _RATE, _MAX_SECONDS + 1)
        cancel = threading.Event()
        task = asyncio.create_task(
            asyncio.to_thread(_render, pcm, contour, settings, cents, cancel)
        )
        try:
            notes, gain, seconds = await asyncio.shield(task)
        except asyncio.CancelledError:
            cancel.set()
            await asyncio.gather(task, return_exceptions=True)
            raise
        await generation_step(f"已处理 {notes} 个音段，正在编码跑调清唱。")
        await media.encode_detuned(pcm, target, _RATE, gain)
        await media.validate_mp3(target, expected_seconds=seconds)
        target.replace(path)
