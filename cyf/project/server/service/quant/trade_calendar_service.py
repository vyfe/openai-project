from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Optional


# exchange_calendars 依赖 pandas + scipy/OpenBLAS，import 一次实测吃掉 ~66MB RSS。
# 模块级导入会让每个 uWSGI 进程（master + 2 worker）都背这份常驻内存，
# 在 1.7G 的生产机上直接把可用内存压穿。这里改成懒加载：
# 只有真正查交易日时才 import，并用 _CALENDARS_CACHE 缓存模块引用。
_CALENDARS_CACHE: Optional[object] = None
_CALENDARS_LOADED = False


def _get_calendars():
    """懒加载 exchange_calendars；不可用时返回 None，调用方走工作日兜底。"""
    global _CALENDARS_CACHE, _CALENDARS_LOADED
    if not _CALENDARS_LOADED:
        _CALENDARS_LOADED = True
        try:
            import exchange_calendars as xcals
        except Exception:  # pragma: no cover - fallback for environments without dependency
            _CALENDARS_CACHE = None
        else:
            _CALENDARS_CACHE = xcals
    return _CALENDARS_CACHE


DEFAULT_CALENDAR = "A_SHARE"
_CALENDAR_ALIAS = {
    "A_SHARE": "XSHG",
    "SH": "XSHG",
    "SZ": "XSHG",
    "CN": "XSHG",
}


def _normalize_calendar_name(calendar_name: str) -> str:
    text = str(calendar_name or DEFAULT_CALENDAR).strip().upper()
    return _CALENDAR_ALIAS.get(text, text)


def _is_weekday(day: date) -> bool:
    return day.weekday() < 5


def _fallback_is_trade_day(day: date) -> bool:
    return _is_weekday(day)


def is_trade_day(day: date, calendar_name: str = DEFAULT_CALENDAR) -> bool:
    xcals = _get_calendars()
    if xcals is None:
        return _fallback_is_trade_day(day)
    try:
        calendar = xcals.get_calendar(_normalize_calendar_name(calendar_name))
        return calendar.is_session(day)
    except Exception:
        return _fallback_is_trade_day(day)


def previous_trade_day(day: date, calendar_name: str = DEFAULT_CALENDAR) -> date:
    current = day
    while not is_trade_day(current, calendar_name):
        current -= timedelta(days=1)
    return current


def shift_trade_day(day: date, offset: int, calendar_name: str = DEFAULT_CALENDAR) -> date:
    current = previous_trade_day(day, calendar_name) if offset <= 0 else day
    step = 1 if offset >= 0 else -1
    remaining = abs(offset)
    while remaining > 0:
        current += timedelta(days=step)
        if is_trade_day(current, calendar_name):
            remaining -= 1
    if offset == 0 and not is_trade_day(current, calendar_name):
        current = previous_trade_day(current, calendar_name)
    return current


def resolve_trade_date_for_schedule(now_dt: datetime, calendar_name: str = DEFAULT_CALENDAR) -> date:
    return previous_trade_day(now_dt.date(), calendar_name)
