# ConcPlanVerify Architectural Improvement & Engineering Roadmap (TodoList)

This document systematically tracks completed v6 and v7 architectural milestones alongside remaining open improvements across `UniPN`, the 7-crate `ConcIR` workspace, `SPN`, and the Python `concplan` orchestration layer.

---

## v7: NL-Only Verified Plan Mode — `[COMPLETED in v7]`

### V7-1. NL-Only Public Interface & Legacy `R1..Rn` Purge — `[COMPLETED in v7]`
- **Implemented**:
  1. Retired all external `R1..Rn` / `StructuredRequirements` / `ReqIR` orchestration entrypoints (`formalize_from_nl`, `formalize_from_structured`, `clauses_to_req_ir`, CLI `formalize` / `revision`, `--requirements`, `--from-nl`).
  2. Purged pre-baked `REQUIREMENTS.md`, `requirements.json`, `contract.json`, `contract_explanation.json`, `model.scir.json`, `traceability_manifest.json`, and `verification_summary.json` from `examples/*/`, retaining solely macro NL `spec.md` benchmarks (`concir-examples-summary/2`).

### V7-2. Compressed `IntentContract -> SCIR -> plan.md` Plan Mode with Explicit Assumptions — `[COMPLETED in v7]`
- **Implemented**:
  1. Added `src/concplan/planning/` (`IntentContract`, `AssumptionItem`, `GoalItem`, `ScopeSpec`, `ProofSummary`, `PlanBundle`, `create_plan`, `revise_plan`, `approve_plan`, `validate_plan_markdown`, `render_fallback_plan_markdown`).
  2. Enforced **Explicit Assumptions First** (`A1..Ak` with defaults, rationales, and override hints) via `plan_intent_contract.md` paired with Rust SSoT `validate-contract` & `explain-contract` feedback inside the Step 1 retry loop.
  3. Delivered visual pure-Markdown + Mermaid `plan.md` blueprints (`plan_blueprint_md.md`), canonical SHA-256 `plan_hash` approval gating in `build_approved_plan`, and Loop C escalation returning `needs_plan_reapproval`.
  4. Exposed `concplan plan`, `concplan revise`, `concplan build`, and `concplan e2e` defaulting to `--provider deepseek`, plus MCP tools `concplan_plan`, `concplan_revise_plan`, and `concplan_build_plan`.

### V7-3. Persistent LLM Interaction Tracing & Live DeepSeek Verification — `[COMPLETED in v7]`
- **Implemented**:
  1. Added `src/concplan/core/llm_trace.py` (`LlmTraceRecorder`, `TracedLlmClient`, `LlmCallRecord`) writing `call_NNN_<stage>_attemptM.{json,md}` + `trace_summary.json` with token counts, reasoning, latency, and verifier feedback across Plan, Revise, and Build stages.
  2. Fixed `.env` repository-root resolution in CLI commands (`parents[3]`) and verified live DeepSeek + `concir-backend` + `spn` execution end to end in `tests/test_live_deepseek_plan.py`.

---

## P0: Formal Soundness Closure & Multi-Tier Refinement

### 1. Close `O3` Data-Control Contract Verification (`SeqHole` / `FnHole` `updates_modeled`) — `[COMPLETED in v6]`
- **Implemented**: `concir-codegen` (`emit_anchor.rs`) `o3_obligations`, `O3DataGuardPlugin`, and `concir-verify` `--project-dir` checks verified in Anchor E2E tests.
- **Remaining Horizon (`[OPEN]`)**: SMT/Kani deep `O3` post-condition verification for loop-bearing sequential bodies.

### 2. Two-Net Extension & State-Gluing Backend (`concir-backend check-req` / `verify-design`) — `[COMPLETED in v6]`
- **Implemented**: Backend `ConcIR` engine and `tests/test_two_net_and_patterns.py` retain verified `check-req` (`witness_animations`) and `verify-design` (`StateGluingRule`) support; Python high-level Plan Mode intentionally bypasses intermediate `ReqIR` to avoid multi-hop NL-to-IR distortion.

---

## P1: Safe Rust Anchor Synthesis & State-Space Scalability

### 3. Replace Mechanical `SyncVar<UnsafeCell>` Codegen with Safe Rust `Anchor` Synthesis — `[COMPLETED in v6]`
- **Implemented**: Default `CodegenMode::Anchor` emitting `#![forbid(unsafe_code)]`, `Guarded_<lock>`, `MpscChannel<T>`, `CountingSemaphore`, `TypeHole`s, and `@fn_begin` anchors, verified by `backends/spn` MIR extraction (`O2`).

### 4. Partial-Order Reduction (POR) in `UniPN` and `concir-engine` — `[COMPLETED in v6]`
- **Implemented**: Ample-set POR (`--no-por` escape hatch) integrated across `UniPN`, `concir-engine`, and Plan Mode exploration.

### 5. Expand Concurrency Primitives (`MemoryOrdering`, `std::sync::mpsc`, Future `tokio`) — `[PARTIALLY COMPLETED in v6]`
- **Implemented (`[COMPLETED in v6]`)**: `MemoryOrdering`, `BugKind::WeakOrderingHazard`, `MpscChannel`, `CountingSemaphore`.
- **Remaining Horizon (`[OPEN]`)**: Add `tokio::sync` async state-machine lowering and `.await` yield-point modeling in `concir-engine` and `spn`.

---

## P2: Obligation-Guided Agent Refinement & Diagnostics

### 6. Deterministic Deadlock Pre-Pass & `TraceMap`-Folded Causal Counterexamples — `[COMPLETED in v6, ADAPTED in v7]`
- **Implemented**: Zero-token `concir-backend repair` pre-pass + `TraceMap`-folded `causal_trace` routed into Plan Step 2 (`plan_scir_repair.md`).

---

## P3: Engineering Hygiene & Cross-Repo CI

### 7. Cross-Submodule Build/Verification Script & Multi-Toolchain CI — `[PARTIALLY COMPLETED in v6]`
- **Implemented (`[COMPLETED in v6]`)**: `scripts/verify_all.ps1` orchestrating `unipn`, `concir`, `spn`, and Python tests.
- **Remaining Horizon (`[OPEN]`)**: Add `.github/workflows/ci.yml` caching `concir`, `unipn`, and pinned nightly `spn`, plus optional Kani/SMT deep `O3` verification.
