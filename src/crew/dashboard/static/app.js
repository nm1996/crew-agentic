"use strict";
// CREW dashboard. Read-only: polls /api and renders with textContent only
// (agent output is untrusted and is never parsed as HTML).

const POLL_RUNS_MS = 3000;
const POLL_DETAIL_MS = 1500;
const MAX_ACTIVITY_LINES = 400;
const ROLE_ORDER = ["director", "implementer", "reviewer", "evaluator"];

const state = { runId: null, detail: null, activityOffset: 0, activityRun: null };

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "style") node.style.cssText = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

const $ = (id) => document.getElementById(id);
const money = (v) => "$" + (v || 0).toFixed(2);

function stateClass(run) {
  if (run.state === "COMPLETED") return "ok";
  if (run.waiting_for_you) return "wait";
  if (run.terminal) return "bad";
  return "run";
}

function ago(iso) {
  if (!iso) return "";
  const s = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
  if (s < 60) return Math.round(s) + "s ago";
  if (s < 3600) return Math.round(s / 60) + "m ago";
  if (s < 86400) return Math.round(s / 3600) + "h ago";
  return new Date(iso).toLocaleDateString();
}

function hhmmss(iso) {
  return iso ? new Date(iso).toLocaleTimeString([], { hour12: false }) : "";
}

async function getJSON(url) {
  const res = await fetch(url, { cache: "no-store" });
  if (!res.ok) throw new Error(url + ": " + res.status);
  return res.json();
}

function setLive(ok) {
  $("live").textContent = ok ? "● live" : "● offline";
  $("live").classList.toggle("off", !ok);
}

// ---- run list ----------------------------------------------------------

async function refreshRuns() {
  try {
    const { runs } = await getJSON("/api/runs");
    setLive(true);
    $("no-runs").hidden = runs.length > 0;
    $("runs").replaceChildren(
      ...runs.map((run) =>
        el("li", { class: run.id === state.runId ? "active" : "", onclick: () => selectRun(run.id) },
          el("div", { class: "row" },
            el("span", { class: "pill " + stateClass(run) }, run.state.replaceAll("_", " ")),
            el("span", {}, money(run.cost_usd))),
          el("div", { class: "req" }, run.request),
          el("div", { class: "row" }, el("span", { class: "mono" }, run.id), el("span", {}, ago(run.created_at)))))
    );
    if (!state.runId && runs.length) selectRun(runs[0].id);
  } catch (e) {
    setLive(false);
  }
}

function selectRun(id) {
  if (state.runId === id) return;
  state.runId = id;
  state.detail = null;
  history.replaceState(null, "", "#" + id);
  $("activity").replaceChildren();
  state.activityOffset = 0;
  state.activityRun = id;
  refreshRuns();
  refreshDetail();
}

// ---- run detail --------------------------------------------------------

async function refreshDetail() {
  const id = state.runId;
  if (!id) return;
  try {
    const detail = await getJSON("/api/runs/" + encodeURIComponent(id));
    if (id !== state.runId) return;
    state.detail = detail;
    renderDetail(detail);
    await refreshActivity(id);
  } catch (e) {
    setLive(false);
  }
}

function renderDetail(d) {
  $("empty").hidden = true;
  $("run").hidden = false;
  $("run-id").textContent = d.id + "  ·  " + d.provider + (d.integration_branch ? "  ·  " + d.integration_branch : "");
  $("run-request").textContent = d.request;
  const pill = $("run-state");
  pill.textContent = d.state.replaceAll("_", " ");
  pill.className = "pill " + stateClass(d);
  $("run-cost").textContent = money(d.cost_usd);
  renderGate(d);
  renderStages(d);
  renderTasks(d.tasks);
  renderRoles(d.roles);
  renderVerification(d.verification);
  renderEvents(d.events);
}

