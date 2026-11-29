"""Mac 菜单栏图标（template）：生成 assets/trayTemplate*.png。用法：core/.venv/bin/python app/scripts/tray-icon.py box app/assets
与菜单栏里别的图标一个风格：纯黑 + 透明，系统按菜单栏深浅自己染色。超采样画再缩小，边缘才平滑。"""
import sys
from PIL import Image, ImageDraw

K = 32  # 超采样倍数


def line(d, a, b, w):
    d.line([a, b], fill=255, width=int(w))
    for x, y in (a, b):  # 圆头
        d.ellipse([x - w / 2, y - w / 2, x + w / 2, y + w / 2], fill=255)


def glyph(px, style):
    S = px * K
    u = S / 24  # 按 24 格的设计稿坐标画
    m = Image.new("L", (S, S), 0)
    d = ImageDraw.Draw(m)
    if style == "n":  # 只有那个 N：和右边的企鹅、猫一样是个剪影
        w = 3.3 * u
        pts = [(6.5 * u, 19 * u), (6.5 * u, 5 * u), (17.5 * u, 19 * u), (17.5 * u, 5 * u)]
        for a, b in zip(pts, pts[1:]):
            line(d, a, b, w)
    else:  # 圆角方块里镂空一个 N：和应用图标同一个轮廓
        d.rounded_rectangle([1.5 * u, 1.5 * u, 22.5 * u, 22.5 * u], radius=5.5 * u, fill=255)
        hole = Image.new("L", (S, S), 0)
        h = ImageDraw.Draw(hole)
        w = 2.6 * u
        pts = [(8 * u, 17 * u), (8 * u, 7 * u), (16 * u, 17 * u), (16 * u, 7 * u)]
        for a, b in zip(pts, pts[1:]):
            line(h, a, b, w)
        m.paste(0, mask=hole)
    m = m.resize((px, px), Image.LANCZOS)
    out = Image.new("RGBA", (px, px), (0, 0, 0, 0))
    out.putalpha(m)
    return out


if __name__ == "__main__":
    style, dest = sys.argv[1], sys.argv[2]
    glyph(18, style).save(f"{dest}/trayTemplate.png")
    glyph(36, style).save(f"{dest}/trayTemplate@2x.png")
