import { fetchStoredAudio } from "./audio.js";
import { createListening } from "./listen.js";

const bridge = window.AstrBotPluginView || window.AstrBotPluginPage;
const $ = (id) => document.getElementById(id);
const settingsPanels = [...document.querySelectorAll("[data-settings-panel]")];
const settingsLinks = [...$("settings-nav").querySelectorAll("a")];
const settingsIntros = {
  "settings-access": "管理群聊和私聊的点歌权限。",
  "settings-generation": "歌库没有匹配曲目时，按这里保存的设置生成翻唱。",
  "settings-special": "仅在点歌指令末尾加上 -跑调 时启用。普通点歌保持原样。",
};
const compactLibrary = window.matchMedia("(max-width: 1000px)");
const compactPreview = window.matchMedia("(max-width: 760px), (max-height: 420px)");
const previewDock = $("library-preview");
const previewPlayer = $("preview-player");
const GENDER = { female: "女声", male: "男声", other: "其他" };
const NAME_RE = /^[0-9A-Za-z_\-\u3040-\u30ff\u3400-\u9fff]{1,32}$/;
const EDITOR = [
  ["v-name", "name"], ["v-label", "label"], ["v-url", "model_url"], ["v-gender", "gender"],
  ["v-desc", "description"], ["v-preview", "preview_url"], ["v-pitch", "pitch"],
  ["v-index", "index_rate"], ["v-protect", "protect"], ["v-vocal-low", "vocal_low"], ["v-vocal-high", "vocal_high"],
];
const FLOWBEE_EDITOR = [
  ["flowbee-name", "name"], ["flowbee-label", "label"],
  ["flowbee-low", "vocal_low"], ["flowbee-high", "vocal_high"],
];
const NUMBERS = [
  ["timeout", "prediction_timeout_seconds"], ["clip-start", "clip_start"],
  ["clip-duration", "clip_duration"], ["instrumental", "instrumental_volume"],
  ["backup", "backup_vocals_volume"], ["cooldown", "cooldown_seconds"],
  ["detune-cents", "detune_cents"], ["detune-limit", "detune_limit_cents"],
  ["detune-drift", "detune_drift_percent"], ["detune-transition", "detune_transition_ms"],
  ["per-user", "per_user_daily"], ["per-group", "per_group_daily"], ["total", "total_daily"],
  ["spontaneous-daily-limit", "spontaneous_daily_limit"],
  ["clip-per-user", "clip_per_user_daily"], ["clip-per-group", "clip_per_group_daily"],
  ["clip-total", "clip_total_daily"], ["concurrent", "max_concurrent"],
];
const STORED_SCOPE = { full: "整首", clip: "片段", unknown: "未标注" };
const REQUEST_STATES = {
  received: "已收到", queued: "排队中", generating: "生成中", generated: "生成成功",
  stored: "歌库点播", fallback: "已回退片段", failed: "失败", skipped: "未播放", interrupted: "已中断",
};
const REQUEST_DELIVERY = { pending: "发送中", sent: "已发送", failed: "发送失败", interrupted: "发送中断" };
const requestDateTime = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});
const SPONTANEOUS_MODE_HELP = {
  all: "从全歌库抽取符合播放范围的曲目。",
  whitelist: "只抽取勾选的曲目。名单为空时暂停发送。",
  blacklist: "排除勾选的曲目。名单为空时可从全歌库抽取。",
};
const PROVIDER_NAMES = { flowbee: "FlowBee", replicate: "Replicate" };
const SHOW_REPLICATE = false;
const CUSTOM_FLOWBEE_VOICE = "custom";
const FLOWBEE_VOICE_PREFIX = "voice:";
const STORED_REPLICATE_VOICE = ":stored-voice";
const PITCH_MODEL_ACTIVITY = { checking: "正在校验缓存", downloading: "正在下载", analyzing: "正在分析音高", deleting: "正在删除" };
const RECENT_AUDIO_LIMIT = 64 * 1024 * 1024;
const GENERATION_FORMS = ["add-", "version-"];
const GENERATION_NUMBERS = [
  ["start", "clip_start"], ["duration", "clip_duration"],
  ["instrumental", "instrumental_volume"], ["backup", "backup_vocals_volume"],
];
let state = null;
let groupNames = null;
let voices = [];
let flowbeeVoices = [];
let storedSongs = [];
let visibleRecordings = new Map();
let selectedRecording = "";
let spontaneousLists = { whitelist: new Set(), blacklist: new Set() };
let holidaySchedules = [];
let editingHoliday = -1;
let storedJobs = [];
let storedJobLimit = 1;
let catalogRevision = "";
let catalogRequest = 0;
let catalogLoadFailed = false;
let usageSnapshot = null;
let busy = false;
let storedBusy = false;
let exportPending = false;
let dirty = false;
let stale = false;
let refreshPending = false;
let pitchModel = null;
let pitchModelRefreshPending = false;
let pitchModelAction = "";
let pitchModelRevision = 0;
let editing = -1;
let editingFlowbeeVoice = null;
let addGenerationDraft = null;
let versionDraft = null;
let previewURL = null;
let previewReference = "";
let previewListId = "";
let skipOnError = false;
let previewRevision = "";
let previewRequest = 0;
const recentAudio = new Map();
const audioRequests = new Map();
let recentAudioBytes = 0;
let preloadBatch = null;
const preloadSelection = new Set();
let settingsPanel = settingsPanels[0];
const requestList = { page: 1, pages: 1, version: 0, pending: false, snapshot: "" };
const requestDetail = { id: 0, version: 0, pending: false, snapshot: "" };
const requestAudio = { id: 0, version: 0, url: "" };
const listening = createListening({
  $, el, button, bridge, storedVersionNumber, previewAudio, togglePreviewPlayback, loadStoredAudio, loadStoredSongs,
});

for (const prefix of GENERATION_FORMS) {
  const fields = $("generation-fields-template").content.cloneNode(true);
  for (const attribute of ["id", "for", "aria-describedby"]) {
    for (const node of fields.querySelectorAll(`[${attribute}]`)) {
      node.setAttribute(attribute, prefix + node.getAttribute(attribute));
    }
  }
  $(prefix + "fields").append(fields);
}

function showWorkspace(route) {
  const libraryOpen = route === "song-library";
  const requestsOpen = route === "song-requests";
  const listenOpen = route === "listen";
  const settingsOpen = !libraryOpen && !requestsOpen && !listenOpen;
  const nextPanel = settingsPanels.find((panel) => panel.id === route) || settingsPanel;
  const changed = $("song-library").hidden === libraryOpen
    || $("listen").hidden === listenOpen
    || $("song-requests").hidden === requestsOpen || nextPanel !== settingsPanel;
  settingsPanel = nextPanel;
  $("settings-workspace").hidden = !settingsOpen;
  $("settings-nav").hidden = !settingsOpen;
  if (!libraryOpen && !$("song-library").hidden) {
    for (const dialog of $("song-library").querySelectorAll("dialog[open]")) dialog.close("cancel");
    $("song-library").removeAttribute("data-detail-open");
  }
  if (!requestsOpen && !$("song-requests").hidden) {
    if ($("request-detail").open) $("request-detail").close();
    resetRequestAudio();
  }
  $("song-library").hidden = !libraryOpen;
  $("song-requests").hidden = !requestsOpen;
  $("listen").hidden = !listenOpen;
  $("nav-listen").setAttribute("aria-current", listenOpen ? "page" : "false");
  if (listenOpen) {
    listening.renderList();
    if (state) listening.refresh();
  }

  const settingsHash = `#${settingsPanel.id}`;
  $("nav-settings").href = settingsHash;
  $("nav-settings").setAttribute("aria-current", settingsOpen ? "page" : "false");
  $("nav-library").setAttribute("aria-current", libraryOpen ? "page" : "false");
  $("nav-requests").setAttribute("aria-current", requestsOpen ? "page" : "false");
  $("settings-heading").textContent = settingsLinks.find((link) => link.hash === settingsHash).textContent;
  const intro = settingsIntros[settingsPanel.id];
  $("settings-intro").textContent = intro || "";
  $("settings-intro").hidden = !intro;
  $("access-status").hidden = settingsPanel.id !== "settings-access" || !state;
  for (const panel of settingsPanels) panel.hidden = panel !== settingsPanel;
  for (const link of settingsLinks) {
    link.setAttribute("aria-current", link.hash === settingsHash ? "location" : "false");
  }
  if (changed) collapseCompactPreview();
  return changed;
}

function revealSettingsPanel(panel) {
  if (!panel.hidden) return;
  showWorkspace(panel.id);
  window.location.hash = panel.id;
}

showWorkspace(window.location.hash.slice(1));
window.addEventListener("hashchange", () => {
  if (showWorkspace(window.location.hash.slice(1))) {
    window.scrollTo(0, 0);
    refreshPitchModel();
    refreshSongRequests();
  }
});

function notice(message, error = false) {
  $("notice").textContent = message;
  $("notice").classList.toggle("error", error);
  $("notice").hidden = !message;
}
function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
}
function button(text, onClick, cls = "secondary") {
  const node = el("button", cls, text);
  node.type = "button";
  node.addEventListener("click", onClick);
  return node;
}

function requestStatus(id, message, failed = false) {
  const node = $(id);
  node.textContent = message;
  node.hidden = !message;
  node.classList.toggle("request-error", failed);
}

function requestTime(timestamp) {
  return Number.isFinite(timestamp) ? requestDateTime.format(timestamp) : "";
}

function requestUser(record) {
  return record.user_name || "用户名未获取";
}

function requestGroup(record) {
  return record.group_id ? record.group_name || "群名未获取" : "私聊";
}

function requestCell(primary, secondary = "", cls = "") {
  const node = el("div", `request-cell ${cls}`);
  node.append(el("strong", "", primary));
  if (secondary) node.append(el("small", "muted", secondary));
  return node;
}

function requestRow(record) {
  const { song } = record;
  const title = song.title || record.query;
  const row = el("li", "request-row");
  const stateLabel = el("div", "request-cell request-state");
  stateLabel.append(el("span", `request-badge request-${record.status}`, REQUEST_STATES[record.status]));
  if (record.delivery === "failed") stateLabel.append(el("small", "request-error", "发送失败"));
  if (song.reference && !record.audio_available) stateLabel.append(el("small", "muted", "音频已移除或更新"));
  const actions = el("div", "request-actions");
  const play = button("", () => playRequestedSong(record), "play-control");
  play.dataset.requestId = record.id;
  play.dataset.label = `《${title}》`;
  play.disabled = !record.audio_available;
  if (play.disabled) play.title = song.reference ? "歌库音频已移除或更新" : "暂无试听音频";
  const detail = button("详情", () => openRequestDetail(record));
  detail.setAttribute("aria-label", `查看《${title}》的点歌详情`);
  actions.append(play, detail);
  const time = el("time", "request-time", requestTime(record.requested_at));
  time.dateTime = new Date(record.requested_at).toISOString();
  row.append(
    requestCell(title, song.artist, "request-song"),
    requestCell(requestUser(record), record.user_id, "request-user"),
    requestCell(requestGroup(record), record.group_id, "request-chat"),
    time, stateLabel, actions,
  );
  return row;
}

async function refreshSongRequests(page = requestList.page, quiet = false) {
  if (!state || $("song-requests").hidden || (quiet && (page > 1 || requestList.pending))) return;
  const keyword = $("request-search").value.trim();
  const version = ++requestList.version;
  requestList.pending = true;
  try {
    const result = await bridge.apiGet("history/list", { page: String(page), keyword });
    if (version !== requestList.version || $("song-requests").hidden) return;
    const { records, total, pages } = result;
    requestList.page = result.page;
    requestList.pages = pages;
    const status = total ? "" : keyword ? "没有符合条件的点歌记录。" : "暂无点歌记录。";
    requestStatus("request-list-status", status);
    const snapshot = JSON.stringify(result);
    if (snapshot === requestList.snapshot) return;
    requestList.snapshot = snapshot;
    $("request-list").replaceChildren(...records.map(requestRow));
    $("request-columns").hidden = !total;
    $("request-count").textContent = `共 ${total} 条`;
    $("request-pages").hidden = pages < 2;
    $("request-prev").disabled = result.page <= 1;
    $("request-next").disabled = result.page >= pages;
    $("request-page-number").textContent = `第 ${result.page} / ${pages} 页`;
    renderRequestPlayback();
  } catch (error) {
    if (version === requestList.version) {
      requestStatus("request-list-status", error.message || "无法读取点歌记录。", true);
    }
  } finally {
    if (version === requestList.version) requestList.pending = false;
  }
}

function renderRequestFacts(id, fields) {
  const facts = fields.filter(([, value]) => value !== "" && value != null).map(([label, value]) => {
    const fact = el("div");
    fact.append(el("dt", "", label), el("dd", "", String(value)));
    return fact;
  });
  $(id).replaceChildren(...facts);
}

function requestSeconds(value) {
  return Number.isFinite(value) ? `${value.toLocaleString("zh-CN", { maximumFractionDigits: 2 })} 秒` : "";
}

function renderRequestDetail(record) {
  const { song, generation, logs } = record;
  const parameters = generation.parameters || song.parameters || {};
  const provider = generation.provider || song.provider;
  const pitch = Number.isFinite(parameters.pitch) ? displayedPitch(parameters) : null;
  const gain = (value) => Number.isFinite(value) ? `${value} dB` : "";
  $("request-detail-title").textContent = song.title || record.query;
  renderRequestFacts("request-detail-fields", [
    ["点歌人", [requestUser(record), record.user_id].filter(Boolean).join(" · ")],
    ["会话", [requestGroup(record), record.group_id].filter(Boolean).join(" · ")],
    ["点歌时间", requestTime(record.requested_at)],
    ["点歌方式", record.source === "command" ? "/点歌" : "自然语言点歌"],
    ["状态", [REQUEST_STATES[record.status], REQUEST_DELIVERY[record.delivery]].filter(Boolean).join(" · ")],
    ["请求内容", record.query],
    ["原曲名", song.original_title !== song.title ? song.original_title : ""],
    ["原唱", song.artist],
    ["网易云歌曲 ID", song.netease_id],
    ["播放范围", !generation.provider || record.status === "fallback" ? STORED_SCOPE[song.scope] : ""],
    ["成品音色", !provider ? song.voice : ""],
    ["歌库版本", [storedVersionNumber(song), song.version_name].filter(Boolean).join(" · ")],
    ["版本创建时间", record.status === "generated" ? "" : requestTime(song.created_at)],
  ]);
  $("request-generation").hidden = !provider;
  renderRequestFacts("request-generation-fields", [
    ["生成平台", PROVIDER_NAMES[provider]],
    ["特殊生成", generation.detune_cents ? `跑调清唱 ±${generation.detune_cents} 音分 · 不入库` : ""],
    ["演唱音色", generation.voice || song.voice],
    ["生成范围", parameters.full_song == null ? "" : parameters.full_song ? "整首" : "片段"],
    ["开始时间", requestTime(generation.started_at)],
    ["结束时间", requestTime(generation.finished_at)],
    ["生成耗时", requestSeconds(generation.elapsed_seconds)],
    ["音频时长", requestSeconds(generation.audio_seconds)],
    ["原曲音源", generation.source_preview ? "试听音源" : ""],
    ["选段方式", !Number.isFinite(parameters.clip_start) ? "" : parameters.auto_clip_start ? "按歌词选段" : "固定起点"],
    ["设置起点", requestSeconds(parameters.clip_start)],
    ["设置片段时长", requestSeconds(parameters.clip_duration)],
    ["移调设置", pitch == null ? "" : parameters.auto_pitch ? `自动移调（回退 ${pitch} 半音）` : `${pitch} 半音`],
    ["生成移调结果", generation.pitch_label || (generation.provider ? "" : song.pitch_label)],
    ["伴奏", gain(parameters.instrumental_volume)],
    ["和声", gain(parameters.backup_vocals_volume)],
    ["等待上限", requestSeconds(generation.timeout_seconds)],
    ["Replicate 模型", parameters.replicate_model],
    ["模型版本", parameters.replicate_model_version],
  ]);
  $("request-log").replaceChildren(...logs.map((log) => {
    const item = el("li", `request-log-${log.level}`);
    const time = el("time", "muted", requestTime(log.occurred_at));
    time.dateTime = new Date(log.occurred_at).toISOString();
    item.append(time, el("span", "", log.message));
    return item;
  }));
  $("request-detail-body").hidden = false;
}

