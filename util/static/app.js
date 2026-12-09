const $ = (id) => document.getElementById(id);

const state = {
  config: null,
  files: [],
  tasks: [],
  task: null,
  itemIndex: 0,
  image: null,
  poll: null,
  samPoll: null,
  samOn: false,
  samAvailable: false,
  samReq: {},
  samErr: {},
  view: { zoom: 1, centerX: 0.5, centerY: 0.5 },
  drag: null,
  hiddenByModel: {},
  taskCache: {},
  msgTimer: null,
  epoch: 0,
  groupFetch: {},
  preview: null,
  previewUrls: [],
  previewToken: 0,
  source: "",
  appending: false,
  busyScope: "",
  viewModel: "",
  appendingModel: "",
  namesByModel: {},
  sideTab: "models",
  selected: null,
  selKey: "",
  formTaskId: "",
  taskDelPending: "",
  taskDelTimer: null,
};

const SAM_KEY = "yoloe_review_sam";

function loadSamPref() {
  try {
    return localStorage.getItem(SAM_KEY) === "1";
  } catch (_) {
    return false;
  }
}

function saveSamPref(on) {
  try {
    localStorage.setItem(SAM_KEY, on ? "1" : "0");
  } catch (_) {}
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"'`]/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;", "`": "&#96;",
  }[c]));
}

async function api(path, opt) {
  const res = await fetch(path, opt);
  const data = await res.json();
  if (!data.ok) {
    throw new Error((data.error && data.error.message) || res.statusText);
  }
  return data.data;
}

function setMsg(text, isError, ttlMs) {
  const el = $("form-msg");
  el.textContent = text || "";
  el.style.color = isError ? "var(--danger)" : "var(--muted)";
  if (state.msgTimer) {
    clearTimeout(state.msgTimer);
    state.msgTimer = null;
  }
  if (ttlMs && text) {
    state.msgTimer = setTimeout(() => {
      state.msgTimer = null;
      if (el.textContent === text) el.textContent = "";
    }, ttlMs);
  }
}

function collectFiles(list) {
  const out = [];
  for (const f of list) {
    if (f && f.type && f.type.startsWith("image/")) out.push(f);
    else if (f && /\.(jpe?g|png|bmp|webp|tiff?)$/i.test(f.name)) out.push(f);
  }
  out.sort((a, b) => (a.webkitRelativePath || a.name).localeCompare(b.webkitRelativePath || b.name));
  return out;
}

function filesSize() {
  return state.files.reduce((s, f) => s + (f.size || 0), 0);
}

function fmtMB(bytes) {
  return (bytes / (1024 * 1024)).toFixed(1);
}

function renderFiles() {
  const n = state.files.length;
  if (!n) {
    $("file-hint").textContent = "未选择文件";
    return;
  }
  const mb = fmtMB(filesSize());
  const lim = (state.config && state.config.maxUploadMB) || 64;
  $("file-hint").textContent = `已选 ${n} 张 · ${mb} MB（上限 ${lim} MB）`;
}

//-------------#
// 这一批图的"来源"：选文件夹时是目录相对路径，选图片时是第一张的文件名。
// 预览和提交都用同一个值，不各算一套。
//-------------#
function pickSource(files) {
  if (!files || !files.length) return "";
  const first = files[0] || {};
  const rel = String(first.webkitRelativePath || "").trim();
  if (rel) {
    const parts = rel.split("/").filter(Boolean);
    if (parts.length > 1) return parts.slice(0, -1).join("/").slice(0, 300);
  }
  return String(first.name || "").trim().slice(0, 300);
}

//-------------#
// 选了新图：清掉上一轮任务，并当场把选中的图预览到画布上。
// 右侧「模型」历史卡片和 localStorage 里的「上次任务」都保留（选完没提交就刷新还能回去）
//-------------#
function releasePreviewUrls() {
  const urls = state.previewUrls || [];
  state.previewUrls = [];
  urls.forEach((url) => {
    if (!url) return;
    try {
      URL.revokeObjectURL(url);
    } catch (_) {}
  });
}

function exitPreview() {
  state.preview = null;
  state.previewToken += 1;
  releasePreviewUrls();
}

function resetViewerForNewFiles() {
  state.epoch += 1;
  stopPoll();
  stopSamPoll();
  state.task = null;
  state.itemIndex = 0;
  state.image = null;
  state.view = { zoom: 1, centerX: 0.5, centerY: 0.5 };
  state.preview = null;
  $("item-error").hidden = true;
  renderModelChips();
  renderTaskList();
  applyTaskForm(false);
  draw();
}

function updatePreviewMeta() {
  const n = (state.files || []).length;
  if (!n || !state.preview) return;
  const part = n > 1 ? ` · 第 ${state.preview.index + 1}/${n} 张` : "";
  $("item-meta").textContent = `已选 ${n} 张${part} · 可推理当前或全部`;
}

//-------------#
// 预览：把选中的第 index 张图画到画布上（异步加载，加载完再画；没有框和掩膜）
//-------------#
function showPreview(index) {
  const urls = state.previewUrls || [];
  if (!urls.length) return;
  const i = Math.min(urls.length - 1, Math.max(0, index));
  state.preview = { index: i };
  const token = (state.previewToken += 1);
  $("empty").classList.add("hidden");
  updatePreviewMeta();
  const url = urls[i];
  if (!url) {
    state.image = null;
    draw();
    return;
  }
  const img = new Image();
  img.onload = () => {
    if (token !== state.previewToken || !state.preview) return;
    state.image = img;
    draw();
  };
  img.onerror = () => {
    if (token !== state.previewToken || !state.preview) return;
    state.image = null;
    $("empty").classList.remove("hidden");
    draw();
  };
  img.src = url;
}

function onFilesPicked(list) {
  const picked = collectFiles(list);
  if (!picked.length) return; // 取消选择：画面保持原样
  exitPreview(); // 释放上一批 objectURL
  state.files = picked;
  state.source = pickSource(picked);
  renderFiles();
  state.previewUrls = picked.map((file) => {
    try {
      return URL.createObjectURL(file);
    } catch (_) {
      return "";
    }
  });
  resetViewerForNewFiles();
  showPreview(0);
  refreshMainButton();
}

function fillConfig(cfg) {
  state.config = cfg;
  const sel = $("model");
  sel.innerHTML = "";
  (cfg.models || []).forEach((m) => {
    const opt = document.createElement("option");
    opt.value = m.id;
    opt.textContent = m.backend ? ("[" + m.backend + "] " + m.name) : m.name;
    if (!m.available) {
      opt.disabled = true;
      opt.textContent += " (unavailable)";
    }
    sel.appendChild(opt);
  });
  const firstOk = (cfg.models || []).find((m) => m.available);
  if (firstOk) sel.value = firstOk.id;
  $("names").value = (cfg.defaults && cfg.defaults.names) || "";
  $("conf").value = (cfg.defaults && cfg.defaults.conf) || 0.25;
  $("server-meta").textContent = `device ${cfg.device} · 单次最多 ${cfg.maxFilesPerTask} 张 · ${cfg.maxUploadMB} MB`;
  applySamConfig(cfg.sam || {});
}

