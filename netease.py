"""NetEase Cloud Music anonymous web APIs: search, play URL, lyrics, download.

Free tracks get a direct mp3 link; VIP tracks only get a short trial clip and
are used as a last resort.
"""

import asyncio
import json
import math
import re
from dataclasses import dataclass
from pathlib import Path

import aiohttp

from .settings import CLIP_START_MAX

SEARCH_URL = "https://music.163.com/api/search/get"
DETAIL_URL = "https://music.163.com/api/song/detail/"
PLAYER_URL = "https://music.163.com/api/song/enhance/player/url"
LYRIC_URL = "https://music.163.com/api/song/lyric"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Referer": "https://music.163.com/",
}
MAX_SOURCE_BYTES = 40 * 1024 * 1024
DETAIL_BATCH_SIZE = 50

_SONG_URL = re.compile(r"music\.163\.com/.*?(?:song\?id=|/song/)(\d{1,20})")
_TIME = re.compile(r"\[(\d+):(\d+(?:\.\d+)?)\]")
_CREDIT = re.compile(
    r"^(作词|作曲|作词作曲|编曲|词曲|制作人|监制|出品|录音|混音|母带|吉他|贝斯|鼓|键盘|和声|"
    r"弦乐|词|曲|OP|SP|lyrics|composer|arranger|producer)"
    r"\s*[:：]",
    re.IGNORECASE,
)
_INSTRUMENTAL = re.compile(
    r"(前奏|间奏|尾奏|纯音乐(?:[，, ]*请欣赏)?|intro|interlude|instrumental|outro)",
    re.IGNORECASE,
)
_NOISE = re.compile(r"[\s\-_·・,，。.、!！?？'\"“”‘’()（）\[\]【】《》]+")
_VARIANT = re.compile(
    r"深情|治愈|伤感|史诗|女声|男声|男生|女生|童声|合唱|钢琴|吉他|清唱|哼唱|现场|加速|"
    r"慢速|抖音|翻唱|片段|串烧|medley|cover|live|remix|dj",
    re.IGNORECASE,
)
# Accompaniment-only and AI-cover uploads give RVC nothing (or artefacts) to sing.
_UNUSABLE = re.compile(
    r"伴奏|纯音乐|instrumental|off\s*vocal|karaoke|ai\s*(?:cover|翻唱)|rvc|sovits|变声",
    re.IGNORECASE,
)


class MusicError(Exception):
    """A user-facing failure to find or fetch a singable recording."""


@dataclass(frozen=True)
class Song:
    id: str
    title: str
    artist: str
    duration: int
    aliases: tuple[str, ...] = ()

    @property
    def url(self):
        return f"https://music.163.com/song?id={self.id}"

    def public(self):
        return {
            "id": self.id,
            "title": self.title,
            "artist": self.artist,
            "duration_seconds": self.duration,
            "url": self.url,
        }


@dataclass(frozen=True)
class Pick:
    song: Song
    start: int
    duration: int
    preview_only: bool


@dataclass(frozen=True)
class Playback:
    url: str
    duration: float
    trial: tuple[float, float] | None
    code: int | None = None


def song_id_from_url(text):
    match = _SONG_URL.search(text or "")
    return match.group(1) if match else None


def _normalized(value):
    return _NOISE.sub("", value or "").casefold()


def title_score(query, title):
    wanted, found = _normalized(query), _normalized(title)
    if not wanted or not found:
        return 0.0
    if found == wanted:
        return 1.0
    base = 0.7 if found.startswith(wanted) else 0.4 if wanted in found else 0.2
    return max(0.1, base - 0.2) if _VARIANT.search(found) else base


def _song_score(query, song):
    wanted = _normalized(query)
    artist = _normalized(song.artist)
    titles = (song.title, *song.aliases)
    if artist and any(
        wanted in (_normalized(title) + artist, artist + _normalized(title))
        for title in titles
    ):
        return 1.0
    return max(title_score(query, title) for title in titles)


