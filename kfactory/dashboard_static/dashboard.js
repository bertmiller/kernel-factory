"use strict";

const state = {
  runs: [],
  currentRunId: null,
  activeView: "dashboard",
  autoRefreshEnabled: true,
  autoRefreshTimer: null,
  refreshInFlight: false,
  userInteracting: false,
  lastInteractionTime: 0,
  individuals: { offset: 0, limit: 80, total: 0, items: [] },
  selectedIndividualId: null,
  sessions: [],
  sessionsById: new Map(),
  selectedSessionId: null,
  sessionStatusFilter: "all",
  sessionStream: "last",
  logViewMode: "codex",
  latestSessionLogPayload: null,
  sessionLogPollTimer: null,
  populations: [],
  promptTraces: {
    stage: "all",
    taskType: "all",
    status: "all",
    limit: 40,
    offset: 0,
    total: 0,
    items: [],
    stageCounts: {},
  },
  selectedPromptTraceId: null,
  selectedPromptTrace: null,
  promptDetailTab: "system",
  liveSessions: {
    autoRefreshEnabled: true,
    autoRefreshTimer: null,
    sessions: [],
    logPayloads: new Map(),
    selectedSessionId: null,
    agentOnly: false,
  },
};

const COLORS = ["#4a9fd4", "#7bc4ff", "#f5b66e", "#f67b9f", "#9ee87f", "#df9cff"];
const PROMPT_STAGES = [
  "all",
  "optimize",
];

function el(id) {
  return document.getElementById(id);
}

function buildQuery(params) {
  const parts = [];
  Object.entries(params).forEach(([key, value]) => {
    if (value === null || value === undefined || value === "") {
      return;
    }
    parts.push(`${encodeURIComponent(key)}=${encodeURIComponent(String(value))}`);
  });
  return parts.length > 0 ? `?${parts.join("&")}` : "";
}

async function fetchJSON(path, params = {}) {
  const url = `${path}${buildQuery(params)}`;
  const res = await fetch(url, { cache: "no-store" });
  const payload = await res.json();
  if (!res.ok) {
    const message = payload && payload.error ? payload.error : `HTTP ${res.status}`;
    throw new Error(message);
  }
  return payload;
}

function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#039;");
}

function formatNumber(value) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "n/a";
  }
  return Number(value).toLocaleString();
}

function formatCycles(value) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "n/a";
  }
  return Number(value).toFixed(1);
}

function formatDuration(seconds) {
  if (seconds === null || seconds === undefined || Number.isNaN(Number(seconds))) {
    return "-";
  }
  const total = Math.max(0, Math.floor(Number(seconds)));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h > 0) {
    return `${h}h${String(m).padStart(2, "0")}m`;
  }
  if (m > 0) {
    return `${m}m${String(s).padStart(2, "0")}s`;
  }
  return `${s}s`;
}

function formatTime(ts) {
  if (!ts && ts !== 0) {
    return "n/a";
  }
  try {
    return new Date(Number(ts) * 1000).toLocaleString();
  } catch {
    return "n/a";
  }
}

function makeStatusPill(status) {
  const cls = `status-pill status-${String(status || "").toLowerCase()}`;
  return `<span class="${cls}">${escapeHtml(status || "unknown")}</span>`;
}

function formatSessionTaskLabel(session) {
  const taskId = session.task_id || "";
  const taskType = session.task_type ? `(${session.task_type})` : "";
  const parent = session.parent_individual || null;
  if (!parent) {
    return `${escapeHtml(taskId)} ${taskType ? escapeHtml(taskType) : ""}`.trim();
  }
  const parts = [
    `p:${parent.id}`,
    `cycles:${formatCycles(parent.cycles)}`,
  ];
  if (parent.optimize_title) {
    parts.push(parent.optimize_title);
  }
  const parentSummary = parts.join(" | ");
  return `${escapeHtml(taskId)} ${taskType ? escapeHtml(taskType) : ""}<br/><span class="chart-note">${escapeHtml(parentSummary)}</span>`;
}

function setSectionPlaceholder(container, text) {
  container.innerHTML = `<p class="chart-note">${escapeHtml(text)}</p>`;
}

function getFilteredSessions() {
  const mode = String(state.sessionStatusFilter || "all");
  if (mode === "running") {
    return state.sessions.filter((item) => String(item.workspace_status || "") === "running");
  }
  if (mode === "finished") {
    return state.sessions.filter((item) => String(item.workspace_status || "") === "finished");
  }
  return state.sessions;
}

function setActiveView(view) {
  const validViews = ["dashboard", "live-sessions", "prompt-flow"];
  state.activeView = validViews.includes(view) ? view : "dashboard";

  const dashboardTab = el("view-tab-dashboard");
  const liveSessionsTab = el("view-tab-live-sessions");
  const promptTab = el("view-tab-prompt-flow");
  const dashboardPanel = el("view-dashboard");
  const liveSessionsPanel = el("view-live-sessions");
  const promptPanel = el("view-prompt-flow");

  if (!dashboardTab || !liveSessionsTab || !promptTab || !dashboardPanel || !liveSessionsPanel || !promptPanel) {
    return;
  }

  const isDashboard = state.activeView === "dashboard";
  const isLiveSessions = state.activeView === "live-sessions";
  const isPromptFlow = state.activeView === "prompt-flow";

  dashboardTab.classList.toggle("active", isDashboard);
  dashboardTab.setAttribute("aria-selected", isDashboard ? "true" : "false");

  liveSessionsTab.classList.toggle("active", isLiveSessions);
  liveSessionsTab.setAttribute("aria-selected", isLiveSessions ? "true" : "false");

  promptTab.classList.toggle("active", isPromptFlow);
  promptTab.setAttribute("aria-selected", isPromptFlow ? "true" : "false");

  dashboardPanel.classList.toggle("active", isDashboard);
  dashboardPanel.setAttribute("aria-hidden", isDashboard ? "false" : "true");

  liveSessionsPanel.classList.toggle("active", isLiveSessions);
  liveSessionsPanel.setAttribute("aria-hidden", isLiveSessions ? "false" : "true");

  promptPanel.classList.toggle("active", isPromptFlow);
  promptPanel.setAttribute("aria-hidden", isPromptFlow ? "true" : "false");
}

async function loadRuns() {
  const payload = await fetchJSON("/api/runs");
  state.runs = payload.runs || [];
  const runSelect = el("run-select");
  runSelect.innerHTML = "";
  for (const run of state.runs) {
    const opt = document.createElement("option");
    opt.value = run.run_id;
    const status = run.status ? ` (${run.status})` : "";
    opt.textContent = `${run.run_id}${status}`;
    runSelect.appendChild(opt);
  }

  if (!state.currentRunId) {
    state.currentRunId = payload.default_run_id || (state.runs[0] && state.runs[0].run_id) || null;
  }
  if (state.currentRunId) {
    runSelect.value = state.currentRunId;
  }
}

function syncIslandFilter(populations) {
  const filter = el("filter-island");
  const prevValue = filter.value;
  filter.innerHTML = `<option value="all">all islands</option>`;
  populations
    .slice()
    .sort((a, b) => a.island_id - b.island_id)
    .forEach((pop) => {
      const opt = document.createElement("option");
      opt.value = String(pop.island_id);
      opt.textContent = `island ${pop.island_id}`;
      filter.appendChild(opt);
    });
  if (prevValue && [...filter.options].some((opt) => opt.value === prevValue)) {
    filter.value = prevValue;
  }
}

function renderStats(overview) {
  const cards = el("stats-cards");
  const run = overview.run || {};
  const counts = overview.counts || {};
  const data = [
    ["Run Status", run.status || "unknown"],
    ["Best Cycles", formatCycles(run.best_cycles)],
    ["Best Individual", run.best_individual_id || "n/a"],
    ["Accepted", formatNumber(counts.accepted || 0)],
    ["Rejected", formatNumber(counts.rejected || 0)],
    ["Pending Tasks", formatNumber(counts.tasks_pending || 0)],
    ["Running Tasks", formatNumber(counts.tasks_running || 0)],
    ["Summaries", formatNumber(counts.summaries || 0)],
    ["Workspace Sessions", formatNumber(counts.workspace_sessions || 0)],
    ["Updated", formatTime(run.updated_at)],
  ];
  cards.innerHTML = data
    .map(
      ([label, value]) =>
        `<div class="stat-card"><div class="stat-label">${escapeHtml(label)}</div><div class="stat-value">${escapeHtml(
          value
        )}</div></div>`
    )
    .join("");
}

function renderProgressChart(progression) {
  const container = el("progress-chart");
  const series = progression.run_best_series || [];
  if (!series.length) {
    setSectionPlaceholder(container, "No accepted individuals with cycle data yet.");
    return;
  }

  const width = Math.max(320, Math.floor(container.clientWidth || 800));
  const height = 260;
  const pad = { left: 50, right: 16, top: 16, bottom: 28 };
  const innerWidth = width - pad.left - pad.right;
  const innerHeight = height - pad.top - pad.bottom;

  const acceptedValues = series.map((p) => Number(p.cycles));
  const bestValues = series.map((p) => Number(p.run_best_cycles));
  const yMinRaw = Math.min(...acceptedValues, ...bestValues);
  const yMaxRaw = Math.max(...acceptedValues, ...bestValues);
  const yPad = Math.max(1, (yMaxRaw - yMinRaw) * 0.08);
  const yMin = yMinRaw - yPad;
  const yMax = yMaxRaw + yPad;

  const toX = (idx) => {
    if (series.length <= 1) {
      return pad.left + innerWidth / 2;
    }
    return pad.left + (idx / (series.length - 1)) * innerWidth;
  };
  const toY = (value) => {
    if (yMax <= yMin) {
      return pad.top + innerHeight / 2;
    }
    return pad.top + ((yMax - value) / (yMax - yMin)) * innerHeight;
  };

  const acceptedPoints = series
    .map((point, idx) => `${toX(idx).toFixed(2)},${toY(Number(point.cycles)).toFixed(2)}`)
    .join(" ");
  const bestPoints = series
    .map((point, idx) => `${toX(idx).toFixed(2)},${toY(Number(point.run_best_cycles)).toFixed(2)}`)
    .join(" ");

  const last = series[series.length - 1];
  const yTicks = [0, 0.5, 1].map((f) => yMin + (yMax - yMin) * f);
  const grid = yTicks
    .map((tick) => {
      const y = toY(tick).toFixed(2);
      return `
        <line x1="${pad.left}" y1="${y}" x2="${width - pad.right}" y2="${y}" stroke="rgba(120,160,199,0.18)" stroke-width="1" />
        <text x="${pad.left - 8}" y="${y}" text-anchor="end" dominant-baseline="middle" fill="#8aa6c5" font-size="10">${formatCycles(
        tick
      )}</text>
      `;
    })
    .join("");

  const axisY = `<line x1="${pad.left}" y1="${pad.top}" x2="${pad.left}" y2="${height - pad.bottom}" stroke="rgba(140,180,220,0.42)" stroke-width="1" />`;
  const axisX = `<line x1="${pad.left}" y1="${height - pad.bottom}" x2="${width - pad.right}" y2="${
    height - pad.bottom
  }" stroke="rgba(140,180,220,0.42)" stroke-width="1" />`;

  container.innerHTML = `
    <svg viewBox="0 0 ${width} ${height}" width="100%" height="${height}" role="img" aria-label="run progression chart">
      ${grid}
      ${axisY}
      ${axisX}
      <polyline points="${acceptedPoints}" fill="none" stroke="rgba(130,184,255,0.42)" stroke-width="1.5" />
      <polyline points="${bestPoints}" fill="none" stroke="#4a9fd4" stroke-width="2.6" />
      <text x="${width - pad.right}" y="${pad.top + 12}" text-anchor="end" fill="#94abc2" font-size="10">accepted=${formatNumber(
        progression.accepted_samples || series.length
      )}</text>
      <text x="${width - pad.right}" y="${pad.top + 26}" text-anchor="end" fill="#4a9fd4" font-size="10">run best=${formatCycles(
        last.run_best_cycles
      )}</text>
      <text x="${pad.left}" y="${height - 8}" fill="#8aa6c5" font-size="10">accepted individual index</text>
    </svg>
    <div class="chart-note">Dim line: accepted cycles. Bright line: cumulative run-best cycles.</div>
  `;
}

