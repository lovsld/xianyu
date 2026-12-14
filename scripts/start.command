#!/bin/bash
# Mac 双击启动：启动服务并打开浏览器（Ctrl+C 停止）
# 默认局域网可访问（0.0.0.0）；要加密码取消下一行注释并修改：
# export JCD_PASSWORD=你的密码
cd "$(dirname "$0")/.." || exit 1
(sleep 1; open "http://127.0.0.1:${JCD_PORT:-8765}") &
exec python3 app.py