def rank(query, songs):
    """Drop unusable uploads, then order by title match; ties keep source order."""
    keep_unusable = bool(_UNUSABLE.search(query or ""))
    usable = [s for s in songs if keep_unusable or not _UNUSABLE.search(s.title)]
    return sorted(usable, key=lambda s: _song_score(query, s), reverse=True)


async def _json(session, url, params):
    async with session.get(url, params=params, headers=HEADERS) as response:
        response.raise_for_status()
        # NetEase serves JSON as text/plain.
        return json.loads(await response.text())


async def search(session, query, limit=5):
    query = (query or "").strip()
    if not query:
        return []
    try:
        payload = await _json(
            session, SEARCH_URL, {"s": query, "type": "1", "limit": str(limit)}
        )
    except (aiohttp.ClientError, ValueError, asyncio.TimeoutError) as exc:
        raise MusicError("网易云搜索暂时不可用，请稍后再试。") from exc
    result = payload.get("result") if isinstance(payload, dict) else None
    return _parse_songs(result.get("songs") if isinstance(result, dict) else None)


async def detail(session, song_id: str) -> Song | None:
    """Look up the exact recording without failing a completed cover."""
    try:
        return (await details(session, [song_id])).get(song_id)
    except ValueError:
        return None


async def detail_rows(session, batch):
    """Return raw metadata, including per-encoding sizes for the requested IDs."""
    params = {"id": str(batch[0]), "ids": json.dumps(batch)}
    payload = await asyncio.wait_for(_json(session, DETAIL_URL, params), timeout=5)
    rows = payload.get("songs") if isinstance(payload, dict) else None
    return rows if isinstance(rows, list) else []


async def details(session, song_ids):
    """Fetch known recordings in batches and retain results from completed requests."""
    requested = {song_id: int(song_id) for song_id in song_ids}
    numbers = list(dict.fromkeys(requested.values()))
    found = {}
    for start in range(0, len(numbers), DETAIL_BATCH_SIZE):
        batch = numbers[start : start + DETAIL_BATCH_SIZE]
        try:
            rows = await detail_rows(session, batch)
        except (aiohttp.ClientError, ValueError, asyncio.TimeoutError):
            break
        found.update((song.id, song) for song in _parse_songs(rows))
    return {
        song_id: found[str(number)]
        for song_id, number in requested.items()
        if str(number) in found
    }


def _parse_songs(rows):
    found = []
    for item in rows if isinstance(rows, list) else []:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        artists = item.get("artists") or item.get("ar")
        artist = "/".join(
            str(a["name"])
            for a in (artists if isinstance(artists, list) else [])
            if isinstance(a, dict) and a.get("name")
        )
        duration = item.get("duration") or item.get("dt") or 0
        found.append(
            Song(
                id=str(item["id"]),
                title=name.strip(),
                artist=artist,
                duration=int(duration) // 1000
                if isinstance(duration, (int, float)) and math.isfinite(duration)
                else 0,
                aliases=_song_aliases(item),
            )
        )
    return found


def _song_aliases(item):
    titles = []
    for field in ("transNames", "tns", "alias", "alia"):
        values = item.get(field)
        if isinstance(values, list):
            titles.extend(value.strip() for value in values if isinstance(value, str))
    if isinstance(translation := item.get("transName"), str):
        titles.append(translation.strip())
    return tuple(dict.fromkeys(filter(None, titles)))


async def _player_row(session, song_id):
    payload = await _json(
        session, PLAYER_URL, {"ids": json.dumps([int(song_id)]), "br": "320000"}
    )
    if not isinstance(payload, dict):
        return {}
    rows = payload.get("data")
    row = rows[0] if isinstance(rows, list) and rows else None
    return {"code": payload.get("code"), **(row if isinstance(row, dict) else {})}


