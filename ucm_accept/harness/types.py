"""Layer 1: Data types for the UCM diagnostic agent harness."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any


@dataclass
class ImageAttachment:
    """Base64 image attachment for multimodal (vision) LLMs."""

    name: str
    data_url: str  # e.g. data:image/png;base64,...

    def to_content_part(self) -> dict[str, Any]:
        return {
            "type": "image_url",
            "image_url": {"url": self.data_url},
        }


@dataclass
class ToolResult:
    """Structured output returned by a diagnostic tool."""

    ok: bool
    output: str
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class ToolSpec:
    """Declarative tool definition + handler."""

    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[[dict[str, Any]], ToolResult]
    read_only: bool = True

    def to_openai_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


@dataclass
class ToolTrace:
    """Observable execution record for a single tool invocation."""

    step: int
    tool: str
    arguments: dict[str, Any]
    ok: bool
    summary: str
    duration_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "step": self.step,
            "tool": self.tool,
            "arguments": self.arguments,
            "ok": self.ok,
            "summary": self.summary,
            "duration_ms": round(self.duration_ms, 1),
        }


@dataclass
class HarnessTurn:
    """Result of a single user turn through the diagnostic harness."""

    reply: str
    traces: list[ToolTrace] = field(default_factory=list)
    fallback_mode: str = ""  # "" | "snapshot" | "mock"
    warning: str = ""
    steps_used: int = 0
    usage: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "reply": self.reply,
            "traces": [t.to_dict() for t in self.traces],
            "fallback_mode": self.fallback_mode,
            "warning": self.warning,
            "steps_used": self.steps_used,
            "usage": self.usage,
        }
