# ConcPlanVerify Architectural Improvement & Engineering Roadmap (TodoList)

This document systematically tracks completed v6 architectural milestones alongside remaining open improvements across `UniPN`, the 7-crate `ConcIR` workspace, `SPN`, and the Python `concplan` orchestration layer.

---

## P0: Formal Soundness Closure & Multi-Tier Refinement

### 1. Close `O3` Data-Control Contract Verification (`SeqHole` / `FnHole` `updates_modeled`) — `[COMPLETED in v6]`
- **Implemented**:
  1. `concir-codegen` (`emit_anchor.rs`) compiles `updates_modeled` into structured `o3_obligations` (`O3Obligation`) inside `codegen.json`.
  2. `concir-verify/src/refinement/mir.rs` (`verify_refinement_with_project` / `check_o3_obligations` via `--project-dir`) and `src/concplan/code_verify/o3_data_guard.py` (`O3DataGuardPlugin`) statically enforce field mutation and operator/literal polarity inside `@fn_begin` anchors when `mode == "anchor"`.
  3. Verified by Rust unit test `anchor_codegen_and_o3_data_guard_verification` and live E2E Loop B repair in `test_live_anchor_e2e_safe_rust_pass_and_loop_b_o2_o3_repairs`.
- **Remaining Horizon (`[OPEN]`)**: SMT/Kani deep `O3` post-condition verification for loop-bearing sequential bodies.

### 2. Automate Stage 0 Natural-Language -> `ReqIR` ($N_{\text{req}}$) Synthesis & Witness Animation — `[COMPLETED in v6]`
- **Implemented**:
  1. Added isolated `clauses_to_req_ir` synthesis (`src/concplan/prompts/clauses_to_req_ir.md`, `src/concplan/formalize/workflow.py`) driven by `concir-backend check-req` self-repair.
  2. Added ProB-inspired `witness_animations` (`WitnessStep` / `WitnessAnimation`) to `concir-verify/src/req_check.rs` and formatted feedback in `format_req_check_feedback`.
  3. Wired automatic `req_ir` synthesis and `verify-design` integration into `src/concplan/pipeline/e2e.py`.

### 3. Enforce State-Gluing Relations (`StateGluingRule`) in `verify-design` ($N_{\text{req}} \sqsubseteq_{\text{ext}} N_{\text{code}}$) — `[COMPLETED in v6]`
- **Implemented**:
  1. Extended `ReqProgram` (`concir-ir/src/req_ir.rs`) with `gluing: Vec<StateGluingRule>`.
  2. Enforced gluing verification initially and after matched milestone transitions in `concir-verify/src/refinement/design.rs` (`checks.state_gluing`, `"gluing_mismatch"`).

---

## P1: Safe Rust Anchor Synthesis & State-Space Scalability

### 4. Replace Mechanical `SyncVar<UnsafeCell>` Codegen with Safe Rust `Anchor` Synthesis — `[COMPLETED in v6]`
- **Implemented**:
  1. Added `CodegenMode::Anchor` (`concir-codegen/src/emit_anchor.rs`, `--mode anchor`) and set `codegen_mode="anchor"` as the default in Python `pipeline/e2e.py`, `code_verify/dynamic.py`, and CLI (`--codegen-mode`), retaining `--mode mechanical` for runtime `cir_trace` conformance and ablation.
  2. Emits `#![forbid(unsafe_code)]`, cohesive `Guarded_<lock>` structs inside `std::sync::Mutex`/`std::sync::RwLock` fields on `Shared`, `MpscChannel<T>` (`std::sync::mpsc`), `CountingSemaphore`, `TypeHole`s, and `@concir-protocol`-annotated `/* @fn_begin(...) */` anchors filled via `anchor_rust_synthesis.md`.
  3. Upgraded `backends/spn` (`concir_net.rs`, `sync_registry.rs`, `pta/analysis.rs`) for `fn_holes`, `MpscChannel`, `CountingSemaphore`, and multi-thread `Arc<Shared>` lock grouping.

### 5. Partial-Order Reduction (POR) in `UniPN` and `concir-engine` — `[COMPLETED in v6]`
- **Implemented**: Ample-set POR (`backends/unipn/src/analysis/por.rs`, `backends/concir/crates/concir-engine/src/por.rs`, wired into `graph.rs`, `concir-verify`, and `concir-cli` `--no-por`) preserving deadlocks (C0), independence (C1), visibility (C2), and cycle proviso (C3), enabled whenever no LTL `Next` (`X`) is present.

### 6. Expand Concurrency Primitives (`MemoryOrdering`, `std::sync::mpsc`, Future `tokio`) — `[PARTIALLY COMPLETED in v6]`
- **Implemented (`[COMPLETED in v6]`)**: Explicit `MemoryOrdering` (`Relaxed`, `Acquire`, `Release`, `AcqRel`, `SeqCst`), invalid ordering checks, `BugKind::WeakOrderingHazard` (`unipn` + `concir-verify`), and native `std::sync::mpsc` (`MpscChannel`) + `CountingSemaphore` across `concir-codegen` and `backends/spn`.
- **Remaining Horizon (`[OPEN]`)**: Add `tokio::sync` async state-machine lowering and `.await` yield-point modeling in `concir-engine` and `spn`.

---

## P2: Obligation-Guided Agent Loop A Refinement (Event-B Agent Insights)

### 7. Obligation-Guided Failure Triage Router & Function-Scoped Local SCIR Revision — `[COMPLETED in v6]`
- **Implemented**: Added `src/concplan/model_verify/triage.py` (`triage_verification_failure`, `try_deterministic_lock_repair` invoking `concir-backend repair` first with zero LLM tokens on `lock_order_deadlock`, and `build_local_scir_revision_prompt` using `cir_local_revision.md`), wired into `revision_workflow.py` and `pipeline/e2e.py`.

### 8. `TraceMap`-Folded Multi-Thread Causal Counterexamples — `[COMPLETED in v6]`
- **Implemented**: Added `CausalStep` (`causal_trace`) and `triage_category` on `DiagnosticRecord` in `concir-verify/src/model_check/`, collapsing internal lowered steps via `TraceMap`.

---

## P3: Engineering Hygiene & Cross-Repo CI

### 9. Clean Unused Prompt/Provider Leftovers & Eliminate Compiler Warnings — `[COMPLETED in v6]`
- **Implemented**: Enabled `[workspace.lints.rust] unused_imports = "deny"` across all 7 `concir` crates (zero compiler warnings) and removed legacy `cir_patch.md` / `PatchCandidateProvider` / `patch_*` helpers.

### 10. Unified Cross-Submodule Build & Verification Script & Multi-Toolchain CI — `[PARTIALLY COMPLETED in v6]`
- **Implemented (`[COMPLETED in v6]`)**: Added `scripts/verify_all.ps1` orchestrating `unipn`, `concir`, `spn`, and root Python `unittest` suites end to end.
- **Remaining Horizon (`[OPEN]`)**: Add `.github/workflows/ci.yml` caching `concir`, `unipn`, and pinned nightly `spn`, plus optional Kani/SMT deep `O3` verification for loop-bearing sequential holes.
