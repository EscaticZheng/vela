"""模型自己装的 Python 包：全放 <自己的目录>/python-packages 一处，run_python 每次都能直接 import。

为什么要它（11-09 视频剪辑评测，eval/ffmpeg_tasks.py）：电脑上没有 ffmpeg，模型想用 imageio-ffmpeg / PyAV，
可本程序自带的 Python 没有 pip（打包时删了），它就自己找路：开发环境里 ensurepip 后装进程序自己的 Python，
打包后的版本里只能去用系统里别的 Python（Mac 的 /usr/bin/python3）装进用户目录——装在哪不归我们管、
版本也对不上，也有一题给自己新建了一个虚拟环境。每个对话各装一份，装的东西会越堆越多。

所以：
- 装：install_python_packages 工具。pip 用的是 pip 的 wheel（python pip.whl/pip … 是 pip 官方支持的跑法），
  第一次从包索引下一份放进 .pip/，以后一直用这份。
- 下载源：用户 / IT 在 pip.ini / pip.conf（或 PIP_INDEX_URL）里配了就只用它（内网机多半只有自己的镜像）；
  没配就先国内镜像、PyPI 放最后，用通了的那个记在 .pip/index.txt，下次先用它。11-09 Windows 测试机上
  PyPI 的下载节点只有约 5KB/s，30MB 的 imageio-ffmpeg 装了 10 分钟没装完。
- 只装一处、不重复下：装之前先看 python-packages 里有没有，有就直接说「装过了」。不留 pip 的下载缓存
  （装好的包已经在 python-packages 里了，缓存只会多存一份、越攒越大）。
- 用：run_python 跑脚本前把这个目录接在 sys.path 最后——程序自带的包优先，pip 顺带装进来的另一份 numpy 之类
  不会把自带的盖掉（盖掉了 pandas 这些会崩）。
- 每轮的上下文里列出已经装了哪些（agent_home.context），新对话也想得起来，不会再装一遍。
"""

from __future__ import annotations

import configparser
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

PKG_DIRNAME = "python-packages"
PIP_DIRNAME = ".pip"
PYPI = "https://pypi.org/simple"
MIRRORS = (
    "https://pypi.tuna.tsinghua.edu.cn/simple",
    "https://mirrors.aliyun.com/pypi/simple",
    "https://mirrors.cloud.tencent.com/pypi/simple",
    "https://repo.huaweicloud.com/repository/pypi/simple",
    PYPI,
)
INSTALL_TIMEOUT = 600  # 所有下载源加起来最多等这么久
NET_TIMEOUT = 30
PROBE_TIMEOUT = 6
# pip 的输出里出现这些 = 连不上 / 太慢，换下一个源；「找不到这个包 / 版本」是包本身的问题，换源没用
_NET_ERR = re.compile(r"ReadTimeout|ConnectTimeout|timed out|ConnectionError|Connection reset|Max retries exceeded|"
                      r"SSLError|ProxyError|NewConnectionError|RemoteDisconnected|IncompleteRead|HTTP error 5\d\d|"
                      r"ProtocolError|Temporary failure in name resolution|getaddrinfo failed", re.I)
_PROXY_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy")

# 脚本里自己装包：pip install、ensurepip、新建虚拟环境、uv / conda。run_python 遇到就拦下，指到 install_python_packages
SELF_INSTALL = re.compile(
    r"""\bpip3?(?:\.exe)?["']?\s*(?:,\s*["'])?install\b"""  # pip install x / ["pip", "install"] / "pip3" install
    r"""|-m["']?\s*,?\s*["']?pip\b"""  # python -m pip / ["-m", "pip"]
    r"""|\bensurepip\b|\bget-pip\b|\bvirtualenv\b"""
    r"""|-m["']?\s*,?\s*["']?venv\b|\bvenv\.create\b|\bimport\s+venv\b"""
    r"""|\buv["']?\s*,?\s*["']?(?:pip|venv|add)\b|\bconda["']?\s*,?\s*["']?install\b|\bmamba\s+install\b""",
    re.I,
)


def pkg_dir(home: Path) -> Path:
    return home / PKG_DIRNAME


# 不许模型的脚本弹浏览器窗口（见 nopopup/sitecustomize.py）：命令经 PYTHONPATH 带上，run_python 由 boot 执行一遍
NOPOPUP_DIR = Path(__file__).resolve().parent / "nopopup"


