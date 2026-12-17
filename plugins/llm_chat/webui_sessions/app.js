"use strict";

const apiBase = "/api/llm-chat/sessions";
const labels = {
  active: "进行中", closed: "已关闭", sealed: "已封存", confirmed: "已确认送达",
  requested: "已发起", succeeded: "成功", failed: "失败", cancelled: "已取消",
  partial: "部分完成", rejected: "已拒绝", completed: "已完成", recorded: "已记录",
  running: "生成中", pending: "等待中", none: "无副作用", not_recorded: "本轮未记录",
  expired: "已过期",
  unknown: "未知", captured: "已捕获", redacted: "已脱敏", initial: "首次创建",
  complete: "完整捕获", overflow: "超出捕获上限",
  legacy_aggregate: "旧版尝试聚合（请求数未知）", mixed: "逐请求与旧版聚合混合",
  idle: "空闲超时", turn_limit: "轮次上限", runtime_change: "运行时变更",
  hard_reset: "硬重置", webui_new: "新会话", webui_rollover: "续接会话",
  webui_hard_reset: "硬重置", legacy_import: "历史导入", persona_change: "切换人格",
  user_input: "用户输入", assistant_output: "旧版回复摘要", assistant_tool_call: "工具调用",
  message_delivery: "确认送达消息", turn_timing: "用户输入接收时间",
  legacy_incomplete: "旧版记录（送达审计不完整）", not_delivered: "尚无确认送达",
  tool_result: "工具结果", model_attempt: "生成尝试（非单次请求）", model_request: "模型请求",
  model_response: "模型响应", context_snapshot: "上下文注入快照", context_selection: "上下文选择",
  persona_state: "人格与记忆快照", engagement: "回应意向",
  current_state: "当前状态", current_speaker: "当前发言人", relationship_style: "关系与回应方式",
  current_participant_ref: "当前发言人引用", self_reference_attached: "本轮角色参考图",
  persona_reference_configured: "\u89d2\u8272\u53c2\u8003\u56fe\u5df2\u914d\u7f6e",
  user_profile: "用户画像", relevant_memories: "相关记忆", agent_session: "会话交接与锚点",
  recent_impression: "近期印象", reply_intent: "回复意图", system: "完整系统指令",
  messages: "实际选中消息", persona: "人格快照", selection: "历史选择证据", budgets: "历史预算",
  estimated_tokens: "预估输入", full_session_tokens: "会话估算", max_input_tokens: "输入上限",
  output_reserve_tokens: "输出预留", rollover_ratio: "续接阈值", minimum_recent_turns: "最少近期轮次",
  inline_event_chars: "内联事件字数", included_count: "选中轮次", excluded_count: "排除轮次",
  relationship: "\u5173\u7cfb\u4e0e\u60c5\u7eea", relationship_evaluation: "\u5173\u7cfb\u8bc4\u4f30", response_decision: "历史回应判定",
  silent: "\u81ea\u4e3b\u6c89\u9ed8", declined: "\u5df2\u7ec8\u6b62 (declined)", superseded: "\u5df2\u88ab\u65b0\u8f6e\u6b21\u66ff\u4ee3",
  steer_received: "\u8865\u5145\u8f93\u5165\u5df2\u63a5\u6536", steer_applied: "\u8865\u5145\u8f93\u5165\u5df2\u5e94\u7528", steer_checkpoint: "\u8865\u5145\u8f93\u5165\u68c0\u67e5\u70b9",
  applied: "\u5df2\u5e94\u7528", received: "\u5df2\u63a5\u6536\uff0c\u7b49\u5f85\u5e94\u7528", unapplied: "\u672a\u5e94\u7528", refused: "\u672a\u63a5\u7eb3",
  blocked: "\u5bbf\u4e3b\u963b\u6b62", reserved: "\u5df2\u9884\u7559\u8054\u7cfb", not_proposed: "\u672a\u63d0\u8bae\u8054\u7cfb",
  archived_active: "归档时未完结",
};
const $ = (id) => document.getElementById(id);
const state = {
  scopes: [], scope: null, sessions: [], session: null, detail: null,
  navigation: 0, scopeLoad: 0, sessionLoad: 0,
  pollTimer: null, pollJob: null, action: null, actionBusy: false,
  newestFirst: true, sessionLoading: false,
  readerView: "conversation",
  scopeSearch: "", filters: {}, queryBusy: false, sessionQuery: 0,
  scopeCursor: "", scopeNext: null, scopePrevious: [],
  sessionCursor: "", sessionNext: null, sessionPrevious: [],
  sessionListFailed: false,
};
const sessionListFailures = new WeakSet();
const listSync = { revision: 0, observed: -1, readAt: 0 };

function node(tag, className = "", text = "") {
  const item = document.createElement(tag);
  if (className) item.className = className;
  item.textContent = String(text ?? "");
  return item;
}
function button(text, action, className = "") {
  const item = node("button", className, text);
  item.type = "button";
  if (text) item.dataset.focusKey = text;
  item.addEventListener("click", () => Promise.resolve().then(action).catch(showError));
  return item;
}
function text(value) {
  return typeof value === "string" ? value : JSON.stringify(value, null, 2) ?? "未记录";
}
function short(value, limit = 140) {
  const source = text(value).replace(/\s+/g, " ").trim();
  return source.length > limit ? `${source.slice(0, limit)}…` : source;
}
function label(value) { return labels[value] || value || "未知"; }
const purposeLabels = { chat: "\u666e\u901a\u804a\u5929", reminder: "\u63d0\u9192", companion: "历史主动联系", companion_reflection: "历史复盘" };
function purposeLabel(value) { return purposeLabels[value] || value || "\u7528\u9014\u672a\u8bb0\u5f55"; }
function date(value) {
  if (!value) return "时间未记录";
  const source = /(?:Z|[+-]\d\d:\d\d)$/i.test(value) ? value : `${value}Z`;
  const parsed = new Date(source);
  return Number.isNaN(parsed.getTime()) ? String(value) : parsed.toLocaleString();
}
function number(value) { return typeof value === "number" && Number.isFinite(value) ? value.toLocaleString() : "未知"; }
function duration(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) return "耗时未记录";
  return value < 1000 ? `${number(value)} ms` : `${(value / 1000).toFixed(value < 10000 ? 2 : 1)} s`;
}
function metric(title, value, explanation = "") {
  const item = node("div", "metric");
  item.append(node("span", "metric-label", title), node("strong", "metric-value", value));
  if (explanation) item.title = explanation;
  return item;
}
function status(message, error = false) {
  state.sessionListFailed = false;
  $("status").textContent = message;
  $("status").classList.toggle("error", error);
}
function showError(error) {
  if (error?.name === "AbortError") return;
  status(error instanceof Error ? error.message : "操作失败", true);
  state.sessionListFailed = sessionListFailures.has(error);
}
function renderSessionSearchState() {
  delete $("session-search-state").dataset.queryFailed;
  const names = { text: "正文", member: "成员", start: "从（UTC）", end: "至（UTC）" };
  const active = $("session-active-filters");
  active.replaceChildren();
  for (const [key, value] of Object.entries(state.filters)) {
    const remove = button(`${names[key]}：${value} ×`, () => { $(`session-search-${key}`).value = ""; return applySessionFilters(); }, "active-filter");
    remove.setAttribute("aria-label", `移除${names[key]}筛选：${value}`); active.append(remove);
  }
  const count = ["member", "start", "end"].filter((key) => state.filters[key]).length;
  $("session-filter-count").textContent = count ? `（${count}）` : "";
  $("session-search-state").textContent = Object.keys(state.filters).length ? "按同一条真实消息匹配；选择结果可定位消息。" : "";
}
const bridgeOrigin = new URL(document.URL).origin;
const inFrame = window.parent !== window;
const bridgeRequests = new Map();
const bridgeFlights = new Map();
const maxBridgeReads = 16;
function finishBridgeFlight(id) {
  const timer = bridgeFlights.get(id);
  if (timer !== undefined) { clearTimeout(timer); bridgeFlights.delete(id); }
}
let bridgeReady = !inFrame;
let pageActive = true;
let pageController = new AbortController();
let navigationController = new AbortController();
let readerController = new AbortController();
let readerFeed = null;
let evidenceController = null;

