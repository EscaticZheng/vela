"""模型自己的目录：<数据目录>/agent。

产品原则是「什么都让 agent 自己做」：用户甩来一个 skill 的 GitHub 地址，它得能自己下下来、以后用得上时自己想起来用。
所以这里不做「安装 skill」的功能，只补三件它自己做不到的事：
- 放得下：一个它能随便读写、不用确认、不进「本轮改动」的地方（Scope.own）。下载、解压、放哪由它自己写脚本做。
- 读得回：read_file / list_directory / run_python(cwd=…) 都认这个目录。
- 想得起：每轮扫一遍目录里的 SKILL.md（往下最多 3 层），把 name / description 带进上下文。
  只认 SKILL.md 这个约定，不规定它放在哪个子文件夹。

在这里跑别人的脚本照样过 run_python / run_command 的确认卡，手动模式下第一次跑外部代码会问用户。
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

DIRNAME = "agent"
MAX_DEPTH = 5
MAX_SKILLS = 60
DESC_CHARS = 200
INDEX_CHARS = 3000


def ensure(data_dir: Path) -> Path:
    d = Path(os.path.abspath(data_dir)) / DIRNAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def _unquote(v: str) -> str:
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        v = v[1:-1]
    return v.strip()


def frontmatter(text: str) -> dict[str, str]:
    """SKILL.md 开头 --- 之间的 name / description。只认这两项，支持 > 和 | 的多行写法；不引入 yaml。"""
    lines = text.lstrip("﻿").splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    out: dict[str, str] = {}
    key, buf = None, []
    for ln in lines[1:]:
        if ln.strip() == "---":
            break
        if ln[:1] not in (" ", "\t") and ":" in ln:
            if key:
                out[key] = " ".join(buf).strip()
            k, v = ln.split(":", 1)
            key = k.strip().lower() if k.strip().lower() in ("name", "description") else None
            v = v.strip()
            buf = [] if v in (">", "|", ">-", "|-", "") else [_unquote(v)]
        elif key:
            buf.append(ln.strip())
    if key:
        out[key] = " ".join(buf).strip()
    return {k: v for k, v in out.items() if v}


def skills(home: Path) -> list[dict]:
    found: list[dict] = []
    if not home.is_dir():
        return found
    for d, dirs, files in os.walk(home):
        rel = Path(d).relative_to(home)
        dirs[:] = sorted(
            x for x in dirs
            if not x.startswith(".") and x not in ("node_modules", "__pycache__", "dist", "build", "vendor", "python-packages")
        )
        if len(rel.parts) >= MAX_DEPTH:
            dirs[:] = []
        if "SKILL.md" not in files or not rel.parts:
            continue
        p = Path(d) / "SKILL.md"
        try:
            meta = frontmatter(p.read_text(encoding="utf-8", errors="replace")[:8000])
        except OSError:
            continue
        found.append({"name": meta.get("name") or Path(d).name, "description": meta.get("description", ""),
                      "path": str(p)})
        dirs[:] = []  # skill 里面再嵌的 SKILL.md（示例、模板）不算
        if len(found) >= MAX_SKILLS:
            break
    return found


def remove_skill(home: Path, target: str) -> bool:
    """删掉一个已安装的技能文件夹（只删 skills(home) 里认得的），顺带清理变空的父目录。"""
    if not target:
        return False
    hit = next((s for s in skills(home) if s["path"] == target or s["name"] == target), None)
    if not hit:
        return False
    skill_dir = Path(hit["path"]).parent
    shutil.rmtree(skill_dir, ignore_errors=True)
    cur = skill_dir.parent
    while cur != home and home in cur.parents:
        try:
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent
    return not skill_dir.exists()


def match_slash(home: Path | None, text: str) -> dict | None:
    """用户消息以 /技能名 开头时匹配已装的技能（兼容 /cmd 用法）。"""
    if home is None or not text:
        return None
    s_text = text.lstrip()
    if not s_text.startswith("/"):
        return None
    parts = s_text[1:].split(None, 1)
    if not parts:
        return None
    cmd = parts[0].strip().lower()
    if not cmd:
        return None
    found = skills(home)
    return (next((s for s in found if s["name"].lower() == cmd), None)
            or next((s for s in found if Path(s["path"]).parent.name.lower() == cmd), None))


TOOLS_DIRNAME = "tools"
TOOLS_MAX = 20
TOOL_FILES_MAX = 6


def tools_line(home: Path) -> str:
    """tools/ 下每个子文件夹里放了什么（只列顶层的几个文件名）。11-09 视频评测：一题下了静态版 ffmpeg 放 tools/ffmpeg，
    下一题不知道，又装了一份 imageio-ffmpeg——列出来才想得起「已经有了」。"""
    root = home / TOOLS_DIRNAME
    if not root.is_dir():
        return ""
    rows = []
    for d in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith("."))[:TOOLS_MAX]:
        files = sorted(f.name for f in d.iterdir() if not f.name.startswith("."))
        if not files:
            continue
        more = f" 等 {len(files)} 个" if len(files) > TOOL_FILES_MAX else ""
        rows.append(f"{d}（{'、'.join(files[:TOOL_FILES_MAX])}{more}）")
    if not rows:
        return ""
    return "[你下载过的工具] 这次要用的已经在这里就直接用，不要再下：" + "；".join(rows)


def context(home: Path | None, user_text: str = "") -> str:
    # 「有 Python 包带着就优先装包」：11-09 Windows 测试机上模型先去 GitHub 下 ffmpeg 静态版，15 分钟只下了 9MB，整轮超时
    if home is None:
        return ""
    head = (f"[你自己的目录] {home}：只属于你，读写都不用问用户，也不算用户文件的改动。"
            "从网上下载的东西、装的技能（skill）、你以后还要用的脚本都放这里；用户给你一个技能 / 工具的地址，"
            "或粘贴了 `/plugin install ...`、`/plugin marketplace add ...` 这类安装命令时，就是让你把那个技能 / 插件"
            "下载到这里（run_python 带 cwd 在这里跑），放好后读一遍它的说明；装好后用一两句人话告诉用户多了什么本事、"
            "平时直接怎么跟你说就能用（也可以在输入框敲 `/` 选它）。含 Node/pnpm 的插件需构建时，优先只构建脚本实际依赖的子包"
            "（或加 `--ignore-scripts` 跳过耗时的原生扩展编译）。下载的工具（比如 ffmpeg）放进一个按名字起的固定子文件夹"
            "（tools/ffmpeg），用之前先看这里有没有，有就直接用，不要每次另下一份；Python 包用 install_python_packages 装。"
            "要的工具有 Python 包带着（ffmpeg → imageio-ffmpeg）就优先这样装：走 pip 的下载源（内网多半配了镜像），"
            "比去 GitHub 下大文件快、也更下得动。装好的技能每轮都会列在下面，不用另外 remember 记「装了什么」。不要把用户的文件挪到这里。")
    from . import pylib

    pkgs = pylib.context_line(home)
    if pkgs:
        head += "\n" + pkgs
    got = tools_line(home)
    if got:
        head += "\n" + got
    found = skills(home)
    if not found:
        return head
    rows, n = [], 0
    for s in found:
        desc = s["description"][:DESC_CHARS] + ("…" if len(s["description"]) > DESC_CHARS else "")
        row = f"- {s['name']}：{desc}（{s['path']}）"
        if n + len(row) > INDEX_CHARS:
            rows.append(f"- …还有 {len(found) - len(rows)} 个，list_directory 看 {home}")
            break
        rows.append(row)
        n += len(row)
    out = (head + "\n[你装过的技能] 这次的事用得上哪个，就先 read_file 读它的 SKILL.md 再照着做；"
           "里面的相对路径和 ${CLAUDE_SKILL_DIR} 指 SKILL.md 所在的文件夹；"
           "写给别的环境的命令（bash、node、Claude 专用工具如 `Task` 子智能体）换成你有的工具做——"
           "要并行调查多个模块用 `explore`（读过 `SKILL.md` 后可分多轮派，也可在 `question` 里指定返回 JSON 等格式；"
           "分批分析文件要直接写出 `batch-N.json` 时，给子任务传 `output_file` 直接落盘到 `.ua/` 等数据目录，省去主会话搬运大段 JSON）；"
           "要展示可视化看板或网页时，电脑上有对应前端环境就用 `start_process` 在后台起服务，"
           "没有或起不来就直接生成一个读取该数据文件的单文件 HTML 页面，并在回复里用反引号写出相对路径"
           "（如 `.understand-anything/dashboard.html`）让用户点开在右侧浏览器看。用不上就别读。\n" + "\n".join(rows))
    hit = match_slash(home, user_text)
    if hit:
        out += f"\n[用户点名要用技能「{hit['name']}」] 先用 read_file 读 {hit['path']}，再照里面的说明完成用户这句的要求。"
    return out
