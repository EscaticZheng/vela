"""收口对账：模型要结束这一轮时，只核对几条和事实硬冲突的情况，命中就让它再走一步。

不做复杂的意图分类或逐条对账（误报多、常逼模型多说废话），只核对 4 条硬冲突。
这里只留不用猜用户意图、直接拿本轮工具结果就能判的四条：

1. 空回复：最后一步什么都没说就结束了。
2. 话停在冒号上：「现在开始逐个修改：」后面什么都没有，也没调工具——说了要做没做。
3. 说做完了，但本轮没有任何改动类操作成功过（用户问「保存了吗」这种问句不查，说的是以前的事）。
4. 说做完了，但有改动类操作最后是失败的、或只落地了一部分（同一个文件后来完整写成功了就不算），回复里又没提。
5. 说把文档通读 / 读完了，但程序记的阅读进度（longdoc.Ledger）显示这一轮碰过的长文档还有一截没读，回复里又没交代只看了哪部分。
   只认「通读、读完、逐页」这类说自己读过的话；「全文搜索没有」不算（搜是搜了全文的）。这一轮跑过脚本 / 命令的也不查：
   27B 实测它会写脚本把整份文档过一遍，那不经过 read_file，账本里看不到。

一轮最多提醒一次；提醒的话写成「核对结果」，不是指责，留出「说的是别的事就照原样回答」的出口。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

SIDE_EFFECT = ("write", "exec", "web", "desktop")

# 「已保存」「全部改好了」「都完成了」「搞定」：说自己做完了某件有副作用的事
_CLAIM = re.compile(
    r"(?:已经?|都|全部|均)(?:帮你|为你|给你|帮您|为您)?"
    r"(?:完成|做好|弄好|改好|搞定|修好|修复|保存|存好|生成|写好|写入|创建|新建|建好|导出|更新|修改|整理|删除|删掉|"
    r"发送|发出|提交|填好|填写|上传|替换|移动|挪)"
    r"|(?:完成|搞定|改好|做好|算好|算出来)了"
)
# 只有「本轮动过东西」才说得出口的那几个：读完文件说「已完成分析」不算
_CLAIM_SIDE_EFFECT = re.compile(
    r"(?:已经?|都|全部|均)(?:帮你|为你|给你|帮您|为您)?"
    r"(?:保存|存好|生成|写好|写入|创建|新建|建好|导出|修改|改好|整理好|删除|删掉|发送|发出|提交|填好|上传|替换|移动|挪)"
)
# 回复里已经交代了没做成的部分。「有问题随时找我」这种客套不算；「错误 / 报错」多半是在说修好的那个 bug，也不算
_ACK = re.compile(
    r"失败|没成功|未成功|没能|未能|无法|没法|做不了|不成功|没通过|未通过|跳过|"
    r"没有?(?:完成|做|改|保存|生效|执行|写入)|未(?:完成|执行|生效|保存|写入)|还(?:没|未)|需要你"
)
# 说自己把文档读完了。「全文」「整份」单独出现不算：多半是「全文搜索」「整份文档共 300 页」
_READ_ALL = re.compile(r"通读|(?:全部|全文|整份|整篇|都|已经?)(?:读|看|阅读|过)(?:完|过了|了一遍)|读完了|看完了|逐页|逐条(?:读|看|核对|过)|从头到尾")
_READ_ACK = re.compile(r"只[读看]了|仅[读看]了|没[读看]|未[读看]|还没[读看]|尚未|没有?读|读到第|看到第|前 ?\d+ ?页|其余|剩下")
_QUESTION = re.compile(r"[?？]|吗\s*$|了没|没有?\s*$")
_FENCE = re.compile(r"```.*?(?:```|$)", re.S)
_INLINE = re.compile(r"`[^`\n]*`|「[^」\n]*」|“[^”\n]*”|\"[^\"\n]*\"")


@dataclass
class Call:
    name: str
    kind: str
    target: str  # 写文件按路径；命令 / 网页操作只看最后一次，这里留空
    ok: bool
    denied: bool = False
    partial: bool = False  # 写成了，但有一部分没落地


def _prose(text: str) -> str:
    """去掉代码和引号里的内容：引用的原文、命令输出里的「已完成」不是模型在说自己。"""
    return _INLINE.sub("", _FENCE.sub("", text or ""))


def _unresolved(calls: list[Call]) -> list[str]:
    """最后仍是失败的改动类操作。写文件：同一路径后来成功过就算补上了。命令 / 网页：只看本轮最后一次。"""
    out: list[str] = []
    last_ok: dict[str, bool] = {}
    for c in calls:
        if c.kind == "write" and c.target and not c.denied:
            last_ok[c.target] = c.ok and not c.partial  # 只改成一部分也不算补上
    out += [p for p, ok in last_ok.items() if not ok]
    # 没有路径的写类（run_python）：和命令一样只看本轮最后一次。10-31 它三次全失败，回复照样「算好了」
    loose = [c for c in calls if c.kind == "write" and not c.target and not c.denied]
    if loose and not loose[-1].ok:
        out.append(loose[-1].name)
    for kind in ("exec", "web", "desktop"):
        mine = [c for c in calls if c.kind == kind and not c.denied]
        if mine and not mine[-1].ok:
            out.append(mine[-1].target or mine[-1].name)
    return out


def _coverage(prose: str, calls: list[Call], unread: list[str]) -> str | None:
    if not unread:
        return None
    m = _READ_ALL.search(prose)
    if not m or _READ_ACK.search(prose):
        return None
    if any(c.ok and (c.kind == "exec" or c.name == "run_python") for c in calls):
        return None  # 脚本可能把整份过了一遍，账本看不到
    return (f"[核对结果：回复里写着「{m.group(0)}」，但程序记的阅读进度是——{'；'.join(unread[:3])}。"
            "要对整份文档下结论，先把没读的读完（很长就用 digest_document）；如果结论只基于读过的部分，"
            "在回复里写明只看了哪些部分。没读的部分确实和用户的问题无关，照原样回答即可。]")


def check(*, last_content: str, calls: list[Call], user_text: str, unread: list[str] | None = None) -> str | None:
    """返回要追加给模型的核对提醒；None = 放行。unread：这一轮碰过、还没读完的长文档（Ledger.unread）。"""
    if not (last_content or "").strip():
        if not calls:
            return None  # 连工具都没调、一个字没说：模型那边出了问题，再催一遍也一样，交给界面的空回复兜底
        return ("[核对结果：你这一步没有给用户任何回复就结束了。用几句话告诉用户结果——做了什么、东西在哪、"
                "有没有没做成的。这只是补一段回复，不用再调工具。]")

    prose = _prose(last_content).strip()
    lines = [ln.strip() for ln in prose.splitlines() if ln.strip()]
    if lines and re.search(r"[：:]$|(?:\.\.\.|…)$", lines[-1]):
        return (f"[核对结果：你的回复停在「{lines[-1][-30:]}」，后面没有内容，这一步也没有调工具。"
                "要做就直接调工具接着做；做不了就跟用户说明原因。]")

    coverage = _coverage(prose, calls, unread or [])
    claim = _CLAIM.search(prose)
    if not claim or _ACK.search(prose):
        return coverage
    succeeded = [c for c in calls if c.kind in SIDE_EFFECT and c.ok and not c.denied]
    if not succeeded and _CLAIM_SIDE_EFFECT.search(prose) and not _QUESTION.search(user_text.strip()):
        return (f"[核对结果：回复里写着「{claim.group(0)}」，但这一轮没有成功执行任何改文件、运行、网页或桌面软件上的操作。"
                "如果这件事其实还没做，现在就去做；如果这句话说的是之前几轮已经做好的事，照原样回答即可。]")
    bad = _unresolved(calls)
    if bad:
        names = "、".join(b.replace("\\", "/").rsplit("/", 1)[-1][:60] for b in bad[:5])
        return (f"[核对结果：回复里写着「{claim.group(0)}」，但这些操作最后一次失败了或只改成了一部分，之后也没有补上：{names}。"
                "（只改成一部分的，看那一步结果里「没落地的」）"
                "如果它们还要做，就接着做；如果不影响结果，在回复里跟用户说清楚哪部分没做成、为什么。]")
    return coverage