function abortError() { return new DOMException("读取已停止", "AbortError"); }
function apiUrl(path) {
  if (typeof path !== "string" || !path.startsWith("/")) throw new Error("无效会话请求路径");
  const url = new URL(`${apiBase}${path}`, bridgeOrigin);
  if (url.origin !== bridgeOrigin || !url.pathname.startsWith(`${apiBase}/`) || url.hash) throw new Error("无效会话请求路径");
  return url.pathname + url.search;
}
window.addEventListener("message", (event) => {
  if (!inFrame || event.source !== window.parent || event.origin !== bridgeOrigin) return;
  const message = event.data;
  if (!message || typeof message !== "object") return;
  if (message.type === "webui.ready") {
    bridgeReady = true;
    for (const pending of bridgeRequests.values()) pending.send();
    startLiveUpdates();
    return;
  }
  if (message.id === liveUpdates.id && Object.hasOwn(message, "ok")) {
    if (message.ok !== true) liveClosed();
    else if (message.data?.type === "open") liveOpened();
    else if (message.data?.type === "message") liveMessage(message.data.data);
    else if (message.data?.type === "close") liveClosed(message.data.code);
    return;
  }
  if (Object.hasOwn(message, "error") || Object.hasOwn(message, "result")) finishBridgeFlight(message.id);
  const pending = bridgeRequests.get(message.id);
  if (!pending || !pending.sent) return;
  if (Object.hasOwn(message, "error")) pending.finish(new Error(String(message.error)));
  else if (Object.hasOwn(message, "result")) pending.finish(null, message.result);
});
function bridgeApi(url, options, signal) {
  if (signal.aborted || !pageActive) return Promise.reject(abortError());
  if (bridgeRequests.size >= 64) return Promise.reject(new Error("读取请求过多，请稍后重试。"));
  const id = crypto.randomUUID();
  const timeout = options.method === "GET" ? (options.responseType === "blob" ? 90000 : 30000) : 320000;
  return new Promise((resolve, reject) => {
    const onAbort = () => pending.finish(abortError());
    const pending = {
      sent: false,
      finish(error, result) {
        if (!bridgeRequests.delete(id)) return;
        clearTimeout(timer);
        signal.removeEventListener("abort", onAbort);
        if (error) reject(error); else resolve(result);
      },
      send() {
        if (pending.sent || !bridgeReady || !bridgeRequests.has(id)) return;
        if (signal.aborted || !pageActive) return pending.finish(abortError());
        if (options.method === "GET" && bridgeFlights.size >= maxBridgeReads) return pending.finish(new Error("后台读取仍在结束，请稍后重试。"));
        pending.sent = true;
        try {
          if (options.method === "GET") bridgeFlights.set(id, setTimeout(() => finishBridgeFlight(id), timeout + 10000));
          window.parent.postMessage({ id, method: "api", payload: {
            url, method: options.method, timeout,
            headers: { "Content-Type": "application/json", ...(options.headers || {}) },
            ...(options.body != null ? { data: JSON.parse(options.body) } : {}),
            ...(options.responseType === "blob" ? { responseType: "blob" } : {}),
          } }, bridgeOrigin);
        } catch (error) { finishBridgeFlight(id); pending.finish(error); }
      },
    };
    const timer = setTimeout(() => pending.finish(new Error(options.method === "GET"
      ? "WebUI 读取超时，请刷新后重试。"
      : "WebUI 操作等待超时；操作可能已执行，请刷新检查结果，不要重复提交。")), timeout + 10000);
    bridgeRequests.set(id, pending);
    signal.addEventListener("abort", onAbort, { once: true });
    pending.send();
  });
}
async function request(path, options = {}) {
  const url = apiUrl(path);
  const method = (options.method || "GET").toUpperCase();
  if (!["GET", "PUT", "POST", "DELETE"].includes(method)) throw new Error("不支持的会话请求方法");
  const signal = AbortSignal.any([
    pageController.signal, ...(method === "GET" ? [navigationController.signal] : []),
    ...(options.signal ? [options.signal] : []),
  ]);
  if (!pageActive || signal.aborted) throw abortError();
  let data;
  if (inFrame) data = await bridgeApi(url, { ...options, method }, signal);
  else {
    const response = await fetch(url, {
      credentials: "same-origin", cache: "no-store", ...options, method, signal,
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    });
    if (options.responseType === "blob" && response.ok) data = await response.blob();
    else {
      data = await response.json().catch(() => ({ success: false, message: "服务器响应无法解析" }));
      if (!response.ok) throw new Error(data.message || `请求失败（${response.status}）`);
    }
  }
  if (signal.aborted || !pageActive) throw abortError();
  if (options.responseType === "blob") {
    if (!(data instanceof Blob)) throw new Error("服务器未返回图片附件");
  } else if (!data || typeof data !== "object" || data.success === false) {
    throw new Error(data?.message || "服务器响应无法解析");
  }
  return data;
}
async function requestSessions(scope, query) {
  try {
    return await request(`/scopes/${encodeURIComponent(scope.scope_ref)}/sessions?${query}`);
  } catch (error) {
    if (error && typeof error === "object") sessionListFailures.add(error);
    throw error;
  }
}
function clearEvidence() {
  evidenceController?.abort(); evidenceController = null;
  const dialog = $("native-dialog");
  if (dialog.dataset.turnRef) activity.pin(dialog.dataset.turnRef, false);
  delete dialog.dataset.turnRef;
  $("native-body").replaceChildren();
}
function cancelReader() {
  readerController.abort(); readerController = new AbortController();
  readerFeed = null;
  activity.cancel();
  clearEvidence();
  if ($("native-dialog").open) $("native-dialog").close();
  disposeAttachments();
}
function beginNavigation() {
  ++state.navigation;
  state.pollJob = null;
  navigationController.abort();
  navigationController = new AbortController();
  cancelReader();
  reviewArchive.cancel();
  scopeSettings.cancel();
  if ($("session-dialog").open) $("session-dialog").close();
  return state.navigation;
}
function badge(value) {
  const item = node("span", "badge", label(value));
  if (["failed", "cancelled", "rejected"].includes(value)) item.classList.add("badge-danger");
  if (["pending", "running", "partial", "requested"].includes(value)) item.classList.add("badge-pending");
  if (["confirmed", "succeeded", "completed"].includes(value)) item.classList.add("badge-success");
  return item;
}
function disclosure(title, note = "", className = "") {
  const item = node("details", `section disclosure ${className}`.trim());
  item.dataset.detailKey = title;
  const summary = node("summary", "disclosure-summary");
  const heading = node("span", "disclosure-heading");
  heading.append(node("strong", "disclosure-title", title));
  if (note) heading.append(node("span", "disclosure-note", note));
  summary.append(heading);
  const content = node("div", "disclosure-content");
  item.append(summary, content);
  return { item, summary, content };
}
function lazyBody(item, render) {
  let rendered = false;
  item._sessionExpand = () => {
    if (!item.open || rendered) return;
    rendered = true; render();
  };
  item.addEventListener("toggle", item._sessionExpand);
}
function rawDetails(title, value) {
  const item = node("details", "raw-details");
  item.append(node("summary", "", title));
  lazyBody(item, () => item.append(node("pre", "code", text(value))));
  return item;
}
function empty(target, message) { target.replaceChildren(node("p", "empty", message)); }
function personaName(persona) { return persona?.name || "人格未记录"; }
function eventByRef(ref, bundle) { return bundle.events.find((event) => event.event_ref === ref); }
function eventPreview(event) { return typeof event?.preview === "string" ? event.preview : event?.preview?.text; }

async function selectEvidenceTurn(evidence) {
  if (!evidence?.turn_ref) return;
  const signal = readerController.signal;
  for (const id of ["session-dialog", "native-dialog"]) if ($(id).open) $(id).close();
  activity.setActive(true);
  if (await activity.reveal(evidence.turn_ref)) return;
  if (signal.aborted) return;
  await openNativeEvidence(evidence.turn_ref);
}

async function loadScopes(cursor = state.scopeCursor, direction = "refresh") {
  const generation = ++state.scopeLoad;
  status("正在同步…");
  const query = new URLSearchParams({ limit: "40", ...(state.scopeSearch ? { search: state.scopeSearch } : {}), ...(cursor ? { cursor } : {}) });
  const result = await request(`/scopes?${query}`);
  if (generation !== state.scopeLoad) return;
  if (direction === "next") state.scopePrevious.push(state.scopeCursor);
  else if (direction === "previous") state.scopePrevious.pop();
  else if (direction === "reset") state.scopePrevious = [];
  state.scopeCursor = cursor || ""; state.scopeNext = result.next_cursor || null;
  const oldScope = state.scope?.scope_ref;
  const previousView = $("sessions-workspace").dataset.view;
  state.scopes = result.items || [];
  $("scope-select").replaceChildren();
  for (const scope of state.scopes) {
    const option = node("option", "", scope.channel_name || scope.display_name || scope.channel_id || "未命名频道");
    option.value = scope.scope_ref; $("scope-select").append(option);
  }
  state.scope = state.scopes.find((scope) => scope.scope_ref === oldScope) || state.scopes[0] || null;
  if (oldScope !== state.scope?.scope_ref) {
    stopLiveUpdates();
    state.sessions = []; state.session = null;
    state.sessionCursor = ""; state.sessionNext = null; state.sessionPrevious = [];
    await selectSession(null);
    if (generation !== state.scopeLoad) return;
  }
  $("scope-select").value = state.scope?.scope_ref || "";
  renderScope(); renderNavigationControls();
  if (!await loadSessions(state.session?.session_ref) || generation !== state.scopeLoad) return;
  if (oldScope === state.scope?.scope_ref && previousView === "list") $("sessions-workspace").dataset.view = "list";
  if (generation === state.scopeLoad) status(state.scopes.length ? "已同步" : "暂无聊天范围");
}
function renderNavigationControls() {
  $("scope-previous").disabled = !state.scopePrevious.length;
  $("scope-next").disabled = !state.scopeNext;
  $("session-previous").disabled = !state.sessionPrevious.length || state.queryBusy;
  $("session-next").disabled = !state.sessionNext || state.queryBusy;
  $("session-page").textContent = `第 ${state.sessionPrevious.length + 1} 页`;
}
function renderScope() {
  const scope = state.scope;
  $("scope-picker-label").textContent = scope?.channel_name || scope?.display_name || scope?.channel_id || "选择频道";
  $("scope-search-state").textContent = state.scopes.length ? `${state.scopes.length} 个频道${state.scopeNext ? " · 还有更多" : ""}` : "没有匹配频道";
  $("scope-meta").replaceChildren();
  const channel = scope?.channel_name || scope?.display_name || scope?.channel_id;
  $("session-title").textContent = channel ? `频道设置 · ${channel}` : "频道设置";
  if (scope) {
    $("scope-meta").append(node("p", "", `${scope.platform || ""}${scope.persona ? ` · 当前 ${personaName(scope.persona)}` : ""}`));
    $("scope-meta").append(rawDetails("范围标识", { channel_id: scope.channel_id, scope_ref: scope.scope_ref }));
  }
  renderScopeActions();
}
function renderScopeActions() {
  const scope = state.scope;
  const active = Boolean(scope) && state.session?.status === "active" && (state.session?.purpose || "chat") === "chat";
  $("new-session-button").disabled = !active || state.actionBusy;
  $("rollover-button").disabled = !active || state.actionBusy;
  $("hard-reset-button").disabled = !scope || state.actionBusy;
}
async function openSearchMatch(session) {
  const match = session.match;
  if (!match) return;
  if ($("native-dialog").open) { clearEvidence(); $("native-dialog").close(); }
  if (activity.locateMatch(match)) return;
  if (match.turn_ref && !match.message_ref) return openNativeEvidence(match.turn_ref, match.event_ref);
  if (!match.message_ref) return;
  evidenceController?.abort();
  const controller = new AbortController(); evidenceController = controller;
  $("native-title").textContent = "匹配消息 · 当前会话历史记录";
  $("native-body").replaceChildren(node("p", "muted", "正在读取匹配消息…"));
  $("native-dialog").showModal();
  try {
    const result = await request(`/sessions/${encodeURIComponent(session.session_ref)}/messages/${encodeURIComponent(match.message_ref)}`, { signal: controller.signal });
    if (controller.signal.aborted || state.session?.session_ref !== session.session_ref) return;
    const message = result.item.message;
    $("native-body").replaceChildren(node("p", "muted", `${message.speaker?.name || match.speaker || "发言人未记录"} · ${date(match.created_at)}`), SessionContent.message({
      ...message, speaker: message.speaker?.name, content: message.content_available === false ? "[正文未留存]" : message.content,
    }, { renderImages(body, saved) { return appendActivityImages(body, saved, result.item.scope_ref, match.message_ref); } }));
  } catch (error) {
    if (!controller.signal.aborted && error?.name !== "AbortError") $("native-body").replaceChildren(node("p", "error", error.message));
  }
}
async function openNativeEvidence(turnRef, matchEventRef = "") {
  evidenceController?.abort();
  const previous = $("native-dialog").dataset.turnRef;
  if (previous) activity.pin(previous, false);
  $("native-dialog").dataset.turnRef = turnRef; activity.pin(turnRef, true);
  const controller = new AbortController();
  evidenceController = controller;
  $("native-title").textContent = "轮次详情";
  $("native-body").replaceChildren(node("p", "muted", "\u6b63\u5728\u8bfb\u53d6\u2026"));
  if (!$("native-dialog").open) $("native-dialog").showModal();
  try {
    const bundle = await activity.bundle(turnRef, controller.signal, true);
    if (controller.signal.aborted) return;
    const { turn, relationship_style: style } = bundle.inspection;
    const flow = renderNativeFlow(bundle, { includeReview: false, matchEventRef });
    $("native-body").replaceChildren(flow);
    if (style?.length && turn.user_name) {
      const context = node("dl", "turn-member-context");
      const wording = style.map(({ label, value }) => `${label}：${value}`).join(" · ");
      context.append(node("dt", "", `对 ${turn.user_name} 的回应风格`), node("dd", "", wording));
      $("native-body").prepend(context);
    }
    if (matchEventRef) {
      const match = [...$("native-body").querySelectorAll("[data-record-key]")].find((item) => item.dataset.eventRef === matchEventRef);
      for (let parent = match?.parentElement; parent && parent !== $("native-body"); parent = parent.parentElement) {
        if (parent.tagName === "DETAILS") parent.open = true;
      }
      if (match) { match.tabIndex = -1; match.scrollIntoView({ block: "center" }); match.focus({ preventScroll: true }); }
    }
  } catch (error) {
    if (!controller.signal.aborted && evidenceController === controller && error?.name !== "AbortError") $("native-body").replaceChildren(node("p", "error", error.message), button("重试", () => openNativeEvidence(turnRef, matchEventRef)));
  }
}
function sessionQuery(cursor) {
  return new URLSearchParams({ limit: "40", purpose: "chat", ...state.filters, ...(cursor ? { cursor } : {}) });
}
function acceptSessionList(result, revision) {
  listSync.observed = revision; listSync.readAt = Date.now();
  const items = (result.items || []).filter((item) => (item.purpose || "chat") === "chat" && !item.reminder_task_ref);
  if (JSON.stringify(state.sessions) !== JSON.stringify(items)) {
    state.sessions = items;
    const selected = items.find((item) => item.session_ref === state.session?.session_ref);
    if (selected) state.session = selected;
    else if (state.session?.match) state.session = { ...state.session, match: null };
    renderSessions(); renderTurns(); renderScopeActions();
  }
  state.sessionNext = result.next_cursor || null;
  if ($("session-search-state").dataset.queryFailed) renderSessionSearchState();
  if (state.sessionListFailed) status("已同步");
  renderNavigationControls();
}

