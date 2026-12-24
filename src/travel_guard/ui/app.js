/* 前端逻辑：聊天（SSE）、行程时间线、地图、风险面板、版本切换、导出。 */
"use strict";

let tripId = null;
let config = { has_map: false };
let pendingImages = [];
let mapObj = null;
let sending = false;

const $ = (sel) => document.querySelector(sel);
/* div 上的点击交互统一补键盘可达：可聚焦、读屏报"按钮"、Enter/空格触发 */
function clickable(el, fn) {
  el.tabIndex = 0;
  el.setAttribute("role", "button");
  el.addEventListener("click", fn);
  el.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); fn(e); }
  });
}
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

// ---------- 会话（登录 / 注册 / 退出）与 API 包装 ----------
/* 所有业务请求走 api()：401（未登录/会话过期）时弹出登录卡片。
   auth 接口自身不走这层（登录失败要就地提示，不能弹回自己）。 */
async function api(url, opts) {
  const res = await fetch(url, opts);
  if (res.status === 401 && !url.includes("/auth/")) showLogin("登录已过期，请重新登录");
  return res;
}

let loginMode = "login";        // "login" | "register"

function showLogin(reason) {
  document.body.classList.add("auth");   // 整页登录视图，隐藏功能页
  const err = $("#login-error");
  err.textContent = reason || "";
  err.classList.toggle("hidden", !reason);
  setLoginMode(loginMode);
  $("#login-email").focus();
}

function setLoginMode(mode) {
  loginMode = mode;
  $("#login-tab-login").classList.toggle("active", mode === "login");
  $("#login-tab-register").classList.toggle("active", mode === "register");
  $("#login-tab-login").setAttribute("aria-selected", String(mode === "login"));
  $("#login-tab-register").setAttribute("aria-selected", String(mode === "register"));
  $("#login-ok").textContent = mode === "login" ? "登录" : "注册";
  $("#register-hint").classList.toggle("hidden", mode !== "register");
  $("#login-password").autocomplete = mode === "login" ? "current-password" : "new-password";
}

