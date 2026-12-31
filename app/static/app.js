const state = {
  meta: null,
  apiReady: false,
  sheets: [],
  rows: [],
  tracks: {},
  queriedAt: "",
  trigger: "",
  activeUrl: "",
  activeSid: "",
  history: [],
  syncTimeStr: "08:00",
  writeback: { configured: false, matches_file: false, token_valid: null, error_code: "", reason: "" },
  quota: null,
  selectedSheet: "__ALL__",
  selectedFilter: "all", // all | changed | unfound
  searchQuery: "",
  isQuerying: false,
  isWritingBack: false,
  dropdownOpen: false,
  modalItems: [],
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

function shortUrl(url) {
  return String(url || "").replace(/^https?:\/\/(www\.)?/i, "");
}

function formatQueryTimeBadge(queriedAt, trigger) {
  if (!queriedAt) return "";
  const shortTs = queriedAt.slice(5, 16); // MM-DD HH:MM
  const mode = trigger === "auto" ? "自动更新" : "手动查询";
  return `${shortTs} ${mode}`;
}

function showNotice(msg, { isError = false, isSuccess = false } = {}) {
  const bar = el("notice-bar");
  if (!msg) {
    bar.classList.add("hidden");
    return;
  }
  bar.textContent = msg;
  bar.classList.toggle("is-error", isError);
  bar.classList.toggle("is-success", isSuccess && !isError);
  bar.classList.remove("hidden");
}

function syncInputButtons() {
  const hasText = Boolean(el("kdocs-url-input").value.trim());
  el("clear-url-btn").classList.toggle("hidden", !hasText);
  el("hist-toggle-btn").classList.toggle("hidden", state.history.length === 0);
}

function renderQuota() {
  const box = el("quota-box");
  const q = state.quota;
  if (!q || !q.configured) {
    box.classList.add("hidden");
    return;
  }
  box.classList.remove("hidden");

  const amtEl = el("quota-amount");
  if (typeof q.remaining_usd === "number") {
    amtEl.textContent = `$${q.remaining_usd.toFixed(2)}`;
    amtEl.classList.toggle("is-low", q.remaining_usd < 0.8 && q.remaining_usd >= 0.2);
    amtEl.classList.toggle("is-critical", q.remaining_usd < 0.2);
  } else {
    amtEl.textContent = "—";
    amtEl.classList.remove("is-low", "is-critical");
  }

  el("qp-schedule").textContent = `每天 ${state.syncTimeStr || "08:00"} 自动查询当前链接`;
  const est = q.estimated_per_query_usd || "0.06~0.09";
  el("qp-cost").textContent = `点「查询」立即刷新，约 $${est}/次`;
  el("sync-btn").title = `立即重新拉取在线表格并查船（预计消耗 $${est}）`;

  if (typeof q.limit_usd === "number" && typeof q.remaining_usd === "number") {
    const resetPart = q.reset_date ? `（${q.reset_date.slice(5)} 重置）` : "";
    el("qp-cycle").textContent = `剩余 $${q.remaining_usd.toFixed(2)} / $${q.limit_usd.toFixed(2)}${resetPart}`;
  } else {
    el("qp-cycle").textContent = "每月 $5.00 免费额度";
  }

  renderWritebackHealth();
}

function renderWritebackHealth() {
  const wb = state.writeback || {};
  const alertBar = el("airscript-alert-bar");
  const qpWb = el("qp-writeback");

  if (wb.configured && wb.token_valid === false) {
    const msg =
      wb.alert_message ||
      wb.reason ||
      "金山文档回写脚本令牌（AirScript-Token）已过期或失效，请在表格 AirScript 脚本编辑器中重新生成令牌。";
    alertBar.textContent = msg;
    alertBar.classList.remove("hidden");
    if (qpWb) {
      qpWb.textContent = wb.error_code === "token_expired" ? "令牌已过期，需重新生成" : "脚本异常，需检查";
      qpWb.className = "qp-err";
    }
    return;
  }

  alertBar.classList.add("hidden");
  if (!qpWb) return;
  if (!wb.configured) {
    qpWb.textContent = "未配置";
    qpWb.className = "";
  } else if (!wb.matches_file) {
    qpWb.textContent = "仅对原绑定表格生效";
    qpWb.className = "";
  } else {
    qpWb.textContent = "已就绪（令牌有效）";
    qpWb.className = "qp-ok";
  }
}

function toggleHistoryDropdown(forceOpen) {
  const next = typeof forceOpen === "boolean" ? forceOpen : !state.dropdownOpen;
  if (next && state.history.length === 0) {
    state.dropdownOpen = false;
  } else {
    state.dropdownOpen = next;
  }
  el("history-dropdown").classList.toggle("hidden", !state.dropdownOpen);
  el("hist-toggle-btn").classList.toggle("is-open", state.dropdownOpen);
  if (state.dropdownOpen) {
    renderHistoryDropdown();
  }
}

function renderHistoryDropdown() {
  const box = el("history-dropdown");
  syncInputButtons();
  if (!state.history.length) {
    box.innerHTML = "";
    box.classList.add("hidden");
    return;
  }

  box.innerHTML = state.history
    .map((item) => {
      const isActive = item.sid && item.sid === state.activeSid;
      const timePart = item.last_queried_at ? ` · ${item.last_queried_at.slice(5, 16)}` : "";
      return `
        <div class="hist-option" data-sid="${esc(item.sid)}" data-url="${esc(item.url)}">
          <div class="hist-main">
            <div class="hist-title-row">
              <span class="hist-fname">${esc(item.fname || item.url)}</span>
              ${isActive ? `<span class="hist-active-tag">当前每日查询</span>` : ""}
            </div>
            <div class="hist-sub">${esc(shortUrl(item.url))}${esc(timePart)}</div>
          </div>
          <button type="button" class="hist-remove" data-del-sid="${esc(item.sid)}" title="删除记录">×</button>
        </div>
      `;
    })
    .join("");

  box.querySelectorAll(".hist-option").forEach((opt) => {
    opt.addEventListener("click", async (ev) => {
      const delSid = ev.target.getAttribute("data-del-sid");
      if (delSid) {
        ev.stopPropagation();
        await deleteHistoryItem(delSid);
        return;
      }
      const chosenUrl = opt.getAttribute("data-url") || "";
      const chosenSid = opt.getAttribute("data-sid") || "";
      el("kdocs-url-input").value = chosenUrl;
      syncInputButtons();
      toggleHistoryDropdown(false);

      // 若服务端已有该历史链接的快照，直接零成本切换预览；点击「查询」则会实时重查并设为新的每日链接
      if (chosenSid && (!state.meta || state.meta.sid !== chosenSid)) {
        const resp = await fetch(`/api/state?sid=${encodeURIComponent(chosenSid)}`);
        if (resp.ok) {
          const d = await resp.json();
          if (d.snapshot) {
            state.writeback = d.writeback || state.writeback;
            renderWritebackHealth();
            applySnapshot(d.snapshot);
          }
        }
      }
    });
  });
}

async function deleteHistoryItem(sid) {
  const resp = await fetch(`/api/history/${encodeURIComponent(sid)}`, { method: "DELETE" });
  if (!resp.ok) return;
  const d = await resp.json();
  state.history = d.history || [];
  state.activeSid = d.active_sid || "";
  state.activeUrl = d.active_kdocs_url || "";
  syncInputButtons();
  if (!state.history.length) {
    toggleHistoryDropdown(false);
  } else {
    renderHistoryDropdown();
  }
}

function updateHeaderDocInfo() {
  if (!state.meta) {
    el("doc-info").textContent = "";
    return;
  }
  const parts = [state.meta.fname];
  const qBadge = formatQueryTimeBadge(state.queriedAt, state.trigger);
  if (qBadge) {
    parts.push(qBadge);
  } else if (state.meta.mtime_iso) {
    parts.push(`表修改于 ${state.meta.mtime_iso.slice(5, 16)}`);
  }
  el("doc-info").textContent = parts.join(" · ");
}

function applySnapshot(snap) {
  if (!snap || !snap.meta) {
    el("result-section").classList.add("hidden");
    el("empty-init-box").classList.remove("hidden");
    updateHeaderDocInfo();
    return;
  }

  state.meta = snap.meta;
  if (typeof snap.api_ready === "boolean") {
    state.apiReady = snap.api_ready;
  }
  state.sheets = snap.sheets || [];
  state.rows = snap.rows || [];
  state.tracks = snap.tracks || {};
  state.queriedAt = snap.queried_at || "";
  state.trigger = snap.trigger || "";

  const activeNames = state.sheets.filter((s) => s.active_ocean_rows > 0).map((s) => s.sheet_name);
  if (state.selectedSheet !== "__ALL__" && !activeNames.includes(state.selectedSheet)) {
    state.selectedSheet = "__ALL__";
  }

  el("empty-init-box").classList.add("hidden");
  el("result-section").classList.remove("hidden");
  updateHeaderDocInfo();
  renderAll();
}

async function refreshQuota() {
  try {
    const resp = await fetch("/api/quota");
    if (resp.ok) {
      state.quota = await resp.json();
      renderQuota();
    }
  } catch {
    // non-fatal
  }
}

async function init() {
  const resp = await fetch("/api/state");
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

  state.activeUrl = info.active_kdocs_url || "";
  state.activeSid = info.active_sid || "";
  state.history = Array.isArray(info.history) ? info.history : [];
  state.syncTimeStr = info.sync_time_str || "08:00";
  state.writeback = info.writeback || { configured: false, matches_file: false, token_valid: null, reason: "" };
  renderWritebackHealth();

  if (state.activeUrl && !el("kdocs-url-input").value) {
    el("kdocs-url-input").value = state.activeUrl;
  }
  syncInputButtons();

  if (info.snapshot) {
    applySnapshot(info.snapshot);
  } else {
    el("empty-init-box").classList.remove("hidden");
  }

  refreshQuota();
}

async function runQuery() {
  if (state.isQuerying) return;
  const rawUrl = el("kdocs-url-input").value.trim();
  if (!rawUrl) {
    el("kdocs-url-input").focus();
    return;
  }

  toggleHistoryDropdown(false);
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

  if (type === "progress") {
    if (state.isQuerying && data.message) {
      el("sync-btn").textContent = data.message.length <= 10 ? data.message : "读取表格...";
    }
  } else if (type === "error") {
    showNotice(data.message || "查询出错", { isError: true });
  } else if (type === "workbook") {
    state.meta = data.meta;
    state.activeSid = data.meta.sid;
    state.activeUrl = data.meta.canonical_url;
    el("kdocs-url-input").value = data.meta.canonical_url;
    state.apiReady = Boolean(data.api_ready);
    state.sheets = data.sheets || [];
    state.rows = data.rows || [];
    state.queriedAt = data.queried_at || "";
    state.trigger = data.trigger || "manual";
    if (data.writeback) {
      state.writeback = data.writeback;
      renderWritebackHealth();
    }
    if (Array.isArray(data.history)) state.history = data.history;

    syncInputButtons();
    updateHeaderDocInfo();

    const activeNames = state.sheets.filter((s) => s.active_ocean_rows > 0).map((s) => s.sheet_name);
    if (state.selectedSheet !== "__ALL__" && !activeNames.includes(state.selectedSheet)) {
      state.selectedSheet = "__ALL__";
    }

    el("empty-init-box").classList.add("hidden");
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
  } else if (type === "complete") {
    if (data.queried_at) state.queriedAt = data.queried_at;
    if (data.trigger) state.trigger = data.trigger;
    if (Array.isArray(data.history)) state.history = data.history;
    if (data.quota) {
      state.quota = data.quota;
      renderQuota();
    }
    syncInputButtons();
    updateHeaderDocInfo();
    renderAll();
  }
}

function buildContainerGroups(rowsInput = null) {
  const scopedRows =
    rowsInput !== null
      ? rowsInput
      : state.selectedSheet === "__ALL__"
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

/**
 * Compute all `(sheet_name, key)` items across the entire workbook where carrier returned
 * a valid `latest_eta` that differs from at least one row's `table_eta`.
 */
function buildWritebackCandidates() {
  const bySheetKey = new Map();
  for (const r of state.rows) {
    const key = r.booking_no || r.container_no;
    if (!key) continue;
    const tr = state.tracks[key];
    if (!tr || tr.query_status !== "found" || !tr.latest_eta) continue;
    if (r.table_eta === tr.latest_eta) continue;

    const mapKey = `${r.sheet_name}|||${key}`;
    if (!bySheetKey.has(mapKey)) {
      bySheetKey.set(mapKey, {
        id: mapKey,
        sheet_name: r.sheet_name,
        key,
        new_eta: tr.latest_eta,
        is_actual: Boolean(tr.is_actual_arrival),
        rows: [],
      });
    }
    bySheetKey.get(mapKey).rows.push(r);
  }

  const items = [];
  for (const entry of bySheetKey.values()) {
    const oldDates = Array.from(new Set(entry.rows.map((x) => x.table_eta).filter(Boolean))).sort();
    const rowNums = entry.rows.map((x) => x.row_number).sort((a, b) => a - b);
    let diffDays = null;
    for (const d of oldDates) {
      const cd = calcDiffDays(d, entry.new_eta);
      if (cd !== null && (diffDays === null || Math.abs(cd) > Math.abs(diffDays))) {
        diffDays = cd;
      }
    }
    items.push({
      ...entry,
      old_dates: oldDates,
      row_numbers: rowNums,
      diff_days: diffDays,
    });
  }

  items.sort((a, b) => (a.old_dates[0] || "").localeCompare(b.old_dates[0] || ""));
  return items;
}

function renderWritebackBar() {
  const bar = el("writeback-bar");
  if (state.isQuerying || !state.meta) {
    bar.classList.add("hidden");
    return;
  }
  const candidates = buildWritebackCandidates();
  if (!candidates.length) {
    bar.classList.add("hidden");
    return;
  }
  const uniqueBoxes = new Set(candidates.map((c) => c.key)).size;
  const totalRows = candidates.reduce((acc, c) => acc + c.row_numbers.length, 0);
  el("writeback-summary").textContent = `检测到 ${uniqueBoxes} 个货柜到港日期有变化（共涉及 ${totalRows} 行）`;
  bar.classList.remove("hidden");
}

function formatRowNumsPreview(nums) {
  const preview = nums.slice(0, 4).join(", ");
  const suffix = nums.length > 4 ? ` 等${nums.length}行` : " 行";
  return `第 ${preview}${suffix}`;
}

function openWritebackModal() {
  const candidates = buildWritebackCandidates();
  if (!candidates.length) return;
  state.modalItems = candidates.map((c) => ({ ...c, checked: true }));

  el("wb-modal-error").classList.add("hidden");
  renderWritebackModalRows();
  el("writeback-overlay").classList.remove("hidden");
}

function closeWritebackModal() {
  if (state.isWritingBack) return;
  el("writeback-overlay").classList.add("hidden");
}

function renderWritebackModalRows() {
  const tbody = el("wb-tbody");
  tbody.innerHTML = state.modalItems
    .map((item, idx) => {
      const oldHtml = item.old_dates.map((d) => `<span class="mono">${esc(d)}</span>`).join(" / ");
      const isDelay = item.diff_days !== null && item.diff_days > 0;
      const isEarly = item.diff_days !== null && item.diff_days < 0;
      const newColor = isDelay
        ? "color: var(--red-text); font-weight: 600;"
        : isEarly
        ? "color: var(--green-text); font-weight: 600;"
        : "font-weight: 600;";
      let diffTag = `<span class="sub">—</span>`;
      if (isDelay) diffTag = `<span class="tag tag-delay">晚 ${item.diff_days} 天</span>`;
      else if (isEarly) diffTag = `<span class="tag tag-early">早 ${Math.abs(item.diff_days)} 天</span>`;

      return `
        <tr>
          <td>
            <input type="checkbox" class="wb-item-check" data-idx="${idx}" ${item.checked ? "checked" : ""} />
          </td>
          <td class="cno">${esc(item.key)}</td>
          <td>${esc(item.sheet_name)} · ${esc(formatRowNumsPreview(item.row_numbers))}</td>
          <td>${oldHtml}</td>
          <td><span class="mono" style="${newColor}">${esc(item.new_eta)}</span></td>
          <td>${diffTag}</td>
        </tr>
      `;
    })
    .join("");

  tbody.querySelectorAll(".wb-item-check").forEach((chk) => {
    chk.addEventListener("change", (ev) => {
      const idx = Number(ev.target.getAttribute("data-idx"));
      if (!Number.isNaN(idx) && state.modalItems[idx]) {
        state.modalItems[idx].checked = ev.target.checked;
      }
      syncWritebackModalFooter();
    });
  });

  syncWritebackModalFooter();
}

function syncWritebackModalFooter() {
  const checkedItems = state.modalItems.filter((x) => x.checked);
  const allChecked = state.modalItems.length > 0 && checkedItems.length === state.modalItems.length;
  const checkAllEl = el("wb-check-all");
  checkAllEl.checked = allChecked;
  checkAllEl.indeterminate = checkedItems.length > 0 && !allChecked;

  const noteEl = el("wb-status-note");
  const confirmBtn = el("confirm-writeback-btn");
  const wb = state.writeback || {};
  const tokenBroken = Boolean(wb.configured && wb.token_valid === false);
  const wbReady = Boolean(wb.configured && wb.matches_file && !tokenBroken);

  noteEl.classList.remove("is-warn", "is-error");
  if (wbReady) {
    noteEl.textContent = "仅修改对应行的「到港时间」列，不消耗查船额度";
  } else if (tokenBroken) {
    noteEl.textContent = wb.alert_message || wb.reason || "金山文档回写脚本令牌已过期或失效";
    noteEl.classList.add("is-error");
  } else {
    noteEl.textContent = wb.reason || "尚未配置金山文档脚本令牌，配置后即可一键写入原表";
    noteEl.classList.add("is-warn");
  }

  const totalRows = checkedItems.reduce((acc, c) => acc + c.row_numbers.length, 0);
  confirmBtn.textContent = checkedItems.length ? `确认修改 (${totalRows} 行)` : "确认修改";
  confirmBtn.disabled = state.isWritingBack || !wbReady || checkedItems.length === 0;
}

async function submitWriteback() {
  if (state.isWritingBack || !state.meta) return;
  const selected = state.modalItems.filter((x) => x.checked);
  if (!selected.length) return;

  state.isWritingBack = true;
  const confirmBtn = el("confirm-writeback-btn");
  const errEl = el("wb-modal-error");
  errEl.classList.add("hidden");
  confirmBtn.disabled = true;
  confirmBtn.textContent = "正在写入...";

  try {
    const resp = await fetch("/api/writeback", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        sid: state.meta.sid,
        kdocs_url: state.meta.canonical_url,
        updates: selected.map((x) => ({
          sheet_name: x.sheet_name,
          key: x.key,
          new_eta: x.new_eta,
          old_dates: x.old_dates,
        })),
      }),
    });

    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      const detail = data.detail;
      const errMsg =
        (detail && typeof detail === "object" ? detail.message : detail) ||
        `写入失败（HTTP ${resp.status}）`;
      const errCode = detail && typeof detail === "object" ? detail.error_code : "";
      if (errCode === "token_expired" || errCode === "script_missing") {
        state.writeback = {
          ...state.writeback,
          configured: true,
          token_valid: false,
          error_code: errCode,
          reason: errMsg,
          alert_message: errMsg,
        };
        renderWritebackHealth();
      }
      errEl.textContent = errMsg;
      errEl.classList.remove("hidden");
      return;
    }

    state.isWritingBack = false;
    closeWritebackModal();

    if (data.snapshot) {
      applySnapshot(data.snapshot);
    } else {
      // 若对象存储导出延迟 1 秒未刷新，先行同步前端本地表内日期
      const updatedMap = new Map(selected.map((x) => [`${x.sheet_name}|||${x.key}`, x.new_eta]));
      for (const r of state.rows) {
        const k = r.booking_no || r.container_no;
        const nk = `${r.sheet_name}|||${k}`;
        if (updatedMap.has(nk)) {
          r.table_eta = updatedMap.get(nk);
        }
      }
      renderAll();
    }

    showNotice(`已更新原表到港日期（共修改 ${data.updated_rows ?? selected.length} 行）`, {
      isSuccess: true,
    });
  } catch (err) {
    errEl.textContent = `请求失败：${err.message || err}`;
    errEl.classList.remove("hidden");
  } finally {
    state.isWritingBack = false;
    syncWritebackModalFooter();
  }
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
    parts.push(`${sname} · ${formatRowNumsPreview(sorted)}`);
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

