import pytest

from vela_core import agent


@pytest.fixture(autouse=True)
def _no_real_save_dirs(monkeypatch):
    """聊天模式每轮会把真实的桌面 / 文稿 / 下载给成可新建的位置；测试里一律不给，免得写到开发机的桌面上。"""
    monkeypatch.setattr(agent, "default_save_dirs", lambda: [])


@pytest.fixture(autouse=True)
def _no_login_shell_env(monkeypatch):
    """开发工具探测会去问登录 shell / 注册表补 PATH：测试里不碰开发机的环境。"""
    monkeypatch.setenv("VELA_NO_SHELL_ENV", "1")
