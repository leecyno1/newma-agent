"use strict";
const $ = id => document.getElementById(id);
const token = location.hash.slice(1) || sessionStorage.getItem("key") || "";
if (location.hash) {
  sessionStorage.setItem("key", token);
  history.replaceState(null, "", "/");
}
const labels = {
  queued: "排队中", running: "执行中", pending: "待批准", saved: "已保存",
  conflict: "待核对", superseded: "已转整合稿",
  rejected: "已拒绝", canceled: "已取消", failed: "失败", interrupted: "已中断"
};
let project = sessionStorage.getItem("project") || "";
let state, selected, current, parent, editing;
let sequence = 0;
let busy = false;
let toastTimer;
let request;
const checked = new Set();
const drafts = new Map();

function node(tag, value, className) {
  const el = document.createElement(tag);
  if (value != null) el.textContent = value;
  if (className) el.className = className;
  return el;
}

function button(label, handler, cls) {
  const el = node("button", label, cls);
  el.type = "button";
  el.onclick = handler;
  return el;
}

function message(value) {
  const toast = $("toast");
  (document.querySelector("dialog[open]") || document.body).append(toast);
  toast.textContent = value;
  toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { toast.hidden = true; }, 5000);
}

async function api(action, fields = {}) {
  const response = await fetch("/api", {
    method: "POST", headers: {"Content-Type": "application/json", "X-Newma": token},
    body: JSON.stringify({action, project, ...fields})
  });
  const result = await response.json();
  if (!response.ok) throw Error(result.error || "请求失败");
  return result;
}

function clearMessage() {
  clearTimeout(toastTimer);
  $("toast").hidden = true;
}

function clearReview() {
  clearMessage();
  $("comparison").hidden = true;
  $("original").textContent = "";
  $("details").replaceChildren();
  $("output").textContent = $("source").textContent = "";
  $("copy").hidden = $("resultActions").hidden = true;
  current = null;
}

function switchProject(key) {
  clearReview();
  drafts.set(project, $("prompt").value);
  project = key;
  sessionStorage.setItem("project", key);
  state = selected = parent = request = transfer = null;
  tab = "tasks";
  search = "";
  $("folder").hidden = $("files").hidden = true;
  $("title").textContent = "项目对话";
  $("count").textContent = "";
  showTab(tab);
  checked.clear();
  $("prompt").value = drafts.get(project) || "";
  for (const id of ["agents", "history", "files", "recent", "directory"]) $(id).replaceChildren();
  controls();
}

function controls() {
  for (const el of document.querySelectorAll("#tabs button, #directory button")) {
    el.disabled = busy || !project || !state;
  }
  $("newProject").disabled = busy;
  $("openProject").hidden = !window.newmaFiles || !state?.desktop;
  $("openProject").disabled = busy;
  const linked = state?.projects.find(p => p.id === project)?.linked;
  $("assign").hidden = !window.newmaFiles || !linked || !!parent || !!transfer;
  $("assign").disabled = busy;
  const editingFiles = state?.agents.some(a => checked.has(a.id) && a.engine === "replace");
  $("send").hidden = !!editingFiles && !$("assign").hidden;
  $("assign").classList.toggle("primary", $("send").hidden);
  $("example").hidden = !!linked;
  $("newAgent").disabled = busy || !project || !state;
  $("reply").hidden = !parent && !transfer;
  $("send").disabled = $("send").hidden || busy || !state || !checked.size || !$("prompt").value.trim();
  $("send").textContent = checked.size ? "发送 · " + checked.size : "发送";
  $("example").disabled = busy;
  $("prompt").readOnly = busy;
  for (const el of document.querySelectorAll("dialog .primary")) el.disabled = busy;
}

let tab = "tasks";
let transfer;
let search = "";

function members() {
  const enabled = state.plugins.filter(p => p.enabled).map(p =>
    ({id: p.agent, name: p.name, engine: p.kind, plugin: true}));
  return [...state.agents, ...enabled];
}

function revisions(ids) {
  return Object.fromEntries(state.agents.filter(a => ids.has(a.id)).map(a => [a.id, a.revision]));
}

