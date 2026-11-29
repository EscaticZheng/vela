"""生成轻舟 · Vela 全平台图标与 NSIS 安装程序侧图（方案 2B：深墨曜石底 + 竞速双帆 V）。

    core/.venv/bin/python app/scripts/make-icons.py

产物（输出到 app/build/）：
  icon-source.png        1024×1024 满铺源图
  icon.png               1024×1024（带 macOS 圆角留白、投影与高光边框）
  icon-256.png           256×256
  icon.ico               Windows 多尺寸图标（16–256；≤128 存 BMP，256 存 PNG）
  icon.icns              macOS 图标集（在 macOS 上通过 iconutil 生成）
  installer-sidebar.bmp  164×314，NSIS 安装欢迎页 / 完成页左侧图
"""
from __future__ import annotations

import io
import math
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

BG_TOP = (18, 22, 28)
BG_BOT = (9, 11, 15)
WHITE = (250, 249, 246)
TEAL = (46, 196, 182)

out = Path(__file__).resolve().parent.parent / "build"


def _quad_bezier(p0, p1, p2, steps: int = 64):
    return [
        (
            (1 - t) ** 2 * p0[0] + 2 * (1 - t) * t * p1[0] + t ** 2 * p2[0],
            (1 - t) ** 2 * p0[1] + 2 * (1 - t) * t * p1[1] + t ** 2 * p2[1],
        )
        for t in (i / steps for i in range(steps + 1))
    ]


def _make_bg(size: int) -> Image.Image:
    im = Image.new("RGBA", (size, size))
    px = im.load()
    gx, gy, gr = 0.56 * size, 0.46 * size, 0.56 * size
    glow = (46, 196, 182, 0.16)
    for y in range(size):
        ty = y / max(1, size - 1)
        br = BG_TOP[0] + (BG_BOT[0] - BG_TOP[0]) * ty
        bg = BG_TOP[1] + (BG_BOT[1] - BG_TOP[1]) * ty
        bb = BG_TOP[2] + (BG_BOT[2] - BG_TOP[2]) * ty
        for x in range(size):
            r, g, b = br, bg, bb
            dist = math.hypot(x - gx, y - gy) / gr
            if dist < 1.0:
                w = (1.0 - dist * dist) ** 2 * glow[3]
                r = r * (1 - w) + glow[0] * w
                g = g * (1 - w) + glow[1] * w
                b = b * (1 - w) + glow[2] * w
            px[x, y] = (int(r), int(g), int(b), 255)
    return im


def _fill_poly_grad(size: int, pts: list[tuple[float, float]], c1, c2, vertical: bool = True) -> Image.Image:
    ss = 4
    s = size * ss
    mask = Image.new("L", (s, s), 0)
    ImageDraw.Draw(mask).polygon([(x * ss, y * ss) for x, y in pts], fill=255)
    mask = mask.resize((size, size), Image.LANCZOS)

    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)

    grad = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    gp = grad.load()
    for y in range(max(0, int(min_y) - 2), min(size, int(max_y) + 3)):
        for x in range(max(0, int(min_x) - 2), min(size, int(max_x) + 3)):
            t = ((y - min_y) / max(1e-5, max_y - min_y)) if vertical else ((x - min_x) / max(1e-5, max_x - min_x))
            t = max(0.0, min(1.0, t))
            gp[x, y] = (
                int(c1[0] + (c2[0] - c1[0]) * t),
                int(c1[1] + (c2[1] - c1[1]) * t),
                int(c1[2] + (c2[2] - c1[2]) * t),
                255,
            )
    grad.putalpha(mask)
    return grad


def draw_source(size: int = 1024) -> Image.Image:
    """绘制 1024×1024 满铺源图：深墨曜石底 + 竞速双帆 V（直脊满风双翼交汇）。"""
    bg = _make_bg(size)
    u = size / 100.0
    left_sail = (
        [(23.0 * u, 19.0 * u)]
        + _quad_bezier((23.0 * u, 19.0 * u), (19.0 * u, 50.0 * u), (42.0 * u, 79.0 * u))
        + [(52.5 * u, 79.0 * u), (38.0 * u, 39.0 * u), (23.0 * u, 19.0 * u)]
    )
    right_sail = (
        [(77.5 * u, 23.0 * u)]
        + _quad_bezier((77.5 * u, 23.0 * u), (79.0 * u, 52.0 * u), (59.0 * u, 77.5 * u))
        + [(53.5 * u, 63.0 * u), (63.5 * u, 37.5 * u), (77.5 * u, 23.0 * u)]
    )
    sh = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    sd = ImageDraw.Draw(sh)
    for poly in (left_sail, right_sail):
        sd.polygon([(x, y + 2.0 * u) for x, y in poly], fill=(0, 0, 0, 115))
    sh = sh.filter(ImageFilter.GaussianBlur(radius=2.2 * u))
    bg.alpha_composite(sh)

    bg.alpha_composite(_fill_poly_grad(size, left_sail, (252, 251, 248), (206, 212, 220), vertical=True))
    bg.alpha_composite(_fill_poly_grad(size, right_sail, (72, 232, 216), (18, 152, 144), vertical=True))
    return bg


def _squircle_mask(size: int, pad: float, radius_ratio: float = 0.225) -> Image.Image:
    ss = 4
    s = size * ss
    m = round(s * pad)
    r = round((s - 2 * m) * radius_ratio)
    mask = Image.new("L", (s, s), 0)
    ImageDraw.Draw(mask).rounded_rectangle([m, m, s - m, s - m], radius=r, fill=255)
    return mask.resize((size, size), Image.LANCZOS)


