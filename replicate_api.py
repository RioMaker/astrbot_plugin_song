"""Minimal async Replicate client for the AICoverGen (RVC v2) model."""

import asyncio
import re
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path
from urllib.parse import quote

import aiohttp

from .request_history import generation_step

API_BASE = "https://api.replicate.com/v1"
RETRY_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
MAX_OUTPUT_BYTES = 50 * 1024 * 1024
POLL_SECONDS = 2.0
# urllib inside the model writes the request line as ASCII; Hugging Face and
# ModelScope keep non-ASCII file names in paths, so encode them up front.
# '%' stays safe so already-encoded links are not encoded twice.
_URL_SAFE = ":/?#[]@!$&'()*+,;=%~-._"
_HTTP_STATUS = re.compile(r"HTTP(?: Error)? (\d{3})")


class ReplicateError(Exception):
    """A user-facing Replicate failure."""


def ascii_url(url):
    return quote(url.strip(), safe=_URL_SAFE)


def describe_failure(error, logs):
    if "out of bounds for axis 0" in error:
        return (
            "该音色的模型文件损坏（.index 特征索引为空），请换一个音色或重新打包 zip。"
        )
    if "downloading voice model" in logs.casefold():
        match = _HTTP_STATUS.search(error) or _HTTP_STATUS.search(logs[-1500:])
        if match:
            return (
                f"该音色的模型 zip 无法下载（HTTP {match.group(1)}），"
                "请确认链接是公开直链且仍然有效。"
            )
    if "zip" in error.casefold() and "pth" in error.casefold():
        return "音色 zip 里没有找到 .pth 模型文件，请检查打包内容。"
    return f"Replicate 生成失败：{error[-300:] or '未知错误'}"


def _status_error(status, detail=""):
    if status == 401:
        return ReplicateError("Replicate Token 无效或已撤销，请在配置页重新填写。")
    if status == 402:
        return ReplicateError("Replicate 账户需要绑定付款方式或余额不足。")
    if status == 403:
        return ReplicateError("Replicate Token 没有执行该操作的权限。")
    if status == 404:
        return ReplicateError("Replicate 上找不到该模型或版本，请检查配置。")
    if status == 422:
        return ReplicateError(f"Replicate 拒绝了输入参数：{detail[:300]}")
    return ReplicateError(f"Replicate 返回 HTTP {status}，请稍后再试。")


def _retry_delay(response, attempt):
    if response is not None:
        raw = response.headers.get("Retry-After")
        if raw:
            try:
                return min(max(float(raw), 0.0) + 1.0, 60.0)
            except ValueError:
                pass
    return float(min(2 * (2**attempt), 30))


