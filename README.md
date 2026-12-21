# ConcPlanVerify (v8)

End-to-end, traceable verification framework for LLM-driven design and implementation of concurrent Rust programs — from **free-form natural language** through an **Event-B-inspired Verified Plan Mode** (`plan.md` with subtask decomposition `T1..Tm` and intra/inter-task formal proofs) to **per-subtask stepwise Rust code refinement** (`#![forbid(unsafe_code)]`, intra-task gates + MIR-refined Safe Rust).

ConcPlanVerify centers on a **two-phase human-in-the-loop workflow** inspired by Event-B refinement:

1. **Verified Plan Mode (`concplan plan` / `concplan revise` — `concplan.planning`):**
   - Accepts **free-form natural language only** across **6** built-in benchmarks (`examples/`: `account_transfer`, `batch_barrier`, `config_cache`, `connection_pool`, `task_handoff`, `visit_counter`). All legacy `R1..Rn` and pre-baked contract/SCIR interfaces have been retired.
   - **Step 1 (`plan_intent_contract.md`):** Because ~95% of user prompts omit queue bounds, lock flavors, worker counts, and contention rules, the LLM emits an `IntentContract`: `G1..Gn` verifiable goals + sequential scope, **explicit engineering assumptions `A1..Ak`**, **ordered subtasks `T1..Tm` (`SubtaskSpec`: `domain_types` + `concurrent_role`/`coordinator`)** declaring `intra_task_logic` and `inter_task_protocol`, grounded `entities`, and a CTL/LTL `contract` validated by Rust SSoT `concir-backend validate-contract` + `explain-contract`.
   - **Step 2 (`scir_generation.md` & `plan_scir_repair.md` + Contract Backtracking):** Directly synthesizes a Structured ConcIR (`SCIR`) model implementing `T1..Tm`, lowers it via `concir-backend lower` (`TraceMap`), and exhaustively model-checks both intra-task state updates and inter-task synchronization on `UniPN` (`concir-backend explore` with Partial-Order Reduction, CTL/LTL non-vacuity checks, `WeakOrderingHazard`, and `TraceMap`-folded `causal_trace` repair). If Step 2 determines the assumptions/goals are unrealizable or exhausts SCIR repair rounds, Plan Mode automatically **backtracks to Step 1** with `<contract_backtrack_feedback>`.
   - **Step 3 (`plan_blueprint_md.md`):** Synthesizes a pure GitHub-Flavored Markdown + Mermaid visual design blueprint **`plan.md`** (including the **Subtask Decomposition & Stepwise Refinement Plan** table) persisted together with `plan_bundle.json` (hash-bound via `plan_hash`).
2. **Per-Subtask Stepwise Safe Rust Build (`concplan build` — `build_approved_plan`):**
   - Refuses codegen until `plan.md` is reviewed and explicitly approved (`--approve` / `approve_plan`) with an intact `plan_hash`.
   - Emits `#![forbid(unsafe_code)]` **Anchor Safe Rust** (`std::sync::{Mutex,RwLock}`, cohesive `Guarded_<lock>` structs, `MpscChannel<T>`, `CountingSemaphore`, `TypeHole`s in `src/domain.rs`, and `@fn_begin` anchors) via `concir-backend codegen --mode anchor`.
   - Executes **per-subtask stepwise code refinement** (`concplan.pipeline.subtask_refiner`): refines `T1` (`src/domain.rs` `TypeHole`s) first, verifies it through an **intra-task gate** (`AstHolePurityPlugin` `O1` + scoped `O3DataGuardPlugin` + fast `cargo check` with two-pass span/symbol attribution back to `th*`/`fn_*`) and subtask-local Loop B repair, injects the verified `src/domain.rs` into downstream role subtasks `T2..Tm`, and then runs the **global inter-task gate** (`AstHolePurityPlugin` + full `O3DataGuardPlugin` + `SpnMirRefinementPlugin` `O2` stuttering refinement). Pass `--monolithic-fill` on CLI (or `taskwise=False`) to opt out to single-shot fill.
3. **Full LLM Interaction Persistence (`llm_trace/`):**
   - Every Plan, Revise, and Build LLM call records prompts, model reasoning, raw outputs, token usage, wall latency, and verifier feedback into `<out_dir>/llm_trace/call_NNN_*.{json,md}` and `trace_summary.json` for reproducible debugging (default provider: **DeepSeek**, configured via `.env`).

## Verified Plan -> Review -> Stepwise Build Workflow

