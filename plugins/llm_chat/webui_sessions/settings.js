"use strict";

(function defineSessionSettings(global) {
  function create({ node, button, request, saved }) {
    let version = 0, scope = null, target = null, current = null, busy = false;
    let persona, participation, proactive, message, save;
    function cancel() { ++version; scope = null; busy = false; current = null; }
    function render(item) {
      current = item;
      target.replaceChildren(node("h3", "", "频道设置"));
      const fields = node("div", "scope-settings-fields");
      function field(title, input) { const label = node("label", "scope-setting", title); label.append(input); fields.append(label); }
      persona = node("select"); persona.setAttribute("aria-label", "角色");
      for (const option of item.personas || []) { const value = node("option", "", `${option.name}（${option.key}）`); value.value = option.key; persona.append(value); }
      persona.value = item.persona_key;
      field(item.persona_inherited ? "角色（当前跟随默认）" : "角色", persona);
      participation = node("select"); participation.setAttribute("aria-label", "群聊参与方式");
      for (const [key, title] of [["directed", "仅点名回应"], ["followup", "连续对话"], ["ambient", "自由参与"]]) {
        const value = node("option", "", title); value.value = key; participation.append(value);
      }
      participation.value = item.participation;
      if (item.channel_kind !== "direct") field("群聊参与方式（不限制私聊接收）", participation);
      proactive = node("input"); proactive.type = "checkbox"; proactive.checked = item.proactive_contact;
      field("允许主动联系", proactive);
      message = node("p", "muted"); message.setAttribute("role", "status"); message.setAttribute("aria-live", "polite");
      save = button("保存频道设置", submit, "primary");
      const reload = button("重新读取（丢弃未保存修改）", () => open(target, scope));
      target.append(fields, node("p", "muted", item.contact_notice), node("p", "muted", `实际模型：${item.model || "模型配置不可用"}；请在原生模型服务设置中管理，本页不设频道模型覆盖。`), save, reload, message);
    }
    async function open(element, selected) {
      const generation = ++version;
      target = element; scope = selected; current = null; busy = false;
      target.replaceChildren(node("p", "muted", "正在读取频道设置…"));
      if (!scope) return;
      const owner = scope;
      try {
        const result = await request(`/scopes/${encodeURIComponent(owner.scope_ref)}/settings`);
        if (generation === version && owner === scope) render(result.item);
      } catch (error) {
        if (generation === version && error?.name !== "AbortError") target.replaceChildren(node("p", "error", error.message), button("重试读取设置", () => open(element, owner)));
      }
    }
    async function submit() {
      if (!current || !scope || busy) return;
      const generation = version, owner = scope, before = current;
      const payload = { participation: participation.value, proactive_contact: proactive.checked };
      if (persona.value !== before.persona_key) payload.persona_key = persona.value;
      busy = true; save.disabled = true; message.className = "muted"; message.textContent = "正在保存…";
      try {
        const result = await request(`/scopes/${encodeURIComponent(owner.scope_ref)}/settings`, {
          method: "PUT", headers: { "If-Match": before.etag }, body: JSON.stringify(payload),
        });
        if (generation !== version || owner !== scope) return;
        render(result.item); message.textContent = "频道设置已保存。";
        try { await saved(owner, result.item, before); }
        catch (error) { if (generation === version) { message.className = "error"; message.textContent = `设置已保存，但会话刷新失败：${error.message}`; } }
      } catch (error) {
        if (generation !== version || owner !== scope || error?.name === "AbortError") return;
        message.className = "error";
        message.textContent = `${error.message}；未显示为保存成功。请重新读取当前版本后再决定是否提交。`;
        // A conflict must never silently retry an old form with a fresh revision.
        save.disabled = true;
      } finally {
        if (generation === version && owner === scope) busy = false;
      }
    }
    return Object.freeze({ open, cancel });
  }
  global.SessionSettings = Object.freeze({ create });
})(window);
