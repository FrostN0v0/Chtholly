import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { createContext, runInContext } from "node:vm";

const app = readFileSync(new URL("../plugins/llm_chat/webui_sessions/app.js", import.meta.url), "utf8");
const content = readFileSync(new URL("../plugins/llm_chat/webui_sessions/content.js", import.meta.url), "utf8");
const companion = readFileSync(new URL("../plugins/llm_chat/webui_sessions/companion.js", import.meta.url), "utf8");
const navigation = readFileSync(new URL("../plugins/llm_chat/webui_sessions/navigation.js", import.meta.url), "utf8");
const activity = readFileSync(new URL("../plugins/llm_chat/webui_sessions/activity.js", import.meta.url), "utf8");

function page() {
  function descendants(element) {
    return element.children.flatMap((child) => [child, ...descendants(child)]);
  }
  function matches(element, selector) {
    const parts = selector.trim().split(/\s+/);
    const last = parts.pop();
    const own = (item, part) => {
      if (part === "[data-focus-key]") return Boolean(item.dataset.focusKey);
      if (part === "[data-record-key]") return Boolean(item.dataset.recordKey);
      if (part === "[role=tab]") return item.attributes.role === "tab";
      if (part.startsWith("#")) return item.id === part.slice(1);
      if (part.endsWith("[open]")) return item.open && own(item, part.slice(0, -6));
      if (part.startsWith(".")) return item.classList.contains(part.slice(1));
      return item.tagName === part.toUpperCase();
    };
    if (!own(element, last)) return false;
    for (const part of parts.reverse()) {
      element = element.parentElement;
      while (element && !own(element, part)) element = element.parentElement;
      if (!element) return false;
    }
    return true;
  }
  class Element extends EventTarget {
    constructor(tag) {
      super();
      this.tagName = tag.toUpperCase();
      this.children = [];
      this.dataset = {};
      this.attributes = {};
      this.parentElement = null;
      this.className = "";
      this.style = {};
      this.open = false;
      this.scrollTop = 0;
      this.scrollLeft = 0;
      this.classList = {
        contains: (value) => this.className.split(/\s+/).includes(value),
        add: (...values) => { this.className = [...new Set([...this.className.split(/\s+/).filter(Boolean), ...values])].join(" "); },
        remove: (...values) => { this.className = this.className.split(/\s+/).filter((item) => !values.includes(item)).join(" "); },
        toggle: (value, force) => {
          const enabled = force ?? !this.classList.contains(value);
          this.className = this.className.split(/\s+/).filter((item) => item && item !== value).join(" ");
          if (enabled) this.classList.add(value);
          return enabled;
        },
      };
    }
    get open() { return this._open || false; }
    set open(value) {
      const changed = Boolean(value) !== this.open;
      this._open = Boolean(value);
      if (changed) this.dispatchEvent(new Event("toggle"));
    }
    get childNodes() { return this.children; }
    get firstElementChild() { return this.children[0] || null; }
    get firstChild() { return this.children[0] || null; }
    get lastElementChild() { return this.children.at(-1) || null; }
    get nextElementSibling() { return this.parentElement?.children[this.parentElement.children.indexOf(this) + 1] || null; }
    get isConnected() { return this === document.body || Boolean(this.parentElement?.isConnected); }
    get textContent() { return (this.ownText || "") + this.children.map((child) => child.textContent).join(""); }
    set textContent(value) { this.ownText = String(value); this.replaceChildren(); }
    append(...children) {
      for (const child of children) {
        if (child.parentElement) child.parentElement.children = child.parentElement.children.filter((item) => item !== child);
        this.children.push(child);
        child.parentElement = this;
      }
    }
    insertBefore(child, reference) {
      if (child === reference) return child;
      if (reference !== null && !this.children.includes(reference)) throw new Error("Reference is not a child");
      if (child.parentElement) child.parentElement.children = child.parentElement.children.filter((item) => item !== child);
      const index = reference === null ? this.children.length : this.children.indexOf(reference);
      this.children.splice(index, 0, child);
      child.parentElement = this;
      return child;
    }
    prepend(...children) {
      const reference = this.firstElementChild;
      for (const child of children) this.insertBefore(child, reference);
    }
    replaceChildren(...children) {
      for (const child of this.children) child.parentElement = null;
      this.children = [];
      this.append(...children);
    }
    setAttribute(key, value) { this.attributes[key] = String(value); }
    getAttribute(key) { return this.attributes[key]; }
    removeAttribute(key) { delete this.attributes[key]; }
    remove() {
      if (this.parentElement) this.parentElement.children = this.parentElement.children.filter((item) => item !== this);
      this.parentElement = null;
    }
    replaceWith(replacement) {
      if (!this.parentElement) return;
      this.parentElement.insertBefore(replacement, this);
      this.remove();
    }
    contains(element) { return element === this || descendants(this).includes(element); }
    get clientHeight() { return this.classList.contains("inspector") ? 600 : 100; }
    get scrollHeight() {
      return Math.max(this.clientHeight, (document.feedOffset || 0) + this.querySelectorAll(".activity-item").reduce((sum, item) => sum + Number(item.dataset.fixtureHeight || 100), 0));
    }
    getBoundingClientRect() {
      if (this.classList.contains("inspector")) return { top: 0, bottom: 600, height: 600 };
      if (this.dataset.activityKey) {
        const position = this.parentElement?.children.indexOf(this) || 0;
        const preceding = this.parentElement.children.slice(0, position).reduce((sum, item) => sum + Number(item.dataset.fixtureHeight || 100), 0);
        const height = Number(this.dataset.fixtureHeight || 100);
        const top = (document.feedOffset || 0) + preceding - (this.closest(".inspector")?.scrollTop || 0);
        return { top, bottom: top + height, height };
      }
      const row = this.closest(".activity-item");
      if (row) return row.getBoundingClientRect();
      return { top: 0, bottom: 100, height: 100 };
    }
    getClientRects() { return this.isConnected ? [this.getBoundingClientRect()] : []; }
    showModal() { this.open = true; }
    close() { this.open = false; this.dispatchEvent(new Event("close")); }
    scrollIntoView() { this.scrolledIntoView = true; }
    querySelectorAll(selector) {
      return descendants(this).filter((element) => selector.split(",").some((part) => matches(element, part)));
    }
    querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
    closest(selector) {
      for (let element = this; element; element = element.parentElement) {
        if (selector.split(",").some((part) => matches(element, part))) return element;
      }
      return null;
    }
    focus() { document.activeElement = this; }
  }
  const document = new EventTarget();
  document.URL = "https://manage.example/api/llm-chat/sessions/page";
  document.body = new Element("body");
  document.createElement = (tag) => new Element(tag);
  document.createElementNS = (_namespace, tag) => new Element(tag);
  document.createTextNode = (value) => {
    const element = new Element("text");
    element.textContent = value;
    return element;
  };
  const workspace = new Element("div");
  workspace.className = "workspace";
  document.body.append(workspace);
  const elements = new Map();
  document.getElementById = (id) => {
    if (!elements.has(id)) {
      const element = new Element("div");
      element.id = id;
      if (id.endsWith("-view")) element.classList.add("view");
      workspace.append(element);
      elements.set(id, element);
    }
    return elements.get(id);
  };
  const group = new Element("section");
  group.className = "inspector group-stream";
  group.append(document.getElementById("io-view")); workspace.append(group);
  const inspectionBody = new Element("div"); inspectionBody.className = "inspection-body";
  workspace.append(inspectionBody);
  for (const name of ["timeline", "context", "relationship"]) {
    const tab = document.getElementById(`tab-${name}`);
    tab.setAttribute("role", "tab"); tab.dataset.tab = name;
    tab.setAttribute("aria-selected", String(name === "timeline"));
    inspectionBody.append(tab, document.getElementById(`${name}-view`));
  }
  const admin = new Element("details"); admin.className = "admin-menu"; workspace.append(admin);
  document.querySelectorAll = (selector) => document.body.querySelectorAll(selector);
  document.querySelector = (selector) => document.body.querySelector(selector);
  const window = new EventTarget();
  window.parent = window;
  window.scrollTo = () => {};
  class Observer { observe() {} unobserve() {} disconnect() {} }
  const intersections = new Set();
  class IntersectionObserver extends Observer {
    constructor(callback) { super(); this.callback = callback; this.targets = new Set(); intersections.add(this); }
    observe(target) { this.targets.add(target); }
    unobserve(target) { this.targets.delete(target); }
    disconnect() { this.targets.clear(); }
  }
  let notifyResize = () => {};
  class ResizeObserver extends Observer { constructor(callback) { super(); notifyResize = callback; } }
  let animationId = 0;
  const animationFrames = new Set();
  let apiFetch = () => new Promise(() => {});
  const sandbox = createContext({
    window, document, URL, URLSearchParams, AbortController, AbortSignal, DOMException, Blob,
    IntersectionObserver, MutationObserver: Observer, ResizeObserver,
    requestAnimationFrame(callback) { const id = ++animationId; animationFrames.add(id); queueMicrotask(() => { if (animationFrames.delete(id)) callback(); }); return id; },
    cancelAnimationFrame(id) { animationFrames.delete(id); },
    setTimeout() { return 1; }, clearTimeout() {},
    fetch: (...args) => apiFetch(...args),
  });
  runInContext(content, sandbox);
  sandbox.SessionContent = window.SessionContent;
  runInContext(companion, sandbox);
  sandbox.SessionCompanion = window.SessionCompanion;
  runInContext(navigation, sandbox);
  sandbox.SessionNavigation = window.SessionNavigation;
  runInContext(activity, sandbox);
  sandbox.SessionActivity = window.SessionActivity;
  runInContext(app + `
    const renderGroupWorkspace = renderWorkspace;
    renderSession = () => {};
    const renderInputPanel = () => $("io-view").replaceChildren(renderNativeFlow(selectedBundle()));
    renderWorkspace = renderInputPanel;
    state.turn = { user_name: "Alice", status: "running" };
    state.inspection = { turn: state.turn, outputs: [] };
    globalThis.panel = {
      render(events) { state.events = events; renderInputPanel(); },
      refresh(events) { state.events = events; refreshPanels(); },
      formatDate: date,
      native: renderNativeFlow,
      review: (item, fallback, bundle) => companionRenderer.review(item, fallback, bundle),
      calls: (bundle) => timelineCalls(true, bundle).map((entry) => entry.card()),
      selected() { return state.inspection; },
      hooks: { node, button, disclosure, badge, date, duration, traceIcon, showError, appendMessageImages: appendActivityImages, messageCoverage: messageTimelineCoverage },
      invocation: renderInvocation,
      async selectGroup(scope) { renderWorkspace = renderGroupWorkspace; await selectScope(scope); },
      group: () => ({ scope: state.scope, session: state.session }),
      payload: { open: openPayload, load: loadPayloadPage, rich: renderRichPayload, get: () => state.payload },
      configureRequest(fn) { request = fn; },
      inspect: inspectBundle,
      observeWorkspaceRender(callback) { renderWorkspace = callback; },
      inspectionRevision() { return state.inspectionRevision; },
    };
  `, sandbox);
  return { panel: sandbox.panel, document, Element, activity: window.SessionActivity, navigation: window.SessionNavigation, companion: window.SessionCompanion,
    configureFetch(fn) { apiFetch = fn; },
    resize(element) { notifyResize([{ target: element }]); },
    visibility(target, isIntersecting) {
      for (const observer of intersections) if (observer.targets.has(target)) observer.callback([{ target, isIntersecting }]);
    },
    cards: () => document.getElementById("io-view").querySelectorAll(".input-record") };
}

