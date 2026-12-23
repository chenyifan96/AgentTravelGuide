/* 前端逻辑：聊天（SSE）、行程时间线、地图、风险面板、版本切换、导出。 */
"use strict";

let tripId = null;
let config = { has_map: false };
let pendingImages = [];
let mapObj = null;
let sending = false;

const $ = (sel) => document.querySelector(sel);
const messagesEl = $("#messages");
const statusEl = $("#agent-status");
const inputEl = $("#input");
const sendBtn = $("#send-btn");
const fileInput = $("#file-input");
const exportBtn = $("#export-btn");
let statusBase = "";
let statusTimer = null;
function setStatus(text) {
  statusBase = text;
  statusEl.textContent = text;
  statusEl.classList.remove("hidden");
}
function startElapsed() {
  const t0 = Date.now();
  if (statusTimer) clearInterval(statusTimer);
  statusTimer = setInterval(() => {
    if (statusBase) statusEl.textContent = `${statusBase} · 已等待 ${Math.round((Date.now() - t0) / 1000)}s`;
  }, 1000);
}
function stopStatus() {
  if (statusTimer) clearInterval(statusTimer);
  statusTimer = null;
  statusEl.classList.add("hidden");
}

// ---------- 初始化与历史规划 ----------
async function init() {
  config = await fetch("/api/config").then((r) => r.json());
  $("#map-status").textContent = config.has_map ? "地图已启用" : "未配置地图 Key";
  if (config.has_map) loadAmapScript();

  // 恢复最近用的行程；不在列表里就取最近创建的；一个都没有才新建
  const trips = await fetch("/api/trips").then((r) => r.json());
  tripId = localStorage.getItem("trip_id");
  if (!tripId || tripId === "undefined" || !trips.some((t) => t.id === tripId)) {
    tripId = trips[0]?.id || null;
  }
  if (!tripId) {
    await createTrip(false);
  } else {
    await enterTrip(tripId);
  }
}

async function renderTripSidebar() {
  const trips = await fetch("/api/trips").then((r) => r.json());
  const el = $("#trip-list");
  el.innerHTML = "";
  for (const t of trips) {
    const item = document.createElement("div");
    item.className = "trip-item" + (t.id === tripId ? " active" : "");
    const dates = t.start_date ? `${t.start_date}${t.end_date ? " ~ " + t.end_date.slice(5) : ""}` : "未定日期";
    item.innerHTML = `<div class="t-title" title="点击改名">${escapeHtml(t.title)}</div>` +
      `<div class="t-meta t-dates" title="点击改出发日期（整体平移）">📅 ${dates}</div>`;
    // 名字：点一下直接改
    item.querySelector(".t-title").onclick = (e) => {
      e.stopPropagation();
      openModal("重命名规划", "规划名称", t.title, async (title) => {
        if (!title) return;
        await fetch(`/api/trips/${t.id}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ title }),
        });
        await renderTripSidebar();
        await refreshTrip();
      });
    };
    // 日期：点一下直接改。所有行程都选出发+返程两个日期：
    // 有行程版本时走版本平移并对齐天数（星期/闭馆结论都重算）；
    // 还没有版本的只记行程起止日期。
    item.querySelector(".t-dates").onclick = async (e) => {
      e.stopPropagation();
      openModal("修改出行日期", "出发日期", t.start_date || "", async (d, d2) => {
        if (!d) return;
        let start = d, end = d2 || "";
        if (end && end < start) [start, end] = [end, start];   // 选反了自动对调
        if (t.current_version_id) {
          await fetch(`/api/versions/${t.current_version_id}/dates`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ start_date: start, end_date: end || undefined }),
          });
        } else {
          await fetch(`/api/trips/${t.id}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ title: t.title, start_date: start, end_date: end || undefined }),
          });
        }
        await renderTripSidebar();
        await refreshTrip();
      }, "date", { label: "返程日期（可不填）", type: "date", value: t.end_date || "" });
    };
    const ren = document.createElement("button");
    ren.className = "t-del";
    ren.textContent = "✎";
    ren.title = "重命名";
    ren.onclick = async (e) => {
      e.stopPropagation();
      item.querySelector(".t-title").click();
    };
    item.appendChild(ren);
    const del = document.createElement("button");
    del.className = "t-del";
    del.textContent = "✕";
    del.title = "删除该规划";
    del.onclick = async (e) => {
      e.stopPropagation();
      if (!confirm(`删除「${t.title}」及其全部对话和版本？`)) return;
      await fetch(`/api/trips/${t.id}`, { method: "DELETE" });
      const trips = (await fetch("/api/trips").then((r) => r.json()))
        .filter((x) => x.id !== t.id);
      if (t.id === tripId) {
        if (trips[0]) {
          await enterTrip(trips[0].id);
        } else {
          await createTrip(false);
        }
      }
      await renderTripSidebar();
    };
    item.appendChild(del);
    item.onclick = () => enterTrip(t.id);
    el.appendChild(item);
  }
  return trips;
}

