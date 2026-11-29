"""例行任务：学会的做法 + 一个时间。到点自己开一个对话照着做。

不是另一套「定时任务」：做过一次、存下做法之后，模型看出这件事每天 / 每周 / 每月都要做，就用
schedule_routine 提议；确认卡上用人话写清楚什么时候做、每次做什么、能用哪些文件，用户点头才存。
到点由 Scheduler 开一个普通的聊天模式对话（侧栏里带个钟），用的是存下的文件范围和「自动」确认方式：
撤得回的直接做；删除、提交、发送这类带 always 的照样弹卡等人，界面发通知把人叫回来。

刻意不做的：
- 跳过权限确认：没人看着时也不让撤不回的动作直接做。
- 一到点就动鼠标键盘：桌面软件照样能用，但第一次动鼠标键盘的卡片带 always，「自动」档也等人点「开始」，
  卡片一直等着（人正在用电脑就等方便了再点）。网页要登录 / 过验证同样等人（browser_login 交给用户）。
- 自动补跑：Vela 没开、电脑睡着错过的那次，到点后 1 小时内照常做；12 小时内问一句「现在做吗」（missed_at，
  界面侧栏顶上 + 系统通知），人点了才做；再晚就只记成「错过了」——下午突然跑早上的日报比漏一次更糟。
  关了好几天才打开的，只看最近该做的那一次，不一次补好几份。
- 工作日按 holidays.py 的法定节假日和调休算；表里没有的年份按周一到周五，确认卡上写明。

除了按时间，还能「新文件到了就做」（repeat=new_file）：日报什么时候做取决于上游什么时候发来，不是几点。
看文件夹的办法见 watch.py。状态存在 routines.watch：seen（已经算过的文件）、pending（错过了、在问用户补不补的那批）。
- 设的时候已经在文件夹里的不算；一批文件陆续进来，等两次看下来都没变（写完了）才做，一批只开一个对话，告诉模型是哪几份。
- 自己做出来的文件（这一轮新建 / 改过的）做完记进 seen，不会再触发自己；做的过程中别人放进来的照样触发下一次。
- 应用没开时到的：12 小时内的打开后照常做，更早的问一句补不补（同按时间的「错过了」）。
"""

from __future__ import annotations

import asyncio
import calendar
import datetime as dt
import logging
import platform
import time
from typing import Awaitable, Callable

from pathlib import Path

from . import holidays, procedures, watch
from .scope import Scope
from .store import Store
from .tools import Tool, ToolContext, ToolResult, _fn

log = logging.getLogger(__name__)

REPEATS = ("workdays", "daily", "weekly", "monthly", "new_file")
MAX_NEW_FILES = 20  # 一次来的太多（整个文件夹拷进来）：只把前这么多个名字告诉模型
MAX_ROUTINES = 30
LATE_S = 3600  # 到点之后这么久还没跑上（应用没开、电脑睡着）就算错过
OFFER_S = 12 * 3600  # 错过了但还在这么久以内：问用户现在做不做
TRIAL_RUNS = 3  # 前几次做完都提醒用户看一眼
_WEEK = "一二三四五六日"


def normalize(a: dict) -> tuple[dict | None, str]:
    """模型给的参数 → 规范的时间规则；不对就返回错误说明。"""
    repeat = str(a.get("repeat") or "").strip()
    if repeat not in REPEATS:
        return None, f"repeat 只能是 {' / '.join(REPEATS)}"
    if repeat == "new_file":
        folder = str(a.get("folder") or "").strip()
        if not folder:
            return None, "新文件到了就做的要给 folder：新文件会出现在哪个文件夹（完整路径）"
        pattern = str(a.get("pattern") or "").strip()
        if any(c in pattern for c in "/\\"):
            return None, "pattern 只写文件名的样子，如「销售日报-*.xlsx」，不带路径"
        return {"repeat": "new_file", "folder": folder, "pattern": pattern[:80]}, ""
    raw = str(a.get("time") or "").strip().replace("：", ":")
    try:
        h, m = (int(x) for x in raw.split(":"))
        assert 0 <= h < 24 and 0 <= m < 60
    except Exception:  # noqa: BLE001
        return None, "time 写成 24 小时制的「09:00」"
    spec: dict = {"repeat": repeat, "time": f"{h:02d}:{m:02d}"}
    if repeat == "weekly":
        try:
            wd = int(a.get("weekday"))
            assert 1 <= wd <= 7
        except Exception:  # noqa: BLE001
            return None, "每周做的要给 weekday（1 = 周一 … 7 = 周日）"
        spec["weekday"] = wd
    if repeat == "monthly":
        try:
            day = int(a.get("day"))
            assert day == -1 or 1 <= day <= 31
        except Exception:  # noqa: BLE001
            return None, "每月做的要给 day（1–31，-1 = 月底最后一天）"
        spec["day"] = day
    return spec, ""