function renderPopulationPanel(populations) {
  const bars = el("population-bars");
  const tableBody = el("population-table-body");
  if (!populations.length) {
    bars.innerHTML = `<p class="chart-note">No populations found.</p>`;
    tableBody.innerHTML = `<tr><td colspan="6">No population rows.</td></tr>`;
    return;
  }
  const maxGeneration = Math.max(1, ...populations.map((p) => Number(p.generation || 0)));
  bars.innerHTML = populations
    .slice()
    .sort((a, b) => a.island_id - b.island_id)
    .map((pop) => {
      const ratio = Math.max(0, Math.min(1, Number(pop.generation || 0) / maxGeneration));
      return `
      <div class="population-row">
        <strong>i${escapeHtml(pop.island_id)}</strong>
        <div class="population-track"><div class="population-fill" style="transform:scaleX(${ratio.toFixed(4)})"></div></div>
        <span>g${escapeHtml(pop.generation)}</span>
      </div>
    `;
    })
    .join("");
  tableBody.innerHTML = populations
    .slice()
    .sort((a, b) => a.island_id - b.island_id)
    .map(
      (pop) => `
    <tr>
      <td>${escapeHtml(pop.island_id)}</td>
      <td>${escapeHtml(pop.generation)}</td>
      <td>${escapeHtml(pop.accepted_in_generation)}</td>
      <td>${escapeHtml(pop.accepted_total)}</td>
      <td>${escapeHtml(pop.rejected_total)}</td>
      <td>${escapeHtml(formatCycles(pop.observed_best_cycles ?? pop.best_cycles))}</td>
    </tr>
  `
    )
    .join("");
}

async function loadOverviewAndProgress() {
  if (!state.currentRunId) {
    renderStats({ run: {}, counts: {} });
    setSectionPlaceholder(el("progress-chart"), "No run selected.");
    renderPopulationPanel([]);
    return;
  }
  const [overviewPayload, progressionPayload] = await Promise.all([
    fetchJSON("/api/overview", { run_id: state.currentRunId }),
    fetchJSON("/api/progression", { run_id: state.currentRunId }),
  ]);
  const overview = overviewPayload.overview || {};
  const progression = progressionPayload.progression || {};
  state.populations = overview.populations || [];
  renderStats(overview);
  renderProgressChart(progression);
  renderPopulationPanel(state.populations);
  syncIslandFilter(state.populations);
}

function selectedFilters() {
  const status = el("filter-status").value;
  const island = el("filter-island").value;
  const q = el("filter-query").value.trim();
  return {
    status,
    island_id: island === "all" ? null : island,
    q: q || null,
  };
}

async function loadIndividuals() {
  const body = el("individuals-body");
  if (!state.currentRunId) {
    body.innerHTML = `<tr><td colspan="9">No run selected.</td></tr>`;
    return;
  }
  const filters = selectedFilters();
  const payload = await fetchJSON("/api/individuals", {
    run_id: state.currentRunId,
    limit: state.individuals.limit,
    offset: state.individuals.offset,
    status: filters.status,
    island_id: filters.island_id,
    q: filters.q,
  });
  state.individuals.total = Number(payload.total || 0);
  state.individuals.items = payload.items || [];
  renderIndividualsTable();
}

function renderIndividualsTable() {
  const body = el("individuals-body");
  const items = state.individuals.items || [];
  if (!items.length) {
    body.innerHTML = `<tr><td colspan="9">No individual rows match the filters.</td></tr>`;
  } else {
    body.innerHTML = items
      .map((item) => {
        const selectedCls = Number(item.id) === Number(state.selectedIndividualId) ? "selected" : "";
        return `
        <tr data-id="${item.id}" class="${selectedCls}">
          <td>${item.id}</td>
          <td>${item.island_id}</td>
          <td>${item.generation}</td>
          <td>${makeStatusPill(item.status)}</td>
          <td>${escapeHtml(formatCycles(item.cycles))}</td>
          <td>${escapeHtml(item.backend || "")}</td>
          <td>${escapeHtml(item.parent_id || "")}</td>
          <td>${escapeHtml(item.metadata && item.metadata.task_id ? item.metadata.task_id : "")}</td>
          <td>${escapeHtml((item.metadata && item.metadata.reason) || "")}</td>
        </tr>
      `;
      })
      .join("");
  }

  const start = state.individuals.total === 0 ? 0 : state.individuals.offset + 1;
  const end = Math.min(state.individuals.offset + state.individuals.limit, state.individuals.total);
  el("page-label").textContent = `${start}-${end} of ${state.individuals.total}`;
  el("prev-page").disabled = state.individuals.offset <= 0;
  el("next-page").disabled = end >= state.individuals.total;

  [...body.querySelectorAll("tr[data-id]")].forEach((row) => {
    row.addEventListener("click", () => {
      const id = Number(row.getAttribute("data-id"));
      if (!Number.isFinite(id)) {
        return;
      }
      state.selectedIndividualId = id;
      renderIndividualsTable();
      loadIndividualDetail(id).catch((err) => {
        el("individual-detail").innerHTML = `<p>${escapeHtml(err.message)}</p>`;
      });
    });
  });
}

function renderMetrics(metrics) {
  if (!metrics || !metrics.length) {
    return "<p class='chart-note'>No recorded metric outputs for this individual.</p>";
  }
  return `
    <div class="table-wrap">
      <table>
        <thead><tr><th>Module</th><th>Version</th><th>Created</th><th>Payload</th></tr></thead>
        <tbody>
          ${metrics
            .map(
              (m) => `
            <tr>
              <td>${escapeHtml(m.module_name || "unknown")}</td>
              <td>${escapeHtml(m.module_version)}</td>
              <td>${escapeHtml(formatTime(m.created_at))}</td>
              <td class="mono">${escapeHtml(JSON.stringify(m.metrics))}</td>
            </tr>`
            )
            .join("")}
        </tbody>
      </table>
    </div>
  `;
}

function renderLineage(lineage) {
  const parent = lineage.parent;
  const secondaryParent = lineage.secondary_parent;
  const children = lineage.children || [];
  const insights = lineage.insights || [];

  const rowForParent = (label, p) =>
    p
      ? `<div class="kv"><div class="k">${label}</div><div class="v">#${p.id} i${p.island_id} g${p.generation} ${formatCycles(
          p.cycles
        )}</div></div>`
      : `<div class="kv"><div class="k">${label}</div><div class="v">n/a</div></div>`;

  return `
    <div class="detail-grid">
      ${rowForParent("Parent", parent)}
      ${rowForParent("Secondary Parent", secondaryParent)}
      <div class="kv"><div class="k">Children</div><div class="v">${children.length}</div></div>
      <div class="kv"><div class="k">Lineage Insights</div><div class="v">${insights.length}</div></div>
    </div>
    ${
      children.length
        ? `<details><summary>Children</summary><pre>${escapeHtml(
            children
              .map(
                (c) =>
                  `#${c.id} i${c.island_id} g${c.generation} ${c.status} cycles=${formatCycles(c.cycles)} backend=${
                    c.backend || "n/a"
                  }`
              )
              .join("\n")
          )}</pre></details>`
        : ""
    }
    ${
      insights.length
        ? `<details><summary>Lineage Insights</summary><pre>${escapeHtml(
            insights
              .map((i) => `[${i.strategy}] ${i.description} (delta=${formatCycles(i.delta)})`)
              .join("\n")
          )}</pre></details>`
        : ""
    }
  `;
}

function renderCodexLogRefs(backendLogs) {
  if (!backendLogs || !backendLogs.streams) {
    return "<p class='chart-note'>No backend log metadata found.</p>";
  }
  const rows = Object.entries(backendLogs.streams).map(([stream, entry]) => {
    return `
      <tr>
        <td>${escapeHtml(stream)}</td>
        <td>${entry.exists ? "yes" : "no"}</td>
        <td>${entry.size_bytes ? formatNumber(entry.size_bytes) : "-"}</td>
        <td class="mono">${escapeHtml(entry.path || "")}</td>
      </tr>
    `;
  });
  return `
    <div class="table-wrap">
      <table>
        <thead><tr><th>Stream</th><th>Exists</th><th>Bytes</th><th>Path</th></tr></thead>
        <tbody>${rows.join("")}</tbody>
      </table>
    </div>
  `;
}

function unquoteShellArg(value) {
  const text = String(value || "").trim();
  if (
    (text.startsWith("'") && text.endsWith("'")) ||
    (text.startsWith('"') && text.endsWith('"'))
  ) {
    return text.slice(1, -1);
  }
  return text;
}

function unwrapShellCommand(command) {
  const text = String(command || "").trim();
  const wrappers = [
    /^\/bin\/zsh -lc\s+([\s\S]+)$/,
    /^zsh -lc\s+([\s\S]+)$/,
    /^\/bin\/bash -lc\s+([\s\S]+)$/,
    /^bash -lc\s+([\s\S]+)$/,
  ];
  for (const regex of wrappers) {
    const match = text.match(regex);
    if (match) {
      return unquoteShellArg(match[1]);
    }
  }
  return text;
}

function truncateInline(value, maxChars = 120) {
  const text = String(value || "").replace(/\s+/g, " ").trim();
  if (text.length <= maxChars) {
    return text;
  }
  return `${text.slice(0, Math.max(1, maxChars - 3))}...`;
}

function parseStdoutJsonl(rawText) {
  const raw = String(rawText || "");
  const lines = raw.split(/\r?\n/);
  const events = [];
  let parsedLines = 0;
  for (const line of lines) {
    const trimmed = line.trim();
    if (!trimmed) {
      continue;
    }
    try {
      const event = JSON.parse(trimmed);
      if (event && typeof event === "object") {
        events.push(event);
        parsedLines += 1;
      }
    } catch {
      continue;
    }
  }
  return {
    events,
    parsedLines,
    totalLines: lines.filter((line) => line.trim().length > 0).length,
  };
}

function summarizeOutputLines(output, maxLines = 5) {
  const lines = String(output || "").split(/\r?\n/);
  while (lines.length > 0 && lines[lines.length - 1] === "") {
    lines.pop();
  }
  if (!lines.length) {
    return ["(no output)"];
  }
  if (lines.length <= maxLines + 2) {
    return lines;
  }
  const headCount = Math.max(1, Math.ceil((maxLines - 1) / 2));
  const tailCount = Math.max(1, maxLines - headCount - 1);
  const omitted = Math.max(0, lines.length - headCount - tailCount);
  return [
    ...lines.slice(0, headCount),
    `... +${omitted} lines`,
    ...lines.slice(lines.length - tailCount),
  ];
}

function summarizeMessage(text, maxLines = 10, maxChars = 1200) {
  const allLines = String(text || "").split(/\r?\n/);
  let usedLines = allLines.slice(0, maxLines);
  let truncated = allLines.length > maxLines;
  let joined = usedLines.join("\n");
  if (joined.length > maxChars) {
    joined = `${joined.slice(0, Math.max(1, maxChars - 3))}...`;
    truncated = true;
  }
  return { preview: joined, truncated };
}

function extractCodeFences(text) {
  const source = String(text || "");
  const fences = [];
  const pattern = /```([^\n`]*)\n([\s\S]*?)```/g;
  let match = pattern.exec(source);
  while (match) {
    fences.push({
      full: match[0],
      language: String(match[1] || "").trim(),
      code: String(match[2] || ""),
    });
    match = pattern.exec(source);
  }
  return fences;
}

function summarizeNarrativeText(text, maxLines = 10, maxChars = 1200) {
  const raw = String(text || "");
  const fences = extractCodeFences(raw);
  if (!fences.length) {
    return {
      ...summarizeMessage(raw, maxLines, maxChars),
      codeBlocks: [],
    };
  }

  const replaced = raw.replace(/```([^\n`]*)\n([\s\S]*?)```/g, (_all, lang, code) => {
    const lineCount = String(code || "")
      .split(/\r?\n/)
      .filter((line) => line.length > 0).length;
    const langSuffix = String(lang || "").trim() ? ` (${String(lang || "").trim()})` : "";
    return `[code block${langSuffix}: ${lineCount} lines]`;
  });

  return {
    ...summarizeMessage(replaced, maxLines, maxChars),
    codeBlocks: fences,
  };
}

function parseMaybeJsonText(text) {
  const trimmed = String(text || "").trim();
  if (!trimmed) {
    return null;
  }
  if (!(trimmed.startsWith("{") || trimmed.startsWith("["))) {
    return null;
  }
  try {
    const parsed = JSON.parse(trimmed);
    if (parsed && typeof parsed === "object") {
      return parsed;
    }
  } catch {
    return null;
  }
  return null;
}

function summarizeCommandOutput(output, maxLines = 5) {
  const raw = String(output || "");
  const parsed = parseMaybeJsonText(raw);
  if (parsed !== null) {
    const pretty = JSON.stringify(parsed, null, 2);
    const lines = summarizeOutputLines(pretty, maxLines);
    const truncated = lines.some((line) => /^\.\.\. \+\d+ lines$/.test(String(line)));
    return {
      lines,
      truncated,
      full: pretty,
      parsed,
      isJson: true,
    };
  }

  const lines = summarizeOutputLines(raw, maxLines);
  const truncated = lines.some((line) => /^\.\.\. \+\d+ lines$/.test(String(line)));
  return {
    lines,
    truncated,
    full: raw,
    parsed: null,
    isJson: false,
  };
}