async function loadSessions(preferredRef = "", cursor = state.sessionCursor, direction = "refresh") {
  stopPolling();
  const generation = ++state.sessionLoad;
  const queryGeneration = ++state.sessionQuery;
  const scope = state.scope;
  const revision = listSync.revision;
  state.queryBusy = true; renderNavigationControls();
  try {
    const result = scope ? await requestSessions(scope, sessionQuery(cursor)) : { items: [] };
    if (generation !== state.sessionLoad || scope !== state.scope) return false;
    if (direction === "next") state.sessionPrevious.push(state.sessionCursor);
    else if (direction === "previous") state.sessionPrevious.pop();
    else if (direction === "reset") state.sessionPrevious = [];
    state.sessionCursor = cursor || "";
    acceptSessionList(result, revision);
    renderSessionSearchState();
    const selected = state.sessions.find((item) => item.session_ref === preferredRef);
    if (!selected) {
      if (state.session) await selectSession(null);
      return true;
    }
    if (selected.session_ref === state.session?.session_ref) return true;
    return await selectSession(selected);
  } catch (error) {
    if (generation !== state.sessionLoad || scope !== state.scope) return false;
    listSync.observed = -1;
    throw error;
  } finally {
    if (queryGeneration === state.sessionQuery && scope === state.scope) { state.queryBusy = false; renderNavigationControls(); startPolling(); }
  }
}
function renderSessions() { $("session-count").textContent = `(${state.sessions.length})`; }
async function selectSession(session, locate = false) {
  if (session && session.session_ref === state.session?.session_ref) {
    const wasList = $("sessions-workspace").dataset.view === "list";
    $("sessions-workspace").dataset.view = "detail";
    activity.setActive(true); startPolling();
    const signal = readerController.signal;
    await (readerFeed || (wasList ? activity.refresh() : null));
    if (signal.aborted) return false;
    if (locate && state.session?.match) await openSearchMatch(state.session);
    return true;
  }
  stopPolling();
  ++state.sessionLoad;
  const generation = beginNavigation();
  state.session = session;
  state.readerView = "conversation";
  state.detail = null;
  state.sessionLoading = Boolean(session);
  $("sessions-workspace").dataset.view = session ? "detail" : "list";
  renderSessions(); renderScope(); renderSession(); renderTurns(); renderWorkspace();
  const signal = readerController.signal;
  const feed = openReader();
  if (!session) { await feed; return true; }
  startPolling();
  try {
    await feed;
    if (generation !== state.navigation || signal.aborted) return false;
    renderSession(); renderWorkspace();
    if (locate && state.session?.match) await openSearchMatch(state.session);
    return true;
  } finally {
    if (generation === state.navigation) { state.sessionLoading = false; renderTurns(); startPolling(); }
  }
}
function openReader() {
  const feed = activity.open($("io-view"), state.session, state.readerView);
  readerFeed = feed;
  const settled = () => { if (readerFeed === feed) readerFeed = null; };
  feed.then(settled, settled);
  return feed;
}
function renderSession() {
  const container = $("session-detail");
  container.replaceChildren();
  $("session-details-button").disabled = !state.scope;
  if (!$("session-dialog").open) return;
  if (!state.detail) {
    if (state.sessionLoading) empty(container, "\u6b63\u5728\u8bfb\u53d6\u4f1a\u8bdd\u2026");
    return;
  }
  const detail = state.detail;
  container.append(node("h3", "", `\u9009\u4e2d\u4f1a\u8bdd #${detail.sequence} \xb7 ${purposeLabel(detail.purpose || "chat")} \xb7 ${personaName(detail.persona)}`));
  const overview = node("div", "session-summary");
  overview.append(metric("\u72b6\u6001", label(detail.status)), metric("\u8f6e\u6b21", number(detail.turn_count)), metric("\u521b\u5efa\u65f6\u95f4", date(detail.created_at)));
  container.append(overview);
  const usage = node("section", "section");
  usage.append(SessionCharts.usage(detail.usage));
  container.append(usage);
}
function renderTurns() {
  $("turn-order-button").textContent = state.newestFirst ? "\u6700\u65b0\u5728\u4e0a" : "\u6700\u65e9\u5728\u4e0a";
  $("turn-order-button").setAttribute("aria-pressed", String(state.newestFirst));
  sessionTree.render($("turn-list"), { scope: state.scope, sessions: state.sessions, session: state.session, newestFirst: state.newestFirst });
  renderNavigationControls();
}
function messageTimelineCoverage(turn) {
  const directions = turn?.message_directions_in_timeline;
  const refs = turn?.message_event_refs;
  return {
    incoming: directions?.incoming === true,
    outgoing: directions?.outgoing === true,
    incomingRefs: Array.isArray(refs?.incoming) ? refs.incoming : undefined,
    outgoingRefs: Array.isArray(refs?.outgoing) ? refs.outgoing : undefined,
  };
}
async function fetchTurn(turnRef, options = {}) {
  const result = await request(`/turns/${encodeURIComponent(turnRef)}/bundle?view=reading`, options);
  return { inspection: result.inspection, events: result.events || [], revision: result.revision, view: "reading" };
}
function renderWorkspace() {
  $("turn-header").replaceChildren(node("h2", "", state.session ? `会话 #${state.session.sequence}` : "请选择一个会话"));
  const diagnostic = state.readerView === "activity";
  const toggle = $("reader-view-button");
  toggle.disabled = !state.session;
  toggle.textContent = diagnostic ? "返回聊天记录" : "完整动态";
  $("io-view").setAttribute("aria-label", diagnostic ? "完整动态与调用详情" : "聊天记录");
  $("collapse-details-button").hidden = !diagnostic;
  $("collapse-details-button").disabled = !state.session;
}
async function readCallPayload(ref, path, signal, visible) {
  let next = 0, total = null, digest = "", revision = null, source = "", loaded = 0;
  const maximum = 128000;
  while (next !== null && loaded < maximum) {
    if (signal.aborted || visible?.() === false) throw abortError();
    const offset = next;
    const query = new URLSearchParams({ path, offset: String(offset), limit: String(Math.min(16000, maximum - loaded)), ...(digest ? { digest } : {}) });
    const { item } = await request(`/events/${encodeURIComponent(ref)}/payload?${query}`, { signal });
    if (signal.aborted || visible?.() === false) throw abortError();
    if (!["json", "text"].includes(item.format) || item.stored === true) throw new Error("服务器未返回可读内容。");
    if (item.offset !== offset || !Number.isInteger(item.total_chars) || item.total_chars < offset || (item.next_offset !== null && (!Number.isInteger(item.next_offset) || item.next_offset <= offset || item.next_offset > item.total_chars))) throw new Error("内容分页位置异常，已停止读取。");
    if (typeof item.digest !== "string" || !item.digest || (digest && (digest !== item.digest || revision !== item.revision || total !== item.total_chars))) throw new Error("内容已更新，请重新读取；未混合不同版本。");
    if (item.format === "json" && (offset !== 0 || item.next_offset !== null)) throw new Error("内容分页格式异常。");
    const chunk = item.format === "json" ? JSON.stringify(item.data) : item.data;
    if (typeof chunk !== "string") throw new Error("服务器未返回可读内容。");
    const chunkChars = Array.from(chunk).length;
    if (chunkChars > maximum - loaded || (item.format === "text" && (item.next_offset ?? item.total_chars) !== offset + chunkChars)) throw new Error("内容超出本次读取范围，已停止读取。");
    digest = item.digest; revision = item.revision; total = item.total_chars;
    source += chunk; loaded += chunkChars; next = item.next_offset;
  }
  return { source, truncated: next !== null };
}
function callPanel(title, preview, ref, { path = "", mode = "result", bundle, emptyMessage = "本轮未记录对应内容。", signal: parentSignal, loadPayload } = {}) {
  const panel = node("div", "call-panel");
  panel.dataset.detailKey = `call:${title}`;
  const event = ref && bundle && eventByRef(ref, bundle);
  panel.dataset.readVersion = JSON.stringify([ref, path, preview, mode, emptyMessage, event?.status, event?.duration_ms]);
  panel.append(node("h4", "call-panel-heading", title));
  const body = node("div", "call-panel-body");
  const display = preview?.kind === "messages" ? preview.items : preview?.kind === "value" ? preview.value : preview;
  const hasPreview = display != null && display !== "";
  body.append(hasPreview ? SessionContent.invocation(display, mode) : node("p", "muted", ref ? "正在读取…" : emptyMessage));
  panel.append(body);
  if (!ref || (hasPreview && !preview?.truncated)) return panel;
  const progress = node("p", "muted"); progress.setAttribute("role", "status");
  const error = node("p", "error"); error.setAttribute("role", "alert");
  const retry = button("重试读取", () => load(), "quiet-button"); retry.hidden = true;
  panel.append(progress, error, retry);
  let loaded = false, controller = null;
  async function load() {
    const owner = panel.closest("details");
    if (loaded || (controller && !controller.signal.aborted) || parentSignal?.aborted || !panel.isConnected || (owner && !owner.open)) return;
    error.textContent = ""; retry.hidden = true; progress.textContent = "正在读取…";
    const job = new AbortController(); controller = job;
    const signal = AbortSignal.any([job.signal, readerController.signal, ...(parentSignal ? [parentSignal] : [])]);
    const visible = () => controller === job && !signal.aborted && panel.isConnected && (!owner || owner.open);
    try {
      const read = (signal) => readCallPayload(ref, path, signal, loadPayload ? null : visible);
      const { source, truncated } = await (loadPayload ? loadPayload(ref, path, read, signal) : read(signal));
      if (!visible()) return;
      body.replaceChildren(source ? SessionContent.invocation(source, mode) : node("p", "muted", emptyMessage));
      progress.textContent = truncated ? "内容超过本次阅读上限，仅展示已读取部分。" : "";
      loaded = true;
    } catch (failure) {
      if (!visible() || failure?.name === "AbortError") return;
      progress.textContent = "";
      error.textContent = failure instanceof Error ? failure.message : "读取失败，可重试。";
      retry.hidden = false;
    } finally { if (controller === job) controller = null; }
  }
  queueMicrotask(() => {
    if (!panel.isConnected) return;
    if (!parentSignal) panel.closest("details")?.addEventListener("toggle", (event) => { if (!event.currentTarget.open) controller?.abort(); else load(); });
    load();
  });
  return panel;
}
function traceIcon(kind) {
  const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  icon.setAttribute("viewBox", "0 0 24 24");
  icon.setAttribute("class", "trace-icon");
  icon.setAttribute("aria-hidden", "true");
  icon.setAttribute("fill", "none");
  icon.setAttribute("stroke", "currentColor");
  icon.setAttribute("stroke-width", "1.6");
  icon.setAttribute("stroke-linecap", "round");
  icon.setAttribute("stroke-linejoin", "round");
  const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
  path.setAttribute("d", {
    model: "M12 3v4M5 7h14v13H5zM2 11v5M22 11v5M9 12v2M15 12v2M9 17h6",
    tool: "M15 3a6 6 0 0 0-5 8L3 18a2 2 0 0 0 3 3l7-7a6 6 0 0 0 8-6l-4 3-4-4 3-4z",
    context: "M3 4h14v11H8l-5 4zM20 8h2v14l-5-4h-6",
  }[kind]);
  icon.append(path);
  return icon;
}
function modelReadingOutput(call, deliveries) {
  const display = call.output_display ?? call.output_preview;
  let value = display?.kind === "messages" ? display.items : display?.kind === "value" ? display.value : display;
  if (typeof value === "string") { try { value = JSON.parse(value); } catch { /* Plain model text is already readable. */ } }
  const sent = new Set(deliveries);
  let matched = false;
  const visible = (content) => {
    if (content === "[END_OF_RESPONSE]") return "";
    if (call.output_kind !== "error" && !display?.truncated && typeof content === "string" && sent.has(content)) { matched = true; return ""; }
    return content;
  };
  const messages = Array.isArray(value) && value.every((message) => typeof message?.role === "string") ? value : Array.isArray(value?.messages) ? value.messages : value?.role ? [value] : null;
  if (messages) value = messages.flatMap((message) => {
    const content = visible(message?.content);
    return content ? [{ role: message.role || "assistant", content }] : [];
  });
  else if (typeof value === "string") value = visible(value);
  else if (value && typeof value === "object" && (Object.hasOwn(value, "content") || value.tool_calls)) value = visible(value.content || "");
  return { value, matched, truncated: Boolean(display?.truncated), empty: value == null || value === "" || (Array.isArray(value) && !value.length) };
}
function renderModelCall(content, call, output, { kind = "model", showInput = call.input_deferred === false, signal, loadPayload, reading = false } = {}) {
  if (kind === "model" && showInput && call.input_display?.kind === "messages" && call.input_display.items?.length) {
    const messages = call.input_display.items.filter((message) => message?.role === "user");
    if (messages.length) content.append(callPanel("本轮输入", { ...call.input_display, items: messages }, null, { mode: "model" }));
  }
  const deferredRef = loadPayload && call.output_deferred && ["content", "error", "refusal"].includes(call.output_path) ? call.response_event_ref : null;
  if (reading && output.empty && !deferredRef) return;
  if (!output.empty || deferredRef) {
    const response = callPanel("输出", { kind: "value", value: output.value, truncated: Boolean(deferredRef) }, deferredRef, {
      path: call.output_path, mode: call.output_kind === "error" ? "result" : "model", signal, loadPayload,
    });
    if (call.output_kind === "error") response.classList.add("error");
    content.append(response);
  } else if (output.matched) {
    content.append(node("p", "muted", "回复见已发送消息"));
  } else if (call.output_kind === "tool_calls") {
    content.append(node("p", "muted", "模型返回了工具调用。"));
  } else {
    const message = kind === "model_attempt" ? "旧版尝试聚合未留存输出。"
      : ["running", "requested", "pending"].includes(call.status) ? "模型尚未返回内容。"
      : call.status === "failed" ? "模型请求失败，错误详情未留存。"
      : call.status === "unknown" ? "请求结果未知，未留存输出。" : "本条记录未留存输出。";
    content.append(node("p", "muted", message));
  }
  if (!reading && (call.input_display?.truncated || (call.output_capture_status ? ["partial", "overflow"].includes(call.output_capture_status) : output.truncated && !deferredRef))) content.append(node("p", "partial-notice", "输入或输出仅展示了部分内容。"));
}
function modelCard(call, index, bundle) {
  const delivered = (bundle.inspection.outputs || []).filter((output) => output.source === "message_delivery")
    .map((output) => output.message?.content ?? output.content).filter((content) => typeof content === "string" && content);
  const output = modelReadingOutput(call, delivered);
  const note = output.matched && output.empty ? "回复见已发送消息" : call.output_kind === "tool_calls" ? "调用工具" : "";
  const title = call.request_event_ref ? `模型请求 ${index}` : call.response_event_ref ? "模型响应" : "历史模型尝试";
  const { item, summary, content } = disclosure(title, call.model || note, "record-card model-record");
  item.dataset.recordKey = `model:${call.request_id || call.request_event_ref || call.response_event_ref || index}`;
  item.dataset.detailKey = "record";
  item.dataset.readVersion = JSON.stringify([call, output]);
  summary.prepend(traceIcon("model"));
  const meta = node("span", "record-meta");
  if (call.status && call.status !== "succeeded") meta.append(badge(call.status));
  if (call.duration_ms != null) meta.append(node("span", "record-duration", duration(call.duration_ms)));
  summary.append(meta);
  lazyBody(item, () => renderModelCall(content, call, output));
  return item;
}
function toolCard(call, index, includeDeliveries, bundle) {
  if (call.tool_name === "finish_turn") {
    const row = node("div", "tool-record tool-action");
    row.dataset.recordKey = `tool:${call.execution_ref || call.call_event_ref || call.result_event_ref || index}`;
    row.append(traceIcon("tool"), node("span", "tool-action-name", "结束回合"), badge(call.status || "unknown"));
    if (call.duration_ms != null) row.append(node("span", "record-duration", duration(call.duration_ms)));
    return row;
  }
  const { item, summary, content } = disclosure(call.tool_name || "未命名工具", "", "record-card tool-record");
  summary.prepend(traceIcon("tool"));
  item.dataset.recordKey = `tool:${call.execution_ref || call.call_event_ref || call.result_event_ref || index}`;
  item.dataset.detailKey = "record";
  item.dataset.readVersion = JSON.stringify([call, includeDeliveries, bundle.view, bundle.activity?.turn?.message_event_refs]);
  const meta = node("span", "record-meta");
  if (call.status && call.status !== "succeeded") meta.append(badge(call.status));
  if (call.duration_ms != null) meta.append(node("span", "record-duration", duration(call.duration_ms)));
  summary.append(meta);
  if (call.status && call.status !== "succeeded") {
    const error = call.error || call.error_preview || call.result_preview;
    if (error) summary.append(node("span", "tool-outcome tool-error", short(error, 180)));
  }
  lazyBody(item, () => {
    const coverage = messageTimelineCoverage(bundle.activity?.turn || bundle.inspection?.turn);
    if (includeDeliveries && !coverage.outgoing) for (const delivery of call.deliveries || []) {
      if (!coverage.outgoingRefs?.includes(delivery.event_ref)) content.append(deliveryCard(delivery, `tool-delivery:${delivery.event_ref}`, bundle));
    }
    renderToolCall(content, call, { bundle });
  });
  return item;
}
function renderToolCall(content, call, { bundle, signal, loadPayload } = {}) {
  if (call.delivery_source === "legacy_incomplete") content.append(node("p", "muted", "旧记录缺少独立送达凭据。"));
  const panels = node("div", "call-panels");
  for (const [title, preview, ref, path, mode, retained, emptyMessage] of [
    ["参数", call.arguments_display ?? call.arguments_preview, call.call_event_ref, call.arguments_path || "", "arguments", call.arguments_capture_status, "本轮未留存工具参数。"],
    ["结果", call.result_display ?? (call.error || call.error_preview || call.result_preview), call.result_event_ref, call.result_path || "", "result", call.result_capture_status, ["requested", "running", "pending"].includes(call.status) ? "工具尚未返回结果。" : "本轮未留存工具结果。"],
  ]) {
    const pagedRef = loadPayload && (!path || retained === "redacted") ? null : ref;
    const panel = callPanel(title, preview, pagedRef, { path, mode, bundle, emptyMessage, signal, loadPayload });
    if (["partial", "overflow"].includes(retained)) panel.append(node("p", "partial-notice", `${title}仅保留了部分内容。`));
    if (retained === "redacted") panel.append(node("p", "muted", `${title}中的隐私内容已隐藏。`));
    panels.append(panel);
  }
  content.append(panels);
  if (bundle) {
    if (call.images?.length) content.append(node("h4", "", "工具附件"));
    appendImages(content, { event_ref: call.result_event_ref, images: call.images });
  }
}
function renderInlineCall(content, kind, call, deliveries, options) {
  if (kind === "tool") {
    if (call.tool_name !== options.summaryName) throw new Error("工具详情与选中记录不符。");
    if (call.tool_name === "web_search") {
      const titles = Array.isArray(call.titles) ? call.titles.filter((title) => typeof title === "string" && title.trim()) : [];
      if (titles.length) {
        const sources = node("ul", "search-source-titles");
        for (const title of titles.slice(0, 5)) sources.append(node("li", "", title));
        content.append(sources);
      }
    } else if (["generate_image", "edit_image"].includes(call.tool_name)) {
      const prompt = typeof call.prompt === "string" && call.prompt.trim();
      if (prompt) content.append(node("p", "image-tool-prompt", `提示词：${prompt}`));
    }
  } else {
    if (typeof call.model === "string" && call.model && call.model !== options.summaryName) content.append(node("p", "muted", `模型：${call.model}`));
    renderModelCall(content, call, modelReadingOutput(call, deliveries), { ...options, kind, reading: true, showInput: call.input_deferred !== true });
  }
}
function timelineCalls(includeDeliveries, bundle) {
  let requestNumber = 0;
  return [
    ...(bundle.inspection.model_calls || []).map((call) => {
      const number = call.request_event_ref ? ++requestNumber : null;
      return { ref: call.request_event_ref || call.response_event_ref, card: () => modelCard(call, number, bundle) };
    }),
    ...(bundle.inspection.tool_calls || []).map((call, index) => ({ ref: call.call_event_ref || call.result_event_ref, tool: call, card: () => toolCard(call, index, includeDeliveries, bundle) })),
  ].map((entry) => ({ ...entry, sequence: eventByRef(entry.ref, bundle)?.sequence }));
}
const attachmentCache = new Map();
const attachmentQueue = new Set();
const attachmentConsumers = new WeakMap();
const attachmentThumbs = new Set();
const imageTypes = new Set(["image/jpeg", "image/png", "image/webp", "image/gif"]);
const maxImageBytes = 10 * 1024 * 1024;
const maxAttachmentBytes = 24 * 1024 * 1024;
const maxAttachmentEntries = 24;
let attachmentLoads = 0;
const attachmentVisibility = new IntersectionObserver((entries) => {
  for (const { target, isIntersecting } of entries) {
    const consumer = attachmentConsumers.get(target);
    if (!consumer) continue;
    consumer.visible = isIntersecting && Boolean(target.getClientRects().length);
    if (consumer.visible) attachThumbnail(target);
    else if (!consumer.visible) detachThumbnail(target);
  }
  pumpAttachments();
}, { rootMargin: "200px" });
const attachmentRemoval = new MutationObserver(() => {
  for (const thumb of attachmentThumbs) {
    if (thumb.isConnected) continue;
    detachThumbnail(thumb); attachmentVisibility.unobserve(thumb); attachmentThumbs.delete(thumb);
  }
  trimAttachments();
});
attachmentRemoval.observe(document.body, { childList: true, subtree: true });

