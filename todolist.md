# ConcPlanVerify Architectural Improvement & Engineering Roadmap (TodoList)

This document systematically tracks open architectural limitations, soundness gaps, unfinished mechanisms, and prioritized engineering improvements for **ConcPlanVerify** across `UniPN`, the 7-crate `ConcIR` workspace, `SPN`, and the Python `concplan` orchestration layer.

---

## P0: Formal Soundness Closure & Multi-Tier Refinement

### 1. Close `O3` Data-Control Contract Verification (`SeqHole` / `FnHole` `updates_modeled`)
- **Problem**: In SCIR/CIR, `seq_hole` declares `updates_modeled` (e.g., `ready = true` or `count = count + 1`), which Stage 2 model checking unconditionally relies on to prove liveness, `while_wait` wakeups, and invariants. In Stage 4, `O1` only checks syntactic purity and `O2` (`concir-verify/src/refinement/mir.rs`) only verifies synchronization stuttering refinement, leaving sequential data updates unverified against `updates_modeled`.
- **Targets**: `backends/concir/crates/concir-ir/src/scir/`, `concir-codegen`, `concir-verify/src/refinement/mir.rs`, `src/concplan/code_verify/`
- **Solution**:
  1. Compile `updates_modeled` into structured `o3_obligations` inside `codegen.json` (`O3Obligation`).
  2. Statically verify field mutation and operator/literal polarity in `O3DataGuardPlugin` (`src/concplan/code_verify/o3_data_guard.py`) and `concir-verify`, blocking omitted or inverted updates and attributing violations directly to the offending `h*`/`fn_*` anchor.
  3. Optionally embed deterministic post-condition assertions for test builds (and explore deeper SMT/Kani discharge for loop-heavy holes in future work).
- **Acceptance**: An adversarial case where `updates_modeled` specifies `ready = true` while the Rust body sets `ready = false` fails Stage 4 verification deterministically and triggers Loop B repair.

### 2. Automate Stage 0 Natural-Language -> `ReqIR` ($N_{\text{req}}$) Synthesis & Witness Animation
- **Problem**: The Rust backend provides `concir-backend check-req` and `verify-design` ($N_{\text{req}} \sqsubseteq_{\text{ext}} N_{\text{code}}$), but Stage 0 (`src/concplan/formalize/workflow.py`) does not synthesize `req_ir.json` automatically unless callers provide one manually.
- **Targets**: `src/concplan/formalize/workflow.py`, `src/concplan/prompts/clauses_to_req_ir.md`, `concir-verify/src/req_check.rs`, `src/concplan/pipeline/e2e.py`
- **Solution**:
  1. Add isolated `clauses_to_req_ir` synthesis in Stage 0 driven by `check-req` self-repair.
  2. Add ProB-inspired **Witness Animation** extraction (`witness_animations`) in `check-req` to extract shortest execution paths for every reachable milestone and render human-readable interaction scenarios, catching over-constrained/vacuous requirement nets early.
  3. Feed frozen `req_ir.json` into Stage 1 SCIR synthesis as a structural refinement anchor and enforce `verify-design`.
- **Acceptance**: `concplan formalize --from-nl` and `concplan e2e --from-nl` automatically emit `req_ir.json`, `req_check.json` (with `witness_animations`), and `design_refinement.json`.

### 3. Enforce State-Gluing Relations (`StateGluingRule`) in `verify-design` ($N_{\text{req}} \sqsubseteq_{\text{ext}} N_{\text{code}}$)
- **Problem**: `concir-verify/src/refinement/design.rs` projects transitions purely onto `milestone` string labels, ignoring invariant coupling between `ReqProgram.state_vars` and `SemProgram` shared variables/channels.
- **Targets**: `backends/concir/crates/concir-ir/src/req_ir.rs`, `concir-verify/src/refinement/design.rs`
- **Solution**:
  1. Extend `ReqProgram` with `gluing: Vec<StateGluingRule>` (`req_var`, `code_expr`, optional `description`).
  2. Check gluing equality at the initial state pair and after every matched milestone transition during product weak simulation, reporting `"gluing_mismatch"` with concrete counterexample traces on divergence.
- **Acceptance**: A code net with matching milestone order that breaks abstract-to-concrete variable gluing fails `verify-design`.

---

## P1: Safe Rust Anchor Synthesis & State-Space Scalability

### 4. Replace Mechanical `SyncVar<UnsafeCell>` Codegen with Safe Rust `Anchor` Synthesis
- **Problem**: Mechanical statement-level codegen wraps shared variables in `cir_trace::SyncVar<T>` (`UnsafeCell<T>` + `unsafe impl Sync`) decoupled from `Mutex<()>`, uses `#[cfg(not(feature = "cir_trace"))]` dummy guards during `spn` analysis, and falls back to `loop { match pc { ... } }` state machines.
- **Targets**: `backends/concir/crates/concir-codegen/`, `backends/spn/src/report/concir_net.rs`, `backends/spn/src/analysis/primitives/sync_registry.rs`, `src/concplan/code_verify/`, `src/concplan/pipeline/`
- **Solution**:
  1. Make `CodegenMode::Anchor` (`--mode anchor`) the default while preserving `--mode mechanical` for trace-conformance & ablation experiments.
  2. Emit `#![forbid(unsafe_code)]`, cohesive payload structs inside `std::sync::Mutex<Guarded_...>` / `RwLock<Guarded_...>`, standard `std::sync::mpsc` channels (`MpscChannel<T>`), `TypeHole`s, and `/* @fn_begin(...) */` function anchors annotated with verified SCIR protocols.
  3. Let the LLM author idiomatic Safe Rust function bodies (`fn_holes`) and rely on `rustc` borrow checking (`O1`), upgraded `spn` MIR refinement (`O2`), and `O3DataGuardPlugin` (`O3`) for post-hoc verification on one unified source path.
