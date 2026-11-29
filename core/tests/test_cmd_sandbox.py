"""命令只能写打开的文件夹（照 Claude Code 的 Bash 沙箱）：读不限，写文件夹以外由系统拦；要写外面得 outside_folder 且每次问。"""
import os
from pathlib import Path

import pytest

from vela_core import cmd_sandbox
from vela_core.code_tools import code_tools, run_shell
from vela_core.scope import Scope

mac = pytest.mark.skipif(not cmd_sandbox.available(), reason="只有 Mac 有 sandbox-exec")


def _dirs(tmp_path):
    # 「文件夹以外」要真的在临时目录之外：放在家目录下一个用完就删的地方
    outside = Path.home() / f".vela_sandbox_test_{os.getpid()}"
    outside.mkdir(exist_ok=True)
    (outside / "notes.txt").write_text("外面的文件")
    proj = tmp_path / "proj"
    proj.mkdir()
    return proj, outside


@mac
def test_reads_anywhere_writes_only_in_folder(tmp_path):
    proj, outside = _dirs(tmp_path)
    try:
        sb = ([proj], [])
        code, out, _ = run_shell(f'cat "{outside}/notes.txt" && echo ok > in.txt', proj, 30, sandbox=sb)
        assert code == 0 and "外面的文件" in out and (proj / "in.txt").read_text().strip() == "ok"
        code, out, _ = run_shell(f'cd "{outside}" && echo x > jdk.tar.gz', proj, 30, sandbox=sb)
        assert code != 0 and cmd_sandbox.looks_denied(out) and not (outside / "jdk.tar.gz").exists()
        # 临时目录、包管理器缓存照常能写，不然 mvn / npm 第一步就坏
        code, out, _ = run_shell('t=$(mktemp) && echo 1 > "$t" && rm "$t" && mkdir -p ~/.m2 && touch ~/.m2/.vela_t && rm ~/.m2/.vela_t',
                                 proj, 30, sandbox=sb)
        assert code == 0, out
    finally:
        for f in outside.iterdir():
            f.unlink()
        outside.rmdir()


@mac
def test_readonly_repo_inside_folder_is_blocked(tmp_path):
    proj = tmp_path / "proj"
    (proj / "svc-b").mkdir(parents=True)
    code, out, _ = run_shell("echo x > svc-b/a.txt; echo y > b.txt", proj, 30, sandbox=([proj], [proj / "svc-b"]))
    assert not (proj / "svc-b/a.txt").exists() and (proj / "b.txt").exists()


def test_outside_folder_always_asks_and_is_not_wrapped(tmp_path):
    sc = Scope()
    sc.add(str(tmp_path))
    run = code_tools()["run_command"]
    assert "outside_folder" in run.schema["function"]["parameters"]["properties"]
    ctx = type("C", (), {"scope": sc})()
    card = run.confirm({"command": "echo x > ~/.zshrc", "outside_folder": True}, ctx)
    assert card["always"] and "撤回不了" in card["body"]  # 「直接改」也照样问
    assert cmd_sandbox.wrap(["bash", "-c", "x"], [], []) == ["bash", "-c", "x"]  # 没打开文件夹就不套


def test_no_sandbox_off_mac(monkeypatch):
    monkeypatch.setattr(cmd_sandbox.sys, "platform", "win32")
    assert cmd_sandbox.wrap(["cmd"], [Path("C:/p")], []) == ["cmd"]


@mac
def test_nested_command_is_not_wrapped_again(tmp_path):
    """沙箱里的命令再跑用到沙箱的程序（在这个仓库里跑测试）：不再套一层，不然 sandbox-exec 直接失败。"""
    proj = tmp_path / "proj"
    proj.mkdir()
    core = Path(cmd_sandbox.__file__).parent.parent
    code, out, _ = run_shell(f'cd "{core}" && "{os.sys.executable}" -c "from vela_core import cmd_sandbox as c; print(c.available())"',
                             proj, 30, sandbox=([proj], []))
    assert code == 0 and out.strip() == "False"
