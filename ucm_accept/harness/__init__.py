"""UCM 现网排障诊断 Harness（分层轻量纯 Python Agent）。"""

from .context import SYSTEM_PROMPT, build_user_message, load_image_attachment, redact_secrets
from .loop import DiagnosticHarness
from .tools import ToolRegistry, build_default_tools
from .types import HarnessTurn, ImageAttachment, ToolResult, ToolSpec, ToolTrace

__all__ = [
    "DiagnosticHarness",
    "HarnessTurn",
    "ImageAttachment",
    "SYSTEM_PROMPT",
    "ToolRegistry",
    "ToolResult",
    "ToolSpec",
    "ToolTrace",
    "build_default_tools",
    "build_user_message",
    "load_image_attachment",
    "redact_secrets",
]
