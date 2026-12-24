"""日期与星期：一律由代码计算，模型不许自己推算。"""

from __future__ import annotations

import datetime as dt
import re

WEEK_CN = "一二三四五六日"

# 产品面向国内用户："今天"一律按北京时间算，不看机器时区。
# 部署容器的时区多半是 UTC，直接用 date.today() 会在北京时间 0~8 点差一天，
# 星期几跟着错（闭馆日判断、复检窗口都会受影响）。用固定偏移，不依赖系统时区数据。
BEIJING = dt.timezone(dt.timedelta(hours=8), "北京")


def today() -> dt.date:
    """今天的日期（北京时间）。全项目的"今天"都从这里取，不要直接用 date.today()。"""
    return dt.datetime.now(BEIJING).date()


# "2027-01-18" 或 "2027/1/18"
_ISO_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$")


def weekday_str(d: dt.date) -> str:
    """日期 -> "周二"。"""
    return "周" + WEEK_CN[d.weekday()]


def describe(d: dt.date) -> str:
    """日期 -> "2027-01-18（周二）"，用于上下文和回复。"""
    return f"{d.isoformat()}（{weekday_str(d)}）"


def parse_iso(text: str | None) -> dt.date | None:
    """解析 ISO 日期文本，失败返回 None（调用方列入待确认）。"""
    if not text:
        return None
    m = _ISO_RE.match(text.strip())
    if not m:
        return None
    try:
        return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def parse_time_text(text: str | None) -> dt.time | None:
    """"09:30" / "9点30" -> time；解析不了返回 None。"""
    if not text:
        return None
    m = re.search(r"(\d{1,2})[:：点](\d{1,2})?", text)
    if not m:
        return None
    try:
        return dt.time(int(m.group(1)) % 24, int(m.group(2) or 0))
    except ValueError:
        return None


def next_weekday(today: dt.date, target: int) -> dt.date:
    """下一个周 target（0=周一）。今天是当天就取下周。"""
    ahead = (target - today.weekday()) % 7 or 7
    return today + dt.timedelta(days=ahead)
