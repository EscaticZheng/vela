"""生成系统托盘图标：macOS 菜单栏模板图标（trayTemplate*.png）与 Windows 彩色托盘图标（tray*.png）。

用法：
    core/.venv/bin/python app/scripts/tray-icon.py app/assets
"""
from __future__ import annotations

import sys
from pathlib import Path
from PIL import Image, ImageDraw

K = 32  # 超采样倍数


def draw_sail_template(px: int) -> Image.Image:
    """macOS 菜单栏纯黑模板图标（系统按深浅色自动反白染色）：双帆 + 轻舟船身剪影。"""
    S = px * K
    u = S / 24.0
    m = Image.new("L", (S, S), 0)
    d = ImageDraw.Draw(m)
    # 主帆（右高）
    d.polygon([(12.4 * u, 3.2 * u), (19.0 * u, 14.4 * u), (12.4 * u, 14.4 * u)], fill=255)
    # 前帆（左低）
    d.polygon([(10.6 * u, 6.8 * u), (5.4 * u, 14.4 * u), (10.6 * u, 14.4 * u)], fill=255)
    # 船身（流线轻舟）
    d.polygon([
        (3.8 * u, 16.0 * u),
        (20.6 * u, 16.0 * u),
        (17.6 * u, 19.6 * u),
        (6.6 * u, 19.6 * u),
    ], fill=255)
    m = m.resize((px, px), Image.LANCZOS)
    out = Image.new("RGBA", (px, px), (0, 0, 0, 0))
    out.putalpha(m)
    return out


def draw_color_tray(src: Image.Image, px: int) -> Image.Image:
    """Windows 托盘彩色图标：从源图裁圆角缩小。"""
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
    draw_sail_template(18).save(dest / "trayTemplate.png", optimize=True)
    draw_sail_template(36).save(dest / "trayTemplate@2x.png", optimize=True)
    src_path = Path(__file__).resolve().parents[1] / "build" / "icon-source.png"
    if src_path.exists():
        src = Image.open(src_path)
        draw_color_tray(src, 16).save(dest / "tray.png", optimize=True)
        draw_color_tray(src, 32).save(dest / "tray@2x.png", optimize=True)
    print("已生成托盘图标：", ", ".join(p.name for p in sorted(dest.iterdir())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