function showTab(key) {
  tab = key;
  for (const el of $("tabs").children) el.setAttribute("aria-pressed", el.id === key);
  $("history").hidden = key !== "tasks";
  $("directory").hidden = key === "tasks";
  $("compose").hidden = key !== "tasks";
  if (!state) return;
  $("title").textContent = key === "tasks"
    ? state.projects.find(p => p.id === project)?.name || "项目对话"
    : key === "bots" ? "项目机器人" : "插件市场";
  if (key === "tasks") {
    const card = document.querySelector('.job[aria-pressed="true"]');
    if (card) card.scrollIntoView({block: "nearest"});
    return;
  }
  const panel = $("directory");
  panel.replaceChildren();
  if (key === "bots") {
    panel.append(button("添加机器人", () => editAgent(), "primary"));
    for (const agent of state.agents) {
      const card = node("article");
      card.append(node("strong", agent.name), node("p", state.engines[agent.engine].label),
        node("p", agent.role), button("编辑", () => editAgent(agent)),
        button("加入对话", () => join(agent.id)));
      panel.append(card);
    }
    return;
  }
  const field = node("input");
  field.type = "search";
  field.placeholder = "搜索插件";
  field.setAttribute("aria-label", "搜索插件");
  field.value = search;
  const upload = node("input");
  upload.type = "file";
  upload.accept = ".json";
  upload.hidden = true;
  upload.onchange = () => previewRecipe(upload.files[0]);
  panel.append(field, upload, button("从本机导入项目插件", () => upload.click()),
    button("制作项目插件", createRecipe),
    node("p", "内置工具只处理本次输入。安装后需在当前项目启用，保存结果需逐次批准。"));
  const cards = node("div");
  panel.append(cards);
  field.oninput = () => {
    search = field.value;
    cards.replaceChildren();
    for (const item of [...state.plugins, ...state.recipes]) {
      if (!(item.name + (item.description || "")).includes(search.trim())) continue;
      const card = node("article");
      const installed = !!item.digest || item.installed;
      const operation = !installed ? "install" : item.enabled ? "disable" : "enable";
      const update = () => item.digest
        ? mutate("recipe", {digest: item.digest, operation})
        : mutate("plugin", {kind: item.kind, operation});
      card.append(node("strong", item.name),
        node("p", item.description || "项目文本 · " + item.digest.slice(0, 12)),
        button({install: "安装", enable: "启用", disable: "停用"}[operation], update));
      if (item.enabled) {
        card.append(button("用于对话", () => item.digest ? previewRecipe(null, item.digest) : join(item.agent), "primary"));
      }
      cards.append(card);
    }
    if (!cards.childElementCount) cards.append(node("p", "没有匹配的插件"));
  };
  field.oninput();
}

function join(id) {
  if (busy || !state) return;
  if (!checked.has(id) && checked.size >= 4) return message("最多选择四位参与者");
  if (parent || transfer) return message("请先结束续聊或转交");
  checked.add(id);
  showTab("tasks");
  roster();
  controls();
  $("prompt").focus();
}

function createRecipe() {
  const target = project;
  const roles = state.agents.filter(a => a.role);
  $("recipeForm").reset();
  $("recipeName").value = state.projects.find(p => p.id === project).name;
  $("recipeAgent").replaceChildren(new Option("自行填写", ""),
    ...roles.map(a => new Option(a.name, a.id)));
  $("recipeAgent").onchange = () => {
    const agent = roles.find(a => a.id === $("recipeAgent").value);
    if (agent) $("soul").value = agent.role;
  };
  $("recipeForm").onsubmit = async event => {
    event.preventDefault();
    const manifest = {format: "newma.project-plugin/v1", name: $("recipeName").value.trim(),
      soul: $("soul").value, skills: [], bot: null, page: null};
    const bytes = new TextEncoder().encode(JSON.stringify(manifest));
    const hash = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
    const digest = Array.from(hash, byte => byte.toString(16).padStart(2, "0")).join("");
    if (target === project && $("recipeDialog").open) {
      await previewRecipe(null, null, {manifest, digest});
    }
  };
  $("recipeDialog").showModal();
}

