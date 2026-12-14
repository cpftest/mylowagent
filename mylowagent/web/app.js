/* MyLowAgent 前端：SSE 实时任务树 + 日志 + 统计 */
"use strict";

const $ = (id) => document.getElementById(id);
const LAST_RUN = "mylowagent.lastRun";
const PREFS = "mylowagent.prefs";
const CUSTOM_MODEL = "__custom__";

const STATUS_LABEL = {
  pending: "等待中",
  planning: "规划中",
  running: "执行中",
  done: "已完成",
  failed: "失败",
  cancelled: "已取消",
};

const RUN_LABEL = {
  idle: "空闲",
  pending: "排队中",
  running: "执行中",
  planning: "规划中",
  completed: "已完成",
  failed: "失败",
  cancelled: "已取消",
};

const LOG_LABEL = {
  info: "INFO",
  plan: "PLAN",
  run: "RUN",
  model: "MODEL",
  action: "CALL",
  tool: "TOOL",
  verify: "VERIFY",
  success: "OK",
  warn: "WARN",
  error: "ERR",
};

let state = freshState();

function freshState() {
  return {
    runId: null,
    es: null,
    nodes: {},
    rootId: null,
    collapsed: new Set(),
    seq: 0,
    run: null,
    stats: { llm_calls: 0, tokens_in: 0, tokens_out: 0, tool_calls: 0 },
    progress: { percent: 0, done: 0, total: 0, failed: 0, nodes: 0 },
    startedAt: null,
    finishedAt: null,
    finished: false,
    timer: null,
    streamText: "",
    streamNodeId: null,
    streaming: false,
    silent: false,
    logLines: 0,
    autoScrollLog: true,
  };
}

/* ------------------------------------------------------------------ 启动 */
document.addEventListener("DOMContentLoaded", () => {
  bindEvents();
  loadPrefs();
  loadInfo();
  const params = new URLSearchParams(location.search);
  const runFromUrl = params.get("run");
  const last = runFromUrl || localStorage.getItem(LAST_RUN);
  if (runFromUrl) history.replaceState(null, "", location.pathname);
  if (last) attachRun(last);
  renderAll();
});

function bindEvents() {
  $("runForm").addEventListener("submit", (event) => {
    event.preventDefault();
    startRun();
  });
  $("cancelBtn").addEventListener("click", cancelRun);

  for (const id of ["optDepth", "optActions", "optShell", "optHost", "optModel"]) {
    $(id).addEventListener("change", savePrefs);
  }
  $("modelSelect").addEventListener("change", onModelSelectChange);

  $("optHost").addEventListener("input", () => {
    updateModelChip();
    scheduleModels(700);
    scheduleHealth(900);
  });
  $("optModel").addEventListener("input", () => {
    updateModelChip();
    scheduleHealth(800);
  });
  $("refreshModels").addEventListener("click", () => {
    savePrefs();
    refreshModels();
    loadHealth();
  });

  $("log").addEventListener("scroll", () => {
    const el = $("log");
    state.autoScrollLog = el.scrollHeight - el.scrollTop - el.clientHeight < 40;
  });

  $("tree").addEventListener("click", (event) => {
    const button = event.target.closest(".chev");
    if (!button || button.classList.contains("hidden")) return;
    const id = button.dataset.id;
    if (!id) return;
    if (state.collapsed.has(id)) state.collapsed.delete(id);
    else state.collapsed.add(id);
    renderTree();
  });

  window.addEventListener("beforeunload", () => closeStream());
}

function loadPrefs() {
  try {
    const prefs = JSON.parse(localStorage.getItem(PREFS) || "{}");
    if (prefs.depth) $("optDepth").value = prefs.depth;
    if (prefs.actions) $("optActions").value = prefs.actions;
    if (typeof prefs.shell === "boolean") $("optShell").checked = prefs.shell;
    if (typeof prefs.host === "string" && prefs.host) $("optHost").value = prefs.host;
    if (typeof prefs.model === "string" && prefs.model) $("optModel").value = prefs.model;
    syncModelSelect();
  } catch (_) { /* ignore */ }
}

