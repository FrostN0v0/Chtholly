"use strict";

(function defineSessionTree(global) {
  function create(hooks) {
    const { node, button, date, label, personaName, selectSession } = hooks;
    const entries = new Map();
    function render(target, data) {
      const focused = target.contains(document.activeElement) ? document.activeElement.dataset.focusKey : null;
      const scroll = target.scrollTop;
      if (!data.scope) { entries.clear(); target.replaceChildren(node("p", "empty", "请选择频道")); return; }
      const sessions = data.sessions.filter((session) => (session.purpose || "chat") === "chat" && !session.reminder_task_ref)
        .sort((a, b) => data.newestFirst ? b.sequence - a.sequence : a.sequence - b.sequence);
      const wanted = new Set(sessions.map((session) => session.session_ref));
      for (const [ref, row] of entries) if (!wanted.has(ref)) { row.root.remove(); entries.delete(ref); }
      for (const placeholder of target.querySelectorAll(".empty")) placeholder.remove();
      let previous = null;
      for (const session of sessions) {
        let row = entries.get(session.session_ref);
        if (!row) {
          row = { item: session };
          row.root = button("", () => selectSession(row.item), "list-item session-entry");
          row.root.dataset.focusKey = `session:${session.session_ref}`; row.root.dataset.recordKey = session.session_ref;
          const heading = node("div", "item-heading");
          row.title = node("strong"); row.status = node("span", "badge"); heading.append(row.title, row.status);
          row.time = node("p", "muted"); row.count = node("span", "muted");
          row.root.append(heading, row.time, row.count); entries.set(session.session_ref, row);
        }
        row.item = session;
        const selected = session.session_ref === data.session?.session_ref;
        row.root.classList.toggle("is-active", selected); row.root.setAttribute("aria-current", String(selected));
        const update = (target, value) => { if (target.textContent !== value) target.textContent = value; };
        update(row.title, `#${session.sequence} · ${personaName(session.persona)}`);
        update(row.status, label(session.status)); update(row.time, date(session.created_at)); update(row.count, `${session.turn_count ?? "?"} 轮对话`);
        const expected = previous ? previous.nextElementSibling : target.firstElementChild;
        if (row.root !== expected) target.insertBefore(row.root, expected);
        previous = row.root;
      }
      if (!sessions.length) target.append(node("p", "empty", "\u6682\u65e0\u666e\u901a\u4f1a\u8bdd"));
      if (focused) [...target.querySelectorAll("[data-focus-key]")].find((item) => item.dataset.focusKey === focused)?.focus({ preventScroll: true });
      target.scrollTop = scroll;
    }
    return Object.freeze({ render });
  }
  function createReviewArchive(hooks) {
    const { node, button, disclosure, badge, date, request, loadReview, loadBundle, renderReview, showError } = hooks;
    let scopeRef = "";
    let target = null;
    let root = null;
    let listing = null;
    let controls = null;
    let controller = new AbortController();
    let version = 0;
    let busy = false;
    let loaded = false;
    let cursor = "";
    let next = null;
    let previous = [];
    let items = [];
    let error = "";
    const rows = new Map();

    function cancel() {
      ++version; controller.abort(); controller = new AbortController(); busy = false;
      for (const row of rows.values()) { row.controller?.abort(); row.pending = false; }
      renderControls();
    }
    async function expand(row) {
      if (row.pending || row.loaded) return;
      const generation = version;
      row.controller?.abort(); row.controller = new AbortController();
      const signal = AbortSignal.any([controller.signal, row.controller.signal]);
      row.pending = true;
      row.body.replaceChildren(node("p", "muted", "\u6b63\u5728\u8bfb\u53d6\u5386\u53f2\u8bb0\u5f55\u2026"));
      try {
        const review = await loadReview(scopeRef, row.item.review_ref, signal);
        if (generation !== version || signal.aborted || !row.root.open) return;
        row.review = review;
        row.body.replaceChildren(renderReview(review, null));
        if (review.native_turn?.turn_ref) {
          const bundle = await loadBundle(review.native_turn.turn_ref, signal);
          if (generation !== version || signal.aborted || !row.root.open) return;
          row.body.replaceChildren(renderReview(review, null, bundle));
        }
        row.loaded = true;
      } catch (error) {
        if (generation === version && error?.name !== "AbortError") row.body.append(node("p", "error", error.message), button("\u91cd\u8bd5", () => expand(row)));
      } finally { if (generation === version) row.pending = false; }
    }
    function renderControls() {
      if (!controls) return;
      const focus = controls.contains(document.activeElement) ? document.activeElement.dataset.focusKey : null;
      controls.replaceChildren();
      const before = button("\u4e0a\u4e00\u9875", () => load(previous.at(-1), "previous"));
      const after = button("\u4e0b\u4e00\u9875", () => load(next, "next"));
      const refresh = button("\u5237\u65b0\u5386\u53f2", () => load(cursor));
      before.dataset.focusKey = "archive:previous"; after.dataset.focusKey = "archive:next"; refresh.dataset.focusKey = "archive:refresh";
      before.disabled = busy || !previous.length; after.disabled = busy || !next; refresh.disabled = busy;
      controls.append(before, node("span", "muted", `\u7b2c ${previous.length + 1} \u9875`), after, refresh);
      if (error) controls.append(node("p", "error", error));
      if (focus) [...controls.querySelectorAll("[data-focus-key]")].find((item) => item.dataset.focusKey === focus)?.focus({ preventScroll: true });
    }
    function renderItems() {
      const wanted = new Set(items.map((item) => item.review_ref));
      for (const [ref, row] of rows) if (!wanted.has(ref)) { row.controller?.abort(); row.root.remove(); rows.delete(ref); }
      for (const placeholder of listing.querySelectorAll(".archive-state")) placeholder.remove();
      for (const item of items) {
        let row = rows.get(item.review_ref);
        if (!row) {
          const root = node("details", "review-history-item");
          root.dataset.recordKey = item.review_ref;
          const heading = node("summary");
          heading.dataset.focusKey = `archive:${item.review_ref}`;
          heading.append(node("strong", "", item.decision_summary || item.reason || "\u672a\u5f52\u5c5e\u5386\u53f2\u590d\u76d8"), badge(item.status), node("span", "muted", date(item.started_at)));
          const body = node("div", "review-history-detail");
          row = { item, root, body, pending: false, loaded: false };
          root.append(heading, body);
          root.addEventListener("toggle", () => {
            if (root.open) expand(row).catch(showError);
            else { row.controller?.abort(); row.pending = false; }
          });
          rows.set(item.review_ref, row);
        }
        else if (row.item.revision !== item.revision) {
          row.controller?.abort(); row.item = item; row.loaded = false; row.pending = false;
          const heading = row.root.querySelector("summary");
          heading.replaceChildren(node("strong", "", item.decision_summary || item.reason || "未归属历史复盘"), badge(item.status), node("span", "muted", date(item.started_at)));
          if (row.root.open) expand(row).catch(showError);
        }
        listing.append(row.root);
      }
      if (!items.length) listing.append(node("p", "archive-state", busy ? "\u6b63\u5728\u8bfb\u53d6\u2026" : "\u672c\u9875\u65e0\u672a\u5f52\u5c5e\u8bb0\u5f55"));
    }
    async function load(value = cursor, direction = "refresh") {
      if (!scopeRef || busy || document.hidden) return;
      const generation = version;
      const scope = scopeRef;
      busy = true; error = ""; renderControls();
      try {
        const query = new URLSearchParams({ limit: "30", ...(value ? { cursor: value } : {}) });
        const result = await request(`/scopes/${encodeURIComponent(scope)}/companion/reviews?${query}`, { signal: controller.signal });
        if (generation !== version || scope !== scopeRef) return;
        if (direction === "next") previous.push(cursor);
        else if (direction === "previous") previous.pop();
        cursor = value || "";
        next = result.next_cursor || null;
        items = (result.items || []).filter((item) => item.activity_association === "unassigned");
        loaded = true;
        renderItems();
      } catch (failure) { if (generation === version && failure?.name !== "AbortError") error = failure.message; }
      finally { if (generation === version) { busy = false; renderControls(); } }
    }
    function open(element, scope) {
      if (target !== element || scopeRef !== scope) {
        cancel(); target = element; scopeRef = scope; rows.clear();
        loaded = false; cursor = ""; next = null; previous = []; items = []; error = "";
        const panel = disclosure("\u672a\u5f52\u5c5e\u4f1a\u8bdd\u7684\u5386\u53f2\u590d\u76d8", "");
        root = panel.item;
        listing = node("div", "review-history-list"); controls = node("div", "actions review-history-controls");
        panel.content.append(listing, controls);
        root.addEventListener("toggle", () => { if (root.open && !loaded) load().catch(showError); });
        target.replaceChildren(root);
      }
      if (root.open && !loaded) load().catch(showError);
      for (const row of rows.values()) if (row.root.open) expand(row).catch(showError);
      renderControls();
    }
    return Object.freeze({ open, cancel });
  }
  global.SessionTree = Object.freeze({ create, createReviewArchive });
})(window);