async function previewRecipe(file, digest, draft) {
  const target = project;
  try {
    let bundle;
    if (digest) bundle = await api("recipe", {operation: "open", digest});
    else if (draft) {
      bundle = await api("recipe", {operation: "preview", bundle: draft});
      if (!$("recipeDialog").open) return;
      $("recipeDialog").close();
    } else {
      if (!file) return;
      if (file.size > 1048576) throw Error("插件超过 1 MiB");
      const data = JSON.parse(await file.text());
      if (project !== target) return;
      bundle = await api("recipe", {operation: "preview", bundle: data});
    }
    if (project !== target) return;
    const m = bundle.manifest;
    $("recipeTitle").textContent = m.name;
    $("exportPath").textContent = "导出位置 · " + target + "/" + bundle.digest + ".newma.json";
    $("exportRecipe").onclick = () => {
      if (target === project) mutate("recipe", {operation: "export", bundle});
    };
    $("manifest").textContent = JSON.stringify(bundle, null, 2);
    $("useRecipe").textContent = digest ? "附加到草稿" : "安装到此项目";
    $("useRecipe").onclick = async () => {
      if (busy || project !== target) return;
      if (!digest) return mutate("recipe", {operation: "install", bundle});
      try {
        await api("recipe", {operation: "open", digest});
        if (project !== target) return;
        const prompt = [$("prompt").value, m.soul, m.bot?.instructions,
          ...m.skills.map(s => s.name + "\n" + s.text)].filter(Boolean).join("\n\n");
        if (!m.soul && !m.bot && !m.skills.length) return message("此插件仅有页面引用，请在 Desk 中打开");
        if (prompt.length > 24000) return message("超过草稿上限，请从预览中复制所需段落");
        $("prompt").value = prompt;
        $("bundleDialog").close();
        showTab("tasks");
        controls();
        $("prompt").focus();
      } catch (error) { message(error.message); }
    };
    $("bundleDialog").showModal();
  } catch (error) {
    message(error instanceof SyntaxError ? "无效的插件 JSON" : error.message);
  }
}

for (const el of $("tabs").children) el.onclick = () => showTab(el.id);

function roster() {
  const projectList = $("projects");
  projectList.replaceChildren();
  for (const item of state.projects) {
    const row = button(null, async () => {
      if (busy || item.id === project) return;
      switchProject(item.id);
      await refresh();
      if (project === item.id && state) remember();
    }, "folder");
    row.setAttribute("aria-pressed", item.id === project);
    if (item.id === project && state.directory) row.title = state.directory;
    row.append(node("span", item.name + (item.linked ? " ↗" : ""), "clip"));
    const counts = [item.active && item.active + " 执行", item.pending && item.pending + " 待批",
      item.conflicts && item.conflicts + " 待核对"].filter(Boolean);
    if (counts.length) row.append(node("small", counts.join(" · ")));
    projectList.append(row);
  }
  $("version").textContent = "v" + state.version;
  $("legacy").hidden = !state.desktop;
  $("folder").hidden = !project || !state.desktop;
  $("folder").href = "/folder/" + project;
  $("folder").textContent = state.projects.find(p => p.id === project)?.linked ? "交付目录" : "打开文件夹";
  const all = members();
  for (const id of checked) {
    if (!all.some(a => a.id === id)) checked.delete(id);
  }
  if (tab !== "tasks") showTab(tab);
  const container = $("agents");
  container.replaceChildren();
  for (const agent of all) {
    const row = node("div", null, "agent");
    const label = node("label");
    const input = node("input");
    input.type = "checkbox";
    input.checked = checked.has(agent.id);
    input.disabled = !!parent || (!!transfer && state.engines[agent.engine].local)
      || (agent.engine === "replace" && !window.newmaFiles);
    input.onchange = () => {
      if (input.checked && checked.size >= 4) {
        input.checked = false;
        return message("每次最多同时选择 4 个 Agent");
      }
      if (input.checked) checked.add(agent.id);
      else checked.delete(agent.id);
      controls();
    };
    const title = node("span", agent.name, "clip");
    title.append(node("small", state.engines[agent.engine].label));
    label.append(input, title);
    row.append(label, agent.plugin ? button("插件", () => showTab("plugins")) :
      button("编辑", () => editAgent(agent)));
    container.append(row);
  }
  const recent = $("recent");
  recent.replaceChildren();
  if (state.jobs.length) recent.append(node("strong", "最近任务"));
  const seen = new Set();
  for (const job of state.jobs) {
    if (seen.has(job.batch) || seen.size >= 6) continue;
    seen.add(job.batch);
    const link = button(job.prompt.split("\n")[0], () => choose(job.id), "clip");
    link.setAttribute("aria-pressed", state.jobs.some(j => j.id === selected && j.batch === job.batch));
    recent.append(link);
  }
}

