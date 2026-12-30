const STORAGE_LAST_URL = "ocean_eta_last_kdocs_url";
const STORAGE_HISTORY = "ocean_eta_kdocs_history";

const state = {
  meta: null,
  cutoffDate: "",
  mode: "live",
  providersConfigured: { track17: false, apify: false },
  sheets: [],
  rows: [],
  uniqueContainers: [],
  containerTableEtas: {},
  conflictingContainers: {},
  tracks: {}, // container_no -> ContainerTrackResult
  selectedSheet: "__ALL__",
  selectedFilter: "all", // all | changed | with_box | attention | no_box
  viewMode: "rows", // rows | containers
  searchQuery: "",
  isQuerying: false,
};

const el = (id) => document.getElementById(id);

function escapeHtml(val) {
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
    const parsed = raw ? JSON.parse(raw) : [];
    return Array.isArray(parsed) ? parsed : [];
  } catch {
    return [];
  }
}

function saveToHistory(url, title) {
  const list = loadHistory().filter((item) => item.url !== url);
  list.unshift({ url, title: title || url, ts: Date.now() });
  localStorage.setItem(STORAGE_HISTORY, JSON.stringify(list.slice(0, 6)));
  localStorage.setItem(STORAGE_LAST_URL, url);
  renderHistoryChips();
}

function removeFromHistory(url) {
  const list = loadHistory().filter((item) => item.url !== url);
  localStorage.setItem(STORAGE_HISTORY, JSON.stringify(list));
  renderHistoryChips();
}

function renderHistoryChips() {
  const container = el("history-chips");
  const list = loadHistory();
  const bar = el("history-bar");
  if (!list.length) {
    bar.classList.add("hidden");
    return;
  }
  bar.classList.remove("hidden");
  container.innerHTML = list
    .map(
      (it) => `
      <span class="chip" data-url="${escapeHtml(it.url)}" title="${escapeHtml(it.url)}">
        <span class="chip-select">${escapeHtml(it.title)}</span>
        <span class="chip-remove" data-remove="${escapeHtml(it.url)}" title="移除记录">×</span>
      </span>`
    )
    .join("");

  container.querySelectorAll(".chip").forEach((chip) => {
    chip.addEventListener("click", (ev) => {
      const rm = ev.target.getAttribute("data-remove");
      if (rm) {
        ev.stopPropagation();
        removeFromHistory(rm);
        return;
      }
      el("kdocs-url-input").value = chip.getAttribute("data-url") || "";
    });
  });
}

async function initAuthAndConfig() {
  const resp = await fetch("/api/auth/status");
  const info = await resp.json();

  state.providersConfigured = info.providers_configured || { track17: false, apify: false };
  updateEnvStatusLine(info);

  if (info.can_set_local_keys) {
    el("open-keys-btn").classList.remove("hidden");
  }
  if (info.auth_required && info.authenticated) {
    el("logout-btn").classList.remove("hidden");
  }

  if (info.auth_required && !info.authenticated) {
    el("login-overlay").classList.remove("hidden");
    el("login-password").focus();
    return;
  }

  el("login-overlay").classList.add("hidden");
  const remembered = localStorage.getItem(STORAGE_LAST_URL) || info.default_kdocs_url || "";
  if (remembered && !el("kdocs-url-input").value) {
    el("kdocs-url-input").value = remembered;
  }
  renderHistoryChips();
}

function updateEnvStatusLine(info) {
  const p = state.providersConfigured;
  const parts = ["金山文档免登录实时直读"];
  if (p.track17 && p.apify) {
    parts.push("查船引擎：17TRACK + Apify(OOCL) 已就绪");
  } else if (p.track17) {
    parts.push("查船引擎：17TRACK 已就绪（OOCL 未配 Apify）");
  } else if (p.apify) {
    parts.push("查船引擎：Apify 已就绪");
  } else {
    parts.push("查船 API 待配置（支持一键预览模拟船期效果）");
  }
  if (info && !info.auth_required) {
    parts.push("本地预览免密模式");
  }
  el("env-status-line").textContent = parts.join(" · ");
}

