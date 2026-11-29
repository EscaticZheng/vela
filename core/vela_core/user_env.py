"""把用户在终端里的那套 PATH / JAVA_HOME 补进本进程，命令和开发工具探测都从 os.environ 取。

两个缺口：
- Mac 上从访达 / 程序坞打开的程序只拿到系统默认的 PATH（/usr/bin:/bin:/usr/sbin:/sbin），不读 .zshrc：
  brew、SDKMAN、nvm 装的 java / mvn / node 全被报成「没装」，模型就自己去下 JDK（一轮十几分钟）。
  问一次用户的登录 shell 拿那套变量（VS Code / Cursor 同一做法）。
- 进程的环境是启动那一刻定下的：用户照模型说的装好 JDK，Windows 安装程序改的是注册表里的 PATH，
  Mac 改的是 .zshrc，不重开 Vela 永远看不到。所以开发工具探测发现缺东西时会再调一次 refresh。
"""

from __future__ import annotations

import os
import secrets
import subprocess
import sys
import threading

KEYS = ("PATH", "JAVA_HOME", "MAVEN_HOME", "M2_HOME", "GRADLE_HOME", "GOPATH", "NODE_PATH")
_lock = threading.Lock()


def refresh() -> None:
    """失败一律静默：取不到就照旧用启动时的环境。"""
    if os.environ.get("VELA_NO_SHELL_ENV"):
        return
    with _lock:
        try:
            got = _from_registry() if sys.platform == "win32" else _from_login_shell()
        except Exception:  # noqa: BLE001
            return
        _apply(got)


def _apply(got: dict[str, str]) -> None:
    sep = os.pathsep
    for k, v in got.items():
        if not v:
            continue
        if k == "PATH":
            # 用户那套排前面，进程原有而那边没有的接在后面（外壳给的自带工具目录不能丢）
            seen, out = set(), []
            for p in v.split(sep) + os.environ.get("PATH", "").split(sep):
                key = p.lower() if sys.platform == "win32" else p
                if p and key not in seen:
                    seen.add(key)
                    out.append(p)
            os.environ["PATH"] = sep.join(out)
        else:
            os.environ[k] = v


def _from_login_shell() -> dict[str, str]:
    sh = os.environ.get("SHELL") or "/bin/zsh"
    mark = f"__NX_{secrets.token_hex(4)}__"
    script = "; ".join(f"printf '{mark}{k}=%s\\n' \"${k}\"" for k in KEYS)
    # -i 才读 .zshrc（PATH 多半设在那里）；交互配置里偶尔有卡住的东西（oh-my-zsh 问要不要更新），限时
    r = subprocess.run([sh, "-ilc", script], capture_output=True, timeout=5, stdin=subprocess.DEVNULL,
                       env={**os.environ, "DISABLE_AUTO_UPDATE": "true"})
    out: dict[str, str] = {}
    for line in r.stdout.decode("utf-8", "replace").splitlines():
        i = line.find(mark)
        if i < 0:
            continue
        k, _, v = line[i + len(mark):].partition("=")
        if k in KEYS and v.strip():
            out[k] = v.strip()
    return out


def _from_registry() -> dict[str, str]:
    import winreg

    places = [(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
              (winreg.HKEY_CURRENT_USER, "Environment")]
    vals: dict[str, list[str]] = {}
    for hive, sub in places:
        try:
            with winreg.OpenKey(hive, sub) as key:
                for k in KEYS:
                    try:
                        v, _ = winreg.QueryValueEx(key, "Path" if k == "PATH" else k)
                    except OSError:
                        continue
                    vals.setdefault(k, []).append(winreg.ExpandEnvironmentStrings(str(v)))
        except OSError:
            continue
    # PATH 是系统的 + 用户的拼起来（Windows 自己就是这么拼的）；其余的用户级盖过系统级
    return {k: (";".join(v) if k == "PATH" else v[-1]) for k, v in vals.items()}
