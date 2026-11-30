"""外部聊天记录导入器（目前支持 DeepSeek 网页版 v3 目录/ZIP/单文件 及 v1/v2 conversations.json）。

设计重点：
1. 预览极快：DeepSeek v3 优先读 chat_session_index.json + 扫描附件元数据，不解析全量会话 JSON。
2. 写入高效：在 SQLite 锁外完成 JSON 解析、FTS 切词与并行图片压缩，再按批单事务 executemany 写盘。
3. 幂等可重入：sessions.meta 写入 import_source / import_id / import_updated_at，重复导入自动去重或按需增量更新。
4. 双历史同步：同时生成 turns（界面展示 + FTS 全文检索）与 sessions.history（OpenAI 消息数组，点开即可续聊）。
"""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import io
import json
import mimetypes
import os
import shutil
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import urldefrag, urlparse

from PIL import Image

from .office.image_normalize import normalize_image_bytes
from .search import index_text
from .store import Store, new_id

THINK_KEEP = 20_000
MAX_SOURCES_PER_SESSION = 300
MAX_JSON_BYTES = 80 * 1024 * 1024
MAX_IMAGE_BYTES = 30 * 1024 * 1024
DB_BATCH_SIZE = 250

_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tiff", ".tif"})
_SKIP_PARTS = frozenset({"__MACOSX", ".DS_Store"})


class ImportUserError(ValueError):
    """面向用户的导入错误（路径不存在、格式不识别等）。"""


def _parse_ts(val: Any, fallback: float) -> float:
    if val is None or val == "":
        return fallback
    if isinstance(val, (int, float)):
        v = float(val)
        return v / 1000.0 if v > 1e12 else v
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return fallback
        try:
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            return dt.datetime.fromisoformat(s).timestamp()
        except ValueError:
            try:
                v = float(s)
                return v / 1000.0 if v > 1e12 else v
            except ValueError:
                return fallback
    return fallback


def _host(url: str) -> str:
    try:
        return (urlparse(url).netloc or "").removeprefix("www.")
    except Exception:  # noqa: BLE001
        return ""