//-------------#
// 打开任务后：表单带出这轮的提示词/模型，模型固定（追加沿用任务自己的模型）
//-------------#
function applyTaskForm(hasTask) {
  const sel = $("model");
  const task = hasTask ? state.task : null;
  if (task) {
    const p = task.params || {};
    const namesEl = $("names");
    const confEl = $("conf");
    //-------------#
    // 正在这个框里打字就别覆盖（轮询每秒都会走到这儿，光标不能被冲掉）
    //-------------#
    const focused = (el) => document.activeElement === el;
    if (p.conf != null && !focused(confEl)) confEl.value = p.conf;
    if (!state.viewModel) state.viewModel = String((task.model || {}).id || "");
    const mid = viewModelId() || String((task.model || {}).id || "");
    if (mid) {
      const options = sel.options ? Array.from(sel.options) : [];
      if (!options.some((o) => o.value === mid)) {
        const opt = document.createElement("option");
        opt.value = mid;
        opt.textContent = mid;
        sel.appendChild(opt);
      }
      if (!focused(sel)) sel.value = mid;
    }
    if (!focused(namesEl)) namesEl.value = namesForModel(viewModelId());
    //-------------#
    // 模型下拉一直可编辑：换模型会开一条新任务（POST /rerun），不往这条里混
    //-------------#
    sel.disabled = false;
    sel.title = "换模型会新建一条任务；同模型则追加到这条";
  } else {
    sel.disabled = false;
    sel.title = "";
    state.formTaskId = "";
  }
  refreshMainButton();
}

//-------------#
// 主按钮：没任务=推理全部图像；模型与本任务相同=继续推理（追加）；不同=换模型重新推理
//-------------#
function taskBusy() {
  if (!state.task) return false;
  if (state.appending || state.task.appending) return true;
  const st = String(state.task.status || "");
  return st === "running" || st === "queued";
}

function refreshMainButton() {
  const one = $("submit-one");
  const all = $("submit");
  if (!all) return;
  const busy = taskBusy();
  if (!busy) state.busyScope = "";
  const hint = $("submit-busy");
  if (hint) {
    hint.hidden = true;
    hint.textContent = "";
  }
  const scope = state.busyScope || "all";
  const oneBusy = busy && scope === "current";
  const allBusy = busy && scope !== "current";
  const hasPreview = !state.task && (state.files || []).length > 0;
  const showOne = !!state.task || hasPreview;
  if (one) {
    one.hidden = !showOne;
    if (!showOne) {
      one.disabled = true;
      one.classList.remove("busy");
      one.textContent = "推理当前图像";
    } else {
      one.textContent = oneBusy ? "推理中，请稍候..." : "推理当前图像";
      one.disabled = busy;
      one.classList.toggle("busy", oneBusy);
    }
  }
  all.hidden = false;
  all.textContent = allBusy ? "推理中，请稍候..." : "推理全部图像";
  all.disabled = busy;
  all.classList.toggle("busy", allBusy);
}

async function rerunWithModel() {
  const btn = $("submit");
  const model = $("model").value;
  btn.disabled = true;
  setMsg("已提交，新建任务中…");
  try {
    const res = await api(`/api/tasks/${state.task.id}/rerun`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        model: model,
        names: $("names").value,
        conf: $("conf").value,
      }),
    });
    const name = (res.model && (res.model.name || res.model.id)) || model;
    setMsg(`已新建任务 · ${name} · ${(res.names || []).length} 个词`);
    await refreshTasks();
    await openTask(res.taskId);
  } catch (e) {
    btn.disabled = false;
    setMsg(e.message, true);
  }
}

async function runPending(indexes) {
  state.busyScope = indexes && indexes.length === 1 ? "current" : "all";
  refreshMainButton();
  setMsg("已提交，推理中…");
  try {
    await api(`/api/tasks/${state.task.id}/run`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ indexes: indexes || [] }),
    });
    state.appending = true;
    startPoll();
  } catch (e) {
    state.busyScope = "";
    refreshMainButton();
    setMsg(e.message, true);
  }
}

async function appendToTask(scope) {
  const btn = $("submit");
  const names = String($("names").value || "").trim();
  if (!names) {
    setMsg("提示词不能为空", true);
    return;
  }
  if (taskBusy()) {
    refreshMainButton();
    return;
  }
  state.busyScope = scope === "current" ? "current" : "all";
  refreshMainButton();
  setMsg("已提交，追加中…");
  try {
    const res = await api(`/api/tasks/${state.task.id}/append`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        names: names,
        conf: $("conf").value,
        model: $("model").value,
        scope: scope === "current" ? "current" : "all",
        index: state.itemIndex,
      }),
    });
    state.appending = true;
    state.busyScope = scope === "current" ? "current" : "all";
    state.appendingModel = String((res.model && res.model.id) || $("model").value || "");
    refreshMainButton();
    setMsg(`已提交，追加中…（${(res.names || []).length} 个词）`);
    startPoll();
  } catch (e) {
    state.appending = false;
    btn.disabled = false;
    setMsg(e.message, true);
  }
}

//-------------#
// 追加结束：把这一轮的 added 加起来报一句
//-------------#
function finishAppend(task) {
  state.appending = false;
  state.appendingModel = "";
  state.busyScope = "";
  refreshMainButton();
  const runs = [];
  ((task && task.items) || []).forEach((it) => {
    (it.runs || []).forEach((r) => runs.push(r));
  });
  if (!runs.length) {
    setMsg("追加完成", false, 4000);
    return;
  }
  const lastAt = runs.map((r) => String(r.at || "")).sort().pop();
  const added = runs
    .filter((r) => String(r.at || "") === lastAt)
    .reduce((sum, r) => sum + (Number(r.added) || 0), 0);
  setMsg(`已追加：新增 ${added} 个结果`, false, 4000);
}

function refreshSamButton() {
  const btn = $("btn-sam");
  if (!btn) return;
  const item = currentItem();
  const regs = (item && item.result && item.result.regions) || [];
  btn.classList.remove("busy");
  if (!state.samAvailable) {
    btn.disabled = true;
    btn.textContent = "Triton SAM";
    btn.title = "Triton SAM 不可用";
    return;
  }
  const key = samKey();
  const status = (item && item.sam && item.sam.status) || "";
  const samBusy = status === "running" || status === "queued" || (item && samMissing(item) && state.samReq[key]);
  if (samBusy) {
    btn.disabled = true;
    btn.textContent = "Triton SAM";
    btn.title = "正在处理当前这张图";
    btn.classList.add("busy");
    return;
  }
  const ready = !!(item && (item.status === "success" || regs.length));
  btn.disabled = false;
  btn.textContent = "Triton SAM";
  btn.title = ready ? "只对当前图像做 Triton SAM" : "当前图推理成功后可做 SAM";
  btn.classList.toggle("idle", !ready);
}

function renderCurFile() {
  const el = $("cur-file-name");
  if (!el) return;
  const item = currentItem();
  el.textContent = (item && item.name) ? item.name : "—";
  const wrap = $("cur-file");
  if (wrap) wrap.title = el.textContent;
}

function applySamConfig(sam) {
  const available = !!sam.available;
  state.samAvailable = available;
  const btn = $("btn-sam");
  if (btn) {
    btn.title = available
      ? `仅对当前图像用 Triton SAM（${sam.url || "?"}）按框重算掩膜`
      : `Triton SAM 不可用（${sam.url || "服务端未配置 sam"}）`;
  }
  refreshSamButton();
}

function samOn() {
  // 叠图：当前框已有 SAM 点就用 SAM，没有则退回原掩膜。不再靠勾选开关。
  return true;
}

function statusLabel(s) {
  return ({
    running: "进行中",
    queued: "排队",
    pending: "待推理",
    completed: "完成",
    partial_failed: "部分失败",
    failed: "失败",
    interrupted: "中断",
    success: "成功",
  })[s] || s;
}

function hiddenSet(modelId) {
  const id = modelId || "_";
  if (!state.hiddenByModel[id]) state.hiddenByModel[id] = new Set();
  return state.hiddenByModel[id];
}

function regionModelOf(r) {
  return String((r && r.model) || (state.task && state.task.model && state.task.model.id) || "");
}

function viewModelId() {
  return String(state.viewModel || ($("model") && $("model").value) || (state.task && state.task.model && state.task.model.id) || "");
}