function conversation(scroll) {
  const list = $("history");
  const prev = list.scrollTop;
  const atEnd = list.scrollHeight - list.clientHeight - prev < 40;
  list.replaceChildren();
  if (!state.jobs.length) {
    const empty = node("div", null, "empty");
    const step = !project ? 0 : !members().length ? 1 : 2;
    empty.append(node("h2", ["创建第一个项目", "组建你的团队", "开始一次对话"][step]),
      node("p", ["每个项目单独保存对话、Agent 配置与交付文件。",
        "连接已登录的 Qoder 或 Codex，或选择本机 CSV 工具试用。",
        "勾选左侧成员并输入任务。选择多位成员即可并行处理。"][step]));
    if (step < 2) empty.append(button(step ? "添加 Agent" : "新建项目",
      () => $(step ? "newAgent" : "newProject").click(), "primary"));
    list.append(empty);
  }
  let batch;
  for (const job of [...state.jobs].reverse()) {
    if (job.batch !== batch) {
      batch = job.batch;
      const prefix = job.retry_of ? "重试 · " : job.parent && !job.restoring ? "续聊 · " : "";
      list.append(node("div", prefix + job.prompt + (job.prompt.length === 180 ? "…" : ""), "question"));
    }
    const card = button(null, () => choose(job.id), "job");
    card.dataset.id = job.id;
    card.setAttribute("aria-pressed", job.id === selected);
    const line = node("div", null, "line");
    line.append(node("strong", job.name, "clip"), node("span", labels[job.status], "status " + job.status));
    const author = job.merged_from ? "本机整合" : state.engines[job.engine].label;
    const preview = job.status === "superseded" ? job.preview : job.error || job.preview;
    card.append(line, node("small", author + " · " + time(job.created)),
      node("div", preview || labels[job.status], "preview"));
    list.append(card);
  }
  list.scrollTop = (scroll || atEnd) ? list.scrollHeight : prev;
}

function time(value) {
  return new Date(value).toLocaleString("zh-CN", {hour12: false});
}

function remember() {
  api("select", {id: selected || null}).catch(error => message(error.message));
}

function choose(id) {
  if (busy) return;
  selected = id;
  remember();
  showTab("tasks");
  roster();
  deliveries();
  clearReview();
  for (const el of document.querySelectorAll(".job")) {
    el.setAttribute("aria-pressed", el.dataset.id === id);
  }
  document.querySelector('.job[aria-pressed="true"]')?.scrollIntoView({block: "nearest"});
  refresh();
}

function deliveries() {
  const files = $("files");
  files.replaceChildren();
  const saved = state.jobs.filter(job => job.status === "saved");
  files.hidden = !saved.length;
  if (!saved.length) return;
  files.append(node("summary", "项目文件 · " + saved.length));
  for (const job of saved) {
    const link = button(job.filename, () => choose(job.id), "clip");
    link.append(node("small", job.name + " · " + time(job.saved)));
    link.setAttribute("aria-pressed", job.id === selected);
    files.append(link);
  }
}

const lineEndings = {lf: "\n", crlf: "\r\n", cr: "\r"};

function endingOf(text) {
  const endings = new Set(text.match(/\r\n|\r|\n/g));
  if (endings.size > 1) return "";
  if (endings.has("\r\n")) return "crlf";
  return endings.has("\r") ? "cr" : "lf";
}

async function reviewConflict(job, binding) {
  const dialog = $("mergeDialog");
  const draft = $("mergeText");
  const ending = $("lineEnding");
  const submit = $("submitMerge");
  const repick = $("repick");
  let disk;
  const content = () => draft.value.replace(/\r\n|\r|\n/g, lineEndings[ending.value]);
  const update = () => {
    submit.disabled = !ending.value || content() === disk.original;
  };
  async function pick() {
    repick.disabled = submit.disabled = true;
    try {
      const file = await window.newmaFiles.pick(job.project);
      if (current?.id !== job.id || current.decision !== job.decision || (disk && !dialog.open)) return;
      if (file.error) return message(file.error);
      if (!file.ticket) return;
      if (file.filename !== job.filename) return message("请选择原文件 · " + job.filename);
      clearMessage();
      const keepDraft = disk && (!ending.value || content() !== disk.original);
      disk = file;
      $("mergeDisk").textContent = file.original;
      if (keepDraft) {
        message("已保留整合稿，请核对更新后的磁盘内容。");
      } else {
        draft.value = file.original;
        ending.value = endingOf(file.original);
      }
    } catch {
      message("无法核对文件，请检查工作台连接。");
    } finally {
      repick.disabled = false;
      if (disk) update();
    }
  }
  await pick();
  if (!disk) return;
  $("mergeFile").textContent = job.filename;
  $("mergeBase").textContent = job.edit.original;
  $("proposalLabel").textContent = job.name + " · 原提案";
  $("mergeProposal").textContent = job.output;
  draft.oninput = ending.onchange = update;
  repick.onclick = pick;
  $("mergeForm").onsubmit = event => {
    event.preventDefault();
    mutate("reconcile", {...binding, ticket: disk.ticket, version: disk.version, output: content()});
  };
  dialog.onclose = () => {
    for (const id of ["mergeBase", "mergeProposal", "mergeDisk", "mergeFile", "proposalLabel"]) {
      $(id).textContent = "";
    }
    draft.value = "";
    draft.oninput = ending.onchange = repick.onclick = $("mergeForm").onsubmit = null;
    clearMessage();
  };
  dialog.showModal();
  draft.focus();
}

