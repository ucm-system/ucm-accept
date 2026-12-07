from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
_spec = importlib.util.spec_from_file_location("gen_release_notes", _SCRIPTS / "gen_release_notes.py")
gen_release_notes = importlib.util.module_from_spec(_spec)
sys.modules["gen_release_notes"] = gen_release_notes
assert _spec is not None and _spec.loader is not None
_spec.loader.exec_module(gen_release_notes)

load_assets_manifest = gen_release_notes.load_assets_manifest
build_notes = gen_release_notes.build_notes


def _write_manifest(tmp_path: Path) -> Path:
    manifest = {
        "schema_version": 1,
        "generated_at": "2026-12-07T10:00:00+08:00",
        "assets": [
            {"path": "tokenizers/Qwen2.5-0.5B-Instruct/tokenizer.json", "sha256": "a", "size": 7, "category": "tokenizer"},
            {"path": "tokenizers/DeepSeek-V3.1-Terminus/tokenizer.json", "sha256": "b", "size": 7, "category": "tokenizer"},
            {"path": "evalscope-cache/gsm8k/x", "sha256": "c", "size": 1024**3, "category": "dataset-cache"},
            {"path": "datasets/multiturn/demo.jsonl", "sha256": "d", "size": 10, "category": "dataset"},
        ],
    }
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return path


def test_load_assets_manifest_summarizes(tmp_path: Path):
    info = load_assets_manifest(str(_write_manifest(tmp_path)))
    assert info["files"] == 4
    assert info["tokenizers"] == ["DeepSeek-V3.1-Terminus", "Qwen2.5-0.5B-Instruct"]
    assert info["categories"]["dataset-cache"] == 1
    assert info["total_size"] >= 1024**3
    assert load_assets_manifest("") == {}
    assert load_assets_manifest(str(tmp_path / "nope.json")) == {}


def test_notes_asset_section_uses_real_manifest(tmp_path: Path):
    info = load_assets_manifest(str(_write_manifest(tmp_path)))
    notes = build_notes("v1.2.0", "ucm-system/ucm-accept", "ghcr.io/x/ucm-accept", info)
    # OS 下载表第一行即资源包（全平台通用）
    table = notes.split("### 按 OS 下载")[1].split("###")[0]
    rows = [line for line in table.splitlines() if line.startswith("|")]
    assert rows[2].startswith("| 离线资源包 | 全平台通用 |")  # rows[0] 表头、rows[1] 分隔线
    # 内容速览来自真实清单：tokenizer 数量与名称、解压后大小、生成时间
    assert "| Tokenizer | 2 个模型 |" in notes
    assert "DeepSeek-V3.1-Terminus" in notes
    assert "解压后约 1.0 GiB" in notes
    assert "2026-12-07T10:00:00+08:00" in notes
    # PowerShell 合并命令按卷数自适应（无 part-00+part-01 硬编码）
    assert "Sort-Object Name" in notes
    assert "part-00+ucm-assets" not in notes
    # 兼容性 / 排查指引齐备
    assert "manifest schema 1" in notes
    assert "分卷不完整" in notes
    assert "sha256sum -c" in notes


def test_notes_asset_section_without_manifest_is_generic():
    notes = build_notes("v1.2.0", "ucm-system/ucm-accept", "ghcr.io/x/ucm-accept", {})
    assert "| 离线资源包 | 全平台通用 |" in notes
    assert "以包内 `manifest.json` 为准" in notes
    assert "16 个 tokenizer" not in notes  # 不再硬编码数字
    assert "Sort-Object Name" in notes


def test_notes_tooling_section_states_audience():
    """工具链章节必须写明谁需要：exe/deb/rpm/Docker 用户不下载；venv 手工部署与 BFCL 补装才需要。"""
    notes = build_notes("v1.2.0", "ucm-system/ucm-accept", "ghcr.io/x/ucm-accept", {})
    assert "多数用户不需要下载" in notes
    assert "已内置工具本体与 EvalScope" in notes
    assert "venv + pip 手工部署" in notes
    assert "BFCL-v3" in notes
    assert "--no-index --find-links wheelhouse" in notes
