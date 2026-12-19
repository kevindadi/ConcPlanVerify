# Development & Experiment Reproduction Guide

This document covers local setup, building formal backends, running tests, configuring multi-protocol LLM providers, and reproducing experiments with [`scripts/run_experiment.py`](../scripts/run_experiment.py).

## 1. Environment & Build

1. **Initialize submodules** (skip `third_party/` if optional analyzers are not needed):

   ```bash
   git submodule sync -- backends/concir backends/spn backends/unipn
   git submodule update --init -- backends/concir backends/spn backends/unipn
   ```

2. **Install the Python package (Python 3.10+):**

   ```bash
   python3 -m pip install -e .
   ```

   The unified `responses`, `anthropic`, and `chat_completions` clients use Python's stdlib (`urllib.request`) and require no third-party SDK installs (`openai`, `anthropic`, or `httpx`).

3. **Build `concir-backend` (required for planning, lowering, model checking, and evaluation):**

   ```bash
   cargo build --release --manifest-path backends/concir/Cargo.toml --bin concir-backend
   ```

4. **Build `spn` (optional MIR extractor for `O2` refinement):**

   ```bash
   cargo build --release --manifest-path backends/spn/Cargo.toml
   ```

   `spn` requires the nightly toolchain specified in `backends/spn/rust-toolchain.toml` with the `rustc-dev` component installed.

### Low-Disk Linux Build Tip

On Linux hosts with tight disk space on `/`, direct Cargo's build directory to `/dev/shm` (if sufficient RAM tmpfs is available) and remove intermediate artifacts immediately after copying the release binary:

```bash
BUILD_TMP="/dev/shm/concplan-build-${USER:-dev}"
CARGO_TARGET_DIR="$BUILD_TMP/concir" cargo build --release --manifest-path backends/concir/Cargo.toml --bin concir-backend
mkdir -p backends/concir/target/release
cp "$BUILD_TMP/concir/release/concir-backend" backends/concir/target/release/concir-backend
rm -rf "$BUILD_TMP"
```

If an environment rewrites GitHub HTTPS URLs through an unreachable proxy, override it per-command without touching global git configuration:

```bash
GIT_CONFIG_COUNT=1 \
GIT_CONFIG_KEY_0="url.git@github.com:.insteadOf" \
GIT_CONFIG_VALUE_0="https://github.com/" \
CARGO_NET_GIT_FETCH_WITH_CLI=true \
git submodule update --init -- backends/concir backends/spn backends/unipn
```

## 2. Running Tests

```bash
PYTHONPATH="src:." CONCPLAN_RUN_LIVE_LLM_TESTS=0 python3 -B -X utf8 -m unittest discover -s tests -p "test_*.py" -v
```

To run the offline matrix demo directly:

```bash
PYTHONPATH="src:." python3 -m concplan.eval.offline_matrix_demo --out-dir results/offline_matrix_demo
```

Rust workspace tests:

```bash
cargo test --manifest-path backends/concir/Cargo.toml
```

## 3. Secret Hygiene & `.env`

- **Never commit or upload `.env`.** Keep it strictly local (on Linux, `chmod 600 .env`).
- Copy [`.env.example`](../.env.example) as a starting point. Code and configs reference **environment variable names only** (`base_url_env`, `api_key_env`, `model_id_env`), never literal URLs, API keys, or model IDs.
- `concplan.core.env.redact_secrets()` automatically scrubs values of environment variables matching `KEY`/`TOKEN`/`SECRET`/`AUTH` as well as `Authorization: Bearer ...`, `x-api-key: ...`, and `sk-...` patterns across `LlmError`, `llm_trace/`, `run.log`, and `events.jsonl`.

## 4. Multi-Protocol LLM Configuration

| `provider` value (aliases) | Endpoint | Default auth header | Notes |
| --- | --- | --- | --- |
| `responses` (`response`, `openai-responses`) | `POST <base>/responses` | `Authorization: Bearer <key>` | Sends `instructions` + `input`; set `CONCPLAN_RESPONSES_INLINE_SYSTEM=1` if a gateway rejects top-level `instructions`. |
| `anthropic` (`anthropic-messages`, `messages`, `claude`) | `POST <base>/messages` | `x-api-key: <key>` (or `auth_mode`: `bearer` / `both`) | Sends `anthropic-version` (default `2023-06-01`); omits `temperature` when `thinking_enabled` is true. |
| `chat_completions` (`chat-completions`, `openai`) | `POST <base>/chat/completions` | `Authorization: Bearer <key>` | OpenAI-compatible Chat Completions fallback. |

