"""部署探针（设计方案 5.6）：在真正部署之前，验证 serverless 平台的两件事。

1. 流式响应（SSE）不被网关缓冲、不被执行超时掐断——决定用 serverless 还是单机容器；
2. 并发请求会不会落到不同实例——决定单实例多并发的配置。

自带判读的测试页：浏览器打开 / 直接看结论，不用肉眼数消息。

和项目代码完全独立，只有 fastapi + uvicorn 两个依赖。
"""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import time
import uuid

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, StreamingResponse

START = time.monotonic()
INSTANCE = uuid.uuid4().hex[:8]

app = FastAPI(title="部署探针")


@app.get("/api/health")
async def health():
    return {"instance": INSTANCE, "uptime_s": round(time.monotonic() - START, 1),
            "now": dt.datetime.now().isoformat(timespec="seconds"), "tz": time.tzname,
            "port_env": os.environ.get("_FAAS_RUNTIME_PORT"),
            "timeout_env": os.environ.get("_FAAS_FUNC_TIMEOUT")}


@app.get("/api/stream")
async def stream(seconds: int = 300):
    """每秒推一条，默认推 5 分钟。执行超时如果不足，这个流会被中途掐断。"""

    async def gen():
        for i in range(max(1, min(seconds, 3600))):
            await asyncio.sleep(1)
            yield f'data: {{"i": {i + 1}, "inst": "{INSTANCE}"}}\n\n'
        yield "event: done\ndata: {}\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/", response_class=HTMLResponse)
async def page():
    return """<!DOCTYPE html>
<html lang="zh-Hans"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>部署探针</title><style>
body{font-family:system-ui,sans-serif;max-width:680px;margin:32px auto;padding:0 16px;line-height:1.6;color:#2b2620}
button{font:inherit;padding:8px 20px;border:none;border-radius:8px;background:#b85c1a;color:#fff;cursor:pointer;margin-right:12px}
pre{background:#f6f3ee;padding:12px;border-radius:8px;white-space:pre-wrap;font-size:13px}
#verdict{font-size:17px;font-weight:700;margin:16px 0;padding:12px;border-radius:8px}
.pass{background:#eaf0e3;color:#2f5d40}.fail{background:#f8ebe4;color:#8a3a22}
</style></head><body>
<h1>部署探针</h1>
<p>点“开始”：页面会收 5 分钟的秒级推送，并在第 5 秒并发一次健康检查。</p>
<button onclick="run()">开始</button><span id="spin"></span>
<div id="verdict"></div><pre id="log"></pre>
<script>
const log = (t) => { document.getElementById('log').textContent += t + "\\n" };
async function run() {
  const el = document.getElementById('log'), v = document.getElementById('verdict');
  el.textContent = ''; v.textContent = ''; v.className = '';
  document.getElementById('spin').textContent = '收流中（5 分钟）……';
  let gaps = [], n = 0, broken = false, start = performance.now();
  const t0 = Date.now();
  fetch('/api/stream?seconds=300').then(r => r.body.getReader().readLoop = null).catch(()=>{});
  const controller = new AbortController();
  const streamPromise = (async () => {
    try {
      const resp = await fetch('/api/stream?seconds=300', {signal: controller.signal});
      const reader = resp.body.getReader(), dec = new TextDecoder();
      let buf = '', prev = null;
      while (true) {
        const {done, value} = await reader.read();
        if (done) { broken = n < 290; break; }
        buf += dec.decode(value, {stream: true});
        let idx;
        while ((idx = buf.indexOf('\\n\\n')) >= 0) {
          const line = buf.slice(0, idx).trim(); buf = buf.slice(idx + 2);
          if (!line.startsWith('data:')) continue;
          const now = Date.now();
          if (prev !== null) gaps.push((now - prev) / 1000);
          prev = now; n++;
          if (n === 5) {   // 第 5 秒并发一次健康检查：看会不会落到另一个实例
            fetch('/api/health').then(r => r.json())
              .then(h => log('并发健康检查：实例 ' + h.instance + '（收流的实例见最后一条）'));
          }
        }
      }
    } catch (e) { broken = true; }
  })();
  // 同时等流结束或 310 秒超时
  await Promise.race([streamPromise, new Promise(r => setTimeout(r, 310000))]);
  const avg = gaps.length ? gaps.reduce((a, b) => a + b, 0) / gaps.length : 0;
  const worst = gaps.length ? Math.max(...gaps) : 0;
  log('收到 ' + n + ' 条，平均间隔 ' + avg.toFixed(2) + 's，最大间隔 ' + worst.toFixed(2) + 's，'
      + '总时长 ' + ((Date.now() - t0) / 1000).toFixed(0) + 's');
  const smooth = gaps.length > 200 && avg < 2 && worst < 10;
  const verdict = document.getElementById('verdict');
  if (broken) { verdict.textContent = '✗ 流被缓冲或掐断 → 建议改用单机容器'; verdict.className = 'fail'; }
  else if (smooth) { verdict.textContent = '✓ 流式可用（5 分钟不断、逐秒到达）→ 可以用 serverless'; verdict.className = 'pass'; }
  else { verdict.textContent = '？间隔异常（被聚合缓冲）→ 倾向单机容器'; verdict.className = 'fail'; }
  document.getElementById('spin').textContent = '';
}
</script></body></html>"""


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