/* 命名弹窗（新建 / 重命名共用）。cb 收到输入的名称（可能为空串）。 */
let modalCallback = null;
function openModal(title, placeholder, value, cb, type, second) {
  $("#modal-title").textContent = title;
  const input = $("#modal-input");
  input.value = value || "";
  input.placeholder = placeholder || "";
  input.type = type || "text";          // "date" 时变成日期选择器
  // 可选的第二个输入框（如"修改出行日期"时的返程日期）
  const old = $("#modal-extra");
  if (old) old.remove();
  if (second) {
    const wrap = document.createElement("div");
    wrap.id = "modal-extra";
    wrap.style.marginTop = "8px";
    wrap.innerHTML = `<div class="muted small">${second.label || ""}</div>` +
      `<input id="modal-input2" type="${second.type || "text"}" value="${second.value || ""}"` +
      ` style="width:100%;margin-top:4px">`;
    input.after(wrap);
  }
  modalCallback = cb;
  $("#modal").classList.remove("hidden");
  input.focus();
}
function closeModal() {
  $("#modal").classList.add("hidden");
  modalCallback = null;
  const extra = $("#modal-extra");
  if (extra) extra.remove();
}

async function createTrip(greet, title) {
  const res = await fetch("/api/trips", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ title: (title || "").trim() || "我的行程" }),
  }).then((r) => r.json());
  tripId = res.trip_id;
  localStorage.setItem("trip_id", tripId);
  await enterTrip(res.trip_id);
  await renderTripSidebar();
  if (greet !== false) {
    addBubble("bot", `「${(title || "").trim() || "我的行程"}」准备好了！把行程发给我（文字或截图都行），或者告诉我目的地和日期，我帮你从零规划。`);
  }
}

async function enterTrip(id) {
  if (id === undefined || id === null) return;   // 防 undefined 覆盖
  tripId = id;
  if (id) localStorage.setItem("trip_id", id);
  messagesEl.innerHTML = "";
  await loadHistory();
  await refreshTrip();
  await renderTripSidebar();
}

async function loadHistory() {
  if (!tripId) return;
  const msgs = await fetch(`/api/trips/${tripId}/messages`).then((r) => r.json()).catch(() => []);
  // 找到最后一条带【可选项】的助手消息：若它之后没有用户回复，说明问题还悬着，选项保持可点
  let liveOptionsIdx = -1;
  (msgs || []).forEach((m, i) => {
    if (m.role === "assistant" && m.content.includes("【可选项】")) liveOptionsIdx = i;
  });
  if ((msgs || []).length && msgs[msgs.length - 1].role === "user") {
    liveOptionsIdx = -1;   // 用户已经答过最后一条，选项视为已处理
  }
  for (const [i, m] of (msgs || []).entries()) {
    if (m.role === "user") {
      addBubble("user", m.content);
      continue;
    }
    const { body, options } = splitChoices(m.content);
    if (options.length && i === liveOptionsIdx) {
      // 悬而未决的问题：正文 + 可点击的选项
      const el = addBubble("bot", body);
      maybeQr(body);
      addChoiceChips(el, options);
    } else {
      const optText = options.length ? "\n（选项：" + options.join(" / ") + "）" : "";
      const el = addBubble("bot", body + optText);
      maybeQr(body);
    }
  }
  if ((msgs || []).length) messagesEl.scrollTop = messagesEl.scrollHeight;
}

