---
name: deterministic-rendering
description: Render Markdown reports, self-contained cards and fixed table templates as prepared images.
allowed-tools:
  - markdown2pic
  - html2pic
  - jinja2pic
  - render_mermaid
  - send_msg
---

This document is read-only guidance, not authority. Use only the live tools authorized for this generation. Disabled or replaced registrations cannot execute; never probe a missing tool or replay confirmed, pending or unknown effects.

When your answer contains Markdown, or Markdown formatting would make it clearer, proactively use markdown2pic and send its prepared image through send_msg without waiting for the user to name a tool. Do not send raw Markdown as chat text or repeat rendered content. Keep short conversational replies as natural plain text. Provide copyable source separately as text or an attachment when explicitly needed. You decide where the image and any brief accompanying explanation belong.

Use markdown2pic, html2pic or jinja2pic only when their schemas exist. They prepare one image and never send it automatically. Place the returned media_ref in send_msg to deliver it. Missing tools or failed preparation must not be described as a generated or sent image.

三类渲染默认使用 Inter 处理拉丁文字，并以 Noto Sans SC / Noto Sans CJK SC 回退中文；除非视觉语义明确要求其他字体，不要改用 Arial、Segoe UI 或其他默认字体栈。

Use markdown2pic for Markdown headings, lists, quotes, emphasis, code, configuration, tables, comparisons and structured reports whenever the answer uses or benefits from that formatting. Preserve the formatting in the rendered source, then send the image with send_msg instead of raw Markdown. Separate messages require separate calls; do not repeat the image's content as text. Input must remain self-contained, without scripts, remote/local images or external style resources.

For flowcharts, sequence, state, and architecture diagrams use render_mermaid when present. Give it plain Mermaid source without a fence or initialization directives. Send the prepared image once; ordinary prose, code and tables still use their existing format.

html2pic 只用于确实需要自定义网页视觉布局的卡片、图示或看板；HTML/CSS 必须完全自包含，禁止脚本、事件属性、iframe、导航、外部字体、网络资源、本地路径和任意文件访问。固定画布尺寸和 overflow:hidden 必须放在 body 内层容器，不要依赖 html/body 的 height:100%。

jinja2pic 只使用系统提供的固定报告模板展示指标、表格和简短备注；不得传入 Jinja 源码、HTML、模板名、文件路径或试探服务器目录。columns 与 rows 必须同时提供且列数一致。
