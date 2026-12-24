# Clean-directory reproduction + same-voice video patch (Scheme 1) + UTF-8 log refresh + repack script
# Run in the user's normal PowerShell outside sandbox.
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

$Repo = "F:\警务遥感"
$Git = "F:\ZCodeSkillTools\runtime\git\cmd\git.exe"
$Py = "$Repo\.venv\Scripts\python.exe"
$PkgDir = "$Repo\outputs\AI创新应用挑战赛_国赛提交包_v1.3.0"
$OutZip = "$Repo\outputs\AI创新应用挑战赛_国赛提交包_v1.3.0.zip"
$Clean = "$Repo\.tmp\clean_repro_v131"
$SrcZip = "$PkgDir\04_源码\生态警务遥感预警与AI智能复核平台_源码_v1.3.0.zip"
$ReproStage = "$Repo\.tmp\v131_docs\08_独立复现记录"

function Run-Checked([string]$Label, [string[]]$ArgList) {
    Write-Host ">>> $Label"
    & $Py @ArgList
    if ($LASTEXITCODE -ne 0) { throw "$Label failed with exit code $LASTEXITCODE" }
}

Write-Host "=== [1/5] Patch video p3/p4 (same Edge TTS voice) & refresh s6_2 + concat ==="
Run-Checked "patch_hw_p3p4.py" @("$Repo\.tmp\v13_video\patch_hw_p3p4.py")

Write-Host "=== [2/5] Refresh UTF-8 git_log snapshots (HEAD) ==="
if (Test-Path $Git) {
    $fixesDir = "$Repo\.tmp\v13_video\fixes"
    New-Item -ItemType Directory -Force -Path $fixesDir | Out-Null
    & $Git -C $Repo -c i18n.logOutputEncoding=utf-8 log -n 15 --oneline | Set-Content -Encoding utf8 "$fixesDir\git_log_oneline.txt"
    & $Git -C $Repo -c i18n.logOutputEncoding=utf-8 log -n 15 --stat | Set-Content -Encoding utf8 "$fixesDir\git_log_stat.txt"
}

Write-Host "=== [3/5] Build initial source zip (current HEAD) ==="
Run-Checked "build_chuanzhi_release (initial)" @("$Repo\scripts\build_chuanzhi_release.py")

Write-Host "=== [4/5] Run clean unpacked reproducibility check ==="
if (Test-Path $Clean) { Remove-Item -Recurse -Force $Clean }
New-Item -ItemType Directory -Force -Path $Clean | Out-Null
Expand-Archive -Path $SrcZip -DestinationPath $Clean -Force
$AppDir = (Get-ChildItem -Path $Clean -Directory | Select-Object -First 1).FullName

Push-Location $AppDir
try {
    $env:POLICE_DEMO_MODE = "1"
    $env:POLICE_AGENT_LLM_ENABLED = "0"
    Remove-Item Env:POLICE_DEMO_PASSWORD -ErrorAction SilentlyContinue
    foreach ($r in @("ADMIN", "COMMANDER", "OFFICER", "REVIEWER")) {
        Remove-Item "Env:POLICE_DEMO_PASSWORD_$r" -ErrorAction SilentlyContinue
    }
    New-Item -ItemType Directory -Force -Path ".tmp" | Out-Null
    & $Py -m pytest tests --collect-only -q | Set-Content -Encoding utf8 ".tmp\collect.log"
    if ($LASTEXITCODE -ne 0) { throw "pytest collect failed with exit code $LASTEXITCODE" }
    & $Py -m pytest tests/test_eval_truth.py tests/test_eval_scoring.py tests/test_b_reasoning_gate.py tests/test_material_impact.py tests/test_review_counterfactual.py tests/test_mcp_and_legal.py -q | Set-Content -Encoding utf8 ".tmp\core_ai.log"
    if ($LASTEXITCODE -ne 0) { throw "pytest core AI modules failed with exit code $LASTEXITCODE" }
    Run-Checked "eval_ablation (clean dir)" @("tools\eval_ablation.py", "--inject-faults", "--out", ".tmp\ablation_clean.md")
    Run-Checked "review value eval (20 scenarios)" @("scripts\run_review_value_eval.py", "--batch-dir", ".tmp\value20")
    Run-Checked "material impact compute" @("scripts\run_material_impact_eval.py", "--stage", "compute", "--out", ".tmp\replay")
    Run-Checked "material impact grade" @("scripts\run_material_impact_eval.py", "--stage", "grade", "--out", ".tmp\replay")
} finally {
    Pop-Location
}

Write-Host "=== [5/5] Stage sanitized logs BEFORE final 10-gate build ==="
if (Test-Path "$AppDir\.tmp\ablation_clean.md") {
    Copy-Item -Force "$AppDir\.tmp\ablation_clean.md" "$Repo\.tmp\v13_video\eval\ablation_v13_report.md"
}
New-Item -ItemType Directory -Force -Path $ReproStage | Out-Null
& $Py -c @"
import pathlib, re
app = pathlib.Path(r'$AppDir\.tmp')
stage = pathlib.Path(r'$ReproStage')
eval_dir = pathlib.Path(r'$Repo\.tmp\v13_video\eval')
def clean(s):
    s = re.sub(r'(?i)[A-Z]:\\(?:警务遥感|璀﹀姟閬ユ劅)\\\.venv\\', '<venv>/', s)
    s = re.sub(r'(?i)[A-Z]:\\[^\s\"\']*?(?:clean_repro_v131|警务遥感|璀﹀姟閬ユ劅)[^\s\"\']*?\\(?=(?:app|tests|scripts|tools)\\)', '<clean_repro>/', s)
    s = re.sub(r'(?i)C:\\Users\\[^\\/\s\"\']+', '<user_home>', s)
    s = s.replace(r'$Clean', '<clean_repro>').replace(r'$Repo', '<repo>')
    return s
for fn in ('collect.log', 'core_ai.log'):
    sp = app / fn
    if sp.is_file():
        txt = clean(sp.read_text(encoding='utf-8-sig', errors='ignore'))
        (stage / fn).write_text(txt, encoding='utf-8')
        if fn == 'core_ai.log' and eval_dir.is_dir():
            (eval_dir / 'core_modules.log').write_text(txt, encoding='utf-8')
"@
if ($LASTEXITCODE -ne 0) { throw "log sanitization failed with exit code $LASTEXITCODE" }

foreach ($sub in @("value20", "replay")) {
    $dstSub = "$Repo\.tmp\v13_video\eval\$sub"
    if (Test-Path $dstSub) { Remove-Item -Recurse -Force $dstSub }
    if (Test-Path "$AppDir\.tmp\$sub") { Copy-Item -Recurse -Force "$AppDir\.tmp\$sub" $dstSub }
}

Run-Checked "build_chuanzhi_release (final, all 10 gates incl. 08 logs)" @("$Repo\scripts\build_chuanzhi_release.py")
Write-Host "ALL DONE!"