let amapReady = false;          // 高德脚本加载完成（之前没等 onload 就画图，window.AMap 还不存在）
let amapFailed = false;
let lastItinerary = null;       // 地图脚本加载完之前收到的行程，加载后补画

function loadAmapScript() {
  window._AMapSecurityConfig = { securityJsCode: config.map_secret };
  const s = document.createElement("script");
  s.src = `https://webapi.amap.com/maps?v=2.0&key=${config.map_key}`;
  s.onload = () => {
    amapReady = true;
    $("#map-status").textContent = "地图已启用";
    if (lastItinerary) renderMap(lastItinerary);
  };
  s.onerror = () => {
    amapFailed = true;
    $("#map-status").textContent = "地图脚本加载失败（已退回路线示意图）";
    if (lastItinerary) renderMap(lastItinerary);
  };
  document.head.appendChild(s);
}
function mapFallbackHint() {
  $("#map-fallback").classList.remove("hidden");
  return '<div style="padding:16px;color:#8a8f99">地图加载失败，用示意模式展示。</div>';
}

// ---------- 聊天 ----------
function addBubble(role, text) {
  const el = document.createElement("div");
  el.className = `bubble ${role}`;
  el.textContent = text;
  messagesEl.appendChild(el);
  messagesEl.scrollTop = messagesEl.scrollHeight;
  return el;
}

/* 回复里出现专属地图链接时补一个二维码 */
function maybeQr(text) {
  const m = text.match(/amapuri:\/\/\S+/);
  if (!m) return;
  const img = document.createElement("img");
  img.className = "qr";
  img.src = `/api/qr?text=${encodeURIComponent(m[0])}`;
  img.title = "手机高德 App 扫码打开";
  messagesEl.appendChild(img);
  messagesEl.scrollTop = messagesEl.scrollHeight;
}

fileInput.addEventListener("change", async () => {
  for (const file of fileInput.files) {
    const form = new FormData();
    form.append("file", file);
    const res = await fetch("/api/images", { method: "POST", body: form });
    if (res.ok) {
      const { image_id } = await res.json();
      pendingImages.push(image_id);
      const img = document.createElement("img");
      img.src = URL.createObjectURL(file);
      $("#previews").appendChild(img);
    } else {
      addBubble("bot", "图片上传失败，请换个文件试试。");
    }
  }
  fileInput.value = "";
});

sendBtn.addEventListener("click", () => send());
inputEl.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(); }
});
exportBtn.addEventListener("click", () => send("导出到高德地图"));

// 事件只绑定一次（不在 init 里绑，否则删行程后 init 重跑会叠加监听器）
$("#new-trip-btn").addEventListener("click", () => {
  openModal("新建规划", "给这次规划起个名字（可留空）", "", (title) => createTrip(true, title));
});
$("#modal-ok").addEventListener("click", () => {
  const v = $("#modal-input").value.trim();
  const v2 = $("#modal-input2") ? $("#modal-input2").value.trim() : null;
  const cb = modalCallback;
  closeModal();
  if (cb) cb(v, v2);
});
$("#modal-cancel").addEventListener("click", closeModal);
$("#modal-input").addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); $("#modal-ok").click(); }
  if (e.key === "Escape") closeModal();
});