def describe(spec: dict) -> str:
    if spec["repeat"] == "new_file":
        what = f"新的「{spec['pattern']}」" if spec.get("pattern") else "新文件"
        return f"「{Path(spec['folder']).name or spec['folder']}」里来了{what}就做"
    t = spec["time"].lstrip("0") if not spec["time"].startswith("00") else spec["time"][1:]
    r = spec["repeat"]
    if r == "workdays":
        return f"每个工作日 {t}"
    if r == "daily":
        return f"每天 {t}"
    if r == "weekly":
        return f"每周{_WEEK[spec['weekday'] - 1]} {t}"
    day = spec["day"]
    return f"每月{'最后一天' if day == -1 else f' {day} 号'} {t}"


def _month_day(y: int, m: int, day: int) -> int:
    last = calendar.monthrange(y, m)[1]
    return last if day == -1 else min(day, last)  # 31 号在小月落到月底


def next_run(spec: dict, after: dt.datetime) -> dt.datetime:
    """after 之后（不含）的下一次。"""
    h, m = (int(x) for x in spec["time"].split(":"))
    r = spec["repeat"]
    if r == "monthly":
        y, mo = after.year, after.month
        for _ in range(3):
            c = dt.datetime(y, mo, _month_day(y, mo, spec["day"]), h, m)
            if c > after:
                return c
            y, mo = (y + 1, 1) if mo == 12 else (y, mo + 1)
    d = after.replace(hour=h, minute=m, second=0, microsecond=0)
    if d <= after:
        d += dt.timedelta(days=1)
    for _ in range(40):  # 春节连着放 9 天，再加前后的周末
        if r == "daily" or (r == "workdays" and holidays.is_workday(d.date())) or (r == "weekly" and d.weekday() == spec["weekday"] - 1):
            return d
        d += dt.timedelta(days=1)
    return d


def latest_due(spec: dict, since: float, now: float) -> float:
    """从 since（原定的那次）起，到 now 为止最近该做的那一次。关了几天再打开时只看这一次。"""
    t = since
    for _ in range(400):
        n = next_run(spec, dt.datetime.fromtimestamp(t)).timestamp()
        if n > now:
            break
        t = n
    return t


def fmt_when(ts: float, now: dt.datetime | None = None) -> str:
    now = now or dt.datetime.now()
    d = dt.datetime.fromtimestamp(ts)
    hm = f"{d.hour}:{d.minute:02d}"
    if d.date() == now.date():
        return f"今天 {hm}"
    if d.date() == (now + dt.timedelta(days=1)).date():
        return f"明天 {hm}"
    return f"{d.month}月{d.day}日（周{_WEEK[d.weekday()]}）{hm}"


def public(r: dict) -> dict:
    out = {k: v for k, v in r.items() if k != "scope"}
    out["files"] = [p for k in ("folders", "files", "saved") for p in (r["scope"].get(k) or [])]
    out["when"] = describe(r["schedule"])
    out["next_text"] = fmt_when(r["next_at"]) if r["enabled"] and r["next_at"] else ""
    out["trial"] = r["runs"] < TRIAL_RUNS
    out["missed_text"] = fmt_when(r["missed_at"]) if r.get("missed_at") else ""
    if r["schedule"]["repeat"] == "workdays":
        out["calendar_note"] = holidays.note(dt.date.today().year)
    if r["schedule"]["repeat"] == "new_file":
        out["watch_error"] = (r.get("watch") or {}).get("error", "")
        out["pending"] = sorted((r.get("watch") or {}).get("pending") or {})
    out.pop("watch", None)
    return out


