#!/usr/bin/env bash
# build.sh — 构建阶段：把依赖装到代码目录下的 .pylibs/（火山 veFaaS 构建阶段执行）
set -euo pipefail
cd "$(dirname "$0")"

PY="${PYTHON:-python3}"
command -v "$PY" >/dev/null 2>&1 || PY=python
LIBDIR="${PYLIBS_DIR:-.pylibs}"

echo "[build] Python: $($PY -V 2>&1)"
# 火山内网镜像的 langchain 最高 1.5.2，缺代码需要的 1.7+；
# 用阿里云公共镜像（数据中心友好，requirements.txt 就是按这个源锁定的）
export PIP_INDEX_URL="https://mirrors.aliyun.com/pypi/simple/"
# caio（fastmcp 依赖链上的可选后端）只有 manylinux_2_34 wheel，本构建镜像
# （Debian 10，glibc 2.28）装不了，只能源码编译。源码编译需要 setuptools/wheel/Cython——
# 先装进 .pylibs 并用 PYTHONPATH 暴露，配合 --no-build-isolation，避免每个包
# 在临时隔离环境里重复下载构建依赖（镜像慢时会长时间卡住）。
# 构建以受限用户运行，不能动系统 site-packages（也不能升级系统 pip），所以全部进 LIBDIR。
"$PY" -m pip install --target "$LIBDIR" setuptools wheel Cython
PYTHONPATH="$LIBDIR${PYTHONPATH:+:$PYTHONPATH}" \
  "$PY" -m pip install --no-build-isolation --target "$LIBDIR" -r requirements.txt

# 与运行时同样的方式做一次导入自检
PYTHONPATH="$LIBDIR:src" "$PY" -c "import travel_guard.main; print('[build] 依赖自检通过')"
echo "[build] 完成"
