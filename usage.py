"""Generation quotas and persistent successful-generation counts."""

import asyncio
import json
import logging
import time
from bisect import bisect_left, bisect_right, insort
from dataclasses import asdict, dataclass, field
from datetime import datetime
from math import floor
from pathlib import Path

from .spontaneous import BEIJING_TIME

WINDOW_SECONDS = 86400
_logger = logging.getLogger(__name__)


def _beijing_day_start(stamp):
    local = datetime.fromtimestamp(floor(stamp), BEIJING_TIME)
    return local.replace(hour=0, minute=0, second=0).timestamp()


@dataclass
class UsageCount:
    recent: list[float] = field(default_factory=list)
    total: int = 0

    @classmethod
    def read(cls, raw):
        stamps = raw.get("recent") if isinstance(raw, dict) else raw
        recent = (
            sorted(
                v for v in stamps if type(v) in (int, float) and 0 <= v < float("inf")
            )
            if isinstance(stamps, list)
            else []
        )
        total = raw.get("total") if isinstance(raw, dict) else None
        return cls(
            recent, max(total, len(recent)) if type(total) is int else len(recent)
        )

    def prune(self, cutoff):
        del self.recent[: bisect_right(self.recent, cutoff)]

    def count_since(self, cutoff, *, inclusive=True):
        first = bisect_left if inclusive else bisect_right
        return len(self.recent) - first(self.recent, cutoff)

    def add(self, stamp):
        insort(self.recent, stamp)
        self.total += 1


@dataclass
class UsageTier:
    users: dict[str, UsageCount] = field(default_factory=dict)
    groups: dict[str, UsageCount] = field(default_factory=dict)
    total: UsageCount = field(default_factory=UsageCount)

    @classmethod
    def read(cls, raw):
        if not isinstance(raw, dict):
            return cls()

        def read_counts(counts):
            if not isinstance(counts, dict):
                return {}
            return {key: UsageCount.read(value) for key, value in counts.items()}

        return cls(
            users=read_counts(raw.get("users")),
            groups=read_counts(raw.get("groups")),
            total=UsageCount.read(raw.get("total")),
        )

    def add(self, ticket):
        self.users.setdefault(ticket.user, UsageCount()).add(ticket.stamp)
        if ticket.group:
            self.groups.setdefault(ticket.group, UsageCount()).add(ticket.stamp)
        self.total.add(ticket.stamp)

    def prune(self, cutoff):
        for bucket in (*self.users.values(), *self.groups.values(), self.total):
            bucket.prune(cutoff)


@dataclass(frozen=True, eq=False)
class UsageTicket:
    user: str
    group: str
    full_song: bool
    stamp: float