function input(ref, content, steering) {
  return {
    event_ref: ref, event_type: "user_input", preview: content,
    message: { speaker: "Alice", role: "participant", content, reply_to: null, forwarded_messages: [], images: [], mentions: [], truncated: false },
    ...(steering ? { steering } : {}),
  };
}

const receivedAt = "2026-10-13T00:00:01";
const appliedAt = "2026-10-13T00:00:04";
const receipt = {
  event_ref: "receipt-2", event_type: "steer_received", preview: "More detail",
  steering: { sequence: 2, status: "received", received_at: receivedAt, applied_at: null },
};
const applied = input("applied-2", "More detail", {
  sequence: 2, status: "applied", received_at: receivedAt, applied_at: appliedAt,
});

test("input panel keeps the original, replaces the receipt once, and shows actual application times", () => {
  const ui = page();
  const root = input("root", "Original question");
  ui.panel.render([root, receipt]);
  const [original, pending] = ui.cards();
  assert.ok(pending.textContent.includes(ui.panel.formatDate(receivedAt)));
  assert.ok(!pending.textContent.includes(ui.panel.formatDate(appliedAt)));
  original.querySelector("details").open = true;
  pending.querySelector("details").open = true;
  ui.panel.refresh([root, receipt, applied]);
  const cards = ui.cards();
  assert.equal(cards.length, 2);
  assert.ok(cards.every((card) => card.querySelector("details").open));
  assert.ok(cards[1].textContent.includes(ui.panel.formatDate(receivedAt)));
  assert.ok(cards[1].textContent.includes(ui.panel.formatDate(appliedAt)));
  assert.match(cards[1].textContent, /\u5df2\u5e94\u7528/);
  assert.ok(!cards[0].textContent.includes("\u66ff\u4ee3"));
  assert.equal(cards[1].querySelector(".content-message").textContent.match(/More detail/g).length, 1);
});

test("unapplied receipt uses its recorded checkpoint without claiming application", () => {
  const ui = page();
  ui.panel.render([input("root", "Original question"), receipt, {
    event_ref: "checkpoint-2", event_type: "steer_checkpoint",
    steering: { sequence: 2, status: "unapplied", received_at: receivedAt, applied_at: null, reason: "turn_failed" },
  }]);
  const supplement = ui.cards()[1];
  assert.match(supplement.textContent, /\u672a\u5e94\u7528/);
  assert.match(supplement.textContent, /turn_failed/);
  assert.ok(!supplement.textContent.includes(ui.panel.formatDate(appliedAt)));
});

test("legacy multiple input cards retain each recorded message", () => {
  const ui = page();
  ui.panel.render([input("legacy-a", "First old input"), input("legacy-b", "Second old input")]);
  const cards = ui.cards();
  assert.equal(cards.length, 2);
  assert.match(cards[0].textContent, /First old input/);
  assert.match(cards[1].textContent, /Second old input/);
});

