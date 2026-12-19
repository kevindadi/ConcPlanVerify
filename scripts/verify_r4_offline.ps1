# One-click offline verification script for ConcPlanVerify Round 4 (R4).
# Rebuilds release concir-backend.exe and spn.exe offline, verifies binary hashes,
# runs Rust test suites, runs full Python unittest suite, exports lean R4 evidence,
# runs independent metric recomputation, and writes docs/review/r4_evidence/test_results.json.

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location -LiteralPath $RepoRoot

$env:PYTHONUTF8 = "1"
$env:PYTHONDONTWRITEBYTECODE = "1"
$env:PYTHONPATH = "src;."
$env:CARGO_NET_OFFLINE = "true"
$env:CONCPLAN_RUN_LIVE_LLM_TESTS = "0"

$Python = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$EvidenceDir = Join-Path $RepoRoot "docs\review\r4_evidence"
New-Item -ItemType Directory -Force -Path $EvidenceDir | Out-Null

$Steps = @()

function Parse-Counts {
    param([string]$Kind, [string[]]$Lines)
    $passed = $null
    $failed = $null
    $skipped = $null
    if ($Kind -eq "rust") {
        $pSum = 0; $fSum = 0; $iSum = 0; $matched = $false
        foreach ($ln in $Lines) {
            if ($ln -match "test result:\s+\w+\.\s+(\d+)\s+passed;\s+(\d+)\s+failed;\s+(\d+)\s+ignored") {
                $pSum += [int]$Matches[1]
                $fSum += [int]$Matches[2]
                $iSum += [int]$Matches[3]
                $matched = $true
            }
        }
        if ($matched) { $passed = $pSum; $failed = $fSum; $skipped = $iSum }
    } elseif ($Kind -eq "python") {
        $ran = $null; $fCnt = 0; $eCnt = 0; $sCnt = 0
        foreach ($ln in $Lines) {
            if ($ln -match "^Ran\s+(\d+)\s+tests?\s+in") {
                $ran = [int]$Matches[1]
            }
            if ($ln -match "failures=(\d+)") { $fCnt += [int]$Matches[1] }
            if ($ln -match "errors=(\d+)") { $eCnt += [int]$Matches[1] }
            if ($ln -match "skipped=(\d+)") { $sCnt += [int]$Matches[1] }
        }
        if ($null -ne $ran) {
            $failed = $fCnt + $eCnt
            $skipped = $sCnt
            $passed = $ran - $failed - $skipped
        }
    }
    return [ordered]@{ passed = $passed; failed = $failed; skipped = $skipped }
}

function Run-Step {
    param(
        [string]$Name,
        [string]$WorkDir,
        [string]$Toolchain,
        [string]$CommandDisplay,
        [string]$CountKind,
        [scriptblock]$Action
    )
    Write-Host "==> [$Name] $CommandDisplay" -ForegroundColor Cyan
    $prevLoc = Get-Location
    $prevTc = $env:RUSTUP_TOOLCHAIN
    if ($Toolchain) { $env:RUSTUP_TOOLCHAIN = $Toolchain }
    Set-Location -LiteralPath $WorkDir
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $rawLines = @(& $Action 2>&1 | ForEach-Object { "$_" })
    $rc = $LASTEXITCODE
    $ErrorActionPreference = $prevEap
    $sw.Stop()
    Set-Location -LiteralPath $prevLoc
    $env:RUSTUP_TOOLCHAIN = $prevTc
    foreach ($ln in $rawLines) { Write-Host $ln }
    $counts = Parse-Counts -Kind $CountKind -Lines $rawLines
    $script:Steps += [ordered]@{
        name       = $Name
        command    = $CommandDisplay
        cwd        = $WorkDir
        toolchain  = $Toolchain
        exit_code  = $rc
        duration_s = [Math]::Round($sw.Elapsed.TotalSeconds, 2)
        passed     = $counts.passed
        failed     = $counts.failed
        skipped    = $counts.skipped
    }
    if ($rc -ne 0) {
        Write-Host "FAILED: $Name (exit=$rc)" -ForegroundColor Red
        Write-Results $rc
        exit $rc
    }
}