async def playback(session, song_id):
    """Resolve a recording's audio URL and any preview bounds in seconds."""
    row = await _player_row(session, song_id)
    direct = str(row.get("url") or "").strip()
    preview = row.get("freeTrialInfo")
    trial = None
    if isinstance(preview, dict):
        start, end = preview.get("start"), preview.get("end")
        if (
            type(start) in (int, float)
            and type(end) in (int, float)
            and 0 <= start < end < math.inf
        ):
            trial = (float(start), float(end))
        else:
            trial = (0.0, 0.0)
    raw_ms = row.get("time")
    total = float(raw_ms) / 1000 if isinstance(raw_ms, (int, float)) else 0.0
    code = row.get("code")
    return Playback(direct, total, trial, code if type(code) is int else None)


async def track(session, song_id):
    """Return ``(direct_url, total_seconds, trial_seconds_or_None)``."""
    source = await playback(session, song_id)
    trial_seconds = None if source.trial is None else source.trial[1] - source.trial[0]
    return source.url, source.duration, trial_seconds


def parse_lrc(text):
    lines = []
    for raw in (text or "").splitlines():
        line = raw.strip().lstrip("\ufeff")
        times = []
        while match := _TIME.match(line):
            times.append(int(match.group(1)) * 60 + float(match.group(2)))
            line = line[match.end() :].lstrip()
        lines.extend((seconds, line) for seconds in times)
    return lines


