# Development & MCP Delivery Guide

This document covers setting up a local ConcPlanVerify development environment, building formal Rust backends, running tests, configuring optional LLM providers for standalone CLI runs, and delivering ConcPlanVerify as an MCP server + Agent Skill to external coding agents.

## 1. Automated Developer Setup (`scripts/setup_dev.py`)

Run the cross-platform bootstrap script from the repository root:

```bash
python3 scripts/setup_dev.py
```

This initializes the 3 core submodules (`backends/unipn`, `backends/concir`, `backends/spn`), installs `concplan` in editable mode (zero third-party runtime dependencies), compiles `concir-backend` (required) and `spn` (optional `O2` MIR extractor), and runs a toolchain + MCP health check.

Useful flags:
- `--check-only` — Verify existing binaries and MCP registration without rebuilding.
- `--skip-spn` — Skip the optional nightly `spn` build if only model checking + `O1`/`O3` checks are needed.
- `--legacy-openai` — Install the optional `openai` SDK extra (only needed for legacy `deepseek`/`qwen` SDK providers; stdlib HTTP clients need no extra packages).
- `--with-third-party` — Also initialize optional `backends/third_party/` submodules (`lockbud`, `miri`).

### Manual Build Reference

1. **Initialize core submodules:**

   ```bash
   git submodule sync -- backends/concir backends/spn backends/unipn
   git submodule update --init -- backends/concir backends/spn backends/unipn
   ```

2. **Install Python package (Python 3.10+, zero runtime dependencies):**

   ```bash
   python3 -m pip install -e .
   ```

3. **Build `concir-backend` (required):**

   ```bash
   RUSTUP_TOOLCHAIN=stable cargo build --release --manifest-path backends/concir/Cargo.toml --bin concir-backend
   ```

4. **Build `spn` (optional MIR extractor for `O2` refinement):**

   ```bash
   cargo build --release --manifest-path backends/spn/Cargo.toml
   ```

   `spn` requires the nightly toolchain specified in `backends/spn/rust-toolchain.toml` with the `rustc-dev`, `rust-src`, and `llvm-tools-preview` components installed.

### Low-Disk Linux Build Tip

On Linux hosts with tight disk space on `/`, point `CARGO_TARGET_DIR` to `/dev/shm` and copy only the release binary back:

```bash
BUILD_TMP="/dev/shm/concplan-build-${USER:-dev}"
CARGO_TARGET_DIR="$BUILD_TMP/concir" RUSTUP_TOOLCHAIN=stable cargo build --release --manifest-path backends/concir/Cargo.toml --bin concir-backend
mkdir -p backends/concir/target/release
cp "$BUILD_TMP/concir/release/concir-backend" backends/concir/target/release/concir-backend
rm -rf "$BUILD_TMP"
```

## 2. Delivering ConcPlanVerify as an MCP Server + Skill (`scripts/install_mcp.py`)

When integrated into an external coding agent (Claude Code, Cursor, Codex, Antigravity, etc.), **the host agent acts as the reasoning engine** while `concplan-mcp` serves as its deterministic formal verification and Safe Rust skeleton backend. The 16 atomic verification/codegen MCP tools require **no extra LLM API key**.

Use [`scripts/install_mcp.py`](../scripts/install_mcp.py) to verify the live JSON-RPC 2.0 stdio handshake, register the MCP server, and optionally install the companion workflow skill ([`skills/concplan/SKILL.md`](../skills/concplan/SKILL.md)):

```bash
# Preview portable JSON config and verify stdio handshake
python3 scripts/install_mcp.py

# Register into Claude Code / Cursor / Codex / Antigravity + install Skill
python3 scripts/install_mcp.py --client claude --scope user --apply --install-skill
python3 scripts/install_mcp.py --client cursor --scope user --apply --install-skill
python3 scripts/install_mcp.py --client codex --apply --install-skill
python3 scripts/install_mcp.py --client antigravity --apply --install-skill

# Or write into any custom MCP JSON/TOML config path
python3 scripts/install_mcp.py --config-path /path/to/mcp.json --apply --install-skill
```

## 3. Running Tests

Python test suite (offline, zero-network):

```bash
PYTHONPATH="src:." CONCPLAN_RUN_LIVE_LLM_TESTS=0 python3 -B -X utf8 -m unittest discover -s tests -p "test_*.py" -v
```

Rust backend tests:

```bash
RUSTUP_TOOLCHAIN=stable cargo test --workspace --manifest-path backends/concir/Cargo.toml
cargo test --manifest-path backends/unipn/Cargo.toml
cargo test --lib --manifest-path backends/spn/Cargo.toml
```

## 4. Optional `.env` & Multi-Protocol LLM Configuration (Standalone CLI)

Only needed if running standalone `concplan plan` / `revise` / `build` / `e2e` commands directly instead of driving `concplan-mcp` from a host coding agent.

- **Never commit `.env`.** Copy [`.env.example`](../.env.example) as a starting point (`chmod 600 .env` on Linux).
- `concplan.core.env.redact_secrets()` automatically scrubs secret env values (`KEY`/`TOKEN`/`SECRET`/`AUTH`) and `Authorization: Bearer ...` / `x-api-key: ...` / `sk-...` patterns from errors and `llm_trace/`.

| `provider` value (aliases) | Endpoint | Default auth header | Notes |
| --- | --- | --- | --- |
| `responses` (`response`, `openai-responses`) | `POST <base>/responses` | `Authorization: Bearer <key>` | Stdlib HTTP; set `CONCPLAN_RESPONSES_INLINE_SYSTEM=1` if a gateway rejects top-level `instructions`. |
| `anthropic` (`anthropic-messages`, `messages`, `claude`) | `POST <base>/messages` | `x-api-key: <key>` (or `auth_mode`: `bearer` / `both`) | Stdlib HTTP; sends `anthropic-version` (default `2023-06-01`); omits `temperature` when `thinking_enabled` is true. |
| `chat_completions` (`chat-completions`, `openai`) | `POST <base>/chat/completions` | `Authorization: Bearer <key>` | Stdlib HTTP OpenAI-compatible Chat Completions endpoint. |

Base URLs with or without a trailing `/` or `/v1` are normalized automatically to prevent duplicate `/v1/v1` segments.

## Unified verification

The 19 MCP tools include `concplan_analyze_crate` and `concplan_verify_domain` from `backends/concverify/`. Run python scripts/setup_dev.py to build both binaries. Use --skip-concverify to omit both. The MIR wrapper requires nightly-2026-11-25 with rustc-dev, rust-src and llvm-tools-preview. Install Z3 or cvc5 for domain proofs.
