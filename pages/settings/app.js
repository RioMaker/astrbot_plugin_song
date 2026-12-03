const bridge = window.AstrBotPluginView || window.AstrBotPluginPage;
const $ = (id) => document.getElementById(id);
const GENDER = { female: "女声", male: "男声", other: "其他" };
const NAME_RE = /^[0-9A-Za-z_\-\u3040-\u30ff\u3400-\u9fff]{1,32}$/;
const EDITOR = [["v-name", "name"], ["v-label", "label"], ["v-url", "model_url"], ["v-gender", "gender"], ["v-desc", "description"], ["v-preview", "preview_url"], ["v-pitch", "pitch"], ["v-index", "index_rate"], ["v-protect", "protect"]];
const NUMBERS = [["timeout", "prediction_timeout_seconds"], ["clip-start", "clip_start"], ["clip-duration", "clip_duration"], ["pitch", "pitch"], ["instrumental", "instrumental_volume"], ["backup", "backup_vocals_volume"], ["cooldown", "cooldown_seconds"], ["per-user", "per_user_daily"], ["per-group", "per_group_daily"], ["total", "total_daily"], ["concurrent", "max_concurrent"]];
let state = null;
let voices = [];
let storedSongs = [];
let busy = false;
let dirty = false;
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
function markDirty() {
  dirty = true;
  $("save-state").textContent = "有未保存的修改";
}
function setBusy(value) {
  busy = value;
  $("fields").disabled = value || !state;
  $("save").disabled = value || !state;
}
function groupList() {
  return $("groups").value.split(/[\s,，;；]+/).filter(Boolean);
}
function updateGroupCount() {
  const count = groupList().length;
  $("group-count").textContent = count ? `已开放 ${count} 个群` : "空 · 所有群都被拒绝";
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
  const select = $("test-voice");
  const current = select.value;
  select.replaceChildren();
  for (const v of state.settings.voices) select.add(new Option(`${v.label}（${v.name}）`, v.name));
  if (state.settings.voices.some((v) => v.name === current)) select.value = current;
  $("test-start").disabled = state.settings.library_only || !state.settings.voices.length;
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
  $("v-name").focus();
}
function closeEditor() {
  editing = -1;
  for (const [id] of EDITOR) $(id).value = "";
  $("voice-editor").hidden = true;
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
  if (!state.runtime.ffmpeg) lines.push("服务器未检测到 ffmpeg，无法校验导入音频或截取歌曲片段。请安装 ffmpeg 并加入 PATH 后重启 AstrBot。");
  if (state.runtime.last_error) lines.push(`最近一次生成失败：${state.runtime.last_error}`);
  $("warnings").textContent = lines.join("\n");
  $("warnings").hidden = !lines.length;
}
function renderSingingRange() {
  const full = $("singing-range").value === "full";
  for (const id of ["clip-start", "clip-duration"]) {
    $(id).disabled = full;
    $(`${id}-field`).hidden = full;
  }
  $("range-help").textContent = full
    ? "从原曲开头生成到结束。需要完整音源，FlowBee 单首上限为 10 分钟。"
    : "默认从第 60 秒截取 25 秒。歌曲较短时，开始时间会自动前移。";
}
function render(next) {
  state = next;
  const s = state.settings;
  $("version").textContent = `v${state.version}`;
  $("token-env").textContent = state.token_env;
  $("enabled").checked = s.enabled;
  $("allow-private").checked = s.allow_private;
  $("library-only").checked = s.library_only;
  $("allow-user-mix").checked = s.allow_user_mix;
  $("groups").value = s.allowed_group_ids.join("\n");
  $("token").value = "";
  $("clear-token").checked = false;
  $("token").placeholder = s.key_configured ? "已配置；留空保留，输入新 Token 以替换" : "r8_ 开头的 Replicate API Token";
  $("key-state").textContent = s.key_source === "environment" ? "来自环境变量" : s.key_configured ? "已保存" : "尚未配置";
  $("model").value = s.replicate_model;
  $("model-version").value = s.replicate_model_version;
  const mode = $("pitch-mode");
  if (!mode.options.length) for (const [value, label] of Object.entries(state.pitch_modes)) mode.add(new Option(label, value));
  mode.value = s.pitch_mode;
  for (const [id, key] of NUMBERS) $(id).value = s[key];
  $("singing-range").value = s.full_song ? "full" : "clip";
  renderSingingRange();
  $("stored-flowbee-help").textContent = state.flowbee_key_configured
    ? `按已保存的设置生成${s.full_song ? "整首歌曲" : "自选片段"}，费用计入你的 FlowBee 账户。`
    : "设置 AstrBot 进程的 FLOWBEE_API_KEY 后，可从这里预生成并直接入库。";
  voices = s.voices.map((v) => ({ ...v }));
  closeEditor();
  renderLibrary(s.default_voice);
  renderTestVoices();
  const u = state.usage;
  $("usage").textContent = `最近 24 小时：${u.total_24h} 首 · ${u.active_users} 位用户`;
  renderConnection();
  renderWarnings();
  updateGroupCount();
  dirty = false;
  $("save-state").textContent = "设置已同步";
  setBusy(false);
}
function renderConnection() {
  const s = state.settings;
  const groups = s.allowed_group_ids.length;
  const canPlay = storedSongs.length || (!s.library_only && s.key_configured && s.voices.some((v) => v.enabled));
  const badge = $("connection");
  badge.className = "badge";
  if (!s.enabled) badge.textContent = "插件已停用";
  else if (!groups && !s.allow_private) badge.textContent = "白名单为空 · 未开放私聊";
  else if (!canPlay) badge.textContent = "等待导入歌曲或配置在线翻唱";
  else {
    badge.textContent = groups ? `已向 ${groups} 个群开放` : "已开放私聊";
    badge.classList.add("ready");
  }
}
function changes() {
  const result = {
    enabled: $("enabled").checked,
    library_only: $("library-only").checked,
    allow_private: $("allow-private").checked,
    allow_user_mix: $("allow-user-mix").checked,
    allowed_group_ids: groupList(),
    replicate_api_token: $("token").value.trim(),
    replicate_model: $("model").value.trim(),
    replicate_model_version: $("model-version").value.trim(),
    full_song: $("singing-range").value === "full",
    pitch_mode: $("pitch-mode").value,
    default_voice: $("default-voice").value,
    voices: voices.map((v) => ({ ...v })),
  };
  for (const [id, key] of NUMBERS) {
    if (result.full_song && (key === "clip_start" || key === "clip_duration")) continue;
    result[key] = Number($(id).value);
  }
  return result;
}

