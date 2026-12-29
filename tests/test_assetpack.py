from __future__ import annotations

import hashlib
import io
import json
import tarfile
from pathlib import Path

import pytest

from ucm_accept import assetpack
from ucm_accept.assetpack import (
    import_asset_pack,
    merge_parts,
    safe_extract,
    summarize_pack,
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _build_pack(root: Path) -> Path:
    """构造带合法 manifest 的最小资产包：tokenizer / 多轮预设 / 数据集缓存各一。"""
    tok_dir = root / "tokenizers" / "Qwen2.5-0.5B-Instruct"
    tok_dir.mkdir(parents=True)
    tok_file = tok_dir / "tokenizer.json"
    tok_file.write_text('{"vocab": 1}', encoding="utf-8")
    ds_file = root / "datasets" / "multiturn" / "demo.jsonl"
    ds_file.parent.mkdir(parents=True)
    ds_file.write_text('{"turns": []}\n', encoding="utf-8")
    cache_file = root / "evalscope-cache" / "marker.txt"
    cache_file.parent.mkdir(parents=True)
    cache_file.write_text("cache", encoding="utf-8")
    assets = []
    for path, category in (
        (tok_file, "tokenizer"),
        (ds_file, "dataset"),
        (cache_file, "dataset-cache"),
    ):
        assets.append(
            {
                "path": path.relative_to(root).as_posix(),
                "sha256": _sha256(path),
                "size": path.stat().st_size,
                "category": category,
            }
        )
    manifest = {
        "schema_version": 1,
        "generated_at": "2026-12-07T10:00:00+08:00",
        "generator": "test",
        "assets": assets,
    }
    (root / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return root


def _make_tar(source: Path, target: Path, mode: str = "w:gz") -> Path:
    with tarfile.open(target, mode) as tar:
        for path in sorted(source.rglob("*")):
            if path.is_file():
                tar.add(path, arcname=path.relative_to(source).as_posix())
    return target


def _split(file: Path, parts: int) -> Path:
    """把文件拆成 part-00..N 分卷（模拟现场：拆分后原文件不存在），返回 part-00 路径。"""
    data = file.read_bytes()
    size = (len(data) + parts - 1) // parts
    first: Path | None = None
    for index in range(parts):
        part = file.with_name(file.name + f".part-{index:02d}")
        part.write_bytes(data[index * size : (index + 1) * size])
        first = first or part
    assert first is not None
    file.unlink()
    return first


@pytest.fixture
def extract_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把默认解压目录指到测试临时目录，避免污染真实用户目录。"""
    root = tmp_path / "extract"
    monkeypatch.setattr(assetpack, "default_extract_dir", lambda: root)
    return root


def _progress_log() -> tuple[list[tuple[str, str]], object]:
    events: list[tuple[str, str]] = []

    def progress(stage: str, message: str) -> None:
        events.append((stage, message))

    return events, progress


# ------------------------------------------------------------------ 分卷合并


def test_merge_parts_concatenates_and_reports(tmp_path: Path):
    target = tmp_path / "pack.tar.gz"
    target.write_bytes(b"hello-ucm-assets")
    first = _split(target, 3)
    events, progress = _progress_log()
    merged = merge_parts(first, progress)
    assert merged.read_bytes() == b"hello-ucm-assets"
    assert any(stage == "merge" and "3 个分卷" in msg for stage, msg in events)


def test_merge_parts_missing_part_fails_loudly(tmp_path: Path):
    target = tmp_path / "pack.tar.gz"
    target.write_bytes(b"abcdef")
    first = _split(target, 3)
    (tmp_path / "pack.tar.gz.part-01").unlink()  # 抽掉中间卷
    with pytest.raises(ValueError) as excinfo:
        merge_parts(first)
    assert "缺少 part-01" in str(excinfo.value)


def test_merge_parts_reuses_existing_merged(tmp_path: Path):
    source = tmp_path / "pack.tar.gz"
    source.write_bytes(b"abc-def")
    first = _split(source, 2)
    merged = tmp_path / "pack.tar.gz"
    merged.write_bytes(b"abc-def")  # 与分卷总大小一致的完整合并产物应直接复用
    again = merge_parts(first)
    assert again == merged
    assert again.read_bytes() == b"abc-def"


def test_merge_parts_remerges_truncated_merged(tmp_path: Path):
    source = tmp_path / "pack.tar.gz"
    source.write_bytes(b"abc-def")
    first = _split(source, 2)
    merged = tmp_path / "pack.tar.gz"
    merged.write_bytes(b"abc")  # 上次合并中断留下的半截文件，应自动重合并
    again = merge_parts(first)
    assert again == merged
    assert again.read_bytes() == b"abc-def"


def test_merge_parts_detects_missing_trailing_part_via_of_suffix(tmp_path: Path):
    part0 = tmp_path / "pack.tar.xz.part-00-of-03"
    part1 = tmp_path / "pack.tar.xz.part-01-of-03"
    part0.write_bytes(b"aaa")
    part1.write_bytes(b"bbb")
    with pytest.raises(ValueError, match="缺少 part-02"):
        merge_parts(part0)


def test_merge_parts_detects_missing_trailing_part_via_meta_file(tmp_path: Path):
    part0 = tmp_path / "pack.tar.xz.part-00"
    part0.write_bytes(b"aaa")
    (tmp_path / "pack.tar.xz.parts").write_text("2", encoding="utf-8")
    with pytest.raises(ValueError, match="缺少 part-01"):
        merge_parts(part0)


def test_merge_parts_checksum_mismatch(tmp_path: Path):
    target = tmp_path / "pack.tar.gz"
    target.write_bytes(b"payload")
    first = _split(target, 2)
    (tmp_path / "pack.tar.gz.sha256").write_text("0" * 64 + "  pack.tar.gz\n", encoding="utf-8")
    with pytest.raises(ValueError) as excinfo:
        merge_parts(first)
    assert "SHA256" in str(excinfo.value) and "重新下载" in str(excinfo.value)
    assert not target.exists()  # 坏的合并产物已清理，不残留半成品


def test_merge_parts_checksum_ok(tmp_path: Path):
    target = tmp_path / "pack.tar.gz"
    data = b"payload-2"
    target.write_bytes(data)
    digest = _sha256(target)  # 拆分前先取整体包哈希
    first = _split(target, 2)
    (tmp_path / "pack.tar.gz.sha256").write_text(digest + "  pack.tar.gz\n", encoding="utf-8")
    merged = merge_parts(first)
    assert merged.read_bytes() == data


# ------------------------------------------------------------------ 安全解压


def test_safe_extract_and_traversal_rejection(tmp_path: Path, extract_root: Path):
    pack = _build_pack(tmp_path / "src")
    tar_path = _make_tar(pack, tmp_path / "pack.tar.gz")
    dest = extract_root / "out"
    events, progress = _progress_log()
    safe_extract(tar_path, dest, progress)
    assert (dest / "manifest.json").exists()
    assert any(stage == "extract" for stage, _ in events)

    evil = tmp_path / "evil.tar.gz"
    with tarfile.open(evil, "w:gz") as tar:
        info = tarfile.TarInfo("../outside.txt")
        payload = b"bad"
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    with pytest.raises(tarfile.TarError) as excinfo:
        safe_extract(evil, dest)
    assert "路径越界" in str(excinfo.value)


# ------------------------------------------------------------------ 导入主流程


def test_import_from_directory(config, tmp_path: Path):
    pack = _build_pack(tmp_path / "pack")
    result = import_asset_pack(config, str(pack))
    assert result["problems"] == []
    assert result["hub"] == str(pack)
    assert config.get("app.assets_dir") == str(pack)
    assert result["summary"]["tokenizers"] == ["Qwen2.5-0.5B-Instruct"]
    assert result["summary"]["categories"]["tokenizer"] == 1


def test_import_from_tar_and_fast_reimport(
    config, tmp_path: Path, extract_root: Path, monkeypatch: pytest.MonkeyPatch
):
    pack = _build_pack(tmp_path / "pack")
    tar_path = _make_tar(pack, tmp_path / "ucm-assets-test.tar.gz")
    events, progress = _progress_log()

    result = import_asset_pack(config, str(tar_path), progress=progress)
    assert result["problems"] == []
    assert result["reused"] is False
    assert result["hub"] == str(extract_root)
    assert (extract_root / "manifest.json").exists()
    assert any("解压进度" in msg for _, msg in events)

    # 重复导入同一 tar：跳过解压秒级复用，仍通过校验并生效
    events2, progress2 = _progress_log()
    result2 = import_asset_pack(config, str(tar_path), progress=progress2)
    assert result2["reused"] is True
    assert result2["problems"] == []
    assert any("跳过合并/解压" in msg for _, msg in events2)
    assert any(stage == "verify" for stage, _ in events2)


def test_import_from_tar_xz(config, tmp_path: Path, extract_root: Path):
    """资源包默认改为 tar.xz（体积更小），导入端与旧 tar.gz 一样兼容。"""
    pack = _build_pack(tmp_path / "pack")
    tar_path = _make_tar(pack, tmp_path / "ucm-assets-test.tar.xz", mode="w:xz")
    result = import_asset_pack(config, str(tar_path))
    assert result["problems"] == []
    assert result["hub"] == str(extract_root)
    assert (extract_root / "manifest.json").exists()
    assert (extract_root / "tokenizers" / "Qwen2.5-0.5B-Instruct" / "tokenizer.json").exists()


def test_import_rejects_unsupported_type(config, tmp_path: Path):
    file = tmp_path / "pack.zip"
    file.write_bytes(b"PK")
    with pytest.raises(ValueError):
        import_asset_pack(config, str(file))


def test_import_missing_path(config, tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        import_asset_pack(config, str(tmp_path / "nope.tar.gz"))


# ------------------------------------------------------------------ 内容概览


def test_summarize_pack(tmp_path: Path):
    pack = _build_pack(tmp_path / "pack")
    summary = summarize_pack(pack)
    assert summary["generated_at"] == "2026-12-07T10:00:00+08:00"
    assert summary["files"] == 3
    assert summary["total_size"] > 0
    assert summary["tokenizers"] == ["Qwen2.5-0.5B-Instruct"]
    assert summarize_pack(tmp_path / "empty") == {}


def test_sanitize_log_line_box_characters():
    """日志行编码兜底：Unicode 制表符转 ASCII，GBK 兜底替换（现场乱码问题）。"""
    from ucm_accept.utils import sanitize_log_line

    line = "╒══ Metric (tok/s) ═══╕ Total Prompt tok/s │ 7847524.01 │"
    sanitized = sanitize_log_line(line)
    assert "╒" not in sanitized and "│" not in sanitized
    assert "+== Metric (tok/s) ===+ Total Prompt tok/s | 7847524.01 |" in sanitized
    # GBK 兜底：无法编码的残留字符替换为 '?' 而非乱码
    assert sanitize_log_line("仪表 ✓ 🚀") == "仪表 ? ?"