function namesForModel(mid) {
  const id = String(mid || "");
  if (!id) return "";
  if (state.namesByModel && Object.prototype.hasOwnProperty.call(state.namesByModel, id)) {
    return state.namesByModel[id];
  }
  const runs = [];
  ((state.task && state.task.items) || []).forEach((it) => {
    (it.runs || []).forEach((r) => runs.push(r));
  });
  for (let i = runs.length - 1; i >= 0; i -= 1) {
    if (String(runs[i].model || "") === id && (runs[i].names || []).length) {
      return (runs[i].names || []).join(", ");
    }
  }
  if (id === String((state.task && state.task.model && state.task.model.id) || "")) {
    return ((state.task.params && state.task.params.names) || []).join(", ");
  }
  return "";
}

function rememberNames() {
  const mid = viewModelId();
  const el = $("names");
  if (!mid || !el) return;
  if (!state.namesByModel) state.namesByModel = {};
  state.namesByModel[mid] = el.value;
}

function fillNamesFor(mid) {
  const el = $("names");
  if (!el) return;
  el.value = namesForModel(mid);
}

function selectViewModel(mid) {
  const id = String(mid || "");
  if (!id) return;
  rememberNames();
  state.viewModel = id;
  const sel = $("model");
  if (sel) sel.value = id;
  fillNamesFor(id);
  refreshMainButton();
  renderModelChips();
  draw();
}

function currentModelId() {
  return (state.task && state.task.model && state.task.model.id) || "";
}

function isLabelHidden(label, modelId) {
  const mid = modelId || currentModelId();
  if (!mid) return false;
  return hiddenSet(mid).has(String(label || ""));
}

function modelGroups() {
  if (!state.task) return [];
  const byId = new Map();
  const add = (id, name) => {
    const mid = String(id || "");
    if (!mid || byId.has(mid)) return;
    const cfg = ((state.config && state.config.models) || []).find((m) => m.id === mid);
    byId.set(mid, {
      id: mid,
      name: (cfg && cfg.name) || name || mid,
      tasks: [state.task],
    });
  };
  const tm = state.task.model || {};
  add(tm.id, tm.name);
  (state.task.models || []).forEach((m) => add(m && m.id, m && m.name));
  (state.task.items || []).forEach((it) => {
    ((it.result && it.result.regions) || []).forEach((r) => add(regionModelOf(r), r && r.modelName));
  });
  const out = [];
  ((state.config && state.config.models) || []).forEach((m) => {
    if (byId.has(m.id)) out.push(byId.get(m.id));
  });
  byId.forEach((g) => {
    if (!out.some((x) => x.id === g.id)) out.push(g);
  });
  return out;
}
//-------------#
// 芯片只列"当前这张图真有结果的类"：当前卡片看合并视图，其它卡片看同图在该模型任务里的结果
//-------------#
function imageName() {
  const item = currentItem();
  return (item && item.name) || "";
}

function labelsFromItem(item) {
  const out = [];
  const seen = new Set();
  ((item && item.result && item.result.regions) || []).forEach((r) => {
    const lab = String((r && r.label) || "");
    if (!lab || seen.has(lab)) return;
    seen.add(lab);
    out.push(lab);
  });
  return out;
}

function chipLabelsFor(g, active) {
  const out = [];
  const seen = new Set();
  const push = (lab) => {
    if (!lab || seen.has(lab)) return;
    seen.add(lab);
    out.push(lab);
  };
  const item = currentItem();
  ((item && item.result && item.result.regions) || []).forEach((r) => {
    if (regionModelOf(r) === g.id) push(String((r && r.label) || ""));
  });
  return out;
}


function mergedCountFor(label) {
  return mergedRegions().filter((r) => String((r && r.label) || "") === label).length;
}

//-------------#
// 同一模型组里、同一张图、还含这一类的任务 / 图片下标
//-------------#
function groupTargets(label, allItems) {
  const name = imageName();
  const g = modelGroups().find((x) => x.id === viewModelId());
  const targets = [];
  if (!g || (!allItems && !name)) return targets;
  const hasLab = (item) => ((item && item.result && item.result.regions) || [])
    .some((r) => regionModelOf(r) === g.id && String((r && r.label) || "") === label);
  g.tasks.forEach((t) => {
    const full = (state.taskCache && state.taskCache[t.id])
      || (state.task && state.task.id === t.id ? state.task : null);
    if (!full) return;
    (full.items || []).forEach((item, index) => {
      if (!item) return;
      if (!allItems && item.name !== name) return;
      if (hasLab(item)) targets.push({ taskId: t.id, index });
    });
  });
  return targets;
}

function tagRegions(regions, taskId, itemIndex) {
  return (regions || []).map((r, i) => Object.assign({}, r, {
    _taskId: taskId,
    _itemIndex: itemIndex,
    _index: i,
  }));
}

function mergedRegions() {
  const item = currentItem();
  if (!item) return [];
  const curId = (state.task && state.task.id) || "";
  const mid = viewModelId();
  const regs = ((item.result && item.result.regions) || []).filter((r) => regionModelOf(r) === mid);
  return tagRegions(regs, curId, state.itemIndex);
}
//-------------#
// 画布点选：按 region 外接框命中（掩膜也用外接框），取最上面那个
//-------------#
function hitRegion(nx, ny) {
  const regions = mergedRegions();
  for (let i = regions.length - 1; i >= 0; i -= 1) {
    const r = regions[i];
    if (!r || !r.box || isLabelHidden(r.label, regionModelOf(r))) continue;
    const b = r.box;
    const x2 = b.x + b.w;
    const y2 = b.y + b.h;
    if (nx >= b.x && nx <= x2 && ny >= b.y && ny <= y2) return r;
  }
  return null;
}

function sameSelection(a, b) {
  return !!a && !!b
    && a.taskId === b.taskId && a.itemIndex === b.itemIndex && a.regionIndex === b.regionIndex;
}

function clearSelection() {
  if (!state.selected) return;
  state.selected = null;
  updateDelBoxButton();
  draw();
}

function updateDelBoxButton() {
  const btn = $("del-box");
  if (!btn) return;
  btn.hidden = !state.selected;
  btn.disabled = false;
}

function handleCanvasClick(ev) {
  if (!state.task) return;
  // 框和掩膜都没显示，就别响应点击
  if (!$("show-box").checked && !$("show-mask").checked) return;
  const norm = clientToNorm(ev);
  if (!norm) return;
  const hit = hitRegion(norm.nx, norm.ny);
  if (!hit) {
    clearSelection();
    return;
  }
  state.selected = {
    taskId: hit._taskId,
    itemIndex: hit._itemIndex,
    regionIndex: hit._index,
  };
  updateDelBoxButton();
  draw();
}

async function deleteSelectedBox() {
  const sel = state.selected;
  if (!sel || !sel.taskId) return;
  const btn = $("del-box");
  if (btn) btn.disabled = true;
  try {
    const updated = await api(
      `/api/tasks/${sel.taskId}/items/${sel.itemIndex}/drop-box`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ index: sel.regionIndex }),
      },
    );
    applyDropTo(sel.taskId, sel.itemIndex, updated);
    state.selected = null;
    updateDelBoxButton();
    draw();
    renderModelChips();
    renderItemMeta(currentItem());
    setMsg("已删除选中的框", false, 2000);
  } catch (err) {
    if (btn) btn.disabled = false;
    setMsg(err.message, true);
  }
}

async function ensureGroupTasks(modelId) {
  const g = modelGroups().find((x) => x.id === modelId);
  if (!g) return;
  if (!state.taskCache) state.taskCache = {};
  const jobs = [];
  g.tasks.forEach((t) => {
    if (state.task && t.id === state.task.id) {
      state.taskCache[t.id] = state.task;
      return;
    }
    const cached = state.taskCache[t.id];
    if (cached && cached.updatedAt === t.updatedAt) return;
    jobs.push(
      api(`/api/tasks/${t.id}`).then((full) => { state.taskCache[t.id] = full; }).catch(() => {})
    );
  });
  if (jobs.length) await Promise.all(jobs);
}

