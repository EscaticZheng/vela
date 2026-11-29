"""代码模式的命令只能写打开的文件夹（照 Claude Code 的 Bash 沙箱）：读不限，写由系统拦。

提示词里写「文件夹以外的地方碰不了」管不住命令：复现里模型 cd 到上一级去下 JDK。所以写入交给系统：
- Mac 用 sandbox-exec（Seatbelt，Claude Code 同一机制）：允许写打开的文件夹（勾成只读的仓库除外）、临时目录、
  包管理器的缓存（~/.m2、~/.npm…，不放的话 mvn / npm 第一步就坏）；读整台电脑都行——在文件夹里 grep 外面的文件是正常需求。
- Windows 没有对应的系统机制，同 Claude Code 在原生 Windows 上：不套，靠每条命令的确认卡。
- 真要写外面（装到用户目录下的某个配置），run_command 带 outside_folder=true 不套沙箱，而且每次都问用户。
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
_INSIDE = "VELA_IN_CMD_SANDBOX"
# 包管理器 / 构建工具的缓存：都是可再生的东西，写坏了删掉重来
_CACHE_DIRS = (".m2", ".gradle", ".npm", ".pnpm-store", ".yarn", ".cache", ".bun", ".cargo", "go", ".java",
               ".node-gyp", "Library/Caches", "Library/pnpm")
DENIED_HINT = ("\n[这条命令往不让写的地方写，被拦了：命令只能写打开的文件夹（标成只读的仓库除外）、临时目录和包管理器缓存，读不限。"
               "写的是只读仓库：要改它就用 propose_plan 交计划，用户批准后才能改；"
               "写的是文件夹以外：下载、生成的文件放进文件夹里，确实要写外面（例如用户让你改他家目录下的某个配置）才用 outside_folder=true 重跑，会先问用户]")


def available() -> bool:
    # 已经在沙箱里（沙箱里的命令又起了一个用到本模块的程序，比如在这个仓库里跑测试）：sandbox-exec 不能嵌套，
    # 再套会直接失败（退出码 71）；外层那个照样管着写入
    return (sys.platform == "darwin" and not os.environ.get("VELA_NO_CMD_SANDBOX") and not os.environ.get(_INSIDE)
            and Path(SANDBOX_EXEC).exists())


def _q(p: Path | str) -> str:
    return '"' + str(p).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _real(p: Path | str) -> Path:
    return Path(os.path.realpath(p))


def profile(folders: list[Path], readonly: list[Path]) -> str:
    home = Path.home()
    allow = [_real(f) for f in folders]
    tmp = _real(tempfile.gettempdir())
    # Mac 的 $TMPDIR 是 /private/var/folders/xx/yyy/T，同级的 C（缓存）也有程序写：放上一级
    allow += [tmp.parent if tmp.name == "T" else tmp, Path("/private/tmp")]
    allow += [_real(home / d) for d in _CACHE_DIRS]
    rules = ["(version 1)", "(allow default)", "(deny file-write*)",
             "(allow file-write* " + " ".join(f"(subpath {_q(p)})" for p in allow) + ")",
             '(allow file-write* (subpath "/dev"))']
    if readonly:
        rules.append("(deny file-write* " + " ".join(f"(subpath {_q(_real(r))})" for r in readonly) + ")")
    return "\n".join(rules)


def wrap(args: list[str], folders: list[Path], readonly: list[Path]) -> list[str]:
    """Mac 上把 [bash, -c, cmd] 包进沙箱；别的平台 / 没有 sandbox-exec 时原样返回。"""
    if not available() or not folders:
        return args
    return [SANDBOX_EXEC, "-p", profile(folders, readonly), "/usr/bin/env", f"{_INSIDE}=1", *args]


def looks_denied(output: str) -> bool:
    return "Operation not permitted" in output

