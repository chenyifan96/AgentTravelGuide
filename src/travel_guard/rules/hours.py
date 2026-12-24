"""营业时间：结构校验与按日期应用。

高德的 opentime2 是自由文本。流程（设计 7.3）：便宜模型批量解析成
SeasonRule 结构 -> 本模块做代码校验（不合法就降级"未核实"）-> 按日期应用。
"""

from __future__ import annotations

import datetime as dt
import re
from typing import Any

WEEK_CN = "一二三四五六日"
_TD_RE = re.compile(r"^\d{2}:\d{2}$")
_RANGE_RE = re.compile(r"^\d{2}:\d{2}-\d{2}:\d{2}$")
_MD_RE = re.compile(r"^\d{2}-\d{2}$")
# "08:00-17:00" 这类纯每日时段（支持 1-2 位小时、多种连接符）
_SIMPLE_RANGE_RE = re.compile(r"(\d{1,2})[:：](\d{2})\s*[-—–~～至]\s*(\d{1,2})[:：](\d{2})")
# 出现这些结构词的原文交给主解析（模型），不当"纯每日时段"处理
_STRUCTURAL_RE = re.compile(r"周[一二三四五六日末]|星期|闭馆|休馆|节假日|节假日除外|\d{1,2}月")


def parse_simple_daily(text: str | None) -> dict[str, Any] | None:
    """识别"纯每日时段"原文（如 "08:00-17:00"、"00:00-24:00"、"全天开放"）。

    命中则确定性生成"全年每日开放"的结构（不再走模型解析）；否则返回 None。
    原文里出现星期/闭馆/季节等结构词时返回 None，交给主解析。
    """
    if not text:
        return None
    t = text.strip().rstrip("。")
    if t in ("全天开放", "全天"):
        slots = ["00:00-24:00"]
    else:
        ranges = _SIMPLE_RANGE_RE.findall(t)
        if not ranges:
            return None
        residual = re.sub(r"[\s,，;；。/（）()【】\[\]]", "", _SIMPLE_RANGE_RE.sub("", t))
        if residual:                      # 除时段外还有其他文字 → 交给主解析
            return None
        slots = []
        for h1, m1, h2, m2 in ranges:
            start = int(h1) * 60 + int(m1)
            end = 1440 if (int(h2) == 24 and int(m2) == 0) else int(h2) * 60 + int(m2)
            if end <= start:
                return None
            slots.append(f"{int(h1):02d}:{m1}-{int(h2):02d}:{m2}")
    season = {
        "from_month_day": "01-01", "to_month_day": "12-31",
        "open": {f"周{c}": list(slots) for c in WEEK_CN},
        "closed_weekdays": [],
        "last_entry": None,
        "note": "原文仅给出每日开放时段，视为每日开放",
    }
    seasons, err = validate_hours({"seasons": [season]})
    if err or not seasons:
        return None
    return {"raw_text": text, "seasons": seasons,
            "status": {"state": "verified", "reason": None}}


def validate_hours(parsed: dict[str, Any]) -> tuple[list[dict], str | None]:
    """校验模型解析出的季节结构。返回 (合法规则列表, 错误说明)。

    parsed 形如：
    {"seasons": [{"from_month_day": "11-01", "to_month_day": "03-31",
                  "open": {"周二": ["08:30-16:30"], ...},
                  "closed_weekdays": ["周一"], "last_entry": "15:30",
                  "note": "法定节假日除外"}]}
    校验不过就整体作废（宁可不核实，不要错误结论）。
    """
    seasons = parsed.get("seasons")
    if not isinstance(seasons, list) or not seasons:
        return [], "缺少 seasons"
    out = []
    for s in seasons:
        if not isinstance(s, dict):
            return [], "season 不是对象"
        f, t = s.get("from_month_day"), s.get("to_month_day")
        if not (_MD_RE.match(str(f or "")) and _MD_RE.match(str(t or ""))):
            # 没写季节起止 = 全年规则（原文里没有月份分段）
            if not f and not t:
                f, t = "01-01", "12-31"
            else:
                return [], f"季节起止格式不对：{f}~{t}"
        open_map = s.get("open") or {}
        if not isinstance(open_map, dict):
            return [], "open 不是字典"
        clean_open: dict[str, list[str]] = {}
        for day, ranges in open_map.items():
            if day not in [f"周{c}" for c in WEEK_CN]:
                return [], f"星期不合法：{day}"
            if not isinstance(ranges, list) or not ranges:
                return [], f"{day} 没有时段"
            for r in ranges:
                if not _RANGE_RE.match(str(r)):
                    return [], f"时段格式不对：{r}"
            clean_open[day] = [str(r) for r in ranges]
        closed = s.get("closed_weekdays") or []
        if not isinstance(closed, list) or any(c not in [f"周{c}" for c in WEEK_CN] for c in closed):
            return [], "closed_weekdays 不合法"
        last = s.get("last_entry")
        if last and not _TD_RE.match(str(last)):
            return [], f"停止检票时间格式不对：{last}"
        if not clean_open and not closed:
            return [], "该季节既没有开放时段也没有闭馆日"
        out.append({
            "from_month_day": str(f),
            "to_month_day": str(t),
            "open": clean_open,
            "closed_weekdays": [str(c) for c in closed],
            "last_entry": str(last) if last else None,
            "note": s.get("note"),
        })
    return out, None


def _md(d: dt.date) -> str:
    return f"{d.month:02d}-{d.day:02d}"


def _in_season(md: str, frm: str, to: str) -> bool:
    """month-day 是否在季节区间内（支持跨年，如 11-01~03-31）。"""
    if frm <= to:
        return frm <= md <= to
    return md >= frm or md <= to


def apply_hours(hours: dict[str, Any], target: dt.date) -> dict[str, Any]:
    """按日期应用营业时间结构。

    hours 形如 {"raw_text":..., "seasons":[...], "status": {"state": "verified"|...}}
    返回 {"closed": bool, "ranges": list[str], "last_entry": str|None,
          "note": str|None, "judged": bool}
    judged=False 表示结构不可用，无法判断。
    """
    no = {"closed": False, "ranges": [], "last_entry": None, "note": None, "judged": False}
    if hours is None or str((hours.get("status") or {}).get("state")) != "verified":
        return no
    seasons = hours.get("seasons") or []
    md = _md(target)
    weekday = f"周{'一二三四五六日'[target.weekday()]}"
    for s in seasons:
        if not _in_season(md, s["from_month_day"], s["to_month_day"]):
            continue
        if weekday in (s.get("closed_weekdays") or []):
            return {"closed": True, "ranges": [], "last_entry": s.get("last_entry"),
                    "note": s.get("note"), "judged": True}
        ranges = (s.get("open") or {}).get(weekday)
        if ranges is None:  # 该季节没写这一天 = 不开放
            return {"closed": True, "ranges": [], "last_entry": s.get("last_entry"),
                    "note": s.get("note"), "judged": True}
        return {"closed": False, "ranges": ranges, "last_entry": s.get("last_entry"),
                "note": s.get("note"), "judged": True}
    return no  # 没有匹配的季节（如日期超出所有季节段）
