"""数据模型：行程、核实状态、来源、证据卡、风险。

必须在包模块里定义（不能放在脚本 __main__），
否则从检查点恢复时会报"未注册的类型"。
"""

from __future__ import annotations

import datetime as dt
from typing import Literal

from pydantic import BaseModel, Field

# ---------------------------------------------------------------- 核实状态

StateKind = Literal["verified", "unverified", "unavailable_now"]


class LookupStatus(BaseModel):
    """一项结论的核实状态。由代码判定，模型只转达，不许改写。"""

    state: StateKind
    reason: str | None = None        # 例如"预报只覆盖到 2026-12-25"
    # 注意：类体里字段名与类型同名时（date: date）默认值先绑定，注解会把 date 解析成 None。
    # 所以日期字段统一用带模块前缀的延迟注解。
    available_from: "dt.date | None" = None  # 什么时候能查


class Source(BaseModel):
    """一条结论的来源。"""

    kind: Literal["amap", "web", "user", "rule"]
    title: str
    url: str | None = None
    quoted: str = ""                 # 原文摘录
    fetched_at: "dt.datetime | None" = None


# ---------------------------------------------------------------- 行程本体

StopKind = Literal["attraction", "meal", "hotel", "station", "airport", "other"]


class Stop(BaseModel):
    stop_id: str
    name: str                        # 用户原文
    poi_id: str | None = None        # 高德地点编号
    location: str | None = None      # "经度,纬度"
    city: str | None = None
    kind: StopKind = "attraction"
    start: "dt.time | None" = None
    end: "dt.time | None" = None
    duration_min: int | None = None  # 预计停留时长（分钟）
    must_keep: bool = False          # 用户标记必去
    fixed: bool = False              # 已订交通或固定时段，规划时不能移动
    note: str | None = None


class Day(BaseModel):
    date: "dt.date"
    weekday: str = ""                # 由代码计算，如"周二"
    stops: list[Stop] = Field(default_factory=list)


class Itinerary(BaseModel):
    """一个版本的行程。"""

    title: str = "我的行程"
    days: list[Day] = Field(default_factory=list)
    travel_party: str | None = None  # 同行人描述
    notes: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------- 营业时间（第二期批量解析用，先定义好）

class SeasonRule(BaseModel):
    from_month_day: str              # "11-01"
    to_month_day: str                # "03-31"
    open: dict[str, list[str]] = Field(default_factory=dict)  # 星期几 -> 时段列表
    last_entry: str | None = None    # "15:30"
    closed_weekdays: list[str] = Field(default_factory=list)
    note: str | None = None


class Hours(BaseModel):
    raw_text: str = ""               # 高德原文，留作证据
    seasons: list[SeasonRule] = Field(default_factory=list)
    status: LookupStatus = LookupStatus(state="unverified")


# ---------------------------------------------------------------- 证据卡 / 风险（第二期）

class EvidenceCard(BaseModel):
    stop_id: str
    poi_id: str | None = None
    hours: Hours | None = None
    booking_required: bool | None = None
    booking_channel: str | None = None
    booking_advance_days: int | None = None
    notices: list[str] = Field(default_factory=list)
    conflicts: list[str] = Field(default_factory=list)
    questions_for_user: list[str] = Field(default_factory=list)
    sources: list[Source] = Field(default_factory=list)
    status: dict[str, LookupStatus] = Field(default_factory=dict)


RiskKind = Literal[
    "closed_day", "outside_hours", "last_entry", "booking_missing",
    "transport_tight", "transfer_risk", "backtrack", "over_packed",
    "meal_missing", "weather", "unverified",
]


class Risk(BaseModel):
    level: Literal["high", "medium", "low"]
    kind: RiskKind
    found_by: Literal["parser", "explorer", "checker", "transport", "planner"]
    date: "dt.date | None" = None
    stop_ids: list[str] = Field(default_factory=list)
    title: str
    detail: str
    suggestion: str = ""
    sources: list[Source] = Field(default_factory=list)
    status: LookupStatus = LookupStatus(state="verified")


# ---------------------------------------------------------------- 功能 Agent 的输出

class ParsedStop(BaseModel):
    """行程解析输出的一个地点（日期/时间先收文本，由代码换算）。"""

    name: str
    day_index: int = 1               # 第几天，从 1 开始
    time_text: str | None = None     # "09:30" 或"下午"，原样保留
    kind: StopKind = "attraction"
    poi_id: str | None = None        # 高德地点编号（Agent 对齐后填）
    location: str | None = None
    city: str | None = None
    note: str | None = None


class ParserOutput(BaseModel):
    """行程解析 Agent 的结构化输出。"""

    title: str = "我的行程"
    days: list[str] = Field(default_factory=list)  # 每天的日期，ISO 格式；缺填 ""
    stops: list[ParsedStop] = Field(default_factory=list)
    travel_party: str | None = None
    notes: list[str] = Field(default_factory=list)
    unresolved: list[str] = Field(default_factory=list)  # 对不上/看不清的地点