async function refreshRequestDetail() {
  if (!$("request-detail").open || requestDetail.pending) return;
  const version = ++requestDetail.version;
  requestDetail.pending = true;
  try {
    const record = await bridge.apiGet("history/detail", { id: String(requestDetail.id) });
    if (version !== requestDetail.version || !$("request-detail").open) return;
    requestStatus("request-detail-status", "");
    const snapshot = JSON.stringify(record);
    if (snapshot !== requestDetail.snapshot) {
      requestDetail.snapshot = snapshot;
      renderRequestDetail(record);
    }
  } catch (error) {
    if (version === requestDetail.version) {
      requestStatus("request-detail-status", error.message || "无法读取点歌详情。", true);
    }
  } finally {
    if (version === requestDetail.version) requestDetail.pending = false;
  }
}

function openRequestDetail(record) {
  requestDetail.id = record.id;
  requestDetail.version++;
  requestDetail.pending = false;
  requestDetail.snapshot = "";
  $("request-detail-title").textContent = record.song.title || record.query;
  $("request-detail-body").hidden = true;
  requestStatus("request-detail-status", "正在读取详情…");
  $("request-detail").showModal();
  refreshRequestDetail();
}

function renderRequestPlayback() {
  const player = $("request-audio");
  for (const control of $("request-list").querySelectorAll(".play-control")) {
    const playing = Number(control.dataset.requestId) === requestAudio.id && !player.paused && !player.ended;
    control.classList.toggle("is-playing", playing);
    control.setAttribute("aria-label", control.disabled ? control.title : `${playing ? "暂停" : "试听"}${control.dataset.label}`);
  }
}

function resetRequestAudio() {
  listening.requestSong(null);
  requestAudio.version++;
  requestAudio.id = 0;
  const player = $("request-audio");
  if (requestAudio.url) {
    player.pause();
    player.removeAttribute("src");
    player.load();
    URL.revokeObjectURL(requestAudio.url);
    requestAudio.url = "";
  }
  player.hidden = true;
  $("request-player").hidden = true;
  requestStatus("request-audio-status", "");
  renderRequestPlayback();
}

async function playRequestedSong(record) {
  const player = $("request-audio");
  if (requestAudio.id === record.id && requestAudio.url && !player.error) {
    if (!player.paused && !player.ended) {
      player.pause();
      return;
    }
  } else {
    resetRequestAudio();
    requestAudio.id = record.id;
    listening.requestSong(record.song);
    $("request-player").hidden = false;
    $("request-player-title").textContent = [record.song.title, record.song.artist].filter(Boolean).join(" · ");
    requestStatus("request-audio-status", "正在读取歌库音频…");
    $("request-player").scrollIntoView({ block: "nearest" });
  }
  const version = requestAudio.version;
  try {
    if (!requestAudio.url) {
      const audio = await loadStoredAudio(record.song);
      if (version !== requestAudio.version) return;
      requestAudio.url = URL.createObjectURL(audio);
      player.src = requestAudio.url;
      player.hidden = false;
      requestStatus("request-audio-status", "");
    }
    await player.play();
  } catch (error) {
    if (version !== requestAudio.version || error.name === "AbortError") return;
    const blocked = error.name === "NotAllowedError";
    requestStatus("request-audio-status", blocked ? "点击播放器上的播放键试听。" : error.message || "这条记录的音频无法播放。", !blocked);
  }
}

$("request-refresh").addEventListener("click", () => refreshSongRequests());
$("request-prev").addEventListener("click", () => refreshSongRequests(requestList.page - 1));
$("request-next").addEventListener("click", () => refreshSongRequests(requestList.page + 1));
let requestSearchTimer;
$("request-search").addEventListener("input", () => {
  clearTimeout(requestSearchTimer);
  requestList.page = 1;
  requestSearchTimer = setTimeout(() => refreshSongRequests(), 250);
});
$("request-player-close").addEventListener("click", resetRequestAudio);
for (const event of ["play", "pause", "ended"]) {
  $("request-audio").addEventListener(event, renderRequestPlayback);
}
$("request-audio").addEventListener("play", ({ currentTarget }) => {
  for (const audio of document.querySelectorAll("audio")) if (audio !== currentTarget) audio.pause();
  requestStatus("request-audio-status", "");
});
window.addEventListener("beforeunload", () => {
  if (requestAudio.url) URL.revokeObjectURL(requestAudio.url);
});

function hasSettingsDraft() {
  return dirty || !$("voice-editor").hidden || !$("flowbee-editor").hidden || !$("holiday-editor").hidden;
}
function updateSaveState() {
  const hasDraft = hasSettingsDraft();
  $("save-state").textContent = stale
    ? "插件设置已在别处更新，请重新读取"
    : hasDraft ? "有未保存的修改" : "设置已同步";
  $("save-state").classList.toggle("draft", !stale && hasDraft);
  $("save-state").classList.toggle("stale", stale);
  $("reload-settings").textContent = hasDraft ? "放弃修改并重新读取" : "重新读取";
}
function markDirty() {
  dirty = true;
  updateSaveState();
}
function displayedPitch({ pitch, pitch_mode }) {
  const [min, max] = state.pitch_range;
  return Math.max(min, Math.min(max, pitch + (state.pitch_offsets[pitch_mode] ?? 0)));
}
function renderPitch(id, parameters) {
  const input = $(id);
  input.value = displayedPitch(parameters);
  delete input.dataset.edited;
}
function findFlowbeeVoice(name, entries) {
  const voice = name.trim().toLowerCase();
  return entries.find((entry) => entry.name.toLowerCase() === voice);
}
function flowbeeVoiceLabel(voice) {
  return voice.label ? `${voice.label}（${voice.name}）` : voice.name;
}
function flowbeeGenerationOptions(settings, platformDefault = false) {
  const entries = settings.flowbee_voice_ranges || [];
  const defaultName = platformDefault ? "" : settings.flowbee_voice;
  const defaultLabel = findFlowbeeVoice(defaultName, entries)?.label || defaultName;
  return [
    new Option(defaultLabel ? `默认音色（${defaultLabel}）` : "FlowBee 平台默认音色", ""),
    ...entries.filter((voice) => voice.enabled)
      .map((voice) => new Option(flowbeeVoiceLabel(voice), FLOWBEE_VOICE_PREFIX + voice.name)),
  ];
}
function pitchModeHelp(prefix, low, high) {
  const automatic = $(prefix + "pitch-strategy").value === "auto";
  $(prefix + "pitch-label").textContent = automatic ? "回退移调（半音）" : "手动移调（半音）";
  const help = $(prefix + "auto-pitch-help");
  help.hidden = !automatic;
  help.textContent = low && high
    ? `音色擅长 ${low}–${high}。生成前分析原唱，分析失败时使用回退值。`
    : "当前音色尚无擅长音域。保存该音色的音域前，生成将使用回退值。";
}
function renderOnlinePitchHelp() {
  const voice = $("generation-provider").value === "flowbee"
    ? findFlowbeeVoice($("flowbee-voice").value, flowbeeVoices)
    : voices.find((entry) => entry.enabled && entry.name === $("default-voice").value)
      || voices.find((entry) => entry.enabled);
  pitchModeHelp("", voice?.vocal_low, voice?.vocal_high);
  $("pitch-model-link").hidden = $("pitch-strategy").value !== "auto";
}
function setBusy(value) {
  busy = value;
  $("fields").disabled = value || !state;
  $("save").disabled = value || !state;
  $("reload-settings").disabled = value || !state;
}
function idList(id) {
  return $(id).value.split(/[\s,，;；]+/).filter(Boolean);
}
function renderGroupWhitelist() {
  const ids = [...new Set(idList("groups"))];
  $("group-count").textContent = ids.length ? `已填写 ${ids.length} 个群` : "未填写群号";
  const savedIds = new Set(state.settings.allowed_group_ids);
  const unavailable = groupNames === null ? "正在读取群名…" : "群名暂不可用";
  const rows = ids.filter((id) => /^[0-9]{1,30}$/.test(id)).map((id) => {
    const name = groupNames?.[id];
    const status = savedIds.has(id) ? unavailable : "保存后读取群名";
    const row = el("li");
    row.append(el("bdi", name ? "" : "muted", name || status), el("code", "", id));
    return row;
  });
  const list = $("whitelist-groups");
  list.replaceChildren(...rows);
  list.hidden = !rows.length;
}
async function loadGroupNames(current) {
  groupNames = null;
  renderGroupWhitelist();
  if (!current.settings.allowed_group_ids.length) return;
  let names;
  try {
    ({ names } = await bridge.apiGet("groups/names"));
  } catch {
    names = {};
  }
  if (state !== current) return;
  groupNames = names ?? {};
  renderGroupWhitelist();
}
function fallbackDefault() {
  const chosen = $("default-voice").value;
  return chosen || (voices.find((v) => v.enabled) || {}).name || "";
}

function renderDefaultOptions(selected) {
  const select = $("default-voice");
  select.replaceChildren(new Option("（自动：第一个启用的音色）", ""));
  for (const v of voices) select.add(new Option(`${v.label}（${v.name}）${v.enabled ? "" : " · 已停用"}`, v.name));
  select.value = voices.some((v) => v.name === selected) ? selected : "";
}
function voiceCard(v, index, defaultName) {
  const card = el("article", `voice-card${v.enabled ? "" : " off"}`);
  const head = el("div", "voice-head");
  head.append(el("span", `voice-icon ${v.gender}`, v.gender === "female" ? "♀" : v.gender === "male" ? "♂" : "♪"));
  const title = el("div", "voice-title");
  const tags = [v.name, GENDER[v.gender]];
  if (v.local_model_id) tags.push("本地上传");
  if (v.vocal_low && v.vocal_high) tags.push(`${v.vocal_low}–${v.vocal_high}`);
  if (v.name === defaultName) tags.push("默认");
  if (!v.enabled) tags.push("已停用");
  title.append(el("strong", null, v.label), el("small", null, tags.join(" · ")));
  head.append(title);
  card.append(head);
  if (v.description) card.append(el("p", "voice-desc", v.description));
  if (v.preview_url) {
    const audio = el("audio");
    audio.controls = true;
    audio.preload = "none";
    audio.src = v.preview_url;
    audio.addEventListener("play", () => document.querySelectorAll("audio").forEach((other) => { if (other !== audio) other.pause(); }));
    audio.addEventListener("error", () => { if (audio.src) notice(`「${v.label}」的试听音频无法播放，请检查链接是否为公开直链。`, true); });
    card.append(audio);
  }
  card.append(el("p", "voice-meta", `升降调 ${v.pitch} · index_rate ${v.index_rate} · protect ${v.protect}`));
  const actions = el("div", "voice-actions");
  const remove = button("删除", () => {
    if (!remove.dataset.armed) {
      remove.dataset.armed = "1";
      remove.textContent = "确认删除？";
      setTimeout(() => { if (remove.isConnected) { delete remove.dataset.armed; remove.textContent = "删除"; } }, 3000);
      return;
    }
    const keep = $("default-voice").value;
    if (editing === index) closeEditor();
    else if (editing > index) editing -= 1;
    voices.splice(index, 1);
    markDirty();
    renderLibrary(keep);
  }, "quiet");
  actions.append(
    button("编辑", () => openEditor(index)),
    button(v.enabled ? "停用" : "启用", () => { v.enabled = !v.enabled; markDirty(); renderLibrary($("default-voice").value); }),
    button("设为默认", () => { $("default-voice").value = v.name; markDirty(); renderVoices(); }),
    remove,
  );
  card.append(actions);
  return card;
}
function renderVoices() {
  const query = $("voice-search").value.trim().toLowerCase();
  const gender = $("voice-gender").value;
  const defaultName = fallbackDefault();
  const list = $("voice-list");
  list.replaceChildren();
  voices.forEach((v, index) => {
    if (gender && v.gender !== gender) return;
    if (query && ![v.name, v.label, v.description].join(" ").toLowerCase().includes(query)) return;
    list.append(voiceCard(v, index, defaultName));
  });
  if (!list.children.length) list.append(el("p", "voice-empty", voices.length ? "没有匹配的音色。" : "音色库为空，点击「添加音色」开始。"));
  $("voice-count").textContent = `${voices.length} 个音色 · ${voices.filter((v) => v.enabled).length} 个启用`;
}
function renderLibrary(selectedDefault) {
  renderDefaultOptions(selectedDefault);
  renderVoices();
  renderOnlinePitchHelp();
}

function selectFlowbeeDefault(name) {
  $("flowbee-voice").value = name;
  $("online-flowbee-voice").value = name;
  renderFlowbeeVoices();
  renderOnlinePitchHelp();
}

function renderFlowbeeLibrary(selectedDefault) {
  const options = [["使用 FlowBee 平台默认音色", ""]];
  const defaultVoice = findFlowbeeVoice(selectedDefault, flowbeeVoices);
  if (selectedDefault && !defaultVoice) {
    options.push([`${selectedDefault}（原有默认音色）`, selectedDefault]);
  }
  for (const voice of flowbeeVoices) {
    if (voice.enabled) options.push([flowbeeVoiceLabel(voice), voice.name]);
  }
  for (const id of ["flowbee-voice", "online-flowbee-voice"]) {
    $(id).replaceChildren(...options.map(([label, name]) => new Option(label, name)));
  }
  selectFlowbeeDefault(defaultVoice ? (defaultVoice.enabled ? defaultVoice.name : "") : selectedDefault);
}

function renderFlowbeeVoices() {
  const query = $("flowbee-voice-search").value.trim().toLowerCase();
  const select = $("flowbee-voice");
  const list = $("flowbee-voice-list");
  list.replaceChildren();
  for (const voice of flowbeeVoices) {
    if (query && !`${voice.name} ${voice.label || ""}`.toLowerCase().includes(query)) continue;
    const isDefault = select.value === voice.name;
    const card = el("article", `voice-card${voice.enabled ? "" : " off"}`);
    card.append(el("strong", "flowbee-voice-title", voice.label || voice.name));
    if (voice.label) card.append(el("p", "voice-desc", voice.name));
    const details = [];
    if (isDefault) details.push("默认");
    if (!voice.enabled) details.push("已停用");
    if (voice.vocal_low && voice.vocal_high) details.push(`${voice.vocal_low}–${voice.vocal_high}`);
    if (details.length) card.append(el("p", "voice-meta", details.join(" · ")));
    const actions = el("div", "voice-actions");
    const makeDefault = button("设为默认", () => {
      markDirty();
      selectFlowbeeDefault(voice.name);
    });
    makeDefault.disabled = isDefault || !voice.enabled;
    actions.append(
      button("编辑", () => openFlowbeeEditor(voice)),
      button(voice.enabled ? "停用" : "启用", () => {
        voice.enabled = !voice.enabled;
        markDirty();
        renderFlowbeeLibrary(select.value);
      }),
      makeDefault,
      button("删除", () => {
        if (editingFlowbeeVoice === voice) closeFlowbeeEditor();
        flowbeeVoices.splice(flowbeeVoices.indexOf(voice), 1);
        markDirty();
        renderFlowbeeLibrary(isDefault ? "" : select.value);
      }, "quiet"),
    );
    card.append(actions);
    list.append(card);
  }
  if (!list.children.length) {
    list.append(el("p", "voice-empty", flowbeeVoices.length ? "没有匹配的音色。" : "音色库为空，点击「添加音色」开始。"));
  }
  $("flowbee-voice-count").textContent = `${flowbeeVoices.length} 个音色 · ${flowbeeVoices.filter((voice) => voice.enabled).length} 个启用`;
}