def boot(home: Path | None) -> str:
    """run_python 的 -c 引导：把装包目录接在 sys.path 最后，装上「不弹浏览器窗口」，再按原样跑模型的代码
    （代码从 argv 传进来，编译时文件名仍叫 <string>，报错的行号和以前一样对得上）。"""
    extra = f"_s.path.append({str(pkg_dir(home))!r});" if home else ""
    np = NOPOPUP_DIR / "sitecustomize.py"
    if np.exists():
        extra += (f"exec(compile(open({str(np)!r},'rb').read(),{str(np)!r},'exec'),"
                  f"{{'__name__':'vela_nopopup','__file__':{str(np)!r}}});")
    return f"import sys as _s;{extra}_c=_s.argv.pop(1);del _s;exec(compile(_c,'<string>','exec'))"


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def installed(home: Path | None) -> dict[str, str]:
    """{规范化的包名: 版本}，按 python-packages 里的 *.dist-info 认。"""
    d = pkg_dir(home) if home else None
    out: dict[str, str] = {}
    if not d or not d.is_dir():
        return out
    for p in d.glob("*.dist-info"):
        m = re.match(r"(.+?)-([^-]+)\.dist-info$", p.name)
        if m:
            out[_norm(m.group(1))] = m.group(2)
    return out


def _req_name(spec: str) -> str:
    return _norm(re.split(r"[\s\[<>=!~;@]", spec.strip(), maxsplit=1)[0])


# ---------------- pip 本身 ----------------

def _pip_config() -> dict[str, str]:
    """用户 / 全局 pip 配置里的 index-url、extra-index-url、trusted-host（下 pip 的 wheel 时也走同一个镜像）。"""
    files = []
    if sys.platform == "win32":
        for k in ("APPDATA", "PROGRAMDATA"):
            if os.environ.get(k):
                files.append(Path(os.environ[k]) / "pip" / "pip.ini")
        files.append(Path.home() / "pip" / "pip.ini")
    else:
        files += [Path("/etc/pip.conf"), Path.home() / ".pip" / "pip.conf",
                  Path.home() / ".config" / "pip" / "pip.conf", Path.home() / "Library/Application Support/pip/pip.conf"]
    if os.environ.get("PIP_CONFIG_FILE"):
        files.append(Path(os.environ["PIP_CONFIG_FILE"]))
    out: dict[str, str] = {}
    for f in files:
        if not f.is_file():
            continue
        cp = configparser.ConfigParser()
        try:
            cp.read(f, encoding="utf-8")
        except (configparser.Error, OSError, UnicodeDecodeError):
            continue
        for sec in ("global", "install"):
            if cp.has_section(sec):
                out.update({k: v.strip() for k, v in cp.items(sec) if k in ("index-url", "trusted-host")})
    if os.environ.get("PIP_INDEX_URL"):
        out["index-url"] = os.environ["PIP_INDEX_URL"]
    return out


def indexes(home: Path) -> list[str]:
    """按顺序试的下载源。配了的只用配的；没配的先用上次用通的那个，再按 MIRRORS 的顺序。"""
    configured = _pip_config().get("index-url")
    if configured:
        return [configured]
    order = list(MIRRORS)
    last = home / PIP_DIRNAME / "index.txt"
    try:
        good = last.read_text(encoding="utf-8").strip()
    except OSError:
        good = ""
    if good in order:
        order.remove(good)
        order.insert(0, good)
    return order


def _remember(home: Path, index: str) -> None:
    if _pip_config().get("index-url"):
        return
    try:
        (home / PIP_DIRNAME).mkdir(parents=True, exist_ok=True)
        (home / PIP_DIRNAME / "index.txt").write_text(index, encoding="utf-8")
    except OSError:
        pass


def _fetch_pip_wheel(dest: Path, index_list: list[str] | None = None) -> Path:
    """从包索引（simple 页面，PyPI 和国内镜像都是这个格式）下最新的 pip wheel，按顺序试各个源。"""
    errors = []
    for index in index_list or [PYPI]:
        try:
            return _fetch_pip_wheel_from(dest, index)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{index}：{type(e).__name__} {e}")
    raise RuntimeError("；".join(errors))


def _fetch_pip_wheel_from(dest: Path, index: str) -> Path:
    page_url = index.rstrip("/") + "/pip/"
    with urllib.request.urlopen(page_url, timeout=PROBE_TIMEOUT) as r:
        html = r.read().decode("utf-8", "replace")
    links = re.findall(r"""href=["']([^"']*?pip-(\d+(?:\.\d+)*)-py3-none-any\.whl[^"']*)["']""", html)
    if not links:
        raise RuntimeError(f"{page_url} 里没找到 pip 的安装包")
    href, _ = max(links, key=lambda x: tuple(int(n) for n in x[1].split(".")))
    url = urllib.parse.urljoin(page_url, href.split("#")[0])
    dest.mkdir(parents=True, exist_ok=True)
    out = dest / Path(urllib.parse.urlparse(url).path).name
    tmp = out.with_suffix(".part")
    with urllib.request.urlopen(url, timeout=NET_TIMEOUT) as r:
        tmp.write_bytes(r.read())
    tmp.replace(out)
    return out


