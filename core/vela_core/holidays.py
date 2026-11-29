"""工作日：法定节假日放假、周末调休上班都算上。

内网连不上外面，日历随版本带一份（holidays.json，只写国务院办公厅已经正式发布的年份）；
单位 IT 可以在数据目录放一份同格式的 holidays.json，按年份覆盖 / 补上（明年的通知发了、新版还没装上时）。
表里没有的年份按周一到周五算，界面上明说。
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from pathlib import Path

log = logging.getLogger(__name__)

_BUILTIN = Path(__file__).with_name("holidays.json")
_years: dict[int, dict] = {}


def _read(p: Path) -> dict[int, dict]:
    out = {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return out
    except Exception:  # noqa: BLE001 — 单位放的那份写坏了：照内置的来，不让调度停掉
        log.exception("节假日表读不了：%s", p)
        return out
    for k, v in raw.items():
        if k.isdigit() and isinstance(v, dict):
            out[int(k)] = {"off": set(v.get("off") or []), "work": set(v.get("work") or []), "source": v.get("source", "")}
    return out


def configure(data_dir: Path | None = None) -> None:
    _years.clear()
    _years.update(_read(_BUILTIN))
    if data_dir:
        _years.update(_read(Path(data_dir) / "holidays.json"))


configure()


def covered(year: int) -> bool:
    return year in _years


def is_workday(d: dt.date) -> bool:
    y = _years.get(d.year)
    key = d.isoformat()
    if y:
        if key in y["off"]:
            return False
        if key in y["work"]:
            return True
    return d.weekday() < 5


def note(year: int) -> str:
    """确认卡、「记住的事」上说明工作日怎么算。"""
    if covered(year) and covered(year + 1):
        return "工作日按法定节假日和调休算"
    if covered(year):
        return f"工作日按法定节假日和调休算；{year + 1} 年的安排还没更新进来，到时先按周一到周五算"
    return f"{year} 年的节假日安排还没更新进来，工作日先按周一到周五算"