```mermaid
sequenceDiagram
    actor User
    participant CLI as concplan CLI / MCP
    participant Plan as concplan.planning (LLM + ConcIR/UniPN)
    participant Trace as llm_trace/
    participant Build as build_approved_plan (Stepwise + SPN)

    User->>CLI: Free-form NL request (or examples/<name>/spec.md)
    CLI->>Plan: create_plan(nl_spec)
    loop Contract realization (max_replan_rounds)
        Plan->>Plan: Step 1: IntentContract + Assumptions A1..Ak + Subtasks T1..Tm
        Plan->>Plan: Step 2: SCIR synthesis + UniPN intra/inter-task explore/POR + causal repair
        Note over Plan: Step 2 unrealizable / exhausted -> backtrack to Step 1
    end
    Plan->>Plan: Step 3: Render visual plan.md (GFM + Mermaid + T1..Tm) + plan_bundle.json
    Plan-->>Trace: Persist call_NNN_*.{json,md} & trace_summary.json
    Plan-->>User: Deliver plan.md (approved=false)

    opt User requests changes
        User->>CLI: revise --from <plan_dir> --feedback "..."
        CLI->>Plan: revise_plan(...) -> re-verify SCIR -> updated plan.md
        Plan-->>Trace: Append revision trace
    end

    User->>CLI: build --plan <plan_dir> --approve
    CLI->>Build: Verify approved=true & plan_hash integrity
    Build->>Build: codegen (--mode anchor) -> Partition into T1 (domain) .. Tm (roles)
    Build->>Build: Stepwise T1 domain fill -> intra-task O1 + cargo check + Loop B
    loop For each role subtask T2..Tm (with verified domain.rs context)
        Build->>Build: Fill role anchor -> intra-task O1 + scoped O3 + cargo check + Loop B
    end
    Build->>Build: Global inter-task verification: O1 + full O3 + SpnMirRefinement (O2)
    Build-->>Trace: Persist per-subtask fill/repair calls
    alt Static verification PASS
        Build-->>User: Verified Cargo crate + traceability_manifest.json (exit 0)
    else Architectural escalation (Loop C)
        Build-->>User: needs_plan_reapproval (exit 3) -> refine in Plan Mode
    end
```

## Architecture & Unified Backend Topology

```mermaid
flowchart LR
    subgraph PY["Python Orchestration (src/concplan/)"]
        PLAN["planning/ (IntentContract -> SCIR -> plan.md)"]
        CORE["core/ (ConcverifyClient, ConcirClient, LLM, llm_trace)"]
        CODE["code_verify/ (O1, O3, O2 MIR Refinement)"]
        PIPE["pipeline/ + cli/ + mcp/"]
    end

    subgraph CORE_RS["Unified Rust Formal Workspace (backends/concverify/)"]
        SYNCIR["sync-ir (SyncIR / SCIR / CIR AST & Summaries)"]
        PETRI["petri-core (Colored Petri Net, POR, CTL/LTL, Refinement)"]
        PROTO["protocol-engine (Contract SSoT, Model Check, Repair, Refinement)"]
        SMT["domain-smt (Z3 / cvc5 Critical-Section Invariants)"]
        CG["codegen (Safe Rust Anchor Skeleton Generator)"]
        CLI["concverify (Stable Unified Formal CLI)"]
        MIR["concverify-mir (Nightly rustc_driver MIR Extractor)"]
    end

    PIPE --> PLAN
    PIPE --> CODE
    PLAN --> CORE
    CODE --> CORE
    CORE --> CLI
    CLI --> PROTO
    CLI --> SMT
    CLI --> CG
    CLI --> MIR
    PROTO --> PETRI
    PROTO --> SYNCIR
    MIR --> SYNCIR
```

## Repository Layout

