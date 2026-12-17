"use strict";

(function defineSessionContent(global) {
  const FIELD_LABELS = Object.freeze({
    content: "\u5185\u5bb9",
    text: "\u6587\u672c",
    role: "\u89d2\u8272",
    speaker: "\u53d1\u8a00\u4eba",
    system: "\u7cfb\u7edf\u6307\u4ee4",
    messages: "\u6d88\u606f\u5217\u8868",
    message: "\u6d88\u606f",
    arguments: "\u53c2\u6570",
    args: "\u53c2\u6570",
    result: "\u7ed3\u679c",
    results: "\u7ed3\u679c",
    query: "\u67e5\u8be2",
    limit: "\u6570\u91cf\u4e0a\u9650",
    title: "\u6807\u9898",
    summary: "\u6458\u8981",
    segments: "\u6bb5\u843d",
    status: "\u72b6\u6001",
    name: "\u540d\u79f0",
    type: "\u7c7b\u578b",
    tool: "\u5de5\u5177",
    tool_name: "\u5de5\u5177\u540d\u79f0",
    id: "\u6807\u8bc6",
    timestamp: "\u65f6\u95f4",
    created_at: "\u521b\u5efa\u65f6\u95f4",
    updated_at: "\u66f4\u65b0\u65f6\u95f4",
    error: "\u9519\u8bef",
    code: "\u4ee3\u7801",
    language: "\u8bed\u8a00",
    prompt: "\u63d0\u793a\u8bcd",
    description: "\u8bf4\u660e",
    metadata: "\u5143\u6570\u636e",
    payload: "\u8d1f\u8f7d",
    data: "\u6570\u636e",
    value: "\u503c",
    source: "\u6765\u6e90",
    truncated: "\u5df2\u622a\u65ad",
    quotes: "\u5f15\u7528\u4e0a\u4e0b\u6587",
    mentions: "\u63d0\u53ca",
    metadata_ref: "\u5143\u6570\u636e\u5f15\u7528",
    model: "\u6a21\u578b",
    provider: "\u63d0\u4f9b\u65b9",
    input: "\u8f93\u5165",
    output: "\u8f93\u51fa",
    choices: "\u5019\u9009\u56de\u590d",
    finish_reason: "\u7ed3\u675f\u539f\u56e0",
    tool_calls: "\u5de5\u5177\u8c03\u7528",
    media: "\u5a92\u4f53",
    image: "\u56fe\u7247",
    url: "\u5730\u5740",
    context: "\u4e0a\u4e0b\u6587",
    history: "\u5386\u53f2",
    user: "\u7528\u6237",
    assistant: "\u52a9\u624b",
    request: "\u8bf7\u6c42",
    response: "\u54cd\u5e94",
    tokens: "Token \u7edf\u8ba1",
    input_tokens: "\u8f93\u5165 Token",
    output_tokens: "\u8f93\u51fa Token",
    total_tokens: "\u603b Token",
    finish: "\u7ed3\u675f",
  });
  const ROLE_LABELS = Object.freeze({
    assistant: "\u52a9\u624b",
    user: "\u7528\u6237",
    tool: "\u5de5\u5177",
    system: "\u7cfb\u7edf",
    developer: "开发者指令",
    participant: "\u53c2\u4e0e\u8005",
    unknown: "\u672a\u77e5",
    text: "\u6587\u672c",
    mention: "\u63d0\u53ca",
    image: "\u56fe\u7247",
  });
  const MAX_INLINE_NODES = 220;
  function roleLabel(value) {
    const key = String(value ?? "").toLowerCase();
    return Object.hasOwn(ROLE_LABELS, key) ? ROLE_LABELS[key] : displayScalar(value);
  }

  const TEXT_FIELDS = new Set([
    "content", "text", "system", "result", "prompt", "description", "error",
  ]);
  const JSON_WRAPPERS = new Set(["data", "payload", "value", "body", "result", "response", "message"]);
  const MAX_DEPTH = 8;
  const MAX_NODES = 360;
  const MAX_ARRAY_ITEMS = 80;
  const MAX_OBJECT_FIELDS = 80;
  const MAX_TEXT_CHARS = 20000;
  const MAX_MARKDOWN_CHARS = 240000;
  const MAX_MARKDOWN_LINES = 700;

  function create(tag, className, text) {
    const item = document.createElement(tag);
    if (className) item.className = className;
    if (text !== undefined && text !== null) item.textContent = String(text);
    return item;
  }

  function append(parent, ...children) {
    for (const child of children) if (child) parent.append(child);
    return parent;
  }

  function isObject(value) {
    return value !== null && typeof value === "object";
  }

  function isPlainObject(value) {
    return isObject(value) && !Array.isArray(value);
  }

  function displayScalar(value) {
    if (value === null) return "\u7a7a\u503c";
    if (value === undefined) return "\u672a\u8bb0\u5f55";
    if (typeof value === "boolean") return value ? "\u662f" : "\u5426";
    if (typeof value === "number") return Number.isFinite(value) ? String(value) : "\u975e\u6709\u9650\u6570\u503c";
    if (typeof value === "bigint") return String(value);
    return String(value);
  }

  function fieldLabel(key) {
    return Object.hasOwn(FIELD_LABELS, key) ? FIELD_LABELS[key] : String(key);
  }

  function shortText(value, limit = 120) {
    const text = displayScalar(value).replace(/\s+/g, " ").trim();
    return text.length > limit ? `${text.slice(0, limit)}\u2026` : text;
  }

  function exactSerialize(value) {
    try {
      const serialized = JSON.stringify(value, null, 2);
      return serialized === undefined ? displayScalar(value) : serialized;
    } catch (_) {
      return displayScalar(value);
    }
  }


  function parseCompleteJson(value) {
    if (typeof value !== "string") return value;
    const source = value.trim();
    if (!source || source.length > MAX_TEXT_CHARS * 8) return value;
    const first = source[0];
    const last = source[source.length - 1];
    if (!((first === "{" && last === "}") || (first === "[" && last === "]") || (first === '"' && last === '"'))) return value;
    try {
      const parsed = JSON.parse(source);
      if (typeof parsed === "string" && parsed !== value) return parseCompleteJson(parsed);
      return parsed;
    } catch (_) {
      return value;
    }
  }

  function unwrapJson(value, rounds = 0) {
    if (rounds >= 3 || !isPlainObject(value)) return value;
    const keys = Object.keys(value);
    if (keys.length !== 1) return value;
    const wrapper = keys[0];
    if (!JSON_WRAPPERS.has(wrapper)) return value;
    const candidate = parseCompleteJson(value[wrapper]);
    if (candidate === value[wrapper] && !isObject(candidate)) return value;
    return unwrapJson(candidate, rounds + 1);
  }

  function prepareValue(value) {
    let prepared = parseCompleteJson(value);
    if (isObject(prepared)) prepared = unwrapJson(prepared);
    return prepared;
  }

  function defer(details, render) {
    let rendered = false;
    details._sessionExpand = () => {
      if (!details.open || rendered) return;
      rendered = true;
      render();
    };
    details.addEventListener("toggle", details._sessionExpand);
  }

  function createRemainder(value, label = "\u5269\u4f59\u6570\u636e", note = "\u5df2\u6298\u53e0\uff0c\u6253\u5f00\u540e\u67e5\u770b\u4fdd\u7559\u6570\u636e") {
    const details = create("details", "content-remainder");
    const summary = create("summary", "content-remainder-summary", `${label} \u00b7 ${note}`);
    const pre = create("pre", "content-code");
    let loaded = false;
    details.addEventListener("toggle", () => {
      if (details.open && !loaded) {
        pre.textContent = exactSerialize(value);
        loaded = true;
      }
    });
    details.append(summary, pre);
    return details;
  }

  function createBudget() {
    return { nodes: 0 };
  }

  function spend(budget) {
    budget.nodes += 1;
    return budget.nodes <= MAX_NODES;
  }

  function plainText(text, className = "content-plain") {
    const source = String(text ?? "");
    if (source.length <= MAX_TEXT_CHARS) return create("span", className, source);
    const details = create("details", "content-remainder");
    details.append(
      create("summary", "content-remainder-summary", `\u6587\u672c\u8f83\u957f\uff08${source.length.toLocaleString()} \u5b57\u7b26\uff09\uff0c\u70b9\u51fb\u5c55\u5f00`),
      create("pre", "content-code", source),
    );
    return details;
  }

  function appendInlineText(parent, text, inlineState) {
    const slots = inlineState?.imageSlots;
    if (!slots) { parent.append(document.createTextNode(text)); return; }
    const pattern = /(?<!\\)\[(Image|图片(?:\s*[1-9]\d*)?|引用(?:自当前 Bot 的|自其他成员的|自来源未知消息的)?图片)(?:([:：])([^\]\n]*))?\]/g;
    let cursor = 0;
    let match;
    while ((match = pattern.exec(text))) {
      if (inlineState.nodes >= MAX_INLINE_NODES) break;
      inlineState.nodes += 1;
      if (match.index > cursor) parent.append(document.createTextNode(text.slice(cursor, match.index)));
      const element = create("span", "content-image-marker", match[0]);
      const numbered = match[1].match(/^图片\s*([1-9]\d*)$/);
      slots.push({
        element,
        index: numbered ? Number(numbered[1]) : null,
        placeholder: !match[2] || (!numbered && match[2] === ":" && [" pixels provided", " content unobserved", " unavailable; content unobserved"].includes(match[3])),
      });
      parent.append(element);
      cursor = match.index + match[0].length;
    }
    if (cursor < text.length) parent.append(document.createTextNode(text.slice(cursor)));
  }

  function appendInline(parent, source, inlineState) {
    const text = String(source ?? "");
    const pattern = /(\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)|https?:\/\/[^\s<>]+|`[^`\n]+`|\*\*[^*\n]+\*\*|__[^_\n]+__|(?<![\w])\*[^*\n]+\*(?!\*)|(?<![\w])_[^_\n]+_(?!\w))/g;
    let cursor = 0;
    let match;
    while ((match = pattern.exec(text))) {
      if (inlineState && inlineState.nodes >= MAX_INLINE_NODES) {
        parent.append(createRemainder(text.slice(cursor), "\u5269\u4f59\u5185\u8054\u6587\u672c"));
        return;
      }
      if (inlineState) inlineState.nodes += 1;
      if (match.index > cursor) appendInlineText(parent, text.slice(cursor, match.index), inlineState);
      const token = match[0];
      if (token.startsWith("[")) {
        const link = create("a", "content-link", match[2]);
        link.href = match[3];
        link.target = "_blank";
        link.rel = "noreferrer noopener";
        link.referrerPolicy = "no-referrer";
        parent.append(link);
      } else if (token.startsWith("http://") || token.startsWith("https://")) {
        const trailing = token.match(/[.,!?;:)]*$/)?.[0] || "";
        const href = trailing ? token.slice(0, -trailing.length) : token;
        const link = create("a", "content-link", href);
        link.href = href;
        link.target = "_blank";
        link.rel = "noreferrer noopener";
        link.referrerPolicy = "no-referrer";
        parent.append(link, document.createTextNode(trailing));
      } else if (token.startsWith("`")) {
        parent.append(create("code", "content-inline-code", token.slice(1, -1)));
      } else if (token.startsWith("**") || token.startsWith("__")) {
        parent.append(create("strong", "content-strong", token.slice(2, -2)));
      } else {
        parent.append(create("em", "content-emphasis", token.slice(1, -1)));
      }
      cursor = match.index + token.length;
    }
    if (cursor < text.length) appendInlineText(parent, text.slice(cursor), inlineState);
  }

  async function copyText(text) {
    if (global.navigator?.clipboard?.writeText) {
      try { await global.navigator.clipboard.writeText(text); return; }
      catch { /* Opaque frames may deny the asynchronous clipboard API. */ }
    }
    const focused = document.activeElement;
    const selection = document.getSelection();
    const ranges = selection ? Array.from({ length: selection.rangeCount }, (_, index) => selection.getRangeAt(index).cloneRange()) : [];
    const field = create("textarea", "content-clipboard");
    field.value = text;
    field.tabIndex = -1;
    field.setAttribute("aria-hidden", "true");
    (focused?.closest("dialog") || document.body).append(field);
    try {
      field.select();
      if (!document.execCommand("copy")) throw new Error("Clipboard unavailable");
    } finally {
      field.remove();
      focused?.focus({ preventScroll: true });
      if (selection) {
        selection.removeAllRanges();
        for (const range of ranges) selection.addRange(range);
      }
    }
  }

  function renderCodeBlock(code, language) {
    const block = create("div", "content-code-block");
    const head = create("div", "content-code-head");
    const caption = create("span", "content-code-language", language || "\u4ee3\u7801");
    const copy = create("button", "content-copy-button", "\u590d\u5236");
    copy.type = "button";
    copy.addEventListener("click", () => {
      const done = () => {
        copy.textContent = "\u5df2\u590d\u5236";
        setTimeout(() => { copy.textContent = "\u590d\u5236"; }, 1200);
      };
      copyText(code).then(done, () => { copy.textContent = "\u590d\u5236\u5931\u8d25"; });
    });
    append(head, caption, copy);
    const pre = create("pre", "content-code");
    pre.append(create("code", "content-code-text", code));
    append(block, head, pre);
    return block;
  }

  function splitTableRow(line) {
    let source = line.trim();
    if (source.startsWith("|")) source = source.slice(1);
    if (source.endsWith("|")) source = source.slice(0, -1);
    return source.split("|").map((cell) => cell.trim());
  }

  function isTableSeparator(line) {
    return /^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$/.test(line);
  }

  function renderTable(lines, inlineState) {
    const table = create("table", "content-table");
    const head = create("thead");
    const body = create("tbody");
    const columns = splitTableRow(lines[0]);
    const headRow = create("tr");
    for (const cell of columns) {
      const th = create("th");
      appendInline(th, cell, inlineState);
      headRow.append(th);
    }
    head.append(headRow);
    for (const line of lines.slice(2, 102)) {
      const row = create("tr");
      const cells = splitTableRow(line);
      for (let index = 0; index < columns.length; index += 1) {
        const td = create("td");
        appendInline(td, cells[index] ?? "", inlineState);
        row.append(td);
      }
      body.append(row);
    }
    table.append(head, body);
    const wrap = create("div", "content-table-wrap");
    wrap.append(table);
    if (lines.length > 102) wrap.append(createRemainder(lines.slice(102).join("\n"), "\u8868\u683c\u4f59\u4f59\u884c"));
    return wrap;
  }

  function markdown(text, imageSlots = null, inlineReading = false) {
    const source = String(text ?? "");
    const root = create("div", "content-markdown");
    if (!source) {
      root.append(create("p", "content-empty", "\u65e0\u5185\u5bb9"));
      return root;
    }
    const allLines = source.replace(/\r\n?/g, "\n").split("\n");
    const oversized = source.length > MAX_MARKDOWN_CHARS || allLines.length > MAX_MARKDOWN_LINES;
    let lines = allLines;
    let remainder = "";
    if (oversized) {
      let prefixEnd = Math.min(source.length, 30000);
      const newline = source.lastIndexOf("\n", prefixEnd);
      if (newline > 0) prefixEnd = newline;
      lines = source.slice(0, prefixEnd).split("\n");
      remainder = source.slice(prefixEnd).replace(/^\n/, "");
    }
    const inlineState = { nodes: 0, imageSlots };
    let index = 0;
    const nativeHeading = /^\s*\u3010([^\u3011\n]{1,60})\u3011\s*$/;
    const isBlockStart = (line, next) => /^(?:\s{0,3}#{1,6}\s+|\s*```|\s*>|\s*[-*+]\s+|\s*\d+[.)]\s+)/.test(line) || nativeHeading.test(line) || (line.includes("|") && next && isTableSeparator(next));
    while (index < lines.length) {
      const line = lines[index];
      if (!line.trim()) { index += 1; continue; }
      const fence = line.match(/^\s*```\s*([\w.+-]*)\s*$/);
      if (fence) {
        const codeLines = [];
        index += 1;
        while (index < lines.length && !/^\s*```\s*$/.test(lines[index])) codeLines.push(lines[index++]);
        if (index < lines.length) index += 1;
        root.append(renderCodeBlock(codeLines.join("\n"), fence[1]));
        continue;
      }
      const nativeSection = line.match(nativeHeading);
      if (nativeSection) {
        root.append(create("h2", "content-heading", nativeSection[1]));
        index += 1;
        continue;
      }
      const heading = line.match(/^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$/);
      if (heading) {
        const title = create(`h${heading[1].length}`, "content-heading");
        appendInline(title, heading[2], inlineState);
        root.append(title);
        index += 1;
        continue;
      }
      if (line.includes("|") && lines[index + 1] && isTableSeparator(lines[index + 1])) {
        const tableLines = [line, lines[index + 1]];
        index += 2;
        while (index < lines.length && lines[index].includes("|") && lines[index].trim()) tableLines.push(lines[index++]);
        root.append(renderTable(tableLines, inlineState));
        continue;
      }
      if (/^\s*[-*+]\s+/.test(line) || /^\s*\d+[.)]\s+/.test(line)) {
        const ordered = /^\s*\d+[.)]\s+/.test(line);
        const list = create(ordered ? "ol" : "ul", "content-list");
        while (index < lines.length) {
          const pattern = ordered ? /^\s*\d+[.)]\s+(.*)$/ : /^\s*[-*+]\s+(.*)$/;
          const itemMatch = lines[index].match(pattern);
          if (!itemMatch) break;
          const item = create("li", "content-list-item");
          appendInline(item, itemMatch[1], inlineState);
          list.append(item);
          index += 1;
        }
        root.append(list);
        continue;
      }
      if (/^\s*>/.test(line)) {
        const quote = create("blockquote", "content-markdown-quote");
        const quoteLines = [];
        while (index < lines.length && /^\s*>/.test(lines[index])) quoteLines.push(lines[index++].replace(/^\s*> ?/, ""));
        const body = create("div", "content-quote-body");
        appendInline(body, quoteLines.join("\n"), inlineState);
        quote.append(body);
        root.append(quote);
        continue;
      }
      const paragraphLines = [line];
      index += 1;
      while (index < lines.length && lines[index].trim() && !isBlockStart(lines[index], lines[index + 1])) paragraphLines.push(lines[index++]);
      const paragraph = create("p", "content-paragraph");
      appendInline(paragraph, paragraphLines.join("\n"), inlineState);
      root.append(paragraph);
    }
    if (remainder && inlineReading) {
      const text = create("p", "content-readable-remainder");
      appendInlineText(text, remainder, inlineState);
      root.append(text);
    } else if (remainder) root.append(createRemainder(remainder, "\u957f\u6587\u672c\u5269\u4f59\u5185\u5bb9", "\u9996\u5c4f\u4ec5\u5c55\u793a\u6709\u9650\u524d\u7f00"));
    return root;
  }

  function renderFieldValue(key, value, budget, depth) {
    const prepared = prepareValue(value);
    if (typeof prepared === "string" && TEXT_FIELDS.has(key)) return markdown(prepared);
    return renderPrepared(prepared, budget, depth, key);
  }

  function renderModelMessage(value, budget, depth) {
    const card = create("article", "content-model-message");
    const header = create("div", "content-model-message-head");
    append(header, create("span", "content-role", roleLabel(value.role)));
    if (value.name) append(header, create("span", "content-speaker", displayScalar(value.name)));
    card.append(header);
    if (Object.hasOwn(value, "content")) {
      const body = create("div", "content-model-message-content");
      body.append(renderFieldValue("content", value.content, budget, depth + 1));
      card.append(body);
    }
    for (const key of Object.keys(value)) {
      if (key === "role" || key === "name" || key === "content") continue;
      card.append(renderField(key, value[key], budget, depth + 1));
    }
    return card;
  }

  function renderToolCall(value, budget, depth) {
    const card = create("article", "content-tool-call");
    const header = create("div", "content-tool-head");
    append(header, create("span", "content-tool-label", "\u5de5\u5177"), create("strong", "content-tool-name", value.name || value.tool_name || "\u672a\u547d\u540d"));
    card.append(header);
    const argumentKey = Object.hasOwn(value, "arguments") ? "arguments" : "args";
    if (Object.hasOwn(value, argumentKey)) card.append(renderField(argumentKey, value[argumentKey], budget, depth + 1));
    if (Object.hasOwn(value, "result")) card.append(renderField("result", value.result, budget, depth + 1));
    for (const key of Object.keys(value)) {
      if (["name", "tool_name", "arguments", "args", "result"].includes(key)) continue;
      card.append(renderField(key, value[key], budget, depth + 1));
    }
    return card;
  }

  function renderSegments(value, budget, depth) {
    const card = create("section", "content-segments-card");
    card.append(create("h4", "content-card-title", "\u5185\u5bb9\u6bb5\u843d"));
    const list = create("div", "content-segments");
    const limit = Math.min(value.length, MAX_ARRAY_ITEMS);
    let remainderAdded = false;
    for (let index = 0; index < limit; index += 1) {
      if (!spend(budget)) {
        list.append(createRemainder(value.slice(index), "\u5269\u4f59\u6bb5\u843d"));
        remainderAdded = true;
        break;
      }
      const segment = value[index];
      const item = create("article", "content-segment");
      if (isPlainObject(segment)) {
        const type = segment.type || segment.kind || `#${index + 1}`;
        item.append(create("div", "content-segment-type", roleLabel(type)));
        const body = create("div", "content-segment-body");
        for (const key of Object.keys(segment)) {
          if (key === "type" || key === "kind") continue;
          body.append(renderField(key, segment[key], budget, depth + 1));
        }
        item.append(body);
      } else item.append(renderPrepared(segment, budget, depth + 1, "segment"));
      list.append(item);
    }
    if (value.length > limit && !remainderAdded) list.append(createRemainder(value.slice(limit), "\u5269\u4f59\u6bb5\u843d"));
    card.append(list);
    return card;
  }

  function renderField(key, value, budget, depth) {
    const field = create("div", "content-field");
    const label = create("dt", "content-field-label", fieldLabel(key));
    const body = create("dd", "content-field-value");
    body.append(renderFieldValue(key, value, budget, depth));
    field.append(label, body);
    return field;
  }

  function renderPrepared(value, budget, depth, key = "") {
    if (!spend(budget)) return createRemainder(value, "\u5df2\u8fbe\u5230\u5c55\u793a\u4e0a\u9650");
    if (depth > MAX_DEPTH) return createRemainder(value, "\u5d4c\u5957\u5c42\u7ea7\u8f83\u6df1");
    if (value === null || value === undefined || typeof value !== "object") return typeof value === "string" && (key === "" || TEXT_FIELDS.has(key)) ? markdown(value) : plainText(displayScalar(value));
    if (Array.isArray(value)) {
      if (key === "segments") return renderSegments(value, budget, depth);
      const card = create("section", "content-array-card");
      card.append(create("h4", "content-card-title", `${fieldLabel(key || "value")} \u00b7 ${value.length} \u9879`));
      const list = create("div", "content-array-items");
      const limit = Math.min(value.length, MAX_ARRAY_ITEMS);
      let remainderAdded = false;
      for (let index = 0; index < limit; index += 1) {
        if (!spend(budget)) {
          list.append(createRemainder(value.slice(index), "\u5269\u4f59\u6570\u7ec4\u9879"));
          remainderAdded = true;
          break;
        }
        const item = create("article", "content-array-item");
        item.append(create("span", "content-array-index", `#${index + 1}`));
        item.append(renderPrepared(value[index], budget, depth + 1, "item"));
        list.append(item);
      }
      if (value.length > limit && !remainderAdded) list.append(createRemainder(value.slice(limit), "\u5269\u4f59\u6570\u7ec4\u9879"));
      card.append(list);
      return card;
    }
    if (isPlainObject(value)) {
      if (typeof value.role === "string" && Object.hasOwn(value, "content")) return renderModelMessage(value, budget, depth);
      if ((typeof value.name === "string" || typeof value.tool_name === "string") && (Object.hasOwn(value, "arguments") || Object.hasOwn(value, "args"))) return renderToolCall(value, budget, depth);
      const card = create("section", "content-object-card");
      const title = key ? create("h4", "content-card-title", fieldLabel(key)) : null;
      if (title) card.append(title);
      const fields = create("dl", "content-fields");
      const keys = Object.keys(value);
      const limit = Math.min(keys.length, MAX_OBJECT_FIELDS);
      let remainderAdded = false;
      for (let index = 0; index < limit; index += 1) {
        if (!spend(budget)) {
          fields.append(createRemainder(Object.fromEntries(keys.slice(index).map((name) => [name, value[name]])), "\u5269\u4f59\u5b57\u6bb5"));
          remainderAdded = true;
          break;
        }
        fields.append(renderField(keys[index], value[keys[index]], budget, depth + 1));
      }
      if (keys.length > limit && !remainderAdded) fields.append(createRemainder(Object.fromEntries(keys.slice(limit).map((name) => [name, value[name]])), "\u5269\u4f59\u5b57\u6bb5"));
      card.append(fields);
      return card;
    }
    return plainText(displayScalar(value));
  }

  function value(value) {
    const root = create("div", "content-value");
    const budget = createBudget();
    root.append(renderPrepared(prepareValue(value), budget, 0));
    return root;
  }

  const INVOCATION_METADATA = new Set([
    "request_id", "request_event_ref", "response_event_ref", "event_ref", "execution_ref",
    "call_event_ref", "result_event_ref", "tool_call_id", "call_id", "attempt", "capture_status",
    "arguments_capture_status", "result_capture_status", "usage", "usage_details", "token_usage",
    "input_tokens", "output_tokens", "total_tokens", "prompt_tokens", "completion_tokens",
    "metadata", "metadata_ref", "provider", "provider_data", "response_headers", "headers",
    "b64_json", "base64", "image_base64", "audio_base64",
  ]);

  const PREVIEW_PRIVATE = new Set(["messages", "input_display", "system", "developer", "request", "prompt", "provider_request", "request_body", "image_url"]);

  function compactPreview(value) {
    const trim = (text, limit = 220) => {
      const compact = text.replace(/\s+/g, " ").trim();
      return compact.length > limit ? `${compact.slice(0, limit).trimEnd()}…` : compact;
    };
    const compact = (part, depth) => {
      if (part == null) return "";
      if (typeof part === "string") return /^\s*data:/i.test(part) ? "[媒体]" : trim(part);
      if (!isObject(part)) return String(part);
      if (depth >= 3) return "…";
      if (Array.isArray(part)) {
        if (!part.length) return "[]";
        const items = part.slice(0, 4).map((entry) => compact(entry, depth + 1)).filter(Boolean);
        if (part.length > 4) items.push("…");
        return trim(items.join(" · "));
      }
      if (["system", "developer"].includes(part.role)) return "";
      if (["text", "output_text", "input_text"].includes(part.type) && typeof part.text === "string") return compact(part.text, depth + 1);
      if (["image", "image_url", "input_image", "audio", "input_audio", "video"].includes(part.type)) return "[媒体]";
      const keys = Object.keys(part);
      if (!keys.length) return "{}";
      const visible = keys.filter((key) => !PREVIEW_PRIVATE.has(key) && !INVOCATION_METADATA.has(key));
      const fields = visible.slice(0, 5).map((key) => {
        const text = compact(part[key], depth + 1);
        return text ? `${trim(key, 32)}: ${text}` : "";
      }).filter(Boolean);
      if (visible.length > 5) fields.push("…");
      return trim(fields.join(" · "));
    };
    return compact(parseCompleteJson(value), 0);
  }

  function callPreviewValue(display, fallback) {
    return display?.kind === "value" ? display.value ?? fallback : display ?? fallback;
  }

  function modelPreview(call, deliveries) {
    const display = call.output_display;
    const value = parseCompleteJson(display?.kind === "messages" ? display.items : callPreviewValue(display, call.output_preview));
    let matched = false;
    const visible = (text) => {
      if (text === "[END_OF_RESPONSE]") return null;
      if (typeof text === "string" && call.output_kind !== "error" && !display?.truncated && deliveries.includes(text)) {
        matched = true; return null;
      }
      return text;
    };
    const messages = Array.isArray(value) && value.length && value.every((item) => typeof item?.role === "string") ? value
      : Array.isArray(value?.messages) ? value.messages : typeof value?.role === "string" ? [value] : null;
    const output = messages ? messages.filter((message) => message?.role === "assistant").map((message) => visible(message.content)).filter((part) => part != null)
      : visible(value && typeof value === "object" && Object.hasOwn(value, "content") ? value.content : value);
    return { text: Array.isArray(output) && !output.length ? "" : compactPreview(output), matched };
  }

  function invocationNotice(text) {
    return create("p", "invocation-note", text);
  }

  function invocationBody(value, budget, depth = 0, structuredUser = false) {
    const prepared = parseCompleteJson(value);
    if (!spend(budget) || depth > MAX_DEPTH) return invocationNotice("内容较多，已达到本次阅读上限。");
    if (typeof prepared === "string") {
      if (/^data:[^,]*;base64,/i.test(prepared)) return invocationNotice("媒体内容不以内联编码展示。");
      return markdown(prepared);
    }
    if (!isObject(prepared)) return plainText(displayScalar(prepared));
    if (Array.isArray(prepared)) {
      const list = create("div", "invocation-values");
      for (const [index, part] of prepared.slice(0, MAX_ARRAY_ITEMS).entries()) {
        const item = create("div", "invocation-value");
        item.dataset.recordKey = `value:${index}`;
        item.append(invocationBody(part, budget, depth + 1)); list.append(item);
        if (budget.nodes >= MAX_NODES) break;
      }
      if (prepared.length > MAX_ARRAY_ITEMS || budget.nodes >= MAX_NODES) list.append(invocationNotice("仅展示本次阅读范围内的内容。"));
      return list;
    }
    if (["image", "image_url", "input_image", "audio", "input_audio", "video"].includes(prepared.type)) {
      return invocationNotice(prepared.type.includes("image") ? "图片输入（原图不在请求内容中加载）" : "媒体输入（不加载原始协议内容）");
    }
    if (["text", "input_text", "output_text"].includes(prepared.type) && typeof prepared.text === "string") return markdown(prepared.text);
    if (typeof prepared.role === "string") return invocationMessages([prepared], budget, depth + 1);
    if (prepared.function && isPlainObject(prepared.function)) return invocationBody(prepared.function, budget, depth + 1);
    if (typeof prepared.content === "string" && (structuredUser || prepared.speaker || prepared.mentioned_participants)) {
      return message({
        content: prepared.content,
        speaker: typeof prepared.speaker === "string" ? prepared.speaker : null,
        mentions: Array.isArray(prepared.mentioned_participants) ? prepared.mentioned_participants.map((item) => ({ name: item?.display_name })) : [],
      });
    }
    const fields = create("dl", "invocation-fields");
    const toolInvocation = (prepared.name || prepared.tool_name) && (Object.hasOwn(prepared, "arguments") || Object.hasOwn(prepared, "args"));
    const keys = Object.keys(prepared).filter((key) => !INVOCATION_METADATA.has(key) && !(toolInvocation && ["id", "type"].includes(key)));
    for (const key of keys.slice(0, MAX_OBJECT_FIELDS)) {
      const field = create("div", "invocation-field");
      field.append(create("dt", "invocation-field-label", fieldLabel(key)));
      const body = create("dd", "invocation-field-value");
      body.append(invocationBody(prepared[key], budget, depth + 1)); field.append(body); fields.append(field);
      if (budget.nodes >= MAX_NODES) break;
    }
    if (keys.length > MAX_OBJECT_FIELDS || budget.nodes >= MAX_NODES) fields.append(invocationNotice("仅展示本次阅读范围内的字段。"));
    if (!keys.length) fields.append(invocationNotice("没有可展示的正文内容。"));
    return fields;
  }

  function invocationMessages(messages, budget, depth = 0) {
    const list = create("div", "invocation-messages");
    for (const [index, record] of messages.slice(0, MAX_ARRAY_ITEMS).entries()) {
      if (!spend(budget)) { list.append(invocationNotice("仅展示本次阅读范围内的消息。")); break; }
      if (!isPlainObject(record) || typeof record.role !== "string") {
        list.append(invocationBody(record, budget, depth + 1)); continue;
      }
      const system = record.role === "system" || record.role === "developer";
      const item = create(system ? "details" : "article", "invocation-message");
      item.dataset.recordKey = `message:${index}`;
      if (system) item.dataset.detailKey = `system-message-${index}`;
      const title = record.contribution === true ? [record.name, inputKindLabel("contribution")].filter(Boolean).join(" · ")
        : [roleLabel(record.role), record.name].filter(Boolean).join(" · ");
      item.append(create(system ? "summary" : "header", "invocation-message-role", title));
      const render = () => {
        if (Object.hasOwn(record, "content") && record.content !== null) {
          const body = create("div", "invocation-body");
          body.append(record.contribution === true && typeof record.content === "string" ? markdown(record.content)
            : invocationBody(record.content, budget, depth + 1, record.role === "user"));
          item.append(body);
        }
        if (record.tool_calls?.length) item.append(invocationNotice("工具调用"), invocationBody(record.tool_calls.map((call) => call.function || call), budget, depth + 1));
      };
      if (system) defer(item, render); else render();
      list.append(item);
    }
    if (messages.length > MAX_ARRAY_ITEMS) list.append(invocationNotice("仅展示前 80 条消息。"));
    return list;
  }

  function invocation(value, mode = "result") {
    const root = create("div", "content-value invocation-content");
    const prepared = parseCompleteJson(value);
    const budget = createBudget();
    if (mode === "model") {
      const messages = Array.isArray(prepared) && prepared.every((item) => typeof item?.role === "string") ? prepared
        : Array.isArray(prepared?.messages) ? prepared.messages
          : typeof prepared?.role === "string" ? [prepared]
            : Array.isArray(prepared?.choices) ? prepared.choices.map((choice) => choice.message || choice.delta).filter(Boolean) : null;
      if (messages) root.append(invocationMessages(messages, budget));
      else if (isPlainObject(prepared)) {
        const keys = ["error", "refusal", "content", "text", "tool_calls"].filter((key) => prepared[key] != null);
        if (keys.length) for (const key of keys) {
          const body = invocationBody(prepared[key], budget);
          if (key === "error") body.classList.add("invocation-error");
          root.append(body);
        }
        else root.append(invocationNotice("没有可展示的模型正文。"));
      } else root.append(invocationBody(prepared, budget));
    } else root.append(invocationBody(prepared, budget));
    return root;
  }

  function speakerName(value) {
    return typeof value === "string" ? value : typeof value?.name === "string" ? value.name : "";
  }

  function inputKindLabel(kind) {
    return kind === "supplement" ? "补充" : kind === "contribution" ? "协作发言" : "";
  }

  function messageRole(record, fallback = "unknown") {
    const role = record?.speaker?.role || record?.role || record?.speaker_role;
    return typeof role === "string" && role !== "unknown" ? role : fallback;
  }

  function messageClass(role) {
    return role === "assistant" ? "message-right message-bot"
      : ["system", "developer", "tool"].includes(role) ? "message-left message-system"
        : ["user", "participant"].includes(role) ? "message-left message-participant" : "message-left message-unknown";
  }

  function avatar(speaker, role) {
    const name = typeof speaker === "string" ? speaker : "";
    const item = create("span", "message-avatar", Array.from(name.trim())[0]?.toLocaleUpperCase() || "?");
    item.setAttribute("aria-hidden", "true");
    let tone = 0;
    for (const character of name) tone = (tone * 31 + character.codePointAt(0)) >>> 0;
    item.dataset.tone = String(tone % 4);
    item.dataset.role = role || "unknown";
    return item;
  }

  function quote(record, options, depth = 0, legacy = false, preview = create("blockquote", "message-reply-preview message-inline-quote")) {
    const speaker = speakerName(record?.speaker);
    const heading = create("header", "message-reply-speaker", speaker ? `${legacy ? "引用" : "回复"} ${speaker}` : legacy ? "引用消息" : "回复的消息");
    preview.replaceChildren(heading);
    if (record?.deleted) preview.append(create("p", "muted", "已删除"));
    else if (depth < MAX_DEPTH && record?.content_available !== false) {
      const body = message({ ...record, speaker: null, truncated: record?.truncated || record?.content_truncated }, options, depth + 1);
      preview.append(body);
    }
    return preview;
  }

  function replyPreview(record, legacy, options, depth) {
    if (options.inlineReading) {
      const preview = quote(record, options, depth, legacy);
      preview.dataset.recordKey = "reply-target";
      return preview;
    }
    const preview = create("details", "message-reply-preview");
    preview.dataset.recordKey = "reply-target";
    preview.dataset.detailKey = "reply-target";
    const speaker = speakerName(record?.speaker) || "\u53d1\u8a00\u4eba\u672a\u8bb0\u5f55";
    const summary = create("summary", "message-reply-summary");
    summary.append(create("span", "message-reply-speaker", `${legacy ? "\u5f15\u7528" : "\u56de\u590d"} ${speaker}`));
    const excerpt = record?.content || (record?.image_count || record?.images?.length ? "[\u56fe\u7247]" : record?.forwarded_messages?.length ? "[\u804a\u5929\u8bb0\u5f55]" : "\u5185\u5bb9\u672a\u8bb0\u5f55");
    summary.append(create("span", "message-reply-text", shortText(excerpt, 100)));
    const body = create("div", "message-reply-body");
    defer(preview, () => {
      if (depth < MAX_DEPTH) body.append(message({ ...record, speaker: null }, options, depth + 1));
    });
    preview.append(summary, body);
    return preview;
  }

  function forwardCard(records, options, depth) {
    const inline = options.inlineReading;
    const card = create(inline ? "section" : "details", inline ? "message-forward message-forward-inline" : "message-forward");
    card.dataset.detailKey = "forwarded-messages";
    const summary = create(inline ? "header" : "summary", "message-forward-summary");
    summary.append(create("strong", "message-forward-title", "\u804a\u5929\u8bb0\u5f55"), create("span", "message-forward-count", `${records.length} \u6761`));
    if (!inline) {
      const preview = create("span", "message-forward-preview");
      for (const record of records.slice(0, 3)) {
        const name = speakerName(record?.speaker);
        const speaker = name ? `${name}\uff1a` : "";
        const text = record?.content || (record?.image_count || record?.images?.length ? "[\u56fe\u7247]" : record?.forwarded_messages?.length ? "[\u804a\u5929\u8bb0\u5f55]" : "\u5185\u5bb9\u672a\u8bb0\u5f55");
        preview.append(create("span", "", `${speaker}${shortText(text, 90)}`));
      }
      summary.append(preview);
    }
    const body = create("div", "message-forward-body");
    const show = () => {
      if (depth >= MAX_DEPTH) return;
      let offset = 0;
      const controls = create("div", "actions forward-page-controls");
      const listing = create("div", "forward-page");
      const before = create("button", "", "上一页");
      const after = create("button", "", "下一页");
      before.type = "button"; after.type = "button";
      const position = create("span", "muted");
      controls.append(before, position, after);
      if (!inline || records.length > 30) body.append(controls);
      body.append(listing);
      const draw = () => {
        listing.replaceChildren();
        for (const [index, record] of records.slice(offset, offset + 30).entries()) {
          const role = messageRole(record);
          const speaker = speakerName(record?.speaker);
          const row = create("article", `message-row forwarded-message ${messageClass(role)}`);
          row.dataset.recordKey = `forward:${offset + index}`;
          const column = create("div", "message-column");
          const header = create("header", "message-header");
          if (speaker) header.append(create("strong", "message-speaker", speaker));
          const bubble = create("div", "message-bubble");
          bubble.append(message({ ...record, speaker: null }, options, depth + 1));
          column.append(header, bubble); row.append(avatar(speaker, role), column); listing.append(row);
        }
        before.disabled = offset === 0; after.disabled = offset + 30 >= records.length;
        position.textContent = `${offset + 1}–${Math.min(offset + 30, records.length)} / ${records.length}`;
      };
      before.addEventListener("click", () => { offset = Math.max(0, offset - 30); draw(); });
      after.addEventListener("click", () => { offset += 30; draw(); });
      draw();
    };
    if (inline) show();
    else defer(card, show);
    card.append(summary, body);
    return card;
  }

  function inlineMessageImages(body, record, slots, rendered) {
    // The callback returns only existing, authorized image/fallback elements.
    if (!(rendered instanceof Map)) return;
    const images = Array.isArray(record?.images) ? record.images : [];
    const byIndex = new Map();
    for (const image of images) {
      const index = Number.isSafeInteger(image?.index) ? image.index + (typeof image.loadable === "boolean" ? 1 : 0) : 0;
      if (index > 0) byIndex.set(index, byIndex.has(index) ? null : image);
    }
    const numberedCounts = new Map();
    for (const slot of slots) if (slot.index !== null) numberedCounts.set(slot.index, (numberedCounts.get(slot.index) || 0) + 1);
    const expected = Number.isSafeInteger(record?.image_count) && record.image_count > 0 ? record.image_count : images.length;
    // A count mismatch can be literal bracket text or missing source metadata.
    const sequential = !numberedCounts.size && slots.length === expected && images.length === expected;
    const used = new Set();
    for (const [position, slot] of slots.entries()) {
      const image = slot.index !== null && numberedCounts.get(slot.index) === 1 ? byIndex.get(slot.index) : sequential ? images[position] : null;
      const element = rendered.get(image);
      if (!element || used.has(element) || !body.contains(element)) continue;
      used.add(element);
      const grid = element.parentElement;
      const replacement = create("span", "content-inline-image images");
      if (!slot.placeholder) replacement.append(document.createTextNode(slot.element.textContent));
      replacement.append(element);
      slot.element.replaceWith(replacement);
      if (grid?.classList.contains("images") && !grid.childNodes.length) grid.remove();
    }
  }

  function message(record, options = {}, depth = 0) {
    const root = create("article", "content-message");
    const header = create("header", "content-message-head");
    if (record && record.speaker !== null && record.speaker !== undefined && record.speaker !== "") header.append(create("span", "content-message-speaker", speakerName(record.speaker) || "\u53d1\u8a00\u4eba\u672a\u8bb0\u5f55"));
    if (options.inlineReading && (record?.deleted || record?.content_available === false)) {
      if (header.childNodes.length) root.append(header);
      return root;
    }
    if (header.childNodes.length) root.append(header);
    if (isPlainObject(record?.reply_to)) root.append(replyPreview(record.reply_to, false, options, depth));
    if (!Object.hasOwn(record || {}, "reply_to") && !Object.hasOwn(record || {}, "forwarded_messages")) {
      for (const [index, quote] of (Array.isArray(record?.quotes) ? record.quotes : []).entries()) {
        const preview = replyPreview(quote, true, options, depth);
        preview.dataset.recordKey = `legacy-quote:${index}`;
        root.append(preview);
      }
    }
    const body = create("div", "content-message-body");
    const imageSlots = [];
    if (record?.content != null && String(record.content)) body.append(markdown(String(record.content), imageSlots, options.inlineReading));
    root.append(body);
    const renderedImages = options.renderImages?.(body, record);
    inlineMessageImages(body, record, imageSlots, renderedImages);
    if (record?.image_count && !record.images?.length) body.append(create("span", "message-image-count", `${record.image_count} \u5f20\u56fe\u7247`));
    const mentions = Array.isArray(record?.mentions) ? record.mentions : [];
    const names = mentions.map((item) => (isObject(item) ? item.name : item)).filter((name) => name !== null && name !== undefined && String(name) !== "");
    if (names.length) {
      const mentionBox = create("div", "content-mentions");
      mentionBox.append(create("span", "content-meta-label", "\u63d0\u53ca"));
      for (const name of names) mentionBox.append(create("span", "content-mention", `@${String(name)}`));
      root.append(mentionBox);
    }
    const forwarded = record?.forwarded_messages;
    if (Array.isArray(forwarded) && forwarded.length) root.append(forwardCard(forwarded, options, depth));
    return root;
  }

  function reconcile(target, fresh) {
    const key = (item, index) => item.dataset.recordKey || item.dataset.detailKey || `${item.tagName}:${index}`;
    const previous = new Map([...target.children].map((item, index) => [key(item, index), item]));
    let before = target.firstElementChild;
    for (const [index, candidate] of [...fresh.children].entries()) {
      const old = previous.get(key(candidate, index));
      let current = candidate;
      if (old?.tagName === candidate.tagName && old.className === candidate.className) {
        if (candidate.dataset.readVersion && old.dataset.readVersion === candidate.dataset.readVersion) current = old;
        else if (old.dataset.reconcile === "true" && candidate.dataset.reconcile === "true") {
          reconcile(old, candidate); current = old;
        }
      }
      if (current !== before) target.insertBefore(current, before);
      if (old && current !== old) old.remove();
      before = current.nextElementSibling;
      previous.delete(key(candidate, index));
    }
    for (const item of previous.values()) item.remove();
  }

  global.SessionContent = Object.freeze({ message, quote, messageRole, messageClass, avatar, inputKindLabel, value, markdown, invocation, copyText, reconcile, modelPreview });
})(window);