function setStatus(text, { spinning = false, progressPct = null, isError = false } = {}) {
  const banner = el("status-banner");
  banner.classList.remove("hidden");
  banner.style.borderColor = isError ? "#fecdd3" : "";
  banner.style.background = isError ? "#fff1f2" : "";
  el("status-text").style.color = isError ? "#be123c" : "";
  el("status-text").textContent = text;
  el("status-spinner").classList.toggle("hidden", !spinning);

  const track = el("progress-track");
  if (progressPct === null) {
    track.classList.add("hidden");
  } else {
    track.classList.remove("hidden");
    el("progress-fill").style.width = `${Math.min(100, Math.max(2, progressPct))}%`;
  }
}

async function runStreamQuery(overrideMode = null) {
  if (state.isQuerying) return;
  const rawUrl = el("kdocs-url-input").value.trim();
  if (!rawUrl) {
    el("kdocs-url-input").focus();
    return;
  }
  if (overrideMode) {
    el("mode-select").value = overrideMode;
  }
  const lookbackDays = parseInt(el("lookback-select").value, 10) || 0;
  const mode = el("mode-select").value || "live";

  state.isQuerying = true;
  state.tracks = {};
  el("sync-btn").disabled = true;
  el("export-btn").disabled = true;
  el("unconfigured-tip").classList.add("hidden");
  el("demo-warning-tip").classList.add("hidden");
  setStatus("正在直连金山文档检查最新版本并拉取在线表格...", { spinning: true, progressPct: 8 });

  try {
    const resp = await fetch("/api/query/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        kdocs_url: rawUrl,
        lookback_days: lookbackDays,
        mode,
      }),
    });

    if (resp.status === 401) {
      el("login-overlay").classList.remove("hidden");
      setStatus("会话已过期，请重新输入访问口令", { isError: true });
      return;
    }

    if (!resp.ok || !resp.body) {
      const errText = await resp.text();
      setStatus(`请求失败（HTTP ${resp.status}）：${errText}`, { isError: true });
      return;
    }

    const reader = resp.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });

      let boundary;
      while ((boundary = buffer.indexOf("\n\n")) !== -1) {
        const chunk = buffer.slice(0, boundary);
        buffer = buffer.slice(boundary + 2);
        handleSseChunk(chunk);
      }
    }
  } catch (err) {
    setStatus(`网络或连接异常：${err.message || err}`, { isError: true });
  } finally {
    state.isQuerying = false;
    el("sync-btn").disabled = false;
    if (state.rows.length > 0) {
      el("export-btn").disabled = false;
    }
  }
}

