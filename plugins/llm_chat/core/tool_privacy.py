"""Tool bodies that must be operated on in their dedicated authorized stores only."""

_PRIVATE_TOOLS = {
    "read_message_file",
    "search_group_knowledge",
    "workspace_submit",
    "workspace_delegate",
    "workspace_status",
    "workspace_cancel",
    "workspace_publish",
    "workspace_revoke",
    "workspace_upload",
}


def private_tool_body(name: object) -> bool:
    return isinstance(name, str) and name in _PRIVATE_TOOLS


def withheld_tool_body() -> dict[str, object]:
    return {
        "data": None,
        "capture_status": "redacted",
        "redactions": [{"path": "$", "type": "private_tool_body"}],
    }