```text
ConcPlanVerify/
├── pyproject.toml                  # PEP 621 zero-dependency package (`concplan`, `concplan-mcp`, `src/` layout)
├── scripts/
│   ├── setup_dev.py                # Developer bootstrapper (concverify + concverify-mir, editable install, health check)
│   └── install_mcp.py              # MCP server installer & host configurator (+ optional Skill install & stdio verify)
├── skills/
│   └── concplan/SKILL.md           # Agent Skill guiding external hosts across the deterministic MCP tools
├── backends/
│   └── concverify/                 # Unified 7-crate Rust workspace (`concverify` + `concverify-mir`, zero Git submodules)
│       ├── crates/sync-ir/         # Unified SyncIR / SCIR / CIR AST, validation, lowering, summaries
│       ├── crates/petri-core/      # High-level colored Petri net engine, conservative POR, CTL/LTL, stuttering refinement
│       ├── crates/protocol-engine/ # Contract SSoT, protocol verification, lock-order repair, code-to-model refinement
│       ├── crates/domain-smt/      # SMT-LIB2 encoder & Z3/cvc5 driver for critical-section domain invariants
│       ├── crates/codegen/         # Safe Rust Anchor skeleton generator (`#![forbid(unsafe_code)]`)
│       ├── crates/concverify-cli/  # Unified stable CLI (`concverify`)
│       └── crates/mir-extractor/   # Nightly `rustc_driver` MIR extractor (`concverify-mir`)
├── src/concplan/
│   ├── planning/                   # v8 Verified Plan Mode (`SubtaskSpec T1..Tm`, `create_plan`, `revise_plan`, backtracking)
│   ├── formalize/                  # Grounded entity schema + Rust SSoT contract validation & NL explanation
│   ├── core/                       # Toolchain discovery, `ConcverifyClient` / `ConcirClient`, LLM clients, `llm_trace.py`
│   ├── model_verify/               # SCIR normalization, `verify_model_candidate`, `triage.py`, deterministic repair
│   ├── code_verify/                # `AstHolePurityPlugin` (O1), `O3DataGuardPlugin` (O3), `SpnMirRefinementPlugin` (O2 MIR)
│   ├── pipeline/                   # `subtask_refiner.py`, `build_approved_plan`, `run_e2e_pipeline`, 6 NL-only examples
│   ├── cli/                        # `concplan` CLI (`plan`, `revise`, `build [--monolithic-fill]`, `e2e`, `mcp`)
│   ├── mcp/                        # Zero-dependency stdio MCP server (`concplan-mcp`, 19 tools, 9 resources, 3 prompts)
│   └── prompts/                    # Bundled prompt assets loaded via `importlib.resources`
├── examples/                       # NL-only concurrency benchmarks (each directory contains ONLY `spec.md`)
├── docs/
│   ├── ARCHITECTURE.md             # Layer-by-layer architecture
│   ├── DEVELOPMENT.md              # Local build, test, LLM protocol, and MCP + Skill installation guide
│   ├── MODEL_VERIFICATION_SEMANTICS.md # Sound bounded verification verdicts & conservative POR policy
│   └── REFINEMENT_SPEC.md          # Wire schemas, exit codes, and CLI/MCP reference
└── tests/                          # Offline unit, planning, MCP, integration, and live LLM suites
```

## Quick Setup (Developer & MCP Delivery)

### 1. Developer Bootstrap (`scripts/setup_dev.py`)

```bash
# Builds `concverify` (stable) and `concverify-mir` (nightly-2026-11-25),
# installs `concplan` in editable mode, and runs toolchain + SMT + MCP health checks:
python scripts/setup_dev.py
```

Or run the individual steps manually:

```bash
python -m pip install -e .
cargo +stable build --release --manifest-path backends/concverify/Cargo.toml --bin concverify
# Optional: MIR extraction & crate analysis (requires nightly-2026-11-25 with rustc-dev, rust-src, llvm-tools-preview)
cargo +nightly-2026-11-25 build --release --manifest-path backends/concverify/Cargo.toml -p mir-extractor --bin concverify-mir
```

### 2. Deliver as MCP + Agent Skill (`scripts/install_mcp.py`)

When used as an MCP backend by an external coding agent (Claude Code, Cursor, Codex, Antigravity, etc.), the **16 deterministic formal-verification and codegen tools require zero extra LLM API keys** — the host agent itself drives planning and hole filling using [`skills/concplan/SKILL.md`](skills/concplan/SKILL.md).

```bash
# Preview MCP config & run live JSON-RPC stdio handshake self-test
python scripts/install_mcp.py

# Register into a supported host and install the companion Agent Skill
python scripts/install_mcp.py --client claude --scope user --apply --install-skill
python scripts/install_mcp.py --client cursor --scope user --apply --install-skill
python scripts/install_mcp.py --client codex --apply --install-skill
python scripts/install_mcp.py --client antigravity --apply --install-skill
```

### 3. Optional `.env` (Only for Standalone CLI `plan` / `revise` / `build`)

If calling LLM APIs directly from the standalone `concplan` CLI, copy [`.env.example`](.env.example) to `.env` at repository root and set your provider credentials (e.g., `DEEPSEEK_API_KEY` or `CONCPLAN_BASE_URL` / `CONCPLAN_API_KEY`).

## CLI Usage

The default LLM provider across `plan`, `revise`, `build`, and `e2e` is `deepseek`. Each workflow directory automatically stores `llm_trace/call_NNN_<stage>_attemptM.{json,md}` and `llm_trace/trace_summary.json`.

### Two-Phase Verified Plan Mode (`plan` -> `revise` -> `build`)

```powershell
# Discover NL-only benchmark specs
$env:PYTHONPATH = "src"
python -m concplan list-examples

