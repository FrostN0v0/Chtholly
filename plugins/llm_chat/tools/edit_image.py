"""edit_image LLM tool implementation."""

from __future__ import annotations

from typing import cast
import asyncio
from dataclasses import field, dataclass

from arclet.entari import Session
from arclet.letoderea import Subscriber
from arclet.entari.plugin.model import PluginDispatcher

from ._rendering import WarningSink, prepare_image_bytes
from ..core.types import JSONType
from ..image_inputs import ImageInputError, current_image_inputs
from ._registration import register_tool
from ..core.delivery import DeliveryError
from ._image_provider import (
    DEFAULT_IMAGE_SIZE,
    ImageProvider,
    ModelResolver,
    image_provider_extra,
    image_response_bytes,
    image_request_options,
    normalize_image_prompt,
)
from ..core.tool_trace import record_tool_evidence
from ..agent_attachments import store_agent_attachment
from ..core.image_options import ImageSize, ImageQuality, ImageBackground, ImageComplexity, ImageEditOutputFormat
from ..core.media_delivery import ImageProvenance, current_media_requirements
from ..core.image_origin import image_origin


@dataclass(slots=True)
class ImageEditToolContext:
    """Runtime dependencies and configured defaults for image edits."""

    resolve_model: ModelResolver
    edit: ImageProvider
    warn: WarningSink
    timeout_seconds: float
    quality: ImageQuality
    output_format: ImageEditOutputFormat
    output_compression: int
    semaphore: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(1))