async function flush() { for (let index = 0; index < 50; ++index) await Promise.resolve(); }
async function click(element) { element.dispatchEvent(new Event("click")); await flush(); }
function nativeBundle(ref, purpose = "chat") {
  return {
    revision: 1,
    inspection: {
      turn: { turn_ref: ref, purpose, status: "completed", trigger_kind: purpose === "chat" ? "message" : purpose },
      persona: { name: `Bot ${ref}` },
      model_calls: [{ model: `model-${ref}`, status: "succeeded", request_event_ref: `${ref}-request`, response_event_ref: `${ref}-response`, output_preview: "generated", input_preview: "context" }],
      tool_calls: [{ tool_name: "lookup", status: "succeeded", call_event_ref: `${ref}-tool`, result_event_ref: `${ref}-result`, arguments_preview: { query: ref }, result_preview: "result" }],
      outputs: [{ event_ref: `${ref}-delivery`, source: "message_delivery", content: `confirmed ${ref}`, capture_status: "captured" }],
    },
    events: [
      { ...input(`${ref}-input`, `question ${ref}`), sequence: 1 },
      { event_ref: `${ref}-request`, sequence: 2, event_type: "model_request" },
      { event_ref: `${ref}-tool`, sequence: 3, event_type: "assistant_tool_call" },
      { event_ref: `${ref}-delivery`, sequence: 4, event_type: "message_delivery" },
    ],
  };
}
function activityInvocation(ref, timestamp = "2026-10-28T00:00:00Z", type = "model") {
  return { kind: "invocation", key: `invocation:${ref}`, revision: 1, created_at: timestamp, scope_ref: "scope", session_ref: "ordinary",
    invocation: { type, turn_ref: ref, native_session_ref: "ordinary", request_id: type === "model" ? ref : null, execution_ref: type === "tool" ? ref : null,
      name: `${type}-${ref}`, status: "succeeded", duration_ms: 15, call_event_ref: `${ref}-request`, result_event_ref: `${ref}-response`, input_preview: "context", output_preview: "generated" } };
}
function activityPage(ui, options = {}) {
  const target = ui.document.getElementById("activity-test");
  target.className = "inspector";
  const calls = [];
  const nativeCalls = [];
  const controller = ui.activity.create({
    ...ui.panel.hooks,
    request: async (path, requestOptions) => {
      calls.push(path);
      const result = options.request ? await options.request(path, requestOptions) : { items: options.items || [], next_cursor: null };
      if (!path.includes("/activity?")) return result;
      return { change_cursor: "test:1", removed_keys: [], ...result, items: (result.items || []).map((item) => ({ revision: 1, ...item })) };
    },
    fetchTurn(ref, requestOptions) { nativeCalls.push(ref); return options.fetchTurn ? options.fetchTurn(ref, requestOptions) : nativeBundle(ref); },
    renderInvocation: ui.panel.invocation,
  });
  return { target, controller, calls, nativeCalls };
}

test("native bundle rendering keeps explicit persona, event order and global selection", () => {
  const ui = page();
  const before = ui.panel.selected();
  const flow = ui.panel.native(nativeBundle("other"));
  assert.equal(ui.panel.selected(), before);
  assert.match(flow.querySelector(".delivery-record").textContent, /Bot other/);
  assert.equal(flow.children[0].classList.contains("input-record"), true);
  assert.equal(flow.children[1].classList.contains("model-record"), true);
  assert.equal(flow.children[2].classList.contains("tool-record"), true);
  assert.equal(flow.children[3].classList.contains("delivery-record"), true);
  assert.equal(flow.querySelector(".model-record").open, false);
  assert.equal(flow.querySelector(".tool-record").open, false);
});

test("group stream interleaves atomic cross-session messages and calls without eager native reads", async () => {
  const ui = page();
  const first = journalMessage("first");
  const second = { ...journalMessage("second"), session_ref: "different", created_at: "2026-10-28T00:00:02Z" };
  const call = activityInvocation("lookup", "2026-10-28T00:00:01Z", "tool");
  const feed = activityPage(ui, { items: [second, call, first] });
  await feed.controller.open(feed.target, { scope_ref: "scope" }); await flush();
  assert.match(feed.calls[0], /^\/scopes\/scope\/activity\?/);
  assert.deepEqual(feed.target.querySelectorAll(".activity-item").map((item) => item.dataset.recordKey), ["message:first", "invocation:lookup", "message:second"]);
  assert.equal(feed.target.querySelectorAll(".journal-message").length, 2);
  assert.equal(feed.target.querySelectorAll(".activity-turn").length, 0);
  assert.equal(feed.target.querySelectorAll(".invocation-content").length, 0);
  const fold = feed.target.querySelector(".activity-invocation details");
  fold.open = true; await flush();
  assert.equal(fold.querySelectorAll(".invocation-content").length, 2);
  assert.equal(feed.nativeCalls.length, 0);
  assert.equal(feed.calls.length, 1);
  assert.match(fold.textContent, /generated/);
});

test("opening a group makes its latest chronological message visible", async () => {
  const ui = page();
  const items = Array.from({ length: 30 }, (_, index) => ({
    ...journalMessage(`message-${index}`), created_at: new Date(Date.UTC(2026, 9, 28, 0, 0, index)).toISOString(),
  }));
  const feed = activityPage(ui, { items });
  await feed.controller.open(feed.target, { scope_ref: "scope" }); await flush();
  const rows = feed.target.querySelectorAll(".activity-item");
  const last = rows.at(-1).getBoundingClientRect();
  assert.equal(rows.at(-1).dataset.recordKey, "message:message-29");
  assert.ok(last.bottom > 0 && last.bottom <= feed.target.clientHeight);
  assert.equal(feed.nativeCalls.length, 0);
});

test("a conversation opened while hidden loads when it becomes visible", async () => {
  const ui = page();
  const feed = activityPage(ui, { items: [journalMessage("foreground", 75)] });
  ui.document.hidden = true;
  await feed.controller.open(feed.target, { scope_ref: "scope" });
  assert.equal(feed.calls.length, 0);
  ui.document.hidden = false;
  feed.controller.setActive(true);
  await flush();
  assert.match(feed.target.querySelector(".journal-message").textContent, /ordinary foreground/);
  assert.equal(feed.calls.length, 1);
});

test("older pagination traverses empty pages while preserving atomic call focus and reading anchor", async () => {
  const ui = page();
  const feed = activityPage(ui, { request(path) {
    const cursor = new URL(path, "https://example.test").searchParams.get("cursor");
    if (cursor === "older-1") return { items: [], next_cursor: "older-2" };
    if (cursor === "older-2") return { items: [activityInvocation("old", "2026-10-27T00:00:00Z")], next_cursor: null };
    return { items: [activityInvocation("current")], next_cursor: "older-1" };
  } });
  await feed.controller.open(feed.target, { scope_ref: "scope" }); await flush();
  const record = feed.target.querySelector(".activity-invocation");
  const model = record.querySelector(".model-record");
  model.open = true; model.querySelector("summary").focus(); feed.target.scrollTop = 37;
  await click(feed.target.querySelector(".activity-controls button"));
  assert.equal(feed.target.querySelector(".activity-controls button").disabled, false);
  await click(feed.target.querySelector(".activity-controls button")); await flush();
  assert.equal(feed.target.querySelectorAll(".activity-invocation").length, 2);
  await feed.controller.refresh(); await flush();
  assert.equal(feed.target.querySelectorAll(".activity-invocation")[1], record);
  assert.equal(model.open, true);
  assert.equal(ui.document.activeElement, model.querySelector("summary"));
  assert.equal(record.getBoundingClientRect().top, -37);
  assert.equal(await feed.controller.reveal("current"), true);
  assert.equal(record.scrolledIntoView, true);
});

test("prepending a partly visible placeholder keeps the original reading row when its height settles", async () => {
  const ui = page();
  ui.document.feedOffset = 81;
  const items = Array.from({ length: 10 }, (_, index) => ({
    ...journalMessage(`row-${index}`), created_at: new Date(Date.UTC(2026, 9, 28, 0, 0, index)).toISOString(),
  }));
  const older = { ...journalMessage("preceding"), created_at: "2026-10-27T00:00:00Z" };
  const feed = activityPage(ui, { request(path) {
    return new URL(path, "https://example.test").searchParams.has("cursor")
      ? { items: [older], next_cursor: null } : { items, next_cursor: "older" };
  } });
  await feed.controller.open(feed.target, { scope_ref: "scope" }); await flush();
  feed.target.scrollTop = 0; feed.target.dispatchEvent(new Event("scroll")); await flush();
  const original = feed.target.querySelectorAll(".activity-item")[0];
  const before = original.getBoundingClientRect().top;
  await click(feed.target.querySelector(".activity-controls button"));
  const preceding = feed.target.querySelectorAll(".activity-item")[0];
  assert.equal(preceding.dataset.recordKey, "message:preceding");
  preceding.dataset.fixtureHeight = "40";
  ui.resize(preceding); await flush();
  assert.equal(original.getBoundingClientRect().top, before);
});

