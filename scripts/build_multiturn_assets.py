#!/usr/bin/env python3
"""构建资源包内的多轮「预构建」数据集（构建机联网执行，现场零构建零联网）。

多轮场景收敛为 4 个后的产物链（见 config.yaml multiturn.scenarios）：

* ``datasets/multiturn/swe_smith_agentic.json`` —— 调用 EvalScope 官方
  ``examples/perf/build_swe_smith_dataset.py`` 预构建：DeepSeek-R1 tokenizer、
  首轮 16384 / 后续 4096 tokens、轮次 8–20、条数 256、seed 42。
  运行时 swe_smith 插件经 ``--dataset-path`` 直读，不再 live 构建。
* ``datasets/multiturn/trie_merged_8k.jsonl`` —— 把 trie 三类轨迹
  （agentic_coding / code_qa / office_work，均 ~8K 上下文、同一 jsonl schema）
  等量交错合并为一个文件（seed 42）；运行时经 ``--dataset-path`` 直读，
  ``--dataset trie_agentic_coding`` 仅用于选中插件（本地文件优先）。

用法（构建机）：
    python scripts/build_multiturn_assets.py --assets-dir ucm-assets
可选：
    --skip-swe / --skip-trie      跳过某一项
    --num-workers N               swe_smith 构建并行度（默认 CPU 核数）
    --evalscope-ref v1.15.0       官方构建脚本取自该 tag
环境变量：
    UCM_SWE_TOKENIZER             覆盖 DeepSeek-R1 tokenizer 的 ModelScope id
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import subprocess
import sys
import tempfile
from pathlib import Path

SWE_TOKENIZER_ID = "deepseek-ai/DeepSeek-R1"
TRIE_WORKLOADS_ID = "evalscope/trie-workloads"
TRIE_SOURCES = ("agentic_coding_8k.jsonl", "code_qa_8k.jsonl", "office_work_8k.jsonl")
MERGE_SEED = 42
_RE_CANDIDATES = re.compile(
    r"Only (\d+) candidates pass pre-filter, but (\d+) conversations requested"
)

SWE_BUILD_ARGS = {
    "first-turn-length": 16384,
    "subsequent-turn-length": 4096,
    "min-turns": 8,
    "max-turns": 20,
    "number": 256,
    "seed": 42,
}


def _snapshot(repo_id: str, allow_patterns: list[str] | None = None) -> Path:
    from modelscope.hub.snapshot_download import snapshot_download

    kwargs = {"allow_patterns": allow_patterns} if allow_patterns else None
    return Path(snapshot_download(repo_id, repo_type="dataset" if "workloads" in repo_id else "model",
                                  **(kwargs or {})))


def _output(assets_dir: Path, name: str) -> Path:
    dest = assets_dir / "datasets" / "multiturn" / name
    dest.parent.mkdir(parents=True, exist_ok=True)
    return dest


def build_swe_smith(assets_dir: Path, evalscope_ref: str, num_workers: int, output: Path) -> None:
    """克隆 evalscope 仓库（pinned tag）并执行官方预构建脚本。"""
    tokenizer_id = os.environ.get("UCM_SWE_TOKENIZER", SWE_TOKENIZER_ID)
    with tempfile.TemporaryDirectory(prefix="ucm-swe-") as tmp:
        repo_dir = Path(tmp) / "evalscope"
        print(f"[swe_smith] 克隆 modelscope/evalscope @ {evalscope_ref} …", flush=True)
        subprocess.run(
            ["git", "clone", "--depth", "1", "--branch", evalscope_ref,
             "https://github.com/modelscope/evalscope.git", str(repo_dir)],
            check=True,
        )
        script = repo_dir / "examples" / "perf" / "build_swe_smith_dataset.py"
        if not script.exists():
            raise SystemExit(f"官方构建脚本不存在：{script}（检查 evalscope_ref={evalscope_ref}）")
        print(f"[swe_smith] 下载 tokenizer：{tokenizer_id} …", flush=True)
        # 官方脚本经 transformers AutoConfig/AutoTokenizer 加载（trust_remote_code），
        # 需要配置与远代码文件；仅排除 safetensors 权重本体
        tokenizer_dir = _snapshot(tokenizer_id, allow_patterns=["*.json", "*.py", "tokenizer*"])
        cmd = [
            sys.executable, str(script),
            "--model-path", str(tokenizer_dir),
            "--num-workers", str(max(1, num_workers)),
            "--output-path", str(output),
        ]
        for flag, value in SWE_BUILD_ARGS.items():
            cmd += [f"--{flag}", str(value)]
        print("[swe_smith] 预构建（下载 SWE-smith 轨迹 + 分词裁剪，可能需要较长时间）…", flush=True)
        proc = subprocess.run(cmd, check=False, capture_output=True, text=True)
        if proc.returncode != 0:
            # 回显失败输出（合并 stdout/stderr——官方脚本错误可能打到任一通道）
            combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
            tail = combined.strip().splitlines()[-25:]
            print("\n".join(tail), file=sys.stderr, flush=True)
            # 唯一候选数不足 --number 时（如 16K 首轮过滤下仅 156 个候选），
            # 按官方 --replicas 机制放大：number 个唯一会话 × replicas 次重复 = 目标条数
            match = _RE_CANDIDATES.search(combined)
            if not match:
                raise SystemExit(f"官方预构建脚本失败（退出码 {proc.returncode}），详见上方输出")
            candidates, requested = int(match.group(1)), int(match.group(2))
            replicas = math.ceil(requested / candidates)
            new_number = max(1, requested // replicas)
            print(
                f"[swe_smith] 唯一候选 {candidates} < 目标 {requested}；"
                f"改用 --number {new_number} --replicas {replicas}（合计 {new_number * replicas} 条）",
                flush=True,
            )
            retry = list(cmd)
            idx = retry.index("--number")
            retry[idx + 1] = str(new_number)
            retry += ["--replicas", str(replicas)]
            subprocess.run(retry, check=True)
    count = sum(1 for _ in json.loads(output.read_text(encoding="utf-8")))
    size_mb = output.stat().st_size / 1048576
    print(f"[swe_smith] 完成：{count} 条 → {output}（{size_mb:.1f} MB）", flush=True)


def merge_trie(assets_dir: Path, output: Path) -> None:
    """下载 trie 三类轨迹并等量交错合并为单个 jsonl（seed 42）。"""
    print(f"[trie] 下载 {TRIE_WORKLOADS_ID} …", flush=True)
    snap = _snapshot(TRIE_WORKLOADS_ID)
    pools: dict[str, list[str]] = {}
    for name in TRIE_SOURCES:
        lines = (snap / name).read_text(encoding="utf-8").splitlines()
        pools[name] = [line for line in lines if line.strip()]
        print(f"[trie]   {name}: {len(pools[name])} 条", flush=True)
    # 等量交错：每个来源各取 min 长度上限，轮转拼入，再整体洗牌（seed 固定保证可复现）
    quota = min(len(v) for v in pools.values())
    merged: list[str] = []
    order = list(TRIE_SOURCES)
    for round_index in range(quota):
        for name in order:
            merged.append(pools[name][round_index])
    random.Random(MERGE_SEED).shuffle(merged)
    output.write_text("\n".join(merged) + "\n", encoding="utf-8")
    size_mb = output.stat().st_size / 1048576
    print(f"[trie] 完成：{len(merged)} 条（每源 {quota}）→ {output}（{size_mb:.1f} MB）", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="构建资源包多轮预构建数据集（swe_smith 预构建 + trie 三合一）")
    parser.add_argument("--assets-dir", default="assets", help="资产根目录")
    parser.add_argument("--evalscope-ref", default="v1.15.0", help="evalscope 仓库 tag（官方构建脚本来源）")
    parser.add_argument("--num-workers", type=int, default=os.cpu_count() or 8, help="swe_smith 构建并行度")
    parser.add_argument("--skip-swe", action="store_true", help="跳过 swe_smith 预构建")
    parser.add_argument("--skip-trie", action="store_true", help="跳过 trie 合并")
    args = parser.parse_args()
    assets_dir = Path(args.assets_dir).resolve()
    swe_out = _output(assets_dir, "swe_smith_agentic.json")
    trie_out = _output(assets_dir, "trie_merged_8k.jsonl")
    if not args.skip_swe:
        build_swe_smith(assets_dir, args.evalscope_ref, args.num_workers, swe_out)
    if not args.skip_trie:
        merge_trie(assets_dir, trie_out)
    print("多轮预构建资产就绪。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