function flowbeeEditorStatus(message) {
  const status = $("flowbee-editor-status");
  status.textContent = message;
  status.classList.toggle("error", Boolean(message));
  status.hidden = !message;
}

function openFlowbeeEditor(voice = null) {
  editingFlowbeeVoice = voice;
  const selected = $("flowbee-voice").value;
  const legacyDefault = findFlowbeeVoice(selected, flowbeeVoices) ? "" : selected;
  const fields = voice || { name: legacyDefault };
  for (const [id, key] of FLOWBEE_EDITOR) $(id).value = fields[key] || "";
  flowbeeEditorStatus("");
  $("flowbee-editor-title").textContent = voice ? "编辑音色" : "添加音色";
  $("flowbee-editor").hidden = false;
  updateSaveState();
  $("flowbee-name").focus();
}

function closeFlowbeeEditor() {
  editingFlowbeeVoice = null;
  $("flowbee-editor").hidden = true;
  updateSaveState();
}

function applyFlowbeeEditor() {
  const entry = Object.fromEntries(FLOWBEE_EDITOR.map(([id, key]) => [key, $(id).value.trim()]));
  const found = findFlowbeeVoice(entry.name, flowbeeVoices);
  const problem = !entry.name ? "请输入 FlowBee 音色广场上的完整音色名。"
    : found && found !== editingFlowbeeVoice ? "这个音色已在音色库中。"
    : Boolean(entry.vocal_low) !== Boolean(entry.vocal_high) ? "请同时填写擅长的最低音和最高音。" : "";
  if (problem) { flowbeeEditorStatus(problem); return; }

  let selected = $("flowbee-voice").value;
  if (editingFlowbeeVoice) {
    if (selected === editingFlowbeeVoice.name) selected = entry.name;
    Object.assign(editingFlowbeeVoice, entry);
  } else {
    flowbeeVoices.push({ ...entry, enabled: true });
  }
  closeFlowbeeEditor();
  markDirty();
  renderFlowbeeLibrary(selected);
}

function editorStatus(message, error = false) {
  const status = $("v-editor-status");
  status.textContent = message;
  status.classList.toggle("error", error);
  status.hidden = !message;
}
function renderVoiceSource() {
  const local = $("v-source").value === "local";
  $("v-source-local").hidden = !local;
  $("v-source-link").hidden = local;
  $("v-local-current").hidden = !voices[editing]?.local_model_id;
}

function openEditor(index) {
  if (busy) return;
  editing = index;
  const v = index >= 0 ? voices[index] : { name: "", label: "", model_url: "", gender: "female", description: "", preview_url: "", pitch: 0, index_rate: 0.75, protect: 0.33, enabled: true };
  for (const [id, key] of EDITOR) $(id).value = v[key] ?? "";
  $("v-enabled").checked = v.enabled;
  $("v-source").value = index < 0 || v.local_model_id ? "local" : "link";
  $("v-pth").value = "";
  $("v-index-file").value = "";
  editorStatus("");
  renderVoiceSource();
  $("editor-title").textContent = index >= 0 ? `编辑音色 · ${v.label}` : "添加音色";
  $("voice-editor").hidden = false;
  updateSaveState();
  $("v-name").focus();
}
function closeEditor() {
  editing = -1;
  for (const [id] of EDITOR) $(id).value = "";
  $("v-pth").value = "";
  $("v-index-file").value = "";
  editorStatus("");
  $("voice-editor").hidden = true;
  updateSaveState();
}
async function applyEditor() {
  if (busy) return;
  const local = $("v-source").value === "local";
  const weights = local ? $("v-pth").files[0] : null;
  const indexFile = local ? $("v-index-file").files[0] : null;
  const v = { __template_key: "voice" };
  for (const [id, key] of EDITOR) v[key] = $(id).value.trim();
  v.local_model_id = local ? voices[editing]?.local_model_id || "" : "";
  if (local) v.model_url = "";
  v.pitch = Number(v.pitch || 0);
  v.index_rate = Number(v.index_rate === "" ? 0.75 : v.index_rate);
  v.protect = Number(v.protect === "" ? 0.33 : v.protect);
  v.enabled = $("v-enabled").checked;
  if (!v.label) v.label = v.name;
  const problem = !NAME_RE.test(v.name) ? "音色名只能包含中文、假名、英文、数字、_ 或 -，最多 32 字且不含空格。"
    : local && !weights && (!v.local_model_id || indexFile) ? "请选择 RVC v2 的 .pth 模型文件。"
    : !local && !/^https:\/\/\S+$/.test(v.model_url) ? "模型 zip 链接必须是 https:// 开头的直链。"
    : v.preview_url && !/^https:\/\/\S+$/.test(v.preview_url) ? "试听音频链接必须是 https:// 开头的直链。"
    : !Number.isInteger(v.pitch) || v.pitch < -24 || v.pitch > 24 ? "升降调必须是 -24～24 的整数。"
    : Boolean(v.vocal_low) !== Boolean(v.vocal_high) ? "请同时填写擅长的最低音和最高音。"
    : !(v.index_rate >= 0 && v.index_rate <= 1) ? "index_rate 必须在 0～1 之间。"
    : !(v.protect >= 0 && v.protect <= 0.5) ? "protect 必须在 0～0.5 之间。"
    : voices.some((other, i) => i !== editing && other.name.toLowerCase() === v.name.toLowerCase()) ? `音色名「${v.name}」已存在。` : "";
  if (problem) { editorStatus(problem, true); return; }

  for (const [file, suffix] of [[weights, ".pth"], [indexFile, ".index"]]) {
    if (!file) continue;
    if (!file.name.toLowerCase().endsWith(suffix) || !file.size || file.size > state.voice_file_max_bytes) {
      editorStatus(`请选择不超过 100 MB 的非空 ${suffix} 文件。`, true);
      return;
    }
  }
  if (weights) {
    setBusy(true);
    try {
      editorStatus("正在上传 .pth 模型…");
      const uploaded = await bridge.upload("voices/upload", weights);
      v.local_model_id = uploaded.local_model_id;
      if (indexFile) {
        editorStatus("正在上传 .index 特征索引…");
        await bridge.upload(`voices/upload/${v.local_model_id}`, indexFile);
      }
    } catch (error) {
      editorStatus(error.message || "上传音色失败，请重试。", true);
      return;
    } finally {
      setBusy(false);
    }
  }
  let keep = $("default-voice").value;
  if (editing >= 0) {
    if (keep === voices[editing].name) keep = v.name;
    voices[editing] = v;
  } else {
    voices.push(v);
  }
  closeEditor();
  markDirty();
  renderLibrary(keep);
  notice("音色已更新。点击「保存全部设置」后生效。");
}

function renderWarnings() {
  const lines = [];
  if (state.config_error) lines.push(`当前配置无效：${state.config_error} 页面显示的是默认值，保存后将覆盖。`);
  if (!state.runtime.ffmpeg) lines.push("服务器未检测到 ffmpeg，无法校验音频或截取歌曲片段。请安装 ffmpeg 并加入 PATH 后重启 AstrBot。");
  if (state.runtime.last_error) lines.push(`最近一次生成失败：${state.runtime.last_error}`);
  $("warnings").textContent = lines.join("\n");
  $("warnings").hidden = !lines.length;
}
function renderClipStartLabel(prefix) {
  const automatic = $(prefix + "start-mode").value === "auto";
  $(prefix + "start-label").textContent = automatic ? "参考起点（秒）" : "片段起点（秒）";
  return automatic;
}
function renderSingingRange() {
  const automatic = renderClipStartLabel("clip-");
  const full = $("singing-range").value === "full";
  $("manual-full-upgrade-field").hidden = !full;
  const scope = full ? "整首额度用完时，" : "";
  $("range-help").textContent = scope + (automatic
    ? "按歌词时间轴选段。缺少可用时间轴时使用参考起点。"
    : "按设置的起点和时长生成片段。");
}
function renderProviderFields() {
  const useFlowBee = $("generation-provider").value === "flowbee";
  $("online-provider-field").hidden = !SHOW_REPLICATE;
  $("provider-help").hidden = !SHOW_REPLICATE;
  $("online-flowbee-voice-field").hidden = !useFlowBee;
  $("online-flowbee-voice-help").hidden = !useFlowBee;
  $("replicate-fields").hidden = useFlowBee;
  $("model").disabled = useFlowBee;
  $("flowbee-library").hidden = !useFlowBee;
  $("library").hidden = useFlowBee;
}
function credentialStatus(source) {
  if (source === "environment") return "来自环境变量";
  return source === "config" ? "已保存" : "尚未配置";
}
function renderUsage(usage = usageSnapshot) {
  if (!usage) return;
  usageSnapshot = usage;
  $("usage").textContent = `整首今日 ${usage.full_today} 首 · 片段近 24 小时 ${usage.clip_24h} 次`;
  if (!$("usage-details").open) return;
  const period = $("usage-period").value;
  for (const scope of ["groups", "users"]) {
    const body = $(`usage-${scope}`);
    const rows = usage[scope].map((item) => {
      const full = item[`full_${period}`];
      const clip = item[`clip_${period}`];
      return { id: item.id, full, clip, total: full + clip };
    }).filter((row) => row.total).sort((a, b) => b.total - a.total || a.id.localeCompare(b.id));
    const contents = document.createDocumentFragment();
    for (const { id, full, clip, total } of rows) {
      const row = el("tr");
      const header = el("th", "", id);
      header.scope = "row";
      row.append(header, ...[full, clip, total].map((count) => el("td", "", count)));
      contents.append(row);
    }
    if (!rows.length) {
      const row = el("tr");
      const cell = el("td", "muted", "暂无用量。");
      cell.colSpan = 4;
      row.append(cell);
      contents.append(row);
    }
    body.replaceChildren(contents);
  }
}
function renderDetune() {
  const limit = $("detune-limit");
  const cents = $("detune-cents");
  const max = limit.validity.valid ? limit.valueAsNumber : 200;
  cents.max = String(max);
  const valid = limit.validity.valid && cents.validity.valid;
  $("detune-badge").textContent = valid ? `默认 ±${cents.value} 音分` : "请检查幅度";
  $("detune-help").textContent = `请输入 1～${max} 之间的整数。`;
  $("detune-help").classList.toggle("error", !cents.validity.valid);
  $("detune-example").textContent = `/点歌 #1 -跑调${Math.min(max, 100)}`;
}

