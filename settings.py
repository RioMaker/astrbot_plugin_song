"""Validated settings shared by the config schema, the Page and the runtime."""

import os
import re
from dataclasses import asdict, dataclass, field
from datetime import date
from string import Formatter
from urllib.parse import unquote, urlsplit

PLUGIN_NAME = "astrbot_plugin_song"
VERSION = "0.13.0"
DEFAULT_MODEL = "zsxkib/realistic-voice-cloning"
TOKEN_ENV = "REPLICATE_API_TOKEN"
FLOWBEE_KEY_ENV = "FLOWBEE_API_KEY"
FLOWBEE_VOICE_PLAZA = "https://voice-models.flowbee.top"
FLOWBEE_VOICE_MAX_LENGTH = 128
FLOWBEE_RANGE_TEMPLATE = "voice_range"
MISAKI_VOICE = "misaki-suzuhara-angelic-layer-500epochs-japanese"
GENERATION_PROVIDERS = {"flowbee": "FlowBee", "replicate": "Replicate"}
VOICE_TEMPLATE = "voice"
MAX_VOICES = 100
VOLUME_MIN = -60
VOLUME_MAX = 12
CLIP_START_MAX = 3600
PITCH_MIN = -24
PITCH_MAX = 24
DETUNE_MAX_CENTS = 200
PITCH_OFFSETS = {
    "no-change": 0,
    "male-to-female": 12,
    "female-to-male": -12,
}
GENDERS = {"female": "女声", "male": "男声", "other": "其他"}
SPONTANEOUS_SONG_MODES = ("all", "whitelist", "blacklist")
HOLIDAY_GROUP_MODES = ("blacklist", "whitelist")