def register_edit_image(
    dispatcher: PluginDispatcher[JSONType],
    runtime: ImageEditToolContext,
) -> Subscriber[JSONType]:
    """Register task-led image editing with immutable authorized inputs."""

    async def edit_image(
        session: Session,
        prompt: str,
        source_image_ref: str,
        reference_image_refs: list[str] = cast(list[str], None),
        size: ImageSize = DEFAULT_IMAGE_SIZE,
        use_persona_reference: bool = False,
        quality: ImageQuality | None = None,
        background: ImageBackground = "auto",
        output_format: ImageEditOutputFormat | None = None,
        output_compression: int | None = None,
        complexity: ImageComplexity | None = None,
        frame_count: int | None = None,
        frame_duration_ms: int | None = None,
    ) -> dict[str, JSONType]:
        """Edit an authorized source image and prepare its result without sending it.

        Select the exact source_image_ref, such as an incoming, forwarded, channel-history, avatar or web image.
        If editing a quoted picture, use that exact image; read_channel_messages(quoted=true) if necessary.
        A quote of a text question continues the original task. Choose the requested source from task_image_recovery,
        reacquired assets or authorized history. For independent edits call once per source and send each result.
        Its original pixels are always the first provider input. Subsequent images follow reference_image_refs order,
        with an optional persona image last. Explain each image's task-specific role in prompt: identity, style,
        composition, background, or another requested visual property. References are not limited to identity.
        Preserve details outside the requested changes, but allow restyling and recomposition when requested.
        Keep the user's visual request in its original language; add only the needed image numbering and roles.
        Describe requested changes, not the source appearance. Do not invent a detailed drawing specification
        for a request to match a reference: the image model receives the actual pixels.
        The configured persona reference is available only as an additional reference. The prompt is forwarded as written.
        Set use_persona_reference=true to upload the configured persona reference after the other inputs.
        Do not put paths, URLs, base64, secrets or unrelated history in prompt. Pass the returned media_ref to
        send_msg to deliver the result; preparing it alone does not complete the request.

        Args:
            prompt: Complete task instructions and ordered image roles, at most 32000 characters.
            source_image_ref: Required current-generation source image_ref.
            reference_image_refs: Ordered list of authorized current-turn visual reference image_refs.
            size: auto or WIDTHxHEIGHT, with positive multiples of 16 and aspect ratio between 1:3 and 3:1.
                Host limits are 3840 per edge and 8294400 pixels. Examples: 2048x2048 (2K), 3840x2160 (4K),
                2160x3840 (4K portrait), or 512x512 for GIF frames; provider-specific limits also apply.
            use_persona_reference: Upload the current persona's configured identity reference.
            quality: Per-call quality override. Omit to inherit configured quality; auto omits the provider field.
                xhigh and max can cost more and take longer than the other quality levels.
            background: auto lets the provider decide; transparent cannot be combined with JPEG.
            output_format: PNG, JPEG, WebP, or GIF animation. SVG output is not supported by the edits endpoint.
                Omit to inherit the configured format. For GIF, describe the desired motion and loop in prompt.
            output_compression: JPEG/WebP only, integer 0-100. Omit to inherit configured JPEG/WebP compression;
                PNG and GIF never inherit compression.
            complexity: Optional low, medium, or high detail/computation preference; omit for the provider default.
            frame_count: GIF only, integer 2-16; omit for the provider default (9 frames).
            frame_duration_ms: GIF only, integer 20-2000; omit for the provider default (200 ms).
                The provider rounds GIF frame delays to 10 ms. Animation capacity also depends on the image model.
        """
        inputs = current_image_inputs()
        if inputs is None:
            raise DeliveryError("image editing is unavailable outside the current llm_chat generation")
        normalized_prompt = normalize_image_prompt(prompt)
        options = image_request_options(
            size,
            quality,
            background,
            output_format,
            output_compression,
            complexity,
            default_quality=runtime.quality,
            default_output_format=runtime.output_format,
            default_output_compression=runtime.output_compression,
            frame_count=frame_count,
            frame_duration_ms=frame_duration_ms,
            operation="edit",
        )
        try:
            inputs.refresh_edit_target(session)
            source = await inputs.resolve(session, source_image_ref, purpose="edit")
            requested_refs = [] if reference_image_refs is None else reference_image_refs
            if not isinstance(requested_refs, list) or not all(isinstance(item, str) for item in requested_refs):
                raise DeliveryError("reference_image_refs must be a list of authorized image references")
            references = [await inputs.resolve(session, ref, purpose="reference") for ref in requested_refs]
            if use_persona_reference:
                references.append(await inputs.resolve_persona(session))
            no_save = source.no_save or any(reference.no_save for reference in references)
            provenance = ImageProvenance(
                "edited",
                source_image_ref=source.image_ref,
                reference_image_refs=tuple(reference.image_ref for reference in references),
                reference_sources=tuple(reference.source for reference in references),
                source_digest=source.digest,
                reference_digests=tuple(reference.digest for reference in references),
            )
            requirements = current_media_requirements()
            if requirements is not None and not requirements.accepts(provenance):
                raise DeliveryError("The actual source or reference pixels do not satisfy the requested edit")
            model = runtime.resolve_model(session.channel.id)
            record_tool_evidence(
                {
                    "attachments": [
                        {
                            **inputs.audit_view(image.image_ref),
                            "label": "Source image sent to image model"
                            if index == 1
                            else f"Visual reference {index - 1} sent to image model",
                            "provider_index": index,
                        }
                        for index, image in enumerate((source, *references), start=1)
                    ],
                    "reference_count": len(references),
                }
            )
            async with runtime.semaphore:
                record_tool_evidence({"external_effect_attempted": True, "external_effect_kind": "image_provider"})
                response = await asyncio.wait_for(
                    runtime.edit(
                        model=model.name,
                        prompt=normalized_prompt,
                        image=[source.data, *(reference.data for reference in references)],
                        api_key=model.api_key,
                        api_base=model.base_url,
                        timeout=runtime.timeout_seconds,
                        n=1,
                        max_retries=0,
                        **options,
                        **image_provider_extra(model),
                    ),
                    timeout=runtime.timeout_seconds,
                )
            data = await image_response_bytes(
                session, response, output_format=cast(ImageEditOutputFormat, options["output_format"])
            )
            if not no_save:
                try:
                    attachment = store_agent_attachment(
                        data,
                        kind="output",
                        source="image_edit",
                        index=1,
                        label="Prepared edited image",
                        root=inputs.attachment_root,
                    )
                except Exception as exc:
                    runtime.warn(f"edit_image output audit unavailable: {type(exc).__name__}")
                    record_tool_evidence(
                        {
                            "attachments": [
                                {
                                    "kind": "output",
                                    "source": "image_edit",
                                    "index": 1,
                                    "status": "ready",
                                    "audit_status": "unrecorded",
                                    "label": "Prepared edited image",
                                }
                            ]
                        }
                    )
                else:
                    record_tool_evidence({"attachments": [attachment]})
        except asyncio.CancelledError:
            raise
        except DeliveryError:
            raise
        except (ValueError, ImageInputError) as exc:
            raise DeliveryError(str(exc)) from None
        except TimeoutError:
            runtime.warn("edit_image failed: timeout")
            raise DeliveryError("image editing timed out") from None
        except Exception as exc:
            runtime.warn(f"edit_image failed: {type(exc).__name__}")
            raise DeliveryError("the configured image editing service is unavailable") from None

        prepared = await prepare_image_bytes(
            session,
            data,
            warn=runtime.warn,
            tool_name="edit_image",
            provenance=provenance,
            origin=image_origin("edited", prompt=normalized_prompt),
            no_save=no_save,
            collection_allowed=source.collection_allowed
            and all(reference.collection_allowed for reference in references),
        )
        if requirements is not None:
            requirements.record_edit(str(prepared["image_ref"]), provenance)
        return prepared

    return register_tool(dispatcher, edit_image)


__all__ = ["ImageEditToolContext", "register_edit_image"]
