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
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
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
    "running": "执行验收 — 运行中：进度与日志实时滚动（mock 演示模式）",
    "report-history": "历史任务 — 报告区顶部可切换查看任意历史 run，导出跟随所选任务",
    "result": "验收结论 — 结论、各项状态与耗时一览",
    "report": "完整报告 — 自包含 HTML，可导出 PDF，离线归档分发",
    "bundle": "打包下载 — 报告 + EvalScope 原始产物一个 zip 带走",
    "doctor": "现场自检 — --doctor 逐项检查引擎、资产包与连通性",
    "cli-menu": "不进浏览器也行 — 双击 exe 直接在验收菜单里完成全部操作",
    "compare-select": "结果对比 — 勾选两次验收（GUI 与 CLI 的结果同目录互通）",
    "compare-report": "对比报告 — 多次验收并排：指标、曲线与逐项结论",
}

DOCKER_CAPTIONS = {
    "docker-cli": "容器内验收菜单（交互式 CLI）",
    "docker-import": "菜单 [P] 导入资产包并校验",
    "docker-run": "执行所选范围后的验收结论",
    "docker-report": "菜单 [R] 查看最近报告",
}


def _ansi_to_html(text: str) -> str:
    """ANSI 着色输出 → 终端风格 HTML 片段。"""
    text = text.replace("\r", "")
    text = re.sub(r"\x1b\[K|\x1b\[\?2004[hl]", "", text)

    def esc(seg: str) -> str:
        return seg.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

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


def capture_cli_menu_html() -> str:
    """pty 跑一次交互菜单（立即 Q 退出），ANSI 输出转终端风格 HTML。"""
    out_dir = tempfile.mkdtemp(prefix="ucm-cli-")
    inner = (f'cd "{ROOT}" && CUDA_VISIBLE_DEVICES="" UCM_ASSETS_DIR= '
             f'"{sys.executable}" -m ucm_accept --mock --outputs "{out_dir}"')
    return _ansi_to_html(_pty_capture(inner, 120, feed='printf "Q\\n"'))


def capture_doctor_html() -> str:
    """真实跑一次 --doctor（mock 引擎），ANSI 输出转终端风格 HTML。"""
    inner = (f'cd "{ROOT}" && CUDA_VISIBLE_DEVICES="" UCM_ASSETS_DIR= '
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
             f'--mock --fast --outputs /data/outputs --config /dev/null')
    cmd = f"script -qec {shlex.quote(inner)} /dev/null"
    if feed:
        cmd = f"({feed}) | {cmd}"
    res = subprocess.run(["bash", "-lc", cmd], capture_output=True, timeout=timeout,
                         stdin=subprocess.DEVNULL)
    out = (res.stdout or b"").decode("utf-8", "replace") + \
        (res.stderr or b"").decode("utf-8", "replace")
    out = out.replace("\r", "")
    out = re.sub(r"\x1b\[K|\x1b\[\?2004[hl]|\x1b\[\d*[A-Za-z]", "", out)
    return out