test("on-demand native reads are bounded and cancelled when leaving the group", async () => {
  const ui = page();
  let active = 0, peak = 0, aborted = 0;
  const feed = activityPage(ui, { fetchTurn(_ref, { signal }) {
    ++active; peak = Math.max(peak, active);
    return new Promise((_resolve, reject) => signal.addEventListener("abort", () => {
      --active; ++aborted; reject(new DOMException("aborted", "AbortError"));
    }, { once: true }));
  } });
  await feed.controller.open(feed.target, { scope_ref: "scope" });
  const pending = Array.from({ length: 12 }, (_, index) => feed.controller.bundle(`turn-${index}`));
  await flush(); assert.equal(peak, 3);
  feed.controller.cancel(); await Promise.allSettled(pending); await flush();
  assert.equal(aborted, 3); assert.equal(active, 0);
});

test("session navigation is removed and unassigned history remains secondary channel info", async () => {
  const ui = page();
  assert.equal(ui.navigation.create, undefined);
  const archiveTarget = ui.document.getElementById("archive-test");
  let pages = 0;
  const archive = ui.navigation.createReviewArchive({
    ...ui.panel.hooks, request: async () => (++pages === 1
      ? { items: [{ review_ref: "assigned", activity_association: "assigned" }], next_cursor: "next" }
      : { items: [{ review_ref: "orphan", activity_association: "unassigned", native_turn: { turn_ref: "orphan-turn" } }], next_cursor: null }),
    loadReview: async () => ({ review_ref: "orphan", native_turn: { turn_ref: "orphan-turn" } }),
    loadBundle: async (ref) => nativeBundle(ref, "companion_reflection"),
    renderReview: () => ui.panel.hooks.node("p", "", "orphan review"), renderNative: ui.panel.native,
  });
  archive.open(archiveTarget, "scope");
  const disclosure = archiveTarget.querySelector("details");
  disclosure.open = true; disclosure.dispatchEvent(new Event("toggle")); await flush();
  assert.equal(archiveTarget.querySelectorAll(".review-history-item").length, 0);
  const next = archiveTarget.querySelectorAll("button").find((item) => item.dataset.focusKey === "archive:next");
  assert.equal(next.disabled, false);
  await click(next);
  const orphan = archiveTarget.querySelector(".review-history-item");
  assert.ok(orphan);
  orphan.open = true; orphan.dispatchEvent(new Event("toggle")); await flush();
  assert.match(orphan.textContent, /orphan review/);
  assert.equal(orphan.querySelectorAll(".model-record").length, 0);
  archive.cancel();
});

test("paired invocation revisions retain disclosure state, focus and stream position without fetching a turn", async () => {
  const ui = page();
  let revision = 0;
  const feed = activityPage(ui, { request() {
    const item = activityInvocation("changing");
    item.revision = ++revision; item.invocation.output_preview = `result revision ${revision}`;
    return { items: [item], change_cursor: `change:${revision}`, next_cursor: null };
  } });
  await feed.controller.open(feed.target, { scope_ref: "scope" }); await flush();
  const model = feed.target.querySelector(".model-record");
  model.open = true; model.querySelector("summary").focus(); feed.target.scrollTop = 63;
  await feed.controller.refresh(); await flush();
  const refreshed = feed.target.querySelector(".model-record");
  assert.equal(refreshed.open, true);
  assert.equal(ui.document.activeElement, refreshed.querySelector("summary"));
  assert.equal(feed.target.scrollTop, 63);
  assert.match(refreshed.textContent, /result revision 2/);
  assert.equal(feed.nativeCalls.length, 0);
});

test("durable change cursors traverse updates without latest-page gap heuristics", async () => {
  const ui = page();
  const feed = activityPage(ui, { request(path) {
    const after = new URL(path, "https://example.test").searchParams.get("after");
    if (after === "c1") return { items: [activityInvocation("middle", "2026-10-28T12:00:00Z")], change_cursor: "c2", has_more_changes: true };
    if (after === "c2") return { items: [activityInvocation("newest", "2026-10-29T00:00:00Z")], change_cursor: "c3", has_more_changes: false };
    if (after === "c3") return { items: [], change_cursor: "c3", has_more_changes: false };
    return { items: [activityInvocation("original")], change_cursor: "c1", next_cursor: null };
  } });
  await feed.controller.open(feed.target, { scope_ref: "scope" }); await flush();
  await feed.controller.refresh(); await flush();
  const original = feed.target.querySelectorAll(".activity-invocation")[0];
  await feed.controller.refresh(); await flush();
  assert.equal(feed.target.querySelectorAll(".activity-invocation").length, 3);
  assert.equal(feed.target.querySelectorAll(".activity-invocation")[0], original);
  assert.ok(feed.calls.some((path) => path.includes("after=c2")));
  assert.equal(feed.nativeCalls.length, 0);
});

test("group selection opens sessionless chronology directly and inspection never replaces it", async () => {
  const ui = page();
  const calls = [];
  ui.configureFetch(async (path) => {
    calls.push(path);
    if (path.includes("/bundle")) return { ok: true, json: async () => ({ success: true, ...nativeBundle("lookup") }) };
    return { ok: true, json: async () => ({ success: true, items: [{ ...journalMessage("unassigned"), session_ref: null }, activityInvocation("lookup")], change_cursor: "group:1", next_cursor: null }) };
  });
  await ui.panel.selectGroup({ scope_ref: "scope", channel_name: "Group A" }); await flush();
  const stream = ui.document.getElementById("io-view");
  const message = stream.querySelector(".journal-message");
  assert.ok(message); assert.equal(ui.panel.group().session, null);
  assert.deepEqual(calls, ["/api/llm-chat/sessions/scopes/scope/activity?limit=40"]);
  assert.equal(ui.document.getElementById("turn-header").textContent, "Group A");
  const call = stream.querySelector(".model-record"); call.open = true; await flush();
  const inspect = call.querySelector(".invocation-actions button");
  await click(inspect);
  assert.equal(ui.document.getElementById("inspection-dialog").open, true);
  assert.equal(stream.querySelector(".journal-message"), message);
  assert.equal(stream.querySelector(".model-record"), call);
  assert.equal(ui.document.getElementById("io-view").hidden, undefined);
  assert.equal(calls.filter((path) => path.includes("/bundle")).length, 1);
  assert.ok(calls.every((path) => !path.includes("/sessions?")));
});

test("group switching aborts stale reads without borrowing the previous session", async () => {
  const ui = page();
  let resolveOld;
  const feed = activityPage(ui, { request(path) {
    if (path.includes("/old/")) return new Promise((resolve) => { resolveOld = resolve; });
    return { items: [{ ...journalMessage("new"), scope_ref: "new", session_ref: null }], change_cursor: "new:1" };
  } });
  const old = feed.controller.open(feed.target, { scope_ref: "old" }); await flush();
  await feed.controller.open(feed.target, { scope_ref: "new" }); await flush();
  resolveOld({ items: [journalMessage("old")] }); await old; await flush();
  assert.match(feed.target.textContent, /ordinary new/);
  assert.doesNotMatch(feed.target.textContent, /ordinary old/);
});

test("native per-call payload buttons preserve event and field ownership without a bundle read", async () => {
  const ui = page(); const requests = [];
  ui.panel.configureRequest(async (path) => {
    requests.push(path);
    return { item: { format: "text", data: "exact result", offset: 0, next_offset: null, total_chars: 12, digest: "source", revision: 1 } };
  });
  const item = activityInvocation("native", undefined, "tool");
  item.invocation.result_path = "audit_result.data";
  const feed = activityPage(ui, { items: [item] });
  await feed.controller.open(feed.target, { scope_ref: "scope" }); await flush();
  const row = feed.target.querySelector(".tool-record"); row.open = true; await flush();
  await click(row.querySelector(".call-panel button"));
  assert.match(requests[0], /^\/scopes\/scope\/events\/native-response\/payload\?/);
  assert.equal(new URL(requests[0], "https://example.test").searchParams.get("path"), "audit_result.data");
  assert.equal(feed.nativeCalls.length, 0);
});

