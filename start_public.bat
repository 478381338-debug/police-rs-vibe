@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 青山卫士 · 公网访问

rem 1) 检查本地服务是否在运行
netstat -ano | findstr ":8080" | findstr LISTENING >nul
if errorlevel 1 (
  echo [1/3] 启动本地服务窗口...
  start "EcoPoliceServer" "%~dp0start_server_silent.bat"
  timeout /t 4 >nul
) else (
  echo [1/3] 本地服务已在运行
)

rem 2) 准备 cloudflared
if not exist "tools\cloudflared.exe" (
  echo [2/3] 首次运行，下载 cloudflared（约 50 MB）...
  powershell -NoProfile -Command "New-Item -ItemType Directory -Force tools ^| Out-Null; Invoke-WebRequest -Uri 'https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe' -OutFile 'tools\cloudflared.exe'"
  if errorlevel 1 (
    echo cloudflared 下载失败。请手动下载并放到 tools\cloudflared.exe
    pause
    exit /b 1
  )
) else (
  echo [2/3] cloudflared 已存在
)

rem 3) 启动隧道并等待公网地址
echo [3/3] 建立公网隧道（约 5~15 秒）...
start "EcoPoliceTunnel" /min "%~dp0run_tunnel.bat"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\get_public_url.ps1"
echo.
echo 公网地址已写入 public_url.txt。
echo 注意：quick tunnel 的地址每次重启都会变化；需要固定域名请用 Cloudflare 命名隧道或云服务器。
pause