function releaseAttachment(entry) {
  attachmentCache.delete(entry.path); attachmentQueue.delete(entry); entry.controller.abort();
  if (entry.url && $("image-preview").getAttribute("src") === entry.url) {
    $("image-preview").removeAttribute("src");
    if ($("image-dialog").open) $("image-dialog").close();
  }
  for (const thumb of entry.consumers) {
    const consumer = attachmentConsumers.get(thumb);
    if (!consumer) continue;
    consumer.entry = null; consumer.wantPreview = false; consumer.img.removeAttribute("src");
    consumer.caption.textContent = consumer.title;
  }
  entry.consumers.clear();
  if (entry.url) { URL.revokeObjectURL(entry.url); entry.url = null; }
}
function trimAttachments() {
  let bytes = [...attachmentCache.values()].reduce((total, entry) => total + entry.bytes, 0);
  const entries = [...attachmentCache.values()].sort((a, b) => Number(Boolean(a.consumers.size)) - Number(Boolean(b.consumers.size)));
  for (const entry of entries) {
    if (attachmentCache.size <= maxAttachmentEntries && bytes <= maxAttachmentBytes) break;
    if (entry.url && $("image-dialog").open && $("image-preview").getAttribute("src") === entry.url) continue;
    bytes -= entry.bytes; releaseAttachment(entry);
  }
}
function disposeAttachments() {
  if ($("image-dialog").open) $("image-dialog").close();
  $("image-preview").removeAttribute("src");
  for (const entry of attachmentCache.values()) releaseAttachment(entry);
}
function detachThumbnail(thumb) {
  const consumer = attachmentConsumers.get(thumb);
  if (!consumer) return;
  consumer.wantPreview = false;
  if (!consumer.entry) return;
  const entry = consumer.entry;
  entry.consumers.delete(thumb); consumer.entry = null; consumer.img.removeAttribute("src");
  if (!entry.consumers.size) releaseAttachment(entry);
}
function showAttachment(thumb) {
  const consumer = attachmentConsumers.get(thumb);
  const entry = consumer?.entry;
  if (!entry?.url || !thumb.isConnected || !pageActive || document.hidden) return;
  consumer.wantPreview = false;
  $("image-title").textContent = consumer.title;
  $("image-preview").src = entry.url; $("image-preview").alt = consumer.title;
  $("image-caption").textContent = consumer.description;
  if (!$("image-dialog").open) $("image-dialog").showModal();
}
function renderAttachment(entry, thumb) {
  const consumer = attachmentConsumers.get(thumb);
  if (!consumer || consumer.entry !== entry) return;
  thumb.disabled = entry.error;
  consumer.caption.textContent = entry.error ? "图片不可用" : entry.url ? short(consumer.title, 40) : "正在读取图片…";
  if (entry.url) consumer.img.src = entry.url;
  if (consumer.wantPreview && entry.url) showAttachment(thumb);
}
function attachThumbnail(thumb) {
  const consumer = attachmentConsumers.get(thumb);
  if (!consumer || !thumb.isConnected || !pageActive || document.hidden || !thumb.getClientRects().length) return;
  let entry = attachmentCache.get(consumer.path);
  if (!entry) {
    entry = { path: consumer.path, controller: new AbortController(), consumers: new Set(), url: null, bytes: 0, error: false, loading: false };
  } else attachmentCache.delete(consumer.path);
  attachmentCache.set(consumer.path, entry); consumer.entry = entry; entry.consumers.add(thumb);
  renderAttachment(entry, thumb);
  if (!entry.url && !entry.error && !entry.loading) attachmentQueue.add(entry);
  trimAttachments(); pumpAttachments();
}
async function loadAttachment(entry) {
  try {
    const blob = await request(entry.path, { responseType: "blob", signal: entry.controller.signal });
    if (!blob.size || blob.size > maxImageBytes || !imageTypes.has(blob.type)) throw new Error("无效图片附件");
    const bytes = new Uint8Array(await blob.slice(0, 12).arrayBuffer());
    const prefix = String.fromCharCode(...bytes);
    const mime = prefix.startsWith("\x89PNG\r\n\x1a\n") ? "image/png"
      : bytes[0] === 255 && bytes[1] === 216 && bytes[2] === 255 ? "image/jpeg"
      : prefix.startsWith("GIF87a") || prefix.startsWith("GIF89a") ? "image/gif"
      : prefix.startsWith("RIFF") && prefix.slice(8, 12) === "WEBP" ? "image/webp" : "";
    if (mime !== blob.type) throw new Error("图片附件类型不匹配");
    if (!pageActive || document.hidden || entry.controller.signal.aborted || attachmentCache.get(entry.path) !== entry) return;
    entry.bytes = blob.size; entry.url = URL.createObjectURL(blob);
  } catch (error) {
    if (attachmentCache.get(entry.path) !== entry || error?.name === "AbortError") return;
    entry.error = true;
  }
  for (const thumb of entry.consumers) if (thumb.isConnected) renderAttachment(entry, thumb);
  trimAttachments();
}
function pumpAttachments() {
  while (pageActive && !document.hidden && attachmentLoads < 4 && attachmentQueue.size) {
    const entry = attachmentQueue.values().next().value; attachmentQueue.delete(entry);
    if (attachmentCache.get(entry.path) !== entry || !entry.consumers.size || entry.loading || entry.url || entry.error) continue;
    entry.loading = true; ++attachmentLoads;
    loadAttachment(entry).finally(() => { entry.loading = false; --attachmentLoads; pumpAttachments(); });
  }
}
function refreshVisibleAttachments() {
  for (const thumb of attachmentThumbs) {
    if (!thumb.isConnected || !thumb.getClientRects().length || document.hidden) detachThumbnail(thumb);
    attachmentVisibility.unobserve(thumb);
    if (!thumb.isConnected) attachmentThumbs.delete(thumb);
    else if (!document.hidden) attachmentVisibility.observe(thumb);
  }
}
function attachmentThumbnail(path, title, description = "") {
  const thumb = button("", () => {
    const consumer = attachmentConsumers.get(thumb);
    consumer.wantPreview = true; attachThumbnail(thumb); showAttachment(thumb);
  }, "image-button");
  const img = node("img"); img.alt = title; img.loading = "lazy";
  const caption = node("span", "muted", "正在读取图片…");
  thumb.append(img, caption); thumb.title = title; thumb.dataset.focusKey = `image:${path}`;
  attachmentConsumers.set(thumb, { path, title, description, img, caption, entry: null, visible: false, wantPreview: false });
  attachmentThumbs.add(thumb);
  attachmentVisibility.observe(thumb);
  img.addEventListener("error", () => { img.removeAttribute("src"); caption.textContent = "图片不可用"; thumb.disabled = true; });
  return thumb;
}
function appendImages(target, event) {
  const rendered = new Map();
  if (!event?.images?.length || typeof event.event_ref !== "string") return rendered;
  const grid = node("div", "images");
  for (const image of event.images) {
    if (image.status === "unrecorded" || image.status === "unavailable") {
      const fallback = node("span", "image-button muted", image.status === "unavailable" ? "原图不可用" : "图片审计未记录");
      grid.append(fallback); rendered.set(image, fallback); continue;
    }
    let source;
    try {
      if (typeof image.url !== "string") continue;
      source = new URL(image.url, document.URL);
      const prefix = `${apiBase}/events/${encodeURIComponent(event.event_ref)}/attachments/`;
      if (source.origin !== bridgeOrigin || source.username || source.password || source.search || source.hash
        || !source.pathname.startsWith(prefix) || !/^(?:input|reference|output)_[0-9a-f]{32}$/.test(source.pathname.slice(prefix.length))) continue;
      if (image.bytes > maxImageBytes || (image.mime && !imageTypes.has(image.mime))) continue;
    } catch { continue; }
    const thumb = attachmentThumbnail(source.pathname.slice(apiBase.length), image.name || image.label || image.alt || image.meaning || "事件关联图片", image.text || image.meaning || "");
    grid.append(thumb); rendered.set(image, thumb);
  }
  if (grid.childNodes.length) target.append(grid);
  return rendered;
}
function appendJournalImages(target, record, scopeRef, messageRef) {
  const rendered = new Map();
  if (!record?.images?.length || typeof messageRef !== "string" || typeof scopeRef !== "string") return rendered;
  const grid = node("div", "images journal-images");
  for (const image of record.images) {
    if (!Number.isInteger(image.index) || image.index < 0) continue;
    let thumb;
    if (image.loadable !== true || !Number.isSafeInteger(record.source_revision) || record.source_revision < 1) {
      thumb = node("span", "image-button muted", "图片不可用");
    } else {
      const path = `/scopes/${encodeURIComponent(scopeRef)}/messages/${encodeURIComponent(messageRef)}/images/${image.index}?revision=${record.source_revision}`;
      thumb = attachmentThumbnail(path, `图片 ${image.index + 1}`);
    }
    grid.append(thumb); rendered.set(image, thumb);
  }
  if (grid.childNodes.length) target.append(grid);
  return rendered;
}
const imageOriginNames = new Map([
  ["generated", "AI 生成"], ["native_generated", "模型直接出图"], ["edited", "AI 改图"],
  ["web", "网页取图"], ["original", "复用已有图片"],
]);
function withImageOrigin(thumb, origin) {
  let source = imageOriginNames.get(origin?.kind);
  if (!source) return thumb;
  const frame = node("span", "image-with-origin");
  thumb.replaceWith(frame);
  if (origin?.kind === "web" && typeof origin.site === "string" && /^[\w.-]{1,253}$/.test(origin.site)) source += ` · ${origin.site}`;
  frame.append(thumb, node("span", "image-origin", source));
  let caption = source;
  if (["generated", "edited", "native_generated"].includes(origin?.kind) && typeof origin.prompt === "string" && origin.prompt.trim()) {
    const text = origin.prompt.trim();
    frame.append(node("span", "image-origin-prompt", `提示词：${short(text.replace(/\s+/g, " "), 96)}${origin.prompt_truncated && text.length <= 96 ? "…" : ""}`));
    caption += `\n提示词：${text}${origin.prompt_truncated ? "…" : ""}`;
  }
  const consumer = attachmentConsumers.get(thumb);
  if (consumer) consumer.description = [consumer.description, caption].filter(Boolean).join("\n");
  return frame;
}
function appendActivityImages(target, record, scopeRef, messageRef) {
  const saved = [], native = [];
  for (const image of record?.images || []) {
    // Journal images bind the request to a recorded native message version.
    (Number.isInteger(image.index) && typeof image.loadable === "boolean" ? saved : native).push(image);
  }
  const rendered = new Map([
    ...appendJournalImages(target, { ...record, images: saved }, scopeRef, record.message_ref || messageRef),
    ...appendMessageImages(target, { ...record, images: native }, record.event_ref),
  ]);
  if (record.direction === "outgoing" || (!record.direction && SessionContent.messageRole(record) === "assistant")) {
    for (const [image, thumb] of rendered) {
      if (thumb.tagName === "BUTTON") rendered.set(image, withImageOrigin(thumb, image.origin));
    }
  }
  return rendered;
}
function appendMessageImages(target, record, fallbackRef) {
  const groups = new Map(), rendered = new Map();
  for (const image of record?.images || []) {
    const ref = image.event_ref || record.event_ref || fallbackRef;
    if (!groups.has(ref)) groups.set(ref, []);
    groups.get(ref).push(image);
  }
  for (const [event_ref, images] of groups) for (const [image, thumb] of appendImages(target, { event_ref, images })) rendered.set(image, thumb);
  return rendered;
}
function messageRecord(speaker, timestamp, className, recordKey, role) {
  const item = node("article", `message-row ${className} ${SessionContent.messageClass(role)}`);
  item.dataset.recordKey = recordKey;
  const avatar = SessionContent.avatar(speaker, role);
  const column = node("div", "message-column");
  const header = node("header", "message-header");
  header.append(node("strong", "message-speaker", speaker));
  if (timestamp) {
    const source = /(?:Z|[+-]\d\d:\d\d)$/i.test(timestamp) ? timestamp : `${timestamp}Z`;
    const parsed = new Date(source);
    if (!Number.isNaN(parsed.getTime())) {
      const time = node("time", "message-time", parsed.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }));
      time.dateTime = source;
      time.title = date(timestamp);
      header.append(time);
    }
  }
  const details = node("details", "message-details");
  details.dataset.detailKey = "message-details";
  const toggle = node("summary", "", "\u8bb0\u5f55");
  toggle.setAttribute("aria-label", "\u6d88\u606f\u8bb0\u5f55");
  const menu = node("div", "message-menu");
  details.append(toggle, menu);
  header.append(details);
  const body = node("div", "message-bubble");
  column.append(header, body);
  item.append(avatar, column);
  return { item, header, body, menu };
}
function deliveryCard(output, recordKey, bundle) {
  const confirmed = output.source === "message_delivery";
  const legacyTool = !confirmed && output.event_type === "tool_result";
  const message = output.message || output;
  const speaker = message.speaker || bundle.inspection.persona?.name || "Bot";
  const role = SessionContent.messageRole(message, "assistant");
  const { item, header, body, menu } = messageRecord(speaker, output.confirmed_at || output.created_at, "delivery-record", recordKey, role);
  if (output.event_ref) item.dataset.eventRef = output.event_ref;
  item.dataset.readVersion = JSON.stringify([output, role, speaker]);
  if (!confirmed) {
    item.classList.add("legacy-output");
    header.insertBefore(node("span", "message-status", legacyTool ? "\u5386\u53f2\u5de5\u5177\u9644\u4ef6" : "\u5386\u53f2\u6458\u8981\uff0c\u9001\u8fbe\u672a\u77e5"), header.lastElementChild);
  }
  const content = typeof message.content === "string" && message.content ? message.content : confirmed ? "" : eventPreview(output);
  if (content || message.reply_to || message.forwarded_messages?.length || message.images?.length) {
    body.append(SessionContent.message({ ...message, content, speaker: null }, {
      renderImages: (target, record) => appendMessageImages(target, record, output.event_ref),
    }));
  }
  for (const media of output.media || []) body.append(node("p", "muted", `${media.label || media.kind || "\u5a92\u4f53"} \xb7 ${label(media.capture_status)}`));
  if (confirmed && output.event_ref && (!output.status || output.status === "confirmed") && (!output.effect || output.effect === "confirmed")
    && message.content_available !== false && output.content_available !== false
    && (Boolean(content?.trim()) || body.querySelector(".images .image-button img"))) item.dataset.deliveryEventRef = output.event_ref;
  if (confirmed) {
    menu.append(node("p", "muted", `\u5df2\u786e\u8ba4\u9001\u8fbe \xb7 ${date(output.confirmed_at)}`));
    if (!["captured", "complete"].includes(output.capture_status)) header.insertBefore(badge(output.capture_status || "not_recorded"), header.lastElementChild);
  } else menu.append(node("p", "partial-notice", "\u5386\u53f2\u9001\u8fbe\u51ed\u636e\u672a\u8bb0\u5f55"));
  return item;
}
const steeringReasons = new Map([
  ["task_closed_before_application", "轮次已结束"], ["turn_failed", "轮次失败"],
  ["input_budget_exceeded", "超过本轮输入长度"], ["request_input_budget_exceeded", "超过本轮输入长度"],
  ["empty_input", "没有可读内容"], ["input_normalization_failed", "无法读取补充消息"],
]);
function inputCard(event, index, steering, host = false) {
  const key = steering ? `input:steer:${steering.sequence}` : `input:${event.event_ref || index}`;
  const role = SessionContent.messageRole(event.message, host ? "system" : "participant");
  const speaker = event.message?.speaker || (host ? "\u5bbf\u4e3b\u89e6\u53d1" : "\u53d1\u8a00\u4eba\u672a\u8bb0\u5f55");
  const { item, header, body, menu } = messageRecord(speaker, steering?.received_at || event.created_at, "input-record", key, role);
  item.dataset.readVersion = JSON.stringify([event, steering, role, speaker]);
  if (event.event_ref) item.dataset.eventRef = event.event_ref;
  const kind = SessionContent.inputKindLabel(steering?.contribution ? "contribution" : steering && "supplement");
  if (kind) header.insertBefore(node("span", "message-input-kind", kind), header.lastElementChild);
  if (steering) {
    if (steering.status !== "applied") header.insertBefore(badge(steering.status), header.lastElementChild);
    const timing = node("div", "event-meta");
    timing.append(badge(steering.status));
    if (steering.received_at) timing.append(node("span", "", `接收 ${date(steering.received_at)}`));
    if (steering.applied_at) timing.append(node("span", "", `\u5e94\u7528 ${date(steering.applied_at)}`));
    const reason = steeringReasons.get(steering.reason);
    if (reason) timing.append(node("span", "", reason));
    menu.append(timing);
  }
  const message = event.message || { content: eventPreview(event) ?? "\u672a\u8bb0\u5f55", mentions: [], truncated: false };
  const rendered = SessionContent.message({ ...message, speaker: null }, {
    renderImages: (target, record) => appendMessageImages(target, record, event.event_ref),
  });
  body.append(rendered);
  if (!Object.hasOwn(message, "images")) appendImages(body, event);
  return item;
}
function renderNativeFlow(bundle, { background = false, includeReview = true, destination = "", matchEventRef = "" } = {}) {
  const { inspection, events } = bundle;
  const turn = inspection.turn;
  const coverage = messageTimelineCoverage(bundle.activity?.turn || turn);
  const flow = node("div", "conversation-flow");
  flow.dataset.recordKey = turn.turn_ref;
  flow.dataset.reconcile = "true";
  if (destination) flow.append(node("p", "partial-notice", destination));
  const reflection = turn.purpose === "companion_reflection";
  if (reflection && includeReview) {
    const archive = inspection.companion;
    if (archive?.review || archive?.reflection) flow.append(companionRenderer.review(archive.review, archive.reflection));
  }
  const applied = new Set(events.filter((event) => event.event_type === "user_input" && event.steering).map((event) => event.steering.sequence));
  const checkpoints = new Map(events.filter((event) => event.event_type === "steer_checkpoint" && event.steering).map((event) => [event.steering.sequence, event.steering]));
  const inputs = events.filter((event) => event.event_type === "user_input"
    || (event.event_type === "group_contribution" && event.steering?.contribution && event.message?.speaker)
    || (event.event_type === "steer_received" && event.steering && !event.steering.contribution && !applied.has(event.steering.sequence)));
  const visibleInputs = inputs.filter((event) => event.event_ref === matchEventRef || (!event.steering?.in_timeline
    && (event.event_type === "group_contribution" || (!coverage.incoming && !coverage.incomingRefs?.includes(event.event_ref)))));
  const preparation = background || (turn.trigger_kind && turn.trigger_kind !== "message");
  const rows = reflection ? [] : visibleInputs.map((event, index) => {
    const host = preparation && event.event_type !== "group_contribution";
    const steering = event.event_type === "steer_received" ? checkpoints.get(event.steering.sequence) || event.steering : event.steering;
    return {
      sequence: event.steering?.received_sequence ?? event.sequence, kind: host ? "preparation" : "input",
      eventRef: event.event_ref, card: () => inputCard(event, index, steering, host),
    };
  });
  const outputs = inspection.outputs || [];
  const confirmedRefs = new Set(outputs.filter((output) => output.source === "message_delivery" && output.event_ref).map((output) => output.event_ref));
  for (const entry of timelineCalls(false, bundle)) {
    const tool = entry.tool;
    const representedSend = tool?.status === "succeeded" && /^send_/.test(tool.tool_name || "")
      && tool.deliveries?.some((delivery) => delivery.source === "message_delivery" && confirmedRefs.has(delivery.event_ref));
    const internalControl = tool && (tool.tool_name === "finish_turn" || tool.presentation === "control") && tool.status === "succeeded";
    if (!representedSend && !internalControl) rows.push({ ...entry, kind: "call" });
  }
  const visibleOutputs = outputs.filter((output) => output.event_ref === matchEventRef
    || (!coverage.outgoing && !coverage.outgoingRefs?.includes(output.event_ref)));
  for (const [index, output] of visibleOutputs.entries()) {
    const event = { ...eventByRef(output.event_ref, bundle), ...output };
    rows.push({ sequence: event.sequence, eventRef: output.event_ref, kind: output.source === "message_delivery" ? "output" : "legacy", card: () => deliveryCard(event, `output:${output.event_ref || index}`, bundle) });
  }
  rows.sort((a, b) => (a.sequence ?? Infinity) - (b.sequence ?? Infinity));
  let unknownOrder = false;
  for (const row of rows) {
    if (row.sequence == null && !unknownOrder) {
      flow.append(node("p", "flow-gap partial-notice", "\u4ee5\u4e0b\u8bb0\u5f55\u7684\u539f\u59cb\u987a\u5e8f\u672a\u77e5"));
      unknownOrder = true;
    }
    if ((!matchEventRef || row.eventRef !== matchEventRef) && (row.kind === "preparation" || row.kind === "legacy")) {
      const panel = disclosure(row.kind === "preparation" ? "宿主触发与准备输入" : "历史摘要（送达未知）", "", "record-card activity-preparation");
      panel.item.dataset.recordKey = `${turn.turn_ref}:${row.kind}:${row.sequence ?? flow.children.length}`;
      lazyBody(panel.item, () => panel.content.append(row.card()));
      flow.append(panel.item);
    } else {
      const card = row.card();
      if (!card.dataset.reconcile && !card.dataset.readVersion) card.dataset.readVersion = JSON.stringify([row.kind, row.sequence, card.textContent]);
      flow.append(card);
    }
  }
  if (!reflection && !coverage.incoming && !inputs.length) flow.prepend(node("p", "partial-notice", background ? "宿主触发输入未记录" : "用户输入未记录"));
  if (!reflection && turn.status !== "running" && !coverage.outgoing && !outputs.some((output) => output.source === "message_delivery")) {
    const message = turn.status === "silent" ? "本轮主动沉默" : "无已确认回复";
    flow.append(node("p", "flow-gap conversation-status", message));
  }
  return flow;
}