def capture_docker_shots(pack: Path, version: str = "") -> dict[str, str]:
    """真实拉取官方镜像并采集容器内 CLI 交互；不可用时回退仓库内置片段。"""
    def term_html(cmd: str, output: str) -> str:
        out = re.sub(r"\x1b\[K|\x1b\[\?2004[hl]|\x1b\[\d*[A-Za-z]", "", output)
        out = _strip_tails(out.replace("\r", ""))
        out = out.replace("&", "&amp;").replace("<", "&lt;")
        return (
            '<pre class="term"><span class="dim">$ </span>'
            f'<span class="cmd">{cmd}</span>\n{out}</pre>'
        )

    def run(cmd: list[str], timeout: int) -> str:
        res = subprocess.run(cmd, capture_output=True, timeout=timeout)
        return ((res.stdout or b"") + (res.stderr or b"")).decode("utf-8", "replace")

    shots: dict[str, str] = {}
    engine = shutil.which("podman") or shutil.which("docker")
    static_dir = ROOT / "scripts" / "term-shots"

    def load_static() -> dict[str, str]:
        """无容器引擎/拉取失败时的回退：仓库内置的真实采集片段。"""
        return {f.stem: f.read_text(encoding="utf-8")
                for f in sorted(static_dir.glob("*.html"))}

    if not engine:
        print("  无容器引擎，Docker 终端图使用仓库内置片段", flush=True)
        return load_static()

    image = f"ghcr.io/ucm-system/ucm-accept:{version or 'latest'}"
    print(f"  {engine} pull {image}（首次约几百 MB）…", flush=True)
    pull_out = run([engine, "pull", image], 900).lower()
    if "error" in pull_out or "denied" in pull_out or "not found" in pull_out:
        print("  镜像拉取失败，Docker 终端图使用仓库内置片段", flush=True)
        return load_static()

    mount = f"{pack}:/opt/ucm-accept/assets"
    out_dir = Path(tempfile.mkdtemp(prefix="ucm-docker-run-"))
    os.chmod(out_dir, 0o777)  # 容器内以 uid 999 运行
    outs = f"{out_dir}:/data/outputs"

    # ① 容器内菜单首屏（isatty：外层 pty）
    menu_out = _pty_run(engine, image, [mount, outs], 'sleep 3; printf "Q\n"', 120)
    shots["docker-cli"] = term_html(
        f"docker run --rm -it -v /data/ucm/assets:/opt/ucm-accept/assets \\\n  {image}",
        _strip_tails(_clip(menu_out, "=" * 20, "请选择:")))

    # ② P → [1] 导入资产包（容器内路径）；按键没对上就重试，别把「无效选择」截进图里
    import_feed = ('sleep 4; printf "P\n"; sleep 3; printf "1\n"; sleep 3; '
                   'printf "/opt/ucm-accept/assets\n"; sleep 8; printf "\n"; sleep 2; '
                   'printf "B\n"; sleep 2; printf "Q\n"')
    for attempt in range(3):
        p_out = _pty_run(engine, image, [mount, outs], import_feed, 300)
        if "资源包路径" in p_out and "无效选择，请输入 1-3" not in p_out:
            break
        print(f"  导入截图第 {attempt + 1} 次没对上按键，重试", flush=True)
    shots["docker-import"] = term_html(
        "菜单 [P] → [1] 导入资源包（容器内挂载点 /opt/ucm-accept/assets）",
        _strip_tails(_trim_main_menu(_clip(p_out, "── 资产包 ──"))))

    # ③ 真实跑一次（非交互），拿验收结论
    a_out = _clip(run([engine, "run", "--rm", "-v", mount, "-v", outs, image,
                       "--mock", "--fast", "--all", "--outputs", "/data/outputs"], 1800),
                  "验收结论：")
    shots["docker-run"] = term_html(
        f"docker run --rm … {image} --mock --fast --all",
        _strip_tails(a_out))

    # ④ 菜单 [R] 读同一份输出目录里的报告
    r_out = _pty_run(engine, image, [mount, outs],
                     'sleep 4; printf "R\n"; sleep 3; printf "Q\n"', 300)
    shots["docker-report"] = term_html(
        "菜单 [R] 查看最近报告",
        _strip_tails(_trim_main_menu(_clip(r_out, "验收结论："))))

    return shots


def prepare_guide_pack(out_dir: Path) -> tuple[Path, Path]:
    """生成演示用真实资产包（含 manifest）及其 tar.gz，返回 (pack_root, tar_path)。"""
    pack = out_dir / "guide-pack"
    pack.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [sys.executable, "scripts/prepare_assets.py", "--assets-dir", str(pack),
         "--init", "--seed-bundled"],
        cwd=str(ROOT), check=True, capture_output=True,
    )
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