function inspect(job) {
  const box = $("details");
  box.replaceChildren();
  $("source").textContent = "";
  $("output").textContent = "";
  $("comparison").hidden = !job?.edit;
  $("original").textContent = job?.edit?.original || "";
  $("copy").hidden = !job?.output;
  $("resultActions").hidden = job?.status !== "saved";
  if (!job) {
    $("output").append(node("p", "选择一条回复查看完整内容。"));
    box.append(node("p", "任务开始后可查看进度、审批与文件记录。"));
    return;
  }
  const engine = state.engines[job.engine];
  $("transfer").hidden = !state.agents.some(a => !state.engines[a.engine].local);
  const configured = state.agents.find(agent => agent.id === job.agent);
  $("follow").hidden = engine.local || configured?.engine !== job.engine;
  $("source").textContent = job.name + " · " + (job.edit?.filename || engine.label);
  $("output").textContent = job.output || job.error || labels[job.status];
  const info = node("details");
  info.append(node("summary", "任务与配置快照"), node("pre",
    [job.prompt, job.edit?.instruction, job.role, job.model, job.id].filter(Boolean).join("\n\n")));
  const siblings = state.jobs.filter(j => j.batch === job.batch);
  if (siblings.length > 1) {
    box.append(node("p", "同一任务 · " + siblings.length + " 位参与者"));
    for (const peer of siblings) {
      const link = button(peer.name + " · " + labels[peer.status], () => choose(peer.id), "peer");
      link.disabled = job.id === peer.id;
      box.append(link);
    }
  }
  box.append(node("strong", job.name), info);
  if (job.merged_from) box.append(button("查看整合来源", () => choose(job.merged_from)));
  if (job.successor) box.append(button("查看整合稿", () => choose(job.successor)));
  if (job.transfer) box.append(button("查看转交来源", () => choose(job.transfer)));
  for (const origin of [job.parent, job.retry_of].filter(Boolean)) {
    const label = job.edit && origin === job.parent ? "查看恢复来源" : "查看上轮对话";
    box.append(button(origin === job.parent ? label : "查看原任务", () => choose(origin)));
  }
  const steps = node("div");
  for (const [name, date] of [["已提交", job.created], ["开始执行", job.started],
      ["执行结束", job.ended], ["文件已保存", job.saved]]) {
    if (!date) continue;
    const item = node("div", name, "step");
    item.append(node("time", time(date)));
    steps.append(item);
  }
  box.append(steps, node("span", labels[job.status], "status " + job.status));
  if (job.error && !job.successor) box.append(node("p", job.error, "error"));
  const run = action => mutate(action, {id: job.id, project: job.project});
  if (["queued", "running"].includes(job.status)) box.append(button("取消任务", () => run("cancel"), "danger"));
  if (["failed", "interrupted", "canceled"].includes(job.status)) {
    const retry = state.jobs.find(j => j.retry_of === job.id);
    if (retry) box.append(button("查看重试结果", () => choose(retry.id)));
    else {
      const agent = members().find(a => a.id === job.agent);
      if (!agent) return box.append(node("p", "重新启用插件后可重试"));
      box.append(node("p", "重新发送原任务给 " + agent.name + " · " + state.engines[agent.engine].label),
        button("按当前配置重试", () => mutate("retry", {
          id: job.id, request: crypto.randomUUID(), revisions: revisions(new Set([agent.id]))
        }), "primary"));
    }
  }
  if (job.edit) {
    const location = node("details");
    location.append(node("summary", "项目位置"), node("code", state.directory));
    const original = node("details");
    original.open = job.status === "pending";
    original.append(node("summary", "原文 SHA-256"), node("code", job.edit.version.split(":").at(-1)));
    box.append(node("h2", job.saved ? "已写回项目" : "项目原文件"), location,
      node("code", job.edit.filename), original);
    if (job.merged_from) {
      const checksum = node("details");
      checksum.append(node("summary", "整合稿 SHA-256 · " + endingOf(job.output).toUpperCase()),
        node("code", job.digest));
      box.append(checksum);
    }
    if (job.status === "saved") box.append(button("生成恢复提案", () => run("restore")));
    if (job.status === "pending" || job.status === "conflict") {
      const binding = {project: job.project, id: job.id, filename: job.filename,
        decision: job.decision, digest: job.digest, base: job.edit.version};
      if (job.status === "pending") {
        box.append(button("批准并写回", () => mutate("approve", binding), "primary"));
      } else if (window.newmaFiles && state.desktop) {
        box.append(button("核对当前文件…", () => reviewConflict(job, binding), "review"));
      } else {
        box.append(node("p", "请在 Mac 桌面选择原文件，核对后整合。"));
      }
      box.append(button("拒绝修改", () => mutate("reject", binding), "danger"));
    }
    return;
  }
  if (["pending", "saved"].includes(job.status)) {
    box.append(node("h2", job.saved ? "交付文件" : "保存预览全文？"),
      node("p", "数据目录下的相对路径"), node("code", job.project + "/" + job.filename),
      node("p", "SHA-256"), node("code", job.digest));
    if (job.status === "pending") {
      const binding = {project: job.project, id: job.id, filename: job.filename,
        decision: job.decision, digest: job.digest};
      const decide = action => mutate(action, binding);
      box.append(button("更改文件名", () => {
        $("filename").value = job.filename.slice(0, -4);
        $("renameForm").onsubmit = event => {
          event.preventDefault();
          mutate("rename", {...binding, name: $("filename").value});
        };
        $("renameDialog").showModal();
      }));
      box.append(button("批准并保存", () => decide("approve"), "primary"),
        button("拒绝保存", () => decide("reject"), "danger"));
    }
  }
}

