"""Rolling 24-hour usage ledger with a per-user cooldown.

Volume is tens of rows a day, so a JSON file is enough. Persistence is
best-effort: a failed write keeps the limits in memory instead of blocking
singing. A limit of 0 means unlimited.
"""

import asyncio
import json
import time
from pathlib import Path

WINDOW_SECONDS = 86400


def _stamps(value):
    if not isinstance(value, list):
        return []
    return [float(v) for v in value if type(v) in (int, float)]


class UsageLog:
    def __init__(self, path: Path, clock=time.time):
        self.path = path
        self.clock = clock
        self.lock = asyncio.Lock()
        self.users = {}
        self.groups = {}
        self.total = []
        self._load()

    def _load(self):
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        for name in ("users", "groups"):
            bucket = raw.get(name)
            if isinstance(bucket, dict):
                setattr(self, name, {str(k): _stamps(v) for k, v in bucket.items()})
        self.total = _stamps(raw.get("total"))

    def _save(self):
        payload = {"users": self.users, "groups": self.groups, "total": self.total}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            pass

    def _prune(self, now):
        cutoff = now - WINDOW_SECONDS
        for bucket in (self.users, self.groups):
            for key in list(bucket):
                kept = [ts for ts in bucket[key] if ts > cutoff]
                if kept:
                    bucket[key] = kept
                else:
                    del bucket[key]
        self.total = [ts for ts in self.total if ts > cutoff]

    async def consume(self, settings, user_key, group_key=""):
        """Book one generation; returns ``(refusal_text, ticket)``."""
        now = self.clock()
        async with self.lock:
            self._prune(now)
            used = self.users.get(user_key, [])
            cooldown = settings.cooldown_seconds
            if cooldown and used and now - used[-1] < cooldown:
                wait = max(1, int(cooldown - (now - used[-1])))
                return f"⏱️ 点歌太快啦，请 {wait} 秒后再试。", None
            if settings.per_user_daily and len(used) >= settings.per_user_daily:
                limit = settings.per_user_daily
                return f"🚫 你最近 24 小时点歌已达上限（{limit} 首），稍后再来～", None
            group_used = self.groups.get(group_key, []) if group_key else []
            if (
                group_key
                and settings.per_group_daily
                and len(group_used) >= settings.per_group_daily
            ):
                limit = settings.per_group_daily
                return (
                    f"🚫 本群最近 24 小时点歌已达上限（{limit} 首），稍后再来～",
                    None,
                )
            if settings.total_daily and len(self.total) >= settings.total_daily:
                return "🚫 机器人最近 24 小时的点歌额度已用完，稍后再来。", None
            self.users.setdefault(user_key, []).append(now)
            if group_key:
                self.groups.setdefault(group_key, []).append(now)
            self.total.append(now)
            self._save()
        return None, now

    async def release(self, user_key, group_key, ticket):
        """Refund the slot booked by ``consume`` after a failed generation."""
        if ticket is None:
            return
        async with self.lock:
            buckets = [(self.users, user_key)]
            if group_key:
                buckets.append((self.groups, group_key))
            for bucket, key in buckets:
                entries = bucket.get(key)
                if entries and ticket in entries:
                    entries.remove(ticket)
                    if not entries:
                        del bucket[key]
            if ticket in self.total:
                self.total.remove(ticket)
            self._save()

    async def summary(self):
        async with self.lock:
            self._prune(self.clock())
            return {
                "total_24h": len(self.total),
                "active_users": len(self.users),
                "groups": {key: len(value) for key, value in self.groups.items()},
            }