function summarizeCommandResult(parsedOutput) {
  if (!parsedOutput || typeof parsedOutput !== "object") {
    return "";
  }
  const parts = [];
  if (Object.prototype.hasOwnProperty.call(parsedOutput, "correct")) {
    parts.push(`correct=${String(parsedOutput.correct)}`);
  }
  if (Object.prototype.hasOwnProperty.call(parsedOutput, "cycles")) {
    const cycles = parsedOutput.cycles;
    if (cycles && typeof cycles === "object" && Object.prototype.hasOwnProperty.call(cycles, "value")) {
      parts.push(`cycles=${String(cycles.value)}`);
    } else {
      parts.push(`cycles=${String(cycles)}`);
    }
  }
  if (!parts.length) {
    return "";
  }
  return parts.join(" ");
}

function classifyExplorationCommand(commandText) {
  const cmd = String(commandText || "").trim();
  const readMatch = cmd.match(/^cat\s+(.+)$/);
  if (readMatch) {
    const token = unquoteShellArg(readMatch[1].trim().split(/\s+/)[0] || "");
    if (token && !token.startsWith("-")) {
      return { kind: "read", path: token, label: `Read ${token}` };
    }
  }

  if (/^ls(\s|$)/.test(cmd)) {
    return { kind: "list", label: `List ${truncateInline(cmd, 110)}` };
  }

  if (/^(rg|grep|find)(\s|$)/.test(cmd)) {
    const quoted = cmd.match(/["']([^"']+)["']/);
    const query = quoted ? quoted[1] : cmd.split(/\s+/).slice(1).find((s) => !s.startsWith("-")) || cmd;
    const tailPathMatch = cmd.match(/\s([A-Za-z0-9_./-]+)$/);
    const maybePath = tailPathMatch ? tailPathMatch[1] : "";
    const label = maybePath && maybePath !== query ? `Search ${query} in ${maybePath}` : `Search ${query}`;
    return { kind: "search", label: truncateInline(label, 110) };
  }

  if (/^sed\s+-n\s+/.test(cmd)) {
    const tokens = cmd.split(/\s+/);
    const maybePath = tokens[tokens.length - 1];
    if (maybePath && !maybePath.startsWith("-")) {
      return { kind: "read", path: maybePath, label: `Read ${maybePath}` };
    }
  }

  return null;
}

function buildCodexTimelineCells(events) {
  const cells = [];
  const runningCommandCellById = new Map();

  function removeCommandCellAt(index) {
    if (!Number.isFinite(index) || index < 0 || index >= cells.length) {
      return;
    }
    cells.splice(index, 1);
    for (const [key, value] of runningCommandCellById.entries()) {
      if (value === index) {
        runningCommandCellById.delete(key);
      } else if (value > index) {
        runningCommandCellById.set(key, value - 1);
      }
    }
  }

  function appendExploration(exploration) {
    const lastCell = cells.length > 0 ? cells[cells.length - 1] : null;
    if (lastCell && lastCell.kind === "explored") {
      const lastOp = lastCell.ops.length > 0 ? lastCell.ops[lastCell.ops.length - 1] : null;
      if (exploration.kind === "read" && lastOp && lastOp.kind === "read") {
        if (!lastOp.paths.includes(exploration.path)) {
          lastOp.paths.push(exploration.path);
        }
      } else {
        lastCell.ops.push(
          exploration.kind === "read"
            ? { kind: "read", paths: [exploration.path] }
            : { kind: exploration.kind, label: exploration.label }
        );
      }
      return;
    }
    cells.push({
      kind: "explored",
      ops: [
        exploration.kind === "read"
          ? { kind: "read", paths: [exploration.path] }
          : { kind: exploration.kind, label: exploration.label },
      ],
    });
  }

  for (const event of events) {
    if (!event || typeof event !== "object" || !event.type || !event.item) {
      continue;
    }
    const item = event.item;
    const itemType = item.type;
    const eventType = String(event.type);

    if (itemType === "agent_message") {
      if (eventType === "item.completed") {
        cells.push({ kind: "assistant", text: String(item.text || "") });
      }
      continue;
    }
    if (itemType === "reasoning") {
      if (eventType === "item.completed") {
        cells.push({ kind: "reasoning", text: String(item.text || "") });
      }
      continue;
    }
    if (itemType !== "command_execution") {
      continue;
    }

    const itemId = String(item.id || "");
    const rawCommand = String(item.command || "");
    const normalizedCommand = unwrapShellCommand(rawCommand);
    const exploration = classifyExplorationCommand(normalizedCommand);

    if (eventType === "item.started") {
      if (exploration) {
        continue;
      }
      const runningCell = {
        kind: "command",
        command: truncateInline(normalizedCommand, 140),
        output: "",
        exitCode: null,
        status: "running",
      };
      cells.push(runningCell);
      if (itemId) {
        runningCommandCellById.set(itemId, cells.length - 1);
      }
      continue;
    }

    if (eventType !== "item.completed") {
      continue;
    }

    const exitCodeRaw = Number(item.exit_code);
    const commandStatus = Number.isFinite(exitCodeRaw) ? exitCodeRaw : null;

    if (commandStatus === 0 && exploration) {
      if (itemId && runningCommandCellById.has(itemId)) {
        removeCommandCellAt(runningCommandCellById.get(itemId));
      }
      appendExploration(exploration);
      continue;
    }

    const completedCell = {
      kind: "command",
      command: truncateInline(normalizedCommand, 140),
      output: String(item.aggregated_output || ""),
      exitCode: commandStatus,
      status: "completed",
    };

    if (itemId && runningCommandCellById.has(itemId)) {
      const idx = runningCommandCellById.get(itemId);
      runningCommandCellById.delete(itemId);
      if (Number.isFinite(idx) && idx >= 0 && idx < cells.length) {
        cells[idx] = completedCell;
        continue;
      }
    }

    cells.push(completedCell);
  }
  return cells;
}

function renderCodexTimelineCell(cell) {
  if (cell.kind === "assistant" || cell.kind === "reasoning") {
    const summary = summarizeNarrativeText(cell.text, 10, 1200);
    const lines = summary.preview.split(/\r?\n/);
    const bulletLines = [];
    if (lines.length > 0 && lines[0] !== "") {
      bulletLines.push(`• ${lines[0]}`);
      for (const line of lines.slice(1)) {
        bulletLines.push(`  ${line}`);
      }
    } else {
      bulletLines.push("•");
    }
    const title = cell.kind === "assistant" ? "Assistant" : "Reasoning";
    return `
      <div class="session-log-cell ${cell.kind}">
        <p class="cell-title">${escapeHtml(title)}</p>
        <pre>${escapeHtml(bulletLines.join("\n"))}</pre>
        ${
          summary.codeBlocks && summary.codeBlocks.length > 0
            ? `<details><summary>Show ${summary.codeBlocks.length} code block${
                summary.codeBlocks.length > 1 ? "s" : ""
              }</summary>${summary.codeBlocks
                .map((block, idx) => {
                  const lang = block.language ? ` (${block.language})` : "";
                  return `<p class="chart-note">Code block ${idx + 1}${escapeHtml(
                    lang
                  )}</p><pre>${escapeHtml(block.code)}</pre>`;
                })
                .join("")}</details>`
            : ""
        }
        ${
          summary.truncated
            ? `<details><summary>Show full text</summary><pre>${escapeHtml(String(cell.text || ""))}</pre></details>`
            : ""
        }
      </div>
    `;
  }

  if (cell.kind === "explored") {
    const lines = ["• Explored"];
    const ops = cell.ops || [];
    for (let i = 0; i < ops.length; i += 1) {
      const op = ops[i];
      const prefix = i === 0 ? "  └ " : "    ";
      if (op.kind === "read") {
        lines.push(`${prefix}Read ${op.paths.join(", ")}`);
      } else {
        lines.push(`${prefix}${op.label}`);
      }
    }
    return `
      <div class="session-log-cell explored">
        <p class="cell-title">Exploration</p>
        <pre>${escapeHtml(lines.join("\n"))}</pre>
      </div>
    `;
  }

  if (cell.kind === "command") {
    const lines = [];
    if (cell.status === "running") {
      lines.push(`• Running ${cell.command}`);
      if (!String(cell.output || "").trim()) {
        return `
      <div class="session-log-cell command">
        <p class="cell-title">Command</p>
        <pre>${escapeHtml(lines.join("\n"))}</pre>
      </div>
    `;
      }
    } else if (cell.exitCode !== null && Number(cell.exitCode) !== 0) {
      lines.push(`• Failed (${cell.exitCode}) ${cell.command}`);
    } else {
      lines.push(`• Ran ${cell.command}`);
    }
    const outputSummary = summarizeCommandOutput(cell.output, 5);
    const resultSummary = summarizeCommandResult(outputSummary.parsed);
    if (resultSummary) {
      lines.push(`  └ ${resultSummary}`);
    }
    const outputLines = outputSummary.lines;
    for (let i = 0; i < outputLines.length; i += 1) {
      lines.push(`${i === 0 ? "  └ " : "    "}${outputLines[i]}`);
    }
    return `
      <div class="session-log-cell command">
        <p class="cell-title">Command</p>
        <pre>${escapeHtml(lines.join("\n"))}</pre>
        ${
          outputSummary.truncated
            ? `<details><summary>Show full command output</summary><pre>${escapeHtml(
                outputSummary.full
              )}</pre></details>`
            : ""
        }
      </div>
    `;
  }

  return "";
}

function renderCodexTimeline(payload) {
  const parsed = parseStdoutJsonl(payload.content || "");
  const cells = buildCodexTimelineCells(parsed.events);
  const timelineEl = el("session-log-timeline");
  if (!cells.length) {
    timelineEl.innerHTML = `<p class="chart-note">No timeline cells found in this log segment.</p>`;
  } else {
    timelineEl.innerHTML = cells.map((cell) => renderCodexTimelineCell(cell)).join("");
  }
  return {
    events: parsed.events.length,
    parsedLines: parsed.parsedLines,
    totalLines: parsed.totalLines,
    cells: cells.length,
  };
}

// ---------------------------------------------------------------------------
// Claude stream-json timeline
// ---------------------------------------------------------------------------

function buildClaudeTimelineCells(events) {
  const cells = [];
  for (const event of events) {
    if (!event || typeof event !== "object" || !event.type) {
      continue;
    }
    const eventType = String(event.type);

    // Assistant messages — extract text from message.content array.
    if (eventType === "assistant") {
      const message = event.message;
      if (!message || typeof message !== "object") {
        continue;
      }
      const contentArr = Array.isArray(message.content) ? message.content : [];
      const textParts = [];
      const toolUses = [];
      for (const block of contentArr) {
        if (!block || typeof block !== "object") {
          continue;
        }
        if (block.type === "text" && block.text) {
          textParts.push(String(block.text));
        }
        if (block.type === "tool_use") {
          toolUses.push(block);
        }
      }
      if (textParts.length > 0) {
        cells.push({ kind: "assistant", text: textParts.join("\n") });
      }
      for (const tu of toolUses) {
        const toolName = String(tu.name || "unknown");
        const input = tu.input || {};
        cells.push({ kind: "tool_use", tool: toolName, input });
      }
      continue;
    }

    // Standalone tool_use event.
    if (eventType === "tool_use") {
      const toolName = String(event.name || (event.tool && event.tool.name) || "unknown");
      const input = event.input || (event.tool && event.tool.input) || {};
      cells.push({ kind: "tool_use", tool: toolName, input });
      continue;
    }

    // Tool result event.
    if (eventType === "tool_result") {
      const content = String(
        event.content || (event.tool_result && event.tool_result.content) || ""
      );
      const isError = Boolean(event.is_error || (event.tool_result && event.tool_result.is_error));
      cells.push({ kind: "tool_result", content, isError });
      continue;
    }

    // Final result.
    if (eventType === "result") {
      const resultText = String(event.result || "");
      if (resultText) {
        cells.push({ kind: "result", text: resultText });
      }
      continue;
    }
  }
  return cells;
}