function render(next) {
  state = next;
  const s = state.settings;
  $("connection").textContent = "AstrBot 已连接";
  $("connection").className = "connection ready";
  $("version").textContent = `v${state.version}`;
  $("token-env").textContent = state.token_env;
  $("enabled").checked = s.enabled;
  $("open-library-to-all-groups").checked = s.open_library_to_all_groups;
  $("allow-private").checked = s.allow_private;
  $("library-only").checked = s.library_only;
  $("library-image-enabled").checked = s.library_image_enabled;
  $("library-shorten-titles").checked = s.library_shorten_titles;
  $("allow-user-mix").checked = s.allow_user_mix;
  $("groups").value = s.allowed_group_ids.join("\n");
  $("admin-qq-ids").value = s.admin_qq_ids.join("\n");
  $("spontaneous-group-enabled").checked = s.spontaneous_group_enabled;
  $("spontaneous-private-enabled").checked = s.spontaneous_private_enabled;
  $("spontaneous-groups").value = s.spontaneous_group_ids.join("\n");
  $("spontaneous-users").value = s.spontaneous_user_ids.join("\n");
  $("spontaneous-windows").value = s.spontaneous_windows.join("\n");
  $("spontaneous-full-enabled").checked = s.spontaneous_full_enabled;
  $("spontaneous-clip-enabled").checked = s.spontaneous_clip_enabled;
  $("spontaneous-song-mode").value = s.spontaneous_song_mode;
  spontaneousLists = {
    whitelist: new Set(s.spontaneous_song_whitelist),
    blacklist: new Set(s.spontaneous_song_blacklist),
  };
  renderSpontaneousSongs();
  $("holiday-enabled").checked = s.holiday_enabled;
  $("holiday-group-mode").value = s.holiday_group_mode;
  $("holiday-blacklist").value = s.holiday_group_blacklist.join("\n");
  $("holiday-whitelist").value = s.holiday_group_whitelist.join("\n");
  holidaySchedules = [...s.holiday_schedules];
  renderHolidayGroupMode();
  $("sing-pending-reply").value = s.sing_pending_reply;
  $("sing-ready-reply").value = s.sing_ready_reply;
  $("sing-stored-reply").value = s.sing_stored_reply;
  $("sing-full-limit-reply").value = s.sing_full_limit_reply;
  $("sing-clip-limit-reply").value = s.sing_clip_limit_reply;
  $("generation-provider").value = SHOW_REPLICATE ? s.generation_provider : "flowbee";
  $("flowbee-provider-help").hidden = SHOW_REPLICATE || s.generation_provider === "flowbee";
  $("flowbee-key").value = "";
  $("clear-flowbee-key").checked = false;
  $("flowbee-key").placeholder = s.flowbee_key_configured ? "已配置，留空保留" : "输入 FlowBee API Key";
  $("flowbee-key-state").textContent = credentialStatus(s.flowbee_key_source);
  flowbeeVoices = (s.flowbee_voice_ranges || []).map((entry) => ({ ...entry }));
  $("token").value = "";
  $("clear-token").checked = false;
  $("token").placeholder = s.key_configured ? "已配置，留空保留" : "r8_ 开头的 Replicate API Token";
  $("key-state").textContent = credentialStatus(s.key_source);
  $("model").value = s.replicate_model;
  $("model-version").value = s.replicate_model_version;
  renderPitch("pitch", s);
  $("pitch-strategy").value = s.auto_pitch ? "auto" : "manual";
  for (const [id, key] of NUMBERS) $(id).value = s[key];
  $("detune-reverb").checked = s.detune_reverb;
  renderDetune();
  $("singing-range").value = s.full_song ? "full" : "clip";
  $("manual-full-upgrade").checked = s.manual_full_upgrade !== false;
  $("clip-start-mode").value = s.auto_clip_start ? "auto" : "fixed";
  renderSingingRange();
  renderProviderFields();
  if (!addGenerationDraft?.edited) addGenerationDraft = fillGenerationFields("add-");
  updateStoredControls();
  voices = s.voices.map((v) => ({ ...v }));
  dirty = false;
  stale = false;
  closeEditor();
  closeFlowbeeEditor();
  closeHolidayEditor();
  renderLibrary(s.default_voice);
  renderFlowbeeLibrary(s.flowbee_voice);
  renderUsage(state.usage);
  renderConnection();
  renderWarnings();
  loadGroupNames(next);
  setBusy(false);
}
async function refreshSettings(discardDraft = false) {
  if (!state || busy || (!discardDraft && (document.hidden || refreshPending))) return;
  const previous = state;
  if (discardDraft) setBusy(true);
  else refreshPending = true;
  try {
    if (discardDraft) {
      render(await bridge.apiGet("state"));
      notice("");
      return;
    }
    const next = await bridge.apiGet("state", { revision: previous.revision, live: "1" });
    if (busy || state !== previous) return;
    const changed = next.revision !== previous.revision;
    if (changed && !hasSettingsDraft()) {
      render(next);
    } else {
      renderUsage(next.usage);
      if (stale !== changed) {
        stale = changed;
        updateSaveState();
      }
    }
    if (next.catalog_revision !== catalogRevision && !storedBusy) await loadStoredSongs();
  } catch (error) {
    // AstrBot briefly removes the routes when it reloads a plugin.
    if (discardDraft) notice(error.message || "无法重新读取设置，请重试。", true);
  } finally {
    if (discardDraft) setBusy(false);
    else refreshPending = false;
  }
}
function modelSize(bytes) {
  return `${(bytes / 1_000_000).toLocaleString("zh-CN", { maximumFractionDigits: 1 })} MB`;
}
function renderPitchModel() {
  const { cached_bytes: cached, size_bytes: total, downloaded_bytes: received, error: message } = pitchModel;
  const activity = pitchModelAction || pitchModel.activity;
  const complete = cached === total;
  const label = PITCH_MODEL_ACTIVITY[activity] || (
    cached == null ? "未下载" : complete ? "已缓存" : "缓存不完整"
  );
  const status = $("pitch-model-status");
  if (status.textContent !== label) status.textContent = label;
  status.classList.toggle("ready", complete && !activity && !message);
  const progress = $("pitch-model-progress");
  progress.hidden = activity !== "downloading";
  if (!progress.hidden) {
    progress.max = total;
    progress.value = received;
  }
  $("pitch-model-size").textContent = !progress.hidden
    ? `已下载 ${modelSize(received)} / ${modelSize(total)}`
    : cached == null ? `下载约 ${modelSize(total)}` : `缓存占用 ${modelSize(cached)}`;
  const error = $("pitch-model-error");
  if (error.textContent !== message) error.textContent = message;
  error.hidden = !message;
  $("pitch-model-download").textContent = complete ? "校验并修复" : "下载到服务器";
  $("pitch-model-download").disabled = Boolean(activity);
  $("pitch-model-delete").disabled = cached == null || Boolean(activity);
}
function pitchModelNotice(message, error = false) {
  const notice = $("pitch-model-notice");
  notice.textContent = message;
  notice.classList.toggle("error", error);
  notice.hidden = !message;
}
async function refreshPitchModel() {
  if (!state || document.hidden || $("settings-workspace").hidden || $("settings-pitch-model").hidden ||
      pitchModelRefreshPending || pitchModelAction) return;
  const revision = pitchModelRevision;
  pitchModelRefreshPending = true;
  try {
    const next = await bridge.apiGet("pitch-model");
    if (revision !== pitchModelRevision) return;
    pitchModel = next;
    renderPitchModel();
  } catch {
    if (!pitchModel) $("pitch-model-status").textContent = "状态读取失败";
  } finally {
    pitchModelRefreshPending = false;
  }
}
async function changePitchModel(action, endpoint, payload) {
  if (!pitchModel || pitchModelAction) return;
  if (pitchModel.activity) {
    pitchModelNotice("模型正在准备或分析原唱，请等当前操作结束。", true);
    return;
  }
  pitchModelRevision++;
  pitchModelAction = action;
  pitchModelNotice("");
  renderPitchModel();
  try {
    pitchModel = await bridge.apiPost(endpoint, payload);
    if (action === "deleting") pitchModelNotice("模型缓存已删除。");
  } catch (error) {
    pitchModelNotice(error.message || "模型操作失败，请重试。", true);
  } finally {
    pitchModelAction = "";
    renderPitchModel();
    refreshPitchModel();
  }
}
const pitchModelDeleteDialog = $("pitch-model-delete-dialog");
$("pitch-model-download").addEventListener("click", () => changePitchModel("checking", "pitch-model/download", {}));
$("pitch-model-delete").addEventListener("click", () => {
  pitchModelDeleteDialog.returnValue = "cancel";
  pitchModelDeleteDialog.showModal();
});
pitchModelDeleteDialog.addEventListener("close", () => {
  if (pitchModelDeleteDialog.returnValue === "delete") {
    changePitchModel("deleting", "pitch-model/delete", { confirmed: true });
  }
});
function renderConnection() {
  const s = state.settings;
  const groups = s.allowed_group_ids.length;
  const hasAdmins = s.admin_qq_ids.length > 0;
  const regularAccess = s.enabled && (groups > 0 || s.allow_private);
  const onlineReady = s.generation_provider === "flowbee"
    ? s.flowbee_key_configured
    : s.key_configured && s.voices.some((v) => v.enabled);
  const canPlay = storedSongs.length || ((!s.library_only || hasAdmins) && onlineReady);
  const badge = $("access-status");
  badge.hidden = settingsPanel.id !== "settings-access";
  badge.className = "badge";
  if (s.enabled && s.open_library_to_all_groups) {
    badge.textContent = storedSongs.length ? "已向所有群开放歌库" : "已向所有群开放歌库 · 暂无歌曲";
    badge.classList.toggle("ready", storedSongs.length > 0);
  } else if (!regularAccess && !hasAdmins) {
    badge.textContent = s.enabled ? "白名单为空 · 未开放私聊" : "群聊和普通私聊已关闭";
  } else if (!canPlay) badge.textContent = "等待导入歌曲或配置在线翻唱";
  else {
    if (!regularAccess) badge.textContent = "已开放管理员私聊";
    else badge.textContent = groups ? `已向 ${groups} 个群开放` : "已开放私聊";
    badge.classList.add("ready");
  }
}
function changes() {
  const result = {
    enabled: $("enabled").checked,
    open_library_to_all_groups: $("open-library-to-all-groups").checked,
    library_only: $("library-only").checked,
    library_image_enabled: $("library-image-enabled").checked,
    library_shorten_titles: $("library-shorten-titles").checked,
    allow_private: $("allow-private").checked,
    allow_user_mix: $("allow-user-mix").checked,
    detune_reverb: $("detune-reverb").checked,
    allowed_group_ids: idList("groups"),
    admin_qq_ids: idList("admin-qq-ids"),
    spontaneous_group_enabled: $("spontaneous-group-enabled").checked,
    spontaneous_private_enabled: $("spontaneous-private-enabled").checked,
    spontaneous_group_ids: idList("spontaneous-groups"),
    spontaneous_user_ids: idList("spontaneous-users"),
    spontaneous_windows: $("spontaneous-windows").value.split(/\r?\n/).map((line) => line.trim()).filter(Boolean),
    spontaneous_full_enabled: $("spontaneous-full-enabled").checked,
    spontaneous_clip_enabled: $("spontaneous-clip-enabled").checked,
    spontaneous_song_mode: $("spontaneous-song-mode").value,
    spontaneous_song_whitelist: [...spontaneousLists.whitelist],
    spontaneous_song_blacklist: [...spontaneousLists.blacklist],
    holiday_enabled: $("holiday-enabled").checked,
    holiday_group_mode: $("holiday-group-mode").value,
    holiday_group_blacklist: idList("holiday-blacklist"),
    holiday_group_whitelist: idList("holiday-whitelist"),
    holiday_schedules: holidaySchedules,
    sing_pending_reply: $("sing-pending-reply").value.trim(),
    sing_ready_reply: $("sing-ready-reply").value.trim(),
    sing_stored_reply: $("sing-stored-reply").value.trim(),
    sing_full_limit_reply: $("sing-full-limit-reply").value.trim(),
    sing_clip_limit_reply: $("sing-clip-limit-reply").value.trim(),
    generation_provider: $("generation-provider").value,
    flowbee_api_key: $("flowbee-key").value.trim(),
    flowbee_voice: $("flowbee-voice").value,
    flowbee_voice_ranges: flowbeeVoices.map((voice) => ({ ...voice })),
    full_song: $("singing-range").value === "full",
    manual_full_upgrade: $("manual-full-upgrade").checked,
    auto_clip_start: $("clip-start-mode").value === "auto",
    auto_pitch: $("pitch-strategy").value === "auto",
  };
  if ($("pitch").dataset.edited) result.pitch_semitones = $("pitch").valueAsNumber;
  if (SHOW_REPLICATE) {
    result.default_voice = $("default-voice").value;
    result.voices = voices.map((v) => ({ ...v }));
  }
  if (result.generation_provider === "replicate") {
    result.replicate_api_token = $("token").value.trim();
    result.replicate_model = $("model").value.trim();
    result.replicate_model_version = $("model-version").value.trim();
  }
  for (const [id, key] of NUMBERS) result[key] = Number($(id).value);
  return result;
}

for (const id of ["pitch", ...GENERATION_FORMS.map((prefix) => prefix + "pitch")]) {
  $(id).addEventListener("input", (event) => { event.currentTarget.dataset.edited = "true"; });
}

$("settings-form").addEventListener("input", (event) => {
  if (event.target.closest("[data-nodirty]")) return;
  markDirty();
  if (event.target.id === "groups") renderGroupWhitelist();
  if (["detune-limit", "detune-cents"].includes(event.target.id)) renderDetune();
  if (event.target.id === "default-voice") renderVoices();
  if (["flowbee-voice", "online-flowbee-voice"].includes(event.target.id)) selectFlowbeeDefault(event.target.value);
  if (["singing-range", "clip-start-mode"].includes(event.target.id)) renderSingingRange();
  if (event.target.id === "generation-provider") renderProviderFields();
  if (["pitch-strategy", "generation-provider", "default-voice"].includes(event.target.id)) renderOnlinePitchHelp();
});
for (const id of [
  "spontaneous-full-enabled", "spontaneous-clip-enabled", "spontaneous-song-mode",
  "spontaneous-song-search", "spontaneous-song-view",
]) {
  $(id).addEventListener("input", renderSpontaneousSongs);
}
$("spontaneous-song-search").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.isComposing) event.preventDefault();
});
$("holiday-group-mode").addEventListener("input", renderHolidayGroupMode);
$("holiday-add").addEventListener("click", () => openHolidayEditor(-1));
$("holiday-cancel").addEventListener("click", () => closeHolidayEditor(true));
$("holiday-apply").addEventListener("click", applyHolidayPlan);
$("holiday-date").addEventListener("input", (event) => event.target.setCustomValidity(""));
$("holiday-song").addEventListener("change", (event) => event.target.setCustomValidity(""));
$("holiday-song-search").addEventListener("input", () => renderHolidaySongOptions());
$("holiday-editor").addEventListener("keydown", (event) => {
  if (event.isComposing) return;
  if (event.key === "Enter" && event.target.matches("input")) {
    event.preventDefault();
    if (event.target.id !== "holiday-song-search") applyHolidayPlan();
  }
  if (event.key === "Escape") closeHolidayEditor(true);
});
$("flowbee-voice-add").addEventListener("click", () => openFlowbeeEditor());
$("flowbee-voice-search").addEventListener("input", renderFlowbeeVoices);
$("flowbee-editor-cancel").addEventListener("click", closeFlowbeeEditor);
$("flowbee-editor-apply").addEventListener("click", applyFlowbeeEditor);
$("flowbee-editor").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && event.target.matches("input")) {
    event.preventDefault();
    applyFlowbeeEditor();
  }
  if (event.key === "Escape" && !busy) closeFlowbeeEditor();
});
$("voice-search").addEventListener("input", renderVoices);
$("usage-details").addEventListener("toggle", () => renderUsage());
$("usage-period").addEventListener("change", () => renderUsage());
$("voice-gender").addEventListener("change", renderVoices);
$("voice-add").addEventListener("click", () => openEditor(-1));
$("v-source").addEventListener("change", () => {
  editorStatus("");
  renderVoiceSource();
});
$("v-pth").addEventListener("change", () => {
  const file = $("v-pth").files[0];
  if (file && !$("v-name").value.trim()) {
    $("v-name").value = file.name.replace(/\.pth$/i, "")
      .replace(/[^0-9A-Za-z_\-\u3040-\u30ff\u3400-\u9fff]/g, "_").slice(0, 32);
  }
});
$("editor-cancel").addEventListener("click", closeEditor);
$("editor-apply").addEventListener("click", applyEditor);
$("voice-editor").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && event.target.matches('input:not([type="file"])')) {
    event.preventDefault();
    applyEditor();
  }
  if (event.key === "Escape" && !busy) closeEditor();
});
$("reload-settings").addEventListener("click", () => refreshSettings(true));
$("settings-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (busy || !state) return;
  if (!$("holiday-editor").hidden) {
    revealSettingsPanel($("settings-holiday"));
    $("holiday-editor-status").hidden = false;
    $("holiday-apply").focus();
    return;
  }
  if (!$("flowbee-editor").hidden) {
    revealSettingsPanel($("settings-voices"));
    flowbeeEditorStatus("请先点击「确定」或「取消」完成音色编辑。");
    $("flowbee-editor-status").scrollIntoView({ block: "nearest" });
    return;
  }
  if (!$("voice-editor").hidden) {
    revealSettingsPanel($("settings-voices"));
    editorStatus("请先点击「确定」或「取消」完成音色编辑。", true);
    $("v-editor-status").scrollIntoView({ block: "nearest" });
    return;
  }
  const invalid = event.currentTarget.querySelector(":is(input, select, textarea):invalid");
  if (invalid) {
    revealSettingsPanel(invalid.closest("[data-settings-panel]"));
    const details = invalid.closest("details");
    if (details) details.open = true;
    event.currentTarget.reportValidity();
    return;
  }
  const updated = changes();
  const useFlowBee = updated.generation_provider === "flowbee";
  const payload = {
    revision: state.revision,
    changes: updated,
    clear_token: !useFlowBee && $("clear-token").checked,
    clear_flowbee_key: $("clear-flowbee-key").checked,
  };
  setBusy(true);
  $("save").textContent = "保存中…";
  try {
    render(await bridge.apiPost("settings/save", payload));
    notice("设置已保存。");
  } catch (error) {
    notice(error.message || "保存失败，请重试。", true);
    $("notice").scrollIntoView({ block: "nearest" });
  } finally {
    setBusy(false);
    $("save").textContent = "保存全部设置";
  }
});
$("check").addEventListener("click", async () => {
  if ($("token").value.trim() || $("clear-token").checked) { $("check-result").textContent = "请先保存 Token 修改再检查。"; return; }
  $("check").disabled = true;
  $("check-result").textContent = "检查中…";
  try {
    const result = await bridge.apiPost("replicate/check", {});
    $("check-result").textContent = `✓ 已连接 Replicate 账号 ${result.username || ""}`;
  } catch (error) {
    $("check-result").textContent = `✗ ${error.message || "连接失败"}`;
  } finally {
    $("check").disabled = false;
  }
});

function storedStatus(message, error = false) {
  $("stored-status").textContent = message;
  $("stored-status").classList.toggle("error", error);
}

function providerHasKey(provider) {
  return provider === "flowbee" ? state.settings.flowbee_key_configured : state.settings.key_configured;
}

