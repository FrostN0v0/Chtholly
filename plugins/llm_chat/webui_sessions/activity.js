"use strict";

(function defineSessionActivity(global) {
  const PAGE_SIZE = 40;
  const MAX_RECORDS = 240;
  const MAX_MOUNTED = 60;
  const MAX_DETAILS = 24;
  const MAX_NATIVE = 10;
  const MAX_OPEN = 12;
  const CONCURRENCY = 3;
  const KINDS = new Set(["message", "turn", "review", "reminder", "reminder_occurrence", "question"]);
  const SCORE_STATUS = {
    scored: "\u5df2\u8bc4\u5206", low_score: "\u4f4e\u4e8e\u9608\u503c", ineligible: "\u4e0d\u53c2\u4e0e\u8bc4\u5206",
    unavailable: "\u8bc4\u5206\u4e0d\u53ef\u7528", refused: "\u8bc4\u5206\u670d\u52a1\u62d2\u7b54",
  };
  const CALL_KINDS = new Set(["model", "tool", "model_attempt", "model_response"]);
  const CALL_STATUSES = new Set(["requested", "running", "pending", "succeeded", "failed", "cancelled", "rejected", "partial", "recorded", "not_recorded", "unknown"]);
  const READING_TOOL_DETAILS = new Set(["web_search", "generate_image", "edit_image"]);
  let nextFullTextId = 0;

  function create(hooks) {
    const { node, button, disclosure, badge, date, duration, traceIcon, request, fetchTurn, renderCall, renderNative, renderReview, showError } = hooks;
    let session = null;
    let conversation = true;
    let target = null;
    let list = null;
    let controls = null;
    let coverage = null;
    let scroller = null;
    let generation = 0;
    let controller = new AbortController();
    let pageJob = null;
    let refreshJob = null;
    let nextCursor = null;
    let changeCursor = "";
    let loaded = false;
    let enabled = true;
    let latest = true;
    let notice = "";
    const unreadItems = new Map();
    let unreadNotice = null;
    let unreadButton = null;
    let followBottom = true;
    let pageError = "";
    let active = 0;
    let frame = 0;
    let anchor = null;
    let anchorScrollTop = 0;
    let selectedRef = "";
    const externalPins = new Set();
    const queue = [];
    const records = new Map();
    const passiveTargets = new Map();
    let visibility = null;
    const details = new Map();
    const instant = (value) => Date.parse(typeof value === "string" && !/(?:Z|[+-]\d\d:\d\d)$/i.test(value) ? `${value}Z` : value) || 0;
    const cancelled = () => new DOMException("读取已停止", "AbortError");
    const usable = () => enabled && !document.hidden && target?.isConnected && Boolean(target.getClientRects().length);
    const autoRead = (record) => !conversation && record.item.kind === "turn";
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
    function atBottom() {
      return scroller && scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight <= 2;
    }
    function refreshAnchor() {
      if (!scroller || !usable()) return;
      const position = scroller.scrollTop;
      if (Math.abs(position - anchorScrollTop) > 0.5) {
        const clamped = anchorScrollTop > Math.max(0, scroller.scrollHeight - scroller.clientHeight) + 0.5;
        if (position < anchorScrollTop && !clamped) followBottom = false;
        else if (position > anchorScrollTop && atBottom()) followBottom = true;
        captureAnchor();
      } else if (!anchor || !records.has(anchor.key)) captureAnchor();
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
    function settleAnchor(value = anchor) {
      const moved = scroller && Math.abs(scroller.scrollTop - anchorScrollTop) > 0.5;
      refreshAnchor();
      if (moved) value = anchor;
      if (followBottom && latest && scroller && usable() && !list?.contains(document.activeElement)) {
        scroller.scrollTop = Math.max(0, scroller.scrollHeight - scroller.clientHeight);
        captureAnchor();
      } else restoreAnchor(value);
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
      settleAnchor(savedAnchor);
    }
    function pinned(record) {
      return record.root.contains(document.activeElement);
    }
    function cachePinned(key) {
      const entry = details.get(key);
      if (entry?.pending && entry.consumers.size) return true;
      if (key === `turn:${selectedRef}` || externalPins.has(key)) return true;
      return [...records.values()].some((record) => record.mounted && (
        (record.fullMessageKey === key && record.root.querySelector(".journal-full-message[open]"))
        || (record.detailKey === key && (pinned(record) || record.item.kind === "turn" || record.root.querySelector("details[open]")))
      ));
    }
    function dropDetail(key) {
      const entry = details.get(key);
      if (!entry) return;
      entry.controller.abort(); details.delete(key);
      for (const record of records.values()) {
        if (record.detailKey === key && !pinned(record)) {
          record.bundle = null; record.review = null;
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
        job.signal.removeEventListener("abort", job.abort);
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
      return new Promise((resolve, reject) => {
        if (signal.aborted) { reject(cancelled()); return; }
        const job = { run, signal, resolve, reject, version: generation, abort() {
          const index = queue.indexOf(job);
          if (index !== -1) { queue.splice(index, 1); reject(cancelled()); }
        } };
        signal.addEventListener("abort", job.abort, { once: true });
        queue.push(job); pump();
      });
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
      if (entry?.controller.signal.aborted) { details.delete(key); entry = null; }
      if (entry && !fresh) {
        details.delete(key); details.set(key, entry);
        return consume(entry, signal);
      }
      if (entry) { entry.controller.abort(); details.delete(key); }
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
    function callDetail(turnRef, step, key, signal) {
      return detail(key, async (signal) => {
        const query = new URLSearchParams({ view: "call", event_ref: step.event_ref });
        const { item } = await request(`/turns/${encodeURIComponent(turnRef)}/bundle?${query}`, { signal });
        if (item?.kind !== step.kind || !item.call || typeof item.call !== "object") throw new Error("调用详情与选中记录不符。");
        // Selected details also use the timeline's input rows instead of repeating captured inputs.
        const { input_display, ...call } = item.call;
        return call;
      }, signal);
    }
    async function review(scopeRef, reviewRef, signal, fresh = false) {
      return detail(`review:${scopeRef}:${reviewRef}`, async (signal) => {
        const result = await request(`/scopes/${encodeURIComponent(scopeRef)}/companion/reviews/${encodeURIComponent(reviewRef)}`, { signal });
        return result.item;
      }, signal, fresh);
    }
    async function readMessage(source, messageRef, reading, signal) {
      const query = reading ? "?view=conversation" : "";
      const result = await request(`/sessions/${encodeURIComponent(source)}/messages/${encodeURIComponent(messageRef)}${query}`, { signal });
      return result.item?.message || result.item;
    }
    function messageDetail(messageRef, signal) {
      const source = session.session_ref;
      const reading = conversation;
      return detail(`message:${JSON.stringify([source, messageRef, reading])}`, (signal) => readMessage(source, messageRef, reading, signal), signal);
    }
    function observePassive() {
      if (!conversation || !usable() || !passiveTargets.size) return;
      if (!visibility) {
        const observer = new IntersectionObserver((entries) => {
          if (visibility !== observer) return;
          for (const { target: element, isIntersecting } of entries) {
            const task = passiveTargets.get(element);
            if (!task) continue;
            task.visible = isIntersecting && usable() && Boolean(element.getClientRects().length);
            if (task.visible) task.start();
            else task.stop();
          }
        }, { root: scroller });
        visibility = observer;
        for (const [element, task] of passiveTargets) if (!task.finished && element.isConnected) observer.observe(element);
      }
    }
    function passive(record, element, status, { load, show, loading, failure, focus = element, quoteRef }) {
      const task = { element, quoteRef, visible: false, finished: false, failed: false, controller: null };
      const eligible = () => task.visible && usable() && element.isConnected && !record.root.hidden;
      task.stop = () => {
        if (!task.controller) return;
        task.controller.abort(); task.controller = null;
        status.removeAttribute("aria-busy"); status.replaceChildren();
      };
      task.start = async () => {
        if (!eligible() || task.controller || task.finished || task.failed) return;
        const consumer = new AbortController(); task.controller = consumer;
        const { signal } = consumer;
        status.setAttribute("aria-busy", "true");
        const note = node("span", "muted", loading);
        note.setAttribute("role", "status");
        preserve(record.body, () => status.replaceChildren(note));
        try {
          const value = await load(signal);
          if (signal.aborted || !eligible()) return;
          preserve(record.body, () => { status.replaceChildren(); show(value); });
          task.finished = true;
          visibility?.unobserve(element);
        } catch (error) {
          if (signal.aborted || !eligible() || error?.name === "AbortError") return;
          task.failed = true;
          const message = node("p", "error", error.message || failure);
          message.setAttribute("role", "alert");
          const retry = button("重试读取", () => {
            if (!eligible()) return;
            focus.focus({ preventScroll: true });
            task.failed = false;
            return task.start();
          }, "quiet-button");
          preserve(record.body, () => status.replaceChildren(message, retry));
        } finally {
          if (task.controller === consumer) { task.controller = null; status.removeAttribute("aria-busy"); }
        }
      };
      record.passive.push(task);
      passiveTargets.set(element, task);
      return task;
    }
    function forgetPassive(record) {
      for (const task of record.passive) {
        visibility?.unobserve(task.element); task.stop(); passiveTargets.delete(task.element);
      }
      record.passive.length = 0;
    }
    function invalidateQuote(ref) {
      const prefix = `quote:${JSON.stringify(ref)}:`;
      for (const key of details.keys()) if (key.startsWith(prefix)) dropDetail(key);
      for (const task of passiveTargets.values()) if (task.quoteRef === ref) task.invalidate();
    }
    function cancel() {
      visibility?.disconnect(); visibility = null;
      for (const task of passiveTargets.values()) { task.visible = false; task.stop(); }
      ++generation; controller.abort(); controller = new AbortController(); pageJob = null;
      refreshJob = null;
      for (const job of queue.splice(0)) { job.signal.removeEventListener("abort", job.abort); job.reject(cancelled()); }
      for (const [key, entry] of details) if (entry.pending) { entry.controller.abort(); details.delete(key); }
      for (const record of records.values()) {
        record.controller?.abort(); record.controller = record.mounted ? new AbortController() : null;
        record.pending = false; record.job = null; record.root.setAttribute("aria-busy", "false");
      }
      if (frame) cancelAnimationFrame(frame);
      frame = 0; renderControls();
    }
    function setActive(value) {
      enabled = value;
      if (!value) cancel();
      else resume();
    }
    function destination(item) {
      const value = item.destination || item.reminder?.destination;
      if (!value || value.is_source_scope !== false) return "";
      return value.type === "dm" ? `发往私聊 ${value.platform_user_id || ""}，非本频道送达` : `发往其他频道 ${value.channel_id || ""}，非本频道送达`;
    }
    function metadata(item) {
      if (item.kind === "message") return item.message?.speaker?.name || "发言人未记录";
      if (item.kind === "question") return `等待用户确认 · ${item.question?.text || "问题未记录"}`;
      if (item.kind === "review") return "复盘";
      if (item.kind === "reminder") return `提醒计划 · ${item.reminder?.goal || ""}`;
      if (item.kind === "reminder_occurrence") return `提醒执行 #${item.occurrence?.sequence ?? "?"}`;
      if (item.relation === "reminder") return `提醒执行 · ${item.reminder?.goal || ""}`;
      if (item.relation === "contact") return "主动联系";
      return `模型轮次 #${item.turn?.sequence ?? "?"}`;
    }
    function firstUnread() {
      let first = null;
      for (const item of unreadItems.values()) {
        if (!first || instant(item.created_at) < instant(first.created_at)
          || (instant(item.created_at) === instant(first.created_at) && item.key.localeCompare(first.key) < 0)) first = item;
      }
      return first;
    }
    function rememberUnread(item) {
      unreadItems.set(item.key, item);
      if (unreadItems.size > MAX_RECORDS) {
        const first = firstUnread()?.key;
        const disposable = [...unreadItems.keys()].find((key) => key !== first);
        unreadItems.delete(disposable);
      }
    }
    function renderUnread() {
      if (unreadNotice) unreadNotice.hidden = !enabled || !unreadItems.size;
    }
    async function jumpToUnread() {
      const first = firstUnread();
      if (!first || !scroller) return;
      const version = generation;
      followBottom = false;
      if (!records.has(first.key)) {
        await loadPage("reset");
        if (version !== generation || !usable()) return;
        followBottom = false;
        if (!records.has(first.key)) {
          merge({ items: [first] }, "unread");
          notice = "已定位首条未读；与最新记录之间的内容可继续加载。";
        }
      }
      const record = records.get(first.key);
      if (!record || record.root.hidden) return;
      mount(record);
      scroller.scrollTop += record.root.getBoundingClientRect().top - scroller.getBoundingClientRect().top - 12;
      followBottom = false;
      captureAnchor();
      unreadItems.clear();
      record.root.tabIndex = -1;
      record.root.focus({ preventScroll: true });
      renderControls(); scheduleWindow();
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
      renderUnread();
      controls.prepend(older, refresh);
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
    function renderReminder(item) {
      const body = node("div", "activity-reminder-state");
      const reminder = item.reminder || {};
      body.append(node("p", "", reminder.goal || "提醒目标未记录"), node("p", "activity-reminder-meta", `${date(reminder.due_at)} · ${reminder.delivery === "dm" ? "私聊" : reminder.delivery === "channel" ? "频道" : "目的地未记录"}`));
      if (destination(item)) body.append(node("p", "partial-notice", destination(item)));
      if (reminder.paused_reason) body.append(node("p", "partial-notice", reminder.paused_reason));
      if (reminder.source_turn_ref) body.append(button("查看创建轮次", () => hooks.evidence({ turn_ref: reminder.source_turn_ref, session_ref: item.session_ref })));
      return body;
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
    function renderFullMessage(record, message, textBody, setText) {
      const fold = disclosure("展开全文", "", "journal-full-message");
      const { item, summary, content } = fold;
      const title = summary.querySelector(".disclosure-title");
      item.dataset.detailKey = "full-message";
      textBody.id = `journal-full-text-${++nextFullTextId}`;
      summary.setAttribute("aria-controls", textBody.id);
      textBody.parentElement.insertBefore(item, textBody);

      const source = session.session_ref;
      const reading = conversation;
      const key = `full-message:${JSON.stringify([source, message.message_ref, reading, record.item.revision])}`;
      record.fullMessageKey = key;
      let pending = null;
      let shown = false;

      function stop() {
        if (!pending) return;
        pending.abort(); pending = null;
        textBody.removeAttribute("aria-busy");
        content.replaceChildren();
      }
      item._sessionExpand = async () => {
        if (!item.open || pending || shown || content.childNodes.length || !usable() || !item.isConnected) return;
        followBottom = false;
        title.textContent = "收起";
        const owner = record.controller.signal;
        const consumer = new AbortController();
        pending = consumer;
        const signal = AbortSignal.any([owner, consumer.signal]);
        const onOwnerAbort = () => stop();
        owner.addEventListener("abort", onOwnerAbort, { once: true });
        if (details.get(key)?.value === undefined) {
          refreshAnchor();
          const loading = node("p", "muted", "正在读取全文…");
          loading.setAttribute("role", "status");
          textBody.setAttribute("aria-busy", "true");
          content.append(loading);
          settleAnchor();
        }
        try {
          const text = await detail(key, async (signal) => {
            const value = await readMessage(source, message.message_ref, reading, signal);
            if (value?.message_ref !== message.message_ref || value.source_revision !== message.source_revision
                || value.content_available !== true || value.deleted || value.content_truncated !== false || typeof value.content !== "string") {
              throw new Error("消息已更新或正文不可用，请同步后重试。");
            }
            // Retain the current text only; the audit response also contains historical versions.
            return value.content;
          }, signal);
          if (signal.aborted || !item.open || !item.isConnected) return;
          preserve(item.parentElement, () => {
            setText(text); shown = true;
            content.replaceChildren();
          });
        } catch (error) {
          if (signal.aborted || !item.open || !item.isConnected || error?.name === "AbortError") return;
          const failure = node("p", "error", error.message || "读取全文失败。");
          failure.setAttribute("role", "alert");
          const retry = button("重试读取", () => {
            summary.focus({ preventScroll: true });
            content.replaceChildren();
            return item._sessionExpand();
          }, "quiet-button");
          preserve(item.parentElement, () => content.replaceChildren(failure, retry));
        } finally {
          owner.removeEventListener("abort", onOwnerAbort);
          if (pending === consumer) {
            pending = null; textBody.removeAttribute("aria-busy");
          }
        }
      };
      item.addEventListener("toggle", () => {
        if (item.open) item._sessionExpand();
        else {
          stop();
          if (!item.isConnected) return;
          preserve(item.parentElement, () => {
            if (shown) { setText(message.content); shown = false; }
            title.textContent = "展开全文";
            content.replaceChildren();
          });
          trimDetails();
        }
      });
    }
    function renderReadingQuote(record, parentMessage, rendered, row) {
      const ref = parentMessage.reply_to_message_ref;
      const source = session.session_ref;
      const quote = node("blockquote", "message-reply-preview message-inline-quote journal-reply");
      quote.dataset.recordKey = `reply:${ref}`;
      const label = node("header", "message-reply-speaker", "被回复消息");
      const status = node("div", "activity-hydration-status");
      quote.append(label, status);
      rendered.prepend(quote);
      const task = passive(record, quote, status, {
        quoteRef: ref, focus: row, loading: "正在读取引用…", failure: "无法读取引用。",
        load(signal) {
          const current = records.get(`message:${ref}`)?.item;
          const expected = current?.message?.source_revision;
          const key = `quote:${JSON.stringify(ref)}:${JSON.stringify([source, current?.revision, expected])}`;
          return detail(key, async (signal) => {
            const value = await readMessage(source, ref, true, signal);
            if (value?.message_ref !== ref || (expected !== undefined && expected !== value.source_revision)) {
              throw new Error("引用已更新或不可用，请同步后重试。");
            }
            // Only the current target and its captured forwards; never follow its reply reference.
            const { speaker, content, content_available, deleted, content_truncated, source_revision, images, image_count, forwarded_messages } = value;
            return { speaker, content, content_available, deleted, content_truncated, message_ref: ref, source_revision, images, image_count, forwarded_messages };
          }, signal);
        },
        show(value) {
          SessionContent.quote(value, { inlineReading: true, renderImages(body, saved) {
            return hooks.appendMessageImages?.(body, saved, record.item.scope_ref || session.scope_ref, saved.message_ref);
          } }, 0, false, quote);
        },
      });
      task.invalidate = () => {
        task.stop(); task.visible = false; task.finished = false; task.failed = false;
        preserve(record.body, () => { status.replaceChildren(); quote.replaceChildren(label, status); });
        visibility?.unobserve(quote);
        if (quote.isConnected) visibility?.observe(quote);
      };
    }
    function renderReadingText(record, message, row, rendered, setText) {
      const source = session.session_ref;
      const key = `full-message:${JSON.stringify([source, message.message_ref, true, record.item.revision])}`;
      record.fullMessageKey = key;
      const status = node("div", "activity-hydration-status journal-text-status");
      rendered.append(status);
      passive(record, row, status, {
        loading: "正在读取全文…", failure: "读取全文失败。",
        load(signal) {
          return detail(key, async (signal) => {
            const value = await readMessage(source, message.message_ref, true, signal);
            if (value?.message_ref !== message.message_ref || value.source_revision !== message.source_revision
                || value.content_available !== true || value.deleted || value.content_truncated !== false || typeof value.content !== "string") {
              throw new Error("消息已更新或正文不可用，请同步后重试。");
            }
            return value.content;
          }, signal);
        },
        show(text) {
          setText(text);
          if (message.direction === "outgoing") { record.fullText = text; syncCallDeliveries(); }
        },
      });
    }
    function renderMessageContent(message, record, { legacy = false } = {}) {
      const speaker = typeof message.speaker === "object" ? message.speaker?.name : message.speaker;
      const role = SessionContent.messageRole(message, message.direction === "outgoing" ? "assistant" : "participant");
      const row = node("div", `message-row journal-message ${SessionContent.messageClass(role)}`);
      const column = node("div", "message-column");
      const heading = node("header", "message-header");
      if (speaker) heading.append(node("strong", "message-speaker", speaker));
      const timestamp = message.created_at || record.item.created_at;
      if (timestamp) heading.append(node("time", "message-time", date(timestamp)));
      if (message.edited) heading.append(node("span", "badge", "已编辑"));
      if (message.deleted) heading.append(node("span", "badge badge-danger", "已删除"));
      if (message.delivery === "legacy_unverified") heading.append(node("span", "badge", "历史摘要"));
      for (const decision of message.decisions || []) heading.append(scoreBadge(decision));
      const bubble = node("div", "message-bubble");
      const expandable = !legacy && message.message_ref && message.content_truncated === true && message.content_available === true && !message.deleted;
      const display = { ...message, content: message.content_available === false ? "" : message.content, speaker: null, truncated: !expandable && message.content_truncated };
      const imageGroups = new Map();
      let messageImages;
      const rendered = SessionContent.message(display, {
        inlineReading: conversation,
        renderImages(body, saved) {
          // Captured native children may omit the parent event ref shared by their attachments.
          const owner = legacy && !saved.event_ref && message.event_ref ? { ...saved, event_ref: message.event_ref } : saved;
          const images = hooks.appendMessageImages?.(body, owner, record.item.scope_ref || session.scope_ref,
            saved === display ? message.message_ref : saved.message_ref);
          if (expandable && saved === display && images instanceof Map) {
            messageImages = images;
            // Keep the same attachment nodes when their inline markers move between preview and full text.
            for (const image of images.values()) {
              const group = image.parentElement;
              if (!group) continue;
              if (!imageGroups.has(group)) imageGroups.set(group, []);
              imageGroups.get(group).push(image);
            }
          }
          return images;
        },
      });
      bubble.append(rendered);
      if (expandable) {
        const textBody = [...rendered.children].find((child) => child.classList.contains("content-message-body"));
        const setText = (content) => {
          const focused = textBody.contains(document.activeElement) ? document.activeElement : null;
          const text = SessionContent.message({ content, images: message.images, image_count: message.image_count }, {
            inlineReading: conversation,
            renderImages(body) {
              for (const [group, images] of imageGroups) { group.append(...images); body.append(group); }
              return messageImages;
            },
          });
          textBody.replaceChildren(...text.querySelector(".content-message-body").childNodes);
          if (focused && textBody.contains(focused)) focused.focus({ preventScroll: true });
        };
        if (conversation) {
          row.tabIndex = -1;
          row.classList.add("journal-current-text");
          renderReadingText(record, message, row, rendered, setText);
        } else renderFullMessage(record, message, textBody, setText);
      }
      if (message.content_available === false) {
        if (conversation) bubble.hidden = true;
        else bubble.append(node("p", "muted message-content-unavailable", "\u6b63\u6587\u672a\u7559\u5b58"));
      }
      if (conversation && typeof message.reply_to_message_ref === "string" && message.reply_to_message_ref && !message.reply_to && !message.deleted) {
        row.tabIndex = -1;
        renderReadingQuote(record, message, rendered, row);
      }
      if (!conversation && message.reply_to_message_ref && !message.reply_to) {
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
              renderImages(body, saved) { return hooks.appendMessageImages?.(body, saved, record.item.scope_ref || session.scope_ref, value.message_ref || message.reply_to_message_ref); },
            }));
          } catch (error) { if (error?.name !== "AbortError") reply.content.append(node("p", "error", error.message)); }
          finally { if (replyController === current) pending = false; }
        });
        bubble.prepend(reply.item);
      }
      column.append(heading, bubble);
      if (legacy) row.classList.add("legacy-message");
      row.append(SessionContent.avatar(speaker, role), column);
      return row;
    }
    function deliveredText(item, fallbacks) {
      const turnRef = item.turn.turn_ref;
      const eventRefs = new Set(item.turn.message_event_refs?.outgoing || []);
      const texts = [...fallbacks];
      for (const { item: other, fullText } of records.values()) {
        const message = other.message;
        if (message?.direction !== "outgoing" || message.deleted || message.content_available === false) continue;
        const linked = message.turn_refs?.includes(turnRef) || item.turn.message_refs?.includes(message.message_ref)
          || message.delivery_event_refs?.some((ref) => eventRefs.has(ref));
        const text = fullText ?? (!message.content_truncated ? message.content : null);
        if (linked && text?.trim()) texts.push(text);
      }
      return texts;
    }
    function renderCallStep(step, record, deliveredFallbacks) {
      const title = step.kind === "tool" ? step.name || "未命名工具"
        : step.kind === "model_attempt" ? "历史模型尝试"
        : step.kind === "model_response" ? "模型响应"
        : `模型请求 ${step.number ?? "?"}`;
      const tool = step.kind === "tool";
      const query = tool && step.name === "web_search" && typeof step.query === "string" && step.query.trim();
      const note = query ? `「${query}${step.query_truncated ? "…" : ""}」`
        : step.kind === "model" ? step.name : "";
      const itemClass = tool ? "tool-record" : "model-record";
      const shell = node("section", `activity-call-step ${itemClass}`);
      shell.dataset.recordKey = `step:${step.kind}:${step.event_ref}`;
      shell.dataset.readVersion = JSON.stringify([record.item.revision, step]);
      const meta = node("span", "record-meta");
      function showOutcome(value, elapsed) {
        const status = step.kind === "model_response" && (!value || value === "succeeded") ? "recorded"
          : CALL_STATUSES.has(value) ? value : "unknown";
        meta.replaceChildren();
        if (status !== "not_recorded" && status !== "unknown") meta.append(badge(status));
        if (Number.isFinite(elapsed)) meta.append(node("span", "record-duration", duration(elapsed)));
      }
      showOutcome(step.status, step.duration_ms);
      function actionOnly() {
        const row = node("div", "tool-action");
        row.append(traceIcon("tool"), node("span", "tool-action-name", title), meta);
        if (note) row.insertBefore(node("span", "tool-action-query", note), meta);
        shell.replaceChildren(row);
      }
      if (tool && !READING_TOOL_DETAILS.has(step.name)) {
        actionOnly();
        return shell;
      }
      const { item, summary, content } = disclosure(title, note, `record-card activity-call-detail ${itemClass}`);
      summary.prepend(traceIcon(tool ? "tool" : "model"));
      summary.append(meta);
      item.dataset.detailKey = "inline-call";
      shell.append(item);
      const turnRef = record.item.turn.turn_ref;
      const key = `inline:${JSON.stringify([turnRef, step.event_ref, record.item.revision])}`;
      const deliveries = () => deliveredText(record.item, deliveredFallbacks);
      const load = (signal) => callDetail(turnRef, step, key, signal);
      // A tool result is not a message. Only model prose gets a passive reader.
      let refreshPreview;
      if (!tool) {
        const preview = node("dl", "activity-call-preview");
        const status = node("div", "activity-hydration-status activity-call-status");
        shell.append(preview, status);
        function draw(call) {
          if (!call) return;
          const output = SessionContent.modelPreview(call, deliveries());
          const failure = call.output_kind === "error" || (call.status || step.status) === "failed";
          const text = output.text;
          if (!text) { if (preview.firstChild) preview.replaceChildren(); return; }
          if (preview.querySelector("dd")?.textContent === text) return;
          const row = node("div", "activity-call-preview-field");
          row.append(node("dt", "muted", failure ? "错误" : "输出"), node("dd", "", text));
          preview.replaceChildren(row);
        }
        refreshPreview = (call) => { status.replaceChildren(); draw(call); };
        const task = passive(record, summary, status, {
          load, loading: "正在读取模型输出…", failure: "读取模型输出失败。",
          show(call) { showOutcome(call.status || step.status, call.duration_ms ?? step.duration_ms); draw(call); },
        });
        task.updateDelivery = () => draw(details.get(key)?.value);
      }
      let current = null;
      function reset() {
        if (!current) return;
        const { owner, controller } = current;
        current = null;
        owner.removeEventListener("abort", reset);
        controller.abort();
        content.replaceChildren();
        delete item.dataset.showingDetail;
      }
      item._sessionExpand = async () => {
        if (!item.open || current || !usable() || !item.isConnected) return;
        if (list.querySelectorAll(".activity-call-detail[open]").length > MAX_OPEN) {
          item.open = false;
          notice = "同时保留最多 12 条展开详情；请先折叠一条。";
          renderControls(); return;
        }
        const owner = record.controller.signal;
        if (owner.aborted) return;
        const controller = new AbortController();
        current = { owner, controller };
        const { signal } = controller;
        owner.addEventListener("abort", reset, { once: true });
        const loading = node("p", "muted", "正在读取调用详情…");
        loading.setAttribute("role", "status");
        content.replaceChildren(loading);
        try {
          const call = await load(signal);
          if (signal.aborted || !item.open || !item.isConnected) return;
          content.replaceChildren();
          if (call.status) showOutcome(call.status, call.duration_ms ?? step.duration_ms);
          refreshPreview?.(call);
          renderCall(content, step.kind, call, deliveries(), {
            signal,
            summaryName: step.name,
            loadPayload: (ref, path, read, signal) => detail(`${key}:payload:${JSON.stringify([ref, path])}`, read, signal),
          });
          if (tool && !content.firstChild) {
            const focused = item.contains(document.activeElement);
            reset(); actionOnly();
            if (focused) { shell.tabIndex = -1; shell.focus({ preventScroll: true }); }
            return;
          }
          item.dataset.showingDetail = "true";
        } catch (error) {
          if (signal.aborted || !item.open || !item.isConnected || error?.name === "AbortError") return;
          const failure = node("p", "error", error.message || "读取调用详情失败。");
          failure.setAttribute("role", "alert");
          content.replaceChildren(failure, button("重试读取", () => {
            summary.focus({ preventScroll: true }); reset(); return item._sessionExpand();
          }, "quiet-button"));
        }
      };
      item.addEventListener("toggle", () => { if (item.open) item._sessionExpand(); else reset(); });
      return shell;
    }
    function renderReading(body, record) {
      const item = record.item;
      const rows = [], deliveries = [];
      for (const [index, message] of (item.reading || []).entries()) {
        const row = renderMessageContent(message, record, { legacy: true });
        row.dataset.recordKey = `reading:${message.event_ref || index}`;
        row.dataset.readVersion = JSON.stringify(row.querySelector(".journal-reply") ? [item.revision, message] : message);
        rows.push({ sequence: message.sequence, render: () => row });
        if (message.delivery === "confirmed" && message.content_available !== false && !message.deleted && message.event_ref
          && (message.content?.trim() || row.querySelector(".image-button img"))) {
          record.deliveryRefs.add(message.event_ref);
          if (!message.content_truncated && message.content?.trim()) deliveries.push(message.content);
        }
      }
      for (const step of item.call_steps || []) {
        if (!CALL_KINDS.has(step.kind) || !step.event_ref || !item.turn?.turn_ref) continue;
        rows.push({ sequence: step.sequence, render: () => renderCallStep(step, record, deliveries) });
      }
      rows.sort((a, b) => (a.sequence ?? Infinity) - (b.sequence ?? Infinity));
      for (const row of rows) body.append(row.render());
      if (item.turn?.status === "silent") body.append(node("p", "conversation-status muted", "本轮主动沉默"));
    }
    function renderQuestion(item) {
      const question = item.question || {};
      const body = node("div", "activity-question-state");
      if (question.text) body.append(SessionContent.markdown(question.text));
      if (question.options?.length) {
        const options = node("ul", "question-options");
        for (const option of question.options) options.append(node("li", "", typeof option === "string" ? option : option.label || option.text || option.value || "选项"));
        body.append(options);
      }
      const state = [question.status, question.expires_at && `到期 ${date(question.expires_at)}`].filter(Boolean);
      if (state.length) body.append(node("p", "muted", state.join(" · ")));
      if (question.answer_preview) body.append(node("h4", "", "真实用户回答"), SessionContent.markdown(question.answer_preview));
      if (question.answered_at) body.append(node("p", "muted", `回答时间 ${date(question.answered_at)}`));
      for (const [ref, title] of [[question.source_turn_ref, "查看提问轮次"], [question.resume_turn_ref, "查看续接轮次"]]) {
        if (ref) body.append(button(title, () => hooks.evidence({ turn_ref: ref, session_ref: item.session_ref })));
      }
      return body;
    }
    function renderBody(record) {
      if (!record.mounted || !record.body) return;
      forgetPassive(record);
      const item = record.item;
      preserve(record.body, () => {
        const body = node("div");
        if (item.kind === "message") {
          record.fullMessageKey = "";
          body.append(renderMessageContent(item.message || {}, record));
        } else if (conversation && item.kind === "turn") renderReading(body, record);
        else if (item.kind === "question") body.append(renderQuestion(item));
        else if (item.kind === "reminder") body.append(renderReminder(item));
        else if (item.kind === "reminder_occurrence") {
          body.append(node("p", "partial-notice", item.recording_status === "invalid" ? "原生执行记录关联无效" : "本次执行未留存原生轮次记录"), badge(item.occurrence?.state), renderReminder(item));
        } else if (record.bundle || record.review) {
          if (item.kind === "review" && record.review) body.append(renderReview(record.review, null, record.bundle));
          else if (record.bundle) body.append(renderNative(record.bundle, { background: item.relation === "reminder" || item.relation === "contact", includeReview: false, destination: destination(item) }));
        } else if ((autoRead(record) || record.fold?.item.open) && !record.error) body.append(node("p", "activity-loading", record.pending ? "正在读取回复…" : "回复将在进入阅读区域后加载"));
        if (record.error) body.append(node("p", "error", record.error), button("重试读取", () => ensure(record, true)));
        SessionContent.reconcile(record.body, body);
        if (visibility) for (const task of record.passive) if (task.element.isConnected) visibility.observe(task.element);
      });
      if (record.bundle || record.review || item.kind === "message" || (conversation && item.kind === "turn")) record.restoreState = null;
      if (record.bundle) {
        record.deliveryRefs = new Set([...record.body.querySelectorAll("[data-delivery-event-ref]")]
          .map((element) => element.dataset.deliveryEventRef));
      }
      syncDeliveredReceipts();
    }
    function syncCallDeliveries() {
      if (conversation) for (const task of passiveTargets.values()) task.updateDelivery?.();
    }
    function syncDeliveredReceipts() {
      const delivered = new Set();
      for (const record of records.values()) for (const ref of record.deliveryRefs) delivered.add(ref);
      let visibilityChanged = false;
      for (const record of records.values()) {
        const message = record.item.message;
        if (record.item.kind !== "message") continue;
        const duplicate = message?.content_available === false
          && message.delivery_event_refs?.some((ref) => delivered.has(ref));
        if (record.root.hidden !== Boolean(duplicate)) {
          record.root.hidden = Boolean(duplicate);
          if (duplicate) for (const task of record.passive) { task.visible = false; task.stop(); }
          visibilityChanged = true;
        }
        if (duplicate) unreadItems.delete(record.item.key);
      }
      if (visibilityChanged) {
        settleAnchor(); renderUnread(); scheduleWindow();
      }
    }
    async function ensure(record, fresh = false) {
      if (!usable() || !record.mounted) return;
      if (record.pending) return record.job;
      const item = record.item;
      if (!["turn", "review"].includes(item.kind) || (conversation && item.kind === "turn")) return;
      fresh ||= Boolean(record.needsFresh);
      if (!fresh && record.detailRevision === item.revision && (record.bundle || record.review)) return;
      record.pending = true; record.error = "";
      record.root.setAttribute("aria-busy", "true");
      record.controller?.abort(); record.controller = new AbortController();
      const signal = record.controller.signal;
      const version = generation;
      const revision = item.revision;
      record.job = (async () => {
        if (item.kind === "review") {
          record.detailKey = `review:${item.scope_ref}:${item.review.review_ref}`;
          const value = await review(item.scope_ref, item.review.review_ref, signal, fresh);
          if (version !== generation || signal.aborted || record.item.revision !== revision) return;
          record.review = value;
        }
        const turnRef = item.kind === "turn" ? item.turn?.turn_ref : null;
        if (turnRef) {
          record.detailKey = `turn:${turnRef}`;
          const value = await bundle(turnRef, signal, fresh);
          if (version !== generation || signal.aborted) return;
          record.bundle = { ...value, activity: record.item };
        }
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
      } else if (item.kind === "turn") {
        const heading = node("header", "activity-turn-heading");
        heading.tabIndex = -1;
        heading.append(node("span", "activity-turn-title", metadata(item)));
        if (item.turn?.status !== "completed" && (!conversation || item.turn?.status !== "silent")) heading.append(badge(item.turn?.status));
        heading.append(node("time", "activity-record-time", date(item.created_at)));
        if (conversation && item.turn?.turn_ref) {
          const evidence = button("轮次详情", () => hooks.openNative?.(item.turn.turn_ref), "quiet-button");
          evidence.dataset.focusKey = `${item.key}:evidence`;
          heading.append(evidence);
        }
        record.body = node("div", "activity-turn-body"); record.root.append(heading, record.body);
      } else if (conversation && item.kind === "question") {
        record.body = node("div", "activity-question-body"); record.root.append(record.body);
      } else {
        const fold = disclosure(metadata(item), "", "record-card activity-disclosure");
        fold.item.dataset.detailKey = "activity-record";
        fold.summary.dataset.focusKey = `${item.key}:expand`;
        fold.summary.append(badge(item.question?.status || item.review?.status || item.occurrence?.state || item.turn?.status || item.reminder?.status), node("span", "activity-record-time", date(item.review?.started_at || item.created_at)));
        record.fold = fold; record.body = fold.content; record.root.append(fold.item);
        fold.item.addEventListener("toggle", () => {
          if (fold.item.open) ensure(record).catch(showError);
          else { record.controller?.abort(); record.pending = false; record.job = null; record.root.setAttribute("aria-busy", "false"); trimDetails(); }
          refreshAnchor(); scheduleWindow();
        });
      }
      record.root.addEventListener("toggle", record.onToggle, true);
      renderBody(record); sizes.observe(record.root);
    }
    function unmount(record) {
      if (!record.mounted || pinned(record)) return;
      forgetPassive(record);
      sizes.unobserve(record.root);
      record.height = Math.max(40, record.root.getBoundingClientRect().height);
      record.controller?.abort(); record.pending = false; record.job = null;
      record.root.setAttribute("aria-busy", "false");
      record.root.removeEventListener("toggle", record.onToggle, true);
      record.restoreState = snapshot(record.root);
      record.root.replaceChildren(); record.root.classList.add("activity-placeholder");
      record.root.style.minHeight = `${record.height}px`;
      record.mounted = false; record.body = null; record.fold = null;
      record.bundle = null; record.review = null; record.detailRevision = null;
      record.fullText = undefined;
    }
    function makeRecord(item) {
      const root = node("article", `activity-item activity-${item.kind} activity-placeholder`);
      root.dataset.recordKey = item.key; root.dataset.activityKey = item.key; root.style.minHeight = item.kind === "message" || item.kind === "turn" ? "150px" : "58px";
      const record = { item, root, body: null, fold: null, mounted: false, height: item.kind === "message" || item.kind === "turn" ? 150 : 58, bundle: null, review: null, deliveryRefs: new Set(), pending: false, error: "", job: null, detailRevision: null, detailKey: "", fullMessageKey: "", passive: [], controller: null, onToggle: null };
      record.onToggle = (event) => {
        if (event.target.open && [...records.values()].filter((entry) => entry !== record && entry.root.querySelector("details[open]")).length >= MAX_OPEN) {
          event.target.open = false; notice = "同时保留最多 12 条展开详情；请先折叠一条。"; renderControls(); return;
        }
        if (event.target.open) followBottom = false;
        if (!event.target.open) record.restoreState = null;
        refreshAnchor(); scheduleWindow();
      };
      return record;
    }
    function windowRows() {
      frame = 0;
      if (!usable() || !scroller || !list) return;
      // Placeholder resizes must not select a new reading anchor.
      refreshAnchor();
      const viewport = scroller.getBoundingClientRect();
      const rows = ordered();
      const near = rows.filter((record) => {
        if (record.root.hidden) return false;
        const rect = record.root.getBoundingClientRect();
        return rect.bottom > viewport.top - 700 && rect.top < viewport.bottom + 700;
      });
      const center = (viewport.top + viewport.bottom) / 2;
      near.sort((a, b) => Math.abs(a.root.getBoundingClientRect().top - center) - Math.abs(b.root.getBoundingClientRect().top - center));
      const fixed = new Set(rows.filter(pinned).map((record) => record.item.key));
      const visible = new Set(near.filter((record) => !fixed.has(record.item.key)).slice(0, Math.max(0, MAX_MOUNTED - fixed.size)).map((record) => record.item.key));
      let nativeSlots = Math.max(0, MAX_NATIVE - rows.filter((record) => pinned(record) && autoRead(record)).length);
      for (const record of near) if (autoRead(record) && visible.has(record.item.key)) {
        if (nativeSlots-- <= 0) visible.delete(record.item.key);
      }
      const saved = anchor;
      for (const record of rows) {
        if (record.dirty && enabled && (visible.has(record.item.key) || pinned(record))) {
          preserve(record.root, () => {
            record.controller?.abort(); sizes.unobserve(record.root); record.root.removeEventListener("toggle", record.onToggle, true);
            record.root.replaceChildren(); record.mounted = false; record.dirty = false;
            record.bundle = null; record.review = null; record.detailRevision = null; record.pending = false;
            mount(record);
          });
          if (autoRead(record) || record.root.querySelector("details[open]")) ensure(record, true).catch(showError);
        }
        if (visible.has(record.item.key) || pinned(record)) mount(record);
        else unmount(record);
        if (record.mounted && autoRead(record) && !record.error) ensure(record).catch(showError);
      }
      observePassive();
      settleAnchor(saved); trimDetails();
    }
    function scheduleWindow() { if (!frame && usable()) frame = requestAnimationFrame(windowRows); }
    const sizes = new ResizeObserver((entries) => {
      for (const entry of entries) {
        const record = records.get(entry.target.dataset.activityKey);
        if (record?.mounted) record.height = Math.max(40, entry.target.getBoundingClientRect().height);
      }
      settleAnchor();
      scheduleWindow();
    });
    function onScrollIntent(event) {
      if ((event.type === "wheel" && event.deltaY < 0)
        || (event.type === "keydown" && (["ArrowUp", "PageUp", "Home"].includes(event.key) || (event.key === " " && event.shiftKey)))) {
        followBottom = false;
      }
    }
    function onScroll() {
      refreshAnchor(); scheduleWindow();
      if (unreadItems.size && latest && followBottom && atBottom()) {
        unreadItems.clear(); renderUnread();
      }
    }
    function trimRecords(mode) {
      const rows = ordered();
      const previousSize = records.size;
      const unreadKey = firstUnread()?.key;
      if (mode === "older") rows.reverse();
      for (const record of rows) {
        if (records.size <= MAX_RECORDS) break;
        const rect = record.root.getBoundingClientRect();
        const viewport = scroller.getBoundingClientRect();
        if (record.item.key === unreadKey || pinned(record) || (rect.bottom > viewport.top && rect.top < viewport.bottom)) continue;
        forgetPassive(record);
        record.controller?.abort(); sizes.unobserve(record.root); record.root.remove(); records.delete(record.item.key);
        if (mode === "older") latest = false;
      }
      for (const record of rows) {
        if (records.size <= MAX_RECORDS) break;
        if (!records.has(record.item.key) || pinned(record) || record.item.key === anchor?.key || record.item.key === unreadKey) continue;
        forgetPassive(record);
        record.controller?.abort(); sizes.unobserve(record.root); record.root.remove(); records.delete(record.item.key);
        if (mode === "older") latest = false;
      }
      if (mode === "changes" && records.size < previousSize) { latest = false; nextCursor = null; }
      if (records.size >= MAX_RECORDS) notice = "为保持性能，仅保留附近 240 条摘要；焦点所在记录保留。可返回最新记录。";
    }
    function merge(result, mode) {
      refreshAnchor();
      const followTail = mode === "changes" && followBottom && latest && scroller
        && !list.contains(document.activeElement) && atBottom();
      const revisedMessages = new Set();
      preserve(list, () => {
        for (const key of result.removed_keys || []) {
          unreadItems.delete(key);
          if (key.startsWith("message:")) revisedMessages.add(key.slice("message:".length));
          const record = records.get(key);
          if (!record) continue;
          forgetPassive(record);
          dropDetail(record.fullMessageKey);
          record.controller?.abort(); sizes.unobserve(record.root); record.root.remove(); records.delete(key);
        }
        const oldest = ordered()[0]?.item;
        for (const item of result.items || []) {
          if (!item || typeof item.key !== "string" || !KINDS.has(item.kind)) continue;
          if (conversation && !["message", "question", "turn"].includes(item.kind)) continue;
          let record = records.get(item.key);
          if (!record) {
            if (item.message?.message_ref) revisedMessages.add(item.message.message_ref);
            if (mode === "changes" && (!latest || (nextCursor && oldest && instant(item.created_at) < instant(oldest.created_at)))) {
              if (!latest) rememberUnread(item);
              continue;
            }
            record = makeRecord(item); records.set(item.key, record);
            if (mode === "changes" && !followTail) rememberUnread(item);
          } else if (record.item.revision !== item.revision) {
            const wasOpen = Boolean(record.root.querySelector("details[open]"));
            record.restoreState = snapshot(record.root);
            if (item.message?.message_ref) revisedMessages.add(item.message.message_ref);
            record.item = item;
            record.fullText = undefined;
            forgetPassive(record);
            record.deliveryRefs.clear();
            if (unreadItems.has(item.key)) unreadItems.set(item.key, item);
            record.needsFresh = true;
            dropDetail(record.fullMessageKey);
            record.controller?.abort(); record.controller = record.mounted ? new AbortController() : null;
            record.pending = false; record.job = null; record.error = "";
            record.root.setAttribute("aria-busy", "false");
            if (record.mounted && enabled) {
              if (record.fold) {
                record.fold.summary.querySelector(".disclosure-title").textContent = metadata(item);
                record.fold.summary.querySelector(".badge")?.replaceWith(badge(item.question?.status || item.review?.status || item.occurrence?.state || item.turn?.status || item.reminder?.status));
                record.fold.summary.querySelector(".activity-record-time").textContent = date(item.review?.started_at || item.created_at);
                const counts = record.fold.summary.querySelector(".activity-turn-counts");
                if (counts) counts.textContent = `${item.turn?.model_call_count ?? "?"} 次模型 · ${item.turn?.tool_call_count ?? "?"} 次工具`;
              }
              const heading = record.root.querySelector(".activity-turn-heading");
              if (heading) {
                const title = heading.querySelector(".activity-turn-title");
                if (title) title.textContent = metadata(item);
                const statusBadge = heading.querySelector(".badge");
                if (item.turn?.status === "completed" || (conversation && item.turn?.status === "silent")) statusBadge?.remove();
                else if (statusBadge) statusBadge.replaceWith(badge(item.turn?.status));
                else heading.insertBefore(badge(item.turn?.status), heading.querySelector(".activity-record-time"));
                heading.querySelector(".activity-record-time").textContent = date(item.created_at);
              }
              if (item.kind === "message" || (conversation && item.kind === "turn") || (!wasOpen && item.kind !== "turn")) {
                if (!wasOpen) { record.bundle = null; record.review = null; record.detailRevision = null; }
                renderBody(record);
              }
            } else record.dirty = true;
            if (enabled && (record.mounted && autoRead(record) || wasOpen || item.turn?.turn_ref === selectedRef)) ensure(record, true).catch(showError);
          }
        }
        let previous = null;
        for (const record of ordered()) {
          const expected = previous ? previous.root.nextElementSibling : list.firstElementChild;
          if (record.root !== expected) list.insertBefore(record.root, expected);
          previous = record;
        }
        syncCallDeliveries();
        trimRecords(mode);
        for (const placeholder of [...list.children]) if (placeholder.classList.contains("empty")) placeholder.remove();
        if (!records.size) list.append(node("p", "empty", conversation ? "暂无聊天记录" : "本页暂无活动记录"));
      });
      for (const ref of revisedMessages) invalidateQuote(ref);
      if (followTail) { scroller.scrollTop = Math.max(0, scroller.scrollHeight - scroller.clientHeight); captureAnchor(); }
      renderCoverage(result.coverage); loaded = true;
      syncDeliveredReceipts(); renderUnread();
      scheduleWindow();
    }
    async function loadPage(mode = "initial") {
      if (!session || !usable()) return;
      if (pageJob) return pageJob;
      if (mode === "older" && !nextCursor && loaded) return;
      const version = generation;
      const source = session.session_ref;
      const cursor = mode === "older" ? nextCursor : null;
      if (mode === "older") { followBottom = false; refreshAnchor(); }
      pageError = "";
      pageJob = (async () => {
        try {
          const query = new URLSearchParams({ view: conversation ? "conversation" : "activity", limit: String(PAGE_SIZE), ...(cursor ? { cursor } : {}), ...(mode === "changes" && changeCursor ? { after: changeCursor } : {}) });
          const result = await schedule((signal) => request(`/sessions/${encodeURIComponent(source)}/turns?${query}`, { signal }), controller.signal);
          if (version !== generation || source !== session?.session_ref) return;
          if (mode === "initial" || mode === "reset") followBottom = true;
          if (result.reset_required) {
            notice = "同步游标已过期；请重新载入最新记录以补齐变更。";
            latest = false; changeCursor = ""; return;
          }
          if (mode === "reset") {
            for (const record of records.values()) { forgetPassive(record); record.controller?.abort(); sizes.unobserve(record.root); }
            if (conversation) for (const key of details.keys()) if (key.startsWith("quote:")) dropDetail(key);
            records.clear(); list.replaceChildren(); latest = true; notice = ""; loaded = false; unreadItems.clear();
          }
          const next = result.next_cursor || null;
          if (mode !== "changes" && next && next === cursor) throw new Error("分页游标未前进，已停止读取。");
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
      if (!session || !usable()) return;
      if (refreshJob) return refreshJob;
      const version = generation;
      const replay = async () => {
        if (pageJob) await pageJob;
        if (version !== generation || !usable()) return;
        if (!loaded || !changeCursor) { if (!loaded) await loadPage(); return; }
        let more = true;
        for (let page = 0; more && page < 4 && version === generation && usable(); ++page) more = await loadPage("changes");
        if (more && version === generation) { notice = "仍有增量变更待同步；下一次同步将从持久游标继续。"; renderControls(); }
      };
      const job = replay().finally(() => { if (refreshJob === job) refreshJob = null; });
      refreshJob = job;
      return job;
    }
    async function open(element, selected, view = "conversation") {
      cancel(); scroller?.removeEventListener("scroll", onScroll);
      scroller?.removeEventListener("wheel", onScrollIntent);
      scroller?.removeEventListener("keydown", onScrollIntent);
      unreadNotice?.remove();
      for (const record of records.values()) { forgetPassive(record); sizes.unobserve(record.root); }
      records.clear(); details.clear(); externalPins.clear(); selectedRef = "";
      session = selected; target = element; enabled = true; anchor = null; conversation = view === "conversation";
      nextCursor = null; changeCursor = ""; loaded = false; latest = true; notice = ""; pageError = ""; unreadItems.clear();
      controls = node("div", "actions activity-controls"); coverage = node("details", "activity-coverage"); coverage.hidden = true;
      list = node("div", "activity-feed"); list.dataset.windowLimit = String(MAX_RECORDS);
      list.dataset.view = view;
      unreadNotice = node("div", "activity-unread"); unreadNotice.hidden = true;
      unreadNotice.setAttribute("aria-live", "polite");
      unreadButton = button("查看新内容 ↓", () => jumpToUnread().catch(showError), "activity-unread-button");
      unreadButton.dataset.focusKey = "activity:new";
      unreadButton.setAttribute("aria-label", "跳到首条未读内容");
      unreadNotice.append(unreadButton);
      target.replaceChildren(controls, list);
      scroller = target.closest(".inspector"); scroller?.addEventListener("scroll", onScroll, { passive: true });
      scroller?.addEventListener("wheel", onScrollIntent, { passive: true });
      scroller?.addEventListener("keydown", onScrollIntent);
      scroller.parentElement.append(unreadNotice);
      if (!session) { list.append(node("p", "empty", "请选择一个普通会话")); return; }
      const version = generation;
      await loadPage();
      if (version === generation) { captureAnchor(); windowRows(); }
    }
    function locateMatch(match) {
      if (!usable()) return false;
      const record = [...records.values()].find(({ root, item }) => !root.hidden && (match.message_ref
        ? item.message?.message_ref === match.message_ref
        : conversation && match.event_ref && item.turn?.turn_ref === match.turn_ref
          && item.reading?.some((message) => message.event_ref === match.event_ref)));
      if (!record) return false;
      followBottom = false; mount(record);
      const row = match.message_ref ? record.root : [...record.root.querySelectorAll(".legacy-message")]
        .find((element) => element.dataset.recordKey === `reading:${match.event_ref}`);
      if (!row) return false;
      row.tabIndex = -1;
      row.scrollIntoView({ block: "center" });
      row.focus({ preventScroll: true }); captureAnchor(); scheduleWindow();
      return true;
    }
    async function reveal(turnRef) {
      if (conversation) return false;
      const record = [...records.values()].find((entry) => entry.item.turn?.turn_ref === turnRef || entry.item.review?.native_turn?.turn_ref === turnRef || entry.review?.native_turn?.turn_ref === turnRef);
      if (!record) return false;
      const version = generation;
      select(turnRef); mount(record);
      if (record.fold) record.fold.item.open = true;
      await ensure(record);
      if (version !== generation || !record.root.isConnected) return false;
      record.root.scrollIntoView({ block: "center" });
      (record.fold?.summary || record.root.querySelector(".activity-turn-heading"))?.focus({ preventScroll: true });
      captureAnchor(); return true;
    }
    function select(turnRef) { selectedRef = turnRef || ""; trimDetails(); scheduleWindow(); }
    function pin(turnRef, value) { if (value) externalPins.add(`turn:${turnRef}`); else externalPins.delete(`turn:${turnRef}`); trimDetails(); }
    function resume() {
      enabled = true; scheduleWindow();
      if (!loaded) refreshFeed().catch(showError);
      for (const record of records.values()) if (record.mounted && (autoRead(record) || record.root.querySelector("details[open]")) && !record.error) ensure(record).catch(showError);
      for (const item of list?.querySelectorAll(".activity-call-detail[open], .journal-full-message[open]") || []) item._sessionExpand?.();
    }
    return Object.freeze({ open, cancel, resume, setActive, select, pin, refresh: refreshFeed, reveal, locateMatch, bundle, review });
  }
  global.SessionActivity = Object.freeze({ create });
})(window);