$("settings-form").addEventListener("input", (event) => {
  if (event.target.closest("[data-nodirty]")) return;
  markDirty();
  if (event.target.id === "groups") updateGroupCount();
  if (event.target.id === "default-voice") renderVoices();
  if (event.target.id === "singing-range") renderSingingRange();
});
$("voice-search").addEventListener("input", renderVoices);
$("voice-gender").addEventListener("change", renderVoices);
$("voice-add").addEventListener("click", () => openEditor(-1));
$("editor-cancel").addEventListener("click", closeEditor);
$("editor-apply").addEventListener("click", applyEditor);
$("voice-editor").addEventListener("keydown", (event) => {
  if (event.key === "Enter") { event.preventDefault(); applyEditor(); }
  if (event.key === "Escape") closeEditor();
});
$("settings-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (busy || !state) return;
  if (!$("voice-editor").hidden) { notice("请先点击「确定」或「取消」完成音色编辑。", true); return; }
  if (!$("settings-form").reportValidity()) return;
  const payload = { revision: state.revision, changes: changes(), clear_token: $("clear-token").checked };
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
  $("stored-import").disabled = value;
  $("stored-generate").disabled = value || !state.flowbee_key_configured;
}

function renderStoredSongs() {
  const query = $("stored-search").value.trim().toLowerCase();
  const list = $("stored-list");
  list.replaceChildren();
  for (const song of storedSongs) {
    const details = [song.artist, song.voice].filter(Boolean).join(" · ");
    if (query && !`${song.title} ${details} ${song.reference}`.toLowerCase().includes(query)) continue;
    const entry = el("li");
    const label = el("div");
    label.append(el("strong", "", song.title));
    const info = [details, song.full_song ? "整首" : ""].filter(Boolean).join(" · ");
    if (info) label.append(el("small", "muted", info));
    entry.append(label, el("code", "", `/点歌 ${song.reference}`));
    list.append(entry);
  }
  if (!list.children.length) {
    list.append(el("li", "voice-empty", storedSongs.length ? "没有匹配的歌曲。" : "歌库暂无歌曲。"));
  }
  $("stored-count").textContent = `${storedSongs.length} 首`;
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

function storedAdded(song) {
  storedSongs = storedSongs.filter((entry) => entry.reference !== song.reference);
  storedSongs.push(song);
  storedSongs.sort((a, b) => a.title.localeCompare(b.title, "zh-CN"));
  $("stored-search").value = "";
  renderStoredSongs();
  renderConnection();
  storedStatus(`《${song.title}》已入库。`);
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
    storedStatus(`FlowBee 正在生成${job.full_song ? "整首" : ""}《${job.title}》…`);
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
  if (job?.status === "succeeded") storedAdded(job.song);
  if (job?.status === "failed") storedStatus(job.error, true);
}

$("stored-generate").addEventListener("click", async () => {
  const fields = storedFields();
  if (!fields.title) { $("stored-title").reportValidity(); return; }
  setStoredBusy(true);
  storedStatus("正在提交 FlowBee 任务…");
  try {
    showStoredJob((await bridge.apiPost("library/generate", fields)).job);
  } catch (error) {
    setStoredBusy(false);
    storedStatus(error.message || "提交失败。", true);
  }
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
  testStatus(`《${job.title}》${artist} · ${job.voice} · ${job.seconds} 秒${job.preview_only ? "（VIP 歌曲，仅试听片段）" : ""}`);
  try { await $("test-player").play(); } catch { /* autoplay may need another gesture */ }
}
function pollTest(id) {
  const started = Date.now();
  const tick = async () => {
    try {
      const job = await bridge.apiGet(`test/${id}`);
      if (job.status === "running") {
        testStatus(`生成中… 已等待 ${Math.round((Date.now() - started) / 1000)} 秒（模型冷启动时最长约 4 分钟）`);
        setTimeout(tick, 3000);
        return;
      }
      $("test-start").disabled = state.settings.library_only;
      if (job.status === "failed") { testStatus(job.error || "试唱失败。", true); return; }
      await showTestAudio(job);
    } catch (error) {
      $("test-start").disabled = state.settings.library_only;
      testStatus(error.message || "查询试唱状态失败。", true);
    }
  };
  setTimeout(tick, 2000);
}
$("test-start").addEventListener("click", async () => {
  const voice = $("test-voice").value;
  const song = $("test-song").value.trim();
  if (!voice) { testStatus("请先添加并保存音色。", true); return; }
  if (!song) { testStatus("请输入歌名。", true); return; }
  if (!state.settings.key_configured) { testStatus("请先配置并保存 Replicate Token。", true); return; }
  $("test-start").disabled = true;
  $("test-player").pause();
  testStatus("正在提交试唱任务…");
  try {
    const job = await bridge.apiPost("test/start", { voice, song });
    pollTest(job.id);
  } catch (error) {
    $("test-start").disabled = false;
    testStatus(error.message || "提交失败。", true);
  }
});
window.addEventListener("beforeunload", () => { if (testURL) URL.revokeObjectURL(testURL); });

async function initialize() {
  if (!bridge) throw new Error("请从 AstrBot 管理面板的插件详情中打开本页面。");
  await bridge.ready();
  render(await bridge.apiGet("state"));
  try {
    const catalog = await bridge.apiGet("library/list");
    storedSongs = catalog.songs;
    renderStoredSongs();
    renderConnection();
    showStoredJob(catalog.job);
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