Base URLs with or without a trailing `/` or `/v1` are normalized automatically to prevent duplicate `/v1/v1` segments.

## 5. Reproducing Experiments (`scripts/run_experiment.py`)

`scripts/run_experiment.py` is the single public experiment reproduction entry point. It can be driven from CLI flags (referencing env var names from `--env-file`) or from an untracked local JSON config passed via `--config`.

### Common Flags

```bash
# 1) Dry-run: check env var presence (names only), disk, binaries, and write matrix manifest
PYTHONPATH="src:." python3 -B -X utf8 scripts/run_experiment.py \
  --env-file .env \
  --base-url-env CONCPLAN_BASE_URL \
  --api-key-env CONCPLAN_API_KEY \
  --model-spec m_resp:MODEL_RESPONSES_PRIMARY:responses:bearer \
  --model-spec m_ant:MODEL_ANTHROPIC_PRIMARY:anthropic:x-api-key \
  --task-suite r4_fixtures \
  --out-dir results/dry1 \
  --run-id dry1 \
  --dry-run

# 2) Connectivity preflight (sends one max_tokens=16 ping per model)
PYTHONPATH="src:." python3 -B -X utf8 scripts/run_experiment.py \
  --env-file .env \
  --base-url-env CONCPLAN_BASE_URL \
  --api-key-env CONCPLAN_API_KEY \
  --model-spec m_resp:MODEL_RESPONSES_PRIMARY:responses:bearer \
  --model-spec m_ant:MODEL_ANTHROPIC_PRIMARY:anthropic:x-api-key \
  --out-dir results/pf1 \
  --run-id pf1 \
  --preflight-only

# 3) Run an experiment matrix (add --resume or --resume --retry-failed to continue)
PYTHONPATH="src:." python3 -B -X utf8 scripts/run_experiment.py \
  --env-file .env \
  --base-url-env CONCPLAN_BASE_URL \
  --api-key-env CONCPLAN_API_KEY \
  --model-spec m_resp:MODEL_RESPONSES_PRIMARY:responses:bearer \
  --model-spec m_ant:MODEL_ANTHROPIC_PRIMARY:anthropic:x-api-key \
  --arms A0_direct_gen,A5_v8_full,A6_v8_no_explore,A7_v8_no_req_preservation,A8_v8_no_localization \
  --task-suite r4_fixtures \
  --reps 1 \
  --out-dir results/exp1 \
  --run-id exp1
```

For long unattended runs on a remote server, launch inside `tmux` or `screen` so disconnects do not terminate the process.

### Resilience & Auditability Guarantees

- **HTTP timeouts & retry classification:** Enforces both per-request timeout (`--request-timeout`) and cumulative retry budget (`--total-timeout`). Fails fast on `401`/`403`/`400`/`404`/`422`; retries `408`, `429` (honoring `Retry-After`), `5xx`, network, and timeout errors with exponential backoff and jitter.
- **Process isolation:** Each `(task, model, arm, rep)` cell executes in an isolated subprocess bounded by `--cell-timeout`. On timeout, the entire process group is terminated so no orphaned backend processes remain.
- **Circuit breaker & graceful interruption:** Stops cleanly when consecutive infrastructure failures hit `max_consecutive_failures`. Receiving `SIGINT`/`SIGTERM` saves completed results and marks the run `interrupted_resumable`.
- **Atomic checkpoints & resume:** Each cell writes `record.json.tmp` and atomically replaces `record.json`. `--resume` skips completed cells; `--retry-failed` reruns only retryable failures (`cell_timeout`, `timeout`, `rate_limit`, `server_error`, `network_error`, `interrupted`).
- **Artifacts emitted per run directory:** `run.log`, `events.jsonl`, `preflight.json`, `matrix_manifest.json`, `effective_config.json`, `results.jsonl`, `fairness_check.json`, `summary.json`, `cells/<cell_id>/record.json`, and `cells/<cell_id>/llm_trace/trace_summary.json`.

Final experiment reports and summary tables should be recorded in `README.md` once runs complete; raw local outputs belong under `results/` (gitignored).
