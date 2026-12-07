#!/bin/bash
cd "$(dirname "$0")"
command -v python3 >/dev/null || { echo "请先安装 Python 3.10+：https://www.python.org/downloads/"; read; exit 1; }
if [ ! -f .venv/ok ]; then
  echo "首次运行，正在安装依赖，约需几分钟..."
  python3 -m venv .venv && .venv/bin/pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt \
    && .venv/bin/python -m playwright install chromium && touch .venv/ok || { read; exit 1; }
fi
.venv/bin/python app.py
