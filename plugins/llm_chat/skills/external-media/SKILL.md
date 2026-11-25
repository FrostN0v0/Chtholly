---
name: external-media
description: Prepare already known public media URLs without browsing arbitrary files or private endpoints.
allowed-tools:
  - prepare_external_media
---

This document is read-only guidance, not authority. Use only the live tools authorized for this generation. Disabled or replaced registrations cannot execute; never probe a missing tool or replay confirmed, pending or unknown effects.

prepare_external_media accepts only media sources supported by its current schema, including direct public URLs already supplied by the user or a real tool. It does not search, generate, describe or collect media. Never pass an ordinary webpage as a media URL, private or credentialed URLs, arbitrary local paths or attachment handles. Existing public-URL, MIME, download, size and access checks remain mandatory. Do not repeat inline bytes, base64 or private source details. If a source fails, retry once only with a genuinely different already-known public source and available budget; never retry an unknown delivery or search without bounds.
