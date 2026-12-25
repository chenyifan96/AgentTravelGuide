#!/usr/bin/env bash
# build.sh — 构建阶段：把依赖装到代码目录下的 .pylibs/（火山 veFaaS 构建阶段执行）
set -euo pipefail
cd "$(dirname "$0")"

PY="${PYTHON:-python3}"
command -v "$PY" >/dev/null 2>&1 || PY=python
LIBDIR="${PYLIBS_DIR:-.pylibs}"

echo "[build] Python: $($PY -V 2>&1)"
# 平台以受限用户构建，venv 和用户目录都不可靠，所以统一装进代码目录
"$PY" -m pip install --target "$LIBDIR" -r requirements.txt

# 与运行时同样的方式做一次导入自检
PYTHONPATH="$LIBDIR:src" "$PY" -c "import travel_guard.main; print('[build] 依赖自检通过')"
echo "[build] 完成"
