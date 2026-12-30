#!/usr/bin/env python3
"""下载离线资源（tokenizer / 数据集 / AgentX traces）并组装 UCM 资产包数据层。

双源：ModelScope（默认，多轮/AgentX/精度全支持）与 HuggingFace（tokenizer 与
精度数据集备用源）。下载完成后把本机缓存复制进资产包：

  <assets-dir>/tokenizers/<模型名>/   ← tokenizer 全量文件（HF 格式）
  <assets-dir>/evalscope-cache/      ← ~/.cache/evalscope       （AgentX traces）
  <assets-dir>/modelscope-cache/     ← ~/.cache/modelscope      （精度 + 多轮 + swe_smith）
  <assets-dir>/hf-cache/             ← ~/.cache/huggingface     （HF 源的数据集）

离线验收时 UCM_ASSETS_DIR 指向包根，缓存环境变量由资产包发现机制注入。
清单文件（--manifest，packaging/assets-manifest.json）定义默认要下载的内容；
CLI 参数可覆盖。资源清单变更 → push 触发 download-assets 工作流重新打包。
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TOKENIZER_FILES = (
    "tokenizer.json", "tokenizer_config.json", "vocab.json", "merges.txt",
    "special_tokens_map.json", "added_tokens.json", "chat_template.jinja",
    "tokenizer.model", "preprocessor_config.json",
    # Kimi 系列自定义 tokenizer（TikTokenTokenizer）：缺这些文件 AutoTokenizer 直接加载失败
    "tokenization_kimi.py", "tiktoken.model", "encoding_k3.py", "media_utils.py",
    "tool_declaration_ts.py", "kimi_k3_processor.py", "kimi_k25_processor.py",
    "kimi_k3_vision_processing.py", "kimi_k25_vision_processing.py",
)

DEFAULT_MANIFEST = {
    "tokenizers": ["Qwen/Qwen2.5-0.5B-Instruct"],
    "datasets": ["gsm8k", "gpqa_diamond", "longbench_v2", "general_fc"],
    "multiturn_scenarios": ["share_gpt_zh_multi_turn", "share_gpt_en_multi_turn"],
    "include_agentx": False,
    # 256k = ≤256K 过滤版；full = 完整未裁剪 1M 全量版
    "agentx_variants": ["256k", "full"],
}

CACHE_ROOTS = {
    "evalscope-cache": Path.home() / ".cache" / "evalscope",
    "modelscope-cache": Path.home() / ".cache" / "modelscope",
    "hf-cache": Path.home() / ".cache" / "huggingface",
}


def load_manifest(path: Path | None) -> dict[str, Any]:
    if path and path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        merged = dict(DEFAULT_MANIFEST)
        merged.update({k: v for k, v in data.items() if v is not None})
        return merged
    return dict(DEFAULT_MANIFEST)


def download_tokenizer(repo: str, source: str, dest_root: Path) -> Path | None:
    """下载 tokenizer 仓库并提取 HF 格式文件到 dest_root/<模型名>/。"""
    model_name = repo.rsplit("/", 1)[-1]
    dest = dest_root / model_name
    dest.mkdir(parents=True, exist_ok=True)
    local_dir: Path | None = None
    if source in ("modelscope", "auto"):
        try:
            from modelscope import snapshot_download
            patterns = list(TOKENIZER_FILES)
            local_dir = Path(snapshot_download(repo, allow_patterns=patterns))
            print(f"  modelscope 下载完成（仅 tokenizer 文件）：{local_dir}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"  modelscope 下载失败（{exc}）", flush=True)
            if source == "modelscope":
                return None
    if local_dir is None:
        try:
            from huggingface_hub import snapshot_download as hf_snapshot
            local_dir = Path(hf_snapshot(repo, allow_patterns=list(TOKENIZER_FILES)))
            print(f"  huggingface 下载完成：{local_dir}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"  huggingface 下载失败（{exc}）", flush=True)
            return None
    picked = 0
    for item in sorted(local_dir.rglob("*")):
        if item.is_file() and item.name in TOKENIZER_FILES:
            shutil.copy2(item, dest / item.name)
            picked += 1
    if not picked:
        print("  警告：下载内容中未识别到 tokenizer 文件")
        return None
    # 部分 checkpoint 不自带 chat_template（如 DeepSeek-V4-Flash/Pro）：构建期直接
    # 补齐同族官方模板，避免现场 EvalScope apply_chat_template 抛 ValueError（issue #8）。
    from ucm_accept.tokenizer import supplement_chat_template

    status = supplement_chat_template(dest)
    if status.startswith("added:"):
        print(f"  已补充 chat_template：{status.split(':', 1)[1]}", flush=True)
    elif status == "missing-template":
        print("  警告：缺少内置 chat_template 模板文件，未能补齐", flush=True)
    print(f"  tokenizer 就绪：{dest}（{picked} 个文件，模板 {status}）", flush=True)
    return dest


def _parse_failed(output: str) -> bool:
    """evalscope 参数级错误（argparse usage/unrecognized）——必失败且与端点无关。"""
    markers = ("unrecognized arguments", "invalid choice", "the following arguments are required")
    return any(marker in output for marker in markers)


def trigger_dataset_download(evalscope_bin: str, dataset: str, source: str,
                             work_dir: Path, tokenizer_path: str) -> tuple[bool, str]:
    """用必失败的 api-url 触发数据集下载（下载先于请求，缓存落盘）。"""
    cmd = [evalscope_bin, "eval", "--model", "mock-model",
           "--api-url", "http://127.0.0.1:9/v1",
           "--datasets", dataset, "--work-dir", str(work_dir / dataset),
           "--no-timestamp", "--limit", "1"]
    if source == "huggingface":
        cmd += ["--dataset-hub", "hf"]
    if tokenizer_path:
        cmd += ["--tokenizer-path", tokenizer_path]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
    output = proc.stdout + proc.stderr
    if _parse_failed(output):
        return False, output[-300:]
    # 退出码必然非 0（api-url 不可达是设计使然）：失败的是请求，不是下载。
    # 缓存是否就绪由调用方检查缓存目录，这里只表示“触发完成”。
    return True, output[-300:]


def _dir_size(path: Path) -> int:
    if not path.is_dir():
        return 0
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())


def trigger_multiturn_download(evalscope_bin: str, scenario: str, source: str,
                               work_dir: Path, tokenizer_path: str) -> tuple[bool, str]:
    """触发多轮场景数据集下载（仅 modelscope 源——场景内置下载源）。"""
    if source == "huggingface":
        print(f"  跳过 {scenario}：多轮场景数据集仅 modelscope 源", flush=True)
        return True, "skipped"
    cmd = [evalscope_bin, "perf", "--dataset", scenario, "--multi-turn",
           "--model", "mock-model", "--parallel", "1", "--number", "1",
           "--min-turns", "1", "--max-turns", "1",
           "--outputs-dir", str(work_dir / scenario), "--no-timestamp",
           "--no-test-connection"]
    if tokenizer_path:
        cmd += ["--tokenizer-path", tokenizer_path]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    output = proc.stdout + proc.stderr
    if _parse_failed(output) or "is required" in output:
        return False, output[-200:]
    return True, output[-200:]


def trigger_agentx_download(evalscope_bin: str, source: str, work_dir: Path,
                            tokenizer_path: str = "", api_url: str = "",
                            variant: str = "full") -> tuple[bool, str]:
    """下载 AgentX traces。成功标准 = 缓存落盘（打包只依赖数据）。

    缓存体量稳定后提前结束触发进程：没有活端点时 benchmark 阶段只会空转，
    有活端点时 benchmark 结果也不影响组包（端到端验证属于验收工具自身的职责）。

    variant 必须两个都拉：工具在目标上下文 ≥128K 时选 256k 变体，资源包若只带
    full，离线跑 AgentX 会去 ModelScope 在线解析仓库（内网直接失败）。
    """
    if source == "huggingface":
        print("  跳过 agentx：traces 下载仅 modelscope 源", flush=True)
        return True, "skipped"
    cmd = [evalscope_bin, "perf",
           "--scenario", json.dumps({"name": "agentx", "variant": variant}),
           "--model", "mock-model", "--parallel", "1", "--duration", "900",
           "--outputs-dir", str(work_dir / f"agentx-{variant}"), "--no-timestamp",
           "--no-test-connection",
           "--tokenizer-path", tokenizer_path]
    if api_url:
        cmd += ["--url", api_url]
    # 两个变体写各自的 ModelScope 仓库目录；早先统一量 ~/.cache/evalscope/agentx，
    # 第二个变体会把第一个的体积当成自己的「就绪」，结果下载到 4% 就被掐掉。
    repo = {"full": "evalscope--cc-traces-weka-062126",
            "256k": "evalscope--cc-traces-weka-062126-256k"}[variant]
    cache_dir = Path.home() / ".cache" / "modelscope" / "datasets" / repo
    legacy_dir = Path.home() / ".cache" / "evalscope" / "agentx"
    proc = subprocess.Popen(cmd, start_new_session=True)
    deadline = time.monotonic() + 2700
    while True:
        time.sleep(10)
        # legacy 目录里放的是 full 变体的 traces，256k 不能拿它当就绪
        ready = _traces_complete(cache_dir) or (variant == "full" and _traces_complete(legacy_dir))
        exited = proc.poll() is not None
        if ready and not exited:
            print("   traces 文件已完整落盘，提前结束触发进程（跳过 benchmark 阶段）", flush=True)
            _kill_group(proc)
            break
        if exited:
            break
        if time.monotonic() > deadline:
            print("   触发超时（45 分钟），终止", flush=True)
            _kill_group(proc)
            break
    ok = _traces_complete(cache_dir) or (variant == "full" and _traces_complete(legacy_dir))
    size = _dir_size(cache_dir)
    print(f"   {variant} traces 缓存 {size / 1e9:.2f} GB"
          + ("（完整）" if ok else "（不完整：缺 traces.jsonl 或仍是 .incomplete）"),
          flush=True)
    return ok, f"cache_bytes={size}"


def _traces_complete(root: Path) -> bool:
    """AgentX traces 是否已完整落盘。

    只看体积稳定会被下载卡顿骗过去（v1.5.7 两次都把 256k 下到一半掐掉，包里留下
    traces.jsonl.incomplete）。必须存在完整的 traces.jsonl 且体积够大。
    """
    if not root.is_dir():
        return False
    for path in root.rglob("traces.jsonl"):
        try:
            if path.stat().st_size > 100_000_000 and not list(path.parent.glob("*.incomplete")):
                return True
        except OSError:
            continue
    return False


def _kill_group(proc: subprocess.Popen) -> None:
    """连同子进程一起收掉：evalscope 会派生 aiperf 服务，只 terminate 父进程会留孤儿。"""
    import os
    import signal

    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        proc.terminate()
    try:
        proc.wait(timeout=20)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            proc.kill()


ACCURACY_REPO_IDS = {
    "gpqa_diamond": "AI-ModelScope/gpqa_diamond",
    "gsm8k": "AI-ModelScope/gsm8k",
    "longbench_v2": "ZhipuAI/LongBench-v2",
    "general_fc": "evalscope/GeneralFunctionCall-Test",
}

def _gsm8k_configs_yaml(dest: Path) -> str:
    """按物化后的实际 parquet 文件生成 configs 声明（README 内嵌 hub 约定）。

    datasets 库对本地目录的 config yaml 仅从 README.md 读取，且 data_files
    只接受 list-of-{split,path}（不接受通配符）。
    """
    rels = sorted(str(pth.relative_to(dest)) for pth in dest.rglob("*.parquet"))
    def pick(prefix: str) -> str:
        return next(r for r in rels if r.startswith(prefix))
    return (
        "configs:\n"
        "  - config_name: main\n"
        "    data_files:\n"
        f"      - split: train\n        path: {pick('main/train')}\n"
        f"      - split: test\n        path: {pick('main/test')}\n"
        "  - config_name: socratic\n"
        "    data_files:\n"
        f"      - split: train\n        path: {pick('socratic/train')}\n"
        f"      - split: test\n        path: {pick('socratic/test')}\n"
    )




def materialize_accuracy(assets_dir: Path, datasets: list[str]) -> None:
    """把精度数据集物化为普通数据目录（<pack>/datasets/accuracy/<name>/）。

    离线验收经 evalscope --dataset-args 的 local_path 加载本地镜像（BenchmarkMeta
    明确支持本地镜像完全替换远程源），规避 modelscope SDK 的网络优先探测。
    """
    from modelscope.hub.snapshot_download import snapshot_download

    keep_suffixes = {".json", ".jsonl", ".parquet", ".yaml", ".csv"}
    for name in datasets:
        repo = ACCURACY_REPO_IDS.get(name)
        if not repo:
            print(f"  跳过 {name}：无物化映射", flush=True)
            continue
        dest = assets_dir / "datasets" / "accuracy" / name
        if (dest / "README.md").exists() or any(dest.glob("*.parquet")) or (dest / "train.jsonl").exists():
            print(f"  {name}: 已物化，跳过", flush=True)
            continue
        try:
            snap = Path(snapshot_download(repo, repo_type="dataset"))
        except Exception as exc:  # noqa: BLE001
            print(f"  {name}: 物化失败（{exc}）", flush=True)
            continue
        dest.mkdir(parents=True, exist_ok=True)
        count = 0
        for f in snap.rglob("*"):
            if f.is_file() and (f.suffix in keep_suffixes or f.name == "dataset_infos.json"):
                target = dest / f.relative_to(snap)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, target)
                count += 1
        if name == "gsm8k":
            yaml_text = _gsm8k_configs_yaml(dest)
            (dest / "gsm8k.yaml").write_text(yaml_text, encoding="utf-8")
            (dest / "README.md").write_text("---\n" + yaml_text + "---\n", encoding="utf-8")
        size = sum(x.stat().st_size for x in dest.rglob("*") if x.is_file())
        print(f"  {name}: 物化 {count} 个文件（{size / 1048576:.1f} MB）→ {dest}", flush=True)


def patch_dataset_infos_dtype(assets_dir: Path) -> int:
    """给缓存快照里 legacy dataset_infos.json 的 Value 特征补 dtype 字段。

    上游数据集仓库的 dataset_infos.json 由老版 datasets 生成（Value 无 dtype）；
    datasets>=4.x 的 Value.__init__ 必需 dtype——evalscope 的缓存加载路径
    （modelscope-cache 快照目录）解析它时直接 TypeError，导致 gpqa_diamond /
    general_fc 等带 legacy 元数据的数据集崩溃（盲测确认）。
    修复：递归补 "dtype": "string"，并移除 legacy splits 段（无计数量，datasets>=4.8
    verify_splits 必崩）——对所有 datasets 版本免疫。返回补丁文件数。
    """

    def fix(node):
        patched = 0
        if isinstance(node, dict):
            if node.get("_type") == "Value" and not node.get("dtype"):
                node["dtype"] = "string"
                patched += 1
            for value in node.values():
                patched += fix(value)
        elif isinstance(node, list):
            for value in node:
                patched += fix(value)
        return patched

    def fix_file(data):
        """返回 (patched_count, 移除的 legacy splits 段数)。

        splits 段可能出现在任意层级（新版有 dataset_infos 包裹，legacy 直接顶层或
        配置层级且无 num_examples/num_bytes）——递归移除全部 "splits" 键，
        datasets>=4.8 verify_splits 才不会以 expected=0 校验实际样本而崩
        （容器盲测实测：仅清顶层不够，配置层级的 splits 段仍会崩）。
        """
        n = fix(data)
        removed = 0
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                if "splits" in node:
                    del node["splits"]
                    removed += 1
                stack += list(node.values())
            elif isinstance(node, list):
                stack += node
        return n, removed

    count = 0
    targets = []
    for cache_dir in ("modelscope-cache", "evalscope-cache"):
        base = assets_dir / cache_dir
        if base.is_dir():
            targets += list(base.rglob("dataset_infos.json"))
    acc = assets_dir / "datasets" / "accuracy"
    if acc.is_dir():
        targets += list(acc.rglob("dataset_infos.json"))
    for path in targets:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        n, removed = fix_file(data)
        if n or removed:
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            count += 1
    return count


def assemble(assets_dir: Path, move: bool = False) -> None:
    """把本机缓存放进资产包数据层（覆盖式，保留 tokenizers/）。

    move=True（CI 用）：同卷 rename，零额外磁盘占用——runner 磁盘有限，
    复制模式会让缓存在包内再翻一倍；源缓存是临时产物，移动后无需保留。
    本地默认复制，~/.cache 保持可用。
    """
    for dest_name, cache_root in CACHE_ROOTS.items():
        if not cache_root.is_dir():
            print(f"跳过 {dest_name}：{cache_root} 不存在", flush=True)
            continue
        dest = assets_dir / dest_name
        dest.mkdir(parents=True, exist_ok=True)
        for item in cache_root.iterdir():
            target = dest / item.name
            if move:
                if target.exists():
                    shutil.rmtree(target) if target.is_dir() else target.unlink()
                shutil.move(str(item), str(target))
            elif item.is_dir():
                if target.exists():
                    shutil.rmtree(target)
                shutil.copytree(item, target, symlinks=True)
            else:
                shutil.copy2(item, target)
        print(f"已{'移动' if move else '复制'} {dest_name} ← {cache_root}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="下载离线资源并组装 UCM 资产包数据层")
    parser.add_argument("--assets-dir", required=True, help="资产包根目录")
    parser.add_argument("--manifest", default="packaging/assets-manifest.json",
                        help="资源清单文件（定义 tokenizer/数据集，CLI 参数可覆盖）")
    parser.add_argument("--source", choices=["modelscope", "huggingface", "auto"],
                        default="auto", help="下载源（auto=modelscope 失败回退 hf）")
    parser.add_argument("--tokenizer-repo", default=None,
                        help="tokenizer 仓库 id，逗号分隔（覆盖清单），如 Qwen/Qwen3-0.6B,ZhipuAI/GLM-5.3")
    parser.add_argument("--datasets", default=None,
                        help="精度数据集列表（逗号分隔，覆盖清单）")
    parser.add_argument("--no-multiturn", action="store_true", help="跳过多轮场景下载")
    parser.add_argument("--include-agentx", action="store_true", help="下载 AgentX traces（256k + full/1M 全量版）")
    parser.add_argument("--agentx-variants", default=None,
                        help="要下载的 AgentX traces 变体（逗号分隔，默认 256k,full；1m 等价 full）")
    parser.add_argument("--agentx-api-url", default="",
                        help="AgentX benchmark 的被测端点（留空 = 只下载 traces 后失败退出）")
    parser.add_argument("--evalscope-bin", default="evalscope")
    parser.add_argument("--move-caches", action="store_true",
                        help="组装时移动缓存（同卷 rename，省磁盘；CI 用）")
    parser.add_argument("--skip-cache-copy", action="store_true", help="只下载不组装（调试用）")
    args = parser.parse_args()

    assets_dir = Path(args.assets_dir).resolve()
    assets_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = Path(args.manifest).resolve()
    manifest = load_manifest(manifest_path if manifest_path.exists() else None)

    tokenizer_repos = ([x.strip() for x in args.tokenizer_repo.split(",") if x.strip()]
                       if args.tokenizer_repo else list(manifest.get("tokenizers", [])))
    datasets = ([x.strip() for x in args.datasets.split(",") if x.strip()]
                if args.datasets else list(manifest.get("datasets", [])))
    scenarios = [] if args.no_multiturn else list(manifest.get("multiturn_scenarios", []))
    include_agentx = args.include_agentx or bool(manifest.get("include_agentx"))
    work_dir = assets_dir / ".fetch-work"
    work_dir.mkdir(parents=True, exist_ok=True)

    results: list[tuple[str, bool]] = []

    # ---- tokenizer ----
    for repo in tokenizer_repos:
        print(f"== tokenizer {repo}（源 {args.source}）...", flush=True)
        dest = download_tokenizer(repo, args.source, assets_dir / "tokenizers")
        results.append((f"tokenizer:{repo}", dest is not None))

    # ---- 精度数据集 ----
    for dataset in datasets:
        print(f"== 数据集 {dataset}（源 {args.source}）...", flush=True)
        ok, tail = trigger_dataset_download(args.evalscope_bin, dataset, args.source,
                                            work_dir, "")
        results.append((f"dataset:{dataset}", ok))
        print("   缓存就绪" if ok else "   下载阶段失败（缓存可能已部分落盘）", flush=True)

    # ---- 精度数据集物化（local_path 本地镜像，供离线 --dataset-args）----
    for name in datasets:
        materialize_accuracy(assets_dir, [name])

    # ---- 多轮场景 ----
    tokenizer_path = ""
    tokenizer_root = assets_dir / "tokenizers"
    if tokenizer_root.is_dir():
        first = sorted(p for p in tokenizer_root.iterdir() if p.is_dir())
        tokenizer_path = str(first[0]) if first else ""
    for scenario in scenarios:
        print(f"== 多轮场景 {scenario} ...", flush=True)
        ok, tail = trigger_multiturn_download(args.evalscope_bin, scenario, args.source,
                                              work_dir, tokenizer_path)
        results.append((f"multiturn:{scenario}", ok))
        print("   done", flush=True)

    # ---- AgentX ----
    if include_agentx:
        # 两个官方变体默认全拉：≤256K 目标上下文用 256k，>256K（512K/1M）用 full（1M 全量版）
        raw_variants = (
            [x.strip().lower() for x in args.agentx_variants.split(",") if x.strip()]
            if args.agentx_variants
            else list(manifest.get("agentx_variants", ["256k", "full"]))
        )
        variants = list(dict.fromkeys("full" if v == "1m" else v for v in raw_variants if v in {"256k", "full", "1m"}))
        for variant in variants or ["256k", "full"]:
            label = "full (1M 全量)" if variant == "full" else "256k (≤256K)"
            print(f"== AgentX traces（{label}）...", flush=True)
            ok, tail = trigger_agentx_download(args.evalscope_bin, args.source, work_dir,
                                               tokenizer_path, args.agentx_api_url,
                                               variant=variant)
            results.append((f"agentx:{variant}", ok))

    # ---- 组装数据层 ----
    if not args.skip_cache_copy:
        assemble(assets_dir, move=args.move_caches)

    # ---- legacy dataset_infos.json 补 dtype（datasets>=4.x 必需，盲测确认的崩溃根因）----
    patched = patch_dataset_infos_dtype(assets_dir)
    print(f"  dataset_infos.json dtype 补丁：{patched} 个文件", flush=True)

    summary = {name: {"ok": ok} for name, ok in results}
    (assets_dir / "fetch-summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    bad = [name for name, ok in results if not ok]
    print(f"完成：{len(results) - len(bad)}/{len(results)} 项就绪"
          + (f"；失败：{', '.join(bad)}" if bad else ""), flush=True)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
