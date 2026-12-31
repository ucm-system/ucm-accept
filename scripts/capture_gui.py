#!/usr/bin/env python3
"""生成 GitHub Pages 完整操作指南站点（Windows 视角，Apple 风格）。

流程全部真实走通（mock 模式，不产生真实外呼）：
    1. Release 页下载徽标表（可选，--release-url 提供时截取）
    2. 资产包准备：prepare_assets 生成真实资产包并打 tar.gz
    3. GUI 首页 → 齿轮「离线资产包」→ 填路径导入并校验
    4. 展开项内配置 → 执行验收（运行态截图）→ 结论与结果页
    5. 报告 HTML

产物（--out 目录）：
    index.html            完整操作指南
    screenshots/*.png     各步骤截图
    guide-pack/           演示用资产包（不入站点）
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PORT = 8321
BASE_URL = f"http://127.0.0.1:{PORT}"


def wait_ready(seconds: int = 60) -> bool:
    for _ in range(seconds // 2):
        try:
            conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=3)
            conn.request("GET", "/")
            conn.getresponse().read()
            conn.close()
            return True
        except OSError:
            time.sleep(2)
    return False


ANSI_COLORS = {"32": "#3fb950", "31": "#f85149", "33": "#d29922",
               "36": "#79c0ff", "1": "#f0f6fc", "2": "#8b949e"}

# 截图说明的唯一来源：capture() 采集时写入，--reuse-screenshots 复用时回填。
SHOT_CAPTIONS = {
    "release": "Release 页下载 — 按 OS 徽标点击即下载（Windows 选 zip）",
    "home": "双击 ucm-accept.exe 打开验收菜单，输入 G 启动浏览器 GUI",
    "probe": "检测连通 — 绿色状态行说明地址、模型名与上下文窗口都对得上",
    "assets-status": "资产包状态 — 齿轮面板里看校验结果与内置 tokenizer",
    "assets-import": "导入资源包 — 填 tar.xz 路径，解压 + SHA256 校验一步完成",
    "item-config": "每项配置 — 行内「配置」展开，改完即生效",
    "agent-config": "Agent 配置 — 内存要求与降级 smoke 提示",
    "progress": "执行进度 — 当前测试项、当前步骤、总进度条与逐项状态一目了然",
    "running": "运行日志 — 每行带 [perf] / [multiturn] 等测试项前缀与进度百分比（mock 演示）",
    "report-history": "历史任务 — 报告区顶部可切换查看任意历史 run，导出跟随所选任务",
    "result": "验收结论 — 结论、各项状态与耗时一览",
    "report": "完整报告 — 自包含 HTML，可导出 PDF，离线归档分发",
    "bundle": "打包下载 — 报告 + EvalScope 原始产物一个 zip 带走",
    "doctor": "现场自检 — --doctor 逐项检查引擎、资产包与连通性（演示环境为 mock 自检，现场以实际输出为准）",
    "cli-menu": "不进浏览器也行 — 双击 exe 直接在验收菜单里完成全部操作",
    "compare-select": "结果对比 — 勾选两次验收（GUI 与 CLI 的结果同目录互通）",
    "compare-report": "对比报告 — 多次验收并排：指标、曲线与逐项结论",
    "assistant": "AI 现网排障助手 — 宽屏抽屉、左侧模型/工具设置、流式 Markdown 与代码高亮",
}

DOCKER_CAPTIONS = {
    "docker-cli": "容器内验收菜单（交互式 CLI）",
    "docker-import": "菜单 [P] 导入资产包并校验",
    "docker-run": "执行所选范围后的验收结论",
    "docker-report": "菜单 [R] 查看最近报告",
}


def _grid_escape(seg: str) -> str:
    """HTML 转义 + 中文全角字符锁死为 2ch 宽（浏览器等宽字体下表格才真正对齐）。

    终端模拟器会把东亚宽字符固定按 2 个单元格排版；浏览器不会，CJK 回退字体
    实际字宽往往不是 ASCII 的整 2 倍，导致 Pages 里 CLI 表格看起来错位。
    这里把每个宽字符包成 2ch 的 inline-block，ASCII 仍是 1 个等宽字符，网格
    与 wcwidth / prettytable 的计算一致。
    """
    out: list[str] = []
    for ch in seg:
        if ch == "\n":
            out.append(ch)
            continue
        esc = ch.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        width = "2ch" if unicodedata.east_asian_width(ch) in {"W", "F"} else "1ch"
        out.append(
            f'<span style="display:inline-block;width:{width};text-align:center">{esc}</span>'
        )
    return "".join(out)


def _ansi_to_html(text: str) -> str:
    """ANSI 着色输出 → 终端风格 HTML 片段。"""
    text = text.replace("\r", "")
    text = re.sub(r"\x1b\[K|\x1b\[\?2004[hl]", "", text)
    esc = _grid_escape

    rendered, cursor, color = "", 0, None
    for m in re.finditer(r"\x1b\[(\d+)m", text):
        seg = text[cursor:m.start()]
        rendered += (f'<span style="color:{color}">{esc(seg)}</span>' if color else esc(seg))
        color = ANSI_COLORS.get(m.group(1))
        cursor = m.end()
    tail = text[cursor:]
    rendered += (f'<span style="color:{color}">{esc(tail)}</span>' if color else esc(tail))
    return rendered


def _pty_capture(inner: str, timeout: int = 180, feed: str = "") -> str:
    """在伪终端里跑一条命令并返回输出（无 script 的平台返回空串）。

    feed 要喂给 **script 自己的 stdin**（它再转发进 pty），不能拼在 inner 前面：
    `printf … | cd … && cmd` 里管道只绑到 cd，cmd 拿到的仍是 pty，
    交互菜单才会正常出现；反过来接管道会让程序判定 stdin 不是终端而直接打印帮助。
    """
    if shutil.which("script") is None:
        return ""
    cmd = f"script -qec {shlex.quote(inner)} /dev/null"
    if feed:
        cmd = f"({feed}) | {cmd}"
    res = subprocess.run(["bash", "-lc", cmd], capture_output=True, timeout=timeout,
                         stdin=subprocess.DEVNULL)
    return (res.stdout or b"").decode("utf-8", "replace")


def _guide_pack_env() -> str:
    pack = os.environ.get("UCM_GUIDE_PACK", "")
    return f'UCM_ASSETS_DIR="{pack}" ' if pack else "UCM_ASSETS_DIR= "


def capture_cli_menu_html() -> str:
    """pty 跑一次交互菜单（立即 Q 退出），ANSI 输出转终端风格 HTML。"""
    out_dir = tempfile.mkdtemp(prefix="ucm-cli-")
    inner = (f'cd "{ROOT}" && CUDA_VISIBLE_DEVICES="" {_guide_pack_env()}'
             f'"{sys.executable}" -m ucm_accept --mock --outputs "{out_dir}"')
    return _ansi_to_html(_pty_capture(inner, 120, feed='printf "Q\\n"'))


def capture_doctor_html() -> str:
    """真实跑一次 --doctor（mock 引擎），ANSI 输出转终端风格 HTML。"""
    inner = (f'cd "{ROOT}" && CUDA_VISIBLE_DEVICES="" {_guide_pack_env()}'
             f'"{sys.executable}" -m ucm_accept --doctor --mock')
    return _ansi_to_html(_pty_capture(inner, 180))


def _clip(text: str, start_marker: str, end_marker: str | None = None) -> str:
    """截取输出片段：start_marker 起始；end_marker 缺省时取到结尾。"""
    i = text.find(start_marker)
    if i < 0:
        return text
    if end_marker and end_marker in text[i + len(start_marker):]:
        j = text.index(end_marker, i + len(start_marker))
        return text[i:j + len(end_marker)]
    return text[i:]


def _strip_tails(text: str) -> str:
    return re.sub(r"\n{3,}", "\n\n", text.rstrip())


def _trim_main_menu(text: str) -> str:
    """截掉输出末尾的主菜单横幅，避免图里留半截菜单。"""
    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text).replace("\r", "")
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if re.fullmatch(r"={30,}", line.strip()):
            nxt = next((x for x in lines[i + 1:i + 4] if x.strip()), "")
            if "UCM 推理加速验收工具" in nxt:
                return "\n".join(lines[:i]).rstrip()
    return text


def _pty_run(engine: str, image: str, mounts: list[str], feed: str,
             timeout: int, tail_only: bool = False) -> str:
    """script -qec 外层 pty 跑交互容器，按键序列喂给 script 的 stdin。"""
    mount_args = " ".join(f"-v {m}" for m in mounts)
    inner = (f'{engine} run --rm -it {mount_args} {image} '
             f'--outputs /data/outputs --config /dev/null')
    cmd = f"script -qec {shlex.quote(inner)} /dev/null"
    if feed:
        cmd = f"({feed}) | {cmd}"
    res = subprocess.run(["bash", "-lc", cmd], capture_output=True, timeout=timeout,
                         stdin=subprocess.DEVNULL)
    out = (res.stdout or b"").decode("utf-8", "replace") + \
        (res.stderr or b"").decode("utf-8", "replace")
    out = out.replace("\r", "")
    out = re.sub(r"\x1b\[K|\x1b\[\?2004[hl]", "", out)
    # 保留 ANSI 颜色（SGR），与 doctor / 验收菜单截图统一配色；只剥离光标控制序列
    out = re.sub(r"\x1b\[(?![0-9;]*m)[0-9;?]*[A-Za-z]", "", out)
    return out


def _term_body(cmd: str, output: str) -> str:
    """把一条命令 + 输出转成统一的终端窗口正文（含 ANSI 着色）。"""
    body = _ansi_to_html(_strip_tails(output))
    return (
        '<span style="color:#8b949e">$ </span>'
        f'<span style="color:#79c0ff">{_grid_escape(cmd)}</span>\n{body}'
    )


def _load_static_term_shots() -> dict[str, tuple[str, str]]:
    """无容器引擎/镜像拉取失败时的回退：仓库内置片段改为 (窗口标题, 正文 HTML)。"""
    titles = {
        "docker-cli": "docker run — 验收菜单",
        "docker-import": "docker run — 导入资源包",
        "docker-run": "docker run — 执行验收",
        "docker-report": "docker run — 查看报告",
    }
    static_dir = ROOT / "scripts" / "term-shots"
    shots: dict[str, tuple[str, str]] = {}
    for path in sorted(static_dir.glob("*.html")):
        # 静态片段存纯文本（首行 `$ 命令`），统一经 _term_body 走网格对齐渲染
        raw = path.read_text(encoding="utf-8")
        first, _, rest = raw.partition("\n")
        cmd = first[2:] if first.startswith("$ ") else first
        shots[path.stem] = (
            titles.get(path.stem, path.stem),
            _term_body(cmd, rest),
        )
    return shots


def capture_docker_shots(pack: Path, version: str = "") -> dict[str, tuple[str, str]]:
    """真实拉取官方镜像并采集容器内 CLI 交互；返回 {name: (窗口标题, 正文 HTML)}。

    统一输出为终端窗口正文，由 ``capture_terminal_shots`` 用同一套 macOS 窗口
    样式截成 PNG，避免与 doctor / 验收菜单 截图风格割裂。
    """
    def run(cmd: list[str], timeout: int) -> str:
        res = subprocess.run(cmd, capture_output=True, timeout=timeout)
        return ((res.stdout or b"") + (res.stderr or b"")).decode("utf-8", "replace")

    engine = shutil.which("podman") or shutil.which("docker")
    if not engine:
        print("  无容器引擎，Docker 终端图使用仓库内置片段", flush=True)
        return _load_static_term_shots()

    image = f"ghcr.io/ucm-system/ucm-accept:{version or 'latest'}"
    print(f"  {engine} pull {image}（首次约几百 MB）…", flush=True)
    pull_out = run([engine, "pull", image], 900).lower()
    if "error" in pull_out or "denied" in pull_out or "not found" in pull_out:
        print("  镜像拉取失败，Docker 终端图使用仓库内置片段", flush=True)
        return _load_static_term_shots()

    shots: dict[str, tuple[str, str]] = {}
    mount = f"{pack}:/opt/ucm-accept/assets"
    out_dir = Path(tempfile.mkdtemp(prefix="ucm-docker-run-"))
    os.chmod(out_dir, 0o777)  # 容器内以 uid 999 运行
    outs = f"{out_dir}:/data/outputs"
    run_cmd = f"docker run --rm -it -v /data/ucm/assets:/opt/ucm-accept/assets \\\n  {image}"

    # ① 容器内菜单首屏（isatty：外层 pty）
    menu_out = _pty_run(engine, image, [mount, outs], 'sleep 3; printf "Q\n"', 120)
    shots["docker-cli"] = (
        image,
        _term_body(run_cmd, _strip_tails(_clip(menu_out, "=" * 20, "请选择:"))),
    )

    # ② P → [1] 导入资产包（容器内路径）；按键没对上就重试，别把「无效选择」截进图里
    import_feed = ('sleep 4; printf "P\n"; sleep 3; printf "1\n"; sleep 3; '
                   'printf "/opt/ucm-accept/assets\n"; sleep 8; printf "\n"; sleep 2; '
                   'printf "B\n"; sleep 2; printf "Q\n"')
    p_out = ""
    for attempt in range(3):
        p_out = _pty_run(engine, image, [mount, outs], import_feed, 300)
        if "资源包路径" in p_out and "无效选择，请输入 1-3" not in p_out:
            break
        print(f"  导入截图第 {attempt + 1} 次没对上按键，重试", flush=True)
    shots["docker-import"] = (
        image,
        _term_body(
            "菜单 [P] → [1] 导入资源包（容器内挂载点 /opt/ucm-accept/assets）",
            _strip_tails(_trim_main_menu(_clip(p_out, "── 资产包 ──"))),
        ),
    )

    # ③ 真实跑一次（非交互），拿验收结论
    a_out = _clip(run([engine, "run", "--rm", "-v", mount, "-v", outs, image,
                       "--mock", "--fast", "--all", "--outputs", "/data/outputs"], 1800),
                  "验收结论：")
    shots["docker-run"] = (
        image,
        _term_body(f"docker run --rm … {image} --mock --fast --all", _strip_tails(a_out)),
    )

    # ④ 菜单 [R] 读同一份输出目录里的报告
    r_out = _pty_run(engine, image, [mount, outs],
                     'sleep 4; printf "R\n"; sleep 3; printf "Q\n"', 300)
    shots["docker-report"] = (
        image,
        _term_body(
            "菜单 [R] 查看最近报告",
            _strip_tails(_trim_main_menu(_clip(r_out, "验收结论："))),
        ),
    )

    return shots


def prepare_guide_pack(out_dir: Path) -> tuple[Path, Path]:
    """生成演示用真实资产包（含 manifest）及其 tar.xz，返回 (pack_root, tar_path)。

    演示包按真实清单补齐 17 个 tokenizer 目录与两个多轮预构建文件，截图里的
    「内置 tokenizer 17 个 / manifest 全部完整」才与现场资源包观感一致；文件
    都是占位小文件，导入校验仍然秒级。
    """
    pack = out_dir / "guide-pack"
    pack.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [sys.executable, "scripts/prepare_assets.py", "--assets-dir", str(pack),
         "--init", "--seed-bundled"],
        cwd=str(ROOT), check=True, capture_output=True,
    )
    manifest_path = ROOT / "packaging" / "assets-manifest.json"
    try:
        tokenizer_repos = json.loads(manifest_path.read_text(encoding="utf-8")).get("tokenizers", [])
    except (OSError, json.JSONDecodeError):
        tokenizer_repos = []
    for repo in tokenizer_repos:
        name = str(repo).rsplit("/", 1)[-1]
        tok_dir = pack / "tokenizers" / name
        tok_dir.mkdir(parents=True, exist_ok=True)
        (tok_dir / "tokenizer.json").write_text('{"version": "1.0"}', encoding="utf-8")
        (tok_dir / "tokenizer_config.json").write_text(
            json.dumps({"tokenizer_class": "PreTrainedTokenizerFast"}, ensure_ascii=False),
            encoding="utf-8",
        )
        (tok_dir / "chat_template.jinja").write_text("{{ messages }}", encoding="utf-8")
    # 多轮预构建占位文件：让 doctor / 导入摘要显示 4 个场景均可用
    mt_dir = pack / "datasets" / "multiturn"
    mt_dir.mkdir(parents=True, exist_ok=True)
    (mt_dir / "swe_smith_agentic.json").write_text("[]\n", encoding="utf-8")
    (mt_dir / "trie_merged_8k.jsonl").write_text("[]\n", encoding="utf-8")
    subprocess.run(
        [sys.executable, "scripts/prepare_assets.py", "--assets-dir", str(pack),
         "--output", str(pack / "manifest.json")],
        cwd=str(ROOT), check=True, capture_output=True,
    )
    tar_path = out_dir / "ucm-assets-guide.tar.xz"
    if tar_path.exists():
        tar_path.unlink()
    with tarfile.open(tar_path, "w:xz") as tar:
        tar.add(pack, arcname=".")
    return pack, tar_path


def _term_window_html(title: str, body_html: str) -> str:
    """把一段终端输出包成带窗口标题栏的页面，用于元素级截图。"""
    return f"""<!DOCTYPE html><html><body style="margin:0;background:#0d1117">