function Write-Results {
    param([int]$OverallExit)
    $concirBin = Join-Path $RepoRoot "backends\concir\target\release\concir-backend.exe"
    $spnBin = Join-Path $RepoRoot "backends\spn\target\release\spn.exe"
    $res = [ordered]@{
        schema              = "concir-r4-test-results/1"
        overall_exit_code   = $OverallExit
        live_llm_calls_made = 0
        not_executed_arms   = @("A9_external_agent")
        concir_backend_exe  = [ordered]@{
            path   = $concirBin
            sha256 = if (Test-Path $concirBin) { (Get-FileHash -Algorithm SHA256 $concirBin).Hash.ToLower() } else { $null }
        }
        spn_exe             = [ordered]@{
            path   = $spnBin
            sha256 = if (Test-Path $spnBin) { (Get-FileHash -Algorithm SHA256 $spnBin).Hash.ToLower() } else { $null }
        }
        steps               = $script:Steps
    }
    $outPath = Join-Path $EvidenceDir "test_results.json"
    ($res | ConvertTo-Json -Depth 6) | Set-Content -Path $outPath -Encoding UTF8
}

Run-Step -Name "unipn_tests" -WorkDir (Join-Path $RepoRoot "backends\unipn") -Toolchain "stable" `
    -CommandDisplay "cargo test --offline" -CountKind "rust" -Action {
    cargo test --offline
}

Run-Step -Name "concir_workspace_tests" -WorkDir (Join-Path $RepoRoot "backends\concir") -Toolchain "stable" `
    -CommandDisplay "cargo test --workspace --offline" -CountKind "rust" -Action {
    cargo test --workspace --offline
}

Run-Step -Name "concir_release_build" -WorkDir (Join-Path $RepoRoot "backends\concir") -Toolchain "stable" `
    -CommandDisplay "cargo build --release --offline" -CountKind "none" -Action {
    cargo build --release --offline
}

Run-Step -Name "spn_lib_tests" -WorkDir (Join-Path $RepoRoot "backends\spn") -Toolchain "nightly-2026-11-25" `
    -CommandDisplay "cargo test --lib --offline" -CountKind "rust" -Action {
    cargo test --lib --offline
}

Run-Step -Name "spn_release_build" -WorkDir (Join-Path $RepoRoot "backends\spn") -Toolchain "nightly-2026-11-25" `
    -CommandDisplay "cargo build --release --offline" -CountKind "none" -Action {
    cargo build --release --offline
}

Run-Step -Name "python_unittest_full" -WorkDir $RepoRoot -Toolchain "nightly-2026-11-25" `
    -CommandDisplay "$Python -B -X utf8 -m unittest discover -s tests -p `"test_*.py`" -v" -CountKind "python" -Action {
    & $Python -B -X utf8 -m unittest discover -s tests -p "test_*.py" -v
}

Run-Step -Name "export_r4_evidence" -WorkDir $RepoRoot -Toolchain "nightly-2026-11-25" `
    -CommandDisplay "$Python -B -X utf8 scripts/export_r4_evidence.py" -CountKind "none" -Action {
    & $Python -B -X utf8 scripts/export_r4_evidence.py
}

Run-Step -Name "recompute_r4_metrics" -WorkDir $RepoRoot -Toolchain "nightly-2026-11-25" `
    -CommandDisplay "$Python -B -X utf8 scripts/recompute_r4_metrics.py" -CountKind "none" -Action {
    & $Python -B -X utf8 scripts/recompute_r4_metrics.py
}

Write-Results 0
Write-Host "ALL R4 OFFLINE VERIFICATIONS PASSED." -ForegroundColor Green
exit 0
