#!/usr/bin/env bash
# start.sh — 启动旅行避坑助手 Web（本机开发用）
#   首次运行会自动创建 .venv 并安装依赖；之后直接跑。
#   环境变量见 .env.example（或直接用 shell 已导出的变量）。
set -euo pipefail
cd "$(dirname "$0")"

PY=".venv/bin/python"

if [ ! -x "$PY" ]; then
  echo "首次运行：创建虚拟环境并安装依赖…"
  uv venv --python 3.12 .venv
  uv pip install --python "$PY" -q -e ".[dev]"
fi

# 必需密钥检查（只看变量名，不打印值）
if [ -z "${DASHSCOPE_TOKEN_PLAN_API_KEY:-}" ] && [ -z "${LLM_API_KEY:-}" ] && [ ! -f .env ]; then
  echo "警告：未检测到 DASHSCOPE_TOKEN_PLAN_API_KEY（设置环境变量或参考 .env.example 创建 .env）"
fi
if [ -z "${AMAP_MAPS_API_KEY:-}" ] && [ ! -f .env ]; then
  echo "警告：未检测到 AMAP_MAPS_API_KEY"
fi

exec "$PY" -m uvicorn travel_guard.main:app --host 127.0.0.1 --port 8300
