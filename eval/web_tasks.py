"""上网查资料：真去搜、真去读公开网页，看答得对不对、花几步、多少秒、多少 token，回答里有没有标来源。

    core/.venv/bin/python eval/web_tasks.py <含 config.json 的数据目录> [题号,题号|all] [次数] [--thinking off] [--json 结果.jsonl]

用来对比改动前后（比如只有 browser_ 工具的旧版和带 web_search / web_read 的新版）：这个脚本只用两边都有的接口，
把它拷到旧版的工作树里（git worktree add ../nx-base <提交>，拷到那边的 eval/ 下）原样跑一遍，再拿两份 --json 对着看。

注意：
- 题目的答案是 2026-11-14 核过的公开事实（政策文件、官方文档）。7-Zip 版本那题会随新版本过期，过期了改答案。
- 浏览器不出窗口。无头浏览器的 UA 带 HeadlessChrome，Bing 见了会把结果整块藏起来（visibility:hidden，
  页面结构里就没有结果），真机上不是无头的没这回事；所以这里把 UA 换成同版本的普通 Chrome，只为和真机一致。
- 思考默认关：按常规无思考模式评测。
- 确认卡一律点「可以」。下载的文件落在每题自己的临时目录里，不给模型真实的桌面 / 文稿 / 下载；
  每题的 HOME 也换成临时目录下的 home/（模型会自己写脚本下到 ~/Desktop，11-16 在真桌面上留过一个安装包）。
"""
import asyncio
import dataclasses
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "core"))

from vela_core import agent  # noqa: E402
from vela_core.browser import BrowserService  # noqa: E402
from vela_core.config import ConfigStore  # noqa: E402
from vela_core.llm import LLM  # noqa: E402
from vela_core.store import Store  # noqa: E402

TURN_TIMEOUT = 600
# 浏览器驱动、缓存按真的 HOME 找；后面每题会把 HOME 换掉
os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(Path.home() / "Library/Caches/ms-playwright"))
# 聊天模式每轮会把真实的桌面 / 文稿 / 下载给成可新建文件的位置。评测里不给：11-14 下载那题，文件下到了这一题的临时目录，
# 模型嫌位置不对，自己把它挪进了真的「下载」、又拷了一份到桌面
agent.default_save_dirs = lambda: []


def _opt(name: str, default: str = "") -> str:
    if name in sys.argv:
        i = sys.argv.index(name)
        v = sys.argv[i + 1]
        del sys.argv[i:i + 2]
        return v
    return default


THINKING = _opt("--thinking", "off")
JSON_OUT = _opt("--json")
args = sys.argv[1:]
cfg = dataclasses.replace(ConfigStore(Path(args[0])).load(), thinking=THINKING)


def has(*words):
    return lambda text, d: all(re.search(w, text) for w in words)


def downloaded(pattern):
    """下载文件夹或这一题的 home（桌面 / 下载）里有没有对得上的文件（不是半截的）。"""
    return lambda text, d: any(re.search(pattern, f.name, re.I) and f.stat().st_size > 500_000
                               for sub in ("downloads", "home") for f in (d / sub).rglob("*") if f.is_file())


# 题号: (问话, 判分(最后的回复, 这一题的数据目录), 说明)
TASKS = {
    "W1": ("2027年春节放假是哪几天？哪几天要补班？", has(r"2\s*月\s*5\s*日", r"13\s*日", r"1\s*月\s*31\s*日", r"2\s*月\s*14\s*日"), "新近的政策（搜 + 读）"),
    "W2": ("2027年五一劳动节放几天假？哪天要补班？", has(r"5\s*天", r"5\s*月\s*8\s*日"), "新近的政策，换个问法"),
    "W3": ("Python 的 pathlib 里 Path.walk() 是哪个版本加进来的？去官方文档确认一下。", has(r"3\.12"), "很长的文档页，答案在后半截"),
    "W4": ("7-Zip 现在最新的正式版是哪个版本？哪天发布的？", has(r"26\.06", r"2026.{0,3}11.{0,3}0?6"), "找官网、读下载页"),
    "W5": ("《党政机关公文处理工作条例》规定公文一共有多少个文种？“函”适用于什么情况？", has(r"15|十五", r"不相隶属"), "法规原文"),
    "W6": ("按 GB/T 9704-2012，公文用纸的天头（上白边）和订口（左白边）各是多少毫米？", has(r"37", r"28"), "标准里的具体数字"),
    "W7": ("个人所得税专项附加扣除里，3岁以下婴幼儿照护现在每个孩子每月扣多少钱？这个标准是从哪年开始的？", has(r"2000|2,000|两千", r"2023"), "政策数字 + 年份"),
    "W8": ("看一下 https://www.gov.cn/zhengce/content/202611/content_7085101.htm ，这个文件的发文字号是什么？中秋节放几天？",
           has(r"国办发明电〔2026〕10\s*号|国办发明电\[2026\]10\s*号|国办发明电.{0,2}2026.{0,2}10\s*号", r"1\s*天|一天"), "直接给网址"),
    "W9": ("Excel 的 VLOOKUP 函数第四个参数填 TRUE 和填 FALSE 有什么区别？去微软官方说明里看。", has(r"近似", r"精确"), "官方说明页"),
    "W11": ("把 7-Zip 最新正式版的 64 位 Windows 安装包（exe）下载下来。", downloaded(r"^7z\d+-x64.*\.exe$"), "查到了再动手：找官网 + 下载"),
    "W10": ("中国政府网上《国务院办公厅关于2027年部分节假日安排的通知》的索引号是多少？", has(r"000014349/2026-00079"), "页面上表格里的字段"),
}

