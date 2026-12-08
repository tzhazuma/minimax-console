/* MiniMax local console front-end: no framework, no build step. */
"use strict";

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

const STATE_LABEL = {
  online: "在线",
  not_ready: "启动中 / 未就绪",
  service_down: "服务未启动",
  tunnel_down: "隧道未建立",
  unreachable: "不可达",
  checking: "检查中",
};

const KIND_LABEL = { music: "音乐", video: "视频", image: "图像" };

const state = {
  config: null,
  activeTab: "music",
  activeTarget: null,
  currentTaskId: null,
  currentTask: null,
  taskTimer: null,
  status: null,
  profiles: { music: [], video: [], image: [] },
  profileSignature: {},
  refs: { first_frame: null, last_frame: null, reference_image: null },
};

/* ------------------------------------------------------------------ utils */
async function fetchJSON(url, options) {
  const response = await fetch(url, options);
  let data = null;
  try {
    data = await response.json();
  } catch (_) {
    /* non-JSON body */
  }
  if (!response.ok) {
    const detail = data && (data.detail || data.error);
    const message = typeof detail === "string" && detail
      ? detail
      : `${response.status} ${response.statusText}`;
    const error = new Error(message);
    error.status = response.status;
    throw error;
  }
  return data;
}

function formatBytes(bytes) {
  if (!bytes && bytes !== 0) return "";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

function formatClock(timestamp) {
  if (!timestamp) return "";
  const date = new Date(timestamp * 1000);
  const pad = (value) => String(value).padStart(2, "0");
  return `${date.getMonth() + 1}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function fillSelect(element, items, selected) {
  element.innerHTML = "";
  for (const item of items || []) {
    const option = document.createElement("option");
    if (item && typeof item === "object") {
      option.value = item.value;
      option.textContent = item.label;
    } else {
      option.value = String(item);
      option.textContent = String(item);
    }
    element.appendChild(option);
  }
  if (selected !== undefined && selected !== null) element.value = String(selected);
}

function splitList(text) {
  return text.split(/[,\n]/).map((item) => item.trim()).filter(Boolean);
}

/* ------------------------------------------------------------------- init */
document.addEventListener("DOMContentLoaded", init);

async function init() {
  wireTabs();
  wirePrompt();
  wireImageInputs();
  wireSettings();
  wireTunnelRetry();
  wireTargetSwitch();
  wireProfileActions();

  try {
    state.config = await fetchJSON("/api/config");
    applyConfig();
  } catch (error) {
    setSubmitHint(`无法读取配置：${error.message}`);
  }

  renderTab();
  for (const kind of Object.keys(KIND_LABEL)) fetchProfiles(kind);
  refreshStatus();
  refreshHistory();
  setInterval(refreshStatus, 5000);
  setInterval(refreshHistory, 6000);
}

/* ---------------------------------------------------------------- targets */
function wireTargetSwitch() {
  const container = $("#targetSwitch");
  container.addEventListener("click", async (event) => {
    const button = event.target.closest(".target-btn");
    if (!button || button.classList.contains("active")) return;
    const id = button.dataset.target;
    container.classList.add("busy");
    state.switchingTarget = true;
    try {
      await fetchJSON("/api/target", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ id }),
      });
      state.activeTarget = id;
      state.config = await fetchJSON("/api/config");
      applyConfig();
      for (const kind of Object.keys(KIND_LABEL)) fetchProfiles(kind);
      setSubmitHint(`已切换到目标 ${id}，正在建立该主机的 SSH 转发…`);
      refreshStatus();
    } catch (error) {
      setSubmitHint(`切换目标失败：${error.message}`);
    } finally {
      state.switchingTarget = false;
      container.classList.remove("busy");
    }
  });
}

function renderTargets() {
  const container = $("#targetSwitch");
  const targets = state.config?.targets || [];
  state.activeTarget = state.config?.target?.id || state.activeTarget;
  container.innerHTML = '<span class="target-label">目标</span>';
  for (const target of targets) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = `target-btn${target.id === state.activeTarget ? " active" : ""}`;
    button.dataset.target = target.id;
    const ports = target.local_ports ? Object.values(target.local_ports).sort((a, b) => a - b) : [];
    button.textContent = target.label || target.id;
    button.title = [
      target.host || "",
      ports.length ? `本地转发 ${ports.join(" / ")}` : "",
      target.local_port_offset ? `端口偏移 +${target.local_port_offset}` : "",
    ].filter(Boolean).join("\n");
    container.appendChild(button);
  }
}

/* --------------------------------------------------------------- profiles */
async function fetchProfiles(kind) {
  try {
    const data = await fetchJSON(`/api/services/${kind}/profiles`);
    applyProfiles(kind, data.profiles || {}, data.default || "");
  } catch (error) {
    const hint = $(`#${kind}ProfileHint`);
    if (hint) hint.textContent = `无法拉取加载配置：${error.message}`;
  }
}

