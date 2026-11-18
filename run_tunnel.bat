@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist logs mkdir logs
if not exist tools mkdir tools
title EcoPolice Cloudflared Tunnel
rem 当前网络屏蔽 QUIC，强制 HTTP/2
tools\cloudflared.exe tunnel --url http://127.0.0.1:8080 --no-autoupdate --protocol http2 > logs\cloudflared.log 2>&1
