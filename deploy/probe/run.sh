#!/usr/bin/env bash
# 探针启动命令（控制台里填 ./run.sh）
set -euo pipefail
cd "$(dirname "$0")"
export PYTHONDONTWRITEBYTECODE=1
export TZ=Asia/Shanghai
LIBDIR="${PYLIBS_DIR:-.pylibs}"
[ -d "$LIBDIR" ] || { echo "缺少依赖目录 $LIBDIR：先执行 bash build.sh" >&2; exit 1; }
export PYTHONPATH="$PWD/$LIBDIR${PYTHONPATH:+:$PYTHONPATH}"
PY="${PYTHON:-python3}"
command -v "$PY" >/dev/null 2>&1 || PY=python
HOST="0.0.0.0"
PORT="${_FAAS_RUNTIME_PORT:-${PORT:-8000}}"
exec "$PY" -m uvicorn app:app --host "$HOST" --port "$PORT"
