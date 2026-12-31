"""离线资产包导入：分卷自动合并 → 安全解压 → manifest 校验 → 运行时生效。

CLI（[P] 资产包）与 GUI（齿轮面板「离线资产包」）共用，Windows / Linux 行为一致。
导入全程通过 progress 回调上报阶段与进度（GUI 后台任务轮询 / CLI 实时打印）；
重复导入同一压缩包自动跳过解压直接校验。支持 tar.xz（推荐，体积更小）与 tar.gz。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import tarfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .assets import ENV_VAR, builtin_tokenizers, verify_manifest
from .errors import AssetError
from .utils import clean_user_path

PART_SUFFIX = ".part-"
PACK_SUFFIXES = (".tar.xz", ".txz", ".tar.gz", ".tgz")


def default_extract_dir() -> Path:
    """导入解压的默认目录：打包态优先应用同级 assets/（自动发现，免配置）。

    目录不可写（如安装到 Program Files / /opt）或源码态回退 ~/ucm-assets。
    """
    if getattr(sys, "frozen", False):
        app_dir = Path(sys.executable).parent
        candidate = app_dir / "assets"
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            probe = candidate / ".ucm-write-probe"
            probe.write_text("", encoding="utf-8")
            probe.unlink()
            return candidate
        except OSError:
            pass
    return Path.home() / "ucm-assets"
# 进度上报粒度：合并每 512 MiB、解压每 500 个文件
_MERGE_REPORT_STEP = 512 * 2**20
_EXTRACT_REPORT_STEP = 500
_COPY_BLOCK = 64 * 2**20

ProgressFn = Callable[[str, str], None]
CategoryCounts = dict[str, int]


def _noop_progress(stage: str, message: str) -> None:
    return None


def human_size(size: float) -> str:
    if size >= 2**30:
        return f"{size / 2**30:.1f} GiB"
    if size >= 2**20:
        return f"{size / 2**20:.1f} MiB"
    return f"{size / 1024:.0f} KiB"


def merge_parts(source: Path, progress: ProgressFn = _noop_progress) -> Path:
    """把 ``<name>.part-00/01/…`` 分卷合并为 ``<name>``；完整文件已存在则复用。

    分卷必须从 part-00 起编号连续，缺卷直接报错并点名缺失编号——避免静默合并出
    截断文件拖到最后 SHA256 才失败；同级存在 ``<name>.sha256`` 时合并后先校验整体包。
    """
    merged = source.parent / source.name.rsplit(PART_SUFFIX, 1)[0]
    parts = sorted(source.parent.glob(merged.name + PART_SUFFIX + "*"))
    if not parts:
        if merged.exists():
            progress("merge", f"已存在合并文件，直接复用：{merged.name}")
            return merged
        raise FileNotFoundError(f"未找到分卷文件：{merged.name}{PART_SUFFIX}*")
    numbers: list[int] = []
    declared_total: int | None = None
    for part in parts:
        suffix = part.name.rsplit(PART_SUFFIX, 1)[1]
        of_match = re.fullmatch(r"(\d+)-of-(\d+)", suffix)
        if of_match:
            numbers.append(int(of_match.group(1)))
            total_val = int(of_match.group(2))
            if declared_total is None:
                declared_total = total_val
            elif declared_total != total_val:
                raise ValueError(f"分卷总卷数声明不一致：{part.name}（期望共 {declared_total} 卷）")
        elif suffix.isdigit():
            numbers.append(int(suffix))
        else:
            raise ValueError(f"无法识别的分卷编号（期望 part-00 / part-00-of-03…）：{part.name}")
    # 兼容可选的 <merged>.parts 元信息文件（内容为总卷数整数或 {"total_parts": N}）
    parts_meta = merged.with_name(merged.name + ".parts")
    if declared_total is None and parts_meta.exists():
        try:
            raw_meta = parts_meta.read_text(encoding="utf-8").strip()
            if raw_meta.isdigit():
                declared_total = int(raw_meta)
            else:
                declared_total = int((json.loads(raw_meta) or {}).get("total_parts") or 0) or None
        except (OSError, ValueError, json.JSONDecodeError):
            pass
    expected_count = declared_total if declared_total is not None else len(numbers)
    if sorted(numbers) != list(range(expected_count)):
        missing = "、".join(f"part-{n:02d}" for n in range(expected_count) if n not in numbers)
        raise ValueError(
            f"分卷不完整：检测到 {len(numbers)}/{expected_count} 个分卷，缺少 {missing}。"
            "请确认全部分卷已下载完整并放在同一目录后重试。"
        )
    total_bytes = sum(part.stat().st_size for part in parts)
    # 源目录可能只读（如 U 盘或 Docker -v ...:ro 挂载）：若不可写则写到可写暂存目录
    write_target = merged
    staged = False
    if not merged.exists():
        try:
            probe = source.parent / ".ucm-merge-write-probe"
            probe.write_text("", encoding="utf-8")
            probe.unlink()
        except OSError:
            staging_dir = default_extract_dir() / ".merge-staging"
            staging_dir.mkdir(parents=True, exist_ok=True)
            write_target = staging_dir / merged.name
            staged = True
    if write_target.exists():
        # 复用前校验：如果上次合并中断留下半截文件（大小或 SHA256 不符），自动重合
        size_ok = write_target.stat().st_size == total_bytes
        if size_ok:
            try:
                _verify_merged_checksum(write_target, progress, checksum_dir=source.parent)
                progress("merge", f"已存在完整合并文件，直接复用：{write_target.name}")
                return write_target
            except ValueError:
                progress("merge", f"已有合并文件校验失败，重新合并：{write_target.name}")
        else:
            progress("merge", f"已有合并文件大小不符（疑似上次合并中断），重新合并：{write_target.name}")
            write_target.unlink(missing_ok=True)
    if staged:
        progress("merge", f"分卷所在目录只读，改在暂存目录合并：{write_target}")
    progress("merge", f"开始合并 {len(parts)} 个分卷，共 {human_size(total_bytes)}")
    copied = 0
    next_report = _MERGE_REPORT_STEP
    with open(write_target, "wb") as out:
        for part in parts:
            with open(part, "rb") as chunk:
                while block := chunk.read(_COPY_BLOCK):
                    out.write(block)
                    copied += len(block)
                    if copied >= next_report:
                        next_report += _MERGE_REPORT_STEP
                        percent = copied * 100 // max(total_bytes, 1)
                        progress("merge", f"合并进度 {percent}%（{human_size(copied)}）")
    progress("merge", f"合并完成：{write_target.name}（{human_size(total_bytes)}）")
    _verify_merged_checksum(write_target, progress, checksum_dir=source.parent)
    return write_target


def _verify_merged_checksum(
    merged: Path, progress: ProgressFn, *, checksum_dir: Path | None = None
) -> None:
    """同级存在 ``<name>.sha256`` 时校验合并产物；不匹配则给出下载损坏指引。"""
    checksum_file = (checksum_dir or merged.parent) / (merged.name + ".sha256")
    if not checksum_file.exists():
        checksum_file = merged.with_name(merged.name + ".sha256")
    if not checksum_file.exists():
        return
    expected = ""
    try:
        text = checksum_file.read_text(encoding="utf-8").strip()
        expected = text.split()[0].lower()
    except (OSError, IndexError):
        progress("merge", "sha256 文件无法解析，跳过整体包校验")
        return
    progress("merge", f"校验合并产物 SHA256（对照 {checksum_file.name}）…")
    digest = hashlib.sha256()
    with open(merged, "rb") as handle:
        while block := handle.read(_COPY_BLOCK):
            digest.update(block)
    if digest.hexdigest() != expected:
        merged.unlink(missing_ok=True)
        raise ValueError(
            f"合并产物 SHA256 与 {checksum_file.name} 不一致：分卷可能缺失或下载损坏，"
            "请重新下载分卷后重试。"
        )
    progress("merge", "合并产物 SHA256 校验通过")


def _verify_tar_member(member: tarfile.TarInfo, dest: Path) -> None:
    target = (dest / member.name).resolve()
    if not target.is_relative_to(dest):
        # is_relative_to 而非 startswith：避免 "out" 误放过 "outside.txt" 这类同前缀路径
        raise tarfile.TarError(f"压缩包内路径越界：{member.name}")
    if member.issym() or member.islnk():
        link_raw = Path(member.linkname)
        link_target = (
            (dest / link_raw).resolve()
            if link_raw.is_absolute() or member.islnk()
            else (target.parent / link_raw).resolve()
        )
        if link_raw.is_absolute() or not link_target.is_relative_to(dest):
            raise tarfile.TarError(f"压缩包内链接越界：{member.name} -> {member.linkname}")


class _ProgressReader:
    """包装二进制文件对象以统计单遍流式解压已读取的压缩字节数（零额外扫描）。"""

    def __init__(self, raw: Any, total: int) -> None:
        self._raw = raw
        self.total = max(1, int(total))
        self.read_bytes = 0

    def read(self, size: int = -1) -> bytes:
        chunk = self._raw.read(size)
        if chunk:
            self.read_bytes += len(chunk)
        return chunk

    def close(self) -> None:
        self._raw.close()


def safe_extract(tar_path: Path, dest: Path, progress: ProgressFn = _noop_progress) -> Path:
    """解压压缩包（tar.xz / tar.gz / tgz）到 dest（拒绝压缩包内路径越界），返回解压根目录。

    用流式模式 ``r|*`` 单遍解压：xz 二次扫描（getmembers + extract）会把 7GB 资源包
    的解压时间翻倍，流式解压只需一遍；同时通过 ``_ProgressReader`` 实时统计压缩流
    读取字节数，准确汇报 0–100% 解压进度。
    """
    import time as _time

    dest = dest.resolve()
    dest.mkdir(parents=True, exist_ok=True)
    total_bytes = max(1, tar_path.stat().st_size)
    try:
        free_bytes = shutil.disk_usage(dest).free
        # xz 压缩包解压后通常为原体积 2~3 倍，预检至少 2 倍空间（仅对 >50MB 的正式资源包强拦截）
        if total_bytes > 50 * 1024 * 1024 and free_bytes < total_bytes * 2:
            raise AssetError(
                f"目标目录磁盘空间不足：剩余 {human_size(free_bytes)}，"
                f"解压 {human_size(total_bytes)} 资源包至少需要约 {human_size(total_bytes * 2)} 可用空间。"
                f"请清理磁盘或更换输出/资产目录。"
            )
    except OSError:
        pass
    progress("extract", f"开始解压到 {dest}（压缩包 {human_size(total_bytes)}）")
    count = 0
    extracted_bytes = 0
    last_emit = 0.0
    last_pct = -1

    def _report(force: bool = False) -> None:
        nonlocal last_emit, last_pct
        pct = min(99, int(reader.read_bytes * 100 // total_bytes))
        now = _time.monotonic()
        if not force and pct == last_pct and now - last_emit < 1.0:
            return
        last_emit = now
        last_pct = pct
        progress(
            "extract",
            f"解压进度 {pct}% · 已读取 {human_size(reader.read_bytes)} / {human_size(total_bytes)}"
            f" · 已解压 {count} 个文件（{human_size(extracted_bytes)}）",
        )

    with open(tar_path, "rb") as raw_fh:
        reader = _ProgressReader(raw_fh, total_bytes)
        with tarfile.open(fileobj=reader, mode="r|*") as tar:
            for member in tar:
                _verify_tar_member(member, dest)
                tar.extract(member, dest)
                count += 1
                extracted_bytes += int(getattr(member, "size", 0) or 0)
                if count % _EXTRACT_REPORT_STEP == 0:
                    _report(force=True)
                else:
                    _report(force=False)
    progress(
        "extract",
        f"解压进度 100% · 共 {count} 个文件（{human_size(extracted_bytes)}）",
    )
    return dest


def summarize_pack(hub: Path) -> dict[str, Any]:
    """读取 manifest 生成资源包内容概览（导入结果 / doctor / GUI 展示用）。"""
    manifest_path = hub / "manifest.json"
    if not manifest_path.exists():
        return {}
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    assets = manifest.get("assets", []) or []
    categories: CategoryCounts = {}
    total_size = 0
    for item in assets:
        category = str(item.get("category", "other"))
        categories[category] = categories.get(category, 0) + 1
        total_size += int(item.get("size", 0) or 0)
    return {
        "generated_at": str(manifest.get("generated_at", "")),
        "schema_version": manifest.get("schema_version"),
        "files": len(assets),
        "total_size": total_size,
        "categories": categories,
        "tokenizers": builtin_tokenizers(hub),
    }


def _import_marker(tar_path: Path) -> Path:
    """同一 tar.gz（按文件名+字节数识别）成功导入后的标记文件。"""
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", tar_path.name)
    return default_extract_dir() / ".imported" / f"{safe_name}.{tar_path.stat().st_size}.json"


def _disk_pack_identity(hub: Path) -> str:
    try:
        manifest = json.loads((hub / "manifest.json").read_text(encoding="utf-8"))
        return str(manifest.get("generated_at", ""))
    except (OSError, json.JSONDecodeError):
        return ""


def _activate_hub(config: Any, hub: Path) -> None:
    """写入 app.assets_dir 并在设置了旧 UCM_ASSETS_DIR 时同步更新当前进程环境变量。"""
    resolved = str(hub)
    config.set("app.assets_dir", resolved)
    if os.environ.get(ENV_VAR):
        os.environ[ENV_VAR] = resolved


def import_asset_pack(
    config: Any, raw: str, progress: ProgressFn = _noop_progress
) -> dict[str, Any]:
    """按路径导入资产包并写入 ``app.assets_dir``（仅校验通过时生效）。

    支持三种输入：已解压目录 / 压缩包（``tar.xz`` / ``tar.gz`` / ``tgz``）/
    ``part-00`` 分卷（自动合并同目录分卷）。
    返回 ``{"hub", "total", "problems", "summary", "reused"}``；problems 非空表示校验
    未通过。progress(stage, message) 依次上报 merge / extract / verify 阶段。
    """
    cleaned = clean_user_path(raw)
    source = Path(cleaned).expanduser()
    if not cleaned or not source.exists():
        raise FileNotFoundError(f"路径不存在：{source}")
    hub: Path
    if PART_SUFFIX in source.name and source.is_file():
        merged = merge_parts(source, progress)
        try:
            return _import_from_tar(config, merged, progress)
        finally:
            if merged.parent.name == ".merge-staging":
                merged.unlink(missing_ok=True)
    if source.is_dir():
        hub = source
    elif source.is_file() and source.name.endswith(PACK_SUFFIXES):
        return _import_from_tar(config, source, progress)
    else:
        raise ValueError("不支持的类型：请提供 tar.xz / tar.gz / part-00 分卷 / 已解压目录")
    total, problems = _verify_hub(hub, progress)
    if not problems:
        _activate_hub(config, hub)
    summary = summarize_pack(hub)
    return {"hub": str(hub), "total": total, "problems": problems, "summary": summary, "reused": False}


def _import_from_tar(config: Any, tar_path: Path, progress: ProgressFn) -> dict[str, Any]:
    """tar.xz / tar.gz / 合并产物的导入：已导入过则跳过解压（秒级复用），否则解压后校验。"""
    dest = default_extract_dir()
    marker = _import_marker(tar_path)
    hub = dest
    reused = False
    if marker.exists():
        marker_identity = ""
        try:
            marker_identity = json.loads(marker.read_text(encoding="utf-8")).get("generated_at", "")
        except (OSError, json.JSONDecodeError):
            marker_identity = ""
        if marker_identity and marker_identity == _disk_pack_identity(hub):
            reused = True
            progress("extract", "该资源包此前已导入，跳过合并/解压，直接进入校验")
    if not reused:
        dest.mkdir(parents=True, exist_ok=True)
        hub = safe_extract(tar_path, dest, progress)
    total, problems = _verify_hub(hub, progress)
    if not problems:
        _activate_hub(config, hub)
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(
                json.dumps({"generated_at": _disk_pack_identity(hub)}, ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError:
            pass  # 标记写失败只影响下次秒导，不影响本次结果
    summary = summarize_pack(hub)
    return {"hub": str(hub), "total": total, "problems": problems, "summary": summary, "reused": reused}


def _verify_hub(hub: Path, progress: ProgressFn) -> tuple[int, list[str]]:
    progress("verify", "按 manifest.json 逐文件 SHA256 校验…")
    total, problems = verify_manifest(hub)
    if problems:
        progress("verify", f"校验完成：{total} 项中 {len(problems)} 个问题")
    else:
        progress("verify", f"校验完成：{total} 项全部完整")
    return total, problems