def context(store: Store) -> str:
    rs = store.routine_list()
    if not rs:
        return ""
    parts = [f"{r['title']}（{describe(r['schedule'])}{'，已暂停' if not r['enabled'] else ''}）" for r in rs]
    return ("[例行任务] 已经设好、到点自动做的：" + "、".join(parts)
            + "。用户要改时间、改做法或者停掉，用 schedule_routine 带同一个标题。")


ROUTINE_NOTE = ("[例行任务] 这一轮是{how}的例行任务「{title}」（{when}），不是用户刚说的话，用户这会儿多半不在电脑前。"
                "照学会的做法做：要处理的是这一次的新数据（{which}），找不到就直说没找到、列出你看到了哪些文件，"
                "不要拿上次的文件凑。拿不准的地方不要猜，用 ask_user 问，用户回来会看到。"
                "网站要登录、要验证就照常调 browser_login，用户回来会登；要操作的桌面软件没开，用 ask_user 请用户打开，不要绕别的路。"
                "做完照常用一两句话说结果。")


def note(r: dict) -> str:
    """例行任务那一轮贴在用户消息前的说明。新文件触发的要写明是哪几份。"""
    spec = r["schedule"]
    if spec["repeat"] != "new_file":
        return ROUTINE_NOTE.format(how="按时自动开始", title=r["title"], when=describe(spec), which="今天 / 本周 / 本月的文件")
    files = r.get("new_files") or []
    if files:
        names = "、".join(f"《{n}》" for n in files[:MAX_NEW_FILES])
        more = f"等 {len(files)} 份" if len(files) > MAX_NEW_FILES else ""
        which = f"这次新来的是 {spec['folder']} 里的 {names}{more}，就处理这几份"
    else:
        which = f"这次是用户点了「现在做一次」：处理 {spec['folder']} 里最新的那份（按修改时间）"
    return ROUTINE_NOTE.format(how="新文件一到自动开始", title=r["title"], when=describe(spec), which=which)


def _card(title: str, instruction: str, spec: dict, scope: Scope, old: dict | None) -> dict:
    files = [p.name or str(p) for p in (*scope.folders, *scope.files, *scope.saved)]  # 聊天模式的人看名字，路径太长
    items = [f"什么时候：{describe(spec)}"
             + (f"（{holidays.note(dt.date.today().year)}）" if spec["repeat"] == "workdays" else "")
             + ("（文件放进去半分钟左右开始；现在已经在里面的不算，同名文件被换成新的也算）" if spec["repeat"] == "new_file" else ""),
             f"每次做：{instruction}"]
    items.append("能用的文件：" + ("、".join(files) if files else "没有（只能把结果新建在桌面、文稿、下载）"))
    items.append(f"前 {TRIAL_RUNS} 次做完都会提醒你看一眼；删除、提交、发送这类动作每次都先等你点头")
    tray = "菜单栏" if platform.system() == "Darwin" else "托盘"
    # 核心不知道外壳里点关闭按钮是收到托盘还是退出（设置「常规」），只说不随设置变的那半句
    items.append(f"轻舟 开着（包括收在{tray}里）才会按时做；电脑关着错过了，打开后问你要不要补做")
    return {"title": f"{'改' if old else '设'}成例行任务「{title}」，可以吗？", "items": items, "always": True,
            "allow_label": "好，按时做" if not old else "好，就这样改", "deny_label": "先不用",
            "deny_pill": "没设", "deny_text": "没有设成例行任务。要设随时说一声。"}