function refreshPanels() {
  const detailKey = (item) => {
    const records = [];
    for (let parent = item; parent; parent = parent.parentElement) {
      if (parent.dataset.recordKey) records.push(parent.dataset.recordKey);
    }
    return [item.closest(".view, #session-detail, #turn-header")?.id, ...records.reverse(),
      item.dataset.detailKey || (item.classList.contains("usage-details") ? "usage" : item.querySelector("summary")?.textContent),
    ].join("|");
  };
  const opened = new Set([...document.querySelectorAll(".workspace details[open], #session-detail details[open]")].map(detailKey));
  const focused = document.activeElement;
  const focusKey = focused?.dataset.focusKey ? `${detailKey(focused)}|${focused.dataset.focusKey}` : null;
  const focusedDetail = focused?.tagName === "SUMMARY" ? detailKey(focused.parentElement) : null;
  const scrollPositions = [...document.querySelectorAll(".workspace .scroll, .inspector, .context-popover, #session-dialog .modal-body")].map((item) => [item, item.scrollTop, item.scrollLeft]);
  const contentScrollers = () => [...document.querySelectorAll(".workspace .invocation-content")].flatMap((root) =>
    [...root.querySelectorAll(".content-code, .invocation-message > .invocation-body")].map((item, index) => [`${detailKey(root)}|${index}`, item]));
  const contentScroll = new Map(contentScrollers().map(([key, item]) => [key, { top: item.scrollTop, left: item.scrollLeft }]));
  const pageScroll = { top: window.scrollY, left: window.scrollX, behavior: "instant" };
  renderTurns(); if ($("session-dialog").open) renderSession(); renderWorkspace();
  for (let depth = 0; depth < 10; ++depth) {
    let expanded = false;
    for (const item of document.querySelectorAll(".workspace details, #session-detail details")) {
      if (opened.has(detailKey(item)) && !item.open) { item.open = true; item._sessionExpand?.(); expanded = true; }
      if (focusedDetail === detailKey(item)) item.querySelector("summary")?.focus({ preventScroll: true });
    }
    if (!expanded) break;
  }
  if (focusKey) {
    [...document.querySelectorAll(".workspace [data-focus-key], #session-detail [data-focus-key]")]
      .find((item) => `${detailKey(item)}|${item.dataset.focusKey}` === focusKey)?.focus({ preventScroll: true });
  }
  for (const [key, item] of contentScrollers()) {
    const position = contentScroll.get(key);
    if (position) { item.scrollTop = position.top; item.scrollLeft = position.left; }
  }
  for (const [item, top, left] of scrollPositions) {
    item.scrollTop = top;
    item.scrollLeft = left;
  }
  window.scrollTo(pageScroll);
}