async function refresh(scroll = false) {
  const turn = ++sequence;
  try {
    const next = await api("state");
    if (turn !== sequence) return;
    if (project && !next.projects.some(p => p.id === project)) {
      switchProject("");
      return refresh();
    }
    const wanted = selected || next.selected;
    const id = next.jobs.some(job => job.id === wanted) ? wanted : next.jobs[0]?.id;
    const detail = id ? await api("detail", {id, project: next.project}) : null;
    if (turn !== sequence) return;
    const old = state;
    if (old && old.agents.some(a => checked.has(a.id) &&
        !next.agents.some(b => b.id === a.id && b.revision === a.revision))) {
      checked.clear();
      parent = null;
      message("成员配置已更新，请核对后重新选择。草稿已保留。");
    }
    state = next;
    project = next.project;
    selected = id;
    $("connection").textContent = "本机已连接";
    const conflicts = state.jobs.filter(j => j.status === "conflict").length;
    $("count").textContent = state.jobs.filter(j => j.status === "pending").length + " 待批准" +
      (conflicts ? " · " + conflicts + " 待核对" : "");
    const rosterChanged = !old || JSON.stringify([old.projects, old.agents, old.plugins, old.recipes]) !==
      JSON.stringify([state.projects, state.agents, state.plugins, state.recipes]);
    const historyChanged = !old || JSON.stringify(old.jobs) !== JSON.stringify(state.jobs);
    if (!old) showTab(tab);
    if (rosterChanged || historyChanged) roster();
    if (rosterChanged || scroll || historyChanged) conversation(scroll);
    if (!old || scroll) {
      document.querySelector('.job[aria-pressed="true"]')?.scrollIntoView({block: "nearest"});
    }
    if (historyChanged || current?.id !== detail?.id) deliveries();
    const retryChanged = historyChanged && detail && !["saved", "pending"].includes(detail.status);
    if (rosterChanged || retryChanged || (historyChanged && current?.batch === detail?.batch) || JSON.stringify(current) !== JSON.stringify(detail)) {
      if (current?.id !== detail?.id) $("paper").scrollTop = $("details").scrollTop = 0;
      current = detail;
      inspect(detail);
    }
    controls();
  } catch (error) {
    if (turn !== sequence) return;
    $("connection").textContent = "连接中断";
    message(error.message);
  }
}

