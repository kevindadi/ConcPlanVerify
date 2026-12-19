# Local Windows PowerShell controller for ConcPlanVerify remote experiments.
# NEVER uploads, prints, or fetches .env files.

param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("setup", "sync", "preflight", "dry-run", "start", "status", "logs", "stop", "fetch")]
    [string]$Action,

    [string]$RemoteHost = "kevin@192.168.188.2",
    [string]$RemoteDir = "~/ConcPlanVerify",
    [string]$ConfigPath = "experiments/remote_experiment.example.json",
    [string]$EnvFile = "",
    [string]$RunId = "",
    [string]$ExtraArgs = "",
    [string]$LocalResultsDir = "results/remote",
    [int]$LogLines = 80,
    [switch]$BuildSpn
)

$ErrorActionPreference = "Stop"
$SshBase = @("-o", "BatchMode=yes", "-o", "ConnectTimeout=15")

function Invoke-RemoteBash {
    param([string]$Script)
    $lf = $Script -replace "`r`n", "`n"
    $lf | & ssh @SshBase $RemoteHost "tr -d '\r' | bash -s"
    if ($LASTEXITCODE -ne 0) {
        throw "Remote command failed with exit code $LASTEXITCODE"
    }
}

$SessionName = if ($RunId) { "concplan-$RunId" } else { "concplan-exp" }
# Expand leading ~/ to bash $HOME so double-quoted arguments resolve cleanly on Linux.
$RemoteDirBash = if ($RemoteDir -like "~/*") {
    '$HOME/' + $RemoteDir.Substring(2)
} elseif ($RemoteDir -eq "~") {
    '$HOME'
} else {
    $RemoteDir
}
$EnvFileBash = if ($EnvFile) {
    if ($EnvFile -like "~/*") { '$HOME/' + $EnvFile.Substring(2) } else { $EnvFile }
} else {
    "$RemoteDirBash/.env"
}