function renderClaudeTimelineCell(cell) {
  if (cell.kind === "assistant") {
    const summary = summarizeNarrativeText(cell.text, 10, 1200);
    const lines = summary.preview.split(/\r?\n/);
    const bulletLines = [];
    if (lines.length > 0 && lines[0] !== "") {
      bulletLines.push(`\u2022 ${lines[0]}`);
      for (const line of lines.slice(1)) {
        bulletLines.push(`  ${line}`);
      }
    } else {
      bulletLines.push("\u2022");
    }
    return `
      <div class="session-log-cell assistant">
        <p class="cell-title">Assistant</p>
        <pre>${escapeHtml(bulletLines.join("\n"))}</pre>
        ${
          summary.codeBlocks && summary.codeBlocks.length > 0
            ? `<details><summary>Show ${summary.codeBlocks.length} code block${
                summary.codeBlocks.length > 1 ? "s" : ""
              }</summary>${summary.codeBlocks
                .map((block, idx) => {
                  const lang = block.language ? ` (${block.language})` : "";
                  return `<p class="chart-note">Code block ${idx + 1}${escapeHtml(
                    lang
                  )}</p><pre>${escapeHtml(block.code)}</pre>`;
                })
                .join("")}</details>`
            : ""
        }
        ${
          summary.truncated
            ? `<details><summary>Show full text</summary><pre>${escapeHtml(String(cell.text || ""))}</pre></details>`
            : ""
        }
      </div>
    `;
  }

  if (cell.kind === "tool_use") {
    const toolName = cell.tool;
    const inputSummary = summarizeToolInput(toolName, cell.input);
    return `
      <div class="session-log-cell command">
        <p class="cell-title">Tool: ${escapeHtml(toolName)}</p>
        <pre>\u2022 ${escapeHtml(toolName)} ${escapeHtml(inputSummary)}</pre>
      </div>
    `;
  }

  if (cell.kind === "tool_result") {
    const maxLen = 500;
    const content = String(cell.content || "");
    const display = content.length > maxLen ? content.slice(0, maxLen) + "..." : content;
    const label = cell.isError ? "Tool Result (error)" : "Tool Result";
    return `
      <div class="session-log-cell ${cell.isError ? "command" : "explored"}">
        <p class="cell-title">${escapeHtml(label)}</p>
        <pre>${escapeHtml(display)}</pre>
        ${
          content.length > maxLen
            ? `<details><summary>Show full output</summary><pre>${escapeHtml(content)}</pre></details>`
            : ""
        }
      </div>
    `;
  }

  if (cell.kind === "result") {
    const summary = summarizeNarrativeText(cell.text, 10, 1200);
    return `
      <div class="session-log-cell assistant">
        <p class="cell-title">Final Result</p>
        <pre>${escapeHtml(summary.preview)}</pre>
        ${
          summary.truncated
            ? `<details><summary>Show full result</summary><pre>${escapeHtml(String(cell.text || ""))}</pre></details>`
            : ""
        }
      </div>
    `;
  }

  return "";
}

function summarizeToolInput(toolName, input) {
  if (!input || typeof input !== "object") {
    return "";
  }
  const name = String(toolName || "").toLowerCase();
  if (name === "read") {
    return String(input.file_path || "");
  }
  if (name === "write") {
    return String(input.file_path || "");
  }
  if (name === "edit") {
    return String(input.file_path || "");
  }
  if (name === "glob") {
    return String(input.pattern || "");
  }
  if (name === "grep") {
    return String(input.pattern || "");
  }
  if (name === "bash") {
    const cmd = String(input.command || "");
    return cmd.length > 120 ? cmd.slice(0, 117) + "..." : cmd;
  }
  // Generic: show first string-valued key.
  for (const [, val] of Object.entries(input)) {
    if (typeof val === "string" && val.length > 0) {
      return val.length > 100 ? val.slice(0, 97) + "..." : val;
    }
  }
  return "";
}

function renderClaudeTimeline(payload) {
  const parsed = parseStdoutJsonl(payload.content || "");
  const cells = buildClaudeTimelineCells(parsed.events);
  const timelineEl = el("session-log-timeline");
  if (!cells.length) {
    timelineEl.innerHTML = `<p class="chart-note">No timeline cells found in this log segment.</p>`;
  } else {
    timelineEl.innerHTML = cells.map((cell) => renderClaudeTimelineCell(cell)).join("");
  }
  return {
    events: parsed.events.length,
    parsedLines: parsed.parsedLines,
    totalLines: parsed.totalLines,
    cells: cells.length,
  };
}

function setLogViewerMessage(message) {
  const pre = el("session-log-content");
  const timeline = el("session-log-timeline");
  pre.style.display = "block";
  timeline.classList.remove("show");
  pre.textContent = message;
  el("session-log-meta").textContent = message;
  state.latestSessionLogPayload = null;
}

function updateLogModeButtons(allowCodexStyle) {
  [...document.querySelectorAll(".log-mode-btn")].forEach((btn) => {
    const mode = btn.getAttribute("data-mode");
    const enabled = mode !== "codex" || Boolean(allowCodexStyle);
    btn.disabled = !enabled;
    btn.classList.toggle("active", mode === state.logViewMode);
  });
}

function renderSessionLogPayload(payload) {
  state.latestSessionLogPayload = payload;
  const pre = el("session-log-content");
  const timeline = el("session-log-timeline");
  const stream = state.sessionStream;
  // Timeline view works for both Codex JSONL stdout and Claude stream-json stdout.
  const sessionId = String(payload.backend_session_id || payload.codex_session_id || "");
  const isCodexSession = sessionId.startsWith("codex-");
  const isClaudeSession = sessionId.startsWith("claude-");
  const timelineAvailable = stream === "stdout" && Boolean(payload.exists) && (isCodexSession || isClaudeSession);
  if (state.logViewMode === "codex" && !timelineAvailable) {
    state.logViewMode = "raw";
  }
  updateLogModeButtons(timelineAvailable);

  const isPolling = Boolean(state.sessionLogPollTimer);
  const baseMeta = [
    `stream=${stream}`,
    `path=${payload.path || "n/a"}`,
    payload.truncated ? "truncated=true" : "truncated=false",
    payload.size_bytes != null ? `size=${formatNumber(payload.size_bytes)}B` : null,
    isPolling ? "LIVE (3s)" : null,
  ].filter(Boolean);

  if (state.logViewMode === "codex" && timelineAvailable) {
    const timelineMeta = isClaudeSession
      ? renderClaudeTimeline(payload)
      : renderCodexTimeline(payload);
    timeline.classList.add("show");
    pre.style.display = "none";
    el("session-log-meta").textContent =
      `${baseMeta.join(" | ")} | events=${timelineMeta.events} | cells=${timelineMeta.cells}`;
    return;
  }

  timeline.classList.remove("show");
  pre.style.display = "block";
  const body = payload.content || payload.error || "(empty)";
  pre.textContent = `${baseMeta.join(" | ")}\n\n${body}`;
  el("session-log-meta").textContent = baseMeta.join(" | ");
}

async function loadIndividualDetail(individualId) {
  if (!state.currentRunId) {
    return;
  }
  const payload = await fetchJSON("/api/individual", {
    run_id: state.currentRunId,
    id: individualId,
  });
  const individual = payload.individual || {};
  const evaluation = payload.evaluation;
  const summary = payload.summary;
  const task = payload.task;
  const workspaceSession = payload.workspace_session;
  const detail = el("individual-detail");

  const corePairs = [
    ["ID", individual.id],
    ["Status", individual.status],
    ["Island", individual.island_id],
    ["Generation", individual.generation],
    ["Cycles", formatCycles(individual.cycles)],
    ["Correctness", individual.correctness_ok ? "pass" : "fail"],
    ["Backend", individual.backend || "n/a"],
    ["Created", formatTime(individual.created_at)],
    ["Task ID", task ? task.id : "n/a"],
    ["Workspace Session", workspaceSession ? workspaceSession.id : "n/a"],
  ];

  const coreGrid = `
    <div class="detail-grid">
      ${corePairs
        .map(
          ([k, v]) => `<div class="kv"><div class="k">${escapeHtml(k)}</div><div class="v">${escapeHtml(v)}</div></div>`
        )
        .join("")}
    </div>
  `;

  const taskBlock = task
    ? `
      <details open>
        <summary>Task Context</summary>
        <pre>${escapeHtml(JSON.stringify(task, null, 2))}</pre>
      </details>
    `
    : "";

  const workspaceBlock = workspaceSession
    ? `
      <details>
        <summary>Workspace Session</summary>
        <pre>${escapeHtml(JSON.stringify(workspaceSession, null, 2))}</pre>
      </details>
    `
    : "";

  const evalBlock = evaluation
    ? `
      <details>
        <summary>Evaluation Output</summary>
        <pre>${escapeHtml(JSON.stringify(evaluation, null, 2))}</pre>
      </details>
    `
    : "";

  const summaryBlock = summary
    ? `
      <details>
        <summary>Model Summary</summary>
        <pre>${escapeHtml(JSON.stringify(summary.summary, null, 2))}</pre>
      </details>
    `
    : "";

  const sourceBlock = `
    <details>
      <summary>Source Code (${formatNumber(individual.source_line_count)} lines)</summary>
      <pre>${escapeHtml(individual.source_code || "")}</pre>
    </details>
  `;

  detail.innerHTML = `
    ${coreGrid}
    <h3>Lineage</h3>
    ${renderLineage(payload.lineage || {})}
    <h3>Metrics</h3>
    ${renderMetrics(payload.metrics || [])}
    <h3>Backend Log References</h3>
    ${renderCodexLogRefs(payload.backend_logs || {})}
    ${taskBlock}
    ${workspaceBlock}
    ${evalBlock}
    ${summaryBlock}
    ${sourceBlock}
  `;
}

function renderSessionsTable() {
  const visibleSessions = getFilteredSessions();
  const visibleIds = new Set(visibleSessions.map((item) => Number(item.id)));
  if (state.selectedSessionId && !visibleIds.has(Number(state.selectedSessionId))) {
    state.selectedSessionId = visibleSessions.length ? Number(visibleSessions[0].id) : null;
  }

  const body = el("sessions-body");
  if (!visibleSessions.length) {
    body.innerHTML = `<tr><td colspan="8">No workspace sessions found.</td></tr>`;
    el("selected-session-label").textContent = "No session selected";
    setLogViewerMessage("Select a workspace session to view logs.");
    updateSessionSelector();
    updateStreamSelector([]);
    updateLogModeButtons(false);
    return;
  }
  body.innerHTML = visibleSessions
    .map((session) => {
      const selected = Number(session.id) === Number(state.selectedSessionId) ? "selected" : "";
      const parent = session.parent_individual || null;
      const child = session.individual || null;
      const taskType = session.task_type || "";
      const parentCycles = parent ? formatCycles(parent.cycles) : "-";
      const childCycles = child && child.cycles != null ? formatCycles(child.cycles) : "-";
      const isFinished = String(session.workspace_status || "") === "finished";

      // Delta: parent - child (positive = improvement)
      let deltaHtml = "-";
      if (isFinished && parent && parent.cycles != null && child && child.cycles != null) {
        const delta = Number(parent.cycles) - Number(child.cycles);
        const pct = Number(parent.cycles) > 0 ? (delta / Number(parent.cycles) * 100) : 0;
        if (delta > 0) {
          deltaHtml = `<span class="delta-good">-${formatCycles(delta)} (${pct.toFixed(1)}%)</span>`;
        } else if (delta < 0) {
          deltaHtml = `<span class="delta-bad">+${formatCycles(Math.abs(delta))}</span>`;
        } else {
          deltaHtml = `<span class="delta-neutral">0</span>`;
        }
      }

      // Idea / optimize_title as a subtitle
      const idea = (parent && parent.optimize_title) || "";
      const ideaHtml = idea ? `<br/><span class="chart-note session-idea">${escapeHtml(idea.length > 60 ? idea.slice(0, 57) + "..." : idea)}</span>` : "";

      return `
      <tr data-session-id="${session.id}" class="${selected}">
        <td>${session.id}</td>
        <td>${escapeHtml(session.task_id || "-")} <span class="session-task-type">${escapeHtml(taskType)}</span>${ideaHtml}</td>
        <td>${escapeHtml((session.workspace_backend || "").toUpperCase())}</td>
        <td>${makeStatusPill(session.workspace_status || "unknown")}</td>
        <td class="mono">${escapeHtml(parentCycles)}</td>
        <td class="mono">${escapeHtml(childCycles)}</td>
        <td class="mono">${deltaHtml}</td>
        <td>${escapeHtml(formatDuration(session.duration_seconds))}</td>
      </tr>
    `;
    })
    .join("");

  [...body.querySelectorAll("tr[data-session-id]")].forEach((row) => {
    row.addEventListener("click", () => {
      const sessionId = Number(row.getAttribute("data-session-id"));
      if (!Number.isFinite(sessionId)) {
        return;
      }
      state.selectedSessionId = sessionId;
      renderSessionsTable();
      loadSessionLog({ resetToDefault: true }).catch((err) => {
        setLogViewerMessage(`Failed to load log: ${err.message}`);
      });
    });
  });

  if (state.selectedSessionId && !state.sessionsById.has(state.selectedSessionId)) {
    state.selectedSessionId = null;
  }
  updateSessionSelector();
  const selectedSession = state.selectedSessionId ? state.sessionsById.get(state.selectedSessionId) : null;
  if (selectedSession) {
    el("selected-session-label").textContent = `Session ${selectedSession.id} (task ${selectedSession.task_id || "-"})`;
    updateStreamSelector((selectedSession.backend_logs && selectedSession.backend_logs.available_streams) || []);
  } else {
    el("selected-session-label").textContent = "No session selected";
    updateStreamSelector([]);
    updateLogModeButtons(false);
  }
}

