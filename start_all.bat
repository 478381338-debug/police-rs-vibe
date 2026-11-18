@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 青山卫士 · 自动启动

call "%~dp0start_server_silent.bat"
timeout /t 4 >nul

if exist "tools\cloudflared.exe" (
  echo 启动公网隧道...
  start "EcoPoliceTunnel" /min "%~dp0run_tunnel.bat"
  powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\get_public_url.ps1"
) else (
  echo 未找到 tools\cloudflared.exe，请先运行 start_public.bat 下载。
)
