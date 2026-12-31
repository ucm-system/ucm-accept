from __future__ import annotations

import json
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from ..errors import ConnectionError
from .base import Endpoint, ProbeResult

_CONTEXT_KEYS = (
    "max_model_len",
    "max_context_length",
    "context_length",
    "context_window",
    "max_input_tokens",
)


@dataclass
class ChatResponse:
    content: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    latency_ms: float = 0.0
    raw: dict[str, Any] = field(default_factory=dict)


def _extract_context(entry: dict[str, Any]) -> int | None:
    for key in _CONTEXT_KEYS:
        value = entry.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return int(value)
        if isinstance(value, str) and value.strip().isdigit() and int(value.strip()) > 0:
            return int(value.strip())
    for container in ("meta", "metadata", "config", "limits"):
        nested = entry.get(container)
        if isinstance(nested, dict):
            found = _extract_context(nested)
            if found:
                return found
    return None


class ChatClient:
    """极简 OpenAI 兼容客户端（标准库实现，便于离线与投标现场排障）。"""

    def __init__(self, endpoint: Endpoint):
        self.endpoint = endpoint

    # ------------------------------------------------------------------ http
    def _ssl_context(self) -> ssl.SSLContext | None:
        if self.endpoint.chat_url.startswith("https://") and not self.endpoint.verify_ssl:
            return ssl._create_unverified_context()  # noqa: S323 - 客户内网自签证书是常态
        return None

    def _opener(self) -> urllib.request.OpenerDirector:
        """验收请求一律直连端点：urllib 默认读系统代理，现场 HTTP_PROXY 会把
        验收请求拦去网关（502/504，用户实测）。no_proxy=False 时走系统代理。

        SSL 上下文只能经 HTTPSHandler 传进去——OpenerDirector.open() 不接受
        context 关键字（那是 urlopen 的参数），早先照搬 urlopen 的写法会让
        每一个真实请求直接 TypeError。
        """
        handlers: list = []
        if self.endpoint.no_proxy:
            handlers.append(urllib.request.ProxyHandler({}))
        context = self._ssl_context()
        if context is not None:
            handlers.append(urllib.request.HTTPSHandler(context=context))
        return urllib.request.build_opener(*handlers)

    def _request(
        self,
        method: str,
        url: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        data = None
        headers = {"Accept": "application/json", "User-Agent": "ucm-accept/1.1"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self.endpoint.api_key:
            headers["Authorization"] = f"Bearer {self.endpoint.api_key}"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener().open(
                request,
                timeout=timeout or self.endpoint.timeout_s,
            ) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as exc:
            body = exc.read() if hasattr(exc, "read") else b""
            return exc.code, dict(exc.headers or {}), body
        except urllib.error.URLError as exc:
            raise ConnectionError(f"无法连接服务 {url}：{exc.reason}") from exc
        except TimeoutError as exc:
            raise ConnectionError(f"连接服务超时（{timeout or self.endpoint.timeout_s}s）：{url}") from exc

    @staticmethod
    def _json(body: bytes) -> dict[str, Any]:
        try:
            parsed = json.loads(body.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    # ----------------------------------------------------------------- model
    def list_models(self, timeout: float | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        status, _, body = self._request("GET", self.endpoint.models_url, timeout=timeout)
        parsed = self._json(body)
        if status != 200:
            detail = body.decode("utf-8", errors="replace")[:300]
            raise ConnectionError(f"/models 返回 HTTP {status}：{detail or '无响应内容'}")
        entries = parsed.get("data") or parsed.get("models") or []
        if not isinstance(entries, list):
            entries = []
        return [entry for entry in entries if isinstance(entry, dict)], parsed

    def find_context_window(self, entries: list[dict[str, Any]]) -> int | None:
        model = self.endpoint.model
        for entry in entries:
            if entry.get("id") == model or entry.get("model") == model:
                found = _extract_context(entry)
                if found:
                    return found
        if len(entries) == 1:
            return _extract_context(entries[0])
        return None

    # ------------------------------------------------------------------ chat
    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        max_tokens: int = 512,
        temperature: float = 0.0,
        timeout: float | None = None,
        tools: list[dict[str, Any]] | None = None,
    ) -> ChatResponse:
        payload: dict[str, Any] = {
            "model": self.endpoint.model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": False,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        started = time.perf_counter()
        status, _, body = self._request("POST", self.endpoint.chat_url, payload, timeout=timeout)
        latency_ms = (time.perf_counter() - started) * 1000
        parsed = self._json(body)
        if status != 200:
            detail = body.decode("utf-8", errors="replace")[:500]
            raise ConnectionError(f"对话请求失败（HTTP {status}）：{detail or '无响应内容'}")
        if "error" in parsed:
            raise ConnectionError(f"服务返回错误：{parsed['error']}")
        choices = parsed.get("choices") or []
        message = (choices[0] or {}).get("message", {}) if choices else {}
        content = message.get("content") or ""
        if isinstance(content, list):
            content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
        tool_calls = message.get("tool_calls") or []
        return ChatResponse(
            content=str(content),
            tool_calls=[call for call in tool_calls if isinstance(call, dict)],
            usage=parsed.get("usage") or {},
            latency_ms=latency_ms,
            raw=parsed,
        )

    def chat_stream(
        self,
        messages: list[dict[str, Any]],
        *,
        max_tokens: int = 512,
        temperature: float = 0.0,
        timeout: float | None = None,
        tools: list[dict[str, Any]] | None = None,
        on_delta: Any = None,
    ) -> ChatResponse:
        """OpenAI-compatible SSE streaming chat; falls back cleanly to non-stream JSON if server ignores stream."""
        payload: dict[str, Any] = {
            "model": self.endpoint.model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": True,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Accept": "text/event-stream, application/json",
            "Content-Type": "application/json",
            "User-Agent": "ucm-accept/1.1",
        }
        if self.endpoint.api_key:
            headers["Authorization"] = f"Bearer {self.endpoint.api_key}"
        request = urllib.request.Request(self.endpoint.chat_url, data=data, headers=headers, method="POST")
        started = time.perf_counter()
        content_parts: list[str] = []
        tool_acc: dict[int, dict[str, Any]] = {}
        usage: dict[str, Any] = {}
        try:
            with self._opener().open(request, timeout=timeout or self.endpoint.timeout_s) as response:
                ctype = str(response.headers.get("Content-Type", "")).lower()
                if "application/json" in ctype and "event-stream" not in ctype:
                    body = response.read()
                    parsed = self._json(body)
                    choices = parsed.get("choices") or []
                    message = (choices[0] or {}).get("message", {}) if choices else {}
                    text = str(message.get("content") or "")
                    if text and on_delta:
                        on_delta(text)
                    return ChatResponse(
                        content=text,
                        tool_calls=[c for c in (message.get("tool_calls") or []) if isinstance(c, dict)],
                        usage=parsed.get("usage") or {},
                        latency_ms=(time.perf_counter() - started) * 1000,
                        raw=parsed,
                    )

                for raw_line in response:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line or line.startswith(":"):
                        continue
                    if not line.startswith("data:"):
                        continue
                    chunk_str = line[5:].strip()
                    if chunk_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(chunk_str)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(chunk.get("usage"), dict):
                        usage = chunk["usage"]
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    delta = (choices[0] or {}).get("delta") or {}
                    text_delta = delta.get("content")
                    if isinstance(text_delta, str) and text_delta:
                        content_parts.append(text_delta)
                        if on_delta:
                            on_delta(text_delta)
                    for tc in delta.get("tool_calls") or []:
                        if not isinstance(tc, dict):
                            continue
                        idx = int(tc.get("index", 0))
                        entry = tool_acc.setdefault(
                            idx,
                            {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                        )
                        if tc.get("id"):
                            entry["id"] = str(tc["id"])
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            entry["function"]["name"] += str(fn["name"])
                        if fn.get("arguments"):
                            entry["function"]["arguments"] += str(fn["arguments"])
        except urllib.error.HTTPError as exc:
            body = exc.read() if hasattr(exc, "read") else b""
            detail = body.decode("utf-8", errors="replace")[:500]
            raise ConnectionError(f"对话请求失败（HTTP {exc.code}）：{detail or '无响应内容'}") from exc
        except urllib.error.URLError as exc:
            raise ConnectionError(f"无法连接服务 {self.endpoint.chat_url}：{exc.reason}") from exc
        except TimeoutError as exc:
            raise ConnectionError(
                f"连接服务超时（{timeout or self.endpoint.timeout_s}s）：{self.endpoint.chat_url}"
            ) from exc

        tool_calls = [tool_acc[i] for i in sorted(tool_acc)]
        return ChatResponse(
            content="".join(content_parts),
            tool_calls=tool_calls,
            usage=usage,
            latency_ms=(time.perf_counter() - started) * 1000,
        )

    # ----------------------------------------------------------------- probe
    def probe(self) -> ProbeResult:
        mode = self.endpoint.probe_mode or "auto"
        models: list[dict[str, Any]] = []
        context: int | None = None
        started = time.perf_counter()
        model_error = ""
        if mode in {"auto", "models"}:
            try:
                models, _ = self.list_models(timeout=self.endpoint.connect_timeout_s)
                context = self.find_context_window(models)
                elapsed = (time.perf_counter() - started) * 1000
                ids = [str(entry.get("id") or entry.get("model") or "") for entry in models]
                ids = [item for item in ids if item]
                if ids and self.endpoint.model not in ids:
                    sample = "、".join(ids[:5]) + ("…" if len(ids) > 5 else "")
                    return ProbeResult(
                        connected=False,
                        message=f"服务连通，但模型列表中未找到 {self.endpoint.model}（服务端模型：{sample}）",
                        latency_ms=elapsed,
                        models=ids,
                        context_window=context,
                        detail=f"GET {self.endpoint.models_url}",
                    )
                elif ids:
                    message = f"服务连通（{self.endpoint.model}）"
                else:
                    message = "服务连通（/models 未返回模型列表）"
                return ProbeResult(
                    connected=True,
                    message=message,
                    latency_ms=elapsed,
                    models=ids,
                    context_window=context,
                    detail=f"GET {self.endpoint.models_url}",
                )
            except ConnectionError as exc:
                model_error = str(exc)
                if mode == "models":
                    return ProbeResult(connected=False, message=model_error)

        try:
            response = self.chat(
                [{"role": "user", "content": "ping"}],
                max_tokens=1,
                timeout=self.endpoint.connect_timeout_s,
            )
            elapsed = (time.perf_counter() - started) * 1000
            return ProbeResult(
                connected=True,
                message=f"服务连通（对话接口握手成功，{len(response.content)} 字符响应）",
                latency_ms=elapsed,
                models=[],
                context_window=context,
                detail=f"POST {self.endpoint.chat_url}",
            )
        except ConnectionError as exc:
            message = str(exc)
            if model_error:
                message = f"{model_error}；{message}"
            return ProbeResult(connected=False, message=message, latency_ms=None, models=[])

    def detect_context(self) -> int | None:
        try:
            models, _ = self.list_models(timeout=self.endpoint.connect_timeout_s)
        except ConnectionError:
            return None
        return self.find_context_window(models)

    def probe_tool_calling(self) -> tuple[bool, str]:
        """轻量探测服务是否支持 OpenAI tools 参数（供 general_fc 预检告警，不阻断）。"""
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "ping_tool",
                    "description": "Connectivity check tool",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ]
        try:
            self.chat(
                [{"role": "user", "content": "ping"}],
                max_tokens=1,
                timeout=self.endpoint.connect_timeout_s,
                tools=tools,
            )
            return True, "支持工具调用（tools 参数可用）"
        except ConnectionError as exc:
            msg = str(exc)
            lowered = msg.lower()
            if "tool" in lowered or "auto-tool-choice" in lowered or "parser" in lowered or "http 400" in lowered or "http 422" in lowered:
                return False, (
                    "服务未启用工具调用（general_fc 可能失败）；"
                    "vLLM 请添加 --enable-auto-tool-choice --tool-call-parser hermes，或取消勾选工具调用数据集"
                )
            return False, f"工具调用探测失败：{msg[:160]}"