async function mutate(action, fields) {
  if (busy) return;
  busy = true;
  sequence++;
  controls();
  try {
    const result = await api(action, fields);
    if (action === "reconcile") $("mergeDialog").close();
    if (action === "rename") $("renameDialog").close();
    if (action === "recipe") {
      $("bundleDialog").close();
      if (result.filename) message("插件已在项目文件夹回读核对 · " + result.filename.slice(0, 12));
    }
    if (action === "project") {
      $("projectDialog").close();
      switchProject(result.project);
    }
    if (action === "agent") {
      $("agentDialog").close();
      if (!parent && !transfer && checked.size < 4) checked.add(result.agent);
    }
    if (result.job) {
      clearReview();
      selected = result.job;
      if (action === "dispatch") {
        if (fields.assignments) $("editDialog").close();
        $("prompt").value = "";
        request = null;
        endReply();
      }
    }
    await refresh(!!result.job);
  } catch (error) {
    message(error.message);
  } finally {
    busy = false;
    controls();
  }
}

function editAgent(agent) {
  if (busy) return;
  editing = agent;
  $("agentTitle").textContent = editing ? "编辑 Agent" : "添加 Agent";
  $("agentName").value = agent?.name || "";
  const canEdit = state.directory && window.newmaFiles;
  const choices = Object.entries(state.engines).filter(([key]) =>
    key !== "text" && (key !== "replace" || canEdit || agent?.engine === key));
  $("engine").replaceChildren(...choices.map(([key, item]) =>
    new Option(item.label + (item.available ? "" : " · 未检测到 CLI"), key)));
  $("engine").value = agent?.engine || choices.find(([, item]) => item.available)[0];
  $("role").value = agent?.role || "";
  $("model").value = agent?.model || "";
  $("engine").onchange();
  $("agentDialog").showModal();
}

$("engine").onchange = () => {
  const local = state.engines[$("engine").value].local;
  $("settings").hidden = local;
  if ($("engine").value === "replace") {
    $("notice").textContent = "在已关联的项目中点「文件分工」，按「原文 => 新文」离线替换匹配文本。";
    return;
  }
  $("notice").textContent = local ? "离线工具，按固定规则处理带表头的 CSV，不调用模型。" :
    "发送即通过本机 CLI 调用模型，可能计费。请先完成 CLI 登录。保存文件需要另行批准。";
};
$("newProject").onclick = () => {
  $("projectForm").reset();
  $("projectDialog").showModal();
};
$("newAgent").onclick = () => editAgent();
for (const el of document.querySelectorAll("[data-close]")) el.onclick = () => el.closest("dialog").close();

$("projectForm").onsubmit = e => {
  e.preventDefault();
  mutate("project", {name: $("projectName").value});
};
$("agentForm").onsubmit = e => {
  e.preventDefault();
  const fields = {id: editing?.id, revision: editing?.revision,
    name: $("agentName").value, engine: $("engine").value};
  if (!$("settings").hidden) Object.assign(fields, {model: $("model").value, role: $("role").value});
  mutate("agent", fields);
};
$("openProject").onclick = async () => {
  if (busy) return;
  busy = true;
  sequence++;
  controls();
  try {
    const choice = await window.newmaFiles.open();
    if (choice.error) return message(choice.error);
    if (!choice.project) return;
    switchProject(choice.project);
    await refresh();
  } catch {
    message("打开项目失败，请检查本机工作台连接。");
  } finally {
    busy = false;
    controls();
  }
};

