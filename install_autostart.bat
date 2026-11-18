@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 创建“登录时自动启动本地网站”的快捷方式（无需管理员）...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\make_startup_shortcut.ps1" -Target "%~dp0start_server_silent.bat" -Name "EcoPoliceWeb.lnk" -Desc "EcoPolice Web (local)"
if errorlevel 1 (
  echo 创建失败。
) else (
  echo 成功。下次登录 Windows 会自动启动本地网站（不开公网）。
  echo 取消：删除“启动”文件夹中的 EcoPoliceWeb.lnk
)
pause
