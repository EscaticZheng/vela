"""轮次与界面连接解绑。

一轮跑在独立的 task 里，事件按序号进缓冲；界面的 SSE 连接只是尾随者，断开 ≠ 结束。
窗口刷新、切到别的对话再切回来，都从 from_seq 重放。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import AsyncIterator, Awaitable, Callable

from .agent import TurnControl

_MAX_EVENTS = 20_000
_RETAIN_S = 1800
_EPHEMERAL = ("tool_output",)  # 只给正看着的界面、不存的事件：跑着的命令每秒一次的输出末尾，重连后下一秒自然补上


class Busy(RuntimeError):
    pass


@dataclass
class TurnStream:
    id: str
    session_id: str
    started_at: float = field(default_factory=time.time)
    events: list[dict] = field(default_factory=list)
    finished_at: float | None = None
    waiting: str = ""  # confirm | ""
    subscribers: set[asyncio.Queue] = field(default_factory=set)
    ctl: TurnControl | None = None
    task: asyncio.Task | None = None

    def emit(self, ev: dict) -> None:
        if ev["type"] in _EPHEMERAL:
            # 不存、不编号：编了号就和下一条正式事件撞号，订阅方按号去重会把那条正式事件当成看过的丢掉
            for q in list(self.subscribers):
                q.put_nowait(dict(ev))
            return
        ev = {**ev, "seq": len(self.events)}
        if ev["type"] == "confirm":
            self.waiting = "confirm"
        elif ev["type"] in ("confirm_result", "done"):
            self.waiting = ""
        if len(self.events) < _MAX_EVENTS or ev["type"] not in ("text", "thinking"):
            self.events.append(ev)
        for q in list(self.subscribers):
            q.put_nowait(ev)

    @property
    def running(self) -> bool:
        return self.finished_at is None


class TurnManager:
    def __init__(self) -> None:
        self._turns: dict[str, TurnStream] = {}

    def running_for(self, session_id: str) -> TurnStream | None:
        for t in self._turns.values():
            if t.session_id == session_id and t.running:
                return t
        return None

    def get(self, turn_id: str) -> TurnStream | None:
        self._gc()
        return self._turns.get(turn_id)

    def all_running(self) -> list[TurnStream]:
        return [t for t in self._turns.values() if t.running]

    def start(self, turn_id: str, session_id: str, run: Callable[[TurnControl], Awaitable[None]]) -> TurnStream:
        if self.running_for(session_id):
            raise Busy(session_id)
        ts = TurnStream(turn_id, session_id)
        ts.ctl = TurnControl(emit=ts.emit)

        async def drive() -> None:
            try:
                await run(ts.ctl)
            except asyncio.CancelledError:
                pass
            except Exception as e:  # noqa: BLE001 — run_turn 自己会收尾，这里只兜最外层
                ts.emit({"type": "done", "status": "error", "display": {"error": str(e)}})
            finally:
                ts.finished_at = time.time()
                for q in list(ts.subscribers):
                    q.put_nowait(None)

        self._turns[turn_id] = ts
        ts.task = asyncio.create_task(drive())
        return ts

    async def subscribe(self, turn_id: str, from_seq: int = 0) -> AsyncIterator[dict]:
        ts = self._turns.get(turn_id)
        if not ts:
            return
        q: asyncio.Queue = asyncio.Queue()
        backlog = ts.events[from_seq:]
        done = not ts.running
        if not done:
            ts.subscribers.add(q)
        try:
            seen = from_seq - 1
            for ev in backlog:
                seen = ev["seq"]
                yield ev
            if done:
                return
            while True:
                ev = await q.get()
                if ev is None:
                    return
                if "seq" in ev and ev["seq"] <= seen:
                    continue
                yield ev
        finally:
            ts.subscribers.discard(q)

    def _gc(self) -> None:
        now = time.time()
        for k in [k for k, t in self._turns.items() if t.finished_at and now - t.finished_at > _RETAIN_S]:
            del self._turns[k]