function setSideTab(tab) {
  state.sideTab = tab === "files" ? "files" : "models";
  document.querySelectorAll(".side-tab").forEach((b) => {
    b.classList.toggle("active", b.getAttribute("data-tab") === state.sideTab);
  });
  const models = $("pane-models");
  const files = $("pane-files");
  if (models) models.hidden = state.sideTab !== "models";
  if (files) files.hidden = state.sideTab !== "files";
  if (state.sideTab === "files") renderFileList();
}

function renderFileList() {
  const root = $("file-list");
  if (!root) return;
  const items = (state.task && state.task.items) || [];
  if (!items.length) {
    root.innerHTML = `<p class="hint">还没有打开任务。提交或点一条历史后，这里列出这批图。</p>`;
    return;
  }
  const cur = state.itemIndex;
  root.innerHTML = items.map((it, i) => {
    const st = String(it.status || "");
    const cls = st === "success" ? "ok" : (st === "failed" || st === "error" ? "fail" : (st === "running" || st === "queued" ? "run" : ""));
    const nreg = ((it.result && it.result.regions) || []).length;
    const meta = `${i + 1}/${items.length}  ${statusLabel(st)}${nreg ? "  ·  " + nreg + " 个目标" : ""}`;
    const active = i === cur ? " active" : "";
    return `<div class="img-item ${cls}${active}" data-item="${i}"><div><span class="dot"></span>${esc(it.name || ("#" + (i + 1)))}</div><div class="meta">${esc(meta)}</div></div>`;
  }).join("");
}

function renderModelChips() {
  const root = $("model-chips");
  const scroll = root.scrollTop;
  root.innerHTML = "";
  const groups = modelGroups();
  if (!groups.length) {
    root.innerHTML = `<p class="hint">尚未推理。提交后按模型显示描述词。</p>`;
    return;
  }
  const activeId = viewModelId();
  groups.forEach((g) => {
    const latest = g.tasks[0];
    const names = chipLabelsFor(g, activeId === g.id);
    let st = "queued";
    let okCount = 0;
    const itemCount = (state.task && state.task.items) ? state.task.items.length : (latest.itemCount || 0);
    if (state.appending && state.appendingModel === g.id) st = "running";
    else {
      ((state.task && state.task.items) || []).forEach((it) => {
        const has = ((it.result && it.result.regions) || []).some((r) => regionModelOf(r) === g.id);
        if (has) okCount += 1;
      });
      st = okCount ? "completed" : "queued";
    }
    const hidden = hiddenSet(g.id);
    const counts = {};
    ((currentItem() && currentItem().result && currentItem().result.regions) || []).forEach((r) => {
      if (regionModelOf(r) !== g.id) return;
      const k = String(r.label || "");
      counts[k] = (counts[k] || 0) + 1;
    });
    const chips = names.length
      ? names.map((name) => {
        const on = !hidden.has(name);
        const n = counts[name] || 0;
        const color = chipColor(name);
        const bg = on ? chipFill(name) : "";
        //-------------#
        // 只有列出来的类（都真有结果）才带删除图标，且只出现在"当前复核模型"的卡片上
        //-------------#
        const delIcon = activeId === g.id
          ? `<span class="chip-del" data-del-ph="${esc(name)}" data-model="${esc(g.id)}" title="${esc(`删除当前图中该类的 ${n || 0} 个结果`)}">×</span>`
          : "";
        const cls = `phrase-chip ${on ? "on" : "off"}`;
        return `<button type="button" class="${cls}" data-model="${esc(g.id)}" data-ph="${esc(name)}" style="border-color:${color};${on ? `color:${color};background:${bg}` : ""}">${esc(name)}${n === "" ? "" : `<span class="n">${n}</span>`}${delIcon}</button>`;
      }).join("")
      : `<span class="hint">暂无描述词</span>`;
    const card = document.createElement("article");
    card.className = "model-card" + (activeId === g.id ? " active" : "");
    card.setAttribute("data-open-model", g.id);
    card.innerHTML = `
      <div class="model-hd">
        <div class="model-open">
          <div class="model-name">${esc(g.name)}</div>
          <div class="hint"><span class="status ${esc(latest.status)}">${esc(statusLabel(st))}</span>  · ${okCount}/${itemCount}</div>
        </div>
        <button class="del" type="button" data-del-model="${esc(g.id)}" title="删除该模型全部记录">删除</button>
      </div>
      <div class="phrase-list">${chips}</div>`;
    root.appendChild(card);
  });
  root.scrollTop = scroll;
  if (state.sideTab === "files") renderFileList();
}

async function refreshTasks() {
  state.tasks = await api("/api/tasks");
  renderModelChips();
  renderTaskList();
}

//-------------#
// 左下「历史任务」：一行一条，点开就是那一轮结果，行尾 × 删这条记录
//-------------#
function shortModel(model) {
  const m = model || {};
  const id = String(m.id || "").trim();
  if (id) return id;
  return String(m.name || "").replace(/^YOLOE-/, "").slice(0, 14) || "unknown";
}

function taskTime(iso) {
  const m = String(iso || "").match(/^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})/);
  if (!m) return String(iso || "").slice(0, 16);
  //-------------#
  // 同一天只留 HH:MM，省地方
  //-------------#
  const now = new Date();
  const sameDay = now.getFullYear() === Number(m[1])
    && now.getMonth() + 1 === Number(m[2])
    && now.getDate() === Number(m[3]);
  return sameDay ? `${m[4]}:${m[5]}` : `${m[2]}-${m[3]} ${m[4]}:${m[5]}`;
}

function taskRowSource(t) {
  const src = String(t.source || "").trim();
  if (src) return src;
  // 老任务没有 source：退回缓存里第一张图的名字
  const full = (state.taskCache && state.taskCache[t.id])
    || (state.task && state.task.id === t.id ? state.task : null);
  const items = (full && full.items) || [];
  return String((items[0] && items[0].name) || "").trim();
}

function renderTaskList() {
  const root = $("task-list");
  if (!root) return;
  const rows = (state.tasks || []).slice().sort(
    (a, b) => String(b.createdAt || "").localeCompare(String(a.createdAt || "")),
  );
  if (!rows.length) {
    root.innerHTML = `<p class="hint">还没有任务记录</p>`;
    return;
  }
  const activeId = (state.task && state.task.id) || "";
  root.innerHTML = rows.map((t) => {
    const status = String(t.status || "");
    const active = t.id === activeId ? " active" : "";
    const names = (t.params && t.params.names) || [];
    const fullName = String((t.model && (t.model.name || t.model.id)) || "unknown");
    const path = taskRowSource(t);
    const title = `${path || "(无来源)"} · ${fullName}`
      + ` · ${names.join(", ") || "(无提示词)"}`
      + ` · ${t.okCount || 0}/${t.itemCount || 0} · ${statusLabel(status)}`;
    const pending = state.taskDelPending === t.id;
    //-------------#
    // 第一次点变成「确认删除」，第二次才真删
    //-------------#
    const del = pending
      ? `<span class="t-del confirming" data-del-task="${esc(t.id)}" title="再点一次删除这条记录">确认删除</span>`
      : `<span class="t-del" data-del-task="${esc(t.id)}" title="删除这条记录">×</span>`;
    return `<button type="button" class="task-row${active}${pending ? " pending" : ""}" data-task="${esc(t.id)}" title="${esc(title)}">` +
      `<span class="t-stat" data-status="${esc(status)}"></span>` +
      `<span class="t-time">${esc(taskTime(t.createdAt))}</span>` +
      `<span class="t-model">${esc(shortModel(t.model))}</span>` +
      `<span class="t-src">${esc(path || "(无来源)")}</span>` +
      del +
      `</button>`;
  }).join("");
}