def routine_tools(store: Store) -> list[Tool]:
    def parse(a: dict, ctx: ToolContext):
        title = str(a.get("title") or "").strip()[:40]
        old = store.routine_find(title) if title else None
        if a.get("cancel"):
            return title, None, None, old
        instruction = str(a.get("instruction") or "").strip()[:400] or (old or {}).get("instruction", "")
        spec, err = normalize(a)
        return title, instruction, spec if not err else err, old

    def precheck(a: dict, ctx: ToolContext) -> str | None:
        title, instruction, spec, old = parse(a, ctx)
        if not title:
            return "要给 title"
        if a.get("cancel"):
            return None if old else f"没有叫「{title}」的例行任务"
        if isinstance(spec, str):
            return spec
        if spec["repeat"] == "new_file":
            p = Path(spec["folder"]).expanduser()
            if not any(p == f or f in p.parents for f in ctx.scope.folders):
                return ("folder 要是用户拖进这个对话的文件夹（或它里面的子文件夹）。新文件会出现在别的文件夹里时，"
                        "先请用户把那个文件夹拖进来")
            if not p.is_dir():
                return f"文件夹 {p} 不存在"
        if not instruction:
            return "要给 instruction：每次到点要做的事，照用户会怎么说来写"
        if not old and len(store.routine_list()) >= MAX_ROUTINES:
            return f"已经有 {MAX_ROUTINES} 个例行任务了，先停掉不用的"
        if not old and not procedures.best_match(store.proc_list(), f"{title} {instruction}"):
            return "这件事还没有学会的做法。先把它做成一次，用 save_procedure 存下做法，再设成例行任务"
        return None

    def confirm(a: dict, ctx: ToolContext) -> dict | None:
        title, instruction, spec, old = parse(a, ctx)
        if a.get("cancel"):
            return {"title": f"停掉例行任务「{title}」，可以吗？", "body": "以后到点不再自动做，学会的做法还留着。",
                    "always": True, "allow_label": "停掉", "deny_label": "先留着", "deny_pill": "没停",
                    "deny_text": "例行任务照旧。"}
        return _card(title, instruction, spec, ctx.scope, old)

    def run(a: dict, ctx: ToolContext) -> ToolResult:
        title, instruction, spec, old = parse(a, ctx)
        if a.get("cancel"):
            store.routine_delete(old["id"])
            return ToolResult(f"已停掉例行任务「{title}」")
        proc = procedures.best_match(store.proc_list(), f"{title} {instruction}")
        scope = ctx.scope.to_json()
        if old and not (scope.get("folders") or scope.get("files") or scope.get("saved")):
            scope = old["scope"]  # 在没给文件的对话里改时间：别把原来的文件范围清掉
        if spec["repeat"] == "new_file":
            spec["folder"] = str(Path(spec["folder"]).expanduser())
            nxt, seen = None, watch.listing(spec["folder"], spec["pattern"]) or {}  # 现在已经在里面的不算
        else:
            nxt, seen = next_run(spec, dt.datetime.now()).timestamp(), None
        r = store.routine_save(title=title, instruction=instruction, schedule=spec, scope=scope,
                               proc_id=proc["id"] if proc else (old or {}).get("proc_id", ""),
                               next_at=nxt, source_session=ctx.session_id, rid=old["id"] if old else None,
                               watch={"seen": seen} if seen is not None else {})
        when = f"下一次是 {fmt_when(r['next_at'])}" if r["next_at"] else f"现在里面的 {len(seen or {})} 个文件不算，之后来的才做"
        return ToolResult(f"{'已改好' if old else '已设好'}例行任务「{title}」：{describe(spec)}，{when}。"
                          "回复里用一句话告诉用户什么时候会做、在侧栏「例行任务」里能看到")

    return [Tool(_fn(
        "schedule_routine",
        "把一件已经学会做法的事设成例行任务：到点自动开一个对话照着做。用户说这件事每天 / 每周 / 每月都要做"
        "（「每天早上」「每周一」「月底」「以后每次」），或者同一个做法已经照着做过两三次，做完、存好做法之后就用它提议，不用先问；"
        "界面会弹卡片让用户确认。没做成过的事不设。用户要改时间或停掉，用同一个 title 再调（停掉给 cancel=true）。"
        "每次到点用的是这个对话里用户给的文件和文件夹：每次的新文件会出现在某个文件夹里时，要用户把那个文件夹拖进来再设。"
        "新文件什么时候到不固定（上游发来了才能做，如日报、对方报上来的表）用 repeat=new_file：folder 填那个文件夹，"
        "pattern 填新文件名的样子（如「销售日报-*.xlsx」），要让做出来的结果文件对不上 pattern，免得自己触发自己。",
        {"title": {"type": "string", "description": "例行任务的名字，和学会的做法的标题对得上，如「销售日报汇总」"},
         "instruction": {"type": "string", "description": "每次到点要做的事，照用户会怎么说来写，带上输入在哪、结果放哪，"
                                                          "如「把下载文件夹里今天的销售日报汇总进桌面的《日报汇总.xlsx》」"},
         "repeat": {"type": "string", "enum": list(REPEATS),
                    "description": "workdays 工作日 / daily 每天 / weekly 每周 / monthly 每月 / new_file 文件夹里来了新文件就做"},
         "folder": {"type": "string", "description": "new_file 用：新文件会出现在哪个文件夹（完整路径，用户给你的文件夹或它的子文件夹）"},
         "pattern": {"type": "string", "description": "new_file 用：新文件名的样子，* 代表任意字，如「销售日报-*.xlsx」；不填 = 来了任何文件都做"},
         "time": {"type": "string", "description": "按时间做的：几点，24 小时制，如「09:00」。用户没说就挑上班后不久的 09:00"},
         "weekday": {"type": "integer", "description": "每周做的：1 = 周一 … 7 = 周日"},
         "day": {"type": "integer", "description": "每月做的：几号（1–31），-1 = 月底最后一天"},
         "cancel": {"type": "boolean", "description": "true = 停掉这个例行任务"}},
        ["title"]),
        run, "schedule", lambda a: (f"停掉了例行任务：{a.get('title', '')}" if a.get("cancel")
                                  else f"设了例行任务：{str(a.get('title') or '')[:40]}"),
        confirm=confirm, precheck=precheck)]