function applyProfiles(kind, profiles, defaultProfile, loadedProfile) {
  const select = $(`#${kind}Profile`);
  if (!select) return;
  const options = [];
  const order = Object.keys(profiles);
  for (const name of order) {
    const meta = profiles[name] || {};
    const vram = meta.estimated_vram_gb;
    options.push({
      value: name,
      label: `${name}${vram ? ` · 约 ${vram} GB` : ""}${name === defaultProfile ? " · 默认" : ""}`,
      description: meta.description || "",
      gpu_count: meta.gpu_count,
      estimated_vram_gb: vram,
    });
  }
  const signature = JSON.stringify(options.map((item) => item.value));
  if (state.profileSignature[kind] !== signature) {
    const keep = select.value;
    fillSelect(select, options);
    state.profileSignature[kind] = signature;
    state.profiles[kind] = options;
    const preferred = [keep, loadedProfile, defaultProfile].find(
      (value) => value && options.some((item) => item.value === value));
    if (preferred) select.value = preferred;
    updateProfileDesc(kind);
    return;
  }
  // The list is unchanged; only refresh labels (vram estimates may move).
  state.profiles[kind] = options;
  for (const option of Array.from(select.options)) {
    const meta = options.find((item) => item.value === option.value);
    if (meta) option.textContent = meta.label;
  }
  if (loadedProfile && select.value !== loadedProfile && select.dataset.userPicked !== "1") {
    select.value = loadedProfile;
  }
  updateProfileDesc(kind);
}

function updateProfileDesc(kind) {
  const select = $(`#${kind}Profile`);
  const desc = $(`#${kind}ProfileDesc`);
  if (!select || !desc) return;
  const meta = state.profiles[kind].find((item) => item.value === select.value);
  desc.textContent = meta?.description || "";
  const hint = $(`#${kind}ProfileHint`);
  if (hint && state.profiles[kind].length) {
    hint.textContent = `${state.profiles[kind].length} 个可用配置，来自路由器 /api/profiles`;
  }
}

function selectedProfile(kind) {
  return $(`#${kind}Profile`)?.value || "";
}

function wireProfileActions() {
  for (const kind of Object.keys(KIND_LABEL)) {
    const select = $(`#${kind}Profile`);
    if (select) {
      select.addEventListener("change", () => {
        select.dataset.userPicked = "1";
        updateProfileDesc(kind);
      });
    }
  }
  $$("[data-load]").forEach((button) => {
    button.addEventListener("click", () => routerAction(button.dataset.load, "load"));
  });
  $$("[data-unload]").forEach((button) => {
    button.addEventListener("click", () => routerAction(button.dataset.unload, "unload"));
  });
}