let submitting = false;
async function submitLogin(e) {
  e.preventDefault();            // 表单 submit：输入框里的 Enter 也走到这里
  if (submitting) return;
  const email = $("#login-email").value.trim();
  const password = $("#login-password").value;
  const err = $("#login-error");
  err.classList.add("hidden");
  if (!email || !password) {
    err.textContent = "请填邮箱和密码";
    err.classList.remove("hidden");
    return;
  }
  submitting = true;
  $("#login-ok").disabled = true;
  try {
    let res;
    try {
      res = await fetch(`/api/auth/${loginMode}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email, password }),
      });
    } catch (_) {
      throw new Error("网络不通，稍后再试");
    }
    if (!res.ok) {
      let msg = `失败（HTTP ${res.status}）`;
      try { msg = (await res.json()).detail || msg; } catch (_) { /* 非 JSON 保持默认 */ }
      if (typeof msg !== "string") msg = "邮箱或密码的格式不对";   // 422 的 detail 是数组
      throw new Error(msg);
    }
    const me = await res.json();
    document.body.classList.remove("auth");   // 回到功能页
    $("#user-email").textContent = me.display_name ? `${me.display_name}（${me.email}）` : me.email;
    $("#user-area").classList.remove("hidden");
    $("#login-password").value = "";
    await init();                 // 登录成功，拉起整个页面
  } catch (ex) {
    err.textContent = ex.message || "登录失败，请重试";
    err.classList.remove("hidden");
  } finally {
    submitting = false;
    $("#login-ok").disabled = false;
  }
}

function bindAuthEvents() {
  $("#login-form").addEventListener("submit", submitLogin);
  $("#login-tab-login").addEventListener("click", () => setLoginMode("login"));
  $("#login-tab-register").addEventListener("click", () => setLoginMode("register"));
  $("#logout-btn").addEventListener("click", async () => {
    try { await fetch("/api/auth/logout", { method: "POST" }); } catch (_) { /* 退出尽力而为 */ }
    localStorage.removeItem("trip_id");
    location.reload();          // 回到登录页
  });
}

async function startup() {
  bindAuthEvents();
  let res;
  try {
    res = await fetch("/api/auth/me");
  } catch (e) {
    res = { ok: false };
  }
  if (!res.ok) { showLogin(); return; }
  const me = await res.json();
  $("#user-email").textContent = me.display_name ? `${me.display_name}（${me.email}）` : me.email;
  $("#user-area").classList.remove("hidden");
  await init();
}

// ---------- 初始化与历史规划 ----------
async function init() {
  config = await api("/api/config").then((r) => r.json());
  $("#map-status").textContent = config.has_map ? "地图已启用" : "未配置地图 Key";
  if (config.has_map) loadMapLib();

  // 恢复最近用的行程；不在列表里就取最近创建的；一个都没有才新建
  const trips = await api("/api/trips").then((r) => r.json());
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
  const trips = await api("/api/trips").then((r) => r.json());
  const el = $("#trip-list");
  el.innerHTML = "";
  for (const t of trips) {
    const item = document.createElement("div");
    item.className = "trip-item" + (t.id === tripId ? " active" : "");
    const dates = t.start_date ? `${t.start_date}${t.end_date ? " ~ " + t.end_date.slice(5) : ""}` : "未定日期";
    item.innerHTML = `<div class="t-title">${escapeHtml(t.title)}</div>` +
      `<div class="t-meta t-dates">${dates}</div>`;
    const renameTrip = () => {
      openModal("重命名规划", "规划名称", t.title, async (title) => {
        if (!title) return;
        await api(`/api/trips/${t.id}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ title }),
        });
        await renderTripSidebar();
        await refreshTrip();
      });
    };
    // 日期编辑：有行程版本时走版本平移并对齐天数（星期/闭馆结论都重算）；
    // 还没有版本的只记行程起止日期。
    const editDates = () => {
      openModal("修改出行日期", "出发日期", t.start_date || "", async (d, d2) => {
        if (!d) return;
        let start = d, end = d2 || "";
        if (end && end < start) [start, end] = [end, start];   // 选反了自动对调
        if (t.current_version_id) {
          await api(`/api/versions/${t.current_version_id}/dates`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ start_date: start, end_date: end || undefined }),
          });
        } else {
          await api(`/api/trips/${t.id}`, {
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
    ren.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M17 3a2.85 2.83 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5Z"/></svg>';
    ren.title = "重命名";
    ren.onclick = (e) => { e.stopPropagation(); renameTrip(); };
    item.appendChild(ren);
    const dt = document.createElement("button");
    dt.className = "t-del";
    dt.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><rect width="18" height="18" x="3" y="4" rx="2"/><path d="M16 2v4"/><path d="M8 2v4"/><path d="M3 10h18"/></svg>';
    dt.title = "修改出行日期";
    dt.onclick = (e) => { e.stopPropagation(); editDates(); };
    item.appendChild(dt);
    const del = document.createElement("button");
    del.className = "t-del";
    del.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6"/><path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg>';
    del.title = "删除该规划";
    del.onclick = async (e) => {
      e.stopPropagation();
      if (!confirm(`删除「${t.title}」及其全部对话和版本？`)) return;
      await api(`/api/trips/${t.id}`, { method: "DELETE" });
      const trips = (await api("/api/trips").then((r) => r.json()))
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
    clickable(item, () => enterTrip(t.id));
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
  modalReturnFocus = document.activeElement;
  $("#modal").classList.remove("hidden");
  input.focus();
}
let modalReturnFocus = null;
function closeModal() {
  $("#modal").classList.add("hidden");
  modalCallback = null;
  const extra = $("#modal-extra");
  if (extra) extra.remove();
  if (modalReturnFocus?.focus) modalReturnFocus.focus();
  modalReturnFocus = null;
}

async function createTrip(greet, title) {
  const res = await api("/api/trips", {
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
  const msgs = await api(`/api/trips/${tripId}/messages`).then((r) => r.json()).catch(() => []);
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
  // 上一条是提问但还没有回复：流程要么仍在服务器端处理（完成会自动保存），
  // 要么当时连接被中断——两种情况都给出明确的恢复引导
  if ((msgs || []).length && msgs[msgs.length - 1].role === "user") {
    const hint = document.createElement("div");
    hint.className = "bubble bot";
    hint.textContent = "你上一条的回复还在生成中（或当时连接被中断）。服务器处理完成后会自动保存——"
      + "稍等片刻刷新页面即可看到结果；等不及也可以把刚才的问题重新发一次。";
    messagesEl.appendChild(hint);
  }
  if ((msgs || []).length) {
    messagesEl.scrollTop = messagesEl.scrollHeight;
  } else {
    const hint = document.createElement("div");
    hint.className = "empty-hint";
    hint.textContent = "把行程发给我，或直接问出发前要准备什么。";
    messagesEl.appendChild(hint);
  }
}

let amapReady = false;          // 地图脚本加载完成（之前没等 onload 就画图，地图对象还不存在）
let amapFailed = false;
let baiduReady = false;         // 百度 JS API GL 就绪标志
let baiduMapObj = null;
let lastItinerary = null;       // 地图脚本加载完之前收到的行程，加载后补画

// 存的是 GCJ-02，百度底图用 BD-09，显示前转换
function gcj02ToBd09(lng, lat) {
  const xpi = Math.PI * 3000.0 / 180.0;
  const x = lng + 0.0065, y = lat + 0.006;
  const z = Math.sqrt(x * x + y * y) + 0.00002 * Math.sin(xpi * x);
  const theta = Math.atan2(y, x) + 0.000003 * Math.cos(xpi * x);
  return [z * Math.cos(theta) + 0.000065, z * Math.sin(theta) + 0.000006];
}

function loadMapLib() {
  if (config.map_provider === "baidu") {
    $("#map-status").textContent = "地图加载中（百度）";
    // 百度加载器用 callback 参数做异步加载：库就绪后回调（不走不可靠的 document.write）
    window.__onBaiduMapReady = () => {
      baiduReady = true;
      $("#map-status").textContent = "地图已启用（百度）";
      if (lastItinerary) renderMap(lastItinerary);
    };
    const s = document.createElement("script");
    s.src = `https://api.map.baidu.com/api?type=webgl&v=1.0&ak=${config.map_key}&callback=__onBaiduMapReady`;
    s.onerror = () => {
      amapFailed = true;
      $("#map-status").textContent = "地图脚本加载失败（已退回路线示意图）";
      if (lastItinerary) renderMap(lastItinerary);
    };
    // 兜底：回调没触发但库其实已就绪时也完成初始化；20 秒仍未就绪则降级
    const wait = (n) => {
      if (baiduReady) return;
      // 加载器脚本一执行就会先放一个空 BMapGL 对象，不能只判存在；要等 Map 构造器真正可用
      if (window.BMapGL && typeof BMapGL.Map === "function") { window.__onBaiduMapReady(); return; }
      if (n < 40) { setTimeout(() => wait(n + 1), 500); return; }
      amapFailed = true;
      $("#map-status").textContent = "地图脚本加载失败（已退回路线示意图）";
      if (lastItinerary) renderMap(lastItinerary);
    };
    setTimeout(() => wait(0), 500);
    document.head.appendChild(s);
    return;
  }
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
  return '<div style="padding:16px;color:var(--muted)">地图加载失败，用示意模式展示。</div>';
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
  img.alt = "专属地图链接的二维码，手机高德 App 扫码打开";
  img.title = "手机高德 App 扫码打开";
  messagesEl.appendChild(img);
  messagesEl.scrollTop = messagesEl.scrollHeight;
}

fileInput.addEventListener("change", async () => {
  for (const file of fileInput.files) {
    // 网关对单个请求有 16 MiB 上限，超出前先在这里说清楚（平台不同上限可能不同）
    if (file.size > 15 * 1024 * 1024) {
      addBubble("bot", `「${file.name}」超过 15 MB，传不上来。请压缩、截图或换一张小一点的再发。`);
      continue;
    }
    const form = new FormData();
    form.append("file", file);
    const res = await api("/api/images", { method: "POST", body: form });
    if (res.ok) {
      const { image_id } = await res.json();
      pendingImages.push(image_id);
      const img = document.createElement("img");
      img.src = URL.createObjectURL(file);
      img.alt = "";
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
// 弹窗级键盘与焦点：Escape 关闭；输入框 Enter 提交；Tab 圈定在弹窗内；点遮罩关闭
$("#modal").addEventListener("keydown", (e) => {
  if (e.key === "Escape") { e.preventDefault(); closeModal(); return; }
  if (e.key === "Enter" && e.target.tagName === "INPUT") {
    e.preventDefault();
    $("#modal-ok").click();
    return;
  }
  if (e.key !== "Tab") return;
  const items = [...$("#modal").querySelectorAll("input, button")].filter((el) => el.offsetParent !== null);
  if (!items.length) return;
  const first = items[0], last = items[items.length - 1];
  if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
  else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
});
$("#modal").addEventListener("mousedown", (e) => {
  if (e.target.id === "modal") closeModal();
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
    const res = await api(`/api/trips/${tripId}/chat`, {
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
          setStatus(`${agentName(ev.agent)}工作中……`);
        } else if (ev.event === "agent_progress") {
          setStatus(`${agentName(ev.agent)}：${ev.message || ""}`);
        } else if (ev.event === "agent_end") {
          setStatus("");
        } else if (ev.event === "audit_progress") {
          // 核查/交通每查完一天就刷新：当天的风险标记立即亮起
          await refreshTrip();
        } else if (ev.event === "version") {
          // planner 每产出一个方案就推送一次：刷新行程栏页签与时间线
          statusEl.textContent = `新方案已就绪：${ev.label}${ev.state ? "（" + ev.state + "）" : ""}`;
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
    addBubble("bot", "连接中断了。你发的内容还在上面，检查网络后直接重新发送即可。");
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
  const res = await api(`/api/trips/${tripId}`);
  if (!res.ok) return;
  const data = await res.json();
  renderVersions(data);
  renderTimeline(data);
  renderRisks(data);
  renderTodos();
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
      await api(`/api/trips/${tripId}/versions/${v.id}/activate`, { method: "POST" });
      await refreshTrip();
    };
    el.appendChild(chip);
  }
}

const KIND_CN = { attraction: "景点", meal: "用餐", hotel: "住宿", station: "车站", airport: "机场", other: "" };
const WEEK_CN = "一二三四五六日";
const LEVEL_CN = { high: "高", medium: "中", low: "低" };
/* 核实状态全量映射：rule = 代码按已核实数据算出的确定结论（如闭馆）；未知状态中性兜底 */
const STATUS_CN = { verified: "已核实", unverified: "未核实", unavailable_now: "暂不可查", rule: "已核实（规则）" };
const RING_CN = { verified: "", rule: "", unverified: "（未核实）", unavailable_now: "（暂不可查）" };

const KIND_SHORT = {
  closed_day: "闭馆", outside_hours: "时段外", last_entry: "停止检票", booking_missing: "预约",
  transport_tight: "衔接紧", transfer_risk: "跨城", backtrack: "折返", over_packed: "过满",
  meal_missing: "缺用餐", weather: "天气", unverified: "未核实",
};
/* 跟着日期走的风险（不挂在具体景点上） */
const DAY_LEVEL_KINDS = new Set(["weather", "over_packed", "meal_missing", "backtrack", "transfer_risk"]);

function weatherIcon(w) {
  /* 天气线性图标（一套 14px/1.5 描边，跟随文字色），替代 emoji */
  const wrap = (inner) =>
    `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" style="color:var(--muted)">${inner}</svg>`;
  if (w.includes("雪")) return wrap('<path d="M12 2v20"/><path d="m4.93 4.93 14.14 14.14"/><path d="M2 12h20"/><path d="m19.07 4.93-14.14 14.14"/>');
  if (w.includes("雷")) return wrap('<path d="M6 16.3A2 2 0 0 1 4 14.3a4 4 0 0 1 .7-7.9A5.5 5.5 0 0 1 15.5 5.6 4.5 4.5 0 0 1 19.5 12h-1"/><path d="M13 12l-3 5h4l-3 5"/>');
  if (w.includes("雨")) return wrap('<path d="M4 14.899A2 2 0 0 1 2 12.9a4 4 0 0 1 .7-7.9A5.5 5.5 0 0 1 15.5 5.6 4.5 4.5 0 0 1 19.5 12H4"/><path d="M8 19v2"/><path d="M12 17v2"/><path d="M16 19v2"/>');
  if (w.includes("阴") || w.includes("多云")) return wrap('<path d="M17.5 19H9a7 7 0 1 1 6.71-9h1.79a4.5 4.5 0 1 1 0 9Z"/>');
  if (w.includes("晴")) return wrap('<circle cx="12" cy="12" r="4"/><path d="M12 2v2"/><path d="M12 20v2"/><path d="m4.93 4.93 1.41 1.41"/><path d="m17.66 17.66 1.41 1.41"/><path d="M2 12h2"/><path d="M20 12h2"/><path d="m6.34 17.66-1.41 1.41"/><path d="m19.07 4.93-1.41 1.41"/>');
  return wrap('<path d="M17.5 19H9a7 7 0 1 1 6.71-9h1.79a4.5 4.5 0 1 1 0 9Z"/>');
}

function riskBadge(r) {
  /* 风险小徽章：等级色点 + 类别文字，点击定位右栏风险详情（不悬停专有） */
  const color = { high: "var(--high)", medium: "var(--mid)", low: "var(--low)" }[r.level] || "var(--muted)";
  const st = (r.status || {}).state;
  const ring = RING_CN[st] ?? "（待确认）";
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "risk-badge";
  btn.style.color = color;
  btn.dataset.riskId = "";
  btn.innerHTML = `<i class="lv-dot" aria-hidden="true"></i>${KIND_SHORT[r.kind] || r.kind}${ring}`;
  btn.title = `${r.title}${r.detail ? "\n" + r.detail : ""}${r.suggestion ? "\n建议：" + r.suggestion : ""}`;
  btn.setAttribute("aria-label", `${KIND_SHORT[r.kind] || r.kind}${ring}：${r.title}，点击查看详情`);
  return btn;
}
/* 点时间线徽章 → 风险面板滚到对应条目并闪烁（事件委托，时间线重建不丢） */
document.addEventListener("click", (e) => {
  const badge = e.target.closest?.(".risk-badge");
  if (!badge || !badge.dataset.riskId) return;
  const card = document.querySelector(`[data-risk-id="${badge.dataset.riskId}"]`);
  if (!card) return;
  card.scrollIntoView({ block: "center", behavior: "smooth" });
  card.classList.remove("flash");
  requestAnimationFrame(() => card.classList.add("flash"));
});

function renderTimeline(data) {
  const timelineEl = $("#timeline");
  const cur = data.current;
  if (!cur || !cur.itinerary || !cur.itinerary.days.length) {
    timelineEl.innerHTML = '<p class="muted">发一份行程（文字或截图）开始体检。</p>';
    return;
  }
  const risks = (data.risks || []).map((r) => ({ ...r.risk, _db_id: r.id }));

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
  const titles = { high: "高风险", medium: "中风险", low: "低风险", unknown: "未核实 / 暂不可查" };
  const dotColor = { high: "var(--high)", medium: "var(--mid)", low: "var(--low)", unknown: "var(--muted)" };
  for (const key of [...order, "unknown"]) {
    const list = groups[key];
    if (!list.length) continue;
    const h = document.createElement("div");
    h.className = "risk-group-title";
    h.innerHTML = `<span class="lv-dot big" style="background:${dotColor[key]}"></span>${titles[key]}（${list.length}）`;
    el.appendChild(h);
    for (const r of list) renderRisk(el, r, key === "unknown" ? r.level || "low" : key);
  }
}

function renderRisk(el, r, level) {
  const div = document.createElement("div");
  div.className = `risk ${level}`;
  if (r.db_id) div.dataset.riskId = r.db_id;   // 时间线徽章点击定位到这里
  const st = (r.status || {}).state;
  const stTag = STATUS_CN[st] ? `<span class="badge">${STATUS_CN[st]}</span>` : "";
  // 分组标题已带等级，标题里不再重复完整长日期——只留 月.日
  const short = r.date ? r.date.slice(5) : "";
  const body = r.date && r.title.startsWith(r.date) ? r.title.slice(r.date.length).trim() : r.title;
  div.innerHTML =
    `<div class="risk-title">${stTag}${escapeHtml((short ? short + " " : "") + body)}</div>` +
    `<div class="risk-detail">${escapeHtml(r.detail || "")}</div>` +
    (r.suggestion ? `<div class="risk-suggestion">建议：${escapeHtml(r.suggestion)}</div>` : "");
  const src = (r.sources || [])[0];
  if (src && src.quoted) {
    const s = document.createElement("div");
    s.className = "risk-source muted small";
    s.textContent = `来源：${src.title || src.kind}（“${(src.quoted || "").slice(0, 60)}”）`;
    div.appendChild(s);
  }
  el.appendChild(div);
}

// ---------- 出发前待办（行程下方常驻面板，数据来自体检证据与风险） ----------
async function renderTodos() {
  const el = $("#todos");
  if (!tripId) { el.classList.add("hidden"); return; }
  const res = await api(`/api/trips/${tripId}/todos`).catch(() => null);
  if (!res || !res.ok) { el.classList.add("hidden"); return; }
  const { items } = await res.json();
  if (!items.length) { el.classList.add("hidden"); return; }
  el.classList.remove("hidden");
  el.innerHTML = "";
  const h = document.createElement("div");
  h.className = "todos-h";
  const doing = items.filter((x) => x.kind === "booking").length;
  const doneN = items.filter((x) => x.kind === "booking" && x.done).length;
  h.textContent = `出发前待办（${doneN}/${doing} 已办）`;
  el.appendChild(h);
  for (const it of items) {
    const row = document.createElement("div");
    row.className = "todo-item" + (it.done ? " done" : "");
    if (it.kind === "advisory") {
      row.innerHTML = `<span class="todo-note">${escapeHtml(it.name)}——${escapeHtml(it.channel)}</span>`;
      el.appendChild(row);
      continue;
    }
    const box = document.createElement("button");
    box.type = "button";
    box.className = "todo-check";
    box.setAttribute("aria-label", `${it.name} 已办`);
    box.title = it.done ? "点一下恢复为待办" : "办好了，点一下销项";
    box.innerHTML = it.done
      ? '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M20 6 9 17l-5-5"/></svg>'
      : "";
    box.onclick = async () => {
      box.disabled = true;
      await api(`/api/trips/${tripId}/todos/toggle`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ key: it.key, done: !it.done }),
      });
      await renderTodos();
    };
    const body = document.createElement("div");
    body.className = "todo-body";
    const when = it.date ? `${it.date.slice(5)} 用` : "";
    const ahead = it.advance ? `，建议提前 ${it.advance} 天` : "";
    body.innerHTML = `<b>${escapeHtml(it.name)}</b>${when ? `<span class="todo-when">${escapeHtml(when)}</span>` : ""}` +
      `<small>${escapeHtml(it.channel)}${escapeHtml(ahead)}${it.done ? "" : it.todo ? " · 待办理" : " · 请核对"}</small>`;
    row.appendChild(box);
    row.appendChild(body);
    el.appendChild(row);
  }
}

function escapeHtml(s) {
  const d = document.createElement("div");
  d.textContent = s || "";
  return d.innerHTML;
}

// ---------- 地图 ----------
let mapDayIndex = 0;           // 地图当前显示第几天（时间线上点日期标题可切换）
let mapBroken = false;         // 高德地图实例出过错：之后改用示意图

/* 地图上的提示一律做成覆盖层：高德地图创建后容器里是它的 DOM，
   用 innerHTML 替换容器会把地图一起清掉（再切回有地点的日期就是空白）。 */
function showMapMsg(text) {
  let m = $("#map-msg");
  if (!m) {
    m = document.createElement("div");
    m.id = "map-msg";
    $("#map").appendChild(m);
  }
  m.className = "map-msg";
  m.textContent = text;
}

function renderMap(itinerary) {
  lastItinerary = itinerary;
  const el = $("#map");
  // 信息条先清后加：体检中行程栏高频刷新，不清会一层层叠在地图上
  el.querySelectorAll(".map-day-info, #map-msg").forEach((n) => n.remove());
  const days = itinerary.days || [];
  const day = days[Math.min(mapDayIndex, Math.max(0, days.length - 1))];
  const stops = (day?.stops || []).filter((s) => s.location);
  if (!stops.length) {
    // 没有可画的地点：已建好的地图只清标记、保住地图本体
    if (mapObj) mapObj.clearMap();
    else el.replaceChildren();
    showMapMsg("这一天还没有带坐标的地点。");
    return;
  }
  const mapReady = config.map_provider === "baidu" ? baiduReady : amapReady;
  if (config.has_map && !mapReady) {
    // 脚本还在加载：先给可见提示，onload 后会自动补画
    el.replaceChildren();
    showMapMsg("地图加载中……");
    return;
  }
  if (!config.has_map || amapFailed || mapBroken) {
    el.innerHTML = svgRoute(stops);
    return;
  }
  mapDayIndex = days.indexOf(day);
  try {
    const pts = stops.map((s) => s.location.split(",").map(Number));
    if (config.map_provider === "baidu") {
      // 百度底图：坐标先转 BD-09，首次创建前清掉占位内容
      const bd = pts.map(([lng, lat]) => gcj02ToBd09(lng, lat));
      if (!baiduMapObj) {
        el.replaceChildren();
        baiduMapObj = new BMapGL.Map("map");
      }
      baiduMapObj.clearOverlays();
      pts.forEach((p, i) => {
        const pt = new BMapGL.Point(bd[i][0], bd[i][1]);
        const marker = new BMapGL.Marker(pt);
        const label = new BMapGL.Label(`${i + 1}. ${stops[i].name}`,
          { position: pt, offset: new BMapGL.Size(10, -16) });
        label.setStyle({ color: "#2b2620", borderColor: "#b85c1a", fontSize: "12px",
          backgroundColor: "rgba(255,253,249,.92)", padding: "2px 6px", borderRadius: "4px" });
        marker.setLabel(label);
        baiduMapObj.addOverlay(marker);
      });
      baiduMapObj.addOverlay(new BMapGL.Polyline(
        bd.map((p) => new BMapGL.Point(p[0], p[1])),
        { strokeColor: "#e07a2f", strokeWeight: 4 }));
      baiduMapObj.setViewport(bd.map((p) => new BMapGL.Point(p[0], p[1])));
    } else {
      // 首次创建地图前清掉占位内容（高德不会清空容器，占位文字会一直叠在地图上）
      if (!mapObj) {
        el.replaceChildren();
        mapObj = new AMap.Map("map", { zoom: 11, scrollWheel: false });   // 滚轮留给页面滚动
      }
      mapObj.clearMap();
      pts.forEach((p, i) => {
        mapObj.add(new AMap.Marker({
          position: p,
          label: { content: `${i + 1}. ${stops[i].name}`, direction: "top" },
        }));
      });
      // 高德 canvas 不认 CSS 变量：路线色字面量必须与 --accent 保持同值
      mapObj.add(new AMap.Polyline({ path: pts, strokeColor: "#e07a2f", strokeWeight: 4 }));
      mapObj.setFitView();
    }
    const info = document.createElement("div");
    info.className = "map-day-info";
    info.textContent = `${day.date || ""} ${day.weekday || ""} · ${stops.length} 个地点`;
    el.appendChild(info);
  } catch (e) {
    // 地图实例出过错就改用示意图，不在坏掉的实例上反复尝试
    if (config.map_provider === "baidu") { baiduMapObj = null; } else { mapObj = null; }
    mapBroken = true;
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
    `<circle cx="${sx(p[0])}" cy="${sy(p[1])}" r="6" fill="var(--accent)"/>` +
    `<text x="${sx(p[0]) + 9}" y="${sy(p[1]) + 4}" font-size="11">${i + 1}.${escapeHtml(stops[i].name.slice(0, 8))}</text>`);
  const line = pts.length > 1
    ? `<polyline points="${pts.map((p) => `${sx(p[0])},${sy(p[1])}`).join(" ")}" fill="none" stroke="var(--accent)" stroke-width="2"/>` : "";
  const fb = $("#map-fallback");
  // 按实际原因提示：有 Key 是脚本加载失败，没 Key 才是未配置
  fb.textContent = config.has_map
    ? "（地图脚本加载失败，用示意模式：按坐标画当天点位和顺序）"
    : "（未配置地图 Key，用示意模式：按坐标画当天点位和顺序）";
  fb.classList.remove("hidden");
  return `<svg viewBox="0 0 ${W} ${H}"><rect width="${W}" height="${H}" fill="#efe9dd"/>${line}${dots.join("")}</svg>`;
}

startup();