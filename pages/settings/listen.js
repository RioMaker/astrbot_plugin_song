// The two automatic lists share a representative version for each recording.
// A full track wins over a clip, then the explicit default and finally version order.
export function automaticLists(recordings) {
  const all = [], full = [];
  for (const versions of recordings.values()) {
    const complete = versions.filter((song) => song.full_song);
    const pool = complete.length ? complete : versions;
    const song = pool.find((entry) => entry.is_default) || pool[0];
    all.push(song);
    if (complete.length) full.push(song);
  }
  return [
    { id: "all", name: "全部歌曲", songs: all, automatic: true },
    { id: "full", name: "仅整首", songs: full, automatic: true },
  ];
}

export function adjacentSong(queue, current, direction, removedIndex) {
  if (!queue?.length) return null;
  const index = queue.findIndex((song) => song.reference === current);
  // Let a removed song finish, then continue from its former position.
  const next = index < 0 ? removedIndex + (direction < 0 ? -1 : 0) : index + direction;
  return queue[(next + queue.length) % queue.length];
}

export function createListening({
  $, el, button, bridge, storedVersionNumber, previewAudio, togglePreviewPlayback, loadStoredAudio, loadStoredSongs,
}) {
  const dialog = $("playlist-dialog");
  const content = $("playlist-content");
  const actions = $("playlist-actions");
  const player = $("preview-player");
  let songs = new Map();
  let automatic = automaticLists(new Map());
  let saved = [{ id: "liked", name: "喜欢的歌", references: [] }];
  let lists = new Map();
  let likes = new Set();
  let selected = "all";
  let current = "", source = "", ready = false, playing = false;
  let historySong = null;
  let pending = false, revision = 0, toastTimer;
  let loaded = false, catalogFailure = "", listFailure = "";
  let removedIndex = 0;

  function toast(message) {
    const node = $("listen-toast");
    node.textContent = message;
    node.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { node.hidden = true; }, 2700);
  }

  function errors() {
    $("listen-error").hidden = !catalogFailure && !listFailure;
    $("listen-error").querySelector("span").textContent = catalogFailure || listFailure;
  }

  async function refresh() {
    if (pending) return;
    const version = ++revision;
    try {
      const result = await bridge.apiGet("playlists/list");
      if (version !== revision) return;
      if (!Array.isArray(result?.playlists)) throw new Error("请重载插件后重新读取歌单。");
      saved = result.playlists;
      listFailure = "";
      rebuild();
    } catch (error) {
      if (version === revision) listFailure = error.message || "无法读取个人歌单。";
    }
    errors();
  }

  async function change(payload, message, selectNew = false) {
    if (pending) return;
    pending = true;
    revision++;
    const modal = dialog.open;
    if (modal) {
      $("playlist-error").textContent = "";
      $("playlist-form").inert = true;
      $("playlist-close").disabled = true;
    }
    try {
      const result = await bridge.apiPost("playlists/change", payload);
      saved = result.playlists;
      listFailure = "";
      errors();
      if (selectNew) {
        selected = result.id;
        $("listen-search").value = "";
      }
      rebuild();
      if (modal) dialog.close();
      toast(message);
    } catch (error) {
      const text = error.message || "无法保存歌单，请重试。";
      if (modal) $("playlist-error").textContent = text;
      else toast(text);
    } finally {
      pending = false;
      $("playlist-form").inert = false;
      $("playlist-close").disabled = false;
    }
  }

  function rebuild() {
    const oldIndex = lists.get(source)?.songs.findIndex((song) => song.reference === current);
    if (oldIndex >= 0) removedIndex = oldIndex;
    lists = new Map(automatic.map((list) => [list.id, list]));
    for (const list of saved) {
      lists.set(list.id, { ...list, songs: list.references.map((ref) => songs.get(ref)).filter(Boolean) });
    }
    likes = new Set(lists.get("liked").references);
    if (!lists.has(selected)) selected = "all";
    const tabs = $("listen-lists");
    tabs.replaceChildren();
    for (const list of lists.values()) {
      const tab = button(list.name, () => {
        selected = list.id;
        $("listen-search").value = "";
        renderList();
      }, "listen-tab");
      tab.dataset.list = list.id;
      tab.title = list.name;
      tabs.append(tab);
    }
    if (!$("listen").hidden) renderList();
    syncControls();
  }

  function metadata(song) {
    const scope = { full: "整首", clip: "片段", unknown: "未标注" }[song.scope];
    return [song.artist, scope, song.version_name, song.voice, storedVersionNumber(song)].filter(Boolean).join(" · ");
  }

  function matches(song, query) {
    return !query || [song.title, song.original_title, song.netease_id, metadata(song)]
      .join(" ").toLowerCase().includes(query);
  }

  function label(song) {
    const box = el("span", "listen-label");
    box.append(el("strong", "", song.title), el("small", "muted", metadata(song)));
    box.title = song.title + " · " + metadata(song);
    return box;
  }

  function renderList() {
    const list = lists.get(selected);
    for (const tab of $("listen-lists").children) {
      const active = tab.dataset.list === selected;
      tab.setAttribute("aria-pressed", String(active));
      if (active) {
        const rail = $("listen-lists");
        if (tab.offsetLeft < rail.scrollLeft || tab.offsetLeft + tab.offsetWidth > rail.scrollLeft + rail.clientWidth) {
          rail.scrollLeft = tab.offsetLeft - 8;
        }
      }
    }
    $("listen-title").textContent = list.name;
    $("listen-info").textContent = !loaded ? "正在读取歌库…" :
      list.songs.length + " 首 · 列表循环" + (selected === "all" ? " · 整首优先" : "");
    $("listen-start").disabled = !list.songs.length;
    $("listen-pick").hidden = Boolean(list.automatic);
    $("playlist-edit").hidden = Boolean(list.automatic || selected === "liked");
    renderSongs();
  }

  function heart(control, song) {
    const liked = likes.has(song?.reference);
    control.textContent = liked ? "♥" : "♡";
    control.setAttribute("aria-pressed", String(liked));
    control.title = liked ? "取消喜欢" : "喜欢";
    control.setAttribute("aria-label", control.title + (song ? "《" + song.title + "》" : ""));
    control.disabled = !song;
  }

  function like(song) {
    if (!song) return;
    const remove = likes.has(song.reference);
    change({ action: remove ? "remove" : "add", id: "liked", references: [song.reference] },
      remove ? "已取消喜欢" : "已加入「喜欢的歌」");
  }

  function renderSongs() {
    const list = lists.get(selected);
    const query = $("listen-search").value.trim().toLowerCase();
    const fragment = document.createDocumentFragment();
    for (const song of list.songs) {
      if (!matches(song, query)) continue;
      const row = el("li", "listen-row");
      row.dataset.reference = song.reference;
      const play = button("", () => {
        if (current === song.reference && source === list.id && ready) togglePreviewPlayback();
        else previewAudio(song, list.id);
      }, "listen-track");
      play.append(el("span", "play-control"), label(song));
      const love = button("", () => like(song), "listen-icon");
      heart(love, song);
      row.append(play, love);
      const remove = !list.automatic && list.id !== "liked";
      const action = button(remove ? "−" : "＋", () => {
        if (!remove) return choose(song);
        change({ action: "remove", id: list.id, references: [song.reference] }, "已从歌单移除");
      }, "listen-icon");
      action.title = remove ? "从歌单移除" : "加入歌单";
      action.setAttribute("aria-label", action.title + "《" + song.title + "》");
      row.append(action);
      fragment.append(row);
    }
    if (!fragment.childElementCount) {
      const hint = query ? "没有匹配的歌曲。" : list.automatic ? "歌库中暂无符合条件的歌曲。" :
        selected === "liked" ? "点歌曲旁的爱心，就能在这里找到它。" : "点击「添加歌曲」，从歌库选择喜欢的版本。";
      fragment.append(el("li", "library-empty", loaded ? hint : catalogFailure || "正在读取歌库…"));
    }
    $("listen-songs").replaceChildren(fragment);
    syncRows();
  }

  function syncRows() {
    if ($("listen").hidden) return;
    for (const row of $("listen-songs").children) {
      const active = row.dataset.reference === current && source === selected;
      row.classList.toggle("is-current", active);
      row.querySelector(".play-control")?.classList.toggle("is-playing", active && playing);
    }
  }

  function syncControls() {
    const list = lists.get(source);
    const queued = Boolean(list?.songs.length);
    $("preview-prev").hidden = $("preview-next").hidden = !queued;
    $("preview-source").hidden = !queued;
    $("preview-source").textContent = queued ? "循环播放 · " + list.name : "";
    heart($("preview-like"), songs.get(current));
    heart($("request-like"), historySong);
    syncRows();
  }

  function adjacent(direction) {
    return adjacentSong(lists.get(source)?.songs, current, direction, removedIndex);
  }

  function step(direction, automaticAdvance = false) {
    const next = adjacent(direction);
    if (!next) return;
    if (next.reference === current && ready) {
      player.currentTime = 0;
      if (player.paused) togglePreviewPlayback();
    } else previewAudio(next, source, automaticAdvance);
  }

  function open(title, description) {
    $("playlist-heading").textContent = title;
    $("playlist-description").textContent = description;
    $("playlist-error").textContent = "";
    $("playlist-form").onsubmit = (event) => event.preventDefault();
    content.replaceChildren();
    actions.replaceChildren();
    if (!dialog.open) dialog.showModal();
    dialog.scrollTop = 0;
  }

  function edit(list, song) {
    open(list ? "管理歌单" : "新建歌单", song ? "创建并加入《" + song.title + "》" : "");
    const name = el("input");
    name.type = "text";
    name.placeholder = "歌单名称";
    name.setAttribute("aria-label", "歌单名称");
    name.maxLength = 40;
    name.required = true;
    name.value = list?.name || "";
    content.append(name);
    if (list) {
      actions.append(button("删除歌单", () => {
        open("删除歌单", "确定删除「" + list.name + "」？歌库里的音频会保留。");
        actions.append(button("取消", () => dialog.close()), button("确认删除", () =>
          change({ action: "delete", id: list.id }, "歌单已删除"), "secondary danger"));
      }, "secondary danger"));
    }
    const submit = el("button", "primary", list ? "保存名称" : "创建");
    submit.type = "submit";
    actions.append(submit);
    $("playlist-form").onsubmit = (event) => {
      event.preventDefault();
      const payload = { action: list ? "rename" : "create", id: list?.id, name: name.value };
      if (song) payload.references = [song.reference];
      change(payload, list ? "歌单已改名" : song ? "已创建歌单并加入歌曲" : "歌单已创建", !list && !song);
    };
    name.focus();
  }

  function choose(song) {
    if (!song) return;
    open("加入歌单", song.title + " · " + metadata(song));
    content.append(button("＋ 新建歌单", () => edit(null, song), "secondary soft"));
    for (const list of saved) {
      const added = list.references.includes(song.reference);
      const target = button(list.name, () => change(
        { action: "add", id: list.id, references: [song.reference] }, "已加入「" + list.name + "」"
      ), "playlist-target");
      target.append(el("small", "muted", added ? "已加入" : "＋"));
      target.disabled = added;
      content.append(target);
    }
  }

  function pick() {
    const list = lists.get(selected);
    const existing = new Set(list.references);
    const checked = new Set();
    open("添加歌曲", "加入「" + list.name + "」");
    const search = el("input");
    search.type = "search";
    search.placeholder = "搜索歌名、原唱、版本或编号";
    search.setAttribute("aria-label", "搜索歌库版本");
    const choices = el("div", "playlist-choices");
    const apply = button("添加", () => change(
      { action: "add", id: list.id, references: [...checked] }, "已添加 " + checked.size + " 首"
    ), "primary");
    apply.disabled = true;
    function filter() {
      const query = search.value.trim().toLowerCase();
      choices.replaceChildren();
      for (const song of songs.values()) {
        if (!matches(song, query)) continue;
        const row = el("label", "playlist-choice");
        const input = el("input");
        input.type = "checkbox";
        input.disabled = existing.has(song.reference);
        input.checked = input.disabled || checked.has(song.reference);
        input.onchange = () => {
          if (input.checked) checked.add(song.reference);
          else checked.delete(song.reference);
          apply.textContent = "添加 (" + checked.size + ")";
          apply.disabled = !checked.size;
        };
        row.append(input, label(song));
        choices.append(row);
      }
      if (!choices.childElementCount) choices.append(el("p", "help", "没有可选的歌曲。"));
    }
    search.oninput = filter;
    content.append(search, choices);
    actions.append(apply);
    filter();
    search.focus();
  }

  $("playlist-create").onclick = () => edit();
  $("playlist-edit").onclick = () => edit(lists.get(selected));
  $("playlist-close").onclick = () => dialog.close();
  dialog.oncancel = (event) => { if (pending) event.preventDefault(); };
  $("listen-search").oninput = renderSongs;
  $("listen-pick").onclick = pick;
  $("listen-start").onclick = () => previewAudio(lists.get(selected).songs[0], selected);
  $("preview-like").onclick = () => like(songs.get(current));
  $("preview-add").onclick = () => choose(songs.get(current));
  $("request-like").onclick = () => like(historySong);
  $("request-add").onclick = () => choose(historySong);
  $("preview-prev").onclick = () => step(-1);
  $("preview-next").onclick = () => step(1);
  $("listen-error").querySelector("button").onclick = async () => {
    if (listFailure) refresh();
    if (!catalogFailure) return;
    try {
      await loadStoredSongs();
    } catch (error) {
      catalogFailure = error.message || "无法读取歌库。";
      errors();
    }
  };
  rebuild();

  return {
    refresh, renderList, choose, step,
    skipFailed() {
      const next = adjacent(1);
      if (!next || next.reference === current) return false;
      toast("《" + songs.get(current)?.title + "》暂时无法播放，已跳过。");
      step(1);
      return true;
    },
    catalog(recordings) {
      automatic = automaticLists(recordings);
      songs = new Map();
      for (const versions of recordings.values()) {
        for (const song of versions) songs.set(song.reference, song);
      }
      loaded = true;
      catalogFailure = "";
      errors();
      rebuild();
    },
    catalogError(message) {
      catalogFailure = message || "无法读取歌库。";
      errors();
      renderSongs();
    },
    playback(reference, listId, isPlaying, isReady) {
      current = reference;
      source = listId;
      playing = isPlaying;
      ready = isReady;
      syncControls();
    },
    requestSong(song) {
      historySong = song;
      heart($("request-like"), song);
    },
    preloadNext() {
      const next = adjacent(1);
      if (next && next.reference !== current) {
        // A failed preload can be retried normally when this track is reached.
        loadStoredAudio(next).catch(() => {});
      }
    },
  };
}
