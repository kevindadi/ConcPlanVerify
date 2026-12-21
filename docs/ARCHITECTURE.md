# ConcPlanVerify v9 Architecture

ConcPlanVerify separates **dual-track FSM orchestration**, **structured failure triage**, and **formal Rust verification** across a unified 7-crate Rust workspace (`backends/concverify/`) and a zero-dependency PEP 621 Python layer (`src/concplan/`).

All formal semantics — SCIR lowering, static validation, colored Petri-net exploration with conservative Partial-Order Reduction, CTL/LTL temporal checking with non-vacuity enforcement, Rust SSoT contract validation & explanation (both `properties` and `domain_invariants`), deterministic lock-order repair, Anchor Safe Rust codegen (`#![forbid(unsafe_code)]`), MIR extraction with `InitState` base-case tracking, unified stuttering refinement, and Z3/cvc5 domain invariant proofs — live in Rust as the Single Source of Truth (SSoT).

See [`docs/REFINEMENT_SPEC.md`](REFINEMENT_SPEC.md) for wire schemas, exit codes, and CLI/MCP interfaces.

---

## 1. Unified Formal Backend (Rust — `backends/concverify/`)

```text
sync-ir -> petri-core -> protocol-engine -> concverify-cli (`concverify`, stable)
sync-ir -> domain-smt   -> concverify-cli
sync-ir -> codegen      -> concverify-cli
sync-ir -> mir-extractor (`concverify-mir`, nightly-2026-11-25 rustc_driver)
```

- **`sync-ir`**: Unified `SyncIR` (`concverify-sync-ir/1`) combining protocol programs (`SCIR`/`CIR`), critical-section SSA IR, extracted `InitState` constructor snapshots (`initializations`), static MIR facts (`o1_purity`, `o3_data_guards`, `lock_across_await`, `toctou_splits`), and `soundness_boundary`.
- **`petri-core`**: Colored Petri-net engine with symmetry reduction, conservative Ample-set POR, CTL/LTL temporal model checking, built-in concurrency bug obligations, and stuttering refinement.
- **`protocol-engine`**: Rust SSoT contract validation (`concir-contract-validation/1`, validating both `properties` and `domain_invariants`) and explanation (`concir-contract-explanation/1`), protocol exploration, deterministic lock-order repair, and mapped code-to-model refinement.
- **`domain-smt`**: SMT-LIB2 encoder and Z3/cvc5 driver proving both critical-section inductive steps (`Normal`, `EarlyReturnErr`, `DropExit`, `UnwindExit`) and `InitState` base cases (`ExitKind::Init`) with concrete models.
- **`codegen`**: Anchor Safe Rust skeleton generator (`#![forbid(unsafe_code)]`, `Guarded_<lock>`, `TypeHole`, `@fn_begin`).
- **`concverify-cli` (`concverify`)**: Unified CLI exposing `validate-contract`, `explain-contract`, `check`, `support`, `lower`, `summarize`, `explore`, `repair`, `codegen`, `extract-mir`, `verify-refinement`, `verify-domain`, and `analyze-crate` (with `--require-init` and `"init_status"`).
- **`mir-extractor` (`concverify-mir`)**: Isolated `nightly-2026-11-25` `rustc_driver` wrapper lowering real Rust crates into `SyncIR`.

---

## 2. Python Dual-Track FSM Layer (`src/concplan/`)

### 2.1 Unified Backend Facade (`concplan.core`)
- `core/engine.py` (`ConcVerifyEngine`, plus backward-compatible `ConcverifyClient`) is the single typed Python interface to `concverify` + `concverify-mir`, exposing all 13 native operations with typed `Verdict`, `SoundnessBoundary`, `MirFactsReport`, `DomainCheckRow`, `ProtocolReport`, `SimulationReport`, and `EngineResult`.
- `core/client/` holds the low-level protocol wrapper (`ConcirClient`), `core/examples.py` discovers `examples/`, and legacy thin shims (`concir_client.py`, `concverify_client.py`, `static_verify.py`, `pipeline/`, `mcp/tools.py`) and retired modules (`lockbud.py`, `dynamic.py`, `conformance.py`, `revision_workflow.py`) are removed.

### 2.2 Single Unified Orchestration Layer (`concplan.workflow`)
- **`router.py` (`DiagnosticRouter`, `Diagnosis`)**: Classifies any `EngineResult` or raw report into 12 concrete failure classes (`schema_invalid`, `compile_error`, `lock_order_deadlock`, `o1_purity`, `o3_data_guard`, `lock_across_await`, `toctou_split`, `domain_invariant_fail`, `protocol_or_refinement_fail`, `soundness_boundary_incomplete`, `state_space_truncated`, `solver_unavailable_or_timeout`) with deterministic `next_action` and compact `to_prompt_feedback()`.
- **`ledger.py` (`RunLedger`, `WorkflowState`, `Checkpoint`)**: Persists append-only `run_ledger.jsonl` transitions and atomic `state.json` snapshots (`os.replace`) for crash-safe `resume_workflow(run_dir)`.
- **`guards.py`**:
  - `AntiOscillationGuard`: detects `A -> B -> A` state cycles via canonical hashes.
  - `MonotonicBestCheckpoint`: scores candidates lexicographically `(compiles, boundary_complete, zero_static_errors, protocol_pass_count, domain_pass_count)` and emits regression diffs.
  - `RequirementPreservationGuard` (backed by `planning/diff.py`): blocks dropping or weakening protocol `properties`, `preserved`, OR `domain_invariants`.
  - `BudgetGuard`: per-stage attempt caps, global wall-clock/token limits, and consecutive error circuit breaker.
- **`code_first.py` (Track A)**: `run_code_first_workflow` / `resume_code_first_workflow` for direct crate analysis and iterative `ANALYZE_CRATE -> TRIAGE -> PATCH -> VERIFY` under FSM guards.
- **`plan_first.py` + `build_stage.py` + `subtask_refiner.py` + `fill_prompts.py` + `manifest.py` (Track B)**: Unified Plan-First execution over `planning/planner.py` (Stage 0–2) and `code_verify/mir_refinement.py` (Stage 3–4), shared by both CLI (`plan`/`revise`/`build`/`resume`) and MCP.

### 2.3 Agent-First MCP (`concplan.mcp`) & CLI (`concplan.cli`)
- **MCP (`concplan-mcp`)**: 17 focused tools (zero retired placeholders), 9 resources, 3 prompts. Every verification tool returns structured `diagnosis` + `next_action`.
- **CLI (`concplan`)**: Adds `concplan analyze <crate_dir>` (Track A) and `concplan resume <run_dir>` alongside `plan`, `revise`, `build`, `e2e`, `mcp`, and native backend commands.