$("assign").onclick = () => {
  if (busy || !state) return;
  const targets = members().filter(a => checked.has(a.id));
  if (!targets.length) return message("请先勾选参与编辑的成员");
  if (targets.some(a => a.plugin || (state.engines[a.engine].local && a.engine !== "replace"))) {
    return message("文件分工支持 Qoder、Codex 和本机文本替换。请重新选择成员。");
  }
  const prompt = $("prompt").value.trim() || "按各自分工编辑文件";
  const rosterRevision = revisions(checked);
  const chosen = {};
  const dialog = $("editDialog");
  $("scope").textContent = $("title").textContent + " · " + prompt;
  $("assignments").replaceChildren();
  $("overlap").hidden = true;
  for (const agent of targets) {
    const entry = node("article");
    const line = node("div", null, "line");
    const assignment = node("input");
    const preview = node("details");
    const local = agent.engine === "replace";
    assignment.setAttribute("aria-label", agent.name + " 的分工");
    assignment.placeholder = local ? "原文 => 新文（替换全部匹配项）" : "单独分工，留空沿用对话任务";
    assignment.maxLength = 2400;
    const pick = button("选择文件", async () => {
      pick.disabled = true;
      try {
        const file = await window.newmaFiles.pick(project);
        if (!entry.isConnected || !dialog.open) return;
        if (file.error) return message(file.error);
        if (!file.ticket) return;
        chosen[agent.id] = {ticket: file.ticket, version: file.version, assignment};
        preview.replaceChildren(node("summary", file.filename + " · 查看原文"), node("pre", file.original));
        pick.textContent = "重新选择";
        const versions = Object.values(chosen).map(f => f.version);
        $("overlap").hidden = new Set(versions).size === versions.length;
      } catch {
        message("无法读取文件，请检查连接后重试。");
      } finally {
        pick.disabled = false;
      }
    });
    line.append(node("strong", agent.name + " · " + state.engines[agent.engine].label, "clip"), pick);
    entry.append(line, preview, assignment);
    $("assignments").append(entry);
  }
  $("editForm").onsubmit = event => {
    event.preventDefault();
    if (targets.some(a => !chosen[a.id])) return message("请为每位成员选择文件");
    const assignments = {};
    for (const [id, file] of Object.entries(chosen)) {
      assignments[id] = {ticket: file.ticket, instruction: file.assignment.value};
    }
    const fields = {agents: targets.map(a => a.id), revisions: rosterRevision, prompt, assignments};
    sendBatch(fields);
  };
  dialog.showModal();
};

function sendBatch(fields) {
  const key = JSON.stringify(fields);
  if (request?.key !== key) request = {key, id: crypto.randomUUID()};
  mutate("dispatch", {...fields, request: request.id});
}

$("prompt").oninput = controls;
$("example").onclick = () => {
  $("prompt").value = "item,units\nA,4\nB,7\nA,4\nC,";
  controls();
  $("prompt").focus();
};
$("compose").onsubmit = e => {
  e.preventDefault();
  if ($("send").hidden) return $("assign").click();
  if ($("send").disabled) return;
  const fields = {agents: [...checked], revisions: revisions(checked), prompt: $("prompt").value, parent,
    transfer: transfer?.id, sourceDigest: transfer?.digest};
  sendBatch(fields);
};
$("prompt").onkeydown = event => {
  if ((event.metaKey || event.ctrlKey) && event.key === "Enter") $("compose").requestSubmit();
};
function endReply() {
  parent = transfer = null;
  roster();
  controls();
}
$("clear").onclick = endReply;
$("transfer").onclick = () => {
  if (!current || busy || current.status !== "saved") return;
  parent = null;
  transfer = {id: current.id, digest: current.digest};
  checked.clear();
  $("reply").firstElementChild.textContent = "转交 " + current.filename + " · 请勾选接收机器人";
  $("clear").textContent = "取消转交";
  showTab("tasks");
  roster();
  controls();
  $("prompt").focus();
};
$("follow").onclick = () => {
  if (!current || busy) return;
  transfer = null;
  $("clear").textContent = "结束续聊";
  showTab("tasks");
  parent = current.id;
  checked.clear();
  checked.add(current.agent);
  $("reply").firstElementChild.textContent = "附上已保存的上下文 · " + current.name;
  roster();
  controls();
  $("prompt").focus();
};
$("copy").onclick = async () => {
  try {
    await navigator.clipboard.writeText($("output").textContent);
    message("已复制");
  } catch {
    message("请选中正文手动复制");
  }
};
$("read").onclick = async () => {
  const id = current?.id;
  try {
    const data = await api("read", {id});
    if (id !== current?.id) return;
    $("output").textContent = data.content;
    message("磁盘内容与审批版本一致");
  } catch (error) {
    if (id === current?.id) message(error.message);
  }
};
controls();
async function poll() {
  if (!busy) await refresh();
  setTimeout(poll, 1400);
}
poll();
