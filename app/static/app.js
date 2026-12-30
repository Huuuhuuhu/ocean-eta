const STORAGE_LAST_URL = "ocean_eta_last_kdocs_url";
const STORAGE_HISTORY = "ocean_eta_kdocs_history";

const state = {
  meta: null,
  apiReady: false,
  sheets: [],
  rows: [],
  tracks: {},
  selectedSheet: "__ALL__",
  selectedFilter: "all", // all | changed | unfound
  searchQuery: "",
  isQuerying: false,
};

const el = (id) => document.getElementById(id);

function esc(val) {
  return String(val ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function calcDiffDays(tableEta, latestEta) {
  if (!tableEta || !latestEta) return null;
  const d1 = Date.parse(tableEta.slice(0, 10) + "T00:00:00Z");
  const d2 = Date.parse(latestEta.slice(0, 10) + "T00:00:00Z");
  if (Number.isNaN(d1) || Number.isNaN(d2)) return null;
  return Math.round((d2 - d1) / 86400000);
}

function loadHistory() {
  try {
    const raw = localStorage.getItem(STORAGE_HISTORY);
    const list = raw ? JSON.parse(raw) : [];
    return Array.isArray(list) ? list : [];
  } catch {
    return [];
  }
}

function saveToHistory(url, title) {
  const list = loadHistory().filter((x) => x.url !== url);
  list.unshift({ url, title: title || url });
  localStorage.setItem(STORAGE_HISTORY, JSON.stringify(list.slice(0, 5)));
  localStorage.setItem(STORAGE_LAST_URL, url);
  renderHistory();
}

function removeFromHistory(url) {
  const list = loadHistory().filter((x) => x.url !== url);
  localStorage.setItem(STORAGE_HISTORY, JSON.stringify(list));
  renderHistory();
}

function renderHistory() {
  const row = el("history-row");
  const current = el("kdocs-url-input").value.trim();
  const others = loadHistory().filter((x) => x.url !== current);
  if (!others.length) {
    row.classList.add("hidden");
    return;
  }
  row.classList.remove("hidden");
  row.innerHTML =
    `<span>最近使用：</span>` +
    others
      .map(
        (it) => `
        <span class="hist-item" data-url="${esc(it.url)}">
          <span>${esc(it.title)}</span>
          <span class="hist-del" data-del="${esc(it.url)}" title="删除">×</span>
        </span>`
      )
      .join("");

  row.querySelectorAll(".hist-item").forEach((node) => {
    node.addEventListener("click", (ev) => {
      const del = ev.target.getAttribute("data-del");
      if (del) {
        ev.stopPropagation();
        removeFromHistory(del);
        return;
      }
      el("kdocs-url-input").value = node.getAttribute("data-url") || "";
      renderHistory();
      runQuery();
    });
  });
}

function showNotice(msg, { isError = false } = {}) {
  const bar = el("notice-bar");
  if (!msg) {
    bar.classList.add("hidden");
    return;
  }
  bar.textContent = msg;
  bar.classList.toggle("is-error", isError);
  bar.classList.remove("hidden");
}

async function init() {
  const resp = await fetch("/api/auth/status");
  const info = await resp.json();
  state.apiReady = Boolean(info.api_ready);

  if (info.auth_required && info.authenticated) {
    el("logout-btn").classList.remove("hidden");
  }

  if (info.auth_required && !info.authenticated) {
    el("login-overlay").classList.remove("hidden");
    el("login-password").focus();
    return;
  }

  el("login-overlay").classList.add("hidden");
  const saved = localStorage.getItem(STORAGE_LAST_URL) || info.default_kdocs_url || "";
  if (saved && !el("kdocs-url-input").value) {
    el("kdocs-url-input").value = saved;
  }
  renderHistory();
}

async function runQuery() {
  if (state.isQuerying) return;
  const rawUrl = el("kdocs-url-input").value.trim();
  if (!rawUrl) {
    el("kdocs-url-input").focus();
    return;
  }

  state.isQuerying = true;
  state.tracks = {};
  showNotice("");
  const btn = el("sync-btn");
  btn.disabled = true;
  btn.textContent = "读取表格...";

  try {
    const resp = await fetch("/api/query/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ kdocs_url: rawUrl }),
    });

    if (resp.status === 401) {
      el("login-overlay").classList.remove("hidden");
      return;
    }

    if (!resp.ok || !resp.body) {
      const errText = await resp.text();
      showNotice(`请求失败（${resp.status}）：${errText}`, { isError: true });
      return;
    }

    const reader = resp.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let idx;
      while ((idx = buffer.indexOf("\n\n")) !== -1) {
        const chunk = buffer.slice(0, idx);
        buffer = buffer.slice(idx + 2);
        onSseEvent(chunk);
      }
    }
  } catch (err) {
    showNotice(`连接失败：${err.message || err}`, { isError: true });
  } finally {
    state.isQuerying = false;
    btn.disabled = false;
    btn.textContent = "查询";
    renderAll();
  }
}