function isStoredJobRunning(reference) {
  return storedJobs.some((job) => job.status === "running" && job.reference === reference);
}

function isFullJobRunning(recording) {
  return storedJobs.some((job) => job.status === "running" && job.full_song && job.recording === recording);
}

function storedJobsAtLimit() {
  return storedJobs.filter((job) => job.status === "running").length >= storedJobLimit;
}

function setStoredBusy(value) {
  storedBusy = value;
  if (value) catalogRequest++;
  updateStoredControls();
}

function updateStoredControls() {
  const disabled = storedBusy || !state;
  $("stored-import").disabled = disabled;
  $("stored-add-trigger").disabled = disabled;
  $("stored-export").disabled = disabled || exportPending || !storedSongs.length;
  $("stored-renumber").disabled = disabled || !catalogRevision;
  $("stored-preload-trigger").disabled = disabled || Boolean(preloadBatch) || !storedSongs.length;
  $("stored-preload-track").disabled = disabled || Boolean(preloadBatch);
  $("stored-edit-remark").disabled = disabled;
  $("stored-new-version").disabled = disabled;
  const candidate = visibleRecordings.get(selectedRecording)?.candidate;
  const fullRunning = Boolean(candidate && isFullJobRunning(candidate.recording));
  $("stored-generate-full").disabled = disabled || fullRunning;
  $("stored-generate-full").textContent = fullRunning ? "全曲生成中" : "生成全曲";
  const atLimit = storedJobsAtLimit();
  for (const action of $("stored-versions").querySelectorAll(".version-menu button")) {
    const provider = action.dataset.provider;
    action.disabled = disabled || isStoredJobRunning(action.dataset.jobReference)
      || Boolean(action.dataset.preloadVersion && preloadBatch)
      || Boolean(provider && (atLimit || !state.runtime.ffmpeg || !providerHasKey(provider)));
  }
  if (addGenerationDraft) renderGenerationFields("add-", addGenerationDraft);
  if ($("version-dialog").open) renderGenerationFields("version-", versionDraft);
}

function storedVersionNumber(song) {
  return song.version_number == null ? "" : `#${song.number}.${song.version_number}`;
}

function recordingTitle(song, title = song.title) {
  return song.artist ? `${title} — ${song.artist}` : title;
}

function formatAudioMegabytes(bytes) {
  return bytes > 0 && bytes < 10_000 ? "< 0.01" : (bytes / 1_000_000).toLocaleString("zh-CN", { maximumFractionDigits: 2 });
}

function storedRecordings() {
  const recordings = new Map();
  for (const song of [...storedSongs].sort((a, b) => a.number - b.number || a.version_number - b.version_number)) {
    if (!recordings.has(song.recording)) recordings.set(song.recording, []);
    recordings.get(song.recording).push(song);
  }
  return recordings;
}

function preferredVersion(versions) {
  return versions.find((song) => song.is_default) || versions.find((song) => song.full_song) || versions[0];
}

function missingRecordingTitle(key) {
  if (key.startsWith("netease:")) return `网易云 ${key.slice("netease:".length)}`;
  try {
    const [title, artist] = JSON.parse(key);
    return recordingTitle({ title, artist });
  } catch {
    return key;
  }
}

function spontaneousMembership(key, title, selected, action) {
  const label = el("label", "switch-label");
  const input = el("input");
  input.type = "checkbox";
  input.value = key;
  input.checked = selected.has(key);
  input.setAttribute("aria-label", `${action}《${title}》`);
  input.addEventListener("change", () => {
    if (input.checked) selected.add(key);
    else selected.delete(key);
    markDirty();
    renderSpontaneousSongs();
  });
  label.append(input, action);
  return label;
}

function renderSpontaneousSongs() {
  const mode = $("spontaneous-song-mode").value;
  const selected = spontaneousLists[mode];
  const list = $("spontaneous-song-list");
  const count = $("spontaneous-song-count");
  const view = $("spontaneous-song-view");
  $("spontaneous-mode-help").textContent = SPONTANEOUS_MODE_HELP[mode] || "";
  view.querySelector('option[value="listed"]').disabled = !selected;
  if (!selected && view.value === "listed") view.value = "all";
  if (!catalogRevision) {
    count.textContent = "";
    list.replaceChildren(el("li", "muted", catalogLoadFailed ? "无法读取歌库，请刷新页面。" : "正在读取歌库…"));
    return;
  }

  const full = $("spontaneous-full-enabled").checked;
  const clip = $("spontaneous-clip-enabled").checked;
  const scopes = { full, clip, unknown: full && clip };
  const query = $("spontaneous-song-search").value.trim().toLowerCase();
  const recordings = storedRecordings();
  for (const key of selected || []) {
    if (!recordings.has(key)) recordings.set(key, []);
  }
  const action = mode === "whitelist" ? "加入白名单" : "加入黑名单";
  const focusKey = list.contains(document.activeElement) ? document.activeElement.value : null;
  const rows = document.createDocumentFragment();
  let nextFocus = null;
  let playableCount = 0;
  for (const [key, versions] of recordings) {
    const listed = selected?.has(key);
    const allowed = mode === "all" || (mode === "whitelist" ? listed : !listed);
    const playable = allowed && preferredVersion(versions.filter((song) => scopes[song.scope]));
    if (playable) playableCount++;
    if ((view.value === "listed" && !listed) || (view.value === "playable" && !playable)) continue;
    const song = preferredVersion(versions);
    const title = song ? recordingTitle(song) : missingRecordingTitle(key);
    const number = song ? `#${song.number}` : "";
    const searchText = [title, song?.original_title, song?.netease_id, number].join(" ").toLowerCase();
    if (!searchText.includes(query)) continue;
    const identity = el("div");
    identity.append(el("strong", "", title));
    if (number) identity.append(el("code", "", number));
    const available = [...new Set(versions.map((entry) => STORED_SCOPE[entry.scope]))].join(" / ");
    const playback = playable ? `可播 ${STORED_SCOPE[playable.scope]}` : "暂不抽取";
    const detail = song ? `版本 ${available} · ${playback}` : "歌库中已无此曲目";
    identity.append(el("small", "muted", detail));
    const row = el("li");
    row.append(identity);
    if (selected) {
      const member = spontaneousMembership(key, title, selected, action);
      row.append(member);
      if (key === focusKey) nextFocus = member.firstElementChild;
    }
    rows.append(row);
  }
  const summary = `可随机播放 ${playableCount} 首`;
  count.textContent = selected ? `名单 ${selected.size} 首 · ${summary}` : summary;
  if (!rows.childElementCount) {
    rows.append(el("li", "muted", recordings.size ? "当前筛选没有匹配的曲目。" : "歌库暂无曲目。"));
  }
  list.replaceChildren(rows);
  if (nextFocus) nextFocus.focus({ preventScroll: true });
  else if (focusKey) view.focus();
}

function renderHolidayGroupMode() {
  const whitelist = $("holiday-group-mode").value === "whitelist";
  $("holiday-blacklist-field").hidden = whitelist;
  $("holiday-whitelist-field").hidden = !whitelist;
  $("holiday-group-help").textContent = whitelist
    ? "只发送到名单中机器人已加入的群。留空时暂停发送。"
    : "名单中的群不会收到节日歌曲。留空时发送到机器人已加入的所有群。";
}

function holidaySongLabel(song) {
  return [storedVersionNumber(song), recordingTitle(song), song.version_name,
    STORED_SCOPE[song.scope], song.voice].filter(Boolean).join(" · ");
}

function renderHolidayPlans() {
  const list = $("holiday-plans");
  const tracks = new Map(storedSongs.map((song) => [song.reference, song]));
  const editorOpen = !$("holiday-editor").hidden;
  $("holiday-add").disabled = editorOpen;
  $("holiday-add").setAttribute("aria-expanded", String(editorOpen));
  const rows = holidaySchedules.map((plan, index) => {
    const row = el("li");
    const info = el("div");
    const when = `${plan.date.length === 5 ? "每年 " : ""}${plan.date} ${plan.time}`;
    const song = tracks.get(plan.reference);
    let label = "正在读取歌曲版本…";
    if (song) label = holidaySongLabel(song);
    else if (catalogLoadFailed) label = "无法读取歌库";
    else if (catalogRevision) label = "歌库版本已不可用";
    info.append(el("strong", "", when), el("small", "muted", label));
    const edit = button("编辑", () => openHolidayEditor(index));
    const remove = button("删除", () => {
      holidaySchedules.splice(index, 1);
      markDirty();
      renderHolidayPlans();
      list.focus({ preventScroll: true });
    }, "quiet");
    edit.disabled = remove.disabled = editorOpen;
    edit.setAttribute("aria-label", `编辑 ${when} ${label}`);
    remove.setAttribute("aria-label", `删除 ${when} ${label}`);
    const actions = el("div", "save-actions");
    actions.append(edit, remove);
    row.append(info, actions);
    return row;
  });
  list.replaceChildren(...(rows.length ? rows : [el("li", "muted", "暂无发送计划。")]));
  if (editorOpen) renderHolidaySongOptions();
}

function renderHolidaySongOptions(selected = $("holiday-song").value) {
  const select = $("holiday-song");
  const query = $("holiday-song-search").value.trim().toLowerCase();
  const choices = [...storedSongs]
    .sort((a, b) => a.number - b.number || a.version_number - b.version_number)
    .map((song) => ({ song, label: holidaySongLabel(song) }))
    .filter(({ song, label }) => song.reference === selected
      || `${label} ${song.original_title} ${song.netease_id}`.toLowerCase().includes(query));
  let prompt = "选择歌库版本";
  if (!catalogRevision) prompt = catalogLoadFailed ? "无法读取歌库" : "正在读取歌库…";
  else if (!choices.length) prompt = storedSongs.length ? "没有匹配的版本" : "歌库暂无歌曲";
  const options = [new Option(prompt, ""), ...choices.map(({ label, song }) => new Option(label, song.reference))];
  const missing = selected && !choices.some(({ song }) => song.reference === selected);
  if (missing) {
    const option = new Option(catalogRevision ? "原歌曲版本已不可用" : prompt, selected);
    option.disabled = true;
    options.push(option);
  }
  select.replaceChildren(...options);
  select.value = selected;
  select.setCustomValidity(missing ? "请重新选择歌库版本。" : "");
}

function openHolidayEditor(index) {
  editingHoliday = index;
  const plan = holidaySchedules[index];
  const editor = $("holiday-editor");
  editor.hidden = editor.disabled = false;
  $("holiday-date").setCustomValidity("");
  $("holiday-date").value = plan?.date || "";
  $("holiday-time").value = plan?.time || "";
  $("holiday-song-search").value = "";
  renderHolidaySongOptions(plan?.reference || "");
  renderHolidayPlans();
  updateSaveState();
  $("holiday-date").focus();
}

function closeHolidayEditor(restoreFocus = false) {
  const editor = $("holiday-editor");
  editor.hidden = editor.disabled = true;
  $("holiday-editor-status").hidden = true;
  renderHolidayPlans();
  updateSaveState();
  if (restoreFocus) $("holiday-add").focus();
}

function applyHolidayPlan() {
  const date = $("holiday-date");
  const time = $("holiday-time");
  const song = $("holiday-song");
  date.value = date.value.trim();
  date.setCustomValidity("");
  if (!date.reportValidity()) return;
  const fullDate = date.value.length === 5 ? `2000-${date.value}` : date.value;
  const parsed = new Date(`${fullDate}T00:00:00Z`);
  if (fullDate.startsWith("0000-") || Number.isNaN(parsed.getTime()) || parsed.toISOString().slice(0, 10) !== fullDate) {
    date.setCustomValidity("请填写有效的公历日期。");
    date.reportValidity();
    return;
  }
  if (!time.reportValidity() || !song.reportValidity()) return;
  const plan = { date: date.value, time: time.value, reference: song.value };
  if (editingHoliday < 0) holidaySchedules.push(plan);
  else holidaySchedules[editingHoliday] = plan;
  markDirty();
  closeHolidayEditor(true);
}

function versionDetails(song) {
  const voice = song.voice || (song.provider === "flowbee" ? "平台默认音色" : "");
  const details = [
    `占用 ${formatAudioMegabytes(song.size_bytes)} MB`,
    song.online ? "在线点歌" : "", PROVIDER_NAMES[song.provider], voice,
  ];
  const params = song.parameters;
  if (params) {
    if (!song.full_song) {
      const start = params.auto_clip_start ? "按歌词自动选段" : `第 ${params.clip_start} 秒起`;
      details.push(`${start} · ${params.clip_duration} 秒`);
    }
    if (!song.pitch_label && Number.isInteger(params.pitch)) details.push(`保存的移调设置 ${displayedPitch(params)} 半音`);
  }
  if (song.pitch_label) details.push(song.pitch_label);
  const mix = params || song.mix;
  if (mix?.instrumental_volume != null) details.push(`伴奏 ${mix.instrumental_volume} dB`, `和声 ${mix.backup_vocals_volume} dB`);
  return details.filter(Boolean).join(" · ");
}

function storedVersionRow(song, preferred) {
  const entry = el("li", "stored-version");
  entry.dataset.reference = song.reference;
  const reference = storedVersionNumber(song);
  const version = [song.version_name, STORED_SCOPE[song.scope]].filter(Boolean).join(" · ");
  const label = el("div", "stored-version-label");
  const title = el("span", "stored-version-title");
  title.append(el("strong", "", version));
  if (preferred) title.append(el("span", "stored-default", song.is_default ? "默认" : "默认点播"));
  label.append(title, el("small", "muted", [reference, versionDetails(song)].filter(Boolean).join(" · ")));
  const play = button("", () => playStoredVersion(song), "play-control");
  play.dataset.label = `《${song.title}》 ${reference}`;

  const menu = el("details", "version-menu");
  const summary = el("summary", "", "⋯");
  summary.setAttribute("aria-label", `${reference} 版本操作`);
  const actions = el("div", "version-actions");
  const chooseAction = (action) => () => {
    menu.open = false;
    summary.focus({ preventScroll: true });
    action();
  };
  const defaultAction = song.is_default ? "取消默认" : "设为默认";
  const preload = button("预载该版本", chooseAction(() => preloadSongs([song])));
  preload.dataset.preloadVersion = "true";
  preload.setAttribute("aria-label", `预载《${song.title}》 ${reference}`);
  const chooseDefault = button(defaultAction, chooseAction(() => setDefaultVersion(song)));
  chooseDefault.setAttribute("aria-label", `${defaultAction}《${song.title}》 ${reference}`);
  const edit = button("调整参数", chooseAction(() => openVersionDialog(song, { replacing: true })));
  edit.setAttribute("aria-label", `调整参数《${song.title}》 ${reference}`);
  const regenerate = button("重新生成", chooseAction(() => startStoredGeneration("library/regenerate", { reference: song.reference })));
  regenerate.dataset.provider = song.provider || "flowbee";
  regenerate.dataset.jobReference = song.reference;
  regenerate.setAttribute("aria-label", `重新生成《${song.title}》 ${reference}`);
  const remove = button("删除", chooseAction(() => confirmStoredDelete(song)), "secondary danger");
  remove.dataset.jobReference = song.reference;
  remove.setAttribute("aria-label", `删除《${song.title}》 ${reference}`);
  const addToList = button("加入歌单", chooseAction(() => listening.choose(song)));
  actions.append(addToList, preload, chooseDefault, edit, regenerate, remove);
  menu.append(summary, actions);
  entry.append(play, label, menu);
  return entry;
}