class Scheduler:
    """每 20 秒看一次有没有到点的。start 由 server 传进来：开对话、开轮次，返回 (session_id, turn_id)。"""

    def __init__(self, store: Store, start: Callable[[dict], Awaitable[tuple[str, str] | None]], every: float = 20,
                 on_event: Callable[[dict], None] = lambda ev: None):
        self.store, self.start, self.every, self.on_event = store, start, every, on_event
        self.task: asyncio.Task | None = None
        self._last: dict[str, watch.Listing] = {}  # 新文件触发：上一次看到的变化，两次一样才算写完了

    def launch(self) -> None:
        for r in self.store.routine_list():  # 上次退出时还在跑的那次已经死了（同 store.mark_interrupted）
            if r["last_status"] == "running":
                self.store.routine_update(r["id"], last_status="interrupted")
        self.task = asyncio.create_task(self._loop())

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:  # noqa: BLE001 — 调度器不能因为一条坏数据整个停掉
                log.exception("例行任务调度出错")
            await asyncio.sleep(self.every)

    async def tick(self, now: float | None = None) -> list[str]:
        now = now or time.time()
        started = []
        for r in self.store.routine_list():
            if r["enabled"] and r["schedule"]["repeat"] == "new_file":
                if await self._watch(r, now):
                    started.append(r["id"])
                continue
            if not r["enabled"] or not r["next_at"] or r["next_at"] > now:
                continue
            nxt = next_run(r["schedule"], dt.datetime.fromtimestamp(now)).timestamp()
            due = latest_due(r["schedule"], r["next_at"], now)  # 关了几天：只看最近该做的那次
            if now - due > LATE_S:
                offer = now - due <= OFFER_S
                self.store.routine_update(r["id"], next_at=nxt, last_at=due, last_status="missed", last_session="",
                                          missed_at=due if offer else 0)
                if offer:
                    self.on_event({"type": "routine_missed", "routine_id": r["id"], "title": r["title"],
                                   "when": fmt_when(due)})
                continue
            self.store.routine_update(r["id"], next_at=nxt)  # 先挪走，开轮次出错也不会每 20 秒重试一次
            if await self.run(r, now):
                started.append(r["id"])
        return started

    async def _watch(self, r: dict, now: float) -> bool:
        spec, st = r["schedule"], dict(r.get("watch") or {})
        if r["last_status"] == "running":  # 上一批还在做：新来的留着，做完下一次看
            return False
        cur = await asyncio.to_thread(watch.listing, spec["folder"], spec.get("pattern", ""))
        if cur is None:
            if not st.get("error"):
                self.store.routine_update(r["id"], watch={**st, "error": "文件夹现在打不开（被挪走了，或者共享盘没连上）"})
            return False
        if st.get("error"):
            st["error"] = ""
            self.store.routine_update(r["id"], watch=st)
        new = watch.changed(st.get("seen") or {}, cur)
        if not new:
            self._last.pop(r["id"], None)
            return False
        if self._last.get(r["id"]) != new:  # 还在往里放 / 还在写：等下一次看是不是停了
            self._last[r["id"]] = new
            return False
        self._last.pop(r["id"], None)
        st["seen"] = {**(st.get("seen") or {}), **new}  # 先记下：开轮次出错也不会每 20 秒重来一遍
        newest = max(v[0] for v in new.values())
        if now - newest > OFFER_S:  # 应用关着时到的、很久以前的：问一句再做
            st["pending"] = {**(st.get("pending") or {}), **new}
            self.store.routine_update(r["id"], watch=st, last_status="missed", last_at=newest, missed_at=newest)
            self.on_event({"type": "routine_missed", "routine_id": r["id"], "title": r["title"], "when": fmt_when(newest),
                           "files": len(st["pending"])})
            return False
        self.store.routine_update(r["id"], watch=st)
        return await self.run(r, now, new_files=sorted(new, key=lambda k: new[k][0]))

    def finished(self, rid: str, session_id: str, turn: dict | None) -> None:
        """一次运行收尾。新文件触发的：这一轮自己新建 / 改过的文件记进 seen，不让它触发自己。"""
        self.store.routine_finished(rid, session_id, turn["status"] if turn else "error")
        r = self.store.routine_get(rid)
        if not r or r["schedule"]["repeat"] != "new_file":
            return
        folder = Path(r["schedule"]["folder"])
        mine = {Path(f["path"]).name for f in ((turn or {}).get("display") or {}).get("files") or []
                if Path(f["path"]).parent == folder}
        cur = watch.listing(folder, r["schedule"].get("pattern", "")) or {}
        if mine & set(cur):
            st = dict(r.get("watch") or {})
            st["seen"] = {**(st.get("seen") or {}), **{k: cur[k] for k in mine & set(cur)}}
            self.store.routine_update(rid, watch=st)

    async def run(self, r: dict, now: float | None = None, new_files: list[str] | None = None) -> bool:
        if r["schedule"]["repeat"] == "new_file" and new_files is None:
            # 用户点了「现在做」：有错过了在问的那批就做那批，没有就让模型处理最新的那份
            pending = (r.get("watch") or {}).get("pending") or {}
            new_files = sorted(pending, key=lambda k: pending[k][0])
            if pending:
                self.store.routine_update(r["id"], watch={**(r.get("watch") or {}), "pending": {}})
        if new_files is not None:
            r = {**r, "new_files": new_files}
        try:
            got = await self.start(r)
        except Exception as e:  # noqa: BLE001
            log.exception("例行任务没开起来")
            got, err = None, str(e)
        else:
            err = ""
        if not got:
            self.store.routine_update(r["id"], last_at=now or time.time(), last_status="error", last_session="",
                                      last_error=err or "没开起来")
            return False
        self.store.routine_update(r["id"], last_at=now or time.time(), last_status="running", last_session=got[0], last_error="",
                                  missed_at=0)  # 做了（到点的或补做的），之前问的那句就不用再问
        return True
