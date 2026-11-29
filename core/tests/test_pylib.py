"""模型自己装的 Python 包：只装进 <自己的目录>/python-packages 一处，装过的不再装，run_python 直接 import。"""
import asyncio

import pytest

from vela_core import agent_home, pylib
from vela_core.llm import StepResult
from test_agent_loop import call, run

SELF = [
    'import subprocess, sys\nsubprocess.run([sys.executable, "-m", "pip", "install", "imageio-ffmpeg"])',
    "subprocess.run(['/usr/bin/python3','-m','pip','install','av'])",
    'os.system("pip install moviepy")',
    'subprocess.run(["pip3", "install", "av"])',
    "subprocess.run([sys.executable, '-m', 'ensurepip', '--upgrade'])",
    "subprocess.run([sys.executable, '-m', 'venv', venv])",
    "import venv\nvenv.create('x', with_pip=True)",
    'subprocess.run(["uv","pip","install","--system","av"])',
    "os.system('conda install ffmpeg')",
]
NOT_SELF = [
    "import imageio_ffmpeg\nprint(imageio_ffmpeg.get_ffmpeg_exe())",
    "pipeline = build_pipeline()\nprint('pip', len(pipeline))",
    "df.to_excel('安装清单.xlsx')  # pip 版本号一列",
    "s = 'install guide'",
]


@pytest.mark.parametrize("code", SELF)
def test_self_install_is_caught(code):
    assert pylib.SELF_INSTALL.search(code)


@pytest.mark.parametrize("code", NOT_SELF)
def test_ordinary_code_is_not_caught(code):
    assert not pylib.SELF_INSTALL.search(code)


def _fake_pkg(home, name="imageio_ffmpeg", ver="0.6.0"):
    d = pylib.pkg_dir(home)
    (d / name).mkdir(parents=True)
    (d / name / "__init__.py").write_text(f"VERSION = {ver!r}\n")
    (d / f"{name}-{ver}.dist-info").mkdir()


def test_already_installed_is_not_downloaded_again(tmp_path, monkeypatch):
    home = agent_home.ensure(tmp_path)
    _fake_pkg(home)
    monkeypatch.setattr(pylib, "pip_command", lambda *a: pytest.fail("装过了还去拿 pip"))
    out = pylib.install("python", home, ["imageio-ffmpeg"])
    assert out.startswith("都装过了") and "0.6.0" in out
    assert "imageio-ffmpeg 0.6.0" in pylib.context_line(home)


def test_no_pip_reachable_says_so_and_forbids_other_pythons(tmp_path, monkeypatch):
    home = agent_home.ensure(tmp_path)

    def boom(*a):
        raise OSError("连不上")

    monkeypatch.setattr(pylib, "_fetch_pip_wheel", boom)
    out = pylib.install("python", home, ["av"])
    assert out.startswith("错误") and "不要换别的 Python" in out


def test_run_python_refuses_pip_install_before_any_card(tmp_path):
    script = [StepResult(tool_calls=[call("run_python", {"plan": ["装 av"], "code": SELF[0]})]),
              StepResult(content="好")]
    cards = []
    _, _, _, llm = run(tmp_path, script, lambda ev, ctl: cards.append(ev) if ev["type"] == "confirm" else None)
    out = [m for m in llm.seen[1] if m["role"] == "tool"][0]["content"]
    assert out.startswith("错误") and "install_python_packages" in out and not cards


def test_run_python_imports_from_own_packages_and_keeps_line_numbers(tmp_path):
    """装好的包接在 sys.path 最后；报错的行号仍是模型代码里的行号；__name__ 还是 __main__。"""
    home = tmp_path / "agent"
    _fake_pkg(home, "mypkg_x", "1.0")
    code = "import mypkg_x, sys\nprint(mypkg_x.VERSION, __name__, sys.path[-1].endswith('python-packages'))\n1/0\n"
    script = [StepResult(tool_calls=[call("run_python", {"plan": ["算"], "code": code})]), StepResult(content="好")]
    _, _, _, llm = run(tmp_path, script, perm="auto")
    out = [m for m in llm.seen[1] if m["role"] == "tool"][0]["content"]
    assert "1.0 __main__ True" in out
    assert 'line 3' in out and "ZeroDivisionError" in out


def test_install_tool_without_folder_and_skips_card_when_installed(tmp_path, monkeypatch):
    home = agent_home.ensure(tmp_path)
    _fake_pkg(home)
    script = [StepResult(tool_calls=[call("install_python_packages", {"packages": ["imageio-ffmpeg"], "why": "剪视频"})]),
              StepResult(content="好")]
    cards = []
    _, _, _, llm = run(tmp_path, script, lambda ev, ctl: cards.append(ev) if ev["type"] == "confirm" else None)
    out = [m for m in llm.seen[1] if m["role"] == "tool"][0]["content"]
    assert out.startswith("都装过了") and not cards


def test_install_tool_asks_first_when_it_will_download(tmp_path, monkeypatch):
    monkeypatch.setattr(pylib, "install", lambda py, home, specs: "装好了：av 13")
    script = [StepResult(tool_calls=[call("install_python_packages", {"packages": ["av"], "why": "没有 ffmpeg，剪视频要用"})]),
              StepResult(content="好")]
    cards = []

    def on(ev, ctl):
        if ev["type"] == "confirm":
            cards.append(ev)
            asyncio.get_event_loop().call_soon(ctl.resolve_confirm, ev["id"], True, False)

    _, _, _, llm = run(tmp_path, script, on)
    assert cards and "av" in cards[0]["title"] and "轻舟 自己的目录" in cards[0]["body"]
    assert "装好了" in [m for m in llm.seen[1] if m["role"] == "tool"][0]["content"]