function renderStoredDetail(selection) {
  const list = $("stored-versions");
  const focused = document.activeElement?.closest(".stored-version");
  const focusedControl = document.activeElement?.matches("summary") ? "summary" : ".play-control";
  $("stored-detail").hidden = !selection;
  $("stored-detail-empty").hidden = Boolean(selection);
  if (!selection) {
    list.replaceChildren();
    updateStoredControls();
    return;
  }
  const { song, versions, count, candidate } = selection;
  $("stored-new-version").hidden = Boolean(candidate);
  $("stored-generate-full").hidden = !candidate;
  $("stored-title-display").textContent = song.title;
  $("stored-artist-display").textContent = song.artist;
  $("stored-artist-display").hidden = !song.artist;
  $("stored-copy-command").textContent = `/点歌 #${song.number}`;
  $("stored-source-display").textContent = `网易云 ${song.netease_id}`;
  $("stored-source-display").hidden = !song.netease_id;
  $("stored-detail-count").textContent = versions.length === count ? count : `${versions.length} / ${count}`;
  const rows = versions.map((entry) => storedVersionRow(entry, entry.reference === song.reference));
  list.replaceChildren(...rows);
  updateStoredControls();
  renderPreviewPlayback();
  if (focused) {
    const row = rows.find((entry) => entry.dataset.reference === focused.dataset.reference);
    (row?.querySelector(focusedControl) || $("stored-title-display")).focus({ preventScroll: true });
  }
}

function selectStoredRecording(recording, open = false) {
  visibleRecordings.get(selectedRecording)?.row.removeAttribute("aria-current");
  selectedRecording = recording;
  const selection = visibleRecordings.get(recording);
  selection?.row.setAttribute("aria-current", "true");
  renderStoredDetail(selection);
  if (open && compactLibrary.matches) {
    collapseCompactPreview();
    $("song-library").setAttribute("data-detail-open", "");
    $("stored-title-display").focus({ preventScroll: true });
    window.scrollTo(0, 0);
  }
}

function storedRecordingRow(song, count, recording) {
  const row = button("", () => selectStoredRecording(recording, true), "stored-columns stored-track");
  row.dataset.recording = recording;
  const identity = el("span", "stored-track-title");
  identity.append(el("strong", "", song.title));
  if (song.artist) identity.append(el("small", "muted", song.artist));
  const scope = el("span");
  scope.append(el("span", `stored-scope ${song.scope || "unknown"}`, STORED_SCOPE[song.scope] || STORED_SCOPE.unknown));
  row.append(el("code", "stored-number", `#${song.number}`), identity, el("span", "stored-versions-count", count), scope);
  row.setAttribute("aria-label", `${recordingTitle(song)}，#${song.number}，${count} 个版本，默认点播 ${scope.textContent}`);
  return row;
}

function renderStoredSongs() {
  const query = $("stored-search").value.trim().toLowerCase();
  const scope = $("stored-filter").querySelector("input:checked").value;
  const candidatesOnly = scope === "candidate";
  const list = $("stored-list");
  const focusedRecording = document.activeElement?.dataset.recording;
  const recordings = storedRecordings();
  const content = document.createDocumentFragment();
  const results = new Map();
  let shownVersions = 0;
  let fullCount = 0;
  let clipCount = 0;
  let candidateCount = 0;
  for (const [recording, versions] of recordings) {
    const full = versions.filter((song) => song.scope === "full");
    const clips = versions.filter((song) => song.scope === "clip");
    fullCount += full.length;
    clipCount += clips.length;
    const candidate = !full.length && clips.length ? preferredVersion(clips) : null;
    if (candidate) candidateCount++;
    if (candidatesOnly && !candidate) continue;
    const visibleVersions = { full, clip: clips, candidate: clips }[scope] || versions;
    if (!visibleVersions.length) continue;
    if (query && !visibleVersions.some((song) => [
      song.title, song.original_title, song.artist, song.netease_id, song.voice, song.version_name,
      `#${song.number}`, storedVersionNumber(song), song.reference,
    ].join(" ").toLowerCase().includes(query))) continue;
    const seed = preferredVersion(versions);
    const item = el("li", "stored-recording");
    const row = storedRecordingRow(seed, versions.length, recording);
    item.append(row);
    content.append(item);
    results.set(recording, {
      song: seed, versions: visibleVersions, count: versions.length, row, candidate: candidatesOnly ? candidate : null,
    });
    shownVersions += visibleVersions.length;
  }
  if (!results.size) {
    let empty = "没有匹配的歌曲。";
    if (candidatesOnly && !candidateCount) empty = "暂无待生成全曲的曲目。";
    else if (!storedSongs.length) empty = "歌库暂无歌曲。可添加歌曲或导入 MP3。";
    const pending = catalogLoadFailed ? "无法读取歌库，请刷新页面。" : "正在读取歌库…";
    content.append(el("li", "library-empty", catalogRevision ? empty : pending));
  }

  if (!results.has(selectedRecording)) $("song-library").removeAttribute("data-detail-open");
  list.replaceChildren(content);
  visibleRecordings = results;
  selectStoredRecording(results.has(selectedRecording) ? selectedRecording : results.keys().next().value || "");
  if (focusedRecording) (results.get(focusedRecording)?.row || $("stored-search")).focus({ preventScroll: true });
  $("stored-results").textContent = !catalogRevision ? "" : scope !== "all" || query
    ? `筛选结果 ${results.size} 首 · ${shownVersions} 个版本`
    : `共 ${recordings.size} 首曲目`;
  $("stored-candidate-help").hidden = !candidatesOnly;
  $("stored-candidate-count").textContent = catalogRevision ? ` ${candidateCount}` : "";
  const totalBytes = storedSongs.reduce((total, song) => total + song.size_bytes, 0);
  $("stored-count").textContent = catalogRevision ? recordings.size : "—";
  $("stored-version-count").textContent = catalogRevision ? storedSongs.length : "—";
  $("stored-full-count").textContent = catalogRevision ? fullCount : "—";
  $("stored-clip-count").textContent = catalogRevision ? clipCount : "—";
  $("stored-size").textContent = catalogRevision ? formatAudioMegabytes(totalBytes) : "—";
}

function renderCatalog() {
  listening.catalog(storedRecordings());
  const audioKeys = new Set(storedSongs.map(audioCacheKey));
  for (const [key, audio] of recentAudio) {
    if (!audioKeys.has(key)) {
      recentAudio.delete(key);
      recentAudioBytes -= audio.size;
    }
  }
  const playingSong = storedSongs.find((song) => song.reference === previewReference);
  if (playingSong && (playingSong.audio_revision || "") === previewRevision) renderPreviewSong(playingSong);
  else if (previewReference) resetPreview();
  renderStoredSongs();
  renderSpontaneousSongs();
  renderHolidayPlans();
  renderConnection();
  if (preloadDialog.open) {
    renderPreloadChoices();
    renderPreloadSummary();
  }
}

function readAudioBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result.split(",", 2)[1]);
    reader.onerror = () => reject(new Error("读取 MP3 失败。"));
    reader.readAsDataURL(file);
  });
}

function storedFields() {
  const title = $("stored-title").value.trim();
  if (!title) {
    $("stored-title").focus();
    return null;
  }
  return {
    title,
    artist: $("stored-artist").value.trim(),
    netease_id: $("stored-source").value.trim(),
  };
}

function storedAdded(song) {
  storedSongs = storedSongs.filter((entry) => entry.reference !== song.reference);
  storedSongs.push(song);
  renderCatalog();
  const detail = song.version_name ? ` · ${song.version_name}` : "";
  storedStatus(`《${song.title}》${detail} ${storedVersionNumber(song)} 已入库。`);
}

const addSongDialog = $("stored-add-dialog");
$("stored-add-trigger").addEventListener("click", () => {
  showImportStatus("");
  addSongDialog.showModal();
});
$("stored-back").addEventListener("click", () => {
  $("song-library").removeAttribute("data-detail-open");
  collapseCompactPreview();
  (visibleRecordings.get(selectedRecording)?.row || $("stored-search")).focus();
});
$("stored-edit-remark").addEventListener("click", () => openStoredRemark(visibleRecordings.get(selectedRecording).song));
$("stored-new-version").addEventListener("click", () => openVersionDialog(visibleRecordings.get(selectedRecording).song));
$("stored-generate-full").addEventListener("click", () => {
  const candidate = visibleRecordings.get(selectedRecording)?.candidate;
  if (candidate) openVersionDialog(candidate, { fullCandidate: true });
});
$("stored-copy-command").addEventListener("click", async () => {
  const source = $("stored-copy-command");
  try {
    await navigator.clipboard.writeText(source.textContent);
    storedStatus("点歌命令已复制。");
  } catch {
    const range = document.createRange();
    range.selectNodeContents(source);
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
    storedStatus("点歌命令已选中，可手动复制。");
  }
});
document.addEventListener("click", (event) => {
  for (const menu of $("stored-versions").querySelectorAll(".version-menu[open]")) {
    if (!menu.contains(event.target)) menu.open = false;
  }
});
$("stored-versions").addEventListener("keydown", (event) => {
  const menu = event.target.closest(".version-menu[open]");
  if (event.key !== "Escape" || !menu) return;
  menu.open = false;
  menu.querySelector("summary").focus();
});

function openStoredRemark(song) {
  if (storedBusy) return;
  const dialog = $("stored-remark-dialog");
  dialog.dataset.reference = song.reference;
  $("stored-remark-song").textContent = `原曲 ${recordingTitle(song, song.original_title)}`;
  $("stored-remark-input").value = song.remark;
  $("stored-remark-status").hidden = true;
  dialog.showModal();
}

$("stored-remark-cancel").addEventListener("click", () => $("stored-remark-dialog").close());
$("stored-remark-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (storedBusy) return;
  const dialog = $("stored-remark-dialog");
  const input = $("stored-remark-input");
  const status = $("stored-remark-status");
  const save = $("stored-remark-save");
  setStoredBusy(true);
  save.disabled = true;
  input.readOnly = true;
  status.hidden = true;
  try {
    const { recording, remark } = await bridge.apiPost("library/remark", {
      reference: dialog.dataset.reference, remark: input.value,
    });
    storedSongs = storedSongs.map((entry) => entry.recording === recording
      ? { ...entry, title: remark || entry.original_title, remark } : entry);
    dialog.close();
    renderCatalog();
    storedStatus(remark ? "备注已保存。" : "备注已清空，已恢复原曲名。");
  } catch (error) {
    const message = error.message || "保存备注失败。";
    status.textContent = message;
    status.classList.add("error");
    status.hidden = false;
    if (!dialog.open) storedStatus(message, true);
  } finally {
    input.readOnly = false;
    save.disabled = false;
    setStoredBusy(false);
  }
});

function confirmStoredDelete(song) {
  const dialog = $("stored-delete-dialog");
  const name = song.version_name ? ` · ${song.version_name}` : "";
  $("stored-delete-message").textContent = `删除《${song.title}》${name} ${storedVersionNumber(song)} 及其音频文件？`;
  dialog.returnValue = "cancel";
  dialog.addEventListener("close", () => {
    if (dialog.returnValue === "delete") deleteStoredSong(song);
  }, { once: true });
  dialog.showModal();
}

async function deleteStoredSong(song) {
  if (storedBusy) return;
  setStoredBusy(true);
  storedStatus(`正在删除《${song.title}》…`);
  try {
    const result = await bridge.apiPost("library/delete", { reference: song.reference });
    storedSongs = storedSongs.filter((entry) => entry.reference !== result.reference);
    renderCatalog();
    storedStatus(`《${song.title}》 ${storedVersionNumber(song)} 已删除。`);
  } catch (error) {
    storedStatus(error.message || "删除失败。", true);
  } finally {
    setStoredBusy(false);
  }
}

async function setDefaultVersion(song) {
  if (storedBusy) return;
  setStoredBusy(true);
  try {
    const result = await bridge.apiPost("library/default", { reference: song.reference, enabled: !song.is_default });
    storedSongs = storedSongs.map((entry) => {
      if (entry.reference === result.reference) return { ...entry, is_default: result.is_default };
      if (result.is_default && entry.recording === song.recording) return { ...entry, is_default: false };
      return entry;
    });
    renderCatalog();
    storedStatus(`《${song.title}》 ${storedVersionNumber(song)} ${result.is_default ? "已设为默认点播版本。" : "已取消默认。"}`);
  } catch (error) {
    storedStatus(error.message || "保存默认版本失败。", true);
  } finally {
    setStoredBusy(false);
  }
}

$("stored-export").addEventListener("click", async () => {
  exportPending = true;
  updateStoredControls();
  storedStatus("正在打包并下载全库音频…");
  try {
    await bridge.download("library/export");
    storedStatus("已发起歌库 ZIP 下载。");
  } catch (error) {
    storedStatus(error.message || "歌库 ZIP 下载失败。", true);
  } finally {
    exportPending = false;
    updateStoredControls();
  }
});

const renumberDialog = $("stored-renumber-dialog");
$("stored-renumber").addEventListener("click", () => {
  renumberDialog.returnValue = "cancel";
  renumberDialog.showModal();
});
renumberDialog.addEventListener("close", async () => {
  if (renumberDialog.returnValue !== "renumber" || storedBusy) return;
  setStoredBusy(true);
  storedStatus("正在整理歌库序号…");
  try {
    const catalog = await bridge.apiPost("library/renumber", { confirmed: true });
    applyStoredCatalog(catalog);
    storedStatus(catalog.count ? `已整理 ${catalog.count} 首歌曲的序号。` : "歌库暂无歌曲，下次入库从 #1 开始编号。");
  } catch (error) {
    storedStatus(error.message || "整理歌库序号失败。", true);
  } finally {
    setStoredBusy(false);
  }
});

function updateStoredFilter() {
  renderStoredSongs();
  $("stored-list").scrollTop = 0;
}

$("stored-search").addEventListener("input", updateStoredFilter);
$("stored-filter").addEventListener("change", updateStoredFilter);
$("stored-file").addEventListener("change", () => {
  showImportStatus("");
  const file = $("stored-file").files[0];
  if (file && !$("stored-title").value.trim()) {
    $("stored-title").value = file.name.replace(/\.mp3$/i, "").slice(0, 80);
  }
});

function showImportStatus(message, error = false) {
  const status = $("stored-import-status");
  status.textContent = message;
  status.hidden = !message;
  status.classList.toggle("error", error);
  storedStatus(message, error);
}

$("stored-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const submit = $("stored-import");
  if (submit.disabled) return;
  const file = $("stored-file").files[0];
  if (!file || !/\.mp3$/i.test(file.name) || !file.size || file.size > 10 * 1024 * 1024) {
    showImportStatus("请选择不超过 10 MiB 的 MP3。", true);
    return;
  }
  const fields = storedFields();
  if (!fields) {
    showImportStatus("请填写歌名。", true);
    return;
  }
  setStoredBusy(true);
  showImportStatus("正在上传和校验 MP3…");
  try {
    const result = await bridge.apiPost("library/import", {
      ...fields,
      voice: $("stored-voice").value.trim(),
      full_song: $("stored-scope").value === "full",
      audio_base64: await readAudioBase64(file),
    });
    $("stored-form").reset();
    for (const id of ["stored-title", "stored-artist", "stored-source"]) $(id).value = "";
    addGenerationDraft = fillGenerationFields("add-");
    addSongDialog.close();
    storedAdded(result.song);
  } catch (error) {
    showImportStatus(error.message || "导入失败。", true);
  } finally {
    setStoredBusy(false);
  }
});

