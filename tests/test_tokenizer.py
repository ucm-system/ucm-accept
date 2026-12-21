from __future__ import annotations

from pathlib import Path

from ucm_accept.tokenizer import (
    TEMPLATE_DIR,
    ensure_chat_template,
    has_chat_template,
    supplement_chat_template,
    template_for_name,
)


def _make_tokenizer(root: Path, name: str, *, config_extra: dict | None = None,
                    jinja: bool = False, python_template: bool = False) -> Path:
    path = root / name
    path.mkdir(parents=True)
    (path / "tokenizer.json").write_text('{"version": "1.0"}', encoding="utf-8")
    config = {"tokenizer_class": "PreTrainedTokenizerFast"}
    config.update(config_extra or {})
    (path / "tokenizer_config.json").write_text(
        __import__("json").dumps(config), encoding="utf-8"
    )
    if jinja:
        (path / "chat_template.jinja").write_text("{{ messages }}", encoding="utf-8")
    if python_template:
        (path / "tokenization_kimi.py").write_text(
            "class TikTokenTokenizer:\n    def apply_chat_template(self, messages, **kw):\n        return [1]\n",
            encoding="utf-8",
        )
    return path


def test_has_chat_template_detection(tmp_path: Path):
    inline = _make_tokenizer(tmp_path, "qwen-inline", config_extra={"chat_template": "{{ x }}"})
    jinja = _make_tokenizer(tmp_path, "glm-jinja", jinja=True)
    missing = _make_tokenizer(tmp_path, "DeepSeek-V4-Flash")
    null_template = _make_tokenizer(tmp_path, "null-tpl", config_extra={"chat_template": None})
    python_tpl = _make_tokenizer(tmp_path, "Kimi-K3", python_template=True)
    assert has_chat_template(inline)
    assert has_chat_template(jinja)
    assert not has_chat_template(missing)
    assert not has_chat_template(null_template)
    assert has_chat_template(python_tpl)
    # 非目录路径（模型 ID）不阻断
    assert has_chat_template("/not/a/local/dir")


def test_template_for_name_picks_family_templates():
    assert template_for_name("DeepSeek-V4-Flash").name == "deepseek.jinja"
    assert template_for_name("ZhipuAI/GLM-5.3").name == "glm.jinja"
    assert template_for_name("MiniMax-M3").name == "minimax.jinja"
    assert template_for_name("Kimi-K2.7-Code").name == "kimi.jinja"
    assert template_for_name("Qwen3.8-27B").name == "qwen.jinja"
    assert template_for_name("some-custom-model").name == "chatml.jinja"
    for name in ("deepseek.jinja", "glm.jinja", "minimax.jinja", "kimi.jinja", "qwen.jinja", "chatml.jinja"):
        assert (TEMPLATE_DIR / name).is_file()


def test_supplement_chat_template_writes_jinja(tmp_path: Path):
    deepseek = _make_tokenizer(tmp_path, "DeepSeek-V4-Pro")
    status = supplement_chat_template(deepseek)
    assert status == "added:deepseek.jinja"
    assert (deepseek / "chat_template.jinja").is_file()
    assert has_chat_template(deepseek)
    # 再补一次识别为已有
    assert supplement_chat_template(deepseek) == "present"

    # config 里显式 chat_template: null 也要被清理，避免压住 jinja
    null_tpl = _make_tokenizer(tmp_path, "GLM-5.2", config_extra={"chat_template": None})
    assert supplement_chat_template(null_tpl) == "added:glm.jinja"
    assert '"chat_template": null' not in (null_tpl / "tokenizer_config.json").read_text(encoding="utf-8")

    # Python 模板实现（Kimi-K3）不需要也不应补 Jinja
    kimi = _make_tokenizer(tmp_path, "Kimi-K3", python_template=True)
    assert supplement_chat_template(kimi) == "skip-python"
    assert not (kimi / "chat_template.jinja").exists()


def test_ensure_chat_template_creates_overlay_without_touching_source(tmp_path: Path):
    source = _make_tokenizer(tmp_path / "pack", "DeepSeek-V4-Flash")
    work = tmp_path / "run"
    emitted: list[str] = []
    result = ensure_chat_template(source, work, emit=emitted.append)
    assert result != str(source)
    overlay = Path(result)
    assert overlay.is_dir()
    assert (overlay / "chat_template.jinja").is_file()
    assert (overlay / "tokenizer.json").exists()
    # 原目录（只读资产包）未被修改
    assert not (source / "chat_template.jinja").exists()
    assert emitted and "chat_template" in emitted[0]
    # 已有模板时原样返回
    assert ensure_chat_template(overlay, work, emit=emitted.append) == str(overlay)
    assert len(emitted) == 1