function renderGate(d) {
  const gate = $("gate");
  const commands = {
    AWAITING_PLAN_APPROVAL: ["The plan is ready for you.", `crew plan ${d.id}`, `crew approve-plan ${d.id}`],
    AWAITING_FINAL_APPROVAL: ["The result is ready for you.", `crew report ${d.id}`, `crew accept ${d.id}`],
  }[d.state];
  gate.hidden = !commands;
  if (commands) {
    const [text, read, approve] = commands;
    gate.replaceChildren(el("strong", {}, "Waiting for you. "), text + " Read it with ",
      el("code", {}, read), " and decide with ", el("code", {}, approve), ".");
  }
  const failure = $("failure");
  failure.hidden = !d.failure_reason;
  if (d.failure_reason) {
    failure.replaceChildren(el("strong", {}, d.state.replaceAll("_", " ") + ": "), d.failure_reason);
  }
}

function renderStages(d) {
  const cls = stateClass(d);
  $("stages").replaceChildren(
    ...d.stages.map((name, i) => {
      let c = "";
      if (i < d.stage || (d.state === "COMPLETED" && i <= d.stage)) c = "done";
      if (i === d.stage) c = "current " + cls;
      const label = name === "Review" && d.correction_cycle ? `${name} (cycle ${d.correction_cycle})` : name;
      return el("li", { class: c }, label);
    })
  );
}

function depthOf(tasks) {
  const byKey = Object.fromEntries(tasks.map((t) => [t.key, t]));
  const memo = {};
  const depth = (key, seen = new Set()) => {
    if (key in memo) return memo[key];
    if (seen.has(key) || !byKey[key]) return 0;
    seen.add(key);
    const deps = byKey[key].dependencies.filter((k) => byKey[k]);
    memo[key] = deps.length ? 1 + Math.max(...deps.map((k) => depth(k, seen))) : 0;
    return memo[key];
  };
  return depth;
}

function renderTasks(tasks) {
  const done = tasks.filter((t) => t.status === "COMPLETED").length;
  $("task-count").textContent = tasks.length ? `${done}/${tasks.length} done` : "";
  if (!tasks.length) {
    const planning = ["CREATED", "ANALYZING", "PLANNING"].includes(state.detail?.state);
    $("dag").replaceChildren(el("p", { class: "muted" }, planning ? "No tasks yet — the Director is planning." : "No tasks."));
    return;
  }
  // Columns: planned tasks by dependency depth, then one column per correction cycle.
  const planned = tasks.filter((t) => t.kind !== "CORRECTION");
  const depth = depthOf(planned);
  const columns = new Map();
  for (const t of planned) {
    const key = "Wave " + (depth(t.key) + 1);
    if (!columns.has(key)) columns.set(key, []);
    columns.get(key).push(t);
  }
  for (const t of tasks.filter((t) => t.kind === "CORRECTION")) {
    const key = "Correction " + t.cycle;
    if (!columns.has(key)) columns.set(key, []);
    columns.get(key).push(t);
  }
  $("dag").replaceChildren(
    ...[...columns.entries()].map(([title, items]) =>
      el("div", { class: "col" }, el("div", { class: "col-title" }, title), ...items.map(taskCard)))
  );
}

function taskCard(t) {
  const meta = [];
  if (t.dependencies.length) meta.push("after " + t.dependencies.join(", "));
  if (t.attempt > 1) meta.push("attempt " + t.attempt);
  if (t.model) meta.push(t.model);
  if (t.changed_files.length) meta.push(t.changed_files.length + (t.changed_files.length === 1 ? " file" : " files"));
  return el("div", { class: "task " + t.status },
    el("div", { class: "key" }, el("span", {}, t.key), el("span", {}, t.status.toLowerCase())),
    el("div", { class: "title" }, t.title),
    meta.length ? el("div", { class: "meta" }, meta.join(" · ")) : null,
    t.commit ? el("div", { class: "meta mono" }, "commit " + t.commit) : null);
}