const liveUpdates = { scope: "", id: "", socket: null, timer: null, handshake: null, refreshTimer: null, attempt: 0, open: false, epoch: "", revision: -1, pending: false };
function closeLiveConnection() {
  const id = liveUpdates.id;
  liveUpdates.id = ""; liveUpdates.open = false;
  clearTimeout(liveUpdates.handshake); liveUpdates.handshake = null;
  if (id && inFrame) window.parent.postMessage({ id: crypto.randomUUID(), method: "unsubscribe", payload: { subscription_id: id } }, bridgeOrigin);
  if (liveUpdates.socket) {
    liveUpdates.socket.onopen = liveUpdates.socket.onmessage = liveUpdates.socket.onclose = liveUpdates.socket.onerror = null;
    liveUpdates.socket.close(); liveUpdates.socket = null;
  }
}
function stopLiveUpdates() {
  clearTimeout(liveUpdates.timer); clearTimeout(liveUpdates.refreshTimer);
  liveUpdates.timer = null; liveUpdates.refreshTimer = null; liveUpdates.pending = false;
  closeLiveConnection(); liveUpdates.scope = ""; liveUpdates.epoch = ""; liveUpdates.revision = -1; liveUpdates.attempt = 0;
}
function liveOpened() {
  clearTimeout(liveUpdates.handshake); liveUpdates.handshake = null;
  liveUpdates.open = true;
  $("auto-refresh").textContent = "实时同步";
}
function queueLiveRefresh(invalidateList = false) {
  if (invalidateList) ++listSync.revision;
  liveUpdates.pending = true;
  if (liveUpdates.refreshTimer !== null || document.hidden || !pageActive) return;
  liveUpdates.refreshTimer = setTimeout(() => {
    liveUpdates.refreshTimer = null;
    if (!liveUpdates.pending || state.pollJob || state.queryBusy) return;
    liveUpdates.pending = false; pollActivity();
  }, 150);
}
function liveMessage(raw) {
  let message = raw;
  if (typeof message === "string") { try { message = JSON.parse(message); } catch { return; } }
  if (!message || !["ready", "changed"].includes(message.type) || message.scope_ref !== liveUpdates.scope
    || typeof message.epoch !== "string" || !Number.isSafeInteger(message.revision) || message.revision < 0) return;
  if (message.epoch === liveUpdates.epoch && message.revision <= liveUpdates.revision) return;
  liveUpdates.epoch = message.epoch; liveUpdates.revision = message.revision;
  if (message.type === "ready") liveUpdates.attempt = 0;
  queueLiveRefresh(true);
}
function liveClosed(code) {
  closeLiveConnection();
  if (document.hidden || !pageActive || !state.scope || liveUpdates.timer !== null) return;
  $("auto-refresh").textContent = code === 1008 ? "连接受限 · 可手动同步" : "正在重连 · 定时同步可用";
  const delay = Math.min(30000, 1000 * 2 ** Math.min(liveUpdates.attempt++, 5));
  liveUpdates.timer = setTimeout(() => { liveUpdates.timer = null; startLiveUpdates(); }, delay);
}
function startLiveUpdates() {
  if (document.hidden || !pageActive || !state.scope || (inFrame && !bridgeReady)) return;
  const scope = state.scope.scope_ref;
  if (liveUpdates.scope !== scope) { stopLiveUpdates(); liveUpdates.scope = scope; }
  if (liveUpdates.id || liveUpdates.socket || liveUpdates.timer !== null) return;
  const url = `${apiBase}/updates?scope_ref=${encodeURIComponent(scope)}`;
  if (inFrame) {
    liveUpdates.id = crypto.randomUUID();
    liveUpdates.handshake = setTimeout(() => liveClosed(), 15000);
    window.parent.postMessage({ id: liveUpdates.id, method: "subscribe", payload: { url } }, bridgeOrigin);
  } else if (typeof WebSocket !== "undefined") {
    try {
      const endpoint = new URL(url, bridgeOrigin); endpoint.protocol = endpoint.protocol === "https:" ? "wss:" : "ws:";
      const socket = new WebSocket(endpoint.href); liveUpdates.socket = socket;
      socket.onopen = liveOpened;
      socket.onmessage = (event) => { if (liveUpdates.socket === socket) liveMessage(event.data); };
      socket.onclose = (event) => { if (liveUpdates.socket === socket) liveClosed(event.code); };
      socket.onerror = () => { if (liveUpdates.socket === socket) liveClosed(); };
      liveUpdates.handshake = setTimeout(() => liveClosed(), 15000);
    } catch { liveClosed(); }
  } else $("auto-refresh").textContent = "定时同步";
}
function stopPolling() {
  clearTimeout(state.pollTimer);
  state.pollTimer = null;
  $("auto-refresh").classList.add("is-hidden");
}
function startPolling() {
  stopPolling();
  if (document.hidden || !pageActive || !state.scope) { stopLiveUpdates(); return; }
  startLiveUpdates();
  $("auto-refresh").classList.remove("is-hidden");
  state.pollTimer = setTimeout(pollActivity, liveUpdates.open ? 60000 : 10000);
  if (liveUpdates.pending && !state.pollJob && !state.queryBusy) queueLiveRefresh();
}
async function pollActivity() {
  if (state.pollJob) return;
  if (!state.scope || document.hidden || !pageActive) return stopPolling();
  if (state.queryBusy) { liveUpdates.pending = true; startPolling(); return; }
  const scope = state.scope;
  const queryGeneration = state.sessionQuery;
  const revision = listSync.revision;
  const job = {}; state.pollJob = job;
  const current = () => state.pollJob === job && state.scope === scope && queryGeneration === state.sessionQuery;
  const readList = listSync.observed !== revision || (!liveUpdates.open && Date.now() - listSync.readAt >= 60000);
  try {
    await Promise.allSettled([
      readList && requestSessions(scope, sessionQuery(state.sessionCursor)).then((result) => {
        if (current()) acceptSessionList(result, revision);
      }).catch((error) => { if (current()) showError(error); }),
      $("sessions-workspace").dataset.view === "detail" && activity.refresh(),
    ]);
  } finally {
    if (state.pollJob === job) { state.pollJob = null; startPolling(); }
  }
}

