import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { createContext, runInContext } from "node:vm";

const app = readFileSync(new URL("../plugins/llm_chat/webui_sessions/app.js", import.meta.url), "utf8");
const content = readFileSync(new URL("../plugins/llm_chat/webui_sessions/content.js", import.meta.url), "utf8");
const companion = readFileSync(new URL("../plugins/llm_chat/webui_sessions/companion.js", import.meta.url), "utf8");
const navigation = readFileSync(new URL("../plugins/llm_chat/webui_sessions/navigation.js", import.meta.url), "utf8");
const activity = readFileSync(new URL("../plugins/llm_chat/webui_sessions/activity.js", import.meta.url), "utf8");
const settings = readFileSync(new URL("../plugins/llm_chat/webui_sessions/settings.js", import.meta.url), "utf8");

function page(options = {}) {
  function descendants(element) {
    return element.children.flatMap((child) => [child, ...descendants(child)]);
  }
  function matches(element, selector) {
    const parts = selector.trim().split(/\s+/);
    const last = parts.pop();
    const own = (item, part) => {
      if (part === "[data-focus-key]") return Boolean(item.dataset.focusKey);
      if (part === "[data-record-key]") return Boolean(item.dataset.recordKey);
      if (part === "[data-delivery-event-ref]") return Boolean(item.dataset.deliveryEventRef);
      if (part === "[role=tab]") return item.attributes.role === "tab";
      if (part === "[aria-current=true]") return item.attributes["aria-current"] === "true";
      if (part.endsWith("[open]")) return item.open && own(item, part.slice(0, -6));
      if (part.startsWith("#")) return item.id === part.slice(1);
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
      this.value = "";
      this.open = false;
      this.hidden = false;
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
    get src() { return this.attributes.src || ""; }
    set src(value) { this.attributes.src = String(value); }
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
      return Math.max(this.clientHeight, (document.feedOffset || 0) + this.querySelectorAll(".activity-item").filter((item) => !item.hidden).reduce((sum, item) => sum + Number(item.dataset.fixtureHeight || 100), 0));
    }
    getBoundingClientRect() {
      if (this.classList.contains("inspector")) return { top: 0, bottom: 600, height: 600 };
      if (this.hidden) return { top: 0, bottom: 0, height: 0 };
      if (this.dataset.activityKey) {
        const position = this.parentElement?.children.indexOf(this) || 0;
        const preceding = this.parentElement.children.slice(0, position).filter((item) => !item.hidden).reduce((sum, item) => sum + Number(item.dataset.fixtureHeight || 100), 0);
        const height = Number(this.dataset.fixtureHeight || 100);
        const top = (document.feedOffset || 0) + preceding - (this.closest(".inspector")?.scrollTop || 0);
        return { top, bottom: top + height, height };
      }
      const row = this.closest(".activity-item");
      if (row) return row.getBoundingClientRect();
      return { top: 0, bottom: 100, height: 100 };
    }
    getClientRects() {
      if (!this.isConnected) return [];
      for (let item = this; item; item = item.parentElement) {
        if (item.hidden) return [];
        if (item.tagName === "DETAILS" && !item.open && item !== this && !item.querySelector("summary")?.contains(this)) return [];
        if (item.classList.contains("inspector") && media.matches && workspace.dataset.view === "list") return [];
      }
      return [this.getBoundingClientRect()];
    }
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
  document.activeElement = document.body;
  document.createElement = (tag) => new Element(tag);
  document.createElementNS = (_namespace, tag) => new Element(tag);
  document.createTextNode = (value) => {
    const element = new Element("text");
    element.textContent = value;
    return element;
  };
  const workspace = new Element("div");
  workspace.className = "workspace";
  workspace.id = "sessions-workspace";
  workspace.dataset.view = "detail";
  document.body.append(workspace);
  const elements = new Map([["sessions-workspace", workspace]]);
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
  const reader = new Element("div"); reader.className = "reader-panel"; workspace.append(reader);
  const inspector = new Element("section"); inspector.className = "inspector";
  inspector.append(document.getElementById("io-view")); reader.append(inspector);
  document.querySelectorAll = (selector) => document.body.querySelectorAll(selector);
  document.querySelector = (selector) => document.body.querySelector(selector);
  const window = new EventTarget();
  const bridgeMessages = [];
  window.parent = options.frame ? { postMessage(message, origin) { bridgeMessages.push({ message, origin }); } } : window;
  window.scrollTo = () => {};
  const media = new EventTarget();
  media.matches = Boolean(options.narrow);
  window.matchMedia = () => media;
  class Observer { observe() {} unobserve() {} disconnect() {} }
  const intersections = new Set(), mutations = new Set();
  class IntersectionObserver extends Observer {
    constructor(callback) { super(); this.callback = callback; this.targets = new Set(); intersections.add(this); }
    observe(target) { this.targets.add(target); }
    unobserve(target) { this.targets.delete(target); }
    disconnect() { this.targets.clear(); }
  }
  class MutationObserver extends Observer {
    constructor(callback) { super(); this.callback = callback; mutations.add(this); }
    observe() { this.active = true; }
    disconnect() { this.active = false; }
  }
  let notifyResize = () => {};
  class ResizeObserver extends Observer { constructor(callback) { super(); notifyResize = callback; } }
  let objectSequence = 0;
  const objectURLs = new Set(), revokedURLs = [];
  class BrowserURL extends URL {
    static createObjectURL() { const value = `blob:fixture-${++objectSequence}`; objectURLs.add(value); return value; }
    static revokeObjectURL(value) { objectURLs.delete(value); revokedURLs.push(value); }
  }
  let apiFetch = () => new Promise(() => {});
  let clock = Date.now();
  class BrowserDate extends Date { static now() { return clock; } }
  let animationId = 0;
  const animationFrames = new Set();
  let timerSequence = 0, uuidSequence = 0;
  const timers = new Map(), sockets = [];
  class WebSocket {
    constructor(url) { this.url = url; sockets.push(this); }
    close() { this.closed = true; }
    open() { this.onopen?.(); }
    message(data) { this.onmessage?.({ data: typeof data === "string" ? data : JSON.stringify(data) }); }
    end(code = 1006) { this.onclose?.({ code }); }
  }
  const sandbox = createContext({
    window, document, URL: BrowserURL, URLSearchParams, AbortController, AbortSignal, DOMException, Blob,
    Date: BrowserDate,
    IntersectionObserver, MutationObserver, ResizeObserver, queueMicrotask,
    requestAnimationFrame(callback) { const id = ++animationId; animationFrames.add(id); queueMicrotask(() => { if (animationFrames.delete(id)) callback(); }); return id; },
    cancelAnimationFrame(id) { animationFrames.delete(id); },
    setTimeout(callback, delay) { const id = ++timerSequence; timers.set(id, { callback, delay }); return id; },
    clearTimeout(id) { timers.delete(id); },
    crypto: { randomUUID: () => `subscription-${++uuidSequence}` },
    ...(options.realtime ? { WebSocket } : {}),
    fetch: (...args) => apiFetch(...args),
  });
  runInContext(content, sandbox);
  sandbox.SessionContent = window.SessionContent;
  runInContext(companion, sandbox);
  sandbox.SessionCompanion = window.SessionCompanion;
  runInContext(navigation, sandbox);
  sandbox.SessionTree = window.SessionTree;
  runInContext(activity, sandbox);
  sandbox.SessionActivity = window.SessionActivity;
  runInContext(settings, sandbox);
  sandbox.SessionSettings = window.SessionSettings;
  runInContext(app + `
    const renderSessionWorkspace = renderWorkspace;
    const renderSessionList = renderTurns;
    renderTurns = () => {};
    renderSession = () => {};
    let fixtureBundle = { inspection: { turn: { user_name: "Alice", status: "running" }, outputs: [] }, events: [] };
    const renderInputPanel = () => {
      const fresh = node("div"); fresh.append(renderNativeFlow(fixtureBundle));
      SessionContent.reconcile($("io-view"), fresh);
    };
    renderWorkspace = renderInputPanel;
    globalThis.panel = {
      render(events) { fixtureBundle.events = events; renderInputPanel(); },
      refresh(events) { fixtureBundle.events = events; refreshPanels(); },
      formatDate: date,
      native: renderNativeFlow,
      review: (item, fallback, bundle) => companionRenderer.review(item, fallback, bundle),
      calls: (bundle) => timelineCalls(true, bundle).map((entry) => entry.card()),
      hooks: { node, button, disclosure, badge, date, duration, traceIcon, showError, renderCall: renderInlineCall, appendMessageImages: appendActivityImages, messageCoverage: messageTimelineCoverage },
      configureRequest(fn) { request = fn; },
      showWorkspace() { renderWorkspace = renderSessionWorkspace; renderTurns = renderSessionList; },
      loadScopes,
      pollActivity,
      selectSession,
      selection: () => ({ scope: state.scope, session: state.session, detail: state.detail }),
      refreshImages: refreshVisibleAttachments,
    };
  `, sandbox);
  return { panel: sandbox.panel, document, window, Element, activity: window.SessionActivity, navigation: window.SessionTree, companion: window.SessionCompanion, settings: window.SessionSettings,
    sockets, timers, bridgeMessages,
    setNarrow(value) { media.matches = value; media.dispatchEvent(new Event("change")); },
    advanceTime(ms) { clock += ms; },
    async runTimers(delay) { for (const [id, timer] of [...timers]) if (timer.delay === delay && timers.delete(id)) timer.callback(); await flush(); },
    parentMessage(data, origin = "https://manage.example") {
      const event = new Event("message"); Object.defineProperties(event, { data: { value: data }, source: { value: window.parent }, origin: { value: origin } }); window.dispatchEvent(event);
    },
    configureFetch(fn) { apiFetch = fn; },
    visibility(target, visible) { for (const observer of intersections) if (observer.targets.has(target)) observer.callback([{ target, isIntersecting: visible }]); },
    mutations() { for (const observer of mutations) if (observer.active) observer.callback([]); },
    resize(target) { notifyResize([{ target }]); },
    objectURLs, revokedURLs,
    cards: () => document.getElementById("io-view").querySelectorAll(".input-record") };
}

function input(ref, content, steering) {
  return {
    event_ref: ref, event_type: "user_input", preview: content,
    message: { speaker: "Alice", role: "participant", content, reply_to: null, forwarded_messages: [], images: [], mentions: [], truncated: false },
    ...(steering ? { steering } : {}),
  };
}

function capturedImage(ref, index, extra = {}) {
  return { event_ref: ref, index, mime: "image/png", url: `/api/llm-chat/sessions/events/${ref}/attachments/input_${index.toString(16).padStart(32, "0")}`, ...extra };
}

test("numbered pictures occupy their text positions without repeated image placeholders", () => {
  const ui = page(), event = input("pictures", "Before [图片 1] between [图片 2] after.");
  event.message.images = [capturedImage("pictures", 2), capturedImage("pictures", 1)];
  ui.panel.render([event]);
  const body = ui.cards()[0].querySelector(".content-message-body");
  const pictures = body.querySelectorAll(".content-inline-image .image-button");
  assert.equal(pictures.length, 2);
  assert.match(pictures[0].dataset.focusKey, /input_0{31}1$/);
  assert.match(pictures[1].dataset.focusKey, /input_0{31}2$/);
  assert.match(body.textContent, /Before.*between.*after\./);
  assert.doesNotMatch(body.textContent, /\[图片 [12]\]/);
  assert.ok(body.querySelectorAll(".images").every((grid) => grid.childNodes.length));
});

test("picture placement preserves literal bracket text, inline code and visual descriptions", () => {
  const ui = page(), event = input("literal-picture", "Keep [Image] and `[Image]` as examples. [图片 1: 红色路牌]");
  event.message.images = [capturedImage("literal-picture", 1)];
  ui.panel.render([event]);
  const body = ui.cards()[0].querySelector(".content-message-body");
  assert.equal((body.textContent.match(/\[Image\]/g) || []).length, 2);
  assert.match(body.textContent, /红色路牌/);
  assert.equal(body.querySelectorAll(".content-inline-image .image-button").length, 1);
});

test("picture placeholders remain visible without an authorized source and unavailable images keep a fallback", () => {
  const ui = page(), missing = input("missing-picture", "Before [图片 1] after.");
  missing.message.images = [capturedImage("missing-picture", 1, { url: "https://untrusted.example/picture.png" })];
  ui.panel.render([missing]);
  assert.match(ui.cards()[0].textContent, /\[图片 1\]/);
  assert.equal(ui.cards()[0].querySelector(".image-button"), null);
  const unavailable = input("unavailable-picture", "Before [图片 1] after.");
  unavailable.message.images = [capturedImage("unavailable-picture", 1, { status: "unavailable" })];
  ui.panel.render([unavailable]);
  assert.match(ui.cards()[0].textContent, /原图不可用/);
  assert.doesNotMatch(ui.cards()[0].textContent, /\[图片 1\]/);
});

test("quoted and direct pictures stay inside their own message bodies", () => {
  const ui = page(), event = input("owned-pictures", "Direct [图片 2] message.");
  event.message.images = [capturedImage("owned-pictures", 2)];
  event.message.reply_to = { speaker: "Bob", content: "Quoted [图片 1] message.", images: [capturedImage("owned-pictures", 1)] };
  ui.panel.render([event]);
  const quote = ui.cards()[0].querySelector(".message-reply-preview"); quote.open = true;
  assert.match(quote.querySelector(".content-inline-image .image-button").dataset.focusKey, /input_0{31}1$/);
  assert.match(ui.cards()[0].querySelectorAll(".content-inline-image .image-button").at(-1).dataset.focusKey, /input_0{31}2$/);
  assert.ok(ui.cards()[0].querySelectorAll(".content-message-body").every((body) => !/\[图片 [12]\]/.test(body.textContent)));
});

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
  assert.match(supplement.textContent, /轮次失败/);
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
function sessionFetch(ui, handler) {
  ui.configureFetch(async (path, options) => {
    const relativePath = path.slice("/api/llm-chat/sessions".length);
    const data = await handler(relativePath, options);
    return { ok: true, json: async () => data };
  });
}

test("submitting filters while scopes load preserves focus and queries the first scope with those filters", async () => {
  const ui = page({ narrow: true }); ui.panel.showWorkspace();
  const calls = [];
  let scopeSignal, resolveScopes;
  sessionFetch(ui, (path, { signal }) => {
    calls.push(path);
    const url = new URL(path, "https://example.test");
    if (url.pathname === "/scopes") {
      scopeSignal = signal;
      return new Promise((resolve) => { resolveScopes = resolve; });
    }
    assert.equal(url.pathname, "/scopes/scope/sessions");
    assert.equal(url.searchParams.get("member"), "Alice");
    return { items: [{ session_ref: "matched", sequence: 1 }] };
  });
  const load = ui.panel.loadScopes();
  assert.ok(resolveScopes);
  const advanced = ui.document.getElementById("session-advanced");
  const summary = new ui.Element("summary");
  const member = ui.document.getElementById("session-search-member");
  advanced.append(summary, member); advanced.open = true;
  member.value = "Alice"; member.focus();
  ui.document.getElementById("session-search-form").dispatchEvent(new Event("submit", { cancelable: true }));
  await flush();
  assert.equal(scopeSignal.aborted, false);
  assert.equal(ui.document.activeElement, summary);
  assert.equal(calls.length, 1);
  resolveScopes({ items: [{ scope_ref: "scope" }] }); await load;
  assert.equal(ui.document.getElementById("turn-list").querySelector("button").dataset.recordKey, "matched");
  assert.equal(ui.document.activeElement, summary);
});

function nativeBundle(ref, purpose = "chat") {
  return {
    revision: 1,
    inspection: {
      turn: { turn_ref: ref, purpose, status: "completed", trigger_kind: purpose === "chat" ? "message" : purpose },
      persona: { name: `Bot ${ref}` },
      model_calls: [{ model: `model-${ref}`, status: "succeeded", request_event_ref: `${ref}-request`, response_event_ref: `${ref}-response`, output_preview: "generated", input_deferred: false, input_display: { kind: "messages", items: [{ role: "user", content: `question ${ref}` }], truncated: false } }],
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
function activityTurn(ref, timestamp = "2026-10-28T00:00:00Z", relation = "direct") {
  return { kind: "turn", key: `turn:${ref}`, revision: 1, created_at: timestamp, scope_ref: "scope", session_ref: "ordinary", relation,
    turn: { turn_ref: ref, sequence: 1, purpose: relation === "reminder" ? "reminder" : "chat", status: "completed" } };
}
function legacyReadingMessage(ref, content, fields = {}) {
  return { event_ref: ref, direction: "incoming", speaker: { name: "Alice", role: "user" }, content,
    content_available: true, content_truncated: false, images: [], delivery: null, ...fields };
}
function activityPage(ui, options = {}) {
  const target = ui.document.getElementById("activity-test");
  target.className = "inspector";
  const reader = new ui.Element("div"); reader.className = "reader-panel";
  target.parentElement.insertBefore(reader, target); reader.append(target);
  const calls = [];
  const nativeCalls = [];
  const controller = ui.activity.create({
    ...ui.panel.hooks,
    request: async (path, requestOptions) => {
      calls.push(path);
      const result = options.request ? await options.request(path, requestOptions) : { items: options.items || [], next_cursor: null };
      if (!path.includes("/turns?")) return result;
      return { change_cursor: "test:1", removed_keys: [], ...result, items: (result.items || []).map((item) => ({ revision: 1, ...item })) };
    },
    async fetchTurn(ref, requestOptions) { nativeCalls.push(ref); const value = options.fetchTurn ? await options.fetchTurn(ref, requestOptions) : nativeBundle(ref); return { ...value, view: requestOptions.view || "reading" }; },
    renderNative: ui.panel.native,
    renderReview: (review) => ui.panel.hooks.node("div", "review-detail", `review detail ${review.review_ref}`),
    evidence: options.evidence || (() => {}),
    openNative: options.openNative,
  });
  return { target, controller: { ...controller, open: (element, selected, view = options.view || "activity") => controller.open(element, selected, view) }, calls, nativeCalls };
}

test("native bundle rendering keeps explicit persona and event order", () => {
  const ui = page();
  const flow = ui.panel.native(nativeBundle("other"));
  assert.match(flow.querySelector(".delivery-record").textContent, /Bot other/);
  assert.equal(flow.children[0].classList.contains("input-record"), true);
  assert.equal(flow.children[1].classList.contains("model-record"), true);
  assert.equal(flow.children[2].classList.contains("tool-record"), true);
  assert.equal(flow.children[3].classList.contains("delivery-record"), true);
});

test("visible rounds are readable without an expand action while archived reviews remain on demand", async () => {
  const ui = page();
  const review = { kind: "review", key: "review:r", scope_ref: "scope", session_ref: "ordinary", created_at: "2026-10-28T00:00:01Z", review: { review_ref: "r", status: "completed" } };
  const reminder = { ...activityTurn("scheduled", "2026-10-28T00:00:02Z", "reminder"), reminder: { goal: "remember", delivery: "dm", status: "active", destination: { type: "dm", platform_user_id: "user", is_source_scope: false } } };
  const uiFeed = activityPage(ui, { request(path) {
    if (path.includes("/reviews/")) return { item: { review_ref: "r", native_turn: { turn_ref: "reflection" } } };
    return { items: [activityTurn("first"), review, reminder], next_cursor: null };
  }, fetchTurn: async (ref) => nativeBundle(ref, ref === "reflection" ? "companion_reflection" : ref === "scheduled" ? "reminder" : "chat") });
  await uiFeed.controller.open(uiFeed.target, { session_ref: "ordinary" }); await flush();
  assert.match(uiFeed.calls[0], /view=activity/);
  assert.equal(uiFeed.target.querySelectorAll(".delivery-record").length, 2);
  assert.deepEqual(uiFeed.nativeCalls.sort(), ["first", "scheduled"]);
  uiFeed.target.querySelector(".model-record").open = true;
  assert.match(uiFeed.target.querySelector(".model-record").textContent, /generated/);
  assert.equal(uiFeed.calls.some((path) => path.includes("/reviews/")), false);
  const reviewDetails = uiFeed.target.querySelector(".activity-review details");
  reviewDetails.open = true; reviewDetails.dispatchEvent(new Event("toggle")); await flush();
  assert.match(reviewDetails.textContent, /review detail r/);
  assert.equal(reviewDetails.querySelectorAll(".model-record").length, 0);
  assert.equal(reviewDetails.querySelectorAll(".tool-record").length, 0);
  const scheduled = uiFeed.target.querySelectorAll(".activity-turn")[1];
  assert.match(scheduled.textContent, /\u975e\u672c\u9891\u9053\u9001\u8fbe/);
  assert.equal(scheduled.querySelector(".activity-preparation").open, false);
  assert.match(scheduled.querySelector(".delivery-record").textContent, /confirmed scheduled/);
});

test("a conversation opened while hidden loads when it becomes visible", async () => {
  const ui = page();
  const feed = activityPage(ui, { items: [journalMessage("foreground")] });
  ui.document.hidden = true;
  await feed.controller.open(feed.target, { session_ref: "ordinary" });
  assert.equal(feed.calls.length, 0);
  ui.document.hidden = false;
  feed.controller.setActive(true);
  await flush();
  assert.match(feed.target.querySelector(".journal-message").textContent, /ordinary foreground/);
  assert.equal(feed.calls.length, 1);
});

test("older pagination traverses empty pages and preserves disclosures, focus and selected feed nodes", async () => {
  const ui = page();
  let refreshCount = 0;
  const feed = activityPage(ui, { request(path) {
    const cursor = new URL(path, "https://example.test").searchParams.get("cursor");
    if (cursor === "older-1") return { items: [], next_cursor: "older-2" };
    if (cursor === "older-2") return { items: [activityTurn("old", "2026-10-27T00:00:00Z")], next_cursor: null };
    return { items: [activityTurn("current")], next_cursor: ++refreshCount ? "older-1" : null };
  } });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  const record = feed.target.querySelector(".activity-turn");
  const model = record.querySelector(".model-record");
  const request = model;
  request.open = true; request.querySelector("summary").focus();
  feed.target.scrollTop = 37;
  await click(feed.target.querySelector(".activity-controls button"));
  assert.equal(feed.target.querySelector(".activity-controls button").disabled, false);
  await click(feed.target.querySelector(".activity-controls button")); await flush();
  assert.equal(feed.target.querySelectorAll(".activity-turn").length, 2);
  await feed.controller.refresh(); await flush();
  assert.equal(feed.target.querySelectorAll(".activity-turn")[1], record);
  assert.equal(request.open, true);
  assert.equal(ui.document.activeElement, request.querySelector("summary"));
  assert.equal(record.getBoundingClientRect().top, -37);
  assert.equal(await feed.controller.reveal("current"), true);
  assert.equal(record.scrolledIntoView, true);
});

test("native bundle loads are bounded and cancelled when leaving the feed", async () => {
  const ui = page();
  let active = 0;
  let peak = 0;
  let aborted = 0;
  const feed = activityPage(ui, {
    items: Array.from({ length: 12 }, (_, index) => activityTurn(`turn-${index}`)),
    fetchTurn(_ref, { signal }) {
      ++active; peak = Math.max(peak, active);
      return new Promise((_resolve, reject) => signal.addEventListener("abort", () => {
        --active; ++aborted; reject(new DOMException("aborted", "AbortError"));
      }, { once: true }));
    },
  });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  assert.equal(peak, 3);
  feed.controller.cancel(); await flush();
  assert.equal(aborted, 3);
  assert.equal(active, 0);
  assert.equal(feed.target.querySelectorAll(".delivery-record").length, 0);
});

test("navigation contains only ordinary sessions and unassigned history stays inside channel info", async () => {
  const ui = page();
  const target = ui.document.getElementById("navigation-test");
  ui.navigation.create({ ...ui.panel.hooks, label: String, personaName: () => "Persona", selectSession() {} }).render(target, {
    scope: { scope_ref: "scope" }, newestFirst: true,
    sessions: [{ session_ref: "chat", purpose: "chat", sequence: 1 }, { session_ref: "review", purpose: "companion_reflection", sequence: 2 }, { session_ref: "task", purpose: "chat", reminder_task_ref: "task", sequence: 3 }],
  });
  assert.equal(target.querySelectorAll("button").length, 1);
  assert.equal(target.querySelectorAll("details").length, 0);
  const archiveTarget = ui.document.getElementById("archive-test");
  let pages = 0;
  const archive = ui.navigation.createReviewArchive({
    ...ui.panel.hooks, request: async () => (++pages === 1
      ? { items: [{ review_ref: "assigned", activity_association: "assigned" }], next_cursor: "next" }
      : { items: [{ review_ref: "orphan", activity_association: "unassigned", native_turn: { turn_ref: "orphan-turn" } }], next_cursor: null }),
    loadReview: async () => ({ review_ref: "orphan", native_turn: { turn_ref: "orphan-turn" } }),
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

test("changed native bundles preserve expanded calls, focus and reading offsets", async () => {
  const ui = page();
  let revision = 0;
  const feed = activityPage(ui, {
    request: async () => ({ items: [{ ...activityTurn("changing"), revision: ++revision }], change_cursor: `change:${revision}`, next_cursor: null }),
    fetchTurn: async (ref) => {
      const bundle = nativeBundle(ref);
      bundle.inspection.outputs[0].content = `confirmed revision ${revision}`;
      bundle.inspection.model_calls[0].output_preview = `Generated revision ${revision}.\n`.repeat(80);
      return bundle;
    },
  });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  const model = feed.target.querySelector(".model-record");
  feed.target.scrollTop = 63;
  model.open = true;
  model.querySelector("summary").focus();
  model.querySelector(".invocation-content").scrollTop = 21;
  await feed.controller.refresh(); await flush();
  const refreshed = feed.target.querySelector(".model-record");
  assert.equal(refreshed.open, true);
  assert.equal(ui.document.activeElement, refreshed.querySelector("summary"));
  assert.equal(feed.target.scrollTop, 63);
  assert.equal(refreshed.querySelector(".invocation-content").scrollTop, 21);
  assert.match(refreshed.textContent, /Generated revision 2/);
  assert.match(feed.target.querySelector(".delivery-record").textContent, /confirmed revision 2/);
});

test("unrecorded reminder occurrence remains a collapsed safe state without fabricated messages", async () => {
  const ui = page();
  let nativeReads = 0;
  const feed = activityPage(ui, {
    items: [{ kind: "reminder_occurrence", key: "occurrence:task:1", scope_ref: "scope", session_ref: "ordinary", created_at: "2026-10-28T00:00:00Z", recording_status: "missing",
      reminder: { task_ref: "task", goal: "remember", delivery: "channel", status: "active" }, occurrence: { sequence: 1, state: "pending" } }],
    fetchTurn: async () => { ++nativeReads; return nativeBundle("never"); },
  });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  const occurrence = feed.target.querySelector("details");
  assert.equal(occurrence.open, false);
  occurrence.open = true; occurrence.dispatchEvent(new Event("toggle")); await flush();
  assert.match(occurrence.textContent, /\u672a\u7559\u5b58\u539f\u751f\u8f6e\u6b21\u8bb0\u5f55/);
  assert.equal(feed.target.querySelectorAll(".delivery-record").length, 0);
  assert.equal(nativeReads, 0);
});

test("durable change cursors traverse updates without latest-page gap heuristics", async () => {
  const ui = page();
  const feed = activityPage(ui, { request(path) {
    const after = new URL(path, "https://example.test").searchParams.get("after");
    if (after === "c1") return { items: [activityTurn("middle", "2026-10-28T12:00:00Z")], change_cursor: "c2", has_more_changes: true };
    if (after === "c2") return { items: [activityTurn("newest", "2026-10-29T00:00:00Z")], change_cursor: "c3", has_more_changes: false };
    if (after === "c3") return { items: [], change_cursor: "c3", has_more_changes: false };
    return { items: [activityTurn("original")], change_cursor: "c1", next_cursor: null };
  } });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  await feed.controller.refresh(); await flush();
  const original = feed.target.querySelectorAll(".activity-turn")[0];
  await feed.controller.refresh(); await flush();
  assert.equal(feed.target.querySelectorAll(".activity-turn").length, 3);
  assert.equal(feed.target.querySelectorAll(".activity-turn")[0], original);
  assert.ok(feed.calls.some((path) => path.includes("after=c2")));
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

test("review renders recorded outcomes without implying an active workflow or inventing receipts", () => {
  const ui = page();
  const review = ui.panel.review({ review_ref: "missing", status: "active", contacts_truncated: true,
    contacts: [{ attempt_ref: "unknown", status: "unknown", confirmed_count: null }] });
  assert.match(review.textContent, /归档时未完结/);
  assert.match(review.textContent, /结果未知/);
  assert.doesNotMatch(review.textContent, /进行中|未记录|截断/);
  assert.equal(review.querySelectorAll("button").length, 0);
  assert.equal(review.querySelector(".companion-contact-outcome"), null);
  const fallback = ui.panel.review(null, { decision_summary: "Captured conclusion" });
  assert.match(fallback.textContent, /Captured conclusion/);
  assert.equal(fallback.querySelector(".companion-transaction"), null);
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
  assert.equal(ui.panel.calls(bundle).filter((item) => item.classList.contains("tool-record")).length, 4);
});

test("activity sorts numeric UTC instants and displays a review timestamp once", async () => {
  const ui = page();
  const reviewAt = "2026-10-29T04:02:40+00:00";
  const feed = activityPage(ui, { items: [
    { kind: "reminder", key: "reminder:a", session_ref: "ordinary", created_at: "2026-10-29T04:02:39.400000+00:00", reminder: { goal: "Later than its source" } },
    activityTurn("z-source", "2026-10-29T04:02:39+00:00"),
    { kind: "review", key: "review:r", scope_ref: "scope", session_ref: "ordinary", created_at: reviewAt, review: { review_ref: "r", started_at: reviewAt, status: "completed" } },
  ] });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  assert.deepEqual(feed.target.querySelectorAll(".activity-item").map((item) => item.dataset.recordKey), ["turn:z-source", "reminder:a", "review:r"]);
  const heading = feed.target.querySelector(".activity-review summary");
  const timestamp = ui.panel.formatDate(reviewAt);
  assert.equal(heading.textContent.split(timestamp).length - 1, 1);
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

test("review native action opens model and tool calls rather than revealing its compact review again", async () => {
  const ui = page();
  const opened = [];
  const renderer = ui.companion.create({ ...ui.panel.hooks, number: String,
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
});

function journalMessage(ref, extra = {}) {
  return { kind: "message", key: `message:${ref}`, revision: 1, scope_ref: "scope", session_ref: "ordinary", created_at: "2026-10-28T00:00:00Z",
    message: { message_ref: ref, direction: "incoming", speaker: { name: "Alice", role: "participant" }, content: `ordinary ${ref}`, content_available: true, content_truncated: false,
      ...extra } };
}

test("ordinary messages remain visible without a model turn or scoring badges", async () => {
  const ui = page();
  const feed = activityPage(ui, { items: [journalMessage("first"), journalMessage("second")] });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  assert.equal(feed.target.querySelectorAll(".message-score").length, 0);
  assert.match(feed.target.textContent, /ordinary first/);
  assert.match(feed.target.textContent, /ordinary second/);
  assert.equal(feed.nativeCalls.length, 0);
  assert.equal(feed.calls.filter((path) => path.includes("/messages/")).length, 0);
});

test("visible long text replaces only its preview and keeps images, focus and cached text", async () => {
  const ui = page();
  const prefix = "Preview prefix " + "x".repeat(785);
  const fullText = `${prefix}\n\n[图片 1] Full-text tail`;
  const preview = journalMessage("long", {
    source_revision: 1, content: prefix, content_truncated: true, content_chars: fullText.length,
    images: [{ index: 0, loadable: true }], reply_to: { speaker: "Bob", content: "Quoted reply" },
  });
  let resolveText;
  const feed = activityPage(ui, { view: "conversation", request(path) {
    if (path.includes("/messages/long")) return new Promise((resolve) => { resolveText = resolve; });
    return { items: [preview], change_cursor: "m:1", next_cursor: null };
  } });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  assert.equal(feed.calls.length, 1);
  const bubble = feed.target.querySelector(".message-bubble");
  const header = feed.target.querySelector(".message-header");
  const reply = bubble.querySelector(".message-reply-preview");
  const image = bubble.querySelector(".journal-images button");
  const row = bubble.closest(".journal-current-text");
  const text = [...bubble.querySelector(".content-message").children].find((child) => child.classList.contains("content-message-body"));
  assert.equal(reply.tagName, "BLOCKQUOTE");
  assert.match(reply.textContent, /Bob.*Quoted reply/);
  assert.equal(bubble.querySelector(".journal-full-message"), null);
  image.focus();
  ui.visibility(row, false); await flush();
  assert.equal(feed.calls.length, 1);
  ui.visibility(row, true); await flush();
  assert.match(row.textContent, /正在读取全文/);
  assert.equal(text.textContent.includes(prefix), true);
  assert.equal(bubble.querySelector(".journal-images button"), image);
  resolveText({ item: { message: { ...preview.message, content: fullText, content_truncated: false,
    versions: [{ content: "Not part of the current message" }],
  } } });
  await flush();
  assert.equal(feed.target.querySelectorAll(".message-bubble").length, 1);
  assert.equal(feed.target.querySelectorAll(".message-speaker").length, 1);
  assert.equal(feed.target.querySelectorAll(".message-time").length, 1);
  assert.equal(feed.target.querySelector(".message-bubble"), bubble);
  assert.equal(feed.target.querySelector(".message-header"), header);
  assert.ok(bubble.contains(text));
  assert.equal(bubble.querySelector(".content-inline-image button"), image);
  assert.equal(bubble.querySelector(".message-reply-preview"), reply);
  assert.equal(bubble.textContent.split(prefix).length, 2);
  assert.match(text.textContent, /Full-text tail/);
  assert.doesNotMatch(bubble.textContent, /Not part of the current message|正在读取全文/);
  assert.equal(ui.document.activeElement, image);
  await feed.controller.refresh(); await flush();
  ui.visibility(row, false); ui.visibility(row, true); await flush();
  assert.equal(bubble.querySelector(".content-inline-image button"), image);
  assert.equal(ui.document.activeElement, image);
  assert.match(text.textContent, /Full-text tail/);
  assert.deepEqual(feed.calls.filter((path) => path.includes("/messages/")), ["/sessions/ordinary/messages/long?view=conversation"]);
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

test("question activity is read-only and preserves genuine answers and expiry", async () => {
  const ui = page();
  const feed = activityPage(ui, { items: [{ kind: "question", key: "question:q", revision: 2, created_at: "2026-10-28T00:00:00Z",
    question: { question_ref: "q", status: "answered", text: "Which original image?", options: ["first", "second"], answer_preview: "the second image", expires_at: "2026-10-29T00:00:00Z" } }] });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  const question = feed.target.querySelector(".activity-question");
  question.querySelector("details").open = true;
  assert.match(question.textContent, /the second image/);
  assert.equal(question.querySelectorAll("input, textarea, select, button").length, 0);
  assert.equal(question.querySelectorAll("li").length, 2);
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
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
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
  await feed.controller.open(feed.target, { session_ref: "ordinary" });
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

test("tool details load complete retained results without manual continuation", async () => {
  const ui = page(), calls = [];
  const text = "Route: lakeside walk; stop at the museum.";
  ui.panel.configureRequest(async (path) => {
    calls.push(path);
    const offset = Number(new URL(path, "https://example.test").searchParams.get("offset"));
    const end = Math.min(offset + 12, text.length);
    return { item: { format: "text", data: text.slice(offset, end), offset, next_offset: end < text.length ? end : null, total_chars: text.length, digest: "retained-result", revision: 7 } };
  });
  const bundle = nativeBundle("automatic"); bundle.inspection.tool_calls[0].result_preview = null;
  const flow = ui.panel.native(bundle); ui.document.getElementById("io-view").append(flow);
  const tool = flow.querySelector(".tool-record"); tool.open = true; await flush();
  assert.match(tool.textContent, /Route: lakeside walk; stop at the museum\./);
  assert.equal(tool.querySelector(".inline-load"), null);
  assert.ok(calls.slice(1).every((path) => path.includes("digest=retained-result")));
});

test("tool detail version changes never display mixed result chunks", async () => {
  const ui = page();
  ui.panel.configureRequest(async (path) => {
    const offset = Number(new URL(path, "https://example.test").searchParams.get("offset"));
    return { item: { format: "text", data: offset ? "changed" : "original", offset, next_offset: offset ? null : 8, total_chars: 15, digest: offset ? "new" : "old", revision: 1 } };
  });
  const bundle = nativeBundle("changing"); bundle.inspection.tool_calls[0].result_preview = null;
  const flow = ui.panel.native(bundle); ui.document.getElementById("io-view").append(flow);
  const tool = flow.querySelector(".tool-record"); tool.open = true; await flush();
  assert.match(tool.textContent, /内容已更新/);
  assert.doesNotMatch(tool.textContent, /originalchanged/);
  assert.equal(tool.querySelector(".call-panel .quiet-button").hidden, false);
});

function pngBlob() {
  return new Blob([new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10, 0, 0, 0, 0])], { type: "image/png" });
}

test("visible journal images load exact revisions without an explicit click and reuse bytes for preview", async () => {
  const ui = page();
  const downloads = [];
  ui.panel.configureRequest(async (path, options) => {
    assert.equal(options.responseType, "blob"); downloads.push(path);
    return pngBlob();
  });
  const feed = activityPage(ui, { view: "conversation", items: [journalMessage("private-image", { source_revision: 3, images: [{ index: 0, loadable: true }] })] });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  assert.deepEqual(downloads, []);
  const image = feed.target.querySelector(".journal-images button");
  ui.visibility(image, true); await flush();
  assert.deepEqual(downloads, ["/scopes/scope/messages/private-image/images/0?revision=3"]);
  assert.ok(ui.objectURLs.has(image.querySelector("img").src));
  assert.equal(ui.document.getElementById("image-dialog").open, false);
  await click(image);
  assert.equal(downloads.length, 1);
  assert.equal(ui.document.getElementById("image-dialog").open, true);
});

test("outgoing image origins travel with their own image, not the previous search action", async () => {
  const ui = page();
  ui.panel.configureRequest(async () => pngBlob());
  const turn = { ...activityTurn("art"), call_steps: [
    { kind: "tool", name: "web_search", event_ref: "find", sequence: 1, status: "succeeded", query: "lake" },
    { kind: "tool", name: "send_msg", event_ref: "send", sequence: 2, status: "succeeded" },
    { kind: "tool", name: "finish_turn", event_ref: "end", sequence: 3, status: "succeeded" },
  ] };
  const images = [
    { index: 0, loadable: true, origin: { kind: "generated", prompt: "Watercolour of a quiet lake" } },
    { index: 1, loadable: true, origin: { kind: "web", site: "lake.example", prompt: "wrong field" } },
    { index: 2, loadable: true },
  ];
  const feed = activityPage(ui, { view: "conversation", items: [turn, journalMessage("postcards", {
    source_revision: 2, direction: "outgoing", content: "Drawing [Image] Photo [Image] Old [Image]", image_count: 3, images,
  })] });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  const cards = feed.target.querySelectorAll(".image-with-origin");
  assert.deepEqual(cards.map((card) => card.querySelector(".image-origin").textContent), ["AI 生成", "网页取图 · lake.example"]);
  assert.equal(feed.target.querySelectorAll(".image-button").length, 3);
  assert.doesNotMatch(feed.target.textContent, /来源未记录/);
  assert.equal(cards[0].querySelector(".image-origin-prompt").textContent, "提示词：Watercolour of a quiet lake");
  assert.equal(cards[1].querySelector(".image-origin-prompt"), null);
  const actions = feed.target.querySelectorAll(".tool-action");
  assert.deepEqual(actions.map((row) => row.querySelector(".tool-action-name").textContent), ["send_msg", "结束回合"]);
  assert.ok(actions.every((row) => !row.querySelector("summary")));
  assert.equal(feed.target.querySelector(".call-panel"), null);
  assert.doesNotMatch(feed.target.textContent, /wrong field|guidance|segments|outcome:|参数/);
  const picture = cards[1].querySelector("button"); ui.visibility(picture, true); await flush(); await click(picture);
  assert.match(ui.document.getElementById("image-caption").textContent, /网页取图 · lake.example/);
  assert.doesNotMatch(ui.document.getElementById("image-caption").textContent, /Watercolour/);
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
  const feed = activityPage(ui, { items: [journalMessage("receipt-only", {
    direction: "outgoing", speaker: { name: "Bot", role: "assistant" }, content_available: false,
    content: "Never copy a delivery request into this receipt",
  })] });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  const message = feed.target.querySelector(".journal-message");
  assert.ok(message.classList.contains("message-right"));
  assert.doesNotMatch(message.textContent, /Never copy a delivery request/);
  assert.equal(feed.nativeCalls.length, 0);
});


test("session navigation keeps keyed rows, ordering, focus and the current selection", async () => {
  const ui = page();
  const target = ui.document.getElementById("navigation-test");
  const selected = [];
  const tree = ui.navigation.create({ ...ui.panel.hooks, label: String, personaName: (value) => value?.name || "Persona", selectSession: (item) => selected.push(item) });
  const older = { session_ref: "older", purpose: "chat", sequence: 1, status: "closed", turn_count: 2 };
  const newer = { session_ref: "newer", purpose: "chat", sequence: 2, status: "active", turn_count: 3 };
  const data = { scope: { scope_ref: "scope" }, sessions: [older, newer], session: newer, newestFirst: true };
  tree.render(target, data);
  const newerRow = target.querySelector("button");
  newerRow.focus(); target.scrollTop = 73;
  const revised = { ...newer, turn_count: 4 };
  tree.render(target, { ...data, sessions: [older, revised], newestFirst: false });
  assert.deepEqual(target.querySelectorAll("button").map((item) => item.dataset.recordKey), ["older", "newer"]);
  assert.equal(target.querySelectorAll("button")[1], newerRow);
  assert.equal(newerRow.getAttribute("aria-current"), "true");
  assert.equal(ui.document.activeElement, newerRow);
  assert.equal(target.scrollTop, 73);
  await click(newerRow);
  assert.equal(selected[0], revised);
});

test("session workspace reads mixed conversation text in one request and fetches diagnostics only on explicit action", async () => {
  const ui = page();
  ui.panel.showWorkspace();
  const calls = [];
  const session = { session_ref: "ordinary", scope_ref: "scope", sequence: 4, purpose: "chat", status: "active" };
  const attachment = `/api/llm-chat/sessions/events/legacy-input/attachments/input_${"a".repeat(32)}`;
  const legacy = { ...activityTurn("native", "2026-10-28T00:00:02Z"), reading_truncated: true, reading: [
    legacyReadingMessage("legacy-input", "Legacy question [图片1]", { images: [{ url: attachment, alt: "Original picture", index: 1 }] }),
    legacyReadingMessage("legacy-output", "Confirmed legacy reply", { direction: "outgoing", speaker: { name: "Bot", role: "assistant" }, delivery: "confirmed" }),
    legacyReadingMessage(null, "Historical summary", { direction: "outgoing", speaker: { name: "Bot", role: "assistant" }, delivery: "legacy_unverified" }),
  ] };
  let resolveAudit;
  ui.configureFetch(async (url, options) => {
    url = new URL(url, "https://example.test");
    calls.push(url.pathname + url.search);
    assert.equal(options.credentials, "same-origin");
    assert.equal(options.cache, "no-store");
    let data;
    if (url.pathname.endsWith("/scopes")) data = { items: [{ scope_ref: "scope", channel_name: "Channel" }] };
    else if (url.pathname.endsWith("/scopes/scope/sessions")) data = { items: [session] };
    else if (url.pathname.endsWith("/sessions/ordinary")) data = { item: session };
    else if (url.pathname === attachment) return { ok: true, blob: async () => pngBlob() };
    else if (url.pathname.endsWith("/sessions/ordinary/turns")) {
      if (url.searchParams.get("view") === "conversation") data = { items: [journalMessage("received"), legacy], change_cursor: "conversation:1" };
      else {
        assert.equal(url.searchParams.get("view"), "activity");
        return new Promise((resolve) => { resolveAudit = () => resolve({ ok: true, json: async () => ({ items: [journalMessage("received"), activityTurn("native")], change_cursor: "audit:1" }) }); });
      }
    } else if (url.pathname.endsWith("/turns/native/bundle")) {
      data = { ...nativeBundle("native"), view: url.searchParams.get("view") === "reading" ? "reading" : "diagnostic" };
      data.inspection.tool_calls[0].result_preview = null;
    }
    else if (url.pathname.endsWith("/events/native-result/payload")) data = { item: { format: "text", data: "Full native tool result", offset: 0, next_offset: null, total_chars: 23, digest: "native", revision: 1 } };
    else assert.fail(`Unexpected endpoint ${url.pathname}`);
    return { ok: true, json: async () => data };
  });
  await ui.panel.loadScopes(); await flush();
  assert.equal(ui.panel.selection().session, null);
  assert.equal(calls.some((path) => path.includes("/turns?") || path.includes("/bundle")), false);
  const callsBeforeSelection = calls.length;
  await click(ui.document.getElementById("turn-list").querySelector("button")); await flush();
  assert.equal(ui.panel.selection().session.session_ref, "ordinary");
  assert.equal(ui.document.getElementById("turn-list").querySelectorAll("button").length, 1);
  const conversation = ui.document.getElementById("io-view");
  assert.deepEqual(calls.slice(callsBeforeSelection), ["/api/llm-chat/sessions/sessions/ordinary/turns?view=conversation&limit=40"]);
  assert.match(conversation.textContent, /ordinary received/);
  assert.match(conversation.textContent, /Legacy question/);
  assert.match(conversation.textContent, /Confirmed legacy reply/);
  assert.match(conversation.textContent, /历史摘要.*Historical summary/);
  assert.doesNotMatch(conversation.textContent, /内容已截断|本轮还有记录|来源未记录/);
  assert.equal(conversation.querySelectorAll(".model-record").length, 0);
  const picture = conversation.querySelector(".content-inline-image button");
  assert.ok(picture);
  ui.visibility(picture, true); await flush();
  assert.equal(calls.includes(attachment), true);
  assert.equal(ui.document.getElementById("image-dialog").open, false);
  await click(picture);
  assert.equal(calls.at(-1), attachment);
  assert.equal(ui.document.getElementById("image-dialog").open, true);
  ui.document.getElementById("image-dialog").close();
  const mode = ui.document.getElementById("reader-view-button");
  await click(mode);
  assert.equal(calls.at(-1), "/api/llm-chat/sessions/sessions/ordinary/turns?view=activity&limit=40");
  assert.equal(calls.some((path) => path.includes("/bundle")), false);
  resolveAudit(); await flush();
  const message = conversation.querySelector(".journal-message");
  assert.ok(calls.some((path) => path.endsWith("/turns/native/bundle?view=reading")));
  assert.equal(calls.some((path) => path.endsWith("/turns/native/bundle")), false);
  const turn = conversation.querySelector(".activity-turn");
  assert.equal(conversation.querySelectorAll(".model-record").length, 1);
  assert.equal(conversation.querySelectorAll(".tool-record").length, 1);
  const model = turn.querySelector(".model-record");
  model.open = true;
  assert.match(model.textContent, /question native/);
  const tool = turn.querySelector(".tool-record");
  tool.open = true; await flush();
  assert.match(tool.textContent, /Full native tool result/);
  assert.ok(calls.some((path) => path.startsWith("/api/llm-chat/sessions/events/native-result/payload?")));
  assert.equal(conversation.querySelector(".journal-message"), message);
  assert.equal(ui.document.getElementById("sessions-workspace").dataset.view, "detail");
  assert.equal(calls.some((path) => /\/scopes\/[^/]+\/(?:activity|turns\/|events\/)/.test(path)), false);
  await click(mode);
  assert.equal(calls.at(-1), "/api/llm-chat/sessions/sessions/ordinary/turns?view=conversation&limit=40");
  assert.match(conversation.textContent, /Confirmed legacy reply/);
  assert.equal(conversation.querySelectorAll(".tool-record").length, 0);
  assert.equal(calls.some((path) => /\/native(?:\?|$)|\/turns\/[^/?]+\/events(?:\?|$)/.test(path)), false);
});

test("filtered sessions locate exact legacy events and open only the requested journal message when off page", async () => {
  const ui = page(); ui.panel.showWorkspace();
  const calls = [];
  const session = { session_ref: "ordinary", scope_ref: "scope", sequence: 4, status: "active" };
  const target = { ...activityTurn("legacy"), reading: [legacyReadingMessage("first", "Another message"), legacyReadingMessage("actual", "Actual legacy match")] };
  let match = { turn_ref: "legacy", event_ref: "actual", content: "Actual legacy match" };
  let recent = journalMessage("recent");
  sessionFetch(ui, async (path) => {
    calls.push(path);
    const url = new URL(path, "https://example.test");
    if (url.pathname === "/scopes") return { items: [{ scope_ref: "scope" }] };
    if (url.pathname === "/scopes/scope/sessions") return { items: [{ ...session, match: url.searchParams.has("text") ? match : null }] };
    if (url.pathname === "/sessions/ordinary/turns") return { items: [target, recent], change_cursor: "match:1" };
    if (url.pathname === "/sessions/ordinary/messages/off-page") return { item: { scope_ref: "scope", message: { ...journalMessage("off-page").message, content: "Exact archived journal match" } } };
    assert.fail(`Unexpected request ${path}`);
  });
  await ui.panel.loadScopes();
  const input = ui.document.getElementById("session-search-text");
  const form = ui.document.getElementById("session-search-form");
  const openResult = async (query) => {
    input.value = query; form.dispatchEvent(new Event("submit", { cancelable: true })); await flush();
    await click(ui.document.getElementById("turn-list").querySelector("button"));
  };
  await openResult("Actual");
  assert.equal(ui.document.activeElement.dataset.recordKey, "reading:actual");
  assert.match(ui.document.activeElement.textContent, /Actual legacy match/);
  assert.equal(ui.document.getElementById("native-dialog").open, false);
  assert.equal(calls.some((path) => path.includes("/bundle") || path.includes("/messages/")), false);
  const result = ui.document.getElementById("turn-list").querySelector("button");
  match = { message_ref: "recent", content: "Actual revised journal match" };
  recent = { ...journalMessage("recent", { content: match.content }), revision: 2 };
  ui.advanceTime(60000); await ui.panel.pollActivity();
  assert.equal(ui.document.getElementById("turn-list").querySelector("button"), result);
  assert.match(result.textContent, /Actual revised journal match/);
  await click(result);
  assert.equal(ui.document.activeElement.dataset.recordKey, recent.key);
  assert.equal(calls.some((path) => path.includes("/messages/recent")), false);
  match = { message_ref: "off-page", content: "Exact archived journal match" };
  await openResult("Exact archived");
  assert.equal(calls.at(-1), "/sessions/ordinary/messages/off-page");
  assert.equal(ui.document.getElementById("native-dialog").open, true);
  assert.match(ui.document.getElementById("native-body").textContent, /Exact archived journal match/);
});

test("an in-flight poll cannot apply stale diagnostics or reuse a cursor after the view changes", async () => {
  const ui = page(); ui.panel.showWorkspace();
  const calls = [];
  const session = { session_ref: "ordinary", scope_ref: "scope", sequence: 1, status: "active" };
  let changeSignal, resolveChange, conversationPages = 0;
  sessionFetch(ui, async (path, { signal }) => {
    calls.push(path);
    const url = new URL(path, "https://example.test");
    if (url.pathname === "/scopes") return { items: [{ scope_ref: "scope" }] };
    if (url.pathname === "/scopes/scope/sessions") return { items: [session] };
    assert.equal(url.pathname, "/sessions/ordinary/turns");
    if (url.searchParams.get("view") === "activity") {
      assert.equal(url.searchParams.has("after"), false);
      return { items: [journalMessage("audit-view")], change_cursor: "audit:1" };
    }
    if (url.searchParams.get("after") === "chat:1") {
      changeSignal = signal;
      return new Promise((resolve) => { resolveChange = resolve; });
    }
    return { items: [journalMessage("chat-view")], change_cursor: `chat:${++conversationPages}` };
  });
  await ui.panel.loadScopes(); await ui.panel.selectSession(session);
  const poll = ui.panel.pollActivity(); await flush();
  assert.equal(calls.at(-1), "/sessions/ordinary/turns?view=conversation&limit=40&after=chat%3A1");
  const mode = ui.document.getElementById("reader-view-button");
  await click(mode);
  assert.equal(changeSignal.aborted, true);
  resolveChange({ items: [journalMessage("stale")], change_cursor: "chat:late", has_more_changes: true });
  await poll; await flush();
  const reader = ui.document.getElementById("io-view");
  assert.match(reader.textContent, /ordinary audit-view/);
  assert.doesNotMatch(reader.textContent, /ordinary stale/);
  await click(mode);
  assert.equal(calls.at(-1), "/sessions/ordinary/turns?view=conversation&limit=40");
  assert.match(reader.textContent, /ordinary chat-view/);
  assert.equal(calls.filter((path) => path.startsWith("/scopes/scope/sessions?")).length, 1);
});

test("switching sessions aborts stale reads without borrowing the receive-session identity", async () => {
  const ui = page();
  let resolveOld, oldSignal;
  const feed = activityPage(ui, { view: "conversation", request(path, { signal }) {
    if (path.includes("/sessions/old/")) { oldSignal = signal; return new Promise((resolve) => { resolveOld = resolve; }); }
    if (path.includes("/messages/linked")) return { item: { ...journalMessage("linked").message, content: "Full linked message", content_truncated: false } };
    return { items: [{ ...journalMessage("linked", { content_truncated: true }), session_ref: "receive-session" }], change_cursor: "new:1" };
  } });
  const old = feed.controller.open(feed.target, { session_ref: "old" }); await flush();
  await feed.controller.open(feed.target, { session_ref: "selected" }); await flush();
  assert.equal(oldSignal.aborted, true);
  resolveOld({ items: [journalMessage("stale")] }); await old; await flush();
  assert.doesNotMatch(feed.target.textContent, /ordinary stale/);
  ui.visibility(feed.target.querySelector(".journal-current-text"), true); await flush();
  assert.ok(feed.calls.includes("/sessions/selected/messages/linked?view=conversation"));
  assert.equal(feed.calls.some((path) => path.includes("/sessions/receive-session/")), false);
  assert.match(feed.target.querySelector(".message-bubble").textContent, /Full linked message/);
});

test("native read errors remain visible and only an explicit retry reads the turn again", async () => {
  const ui = page();
  let reads = 0;
  const feed = activityPage(ui, { items: [activityTurn("failed")], fetchTurn(ref) {
    if (++reads === 1) throw new Error("Authentication required");
    return nativeBundle(ref);
  } });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  const fold = feed.target.querySelector(".activity-turn");
  const error = fold.querySelector(".error");
  assert.equal(error.textContent, "Authentication required");
  assert.equal(reads, 1);
  assert.equal(fold.querySelectorAll(".delivery-record").length, 0);
  await click(error.nextElementSibling);
  assert.equal(reads, 2);
  assert.equal(fold.querySelectorAll(".error").length, 0);
  assert.match(fold.querySelector(".delivery-record").textContent, /confirmed failed/);
});

test("successful polling clears initial and background session-list failures", async () => {
  const ui = page(); ui.panel.showWorkspace();
  let failList = true, sequence = 1;
  ui.configureFetch(async (url) => {
    url = new URL(url, "https://example.test");
    if (url.pathname.endsWith("/scopes")) return { ok: true, json: async () => ({ items: [{ scope_ref: "scope" }] }) };
    assert.ok(url.pathname.endsWith("/scopes/scope/sessions"));
    if (failList) return { ok: false, status: 504, json: async () => ({ message: "Session read timed out" }) };
    return { ok: true, json: async () => ({ items: [{ session_ref: `recovered-${sequence}`, scope_ref: "scope", sequence, purpose: "chat", status: "active" }] }) };
  });
  const status = ui.document.getElementById("status");
  for (sequence = 1; sequence <= 2; sequence++) {
    failList = true;
    if (sequence === 1) await click(ui.document.getElementById("refresh-button"));
    else { ui.advanceTime(60000); await ui.panel.pollActivity(); }
    await flush();
    assert.equal(status.classList.contains("error"), true);
    assert.match(status.textContent, /Session read timed out/);
    failList = false;
    await ui.panel.pollActivity(); await flush();
    assert.equal(status.classList.contains("error"), false);
    assert.equal(ui.document.getElementById("turn-list").querySelector("button").dataset.recordKey, `recovered-${sequence}`);
  }
});

test("successful session polling does not dismiss failures from other reads", async () => {
  const ui = page(); ui.panel.showWorkspace();
  let failScopes = false;
  ui.configureFetch(async (url) => {
    url = new URL(url, "https://example.test");
    if (url.pathname.endsWith("/scopes")) {
      if (failScopes) return { ok: false, status: 503, json: async () => ({ message: "Scope lookup unavailable" }) };
      return { ok: true, json: async () => ({ items: [{ scope_ref: "scope" }] }) };
    }
    assert.ok(url.pathname.endsWith("/scopes/scope/sessions"));
    return { ok: true, json: async () => ({ items: [{ session_ref: "ordinary", scope_ref: "scope", purpose: "chat", status: "active" }] }) };
  });
  await ui.panel.loadScopes(); await flush();
  failScopes = true;
  await click(ui.document.getElementById("refresh-button")); await flush();
  const status = ui.document.getElementById("status");
  assert.equal(status.classList.contains("error"), true);
  await ui.panel.pollActivity(); await flush();
  assert.equal(status.classList.contains("error"), true);
  assert.match(status.textContent, /Scope lookup unavailable/);
  assert.equal(ui.document.getElementById("turn-list").querySelector("button").dataset.recordKey, "ordinary");
});

test("poll recovery clears failed filter reads without erasing a newer invalid date range", async () => {
  const ui = page(); ui.panel.showWorkspace();
  let failList = false;
  ui.configureFetch(async (url) => {
    url = new URL(url, "https://example.test");
    if (url.pathname.endsWith("/scopes")) return { ok: true, json: async () => ({ items: [{ scope_ref: "scope" }] }) };
    assert.ok(url.pathname.endsWith("/scopes/scope/sessions"));
    if (failList) return { ok: false, status: 504, json: async () => ({ message: "Filter read timed out" }) };
    return { ok: true, json: async () => ({ items: [{ session_ref: "ordinary", scope_ref: "scope", purpose: "chat", status: "active" }] }) };
  });
  await ui.panel.loadScopes(); await flush();
  const form = ui.document.getElementById("session-search-form");
  const filterStatus = ui.document.getElementById("session-search-state");
  for (const key of ["text", "member", "start", "end"]) ui.document.getElementById(`session-search-${key}`).value = key === "text" ? "needle" : "";
  failList = true;
  form.dispatchEvent(new Event("submit", { cancelable: true })); await flush();
  assert.match(filterStatus.textContent, /Filter read timed out/);
  failList = false;
  await ui.panel.pollActivity(); await flush();
  assert.doesNotMatch(filterStatus.textContent, /Filter read timed out/);
  assert.equal(ui.document.getElementById("status").classList.contains("error"), false);
  assert.equal(ui.document.getElementById("turn-list").querySelector("button").dataset.recordKey, "ordinary");
  failList = true;
  form.dispatchEvent(new Event("submit", { cancelable: true })); await flush();
  assert.match(filterStatus.textContent, /Filter read timed out/);
  ui.document.getElementById("session-search-start").value = "2026-11-07";
  ui.document.getElementById("session-search-end").value = "2026-11-06";
  form.dispatchEvent(new Event("submit", { cancelable: true })); await flush();
  const validationError = filterStatus.textContent;
  failList = false;
  await ui.panel.pollActivity(); await flush();
  assert.equal(filterStatus.textContent, validationError);
});

test("late authentication failures do not restore the previous scope selection", async () => {
  const ui = page(); ui.panel.showWorkspace();
  let scope = "first";
  ui.configureFetch(async (url) => {
    url = new URL(url, "https://example.test");
    let data;
    if (url.pathname.endsWith("/scopes")) data = { items: [{ scope_ref: scope }] };
    else if (url.pathname.endsWith("/scopes/first/sessions")) data = { items: [{ session_ref: "first-session", scope_ref: "first", purpose: "chat", status: "active" }] };
    else if (url.pathname.endsWith("/sessions/first-session")) data = { item: { session_ref: "first-session" } };
    else if (url.pathname.endsWith("/sessions/first-session/turns")) data = { items: [activityTurn("first-turn")] };
    else return { ok: false, status: 401, json: async () => ({ message: "Authentication required" }) };
    return { ok: true, json: async () => data };
  });
  await ui.panel.loadScopes(); await flush();
  scope = "second";
  await assert.rejects(ui.panel.loadScopes(), /Authentication required/);
  assert.equal(ui.panel.selection().scope.scope_ref, "second");
  assert.equal(ui.panel.selection().session, null);
  assert.equal(ui.panel.selection().detail, null);
  assert.equal(ui.document.getElementById("io-view").querySelectorAll(".activity-turn").length, 0);
});

test("short, deleted or unavailable bodies do not fetch and authorized quote images are independent", async () => {
  const ui = page();
  const items = [
    journalMessage("short", { source_revision: 3, content: "Short quoted text [图片1]", images: [{ index: 0, loadable: true }, { index: 1, loadable: false }] }),
    journalMessage("photo", { content: "", source_revision: 1, images: [{ index: 0, loadable: true }] }),
    { ...journalMessage("reply", { reply_to_message_ref: "short" }), session_ref: "receive-session" },
    journalMessage("edited", { edited: true }),
    journalMessage("deleted", { deleted: true, content_truncated: true }),
    journalMessage("unretained", { content_available: false, content_truncated: true, content: "Internal receipt marker" }),
  ];
  const downloads = [];
  ui.panel.configureRequest(async (path) => { downloads.push(path); return pngBlob(); });
  const feed = activityPage(ui, { view: "conversation", request(path) {
    if (path.endsWith("/messages/short?view=conversation")) return { item: { ...items[0].message, reply_to_message_ref: "never-follow" } };
    return { items };
  } });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  assert.equal(feed.target.querySelectorAll(".message-bubble").length, items.length);
  assert.equal(feed.target.querySelector(".journal-full-message"), null);
  assert.doesNotMatch(feed.target.textContent, /原始记录|展开全文|Internal receipt marker/);
  for (const label of ["已编辑", "已删除"]) assert.ok(feed.target.textContent.includes(label));
  assert.doesNotMatch(feed.target.textContent, /正文未留存|内容已截断/);
  assert.ok(feed.target.querySelector(".journal-images button"));
  assert.equal(feed.calls.length, 1);
  const reply = feed.target.querySelector(".journal-reply");
  assert.equal(reply.tagName, "BLOCKQUOTE");
  assert.equal(reply.querySelector("summary"), null);
  ui.visibility(reply, true); await flush();
  assert.deepEqual(feed.calls, ["/sessions/ordinary/turns?view=conversation&limit=40", "/sessions/ordinary/messages/short?view=conversation"]);
  assert.match(reply.textContent, /Alice.*Short quoted text/);
  assert.equal(reply.querySelectorAll(".image-button img").length, 1);
  const thumbnail = reply.querySelector(".content-inline-image button");
  assert.ok(thumbnail);
  assert.deepEqual(downloads, []);
  ui.visibility(thumbnail, true); await flush();
  assert.deepEqual(downloads, ["/scopes/scope/messages/short/images/0?revision=3"]);
});

test("captured native replies and forwards are readable immediately with their same-event attachments", async () => {
  const ui = page(); const downloads = [];
  ui.panel.configureRequest(async (path) => { downloads.push(path); return pngBlob(); });
  const attachment = `reference_${"c".repeat(32)}`;
  const turn = activityTurn("captured-context");
  turn.reading = [legacyReadingMessage("context-event", "Parent message", {
    reply_to: { speaker: "Quoted participant", role: "user", content: "Quoted text [图片1]", images: [
      { index: 1, url: `/api/llm-chat/sessions/events/context-event/attachments/${attachment}` },
    ], forwarded_messages: [{ speaker: "Forwarded bot", role: "assistant", content: "Forward inside quote" }] },
    forwarded_messages: [{ speaker: "Other participant", role: "user", content: "Direct forward" }],
  })];
  const feed = activityPage(ui, { view: "conversation", items: [turn] });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  const bubble = feed.target.querySelector(".legacy-message .message-bubble");
  assert.match(bubble.textContent, /Quoted participant.*Quoted text.*Forwarded bot.*Forward inside quote.*Parent message.*Other participant.*Direct forward/);
  assert.equal(bubble.querySelector("details"), null);
  assert.equal(bubble.querySelector(".forward-page-controls"), null);
  const image = bubble.querySelector(".message-inline-quote .content-inline-image button");
  assert.ok(image);
  ui.visibility(image, true); await flush();
  assert.deepEqual(downloads, [`/events/context-event/attachments/${attachment}`]);
  assert.equal(feed.calls.length, 1);
});

test("target revisions clear hydrated quotes and deleted or denied quotes never display retained bodies", async () => {
  const ui = page();
  let target = journalMessage("quoted", { source_revision: 1, content: "Old quoted text" });
  const reply = journalMessage("replier", { reply_to_message_ref: "quoted" });
  const denied = journalMessage("denied-reply", { reply_to_message_ref: "denied" });
  const feed = activityPage(ui, { view: "conversation", request(path) {
    if (path.includes("/messages/denied")) throw new Error("Access denied");
    if (path.includes("/messages/quoted")) return { item: { message: target.message } };
    return { items: [target, reply, denied] };
  } });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  const [deniedQuote, currentQuote] = feed.target.querySelectorAll(".journal-reply");
  ui.visibility(currentQuote, true); ui.visibility(deniedQuote, true); await flush();
  assert.match(currentQuote.textContent, /Old quoted text/);
  assert.match(deniedQuote.textContent, /Access denied/);
  assert.equal(deniedQuote.querySelector(".content-message"), null);
  target = { ...target, revision: 2, message: { ...target.message, deleted: true, source_revision: 2,
    images: [{ index: 0, loadable: true }] } };
  await feed.controller.refresh(); await flush();
  assert.doesNotMatch(currentQuote.textContent, /Old quoted text/);
  ui.visibility(currentQuote, true); await flush();
  assert.match(currentQuote.textContent, /已删除/);
  assert.equal(currentQuote.querySelector(".image-button"), null);
  assert.doesNotMatch(feed.target.textContent, /Old quoted text/);
  assert.equal(feed.calls.filter((path) => path.includes("/messages/quoted")).length, 2);
});

test("full-text reads cancel offscreen and when hidden, reject stale source revisions and retry locally", async () => {
  const ui = page();
  const pending = [];
  let row = journalMessage("changing-text", { source_revision: 1, content_truncated: true });
  const feed = activityPage(ui, { view: "conversation", request(path, { signal }) {
    if (path.includes("/messages/")) return new Promise((resolve) => pending.push({ signal, resolve }));
    return { items: [row, journalMessage("unchanged")] };
  } });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  const full = feed.target.querySelector(".journal-current-text");
  const bubble = full.querySelector(".message-bubble");
  const saved = (overrides) => ({ item: { message: { ...row.message, content_truncated: false, ...overrides } } });
  ui.visibility(full, true); await flush();
  feed.controller.setActive(false); await flush();
  assert.equal(pending[0].signal.aborted, true);
  pending[0].resolve(saved({ content: "Cancelled text" })); await flush();
  assert.doesNotMatch(bubble.textContent, /Cancelled text|正在读取全文/);
  feed.controller.setActive(true); await flush();
  assert.equal(pending.length, 1);
  ui.visibility(full, true); await flush();
  pending[1].resolve(saved({ source_revision: 2, content: "Mismatched text" })); await flush();
  assert.doesNotMatch(bubble.textContent, /Mismatched text/);
  assert.match(bubble.querySelector(".error").textContent, /消息已更新或正文不可用/);
  assert.equal(feed.target.querySelectorAll(".error").length, 1);
  await click(full.querySelector("button"));
  assert.equal(pending.length, 3);
  assert.equal(ui.document.activeElement, full);
  ui.visibility(full, false); await flush();
  assert.equal(pending[2].signal.aborted, true);
  pending[2].resolve(saved({ content: "Folded text" })); await flush();
  assert.doesNotMatch(bubble.textContent, /Folded text|正在读取全文/);
  ui.visibility(full, true); await flush();
  const old = saved({ content: "Old full text" });
  row = { ...row, revision: 2, message: { ...row.message, source_revision: 2, deleted: true } };
  await feed.controller.refresh(); await flush();
  assert.equal(pending[3].signal.aborted, true);
  pending[3].resolve(old); await flush();
  assert.equal(feed.target.querySelector(".journal-current-text"), null);
  assert.doesNotMatch(feed.target.textContent, /Old full text/);
  assert.match(feed.target.textContent, /已删除/);
});

test("revoked or unversioned journal images never borrow native audit attachments", async () => {
  const ui = page(); const downloads = [];
  ui.panel.configureRequest(async (path) => { downloads.push(path); throw new Error("Unexpected image read"); });
  const feed = activityPage(ui, { items: [
    journalMessage("revoked", { source_revision: 4, images: [{ index: 0, loadable: false, url: `/api/llm-chat/sessions/events/input/attachments/input_${"a".repeat(32)}` }] }),
    journalMessage("unversioned", { images: [{ index: 0, loadable: true }] }),
  ] });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  assert.equal(feed.target.querySelectorAll(".journal-images button").length, 0);
  assert.deepEqual(downloads, []);
});

test("indexed native images retain their own event attachment path", async () => {
  const ui = page(); const downloads = [];
  const attachment = `input_${"a".repeat(32)}`;
  ui.panel.configureRequest(async (path, options) => { assert.equal(options.responseType, "blob"); downloads.push(path); return pngBlob(); });
  const feed = activityPage(ui, { items: [journalMessage("legacy-indexed", {
    event_ref: "native-input", images: [{ event_ref: "native-input", index: 1, mime: "image/png", name: "Original image",
      url: `https://manage.example/api/llm-chat/sessions/events/native-input/attachments/${attachment}` }],
  })] });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  await click(feed.target.querySelector(".images button"));
  assert.deepEqual(downloads, [`/events/native-input/attachments/${attachment}`]);
});

test("closing zoom leaves the visible thumbnail intact without downloading it again", async () => {
  const ui = page(); const downloads = [];
  ui.panel.configureRequest(async (path) => { downloads.push(path); return pngBlob(); });
  const feed = activityPage(ui, { items: [journalMessage("close", { source_revision: 1, images: [{ index: 0, loadable: true }] })] });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  const thumb = feed.target.querySelector(".journal-images button");
  ui.visibility(thumb, true); await flush();
  const source = thumb.querySelector("img").src;
  assert.ok(ui.objectURLs.has(source));
  await click(thumb);
  ui.document.getElementById("image-dialog").close(); ui.mutations(); await flush();
  assert.ok(ui.objectURLs.has(source));
  assert.equal(thumb.querySelector("img").src, source);
  assert.equal(ui.document.getElementById("image-preview").src, "");
  assert.equal(downloads.length, 1);
  await click(thumb);
  assert.equal(downloads.length, 1);
  assert.equal(ui.document.getElementById("image-dialog").open, true);
});

test("message revisions discard the old preview and never reuse its Blob for the new revision", async () => {
  const ui = page(); const downloads = [];
  let revision = 1;
  ui.panel.configureRequest(async (path) => { downloads.push(path); return pngBlob(); });
  const feed = activityPage(ui, { request() {
    return { items: [{ ...journalMessage("changing-image", { source_revision: revision, images: [{ index: 0, loadable: revision < 3 }] }), revision }], change_cursor: `image:${revision}` };
  } });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  const first = feed.target.querySelector(".journal-images button");
  ui.visibility(first, true); await flush(); await click(first);
  const firstURL = first.querySelector("img").src;
  revision = 2; await feed.controller.refresh(); ui.mutations(); await flush();
  assert.equal(ui.document.getElementById("image-dialog").open, false);
  assert.ok(ui.revokedURLs.includes(firstURL));
  const second = feed.target.querySelector(".journal-images button");
  assert.notEqual(second, first);
  ui.visibility(second, true); await flush();
  assert.deepEqual(downloads, ["/scopes/scope/messages/changing-image/images/0?revision=1", "/scopes/scope/messages/changing-image/images/0?revision=2"]);
  assert.notEqual(second.querySelector("img").src, firstURL);
  revision = 3; await feed.controller.refresh(); ui.mutations(); await flush();
  assert.equal(feed.target.querySelector(".journal-images button"), null);
  assert.equal(ui.objectURLs.size, 0);
});

test("offscreen and detached thumbnails abort reads and discard late image bytes", async () => {
  for (const detach of [false, true]) {
    const ui = page(); let resolveImage, imageSignal;
    ui.panel.configureRequest((_path, { signal }) => { imageSignal = signal; return new Promise((resolve) => { resolveImage = resolve; }); });
    const feed = activityPage(ui, { items: [journalMessage("pending", { source_revision: 1, images: [{ index: 0, loadable: true }] })] });
    await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
    const thumb = feed.target.querySelector(".journal-images button");
    ui.visibility(thumb, true); await flush();
    if (detach) { thumb.remove(); ui.mutations(); }
    else ui.visibility(thumb, false);
    assert.equal(imageSignal.aborted, true);
    resolveImage(pngBlob()); await flush();
    assert.equal(ui.objectURLs.size, 0);
    assert.equal(thumb.querySelector("img").src, "");
    assert.equal(ui.document.getElementById("image-dialog").open, false);
  }
});

test("image reads stay bounded and hiding the page cancels both active and queued work", async () => {
  const ui = page(); const pending = [];
  ui.panel.configureRequest((_path, { signal }) => new Promise((resolve) => { pending.push({ signal, resolve }); }));
  const feed = activityPage(ui, { items: [journalMessage("many", { source_revision: 2, images: Array.from({ length: 8 }, (_, index) => ({ index, loadable: true })) })] });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  for (const thumb of feed.target.querySelectorAll(".journal-images button")) ui.visibility(thumb, true);
  await flush();
  assert.equal(pending.length, 4);
  ui.document.hidden = true; ui.document.dispatchEvent(new Event("visibilitychange"));
  assert.ok(pending.every((item) => item.signal.aborted));
  for (const item of pending) item.resolve(pngBlob());
  await flush();
  assert.equal(pending.length, 4);
  assert.equal(ui.objectURLs.size, 0);
});

test("refreshing or leaving a session releases displayed image URLs", async () => {
  for (const action of ["refresh", "switch"]) {
    const ui = page();
    ui.panel.showWorkspace();
    ui.panel.configureRequest(async (_path, options = {}) => options.responseType === "blob" ? pngBlob() : { items: [] });
    const feed = activityPage(ui, { items: [journalMessage(action, { source_revision: 1, images: [{ index: 0, loadable: true }] })] });
    await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
    const thumb = feed.target.querySelector(".journal-images button"); ui.visibility(thumb, true); await flush();
    const source = thumb.querySelector("img").src;
    assert.ok(ui.objectURLs.has(source));
    if (action === "refresh") await click(ui.document.getElementById("refresh-button"));
    else await ui.panel.selectSession(null);
    assert.equal(ui.objectURLs.size, 0);
    assert.ok(ui.revokedURLs.includes(source));
    assert.equal(thumb.querySelector("img").src, "");
  }
});

test("prepending a partly visible placeholder keeps the reading row when its height settles", async () => {
  const ui = page(); ui.document.feedOffset = 81;
  const items = Array.from({ length: 10 }, (_, index) => ({ ...journalMessage(`anchor-${index}`), created_at: new Date(Date.UTC(2026, 9, 28, 0, 0, index)).toISOString() }));
  const older = { ...journalMessage("anchor-older"), created_at: "2026-10-27T00:00:00Z" };
  const feed = activityPage(ui, { request(path) {
    return new URL(path, "https://example.test").searchParams.has("cursor")
      ? { items: [older], next_cursor: null }
      : { items, next_cursor: "older", change_cursor: "anchor:1" };
  } });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  feed.target.scrollTop = 81; feed.target.dispatchEvent(new Event("scroll")); await flush();
  const anchor = feed.target.querySelectorAll(".activity-item")[0];
  const offset = anchor.getBoundingClientRect().top;
  await click(feed.target.querySelector(".activity-controls button"));
  const added = feed.target.querySelectorAll(".activity-item")[0]; added.dataset.fixtureHeight = "70";
  ui.resize(added); await flush();
  assert.equal(anchor.getBoundingClientRect().top, offset);
});

test("image authentication errors and invalid responses never create a usable preview", async () => {
  for (const response of ["denied", "invalid"]) {
    const ui = page();
    ui.panel.configureRequest(async () => {
      if (response === "denied") throw new Error("Authentication required");
      return new Blob(["not an image"], { type: "image/png" });
    });
    const feed = activityPage(ui, { items: [journalMessage(response, { source_revision: 1, images: [{ index: 0, loadable: true }] })] });
    await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
    const thumb = feed.target.querySelector(".journal-images button");
    ui.visibility(thumb, true); await flush();
    assert.equal(thumb.disabled, true);
    assert.equal(thumb.querySelector("img").src, "");
    assert.equal(ui.objectURLs.size, 0);
    assert.equal(ui.document.getElementById("image-dialog").open, false);
  }
});

test("scope settings preserve inheritance, require CAS, and keep conflicts visibly failed", async () => {
  const ui = page();
  const target = new ui.Element("section"); ui.document.body.append(target);
  const owner = { scope_ref: "scope" }, calls = [];
  const original = { persona_key: "alpha", persona_inherited: true, personas: [{ key: "alpha", name: "Alpha" }], participation: "followup", etag: '"revision:1"', channel_kind: "text" };
  Object.assign(original, {
    model_override: "", model_default: "openai/gpt-6.3-astra",
    model_options: [{ name: "openai/gpt-6.3-astra", label: "astra · openai/gpt-6.3-astra · Fast" }],
  });
  let conflict = false, saved = 0;
  const editor = ui.settings.create({ ...ui.panel.hooks, async request(path, options = {}) {
    calls.push({ path, options });
    if (!options.method) return { item: original };
    if (conflict) throw new Error("频道设置已被其他操作修改");
    return { item: { ...original, participation: "ambient", etag: '"revision:2"' } };
  }, saved() { ++saved; } });
  await editor.open(target, owner);
  assert.match(target.textContent, /gpt-6\.3-astra · Fast/);
  assert.deepEqual(target.querySelectorAll("select")[1].querySelectorAll("option").map((option) => option.value), ["directed", "followup", "ambient"]);
  assert.equal(target.querySelector("input"), null);
  target.querySelectorAll("select")[1].value = "ambient";
  await click(target.querySelectorAll("button").find((item) => item.textContent === "保存频道设置"));
  assert.equal(calls[1].options.method, "PUT");
  assert.equal(calls[1].options.headers["If-Match"], original.etag);
  assert.deepEqual(JSON.parse(calls[1].options.body), { participation: "ambient" });
  assert.equal(saved, 1);
  assert.match(target.textContent, /频道设置已保存/);
  assert.equal(target.querySelectorAll("select")[1].value, "ambient");
  conflict = true;
  await click(target.querySelectorAll("button").find((item) => item.textContent === "保存频道设置"));
  assert.equal(calls[2].options.headers["If-Match"], '"revision:2"');
  assert.equal(saved, 1);
  assert.match(target.querySelector(".error").textContent, /频道设置已被其他操作修改/);
  assert.equal(target.querySelectorAll("button").find((item) => item.textContent === "保存频道设置").disabled, true);
});

test("scope model control selects the canonical name and can restore the automatic route", async () => {
  const ui = page(); const target = new ui.Element("section"); ui.document.body.append(target);
  const changes = [];
  const item = {
    persona_key: "alpha", personas: [{ key: "alpha", name: "Alpha" }], channel_kind: "direct",
    participation: "directed", model_override: "", model_default: "main", etag: '"first"',
    model_options: [{ name: "main", label: "main" }, { name: "other", label: "second · other" }],
  };
  const editor = ui.settings.create({ ...ui.panel.hooks, async request(path, options = {}) {
    if (options.method) {
      const body = JSON.parse(options.body); changes.push(body);
      return { item: { ...item, model_override: body.model_override } };
    }
    return { item };
  }, saved() {} });
  await editor.open(target, { scope_ref: "direct" });
  for (const value of ["other", ""]) {
    target.querySelectorAll("select")[1].value = value;
    await click(target.querySelectorAll("button").find(button => button.textContent === "保存频道设置"));
    assert.equal(target.querySelectorAll("select")[1].value, value);
  }
  assert.deepEqual(changes, [{ participation: "directed", model_override: "other" }, { participation: "directed", model_override: "" }]);
});

test("late scope settings reads and writes cannot replace the newly selected scope", async () => {
  const ui = page(); const target = new ui.Element("section"); ui.document.body.append(target);
  let finishRead, finishWrite, saved = 0;
  const item = (key) => ({ persona_key: key, personas: [{ key, name: key }], participation: "followup",
    model_override: "", model_default: key, model_options: [{ name: key, label: key }],
    etag: '"v1"', channel_kind: key === "new" ? "direct" : "text" });
  const editor = ui.settings.create({ ...ui.panel.hooks, request(path, options = {}) {
    if (path.includes("/slow/")) return new Promise((resolve) => { finishRead = resolve; });
    if (options.method === "PUT") return new Promise((resolve) => { finishWrite = resolve; });
    return Promise.resolve({ item: item(path.includes("/new/") ? "new" : "old") });
  }, saved() { ++saved; } });
  const oldRead = editor.open(target, { scope_ref: "slow" });
  await editor.open(target, { scope_ref: "old" });
  finishRead({ item: item("slow") }); await oldRead;
  assert.equal(target.querySelector("select").value, "old");
  await click(target.querySelectorAll("button").find((value) => value.textContent === "保存频道设置"));
  await editor.open(target, { scope_ref: "new" });
  finishWrite({ item: item("old") }); await flush();
  assert.equal(target.querySelector("select").value, "new");
  assert.equal(target.querySelectorAll("select").length, 2);
  assert.match(target.querySelectorAll("select")[1].textContent, /跟随默认 · new/);
  assert.equal(saved, 0);
  assert.doesNotMatch(target.textContent, /频道设置已保存/);
});

test("confirmed response text appears once while failed control calls remain auditable", () => {
  const ui = page();
  const bundle = nativeBundle("deduplicated");
  bundle.inspection.model_calls[0].output_display = { kind: "messages", items: [{ role: "assistant", content: "confirmed deduplicated", tool_calls: [{ function: { name: "finish_turn", arguments: "{}" } }] }] };
  bundle.inspection.tool_calls.push({ tool_name: "finish_turn", status: "succeeded", call_event_ref: "finish-ok" },
    { tool_name: "finish_turn", status: "failed", call_event_ref: "finish-failed", error: "Delivery was not confirmed" });
  const flow = ui.panel.native(bundle);
  assert.equal(flow.textContent.match(/confirmed deduplicated/g).length, 1);
  assert.match(flow.querySelector(".model-record").textContent, /model-deduplicated/);
  const controls = flow.querySelectorAll(".tool-record").filter((item) => item.textContent.includes("结束回合"));
  assert.equal(controls.length, 1);
  assert.match(controls[0].textContent, /失败/);
  assert.doesNotMatch(controls[0].textContent, /Delivery was not confirmed|参数|结果/);
  assert.equal(ui.panel.calls(bundle).filter((item) => item.textContent.includes("结束回合")).length, 2);
});

test("model details show current input and long captured output without fetching system prompts", async () => {
  const ui = page(), calls = [];
  ui.panel.configureRequest(async (path) => { calls.push(path); assert.fail("Model details must not fetch provider request payloads"); });
  const bundle = nativeBundle("response");
  const call = bundle.inspection.model_calls[0];
  call.input_display.items.unshift({ role: "system", content: "SYSTEM PROMPT MUST NOT APPEAR" });
  call.output_display = { kind: "value", value: "Detailed model answer. ".repeat(120) + "Final answer paragraph.", truncated: false };
  const flow = ui.panel.native(bundle); ui.document.getElementById("io-view").append(flow);
  const model = flow.querySelector(".model-record"); model.open = true; await flush();
  assert.match(model.textContent, /question response/);
  assert.match(model.textContent, /Final answer paragraph\./);
  assert.doesNotMatch(model.textContent, /SYSTEM PROMPT MUST NOT APPEAR|输入上下文|继续读取/);
  assert.equal(model.querySelector("details"), null);
  assert.equal(calls.length, 0);
});

test("new activity preserves the older reading position and offers an explicit jump", async () => {
  const ui = page();
  let changed = false;
  const items = Array.from({ length: 20 }, (_, index) => ({ ...journalMessage(`reader-${index}`), created_at: new Date(Date.UTC(2026, 9, 28, 0, index)).toISOString() }));
  const feed = activityPage(ui, { request(path) {
    if (!new URL(path, "https://example.test").searchParams.has("after")) return { items, change_cursor: "reader:1" };
    return { items: changed ? [] : Array.from({ length: 8 }, (_, index) => ({ ...journalMessage(`new-tail-${index}`), created_at: new Date(Date.UTC(2026, 9, 28, 1, index)).toISOString() })), change_cursor: "reader:2" };
  } });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  feed.target.scrollTop = 200; feed.target.dispatchEvent(new Event("scroll")); await flush();
  const reading = feed.target.querySelectorAll(".activity-item")[2]; const offset = reading.getBoundingClientRect().top;
  await feed.controller.refresh(); changed = true; await flush();
  assert.equal(reading.getBoundingClientRect().top, offset);
  const jump = feed.target.parentElement.querySelector(".activity-unread-button");
  assert.equal(jump.parentElement.hidden, false);
  await click(jump);
  const unread = feed.target.querySelectorAll(".activity-item").find((row) => row.dataset.activityKey === "message:new-tail-0");
  assert.equal(unread.getBoundingClientRect().top, 12);
  assert.ok(feed.target.scrollTop < feed.target.scrollHeight - feed.target.clientHeight);
  assert.equal(jump.parentElement.hidden, true);
});

test("upward scrolling wins when resize arrives before the scroll event", async () => {
  const ui = page();
  const items = Array.from({ length: 20 }, (_, index) => ({ ...journalMessage(`race-${index}`), created_at: new Date(Date.UTC(2026, 9, 28, 0, index)).toISOString() }));
  const feed = activityPage(ui, { items });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  const intended = feed.target.scrollTop - 24;
  feed.target.scrollTop = intended;
  ui.resize(feed.target.querySelectorAll(".activity-item").at(-1)); await flush();
  assert.equal(feed.target.scrollTop, intended);
  feed.target.dispatchEvent(new Event("scroll")); await flush();
  assert.equal(feed.target.scrollTop, intended);
});

test("a missing-body receipt folds only beside its exact retained delivery", async () => {
  const ui = page();
  const duplicate = journalMessage("duplicate"), missing = journalMessage("missing");
  Object.assign(duplicate.message, { direction: "outgoing", content: "", content_available: false, delivery_event_refs: ["paired-delivery"] });
  Object.assign(missing.message, { direction: "outgoing", content: "", content_available: false, delivery_event_refs: [] });
  let revision = 1;
  const feed = activityPage(ui, {
    request: () => ({ items: [{ ...activityTurn("paired"), revision }, duplicate, missing], change_cursor: `paired:${revision}` }),
    fetchTurn: () => { const value = nativeBundle("paired"); if (revision > 1) value.inspection.outputs = []; return value; },
  });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  const rows = feed.target.querySelectorAll(".activity-item");
  const paired = rows.find((row) => row.dataset.activityKey === duplicate.key);
  const gap = rows.find((row) => row.dataset.activityKey === missing.key);
  assert.equal(paired.hidden, true);
  assert.equal(gap.hidden, false);
  assert.match(feed.target.querySelector(".delivery-record").textContent, /confirmed paired/);
  revision = 2; await feed.controller.refresh(); await flush();
  assert.equal(paired.hidden, false);
  assert.equal(gap.hidden, false);
});

test("inline calls retain useful content without exposing request metadata", () => {
  const ui = page(), value = nativeBundle("readable");
  value.inspection.model_calls[0].request_id = "INTERNAL_ONLY_REQUEST";
  value.inspection.model_calls[0].usage = { input_tokens: 24990 };
  value.inspection.model_calls[0].output_preview = "Keep the request_id column visible in the exported table.";
  value.inspection.tool_calls[0].arguments_preview = { query: "weekend route", request_id: "INTERNAL_ONLY_TOOL" };
  const flow = ui.panel.native(value);
  flow.querySelector(".model-record").open = true;
  flow.querySelector(".tool-record").open = true;
  assert.match(flow.textContent, /request_id column/);
  assert.match(flow.textContent, /weekend route/);
  assert.doesNotMatch(flow.textContent, /INTERNAL_ONLY/);
  assert.doesNotMatch(flow.textContent, /24990/);
});

test("opened source records do not keep historical round bodies mounted outside the viewport", async () => {
  const ui = page();
  const items = Array.from({ length: 80 }, (_, index) => ({ ...activityTurn(`viewport-${index}`), created_at: new Date(Date.UTC(2026, 9, 28, 0, index)).toISOString() }));
  const views = [];
  const feed = activityPage(ui, { items, fetchTurn(ref, options) { views.push(options.view || "reading"); return nativeBundle(ref); } });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  const tail = feed.target.querySelectorAll(".activity-turn").at(-1);
  feed.controller.pin("viewport-79", true);
  await feed.controller.bundle("viewport-79");
  feed.target.scrollTop = 0; feed.target.dispatchEvent(new Event("scroll")); await flush();
  assert.equal(tail.children.length, 0);
  assert.ok(feed.target.querySelectorAll(".activity-turn-body").length <= 10);
  assert.ok(views.every((view) => view === "reading"));
});

test("standalone live notices coalesce HTTP replay, preserve keyed messages and resume after hiding", async () => {
  const ui = page({ realtime: true }); ui.panel.showWorkspace();
  const calls = [];
  const session = { session_ref: "ordinary", scope_ref: "scope", sequence: 1, purpose: "chat", status: "active" };
  let cursor = 1;
  ui.configureFetch(async (path) => {
    const url = new URL(path, "https://manage.example"); calls.push(url);
    let data;
    if (url.pathname.endsWith("/scopes")) data = { items: [{ scope_ref: "scope" }, { scope_ref: "other" }] };
    else if (url.pathname.endsWith("/scopes/scope/sessions")) data = { items: [session] };
    else if (url.pathname.endsWith("/scopes/other/sessions")) data = { items: [] };
    else if (url.pathname.endsWith("/sessions/ordinary")) data = { item: session };
    else if (url.pathname.endsWith("/sessions/ordinary/turns")) data = { items: [journalMessage("live")], change_cursor: `live:${cursor++}` };
    else assert.fail(`Unexpected endpoint ${url.pathname}`);
    return { ok: true, json: async () => data };
  });
  await ui.panel.loadScopes(); await ui.panel.selectSession(session); await flush();
  assert.equal(ui.sockets.length, 1);
  const socket = ui.sockets[0]; assert.equal(socket.url, "wss://manage.example/api/llm-chat/sessions/updates?scope_ref=scope");
  const message = ui.document.getElementById("io-view").querySelector(".journal-message"); message.focus();
  socket.open(); socket.message({ type: "ready", scope_ref: "scope", epoch: "epoch", revision: 1 });
  await ui.runTimers(150);
  assert.ok(calls.some((url) => url.searchParams.get("after") === "live:1"));
  const before = calls.length;
  socket.message({ type: "changed", scope_ref: "scope", epoch: "epoch", revision: 2 });
  socket.message({ type: "changed", scope_ref: "scope", epoch: "epoch", revision: 3 });
  socket.message({ type: "changed", scope_ref: "other", epoch: "epoch", revision: 100 });
  await ui.runTimers(150);
  assert.equal(calls.length - before, 2);
  assert.equal(ui.document.getElementById("io-view").querySelector(".journal-message"), message);
  assert.equal(ui.document.activeElement, message);
  socket.message({ type: "changed", scope_ref: "scope", epoch: "epoch", revision: 3 });
  await ui.runTimers(150); assert.equal(calls.length - before, 2);
  const idleStart = calls.length;
  await ui.runTimers(60000);
  assert.equal(calls.length - idleStart, 1);
  assert.equal(calls.at(-1).searchParams.get("view"), "conversation");
  assert.equal(calls.at(-1).searchParams.get("after"), "live:3");
  socket.end(); await ui.runTimers(1000);
  assert.equal(ui.sockets.length, 2);
  ui.sockets[1].end(); assert.ok([...ui.timers.values()].some((timer) => timer.delay === 2000));
  ui.document.hidden = true; ui.document.dispatchEvent(new Event("visibilitychange"));
  assert.equal(ui.sockets[1].closed, true);
  const hiddenCalls = calls.length; await ui.runTimers(2000); assert.equal(calls.length, hiddenCalls);
  ui.document.hidden = false; ui.document.dispatchEvent(new Event("visibilitychange")); await ui.runTimers(150);
  assert.equal(ui.sockets.length, 3);
  assert.equal(calls.at(-1).searchParams.get("after"), "live:4");
  ui.document.getElementById("scope-select").value = "other";
  ui.document.getElementById("scope-select").dispatchEvent(new Event("change")); await flush();
  assert.equal(ui.sockets[2].closed, true);
  assert.equal(ui.sockets.at(-1).url.endsWith("scope_ref=other"), true);
  ui.window.dispatchEvent(new Event("pagehide")); assert.equal(ui.sockets.at(-1).closed, true);
});

test("iframe live subscriptions authenticate parent messages and unsubscribe on hide", async () => {
  const ui = page({ frame: true }); ui.panel.showWorkspace();
  ui.panel.configureRequest(async (path) => path.startsWith("/scopes?") ? { items: [{ scope_ref: "scope" }] } : { items: [] });
  await ui.panel.loadScopes(); await flush();
  assert.equal(ui.bridgeMessages.some(({ message }) => message.method === "subscribe"), false);
  ui.parentMessage({ type: "webui.ready" }); await flush();
  const subscription = ui.bridgeMessages.find(({ message }) => message.method === "subscribe");
  assert.ok(subscription);
  assert.equal(subscription.origin, "https://manage.example");
  assert.equal(subscription.message.payload.url, "/api/llm-chat/sessions/updates?scope_ref=scope");
  const beforeStatus = ui.document.getElementById("auto-refresh").textContent;
  ui.parentMessage({ id: subscription.message.id, ok: true, data: { type: "open" } }, "https://attacker.example");
  assert.equal(ui.document.getElementById("auto-refresh").textContent, beforeStatus);
  ui.parentMessage({ id: subscription.message.id, ok: true, data: { type: "open" } });
  assert.notEqual(ui.document.getElementById("auto-refresh").textContent, beforeStatus);
  ui.parentMessage({ id: subscription.message.id, ok: true, data: { type: "message", data: { type: "ready", scope_ref: "scope", epoch: "frame", revision: 1 } } });
  await ui.runTimers(150);
  ui.document.hidden = true; ui.document.dispatchEvent(new Event("visibilitychange"));
  const unsubscribe = ui.bridgeMessages.find(({ message }) => message.method === "unsubscribe");
  assert.equal(unsubscribe.message.payload.subscription_id, subscription.message.id);
  assert.notEqual(unsubscribe.message.id, subscription.message.id);
  ui.document.hidden = false; ui.document.dispatchEvent(new Event("visibilitychange")); await flush();
  const subscriptions = ui.bridgeMessages.filter(({ message }) => message.method === "subscribe");
  assert.equal(subscriptions.length, 2);
  assert.notEqual(subscriptions[1].message.id, subscription.message.id);
});

test("active advanced filters stay visible and can be removed independently of their disclosure", async () => {
  const ui = page(); ui.panel.showWorkspace();
  const calls = [];
  ui.panel.configureRequest(async (path) => {
    calls.push(new URL(path, "https://example.test"));
    return path.startsWith("/scopes?") ? { items: [{ scope_ref: "scope" }] } : { items: [] };
  });
  await ui.panel.loadScopes(); await flush();
  ui.document.getElementById("session-search-member").value = "Alice";
  ui.document.getElementById("session-search-start").value = "2026-11-01";
  ui.document.getElementById("session-advanced").open = true;
  ui.document.getElementById("session-search-form").dispatchEvent(new Event("submit", { cancelable: true })); await flush();
  assert.equal(ui.document.getElementById("session-advanced").open, false);
  const filters = ui.document.getElementById("session-active-filters");
  assert.equal(filters.querySelectorAll("button").length, 2);
  assert.match(filters.textContent, /Alice/);
  assert.match(filters.textContent, /2026-11-01/);
  await click(filters.querySelector("button"));
  assert.equal(calls.at(-1).searchParams.has("member"), false);
  assert.equal(calls.at(-1).searchParams.get("start"), "2026-11-01");
  assert.equal(filters.querySelectorAll("button").length, 1);
});

test("expired contact proposals retain delivered prefixes and unknown in-flight outcomes separately", () => {
  const ui = page();
  const review = ui.panel.review({ review_ref: "expiry", status: "completed", transaction_committed: true,
    decision: { status: "expired", reason: "action_window_expired" },
    contacts: [
      { attempt_ref: "unsent", target: "channel", status: "expired", reason: "action_window_expired", confirmed_count: 0 },
      { attempt_ref: "prefix", target: "channel", status: "delivered", reason: "action_window_expired", confirmed_count: 1 },
      { attempt_ref: "inflight", target: "channel", status: "unknown", reason: "action_window_expired", confirmed_count: null },
    ] });
  const contacts = review.querySelectorAll(".companion-contact");
  assert.match(contacts[0].textContent, /已过期/);
  assert.match(contacts[0].textContent, /建议已过适用时间/);
  assert.match(contacts[1].textContent, /已确认送达/);
  assert.match(contacts[1].textContent, /1 条/);
  assert.match(contacts[2].textContent, /结果未知/);
  assert.doesNotMatch(contacts[1].textContent, /已过期/);
  assert.doesNotMatch(contacts[2].textContent, /确认送达 0/);
});

test("model prose is visible while search keywords and sources wait for explicit opening", async () => {
  const ui = page(), evidence = [];
  const turn = activityTurn("hybrid", "2026-10-28T00:00:02Z"); turn.turn.sequence = 17;
  turn.reading = [
    legacyReadingMessage("progress", "Confirmed progress", { sequence: 4, direction: "outgoing", delivery: "confirmed", speaker: { name: "Bot", role: "assistant" } }),
    legacyReadingMessage("input", "Legacy question", { sequence: 1 }),
  ];
  turn.call_steps = [
    { kind: "model", event_ref: "first", sequence: 2, number: 1, name: "model-a", status: "succeeded", duration_ms: 820 },
    { kind: "tool", event_ref: "lookup", sequence: 3, name: "web_search", query: "park", status: "succeeded", duration_ms: 0 },
    { kind: "model", event_ref: "second", sequence: 5, number: 2, status: "failed", duration_ms: 1400 },
    { kind: "model_response", event_ref: "orphan", sequence: 6, number: null, status: "recorded" },
    { kind: "model_attempt", event_ref: "aggregate", sequence: 7, number: null, status: "unknown" },
  ];
  turn.call_steps_truncated = true;
  const receipt = journalMessage("covered", { direction: "outgoing", content_available: false, delivery_event_refs: ["progress"] });
  const feed = activityPage(ui, { view: "conversation", openNative: (ref) => evidence.push(ref), request(path) {
    if (path.includes("/sessions/")) return { items: [turn, receipt, journalMessage("before")] };
    const url = new URL(path, "https://example.test");
    assert.equal(url.pathname, "/turns/hybrid/bundle");
    assert.equal(url.searchParams.get("view"), "call");
    const ref = url.searchParams.get("event_ref");
    if (ref === "first") return { item: { kind: "model", call: { status: "succeeded", input_display: { kind: "messages", items: [
      { role: "user", content: "Safe current input" }, { role: "system", content: "Private system prompt" },
    ] }, output_display: { kind: "value", value: "Confirmed progress" } } } };
    if (ref === "lookup") return { item: { kind: "tool", call: { tool_name: "web_search", status: "succeeded", titles: ["Route through the park"], arguments_preview: "PRIVATE REQUEST", result_preview: "guidance: SECRET" } } };
    if (ref === "second") return { item: { kind: "model", call: { status: "failed", output_kind: "error", output_display: { kind: "value", value: "Upstream timed out" } } } };
    if (ref === "orphan") return { item: { kind: "model_response", call: {
      status: "recorded", output_display: { kind: "value", value: null, truncated: true }, output_preview: "Unpaired historical output",
      input_display: { kind: "messages", items: [{ role: "user", content: "Not associated" }] },
    } } };
    return { item: { kind: "model_attempt", call: { status: "unknown" } } };
  } });
  ui.panel.configureRequest(async (path) => assert.fail(`Unexpected raw payload read: ${path}`));
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  assert.deepEqual(feed.calls, ["/sessions/ordinary/turns?view=conversation&limit=40"]);
  assert.equal(feed.target.querySelector(".activity-turn-title").textContent, "模型轮次 #17");
  assert.ok(feed.target.querySelectorAll(".activity-item").find((row) => row.dataset.activityKey === receipt.key).hidden);
  assert.match(feed.target.querySelectorAll(".activity-item")[0].textContent, /ordinary before/);
  const body = feed.target.querySelector(".activity-turn-body");
  assert.deepEqual(body.children.slice(0, 7).map((row) => row.dataset.recordKey), [
    "reading:input", "step:model:first", "step:tool:lookup", "reading:progress", "step:model:second", "step:model_response:orphan", "step:model_attempt:aggregate",
  ]);
  const [first, tool, second, orphan, aggregate] = body.querySelectorAll(".activity-call-step");
  const steps = [first, tool, second, orphan, aggregate].map((row) => row.querySelector(".activity-call-detail"));
  assert.ok(steps.every((fold) => fold.tagName === "DETAILS" && fold.firstElementChild.tagName === "SUMMARY" && !fold.open));
  assert.match(first.textContent, /模型请求 1.*model-a.*成功.*820 ms/);
  assert.match(tool.textContent, /web_search.*0 ms/);
  assert.doesNotMatch(tool.textContent, /park/);
  assert.match(second.textContent, /模型请求 2.*失败.*1.40 s/);
  assert.match(orphan.textContent, /模型响应.*已记录/);
  assert.match(aggregate.textContent, /历史模型尝试/);
  assert.doesNotMatch(body.textContent, /未关联请求|请求数未知|耗时未记录|还有调用记录/);
  ui.visibility(steps[1].firstElementChild, true); await flush();
  assert.equal(tool.querySelector(".activity-call-preview"), null);
  assert.doesNotMatch(tool.textContent, /Route through the park|参数|结果/);
  assert.equal(tool.querySelector(".call-panel"), null);
  assert.equal(feed.calls.length, 1);
  for (const fold of [steps[0], ...steps.slice(2)]) ui.visibility(fold.firstElementChild, true);
  await flush();
  assert.equal(first.querySelector(".activity-call-preview").textContent, "");
  assert.match(second.querySelector(".activity-call-preview").textContent, /错误Upstream timed out/);
  assert.match(orphan.querySelector(".activity-call-preview").textContent, /Unpaired historical output/);
  assert.equal(aggregate.querySelector(".activity-call-preview").textContent, "");
  assert.doesNotMatch(body.textContent, /Private system prompt|Safe current input|Not associated/);
  assert.equal(body.textContent.match(/Confirmed progress/g).length, 1);
  assert.ok(steps.every((fold) => !fold.open));
  assert.deepEqual(feed.calls.slice(1), ["/turns/hybrid/bundle?view=call&event_ref=first", "/turns/hybrid/bundle?view=call&event_ref=second", "/turns/hybrid/bundle?view=call&event_ref=orphan", "/turns/hybrid/bundle?view=call&event_ref=aggregate"]);
  const callReads = feed.calls.length;
  steps[1].open = true; await flush();
  assert.match(steps[1].textContent, /搜索词：park/);
  assert.match(steps[1].textContent, /Route through the park/);
  assert.doesNotMatch(steps[1].textContent, /SECRET|PRIVATE REQUEST|guidance/);
  assert.deepEqual(feed.calls.slice(callReads), ["/turns/hybrid/bundle?view=call&event_ref=lookup"]);
  steps[1].open = false; await flush();
  assert.doesNotMatch(tool.textContent, /Route through the park/);
  steps[1].open = true; await flush();
  assert.match(tool.textContent, /Route through the park/);
  assert.equal(feed.calls.length, callReads + 1);
  assert.deepEqual(feed.nativeCalls, []);
  await click(feed.target.querySelector(".activity-turn-heading button"));
  assert.deepEqual(evidence, ["hybrid"]);
});

test("live request updates retain disclosure and focus, and failed details retry only that record", async () => {
  const ui = page(); let revision = 1, detailReads = 0;
  const feed = activityPage(ui, { view: "conversation", request(path) {
    if (path.includes("/sessions/")) {
      return { items: [{ ...activityTurn("live"), revision, call_steps: [
        { kind: "model", event_ref: "stream", sequence: 1, number: 1, status: revision === 1 ? "running" : "failed", duration_ms: revision === 1 ? null : 200 },
      ] }] };
    }
    assert.equal(path, "/turns/live/bundle?view=call&event_ref=stream");
    if (++detailReads === 2) throw new Error("暂时无法读取该记录");
    return { item: { kind: "model", call: revision === 1 ? { status: "running" }
      : { status: "failed", output_kind: "error", output_display: { kind: "value", value: "Connection refused" } } } };
  } });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  const first = feed.target.querySelector(".activity-call-detail");
  assert.match(first.textContent, /生成中/);
  ui.visibility(first.firstElementChild, true); await flush();
  assert.equal(feed.target.querySelector(".activity-call-preview").textContent, "");
  first.firstElementChild.focus(); first.open = true; await flush();
  assert.equal(detailReads, 1);
  revision = 2; await feed.controller.refresh(); await flush();
  const updated = feed.target.querySelector(".activity-call-detail");
  assert.equal(updated.open, true);
  assert.equal(ui.document.activeElement, updated.firstElementChild);
  assert.match(updated.textContent, /失败.*200 ms.*暂时无法读取该记录/);
  assert.equal(detailReads, 2);
  await click(updated.querySelector("button"));
  assert.match(updated.textContent, /Connection refused/);
  assert.equal(detailReads, 3);
  assert.deepEqual(feed.nativeCalls, []);
});

test("explicit and passive model-output consumers share work and release it independently", async () => {
  const ui = page(), pending = [], payloads = [];
  const feed = activityPage(ui, { view: "conversation", request(path, { signal }) {
    if (path.includes("view=activity")) return { items: [] };
    if (path.includes("view=conversation")) return { items: [{ ...activityTurn("races"), call_steps: [
      { kind: "model", event_ref: "lookup", sequence: 1, status: "succeeded", number: 1 },
    ] }] };
    assert.equal(path, "/turns/races/bundle?view=call&event_ref=lookup");
    return new Promise((resolve) => pending.push({ signal, resolve }));
  } });
  ui.panel.configureRequest((path, { signal }) => {
    assert.equal(path, "/events/exact-result/payload?path=content&offset=0&limit=16000");
    return new Promise((resolve) => payloads.push({ signal, resolve }));
  });
  const selection = { session_ref: "ordinary" };
  await feed.controller.open(feed.target, selection); await flush();
  const step = feed.target.querySelector(".activity-call-detail");
  ui.visibility(step.firstElementChild, true); await flush();
  step.open = true; await flush();
  assert.equal(pending.length, 1);
  step.open = false;
  assert.equal(pending[0].signal.aborted, false);
  ui.visibility(step.firstElementChild, false);
  assert.equal(pending[0].signal.aborted, true);
  step.open = true; await flush();
  assert.equal(pending.length, 2);
  pending[0].resolve({ item: { kind: "model", call: { output_display: { kind: "value", value: "Stale detail" } } } });
  pending[1].resolve({ item: { kind: "model", call: { output_deferred: true, response_event_ref: "exact-result", output_path: "content" } } });
  await flush();
  assert.doesNotMatch(step.textContent, /Stale detail/);
  assert.equal(payloads.length, 1);
  await feed.controller.open(feed.target, selection, "activity"); await flush();
  assert.equal(payloads[0].signal.aborted, true);
  payloads[0].resolve({ item: { format: "text", offset: 0, next_offset: null, total_chars: 12, digest: "old", revision: 1, data: "Late payload" } });
  await flush();
  assert.doesNotMatch(step.textContent + feed.target.textContent, /Stale detail|Late payload/);
  assert.equal(feed.target.querySelector(".activity-call-step"), null);
});

test("one visible detail budget covers long text, quotes and calls and releases queued work offscreen", async () => {
  const ui = page(), pending = [];
  const long = journalMessage("long-budget", { content_truncated: true, source_revision: 1 });
  const reply = journalMessage("reply-budget", { reply_to_message_ref: "quote-budget" });
  const turn = { ...activityTurn("budget"), call_steps: Array.from({ length: 4 }, (_, index) => ({
    kind: "model", event_ref: `model-${index}`, number: index + 1, sequence: index + 1, status: "succeeded",
  })) };
  const feed = activityPage(ui, { view: "conversation", request(path, { signal }) {
    if (path.includes("/turns?")) return { items: [long, reply, turn] };
    return new Promise((resolve) => pending.push({ path, signal, resolve }));
  } });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  const longRow = feed.target.querySelector(".journal-current-text");
  const quote = feed.target.querySelector(".journal-reply");
  const calls = feed.target.querySelectorAll(".activity-call-detail summary");
  for (const element of [longRow, quote, ...calls]) ui.visibility(element, true);
  await flush();
  assert.equal(pending.length, 3);
  assert.deepEqual(pending.map(({ path }) => path), [
    "/sessions/ordinary/messages/long-budget?view=conversation", "/sessions/ordinary/messages/quote-budget?view=conversation",
    "/turns/budget/bundle?view=call&event_ref=model-0",
  ]);
  for (const element of calls.slice(1)) ui.visibility(element, false);
  ui.visibility(longRow, false);
  assert.equal(pending[0].signal.aborted, true);
  pending[0].resolve({ item: { ...long.message, content_truncated: false, content: "Late long text" } });
  pending[1].resolve({ item: { message_ref: "quote-budget", content: "Visible target" } });
  pending[2].resolve({ item: { kind: "model", call: { output_kind: "tool_calls" } } });
  await flush();
  assert.equal(pending.length, 3);
  assert.match(quote.textContent, /Visible target/);
  assert.equal(feed.target.querySelector(".activity-call-preview").textContent, "");
  assert.doesNotMatch(feed.target.textContent, /Late long text/);
  assert.equal(feed.target.querySelector(".activity-call-detail[open]"), null);
});