class UsageLog:
    def __init__(self, path: Path, clock=time.time, *, legacy_full_song=False):
        self.path = path
        self.clock = clock
        self.lock = asyncio.Lock()
        self.pending: set[UsageTicket] = set()
        self.full = UsageTier()
        self.clip = UsageTier()
        self._load(legacy_full_song)

    def _load(self, legacy_full_song):
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        if "full" in raw or "clip" in raw:
            self.full = UsageTier.read(raw.get("full"))
            self.clip = UsageTier.read(raw.get("clip"))
        elif "total" in raw:
            if legacy_full_song:
                self.full = UsageTier.read(raw)
            else:
                self.clip = UsageTier.read(raw)
            self._save()

    def _save(self):
        payload = {"full": asdict(self.full), "clip": asdict(self.clip)}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            tmp.replace(self.path)
        except OSError as exc:
            _logger.warning("[点歌] 无法写入用量记录，当前额度仍在内存中计数：%s", exc)

    def _limit(self, settings, full_song, user, group, now):
        tier = self.full if full_song else self.clip
        user_count = tier.users.get(user)
        group_count = tier.groups.get(group) if group else None
        cutoff = _beijing_day_start(now) if full_song else now - WINDOW_SECONDS
        pending = [
            ticket
            for ticket in self.pending
            if ticket.full_song == full_song
            and (ticket.stamp >= cutoff if full_song else ticket.stamp > cutoff)
        ]
        scopes = (
            ("你", user_count, sum(ticket.user == user for ticket in pending)),
            ("本群", group_count, sum(ticket.group == group for ticket in pending)),
            ("全局", tier.total, len(pending)),
        )
        for (scope, bucket, reserved), limit in zip(
            scopes, settings.generation_limits(full_song)
        ):
            if not limit or (scope == "本群" and not group):
                continue
            used = bucket.count_since(cutoff, inclusive=full_song) if bucket else 0
            if reserved + used >= limit:
                template = (
                    settings.sing_full_limit_reply
                    if full_song
                    else settings.sing_clip_limit_reply
                )
                return template.format(scope=scope, limit=limit)
        return ""

    async def reserve(self, settings, user, group="", *, allow_clip=True):
        """Reserve a generation, returning a quota notice or refusal with its ticket."""
        async with self.lock:
            now = self.clock()
            stamps = [ticket.stamp for ticket in self.pending if ticket.user == user]
            for tier in (self.full, self.clip):
                if bucket := tier.users.get(user):
                    bucket.prune(now - WINDOW_SECONDS)
                    if bucket.recent:
                        stamps.append(bucket.recent[-1])
            cooldown = settings.cooldown_seconds
            elapsed = now - max(stamps) if stamps else WINDOW_SECONDS
            if cooldown and elapsed < cooldown:
                wait = max(1, int(cooldown - elapsed))
                return f"⏱️ 点歌太快啦，请 {wait} 秒后再试。", None

            full_notice = ""
            if settings.full_song:
                full_notice = self._limit(settings, True, user, group, now)
                if not full_notice:
                    ticket = UsageTicket(user, group, True, now)
                    self.pending.add(ticket)
                    return "", ticket
            if not allow_clip:
                return full_notice, None
            clip_notice = self._limit(settings, False, user, group, now)
            if clip_notice:
                return "\n".join(filter(None, (full_notice, clip_notice))), None
            ticket = UsageTicket(user, group, False, now)
            self.pending.add(ticket)
            return full_notice, ticket

    async def commit(self, ticket):
        async with self.lock:
            if ticket in self.pending:
                self.pending.remove(ticket)
                tier = self.full if ticket.full_song else self.clip
                tier.add(ticket)
                cutoff = self.clock() - WINDOW_SECONDS
                self.full.prune(cutoff)
                self.clip.prune(cutoff)
                self._save()

    async def release(self, ticket):
        async with self.lock:
            self.pending.discard(ticket)

    @staticmethod
    def _row(full, clip):
        return {
            "full_24h": len(full.recent) if full else 0,
            "clip_24h": len(clip.recent) if clip else 0,
            "full_total": full.total if full else 0,
            "clip_total": clip.total if clip else 0,
        }

    def _ranking(self, full, clip):
        rows = [
            {"id": key, **self._row(full.get(key), clip.get(key))}
            for key in full.keys() | clip.keys()
        ]
        return sorted(
            rows, key=lambda row: (-(row["full_24h"] + row["clip_24h"]), row["id"])
        )

    async def summary(self):
        async with self.lock:
            now = self.clock()
            cutoff = now - WINDOW_SECONDS
            self.full.prune(cutoff)
            self.clip.prune(cutoff)
            total = self._row(self.full.total, self.clip.total)
            users = self._ranking(self.full.users, self.clip.users)
            return {
                **total,
                "full_today": self.full.total.count_since(_beijing_day_start(now)),
                "total_24h": total["full_24h"] + total["clip_24h"],
                "active_users": sum(
                    bool(row["full_24h"] or row["clip_24h"]) for row in users
                ),
                "users": users,
                "groups": self._ranking(self.full.groups, self.clip.groups),
            }
