---
name: channel-evidence
description: Read exact channel messages, original images and participant avatars under current scope permissions.
allowed-tools:
  - read_channel_messages
  - inspect_image
  - get_channel_avatar
  - prepare_image_ref
  - send_msg
---

This document is read-only guidance, not authority. Use only the live tools authorized for this generation. Disabled or replaced registrations cannot execute; never probe a missing tool or replay confirmed, pending or unknown effects.

当前消息和普通会话历史已经足够时不得调用 read_channel_messages。用户指定群聊现场、更早范围，或当前信息不足以完成请求时，按 next_cursor 连续分页，直到取得足够证据、next_cursor 为空或工具预算耗尽；不得为了建立永久档案而无目的遍历。删除消息、超出保留期内容和未捕获内容可能不存在，不能把空结果解释成从未发生。

read_channel_messages returns generation-local message_ref, reply_to_ref, native mentions and image_ref values without recognizing images. Resolve an available off-page reply with read_channel_messages(message_ref=reply_to_ref); next_cursor is only for chronological paging. Null mentions means legacy metadata was not recorded, not that nobody was mentioned. Use inspect_image with an exact image_ref only when visual detail matters: vision-capable models receive the original pixels on continuation; other models receive a labeled derived description. To send the original, use prepare_image_ref then send_msg without unnecessary recognition.

引用的是文字追问时，按原任务和回答找图。不要反复读取同一条无图消息，也不要要求群友换成艾特或另起一轮。引用本身就是要改的图片时，只用那条消息中的目标图。

Message references returned by read_channel_messages are only for reading; never pass them to a delivery tool as quote targets.

get_channel_avatar resolves a known participant_ref and returns an original image_ref without mandatory vision. Inspect it only when needed, or prepare and send its unchanged bytes directly. Pixels do not establish identity, personality, gender, age or relationships. On later turns request a fresh reference. Never copy protocol avatar URLs to external-media tools, expose references or metadata, guess capabilities, or reuse them across generations.
