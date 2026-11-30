"""本机回环 HTTP + SSE。只听 127.0.0.1，每个请求带外壳启动时生成的令牌。"""

from __future__ import annotations

import asyncio
from collections import deque
import dataclasses
import datetime as dt
import json
import os
import re
import secrets
import time
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

from . import agent, agent_home, gitinfo, holidays, importers, page_server, panel, pasted, prompts, routines, support_export, talk_memory
from . import watch as watch_mod
from .browser import BrowserService
from .desktop import make_desktop
from .page_check import PageChecker
from .processes import ProcessManager
from .changes import TurnChanges, undo
from .config import BUILTIN_ID, ConfigStore, ModelConfig, Prefs
from .llm import LLM
from . import scope as scope_mod
from .scope import Scope
from . import repos as repos_mod
from .store import PERMS, Store
from .turns import Busy, TurnManager


class TurnIn(BaseModel):
    text: str
    images: list[str] = []  # 输入框里粘贴的图片（data URL）
    web_search: bool | None = None  # 对话模式：本轮是否联网搜索（None = 跟随 prefs.talk_web）


class HandoffIn(BaseModel):
    target_mode: str  # chat | code
    folder: str = ""  # 转代码模式时必传：目标项目文件夹
    writable_repos: list[str] | None = None


class PersonaIn(BaseModel):
    name: str
    prompt: str
    share_profile: bool = True
    activate: bool = True


class ScopeIn(BaseModel):
    add: list[str] = []
    remove: list[str] = []


class ConfirmIn(BaseModel):
    id: str
    allow: bool
    remember: bool = False


class NoteIn(BaseModel):
    text: str


class SessionIn(BaseModel):
    mode: str = "chat"
    folder: str = ""  # 代码模式：先打开一个文件夹
    writable_repos: list[str] | None = None  # 文件夹里有多个仓库时，这次要改的那几个；其余只读（见 repos.py）
    group_id: str = ""  # 通用模式：放进某个分组
    incognito: bool = False  # 对话模式：无痕临时对话（不读不写记忆、不进历史检索）


class BatchSessionIn(BaseModel):
    ids: list[str]
    action: str  # pin | unpin | archive | unarchive | delete | group
    group_id: str = ""  # action == 'group' 时：目标分组 id，空串 = 移出分组


class GroupIn(BaseModel):
    name: str


class ViewIn(BaseModel):
    path: str
    base: str = ""  # path 是相对路径时（回复里写的 `prototype/登录.html`）相对哪个文件夹
    session_id: str = ""  # 聊天模式没打开文件夹时，从当前对话关联的文件里反查
    hints: list[str] = []  # 点击位置的上下文目录提示（如同行里的 `app/dist/installer/`）


class FolderIn(BaseModel):
    path: str
    writable: list[str] | None = None  # 只在 PUT /api/folders/writable 用


class ReposIn(BaseModel):
    writable: list[str] | None = None  # 整体重设
    add: list[str] = []  # 在现有基础上开成可改（计划卡「按计划执行」用）


class CommitIn(BaseModel):
    message: str


class RewindIn(BaseModel):
    turn_id: str
    undo_files: bool = True


class ProjectIn(BaseModel):
    name: str
    parent: str = ""  # 空 = 默认的「轻舟项目」文件夹


_BAD_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_SEARCH_SKIP = frozenset({
    ".git", "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".tox", ".cache", ".next", ".nuxt", ".idea", ".vscode",
})


def _find_in_roots(
    roots: list[Path],
    norm_rel: str,
    *,
    max_depth: int = 8,
    max_dirs: int = 4000,
    timeout_s: float = 0.3,
) -> Path | None:
    """在已打开文件夹内做有界广度优先查找，兜底匹配回复里写的裸文件名或部分子路径。"""
    is_bare = "/" not in norm_rel
    norm_lower = norm_rel.lower()
    q: deque[tuple[Path, int]] = deque()
    seen_roots: set[Path] = set()
    for r in roots:
        if r not in seen_roots and r.is_dir():
            seen_roots.add(r)
            q.append((r, 0))
    if not q:
        return None
    deadline = time.monotonic() + timeout_s
    visited = 0
    ci_hit: Path | None = None
    while q and visited < max_dirs and time.monotonic() < deadline:
        d, depth = q.popleft()
        visited += 1
        try:
            with os.scandir(d) as it:
                entries = list(it)
        except OSError:
            continue
        if is_bare:
            for e in entries:
                if e.name == norm_rel:
                    return Path(e.path)
                if ci_hit is None and e.name.lower() == norm_lower:
                    ci_hit = Path(e.path)
        else:
            cand = d / norm_rel
            if cand.exists():
                return cand
        if depth < max_depth:
            for e in entries:
                if e.name in _SEARCH_SKIP:
                    continue
                try:
                    if e.is_dir(follow_symlinks=False):
                        q.append((Path(e.path), depth + 1))
                except OSError:
                    continue
    return ci_hit


def projects_root() -> Path:
    env = os.environ.get("VELA_PROJECTS_ROOT")  # 自动化测试用，不往真的用户目录里建
    return Path(env) if env else Path.home() / "轻舟项目"


class ExportIn(BaseModel):
    out: str  # 外壳的保存对话框选的 zip 路径
    session_id: str = ""  # 空 = 最近 days 天的全部对话
    days: int = 7
    app_version: str = ""


class ImportPreviewIn(BaseModel):
    path: str


class ImportRunIn(BaseModel):
    path: str
    mode: str = "talk"  # talk | chat
    archived: bool = False
    import_images: bool = True
    duplicate_policy: str = "skip"  # skip | update_newer


class RoutinePatch(BaseModel):
    enabled: bool


class KnowledgeIn(BaseModel):
    title: str
    content: str
    keywords: str = ""
    scope: str = ""
    kind: str = ""
    importance: int | None = None


class KnowledgePatch(BaseModel):
    importance: int | None = None
    kind: str | None = None


# 起了就不管的后台活（新对话起标题）：asyncio 只弱引用 task，不攥着会被中途回收
_bg_tasks: set[asyncio.Task] = set()


def _attach_label(scope: Scope) -> str:
    n_dirs, n_files = len(scope.folders), len(scope.files)
    if n_dirs == 1 and not n_files:
        return scope.folders[0].name
    if n_files == 1 and not n_dirs:
        return scope.files[0].name
    parts = []
    if n_dirs:
        parts.append(f"{n_dirs} 个文件夹")
    if n_files:
        parts.append(f"{n_files} 个文件")
    return "、".join(parts)


async def _try_model(cfg) -> tuple[bool, str]:
    llm = LLM(dataclasses.replace(cfg, thinking="off"))  # 只是试连通，不用等它想
    try:
        async for kind, _ in llm.stream([{"role": "user", "content": "回复「好」一个字"}], None):
            if kind == "done":
                break
        return True, ""
    except Exception as e:  # noqa: BLE001
        return False, str(e)
    finally:
        await llm.close()


async def _test_model(cfg) -> dict:
    if not cfg.configured:
        return {"ok": False, "message": "服务地址和模型名都要填。"}
    ok, msg = await _try_model(cfg)
    if ok:
        return {"ok": True, "message": f"连上了：{cfg.model}"}
    # 没连上：先替用户试两件最常见的抄错——地址末尾少了 /v1、模型名和服务上的对不上
    # 也替用户跟一次跳转：写成 http:// 的服务常常把人跳到 https://，而发消息的请求不跟跳转
    models, base = await _list_models(cfg, cfg.base_url)
    if models is None and not base.endswith("/v1"):
        models, alt = await _list_models(cfg, base + "/v1")
        if models is not None:
            base = alt
    if models is not None and base != cfg.base_url:
        fixed = "补上了 /v1" if base.endswith("/v1") and not cfg.base_url.endswith("/v1") else "改成了服务实际用的地址"
        cfg = dataclasses.replace(cfg, base_url=base)
        ok, msg = await _try_model(cfg)
        if ok:
            return {"ok": True, "message": f"连上了：{cfg.model}（地址{fixed}）", "base_url": base}
    if models and cfg.model not in models:
        return {"ok": False, "message": f"服务上没有叫「{cfg.model}」的模型，从下面选一个：", "models": models[:30],
                "base_url": None if cfg.builtin else cfg.base_url}
    return {"ok": False, "message": msg, "base_url": None if cfg.builtin else cfg.base_url}


