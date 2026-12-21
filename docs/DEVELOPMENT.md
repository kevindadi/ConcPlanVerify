# Development & MCP Delivery Guide

This document covers setting up a local ConcPlanVerify development environment, building the unified formal Rust backend (`backends/concverify/`), running tests, configuring optional LLM providers for standalone CLI runs, and delivering ConcPlanVerify as an MCP server + Agent Skill to external coding agents.

## 1. Automated Developer Setup (`scripts/setup_dev.py`)

Run the cross-platform bootstrap script from the repository root (zero Git submodules required):

```bash
python3 scripts/setup_dev.py
```

This installs `concplan` in editable mode (zero third-party runtime dependencies), compiles `concverify` (required, `stable` Rust) and `concverify-mir` (optional MIR extractor, `nightly-2026-11-25`), checks for an SMT solver (`z3` or `cvc5`), and runs a toolchain + MCP health check.

Useful flags:
- `--check-only` — Verify existing binaries, SMT solver, and MCP registration without rebuilding.
- `--skip-mir` — Skip the optional nightly `concverify-mir` build if only model checking, repair, and codegen are needed.
- `--require-mir` — Fail setup if `concverify-mir` cannot be built.
- `--offline` — Pass `--offline` to Cargo builds.
- `--legacy-openai` — Install the optional `openai` SDK extra (only needed for legacy SDK providers; stdlib HTTP clients need no extra packages).

### Manual Build Reference

1. **Install Python package (Python 3.10+, zero runtime dependencies):**

   ```bash
   python3 -m pip install -e .
   ```

2. **Build `concverify` (required, `stable`):**

   ```bash
   cargo +stable build --release --manifest-path backends/concverify/Cargo.toml --bin concverify
   ```

3. **Build `concverify-mir` (optional MIR extractor for crate analysis & `O2` refinement):**

   ```bash
   rustup toolchain install nightly-2026-11-25 --component rustc-dev rust-src llvm-tools-preview
   cargo +nightly-2026-11-25 build --release --manifest-path backends/concverify/Cargo.toml -p mir-extractor --bin concverify-mir
   ```

4. **Optional SMT solver (`z3` or `cvc5`) for `verify-domain`:**

   Install `z3` (recommended) or `cvc5` on `PATH`, or point `CONCVERIFY_SMT_SOLVER` to the executable.

## 2. Delivering ConcPlanVerify as an MCP Server + Skill (`scripts/install_mcp.py`)

When integrated into an external coding agent (Claude Code, Cursor, Codex, Antigravity, etc.), **the host agent acts as the reasoning engine** while `concplan-mcp` serves as its deterministic formal verification and Safe Rust skeleton backend. The deterministic verification/codegen MCP tools require **no extra LLM API key**.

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
cargo +stable test --manifest-path backends/concverify/Cargo.toml
cargo +nightly-2026-11-25 test --manifest-path backends/concverify/Cargo.toml -p mir-extractor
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