test("chat rows use recorded roles for left participants and stable right bot bubbles", () => {
  const ui = page();
  const bundle = nativeBundle("roles");
  bundle.events[0].message.speaker = "Bot roles";
  const flow = ui.panel.native(bundle);
  const participant = flow.querySelector(".input-record");
  const bot = flow.querySelector(".delivery-record");
  assert.ok(participant.classList.contains("message-left"));
  assert.ok(participant.classList.contains("message-participant"));
  assert.ok(bot.classList.contains("message-right"));
  assert.ok(bot.classList.contains("message-bot"));
  assert.equal(participant.querySelector(".message-avatar").textContent, "B");
  assert.equal(bot.querySelector(".message-avatar").textContent, "B");
  assert.equal(bot.querySelector(".message-avatar").dataset.role, "assistant");
  assert.ok(participant.querySelector(".message-bubble"));
  assert.ok(bot.querySelector(".message-bubble"));
  bundle.events[0].message.role = "assistant";
  assert.ok(ui.panel.native(bundle).querySelector(".input-record").classList.contains("message-right"));
  bundle.events[0].message = { content: "scheduled context" };
  const background = ui.panel.native(bundle, { background: true });
  background.querySelector(".activity-preparation").open = true;
  const host = background.querySelector(".input-record");
  assert.ok(host.classList.contains("message-system"));
  assert.match(host.querySelector(".message-speaker").textContent, /\u5bbf\u4e3b/);
});

test("reply target is compact and immediately precedes its own reply text inside the message bubble", () => {
  const ui = page();
  const event = input("reply", "My answer");
  event.message.reply_to = { speaker: "Bob", role: "participant", content: "Original question" };
  ui.panel.render([event]);
  const bubble = ui.cards()[0].querySelector(".message-bubble");
  const message = bubble.querySelector(".content-message");
  const reply = message.querySelector(".message-reply-preview");
  assert.equal(reply.parentElement, message);
  assert.match(reply.textContent, /Bob.*Original question/);
  assert.match(reply.nextElementSibling.textContent, /My answer/);
  assert.equal(reply.open, false);
  reply.open = true;
  reply.querySelector("summary").focus();
  assert.match(reply.querySelector(".message-reply-body").textContent, /Original question/);
  ui.panel.refresh([event]);
  const refreshed = ui.cards()[0].querySelector(".message-reply-preview");
  assert.equal(refreshed.open, true);
  assert.equal(ui.document.activeElement, refreshed.querySelector("summary"));
  assert.equal(bubble.querySelector(".content-fields"), null);
  assert.equal(bubble.querySelector(".content-quotes"), null);
});

test("merged chats remain collapsed cards and expand to role-directed ordinary nested messages", () => {
  const ui = page();
  const event = input("forward", "Read this record");
  event.message.forwarded_messages = [
    { speaker: "Bot", role: "participant", content: "A participant with the same display name" },
    { speaker: "Recorded assistant", role: "assistant", content: "A bot reply",
      reply_to: { speaker: "Bot", role: "participant", content: "Previous message" },
      forwarded_messages: [{ speaker: "Nested member", role: "participant", content: "Inner record" }] },
  ];
  ui.panel.render([event]);
  const card = ui.cards()[0].querySelector(".message-forward");
  assert.equal(card.open, false);
  assert.match(card.querySelector("summary").textContent, /\u804a\u5929\u8bb0\u5f55/);
  assert.match(card.querySelector(".message-forward-preview").textContent, /A participant/);
  card.open = true; card.dispatchEvent(new Event("toggle"));
  const nested = card.querySelectorAll(".forwarded-message")[1].querySelector(".message-forward");
  nested.open = true;
  const rows = card.querySelectorAll(".forwarded-message");
  assert.equal(rows.length, 3);
  assert.ok(rows[0].classList.contains("message-left"));
  assert.ok(rows[1].classList.contains("message-right"));
  assert.ok(rows[2].classList.contains("message-left"));
  assert.ok(rows.every((row) => row.querySelector(".message-avatar") && row.querySelector(".message-bubble")));
  assert.equal(rows[1].querySelector(".message-reply-preview").nextElementSibling.className, "content-message-body");
  nested.querySelector("summary").focus();
  ui.panel.refresh([event]);
  const refreshed = ui.cards()[0].querySelectorAll(".message-forward");
  assert.ok(refreshed.every((item) => item.open));
  assert.equal(ui.document.activeElement, refreshed[1].querySelector("summary"));
  event.message.forwarded_messages = [event.message.forwarded_messages[0]];
  ui.panel.render([event]);
  assert.ok(ui.cards()[0].querySelector(".message-forward"));
  ui.cards()[0].querySelector(".message-forward").open = true;
  assert.equal(ui.cards()[0].querySelectorAll(".forwarded-message").length, 1);
  event.message.content = "";
  ui.panel.render([event]);
  const forwardOnly = ui.cards()[0].querySelector(".content-message");
  assert.equal(forwardOnly.querySelector(".content-message-body").textContent, "");
  assert.ok(forwardOnly.querySelector(".message-forward"));
});

test("legacy quotes never guess a merged forward from display names or quote count", () => {
  const ui = page();
  ui.panel.render([{ event_ref: "legacy-quote", event_type: "user_input", message: {
    speaker: "Alice", content: "Legacy reply", quotes: [
      { speaker: "Bot", role: "participant", content: "First quote" },
      { speaker: "Bob", role: "assistant", content: "Second quote" },
    ],
  } }]);
  const message = ui.cards()[0].querySelector(".content-message");
  assert.equal(message.querySelectorAll(".message-reply-preview").length, 2);
  assert.equal(message.querySelector(".message-forward"), null);
  assert.match(message.querySelector(".message-reply-speaker").textContent, /\u5f15\u7528/);
});

test("nested reply and forward images use their recorded association without replaying the event image catalog", () => {
  const ui = page();
  const image = (letter) => ({ name: `image-${letter}`, status: "captured", mime: "image/png", bytes: 128,
    url: `https://manage.example/api/llm-chat/sessions/events/image-input/attachments/input_${letter.repeat(32)}` });
  const [direct, quoted, forwarded] = [image("a"), image("b"), image("c")];
  const event = input("image-input", "Current message");
  event.images = [direct, quoted, forwarded];
  event.message.images = [direct];
  event.message.reply_to = { speaker: "Bob", role: "participant", content: "Quoted image", images: [quoted] };
  event.message.forwarded_messages = [{ speaker: "Carol", role: "participant", content: "Forwarded image", images: [forwarded] }];
  ui.panel.render([event]);
  const message = ui.cards()[0].querySelector(".content-message");
  const ownBody = message.children.find((child) => child.classList.contains("content-message-body"));
  assert.equal(ownBody.querySelectorAll(".image-button").length, 1);
  assert.equal(message.querySelector(".message-reply-preview").querySelectorAll(".image-button").length, 0);
  assert.equal(message.querySelector(".message-forward").querySelectorAll(".image-button").length, 0);
  message.querySelector(".message-reply-preview").open = true;
  message.querySelector(".message-forward").open = true;
  assert.equal(message.querySelector(".message-reply-preview").querySelectorAll(".image-button").length, 1);
  assert.equal(message.querySelector(".message-forward").querySelectorAll(".image-button").length, 1);
  assert.equal(message.querySelectorAll(".image-button").length, 3);
  assert.ok(message.querySelectorAll("img").every((item) => !item.src));
});

