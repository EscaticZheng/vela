"""桌面端未启用的可选演示稿渲染模块占位。

导入时拿到一个占位对象，用到它的那一刻才报错：这些都是桌面端用不上的路径（演示稿导出、截图渲染）。
"""


class _Absent:
    def __init__(self, name: str):
        self._name = name

    def __getattr__(self, attr):
        raise NotImplementedError(f"桌面端没有 {self._name}.{attr}")

    def __call__(self, *a, **k):
        raise NotImplementedError(f"桌面端没有 {self._name}")


def __getattr__(name: str) -> _Absent:
    return _Absent(name)
