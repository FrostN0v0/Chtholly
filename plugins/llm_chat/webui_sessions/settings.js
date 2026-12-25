"use strict";

(function defineSessionSettings(global) {
  const modes = [
    ["directed", "仅点名回应", "点名、引用珂朵莉的回复或命中附加规则时回应。"],
    ["followup", "连续对话", "还允许同一成员在答复后最多 5 分钟内直接续聊，无需再次点名。"],
    ["ambient", "自然参与", "在连续对话的基础上，未被点名时也可视话题被动接话。"],
  ];

  function option(node, value, title) {
    const element = node("option", "", title);
    element.value = value;
    return element;
  }

  function field(node, title, control, className = "scope-setting") {
    const label = node("label", className, title);
    label.append(control);
    return label;
  }

  function create({ node, button, request, saved }) {
    let version = 0, scope = null, target = null, current = null, busy = false;
    let persona, participation, model, message, save, reload;
    function cancel() { ++version; scope = null; busy = false; current = null; }
    function triggerProbe() {
      const panel = node("details", "scope-trigger-probe");
      panel.append(node("summary", "", "试跑群聊规则"));
      panel.addEventListener("toggle", function mountProbe() {
        if (!panel.open) return;
        panel.removeEventListener("toggle", mountProbe);
        const fields = node("div", "scope-probe-fields");
        fields.append(node("p", "scope-probe-wide muted", "仅检查附加规则，不发送消息。"));
        const text = node("textarea"); text.rows = 2; text.maxLength = 2000; text.required = true;
        const sender = node("input"); sender.maxLength = 128; sender.placeholder = "试跑成员";
        const role = node("select");
        for (const [key, title] of [["member", "群成员"], ["operator", "管理员"], ["bot", "机器人"]]) {
          role.append(option(node, key, title));
        }
        fields.append(
          field(node, "消息", text, "scope-setting scope-probe-wide"),
          field(node, "发言人 ID（可选）", sender),
          field(node, "发言人类型", role),
        );
        const run = node("button", "", "试跑"); run.type = "button";
        const result = node("p", "muted"); result.setAttribute("role", "status");
        const actions = node("div", "actions scope-probe-wide");
        actions.append(run, result); fields.append(actions); panel.append(fields);
        sender.addEventListener("keydown", (event) => {
          if (event.key === "Enter" && !event.isComposing) { event.preventDefault(); run.click(); }
        });
        run.addEventListener("click", async () => {
          if (!scope || run.disabled || !text.reportValidity()) return;
          const generation = version, owner = scope;
          run.disabled = true; result.className = "muted"; result.textContent = "正在试跑…";
          try {
            const response = await request(`/scopes/${encodeURIComponent(owner.scope_ref)}/triggers/dry-run`, {
              method: "POST", body: JSON.stringify({
                text: text.value, user_id: sender.value.trim() || "试跑成员",
                is_operator: role.value === "operator", is_bot: role.value === "bot",
              }),
            });
            if (generation !== version || owner !== scope) return;
            const hit = response.item;
            result.textContent = hit.status === "matched" ? `命中：${hit.rule}` : hit.status === "cooldown"
              ? `冷却：${hit.rule}（${Math.ceil(hit.retry_after_seconds)} 秒）` : "未命中附加规则";
          } catch (error) {
            if (generation === version && owner === scope && error?.name !== "AbortError") {
              result.className = "error";
              result.textContent = error.message;
            }
          } finally { run.disabled = false; }
        });
      });
      return panel;
    }
    function render(item) {
      current = item;
      const heading = node("h3", "", "聊天设置");
      const fields = node("div", "scope-settings-fields");
      persona = node("select");
      for (const { key, name } of item.personas) persona.append(option(node, key, `${name}（${key}）`));
      persona.value = item.persona_key;
      fields.append(field(node, item.persona_inherited ? "角色（跟随默认）" : "角色", persona));
      target.replaceChildren(heading, fields);

      participation = null;
      if (item.channel_kind !== "direct") {
        const help = node("div", "scope-mode-help");
        help.id = "scope-mode-help";
        participation = node("select");
        participation.setAttribute("aria-describedby", help.id);
        for (const [key, title] of modes) participation.append(option(node, key, title));
        participation.value = item.participation;
        fields.append(field(node, "群聊参与方式", participation));
        const explanations = node("dl", "scope-modes");
        for (const [, title, description] of modes) explanations.append(node("dt", "", title), node("dd", "", description));
        const supplement = node("p", "muted", "处理中可以直接补充，不必重复点名。连续对话和自然参与模式下，引用群友正在处理的原消息可共同补充。");
        help.append(explanations, supplement); target.append(help);
      }
      model = node("select");
      const choices = item.model_options;
      const defaultModel = choices.find(entry => entry.name === item.model_default);
      const automatic = option(node, "", defaultModel ? `跟随默认 · ${defaultModel.label}` : "未配置默认模型");
      automatic.disabled = !defaultModel;
      model.append(automatic);
      for (const entry of choices) model.append(option(node, entry.name, entry.label));
      if (item.model_override && !choices.some(entry => entry.name === item.model_override)) {
        const stale = option(node, item.model_override, `原模型已移除 · 当前使用 ${item.model || "无"}`);
        stale.disabled = true;
        model.append(stale);
      }
      model.value = item.model_override;
      model.disabled = !choices.length;
      fields.append(field(node, "聊天模型", model, "scope-setting scope-setting-model"));

      message = node("p", "scope-settings-status muted"); message.setAttribute("role", "status");
      save = button("保存频道设置", submit, "primary");
      reload = button("重新读取", () => open(target, scope));
      const actions = node("div", "actions");
      actions.append(save, reload);
      target.append(actions, message);
      if (item.channel_kind === "text") target.append(triggerProbe());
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
      const payload = { participation: participation?.value ?? before.participation };
      if (persona.value !== before.persona_key) payload.persona_key = persona.value;
      if (model.value !== before.model_override) payload.model_override = model.value;
      const previousSave = save;
      const saveWasFocused = document.activeElement === previousSave;
      const shouldRestoreFocus = () => saveWasFocused && (document.activeElement === previousSave || document.activeElement === document.body);
      busy = true; save.disabled = true; message.className = "scope-settings-status muted"; message.textContent = "正在保存…";
      try {
        const result = await request(`/scopes/${encodeURIComponent(owner.scope_ref)}/settings`, {
          method: "PUT", headers: { "If-Match": before.etag }, body: JSON.stringify(payload),
        });
        if (generation !== version || owner !== scope) return;
        const restoreFocus = shouldRestoreFocus();
        render(result.item); message.textContent = "频道设置已保存。";
        if (restoreFocus) save.focus();
        try { await saved(owner, result.item, before); }
        catch (error) { if (generation === version) { message.className = "scope-settings-status error"; message.textContent = `设置已保存，但会话刷新失败：${error.message}`; } }
      } catch (error) {
        if (generation !== version || owner !== scope || error?.name === "AbortError") return;
        message.className = "scope-settings-status error";
        message.textContent = error.message;
        // A conflict must never silently retry an old form with a fresh revision.
        save.disabled = true;
        if (shouldRestoreFocus()) reload.focus();
      } finally {
        if (generation === version && owner === scope) busy = false;
      }
    }
    return Object.freeze({ open, cancel });
  }
  global.SessionSettings = Object.freeze({ create });
})(window);