test("expanded review contains only a concise conclusion, contact outcome, commit state and real evidence links", () => {
  const ui = page();
  const review = ui.panel.review({
    review_ref: "review", status: "completed", decision_summary: "Wait until the participant is available",
    contact_proposed: true, contact: { target: "member", display_name: "Alice", purpose: "check_in", topic: "Ask about the project" },
    decision: { status: "reserved", reason: "contact_reserved", source: "RAW_GATE_METADATA" },
    transaction_committed: true, contacts: [{ attempt_ref: "contact", target: "member", display_name: "Alice", status: "confirmed", confirmed_count: 1,
      native_turn: { turn_ref: "contact-turn", session_ref: "contact-session" }, proposal: "RAW_CONTACT_SNAPSHOT" }],
    native_turn: { turn_ref: "native", session_ref: "native-session" },
    evidence_turns: [{ turn_ref: "evidence", session_ref: "ordinary", sequence: 2 }, { turn_ref: "invalid" }],
    events: { state_event_ref: "state", proposal_event_ref: null, decision_event_ref: "decision" },
    state: "RAW_STATE_SNAPSHOT", proposal: { secret: "RAW_PROPOSAL_SNAPSHOT" }, changes: "RAW_CHANGE_SNAPSHOT", life_version: 77,
  });
  assert.match(review.querySelector(".companion-decision-summary").textContent, /Wait until/);
  assert.match(review.querySelector(".companion-proposed-contact").textContent, /Alice.*Ask about the project/);
  assert.match(review.querySelector(".companion-contact-outcome").textContent, /1/);
  assert.match(review.querySelector(".companion-transaction").textContent, /\u5df2\u63d0\u4ea4/);
  assert.equal(review.querySelectorAll("button").length, 3);
  assert.ok(review.querySelectorAll("button").every((item) => !item.disabled));
  assert.equal(review.querySelectorAll("details").length, 0);
  assert.equal(review.querySelector(".companion-stages"), null);
  assert.equal(review.querySelector(".muted"), null);
  assert.doesNotMatch(review.textContent, /RAW_|life_version|1\. |2\. |3\. /);
});

test("review preserves explicit unknown and missing outcomes without disabled source buttons or invented zero receipts", () => {
  const ui = page();
  const review = ui.panel.review({ review_ref: "missing", status: "unknown", contacts_truncated: true,
    contacts: [{ attempt_ref: "unknown", status: "unknown", confirmed_count: null }] });
  assert.match(review.textContent, /\u672a\u77e5/);
  assert.match(review.textContent, /\u672a\u8bb0\u5f55/);
  assert.match(review.textContent, /\u539f\u751f\u8f6e\u6b21\u672a\u5173\u8054/);
  assert.ok(review.querySelectorAll(".partial-notice").length >= 3);
  assert.equal(review.querySelectorAll("button").length, 0);
  assert.equal(review.querySelector(".companion-contact-outcome"), null);
  const fallback = ui.panel.review(null, { decision_summary: "Captured conclusion" });
  assert.match(fallback.textContent, /\u72ec\u7acb\u590d\u76d8\u8bb0\u5f55\u7f3a\u5931/);
  assert.match(fallback.querySelector(".companion-transaction").textContent, /\u672a\u8bb0\u5f55/);
});

test("conversation suppresses only successful send calls matched to displayed confirmed deliveries", () => {
  const ui = page();
  const bundle = nativeBundle("send");
  const delivery = bundle.inspection.outputs[0];
  const matched = { tool_name: "send_msg", status: "succeeded", call_event_ref: "send-tool", deliveries: [delivery] };
  bundle.inspection.tool_calls = [matched,
    { ...matched, call_event_ref: "unmatched", deliveries: [{ ...delivery, event_ref: "not-displayed" }] },
    { ...matched, call_event_ref: "failed", status: "failed" },
    { ...matched, call_event_ref: "not-send", tool_name: "lookup" },
  ];
  const flow = ui.panel.native(bundle);
  assert.equal(flow.querySelectorAll(".tool-record").length, 3);
  assert.equal(flow.querySelectorAll(".delivery-record").length, 1);
  assert.ok(flow.querySelectorAll(".tool-record").every((item) => !item.open));
  assert.equal(ui.panel.calls(bundle).filter((item) => item.classList.contains("tool-record")).length, 4);
});

test("activity sorts exact UTC instants across internal sessions and timestamps each call once", async () => {
  const ui = page();
  const time = "2026-10-29T04:02:40+00:00";
  const feed = activityPage(ui, { items: [
    activityInvocation("latest", time),
    { ...journalMessage("fractional"), session_ref: null, created_at: "2026-10-29T04:02:39.400000+00:00" },
    activityInvocation("earliest", "2026-10-29T04:02:39+00:00"),
  ] });
  await feed.controller.open(feed.target, { scope_ref: "scope" }); await flush();
  assert.deepEqual(feed.target.querySelectorAll(".activity-item").map((item) => item.dataset.recordKey), ["invocation:earliest", "message:fractional", "invocation:latest"]);
  const heading = feed.target.querySelectorAll(".activity-invocation summary").at(-1);
  assert.equal(heading.textContent.split(ui.panel.formatDate(time)).length - 1, 1);
});

test("confirmed output uses recorded speaker and keeps source-owned reply images inside its bubble", () => {
  const ui = page();
  const bundle = nativeBundle("output-structure");
  const quoted = { name: "quoted attachment", status: "captured", mime: "image/png", bytes: 128,
    url: `https://manage.example/api/llm-chat/sessions/events/source-input/attachments/input_${"d".repeat(32)}` };
  bundle.inspection.outputs[0] = { ...bundle.inspection.outputs[0], content: "Legacy fallback", images: [quoted],
    message: { speaker: "Recorded bot", role: "assistant", content: "My reply", images: [],
      reply_to: { event_ref: "source-input", speaker: "Alice", role: "participant", content: "The quoted message", images: [quoted],
        forwarded_messages: [{ speaker: "Original member", role: "participant", content: "Quoted merged record" }] },
    },
  };
  const output = ui.panel.native(bundle).querySelector(".delivery-record");
  assert.equal(output.querySelector(".message-speaker").textContent, "Recorded bot");
  assert.ok(output.classList.contains("message-right"));
  const reply = output.querySelector(".message-reply-preview");
  assert.equal(reply.querySelectorAll(".image-button").length, 0);
  reply.open = true;
  assert.equal(reply.querySelectorAll(".image-button").length, 1);
  assert.ok(reply.querySelector(".message-forward"));
  assert.equal(reply.nextElementSibling.className, "content-message-body");
  assert.match(reply.nextElementSibling.textContent, /My reply/);
  assert.equal(output.querySelectorAll(".image-button").length, 1);
});

test("review native action opens full request inspection rather than revealing its compact review again", async () => {
  const ui = page();
  const opened = [];
  const renderer = ui.companion.create({ ...ui.panel.hooks, number: String,
    eventButton: (_ref, title) => ui.panel.hooks.button(title, () => {}),
    selectEvidenceTurn: () => assert.fail("Native call detail must not only reveal the review"),
    openNative: (ref) => opened.push(ref),
  });
  const review = renderer.review({ review_ref: "native-review", status: "completed", contacts: [],
    native_turn: { turn_ref: "native-review-turn", session_ref: "reflection-session" },
    events: { state_event_ref: "state", proposal_event_ref: "proposal", decision_event_ref: "decision" },
  });
  const actions = review.querySelectorAll("button");
  assert.equal(actions.length, 1);
  assert.match(actions[0].textContent, /\u8c03\u7528\u8be6\u60c5/);
  await click(actions[0]);
  assert.deepEqual(opened, ["native-review-turn"]);
  const fallback = renderer.review({ review_ref: "event-only", contacts: [],
    events: { state_event_ref: "state", proposal_event_ref: "proposal", decision_event_ref: "decision" } });
  assert.equal(fallback.querySelectorAll("button").length, 1);
  assert.match(fallback.querySelector("button").textContent, /\u539f\u59cb\u8bb0\u5f55/);
});

function journalMessage(ref, score = null, extra = {}) {
  return { kind: "message", key: `message:${ref}`, revision: 1, scope_ref: "scope", session_ref: "ordinary", created_at: "2026-10-28T00:00:00Z",
    message: { message_ref: ref, direction: "incoming", speaker: { name: "Alice", role: "participant" }, content: `ordinary ${ref}`, content_available: true, content_truncated: false,
      decisions: [{ decision_ref: `batch:${ref}`, status: "low_score", score, threshold: 0.5, confidence: null, admitted: false, batch_count: 2 }], ...extra } };
}