function renderStoredJobs() {
  const running = storedJobs.filter((job) => job.status === "running");
  const finished = storedJobs.filter((job) => job.status !== "running");
  const jobs = [...running, ...finished];
  const first = jobs[0];
  const failures = finished.filter((job) => job.status === "failed").length;
  const list = $("stored-jobs");
  const openLogs = new Set(Array.from(list.querySelectorAll("details[open]"), (log) => log.dataset.jobId));
  $("stored-generation").hidden = !storedJobs.length;
  $("stored-job-count").textContent = `${running.length} / ${storedJobLimit}`;
  $("stored-job-active").hidden = !running.length;
  $("stored-job-latest").textContent = first ? [`《${first.title}》`, first.version_name].filter(Boolean).join(" · ") : "";
  const summary = $("stored-job-status");
  summary.classList.toggle("error", !running.length && failures > 0);
  summary.textContent = running.length
    ? `${running.length} 项正在生成`
    : failures ? `${failures} 项失败` : `${finished.length} 项已完成`;
  list.replaceChildren(...jobs.map((job) => {
    const action = job.replacing ? "重新生成" : "生成";
    const details = [`《${job.title}》`, job.version_name, storedVersionNumber(job.song || job), job.provider];
    let status = `正在${action}…`;
    if (job.status === "succeeded") status = job.replacing ? "已重新生成" : "已入库";
    const failed = job.status === "failed";
    if (failed) status = `${action}失败。${job.replacing ? "已保留原音频。" : ""}${job.error}`;
    const item = el("li", failed ? "error" : "", [...details, status, job.song?.pitch_label].filter(Boolean).join(" · "));
    if (job.logs?.length) {
      const log = el("details", "stored-job-log");
      log.dataset.jobId = job.id;
      log.open = openLogs.has(job.id);
      const steps = el("ol");
      steps.append(...job.logs.map((message) => el("li", "", message)));
      log.append(el("summary", "", "生成日志"), steps);
      item.append(log);
    }
    return item;
  }));
}

async function startStoredGeneration(endpoint, fields, prefix = "") {
  if (storedBusy) return;
  const dialog = $("version-dialog");
  setStoredBusy(true);
  storedStatus("正在提交生成任务…");
  if (prefix) generationHelp(prefix, "正在提交生成任务…");
  let message = "";
  try {
    const { job } = await bridge.apiPost(endpoint, fields);
    if (prefix === "version-" && dialog.open) dialog.close();
    if (prefix === "add-") {
      addGenerationDraft = fillGenerationFields(prefix);
      addSongDialog.close();
    }
    storedJobs = [job, ...storedJobs.filter((entry) => entry.reference !== job.reference)];
    renderStoredJobs();
    storedStatus(prefix === "add-" ? "已提交生成任务。" : "");
  } catch (error) {
    message = error.message || "提交失败。";
    storedStatus(message, true);
  } finally {
    setStoredBusy(false);
  }
  if (message && (prefix === "add-" || (prefix === "version-" && dialog.open))) {
    generationHelp(prefix, message, true);
  }
}

function generationHelp(prefix, message, error = false) {
  const help = $(prefix + "help");
  help.textContent = message;
  help.classList.toggle("error", error);
}

function generationFlowbeeVoice(prefix) {
  const selected = $(prefix + "flowbee-choice").value;
  return selected === CUSTOM_FLOWBEE_VOICE
    ? $(prefix + "flowbee-voice").value.trim() : selected.slice(FLOWBEE_VOICE_PREFIX.length);
}

function renderGenerationPitchHelp(prefix, draft) {
  const settings = state.settings;
  if ($(prefix + "provider").value === "flowbee") {
    const name = generationFlowbeeVoice(prefix) || (draft.platformVoice ? "" : settings.flowbee_voice);
    const entry = findFlowbeeVoice(name, settings.flowbee_voice_ranges || []);
    pitchModeHelp(prefix, entry?.vocal_low, entry?.vocal_high);
    return;
  }
  const name = $(prefix + "replicate-voice").value;
  const voice = settings.voices.find((entry) => entry.name === name);
  const range = name === STORED_REPLICATE_VOICE
    ? draft.source?.voice_range : [voice?.vocal_low, voice?.vocal_high];
  pitchModeHelp(prefix, ...(range || []));
}

function renderGenerationFields(prefix, draft) {
  const field = (name) => $(prefix + name);
  const provider = field("provider").value;
  const useFlowBee = provider === "flowbee";
  field("flowbee-field").hidden = !useFlowBee;
  const manualFlowBeeVoice = useFlowBee && field("flowbee-choice").value === CUSTOM_FLOWBEE_VOICE;
  field("flowbee-custom").hidden = !manualFlowBeeVoice;
  field("flowbee-voice").disabled = !manualFlowBeeVoice;
  field("replicate-field").hidden = useFlowBee;
  field("replicate-voice").disabled = useFlowBee;
  const full = field("scope").value === "full";
  field("scope").disabled = Boolean(draft.fullCandidate);
  field("clip-fields").hidden = full;
  field("start-mode").disabled = full;
  field("start").disabled = full;
  field("duration").disabled = full;
  renderClipStartLabel(prefix);
  const missing = !state.runtime.ffmpeg ? "服务器需要安装 ffmpeg 才能生成并入库。"
    : !providerHasKey(provider) ? `请先保存 ${useFlowBee ? "FlowBee API Key" : "Replicate API Token"}。`
    : !useFlowBee && field("replicate-voice").options.length === 1 ? "请先在音色库添加并保存 Replicate 音色。" : "";
  const atLimit = storedJobsAtLimit();
  const replacingRunning = draft.replacing && isStoredJobRunning(draft.source.reference);
  let candidateStatus = "";
  if (draft.fullCandidate) {
    const { recording, reference } = draft.source;
    if (isFullJobRunning(recording)) candidateStatus = "这首歌的全曲正在生成。";
    else if (!storedSongs.some((song) => song.reference === reference && song.scope === "clip")
      || storedSongs.some((song) => song.recording === recording && song.scope === "full")) {
      candidateStatus = "这首歌已移出候选列表。";
    }
  }
  const disabled = storedBusy || atLimit || Boolean(missing);
  field("fields").disabled = storedBusy;
  field("generate").disabled = disabled || replacingRunning || Boolean(candidateStatus);
  if (draft.replacing) field("save-copy").disabled = disabled;
  const details = [];
  if (draft.replacing) details.push(replacingRunning
    ? "此版本正在重新生成。另存会新增一个编号。" : "重新生成会更新当前编号，另存会新增一个编号。");
  if (draft.source?.online && !draft.source.parameters) {
    details.push("已用当前配置补齐该版本缺少的参数。");
  }
  details.push(`生成费用计入 ${PROVIDER_NAMES[provider]} 账户。`);
  const wait = atLimit ? `已同时生成 ${storedJobLimit} 首，请等其中一首完成。` : "";
  generationHelp(prefix, missing || candidateStatus || wait || details.join(""), Boolean(missing));
  renderGenerationPitchHelp(prefix, draft);
}

function fillGenerationFields(prefix, source = null, replacing = false) {
  const field = (name) => $(prefix + name);
  const settings = state.settings;
  const params = { ...settings, ...source?.mix, ...source?.parameters };
  const pitchParameters = { pitch: params.pitch, pitch_mode: params.pitch_mode };
  field("name").value = replacing ? source.version_name : "";
  const provider = settings.generation_provider;
  const otherProvider = provider === "flowbee" ? "replicate" : "flowbee";
  field("provider-field").hidden = !SHOW_REPLICATE;
  field("provider").value = SHOW_REPLICATE
    ? source?.provider || (providerHasKey(provider) || !providerHasKey(otherProvider) ? provider : otherProvider)
    : "flowbee";
  const full = source ? source.full_song : params.full_song;
  field("scope").value = full ? "full" : "clip";
  const autoClip = source && !source.full_song ? source.parameters?.auto_clip_start : params.auto_clip_start;
  field("start-mode").value = autoClip ? "auto" : "fixed";
  for (const [name, key] of GENERATION_NUMBERS) field(name).value = params[key];
  renderPitch(prefix + "pitch", pitchParameters);
  field("pitch-strategy").value = (source ? source.parameters?.auto_pitch : settings.auto_pitch) ? "auto" : "manual";
  const inputVoice = source?.voice || "";
  const flowbeeVoice = source?.provider === "replicate" ? "" : inputVoice;
  const platformVoice = source?.provider === "flowbee" && !source.voice && Boolean(source.online || source.parameters);
  const choice = field("flowbee-choice");
  const options = flowbeeGenerationOptions(settings, platformVoice);
  choice.replaceChildren(...options, new Option("手动输入完整音色名", CUSTOM_FLOWBEE_VOICE));
  const savedVoiceValue = FLOWBEE_VOICE_PREFIX + flowbeeVoice;
  if (flowbeeVoice) {
    choice.value = options.some((option) => option.value === savedVoiceValue)
      ? savedVoiceValue : CUSTOM_FLOWBEE_VOICE;
  }
  field("flowbee-voice").value = flowbeeVoice;
  const select = field("replicate-voice");
  select.replaceChildren(new Option("请选择音色", ""));
  const savedVoice = source?.provider === "replicate" && source.voice_name;
  if (savedVoice) select.add(new Option(`沿用原音色（${source.voice}）`, STORED_REPLICATE_VOICE));
  for (const voice of settings.voices) {
    select.add(new Option(`${voice.label}（${voice.name}）${voice.enabled ? "" : " · 已停用"}`, voice.name));
  }
  const wanted = (source?.voice_name || inputVoice).toLowerCase();
  const selected = settings.voices.find((voice) => [voice.name.toLowerCase(), voice.label.toLowerCase()].includes(wanted));
  const defaultVoice = settings.voices.find((voice) => voice.enabled && voice.name === settings.default_voice)
    || settings.voices.find((voice) => voice.enabled);
  select.value = savedVoice ? STORED_REPLICATE_VOICE : selected?.name || defaultVoice?.name || "";
  return { source, replacing, pitchParameters, platformVoice };
}

function openVersionDialog(source, { replacing = false, fullCandidate = false } = {}) {
  if (storedBusy || !state) return;
  versionDraft = { ...fillGenerationFields("version-", source, replacing), fullCandidate };
  if (fullCandidate) $("version-scope").value = "full";
  $("version-heading").textContent = fullCandidate ? "生成全曲" : replacing ? "调整版本参数" : "生成新版本";
  $("version-song").textContent = replacing
    ? `${recordingTitle(source)} · ${storedVersionNumber(source)}` : recordingTitle(source);
  $("version-generate").textContent = replacing ? "重新生成此版本" : "生成并入库";
  $("version-save-copy").hidden = !replacing;
  renderGenerationFields("version-", versionDraft);
  $("version-dialog").showModal();
}

function generationPayload(prefix, draft) {
  const field = (name) => $(prefix + name);
  const provider = field("provider").value;
  const voice = provider === "flowbee" ? generationFlowbeeVoice(prefix) : field("replicate-voice").value;
  if (provider === "flowbee" && field("flowbee-choice").value === CUSTOM_FLOWBEE_VOICE && !voice) {
    field("flowbee-voice").focus();
    generationHelp(prefix, "请输入 FlowBee 的完整音色名。", true);
    return null;
  }
  const { source, pitchParameters, platformVoice } = draft;
  const preserveFlowbeeVoice = provider === "flowbee" && source?.provider === "flowbee"
    && voice === source.voice && (voice || platformVoice);
  const pitch = field("pitch");
  const parameters = {
    full_song: field("scope").value === "full",
    auto_pitch: field("pitch-strategy").value === "auto",
    ...(pitch.dataset.edited ? { pitch: pitch.valueAsNumber } : pitchParameters),
  };
  if (!parameters.full_song) parameters.auto_clip_start = field("start-mode").value === "auto";
  for (const [name, key] of GENERATION_NUMBERS) {
    if (!field(name).disabled) parameters[key] = field(name).valueAsNumber;
  }
  return {
    provider, parameters, version_name: field("name").value.trim(),
    ...(!preserveFlowbeeVoice && voice !== STORED_REPLICATE_VOICE ? { voice } : {}),
  };
}

for (const prefix of GENERATION_FORMS) {
  const currentDraft = () => prefix === "add-" ? addGenerationDraft : versionDraft;
  const refreshFields = () => renderGenerationFields(prefix, currentDraft());
  const refreshPitchHelp = () => renderGenerationPitchHelp(prefix, currentDraft());
  $(prefix + "provider").addEventListener("change", refreshFields);
  $(prefix + "scope").addEventListener("change", refreshFields);
  $(prefix + "start-mode").addEventListener("change", () => renderClipStartLabel(prefix));
  $(prefix + "pitch-strategy").addEventListener("change", refreshPitchHelp);
  $(prefix + "flowbee-choice").addEventListener("change", () => {
    refreshFields();
    const input = $(prefix + "flowbee-voice");
    if (!input.disabled) input.focus();
  });
  $(prefix + "flowbee-voice").addEventListener("input", refreshPitchHelp);
  $(prefix + "replicate-voice").addEventListener("change", refreshPitchHelp);
}

$("add-form").addEventListener("input", () => { addGenerationDraft.edited = true; });
$("add-form").addEventListener("submit", (event) => {
  event.preventDefault();
  if ($("add-generate").disabled) return;
  const fields = storedFields();
  if (!fields) {
    generationHelp("add-", "请填写歌名。", true);
    return;
  }
  const payload = generationPayload("add-", addGenerationDraft);
  if (payload) startStoredGeneration("library/generate", { ...fields, ...payload }, "add-");
});

$("version-cancel").addEventListener("click", () => $("version-dialog").close());
$("version-form").addEventListener("submit", (event) => {
  event.preventDefault();
  if ((event.submitter || $("version-generate")).disabled) return;
  const payload = generationPayload("version-", versionDraft);
  if (!payload) return;
  const overwrite = versionDraft.replacing && event.submitter?.id !== "version-save-copy";
  startStoredGeneration(overwrite ? "library/regenerate" : "library/generate", {
    reference: versionDraft.source.reference,
    ...(versionDraft.fullCandidate ? { full_candidate: true } : {}),
    ...payload,
  }, "version-");
});

const preloadDialog = $("stored-preload-dialog");

function preloadTargets() {
  const all = $("preload-target").value === "all";
  const scope = $("preload-scope").value;
  return storedSongs.filter((song) => (all || preloadSelection.has(song.recording))
    && (scope === "all" || song.scope === scope));
}

function renderPreloadSummary() {
  const songs = preloadTargets();
  const size = songs.reduce((total, song) => total + song.size_bytes, 0);
  $("preload-summary").textContent = songs.length
    ? `${songs.length} 个版本 · 约 ${formatAudioMegabytes(size)} MB`
    : "当前范围内没有可预载的版本。";
  $("preload-start").disabled = !songs.length;
}