def _safe_rel(rel: str) -> str | None:
    """规范化导出包内的相对路径，拒绝路径穿越与绝对路径。"""
    s = (rel or "").replace("\\", "/").lstrip("/")
    if not s:
        return None
    parts = [p for p in s.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    return "/".join(parts)


def _guess_mime(name: str) -> str:
    m, _ = mimetypes.guess_type(name)
    if m and m.startswith("image/"):
        return m
    ext = Path(name).suffix.lower()
    if ext in (".jpg", ".jpeg"):
        return "image/jpeg"
    if ext == ".webp":
        return "image/webp"
    return "image/png"


def _fmt_elapsed(secs: float) -> str:
    m, s = divmod(max(0, int(round(secs))), 60)
    return f"{m} 分 {s} 秒" if m else f"{s} 秒"


def _build_summary(steps: list[dict], elapsed: float) -> str:
    searches = sum(1 for s in steps if s.get("label", "").startswith("上网搜了"))
    pages = sum(1 for s in steps if s.get("label", "").startswith("读了网页"))
    parts: list[str] = []
    if searches:
        parts.append(f"上网搜了 {searches} 次")
    if pages:
        parts.append(f"读了 {pages} 个网页")
    if not parts:
        thinks = [x for x in steps if x.get("kind") == "think"]
        if thinks:
            parts.append(thinks[0]["label"] if len(thinks) == 1 else f"想了 {len(thinks)} 次")
    if elapsed >= 1:
        t = _fmt_elapsed(elapsed)
        return ("，".join(parts) + " · " if parts else "") + t
    return "，".join(parts)


def _trim_think(text: str) -> str:
    text = text.strip()
    if len(text) > THINK_KEEP:
        return (
            text[: THINK_KEEP * 3 // 4]
            + f"\n…[中间省略 {len(text) - THINK_KEEP} 字]…\n"
            + text[-THINK_KEEP // 4 :]
        )
    return text


def _save_normalized_image(raw: bytes, mime: str, dst_dir: Path, idx: int) -> Path:
    """将单张图片压缩规范化并写入 pasted/<turn_id>/，与 pasted.py 命名规则完全一致。"""
    b, ext, _ = normalize_image_bytes(raw, mime)
    if ext not in ("png", "jpg", "jpeg"):
        ext = "png"
        buf = io.BytesIO()
        with Image.open(io.BytesIO(b)) as im:
            im.save(buf, format="PNG")
        b = buf.getvalue()
    dst_dir.mkdir(parents=True, exist_ok=True)
    name = f"粘贴的图{idx:02d}.{ext}" if idx >= 10 else f"粘贴的图{idx}.{ext}"
    out = dst_dir / name
    out.write_bytes(b)
    return out


class _BundleReader:
    """统一读取文件夹 / ZIP 压缩包 / 单个 JSON 文件。"""

    def __init__(self, path: Path):
        self.path = path
        self.kind = ""  # dir | zip | json
        self.zf: zipfile.ZipFile | None = None
        self.prefix = ""  # zip 内顶层包裹目录前缀（如 "deepseek_data-2026-11-30/"）
        self.root_dir: Path | None = None
        self._zip_names: set[str] = set()
        self._zip_infos: dict[str, zipfile.ZipInfo] = {}

        if not path.exists():
            raise ImportUserError(f"找不到路径：{path}")

        if path.is_dir():
            self.kind = "dir"
            self.root_dir = path
            # 容错：用户直接选了 chat_sessions 子目录
            if path.name == "chat_sessions" and not (path / "chat_sessions").is_dir():
                if (path.parent / "manifest.json").is_file() or (path.parent / "chat_session_index.json").is_file():
                    self.root_dir = path.parent
        elif path.is_file() and path.suffix.lower() == ".zip":
            self.kind = "zip"
            try:
                self.zf = zipfile.ZipFile(path, "r")
            except zipfile.BadZipFile:
                raise ImportUserError("这个 ZIP 压缩包损坏或无法打开") from None
            infos = [
                zi for zi in self.zf.infolist()
                if not zi.is_dir() and not any(p in _SKIP_PARTS for p in Path(zi.filename).parts)
            ]
            # 探测是否所有文件都在同一个顶层目录下
            top_dirs = {zi.filename.split("/", 1)[0] for zi in infos if "/" in zi.filename}
            has_root_file = any("/" not in zi.filename for zi in infos)
            if not has_root_file and len(top_dirs) == 1:
                self.prefix = next(iter(top_dirs)) + "/"
            for zi in infos:
                rel = zi.filename[len(self.prefix):] if self.prefix and zi.filename.startswith(self.prefix) else zi.filename
                norm = _safe_rel(rel)
                if norm:
                    self._zip_names.add(norm)
                    self._zip_infos[norm] = zi
        elif path.is_file() and path.suffix.lower() == ".json":
            self.kind = "json"
        else:
            raise ImportUserError("请选择 DeepSeek 导出的文件夹、ZIP 压缩包或 JSON 文件")

    def close(self) -> None:
        if self.zf is not None:
            self.zf.close()
            self.zf = None

    def __enter__(self) -> _BundleReader:
        return self

    def __exit__(self, *args) -> None:
        self.close()

    def exists(self, rel: str) -> bool:
        norm = _safe_rel(rel)
        if not norm:
            return False
        if self.kind == "dir" and self.root_dir is not None:
            return (self.root_dir / norm).is_file()
        if self.kind == "zip":
            return norm in self._zip_names
        return False

    def read_bytes(self, rel: str, *, max_bytes: int = MAX_JSON_BYTES) -> bytes | None:
        norm = _safe_rel(rel)
        if not norm:
            return None
        if self.kind == "dir" and self.root_dir is not None:
            p = (self.root_dir / norm).resolve()
            root = self.root_dir.resolve()
            try:
                p.relative_to(root)
            except ValueError:
                return None
            if not p.is_file():
                return None
            if p.stat().st_size > max_bytes:
                return None
            return p.read_bytes()
        if self.kind == "zip" and self.zf is not None:
            zi = self._zip_infos.get(norm)
            if not zi or zi.file_size > max_bytes:
                return None
            return self.zf.read(zi)
        return None

    def read_json(self, rel: str) -> Any:
        raw = self.read_bytes(rel, max_bytes=MAX_JSON_BYTES)
        if raw is None:
            return None
        return json.loads(raw.decode("utf-8"))

    def list_session_json_rels(self) -> list[str]:
        """列出 chat_sessions/*.json 相对路径。"""
        if self.kind == "dir" and self.root_dir is not None:
            cdir = self.root_dir / "chat_sessions"
            if cdir.is_dir():
                out = []
                with os.scandir(cdir) as it:
                    for e in it:
                        if e.is_file() and e.name.endswith(".json"):
                            out.append(f"chat_sessions/{e.name}")
                out.sort()
                return out
            # 若用户直接选了 chat_sessions 目录但没有父级 manifest
            if self.root_dir.name == "chat_sessions":
                out = []
                with os.scandir(self.root_dir) as it:
                    for e in it:
                        if e.is_file() and e.name.endswith(".json"):
                            out.append(e.name)
                out.sort()
                return out
            return []
        if self.kind == "zip":
            out = [
                n for n in self._zip_names
                if n.startswith("chat_sessions/") and n.endswith(".json") and n.count("/") == 1
            ]
            out.sort()
            return out
        return []

    def scan_image_stats(self) -> tuple[int, int]:
        """快速统计导出包中的图片附件数量和总字节数（不读文件内容）。"""
        count = 0
        total = 0
        if self.kind == "dir" and self.root_dir is not None:
            cdir = self.root_dir / "chat_sessions"
            if not cdir.is_dir() and self.root_dir.name == "chat_sessions":
                cdir = self.root_dir
            if not cdir.is_dir():
                return 0, 0
            with os.scandir(cdir) as it:
                for e in it:
                    if e.is_dir() and e.name.endswith("_files"):
                        with os.scandir(e.path) as sub:
                            for f in sub:
                                if f.is_file() and Path(f.name).suffix.lower() in _IMAGE_EXTS:
                                    count += 1
                                    try:
                                        total += f.stat().st_size
                                    except OSError:
                                        pass
            return count, total
        if self.kind == "zip":
            for norm, zi in self._zip_infos.items():
                if "_files/" in norm and Path(norm).suffix.lower() in _IMAGE_EXTS:
                    count += 1
                    total += zi.file_size
            return count, total
        return 0, 0


@dataclass
class _ImageTask:
    turn_id: str
    img_idx: int
    rel_path: str
    mime: str
    file_name: str


@dataclass
class _ParsedSession:
    import_id: str
    title: str
    created_at: float
    updated_at: float
    pinned: bool
    turns: list[dict]
    history: list[dict]
    sources_meta: list[dict]
    image_tasks: list[_ImageTask] = field(default_factory=list)


def _linearize_v3_messages(raw: dict) -> list[dict]:
    msgs = raw.get("messages")
    if not isinstance(msgs, list) or not msgs:
        return []
    by_id: dict[Any, dict] = {}
    for m in msgs:
        if isinstance(m, dict) and "id" in m:
            by_id[m["id"]] = m
    if not by_id:
        return []
    cur = raw.get("current_message_id")
    if cur not in by_id:
        # 兜底：取最后一条消息
        cur = msgs[-1].get("id")
    chain: list[dict] = []
    seen: set[Any] = set()
    while cur is not None and cur in by_id and cur not in seen:
        seen.add(cur)
        node = by_id[cur]
        chain.append(node)
        cur = node.get("parent_id")
    chain.reverse()
    return chain


def _linearize_v1_mapping(raw: dict) -> list[dict]:
    mapping = raw.get("mapping")
    if not isinstance(mapping, dict) or not mapping:
        return []
    cur: Any = "root" if "root" in mapping else next(
        (nid for nid, n in mapping.items() if isinstance(n, dict) and not n.get("parent")),
        None,
    )
    chain: list[dict] = []
    seen: set[Any] = set()
    while cur is not None and cur in mapping and cur not in seen:
        seen.add(cur)
        node = mapping.get(cur)
        if not isinstance(node, dict):
            break
        msg = node.get("message")
        if isinstance(msg, dict):
            chain.append(msg)
        children = node.get("children") or []
        cur = children[-1] if children else None
    return chain


def _extract_user_parts(msg: dict) -> tuple[str, str, list[tuple[str, str, str]]]:
    """返回 (user_text, attach_label, image_refs[(rel_path, file_name, mime)])。"""
    text_parts: list[str] = []
    non_img_names: list[str] = []
    img_refs: list[tuple[str, str, str]] = []

    frags = msg.get("fragments")
    if isinstance(frags, list) and frags:
        for fr in frags:
            if not isinstance(fr, dict):
                continue
            ft = str(fr.get("type") or "").upper()
            if ft == "REQUEST":
                c = str(fr.get("content") or "").strip()
                if c:
                    text_parts.append(c)
            elif ft == "FILE":
                for fi in fr.get("files") or []:
                    if not isinstance(fi, dict):
                        continue
                    fname = str(fi.get("file_name") or fi.get("name") or "").strip()
                    ep = fi.get("export_path")
                    if fi.get("is_image") and isinstance(ep, str) and ep.strip():
                        img_refs.append((ep.strip(), fname or Path(ep).name, _guess_mime(fname or ep)))
                    elif fname:
                        non_img_names.append(fname)
    else:
        # 兼容 v1/v2 直接有 content 字符串
        c = str(msg.get("content") or "").strip()
        if c:
            text_parts.append(c)

    user_text = "\n\n".join(text_parts).strip()
    attach_label = "、".join(non_img_names[:4]) + (f" 等 {len(non_img_names)} 个文件" if len(non_img_names) > 4 else "")
    if not user_text:
        if img_refs:
            user_text = "（见图片）"
        elif attach_label:
            user_text = f"（附件：{attach_label}）"
    return user_text, attach_label, img_refs


def _extract_assistant_parts(
    msgs: list[dict],
    source_map: dict[str, dict],
    source_list: list[dict],
) -> tuple[str, list[dict], list[dict], str, float, int]:
    """合并同一轮的助手消息，返回 (final_text, steps, shown_sources, status, elapsed, tokens)。"""
    response_parts: list[str] = []
    template_parts: list[str] = []
    steps: list[dict] = []
    turn_source_ns: list[int] = []
    step_idx = 0
    total_think_secs = 0.0
    max_tokens = 0
    last_status = "FINISHED"

    def add_source(url: str, title: str) -> int | None:
        u = (url or "").strip()
        if not u or not (u.startswith("http://") or u.startswith("https://")):
            return None
        key = urldefrag(u)[0]
        hit = source_map.get(key)
        if hit is None:
            hit = {"n": len(source_list) + 1, "url": key, "title": ""}
            source_map[key] = hit
            source_list.append(hit)
        t = (title or "").strip()
        if t and not hit["title"]:
            hit["title"] = t[:120]
        if hit["n"] not in turn_source_ns:
            turn_source_ns.append(hit["n"])
        return hit["n"]

    for m in msgs:
        st = str(m.get("status") or "FINISHED").upper()
        last_status = st
        tok = m.get("accumulated_token_usage")
        if isinstance(tok, (int, float)) and tok > max_tokens:
            max_tokens = int(tok)

        frags = m.get("fragments")
        if isinstance(frags, list) and frags:
            for fr in frags:
                if not isinstance(fr, dict):
                    continue
                ft = str(fr.get("type") or "").upper()
                if ft == "RESPONSE":
                    c = str(fr.get("content") or "")
                    if c:
                        response_parts.append(c)
                elif ft == "TEMPLATE_RESPONSE":
                    c = str(fr.get("content") or "").strip()
                    if c:
                        template_parts.append(c)
                elif ft == "THINK":
                    c = _trim_think(str(fr.get("content") or ""))
                    secs = float(fr.get("elapsed_secs") or 0)
                    if secs > 0:
                        total_think_secs += secs
                    if c:
                        lbl = f"想了 {max(1, round(secs))} 秒" if secs > 0 else "深度思考"
                        steps.append({
                            "id": f"think-{step_idx}",
                            "kind": "think",
                            "label": lbl,
                            "text": c,
                            "ok": True,
                        })
                        step_idx += 1
                elif ft == "TOOL_SEARCH":
                    queries = [str(q).strip() for q in (fr.get("queries") or []) if str(q).strip()]
                    results = fr.get("results") or []
                    for r in results:
                        if isinstance(r, dict):
                            add_source(str(r.get("url") or ""), str(r.get("title") or r.get("site_name") or ""))
                    q_lbl = queries[0][:40] if queries else "相关资料"
                    more = f" 等 {len(queries)} 项" if len(queries) > 1 else ""
                    steps.append({
                        "id": f"search-{step_idx}",
                        "kind": "web",
                        "label": f"上网搜了「{q_lbl}」{more}",
                        "ok": str(fr.get("status") or "").upper() != "FAILED",
                    })
                    step_idx += 1
                elif ft == "READ_LINK":
                    results = fr.get("results") or []
                    for r in results:
                        if isinstance(r, dict):
                            u = str(r.get("url") or "")
                            t = str(r.get("title") or _host(u) or "网页")
                            add_source(u, t)
                            steps.append({
                                "id": f"read-{step_idx}",
                                "kind": "web",
                                "label": f"读了网页 {t[:40]}",
                                "ok": True,
                            })
                            step_idx += 1
                elif ft == "TOOL_IMAGE_SEARCH":
                    steps.append({
                        "id": f"imgsearch-{step_idx}",
                        "kind": "web",
                        "label": "搜了相关图片",
                        "ok": str(fr.get("status") or "").upper() != "FAILED",
                    })
                    step_idx += 1
                elif ft == "CONTENT_RISK":
                    continue
        else:
            # 兼容 v1/v2: reasoning_content + content
            rc = _trim_think(str(m.get("reasoning_content") or ""))
            if rc:
                steps.append({
                    "id": f"think-{step_idx}",
                    "kind": "think",
                    "label": "深度思考",
                    "text": rc,
                    "ok": True,
                })
                step_idx += 1
            c = str(m.get("content") or "")
            if c:
                response_parts.append(c)

    final_text = "\n\n".join(p for p in response_parts if p).strip()
    if not final_text and template_parts:
        final_text = "\n\n".join(template_parts).strip()

    shown_sources = [
        {**source_list[n - 1], "host": _host(source_list[n - 1]["url"]), "cited": False}
        for n in turn_source_ns
    ]
    vela_status = "interrupted" if last_status in ("TIMEOUT", "INCOMPLETE") and not final_text else "done"
    return final_text, steps, shown_sources, vela_status, total_think_secs, max_tokens


def _parse_deepseek_session(raw: dict, *, fallback_id: str = "") -> _ParsedSession | None:
    if not isinstance(raw, dict):
        return None
    if isinstance(raw.get("messages"), list):
        chain = _linearize_v3_messages(raw)
    elif isinstance(raw.get("mapping"), dict):
        chain = _linearize_v1_mapping(raw)
    else:
        return None
    if not chain:
        return None

    now = time.time()
    created_at = _parse_ts(raw.get("inserted_at") or raw.get("created_at"), now)
    updated_at = _parse_ts(raw.get("updated_at"), created_at)
    if updated_at < created_at:
        updated_at = created_at

    import_id = str(raw.get("id") or fallback_id or "").strip()
    if not import_id:
        import_id = new_id()
    title = str(raw.get("title") or "").strip()[:80]
    pinned = bool(raw.get("pinned"))

    source_map: dict[str, dict] = {}
    source_list: list[dict] = []
    turns: list[dict] = []
    history: list[dict] = []
    image_tasks: list[_ImageTask] = []

    i = 0
    seq = 0
    n = len(chain)
    while i < n:
        m = chain[i]
        role = str(m.get("role") or "").upper()
        if not role:
            # v1/v2 某些结构没有 role，根据 fragment 推断
            frags = m.get("fragments") or []
            if any(isinstance(f, dict) and str(f.get("type") or "").upper() in ("REQUEST", "FILE") for f in frags):
                role = "USER"
            else:
                role = "ASSISTANT"

        if role == "USER":
            u_text, attach_label, img_refs = _extract_user_parts(m)
            started_at = _parse_ts(m.get("inserted_at") or m.get("created_at"), created_at)
            asst_msgs: list[dict] = []
            j = i + 1
            while j < n:
                nxt = chain[j]
                nr = str(nxt.get("role") or "").upper()
                if not nr:
                    nfrags = nxt.get("fragments") or []
                    nr = "USER" if any(isinstance(f, dict) and str(f.get("type") or "").upper() in ("REQUEST", "FILE") for f in nfrags) else "ASSISTANT"
                if nr == "USER":
                    break
                asst_msgs.append(nxt)
                j += 1

            tid = new_id()
            for img_i, (rel, fname, mime) in enumerate(img_refs, 1):
                image_tasks.append(_ImageTask(turn_id=tid, img_idx=img_i, rel_path=rel, mime=mime, file_name=fname))

            if asst_msgs:
                final_text, steps, shown_sources, status, think_secs, tokens = _extract_assistant_parts(
                    asst_msgs, source_map, source_list
                )
                ended_at = _parse_ts(asst_msgs[-1].get("inserted_at") or asst_msgs[-1].get("created_at"), started_at)
                if ended_at < started_at:
                    ended_at = started_at
                elapsed = max(think_secs, ended_at - started_at) if (ended_at - started_at) < 3600 else think_secs
            else:
                final_text, steps, shown_sources, status, elapsed, tokens = "", [], [], "interrupted", 0.0, 0
                ended_at = started_at

            if not u_text and not final_text and not img_refs:
                i = j
                continue

            display = {
                "text": final_text,
                "steps": steps,
                "files": [],
                "question": None,
                "error": "",
                "plan": None,
                "sources": shown_sources,
                "denied": None,
                "elapsed": round(elapsed, 1),
                "summary": _build_summary(steps, elapsed),
                "undoable": False,
                "usage": {"prompt": 0, "completion": tokens, "cached": 0},
            }
            turns.append({
                "id": tid,
                "seq": seq,
                "user_text": u_text,
                "attach_label": attach_label,
                "display": display,
                "status": status,
                "started_at": started_at,
                "ended_at": ended_at,
                "img_count": len(img_refs),
            })

            user_hist_content = u_text
            if img_refs:
                user_hist_content += (
                    f"\n\n[用户随这句话附带了 {len(img_refs)} 张导入的历史图片，历史消息里不保留图片本身]"
                )
            history.append({"role": "user", "content": user_hist_content, "vela_turn": tid})
            if final_text:
                history.append({"role": "assistant", "content": final_text})
            else:
                history.append({"role": "assistant", "content": "（原记录未产出回复）"})
            seq += 1
            i = j
        else:
            # 极罕见：开头直接是 ASSISTANT 消息
            tid = new_id()
            started_at = _parse_ts(m.get("inserted_at") or m.get("created_at"), created_at)
            final_text, steps, shown_sources, status, think_secs, tokens = _extract_assistant_parts(
                [m], source_map, source_list
            )
            if final_text:
                display = {
                    "text": final_text,
                    "steps": steps,
                    "files": [],
                    "question": None,
                    "error": "",
                    "plan": None,
                    "sources": shown_sources,
                    "denied": None,
                    "elapsed": round(think_secs, 1),
                    "summary": _build_summary(steps, think_secs),
                    "undoable": False,
                    "usage": {"prompt": 0, "completion": tokens, "cached": 0},
                }
                turns.append({
                    "id": tid,
                    "seq": seq,
                    "user_text": "（系统续接）",
                    "attach_label": "",
                    "display": display,
                    "status": status,
                    "started_at": started_at,
                    "ended_at": started_at,
                    "img_count": 0,
                })
                history.append({"role": "user", "content": "（系统续接）", "vela_turn": tid})
                history.append({"role": "assistant", "content": final_text})
                seq += 1
            i += 1

    if not turns:
        return None
    if not title:
        first_u = turns[0]["user_text"].replace("\n", " ").strip()
        title = first_u[:28] + ("…" if len(first_u) > 28 else "")

    return _ParsedSession(
        import_id=import_id,
        title=title,
        created_at=created_at,
        updated_at=updated_at,
        pinned=pinned,
        turns=turns,
        history=history,
        sources_meta=source_list[-MAX_SOURCES_PER_SESSION:],
        image_tasks=image_tasks,
    )


def _detect_bundle(reader: _BundleReader) -> tuple[str, str]:
    """识别导入包类型，返回 (fmt, label)。

    fmt:
      - 'deepseek_v3_bundle': 含 chat_sessions/*.json 的目录或 ZIP
      - 'deepseek_v1_bundle': 含 conversations.json 的目录或 ZIP
      - 'deepseek_single_json': 单个 JSON 文件（v3 单会话或 v1/v2 conversations.json）
    """
    if reader.kind == "json":
        return "deepseek_single_json", "DeepSeek JSON 文件"
    if reader.list_session_json_rels():
        manifest = reader.read_json("manifest.json") if reader.exists("manifest.json") else None
        ver = manifest.get("export_format_version") if isinstance(manifest, dict) else 3
        return "deepseek_v3_bundle", f"DeepSeek 网页版导出包（v{ver}）"
    if reader.exists("conversations.json"):
        return "deepseek_v1_bundle", "DeepSeek 网页版导出包（旧版）"
    raise ImportUserError("未识别为 DeepSeek 聊天记录导出包（需要包含 chat_sessions/ 或 conversations.json）")


def _load_single_json_sessions(path: Path) -> list[dict]:
    if path.stat().st_size > MAX_JSON_BYTES:
        raise ImportUserError("单个 JSON 文件超过 80MB 上限")
    try:
        data = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ImportUserError(f"JSON 文件解析失败：{e}") from None
    if isinstance(data, list):
        items = [x for x in data if isinstance(x, dict) and ("mapping" in x or "messages" in x)]
        if not items:
            raise ImportUserError("这个 JSON 文件里没有识别到 DeepSeek 对话结构")
        return items
    if isinstance(data, dict) and ("mapping" in data or "messages" in data):
        return [data]
    raise ImportUserError("未识别为 DeepSeek 对话 JSON（缺少 messages 或 mapping 字段）")


def _iter_raw_sessions(reader: _BundleReader, fmt: str) -> Iterator[tuple[str, dict]]:
    if fmt == "deepseek_v3_bundle":
        for rel in reader.list_session_json_rels():
            raw = reader.read_json(rel)
            if isinstance(raw, dict):
                yield Path(rel).stem, raw
    elif fmt == "deepseek_v1_bundle":
        data = reader.read_json("conversations.json")
        if isinstance(data, list):
            for idx, item in enumerate(data):
                if isinstance(item, dict):
                    yield str(item.get("id") or f"conv-{idx}"), item
        elif isinstance(data, dict):
            yield str(data.get("id") or "conv-0"), data
    elif fmt == "deepseek_single_json":
        for idx, item in enumerate(_load_single_json_sessions(reader.path)):
            yield str(item.get("id") or f"{reader.path.stem}-{idx}"), item


def preview_import(path_str: str, store: Store) -> dict:
    """快速预览导入包内容（DeepSeek v3 仅读索引 + 扫描附件，几十毫秒内完成）。"""
    path = Path(path_str).expanduser()
    t0 = time.monotonic()
    with _BundleReader(path) as reader:
        fmt, label = _detect_bundle(reader)
        existing = store.find_imported_sessions("deepseek")

        total_sessions = 0
        total_messages = 0
        duplicate_count = 0
        updatable_count = 0
        date_min: float | None = None
        date_max: float | None = None
        sample_titles: list[str] = []
        image_count = 0
        image_bytes = 0

        if fmt == "deepseek_v3_bundle":
            image_count, image_bytes = reader.scan_image_stats()
            idx_data = reader.read_json("chat_session_index.json") if reader.exists("chat_session_index.json") else None
            if isinstance(idx_data, list) and idx_data:
                for row in idx_data:
                    if not isinstance(row, dict):
                        continue
                    sid = str(row.get("id") or "").strip()
                    if not sid:
                        continue
                    total_sessions += 1
                    total_messages += int(row.get("message_count") or 0)
                    ts_in = _parse_ts(row.get("inserted_at"), 0.0)
                    ts_up = _parse_ts(row.get("updated_at"), ts_in)
                    if ts_in > 0:
                        date_min = ts_in if date_min is None else min(date_min, ts_in)
                    if ts_up > 0:
                        date_max = ts_up if date_max is None else max(date_max, ts_up)
                    title = str(row.get("title") or "").strip()
                    if title and len(sample_titles) < 5:
                        sample_titles.append(title)
                    ex = existing.get(sid)
                    if ex:
                        duplicate_count += 1
                        if ts_up > ex["import_updated_at"] + 1.0:
                            updatable_count += 1
            else:
                for fallback_id, raw in _iter_raw_sessions(reader, fmt):
                    sid = str(raw.get("id") or fallback_id)
                    total_sessions += 1
                    total_messages += len(raw.get("messages") or [])
                    ts_in = _parse_ts(raw.get("inserted_at"), 0.0)
                    ts_up = _parse_ts(raw.get("updated_at"), ts_in)
                    if ts_in > 0:
                        date_min = ts_in if date_min is None else min(date_min, ts_in)
                    if ts_up > 0:
                        date_max = ts_up if date_max is None else max(date_max, ts_up)
                    title = str(raw.get("title") or "").strip()
                    if title and len(sample_titles) < 5:
                        sample_titles.append(title)
                    ex = existing.get(sid)
                    if ex:
                        duplicate_count += 1
                        if ts_up > ex["import_updated_at"] + 1.0:
                            updatable_count += 1
        else:
            for fallback_id, raw in _iter_raw_sessions(reader, fmt):
                sid = str(raw.get("id") or fallback_id)
                total_sessions += 1
                msgs = raw.get("messages")
                if isinstance(msgs, list):
                    total_messages += len(msgs)
                elif isinstance(raw.get("mapping"), dict):
                    total_messages += sum(
                        1 for n in raw["mapping"].values()
                        if isinstance(n, dict) and isinstance(n.get("message"), dict)
                    )
                ts_in = _parse_ts(raw.get("inserted_at") or raw.get("created_at"), 0.0)
                ts_up = _parse_ts(raw.get("updated_at"), ts_in)
                if ts_in > 0:
                    date_min = ts_in if date_min is None else min(date_min, ts_in)
                if ts_up > 0:
                    date_max = ts_up if date_max is None else max(date_max, ts_up)
                title = str(raw.get("title") or "").strip()
                if title and len(sample_titles) < 5:
                    sample_titles.append(title)
                ex = existing.get(sid)
                if ex:
                    duplicate_count += 1
                    if ts_up > ex["import_updated_at"] + 1.0:
                        updatable_count += 1

        if total_sessions == 0:
            raise ImportUserError("这个导出包里没有找到任何可导入的对话")

        return {
            "source": "deepseek",
            "format": fmt,
            "format_label": label,
            "path": str(path),
            "name": path.name,
            "total_sessions": total_sessions,
            "total_messages": total_messages,
            "new_sessions": max(0, total_sessions - duplicate_count),
            "duplicate_count": duplicate_count,
            "updatable_count": updatable_count,
            "image_count": image_count,
            "image_bytes": image_bytes,
            "date_min": date_min,
            "date_max": date_max,
            "sample_titles": sample_titles,
            "scan_ms": round((time.monotonic() - t0) * 1000, 1),
        }


def run_import(
    *,
    path_str: str,
    store: Store,
    data_dir: Path,
    mode: str = "talk",
    archived: bool = False,
    import_images: bool = True,
    duplicate_policy: str = "skip",
    auto_allow: int = 0,
    on_progress: Callable[[dict], None] | None = None,
) -> dict:
    """执行导入：流式解析 + 并行图片压缩 + 分批单事务写入。"""
    t0 = time.monotonic()
    target_mode = mode if mode in ("talk", "chat") else "talk"
    dup_policy = duplicate_policy if duplicate_policy in ("skip", "update_newer") else "skip"
    archive_ts = time.time() if archived else 0.0

    def emit(phase: str, done: int, total: int, message: str) -> None:
        if on_progress:
            on_progress({"type": "progress", "phase": phase, "done": done, "total": total, "message": message})

    path = Path(path_str).expanduser()
    with _BundleReader(path) as reader:
        fmt, label = _detect_bundle(reader)
        emit("scanning", 0, 0, "正在核对已有对话…")
        existing = store.find_imported_sessions("deepseek")

        if fmt == "deepseek_v3_bundle":
            rels = reader.list_session_json_rels()
            total_est = len(rels)
        else:
            total_est = 0

        imported = 0
        updated = 0
        skipped = 0
        failed = 0
        total_turns = 0
        images_saved = 0
        images_failed = 0
        errors: list[str] = []

        parsed_list: list[tuple[_ParsedSession, str | None]] = []  # (parsed, old_vela_sid_to_replace)
        all_img_tasks: list[_ImageTask] = []

        processed = 0
        last_emit = 0.0
        for fallback_id, raw in _iter_raw_sessions(reader, fmt):
            processed += 1
            try:
                raw_id = str(raw.get("id") or fallback_id).strip()
                raw_up = _parse_ts(raw.get("updated_at"), _parse_ts(raw.get("inserted_at") or raw.get("created_at"), 0.0))
                ex = existing.get(raw_id)
                replace_sid: str | None = None
                if ex:
                    if dup_policy == "update_newer" and raw_up > ex["import_updated_at"] + 1.0:
                        replace_sid = ex["id"]
                    else:
                        skipped += 1
                        continue
                parsed = _parse_deepseek_session(raw, fallback_id=fallback_id)
                if not parsed:
                    skipped += 1
                    continue
                parsed_list.append((parsed, replace_sid))
                if import_images and parsed.image_tasks:
                    all_img_tasks.extend(parsed.image_tasks)
            except Exception as e:  # noqa: BLE001
                failed += 1
                if len(errors) < 10:
                    errors.append(f"{fallback_id}: {e}")

            now_m = time.monotonic()
            if total_est and (processed == total_est or now_m - last_emit >= 0.12):
                emit("parsing", processed, total_est, f"正在解析对话 {processed}/{total_est}…")
                last_emit = now_m

        # 阶段 2：并行压缩并写入图片附件（有界并发，避免 75MB+ 原图全塞进内存）
        if import_images and all_img_tasks:
            total_imgs = len(all_img_tasks)
            emit("images", 0, total_imgs, f"正在压缩导入图片 0/{total_imgs}…")
            workers = min(6, max(2, (os.cpu_count() or 4)))
            max_pending = workers * 2
            pending: set[concurrent.futures.Future] = set()
            done_imgs = 0
            pasted_root = Path(os.path.abspath(data_dir / "pasted"))

            def drain_one(futures_set: set[concurrent.futures.Future]) -> None:
                nonlocal done_imgs, images_saved, images_failed
                done_set, _ = concurrent.futures.wait(futures_set, return_when=concurrent.futures.FIRST_COMPLETED)
                for fut in done_set:
                    futures_set.discard(fut)
                    done_imgs += 1
                    try:
                        fut.result()
                        images_saved += 1
                    except Exception as e:  # noqa: BLE001
                        images_failed += 1
                        if len(errors) < 10:
                            errors.append(f"图片导入失败: {e}")
                emit("images", done_imgs, total_imgs, f"正在压缩导入图片 {done_imgs}/{total_imgs}…")

            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                for task in all_img_tasks:
                    raw_img = reader.read_bytes(task.rel_path, max_bytes=MAX_IMAGE_BYTES)
                    if not raw_img:
                        done_imgs += 1
                        images_failed += 1
                        continue
                    dst_dir = pasted_root / task.turn_id
                    fut = pool.submit(_save_normalized_image, raw_img, task.mime, dst_dir, task.img_idx)
                    pending.add(fut)
                    if len(pending) >= max_pending:
                        drain_one(pending)
                while pending:
                    drain_one(pending)

        # 阶段 3：在锁外预计算 JSON 序列化与 FTS 切词，再分批单事务写入 SQLite
        total_write = len(parsed_list)
        if total_write:
            emit("writing", 0, total_write, f"正在写入本地数据库与搜索索引 0/{total_write}…")
        written = 0
        old_turn_ids_to_clean: list[str] = []

        for start in range(0, total_write, DB_BATCH_SIZE):
            chunk = parsed_list[start : start + DB_BATCH_SIZE]
            batch_items: list[dict] = []
            replace_ids: list[str] = []
            for parsed, replace_sid in chunk:
                sid = new_id()
                if replace_sid:
                    replace_ids.append(replace_sid)
                    updated += 1
                else:
                    imported += 1

                meta: dict[str, Any] = {
                    "import_source": "deepseek",
                    "import_id": parsed.import_id,
                    "import_updated_at": parsed.updated_at,
                }
                if parsed.sources_meta:
                    meta["sources"] = parsed.sources_meta

                turn_recs: list[dict] = []
                for t in parsed.turns:
                    d = t["display"]
                    turn_recs.append({
                        "id": t["id"],
                        "seq": t["seq"],
                        "user_text": t["user_text"],
                        "attach_label": t["attach_label"],
                        "display_json": json.dumps(d, ensure_ascii=False),
                        "changes_json": "{}",
                        "status": t["status"],
                        "started_at": t["started_at"],
                        "ended_at": t["ended_at"],
                        "fts_body": index_text(t["user_text"], d.get("text") or ""),
                    })
                    total_turns += 1

                batch_items.append({
                    "id": sid,
                    "title": parsed.title,
                    "mode": target_mode,
                    "scope_json": "{}",
                    "history_json": json.dumps(parsed.history, ensure_ascii=False),
                    "auto_allow": auto_allow,
                    "meta_json": json.dumps(meta, ensure_ascii=False),
                    "pinned_at": (parsed.updated_at if parsed.pinned and not archived else 0.0),
                    "archived_at": archive_ts,
                    "group_id": "",
                    "created_at": parsed.created_at,
                    "updated_at": parsed.updated_at,
                    "turns": turn_recs,
                })

            if replace_ids:
                old_turn_ids_to_clean.extend(store.list_turn_ids_for_sessions(replace_ids))
            store.import_sessions_batch(batch_items, replace_ids=replace_ids or None)
            written += len(chunk)
            emit("writing", written, total_write, f"正在写入本地数据库与搜索索引 {written}/{total_write}…")

        # 清理被增量覆盖的旧轮次图片目录
        if old_turn_ids_to_clean:
            pasted_root = data_dir / "pasted"
            for old_tid in old_turn_ids_to_clean:
                shutil.rmtree(pasted_root / old_tid, ignore_errors=True)

        result = {
            "ok": True,
            "source": "deepseek",
            "format_label": label,
            "mode": target_mode,
            "archived": archived,
            "imported": imported,
            "updated": updated,
            "skipped": skipped,
            "failed": failed,
            "turns": total_turns,
            "images": images_saved,
            "images_failed": images_failed,
            "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
            "errors": errors,
        }
        emit("done", total_write, total_write, "导入完成")
        return result
