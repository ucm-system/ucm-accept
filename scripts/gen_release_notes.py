#!/usr/bin/env python3
"""生成 Release 说明：按 OS 下载的徽标表格 + Docker 拉取 + 离线资源包。

用法：python scripts/gen_release_notes.py --tag v1.2.0 --repo Potterluo/ucm-accept \
        --image ghcr.io/potterluo/ucm-accept --output notes.md \
        [--assets-manifest ucm-assets-manifest-1.2.0.json]

--assets-manifest 指向资产包内的 manifest.json（CI 随 asset-pack artifact 传出）；
提供时资源包章节按真实清单生成内容速览（tokenizer / 数据集 / 解压后大小 / 生成时间），
缺失时退化为不带数字的通用说明。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

COLORS = {
    "windows": "0078D4",
    "linux": "F0B429",
    "apple": "0071e3",
    "docker": "2496ED",
    "python": "3776AB",
    "assets": "E8833A",
    "grey": "6E6E73",
}

LOGOS = {"windows": "windows", "linux": "linux", "docker": "docker",
         "python": "python", "assets": ""}


def _esc(text: str) -> str:
    """shields.io 徽标文本转义：- → --，_ → __，空格 → %20。"""
    return text.replace("-", "--").replace("_", "__").replace(" ", "%20")


def badge(label: str, message: str, kind: str, target: str) -> str:
    color = COLORS[kind]
    logo = LOGOS.get(kind, "")
    logo_q = f"?logo={logo}&logoColor=white" if logo else ""
    url = f"https://img.shields.io/badge/{_esc(label)}-{_esc(message)}-{color}{logo_q}"
    return f"[![{label} {message}]({url})]({target})"


def _human_gib(size: float) -> str:
    if size >= 1024**3:
        return f"{size / 1024**3:.1f} GiB"
    return f"{size / 1024**2:.0f} MiB"


def load_assets_manifest(path: str | None) -> dict[str, Any]:
    """读取资产包 manifest.json，提取 release notes 需要的内容速览字段。"""
    if not path:
        return {}
    try:
        manifest = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    assets = manifest.get("assets", []) or []
    categories: dict[str, int] = {}
    total = 0
    tokenizers: list[str] = []
    for item in assets:
        category = str(item.get("category", "other"))
        categories[category] = categories.get(category, 0) + 1
        total += int(item.get("size", 0) or 0)
        rel = str(item.get("path", ""))
        if rel.startswith("tokenizers/") and rel.count("/") >= 2:
            name = rel.split("/")[1]
            if name not in tokenizers:
                tokenizers.append(name)
    return {
        "generated_at": str(manifest.get("generated_at", "")),
        "schema_version": manifest.get("schema_version"),
        "files": len(assets),
        "total_size": total,
        "categories": categories,
        "tokenizers": sorted(tokenizers),
    }


def _assets_section(
    base: str,
    version: str,
    info: dict[str, Any],
    parted: bool = False,
    tar_size: int = 0,
    *,
    reused_from: str = "",
) -> list[str]:
    lines: list[str] = []
    add = lines.append
    add("### 离线资源包（Offline Asset Pack）")
    add("")
    if reused_from:
        add(
            f"> **直接复用 {reused_from} 离线资源包**：本版本数据集与内置 tokenizer 未变化，"
            f"直接链接至 `{reused_from}` 制品（不重复上传大文件）；现场已导入 `{reused_from}` "
            "资源包的，仅升级工具本体即可使用。"
        )
        add("")
    if parted:
        pack_label, pack_target = f"{version} part-00+ 合并", f"ucm-assets-{version}.tar.xz.part-00"
        sha_label, sha_target = "merged checksum", f"ucm-assets-{version}.tar.xz.sha256"
    else:
        pack_label = f"复用 {reused_from}" if reused_from else "直接下载"
        pack_target = f"ucm-assets-{version}.tar.xz"
        sha_label, sha_target = "SHA256", f"ucm-assets-{version}.tar.xz.sha256"
    add(f"{badge('Offline Asset Pack', pack_label, 'assets', f'{base}/{pack_target}')} "
        f"{badge('SHA256', sha_label, 'grey', f'{base}/{sha_target}')}")
    add("")
    add("**这是什么**：一份离线物料包，为 ucm-accept 提供 tokenizer、精度数据集缓存、多轮对话"
        "预设与 AgentX traces，全部交付形态（Docker / deb / rpm / exe / wheel）通用，"
        "导入一次即可；所有文件带 SHA256 清单，导入时逐文件校验。")
    add("")
    # 内容速览：CI 提供 manifest 时按真实数字生成，避免文档与包内容漂移
    if info:
        cats = info["categories"]
        tok = info["tokenizers"]
        tok_head = "、".join(tok[:4]) + ("…" if len(tok) > 4 else "")
        add("**内容速览**（来自包内 manifest.json，现场可用 `ucm-accept --doctor` 复核）：")
        add("")
        add("| 内容 | 数量 | 说明 |")
        add("|---|---|---|")
        tok_desc = tok_head if tok else "见包内 tokenizers/ 目录"
        add(f"| Tokenizer | {len(tok)} 个模型 | {tok_desc} |")
        add(f"| 精度数据集缓存 | {cats.get('dataset-cache', 0)} 个文件 | GPQA / GSM8K / LongBench-v2 / General-FC 等预热缓存 |")
        add(f"| 多轮场景预设 | {cats.get('dataset', 0)} 个文件 | 多轮对话与 Agent 轨迹数据 |")
        size_note = f"下载约 {_human_gib(tar_size)}" if tar_size else "下载体积以 Release 页显示为准"
        shape = "分卷下载，需先合并" if parted else "单文件整包，不分卷"
        add(f"| 合计 | {info['files']} 个文件 | 解压后约 {_human_gib(info['total_size'])}（{size_note}；{shape}） |")
        add("")
        add(f"包生成时间：{info['generated_at'] or '未知'}；manifest schema v{info.get('schema_version', 1)}。")
    else:
        add("**内容速览**：以包内 `manifest.json` 为准（tokenizer / 精度数据集缓存 / 多轮预设 /"
            " AgentX traces；现场可用 `ucm-accept --doctor` 复核文件数与 SHA256）。")
        add("")
    add("**兼容性**：适用于 ucm-accept ≥ 1.2（manifest schema 1）；工具更新不要求重导资源包，"
        "新数据集版本会随 Release 一并发布。")
    add("")
    add("**导入（任选其一，首次约 5–15 分钟，视磁盘而定）**：")
    add("")
    add("- **GUI（全平台，推荐）**：启动工具（Windows 双击 `ucm-accept.exe`；Linux / macOS 运行"
        " `ucm-accept` 后按 `G` 打开浏览器界面）→ 右上 ⚙ 齿轮 → 「离线资产包」→ 填入 "
        + ("`part-00`" if parted else "资源包 tar.xz") + " 文件路径 → 「导入并校验」。自动完成合并、解压、SHA256 校验，界面实时显示进度；"
        "重复导入同一包会跳过解压秒级复用。")
    add("- **Linux / macOS 命令行**：")
    add("")
    add("```bash")
    if parted:
        add(f"cat ucm-assets-{version}.tar.xz.part-* > ucm-assets-{version}.tar.xz")
        add(f"sha256sum -c ucm-assets-{version}.tar.xz.sha256   # 校验失败 = 分卷缺失或下载损坏")
    else:
        add(f"sha256sum -c ucm-assets-{version}.tar.xz.sha256")
    add(f"mkdir -p ~/ucm-assets && tar -xJf ucm-assets-{version}.tar.xz -C ~/ucm-assets")
    add("UCM_ASSETS_DIR=~/ucm-assets ucm-accept --doctor   # 校验资产包与就绪状态")
    add("```")
    add("- **Windows PowerShell**（Windows 10+ 自带 tar）：")
    add("")
    add("```powershell")
    if parted:
        add("$out = [IO.File]::Create(\"ucm-assets-" + version + ".tar.xz\")")
        add("Get-ChildItem \"ucm-assets-" + version + ".tar.xz.part-*\" | Sort-Object Name | ForEach-Object {")
        add("  $s = [IO.File]::OpenRead($_.FullName); $s.CopyTo($out); $s.Dispose()")
        add("}")
        add("$out.Dispose()")
    add(f"Get-FileHash ucm-assets-{version}.tar.xz -Algorithm SHA256   # 与 .sha256 文件对照")
    add("tar -xJf ucm-assets-" + version + ".tar.xz -C C:\\ucm-assets")
    add('$env:UCM_ASSETS_DIR = "C:\\ucm-assets"')
    add("ucm-accept --doctor")
    add("```")
    add("")
    add("**常见问题**：")
    add("")
    if parted:
        add("- `sha256sum -c` / `Get-FileHash` 不一致：先 `ls ucm-assets-*.tar.xz.part-*` 核对分卷编号连续"
            "（part-00、01、02…），补齐缺失分卷重新合并；单卷损坏请重新下载该卷。")
        add("- GUI 导入报「分卷不完整」：缺少 part-XX，把全部分卷放同一目录后重导。")
    else:
        add("- `sha256sum -c` / `Get-FileHash` 不一致：下载损坏，请重新下载资源包（对照 .sha256 文件）。")
    add("- 导入后 `--doctor` 提示数据集缓存缺失：该版本包未包含该数据集，可只跳过对应精度项；"
        "其余测试不受影响。")
    add("")
    return lines


def build_notes(
    tag: str,
    repo: str,
    image: str,
    assets_info: dict[str, Any] | None = None,
    assets_parted: bool = False,
    assets_tar_size: int = 0,
    assets_tag: str = "",
) -> str:
    version = tag.removeprefix("v")
    base = f"https://github.com/{repo}/releases/download/{tag}"
    eff_assets_tag = (assets_tag or tag).strip() or tag
    assets_version = eff_assets_tag.removeprefix("v")
    assets_base = f"https://github.com/{repo}/releases/download/{eff_assets_tag}"
    reused_from = eff_assets_tag if eff_assets_tag != tag else ""
    lines: list[str] = []
    add = lines.append

    add("### 按 OS 下载 / Download based on your OS")
    add("")
    add("| 平台 | 架构 | 下载 |")
    add("|---|---|---|")
    if assets_parted:
        os_pack = badge('Offline Asset Pack', f'{assets_version} part-00 起合并', 'assets', f'{assets_base}/ucm-assets-{assets_version}.tar.xz.part-00')
        os_sha = badge('SHA256', 'merged checksum', 'grey', f'{assets_base}/ucm-assets-{assets_version}.tar.xz.sha256')
    else:
        os_label = f'tar.xz 复用 {reused_from}' if reused_from else 'tar.xz 直接下载'
        os_pack = badge('Offline Asset Pack', os_label, 'assets', f'{assets_base}/ucm-assets-{assets_version}.tar.xz')
        os_sha = badge('SHA256', '', 'grey', f'{assets_base}/ucm-assets-{assets_version}.tar.xz.sha256')
    add(f"| 离线资源包 | 全平台通用 | {os_pack} {os_sha} |")
    add(f"| Windows | x64 | {badge('Windows x64', 'zip', 'windows', f'{base}/ucm-accept-windows-x64.zip')} |")
    add(f"| Windows | ARM64 | {badge('Windows ARM64', 'zip mock', 'windows', f'{base}/ucm-accept-windows-arm64.zip')} |")
    add(f"| Linux | amd64 | {badge('Linux amd64', 'tar.gz', 'linux', f'{base}/ucm-accept-linux-amd64.tar.gz')} "
        f"{badge('deb', 'amd64', 'linux', f'{base}/ucm-accept_{version}_amd64.deb')} "
        f"{badge('rpm', 'x86_64', 'linux', f'{base}/ucm-accept-{version}-1.x86_64.rpm')} |")
    add(f"| Linux | ARM64 | {badge('Linux ARM64', 'tar.gz', 'linux', f'{base}/ucm-accept-linux-arm64.tar.gz')} "
        f"{badge('deb', 'arm64', 'linux', f'{base}/ucm-accept_{version}_arm64.deb')} "
        f"{badge('rpm', 'aarch64', 'linux', f'{base}/ucm-accept-{version}-1.aarch64.rpm')} |")
    add("| Python | any | {} {} |".format(
        badge('Wheel', 'py3-none-any', 'python', f'{base}/ucm_accept-{version}-py3-none-any.whl'),
        badge('sdist', 'tar.gz', 'python', f'{base}/ucm_accept-{version}.tar.gz')))
    add("")
    add("> Windows ARM64 为 mock 预览版：pyarrow 不提供 win_arm64 轮子，EvalScope 引擎无法内置；"
        "真实验收请使用 Windows x64 或 Linux 版。")
    add("")

    add("### Docker 镜像（多架构，amd64 / arm64 自动匹配）")
    add("")
    add("```bash")
    add(f"docker pull {image}:{version}")
    add("")
    add("# 单架构 / 离线加载（release 附带 docker save 导出包，单文件不分卷）")
    add(f"docker load -i ucm-accept-{version}-amd64.tar.gz")
    add(f"docker load -i ucm-accept-{version}-arm64.tar.gz")
    add("```")
    add("")

    lines.extend(
        _assets_section(
            assets_base,
            assets_version,
            assets_info or {},
            assets_parted,
            assets_tar_size,
            reused_from=reused_from,
        )
    )

    add("**离线拉取 Docker 镜像（无法直连 ghcr 时）**：直接 curl Release 附件导入——")
    add("")
    add(f"{badge('Docker Image', 'amd64 tar.gz', 'docker', f'{base}/ucm-accept-{version}-amd64.tar.gz')} "
        f"{badge('Docker Image', 'arm64 tar.gz', 'docker', f'{base}/ucm-accept-{version}-arm64.tar.gz')}")
    add("")
    add("```bash")
    add(f"curl -L -o ucm-accept-{version}-amd64.tar.gz \\")
    add(f"  {base}/ucm-accept-{version}-amd64.tar.gz")
    add(f"docker load -i ucm-accept-{version}-amd64.tar.gz")
    add("```")
    add("")

    add("### 离线工具链（wheelhouse——多数用户不需要下载）")
    add("")
    add(f"{badge('Wheelhouse', 'amd64', 'grey', f'{base}/ucm-accept-offline-tooling-{version}-amd64.tar.gz')} "
        f"{badge('Wheelhouse', 'arm64', 'grey', f'{base}/ucm-accept-offline-tooling-{version}-arm64.tar.gz')}")
    add("")
    add("**谁需要**（exe / deb / rpm / Docker 已内置工具本体与 EvalScope，装资源包即可用）：")
    add("")
    add("- Linux 服务器无法安装 deb/rpm、也无法使用 Docker，只能 venv + pip 手工部署 → **必需**：")
    add("")
    add("```bash")
    add("tar -xzf ucm-accept-offline-tooling-" + version + "-<arch>.tar.gz* && cd offline")
    add('python -m venv .venv && source .venv/bin/activate')
    add(f'pip install --no-index --find-links wheelhouse "ucm-accept=={version}" '
        '"evalscope[perf,eval,agentx]==1.15.0" "pyarrow==21.0.0"')
    add("ucm-accept --doctor --mock")
    add("```")
    add("")
    add("全部产物 SHA256 见 `SHA256SUMS`。所有测试均由 EvalScope 原生引擎执行，"
        "本工具不做任何自研判定口径。")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="生成 Release 徽标下载说明")
    parser.add_argument("--tag", required=True, help="tag 名，如 v1.2.0")
    parser.add_argument("--repo", required=True, help="仓库全名，如 Potterluo/ucm-accept")
    parser.add_argument("--image", required=True, help="镜像名，如 ghcr.io/potterluo/ucm-accept")
    parser.add_argument("--output", required=True, help="输出 markdown 文件")
    parser.add_argument(
        "--assets-manifest", default="",
        help="资产包 manifest.json 路径（CI 随 asset-pack artifact 传出）；"
             "提供时资源包章节按真实清单生成内容速览",
    )
    parser.add_argument(
        "--assets-tar-size", type=int, default=0,
        help="资源包 tar.xz 实际字节数（CI 用 stat 取）；用于在合计行写真实下载体积",
    )
    parser.add_argument(
        "--assets-tag", default="",
        help="离线资源包实际所在的 Release tag（复用旧版制品时与 --tag 不同，例如 v1.6.4）",
    )
    parser.add_argument(
        "--assets-parted", action="store_true",
        help="资源包超过 2GiB 被分卷时传入：徽标/命令按 part-00+合并 生成；缺省为整包直下",
    )
    args = parser.parse_args()
    notes = build_notes(
        args.tag,
        args.repo,
        args.image,
        load_assets_manifest(args.assets_manifest),
        assets_parted=args.assets_parted,
        assets_tar_size=args.assets_tar_size,
        assets_tag=args.assets_tag,
    )
    with open(args.output, "w", encoding="utf-8") as fh:
        fh.write(notes)
    print(f"release notes → {args.output}（{len(notes)} 字符）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
