# 注册烟台准实时任务（Windows 任务计划程序）
# 错峰安排：
#   CDSE     每日 01:15 / 07:15 / 13:15 / 19:15（随机抖动 5 分钟）
#   GEE      每日 08:45
#   GSCloud  每日 09:15（data/yantai_gscloud/inbox）
#   Retention 每日 03:30（scripts/yantai_prune.py --apply）
# 用法（当前用户可以注册；若提示权限不足，请用“以管理员身份运行”的 PowerShell）：
#   powershell -ExecutionPolicy Bypass -File scripts\install_yantai_nrt_task.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\install_yantai_nrt_task.ps1 -Remove
param(
  [string]$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path,
  [string]$Python = "",
  [switch]$Remove
)

$ErrorActionPreference = "Stop"
if (-not $Python) {
  # 版本发布要写 warning_runs/events，需要 cryptography；Web venv 依赖最全。
  $Python = Join-Path $Root ".venv\Scripts\python.exe"
  if (-not (Test-Path $Python)) {
    $Python = Join-Path $Root ".venv_mw\Scripts\python.exe"
  }
}
$TaskCdse = "EcoPolice_Yantai_NRT_CDSE"
$TaskGee = "EcoPolice_Yantai_NRT_GEE"
$TaskGsCloud = "EcoPolice_Yantai_NRT_GSCloud"
$TaskRetention = "EcoPolice_Yantai_Retention"
$WrapperCdse = Join-Path $Root "scripts\run_yantai_nrt_cdse.cmd"
$WrapperGee = Join-Path $Root "scripts\run_yantai_nrt_gee.cmd"
$WrapperGsCloud = Join-Path $Root "scripts\run_yantai_nrt_gscloud.cmd"
$PruneScript = Join-Path $Root "scripts\yantai_prune.py"

if ($Remove) {
  foreach ($name in @($TaskCdse, $TaskGee, $TaskGsCloud, $TaskRetention)) {
    if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
      Unregister-ScheduledTask -TaskName $name -Confirm:$false
      Write-Host "已删除任务 $name"
    }
  }
  exit 0
}

foreach ($path in @($WrapperCdse, $WrapperGee, $WrapperGsCloud, $PruneScript)) {
  if (-not (Test-Path $path)) { throw "找不到脚本：$path" }
}
if (-not (Test-Path $Python)) { throw "找不到 Python：$Python" }

# 避免笔记本切电源时被系统强杀（0xC000013A）；电池状态下也允许启动与继续。
$settings = New-ScheduledTaskSettingsSet `
  -StartWhenAvailable `
  -DontStopOnIdleEnd `
  -ExecutionTimeLimit (New-TimeSpan -Minutes 45) `
  -MultipleInstances IgnoreNew `
  -AllowStartIfOnBatteries `
  -DontStopIfGoingOnBatteries

$actionCdse = New-ScheduledTaskAction -Execute "cmd.exe" `
  -Argument ('/c "{0}"' -f $WrapperCdse) -WorkingDirectory $Root
$cdseTriggers = @(
  New-ScheduledTaskTrigger -Daily -At "01:15" -RandomDelay (New-TimeSpan -Minutes 5)
  New-ScheduledTaskTrigger -Daily -At "07:15" -RandomDelay (New-TimeSpan -Minutes 5)
  New-ScheduledTaskTrigger -Daily -At "13:15" -RandomDelay (New-TimeSpan -Minutes 5)
  New-ScheduledTaskTrigger -Daily -At "19:15" -RandomDelay (New-TimeSpan -Minutes 5)
)
Register-ScheduledTask -TaskName $TaskCdse -Action $actionCdse -Trigger $cdseTriggers `
  -Settings $settings -Description "每日4次错峰检查CDSE烟台新景并自动生成准实时版本" -Force | Out-Null
Write-Host "已注册 $TaskCdse（01:15/07:15/13:15/19:15，随机延迟5分钟）"

$actionGee = New-ScheduledTaskAction -Execute "cmd.exe" `
  -Argument ('/c "{0}"' -f $WrapperGee) -WorkingDirectory $Root
$triggerGee = New-ScheduledTaskTrigger -Daily -At "08:45"
Register-ScheduledTask -TaskName $TaskGee -Action $actionGee -Trigger $triggerGee `
  -Settings $settings -Description "每日扫描 data/yantai_gee/inbox 并发布GEE增量版本" -Force | Out-Null
Write-Host "已注册 $TaskGee（每日 08:45）"

$actionGsCloud = New-ScheduledTaskAction -Execute "cmd.exe" `
  -Argument ('/c "{0}"' -f $WrapperGsCloud) -WorkingDirectory $Root
$triggerGsCloud = New-ScheduledTaskTrigger -Daily -At "09:15"
Register-ScheduledTask -TaskName $TaskGsCloud -Action $actionGsCloud -Trigger $triggerGsCloud `
  -Settings $settings -Description "每日扫描 data/yantai_gscloud/inbox 高分复核批次" -Force | Out-Null
Write-Host "已注册 $TaskGsCloud（每日 09:15）"

$actionRetention = New-ScheduledTaskAction -Execute $Python `
  -Argument ('"{0}" --apply' -f $PruneScript) -WorkingDirectory $Root
$triggerRetention = New-ScheduledTaskTrigger -Daily -At "03:30"
Register-ScheduledTask -TaskName $TaskRetention -Action $actionRetention -Trigger $triggerRetention `
  -Settings $settings -Description "每日按数量+TTL清理过期遥感运行与缓存（人工研判永久保留）" -Force | Out-Null
Write-Host "已注册 $TaskRetention（每日 03:30）"

Write-Host ""
Write-Host "查看状态：Get-ScheduledTask -TaskName EcoPolice_Yantai_* | Format-Table TaskName, State"
Write-Host "日志：logs\yantai_nrt_cdse.log、logs\yantai_nrt_gee.log、logs\yantai_nrt_gscloud.log"
Write-Host "清理预演：& `"$Python`" `"$PruneScript`" --dry-run"
Write-Host "立即测试：& `"$Python`" `"$Root\scripts\yantai_nrt_daemon.py`" --mode cdse --once"