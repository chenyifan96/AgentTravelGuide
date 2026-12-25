"""行前复检：出发前 3 天自动复查天气与公告，只报告变化（功能设计 6.7）。

- 天气对比：新旧预报逐日期比较，只报变化（如"12-24 从晴转雨"）。
- 风险对比：新体检结果与旧未解决风险按 (类型, 日期) 匹配，
  报告"新增"和"已消除"；没变化的不再重复。
- 预约状态只有用户自己能确认，复检只提醒核对，不当结论。

纯函数 diff_* 可单元测试；编排函数 run_recheck_for_trip 由
APScheduler（本机）或平台定时触发器（serverless）调用。
"""

from __future__ import annotations

import datetime as dt

from travel_guard.rules import dates as rdates
import json
import logging

log = logging.getLogger(__name__)

RECHECK_WINDOW_DAYS = 3   # 出发前 3 天内自动复检


def diff_weather(old_days: dict, new_days: dict) -> list[str]:
    """对比新旧预报（{日期: {dayweather, daytemp, nighttemp}}），只返回变化项。"""
    changes = []
    for date in sorted(set(old_days) & set(new_days)):
        o, n = old_days[date], new_days[date]
        o_w = o.get("dayweather")
        n_w = n.get("dayweather")
        if o_w != n_w:
            changes.append(
                f"{date} 白天天气从「{o_w}」转为「{n_w}」"
                f"（{n.get('daytemp')}~{n.get('nighttemp')}℃）")
    return changes


def diff_risks(old_risks: list[dict], new_risks: list[dict]) -> tuple[list[dict], list[dict]]:
    """对比新旧未解决风险，返回（新增, 已消除）。

    匹配键 = (类型, 日期)。同版本复检时 stop_id 稳定，无需参与匹配。
    """
    def key(r):
        return (r.get("kind"), r.get("date"))

    old_keys = {key(r) for r in old_risks}
    new_keys = {key(r) for r in new_risks}
    added = [r for r in new_risks if key(r) not in old_keys]
    removed = [r for r in old_risks if key(r) not in new_keys]
    return added, removed


async def run_recheck_for_trip(trip_id: str, *, force: bool = False) -> dict:
    """对单个行程执行行前复检，返回结果摘要（给定时器/接口用）。"""
    from travel_guard import runtime

    repo = runtime.CTX.repo
    trip = await repo.get_trip(trip_id)
    if not trip:
        return {"skipped": "行程不存在"}
    start = trip.get("start_date")
    if not start:
        return {"skipped": "行程没有出发日期"}
    start_d = dt.date.fromisoformat(start)
    days_left = (start_d - rdates.today()).days
    if days_left > RECHECK_WINDOW_DAYS and not force:
        return {"skipped": f"距出发还有 {days_left} 天，未到复检窗口（出发前 {RECHECK_WINDOW_DAYS} 天）"}

    version_id = trip.get("current_version_id")
    version = await repo.get_version(version_id) if version_id else None
    if not version:
        return {"skipped": "行程没有版本"}

    # 复检前的快照
    old_weather = await repo.list_weather_days(version_id)
    old_risks = [r["risk"] for r in await repo.list_risks(version_id) if not r["resolved"]]

    # 重新体检（核查 + 交通；通过启动时挂载的审计入口，与草稿后自动体检同一实现）
    checker_audit = runtime.CTX.agents.get("checker_audit")
    transport_audit = runtime.CTX.agents.get("transport_audit")
    if not (checker_audit and transport_audit):
        return {"skipped": "体检入口未挂载"}

    async def noop_writer(e):
        pass

    await checker_audit(version, noop_writer)
    await transport_audit(version, noop_writer, repo, runtime.CTX.amap)

    new_weather = await repo.list_weather_days(version_id)
    weather_changes = diff_weather(old_weather, new_weather)

    new_risks = [r["risk"] for r in await repo.list_risks(version_id) if not r["resolved"]]
    added, removed = diff_risks(old_risks, new_risks)

    # 只报告变化；无变化时安静结束，不打扰
    lines = []
    if added:
        lines.append("**新增 / 仍存在的风险：**")
        for r in added:
            lines.append(f"- [{r['level']}] {r.get('date') or ''} {r['title']}")
    if removed:
        lines.append("**已消除的风险：**")
        for r in removed:
            lines.append(f"- ~~{r.get('date') or ''} {r['title']}~~")
    if weather_changes:
        lines.append("**天气变化：**")
        lines.extend(f"- {c}" for c in weather_changes)
    if not lines:
        lines.append("复检完成：与上次相比没有变化。")
    lines.append("\n预约和门票状态请以官方渠道为准；需要我改行程随时说。")

    summary = "\n".join(lines)[:1500]
    await repo.add_message(trip_id, "assistant", f"[行前复检 {rdates.today().isoformat()}]\n{summary}")
    await repo.save_recheck(trip_id, "pretrip", summary[:300])
    return {"changes": len(lines) > 2, "summary": summary}


async def recheck_due_trips() -> list[dict]:
    """扫描所有行程，对进入复检窗口的执行复检。返回每个行程的结果。"""
    from travel_guard import runtime

    repo = runtime.CTX.repo
    results = []
    for t in await repo.list_trips():
        start = t.get("start_date")
        if not start:
            continue
        days_left = (dt.date.fromisoformat(start) - rdates.today()).days
        if 0 <= days_left <= RECHECK_WINDOW_DAYS:
            # 同一天已复检过就跳过（rechecks 表去重）
            if await repo.last_recheck_date(t["id"]) == rdates.today().isoformat():
                results.append({"trip": t["id"], "skipped": "今天已复检"})
                continue
            out = await run_recheck_for_trip(t["id"])
            await repo.save_recheck(t["id"], "pretrip", json.dumps(out, ensure_ascii=False)[:300])
            results.append({"trip": t["id"], **out})
    return results
