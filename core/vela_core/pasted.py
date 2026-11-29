"""输入框里粘贴的图片：跟着这一句话发给模型，存一份在数据目录里。

截图多半只在剪贴板里，没有文件可拖，所以图片不走「加进文件范围」那条路，而是随这一轮的消息一起走。
存下来有两个用处：对话重新打开时气泡里还看得到；之后几轮模型要再看，按路径 read_file（路径记进 scope.saved）。
"""

from __future__ import annotations

import base64
import binascii
import io
import os
from pathlib import Path

from PIL import Image

from .office.image_normalize import normalize_image_bytes
from .tools import _image_ok

MAX_IMAGES = 6                 # 和工具读图一步最多送 6 张一致
MAX_BYTES = 20 * 1024 * 1024   # 单张解码后的上限；超过 1920px / 2MB 的会被压一遍再存


class BadImage(ValueError):
    pass


def _decode(data_url: str) -> tuple[bytes, str]:
    head, sep, body = data_url.partition(",")
    if not sep or not head.startswith("data:image/") or ";base64" not in head:
        raise BadImage("只认粘贴进来的图片")
    mime = head[5:].split(";", 1)[0].lower()
    try:
        raw = base64.b64decode(body, validate=True)
    except (binascii.Error, ValueError):
        raise BadImage("图片数据坏了，重新粘贴一次") from None
    if len(raw) > MAX_BYTES:
        raise BadImage("图片太大了（超过 20MB）")
    return raw, mime


def check(data_urls: list[str]) -> list[tuple[bytes, str]]:
    """先全部解出来校验一遍：有一张坏的就整句不发，别让人以为图发出去了。"""
    if len(data_urls) > MAX_IMAGES:
        raise BadImage(f"一次最多贴 {MAX_IMAGES} 张图")
    out = []
    for u in data_urls:
        raw, mime = _decode(u)
        if not _image_ok(raw):  # 坏图进了请求，模型服务会 400 掉整轮
            raise BadImage("有一张图打不开，重新截一次再贴")
        out.append((raw, mime))
    return out


def save(data_dir: Path, turn_id: str, images: list[tuple[bytes, str]]) -> list[Path]:
    d = Path(os.path.abspath(data_dir / "pasted" / turn_id))  # 和 scope 比路径用的是 abspath
    d.mkdir(parents=True, exist_ok=True)
    paths = []
    for i, (raw, mime) in enumerate(images, 1):
        b, ext, _ = normalize_image_bytes(raw, mime)
        if ext not in ("png", "jpg", "jpeg"):  # 发给模型的 data URL 只标 png / jpeg
            ext = "png"
            buf = io.BytesIO()
            with Image.open(io.BytesIO(b)) as im:
                im.save(buf, format="PNG")
            b = buf.getvalue()
        p = d / f"粘贴的图{i}.{ext}"
        p.write_bytes(b)
        paths.append(p)
    return paths


def list_for(data_dir: Path, turn_id: str) -> list[Path]:
    d = data_dir / "pasted" / turn_id
    if not d.is_dir():
        return []
    return sorted((p for p in d.iterdir() if p.is_file()), key=lambda p: p.name)