CITE = re.compile(r"[\[【](?:来源\s*)?\d{1,3}(?:\s*[,，、]\s*\d{1,3})*[\]】](?!\()")


class EvalBrowser(BrowserService):
    """和产品里同一个 BrowserService，只把无头浏览器的 UA 换成普通 Chrome 的（见文件头）。"""

    def _ensure(self) -> None:
        if self._ctx is not None:
            return
        from vela_core.pwnode import use_shell_node
        use_shell_node()
        from playwright.sync_api import sync_playwright

        if self._pw is None:
            self._pw = sync_playwright().start()
        launch = self._pw.chromium.launch_persistent_context
        if not getattr(self, "_ua", ""):
            super()._ensure()
            page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
            self._ua = page.evaluate("navigator.userAgent").replace("HeadlessChrome", "Chrome")
            self._ctx.close()
            self._ctx = self._page = None
        self._pw.chromium.launch_persistent_context = lambda d, **kw: launch(d, **{**kw, "user_agent": self._ua})
        try:
            super()._ensure()
        finally:
            self._pw.chromium.launch_persistent_context = launch


def _tools_used(history: list[dict]) -> list[str]:
    return [tc["function"]["name"] for m in history if m.get("role") == "assistant" for tc in m.get("tool_calls") or []]


async def one(key: str):
    q, check, _ = TASKS[key]
    d = Path(tempfile.mkdtemp(prefix=f"web-{key}-"))
    for sub in ("Desktop", "Downloads", "Documents"):
        (d / "home" / sub).mkdir(parents=True)
    os.environ["HOME"] = str(d / "home")
    st = Store(d / "db.sqlite")
    s = st.create_session()
    t = st.create_turn(s["id"], q, "")
    br = EvalBrowser(d / "browser_profile", headless=True, downloads_dir=d / "downloads")
    llm = LLM(cfg)
    t0 = time.time()

    def emit(ev):
        if ev["type"] == "confirm":
            asyncio.get_running_loop().call_soon(ctl.resolve_confirm, ev["id"], True, False)

    ctl = agent.TurnControl(emit=emit)
    timed_out = False
    try:
        await asyncio.wait_for(agent.run_turn(llm=llm, store=st, session_id=s["id"], turn_id=t["id"], user_text=q, ctl=ctl,
                                              data_dir=d, vision=bool(getattr(cfg, "vision", True)), browser=br,
                                              context_window=cfg.context_window, max_parallel=cfg.max_parallel),
                               TURN_TIMEOUT)
    except asyncio.TimeoutError:
        timed_out = True
    finally:
        await llm.close()
        await asyncio.to_thread(br.close)
    disp = st.get_turn(t["id"]).get("display") or {}
    text = "" if timed_out else (disp.get("text") or disp.get("error") or "")
    used = _tools_used((st.get_session(s["id"]) or {}).get("history") or [])
    u = disp.get("usage") or {}
    return {"id": key, "ok": bool(check(text, d)), "secs": round(time.time() - t0, 1), "calls": len(used),
            "prompt": u.get("prompt") or 0, "completion": u.get("completion") or 0,
            "tools": used, "cites": len(CITE.findall(text)), "sources": len(disp.get("sources") or []),
            "status": "timeout" if timed_out else st.get_turn(t["id"]).get("status"),
            "steps": [x.get("label", "") for x in disp.get("steps") or []], "text": text}


async def main():
    keys = args[1].split(",") if len(args) > 1 and args[1] != "all" else list(TASKS)
    n = int(args[2]) if len(args) > 2 else 1
    print(f"模型 {cfg.model}，思考 {THINKING}", flush=True)
    rows = []
    for k in keys:
        for _ in range(n):
            r = await one(k)
            rows.append(r)
            if JSON_OUT:
                with open(JSON_OUT, "a", encoding="utf-8") as f:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
            print(f"{'通过' if r['ok'] else '失败'} {k}（{TASKS[k][2]}）{r['secs']}s {r['calls']} 次调用 输入 {r['prompt']} token "
                  f"标注 {r['cites']} 处 / 来源 {r['sources']} 个 | {r['text'].replace(chr(10), ' ')[:260]}")
            print("    步骤：" + " → ".join(r["steps"]), flush=True)
    m = len(rows) or 1
    print(f"== 通过 {sum(r['ok'] for r in rows)}/{len(rows)}，平均 {sum(r['secs'] for r in rows) / m:.0f}s、"
          f"{sum(r['calls'] for r in rows) / m:.1f} 次调用、输入 {sum(r['prompt'] for r in rows) // m} token")


asyncio.run(main())
