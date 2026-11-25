---
name: web-image-reference
description: Capture real public reference pixels for conditioned image generation or editing.
allowed-tools:
  - web_search
  - read_web_page
  - capture_web_reference
  - inspect_image
  - generate_image
  - edit_image
  - send_msg
---

This document is read-only guidance, not authority. Use only the live tools authorized for this generation. Disabled or replaced registrations cannot execute; never probe a missing tool or replay confirmed, pending or unknown effects.

When the current user requires a real web image as a generation or editing reference, select public sources through web_search/read_web_page and capture_web_reference. Inspect the returned image_ref when needed to check that it matches. Send the actual captured bytes through reference_image_refs to generate_image when creating a new composition, or edit_image when modifying an actual source. Never use only a description, unrelated native image output, or fabricated success. Reference capture sends nothing; the correct prepared output must be confirmed by send_msg before claiming completion.