class Replicate:
    def __init__(self, session_factory, base_url=API_BASE, sleep=asyncio.sleep):
        self._session = session_factory
        self.base_url = base_url.rstrip("/")
        self._sleep = sleep
        self._versions = {}

    def _headers(self, token):
        return {"Authorization": f"Bearer {token}"}

    async def _request(
        self, method, path, token, *, idempotent=True, attempts=6, form=None, **kw
    ):
        """JSON request with retries on transient statuses.

        ``idempotent=False`` (creating a prediction) never retries after the
        request may have reached Replicate, so a render is never billed twice.
        """
        session = await self._session()
        url = f"{self.base_url}{path}"
        for attempt in range(attempts):
            try:
                with (form() if form else nullcontext()) as data:
                    async with session.request(
                        method, url, headers=self._headers(token), data=data, **kw
                    ) as response:
                        if response.status in RETRY_STATUSES and attempt < attempts - 1:
                            if idempotent or response.status == 429:
                                await self._sleep(_retry_delay(response, attempt))
                                continue
                        text = await response.text()
                        if response.status >= 400:
                            raise _status_error(response.status, text)
                        return await response.json(content_type=None)
            except aiohttp.ClientConnectorError as exc:
                if attempt == attempts - 1:
                    raise ReplicateError(
                        "无法连接 Replicate，请检查服务器网络。"
                    ) from exc
                await self._sleep(_retry_delay(None, attempt))
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                if not idempotent or attempt == attempts - 1:
                    raise ReplicateError(
                        "与 Replicate 的连接中断，请稍后再试。"
                    ) from exc
                await self._sleep(_retry_delay(None, attempt))
        raise ReplicateError("Replicate 持续繁忙，请稍后再试。")

    async def account(self, token):
        data = await self._request("GET", "/account", token)
        return str(data.get("username") or "")

    async def version(self, token, model, pinned=""):
        if pinned:
            return pinned
        cached = self._versions.get(model)
        if cached and time.monotonic() - cached[1] < 3600:
            return cached[0]
        data = await self._request("GET", f"/models/{model}", token)
        latest = (data.get("latest_version") or {}).get("id")
        if not latest:
            raise ReplicateError("该模型没有可用版本，请在配置页填写固定版本号。")
        self._versions[model] = (str(latest), time.monotonic())
        return str(latest)

    async def upload(self, token, path: Path):
        kind = {
            ".wav": "audio/wav",
            ".zip": "application/zip",
        }.get(path.suffix.lower(), "audio/mpeg")

        @contextmanager
        def form():
            with path.open("rb") as content:
                data = aiohttp.FormData()
                data.add_field("content", content, filename=path.name, content_type=kind)
                yield data

        data = await self._request("POST", "/files", token, form=form)
        url = (data.get("urls") or {}).get("get")
        if not url:
            raise ReplicateError("Replicate 文件上传没有返回地址。")
        return str(url)

    async def cancel(self, token, prediction_id):
        try:
            await self._request(
                "POST", f"/predictions/{prediction_id}/cancel", token, attempts=2
            )
        except ReplicateError:
            pass

    async def predict(self, token, version, payload, timeout, on_status=None):
        """Create a prediction and poll it; returns the output file URL."""
        job = await self._request(
            "POST",
            "/predictions",
            token,
            idempotent=False,
            json={"version": version, "input": payload},
        )
        prediction_id = str(job["id"])
        if re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", prediction_id):
            await generation_step(f"已提交 Replicate 任务 {prediction_id}。")
        deadline = time.monotonic() + timeout
        last_status = None
        states = {
            "starting": "正在启动",
            "processing": "生成中",
            "succeeded": "生成成功",
            "failed": "生成失败",
            "canceled": "已取消",
        }
        while True:
            status = str(job.get("status") or "")
            if status != last_status:
                if on_status:
                    on_status(status)
                if status in states:
                    await generation_step(f"Replicate 任务状态为{states[status]}。")
            last_status = status
            if status == "succeeded":
                output = job.get("output")
                url = output[-1] if isinstance(output, list) and output else output
                if not url:
                    raise ReplicateError("Replicate 没有返回音频。")
                return str(url)
            if status in {"failed", "canceled"}:
                logs = str(job.get("logs") or "")
                error = str(job.get("error") or f"prediction {status}")
                raise ReplicateError(describe_failure(error, logs))
            if time.monotonic() >= deadline:
                await self.cancel(token, prediction_id)
                raise ReplicateError(
                    "生成超时，已取消该任务。模型冷启动较慢时可调大超时时间再试。"
                )
            await self._sleep(POLL_SECONDS)
            job = await self._request("GET", f"/predictions/{prediction_id}", token)

    async def download(self, url, target: Path, max_bytes=MAX_OUTPUT_BYTES):
        session = await self._session()
        try:
            async with session.get(url) as response:
                response.raise_for_status()
                size = 0
                with target.open("wb") as handle:
                    async for chunk in response.content.iter_chunked(65536):
                        size += len(chunk)
                        if size > max_bytes:
                            raise ReplicateError("生成的音频过大。")
                        handle.write(chunk)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise ReplicateError("下载生成的音频失败，请稍后再试。") from exc
        if size == 0:
            raise ReplicateError("生成的音频为空。")