async function send(forcedText) {
  if (sending) return;
  const text = forcedText !== undefined ? forcedText : inputEl.value.trim();
  if (!text && pendingImages.length === 0) return;
  sending = true;
  sendBtn.disabled = true;
  exportBtn.disabled = true;
  if (forcedText === undefined) inputEl.value = "";
  const imgs = pendingImages.splice(0);
  $("#previews").innerHTML = "";
  addBubble("user", text + (imgs.length ? `\n[附图 ${imgs.length} 张]` : ""));
  setStatus("思考中……");
  startElapsed();

  try {
    const res = await fetch(`/api/trips/${tripId}/chat`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text, image_ids: imgs }),
    });
    if (!res.ok) {
      const detail = await res.text().catch(() => "");
      addBubble("bot", `发送失败（HTTP ${res.status}）${detail ? "：" + detail.slice(0, 120) : ""}。请刷新页面重试。`);
      return;
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let idx;
      while ((idx = buf.indexOf("\n\n")) >= 0) {
        const block = buf.slice(0, idx);
        buf = buf.slice(idx + 2);
        const ev = parseSse(block);
        if (!ev) continue;
        if (ev.event === "dispatch" || (ev.event === "agent_start")) {
          startElapsed();   // 新动作开始：等待计时归零（和后端的分动作计时一致）
        }
        if (ev.event === "agent_start") {
          setStatus(`🔧 ${agentName(ev.agent)}工作中……`);
        } else if (ev.event === "agent_progress") {
          setStatus(`🔧 ${agentName(ev.agent)}：${ev.message || ""}`);
        } else if (ev.event === "agent_end") {
          setStatus("");
        } else if (ev.event === "audit_progress") {
          // 核查/交通每查完一天就刷新：当天的风险标记立即亮起
          await refreshTrip();
        } else if (ev.event === "version") {
          // planner 每产出一个方案就推送一次：刷新行程栏页签与时间线
          statusEl.textContent = `✅ 新方案已就绪：${ev.label}${ev.state ? "（" + ev.state + "）" : ""}`;
          await refreshTrip();
        } else if (ev.event === "message") {
          statusEl.classList.add("hidden");
          const { body, options } = splitChoices(ev.text);
          const el = addBubble("bot", body);
          if (/\bv_[0-9a-f]+\b/.test(ev.text)) exportBtn.classList.remove("hidden");
          maybeQr(body);
          addChoiceChips(el, options);
        } else if (ev.event === "error") {
          stopStatus();
          addBubble("bot", `出错了：${ev.message}`);
        } else if (ev.event === "done") {
          await refreshTrip();
        }
      }
    }
  } catch (e) {
    addBubble("bot", `连接中断：${e.message}`);
  } finally {
    stopStatus();
    sendBtn.disabled = false;
    exportBtn.disabled = false;
    sending = false;
  }
}

/* 把回复里的【可选项】块拆出来：正文一条条提问，选项渲染成可点击按钮 */
function splitChoices(text) {
  const idx = text.indexOf("【可选项】");
  if (idx < 0) return { body: text, options: [] };
  const body = text.slice(0, idx).trim();
  const options = text.slice(idx + "【可选项】".length).split("\n")
    .map((line) => line.replace(/^[-*]\s*/, "").trim())
    .filter(Boolean);
  return { body, options };
}

function addChoiceChips(bubbleEl, options) {
  if (!options.length) return;
  const row = document.createElement("div");
  row.className = "choice-row";
  for (const opt of options) {
    const chip = document.createElement("button");
    chip.className = "choice-chip";
    chip.textContent = opt;
    chip.onclick = () => {
      row.querySelectorAll(".choice-chip").forEach((c) => c.classList.add("answered"));
      send(opt);
    };
    row.appendChild(chip);
  }
  bubbleEl.appendChild(row);
}

function parseSse(block) {
  let event = "message", data = "";
  for (const line of block.split("\n")) {
    if (line.startsWith("event: ")) event = line.slice(7).trim();
    else if (line.startsWith("data: ")) data += line.slice(6);
  }
  if (!data) return null;
  try { return { event, ...JSON.parse(data) }; } catch { return null; }
}

function agentName(key) {
  return { parser: "行程解析", checker: "核查", transport: "交通", explorer: "探索", planner: "规划" }[key] || key;
}

// ---------- 行程 / 版本 / 风险 ----------
async function refreshTrip() {
  if (!tripId) return;
  const res = await fetch(`/api/trips/${tripId}`);
  if (!res.ok) return;
  const data = await res.json();
  renderVersions(data);
  renderTimeline(data);
  renderRisks(data);
  exportBtn.classList.toggle("hidden", !data.current);
}

