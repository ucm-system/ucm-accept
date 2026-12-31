"""Layer 4 & 5: Core Agent Loop, Guardrails, Tool-Calling Fallback, and Session State."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..config import Config
from ..engine.base import Endpoint
from ..engine.chat import ChatClient, ChatResponse
from ..errors import ConnectionError as UCMConnectionError
from .context import (
    build_system_prompt,
    build_user_message,
    compact_history,
    endpoint_from_config,
    redact_secrets,
)
from .tools import ToolRegistry, build_default_tools
from .types import HarnessTurn, ImageAttachment, ToolTrace


def _is_tool_unsupported_error(message: str) -> bool:
    lowered = message.lower()
    markers = (
        "tool",
        "auto-tool-choice",
        "tool-call-parser",
        "function calling",
        "functions is not supported",
        "http 400",
        "http 422",
    )
    return any(m in lowered for m in markers)


def _is_vision_unsupported_error(message: str) -> bool:
    lowered = message.lower()
    markers = (
        "image_url",
        "multimodal",
        "vision",
        "image is not supported",
        "does not support image",
        "cannot read image",
        "invalid content type",
    )
    return any(m in lowered for m in markers)


def _parse_tool_args(raw_args: Any) -> dict[str, Any]:
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str):
        text = raw_args.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
            return parsed if isinstance(parsed, dict) else {"raw": text}
        except json.JSONDecodeError:
            return {"raw": text}
    return {}


class DiagnosticHarness:
    """Layered diagnostic agent harness with read-only tools, guardrails, and graceful fallback.

    Layers:
      1. Types (`types.py`)
      2. Tool Registry & Dispatch (`tools.py`)
      3. Context, SOP Knowledge & Redaction (`context.py`)
      4. Core ReAct/Tool-Calling Loop (`loop.py`)
      5. Guardrails (step budget, error circuit-breaker, interference warning, tool/vision fallback)
    """

    def __init__(
        self,
        config_provider: Callable[[], Config],
        *,
        registry: ToolRegistry | None = None,
        log_provider: Callable[[], list[str]] | None = None,
        is_running_provider: Callable[[], bool] | None = None,
        service_provider: Callable[[], Any] | None = None,
        progress_sink: Callable[[Any], None] | None = None,
        override_endpoint: Endpoint | None = None,
        mock_mode: bool = False,
        allow_bash: bool = False,
        enabled_tools: set[str] | None = None,
        max_steps: int = 8,
        max_tokens: int = 2048,
    ) -> None:
        self._config_provider = config_provider
        self._log_provider = log_provider
        self._is_running_provider = is_running_provider
        self._service_provider = service_provider
        self.override_endpoint = override_endpoint
        self.mock_mode = mock_mode
        self.allow_bash = bool(allow_bash)
        self.enabled_tools = set(enabled_tools) if enabled_tools is not None else None
        self.max_steps = max(1, min(max_steps, 12))
        self.max_tokens = max_tokens
        self.registry = registry or build_default_tools(
            config_provider,
            log_provider=log_provider,
            service_provider=service_provider,
            same_endpoint_provider=self.is_same_endpoint,
            progress_sink=progress_sink,
        )
        self.messages: list[dict[str, Any]] = [
            {"role": "system", "content": build_system_prompt(config_provider().report_dir)}
        ]
        self._tools_supported: bool | None = None

    def is_same_endpoint(self) -> bool:
        """Return True when the assistant uses the same base_url as the system under test."""
        if self.override_endpoint is None:
            return True
        sut = endpoint_from_config(self._config_provider())
        return self.override_endpoint.base_url.rstrip("/") == sut.base_url.rstrip("/")

    def active_tool_names(self) -> set[str]:
        all_names = set(self.registry.names())
        allowed = (all_names & self.enabled_tools) if self.enabled_tools is not None else set(all_names)
        if not self.allow_bash:
            allowed.discard("run_bash")
        return allowed

    def reset(self) -> None:
        self.messages = [{"role": "system", "content": build_system_prompt(self._config_provider().report_dir)}]
        self._tools_supported = None

    def export_state(self) -> dict[str, Any]:
        """Serialize session messages (without raw base64 image blobs) for disk persistence."""
        compact_msgs: list[dict[str, Any]] = []
        for m in self.messages:
            if m.get("role") == "system":
                continue
            content = m.get("content")
            if isinstance(content, list):
                text_only = "\n".join(
                    p.get("text", "") if p.get("type") == "text" else "[图片附件]"
                    for p in content
                    if isinstance(p, dict)
                )
                compact_msgs.append({"role": m.get("role"), "content": text_only})
            elif m.get("role") in ("user", "assistant") and str(content or "").strip():
                compact_msgs.append({"role": m.get("role"), "content": str(content)})
        return {"messages": compact_msgs, "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")}

    def load_state(self, data: dict[str, Any]) -> None:
        self.reset()
        for m in data.get("messages") or []:
            if isinstance(m, dict) and m.get("role") in ("user", "assistant"):
                self.messages.append({"role": m["role"], "content": str(m.get("content") or "")})
        self.messages = compact_history(self.messages)

    def active_endpoint(self) -> Endpoint:
        if self.override_endpoint is not None:
            return self.override_endpoint
        return endpoint_from_config(self._config_provider())

    def interference_warning(self) -> str:
        if self._is_running_provider is None or not self._is_running_provider():
            return ""
        if not self.is_same_endpoint():
            return ""
        return "当前正在执行验收测试，调用被测 LLM 端点可能影响并发性能、延迟与 KV Cache 命中率指标；建议测试结束后再问，或配置独立辅助模型端点。"

    def collect_preflight_snapshot(
        self,
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> tuple[str, list[ToolTrace]]:
        """Deterministic read-only snapshot used for fallback mode or /doctor command."""
        traces: list[ToolTrace] = []
        sections: list[str] = []
        for idx, (tool_name, tool_args) in enumerate(
            [
                ("check_network_connectivity", {}),
                ("check_storage_mounts", {}),
                ("read_recent_logs", {"lines": 60}),
            ],
            start=1,
        ):
            started = time.perf_counter()
            if on_event:
                on_event({"type": "tool_start", "step": idx, "tool": tool_name, "arguments": tool_args})
            res = self.registry.execute(tool_name, tool_args)
            dur = (time.perf_counter() - started) * 1000
            trace = ToolTrace(
                step=idx,
                tool=tool_name,
                arguments=tool_args,
                ok=res.ok,
                summary=res.output[:240],
                duration_ms=dur,
            )
            traces.append(trace)
            if on_event:
                on_event({"type": "tool_done", "trace": trace.to_dict()})
            sections.append(f"### {tool_name}\n{res.output}")
        return "\n\n".join(sections), traces

    def _run_mock_turn(
        self,
        user_text: str,
        images: list[ImageAttachment] | None,
        warning: str,
        on_event: Callable[[dict[str, Any]], None] | None,
        stream: bool = False,
    ) -> HarnessTurn:
        snapshot, traces = self.collect_preflight_snapshot(on_event=on_event)
        img_note = f"（已收到 {len(images)} 张图片附件）" if images else ""
        reply = (
            f"### 现网排障结论（模拟模式）{img_note}\n\n"
            f"针对你的问题 **「{user_text}」**，已完成本地只读巡检，整理关键排查项如下：\n\n"
            "| 巡检项 | 工具 | 状态 | 说明 |\n"
            "|---|---|---|---|\n"
            "| 网络与端点 | `check_network_connectivity` | 已采集 | 检查代理、DNS、端口与 `/metrics` |\n"
            "| 存储与挂载 | `check_storage_mounts` | 已采集 | 检查 `outputs` 可写性、磁盘空间与 Tokenizer |\n"
            "| 运行日志 | `read_recent_logs` | 已采集 | 读取最近日志与报错堆栈 |\n\n"
            "#### 推荐排查命令\n"
            "```bash\n"
            "# 1. 绕过代理验证推理服务与模型列表\n"
            "curl -sS --noproxy '*' http://127.0.0.1:8801/v1/models | jq .\n\n"
            "# 2. 检查容器挂载与输出目录权限（uid 999）\n"
            "ls -ld /data/outputs /opt/ucm-accept/assets && df -h /data/outputs\n"
            "```\n\n"
            "> 提示：当前为 `[模拟排障助手]`，收集了 "
            f"{len(snapshot)} 字符真实本机环境信息。点击右上角 **「独立端点」** 或去掉 `--mock` 即可接入真实 LLM。"
        )
        if stream and on_event:
            # Smooth typewriter chunks for mock preview
            chunk_size = 12
            for i in range(0, len(reply), chunk_size):
                on_event({"type": "delta", "content": reply[i : i + chunk_size]})
                time.sleep(0.012)
        self.messages.append(build_user_message(user_text, images))
        self.messages.append({"role": "assistant", "content": reply})
        self.messages = compact_history(self.messages)
        return HarnessTurn(
            reply=reply,
            traces=traces,
            fallback_mode="mock",
            warning=warning,
            steps_used=1,
        )

    def _chat(
        self,
        client: ChatClient,
        messages: list[dict[str, Any]],
        *,
        use_tools: bool,
        stream: bool = False,
        on_delta: Callable[[str], None] | None = None,
    ) -> ChatResponse:
        active = self.active_tool_names()
        tools = self.registry.openai_schemas(active) if (use_tools and active) else None
        if stream:
            return client.chat_stream(
                messages,
                max_tokens=self.max_tokens,
                temperature=0.1,
                timeout=90.0,
                tools=tools,
                on_delta=on_delta,
            )
        return client.chat(
            messages,
            max_tokens=self.max_tokens,
            temperature=0.1,
            timeout=90.0,
            tools=tools,
        )

    def run_turn(
        self,
        user_text: str,
        *,
        images: list[ImageAttachment] | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        stream: bool = False,
    ) -> HarnessTurn:
        """Execute one user turn through the layered loop with guardrails and fallback."""
        warning = self.interference_warning()
        if warning and on_event:
            on_event({"type": "warning", "message": warning})
        if self.mock_mode:
            return self._run_mock_turn(user_text, images, warning, on_event, stream=stream)

        ep = self.active_endpoint()
        if not ep.base_url or not ep.model:
            msg = "尚未配置推理服务地址（base_url）或模型名称（model），请先在左侧填写端点信息或指定独立辅助模型端点。"
            if stream and on_event:
                on_event({"type": "delta", "content": msg})
            return HarnessTurn(reply=msg, warning=warning)

        client = ChatClient(ep)
        self.messages = compact_history(self.messages)
        user_msg = build_user_message(user_text, images)
        working = list(self.messages) + [user_msg]
        traces: list[ToolTrace] = []
        usage_total: dict[str, int] = {}
        consecutive_tool_errors = 0

        def _emit_delta(chunk: str) -> None:
            if on_event:
                on_event({"type": "delta", "content": redact_secrets(chunk)})

        # If we already know the server doesn't support tools, go straight to snapshot fallback
        if self._tools_supported is False:
            return self._run_snapshot_fallback(client, user_text, images, warning, on_event, stream=stream)

        for step in range(1, self.max_steps + 1):
            try:
                resp = self._chat(
                    client,
                    working,
                    use_tools=True,
                    stream=stream,
                    on_delta=_emit_delta if stream else None,
                )
                self._tools_supported = True
            except UCMConnectionError as exc:
                err_msg = str(exc)
                if images and _is_vision_unsupported_error(err_msg):
                    msg = (
                        f"当前模型（{ep.model}）不支持图片输入，请改用文字描述或粘贴报错日志，"
                        f"或切换到支持多模态视觉的模型。\n\n原始报错：{err_msg}"
                    )
                    if stream and on_event:
                        on_event({"type": "delta", "content": msg})
                    return HarnessTurn(reply=msg, traces=traces, warning=warning, steps_used=step)
                if step == 1 and _is_tool_unsupported_error(err_msg):
                    self._tools_supported = False
                    return self._run_snapshot_fallback(client, user_text, images, warning, on_event, stream=stream)
                msg = f"调用模型失败：{err_msg}"
                if stream and on_event:
                    on_event({"type": "delta", "content": msg})
                return HarnessTurn(reply=msg, traces=traces, warning=warning, steps_used=step)

            for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
                if isinstance(resp.usage.get(k), int):
                    usage_total[k] = usage_total.get(k, 0) + resp.usage[k]

            if not resp.tool_calls:
                final_text = redact_secrets(resp.content or "（模型未返回文本内容）")
                working.append({"role": "assistant", "content": final_text})
                self.messages = compact_history(working)
                return HarnessTurn(
                    reply=final_text,
                    traces=traces,
                    warning=warning,
                    steps_used=step,
                    usage=usage_total,
                )

            # Append assistant tool-call message
            working.append(
                {
                    "role": "assistant",
                    "content": resp.content or "",
                    "tool_calls": resp.tool_calls,
                }
            )

            for call in resp.tool_calls:
                fn = call.get("function") or {}
                tool_name = str(fn.get("name") or "")
                tool_args = _parse_tool_args(fn.get("arguments"))
                call_id = str(call.get("id") or f"call_{step}_{tool_name}")

                if on_event:
                    on_event({"type": "tool_start", "step": step, "tool": tool_name, "arguments": tool_args})
                started = time.perf_counter()
                if tool_name not in self.active_tool_names():
                    from .types import ToolResult

                    res = ToolResult(
                        ok=False,
                        output=f"工具 {tool_name} 当前未启用（如需执行 Shell 命令请在设置中手动开启 Bash 权限）。",
                    )
                else:
                    res = self.registry.execute(tool_name, tool_args)
                dur = (time.perf_counter() - started) * 1000
                trace = ToolTrace(
                    step=step,
                    tool=tool_name,
                    arguments=tool_args,
                    ok=res.ok,
                    summary=res.output[:300],
                    duration_ms=dur,
                )
                traces.append(trace)
                if on_event:
                    on_event({"type": "tool_done", "trace": trace.to_dict()})

                if not res.ok:
                    consecutive_tool_errors += 1
                else:
                    consecutive_tool_errors = 0

                working.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "name": tool_name,
                        "content": res.output,
                    }
                )

            # Guardrail: circuit breaker on repeated tool errors
            if consecutive_tool_errors >= 3:
                working.append(
                    {
                        "role": "user",
                        "content": "工具连续调用失败已触发熔断，请基于目前已收集的信息直接给出排障结论与建议命令。",
                    }
                )
                break

        # Final synthesis turn without tools when step budget is exhausted
        try:
            final_resp = self._chat(
                client,
                working,
                use_tools=False,
                stream=stream,
                on_delta=_emit_delta if stream else None,
            )
            final_text = redact_secrets(final_resp.content or "已达到最大诊断步数限制。")
        except UCMConnectionError as exc:
            final_text = f"已完成 {len(traces)} 次工具诊断，但最终总结调用失败：{exc}"
            if stream and on_event:
                on_event({"type": "delta", "content": final_text})
        working.append({"role": "assistant", "content": final_text})
        self.messages = compact_history(working)
        return HarnessTurn(
            reply=final_text,
            traces=traces,
            warning=warning,
            steps_used=self.max_steps,
            usage=usage_total,
        )

    def _run_snapshot_fallback(
        self,
        client: ChatClient,
        user_text: str,
        images: list[ImageAttachment] | None,
        warning: str,
        on_event: Callable[[dict[str, Any]], None] | None,
        *,
        stream: bool = False,
    ) -> HarnessTurn:
        """Graceful fallback when the LLM server doesn't enable OpenAI tools/function calling."""
        if on_event:
            on_event({"type": "fallback", "mode": "snapshot"})
        snapshot, traces = self.collect_preflight_snapshot(on_event=on_event)
        enriched = (
            f"用户问题：{user_text}\n\n"
            "（当前推理服务未开启 Tool Calling，系统已自动采集如下环境快照，请直接基于此给出排障结论与修复建议）\n\n"
            f"{snapshot}"
        )
        working = list(self.messages) + [build_user_message(enriched, images)]

        def _emit_delta(chunk: str) -> None:
            if on_event:
                on_event({"type": "delta", "content": redact_secrets(chunk)})

        try:
            resp = self._chat(
                client,
                working,
                use_tools=False,
                stream=stream,
                on_delta=_emit_delta if stream else None,
            )
            reply = redact_secrets(resp.content or "（模型未返回内容）")
        except UCMConnectionError as exc:
            err_msg = str(exc)
            if images and _is_vision_unsupported_error(err_msg):
                reply = f"当前模型不支持图片输入，请粘贴文字报错信息后重试。\n\n原始报错：{err_msg}"
            else:
                reply = f"降级模式调用模型失败：{err_msg}\n\n已采集环境快照摘要：\n{snapshot[:1500]}"
            if stream and on_event:
                on_event({"type": "delta", "content": reply})
            return HarnessTurn(
                reply=reply,
                traces=traces,
                fallback_mode="snapshot",
                warning=warning,
                steps_used=1,
            )

        self.messages.append(build_user_message(user_text, images))
        self.messages.append({"role": "assistant", "content": reply})
        self.messages = compact_history(self.messages)
        return HarnessTurn(
            reply=reply,
            traces=traces,
            fallback_mode="snapshot",
            warning=warning,
            steps_used=1,
            usage=resp.usage or {},
        )

    def export_conversation(self, title: str = "session") -> Path:
        """Export current troubleshooting session to outputs/diagnostics/."""
        lines = [f"# UCM 现网排障记录（{time.strftime('%Y-%m-%d %H:%M:%S')}）\n"]
        for msg in self.messages:
            role = msg.get("role")
            if role == "system":
                continue
            content = msg.get("content")
            if isinstance(content, list):
                text_parts = [p.get("text", "[图片]") if p.get("type") == "text" else "[图片附件]" for p in content if isinstance(p, dict)]
                content_str = "\n".join(text_parts)
            else:
                content_str = str(content or "")
            if role == "user":
                lines.append(f"## 提问\n\n{redact_secrets(content_str)}\n")
            elif role == "assistant" and content_str.strip():
                lines.append(f"## 排障助手回复\n\n{redact_secrets(content_str)}\n")
        res = self.registry.execute(
            "export_diag_note",
            {"title": title, "content": "\n".join(lines)},
        )
        if not res.ok:
            raise RuntimeError(res.output)
        return Path(res.data["path"])