//-------------#
// 任务栏删除：两下确认，同一时刻只许一条待确认，3 秒没动作就收回
//-------------#
function clearTaskDel(rerender) {
  if (state.taskDelTimer) {
    clearTimeout(state.taskDelTimer);
    state.taskDelTimer = null;
  }
  if (!state.taskDelPending) return;
  state.taskDelPending = "";
  if (rerender !== false) renderTaskList();
}

function armTaskDel(id) {
  if (state.taskDelTimer) clearTimeout(state.taskDelTimer);
  state.taskDelPending = id;
  state.taskDelTimer = setTimeout(() => {
    state.taskDelTimer = null;
    state.taskDelPending = "";
    renderTaskList();
  }, 3000);
  renderTaskList();
}

async function deleteTaskRecord(id) {
  try {
    await api(`/api/tasks/${id}`, { method: "DELETE" });
    state.taskDelPending = "";
    if (state.taskDelTimer) {
      clearTimeout(state.taskDelTimer);
      state.taskDelTimer = null;
    }
    state.tasks = (state.tasks || []).filter((t) => t.id !== id);
    if (state.taskCache) delete state.taskCache[id];
    if (state.task && state.task.id === id) {
      state.epoch += 1;
      stopPoll();
      stopSamPoll();
      state.task = null;
      state.itemIndex = 0;
      state.image = null;
      state.view = { zoom: 1, centerX: 0.5, centerY: 0.5 };
      state.appending = false;
      $("empty").classList.remove("hidden");
      $("item-error").hidden = true;
      $("item-meta").textContent = "尚未加载任务";
      applyTaskForm(false);
    }
    renderTaskList();
    renderModelChips();
    draw();
    setMsg("已删除这条任务记录", false, 2600);
  } catch (err) {
    clearTaskDel();
    setMsg(err.message, true);
  }
}

async function openTask(id) {
  //-------------#
  // 打开任务就让预览让位（顺带释放预览用的 objectURL）
  //-------------#
  exitPreview();
  //-------------#
  // epoch：选图清空画布后，在途的 openTask 不能把旧任务又塞回来
  //-------------#
  const mine = state.epoch;
  const task = await api(`/api/tasks/${id}`);
  if (mine !== state.epoch) return;
  const wasAppending = !!state.appending;
  state.task = task;
  state.taskCache[id] = state.task;
  state.appending = !!task.appending;
  //-------------#
  // 只有"换了一条任务"才把表单带出来；轮询同一条任务时不能回写，
  // 否则用户正在输入的提示词和光标会被每秒冲掉
  //-------------#
  if (state.formTaskId !== task.id) {
    applyTaskForm(true);
    state.formTaskId = task.id;
  }
  const items = state.task.items || [];
  if (state.itemIndex >= items.length) state.itemIndex = Math.max(0, items.length - 1);
  if (wasAppending && !state.appending) finishAppend(state.task);
  await ensureGroupTasks(currentModelId());
  if (mine !== state.epoch) return;
  renderModelChips();
  renderTaskList();
  await showItem();
  if (!state.task || mine !== state.epoch) return;
  const st = state.task.status;
  if (st === "running" || st === "queued" || state.appending) startPoll();
  else stopPoll();
  refreshMainButton();
}

async function openModel(modelId) {
  const g = modelGroups().find((x) => x.id === modelId);
  if (!g || !g.tasks.length) return;
  const curName = currentItem() && currentItem().name;
  await openTask(g.tasks[0].id);
  if (!curName || !state.task) return;
  const idx = (state.task.items || []).findIndex((it) => it.name === curName);
  if (idx >= 0 && idx !== state.itemIndex) {
    state.itemIndex = idx;
    await showItem();
  }
}

function startPoll() {
  stopPoll();
  state.poll = setInterval(() => {
    if (state.task) openTask(state.task.id).catch((e) => setMsg(e.message, true));
    refreshTasks().catch(() => {});
  }, 1000);
}

function stopPoll() {
  if (state.poll) {
    clearInterval(state.poll);
    state.poll = null;
  }
}

//-------------#
// SAM 掩膜：勾选后给当前 item 补算，item.sam 记录进度
//-------------#
function samMissing(item) {
  if (!item || item.status !== "success") return false;
  if (item.sam && (item.sam.status === "done" || item.sam.status === "error")) return false;
  const regs = (item.result && item.result.regions) || [];
  return regs.some((r) => r.samPoints === undefined);
}

function samKey() {
  return `${(state.task && state.task.id) || ""}#${state.itemIndex}`;
}

function samMetaText(item) {
  if (!item) return "";
  if (!state.samAvailable) return "  SAM 不可用";
  if (!item) return "";
  const key = samKey();
  if (state.samErr[key]) return `  SAM 补算失败：${state.samErr[key]}`;
  const status = (item.sam && item.sam.status) || "";
  if (status === "running" || (samMissing(item) && state.samReq[key])) return "  SAM 补算中…";
  if (status === "error") return `  SAM 补算失败${item.sam.message ? "：" + item.sam.message : ""}`;
  if (status === "done") {
    const regs = (item.result && item.result.regions) || [];
    const ok = regs.filter((r) => r.samPoints && r.samPoints.length >= 3).length;
    return `  SAM 掩膜 ${ok}/${regs.length}`;
  }
  if (samMissing(item)) return "  SAM 待补算";
  return "";
}


function renderSamStatus(item) {
  const el = $("sam-status");
  if (!el) return;
  el.hidden = true;
  el.textContent = "";
  el.title = "";
  refreshSamButton();
}

function renderItemMeta(item) {
  if (!item) {
    $("item-meta").textContent = "尚未加载任务";
    renderSamStatus(null);
    return;
  }
  const n = (state.task && state.task.items ? state.task.items.length : 0);
  const cost = item.costMs != null ? `${item.costMs} ms` : "-";
  const regs = mergedRegions();
  let extra = "";
  if (item.status === "queued" || item.status === "running") {
    extra = "  首次会加载 MobileCLIP，请稍候";
  }
  $("item-meta").textContent = `${item.name}  ${state.itemIndex + 1}/${n}  ${statusLabel(item.status)}  ${regs.length} 个目标  ${cost}${extra}${samMetaText(item)}`;
  renderSamStatus(item);
  renderCurFile();
  refreshSamButton();
  renderFileList();
}

function samItemKey(index) {
  return `${(state.task && state.task.id) || ""}#${index}`;
}

function samNeedsWork(item) {
  if (!item) return false;
  if (item.sam && item.sam.status === "running") return true;
  if (item.sam && item.sam.status === "queued") return true;
  return samMissing(item);
}

function taskSamPending() {
  const items = (state.task && state.task.items) || [];
  return items.some((it) => samNeedsWork(it));
}

function requestCurrentSam() {
  if (!state.samAvailable) {
    setMsg("Triton SAM 不可用", true, 4000);
    refreshSamButton();
    return;
  }
  const taskId = state.task && state.task.id;
  const item = currentItem();
  const index = state.itemIndex;
  const regs = (item && item.result && item.result.regions) || [];
  if (!taskId || !item || (item.status !== "success" && !regs.length)) {
    setMsg("当前图推理成功后可做 SAM", true, 4000);
    refreshSamButton();
    return;
  }
  const key = samKey();
  const st = (item.sam && item.sam.status) || "";
  if (st === "running" || st === "queued") {
    startSamPoll();
    refreshSamButton();
    return;
  }
  state.samErr[key] = "";
  state.samReq[key] = true;
  refreshSamButton();
  renderItemMeta(item);
  fetch(`/api/tasks/${taskId}/items/${index}/sam`, { method: "POST" })
    .then((res) => res.json())
    .then((data) => {
      if (!data.ok) throw new Error((data.error && data.error.message) || "SAM request failed");
      startSamPoll();
      renderItemMeta(currentItem());
      refreshSamButton();
    })
    .catch((e) => {
      state.samErr[key] = e.message;
      state.samReq[key] = false;
      renderItemMeta(currentItem());
      refreshSamButton();
    });
}

