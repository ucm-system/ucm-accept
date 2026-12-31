"""tokenizer 的 chat_template 检测与兜底补全（issue #8）。

部分内置/自定义 tokenizer 不带 Jinja ``chat_template``（``tokenizer_config.json``
里没有 ``chat_template`` 字段，也没有 ``chat_template.jinja``），而 EvalScope 的
``perf`` / 多轮 / SLA 数据集生成会调用 ``tokenizer.apply_chat_template(...)`` 统计
prompt token 数，缺失时直接抛 ``ValueError``。

本模块负责：

- ``has_chat_template``：判断本地 tokenizer 目录是否已具备可用模板（含 Kimi-K3 这类
  通过 ``tokenization_kimi.py`` 的 Python 方法重写 ``apply_chat_template`` 的模型）；
- ``ensure_chat_template``：缺失时在运行目录生成一个 tokenizer 覆盖目录（链接/复制
  原文件 + 补一个同族 ``chat_template.jinja``），不修改只读资产包；
- ``supplement_chat_template``：构建资产包时直接补齐 ``tokenizers/<模型>/`` 下的模板。

同族模板随包内置在 ``resources/chat_templates/``（取自各模型官方仓库，纯文本，
离线可用）；未知模型回落到通用 ChatML 模板，保证 apply_chat_template 至少可用。
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from pathlib import Path

TEMPLATE_DIR = Path(__file__).resolve().parent / "resources" / "chat_templates"
CHAT_TEMPLATE_FILES = ("chat_template.jinja", "chat_template.json")

# 模型名（小写包含匹配）→ 同族官方模板文件。按顺序匹配，先具体后通用。
_FAMILY_TEMPLATES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("deepseek",), "deepseek.jinja"),
    (("glm", "chatglm", "zhipu"), "glm.jinja"),
    (("minimax",), "minimax.jinja"),
    # Kimi-K3 / K3.1 自带 tokenization_kimi.py 的 Python apply_chat_template 实现，
    # 不走 Jinja 模板；K2.x / 未知 Kimi 使用 K2.7-Code 的官方模板。
    (("kimi-k2", "kimi-k1", "moonshot"), "kimi.jinja"),
    (("qwen",), "qwen.jinja"),
)
_GENERIC_TEMPLATE = "chatml.jinja"

# Kimi-K3 系列的 tokenizer 通过自定义 tokenization_kimi.py 实现 apply_chat_template，
# 必须随 tokenizer 一起下载/复制这些辅助文件，否则 AutoTokenizer 直接加载失败。
KIMI_PYTHON_TEMPLATE_FILES = ("tokenization_kimi.py", "encoding_k3.py")


def _has_config_template(config_path: Path) -> bool:
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    template = data.get("chat_template")
    if isinstance(template, str):
        return bool(template.strip())
    if isinstance(template, list):
        return bool(template)
    return False


def _has_python_template(tokenizer_dir: Path) -> bool:
    """Kimi-K3 等模型在 tokenization_kimi.py 里用 Python 重写了 apply_chat_template。"""
    tokenizer_py = tokenizer_dir / "tokenization_kimi.py"
    if not tokenizer_py.is_file():
        return False
    try:
        text = tokenizer_py.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return "def apply_chat_template" in text


def has_chat_template(tokenizer_dir: str | Path) -> bool:
    """本地 tokenizer 目录是否已有可用的聊天模板（或 Python 模板实现）。

    非目录路径（模型 ID、不存在的路径）无法本地判断，按「可用」处理，不阻断。
    """
    path = Path(tokenizer_dir)
    if not path.is_dir():
        return True
    if _has_config_template(path / "tokenizer_config.json"):
        return True
    for name in CHAT_TEMPLATE_FILES:
        candidate = path / name
        try:
            if candidate.is_file() and candidate.stat().st_size > 0:
                return True
        except OSError:
            continue
    return _has_python_template(path)


def template_for_name(name: str) -> Path:
    """按模型名选择内置的同族模板；未知模型回落到通用 ChatML 模板。"""
    lowered = str(name or "").lower()
    for needles, filename in _FAMILY_TEMPLATES:
        if any(needle in lowered for needle in needles):
            candidate = TEMPLATE_DIR / filename
            if candidate.is_file():
                return candidate
    return TEMPLATE_DIR / _GENERIC_TEMPLATE


def _patch_null_template(config_path: Path) -> None:
    """配置里显式写了 ``chat_template: null`` 时移除该键，避免覆盖同目录的 jinja 文件。"""
    if not config_path.is_file():
        return
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(data, dict):
        return
    if "chat_template" in data and not data.get("chat_template"):
        data.pop("chat_template", None)
        try:
            # overlay 内文件可能是向只读/校验资产包建立的软链，必须先断链再写本地副本，
            # 避免篡改源资产包（破坏 SHA256）或在 Docker :ro 挂载下静默写入失败。
            if config_path.is_symlink():
                config_path.unlink()
            config_path.write_text(
                json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
        except OSError:
            pass


def _link_or_copy(source: Path, target: Path) -> None:
    if target.exists() or target.is_symlink():
        return
    if source.is_dir():
        shutil.copytree(source, target)
        return
    try:
        target.symlink_to(source.resolve())
    except OSError:
        shutil.copy2(source, target)


def ensure_chat_template(
    tokenizer_path: str | Path,
    work_dir: str | Path,
    *,
    emit: Callable[[str], None] | None = None,
) -> str:
    """确保传入 EvalScope 的本地 tokenizer 目录带 chat_template。

    - 已有模板（或 Python 模板实现 / 非本地目录）：原样返回；
    - 缺失：在 ``work_dir/tokenizer/<目录名>/`` 下生成覆盖目录（原文件软链或复制，
      再补同族 ``chat_template.jinja``），返回覆盖目录路径。

    只读资产包（Docker ``:ro`` 挂载）不会被修改。
    """
    path = Path(str(tokenizer_path)).expanduser()
    if not path.is_dir() or has_chat_template(path):
        return str(tokenizer_path)
    overlay = Path(work_dir) / "tokenizer" / path.name
    template_file = overlay / "chat_template.jinja"
    if not template_file.is_file():
        overlay.mkdir(parents=True, exist_ok=True)
        for item in path.iterdir():
            # 跳过 ModelScope 下载残留的元数据目录
            if item.name.startswith("."):
                continue
            _link_or_copy(item, overlay / item.name)
        _patch_null_template(overlay / "tokenizer_config.json")
        template = template_for_name(path.name)
        shutil.copy2(template, template_file)
        if emit:
            emit(
                f"tokenizer 缺少 chat_template，已补充同族模板 {template.name}"
                f"（{path.name} → 运行目录覆盖，不修改资产包）"
            )
    return str(overlay)


def supplement_chat_template(tokenizer_dir: str | Path) -> str:
    """构建资产包时直接补齐 tokenizer 目录的 chat_template。

    返回 ``"present"``（已有）、``"added:<模板名>"``（已补）或 ``"skip-python"``
    （Python 模板实现，无需 Jinja）。
    """
    path = Path(tokenizer_dir)
    if not path.is_dir():
        return "missing-dir"
    if _has_config_template(path / "tokenizer_config.json"):
        return "present"
    for name in CHAT_TEMPLATE_FILES:
        candidate = path / name
        if candidate.is_file() and candidate.stat().st_size > 0:
            return "present"
    if _has_python_template(path):
        return "skip-python"
    template = template_for_name(path.name)
    if not template.is_file():
        return "missing-template"
    _patch_null_template(path / "tokenizer_config.json")
    shutil.copy2(template, path / "chat_template.jinja")
    return f"added:{template.name}"
