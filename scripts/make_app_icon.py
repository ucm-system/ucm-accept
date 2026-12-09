#!/usr/bin/env python3
"""生成应用图标 app.ico / app.png：复刻网页标签页 favicon 的设计（蓝底圆角方块 +
白色仪表弧线 + 指针短线），供 Windows exe（PyInstaller icon=）、Linux desktop 与
浏览器 favicon 共用同一视觉。用法：python scripts/make_app_icon.py"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

BG = (0, 113, 227, 255)  # #0071e3
FG = (255, 255, 255, 255)
SIZE = 1024  # 超采样后多尺寸降采样
RADIUS = SIZE // 4  # rx=14/64

out_dir = Path(__file__).resolve().parent.parent / "packaging"


def render() -> Image.Image:
    img = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([0, 0, SIZE - 1, SIZE - 1], radius=RADIUS, fill=BG)
    # 仪表弧线：viewBox 64 → M12 41 a20 20 0 1 1 40 0（下半圆大弧，1 1 = 顺时针大弧）
    scale = SIZE / 64
    width = int(round(4.5 * scale))
    # 上半圆弧（从左 (12,41) 到右 (52,41)，圆心 (32,41) 半径 20，走上方大弧）
    draw.arc(
        [int(12 * scale), int(21 * scale), int(52 * scale), int(61 * scale)],
        start=180, end=360, fill=FG, width=width,
    )
    # 指针短线：M32 41 l8 -8
    line = [(32 * scale, 41 * scale), (40 * scale, 33 * scale)]
    draw.line(line, fill=FG, width=width)
    # 圆头端点
    r = width / 2 - scale / 2
    for x, y in line:
        draw.ellipse([x - r, y - r, x + r, y + r], fill=FG)
    draw.ellipse(
        [int(12 * scale) - r, int(41 * scale) - r, int(12 * scale) + r, int(41 * scale) + r],
        fill=FG,
    )
    draw.ellipse(
        [int(52 * scale) - r, int(41 * scale) - r, int(52 * scale) + r, int(41 * scale) + r],
        fill=FG,
    )
    return img


def main() -> int:
    img = render()
    out_dir.mkdir(parents=True, exist_ok=True)
    ico = out_dir / "app.ico"
    img.resize((256, 256), Image.LANCZOS).save(
        ico,
        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )
    png = out_dir / "app.png"
    img.resize((256, 256), Image.LANCZOS).save(png)
    img.resize((512, 512), Image.LANCZOS).save(png.with_name("app-512.png"))
    print(f"已生成 {ico} / {png} / app-512.png")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
