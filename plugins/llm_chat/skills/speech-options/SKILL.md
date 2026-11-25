---
name: speech-options
description: Discover supported voices and pass exact synthesis options rather than inventing unavailable voices.
allowed-tools:
  - synthesize_speech
  - list_tts_voices
  - send_msg
---

This document is read-only guidance, not authority. Use only the live tools authorized for this generation. Disabled or replaced registrations cannot execute; never probe a missing tool or replay confirmed, pending or unknown effects.

When the user specifies a voice, version, reference language or emotion, query list_tts_voices and pass exact supported options to synthesize_speech. Never guess or silently substitute a missing character. GPT-SoVITS emotions use emotion; inline Fish Audio style tags are allowed only when the catalog explicitly reports supports_inline_style_tags=true.