# Phase 1: NL -> IntentContract (with A1..Ak defaults) -> UniPN-verified SCIR -> plan.md
python -m concplan --out out/account_transfer plan --example account_transfer

# Optional Phase 1b: Revise from natural-language user feedback and re-verify
python -m concplan revise --from out/account_transfer --feedback "Keep 2 transfer workers and require explicit receipt uniqueness"

# Phase 2: Approve plan.md and synthesize + verify Safe Rust stepwise (pass --monolithic-fill to opt out)
python -m concplan build --plan out/account_transfer --approve --codegen-mode anchor

# One-shot NL end-to-end run (auto-approves generated plan)
python -m concplan --out out/e2e e2e --nl-file examples/account_transfer/spec.md
```

### Direct `concir-backend` Pass-Through Commands

```powershell
python -m concplan validate-contract contract.json
python -m concplan explain-contract contract.json
python -m concplan lower scir_program.json --output lowered.json --trace-map trace_map.json
python -m concplan check program.json
python -m concplan summarize program.json --output summary.json
python -m concplan explore program.json contract.json [--no-por]
python -m concplan repair program.json contract.json --strategy c
python -m concplan export-cvn program.json --output program.cvn.json
python -m concplan verify-refinement --spec program.json --impl-net impl_net.json --contract contract.json --codegen-map codegen_filled.json --project-dir filled_crate
```

### MCP Server (`concplan-mcp`)

ConcPlanVerify exposes **19** MCP tools (`concplan_plan`, `concplan_revise_plan`, `concplan_build_plan`, `concplan_validate_contract`, `concplan_lower_scir`, `concplan_check_model`, `concplan_summarize_modules`, `concplan_explore_model`, `concplan_check_req`, `concplan_verify_design`, `concplan_repair_model`, `concplan_export_cvn`, `concplan_codegen_skeleton`, `concplan_fill_holes`, `concplan_verify_code`, `concplan_analyze_crate`, `concplan_verify_domain`, `concplan_list_examples`, `concplan_toolchain_status`), **9** documentation/prompt resources, and **3** guided prompts (`plan_concurrent_rust`, `revise_plan_with_feedback`, `repair_hole_violations`):

```powershell
python -m concplan mcp --list-tools
python -m concplan.mcp
```

## Running Tests

Python test suite (offline, zero-network):

```bash
PYTHONPATH="src:." CONCPLAN_RUN_LIVE_LLM_TESTS=0 python3 -B -X utf8 -m unittest discover -s tests -p "test_*.py" -v
```

Rust backend tests:

```bash
cargo +stable test --manifest-path backends/concverify/Cargo.toml
cargo +nightly-2026-11-25 test --manifest-path backends/concverify/Cargo.toml -p mir-extractor
```

`tests/test_live_deepseek_plan.py` runs end-to-end live DeepSeek + `concir-backend` + `spn` Plan/Revise/Stepwise-Build verification across all 6 NL benchmarks when `CONCPLAN_RUN_LIVE_LLM_TESTS=1` and `DEEPSEEK_API_KEY` (or `DEEPSEEK_APIKEY`) is configured in `.env`.

## Further Reading

- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — Layer-by-layer architecture across `UniPN`, `ConcIR`, `SPN`, and Python Verified Plan Mode.
- [`docs/DEVELOPMENT.md`](docs/DEVELOPMENT.md) — Submodule/backend builds, `.env` hygiene, multi-protocol LLM configuration, and MCP + Skill installation.
- [`docs/MODEL_VERIFICATION_SEMANTICS.md`](docs/MODEL_VERIFICATION_SEMANTICS.md) — Sound bounded verification verdicts and conservative POR rules.
- [`docs/REFINEMENT_SPEC.md`](docs/REFINEMENT_SPEC.md) — Schemas, CLI exit codes, and MCP wire contracts.

## Unified verification

The 19 MCP tools include `concplan_analyze_crate` and `concplan_verify_domain` from `backends/concverify/`. Use the [backend guide](backends/concverify/README.md) for the CLI commands and current coverage limits.