function handleSseChunk(rawChunk) {
  let eventType = "message";
  let dataStr = "";
  for (const line of rawChunk.split("\n")) {
    if (line.startsWith("event:")) {
      eventType = line.slice(6).trim();
    } else if (line.startsWith("data:")) {
      dataStr += line.slice(5).trim();
    }
  }
  if (!dataStr) return;
  let payload;
  try {
    payload = JSON.parse(dataStr);
  } catch {
    return;
  }

  if (eventType === "progress") {
    setStatus(payload.message || "处理中...", { spinning: true, progressPct: 18 });
  } else if (eventType === "error") {
    setStatus(`❌ ${payload.message}`, { spinning: false, isError: true });
  } else if (eventType === "workbook") {
    state.meta = payload.meta;
    state.cutoffDate = payload.cutoff_date;
    state.mode = payload.mode;
    state.providersConfigured = payload.providers_configured || state.providersConfigured;
    state.sheets = payload.sheets || [];
    state.rows = payload.rows || [];
    state.uniqueContainers = payload.unique_containers || [];
    state.containerTableEtas = payload.container_table_etas || {};
    state.conflictingContainers = payload.conflicting_containers || {};

    // Default to first sheet that actually has container numbers, or __ALL__
    const sheetWithBox = state.sheets.find((s) => s.with_container_rows > 0);
    if (
      state.selectedSheet !== "__ALL__" &&
      !state.sheets.some((s) => s.sheet_name === state.selectedSheet && s.active_ocean_rows > 0)
    ) {
      state.selectedSheet = sheetWithBox ? sheetWithBox.sheet_name : "__ALL__";
    }

    saveToHistory(state.meta.canonical_url, state.meta.fname);

    el("empty-hero").classList.add("hidden");
    el("kpi-section").classList.remove("hidden");
    el("workspace-section").classList.remove("hidden");

    renderSheetTabs();
    renderMetaStrip();
    refreshKpisAndTable();

    const totalC = state.uniqueContainers.length;
    setStatus(
      `已解析《${state.meta.fname}》活跃海运单 ${state.rows.length} 票（去重后 ${totalC} 个货柜），正在查询最新到港日期...`,
      { spinning: totalC > 0, progressPct: totalC > 0 ? 30 : 100 }
    );
  } else if (eventType === "track_item") {
    const res = payload.result;
    if (res && res.container_no) {
      state.tracks[res.container_no] = res;
    }
    const pct = 30 + Math.round((payload.done / Math.max(1, payload.total)) * 70);
    setStatus(
      `正在实时核对货柜到港日期：${payload.done} / ${payload.total}（最新：${res.container_no}）`,
      { spinning: payload.done < payload.total, progressPct: pct }
    );
    refreshKpisAndTable();
  } else if (eventType === "complete") {
    const noKeys = !state.providersConfigured.track17 && !state.providersConfigured.apify;
    if (state.mode === "demo") {
      el("demo-warning-tip").classList.remove("hidden");
      setStatus(
        `✅ 同步与演示模拟完成：共解析 ${state.rows.length} 票活跃海运单，去重核对 ${payload.tracked_count} 个独立货柜`,
        { spinning: false, progressPct: null }
      );
    } else if (noKeys) {
      el("unconfigured-tip").classList.remove("hidden");
      setStatus(
        `✅ 金山文档实时解析完成：共 ${state.rows.length} 票活跃海运单、${state.uniqueContainers.length} 个独立货柜（待配置查船 API Key）`,
        { spinning: false, progressPct: null }
      );
    } else {
      setStatus(
        `✅ 实时同步查询完成：共解析 ${state.rows.length} 票活跃海运单，完成 ${payload.tracked_count} 个独立货柜船期核对`,
        { spinning: false, progressPct: null }
      );
    }
    refreshKpisAndTable();
  }
}

function classifyRow(row) {
  const cno = row.container_no || "";
  if (!cno) {
    return {
      hasBox: false,
      diffDays: null,
      isChanged: false,
      isDelayed: false,
      isEarly: false,
      isAta: false,
      hasConflict: false,
      needsAttention: false,
      track: null,
    };
  }
  const tr = state.tracks[cno] || null;
  const latestEta = tr ? tr.latest_eta : "";
  const diffDays = calcDiffDays(row.table_eta, latestEta);
  const isDelayed = diffDays !== null && diffDays > 0;
  const isEarly = diffDays !== null && diffDays < 0;
  const isChanged = isDelayed || isEarly;
  const isAta = Boolean(tr && tr.is_actual_arrival);
  const hasConflict = Boolean(state.conflictingContainers[cno]);
  const badCheckDigit = row.check_digit_valid === false;
  const notFound = Boolean(tr && (tr.query_status === "not_found" || tr.query_status === "error"));
  const needsAttention = hasConflict || badCheckDigit || notFound;

  return {
    hasBox: true,
    diffDays,
    isChanged,
    isDelayed,
    isEarly,
    isAta,
    hasConflict,
    badCheckDigit,
    notFound,
    needsAttention,
    track: tr,
  };
}

function getSheetScopedRows() {
  if (state.selectedSheet === "__ALL__") {
    return state.rows;
  }
  return state.rows.filter((r) => r.sheet_name === state.selectedSheet);
}

function matchesFilter(info, filterKey) {
  if (filterKey === "changed") return info.isChanged;
  if (filterKey === "with_box") return info.hasBox;
  if (filterKey === "attention") return info.needsAttention;
  if (filterKey === "no_box") return !info.hasBox;
  return true;
}

function matchesSearch(row, tr, q) {
  if (!q) return true;
  const hay = [
    row.sheet_name,
    row.broker_name,
    row.customer,
    row.waybill,
    row.fba_no,
    row.raw_container_cell,
    row.container_no,
    row.cs_name,
    row.service_type,
    row.table_eta,
    tr ? tr.resolved_carrier : "",
    tr ? tr.vessel_voyage : "",
    tr ? tr.port_of_discharge : "",
    tr ? tr.latest_eta : "",
  ]
    .join(" ")
    .toLowerCase();
  return hay.includes(q);
}

