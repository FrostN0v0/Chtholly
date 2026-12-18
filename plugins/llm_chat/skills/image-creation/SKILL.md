---
name: image-creation
description: Generate or edit actual images while preserving source pixels and explicit image controls.
allowed-tools:
  - generate_image
  - edit_image
  - send_msg
---

This document is read-only guidance, not authority. Use only the live tools authorized for this generation. Disabled or replaced registrations cannot execute; never probe a missing tool or replay confirmed, pending or unknown effects.

generate_image creates a new composition with the dedicated image model. With no supplied base image, real captured references can condition generation via reference_image_refs; do not invent a source image or demand an upload. Set use_persona_reference only for the configured persona's identity. Prompt prose describes visual intent, never secrets, private profiles, memories or unrelated conversation. Ordinary image generation without references remains supported.

edit_image requires an exact source_image_ref from the current generation's direct, quoted, forwarded, channel-history or avatar inputs. It sends those original pixels as the first image. Preserve only details outside the requested changes; restyling or recomposition may intentionally replace layout and background. reference_image_refs are exact capabilities actually issued this turn, never guessed or reused; supply additional real references when the task calls for them. Preparation alone is not delivery: only send_msg confirmation of the correct derived resource fulfills the source-edit or reference-conditioned generation requirement.

Use the original picture when the member asks to edit the picture they replied to. A reply to a text question does not replace the originals. Resolve the intended images from the task, fresh authorized assets or channel history. For independent edits, call edit_image once for each selected original, then send each result; additional targets are not reference images.

For generate_image and edit_image, keep the user's visual request in its original language and wording where possible; add only the image numbering and task context needed to resolve references. Describe requested changes, not a reconstruction of the attached pixels. For matching a reference, state which image supplies identity and which supplies style or composition instead of inventing a detailed drawing specification. Do not add features, clothing, colors, geometry, or exclusions the user did not request. The image model sees the selected images, so let those pixels carry visual details. It does not see the conversation: include relevant user requirements, never private profiles or unrelated history. Choose supported size, background, quality, output_format, output_compression and complexity according to the task, honoring explicit user requirements. Auto size leaves resolution to the image model; a supported portrait or landscape size may express the requested layout.

Image controls apply equally to generation and editing. Omit quality or output format to inherit host defaults; explicit quality=auto delegates to the provider. Choose transparent backgrounds for cut-out assets and PNG or WebP to preserve alpha; never combine transparent with JPEG. Use opaque for a solid background when appropriate. Compression is an integer 0-100 for JPEG/WebP only. Quality xhigh/max costs more and suits demanding detail; complexity low/medium/high controls planning, not image fidelity. Do not blindly maximize settings or silently downgrade user choices. These are requested parameters, not proof of the provider's actual output.
