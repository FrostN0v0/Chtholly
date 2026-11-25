"use strict";

(function defineSessionCompanion(global) {
  const LABELS = Object.freeze({
    active: "归档时未完结", completed: "已完成", committed: "已提交",
    succeeded: "\u6210\u529f", failed: "\u5931\u8d25", cancelled: "\u5df2\u53d6\u6d88", interrupted: "\u5df2\u4e2d\u65ad", blocked: "\u5bbf\u4e3b\u963b\u6b62",
    unknown: "结果未知", not_proposed: "未提议联系",
    reserved: "已预留联系", confirmed: "已确认送达", sent: "已发送", silent: "已静默", pending: "归档时待处理",
    delivered: "已确认送达", expired: "已过期", queued: "曾排入会话队列",
    check_in: "\u95ee\u5019", share: "\u5206\u4eab", continue: "\u7ee7\u7eed\u8bdd\u9898", free_chat: "\u95f2\u804a",
  });
  const REASONS = Object.freeze({
    no_contact_proposed: "\u6a21\u578b\u672a\u63d0\u8bae\u8054\u7cfb", mode_changed: "\u6a21\u5f0f\u5df2\u53d8\u66f4", participant_active: "\u53c2\u4e0e\u8005\u6b63\u5728\u6d3b\u52a8", service_stopped: "\u670d\u52a1\u5df2\u505c\u6b62",
    state_not_committed: "\u53cd\u601d\u72b6\u6001\u672a\u63d0\u4ea4", account_unavailable: "\u8d26\u53f7\u4e0d\u53ef\u7528", contact_inflight_or_unknown: "\u8054\u7cfb\u53d1\u9001\u4e2d\u6216\u7ed3\u679c\u672a\u77e5",
    quiet_hours: "\u514d\u6253\u6270\u65f6\u6bb5", daily_contact_limit: "\u8fbe\u5230\u6bcf\u65e5\u8054\u7cfb\u9650\u5236", recent_user_activity: "\u7528\u6237\u521a\u521a\u6d3b\u52a8", member_inactive: "\u6210\u5458\u4e0d\u5728\u6d3b\u8dc3\u7a97\u53e3",
    contact_interval: "\u8054\u7cfb\u95f4\u9694\u672a\u5230", duplicate_contact: "\u91cd\u590d\u8054\u7cfb", review_changed: "\u53cd\u601d\u5df2\u53d8\u66f4", member_preference: "\u6210\u5458\u8054\u7cfb\u504f\u597d\u9650\u5236",
    contact_reserved: "\u901a\u8fc7\u5bbf\u4e3b\u68c0\u67e5\u5e76\u9884\u7559", contact_claim_failed: "\u8054\u7cfb\u9884\u7559\u5931\u8d25", reflection_interrupted: "\u590d\u76d8\u88ab\u4e2d\u65ad", reflection_failed: "\u590d\u76d8\u5931\u8d25",
    dialogue_opportunity_queued: "\u5df2\u4ea4\u7ed9\u5f53\u524d\u9891\u9053\u4f1a\u8bdd\u51b3\u5b9a\u65f6\u673a", dialogue_opportunity_pending: "\u9891\u9053\u5df2\u6709\u5f85\u5904\u7406\u673a\u4f1a",
    action_window_expired: "建议已过适用时间",
  });
  function label(value) { return LABELS[value] || value; }
  function reason(value) { return REASONS[value] || value; }
  function proposalStatus(record) {
    const proposed = typeof record.contact_proposed === "boolean" ? record.contact_proposed
      : record.proposal && Object.hasOwn(record.proposal, "contact") ? record.proposal.contact !== null : null;
    return proposed === true ? "提议联系" : proposed === false ? label("not_proposed") : null;
  }

  function create(hooks) {
    const { node, button, number, selectEvidenceTurn, openNative } = hooks;
    function badge(value) {
      const item = node("span", "badge companion-status", label(value));
      if (["failed", "cancelled", "interrupted", "blocked"].includes(value)) item.classList.add("badge-danger");
      if (["active", "pending", "queued", "reserved", "unknown"].includes(value)) item.classList.add("badge-pending");
      if (["confirmed", "succeeded", "completed", "committed", "sent", "delivered"].includes(value)) item.classList.add("badge-success");
      return item;
    }
    function navigation(evidence, title, key, native = false) {
      if (!evidence?.turn_ref || !evidence?.session_ref) return null;
      const item = button(title, () => native ? openNative(evidence.turn_ref) : selectEvidenceTurn(evidence));
      item.dataset.focusKey = key;
      return item;
    }
    function contactEntry(contact) {
      const entry = node("article", "companion-contact");
      entry.dataset.recordKey = contact.attempt_ref;
      const heading = node("div", "companion-heading");
      const destination = contact.target === "channel" ? "原频道" : contact.display_name || contact.member_ref;
      if (destination) heading.append(node("strong", "", destination));
      if (contact.status) heading.append(badge(contact.status));
      entry.append(heading);
      if (contact.reason) entry.append(node("p", "", reason(contact.reason)));
      if (contact.confirmed_count != null) entry.append(node("p", "companion-contact-outcome", `\u786e\u8ba4\u9001\u8fbe ${number(contact.confirmed_count)} \u6761`));
      const source = navigation(contact.native_turn, "\u67e5\u770b\u8054\u7cfb\u8bb0\u5f55", `contact:${contact.attempt_ref}:turn`);
      if (source) entry.append(source);
      return entry;
    }
    function review(item, fallback) {
      const root = node("section", "companion-inspection");
      if (!item && !fallback) return root;
      const record = item || fallback;
      root.dataset.recordKey = item?.review_ref || "captured-reflection";
      const heading = node("header", "companion-heading");
      heading.append(node("h3", "", "历史复盘"));
      if (item?.status) heading.append(badge(item.status));
      root.append(heading);
      const summary = record.decision_summary ?? record.proposal?.decision_summary;
      if (summary) root.append(node("p", "companion-decision-summary", summary));
      if (record.reason) root.append(node("p", "companion-review-reason", reason(record.reason)));
      const status = proposalStatus(record);
      const contact = record.contact || record.proposal?.contact;
      if (status || contact) {
        const proposal = node("div", "companion-proposed-contact");
        if (status) proposal.append(node("strong", "", status));
        if (contact && typeof contact === "object") {
          const destination = contact.target === "channel" ? "原频道" : contact.display_name || contact.member_ref;
          const detail = [destination, label(contact.purpose), contact.topic].filter(Boolean).join(" · ");
          if (detail) proposal.append(node("p", "", detail));
        }
        root.append(proposal);
      }
      if (record.decision?.status) {
        const decision = node("p", "companion-contact-decision");
        decision.append(badge(record.decision.status));
        if (record.decision.reason) decision.append(node("span", "", reason(record.decision.reason)));
        root.append(decision);
      }
      if (Array.isArray(item?.contacts) && (item.contacts.length || !item.contacts_truncated)) {
        const actual = node("div", "companion-actual-contact");
        actual.append(node("h4", "", "历史联系结果"));
        for (const entry of item.contacts) actual.append(contactEntry(entry));
        if (!item.contacts.length) actual.append(node("p", "", "无联系尝试"));
        root.append(actual);
      }
      if (typeof item?.transaction_committed === "boolean") {
        const outcome = item.transaction_committed ? "已提交" : "未提交";
        root.append(node("p", "companion-transaction", `数据库提交：${outcome}`));
      }
      const sources = node("div", "actions companion-navigation");
      const native = navigation(item?.native_turn, "\u8c03\u7528\u8be6\u60c5", `review:${item?.review_ref}:native`, true);
      if (native) sources.append(native);
      for (const turn of item?.evidence_turns || []) {
        const source = navigation(turn, `\u804a\u5929\u8bc1\u636e #${turn.sequence ?? turn.turn_id ?? "?"}`, `review:${item.review_ref}:evidence:${turn.turn_ref}`);
        if (source) sources.append(source);
      }
      if (sources.childNodes.length) root.append(sources);
      return root;
    }
    return { review };
  }

  global.SessionCompanion = Object.freeze({ create });
})(window);
