#!/usr/bin/env bash
# start.sh — 启动服务
#   本地：目录可写，沿用现在的行为（.venv，127.0.0.1:8002）
#   火山 veFaaS：代码目录只读，依赖已由 build.sh 装好，监听平台注入的端口（0.0.0.0）
set -euo pipefail
cd "$(dirname "$0")"

can_write() { (umask 077; : > .write-check) 2>/dev/null || return 1; [ -f .write-check ] || return 1; rm -f .write-check; }

if can_write; then
  # ---------- 本地 ----------
  PY=".venv/bin/python"
  if [ ! -x "$PY" ]; then
    echo "首次运行：创建虚拟环境并安装依赖…"
    uv venv --python 3.12 .venv
    uv pip install --python "$PY" -q -e ".[dev]"
  fi
  HOST="${HOST:-127.0.0.1}"
  PORT="${PORT:-8002}"
else
  # ---------- 火山 veFaaS ----------
  export PYTHONDONTWRITEBYTECODE=1
  export TZ=Asia/Shanghai                      # 代码里的“今天”已按北京时间算，这里再兜一层
  LIBDIR="${PYLIBS_DIR:-.pylibs}"
  [ -d "$LIBDIR" ] || { echo "缺少依赖目录 $LIBDIR：请把平台的构建命令设为 bash build.sh" >&2; exit 1; }
  export PYTHONPATH="$PWD/$LIBDIR:$PWD/src${PYTHONPATH:+:$PYTHONPATH}"
  PY="${PYTHON:-python3}"
  command -v "$PY" >/dev/null 2>&1 || PY=python
  HOST="0.0.0.0"
  PORT="${_FAAS_RUNTIME_PORT:-${PORT:-8000}}"   # 平台注入的端口；必须 0.0.0.0 网关才能访问
fi

exec "$PY" -m uvicorn travel_guard.main:app --host "$HOST" --port "$PORT" --timeout-graceful-shutdown 20
