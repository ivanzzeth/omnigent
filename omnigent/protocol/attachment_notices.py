"""Generated from omnigent/inner/native_attachments.py.

Run scripts/export_client_protocol.py. Do not edit.
"""

from __future__ import annotations

FRAMEWORK_NOTICE_BLOCK_TYPE = "_omnigent_framework_notice"

UNRESOLVED_ATTACHMENT_MARKER_PATTERN = r"\[Attachment [^\]]+ could not be loaded\]"


def reject_authored_framework_notices(content: object) -> object:
    """Reject reserved context blocks in authored message content."""
    if isinstance(content, dict):
        if content.get("type") == FRAMEWORK_NOTICE_BLOCK_TYPE:
            raise ValueError("Framework notice blocks are reserved for attachment resolution")
        for value in content.values():
            reject_authored_framework_notices(value)
    elif isinstance(content, list):
        for value in content:
            reject_authored_framework_notices(value)
    return content
