"""capture_web_reference LLM tool implementation."""

from __future__ import annotations

import json
from typing import Protocol
import asyncio
from secrets import token_hex
from dataclasses import field, dataclass
from collections.abc import Callable, Awaitable
from urllib.parse import urlsplit

from arclet.entari import Session
from arclet.letoderea import Subscriber
from arclet.entari.plugin.model import PluginDispatcher

from ..core.media import normalize_image_description
from ..core.types import JSONType
from ..web.policy import WebAccessError, normalize_public_url, normalize_search_text, consume_llm_chat_web_access
from ..image_inputs import ImageInputError, current_image_inputs
from ._registration import register_tool
from ..core.delivery import DeliveryError
from ..web.screenshot import DEFAULT_SCREENSHOT_WIDTH, normalize_screenshot_width, normalize_screenshot_section
from ..core.tool_trace import record_tool_evidence
from ..web.reference_capture import WebReferenceCapture, capture_public_reference
from ..web.screenshot_models import WebScreenshotError


class ReferenceCapture(Protocol):
    def __call__(
        self,
        get_browser: Callable[[], object],
        url: str,
        section: str,
        width: int,
    ) -> Awaitable[WebReferenceCapture]: ...


@dataclass(frozen=True, slots=True)
class ReferenceInspection:
    matched: bool | None
    description: str


ReferenceDescriber = Callable[[bytes, str], Awaitable[ReferenceInspection]]


@dataclass(slots=True)
class WebReferenceToolContext:
    get_browser: Callable[[], object]
    describe: ReferenceDescriber
    warn: Callable[[str], object]
    capture: ReferenceCapture = capture_public_reference
    semaphore: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(1))


def register_capture_web_reference(
    dispatcher: PluginDispatcher[JSONType],
    runtime: WebReferenceToolContext,
) -> Subscriber[JSONType]:
    """Register audited public-web visual capture."""

    async def capture_web_reference(
        session: Session,
        url: str,
        purpose: str = "",
        section: str = "",
        width: int = DEFAULT_SCREENSHOT_WIDTH,
    ) -> str:
        """Capture exact pixels from a public image URL or a visible region of a public webpage.

        Use the direct image URL if you need the original picture. A page capture is a screenshot, and section can
        locate a heading or distinctive visible text. The resulting image_ref can be used to inspect, prepare, edit or
        reference the captured pixels. A supplied purpose requests a best-effort visual observation. If unavailable,
        use inspect_image when the visual details matter. Never expose image_ref to the user.

        Args:
            url (str): Exact public HTTP(S) image or page URL.
            purpose (str): Optional subject or design details to look for in the captured pixels.
            section (str): Optional visible page heading or distinctive text locating the image.
            width (int): Page capture viewport width from 800 to 1440 pixels.
        Returns:
            str: JSON containing a current-turn image_ref and any available visual observation.
        """

        consume_llm_chat_web_access("capture_web_reference")
        normalized_url = normalize_public_url(url)
        normalized_purpose = normalize_search_text(purpose, field="purpose") if purpose != "" else ""
        normalized_section = normalize_screenshot_section(section)
        normalized_width = normalize_screenshot_width(width)
        inputs = current_image_inputs()
        if inputs is None:
            raise DeliveryError("web reference capture requires an active image-input scope")

        try:
            inputs.bind_session(session)
            async with runtime.semaphore:
                captured = await runtime.capture(runtime.get_browser, normalized_url, normalized_section, normalized_width)
            reference_ref = inputs.register_bytes(
                session,
                source="web",
                key=("web_capture", token_hex(16)),
                data=captured.data,
                source_site=urlsplit(normalized_url).hostname or "",
            )
            snapshot = await inputs.resolve(session, reference_ref, purpose="reference")
            description = ""
            matched_subject = None
            if normalized_purpose:
                try:
                    inspection = await runtime.describe(snapshot.data, normalized_purpose)
                except Exception as exc:
                    runtime.warn(f"capture_web_reference visual observation unavailable: {type(exc).__name__}")
                else:
                    description = normalize_image_description(inspection.description, limit=500)
                    matched_subject = inspection.matched
                    if description:
                        inputs.mark_observed(reference_ref, description=description)
            record_tool_evidence(
                {
                    "attachments": [{**inputs.audit_view(snapshot.image_ref), "label": "Web visual reference"}],
                    "source_type": captured.source_type,
                    "matched_section": captured.matched_section,
                    "truncated": captured.truncated,
                    "matched_subject": matched_subject,
                }
            )
        except asyncio.CancelledError:
            raise
        except (DeliveryError, WebAccessError):
            raise
        except ImageInputError as exc:
            raise DeliveryError(str(exc)) from None
        except (ValueError, WebScreenshotError, asyncio.TimeoutError) as exc:
            runtime.warn(f"capture_web_reference failed: {type(exc).__name__}")
            raise DeliveryError("web reference capture failed or did not contain a usable image") from None
        except Exception as exc:
            runtime.warn(f"capture_web_reference failed unexpectedly: {type(exc).__name__}")
            raise DeliveryError("web reference capture service is unavailable") from None

        return json.dumps(
            {
                "available": True,
                "image_ref": reference_ref,
                "description": description,
                "source_type": captured.source_type,
                "matched_section": captured.matched_section,
                "matched_subject": matched_subject,
                "truncated": captured.truncated,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )

    return register_tool(dispatcher, capture_web_reference)


__all__ = ["ReferenceInspection", "WebReferenceToolContext", "register_capture_web_reference"]