- **Acceptance**: Default `e2e` output compiles cleanly under `#![forbid(unsafe_code)]` with zero `UnsafeCell` and passes live `spn` `verify-refinement` + `O3`.

### 5. Partial-Order Reduction (POR) in `UniPN` and `concir-engine`
- **Problem**: Explicit-state BFS explores full interleavings of independent thread-local or disjoint-resource steps, quickly hitting `max_states` (`200,000`) and returning `unknown` as thread counts grow ($N \ge 5$).
- **Targets**: `backends/unipn/src/analysis/por.rs`, `backends/concir/crates/concir-engine/src/por.rs`, `graph.rs`
- **Solution**: Implement Ample/Stubborn-set Partial-Order Reduction preserving deadlocks (C0), thread-local independence (C1), formula visibility (C2), and cycle proviso (C3), enabled by default whenever no `LTL Next` (`X`) operator is present (with `--no-por` escape hatch).
- **Acceptance**: Multi-thread local-work benchmarks cut explored state counts substantially while producing identical safety, deadlock, and `LTL-X` verdicts.

### 6. Expand Concurrency Primitives (`MemoryOrdering`, `std::sync::mpsc`, Future `tokio`)
- **Problem**: Atomic operations assume implicit `SeqCst` without `WeakOrderingHazard` detection; channels rely on custom `cir_trace::Channel` instead of `std::sync::mpsc`; async `tokio` is not yet modeled.
- **Targets**: `concir-ir/src/ast.rs`, `concir-sem`, `concir-engine`, `unipn/src/analysis/obligations.rs`, `concir-codegen`, `backends/spn`
- **Solution**:
  1. **(Current Scope)** Add explicit `MemoryOrdering` (`Relaxed`, `Acquire`, `Release`, `AcqRel`, `SeqCst`), invalid ordering rejection, `BugKind::WeakOrderingHazard`, and native `std::sync::mpsc` support across `concir-codegen` and `spn`.
  2. **(Future Scope)** Add `tokio::sync` async state-machine lowering and `.await` yield-point modeling in `concir-engine` and `spn`.

---

## P2: Obligation-Guided Agent Loop A Refinement (Event-B Agent Insights)

### 7. Obligation-Guided Failure Triage Router & Function-Scoped Local SCIR Revision
- **Problem**: Loop A feeds raw counterexamples to `WholeArtifactRevisionWorkflow` to rewrite the entire SCIR JSON, while `concir-repair` sits unused outside `e2e.py`.
- **Targets**: `src/concplan/model_verify/triage.py`, `revision_workflow.py`, `src/concplan/pipeline/e2e.py`
- **Solution**:
  1. Classify failures via `triage_category`; automatically run `concir-backend repair` first on `lock_order_deadlock` failures (zero LLM calls when solved).
  2. Route remaining failures to obligation-specific repair hints and function-scoped local SCIR revision (`cir_local_revision.md`) merged back into unchanged modules.

### 8. `TraceMap`-Folded Multi-Thread Causal Counterexamples
- **Problem**: Raw verification diagnostics expose verbose flat `sid` sequences across internal lowered `goto`/`branch` nodes.
- **Targets**: `backends/concir/crates/concir-verify/src/model_check/diagnostics.rs`
- **Solution**: Collapse lowered internal steps via `TraceMap` into compact per-thread SCIR `causal_trace` entries alongside `triage_category`.

---

## P3: Engineering Hygiene & Cross-Repo CI

### 9. Clean Unused Prompt/Provider Leftovers & Eliminate Compiler Warnings
- **Targets**: `backends/concir/Cargo.toml`, all 7 `concir` crates, `src/concplan/core/`, `src/concplan/prompts/`
- **Solution**: Enable `[workspace.lints.rust] unused_imports = "deny"` across `concir`, remove unused `cir_patch.md` / `PatchCandidateProvider` / `patch_*_prompt` helpers, and clear stale `__pycache__` artifacts.

### 10. Unified Cross-Submodule Build & Verification Script (`scripts/verify_all.ps1`)
- **Targets**: `scripts/verify_all.ps1`, future `.github/workflows/ci.yml`
- **Solution**:
  1. **(Current Scope)** Add `scripts/verify_all.ps1` to run `unipn` tests, `concir` release build + workspace tests, `spn` nightly build + tests, and full Python `unittest` discovery in one command.
  2. **(Future Scope)** Add GitHub Actions multi-toolchain matrix caching `concir`, `unipn`, and pinned nightly `spn`, plus optional Kani/SMT deep `O3` verification for loop-bearing sequential holes.
