# Offline verification suite for ConcPlanVerify R1 tool fixes (Windows PowerShell 5.1)
param(
    [switch]$SkipRust
)

$ErrorActionPreference = 'Continue'
$RepoRoot = Split-Path -Parent $PSScriptRoot
Push-Location $RepoRoot

$EvidenceDir = Join-Path $RepoRoot "docs\review\r1_evidence"
New-Item -ItemType Directory -Force -Path $EvidenceDir | Out-Null

$env:PYTHONPATH = "src;."
$env:CONCPLAN_RUN_LIVE_LLM_TESTS = ""
$PyExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $PyExe)) {
    throw "Missing virtualenv Python at $PyExe"
}

$Results = [ordered]@{
    schema = "concir-r1-test-results/1"
    offline_only = $true
    live_llm_calls_made = 0
    steps = @()
}

function Run-Step {
    param(
        [string]$Name,
        [string]$CommandDisplay,
        [scriptblock]$Action
    )
    Write-Host "=== [$Name] $CommandDisplay ==="
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $output = & $Action 2>&1 | ForEach-Object { $_.ToString() }
    $code = $LASTEXITCODE
    $sw.Stop()
    $text = ($output -join "`n")
    Write-Host $text
    $step = [ordered]@{
        name = $Name
        command = $CommandDisplay
        exit_code = $code
        duration_s = [Math]::Round($sw.Elapsed.TotalSeconds, 2)
        output_tail = ($output | Select-Object -Last 20)
    }
    $Results.steps += $step
    if ($code -ne 0) {
        $Results | ConvertTo-Json -Depth 6 | Set-Content -Encoding UTF8 (Join-Path $EvidenceDir "test_results.json")
        Pop-Location
        throw "Step '$Name' failed with exit code $code"
    }
    return $text
}

if (-not $SkipRust) {
    Run-Step -Name "unipn_tests" -CommandDisplay "cargo test --offline (backends/unipn)" -Action {
        Push-Location (Join-Path $RepoRoot "backends\unipn")
        $prevTc = $env:RUSTUP_TOOLCHAIN
        Remove-Item Env:RUSTUP_TOOLCHAIN -ErrorAction SilentlyContinue
        cargo test --offline
        $rc = $LASTEXITCODE
        if ($null -ne $prevTc) { $env:RUSTUP_TOOLCHAIN = $prevTc }
        Pop-Location
        cmd /c "exit $rc"
    } | Out-Null

    Run-Step -Name "concir_tests" -CommandDisplay "RUSTUP_TOOLCHAIN=stable cargo test --workspace --offline (backends/concir)" -Action {
        Push-Location (Join-Path $RepoRoot "backends\concir")
        $env:RUSTUP_TOOLCHAIN = "stable"
        cargo test --workspace --offline
        $rc = $LASTEXITCODE
        Pop-Location
        cmd /c "exit $rc"
    } | Out-Null

    Run-Step -Name "spn_tests" -CommandDisplay "RUSTUP_TOOLCHAIN=nightly-2026-11-25 cargo test --offline (backends/spn)" -Action {
        Push-Location (Join-Path $RepoRoot "backends\spn")
        $env:RUSTUP_TOOLCHAIN = "nightly-2026-11-25"
        cargo test --offline
        $rc = $LASTEXITCODE
        Pop-Location
        cmd /c "exit $rc"
    } | Out-Null
}

$pyOut = Run-Step -Name "python_offline_suite" -CommandDisplay "python -m unittest discover -s tests -p test_*.py" -Action {
    & $PyExe -m unittest discover -s tests -p "test_*.py"
    $rc = $LASTEXITCODE
    cmd /c "exit $rc"
}

$ranCount = $null
$skippedCount = 0
if ($pyOut -match "Ran (\d+) tests") { $ranCount = [int]$Matches[1] }
if ($pyOut -match "skipped=(\d+)") { $skippedCount = [int]$Matches[1] }
$Results["python_unittest_summary"] = [ordered]@{
    ran = $ranCount
    skipped = $skippedCount
    skip_note = "CONCPLAN_RUN_LIVE_LLM_TESTS unset; test_live_deepseek_plan live tests skipped cleanly"
}

Run-Step -Name "historical_audit" -CommandDisplay "python scripts/audit_historical_results.py --out-dir docs/review/r1_evidence" -Action {
    & $PyExe scripts/audit_historical_results.py --out-dir $EvidenceDir
    $rc = $LASTEXITCODE
    cmd /c "exit $rc"
} | Out-Null

Run-Step -Name "offline_matrix_demo" -CommandDisplay "python scripts/run_offline_matrix_demo.py --out-dir docs/review/r1_evidence/offline_matrix_demo" -Action {
    & $PyExe scripts/run_offline_matrix_demo.py --out-dir (Join-Path $EvidenceDir "offline_matrix_demo")
    $rc = $LASTEXITCODE
    cmd /c "exit $rc"
} | Out-Null

Run-Step -Name "export_r1_evidence" -CommandDisplay "python scripts/export_r1_evidence.py --out-dir docs/review/r1_evidence" -Action {
    & $PyExe scripts/export_r1_evidence.py --out-dir $EvidenceDir
    $rc = $LASTEXITCODE
    cmd /c "exit $rc"
} | Out-Null

$Results | ConvertTo-Json -Depth 6 | Set-Content -Encoding UTF8 (Join-Path $EvidenceDir "test_results.json")
Write-Host "ALL R1 OFFLINE VERIFICATION CHECKS PASSED. Results written to docs/review/r1_evidence/test_results.json"
Pop-Location
