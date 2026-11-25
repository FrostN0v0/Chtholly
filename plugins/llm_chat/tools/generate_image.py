"""generate_image LLM tool implementation."""

from __future__ import annotations

from typing import cast
import asyncio
from dataclasses import field, dataclass

from arclet.entari import Session
from arclet.letoderea import Subscriber
from arclet.entari.plugin.model import PluginDispatcher

from ._rendering import WarningSink, prepare_image_bytes
from ..core.types import JSONType
from ._svg_output import prepare_svg_file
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
from ..core.image_options import ImageSize, ImageQuality, ImageBackground, ImageComplexity, ImageOutputFormat
from ..core.media_delivery import MAX_IMAGE_REFERENCES, ImageProvenance, current_media_requirements
from ..core.image_origin import image_origin


@dataclass(slots=True)
class ImageGenerationToolContext:
    """Runtime dependencies and configured defaults for generated images."""

    resolve_model: ModelResolver
    generate: ImageProvider
    edit: ImageProvider
    warn: WarningSink
    timeout_seconds: float
    quality: ImageQuality
    output_format: ImageOutputFormat
    output_compression: int
    semaphore: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(1))
    svg_model: str | None = None


def register_generate_image(
    dispatcher: PluginDispatcher[JSONType],
    runtime: ImageGenerationToolContext,
) -> Subscriber[JSONType]:
    """Register provider-backed original image generation and preparation."""

    async def generate_image(
        session: Session,
        prompt: str,
        size: ImageSize = DEFAULT_IMAGE_SIZE,
        use_persona_reference: bool = False,
        reference_image_refs: list[str] = cast(list[str], None),
        quality: ImageQuality | None = None,
        background: ImageBackground = "auto",
        output_format: ImageOutputFormat | None = None,
        output_compression: int | None = None,
        complexity: ImageComplexity | None = None,
        frame_count: int | None = None,
        frame_duration_ms: int | None = None,
    ) -> dict[str, JSONType]:
        """Generate a new image, optionally using the configured persona's actual reference pixels.

        For an image of yourself/current persona, set use_persona_reference=true when runtime_context reports a
        configured reference. The runtime uploads the original image to the dedicated image model. Do not redescribe
        it or supply a path. Leave false for unrelated subjects. Missing requested references fail without text-only
        fallback. Use edit_image only when modifying a specific source image. For new creations based on real web
        images, pass matched refs from capture_web_reference in reference_image_refs; no source upload is needed.
        Images are uploaded in reference_image_refs order, with the optional persona image last. State each image's
        task-specific role in prompt, such as identity, style, composition, or background. Preserve the user's
        visual request in its original language; add only necessary image numbering, not an invented detailed
        description of the attached pixels. The prompt is forwarded without extra visual rules. Prepare only;
        pass the returned media_ref to send_msg for delivery.

        Args:
            prompt: Visual instructions for the new image; no secrets, internal IDs, paths or unrelated history.
            size: auto or WIDTHxHEIGHT, with positive multiples of 16 and aspect ratio between 1:3 and 3:1.
                Host limits are 3840 per edge and 8294400 pixels. Examples: 2048x2048 (2K), 3840x2160 (4K),
                2160x3840 (4K portrait), or 512x512 for GIF frames; provider-specific limits also apply.
            use_persona_reference: Use the current persona's configured reference as actual image input.
            reference_image_refs: Zero to four authorized image_refs uploaded as real visual references.
            quality: Per-call quality override. Omit to inherit configured quality; auto omits the provider field.
                xhigh and max can cost more and take longer than the other quality levels.
            background: auto lets the provider decide; transparent cannot be combined with JPEG.
            output_format: PNG, JPEG, WebP, GIF animation, or static SVG. Omit to inherit the configured format.
                SVG is text-only generation without references and is delivered as an original standalone file,
                not a raster preview. GIF preserves the provider's animation; describe motion and looping in prompt.
            output_compression: JPEG/WebP only, integer 0-100. Omit to inherit configured JPEG/WebP compression;
                PNG, GIF and SVG never inherit compression.
            complexity: Optional low, medium, or high detail/computation preference; omit for the provider default.
            frame_count: GIF only, integer 2-16; omit for the provider default (9 frames).
            frame_duration_ms: GIF only, integer 20-2000; omit for the provider default (200 ms).
                The provider rounds GIF frame delays to 10 ms. Animation capacity also depends on the image model.
        """
        inputs = current_image_inputs()
        requirements = current_media_requirements()
        if requirements is not None and requirements.intent.requires_source_edit:
            raise DeliveryError("this turn requires editing a specific source image; use edit_image")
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
            default_svg_model=runtime.svg_model,
            frame_count=frame_count,
            frame_duration_ms=frame_duration_ms,
        )
        selected_format = cast(ImageOutputFormat, options["output_format"])
        if selected_format == "svg" and (reference_image_refs or use_persona_reference):
            raise DeliveryError("SVG generation does not support uploaded references; use a raster format or GIF")
        try:
            model = runtime.resolve_model(session.channel.id)
            requested_refs = [] if reference_image_refs is None else reference_image_refs
            if not isinstance(requested_refs, list) or not all(isinstance(item, str) for item in requested_refs):
                raise DeliveryError("reference_image_refs must be a list of authorized image references")
            if len(requested_refs) > MAX_IMAGE_REFERENCES:
                raise DeliveryError(f"reference_image_refs exceeds the configured limit ({MAX_IMAGE_REFERENCES})")
            if (requested_refs or use_persona_reference) and inputs is None:
                raise DeliveryError("image references require an active llm_chat generation")
            references = []
            if inputs is not None:
                await inputs.bind_media_requirements(session)
                references = [await inputs.resolve(session, ref, purpose="reference") for ref in requested_refs]
                if use_persona_reference:
                    references.append(await inputs.resolve_persona(session))
            provenance = ImageProvenance(
                "generated",
                reference_image_refs=tuple(reference.image_ref for reference in references),
                reference_sources=tuple(reference.source for reference in references),
                reference_digests=tuple(reference.digest for reference in references),
            )
            if requirements is not None and not requirements.accepts(provenance):
                raise DeliveryError("selected reference bytes do not satisfy this turn's required image sources")
            request: dict[str, object] = {
                "model": model.name,
                "prompt": normalized_prompt,
                "api_key": model.api_key,
                "api_base": model.base_url,
                "timeout": runtime.timeout_seconds,
                "n": 1,
                "max_retries": 0,
                **options,
                **image_provider_extra(model),
            }
            provider = runtime.generate
            if references:
                provider = runtime.edit
                request["image"] = [reference.data for reference in references]
                record_tool_evidence(
                    {
                        "attachments": [
                            {
                                **inputs.audit_view(reference.image_ref),
                                "label": f"Visual reference {index} sent to image model",
                                "provider_index": index,
                            }
                            for index, reference in enumerate(references, start=1)
                        ]
                        if inputs is not None
                        else [],
                        "reference_count": len(references),
                    }
                )
            async with runtime.semaphore:
                record_tool_evidence({"external_effect_attempted": True, "external_effect_kind": "image_provider"})
                response = await asyncio.wait_for(provider(**request), timeout=runtime.timeout_seconds)
            data = await image_response_bytes(session, response, output_format=selected_format)
            if references:
                try:
                    output_attachment = store_agent_attachment(
                        data,
                        kind="output",
                        source="image_generation",
                        index=1,
                        label="Prepared reference-conditioned image",
                        root=inputs.attachment_root if inputs is not None else None,
                    )
                except Exception as exc:
                    runtime.warn(f"generate_image output audit unavailable: {type(exc).__name__}")
                    record_tool_evidence(
                        {
                            "attachments": [
                                {
                                    "kind": "output",
                                    "source": "image_generation",
                                    "index": 1,
                                    "status": "ready",
                                    "audit_status": "unrecorded",
                                    "label": "Prepared reference-conditioned image",
                                }
                            ]
                        }
                    )
                else:
                    record_tool_evidence({"attachments": [output_attachment]})
        except asyncio.CancelledError:
            raise
        except DeliveryError:
            raise
        except (ValueError, ImageInputError) as exc:
            raise DeliveryError(str(exc)) from None
        except TimeoutError:
            runtime.warn("generate_image failed: timeout")
            raise DeliveryError("image generation timed out") from None
        except Exception as exc:
            runtime.warn(f"generate_image failed: {type(exc).__name__}")
            raise DeliveryError("the configured image generation service is unavailable") from None

        if selected_format == "svg":
            return prepare_svg_file(session, data, tool_name="generate_image", provenance=provenance)

        return await prepare_image_bytes(
            session,
            data,
            warn=runtime.warn,
            tool_name="generate_image",
            provenance=provenance,
            origin=image_origin("generated", prompt=normalized_prompt),
            no_save=any(reference.no_save for reference in references),
            collection_allowed=all(reference.collection_allowed for reference in references),
        )

    return register_tool(dispatcher, generate_image)


__all__ = ["ImageGenerationToolContext", "register_generate_image"]