def capture(out_dir: Path, tar_path: Path, release_url: str) -> list[dict]:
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
        try:
            browser = p.chromium.launch(args=["--no-sandbox"])
        except Exception:
            # 本机未安装 Playwright 自带 Chromium 时回退系统 Chrome / Edge（CI 仍走自带）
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
            browser = p.chromium.launch(executable_path=executable, args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": 1440, "height": 1080}, device_scale_factor=1.5)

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
        page.click("text=检测连通")
        try:
            page.wait_for_selector("#probe_result .probe-ok", timeout=15000)
        except Exception as exc:  # noqa: BLE001
            print(f"  连通截图跳过：{exc}", flush=True)
        page.locator("#probe_result").scroll_into_view_if_needed()
        page.wait_for_timeout(600)
        shot("probe")

        # 4. 齿轮 → 离线资产包（初始状态）
        page.click("button.gear")
        page.wait_for_timeout(1200)
        page.locator("#assets-status").scroll_into_view_if_needed()
        page.wait_for_timeout(600)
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

        # 7. 执行验收：运行态（先截进度面板，再截整页）
        page.click("text=执行勾选的验收测试")
        page.wait_for_timeout(1200)
        try:
            page.locator("#progress-card").scroll_into_view_if_needed()
            page.wait_for_timeout(400)
            page.locator("#progress-card").screenshot(path=str(shots_dir / "progress.png"))
            pages.append({"file": "screenshots/progress.png", "caption": SHOT_CAPTIONS["progress"]})
            print("  截图 progress", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"  progress 截图跳过：{exc}", flush=True)
        page.wait_for_timeout(900)
        shot("running")

        # 8. 结论卡（等待 verdict 出现结论文本）
        for _ in range(300):
            verdict = page.locator(".verdict").inner_text()
            if ("通过" in verdict or "未完成" in verdict) and "执行" not in verdict[:6]:
                break
            page.wait_for_timeout(1000)
        page.wait_for_timeout(1500)
        page.locator(".verdict").scroll_into_view_if_needed()
        shot("result")

        # 9. 报告 HTML
        page.wait_for_timeout(800)
        shot("report", full=True)

        # 10. 打包下载入口（报告 + EvalScope 产物）
        page.locator("text=打包下载").scroll_into_view_if_needed()
        page.wait_for_timeout(500)
        shot("bundle")

        # 11/12. 终端：现场自检与验收菜单（真实命令输出）
        term_shot("doctor", "ucm-accept --doctor", capture_doctor_html())
        term_shot("cli-menu", "ucm-accept.exe — 验收菜单", capture_cli_menu_html())

        # 13. 结果对比：CLI 跑第二次（共享输出目录）→ 对比面板选两个结果 → 生成
        subprocess.run(
            [sys.executable, "-m", "ucm_accept", "--mock", "--all",
             "--outputs", str(out_dir / "outputs")],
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


def md_to_html(md_text: str, resolve_fig=None) -> str:
    """极简 Markdown → HTML（站点文档用）：标题/代码块/表格/列表/图片/分隔线。

    - `<!--FIG:name-->` 交给 resolve_fig 换成真实截图；解析不到就整段丢弃，
      绝不留下「截图：…」这类占位文字。
    - 其他 HTML 注释一律丢弃。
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
            text = _md_inline(stripped.lstrip("#").strip())
            tag = {1: "h2", 2: "h2", 3: "h3"}.get(level, "h4")
            out.append(f"<{tag}>{text}</{tag}>")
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


def _load_draft(name: str, version: str = "", resolve_fig=None) -> str:
    """读取 docs/drafts 下的指南并渲染成 HTML；{{VERSION}} 换成当前发布版本。"""
    draft = ROOT / "docs" / "drafts" / name
    if not draft.exists():
        raise SystemExit(f"指南缺失：docs/drafts/{name}")
    text = draft.read_text(encoding="utf-8")
    if not version:
        raise SystemExit("无法解析当前发布版本号（指南里的 {{VERSION}} 没法替换）")
    return md_to_html(text.replace("{{VERSION}}", version), resolve_fig=resolve_fig)


def _self_check(html: str, out_dir: Path) -> None:
    """生成后自检：站点上不许再出现乱码、占位符或断图，有就整站构建失败。"""
    problems: list[str] = []
    if any(ord(ch) < 32 and ch not in "\n\r\t" for ch in html):
        problems.append("HTML 含控制字符（行内渲染被破坏）")
    for bad in ("«", "»", "（草稿）", "<!--", "{{"):
        if bad in html:
            problems.append(f"HTML 含未处理的占位/草稿标记：{bad}")
    for src in sorted(set(re.findall(r'<img src="([^"]+)"', html))):
        if not (out_dir / src).exists():
            problems.append(f"图片文件缺失：{src}")
    if problems:
        raise SystemExit("站点自检失败：\n  - " + "\n  - ".join(problems))


def write_index(out_dir: Path, pages: list[dict], release_url: str,
                docker_shots: dict[str, str] | None = None, version: str = "") -> None:
    by_file = {p["file"]: p["caption"] for p in pages}
    docker_shots = docker_shots or {}

    def fig(name: str, alt: str | None = None) -> str:
        key = next((k for k in by_file if k.endswith(f"/{name}.png")), "")
        if not key:
            return ""  # 没有真实截图就整段不渲染，绝不留占位
        cap = alt or by_file[key]
        return (f'<figure><img src="{key}" alt="{_esc(cap)}" loading="lazy">'
                f"<figcaption>{_esc(cap)}</figcaption></figure>")

    def term_fig(name: str, alt: str | None = None) -> str:
        if name not in docker_shots:
            return ""
        cap = alt or DOCKER_CAPTIONS.get(name, name)
        return (f'<figure><div class="termwrap">{docker_shots[name]}</div>'
                f"<figcaption>{_esc(cap)}</figcaption></figure>")

    def resolve(name: str, alt: str | None = None) -> str:
        html = term_fig(name, alt) if name.startswith("docker") else fig(name, alt)
        if not html:
            print(f"  警告：指南引用的图 {name} 没有采集到，本处留空", flush=True)
        return html

    release_href = release_url or "https://github.com/ucm-system/ucm-accept/releases"
    win = _load_draft("quickstart-windows-gui.md", version, resolve)
    browser = _load_draft("quickstart-docker-browser.md", version, resolve)
    cli = _load_draft("quickstart-docker-cli.md", version, resolve)

    html = f"""<!DOCTYPE html>
<html lang="zh_CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>UCM 验收工具 · 操作指南（三形态）</title>
<style>
  :root {{ --blue:#0071e3; --ink:#1d1d1f; --muted:#86868b; --line:#e8e8ed; }}
  body {{ margin:0; background:#f5f5f7; color:var(--ink);
         font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
         -webkit-font-smoothing:antialiased; }}
  nav {{ position:sticky; top:0; background:rgba(255,255,255,.85); backdrop-filter:blur(14px);
        border-bottom:1px solid var(--line); z-index:10; }}
  nav div {{ max-width:1080px; margin:0 auto; padding:14px 16px; display:flex; gap:22px;
             font-size:13px; font-weight:600; }}
  nav a {{ color:var(--ink); text-decoration:none; opacity:.85 }}
  nav a:hover {{ color:var(--blue); opacity:1 }}
  header {{ max-width:1080px; margin:0 auto; padding:64px 16px 8px; }}
  header .eyebrow {{ font-size:12px; letter-spacing:.18em; color:var(--muted); font-weight:600;
                     text-transform:uppercase; }}
  header h1 {{ margin:10px 0 6px; font-size:44px; font-weight:700; letter-spacing:-.02em; }}
  header p {{ margin:0; color:var(--muted); font-size:16px; line-height:1.7; max-width:760px }}
  header .cta {{ display:inline-block; margin-top:18px; background:var(--blue); color:#fff;
                 padding:12px 26px; border-radius:999px; text-decoration:none; font-size:15px }}
  main {{ max-width:1080px; margin:12px auto 0; padding:0 16px 40px }}
  .guide h2 {{ margin:48px 0 12px; font-size:24px; letter-spacing:-.01em }}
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
  .md-table {{ width:100%; border-collapse:collapse; margin:14px 0 18px; background:#fff;
               border:1px solid var(--line); border-radius:12px; overflow:hidden; font-size:13.5px }}
  .md-table th, .md-table td {{ text-align:left; padding:9px 14px; border-bottom:1px solid var(--line);
                                vertical-align:top; line-height:1.6 }}
  .md-table th {{ background:#f5f5f7; font-weight:600; font-size:12.5px; color:#424245 }}
  .md-table tr:last-child td {{ border-bottom:0 }}
  figure {{ margin:18px 0 0; background:#fff; border-radius:20px; overflow:hidden;
            box-shadow:0 4px 12px rgba(0,0,0,.05) }}
  figure img {{ width:100%; display:block }}
  figcaption {{ padding:11px 18px; font-size:12.5px; color:var(--muted); border-top:1px solid var(--line) }}
  .modes {{ display:flex; background:#e8e8ed; border-radius:12px; padding:3px;
            width:fit-content; margin:36px auto 8px }}
  .mode-btn {{ border:0; background:transparent; padding:9px 22px; border-radius:10px;
              font-size:13.5px; font-weight:600; color:var(--muted); cursor:pointer }}
  .mode-btn.active {{ background:#fff; color:var(--ink); box-shadow:0 1px 4px rgba(0,0,0,.12) }}
  pre.cmdcard {{ background:#1d1d1f; color:#e6edf3; border-radius:12px; padding:14px 18px;
                 font-family:"SF Mono",ui-monospace,Consolas,monospace; font-size:12.5px;
                 line-height:1.6; overflow-x:auto; margin:12px 0 16px }}
  .termwrap {{ background:#0d1117; padding:10px 14px }}
  pre.term {{ margin:0; background:#0d1117; color:#c9d1d9; font-family:"SF Mono",ui-monospace,Consolas,monospace;
              font-size:12px; line-height:1.5; white-space:pre-wrap }}
  pre.term .dim {{ color:#8b949e }}
  pre.term .cmd {{ color:#79c0ff }}
  footer {{ text-align:center; color:var(--muted); font-size:12px; padding:26px 16px 40px }}
</style>
</head>
<body>
<nav><div>
  <a href="#top">UCM 验收工具</a><a href="#steps">操作步骤</a>
  <a href="{release_href}">Releases</a><a href="https://github.com/ucm-system/ucm-accept">GitHub</a>
</div></nav>
<header id="top">
  <div class="eyebrow">UCM Inference Acceleration · Acceptance Guide</div>
  <h1>照着做，把推理加速验收跑完</h1>
  <p>三种现场形态各有一份完整指南：服务器容器部署 + 浏览器访问（推荐，首屏）、Windows 双击即用、服务器 Docker 纯命令行。
     每一步都配了真实界面截图和可以直接复制的命令；卡住了先翻 FAQ，那里写的都是现场踩过的坑。</p>
  <a class="cta" href="{release_href}">前往 Releases 下载</a>
</header>
<main id="steps">
<div class="modes">
  <button class="mode-btn active" data-mode="browser">服务器容器部署 + 浏览器访问（推荐）</button>
  <button class="mode-btn" data-mode="win">Windows 纯界面</button>
  <button class="mode-btn" data-mode="cli">服务器 Docker 纯 CLI</button>
</div>
<section id="mode-browser" class="guide">{browser}</section>
<section id="mode-win" class="guide" hidden>{win}</section>
<section id="mode-cli" class="guide" hidden>{cli}</section>
<script>
document.querySelectorAll(".mode-btn").forEach(function(btn){{
  btn.addEventListener("click", function(){{
    document.querySelectorAll(".mode-btn").forEach(function(b){{b.classList.remove("active")}});
    btn.classList.add("active");
    document.querySelectorAll("[id^=mode-]").forEach(function(s){{s.hidden = s.id !== "mode-" + btn.dataset.mode}});
  }});
}});
</script>
</main>
<footer>ucm-accept · GitHub Pages 自动发布 · 所有测试由 EvalScope 原生引擎执行</footer>
</body>
</html>
"""
    _self_check(html, out_dir)
    (out_dir / "index.html").write_text(html, encoding="utf-8")
    print(f"index.html 已生成（{len(pages)} 张截图）", flush=True)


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
        pages = [{"file": f"screenshots/{p.name}", "caption": SHOT_CAPTIONS.get(p.stem, p.stem)}
                 for p in sorted(shots.glob("*.png"))]
        docker_shots = {f.stem: f.read_text(encoding="utf-8")
                        for f in sorted((ROOT / "scripts" / "term-shots").glob("*.html"))}
        write_index(out_dir, pages, args.release_url, docker_shots, version)
        print(f"站点已生成（复用截图）：{out_dir}")
        return 0

    print("准备演示资产包…", flush=True)
    pack, tar_path = prepare_guide_pack(out_dir)
    os.environ["UCM_GUIDE_PACK"] = str(pack)

    gui = subprocess.Popen(
        [sys.executable, "-m", "ucm_accept", "--gui", "--mock", "--no-browser",
         "--port", str(PORT), "--outputs", str(out_dir / "outputs")],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=str(ROOT),
        env={**os.environ, "UCM_ASSETS_DIR": str(pack)},
    )
    try:
        if not wait_ready():
            print(f"GUI 未在 {BASE_URL} 就绪", file=sys.stderr)
            return 1
        try:
            pages = capture(out_dir, tar_path, args.release_url)
            docker_shots = capture_docker_shots(pack, version)
        finally:
            subprocess.run(["taskkill", "/F", "/PID", str(gui.pid)] if sys.platform == "win32"
                           else ["kill", str(gui.pid)], capture_output=True)
    finally:
        if gui.poll() is None:
            gui.terminate()
    write_index(out_dir, pages, args.release_url, docker_shots, version)
    print(f"站点已生成：{out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


