# ConcPlanVerify (v9)

End-to-end, formally verified concurrent Rust framework featuring a **Dual-Track FSM Workflow Engine** and **Agent-First MCP Server** backed by the unified Rust formal workspace **`backends/concverify/`** (`concverify` + `concverify-mir` + Z3/cvc5).

Zero third-party Python runtime dependencies (`pyproject.toml` `dependencies = []`, stdlib only).

## Dual-Track Architecture

1. **Track A — Code-First Verify & Iterative Repair (`concplan analyze` / `run_code_first_workflow`)**:
   - Directly compiles and analyzes existing or agent-authored Rust crates offline via `concverify analyze-crate` (`concverify-mir` + `protocol-engine` + `domain-smt`).
   - Proves both inductive critical-section preservation (`I(pre) ∧ Section => I(post)` across `Normal`, `EarlyReturnErr`, `DropExit`, `UnwindExit`) and `InitState` base cases (`I(init)` across `Mutex::new` / `RwLock::new`, enforced via `--require-init`).
   - Routes every failure through `DiagnosticRouter` (12 concrete failure classes with exact spans, Z3 counterexample models, and `.smt2` paths) under crash-resilient `RunLedger` + `AntiOscillationGuard` + `MonotonicBestCheckpoint` + `RequirementPreservationGuard`.
2. **Track B — Plan-First Constructive Refinement (`concplan plan` / `revise` / `build` / `resume`)**:
   - **Stage 0–2 (`run_plan_workflow`)**: Free-form NL -> `IntentContract` (goals `G1..Gn`, explicit assumptions `A1..Ak`, subtasks `T1..Tm`, protocol `properties` + optional `domain_invariants` validated by Rust SSoT) -> exhaustive `SCIR` / `UniPN` proof loop with deterministic zero-token lock-order repair -> visual `plan.md` persisted at `WAITING_APPROVAL` in `state.json` + `run_ledger.jsonl`.
   - **Stage 3–4 (`build_plan_workflow` / `resume_workflow`)**: After explicit approval (`--approve`), generates `#![forbid(unsafe_code)]` Anchor Safe Rust (`concverify codegen --mode anchor`), fills `TypeHole` (`T1`) and role anchors (`T2..Tm`) stepwise, and runs the fail-fast verification funnel (`cargo check` -> `AstHolePurity` O1 -> `O3DataGuard` -> unified `concverify verify-refinement` covering O1 + O2 stuttering refinement + O3 + `domain_invariants` SMT).

## Architecture Overview

```mermaid
flowchart LR
    subgraph PY["Python Dual-Track FSM & MCP (src/concplan/)"]
        ENG["core/engine.py (ConcVerifyEngine)"]
        WF["workflow/ (DiagnosticRouter, RunLedger, Guards, Track A & Track B)"]
        PLAN["planning/ + formalize/ + code_verify/"]
        UI["cli/ (analyze, resume, plan, build) + mcp/ (17 tools)"]
    end

    subgraph RS["Unified Rust Formal Workspace (backends/concverify/)"]
        SYNCIR["sync-ir (SyncIR, InitState, SCIR/CIR AST)"]
        PETRI["petri-core (Colored Petri Net, POR, CTL/LTL, Refinement)"]
        PROTO["protocol-engine (Contract SSoT, Model Check, Repair, Refinement)"]
        SMT["domain-smt (Inductive + InitState Z3/cvc5 Prover)"]
        CG["codegen (Anchor Safe Rust Generator)"]
        CLI["concverify (Stable Unified CLI)"]
        MIR["concverify-mir (Nightly rustc_driver MIR Extractor)"]
    end

    UI --> WF
    WF --> ENG
    WF --> PLAN
    ENG --> CLI
    CLI --> PROTO
    CLI --> SMT
    CLI --> CG
    CLI --> MIR
    PROTO --> PETRI
    PROTO --> SYNCIR
    MIR --> SYNCIR
```

## Quick Setup

### 1. Developer Bootstrap (`scripts/setup_dev.py`)

```bash
python scripts/setup_dev.py
python scripts/setup_dev.py --check-only
```

Or build manually:

```bash
python -m pip install -e .
cargo +stable build --release --manifest-path backends/concverify/Cargo.toml --bin concverify
cargo +nightly-2026-11-25 build --release --manifest-path backends/concverify/Cargo.toml -p mir-extractor --bin concverify-mir
```

