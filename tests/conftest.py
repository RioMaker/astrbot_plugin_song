"""AstrBot boundary doubles; Replicate tests use a real local HTTP server."""

import importlib
import logging
import sys
import types
from dataclasses import dataclass
from unittest.mock import AsyncMock

import pytest
from starlette.responses import StreamingResponse

TOKEN = "r8_test-not-a-real-token"
LONG_FLOWBEE_VOICE = "misaki-suzuhara-angelic-layer-500epochs-japanese"


def voice_item(name="xue", **overrides):
    item = {
        "__template_key": "voice",
        "name": name,
        "label": name,
        "model_url": f"https://huggingface.co/u/r/resolve/main/{name}.zip",
        "gender": "female",
        "description": "",
        "preview_url": "",
        "pitch": 0,
        "index_rate": 0.75,
        "protect": 0.33,
        "enabled": True,
    }
    item.update(overrides)
    return item


@dataclass
class Plain:
    text: str


class TextResult(str):
    use_t2i_ = None

    def use_t2i(self, enabled):
        self.use_t2i_ = enabled
        return self


@dataclass
class Image:
    data: bytes

    @classmethod
    def fromBytes(cls, data):
        return cls(data)


@dataclass
class Record:
    file: str
    url: str = ""


@dataclass
class File:
    name: str
    file: str


class Chain:
    def __init__(self, chain=None):
        self.chain = chain or []


class Event:
    def __init__(self, text="", group="123", sender="42", platform="aiocqhttp"):
        self.message_str = text
        self.group = group
        self.sender = sender
        self.platform = platform
        self.sent = []
        self.fail_record = False

    def get_group_id(self):
        return self.group

    def get_sender_id(self):
        return self.sender

    def get_platform_name(self):
        return self.platform

    def plain_result(self, text):
        return TextResult(text)

    async def send(self, chain):
        if self.fail_record and any(isinstance(c, Record) for c in chain.chain):
            raise RuntimeError("record failed")
        self.sent.extend(chain.chain)


class Config(dict):
    fail_save = False

    def save_config(self):
        if self.fail_save:
            raise OSError("write failed")
        self.saved = dict(self)


class Context:
    def __init__(self):
        self.routes = {}

    def register_web_api(self, route, handler, methods, desc):
        self.routes[route] = handler


@dataclass
class PluginUploadFile:
    filename: str
    content: bytes

    async def save(self, path, *, max_bytes=None):
        if max_bytes is not None and len(self.content) > max_bytes:
            raise ValueError("file too large")
        return path.write_bytes(self.content)


class Request:
    username = "admin"
    payload = None
    query = {}
    headers = {}
    uploads = ()

    async def json(self, default=None):
        return self.payload

    async def files(self):
        return types.SimpleNamespace(
            getlist=lambda key: self.uploads if key == "file" else []
        )


@pytest.fixture(autouse=True)
def no_env_keys(monkeypatch):
    monkeypatch.delenv("REPLICATE_API_TOKEN", raising=False)
    monkeypatch.delenv("FLOWBEE_API_KEY", raising=False)


@pytest.fixture
def plugin(tmp_path, monkeypatch):
    modules = {}

    def module(name, **values):
        value = types.ModuleType(name)
        value.__dict__.update(values)
        value.__path__ = []
        modules[name] = value
        monkeypatch.setitem(sys.modules, name, value)
        if "." in name:
            parent, attr = name.rsplit(".", 1)
            if parent in modules:
                setattr(modules[parent], attr, value)
        return value

    class Star:
        def __init__(self, context):
            self.context = context

    def decorator(*args, **kwargs):
        return lambda fn: fn

    req = Request()
    module("astrbot")
    module("astrbot.api", AstrBotConfig=Config, logger=logging.getLogger("song-test"))
    module(
        "astrbot.api.message_components",
        Plain=Plain,
        Record=Record,
        File=File,
        Image=Image,
    )
    module(
        "astrbot.api.event",
        AstrMessageEvent=Event,
        MessageChain=Chain,
        filter=types.SimpleNamespace(command=decorator, llm_tool=decorator),
    )
    module("astrbot.api.star", Context=Context, Star=Star)
    module(
        "astrbot.api.web",
        request=req,
        PluginUploadFile=PluginUploadFile,
        json_response=lambda data: data,
        stream_response=lambda content, *, content_type, headers: StreamingResponse(
            content, media_type=content_type, headers=headers
        ),
        error_response=lambda message, status_code=400: {
            "error": message,
            "status": status_code,
        },
    )
    module("astrbot.core")
    module("astrbot.core.utils")
    module(
        "astrbot.core.utils.astrbot_path", get_astrbot_data_path=lambda: str(tmp_path)
    )
    monkeypatch.delitem(sys.modules, "astrbot_plugin_song.main", raising=False)
    main = importlib.import_module("astrbot_plugin_song.main")
    singer = importlib.import_module("astrbot_plugin_song.singer")
    monkeypatch.setattr(main.netease, "_json", AsyncMock(return_value={}))

    config = Config(
        replicate_api_token=TOKEN,
        allowed_group_ids=["123"],
        library_image_enabled=False,
        voices=[voice_item("xue", label="小雪")],
        cooldown_seconds=0,
    )
    context = Context()
    instance = main.SongPlugin(context, config)
    fake = types.SimpleNamespace(calls=[], failure=None)

    async def sing(settings, query, voice, mix=None, *, skip_concurrency_limit=False):
        fake.calls.append((query, voice.name, mix))
        if fake.failure:
            raise fake.failure
        path = tmp_path / "cover.mp3"
        path.write_bytes(b"ID3fake")
        return singer.Cover(path, "晴天", "周杰伦", voice.label, 25, False)

    instance.singer.sing = sing
    yield types.SimpleNamespace(
        instance=instance,
        main=main,
        singer=singer,
        config=config,
        request=req,
        fake=fake,
        route=lambda path: context.routes[f"/astrbot_plugin_song/{path}"],
    )
    instance.request_history.close()