function onSseEvent(chunk) {
  let type = "message";
  let dataStr = "";
  for (const line of chunk.split("\n")) {
    if (line.startsWith("event:")) type = line.slice(6).trim();
    else if (line.startsWith("data:")) dataStr += line.slice(5).trim();
  }
  if (!dataStr) return;
  let data;
  try {
    data = JSON.parse(dataStr);
  } catch {
    return;
  }

  if (type === "error") {
    showNotice(data.message || "查询出错", { isError: true });
  } else if (type === "workbook") {
    state.meta = data.meta;
    state.apiReady = Boolean(data.api_ready);
    state.sheets = data.sheets || [];
    state.rows = data.rows || [];

    const mtimeShort = state.meta.mtime_iso ? state.meta.mtime_iso.slice(5, 16) : "";
    el("doc-info").textContent = `${state.meta.fname}${mtimeShort ? ` · 表更新于 ${mtimeShort}` : ""}`;
    saveToHistory(state.meta.canonical_url, state.meta.fname);

    const activeNames = state.sheets.filter((s) => s.active_ocean_rows > 0).map((s) => s.sheet_name);
    if (state.selectedSheet !== "__ALL__" && !activeNames.includes(state.selectedSheet)) {
      state.selectedSheet = "__ALL__";
    }

    el("result-section").classList.remove("hidden");
    const totalC = (data.unique_containers || []).length;
    if (totalC > 0 && state.apiReady) {
      el("sync-btn").textContent = `查船中 (0/${totalC})`;
    }
    if (!state.apiReady) {
      showNotice("服务端尚未配置查船 API 密钥，当前仅展示表内已提取的箱号与原到港日期。");
    }
    renderAll();
  } else if (type === "track_item") {
    const res = data.result;
    if (res && res.container_no) {
      state.tracks[res.container_no] = res;
    }
    if (state.isQuerying && state.apiReady) {
      el("sync-btn").textContent = `查船中 (${data.done}/${data.total})`;
    }
    renderAll();
  }
}

function buildContainerGroups() {
  const scopedRows =
    state.selectedSheet === "__ALL__"
      ? state.rows
      : state.rows.filter((r) => r.sheet_name === state.selectedSheet);

  const map = new Map();
  for (const r of scopedRows) {
    const key = r.booking_no || r.container_no;
    if (!key) continue;
    if (!map.has(key)) {
      map.set(key, []);
    }
    map.get(key).push(r);
  }

  const groups = [];
  for (const [cno, rlist] of map.entries()) {
    const tr = state.tracks[cno] || null;
    const latestEta = tr ? tr.latest_eta : "";
    const tableDates = Array.from(new Set(rlist.map((x) => x.table_eta).filter(Boolean))).sort();

    let diffDays = null;
    for (const d of tableDates) {
      const cd = calcDiffDays(d, latestEta);
      if (cd !== null && (diffDays === null || Math.abs(cd) > Math.abs(diffDays))) {
        diffDays = cd;
      }
    }

    const isDelayed = diffDays !== null && diffDays > 0;
    const isEarly = diffDays !== null && diffDays < 0;
    const isChanged = isDelayed || isEarly || tableDates.length > 1;
    const isUnfound = Boolean(tr && (tr.query_status === "not_found" || tr.query_status === "error"));

    groups.push({
      cno,
      rlist,
      tr,
      tableDates,
      latestEta,
      diffDays,
      isDelayed,
      isEarly,
      isChanged,
      isUnfound,
    });
  }

  groups.sort((a, b) => (a.tableDates[0] || "").localeCompare(b.tableDates[0] || ""));
  return groups;
}

function renderTabs() {
  const activeSheets = state.sheets.filter((s) => s.active_ocean_rows > 0);
  const allBoxes = new Set(state.rows.map((r) => r.booking_no || r.container_no).filter(Boolean)).size;

  let html = `
    <button type="button" class="tab ${state.selectedSheet === "__ALL__" ? "active" : ""}" data-sheet="__ALL__">
      <span>全部</span>
      <span class="tab-num">${allBoxes}</span>
    </button>
  `;

  for (const sh of activeSheets) {
    html += `
      <button type="button" class="tab ${state.selectedSheet === sh.sheet_name ? "active" : ""}" data-sheet="${esc(sh.sheet_name)}">
        <span>${esc(sh.sheet_name)}</span>
        <span class="tab-num">${sh.unique_containers}</span>
      </button>
    `;
  }

  const wrap = el("sheet-tabs");
  wrap.innerHTML = html;
  wrap.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.selectedSheet = btn.getAttribute("data-sheet") || "__ALL__";
      renderAll();
    });
  });
}