def render_icon(src: Image.Image, size: int, *, mac_style: bool = False) -> Image.Image:
    pad = 0.088 if mac_style else (0.03 if size <= 32 else 0.06)
    inner = max(1, round(size * (1 - 2 * pad)))
    fitted = src.convert("RGBA").resize((inner, inner), Image.LANCZOS)
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    off = (size - inner) // 2

    if mac_style and size >= 64:
        shadow_mask = _squircle_mask(size, pad)
        shadow = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        shadow.paste(Image.new("RGBA", (size, size), (0, 0, 0, 76)), (0, max(1, round(size * 0.016))), shadow_mask)
        shadow = shadow.filter(ImageFilter.GaussianBlur(radius=max(1.0, size * 0.02)))
        canvas.alpha_composite(shadow)

    layer = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    layer.paste(fitted, (off, off))
    layer.putalpha(_squircle_mask(size, pad))
    canvas.alpha_composite(layer)

    if size >= 48:
        ss = 4
        s = size * ss
        m = round(s * pad)
        r = round((s - 2 * m) * 0.225)
        rim = Image.new("RGBA", (s, s), (0, 0, 0, 0))
        ImageDraw.Draw(rim).rounded_rectangle(
            [m + ss // 2, m + ss // 2, s - m - ss // 2, s - m - ss // 2],
            radius=r,
            outline=(255, 255, 255, 42),
            width=ss,
        )
        canvas.alpha_composite(rim.resize((size, size), Image.LANCZOS))
    return canvas


def _bmp_entry(im: Image.Image) -> bytes:
    w, h = im.size
    hdr = struct.pack("<IiiHHIIiiII", 40, w, h * 2, 1, 32, 0, 0, 0, 0, 0, 0)
    px = im.convert("RGBA").tobytes()
    rows = [px[y * w * 4:(y + 1) * w * 4] for y in range(h)][::-1]
    bgra = b"".join(bytes(row[i + j] for i in range(0, len(row), 4) for j in (2, 1, 0, 3)) for row in rows)
    mask_row = ((w + 31) // 32) * 4
    return hdr + bgra + b"\0" * mask_row * h


def write_ico(src: Image.Image, path: Path, sizes: list[int]) -> None:
    blobs = []
    for sz in sizes:
        im = render_icon(src, sz, mac_style=False)
        if sz >= 256:
            buf = io.BytesIO()
            im.save(buf, "PNG", optimize=True)
            blobs.append((sz, buf.getvalue()))
        else:
            blobs.append((sz, _bmp_entry(im)))
    head = struct.pack("<HHH", 0, 1, len(blobs))
    off = 6 + 16 * len(blobs)
    dirs, data = b"", b""
    for sz, b in blobs:
        dirs += struct.pack("<BBBBHHII", sz % 256, sz % 256, 0, 0, 1, 32, len(b), off + len(data))
        data += b
    path.write_bytes(head + dirs + data)


def write_icns(src: Image.Image, path: Path) -> None:
    if not shutil.which("iconutil"):
        return
    with tempfile.TemporaryDirectory() as td:
        iconset = Path(td) / "Vela.iconset"
        iconset.mkdir()
        pairs = [
            ("icon_16x16.png", 16), ("icon_16x16@2x.png", 32),
            ("icon_32x32.png", 32), ("icon_32x32@2x.png", 64),
            ("icon_128x128.png", 128), ("icon_128x128@2x.png", 256),
            ("icon_256x256.png", 256), ("icon_256x256@2x.png", 512),
            ("icon_512x512.png", 512), ("icon_512x512@2x.png", 1024),
        ]
        for name, sz in pairs:
            render_icon(src, sz, mac_style=True).save(iconset / name, "PNG")
        subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(path)], check=True)


def _font(px: int):
    for p in ("/System/Library/Fonts/Helvetica.ttc", "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
              "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(p, px, index=1) if p.endswith(".ttc") else ImageFont.truetype(p, px)
        except OSError:
            continue
    return ImageFont.load_default()


def write_sidebar(src: Image.Image, path: Path) -> None:
    """NSIS 欢迎 / 完成页左侧 164×314 竖图：深墨曜石底 + 竞速双帆 V 图标。"""
    k = 4
    W, H = 164 * k, 314 * k
    im = Image.new("RGB", (W, H), BG_TOP)
    d = ImageDraw.Draw(im)
    for y in range(H):
        t = y / max(1, H - 1)
        c = tuple(round(BG_TOP[i] + (BG_BOT[i] - BG_TOP[i]) * t) for i in range(3))
        d.line([(0, y), (W, y)], fill=c)
    badge = render_icon(src, 78 * k, mac_style=True)
    im.paste(badge, ((W - badge.width) // 2, 54 * k), badge)
    f = _font(22 * k)
    text = "Vela"
    tw = d.textlength(text, font=f)
    d.text(((W - tw) / 2, 148 * k), text, font=f, fill=WHITE)
    d.rectangle([W / 2 - 14 * k, 182 * k, W / 2 + 14 * k, 184 * k], fill=TEAL)
    im.resize((164, 314), Image.LANCZOS).save(path, "BMP")


def main() -> int:
    out.mkdir(exist_ok=True)
    src = draw_source(1024)
    src.save(out / "icon-source.png", optimize=True)
    render_icon(src, 1024, mac_style=True).save(out / "icon.png", optimize=True)
    render_icon(src, 256, mac_style=True).save(out / "icon-256.png", optimize=True)
    write_ico(src, out / "icon.ico", [16, 20, 24, 32, 40, 48, 64, 128, 256])
    write_icns(src, out / "icon.icns")
    write_sidebar(src, out / "installer-sidebar.bmp")
    print("已生成：", ", ".join(p.name for p in sorted(out.iterdir())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
