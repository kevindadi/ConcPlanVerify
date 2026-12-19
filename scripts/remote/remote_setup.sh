#!/usr/bin/env bash
set -euo pipefail

# Remote bootstrap script for ConcPlanVerify experiments on Linux (disk-safe).
# Uses /dev/shm for Cargo build artifacts so a tight root partition is not filled.

REPO_URL="${CONCPLAN_REPO_URL:-git@github.com:kevindadi/ConcPlanVerify.git}"
REMOTE_DIR="${CONCPLAN_REMOTE_DIR:-$HOME/ConcPlanVerify}"
BRANCH="${CONCPLAN_BRANCH:-main}"
GITHUB_SSH_REWRITE="${CONCPLAN_GITHUB_SSH_REWRITE:-1}"
BUILD_SPN=0
SKIP_TESTS=0

if [ "$GITHUB_SSH_REWRITE" -eq 1 ]; then
  # Rewrite GitHub HTTPS URLs to SSH for this script only (avoids stale HTTP proxies
  # in global gitconfig without modifying ~/.gitconfig*).
  export GIT_CONFIG_COUNT=1
  export GIT_CONFIG_KEY_0="url.git@github.com:.insteadOf"
  export GIT_CONFIG_VALUE_0="https://github.com/"
  export CARGO_NET_GIT_FETCH_WITH_CLI=true
fi

for arg in "$@"; do
  case "$arg" in
    --build-spn) BUILD_SPN=1 ;;
    --skip-tests) SKIP_TESTS=1 ;;
    *) echo "Unknown flag: $arg" >&2; exit 2 ;;
  esac
done

echo "==> [1/5] Checking host resources"
uname -a
python3 --version
FREE_KB=$(df -Pk "$HOME" | awk 'NR==2 {print $4}')
FREE_GB=$(awk -v k="$FREE_KB" 'BEGIN {printf "%.2f", k/1024/1024}')
echo "Home disk free: ${FREE_GB} GB"
if awk -v g="$FREE_GB" 'BEGIN {exit !(g < 3.0)}'; then
  echo "WARNING: root filesystem has < 3.0 GB free (${FREE_GB} GB). Building in /dev/shm and skipping toolchain installs."
fi
SHM_KB=$(df -Pk /dev/shm | awk 'NR==2 {print $4}')
SHM_GB=$(awk -v k="$SHM_KB" 'BEGIN {printf "%.2f", k/1024/1024}')
echo "/dev/shm free: ${SHM_GB} GB"

echo "==> [2/5] Cloning/updating repository ($REMOTE_DIR @ $BRANCH)"
if [ ! -d "$REMOTE_DIR/.git" ]; then
  git clone --branch "$BRANCH" "$REPO_URL" "$REMOTE_DIR"
else
  git -C "$REMOTE_DIR" fetch --prune origin
  git -C "$REMOTE_DIR" checkout "$BRANCH"
  git -C "$REMOTE_DIR" pull --ff-only origin "$BRANCH"
fi

echo "==> [3/5] Initializing owned submodules (skipping third_party miri/lockbud)"
git -C "$REMOTE_DIR" submodule sync -- backends/concir backends/spn backends/unipn
git -C "$REMOTE_DIR" submodule update --init -- backends/concir backends/spn backends/unipn

echo "==> [4/5] Building concir-backend release binary in /dev/shm"
BUILD_TMP="/dev/shm/concplan-build-${USER:-kevin}"
cleanup() {
  rm -rf "$BUILD_TMP"
}
trap cleanup EXIT
mkdir -p "$BUILD_TMP"

(
  cd "$REMOTE_DIR/backends/concir"
  RUSTUP_TOOLCHAIN=stable CARGO_TARGET_DIR="$BUILD_TMP/concir" cargo build --release --bin concir-backend
)
mkdir -p "$REMOTE_DIR/backends/concir/target/release"
cp "$BUILD_TMP/concir/release/concir-backend" "$REMOTE_DIR/backends/concir/target/release/concir-backend"
chmod +x "$REMOTE_DIR/backends/concir/target/release/concir-backend"
rm -rf "$BUILD_TMP/concir"
sha256sum "$REMOTE_DIR/backends/concir/target/release/concir-backend"

if [ "$BUILD_SPN" -eq 1 ]; then
  SPN_TC=$(grep -E '^channel\s*=' "$REMOTE_DIR/backends/spn/rust-toolchain.toml" | head -n1 | sed -E 's/.*"([^"]+)".*/\1/' || true)
  echo "Requested --build-spn (configured toolchain: ${SPN_TC:-unknown})"
  if [ -n "$SPN_TC" ] && rustup component list --toolchain "$SPN_TC" --installed 2>/dev/null | grep -q rustc-dev; then
    (
      cd "$REMOTE_DIR/backends/spn"
      RUSTUP_TOOLCHAIN="$SPN_TC" CARGO_TARGET_DIR="$BUILD_TMP/spn" cargo build --release --bin spn
    )
    mkdir -p "$REMOTE_DIR/backends/spn/target/release"
    cp "$BUILD_TMP/spn/release/spn" "$REMOTE_DIR/backends/spn/target/release/spn"
    chmod +x "$REMOTE_DIR/backends/spn/target/release/spn"
    rm -rf "$BUILD_TMP/spn"
    sha256sum "$REMOTE_DIR/backends/spn/target/release/spn"
  else
    echo "WARNING: skipping spn build because toolchain '${SPN_TC:-unknown}' with rustc-dev is not installed locally (avoids filling /)."
  fi
else
  echo "Skipping spn build (pass --build-spn when matching nightly+rustc-dev is installed)."
fi

echo "==> [5/5] Running offline smoke tests"
if [ "$SKIP_TESTS" -eq 0 ]; then
  (
    cd "$REMOTE_DIR"
    export PYTHONUTF8=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="src:." CONCPLAN_RUN_LIVE_LLM_TESTS=0
    python3 -B -X utf8 -m unittest tests/test_llm_protocols_and_remote_runner.py tests/test_r4_frozen_eval_and_pairing.py -v
  )
fi

echo "Remote setup complete: $REMOTE_DIR"
echo "Reminder: create $REMOTE_DIR/.env directly on the server (chmod 600). Do NOT commit or scp .env."
