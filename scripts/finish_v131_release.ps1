# Clean-directory reproduction + repack script (run in the host PowerShell).
# Steps:
# 1) Build v1.3.0 package and clean source zip from current HEAD
# 2) Unpack source zip into an empty .tmp directory and run:
#    pytest collect, 6 core AI test modules, eval_ablation --inject-faults,
#    20-scenario review value eval, 11-sequence material impact replay
# 3) Copy the clean ablation report into staging and rebuild the package
# 4) Save sanitized repro logs to 08_独立复现记录 and refresh the deliverable zip
$ErrorActionPreference = "Stop"
$Repo = "F:\警务遥感"
$Py = "$Repo\.venv\Scripts\python.exe"
$PkgDir = "$Repo\outputs\AI创新应用挑战赛_国赛提交包_v1.3.0"
$OutZip = "$Repo\outputs\AI创新应用挑战赛_国赛提交包_v1.3.0.zip"
$Clean = "$Repo\.tmp\clean_repro_v131"
$SrcZip = "$PkgDir\04_源码\生态警务遥感预警与AI智能复核平台_源码_v1.3.0.zip"

function Run-Checked([string]$Label, [string[]]$ArgList) {
    Write-Host ">>> $Label"
    & $Py @ArgList
    if ($LASTEXITCODE -ne 0) { throw "$Label failed with exit code $LASTEXITCODE" }
}

Write-Host "=== [1/4] Build v1.3.0 package & clean source zip (current HEAD) ==="
Run-Checked "build_chuanzhi_release (initial)" @("$Repo\scripts\build_chuanzhi_release.py")

Write-Host "=== [2/4] Run clean unpacked reproducibility check ==="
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
    Write-Host ">>> pytest collect"
    & $Py -m pytest tests --collect-only -q | Out-File -Encoding utf8 ".tmp\collect.log"
    if ($LASTEXITCODE -ne 0) { throw "pytest collect failed with exit code $LASTEXITCODE" }
    Write-Host ">>> pytest core AI modules"
    & $Py -m pytest tests/test_eval_truth.py tests/test_eval_scoring.py tests/test_b_reasoning_gate.py tests/test_material_impact.py tests/test_review_counterfactual.py tests/test_mcp_and_legal.py -q | Out-File -Encoding utf8 ".tmp\core_ai.log"
    if ($LASTEXITCODE -ne 0) { throw "pytest core AI modules failed with exit code $LASTEXITCODE" }
    Run-Checked "eval_ablation (clean dir)" @("tools\eval_ablation.py", "--inject-faults", "--out", ".tmp\ablation_clean.md")
    Run-Checked "review value eval (20 scenarios)" @("scripts\run_review_value_eval.py", "--batch-dir", ".tmp\value20")
    Run-Checked "material impact compute" @("scripts\run_material_impact_eval.py", "--stage", "compute", "--out", ".tmp\replay")
    Run-Checked "material impact grade" @("scripts\run_material_impact_eval.py", "--stage", "grade", "--out", ".tmp\replay")
} finally {
    Pop-Location
}

Write-Host "=== [3/4] Refresh staging and rebuild package with clean-dir outputs ==="
if (Test-Path "$AppDir\.tmp\ablation_clean.md") {
    Copy-Item -Force "$AppDir\.tmp\ablation_clean.md" "$Repo\.tmp\v13_video\eval\ablation_v13_report.md"
}
# Keep the per-module core log in 03 consistent with the clean-dir run (82 passed).
$CoreLogText = (Get-Content -Raw -Encoding utf8 "$AppDir\.tmp\core_ai.log") -replace "C:\\Users\\[^\\/\s`"']+", "<user_home>"
if (Test-Path "$Repo\.tmp\v13_video\eval") {
    Set-Content -Path "$Repo\.tmp\v13_video\eval\core_modules.log" -Value $CoreLogText -Encoding utf8
    foreach ($sub in @("value20", "replay")) {
        $dstSub = "$Repo\.tmp\v13_video\eval\$sub"
        if (Test-Path $dstSub) { Remove-Item -Recurse -Force $dstSub }
        if (Test-Path "$AppDir\.tmp\$sub") { Copy-Item -Recurse -Force "$AppDir\.tmp\$sub" $dstSub }
    }
}
Run-Checked "build_chuanzhi_release (final)" @("$Repo\scripts\build_chuanzhi_release.py")

Write-Host "=== [4/4] Save sanitized repro logs into 08_独立复现记录 & refresh deliverable ZIP ==="
$ReproDst = "$PkgDir\08_独立复现记录"
foreach ($lf in @("collect.log", "core_ai.log")) {
    $sp = "$AppDir\.tmp\$lf"
    if (Test-Path $sp) {
        $txt = (Get-Content -Raw -Encoding utf8 $sp) -replace [regex]::Escape($Clean), "<clean_repro>" -replace [regex]::Escape($Repo), "<repo>" -replace "C:\\Users\\[^\\/\s`"']+", "<user_home>"
        Set-Content -Path "$ReproDst\$lf" -Value $txt -Encoding utf8
    }
}
if (Test-Path $OutZip) { Remove-Item -Force $OutZip }
& $Py -c @"
import pathlib, zipfile
pkg = pathlib.Path(r'$PkgDir')
out = pathlib.Path(r'$OutZip')
stored = {'.mp4','.zip','.png','.jpg','.jpeg','.webm','.pdf','.docx'}
with zipfile.ZipFile(out,'w',compression=zipfile.ZIP_DEFLATED,compresslevel=6) as zf:
    for p in sorted(pkg.rglob('*')):
        if p.is_file():
            ct = zipfile.ZIP_STORED if p.suffix.lower() in stored else zipfile.ZIP_DEFLATED
            zf.write(p, f'{pkg.name}/{p.relative_to(pkg).as_posix()}', compress_type=ct)
print('UPDATED ZIP:', out, round(out.stat().st_size/1e6, 2), 'MB')
"@
if ($LASTEXITCODE -ne 0) { throw "rezip failed with exit code $LASTEXITCODE" }
Write-Host "ALL DONE!"