async def _list_models(cfg, base: str) -> tuple[list[str] | None, str]:
    """服务上有哪些模型（OpenAI 兼容的 GET /models），以及实际答话的地址（http 被跳到 https 时是跳过去的那个）。
    地址不对、被拒、不支持时模型清单是 None。"""
    try:
        async with httpx.AsyncClient(trust_env=False, proxy=cfg.proxy or None, timeout=8, follow_redirects=True) as c:
            r = await c.get(base.rstrip("/") + "/models", headers={"Authorization": f"Bearer {cfg.api_key or 'none'}"})
        final = str(r.url).rstrip("/")
        final = final[: -len("/models")] if final.endswith("/models") else base
        if r.status_code != 200:
            return None, final
        data = r.json().get("data")
        ids = [m["id"] for m in data if isinstance(m, dict) and isinstance(m.get("id"), str)] if isinstance(data, list) else None
        return ids, final
    except Exception:  # noqa: BLE001
        return None, base


def create_app(data_dir: Path, token: str, preset: Path | None = None) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    store = Store(data_dir / "vela.db")
    store.mark_interrupted()
    repos_mod.backfill_folders(store)
    cfg_store = ConfigStore(data_dir, preset)
    prefs = Prefs(data_dir)

    def turn_cfg(cfg, mode: str):
        """轮次用的模型配置：思考强度按模式选的走，对话模式未开思考时按当前语气/角色隐式映射温度。"""
        p = prefs.get()
        key = "think_code" if mode == "code" else ("think_talk" if mode == "talk" else "think_chat")
        think = p[key]
        temp = cfg.temperature
        if mode == "talk" and think == "off" and temp is None:
            has_per = bool(p.get("talk_persona") and store.persona_get(p["talk_persona"]))
            temp = prompts.talk_temperature(p.get("talk_tone", "natural"), has_persona=has_per)
        return dataclasses.replace(cfg, thinking=think, temperature=temp)
    turns = TurnManager()
    browser = BrowserService(data_dir / "browser_profile")  # 用到时才打开浏览器窗口
    procs = ProcessManager()  # 代码模式的后台程序（开发服务器）
    pages = PageChecker(browser)  # 代码模式打开本机页面检查（没有 Chrome / Edge 时借应用里的浏览器窗格）
    desktop = make_desktop()  # 只在 Windows 上有（开发时 VELA_DESKTOP_PAGE 用一个网页假装窗口）
    feed: set[asyncio.Queue] = set()  # 不属于哪个对话的事（例行任务到点开始了）：界面开着一条 /api/feed 听

    def broadcast(ev: dict) -> None:
        for q in list(feed):
            q.put_nowait(ev)

    async def start_routine(r: dict) -> tuple[str, str] | None:
        """到点（或用户点了「现在做一次」）：开一个普通的聊天对话，带上设的时候的文件范围，按「自动」确认方式跑。"""
        cfg = cfg_store.load()
        if not cfg.configured:
            raise RuntimeError("还没连上单位的模型服务")
        now = dt.datetime.now()
        sess = store.create_session("chat")
        sid = sess["id"]
        scope = Scope.from_json(r["scope"])
        store.update_session(sid, title=f"{r['title']} · {now.month}-{now.day}", scope=scope.to_json(),
                             auto_allow=PERMS.index("auto"), meta={"routine": r["id"]})
        text = r["instruction"]
        t = store.create_turn(sid, text, _attach_label(scope) if not scope.empty else "")

        async def run(ctl):
            llm = LLM(turn_cfg(cfg, "chat"))  # 例行任务开的是聊天对话
            if hasattr(llm, "set_cancel"):
                llm.set_cancel(ctl.cancel)
            try:
                # 桌面软件照给：第一次动鼠标键盘的卡片带 always，「自动」档也等人点「开始」（desktop/tools.py 的 _first_card）
                await agent.run_turn(llm=llm, store=store, session_id=sid, turn_id=t["id"], user_text=text, ctl=ctl,
                                     data_dir=data_dir, vision=cfg.vision, browser=browser, procs=procs, pages=pages,
                                     desktop=desktop, context_window=cfg.context_window, max_parallel=cfg.max_parallel,
                                     explore_mode=prefs.get()["explore"], routine=r)
            finally:
                await llm.close()
                scheduler.finished(r["id"], sid, store.get_turn(t["id"]))
                broadcast({"type": "routine_done", "routine_id": r["id"], "session_id": sid})

        turns.start(t["id"], sid, run)
        broadcast({"type": "routine_started", "routine_id": r["id"], "session_id": sid, "turn_id": t["id"],
                   "title": store.get_session(sid)["title"], "quiet": r["runs"] >= routines.TRIAL_RUNS})
        return sid, t["id"]

    holidays.configure(data_dir)  # 单位 IT 放在数据目录里的节假日表优先
    scheduler = routines.Scheduler(store, start_routine, on_event=broadcast)

    @app.on_event("startup")
    async def _startup():
        if os.environ.get("VELA_NO_SCHEDULER") != "1":  # 测试里不让它自己到点跑
            scheduler.launch()

    app.state.procs = procs

    @app.on_event("shutdown")
    async def _shutdown():
        if scheduler.task:
            scheduler.task.cancel()
        for ts in turns.all_running():
            if ts.ctl:
                ts.ctl.cancel.set()
        procs.shutdown()
        page_server.SERVER.close()
        await asyncio.to_thread(pages.close)
        await asyncio.to_thread(browser.close)
        if desktop:
            await asyncio.to_thread(desktop.close)

    @app.middleware("http")
    async def auth(request: Request, call_next):
        got = request.headers.get("x-vela-token") or request.query_params.get("token") or ""
        if not secrets.compare_digest(got, token):
            return JSONResponse({"detail": "unauthorized"}, status_code=401)
        return await call_next(request)

    def _session(sid: str) -> dict:
        s = store.get_session(sid)
        if not s:
            raise HTTPException(404, "对话不存在")
        return s

    @app.get("/api/health")
    async def health():
        return {"ok": True}

    # ---- 配置 ----
    @app.get("/api/config")
    async def get_config():
        return cfg_store.load().public()

    @app.put("/api/config")
    async def put_config(body: dict):
        return cfg_store.save(body).public()

    @app.get("/api/prefs")
    async def get_prefs():
        return prefs.get()

    @app.put("/api/prefs")
    async def put_prefs(body: dict):
        return prefs.save(body)

    # ---- 对话模式：内置语气 + 自定义角色预设 ----
    def _talk_presets_payload() -> dict:
        p = prefs.get()
        personas = store.persona_list()
        active_pid = p.get("talk_persona") or ""
        if active_pid and not any(x["id"] == active_pid for x in personas):
            active_pid = ""
            prefs.save({"talk_persona": ""})
        tones = [{"id": k, "name": v["name"], "desc": v["desc"]} for k, v in prompts.TALK_TONES.items()]
        return {"tones": tones, "personas": personas, "active_tone": p["talk_tone"], "active_persona": active_pid}

    def _clean_persona(body: PersonaIn) -> tuple[str, str]:
        name = (body.name or "").strip()
        prompt = (body.prompt or "").strip()
        if not name:
            raise HTTPException(400, "给这个角色起个名字")
        if len(name) > 30:
            raise HTTPException(400, "角色名太长（最多 30 个字）")
        if not prompt:
            raise HTTPException(400, "写一段角色设定或说话要求")
        if len(prompt) > 4000:
            raise HTTPException(400, "角色设定太长（最多 4000 字）")
        return name, prompt

    @app.get("/api/talk/presets")
    async def get_talk_presets():
        return _talk_presets_payload()

    @app.post("/api/talk/personas")
    async def create_talk_persona(body: PersonaIn):
        name, prompt = _clean_persona(body)
        it = store.persona_create(name, prompt, share_profile=body.share_profile)
        if body.activate:
            prefs.save({"talk_persona": it["id"]})
        return {"item": it, **_talk_presets_payload()}

    @app.put("/api/talk/personas/{pid}")
    async def update_talk_persona(pid: str, body: PersonaIn):
        name, prompt = _clean_persona(body)
        it = store.persona_update(pid, name, prompt, share_profile=body.share_profile)
        if not it:
            raise HTTPException(404, "这个角色预设不在了")
        return {"item": it, **_talk_presets_payload()}

    @app.delete("/api/talk/personas/{pid}")
    async def delete_talk_persona(pid: str):
        if not store.persona_delete(pid):
            raise HTTPException(404, "这个角色预设不在了")
        if prefs.get().get("talk_persona") == pid:
            prefs.save({"talk_persona": ""})
        return {"ok": True, **_talk_presets_payload()}

    @app.post("/api/config/test")
    async def test_config():
        cfg = cfg_store.load()
        r = await _test_model(cfg)
        if r.get("base_url") and r["base_url"] != cfg.base_url and not cfg.builtin:
            cfg_store.update(cfg.id, {"base_url": r["base_url"]})
        return r

    # ---- 模型列表：可选预置模型 + 用户添加的模型服务，点选用哪个（config.ConfigStore） ----
    @app.get("/api/models")
    async def list_models():
        return cfg_store.listing()

    @app.post("/api/models")
    async def add_model(body: dict):
        try:
            mid = cfg_store.add(body, activate=body.get("activate", True) is not False)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return {"id": mid, **cfg_store.listing()}

    @app.put("/api/models/active")
    async def use_model(body: dict):
        if not cfg_store.activate(str(body.get("id") or "")):
            raise HTTPException(404, "没有这个模型")
        return cfg_store.listing()

    @app.put("/api/models/{mid}")
    async def edit_model(mid: str, body: dict):
        if mid == BUILTIN_ID:
            raise HTTPException(400, "预置的模型不能改")
        if not cfg_store.update(mid, body):
            raise HTTPException(404, "没有这个模型")
        return cfg_store.listing()

    @app.delete("/api/models/{mid}")
    async def delete_model(mid: str):
        if mid == BUILTIN_ID:
            raise HTTPException(400, "预置的模型不能删")
        if not cfg_store.remove(mid):
            raise HTTPException(404, "没有这个模型")
        return cfg_store.listing()

    @app.post("/api/models/test")
    async def test_model(body: dict):
        """试连：id 指已存的那个；带了地址 / 模型名 / 密钥就用填的（还没保存的表单）。不改存的东西，
        把补好的地址交回界面，用户点保存才算数。"""
        mid = str(body.get("id") or "")
        base = cfg_store.get(mid) if mid else None
        if mid and not base:
            raise HTTPException(404, "没有这个模型")
        cfg = base or ModelConfig()
        if not (base and base.builtin):
            patch = ConfigStore._clean(body)
            cfg = dataclasses.replace(cfg, **{k: v for k, v in patch.items() if k != "name"})
        return await _test_model(cfg)

    # ---- 对话 ----
    @app.get("/api/sessions")
    async def list_sessions(
        q: str = "", mode: str = "chat", archived: str = "active",
        limit: int = 500, offset: int = 0,
    ):
        arch = archived if archived in ("active", "only", "all") else "active"
        if q.strip():
            rows = store.search(q, mode, limit=max(1, min(limit, 200)), archived=arch)
        else:
            rows = store.list_sessions(mode, archived=arch, limit=limit, offset=offset)
        running = {t.session_id for t in turns.all_running()}
        for r in rows:
            r["running"] = r["id"] in running
        return rows

    @app.get("/api/sessions/counts")
    async def session_counts(mode: str = "chat"):
        return store.session_counts(mode)

    # ---- 通用模式的会话分组 ----
    def _clean_group_name(raw: str) -> str:
        name = str(raw or "").strip()
        if not name:
            raise HTTPException(400, "分组名称不能为空")
        if len(name) > 40:
            raise HTTPException(400, "分组名称太长（最多 40 个字）")
        return name

    @app.get("/api/session-groups")
    async def list_groups():
        return store.group_list()

    @app.post("/api/session-groups")
    async def create_group(body: GroupIn):
        name = _clean_group_name(body.name)
        if store.group_find_by_name(name):
            raise HTTPException(409, f"已经有叫「{name}」的分组了")
        return store.group_create(name)

    @app.patch("/api/session-groups/{gid}")
    async def rename_group(gid: str, body: GroupIn):
        cur = store.group_get(gid)
        if not cur:
            raise HTTPException(404, "分组不存在")
        name = _clean_group_name(body.name)
        dup = store.group_find_by_name(name)
        if dup and dup["id"] != gid:
            raise HTTPException(409, f"已经有叫「{name}」的分组了")
        return store.group_rename(gid, name)

    @app.delete("/api/session-groups/{gid}")
    async def delete_group(gid: str):
        if not store.group_delete(gid):
            raise HTTPException(404, "分组不存在")
        return {"ok": True}

    @app.post("/api/sessions/batch")
    async def batch_sessions(body: BatchSessionIn):
        action = body.action
        if action not in ("pin", "unpin", "archive", "unarchive", "delete", "group"):
            raise HTTPException(400, "不支持的批量操作")
        target_gid = ""
        if action == "group":
            target_gid = str(body.group_id or "").strip()
            if target_gid and not store.group_get(target_gid):
                raise HTTPException(404, "分组不存在")
        now = time.time()
        affected = 0
        skipped_running: list[str] = []
        seen: set[str] = set()
        for sid in body.ids:
            if not sid or sid in seen:
                continue
            seen.add(sid)
            s = store.get_session(sid)
            if not s:
                continue
            if action == "group" and s["mode"] != "chat":
                continue
            if action in ("archive", "delete") and turns.running_for(sid):
                skipped_running.append(sid)
                continue
            if action == "pin":
                store.update_session(sid, touch=False, pinned_at=s["pinned_at"] or now, archived_at=0)
            elif action == "unpin":
                store.update_session(sid, touch=False, pinned_at=0)
            elif action == "archive":
                procs.stop_session(sid)
                store.update_session(sid, touch=False, archived_at=s["archived_at"] or now, pinned_at=0)
            elif action == "unarchive":
                store.update_session(sid, touch=False, archived_at=0)
            elif action == "delete":
                procs.stop_session(sid)
                store.delete_session(sid)
            elif action == "group":
                store.update_session(sid, touch=False, group_id=target_gid)
            affected += 1
        return {"ok": True, "affected": affected, "skipped_running": skipped_running}

    @app.post("/api/sessions")
    async def create_session(body: SessionIn | None = None):
        body = body or SessionIn()
        mode = body.mode if body.mode in ("talk", "chat", "code") else "chat"
        if mode == "code":
            folder = Path(body.folder).expanduser() if body.folder else None
            if not folder or not folder.is_dir():
                raise HTTPException(400, "先选一个文件夹")
        s = store.create_session(mode)
        init_upd: dict = {"auto_allow": PERMS.index(prefs.get()["perm"])}  # 上次在选择器里选的
        if mode == "chat" and body.group_id:
            gid = body.group_id.strip()
            if gid and store.group_get(gid):
                init_upd["group_id"] = gid
        if mode == "talk" and body.incognito:
            init_upd["meta"] = {"incognito": True}
        store.update_session(s["id"], **init_upd)
        s = store.get_session(s["id"])
        if mode == "code":
            scope = Scope()
            scope.add(str(folder))
            key = str(scope.folders[0])
            saved = store.folder_get(key)
            # 这次勾了就记到文件夹上；没带勾选就沿用文件夹上次的
            writable = body.writable_repos if body.writable_repos is not None else (saved or {}).get("writable")
            repos_mod.set_writable(scope, writable)
            store.folder_touch(key)
            if body.writable_repos is not None:
                store.folder_set_writable(key, body.writable_repos)
            store.update_session(s["id"], scope=scope.to_json())
            s = store.get_session(s["id"])
        return {k: v for k, v in s.items() if k != "history"}

    @app.get("/api/sessions/{sid}")
    async def get_session(sid: str):
        s = _session(sid)
        running = turns.running_for(sid)
        repos = repos_mod.summary(Scope.from_json(s["scope"])) if s["mode"] == "code" else []
        return {"id": s["id"], "title": s["title"], "mode": s["mode"], "scope": s["scope"], "meta": s["meta"],
                "pinned_at": s["pinned_at"], "archived_at": s["archived_at"], "group_id": s["group_id"],
                "repos": repos if len(repos) >= 2 else [],
                "perm": s["perm"],
                "turns": [{**t, "images": len(pasted.list_for(data_dir, t["id"]))} for t in store.list_turns(sid)],
                "running": {"turn_id": running.id, "waiting": running.waiting} if running else None}

    @app.patch("/api/sessions/{sid}")
    async def patch_session(sid: str, body: dict):
        s = _session(sid)
        fields: dict = {}
        if "title" in body:
            fields["title"] = str(body["title"])
        perm = body.get("perm")
        if perm is not None:
            if perm not in PERMS:
                raise HTTPException(400, "不认识的确认方式")
            fields["auto_allow"] = PERMS.index(perm)
            prefs.save({"perm": perm})  # 新对话默认用上次选的
            running = turns.running_for(sid)
            if running:  # 正在跑的这一轮下一次过闸就按新的；收尾落盘时也存的是它
                running.ctl.perm = perm
        if "archived" in body:
            want_arch = bool(body["archived"])
            if want_arch:
                if turns.running_for(sid):
                    raise HTTPException(409, "这个对话还在进行，先停下再归档")
                procs.stop_session(sid)
                fields["archived_at"] = s["archived_at"] or time.time()
                fields["pinned_at"] = 0  # 归档后自动取消置顶
            else:
                fields["archived_at"] = 0
        if "pinned" in body and not (body.get("archived") is True):
            want_pin = bool(body["pinned"])
            if want_pin:
                fields["pinned_at"] = s["pinned_at"] or time.time()
                if s["archived_at"] and "archived_at" not in fields:
                    fields["archived_at"] = 0  # 置顶已归档的对话时顺便恢复
            else:
                fields["pinned_at"] = 0
        if "group_id" in body:
            if s["mode"] != "chat":
                raise HTTPException(409, "只有通用模式的对话支持分组")
            gid = str(body["group_id"] or "").strip()
            if gid and not store.group_get(gid):
                raise HTTPException(404, "分组不存在")
            fields["group_id"] = gid
        store.update_session(sid, touch=False, **fields)
        cur = store.get_session(sid)
        return {"ok": True, "title": cur["title"], "pinned_at": cur["pinned_at"],
                "archived_at": cur["archived_at"], "group_id": cur["group_id"]}

    def _build_handoff_context(turns_list: list[dict], max_chars: int = 12_000) -> tuple[str, int]:
        """把原对话的问答整理成紧凑的交接上下文，保留最新几轮，避免塞爆目标模式窗口。"""
        blocks: list[str] = []
        for t in turns_list:
            u = (t.get("user_text") or "").strip()
            a = ((t.get("display") or {}).get("text") or "").strip()
            if not u and not a:
                continue
            part = f"用户：{u}"
            if a:
                part += f"\n助手：{a}"
            blocks.append(part)
        if not blocks:
            return "", 0
        kept: list[str] = []
        used = 0
        for b in reversed(blocks):
            if len(b) > 4000:
                b = b[:3200].rstrip() + "\n…（已节选）…\n" + b[-600:].lstrip()
            if kept and used + len(b) + 6 > max_chars:
                break
            kept.append(b)
            used += len(b) + 6
        kept.reverse()
        omitted = len(blocks) - len(kept)
        prefix = f"（前面省略了较早的 {omitted} 轮讨论）\n\n" if omitted > 0 else ""
        return prefix + "\n\n---\n\n".join(kept), len(blocks)

    @app.post("/api/sessions/{sid}/handoff")
    async def handoff_session(sid: str, body: HandoffIn):
        src = _session(sid)
        target = body.target_mode
        if target not in ("chat", "code"):
            raise HTTPException(400, "只能转到通用（chat）或代码（code）模式")
        folder: Path | None = None
        if target == "code":
            folder = Path(body.folder).expanduser() if body.folder else None
            if not folder or not folder.is_dir():
                raise HTTPException(400, "转到代码模式需要先选一个项目文件夹")
        ctx_text, n_turns = _build_handoff_context(store.list_turns(sid))
        if not ctx_text:
            raise HTTPException(400, "这个对话里还没有可以带过去的内容")
        dst = store.create_session(target)
        meta = {
            "handoff": {
                "from_id": sid,
                "from_mode": src["mode"],
                "from_title": src["title"] or "对话",
                "turns": n_turns,
                "context": ctx_text,
            }
        }
        upd: dict = {
            "auto_allow": PERMS.index(prefs.get()["perm"]),
            "meta": meta,
        }
        if src["title"]:
            upd["title"] = src["title"]
        scope = Scope()
        if target == "code" and folder is not None:
            scope.add(str(folder))
            key = str(scope.folders[0])
            saved = store.folder_get(key)
            writable = body.writable_repos if body.writable_repos is not None else (saved or {}).get("writable")
            repos_mod.set_writable(scope, writable)
            store.folder_touch(key)
            if body.writable_repos is not None:
                store.folder_set_writable(key, body.writable_repos)
            upd["scope"] = scope.to_json()
        elif target == "chat":
            src_scope = Scope.from_json(src["scope"])
            for p in [*src_scope.folders, *src_scope.files]:
                try:
                    scope.add(str(p))
                except FileNotFoundError:
                    pass
            if not scope.empty:
                upd["scope"] = scope.to_json()
        store.update_session(dst["id"], **upd)
        out = store.get_session(dst["id"])
        repos = repos_mod.summary(Scope.from_json(out["scope"])) if target == "code" else []
        return {**{k: v for k, v in out.items() if k != "history"},
                "repos": repos if len(repos) >= 2 else []}

    @app.delete("/api/sessions/{sid}")
    async def delete_session(sid: str):
        if turns.running_for(sid):
            raise HTTPException(409, "这个对话还在进行，先停下再删")
        procs.stop_session(sid)
        store.delete_session(sid)
        return {"ok": True}

    @app.post("/api/sessions/{sid}/scope")
    async def edit_scope(sid: str, body: ScopeIn):
        s = _session(sid)
        if s["mode"] == "code":
            raise HTTPException(409, "代码模式的对话固定在打开的文件夹里")
        if turns.running_for(sid):
            raise HTTPException(409, "正在进行时不能改文件范围，等这一步做完")
        scope = Scope.from_json(s["scope"])
        missing = []
        skipped_dirs = []
        for p in body.add:
            path_obj = Path(p).expanduser()
            if s["mode"] == "talk" and path_obj.is_dir():
                skipped_dirs.append(p)
                continue
            try:
                scope.add(p)
            except FileNotFoundError:
                missing.append(p)
        for p in body.remove:
            scope.remove(p)
        store.update_session(sid, scope=scope.to_json())
        if skipped_dirs and not scope.files and not body.remove:
            raise HTTPException(400, "对话模式只支持添加参考文件；要处理整个文件夹，请切到「通用」模式")
        return {"scope": scope.to_json(), "label": _attach_label(scope), "missing": missing,
                "skipped_dirs": skipped_dirs}

    # ---- 代码模式：一个文件夹里有多个仓库时，这次改哪几个 ----
    @app.get("/api/repos")
    async def folder_repos(folder: str):
        rs = repos_mod.list_repos(Path(folder).expanduser())
        return [{"name": r.name, "path": str(r)} for r in rs] if len(rs) >= 2 else []

    @app.post("/api/sessions/{sid}/repos")
    async def edit_repos(sid: str, body: ReposIn):
        s = _session(sid)
        if s["mode"] != "code":
            raise HTTPException(409, "只有代码模式的对话分仓库")
        if turns.running_for(sid):
            raise HTTPException(409, "正在进行时不能改可改范围，等这一步做完")
        scope = Scope.from_json(s["scope"])
        if body.writable is not None:
            repos_mod.set_writable(scope, body.writable)
            if scope.folders:  # 人在顶上改的勾选：以后这个文件夹的新对话也照这个来
                store.folder_set_writable(str(scope.folders[0]), body.writable)
        if body.add:
            repos_mod.add_writable(scope, body.add)
        store.update_session(sid, scope=scope.to_json())
        return {"scope": scope.to_json(), "repos": repos_mod.summary(scope)}

    # ---- 代码模式：打开过的文件夹 ----
    def _folder_out(f: dict) -> dict:
        p = Path(f["path"])
        return {**f, "name": p.name or f["path"], "exists": p.is_dir()}

    def _resolve_file(raw: str, base: str, session_id: str, hints: list[str] | None = None) -> Path | None:
        text = str(raw or "").strip()
        if not text:
            return None
        p = Path(text).expanduser()
        if p.is_absolute():
            return p if p.exists() else None
        norm_rel = text.replace("\\", "/")
        while norm_rel.startswith("./"):
            norm_rel = norm_rel[2:]
        if not norm_rel:
            return None
        is_bare = "/" not in norm_rel
        norm_lower = norm_rel.lower()

        base_path = Path(base).expanduser() if base else None
        if base_path:
            cand = base_path / p
            if cand.exists():
                return cand

        sess = store.get_session(session_id) if session_id else None
        sc = Scope.from_json(sess.get("scope")) if sess else None

        roots: list[Path] = []
        for r in ([base_path] if base_path else []) + (sc.folders if sc else []):
            if r not in roots and r.is_dir():
                roots.append(r)

        # 优先尝试同行/同段里的目录提示（避免同名文件跨目录错配）
        for raw_h in (hints or [])[:20]:
            h = str(raw_h or "").strip().strip("`").replace("\\", "/")
            while h.startswith("./"):
                h = h[2:]
            if not h:
                continue
            hp = Path(h).expanduser()
            if hp.is_absolute():
                dir_p = hp.parent if hp.is_file() else hp
                cand = dir_p / norm_rel
                if cand.exists():
                    return cand
                continue
            for r in roots:
                sub = r / h
                dir_p = sub.parent if sub.is_file() else sub
                cand = dir_p / norm_rel
                if cand.exists():
                    return cand

        if sess and sc is not None:
            def _match_candidates(paths) -> Path | None:
                ci_hit: Path | None = None
                for item in paths:
                    if not item:
                        continue
                    fp = Path(item).expanduser()
                    if is_bare:
                        if fp.name == norm_rel and fp.exists():
                            return fp
                        if ci_hit is None and fp.name.lower() == norm_lower and fp.exists():
                            ci_hit = fp
                    else:
                        posix = fp.as_posix()
                        if (posix == norm_rel or posix.endswith("/" + norm_rel)) and fp.exists():
                            return fp
                        if ci_hit is None and (posix.lower() == norm_lower or posix.lower().endswith("/" + norm_lower)) and fp.exists():
                            ci_hit = fp
                return ci_hit

            running = turns.running_for(session_id)
            if running:
                hit = _match_candidates(ev.get("path") for ev in reversed(running.events) if isinstance(ev, dict))
                if hit:
                    return hit

            turn_paths: list[str] = []
            for t in reversed(store.list_turns(session_id)):
                disp = t.get("display") or {}
                for f in reversed(disp.get("files") or []):
                    if isinstance(f, dict) and f.get("path"):
                        turn_paths.append(f["path"])
                for st in reversed(disp.get("steps") or []):
                    if isinstance(st, dict) and st.get("path"):
                        turn_paths.append(st["path"])
            hit = _match_candidates(turn_paths)
            if hit:
                return hit

            hit = _match_candidates([*reversed(sc.saved), *reversed(sc.files)])
            if hit:
                return hit

            for folder in sc.folders:
                cand = folder / p
                if cand.exists():
                    return cand

            if is_bare:
                seen_parents: set[Path] = set()
                for f in [*reversed(sc.files), *reversed(sc.saved)]:
                    par = f.parent
                    if par in seen_parents:
                        continue
                    seen_parents.add(par)
                    cand = par / norm_rel
                    if cand.exists():
                        return cand
                for d in scope_mod.default_save_dirs():
                    cand = d / norm_rel
                    if cand.exists():
                        return cand

        if roots:
            hit = _find_in_roots(roots, norm_rel)
            if hit:
                return hit
        return None

    def _preview_root(p: Path, base: str, session_id: str) -> Path | None:
        candidates = [f["path"] for f in store.folder_list()]
        if base:
            candidates.append(base)
        if session_id:
            sess = store.get_session(session_id)
            if sess:
                candidates.extend(str(f) for f in Scope.from_json(sess.get("scope")).folders)
        return page_server.root_of(p, candidates)

    @app.post("/api/view-url")
    async def view_url(body: ViewIn):
        """对话里点了一个可预览文件：给应用里的浏览器窗格一个能打开的地址（见 page_server）。"""
        raw_text = body.path.strip()
        if not raw_text:
            raise HTTPException(400, "文件路径不能为空")
        base, sid = body.base.strip(), body.session_id.strip()
        if not Path(raw_text).expanduser().is_absolute() and not base and not sid:
            raise HTTPException(400, "不知道这个文件在哪个文件夹里")
        p = _resolve_file(raw_text, base, sid, body.hints)
        if p is None:
            name = Path(raw_text).name or raw_text
            raise HTTPException(404, f"找不到 {name}，可能已经挪走或删掉了")
        kind = page_server.preview_kind(p) if p.is_file() else None
        if not kind:
            raise HTTPException(400, "这类文件不支持在应用内预览")
        root = _preview_root(p, base, sid)
        return {"url": page_server.SERVER.preview_url_for(p, root), "path": str(p), "kind": kind}

    @app.post("/api/resolve-file")
    async def resolve_file(body: ViewIn):
        """解析对话里点击的文件路径，判断在应用内预览还是在文件夹中显示。"""
        raw_text = body.path.strip()
        if not raw_text:
            raise HTTPException(400, "文件路径不能为空")
        base, sid = body.base.strip(), body.session_id.strip()
        if not Path(raw_text).expanduser().is_absolute() and not base and not sid:
            raise HTTPException(400, "不知道这个文件在哪个文件夹里")
        p = _resolve_file(raw_text, base, sid, body.hints)
        if p is None:
            name = Path(raw_text).name or raw_text
            raise HTTPException(404, f"找不到 {name}，可能已经挪走或删掉了")
        kind = page_server.preview_kind(p) if p.is_file() else None
        if not kind:
            return {"path": str(p), "previewable": False, "kind": "", "url": ""}
        root = _preview_root(p, base, sid)
        return {"path": str(p), "previewable": True, "kind": kind, "url": page_server.SERVER.preview_url_for(p, root)}

    @app.get("/api/folders")
    async def list_folders():
        return [_folder_out(f) for f in store.folder_list()]

    @app.post("/api/folders")
    async def open_folder(body: FolderIn):
        """打开一个文件夹：记进列表；带回里面的仓库和上次的勾选，界面据此决定要不要问。"""
        p = Path(body.path).expanduser()
        if not p.is_dir():
            raise HTTPException(400, "这个文件夹不存在了")
        key = str(p)
        store.folder_touch(key)
        rs = repos_mod.list_repos(p)
        return {**_folder_out(store.folder_get(key)),
                "repos": [{"name": r.name, "path": str(r)} for r in rs] if len(rs) >= 2 else []}

    @app.put("/api/folders/writable")
    async def set_folder_writable(body: FolderIn):
        store.folder_set_writable(str(Path(body.path).expanduser()), body.writable)
        return {"ok": True}

    @app.delete("/api/folders")
    async def remove_folder(path: str):
        """只是从列表拿掉：文件不动，对话也留着，再打开这个文件夹就都回来。"""
        store.folder_remove(path)
        return {"ok": True}

    # ---- 代码模式：新建项目 ----
    @app.get("/api/projects/root")
    async def get_projects_root():
        return {"root": str(projects_root())}

    @app.post("/api/projects")
    async def new_project(body: ProjectIn):
        name = body.name.strip().rstrip(".")
        if not name or len(name) > 60 or _BAD_NAME.search(name):
            raise HTTPException(400, "名字不能为空，不超过 60 个字，不能带 \\ / : * ? \" < > | 这些符号")
        parent = Path(body.parent).expanduser() if body.parent else projects_root()
        folder = parent / name
        if folder.exists() and any(folder.iterdir()):
            raise HTTPException(409, f"「{name}」已经有了，而且里面有文件。换个名字，或者用「打开文件夹」打开它。")
        folder.mkdir(parents=True, exist_ok=True)
        # 新项目默认是 git 仓库：右侧「提交」就有了，每次满意的进度都能存一版
        git = await asyncio.to_thread(gitinfo.init, folder)
        return {"folder": str(folder), "git": git}

    # ---- 代码模式：后台程序 ----
    @app.get("/api/sessions/{sid}/processes")
    async def list_processes(sid: str, log: int = 0):
        return [p.public(log_tail=min(log, 500)) for p in procs.for_session(sid)]

    @app.post("/api/processes/{pid}/stop")
    async def stop_process(pid: str):
        if not procs.stop(pid, "用户"):
            raise HTTPException(404, "这个程序已经不在了")
        return {"ok": True}

    # ---- 记住的事（设置页） ----
    @app.post("/api/support/export")
    async def export_records(body: ExportIn):
        out = Path(body.out)
        if not out.is_absolute() or out.suffix.lower() != ".zip":
            raise HTTPException(400, "要导出成一个 .zip 文件")
        # 日志由外壳写在 <userData>/logs/core.log，核心的数据目录是 <userData>/core
        log = data_dir.parent / "logs" / "core.log"
        # 把内存里正在进行中的轮次步骤和消息快照一并带进导出，防止轮次卡在某一步时操作记录一片空白
        live_turns = {
            ts.session_id: {
                "turn_id": ts.id,
                "waiting": ts.waiting,
                "steps": [dict(st) for st in (ts.ctl.steps or [])],
                "messages": list(ts.ctl.live_messages or []),
            }
            for ts in turns.all_running() if ts.ctl
        }
        try:
            return await asyncio.to_thread(
                support_export.export, store, out, session_id=body.session_id or None,
                days=max(1, min(body.days, 90)), cfg=dataclasses.replace(cfg_store.load(), thinking="对话 {think_chat}，代码 {think_code}".format(**prefs.get())), log_path=log, app_version=body.app_version,
                live_turns=live_turns)
        except OSError as e:
            raise HTTPException(400, f"写不进去：{e}") from e

    @app.get("/api/knowledge")
    async def list_knowledge():
        return store.kb_list(None)

    @app.post("/api/knowledge")
    async def add_knowledge(body: KnowledgeIn):
        if not body.title.strip() or not body.content.strip():
            raise HTTPException(400, "标题和内容都要填")
        return store.kb_save(
            title=body.title, content=body.content, keywords=body.keywords, scope=body.scope,
            source="user", kind=body.kind or None, importance=body.importance,
        )

    @app.put("/api/knowledge/{kid}")
    async def edit_knowledge(kid: str, body: KnowledgeIn):
        if not store.kb_get(kid):
            raise HTTPException(404, "这一条已经不在了")
        if not body.title.strip() or not body.content.strip():
            raise HTTPException(400, "标题和内容都要填")
        return store.kb_save(
            title=body.title, content=body.content, keywords=body.keywords, scope=body.scope,
            source="user", kid=kid, kind=body.kind or None, importance=body.importance,
        )

    @app.patch("/api/knowledge/{kid}")
    async def patch_knowledge(kid: str, body: KnowledgePatch):
        cur = store.kb_get(kid)
        if not cur:
            raise HTTPException(404, "这一条已经不在了")
        return store.kb_save(
            title=cur["title"], content=cur["content"], keywords=cur["keywords"], scope=cur["scope"],
            source=cur.get("source") or "ai", kid=kid,
            kind=body.kind if body.kind is not None else cur.get("kind"),
            importance=body.importance if body.importance is not None else cur.get("importance"),
            touch_used=False,
        )

    @app.delete("/api/knowledge/{kid}")
    async def delete_knowledge(kid: str):
        store.kb_delete(kid)
        return {"ok": True}

    # ---- 例行任务（设由模型在对话里提、用户在确认卡上点头；这里只看、暂停、现在做一次、删） ----
    @app.get("/api/routines")
    async def list_routines():
        return [routines.public(r) for r in store.routine_list()]

    def _routine(rid: str) -> dict:
        r = store.routine_get(rid)
        if not r:
            raise HTTPException(404, "这个例行任务已经不在了")
        return r

    @app.patch("/api/routines/{rid}")
    async def patch_routine(rid: str, body: RoutinePatch):
        r = _routine(rid)
        fields: dict = {"enabled": body.enabled}
        if body.enabled and r["schedule"]["repeat"] == "new_file":  # 暂停期间来的不补：从现在的样子算起
            fields["watch"] = {"seen": watch_mod.listing(r["schedule"]["folder"], r["schedule"].get("pattern", "")) or {}}
        elif body.enabled:  # 暂停期间错过的不补，从现在往后排
            fields["next_at"] = routines.next_run(r["schedule"], dt.datetime.now()).timestamp()
        store.routine_update(rid, **fields)
        return routines.public(store.routine_get(rid))

    @app.post("/api/routines/{rid}/run")
    async def run_routine(rid: str):
        r = _routine(rid)
        if r["last_status"] == "running" and r["last_session"] and turns.running_for(r["last_session"]):
            raise HTTPException(409, "上一次还在做，等它做完")
        try:
            ok = await scheduler.run(r)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(412, str(e)) from e
        r = store.routine_get(rid)
        if not ok:
            raise HTTPException(412, r["last_error"] or "没开起来")
        return {"session_id": r["last_session"]}

    @app.post("/api/routines/{rid}/skip")
    async def skip_missed(rid: str):
        """错过的那次不补了。"""
        r = _routine(rid)
        store.routine_update(rid, missed_at=0, watch={**r["watch"], "pending": {}})
        return {"ok": True}

    @app.delete("/api/routines/{rid}")
    async def delete_routine(rid: str):
        store.routine_delete(rid)
        return {"ok": True}

    @app.get("/api/feed")
    async def feed_stream(request: Request):
        q: asyncio.Queue = asyncio.Queue()
        feed.add(q)

        async def gen():
            try:
                yield ": open\n\n"
                while True:
                    try:
                        ev = await asyncio.wait_for(q.get(), 15)
                    except asyncio.TimeoutError:
                        if await request.is_disconnected():
                            return
                        yield ": ping\n\n"
                        continue
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
            finally:
                feed.discard(q)

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.get("/api/procedures")
    async def list_procedures():
        return store.proc_list()

    @app.delete("/api/procedures/{pid}")
    async def delete_procedure(pid: str):
        store.proc_delete(pid)
        return {"ok": True}

    @app.get("/api/skills")
    async def list_skills():
        return await asyncio.to_thread(agent_home.skills, agent_home.ensure(data_dir))

    @app.delete("/api/skills")
    async def delete_skill(path: str):
        ok = await asyncio.to_thread(agent_home.remove_skill, agent_home.ensure(data_dir), path)
        if not ok:
            raise HTTPException(404, "这个技能已经不在了")
        return {"ok": True}

    # ---- 代码模式：改动面板 ----
    @app.get("/api/sessions/{sid}/changes")
    async def session_changes(sid: str):
        s = _session(sid)
        ts = turns.running_for(sid)
        live = ts.ctl.changes if ts and ts.ctl else None
        data = await asyncio.to_thread(panel.session_changes, store, s, live)
        data["terminal"] = panel.terminal(store, s, list(ts.events) if ts else None)
        return data

    @app.post("/api/sessions/{sid}/undo-all")
    async def undo_all(sid: str):
        s = _session(sid)
        if turns.running_for(sid):
            raise HTTPException(409, "还在进行，等它做完再撤销")
        return await asyncio.to_thread(panel.undo_all, store, s, data_dir)

    @app.post("/api/sessions/{sid}/undo-file")
    async def undo_file(sid: str, body: FolderIn):
        s = _session(sid)
        if turns.running_for(sid):
            raise HTTPException(409, "还在进行，等它做完再撤销")
        r = await asyncio.to_thread(panel.undo_file, store, s, body.path, data_dir)
        if not r["ok"]:
            raise HTTPException(409, r["message"])
        return r

    @app.post("/api/sessions/{sid}/commit-message")
    async def commit_message(sid: str):
        """按这个对话的改动让模型写一句提交说明；写不出来就用对话标题。"""
        s = _session(sid)
        data = await asyncio.to_thread(panel.session_changes, store, s)
        fallback = s["title"] or "更新"
        cfg = cfg_store.load()
        if not data["files"] or not cfg.configured:
            return {"message": fallback}
        diff = []
        for f in data["files"]:
            diff.append(f"--- {f['rel']}（{ {'created': '新建', 'deleted': '删除'}.get(f['status'], '修改') }）")
            for h in f["hunks"]:
                diff += [ln.get("t", " ") + ln.get("s", "") for ln in (h.get("lines") or []) if ln.get("t") != " "]
        text = "\n".join(diff)[:8000]
        prompt = ("根据下面的代码改动写一行 git 提交说明：中文，说清改了什么，不超过 40 个字，"
                  "不要引号、不要「feat:」这类前缀、不要句号。只输出这一行。\n\n用户当时的要求：" + fallback + "\n\n" + text)
        llm = LLM(dataclasses.replace(cfg, thinking="off"))  # 一行提交说明不用思考
        out = ""
        try:
            async for kind, val in llm.stream([{"role": "user", "content": prompt}], None):
                if kind == "text":
                    out += val
        except Exception:  # noqa: BLE001
            return {"message": fallback}
        finally:
            await llm.close()
        line = next((x.strip().strip("「」\"'`。") for x in out.splitlines() if x.strip()), "")
        return {"message": line[:72] or fallback}

    @app.post("/api/sessions/{sid}/commit")
    async def commit(sid: str, body: CommitIn):
        s = _session(sid)
        if turns.running_for(sid):
            raise HTTPException(409, "还在进行，等它做完再提交")
        msg = body.message.strip()
        if not msg:
            raise HTTPException(400, "写一句提交说明")
        r = await asyncio.to_thread(panel.commit, store, s, msg)
        if not r["ok"]:
            raise HTTPException(409, r["message"])
        return r

    # ---- 轮次 ----
    @app.post("/api/sessions/{sid}/turns")
    async def start_turn(sid: str, body: TurnIn):
        s = _session(sid)
        text = body.text.strip()
        try:
            imgs = pasted.check(body.images)
        except pasted.BadImage as e:
            raise HTTPException(400, str(e))
        if not text and imgs:
            text = "（见图片）"
        if not text:
            raise HTTPException(400, "说点什么")
        cfg = cfg_store.load()
        if not cfg.configured:
            raise HTTPException(412, "还没连上单位的模型服务，先在设置里填地址。")
        if turns.running_for(sid):
            raise HTTPException(409, "上一件事还在做，等它做完，或者直接补充一句")
        scope = Scope.from_json(s["scope"])
        # 代码模式的文件夹显示在顶上那条路径里，气泡上不再重复
        t = store.create_turn(sid, text, _attach_label(scope) if not scope.empty and s["mode"] != "code" else "")
        upd: dict = {}
        if not s["title"]:
            upd["title"] = agent._title(text)  # 侧栏在这一轮跑的时候就显示标题，不是「新对话」
        if s.get("archived_at"):
            upd["archived_at"] = 0  # 在已归档的对话里继续说，自动恢复回对话列表
        if upd:
            store.update_session(sid, **upd)
        image_paths = pasted.save(data_dir, t["id"], imgs) if imgs else []
        if image_paths:  # 之后几轮模型要再看，按路径读得到；放 saved 不放 files：所在文件夹不该因此能新建文件
            scope.saved += [p for p in image_paths if p not in scope.saved]
            store.update_session(sid, scope=scope.to_json())

        cur_prefs = prefs.get()
        use_web = (cur_prefs["talk_web"] == "on") if body.web_search is None else bool(body.web_search)
        talk_tone = cur_prefs.get("talk_tone", "natural")
        talk_memory_on = cur_prefs.get("talk_memory", "on") == "on"
        persona_id = ""
        persona_prompt = ""
        share_profile = True
        is_incog = bool((s.get("meta") or {}).get("incognito"))
        if s["mode"] == "talk" and cur_prefs.get("talk_persona"):
            per = store.persona_get(cur_prefs["talk_persona"])
            if per:
                persona_id = per["id"]
                persona_prompt = per["prompt"]
                share_profile = bool(per.get("share_profile", True))
        if s["mode"] == "talk" and not is_incog:
            cur_meta = dict(s.get("meta") or {})
            if str(cur_meta.get("persona_id") or "") != persona_id:
                cur_meta["persona_id"] = persona_id
                store.update_session(sid, touch=False, meta=cur_meta)

        async def run(ctl):
            llm = LLM(turn_cfg(cfg, s["mode"]))
            if hasattr(llm, "set_cancel"):
                llm.set_cancel(ctl.cancel)
            try:
                await agent.run_turn(llm=llm, store=store, session_id=sid, turn_id=t["id"], user_text=text,
                                     images=image_paths, ctl=ctl, data_dir=data_dir, vision=cfg.vision, browser=browser, procs=procs,
                                     pages=pages, desktop=desktop if s["mode"] == "chat" else None,
                                     context_window=cfg.context_window, max_parallel=cfg.max_parallel,
                                     explore_mode=cur_prefs["explore"],
                                     web_search=use_web if s["mode"] == "talk" else False,
                                     talk_tone=talk_tone, persona_prompt=persona_prompt,
                                     persona_id=persona_id, share_profile=share_profile,
                                     talk_memory_on=talk_memory_on)
            finally:
                await llm.close()
            if s["mode"] == "talk" and not is_incog and talk_memory_on:
                done_t = store.get_turn(t["id"])
                if done_t and done_t["status"] == "done" and talk_memory.should_extract(store, sid, text):
                    _schedule_talk_memory(sid, persona_id)

        try:
            ts = turns.start(t["id"], sid, run)
        except Busy:
            raise HTTPException(409, "上一件事还在做")
        if not s["title"] and text != "（见图片）":
            task = asyncio.create_task(_retitle(sid, text, _attach_label(scope) if not scope.empty else "", ts))
            _bg_tasks.add(task)
            task.add_done_callback(_bg_tasks.discard)
        return {"turn_id": t["id"]}

    _extracting_sessions: set[str] = set()

    def _schedule_talk_memory(sid: str, persona_id: str = "") -> bool:
        if sid in _extracting_sessions:
            return False
        cfg = cfg_store.load()
        if not cfg.configured:
            return False
        _extracting_sessions.add(sid)
        task = asyncio.create_task(_extract_talk_memory(sid, persona_id))
        _bg_tasks.add(task)
        task.add_done_callback(_bg_tasks.discard)
        return True

    async def _extract_talk_memory(sid: str, persona_id: str = "") -> None:
        """后台异步提炼对话长期记忆：强制关思考 + 低温度，不阻塞主对话也不浪费推理 token。"""
        llm = LLM(dataclasses.replace(cfg_store.load(), thinking="off", temperature=0.2))
        try:
            res = await asyncio.wait_for(talk_memory.consolidate(llm, store, sid, persona_id=persona_id), 45)
            if res.get("saved"):
                broadcast({"type": "talk_memory_saved", "session_id": sid,
                           "count": res["saved"], "titles": res["titles"]})
        except Exception:  # noqa: BLE001 — 后台记忆整理失败不影响正常聊天
            return
        finally:
            _extracting_sessions.discard(sid)
            await llm.close()

    @app.post("/api/sessions/{sid}/flush-memory")
    async def flush_talk_memory(sid: str):
        """切走对话时顺手整理未同步的聊天轮次（不阻塞界面，后台静默跑）。"""
        s = _session(sid)
        if s["mode"] != "talk" or (s.get("meta") or {}).get("incognito"):
            return {"queued": False}
        if prefs.get().get("talk_memory", "on") != "on":
            return {"queued": False}
        if turns.running_for(sid):
            return {"queued": False}
        if not talk_memory.should_extract(store, sid, force=True):
            return {"queued": False}
        pid = str((s.get("meta") or {}).get("persona_id") or "")
        return {"queued": _schedule_talk_memory(sid, pid)}

    async def _retitle(sid: str, text: str, attached: str, ts) -> None:
        """新对话的标题先是截断的原话，和这一轮并行让模型概括一个；人在这期间改过名就不动。"""
        placeholder = agent._title(text)
        llm = LLM(dataclasses.replace(cfg_store.load(), thinking="off"))
        try:
            title = await asyncio.wait_for(agent.summarize_title(llm, text, attached), 30)
        except Exception:  # noqa: BLE001 — 概括不出来就留着原话，不影响这一轮
            return
        finally:
            await llm.close()
        cur = store.get_session(sid)
        if not title or not cur or cur["title"] != placeholder:
            return
        store.update_session(sid, title=title)
        if ts.running:
            ts.emit({"type": "session_title", "title": title})

    @app.get("/api/turns/{tid}/images/{i}")
    async def turn_image(tid: str, i: int):
        files = pasted.list_for(data_dir, tid)
        if not 0 <= i < len(files):
            raise HTTPException(404, "图片不在了")
        return FileResponse(files[i])

    @app.get("/api/turns/{tid}/events")
    async def events(tid: str, request: Request, from_seq: int = 0):
        if not turns.get(tid):
            raise HTTPException(404, "这一轮已经结束很久了，重新打开对话即可")

        async def gen():
            yield ": open\n\n"
            it = turns.subscribe(tid, from_seq).__aiter__()
            nxt = None
            try:
                while True:
                    # 不能用 wait_for：超时会取消 __anext__，连带把订阅的生成器关掉，流就提前断了——
                    # 一步超过 15 秒没事件（等开发服务器起来、打开页面检查）界面就以为这一轮结束了
                    nxt = nxt or asyncio.ensure_future(it.__anext__())
                    done, _ = await asyncio.wait({nxt}, timeout=15)
                    if not done:
                        if await request.is_disconnected():
                            return
                        yield ": ping\n\n"
                        continue
                    try:
                        ev = nxt.result()
                    except StopAsyncIteration:
                        return
                    nxt = None
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
            finally:
                if nxt and not nxt.done():
                    nxt.cancel()

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    def _live(tid: str):
        ts = turns.get(tid)
        if not ts or not ts.running or not ts.ctl:
            raise HTTPException(409, "这一轮已经结束了")
        return ts

    @app.post("/api/turns/{tid}/confirm")
    async def confirm(tid: str, body: ConfirmIn):
        ts = _live(tid)
        if not ts.ctl.resolve_confirm(body.id, body.allow, body.remember):
            raise HTTPException(409, "这个确认已经处理过了")
        return {"ok": True}

    @app.post("/api/turns/{tid}/note")
    async def note(tid: str, body: NoteIn):
        ts = turns.get(tid)
        if not ts or not ts.running or not ts.ctl:
            return {"ok": False, "reason": "no_active_turn"}
        ts.ctl.notes.append(body.text.strip()[:4000])
        return {"ok": True}

    @app.post("/api/turns/{tid}/cancel")
    async def cancel(tid: str):
        ts = turns.get(tid)
        if ts and ts.running and ts.ctl:
            ts.ctl.cancel.set()
        return {"ok": True}

    @app.post("/api/turns/{tid}/undo")
    async def undo_turn(tid: str):
        t = store.get_turn(tid)
        if not t:
            raise HTTPException(404, "找不到这一轮")
        if t["undone"]:
            return {"ok": True, "already": True}
        if turns.running_for(t["session_id"]):
            raise HTTPException(409, "还在进行，等它做完再撤销")
        tc = TurnChanges.from_json(data_dir / "snapshots" / tid, t["changes"])
        if not tc.undoable:
            raise HTTPException(409, "这一轮动的文件太多，没有留副本，撤销不了")
        res = await asyncio.to_thread(undo, tc, data_dir / "trash")
        if res["restored"] or res["removed"] or res["moved_back"]:
            store.mark_undone(tid)
        return {"ok": True, **res}

    @app.post("/api/sessions/{sid}/rewind")
    async def rewind(sid: str, body: RewindIn):
        """从某一轮重来（改了那句话重发 / 重新做）：这一轮和之后的对话截掉；undo_files 时把这几轮改过的文件
        从后往前退回。退不了的（动的文件太多没留副本、之后又被改过）报回去，对话照样截。"""
        s = _session(sid)
        if turns.running_for(sid):
            raise HTTPException(409, "还在进行，先停下再重来")
        t = store.get_turn(body.turn_id)
        if not t or t["session_id"] != sid:
            raise HTTPException(404, "找不到这一轮")
        history = list(s.get("history") or [])
        cut = next((i for i, m in enumerate(history) if m.get("vela_turn") == t["id"]), None)
        later = [x for x in store.list_turns(sid) if x["seq"] >= t["seq"]]
        if cut is None and any(x["status"] != "interrupted" for x in later):
            # 更新前的记录没标轮次，按位置猜错了会把别的话一起截掉
            raise HTTPException(409, "这一轮是更新前留下的记录，没法从这里重来。新开一个对话说吧。")
        restored, kept = 0, []
        if body.undo_files:
            for x in reversed(later):
                if x["undone"] or not (x.get("display") or {}).get("files"):
                    continue
                tc = TurnChanges.from_json(data_dir / "snapshots" / x["id"], x["changes"])
                if not tc.undoable:
                    kept += [f["name"] for f in x["display"]["files"]]
                    continue
                res = await asyncio.to_thread(undo, tc, data_dir / "trash")
                restored += len(res["restored"]) + len(res["removed"]) + len(res["moved_back"])
                kept += [Path(x["path"]).name for x in res["skipped"]]  # 之后又被人改过的不覆盖
        # 长文档的阅读进度跟着截掉的对话作废：留着的话模型以为那些页读过，其实内容已经不在了
        meta = {k: v for k, v in (s.get("meta") or {}).items() if k != "reading"}
        store.update_session(sid, history=history[:cut] if cut is not None else history, meta=meta)
        store.delete_turns_from(sid, t["seq"])
        return {"ok": True, "restored": restored, "kept": kept}

    # ---- 导入外部聊天记录（DeepSeek 等） ----
    @app.post("/api/import/preview")
    async def import_preview(body: ImportPreviewIn):
        if not (body.path or "").strip():
            raise HTTPException(400, "先选择要导入的文件夹或文件")
        try:
            return await asyncio.to_thread(importers.preview_import, body.path, store)
        except importers.ImportUserError as e:
            raise HTTPException(400, str(e)) from None

    @app.post("/api/import/run")
    async def import_run(body: ImportRunIn):
        if not (body.path or "").strip():
            raise HTTPException(400, "先选择要导入的文件夹或文件")
        auto_allow = PERMS.index(prefs.get()["perm"])
        try:
            return await asyncio.to_thread(
                importers.run_import,
                path_str=body.path,
                store=store,
                data_dir=data_dir,
                mode=body.mode,
                archived=body.archived,
                import_images=body.import_images,
                duplicate_policy=body.duplicate_policy,
                auto_allow=auto_allow,
            )
        except importers.ImportUserError as e:
            raise HTTPException(400, str(e)) from None

    @app.post("/api/import/stream")
    async def import_stream(body: ImportRunIn):
        if not (body.path or "").strip():
            raise HTTPException(400, "先选择要导入的文件夹或文件")
        auto_allow = PERMS.index(prefs.get()["perm"])
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[dict | None] = asyncio.Queue()

        def on_progress(ev: dict) -> None:
            loop.call_soon_threadsafe(q.put_nowait, ev)

        async def worker() -> None:
            try:
                res = await asyncio.to_thread(
                    importers.run_import,
                    path_str=body.path,
                    store=store,
                    data_dir=data_dir,
                    mode=body.mode,
                    archived=body.archived,
                    import_images=body.import_images,
                    duplicate_policy=body.duplicate_policy,
                    auto_allow=auto_allow,
                    on_progress=on_progress,
                )
                await q.put({"type": "result", **res})
            except importers.ImportUserError as e:
                await q.put({"type": "error", "message": str(e)})
            except Exception as e:  # noqa: BLE001
                await q.put({"type": "error", "message": f"导入出错：{e}"})
            finally:
                await q.put(None)

        async def gen():
            task = asyncio.create_task(worker())
            try:
                while True:
                    ev = await q.get()
                    if ev is None:
                        break
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
            finally:
                if not task.done():
                    task.cancel()

        return StreamingResponse(gen(), media_type="text/event-stream")

    return app
