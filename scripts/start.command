#!/bin/bash
# Mac 双击启动：启动服务并打开浏览器（Ctrl+C 停止）
cd "$(dirname "$0")/.." || exit 1
(sleep 1; open "http://127.0.0.1:${JCD_PORT:-8765}") &
exec python3 app.py