<div id="term-window" style="max-width:880px;margin:24px auto;background:#161b22;border-radius:12px;overflow:hidden;
     box-shadow:0 8px 24px rgba(0,0,0,.4)">
<div style="background:#21262d;padding:10px 14px;display:flex;gap:8px">
  <span style="width:12px;height:12px;border-radius:50%;background:#ff5f57"></span>
  <span style="width:12px;height:12px;border-radius:50%;background:#febc2e"></span>
  <span style="width:12px;height:12px;border-radius:50%;background:#28c840"></span>
  <span style="color:#8b949e;font-size:12px;margin-left:10px;font-family:monospace">{title}</span></div>
<pre style="margin:0;padding:18px 22px;color:#c9d1d9;font-family:'Cascadia Mono',Consolas,monospace;
     font-size:12.5px;line-height:1.45;white-space:pre-wrap">{body_html}</pre>
</div></body></html>"""


def _launch_chromium(p):
    """启动 Chromium：优先 Playwright 自带，缺失时回退系统 Chrome/Edge。"""
    try:
        return p.chromium.launch(args=["--no-sandbox"])
    except Exception:
        candidates = [
            os.environ.get("UCM_BROWSER_EXE", ""),
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            "/usr/bin/google-chrome",
            "/usr/bin/chromium",
        ]
        executable = next((path for path in candidates if path and Path(path).exists()), "")
        if not executable:
            raise
        return p.chromium.launch(executable_path=executable, args=["--no-sandbox"])


def capture_terminal_shots(
    out_dir: Path,
    docker_shots: dict[str, tuple[str, str]],
    pages: list[dict],
) -> None:
    """把容器 CLI 交互输出用统一的 macOS 终端窗口样式截成 PNG（与 doctor/cli-menu 同风格）。"""
    if not docker_shots:
        return
    from playwright.sync_api import sync_playwright

    shots_dir = out_dir / "screenshots"
    shots_dir.mkdir(parents=True, exist_ok=True)
    existing = {item["file"] for item in pages}
    with sync_playwright() as p:
        browser = _launch_chromium(p)
        page = browser.new_page(viewport={"width": 1440, "height": 1080}, device_scale_factor=1.5)
        # 自动确认启动前摘要对话框（window.confirm）
        page.on("dialog", lambda dialog: dialog.accept())
        for name, (title, body_html) in docker_shots.items():
            if not body_html:
                print(f"  Docker 终端截图 {name} 跳过（无输出）", flush=True)
                continue
            page.set_content(_term_window_html(title, body_html))
            page.wait_for_timeout(400)
            path = shots_dir / f"{name}.png"
            page.locator("#term-window").screenshot(path=str(path))
            file = f"screenshots/{name}.png"
            if file not in existing:
                pages.append({"file": file, "caption": DOCKER_CAPTIONS.get(name, name)})
                existing.add(file)
            print(f"  截图 {name}", flush=True)
        browser.close()


def capture(out_dir: Path, tar_path: Path, release_url: str, outputs_dir: Path | None = None) -> list[dict]:
    from playwright.sync_api import sync_playwright

    shots_dir = out_dir / "screenshots"
    shots_dir.mkdir(parents=True, exist_ok=True)
    pages: list[dict] = []

    def shot(name: str, full: bool = False) -> None:
        path = shots_dir / f"{name}.png"
        page.screenshot(path=str(path), full_page=full)
        pages.append({"file": f"screenshots/{name}.png", "caption": SHOT_CAPTIONS[name]})
        print(f"  截图 {name}", flush=True)

    def term_shot(name: str, title: str, body_html: str) -> None:
        if not body_html:
            print(f"  终端截图 {name} 跳过（当前平台无 pty 输出）", flush=True)
            return
        page.set_content(_term_window_html(title, body_html))
        page.wait_for_timeout(400)
        path = shots_dir / f"{name}.png"
        page.locator("#term-window").screenshot(path=str(path))
        pages.append({"file": f"screenshots/{name}.png", "caption": SHOT_CAPTIONS[name]})
        print(f"  截图 {name}", flush=True)

    with sync_playwright() as p:
        browser = _launch_chromium(p)
        page = browser.new_page(viewport={"width": 1440, "height": 1080}, device_scale_factor=1.5)
        # 自动确认启动前摘要对话框（window.confirm）
        page.on("dialog", lambda dialog: dialog.accept())

        # 1. Release 下载页（真实 GitHub 页面，失败则跳过不阻塞）
        if release_url:
            try:
                page.goto(release_url, wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(3000)
                shot("release")
            except Exception as exc:  # noqa: BLE001
                print(f"  release 截图跳过：{exc}", flush=True)

        # 2. GUI 首页
        page.goto(BASE_URL, wait_until="domcontentloaded")
        page.wait_for_selector(".hero", timeout=30000)
        page.wait_for_timeout(2500)
        shot("home")

        # 3. 检测连通（mock 引擎：绿色状态行演示成功态）
        page.fill("#base_url", "http://127.0.0.1:8801/v1")
        page.fill("#model", "qwen3-0.6b")
        page.click("#btn-probe")
        try:
            page.wait_for_selector("#probe_result .probe-ok", timeout=15000)
        except Exception as exc:  # noqa: BLE001
            print(f"  连通截图跳过：{exc}", flush=True)
        page.locator("#probe_result").scroll_into_view_if_needed()
        page.wait_for_timeout(600)
        shot("probe")

        # 4. 离线资产包（现已直接平铺在左侧面板，无需点齿轮）
        page.wait_for_timeout(800)
        page.locator("#assets-status").scroll_into_view_if_needed()
        page.wait_for_timeout(400)
        shot("assets-status")

        # 5. 导入并校验（填 tar.xz 路径，真实走导入流程）
        page.fill("#assets-path", str(tar_path))
        page.click("text=导入并校验")
        page.wait_for_timeout(4000)
        page.locator("#assets-result").scroll_into_view_if_needed()
        shot("assets-import")

        # 6. 展开项内配置
        page.locator("#item-multiturn button.link").first.click()
        page.wait_for_timeout(900)
        page.locator("#item-multiturn").scroll_into_view_if_needed()
        shot("item-config")

        # 6b. Agent 配置（内存要求提示）——元素级截图，突出内存说明
        page.locator("#item-agent button.link").first.click()
        page.wait_for_timeout(700)
        page.locator("#item-agent").scroll_into_view_if_needed()
        page.wait_for_timeout(500)
        page.locator("#item-agent").screenshot(path=str(shots_dir / "agent-config.png"))
        pages.append({"file": "screenshots/agent-config.png", "caption": SHOT_CAPTIONS["agent-config"]})
        print("  截图 agent-config", flush=True)
        # 收起配置面板，避免后面运行态截图残留展开的输入框
        page.locator("#item-multiturn button.link").first.click()
        page.locator("#item-agent button.link").first.click()
        page.wait_for_timeout(500)

        # 7. 执行验收：运行态（先截进度面板，再截日志区）
        page.click("text=执行勾选的验收测试")
        try:
            page.locator("#confirm-modal-ok").wait_for(state="visible", timeout=3000)
            page.locator("#confirm-modal-ok").click()
        except Exception:  # noqa: BLE001 - 兼容无确认弹窗模式
            pass
        page.wait_for_timeout(1500)
        try:
            page.locator("#progress-card").scroll_into_view_if_needed()
            page.wait_for_timeout(400)
            page.locator("#progress-card").screenshot(path=str(shots_dir / "progress.png"))
            pages.append({"file": "screenshots/progress.png", "caption": SHOT_CAPTIONS["progress"]})
            print("  截图 progress", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"  progress 截图跳过：{exc}", flush=True)
        page.locator(".log-toolbar").scroll_into_view_if_needed()
        page.wait_for_timeout(250)
        shot("running")

        # 8. 结论卡（等待 verdict 出现结论文本）
        verdict_done = False
        verdict_text = ""
        for _ in range(300):
            verdict_text = page.locator(".verdict").inner_text()
            if ("通过" in verdict_text or "未完成" in verdict_text) and "执行" not in verdict_text[:6]:
                verdict_done = True
                break
            page.wait_for_timeout(1000)
        if not verdict_done:
            # 轮询耗尽说明任务未完成甚至未启动（如启动前弹窗/校验被拦截）：
            # 此时后续 result/report/bundle 截图全是运行态废片，对比面板也只会
            # 有 CLI 第二跑的 1 个 run。在根因处 fail fast，避免拖到无关步骤报错。
            raise RuntimeError(
                f"验收结论 300s 内未出现（当前 verdict：{verdict_text!r}）——"
                "验收任务可能未启动（弹窗/校验拦截）或仍在执行"
            )
        page.wait_for_timeout(1500)
        page.locator(".verdict").scroll_into_view_if_needed()
        shot("result")

        # 9. 报告 HTML
        page.wait_for_timeout(800)
        shot("report", full=True)

        # 10. 打包下载入口（报告 + EvalScope 产物）
        page.locator("text=打包 ZIP").scroll_into_view_if_needed()
        page.wait_for_timeout(500)
        shot("bundle")

        # 10.5 AI 现网排障助手抽屉（宽屏 + 流式诊断 + 左侧设置面板）
        try:
            page.click("#assist-fab")
            page.wait_for_timeout(400)
            first_card = page.locator("#assist-msgs-inner .assist-card").first
            if first_card.count() > 0:
                first_card.click()
                for _ in range(40):
                    if page.locator("#assist-send").inner_text().strip() == "发送":
                        break
                    page.wait_for_timeout(500)
                page.wait_for_timeout(400)
            page.click("#assist-tab-settings")
            page.wait_for_timeout(300)
            shot("assistant")
            page.click("#assist-drawer button[title='关闭']")
            page.wait_for_timeout(300)
            print("  截图 assistant", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"  assistant 截图跳过：{exc}", flush=True)

        # 11/12. 终端：现场自检与验收菜单（真实命令输出）
        term_shot("doctor", "ucm-accept --doctor", capture_doctor_html())
        term_shot("cli-menu", "ucm-accept.exe — 验收菜单", capture_cli_menu_html())

        # 13. 结果对比：CLI 跑第二次（共享输出目录）→ 对比面板选两个结果 → 生成
        shared_outputs = outputs_dir or (out_dir / "outputs")
        subprocess.run(
            [sys.executable, "-m", "ucm_accept", "--mock", "--all",
             "--outputs", str(shared_outputs)],
            cwd=str(ROOT), check=True, capture_output=True, timeout=1800,
        )
        page.goto(BASE_URL, wait_until="domcontentloaded")
        page.wait_for_timeout(1800)
        # 历史任务切换：报告区「查看任务」下拉选择另一个 run
        try:
            options = page.locator("#report-run-select option").all()
            if len(options) >= 2:
                page.locator("#report-run-select").select_option(index=1)
                page.wait_for_timeout(1500)
                page.locator("#report-wrap").scroll_into_view_if_needed()
                page.wait_for_timeout(600)
                shot("report-history")
        except Exception as exc:  # noqa: BLE001
            print(f"  report-history 截图跳过：{exc}", flush=True)
        page.click("text=结果对比")
        page.wait_for_timeout(800)
        page.click("text=+ 添加结果")
        page.wait_for_timeout(500)
        labels = ["加速后", "原生基线"]
        for i, sel in enumerate(page.locator("#compare-rows .cmp-row").all()):
            sel.locator("select.cmp-source").select_option(index=i + 1)
            sel.locator("input.cmp-label").fill(labels[i])
        page.locator("#compare-panel").scroll_into_view_if_needed()
        shot("compare-select")
        with page.context.expect_page(timeout=30000) as popup:
            page.click("text=生成对比报告")
        compare_page = popup.value
        compare_page.wait_for_load_state("domcontentloaded")
        compare_page.wait_for_timeout(1500)
        compare_page.set_viewport_size({"width": 1440, "height": 1080})
        path = shots_dir / "compare-report.png"
        compare_page.screenshot(path=str(path), full_page=True)
        pages.append({"file": "screenshots/compare-report.png",
                      "caption": SHOT_CAPTIONS["compare-report"]})
        print("  截图 compare-report", flush=True)

        browser.close()
    return pages


def _esc(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _md_inline(text: str) -> str:
    """行内 Markdown → HTML（代码 / 加粗 / 链接 / <https://…> 自动链接）。

    替换一律用函数取 group，不用反向引用：反向引用曾被写坏成裸控制字符，
    站点上所有行内文本（代码、加粗、链接）因此整片消失、HTML 里混入 0x01。
    """
    text = _esc(text)
    text = re.sub(r"`([^`]+)`", lambda m: f"<code>{m.group(1)}</code>", text)
    text = re.sub(r"\*\*([^*]+)\*\*", lambda m: f"<b>{m.group(1)}</b>", text)
    text = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)",
                  lambda m: f'<a href="{m.group(2)}">{m.group(1)}</a>', text)
    text = re.sub(r"&lt;(https?://[^&\s]+)&gt;",
                  lambda m: f'<a href="{m.group(1)}">{m.group(1)}</a>', text)
    return text


def _md_table_html(rows: list[str]) -> str:
    """Markdown 表格 → HTML。首行是表头，第二个「全是横线」的行是分隔行。"""
    def cells(row: str) -> list[str]:
        return [c.strip() for c in row.strip().strip("|").split("|")]

    def is_sep(row: str) -> bool:
        cs = cells(row)
        return bool(cs) and all(c and set(c) <= set("- :") for c in cs)

    if len(rows) < 2 or is_sep(rows[0]):
        return ""
    head = "".join(f"<th>{_md_inline(c)}</th>" for c in cells(rows[0]))
    body = []
    for row in rows[1:]:
        if is_sep(row):
            continue
        body.append("<tr>" + "".join(f"<td>{_md_inline(c)}</td>" for c in cells(row)) + "</tr>")
    return ('<table class="md-table"><thead><tr>' + head + "</tr></thead><tbody>"
            + "".join(body) + "</tbody></table>")


def md_to_html(md_text: str, resolve_fig=None, heading_sink: list[dict] | None = None,
               id_prefix: str = "guide") -> str:
    """极简 Markdown → HTML（站点文档用）：标题/代码块/表格/列表/图片/分隔线。

    - `<!--FIG:name-->` 交给 resolve_fig 换成真实截图；解析不到就整段丢弃，
      绝不留下「截图：…」这类占位文字。
    - 其他 HTML 注释一律丢弃。
    - 标题自动分配稳定 id 并写入 heading_sink（供侧边目录锚点与滚动高亮使用）。
    """
    out: list[str] = []
    lines = md_text.splitlines()
    i = 0
    in_code = False
    code_buf: list[str] = []
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if stripped.startswith("```"):
            if in_code:
                out.append('<pre class="cmdcard">' + "\n".join(code_buf) + "</pre>")
                code_buf = []
            in_code = not in_code
            i += 1
            continue
        if in_code:
            code_buf.append(_esc(line))
            i += 1
            continue
        if not stripped:
            i += 1
            continue
        marker = re.fullmatch(r"<!--FIG:([a-z0-9-]+)-->", stripped)
        if marker:
            out.append(resolve_fig(marker.group(1)) if resolve_fig else "")
            i += 1
            continue
        if stripped.startswith("<!--"):
            i += 1  # 占位注释一律丢弃，不许变成可见文字
            continue
        if re.fullmatch(r"-{3,}|\*{3,}|_{3,}", stripped):
            out.append("<hr>")
            i += 1
            continue
        img = re.fullmatch(r"!\[([^\]]*)\]\(([^)\s]+)\)", stripped)
        if img:
            alt, src = img.group(1), img.group(2)
            if resolve_fig and not src.startswith(("http://", "https://")):
                out.append(resolve_fig(src, alt=alt))
            else:
                out.append(f'<figure><img src="{src}" alt="{_esc(alt)}" loading="lazy">'
                           f"<figcaption>{_esc(alt)}</figcaption></figure>")
            i += 1
            continue
        if stripped.startswith("|"):
            rows = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append(lines[i].strip())
                i += 1
            out.append(_md_table_html(rows))
            continue
        if stripped.startswith("#"):
            level = len(stripped) - len(stripped.lstrip("#"))
            raw_text = stripped.lstrip("#").strip()
            text = _md_inline(raw_text)
            tag = {1: "h2", 2: "h2", 3: "h3"}.get(level, "h4")
            heading_id = ""
            if level in (1, 2, 3):
                heading_id = f"{id_prefix}-sec-{len(heading_sink or []) + 1}"
                if heading_sink is not None:
                    plain = re.sub(r"`([^`]+)`", r"\1", raw_text)
                    plain = re.sub(r"\*\*([^*]+)\*\*", r"\1", plain)
                    heading_sink.append({"level": level, "text": plain, "id": heading_id})
            attr = f' id="{heading_id}"' if heading_id else ""
            if level == 1:
                attr += ' class="doc-title"'
            out.append(f"<{tag}{attr}>{text}</{tag}>")
            i += 1
            continue
        if stripped.startswith(">"):
            quote = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                quote.append(_md_inline(lines[i].strip().lstrip("> ").strip()))
                i += 1
            out.append("<aside>" + "<br>".join(q for q in quote if q) + "</aside>")
            continue
        if re.match(r"^- ", stripped) or re.match(r"^\d+\. ", stripped):
            items: list[str] = []
            ordered = bool(re.match(r"^\d+\. ", stripped))
            while i < len(lines):
                cur = lines[i].strip()
                if re.match(r"^- ", cur) or re.match(r"^\d+\. ", cur):
                    items.append(_md_inline(re.sub(r"^(- |\d+\. )", "", cur)))
                    i += 1
                elif items and cur and lines[i].startswith(("  ", "\t")):
                    items[-1] += " " + _md_inline(cur)
                    i += 1
                else:
                    break
            tag = "ol" if ordered else "ul"
            out.append(f"<{tag}>" + "".join(f"<li>{t}</li>" for t in items) + f"</{tag}>")
            continue
        out.append(f"<p>{_md_inline(stripped)}</p>")
        i += 1
    if in_code and code_buf:
        out.append('<pre class="cmdcard">' + "\n".join(code_buf) + "</pre>")
    return "\n".join(x for x in out if x)


def _resolve_assets_version(fallback_version: str = "") -> str:
    """从 packaging/assets-manifest.json 读取实际资产包版本号（v1.6.5 起可复用旧版资产包）。"""
    manifest_path = ROOT / "packaging" / "assets-manifest.json"
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        av = str(data.get("assets_version") or "").strip().lstrip("v")
        if av:
            return av
    except (OSError, json.JSONDecodeError):
        pass
    return fallback_version


def _load_draft(name: str, version: str = "", resolve_fig=None,
                id_prefix: str = "guide", assets_version: str = "") -> tuple[str, list[dict]]:
    """读取 docs/drafts 下的指南并渲染成 HTML；返回 (HTML, 标题列表)。"""
    draft = ROOT / "docs" / "drafts" / name
    if not draft.exists():
        raise SystemExit(f"指南缺失：docs/drafts/{name}")
    text = draft.read_text(encoding="utf-8")
    if not version:
        raise SystemExit("无法解析当前发布版本号（指南里的 {{VERSION}} 没法替换）")
    av = assets_version or _resolve_assets_version(version)
    rendered = text.replace("{{ASSETS_VERSION}}", av).replace("{{VERSION}}", version)
    headings: list[dict] = []
    html = md_to_html(
        rendered,
        resolve_fig=resolve_fig,
        heading_sink=headings,
        id_prefix=id_prefix,
    )
    # 宽表外层加滚动容器，避免移动端截断
    html = html.replace('<table class="md-table">', '<div class="table-wrap"><table class="md-table">')
    html = html.replace("</table>", "</table></div>")
    return html, headings


def _self_check(html: str, out_dir: Path) -> None:
    """生成后自检：站点上不许再出现乱码、占位符或断图，有就整站构建失败。"""
    problems: list[str] = []
    if any(ord(ch) < 32 and ch not in "\n\r\t" for ch in html):
        problems.append("HTML 含控制字符（行内渲染被破坏）")
    for bad in ("«", "»", "（草稿）", "<!--", "{{", "<org>/<repo>"):
        if bad in html:
            problems.append(f"HTML 含未处理的占位/草稿标记：{bad}")
    for src in sorted(set(re.findall(r'<img src="([^"]+)"', html))):
        if src.startswith("data:"):
            continue
        if not (out_dir / src).exists():
            problems.append(f"图片文件缺失：{src}")
    if problems:
        raise SystemExit("站点自检失败：\n  - " + "\n  - ".join(problems))


def _toc_html(headings: list[dict], prefix: str) -> str:
    """侧边栏目录：跳过指南标题（level 1），step 标题列为一层，FAQ 问题列为子项。"""
    items = ['<div class="toc-title">本页目录</div>']
    for heading in headings:
        if heading["level"] == 1:
            continue
        cls = "sub" if heading["level"] == 3 else ""
        text = heading["text"]
        items.append(
            f'<a class="{cls}" href="#{heading["id"]}" data-target="{heading["id"]}">{_esc(text)}</a>'
        )
    items.append(
        '<a class="toc-top" href="#top">↑ 回到顶部</a>'
    )
    return "\n".join(items)


def write_index(out_dir: Path, pages: list[dict], release_url: str,
                docker_shots: dict | None = None, version: str = "") -> None:
    by_file = {p["file"]: p["caption"] for p in pages}

    def fig(name: str, alt: str | None = None) -> str:
        key = next((k for k in by_file if k.endswith(f"/{name}.png")), "")
        if not key:
            return ""  # 没有真实截图就整段不渲染，绝不留占位
        cap = alt or by_file[key]
        return (f'<figure><img src="{key}" alt="{_esc(cap)}" loading="lazy">'
                f"<figcaption>{_esc(cap)}</figcaption></figure>")

    def resolve(name: str, alt: str | None = None) -> str:
        html = fig(name, alt)
        if not html:
            print(f"  警告：指南引用的图 {name} 没有采集到，本处留空", flush=True)
        return html

    release_href = release_url or "https://github.com/ucm-system/ucm-accept/releases"
    assets_ver = _resolve_assets_version(version)
    win_html, win_toc = _load_draft("quickstart-windows-gui.md", version, resolve, "win", assets_ver)
    browser_html, browser_toc = _load_draft("quickstart-docker-browser.md", version, resolve, "browser", assets_ver)
    cli_html, cli_toc = _load_draft("quickstart-docker-cli.md", version, resolve, "cli", assets_ver)

    html = f"""<!DOCTYPE html>
