"""生成系统托盘图标：macOS 菜单栏模板图标（trayTemplate*.png）与 Windows 彩色托盘图标（tray*.png）。

用法：
    core/.venv/bin/python app/scripts/tray-icon.py app/assets
"""
from __future__ import annotations

import sys
from pathlib import Path
from PIL import Image, ImageDraw

K = 32  # 超采样倍数


def _quad_bezier(p0, p1, p2, steps: int = 48):
    return [
        (
            (1 - t) ** 2 * p0[0] + 2 * (1 - t) * t * p1[0] + t ** 2 * p2[0],
            (1 - t) ** 2 * p0[1] + 2 * (1 - t) * t * p1[1] + t ** 2 * p2[1],
        )
        for t in (i / steps for i in range(steps + 1))
    ]


def draw_sail_v_template(px: int) -> Image.Image:
    """macOS 菜单栏纯黑模板图标（系统按深浅色自动反白染色）：竞速双帆 V 剪影。"""
    S = px * K
    u = S / 100.0
    m = Image.new("L", (S, S), 0)
    d = ImageDraw.Draw(m)
    left_sail = (
        [(16.0 * u, 13.0 * u)]
        + _quad_bezier((16.0 * u, 13.0 * u), (11.5 * u, 50.0 * u), (40.5 * u, 87.0 * u))
        + [(52.5 * u, 87.0 * u), (34.5 * u, 37.5 * u), (16.0 * u, 13.0 * u)]
    )
    right_sail = (
        [(84.0 * u, 18.0 * u)]
        + _quad_bezier((84.0 * u, 18.0 * u), (85.5 * u, 53.0 * u), (60.5 * u, 85.0 * u))
        + [(54.0 * u, 66.5 * u), (66.5 * u, 36.0 * u), (84.0 * u, 18.0 * u)]
    )
    d.polygon(left_sail, fill=255)
    d.polygon(right_sail, fill=255)
    m = m.resize((px, px), Image.LANCZOS)
    out = Image.new("RGBA", (px, px), (0, 0, 0, 0))
    out.putalpha(m)
    return out


def draw_color_tray(src: Image.Image, px: int) -> Image.Image:
    ss = 4
    s = px * ss
    im = src.convert("RGBA").resize((s, s), Image.LANCZOS)
    mask = Image.new("L", (s, s), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, s - 1, s - 1], radius=round(s * 0.22), fill=255)
    im.putalpha(mask)
    return im.resize((px, px), Image.LANCZOS)


def main() -> int:
    dest = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).resolve().parents[1] / "assets")
    dest.mkdir(parents=True, exist_ok=True)
    draw_sail_v_template(18).save(dest / "trayTemplate.png", optimize=True)
    draw_sail_v_template(36).save(dest / "trayTemplate@2x.png", optimize=True)
    src_path = Path(__file__).resolve().parents[1] / "build" / "icon-source.png"
    if src_path.exists():
        src = Image.open(src_path)
        draw_color_tray(src, 16).save(dest / "tray.png", optimize=True)
        draw_color_tray(src, 32).save(dest / "tray@2x.png", optimize=True)
    print("已生成托盘图标：", ", ".join(p.name for p in sorted(dest.iterdir())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
