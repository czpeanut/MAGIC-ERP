#!/bin/bash
cd "$(dirname "$0")"
if [ ! -d .venv ]; then
  echo "第一次執行，正在安裝套件..."
  python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
fi
.venv/bin/python serve.py "$@"