function formatLocation(rlist) {
  const bySheet = new Map();
  for (const r of rlist) {
    if (!bySheet.has(r.sheet_name)) bySheet.set(r.sheet_name, []);
    bySheet.get(r.sheet_name).push(r.row_number);
  }
  const parts = [];
  for (const [sname, nums] of bySheet.entries()) {
    const sorted = nums.sort((a, b) => a - b);
    const preview = sorted.slice(0, 4).join(", ");
    const suffix = sorted.length > 4 ? ` 等${sorted.length}行` : " 行";
    parts.push(`${sname} · 第 ${preview}${suffix}`);
  }
  return parts.join("；");
}

function renderComparisonCell(g) {
  const tr = g.tr;
  if (!tr) {
    return state.isQuerying ? `<span class="sub">查询中...</span>` : `<span class="sub">—</span>`;
  }
  if (tr.query_status === "unconfigured") {
    return renderPortalLinks(tr);
  }
  if (tr.query_status === "no_eta") {
    return `<span class="tag tag-neutral" title="该船司对纯箱号查询隐藏预计到港日，填SO/提单号可自动查出">已装船 · 需SO号查ETA</span>${renderPortalLinks(tr)}`;
  }
  if (tr.query_status === "not_found" || tr.query_status === "error") {
    const label = tr.query_status === "error" ? (tr.error_message || "查询失败") : "未查到";
    return `<span class="tag tag-neutral">${esc(label)}</span>${renderPortalLinks(tr)}`;
  }
  if (g.diffDays === null) {
    return `<span class="sub">—</span>${renderPortalLinks(tr)}`;
  }
  if (g.diffDays > 0) {
    return `<span class="tag tag-delay">晚 ${g.diffDays} 天</span>`;
  }
  if (g.diffDays < 0) {
    return `<span class="tag tag-early">早 ${Math.abs(g.diffDays)} 天</span>`;
  }
  return `<span class="sub">一致</span>`;
}

function renderPortalLinks(tr, singlePrefix = "") {
  if (!tr || !Array.isArray(tr.official_links) || !tr.official_links.length) return "";
  const links = tr.official_links
    .map((lk) => {
      const text = singlePrefix && tr.official_links.length === 1 ? `${lk.label} ↗` : `${lk.label} ↗`;
      return `<a class="ext-link" href="${esc(lk.url)}" target="_blank" rel="noopener noreferrer">${esc(text)}</a>`;
    })
    .join("");
  return `<span class="ext-links">${links}</span>`;
}

