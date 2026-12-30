"use strict";
const $ = id => document.getElementById(id);
const token = location.hash.slice(1) || sessionStorage.getItem("key") || "";
if (location.hash) {
  sessionStorage.setItem("key", token);
  history.replaceState(null, "", "/");
}
const labels = {
  queued: "排队中", running: "执行中", pending: "待批准", saved: "已保存",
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

function switchProject(key) {
  drafts.set(project, $("prompt").value);
  project = key;
  sessionStorage.setItem("project", key);
  state = selected = current = parent = request = null;
  checked.clear();
  $("prompt").value = drafts.get(project) || "";
  for (const id of ["agents", "history", "source", "output", "details"]) $(id).replaceChildren();
  $("copy").hidden = $("resultActions").hidden = true;
  controls();
}

function controls() {
  $("projects").disabled = busy || !state?.projects.length;
  $("newProject").disabled = busy;
  $("newAgent").disabled = busy || !project || !state;
  $("reply").hidden = !parent;
  $("send").disabled = busy || !state || !checked.size || !$("prompt").value.trim();
  $("send").textContent = checked.size ? "发送 · " + checked.size : "发送";
  $("example").disabled = busy;
  $("prompt").readOnly = busy;
  for (const el of document.querySelectorAll("dialog .primary")) el.disabled = busy;
}

function roster() {
  $("projects").replaceChildren(...state.projects.map(p => new Option(p.name, p.id)));
  $("projects").value = project;
  $("title").textContent = state.projects.find(p => p.id === project)?.name || "项目对话";
  const container = $("agents");
  container.replaceChildren();
  for (const agent of state.agents) {
    const row = node("div", null, "agent");
    const label = node("label");
    const input = node("input");
    input.type = "checkbox";
    input.checked = checked.has(agent.id);
    input.disabled = !!parent;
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
    row.append(label, button("编辑", () => editAgent(agent)));
    container.append(row);
  }
}

function conversation(scroll) {
  const list = $("history");
  const prev = list.scrollTop;
  const atEnd = list.scrollHeight - list.clientHeight - prev < 40;
  list.replaceChildren();
  if (!state.jobs.length) {
    const empty = node("div", null, "empty");
    const step = !project ? 0 : !state.agents.length ? 1 : 2;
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
      const prefix = job.retry_of ? "重试 · " : job.parent ? "续聊 · " : "";
      list.append(node("div", prefix + job.prompt + (job.prompt.length === 180 ? "…" : ""), "question"));
    }
    const card = button(null, () => choose(job.id), "job");
    card.dataset.id = job.id;
    card.setAttribute("aria-pressed", job.id === selected);
    const line = node("div", null, "line");
    line.append(node("strong", job.name, "clip"), node("span", labels[job.status], "status " + job.status));
    card.append(line, node("small", state.engines[job.engine].label + " · " + time(job.created)),
      node("div", job.error || job.preview || labels[job.status], "preview"));
    list.append(card);
  }
  list.scrollTop = (scroll || atEnd) ? list.scrollHeight : prev;
}

function time(value) {
  return new Date(value).toLocaleString("zh-CN", {hour12: false});
}

function choose(id) {
  if (busy) return;
  selected = id;
  current = null;
  $("details").replaceChildren();
  $("output").textContent = $("source").textContent = "";
  $("copy").hidden = $("resultActions").hidden = true;
  for (const el of document.querySelectorAll(".job")) {
    el.setAttribute("aria-pressed", el.dataset.id === id);
  }
  refresh();
}

