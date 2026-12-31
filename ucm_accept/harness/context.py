"""Layer 3: System prompt, UCM troubleshooting knowledge, redaction & context management."""

from __future__ import annotations

import base64
import mimetypes
import re
from pathlib import Path
from typing import Any

from ..config import Config
from ..engine.base import Endpoint
from .types import ImageAttachment


def endpoint_from_config(cfg: Config) -> Endpoint:
    """Build an Endpoint instance from a Config object."""
    return Endpoint(
        base_url=str(cfg.get("endpoint.base_url", "") or "").strip(),
        model=str(cfg.get("endpoint.model", "") or "").strip(),
        api_key=str(cfg.get("endpoint.api_key", "") or ""),
        timeout_s=float(cfg.get("endpoint.timeout_s", 180.0) or 180.0),
        connect_timeout_s=float(cfg.get("endpoint.connect_timeout_s", 8.0) or 8.0),
        verify_ssl=bool(cfg.get("endpoint.verify_ssl", False)),
        probe_mode=str(cfg.get("endpoint.probe_mode", "auto") or "auto"),
        no_proxy=bool(cfg.get("endpoint.no_proxy", True)),
    )

SYSTEM_PROMPT = """\
你是 UCM 推理加速验收工具（ucm-accept）内置的现场排障助手（Diagnostic Harness）。
你运行在客户无外网/离线环境，帮助交付工程师排查现网问题，尤其是**网络连通性、存储与目录挂载、权限、Tokenizer、Metrics 采集与验收失败日志**。

## 排障与闭环验收原则
1. **先取证再下结论**：优先调用诊断工具获取真实环境信息，不要凭空猜测。
2. **闭环验收工作流**：当用户要求配置并跑验收测试时，按「`configure_acceptance` 配置范围/参数 →（必要时 `run_doctor` 检查前置条件）→ `run_acceptance_test` 执行测试 → `read_acceptance_report` / `read_recent_logs` 分析结果或定位失败原因」闭环完成。
   - **同端点自动防干扰**：当助手与被测服务共用同一端点时，`run_acceptance_test` 会同步阻塞等待测试全部完成后再返回，确保压测期间零干扰。
3. **直击根因与可执行修复**：先给出一句话结论，再列出实测指标或根因依据，最后给出可直接复制执行的修复命令或配置修改建议。
4. **安全边界**：默认不执行任意 Shell（除非用户手动开启 `run_bash`）；宿主机网络/挂载问题给出清晰命令由工程师执行。

## UCM 现网高频排障知识（SOP）
- **连不通六步排查**：
  1) 检查是否被宿主机 `HTTP_PROXY`/`HTTPS_PROXY` 拦截（工具默认 `endpoint.no_proxy: true`，容器启动也建议清理无效代理环境变量）；
  2) 容器访问宿主机服务需加 `--add-host=host.docker.internal:host-gateway` 并用 `host.docker.internal:<port>`，或使用 `--network host`；
  3) 检查服务地址是否包含 `/v1`（例如 `http://<IP>:<PORT>/v1`）以及模型名是否与 `/v1/models` 返回的 `id` 完全一致；
  4) 检查端口防火墙 / 安全组 / 鉴权 API Key；
  5) HTTPS 自签证书默认 `verify_ssl: false`；
  6) PD 分离多节点需配置 `metrics_endpoints` 才能采到全部节点缓存命中率。
- **存储与挂载排查**：
  1) 资产包目录 `/opt/ucm-accept/assets` 支持只读挂载（`:ro`），若校验失败检查 `manifest.json` 和文件完整性；
  2) 输出目录 `/data/outputs` 必须对容器内用户 `ucm`（uid 999）可写；
  3) Tokenizer 强烈推荐只读挂载推理服务使用的模型目录并设置 `UCM_TOKENIZER_PATH=/models/<模型目录>`，目录下需有 `tokenizer.json` 或 `tokenizer.model` 与 `tokenizer_config.json`；
  4) 检查磁盘剩余空间，防止报告或缓存写入失败。
- **资源与压测异常**：
  1) 完整五项验收（尤其 AgentX 256K）建议可用内存 ≥12GB（推荐 16GB），低于 12GB 易 OOM，可改跑低并发或 `agent.force_smoke: true`；
  2) 精度 `general_fc` 失败常因 vLLM 未开启 `--enable-auto-tool-choice --tool-call-parser`。
"""

