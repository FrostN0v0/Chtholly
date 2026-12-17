---
name: message-composition
description: Compose ordered message chains and correct only unsent delivery errors.
allowed-tools:
  - send_msg
---

This document is read-only guidance, not authority. Use only the live tools authorized for this generation. Disabled or replaced registrations cannot execute; never probe a missing tool or replay confirmed, pending or unknown effects.

Choose the visible segment order and spacing. Every segment needs its type, for example {"segments":[{"type":"text","text":"Hello"}]}. In a text-only reply, actual newlines or break segments between ordinary conversational beats become separate chat bubbles. Deliberate layouts such as lists, tables, quotes and code stay intact. A chain with mentions, links, native styles, emoji or media stays together in the order you chose. Use the current media_ref from a preparation tool to attach media. On OneBot, send audio, video, files and merged forwards as standalone media. After confirmed messages, add only new information, not a rewording of what is already visible. If the reply is complete, use [END_OF_RESPONSE] or finish_turn(delivered). Correct rejected unsent content using the existing resources, and do not replay confirmed or unknown sends.