function renderPreloadChoices() {
  const picker = $("preload-picker");
  picker.hidden = $("preload-target").value !== "selection";
  if (picker.hidden) return;
  const query = $("preload-search").value.trim().toLowerCase();
  const scope = $("preload-scope").value;
  const choices = document.createDocumentFragment();
  for (const [recording, versions] of storedRecordings()) {
    const song = preferredVersion(versions);
    if (scope !== "all" && !versions.some((version) => version.scope === scope)) continue;
    if (query && ![`#${song.number}`, song.title, song.original_title, song.artist].join(" ").toLowerCase().includes(query)) continue;
    const row = el("li");
    const label = el("label", "switch-label");
    const checkbox = el("input");
    checkbox.type = "checkbox";
    checkbox.value = recording;
    checkbox.checked = preloadSelection.has(recording);
    label.append(checkbox, el("span", "", `#${song.number} · ${recordingTitle(song)}`));
    row.append(label);
    choices.append(row);
  }
  if (!choices.childElementCount) choices.append(el("li", "muted", "没有匹配的曲目。"));
  $("preload-list").replaceChildren(choices);
}

function openPreloadDialog(recording) {
  preloadSelection.clear();
  if (recording) preloadSelection.add(recording);
  $("preload-target").value = recording ? "selection" : "all";
  $("preload-scope").value = recording ? $("stored-filter").querySelector("input:checked").value : "all";
  $("preload-search").value = "";
  renderPreloadChoices();
  renderPreloadSummary();
  preloadDialog.showModal();
}

function preloadStatus(message, error = false) {
  const status = $("preload-status");
  status.textContent = message;
  status.classList.toggle("error", error);
}

async function preloadSongs(songs) {
  if (preloadBatch || !songs.length) return;
  preloadBatch = { stopped: false };
  updateStoredControls();
  const progress = $("preload-progress");
  const stop = $("preload-stop");
  $("stored-preload-progress").hidden = false;
  progress.max = songs.length;
  progress.value = 0;
  progress.hidden = false;
  stop.hidden = false;
  stop.disabled = false;
  let processed = 0;
  let failures = 0;
  let firstFailure = "";
  for (const song of songs) {
    if (preloadBatch.stopped) break;
    preloadStatus(`预载 ${processed} / ${songs.length} · ${song.title} ${storedVersionNumber(song)}`);
    try {
      await loadStoredAudio(song);
    } catch (error) {
      failures++;
      firstFailure ||= `《${song.title}》${storedVersionNumber(song)}：${error.message || "音频读取失败。"}`;
    }
    progress.value = ++processed;
  }
  const result = `已预载 ${processed - failures} / ${songs.length} 个版本`;
  const failed = failures ? ` · 失败 ${failures} 个 · ${firstFailure}` : "";
  const hint = processed > 0 && !failures ? "，刷新后可直接播放。" : "";
  preloadStatus(`${processed < songs.length ? "预载已停止。 " : ""}${result}${failed}${hint}`, failures > 0);
  preloadBatch = null;
  progress.hidden = true;
  stop.hidden = true;
  updateStoredControls();
}

$("stored-preload-trigger").addEventListener("click", () => openPreloadDialog());
$("stored-preload-track").addEventListener("click", () => openPreloadDialog(selectedRecording));
for (const id of ["preload-target", "preload-scope"]) {
  $(id).addEventListener("change", () => {
    renderPreloadChoices();
    renderPreloadSummary();
  });
}
$("preload-search").addEventListener("input", renderPreloadChoices);
$("preload-list").addEventListener("change", ({ target }) => {
  if (target.checked) preloadSelection.add(target.value);
  else preloadSelection.delete(target.value);
  renderPreloadSummary();
});
$("stored-preload-form").addEventListener("submit", (event) => {
  event.preventDefault();
  preloadDialog.close();
  preloadSongs(preloadTargets());
});
$("preload-stop").addEventListener("click", () => {
  preloadBatch.stopped = true;
  $("preload-stop").disabled = true;
  preloadStatus("正在完成当前音频，随后停止预载…");
});

function previewStatus(message, error = false) {
  const status = $("preview-status");
  status.textContent = message;
  status.title = message;
  status.classList.toggle("error", error);
}

function setPreviewCollapsed(collapsed) {
  const toggle = $("preview-toggle");
  const label = collapsed ? "展开播放器" : "折叠播放器";
  if (collapsed && $("preview-details").contains(document.activeElement)) toggle.focus({ preventScroll: true });
  previewDock.toggleAttribute("data-collapsed", collapsed);
  toggle.setAttribute("aria-expanded", String(!collapsed));
  toggle.setAttribute("aria-label", label);
  toggle.title = label;
}

function collapseCompactPreview() {
  if (compactPreview.matches && !previewDock.hidden) setPreviewCollapsed(true);
}

function resetPreview() {
  previewRequest++;
  previewReference = "";
  previewListId = "";
  skipOnError = false;
  previewRevision = "";
  if (previewURL) {
    previewPlayer.pause();
    previewPlayer.removeAttribute("src");
    previewPlayer.load();
    URL.revokeObjectURL(previewURL);
    previewURL = null;
  }
  $("preview-download").removeAttribute("href");
  $("preview-download").hidden = true;
  previewDock.hidden = true;
  previewStatus("");
  renderPreviewPlayback();
  renderPreviewTimeline();
}

function renderPreviewSong(song) {
  const reference = storedVersionNumber(song);
  const metadata = [song.artist, song.version_name, STORED_SCOPE[song.scope], reference].filter(Boolean).join(" · ");
  $("preview-name").textContent = song.title;
  $("preview-name").title = song.title;
  $("preview-meta").textContent = metadata;
  $("preview-meta").title = metadata;
  $("preview-download").download = `${[song.title, reference].filter(Boolean).join("-")}.mp3`;
}

function renderPreviewPlayback() {
  const ready = Boolean(previewURL && !previewPlayer.error);
  const playing = ready && !previewPlayer.paused && !previewPlayer.ended;
  listening.playback(previewReference, previewListId, playing, ready);
  const label = playing ? "暂停试听" : "播放试听";
  for (const control of previewDock.querySelectorAll("[data-preview-play]")) {
    control.disabled = !ready;
    control.classList.toggle("is-playing", playing);
    control.setAttribute("aria-label", label);
    control.title = label;
  }
  $("preview-mute").disabled = !ready;
  $("preview-volume").disabled = !ready;
  for (const row of $("stored-versions").children) {
    const active = row.dataset.reference === previewReference;
    const button = row.querySelector(".play-control");
    row.classList.toggle("is-current", active);
    button.classList.toggle("is-playing", active && playing);
    button.setAttribute("aria-label", `${active && playing ? "暂停" : "试听"}${button.dataset.label}`);
  }
}

function previewTime(seconds) {
  return `${Math.floor(seconds / 60)}:${String(Math.floor(seconds % 60)).padStart(2, "0")}`;
}

function renderPreviewTimeline() {
  const duration = previewURL && !previewPlayer.error && Number.isFinite(previewPlayer.duration) ? previewPlayer.duration : 0;
  const elapsed = duration ? Math.min(previewPlayer.currentTime, duration) : 0;
  const seek = $("preview-seek");
  seek.disabled = !duration;
  seek.max = duration;
  seek.value = elapsed;
  $("preview-backward").disabled = !duration;
  $("preview-forward").disabled = !duration;
  previewDock.style.setProperty("--preview-progress", `${duration ? elapsed / duration * 100 : 0}%`);
  const current = previewTime(elapsed);
  const total = previewTime(duration);
  $("preview-current").textContent = current;
  $("preview-duration").textContent = total;
  seek.setAttribute("aria-valuetext", `${current} / ${total}`);
}

function seekPreview(seconds) {
  if ($("preview-seek").disabled) return;
  previewPlayer.currentTime = Math.max(0, Math.min(seconds, previewPlayer.duration));
  renderPreviewTimeline();
}

function renderPreviewVolume() {
  const level = previewPlayer.muted ? 0 : previewPlayer.volume;
  $("preview-volume").value = level;
  $("preview-volume").setAttribute("aria-valuetext", `${Math.round(level * 100)}%`);
  $("preview-mute").setAttribute("aria-pressed", String(level === 0));
  $("preview-mute").title = level ? "静音" : "取消静音";
}

function audioCacheKey(song) {
  return song.audio_revision ? `${song.reference}:${song.audio_revision}` : "";
}

async function loadStoredAudio(song) {
  const key = audioCacheKey(song);
  if (!key) return fetchStoredAudio(bridge, song);
  const cached = recentAudio.get(key);
  if (cached) {
    recentAudio.delete(key);
    recentAudio.set(key, cached);
    return cached;
  }
  if (audioRequests.has(key)) return audioRequests.get(key);
  const request = fetchStoredAudio(bridge, song).then((audio) => {
    if (audio.size <= RECENT_AUDIO_LIMIT && storedSongs.some((entry) => audioCacheKey(entry) === key)) {
      while (recentAudioBytes + audio.size > RECENT_AUDIO_LIMIT) {
        const oldest = recentAudio.keys().next().value;
        recentAudioBytes -= recentAudio.get(oldest).size;
        recentAudio.delete(oldest);
      }
      recentAudio.set(key, audio);
      recentAudioBytes += audio.size;
    }
    return audio;
  }).finally(() => audioRequests.delete(key));
  audioRequests.set(key, request);
  return request;
}

function previewFailure(message) {
  // Skip a broken track during automatic transitions, but stop on consecutive failures.
  if (skipOnError && listening.skipFailed()) return;
  previewStatus(message, true);
}

async function previewAudio(song, listId = "", automaticAdvance = false) {
  const collapsed = previewDock.hidden ? compactPreview.matches : previewDock.hasAttribute("data-collapsed");
  resetPreview();
  previewReference = song.reference;
  previewListId = listId;
  skipOnError = automaticAdvance;
  previewRevision = song.audio_revision || "";
  renderPreviewSong(song);
  setPreviewCollapsed(collapsed);
  previewDock.hidden = false;
  renderPreviewPlayback();
  const request = previewRequest;
  previewStatus("正在读取歌库音频…");
  try {
    const audio = await loadStoredAudio(song);
    if (request !== previewRequest) return;
    previewURL = URL.createObjectURL(audio);
    previewPlayer.src = previewURL;
    $("preview-download").href = previewURL;
    $("preview-download").hidden = false;
    previewStatus("");
    renderPreviewPlayback();
    togglePreviewPlayback();
  } catch (error) {
    if (request === previewRequest) previewFailure(error.message || "无法试听该版本。");
  }
}

function togglePreviewPlayback() {
  if (!previewURL || previewPlayer.error) return;
  if (!previewPlayer.paused && !previewPlayer.ended) {
    previewPlayer.pause();
    return;
  }
  const request = previewRequest;
  previewPlayer.play().then(() => {
    if (request === previewRequest) previewStatus("");
  }).catch((error) => {
    if (request !== previewRequest || error.name === "AbortError") return;
    if (error.name === "NotAllowedError") previewStatus("点击播放按钮试听。");
    else previewFailure("该版本的音频无法播放。");
  });
}

function playStoredVersion(song) {
  if (song.reference === previewReference && previewURL && !previewPlayer.error) {
    previewListId = "";
    skipOnError = false;
    renderPreviewPlayback();
    togglePreviewPlayback();
  } else {
    previewAudio(song);
  }
}

$("preview-toggle").addEventListener("click", () => setPreviewCollapsed(!previewDock.hasAttribute("data-collapsed")));
$("preview-close").addEventListener("click", () => {
  const previous = $("stored-versions").querySelector(".is-current .play-control");
  const fallback = document.querySelector('.workspace-nav a[aria-current="page"]');
  resetPreview();
  (previous?.getClientRects().length ? previous : fallback)?.focus({ preventScroll: true });
});
compactPreview.addEventListener("change", collapseCompactPreview);
new ResizeObserver(() => {
  const height = Math.ceil(previewDock.getBoundingClientRect().height);
  document.documentElement.style.setProperty("--preview-clearance", height ? `calc(${height}px + var(--preview-bottom))` : "0px");
}).observe(previewDock);
for (const button of previewDock.querySelectorAll("[data-preview-play]")) {
  button.addEventListener("click", togglePreviewPlayback);
}
$("preview-seek").addEventListener("input", ({ target }) => seekPreview(target.valueAsNumber));
$("preview-backward").addEventListener("click", () => seekPreview(previewPlayer.currentTime - 10));
$("preview-forward").addEventListener("click", () => seekPreview(previewPlayer.currentTime + 10));
// Some mobile browsers leave volume adjustment to the device controls.
try {
  previewPlayer.volume = 0.5;
  $("preview-volume").hidden = previewPlayer.volume !== 0.5;
  previewPlayer.volume = 1;
} catch {
  $("preview-volume").hidden = true;
}
renderPreviewVolume();
$("preview-volume").addEventListener("input", ({ target }) => {
  const volume = target.valueAsNumber;
  if (volume) previewPlayer.volume = volume;
  previewPlayer.muted = volume === 0;
});
$("preview-mute").addEventListener("click", () => { previewPlayer.muted = !previewPlayer.muted; });
previewPlayer.addEventListener("volumechange", renderPreviewVolume);
for (const event of ["play", "pause", "ended"]) previewPlayer.addEventListener(event, renderPreviewPlayback);
for (const event of ["loadedmetadata", "durationchange", "timeupdate"]) previewPlayer.addEventListener(event, renderPreviewTimeline);
previewPlayer.addEventListener("play", () => {
  for (const audio of document.querySelectorAll("audio")) if (audio !== previewPlayer) audio.pause();
  listening.preloadNext();
});
previewPlayer.addEventListener("ended", () => {
  if (previewPlayer.ended && previewListId) listening.step(1, true);
});
previewPlayer.addEventListener("error", () => {
  if (!previewURL || !previewPlayer.error) return;
  renderPreviewPlayback();
  renderPreviewTimeline();
  previewFailure("该版本的音频无法播放。");
});
window.addEventListener("beforeunload", () => { if (previewURL) URL.revokeObjectURL(previewURL); });

async function loadStoredSongs() {
  const request = ++catalogRequest;
  const catalog = await bridge.apiGet("library/list");
  if (storedBusy || request !== catalogRequest) return;
  applyStoredCatalog(catalog);
}

function applyStoredCatalog(catalog) {
  const replaced = catalog.jobs.find((job) => job.reference === previewReference && job.replacing && job.status === "succeeded");
  if (replaced && !storedJobs.some((job) => job.id === replaced.id && job.status === "succeeded")) resetPreview();
  catalogRevision = catalog.revision;
  if (catalogLoadFailed) storedStatus("");
  catalogLoadFailed = false;
  storedSongs = catalog.songs;
  storedJobs = catalog.jobs;
  storedJobLimit = catalog.job_limit;
  renderCatalog();
  renderStoredJobs();
}

async function initialize() {
  if (!bridge) throw new Error("请从 AstrBot 管理面板的插件详情中打开本页面。");
  await bridge.ready();
  render(await bridge.apiGet("state"));
  listening.refresh();
  window.addEventListener("focus", listening.refresh);
  refreshPitchModel();
  refreshSongRequests();
  const refresh = () => {
    refreshSettings();
    refreshPitchModel();
    if (!document.hidden) {
      refreshSongRequests(requestList.page, true);
      refreshRequestDetail();
    }
  };
  window.addEventListener("focus", refresh);
  document.addEventListener("visibilitychange", refresh);
  setInterval(refresh, 5000);
  try {
    await loadStoredSongs();
  } catch (error) {
    catalogLoadFailed = true;
    listening.catalogError(error.message);
    renderStoredSongs();
    renderSpontaneousSongs();
    renderHolidayPlans();
    storedStatus(error.message || "无法读取歌库，请刷新页面。", true);
  }
}
initialize().catch((error) => {
  $("connection").textContent = "连接未完成";
  $("connection").className = "connection error";
  $("warnings").textContent = error.message || "无法读取配置，请刷新页面。";
  $("warnings").hidden = false;
});
