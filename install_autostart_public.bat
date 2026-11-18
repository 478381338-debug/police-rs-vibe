@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 创建“登录时自动启动本地网站 + 公网隧道”的快捷方式（无需管理员）...
echo 注意：公网隧道会把网站暴露到互联网；当前站点无登录鉴权，请勿放真实敏感数据。
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\make_startup_shortcut.ps1" -Target "%~dp0start_all.bat" -Name "EcoPoliceWebPublic.lnk" -Desc "EcoPolice Web (local+public)"
echo 公网地址会写入 public_url.txt（每次重启可能变化）。
echo 取消：删除“启动”文件夹中的 EcoPoliceWebPublic.lnk
pause
