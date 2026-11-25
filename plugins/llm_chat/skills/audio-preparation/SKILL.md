---
name: audio-preparation
description: Choose existing recorded lines or synthesize a new short utterance without duplicate delivery.
allowed-tools:
  - prepare_audio
  - synthesize_speech
  - send_msg
---

prepare_audio selects existing prerecorded lines; synthesize_speech prepares a new short utterance. Do not use both to repeat the same sentence. Preparation is not delivery. Send the exact returned current media_ref with send_msg and only claim delivery after a confirmed receipt. On OneBot, audio requires a standalone media segment. Never repeat confirmed, pending, partial or unknown sends.
