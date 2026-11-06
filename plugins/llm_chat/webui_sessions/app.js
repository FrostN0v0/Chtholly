"use strict";

const apiBase = "/api/llm-chat/sessions";
const labels = {
  active: "进行中", closed: "已关闭", sealed: "已封存", confirmed: "已确认送达",
  requested: "已发起", succeeded: "成功", failed: "失败", cancelled: "已取消",
  partial: "部分完成", rejected: "已拒绝", completed: "已完成", recorded: "已记录",
  running: "生成中", pending: "等待中", none: "无副作用", not_recorded: "本轮未记录",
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
  relationship: "\u5173\u7cfb\u4e0e\u60c5\u7eea", relationship_evaluation: "\u5173\u7cfb\u8bc4\u4f30", response_decision: "\u81ea\u4e3b\u56de\u5e94",
  silent: "\u81ea\u4e3b\u6c89\u9ed8", declined: "\u5df2\u7ec8\u6b62 (declined)", superseded: "\u5df2\u88ab\u65b0\u8f6e\u6b21\u66ff\u4ee3",
  steer_received: "\u8865\u5145\u8f93\u5165\u5df2\u63a5\u6536", steer_applied: "\u8865\u5145\u8f93\u5165\u5df2\u5e94\u7528", steer_checkpoint: "\u8865\u5145\u8f93\u5165\u68c0\u67e5\u70b9",
  applied: "\u5df2\u5e94\u7528", received: "\u5df2\u63a5\u6536\uff0c\u7b49\u5f85\u5e94\u7528", unapplied: "\u672a\u5e94\u7528", refused: "\u672a\u63a5\u7eb3",
  blocked: "\u5bbf\u4e3b\u963b\u6b62", reserved: "\u5df2\u9884\u7559\u8054\u7cfb", not_proposed: "\u672a\u63d0\u8bae\u8054\u7cfb",
};
const $ = (id) => document.getElementById(id);
const state = {
  scopes: [], scope: null, sessions: [], session: null, detail: null, turn: null,
  inspection: null, inspectedActivity: null, events: [], navigation: 0, scopeLoad: 0, sessionLoad: 0,
  pollTimer: null, pollBusy: false, payload: null, action: null, actionBusy: false,
  newestFirst: true, sessionLoading: false, tabScroll: {},
  channel: null, channelLoad: 0, channelLoading: false, channelError: "",
  scopeCursor: "", scopeNext: null, scopePrevious: [],
  sessionCursor: "", sessionNext: null, sessionPrevious: [], inspectionRevision: null,
};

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
const purposeLabels = { chat: "\u666e\u901a\u804a\u5929", reminder: "\u63d0\u9192", companion: "\u4e3b\u52a8\u8054\u7cfb", companion_reflection: "\u590d\u76d8" };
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
function turnDuration(turn) {
  if (turn.duration_source === "received_to_confirmed_delivery") return `\u4ea4\u4ed8\u8ba1\u65f6 ${duration(turn.duration_ms)}\uff08\u5df2\u8bb0\u5f55\u7684\u5904\u7406\u8d77\u70b9 \u2192 \u6700\u540e\u786e\u8ba4\u9001\u8fbe\uff1b\u65e9\u671f\u6392\u961f\u53ef\u80fd\u672a\u8ba1\u5165\uff09`;
  if (turn.duration_source === "legacy_lifecycle") return `旧版生命周期估算 ${duration(turn.duration_ms)}（不含完整准备阶段，非送达耗时）`;
  if (turn.duration_source === "running") {
    const basis = turn.received_at ? "\u5df2\u8bb0\u5f55\u7684\u5904\u7406\u8d77\u70b9" : "\u8f6e\u6b21\u521b\u5efa\u8d77\u70b9";
    const delivered = turn.duration_ms == null ? "尚无确认送达计时" : `最后确认送达 ${duration(turn.duration_ms)}`;
    return `运行中已过 ${duration(turn.elapsed_ms)}（${basis}，非最终耗时） · ${delivered}`;
  }
  return turn.duration_source === "not_delivered" ? "总耗时未知（尚无确认送达）" : "总耗时未记录";
}
function compactTokens(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) return "\u672a\u77e5";
  const magnitude = Math.abs(value);
  const scale = magnitude >= 999950 ? 1000000 : magnitude >= 1000 ? 1000 : 1;
  return (value / scale).toLocaleString(undefined, { maximumFractionDigits: scale === 1 ? 0 : 1 })
    + (scale === 1000000 ? "M" : scale === 1000 ? "K" : "");
}
function compactDuration(turn) {
  if (turn.duration_source === "running") return `${duration(turn.elapsed_ms)} \xb7 \u8fdb\u884c\u4e2d`;
  if (turn.duration_source === "legacy_lifecycle") return `${duration(turn.duration_ms)} \xb7 \u4f30\u7b97`;
  if (turn.duration_source === "received_to_confirmed_delivery") return duration(turn.duration_ms);
  return turn.duration_source === "not_delivered" ? "\u672a\u9001\u8fbe" : "\u672a\u8bb0\u5f55";
}
function metric(title, value, explanation = "") {
  const item = node("div", "metric");
  item.append(node("span", "metric-label", title), node("strong", "metric-value", value));
  if (explanation) item.title = explanation;
  return item;
}
function status(message, error = false) {
  $("status").textContent = message;
  $("status").classList.toggle("error", error);
}
function showError(error) {
  if (error?.name !== "AbortError") status(error instanceof Error ? error.message : "操作失败", true);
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
  if (!["GET", "POST", "DELETE"].includes(method)) throw new Error("不支持的会话请求方法");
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
function beginNavigation() {
  ++state.navigation;
  navigationController.abort();
  navigationController = new AbortController();
  activity.cancel();
  reviewArchive.cancel();
  evidenceController?.abort();
  if ($("native-dialog").open) $("native-dialog").close();
  if ($("session-dialog").open) $("session-dialog").close();
  disposePayload();
  if ($("payload-dialog").open) $("payload-dialog").close();
  disposeAttachments();
  return state.navigation;
}
function badge(value) {
  const item = node("span", "badge", label(value));
  if (["failed", "cancelled", "rejected"].includes(value)) item.classList.add("badge-danger");
  if (["pending", "running", "partial", "requested"].includes(value)) item.classList.add("badge-pending");
  if (["confirmed", "succeeded", "completed"].includes(value)) item.classList.add("badge-success");
  return item;
}
function section(title, note = "") {
  const item = node("section", "section");
  item.dataset.recordKey = title;
  item.append(node("h3", "", title));
  if (note) item.append(node("p", "muted", note));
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
function usageDetails(usage) {
  const item = node("details", "usage-details");
  item.dataset.recordKey = "usage";
  item.append(node("summary", "", `Token ${compactTokens(usage?.total_tokens)}${usage?.coverage?.complete === false ? " \xb7 \u90e8\u5206\u7edf\u8ba1" : ""}`));
  lazyBody(item, () => item.append(SessionCharts.usage(usage)));
  return item;
}
function personaName(persona) { return persona?.name || "人格未记录"; }
function selectedBundle() { return { inspection: state.inspection, events: state.events, revision: state.inspectionRevision, activity: state.inspectedActivity }; }
function eventByRef(ref, bundle = selectedBundle()) { return bundle.events.find((event) => event.event_ref === ref); }
function eventTitle(event) { return event?.title || event?.tool || label(event?.event_type); }
function eventPreview(event) { return typeof event?.preview === "string" ? event.preview : event?.preview?.text; }
function eventButton(ref, title, path = "", bundle = selectedBundle()) {
  const item = button(title, () => openPayload(ref, title, path, bundle));
  item.dataset.focusKey = `${ref}|${path}|${title}`;
  item.disabled = !ref;
  if (!ref) item.title = "本轮未记录对应负载";
  return item;
}

const actualOutcomeLabels = {
  silent: "\u81ea\u4e3b\u6c89\u9ed8", refusal: "\u5df2\u9001\u8fbe\u62d2\u7edd", media_only: "\u4ec5\u5a92\u4f53", text: "\u6587\u5b57\u56de\u590d", mixed: "\u6587\u5b57\u4e0e\u5a92\u4f53", unknown: "\u56de\u5e94\u9001\u8fbe\u672a\u8bb0\u5f55",
};
function affectNumber(value) {
  return typeof value === "number" && Number.isFinite(value) ? value.toLocaleString(undefined, { maximumFractionDigits: 2 }) : "\u672a\u8bb0\u5f55";
}
function evaluationStatus(value) {
  return ({ pending: "\u8bc4\u4f30\u6392\u961f\u4e2d", running: "\u8bc4\u4f30\u8fd0\u884c\u4e2d", succeeded: "\u8bc4\u4f30\u5df2\u5b8c\u6210", failed: "\u8bc4\u4f30\u5931\u8d25" })[value] || label(value);
}
function outcomeLabel(decision, turnStatus) {
  if (decision?.actual_outcome === "silent" && turnStatus !== "silent") return actualOutcomeLabels.unknown;
  if (decision) return actualOutcomeLabels[decision.actual_outcome] || actualOutcomeLabels.unknown;
  return "\u81ea\u4e3b\u56de\u5e94\u672a\u8bb0\u5f55";
}
function affectIndicators(view, turnStatus) {
  const row = node("div", "affect-indicators");
  if (view.response_decision) row.append(node("span", "badge", outcomeLabel(view.response_decision, turnStatus)));
  else if (view.engagement) row.append(node("span", "badge", `\u5386\u53f2\u610f\u5411\uff1a${view.engagement.level_label || "\u672a\u8bb0\u5f55"}`));
  const evaluation = view.relationship_evaluation;
  if (evaluation) {
    const indicator = badge(evaluation.status);
    indicator.textContent = evaluationStatus(evaluation.status);
    row.append(indicator);
    const count = evaluation.evidence_count ?? evaluation.evidence_turn_ids?.length;
    if (count > 1) row.append(node("span", "badge", `${count} \u8f6e\u5408\u5e76\u6279\u6b21`));
  }
  return row;
}
async function selectEvidenceTurn(evidence) {
  if (!evidence?.turn_ref) return;
  for (const id of ["session-dialog", "native-dialog"]) if ($(id).open) $(id).close();
  selectTab($("tab-io"));
  if (await activity.reveal(evidence.turn_ref)) return;
  await openNativeEvidence(evidence.turn_ref);
}
function evidenceLinks(ids, recordKey) {
  const row = node("div", "actions evidence-links");
  for (const id of ids || []) {
    const evidence = state.inspection.evidence_turns?.find((turn) => turn.turn_id === id);
    const link = button(evidence ? `\u67e5\u770b\u8bc1\u636e #${id}` : `\u8bc1\u636e #${id}\uff08\u4e0d\u53ef\u7528\uff09`, () => selectEvidenceTurn(evidence));
    link.dataset.focusKey = `${recordKey}:evidence:${id}`;
    link.disabled = !evidence;
    row.append(link);
  }
  if (!ids?.length) row.append(node("p", "muted", "\u672a\u8bb0\u5f55\u8bc1\u636e\u5f15\u7528"));
  return row;
}
function emotionSnapshot(snapshot, title, key) {
  const panel = node("div", "emotion-snapshot");
  panel.append(node("h4", "", title));
  const emotions = snapshot?.emotions;
  if (!Array.isArray(emotions)) panel.append(node("p", "muted", "\u60c5\u7eea\u672a\u8bb0\u5f55"));
  else if (!emotions.length) panel.append(node("p", "muted", "\u5df2\u8bb0\u5f55\uff1a\u65e0\u6d3b\u8dc3\u60c5\u7eea"));
  for (const [index, emotion] of (emotions || []).entries()) {
    const item = node("div", "emotion-entry");
    item.append(node("strong", "", `${emotion.name || "\u672a\u547d\u540d"} \u00b7 ${affectNumber(emotion.intensity)}`));
    item.append(node("p", "", emotion.cause ?? "\u539f\u56e0\u672a\u8bb0\u5f55"));
    const evidence = disclosure("\u60c5\u7eea\u8bc1\u636e\u4e0e\u65f6\u95f4", "", "emotion-evidence");
    evidence.item.dataset.detailKey = `${key}:emotion:${index}`;
    lazyBody(evidence.item, () => {
    evidence.content.append(evidenceLinks(emotion.evidence_turn_ids, `${key}:emotion:${index}`));
    const updated = typeof emotion.updated_at === "number" ? new Date(emotion.updated_at * 1000) : null;
    evidence.content.append(node("p", "muted", `\u66f4\u65b0\u65f6\u95f4\uff1a${updated && Number.isFinite(updated.getTime()) ? updated.toLocaleString() : "\u672a\u8bb0\u5f55"}`));
    });
    item.append(evidence.item);
    panel.append(item);
  }
  return panel;
}
function snapshotDescription(snapshot, title) {
  const panel = node("div", "snapshot-description");
  panel.append(node("h4", "", title));
  panel.append(node("p", "", snapshot?.description ?? "\u5173\u7cfb\u63cf\u8ff0\u672a\u8bb0\u5f55"));
  panel.append(node("p", "", `\u5370\u8c61\uff1a${snapshot?.impression ?? "\u672a\u8bb0\u5f55"}`));
  panel.append(node("p", "muted", `\u7248\u672c ${affectNumber(snapshot?.version)} \u00b7 ${date(snapshot?.updated_at)}`));
  return panel;
}
function relationshipPanel() {
  const view = state.inspection;
  const panel = section("\u5173\u7cfb\u4e0e\u60c5\u7eea");
  panel.classList.add("relationship-panel");
  panel.dataset.recordKey = "relationship";
  panel.append(affectIndicators(view, view.turn.status));
  const snapshot = view.relationship;
  const evaluation = view.relationship_evaluation;
  const evaluated = evaluation?.status === "succeeded";
  if (snapshot || evaluated) {
    panel.append(SessionCharts.relationship(evaluated ? evaluation.after?.axes : snapshot?.axes, evaluated ? evaluation.before?.axes || {} : null));
  } else panel.append(node("p", "empty", "\u5173\u7cfb\u5feb\u7167\u672a\u8bb0\u5f55"));
  const count = evaluation?.evidence_turn_ids?.length || 0;
  if (count > 1) panel.append(node("p", "batch-notice", `${count} \u8f6e\u5408\u5e76\u8bc4\u4f30 \xb7 \u975e\u672c\u8f6e\u72ec\u7acb\u8d21\u732e`));
  if (evaluation?.error) panel.append(node("p", "error", evaluation.error));
  if (!evaluation) panel.append(node("p", "muted", "\u5c1a\u65e0\u8bc4\u4f30\u8bb0\u5f55"));
  const shown = evaluated ? evaluation.after : snapshot;
  if (shown) {
    const impression = disclosure("\u5173\u7cfb\u5370\u8c61\u4e0e\u60c5\u7eea", (shown.emotions || []).map((emotion) => emotion.name).join(" \xb7 "));
    impression.item.dataset.detailKey = "affect-details";
    lazyBody(impression.item, () => {
    impression.content.append(snapshotDescription(shown, evaluated ? "\u8bc4\u4f30\u540e\u5370\u8c61" : "\u751f\u6210\u524d\u5370\u8c61"));
    const feelings = node("div", "affect-comparison");
    if (evaluated) feelings.append(emotionSnapshot(evaluation.before, "\u8bc4\u4f30\u524d\u60c5\u7eea", "before"));
    feelings.append(emotionSnapshot(shown, evaluated ? "\u8bc4\u4f30\u540e\u60c5\u7eea" : "\u751f\u6210\u65f6\u60c5\u7eea", "after"));
    impression.content.append(feelings);
    });
    panel.append(impression.item);
  }
  if (evaluation || snapshot) {
    const evidence = disclosure("\u8bc1\u636e\u4e0e\u539f\u59cb\u8bb0\u5f55", count ? `${count} \u8f6e\u8bc1\u636e` : "");
    evidence.item.dataset.detailKey = "evaluation-evidence";
    lazyBody(evidence.item, () => {
    if (evaluation) {
      evidence.content.append(evidenceLinks(evaluation.evidence_turn_ids, evaluation.event_ref));
      evidence.content.append(node("p", "muted", `\u8bc4\u4f30\u6a21\u578b ${evaluation.model || "\u672a\u8bb0\u5f55"} \xb7 ${date(evaluation.finished_at)}`), eventButton(evaluation.event_ref, "\u5b8c\u6574\u8bc4\u4f30\u8bb0\u5f55"));
    }
    const generation = state.events.find((event) => event.event_type === "persona_state");
    if (generation) evidence.content.append(eventButton(generation.event_ref, "\u751f\u6210\u65f6\u5feb\u7167", "relationship"));
    });
    panel.append(evidence.item);
  }
  const legacy = state.events.find((event) => event.event_type === "persona_state");
  if (!snapshot && !evaluated && legacy?.persona?.relation?.length) {
    const old = disclosure("\u5386\u53f2\u5173\u7cfb\u8bb0\u5f55");
    old.item.dataset.detailKey = "legacy-relation";
    lazyBody(old.item, () => {
    for (const row of legacy.persona.relation) old.content.append(node("p", "", `${row.label}\uff1a${row.value}`));
    old.content.append(eventButton(legacy.event_ref, "\u5b8c\u6574\u5386\u53f2\u5feb\u7167"));
    });
    panel.append(old.item);
  }
  if (view.engagement) {
    const history = disclosure("\u5386\u53f2\u56de\u5e94\u610f\u5411", view.engagement.level_label || "");
    history.item.dataset.detailKey = "legacy-engagement";
    lazyBody(history.item, () => {
    history.content.append(node("p", "", view.engagement.tone || ""));
    const event = state.events.find((item) => item.event_type === "engagement_decision");
    history.content.append(eventButton(event?.event_ref, "\u5b8c\u6574\u5386\u53f2\u610f\u5411"));
    });
    panel.append(history.item);
  }
  return panel;
}

async function loadScopes(cursor = state.scopeCursor, direction = "refresh") {
  const generation = ++state.scopeLoad;
  status("正在同步…");
  const query = new URLSearchParams({ limit: "40", ...(cursor ? { cursor } : {}) });
  const result = await request(`/scopes?${query}`);
  if (generation !== state.scopeLoad) return;
  if (direction === "next") state.scopePrevious.push(state.scopeCursor);
  else if (direction === "previous") state.scopePrevious.pop();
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
    state.sessions = []; state.session = null; state.channel = null;
    state.sessionCursor = ""; state.sessionNext = null; state.sessionPrevious = [];
    ++state.channelLoad;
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
  $("session-previous").disabled = !state.sessionPrevious.length || state.sessionLoading;
  $("session-next").disabled = !state.sessionNext || state.sessionLoading;
  $("session-page").textContent = `第 ${state.sessionPrevious.length + 1} 页`;
}
function renderScope() {
  const scope = state.scope;
  $("scope-meta").replaceChildren();
  $("session-title").textContent = scope?.channel_name || scope?.display_name || "\u9891\u9053\u4fe1\u606f";
  if (scope) {
    $("scope-meta").append(node("p", "", `${scope.platform || ""}${scope.persona ? ` · 当前 ${personaName(scope.persona)}` : ""}`));
    $("scope-meta").append(rawDetails("范围标识", { channel_id: scope.channel_id, scope_ref: scope.scope_ref }));
  }
  const active = Boolean(scope) && state.session?.status === "active" && (state.session?.purpose || "chat") === "chat";
  $("new-session-button").disabled = !active || state.actionBusy;
  $("rollover-button").disabled = !active || state.actionBusy;
  $("hard-reset-button").disabled = !scope || state.actionBusy;
}
function renderChannelOverview() {
  const target = $("scope-overview");
  const opened = new Set([...target.querySelectorAll("details[open]")].map((item) => item.dataset.detailKey));
  const focused = target.contains(document.activeElement) && document.activeElement.tagName === "SUMMARY"
    ? document.activeElement.parentElement.dataset.detailKey : null;
  const modal = document.querySelector("#session-dialog .modal-body");
  const scroll = modal.scrollTop;
  target.replaceChildren();
  if (state.channelError) target.append(node("p", "error", state.channelError));
  if (state.channel) target.append(companionRenderer.overview(state.channel));
  else if (state.channelLoading) target.append(node("p", "muted", "\u6b63\u5728\u8bfb\u53d6\u9891\u9053\u72b6\u6001\u2026"));
  for (const item of target.querySelectorAll("details")) {
    item.open = opened.has(item.dataset.detailKey);
    if (focused && focused === item.dataset.detailKey) item.querySelector("summary")?.focus({ preventScroll: true });
  }
  modal.scrollTop = scroll;
}
async function loadChannelOverview() {
  const scope = state.scope;
  const generation = ++state.channelLoad;
  state.channelLoading = Boolean(scope);
  state.channelError = "";
  if (!scope) state.channel = null;
  renderChannelOverview();
  if (!scope) return;
  try {
    const result = await request(`/scopes/${encodeURIComponent(scope.scope_ref)}/companion`);
    if (generation === state.channelLoad && scope === state.scope) state.channel = result.item;
  } catch (error) {
    if (generation === state.channelLoad && scope === state.scope && error?.name !== "AbortError") state.channelError = error.message;
  } finally {
    if (generation === state.channelLoad && scope === state.scope) {
      state.channelLoading = false; renderChannelOverview(); startPolling();
    }
  }
}
async function openNativeEvidence(turnRef) {
  evidenceController?.abort();
  const previous = $("native-dialog").dataset.turnRef;
  if (previous) activity.pin(previous, false);
  $("native-dialog").dataset.turnRef = turnRef; activity.pin(turnRef, true);
  const controller = new AbortController();
  evidenceController = controller;
  $("native-title").textContent = "\u539f\u751f\u8f6e\u6b21\u8bc1\u636e";
  $("native-body").replaceChildren(node("p", "muted", "\u6b63\u5728\u8bfb\u53d6\u2026"));
  if (!$("native-dialog").open) $("native-dialog").showModal();
  try {
    const bundle = await activity.bundle(turnRef, controller.signal);
    if (controller.signal.aborted) return;
    $("native-body").replaceChildren(renderNativeFlow(bundle, { includeReview: false }));
    const choose = button("\u68c0\u67e5\u4e0a\u4e0b\u6587\u4e0e\u5173\u7cfb", () => {
      inspectBundle(bundle); $("native-dialog").close(); selectTab($("tab-context"));
    });
    $("native-body").prepend(choose, node("p", "muted", bundle.inspection.turn.turn_ref));
  } catch (error) {
    if (error?.name !== "AbortError") $("native-body").replaceChildren(node("p", "error", error.message), button("\u91cd\u8bd5", () => openNativeEvidence(turnRef)));
  }
}

async function loadSessions(preferredRef = "", cursor = state.sessionCursor, direction = "refresh") {
  stopPolling();
  const generation = ++state.sessionLoad;
  const scope = state.scope;
  const query = new URLSearchParams({ limit: "40", purpose: "chat", ...(cursor ? { cursor } : {}) });
  const result = scope ? await request(`/scopes/${encodeURIComponent(scope.scope_ref)}/sessions?${query}`) : { items: [] };
  if (generation !== state.sessionLoad || scope !== state.scope) return false;
  if (direction === "next") state.sessionPrevious.push(state.sessionCursor);
  else if (direction === "previous") state.sessionPrevious.pop();
  else if (direction === "reset") state.sessionPrevious = [];
  state.sessionCursor = cursor || ""; state.sessionNext = result.next_cursor || null;
  state.sessions = (result.items || []).filter((item) => (item.purpose || "chat") === "chat" && !item.reminder_task_ref);
  const selected = state.sessions.find((item) => item.session_ref === preferredRef)
    || state.sessions.find((item) => item.status === "active") || state.sessions[0] || null;
  renderNavigationControls();
  if (selected && selected.session_ref === state.session?.session_ref) {
    state.session = selected;
    const navigation = state.navigation;
    const [detail] = await Promise.all([request(`/sessions/${encodeURIComponent(selected.session_ref)}`), activity.refresh()]);
    if (navigation !== state.navigation || scope !== state.scope) return false;
    state.detail = detail.item;
    refreshPanels(); startPolling(); return true;
  }
  return selectSession(selected);
}
function renderSessions() { $("session-count").textContent = `(${state.sessions.length})`; }
async function selectSession(session) {
  if (session && session.session_ref === state.session?.session_ref && state.detail) {
    $("sessions-workspace").dataset.view = "detail";
    activity.setActive($("tab-io").getAttribute("aria-selected") === "true"); startPolling();
    return true;
  }
  stopPolling();
  ++state.sessionLoad;
  const generation = beginNavigation();
  state.session = session;
  state.detail = null; state.turn = null; state.inspection = null; state.inspectedActivity = null; state.events = [];
  state.inspectionRevision = null;
  for (const id of ["timeline-view", "context-view", "relationship-view", "turn-overview"]) { $(id).replaceChildren(); delete $(id).dataset.revision; }
  state.sessionLoading = Boolean(session);
  state.tabScroll = {};
  delete document.querySelector(".inspector").dataset.activeTab;
  $("sessions-workspace").dataset.view = session ? "detail" : "list";
  selectTab($("tab-io"));
  renderSessions(); renderScope(); renderSession(); renderTurns(); renderWorkspace();
  const feed = activity.open($("io-view"), session);
  if (!session) { await feed; return true; }
  try {
    const [detail] = await Promise.all([request(`/sessions/${encodeURIComponent(session.session_ref)}`), feed]);
    if (generation !== state.navigation) return false;
    state.detail = detail.item;
    renderSession(); renderWorkspace();
    return true;
  } finally {
    if (generation === state.navigation) { state.sessionLoading = false; renderTurns(); startPolling(); }
  }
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
  const context = disclosure("\u4e0a\u4e0b\u6587\u4e0e\u4f1a\u8bdd\u4ea4\u63a5", detail.model || "\u6a21\u578b\u672a\u8bb0\u5f55");
  lazyBody(context.item, () => {
  context.content.append(SessionContent.value(detail.context ?? "\u4e0a\u4e0b\u6587\u672a\u8bb0\u5f55"));
  if (detail.handoff && Object.keys(detail.handoff).length) context.content.append(SessionContent.value(detail.handoff));
  });
  container.append(context.item);
  const anchors = disclosure("\u56fa\u5b9a\u4e8b\u4ef6", `${detail.anchors?.length || 0} \u9879`);
  lazyBody(anchors.item, () => {
  for (const anchor of detail.anchors || []) {
    const row = node("div", "anchor-row");
    row.append(eventButton(anchor.event_ref, anchor.label || "\u56fa\u5b9a\u4e8b\u4ef6"), button("\u53d6\u6d88\u56fa\u5b9a", () => confirmUnpin(anchor)));
    anchors.content.append(row);
  }
  if (!detail.anchors?.length) anchors.content.append(node("p", "muted", "\u6682\u65e0\u56fa\u5b9a\u4e8b\u4ef6"));
  });
  container.append(anchors.item, rawDetails("\u539f\u59cb\u4f1a\u8bdd\u6570\u636e", detail));
}
function inspectBundle(bundle) {
  if (!bundle?.inspection?.turn) return;
  const revision = bundle.activity?.revision ?? bundle.revision;
  const same = state.turn?.turn_ref === bundle.inspection.turn.turn_ref && state.inspectionRevision === revision;
  state.inspection = bundle.inspection; state.inspectedActivity = bundle.activity || null;
  state.events = bundle.events || []; state.turn = bundle.inspection.turn; state.inspectionRevision = revision;
  activity.select(state.turn.turn_ref);
  if (!same) refreshPanels();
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
  const result = await request(`/turns/${encodeURIComponent(turnRef)}/bundle`, options);
  return { inspection: result.inspection, events: result.events || [], revision: result.revision };
}
function renderOverview(inspection) {
  const target = $("turn-overview");
  const overview = node("section", "overview-section");
  const statusLine = node("div", "overview-status");
  const reflection = inspection.turn.purpose === "companion_reflection";
  statusLine.append(badge(inspection.turn.status), node("span", "", reflection ? "\u6a21\u578b\u8f6e\u6b21" : purposeLabel(inspection.turn.purpose || "chat")));
  overview.append(statusLine);
  const facts = node("dl", "fields overview-facts");
  const models = [...new Set((inspection.model_calls || []).map((call) => call.model).filter(Boolean))];
  const confirmed = (inspection.outputs || []).filter((output) => output.source === "message_delivery");
  const destination = state.inspectedActivity?.destination || state.inspectedActivity?.reminder?.destination;
  const channel = destination?.is_source_scope === false
    ? destination.type === "dm" ? `\u79c1\u804a ${destination.platform_user_id || ""}\uff08\u975e\u672c\u9891\u9053\uff09` : `\u5176\u4ed6\u9891\u9053 ${destination.channel_id || ""}`
    : state.scope?.channel_name || state.scope?.display_name || "\u672a\u8bb0\u5f55";
  for (const [title, value, explanation] of [
    ["\u9891\u9053 / \u76ee\u7684\u5730", channel],
    ["\u65f6\u95f4", date(inspection.turn.created_at)],
    ["\u6a21\u578b", models.join(" / ") || inspection.turn.model || "\u672a\u8bb0\u5f55"],
    ["\u89d2\u8272", personaName(inspection.persona)],
    ...(!reflection ? [["\u9996\u6761\u56de\u590d", confirmed.length ? duration(confirmed[0].duration_ms) : "\u672a\u8bb0\u5f55", "\u5df2\u8bb0\u5f55\u7684\u5904\u7406\u8d77\u70b9\u5230\u9996\u6761\u786e\u8ba4\u56de\u6267\uff1b\u4e0d\u542b\u672a\u8bb0\u5f55\u7684\u65e9\u671f\u6392\u961f"]] : []),
    ["\u8017\u65f6", compactDuration(inspection.turn), turnDuration(inspection.turn)],
    ...(!reflection ? [["\u5de5\u5177", `${number(inspection.turn.tool_call_count)} \u6b21`]] : []),
  ]) {
    const detail = node("dd", "", value);
    if (explanation) detail.title = explanation;
    facts.append(node("dt", "", title), detail);
  }
  overview.append(facts, usageDetails(inspection.usage));
  const more = node("details", "overview-more");
  more.dataset.detailKey = "overview-more";
  more.append(node("summary", "", "\u66f4\u591a\u4fe1\u606f"));
  const counts = node("dl", "fields overview-facts");
  const rootSpeaker = inspection.turn.trigger_kind && inspection.turn.trigger_kind !== "message"
    ? "\u5bbf\u4e3b\u89e6\u53d1" : inspection.turn.user_name || "\u672a\u8bb0\u5f55";
  for (const [title, value] of [
    ["\u6839\u8f93\u5165\u4f5c\u8005", rootSpeaker],
    ["\u5df2\u5e94\u7528\u8f93\u5165", `${number(inspection.turn.input_count)} \u6761`],
    ["\u6a21\u578b\u8bf7\u6c42", `${number(inspection.turn.model_call_count)} \u6b21`],
    ["\u786e\u8ba4\u56de\u590d", confirmed.length ? `${confirmed.length} \u6761` : "\u65e0\u786e\u8ba4\u8bb0\u5f55"],
  ]) counts.append(node("dt", "", title), node("dd", "", value));
  more.append(counts, node("p", "muted", turnDuration(inspection.turn)));
  const replacements = state.events.filter((event) => event.event_type === "steer_checkpoint"
    && event.details?.some((detail) => detail.label === "status" && detail.value === "candidate_replaced")).length;
  more.append(node("p", "muted", replacements
    ? `\u5df2\u8bb0\u5f55 ${replacements} \u6b21\u5019\u9009\u66ff\u6362`
    : "\u672a\u89c1\u5019\u9009\u66ff\u6362\u8bb0\u5f55"));
  more.append(rawDetails("\u8f6e\u6b21\u539f\u59cb\u6570\u636e", inspection.turn));
  overview.append(more);
  target.replaceChildren(overview);
}
function renderWorkspace() {
  const header = $("turn-header");
  header.replaceChildren(node("h2", "", state.session ? `会话 #${state.session.sequence}` : "对话记录"));
  $("tab-io").textContent = "对话记录";
  $("collapse-details-button").disabled = !state.session;
  $("overview-toggle").disabled = !state.inspection;
  const selectedTab = tabs.find((tab) => tab.getAttribute("aria-selected") === "true") || $("tab-io");
  $("inspection-label").textContent = selectedTab.textContent;
  if (state.inspection) header.append(node("p", "turn-identifier", `检查轮次 ${state.turn.turn_ref}`));
  renderActivePanel();
  if (document.querySelector(".inspector").dataset.overviewOpen === "true") renderActiveOverview();
}
function renderActiveOverview() {
  const target = $("turn-overview");
  const revision = `${state.turn?.turn_ref || ""}:${state.inspectionRevision ?? ""}`;
  if (target.dataset.revision === revision) return;
  if (state.inspection) renderOverview(state.inspection); else target.replaceChildren();
  target.dataset.revision = revision;
}
function renderActivePanel() {
  const tab = tabs.find((item) => item.getAttribute("aria-selected") === "true") || $("tab-io");
  if (tab.dataset.tab === "io") return;
  const target = $(`${tab.dataset.tab}-view`);
  const revision = `${state.turn?.turn_ref || ""}:${state.inspectionRevision ?? ""}`;
  if (target.dataset.revision === revision) return;
  if (!state.inspection) empty(target, "请在对话中选择要检查的轮次。");
  else if (tab.dataset.tab === "timeline") renderTimeline();
  else if (tab.dataset.tab === "context") renderContext();
  else target.replaceChildren(relationshipPanel());
  target.dataset.revision = revision;
}
function callPanel(title, preview, ref, { path = "", mode = "result", folded = false, bundle = selectedBundle() } = {}) {
  const panel = node(folded ? "details" : "div", "call-panel");
  if (folded) panel.dataset.detailKey = "request-messages";
  const heading = node(folded ? "summary" : "div", "call-panel-heading");
  heading.append(node("h4", "", title), eventButton(ref, "\u5b8c\u6574\u8bb0\u5f55", path, bundle));
  panel.append(heading);
  const render = () => {
    const display = preview?.kind === "messages" ? preview.items : preview?.kind === "value" ? preview.value : preview;
    const value = !ref ? "本轮未记录" : display ?? "摘要未记录";
    const body = SessionContent.invocation(value, mode); body.dataset.detailKey = title;
    panel.append(body);
    if (preview?.truncated) panel.append(node("p", "partial-notice", "摘要已截断"));
  };
  if (folded) lazyBody(panel, render); else render();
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
function modelCard(call, index, bundle = selectedBundle()) {
  const { item, summary, content } = disclosure(call.model || `\u6a21\u578b\u8bf7\u6c42 ${index + 1}`, "", "record-card model-record");
  summary.prepend(traceIcon("model"));
  item.dataset.recordKey = `model:${call.request_id || call.request_event_ref || call.response_event_ref || index}`;
  item.dataset.detailKey = "record";
  const meta = node("span", "record-meta");
  if (call.status !== "succeeded") meta.append(badge(call.status));
  meta.append(node("span", "record-duration", duration(call.duration_ms)));
  if (call.usage) meta.append(node("span", "record-usage", `\u2191${compactTokens(call.usage.input_tokens)} \u2193${compactTokens(call.usage.output_tokens)}`));
  summary.append(meta);
  lazyBody(item, () => {
  content.append(
    callPanel("\u6a21\u578b\u8f93\u51fa", call.output_display ?? call.output_preview, call.response_event_ref, { mode: "model", bundle }),
    callPanel("\u8bf7\u6c42\u6d88\u606f", call.input_display ?? call.input_preview, call.request_event_ref, { mode: "model", folded: true, bundle }),
    rawDetails("\u8bf7\u6c42\u4fe1\u606f", { request_id: call.request_id, request_event_ref: call.request_event_ref, response_event_ref: call.response_event_ref, attempt: call.attempt, capture_status: call.capture_status, usage: call.usage }),
  );
  });
  return item;
}
function toolCard(call, index, includeDeliveries = true, bundle = selectedBundle()) {
  const deliveries = call.deliveries || [];
  const { item, summary, content } = disclosure(call.tool_name || "\u5de5\u5177\u540d\u672a\u8bb0\u5f55", "", "record-card tool-record");
  summary.prepend(traceIcon("tool"));
  item.dataset.recordKey = `tool:${call.execution_ref || call.call_event_ref || call.result_event_ref || index}`;
  item.dataset.detailKey = "record";
  const meta = node("span", "record-meta");
  if (call.status !== "succeeded") meta.append(badge(call.status));
  meta.append(node("span", "record-duration", duration(call.duration_ms)));
  summary.append(meta);
  lazyBody(item, () => {
  const coverage = messageTimelineCoverage(bundle.activity?.turn || bundle.inspection?.turn);
  if (includeDeliveries && !coverage.outgoing) for (const delivery of deliveries) {
    if (!coverage.outgoingRefs?.includes(delivery.event_ref)) content.append(deliveryCard(delivery, `tool-delivery:${delivery.event_ref}`, bundle));
  }
  if (call.delivery_source === "legacy_incomplete") content.append(node("p", "muted", "\u65e7\u8bb0\u5f55\u7f3a\u5c11\u72ec\u7acb\u9001\u8fbe\u51ed\u636e"));
  const panels = node("div", "call-panels");
  const argumentsPanel = callPanel("\u53c2\u6570", call.arguments_display ?? call.arguments_preview, call.call_event_ref, { path: call.arguments_path || "", mode: "arguments", bundle });
  const resultPanel = callPanel("\u7ed3\u679c", call.result_display ?? call.result_preview, call.result_event_ref, { path: call.result_path || "", bundle });
  if (!["complete", "captured"].includes(call.arguments_capture_status)) argumentsPanel.append(node("p", "muted", label(call.arguments_capture_status || "not_recorded")));
  if (!["complete", "captured"].includes(call.result_capture_status)) resultPanel.append(node("p", "muted", label(call.result_capture_status || "not_recorded")));
  panels.append(argumentsPanel, resultPanel);
  content.append(panels);
  if (call.images?.length) content.append(node("h4", "", "\u5de5\u5177\u9644\u4ef6"));
  appendImages(content, { event_ref: call.result_event_ref, images: call.images });
  content.append(rawDetails("\u6267\u884c\u8bb0\u5f55", { effect: call.effect, evidence: call.evidence, execution_ref: call.execution_ref, call_event_ref: call.call_event_ref, result_event_ref: call.result_event_ref }));
  });
  return item;
}
function timelineCalls(includeDeliveries = true, bundle = selectedBundle()) {
  return [
    ...(bundle.inspection.model_calls || []).map((call, index) => ({ ref: call.request_event_ref || call.response_event_ref, card: () => modelCard(call, index, bundle) })),
    ...(bundle.inspection.tool_calls || []).map((call, index) => ({ ref: call.call_event_ref || call.result_event_ref, tool: call, card: () => toolCard(call, index, includeDeliveries, bundle) })),
  ].map((entry) => ({ ...entry, sequence: eventByRef(entry.ref, bundle)?.sequence }));
}
function renderTimeline() {
  const target = $("timeline-view");
  target.replaceChildren();
  const inspection = state.inspection;
  const calls = timelineCalls().sort((a, b) => (a.sequence ?? Infinity) - (b.sequence ?? Infinity));
  const overview = node("div", "timeline-overview");
  overview.append(node("h3", "", "\u6267\u884c\u987a\u5e8f"), node("p", "muted", `${number(inspection.turn.model_call_count)} \u6b21\u8bf7\u6c42 \xb7 ${number(inspection.turn.tool_call_count)} \u6b21\u5de5\u5177\u8c03\u7528`));
  target.append(overview);
  if (!calls.length) target.append(node("p", "empty", "\u672c\u8f6e\u672a\u8bb0\u5f55\u6a21\u578b\u8bf7\u6c42\u6216\u5de5\u5177\u8c03\u7528"));
  for (const call of calls) target.append(call.card());
  const audit = node("details", "audit-list");
  audit.append(node("summary", "", `原始审计事件（${state.events.length}）`));
  lazyBody(audit, () => {
  for (const event of state.events) {
    const row = node("div", "audit-row");
    row.append(eventButton(event.event_ref, eventTitle(event)), badge(event.status || event.effect), node("span", "muted", date(event.created_at)));
    audit.append(row);
  }
  });
  target.append(audit);
}
function renderContext() {
  const target = $("context-view");
  target.replaceChildren();
  const context = state.inspection.context;
  if (!context?.captured) return empty(target, "\u672c\u8f6e\u672a\u8bb0\u5f55\u4e0a\u4e0b\u6587\u6ce8\u5165\u5feb\u7167");
  const ref = context.event_ref;
  const overview = section("\u672c\u8f6e\u4e0a\u4e0b\u6587");
  const links = node("div", "actions snapshot-links");
  for (const [path, title] of [["persona", "本轮人格快照"], ["system", "完整系统指令"], ["messages", "实际选中消息"], ["", "完整快照"]]) links.append(eventButton(ref, title, path));
  overview.append(node("p", "", `${personaName(state.inspection.persona)} · ${label(context.capture_status || "not_recorded")}`), links);
  target.append(overview);
  const budgets = disclosure("\u4e0a\u4e0b\u6587\u9884\u7b97");
  lazyBody(budgets.item, () => {
  const values = context.budgets;
  if (values && Object.keys(values).length) {
    const list = node("dl", "fields");
    for (const [key, value] of Object.entries(values)) {
      const cell = node("dd", "", key.endsWith("tokens") ? compactTokens(value) : text(value));
      if (key.endsWith("tokens")) cell.title = `${number(value)} Token`;
      list.append(node("dt", "", label(key)), cell);
    }
    budgets.content.append(list);
  } else budgets.content.append(node("p", "muted", "本轮未记录"));
  budgets.content.append(eventButton(ref, "预算原始记录", "budgets"));
  });
  target.append(budgets.item);
  const selection = disclosure("\u5386\u53f2\u9009\u62e9");
  lazyBody(selection.item, () => selection.content.append(SessionContent.value(context.selection ?? "未记录"), eventButton(ref, "完整选择记录", "selection")));
  target.append(selection.item);
  const blockCount = Array.isArray(context.blocks) ? `${context.blocks.length} 个命名块` : "命名块未记录";
  const blocks = disclosure("注入内容", blockCount);
  lazyBody(blocks.item, () => {
  if (!Array.isArray(context.blocks)) blocks.content.append(node("p", "muted", "本轮未记录命名块"));
  else if (!context.blocks.length) blocks.content.append(node("p", "muted", "已记录：无命名注入块"));
  else for (const [index, block] of context.blocks.entries()) {
    const row = node("div", "block-row");
    row.append(node("strong", "", label(block.name)), node("span", "muted", `${number(block.chars)} 字符`), eventButton(ref, "查看注入内容", `${block.path || `blocks.${index}`}.content`));
    if (block.preview != null) row.append(node("p", "snippet", short(block.preview)));
    blocks.content.append(row);
  }
  blocks.content.append(eventButton(ref, "全部注入块", "blocks"));
  });
  target.append(blocks.item);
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
    consumer.caption.textContent = "点击读取图片";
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
  const caption = node("span", "muted", short(title, 40));
  thumb.append(img, caption); thumb.title = title; thumb.dataset.focusKey = `image:${path}`;
  attachmentConsumers.set(thumb, { path, title, description, img, caption, entry: null, visible: false, wantPreview: false });
  attachmentThumbs.add(thumb); attachmentVisibility.observe(thumb);
  img.addEventListener("error", () => { img.removeAttribute("src"); caption.textContent = "图片不可用"; thumb.disabled = true; });
  return thumb;
}
function appendImages(target, event) {
  if (!event?.images?.length || typeof event.event_ref !== "string") return;
  const grid = node("div", "images");
  for (const image of event.images) {
    if (image.status === "unrecorded" || image.status === "unavailable") {
      grid.append(node("span", "image-button muted", image.status === "unavailable" ? "原图不可用" : "图片审计未记录")); continue;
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
    grid.append(attachmentThumbnail(source.pathname.slice(apiBase.length), image.name || image.label || image.meaning || "事件关联图片", image.text || image.meaning || ""));
  }
  target.append(grid);
}
function appendJournalImages(target, record, scopeRef, messageRef) {
  if (!record?.images?.length || typeof messageRef !== "string" || typeof scopeRef !== "string") return;
  const grid = node("div", "images journal-images");
  for (const image of record.images) {
    if (!Number.isInteger(image.index) || image.index < 0) continue;
    if (image.loadable !== true || !Number.isSafeInteger(record.source_revision) || record.source_revision < 1) {
      grid.append(node("span", "image-button muted", "\u56fe\u7247\u4e0d\u53ef\u7528")); continue;
    }
    const path = `/scopes/${encodeURIComponent(scopeRef)}/messages/${encodeURIComponent(messageRef)}/images/${image.index}?revision=${record.source_revision}`;
    grid.append(attachmentThumbnail(path, `\u56fe\u7247 ${image.index + 1}`));
  }
  target.append(grid);
}
function appendActivityImages(target, record, scopeRef, messageRef) {
  const saved = [], native = [];
  for (const image of record?.images || []) {
    // Journal images bind the request to a recorded native message version.
    (Number.isInteger(image.index) && typeof image.loadable === "boolean" ? saved : native).push(image);
  }
  if (saved.length) appendJournalImages(target, { ...record, images: saved }, scopeRef, record.message_ref || messageRef);
  if (native.length) appendMessageImages(target, { ...record, images: native }, record.event_ref);
}
function appendMessageImages(target, record, fallbackRef) {
  const groups = new Map();
  for (const image of record?.images || []) {
    const ref = image.event_ref || record.event_ref || fallbackRef;
    if (!groups.has(ref)) groups.set(ref, []);
    groups.get(ref).push(image);
  }
  for (const [event_ref, images] of groups) appendImages(target, { event_ref, images });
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
function deliveryCard(output, recordKey, bundle = selectedBundle()) {
  const confirmed = output.source === "message_delivery";
  const legacyTool = !confirmed && output.event_type === "tool_result";
  const message = output.message || output;
  const speaker = message.speaker || bundle.inspection.persona?.name || "Bot";
  const role = SessionContent.messageRole(message, "assistant");
  const { item, header, body, menu } = messageRecord(speaker, output.confirmed_at || output.created_at, "delivery-record", recordKey, role);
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
  if (confirmed) {
    menu.append(node("p", "muted", `\u5df2\u786e\u8ba4\u9001\u8fbe \xb7 ${date(output.confirmed_at)}`));
    if (!["captured", "complete"].includes(output.capture_status)) header.insertBefore(badge(output.capture_status || "not_recorded"), header.lastElementChild);
  } else menu.append(node("p", "partial-notice", "\u5386\u53f2\u9001\u8fbe\u51ed\u636e\u672a\u8bb0\u5f55"));
  if (output.event_ref) menu.append(eventButton(output.event_ref, "\u5b8c\u6574\u8bb0\u5f55", "", bundle));
  return item;
}
function inputCard(event, index, steering, bundle = selectedBundle(), host = false) {
  const key = steering ? `input:steer:${steering.sequence}` : `input:${event.event_ref || index}`;
  const role = SessionContent.messageRole(event.message, host ? "system" : "participant");
  const speaker = event.message?.speaker || (host ? "\u5bbf\u4e3b\u89e6\u53d1" : "\u53d1\u8a00\u4eba\u672a\u8bb0\u5f55");
  const { item, header, body, menu } = messageRecord(speaker, steering?.received_at || event.created_at, "input-record", key, role);
  if (steering) {
    if (steering.status !== "applied") header.insertBefore(badge(steering.status), header.lastElementChild);
    const timing = node("div", "event-meta");
    timing.append(badge(steering.status), node("span", "", `\u63a5\u6536 ${date(steering.received_at)}`));
    if (steering.applied_at) timing.append(node("span", "", `\u5e94\u7528 ${date(steering.applied_at)}`));
    if (steering.reason) timing.append(node("span", "", steering.reason));
    menu.append(timing);
  }
  const message = event.message || { content: eventPreview(event) ?? "\u672a\u8bb0\u5f55", mentions: [], truncated: false };
  const rendered = SessionContent.message({ ...message, speaker: null }, {
    renderImages: (target, record) => appendMessageImages(target, record, event.event_ref),
  });
  body.append(rendered);
  if (!Object.hasOwn(message, "images")) appendImages(body, event);
  if (event.event_ref) {
    const fullInput = eventButton(event.event_ref, "\u67e5\u770b\u5b8c\u6574\u8f93\u5165", "content", bundle);
    fullInput.dataset.focusKey = `${key}|content`;
    menu.append(fullInput);
  }
  return item;
}
function renderNativeFlow(bundle, { background = false, includeReview = true, destination = "" } = {}) {
  const { inspection, events } = bundle;
  const turn = inspection.turn;
  const coverage = messageTimelineCoverage(bundle.activity?.turn || turn);
  const flow = node("div", "conversation-flow");
  flow.dataset.recordKey = turn.turn_ref;
  if (destination) flow.append(node("p", "partial-notice", destination));
  const reflection = turn.purpose === "companion_reflection";
  if (reflection && includeReview) flow.append(companionRenderer.review(inspection.companion?.review, inspection.companion?.reflection, bundle));
  const applied = new Set(events.filter((event) => event.event_type === "user_input" && event.steering).map((event) => event.steering.sequence));
  const checkpoints = new Map(events.filter((event) => event.event_type === "steer_checkpoint" && event.steering).map((event) => [event.steering.sequence, event.steering]));
  const inputs = events.filter((event) => event.event_type === "user_input" || (event.event_type === "steer_received" && event.steering && !applied.has(event.steering.sequence)));
  const visibleInputs = coverage.incoming ? [] : inputs.filter((event) => !coverage.incomingRefs?.includes(event.event_ref));
  const rows = reflection ? [] : visibleInputs.map((event, index) => ({
    sequence: event.sequence, kind: "input",
    card: () => inputCard(event, index, event.event_type === "user_input" ? event.steering : checkpoints.get(event.steering?.sequence) || event.steering, bundle, background || (turn.trigger_kind && turn.trigger_kind !== "message")),
  }));
  const outputs = inspection.outputs || [];
  const confirmedRefs = new Set(outputs.filter((output) => output.source === "message_delivery" && output.event_ref).map((output) => output.event_ref));
  for (const entry of timelineCalls(false, bundle)) {
    const tool = entry.tool;
    const representedSend = tool?.status === "succeeded" && /^send_/.test(tool.tool_name || "")
      && tool.deliveries?.some((delivery) => delivery.source === "message_delivery" && confirmedRefs.has(delivery.event_ref));
    if (!representedSend) rows.push({ ...entry, kind: "call" });
  }
  const visibleOutputs = coverage.outgoing ? [] : outputs.filter((output) => !coverage.outgoingRefs?.includes(output.event_ref));
  for (const [index, output] of visibleOutputs.entries()) {
    const event = { ...eventByRef(output.event_ref, bundle), ...output };
    rows.push({ sequence: event.sequence, kind: output.source === "message_delivery" ? "output" : "legacy", card: () => deliveryCard(event, `output:${output.event_ref || index}`, bundle) });
  }
  rows.sort((a, b) => (a.sequence ?? Infinity) - (b.sequence ?? Infinity));
  let unknownOrder = false;
  for (const row of rows) {
    if (row.sequence == null && !unknownOrder) {
      flow.append(node("p", "flow-gap partial-notice", "\u4ee5\u4e0b\u8bb0\u5f55\u7684\u539f\u59cb\u987a\u5e8f\u672a\u77e5"));
      unknownOrder = true;
    }
    if ((row.kind === "input" && (background || (turn.trigger_kind && turn.trigger_kind !== "message"))) || row.kind === "legacy") {
      const panel = disclosure(row.kind === "input" ? "\u5bbf\u4e3b\u89e6\u53d1\u4e0e\u51c6\u5907\u8f93\u5165" : "\u5386\u53f2\u6458\u8981\uff08\u9001\u8fbe\u672a\u77e5\uff09", "", "record-card activity-preparation");
      panel.item.dataset.recordKey = `${turn.turn_ref}:${row.kind}:${row.sequence ?? flow.children.length}`;
      lazyBody(panel.item, () => panel.content.append(row.card()));
      flow.append(panel.item);
    } else flow.append(row.card());
  }
  if (!reflection && !coverage.incoming && !inputs.length) flow.prepend(node("p", "partial-notice", background ? "宿主触发输入未记录" : "用户输入未记录"));
  if (!reflection && !coverage.outgoing && !outputs.some((output) => output.source === "message_delivery")) {
    const message = turn.status === "silent" ? "\u672c\u8f6e\u4e3b\u52a8\u6c89\u9ed8" : turn.status === "running" ? "\u6b63\u5728\u751f\u6210\uff0c\u5c1a\u65e0\u786e\u8ba4\u9001\u8fbe" : "\u65e0\u5df2\u786e\u8ba4\u56de\u590d";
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
    return [item.closest(".view, #session-detail, #turn-header, #turn-overview")?.id, ...records.reverse(),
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

function stopPolling() {
  if (state.pollTimer !== null) clearTimeout(state.pollTimer);
  state.pollTimer = null;
  $("auto-refresh").classList.add("is-hidden");
}
function startPolling() {
  stopPolling();
  if (document.hidden || !pageActive || !state.scope) return;
  $("auto-refresh").classList.remove("is-hidden");
  state.pollTimer = setTimeout(pollActivity, state.turn?.status === "running" ? 3000 : 10000);
}
async function pollActivity() {
  if (state.pollBusy) { startPolling(); return; }
  if (!state.scope || document.hidden || !pageActive) return stopPolling();
  const generation = state.navigation;
  const scope = state.scope;
  state.pollBusy = true;
  try {
    if ($("sessions-workspace").dataset.view === "detail" && state.session) await activity.refresh();
    else {
      const query = new URLSearchParams({ limit: "40", purpose: "chat", ...(state.sessionCursor ? { cursor: state.sessionCursor } : {}) });
      const result = await request(`/scopes/${encodeURIComponent(scope.scope_ref)}/sessions?${query}`);
      if (generation !== state.navigation || scope !== state.scope) return;
      state.sessions = (result.items || []).filter((item) => (item.purpose || "chat") === "chat" && !item.reminder_task_ref);
      state.sessionNext = result.next_cursor || null; renderNavigationControls();
      renderSessions(); renderTurns();
    }
  } catch (error) { showError(error); }
  finally { state.pollBusy = false; if (generation === state.navigation) startPolling(); }
}

function disposePayload() {
  if (state.payload) { state.payload.all = false; state.payload.controller?.abort(); }
  state.payload = null;
}
function openPayload(ref, title, path = "", bundle = selectedBundle()) {
  if (!ref) return;
  disposePayload();
  state.payload = { ref, title, path, bundle, chunks: [], next: 0, total: null, loaded: 0, busy: false, all: false, controller: null, hasPage: false, source: false, digest: null, revision: null, pageStart: 0, rich: false, followTail: true };
  $("payload-title").textContent = title;
  $("payload-path").value = path;
  $("payload-error").textContent = "";
  $("payload-output").textContent = "";
  $("payload-reader").replaceChildren(node("p", "empty", "\u6b63\u5728\u8bfb\u53d6\u2026"));
  setPayloadMode(false);
  $("pin-event-button").textContent = "固定事件";
  $("pin-event-button").disabled = !state.scope || eventByRef(ref, bundle)?.model_visible === false || !bundle.events.some((event) => event.event_ref === ref);
  if (!$("payload-dialog").open) $("payload-dialog").showModal();
  loadPayloadPage().catch(payloadError);
}
function setPayloadMode(source) {
  if (state.payload) state.payload.source = source;
  $("payload-output").hidden = !source;
  $("payload-reader").hidden = source;
  $("payload-reader-button").setAttribute("aria-pressed", String(!source));
  $("payload-source-button").setAttribute("aria-pressed", String(source));
}
function renderPayloadContent(chunk = null) {
  const payload = state.payload;
  if (!payload) return;
  const target = $("payload-reader");
  const output = $("payload-output");
  const end = Math.min(payload.pageStart + 8, payload.chunks.length);
  if (chunk !== null && payload.chunks.length === 1) { target.replaceChildren(); output.replaceChildren(); }
  if (chunk !== null && payload.followTail && !payload.rich) {
    const part = node("pre", "payload-chunk", chunk); part.dataset.chunk = String(payload.chunks.length - 1);
    target.append(part); output.append(document.createTextNode(chunk));
    while (target.childNodes.length > 8) target.firstChild.remove();
    while (output.childNodes.length > 8) output.firstChild.remove();
  } else if (chunk === null) {
    target.replaceChildren(); output.replaceChildren(); payload.rich = false;
    for (let index = payload.pageStart; index < end; ++index) {
      const part = node("pre", "payload-chunk", payload.chunks[index]); part.dataset.chunk = String(index);
      target.append(part); output.append(document.createTextNode(payload.chunks[index]));
    }
  }
  $("payload-page-controls").hidden = payload.chunks.length <= 8;
  $("payload-page-previous").disabled = payload.pageStart === 0;
  $("payload-page-next").disabled = end >= payload.chunks.length;
  $("payload-page-position").textContent = `片段 ${payload.chunks.length ? payload.pageStart + 1 : 0}–${end} / ${payload.chunks.length}`;
}
function renderRichPayload() {
  const payload = state.payload;
  if (!payload?.hasPage || payload.next !== null) return;
  let value = payload.chunks.join("");
  try { value = JSON.parse(value); } catch { /* Saved plain text remains plain text. */ }
  const kind = eventByRef(payload.ref, payload.bundle)?.event_type;
  const mode = ["model_request", "model_response"].includes(kind) ? "model" : kind === "assistant_tool_call" ? "arguments" : "result";
  $("payload-reader").replaceChildren(SessionContent.invocation(value, mode));
  payload.rich = true; setPayloadMode(false);
}
function payloadError(error) {
  if (error?.name !== "AbortError" && state.payload) $("payload-error").textContent = error instanceof Error ? error.message : "读取失败，可重试。";
}
function renderPayloadProgress() {
  const payload = state.payload;
  if (!payload) return;
  const complete = payload.hasPage && payload.next === null;
  $("payload-meta").textContent = `${payload.busy ? "正在读取 · " : ""}${complete ? "完整" : "部分"} · 已加载 ${number(payload.loaded)} / ${number(payload.total)} 字符`;
  $("payload-next-button").disabled = payload.busy || payload.all || complete;
  $("payload-all-button").disabled = payload.busy || payload.all || complete;
  $("payload-stop-button").hidden = !payload.busy && !payload.all;
  $("payload-load-button").disabled = payload.busy || payload.all;
  $("payload-path").disabled = payload.busy || payload.all;
  $("payload-copy-button").disabled = !payload.hasPage;
  $("payload-copy-button").textContent = complete ? "复制完整内容" : "复制已加载（部分）";
  $("payload-rich-button").disabled = !complete || payload.busy;
}
async function loadPayloadPage() {
  const payload = state.payload;
  if (!payload || payload.busy || payload.next === null) return;
  payload.busy = true;
  payload.controller = new AbortController();
  $("payload-error").textContent = "";
  renderPayloadProgress();
  try {
    const offset = payload.next;
    const query = new URLSearchParams({ path: payload.path, offset: String(offset), limit: "16000", ...(payload.digest ? { digest: payload.digest } : {}) });
    const result = await request(`/events/${encodeURIComponent(payload.ref)}/payload?${query}`, { signal: payload.controller.signal });
    if (payload !== state.payload) return;
    const item = result.item;
    if (!["json", "text"].includes(item.format) || item.stored === true) throw new Error("服务器未提供可分页的负载，请升级后端；已加载内容保留。");
    if (item.offset !== offset || (item.next_offset !== null && (!Number.isInteger(item.next_offset) || item.next_offset <= offset))) throw new Error("负载分页位置异常，已停止加载并保留已有内容。");
    if (payload.total !== null && payload.total !== item.total_chars) throw new Error("记录已更新，请重新读取以避免混合不同版本。");
    if (typeof item.digest !== "string" || !item.digest) throw new Error("负载缺少版本摘要，无法安全拼接分页。");
    if (payload.digest && (payload.digest !== item.digest || payload.revision !== item.revision)) throw new Error("记录版本已更新，请重新读取；已有内容未被混合。");
    if (item.format === "json" && (offset !== 0 || item.next_offset !== null)) throw new Error("JSON 分页格式异常。");
    const chunk = item.format === "json" ? JSON.stringify(item.data, null, 2) : item.data;
    if (typeof chunk !== "string") throw new Error("负载文本格式异常。");
    payload.digest = item.digest; payload.revision = item.revision; payload.chunks.push(chunk);
    if (payload.followTail && payload.chunks.length > 8) payload.pageStart = payload.chunks.length - 8;
    payload.next = item.next_offset;
    payload.total = item.total_chars;
    payload.loaded = item.next_offset ?? item.total_chars;
    payload.hasPage = true;
    renderPayloadContent(chunk);
  } finally {
    payload.busy = false;
    if (payload === state.payload) renderPayloadProgress();
  }
}
async function loadAllPayload() {
  const payload = state.payload;
  if (!payload || payload.busy || payload.all) return;
  payload.all = true;
  try {
    while (payload === state.payload && payload.all && payload.next !== null && $("payload-dialog").open) await loadPayloadPage();
  } catch (error) { payloadError(error); }
  finally { payload.all = false; if (payload === state.payload) renderPayloadProgress(); }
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
    message: carry ? "生成交接并关闭当前会话，创建继续会话。" : "关闭当前话题，不携带会话交接。关系、画像、长期记忆和审计记录保留。",
    action: async () => {
      const result = await request(`/scopes/${encodeURIComponent(scope.scope_ref)}/sessions/${encodeURIComponent(session.session_ref)}/rollover`, { method: "POST", body: JSON.stringify({ carry_handoff: carry }) });
      if (state.scope === scope) await loadSessions(result.item.session_ref, "", "reset");
    },
  });
}
function confirmUnpin(anchor) {
  const scope = state.scope;
  if (!scope) return;
  confirmAction({ title: "取消固定", message: "此事件将不再作为固定锚点注入后续上下文，审计记录保留。", action: async () => {
    await request(`/scopes/${encodeURIComponent(scope.scope_ref)}/events/${encodeURIComponent(anchor.event_ref)}/pin`, { method: "DELETE" });
    if (state.scope === scope) await loadSessions(state.session?.session_ref);
  } });
}

const companionRenderer = SessionCompanion.create({ node, button, disclosure, date, number, eventButton, selectEvidenceTurn, openNative: openNativeEvidence });
const sessionTree = SessionTree.create({ node, button, date, label, personaName, selectSession });
const activity = SessionActivity.create({
  node, button, disclosure, badge, date, request, fetchTurn, showError,
  renderNative: renderNativeFlow, renderReview: (item, fallback, bundle) => companionRenderer.review(item, fallback, bundle),
  appendMessageImages: appendActivityImages,
  messageCoverage: messageTimelineCoverage,
  inspect: inspectBundle, evidence: selectEvidenceTurn,
  changed(bundle) { if (state.turn?.turn_ref === bundle.inspection.turn.turn_ref) inspectBundle(bundle); },
});
const reviewArchive = SessionTree.createReviewArchive({
  node, button, disclosure, badge, date, request, showError,
  loadReview: activity.review,
  renderReview: (item, fallback, bundle) => companionRenderer.review(item, fallback, bundle),
});

const tabs = [...document.querySelectorAll("[role=tab]")];
function selectTab(selected) {
  for (const tab of tabs) {
    const active = selected === tab;
    tab.setAttribute("aria-selected", String(active));
    tab.tabIndex = active ? 0 : -1;
    tab.classList.toggle("is-active", active);
    $(`${tab.dataset.tab}-view`).hidden = !active;
  }
  const scroller = document.querySelector(".inspector");
  const oldView = scroller.dataset.activeTab;
  if (oldView) state.tabScroll[oldView] = scroller.scrollTop;
  scroller.dataset.activeTab = selected.dataset.tab;
  scroller.scrollTop = state.tabScroll[selected.dataset.tab] || 0;
  $("inspection-label").textContent = selected.textContent;
  activity.setActive(selected.dataset.tab === "io");
  renderActivePanel();
  refreshVisibleAttachments();
}
for (const tab of tabs) {
  tab.addEventListener("click", () => {
    selectTab(tab);
    $("inspection-menu").open = false;
    $("inspection-label").focus({ preventScroll: true });
  });
  tab.addEventListener("keydown", (event) => {
    const visibleTabs = tabs.filter((item) => !item.hidden);
    const index = visibleTabs.indexOf(tab);
    const next = event.key === "ArrowRight" ? (index + 1) % visibleTabs.length : event.key === "ArrowLeft" ? (index + visibleTabs.length - 1) % visibleTabs.length : event.key === "Home" ? 0 : event.key === "End" ? visibleTabs.length - 1 : null;
    if (next === null) return;
    event.preventDefault(); selectTab(visibleTabs[next]); visibleTabs[next].focus();
  });
}
$("overview-toggle").addEventListener("click", () => {
  const inspector = document.querySelector(".inspector");
  const open = inspector.dataset.overviewOpen !== "true";
  inspector.dataset.overviewOpen = String(open);
  $("overview-toggle").setAttribute("aria-expanded", String(open));
  $("overview-toggle").textContent = open ? "\u6536\u8d77\u4fe1\u606f" : "\u4fe1\u606f";
  if (open) { renderActiveOverview(); $("turn-overview").scrollIntoView({ block: "nearest" }); }
});
$('scope-select').addEventListener("change", () => {
  ++state.scopeLoad;
  state.scope = state.scopes.find((scope) => scope.scope_ref === $("scope-select").value) || null;
  state.sessions = []; state.channel = null; ++state.channelLoad;
  state.sessionCursor = ""; state.sessionNext = null; state.sessionPrevious = [];
  selectSession(null).then(() => loadSessions()).catch(showError);
});
$("scope-previous").addEventListener("click", () => loadScopes(state.scopePrevious.at(-1), "previous").catch(showError));
$("scope-next").addEventListener("click", () => loadScopes(state.scopeNext, "next").catch(showError));
$("session-previous").addEventListener("click", () => loadSessions("", state.sessionPrevious.at(-1), "previous").catch(showError));
$("session-next").addEventListener("click", () => loadSessions("", state.sessionNext, "next").catch(showError));
$("turn-order-button").addEventListener("click", () => {
  state.newestFirst = !state.newestFirst;
  renderTurns();
  $("turn-list").scrollTop = 0;
});
$("back-to-turns").addEventListener("click", () => {
  $("sessions-workspace").dataset.view = "list";
  navigationController.abort(); navigationController = new AbortController(); activity.setActive(false); disposeAttachments(); refreshVisibleAttachments();
  $("turn-list").querySelector("[aria-current=true]")?.focus({ preventScroll: true });
  startPolling();
});
document.addEventListener("click", (event) => {
  for (const menu of document.querySelectorAll(".context-bar > details[open], .message-details[open], .inspection-menu[open]")) {
    if (!menu.contains(event.target)) menu.open = false;
  }
});
document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape") return;
  for (const menu of document.querySelectorAll(".context-bar > details[open], .message-details[open], .inspection-menu[open]")) {
    if (menu.contains(document.activeElement)) menu.querySelector("summary").focus();
    menu.open = false;
  }
});
document.addEventListener("toggle", refreshVisibleAttachments, true);
$("session-details-button").addEventListener("click", () => {
  $("session-dialog").showModal();
  renderSession();
  if (state.scope) reviewArchive.open($("scope-review-history"), state.scope.scope_ref);
  loadChannelOverview().catch(showError);
});
$("session-dialog").addEventListener("close", () => reviewArchive.cancel());
$("payload-reader-button").addEventListener("click", () => setPayloadMode(false));
$("payload-source-button").addEventListener("click", () => setPayloadMode(true));
$("payload-rich-button").addEventListener("click", renderRichPayload);
$("payload-page-previous").addEventListener("click", () => { if (state.payload) { state.payload.followTail = false; state.payload.pageStart = Math.max(0, state.payload.pageStart - 8); renderPayloadContent(); } });
$("payload-page-next").addEventListener("click", () => { if (state.payload) { state.payload.pageStart = Math.min(Math.max(0, state.payload.chunks.length - 8), state.payload.pageStart + 8); state.payload.followTail = state.payload.pageStart + 8 >= state.payload.chunks.length; renderPayloadContent(); } });
$("refresh-button").addEventListener("click", () => {
  disposeAttachments();
  loadScopes().catch(showError).finally(refreshVisibleAttachments);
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
$("payload-load-button").addEventListener("click", () => {
  const payload = state.payload;
  if (payload && !payload.busy && !payload.all) openPayload(payload.ref, payload.title, $("payload-path").value.trim(), payload.bundle);
});
$("payload-next-button").addEventListener("click", () => loadPayloadPage().catch(payloadError));
$("payload-all-button").addEventListener("click", () => loadAllPayload());
$("payload-stop-button").addEventListener("click", () => {
  if (!state.payload) return;
  state.payload.all = false; state.payload.controller?.abort(); renderPayloadProgress();
});
$("payload-copy-button").addEventListener("click", async () => {
  const payload = state.payload;
  if (!payload?.hasPage) return;
  const loadedText = payload.chunks.join("");
  const complete = payload.next === null;
  try { await SessionContent.copyText(loadedText); if (payload === state.payload) $("payload-copy-button").textContent = complete ? "\u5df2\u590d\u5236\u5b8c\u6574\u5185\u5bb9" : "\u5df2\u590d\u5236\u90e8\u5206\u5185\u5bb9"; }
  catch { $("payload-error").textContent = "剪贴板不可用，请选中已加载文本手动复制。"; }
});
$("payload-dialog").addEventListener("close", () => { disposePayload(); $("payload-output").textContent = ""; $("payload-reader").replaceChildren(); });
$("image-dialog").addEventListener("close", () => {
  const source = $("image-preview").getAttribute("src");
  $("image-preview").removeAttribute("src");
  for (const entry of attachmentCache.values()) if (entry.url === source) releaseAttachment(entry);
  trimAttachments();
});
$("native-dialog").addEventListener("close", () => {
  evidenceController?.abort();
  const ref = $("native-dialog").dataset.turnRef;
  if (ref) activity.pin(ref, false);
  delete $("native-dialog").dataset.turnRef; $("native-body").replaceChildren();
  refreshVisibleAttachments();
});
$("pin-event-button").addEventListener("click", () => {
  const scope = state.scope, payload = state.payload;
  if (!scope || !payload) return;
  confirmAction({ title: "固定事件", message: "此事件将作为固定锚点进入后续上下文。", action: async () => {
    await request(`/scopes/${encodeURIComponent(scope.scope_ref)}/events/${encodeURIComponent(payload.ref)}/pin`, { method: "POST", body: JSON.stringify({ label: payload.title.slice(0, 200) }) });
    if (state.payload === payload) { $("pin-event-button").disabled = true; $("pin-event-button").textContent = "已固定"; }
    if (state.scope === scope) await loadSessions(state.session?.session_ref);
  } });
});
document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    stopPolling();
    navigationController.abort(); navigationController = new AbortController();
    activity.cancel(); reviewArchive.cancel(); evidenceController?.abort();
    disposeAttachments();
    refreshVisibleAttachments();
    disposePayload();
    if ($("payload-dialog").open) $("payload-dialog").close();
    if ($("native-dialog").open) $("native-dialog").close();
  } else {
    if ($("sessions-workspace").dataset.view === "detail") activity.setActive($("tab-io").getAttribute("aria-selected") === "true");
    if ($("session-dialog").open && state.scope) reviewArchive.open($("scope-review-history"), state.scope.scope_ref);
    refreshVisibleAttachments(); startPolling();
  }
});
window.addEventListener("pagehide", () => {
  pageActive = false;
  stopPolling();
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