function renderSheetTabs() {
  const wrap = el("sheet-tabs");
  const activeSheets = state.sheets.filter((s) => s.active_ocean_rows > 0);
  const totalBoxes = state.uniqueContainers.length;

  let html = `
    <button type="button" class="tab-btn ${state.selectedSheet === "__ALL__" ? "active" : ""}" data-sheet="__ALL__">
      <span>全部清关行</span>
      <span class="tab-count">${state.rows.length}票 / ${totalBoxes}柜</span>
    </button>
  `;

  for (const sh of activeSheets) {
    const countLabel =
      sh.unique_containers > 0
        ? `${sh.active_ocean_rows}票 / ${sh.unique_containers}柜`
        : `${sh.active_ocean_rows}票`;
    html += `
      <button type="button" class="tab-btn ${state.selectedSheet === sh.sheet_name ? "active" : ""}" data-sheet="${escapeHtml(sh.sheet_name)}">
        <span>${escapeHtml(sh.sheet_name)}</span>
        <span class="tab-count">${countLabel}</span>
      </button>
    `;
  }
  wrap.innerHTML = html;

  wrap.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.selectedSheet = btn.getAttribute("data-sheet") || "__ALL__";
      renderSheetTabs();
      refreshKpisAndTable();
    });
  });
}

function renderMetaStrip() {
  if (!state.meta) return;
  const skippedTotal = state.sheets.reduce((acc, s) => acc + (s.skipped_non_ocean_rows || 0), 0);
  const skippedSheets = state.sheets
    .filter((s) => s.skipped_non_ocean_rows > 0)
    .map((s) => `${s.sheet_name}(${s.skipped_non_ocean_rows})`)
    .join("、");

  el("file-meta-strip").innerHTML = `
    <span>📄 <strong>${escapeHtml(state.meta.fname)}</strong></span>
    <span>实时版本：<code>v${escapeHtml(state.meta.fver)}</code></span>
    ${state.meta.mtime_iso ? `<span>线上最后修改：${escapeHtml(state.meta.mtime_iso)}${state.meta.modifier_name ? ` (${escapeHtml(state.meta.modifier_name)})` : ""}</span>` : ""}
    <span>筛选基准：表内到港 ≥ <code>${escapeHtml(state.cutoffDate)}</code></span>
    ${skippedTotal > 0 ? `<span>🚄 已自动剔除铁路/空运：<strong>${skippedTotal}</strong> 票（${escapeHtml(skippedSheets)}）</span>` : ""}
  `;
}

function refreshKpisAndTable() {
  const scoped = getSheetScopedRows();
  const uniqueBoxes = new Set();
  const changedBoxes = new Set();
  let delayedRows = 0;
  let earlyRows = 0;
  let changedRows = 0;
  let withBoxRows = 0;
  let ataRows = 0;
  let attentionRows = 0;
  let noBoxRows = 0;

  for (const r of scoped) {
    const info = classifyRow(r);
    if (r.container_no) uniqueBoxes.add(r.container_no);
    if (info.hasBox) {
      withBoxRows++;
      if (info.isAta) ataRows++;
    } else {
      noBoxRows++;
    }
    if (info.isChanged) {
      changedRows++;
      changedBoxes.add(r.container_no);
      if (info.isDelayed) delayedRows++;
      if (info.isEarly) earlyRows++;
    }
    if (info.needsAttention) {
      attentionRows++;
    }
  }

  el("kpi-all").textContent = scoped.length;
  el("kpi-all-sub").textContent = `去重独立货柜 ${uniqueBoxes.size} 个`;

  el("kpi-changed").textContent = changedRows;
  el("kpi-changed-sub").textContent = `涉及 ${changedBoxes.size} 柜（延误 ${delayedRows} · 提前 ${earlyRows}）`;

  el("kpi-with-box").textContent = withBoxRows;
  el("kpi-with-box-sub").textContent = `已实际到港(ATA) ${ataRows} 票`;

  el("kpi-attention").textContent = attentionRows;
  el("kpi-attention-sub").textContent = `同柜表内日期冲突或未查到`;

  el("kpi-no-box").textContent = noBoxRows;
  el("kpi-no-box-sub").textContent = `待补充箱号`;

  document.querySelectorAll(".kpi-card").forEach((card) => {
    card.classList.toggle("active", card.getAttribute("data-filter") === state.selectedFilter);
  });

  if (state.viewMode === "containers") {
    renderContainerAggregatedTable(scoped);
  } else {
    renderRowsDetailTable(scoped);
  }
}