function renderAll() {
  if (!state.meta) return;
  renderTabs();

  const groups = buildContainerGroups();
  const changedCount = groups.filter((g) => g.isChanged).length;
  const unfoundCount = groups.filter((g) => g.isUnfound).length;

  el("flt-all").textContent = `全部 (${groups.length})`;
  el("flt-changed").textContent = `有变动 (${changedCount})`;
  el("flt-unfound").textContent = `未查到 (${unfoundCount})`;

  document.querySelectorAll(".filter-pill").forEach((b) => {
    b.classList.toggle("active", b.getAttribute("data-filter") === state.selectedFilter);
  });

  const q = state.searchQuery.trim().toLowerCase();
  const visible = groups.filter((g) => {
    if (state.selectedFilter === "changed" && !g.isChanged) return false;
    if (state.selectedFilter === "unfound" && !g.isUnfound) return false;
    if (!q) return true;
    const batches = g.rlist.map((r) => r.raw_container_cell).join(" ");
    const carrier = g.tr ? `${g.tr.resolved_carrier} ${g.tr.vessel_voyage}` : "";
    return `${g.cno} ${batches} ${carrier}`.toLowerCase().includes(q);
  });

  const tbody = el("table-tbody");
  if (!visible.length) {
    const emptyMsg =
      groups.length === 0
        ? "当前分表的未到港记录暂未填写箱号"
        : "当前筛选条件下无记录";
    tbody.innerHTML = `<tr><td colspan="6" class="empty-cell">${esc(emptyMsg)}</td></tr>`;
    return;
  }

  tbody.innerHTML = visible
    .map((g) => {
      const tr = g.tr;
      const batches = Array.from(new Set(g.rlist.map((x) => x.batch_code).filter(Boolean))).join(" / ");
      const badDigit = g.rlist[0].check_digit_valid === false;

      const carrier = (tr && (tr.resolved_carrier || tr.inferred_carrier)) || g.rlist[0].explicit_carrier || "—";
      const vessel = (tr && tr.vessel_voyage) || g.rlist[0].vessel_voyage || "";
      const pod = (tr && tr.port_of_discharge) || g.rlist[0].port_of_discharge || "";
      let subLine = [vessel, pod].filter(Boolean).join(" · ");
      if (!subLine && tr && tr.query_status === "no_eta" && tr.latest_event_time) {
        subLine = `${tr.latest_event_time.slice(0, 10)} 已装船`;
      }

      let rowClass = "";
      if (g.isDelayed) rowClass = "is-delayed";
      else if (g.isEarly) rowClass = "is-early";

      const tableDateHtml =
        g.tableDates.length > 1
          ? `${g.tableDates.map((d) => `<span class="mono">${esc(d)}</span>`).join(" / ")} <span class="tag tag-warn">表内不一致</span>`
          : `<span class="mono">${esc(g.tableDates[0] || "—")}</span>`;

      let latestHtml = `<span class="sub">—</span>`;
      if (tr && tr.latest_eta) {
        const color = g.isDelayed ? "color: var(--red-text); font-weight: 600;" : g.isEarly ? "color: var(--green-text); font-weight: 600;" : "font-weight: 500;";
        const ataTag = tr.is_actual_arrival ? ` <span class="tag tag-neutral">已到港</span>` : "";
        latestHtml = `<span class="mono" style="${color}">${esc(tr.latest_eta)}</span>${ataTag}`;
      } else if (state.isQuerying && state.apiReady && !tr) {
        latestHtml = `<span class="sub">查询中...</span>`;
      }

      return `
        <tr class="${rowClass}">
          <td>
            <div class="cno">${esc(g.cno)}</div>
            ${batches ? `<div class="sub">${esc(batches)}</div>` : ""}
            ${badDigit ? `<div class="tag tag-warn" style="margin-top:2px;">末位校验码疑似有误(应为${esc(g.rlist[0].expected_check_digit)})</div>` : ""}
          </td>
          <td>${esc(formatLocation(g.rlist))}</td>
          <td>
            <div>${esc(carrier)}</div>
            ${subLine ? `<div class="sub">${esc(subLine)}</div>` : ""}
          </td>
          <td>${tableDateHtml}</td>
          <td>${latestHtml}</td>
          <td>${renderComparisonCell(g)}</td>
        </tr>
      `;
    })
    .join("");
}

async function exportExcel() {
  if (!state.rows.length) return;
  const btn = el("export-btn");
  btn.disabled = true;
  try {
    const conflicts = {};
    for (const g of buildContainerGroups()) {
      if (g.tableDates.length > 1) conflicts[g.cno] = g.tableDates;
    }
    const resp = await fetch("/api/export", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        fname: state.meta ? state.meta.fname : "到港日期核对.xlsx",
        rows: state.rows,
        tracks: state.tracks,
        conflicting_containers: conflicts,
      }),
    });
    if (!resp.ok) return;
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    const today = new Date().toISOString().slice(0, 10).replace(/-/g, "");
    const base = (state.meta ? state.meta.fname : "到港日期核对").replace(/\.xlsx$/i, "");
    a.download = `${base}_到港核对_${today}.xlsx`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  } finally {
    btn.disabled = false;
  }
}

el("query-form").addEventListener("submit", (ev) => {
  ev.preventDefault();
  runQuery();
});

el("clear-url-btn").addEventListener("click", () => {
  el("kdocs-url-input").value = "";
  el("kdocs-url-input").focus();
  renderHistory();
});

el("export-btn").addEventListener("click", exportExcel);

document.querySelectorAll(".filter-pill").forEach((b) => {
  b.addEventListener("click", () => {
    state.selectedFilter = b.getAttribute("data-filter") || "all";
    renderAll();
  });
});

el("search-input").addEventListener("input", (ev) => {
  state.searchQuery = ev.target.value || "";
  renderAll();
});

el("login-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  el("login-error").classList.add("hidden");
  el("login-submit-btn").disabled = true;
  try {
    const resp = await fetch("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ password: el("login-password").value }),
    });
    if (!resp.ok) {
      const d = await resp.json().catch(() => ({}));
      el("login-error").textContent = d.detail || "口令错误";
      el("login-error").classList.remove("hidden");
      return;
    }
    el("login-password").value = "";
    await init();
  } finally {
    el("login-submit-btn").disabled = false;
  }
});

el("logout-btn").addEventListener("click", async () => {
  await fetch("/api/auth/logout", { method: "POST" });
  window.location.reload();
});

init();