### 2. Agent-First MCP & Skill Installation (`scripts/install_mcp.py`)

The **14 deterministic formal-verification, triage, and codegen MCP tools** require **zero extra LLM API keys** — your host coding agent (Claude Code, Cursor, Codex, Antigravity) drives planning and code edits guided by [`skills/concplan/SKILL.md`](skills/concplan/SKILL.md):

```bash
# Preview MCP config & verify live JSON-RPC 2.0 stdio handshake
python scripts/install_mcp.py

# Register & install Agent Skill
python scripts/install_mcp.py --client claude --scope user --apply --install-skill
python scripts/install_mcp.py --client cursor --scope user --apply --install-skill
python scripts/install_mcp.py --client codex --apply --install-skill
python scripts/install_mcp.py --client antigravity --apply --install-skill
```

## CLI Usage

```powershell
$env:PYTHONPATH = "src"

# Track A (Code-First): verify an existing Rust crate against protocol + domain_invariants
python -m concplan --out out/audit analyze path/to/crate --contract contract.json --require-init --solver auto

# Track B (Plan-First): NL -> Verified Plan -> Approve -> Anchor Safe Rust Build
python -m concplan list-examples
python -m concplan --out out/account_transfer plan --example account_transfer
python -m concplan revise --from out/account_transfer --feedback "Keep 2 transfer workers"
python -m concplan build --plan out/account_transfer --approve --require-init

# Resume any paused/interrupted Track A or Track B run from state.json
python -m concplan resume out/run_dir --approve

# Direct backend SSoT & verification commands
python -m concplan validate-contract contract.json
python -m concplan explain-contract contract.json
python -m concplan lower scir.json --output lowered.json --trace-map trace_map.json
python -m concplan check program.json
python -m concplan summarize program.json
python -m concplan explore program.json contract.json
python -m concplan repair program.json contract.json
python -m concplan verify-refinement --spec spec.json --impl mir.json --contract contract.json --require-init

# MCP server inspection & stdio entrypoint
python -m concplan mcp --list-tools
python -m concplan.mcp
```

## MCP Server Tools (`concplan-mcp`, 17 Tools)

- **Discovery & Diagnostics (3)**: `concplan_toolchain_status`, `concplan_list_examples`, `concplan_diagnose_report`
- **Contract SSoT (1)**: `concplan_validate_contract` (supports both `properties` and `domain_invariants`)
- **Track A Code-First (2)**: `concplan_analyze_crate`, `concplan_verify_domain`
- **Track B Plan-First (8)**: `concplan_lower_scir`, `concplan_check_model`, `concplan_summarize_modules`, `concplan_explore_model`, `concplan_repair_model`, `concplan_codegen_skeleton`, `concplan_fill_holes`, `concplan_verify_code`
- **Standalone LLM Wrappers (3, optional)**: `concplan_plan`, `concplan_revise_plan`, `concplan_build_plan`

Every verification tool includes structured `"diagnosis"` (`category`, `next_action`, `spans`, `counterexamples`) and `"next_action"`.

## Running Tests

```bash
# Offline Python suite (zero network, zero API key)
PYTHONPATH="src:." CONCPLAN_RUN_LIVE_LLM_TESTS=0 CARGO_NET_OFFLINE=true python -B -X utf8 -m unittest discover -s tests -p "test_*.py" -v

# Rust backend suites
cargo +stable test --manifest-path backends/concverify/Cargo.toml --offline
cargo +nightly-2026-11-25 test --manifest-path backends/concverify/Cargo.toml -p mir-extractor --offline
```

## Further Reading

- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — Dual-track FSM architecture, unified `ConcVerifyEngine`, and Rust workspace topology.
- [`docs/REFINEMENT_SPEC.md`](docs/REFINEMENT_SPEC.md) — Wire schemas, exit codes, and CLI/MCP reference.
- [`docs/MODEL_VERIFICATION_SEMANTICS.md`](docs/MODEL_VERIFICATION_SEMANTICS.md) — Sound bounded verification verdicts & conservative POR rules.
- [`backends/concverify/README.md`](backends/concverify/README.md) — Unified Rust backend commands, `InitState`, `--require-init`, and coverage limits.