function confirmAction({ title, message, dangerous = false, requireToken = false, action }) {
  if (state.actionBusy) return;
  for (const menu of document.querySelectorAll(".context-bar > details[open]")) menu.open = false;
  state.action = { action, requireToken };
  $("confirm-title").textContent = title;
  $("confirm-message").textContent = message;
  $("confirmation-field").hidden = !requireToken;
  $("confirmation-input").value = "";
  $("confirm-error").textContent = "";
  $("confirm-action-button").className = dangerous ? "danger" : "primary";
  $("confirm-dialog").showModal();
  $("confirm-cancel-button").focus();
}
async function runAction() {
  if (!state.action || state.actionBusy) return;
  if (state.action.requireToken && $("confirmation-input").value !== "CONFIRM") {
    $("confirm-error").textContent = "必须输入 CONFIRM";
    $("confirmation-input").focus();
    return;
  }
  const action = state.action.action;
  state.action = null;
  state.actionBusy = true;
  $("confirm-dialog").close();
  renderScope();
  status("正在执行…");
  try { await action(); status("操作完成"); }
  finally { state.actionBusy = false; renderScope(); }
}
function confirmRollover(carry) {
  const scope = state.scope, session = state.session;
  if (!scope || session?.status !== "active") return;
  confirmAction({
    title: carry ? "续接会话" : "创建新会话",
    message: carry ? "生成交接并关闭当前会话，创建继续会话。" : "关闭当前话题，不携带会话交接。事实画像、长期记忆和只读历史审计保留。",
    action: async () => {
      const result = await request(`/scopes/${encodeURIComponent(scope.scope_ref)}/sessions/${encodeURIComponent(session.session_ref)}/rollover`, { method: "POST", body: JSON.stringify({ carry_handoff: carry }) });
      if (state.scope === scope) await loadSessions(result.item.session_ref, "", "reset");
    },
  });
}

