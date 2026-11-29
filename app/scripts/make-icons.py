"""从源图 app/build/icon-source.png 生成轻舟 · Vela 全平台图标与 NSIS 安装程序侧图。

    core/.venv/bin/python app/scripts/make-icons.py

产物（输出到 app/build/）：
  icon.png               1024×1024（带透明留白与圆角，供 macOS / Linux / 文档使用）
  icon-256.png           256×256
  icon.ico               Windows 多尺寸图标（16–256；≤128 存 BMP，256 存 PNG）
  icon.icns              macOS 图标集（在 macOS 上通过 iconutil 生成）
  installer-sidebar.bmp  164×314，NSIS 安装欢迎页 / 完成页左侧图
"""
from __future__ import annotations

import io
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

NAVY_TOP = (15, 41, 66)
NAVY_BOT = (30, 86, 118)
WHITE = (250, 249, 246)
TEAL = (46, 196, 182)

out = Path(__file__).resolve().parent.parent / "build"
SRC = out / "icon-source.png"


def _squircle_mask(size: int, pad: float, radius_ratio: float = 0.225) -> Image.Image:
    """高分辨率抗锯齿圆角遮罩。"""
    ss = 4
    s = size * ss
    m = round(s * pad)
    r = round((s - 2 * m) * radius_ratio)
    mask = Image.new("L", (s, s), 0)
    d = ImageDraw.Draw(mask)
    d.rounded_rectangle([m, m, s - m, s - m], radius=r, fill=255)
    return mask.resize((size, size), Image.LANCZOS)


def render_icon(src: Image.Image, size: int, *, mac_style: bool = False) -> Image.Image:
    """将源图裁切缩放为带圆角和适当留白的图标。"""
    if mac_style:
        pad = 0.095
    else:
        pad = 0.03 if size <= 32 else 0.06
    inner = max(1, round(size * (1 - 2 * pad)))
    fitted = src.convert("RGBA").resize((inner, inner), Image.LANCZOS)

    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    off = (size - inner) // 2

    if mac_style and size >= 64:
        # 柔和投影，贴合 macOS Dock 图标质感
        shadow_mask = _squircle_mask(size, pad)
        shadow = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        shadow_fill = Image.new("RGBA", (size, size), (8, 22, 38, 80))
        shadow.paste(shadow_fill, (0, max(1, round(size * 0.015))), shadow_mask)
        shadow = shadow.filter(ImageFilter.GaussianBlur(radius=max(1.0, size * 0.018)))
        canvas.alpha_composite(shadow)

    layer = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    layer.paste(fitted, (off, off))
    mask = _squircle_mask(size, pad)
    layer.putalpha(mask)
    canvas.alpha_composite(layer)
    return canvas


def _bmp_entry(im: Image.Image) -> bytes:
    """ICO 里的 BMP 条目：BITMAPINFOHEADER（高度 ×2）+ 自下而上的 BGRA + 全透明 AND 掩码。"""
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
    """NSIS 欢迎 / 完成页左侧 164×314 竖图。"""
    k = 4
    W, H = 164 * k, 314 * k
    im = Image.new("RGB", (W, H), NAVY_TOP)
    d = ImageDraw.Draw(im)
    for y in range(H):
        t = y / max(1, H - 1)
        c = tuple(round(NAVY_TOP[i] + (NAVY_BOT[i] - NAVY_TOP[i]) * t) for i in range(3))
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
    if not SRC.exists():
        print(f"缺少源图：{SRC}", file=sys.stderr)
        return 1
    src = Image.open(SRC).convert("RGBA")
    out.mkdir(exist_ok=True)
    render_icon(src, 1024, mac_style=True).save(out / "icon.png", optimize=True)
    render_icon(src, 256, mac_style=True).save(out / "icon-256.png", optimize=True)
    write_ico(src, out / "icon.ico", [16, 20, 24, 32, 40, 48, 64, 128, 256])
    write_icns(src, out / "icon.icns")
    write_sidebar(src, out / "installer-sidebar.bmp")
    print("已生成：", ", ".join(p.name for p in sorted(out.iterdir())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