function updateSessionSelector() {
  const visibleSessions = getFilteredSessions();
  const select = el("session-log-select");
  if (!select) {
    return;
  }
  if (!visibleSessions.length) {
    select.innerHTML = `<option value="">No sessions</option>`;
    select.value = "";
    select.disabled = true;
    return;
  }
  select.disabled = false;
  select.innerHTML = visibleSessions
    .map((session) => {
      const available = (session.backend_logs && session.backend_logs.available_streams) || [];
      const logsLabel = available.length > 0 ? available.join(",") : "pending";
      const taskLabel = session.task_id ? `task ${session.task_id}` : "task -";
      return `<option value="${session.id}">#${session.id} ${taskLabel} ${session.workspace_status} [${logsLabel}]</option>`;
    })
    .join("");
  if (state.selectedSessionId && state.sessionsById.has(Number(state.selectedSessionId))) {
    select.value = String(state.selectedSessionId);
  } else {
    select.value = String(visibleSessions[0].id);
  }
}

function updateStreamSelector(availableStreams) {
  const select = el("session-stream-select");
  if (!select) {
    return;
  }
  const set = new Set(availableStreams || []);
  const ordered = ["last", "stdout", "stderr", "debug"];
  if (!state.selectedSessionId) {
    select.innerHTML = `<option value="">No logs</option>`;
    select.value = "";
    select.disabled = true;
    return;
  }
  select.disabled = false;
  select.innerHTML = ordered
    .map((stream) => {
      const enabled = set.has(stream);
      const suffix = enabled ? "" : " (n/a)";
      return `<option value="${stream}" ${enabled ? "" : "disabled"}>${stream}${suffix}</option>`;
    })
    .join("");

  if (!set.has(state.sessionStream)) {
    if (set.has("last")) {
      state.sessionStream = "last";
    } else if (set.size > 0) {
      state.sessionStream = [...set][0];
    } else {
      state.sessionStream = "last";
    }
  }
  select.value = state.sessionStream;
  if (!set.size) {
    select.value = "last";
  }
}

async function loadSessions() {
  if (!state.currentRunId) {
    state.sessions = [];
    state.sessionsById = new Map();
    renderSessionsTable();
    return;
  }
  const payload = await fetchJSON("/api/sessions", { run_id: state.currentRunId, limit: 160 });
  state.sessions = payload.items || [];
  state.sessionsById = new Map(state.sessions.map((item) => [Number(item.id), item]));
  if (!state.selectedSessionId && state.sessions.length > 0) {
    state.selectedSessionId = Number(state.sessions[0].id);
  }
  renderSessionsTable();
  await loadSessionLog();
}

function pickDefaultStream(session, available) {
  // Claude uses --output-format stream-json which writes stdout
  // incrementally, so prefer "stdout" for running Claude sessions.
  // Codex also emits live JSONL stdout as it runs.
  const backend = String(session && session.workspace_backend || "").toLowerCase();
  const isRunning = String(session && session.workspace_status || "") === "running";
  const sessionId = String(
    (session && session.backend_logs && session.backend_logs.session_id) || ""
  );
  const isClaude = backend.includes("claude") || sessionId.startsWith("claude-");
  const isCodex = backend.includes("codex") || sessionId.startsWith("codex-");
  if (isRunning && (isClaude || isCodex) && available.includes("stdout")) {
    return "stdout";
  }
  if (isRunning && (isClaude || isCodex) && !available.length) {
    return "stdout";
  }
  if (available.includes("last")) {
    return "last";
  }
  if (available.length > 0) {
    return available[0];
  }
  return "last";
}

function stopSessionLogPoll() {
  if (state.sessionLogPollTimer) {
    clearInterval(state.sessionLogPollTimer);
    state.sessionLogPollTimer = null;
  }
}

function startSessionLogPoll() {
  stopSessionLogPoll();
  const session = state.selectedSessionId
    ? state.sessionsById.get(Number(state.selectedSessionId))
    : null;
  const isRunning = String(session && session.workspace_status || "") === "running";
  if (!isRunning) {
    return;
  }
  state.sessionLogPollTimer = setInterval(() => {
    loadSessionLog({ skipStreamReset: true }).catch(() => {});
  }, 3000);
}

async function loadSessionLog({ skipStreamReset = false, resetToDefault = false } = {}) {
  if (!state.currentRunId || !state.selectedSessionId) {
    stopSessionLogPoll();
    setLogViewerMessage("Select a workspace session to view logs.");
    return;
  }
  const selectedSession = state.sessionsById.get(Number(state.selectedSessionId));
  const available = (selectedSession && selectedSession.backend_logs && selectedSession.backend_logs.available_streams) || [];
  if (resetToDefault || (!skipStreamReset && !available.includes(state.sessionStream))) {
    state.sessionStream = pickDefaultStream(selectedSession, available);
  }
  updateStreamSelector(available);
  const payload = await fetchJSON("/api/session-log", {
    run_id: state.currentRunId,
    session_id: state.selectedSessionId,
    stream: state.sessionStream,
    max_bytes: 0,
  });
  renderSessionLogPayload(payload);
  if (!skipStreamReset) {
    startSessionLogPoll();
  }
}

// ---------------------------------------------------------------------------
// Live Sessions (Overwatch Monitor)
// ---------------------------------------------------------------------------

function stopLiveSessionsAutoRefresh() {
  if (state.liveSessions.autoRefreshTimer) {
    clearInterval(state.liveSessions.autoRefreshTimer);
    state.liveSessions.autoRefreshTimer = null;
  }
}

function startLiveSessionsAutoRefresh() {
  stopLiveSessionsAutoRefresh();
  if (!state.liveSessions.autoRefreshEnabled) {
    return;
  }
  state.liveSessions.autoRefreshTimer = setInterval(() => {
    // Skip refresh if user is actively interacting
    const timeSinceInteraction = Date.now() - state.lastInteractionTime;
    if (!state.userInteracting && timeSinceInteraction > 1000) {
      loadLiveSessions().catch(() => {});
    }
  }, 500);
}

function setLiveSessionsAutoRefresh(enabled) {
  state.liveSessions.autoRefreshEnabled = Boolean(enabled);
  if (enabled) {
    startLiveSessionsAutoRefresh();
  } else {
    stopLiveSessionsAutoRefresh();
  }
}

async function loadLiveSessions() {
  if (!state.currentRunId) {
    state.liveSessions.sessions = [];
    state.liveSessions.logPayloads = new Map();
    state.liveSessions.selectedSessionId = null;
    renderLiveSessions();
    return;
  }

  try {
    const payload = await fetchJSON("/api/sessions", { run_id: state.currentRunId, limit: 200 });
    const allSessions = payload.items || [];
    const runningSessions = allSessions.filter((s) => String(s.workspace_status || "") === "running");
    state.liveSessions.sessions = runningSessions;

    const visibleIds = new Set(state.liveSessions.sessions.map((session) => Number(session.id)));
    if (!state.liveSessions.selectedSessionId || !visibleIds.has(Number(state.liveSessions.selectedSessionId))) {
      state.liveSessions.selectedSessionId = state.liveSessions.sessions.length
        ? Number(state.liveSessions.sessions[0].id)
        : null;
    }

    // Load logs for each session
    const logPromises = state.liveSessions.sessions.map(async (session) => {
      const sessionId = Number(session.id);
      const available = (session.backend_logs && session.backend_logs.available_streams) || [];
      const stream = pickDefaultStream(session, available);

      try {
        const tryStreams = [stream];
        if (stream !== "stdout" && String(session && session.workspace_status || "") === "running") {
          tryStreams.push("stdout");
        }
        const seenStreams = new Set();
        const uniqueStreams = [];
        for (const candidate of tryStreams) {
          if (!candidate || seenStreams.has(candidate)) {
            continue;
          }
          seenStreams.add(candidate);
          uniqueStreams.push(candidate);
        }
        let logPayload = null;
        for (const candidateStream of uniqueStreams) {
          const attempt = await fetchJSON("/api/session-log", {
            run_id: state.currentRunId,
            session_id: sessionId,
            stream: candidateStream,
            max_bytes: 0,
          });
          logPayload = attempt;
          if (attempt && attempt.exists) {
            break;
          }
        }
        return { sessionId, logPayload };
      } catch (err) {
        return { sessionId, logPayload: null };
      }
    });

    const results = await Promise.all(logPromises);
    results.forEach(({ sessionId, logPayload }) => {
      state.liveSessions.logPayloads.set(sessionId, logPayload);
    });

    renderLiveSessions();
  } catch (err) {
    const statusEl = el("ow-control-status");
    if (statusEl) {
      statusEl.textContent = `ERROR: ${err.message}`;
    }
    const streamEl = el("ow-log-stream");
    if (streamEl) {
      streamEl.innerHTML = `<div class="ow-log-placeholder">Failed to load session logs.</div>`;
    }
  }
}

function formatOwTimestamp(tsValue) {
  if (!tsValue && tsValue !== 0) {
    return "--:--:--.---";
  }
  const ts = typeof tsValue === "number" ? new Date(tsValue * 1000) : new Date(tsValue);
  if (Number.isNaN(ts.getTime())) {
    return "--:--:--.---";
  }
  const h = String(ts.getHours()).padStart(2, "0");
  const m = String(ts.getMinutes()).padStart(2, "0");
  const s = String(ts.getSeconds()).padStart(2, "0");
  const ms = String(ts.getMilliseconds()).padStart(3, "0");
  return `${h}:${m}:${s}.${ms}`;
}

function normalizeOwLevel(raw) {
  const level = String(raw || "").toLowerCase();
  if (!level) {
    return "debug";
  }
  if (level.includes("err") || level.includes("crit") || level.includes("fatal")) {
    return "error";
  }
  if (level.includes("warn") || level.includes("warning")) {
    return "warn";
  }
  if (level.includes("tool")) {
    return "tool";
  }
  if (level.includes("recv")) {
    return "recv";
  }
  if (level.includes("info") || level.includes("notice")) {
    return "info";
  }
  if (level.includes("debug")) {
    return "debug";
  }
  return "info";
}