<html lang="zh_CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>UCM 验收工具 v{_esc(version)} · 操作指南（三形态）</title>
<style>
  :root {{ --blue:#0071e3; --ink:#1d1d1f; --muted:#86868b; --line:#e8e8ed; }}
  body {{ margin:0; background:#f5f5f7; color:var(--ink);
         font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
         -webkit-font-smoothing:antialiased; }}
  nav {{ position:sticky; top:0; background:rgba(255,255,255,.88); backdrop-filter:blur(14px);
        border-bottom:1px solid var(--line); z-index:20; }}
  nav .nav-in {{ max-width:1280px; margin:0 auto; padding:12px 18px; display:flex; gap:18px;
                 font-size:13px; font-weight:600; align-items:center; flex-wrap:wrap }}
  nav a {{ color:var(--ink); text-decoration:none; opacity:.85 }}
  nav a:hover {{ color:var(--blue); opacity:1 }}
  .nav-search {{ margin-left:auto; display:flex; align-items:center; gap:8px }}
  .nav-search input {{ border:1px solid #d2d2d7; border-radius:999px; padding:6px 14px; font-size:12.5px;
                       width:220px; outline:none; background:#fff; color:var(--ink) }}
  .nav-search input:focus {{ border-color:var(--blue); box-shadow:0 0 0 3px rgba(0,113,227,.16) }}
  .nav-search .search-cnt {{ font-size:11.5px; color:var(--muted); min-width:52px }}
  header {{ max-width:1280px; margin:0 auto; padding:52px 18px 8px; }}
  header .eyebrow {{ font-size:12px; letter-spacing:.18em; color:var(--muted); font-weight:600;
                     text-transform:uppercase; display:flex; align-items:center; gap:10px; flex-wrap:wrap }}
  .ver-badge {{ background:#e8f0fe; color:#0052b4; padding:2px 10px; border-radius:999px;
                font-size:11.5px; letter-spacing:0; text-transform:none }}
  header h1 {{ margin:10px 0 6px; font-size:42px; font-weight:700; letter-spacing:-.02em; }}
  header p {{ margin:0; color:var(--muted); font-size:15.5px; line-height:1.7; max-width:780px }}
  .cta-row {{ display:flex; gap:12px; flex-wrap:wrap; margin-top:18px; align-items:center }}
  header .cta {{ display:inline-block; background:var(--blue); color:#fff;
                 padding:11px 24px; border-radius:999px; text-decoration:none; font-size:14.5px; font-weight:600 }}
  header .cta.secondary {{ background:#fff; color:var(--blue); border:1px solid #d2d2d7 }}
  header .cta.secondary:hover {{ background:#f5f5f7 }}
  main {{ max-width:1280px; margin:12px auto 0; padding:0 18px 40px }}
  .layout {{ display:grid; grid-template-columns:240px minmax(0,1fr); gap:28px; align-items:start }}
  .content {{ min-width:0 }}
  aside.toc {{ position:sticky; top:66px; max-height:calc(100vh - 86px); overflow:auto;
               background:#fff; border:1px solid var(--line); border-radius:16px;
               padding:14px 10px 10px; box-shadow:0 4px 14px rgba(0,0,0,.04); font-size:13px }}
  aside.toc[hidden] {{ display:none }}
  .toc-title {{ font-size:11.5px; letter-spacing:.1em; color:var(--muted); font-weight:700;
                padding:2px 10px 8px; }}
  aside.toc a {{ display:block; padding:6px 10px; border-radius:8px; color:#424245;
                 text-decoration:none; line-height:1.45; margin:1px 0 }}
  aside.toc a:hover {{ background:#f5f5f7; color:var(--blue) }}
  aside.toc a.active {{ background:rgba(0,113,227,.1); color:var(--blue); font-weight:650 }}
  aside.toc a.sub {{ padding-left:24px; font-size:12px; color:var(--muted) }}
  aside.toc a.toc-top {{ margin-top:8px; border-top:1px solid var(--line); padding-top:9px;
                         color:var(--muted); font-size:12px }}
  .guide h1, .guide h2, .guide h3 {{ scroll-margin-top:80px }}
  .guide h2 {{ margin:48px 0 12px; font-size:24px; letter-spacing:-.01em }}
  .guide h2.doc-title {{ margin-top:10px; font-size:30px }}
  .guide h3 {{ margin:28px 0 8px; font-size:17px }}
  .guide h4 {{ margin:20px 0 6px; font-size:15px }}
  .guide p {{ margin:0 0 12px; color:#424245; font-size:15px; line-height:1.75 }}
  .guide ul, .guide ol {{ margin:0 0 14px; padding-left:22px }}
  .guide li {{ color:#424245; font-size:14.5px; line-height:1.75; margin:5px 0 }}
  .guide a {{ color:var(--blue) }}
  .guide code {{ background:rgba(0,113,227,.08); color:#003a8c; border-radius:6px; padding:2px 7px;
                 font-family:"SF Mono",ui-monospace,Consolas,monospace; font-size:12.5px }}
  .guide aside {{ background:#fff; border:1px solid var(--line); border-left:3px solid var(--blue);
                  border-radius:12px; padding:12px 16px; font-size:13.5px; color:#424245;
                  line-height:1.7; margin:14px 0 }}
  .guide hr {{ border:0; border-top:1px solid var(--line); margin:34px 0 }}
  .table-wrap {{ width:100%; overflow-x:auto; margin:14px 0 18px; border-radius:12px }}
  .md-table {{ width:100%; border-collapse:collapse; margin:0; background:#fff;
               border:1px solid var(--line); border-radius:12px; overflow:hidden; font-size:13.5px }}
  .md-table th, .md-table td {{ text-align:left; padding:9px 14px; border-bottom:1px solid var(--line);
                                vertical-align:top; line-height:1.6 }}
  .md-table th {{ background:#f5f5f7; font-weight:600; font-size:12.5px; color:#424245 }}
  .md-table tr:last-child td {{ border-bottom:0 }}
  figure {{ margin:18px 0 0; background:#fff; border-radius:20px; overflow:hidden;
            box-shadow:0 4px 12px rgba(0,0,0,.05) }}
  figure img {{ width:100%; display:block; cursor:zoom-in }}
  figcaption {{ padding:11px 18px; font-size:12.5px; color:var(--muted); border-top:1px solid var(--line) }}
  .modes {{ display:flex; flex-wrap:wrap; background:#e8e8ed; border-radius:12px; padding:3px;
            width:fit-content; margin:26px 0 2px; grid-column:1 / -1 }}
  .mode-btn {{ border:0; background:transparent; padding:9px 22px; border-radius:10px;
              font-size:13.5px; font-weight:600; color:var(--muted); cursor:pointer }}
  .mode-btn.active {{ background:#fff; color:var(--ink); box-shadow:0 1px 4px rgba(0,0,0,.12) }}
  .cmd-wrap {{ position:relative; margin:12px 0 16px }}
  pre.cmdcard {{ background:#1d1d1f; color:#e6edf3; border-radius:12px; padding:14px 68px 14px 18px;
                 font-family:"SF Mono",ui-monospace,Consolas,monospace; font-size:12.5px;
                 line-height:1.6; overflow-x:auto; margin:0 }}
  .copy-btn {{ position:absolute; top:9px; right:10px; background:rgba(255,255,255,.14); color:#e6edf3;
               border:1px solid rgba(255,255,255,.22); border-radius:8px; padding:4px 10px;
               font-size:11.5px; cursor:pointer; font-family:inherit }}
  .copy-btn:hover {{ background:rgba(255,255,255,.24) }}
  .copy-btn.ok {{ background:#1d7a3d; border-color:#1d7a3d; color:#fff }}
  .search-hit {{ background:#fff3b0; border-radius:4px; outline:2px solid #f59e0b }}
  .lightbox {{ position:fixed; inset:0; background:rgba(0,0,0,.82); z-index:200; display:none;
               align-items:center; justify-content:center; padding:24px; cursor:zoom-out }}
  .lightbox.open {{ display:flex }}
  .lightbox img {{ max-width:95vw; max-height:92vh; border-radius:12px; box-shadow:0 16px 48px rgba(0,0,0,.5); background:#fff }}
  .termwrap {{ background:#0d1117; padding:10px 14px }}
  pre.term {{ margin:0; background:#0d1117; color:#c9d1d9; font-family:"SF Mono",ui-monospace,Consolas,monospace;
              font-size:12px; line-height:1.5; white-space:pre-wrap }}
  pre.term .dim {{ color:#8b949e }}
  pre.term .cmd {{ color:#79c0ff }}
  @media (max-width: 920px) {{
    .layout {{ grid-template-columns:1fr; gap:14px }}
    aside.toc {{ position:static; max-height:260px }}
    .modes {{ margin-top:18px }}
    .nav-search {{ margin-left:0; width:100% }}
    .nav-search input {{ flex:1; width:auto }}
    header {{ padding-top:32px }}
    header h1 {{ font-size:30px }}
  }}
  @media print {{
    nav, .modes, aside.toc, .copy-btn, .cta-row, .lightbox {{ display:none !important }}
    body {{ background:#fff; font-size:12px }}
    .layout {{ display:block }}
    pre.cmdcard {{ background:#f5f5f7; color:#1d1d1f; border:1px solid #d2d2d7; white-space:pre-wrap }}
    figure {{ break-inside:avoid; box-shadow:none; border:1px solid #e8e8ed }}
  }}
  footer {{ text-align:center; color:var(--muted); font-size:12px; padding:26px 16px 40px }}
</style>
</head>
<body>
<nav><div class="nav-in">
  <a href="#top">UCM 验收工具</a><a href="#steps">操作步骤</a>
  <a href="{release_href}">Releases</a><a href="https://github.com/ucm-system/ucm-accept">GitHub</a>
  <div class="nav-search">
    <input type="search" id="guide-search" placeholder="搜索步骤、命令或 FAQ…">
    <span class="search-cnt" id="search-cnt"></span>
  </div>
</div></nav>
<header id="top">
  <div class="eyebrow">
    <span>UCM Inference Acceleration · Acceptance Guide</span>
    <span class="ver-badge">工具 v{_esc(version)} · 资产包 v{_esc(assets_ver)}</span>
  </div>
  <h1>照着做，把推理加速验收跑完</h1>
  <p>三种现场形态各有一份完整指南：服务器容器部署 + 浏览器访问（推荐，首屏）、Windows 双击即用、服务器 Docker 纯命令行。
     每一步都配了真实界面截图和一键复制的命令；卡住了可直接顶部搜索或翻 FAQ。</p>
  <div class="cta-row">
    <a class="cta" href="{release_href}">前往 Releases 下载</a>
    <a class="cta secondary" href="ucm-accept-guide-offline.html" download="ucm-accept-guide-v{_esc(version)}-offline.html">下载离线单文件指南（无外网机房用）</a>
  </div>
</header>
<main id="steps">
<div class="layout">
  <div class="modes">
    <button class="mode-btn active" data-mode="browser">服务器容器部署 + 浏览器访问（推荐）</button>
    <button class="mode-btn" data-mode="win">Windows 纯界面</button>
    <button class="mode-btn" data-mode="cli">服务器 Docker 纯 CLI</button>
  </div>
  <aside class="toc" data-mode="browser">{_toc_html(browser_toc, "browser")}</aside>
  <aside class="toc" data-mode="win" hidden>{_toc_html(win_toc, "win")}</aside>
  <aside class="toc" data-mode="cli" hidden>{_toc_html(cli_toc, "cli")}</aside>
  <div class="content">
    <section id="mode-browser" class="guide">{browser_html}</section>
    <section id="mode-win" class="guide" hidden>{win_html}</section>
    <section id="mode-cli" class="guide" hidden>{cli_html}</section>
  </div>
</div>
<div class="lightbox" id="lightbox"><img id="lightbox-img" alt=""></div>
<script>
(function(){{
  var currentMode = "browser";
  function tocLinks(mode) {{
    return Array.prototype.slice.call(
      document.querySelectorAll('aside.toc[data-mode="' + mode + '"] a[data-target]')
    );
  }}
  function updateToc() {{
    var links = tocLinks(currentMode);
    if (!links.length) return;
    var active = links[0];
    for (var i = 0; i < links.length; i++) {{
      var el = document.getElementById(links[i].dataset.target);
      if (el && el.getBoundingClientRect().top <= 110) active = links[i];
    }}
    links.forEach(function(a){{ a.classList.toggle("active", a === active); }});
  }}
  function setMode(mode, updateUrl) {{
    if (["browser", "win", "cli"].indexOf(mode) === -1) mode = "browser";
    currentMode = mode;
    document.querySelectorAll(".mode-btn").forEach(function(b){{
      b.classList.toggle("active", b.dataset.mode === mode);
    }});
    document.querySelectorAll("[id^=mode-]").forEach(function(s){{
      s.hidden = s.id !== "mode-" + mode;
    }});
    document.querySelectorAll("aside.toc").forEach(function(a){{
      a.hidden = a.dataset.mode !== mode;
    }});
    if (updateUrl && window.history && window.history.replaceState) {{
      var u = new URL(window.location.href);
      u.searchParams.set("mode", mode);
      window.history.replaceState(null, "", u.pathname + u.search + u.hash);
    }}
    updateToc();
  }}
  function resolveInitialMode() {{
    var hash = (window.location.hash || "").replace(/^#/, "");
    if (hash.indexOf("win-") === 0) return "win";
    if (hash.indexOf("cli-") === 0) return "cli";
    if (hash.indexOf("browser-") === 0) return "browser";
    var qm = new URLSearchParams(window.location.search).get("mode");
    return qm || "browser";
  }}
  document.querySelectorAll(".mode-btn").forEach(function(btn){{
    btn.addEventListener("click", function(){{
      setMode(btn.dataset.mode, true);
      window.scrollTo({{top: document.getElementById("steps").offsetTop - 60, behavior: "smooth"}});
    }});
  }});
  // 为每段命令卡注入一键复制按钮
  document.querySelectorAll("pre.cmdcard").forEach(function(pre){{
    var wrap = document.createElement("div");
    wrap.className = "cmd-wrap";
    pre.parentNode.insertBefore(wrap, pre);
    wrap.appendChild(pre);
    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = "copy-btn";
    btn.textContent = "复制";
    btn.addEventListener("click", function(){{
      var text = pre.textContent || "";
      function done() {{
        btn.textContent = "已复制";
        btn.classList.add("ok");
        setTimeout(function(){{ btn.textContent = "复制"; btn.classList.remove("ok"); }}, 1500);
      }}
      if (navigator.clipboard && navigator.clipboard.writeText) {{
        navigator.clipboard.writeText(text).then(done).catch(function(){{
          var ta = document.createElement("textarea"); ta.value = text;
          document.body.appendChild(ta); ta.select(); document.execCommand("copy"); ta.remove(); done();
        }});
      }} else {{
        var ta = document.createElement("textarea"); ta.value = text;
        document.body.appendChild(ta); ta.select(); document.execCommand("copy"); ta.remove(); done();
      }}
    }});
    wrap.appendChild(btn);
  }});
  // 图片点击放大（Lightbox）
  var lb = document.getElementById("lightbox");
  var lbImg = document.getElementById("lightbox-img");
  document.querySelectorAll("figure img").forEach(function(img){{
    img.addEventListener("click", function(){{
      lbImg.src = img.src; lbImg.alt = img.alt || ""; lb.classList.add("open");
    }});
  }});
  if (lb) lb.addEventListener("click", function(){{ lb.classList.remove("open"); }});
  document.addEventListener("keydown", function(e){{
    if (e.key === "Escape" && lb) lb.classList.remove("open");
  }});
  // 站内搜索（高亮并滚动到当前指南第一个匹配块）
  var searchEl = document.getElementById("guide-search");
  var cntEl = document.getElementById("search-cnt");
  if (searchEl) {{
    searchEl.addEventListener("input", function(){{
      var kw = (searchEl.value || "").trim().toLowerCase();
      document.querySelectorAll(".search-hit").forEach(function(el){{ el.classList.remove("search-hit"); }});
      if (!kw) {{ if (cntEl) cntEl.textContent = ""; return; }}
      var sec = document.getElementById("mode-" + currentMode);
      if (!sec) return;
      var hits = [];
      sec.querySelectorAll("h2, h3, p, li, pre.cmdcard, aside").forEach(function(el){{
        if ((el.textContent || "").toLowerCase().indexOf(kw) !== -1) {{
          el.classList.add("search-hit");
          hits.push(el);
        }}
      }});
      if (cntEl) cntEl.textContent = hits.length ? hits.length + " 处匹配" : "无匹配";
      if (hits.length) hits[0].scrollIntoView({{behavior: "smooth", block: "center"}});
    }});
  }}
  var ticking = false;
  window.addEventListener("scroll", function(){{
    if (ticking) return;
    ticking = true;
    window.requestAnimationFrame(function(){{ updateToc(); ticking = false; }});
  }}, {{passive: true}});
  setMode(resolveInitialMode(), false);
  if (window.location.hash) {{
    var target = document.getElementById(window.location.hash.slice(1));
    if (target) setTimeout(function(){{ target.scrollIntoView({{behavior: "smooth"}}); }}, 120);
  }}
}})();
</script>
</main>
<footer>ucm-accept v{_esc(version)} · 资产包 v{_esc(assets_ver)} · GitHub Pages 自动发布 · 所有测试由 EvalScope 原生引擎执行</footer>
</body>
</html>
"""
    _self_check(html, out_dir)
    (out_dir / "index.html").write_text(html, encoding="utf-8")
    # 同步生成单文件离线指南（内嵌全部 PNG base64，方便无外网机房直接双击打开）
    import base64

    def _inline_img(m: re.Match) -> str:
        rel = m.group(1)
        fp = out_dir / rel
        if not fp.is_file():
            return m.group(0)
        b64 = base64.b64encode(fp.read_bytes()).decode("ascii")
        return f'<img src="data:image/png;base64,{b64}"'

    offline_html = re.sub(r'<img src="([^"]+\.png)"', _inline_img, html)
    offline_html = offline_html.replace(
        f'href="ucm-accept-guide-offline.html" download="ucm-accept-guide-v{_esc(version)}-offline.html"',
        'href="#steps"',
    )
    (out_dir / "ucm-accept-guide-offline.html").write_text(offline_html, encoding="utf-8")
    print(f"index.html + ucm-accept-guide-offline.html 已生成（{len(pages)} 张截图）", flush=True)


def _resolve_version(release_tag: str, release_url: str) -> str:
    """指南里的 {{VERSION}} 用哪个版本号：显式标签 > Release URL > 仓库版本。"""
    if release_tag:
        return release_tag.lstrip("v")
    m = re.search(r"/releases/tag/v?([0-9][^/]*)$", release_url or "")
    if m:
        return m.group(1)
    try:
        import tomllib

        data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        return str(data["project"]["version"])
    except Exception:  # noqa: BLE001 - 读不到就留空，指南里会退回「以 Release 页为准」
        return ""


def main() -> int:
    parser = argparse.ArgumentParser(description="生成 GitHub Pages 操作指南站点")
    parser.add_argument("--out", default="site", help="站点输出目录")
    parser.add_argument("--release-url", default="", help="Releases 页地址（提供时截取下载页截图）")
    parser.add_argument("--release-tag", default="", help="最新 Release 标签（替换指南里的 {{VERSION}}）")
    parser.add_argument("--reuse-screenshots", default="",
                        help="复用已有截图目录并跳过 GUI 采集（仅用于本地校验渲染）")
    args = parser.parse_args()
    out_dir = Path(args.out).resolve()
    version = _resolve_version(args.release_tag, args.release_url)

    if args.reuse_screenshots:
        src = Path(args.reuse_screenshots).resolve()
        shots = out_dir / "screenshots"
        shots.mkdir(parents=True, exist_ok=True)
        for png in src.glob("*.png"):
            if png.resolve().parent != shots:
                shutil.copy2(png, shots / png.name)
        pages = []
        for png in sorted(shots.glob("*.png")):
            caption = SHOT_CAPTIONS.get(png.stem) or DOCKER_CAPTIONS.get(png.stem) or png.stem
            pages.append({"file": f"screenshots/{png.name}", "caption": caption})
        write_index(out_dir, pages, args.release_url, None, version)
        print(f"站点已生成（复用截图）：{out_dir}")
        return 0

    print("准备演示资产包…", flush=True)
    with tempfile.TemporaryDirectory(prefix="ucm-pages-work-") as tmp_work:
        work_dir = Path(tmp_work)
        pack, tar_path = prepare_guide_pack(work_dir)
        os.environ["UCM_GUIDE_PACK"] = str(pack)

        gui_env = {k: v for k, v in os.environ.items() if k != "UCM_ASSETS_DIR"}
        gui = subprocess.Popen(
            [sys.executable, "-m", "ucm_accept", "--gui", "--mock", "--no-browser",
             "--port", str(PORT), "--outputs", str(work_dir / "outputs")],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=str(ROOT),
            env=gui_env,
        )
        try:
            if not wait_ready():
                print(f"GUI 未在 {BASE_URL} 就绪", file=sys.stderr)
                return 1
            try:
                pages = capture(out_dir, tar_path, args.release_url, outputs_dir=work_dir / "outputs")
                docker_shots = capture_docker_shots(pack, version)
                capture_terminal_shots(out_dir, docker_shots, pages)
            finally:
                subprocess.run(["taskkill", "/F", "/PID", str(gui.pid)] if sys.platform == "win32"
                               else ["kill", str(gui.pid)], capture_output=True)
        finally:
            if gui.poll() is None:
                gui.terminate()
    write_index(out_dir, pages, args.release_url, None, version)
    print(f"站点已生成：{out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