function inspect(job) {
  const box = $("details");
  box.replaceChildren();
  $("source").textContent = "";
  $("output").textContent = "";
  $("copy").hidden = !job?.output;
  $("resultActions").hidden = job?.status !== "saved";
  if (!job) {
    $("output").append(node("p", "选择一条回复查看完整内容。"));
    box.append(node("p", "任务开始后可查看进度、审批与文件记录。"));
    return;
  }
  const engine = state.engines[job.engine];
  const configured = state.agents.find(agent => agent.id === job.agent);
  $("follow").hidden = engine.local || configured?.engine !== job.engine;
  $("source").textContent = job.name + " · " + engine.label;
  $("output").textContent = job.output || job.error || labels[job.status];
  const info = node("details");
  info.append(node("summary", "任务与配置快照"), node("pre",
    [job.prompt, job.role, job.model, job.id].filter(Boolean).join("\n\n")));
  box.append(node("strong", job.name), info);
  for (const origin of [job.parent, job.retry_of].filter(Boolean)) {
    box.append(button(origin === job.parent ? "查看上轮对话" : "查看原任务", () => choose(origin)));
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
  if (job.error) box.append(node("p", job.error, "error"));
  const run = action => mutate(action, {id: job.id, project: job.project});
  if (["queued", "running"].includes(job.status)) box.append(button("取消任务", () => run("cancel"), "danger"));
  if (["failed", "interrupted", "canceled"].includes(job.status)) {
    const retry = state.jobs.find(j => j.retry_of === job.id);
    if (retry) box.append(button("查看重试结果", () => choose(retry.id)));
    else {
      const agent = state.agents.find(a => a.id === job.agent);
      box.append(node("p", "重新发送原任务给 " + agent.name + " · " + state.engines[agent.engine].label),
        button("按当前配置重试", () => mutate("retry", {id: job.id, request: crypto.randomUUID()}), "primary"));
    }
  }
  if (["pending", "saved"].includes(job.status)) {
    box.append(node("h2", job.saved ? "交付文件" : "保存预览全文？"),
      node("p", "数据目录下的相对路径"), node("code", job.project + "/" + job.filename),
      node("p", "SHA-256"), node("code", job.digest));
    if (job.status === "pending") {
      const decide = action => mutate(action, {project: job.project, id: job.id, filename: job.filename,
        decision: job.decision, digest: job.digest});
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
    const id = selected || next.jobs[0]?.id;
    const detail = id ? await api("detail", {id, project: next.project}) : null;
    if (turn !== sequence) return;
    const old = state;
    state = next;
    project = next.project;
    selected = id;
    $("connection").textContent = "本机已连接";
    $("count").textContent = state.jobs.filter(j => j.status === "pending").length + " 待批准";
    const rosterChanged = !old || JSON.stringify([old.projects, old.agents]) !== JSON.stringify([state.projects, state.agents]);
    const historyChanged = !old || JSON.stringify(old.jobs) !== JSON.stringify(state.jobs);
    if (rosterChanged) roster();
    if (rosterChanged || scroll || historyChanged) conversation(scroll);
    const retryChanged = historyChanged && detail && ["failed", "interrupted", "canceled"].includes(detail.status);
    if (rosterChanged || retryChanged || JSON.stringify(current) !== JSON.stringify(detail)) {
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
    if (action === "project") {
      $("projectDialog").close();
      switchProject(result.project);
    }
    if (action === "agent") {
      $("agentDialog").close();
      if (!parent && checked.size < 4) checked.add(result.agent);
    }
    if (result.job) {
      selected = result.job;
      if (action === "dispatch") {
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
  editing = agent?.id;
  $("agentTitle").textContent = editing ? "编辑 Agent" : "添加 Agent";
  $("agentName").value = agent?.name || "";
  $("engine").replaceChildren(...Object.entries(state.engines).map(([key, item]) =>
    new Option(item.label + (item.available ? "" : " · 未检测到 CLI"), key)));
  $("engine").value = agent?.engine || Object.keys(state.engines).find(key => state.engines[key].available);
  $("role").value = agent?.role || "";
  $("model").value = agent?.model || "";
  $("engine").onchange();
  $("agentDialog").showModal();
}

$("engine").onchange = () => {
  const local = state.engines[$("engine").value].local;
  $("settings").hidden = local;
  $("notice").textContent = local ? "离线工具，按固定规则处理带表头的 CSV，不调用模型。" :
    "发送即通过本机 CLI 调用模型，可能计费。请先完成 CLI 登录。保存文件需要另行批准。";
};
$("newProject").onclick = () => {
  $("projectForm").reset();
  $("projectDialog").showModal();
};
$("newAgent").onclick = () => editAgent();
for (const el of document.querySelectorAll("[data-close]")) el.onclick = () => el.closest("dialog").close();
$("projects").onchange = () => {
  switchProject($("projects").value);
  refresh();
};
$("projectForm").onsubmit = e => {
  e.preventDefault();
  mutate("project", {name: $("projectName").value});
};
$("agentForm").onsubmit = e => {
  e.preventDefault();
  const fields = {id: editing, name: $("agentName").value, engine: $("engine").value};
  if (!$("settings").hidden) Object.assign(fields, {model: $("model").value, role: $("role").value});
  mutate("agent", fields);
};
$("prompt").oninput = controls;
$("example").onclick = () => {
  $("prompt").value = "item,units\nA,4\nB,7\nA,4\nC,";
  controls();
  $("prompt").focus();
};
$("compose").onsubmit = e => {
  e.preventDefault();
  if ($("send").disabled) return;
  const fields = {agents: [...checked], prompt: $("prompt").value, parent};
  const key = JSON.stringify(fields);
  if (request?.key !== key) request = {key, id: crypto.randomUUID()};
  mutate("dispatch", {...fields, request: request.id});
};
$("prompt").onkeydown = event => {
  if ((event.metaKey || event.ctrlKey) && event.key === "Enter") $("compose").requestSubmit();
};
function endReply() {
  parent = null;
  roster();
  controls();
}
$("clear").onclick = endReply;
$("follow").onclick = () => {
  if (!current || busy) return;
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
    message(error.message);
  }
};
controls();
async function poll() {
  if (!busy) await refresh();
  setTimeout(poll, 1400);
}
poll();