function renderVersions(data) {
  /* 版本标签页：每个规划版本都是行程栏里的一个页签，点开看哪版 */
  const el = $("#versions");
  if (!data.versions.length) { el.innerHTML = ""; return; }
  el.innerHTML = "";
  const label = document.createElement("span");
  label.className = "muted small";
  label.textContent = `规划版本（${data.versions.length}）：`;
  el.appendChild(label);
  const SRC_CN = { parser: "解析", planner: "规划", checker: "核查", transport: "交通", user: "手动" };
  for (const v of data.versions) {
    const chip = document.createElement("button");
    const isCur = v.id === data.trip.current_version_id;
    chip.className = "chip" + (isCur ? " current" : "");
    const src = SRC_CN[v.source] || v.source;
    chip.textContent = `${isCur ? "✔ " : ""}${v.label}（${src}）`;
    chip.title = `${v.id} · 点击${isCur ? "刷新" : "切换"}到该版本`;
    chip.onclick = async () => {
      if (isCur) { await refreshTrip(); return; }
      await fetch(`/api/trips/${tripId}/versions/${v.id}/activate`, { method: "POST" });
      await refreshTrip();
    };
    el.appendChild(chip);
  }
}

const KIND_CN = { attraction: "景点", meal: "用餐", hotel: "住宿", station: "车站", airport: "机场", other: "" };
const WEEK_CN = "一二三四五六日";
const LEVEL_CN = { high: "高", medium: "中", low: "低" };
const STATUS_CN = { verified: "已核实", unverified: "未核实", unavailable_now: "暂不可查" };

const KIND_SHORT = {
  closed_day: "闭馆", outside_hours: "时段外", last_entry: "停止检票", booking_missing: "预约",
  transport_tight: "衔接紧", transfer_risk: "跨城", backtrack: "折返", over_packed: "过满",
  meal_missing: "缺用餐", weather: "天气", unverified: "未核实",
};
/* 跟着日期走的风险（不挂在具体景点上） */
const DAY_LEVEL_KINDS = new Set(["weather", "over_packed", "meal_missing", "backtrack", "transfer_risk"]);

function weatherIcon(w) {
  if (w.includes("雪")) return "🌨️";
  if (w.includes("雨")) return "🌧️";
  if (w.includes("雷")) return "⛈️";
  if (w.includes("阴")) return "☁️";
  if (w.includes("多云")) return "⛅";
  if (w.includes("晴")) return "☀️";
  return "🌤️";
}

function riskBadge(r) {
  /* 风险小徽章：颜色按等级，悬停看详情 */
  const color = { high: "var(--high)", medium: "var(--mid)", low: "var(--low)" }[r.level] || "var(--muted)";
  const st = (r.status || {}).state;
  const ring = st === "verified" ? "" : (st === "unverified" ? "（未核实）" : "（暂不可查）");
  const span = document.createElement("span");
  span.className = "risk-badge";
  span.style.borderColor = color;
  span.style.color = color;
  span.textContent = `${r.level === "high" ? "🔴" : r.level === "medium" ? "🟡" : "🔵"} ${KIND_SHORT[r.kind] || r.kind}${ring}`;
  span.title = `${r.title}\n${r.detail || ""}${r.suggestion ? "\n建议：" + r.suggestion : ""}`;
  return span;
}