test("ordinary low-score messages remain visible and null scores never become zero", async () => {
  const ui = page();
  const feed = activityPage(ui, { items: [journalMessage("zero", 0), journalMessage("missing", null)] });
  await feed.controller.open(feed.target, { scope_ref: "scope" }); await flush();
  const cards = feed.target.querySelectorAll(".message-score");
  assert.equal(cards.length, 2);
  const zero = cards.find((item) => item.dataset.decisionRef === "batch:zero");
  const missing = cards.find((item) => item.dataset.decisionRef === "batch:missing");
  assert.equal(Number.parseFloat(zero.textContent), 0);
  assert.ok(Number.isNaN(Number.parseFloat(missing.textContent)));
  assert.match(feed.target.textContent, /ordinary zero/);
  assert.equal(feed.nativeCalls.length, 0);
  assert.equal(feed.calls.filter((path) => path.includes("/messages/")).length, 0);
});

test("full saved messages load only on expansion and unchanged revisions retain their DOM", async () => {
  const ui = page();
  const preview = journalMessage("long", null, { content_truncated: true, content_chars: 9000 });
  const feed = activityPage(ui, { request(path) {
    if (path.includes("/messages/long")) return { item: { ...preview.message, content: "Full saved original text", content_truncated: false } };
    return { items: [preview], change_cursor: "m:1", next_cursor: null };
  } });
  await feed.controller.open(feed.target, { scope_ref: "scope" }); await flush();
  assert.equal(feed.calls.length, 1);
  feed.target.querySelector(".journal-full-message").open = true; await flush();
  const full = feed.target.querySelector(".journal-full-message");
  assert.equal(full.open, true);
  assert.match(full.textContent, /Full saved original text/);
  await feed.controller.refresh(); await flush();
  assert.equal(feed.target.querySelector(".journal-full-message"), full);
  assert.equal(feed.calls.filter((path) => path.includes("/messages/long")).length, 1);
});

test("complete short legacy text retains on-demand source details without a truncation requirement", async () => {
  const ui = page();
  const preview = journalMessage("legacy-short", null, { detail_available: true, content_truncated: false });
  const feed = activityPage(ui, { request(path) {
    if (path.includes("/messages/legacy-short")) return { item: { ...preview.message, content: "Full source and its preserved references" } };
    return { items: [preview], change_cursor: "m:1", next_cursor: null };
  } });
  await feed.controller.open(feed.target, { scope_ref: "scope" }); await flush();
  assert.equal(feed.calls.length, 1);
  feed.target.querySelector(".journal-full-message").open = true; await flush();
  assert.match(feed.target.querySelector(".journal-full-message").textContent, /Full source and its preserved references/);
  assert.equal(feed.calls.filter((path) => path.includes("/messages/legacy-short")).length, 1);
});

test("collapsed model, request and tool cards do not construct invocation bodies", () => {
  const ui = page();
  const flow = ui.panel.native(nativeBundle("lazy"));
  const model = flow.querySelector(".model-record");
  const tool = flow.querySelector(".tool-record");
  assert.equal(model.querySelector(".invocation-content"), null);
  assert.equal(tool.querySelector(".invocation-content"), null);
  model.open = true;
  assert.equal(model.querySelectorAll(".invocation-content").length, 1);
  const request = model.querySelector(".call-panel details") || model.querySelectorAll("details").find((item) => item.dataset.detailKey === "request-messages");
  assert.ok(request);
  assert.equal(request.querySelector(".invocation-content"), null);
  request.open = true;
  assert.equal(request.querySelectorAll(".invocation-content").length, 1);
  tool.open = true;
  assert.equal(tool.querySelectorAll(".invocation-content").length, 2);
});

test("journal-backed turns do not duplicate native input or confirmed deliveries", () => {
  const ui = page();
  const bundle = nativeBundle("journal-covered");
  bundle.inspection.turn.message_directions_in_timeline = { incoming: true, outgoing: true };
  const flow = ui.panel.native(bundle);
  assert.equal(flow.querySelectorAll(".input-record").length, 0);
  assert.equal(flow.querySelectorAll(".delivery-record").length, 0);
  assert.equal(flow.querySelectorAll(".model-record").length, 1);
  assert.equal(flow.querySelectorAll(".tool-record").length, 1);
});

test("atomic calls do not create question or reminder wrappers in the group stream", async () => {
  const ui = page();
  const feed = activityPage(ui, { items: [activityInvocation("ask_question", undefined, "tool"), activityInvocation("send_msg", undefined, "tool")] });
  await feed.controller.open(feed.target, { scope_ref: "scope" }); await flush();
  assert.equal(feed.target.querySelectorAll(".activity-invocation").length, 2);
  assert.equal(feed.target.querySelectorAll(".activity-question, .activity-turn, .activity-reminder").length, 0);
  assert.equal(feed.nativeCalls.length, 0);
});

test("older pages keep summary and mounted-body bounds instead of accumulating history DOM", async () => {
  const ui = page();
  const feed = activityPage(ui, { request(path) {
    const pageNumber = Number(new URL(path, "https://example.test").searchParams.get("cursor") || 0);
    const items = Array.from({ length: 40 }, (_, index) => {
      const sequence = pageNumber * 40 + index;
      return { ...journalMessage(`bounded-${sequence}`), created_at: new Date(Date.UTC(2026, 9, 28) - sequence * 60000).toISOString() };
    });
    return { items, change_cursor: "bounded:1", next_cursor: pageNumber < 7 ? String(pageNumber + 1) : null };
  } });
  await feed.controller.open(feed.target, { scope_ref: "scope" }); await flush();
  for (let pageNumber = 0; pageNumber < 7; ++pageNumber) await click(feed.target.querySelector(".activity-controls button"));
  const rows = feed.target.querySelectorAll(".activity-item");
  assert.ok(rows.length <= 240);
  assert.ok(rows.filter((row) => row.children.length).length <= 60);
  assert.equal(feed.nativeCalls.length, 0);
  assert.match(feed.target.querySelector(".activity-controls").textContent, /返回最新记录/);
});

test("detail LRU reclaims closed bundles while selected evidence remains pinned", async () => {
  const ui = page();
  const feed = activityPage(ui);
  await feed.controller.open(feed.target, { scope_ref: "scope" });
  feed.controller.select("selected");
  await feed.controller.bundle("selected");
  for (let index = 0; index < 24; ++index) await feed.controller.bundle(`cached-${index}`);
  const before = feed.nativeCalls.length;
  await feed.controller.bundle("selected");
  await feed.controller.bundle("cached-23");
  assert.equal(feed.nativeCalls.length, before);
  await feed.controller.bundle("cached-0");
  assert.equal(feed.nativeCalls.length, before + 1);
});

test("payload chunks append with a digest and keep at most eight rendered chunks", async () => {
  const ui = page();
  const calls = [];
  ui.panel.configureRequest(async (path) => {
    calls.push(path);
    const offset = Number(new URL(path, "https://example.test").searchParams.get("offset"));
    return { item: { format: "text", data: String(offset).padStart(4, "0"), offset, next_offset: offset < 36 ? offset + 4 : null, total_chars: 40, digest: "stable-digest", revision: 7 } };
  });
  ui.panel.payload.open("payload", "Saved request", "", nativeBundle("payload")); await flush();
  const first = ui.document.getElementById("payload-reader").firstElementChild;
  await ui.panel.payload.load();
  assert.equal(ui.document.getElementById("payload-reader").firstElementChild, first);
  for (let index = 0; index < 8; ++index) await ui.panel.payload.load();
  assert.equal(ui.panel.payload.get().chunks.length, 10);
  assert.equal(ui.document.getElementById("payload-reader").children.length, 8);
  assert.ok(calls.slice(1).every((path) => path.includes("digest=stable-digest")));
  assert.equal(ui.panel.payload.get().next, null);
});

