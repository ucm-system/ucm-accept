"""统一离线资产包（AssetHub）的发现与解析。

一个资产包 = 固定目录结构的文件夹 + manifest.json（SHA256 清单）：

    ucm-assets/
    ├── manifest.json                 # scripts/prepare_assets.py --assets-dir <包> 生成
    ├── tokenizers/<model>/           # tokenizer 本体（目录名 = config 里的模型名）
    ├── datasets/
    │   ├── multiturn/*.jsonl         # 多轮预设（覆盖包内置同名文件）
    │   └── accuracy/…                # 可选：自定义精度数据集
    ├── evalscope-cache/              # EvalScope 缓存（GPQA/GSM8K/LongBench/工具调用/AgentX）
    └── modelscope-cache/             # ModelScope 缓存（与 EvalScope 配套）

不同交付形态共用同一个包，接入方式见 docs/offline-build.md：

- Docker：构建时 COPY 进镜像，或运行时 ``-v <包>:/opt/ucm-accept/assets:ro``
- deb/rpm：安装到 /opt/ucm-accept/assets（固定路径，自动发现）
- Windows exe / portable tar：把包目录改名为 assets/ 放在 exe 同级（自动发现）
- wheel / 手工部署：设置环境变量 UCM_ASSETS_DIR，或配置 ``app.assets_dir``

本模块只依赖标准库，供 config / engine / doctor 复用。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from .utils import sha256_file

ENV_VAR = "UCM_ASSETS_DIR"
DEFAULT_LINUX_ROOT = Path("/opt/ucm-accept/assets")
PACK_HINT_DIRS = ("tokenizers", "datasets", "evalscope-cache", "modelscope-cache",
                  "hf-cache")

# EvalScope 精度数据集短名 → ModelScope 仓库 ID（与 scripts/fetch_datasets.py 保持一致）
ACCURACY_REPO_IDS: dict[str, str] = {
    "gpqa_diamond": "AI-ModelScope/gpqa_diamond",
    "gsm8k": "AI-ModelScope/gsm8k",
    "longbench_v2": "ZhipuAI/LongBench-v2",
    "general_fc": "evalscope/GeneralFunctionCall-Test",
}

# EvalScope 多轮 ShareGPT 场景 → swift/sharegpt 仓库内的离线 JSONL 文件名
SHAREGPT_FILES: dict[str, str] = {
    "share_gpt_zh_multi_turn": "common_zh_70k.jsonl",
    "share_gpt_en_multi_turn": "common_en_70k.jsonl",
    "share_gpt_zh": "common_zh_70k.jsonl",
    "share_gpt_en": "common_en_70k.jsonl",
}


def candidate_roots(configured: str | None = None) -> list[Path]:
    """资产包的可能位置，按优先级排列。"""
    roots: list[Path] = []
    env_value = os.environ.get(ENV_VAR, "").strip()
    if env_value:
        roots.append(Path(env_value).expanduser())
    if configured and str(configured).strip():
        roots.append(Path(str(configured)).expanduser())
    exe_dir = Path(sys.executable).resolve().parent
    roots.append(exe_dir / "assets")
    if getattr(sys, "frozen", False):
        # PyInstaller onefile 解包目录与 onedir 的 _internal 上级
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            roots.append(Path(meipass) / "assets")
        roots.append(exe_dir)
    roots.append(DEFAULT_LINUX_ROOT)
    roots.append(Path(__file__).resolve().parent / "resources" / "assets")
    return roots


def is_pack(root: Path) -> bool:
    """判定一个目录是否像资产包：有 manifest 或包含标准子目录。"""
    if not root.is_dir():
        return False
    if (root / "manifest.json").exists():
        return True
    return any((root / name).is_dir() for name in PACK_HINT_DIRS)


def find_assets_root(configured: str | None = None) -> Path | None:
    """返回第一个实际存在的资产包目录；找不到返回 None。"""
    for root in candidate_roots(configured):
        try:
            if is_pack(root):
                return root.resolve()
        except OSError:  # noqa: PERF203 - 路径不可访问时尝试下一个候选
            continue
    return None


def resolve_in_hub(root: Path, relative: str) -> Path | None:
    """在资产包内解析相对路径；允许只写名字，自动补标准子目录。

    绝对路径返回 None（由调用方自行处理）。
    """
    rel = Path(relative)
    if rel.is_absolute():
        return None
    candidates = [
        root / rel,
        root / "tokenizers" / rel,
        root / "datasets" / rel,
        root / "datasets" / "multiturn" / rel,
    ]
    for candidate in candidates:
        try:
            if candidate.exists():
                return candidate.resolve()
        except OSError:
            continue
    return None


def cache_env(root: Path) -> dict[str, str]:
    """资产包内的数据集缓存 → EvalScope 环境变量。"""
    env: dict[str, str] = {}
    mapping = (
        ("evalscope-cache", "EVALSCOPE_CACHE"),
        ("modelscope-cache", "MODELSCOPE_CACHE"),
        ("hf-cache", "HF_HUB_CACHE"),
        ("hf-cache/datasets", "HF_DATASETS_CACHE"),
    )
    for cache_dir, var in mapping:
        candidate = root / cache_dir
        if candidate.is_dir():
            env[var] = str(candidate.resolve())
    return env


def evalscope_dataset_dir(root: Path) -> str:
    """资产包内 EvalScope snapshot 数据集缓存根（evalscope --dataset-dir 直读，离线不访问 hub）。

    evalscope loader 的 cache_root = <dataset_dir>/datasets，snapshot 由联网预热发布。
    """
    candidate = root / "evalscope-cache"
    if candidate.is_dir():
        return str(candidate.resolve())
    return ""


def verify_manifest(
    root: Path,
    *,
    limit_problems: int = 5,
    check_hash: bool = True,
) -> tuple[int, list[str]]:
    """按 manifest.json 校验资产包；返回 (文件总数, 问题列表)。

    ``check_hash=False`` 时仅核对文件是否存在及体积是否与清单一致（6GB+ 资产包
    毫秒级完成，供 Web GUI 状态面板与快速自检使用）；导入与完整自检仍执行 SHA256。
    """
    manifest_path = root / "manifest.json"
    if not manifest_path.exists():
        return 0, ["缺少 manifest.json（用 scripts/prepare_assets.py 生成）"]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return 0, [f"manifest.json 无法读取：{exc}"]
    assets = manifest.get("assets", [])
    if not isinstance(assets, list):
        return 0, ["manifest.json 格式异常：assets 不是列表"]
    problems: list[str] = []
    for asset in assets:
        path = root / str(asset.get("path", ""))
        if not path.exists():
            problems.append(f"缺失：{asset.get('path')}")
            continue
        expected = asset.get("sha256")
        if check_hash and expected:
            actual = sha256_file(path)
            if actual != expected:
                problems.append(f"哈希不一致：{asset.get('path')}")
        elif not check_hash:
            expected_size = asset.get("size")
            if expected_size is not None:
                try:
                    actual_size = path.stat().st_size
                    if actual_size != int(expected_size):
                        problems.append(
                            f"体积不一致：{asset.get('path')}（实际 {actual_size} / 清单 {expected_size}）"
                        )
                except OSError:
                    problems.append(f"无法读取：{asset.get('path')}")
        if len(problems) >= limit_problems:
            break
    return len(assets), problems


def describe(root: Path | None) -> str:
    """资产包来源说明（doctor / 日志用）。"""
    if root is None:
        return "未发现资产包"
    return str(root)


def _dir_has_real_files(path: Path) -> bool:
    """判断目录中是否至少存在一个非隐藏真实文件（递归一层即可）。"""
    if not path.is_dir():
        return False
    for child in path.iterdir():
        if child.name.startswith("."):
            continue
        if child.is_file():
            return True
        if child.is_dir() and any(not sub.name.startswith(".") for sub in child.iterdir()):
            return True
    return False


def find_sdk_snapshot(root: Path, dataset_id: str) -> str:
    """定位资产包内 ModelScope SDK snapshot（兼容多种缓存目录布局）。

    dataset_id 可传完整仓库 ID（如 ``AI-ModelScope/gsm8k``）或已知 EvalScope 短名
    （如 ``gsm8k``，自动通过 ``ACCURACY_REPO_IDS`` 映射）；兼容以下布局：
      1. ``<cache>/datasets/<org>--<repo>/snapshots/<revision>``（ModelScope SDK 标准布局）
      2. ``<cache>/datasets/<org>--<repo>/``（平铺直接落盘）
      3. ``<cache>/datasets/<org>/<repo>/``（nested org/repo 布局）
      4. ``<cache>/hub/datasets/...``（新版 ModelScope SDK hub 布局）
    root 可传资产包根（自动下钻 modelscope-cache）或 MODELSCOPE_CACHE 本身。
    返回有效数据目录，未找到返回空串。
    """
    resolved_id = ACCURACY_REPO_IDS.get(dataset_id, dataset_id)
    repo_dir_name = resolved_id.replace("/", "--")
    org_parts = resolved_id.split("/", 1) if "/" in resolved_id else None
    candidates = [
        root / "modelscope-cache" / "datasets",
        root / "modelscope-cache" / "hub" / "datasets",
        root / "datasets",
        root / "hub" / "datasets",
    ]
    for ds_root in candidates:
        if not ds_root.is_dir():
            continue
        dir_candidates = [ds_root / repo_dir_name]
        if org_parts:
            dir_candidates.append(ds_root / org_parts[0] / org_parts[1])
        # 未指定 org 前缀时兼容匹配 *--<dataset_id>
        if "/" not in resolved_id:
            suffix = f"--{resolved_id}".lower()
            dir_candidates.extend(
                sorted(p for p in ds_root.iterdir() if p.is_dir() and p.name.lower().endswith(suffix))
            )
        for repo_dir in dir_candidates:
            if not repo_dir.is_dir():
                continue
            snapshots = repo_dir / "snapshots"
            if snapshots.is_dir():
                revisions = sorted((p for p in snapshots.iterdir() if p.is_dir()), reverse=True)
                for revision_dir in revisions:
                    if _dir_has_real_files(revision_dir):
                        return str(revision_dir.resolve())
            if _dir_has_real_files(repo_dir):
                return str(repo_dir.resolve())
    return ""


AGENTX_TRACE_REPOS = {
    "256k": "evalscope/cc-traces-weka-062126-256k",
    "full": "evalscope/cc-traces-weka-062126",
}


def find_agentx_traces(root: Path, variant: str) -> str:
    """定位资产包内的 AgentX traces 目录（支持 256k / full）。

    依次查找 ModelScope 缓存 snapshot、datasets/agentx/<variant> 与旧版 evalscope-cache/agentx。
    """
    v = "full" if str(variant or "").strip().lower() in {"full", "1m"} else "256k"
    repo = AGENTX_TRACE_REPOS[v]
    hit = find_sdk_snapshot(root, repo)
    if hit:
        return hit
    direct_candidates = [
        root / "datasets" / "agentx" / v,
        root / "evalscope-cache" / "agentx" / v,
    ]
    if v == "full":
        direct_candidates.append(root / "evalscope-cache" / "agentx")
    for cand in direct_candidates:
        if cand.is_dir() and any(cand.rglob("traces.jsonl")):
            return str(cand.resolve())
    return ""


def find_accuracy_dataset_dir(root: Path, dataset: str) -> str:
    """定位资产包内精度数据集本地目录（优先物化镜像 ``datasets/accuracy/<name>/``，
    其次回退 ``modelscope-cache`` 内的 SDK snapshot）。未找到返回空串。
    """
    materialized = root / "datasets" / "accuracy" / dataset
    if materialized.is_dir() and any(materialized.iterdir()):
        return str(materialized.resolve())
    return find_sdk_snapshot(root, dataset)


def find_sharegpt_file(root: Path, dataset_name: str) -> Path | None:
    """定位资产包内 ShareGPT 离线数据文件（``common_zh_70k.jsonl`` / ``common_en_70k.jsonl``）。

    先查 ``datasets/multiturn/<file>``，再查 ``modelscope-cache`` 中 ``swift/sharegpt`` 的
    SDK snapshot 与平铺缓存目录；传给 ``evalscope perf --dataset-path`` 后可零网络秒级加载。
    """
    filename = SHAREGPT_FILES.get(str(dataset_name or "").strip())
    if not filename:
        return None
    direct_candidates = [
        root / "datasets" / "multiturn" / filename,
        root / "modelscope-cache" / "datasets" / "swift" / "sharegpt" / filename,
    ]
    snap = find_sdk_snapshot(root, "swift/sharegpt")
    if snap:
        direct_candidates.insert(1, Path(snap) / filename)
    for candidate in direct_candidates:
        try:
            if candidate.is_file() and candidate.stat().st_size > 0:
                return candidate.resolve()
        except OSError:
            continue
    return None


def builtin_tokenizers(root: Path) -> list[str]:
    """资产包内可用的内置 tokenizer 名称列表（tokenizers/ 下的一级目录）。"""
    base = root / "tokenizers"
    if not base.is_dir():
        return []
    return sorted(p.name for p in base.iterdir() if p.is_dir())