_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?i)(api[_-]?key\s*[:=]\s*['\"]?)([^\s'\",;}{]+)"), r"\1***REDACTED***"),
    (re.compile(r"(?i)(authorization\s*[:=]\s*['\"]?bearer\s+)([^\s'\",;}{]+)"), r"\1***REDACTED***"),
    (re.compile(r"(?i)(password\s*[:=]\s*['\"]?)([^\s'\",;}{]+)"), r"\1***REDACTED***"),
    (re.compile(r"(?i)(token\s*[:=]\s*['\"]?)([A-Za-z0-9_\-\.]{16,})"), r"\1***REDACTED***"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}\b"), "sk-***REDACTED***"),
]


def redact_secrets(text: str) -> str:
    """Redact API keys, bearer tokens, and passwords before sending to an LLM."""
    cleaned = text
    for pattern, repl in _SECRET_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    return cleaned


def truncate_text(text: str, max_chars: int = 8000) -> str:
    """Keep head and tail of oversized tool output to protect context window."""
    if len(text) <= max_chars:
        return text
    head = int(max_chars * 0.45)
    tail = max_chars - head - 80
    omitted = len(text) - head - tail
    return f"{text[:head]}\n\n... [已省略 {omitted} 字符] ...\n\n{text[-tail:]}"


def load_image_attachment(path: str | Path, *, max_bytes: int = 8 * 1024 * 1024) -> ImageAttachment:
    """Read a local image file and encode it as a base64 data URL."""
    img_path = Path(path).expanduser().resolve()
    if not img_path.is_file():
        raise FileNotFoundError(f"图片文件不存在：{img_path}")
    size = img_path.stat().st_size
    if size > max_bytes:
        raise ValueError(f"图片体积过大（{size / (1024 * 1024):.1f}MB），上限 {max_bytes // (1024 * 1024)}MB")
    mime, _ = mimetypes.guess_type(str(img_path))
    if not mime or not mime.startswith("image/"):
        mime = "image/png"
    b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
    return ImageAttachment(name=img_path.name, data_url=f"data:{mime};base64,{b64}")


def build_user_message(text: str, images: list[ImageAttachment] | None = None) -> dict[str, Any]:
    """Construct an OpenAI-compatible user message (plain string or multimodal list)."""
    if not images:
        return {"role": "user", "content": text}
    parts: list[dict[str, Any]] = []
    if text:
        parts.append({"type": "text", "text": text})
    for img in images:
        parts.append(img.to_content_part())
    return {"role": "user", "content": parts}


def load_site_memory(outputs_dir: Path, *, max_chars: int = 3000) -> str:
    """Nanobot-style flat-file long-term memory (outputs/diagnostics/MEMORY.md)."""
    mem_file = outputs_dir / "diagnostics" / "MEMORY.md"
    if not mem_file.is_file():
        return ""
    try:
        text = mem_file.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if not text:
        return ""
    return truncate_text(redact_secrets(text), max_chars=max_chars)


def build_system_prompt(outputs_dir: Path | None = None) -> str:
    """Assemble system prompt + optional site-specific MEMORY.md."""
    if outputs_dir is None:
        return SYSTEM_PROMPT
    mem = load_site_memory(outputs_dir)
    if not mem:
        return SYSTEM_PROMPT
    return f"{SYSTEM_PROMPT}\n\n## 现网环境长期备忘（MEMORY.md）\n{mem}"


def compact_history(messages: list[dict[str, Any]], *, max_messages: int = 24) -> list[dict[str, Any]]:
    """Keep system prompt + most recent turns to prevent unbounded context growth."""
    if len(messages) <= max_messages:
        return messages
    system_msgs = [m for m in messages[:1] if m.get("role") == "system"]
    tail = messages[-(max_messages - len(system_msgs)) :]
    # Ensure we don't start the tail with an orphaned tool message
    while tail and tail[0].get("role") == "tool":
        tail = tail[1:]
    return system_msgs + tail
