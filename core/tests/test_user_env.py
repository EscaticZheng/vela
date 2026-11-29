"""访达启动的 Mac 程序拿不到终端里的 PATH；用户照提示装好 JDK 后不重开也要认得出来。"""
import os
import sys

import pytest

from vela_core import project_info, user_env


def test_user_path_goes_first_and_own_entries_kept(monkeypatch):
    sep = os.pathsep
    monkeypatch.setenv("PATH", sep.join(["/usr/bin", "/app/python/bin"]))
    user_env._apply({"PATH": sep.join(["/opt/homebrew/bin", "/usr/bin"]), "JAVA_HOME": "/jdk17"})
    assert os.environ["PATH"].split(sep) == ["/opt/homebrew/bin", "/usr/bin", "/app/python/bin"]
    assert os.environ["JAVA_HOME"] == "/jdk17"


@pytest.mark.skipif(sys.platform == "win32", reason="登录 shell 只在 Mac / Linux 上问")
def test_login_shell_reads_rc_files(tmp_path, monkeypatch):
    rc = tmp_path / ".zshrc"
    rc.write_text('export PATH="/from/zshrc:$PATH"\nexport JAVA_HOME=/from/zshrc/jdk\necho 欢迎回来\n')
    monkeypatch.setenv("ZDOTDIR", str(tmp_path))
    monkeypatch.setenv("SHELL", "/bin/zsh")
    got = user_env._from_login_shell()
    assert got["PATH"].startswith("/from/zshrc:")
    assert got["JAVA_HOME"] == "/from/zshrc/jdk"


def test_missing_tool_rechecked_after_install(monkeypatch):
    installed = {"node": False}
    monkeypatch.setattr(project_info, "_TOOLS", [("node", ["node", "--version"]), ("python", None)])
    monkeypatch.setattr(project_info, "_version",
                        lambda cmd: ("22.1.0" if installed["node"] else None) if cmd[0] == "node" else "3.12.1")
    monkeypatch.setattr(project_info, "_found", {})
    monkeypatch.setattr(project_info, "_missing", None)
    refreshed = []
    monkeypatch.setattr(user_env, "refresh", lambda: refreshed.append(1))
    first = project_info.toolchain()
    assert "没装：node" in first and "不要自己下载安装" in first
    installed["node"] = True
    assert project_info.toolchain() == first  # 20 秒内不重查，每轮都查 --version 太慢
    monkeypatch.setattr(project_info, "_checked_at", project_info._checked_at - project_info.RECHECK_S - 1)
    after = project_info.toolchain()
    assert "node 22.1.0" in after and "没装" not in after
    assert len(refreshed) == 2  # 重查前先重新取了一遍用户的 PATH
