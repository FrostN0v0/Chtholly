"use strict";

const prefix = "/api/llm-chat/reviews";
const origin = new URL(document.URL).origin;
const embedded = parent !== window;
const pending = new Map();
const items = document.getElementById("items");
const filter = document.getElementById("filter");
const feedback = document.getElementById("feedback");
const more = document.getElementById("more");
const reload = document.getElementById("reload");
let ready = !embedded;
let nextOffset = null;
let requestRevision = 0;
const statusText = {
  pending: "等待审核", approved: "已批准", sending: "发送中", sent: "已发送", rejected: "已拒绝",
  expired: "已过期", interrupted: "已中断", unknown: "回执未知", cancelled: "已取消",
};

window.addEventListener("message", (event) => {
  if (!embedded || event.source !== parent || event.origin !== origin || !event.data) return;
  const message = event.data;
  if (message.type === "webui.ready") {
    ready = true;
    for (const entry of pending.values()) entry.send();
    return;
  }
  const entry = pending.get(message.id);
  if (!entry || !entry.sent) return;
  if (Object.hasOwn(message, "error")) entry.finish(new Error(String(message.error)));
  else if (Object.hasOwn(message, "result")) entry.finish(null, message.result);
});

async function api(path, body) {
  const method = body === undefined ? "GET" : "POST";
  const url = `${prefix}${path}`;
  let result;
  if (embedded) {
    result = await new Promise((resolve, reject) => {
      const id = crypto.randomUUID();
      const entry = {
        sent: false,
        send() {
          if (!ready || this.sent) return;
          this.sent = true;
          parent.postMessage({ id, method: "api", payload: { url, method, timeout: 10000,
            ...(body === undefined ? {} : { data: body, headers: { "Content-Type": "application/json" } }),
          } }, origin);
        },
        finish(error, value) {
          if (!pending.delete(id)) return;
          clearTimeout(timer);
          if (error) reject(error); else resolve(value);
        },
      };
      const timer = setTimeout(() => entry.finish(new Error("请求超时，请刷新审核状态。")), 15000);
      pending.set(id, entry);
      entry.send();
    });
  } else {
    const response = await fetch(url, {
      method, credentials: "same-origin", cache: "no-store",
      ...(body === undefined ? {} : { body: JSON.stringify(body), headers: { "Content-Type": "application/json" } }),
    });
    result = await response.json();
  }
  if (result?.success !== true) throw new Error(result?.message || result?.detail || "操作未完成，请刷新审核状态。");
  return result;
}

function text(tag, value) {
  const node = document.createElement(tag);
  node.textContent = value;
  return node;
}

function action(label, callback) {
  const button = text("button", label);
  button.type = "button";
  button.addEventListener("click", async () => {
    button.disabled = true;
    try { await callback(); }
    catch (error) { feedback.textContent = error.message; }
    finally { button.disabled = false; }
  });
  return button;
}

function render(item) {
  const card = document.createElement("article");
  const path = `/messages/${encodeURIComponent(item.ref)}`;
  card.append(text("h2", `群 ${item.channel} · ${item.platform}/${item.account} · ${statusText[item.status] ?? item.status}`));
  card.append(text("time", new Date(item.created_at).toLocaleString()));
  if (item.text) card.append(text("pre", item.text));
  if (item.replacement) card.append(text("p", "审核后文字："), text("pre", item.replacement));
  if (item.image_count && item.can_approve) {
    for (let index = 1; index <= item.image_count; index++) {
      const show = action(`查看图片 ${index}`, async () => {
        const { image } = await api(`${path}/images/${index}`);
        const view = document.createElement("img");
        view.alt = `待发图片 ${index}`;
        view.src = image;
        show.replaceWith(view);
      });
      card.append(show);
    }
  }
  if (!item.can_reject) return card;
  const controls = document.createElement("div");
  controls.className = "actions";
  const sendDecision = async (decision) => {
    for (const button of controls.querySelectorAll("button")) button.disabled = true;
    try {
      await api(`${path}/decision`, decision);
      await load(true);
      feedback.textContent = "审核决定已提交。";
    } finally {
      for (const button of controls.querySelectorAll("button")) button.disabled = false;
    }
  };
  if (item.can_approve) controls.append(action("通过", () => sendDecision({ action: "approve" })));
  controls.append(action("拒绝", () => sendDecision({ action: "reject" })));
  if (item.editable) {
    const replacement = document.createElement("textarea");
    replacement.setAttribute("aria-label", "替换为新的群聊消息文字，保留原图片");
    replacement.placeholder = "替换为新的群聊消息文字，保留原图片";
    replacement.maxLength = 4000;
    controls.append(action("修改文字并通过", async () => {
      if (!replacement.value.trim()) {
        replacement.focus();
        throw new Error("请填写替换文字。");
      }
      await sendDecision({ action: "modify", text: replacement.value });
    }));
    card.append(replacement);
  }
  card.append(controls);
  return card;
}

async function load(reset) {
  const version = ++requestRevision;
  const offset = reset ? 0 : nextOffset;
  if (offset === null) return;
  more.disabled = reload.disabled = true;
  feedback.textContent = "";
  try {
    const data = await api(`/messages?pending=${filter.value === "pending"}&offset=${offset}`);
    if (version !== requestRevision) return;
    if (reset) items.replaceChildren();
    items.append(...data.items.map(render));
    if (reset && !data.items.length) feedback.textContent = "没有审核记录。";
    nextOffset = data.next_offset;
    more.hidden = nextOffset === null;
  } catch (error) {
    if (version === requestRevision) feedback.textContent = error.message;
  } finally {
    if (version === requestRevision) more.disabled = reload.disabled = false;
  }
}

filter.addEventListener("change", () => load(true));
reload.addEventListener("click", () => load(true));
more.addEventListener("click", () => load(false));
load(true);
