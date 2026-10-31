#!/usr/bin/env bash
# 建立期货执行 sidecar 的独立 Python 3.12 环境并安装 tqsdk。
# tqsdk 不支持主环境的 Python 3.14，故单独放在 .venv-ctp。
set -euo pipefail
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
VENV="$ROOT/.venv-ctp"
PY=${CTP_PYTHON:-python3.12}

command -v "$PY" >/dev/null 2>&1 || { echo "需要 $PY（Homebrew: brew install python@3.12）"; exit 1; }
if [ ! -x "$VENV/bin/python" ]; then
  echo "[ctp] 创建 $VENV"
  "$PY" -m venv "$VENV"
fi
"$VENV/bin/pip" install --quiet --upgrade pip
echo "[ctp] 预装二进制科学计算依赖（避免 scipy 源码编译）..."
hint() {
  echo "[ctp] 安装失败。若当前 pip 索引（见上方 Looking in indexes）没有 macOS/arm64 轮子，可改用官方源重跑："
  echo "      PIP_INDEX_URL=https://pypi.org/simple bash scripts/ctp_setup.sh"
  exit 1
}
"$VENV/bin/pip" install --only-binary=:all: numpy pandas scipy 2>&1 | grep -v "^  " || hint
echo "[ctp] 安装 tqsdk ..."
"$VENV/bin/pip" install tqsdk 2>&1 | grep -v "^  " || hint
"$VENV/bin/python" -c "import tqsdk; print('[ctp] tqsdk', tqsdk.__version__, '就绪')"
echo "[ctp] 启动网关：TQ_USER=... TQ_PWD=... CTP_MODE=kq $VENV/bin/python scripts/ctp_gateway.py"