const companionRenderer = SessionCompanion.create({ node, button, number, selectEvidenceTurn, openNative: openNativeEvidence });
const sessionTree = SessionTree.create({ node, button, date, label, personaName, selectSession: (session) => selectSession(session, true) });
const activity = SessionActivity.create({
  node, button, disclosure, badge, date, duration, traceIcon, request, fetchTurn, showError, renderCall: renderInlineCall,
  renderNative: renderNativeFlow, renderReview: companionRenderer.review,
  appendMessageImages: appendActivityImages,
  openNative: openNativeEvidence, evidence: selectEvidenceTurn,
  messageCoverage: messageTimelineCoverage,
});
const reviewArchive = SessionTree.createReviewArchive({
  node, button, disclosure, badge, date, request, showError,
  loadReview: activity.review,
  renderReview: companionRenderer.review,
});
const scopeSettings = SessionSettings.create({ node, button, request, saved: async (scope, item, before) => {
  if (scope !== state.scope) return;
  const selected = item.personas.find((persona) => persona.key === item.persona_key);
  scope.persona = selected; renderScope();
  status("频道设置已保存");
  if (item.persona_key !== before.persona_key) await loadSessions("", "", "reset");
} });

const narrowLayout = window.matchMedia("(max-width: 760px)");
narrowLayout.addEventListener("change", () => {
  if (!narrowLayout.matches && state.session) $("sessions-workspace").dataset.view = "detail";
  activity.setActive($("sessions-workspace").dataset.view === "detail");
  refreshVisibleAttachments(); startPolling(); queueLiveRefresh();
});
$('scope-select').addEventListener("change", () => {
  ++state.scopeLoad;
  state.scope = state.scopes.find((scope) => scope.scope_ref === $("scope-select").value) || null;
  const scope = state.scope;
  stopLiveUpdates();
  $("scope-picker").open = false;
  state.sessions = [];
  state.sessionCursor = ""; state.sessionNext = null; state.sessionPrevious = [];
  selectSession(null).then(() => { if (scope === state.scope) return loadSessions(); }).catch(showError);
});
$("scope-previous").addEventListener("click", () => loadScopes(state.scopePrevious.at(-1), "previous").catch(showError));
$("scope-next").addEventListener("click", () => loadScopes(state.scopeNext, "next").catch(showError));
$("session-previous").addEventListener("click", () => loadSessions("", state.sessionPrevious.at(-1), "previous").catch(showError));
$("session-next").addEventListener("click", () => loadSessions("", state.sessionNext, "next").catch(showError));
$("scope-search-form").addEventListener("submit", (event) => {
  event.preventDefault();
  state.scopeSearch = $("scope-search").value.trim();
  loadScopes("", "reset").catch(showError);
});
async function applySessionFilters(clear = false) {
  delete $("session-search-state").dataset.queryFailed;
  const filters = {};
  for (const key of ["text", "member", "start", "end"]) {
    const input = $(`session-search-${key}`);
    if (clear) input.value = "";
    if (input.value.trim()) filters[key] = input.value.trim();
  }
  if (filters.start && filters.end && filters.start > filters.end) {
    $("session-search-state").textContent = "开始日期不能晚于结束日期。"; return;
  }
  state.filters = filters;
  const advanced = $("session-advanced");
  if (advanced.open && advanced.contains(document.activeElement)) advanced.querySelector("summary")?.focus({ preventScroll: true });
  advanced.open = false;
  renderSessionSearchState();
  // Scope discovery will use these filters when it populates the first list.
  if (!state.scope) return;
  state.sessions = []; state.sessionCursor = ""; state.sessionNext = null; state.sessionPrevious = [];
  $("session-search-state").textContent = "正在筛选…";
  await selectSession(null);
  if (filters !== state.filters) return;
  try { await loadSessions("", "", "reset"); }
  catch (error) {
    if (error?.name !== "AbortError" && filters === state.filters) {
      $("session-search-state").textContent = `筛选失败：${error.message}`;
      $("session-search-state").dataset.queryFailed = "true";
    }
    throw error;
  }
}
$("session-search-form").addEventListener("submit", (event) => { event.preventDefault(); applySessionFilters().catch(showError); });
$("session-search-clear").addEventListener("click", () => applySessionFilters(true).catch(showError));
$("turn-order-button").addEventListener("click", () => {
  state.newestFirst = !state.newestFirst;
  renderTurns();
  $("turn-list").scrollTop = 0;
});
$("back-to-turns").addEventListener("click", () => {
  $("sessions-workspace").dataset.view = "list";
  activity.setActive(false); cancelReader(); refreshVisibleAttachments();
  $("turn-list").querySelector("[aria-current=true]")?.focus({ preventScroll: true });
  startPolling();
});
document.addEventListener("click", (event) => {
  for (const menu of document.querySelectorAll(".context-bar > details[open], .message-details[open]")) {
    if (!menu.contains(event.target)) menu.open = false;
  }
});
document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape") return;
  for (const menu of document.querySelectorAll(".context-bar > details[open], .message-details[open]")) {
    if (menu.contains(document.activeElement)) menu.querySelector("summary").focus();
    menu.open = false;
  }
});
document.addEventListener("toggle", refreshVisibleAttachments, true);
$("session-details-button").addEventListener("click", async () => {
  $("session-dialog").showModal();
  renderSession();
  if (state.scope) {
    reviewArchive.open($("scope-review-history"), state.scope.scope_ref);
    scopeSettings.open($("scope-settings"), state.scope).catch(showError);
  }
  const session = state.session;
  if (!session) return;
  const generation = state.navigation;
  const current = () => generation === state.navigation && $("session-dialog").open;
  try {
    const detail = await request(`/sessions/${encodeURIComponent(session.session_ref)}`);
    if (!current()) return;
    state.detail = detail.item; renderSession();
  } catch (error) { if (current()) showError(error); }
});
$("session-dialog").addEventListener("close", () => { reviewArchive.cancel(); scopeSettings.cancel(); });
$("refresh-button").addEventListener("click", () => {
  disposeAttachments();
  loadScopes().catch(showError).finally(refreshVisibleAttachments);
  if ($("sessions-workspace").dataset.view === "detail") activity.refresh().catch(showError);
});
$("reader-view-button").addEventListener("click", () => {
  if (!state.session) return;
  cancelReader();
  state.readerView = state.readerView === "conversation" ? "activity" : "conversation";
  renderWorkspace(); openReader().catch(showError);
});
$("collapse-details-button").addEventListener("click", () => {
  for (const item of document.querySelectorAll(".inspector details[open]")) item.open = false;
  refreshVisibleAttachments();
});
$("new-session-button").addEventListener("click", () => confirmRollover(false));
$("rollover-button").addEventListener("click", () => confirmRollover(true));
$("hard-reset-button").addEventListener("click", () => {
  const scope = state.scope;
  if (!scope) return;
  confirmAction({ title: "硬重置会话", message: "所有旧会话将封存并从模型访问路径移除。审计事件不会删除。", dangerous: true, requireToken: true, action: async () => {
    const result = await request(`/scopes/${encodeURIComponent(scope.scope_ref)}/hard-reset`, { method: "POST", body: JSON.stringify({ confirmation: "CONFIRM" }) });
    if (state.scope === scope) await loadSessions(result.item.session_ref, "", "reset");
  } });
});
$("confirm-action-button").addEventListener("click", () => runAction().catch(showError));
$("confirm-dialog").addEventListener("close", () => { state.action = null; });
$("image-dialog").addEventListener("close", () => {
  // The visible bubble still owns the thumbnail; only the zoom view is closing.
  $("image-preview").removeAttribute("src");
  trimAttachments();
});
$("native-dialog").addEventListener("close", () => {
  if ($("native-dialog").open) return;
  clearEvidence();
  refreshVisibleAttachments();
});
document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    stopPolling();
    state.pollJob = null;
    stopLiveUpdates();
    navigationController.abort(); navigationController = new AbortController();
    cancelReader(); reviewArchive.cancel();
    refreshVisibleAttachments();
  } else {
    if ($("sessions-workspace").dataset.view === "detail") activity.setActive(true);
    if ($("session-dialog").open && state.scope) reviewArchive.open($("scope-review-history"), state.scope.scope_ref);
    refreshVisibleAttachments(); startPolling(); queueLiveRefresh(true);
  }
});
window.addEventListener("pagehide", () => {
  pageActive = false;
  stopPolling();
  stopLiveUpdates();
  pageController.abort();
  beginNavigation();
  attachmentVisibility.disconnect();
  attachmentRemoval.disconnect();
});
window.addEventListener("pageshow", (event) => {
  if (!event.persisted) return;
  pageActive = true;
  pageController = new AbortController();
  attachmentRemoval.observe(document.body, { childList: true, subtree: true });
  loadScopes().catch(showError);
});
loadScopes().catch(showError);