function maybeRequestSam() {
  // 旧入口：不再自动给整任务排队，只处理当前图（由按钮触发）。
  requestCurrentSam();
}

function startSamPoll() {
  if (state.samPoll) return;
  state.samPoll = setInterval(() => {
    const item = currentItem();
    if (!state.task || !item || !samNeedsWork(item)) {
      stopSamPoll();
      draw();
      renderItemMeta(item);
      refreshSamButton();
      return;
    }
    openTask(state.task.id).catch(() => {});
  }, 1500);
}

function stopSamPoll() {
  if (state.samPoll) {
    clearInterval(state.samPoll);
    state.samPoll = null;
  }
}

function currentItem() {
  const items = (state.task && state.task.items) || [];
  return items[state.itemIndex] || null;
}

//-------------#
// 删除成功后把返回的 item 塞回 state.task / taskCache，界面立刻按新数据重画
//-------------#
function applyDropTo(taskId, index, item) {
  if (!item) return;
  const cached = state.taskCache && state.taskCache[taskId];
  const full = cached || (state.task && state.task.id === taskId ? state.task : null);
  if (full && full.items) full.items[index] = item;
  if (state.task && state.task.id === taskId) {
    state.task.items[index] = item;
    if (state.taskCache) state.taskCache[taskId] = state.task;
  }
}

async function showItem() {
  const item = currentItem();
  const empty = $("empty");
  const err = $("item-error");
  //-------------#
  // 换图/换任务才清选中；轮询同一张图时保留
  //-------------#
  const key = `${(state.task && state.task.id) || ""}#${state.itemIndex}`;
  if (state.selKey !== key) {
    state.selKey = key;
    state.selected = null;
    updateDelBoxButton();
  }
  if (!item) {
    empty.classList.remove("hidden");
    $("item-meta").textContent = "尚未加载任务";
    err.hidden = true;
    draw();
    return;
  }
  empty.classList.add("hidden");
  renderItemMeta(item);
  renderModelChips();
  renderCurFile();
  refreshSamButton();
  if (item.sam && (item.sam.status === "running" || item.sam.status === "queued")) startSamPoll();
  if (item.error && item.error.message) {
    err.hidden = false;
    err.textContent = item.error.message;
  } else {
    err.hidden = true;
  }
  const url = item.inputs && item.inputs[0] && item.inputs[0].url;
  if (!url) {
    state.image = null;
    draw();
    return;
  }
  const img = new Image();
  img.onload = () => {
    if (currentItem() !== item) return;
    state.image = img;
    draw();
  };
  img.onerror = () => {
    state.image = null;
    draw();
  };
  img.src = url;
}

function labelHue(label) {
  let h = 0;
  for (const ch of String(label)) h = (h * 31 + ch.charCodeAt(0)) >>> 0;
  return h % 360;
}

function colorFor(label, alpha) {
  const hue = labelHue(label);
  if (alpha == null) return `hsl(${hue}, 80%, 55%)`;
  return `hsla(${hue}, 80%, 55%, ${alpha})`;
}

function chipColor(label) {
  const hue = labelHue(label);
  const light = (hue >= 50 && hue <= 165) ? 24 : 30;
  return `hsl(${hue}, 72%, ${light}%)`;
}

function chipFill(label) {
  const hue = labelHue(label);
  return `hsl(${hue}, 40%, 92%)`;
}

function viewMetrics() {
  const canvas = $("view");
  const img = state.image;
  if (!img) return null;
  const cssW = canvas.clientWidth;
  const cssH = canvas.clientHeight;
  const fit = Math.min(cssW / img.naturalWidth, cssH / img.naturalHeight);
  const scale = fit * state.view.zoom;
  const drawW = img.naturalWidth * scale;
  const drawH = img.naturalHeight * scale;
  const offsetX = cssW / 2 - state.view.centerX * drawW;
  const offsetY = cssH / 2 - state.view.centerY * drawH;
  return { cssW, cssH, scale, offsetX, offsetY, drawW, drawH };
}

function draw() {
  const canvas = $("view");
  const dpr = window.devicePixelRatio || 1;
  const cssW = canvas.clientWidth;
  const cssH = canvas.clientHeight;
  canvas.width = Math.max(1, Math.round(cssW * dpr));
  canvas.height = Math.max(1, Math.round(cssH * dpr));
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, cssW, cssH);
  if (!state.image) return;
  const m = viewMetrics();
  ctx.drawImage(state.image, m.offsetX, m.offsetY, m.drawW, m.drawH);
  const item = currentItem();
  const regions = mergedRegions();
  const showBox = $("show-box").checked;
  const showMask = $("show-mask").checked;
  const showLabel = $("show-label").checked;
  const showConf = $("show-conf").checked;
  const useSam = samOn();
  regions.forEach((r) => {
    if (isLabelHidden(r.label, regionModelOf(r))) return;
    const color = colorFor(r.label);
    const isSel = sameSelection(state.selected, {
      taskId: r._taskId,
      itemIndex: r._itemIndex,
      regionIndex: r._index,
    });
    //-------------#
    // 勾了 SAM 就优先用补算出的 samPoints，没有（或该框 SAM 失败）退回 YOLOE 的 points
    //-------------#
    const maskPts = useSam && r.samPoints && r.samPoints.length >= 3 ? r.samPoints : r.points;
    if (showMask && maskPts && maskPts.length >= 3) {
      ctx.beginPath();
      maskPts.forEach((p, i) => {
        const x = m.offsetX + p.x * state.image.naturalWidth * m.scale;
        const y = m.offsetY + p.y * state.image.naturalHeight * m.scale;
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      });
      ctx.closePath();
      ctx.fillStyle = colorFor(r.label, isSel ? 0.45 : 0.28);
      ctx.fill();
      ctx.strokeStyle = isSel ? "#ffcc00" : color;
      ctx.lineWidth = isSel ? 3 : 1.5;
      ctx.stroke();
    }
    if (showBox && r.box) {
      const x = m.offsetX + r.box.x * state.image.naturalWidth * m.scale;
      const y = m.offsetY + r.box.y * state.image.naturalHeight * m.scale;
      const w = r.box.w * state.image.naturalWidth * m.scale;
      const h = r.box.h * state.image.naturalHeight * m.scale;
      ctx.strokeStyle = isSel ? "#ffcc00" : color;
      ctx.lineWidth = isSel ? 4 : 2;
      ctx.strokeRect(x, y, w, h);
      if (isSel) {
        ctx.strokeStyle = "#111";
        ctx.lineWidth = 1;
        ctx.setLineDash([4, 3]);
        ctx.strokeRect(x, y, w, h);
        ctx.setLineDash([]);
      }
    }
    if (!showLabel && !showConf) return;
    const parts = [];
    if (showLabel && r.label) parts.push(r.label);
    if (showConf) parts.push(Number(r.score || 0).toFixed(2));
    const text = parts.join(" ");
    if (!text || !r.box) return;
    const x = m.offsetX + r.box.x * state.image.naturalWidth * m.scale;
    const y = m.offsetY + r.box.y * state.image.naturalHeight * m.scale;
    ctx.font = "12px sans-serif";
    const tw = ctx.measureText(text).width + 8;
    ctx.fillStyle = color;
    ctx.fillRect(x, Math.max(0, y - 16), tw, 16);
    ctx.fillStyle = "#111";
    ctx.fillText(text, x + 4, Math.max(12, y - 4));
  });
}

