param(
    [switch]$SkipReleaseBuilds
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path

function Invoke-InDir {
    param(
        [string]$RelDir,
        [string]$Label,
        [scriptblock]$Action
    )
    $Target = Join-Path $RepoRoot $RelDir
    Write-Host "==> [$Label] ($Target)"
    Push-Location $Target
    try {
        & $Action
        if ($LASTEXITCODE -ne 0) {
            throw "[$Label] failed with exit code $LASTEXITCODE"
        }
    } finally {
        Pop-Location
    }
}

Invoke-InDir -RelDir "backends/unipn" -Label "UniPN cargo test" -Action {
    cargo test
}

Invoke-InDir -RelDir "backends/concir" -Label "ConcIR workspace build & test" -Action {
    if (-not $SkipReleaseBuilds) {
        cargo build --release --bin concir-backend
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }
    cargo test --workspace
}

Invoke-InDir -RelDir "backends/spn" -Label "SPN nightly build & test" -Action {
    if (-not $SkipReleaseBuilds) {
        cargo build --release
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }
    cargo test
}

Invoke-InDir -RelDir "." -Label "ConcPlanVerify Python suite" -Action {
    $env:PYTHONPATH = "src;."
    python -m unittest discover -s tests -t . -v
}

Write-Host "==> All cross-repository verification checks passed."