function renderPortalLinks(tr) {
  if (!tr || !Array.isArray(tr.official_links) || !tr.official_links.length) return "";
  const links = tr.official_links
    .map((lk) => `<a class="ext-link" href="${esc(lk.url)}" target="_blank" rel="noopener noreferrer">${esc(lk.label)} ↗</a>`)
    .join("");
  return `<span class="ext-links">${links}</span>`;
}

function renderAll() {
  if (!state.meta) return;
  renderWritebackBar();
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
        const color = g.isDelayed
          ? "color: var(--red-text); font-weight: 600;"
          : g.isEarly
          ? "color: var(--green-text); font-weight: 600;"
          : "font-weight: 500;";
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
    for (const g of buildContainerGroups(state.rows)) {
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

el("kdocs-url-input").addEventListener("input", () => {
  syncInputButtons();
});

el("kdocs-url-input").addEventListener("focus", () => {
  if (!el("kdocs-url-input").value.trim() && state.history.length > 0) {
    toggleHistoryDropdown(true);
  }
});

el("clear-url-btn").addEventListener("click", () => {
  el("kdocs-url-input").value = "";
  syncInputButtons();
  el("kdocs-url-input").focus();
  if (state.history.length > 0) {
    toggleHistoryDropdown(true);
  }
});

el("hist-toggle-btn").addEventListener("click", (ev) => {
  ev.stopPropagation();
  toggleHistoryDropdown();
});

document.addEventListener("click", (ev) => {
  if (state.dropdownOpen && !el("input-wrap").contains(ev.target)) {
    toggleHistoryDropdown(false);
  }
});

el("open-writeback-btn").addEventListener("click", openWritebackModal);
el("close-writeback-btn").addEventListener("click", closeWritebackModal);
el("cancel-writeback-btn").addEventListener("click", closeWritebackModal);
el("writeback-overlay").addEventListener("click", (ev) => {
  if (ev.target === el("writeback-overlay")) {
    closeWritebackModal();
  }
});

el("wb-check-all").addEventListener("change", (ev) => {
  const checked = ev.target.checked;
  state.modalItems.forEach((it) => {
    it.checked = checked;
  });
  renderWritebackModalRows();
});

el("confirm-writeback-btn").addEventListener("click", submitWriteback);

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
