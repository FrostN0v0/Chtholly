"use strict";

(function defineSessionActivity(global) {
  const PAGE_SIZE = 40;
  const MAX_RECORDS = 240;
  const MAX_MOUNTED = 60;
  const MAX_DETAILS = 12;
  const MAX_OPEN = 12;
  const CONCURRENCY = 3;
  const KINDS = new Set(["message", "invocation"]);
  const SCORE_STATUS = {
    scored: "\u5df2\u8bc4\u5206", low_score: "\u4f4e\u4e8e\u9608\u503c", ineligible: "\u4e0d\u53c2\u4e0e\u8bc4\u5206",
    unavailable: "\u8bc4\u5206\u4e0d\u53ef\u7528", refused: "\u8bc4\u5206\u670d\u52a1\u62d2\u7b54",
  };

  function create(hooks) {
    const { node, button, disclosure, badge, date, request, fetchTurn, renderInvocation, showError } = hooks;
    let scope = null;
    let target = null;
    let list = null;
    let controls = null;
    let coverage = null;
    let scroller = null;
    let generation = 0;
    let controller = new AbortController();
    let pageJob = null;
    let nextCursor = null;
    let changeCursor = "";
    let loaded = false;
    let enabled = true;
    let latest = true;
    let notice = "";
    let pageError = "";
    let active = 0;
    let frame = 0;
    let anchor = null;
    let anchorScrollTop = 0;
    let selectedRef = "";
    let selectedKey = "";
    const externalPins = new Set();
    const queue = [];
    const records = new Map();
    const details = new Map();
    const instant = (value) => Date.parse(typeof value === "string" && !/(?:Z|[+-]\d\d:\d\d)$/i.test(value) ? `${value}Z` : value) || 0;
    const cancelled = () => new DOMException("读取已停止", "AbortError");
    const usable = () => enabled && !document.hidden && target?.isConnected && Boolean(target.getClientRects().length);
    const ordered = () => [...records.values()].sort((a, b) => instant(a.item.created_at) - instant(b.item.created_at) || a.item.key.localeCompare(b.item.key));

    function keyOf(element, root) {
      const parts = [];
      for (let current = element; current && current !== root; current = current.parentElement) {
        if (current.dataset.recordKey) parts.unshift(current.dataset.recordKey);
      }
      return [...parts, element.dataset.detailKey || element.querySelector("summary")?.textContent || element.tagName].join("|");
    }
    function captureAnchor() {
      if (!scroller || !list || !usable()) return;
      anchorScrollTop = scroller.scrollTop;
      const top = scroller.getBoundingClientRect().top;
      const row = ordered().find((record) => record.root.getBoundingClientRect().bottom > top + 2);
      if (!row) { anchor = null; return; }
      const candidates = [row.root, ...row.root.querySelectorAll("[data-record-key]")].filter((item) => item.getBoundingClientRect().bottom > top + 2);
      candidates.sort((a, b) => Math.abs(a.getBoundingClientRect().top - top) - Math.abs(b.getBoundingClientRect().top - top));
      const element = candidates[0] || row.root;
      anchor = { key: row.item.key, part: element === row.root ? null : keyOf(element, row.root), offset: element.getBoundingClientRect().top - top };
    }
    function refreshAnchor() {
      if (scroller && (!anchor || !records.has(anchor.key) || scroller.scrollTop !== anchorScrollTop)) captureAnchor();
    }
    function restoreAnchor(value = anchor) {
      const row = value && records.get(value.key)?.root;
      if (!scroller || !row?.isConnected || !usable()) return;
      const element = value.part ? [...row.querySelectorAll("[data-record-key]")].find((item) => keyOf(item, row) === value.part) : row;
      if (!element) return;
      const delta = element.getBoundingClientRect().top - scroller.getBoundingClientRect().top - value.offset;
      if (Math.abs(delta) > 0.5) scroller.scrollTop += delta;
      anchor = value;
      anchorScrollTop = scroller.scrollTop;
    }
    function snapshot(root) {
      const focus = root.contains(document.activeElement) ? document.activeElement : null;
      return {
        opened: new Set([...root.querySelectorAll("details[open]")].map((item) => keyOf(item, root))),
        focusKey: focus?.dataset.focusKey,
        summaryKey: focus?.tagName === "SUMMARY" ? keyOf(focus.parentElement, root) : null,
        scrolls: new Map([...root.querySelectorAll(".invocation-content, .content-code, .invocation-body")].map((item, index) => [`${keyOf(item, root)}|${index}`, [item.scrollTop, item.scrollLeft]])),
      };
    }
    function preserve(root, update) {
      refreshAnchor();
      const savedAnchor = anchor;
      const owner = records.get(root.closest(".activity-item")?.dataset.activityKey);
      const current = snapshot(root);
      const saved = owner?.restoreState;
      const opened = new Set([...current.opened, ...(saved?.opened || [])]);
      const focusKey = current.focusKey || saved?.focusKey;
      const summaryKey = current.summaryKey || saved?.summaryKey;
      const scrolls = new Map([...(saved?.scrolls || []), ...current.scrolls]);
      update();
      for (let depth = 0; depth < 10; ++depth) {
        let expanded = false;
        for (const item of root.querySelectorAll("details")) {
          const key = keyOf(item, root);
          if (opened.has(key) && !item.open) { item.open = true; item._sessionExpand?.(); expanded = true; }
          if (key === summaryKey) item.querySelector("summary")?.focus({ preventScroll: true });
        }
        if (!expanded) break;
      }
      if (focusKey) [...root.querySelectorAll("[data-focus-key]")].find((item) => item.dataset.focusKey === focusKey)?.focus({ preventScroll: true });
      for (const [index, item] of [...root.querySelectorAll(".invocation-content, .content-code, .invocation-body")].entries()) {
        const position = scrolls.get(`${keyOf(item, root)}|${index}`);
        if (position) { item.scrollTop = position[0]; item.scrollLeft = position[1]; }
      }
      restoreAnchor(savedAnchor);
    }
    function pinned(record) {
      return record.root.contains(document.activeElement) || Boolean(record.root.querySelector("details[open]"))
        || record.item.key === selectedKey;
    }
    function cachePinned(key) {
      const entry = details.get(key);
      if (entry?.pending && entry.consumers.size) return true;
      if (key === `turn:${selectedRef}` || externalPins.has(key)) return true;
      return [...records.values()].some((record) => record.detailKey === key && pinned(record));
    }
    function dropDetail(key) {
      const entry = details.get(key);
      if (!entry) return;
      entry.controller.abort(); details.delete(key);
      for (const record of records.values()) {
        if (record.detailKey === key && !pinned(record)) {
          record.message = null;
          record.detailRevision = null;
          if (record.mounted) renderBody(record);
        }
      }
    }
    function trimDetails() {
      for (const [key] of details) {
        if (details.size <= MAX_DETAILS) break;
        if (!cachePinned(key)) dropDetail(key);
      }
    }
    function pump() {
      while (active < CONCURRENCY && queue.length) {
        const job = queue.shift();
        if (job.version !== generation || job.signal.aborted || document.hidden) { job.reject(cancelled()); continue; }
        ++active;
        Promise.resolve().then(() => {
          const signal = AbortSignal.any([job.signal, controller.signal]);
          if (signal.aborted) throw cancelled();
          return job.run(signal);
        }).then(job.resolve, job.reject).finally(() => { --active; pump(); });
      }
    }
    function schedule(run, signal) {
      return new Promise((resolve, reject) => { queue.push({ run, signal, resolve, reject, version: generation }); pump(); });
    }
    function consume(entry, signal) {
      if (signal?.aborted) return Promise.reject(cancelled());
      const token = {};
      entry.consumers.add(token);
      return new Promise((resolve, reject) => {
        const release = () => { entry.consumers.delete(token); signal?.removeEventListener("abort", abort); };
        const abort = () => {
          release(); reject(cancelled());
          if (entry.pending && !entry.consumers.size) entry.controller.abort();
        };
        signal?.addEventListener("abort", abort, { once: true });
        entry.promise.then((value) => { release(); resolve(value); }, (error) => { release(); reject(error); });
      });
    }
    function detail(key, load, signal, fresh = false) {
      let entry = details.get(key);
      if (entry && !fresh) {
        details.delete(key); details.set(key, entry);
        return consume(entry, signal);
      }
      if (entry) dropDetail(key);
      entry = { key, pending: true, controller: new AbortController(), consumers: new Set(), promise: null };
      const version = generation;
      entry.promise = schedule(load, entry.controller.signal).then((value) => {
        if (version !== generation || entry.controller.signal.aborted) throw cancelled();
        entry.pending = false; entry.value = value; trimDetails(); return value;
      }).catch((error) => { if (details.get(key) === entry) details.delete(key); throw error; });
      details.set(key, entry);
      return consume(entry, signal);
    }
    function bundle(turnRef, signal, fresh = false) {
      if (!turnRef) return Promise.reject(new Error("原生轮次引用未记录"));
      return detail(`turn:${turnRef}`, (signal) => fetchTurn(turnRef, { signal }), signal, fresh);
    }
    async function review(scopeRef, reviewRef, signal, fresh = false) {
      return detail(`review:${scopeRef}:${reviewRef}`, async (signal) => {
        const result = await request(`/scopes/${encodeURIComponent(scopeRef)}/companion/reviews/${encodeURIComponent(reviewRef)}`, { signal });
        return result.item;
      }, signal, fresh);
    }
    function messageDetail(messageRef, signal, fresh = false) {
      const source = scope.scope_ref;
      return detail(`message:${source}:${messageRef}`, async (signal) => {
        const result = await request(`/scopes/${encodeURIComponent(source)}/messages/${encodeURIComponent(messageRef)}`, { signal });
        return result.item?.message || result.item;
      }, signal, fresh);
    }
    function cancel() {
      ++generation; controller.abort(); controller = new AbortController(); pageJob = null;
      for (const job of queue.splice(0)) job.reject(cancelled());
      for (const [key, entry] of details) if (entry.pending) { entry.controller.abort(); details.delete(key); }
      for (const record of records.values()) { record.controller?.abort(); record.pending = false; record.job = null; record.root.setAttribute("aria-busy", "false"); }
      if (frame) cancelAnimationFrame(frame);
      frame = 0; renderControls();
    }
    function setActive(value) {
      enabled = value;
      if (!value) cancel();
      else resume();
    }
    function renderControls() {
      if (!controls) return;
      const focused = controls.contains(document.activeElement) ? document.activeElement.dataset.focusKey : null;
      controls.replaceChildren();
      const older = button(pageJob ? "正在读取…" : "加载更早记录", () => loadPage("older"));
      older.dataset.focusKey = "activity:older";
      older.disabled = Boolean(pageJob) || (!nextCursor && loaded);
      const refresh = button(latest ? "同步更新" : "返回最新记录", () => latest ? refreshFeed() : loadPage("reset"));
      refresh.dataset.focusKey = "activity:refresh"; refresh.disabled = Boolean(pageJob);
      controls.append(older, refresh);
      if (pageError) controls.append(node("p", "error", pageError));
      if (notice) controls.append(node("p", "partial-notice", notice));
      if (coverage && !coverage.hidden) controls.append(coverage);
      if (focused) [...controls.querySelectorAll("[data-focus-key]")].find((item) => item.dataset.focusKey === focused)?.focus({ preventScroll: true });
    }
    function renderCoverage(value) {
      if (!coverage || !value) return;
      const version = JSON.stringify(value);
      if (coverage.dataset.version === version) return;
      const focused = coverage.contains(document.activeElement);
      coverage.dataset.version = version;
      coverage.replaceChildren();
      const summary = node("summary", "", "i");
      summary.title = "\u8bb0\u5f55\u8303\u56f4";
      summary.setAttribute("aria-label", summary.title);
      summary.dataset.focusKey = "activity:coverage";
      const detail = node("div", "activity-coverage-popover");
      for (const entry of Array.isArray(value) ? value : [value]) {
        if (!entry || typeof entry !== "object") continue;
        if (entry.collection_started_at) detail.append(node("p", "", `\u8bb0\u5f55\u8d77\u70b9\uff1a${date(entry.collection_started_at)}`));
        if (entry.archive_complete === false || entry.legacy_complete === false) detail.append(node("p", "muted", "\u90e8\u5206\u5386\u53f2\u672a\u8bb0\u5f55"));
        if (entry.status === "not_ready") detail.append(node("p", "muted", "\u5f52\u6863\u672a\u5c31\u7eea"));
        if (entry.gaps?.length) detail.append(node("p", "muted", `${entry.gaps.length} \u6bb5\u8bb0\u5f55\u7f3a\u5931`));
      }
      coverage.hidden = !detail.childNodes.length;
      coverage.append(summary, detail);
      if (!coverage.hidden) controls.append(coverage);
      if (focused) summary.focus({ preventScroll: true });
    }
    function scoreBadge(decision) {
      const known = typeof decision.score === "number" && Number.isFinite(decision.score);
      const item = node("span", `message-score${known && decision.admitted ? " is-admitted" : ""}`, known ? `${decision.score}\u5206` : "\u2014");
      item.dataset.decisionRef = decision.decision_ref || "";
      const numeric = (value) => typeof value === "number" && Number.isFinite(value) ? String(value) : "\u672a\u8bb0\u5f55";
      item.title = `${SCORE_STATUS[decision.status] || "\u8bc4\u5206\u672a\u8bb0\u5f55"}\n\u9608\u503c ${numeric(decision.threshold)} \u00b7 \u7f6e\u4fe1\u5ea6 ${numeric(decision.confidence)}\n${decision.batch_count ?? "?"} \u6761\u6d88\u606f\u7684\u5171\u540c\u8bc4\u5206`;
      if (decision.fallback) item.title += "\n\u4e3b\u6a21\u578b\u56de\u9000\u5224\u5b9a";
      item.setAttribute("aria-label", known ? `\u8bc4\u5206 ${decision.score}` : "\u8bc4\u5206\u672a\u8bb0\u5f55");
      return item;
    }
    function renderMessageContent(message, record) {
      const speaker = typeof message.speaker === "object" ? message.speaker?.name : message.speaker;
      const role = SessionContent.messageRole(message, message.direction === "outgoing" ? "assistant" : "participant");
      const row = node("div", `message-row journal-message ${SessionContent.messageClass(role)}`);
      const column = node("div", "message-column");
      const heading = node("header", "message-header");
      heading.append(node("strong", "message-speaker", speaker || "发言人未记录"), node("time", "message-time", date(record.item.created_at)));
      if (message.edited) heading.append(node("span", "badge", "已编辑"));
      if (message.deleted) heading.append(node("span", "badge badge-danger", "已删除"));
      for (const decision of message.decisions || []) heading.append(scoreBadge(decision));
      const bubble = node("div", "message-bubble");
      bubble.append(SessionContent.message({ ...message, content: message.content_available === false ? "" : message.content, speaker: null, truncated: message.content_truncated }, {
        renderImages(body, saved) { hooks.appendMessageImages?.(body, saved, scope.scope_ref, message.message_ref); },
      }));
      if (message.content_available === false) bubble.append(node("p", "muted message-content-unavailable", "\u6b63\u6587\u672a\u7559\u5b58"));
      if (message.reply_to_message_ref && !message.reply_to) {
        const reply = disclosure("查看被回复消息", "", "message-reply-preview journal-reply");
        reply.item.dataset.detailKey = `reply:${message.reply_to_message_ref}`;
        let pending = false;
        let replyController = null;
        reply.item.addEventListener("toggle", async () => {
          if (!reply.item.open) { replyController?.abort(); pending = false; return; }
          if (pending || reply.content.childNodes.length) return;
          const current = new AbortController(); replyController = current;
          const signal = AbortSignal.any([current.signal, record.controller.signal]);
          pending = true;
          try {
            const value = await messageDetail(message.reply_to_message_ref, signal);
            if (!signal.aborted && reply.item.isConnected && reply.item.open) reply.content.append(SessionContent.message({ ...value, speaker: typeof value.speaker === "object" ? value.speaker?.name : value.speaker }, {
              renderImages(body, saved) { hooks.appendMessageImages?.(body, saved, scope.scope_ref, value.message_ref || message.reply_to_message_ref); },
            }));
          } catch (error) { if (error?.name !== "AbortError") reply.content.append(node("p", "error", error.message)); }
          finally { if (replyController === current) pending = false; }
        });
        bubble.prepend(reply.item);
      }
      column.append(heading, bubble);
      row.append(SessionContent.avatar(speaker, role), column);
      return row;
    }
    function renderBody(record) {
      if (!record.mounted || !record.body) return;
      const item = record.item;
      preserve(record.body, () => {
        record.body.replaceChildren();
        if (item.kind === "message") {
          record.body.append(renderMessageContent(item.message || {}, record));
          if (item.message?.message_ref && (item.message.content_truncated || item.message.detail_available)) {
            const full = disclosure(item.message.content_truncated ? "\u5c55\u5f00" : "\u539f\u59cb\u8bb0\u5f55", "", "journal-full-message");
            full.item.dataset.detailKey = "full-message";
            if (record.message) full.content.append(renderMessageContent(record.message, record));
            else full.content.append(node("p", "muted", "\u8bfb\u53d6\u4e2d\u2026"));
            full.item.addEventListener("toggle", () => {
              if (full.item.open) ensure(record).catch(showError);
              else { record.controller?.abort(); record.pending = false; record.job = null; record.root.setAttribute("aria-busy", "false"); }
            });
            record.body.append(full.item);
          }
        } else if (record.fold?.item.open) record.body.append(renderInvocation(item.invocation || {}, item));
        if (record.error) record.body.append(node("p", "error", record.error), button("重试读取", () => ensure(record, true)));
      });
      if (record.message) record.restoreState = null;
    }
    async function ensure(record, fresh = false) {
      if (!usable() || !record.mounted) return;
      if (record.pending) return record.job;
      const item = record.item;
      if (item.kind !== "message" || !item.message?.message_ref) return;
      fresh ||= Boolean(record.needsFresh);
      if (!fresh && record.detailRevision === item.revision && record.message) return;
      record.pending = true; record.error = "";
      record.root.setAttribute("aria-busy", "true");
      record.controller?.abort(); record.controller = new AbortController();
      const signal = record.controller.signal;
      const version = generation;
      const revision = item.revision;
      record.job = (async () => {
        record.detailKey = `message:${scope.scope_ref}:${item.message.message_ref}`;
        const value = await messageDetail(item.message.message_ref, signal, fresh);
        if (version !== generation || signal.aborted || record.item.revision !== revision) return;
        record.message = value;
        if (version === generation && !signal.aborted && record.item.revision === revision) { record.detailRevision = revision; record.needsFresh = false; }
      })().catch((error) => { if (version === generation && error?.name !== "AbortError") record.error = error.message; })
        .finally(() => {
          if (version !== generation || record.controller.signal !== signal) return;
          record.pending = false; record.job = null;
          record.root.setAttribute("aria-busy", "false");
          if (record.mounted) renderBody(record);
        });
      return record.job;
    }
    function mount(record) {
      if (record.mounted) return;
      record.mounted = true; record.dirty = false;
      record.root.classList.remove("activity-placeholder"); record.root.style.minHeight = "";
      record.controller = new AbortController();
      const item = record.item;
      if (item.kind === "message") {
        record.body = node("div", "activity-message-body"); record.root.append(record.body);
      } else {
        const invocation = item.invocation || {};
        const fold = disclosure(invocation.name || (invocation.type === "model" ? "\u6a21\u578b\u672a\u8bb0\u5f55" : "\u5de5\u5177\u672a\u8bb0\u5f55"), "", `record-card activity-disclosure ${invocation.type === "model" ? "model-record" : "tool-record"}`);
        fold.item.dataset.detailKey = "invocation";
        fold.summary.dataset.focusKey = `${item.key}:expand`;
        if (hooks.traceIcon) fold.summary.prepend(hooks.traceIcon(invocation.type));
        fold.summary.append(badge(invocation.status), node("span", "activity-record-duration", hooks.duration?.(invocation.duration_ms) || ""), node("time", "activity-record-time", date(item.created_at)));
        record.fold = fold; record.body = fold.content; record.root.append(fold.item);
        fold.item._sessionExpand = () => { if (fold.item.open) renderBody(record); };
        fold.item.addEventListener("toggle", () => {
          if (fold.item.open) fold.item._sessionExpand();
          else { record.body.replaceChildren(); trimDetails(); }
          refreshAnchor(); scheduleWindow();
        });
      }
      record.root.addEventListener("toggle", record.onToggle, true);
      renderBody(record); sizes.observe(record.root);
    }
    function unmount(record) {
      if (!record.mounted || pinned(record)) return;
      sizes.unobserve(record.root);
      record.height = Math.max(40, record.root.getBoundingClientRect().height);
      record.controller?.abort(); record.pending = false; record.job = null;
      record.root.setAttribute("aria-busy", "false");
      record.root.removeEventListener("toggle", record.onToggle, true);
      record.root.replaceChildren(); record.root.classList.add("activity-placeholder");
      record.root.style.minHeight = `${record.height}px`;
      record.mounted = false; record.body = null; record.fold = null;
      record.message = null; record.detailRevision = null;
    }
    function makeRecord(item) {
      const root = node("article", `activity-item activity-${item.kind} activity-placeholder`);
      root.dataset.recordKey = item.key; root.dataset.activityKey = item.key; root.style.minHeight = item.kind === "message" ? "150px" : "58px";
      root.tabIndex = -1;
      const record = { item, root, body: null, fold: null, mounted: false, height: item.kind === "message" ? 150 : 58, message: null, pending: false, error: "", job: null, detailRevision: null, detailKey: "", controller: null, onToggle: null };
      record.onToggle = (event) => {
        if (event.target.open && [...records.values()].filter((entry) => entry !== record && pinned(entry)).length >= MAX_OPEN) {
          event.target.open = false; notice = "已固定 12 条展开/选中记录；请先折叠一条再展开其他记录。"; renderControls(); return;
        }
        if (event.target.open && event.target.classList.contains("journal-full-message")) ensure(record).catch(showError);
        if (!event.target.open) record.restoreState = null;
        refreshAnchor(); scheduleWindow();
      };
      return record;
    }
    function windowRows() {
      frame = 0;
      if (!usable() || !scroller || !list) return;
      // Keep the read anchor across placeholder resizes; only actual scrolling selects another row.
      refreshAnchor();
      const viewport = scroller.getBoundingClientRect();
      const rows = ordered();
      const near = rows.filter((record) => {
        const rect = record.root.getBoundingClientRect();
        return rect.bottom > viewport.top - 700 && rect.top < viewport.bottom + 700;
      });
      const center = (viewport.top + viewport.bottom) / 2;
      near.sort((a, b) => Math.abs(a.root.getBoundingClientRect().top - center) - Math.abs(b.root.getBoundingClientRect().top - center));
      const fixed = new Set(rows.filter(pinned).map((record) => record.item.key));
      const visible = new Set(near.filter((record) => !fixed.has(record.item.key)).slice(0, Math.max(0, MAX_MOUNTED - fixed.size)).map((record) => record.item.key));
      const saved = anchor;
      for (const record of rows) {
        if (record.dirty && enabled && (visible.has(record.item.key) || pinned(record))) {
          preserve(record.root, () => {
            record.controller?.abort(); sizes.unobserve(record.root); record.root.removeEventListener("toggle", record.onToggle, true);
            record.root.replaceChildren(); record.mounted = false; record.dirty = false;
            record.message = null; record.detailRevision = null; record.pending = false;
            mount(record);
          });
          if (record.root.querySelector("details[open]")) ensure(record, true).catch(showError);
        }
        if (visible.has(record.item.key) || pinned(record)) mount(record);
        else unmount(record);
      }
      restoreAnchor(saved); trimDetails();
    }
    function scheduleWindow() { if (!frame && usable()) frame = requestAnimationFrame(windowRows); }
    const sizes = new ResizeObserver((entries) => {
      for (const entry of entries) {
        const record = records.get(entry.target.dataset.activityKey);
        if (record?.mounted) record.height = Math.max(40, entry.target.getBoundingClientRect().height);
      }
      restoreAnchor(); scheduleWindow();
    });
    function onScroll() { refreshAnchor(); scheduleWindow(); }
    function trimRecords(mode) {
      const rows = ordered();
      const previousSize = records.size;
      if (mode === "older") rows.reverse();
      for (const record of rows) {
        if (records.size <= MAX_RECORDS) break;
        const rect = record.root.getBoundingClientRect();
        const viewport = scroller.getBoundingClientRect();
        if (pinned(record) || (rect.bottom > viewport.top && rect.top < viewport.bottom)) continue;
        record.controller?.abort(); sizes.unobserve(record.root); record.root.remove(); records.delete(record.item.key);
        if (mode === "older") latest = false;
      }
      for (const record of rows) {
        if (records.size <= MAX_RECORDS) break;
        if (!records.has(record.item.key) || pinned(record) || record.item.key === anchor?.key) continue;
        record.controller?.abort(); sizes.unobserve(record.root); record.root.remove(); records.delete(record.item.key);
        if (mode === "older") latest = false;
      }
      if (mode === "changes" && records.size < previousSize) { latest = false; nextCursor = null; }
      if (records.size >= MAX_RECORDS) notice = "为保持性能，仅保留附近 240 条摘要；展开与选中记录固定保留。可返回最新记录。";
    }
    function merge(result, mode) {
      preserve(list, () => {
        for (const key of result.removed_keys || []) {
          const record = records.get(key);
          if (!record) continue;
          record.controller?.abort(); sizes.unobserve(record.root); record.root.remove(); records.delete(key);
        }
        const oldest = ordered()[0]?.item;
        for (const item of result.items || []) {
          if (!item || typeof item.key !== "string" || !KINDS.has(item.kind)) continue;
          let record = records.get(item.key);
          if (!record) {
            if (mode === "changes" && (!latest || (nextCursor && oldest && instant(item.created_at) < instant(oldest.created_at)))) {
              if (!latest) notice = "有新记录。返回最新记录可查看；当前历史阅读位置未变。";
              continue;
            }
            record = makeRecord(item); records.set(item.key, record);
          } else if (record.item.revision !== item.revision) {
            record.restoreState = snapshot(record.root);
            record.item = item; record.needsFresh = true;
            record.controller?.abort(); record.pending = false; record.job = null;
            record.root.setAttribute("aria-busy", "false");
            if (record.mounted && enabled) {
              preserve(record.root, () => {
                sizes.unobserve(record.root); record.root.removeEventListener("toggle", record.onToggle, true);
                record.root.replaceChildren(); record.mounted = false; record.message = null; record.detailRevision = null;
                mount(record);
              });
              if (record.root.querySelector(".journal-full-message[open]")) ensure(record, true).catch(showError);
            } else record.dirty = true;
          }
        }
        let previous = null;
        for (const record of ordered()) {
          const expected = previous ? previous.root.nextElementSibling : list.firstElementChild;
          if (record.root !== expected) list.insertBefore(record.root, expected);
          previous = record;
        }
        trimRecords(mode);
        for (const placeholder of list.querySelectorAll(":scope > .empty")) placeholder.remove();
        if (!records.size) list.append(node("p", "empty", "本页暂无活动记录"));
      });
      renderCoverage(result.coverage); loaded = true;
      scheduleWindow();
    }
    async function loadPage(mode = "initial") {
      if (!scope || document.hidden || !target?.isConnected) return;
      if (pageJob) return pageJob;
      if (mode === "older" && !nextCursor && loaded) return;
      const version = generation;
      const source = scope.scope_ref;
      const cursor = mode === "older" ? nextCursor : null;
      pageError = "";
      pageJob = (async () => {
        try {
          const query = new URLSearchParams({ limit: String(PAGE_SIZE), ...(cursor ? { cursor } : {}), ...(mode === "changes" && changeCursor ? { after: changeCursor } : {}) });
          const result = await schedule((signal) => request(`/scopes/${encodeURIComponent(source)}/activity?${query}`, { signal }), controller.signal);
          if (version !== generation || source !== scope?.scope_ref) return;
          if (result.reset_required) {
            notice = "同步游标已过期；请重新载入最新记录以补齐变更。";
            latest = false; changeCursor = ""; return;
          }
          if (mode === "reset") {
            for (const record of records.values()) { record.controller?.abort(); sizes.unobserve(record.root); }
            records.clear(); list.replaceChildren(); latest = true; notice = ""; loaded = false;
          }
          const next = result.next_cursor || null;
          if (mode !== "changes" && next && next === cursor) throw new Error("活动分页游标未前进，已停止读取。");
          if (mode !== "changes" || result.items?.length || result.removed_keys?.length) merge(result, mode);
          if (mode !== "changes") nextCursor = next;
          if (mode !== "older" && result.change_cursor) changeCursor = result.change_cursor;
          if ((mode === "initial" || mode === "reset") && scroller) {
            scroller.scrollTop = Math.max(0, scroller.scrollHeight - scroller.clientHeight);
            captureAnchor();
          }
          return Boolean(result.has_more_changes);
        } catch (error) { if (version === generation && error?.name !== "AbortError") pageError = error.message; }
        finally { if (version === generation) { pageJob = null; renderControls(); } }
      })();
      renderControls(); return pageJob;
    }
    async function refreshFeed() {
      if (document.hidden || !target?.isConnected) return;
      if (!loaded || !changeCursor) { if (!loaded) await loadPage(); return; }
      let more = true;
      for (let page = 0; more && page < 4 && !document.hidden && target?.isConnected; ++page) more = await loadPage("changes");
      if (more) { notice = "仍有增量变更待同步；下一次同步将从持久游标继续。"; renderControls(); }
    }
    async function open(element, selected) {
      cancel(); scroller?.removeEventListener("scroll", onScroll);
      for (const record of records.values()) sizes.unobserve(record.root);
      records.clear(); details.clear(); externalPins.clear(); selectedRef = ""; selectedKey = "";
      scope = selected; target = element; enabled = true; anchor = null;
      nextCursor = null; changeCursor = ""; loaded = false; latest = true; notice = ""; pageError = "";
      controls = node("div", "actions activity-controls"); coverage = node("details", "activity-coverage"); coverage.hidden = true;
      list = node("div", "activity-feed"); list.dataset.windowLimit = String(MAX_RECORDS);
      target.replaceChildren(controls, list);
      scroller = target.closest(".inspector"); scroller?.addEventListener("scroll", onScroll, { passive: true });
      if (!scope) { list.append(node("p", "empty", "\u8bf7\u9009\u62e9\u9891\u9053")); return; }
      await loadPage(); captureAnchor(); windowRows();
    }
    async function reveal(turnRef) {
      const record = [...records.values()].find((entry) => entry.item.invocation?.turn_ref === turnRef || entry.item.message?.turn_refs?.includes(turnRef));
      if (!record) return false;
      selectedKey = record.item.key; select(turnRef); windowRows(); mount(record);
      if (record.fold) record.fold.item.open = true;
      record.root.scrollIntoView({ block: "center" });
      (record.fold?.summary || record.root).focus({ preventScroll: true });
      captureAnchor(); return true;
    }
    function select(turnRef) { selectedRef = turnRef || ""; if (!turnRef) selectedKey = ""; trimDetails(); scheduleWindow(); }
    function pin(turnRef, value) { if (value) externalPins.add(`turn:${turnRef}`); else externalPins.delete(`turn:${turnRef}`); trimDetails(); }
    function resume() {
      enabled = true; scheduleWindow();
      if (!loaded) refreshFeed().catch(showError);
      for (const record of records.values()) if (record.mounted && record.root.querySelector("details[open]")) ensure(record).catch(showError);
    }
    return Object.freeze({ open, cancel, resume, setActive, select, pin, refresh: refreshFeed, reveal, bundle, review });
  }
  global.SessionActivity = Object.freeze({ create });
})(window);