function clientToNorm(ev) {
  const m = viewMetrics();
  if (!m) return null;
  const rect = $("view").getBoundingClientRect();
  const x = ev.clientX - rect.left;
  const y = ev.clientY - rect.top;
  return {
    nx: (x - m.offsetX) / (state.image.naturalWidth * m.scale),
    ny: (y - m.offsetY) / (state.image.naturalHeight * m.scale),
  };
}

async function submit(scope) {
  //-------------#
  // 已经打开一条任务时：同模型=追加到这条，换模型=开一条新任务
  //-------------#
  if (state.task) {
    if (taskBusy()) {
      refreshMainButton();
      return;
    }
    const item = currentItem();
    const st = item && String(item.status || "");
    if (scope === "current" && item && (st === "pending" || st === "queued")) {
      await runPending([state.itemIndex]);
      return;
    }
    if (scope === "all") {
      const pending = ((state.task.items || []).map((it, i) => (it && it.status === "pending" ? i : -1)).filter((i) => i >= 0));
      if (pending.length) {
        await runPending(pending);
        return;
      }
    }
    await appendToTask(scope === "current" ? "current" : "all");
    return;
  }
  if (!state.files.length) {
    setMsg("请先选择图片", true);
    return;
  }
  const model = $("model").value;
  if (!model) {
    setMsg("没有可用模型，请检查 config.json 权重路径", true);
    return;
  }
  const fd = new FormData();
  fd.append("model", model);
  fd.append("names", $("names").value);
  fd.append("conf", $("conf").value);
  fd.append("source", state.source || pickSource(state.files));
  fd.append("scope", scope === "current" ? "current" : "all");
  fd.append("index", String((state.preview && state.preview.index) || 0));
  const upload = state.files;
  if (!upload.length || !upload[0]) {
    setMsg("请先选择图片", true);
    return;
  }
  const limMB = (state.config && state.config.maxUploadMB) || 64;
  const upSize = upload.reduce((s, f) => s + (f.size || 0), 0);
  if (upSize / (1024 * 1024) > limMB) {
    setMsg(`选中 ${fmtMB(upSize)} MB，超过上限 ${limMB} MB`, true);
    return;
  }
  upload.forEach((f) => fd.append("files", f, f.name));
  state.busyScope = scope === "current" ? "current" : "all";
  refreshMainButton();
  $("submit").disabled = true;
  setMsg("提交中…");
  try {
    const created = await api("/api/tasks", { method: "POST", body: fd });
    const parsed = (created.params && created.params.names) || [];
    setMsg(`已排队 · ${parsed.length} 个词：${parsed.join(" | ")}`);
    state.itemIndex = 0;
    state.view = { zoom: 1, centerX: 0.5, centerY: 0.5 };
    await refreshTasks();
    await openTask(created.id);
  } catch (e) {
    setMsg(e.message, true);
  } finally {
    $("submit").disabled = false;
  }
}


function hideChipMenu() {
  const menu = $("chip-menu");
  if (!menu) return;
  menu.hidden = true;
  menu._label = "";
}

function showChipMenu(anchor, label) {
  const menu = $("chip-menu");
  if (!menu || !anchor) return;
  menu._label = label;
  menu.hidden = false;
  const r = anchor.getBoundingClientRect();
  const w = menu.offsetWidth || 148;
  let left = r.right - w;
  let top = r.bottom + 4;
  if (left < 8) left = 8;
  if (left + w > window.innerWidth - 8) left = window.innerWidth - w - 8;
  if (top + 80 > window.innerHeight) top = r.top - 80;
  menu.style.left = left + "px";
  menu.style.top = top + "px";
}

async function dropLabel(label, allItems) {
  await ensureGroupTasks(currentModelId());
  const targets = groupTargets(label, allItems);
  if (!targets.length) {
    setMsg("没找到含 " + label + " 的记录", true);
    return;
  }
  let ok = 0;
  let firstError = "";
  for (const target of targets) {
    try {
      const updated = await api(
        `/api/tasks/${target.taskId}/items/${target.index}/drop`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ labels: [label] }),
        },
      );
      applyDropTo(target.taskId, target.index, updated);
      ok += 1;
    } catch (err) {
      if (!firstError) firstError = err.message;
    }
  }
  draw();
  renderModelChips();
  renderItemMeta(currentItem());
  const scope = allItems ? "全部图" : "当前图";
  if (ok === targets.length) {
    setMsg("已删除" + scope + "中 " + label + " 的结果（" + ok + " 张）", false, 2600);
  } else {
    setMsg("已删除 " + ok + "/" + targets.length + " 里的 " + label + "，" + firstError, true);
  }
}

