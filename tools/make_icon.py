#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成应用图标 app.ico（深蓝渐变圆角底 + 白色播放三角和向下箭头）。

用法（共享构建环境已装 Pillow）：
    E:\\PyEnvs\\shared\\Scripts\\python.exe tools\\make_icon.py
    E:\\PyEnvs\\shared\\Scripts\\python.exe tools\\make_icon.py --out D:\\somewhere\\app.ico

默认输出：<项目根>\\app.ico，包含 16/32/48/64/128/256 六种尺寸。
build_exe.ps1 会用 app.ico 作为 exe 图标，所以打包前先运行一次本脚本。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "app.ico"

# 先按 1024x1024 绘制（超采样），再由 Pillow 缩放出生各种尺寸，小图标边缘更干净
BASE = 1024
SIZES = (16, 32, 48, 64, 128, 256)

# 深蓝纵向渐变：上深下亮
GRAD_TOP = (10, 26, 54)
GRAD_BOTTOM = (27, 100, 196)
WHITE = (255, 255, 255, 255)

# 白色播放三角（指向右）
TRIANGLE = [(340, 300), (340, 700), (648, 500)]
# 白色向下箭头：竖杆 + 箭头（和三角之间留足空隙，16px 时也不会糊成一团）
SHAFT = (742, 286, 832, 592)
SHAFT_RADIUS = 45
ARROW_HEAD = [(676, 562), (912, 562), (794, 846)]


def _vertical_gradient(size: int, top: tuple[int, int, int],
                       bottom: tuple[int, int, int]) -> Image.Image:
    """生成纵向线性渐变 RGBA 图。"""
    img = Image.new("RGBA", (size, size))
    draw = ImageDraw.Draw(img)
    span = max(size - 1, 1)
    for y in range(size):
        t = y / span
        color = tuple(int(round(top[i] + (bottom[i] - top[i]) * t)) for i in range(3))
        draw.line([(0, y), (size - 1, y)], fill=color + (255,))
    return img


def _rounded_mask(size: int, margin: int, radius: int) -> Image.Image:
    """圆角矩形蒙版（白=可见区域）。"""
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        [margin, margin, size - margin - 1, size - margin - 1],
        radius=radius,
        fill=255,
    )
    return mask


def build_icon() -> Image.Image:
    """绘制 1024x1024 的图标底图（RGBA）。"""
    margin = 40
    radius = 252
    mask = _rounded_mask(BASE, margin, radius)

    # 1) 深蓝渐变底
    base = _vertical_gradient(BASE, GRAD_TOP, GRAD_BOTTOM)

    # 2) 左上角柔光，让深色背景不至于太死板
    glow = Image.new("RGBA", (BASE, BASE), (0, 0, 0, 0))
    glow_draw = ImageDraw.Draw(glow)
    for y in range(BASE):
        alpha = int(34 * max(0.0, 1.0 - y / (BASE * 0.62)))
        if alpha > 0:
            glow_draw.line([(0, y), (BASE - 1, y)], fill=(255, 255, 255, alpha))
    base = Image.alpha_composite(
        base, Image.composite(glow, Image.new("RGBA", (BASE, BASE), (0, 0, 0, 0)), mask)
    )

    # 3) 白色图形 + 底部投影（偏移 14px 的深色剪影，增加立体感）
    shapes = Image.new("RGBA", (BASE, BASE), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shapes)
    shadow = (0, 0, 0, 64)
    offset = 14
    sd.polygon([(x, y + offset) for x, y in TRIANGLE], fill=shadow)
    sd.rounded_rectangle(
        [SHAFT[0], SHAFT[1] + offset, SHAFT[2], SHAFT[3] + offset],
        radius=SHAFT_RADIUS,
        fill=shadow,
    )
    sd.polygon([(x, y + offset) for x, y in ARROW_HEAD], fill=shadow)

    sd.polygon(TRIANGLE, fill=WHITE)
    sd.rounded_rectangle(SHAFT, radius=SHAFT_RADIUS, fill=WHITE)
    sd.polygon(ARROW_HEAD, fill=WHITE)

    icon = Image.alpha_composite(base, shapes)

    # 4) 收边：裁掉圆角外的部分，并加一圈淡淡的白色内描边
    out = Image.new("RGBA", (BASE, BASE), (0, 0, 0, 0))
    out.paste(icon, (0, 0), mask)
    border = Image.new("RGBA", (BASE, BASE), (0, 0, 0, 0))
    ImageDraw.Draw(border).rounded_rectangle(
        [margin, margin, BASE - margin - 1, BASE - margin - 1],
        radius=radius,
        outline=(255, 255, 255, 40),
        width=8,
    )
    return Image.alpha_composite(out, border)


def save_ico(out_path: Path) -> list[tuple[int, int]]:
    """保存多尺寸 ico，返回实际写入的尺寸列表。"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    icon = build_icon()
    icon.save(out_path, format="ICO", sizes=[(s, s) for s in SIZES])
    with Image.open(out_path) as img:
        return sorted(img.ico.sizes())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成 app.ico（非交互）")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="输出 ico 路径")
    args = parser.parse_args(argv)

    out_path = Path(args.out).expanduser().resolve()
    try:
        got = save_ico(out_path)
    except Exception as exc:  # noqa: BLE001 - 命令行工具，失败给出中文提示即可
        print(f"[错误] 生成图标失败: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    wanted = sorted((s, s) for s in SIZES)
    missing = [s for s in wanted if s not in got]
    print(f"已生成图标: {out_path}")
    print("包含尺寸: " + ", ".join(f"{w}x{h}" for w, h in got))
    print(f"文件大小: {out_path.stat().st_size} 字节")
    if missing:
        print("[错误] 缺少尺寸: " + ", ".join(f"{w}x{h}" for w, h in missing),
              file=sys.stderr)
        return 1
    print("校验通过：全部尺寸齐全")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