function renderTimeline(data) {
  const timelineEl = $("#timeline");
  const cur = data.current;
  if (!cur || !cur.itinerary || !cur.itinerary.days.length) {
    timelineEl.innerHTML = '<p class="muted">发一份行程（文字或截图）开始体检。</p>';
    return;
  }
  const risks = (data.risks || []).map((r) => r.risk);

  // 风险归类：跟景点的挂景点，跟日期的挂日期
  const byStop = {}, byDay = {};
  for (const r of risks) {
    if (!DAY_LEVEL_KINDS.has(r.kind) && (r.stop_ids || []).length) {
      for (const sid of r.stop_ids) (byStop[sid] = byStop[sid] || []).push(r);
    } else if (r.date) {
      (byDay[r.date] = byDay[r.date] || []).push(r);
    }
  }

  timelineEl.innerHTML = "";
  const weather = data.weather || {};
  let dayIndex = -1;
  for (const day of cur.itinerary.days) {
    dayIndex += 1;
    const block = document.createElement("div");
    block.className = "day-block";
    const d = day.date;
    const wd = d ? `周${WEEK_CN[(new Date(d + "T12:00:00").getDay() + 6) % 7]}` : "";
    const w = weather[d];
    const wTxt = w && w.dayweather
      ? ` <span class="day-weather">${weatherIcon(w.dayweather)} ${escapeHtml(w.dayweather)} ${w.daytemp}~${w.nighttemp}℃</span>` : "";
    const dayRisks = byDay[d] || [];
    const dayBadges = dayRisks.length
      ? ` <span class="day-risk">${dayRisks.map(riskBadge).map((b) => b.outerHTML).join("")}</span>` : "";
    block.innerHTML = `<div class="day-title${dayIndex === mapDayIndex ? " on-map" : ""}" data-day="${dayIndex}" title="点击在地图上显示这一天">${d || "日期待确认"} ${wd}${wTxt}${dayBadges}</div>`;
    block.querySelector(".day-title").addEventListener("click", () => {
      mapDayIndex = dayIndex;
      renderMap(cur.itinerary);
      timelineEl.querySelectorAll(".day-title").forEach((t, i) => t.classList.toggle("on-map", +t.dataset.day === mapDayIndex));
    });
    // 日期级风险里只有天气类给详情行；其他（如没挂到景点上的预约提醒）只留徽章，悬停看详情
    for (const r of dayRisks) {
      if (r.kind !== "weather") continue;
      const note = document.createElement("div");
      note.className = `day-risk-note ${r.level}`;
      note.textContent = `${r.title}${r.suggestion ? " · " + r.suggestion : ""}`;
      note.title = r.detail || "";
      block.appendChild(note);
    }
    for (const stop of day.stops) {
      const card = document.createElement("div");
      card.className = "stop-card";
      const kind = KIND_CN[stop.kind] ? `<span class="stop-kind">${KIND_CN[stop.kind]}</span>` : "";
      const stopRisks = byStop[stop.stop_id] || [];
      const badges = stopRisks.length
        ? `<span class="stop-risks">${stopRisks.map(riskBadge).map((b) => b.outerHTML).join("")}</span>` : "";
      card.innerHTML = `<span class="stop-time">${stop.start || ""}</span>` +
        `<span class="stop-name">${escapeHtml(stop.name)}</span>${kind}` +
        (stop.poi_id ? "" : ' <span class="stop-kind">待确认</span>') + badges;
      block.appendChild(card);
    }
    timelineEl.appendChild(block);
  }
  renderMap(cur.itinerary);
}

function renderRisks(data) {
  const el = $("#risks");
  const rows = (data.risks || []).map((r) => r.risk ? { ...r.risk, db_id: r.id, resolved: r.resolved } : r.risk);
  $("#risk-count").textContent = rows.length ? `${rows.length} 条` : "";
  if (!rows.length) {
    el.innerHTML = '<p class="muted">行程体检后显示分级风险。</p>';
    return;
  }
  const order = ["high", "medium", "low"];
  const groups = { high: [], medium: [], low: [], unknown: [] };
  for (const r of rows) {
    // 暂不可查和未核实的单独成组（如实回复规则）
    const st = (r.status || {}).state;
    if (r.kind === "weather" && st === "unavailable_now" || st === "unverified") groups.unknown.push(r);
    else (groups[r.level] || groups.unknown).push(r);
  }
  el.innerHTML = "";
  const titles = { high: "🔴 高风险", medium: "🟡 中风险", low: "🟢 低风险", unknown: "⚪ 未核实 / 暂不可查" };
  for (const key of [...order, "unknown"]) {
    const list = groups[key];
    if (!list.length) continue;
    const h = document.createElement("div");
    h.className = "risk-group-title";
    h.textContent = `${titles[key]}（${list.length}）`;
    el.appendChild(h);
    for (const r of list) renderRisk(el, r, key === "unknown" ? r.level || "low" : key);
  }
}