async def lyric_timestamps(session, song_id):
    """Return sorted lyric onsets, or None when the timing data is unavailable."""
    try:
        payload = await asyncio.wait_for(
            _json(
                session, LYRIC_URL, {"id": song_id, "lv": "1", "kv": "1", "tv": "-1"}
            ),
            timeout=5,
        )
    except (aiohttp.ClientError, ValueError, asyncio.TimeoutError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("pureMusic") or payload.get("nolyric"):
        return ()
    lrc = payload.get("lrc")
    lyric = lrc.get("lyric") if isinstance(lrc, dict) else None
    lines = parse_lrc(lyric) if isinstance(lyric, str) else []
    if not lines:
        return None
    return tuple(
        sorted(
            {
                seconds
                for seconds, line in lines
                if any(char.isalnum() for char in line)
                and not _CREDIT.match(line)
                and not _INSTRUMENTAL.fullmatch(line.strip(" ()（）[]【】.!。！…"))
            }
        )
    )


async def window_has_lyrics(
    session, song_id, start, duration, *, untimed_is_unknown=False
):
    timestamps = await lyric_timestamps(session, song_id)
    if timestamps is None or (untimed_is_unknown and not timestamps):
        return None
    return any(start <= stamp < start + duration for stamp in timestamps)


def clamp_start(start, duration, total):
    if total <= 0:
        return start
    return max(0, min(start, int(total) - duration - 1))


def select_clip_start(timestamps, start, duration, total):
    """Prefer a nearby clip with an early lyric and enough estimated singing."""
    # Without a track length, fit the clip within the known lyric timeline.
    if total <= 0:
        total = timestamps[-1] if timestamps else 0
        if total < duration:
            return None
    last_start = clamp_start(CLIP_START_MAX, duration, total)
    preferred = min(start, last_start)
    latest_lyric = min(total, last_start + duration)
    starts = {preferred}
    spans = []
    for stamp in timestamps:
        if stamp >= latest_lyric:
            break
        starts.add(min(max(0, int(stamp) - 1), last_start))
        # LRC gives starts only. Cap the estimated length so a line cannot
        # cover a long gap before the next verse.
        end = min(stamp + 4, total)
        if spans and stamp <= spans[-1][1]:
            spans[-1] = (spans[-1][0], end)
        else:
            spans.append((stamp, end))
    best_start, best_score = None, None
    for candidate in starts:
        end = candidate + duration
        overlaps = [
            (max(candidate, left), min(end, right))
            for left, right in spans
            if left < end and right > candidate
        ]
        if not overlaps:
            continue
        coverage = sum(right - left for left, right in overlaps)
        lead_in = overlaps[0][0] - candidate
        tail = end - overlaps[-1][1]
        distance = abs(candidate - preferred)
        if coverage >= duration * 0.6 and lead_in <= 3 and tail <= 6:
            score = (1, -distance, coverage, -candidate)
        else:
            score = (0, coverage - lead_in / 2, -distance, -candidate)
        if best_score is None or score > best_score:
            best_start, best_score = candidate, score
    return best_start


async def pick(
    session, query, start, duration, *, full_song=False, auto_clip_start=False
):
    """Pick the best-matching free recording whose clip window has singing."""
    song_id = song_id_from_url(query)
    if song_id:
        candidates = [Song(song_id, f"网易云歌曲 {song_id}", "", 0)]
    else:
        candidates = rank(query, await search(session, query, 8))[:5]
    if not candidates:
        raise MusicError(f"网易云没有搜到《{query}》，换个歌名或加上歌手名再试。")
    trial_pick = None
    for song in candidates:
        try:
            direct, total, trial = await track(session, song.id)
        except (aiohttp.ClientError, ValueError, asyncio.TimeoutError):
            continue
        if not direct:
            continue
        total = total if math.isfinite(total) else 0
        if full_song:
            length = max(int(total), song.duration)
            if trial is None and length >= 5:
                return Pick(song, 0, length, False)
            continue
        if trial is not None:
            if trial_pick is None and trial >= 5:
                trial_pick = Pick(song, 0, min(duration, int(trial)), True)
            continue
        # Songs shorter than the configured clip are sung whole instead.
        length = min(duration, int(total) - 1) if total > 0 else duration
        if length < 5:
            continue
        clip_start = clamp_start(start, length, total)
        if auto_clip_start:
            timestamps = await lyric_timestamps(session, song.id)
            if timestamps == ():
                continue
            if timestamps:
                selected = select_clip_start(timestamps, clip_start, length, total)
                if selected is not None:
                    clip_start = selected
        elif await window_has_lyrics(session, song.id, clip_start, length) is False:
            continue
        return Pick(song, clip_start, length, False)
    if full_song:
        raise MusicError(
            f"《{query}》没有可确认时长的完整音源，请换一首或指定歌曲链接。"
        )
    if trial_pick:
        return trial_pick
    raise MusicError(
        f"《{query}》在网易云没有可用的免费演唱版本（可能需要 VIP，或所选时间段没有歌词），"
        "请换一首歌或调整开始时间。"
    )


async def download(session, song_id, target: Path, *, require_full=False):
    try:
        direct, _, trial = await track(session, song_id)
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        raise MusicError("下载歌曲失败，请稍后再试。") from exc
    if not direct:
        raise MusicError("网易云没有返回音频直链，该歌曲可能需要 VIP。")
    if require_full and trial is not None:
        raise MusicError("网易云只返回了试听音源，请换一首有完整音源的歌曲。")
    await download_audio(session, direct, target)


async def download_audio(session, direct, target: Path, *, verified_sizes=None):
    """Download a playback URL already resolved through the player API."""
    try:
        options = {} if verified_sizes is None else {"allow_redirects": False}
        async with session.get(direct, headers=HEADERS, **options) as response:
            response.raise_for_status()
            if verified_sizes is not None and (
                response.status != 200
                or response.content_length is not None
                and response.content_length not in verified_sizes
            ):
                raise MusicError("备用音源与原曲文件不匹配。")
            size = 0
            with target.open("wb") as handle:
                async for chunk in response.content.iter_chunked(65536):
                    size += len(chunk)
                    if size > MAX_SOURCE_BYTES:
                        raise MusicError("歌曲文件过大，换一首试试。")
                    handle.write(chunk)
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        raise MusicError("下载歌曲失败，请稍后再试。") from exc
    if size == 0:
        raise MusicError("下载到的歌曲为空，请换一首。")
    if verified_sizes is not None and size not in verified_sizes:
        raise MusicError("备用音源与原曲文件不匹配。")
    return size
