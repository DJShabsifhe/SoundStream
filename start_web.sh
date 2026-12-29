#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

echo "========================================"
echo "  SoundStream 一键启动"
echo "========================================"

if [ ! -x ".venv/bin/python" ]; then
    echo "[1/3] 正在创建独立运行环境..."
    python3 -m venv .venv
fi

PYTHON=".venv/bin/python"
if ! "$PYTHON" -c "import flask, flask_socketio, flask_cors, pyaudio, numpy" >/dev/null 2>&1; then
    echo "[2/3] 首次运行，正在自动安装依赖（需要联网）..."
    "$PYTHON" -m pip install --upgrade pip
    "$PYTHON" -m pip install -r requirements.txt
else
    echo "[2/3] 运行环境已就绪。"
fi

echo "[3/3] 正在启动控制界面: http://localhost:6001"
exec "$PYTHON" web_sender.py