function highlightOwLogText(rawText) {
  let html = escapeHtml(rawText);
  // Unescape single quotes — safe for element content, avoids showing &#039;
  html = html.replace(/&#039;/g, "'");
  var markers = [];

  function mark(cls, content) {
    var idx = markers.length;
    markers.push({ cls: cls, content: content });
    return "\x00" + idx + "\x01";
  }

  // Source component brackets: [ComponentName]
  html = html.replace(/\[([A-Z][A-Za-z0-9_]+)\]/g, function (_, name) {
    return "[" + mark("ow-src", name) + "]";
  });
  // File paths: word/word/file.ext
  html = html.replace(/\b((?:[\w.-]+\/){1,}[\w.-]+\.\w{1,6})\b/g, function (_, p) {
    return mark("ow-path", p);
  });
  // Quoted strings: &quot;...&quot;
  html = html.replace(/(&quot;)((?:(?!&quot;).)*?)(&quot;)/g, function (_, _q1, content) {
    return mark("ow-string-val", "&quot;" + content + "&quot;");
  });
  // Success keywords
  html = html.replace(/\b(Success|Complete|Ready|Loaded|Initialized|Flushed|Done|Passed|Accepted)\b/g, function (_, kw) {
    return mark("ow-success", kw);
  });
  // Failure keywords
  html = html.replace(/\b(Error|Failed|Fatal|Critical|Rejected|Timeout)\b/g, function (_, kw) {
    return mark("ow-fail", kw);
  });
  // Language keywords (JS, Python, C)
  html = html.replace(/\b(const|let|var|function|return|await|async|if|else|for|while|class|import|export|from|new|this|typeof|instanceof|def|elif|lambda|yield|True|False|None|try|except|raise|with|pass|assert|print|int|void|char|double|struct|unsigned|sizeof|static|inline|typedef|enum|union|extern|volatile|register|include|define|pragma|ifndef|endif|ifdef)\b/g, function (_, kw) {
    return mark("ow-keyword", kw);
  });
  // Numbers (hex, decimal, float)
  html = html.replace(/\b(0x[0-9a-fA-F]+|\d+\.?\d*(?:e[+-]?\d+)?)\b/gi, function (_, n) {
    return mark("ow-number", n);
  });
  // UPPER_CASE constants
  html = html.replace(/\b([A-Z][A-Z0-9_]{2,})\b/g, function (_, c) {
    return mark("ow-const", c);
  });

  // Replace all markers with actual HTML spans
  html = html.replace(/\x00(\d+)\x01/g, function (_, idx) {
    var m = markers[Number(idx)];
    return '<span class="' + m.cls + '">' + m.content + "</span>";
  });

  return html;
}

function summarizeOwLogLine(event, fallbackStream) {
  if (event === null || event === undefined) {
    return { text: "", raw: "", expandable: false };
  }
  if (typeof event === "string") {
    return {
      text: event,
      raw: event,
      level: normalizeOwLevel(fallbackStream),
      stream: fallbackStream,
    };
  }
  if (typeof event === "object") {
    const eventType = String(event.type || "");
    let textSource = "";
    let level = "";
    const rawJson = JSON.stringify(event);

    // --- Codex / OpenAI Responses API events (type uses dot notation) ---
    if (eventType.includes(".")) {
      const item = event.item || {};
      const itemType = item.type || "";
      const itemId = item.id || "";

      if (itemType === "command_execution" || itemType === "local_shell") {
        const rawCmd = item.command || item.call || "";
        const cmd = unwrapShellCommand(rawCmd);
        const exitCode = item.exit_code;

        // Skip started events — completed events show both command + output
        if (eventType.endsWith(".started")) {
          return { text: "", raw: "", level: "debug", skip: true };
        }

        if (eventType.endsWith(".completed")) {
          const rawOutput = String(item.aggregated_output || item.output || "").trim();

          if (exitCode !== null && exitCode !== undefined && Number(exitCode) !== 0) {
            textSource = `FAIL (exit ${exitCode}) $ ${cmd}`;
            level = "error";
          } else {
            textSource = `$ ${cmd}`;
            level = "recv";
          }

          // Append eval result summary if present
          if (rawOutput) {
            const evalMatch = rawOutput.match(/\{[^}]*"correct"\s*:\s*(true|false)[^}]*"cycles"\s*:[^}]*\}/);
            if (evalMatch) {
              try {
                const evalObj = JSON.parse(evalMatch[0]);
                const correctStr = evalObj.correct ? "PASS" : "FAIL";
                const cyclesVal = evalObj.cycles && evalObj.cycles.value ? evalObj.cycles.value : evalObj.cycles;
                textSource += `  =>  ${correctStr} cycles=${cyclesVal}`;
                level = evalObj.correct ? "info" : "error";
              } catch (_) { /* fall through */ }
            }
            textSource += "\n" + rawOutput;
          }
        } else {
          textSource = `${eventType}: ${cmd}`;
          level = "debug";
        }
      } else if (itemType === "agent_message") {
        if (eventType.endsWith(".started")) {
          return { text: "", raw: "", level: "debug", skip: true };
        }
        const agentText = String(item.text || "").trim();
        textSource = "AGENT: " + agentText;
        level = "info";
      } else if (itemType === "file_change") {
        if (eventType.endsWith(".started")) {
          return { text: "", raw: "", level: "debug", skip: true };
        }
        const changes = Array.isArray(item.changes) ? item.changes : [];
        const paths = changes.map(function (c) { return c.path || ""; }).filter(Boolean);
        const kinds = changes.map(function (c) { return c.kind || "modify"; });
        const pathList = paths.map(function (p) {
          var parts = p.split("/");
          return parts[parts.length - 1] || p;
        }).join(", ");
        textSource = "FILE " + (kinds[0] || "change").toUpperCase() + ": " + pathList;
        level = "tool";
      } else if (itemType === "message") {
        if (eventType.endsWith(".started")) {
          return { text: "", raw: "", level: "debug", skip: true };
        }
        const contentArr = Array.isArray(item.content) ? item.content : [];
        const texts = contentArr.filter(function (c) { return c && c.type === "text"; }).map(function (c) { return c.text || ""; });
        const joined = texts.join("\n");
        textSource = joined || `message ${eventType.split(".").pop()}`;
        level = "info";
      } else if (itemType === "reasoning") {
        if (eventType.endsWith(".started")) {
          return { text: "", raw: "", level: "debug", skip: true };
        }
        textSource = "REASONING: " + String(item.text || "").trim();
        level = "info";
      } else if (itemType === "function_call") {
        if (eventType.endsWith(".started")) {
          return { text: "", raw: "", level: "debug", skip: true };
        }
        const fnName = item.name || "fn";
        if (eventType.endsWith(".completed")) {
          const output = String(item.output || "").trim();
          if (output) {
            textSource = `${fnName}()\n${output}`;
          } else {
            textSource = `${fnName}() done`;
          }
          level = "recv";
        } else {
          textSource = `${fnName} ${eventType.split(".").pop()}`;
          level = "debug";
        }
      } else if (eventType === "response.output_text.delta") {
        // Skip deltas — noisy
        return { text: "", raw: "", level: "debug", skip: true };
      } else if (eventType === "response.completed") {
        const resp = event.response || {};
        const usage = resp.usage || {};
        const tokens = usage.total_tokens || usage.output_tokens || "";
        textSource = "Response completed" + (tokens ? ` (${tokens} tokens)` : "");
        level = "info";
      } else if (eventType === "response.created") {
        textSource = "Response stream started";
        level = "info";
      } else if (eventType === "thread.started" || eventType === "turn.started") {
        textSource = eventType.replace(".", " ").toUpperCase();
        level = "info";
      } else {
        textSource = eventType + (itemId ? " " + itemId : "") + (itemType ? " [" + itemType + "]" : "");
        level = "debug";
      }
    }
    // --- Claude stream-json events ---
    else if (eventType === "system") {
      // Init event — skip
      return { text: "", raw: "", level: "debug", skip: true };
    } else if (eventType === "assistant") {
      const msg = event.message || {};
      const contentArr = Array.isArray(msg.content) ? msg.content : [];
      const texts = [];
      const toolUses = [];
      for (const block of contentArr) {
        if (block && block.type === "text" && block.text) texts.push(block.text);
        if (block && block.type === "tool_use") {
          const toolName = block.name || "tool";
          const toolInput = block.input || {};
          // Show tool name with its key argument
          const inputSummary = summarizeToolInput(toolName, toolInput);
          toolUses.push(inputSummary ? `${toolName}: ${inputSummary}` : toolName);
        }
      }
      if (texts.length > 0 && toolUses.length > 0) {
        textSource = texts.join("\n") + "\n" + toolUses.map(function (t) { return "$ " + t; }).join("\n");
      } else if (texts.length > 0) {
        textSource = texts.join("\n");
      } else if (toolUses.length > 0) {
        textSource = toolUses.map(function (t) { return "$ " + t; }).join("\n");
      } else {
        textSource = "assistant message";
      }
      level = toolUses.length > 0 ? "tool" : "info";
    } else if (eventType === "user") {
      // Tool results come back as user messages
      const msg = event.message || {};
      const contentArr = Array.isArray(msg.content) ? msg.content : [];
      const resultParts = [];
      for (const block of contentArr) {
        if (!block || typeof block !== "object") continue;
        if (block.type === "tool_result") {
          const content = String(block.content || "");
          const isError = Boolean(block.is_error);
          if (content) {
            resultParts.push((isError ? "ERROR: " : "") + content);
          }
        } else if (block.type === "text" && block.text) {
          resultParts.push(block.text);
        }
      }
      if (resultParts.length === 0) {
        return { text: "", raw: "", level: "debug", skip: true };
      }
      textSource = resultParts.join("\n");
      level = "recv";
    } else if (eventType === "tool_use") {
      const toolName = event.name || (event.tool && event.tool.name) || "unknown";
      const toolInput = event.input || (event.tool && event.tool.input) || {};
      const inputSummary = summarizeToolInput(toolName, toolInput);
      textSource = `$ ${toolName}${inputSummary ? ": " + inputSummary : ""}`;
      level = "tool";
    } else if (eventType === "tool_result") {
      // Extract content — may be string or array of objects
      let rawContent = event.content || (event.tool_result && event.tool_result.content) || "";
      if (Array.isArray(rawContent)) {
        rawContent = rawContent.map(function (block) {
          if (block && typeof block === "object") return block.text || block.content || JSON.stringify(block);
          return String(block);
        }).join("\n");
      }
      const content = String(rawContent);
      const isError = event.is_error || (event.tool_result && event.tool_result.is_error);
      if (content.includes("\n")) {
        textSource = `tool_result${isError ? " ERROR" : ""}:\n${content}`;
      } else {
        textSource = `tool_result${isError ? " ERROR" : ""}: ${content}`;
      }
      level = isError ? "error" : "recv";
    } else if (eventType === "result") {
      const resultText = String(event.result || "");
      textSource = resultText || "result";
      level = "info";
    }
    // --- Fallback for generic events ---
    else {
      const message = event.message || event.msg || event.text || event.output || event.error || event.reason;
      if (message && typeof message === "string") {
        textSource = message;
      } else if (message && typeof message === "object") {
        textSource = message.text || message.content || JSON.stringify(message);
      } else {
        textSource = rawJson;
      }
    }

    if (!level) {
      level = normalizeOwLevel(event.level || event.levelName || eventType || event.status || "");
    }

    return {
      text: textSource,
      raw: rawJson,
      level: level,
      timestamp: event.ts || event.timestamp || event.time || event.created_at || event.created,
      stream: event.stream || fallbackStream,
    };
  }
  const text = String(event);
  return {
    text: text,
    raw: text,
    level: normalizeOwLevel(fallbackStream),
    stream: fallbackStream,
  };
}

function buildOwLogLines(payload, sessionId, sessionStartTime) {
  const raw = String((payload && payload.content) || "");
  const parsed = parseStdoutJsonl(raw);
  const fallbackTs = payload ? payload.updated_at || payload.timestamp || null : null;
  const fallbackStream = String((payload && payload.stream) || "stream");
  const baseTime = sessionStartTime || fallbackTs || null;

  function computeElapsedTs(index, total) {
    if (!baseTime) return null;
    // Distribute events proportionally across elapsed time
    const now = Date.now() / 1000;
    const elapsed = now - baseTime;
    if (elapsed <= 0 || total <= 1) return baseTime;
    return baseTime + (index / (total - 1)) * elapsed;
  }

  if (parsed.events.length > 0 && parsed.parsedLines > 0) {
    const total = parsed.events.length;
    const lines = [];
    for (var i = 0; i < parsed.events.length; i++) {
      const summary = summarizeOwLogLine(parsed.events[i], fallbackStream);
      if (summary.skip) continue;
      lines.push({
        id: `line-${sessionId}-${i}`,
        timestamp: summary.timestamp || computeElapsedTs(i, total),
        level: summary.level || "debug",
        text: summary.text,
      });
    }
    return lines;
  }

  const textLines = raw.split(/\r?\n/).filter((line) => String(line || "").trim().length > 0);
  const total = textLines.length;
  return textLines.map((line, index) => {
    const summary = summarizeOwLogLine(line, fallbackStream);
    return {
      id: `line-${sessionId}-${index}`,
      timestamp: computeElapsedTs(index, total),
      level: summary.level || "debug",
      text: summary.text,
    };
  });
}