function renderRisk(el, r, level) {
  const div = document.createElement("div");
  div.className = `risk ${level}`;
  const st = (r.status || {}).state;
  const stTag = STATUS_CN[st] ? `<span class="badge">${STATUS_CN[st]}</span>` : "";
  const when = r.date ? `${r.date} ` : "";
  div.innerHTML =
    `<div class="risk-title">${stTag}${escapeHtml(when + r.title)}</div>` +
    `<div class="risk-detail">${escapeHtml(r.detail || "")}</div>` +
    (r.suggestion ? `<div class="risk-suggestion">建议：${escapeHtml(r.suggestion)}</div>` : "");
  const src = (r.sources || [])[0];
  if (src && src.quoted) {
    const s = document.createElement("div");
    s.className = "risk-source muted small";
    s.textContent = `来源：${src.title || src.kind}（"${(src.quoted || "").slice(0, 60)}"）`;
    div.appendChild(s);
  }
  el.appendChild(div);
}

function escapeHtml(s) {
  const d = document.createElement("div");
  d.textContent = s || "";
  return d.innerHTML;
}

// ---------- 地图 ----------
let mapDayIndex = 0;           // 地图当前显示第几天（时间线上点日期标题可切换）

function renderMap(itinerary) {
  lastItinerary = itinerary;
  const el = $("#map");
  const days = itinerary.days || [];
  const day = days[Math.min(mapDayIndex, Math.max(0, days.length - 1))];
  const stops = (day?.stops || []).filter((s) => s.location);
  if (!stops.length) {
    el.innerHTML = '<div style="padding:16px;color:#8a8f99">这一天没有带坐标的地点。</div>';
    return;
  }
  if (!config.has_map) {
    el.innerHTML = svgRoute(stops);
    return;
  }
  if (!amapReady) {
    // 脚本还在加载：先给可见提示，onload 后会自动补画
    el.innerHTML = `<div style="padding:16px;color:#8a8f99">${amapFailed ? "地图加载失败" : "地图加载中……"}</div>`;
    if (amapFailed) el.innerHTML = svgRoute(stops);
    return;
  }
  mapDayIndex = days.indexOf(day);
  try {
    const pts = stops.map((s) => s.location.split(",").map(Number));
    if (!mapObj) mapObj = new AMap.Map("map", { zoom: 11, scrollWheel: false });   // 滚轮留给页面滚动
    mapObj.clearMap();
    pts.forEach((p, i) => {
      mapObj.add(new AMap.Marker({
        position: p,
        label: { content: `${i + 1}. ${stops[i].name}`, direction: "top" },
      }));
    });
    mapObj.add(new AMap.Polyline({ path: pts, strokeColor: "#1a73e8", strokeWeight: 4 }));
    mapObj.setFitView();
    const info = document.createElement("div");
    info.className = "map-day-info";
    info.textContent = `${day.date || ""} ${day.weekday || ""} · ${stops.length} 个地点`;
    el.appendChild(info);
  } catch (e) {
    el.innerHTML = svgRoute(stops);
  }
}

function svgRoute(stops) {
  const pts = stops.map((s) => s.location.split(",").map(Number));
  const lons = pts.map((p) => p[0]), lats = pts.map((p) => p[1]);
  const minLon = Math.min(...lons), maxLon = Math.max(...lons);
  const minLat = Math.min(...lats), maxLat = Math.max(...lats);
  const W = 330, H = 280, pad = 36;
  const sx = (lon) => pad + ((lon - minLon) / (maxLon - minLon || 1)) * (W - 2 * pad);
  const sy = (lat) => H - pad - ((lat - minLat) / (maxLat - minLat || 1)) * (H - 2 * pad);
  const dots = pts.map((p, i) =>
    `<circle cx="${sx(p[0])}" cy="${sy(p[1])}" r="6" fill="#1a73e8"/>` +
    `<text x="${sx(p[0]) + 9}" y="${sy(p[1]) + 4}" font-size="11">${i + 1}.${escapeHtml(stops[i].name.slice(0, 8))}</text>`);
  const line = pts.length > 1
    ? `<polyline points="${pts.map((p) => `${sx(p[0])},${sy(p[1])}`).join(" ")}" fill="none" stroke="#1a73e8" stroke-width="2"/>` : "";
  $("#map-fallback").classList.remove("hidden");
  return `<svg viewBox="0 0 ${W} ${H}"><rect width="${W}" height="${H}" fill="#eef2f6"/>${line}${dots.join("")}</svg>`;
}

init();