function renderDiffBadge(diffDays, isAta, tr) {
  if (!tr) {
    return `<span class="muted small">—</span>`;
  }
  if (tr.query_status === "unconfigured") {
    return `<span class="badge badge-ontime">待配 API Key</span>`;
  }
  if (tr.query_status === "not_found") {
    return `<span class="badge badge-warn">未查到 · 请核对</span>`;
  }
  if (tr.query_status === "error") {
    return `<span class="badge badge-warn" title="${escapeHtml(tr.error_message)}">查询异常</span>`;
  }
  const parts = [];
  if (isAta) {
    parts.push(`<span class="badge badge-ata">✓ 已到港 ATA</span>`);
  }
  if (diffDays !== null) {
    if (diffDays > 0) {
      parts.push(`<span class="badge badge-delay">延误 +${diffDays} 天</span>`);
    } else if (diffDays < 0) {
      parts.push(`<span class="badge badge-early">提前 ${diffDays} 天</span>`);
    } else {
      parts.push(`<span class="badge badge-ontime">准点 (0天)</span>`);
    }
  }
  if (tr.query_status === "demo") {
    parts.push(`<span class="badge badge-demo">演示</span>`);
  }
  return parts.join(" ") || `<span class="muted small">—</span>`;
}

function renderCarrierCell(cno, row, tr) {
  if (!cno) return `<span class="muted small">—</span>`;
  const carrier = (tr && (tr.resolved_carrier || tr.inferred_carrier)) || row.explicit_carrier || "";
  const isLeased = tr ? tr.is_leased : false;
  const badges = [];
  if (carrier) {
    badges.push(`<span class="badge badge-carrier">${escapeHtml(carrier)}</span>`);
  } else if (isLeased) {
    badges.push(`<span class="badge badge-ontime">船司待识别</span>`);
  }
  if (isLeased) {
    badges.push(`<span class="badge badge-leased" title="租箱公司箱号前缀，不直接体现船司">租箱</span>`);
  }
  return badges.join(" ");
}

function renderOfficialLinks(tr) {
  if (!tr || !Array.isArray(tr.official_links) || !tr.official_links.length) return "";
  return `
    <div class="portal-links">
      ${tr.official_links
        .map(
          (lk) =>
            `<a class="portal-link" href="${escapeHtml(lk.url)}" target="_blank" rel="noopener noreferrer" title="打开 ${escapeHtml(lk.label)} 核对">${escapeHtml(lk.label)} ↗</a>`
        )
        .join("")}
    </div>
  `;
}

