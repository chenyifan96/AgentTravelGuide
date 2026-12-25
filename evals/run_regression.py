#!/usr/bin/env python3
"""回归运行器：读取 evals/samples 下的样例，对运行中的服务做真实对话回归。

用法（需要服务已在 127.0.0.1:8002 运行，且各 Key 已配置）：
    .venv/bin/python evals/run_regression.py --cases case-01 case-02
    .venv/bin/python evals/run_regression.py --list

断言四件事（样例文件里的字段）：
- expected_dispatch：派发顺序（agent_start 事件；"checker|transport" 表示同一轮并行）
- expected_risks：风险清单里出现的项（按 kind / stop 名称模糊匹配）
- must_say / must_say_any：最终回复里必须出现的词
- must_not_say：最终回复里不能出现的词

截图类样例（screenshot 字段）会现场渲染图片再上传。文字类样例渲染 resolved 文本。
对话类样例（turns 字段）逐轮发送。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import os
import sys
from pathlib import Path

import httpx
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from evals.render_samples import resolve, render_chat, render_note  # noqa: E402

BASE = os.environ.get("EVAL_BASE", "http://127.0.0.1:8002")

# 回归账号：走环境变量，默认给本机回归用的固定账号。
# 邮箱只是登录标识，不发信。域名不能用 .test/.local 这类保留域名：注册接口会按格式校验拒掉（422）
EVAL_EMAIL = os.environ.get("EVAL_EMAIL", "eval@travelguard.dev")
EVAL_PASSWORD = os.environ.get("EVAL_PASSWORD", "eval-pass-1234")


async def login(client: httpx.AsyncClient) -> None:
    """每个用例开始前登录一次；账号不存在就顺手注册。Cookie 留在 client 里。"""
    body = {"email": EVAL_EMAIL, "password": EVAL_PASSWORD}
    r = await client.post(f"{BASE}/api/auth/login", json=body)
    if r.status_code in (401, 404):
        r = await client.post(f"{BASE}/api/auth/register", json=body)
    r.raise_for_status()


async def chat_stream(client: httpx.AsyncClient, trip_id: str, text: str, image_ids: list[str]):
    """发一轮对话，返回 (派发轮次, 最终回复, error)。

    派发轮次按 agent_start/end 的重叠关系判定：X 还在跑时 Y 开始 = 并行。
    形如 [["parser"], ["checker", "transport"]]。
    """
    rounds: list[list[str]] = []
    active: set[str] = set()
    final = ""
    error = None
    async with client.stream(
        "POST", f"{BASE}/api/trips/{trip_id}/chat",
        json={"text": text, "image_ids": image_ids},
        timeout=httpx.Timeout(300, connect=10),
    ) as resp:
        buf = ""
        async for chunk in resp.aiter_text():
            buf += chunk
            while "\n\n" in buf:
                block, buf = buf.split("\n\n", 1)
                event, data = None, None
                for line in block.split("\n"):
                    if line.startswith("event: "):
                        event = line[7:].strip()
                    elif line.startswith("data: "):
                        try:
                            data = json.loads(line[6:])
                        except json.JSONDecodeError:
                            data = None
                if not data:
                    continue
                if event == "agent_start":
                    name = data.get("agent", "")
                    if not active:
                        rounds.append([name])
                    else:
                        rounds[-1].append(name)
                    active.add(name)
                elif event == "agent_end":
                    active.discard(data.get("agent", ""))
                elif event == "message":
                    final = data.get("text", "")
                elif event == "error":
                    error = data.get("message")
    return rounds, final, error


async def run_memory_case(client: httpx.AsyncClient, case: dict, today) -> bool:
    """记忆类样例（kind: memory）：按 steps 顺序操作行程，用调试接口断言上下文。

    步骤类型：
    - {trip: A, title: ...}           新建行程并起引用名
    - {say: 文本, in: A}              发一轮对话（文本 ≤10 字，避开零派发兜底）
    - {context: A, contains: [], not_contains: []}   断言调试接口返回的上下文
    - {review: A}                     立刻对行程做一次复盘
    - {reply_contains: []}            断言最近一轮的回复
    只用入口 Agent：不查地点、不查路线，不消耗地图配额。
    """
    # 每次运行用全新账号：case 的断言依赖“长期记忆里只有本用例写入的内容”，
    # 上次运行留下的长期笔记会污染后续断言（尤其是对照组）
    email = f"eval-{os.urandom(4).hex()}@travelguard.dev"
    r = await client.post(f"{BASE}/api/auth/register",
                          json={"email": email, "password": EVAL_PASSWORD})
    r.raise_for_status()                     # 新会话 Cookie 覆盖旧账号
    trips: dict[str, str] = {}
    last_final = ""
    ok = True
    out: list[str] = []
    for i, step in enumerate(case.get("steps") or []):
        if "trip" in step:
            r = await client.post(f"{BASE}/api/trips",
                                  json={"title": step.get("title") or step["trip"]})
            r.raise_for_status()
            trips[step["trip"]] = r.json()["trip_id"]
        elif "say" in step:
            _, last_final, err = await chat_stream(client, trips[step.get("in")], step["say"], [])
            if err:
                out.append(f"步骤 {i}：对话报错 {err}")
                ok = False
        elif "context" in step:
            r = await client.get(f"{BASE}/api/debug/context",
                                 params={"trip_id": trips[step["context"]]})
            r.raise_for_status()
            blob = json.dumps(r.json(), ensure_ascii=False)
            for frag in step.get("contains") or []:
                if frag not in blob:
                    out.append(f"步骤 {i}：行程 {step['context']} 的上下文里没有「{frag}」")
                    ok = False
            if step.get("contains_any") and not any(f in blob for f in step["contains_any"]):
                out.append(f"步骤 {i}：行程 {step['context']} 的上下文里没有任何一个「"
                           + "」「".join(step["contains_any"]) + "」")
                ok = False
            for frag in step.get("not_contains") or []:
                if frag in blob:
                    out.append(f"步骤 {i}：行程 {step['context']} 的上下文里不该有「{frag}」")
                    ok = False
        elif "review" in step:
            r = await client.post(f"{BASE}/api/debug/review",
                                  params={"trip_id": trips[step["review"]]})
            r.raise_for_status()
        elif "reply_contains" in step:
            for frag in step["reply_contains"]:
                if frag not in last_final:
                    out.append(f"步骤 {i}：回复里没有「{frag}」")
                    ok = False
    for line in out:
        print("   ", line)
    return ok


def check_case(case: dict, dispatch: list[str], final: str, risks: list[dict], out: list[str]) -> bool:
    ok = True

    # 派发顺序：dispatch 是轮次列表 [["parser"], ["checker", "transport"]]。
    # 模型有波动（比如体检后多派一次单点核查），所以按有序子序列判定：
    # 期望里的每个"轮"按顺序出现过即可（同轮 = 同一轮里并行包含全部成员）。
    expected = case.get("expected_dispatch")
    if expected:
        want_groups = [set(e.split("|")) for e in expected]
        gi = 0
        for round_set in ({a for a in r} for r in dispatch):
            if gi < len(want_groups) and want_groups[gi] <= round_set:
                gi += 1
        if gi < len(want_groups):
            ok = False
            out.append(f"  ✗ 派发顺序：期望依次出现 {expected}，实际 {dispatch}")

    # 风险项
    for exp in case.get("expected_risks", []):
        kind = exp.get("kind")
        stop = exp.get("stop", "")
        hit = any(
            r["risk"]["kind"] == kind and (not stop or stop[:4] in json.dumps(r["risk"].get("stop_ids", "")) or
                                           any(stop[:4] in s for s in [r["risk"].get("title", "")]))
            for r in risks
        )
        # stop 名称匹配放宽：标题或详情里包含前 4 个字即可
        hit = hit or any(
            r["risk"]["kind"] == kind and stop[:4] in (r["risk"].get("title", "") + r["risk"].get("detail", ""))
            for r in risks)
        if not hit:
            ok = False
            out.append(f"  ✗ 缺少风险项：{kind}（{stop or '任意地点'}）")

    # 最终行程结构断言：某地点不得排在某星期（如修复后故宫不能还在周一）。
    # 单版本制下解析版会被清理，其体检结论（如闭馆风险）随之删除——
    # 修复是否真正消除了闭馆坑，看最终行程结构比看历史风险更可靠。
    for exp in case.get("final_no_stop_on_weekday", []):
        stop_kw = exp.get("stop", "")
        bad_wd = exp.get("weekday", "")       # 如 "一" 表示周一
        it = (case.get("_current_itinerary") or {})
        offenders = [
            f"{d.get('date')}（{d.get('weekday')}）{s.get('name')}"
            for d in it.get("days", [])
            for s in d.get("stops", [])
            if stop_kw[:4] in (s.get("name") or "") and bad_wd in (d.get("weekday") or "")
        ]
        if offenders:
            ok = False
            out.append(f"  ✗ 最终行程仍有 {stop_kw} 排在周{bad_wd}：{offenders}")

    # 最终回复用词
    for word in case.get("must_say", []):
        if word not in final:
            ok = False
            out.append(f"  ✗ 回复缺少必须出现的词：{word}")
    for group in case.get("must_say_any", []):
        if not any(w in final for w in (group if isinstance(group, list) else [group])):
            ok = False
            out.append(f"  ✗ 回复缺少任一组词之一：{' / '.join(group)}")
    for word in case.get("must_not_say", []):
        if word in final:
            ok = False
            out.append(f"  ✗ 回复出现了禁止出现的词：{word}")
    return ok


async def run_case(client: httpx.AsyncClient, case: dict, today) -> bool:
    cid = case["id"]
    name = case.get("name", "")
    print(f"\n=== {cid} {name} ===")
    out: list[str] = []

    resp = await client.post(f"{BASE}/api/trips", json={"title": cid})
    trip_id = resp.json()["trip_id"]

    image_ids: list[str] = []
    if case.get("screenshot"):
        spec = case["screenshot"]
        path = Path("/tmp") / f"{cid}.png"
        (render_chat if spec.get("style") == "chat" else render_note)(spec, today, path)
        files = {"file": (path.name, path.read_bytes(), "image/png")}
        resp = await client.post(f"{BASE}/api/images", files=files)
        image_ids = [resp.json()["image_id"]]

    if case.get("turns"):
        for turn in case["turns"]:
            text = resolve(turn["user"], today)
            dispatch, final, error = await chat_stream(client, trip_id, text, [])
            if error:
                out.append(f"  ✗ 出错：{error}")
    else:
        # 体检类样例：解析后入口逐条问待确认项，逐条回答直到派发核查/交通（最多 5 轮）；
        # stop_after: 1 表示只跑第一轮（用于"验证入口会先追问"的用例）
        text = resolve(case.get("input"), today) if case.get("input") else "帮我看看这个行程有没有坑"
        all_dispatch: list[str] = []
        final = ""
        for _ in range(1 if case.get("stop_after") else 5):
            dispatch, final, error = await chat_stream(client, trip_id, text, image_ids)
            image_ids = []
            all_dispatch.extend(dispatch)
            if error:
                out.append(f"  ✗ 出错：{error}")
                break
            if any(a in ("checker", "transport") for r in dispatch for a in r):
                break
            text = "没定，随意安排。继续下一个问题。"
        dispatch = all_dispatch

    # 自动修复后不需要（也不应）再发"全部修"：体检轮里入口会自己派 planner
    trip_data = (await client.get(f"{BASE}/api/trips/{trip_id}")).json()
    # 自动修复会修掉当前版本的风险：风险项断言看全部版本的历史体检结论
    risks = trip_data.get("all_risks") or trip_data.get("risks", [])
    # 最终行程结构断言用当前版本的行程
    case["_current_itinerary"] = (trip_data.get("current") or {}).get("itinerary") or {}
    ok = check_case(case, dispatch, final, risks, out)

    print(f"  派发：{dispatch or '（无）'}；当前版本风险 {len(trip_data.get('risks', []))} 条；回复 {len(final)} 字")
    if not ok:
        print(f"  [debug] final 前 120 字：{final[:120]!r}")
        print(f"  [debug] risks kinds：{[r['risk']['kind'] for r in risks]}")
    for line in out:
        print(line)
    if ok:
        print("  ✓ 通过")
    return ok


async def run_plan_case(client: httpx.AsyncClient, case: dict, today) -> bool:
    """从零规划类样例：追问 → 回答 → 探索 → 确认 → 排草稿+体检 → （有风险则修复）。"""
    cid = case["id"]
    print(f"\n=== {cid} {case.get('name', '')} ===")
    out: list[str] = []
    resp = await client.post(f"{BASE}/api/trips", json={"title": cid})
    trip_id = resp.json()["trip_id"]

    followups = [resolve(f, today) for f in case.get("followups", [])]
    dispatch: list[list[str]] = []
    final = ""

    # 第 1 轮：输入；入口应追问
    d, final, error = await chat_stream(client, trip_id, resolve(case["input"], today), [])
    dispatch.extend(d)
    if error:
        out.append(f"  ✗ 出错：{error}")
    # 追问轮：逐条提问，还没派 explorer 就继续喂 followups
    fu = 0
    for _ in range(5):
        if any("explorer" in r for r in dispatch):
            break
        if fu >= len(followups) - 1:   # 最后一条留给确认轮
            break
        d, final, error = await chat_stream(client, trip_id, followups[fu], [])
        fu += 1
        dispatch.extend(d)
    if not any("explorer" in r for r in dispatch):
        ok_check = False
        out.append("  ✗ 没有派发 explorer")
        print(f"  派发：{dispatch or '（无）'}")
        for line in out:
            print(line)
        return False

    # 用户确认候选 → planner 排草稿 + 同轮体检
    d, final, error = await chat_stream(client, trip_id, followups[-1] if followups else "可以，直接排草稿", [])
    dispatch.extend(d)
    if error:
        out.append(f"  ✗ 出错：{error}")

    # 排草稿轮里 planner 会自动体检，入口会接着自动派修复，无需额外发指令
    trip_data = (await client.get(f"{BASE}/api/trips/{trip_id}")).json()
    risks = trip_data.get("risks", [])

    # 派发包含性检查：explorer、planner、checker|transport 都出现过
    flat = ["|".join(sorted(r)) for r in dispatch]
    sig = ",".join(flat)
    ok = True
    if not any("explorer" in s for s in flat):
        ok = False
        out.append("  ✗ 缺少 explorer 派发")
    if not any(s.startswith("planner") for s in flat):
        ok = False
        out.append("  ✗ 缺少 planner 派发（排草稿）")
    # 体检可以由入口并行派发，也可以是 planner 排草稿后的内部自动体检（有风险即发生过）
    if not (any("checker" in s and "transport" in s for s in flat) or risks):
        ok = False
        out.append("  ✗ 缺少体检（未派发 checker|transport，也没有风险产出）")

    # 最终行程检查：取最新的规划版本（修复版不自动激活，但它是最终产出）
    versions = trip_data.get("versions", [])
    latest_vid = versions[-1]["id"] if versions else None
    it = {}
    if latest_vid:
        vdata = (await client.get(f"{BASE}/api/trips/{trip_id}/versions/{latest_vid}")).json()
        it = vdata.get("itinerary") or {}
    stops_flat = [s for day in it.get("days", []) for s in day.get("stops", [])]
    names = " ".join(s.get("name", "") for s in stops_flat)
    attractions_per_day = [
        sum(1 for s in d2.get("stops", []) if s.get("kind") == "attraction")
        for d2 in it.get("days", [])
    ]
    checks = {
        "大熊猫基地": "熊猫" in names,
        "都江堰": "都江堰" in names,
        "不同天": next((d2["date"] for d2 in it.get("days", []) if "熊猫" in names_of(d2)), "")
                 != next((d2["date"] for d2 in it.get("days", []) if "都江堰" in names_of(d2)), ""),
        "每天不超过4个景点": all(n <= 4 for n in attractions_per_day) if attractions_per_day else False,
    }
    for name, passed in checks.items():
        if not passed:
            ok = False
            out.append(f"  ✗ 最终行程检查失败：{name}")

    print(f"  派发：{flat}；风险 {len(risks)} 条；最终行程 {len(it.get('days', []))} 天 {len(stops_flat)} 个地点")
    for line in out:
        print(line)
    if ok:
        print("  ✓ 通过")
    return ok


def names_of(day: dict) -> str:
    return " ".join(s.get("name", "") for s in day.get("stops", []))


async def run_conversation_case(client: httpx.AsyncClient, case: dict, today) -> bool:
    """多轮对话类用例：逐轮发送，逐轮断言派发和回复用词。"""
    cid = case["id"]
    print(f"\n=== {cid} {case.get('name', '')} ===")
    out: list[str] = []
    ok = True
    resp = await client.post(f"{BASE}/api/trips", json={"title": cid})
    trip_id = resp.json()["trip_id"]

    for idx, turn in enumerate(case.get("turns", []), start=1):
        text = resolve(turn["user"], today)
        rounds, final, error = await chat_stream(client, trip_id, text, [])
        if error:
            ok = False
            out.append(f"  ✗ 第{idx}轮出错：{error}")
            continue
        want = set(turn.get("dispatch") or [])
        got = set(a for r in rounds for a in r)
        if got != want:
            ok = False
            out.append(f"  ✗ 第{idx}轮派发：期望 {sorted(want)}，实际 {sorted(got)}")
        for group in turn.get("must_say_any", []):
            if not any(w in final for w in (group if isinstance(group, list) else [group])):
                ok = False
                out.append(f"  ✗ 第{idx}轮回复缺少：{' / '.join(group if isinstance(group, list) else [group])}")
        print(f"  第{idx}轮 派发 {sorted(got) or '（无）'}，回复 {len(final)} 字")

    if ok:
        print("  ✓ 通过")
    else:
        print("  ✗ 未通过")
        for line in out:
            print(line)
    return ok


async def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cases", nargs="*", help="样例编号，默认跑全部非对话类")
    parser.add_argument("--list", action="store_true", help="只列出样例")
    parser.add_argument("--today", default=None, help="基准日期（YYYY-MM-DD），默认今天")
    args = parser.parse_args()

    import datetime as dt
    today = dt.date.fromisoformat(args.today) if args.today else dt.date.today()

    samples = Path(__file__).parent / "samples"
    cases = []
    for p in sorted(samples.glob("case-*.yaml")):
        c = yaml.safe_load(p.read_text(encoding="utf-8"))
        if args.list:
            print(f"{c['id']}  {c.get('name', '')}  kind={c.get('kind')}")
            continue
        # 跑体检类和从零规划类；纯对话类（case-06）仍走 --cases 显式指定
        if (c.get("kind", "").startswith("audit") or c.get("kind") == "plan_from_scratch"
                or c.get("kind") == "conversation" or c.get("kind") == "memory"):
            cases.append(c)
    if args.list:
        return
    if args.cases:
        cases = [c for c in cases if c["id"] in args.cases]

    async with httpx.AsyncClient() as client:
        await login(client)
        results = {}
        for case in cases:
            ok = None
            for attempt in (1, 2):  # 模型和联网有波动，失败重试一次
                try:
                    print(f"{case['id']} 第 {attempt} 次：")
                    if case.get("kind") == "plan_from_scratch":
                        ok = await run_plan_case(client, case, today)
                    elif case.get("kind") == "conversation":
                        ok = await run_conversation_case(client, case, today)
                    elif case.get("kind") == "memory":
                        ok = await run_memory_case(client, case, today)
                    else:
                        ok = await run_case(client, case, today)
                except Exception as e:
                    print(f"  ✗ 运行异常：{type(e).__name__}: {e}")
                    ok = False
                if ok:
                    break
                print("  （重试）")
            results[case["id"]] = ok

    print("\n===== 汇总 =====")
    for cid, ok in results.items():
        print(f"  {cid}: {'✓ 通过' if ok else '✗ 未通过'}")
    sys.exit(0 if all(results.values()) else 1)


if __name__ == "__main__":
    asyncio.run(main())
