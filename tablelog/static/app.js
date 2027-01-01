/* 跑团Studio 前端交互脚本（零构建、零外部 CDN，完全离线可用）
 *
 * 界面采用三栏工作台布局与简洁的圆角卡片交互：
 * - localStorage["tablelogUserPreference"] 持久化主题、字号、开关等偏好；
 * - 增量 DOM 更新：未变化的段落节点不重建，避免打断输入、选字与中文输入法；
 * - content-visibility 跳过离屏渲染 + 智能滚屏（仅当停留在底部 120px 内才自动跟随）；
 * - Run / Stop 一体胶囊按钮（Ctrl+Enter）+ 暂停/继续圆形按钮（Ctrl+P）；
 * - 弹窗内元素一律在容器内 querySelector，$() 只绑定 index.html 固定 ID。
 */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const PREFS_KEY = "tablelogUserPreference";
  const COLORS = ["#1a73e8", "#7c4dff", "#00897b", "#ef6c00", "#c2185b", "#5d4037", "#3949ab", "#2e7d32"];

  const S = {
    ws: null,
    connected: false,
    retryDelay: 1000,
    reconnectTimer: null,
    view: "live", // live | history | demo
    state: null,  // 服务端会话快照
    segments: [],
    devices: [],
    sessions: [],
    model: { ready: false, missing: [] },
    vpModel: {},
    refineModels: [],
    refineModelId: "qwen3_asr_1.7b",
    download: {},
    oopz: {},
    partial: { text: "", t0: 0, speaker: "" },
    level: 0,
    editingId: null,
    prefs: loadPrefs(),
    lastStatusAt: Date.now(),
    lastToastMsg: "",
    lastToastTime: 0,
    modalIsOpen: false,
    popoverIsOpen: false,
    modelDrawerOpen: false,
    refineDrawerOpen: false,
    modelSearch: "",
    modelCat: "all",
    modelStarredOnly: false,
    modelSelected: "asr",
    modelExpanded: {},
    vpLiveJob: null,
    vpLiveSourcePick: "",
  };

  function loadPrefs() {
    try { return JSON.parse(localStorage.getItem(PREFS_KEY) || "{}") || {}; }
    catch (e) { return {}; }
  }
  function savePrefs() {
    try { localStorage.setItem(PREFS_KEY, JSON.stringify(S.prefs)); } catch (e) {}
  }
  function pref(k, def) {
    return Object.prototype.hasOwnProperty.call(S.prefs, k) ? S.prefs[k] : def;
  }
  function setPref(k, v) { S.prefs[k] = v; savePrefs(); }

  function esc(v) {
    return String(v == null ? "" : v)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function icon(id, small) {
    return `<svg class="icon"${small ? ' style="width:14px;height:14px"' : ""}><use href="#${id}"></use></svg>`;
  }

  function fmtClock(sec) {
    const s = Math.max(0, Math.floor(Number(sec) || 0));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    const p = (n) => String(n).padStart(2, "0");
    return h > 0 ? `${p(h)}:${p(m)}:${p(r)}` : `${p(m)}:${p(r)}`;
  }

  function fmtShort(sec) {
    const s = Math.max(0, Math.round(Number(sec) || 0));
    const p = (n) => String(n).padStart(2, "0");
    return `${p(Math.floor(s / 60))}:${p(s % 60)}`;
  }

  function spkColor(name) {
    let h = 0;
    const s = String(name || "");
    for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) >>> 0;
    return COLORS[h % COLORS.length];
  }

  function toast(msg, kind) {
    if (!msg) return;
    const text = String(msg);
    const now = Date.now();
    if (text === S.lastToastMsg && now - S.lastToastTime < 2500) return;
    S.lastToastMsg = text;
    S.lastToastTime = now;
    const wrap = $("toastBox");
    const el = document.createElement("div");
    el.className = "toast" + (kind === "err" ? " error" : kind === "warn" ? " warn" : "");
    el.textContent = text;
    wrap.appendChild(el);
    while (wrap.children.length > 4) wrap.removeChild(wrap.firstChild);
    setTimeout(() => { if (el.parentNode) el.parentNode.removeChild(el); }, kind === "err" ? 6000 : 4200);
  }

  function send(obj) {
    if (S.ws && S.ws.readyState === WebSocket.OPEN) {
      S.ws.send(JSON.stringify(obj));
      return true;
    }
    toast("连接尚未恢复，正在重连，请稍候", "warn");
    return false;
  }

  // ================================================================ 主题 / 布局
  function applyTheme() {
    const mode = pref("theme", "system");
    const root = document.documentElement;
    root.classList.remove("light-theme", "dark-theme", "auto-theme");
    if (mode === "light") root.classList.add("light-theme");
    else if (mode === "dark") root.classList.add("dark-theme");
    else root.classList.add("auto-theme");
    const labels = { system: "跟随系统", light: "浅色主题", dark: "深色主题" };
    const icons = { system: "#i-monitor", light: "#i-sun", dark: "#i-moon" };
    $("labelTheme").textContent = labels[mode] || "跟随系统";
    $("iconTheme").innerHTML = `<use href="${icons[mode] || "#i-monitor"}"></use>`;
    $("btnTheme").title = `当前：${labels[mode] || "跟随系统"}（点击切换主题）`;
  }

  function cycleTheme() {
    const cur = pref("theme", "system");
    setPref("theme", cur === "system" ? "light" : cur === "light" ? "dark" : "system");
    applyTheme();
  }

  function applyFontSize() {
    const fs = Number(pref("fontSize", 15.5)) || 15.5;
    document.documentElement.style.setProperty("--turn-fs", fs + "px");
    document.documentElement.style.setProperty("--turn-font-size", fs + "px");
  }

  function closeDrawers() {
    $("leftNav").classList.remove("drawer-open");
    $("rightPanel").classList.remove("drawer-open");
    updateScrim();
  }

  function updateScrim() {
    let scrim = $("drawerScrimAuto");
    if (!scrim) {
      scrim = document.createElement("div");
      scrim.id = "drawerScrimAuto";
      scrim.style.cssText = "position:fixed;inset:0;background:rgba(0,0,0,.28);z-index:55;";
      scrim.addEventListener("click", closeDrawers);
      document.body.appendChild(scrim);
    }
    const show = $("leftNav").classList.contains("drawer-open") || $("rightPanel").classList.contains("drawer-open");
    scrim.style.display = show ? "block" : "none";
  }

  function toggleLeftSidebar() {
    if (window.innerWidth <= 880) {
      const open = !$("leftNav").classList.contains("drawer-open");
      closeDrawers();
      if (open) $("leftNav").classList.add("drawer-open");
      updateScrim();
      return;
    }
    const shell = $("appShell");
    shell.classList.toggle("left-collapsed");
  }

  function toggleRightPanel(forceOpen) {
    if (window.innerWidth <= 1220) {
      const open = forceOpen !== undefined ? forceOpen : !$("rightPanel").classList.contains("drawer-open");
      closeDrawers();
      if (open) $("rightPanel").classList.add("drawer-open");
      updateScrim();
      return;
    }
    const shell = $("appShell");
    if (forceOpen === true) shell.classList.remove("right-collapsed");
    else if (forceOpen === false) shell.classList.add("right-collapsed");
    else shell.classList.toggle("right-collapsed");
  }

  function setRightTab(tab, anchorId) {
    if (tab === "speaker" || tab === "vp") {
      anchorId = anchorId || (tab === "speaker" ? "sectionSpeakers" : "sectionVp");
      tab = "annot";
    }
    if (tab === "record") tab = "run";
    document.querySelectorAll(".seg-btn[data-tab]").forEach((b) => {
      b.classList.toggle("active", b.dataset.tab === tab);
    });
    $("tabRun").hidden = tab !== "run";
    $("tabAnnot").hidden = tab !== "annot";
    $("tabExport").hidden = tab !== "export";
    if (anchorId) {
      const target = $(anchorId);
      const body = document.querySelector(".rp-body");
      if (target && body) setTimeout(() => { body.scrollTop = target.offsetTop - body.offsetTop - 60; }, 50);
    }
  }

  function openRightTab(tab) {
    setRightTab(tab);
    toggleRightPanel(true);
  }

  function setView(view) {
    S.view = view;
    document.querySelectorAll("[data-nav]").forEach((b) => {
      b.classList.toggle("active", b.dataset.nav === view);
    });
    $("viewLive").hidden = view !== "live";
    $("viewLive").style.display = view === "live" ? "flex" : "none";
    $("viewHistory").hidden = view !== "history";
    $("viewDemo").hidden = view !== "demo";
    $("topTitle").style.visibility = view === "live" ? "visible" : "hidden";
    closePopover();
    if (window.innerWidth <= 880) closeDrawers();
    if (view === "history") renderHistory();
    lakeUiStateChanged();
  }

  // ================================================================ WebSocket（断线不中断录音）
  function connect() {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${location.host}/ws`);
    S.ws = ws;

    ws.onopen = () => {
      S.connected = true;
      S.retryDelay = 1000;
    };

    ws.onmessage = (ev) => {
      let m;
      try { m = JSON.parse(ev.data); } catch (e) { return; }
      onMessage(m);
    };

    ws.onclose = () => {
      S.connected = false;
      if (S.reconnectTimer) return;
      const delay = S.retryDelay;
      S.retryDelay = Math.min(8000, Math.round(S.retryDelay * 1.6));
      S.reconnectTimer = setTimeout(() => {
        S.reconnectTimer = null;
        connect();
      }, delay);
    };

    ws.onerror = () => {
      try { ws.close(); } catch (e) {}
    };
  }

  function onMessage(m) {
    const type = m.type;
    if (type === "snapshot") {
      S.state = m.state || {};
      S.segments = (S.state.segments || []).slice();
      S.devices = m.devices || [];
      S.sessions = m.sessions || [];
      S.model = m.model || { ready: false };
      S.vpModel = m.vp_model || {};
      S.refineModels = m.refine_models || [];
      S.refineModelId = m.refine_model_id || (S.state && S.state.refine_model_id) || "qwen3_asr_1.7b";
      S.download = m.download || {};
      S.oopz = m.oopz || {};
      S.partial = { text: S.state.partial || "", t0: S.state.partial_t0 || 0, speaker: S.state.current_speaker || "" };
      S.vpLiveJob = S.state.vp_live || null;
      S.lastStatusAt = Date.now();
      renderEverything();
      return;
    }
    if (!S.state) return;

    switch (type) {
      case "status": {
        S.state.status = m.status;
        S.state.error = m.error || "";
        S.state.duration_seconds = m.duration_seconds;
        S.state.source_id = m.source_id;
        S.state.source_name = m.source_name;
        S.state.source_locked = !!m.source_locked;
        S.state.silence_warn = !!m.silence_warn;
        if (m.tags_enabled !== undefined) S.state.tags_enabled = m.tags_enabled;
        if (m.file !== undefined) S.state.file = m.file;
        if (m.companion_mic_enabled !== undefined) S.state.companion_mic_enabled = m.companion_mic_enabled;
        if (m.companion_mic_id !== undefined) S.state.companion_mic_id = m.companion_mic_id;
        if (m.parallel_mic_enabled !== undefined) S.state.parallel_mic_enabled = m.parallel_mic_enabled;
        if (m.parallel_mic_name !== undefined) S.state.parallel_mic_name = m.parallel_mic_name;
        if (m.save_audio_enabled !== undefined) S.state.save_audio_enabled = m.save_audio_enabled;
        if (m.refine_model_id !== undefined) S.refineModelId = m.refine_model_id;
        if (m.audio !== undefined) S.state.audio = m.audio;
        if (m.vp_live !== undefined) S.vpLiveJob = m.vp_live;
        S.lastStatusAt = Date.now();
        renderStatusUI();
        renderSourceUI();
        renderSilence();
        renderComposerControls();
        renderPartial();
        break;
      }
      case "meta":
        if (m.title !== undefined) S.state.title = m.title;
        if (m.speakers) S.state.speakers = m.speakers;
        if (m.current_speaker) S.state.current_speaker = m.current_speaker;
        if (m.tags_enabled !== undefined) S.state.tags_enabled = m.tags_enabled;
        renderTitleInput();
        renderSpeakerLists();
        renderTagsSwitch();
        renderPartial();
        break;
      case "partial":
        S.partial = { text: m.text || "", t0: m.t0 || 0, speaker: m.speaker || "" };
        renderPartial();
        break;
      case "level":
        S.level = m.level || 0;
        renderLevel();
        break;
      case "segment":
        insertOrReplaceSegment(m.segment);
        renderSegmentCountOnly();
        renderSpeakerStats();
        appendOrUpdateTurn(m.segment, false);
        maybeAutoScroll();
        break;
      case "segment_update":
        insertOrReplaceSegment(m.segment);
        if (m.speakers) S.state.speakers = m.speakers;
        if (m.voiceprints) {
          S.state.voiceprints = m.voiceprints;
          renderVoiceprintPanel();
        }
        renderSegmentCountOnly();
        renderSpeakerStats();
        if (S.editingId !== m.segment.id) appendOrUpdateTurn(m.segment, true);
        break;
      case "all_segments":
      case "segments_meta":
        S.segments = (m.segments || []).slice();
        S.state.segments = S.segments.slice();
        if (m.speakers) S.state.speakers = m.speakers;
        if (m.tags_enabled !== undefined) S.state.tags_enabled = m.tags_enabled;
        renderTagsSwitch();
        renderSegmentCountOnly();
        renderSpeakerStats();
        renderSpeakerLists();
        renderTurnsPreservingView();
        break;
      case "voiceprint_applied":
        S.segments = (m.segments || S.segments).slice();
        S.state.segments = S.segments.slice();
        if (m.speakers) S.state.speakers = m.speakers;
        if (m.voiceprints) S.state.voiceprints = m.voiceprints;
        renderVoiceprintPanel();
        renderSpeakerLists();
        renderTurnsPreservingView();
        break;
      case "segment_deleted":
        S.segments = S.segments.filter((s) => s.id !== m.id);
        S.state.segments = S.segments.slice();
        {
          const el = document.querySelector(`.turn[data-seg-id="${m.id}"]`);
          if (el) el.remove();
        }
        renderSegmentCountOnly();
        renderSpeakerStats();
        $("zeroState").hidden = S.segments.length > 0;
        renderComposerControls();
        break;
      case "snapshot_full":
        S.state = m.state || {};
        S.segments = (S.state.segments || []).slice();
        S.partial = { text: S.state.partial || "", t0: S.state.partial_t0 || 0, speaker: S.state.current_speaker || "" };
        S.vpLiveJob = S.state.vp_live || null;
        S.lastStatusAt = Date.now();
        renderEverything();
        break;
      case "devices":
        S.devices = m.devices || [];
        renderSourceUI();
        renderOopzPanel();
        renderLiveEnrollUI();
        break;
      case "sessions":
        S.sessions = m.sessions || [];
        $("navHistoryCount").textContent = String(S.sessions.length);
        renderHistory();
        break;
      case "silence":
        S.state.silence_warn = !!m.warn;
        renderSilence();
        break;
      case "oopz":
        S.oopz = m.oopz || {};
        renderOopzPanel();
        renderSourceUI();
        break;
      case "model_progress":
        S.download = m.progress || {};
        renderEngineCard();
        updateModelDrawerProgress();
        break;
      case "model_done":
        S.model = m.model || S.model;
        S.vpModel = m.vp_model || S.vpModel;
        if (m.refine_models) S.refineModels = m.refine_models;
        if (m.refine_model_id) S.refineModelId = m.refine_model_id;
        if (m.voiceprints && S.state) S.state.voiceprints = m.voiceprints;
        S.download = { running: false, phase: "done" };
        toast(m.kind === "refine" ? "离线精修模型下载并校验完成，现在可以在历史记录点「精修」使用了" : "模型下载并校验完成，现在可以离线识别了");
        renderEngineCard();
        renderVoiceprintPanel();
        if (S.modelDrawerOpen) renderModelCards();
        break;
      case "model_failed":
        S.download = { running: false, phase: "failed", error: m.error };
        toast("模型下载失败：" + (m.error || "未知错误"), "err");
        renderEngineCard();
        if (S.modelDrawerOpen) renderModelCards();
        break;
      case "refine_model_changed":
        if (m.refine_model_id) S.refineModelId = m.refine_model_id;
        if (m.refine_models) S.refineModels = m.refine_models;
        if (S.modelDrawerOpen) renderModelCards();
        if (S.refineDrawerOpen && S._refineTarget && $("refineEnvBar")) refreshRefineInitial(S._refineTarget);
        break;
      case "models_verified":
        if (m.model) S.model = m.model;
        if (m.vp_model) S.vpModel = m.vp_model;
        if (m.refine_models) S.refineModels = m.refine_models;
        {
          const files = m.files || {};
          const bad = Object.keys(files).filter((k) => !files[k]);
          toast(bad.length ? "以下文件哈希不符：" + bad.join("、") : "模型文件 SHA-256 校验全部通过", bad.length ? "err" : undefined);
        }
        renderEngineCard();
        if (S.modelDrawerOpen) renderModelCards();
        break;
      case "vp_live_enroll":
        S.vpLiveJob = m.job || null;
        if (m.voiceprints && S.state) S.state.voiceprints = m.voiceprints;
        if (m.result) {
          toast(`声纹「${m.result.name}」已录入（样本数 ${m.result.samples}）`);
        } else if (m.error && !m.cancelled) {
          toast("录声纹未成功：" + m.error, "err");
        } else if (m.cancelled) {
          toast("已取消现场录声纹");
        }
        renderLiveEnrollUI();
        renderVoiceprintPanel();
        renderOopzPanel();
        break;
      case "vp_enrolled":
        toast(`声纹「${m.enrolled ? m.enrolled.name : ""}」已保存（样本数 ${m.enrolled ? m.enrolled.samples : 1}）`);
        if (m.voiceprints) S.state.voiceprints = m.voiceprints;
        renderVoiceprintPanel();
        break;
      case "asr_error":
        toast("识别引擎提示：" + (m.message || ""), "warn");
        break;
      case "error":
        toast(m.message || "操作失败", "err");
        break;
      case "pong":
        break;
      default:
        break;
    }
  }

  function insertOrReplaceSegment(seg) {
    const found = S.segments.findIndex((s) => s.id === seg.id);
    if (found >= 0) S.segments[found] = seg;
    else S.segments.push(seg);
    if (S.state) S.state.segments = S.segments.slice();
  }

  // ================================================================ 状态渲染
  function renderEverything() {
    renderStatusUI();
    renderTitleInput();
    renderSegmentCountOnly();
    renderTurnsAll();
    renderPartial();
    renderComposerControls();
    renderSourceUI();
    renderSpeakerLists();
    renderTagsSwitch();
    renderPrefsControls();
    renderEngineCard();
    renderVoiceprintPanel();
    renderOopzPanel();
    renderSpeakerStats();
    renderHistory();
    renderSaveAudioUI();
    renderExportAudioUI();
    $("navHistoryCount").textContent = String(S.sessions.length);
    renderLevel();
  }

  function renderStatusUI() {
    const st = S.state.status || "idle";
    const dot = $("statusDot");
    dot.className = "dot" + (st === "recording" ? " recording" : (st === "paused" || st === "starting") ? " paused" : "");
    const map = {
      idle: "待机就绪",
      starting: "正在准备",
      recording: "正在记录",
      paused: "已暂停",
      stopping: "正在收尾",
    };
    $("statusCardTitle").textContent = map[st] || st;
    if ($("statsPill")) $("statsPill").dataset.status = st;
    const eff = effectiveDevice();
    const src = S.state.source_name || (eff && eff.name) || "未选来源";
    $("statusCardDesc").textContent = st === "idle"
      ? `${src} · 草稿自动保存`
      : st === "starting"
        ? `${src} · 正在预热识别模型`
        : st === "paused"
          ? `${src} · 已暂停，草稿已保存`
          : st === "stopping"
            ? `${src} · 正在整理最后一句`
            : `${src} · 自动写盘中`;
    lakeUiStateChanged();
  }

  function renderSilence() {
    const show = !!(S.state && S.state.silence_warn);
    $("silenceBanner").hidden = !show;
    if (show) {
      $("silenceText").textContent = "几乎听不到声音——可能还没开口、麦克风被静音或选错了来源；线上语音团可改选「系统声音（内录）」。";
    }
  }

  function renderTitleInput() {
    const input = $("topTitle");
    if (document.activeElement !== input) input.value = S.state.title || "";
    input.placeholder = "未命名跑团记录";
  }

  function liveDuration() {
    let d = Number(S.state.duration_seconds) || 0;
    if (S.state.status === "recording") d += Math.max(0, (Date.now() - S.lastStatusAt) / 1000);
    return d;
  }

  function renderSegmentCountOnly() {
    let chars = 0, dice = 0, san = 0;
    for (const s of S.segments) {
      chars += (s.text || "").trim().length;
      for (const t of (s.tags || [])) {
        if (t === "骰点") dice++;
        if (t === "理智") san++;
      }
    }
    S._lastChars = chars;
    $("statDuration").textContent = fmtClock(liveDuration());
    $("statSegs").textContent = String(S.segments.length);
    $("statChars").textContent = String(chars);
    $("statDice").textContent = String(dice);
    $("statSan").textContent = String(san);
    $("statsText").textContent = `${fmtClock(liveDuration())} · ${S.segments.length} 段 · ${chars} 字`;
    $("statsPill").title = `已录时长 · 段落 · 字数（骰点 ${dice} · 理智 ${san}）`;
    $("droppedFramesText").textContent = String(S.state.dropped_frames || 0);
    const expProof = S.segments.filter((s) => s.proofread).length;
    $("expDur").textContent = fmtClock(liveDuration());
    $("expSegs").textContent = String(S.segments.length);
    $("expChars").textContent = String(chars);
    $("expDice").textContent = String(dice);
    $("expSan").textContent = String(san);
    $("expProof").textContent = String(expProof);
    $("saveFileLabel").textContent = S.state.file || "（首段后自动生成）";
  }

  function computeStats() {
    let chars = 0, dice = 0, san = 0, proof = 0;
    for (const s of S.segments) {
      chars += (s.text || "").trim().length;
      if ((s.tags || []).includes("骰点")) dice++;
      if ((s.tags || []).includes("理智")) san++;
      if (s.proofread) proof++;
    }
    return { chars, dice, san, proof };
  }

  function renderPrefsControls() {
    setSwitchUI($("swTags"), S.state.tags_enabled !== false);
    setSwitchUI($("swPartial"), pref("showPartial", true));
    setSwitchUI($("swAutoScroll"), pref("autoScroll", true));
    setSwitchUI($("swIdleLake"), pref("idleLakeAnim", true));
    const fs = Number(pref("fontSize", 15.5)) || 15.5;
    $("numFontSize").value = String(fs);
    $("rangeFontSize").value = String(fs);
    applyFontSize();
  }

  function setSwitchUI(el, on) {
    if (!el) return;
    el.classList.toggle("on", !!on);
    el.setAttribute("aria-checked", on ? "true" : "false");
  }

  function renderTagsSwitch() {
    setSwitchUI($("swTags"), S.state.tags_enabled !== false);
  }

  function effectiveDevice() {
    if (!S.state) return null;
    const cur = S.state.source_id || "";
    if (cur) return S.devices.find((d) => d.id === cur) || null;
    return S.devices.find((d) => d.kind === "mic" && d.is_default)
      || S.devices.find((d) => d.kind === "mic")
      || S.devices[0] || null;
  }

  function renderSourceUI() {
    if (!S.state) return;
    const locked = !!S.state.source_locked;
    const cur = S.state.source_id || "";
    const eff = effectiveDevice();
    const effId = cur || (eff ? eff.id : "");

    // 下拉列表：未显式选过时默认预选系统默认麦克风，不显示空占位项
    const sel = $("selSource");
    const groups = [
      ["麦克风", S.devices.filter((d) => d.kind === "mic")],
      ["系统声音（内录）", S.devices.filter((d) => d.kind === "loopback")],
      ["Oopz 语音房成员", S.devices.filter((d) => d.kind === "oopz" || d.kind === "oopz_mix" || d.kind === "oopz_parallel")],
      ["内置示例", S.devices.filter((d) => d.kind === "demo")],
    ];
    // 仅当选项内容/选中项变化时才重建 innerHTML：避免每次 status / Oopz 轮询清空重建导致下拉框被强制收起
    const optsSig = JSON.stringify([
      effId, cur,
      groups.map(([g, list]) => [g, list.map((d) => [d.id, d.name])]),
    ]);
    if (sel.dataset.optsSig !== optsSig) {
      let html = "";
      if (!effId) html += `<option value="" selected disabled>请选择声音来源</option>`;
      for (const [g, list] of groups) {
        if (!list.length) continue;
        html += `<optgroup label="${esc(g)}">`;
        for (const d of list) {
          const suffix = (!cur && eff && d.id === eff.id) ? "（默认）" : "";
          html += `<option value="${esc(d.id)}"${d.id === effId ? " selected" : ""}>${esc(d.name)}${suffix}</option>`;
        }
        html += "</optgroup>";
      }
      sel.innerHTML = html;
      sel.dataset.optsSig = optsSig;
    }
    if (sel.disabled !== locked) sel.disabled = locked;

    // Composer 胶囊
    const dev = eff;
    const label = S.state.source_name || (dev && dev.name) || "选择声音来源";
    $("sourcePillLabel").textContent = label;
    const effKey = cur || effId;
    const iconId = effKey.startsWith("demo") ? "#i-flask" : effKey.startsWith("oopz") ? "#i-users" : (dev && dev.kind === "loopback") ? "#i-loop" : "#i-mic";
    $("sourcePillIcon").innerHTML = `<use href="${iconId}"></use>`;
    $("sourcePill").disabled = locked;
    $("sourcePill").title = locked ? "录制中已锁定声音来源，停止后可换" : "点击切换声音来源";
    renderCompanionMicUI();
    renderSpeakerModeUI();
  }

  function renderCompanionMicUI() {
    if (!S.state) return;
    const locked = !!S.state.source_locked;
    const effId = S.state.source_id || (effectiveDevice() ? effectiveDevice().id : "");
    const dev = S.devices.find((d) => d.id === effId) || null;
    let kind = dev ? dev.kind : "";
    if (!kind) {
      kind = effId.startsWith("oopz:mix") ? "oopz_mix" : effId.startsWith("oopz:") ? "oopz" : effId.startsWith("demo:") ? "demo" : "mic";
    }
    const isParallel = kind === "oopz_parallel" || effId === "oopz:parallel";
    const canMix = !isParallel && (kind === "loopback" || kind === "oopz" || kind === "oopz_mix");
    if ($("companionMicSection")) $("companionMicSection").hidden = isParallel;
    if ($("parallelMicSection")) $("parallelMicSection").hidden = !isParallel;
    renderParallelMicUI();
    renderSaveAudioUI();
    syncAudioButtonFlag();
    const on = !!S.state.companion_mic_enabled;
    const sw = $("swCompanionMic");
    setSwitchUI(sw, on);
    sw.disabled = locked || !canMix;
    if (on && canMix) {
      const base = S.state.source_name || (dev && dev.name) || "选择声音来源";
      $("sourcePillLabel").textContent = `${base} ＋ 麦克风`;
    }
    const sel = $("selCompanionMic");
    const mics = S.devices.filter((d) => d.kind === "mic");
    const curMic = S.state.companion_mic_id || "";
    const sig = JSON.stringify([curMic, mics.map((d) => [d.id, d.name])]);
    if (sel.dataset.optsSig !== sig) {
      let html = `<option value=""${!curMic ? " selected" : ""}>系统默认麦克风</option>`;
      for (const d of mics) {
        html += `<option value="${esc(d.id)}"${d.id === curMic ? " selected" : ""}>${esc(d.name)}</option>`;
      }
      sel.innerHTML = html;
      sel.dataset.optsSig = sig;
    }
    sel.disabled = locked;
    $("companionMicSelectWrap").hidden = !(on && canMix);
    const desc = $("companionMicDesc");
    if (!canMix) {
      desc.textContent = "当前主来源是麦克风或示例，已直接录你的声音；改选「系统声音（内录）」或 Oopz 全员混音后，这里可开启双路混采。";
    } else if (on) {
      desc.textContent = "已开启双路混采：远端声音与你的麦克风一起转写。请确保声纹库已录入你自己（填你的昵称）和队友的声纹。";
    } else {
      desc.textContent = "机主在语音房也开麦发言时开启：远端声音 + 你的麦克风一起转写，再用声纹分人（建议戴耳机）。机主只听不说可保持关闭。";
    }
  }

  function renderParallelMicUI() {
    if (!S.state) return;
    const sw = $("swParallelMic");
    if (!sw) return;
    const locked = !!S.state.source_locked;
    setSwitchUI(sw, !!S.state.parallel_mic_enabled);
    sw.disabled = locked;
    const inp = $("inputParallelMicName");
    if (inp) {
      inp.disabled = locked;
      inp.placeholder = `你的显示名字（留空用当前发言人：${(S.state.current_speaker || "我")}）`;
      if (document.activeElement !== inp) inp.value = S.state.parallel_mic_name || "";
    }
  }

  function renderSpeakerModeUI() {
    if (!S.state) return;
    const vp = S.state.voiceprints || {};
    const auto = vp.auto !== false;
    $("btnSpkModeManual").classList.toggle("active", !auto);
    $("btnSpkModeVp").classList.toggle("active", auto);
    $("btnSpkModeManual").setAttribute("aria-pressed", auto ? "false" : "true");
    $("btnSpkModeVp").setAttribute("aria-pressed", auto ? "true" : "false");
    const effId = S.state.source_id || (effectiveDevice() ? effectiveDevice().id : "");
    const isParallel = effId === "oopz:parallel";
    const singleOopz = effId.startsWith("oopz:") && effId !== "oopz:mix" && !isParallel;
    let txt = auto
      ? "新段落按声纹库相似度自动标人（需先注册声纹，可在下方、标注页或 Oopz 成员旁提前录入）。"
      : "每段归给你选好的当前发言人。换人时先点下面的身份再开口（声纹只显示相似度，不改你指定的归属）。";
    if (isParallel) txt = "分轨并行模式：每位成员独立音轨各自转写、直接标各自昵称；机主麦克风（若上方开启）标你填的名字。全程不走声纹、抢话不串音色，下方开关不影响分轨结果。";
    else if (singleOopz) txt = "当前选了「Oopz · 单人源」，段落固定标为该成员昵称（不受下方归属方式影响）。" + txt;
    $("speakerModeDesc").textContent = txt;
    $("runSpeakerPickWrap").style.opacity = (!auto || singleOopz) ? "1" : "0.85";
  }

  function renderRunSpeakerChips() {
    const box = $("runSpeakerChips");
    if (!box || !S.state) return;
    const cur = S.state.current_speaker || "";
    const sig = JSON.stringify([cur, S.state.speakers || []]);
    if (box.dataset.sig === sig) return;
    box.dataset.sig = sig;
    box.innerHTML = "";
    for (const name of (S.state.speakers || [])) {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "spk-pill" + (name === cur ? " active" : "");
      b.textContent = name;
      b.title = "设为当前发言人并切到「手动指定身份」（下一段起归给 TA）";
      b.addEventListener("click", () => {
        send({ cmd: "set_speaker", speaker: name });
        const vp = (S.state && S.state.voiceprints) || {};
        if (vp.auto !== false) {
          send({ cmd: "vp_set_auto", on: false });
          toast(`已切到「手动指定身份」，下一段起归给「${name}」`);
        }
      });
      box.appendChild(b);
    }
  }

  function renderSpeakerLists() {
    if (!S.state) return;
    const cur = S.state.current_speaker || "";
    $("speakerPillLabel").textContent = cur || "发言人";
    $("speakerDot").style.background = spkColor(cur);

    const chips = $("speakerChipList");
    chips.innerHTML = "";
    const list = S.state.speakers || [];
    for (const name of list) {
      const wrap = document.createElement("span");
      wrap.className = "spk-pill" + (name === cur ? " active" : "");
      wrap.style.cursor = "pointer";
      wrap.textContent = name;
      wrap.addEventListener("click", () => send({ cmd: "set_speaker", speaker: name }));
      const rm = document.createElement("button");
      rm.className = "spk-remove";
      rm.title = "从候选列表移除该名字（不改动已录文字）";
      rm.textContent = "×";
      rm.addEventListener("click", (ev) => {
        ev.stopPropagation();
        send({ cmd: "remove_speaker", speaker: name });
      });
      wrap.appendChild(rm);
      chips.appendChild(wrap);
    }
    renderSpeakerStats();
    renderRunSpeakerChips();
  }

  function renderSpeakerStats() {
    const box = $("speakerStats");
    if (!box) return;
    const counts = {};
    for (const s of S.segments) {
      const k = s.speaker || "未标注";
      counts[k] = (counts[k] || 0) + 1;
    }
    const items = Object.entries(counts).sort((a, b) => b[1] - a[1]);
    box.innerHTML = items.length
      ? items.map(([n, c]) => `<div class="spk-stat-row"><span>${esc(n)}</span><span class="tag-badge">${c} 段</span></div>`).join("")
      : "还没有段落统计";
  }

  function renderComposerControls() {
    if (!S.state) return;
    const st = S.state.status;
    const label = $("runBtnLabel");
    const kbd = $("runKbd");
    const runIcon = $("runBtnIcon");
    const mainBtn = $("btnMainRun");
    const round = $("btnMicCircle");

    round.classList.toggle("recording", st === "recording");
    round.classList.toggle("paused", st === "paused");
    if ($("promptBox")) $("promptBox").classList.toggle("recording", st === "recording");

    if (st === "starting") {
      label.textContent = "准备中…";
      kbd.hidden = true;
      runIcon.hidden = true;
      mainBtn.disabled = true;
      round.innerHTML = icon("i-mic");
      round.title = "正在准备模型…";
      round.disabled = true;
    } else if (st === "recording") {
      label.textContent = "停止";
      kbd.hidden = true;
      runIcon.hidden = false;
      mainBtn.disabled = false;
      round.innerHTML = icon("i-pause");
      round.title = "暂停（快捷键 Ctrl+P）";
      round.disabled = false;
    } else if (st === "paused") {
      label.textContent = "停止";
      kbd.hidden = true;
      runIcon.hidden = false;
      mainBtn.disabled = false;
      round.innerHTML = icon("i-play");
      round.title = "继续（快捷键 Ctrl+P）";
      round.disabled = false;
    } else if (st === "stopping") {
      label.textContent = "收尾中…";
      kbd.hidden = true;
      runIcon.hidden = true;
      mainBtn.disabled = true;
      round.innerHTML = icon("i-mic");
      round.title = "正在收尾…";
      round.disabled = true;
    } else {
      const cont = S.segments.length > 0 || S.state.file;
      label.textContent = cont ? "继续记录" : "开始记录";
      kbd.hidden = false;
      runIcon.hidden = true;
      mainBtn.disabled = false;
      round.innerHTML = icon("i-mic");
      round.title = "开始记录（快捷键 Ctrl+Enter）";
      round.disabled = false;
    }
    renderStatusUI();
    renderSourceUI();
    renderLevel();
  }

  // ================================================================ 对话流渲染（增量）
  function turnSig(seg) {
    return JSON.stringify([seg.id, seg.text, seg.speaker, seg.tags, seg.proofread, seg.vp_score, seg.vp_name, hasCurrentAudio() ? 1 : 0]);
  }

  function renderTurnsAll() {
    const list = $("turnsList");
    list.innerHTML = "";
    for (const seg of S.segments) list.appendChild(makeTurnEl(seg));
    $("zeroState").hidden = S.segments.length > 0;
    const sc = $("chatScroll");
    sc.scrollTop = sc.scrollHeight;
  }

  function renderTurnsPreservingView() {
    const sc = $("chatScroll");
    const top = sc.scrollTop;
    const nearBottom = sc.scrollHeight - sc.scrollTop - sc.clientHeight < 120;
    renderTurnsAll();
    if (!nearBottom) sc.scrollTop = top;
  }

  function appendOrUpdateTurn(seg, allowReplace) {
    const list = $("turnsList");
    const existing = list.querySelector(`.turn[data-seg-id="${seg.id}"]`);
    if (existing) {
      if (!allowReplace && existing.dataset.sig === turnSig(seg)) return;
      if (allowReplace && existing.dataset.sig === turnSig(seg)) return;
      if (S.editingId === seg.id) return;
      const fresh = makeTurnEl(seg);
      existing.replaceWith(fresh);
      reorderTurnNode(list, fresh, seg);
    } else {
      const node = makeTurnEl(seg);
      node.classList.add("new");
      let inserted = false;
      for (const child of list.children) {
        if (turnAfter(child, seg)) {
          list.insertBefore(node, child);
          inserted = true;
          break;
        }
      }
      if (!inserted) list.appendChild(node);
    }
    $("zeroState").hidden = S.segments.length > 0;
  }

  function turnAfter(child, seg) {
    const ct0 = parseFloat(child.dataset.t0 || "0");
    const st0 = Number(seg.t0 || 0);
    if (ct0 !== st0) return ct0 > st0;
    return Number(child.dataset.segId) > seg.id;
  }

  function reorderTurnNode(list, node, seg) {
    list.removeChild(node);
    for (const child of list.children) {
      if (turnAfter(child, seg)) {
        list.insertBefore(node, child);
        return;
      }
    }
    list.appendChild(node);
  }

  function makeTurnEl(seg) {
    const el = document.createElement("div");
    el.className = "turn";
    el.dataset.segId = String(seg.id);
    el.dataset.t0 = String(seg.t0 || 0);
    el.dataset.sig = turnSig(seg);
    fillTurnInner(el, seg);
    return el;
  }

  function fillTurnInner(el, seg) {
    const tags = (S.state.tags_enabled !== false && seg.tags) || [];
    const tagHtml = tags.map((t) => t === "骰点"
      ? `<span class="tag tag-dice">${icon("i-dice")}骰点</span>`
      : `<span class="tag tag-san">理智</span>`).join("");
    const vpHtml = (seg.vp_score !== undefined && seg.vp_score !== null)
      ? `<span class="tag-vp meta-badge vp" title="声纹匹配：${esc(seg.vp_name || "")}（相似度 ${esc(seg.vp_score)}）">声纹 ${Number(seg.vp_score).toFixed(2)}</span>`
      : "";
    const proofHtml = seg.proofread ? `<span class="meta-badge proof" title="已人工校对">已校对</span>` : "";
    const dotColor = spkColor(seg.speaker);

    el.innerHTML = `
      <div class="turn-label turn-head">
        <div class="turn-label-left">
          <button class="turn-speaker-btn speaker-chip-btn" data-act="spk" type="button" title="点击改派发言人">
            <i class="spk-dot" style="background:${dotColor}"></i><span class="turn-speaker">${esc(seg.speaker || "未标注")}</span>
          </button>
          <span class="turn-time" title="起止时间（秒）：${Number(seg.t0).toFixed(1)} - ${Number(seg.t1).toFixed(1)}">${fmtShort(seg.t0)} – ${fmtShort(seg.t1)}</span>
          ${tagHtml}${vpHtml}${proofHtml}
        </div>
        <div class="turn-actions">
          ${hasCurrentAudio() ? `<button class="icon-btn sm" data-act="play" type="button" title="回听这段原声">${icon("i-volume")}</button>` : ""}
          <button class="icon-btn sm" data-act="proof" type="button" title="${seg.proofread ? "取消校对标记" : "标记已人工校对"}">${icon("i-check")}</button>
          <button class="icon-btn sm" data-act="edit" type="button" title="编辑文字">${icon("i-edit")}</button>
          <button class="icon-btn sm" data-act="vp" type="button" title="把这段话注册为声纹">${icon("i-wave")}</button>
          <button class="icon-btn sm" data-act="del" type="button" title="从 Log 中移除这段">${icon("i-trash")}</button>
        </div>
      </div>
      <div class="turn-body" data-act="body" title="点击直接改字（Enter 保存，Shift+Enter 换行）">${esc(seg.text || "")}</div>
    `;

    el.querySelector('[data-act="spk"]').addEventListener("click", (ev) => {
      ev.stopPropagation();
      openReassignPopover(ev.currentTarget, seg);
    });
    el.querySelector('[data-act="body"]').addEventListener("click", () => {
      const sel = window.getSelection();
      if (sel && String(sel).length > 0) return;
      startInlineEdit(el, seg);
    });
    el.querySelector('[data-act="edit"]').addEventListener("click", () => startInlineEdit(el, seg));
    const pb = el.querySelector('[data-act="play"]');
    if (pb) pb.addEventListener("click", (ev) => { ev.stopPropagation(); playSegmentAudio(seg); });
    el.querySelector('[data-act="vp"]').addEventListener("click", () => openEnrollModal(seg));
    el.querySelector('[data-act="proof"]').addEventListener("click", () => {
      send({ cmd: "update_segment", id: seg.id, proofread: !seg.proofread });
    });
    el.querySelector('[data-act="del"]').addEventListener("click", () => {
      openConfirm("移除这一段文字？", "只会移除这条转写段落，不会删除任何存档文件。", "移除", () => {
        send({ cmd: "delete_segment", id: seg.id });
      });
    });
  }

  function startInlineEdit(el, seg) {
    if (S.editingId !== null) return;
    S.editingId = seg.id;
    const body = el.querySelector('[data-act="body"]');
    body.innerHTML = `
      <textarea class="turn-edit-area"></textarea>
      <div class="edit-toolbar">
        <button class="btn btn-sm primary" data-x="save" type="button">保存</button>
        <button class="btn btn-sm ghost" data-x="cancel" type="button">取消</button>
        <span class="field-help">Enter 完成 · Shift+Enter 换行 · Esc 取消</span>
      </div>
    `;
    const ta = body.querySelector("textarea");
    ta.value = seg.text || "";
    ta.focus();
    ta.setSelectionRange(ta.value.length, ta.value.length);

    const finish = (saveIt) => {
      if (S.editingId !== seg.id) return;
      S.editingId = null;
      const latest = S.segments.find((s) => s.id === seg.id);
      if (!latest) {
        // 编辑期间该段被其它客户端删除：直接移除节点，不把旧文本画回来
        if (el.parentNode) el.parentNode.removeChild(el);
        return;
      }
      if (saveIt && ta.value.trim() !== (latest.text || "")) {
        send({ cmd: "update_segment", id: seg.id, text: ta.value });
      }
      fillTurnInner(el, latest);
      el.dataset.sig = turnSig(latest);
    };
    body.querySelector('[data-x="save"]').addEventListener("click", () => finish(true));
    body.querySelector('[data-x="cancel"]').addEventListener("click", () => finish(false));
    ta.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") {
        ev.preventDefault();
        ev.stopPropagation();  // 阻止冒泡到全局快捷键关闭抽屉
        finish(false);
      } else if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing && ev.keyCode !== 229) {
        // 含 Ctrl+Enter：只保存文本并阻止冒泡，绝不能触发全局「开始/停止记录」
        ev.preventDefault();
        ev.stopPropagation();
        finish(true);
      }
    });
  }

  function renderPartial() {
    const box = $("partialBox");
    if (!pref("showPartial", true)) {
      box.className = "composer-live placeholder";
      box.title = "";
      box.textContent = "实时字幕预览已隐藏（不影响转写落段）";
      return;
    }
    const txt = (S.partial.text || "").trim();
    const st = S.state ? S.state.status : "idle";
    const spk = S.partial.speaker || (S.state && S.state.current_speaker) || "";
    box.title = txt && spk ? `正在说 · ${spk}` : "";
    if (txt) {
      box.className = "composer-live";
      box.innerHTML = `${esc(txt)}<span class="partial-caret"></span>`;
    } else if (st === "recording") {
      box.className = "composer-live placeholder listening";
      box.textContent = "正在聆听，开口说话…";
    } else if (st === "starting") {
      box.className = "composer-live placeholder listening";
      box.textContent = "正在预热本地识别模型，马上开始…";
    } else if (st === "paused") {
      box.className = "composer-live placeholder";
      box.textContent = "已暂停 · 点右侧麦克风或按 Ctrl+P 继续";
    } else if (st === "stopping") {
      box.className = "composer-live placeholder";
      box.textContent = "正在整理最后一句并归档…";
    } else if (S.model && !S.model.ready) {
      box.className = "composer-live placeholder";
      box.textContent = "语音模型尚未下载 · 点右侧模型卡片下载后即可开始";
    } else {
      box.className = "composer-live placeholder";
      box.textContent = "按 Ctrl+Enter 或点右侧「开始记录」，开口说话…";
    }
  }

  function renderLevel() {
    const eq = $("miniEq");
    if (eq) eq.hidden = !(S.state && S.state.status === "recording");
  }

  function maybeAutoScroll() {
    if (!pref("autoScroll", true)) return;
    const sc = $("chatScroll");
    const dist = sc.scrollHeight - sc.scrollTop - sc.clientHeight;
    if (dist < 140) requestAnimationFrame(() => { sc.scrollTop = sc.scrollHeight; });
  }

  // ================================================================ 声纹面板
  function renderVoiceprintPanel() {
    const vp = (S.state && S.state.voiceprints) || { available: false, speakers: [], auto: true, threshold: 0.5 };
    setSwitchUI($("swVpAuto"), vp.auto !== false);
    renderSpeakerModeUI();
    renderLiveEnrollUI();
    const th = Number(vp.threshold !== undefined ? vp.threshold : 0.5);
    $("vpThresholdBadge").textContent = th.toFixed(2);
    $("rangeVpThreshold").value = String(th);

    const infoBox = $("vpAvailabilityBox");
    const isDownloadingVp = S.download && S.download.running && (S.download.kind === "vp" || S.download.kind === "all");
    if (!vp.available) {
      infoBox.innerHTML = `<div class="banner-warn">${esc(vp.hint || "声纹模型不可用，已降级为手动发言人归属；转写等其余功能不受影响。")}</div>` +
        (isDownloadingVp ? `<div class="progress-track"><div class="progress-fill" style="width:30%"></div></div>` : "");
      $("vpDownloadBox").hidden = false;
    } else {
      infoBox.innerHTML = `<div class="banner-info" style="margin-bottom:8px">声纹模型已就绪（离线运行，声纹向量仅存在本机）。</div>`;
      $("vpDownloadBox").hidden = true;
    }

    const list = vp.all || vp.speakers || [];
    $("vpCount").textContent = String(list.length);
    const box = $("vpList");
    if (!list.length) {
      box.innerHTML = `<div class="field-desc">还没有注册声纹。在段落右侧点「声纹」图标（或悬停按钮）即可注册。</div>`;
      return;
    }
    box.innerHTML = "";
    for (const s of list) {
      const row = document.createElement("div");
      row.className = "vp-item";
      row.innerHTML = `<div class="vp-item-main"><div class="vp-item-name">${esc(s.name)}</div><div class="vp-item-sub">${s.samples} 段样本 · ${esc(s.updated || "")}</div></div>`;
      const btn = document.createElement("button");
      btn.className = "btn btn-sm ghost";
      btn.textContent = "删除";
      btn.addEventListener("click", () => send({ cmd: "vp_forget", name: s.name }));
      row.appendChild(btn);
      box.appendChild(row);
    }
  }

  // ================================================================ Oopz 面板
  function renderLiveEnrollUI() {
    if (!S.state) return;
    const job = S.vpLiveJob || null;
    const vp = S.state.voiceprints || { available: false };
    const locked = !!S.state.source_locked;
    const sel = $("vpLiveSource");
    if (sel) {
      const groups = [
        ["本机麦克风", S.devices.filter((d) => d.kind === "mic")],
        ["系统内录", S.devices.filter((d) => d.kind === "loopback")],
        ["Oopz 独立成员（单人声纹）", S.devices.filter((d) => d.kind === "oopz" && d.id !== "oopz:mix")],
      ];
      const flat = groups.flatMap((g) => g[1]);
      const want = (S.vpLiveSourcePick && flat.some((d) => d.id === S.vpLiveSourcePick))
        ? S.vpLiveSourcePick
        : ((flat.find((d) => d.kind === "mic" && d.is_default) || flat[0] || {}).id || "");
      const sig = JSON.stringify([want, groups.map(([g, list]) => [g, list.map((d) => [d.id, d.name])])]);
      if (sel.dataset.optsSig !== sig) {
        let html = "";
        for (const [g, list] of groups) {
          if (!list.length) continue;
          html += `<optgroup label="${esc(g)}">`;
          for (const d of list) html += `<option value="${esc(d.id)}"${d.id === want ? " selected" : ""}>${esc(d.name)}</option>`;
          html += "</optgroup>";
        }
        if (!html) html = `<option value="">暂无可选声源</option>`;
        sel.innerHTML = html;
        sel.dataset.optsSig = sig;
      }
      sel.disabled = !!job;
    }
    const btn = $("btnStartVpLive");
    if (btn) {
      if (job) {
        const left = Math.max(0, Number(job.seconds || 6) - Number(job.elapsed || 0));
        btn.textContent = `取消录入（剩余 ${left.toFixed(1)} 秒）`;
        btn.classList.remove("primary");
        btn.disabled = false;
      } else {
        btn.textContent = "开始录 6 秒声纹";
        btn.classList.add("primary");
        btn.disabled = !vp.available || locked;
      }
    }
    const line = $("vpLiveStatusLine");
    if (line) {
      line.hidden = !job;
      if (job) line.textContent = `正在采集「${job.name}」的声纹：${Number(job.elapsed || 0).toFixed(1)} / ${Number(job.seconds || 6).toFixed(0)} 秒，请持续清晰说话…`;
    }
    const obWrap = $("oopzVpLiveWrap");
    if (obWrap) {
      obWrap.hidden = !job;
      if (job) $("oopzVpLiveLine").textContent = `正在录「${job.name}」声纹 ${Number(job.elapsed || 0).toFixed(1)}/${Number(job.seconds || 6).toFixed(0)}s`;
    }
  }

  function startVpLiveJob(name, deviceId) {
    name = (name || "").trim();
    if (!name) { toast("请先填写声纹名字", "err"); return; }
    if (!deviceId) { toast("请选择声纹来源", "err"); return; }
    const ok = send({ cmd: "vp_live_enroll", name, device: deviceId, seconds: 6 });
    if (ok !== false) toast(`开始为「${name}」录声纹（6 秒）：请现在连续说几句话`);
  }

  function renderOopzPanel() {
    const o = S.oopz || {};
    const box = $("oopzStatusBox");
    if (o.error) {
      box.className = "banner-warn";
      box.textContent = o.error;
    } else if (o.running) {
      box.className = "banner-info";
      box.textContent = `已连接域 ${o.area} / 频道 ${o.channel}，当前来源成员 ${o.tracks ? o.tracks.filter((t) => t.active).length : 0} 位。在「声音来源」里选 Oopz·某人即可只录 TA，身份零误差；也可选全员混音配合声纹归属。`;
    } else if (o.joining) {
      box.className = "banner-info";
      box.textContent = "正在启动监听页并进入语音频道…";
    } else {
      box.className = "banner-info";
      box.textContent = o.credentials
        ? "凭据已配置在本机。填入域 ID 与语音频道 ID 后点连接即可。"
        : "尚未配置本机 Oopz 凭据，请先点下方「填写 / 更新 Oopz 凭据」保存。";
    }
    if (document.activeElement !== $("oopzArea")) $("oopzArea").value = o.area || pref("oopzArea", "");
    if (document.activeElement !== $("oopzChannel")) $("oopzChannel").value = o.channel || pref("oopzChannel", "");
    $("btnOopzConnect").disabled = !!(o.running || o.joining);
    $("btnOopzDisconnect").disabled = !(o.running || o.joining);

    const tracks = (o.tracks || []).filter((t) => t.active);
    const listBox = $("oopzMembersList");
    listBox.innerHTML = tracks.length
      ? `<div class="field-desc" style="margin:6px 0">当前可单独收听的成员（点名字设为当前发言人，点右侧图标只录 TA）：</div>`
      : "";
    for (const t of tracks) {
      const row = document.createElement("div");
      row.className = "vp-item";
      row.style.marginBottom = "4px";
      row.innerHTML = `<div class="vp-item-main" style="cursor:pointer;flex:1;min-width:0"><div class="vp-item-name">${esc(t.name)}</div></div>`;
      row.querySelector(".vp-item-main").addEventListener("click", () => {
        send({ cmd: "set_speaker", speaker: t.name });
        toast(`当前发言人已设为 ${t.name}`);
      });
      const acts = document.createElement("div");
      acts.style.cssText = "display:flex;gap:5px;flex:none";
      const vpBtn = document.createElement("button");
      vpBtn.type = "button";
      vpBtn.className = "btn btn-sm ghost";
      vpBtn.textContent = S.vpLiveJob ? "录音中…" : "录声纹";
      vpBtn.title = "从 TA 的独立音轨采 6 秒声音直接注册为声纹（不用先录段落）";
      vpBtn.disabled = !!S.vpLiveJob || !((S.state && S.state.voiceprints && S.state.voiceprints.available));
      vpBtn.addEventListener("click", () => {
        S.vpLiveSourcePick = t.device_id;
        if ($("vpLiveName")) $("vpLiveName").value = t.name;
        startVpLiveJob(t.name, t.device_id);
        renderLiveEnrollUI();
      });
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn btn-sm";
      btn.textContent = "只录 TA";
      btn.disabled = !!(S.state && S.state.source_locked);
      btn.addEventListener("click", () => selectSource(t.device_id));
      acts.appendChild(vpBtn);
      acts.appendChild(btn);
      row.appendChild(acts);
      listBox.appendChild(row);
    }
    renderLiveEnrollUI();
  }

  function selectSource(deviceId) {
    if (!deviceId) return;
    setPref("lastSource", deviceId);
    send({ cmd: "set_source", device: deviceId });
  }

  // ================================================================ 引擎模型卡片与弹窗
  function renderEngineCard() {
    const ready = !!(S.model && S.model.ready);
    $("engineName").textContent = ready ? "离线流式语音识别" : "语音模型未就绪";
    const dl = S.download || {};
    if (dl.running && dl.kind !== "refine") {
      const total = dl.total || 1;
      const pct = Math.min(100, Math.round((dl.done || 0) / total * 100));
      $("engineSub").textContent = `模型下载中 ${pct}%（${dl.file || ""}）`;
    } else {
      $("engineSub").textContent = ready
        ? "sherpa-onnx · Zipformer int8 · 已就绪"
        : `缺少 ${(S.model.missing || []).length || "若干"} 个文件 · 点此下载`;
    }
  }

  function fmtMB(bytes) {
    const n = Number(bytes) || 0;
    if (!n) return "";
    return (n / (1024 * 1024)).toFixed(n >= 100 * 1024 * 1024 ? 1 : 2) + " MB";
  }

  function modelProgressText(kind) {
    const dl = S.download || {};
    if (!dl.running) return "";
    const card = modelCardsData().find((x) => x.id === kind);
    const matchKind = card ? (card.kind || card.id) : kind;
    if (dl.kind && dl.kind !== "all" && dl.kind !== matchKind) return "";
    const total = dl.total || 1;
    const pct = Math.min(100, Math.round((dl.done || 0) / total * 100));
    return `下载中 ${pct}%${dl.file ? "（" + dl.file + "）" : ""}`;
  }

  function modelCardsData() {
    const m = S.model || {};
    const v = S.vpModel || {};
    const vps = (S.state && S.state.voiceprints) || {};
    const vpFileReady = !!v.available;
    const vpReady = vpFileReady && vps.available !== false;
    const asrFiles = Array.isArray(m.files) && m.files.length ? m.files : (m.missing || []).map((n) => ({ name: n, size: 0, ready: false }));
    const vpFiles = Array.isArray(v.files) && v.files.length ? v.files : (v.model ? [{ name: v.model, size: v.size, ready: vpFileReady }] : []);
    return [
      {
        id: "asr", cat: "asr", catLabel: "语音转写", featured: true, kind: "asr",
        name: "Zipformer 中英流式", slug: "sherpa-onnx-streaming-zipformer-bilingual-zh-en-int8",
        ready: !!m.ready,
        desc: "完全离线的中英双语流式语音识别模型，支持实时字幕预览与停顿约 1 秒自动断句，是本工作台的主转写引擎。",
        costLine: "本地 CPU 推理 · 离线免费 ¥0.00，无云端 API 计费",
        specLine: m.ready ? `模型已就绪 · 四件套共 ${fmtMB(m.total_bytes) || "约 189 MB"}（int8 量化）` : "模型待下载 · 需准备约 189 MB 模型四件套",
        versionLine: "模型版本：2023-02-20 · int8 量化 · 16 kHz 单声道",
        details: "下载源：ModelScope 魔搭国内镜像（主）+ hf-mirror 镜像（备），下载后自动校验 SHA-256。首次下载后完全离线运行，识别线程 2，端点规则：静音 1.0s 成段、单段上限 110s。",
        files: asrFiles,
        dir: m.dir || "models/",
      },
      {
        id: "vp", cat: "vp", catLabel: "声纹识别", featured: false, kind: "vp",
        name: "CAM++ 声纹识别", slug: "3dspeaker-speech-campplus-sv-zh-en-16k-advanced",
        ready: vpReady,
        desc: "3D-Speaker CAM++ 说话人声纹嵌入模型，把语音压缩为 192 维特征向量，用于声纹注册、相似度徽标与自动分人归属。",
        costLine: "本地离线推理 · 免费 ¥0.00（可选增强，不装不影响转写）",
        specLine: vpReady ? `声纹模型已就绪 · ${fmtMB(v.size) || "约 27 MB"} · 192 维向量` : (vpFileReady ? "声纹模型文件已安装但加载异常（可尝试重新校验或重下）" : "声纹模型未安装 · 当前已自动降级为手动发言人标注"),
        versionLine: "规格：16 kHz · 192 维嵌入 · 默认匹配阈值 0.50（可调）",
        details: "声纹数据仅为 192 维浮点特征向量，保存在本机 voiceprints.json 中，不含录音、无法回放。模型加载失败或缺失时转写、校对、导出等其余功能完全不受影响，下载完成后无需重启即可自动恢复。",
        files: vpFiles,
        dir: v.dir || m.dir || "models/",
        urls: v.urls || [],
      },
      ...refineModelCardsData(),
    ];
  }

  function refineModelCardsData() {
    const list = (Array.isArray(S.refineModels) && S.refineModels.length) ? S.refineModels : [{
      id: "qwen3_asr_1.7b", name: "Qwen3-ASR-1.7B 离线精修", slug: "qwen3-asr-1.7b-int8-offline-refine",
      ready: false, size_label: "2.5 GB", total_bytes: 2455671436, dir: "models_offline/", files: [], urls: [],
    }];
    return list.map((rm) => {
      const sz = rm.size_label || "2.5 GB";
      return {
        id: "refine:" + rm.id,
        modelId: rm.id,
        isRefine: true,
        refineActive: rm.id === S.refineModelId,
        cat: "refine", catLabel: "精修重转", featured: true, kind: "refine",
        name: rm.name || "Qwen3-ASR-1.7B 离线精修",
        slug: rm.slug || "qwen3-asr-1.7b-int8-offline-refine",
        ready: !!rm.ready,
        desc: "高精度离线语音识别大模型（int8），专门用于跑完后对已保存的原录音做事后精修重转；不参与实时听写，不影响实时出字延迟。",
        costLine: "本地离线推理 · 支持 GPU（CUDA）加速与 CPU 回退 · 免费 ¥0.00（可选增强，不装不影响实时转写）",
        specLine: rm.ready
          ? `模型已就绪 · 共 ${sz}（int8 量化） · ${rm.id === S.refineModelId ? "当前默认精修模型" : "点击卡片设为默认精修模型"}`
          : `模型待下载 · 共需约 ${sz}（下载后可用于高精度事后精修）`,
        versionLine: "能力：中英混说 / 多方言口音 · 专有名词热词 · 分轨按人识别",
        details: "使用方式：下载就绪后，在「历史记录」对应场次点击「精修」（或在「导出」页点「离线精修重转」）即可调用。若录音来自「Oopz 全场分轨并行」，会按每位成员的独立音轨分别识别并直接锁定本人昵称；若为混音录音则自动匹配已注册的声纹库。GPU 推理使用独立环境 .venv-gpu（显存约 4.2 GB），异常时自动回退 CPU；模型文件与运行环境相互独立，不改动实时转写环境。点击本卡片可将其设为默认精修模型。无需提前配置运行环境：下载模型后即可直接精修——未配置独立 .venv-gpu 时自动使用软件内置 Python 环境以 CPU 模式识别（约 2 倍实时），配置 .venv-gpu 后自动启用 CUDA GPU 加速。",
        files: (rm.files || []).map((f) => ({ name: f.name, size: f.size, ready: !!f.ready })),
        dir: rm.dir || "models_offline/",
        urls: rm.urls || [],
        sizeLabel: sz,
      };
    });
  }

  function starredModels() {
    const arr = pref("starredModels", []);
    return Array.isArray(arr) ? arr : [];
  }

  function filteredModelCards() {
    const q = S.modelSearch.trim().toLowerCase();
    const stars = starredModels();
    return modelCardsData().filter((m) => {
      if (S.modelStarredOnly && !stars.includes(m.id)) return false;
      if (S.modelCat === "asr" && m.cat !== "asr") return false;
      if (S.modelCat === "vp" && m.cat !== "vp") return false;
      if (S.modelCat === "refine" && m.cat !== "refine") return false;
      if (S.modelCat === "featured" && !m.featured && !stars.includes(m.id)) return false;
      if (q) {
        const hay = `${m.name} ${m.slug} ${m.desc} ${m.catLabel}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }

  function modelCardHtml(m) {
    const starred = starredModels().includes(m.id);
    const selected = S.modelSelected === m.id;
    const expanded = !!S.modelExpanded[m.id];
    const prog = modelProgressText(m.id);
    const filesHtml = (m.files || []).map((f) => `
      <div class="m-exp-file">
        <span class="m-exp-file-name">${esc(f.name)}</span>
        <span class="m-exp-file-meta">
          <span>${esc(fmtMB(f.size) || "未知大小")}</span>
          <span class="${f.ready ? "ok" : "bad"}">${f.ready ? "SHA 通过" : "缺失/待下"}</span>
        </span>
      </div>`).join("");
    const urlsHtml = m.urls && m.urls.length
      ? `<div class="m-exp-desc">下载镜像源：${m.urls.map((u) => esc(String(u).replace(/^https?:\/\//, "").split("/")[0])).join("、")}</div>`
      : "";
    return `
      <div class="m-card${selected ? " selected" : ""}" data-mid="${esc(m.id)}" tabindex="0" aria-label="${esc(m.name)}，点击查看或选中该模型">
        <div class="m-card-top">
          <div class="m-card-icon"><svg class="icon"><use href="#i-wave"/></svg></div>
          <div class="m-card-head">
            <div class="m-card-title-row">
              <span class="m-card-title">${esc(m.name)}</span>
              <span class="m-badge ${m.ready ? "ready" : "missing"}">${m.ready ? "已就绪" : "未就绪"}</span>
              ${m.isRefine && m.refineActive ? `<span class="m-badge refine-pick">当前精修</span>` : ""}
            </div>
            <div class="m-card-subtitle" title="${esc(m.slug)}">${esc(m.slug)}</div>
          </div>
          <div class="m-card-actions">
            <button class="m-act-btn${starred ? " active" : ""}" type="button" data-mact="star" title="${starred ? "取消收藏" : "收藏模型"}" aria-label="${starred ? "取消收藏" : "收藏"} ${esc(m.name)}"><svg class="icon"><use href="#i-star"/></svg></button>
            <button class="m-act-btn" type="button" data-mact="copy" title="复制模型标识" aria-label="复制 ${esc(m.name)} 标识"><svg class="icon"><use href="#i-copy"/></svg></button>
            <button class="m-act-btn" type="button" data-mact="download" title="下载或补齐此模型" aria-label="下载 ${esc(m.name)}"><svg class="icon"><use href="#i-download"/></svg></button>
          </div>
        </div>
        <ul class="m-card-details">
          <li><svg class="icon"><use href="#i-info"/></svg><span>${esc(m.desc)}</span></li>
          <li>
            <svg class="icon"><use href="#i-coin"/></svg><span>${esc(m.costLine)}</span>
            <button class="m-learn-more" type="button" data-mact="expand" aria-expanded="${expanded ? "true" : "false"}">${expanded ? "收起详情" : "查看模型卡"}</button>
          </li>
          <li><svg class="icon"><use href="#i-rocket"/></svg><span>${esc(m.versionLine)}</span></li>
          <li data-prog-row="${esc(m.id)}" ${prog ? "" : "hidden"}><svg class="icon"><use href="#i-download"/></svg><span class="m-prog-text" data-mid-prog="${esc(m.id)}">${esc(prog)}</span></li>
        </ul>
        <div class="m-expand-panel" data-mpanel="${esc(m.id)}" ${expanded ? "" : "hidden"}>
          <div class="m-exp-desc">${esc(m.details)}</div>
          <div class="m-exp-dir">本地目录：<code>${esc(m.dir)}</code></div>
          ${filesHtml}
          ${urlsHtml}
          <div class="m-exp-actions">
            <button class="btn btn-sm primary" type="button" data-mact="download">${m.ready ? "重新下载 / 补齐缺失文件" : (m.kind === "refine" ? `下载精修模型（约 ${m.sizeLabel || "2.5 GB"}）` : (m.kind === "vp" ? "下载声纹模型（约 27 MB）" : "下载语音模型（约 189 MB）"))}</button>
            <button class="btn btn-sm" type="button" data-mact="verify">SHA-256 全量校验</button>
          </div>
        </div>
      </div>`;
  }

  function renderModelCards() {
    const listEl = $("modelCardsList");
    if (!listEl) return;
    const sc = $("modelListScroll");
    const keepTop = sc ? sc.scrollTop : 0;
    const list = filteredModelCards();
    listEl.innerHTML = list.map(modelCardHtml).join('<div class="m-row-divider" role="separator"></div>');
    if (sc) sc.scrollTop = keepTop;
    if ($("modelEmptyState")) $("modelEmptyState").hidden = list.length > 0;
    if ($("btnModelSearchClear")) $("btnModelSearchClear").hidden = !S.modelSearch;
    document.querySelectorAll("#modelFilterChips .md-chip[data-mcat]").forEach((b) => {
      b.classList.toggle("active", b.dataset.mcat === S.modelCat);
    });
    const starFilter = $("btnModelStarredFilter");
    if (starFilter) {
      starFilter.classList.toggle("active", S.modelStarredOnly);
      starFilter.setAttribute("aria-pressed", S.modelStarredOnly ? "true" : "false");
    }
  }

  function updateModelDrawerProgress() {
    if (!S.modelDrawerOpen) return;
    document.querySelectorAll("#modelCardsList [data-mid-prog]").forEach((el) => {
      const id = el.dataset.midProg;
      const txt = modelProgressText(id);
      el.textContent = txt;
      const row = el.closest("[data-prog-row]");
      if (row) row.hidden = !txt;
    });
  }

  function selectModelCard(id) {
    S.modelSelected = id;
    setPref("selectedModelId", id);
    const m = modelCardsData().find((x) => x.id === id);
    if (m && m.isRefine && m.modelId) {
      if (S.refineModelId !== m.modelId) {
        S.refineModelId = m.modelId;
        send({ cmd: "set_refine_model", model_id: m.modelId });
        toast(m.ready ? `已设为默认精修模型：${m.name}` : `已选择 ${m.name} 作为默认精修模型（尚未下载，点下载按钮获取）`);
      }
      document.querySelectorAll("#modelCardsList .m-card[data-mid^='refine:']").forEach((el) => {
        const mm = modelCardsData().find((x) => x.id === el.dataset.mid);
        const badgeWrap = el.querySelector(".m-card-title-row");
        if (!badgeWrap) return;
        const oldPick = badgeWrap.querySelector(".m-badge.refine-pick");
        if (oldPick) oldPick.remove();
        if (mm && mm.refineActive) {
          badgeWrap.insertAdjacentHTML("beforeend", `<span class="m-badge refine-pick">当前精修</span>`);
        }
      });
    }
    document.querySelectorAll("#modelCardsList .m-card").forEach((el) => {
      el.classList.toggle("selected", el.dataset.mid === id);
    });
  }

  function toggleModelStar(id) {
    const stars = starredModels().slice();
    const idx = stars.indexOf(id);
    if (idx >= 0) stars.splice(idx, 1);
    else stars.push(id);
    setPref("starredModels", stars);
    renderModelCards();
  }

  function copyModelSlug(text) {
    const done = () => toast("已复制模型标识：" + text);
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done, () => fallbackCopyText(text, done));
    } else {
      fallbackCopyText(text, done);
    }
  }

  function fallbackCopyText(text, done) {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.cssText = "position:fixed;opacity:0;left:-9999px";
    document.body.appendChild(ta);
    ta.select();
    try { document.execCommand("copy"); done(); } catch (e) { toast("复制失败，请手动复制：" + text, "warn"); }
    ta.remove();
  }

  function openModelDrawer(initialCat, focusCardId) {
    closeModal();
    closeRefineDrawer();
    closePopover();
    closeDrawers();
    S.modelDrawerOpen = true;
    S.modelSearch = "";
    S.modelCat = initialCat || "all";
    S.modelStarredOnly = false;
    $("modelSearchInput").value = "";
    if (focusCardId) {
      S.modelSelected = focusCardId;
      S.modelExpanded[focusCardId] = true;
    }
    $("modelDrawerBackdrop").hidden = false;
    $("modelDrawer").hidden = false;
    renderModelCards();
    if (focusCardId) {
      setTimeout(() => {
        const el = document.querySelector(`#modelCardsList .m-card[data-mid="${focusCardId}"]`);
        if (el) el.scrollIntoView({ block: "center", behavior: "smooth" });
      }, 80);
    }
    lakeUiStateChanged();
    if (window.innerWidth > 880) {
      setTimeout(() => { if (S.modelDrawerOpen) $("modelSearchInput").focus(); }, 60);
    }
  }

  function closeModelDrawer() {
    if (!S.modelDrawerOpen) return;
    S.modelDrawerOpen = false;
    $("modelDrawerBackdrop").hidden = true;
    $("modelDrawer").hidden = true;
    lakeUiStateChanged();
  }

  function handleModelDrawerClick(ev) {
    const actBtn = ev.target.closest("[data-mact]");
    if (actBtn) {
      const card = actBtn.closest(".m-card");
      const id = card ? card.dataset.mid : "";
      const m = modelCardsData().find((x) => x.id === id);
      if (!m) return;
      ev.stopPropagation();
      const act = actBtn.dataset.mact;
      if (act === "star") {
        toggleModelStar(id);
      } else if (act === "copy") {
        copyModelSlug(m.slug);
      } else if (act === "download") {
        S.modelExpanded[id] = true;
        renderModelCards();
        send({ cmd: "download_models", kind: m.kind });
        toast(m.ready
          ? `已提交 ${m.name} 补齐/更新任务（按 SHA-256 跳过完好文件）`
          : `已开始下载 ${m.name}${m.kind === "refine" ? "（约 2.5 GB，支持断点续传）" : ""}，进度实时显示在卡片中`);
      } else if (act === "verify") {
        send({ cmd: "verify_models", kind: m.kind });
        toast("正在后台计算模型文件 SHA-256，请稍候…");
      } else if (act === "expand") {
        S.modelExpanded[id] = !S.modelExpanded[id];
        const panel = card.querySelector(`[data-mpanel="${id}"]`);
        if (panel) panel.hidden = !S.modelExpanded[id];
        actBtn.textContent = S.modelExpanded[id] ? "收起详情" : "查看模型卡";
        actBtn.setAttribute("aria-expanded", S.modelExpanded[id] ? "true" : "false");
      }
      return;
    }
    const card = ev.target.closest(".m-card");
    if (card) selectModelCard(card.dataset.mid);
  }

  // ================================================================ 弹窗与菜单
  function openModal(html, bind) {
    closeModal();
    $("modalCard").innerHTML = html;
    $("modalOverlay").hidden = false;
    S.modalIsOpen = true;
    lakeUiStateChanged();
    if (bind) bind($("modalCard"));
  }

  function closeModal() {
    $("modalOverlay").hidden = true;
    $("modalCard").innerHTML = "";
    S.modalIsOpen = false;
    lakeUiStateChanged();
  }

  function openConfirm(title, desc, okText, onOk) {
    openModal(`
      <div class="modal-title">${esc(title)}</div>
      <div class="modal-desc">${esc(desc)}</div>
      <div class="modal-foot">
        <button class="btn" data-c="no">取消</button>
        <button class="btn primary" data-c="ok">确定${""}</button>
      </div>
    `, (card) => {
      card.querySelector('[data-c="no"]').addEventListener("click", closeModal);
      card.querySelector('[data-c="ok"]').textContent = okText || "确定";
      card.querySelector('[data-c="ok"]').addEventListener("click", () => {
        closeModal();
        onOk();
      });
    });
  }

  function openPopover(anchor, html, bind) {
    closePopover();
    const pop = $("popover");
    pop.innerHTML = html;
    pop.hidden = false;
    S.popoverIsOpen = true;
    const r = anchor.getBoundingClientRect();
    const w = pop.offsetWidth || 260;
    const h = pop.offsetHeight || 200;
    let left = Math.min(Math.max(8, r.left), window.innerWidth - w - 8);
    let top = r.bottom + 6;
    if (top + h > window.innerHeight - 8) top = Math.max(8, r.top - h - 6);
    pop.style.left = left + "px";
    pop.style.top = top + "px";
    if (bind) bind(pop);
    setTimeout(() => document.addEventListener("click", onDocClickForPopover), 10);
  }

  function onDocClickForPopover(ev) {
    const pop = $("popover");
    if (!pop.contains(ev.target)) closePopover();
  }

  function closePopover() {
    $("popover").hidden = true;
    S.popoverIsOpen = false;
    document.removeEventListener("click", onDocClickForPopover);
  }

  function openEnrollModal(seg) {
    openModal(`
      <div class="modal-title">注册声纹</div>
      <div class="modal-desc">把这段话的特征注册到某个人名下；同名多次注册不同段落会自动取质心增强。</div>
      <div style="padding:10px 12px;border-radius:12px;background:var(--bg-subtle);font-size:12.5px;line-height:1.6;color:var(--text-secondary)">${esc(seg.text || "")}</div>
      <input class="input" placeholder="输入此人名字，如：阿杰 / 守秘人" value="${esc(seg.speaker || "")}" maxlength="24">
      <div class="modal-foot">
        <button class="btn" data-c="no">取消</button>
        <button class="btn primary" data-c="ok">注册</button>
      </div>
    `, (card) => {
      const input = card.querySelector("input");
      input.focus();
      const doIt = () => {
        const name = input.value.trim();
        if (!name) { toast("请填写名字", "warn"); return; }
        closeModal();
        send({ cmd: "vp_enroll", id: seg.id, name });
      };
      card.querySelector('[data-c="no"]').addEventListener("click", closeModal);
      card.querySelector('[data-c="ok"]').addEventListener("click", doIt);
      input.addEventListener("keydown", (ev) => { if (ev.key === "Enter" && !ev.isComposing) doIt(); });
    });
  }

  function openReassignPopover(anchor, seg) {
    const names = (S.state.speakers || []).slice();
    const html = `<div class="menu-label">改派给（仅改发言人，不标记已校对）</div>` +
      names.map((n) => `<button class="menu-item${n === seg.speaker ? " sel" : ""}" data-sp="${esc(n)}">${esc(n)}</button>`).join("") +
      `<div style="padding:6px"><input class="input input-sm" placeholder="输入新名字后回车"></div>`;
    openPopover(anchor, html, (pop) => {
      pop.querySelectorAll("[data-sp]").forEach((b) => {
        b.addEventListener("click", () => {
          closePopover();
          send({ cmd: "update_segment", id: seg.id, speaker: b.dataset.sp });
        });
      });
      const inp = pop.querySelector("input");
      inp.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter") {
          ev.stopPropagation();
          if (ev.isComposing || ev.keyCode === 229) return;
          const v = inp.value.trim();
          if (!v) return;
          closePopover();
          send({ cmd: "update_segment", id: seg.id, speaker: v });
        }
      });
    });
  }

  function openCurrentSpeakerPopover(anchor) {
    const names = (S.state.speakers || []).slice();
    const cur = S.state.current_speaker;
    const html = `<div class="menu-label">选择当前发言人（新段落默认归属）</div>` +
      names.map((n) => `<button class="menu-item${n === cur ? " sel" : ""}" data-sp="${esc(n)}">${esc(n)}</button>`).join("") +
      `<div style="padding:6px"><input class="input input-sm" placeholder="新增发言人并设为当前，回车确认"></div>`;
    openPopover(anchor, html, (pop) => {
      pop.querySelectorAll("[data-sp]").forEach((b) => {
        b.addEventListener("click", () => {
          closePopover();
          send({ cmd: "set_speaker", speaker: b.dataset.sp });
        });
      });
      const inp = openPopoverInput(pop);
      inp.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter") {
          ev.stopPropagation();
          if (ev.isComposing || ev.keyCode === 229) return;
          const v = inp.value.trim();
          if (!v) return;
          closePopover();
          send({ cmd: "set_speaker", speaker: v });
        }
      });
    });
  }

  function openPopoverInput(pop) { return pop.querySelector("input"); }

  function openSourcePopover(anchor) {
    const cur = S.state.source_id;
    const groups = [
      ["麦克风", S.devices.filter((d) => d.kind === "mic")],
      ["系统声音内录", S.devices.filter((d) => d.kind === "loopback")],
      ["Oopz 成员", S.devices.filter((d) => d.kind === "oopz" || d.kind === "oopz_mix" || d.kind === "oopz_parallel")],
      ["示例音频", S.devices.filter((d) => d.kind === "demo")],
    ];
    let html = "";
    for (const [label, items] of groups) {
      if (!items.length) continue;
      html += `<div class="menu-label">${esc(label)}</div>`;
      for (const d of items) {
        html += `<button class="menu-item${d.id === cur ? " sel" : ""}" data-dev="${esc(d.id)}">${esc(d.name)}</button>`;
      }
    }
    html += `<button class="menu-item" data-refresh="1" style="color:var(--v4-text-secondary)">刷新设备列表</button>`;
    openPopover(anchor, html, (pop) => {
      pop.querySelectorAll("[data-dev]").forEach((b) => {
        b.addEventListener("click", () => {
          closePopover();
          selectSource(b.dataset.dev);
        });
      });
      pop.querySelector('[data-refresh="1"]').addEventListener("click", () => {
        closePopover();
        send({ cmd: "refresh_devices" });
      });
    });
  }

  function openHelpModal() {
    openModal(`
      <div class="modal-title">使用帮助与边界</div>
      <div class="modal-desc">本地离线识别，所有音频与文本都不离开这台电脑。</div>
      <div class="modal-body-text" style="font-size:13px;line-height:1.85">
        <div><b>快捷键</b>：<span class="kbd-inline">Ctrl+Enter</span> 开始/停止记录，<span class="kbd-inline">Ctrl+P</span> 暂停/继续；段落校对中 <span class="kbd-inline">Enter</span> 保存、<span class="kbd-inline">Shift+Enter</span> 换行、<span class="kbd-inline">Esc</span> 取消。</div>
        <div style="margin-top:6px"><b>三种录法</b>：围桌选麦克风；线上语音团选「系统声音内录」（录电脑扬声器播放的声音，无需外放）；接入 Oopz 后可选「Oopz·某人」只录该成员，身份由平台给出。</div>
        <div style="margin-top:6px"><b>声纹归属</b>：拿任意段落（包括载入的历史段落）点「注册声纹」给某人；开启声纹自动归属后，识别到相似度达标的段落会自动归给 TA 并显示相似度。</div>
        <div style="margin-top:6px"><b>隐私与防丢</b>：不保存任何录音文件；每次落段与编辑都立即写盘；程序启动时自动备份全部存档到 <code>sessions/_backups/</code>（滚动保留 10 份快照），任何代码都不会删除存档文件。</div>
        <div style="margin-top:6px;color:var(--v4-text-secondary)">已知取舍：多人同时抢话或连续不停的长独白识别会偏混；Oopz 使用非官方协议，平台更新后可能需要适配。</div>
      </div>
      <div class="modal-foot"><button class="btn primary" data-c="ok">知道了</button></div>
    `, (card) => {
      card.querySelector('[data-c="ok"]').addEventListener("click", closeModal);
    });
  }

  function openOopzCredModal() {
    openModal(`
      <div class="modal-title">Oopz 监听凭据</div>
      <div class="modal-desc">只保存到项目目录的 <code>oopz_credentials.json</code>（已加入 .gitignore），绝不上传。提取方法见 <code>docs/Oopz接入指南.md</code>。凭据包含私钥，请妥善保管。</div>
      <div style="display:grid;gap:8px">
        <label class="field-desc">person_uid（你的 Oopz UID）<input class="input" data-k="person_uid"></label>
        <label class="field-desc">jwt_token（登录态 signature）<input class="input" data-k="jwt_token"></label>
        <label class="field-desc">device_id（设备 ID）<input class="input" data-k="device_id"></label>
        <label class="field-desc">private_key（PEM 格式私钥或 base64）<textarea class="input" rows="4" data-k="private_key"></textarea></label>
        <label class="field-desc">agora_app_id（可选，默认已填）<input class="input" data-k="agora_app_id" value="358eebceadb94c2a9fd91ecd7b341602"></label>
      </div>
      <div class="modal-foot">
        <button class="btn" data-c="no">取消</button>
        <button class="btn primary" data-c="ok">保存到本机</button>
      </div>
    `, (card) => {
      card.querySelector('[data-c="no"]').addEventListener("click", closeModal);
      card.querySelector('[data-c="ok"]').addEventListener("click", () => {
        const creds = {};
        card.querySelectorAll("[data-k]").forEach((el) => { creds[el.dataset.k] = el.value; });
        closeModal();
        send({ cmd: "oopz_save_creds", creds });
        toast("已提交保存凭据；若字段有误页面会提示原因");
      });
    });
  }

  // ================================================================ 历史与导出
  function hasCurrentAudio() {
    const a = S.state && S.state.audio;
    return !!(a && a.available && (a.mix_url || (a.tracks || []).length));
  }

  function syncAudioButtonFlag() {
    const af = hasCurrentAudio() ? "1" : "0";
    if (S._audioBtnFlag !== af) {
      const prev = S._audioBtnFlag;
      S._audioBtnFlag = af;
      if (prev !== undefined) renderTurnsPreservingView();
    }
  }

  function renderSaveAudioUI() {
    const sw = $("swSaveAudio");
    if (sw && S.state) setSwitchUI(sw, S.state.save_audio_enabled !== false);
    renderExportAudioUI();
  }

  function renderExportAudioUI() {
    const sec = $("audioExportSection");
    if (!sec || !S.state) return;
    const a = S.state.audio;
    if (!a || !a.available) { sec.hidden = true; return; }
    sec.hidden = false;
    const player = $("audioExportPlayer");
    if (player && a.mix_url && player.dataset.curUrl !== a.mix_url) {
      player.dataset.curUrl = a.mix_url;
      player.src = a.mix_url;
    }
    const durEl = $("audioExportDur");
    if (durEl) durEl.textContent = a.duration_seconds ? `已录约 ${fmtClock(a.duration_seconds)}` : "原音已就绪";
    const box = $("audioExportActions");
    if (!box) return;
    const tracks = a.tracks || [];
    const sig = JSON.stringify([a.download_url, a.mix_url, tracks.map((t) => [t.download_url, t.label])]);
    if (box.dataset.sig === sig) return;
    box.dataset.sig = sig;
    let html = "";
    if (a.download_url) html += `<a class="btn btn-sm primary-ghost" href="${esc(a.download_url)}" download>下载全场 WAV</a>`;
    for (const t of tracks) {
      html += `<a class="btn btn-sm" href="${esc(t.download_url)}" download title="下载该成员的独立声轨">${esc(t.label)} 分轨</a>`;
    }
    box.innerHTML = html;
  }

  function historyAudioHtml(a) {
    const tracks = a.tracks || [];
    let links = "";
    if (a.download_url) links += `<a class="btn btn-sm" href="${esc(a.download_url)}" download>下载全场 WAV</a>`;
    for (const t of tracks) {
      links += `<a class="btn btn-sm" href="${esc(t.download_url)}" download>${esc(t.label)} 分轨</a>`;
    }
    return `<div class="hist-audio-wrap" data-audio-url="${esc(a.mix_url || "")}" hidden>` +
      `<div class="hist-audio-links">${links}</div></div>`;
  }

  function playSegmentAudio(seg) {
    if (!hasCurrentAudio()) return;
    const a = S.state.audio;
    let url = a.mix_url;
    let srcLabel = "全场原音";
    if (seg.lane_key && (a.tracks || []).length) {
      const t = a.tracks.find((x) => x.lane_key === seg.lane_key);
      if (t) { url = t.url; srcLabel = `${t.label} 独立声轨`; }
    }
    if (!url) return;
    const el = $("audioPlayEl");
    const bar = $("audioPlayBar");
    if (!el || !bar) return;
    const startAt = Math.max(0, Number(seg.t0 || 0) - 0.25);
    S._playEndAt = Math.max(startAt + 0.5, Number(seg.t1 || seg.t0 || 0) + 0.45);
    $("audioPlayTitle").textContent = seg.speaker ? `回听：${seg.speaker}` : "原声回听";
    $("audioPlaySub").textContent = `${fmtShort(seg.t0)} – ${fmtShort(seg.t1)} · ${srcLabel}`;
    bar.hidden = false;
    const seekPlay = () => {
      try { el.currentTime = startAt; } catch (_) {}
      const pr = el.play();
      if (pr && pr.catch) pr.catch(() => toast("点播放条上的播放键即可听到原声", "warn"));
    };
    if (el.dataset.curUrl !== url) {
      el.dataset.curUrl = url;
      el.src = url;
      el.addEventListener("loadedmetadata", seekPlay, { once: true });
      el.load();
    } else {
      seekPlay();
    }
  }

  // ================================================================ 离线精修重转
  function fmtShortMin(sec) {
    const s = Math.max(0, Math.floor(Number(sec || 0)));
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), ss = s % 60;
    const pad = (x) => String(x).padStart(2, "0");
    return h ? `${h}:${pad(m)}:${pad(ss)}` : `${pad(m)}:${pad(ss)}`;
  }

  function stopRefinePoll() {
    if (S._refinePollTimer) {
      clearInterval(S._refinePollTimer);
      S._refinePollTimer = null;
    }
  }

  function openRefineDrawer(file) {
    if (!file) return;
    closeModal();
    closeModelDrawer();
    closeDrawers();
    closePopover();
    S._refineTarget = file;
    S._refineLastRenderedText = "";
    stopRefinePoll();
    const item = (S.sessions || []).find((x) => x.file === file);
    const label = item && item.title ? `${item.title}（${file}）` : file;
    $("refineTargetDesc").textContent = `目标场次：${label}`;
    $("refineHotwords").value = "";
    $("refineProgWrap").hidden = true;
    $("refineResultWrap").hidden = true;
    $("refineResultList").innerHTML = "";
    $("refineResultMeta").textContent = "";
    setRefineRunningUI(false);
    S.refineDrawerOpen = true;
    $("refineDrawerBackdrop").hidden = false;
    $("refineDrawer").hidden = false;
    $("refineDrawerBody").scrollTop = 0;
    lakeUiStateChanged();
    refreshRefineInitial(file);
  }

  function closeRefineDrawer() {
    if (!S.refineDrawerOpen) return;
    S.refineDrawerOpen = false;
    $("refineDrawerBackdrop").hidden = true;
    $("refineDrawer").hidden = true;
    lakeUiStateChanged();
  }

  async function refreshRefineInitial(file) {
    try {
      const [envResp, stResp] = await Promise.all([
        fetch("/api/retranscribe/env").then((r) => r.json()),
        fetch(`/api/retranscribe/status?file=${encodeURIComponent(file)}`).then((r) => r.json()),
      ]);
      if (S._refineTarget !== file) return;
      const envBar = $("refineEnvBar");
      if (!envBar) return;
      envBar.classList.add("ok");
      if (envResp.active_model_id) S.refineModelId = envResp.active_model_id;
      if (Array.isArray(envResp.refine_models)) S.refineModels = envResp.refine_models;
      const activeId = S.refineModelId || "qwen3_asr_1.7b";
      const rm = (S.refineModels || []).find((x) => x.id === activeId) || { name: "Qwen3-ASR-1.7B 离线精修", ready: envResp.model_ready };
      const modelOk = rm.ready !== undefined ? !!rm.ready : !!envResp.model_ready;
      const envNote = envResp.gpu_env_ready ? "GPU 加速环境就绪（CUDA）" : "内置环境 CPU 模式（无需额外配置即可精修）";
      let envHtml;
      if (modelOk) {
        envHtml = `<span>当前精修模型：<b>${esc(rm.name)}</b>（已就绪） · ${esc(envNote)}</span>` +
          `<button class="btn btn-sm" id="btnRefineManageModel" type="button">模型管理</button>`;
      } else {
        envHtml = `<span>当前精修模型：<b>${esc(rm.name)}</b> 尚未下载完整（需约 ${esc(rm.size_label || "2.5 GB")}）</span>` +
          `<button class="btn btn-sm primary" id="btnRefineManageModel" type="button">前往模型面板下载</button>`;
      }
      envBar.innerHTML = envHtml;
      const manageBtn = $("btnRefineManageModel");
      if (manageBtn) {
        manageBtn.addEventListener("click", () => {
          closeRefineDrawer();
          openModelDrawer("refine", "refine:" + activeId);
          if (!modelOk) toast("点击精修模型卡片上的下载图标即可下载，进度实时显示在卡片中");
        });
      }
      const provSel = $("refineProvider");
      if (provSel) {
        const cudaOpt = provSel.querySelector('option[value="cuda"]');
        if (envResp.gpu_env_ready) {
          if (cudaOpt) { cudaOpt.disabled = false; cudaOpt.textContent = "GPU（CUDA 加速，推荐）"; }
          if (provSel.dataset.gpuAvail !== "1") { provSel.value = "cuda"; provSel.dataset.gpuAvail = "1"; }
        } else {
          if (cudaOpt) { cudaOpt.disabled = true; cudaOpt.textContent = "GPU（配置 .venv-gpu 后可用）"; }
          provSel.value = "cpu";
          provSel.dataset.gpuAvail = "0";
        }
      }
      const hwInput = $("refineHotwords");
      if (hwInput && !hwInput.value && Array.isArray(stResp.suggestions) && stResp.suggestions.length) {
        hwInput.value = stResp.suggestions.join(", ");
      }
      const task = stResp.task || {};
      if (task.status === "running") {
        S._refineRunningFile = file;
        setRefineRunningUI(true);
        updateRefineProgressUI(task);
        startRefinePoll();
      } else {
        setRefineRunningUI(false);
        if (task.status === "error" || task.status === "cancelled") {
          $("refineProgWrap").hidden = false;
          $("refineProgText").textContent = task.message || "";
        }
        loadRefineResultIfAny(file);
      }
    } catch (e) {
      const envBar = $("refineEnvBar");
      if (envBar) envBar.textContent = "环境状态查询失败：" + e;
    }
  }

  function setRefineRunningUI(running) {
    const st = $("btnRefineStart"), ca = $("btnRefineCancel"), pr = $("refineProvider");
    if (st) { st.disabled = running; st.textContent = running ? "精修进行中..." : "开始精修重转"; }
    if (ca) ca.hidden = !running;
    if (pr) pr.disabled = running;
  }

  function updateRefineProgressUI(task) {
    const wrap = $("refineProgWrap"), fill = $("refineBarFill"), txt = $("refineProgText");
    if (!wrap || !fill || !txt) return;
    wrap.hidden = false;
    const pct = Math.max(0, Math.min(100, Math.round(Number(task.progress || 0) * 100)));
    fill.style.width = pct + "%";
    const segInfo = task.total_segments ? `（${task.done_segments || 0}/${task.total_segments} 句）` : "";
    txt.textContent = `${task.message || "处理中..."} ${segInfo} ${pct}%`;
  }

  async function startRefineJob() {
    const file = S._refineTarget;
    if (!file) return;
    const hotwords = $("refineHotwords") ? $("refineHotwords").value : "";
    const provider = $("refineProvider") ? $("refineProvider").value : "cuda";
    try {
      const resp = await fetch("/api/retranscribe/start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ file, hotwords, provider }),
      });
      const data = await resp.json();
      if (!resp.ok || data.error) {
        toast(data.error || "启动精修失败", "error");
        return;
      }
      S._refineRunningFile = file;
      setRefineRunningUI(true);
      updateRefineProgressUI(data.task || { progress: 0, message: "正在启动..." });
      startRefinePoll();
    } catch (e) {
      toast("启动请求失败：" + e, "error");
    }
  }

  async function cancelRefineJob() {
    if (!S._refineTarget) return;
    try {
      await fetch("/api/retranscribe/cancel", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ file: S._refineTarget }),
      });
    } catch (_) {}
  }

  function startRefinePoll() {
    stopRefinePoll();
    S._refinePollTimer = setInterval(async () => {
      const runningFile = S._refineRunningFile || S._refineTarget;
      if (!runningFile) { stopRefinePoll(); return; }
      const file = runningFile;
      try {
        const r = await fetch(`/api/retranscribe/status?file=${encodeURIComponent(file)}`);
        const data = await r.json();
        const t = data.task || {};
        const modalStillHere = S.refineDrawerOpen && S._refineTarget === file && $("refineProgWrap");
        if (t.status === "running") {
          if (modalStillHere) { setRefineRunningUI(true); updateRefineProgressUI(t); }
          return;
        }
        stopRefinePoll();
        if (S._refineRunningFile === file) S._refineRunningFile = null;
        if (modalStillHere) setRefineRunningUI(false);
        if (t.status === "done") {
          toast(`离线精修完成：${t.segment_count || ""} 段（可在历史记录点「精修」查看）`);
          if (modalStillHere) {
            updateRefineProgressUI({ progress: 1, message: t.message || "精修完成" });
            loadRefineResultIfAny(file);
          }
        } else if (t.status === "error") {
          toast(t.message || "离线精修失败", "error");
          if (modalStillHere) {
            $("refineProgWrap").hidden = false;
            $("refineProgText").textContent = t.message || "精修失败";
          }
        } else if (modalStillHere && t.status === "cancelled") {
          $("refineProgWrap").hidden = false;
          $("refineProgText").textContent = t.message || "已取消";
        }
      } catch (_) {}
    }, 1000);
  }

  async function loadRefineResultIfAny(file) {
    try {
      const r = await fetch(`/api/retranscribe/result?file=${encodeURIComponent(file)}`);
      if (r.status === 204 || !r.ok) return;
      const doc = await r.json();
      if (S._refineTarget !== file || !S.refineDrawerOpen || !$("refineResultWrap")) return;
      const segs = doc.segments || [];
      $("refineResultWrap").hidden = false;
      const prov = (doc.provider_used || "cuda").toUpperCase();
      let meta = `共 ${segs.length} 段 · 耗时约 ${Math.round(doc.elapsed_seconds || 0)}s · 设备 ${prov} · ${doc.generated_at || ""}`;
      if (doc.fallback_reason) meta += " · 已自动回退 CPU";
      $("refineResultMeta").textContent = meta;
      $("btnRefineDownloadMd").href = `/api/retranscribe/markdown?file=${encodeURIComponent(file)}`;
      S._refineLastRenderedText = segs.map((x) => `[${fmtShortMin(x.t0)}] ${x.speaker || "未标注"}：${x.text}`).join("\n");
      $("refineResultList").innerHTML = segs.map((s) => `
        <div class="refine-seg-row">
          <div class="refine-seg-head"><span class="refine-seg-time">${fmtShortMin(s.t0)}</span><b>${esc(s.speaker || "未标注")}</b></div>
          <div class="refine-seg-text">${esc(s.text)}</div>
        </div>
      `).join("");
    } catch (_) {}
  }

  function copyRefineText() {
    const txt = S._refineLastRenderedText || "";
    if (!txt) { toast("暂无精修文本可复制", "warn"); return; }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(txt).then(() => toast("已复制精修全文")).catch(() => toast("复制失败，请用下载 Markdown", "error"));
    } else {
      toast("当前环境不支持一键复制，请用下载 Markdown", "warn");
    }
  }

  function renderHistory() {
    const grid = $("historyGrid");
    if (!grid) return;
    grid.innerHTML = "";
    if (!S.sessions.length) {
      grid.innerHTML = `<div style="grid-column:1/-1;padding:56px 0;text-align:center;color:var(--text-secondary);font-size:13px">还没有历史记录，开始一次记录后会自动出现在这里。</div>`;
      return;
    }
    for (const item of S.sessions) {
      const card = document.createElement("div");
      card.className = "hist-card";
      card.innerHTML = `
        <div class="hist-head"><div class="hist-title">${esc(item.title)}</div></div>
        <div class="hist-meta">
          <span>${esc(item.updated_at || item.date)}</span>
          <span>时长 ${fmtClock(item.duration_seconds)}</span>
          <span>${item.segments} 段</span>
          <span>骰点 ${item.dice || 0}</span>
          <span>SAN ${item.san || 0}</span>
        </div>
        <div class="hist-preview">${esc(item.preview || "")}</div>
        <div class="hist-actions">
          <button class="btn btn-sm primary-ghost" data-h="open">打开继续</button>
          <button class="btn btn-sm" data-h="md">MD</button>
          <button class="btn btn-sm" data-h="txt">TXT</button>
          <button class="btn btn-sm" data-h="json">JSON</button>
          ${(item.audio && item.audio.available) ? `<button class="btn btn-sm" data-h="audio">原声</button><button class="btn btn-sm" data-h="refine" title="用离线大模型重新转写本场原录音">精修</button>` : ""}
        </div>
        ${(item.audio && item.audio.available) ? historyAudioHtml(item.audio) : ""}
      `;
      card.querySelector('[data-h="open"]').addEventListener("click", () => {
        if (send({ cmd: "load_session", file: item.file })) setView("live");
      });
      card.querySelector('[data-h="md"]').addEventListener("click", () => downloadExport("md", item.file));
      card.querySelector('[data-h="txt"]').addEventListener("click", () => downloadExport("txt", item.file));
      card.querySelector('[data-h="json"]').addEventListener("click", () => downloadExport("json", item.file));
      const hRefineBtn = card.querySelector('[data-h="refine"]');
      if (hRefineBtn) hRefineBtn.addEventListener("click", () => openRefineDrawer(item.file));
      const hAudioBtn = card.querySelector('[data-h="audio"]');
      if (hAudioBtn) {
        hAudioBtn.addEventListener("click", () => {
          const w = card.querySelector(".hist-audio-wrap");
          if (!w) return;
          w.hidden = !w.hidden;
          const oldAu = w.querySelector("audio");
          if (oldAu) { oldAu.pause(); oldAu.remove(); }
          if (!w.hidden && w.dataset.audioUrl) {
            const au = document.createElement("audio");
            au.controls = true;
            au.preload = "metadata";
            au.src = w.dataset.audioUrl;
            w.insertBefore(au, w.firstChild);
            au.play().catch(() => {});
          }
        });
      }
      grid.appendChild(card);
    }
  }

  function downloadExport(fmt, file) {
    const url = file
      ? `/api/sessions/${encodeURIComponent(file)}/export/${fmt}`
      : `/api/export/${fmt}`;
    const a = document.createElement("a");
    a.href = url;
    a.rel = "noopener";
    document.body.appendChild(a);
    a.click();
    a.remove();
    toast(`已开始导出 ${fmt.toUpperCase()} 文件`);
  }

  // ================================================================ 动作
  function primaryAction() {
    if (!S.state) return;
    const st = S.state.status;
    if (st === "starting" || st === "stopping") return;
    if (st === "idle") {
      const dev = $("selSource").value || S.state.source_id || "";
      send({ cmd: "start", device: dev || undefined });
    } else if (st === "recording" || st === "paused") {
      send({ cmd: "stop" });
    }
  }

  function pauseResumeAction() {
    if (!S.state) return;
    if (S.state.status === "recording") send({ cmd: "pause" });
    else if (S.state.status === "paused") send({ cmd: "resume" });
  }

  function runDemo(deviceId, speed) {
    if (!S.model || !S.model.ready) {
      toast("语音模型尚未就绪，请先在右侧「运行」页下载模型", "warn");
      openRightTab("run");
      return;
    }
    if (S.state && ["recording", "paused", "stopping"].includes(S.state.status)) {
      toast("正在录音中，请先停止当前记录再试跑示例", "warn");
      return;
    }
    setView("live");
    // 示例放到独立的一场里，当前草稿已自动落盘不会丢
    if (S.segments.length > 0 || S.state.file) send({ cmd: "new_session" });
    send({ cmd: "start", device: deviceId, speed });
  }

  function newSessionFlow() {
    if (S.state && ["recording", "paused", "stopping"].includes(S.state.status)) {
      toast("正在记录中，请先停止当前记录再新建", "warn");
      return;
    }
    setView("live");
    send({ cmd: "new_session" });
    toast("已新建一场记录，之前的文件已保存在历史记录中");
  }

  // ================================================================ 事件绑定
  function bindUi() {
    document.querySelectorAll("[data-nav]").forEach((b) => {
      b.addEventListener("click", () => setView(b.dataset.nav));
    });
    document.querySelectorAll("[data-export]").forEach((b) => {
      b.addEventListener("click", () => downloadExport(b.dataset.export));
    });
    document.querySelectorAll("[data-panel-tab]").forEach((b) => {
      b.addEventListener("click", () => {
        const t = b.dataset.panelTab;
        if (t === "record") openRightTab("run");
        else if (t === "speaker") { setRightTab("annot", "sectionSpeakers"); toggleRightPanel(true); }
        else if (t === "vp") { setRightTab("annot", "sectionVp"); toggleRightPanel(true); }
        if (window.innerWidth <= 880) closeDrawers();
      });
    });
    document.querySelectorAll(".seg-btn[data-tab]").forEach((b) => {
      b.addEventListener("click", () => setRightTab(b.dataset.tab));
    });
    document.querySelectorAll("[data-run-demo]").forEach((b) => {
      b.addEventListener("click", () => runDemo(b.dataset.runDemo, parseFloat(b.dataset.speed || "1")));
    });

    $("btnTheme").addEventListener("click", cycleTheme);
    $("btnHelp").addEventListener("click", openHelpModal);
    $("btnNewSession").addEventListener("click", newSessionFlow);
    $("btnRefreshPage").addEventListener("click", () => location.reload());
    $("btnReloadHistory").addEventListener("click", () => {
      fetch("/api/sessions").then((r) => r.json()).then((d) => {
        S.sessions = d.sessions || [];
        $("navHistoryCount").textContent = String(S.sessions.length);
        renderHistory();
        toast("历史列表已刷新");
      }).catch(() => toast("刷新历史失败", "err"));
    });

    $("btnCollapseLeft").addEventListener("click", toggleLeftSidebar);
    $("btnExpandLeftTop").addEventListener("click", toggleLeftSidebar);
    $("btnMobileMenu").addEventListener("click", toggleLeftSidebar);
    $("btnToggleRight").addEventListener("click", () => toggleRightPanel());
    $("btnCloseRight").addEventListener("click", () => toggleRightPanel(false));

    $("topTitle").addEventListener("change", (e) => send({ cmd: "set_title", title: e.target.value }));
    $("topTitle").addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        ev.stopPropagation();
        if (!ev.isComposing && ev.keyCode !== 229) ev.target.blur();
      }
    });

    $("btnMainRun").addEventListener("click", primaryAction);
    $("btnMicCircle").addEventListener("click", () => {
      if (!S.state) return;
      if (S.state.status === "recording" || S.state.status === "paused") pauseResumeAction();
      else primaryAction();
    });
    $("btnPanelDemo").addEventListener("click", () => runDemo("demo:trpg", 1));
    $("btnResetPrefs").addEventListener("click", () => {
      setPref("fontSize", 15.5);
      setPref("showPartial", true);
      setPref("autoScroll", true);
      setPref("idleLakeAnim", true);
      renderPrefsControls();
      renderPartial();
      lakePrefsChanged();
      toast("已恢复默认显示偏好（字号 15.5 · 实时字幕开 · 自动跟随开 · 冰湖动画开）");
    });

    $("btnZeroDemo").addEventListener("click", () => runDemo("demo:trpg", 1));
    $("btnZeroMic").addEventListener("click", () => primaryAction());

    $("sourcePill").addEventListener("click", (ev) => {
      if (S.state && S.state.source_locked) return;
      openSourcePopover(ev.currentTarget);
    });
    $("speakerPill").addEventListener("click", (ev) => openCurrentSpeakerPopover(ev.currentTarget));
    $("selSource").addEventListener("change", (ev) => selectSource(ev.target.value));

    $("swTags").addEventListener("click", () => {
      const next = S.state.tags_enabled === false;
      send({ cmd: "set_tags_enabled", on: next });
    });
    $("swSaveAudio").addEventListener("click", () => {
      if (!S.state) return;
      const next = S.state.save_audio_enabled === false;
      if (send({ cmd: "set_save_audio", on: next })) {
        toast(next ? "已开启原录音保存" : "已关闭原录音保存（已保存的录音和文字保留）");
      }
    });
    $("btnCloseRefineDrawer").addEventListener("click", closeRefineDrawer);
    $("btnRefineDrawerClose").addEventListener("click", closeRefineDrawer);
    $("refineDrawerBackdrop").addEventListener("click", closeRefineDrawer);
    $("btnRefineStart").addEventListener("click", startRefineJob);
    $("btnRefineCancel").addEventListener("click", cancelRefineJob);
    $("btnRefineCopy").addEventListener("click", copyRefineText);
    $("refineHotwords").addEventListener("keydown", (ev) => { if (ev.key !== "Escape") ev.stopPropagation(); });
    const btnOpenRefineCur = $("btnOpenRefineCurrent");
    if (btnOpenRefineCur) {
      btnOpenRefineCur.addEventListener("click", () => {
        const f = S.state && S.state.file;
        if (!f) { toast("当前还没有可精修的录音存档", "warn"); return; }
        openRefineDrawer(f);
      });
    }
    $("btnAudioPlayClose").addEventListener("click", () => {
      const el = $("audioPlayEl");
      if (el) el.pause();
      S._playEndAt = 0;
      $("audioPlayBar").hidden = true;
    });
    $("audioPlayEl").addEventListener("timeupdate", () => {
      const el = $("audioPlayEl");
      if (S._playEndAt && el.currentTime >= S._playEndAt) {
        el.pause();
        S._playEndAt = 0;
      }
    });
    $("audioPlayEl").addEventListener("seeking", () => { S._playEndAt = 0; });
    $("swPartial").addEventListener("click", () => {
      setPref("showPartial", !pref("showPartial", true));
      renderPrefsControls();
      renderPartial();
    });
    $("swAutoScroll").addEventListener("click", () => {
      setPref("autoScroll", !pref("autoScroll", true));
      renderPrefsControls();
    });
    $("swIdleLake").addEventListener("click", () => {
      setPref("idleLakeAnim", !pref("idleLakeAnim", true));
      renderPrefsControls();
      lakePrefsChanged();
      toast(pref("idleLakeAnim", true) ? "已开启闲置冰湖小动画（输入框空闲约 6 秒后结冰）" : "已关闭闲置冰湖小动画");
    });
    const fsChange = (v) => {
      const fs = Math.max(13, Math.min(20, Number(v) || 15.5));
      setPref("fontSize", fs);
      $("numFontSize").value = String(fs);
      $("rangeFontSize").value = String(fs);
      applyFontSize();
    };
    $("numFontSize").addEventListener("change", (e) => fsChange(e.target.value));
    $("rangeFontSize").addEventListener("input", (e) => fsChange(e.target.value));

    const addSpeakerFromInput = () => {
      const name = $("newSpeakerInput").value.trim();
      if (!name) return;
      $("newSpeakerInput").value = "";
      send({ cmd: "set_speaker", speaker: name });
    };
    $("btnAddSpeaker").addEventListener("click", addSpeakerFromInput);
    $("newSpeakerInput").addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" && !ev.isComposing) addSpeakerFromInput();
    });

    $("swVpAuto").addEventListener("click", () => {
      const cur = S.state.voiceprints ? S.state.voiceprints.auto !== false : true;
      send({ cmd: "vp_set_auto", on: !cur });
    });
    $("btnSpkModeManual").addEventListener("click", () => send({ cmd: "vp_set_auto", on: false }));
    $("btnSpkModeVp").addEventListener("click", () => {
      if (!(S.state.voiceprints && S.state.voiceprints.available)) {
        toast("声纹模型未就绪，请先在「标注」页下载声纹模型", "warn");
      }
      send({ cmd: "vp_set_auto", on: true });
    });
    $("swCompanionMic").addEventListener("click", () => {
      if ($("swCompanionMic").disabled) return;
      const next = !(S.state && S.state.companion_mic_enabled);
      send({ cmd: "set_companion_mic", on: next });
    });
    $("selCompanionMic").addEventListener("change", (ev) => {
      send({ cmd: "set_companion_mic", on: true, device: ev.target.value });
    });
    $("swParallelMic").addEventListener("click", () => {
      const sw = $("swParallelMic");
      if (sw.disabled) return;
      send({ cmd: "set_parallel_mic", on: sw.getAttribute("aria-checked") !== "true" });
    });
    $("inputParallelMicName").addEventListener("change", (ev) => {
      send({ cmd: "set_parallel_mic", on: !!(S.state && S.state.parallel_mic_enabled), name: ev.target.value });
    });
    $("inputParallelMicName").addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" && !ev.isComposing && ev.keyCode !== 229) {
        ev.preventDefault();
        ev.stopPropagation();
        ev.target.blur();
      }
    });
    $("vpLiveSource").addEventListener("change", (ev) => {
      S.vpLiveSourcePick = ev.target.value;
    });
    $("btnOopzVpCancel").addEventListener("click", () => send({ cmd: "vp_live_cancel" }));
    $("btnStartVpLive").addEventListener("click", () => {
      if (S.vpLiveJob) {
        send({ cmd: "vp_live_cancel" });
        return;
      }
      startVpLiveJob($("vpLiveName").value, $("vpLiveSource").value);
    });
    $("rangeVpThreshold").addEventListener("input", (ev) => { $("vpThresholdBadge").textContent = Number(ev.target.value).toFixed(2); });
    $("rangeVpThreshold").addEventListener("change", (ev) => send({ cmd: "vp_set_threshold", value: Number(ev.target.value) }));
    $("btnDownloadVp").addEventListener("click", () => send({ cmd: "download_models", kind: "vp" }));

    $("oopzHead").addEventListener("click", () => {
      const body = $("oopzBody");
      body.hidden = !body.hidden;
      $("oopzHead").setAttribute("aria-expanded", body.hidden ? "false" : "true");
      const chev = $("oopzHead").querySelector(".icon");
      if (chev) chev.style.transform = body.hidden ? "" : "rotate(180deg)";
    });
    $("btnOopzConnect").addEventListener("click", () => {
      const area = $("oopzArea").value.trim();
      const ch = $("oopzChannel").value.trim();
      setPref("oopzArea", area);
      setPref("oopzChannel", ch);
      send({ cmd: "oopz_connect", area, channel: ch });
    });
    $("btnOopzDisconnect").addEventListener("click", () => send({ cmd: "oopz_disconnect" }));
    $("btnOopzCreds").addEventListener("click", openOopzCredModal);

    $("engineCard").addEventListener("click", openModelDrawer);
    $("btnCloseModelDrawer").addEventListener("click", closeModelDrawer);
    $("modelDrawerBackdrop").addEventListener("click", closeModelDrawer);
    $("modelSearchInput").addEventListener("input", (ev) => {
      S.modelSearch = ev.target.value || "";
      $("btnModelSearchClear").hidden = !S.modelSearch;
      renderModelCards();
    });
    $("modelSearchInput").addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") {
        ev.preventDefault();
        ev.stopPropagation();
        if (S.modelSearch) {
          S.modelSearch = "";
          $("modelSearchInput").value = "";
          renderModelCards();
        } else {
          closeModelDrawer();
        }
      } else if (ev.key === "Enter") {
        ev.preventDefault();
        ev.stopPropagation();
      }
    });
    $("btnModelSearchClear").addEventListener("click", () => {
      S.modelSearch = "";
      $("modelSearchInput").value = "";
      renderModelCards();
      $("modelSearchInput").focus();
    });
    document.querySelectorAll("#modelFilterChips .md-chip[data-mcat]").forEach((b) => {
      b.addEventListener("click", () => {
        S.modelCat = b.dataset.mcat || "all";
        renderModelCards();
      });
    });
    $("btnModelStarredFilter").addEventListener("click", () => {
      S.modelStarredOnly = !S.modelStarredOnly;
      renderModelCards();
    });
    $("btnModelClearFilters").addEventListener("click", () => {
      S.modelSearch = "";
      S.modelCat = "all";
      S.modelStarredOnly = false;
      $("modelSearchInput").value = "";
      renderModelCards();
    });
    $("modelCardsList").addEventListener("click", handleModelDrawerClick);
    $("modelCardsList").addEventListener("keydown", (ev) => {
      const card = ev.target.classList && ev.target.classList.contains("m-card") ? ev.target : null;
      if (card && (ev.key === "Enter" || ev.key === " ") && ev.target === card) {
        ev.preventDefault();
        ev.stopPropagation();
        selectModelCard(card.dataset.mid);
      }
    });
    $("modalOverlay").addEventListener("click", (ev) => {
      if (ev.target === $("modalOverlay")) closeModal();
    });

    // 快捷键
    window.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") {
        if (S.modelDrawerOpen) closeModelDrawer();
        if (S.refineDrawerOpen) closeRefineDrawer();
        if (S.modalIsOpen) closeModal();
        if (S.popoverIsOpen) closePopover();
        closeDrawers();
        return;
      }
      if (S.modalIsOpen || S.modelDrawerOpen || S.refineDrawerOpen || S.editingId !== null) return;
      if (ev.ctrlKey && ev.key === "Enter") {
        ev.preventDefault();
        primaryAction();
      } else if (ev.ctrlKey && (ev.key === "p" || ev.key === "P")) {
        ev.preventDefault();
        pauseResumeAction();
      }
    });

    window.addEventListener("resize", closePopover);

    const jumpBtn = $("jumpLatest");
    if (jumpBtn) {
      jumpBtn.addEventListener("click", () => {
        const sc = $("chatScroll");
        sc.scrollTo({ top: sc.scrollHeight, behavior: "smooth" });
        jumpBtn.hidden = true;
      });
      $("chatScroll").addEventListener("scroll", () => {
        const sc = $("chatScroll");
        const dist = sc.scrollHeight - sc.scrollTop - sc.clientHeight;
        jumpBtn.hidden = !(S.segments.length > 0 && dist > 180);
      }, { passive: true });
    }
  }

  // 每 500ms 平滑更新顶栏计时器
  setInterval(() => {
    if (S.state && S.state.status === "recording") {
      $("statDuration").textContent = fmtClock(liveDuration());
      $("statsText").textContent = `${fmtClock(liveDuration())} · ${S.segments.length} 段 · ${S._lastChars || 0} 字`;
    }
  }, 500);

  // ================================================================ 输入框闲置冰湖小动画（Google AI Studio Frozen Lake 彩蛋）
  // 节奏参数与触发规则按官方 ms-frozen-lake-overlay 源码（gstatic Closure 分片 ZgM5id 中 sJe / ULe / lMe / VLe / step）原样对齐：
  // - config：Okb=6000ms 首次空闲、xBd=6000ms 完成一轮后的空闲、ylc=5500ms 冻结、lOd=800ms 解冻；
  // - 预热 Bb：提前 1000ms（即空闲 b-1000ms）预热引擎；输入非空重试 Math.max(Okb,1000)ms；
  // - 视觉插值 cJe：霜层强度 smoothstep(0.42,0.96,gE)*(1-NU(min(oD/0.22,1)))，小人渐入 smoothstep(0.6,1,gE)；
  //   背景滤镜 blur(qga*1.25) saturate(IEc)（qga 最大 1.4px，IEc 最大 0.78，悬停 dim 归零）；
  // - 悬停：pointerenter/pointermove（非 touch）把动画 dim 到冰面 0.22 / 小人 0（NS 上升 180ms、下降 220ms），移出恢复；
  // - 修改键 JLe={Alt,CapsLock,Control,Meta,Shift,Tab} 只重置待机计时；其它键、框内点击、input/paste/drop/dragenter/compositionstart 唤醒；
  //   框外点击/wheel/touchstart/250ms 节流 pointermove 仅重置待机计时，普通 focusin 不唤醒；
  // - 场景 step：仅 gE>=0.99 && oD<=0 推进；开场间隔 0.7s，场间空场 U(1.2,2.2)s，zJe 洗牌队列 4 场景不重复上一场；
  // - 隐藏按钮 vPa：写入 sessionStorage["ais_frozen_lake_dismissed"]="true" 后本会话不再自动出现。
  const LAKE_CONFIG = {
    Okb: 6000,
    xBd: 6000,
    ylc: 5500,
    lOd: 800,
    prewarmLeadMs: 1000,
    hoverUpMs: 180,
    hoverDownMs: 220,
    frameDeltaFallbackMs: 1000 / 60,
    firstSceneDelaySec: 0.7,
    sceneGapMinSec: 1.2,
    sceneGapMaxSec: 2.2,
    defaultSeed: 20261215,
  };
  // 官方 _.DKe=[PJe,BKe,vKe,zKe] 自动洗牌队列（雪堡 Xjc=true 不进入普通闲置洗牌）
  const LAKE_IDLE_SCENE_SPECS = [
    { id: "ice-fishing", scene: 2, durationSec: 34 },
    { id: "kite-flying", scene: 3, durationSec: 27 },
    { id: "ice-hockey", scene: 1, durationSec: 28 },
    { id: "ice-skating", scene: 0, durationSec: 26.5 },
  ];
  const LAKE_FORCED_SCENE_SPEC = { id: "snow-maze-build", scene: 4, durationSec: 22 };
  const LAKE_TOP_PEEK = 56;  // 官方 CSS .ice-actor-canvas top:-56px; height:calc(100% + 56px)
  const LAKE_MOD_KEYS = new Set(["Alt", "CapsLock", "Control", "Meta", "Shift", "Tab"]); // 官方 JLe

  const lake = {
    phase: "waiting",  // 官方 Ub(): waiting / freezing / frozen / thawing
    freeze: 0,         // 官方 gE（0..1）
    thaw: 0,           // 官方 oD（0..1）
    dim: 0,            // 官方 NS（0..1 悬停 dim 插值）
    freezeMs: 0, thawMs: 0,
    pointerIn: false,  // 官方 HAa
    hoverHold: false,  // 官方 Pa
    hasCycled: false,  // 官方 qb
    thawOrigin: null,  // 官方 Cma（点击点径向解冻中心）
    lastEditable: null,
    isDismissed: false,
    inViewport: true,
    timer: null, prewarmTimer: null, raf: null, lastFrameTs: null,
    overrideIdleMs: null, // 测试用 setDelay 覆盖；平时为 null 走官方 Okb/xBd
    snowClock: 0,
    rngState: LAKE_CONFIG.defaultSeed,
    tl: { ma: false, active: null, gap: 0.7, queue: [], lastId: null }, // 官方内部时间轴 J
    w: 0, h: 0, cw: 0, ch: 0, oy: LAKE_TOP_PEEK, dpr: 1,
    branches: [], snow: [],
  };

  function clamp01(v) { return v < 0 ? 0 : v > 1 ? 1 : v; }
  function smoothstep(v) { const x = clamp01(v); return x * x * (3 - 2 * x); }
  function lakeMu(a, b, x) { return smoothstep((x - a) / (b - a)); } // 官方 _.MU
  function lakeLerp(a, b, t) { return a + (b - a) * t; }             // 官方 _.KU
  function lakeReducedMotion() {
    return !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
  }

  function isDarkUi() {
    const cl = document.documentElement.classList;
    if (cl.contains("dark-theme")) return true;
    if (cl.contains("light-theme")) return false;
    return !!(window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
  }

  function lakePalette(dark) {
    return {
      skin: dark ? "#f4caa8" : "#f6cfa9",
      pants: dark ? "#182c3d" : "#2b3f50",
      dark,
      snow: dark ? "rgba(234,247,255,0.92)" : "rgba(255,255,255,0.94)",
      snowEdge: dark ? "rgba(132,186,228,0.55)" : "rgba(148,198,232,0.6)",
      iceTrail: dark ? "rgba(200,235,255,0.28)" : "rgba(255,255,255,0.55)",
      hole: dark ? "#0e2f4b" : "#2d6f9e",
      coats: dark ? ["#ff8275", "#6cb8ff", "#ffd166", "#5ed69e", "#c29bff"] : ["#df5549", "#3a82d4", "#eca533", "#3ba26b", "#8760d4"],
      pines: dark ? "#3c907d" : "#3a8570",
      stick: "#5a3e28", puck: "#1c2833",
    };
  }

  // 官方 HU 随机数（mulberry32 同构），供 zJe 洗牌与场间随机间隔
  function lakeRand() {
    let b = lake.rngState = (lake.rngState + 1831565813) >>> 0;
    let c = Math.imul(b ^ (b >>> 15), 1 | b);
    c ^= c + Math.imul(c ^ (c >>> 7), 61 | c);
    return ((c ^ (c >>> 14)) >>> 0) / 4294967296;
  }

  function lakeIdleDelayMs() {
    if (lake.overrideIdleMs !== null) return lake.overrideIdleMs;
    return lake.hasCycled ? LAKE_CONFIG.xBd : LAKE_CONFIG.Okb;
  }

  // 官方 ia() + a1() + !Zia()：开关启用、未 session 隐藏、待机未录音、无弹窗/抽屉/行内编辑、输入框可见且在视口
  function lakeGateOpen() {
    if (!pref("idleLakeAnim", true) || lake.isDismissed) return false;
    if (!S.state || S.state.status !== "idle") return false;
    if (S.modalIsOpen || S.modelDrawerOpen || S.refineDrawerOpen || S.editingId !== null) return false;
    const box = $("promptBox");
    if (!box || !box.getClientRects().length || box.clientWidth <= 0 || box.clientHeight <= 0) return false;
    if (document.hidden || !lake.inViewport) return false;
    return true;
  }

  // 官方 iMe：输入框内文本为空才允许起冰（我们工作台对应 partial 语音文本与可编辑元素）
  function lakeInputIsEmpty() {
    const box = $("promptBox");
    if (!box) return true;
    if (S.partial && String(S.partial.text || "").trim() !== "") return false;
    const tas = box.getElementsByTagName("textarea");
    for (let i = 0; i < tas.length; i++) if (String(tas[i].value || "").trim() !== "") return false;
    const eds = box.querySelectorAll('[contenteditable]:not([contenteditable="false"]), [role="textbox"]');
    for (let i = 0; i < eds.length; i++) if (String(eds[i].innerText || eds[i].textContent || "").trim() !== "") return false;
    return true;
  }

  function lakeQeEditable(el) {
    return !!(el && (el.tagName === "TEXTAREA" || el.tagName === "INPUT" || el.isContentEditable || el.getAttribute && el.getAttribute("role") === "textbox"));
  }

  function lakeClearTimers() {
    if (lake.timer) { clearTimeout(lake.timer); lake.timer = null; }
    if (lake.prewarmTimer) { clearTimeout(lake.prewarmTimer); lake.prewarmTimer = null; }
  }

  function lakeCancelRaf() {
    if (lake.raf !== null) { cancelAnimationFrame(lake.raf); lake.raf = null; }
    lake.lastFrameTs = null;
  }

  function lakeIsSuspended() {
    return document.hidden || S.modalIsOpen || S.modelDrawerOpen || S.refineDrawerOpen;
  }

  function lakeIsDimMode() {
    return lake.phase !== "waiting" && lake.hoverHold && !lakeIsSuspended();
  }

  function lakeWarmEngine() {
    lakeResize();
    const c = $("frozenLakeCanvas");
    if (c && !c.getContext("2d")) return false;
    return true;
  }

  // 官方 ULe：设置空闲主计时器 Ba 与提前 1 秒的预热计时器 Bb
  function lakeScheduleIdle(delayMs) {
    lakeClearTimers();
    if (lake.phase !== "waiting") return;
    if (!lakeGateOpen()) return;
    if (lake.hasCycled && lake.pointerIn) return;
    const b = Math.max(0, delayMs === undefined ? lakeIdleDelayMs() : delayMs);

    if (b > 0) {
      lake.prewarmTimer = setTimeout(() => {
        lake.prewarmTimer = null;
        if (lake.phase === "waiting" && lakeGateOpen() && lakeInputIsEmpty()) lakeWarmEngine();
      }, Math.max(0, b - LAKE_CONFIG.prewarmLeadMs));
    }

    lake.timer = setTimeout(() => {
      lake.timer = null;
      if (lake.phase !== "waiting" || !lakeGateOpen() || (lake.hasCycled && lake.pointerIn)) return;
      if (lakeInputIsEmpty()) {
        if (lakeWarmEngine()) lakeBeginFreeze();
      } else {
        lakeScheduleIdle(Math.max(lakeIdleDelayMs(), 1000)); // 官方重试 Math.max(Okb(), 1E3)
      }
    }, b);
  }

  function lakeResetTimerIfWaiting() {
    if (lake.phase === "waiting") lakeScheduleIdle();
  }

  function lakeUpdatePhaseAttr() {
    const ov = $("frozenLakeOverlay");
    if (ov) ov.dataset.icePhase = lake.phase;
  }

  function lakeUpdateDismissBtn() {
    const btn = $("frozenLakeDismissBtn");
    if (!btn) return;
    const show = pref("idleLakeAnim", true) && !lake.isDismissed &&
      (lake.phase === "freezing" || lake.phase === "frozen") && !lakeIsSuspended();
    btn.hidden = !show;
    btn.classList.toggle("is-visible", show);
  }

  function lakeShowDom() {
    const ov = $("frozenLakeOverlay");
    if (!ov) return;
    ov.hidden = false;
    lakeUpdatePhaseAttr();
    $("promptBox").classList.add("is-frozen");
    lakeUpdateDismissBtn();
  }

  function lakeHideDom() {
    const ov = $("frozenLakeOverlay");
    if (!ov) return;
    ov.hidden = true;
    ov.classList.remove("is-dimmed", "is-suspended");
    const f = ov.querySelector(".frozen-lake-frost");
    if (f) f.style.opacity = "0";
    $("promptBox").classList.remove("is-frozen");
    lakeUpdateDismissBtn();
  }

  // 官方 lMe / step 的循环需求：freezing/thawing 持续跑；frozen 未在 hover-dim 完成态时持续跑（推进小人场景），dim 到 1 后停帧省 CPU
  function lakeShouldLoop() {
    if (lake.phase === "waiting" || lakeIsSuspended() || lakeReducedMotion()) return false;
    if (lake.phase === "freezing" || lake.phase === "thawing") return true;
    return !(lakeIsDimMode() && lake.dim >= 0.9999);
  }

  function lakeEnsureLoop() {
    if (!lakeShouldLoop()) {
      lakeCancelRaf();
      if (lake.phase !== "waiting") { lakeUpdateDomVisuals(); drawLakeFrame(); }
      return;
    }
    if (lake.raf === null) {
      lake.lastFrameTs = null; // 官方 cMe/DV 重置 Ka=null，下一帧使用 ILe 回退步长
      lake.raf = requestAnimationFrame(lakeTick);
    }
  }

  function lakeSetPhase(p) {
    lake.phase = p;
    lakeUpdatePhaseAttr();
    lakeUpdateDismissBtn();
    lakeEnsureLoop();
    if (!lakeShouldLoop()) { lakeUpdateDomVisuals(); drawLakeFrame(); }
  }

  function lakeBeginFreeze() {
    lake.thaw = 0; lake.thawMs = 0; lake.thawOrigin = null;
    const rm = lakeReducedMotion();
    lake.freeze = rm ? 1 : 0;
    lake.freezeMs = rm ? LAKE_CONFIG.ylc : 0;
    lakeShowDom();
    if (rm) {
      lake.phase = "frozen";
      lakeUpdatePhaseAttr();
      lakeUpdateDomVisuals();
      lakeUpdateDismissBtn();
      drawLakeFrame();
      return;
    }
    lakeSetPhase("freezing");
  }

  // 官方 kMe：开始 800ms 解冻（带点击点 Cma）
  function lakeBeginThaw(origin) {
    lake.thawMs = 0;
    lake.thaw = 0;
    lake.thawOrigin = origin || { x: lake.w * 0.5, y: lake.oy + lake.h * 0.5 };
    lakeSetPhase("thawing");
  }

  // 官方 aMe：解冻完成后完全复位回 waiting，qb=true 并重排下一轮空闲计时
  function lakeFinishThawToWaiting() {
    lake.freeze = 0; lake.thaw = 0; lake.freezeMs = 0; lake.thawMs = 0;
    lake.dim = 0; lake.thawOrigin = null;
    lake.hoverHold = false;
    lake.hasCycled = true;
    lake.tl.ma = false; lake.tl.active = null; lake.tl.gap = LAKE_CONFIG.firstSceneDelaySec; lake.tl.queue = [];
    lake.rngState = (Math.imul(lake.rngState ^ 0x9e3779b9, 2246822507)) >>> 0;
    lake.phase = "waiting";
    lakeCancelRaf();
    lakeClearTimers();
    lakeHideDom();
    lakeScheduleIdle();
  }

  // 官方 wake(a, b)：waiting 时重排空闲计时；活动态非 thawing 时进入 thawing
  function lakeWake(kind, point) {
    if (lake.phase === "waiting") {
      lakeScheduleIdle();
      return;
    }
    if (lake.phase !== "thawing") lakeBeginThaw(point);
  }

  function lakeUiStateChanged() {
    const ov = $("frozenLakeOverlay");
    if (!ov) return;
    if (lake.phase === "waiting") {
      if (!lake.timer && lakeGateOpen()) lakeScheduleIdle();
      return;
    }
    if (!lakeGateOpen() && !lake.isDismissed) {
      // 录音开始等主状态离开待机：解冻回待机（对齐原版外部状态变化收冰）
      if (!lakeIsSuspended() && S.state && S.state.status !== "idle") lakeBeginThaw(null);
    }
    if (lakeIsSuspended()) ov.classList.add("is-suspended");
    else ov.classList.remove("is-suspended");
    lakeEnsureLoop();
  }

  function lakePrefsChanged() {
    if (!pref("idleLakeAnim", true)) {
      lakeClearTimers();
      lakeCancelRaf();
      lake.phase = "waiting";
      lake.freeze = 0; lake.thaw = 0; lake.dim = 0; lake.freezeMs = 0; lake.thawMs = 0;
      lake.hoverHold = false; lake.pointerIn = false;
      lakeHideDom();
      return;
    }
    if (lake.phase === "waiting") lakeScheduleIdle();
  }

  function lakeShuffleScenes() {
    const arr = LAKE_IDLE_SCENE_SPECS.slice();
    for (let i = arr.length - 1; i > 0; i--) {
      const j = Math.floor(lakeRand() * (i + 1));
      const t = arr[i]; arr[i] = arr[j]; arr[j] = t;
    }
    if (arr.length > 1 && arr[0].id === lake.tl.lastId) {
      const k = 1 + Math.floor(lakeRand() * (arr.length - 1));
      const t = arr[0]; arr[0] = arr[k]; arr[k] = t;
    }
    lake.tl.queue = arr;
  }

  function lakePickNextScene() {
    if (!lake.tl.queue.length) lakeShuffleScenes();
    const spec = lake.tl.queue.shift();
    lake.tl.active = { spec, zA: 0 };
  }

  // 官方内部时间轴 step(a, b)：b = gE>=0.99 && oD<=0，dt 上限 0.05s
  function lakeStepSceneTimeline(dt, activeFlag) {
    const tl = lake.tl;
    if (activeFlag) {
      if (!tl.ma) { tl.ma = true; if (!tl.active) tl.gap = LAKE_CONFIG.firstSceneDelaySec; }
      if (tl.active) {
        tl.active.zA += dt;
        if (tl.active.zA >= tl.active.spec.durationSec) {
          tl.lastId = tl.active.spec.id;
          tl.active = null;
          tl.gap = lakeLerp(LAKE_CONFIG.sceneGapMinSec, LAKE_CONFIG.sceneGapMaxSec, lakeRand()); // 官方 _.KU(1.2,2.2,ta())
        }
      } else {
        tl.gap -= dt;
        if (tl.gap <= 0) lakePickNextScene();
      }
    } else {
      tl.ma = false;
    }
  }

  function lakeTick(ts) {
    lake.raf = null;
    if (lake.phase === "waiting" || !lakeShouldLoop()) {
      lakeUpdateDomVisuals();
      drawLakeFrame();
      return;
    }
    const dtMs = lake.lastFrameTs === null ? LAKE_CONFIG.frameDeltaFallbackMs : Math.max(0, ts - lake.lastFrameTs);
    lake.lastFrameTs = ts;
    lake.snowClock += Math.min(0.05, dtMs / 1000);

    // 官方 lMe 中 NS 悬停 dim 插值：上升 180ms、下降 220ms
    const targetDim = lakeIsDimMode() ? 1 : 0;
    if (Math.abs(lake.dim - targetDim) > 1e-6) {
      const g = dtMs / (targetDim > lake.dim ? LAKE_CONFIG.hoverUpMs : LAKE_CONFIG.hoverDownMs);
      lake.dim = targetDim > lake.dim ? Math.min(targetDim, lake.dim + g) : Math.max(targetDim, lake.dim - g);
    } else {
      lake.dim = targetDim;
    }

    if (lake.phase === "freezing") {
      lake.freezeMs += dtMs;
      lake.freeze = clamp01(lake.freezeMs / LAKE_CONFIG.ylc);
      if (lake.freeze >= 1) {
        lake.freeze = 1;
        lake.phase = "frozen"; // 官方 dMe -> YLe("frozen")
        lakeUpdatePhaseAttr();
        lakeUpdateDismissBtn();
      }
    } else if (lake.phase === "thawing") {
      lake.thawMs += dtMs;
      lake.thaw = lake.thawMs / LAKE_CONFIG.lOd;
      if (lake.thaw >= 1) { lakeFinishThawToWaiting(); return; }
    }

    lakeStepSceneTimeline(Math.min(0.05, Math.max(0, dtMs / 1000)), lake.freeze >= 0.99 && lake.thaw <= 0);
    lakeUpdateDomVisuals();
    drawLakeFrame();

    if (lakeShouldLoop()) lake.raf = requestAnimationFrame(lakeTick);
    else lake.lastFrameTs = null;
  }

  // 官方 cJe 派生值：intensity（霜层强度）、motion（小人/模糊因子）、qga（blur 基准 px）、IEc（saturate）
  function lakeVisualParams() {
    const uFade = Math.pow(1 - clamp01(lake.thaw / 0.22), 3); // 1 - NU(min(oD/0.22,1))
    const intensity = lakeMu(0.42, 0.96, lake.freeze) * uFade;
    const motion = lakeReducedMotion() ? 0 : lakeMu(0.6, 1, lake.freeze) * uFade;
    const qga = Math.round(lakeLerp(1.4, 0, lake.dim) * motion * 100) / 100;
    const iec = Math.round(intensity * Math.max(0, lakeLerp(0.78, 0, lake.dim)) * 1000) / 1000;
    return { intensity, motion, qga, iec };
  }

  function lakeUpdateDomVisuals() {
    const ov = $("frozenLakeOverlay");
    if (!ov || ov.hidden) return;
    const f = ov.querySelector(".frozen-lake-frost");
    const { intensity, qga, iec } = lakeVisualParams();
    const suspended = lakeIsSuspended();
    ov.classList.toggle("is-suspended", suspended);
    ov.classList.toggle("is-dimmed", lakeIsDimMode());
    if (f) {
      f.style.opacity = suspended ? "0" : intensity.toFixed(4);
      const bf = qga <= 0 ? "none" : `blur(${(qga * 1.25).toFixed(2)}px) saturate(${iec})`;
      f.style.backdropFilter = bf;
      f.style.webkitBackdropFilter = bf;
    }
    lakeUpdateDismissBtn();
  }

  function lakeWarmResizeAndDecor(w, h) {
    buildLakeDecor(w, lake.oy, h);
  }

  function seededRandom(seedInit) {
    let seed = seedInit >>> 0;
    return () => {
      seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
      return seed / 4294967296;
    };
  }

  function buildLakeDecor(w, oy, h) {
    const rnd = seededRandom(20261215); // 官方默认 seed 20261215
    const segs = [];
    const edgeSpecs = [];
    const nHor = Math.max(10, Math.floor(w / 26));
    for (let i = 0; i < nHor; i++) {
      const x = 12 + (w - 24) * (i / (nHor - 1));
      edgeSpecs.push([x, oy + 2, Math.PI / 2 + (rnd() - 0.5) * 0.7]);
      edgeSpecs.push([x, oy + h - 2, -Math.PI / 2 + (rnd() - 0.5) * 0.7]);
    }
    for (let i = 0; i < 4; i++) {
      const y = oy + 12 + (h - 24) * (i / 3);
      edgeSpecs.push([2, y, (rnd() - 0.5) * 0.6]);
      edgeSpecs.push([w - 2, y, Math.PI + (rnd() - 0.5) * 0.6]);
    }
    for (const [sx, sy, ang0] of edgeSpecs) {
      let x = sx, y = sy, ang = ang0;
      const steps = 3 + Math.floor(rnd() * 2);
      for (let s = 0; s < steps; s++) {
        ang += (rnd() - 0.5) * 0.55;
        const len = 3.2 + rnd() * 5.5;
        const nx = x + Math.cos(ang) * len, ny = y + Math.sin(ang) * len;
        segs.push({ x1: x, y1: y, x2: nx, y2: ny, t: s / (steps + 1) * 0.9 + rnd() * 0.1 });
        if (rnd() < 0.6) {
          const ta = ang + (rnd() < 0.5 ? -0.85 : 0.85);
          const tl = len * (0.5 + rnd() * 0.25);
          segs.push({ x1: nx, y1: ny, x2: nx + Math.cos(ta) * tl, y2: ny + Math.sin(ta) * tl, t: (s + 0.8) / (steps + 1) * 0.9 });
        }
        x = nx; y = ny;
      }
    }
    lake.branches = segs;
    lake.snow = Array.from({ length: 26 }, () => ({
      x: rnd() * w, y: rnd() * h, r: 0.7 + rnd() * 1.1, v: 5 + rnd() * 10, drift: rnd() * 6,
    }));
  }

  function lakeResize() {
    const box = $("promptBox"), canvas = $("frozenLakeCanvas");
    if (!box || !canvas) return;
    const w = Math.max(120, box.clientWidth || 800);
    const h = Math.max(60, box.clientHeight || 110);
    if (lake.w === w && lake.h === h && canvas.width > 0) return;
    lake.w = w; lake.h = h; lake.oy = LAKE_TOP_PEEK;
    lake.dpr = Math.min(2, window.devicePixelRatio || 1);
    lake.cw = w; lake.ch = h + LAKE_TOP_PEEK;
    canvas.width = Math.round(lake.cw * lake.dpr);
    canvas.height = Math.round(lake.ch * lake.dpr);
    canvas.style.height = `calc(100% + ${LAKE_TOP_PEEK}px)`;
    buildLakeDecor(w, lake.oy, h);
  }

  function rrPath(ctx, x, y, w, h, r) {
    const rad = Math.min(r, w / 2, h / 2);
    ctx.beginPath();
    ctx.moveTo(x + rad, y);
    ctx.arcTo(x + w, y, x + w, y + h, rad);
    ctx.arcTo(x + w, y + h, x, y + h, rad);
    ctx.arcTo(x, y + h, x, y, rad);
    ctx.arcTo(x, y, x + w, y, rad);
    ctx.closePath();
  }

  function drawPine(ctx, x, baseY, s, p) {
    ctx.save();
    ctx.translate(x, baseY);
    ctx.scale(s, s);
    ctx.fillStyle = "#7a563d";
    ctx.fillRect(-1, -3, 2, 3.5);
    ctx.fillStyle = p.pines;
    for (let i = 0; i < 3; i++) {
      const topY = -22 + i * 5.2, wHalf = 4.2 + i * 2.2, botY = topY + 8.5;
      ctx.beginPath();
      ctx.moveTo(0, topY);
      ctx.lineTo(wHalf, botY);
      ctx.lineTo(-wHalf, botY);
      ctx.closePath();
      ctx.fill();
      ctx.strokeStyle = p.snow;
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.moveTo(-wHalf * 0.8, botY - 1.2);
      ctx.quadraticCurveTo(0, botY - 3.2, wHalf * 0.8, botY - 1.2);
      ctx.stroke();
    }
    ctx.restore();
  }

  function drawMiniPerson(ctx, x, y, o) {
    const p = o.p;
    const dir = o.dir || 1;
    const pose = o.pose || "skate";
    ctx.save();
    ctx.translate(x, y);
    ctx.scale(dir * 1.12, 1.12);
    ctx.lineCap = "round";
    ctx.lineJoin = "round";

    if (pose === "sit") {
      // 小折叠凳
      ctx.fillStyle = "#8c5a3c";
      ctx.fillRect(-5, -7.5, 9, 2.2);
      ctx.strokeStyle = "#6e452c";
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.moveTo(-3.5, -5.5); ctx.lineTo(-4, 0);
      ctx.moveTo(2.5, -5.5); ctx.lineTo(3, 0);
      ctx.stroke();
      // 坐姿腿
      ctx.strokeStyle = p.pants; ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.moveTo(0, -7.5); ctx.lineTo(5.5, -6.5); ctx.lineTo(5.5, -0.5);
      ctx.stroke();
    } else {
      const s = Math.sin(o.phase || 0);
      ctx.strokeStyle = p.pants; ctx.lineWidth = 2;
      ctx.beginPath();
      if (pose === "hockey") {
        ctx.moveTo(-1, -7.5); ctx.lineTo(3 + s * 2, -4); ctx.lineTo(4 + s * 3, -0.5);
        ctx.moveTo(1, -7.5); ctx.lineTo(-2 + s * 1.5, -4); ctx.lineTo(-2 - s * 2.5, -0.5);
      } else if (pose === "skate") {
        ctx.moveTo(0, -8); ctx.lineTo(s * 3, -4); ctx.lineTo(s * 5, -0.5);
        ctx.moveTo(0, -8); ctx.lineTo(-s * 3.5, -4); ctx.lineTo(-s * 4.5, -0.5);
      } else {
        ctx.moveTo(-1, -8); ctx.lineTo(-1.2, -0.5);
        ctx.moveTo(1.2, -8); ctx.lineTo(1.4, -0.5);
      }
      ctx.stroke();
      // 冰刀亮线
      ctx.strokeStyle = p.dark ? "rgba(220,242,255,0.9)" : "rgba(255,255,255,0.95)";
      ctx.lineWidth = 1;
      ctx.beginPath();
      if (pose === "skate" || pose === "hockey") {
        ctx.moveTo(s * 5 - 2, 0); ctx.lineTo(s * 5 + 2.2, 0);
        ctx.moveTo(-s * 4.5 - 2, 0); ctx.lineTo(-s * 4.5 + 2.2, 0);
      } else {
        ctx.moveTo(-3, 0); ctx.lineTo(0.5, 0);
        ctx.moveTo(0, 0); ctx.lineTo(3.5, 0);
      }
      ctx.stroke();
    }

    // 身体（外套）
    const hipY = pose === "sit" ? -14 : -8;
    ctx.fillStyle = o.coat;
    rrPath(ctx, -3, hipY - 8, 6.4, 8.8, 2.2);
    ctx.fill();

    // 围巾飘带
    const wave = Math.sin((o.t || 0) * 8 + (o.phase || 0)) * 1.4;
    ctx.strokeStyle = o.scarf || "#f2b138";
    ctx.lineWidth = 1.7;
    ctx.beginPath();
    ctx.moveTo(0, hipY - 7);
    ctx.quadraticCurveTo(-4, hipY - 6.5 + wave * 0.4, -7.5, hipY - 4.5 + wave);
    ctx.stroke();

    // 手臂
    ctx.strokeStyle = o.coat; ctx.lineWidth = 1.9;
    ctx.beginPath();
    if (pose === "sit" || pose === "hockey") {
      ctx.moveTo(0.5, hipY - 5.5); ctx.lineTo(6.5, hipY - 2.5);
    } else if (pose === "reach") {
      ctx.moveTo(0.5, hipY - 5.5); ctx.lineTo(5.5, hipY - 10.5);
    } else {
      const s = Math.sin(o.phase || 0);
      ctx.moveTo(0.5, hipY - 5.5); ctx.lineTo(5 + s * 2, hipY - 3 + s);
      ctx.moveTo(-0.5, hipY - 5.5); ctx.lineTo(-4.5 - s * 1.5, hipY - 3 - s);
    }
    ctx.stroke();

    // 头部与绒线帽
    const hy = hipY - 11.2;
    ctx.fillStyle = p.skin;
    ctx.beginPath(); ctx.arc(0.8, hy, 2.7, 0, Math.PI * 2); ctx.fill();
    ctx.fillStyle = o.hat || o.coat;
    ctx.beginPath(); ctx.arc(0.8, hy - 0.4, 2.85, Math.PI, 0); ctx.closePath(); ctx.fill();
    ctx.fillStyle = p.snow;
    ctx.beginPath(); ctx.arc(0.4, hy - 3.2, 1.05, 0, Math.PI * 2); ctx.fill();

    // 冰球杆
    if (o.stick) {
      ctx.strokeStyle = p.stick; ctx.lineWidth = 1.4;
      ctx.beginPath();
      ctx.moveTo(6.5, hipY - 2.5); ctx.lineTo(13, -1.2);
      ctx.stroke();
      ctx.strokeStyle = "#2d231b"; ctx.lineWidth = 2;
      ctx.beginPath(); ctx.moveTo(13, -1.2); ctx.lineTo(10.4, -0.4); ctx.stroke();
    }
    ctx.restore();
  }

  function drawSnowbank(ctx, cx, y, w, hgt, p) {
    ctx.fillStyle = p.snow;
    ctx.beginPath();
    ctx.ellipse(cx, y, w, hgt, 0, Math.PI, 0);
    ctx.closePath();
    ctx.fill();
  }

  // 场景 1：自由滑冰（S 形冰道 + 滑痕 + 飘带围巾）
  function drawSceneSkaters(ctx, t, w, oy, h, p) {
    const floorY = oy + h - 16;
    drawSnowbank(ctx, 22, oy + h - 1, 30, 12, p);
    drawSnowbank(ctx, w - 18, oy + h - 1, 34, 13, p);
    drawPine(ctx, 18, floorY - 2, 1.05, p);
    drawPine(ctx, 40, floorY - 4, 0.82, p);
    drawPine(ctx, w - 22, floorY - 2, 1.0, p);
    drawPine(ctx, w - 44, floorY - 3, 0.78, p);

    // 冰场椭圆滑道的淡淡压痕
    ctx.strokeStyle = p.iceTrail;
    ctx.lineWidth = 1.2;
    ctx.setLineDash([7, 6]);
    ctx.beginPath();
    ctx.ellipse(w * 0.5, floorY - 4, w * 0.4, 13, 0, 0, Math.PI * 2);
    ctx.stroke();
    ctx.setLineDash([]);

    for (let i = 0; i < 4; i++) {
      const dir = i % 2 === 1 ? -1 : 1;
      const speed = 48 + i * 11;
      const span = w - 140;
      const travel = ((t * speed + i * span * 0.29) % span + span) % span;
      const x = dir === 1 ? 60 + travel : w - 60 - travel;
      const y = floorY - 2 + Math.sin(x * 0.022 + i * 1.8) * 7;

      // 冰面滑痕（身后弧形淡白轨迹）
      ctx.lineCap = "round";
      for (let s = 8; s >= 1; s--) {
        const bx = x - dir * s * 5.2;
        const by = floorY - 2 + Math.sin(bx * 0.022 + i * 1.8) * 7;
        ctx.strokeStyle = p.iceTrail;
        ctx.globalAlpha = (1 - s / 9) * 0.75;
        ctx.lineWidth = 1.1;
        ctx.beginPath();
        ctx.moveTo(bx - dir * 3, by);
        ctx.lineTo(bx, by);
        ctx.stroke();
      }
      ctx.globalAlpha = 1;
      drawMiniPerson(ctx, x, y, {
        p, coat: p.coats[i % p.coats.length], scarf: i === 1 ? "#ff8b66" : "#ffd166",
        dir, pose: "skate", phase: t * 6 + i * 2.1, t,
      });
    }
  }

  function drawGoal(ctx, x, y, w, h, flip) {
    ctx.save();
    ctx.strokeStyle = "rgba(235,248,255,0.85)";
    ctx.lineWidth = 1;
    ctx.beginPath();
    for (let i = 1; i < 4; i++) {
      ctx.moveTo(x + (w * i) / 4, y); ctx.lineTo(x + (w * i) / 4, y + h);
    }
    for (let j = 1; j < 3; j++) {
      ctx.moveTo(x, y + (h * j) / 3); ctx.lineTo(x + w, y + (h * j) / 3);
    }
    ctx.stroke();
    ctx.strokeStyle = "#e74c3c";
    ctx.lineWidth = 2;
    ctx.beginPath();
    if (flip) { ctx.moveTo(x, y); ctx.lineTo(x + w, y); ctx.lineTo(x + w, y + h); }
    else { ctx.moveTo(x + w, y); ctx.lineTo(x, y); ctx.lineTo(x, y + h); }
    ctx.stroke();
    ctx.restore();
  }

  // 场景 2：冰球对抗（红蓝两队追逐冰球）
  function drawSceneHockey(ctx, t, w, oy, h, p) {
    const floorY = oy + h - 14;
    drawGoal(ctx, 16, floorY - 15, 18, 14, false);
    drawGoal(ctx, w - 34, floorY - 15, 18, 14, true);
    ctx.strokeStyle = "rgba(255,255,255,0.35)";
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(w / 2, oy + 12); ctx.lineTo(w / 2, oy + h - 8);
    ctx.stroke();

    const px = w * 0.5 + Math.sin(t * 0.9) * (w * 0.24);
    const py = floorY - 2 + Math.sin(t * 2.3) * 4;

    const players = [
      { anchor: 0.24, ph: 0, col: p.coats[0] },
      { anchor: 0.40, ph: 1.4, col: p.coats[0] },
      { anchor: 0.60, ph: 2.8, col: p.coats[1] },
      { anchor: 0.76, ph: 4.2, col: p.coats[1] },
    ];
    for (const pl of players) {
      const base = w * pl.anchor;
      const x = base + (px - base) * 0.42 + Math.sin(t * 1.7 + pl.ph) * 14;
      const y = floorY - 2 + Math.cos(t * 1.9 + pl.ph) * 6;
      const dir = px >= x ? 1 : -1;
      drawMiniPerson(ctx, x, y, {
        p, coat: pl.col, scarf: "#ffffff", dir, pose: "hockey", stick: true,
        phase: t * 10 + pl.ph, t,
      });
    }
    // 冰球与雪沫（画在球员之上避免被遮住）
    ctx.fillStyle = p.puck;
    ctx.beginPath(); ctx.ellipse(px, py, 3.8, 2.6, 0, 0, Math.PI * 2); ctx.fill();
    const burst = Math.pow(Math.max(0, Math.sin(t * 3.4)), 6);
    if (burst > 0.2) {
      ctx.fillStyle = p.snow;
      for (let k = 0; k < 6; k++) {
        ctx.globalAlpha = burst * 0.85;
        ctx.beginPath();
        ctx.arc(px - 6 - k * 2.4, py - 2 - (k % 3) * 2.4, 0.9, 0, Math.PI * 2);
        ctx.fill();
      }
      ctx.globalAlpha = 1;
    }
  }

  // 场景 3：冰钓（冰窟窿、鱼竿浮漂、鱼跃水面、雪人围观）
  function drawSnowman(ctx, x, y, p) {
    ctx.save();
    ctx.translate(x, y);
    ctx.fillStyle = p.snow;
    ctx.strokeStyle = p.snowEdge; ctx.lineWidth = 0.9;
    ctx.beginPath(); ctx.arc(0, -4, 4.4, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
    ctx.beginPath(); ctx.arc(0, -10.5, 3.2, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
    ctx.fillStyle = "#e74c3c";
    ctx.fillRect(-3.2, -8.6, 6.4, 1.4);
    ctx.fillRect(0.5, -8.2, 1.6, 3.2);
    ctx.fillStyle = "#2b3a45";
    ctx.fillRect(-2.8, -15.4, 5.6, 1.2);
    ctx.fillRect(-2, -18.6, 4, 3.4);
    ctx.beginPath(); ctx.arc(-1, -11, 0.45, 0, Math.PI * 2); ctx.arc(1.1, -11, 0.45, 0, Math.PI * 2); ctx.fill();
    ctx.fillStyle = "#f28c28";
    ctx.beginPath(); ctx.moveTo(0, -10.2); ctx.lineTo(3.6, -9.6); ctx.lineTo(0, -9.2); ctx.closePath(); ctx.fill();
    ctx.restore();
  }

  function drawSceneFishing(ctx, t, w, oy, h, p) {
    const floorY = oy + h - 16;
    drawSnowbank(ctx, 20, oy + h, 34, 12, p);
    drawPine(ctx, 18, floorY + 2, 0.9, p);
    drawSnowman(ctx, w * 0.5 + Math.sin(t * 0.5) * 2, floorY + 1, p);

    const spots = [w * 0.23, w * 0.39, w * 0.79];
    spots.forEach((hx, i) => {
      const hy = floorY + 2 + (i % 2) * 2;
      // 冰窟窿与冰圈
      ctx.fillStyle = p.hole;
      ctx.beginPath(); ctx.ellipse(hx, hy, 9.5, 3.2, 0, 0, Math.PI * 2); ctx.fill();
      ctx.strokeStyle = "rgba(255,255,255,0.8)"; ctx.lineWidth = 1.2; ctx.stroke();

      // 坐着的小冰钓者（在洞左侧）
      const px = hx - 15;
      drawMiniPerson(ctx, px, hy - 1, {
        p, coat: p.coats[(i + 2) % p.coats.length], scarf: "#ffd166",
        dir: 1, pose: "sit", t,
      });
      // 鱼竿与鱼线、浮漂
      ctx.strokeStyle = p.stick; ctx.lineWidth = 1.2;
      ctx.beginPath(); ctx.moveTo(px + 6, hy - 10); ctx.lineTo(hx + 2, hy - 17); ctx.stroke();
      const bob = Math.sin(t * 3.2 + i) * 0.7;
      ctx.strokeStyle = "rgba(255,255,255,0.7)"; ctx.lineWidth = 0.8;
      ctx.beginPath(); ctx.moveTo(hx + 2, hy - 17); ctx.lineTo(hx + 2, hy + bob); ctx.stroke();
      ctx.fillStyle = "#e74c3c";
      ctx.beginPath(); ctx.arc(hx + 2, hy - 1 + bob, 1.4, 0, Math.PI * 2); ctx.fill();

      // 小水桶
      ctx.fillStyle = "#7d9bb5";
      ctx.fillRect(px - 10, hy - 5, 5, 4.5);
      ctx.strokeStyle = "rgba(255,255,255,0.7)"; ctx.lineWidth = 0.8;
      ctx.beginPath(); ctx.arc(px - 7.5, hy - 5, 2.4, Math.PI, 0); ctx.stroke();

      // 周期性跃出冰洞的小鱼
      const cyc = (t + i * 1.75) % 5.8;
      if (cyc < 1.0) {
        const u = cyc;
        const fx = hx + (u - 0.5) * 22;
        const fy = hy - Math.sin(u * Math.PI) * 22;
        ctx.save();
        ctx.translate(fx, fy);
        ctx.rotate((u - 0.5) * 2.2);
        ctx.fillStyle = "#78a6cc";
        ctx.beginPath(); ctx.ellipse(0, 0, 4.2, 1.9, 0, 0, Math.PI * 2); ctx.fill();
        ctx.beginPath(); ctx.moveTo(-3.5, 0); ctx.lineTo(-6.5, -2); ctx.lineTo(-6.5, 2); ctx.closePath(); ctx.fill();
        ctx.restore();
      }
    });
  }

  // 场景 4：放风筝（地面小人随冰面圆角裁剪；天空中的风筝与风筝线画在裁剪外可探出上沿）
  function lakeKitePeople(t, w) {
    return [
      { x: w * 0.26, kx: w * 0.3 + Math.sin(t * 0.75) * 42, ky: 12 + Math.cos(t * 1.05) * 11, colIdx: 0, kcol: "#e74c3c" },
      { x: w * 0.52, kx: w * 0.54 + Math.sin(t * 0.62 + 2) * 46, ky: 28 + Math.sin(t * 0.95) * 10, colIdx: 2, kcol: "#f5a623" },
      { x: w * 0.75, kx: w * 0.72 + Math.sin(t * 0.82 + 4) * 38, ky: 10 + Math.sin(t * 1.15 + 1) * 12, colIdx: 1, kcol: "#3b82d4" },
    ].map((k) => ({ ...k, kx: Math.max(30, Math.min(w - 30, k.kx)) }));
  }

  function drawSceneKite(ctx, t, w, oy, h, p) {
    const floorY = oy + h - 15;
    drawSnowbank(ctx, w * 0.3, oy + h, w * 0.2, 9, p);
    drawSnowbank(ctx, w * 0.68, oy + h, w * 0.22, 10, p);
    drawPine(ctx, 24, floorY + 2, 0.85, p);
    drawPine(ctx, w - 24, floorY + 2, 0.9, p);

    for (const k of lakeKitePeople(t, w)) {
      drawMiniPerson(ctx, k.x, floorY + 2, {
        p, coat: p.coats[k.colIdx], scarf: "#ffffff", dir: k.kx >= k.x ? 1 : -1, pose: "reach", t,
      });
    }
  }

  function drawKiteSky(ctx, t, w, oy, h, p) {
    const floorY = oy + h - 15;
    const people = lakeKitePeople(t, w);
    // 上沿外的软云
    ctx.fillStyle = p.dark ? "rgba(215,238,255,0.3)" : "rgba(196,220,240,0.85)";
    for (let c = 0; c < 3; c++) {
      const cx = ((w * (0.16 + c * 0.32) + t * (6 + c * 2)) % (w + 60)) - 30;
      const cy = 20 + (c % 2) * 12;
      ctx.beginPath();
      ctx.arc(cx, cy, 6, 0, Math.PI * 2);
      ctx.arc(cx + 7, cy - 3, 7, 0, Math.PI * 2);
      ctx.arc(cx + 14, cy, 5.5, 0, Math.PI * 2);
      ctx.fill();
    }
    // 风筝线（从手中牵到天上风筝，跨越上沿）
    for (const k of people) {
      ctx.strokeStyle = p.dark ? "rgba(230,246,255,0.7)" : "rgba(70,105,130,0.5)";
      ctx.lineWidth = 0.85;
      ctx.beginPath();
      ctx.moveTo(k.x + 2, floorY - 10);
      ctx.quadraticCurveTo((k.x + k.kx) / 2 - 6, (floorY + k.ky) / 2 + 8, k.kx, k.ky + 10);
      ctx.stroke();
    }
    // 菱形风筝与飘尾
    people.forEach((k, idx) => {
      ctx.save();
      ctx.translate(k.kx, k.ky);
      ctx.rotate(Math.sin(t * 1.4 + idx) * 0.2);
      ctx.fillStyle = k.kcol;
      ctx.beginPath();
      ctx.moveTo(0, -11); ctx.lineTo(8.5, 0); ctx.lineTo(0, 12); ctx.lineTo(-8.5, 0); ctx.closePath();
      ctx.fill();
      ctx.fillStyle = "rgba(255,255,255,0.35)";
      ctx.beginPath(); ctx.moveTo(0, -11); ctx.lineTo(8.5, 0); ctx.lineTo(0, 0); ctx.closePath(); ctx.fill();
      ctx.strokeStyle = "rgba(255,255,255,0.75)"; ctx.lineWidth = 0.9;
      ctx.beginPath(); ctx.moveTo(0, -11); ctx.lineTo(0, 12); ctx.moveTo(-8.5, 0); ctx.lineTo(8.5, 0); ctx.stroke();
      // 风筝尾巴蝴蝶结
      ctx.strokeStyle = k.kcol; ctx.lineWidth = 1.1;
      ctx.beginPath();
      for (let s = 0; s <= 5; s++) {
        const ty = 12 + s * 4.2;
        const tx = Math.sin(t * 5 - s * 0.9 + idx) * 3;
        if (s === 0) ctx.moveTo(0, 12);
        ctx.lineTo(tx, ty);
      }
      ctx.stroke();
      ctx.fillStyle = p.snow;
      for (let b = 1; b <= 3; b++) {
        const by = 12 + b * 7;
        const bx = Math.sin(t * 5 - b * 2.5 + idx) * 2.4;
        ctx.beginPath(); ctx.arc(bx, by, 1.5, 0, Math.PI * 2); ctx.fill();
      }
      ctx.restore();
    });
  }

  function drawSnowFort(ctx, x, floorY, dir, p) {
    ctx.save();
    ctx.translate(x, floorY);
    ctx.scale(dir, 1);
    ctx.fillStyle = p.snow;
    ctx.strokeStyle = p.snowEdge;
    ctx.lineWidth = 0.8;
    for (let row = 0; row < 3; row++) {
      const y = -5.5 * (row + 1);
      const count = row === 2 ? 3 : 4;
      for (let c = 0; c < count; c++) {
        const bx = -count * 5 + c * 10 + (row % 2 ? 2 : 0);
        rrPath(ctx, bx, y, 9.2, 5.2, 2);
        ctx.fill(); ctx.stroke();
      }
    }
    ctx.restore();
  }

  // 场景 5：雪堡雪球大战（雪砖堡垒 + 抛物线雪球 + 落点雪雾）
  function drawSceneSnowFort(ctx, t, w, oy, h, p) {
    const floorY = oy + h - 14;
    const lx = w * 0.22, rx = w * 0.78;
    drawSnowbank(ctx, lx, oy + h, 44, 12, p);
    drawSnowbank(ctx, rx, oy + h, 44, 12, p);

    // 堡垒后的攻防小人（一蹲一起）
    for (let k = 0; k < 2; k++) {
      const bobL = Math.max(0, Math.sin(t * 2.6 + k * 2.2)) * 4.5;
      const bobR = Math.max(0, Math.sin(t * 2.4 + k * 2.2 + 1.5)) * 4.5;
      drawMiniPerson(ctx, lx - 16 + k * 6, floorY - bobL, {
        p, coat: p.coats[0], scarf: "#ffd166", dir: 1, pose: "reach", t,
      });
      drawMiniPerson(ctx, rx + 14 - k * 6, floorY - bobR, {
        p, coat: p.coats[1], scarf: "#ffffff", dir: -1, pose: "reach", t,
      });
    }
    drawSnowFort(ctx, lx + 10, floorY + 2, 1, p);
    drawSnowFort(ctx, rx - 10, floorY + 2, -1, p);

    // 来回飞的雪球（纯时间函数，无状态丢失）
    for (let n = 0; n < 4; n++) {
      const period = 4.4;
      const local = (t + n * 1.07) % period;
      const dir = n % 2 === 0 ? 1 : -1;
      const sx = dir === 1 ? lx + 12 : rx - 12;
      const ex = dir === 1 ? rx - 6 : lx + 6;
      const flight = 0.85;
      if (local < flight) {
        const u = local / flight;
        const bx = sx + (ex - sx) * u;
        const by = (floorY - 13) - Math.sin(u * Math.PI) * 34;
        ctx.fillStyle = "rgba(255,255,255,0.45)";
        ctx.beginPath(); ctx.arc(bx - dir * 5, by + 2, 1.2, 0, Math.PI * 2); ctx.fill();
        ctx.fillStyle = p.snow;
        ctx.strokeStyle = p.snowEdge; ctx.lineWidth = 0.7;
        ctx.beginPath(); ctx.arc(bx, by, 2.3, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
      } else if (local < flight + 0.45) {
        const u = (local - flight) / 0.45;
        ctx.strokeStyle = `rgba(255,255,255,${(0.85 * (1 - u)).toFixed(3)})`;
        ctx.lineWidth = 1.4;
        for (let q = 0; q < 5; q++) {
          const ang = -Math.PI * 0.9 + q * (Math.PI * 0.45);
          const dist = 3 + u * 9;
          ctx.beginPath();
          ctx.arc(ex + Math.cos(ang) * dist, (floorY - 10) + Math.sin(ang) * dist * 0.7, 1.2 * (1 - u * 0.5), 0, Math.PI * 2);
          ctx.stroke();
        }
      }
    }
    drawPine(ctx, 18, floorY + 2, 0.85, p);
    drawPine(ctx, w - 18, floorY + 2, 0.85, p);
  }

  function drawLakeSceneIndex(ctx, idx, t, w, oy, h, p) {
    switch (idx % 5) {
      case 0: drawSceneSkaters(ctx, t, w, oy, h, p); break;
      case 1: drawSceneHockey(ctx, t, w, oy, h, p); break;
      case 2: drawSceneFishing(ctx, t, w, oy, h, p); break;
      case 3: drawSceneKite(ctx, t, w, oy, h, p); break;
      default: drawSceneSnowFort(ctx, t, w, oy, h, p); break;
    }
  }

  function drawLakeFrame() {
    const canvas = $("frozenLakeCanvas");
    if (!canvas || !lake.w || !lake.h) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    const { w, h, oy, dpr } = lake;
    const p = lakePalette(isDarkUi());
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.globalCompositeOperation = "source-over";
    ctx.clearRect(0, 0, lake.cw, lake.ch);

    const { intensity, motion } = lakeVisualParams();
    const dim = lake.dim;
    const iceAlpha = 1 - 0.78 * dim; // 官方 .ice-lake-canvas.is-dimmed { opacity: .22 }
    const actorAlpha = motion * (1 - dim); // 官方 .ice-actor-canvas.is-dimmed { opacity: 0 } + cJe 渐入
    const snowClock = lake.snowClock;

    // 冰面层（按 24px 圆角裁剪）
    ctx.save();
    rrPath(ctx, 1, oy + 1, w - 2, h - 2, 23);
    ctx.clip();

    if (iceAlpha > 0.01) {
      const sheenT = lake.snowClock;
      const sheenX = ((sheenT * 26) % (w + 260)) - 130;
      const grad = ctx.createLinearGradient(sheenX - 70, 0, sheenX + 70, h * 0.4);
      grad.addColorStop(0, "rgba(255,255,255,0)");
      grad.addColorStop(0.5, p.dark ? "rgba(190,230,255,0.1)" : "rgba(255,255,255,0.22)");
      grad.addColorStop(1, "rgba(255,255,255,0)");
      ctx.globalAlpha = iceAlpha;
      ctx.fillStyle = grad;
      ctx.fillRect(0, oy, w, h);
    }

    // 当前微缩场景（官方硬切场，非交叉叠化）
    if (lake.tl.active && actorAlpha > 0.005) {
      const act = lake.tl.active;
      ctx.save();
      ctx.globalAlpha = actorAlpha;
      drawLakeSceneIndex(ctx, act.spec.scene, act.zA, w, oy, h, p);
      ctx.restore();
    }

    // 霜花结晶随 cJe 强度（freeze 0.42→0.96）从边缘向内蔓延
    ctx.strokeStyle = p.dark ? "rgba(205,238,255,0.26)" : "rgba(250,254,255,0.72)";
    ctx.lineWidth = 0.9;
    ctx.globalAlpha = iceAlpha;
    ctx.beginPath();
    for (const s of lake.branches) {
      if (s.t <= intensity) { ctx.moveTo(s.x1, s.y1); ctx.lineTo(s.x2, s.y2); }
    }
    ctx.stroke();

    // 底部雪岸柔边与飘雪
    const snowBand = ctx.createLinearGradient(0, oy + h - 18, 0, oy + h);
    snowBand.addColorStop(0, p.dark ? "rgba(220,242,255,0)" : "rgba(255,255,255,0)");
    snowBand.addColorStop(1, p.dark ? `rgba(220,242,255,${(0.28 * iceAlpha).toFixed(3)})` : `rgba(255,255,255,${(0.42 * iceAlpha).toFixed(3)})`);
    ctx.fillStyle = snowBand;
    ctx.fillRect(0, oy + h - 18, w, 18);

    const snowAlpha = (lake.phase === "freezing" ? Math.max(0.2, lakeMu(0, 0.4, lake.freeze)) : 0.6) * iceAlpha;
    ctx.fillStyle = p.snow;
    ctx.globalAlpha = snowAlpha * 0.55;
    for (const s of lake.snow) {
      const sx = (s.x + snowClock * 6 + Math.sin(snowClock * 0.8 + s.drift) * 6) % w;
      const sy = oy + ((s.y + snowClock * s.v) % Math.max(10, h - 4));
      ctx.beginPath(); ctx.arc(sx, sy, s.r, 0, Math.PI * 2); ctx.fill();
    }
    ctx.globalAlpha = 1;
    ctx.restore();

    // 风筝与风筝线画在裁剪外，可自然探出输入框上沿 56px（官方上探高度）
    if (lake.tl.active && lake.tl.active.spec.id === "kite-flying" && actorAlpha > 0.005) {
      ctx.save();
      ctx.globalAlpha = actorAlpha;
      drawKiteSky(ctx, lake.tl.active.zA, w, oy, h, p);
      ctx.restore();
    }

    // 官方 Cma：从点击坐标向外径向融冰
    if (lake.phase === "thawing") {
      const u = smoothstep(clamp01(lake.thaw));
      const cx = lake.thawOrigin ? lake.thawOrigin.x : w * 0.5;
      const cy = lake.thawOrigin ? lake.thawOrigin.y + oy : oy + h * 0.5;
      const maxR = Math.hypot(Math.max(cx, w - cx), Math.max(cy - oy, h - (cy - oy))) + 40;
      const r = Math.max(1, maxR * u);
      const g = ctx.createRadialGradient(cx, cy, r * 0.72, cx, cy, r);
      g.addColorStop(0, "rgba(0,0,0,1)");
      g.addColorStop(1, "rgba(0,0,0,0)");
      ctx.save();
      ctx.globalCompositeOperation = "destination-out";
      ctx.fillStyle = g;
      ctx.beginPath(); ctx.arc(cx, cy, r, 0, Math.PI * 2); ctx.fill();
      ctx.restore();
    }
  }

  // ---------------- 官方 VLe 事件触发实现 ----------------
  function lakeOnDocKeydown(ev) {
    const btn = $("frozenLakeDismissBtn");
    if (btn && ev.target && btn.contains(ev.target)) return; // 官方 SLe 排除隐藏按钮
    if (LAKE_MOD_KEYS.has(ev.key)) {
      lakeResetTimerIfWaiting(); // 官方 JLe 修饰键只 TLe 重置待机计时，绝不融化活动中的冰
    } else {
      lakeWake("keyboard");
    }
  }

  function lakeOnDocPointerDown(ev) {
    const btn = $("frozenLakeDismissBtn");
    if (btn && ev.target && btn.contains(ev.target)) return;
    const box = $("promptBox");
    if (box && ev.target instanceof Node && box.contains(ev.target)) {
      const r = box.getBoundingClientRect();
      lakeWake("pointer", { x: ev.clientX - r.left, y: ev.clientY - r.top });
    } else {
      lakeResetTimerIfWaiting(); // 官方：点击框外只 TLe，不解冻活动冰面
    }
  }

  function lakeOnDocPointerMove() {
    const now = Date.now();
    if (now - lake.lastMoveAt < 250) return; // 官方 pointermove 250ms 节流
    lake.lastMoveAt = now;
    lakeResetTimerIfWaiting();
  }

  function lakeOnBoxInputEvent(ev) {
    if (lakeQeEditable(ev.target)) lake.lastEditable = ev.target;
    lakeWake("keyboard");
  }

  function lakeOnBoxPointerHover(ev) {
    if (ev.pointerType === "touch") return;
    if (!lake.pointerIn) { lake.pointerIn = true; lakeResetTimerIfWaiting(); }
    if (!lake.hoverHold && (lake.phase === "freezing" || lake.phase === "frozen")) {
      lake.hoverHold = true;
      lakeEnsureLoop();
    }
  }

  function lakeOnBoxPointerLeave() {
    lake.pointerIn = false;
    if (lake.phase !== "thawing") lake.hoverHold = false;
    if (lake.phase === "waiting" && !lake.timer) lakeScheduleIdle();
    lakeEnsureLoop();
  }

  // 官方 vPa：隐藏冰湖并写入 sessionStorage，本次会话不再出现
  function lakeDismissSession() {
    try { sessionStorage.setItem("ais_frozen_lake_dismissed", "true"); } catch (e) {}
    lake.isDismissed = true;
    lakeClearTimers();
    lakeCancelRaf();
    lake.phase = "waiting";
    lake.freeze = 0; lake.thaw = 0; lake.freezeMs = 0; lake.thawMs = 0; lake.dim = 0;
    lake.hoverHold = false; lake.pointerIn = false;
    lakeHideDom();
  }

  function lakeInit() {
    const box = $("promptBox");
    if (!box) return;
    try { lake.isDismissed = sessionStorage.getItem("ais_frozen_lake_dismissed") === "true"; } catch (e) { lake.isDismissed = false; }
    lake.lastMoveAt = 0;

    if (typeof ResizeObserver !== "undefined") {
      try { new ResizeObserver(() => { lakeResize(); if (lake.phase !== "waiting") { lakeUpdateDomVisuals(); drawLakeFrame(); } }).observe(box); } catch (e) {}
    }
    if (typeof IntersectionObserver !== "undefined") {
      try {
        new IntersectionObserver((entries) => {
          const last = entries[entries.length - 1];
          lake.inViewport = last ? !!last.isIntersecting : true;
          lakeUiStateChanged();
        }).observe(box);
      } catch (e) {}
    }

    const capPassive = { capture: true, passive: true };
    document.addEventListener("keydown", lakeOnDocKeydown, capPassive);
    document.addEventListener("pointerdown", lakeOnDocPointerDown, capPassive);
    document.addEventListener("pointermove", lakeOnDocPointerMove, capPassive);
    document.addEventListener("wheel", lakeResetTimerIfWaiting, capPassive);
    document.addEventListener("touchstart", lakeResetTimerIfWaiting, capPassive);

    for (const type of ["input", "paste", "drop", "dragenter", "compositionstart"]) {
      box.addEventListener(type, lakeOnBoxInputEvent, capPassive);
    }
    box.addEventListener("pointerenter", lakeOnBoxPointerHover, capPassive);
    box.addEventListener("pointermove", lakeOnBoxPointerHover, capPassive);
    box.addEventListener("pointerleave", lakeOnBoxPointerLeave, { passive: true });

    const dismissBtn = $("frozenLakeDismissBtn");
    if (dismissBtn) dismissBtn.addEventListener("click", (ev) => {
      ev.preventDefault(); ev.stopPropagation();
      lakeDismissSession();
    });

    document.addEventListener("visibilitychange", () => { lakeUiStateChanged(); });
    window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
      if (lake.phase !== "waiting" && !lake.raf) drawLakeFrame();
    });

    window.__tablelogLake = {
      trigger: () => {
        if (!lakeGateOpen()) return false;
        lakeBeginFreeze();
        return true;
      },
      complete: () => {
        if (lake.phase === "waiting") return false;
        lake.freezeMs = LAKE_CONFIG.ylc;
        lake.freeze = 1;
        lake.thaw = 0; lake.thawMs = 0;
        lake.phase = "frozen";
        lake.tl.ma = true;
        if (!lake.tl.active) lake.tl.gap = LAKE_CONFIG.firstSceneDelaySec;
        lakeUpdatePhaseAttr();
        lakeUpdateDomVisuals();
        lakeEnsureLoop();
        drawLakeFrame();
        return true;
      },
      scene: (idOrIdx) => {
        const all = LAKE_IDLE_SCENE_SPECS.concat([LAKE_FORCED_SCENE_SPEC]);
        let spec = null;
        if (typeof idOrIdx === "string") spec = all.find((s) => s.id === idOrIdx) || null;
        else spec = all.find((s) => s.scene === Number(idOrIdx)) || null;
        if (!spec) return false;
        lake.tl.active = { spec, zA: 1.5 };
        lake.tl.ma = true;
        lake.tl.lastId = spec.id;
        if (lake.phase !== "waiting" && (lakeReducedMotion() || !lake.raf)) drawLakeFrame();
        return true;
      },
      thaw: () => { lakeWake("keyboard"); },
      thawNow: () => { lakeFinishThawToWaiting(); },
      setDelay: (ms) => {
        lake.overrideIdleMs = Math.max(30, Number(ms) || LAKE_CONFIG.Okb);
        lakeClearTimers();
        lake.lastFrameTs = null;
        lakeScheduleIdle();
      },
      resetDelay: () => {
        lake.overrideIdleMs = null;
        lakeClearTimers();
        lakeScheduleIdle();
      },
      resetSessionDismiss: () => {
        try { sessionStorage.removeItem("ais_frozen_lake_dismissed"); } catch (e) {}
        lake.isDismissed = false;
        if (lake.phase === "waiting") lakeScheduleIdle();
      },
      dismiss: () => lakeDismissSession(),
      stepTimeline: (dtSec) => {
        lakeStepSceneTimeline(Math.max(0, Number(dtSec) || 0), lake.freeze >= 0.99 && lake.thaw <= 0);
        if (lake.phase !== "waiting") drawLakeFrame();
        return window.__tablelogLake.state();
      },
      config: () => Object.assign({}, LAKE_CONFIG, {
        scenes: LAKE_IDLE_SCENE_SPECS.map((s) => ({ id: s.id, durationSec: s.durationSec })),
        modKeys: Array.from(LAKE_MOD_KEYS),
      }),
      state: () => ({
        active: lake.phase !== "waiting",
        phase: lake.phase,
        level: lake.freeze,
        freeze: lake.freeze,
        thaw: lake.thaw,
        dim: lake.dim,
        dimMode: lakeIsDimMode(),
        enabled: pref("idleLakeAnim", true),
        sceneId: lake.tl.active ? lake.tl.active.spec.id : null,
        sceneZ: lake.tl.active ? lake.tl.active.zA : null,
        sceneGap: lake.tl.gap,
        idleMs: lakeIdleDelayMs(),
        hasCycled: lake.hasCycled,
      }),
    };
  }

  // 启动
  S.modelSelected = pref("selectedModelId", "asr");
  applyTheme();
  applyFontSize();
  bindUi();
  lakeInit();
  connect();
})();
