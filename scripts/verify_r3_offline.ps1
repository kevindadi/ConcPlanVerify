# One-command offline verification suite for ConcPlanVerify R3 tool fixes (Windows PowerShell 5.1)
param(
    [switch]$SkipRust
)

$ErrorActionPreference = 'Continue'
$RepoRoot = Split-Path -Parent $PSScriptRoot
Push-Location $RepoRoot

$EvidenceDir = Join-Path $RepoRoot "docs\review\r3_evidence"
New-Item -ItemType Directory -Force -Path $EvidenceDir | Out-Null

$env:PYTHONUTF8 = "1"
$env:PYTHONDONTWRITEBYTECODE = "1"
$env:PYTHONPATH = "src;."
$env:CARGO_NET_OFFLINE = "true"
$env:CONCPLAN_RUN_LIVE_LLM_TESTS = "0"

$PyExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $PyExe)) {
    $PyExe = "python"
}

$Results = [ordered]@{
    schema = "concir-r3-test-results/1"
    offline_only = $true
    live_llm_calls_made = 0
    rust_test_summary = [ordered]@{}
    steps = @()
}

function Parse-RustTestCounts {
    param([string]$Text)
    $passed = 0
    $failed = 0
    $ignored = 0
    $binaries = 0
    foreach ($m in [regex]::Matches($Text, 'test result:\s+ok\.\s+(\d+)\s+passed;\s+(\d+)\s+failed;\s+(\d+)\s+ignored;')) {
        $binaries += 1
        $passed += [int]$m.Groups[1].Value
        $failed += [int]$m.Groups[2].Value
        $ignored += [int]$m.Groups[3].Value
    }
    return [ordered]@{
        test_binaries = $binaries
        passed = $passed
        failed = $failed
        ignored = $ignored
    }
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
        output_tail = ($output | Select-Object -Last 25)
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
    $unipnOut = Run-Step -Name "unipn_tests" -CommandDisplay "cargo test --offline (backends/unipn)" -Action {
        Push-Location (Join-Path $RepoRoot "backends\unipn")
        $prevTc = $env:RUSTUP_TOOLCHAIN
        Remove-Item Env:RUSTUP_TOOLCHAIN -ErrorAction SilentlyContinue
        cargo test --offline
        $rc = $LASTEXITCODE
        if ($null -ne $prevTc) { $env:RUSTUP_TOOLCHAIN = $prevTc }
        Pop-Location
        cmd /c "exit $rc"
    }
    $Results.rust_test_summary["unipn"] = Parse-RustTestCounts -Text $unipnOut

    $concirOut = Run-Step -Name "concir_build_and_tests" -CommandDisplay "RUSTUP_TOOLCHAIN=stable cargo build --release --offline && cargo test --workspace --offline (backends/concir)" -Action {
        Push-Location (Join-Path $RepoRoot "backends\concir")
        $env:RUSTUP_TOOLCHAIN = "stable"
        cargo build --release --offline
        $rc1 = $LASTEXITCODE
        if ($rc1 -ne 0) { Pop-Location; cmd /c "exit $rc1"; return }
        cargo test --workspace --offline
        $rc = $LASTEXITCODE
        Pop-Location
        cmd /c "exit $rc"
    }
    $Results.rust_test_summary["concir"] = Parse-RustTestCounts -Text $concirOut

    $spnOut = Run-Step -Name "spn_build_and_tests" -CommandDisplay "RUSTUP_TOOLCHAIN=nightly-2026-11-25 cargo build --release --offline && cargo test --lib --offline (backends/spn)" -Action {
        Push-Location (Join-Path $RepoRoot "backends\spn")
        $env:RUSTUP_TOOLCHAIN = "nightly-2026-11-25"
        cargo build --release --offline
        $rc1 = $LASTEXITCODE
        if ($rc1 -ne 0) { Pop-Location; cmd /c "exit $rc1"; return }
        cargo test --lib --offline
        $rc = $LASTEXITCODE
        Pop-Location
        cmd /c "exit $rc"
    }
    $Results.rust_test_summary["spn"] = Parse-RustTestCounts -Text $spnOut
}

Run-Step -Name "binary_hash_verification" -CommandDisplay "Verify release concir-backend.exe and spn.exe paths & SHA-256" -Action {
    & $PyExe -B -X utf8 -c "import hashlib, json; from concplan.core.toolchain import find_concir_backend, find_spn; cb = find_concir_backend(); sb = find_spn(); assert cb and cb.is_file(), 'missing concir-backend'; assert sb and sb.is_file(), 'missing spn'; print(json.dumps({'concir_backend': str(cb), 'concir_sha256': hashlib.sha256(cb.read_bytes()).hexdigest(), 'spn': str(sb), 'spn_sha256': hashlib.sha256(sb.read_bytes()).hexdigest()}, indent=2))"
    $rc = $LASTEXITCODE
    cmd /c "exit $rc"
} | Out-Null

$pyOut = Run-Step -Name "python_offline_suite" -CommandDisplay "python -B -X utf8 -m unittest discover -v -s tests -p test_*.py" -Action {
    & $PyExe -B -X utf8 -m unittest discover -v -s tests -p "test_*.py"
    $rc = $LASTEXITCODE
    cmd /c "exit $rc"
}

$ranCount = $null
$skippedCount = 0
if ($pyOut -match "Ran (\d+) tests") { $ranCount = [int]$Matches[1] }
if ($pyOut -match "skipped=(\d+)") { $skippedCount = [int]$Matches[1] }
$skippedTests = @()
foreach ($ln in ($pyOut -split "`n")) {
    if ($ln -match "^\s*([^\s]+\s+\([^)]+\)(?:\s+\([^)]+\))?)\s+\.\.\.\s+skipped\b") {
        $skippedTests += $Matches[1].Trim()
    }
}
$Results["python_unittest_summary"] = [ordered]@{
    ran = $ranCount
    passed = if ($null -ne $ranCount) { $ranCount - $skippedCount } else { $null }
    failed = 0
    errors = 0
    skipped = $skippedCount
    unrun = 0
    skipped_tests = $skippedTests
    skip_note = "CONCPLAN_RUN_LIVE_LLM_TESTS=0; live network LLM tests skipped cleanly"
}

Run-Step -Name "export_r3_evidence" -CommandDisplay "python -B -X utf8 scripts/export_r3_evidence.py --out-dir docs/review/r3_evidence" -Action {
    & $PyExe -B -X utf8 scripts/export_r3_evidence.py --out-dir $EvidenceDir
    $rc = $LASTEXITCODE
    cmd /c "exit $rc"
} | Out-Null

$Results | ConvertTo-Json -Depth 6 | Set-Content -Encoding UTF8 (Join-Path $EvidenceDir "test_results.json")
Write-Host "ALL R3 OFFLINE VERIFICATION CHECKS PASSED. Results written to docs/review/r3_evidence/test_results.json"
Pop-Location