test("payload digest changes reject mixed-version chunks without losing loaded content", async () => {
  const ui = page();
  let reads = 0;
  ui.panel.configureRequest(async (path) => {
    const offset = Number(new URL(path, "https://example.test").searchParams.get("offset"));
    return { item: { format: "text", data: "safe", offset, next_offset: offset ? null : 4, total_chars: 8, digest: ++reads === 1 ? "old" : "new", revision: 1 } };
  });
  ui.panel.payload.open("payload", "Saved request", "", nativeBundle("payload")); await flush();
  await assert.rejects(ui.panel.payload.load(), /记录版本已更新/);
  assert.equal(ui.panel.payload.get().chunks.length, 1);
  assert.equal(ui.panel.payload.get().chunks[0], "safe");
});

test("visible journal images load exact revisions without an explicit click and reuse bytes for preview", async () => {
  const ui = page();
  const downloads = [];
  ui.panel.configureRequest(async (path, options) => {
    assert.equal(options.responseType, "blob"); downloads.push(path);
    return new Blob([new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10, 0, 0, 0, 0])], { type: "image/png" });
  });
  const feed = activityPage(ui, { items: [journalMessage("private-image", null, { source_revision: 3, images: [{ index: 0, loadable: true }] })] });
  await feed.controller.open(feed.target, { scope_ref: "scope" }); await flush();
  assert.deepEqual(downloads, []);
  const image = feed.target.querySelector(".journal-images button");
  ui.visibility(image, true); await flush();
  assert.deepEqual(downloads, ["/scopes/scope/messages/private-image/images/0?revision=3"]);
  await click(image);
  assert.equal(downloads.length, 1);
  assert.equal(ui.document.getElementById("image-dialog").open, true);
});

test("revoked journal images never create a download or borrow a native audit attachment", async () => {
  const ui = page();
  const downloads = [];
  ui.panel.configureRequest(async (path) => { downloads.push(path); throw new Error("Unexpected image read"); });
  const feed = activityPage(ui, { items: [journalMessage("revoked-image", null, { source_revision: 4, images: [{ index: 0, loadable: false }] })] });
  await feed.controller.open(feed.target, { scope_ref: "scope" }); await flush();
  assert.equal(feed.target.querySelector(".journal-images button"), null);
  assert.deepEqual(downloads, []);
});

test("indexed native audit images keep their event attachment rather than becoming unavailable journal images", async () => {
  const ui = page();
  const downloads = [];
  const attachment = `input_${"a".repeat(32)}`;
  ui.panel.configureRequest(async (path, options) => {
    assert.equal(options.responseType, "blob"); downloads.push(path);
    return new Blob([new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10, 0, 0, 0, 0])], { type: "image/png" });
  });
  const record = journalMessage("legacy-indexed", null, {
    event_ref: "native-input",
    images: [{ event_ref: "native-input", index: 1, source: "direct", mime: "image/png", name: "Original image",
      url: `https://manage.example/api/llm-chat/sessions/events/native-input/attachments/${attachment}` }],
  });
  const feed = activityPage(ui, { items: [record] });
  await feed.controller.open(feed.target, { scope_ref: "scope" }); await flush();
  const image = feed.target.querySelector(".images button");
  assert.ok(image);
  await click(image);
  assert.deepEqual(downloads, [`/events/native-input/attachments/${attachment}`]);
});

test("covered inputs do not hide unavailable outgoing bodies or labelled legacy output", () => {
  const ui = page();
  const bundle = nativeBundle("input-covered");
  bundle.inspection.turn.message_directions_in_timeline = { incoming: true, outgoing: false };
  bundle.inspection.outputs.push({ event_ref: "legacy-output", source: "assistant_output", content: "Saved legacy model output", capture_status: "captured" });
  const flow = ui.panel.native(bundle);
  assert.equal(flow.querySelectorAll(".input-record").length, 0);
  assert.match(flow.querySelector(".delivery-record").textContent, /confirmed input-covered/);
  const legacy = flow.querySelector(".activity-preparation");
  assert.ok(legacy);
  assert.match(legacy.querySelector("summary").textContent, /历史摘要/);
  legacy.open = true;
  assert.match(legacy.textContent, /Saved legacy model output/);
});

test("incomplete input coverage hides only exact represented events and retains missing supplements", () => {
  const ui = page();
  const bundle = nativeBundle("partial-input");
  bundle.inspection.turn.message_directions_in_timeline = { incoming: false, outgoing: true };
  bundle.inspection.turn.message_event_refs = { incoming: ["partial-input-input"], outgoing: [] };
  bundle.events.push({ ...input("unarchived-supplement", "Unarchived supplement input"), sequence: 2 });
  const flow = ui.panel.native(bundle);
  assert.equal(flow.querySelectorAll(".input-record").length, 1);
  assert.match(flow.querySelector(".input-record").textContent, /Unarchived supplement input/);
  assert.doesNotMatch(flow.textContent, /question partial-input/);
  assert.equal(flow.querySelectorAll(".delivery-record").length, 0);
});

test("partial outgoing coverage filters exact delivery refs in both conversation and tool detail", () => {
  const ui = page();
  const bundle = nativeBundle("partial-output");
  bundle.inspection.turn.message_directions_in_timeline = { incoming: true, outgoing: false };
  bundle.inspection.turn.message_event_refs = { incoming: [], outgoing: ["partial-output-delivery"] };
  const missing = { event_ref: "unarchived-delivery", source: "message_delivery", content: "Unarchived confirmed output", capture_status: "captured" };
  bundle.inspection.outputs.push(missing);
  bundle.events.push({ event_ref: "unarchived-delivery", sequence: 5, event_type: "message_delivery" });
  bundle.inspection.tool_calls[0].deliveries = [bundle.inspection.outputs[0], missing];
  const flow = ui.panel.native(bundle);
  assert.equal(flow.querySelectorAll(".delivery-record").length, 1);
  assert.match(flow.querySelector(".delivery-record").textContent, /Unarchived confirmed output/);
  assert.doesNotMatch(flow.textContent, /confirmed partial-output/);
  const tool = ui.panel.calls(bundle).find((card) => card.classList.contains("tool-record"));
  tool.open = true;
  assert.equal(tool.querySelectorAll(".delivery-record").length, 1);
  assert.match(tool.querySelector(".delivery-record").textContent, /Unarchived confirmed output/);
});

test("ID-only outgoing receipts never borrow native request text as per-receipt content", async () => {
  const ui = page();
  const feed = activityPage(ui, { items: [journalMessage("receipt-only", null, {
    direction: "outgoing", speaker: { name: "Bot", role: "assistant" }, content_available: false,
    content: "Never copy a delivery request into this receipt", decisions: [],
  })] });
  await feed.controller.open(feed.target, { scope_ref: "scope" }); await flush();
  const message = feed.target.querySelector(".journal-message");
  assert.ok(message.classList.contains("message-right"));
  assert.doesNotMatch(message.textContent, /Never copy a delivery request/);
  assert.equal(feed.nativeCalls.length, 0);
});

test("message coverage revisions refresh selected inspection even when native bundle revision is unchanged", () => {
  const ui = page();
  let renders = 0;
  ui.panel.observeWorkspaceRender(() => { ++renders; });
  const bundle = nativeBundle("coverage-revision");
  bundle.activity = { revision: 100, turn: { message_directions_in_timeline: { incoming: false, outgoing: false } } };
  ui.panel.inspect(bundle);
  assert.equal(renders, 1);
  bundle.activity = { revision: 101, turn: { message_directions_in_timeline: { incoming: true, outgoing: false } } };
  ui.panel.inspect(bundle);
  assert.equal(renders, 2);
  assert.equal(ui.panel.inspectionRevision(), 101);
  ui.panel.inspect(bundle);
  assert.equal(renders, 2);
});