def pip_command(python: str, home: Path) -> list[str]:
    """能用的 pip：自己目录里留着的 wheel → 没有就下一份（以后一直用它）。不用程序自带 Python 里的 pip——
    打包版没有，开发环境里有也不该往那里装。"""
    pdir = home / PIP_DIRNAME
    wheels = sorted(pdir.glob("pip-*-py3-none-any.whl")) if pdir.is_dir() else []
    whl = wheels[-1] if wheels else _fetch_pip_wheel(pdir, indexes(home))
    return [python, "-I", str(whl / "pip")]


def _env() -> dict[str, str]:
    from .tools import _child_env

    env = {**_child_env(), "PYTHONIOENCODING": "utf-8", "PIP_DISABLE_PIP_VERSION_CHECK": "1", "PIP_NO_INPUT": "1"}
    env.update({k: os.environ[k] for k in _PROXY_KEYS if k in os.environ})
    return env


def install(python: str, home: Path, specs: list[str]) -> str:
    """装进 python-packages。已经装过的跳过；返回给模型看的说明。"""
    specs = [s.strip() for s in specs if s and s.strip()]
    if not specs:
        return "错误：没说要装哪个包"
    have = installed(home)
    todo = [s for s in specs if _req_name(s) not in have or re.search(r"[<>=!~]", s)]
    skipped = [f"{s}（{have[_req_name(s)]}）" for s in specs if s not in todo]
    if not todo:
        return f"都装过了，直接 import 就行：{'、'.join(skipped)}。装在 {pkg_dir(home)}"
    try:
        pip = pip_command(python, home)
    except Exception as e:  # noqa: BLE001
        return (f"错误：拿不到 pip（{type(e).__name__}: {e}）。多半是这台电脑连不上 Python 包的下载源"
                "（内网机要在 pip.ini 里配镜像）。照实告诉用户这一步做不了、缺的是什么，不要换别的 Python 去装。")
    target = pkg_dir(home)
    target.mkdir(parents=True, exist_ok=True)
    base = [*pip, "install", "--target", str(target), "--no-cache-dir", "--only-binary=:all:",
            "--no-warn-script-location", "--upgrade", "--timeout", "20", "--retries", "2"]
    cfg = _pip_config()
    for h in (cfg.get("trusted-host") or "").split():
        base += ["--trusted-host", h]
    deadline = time.monotonic() + INSTALL_TIMEOUT
    tried: list[str] = []
    tail = ""
    r = None
    for index in indexes(home):
        left = deadline - time.monotonic()
        if left < 20:
            break
        tried.append(index)
        # --index-url 只在没配的时候给：配了的由 pip 自己读配置（连同 extra-index-url、证书这些一起生效）
        cmd = [*base, *([] if cfg.get("index-url") else ["--index-url", index]), *todo]
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=left, env=_env(), cwd=str(home),
                               stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            r, tail = None, f"{index} 超时"
            continue
        out = (r.stdout + r.stderr).decode("utf-8", "replace")
        if r.returncode == 0:
            _remember(home, index)
            break
        tail = "\n".join(ln for ln in out.splitlines() if ln.strip())[-2500:]
        if not _NET_ERR.search(out):  # 包本身的问题（没有这个包、没有本机能用的版本），换源也一样
            return (f"错误：安装失败（退出码 {r.returncode}，下载源 {index}）。\n{tail}\n"
                    "这个包没有本机能用的版本时，照实告诉用户，不要换别的 Python 去装。")
    if r is None or r.returncode:
        return (f"错误：试了 {len(tried)} 个下载源都没装上（{'、'.join(tried)}）。\n{tail}\n"
                "多半是这台电脑连不上 Python 包的下载源或网太慢（内网机要请 IT 在 pip.ini 里配单位的镜像）。"
                "照实告诉用户这一步做不了、缺的是什么，不要换别的 Python 去装。")
    now = installed(home)
    got = [f"{_req_name(s)} {now.get(_req_name(s), '?')}" for s in todo]
    return (f"装好了：{'、'.join(got)}" + (f"；本来就有：{'、'.join(skipped)}" if skipped else "") +
            f"。在 {target}，run_python 里直接 import（以后的对话也能用，不用再装）。"
            "包里带的可执行程序（如 imageio_ffmpeg.get_ffmpeg_exe() 给出的 ffmpeg）按它给的路径调用。")


def context_line(home: Path | None) -> str:
    have = installed(home)
    if not have:
        return ""
    names = sorted(have)
    shown = "、".join(f"{n} {have[n]}" for n in names[:40]) + (f" 等 {len(names)} 个" if len(names) > 40 else "")
    return f"[你装过的 Python 包] {shown}。run_python 里直接 import，不用再装。"