function savePrefs() {
  localStorage.setItem(PREFS, JSON.stringify({
    depth: $("optDepth").value,
    actions: $("optActions").value,
    shell: $("optShell").checked,
    host: $("optHost").value.trim(),
    model: $("optModel").value.trim(),
  }));
}

async function loadInfo() {
  try {
    const res = await fetch("/api/info");
    if (!res.ok) throw new Error("无法读取配置");
    const info = await res.json();
    if (!localStorage.getItem(PREFS)) {
      $("optDepth").value = info.max_depth;
      $("optActions").value = info.max_actions;
      $("optShell").checked = !!info.allow_shell;
    }
    if (!$("optHost").value.trim()) $("optHost").value = info.host;
    if (!$("optModel").value.trim()) $("optModel").value = info.model;
    $("modelChip").title = `工作目录：${info.workspace}`;
    updateModelChip();
    refreshModels({ silent: true });
    loadHealth();
  } catch (err) {
    syncModelSelect();
    updateModelChip();
    toast(err.message || "无法连接本地服务");
    loadHealth();
  }
}

function updateModelChip() {
  const host = ($("optHost").value || "").trim().replace(/^https?:\/\//, "").replace(/\/+$/, "");
  const model = ($("optModel").value || "").trim() || "未选择模型";
  $("modelChip").textContent = host ? `${model} @ ${host}` : model;
}

function syncModelSelect() {
  const select = $("modelSelect");
  const input = $("optModel");
  const value = input.value.trim();
  const known = Array.from(select.options).some(
    (option) => option.value === value && option.value !== CUSTOM_MODEL
  );
  if (known) {
    select.value = value;
    input.hidden = true;
  } else {
    select.value = CUSTOM_MODEL;
    input.hidden = false;
  }
}

function onModelSelectChange() {
  const select = $("modelSelect");
  const input = $("optModel");
  if (select.value === CUSTOM_MODEL) {
    input.hidden = false;
    input.focus();
  } else {
    input.value = select.value;
    input.hidden = true;
  }
  updateModelChip();
  savePrefs();
  loadHealth();
}

let modelsRequested = 0;
let modelsTimer = null;
let healthTimer = null;
let healthRequested = 0;

function scheduleModels(delay) {
  if (modelsTimer) clearTimeout(modelsTimer);
  modelsTimer = setTimeout(() => refreshModels({ silent: true }), delay);
}

function scheduleHealth(delay) {
  if (healthTimer) clearTimeout(healthTimer);
  healthTimer = setTimeout(loadHealth, delay);
}

async function refreshModels(options = {}) {
  const host = $("optHost").value.trim();
  const hint = $("modelHint");
  const button = $("refreshModels");
  const requestId = ++modelsRequested;

  hint.className = "model-hint";
  hint.textContent = "正在获取模型列表…";
  if (!options.silent) button.disabled = true;

  try {
    const res = await fetch(`/api/models?host=${encodeURIComponent(host)}`);
    const data = await res.json().catch(() => ({}));
    if (requestId !== modelsRequested) return;
    if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`);

    if (data.host) $("optHost").value = data.host;
    const models = Array.isArray(data.models) ? data.models : [];
    const select = $("modelSelect");
    const custom = document.createElement("option");
    custom.value = CUSTOM_MODEL;
    custom.textContent = "自定义 / 手动输入…";
    select.textContent = "";
    select.appendChild(custom);
    for (const name of models) {
      const option = document.createElement("option");
      option.value = name;
      option.textContent = name;
      select.appendChild(option);
    }

    if (models.length) {
      hint.className = "model-hint ok";
      hint.textContent = `已发现 ${models.length} 个模型：可在下拉中选择，也可选“自定义”手动输入。`;
      if (!$("optModel").value.trim()) $("optModel").value = models[0];
    } else {
      hint.className = "model-hint warn";
      hint.textContent = "该服务没有返回模型，请选择“自定义”并手动输入模型名。";
    }
    syncModelSelect();
    updateModelChip();
    savePrefs();
  } catch (err) {
    if (requestId !== modelsRequested) return;
    hint.className = "model-hint error";
    hint.textContent = `无法获取模型列表：${err.message || err}。仍可手动输入模型名。`;
  } finally {
    if (requestId === modelsRequested) button.disabled = $("runBtn").disabled;
  }
}

async function loadHealth() {
  const box = $("health");
  const host = $("optHost").value.trim();
  const model = $("optModel").value.trim();
  const query = new URLSearchParams();
  if (host) query.set("host", host);
  if (model) query.set("model", model);
  const requestId = ++healthRequested;
  const label = box.querySelector("span");
  box.className = "health";
  label.textContent = "检测中…";
  try {
    const res = await fetch(`/api/health?${query.toString()}`);
    const health = await res.json();
    if (requestId !== healthRequested) return;
    if (health.ok && health.model_present) {
      box.className = "health ok";
      label.textContent = "模型可用";
      box.title = `${health.host} · 模型 ${health.model}`;
    } else if (health.ok) {
      box.className = "health bad";
      label.textContent = "模型未找到";
      box.title = `服务在线，但没有 ${health.model}。可用模型：${(health.models || []).join(", ")}`;
    } else {
      box.className = "health bad";
      label.textContent = "服务不可达";
      box.title = health.error || "";
    }
  } catch (err) {
    if (requestId !== healthRequested) return;
    box.className = "health bad";
    label.textContent = "无法检测服务";
    box.title = String(err);
  }
}

/* ------------------------------------------------------------------ 运行控制 */
async function startRun() {
  if (state.runId && !state.finished) {
    toast("当前任务还在执行，请先等待或点击停止");
    return;
  }
  const task = $("taskInput").value.trim();
  if (!task) {
    toast("请先描述要完成的任务");
    $("taskInput").focus();
    return;
  }
  const host = $("optHost").value.trim();
  const model = $("optModel").value.trim();
  if (!host) {
    toast("请填写模型服务地址，例如 http://192.168.3.39:11434");
    $("optHost").focus();
    return;
  }
  if (!model) {
    toast("请选择或手动输入模型名称");
    $("optModel").focus();
    return;
  }

  closeStream();
  state = freshState();
  clearLog();
  clearStream();
  renderAll();
  setBusy(true);
  $("runStatus").className = "pill planning";
  $("runStatus").textContent = "提交中";
  $("runPhase").textContent = "正在创建运行…";

  const payload = {
    task,
    options: {
      max_depth: Number($("optDepth").value) || 3,
      max_actions: Number($("optActions").value) || 8,
      allow_shell: $("optShell").checked,
      ollama_host: host,
      model,
    },
  };

  try {
    const res = await fetch("/api/runs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || `启动失败（HTTP ${res.status}）`);
    const snap = data.snapshot;
    state.runId = data.run_id;
    localStorage.setItem(LAST_RUN, state.runId);
    applySnapshot(snap);
    connect(state.runId, 0);
  } catch (err) {
    setBusy(false);
    $("runStatus").className = "pill failed";
    $("runStatus").textContent = "启动失败";
    $("runPhase").textContent = err.message;
    toast(err.message || "启动失败");
  }
}

async function cancelRun() {
  if (!state.runId || state.finished) return;
  $("cancelBtn").disabled = true;
  $("cancelBtn").textContent = "正在停止…";
  try {
    const res = await fetch(`/api/runs/${state.runId}/cancel`, { method: "POST" });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || "取消失败");
    $("runPhase").textContent = "已发送停止请求，等待当前步骤中断…";
  } catch (err) {
    $("cancelBtn").disabled = false;
    $("cancelBtn").textContent = "停止";
    toast(err.message || "取消失败");
  }
}

async function attachRun(runId) {
  closeStream();
  state = freshState();
  state.runId = runId;
  clearLog();
  clearStream();
  renderAll();
  try {
    const res = await fetch(`/api/runs/${runId}`);
    if (!res.ok) throw new Error("运行记录已不存在");
    const snap = await res.json();
    applySnapshot(snap);
    state.silent = state.finished;
    connect(runId, 0);
    if (state.finished) {
      $("runPhase").textContent = snap.summary || snap.phase || "";
    }
  } catch (_) {
    localStorage.removeItem(LAST_RUN);
    state = freshState();
    clearLog();
    clearStream();
    renderAll();
  }
}

/* ------------------------------------------------------------------ SSE */
function connect(runId, after) {
  closeStream();
  const source = new EventSource(`/api/runs/${runId}/events?after=${after || 0}`);
  state.es = source;
  source.onmessage = (event) => {
    let payload;
    try {
      payload = JSON.parse(event.data);
    } catch (_) {
      return;
    }
    if (typeof payload.seq === "number") state.seq = payload.seq;
    handleEvent(payload);
  };
  source.onerror = () => {
    if (state.finished || !state.es) return;
    $("runPhase").textContent = "连接中断，浏览器正在自动重连…";
  };
}

function closeStream() {
  if (state && state.es) {
    state.es.close();
    state.es = null;
  }
  stopTimer();
}

function handleEvent(event) {
  switch (event.type) {
    case "run":
      applyRunEvent(event);
      break;
    case "node":
      if (event.node && event.node.id) {
        state.nodes[event.node.id] = event.node;
        if (!state.rootId && event.node.parent === null) state.rootId = event.node.id;
        renderTree();
        renderProgress();
        renderStats();
      }
      break;
    case "stats":
      if (event.stats) state.stats = event.stats;
      renderStats();
      renderProgress();
      break;
    case "log":
      appendLog(event);
      break;
    case "token":
      handleToken(event);
      break;
    case "done":
      handleDone(event);
      break;
    default:
      break;
  }
}

function applyRunEvent(event) {
  state.run = state.run || {};
  state.run.status = event.status;
  state.run.phase = event.phase;
  if (event.summary !== undefined) state.run.summary = event.summary;
  if (event.stats) state.stats = event.stats;
  if (!state.startedAt && state.runId) state.startedAt = Date.now() / 1000;
  renderRunBar();
  renderProgress();
  renderStats();
}

function handleDone(event) {
  state.finished = true;
  state.finishedAt = event.elapsed ? state.startedAt + event.elapsed : Date.now() / 1000;
  state.run = state.run || {};
  state.run.status = event.status;
  state.run.summary = event.summary || "";
  if (event.stats) state.stats = event.stats;
  setBusy(false);
  stopTimer();
  renderAll();
  $("runPhase").textContent = event.summary || RUN_LABEL[event.status] || "运行结束";
  const elapsed = event.elapsed != null ? `，用时 ${fmtDuration(event.elapsed)}` : "";
  if (!state.silent) {
    if (event.status === "completed") {
      toast(`任务完成${elapsed}`, "ok");
    } else if (event.status === "failed") {
      toast(`任务失败${elapsed}${event.summary ? "：" + event.summary : ""}`);
    } else if (event.status === "cancelled") {
      toast("运行已取消", "warn");
    }
  }
  const source = state.es;
  state.es = null;
  if (source) setTimeout(() => source.close(), 200);
}

function handleToken(event) {
  const node = state.nodes[event.node_id];
  if (event.reset) {
    state.streamText = "";
    state.streamNodeId = event.node_id;
    state.streaming = true;
  } else if (event.node_id && state.streamNodeId !== event.node_id) {
    state.streamText = "";
    state.streamNodeId = event.node_id;
    state.streaming = true;
  }
  state.streamText += event.text || "";
  if (state.streamText.length > 9000) state.streamText = state.streamText.slice(-9000);
  renderStream();
  if (node) $("streamLabel").textContent = node.title;
}

/* ------------------------------------------------------------------ 快照 / 渲染 */
function applySnapshot(snap) {
  if (!snap) return;
  state.runId = snap.id;
  state.nodes = snap.nodes || {};
  state.rootId = snap.root_id;
  state.stats = snap.stats || state.stats;
  state.startedAt = snap.started_at || null;
  state.finishedAt = snap.finished_at || null;
  state.finished = ["completed", "failed", "cancelled"].includes(snap.status);
  state.run = {
    status: snap.status,
    phase: snap.phase,
    summary: snap.summary,
  };
  state.progress = snap.progress || state.progress;
  renderAll();
  if (state.finished) {
    $("runPhase").textContent = snap.summary || snap.phase || "";
    setBusy(false);
  } else {
    setBusy(true);
    startTimer();
  }
}

function renderAll() {
  renderRunBar();
  renderTree();
  renderStats();
  renderStream();
  renderProgress();
  updateControls();
}

function renderRunBar() {
  const run = state.run;
  const pill = $("runStatus");
  const status = run ? run.status : "idle";
  const phase = run ? run.phase || "" : "";
  pill.className = "pill " + statusClass(status, phase);
  if (status === "running" && phase.includes("拆分")) {
    pill.textContent = "拆分中";
  } else if (status === "running" && phase.includes("规划")) {
    pill.textContent = "规划中";
  } else {
    pill.textContent = RUN_LABEL[status] || status || "空闲";
  }
  if (run) {
    const summary = run.summary || "";
    const text = state.finished && summary ? summary : phase;
    $("runPhase").textContent = text || "等待模型…";
    $("runPhase").title = summary || phase;
  }
}

function statusClass(status, phase) {
  if (status === "running" && phase && (phase.includes("规划") || phase.includes("拆分"))) {
    return "planning";
  }
  if (["running", "planning", "completed", "failed", "cancelled"].includes(status)) return status;
  return "idle";
}

function renderProgress() {
  const computed = computeProgress();
  state.progress = computed;
  const percent = computed.percent || 0;
  $("progressPct").textContent = `${percent.toFixed(percent % 1 ? 1 : 0)}%`;
  $("progressBar").style.width = `${Math.max(0, Math.min(100, percent))}%`;
  const active = state.run && state.run.status === "running";
  $("progressBar").classList.toggle("active", !!active && !state.finished);

  const parts = [];
  if (computed.total > 0) {
    parts.push(`已完成 ${computed.done} / ${computed.total} 个叶子步骤`);
  } else {
    parts.push("等待规划…");
  }
  parts.push(`${computed.nodes} 个节点`);
  if (computed.failed > 0) parts.push(`${computed.failed} 个失败`);
  $("progressCounts").textContent = parts.join(" · ");
  renderElapsed();
}

function computeProgress() {
  const nodes = Object.values(state.nodes || {});
  const leaves = nodes.filter((n) => !n.children || n.children.length === 0);
  const done = leaves.filter((n) => n.status === "done").length;
  const failed = leaves.filter((n) => n.status === "failed").length;
  const total = leaves.length;
  const completed = state.run && state.run.status === "completed";
  const percent = completed ? 100 : total ? (done / total) * 100 : 0;
  return { percent, done, failed, total, nodes: nodes.length };
}

function renderElapsed() {
  if (!state.startedAt) {
    $("elapsed").textContent = "0.0s";
    return;
  }
  const end = state.finishedAt || Date.now() / 1000;
  $("elapsed").textContent = fmtDuration(Math.max(0, end - state.startedAt));
}

function startTimer() {
  stopTimer();
  state.timer = setInterval(() => {
    renderElapsed();
  }, 1000);
}

function stopTimer() {
  if (state && state.timer) {
    clearInterval(state.timer);
    state.timer = null;
  }
}

function renderTree() {
  const root = $("tree");
  const scrollTop = root.scrollTop;
  root.textContent = "";
  const rootId = state.rootId;
  if (!rootId || !state.nodes[rootId]) {
    const empty = document.createElement("div");
    empty.className = "empty";
    empty.textContent = "还没有任务。先在上方描述你的目标。";
    root.appendChild(empty);
    return;
  }
  const fragment = document.createDocumentFragment();
  buildNode(rootId, fragment, new Set());
  root.appendChild(fragment);
  root.scrollTop = scrollTop;
}

function buildNode(nodeId, parentEl, seen) {
  const node = state.nodes[nodeId];
  if (!node || seen.has(nodeId)) return;
  seen.add(nodeId);

  const box = document.createElement("div");
  box.className = "node " + (node.status || "pending");
  box.dataset.id = node.id;

  const row = document.createElement("div");
  row.className = "node-row";

  const hasChildren = node.children && node.children.length > 0;
  const chev = document.createElement("button");
  chev.type = "button";
  chev.className = "chev" + (hasChildren ? (state.collapsed.has(node.id) ? "" : " open") : " hidden");
  chev.textContent = "▸";
  chev.dataset.id = node.id;
  chev.title = hasChildren ? "展开/折叠子任务" : "";
  row.appendChild(chev);

  const dot = document.createElement("span");
  dot.className = "dot";
  row.appendChild(dot);

  const title = document.createElement("span");
  title.className = "title";
  title.textContent = node.title;
  row.appendChild(title);

  const badges = document.createElement("span");
  badges.className = "badges";
  if (node.depth) badges.appendChild(badge(`L${node.depth}`));
  if (node.complex) badges.appendChild(badge("预拆分", "complex"));
  if (node.attempts > 1) badges.appendChild(badge(`重试×${node.attempts}`, "fail"));
  if (node.tools_used > 0) badges.appendChild(badge(`${node.tools_used} 工具`));
  const dur = nodeDuration(node);
  if (dur > 0) badges.appendChild(badge(fmtDuration(dur)));
  row.appendChild(badges);
  box.appendChild(row);

  if (node.done_when && node.done_when !== node.title) {
    const meta = document.createElement("div");
    meta.className = "node-meta";
    meta.textContent = "完成标准：" + clip(node.done_when, 180);
    box.appendChild(meta);
  }
  if (node.result) {
    const result = document.createElement("div");
    result.className = "node-result";
    result.textContent = clip(node.result, 400);
    box.appendChild(result);
  }
  if (node.error) {
    const error = document.createElement("div");
    error.className = "node-error";
    error.textContent = clip(node.error, 400);
    box.appendChild(error);
  }

  if (hasChildren && !state.collapsed.has(node.id)) {
    const children = document.createElement("div");
    children.className = "children";
    for (const childId of node.children) buildNode(childId, children, seen);
    box.appendChild(children);
  }

  parentEl.appendChild(box);
}

function nodeDuration(node) {
  if (node.started_at && !node.finished_at) {
    return Math.max(0, Date.now() / 1000 - node.started_at);
  }
  return node.duration || 0;
}

function badge(text, extra) {
  const span = document.createElement("span");
  span.className = "badge" + (extra ? " " + extra : "");
  span.textContent = text;
  return span;
}

function renderStats() {
  const stats = state.stats || {};
  $("statCalls").textContent = fmtNumber(stats.llm_calls || 0);
  $("statTokIn").textContent = fmtNumber(stats.tokens_in || 0);
  $("statTokOut").textContent = fmtNumber(stats.tokens_out || 0);
  $("statTools").textContent = fmtNumber(stats.tool_calls || 0);
}

function renderStream() {
  const pre = $("streamText");
  if (!state.streamText) {
    pre.textContent = "（模型正文输出会实时显示在这里）";
    $("streamLabel").textContent = state.streaming ? ($("streamLabel").textContent || "等待中") : "等待中";
    return;
  }
  const stick = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 30;
  pre.textContent = state.streamText;
  const node = state.nodes[state.streamNodeId];
  if (node) $("streamLabel").textContent = node.title;
  if (stick) pre.scrollTop = pre.scrollHeight;
}

function clearStream() {
  state.streamText = "";
  state.streamNodeId = null;
  state.streaming = false;
  $("streamLabel").textContent = "等待中";
  $("streamText").textContent = "（模型正文输出会实时显示在这里）";
}

/* ------------------------------------------------------------------ 日志 */
function appendLog(event) {
  const log = $("log");
  const empty = log.querySelector(".log-empty");
  if (empty) empty.remove();

  const stick = log.scrollHeight - log.scrollTop - log.clientHeight < 40;
  const line = document.createElement("div");
  line.className = "log-line " + (event.level || "info");

  const time = document.createElement("span");
  time.className = "t";
  time.textContent = fmtClock(event.ts);
  line.appendChild(time);

  const level = document.createElement("span");
  level.className = "lv";
  level.textContent = LOG_LABEL[event.level] || String(event.level || "").toUpperCase();
  line.appendChild(level);

  const message = document.createElement("span");
  message.className = "msg";
  message.textContent = event.text || "";
  line.appendChild(message);

  log.appendChild(line);
  state.logLines += 1;
  while (log.children.length > 600) log.removeChild(log.firstChild);
  $("logCount").textContent = `${state.logLines} 条`;
  if (stick || state.autoScrollLog) log.scrollTop = log.scrollHeight;
}

function clearLog() {
  const log = $("log");
  log.textContent = "";
  const empty = document.createElement("div");
  empty.className = "log-empty";
  empty.textContent = "运行开始后，这里会显示规划、拆分、工具调用和模型返回。";
  log.appendChild(empty);
  state.logLines = 0;
  $("logCount").textContent = "0 条";
}

/* ------------------------------------------------------------------ 控件状态 */
function setBusy(busy) {
  $("taskInput").disabled = busy;
  $("runBtn").disabled = busy;
  $("runBtn").textContent = busy ? "执行中…" : "开始执行";
  $("cancelBtn").disabled = !busy;
  $("cancelBtn").textContent = "停止";
  $("optDepth").disabled = busy;
  $("optActions").disabled = busy;
  $("optShell").disabled = busy;
  $("optHost").disabled = busy;
  $("optModel").disabled = busy;
  $("modelSelect").disabled = busy;
  $("refreshModels").disabled = busy;
  if (busy) startTimer();
}

function updateControls() {
  if (state.finished) setBusy(false);
}

/* ------------------------------------------------------------------ 格式化 */
function fmtNumber(value) {
  const n = Number(value) || 0;
  if (n >= 1_000_000) return (n / 1_000_000).toFixed(1) + "M";
  if (n >= 10_000) return (n / 1000).toFixed(1) + "k";
  return n.toLocaleString("zh-CN");
}

function fmtDuration(seconds) {
  const s = Number(seconds) || 0;
  if (s < 60) return `${s.toFixed(1)}s`;
  const m = Math.floor(s / 60);
  const rest = Math.floor(s % 60);
  if (m < 60) return `${m}m ${String(rest).padStart(2, "0")}s`;
  const h = Math.floor(m / 60);
  return `${h}h ${String(m % 60).padStart(2, "0")}m`;
}

function fmtClock(ts) {
  if (!ts) return "--:--:--";
  return new Date(ts * 1000).toLocaleTimeString("zh-CN", { hour12: false });
}

function clip(text, limit) {
  const value = String(text || "");
  return value.length <= limit ? value : value.slice(0, limit) + "…";
}

/* ------------------------------------------------------------------ 提示 */
let toastTimer = null;
function toast(message, kind) {
  const box = $("toast");
  box.textContent = message;
  box.className = "toast show" + (kind ? " " + kind : "");
  if (toastTimer) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    box.className = "toast";
  }, kind === "ok" ? 4200 : 6500);
}