switch ($Action) {
    "setup" {
        $localScript = Join-Path $PSScriptRoot "remote_setup.sh"
        $content = (Get-Content -Raw -Encoding UTF8 $localScript) -replace "`r`n", "`n"
        $spnFlag = if ($BuildSpn) { "--build-spn" } else { "" }
        $content | & ssh @SshBase $RemoteHost "tr -d '\r' | bash -s -- $spnFlag"
        if ($LASTEXITCODE -ne 0) { throw "Remote setup failed (exit=$LASTEXITCODE)" }
    }
    "sync" {
        Invoke-RemoteBash @"
set -euo pipefail
if [ "`${CONCPLAN_GITHUB_SSH_REWRITE:-1}" -eq 1 ]; then
  export GIT_CONFIG_COUNT=1
  export GIT_CONFIG_KEY_0="url.git@github.com:.insteadOf"
  export GIT_CONFIG_VALUE_0="https://github.com/"
  export CARGO_NET_GIT_FETCH_WITH_CLI=true
fi
cd "$RemoteDirBash"
git fetch --prune origin
git pull --ff-only origin main
git submodule sync -- backends/concir backends/spn backends/unipn
git submodule update --init -- backends/concir backends/spn backends/unipn
git log -n 1 --oneline
"@
    }
    "preflight" {
        $rid = if ($RunId) { $RunId } else { "preflight-" + (Get-Date -Format "yyyyMMddTHHmmss") }
        Invoke-RemoteBash @"
set -euo pipefail
cd "$RemoteDirBash"
export PYTHONUTF8=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="src:."
python3 -B -X utf8 scripts/run_remote_experiment.py --config "$ConfigPath" --env-file "$EnvFileBash" --run-id "$rid" --out-dir "$RemoteDirBash/results/remote/$rid" --preflight-only $ExtraArgs
"@
    }
    "dry-run" {
        $rid = if ($RunId) { $RunId } else { "dryrun-" + (Get-Date -Format "yyyyMMddTHHmmss") }
        Invoke-RemoteBash @"
set -euo pipefail
cd "$RemoteDirBash"
export PYTHONUTF8=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="src:."
python3 -B -X utf8 scripts/run_remote_experiment.py --config "$ConfigPath" --env-file "$EnvFileBash" --run-id "$rid" --out-dir "$RemoteDirBash/results/remote/$rid" --dry-run $ExtraArgs
"@
    }
    "start" {
        if (-not $RunId) { $RunId = "run-" + (Get-Date -Format "yyyyMMddTHHmmss") }
        $SessionName = "concplan-$RunId"
        Invoke-RemoteBash @"
set -euo pipefail
REMOTE_DIR="$RemoteDirBash"
ENV_FILE="$EnvFileBash"
OUT_DIR="`$REMOTE_DIR/results/remote/$RunId"
cd "`$REMOTE_DIR"
mkdir -p "`$OUT_DIR"
if tmux has-session -t "$SessionName" 2>/dev/null; then
  echo "Session $SessionName already running"
  exit 1
fi
RUN_SCRIPT="`$OUT_DIR/launch.sh"
cat > "`$RUN_SCRIPT" <<EOF
#!/usr/bin/env bash
set -euo pipefail
cd "`$REMOTE_DIR"
export PYTHONUTF8=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="src:."
python3 -B -X utf8 scripts/run_remote_experiment.py \
  --config "$ConfigPath" \
  --env-file "`$ENV_FILE" \
  --run-id "$RunId" \
  --out-dir "`$OUT_DIR" $ExtraArgs 2>&1 | tee -a "`$OUT_DIR/tmux_stdout.log"
EOF
chmod +x "`$RUN_SCRIPT"
tmux new-session -d -s "$SessionName" "bash '`$RUN_SCRIPT'"
echo "Started tmux session: $SessionName"
echo "Output dir: `$OUT_DIR"
"@
    }
    "status" {
        Invoke-RemoteBash @"
set -euo pipefail
echo "=== tmux sessions ==="
tmux ls 2>/dev/null | grep '^concplan-' || echo "(no active concplan tmux sessions)"
echo "=== latest run summaries ==="
for f in `$(ls -t "$RemoteDirBash"/results/remote/*/summary.json 2>/dev/null | head -n 5); do
  echo "--- `$f ---"
  cat "`$f"
done
echo "=== disk ==="
df -h "`$HOME"
"@
    }
    "logs" {
        if (-not $RunId) {
            Invoke-RemoteBash @"
set -euo pipefail
LATEST=`$(ls -dt "$RemoteDirBash"/results/remote/*/ 2>/dev/null | head -n 1 || true)
if [ -z "`$LATEST" ]; then echo "No remote runs found"; exit 0; fi
echo "=== `${LATEST}run.log (last $LogLines lines) ==="
tail -n $LogLines "`${LATEST}run.log" 2>/dev/null || true
"@
        } else {
            Invoke-RemoteBash @"
set -euo pipefail
echo "=== $RemoteDirBash/results/remote/$RunId/run.log (last $LogLines lines) ==="
tail -n $LogLines "$RemoteDirBash/results/remote/$RunId/run.log" 2>/dev/null || true
"@
        }
    }
    "stop" {
        if (-not $RunId) { throw "Specify -RunId to stop a running tmux session gracefully." }
        Invoke-RemoteBash @"
set -euo pipefail
if tmux has-session -t "$SessionName" 2>/dev/null; then
  tmux send-keys -t "$SessionName" C-c
  echo "Sent SIGINT to $SessionName; runner will flush checkpoint and exit as interrupted_resumable."
else
  echo "Session $SessionName is not running."
fi
"@
    }
    "fetch" {
        if (-not $RunId) { throw "Specify -RunId to fetch results." }
        $dest = Join-Path $LocalResultsDir $RunId
        New-Item -ItemType Directory -Force -Path $dest | Out-Null
        $tarScript = @"
set -euo pipefail
cd "$RemoteDirBash/results/remote"
FILES=()
for p in "$RunId/summary.json" "$RunId/run.log" "$RunId/events.jsonl" "$RunId/preflight.json" "$RunId/matrix_manifest.json" "$RunId/fairness_check.json" "$RunId/results.jsonl" "$RunId/effective_config.json" "$RunId"/cells/*/record.json "$RunId"/cells/*/llm_trace/trace_summary.json; do
  if [ -f "`$p" ]; then FILES+=("`$p"); fi
done
if [ `${#FILES[@]} -eq 0 ]; then
  echo "No result artifacts found for $RunId" >&2
  exit 1
fi
tar -czf - --exclude='*.env' --exclude='target*' "`${FILES[@]}"
"@
        $lf = $tarScript -replace "`r`n", "`n"
        $tmpTar = Join-Path $env:TEMP "concplan-$RunId.tar.gz"
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = "ssh"
        $psi.Arguments = "-o BatchMode=yes -o ConnectTimeout=15 $RemoteHost `"bash -s`""
        $psi.RedirectStandardInput = $true
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $psi.UseShellExecute = $false
        $proc = [System.Diagnostics.Process]::Start($psi)
        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        $writer = New-Object System.IO.StreamWriter($proc.StandardInput.BaseStream, $utf8NoBom)
        $writer.Write($lf)
        $writer.Flush()
        $writer.Close()
        $fs = [System.IO.File]::Create($tmpTar)
        try {
            $proc.StandardOutput.BaseStream.CopyTo($fs)
        } finally {
            $fs.Close()
        }
        $stderr = $proc.StandardError.ReadToEnd()
        $proc.WaitForExit()
        if ($proc.ExitCode -ne 0) {
            Remove-Item -Force $tmpTar -ErrorAction SilentlyContinue
            throw "Failed to fetch results archive (exit=$($proc.ExitCode)): $stderr"
        }
        & tar -xzf $tmpTar -C $LocalResultsDir
        $tarExit = $LASTEXITCODE
        Remove-Item -Force $tmpTar -ErrorAction SilentlyContinue
        if ($tarExit -ne 0) { throw "Failed to extract fetched archive (exit=$tarExit)" }
        Write-Host "Fetched artifacts into: $dest"
    }
}
