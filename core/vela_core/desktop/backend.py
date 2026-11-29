"""桌面后端的原语。坐标一律是屏幕上的物理像素（进程按每显示器 DPI 感知运行）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class Rect:
    x: int
    y: int
    w: int
    h: int

    @property
    def center(self) -> tuple[int, int]:
        return self.x + self.w // 2, self.y + self.h // 2

    def contains(self, px: int, py: int) -> bool:
        return self.x <= px < self.x + self.w and self.y <= py < self.y + self.h

    @property
    def empty(self) -> bool:
        return self.w <= 1 or self.h <= 1


@dataclass
class Window:
    handle: Any
    title: str
    process: str = ""
    pid: int = 0
    minimized: bool = False


@dataclass
class Control:
    kind: str  # 按钮 / 输入框 / 勾选框 / 下拉框 / 选项 / 菜单项 / 页签 / 列表项 / 树节点 / 链接 / 单元格 / 文字 …
    name: str
    rect: Rect
    value: str = ""
    enabled: bool = True
    checked: bool | None = None
    focused: bool = False
    interactive: bool = True  # 文字这类只给模型当上下文，不编号
    ref: Any = field(default=None, repr=False)  # 后端自己的句柄（UIA 元素等）


class Backend(Protocol):
    def windows(self) -> list[Window]: ...
    def activate(self, win: Window) -> None: ...
    def alive(self, win: Window) -> bool: ...
    def foreground(self) -> Window | None: ...
    def window_rect(self, win: Window) -> Rect: ...
    def controls(self, win: Window, limit: int) -> list[Control]: ...
    def control_rect(self, c: Control) -> Rect: ...
    def focus(self, c: Control) -> bool: ...
    def screenshot(self, rect: Rect): ...  # → PIL.Image
    def click(self, x: int, y: int, *, button: str = "left", double: bool = False) -> None: ...
    def type_text(self, text: str) -> None: ...
    def key(self, combo: str) -> None: ...
    def scroll(self, x: int, y: int, clicks: int) -> None: ...
    # 可选：用户在我们最后一次注入键鼠之后动过的话，离那次几秒；没动过 / 不知道返回 None
    def user_input_age(self) -> float | None: ...
