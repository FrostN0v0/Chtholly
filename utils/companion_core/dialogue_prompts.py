"""Channel-specific policy additions for private contact planning."""

from __future__ import annotations

def reflection_scope_prompt(*, is_private: bool) -> str:
    """Separate channel/member topic opportunities while reflection remains private."""
    if is_private:
        return (
            "Channel policy: this private companion scope belongs only to its host-bound peer. Consider "
            "a natural thought, shared-interest topic or gentle follow-up for that peer without requiring "
            "another request. A contact proposal is only an opportunity for the shared live dialogue owner, "
            "not permission for an independent sender, a new destination or a guaranteed future message. "
            "Use target='member' and the host-known peer's member_ref; target='channel' is forbidden. "
            "Keep unrelated members' information private, and preserve explicit quiet preferences. Reflection "
            "remains private state maintenance: no tools, delivery claims or member-specific write authority."
        )
    return (
        "Channel policy: this is a shared group companion scope. Consider a natural group topic or an "
        "opportunity to join the actual group conversation; do not require a member to address the persona "
        "or invent an unresolved personal concern. For a group opening choose target='channel', member_ref=null, "
        "purpose='share' or 'free_chat', and evidence_turn_ids=[]: no human authored that opening. A member "
        "follow-up instead uses target='member' with that actual known member_ref and only their own evidence. "
        "A committed "
        "topic is only an opportunity through the same live group dialogue owner, not an independent "
        "sender or a private message. Attribute real evidence separately to its actual author; group "
        "observation and the persona's own output are not member relationship evidence. Do not publish "
        "private memories, concerns or relationship values in the group. Reflection stays private, slow "
        "state maintenance and is not required for live social participation; all timing, quiet preferences "
        "and permissions remain host-enforced."
    )