def test_context_lists_downloaded_tools_and_packages(tmp_path):
    home = agent_home.ensure(tmp_path)
    (home / "tools" / "ffmpeg").mkdir(parents=True)
    (home / "tools" / "ffmpeg" / "ffmpeg-darwin-arm64").write_bytes(b"x")
    (home / "tools" / "empty").mkdir()
    _fake_pkg(home)
    ctx = agent_home.context(home)
    assert "[你下载过的工具]" in ctx and "ffmpeg-darwin-arm64" in ctx and "empty" not in ctx
    assert "[你装过的 Python 包] imageio-ffmpeg 0.6.0" in ctx


def _alive(pid: int) -> bool:
    import os
    import subprocess
    import sys
    if sys.platform == "win32":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}"], capture_output=True, text=True).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # 僵尸也算死了
    st = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(st) and not st.startswith("Z")


def test_timeout_kills_what_the_script_started(tmp_path):
    """11-09 Windows：脚本超时只杀了 Python，它起的 ffmpeg 留在后台接着跑、占着文件。"""
    import time
    code = ("import subprocess, sys, time\n"
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "open('child.pid', 'w').write(str(p.pid))\n"
            "print('started', flush=True)\n"
            "time.sleep(60)\n")
    script = [StepResult(tool_calls=[call("run_python", {"plan": ["跑"], "code": code, "timeout_seconds": 5})]),
              StepResult(content="好")]
    t0 = time.time()
    _, _, _, llm = run(tmp_path, script, folder=tmp_path, perm="bypass")
    out = [m for m in llm.seen[1] if m["role"] == "tool"][0]["content"]
    assert time.time() - t0 < 30
    assert "超过 5 秒" in out and "连同它启动的程序" in out and "started" in out
    pid = int((tmp_path / "child.pid").read_text())
    for _ in range(20):
        if not _alive(pid):
            break
        time.sleep(0.2)
    assert not _alive(pid)


def test_script_gets_no_stdin(tmp_path):
    """ffmpeg 没写 -y 时问「Overwrite? [y/N]」：stdin 是空的就直接读到结尾，不会一直等。"""
    code = "import sys\nprint('got', repr(sys.stdin.read()))"
    script = [StepResult(tool_calls=[call("run_python", {"plan": ["读"], "code": code, "timeout_seconds": 5})]),
              StepResult(content="好")]
    _, _, _, llm = run(tmp_path, script, folder=tmp_path, perm="bypass")
    assert "got ''" in [m for m in llm.seen[1] if m["role"] == "tool"][0]["content"]


def test_mirrors_first_and_remember_the_one_that_worked(tmp_path, monkeypatch):
    home = agent_home.ensure(tmp_path)
    monkeypatch.setattr(pylib, "_pip_config", lambda: {})
    order = pylib.indexes(home)
    assert order[0] != pylib.PYPI and order[-1] == pylib.PYPI
    pylib._remember(home, pylib.MIRRORS[2])
    assert pylib.indexes(home)[0] == pylib.MIRRORS[2] and len(pylib.indexes(home)) == len(pylib.MIRRORS)


def test_configured_index_is_the_only_one(tmp_path, monkeypatch):
    home = agent_home.ensure(tmp_path)
    monkeypatch.setattr(pylib, "_pip_config", lambda: {"index-url": "http://pypi.corp.local/simple"})
    assert pylib.indexes(home) == ["http://pypi.corp.local/simple"]


def _fake_pip(monkeypatch, outcomes):
    """outcomes：按顺序每次 pip 的 (退出码, 输出)；记下每次用的 --index-url。"""
    import subprocess
    used = []

    class R:
        def __init__(self, code, out):
            self.returncode, self.stdout, self.stderr = code, out.encode(), b""

    def fake_run(cmd, **kw):
        used.append(cmd[cmd.index("--index-url") + 1] if "--index-url" in cmd else "")
        code, out = outcomes[len(used) - 1]
        return R(code, out)

    monkeypatch.setattr(pylib, "pip_command", lambda py, home: ["python", "-I", "pip.whl/pip"])
    monkeypatch.setattr(pylib, "_pip_config", lambda: {})
    monkeypatch.setattr(subprocess, "run", fake_run)
    return used


def test_network_error_moves_to_next_mirror(tmp_path, monkeypatch):
    home = agent_home.ensure(tmp_path)
    used = _fake_pip(monkeypatch, [(1, "ReadTimeoutError: HTTPSConnectionPool(...): Read timed out."), (0, "Successfully installed")])
    out = pylib.install("python", home, ["av"])
    assert used == list(pylib.MIRRORS[:2]) and out.startswith("装好了")
    assert pylib.indexes(home)[0] == pylib.MIRRORS[1]  # 记住用通的那个


def test_missing_package_does_not_try_every_mirror(tmp_path, monkeypatch):
    home = agent_home.ensure(tmp_path)
    used = _fake_pip(monkeypatch, [(1, "ERROR: No matching distribution found for nosuchpkg")])
    out = pylib.install("python", home, ["nosuchpkg"])
    assert len(used) == 1 and out.startswith("错误") and "No matching distribution" in out


def test_all_mirrors_down_says_so(tmp_path, monkeypatch):
    home = agent_home.ensure(tmp_path)
    used = _fake_pip(monkeypatch, [(1, "Max retries exceeded with url")] * len(pylib.MIRRORS))
    out = pylib.install("python", home, ["av"])
    assert len(used) == len(pylib.MIRRORS) and f"试了 {len(pylib.MIRRORS)} 个下载源" in out and "pip.ini" in out