function renderRoles(roles) {
  const names = ROLE_ORDER.filter((r) => roles[r]);
  if (!names.length) {
    $("roles").replaceChildren(el("p", { class: "muted" }, "No agent has run yet."));
    return;
  }
  const max = Math.max(0.0001, ...names.map((r) => roles[r].cost_usd));
  $("roles").replaceChildren(
    ...names.flatMap((r) => {
      const info = roles[r];
      const color = `var(--${r})`;
      return [
        el("div", { class: "role" },
          el("span", { class: "name" }, el("span", { class: "dot" + (info.running ? " busy" : ""), style: `background:${color}` }), r),
          el("div", { class: "bar" }, el("span", { style: `width:${(100 * info.cost_usd) / max}%;background:${color}` })),
          el("span", { class: "amount" }, money(info.cost_usd)),
          el("span", { class: "count" },
            [(info.providers || []).map(providerLabel).join(" + "),
             `${info.executions} execution${info.executions === 1 ? "" : "s"}`,
             info.running ? `${info.running} working now` : ""].filter(Boolean).join(" · "))),
      ];
    })
  );
}

const PROVIDER_LABELS = { claude_code: "Claude", codex: "Codex", gemini: "Gemini", aider: "Aider", fake: "fake" };
const providerLabel = (name) => PROVIDER_LABELS[name] || name;

function renderVerification(items) {
  if (!items.length) {
    $("verification").replaceChildren(el("li", { class: "muted" }, "No test commands have run yet."));
    return;
  }
  $("verification").replaceChildren(
    ...items.slice(-8).map((c) => {
      const ok = c.exit_code === 0 && !c.timed_out;
      return el("li", {}, el("span", { class: ok ? "ok" : "bad" }, ok ? "✔" : "✘"),
        el("span", {}, (Array.isArray(c.argv) ? c.argv.join(" ") : String(c.argv)) + (c.timed_out ? " (timed out)" : "")));
    })
  );
}

function renderEvents(events) {
  const list = $("events");
  const atBottom = list.scrollHeight - list.scrollTop - list.clientHeight < 30;
  list.replaceChildren(
    ...events.map((e) => {
      const what = e.to ? `${e.from ? e.from + " → " : ""}${e.to}` : "";
      return el("li", {}, el("span", { class: "t" }, hhmmss(e.at)),
        el("span", { class: "ty" }, e.task ? `${e.type} · ${e.task}` : e.type),
        el("span", {}, [what, e.message].filter(Boolean).join("  ")));
    })
  );
  if (atBottom) list.scrollTop = list.scrollHeight;
}

async function refreshActivity(id) {
  const data = await getJSON(`/api/runs/${encodeURIComponent(id)}/activity?offset=${state.activityOffset}`);
  if (id !== state.activityRun) return;
  if (data.offset < state.activityOffset) $("activity").replaceChildren();
  state.activityOffset = data.offset;
  const list = $("activity");
  if (!data.lines.length) {
    if (!list.children.length) list.append(el("li", { class: "muted", "data-placeholder": "1" }, "Waiting for agent activity…"));
    return;
  }
  list.querySelector("[data-placeholder]")?.remove();
  const atBottom = list.scrollHeight - list.scrollTop - list.clientHeight < 30;
  for (const line of data.lines) list.append(el("li", { class: "new" }, line));
  while (list.children.length > MAX_ACTIVITY_LINES) list.firstChild.remove();
  if (atBottom) list.scrollTop = list.scrollHeight;
}

// ---- loop --------------------------------------------------------------

function tick() {
  $("clock").textContent = new Date().toLocaleTimeString([], { hour12: false });
}

document.addEventListener("DOMContentLoaded", () => {
  const fromHash = decodeURIComponent(location.hash.slice(1));
  if (fromHash) selectRun(fromHash);
  refreshRuns();
  tick();
  setInterval(tick, 1000);
  setInterval(refreshRuns, POLL_RUNS_MS);
  setInterval(() => {
    // Finished runs do not change; keep polling only while one is in progress.
    if (!state.detail || !state.detail.terminal) refreshDetail();
  }, POLL_DETAIL_MS);
});
