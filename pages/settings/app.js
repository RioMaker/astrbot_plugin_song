const bridge = window.AstrBotPluginView || window.AstrBotPluginPage;
const $ = (id) => document.getElementById(id);
const GENDER = { female: "女声", male: "男声", other: "其他" };
const NAME_RE = /^[0-9A-Za-z_\-\u3040-\u30ff\u3400-\u9fff]{1,32}$/;
const EDITOR = [["v-name", "name"], ["v-label", "label"], ["v-url", "model_url"], ["v-gender", "gender"], ["v-desc", "description"], ["v-preview", "preview_url"], ["v-pitch", "pitch"], ["v-index", "index_rate"], ["v-protect", "protect"]];
const NUMBERS = [
  ["timeout", "prediction_timeout_seconds"], ["clip-start", "clip_start"],
  ["clip-duration", "clip_duration"], ["pitch", "pitch"], ["instrumental", "instrumental_volume"],
  ["backup", "backup_vocals_volume"], ["cooldown", "cooldown_seconds"],
  ["per-user", "per_user_daily"], ["per-group", "per_group_daily"], ["total", "total_daily"],
  ["clip-per-user", "clip_per_user_daily"], ["clip-per-group", "clip_per_group_daily"],
  ["clip-total", "clip_total_daily"], ["concurrent", "max_concurrent"],
];
const STORED_SCOPE = { full: "整首", clip: "片段", unknown: "未标注" };
let state = null;
let groupNames = null;
let voices = [];
let storedSongs = [];
let catalogRevision = "";
let usageSnapshot = null;
let busy = false;
let storedBusy = false;
let testBusy = false;
let dirty = false;
let stale = false;
let refreshPending = false;
let editing = -1;
let testURL = null;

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
function hasSettingsDraft() {
  return dirty || !$("voice-editor").hidden;
}
function updateSaveState() {
  const hasDraft = hasSettingsDraft();
  $("save-state").textContent = stale
    ? "插件设置已在别处更新，请重新读取"
    : hasDraft ? "有未保存的修改" : "设置已同步";
  $("reload-settings").textContent = hasDraft ? "放弃修改并重新读取" : "重新读取";
}
function markDirty() {
  dirty = true;
  updateSaveState();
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
function renderTestVoices() {
  const settings = state.settings;
  const useFlowBee = settings.generation_provider === "flowbee";
  const select = $("test-voice");
  const current = select.value;
  select.replaceChildren();
  for (const v of settings.voices) select.add(new Option(`${v.label}（${v.name}）`, v.name));
  if (settings.voices.some((v) => v.name === current)) select.value = current;
  $("test-replicate-field").hidden = useFlowBee;
  $("test-flowbee-field").hidden = !useFlowBee;
  $("test-flowbee-voice").placeholder = settings.flowbee_voice || "留空使用平台默认音色";
  const platform = useFlowBee ? "FlowBee" : "Replicate";
  $("test-platform").textContent = `${platform} · 使用已保存的设置，生成会计费`;
  setTestBusy(testBusy);
}
function setTestBusy(value) {
  testBusy = value;
  const settings = state.settings;
  const noVoice = settings.generation_provider === "replicate" && !settings.voices.length;
  $("test-start").disabled = value || settings.library_only || noVoice;
}

function voiceCard(v, index, defaultName) {
  const card = el("article", `voice-card${v.enabled ? "" : " off"}`);
  const head = el("div", "voice-head");
  head.append(el("span", `voice-icon ${v.gender}`, v.gender === "female" ? "♀" : v.gender === "male" ? "♂" : "♪"));
  const title = el("div", "voice-title");
  const tags = [v.name, GENDER[v.gender]];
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
  } else {
    card.append(el("p", "voice-empty", "未设置试听音频，可在「试唱」中生成一段。"));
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
}

function openEditor(index) {
  editing = index;
  const v = index >= 0 ? voices[index] : { name: "", label: "", model_url: "", gender: "female", description: "", preview_url: "", pitch: 0, index_rate: 0.75, protect: 0.33, enabled: true };
  for (const [id, key] of EDITOR) $(id).value = v[key];
  $("v-enabled").checked = v.enabled;
  $("editor-title").textContent = index >= 0 ? `编辑音色 · ${v.label}` : "添加音色";
  $("voice-editor").hidden = false;
  updateSaveState();
  $("v-name").focus();
}
function closeEditor() {
  editing = -1;
  for (const [id] of EDITOR) $(id).value = "";
  $("voice-editor").hidden = true;
  updateSaveState();
}
function applyEditor() {
  const v = { __template_key: "voice" };
  for (const [id, key] of EDITOR) v[key] = $(id).value.trim();
  v.pitch = Number(v.pitch || 0);
  v.index_rate = Number(v.index_rate === "" ? 0.75 : v.index_rate);
  v.protect = Number(v.protect === "" ? 0.33 : v.protect);
  v.enabled = $("v-enabled").checked;
  if (!v.label) v.label = v.name;
  const problem = !NAME_RE.test(v.name) ? "音色名只能包含中文、假名、英文、数字、_ 或 -，最多 32 字且不含空格。"
    : !/^https:\/\/\S+$/.test(v.model_url) ? "模型 zip 链接必须是 https:// 开头的直链。"
    : v.preview_url && !/^https:\/\/\S+$/.test(v.preview_url) ? "试听音频链接必须是 https:// 开头的直链。"
    : !Number.isInteger(v.pitch) || v.pitch < -24 || v.pitch > 24 ? "升降调必须是 -24～24 的整数。"
    : !(v.index_rate >= 0 && v.index_rate <= 1) ? "index_rate 必须在 0～1 之间。"
    : !(v.protect >= 0 && v.protect <= 0.5) ? "protect 必须在 0～0.5 之间。"
    : voices.some((other, i) => i !== editing && other.name.toLowerCase() === v.name.toLowerCase()) ? `音色名「${v.name}」已存在。` : "";
  if (problem) { notice(problem, true); return; }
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
function renderSingingRange() {
  const full = $("singing-range").value === "full";
  $("range-help").textContent = full
    ? "在线点歌优先生成整首。整首额度用完时，按这里设置的起点和时长生成片段。"
    : "在线翻唱、面板试唱和预生成使用这里设置的片段起点与时长。";
}
function renderProviderFields() {
  const useFlowBee = $("generation-provider").value === "flowbee";
  $("replicate-fields").hidden = useFlowBee;
  $("model").disabled = useFlowBee;
  $("library").hidden = useFlowBee;
}
function credentialStatus(source) {
  if (source === "environment") return "来自环境变量";
  return source === "config" ? "已保存" : "尚未配置";
}
function renderUsage(usage = usageSnapshot) {
  if (!usage) return;
  usageSnapshot = usage;
  $("usage").textContent = `近 24 小时 · 整首 ${usage.full_24h} 首 · 片段 ${usage.clip_24h} 次`;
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
function render(next) {
  state = next;
  const s = state.settings;
  $("version").textContent = `v${state.version}`;
  $("token-env").textContent = state.token_env;
  $("enabled").checked = s.enabled;
  $("open-library-to-all-groups").checked = s.open_library_to_all_groups;
  $("allow-private").checked = s.allow_private;
  $("library-only").checked = s.library_only;
  $("allow-user-mix").checked = s.allow_user_mix;
  $("groups").value = s.allowed_group_ids.join("\n");
  $("admin-qq-ids").value = s.admin_qq_ids.join("\n");
  $("sing-pending-reply").value = s.sing_pending_reply;
  $("sing-ready-reply").value = s.sing_ready_reply;
  $("sing-stored-reply").value = s.sing_stored_reply;
  $("sing-full-limit-reply").value = s.sing_full_limit_reply;
  $("sing-clip-limit-reply").value = s.sing_clip_limit_reply;
  $("generation-provider").value = s.generation_provider;
  $("flowbee-key").value = "";
  $("clear-flowbee-key").checked = false;
  $("flowbee-key").placeholder = s.flowbee_key_configured ? "已配置，留空保留" : "输入 FlowBee API Key";
  $("flowbee-key-state").textContent = credentialStatus(s.flowbee_key_source);
  $("flowbee-voice").value = s.flowbee_voice;
  $("token").value = "";
  $("clear-token").checked = false;
  $("token").placeholder = s.key_configured ? "已配置，留空保留" : "r8_ 开头的 Replicate API Token";
  $("key-state").textContent = credentialStatus(s.key_source);
  $("model").value = s.replicate_model;
  $("model-version").value = s.replicate_model_version;
  const mode = $("pitch-mode");
  if (!mode.options.length) for (const [value, label] of Object.entries(state.pitch_modes)) mode.add(new Option(label, value));
  mode.value = s.pitch_mode;
  for (const [id, key] of NUMBERS) $(id).value = s[key];
  $("singing-range").value = s.full_song ? "full" : "clip";
  renderSingingRange();
  renderProviderFields();
  $("stored-flowbee-help").textContent = state.flowbee_key_configured
    ? `按已保存的设置生成${s.full_song ? "整首歌曲" : "自选片段"}。重新生成保留曲目的整首或片段类型，并应用已保存的演唱参数。费用计入你的 FlowBee 账户。`
    : "配置 FlowBee API Key 后，可生成新曲目或重新生成已入库歌曲。";
  $("stored-voice").placeholder = s.flowbee_voice ? `预生成默认使用 ${s.flowbee_voice}` : "";
  setStoredBusy(storedBusy);
  voices = s.voices.map((v) => ({ ...v }));
  dirty = false;
  stale = false;
  closeEditor();
  renderLibrary(s.default_voice);
  renderTestVoices();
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
function renderConnection() {
  const s = state.settings;
  const groups = s.allowed_group_ids.length;
  const hasAdmins = s.admin_qq_ids.length > 0;
  const regularAccess = s.enabled && (groups > 0 || s.allow_private);
  const onlineReady = s.generation_provider === "flowbee"
    ? s.flowbee_key_configured
    : s.key_configured && s.voices.some((v) => v.enabled);
  const canPlay = storedSongs.length || ((!s.library_only || hasAdmins) && onlineReady);
  const badge = $("connection");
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
    allow_private: $("allow-private").checked,
    allow_user_mix: $("allow-user-mix").checked,
    allowed_group_ids: idList("groups"),
    admin_qq_ids: idList("admin-qq-ids"),
    sing_pending_reply: $("sing-pending-reply").value.trim(),
    sing_ready_reply: $("sing-ready-reply").value.trim(),
    sing_stored_reply: $("sing-stored-reply").value.trim(),
    sing_full_limit_reply: $("sing-full-limit-reply").value.trim(),
    sing_clip_limit_reply: $("sing-clip-limit-reply").value.trim(),
    generation_provider: $("generation-provider").value,
    flowbee_api_key: $("flowbee-key").value.trim(),
    flowbee_voice: $("flowbee-voice").value.trim(),
    full_song: $("singing-range").value === "full",
    pitch_mode: $("pitch-mode").value,
  };
  if (result.generation_provider === "replicate") {
    result.replicate_api_token = $("token").value.trim();
    result.replicate_model = $("model").value.trim();
    result.replicate_model_version = $("model-version").value.trim();
    result.default_voice = $("default-voice").value;
    result.voices = voices.map((v) => ({ ...v }));
  }
  for (const [id, key] of NUMBERS) result[key] = Number($(id).value);
  return result;
}

$("settings-form").addEventListener("input", (event) => {
  if (event.target.closest("[data-nodirty]")) return;
  markDirty();
  if (event.target.id === "groups") renderGroupWhitelist();
  if (event.target.id === "default-voice") renderVoices();
  if (event.target.id === "singing-range") renderSingingRange();
  if (event.target.id === "generation-provider") renderProviderFields();
});
$("voice-search").addEventListener("input", renderVoices);
$("usage-details").addEventListener("toggle", () => renderUsage());
$("usage-period").addEventListener("change", () => renderUsage());
$("voice-gender").addEventListener("change", renderVoices);
$("voice-add").addEventListener("click", () => openEditor(-1));
$("editor-cancel").addEventListener("click", closeEditor);
$("editor-apply").addEventListener("click", applyEditor);
$("voice-editor").addEventListener("keydown", (event) => {
  if (event.key === "Enter") { event.preventDefault(); applyEditor(); }
  if (event.key === "Escape") closeEditor();
});
$("reload-settings").addEventListener("click", () => refreshSettings(true));
$("settings-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (busy || !state) return;
  if (!$("library").hidden && !$("voice-editor").hidden) {
    notice("请先点击「确定」或「取消」完成音色编辑。", true);
    return;
  }
  if (!$("settings-form").reportValidity()) return;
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
    notice("设置已保存，新的点歌请求会立即使用。");
  } catch (error) {
    notice(error.message || "保存失败，请重试。", true);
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

function setStoredBusy(value) {
  storedBusy = value;
  const disabled = value || !state;
  const generationDisabled = disabled || !state.flowbee_key_configured;
  $("stored-import").disabled = disabled;
  $("stored-generate").disabled = generationDisabled;
  for (const action of $("stored-list").querySelectorAll("button")) {
    action.disabled = action.hasAttribute("data-flowbee") ? generationDisabled : disabled;
  }
}

function renderStoredSongs() {
  const query = $("stored-search").value.trim().toLowerCase();
  const list = $("stored-list");
  list.replaceChildren();
  for (const song of storedSongs) {
    const details = [song.artist, song.voice].filter(Boolean).join(" · ");
    const reference = song.number == null ? song.reference : `#${song.number}`;
    if (query && !`${song.title} ${details} ${reference} ${song.reference}`.toLowerCase().includes(query)) continue;
    const entry = el("li");
    const label = el("div");
    label.append(el("strong", "", song.title));
    const info = [details, STORED_SCOPE[song.scope], song.custom_mix ? "自定义混音" : ""].filter(Boolean).join(" · ");
    if (info) label.append(el("small", "muted", info));
    const remove = button("删除", () => confirmStoredDelete(song, reference), "secondary danger");
    remove.setAttribute("aria-label", `删除《${song.title}》 ${reference}`);
    const actions = el("div", "stored-actions");
    actions.append(el("code", "", `/点歌 ${reference}`));
    if (!song.online) {
      const regenerate = button("重新生成", () => startStoredGeneration("library/regenerate", { reference: song.reference }));
      regenerate.setAttribute("data-flowbee", "");
      regenerate.setAttribute("aria-label", `重新生成《${song.title}》 ${reference}`);
      actions.append(regenerate);
    }
    actions.append(remove);
    entry.append(label, actions);
    list.append(entry);
  }
  if (!list.children.length) {
    list.append(el("li", "voice-empty", storedSongs.length ? "没有匹配的歌曲。" : "歌库暂无歌曲。"));
  }
  $("stored-count").textContent = `${storedSongs.length} 条`;
  setStoredBusy(storedBusy);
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
  return {
    title: $("stored-title").value.trim(),
    artist: $("stored-artist").value.trim(),
    voice: $("stored-voice").value.trim(),
    netease_id: $("stored-source").value.trim(),
  };
}

function storedAdded(song, replacing = false) {
  storedSongs = storedSongs.filter((entry) => entry.reference !== song.reference);
  storedSongs.push(song);
  storedSongs.sort((a, b) => a.title.localeCompare(b.title, "zh-CN"));
  if (!replacing) $("stored-search").value = "";
  renderStoredSongs();
  renderConnection();
  storedStatus(`《${song.title}》${replacing ? "已重新生成并替换歌库成品。" : "已入库。"}`);
}

function confirmStoredDelete(song, reference) {
  const dialog = $("stored-delete-dialog");
  $("stored-delete-message").textContent = `删除 ${reference}《${song.title}》及其音频文件？`;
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
    renderStoredSongs();
    renderConnection();
    storedStatus(`《${song.title}》已删除。`);
  } catch (error) {
    storedStatus(error.message || "删除失败。", true);
  } finally {
    setStoredBusy(false);
  }
}

$("stored-search").addEventListener("input", renderStoredSongs);
$("stored-file").addEventListener("change", () => {
  const file = $("stored-file").files[0];
  if (file && !$("stored-title").value.trim()) {
    $("stored-title").value = file.name.replace(/\.mp3$/i, "").slice(0, 80);
  }
});
$("stored-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const submit = $("stored-import");
  if (submit.disabled) return;
  const file = $("stored-file").files[0];
  if (!file || !/\.mp3$/i.test(file.name) || !file.size || file.size > 10 * 1024 * 1024) {
    storedStatus("请选择不超过 10 MiB 的 MP3。", true);
    return;
  }
  const fields = storedFields();
  setStoredBusy(true);
  storedStatus("正在上传和校验 MP3…");
  try {
    const result = await bridge.apiPost("library/import", {
      ...fields,
      full_song: $("stored-scope").value === "full",
      audio_base64: await readAudioBase64(file),
    });
    $("stored-form").reset();
    storedAdded(result.song);
  } catch (error) {
    storedStatus(error.message || "导入失败。", true);
  } finally {
    setStoredBusy(false);
  }
});

function showStoredJob(job) {
  if (job?.status === "running") {
    setStoredBusy(true);
    const action = job.replacing ? "重新生成" : "生成";
    storedStatus(`FlowBee 正在${action}${job.full_song ? "整首" : ""}《${job.title}》…`);
    setTimeout(async () => {
      try {
        showStoredJob((await bridge.apiGet("library/progress")).job);
      } catch (error) {
        setStoredBusy(false);
        storedStatus(error.message || "查询失败，刷新页面可继续查看。", true);
      }
    }, 3000);
    return;
  }
  setStoredBusy(false);
  if (job?.status === "succeeded") storedAdded(job.song, job.replacing);
  if (job?.status === "failed") {
    storedStatus(job.replacing ? `重新生成失败，已保留原音频。${job.error}` : job.error, true);
  }
}

async function startStoredGeneration(endpoint, fields) {
  if (storedBusy) return;
  setStoredBusy(true);
  storedStatus("正在提交 FlowBee 任务…");
  try {
    showStoredJob((await bridge.apiPost(endpoint, fields)).job);
  } catch (error) {
    setStoredBusy(false);
    storedStatus(error.message || "提交失败。", true);
  }
}

$("stored-generate").addEventListener("click", () => {
  const fields = storedFields();
  if (!fields.title) { $("stored-title").reportValidity(); return; }
  startStoredGeneration("library/generate", fields);
});

function testStatus(message, error = false) {
  $("test-status").textContent = message;
  $("test-status").classList.toggle("error", error);
}
async function showTestAudio(job) {
  const result = await bridge.apiGet(`test/${job.id}/audio`);
  if (result.content_type !== "audio/mpeg" || typeof result.audio_base64 !== "string") throw new Error("试唱音频格式无效。");
  const bytes = Uint8Array.from(atob(result.audio_base64), (c) => c.charCodeAt(0));
  if (testURL) URL.revokeObjectURL(testURL);
  testURL = URL.createObjectURL(new Blob([bytes], { type: "audio/mpeg" }));
  $("test-player").src = testURL;
  $("test-download").href = testURL;
  $("test-player-area").hidden = false;
  const artist = job.artist ? ` — ${job.artist}` : "";
  testStatus(`《${job.title}》${artist} · ${job.provider} · ${job.voice} · ${job.seconds} 秒${job.preview_only ? "（VIP 歌曲，仅试听片段）" : ""}`);
  try { await $("test-player").play(); } catch { /* autoplay may need another gesture */ }
}
function pollTest(id) {
  const started = Date.now();
  const tick = async () => {
    try {
      const job = await bridge.apiGet(`test/${id}`);
      if (job.status === "running") {
        testStatus(`${job.provider} 正在生成，已等待 ${Math.round((Date.now() - started) / 1000)} 秒。`);
        setTimeout(tick, 3000);
        return;
      }
      if (job.status === "failed") testStatus(job.error || "试唱失败。", true);
      else await showTestAudio(job);
    } catch (error) {
      testStatus(error.message || "查询试唱状态失败。", true);
    }
    setTestBusy(false);
  };
  setTimeout(tick, 2000);
}
$("test-start").addEventListener("click", async () => {
  const settings = state.settings;
  const useFlowBee = settings.generation_provider === "flowbee";
  const voice = useFlowBee ? $("test-flowbee-voice").value.trim() : $("test-voice").value;
  const song = $("test-song").value.trim();
  if (!song) { testStatus("请输入歌名。", true); return; }
  if (useFlowBee && !settings.flowbee_key_configured) {
    testStatus("请先配置并保存 FlowBee API Key。", true);
    return;
  }
  if (!useFlowBee && !settings.key_configured) {
    testStatus("请先配置并保存 Replicate Token。", true);
    return;
  }
  setTestBusy(true);
  $("test-player").pause();
  testStatus("正在提交试唱任务…");
  try {
    const job = await bridge.apiPost("test/start", { voice, song });
    pollTest(job.id);
  } catch (error) {
    setTestBusy(false);
    testStatus(error.message || "提交失败。", true);
  }
});
window.addEventListener("beforeunload", () => { if (testURL) URL.revokeObjectURL(testURL); });

async function loadStoredSongs(initial = false) {
  const catalog = await bridge.apiGet("library/list");
  if (storedBusy && !initial) return;
  catalogRevision = catalog.revision;
  storedSongs = catalog.songs;
  renderStoredSongs();
  renderConnection();
  if (initial) showStoredJob(catalog.job);
}

async function initialize() {
  if (!bridge) throw new Error("请从 AstrBot 管理面板的插件详情中打开本页面。");
  await bridge.ready();
  render(await bridge.apiGet("state"));
  window.addEventListener("focus", () => refreshSettings());
  document.addEventListener("visibilitychange", () => refreshSettings());
  setInterval(refreshSettings, 5000);
  try {
    await loadStoredSongs(true);
  } catch (error) {
    $("stored-count").textContent = "读取失败";
    storedStatus(error.message || "无法读取歌库，请刷新页面。", true);
  }
}
initialize().catch((error) => {
  $("connection").textContent = "连接未完成";
  $("connection").className = "badge error";
  notice(error.message || "无法读取配置，请刷新页面。", true);
});