function renderRowsDetailTable(scopedRows) {
  const thead = el("table-thead");
  const tbody = el("table-tbody");
  const q = state.searchQuery.trim().toLowerCase();

  thead.innerHTML = `
    <tr>
      <th>清关行 / 行号</th>
      <th>客户 / 运单号</th>
      <th>标准箱号 (批次)</th>
      <th>识别船司</th>
      <th>表内原到港</th>
      <th>最新查询 ETA/ATA</th>
      <th>提前 / 延误</th>
      <th>船名航次 · 目的港 · 最新动态</th>
      <th>快捷核对</th>
    </tr>
  `;

  const filtered = [];
  for (const r of scopedRows) {
    const info = classifyRow(r);
    if (!matchesFilter(info, state.selectedFilter)) continue;
    if (!matchesSearch(r, info.track, q)) continue;
    filtered.push({ r, info });
  }

  // Sort: delayed/changed & rows with containers surfaced clearly, then by table_eta ascending
  filtered.sort((a, b) => {
    if (a.info.hasBox !== b.info.hasBox) return a.info.hasBox ? -1 : 1;
    return (a.r.table_eta || "").localeCompare(b.r.table_eta || "");
  });

  if (!filtered.length) {
    tbody.innerHTML = `
      <tr>
        <td colspan="9" style="text-align:center; padding: 36px; color: #64748b;">
          当前筛选条件下没有匹配的记录
        </td>
      </tr>
    `;
    return;
  }

  tbody.innerHTML = filtered
    .map(({ r, info }) => {
      const tr = info.track;
      let rowCls = "";
      if (info.isDelayed) rowCls = "row-delayed";
      else if (info.isEarly) rowCls = "row-early";
      else if (info.hasConflict || info.badCheckDigit) rowCls = "row-conflict";

      const conflictDates = r.container_no ? state.conflictingContainers[r.container_no] : null;
      const warnings = [];
      if (conflictDates) {
        warnings.push(
          `<div class="badge badge-warn" style="margin-top:4px;">⚠️ 同柜表内日期冲突: ${escapeHtml(conflictDates.join(" vs "))}</div>`
        );
      }
      if (info.badCheckDigit) {
        warnings.push(
          `<div class="badge badge-warn" style="margin-top:4px;">⚠️ 箱号校验位疑似笔误 (第11位应为 ${escapeHtml(r.expected_check_digit)})</div>`
        );
      }

      const vessel = (tr && tr.vessel_voyage) || r.vessel_voyage || "";
      const pod = (tr && tr.port_of_discharge) || r.port_of_discharge || "";
      const latestEv = (tr && tr.latest_event) || (tr && tr.error_message) || "";

      return `
        <tr class="${rowCls}">
          <td>
            <div><strong>${escapeHtml(r.sheet_name)}</strong></div>
            <div class="batch-sub">第 ${escapeHtml(r.row_number)} 行${r.cs_name ? ` · ${escapeHtml(r.cs_name)}` : ""}</div>
          </td>
          <td>
            <div><strong>${escapeHtml(r.customer || "—")}</strong></div>
            <div class="batch-sub mono">${escapeHtml(r.waybill || "")}${r.fba_no ? ` · ${escapeHtml(r.fba_no)}` : ""}</div>
            ${r.service_type ? `<div class="batch-sub">${escapeHtml(r.service_type)}</div>` : ""}
          </td>
          <td>
            ${
              r.container_no
                ? `<div class="cno-box">${escapeHtml(r.container_no)}</div>`
                : `<span class="muted small">暂无箱号</span>`
            }
            ${r.batch_code ? `<div class="batch-sub">批次: ${escapeHtml(r.batch_code)}</div>` : ""}
            ${warnings.join("")}
          </td>
          <td>${renderCarrierCell(r.container_no, r, tr)}</td>
          <td class="mono"><strong>${escapeHtml(r.table_eta || "—")}</strong></td>
          <td class="mono">
            ${
              tr && tr.latest_eta
                ? `<strong style="color:${info.isDelayed ? "#be123c" : info.isEarly ? "#15803d" : "#0f172a"}">${escapeHtml(tr.latest_eta)}</strong>`
                : `<span class="muted">${r.container_no ? (state.isQuerying && !tr ? "查询中..." : "—") : "—"}</span>`
            }
          </td>
          <td>${r.container_no ? renderDiffBadge(info.diffDays, info.isAta, tr) : `<span class="muted small">—</span>`}</td>
          <td>
            ${vessel || pod ? `<div><strong>${escapeHtml(vessel)}</strong>${pod ? ` <span class="badge badge-ontime">→ ${escapeHtml(pod)}</span>` : ""}</div>` : ""}
            ${latestEv ? `<div class="batch-sub">${escapeHtml(latestEv)}</div>` : `<span class="muted small">—</span>`}
          </td>
          <td>${r.container_no ? renderOfficialLinks(tr) : ""}</td>
        </tr>
      `;
    })
    .join("");
}

function renderContainerAggregatedTable(scopedRows) {
  const thead = el("table-thead");
  const tbody = el("table-tbody");
  const q = state.searchQuery.trim().toLowerCase();

  thead.innerHTML = `
    <tr>
      <th>标准 11 位箱号</th>
      <th>识别船司</th>
      <th>拼柜票数 / 涉及清关行</th>
      <th>表内原到港</th>
      <th>最新查询 ETA/ATA</th>
      <th>提前 / 延误</th>
      <th>船名航次 · 目的港 · 最新节点</th>
      <th>名下客户与运单</th>
      <th>快捷核对</th>
    </tr>
  `;

  const groups = new Map();
  for (const r of scopedRows) {
    if (!r.container_no) continue;
    if (!groups.has(r.container_no)) {
      groups.set(r.container_no, []);
    }
    groups.get(r.container_no).push(r);
  }

  const items = [];
  for (const [cno, rlist] of groups.entries()) {
    const sampleRow = rlist[0];
    const info = classifyRow(sampleRow);
    // Re-evaluate against all table dates in group
    const tableDates = Array.from(new Set(rlist.map((x) => x.table_eta).filter(Boolean))).sort();
    const tr = state.tracks[cno] || null;
    const latestEta = tr ? tr.latest_eta : "";
    let diffDays = null;
    for (const d of tableDates) {
      const cd = calcDiffDays(d, latestEta);
      if (cd !== null && (diffDays === null || Math.abs(cd) > Math.abs(diffDays))) {
        diffDays = cd;
      }
    }
    const aggInfo = {
      ...info,
      diffDays,
      isDelayed: diffDays !== null && diffDays > 0,
      isEarly: diffDays !== null && diffDays < 0,
      isChanged: diffDays !== null && diffDays !== 0,
    };

    if (!matchesFilter(aggInfo, state.selectedFilter)) continue;
    if (q && !rlist.some((r) => matchesSearch(r, tr, q))) continue;

    items.push({ cno, rlist, tableDates, tr, aggInfo });
  }

  items.sort((a, b) => (a.tableDates[0] || "").localeCompare(b.tableDates[0] || ""));

  if (!items.length) {
    tbody.innerHTML = `
      <tr>
        <td colspan="9" style="text-align:center; padding: 36px; color: #64748b;">
          当前分表或筛选条件下没有带标准 11 位箱号的记录（可切到「📋 按票明细」查看待补箱号单据）
        </td>
      </tr>
    `;
    return;
  }

  tbody.innerHTML = items
    .map(({ cno, rlist, tableDates, tr, aggInfo }) => {
      let rowCls = "";
      if (aggInfo.isDelayed) rowCls = "row-delayed";
      else if (aggInfo.isEarly) rowCls = "row-early";
      else if (tableDates.length > 1 || aggInfo.badCheckDigit) rowCls = "row-conflict";

      const sheets = Array.from(new Set(rlist.map((x) => x.sheet_name))).join(" / ");
      const batches = Array.from(new Set(rlist.map((x) => x.batch_code).filter(Boolean))).join("、");
      const customers = rlist
        .slice(0, 5)
        .map((x) => `${x.customer || "未知"}(${x.waybill || "无单号"})`)
        .join("、");
      const moreCount = rlist.length > 5 ? ` 等共 ${rlist.length} 票` : "";

      const vessel = (tr && tr.vessel_voyage) || rlist[0].vessel_voyage || "";
      const pod = (tr && tr.port_of_discharge) || rlist[0].port_of_discharge || "";
      const latestEv = (tr && tr.latest_event) || (tr && tr.error_message) || "";

      return `
        <tr class="${rowCls}">
          <td>
            <div class="cno-box">${escapeHtml(cno)}</div>
            ${batches ? `<div class="batch-sub">批次: ${escapeHtml(batches)}</div>` : ""}
            ${
              aggInfo.badCheckDigit
                ? `<div class="badge badge-warn" style="margin-top:4px;">⚠️ 校验位疑似笔误(应为${escapeHtml(rlist[0].expected_check_digit)})</div>`
                : ""
            }
          </td>
          <td>${renderCarrierCell(cno, rlist[0], tr)}</td>
          <td>
            <div><strong>${rlist.length} 票拼柜</strong></div>
            <div class="batch-sub">${escapeHtml(sheets)}</div>
          </td>
          <td class="mono">
            ${
              tableDates.length > 1
                ? `<div class="badge badge-warn">⚠️ 冲突: ${escapeHtml(tableDates.join(" / "))}</div>`
                : `<strong>${escapeHtml(tableDates[0] || "—")}</strong>`
            }
          </td>
          <td class="mono">
            ${
              tr && tr.latest_eta
                ? `<strong style="color:${aggInfo.isDelayed ? "#be123c" : aggInfo.isEarly ? "#15803d" : "#0f172a"}">${escapeHtml(tr.latest_eta)}</strong>`
                : `<span class="muted">${state.isQuerying && !tr ? "查询中..." : "—"}</span>`
            }
          </td>
          <td>${renderDiffBadge(aggInfo.diffDays, aggInfo.isAta, tr)}</td>
          <td class="col-compact-wrap">
            ${vessel || pod ? `<div><strong>${escapeHtml(vessel)}</strong>${pod ? ` <span class="badge badge-ontime">→ ${escapeHtml(pod)}</span>` : ""}</div>` : ""}
            ${latestEv ? `<div class="batch-sub">${escapeHtml(latestEv)}</div>` : `<span class="muted small">—</span>`}
          </td>
          <td class="small col-compact-wrap">${escapeHtml(customers + moreCount)}</td>
          <td>${renderOfficialLinks(tr)}</td>
        </tr>
      `;
    })
    .join("");
}

async function exportExcel() {
  if (!state.rows.length) return;
  el("export-btn").disabled = true;
  try {
    const resp = await fetch("/api/export", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        fname: state.meta ? state.meta.fname : "海运到港核对.xlsx",
        rows: state.rows,
        tracks: state.tracks,
        conflicting_containers: state.conflictingContainers,
      }),
    });
    if (!resp.ok) {
      alert("导出失败，请重试");
      return;
    }
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    const today = new Date().toISOString().slice(0, 10).replace(/-/g, "");
    const base = (state.meta ? state.meta.fname : "海运到港核对").replace(/\.xlsx$/i, "");
    a.download = `${base}_船期核对_${today}.xlsx`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  } finally {
    el("export-btn").disabled = false;
  }
}

// Event bindings
el("query-form").addEventListener("submit", (ev) => {
  ev.preventDefault();
  runStreamQuery();
});

el("clear-url-btn").addEventListener("click", () => {
  el("kdocs-url-input").value = "";
  el("kdocs-url-input").focus();
});

el("try-demo-btn").addEventListener("click", () => {
  runStreamQuery("demo");
});

el("back-live-btn").addEventListener("click", () => {
  runStreamQuery("live");
});

el("export-btn").addEventListener("click", exportExcel);

document.querySelectorAll(".kpi-card").forEach((card) => {
  card.addEventListener("click", () => {
    state.selectedFilter = card.getAttribute("data-filter") || "all";
    refreshKpisAndTable();
  });
});

el("view-rows-btn").addEventListener("click", () => {
  state.viewMode = "rows";
  el("view-rows-btn").classList.add("active");
  el("view-containers-btn").classList.remove("active");
  refreshKpisAndTable();
});

el("view-containers-btn").addEventListener("click", () => {
  state.viewMode = "containers";
  el("view-containers-btn").classList.add("active");
  el("view-rows-btn").classList.remove("active");
  refreshKpisAndTable();
});

el("table-search").addEventListener("input", (ev) => {
  state.searchQuery = ev.target.value || "";
  refreshKpisAndTable();
});

el("login-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const pw = el("login-password").value;
  el("login-error").classList.add("hidden");
  el("login-submit-btn").disabled = true;
  try {
    const resp = await fetch("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ password: pw }),
    });
    if (!resp.ok) {
      const data = await resp.json().catch(() => ({}));
      el("login-error").textContent = data.detail || "访问口令验证失败";
      el("login-error").classList.remove("hidden");
      return;
    }
    el("login-password").value = "";
    await initAuthAndConfig();
  } finally {
    el("login-submit-btn").disabled = false;
  }
});

el("logout-btn").addEventListener("click", async () => {
  await fetch("/api/auth/logout", { method: "POST" });
  window.location.reload();
});

el("open-keys-btn").addEventListener("click", () => {
  el("keys-modal").classList.remove("hidden");
});

el("close-keys-modal").addEventListener("click", () => {
  el("keys-modal").classList.add("hidden");
});

el("cancel-keys-btn").addEventListener("click", () => {
  el("keys-modal").classList.add("hidden");
});

el("keys-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const resp = await fetch("/api/local-keys", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      track17_api_key: el("input-track17-key").value,
      apify_api_token: el("input-apify-token").value,
    }),
  });
  if (resp.ok) {
    el("keys-modal").classList.add("hidden");
    await initAuthAndConfig();
  }
});

initAuthAndConfig();
