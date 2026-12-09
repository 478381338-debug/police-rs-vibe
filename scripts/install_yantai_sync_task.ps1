<#
注册 Windows 开机增量同步任务（方案 §6）。

用法（管理员 PowerShell，在仓库根目录）：
  .\scripts\install_yantai_sync_task.ps1 `
      -BaseUrl https://sync.example.gov.cn `
      -Root D:\PoliceRS\yantai_sync `
      -Python F:\警务遥感\.venv\Scripts\python.exe `
      -Token '<credential_id>.<secret>' `
      -Credential (Get-Credential)

要点：
- 令牌仅以 DPAPI(CurrentUser) 密文落在受限目录，不写命令行、脚本、环境变量或日志；
- 任务用密码登录方式运行（LogonType Password），保证无人登录时也能读取网络与 DPAPI；
  不要用 S4U，否则 DPAPI 解密和网络访问都会失效；
- 开机触发 + 每 15 分钟重复，MultipleInstances=IgnoreNew，硬上限 14 分钟。
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$BaseUrl,
    [Parameter(Mandatory = $true)][string]$Root,
    [string]$Channel = "yantai-core",
    [string]$Python = "python",
    [string]$Proxy = "",
    [string]$Token,
    [System.Management.Automation.PSCredential]$Credential,
    [switch]$SkipRegister,
    [switch]$TestRun
)

$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Security
$rootPath = [System.IO.Path]::GetFullPath($Root)
$stateDir = Join-Path $rootPath "state"
$secretDir = Join-Path $rootPath "secret"
foreach ($dir in @($rootPath, $stateDir, $secretDir,
                   (Join-Path $rootPath "mirror"), (Join-Path $rootPath "staging"),
                   (Join-Path $rootPath "quarantine"))) {
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
}

# 任务账户与运维账户最小权限：仅当前用户可读写镜像与秘密目录。
& icacls.exe $rootPath /inheritance:r /grant:r "$($env:USERNAME):(OI)(CI)M" | Out-Null
& icacls.exe $secretDir /inheritance:r /grant:r "$($env:USERNAME):(OI)(CI)M" | Out-Null

$tokenFile = Join-Path $secretDir "sync_token.bin"
if ($Token) {
    $plain = [System.Text.Encoding]::UTF8.GetBytes($Token)
    $cipher = [System.Security.Cryptography.ProtectedData]::Protect(
        $plain, $null, [System.Security.Cryptography.DataProtectionScope]::CurrentUser)
    [System.IO.File]::WriteAllBytes($tokenFile, $cipher)
    Write-Host "令牌已加密写入 $tokenFile"
} elseif (-not (Test-Path $tokenFile)) {
    throw "缺少 -Token，且 $tokenFile 不存在"
}

$pullScript = Join-Path $PSScriptRoot "yantai_sync_pull.py"
if (-not (Test-Path $pullScript)) { throw "找不到 $pullScript" }
$pythonPath = (Get-Command $Python -ErrorAction Stop).Source

$arguments = @(
    "`"$pullScript`"",
    "--base-url", $BaseUrl,
    "--channel", $Channel,
    "--root", "`"$rootPath`"",
    "--token-file", "`"$tokenFile`"",
    "--budget", "780"
)
if ($Proxy) { $arguments += @("--proxy", $Proxy) }
$arguments = $arguments -join " "

if ($TestRun) {
    Write-Host "执行一次同步自检……"
    $testArgs = @($pullScript, "--base-url", $BaseUrl, "--channel", $Channel,
                  "--root", $rootPath, "--token-file", $tokenFile, "--budget", "300")
    if ($Proxy) { $testArgs += @("--proxy", $Proxy) }
    & $pythonPath @testArgs
    Write-Host "退出码：$LASTEXITCODE"
}

if ($SkipRegister) { return }

if (-not $Credential) {
    $Credential = Get-Credential -UserName "$env:USERDOMAIN\$env:USERNAME" `
        -Message "输入任务账户密码（用于无人登录时运行；DPAPI 与网络访问都需要）"
}
$userName = $Credential.UserName

$action = New-ScheduledTaskAction -Execute $pythonPath -Argument $arguments `
    -WorkingDirectory (Split-Path $PSScriptRoot -Parent)

$startup = New-ScheduledTaskTrigger -AtStartup
$repeat = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(2) `
    -RepetitionInterval (New-TimeSpan -Minutes 15)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 14) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$principal = New-ScheduledTaskPrincipal -UserId $userName -LogonType Password `
    -RunLevel Limited

Register-ScheduledTask -TaskName "YantaiSyncPull" -Action $action `
    -Trigger @($startup, $repeat) -Settings $settings -Principal $principal `
    -Description "烟台警务遥感增量同步：开机与每 15 分钟拉取已发布轻量版本" `
    -Password $Credential.GetNetworkCredential().Password -Force | Out-Null

Write-Host "任务 YantaiSyncPull 已注册。"
Write-Host "查看：Get-ScheduledTaskInfo YantaiSyncPull"
Write-Host "日志：$(Join-Path $stateDir 'sync.log')"