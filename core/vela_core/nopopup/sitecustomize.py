"""模型跑的命令和脚本不许在用户屏幕上弹浏览器窗口（看页面归看页面，弹窗打断用户手上的事）。

经 PYTHONPATH 进模型命令里起的每个 Python（code_tools.code_env），run_python 的引导也执行一遍（pylib.boot）：
- webbrowser.open / open_new / open_new_tab / get().open：不开窗口，往 stderr 说一句该怎么看；
- Playwright（Python 版）launch / launch_persistent_context 传了 headless=False：改成无头照跑。
模型看页面用 check_page；要给用户看，用户在右侧「运行中」点「在浏览器打开」，开在应用自己的浏览器窗格里。

用户自己的 Python 可能是 3.8 / 3.9（Mac 自带的 /usr/bin/python3），这里只用老语法；出任何错都不能影响脚本本身。
文件名必须叫 sitecustomize：site 模块启动时按这个名字导入。项目自己也有 sitecustomize 的，导入完照样接着执行它的。
"""

import sys

_HINT = ("[Vela] 没有打开浏览器窗口（{what}）：不在用户屏幕上弹窗。看页面用 check_page；"
         "要给用户看，在回复里用反引号写出页面路径（用户点一下就开在应用里的浏览器窗格），本机服务的地址用户可以在右侧「运行中」点开。\n")


def _say(what):
    try:
        sys.stderr.write(_HINT.format(what=what))
        sys.stderr.flush()
    except Exception:
        pass


def _patch_webbrowser(mod):
    def open(url, new=0, autoraise=True):  # noqa: A001 — 与 webbrowser.open 同名同参
        _say(url)
        return True

    class _Quiet(object):
        name = "vela"

        def open(self, url, new=0, autoraise=True):
            return open(url, new, autoraise)

        def open_new(self, url):
            return open(url, 1)

        def open_new_tab(self, url):
            return open(url, 2)

    mod.open = open
    mod.open_new = lambda url: open(url, 1)
    mod.open_new_tab = lambda url: open(url, 2)
    mod.get = lambda using=None: _Quiet()


def _patch_playwright(mod):
    bt = getattr(mod, "BrowserType", None)
    if bt is None:
        return

    def wrap(orig):
        async def launch(self, *args, **kw):
            if kw.get("headless") is False:
                kw["headless"] = True
                _say("Playwright 的 headless=False 已改成无头运行")
            return await orig(self, *args, **kw)
        return launch

    for name in ("launch", "launch_persistent_context"):
        orig = getattr(bt, name, None)
        if orig is not None:
            setattr(bt, name, wrap(orig))


_TARGETS = {"webbrowser": _patch_webbrowser, "playwright._impl._browser_type": _patch_playwright}


class _Loader(object):
    """包一层真正的 loader：模块照常执行完，再打补丁。"""

    def __init__(self, real, patch):
        self.real, self.patch = real, patch

    def create_module(self, spec):
        return self.real.create_module(spec)

    def exec_module(self, module):
        self.real.exec_module(module)
        try:
            self.patch(module)
        except Exception:
            pass

    def __getattr__(self, name):  # get_resource_reader 之类原样转给真 loader
        return getattr(self.real, name)


class _Hook(object):
    """只在第一次导入 webbrowser / playwright 时插手：不预先导入，不拖慢不用它们的脚本。"""

    def find_spec(self, name, path=None, target=None):
        patch = _TARGETS.get(name)
        if patch is None:
            return None
        for finder in sys.meta_path:
            if finder is self or not hasattr(finder, "find_spec"):
                continue
            try:
                spec = finder.find_spec(name, path, target)
            except Exception:
                spec = None
            if spec is not None:
                if spec.loader is not None and hasattr(spec.loader, "exec_module"):
                    spec.loader = _Loader(spec.loader, patch)
                return spec
        return None


def _install():
    if any(type(f).__name__ == "_Hook" and getattr(f, "_vela", False) for f in sys.meta_path):
        return  # run_python 的引导和 sitecustomize 都会走到这里：只装一次
    hook = _Hook()
    hook._vela = True
    sys.meta_path.insert(0, hook)
    for name, patch in _TARGETS.items():  # 已经导入过的（极少）直接补
        if name in sys.modules:
            try:
                patch(sys.modules[name])
            except Exception:
                pass


def _chain():
    """PYTHONPATH 排在 site-packages 前面，会把项目 / 虚拟环境自己的 sitecustomize 挡住：找到它照样执行。"""
    import os
    here = os.path.dirname(os.path.abspath(__file__))
    mod = sys.modules.get(__name__)
    saved = sys.path[:]
    try:
        sys.path[:] = [p for p in sys.path if os.path.abspath(p or ".") != here]
        del sys.modules[__name__]
        import importlib
        importlib.import_module("sitecustomize")
    except ImportError:
        pass
    except Exception:
        pass
    finally:
        sys.path[:] = saved
        if mod is not None:
            sys.modules[__name__] = mod


try:
    _install()
except Exception:
    pass
if __name__ == "sitecustomize":
    _chain()