_VOICE_NAME = re.compile(r"[0-9A-Za-z_\-\u3040-\u30ff\u3400-\u9fff]{1,32}")
_LOCAL_MODEL_ID = re.compile(r"[0-9a-f]{32}")
_MODEL = re.compile(r"[a-z0-9][a-z0-9_.\-]{0,63}/[a-z0-9][a-z0-9_.\-]{0,99}")
_VERSION = re.compile(r"[0-9a-f]{64}")
_QQ_ID = re.compile(r"[0-9]{1,30}")
_TIME = r"(?:[01][0-9]|2[0-3]):[0-5][0-9]"
_SINGING_WINDOW = re.compile(rf"({_TIME})\s*[-－–—]\s*({_TIME}|24:00)")
_HOLIDAY_DATE = re.compile(r"(?:[0-9]{4}-)?[0-9]{2}-[0-9]{2}")
_HOLIDAY_REFERENCE = re.compile(r"#[0-9a-f]{16}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_VOICE_WORD = re.compile(r"音\s*色|声\s*线|\bvoices?\b", re.IGNORECASE)
_NOTE = re.compile(r"([A-G])([#b]?)([0-8])", re.IGNORECASE)
_NATURAL_NOTES = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
_NOTE_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")


def default_flowbee_voice_ranges():
    return [
        {
            "__template_key": FLOWBEE_RANGE_TEMPLATE,
            "name": MISAKI_VOICE,
            "label": "Misaki Suzuhara",
            "enabled": True,
            "vocal_low": "F3",
            "vocal_high": "D5",
        }
    ]


class SettingsError(ValueError):
    def __init__(self, message, status_code=400):
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class Voice:
    name: str
    label: str
    model_url: str
    gender: str = "other"
    description: str = ""
    preview_url: str = ""
    pitch: int = 0
    index_rate: float = 0.75
    protect: float = 0.33
    enabled: bool = True
    local_model_id: str = ""
    vocal_low: str = ""
    vocal_high: str = ""

    def public(self):
        return {"__template_key": VOICE_TEMPLATE, **asdict(self)}


VOICE_FIELDS = tuple(Voice.__dataclass_fields__)


@dataclass(frozen=True)
class Settings:
    enabled: bool = True
    open_library_to_all_groups: bool = False
    library_only: bool = False
    library_image_enabled: bool = True
    library_shorten_titles: bool = True
    generation_provider: str = "replicate"
    flowbee_api_key: str = field(default="", repr=False)
    flowbee_voice: str = ""
    flowbee_voice_ranges: list[dict] = field(
        default_factory=default_flowbee_voice_ranges
    )
    replicate_api_token: str = field(default="", repr=False)
    replicate_model: str = DEFAULT_MODEL
    replicate_model_version: str = ""
    prediction_timeout_seconds: int = 900
    allowed_group_ids: list[str] = field(default_factory=list)
    admin_qq_ids: list[str] = field(default_factory=list)
    allow_private: bool = False
    spontaneous_group_enabled: bool = False
    spontaneous_private_enabled: bool = False
    spontaneous_group_ids: list[str] = field(default_factory=list)
    spontaneous_user_ids: list[str] = field(default_factory=list)
    spontaneous_windows: list[str] = field(default_factory=lambda: ["09:00-22:00"])
    spontaneous_daily_limit: int = 1
    spontaneous_full_enabled: bool = True
    spontaneous_clip_enabled: bool = True
    spontaneous_song_mode: str = "all"
    spontaneous_song_whitelist: list[str] = field(default_factory=list)
    spontaneous_song_blacklist: list[str] = field(default_factory=list)
    holiday_enabled: bool = False
    holiday_group_mode: str = "blacklist"
    holiday_group_whitelist: list[str] = field(default_factory=list)
    holiday_group_blacklist: list[str] = field(default_factory=list)
    holiday_schedules: list[dict[str, str]] = field(default_factory=list)
    sing_pending_reply: str = "🎤 收到，{platform} 正在生成，请稍等。"
    sing_ready_reply: str = "🎤 {track}\n不是这首的话说一声，可以换一版。"
    sing_stored_reply: str = "🎵 正在发送歌库里的{track}。"
    sing_full_limit_reply: str = "🚫 {scope}的整首生成额度已用完（{limit} 首）。"
    sing_clip_limit_reply: str = (
        "🚫 {scope}的片段生成额度已用完（{limit} 次），可以点播歌库或稍后再试。"
    )
    default_voice: str = ""
    voices: list[dict] = field(default_factory=list)
    full_song: bool = False
    manual_full_upgrade: bool = True
    auto_clip_start: bool = True
    clip_start: int = 60
    clip_duration: int = 25
    pitch: int = 0
    pitch_mode: str = "no-change"
    auto_pitch: bool = False
    detune_cents: int = 100
    detune_limit_cents: int = DETUNE_MAX_CENTS
    detune_drift_percent: int = 14
    detune_transition_ms: int = 75
    detune_reverb: bool = True
    instrumental_volume: int = VOLUME_MIN
    backup_vocals_volume: int = VOLUME_MIN
    allow_user_mix: bool = True
    cooldown_seconds: int = 60
    per_user_daily: int = 10
    per_group_daily: int = 30
    total_daily: int = 100
    clip_per_user_daily: int = -1
    clip_per_group_daily: int = -1
    clip_total_daily: int = -1
    max_concurrent: int = 2

    @classmethod
    def read(cls, config, strict=False):
        defaults = asdict(cls())
        values = {key: config.get(key, value) for key, value in defaults.items()}
        # Configs predating the provider field can contain a saved Replicate setup.
        if "generation_provider" not in config and not (
            config.get("replicate_api_token") or config.get("voices")
        ):
            values["generation_provider"] = "flowbee"
        # Keep legacy pitch and preset pairs for configurations without a manual value.
        manual_pitch = config.get("pitch_semitones")
        if manual_pitch is not None:
            values.update(pitch=manual_pitch, pitch_mode="no-change")
        values = validate_patch(values, strict_voices=strict)
        names = {voice["name"].casefold() for voice in values["voices"]}
        if values["default_voice"] and values["default_voice"].casefold() not in names:
            if strict:
                raise SettingsError("默认音色不在音色库中，请重新选择。")
            values["default_voice"] = ""
        settings = cls(**values)
        default = settings.find_flowbee_voice(settings.flowbee_voice)
        if default is not None:
            values["flowbee_voice"] = default["name"] if default["enabled"] else ""
            settings = cls(**values)
        return settings

    def token(self):
        return self.replicate_api_token or os.environ.get(TOKEN_ENV, "").strip()

    def flowbee_key(self):
        return self.flowbee_api_key or os.environ.get(FLOWBEE_KEY_ENV, "").strip()

    def generation_key(self):
        return (
            self.flowbee_key()
            if self.generation_provider == "flowbee"
            else self.token()
        )

    def generation_limits(self, full_song):
        full = (self.per_user_daily, self.per_group_daily, self.total_daily)
        if full_song:
            return full
        clips = (
            self.clip_per_user_daily,
            self.clip_per_group_daily,
            self.clip_total_daily,
        )
        return tuple(
            regular if clip == -1 else clip for regular, clip in zip(full, clips)
        )

    @property
    def generation_key_label(self):
        if self.generation_provider == "flowbee":
            return "FlowBee API Key"
        return "Replicate API Token"

    def public(self):
        values = asdict(self)
        for field_name, prefix, configured_key in (
            ("replicate_api_token", "key", self.token()),
            ("flowbee_api_key", "flowbee_key", self.flowbee_key()),
        ):
            saved_key = values.pop(field_name)
            values[f"{prefix}_configured"] = bool(configured_key)
            values[f"{prefix}_source"] = (
                "config" if saved_key else "environment" if configured_key else "none"
            )
        return values

    def allows(self, group_id):
        """Deny by default: only listed groups, and private chats when enabled."""
        if not self.enabled:
            return False
        if not group_id:
            return self.allow_private
        return str(group_id) in self.allowed_group_ids

    def voice_list(self, include_disabled=False):
        voices = [Voice(**{k: v[k] for k in VOICE_FIELDS}) for v in self.voices]
        return voices if include_disabled else [v for v in voices if v.enabled]

    def find_voice(self, name, include_disabled=False):
        wanted = (name or "").strip().casefold()
        if not wanted:
            return None
        for voice in self.voice_list(include_disabled):
            if wanted in (voice.name.casefold(), voice.label.casefold()):
                return voice
        return None

    def resolve_voice(self, name=""):
        """Requested voice, else the default, else the first enabled voice."""
        if name:
            return self.find_voice(name)
        return self.find_voice(self.default_voice) or next(
            iter(self.voice_list()), None
        )

    def singing_voice(self, name=""):
        if self.generation_provider == "flowbee":
            requested = validate_flowbee_voice(name)
            if not requested:
                return self.flowbee_voice
            voice = self.find_flowbee_voice(requested)
            if voice is None:
                return requested
            if not voice["enabled"]:
                raise SettingsError("该 FlowBee 音色已停用，请选择其他音色。")
            return voice["name"]
        return self.resolve_voice(name)

    def find_flowbee_voice(self, name):
        wanted = (name or "").strip().casefold()
        return next(
            (v for v in self.flowbee_voice_ranges if v["name"].casefold() == wanted),
            None,
        )

    def flowbee_vocal_range(self, name):
        voice = self.find_flowbee_voice(name)
        return (voice["vocal_low"], voice["vocal_high"]) if voice else ("", "")


def _text(value, label, limit, required=False, *, multiline=False):
    if not isinstance(value, str):
        raise SettingsError(f"{label} 必须是文本。")
    value = value.strip()
    if multiline:
        value = value.replace("\r\n", "\n").replace("\r", "\n")
    if len(value) > limit or _CONTROL.search(
        value.replace("\n", "") if multiline else value
    ):
        raise SettingsError(f"{label} 最多 {limit} 个字符，且不能包含控制字符。")
    if required and not value:
        raise SettingsError(f"{label} 不能为空。")
    return value


def _sing_reply(value, label, fields):
    template = _text(value, label, 300, multiline=True)
    if _VOICE_WORD.search(template):
        raise SettingsError(f"{label}会发送到群聊，请只填写歌曲和点播状态。")
    try:
        for _, name, spec, conversion in Formatter().parse(template):
            if name is not None and (name not in fields or spec or conversion):
                raise ValueError
    except ValueError as exc:
        placeholders = "、".join("{" + name + "}" for name in fields)
        raise SettingsError(f"{label}可用的占位符为 {placeholders}。") from exc
    return template


def _https(value, label, required=False):
    value = _text(value, label, 2000, required)
    if value and not re.match(r"https://[^\s/]+\.[^\s/]+/\S*$", value):
        raise SettingsError(f"{label} 必须是 https:// 开头的公开直链。")
    return value


def validate_flowbee_voice(value):
    return _text(value, "FlowBee 音色名", FLOWBEE_VOICE_MAX_LENGTH)


def note_number(note):
    note = note.replace("♯", "#").replace("♭", "b")
    match = _NOTE.fullmatch(note)
    if match:
        name, accidental, octave = match.groups()
        number = (
            12 * (int(octave) + 1)
            + _NATURAL_NOTES[name.upper()]
            + {"#": 1, "b": -1}.get(accidental.lower(), 0)
        )
        if 21 <= number <= 108:
            return number
    raise SettingsError("音名应在 A0～C8 之间，例如 G3、F#4 或 D5。")


def _vocal_range(low, high, *, optional=False):
    low = _text(low, "最低音", 8)
    high = _text(high, "最高音", 8)
    if optional and not (low or high):
        return "", ""
    if not low or not high:
        raise SettingsError("请同时填写音色擅长的最低音和最高音。")
    lower, upper = note_number(low), note_number(high)
    if lower >= upper:
        raise SettingsError("音色的最高音须高于最低音。")
    return (
        _NOTE_NAMES[lower % 12] + str(lower // 12 - 1),
        _NOTE_NAMES[upper % 12] + str(upper // 12 - 1),
    )


def _flowbee_voice_ranges(items, strict):
    if not isinstance(items, list) or len(items) > MAX_VOICES:
        raise SettingsError(f"FlowBee 音色库最多配置 {MAX_VOICES} 个音色。")
    result, seen = [], set()
    for entry in items:
        try:
            if (
                not isinstance(entry, dict)
                or entry.get("__template_key", FLOWBEE_RANGE_TEMPLATE)
                != FLOWBEE_RANGE_TEMPLATE
            ):
                raise SettingsError("FlowBee 音色条目格式无效。")
            name = validate_flowbee_voice(entry.get("name", ""))
            if not name or name.casefold() in seen:
                raise SettingsError(
                    "请填写完整的 FlowBee 音色名，每个音色只能配置一次。"
                )
            label = _text(entry.get("label", ""), "FlowBee 显示名", 40)
            enabled = entry.get("enabled", True)
            if type(enabled) is not bool:
                raise SettingsError("FlowBee 音色的启用状态必须为开关值。")
            low, high = _vocal_range(
                entry.get("vocal_low", ""), entry.get("vocal_high", ""), optional=True
            )
        except SettingsError:
            if strict:
                raise
            continue
        seen.add(name.casefold())
        result.append(
            {
                "__template_key": FLOWBEE_RANGE_TEMPLATE,
                "name": name,
                "label": label,
                "enabled": enabled,
                "vocal_low": low,
                "vocal_high": high,
            }
        )
    return result


def is_local_model_id(value):
    return isinstance(value, str) and _LOCAL_MODEL_ID.fullmatch(value) is not None


def _number(value, label, minimum, maximum, integer=True):
    allowed = (int,) if integer else (int, float)
    if type(value) not in allowed or not minimum <= value <= maximum:
        kind = "整数" if integer else "数值"
        raise SettingsError(f"{label} 必须是 {minimum}～{maximum} 之间的{kind}。")
    return value if integer else float(value)


def validate_voice(item):
    if not isinstance(item, dict):
        raise SettingsError("音色条目格式无效。")
    unknown = set(item) - set(VOICE_FIELDS) - {"__template_key"}
    if unknown:
        raise SettingsError("音色条目包含未知字段，请刷新页面后重试。")
    template = item.get("__template_key", VOICE_TEMPLATE)
    if template != VOICE_TEMPLATE:
        raise SettingsError("音色条目模板无效。")
    defaults = asdict(Voice("", "", ""))
    raw = {**defaults, **{k: v for k, v in item.items() if k in VOICE_FIELDS}}
    name = _text(raw["name"], "音色名", 32, required=True)
    if not _VOICE_NAME.fullmatch(name):
        raise SettingsError(
            f"音色名「{name}」只能包含中文、日文假名、英文、数字、下划线或连字符，且不含空格。"
        )
    gender = raw["gender"]
    if gender not in GENDERS:
        raise SettingsError(f"音色「{name}」的性别选项无效。")
    if type(raw["enabled"]) is not bool:
        raise SettingsError(f"音色「{name}」的启用状态必须为开关值。")
    local_model_id = raw["local_model_id"]
    if local_model_id != "" and not is_local_model_id(local_model_id):
        raise SettingsError(f"音色「{name}」的本地模型标识无效。")
    model_url = _https(
        raw["model_url"], f"音色「{name}」的模型 zip 链接", required=not local_model_id
    )
    if local_model_id and model_url:
        raise SettingsError(f"音色「{name}」请只选一种模型来源。")
    vocal_low, vocal_high = _vocal_range(
        raw["vocal_low"], raw["vocal_high"], optional=True
    )
    voice = Voice(
        name=name,
        label=_text(raw["label"], f"音色「{name}」的显示名", 40) or name,
        model_url=model_url,
        gender=gender,
        description=_text(raw["description"], f"音色「{name}」的简介", 200),
        preview_url=_https(raw["preview_url"], f"音色「{name}」的试听音频链接"),
        pitch=_number(raw["pitch"], f"音色「{name}」的升降调", PITCH_MIN, PITCH_MAX),
        index_rate=_number(
            raw["index_rate"], f"音色「{name}」的 index_rate", 0, 1, False
        ),
        protect=_number(raw["protect"], f"音色「{name}」的 protect", 0, 0.5, False),
        enabled=raw["enabled"],
        local_model_id=local_model_id,
        vocal_low=vocal_low,
        vocal_high=vocal_high,
    )
    return voice.public()


def _zip_name(url):
    path = urlsplit(url).path.rstrip("/")
    return os.path.splitext(unquote(path.rsplit("/", 1)[-1]))[0].casefold()


def _voices(items, strict):
    if not isinstance(items, list) or len(items) > MAX_VOICES:
        raise SettingsError(f"音色库最多 {MAX_VOICES} 个音色。")
    result, seen, files = [], set(), {}
    for item in items:
        try:
            voice = validate_voice(item)
            key = voice["name"].casefold()
            if key in seen:
                raise SettingsError(f"音色名「{voice['name']}」重复。")
            # The model caches each voice in a folder named after the zip file,
            # so two voices sharing a file name would sing with the same model.
            zip_name = _zip_name(voice["model_url"]) if voice["model_url"] else None
            if zip_name is not None and zip_name in files:
                raise SettingsError(
                    f"音色「{voice['name']}」和「{files[zip_name]}」的模型 zip 文件名相同，"
                    "Replicate 会把它们当成同一个模型，请给 zip 改成不同的文件名。"
                )
        except SettingsError:
            # Template lists edited in the stock config UI may hold half-filled
            # rows; at runtime they are skipped instead of disabling the plugin.
            if strict:
                raise
            continue
        seen.add(key)
        if zip_name is not None:
            files[zip_name] = voice["name"]
        result.append(voice)
    return result


def _singing_windows(values):
    if not isinstance(values, list):
        raise SettingsError("随心唱时段必须为列表。")
    windows = []
    for value in values:
        match = (
            _SINGING_WINDOW.fullmatch(value.strip()) if isinstance(value, str) else None
        )
        if not match:
            raise SettingsError("随心唱时段请填写 HH:MM-HH:MM，例如 09:00-12:00。")
        start, end = match.groups()
        if start == end:
            raise SettingsError("随心唱时段的起止时间需不同，全天请填写 00:00-24:00。")
        windows.append(f"{start}-{end}")
    return list(dict.fromkeys(windows))


def _singing_recordings(values, label):
    if not isinstance(values, list):
        raise SettingsError(f"{label}必须为列表。")
    if any(
        not isinstance(value, str) or not value.strip() or _CONTROL.search(value)
        for value in values
    ):
        raise SettingsError(f"{label}包含无效的曲目标识。")
    return list(dict.fromkeys(value.strip() for value in values))


def _holiday_schedules(values):
    if not isinstance(values, list):
        raise SettingsError("节日发送计划必须为列表。")
    schedules = {}
    for index, item in enumerate(values, 1):
        label = f"第 {index} 条节日发送计划"
        if not isinstance(item, dict) or set(item) != {"date", "time", "reference"}:
            raise SettingsError(f"{label}需要填写日期、时间和歌曲版本。")
        day = _text(item["date"], f"{label}的日期", 10, True)
        if not _HOLIDAY_DATE.fullmatch(day):
            raise SettingsError(f"{label}的日期请填写 MM-DD 或 YYYY-MM-DD。")
        try:
            # Validate annual February 29 using a leap year.
            date.fromisoformat(f"2000-{day}" if len(day) == 5 else day)
        except ValueError:
            raise SettingsError(f"{label}的日期不存在。") from None
        time = _text(item["time"], f"{label}的时间", 5, True)
        if not re.fullmatch(_TIME, time):
            raise SettingsError(f"{label}的时间请填写 00:00 至 23:59。")
        reference = _text(item["reference"], f"{label}的歌曲版本", 17, True)
        if not _HOLIDAY_REFERENCE.fullmatch(reference):
            raise SettingsError(f"{label}需要选择有效的歌库版本。")
        schedules[day, time, reference] = {
            "date": day,
            "time": time,
            "reference": reference,
        }
    return list(schedules.values())


def validate_patch(values, strict_voices=True):
    if not isinstance(values, dict):
        raise SettingsError("配置必须是 JSON 对象。")
    allowed = asdict(Settings())
    if set(values).difference(allowed, {"pitch_semitones"}):
        raise SettingsError("配置包含未知字段，请刷新页面后重试。")
    result = dict(values)
    for key in (
        "enabled",
        "open_library_to_all_groups",
        "library_only",
        "library_image_enabled",
        "library_shorten_titles",
        "allow_private",
        "spontaneous_group_enabled",
        "spontaneous_private_enabled",
        "spontaneous_full_enabled",
        "spontaneous_clip_enabled",
        "holiday_enabled",
        "allow_user_mix",
        "full_song",
        "manual_full_upgrade",
        "auto_clip_start",
        "auto_pitch",
        "detune_reverb",
    ):
        if key in result and type(result[key]) is not bool:
            raise SettingsError(f"{key} 必须为开关值。")
    for key, minimum, maximum in (
        ("prediction_timeout_seconds", 120, 1800),
        ("clip_start", 0, CLIP_START_MAX),
        ("clip_duration", 5, 300),
        ("pitch", PITCH_MIN, PITCH_MAX),
        ("instrumental_volume", VOLUME_MIN, VOLUME_MAX),
        ("backup_vocals_volume", VOLUME_MIN, VOLUME_MAX),
        ("cooldown_seconds", 0, 86400),
        ("per_user_daily", 0, 10000),
        ("per_group_daily", 0, 10000),
        ("total_daily", 0, 100000),
        ("spontaneous_daily_limit", 0, 1440),
        ("clip_per_user_daily", -1, 10000),
        ("clip_per_group_daily", -1, 10000),
        ("clip_total_daily", -1, 100000),
        ("max_concurrent", 1, 5),
    ):
        if key in result:
            _number(result[key], key, minimum, maximum)
    for key, label, minimum, maximum in (
        ("detune_limit_cents", "跑调幅度上限（音分）", 1, DETUNE_MAX_CENTS),
        (
            "detune_cents",
            "默认跑调幅度（音分）",
            1,
            result.get("detune_limit_cents", DETUNE_MAX_CENTS),
        ),
        ("detune_transition_ms", "跑调过渡时长（毫秒）", 20, 150),
        ("detune_drift_percent", "音内波动比例（%）", 0, 50),
    ):
        if key in result:
            _number(result[key], label, minimum, maximum)
    if result.get("pitch_semitones") is not None:
        _number(result["pitch_semitones"], "升降调（半音）", PITCH_MIN, PITCH_MAX)
    if "pitch_mode" in result:
        mode = result["pitch_mode"]
        if not isinstance(mode, str) or mode not in PITCH_OFFSETS:
            raise SettingsError("pitch_mode 的选项无效。")
    if "generation_provider" in result:
        provider = _text(result["generation_provider"], "在线生成平台", 16, True)
        if provider not in GENERATION_PROVIDERS:
            raise SettingsError("在线生成平台必须选择 FlowBee 或 Replicate。")
        result["generation_provider"] = provider
    for key, label in (
        ("replicate_api_token", "Replicate API Token"),
        ("flowbee_api_key", "FlowBee API Key"),
    ):
        if key in result:
            token = _text(result[key], label, 256)
            if token and not re.fullmatch(r"[\x21-\x7e]+", token):
                raise SettingsError(f"{label} 不能包含空白或非英文字符。")
            result[key] = token
    if "flowbee_voice" in result:
        result["flowbee_voice"] = validate_flowbee_voice(result["flowbee_voice"])
    if "flowbee_voice_ranges" in result:
        result["flowbee_voice_ranges"] = _flowbee_voice_ranges(
            result["flowbee_voice_ranges"], strict_voices
        )
    if "replicate_model" in result:
        model = _text(result["replicate_model"], "Replicate 模型", 170, True)
        if not _MODEL.fullmatch(model):
            raise SettingsError(
                "Replicate 模型应写成 owner/name，例如 " + DEFAULT_MODEL
            )
        result["replicate_model"] = model
    if "replicate_model_version" in result:
        version = _text(result["replicate_model_version"], "模型版本", 64).lower()
        if version and not _VERSION.fullmatch(version):
            raise SettingsError("模型版本应为 64 位十六进制版本号，留空使用最新版本。")
        result["replicate_model_version"] = version
    if "default_voice" in result:
        result["default_voice"] = _text(result["default_voice"], "默认音色", 32)
    song_fields = ("track", "title", "artist")
    quota_fields = ("scope", "limit")
    for key, label, fields in (
        ("sing_pending_reply", "生成中提示", ("platform",)),
        ("sing_ready_reply", "生成完成提示", song_fields),
        ("sing_stored_reply", "歌库播放提示", song_fields),
        ("sing_full_limit_reply", "整首额度用完提示", quota_fields),
        ("sing_clip_limit_reply", "片段额度用完提示", quota_fields),
    ):
        if key in result:
            result[key] = _sing_reply(result[key], label, fields) or allowed[key]
    if "spontaneous_windows" in result:
        result["spontaneous_windows"] = _singing_windows(result["spontaneous_windows"])
    if (
        "spontaneous_song_mode" in result
        and result["spontaneous_song_mode"] not in SPONTANEOUS_SONG_MODES
    ):
        raise SettingsError("随心唱曲目模式必须选择全歌库、白名单或黑名单。")
    for key, label in (
        ("spontaneous_song_whitelist", "随心唱曲目白名单"),
        ("spontaneous_song_blacklist", "随心唱曲目黑名单"),
    ):
        if key in result:
            result[key] = _singing_recordings(result[key], label)
    if result.get("holiday_group_mode", "blacklist") not in HOLIDAY_GROUP_MODES:
        raise SettingsError("节日歌曲的接收群聊模式必须选择黑名单或白名单。")
    if "holiday_schedules" in result:
        result["holiday_schedules"] = _holiday_schedules(result["holiday_schedules"])
    for key, label in (
        ("allowed_group_ids", "群号"),
        ("admin_qq_ids", "管理员 QQ 号"),
        ("spontaneous_group_ids", "随心唱群号"),
        ("spontaneous_user_ids", "随心唱个人 QQ 号"),
        ("holiday_group_whitelist", "节日歌曲群白名单"),
        ("holiday_group_blacklist", "节日歌曲群黑名单"),
    ):
        if key not in result:
            continue
        ids = result[key]
        if not isinstance(ids, list) or len(ids) > 500:
            raise SettingsError(f"{label}最多填写 500 个。")
        ids = [str(value) if type(value) is int else value for value in ids]
        if any(
            not isinstance(value, str) or not _QQ_ID.fullmatch(value.strip())
            for value in ids
        ):
            raise SettingsError(f"{label}必须是纯数字。")
        ids = [value.strip() for value in ids]
        if key not in ("allowed_group_ids", "admin_qq_ids"):
            ids = [value.lstrip("0") for value in ids]
            if "" in ids:
                raise SettingsError(f"{label}必须大于 0。")
        result[key] = list(dict.fromkeys(ids))
    if "voices" in result:
        result["voices"] = _voices(result["voices"], strict_voices)
    return result