function renderOwLogStream(session, logPayload) {
  const pathEl = el("ow-log-path");
  const streamEl = el("ow-log-stream");
  const statusEl = el("ow-control-status");
  const hintEl = null;
  if (!streamEl) {
    return;
  }

  if (!session || !logPayload) {
    if (statusEl) {
      statusEl.textContent = "WAITING FOR STREAM";
    }
    if (hintEl) {
      hintEl.textContent = "No active stream selected.";
    }
    if (pathEl) {
      pathEl.textContent = "~/LOGS/STREAM";
    }
    streamEl.innerHTML = '<div class="ow-log-placeholder">SELECT A SESSION TO VIEW LOGS</div>';
    return;
  }

  const sessionStart = session.created_at || session.workspace_created_at || null;
  const lines = buildOwLogLines(logPayload, Number(session.id), sessionStart);
  const backendSessionId = String(logPayload.backend_session_id || logPayload.codex_session_id || "");
  const streamLabel = String(logPayload.stream || (backendSessionId.startsWith("claude-") ? "stdout" : "last"));
  const exists = logPayload.exists ? "ONLINE" : "OFFLINE";
  if (statusEl) {
    statusEl.textContent = `${streamLabel.toUpperCase()} ${exists} | TRUNCATED: ${logPayload.truncated ? "YES" : "NO"} | SIZE: ${formatNumber(
      logPayload.size_bytes || 0
    )}B`;
  }
  if (hintEl) {
    hintEl.textContent = `Viewing session ${session.id} • ${session.workspace_backend || "unknown"}`;
  }
  if (pathEl) {
    pathEl.textContent = logPayload.path || `~/LOGS/SESSION_${session.id}`;
  }

  const displayLines = state.liveSessions.agentOnly
    ? lines.filter((line) => String(line.text).startsWith("AGENT: "))
    : lines;

  if (!displayLines.length) {
    streamEl.innerHTML = '<div class="ow-log-placeholder">No log lines in current snapshot.</div>';
    return;
  }

  const cursorHtml = "";

  streamEl.innerHTML = displayLines
    .map((line) => {
      const ts = formatOwTimestamp(line.timestamp);
      const levelClass = line.level || "debug";
      const levelText = String(levelClass).toUpperCase();
      const text = line.text;
      // Derive line kind from text prefix for CSS class
      var lineKindCls = "";
      if (/^AGENT:|^PLAN:|^REASONING:/.test(text)) lineKindCls = " ow-line-agent";
      else if (/^FILE /.test(text)) lineKindCls = " ow-line-file";
      else if (/^FAIL /.test(text)) lineKindCls = " ow-line-error";
      const nlIdx = text.indexOf("\n");
      if (nlIdx !== -1) {
        const prefix = text.slice(0, nlIdx);
        const body = text.slice(nlIdx + 1);
        return `<div class="ow-log-line${lineKindCls}"><span class="ow-ts">${escapeHtml(ts)}</span><span class="ow-lvl ow-lvl-${escapeHtml(levelClass)}">${escapeHtml(levelText)}</span> ${highlightOwLogText(prefix)}<div class="ow-code-block">${highlightOwLogText(body)}</div></div>`;
      }
      return `<div class="ow-log-line${lineKindCls}"><span class="ow-ts">${escapeHtml(ts)}</span><span class="ow-lvl ow-lvl-${escapeHtml(levelClass)}">${escapeHtml(levelText)}</span> ${highlightOwLogText(line.text)}</div>`;
    })
    .join("") + cursorHtml;

  streamEl.scrollTop = streamEl.scrollHeight;
}

function selectLiveSession(sessionId) {
  state.liveSessions.selectedSessionId = Number(sessionId);
  renderLiveSessions();
}

function renderLiveSessions() {
  const sessions = state.liveSessions.sessions || [];
  const listEl = el("ow-session-list");
  const streamEl = el("ow-log-stream");
  const statusEl = el("ow-control-status");
  const hintEl = null;
  const countEl = el("ow-session-count");
  const activeCountEl = el("ow-active-count");
  const pathEl = el("ow-log-path");
  const selectedSessionId = Number(state.liveSessions.selectedSessionId || 0);
  const selectedSession = selectedSessionId
    ? sessions.find((session) => Number(session.id) === selectedSessionId)
    : null;

  if (countEl) {
    countEl.textContent = `SESSIONS ${formatNumber(sessions.length)}`;
  }
  if (activeCountEl) {
    activeCountEl.textContent = String(sessions.length);
  }
  const metricClaudeEl = el("ow-metric-claude");
  const metricCodexEl = el("ow-metric-codex");
  if (metricClaudeEl) {
    metricClaudeEl.textContent = String(sessions.filter((s) => String(s.workspace_backend || "").includes("claude")).length);
  }
  if (metricCodexEl) {
    metricCodexEl.textContent = String(sessions.filter((s) => String(s.workspace_backend || "").includes("codex")).length);
  }

  if (!state.currentRunId) {
    if (statusEl) {
      statusEl.textContent = "NO ACTIVE RUN";
    }
    if (hintEl) {
      hintEl.textContent = "Select a run to view live sessions.";
    }
    if (pathEl) {
      pathEl.textContent = "~/LOGS/STREAM";
    }
    if (listEl) {
      listEl.innerHTML = '<div class="ow-session-empty">Select a run to load sessions.</div>';
    }
    if (streamEl) {
      streamEl.innerHTML = '<div class="ow-log-placeholder">SELECT A SESSION TO VIEW LOGS</div>';
    }
    return;
  }

  if (sessions.length === 0) {
    if (statusEl) {
      statusEl.textContent = "WAITING FOR LIVE ACTIVITY";
    }
    if (hintEl) {
      hintEl.textContent = "No running workspace sessions found.";
    }
    if (listEl) {
      listEl.innerHTML = '<div class="ow-session-empty">No running sessions found.</div>';
    }
    if (streamEl) {
      streamEl.innerHTML = '<div class="ow-log-placeholder">WAITING FOR LIVE SESSIONS</div>';
    }
    state.liveSessions.selectedSessionId = null;
    return;
  }

  if (!state.liveSessions.selectedSessionId || !selectedSession) {
    state.liveSessions.selectedSessionId = Number(sessions[0].id);
  }
  const finalSelectedSessionId = Number(state.liveSessions.selectedSessionId);
  const finalSelectedSession = sessions.find((session) => Number(session.id) === finalSelectedSessionId);

  if (statusEl) {
    statusEl.textContent = "READY";
  }
  if (hintEl) {
    hintEl.textContent = "Select a session to view logs.";
  }
  if (listEl) {
    listEl.innerHTML = sessions
      .map((session, idx) => {
        const sessionId = Number(session.id);
        const status = String(session.workspace_status || "running");
        const isSelected = sessionId === finalSelectedSessionId ? "selected" : "";
        const taskLabel = session.task_id ? `Task: #${session.task_id}` : "Task: --";
        const duration = formatDuration(session.duration_seconds);
        const backend = (session.workspace_backend || "unknown").toUpperCase();
        const agentIdx = String(idx + 1).padStart(2, "0");
        const agentName = `${backend}_${agentIdx}`;
        const statusClass = status === "running" ? "ow-badge-running" : "ow-badge-waiting";
        return `
          <div class="ow-session-item ${isSelected}" data-session-id="${sessionId}" onclick="selectLiveSession(${sessionId})">
            <div class="ow-session-name">
              <span class="ow-session-name-text">${escapeHtml(agentName)}</span>
              <span class="ow-session-badge ${statusClass}">${escapeHtml(status)}</span>
            </div>
            <div class="ow-session-detail">
              <span class="ow-session-detail-label">${escapeHtml(taskLabel)}</span>
              <span>${escapeHtml(duration)}</span>
            </div>
          </div>
        `;
      })
      .join("");
  }

  const selectedPayload = finalSelectedSession ? state.liveSessions.logPayloads.get(Number(finalSelectedSession.id)) : null;
  renderOwLogStream(finalSelectedSession, selectedPayload);
}

// ---------------------------------------------------------------------------
// Prompt Flow
// ---------------------------------------------------------------------------

function renderPromptDetailTabs() {
  const tabIds = {
    system: "prompt-detail-tab-system",
    user: "prompt-detail-tab-user",
    response: "prompt-detail-tab-response",
    metadata: "prompt-detail-tab-metadata",
  };
  Object.entries(tabIds).forEach(([name, id]) => {
    const node = el(id);
    if (!node) {
      return;
    }
    node.classList.toggle("active", state.promptDetailTab === name);
  });
}

function renderPromptDetail() {
  renderPromptDetailTabs();
  const label = el("prompt-selected-label");
  const content = el("prompt-detail-content");
  const trace = state.selectedPromptTrace;
  if (!trace) {
    if (label) {
      label.textContent = "No prompt trace selected.";
    }
    if (content) {
      content.textContent = "Select a prompt trace row to inspect exact prompts and response.";
    }
    return;
  }
  if (label) {
    label.textContent = `Trace #${trace.id} ${trace.stage} task=${trace.task_id || "-"} backend=${
      trace.backend || "n/a"
    }`;
  }
  let text = "";
  if (state.promptDetailTab === "system") {
    text = String(trace.system_prompt || "").trim() || "(empty system prompt)";
  } else if (state.promptDetailTab === "user") {
    text = String(trace.user_prompt || "").trim() || "(empty user prompt)";
  } else if (state.promptDetailTab === "response") {
    text = String(trace.response_text || "").trim() || "(empty model return)";
  } else {
    text = JSON.stringify(
      {
        id: trace.id,
        run_id: trace.run_id,
        stage: trace.stage,
        task_type: trace.task_type,
        task_id: trace.task_id,
        backend: trace.backend,
        ok: trace.ok,
        error: trace.error,
        individual_id: trace.individual_id,
        workspace_session_id: trace.workspace_session_id,
        proposal_id: trace.proposal_id,
        created_at: trace.created_at,
        system_prompt_chars: trace.system_prompt_chars,
        user_prompt_chars: trace.user_prompt_chars,
        response_text_chars: trace.response_text_chars,
        metadata: trace.metadata || {},
      },
      null,
      2
    );
  }
  if (content) {
    content.textContent = text;
  }
}

function renderPromptStageChips() {
  const container = el("prompt-stage-chips");
  if (!container) {
    return;
  }
  const counts = state.promptTraces.stageCounts || {};
  container.innerHTML = PROMPT_STAGES.map((stage) => {
    const active = stage === state.promptTraces.stage ? "active" : "";
    const count = Number(counts[stage] || 0);
    return `<button type="button" class="chip-btn ${active}" data-prompt-stage="${stage}">${escapeHtml(
      stage
    )} (${formatNumber(count)})</button>`;
  }).join("");
  [...container.querySelectorAll("button[data-prompt-stage]")].forEach((btn) => {
    btn.addEventListener("click", () => {
      const stage = btn.getAttribute("data-prompt-stage") || "all";
      if (stage === state.promptTraces.stage) {
        return;
      }
      state.promptTraces.stage = stage;
      state.promptTraces.offset = 0;
      loadPromptTraces().catch((err) => {
        const body = el("prompt-traces-body");
        if (body) {
          body.innerHTML = `<tr><td colspan="8">${escapeHtml(err.message)}</td></tr>`;
        }
      });
    });
  });
}

function renderPromptTracesTable() {
  const body = el("prompt-traces-body");
  const items = state.promptTraces.items || [];
  if (!body) {
    return;
  }
  if (!items.length) {
    const isDefaultFilter =
      state.promptTraces.stage === "all" &&
      state.promptTraces.taskType === "all" &&
      state.promptTraces.status === "all";
    const message = isDefaultFilter
      ? "No prompt traces captured for this run."
      : "No traces match current filters.";
    body.innerHTML = `<tr><td colspan="8">${escapeHtml(message)}</td></tr>`;
  } else {
    body.innerHTML = items
      .map((item) => {
        const selected = Number(item.id) === Number(state.selectedPromptTraceId) ? "selected" : "";
        const links = [
          item.task_id ? `task:${item.task_id}` : "",
          item.individual_id ? `ind:${item.individual_id}` : "",
          item.workspace_session_id ? `ws:${item.workspace_session_id}` : "",
          item.proposal_id ? `proposal:${item.proposal_id}` : "",
        ]
          .filter((v) => v)
          .join(" ");
        const sizes = `sys:${formatNumber(item.system_prompt_chars)} user:${formatNumber(
          item.user_prompt_chars
        )} out:${formatNumber(item.response_text_chars)}`;
        return `
          <tr data-trace-id="${item.id}" class="${selected}">
            <td>${item.id}</td>
            <td>${escapeHtml(formatTime(item.created_at))}</td>
            <td>${escapeHtml(item.stage || "")}</td>
            <td>${escapeHtml(item.task_type || "")}#${escapeHtml(item.task_id || "-")}</td>
            <td>${escapeHtml(item.backend || "n/a")}</td>
            <td>${makeStatusPill(item.ok ? "ok" : "error")}</td>
            <td class="mono">${escapeHtml(links || "-")}</td>
            <td class="mono">${escapeHtml(sizes)}</td>
          </tr>
        `;
      })
      .join("");
  }

  const start = state.promptTraces.total === 0 ? 0 : state.promptTraces.offset + 1;
  const end = Math.min(state.promptTraces.offset + state.promptTraces.limit, state.promptTraces.total);
  const pageLabel = el("prompt-page-label");
  if (pageLabel) {
    pageLabel.textContent = `${start}-${end} of ${state.promptTraces.total}`;
  }
  const prevBtn = el("prompt-prev-page");
  const nextBtn = el("prompt-next-page");
  if (prevBtn) {
    prevBtn.disabled = state.promptTraces.offset <= 0;
  }
  if (nextBtn) {
    nextBtn.disabled = end >= state.promptTraces.total;
  }

  [...body.querySelectorAll("tr[data-trace-id]")].forEach((row) => {
    row.addEventListener("click", () => {
      const traceId = Number(row.getAttribute("data-trace-id"));
      if (!Number.isFinite(traceId) || traceId <= 0) {
        return;
      }
      state.selectedPromptTraceId = traceId;
      renderPromptTracesTable();
      loadPromptTraceDetail(traceId).catch((err) => {
        const content = el("prompt-detail-content");
        if (content) {
          content.textContent = `Failed to load prompt trace: ${err.message}`;
        }
      });
    });
  });
}