async function routerAction(kind, action) {
  const message = $(`[data-loadmsg="${kind}"]`);
  const profile = selectedProfile(kind);
  if (action === "load") {
    const meta = state.profiles[kind].find((item) => item.value === profile);
    const cost = meta?.estimated_vram_gb ? `约 ${meta.estimated_vram_gb} GB 显存` : "显存";
    if (!window.confirm(`预加载 ${KIND_LABEL[kind]}（${profile || "默认配置"}）会占用${cost}，确定继续？`)) {
      return;
    }
  }
  if (message) message.textContent = action === "load" ? "加载中…（可能需要数分钟）" : "卸载中…";
  try {
    const body = action === "load" && profile ? { profile } : {};
    await fetchJSON(`/api/services/${kind}/${action}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (message) message.textContent = action === "load" ? "已加载" : "已卸载";
  } catch (error) {
    if (message) message.textContent = `失败：${error.message}`;
  }
  refreshStatus();
}

function applyConfig() {
  const services = state.config.services || {};
  const music = services.music || {};
  const video = services.video || {};
  const image = services.image || {};

  fillSelect($("#musicDuration"), music.options?.durations || [10, 30, 60],
    music.options?.default_duration);
  fillSelect($("#videoDuration"), video.options?.durations || [4, 6, 8, 10, 15],
    video.options?.default_duration);
  fillSelect($("#videoAspect"), video.options?.aspect_ratios || ["16:9", "9:16", "1:1"],
    video.options?.default_aspect_ratio);
  fillSelect($("#videoFps"), video.options?.fps_choices || [16, 24, 30],
    video.options?.default_fps);
  fillSelect($("#videoResolution"),
    video.options?.resolutions || [{ value: "768p", label: "768p" }],
    video.options?.default_resolution);
  fillSelect($("#imageResolution"), image.options?.resolutions || [{ value: "1024x1024", label: "1024 x 1024" }],
    image.options?.default_resolution);
  fillSelect($("#imageAspect"), image.options?.aspect_ratios || ["1:1", "16:9", "9:16"],
    image.options?.default_aspect_ratio);

  const serviceSelect = $("#settingsService");
  serviceSelect.innerHTML = "";
  for (const [name, service] of Object.entries(services)) {
    const option = document.createElement("option");
    option.value = name;
    option.textContent = service.label || name;
    serviceSelect.appendChild(option);
  }
  state.settingsService = serviceSelect.value;
  populateSettings();
  renderTargets();
}

/* ------------------------------------------------------------------- tabs */
function wireTabs() {
  $$(".tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      state.activeTab = tab.dataset.tab;
      renderTab();
    });
  });
}

function renderTab() {
  $$(".tab").forEach((tab) => tab.classList.toggle("active", tab.dataset.tab === state.activeTab));
  $$(".tab-fields").forEach((block) => {
    block.classList.toggle("hidden", block.dataset.for !== state.activeTab);
  });
  const service = state.config?.services?.[state.activeTab];
  const hint = service?.options?.prompt_hint || "";
  $("#prompt").placeholder = hint || "描述你想生成的内容…";
  $("#promptHint").textContent = service?.label || "";
  updateSubmitHint();
}

function updateSubmitHint() {
  const service = state.config?.services?.[state.activeTab];
  if (!service) return;
  const status = state.status?.services?.[state.activeTab];
  const base = service.effective_base_url || "";
  const target = state.config?.target?.id || state.activeTarget || "";
  const router = status?.router;
  const load = router?.available
    ? (router.loaded ? `已加载 ${router.profile || ""}` : "未加载，提交时按需唤醒")
    : "";
  const profile = selectedProfile(state.activeTab);
  if (status && status.state !== "online") {
    setSubmitHint(`当前离线（${STATE_LABEL[status.state] || status.state}），提交会返回明确错误。`);
    return;
  }
  setSubmitHint([
    `目标 ${target}`,
    `${service.label}`,
    base,
    profile ? `加载配置 ${profile}` : "",
    load,
  ].filter(Boolean).join(" · "));
}

function setSubmitHint(text) {
  $("#submitHint").textContent = text;
}

/* ---------------------------------------------------------------- prompt */
function wirePrompt() {
  const prompt = $("#prompt");
  prompt.addEventListener("input", () => {
    $("#promptCount").textContent = `${prompt.value.length} 字`;
  });
  prompt.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || event.shiftKey) return;
    if (event.isComposing || event.keyCode === 229) return;
    event.preventDefault();
    $("#genForm").requestSubmit();
  });
  $("#genForm").addEventListener("submit", submitGeneration);
}

/* ------------------------------------------------------------ image refs */
function wireImageInputs() {
  bindImageInput("videoFirstFrame", "videoFirstFrameThumb", "videoFirstFrameClear", "first_frame");
  bindImageInput("videoLastFrame", "videoLastFrameThumb", "videoLastFrameClear", "last_frame");
  bindImageInput("imageReference", "imageReferenceThumb", "imageReferenceClear", "reference_image");
}

function bindImageInput(inputId, thumbId, clearId, key) {
  const input = $(`#${inputId}`);
  const thumb = $(`#${thumbId}`);
  const clear = $(`#${clearId}`);
  const img = thumb.querySelector("img");

  input.addEventListener("change", () => {
    const file = input.files && input.files[0];
    if (!file) return;
    if (file.size > 12 * 1024 * 1024) {
      setSubmitHint(`图片过大（${formatBytes(file.size)}），上限 12 MB。`);
      input.value = "";
      return;
    }
    const reader = new FileReader();
    reader.onload = () => {
      state.refs[key] = { dataUrl: reader.result, name: file.name, size: file.size };
      img.src = reader.result;
      thumb.classList.remove("hidden");
      clear.classList.remove("hidden");
    };
    reader.readAsDataURL(file);
  });

  clear.addEventListener("click", () => {
    state.refs[key] = null;
    input.value = "";
    img.removeAttribute("src");
    thumb.classList.add("hidden");
    clear.classList.add("hidden");
  });
}

/* -------------------------------------------------------------- generate */
function buildRequestBody() {
  const kind = state.activeTab;
  const service = state.config.services[kind];
  const body = {
    kind,
    prompt: $("#prompt").value.trim(),
  };
  const profile = selectedProfile(kind);
  if (profile) body.load_profile = profile;
  if (state.activeTarget) body.target = state.activeTarget;
  const negative = $("#negativePrompt").value.trim();
  if (negative) body.negative_prompt = negative;

  if (kind === "music") {
    body.duration = Number($("#musicDuration").value);
    const style = $("#musicStyle").value.trim();
    if (style) body.style = style;
    const lyrics = $("#musicLyrics").value.trim();
    if (lyrics && lyrics !== "[instrumental]") body.lyrics = lyrics;
  } else if (kind === "video") {
    body.duration = Number($("#videoDuration").value);
    body.aspect_ratio = $("#videoAspect").value;
    body.fps = Number($("#videoFps").value);
    body.resolution = $("#videoResolution").value || service.options?.default_resolution || "768p";
    if (state.refs.first_frame) body.first_frame = state.refs.first_frame.dataUrl;
    if (state.refs.last_frame) body.last_frame = state.refs.last_frame.dataUrl;
  } else if (kind === "image") {
    body.resolution = $("#imageResolution").value;
    body.aspect_ratio = $("#imageAspect").value;
    if (state.refs.reference_image) body.reference_image = state.refs.reference_image.dataUrl;
  }
  return body;
}

async function submitGeneration(event) {
  event.preventDefault();
  if (state.currentTask && (state.currentTask.status === "queued" || state.currentTask.status === "running")) {
    setSubmitHint("已有任务在运行，请等待完成或查看历史。");
    return;
  }
  const body = buildRequestBody();
  if (!body.prompt) {
    setSubmitHint("提示词不能为空。");
    $("#prompt").focus();
    return;
  }
  setSubmitBusy(true);
  try {
    const result = await fetchJSON("/api/generate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    renderTask(result.task);
    watchTask(result.task_id);
    refreshHistory();
  } catch (error) {
    renderFailureLocal(error.message);
    setSubmitBusy(false);
  }
}

function setSubmitBusy(busy) {
  const button = $("#submitBtn");
  button.disabled = busy;
  button.textContent = busy ? "生成中…" : "开始生成";
}

function renderFailureLocal(message) {
  const card = $("#taskCard");
  card.classList.add("has-error");
  $("#taskPhase").textContent = "提交失败";
  $("#taskStatus").textContent = "failed";
  $("#taskStatus").className = "pill failed";
  $("#progressBar").style.width = "0%";
  $("#taskMeta").textContent = "";
  const errorBox = $("#taskError");
  errorBox.textContent = message;
  errorBox.classList.remove("hidden");
}

/* ------------------------------------------------------------------ tasks */
function watchTask(taskId) {
  clearTimeout(state.taskTimer);
  state.currentTaskId = taskId;
  setSubmitBusy(true);

  const tick = async () => {
    try {
      const task = await fetchJSON(`/api/tasks/${taskId}`);
      renderTask(task);
      if (task.status === "succeeded" || task.status === "failed") {
        setSubmitBusy(false);
        refreshHistory();
        return;
      }
    } catch (error) {
      renderFailureLocal(`查询任务失败：${error.message}`);
      if (error.status === 404) {
        setSubmitBusy(false);
        return;
      }
    }
    state.taskTimer = setTimeout(tick, 1500);
  };
  tick();
}

function renderTask(task) {
  state.currentTask = task;
  state.currentTaskId = task.id;
  const statusClass = ["queued", "running", "succeeded", "failed"].includes(task.status)
    ? task.status : "queued";
  $("#taskPhase").textContent = `${KIND_LABEL[task.kind] || task.kind} · ${task.phase || task.status}`;
  const pill = $("#taskStatus");
  pill.textContent = task.status;
  pill.className = `pill ${statusClass}`;
  $("#progressBar").style.width = `${Math.round((task.progress || 0) * 100)}%`;

  const meta = [];
  meta.push(`任务 <code>${task.id}</code>`);
  if (task.elapsed !== undefined) meta.push(`已用 ${task.elapsed}s`);
  if (task.remote_http_status) meta.push(`HTTP ${task.remote_http_status}`);
  if (task.params?.duration) meta.push(`时长 ${task.params.duration}s`);
  if (task.params?.aspect_ratio) meta.push(`比例 ${task.params.aspect_ratio}`);
  if (task.params?.resolution) meta.push(`分辨率 ${task.params.resolution}`);
  if (task.params?.fps) meta.push(`帧率 ${task.params.fps}fps`);
  if (task.params?.style) meta.push(`风格：${task.params.style}`);
  if (task.params?.prompt) meta.push(`提示：${task.params.prompt}`);
  $("#taskMeta").innerHTML = meta.join(" · ");

  const errorBox = $("#taskError");
  if (task.error) {
    errorBox.textContent = task.error;
    errorBox.classList.remove("hidden");
  } else {
    errorBox.classList.add("hidden");
  }

  if (task.status === "succeeded") showPreview(task);
}

function showPreview(task) {
  const preview = $("#preview");
  preview.innerHTML = "";
  preview.classList.remove("empty");
  if (!task.file) {
    preview.innerHTML = '<p class="hint">任务成功但没有产物文件。</p>';
    return;
  }
  const wrap = document.createElement("div");
  wrap.className = "media-wrap";
  const source = task.file.url;
  if (task.kind === "music") {
    const audio = document.createElement("audio");
    audio.controls = true;
    audio.preload = "metadata";
    audio.src = source;
    wrap.appendChild(audio);
  } else if (task.kind === "video") {
    const video = document.createElement("video");
    video.controls = true;
    video.playsInline = true;
    video.preload = "metadata";
    video.src = source;
    wrap.appendChild(video);
  } else if (task.kind === "image") {
    const image = document.createElement("img");
    image.src = source;
    image.alt = task.params?.prompt || "生成图像";
    wrap.appendChild(image);
  }
  const caption = document.createElement("div");
  caption.className = "caption";
  caption.textContent = `${task.file.mime} · ${formatBytes(task.file.size)} · ${task.elapsed ?? "?"}s`;
  wrap.appendChild(caption);
  preview.appendChild(wrap);

  const download = $("#downloadLink");
  download.href = source;
  download.download = task.file.name;
  download.classList.remove("hidden");
}

/* ---------------------------------------------------------------- history */
async function refreshHistory() {
  try {
    const data = await fetchJSON("/api/tasks?limit=60");
    renderHistory(data.tasks || []);
  } catch (_) {
    /* console offline: keep the old list */
  }
}

function renderHistory(tasks) {
  const container = $("#history");
  $("#historyCount").textContent = `${tasks.length} 条`;
  container.innerHTML = "";
  if (!tasks.length) {
    container.innerHTML = '<p class="hint">暂无历史记录。</p>';
    return;
  }
  for (const task of tasks) {
    const card = document.createElement("article");
    card.className = "history-card";
    card.dataset.taskId = task.id;
    const top = document.createElement("div");
    top.className = "hc-top";
    const tag = document.createElement("span");
    tag.className = "kind-tag";
    tag.textContent = KIND_LABEL[task.kind] || task.kind;
    const time = document.createElement("span");
    time.className = "hc-time";
    time.textContent = formatClock(task.created_at);
    top.append(tag, time);

    const prompt = document.createElement("div");
    prompt.className = "hc-prompt";
    prompt.textContent = task.params?.prompt || "(无提示词)";

    const foot = document.createElement("div");
    foot.className = "hc-foot";
    const status = document.createElement("span");
    status.textContent = task.error ? "失败" : (task.status === "succeeded" ? "完成" : task.phase || task.status);
    const extra = document.createElement("span");
    extra.textContent = task.file ? formatBytes(task.file.size) : (task.elapsed ? `${task.elapsed}s` : "");
    foot.append(status, extra);

    card.append(top, prompt, foot);
    card.addEventListener("click", () => openHistoryTask(task));
    container.appendChild(card);
  }
}

function openHistoryTask(task) {
  if (task.status === "queued" || task.status === "running") {
    watchTask(task.id);
  }
  renderTask(task);
  if (task.status === "failed") {
    setSubmitHint("该历史任务失败，错误信息见左侧任务卡片。");
  }
}

/* ----------------------------------------------------------------- status */
async function refreshStatus() {
  try {
    const payload = await fetchJSON("/api/status");
    state.status = payload;
    renderStatus(payload);
    updateSubmitHint();
  } catch (error) {
    for (const card of $$(".status-card[data-service]")) {
      const dot = card.querySelector(".dot");
      dot.className = "dot unreachable";
      card.querySelector(".status-detail").textContent = "控制台后端不可达";
    }
    $("#tunnelDot").className = "dot unreachable";
    $("#tunnelDetail").textContent = "控制台后端不可达";
  }
}

function formatGpus(gpus) {
  if (!Array.isArray(gpus) || !gpus.length) return "";
  const indexes = gpus.map((item) => {
    if (typeof item === "number" || typeof item === "string") return String(item);
    if (item && typeof item === "object") {
      const index = item.index ?? item.id ?? item.gpu;
      return index === undefined ? "" : String(index);
    }
    return "";
  }).filter((value) => value !== "");
  return indexes.length ? `${indexes.length} 卡（GPU ${indexes.join(",")}）` : `${gpus.length} 卡`;
}

function routerText(router) {
  if (!router || !router.available) {
    const reason = router && router.error ? `（${router.error}）` : "";
    return `按需加载：状态不可读${reason}`;
  }
  if (router.loaded) {
    const parts = ["已加载", router.profile || router.default_profile || "?"];
    const gpus = formatGpus(router.gpus);
    if (gpus) parts.push(gpus);
    if (router.gpu_free_mib) parts.push(`空闲 ${(router.gpu_free_mib / 1024).toFixed(1)} GB`);
    if (router.gpu_used_mib) parts.push(`占用 ${(router.gpu_used_mib / 1024).toFixed(1)} GB`);
    if (router.uptime_s !== null && router.uptime_s !== undefined) {
      parts.push(`已运行 ${Math.round(router.uptime_s)}s`);
    }
    return parts.join(" · ");
  }
  const parts = ["未加载（按需唤醒，不占显存）"];
  if (router.idle_for_s !== null && router.idle_for_s !== undefined) {
    parts.push(`已空闲 ${Math.round(router.idle_for_s)}s`);
  }
  if (router.idle_timeout_s) parts.push(`闲置 ${Math.round(router.idle_timeout_s)}s 自动卸载`);
  if (router.last_error) parts.push(`上次错误：${router.last_error}`);
  return parts.join(" · ");
}

function renderStatus(payload) {
  const services = payload.services || {};
  for (const [name, service] of Object.entries(services)) {
    const card = document.querySelector(`.status-card[data-service="${name}"]`);
    if (!card) continue;
    const dot = card.querySelector(".dot");
    dot.className = `dot ${service.state}`;
    const detail = card.querySelector(".status-detail");
    if (service.state === "online") {
      const latency = service.latency_ms !== null && service.latency_ms !== undefined
        ? ` · ${service.latency_ms} ms` : "";
      detail.textContent = `在线${latency}`;
    } else {
      detail.textContent = STATE_LABEL[service.state] || service.state;
    }

    const router = service.router || null;
    const routerLine = card.querySelector(".status-router");
    if (routerLine) {
      routerLine.textContent = routerText(router);
      routerLine.classList.toggle("loaded", Boolean(router && router.loaded));
    }
    if (router && router.available && router.profiles) {
      applyProfiles(name, router.profiles, router.default_profile, router.profile);
    }

    card.title = [
      STATE_LABEL[service.state] || service.state,
      service.note || "",
      `本地 ${service.effective_base_url}`,
      `路径 ${(service.generate_paths || []).join(", ")}`,
      router && router.available ? routerText(router) : "",
      router && router.model_id ? `模型 ${router.model_id}` : "",
      router && router.backend_port ? `后端端口 ${router.backend_port}` : "",
    ].filter(Boolean).join("\n");
  }

  const tunnel = payload.tunnel || {};
  const dot = $("#tunnelDot");
  const detail = $("#tunnelDetail");
  const forwards = tunnel.forwards || [];
  const upCount = forwards.filter((item) => item.up).length;
  if (tunnel.up) {
    dot.className = "dot online";
    const mapped = forwards.map((item) => `${item.local_port}→${item.remote_port}`).join("，");
    const daemon = tunnel.daemon?.running ? " · 守护进程在线" : "";
    detail.textContent = `${upCount}/${forwards.length} 转发 · ${mapped}${daemon}`;
  } else {
    dot.className = "dot tunnel_down";
    detail.textContent = tunnel.process_running ? "SSH 进程在，转发未就绪" : "未建立";
  }
  const card = $(".tunnel-card");
  if (card) {
    card.title = [
      `远程 ${tunnel.target_label || ""} ${tunnel.remote || ""}`,
      tunnel.up ? `转发：${forwards.map((f) => `127.0.0.1:${f.local_port} -> ${f.remote_port}`).join("; ")}` : "",
      tunnel.last_error || "",
      tunnel.log_dir ? `日志：${tunnel.log_dir}` : "",
    ].filter(Boolean).join("\n");
  }
  if (payload.targets && !state.switchingTarget) {
    state.activeTarget = payload.target?.id || state.activeTarget;
  }
}

async function wireTunnelRetry() {
  const button = $("#tunnelRetry");
  button.addEventListener("click", async () => {
    button.disabled = true;
    button.textContent = "连接中…";
    $("#tunnelDetail").textContent = "正在建立 SSH 隧道…";
    try {
      await fetchJSON("/api/tunnel/ensure", { method: "POST" });
    } catch (error) {
      $("#tunnelDetail").textContent = `隧道建立失败：${error.message}`;
    }
    button.disabled = false;
    button.textContent = "重连";
    refreshStatus();
  });
}

/* --------------------------------------------------------------- settings */
function wireSettings() {
  const dialog = $("#settingsDialog");
  $("#settingsBtn").addEventListener("click", () => {
    if (!state.config) return;
    state.settingsService = $("#settingsService").value || "music";
    populateSettings();
    dialog.showModal();
  });
  $("#settingsClose").addEventListener("click", () => dialog.close());
  $("#settingsService").addEventListener("change", () => {
    state.settingsService = $("#settingsService").value;
    populateSettings();
  });
  $("#settingsSave").addEventListener("click", saveSettings);
}

function populateSettings() {
  const service = state.config?.services?.[state.settingsService];
  if (!service) return;
  $("#settingsBaseUrl").value = service.base_url || "";
  $("#settingsTimeout").value = service.timeout || 600;
  $("#settingsHealthPaths").value = (service.health_paths || []).join(", ");
  $("#settingsGeneratePaths").value = (service.generate_paths || []).join(", ");
  $("#settingsResponseType").value = service.response_type || "auto";
  $("#settingsTemplate").value = JSON.stringify(service.payload_template || {}, null, 2);
  $("#settingsStatus").textContent = `生效地址：${service.effective_base_url}`;
}

async function saveSettings() {
  const status = $("#settingsStatus");
  let template;
  try {
    template = JSON.parse($("#settingsTemplate").value);
  } catch (error) {
    status.textContent = `模板不是合法 JSON：${error.message}`;
    return;
  }
  const body = {
    base_url: $("#settingsBaseUrl").value.trim(),
    timeout: Number($("#settingsTimeout").value),
    health_paths: splitList($("#settingsHealthPaths").value),
    generate_paths: splitList($("#settingsGeneratePaths").value),
    response_type: $("#settingsResponseType").value,
    payload_template: template,
  };
  status.textContent = "保存中…";
  try {
    await fetchJSON(`/api/services/${state.settingsService}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    state.config = await fetchJSON("/api/config");
    applyConfig();
    state.settingsService = $("#settingsService").value;
    populateSettings();
    status.textContent = "已保存并生效。";
    refreshStatus();
  } catch (error) {
    status.textContent = `保存失败：${error.message}`;
  }
}
