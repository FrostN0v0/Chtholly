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
    getClientRects() {
      if (!this.isConnected) return [];
      for (let item = this; item; item = item.parentElement) {
        if (item.hidden) return [];
        if (item.tagName === "DETAILS" && !item.open && item !== this && !item.querySelector("summary")?.contains(this)) return [];
        if (item.classList.contains("inspector") && workspace.dataset.view === "list") return [];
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
  const inspector = new Element("section"); inspector.className = "inspector";
  inspector.append(document.getElementById("io-view")); workspace.append(inspector);
  for (const name of ["io", "timeline", "context", "relationship"]) {
    const tab = document.getElementById(`tab-${name}`);
    tab.setAttribute("role", "tab"); tab.dataset.tab = name;
    tab.setAttribute("aria-selected", String(name === "io"));
    const view = document.getElementById(`${name}-view`); view.hidden = name !== "io";
    inspector.append(tab, view);
  }
  document.querySelectorAll = (selector) => document.body.querySelectorAll(selector);
  document.querySelector = (selector) => document.body.querySelector(selector);
  const window = new EventTarget();
  window.parent = window;
  window.scrollTo = () => {};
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
  let animationId = 0;
  const animationFrames = new Set();
  const sandbox = createContext({
    window, document, URL: BrowserURL, URLSearchParams, AbortController, AbortSignal, DOMException, Blob,
    IntersectionObserver, MutationObserver, ResizeObserver,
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
  sandbox.SessionTree = window.SessionTree;
  runInContext(activity, sandbox);
  sandbox.SessionActivity = window.SessionActivity;
  runInContext(app + `
    const renderSessionWorkspace = renderWorkspace;
    const renderSessionList = renderTurns;
    renderTurns = () => {};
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
      hooks: { node, button, disclosure, badge, date, showError, appendMessageImages: appendActivityImages, messageCoverage: messageTimelineCoverage },
      payload: { open: openPayload, load: loadPayloadPage, rich: renderRichPayload, get: () => state.payload },
      configureRequest(fn) { request = fn; },
      inspect: inspectBundle,
      observeWorkspaceRender(callback) { renderWorkspace = callback; },
      inspectionRevision() { return state.inspectionRevision; },
      showWorkspace() { renderWorkspace = renderSessionWorkspace; renderTurns = renderSessionList; },
      loadScopes,
      selectSession,
      selection: () => ({ scope: state.scope, session: state.session, turn: state.turn, detail: state.detail }),
      refreshImages: refreshVisibleAttachments,
    };
  `, sandbox);
  return { panel: sandbox.panel, document, Element, activity: window.SessionActivity, navigation: window.SessionTree, companion: window.SessionCompanion,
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
function activityTurn(ref, timestamp = "2026-10-28T00:00:00Z", relation = "direct") {
  return { kind: "turn", key: `turn:${ref}`, revision: 1, created_at: timestamp, scope_ref: "scope", session_ref: "ordinary", relation,
    turn: { turn_ref: ref, sequence: 1, purpose: relation === "reminder" ? "reminder" : "chat", status: "completed" } };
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
      if (!path.includes("/turns?")) return result;
      return { change_cursor: "test:1", removed_keys: [], ...result, items: (result.items || []).map((item) => ({ revision: 1, ...item })) };
    },
    fetchTurn(ref, requestOptions) { nativeCalls.push(ref); return options.fetchTurn ? options.fetchTurn(ref, requestOptions) : nativeBundle(ref); },
    renderNative: ui.panel.native,
    renderReview: (review) => ui.panel.hooks.node("div", "review-detail", `review detail ${review.review_ref}`),
    inspect: options.inspect || (() => {}), evidence: options.evidence || (() => {}),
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

test("ordinary session feed leaves every native body lazy until explicitly expanded", async () => {
  const ui = page();
  const review = { kind: "review", key: "review:r", scope_ref: "scope", session_ref: "ordinary", created_at: "2026-10-28T00:00:01Z", review: { review_ref: "r", status: "completed" } };
  const reminder = { ...activityTurn("scheduled", "2026-10-28T00:00:02Z", "reminder"), reminder: { goal: "remember", delivery: "dm", status: "active", destination: { type: "dm", platform_user_id: "user", is_source_scope: false } } };
  const uiFeed = activityPage(ui, { request(path) {
    if (path.includes("/companion/reviews/")) return { item: { review_ref: "r", native_turn: { turn_ref: "reflection" } } };
    return { items: [activityTurn("first"), review, reminder], next_cursor: null };
  }, fetchTurn: async (ref) => nativeBundle(ref, ref === "reflection" ? "companion_reflection" : ref === "scheduled" ? "reminder" : "chat") });
  await uiFeed.controller.open(uiFeed.target, { session_ref: "ordinary" }); await flush();
  assert.match(uiFeed.calls[0], /view=activity/);
  assert.equal(uiFeed.target.querySelector(".activity-turn").firstElementChild.tagName, "DETAILS");
  assert.equal(uiFeed.target.querySelectorAll(".delivery-record").length, 0);
  assert.equal(uiFeed.nativeCalls.length, 0);
  uiFeed.target.querySelector(".activity-turn details").open = true; await flush();
  assert.equal(uiFeed.target.querySelectorAll(".delivery-record").length, 1);
  assert.equal(uiFeed.calls.some((path) => path.includes("/companion/reviews/")), false);
  const reviewDetails = uiFeed.target.querySelector(".activity-review details");
  reviewDetails.open = true; reviewDetails.dispatchEvent(new Event("toggle")); await flush();
  assert.match(reviewDetails.textContent, /review detail r/);
  assert.equal(reviewDetails.querySelectorAll(".model-record").length, 0);
  assert.equal(reviewDetails.querySelectorAll(".tool-record").length, 0);
  const scheduled = uiFeed.target.querySelectorAll(".activity-turn")[1].querySelector("details");
  scheduled.open = true; scheduled.dispatchEvent(new Event("toggle")); await flush();
  assert.match(scheduled.textContent, /\u975e\u672c\u9891\u9053\u9001\u8fbe/);
  assert.equal(scheduled.querySelector(".activity-preparation").open, false);
  assert.match(scheduled.querySelector(".delivery-record").textContent, /confirmed scheduled/);
});

test("a conversation opened while hidden loads when it becomes visible", async () => {
  const ui = page();
  const feed = activityPage(ui, { items: [journalMessage("foreground", 75)] });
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
  record.querySelector("details").open = true; await flush();
  const model = record.querySelector(".model-record");
  model.open = true; model.querySelector("summary").focus();
  feed.target.scrollTop = 37;
  await click(feed.target.querySelector(".activity-controls button"));
  assert.equal(feed.target.querySelector(".activity-controls button").disabled, false);
  await click(feed.target.querySelector(".activity-controls button")); await flush();
  assert.equal(feed.target.querySelectorAll(".activity-turn").length, 2);
  await feed.controller.refresh(); await flush();
  assert.equal(feed.target.querySelectorAll(".activity-turn")[1], record);
  assert.equal(model.open, true);
  assert.equal(ui.document.activeElement, model.querySelector("summary"));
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
  assert.equal(peak, 0);
  for (const fold of feed.target.querySelectorAll(".activity-disclosure")) fold.open = true;
  await flush();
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

test("changed native bundle refresh preserves expanded requests, focus and scroll", async () => {
  const ui = page();
  let revision = 0;
  const feed = activityPage(ui, {
    request: async () => ({ items: [{ ...activityTurn("changing"), revision: ++revision }], change_cursor: `change:${revision}`, next_cursor: null }),
    fetchTurn: async (ref) => {
      const bundle = nativeBundle(ref);
      bundle.inspection.outputs[0].content = `confirmed revision ${revision}`;
      return bundle;
    },
  });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  feed.target.querySelector(".activity-turn details").open = true; await flush();
  const model = feed.target.querySelector(".model-record");
  model.open = true; model.querySelector("summary").focus(); feed.target.scrollTop = 63;
  const request = model.querySelectorAll("details").find((item) => item.dataset.detailKey === "request-messages");
  request.open = true;
  request.querySelector(".invocation-content").scrollTop = 21;
  await feed.controller.refresh(); await flush();
  const refreshed = feed.target.querySelector(".model-record");
  assert.equal(refreshed.open, true);
  assert.equal(ui.document.activeElement, refreshed.querySelector("summary"));
  assert.equal(feed.target.scrollTop, 63);
  const refreshedRequest = refreshed.querySelectorAll("details").find((item) => item.dataset.detailKey === "request-messages");
  assert.equal(refreshedRequest.open, true);
  assert.equal(refreshedRequest.querySelector(".invocation-content").scrollTop, 21);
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
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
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
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  assert.equal(feed.calls.length, 1);
  feed.target.querySelector(".journal-full-message").open = true; await flush();
  const full = feed.target.querySelector(".journal-full-message");
  assert.equal(full.open, true);
  assert.match(full.textContent, /Full saved original text/);
  await feed.controller.refresh(); await flush();
  assert.equal(feed.target.querySelector(".journal-full-message"), full);
  assert.equal(feed.calls.filter((path) => path.includes("/messages/long")).length, 1);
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
  const feed = activityPage(ui, { items: [journalMessage("private-image", null, { source_revision: 3, images: [{ index: 0, loadable: true }] })] });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  assert.deepEqual(downloads, []);
  const image = feed.target.querySelector(".journal-images button");
  ui.visibility(image, true); await flush();
  assert.deepEqual(downloads, ["/scopes/scope/messages/private-image/images/0?revision=3"]);
  await click(image);
  assert.equal(downloads.length, 1);
  assert.equal(ui.document.getElementById("image-dialog").open, true);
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
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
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

test("session workspace reads session activity and expands native calls without replacing the conversation", async () => {
  const ui = page();
  ui.panel.showWorkspace();
  const calls = [];
  const session = { session_ref: "ordinary", scope_ref: "scope", sequence: 4, purpose: "chat", status: "active" };
  ui.configureFetch(async (url, options) => {
    url = new URL(url, "https://example.test");
    calls.push(url.pathname + url.search);
    assert.equal(options.credentials, "same-origin");
    assert.equal(options.cache, "no-store");
    let data;
    if (url.pathname.endsWith("/scopes")) data = { items: [{ scope_ref: "scope", channel_name: "Channel" }] };
    else if (url.pathname.endsWith("/scopes/scope/sessions")) data = { items: [session] };
    else if (url.pathname.endsWith("/sessions/ordinary")) data = { item: session };
    else if (url.pathname.endsWith("/sessions/ordinary/turns")) {
      assert.equal(url.searchParams.get("view"), "activity");
      data = { items: [journalMessage("received"), activityTurn("native")], change_cursor: "native:1" };
    } else if (url.pathname.endsWith("/turns/native/bundle")) data = nativeBundle("native");
    else if (url.pathname.endsWith("/events/native-result/payload")) data = { item: { format: "text", data: "Full native tool result", offset: 0, next_offset: null, total_chars: 23, digest: "native", revision: 1 } };
    else assert.fail(`Unexpected endpoint ${url.pathname}`);
    return { ok: true, json: async () => data };
  });
  await ui.panel.loadScopes(); await flush();
  assert.equal(ui.panel.selection().session.session_ref, "ordinary");
  assert.equal(ui.document.getElementById("turn-list").querySelectorAll("button").length, 1);
  const conversation = ui.document.getElementById("io-view");
  const message = conversation.querySelector(".journal-message");
  assert.equal(calls.some((path) => path.includes("/bundle")), false);
  const turn = conversation.querySelector(".activity-turn details");
  turn.open = true; await flush();
  assert.equal(conversation.querySelectorAll(".model-record").length, 1);
  assert.equal(conversation.querySelectorAll(".tool-record").length, 1);
  const model = turn.querySelector(".model-record"); model.open = true;
  assert.equal(model.querySelectorAll(".invocation-content").length, 1);
  const request = model.querySelectorAll("details").find((item) => item.dataset.detailKey === "request-messages");
  request.open = true;
  assert.equal(request.querySelectorAll(".invocation-content").length, 1);
  const tool = turn.querySelector(".tool-record"); tool.open = true;
  await click(tool.querySelectorAll("button").find((item) => item.dataset.focusKey?.startsWith("native-result|")));
  assert.match(ui.document.getElementById("payload-reader").textContent, /Full native tool result/);
  assert.ok(calls.some((path) => path.startsWith("/api/llm-chat/sessions/events/native-result/payload?")));
  const inspect = turn.querySelectorAll("button").find((item) => item.dataset.focusKey === "turn:native:inspect");
  await click(inspect);
  assert.equal(ui.panel.selection().turn.turn_ref, "native");
  assert.equal(conversation.querySelector(".journal-message"), message);
  assert.equal(ui.document.getElementById("sessions-workspace").dataset.view, "detail");
  assert.equal(calls.some((path) => /\/scopes\/[^/]+\/(?:activity|turns\/|events\/)/.test(path)), false);
});

test("switching sessions aborts stale reads without borrowing the receive-session identity", async () => {
  const ui = page();
  let resolveOld, oldSignal;
  const feed = activityPage(ui, { request(path, { signal }) {
    if (path.includes("/sessions/old/")) { oldSignal = signal; return new Promise((resolve) => { resolveOld = resolve; }); }
    if (path.includes("/messages/linked")) return { item: { ...journalMessage("linked").message, content: "Full linked message", content_truncated: false } };
    return { items: [{ ...journalMessage("linked", null, { content_truncated: true }), session_ref: "receive-session" }], change_cursor: "new:1" };
  } });
  const old = feed.controller.open(feed.target, { session_ref: "old" }); await flush();
  await feed.controller.open(feed.target, { session_ref: "selected" }); await flush();
  assert.equal(oldSignal.aborted, true);
  resolveOld({ items: [journalMessage("stale")] }); await old; await flush();
  assert.doesNotMatch(feed.target.textContent, /ordinary stale/);
  feed.target.querySelector(".journal-full-message").open = true; await flush();
  assert.ok(feed.calls.includes("/sessions/selected/messages/linked"));
  assert.equal(feed.calls.some((path) => path.includes("/sessions/receive-session/")), false);
  assert.match(feed.target.textContent, /Full linked message/);
});

test("native read errors remain visible and only an explicit retry reads the turn again", async () => {
  const ui = page();
  let reads = 0;
  const feed = activityPage(ui, { items: [activityTurn("failed")], fetchTurn(ref) {
    if (++reads === 1) throw new Error("Authentication required");
    return nativeBundle(ref);
  } });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  const fold = feed.target.querySelector(".activity-turn details"); fold.open = true; await flush();
  const error = fold.querySelector(".error");
  assert.equal(error.textContent, "Authentication required");
  assert.equal(reads, 1);
  assert.equal(fold.querySelectorAll(".delivery-record").length, 0);
  await click(error.nextElementSibling);
  assert.equal(reads, 2);
  assert.equal(fold.querySelectorAll(".error").length, 0);
  assert.match(fold.querySelector(".delivery-record").textContent, /confirmed failed/);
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
  assert.equal(ui.panel.selection().turn, null);
  assert.equal(ui.panel.selection().detail, null);
  assert.equal(ui.document.getElementById("io-view").querySelectorAll(".activity-turn").length, 0);
});

test("short legacy messages keep on-demand source details without requiring truncation", async () => {
  const ui = page();
  const preview = journalMessage("legacy-short", null, { detail_available: true });
  const feed = activityPage(ui, { request(path) {
    if (path.includes("/messages/legacy-short")) return { item: { ...preview.message, content: "Saved original source" } };
    return { items: [preview], change_cursor: "legacy:1" };
  } });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  assert.equal(feed.calls.length, 1);
  feed.target.querySelector(".journal-full-message").open = true; await flush();
  assert.ok(feed.calls.includes("/sessions/ordinary/messages/legacy-short"));
  assert.match(feed.target.querySelector(".journal-full-message").textContent, /Saved original source/);
});

test("revoked or unversioned journal images never borrow native audit attachments", async () => {
  const ui = page(); const downloads = [];
  ui.panel.configureRequest(async (path) => { downloads.push(path); throw new Error("Unexpected image read"); });
  const feed = activityPage(ui, { items: [
    journalMessage("revoked", null, { source_revision: 4, images: [{ index: 0, loadable: false, url: `/api/llm-chat/sessions/events/input/attachments/input_${"a".repeat(32)}` }] }),
    journalMessage("unversioned", null, { images: [{ index: 0, loadable: true }] }),
  ] });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  assert.equal(feed.target.querySelectorAll(".journal-images button").length, 0);
  assert.deepEqual(downloads, []);
});

test("indexed native images retain their own event attachment path", async () => {
  const ui = page(); const downloads = [];
  const attachment = `input_${"a".repeat(32)}`;
  ui.panel.configureRequest(async (path, options) => { assert.equal(options.responseType, "blob"); downloads.push(path); return pngBlob(); });
  const feed = activityPage(ui, { items: [journalMessage("legacy-indexed", null, {
    event_ref: "native-input", images: [{ event_ref: "native-input", index: 1, mime: "image/png", name: "Original image",
      url: `https://manage.example/api/llm-chat/sessions/events/native-input/attachments/${attachment}` }],
  })] });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  await click(feed.target.querySelector(".images button"));
  assert.deepEqual(downloads, [`/events/native-input/attachments/${attachment}`]);
});

test("closing an image preview revokes its bytes and leaves no automatic replacement request", async () => {
  const ui = page(); const downloads = [];
  ui.panel.configureRequest(async (path) => { downloads.push(path); return pngBlob(); });
  const feed = activityPage(ui, { items: [journalMessage("close", null, { source_revision: 1, images: [{ index: 0, loadable: true }] })] });
  await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
  const thumb = feed.target.querySelector(".journal-images button");
  ui.visibility(thumb, true); await flush();
  const source = thumb.querySelector("img").src;
  assert.ok(ui.objectURLs.has(source));
  await click(thumb);
  ui.document.getElementById("image-dialog").close(); ui.mutations(); await flush();
  assert.equal(ui.objectURLs.size, 0);
  assert.ok(ui.revokedURLs.includes(source));
  assert.equal(thumb.querySelector("img").src, "");
  assert.equal(ui.document.getElementById("image-preview").src, "");
  assert.equal(downloads.length, 1);
  await click(thumb);
  assert.equal(downloads.length, 2);
  assert.equal(ui.document.getElementById("image-dialog").open, true);
});

test("message revisions discard the old preview and never reuse its Blob for the new revision", async () => {
  const ui = page(); const downloads = [];
  let revision = 1;
  ui.panel.configureRequest(async (path) => { downloads.push(path); return pngBlob(); });
  const feed = activityPage(ui, { request() {
    return { items: [{ ...journalMessage("changing-image", null, { source_revision: revision, images: [{ index: 0, loadable: revision < 3 }] }), revision }], change_cursor: `image:${revision}` };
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
    const feed = activityPage(ui, { items: [journalMessage("pending", null, { source_revision: 1, images: [{ index: 0, loadable: true }] })] });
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
  const feed = activityPage(ui, { items: [journalMessage("many", null, { source_revision: 2, images: Array.from({ length: 8 }, (_, index) => ({ index, loadable: true })) })] });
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
    const feed = activityPage(ui, { items: [journalMessage(action, null, { source_revision: 1, images: [{ index: 0, loadable: true }] })] });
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
    const feed = activityPage(ui, { items: [journalMessage(response, null, { source_revision: 1, images: [{ index: 0, loadable: true }] })] });
    await feed.controller.open(feed.target, { session_ref: "ordinary" }); await flush();
    const thumb = feed.target.querySelector(".journal-images button");
    ui.visibility(thumb, true); await flush();
    assert.equal(thumb.disabled, true);
    assert.equal(thumb.querySelector("img").src, "");
    assert.equal(ui.objectURLs.size, 0);
    assert.equal(ui.document.getElementById("image-dialog").open, false);
  }
});