async function loadPromptTraceDetail(traceId, { silent = false } = {}) {
  if (!state.currentRunId || !traceId) {
    state.selectedPromptTrace = null;
    renderPromptDetail();
    return;
  }
  try {
    const payload = await fetchJSON("/api/prompt-trace", {
      run_id: state.currentRunId,
      id: traceId,
    });
    state.selectedPromptTrace = payload.trace || null;
    state.selectedPromptTraceId = state.selectedPromptTrace ? Number(state.selectedPromptTrace.id) : null;
    renderPromptDetail();
  } catch (err) {
    if (silent) {
      state.selectedPromptTrace = null;
      state.selectedPromptTraceId = null;
      renderPromptDetail();
      return;
    }
    throw err;
  }
}

async function loadPromptTraces() {
  if (!state.currentRunId) {
    state.promptTraces.items = [];
    state.promptTraces.total = 0;
    state.promptTraces.stageCounts = {};
    state.selectedPromptTraceId = null;
    state.selectedPromptTrace = null;
    renderPromptStageChips();
    renderPromptTracesTable();
    renderPromptDetail();
    return;
  }
  const payload = await fetchJSON("/api/prompt-traces", {
    run_id: state.currentRunId,
    stage: state.promptTraces.stage,
    task_type: state.promptTraces.taskType,
    status: state.promptTraces.status,
    limit: state.promptTraces.limit,
    offset: state.promptTraces.offset,
  });
  state.promptTraces.items = payload.items || [];
  state.promptTraces.total = Number(payload.total || 0);
  state.promptTraces.stageCounts = payload.stage_counts || {};
  renderPromptStageChips();
  renderPromptTracesTable();

  if (state.selectedPromptTraceId) {
    const stillVisible = state.promptTraces.items.some(
      (item) => Number(item.id) === Number(state.selectedPromptTraceId)
    );
    if (!stillVisible) {
      state.selectedPromptTraceId = null;
      state.selectedPromptTrace = null;
      renderPromptDetail();
    } else {
      await loadPromptTraceDetail(state.selectedPromptTraceId, { silent: true });
    }
  } else {
    renderPromptDetail();
  }
}

async function refreshAll() {
  if (state.refreshInFlight) {
    return;
  }
  state.refreshInFlight = true;
  try {
    await loadOverviewAndProgress();
    await Promise.all([loadIndividuals(), loadSessions()]);
    if (state.selectedIndividualId) {
      await loadIndividualDetail(state.selectedIndividualId);
    }
    if (state.activeView === "prompt-flow") {
      await loadPromptTraces();
    }
  } catch (err) {
    const message = err && err.message ? err.message : String(err);
    setSectionPlaceholder(el("progress-chart"), `Error: ${message}`);
  } finally {
    state.refreshInFlight = false;
  }
}

function setAutoRefresh(enabled) {
  state.autoRefreshEnabled = Boolean(enabled);
  if (state.autoRefreshTimer) {
    clearInterval(state.autoRefreshTimer);
    state.autoRefreshTimer = null;
  }
  if (state.autoRefreshEnabled) {
    state.autoRefreshTimer = setInterval(() => {
      // Skip refresh if user is actively interacting
      const timeSinceInteraction = Date.now() - state.lastInteractionTime;
      if (!state.userInteracting && timeSinceInteraction > 1000) {
        refreshAll().catch(() => {});
      }
    }, 5000);
  }
}

function setupInteractionTracking() {
  // Track when user focuses on interactive elements
  document.addEventListener("focusin", (event) => {
    const target = event.target;
    if (target.matches("select, input, textarea, button")) {
      state.userInteracting = true;
      state.lastInteractionTime = Date.now();
    }
  });

  // Track when user stops interacting
  document.addEventListener("focusout", (event) => {
    const target = event.target;
    if (target.matches("select, input, textarea, button")) {
      state.userInteracting = false;
      state.lastInteractionTime = Date.now();
    }
  });

  // Track clicks on dropdowns
  document.addEventListener("mousedown", (event) => {
    const target = event.target;
    if (target.matches("select, option")) {
      state.userInteracting = true;
      state.lastInteractionTime = Date.now();
    }
  });

  // Reset interaction state after dropdown is closed
  document.addEventListener("change", (event) => {
    const target = event.target;
    if (target.matches("select")) {
      // Give a small delay before allowing refresh again
      setTimeout(() => {
        state.userInteracting = false;
        state.lastInteractionTime = Date.now();
      }, 500);
    }
  });

  // Failsafe: reset interaction state after any click
  document.addEventListener("click", (event) => {
    const target = event.target;
    // Don't interfere with select interactions
    if (!target.matches("select, option")) {
      setTimeout(() => {
        state.userInteracting = false;
        state.lastInteractionTime = Date.now();
      }, 300);
    }
  });
}

function wireEvents() {
  el("run-select").addEventListener("change", (event) => {
    state.currentRunId = event.target.value || null;
    state.individuals.offset = 0;
    state.selectedIndividualId = null;
    state.selectedSessionId = null;
    stopSessionLogPoll();
    stopLiveSessionsAutoRefresh();
    state.promptTraces.offset = 0;
    state.promptTraces.total = 0;
    state.promptTraces.items = [];
    state.promptTraces.stageCounts = {};
    state.selectedPromptTraceId = null;
    state.selectedPromptTrace = null;
    state.liveSessions.sessions = [];
    state.liveSessions.logPayloads = new Map();
    el("individual-detail").innerHTML = "<p>Select an individual row to inspect details.</p>";
    renderPromptStageChips();
    renderPromptTracesTable();
    renderPromptDetail();
    renderLiveSessions();
    refreshAll().catch(() => {});
    if (state.activeView === "live-sessions") {
      loadLiveSessions().catch(() => {});
      startLiveSessionsAutoRefresh();
    }
  });

  el("refresh-btn").addEventListener("click", () => {
    refreshAll().catch(() => {});
  });

  el("auto-refresh").addEventListener("change", (event) => {
    setAutoRefresh(Boolean(event.target.checked));
  });

  el("view-tab-dashboard").addEventListener("click", () => {
    setActiveView("dashboard");
    stopLiveSessionsAutoRefresh();
  });

  el("view-tab-live-sessions").addEventListener("click", () => {
    setActiveView("live-sessions");
    loadLiveSessions().catch((err) => {
      const statusEl = el("ow-control-status");
      if (statusEl) {
        statusEl.textContent = `Error: ${err.message}`;
      }
    });
    startLiveSessionsAutoRefresh();
  });

  el("view-tab-prompt-flow").addEventListener("click", () => {
    setActiveView("prompt-flow");
    stopLiveSessionsAutoRefresh();
    loadPromptTraces().catch((err) => {
      const body = el("prompt-traces-body");
      if (body) {
        body.innerHTML = `<tr><td colspan="8">${escapeHtml(err.message)}</td></tr>`;
      }
    });
  });

  el("filter-apply").addEventListener("click", () => {
    state.individuals.offset = 0;
    loadIndividuals().catch((err) => {
      el("individuals-body").innerHTML = `<tr><td colspan="9">${escapeHtml(err.message)}</td></tr>`;
    });
  });

  el("prev-page").addEventListener("click", () => {
    state.individuals.offset = Math.max(0, state.individuals.offset - state.individuals.limit);
    loadIndividuals().catch(() => {});
  });

  el("next-page").addEventListener("click", () => {
    state.individuals.offset += state.individuals.limit;
    loadIndividuals().catch(() => {});
  });

  el("sessions-refresh").addEventListener("click", () => {
    loadSessions().catch((err) => {
      setLogViewerMessage(`Failed to reload sessions: ${err.message}`);
    });
  });

  el("session-status-filter").addEventListener("change", (event) => {
    state.sessionStatusFilter = String(event.target.value || "all");
    renderSessionsTable();
    loadSessionLog().catch((err) => {
      setLogViewerMessage(`Failed to load log: ${err.message}`);
    });
  });

  el("live-sessions-refresh").addEventListener("click", () => {
    loadLiveSessions().catch((err) => {
      const statusEl = el("ow-control-status");
      if (statusEl) {
        statusEl.textContent = `Error: ${err.message}`;
      }
    });
  });

  el("live-auto-refresh").addEventListener("change", (event) => {
    setLiveSessionsAutoRefresh(Boolean(event.target.checked));
  });

  el("live-agent-only").addEventListener("change", (event) => {
    state.liveSessions.agentOnly = Boolean(event.target.checked);
    renderLiveSessions();
  });

  el("prompt-refresh").addEventListener("click", () => {
    loadPromptTraces().catch((err) => {
      const body = el("prompt-traces-body");
      if (body) {
        body.innerHTML = `<tr><td colspan="8">${escapeHtml(err.message)}</td></tr>`;
      }
    });
  });

  el("prompt-task-type-filter").addEventListener("change", (event) => {
    state.promptTraces.taskType = String(event.target.value || "all");
    state.promptTraces.offset = 0;
    loadPromptTraces().catch((err) => {
      const body = el("prompt-traces-body");
      if (body) {
        body.innerHTML = `<tr><td colspan="8">${escapeHtml(err.message)}</td></tr>`;
      }
    });
  });

  el("prompt-status-filter").addEventListener("change", (event) => {
    state.promptTraces.status = String(event.target.value || "all");
    state.promptTraces.offset = 0;
    loadPromptTraces().catch((err) => {
      const body = el("prompt-traces-body");
      if (body) {
        body.innerHTML = `<tr><td colspan="8">${escapeHtml(err.message)}</td></tr>`;
      }
    });
  });

  el("prompt-prev-page").addEventListener("click", () => {
    state.promptTraces.offset = Math.max(0, state.promptTraces.offset - state.promptTraces.limit);
    loadPromptTraces().catch(() => {});
  });

  el("prompt-next-page").addEventListener("click", () => {
    state.promptTraces.offset += state.promptTraces.limit;
    loadPromptTraces().catch(() => {});
  });

  el("prompt-detail-tab-system").addEventListener("click", () => {
    state.promptDetailTab = "system";
    renderPromptDetail();
  });
  el("prompt-detail-tab-user").addEventListener("click", () => {
    state.promptDetailTab = "user";
    renderPromptDetail();
  });
  el("prompt-detail-tab-response").addEventListener("click", () => {
    state.promptDetailTab = "response";
    renderPromptDetail();
  });
  el("prompt-detail-tab-metadata").addEventListener("click", () => {
    state.promptDetailTab = "metadata";
    renderPromptDetail();
  });

  el("session-log-select").addEventListener("change", (event) => {
    const selected = Number(event.target.value);
    if (!Number.isFinite(selected) || selected <= 0) {
      return;
    }
    state.selectedSessionId = selected;
    renderSessionsTable();
    loadSessionLog({ resetToDefault: true }).catch((err) => {
      setLogViewerMessage(`Failed to load log: ${err.message}`);
    });
  });

  el("session-stream-select").addEventListener("change", (event) => {
    const stream = String(event.target.value || "").trim();
    if (!stream) {
      return;
    }
    state.sessionStream = stream;
    loadSessionLog().catch((err) => {
      setLogViewerMessage(`Failed to load log: ${err.message}`);
    });
  });

  [...document.querySelectorAll(".log-mode-btn")].forEach((btn) => {
    btn.addEventListener("click", () => {
      const mode = btn.getAttribute("data-mode");
      if (mode !== "raw" && mode !== "codex") {
        return;
      }
      state.logViewMode = mode;
      updateLogModeButtons(mode === "codex" ? state.sessionStream === "stdout" : true);
      if (state.latestSessionLogPayload) {
        renderSessionLogPayload(state.latestSessionLogPayload);
      } else {
        loadSessionLog().catch((err) => {
          setLogViewerMessage(`Failed to load log: ${err.message}`);
        });
      }
    });
  });

  window.addEventListener("resize", () => {
    if (!state.currentRunId) {
      return;
    }
    fetchJSON("/api/progression", { run_id: state.currentRunId })
      .then((payload) => renderProgressChart(payload.progression || {}))
      .catch(() => {});
  });
}

async function init() {
  setupInteractionTracking();
  wireEvents();
  setActiveView("dashboard");
  renderPromptStageChips();
  renderPromptTracesTable();
  renderPromptDetail();
  await loadRuns();
  setAutoRefresh(true);
  await refreshAll();
}

document.addEventListener("DOMContentLoaded", () => {
  init().catch((err) => {
    setSectionPlaceholder(el("progress-chart"), `Initialization failed: ${err.message}`);
  });
});