function bind() {

  const chipMenu = $("chip-menu");
  if (chipMenu && !chipMenu._bound) {
    chipMenu._bound = true;
    chipMenu.addEventListener("click", (ev) => {
      const btn = ev.target.closest("[data-chip-scope]");
      if (!btn) return;
      ev.stopPropagation();
      const label = chipMenu._label;
      const allItems = btn.getAttribute("data-chip-scope") === "all";
      hideChipMenu();
      if (!label) return;
      dropLabel(label, allItems).catch((err) => setMsg(err.message, true));
    });
    document.addEventListener("click", () => hideChipMenu());
    window.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") hideChipMenu();
    });
  }

  $("files").addEventListener("change", (e) => {
    onFilesPicked(e.target.files);
  });
  $("folder").addEventListener("change", (e) => {
    onFilesPicked(e.target.files);
  });
  $("submit").addEventListener("click", () => submit("all"));
  const oneBtn = $("submit-one");
  if (oneBtn) oneBtn.addEventListener("click", () => submit("current"));
  $("names").addEventListener("input", rememberNames);
  //-------------#
  // 换模型就换按钮文案（同模型追加 / 异模型新建）
  //-------------#
  $("model").addEventListener("change", () => { selectViewModel($("model").value); });
  $("prev").addEventListener("click", () => {
    if (!state.task) {
      //-------------#
      // 预览态：在已选文件里翻页
      //-------------#
      if (state.preview) showPreview(state.preview.index - 1);
      return;
    }
    state.itemIndex = Math.max(0, state.itemIndex - 1);
    showItem();
  });
  $("next").addEventListener("click", () => {
    if (!state.task) {
      if (state.preview) showPreview(state.preview.index + 1);
      return;
    }
    state.itemIndex = Math.min((state.task.items || []).length - 1, state.itemIndex + 1);
    showItem();
  });
  $("reset-view").addEventListener("click", () => {
    state.view = { zoom: 1, centerX: 0.5, centerY: 0.5 };
    draw();
  });
  $("del-box").addEventListener("click", (e) => {
    e.stopPropagation();
    deleteSelectedBox();
  });
  $("task-list").addEventListener("click", async (e) => {
    const delTask = e.target.closest("[data-del-task]");
    if (delTask) {
      //-------------#
      // 行尾 ×：第一下变成「确认删除」，第二下才真删；都不许把这条任务打开
      //-------------#
      e.stopPropagation();
      const id = delTask.getAttribute("data-del-task");
      if (!id) return;
      if (state.taskDelPending !== id) {
        armTaskDel(id);
        return;
      }
      await deleteTaskRecord(id);
      return;
    }
    const row = e.target.closest("[data-task]");
    if (!row) {
      // 点任务栏空白：收回待确认
      clearTaskDel();
      return;
    }
    clearTaskDel(false);
    const id = row.getAttribute("data-task");
    if (!id) return;
    if (state.task && state.task.id === id) {
      renderTaskList();
      return;
    }
    try {
      await openTask(id);
    } catch (err) {
      setMsg(err.message, true);
    }
  });
  //-------------#
  // 滚走也算放弃确认
  //-------------#
  document.addEventListener("scroll", () => clearTaskDel(), true);
  const onToggleDraw = () => {
    //-------------#
    // 框和掩膜都不显示了，选中也一并取消
    //-------------#
    if (!$("show-box").checked && !$("show-mask").checked) clearSelection();
    draw();
  };
  $("show-box").addEventListener("change", onToggleDraw);  $("show-mask").addEventListener("change", onToggleDraw);
  $("show-label").addEventListener("change", draw);
  $("show-conf").addEventListener("change", draw);
  const samBtn = $("btn-sam");
  if (samBtn) {
    samBtn.addEventListener("click", () => {
      const key = samKey();
      state.samErr[key] = "";
      requestCurrentSam();
    });
  }
  const tabs = $("side-tabs");
  if (tabs) {
    tabs.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-tab]");
      if (!btn) return;
      setSideTab(btn.getAttribute("data-tab"));
    });
  }
  const fl = $("file-list");
  if (fl) {
    fl.addEventListener("click", (e) => {
      const row = e.target.closest("[data-item]");
      if (!row || !state.task) return;
      const idx = Number(row.getAttribute("data-item"));
      if (!Number.isFinite(idx)) return;
      state.itemIndex = idx;
      showItem();
    });
  }
  $("model-chips").addEventListener("click", async (e) => {
    const del = e.target.closest("[data-del-model]");
    const delPh = e.target.closest("[data-del-ph]");
    const ph = e.target.closest("[data-ph]");
    const open = e.target.closest("[data-open-model]");
    if (delPh) {
      e.stopPropagation();
      const label = delPh.getAttribute("data-del-ph");
      const item = currentItem();
      if (!state.task || !item) return;
      if (item.status !== "success") {
        setMsg("这张图还没推理成功，暂不能删除结果", true);
        return;
      }
      if (!mergedCountFor(label) && !groupTargets(label, true).length) return;
      showChipMenu(delPh, label);
      return;
    }
    if (del) {
      const modelId = del.getAttribute("data-del-model");
      const g = modelGroups().find((x) => x.id === modelId);
      if (!state.task) return;
      if (!confirm("从这条任务去掉该模型的结果？")) return;
      try {
        const task = await api(`/api/tasks/${state.task.id}/models/${encodeURIComponent(modelId)}`, { method: "DELETE" });
        state.task = task;
        state.taskCache[task.id] = task;
        await refreshTasks();
        renderModelChips();
        draw();
        await showItem();
      } catch (err) {
        setMsg(err.message, true);
      }
      return;
    }
    if (ph) {
      const modelId = ph.getAttribute("data-model");
      const name = ph.getAttribute("data-ph");
      const set = hiddenSet(modelId);
      if (set.has(name)) set.delete(name);
      else set.add(name);
      renderModelChips();
      draw();
      return;
    }
    if (open) {
      selectViewModel(open.getAttribute("data-open-model"));
    }
  });

  const canvas = $("view");
  canvas.addEventListener("wheel", (ev) => {
    if (!state.image) return;
    ev.preventDefault();
    const before = clientToNorm(ev);
    const factor = ev.deltaY < 0 ? 1.12 : 1 / 1.12;
    state.view.zoom = Math.min(8, Math.max(1, state.view.zoom * factor));
    if (before) {
      const after = clientToNorm(ev);
      if (after) {
        state.view.centerX += before.nx - after.nx;
        state.view.centerY += before.ny - after.ny;
      }
    }
    state.view.centerX = Math.min(1.2, Math.max(-0.2, state.view.centerX));
    state.view.centerY = Math.min(1.2, Math.max(-0.2, state.view.centerY));
    draw();
  }, { passive: false });
  canvas.addEventListener("pointerdown", (ev) => {
    if (!state.image) return;
    state.drag = {
      x: ev.clientX, y: ev.clientY,
      cx: state.view.centerX, cy: state.view.centerY,
      moved: false,
    };
    canvas.setPointerCapture(ev.pointerId);
  });
  canvas.addEventListener("pointermove", (ev) => {
    if (!state.drag || !state.image) return;
    const dx = ev.clientX - state.drag.x;
    const dy = ev.clientY - state.drag.y;
    if (Math.abs(dx) > 3 || Math.abs(dy) > 3) state.drag.moved = true;
    const m = viewMetrics();
    state.view.centerX = state.drag.cx - dx / m.drawW;
    state.view.centerY = state.drag.cy - dy / m.drawH;
    draw();
  });
  canvas.addEventListener("pointerup", (ev) => {
    //-------------#
    // 没拖动才算「点一下」，用来选中框
    //-------------#
    const clicked = state.drag && !state.drag.moved;
    state.drag = null;
    if (clicked) handleCanvasClick(ev);
  });
  window.addEventListener("resize", draw);
  window.addEventListener("keydown", (ev) => {
    const tag = String((document.activeElement && document.activeElement.tagName) || "").toUpperCase();
    const typing = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";
    if (ev.key === "Delete" || ev.key === "Backspace") {
      if (typing || !state.selected) return;
      ev.preventDefault();
      deleteSelectedBox();
      return;
    }
    if (typing) return;
    if (ev.key === "ArrowLeft" || ev.key === "a" || ev.key === "A") $("prev").click();
    if (ev.key === "ArrowRight" || ev.key === "d" || ev.key === "D") $("next").click();
    if (ev.key === "Escape") clearSelection();
  });
  new ResizeObserver(draw).observe($("stage"));
  initResizers();
}

const SIDE_W_DEFAULT = 320;
const SIDE_W_MIN = 220;
const SIDE_W_MAX = 720;

function loadLayout() {
  try {
    const s = JSON.parse(localStorage.getItem("yoloe_review_layout") || "{}");
    const w = parseInt(s.sideW, 10);
    if (w) {
      const clamped = Math.min(SIDE_W_MAX, Math.max(SIDE_W_MIN, w));
      document.documentElement.style.setProperty("--side-w", clamped + "px");
    }
  } catch (_) {}
}

function saveLayout() {
  const css = getComputedStyle(document.documentElement);
  localStorage.setItem("yoloe_review_layout", JSON.stringify({
    sideW: parseInt(css.getPropertyValue("--side-w"), 10) || SIDE_W_DEFAULT,
  }));
}

function bindResizer(el, onMove) {
  el.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    e.preventDefault();
    el.setPointerCapture(e.pointerId);
    el.classList.add("active");
    const move = (ev) => {
      if (ev.pointerId !== e.pointerId) return;
      onMove(ev);
    };
    const up = (ev) => {
      if (ev.pointerId !== e.pointerId) return;
      el.classList.remove("active");
      el.removeEventListener("pointermove", move);
      el.removeEventListener("pointerup", up);
      el.removeEventListener("pointercancel", up);
      saveLayout();
      draw();
    };
    el.addEventListener("pointermove", move);
    el.addEventListener("pointerup", up);
    el.addEventListener("pointercancel", up);
  });
}

function initResizers() {
  loadLayout();
  const el = $("res-side");
  if (!el) return;
  bindResizer(el, (ev) => {
    const layout = document.querySelector(".layout").getBoundingClientRect();
    const w = Math.min(SIDE_W_MAX, Math.max(SIDE_W_MIN, layout.right - ev.clientX - 12));
    document.documentElement.style.setProperty("--side-w", w + "px");
    draw();
  });
}

async function main() {
  bind();
  state.samOn = false;
  //-------------#
  // 进页面就是干净空态：不恢复上次任务，历史结果去左下「历史任务」里点
  //-------------#
  try {
    fillConfig(await api("/api/config"));
    await refreshTasks();
  } catch (e) {
    $("server-meta").textContent = e.message;
  }
}

main();
