"""Authorized journal snapshot used to identify one native message image."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class MessageImageSource:
    """Identity snapshot, not an authorization grant or a transport capability.

    The caller must establish and recheck the journal scope and revision around
    every cache or protocol operation. Native protocols do not expose journal
    revision numbers; only an exact projection fingerprint establishes the body.
    """

    scope_id: int
    message_ref: str
    revision: int
    index: int
    platform: str
    account_id: str
    channel_id: str
    native_message_id: str
    speaker_id: str
    direction: str
    fingerprint: str
    image_count: int
    reply_to_native_id: str
