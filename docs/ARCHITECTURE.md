# ConcPlanVerify v8 Architecture

ConcPlanVerify separates **natural-language concurrency planning**, **formal model checking**, and **per-subtask stepwise Safe Rust refinement** across Rust formal backends (`backends/`, unified onto **`UniPN`**) and a PEP 621 Python orchestration layer (`src/concplan/`).

All formal semantics — SCIR lowering, static validation, Petri-net exploration with Partial-Order Reduction, CTL/LTL temporal model checking with non-vacuity enforcement, compositional lock-order summaries, deterministic deadlock repair, Safe Rust `Anchor` codegen (`#![forbid(unsafe_code)]`, `Guarded_<lock>`, `TypeHole`, `@fn_begin`), and `O2`/`O3` refinement verification — live in Rust as the Single Source of Truth (SSoT). Python orchestrates **NL-Only Verified Plan Mode**, persistent `llm_trace/` logging, triage & repair loops, static verifier composition, CLI/MCP entrypoints, and traceability manifests.

See [`docs/REFINEMENT_SPEC.md`](REFINEMENT_SPEC.md) for schemas and exit codes.

---

## 1. Formal Backends (Rust — `backends/`)

### 1.1 `backends/unipn/` (Unified Petri Net & Formal Analysis Core)

Shared formal foundation used by both `concir` and `spn`:

- **`unipn::hln` (High-Level Colored Petri Net):** Single-subnet-per-function representation tracking thread identity, call stacks, local frames, held locks, and typed wait reasons inside colored `ControlToken`s, with injective length-prefixed canonical `state_key` symmetry reduction (`unipn::hln::symmetry`) and first-class `ArcDir::Broadcast`.
- **`unipn::analysis::obligations`:** Pure CTL / Fair-LTL bug checkers over reachability graphs (`Deadlock`, `PartialDeadlock`, `LostWakeup`, `WakeStarvation`, `AcquireStarvation`, `ResourceLeak`, `DoubleLock`, `DataRace`, and `WeakOrderingHazard`).
- **`unipn::analysis::por`:** Ample-set Partial-Order Reduction (`--no-por` escape hatch) preserving deadlocks, visible observations, and `LTL-X`/CTL properties.
- **`unipn::analysis::temporal`:** Finite-state CTL (15 operators) and LTL (12 operators + `Justice`/`Compassion` fairness) model checkers with deterministic NL back-translation and **non-vacuity detection** (`vacuous`, `vacuous_antecedents`).
- **`unipn::analysis::refinement`:** Shared Branch-Pruning Stuttering Refinement and lock-divergence checker over labeled transition graphs.

### 1.2 `backends/concir/` (git submodule — `concir-backend`)

7-crate acyclic Cargo workspace under `backends/concir/crates/`:

```text
concir-ir -> concir-sem -> concir-codegen / concir-engine -> concir-verify -> concir-repair -> concir-cli
```

- **SCIR & Lowering (`lower`):** Lowers structured constructs (`lock_guard`, `rwlock_read_guard`, `rwlock_write_guard`, `if_else`, `while_loop`, `while_wait`, `seq_hole`, `TypeHole`) into flat CIR + `concir-trace-map/1`.
- **Verification Engine (`explore`, `summarize`, `validate-contract`, `explain-contract`, `repair`):**
  - Exhaustive Petri-net / interpreter exploration (`ConcIREngine`) with `TraceMap`-folded `causal_trace` diagnostics and non-vacuity checks.
  - Rust SSoT `validate-contract` & `explain-contract` (`concir-contract-validation/1`, `concir-contract-explanation/1`).
  - Zero-token deterministic deadlock repair pre-pass (`repair`) for lock-order inversions.
  - Retained low-level `check-req` / `verify-design` dual-net primitives (`concir-req-ir/1`) for direct backend diagnostics.
- **Safe Rust `Anchor` & `Mechanical` Codegen (`codegen`):**
  - Default `Anchor` mode emits `#![forbid(unsafe_code)]`, cohesive `Guarded_<lock>` structs inside `std::sync::{Mutex,RwLock}`, `MpscChannel<T>`, `CountingSemaphore`, `TypeHole`s (`src/domain.rs`), `/* @fn_begin(...) */` anchors, and `O3Obligation` records.
  - `Mechanical` mode emits instrumented `SyncVar<T>` + `cir_trace` for dynamic schedule conformance and ablation.
- **Whole-Program & Modular Stuttering + O3 Verification (`verify-refinement [--module <M>] [--project-dir <DIR>]`):** Verifies $N_{\text{code}} \sqsubseteq_{\text{sync}} N_{\text{mir}}$ and `O3_data_guard` field mutation polarity.

### 1.3 `backends/spn/` (`spn`) & `backends/third_party/`

- **`backends/spn/`:** `rustc_driver` HIR/MIR Petri-net analyzer invoked via `RUSTC_WRAPPER=spn`, exporting `concir-impl-net/1` with k-CFA context-sensitive alias merging across `Arc<Shared>` worker threads and optional `--focus-module <M>`.
- **`backends/third_party/{lockbud,miri}/`:** Optional static deadlock (`LockbudPlugin`) and dynamic Miri trace submodules.

---

## 2. Python Orchestration Layer (`src/concplan/`)

### 2.1 `concplan.planning` (v8 Task-Decomposed Verified Plan Mode)

Replaces the multi-hop `NL -> R1..Rn -> ReqIR -> SCIR` chain with an Event-B-inspired **3-step Verified Plan Mode with Contract Backtracking** (`NL -> IntentContract (SubtaskSpec T1..Tm) <-> Verified SCIR -> plan.md`):

- **Step 1 — Intent, Explicit Assumptions, Subtasks (`T1..Tm`) & Contract:** Calls LLM with `plan_intent_contract.md` to extract goals (`G1..Gn`, distinguishing verifiable concurrency goals from `sequential_scope`), **explicit defaults (`A1..Ak`)** resolving unstated capacities/lock flavors/bounds/ordering, **ordered subtasks (`T1..Tm` via `SubtaskSpec`)** specifying `intra_task_logic` and `inter_task_protocol`, scope boundaries, grounded `main` entities, and a formal `contract`. Enforces `ensure_implication_non_vacuous`, `validate_contract_sanity`, and `explain_contract_data` inside the retry loop.
- **Step 2 — Direct SCIR Synthesis + UniPN Intra/Inter-Task Verification + Backtracking:** Calls LLM with `scir_generation.md` directly from `IntentContract` and `SubtaskSpec` (`T1..Tm`), normalizes tolerated LLM aliases in `model_verify/normalize.py`, runs `verify_model_candidate` (`lower` -> `check` -> `support` -> `summarize` -> `explore`), applies zero-token deterministic lock repair when applicable (`triage.py`), and routes remaining failures with `TraceMap`-folded `causal_trace` to `plan_scir_repair.md`. When Step 2 reports `unrealizable` or exhausts `max_scir_rounds`, `create_plan` (`max_replan_rounds`) backtracks to Step 1 with `<contract_backtrack_feedback>`.
- **Step 3 — Visual Blueprint (`plan.md`) & Integrity Binding:** Calls LLM with `plan_blueprint_md.md` (with `validate_plan_markdown` checking pure Markdown + valid Mermaid syntax and `render_fallback_plan_markdown` including the `Subtask Decomposition & Stepwise Refinement Plan` table) and saves `plan_bundle.json` bound by canonical SHA-256 `plan_hash` (`contract` + `scir`), initially marked `approved: false`.
- **Revision & Approval:** `revise_plan(...)` threads natural-language feedback into a full Plan Mode re-synthesis and UniPN re-verification cycle (`approved` resets to `false`), while `approve_plan(...)` persists user confirmation prior to Rust build.

### 2.2 `concplan.formalize`

Slimmed support module retaining:
- `models.py` (`ResourceEntity`, `DomainTypeEntity`, `GroundedEntities`, `SanityIssue`, `SanityCheckReport`).
- `backend_contract.py` (thin typed wrappers over `concir-backend validate-contract` and `explain-contract`).

### 2.3 `concplan.core`

- `llm_trace.py` (`LlmTraceRecorder`, `TracedLlmClient`, `LlmCallRecord`) — Persists every LLM system/user prompt, reasoning trace, response text, token counts, latency, and verifier verdict to `<out_dir>/llm_trace/call_NNN_*.{json,md}` and `trace_summary.json`.
- `llm.py` (`DeepSeekClient`, `QwenClient`, `create_llm_client`, `_resolve_api_key`) & `env.py` (`load_dotenv`).
- `providers.py` (`ScriptedProvider`, `LlmCandidateProvider`), `toolchain.py`, `client/` (`ConcirClient`), and `prompts.py` (6 bundled prompt assets).

### 2.4 `concplan.model_verify` & `concplan.code_verify`

- `model_verify/` — SCIR normalization (`normalize.py`), unified verification runner (`runner.py`), failure triage & deterministic repair (`triage.py`), and `RevisionWorkflow`.
- `code_verify/` — `AstHolePurityPlugin` (`O1`), `O3DataGuardPlugin` (`O3`, supporting scoped `target_anchors` for intra-task verification), `SpnMirRefinementPlugin` (`O2` + shared two-pass `attribute_rustc_errors_to_holes` mapping line spans AND `assert_domain_bounds::<TypeName>` / `cf_<fn>` symbols to `th*`/`fn_*`), `LockbudPlugin`, dynamic trace conformance (`dynamic.py`), and hole range utilities (`holes.py`).

### 2.5 `concplan.pipeline`, `concplan.cli`, & `concplan.mcp`

- `pipeline/subtask_refiner.py` — Partitions `TypeHole` + `FnHole`/`SeqHole` entries using `IntentContract.subtasks` (`T1` `domain_types` -> `T2..Tm` `concurrent_role`/`coordinator`), verifies each subtask incrementally with intra-task `O1` purity + scoped `O3` data guards + fast `cargo check` (`check_crate_compiles`) + subtask-local Loop B repair, and injects verified `src/domain.rs` into worker prompts (`fill_prompts.py`).
- `pipeline/e2e.py` — Exports `build_approved_plan` (enforces `approved == True` and `plan_hash == plan.compute_hash()`, runs Stage 3 `anchor`/`mechanical` codegen, per-subtask stepwise synthesis when `taskwise=True` or default for `LlmCandidateProvider`, and global inter-task `O1` + full `O3` + `SpnMirRefinementPlugin` `O2` verification, returning `needs_plan_reapproval` on Loop C unless `auto_escalate_replan=True`) and `run_e2e_pipeline`.
- `pipeline/examples.py` — Discovers 6 NL-only benchmarks under `examples/<name>/spec.md`.
- `cli/` — Default `--provider deepseek` supporting `plan`, `revise`, `build [--monolithic-fill]`, `e2e [--monolithic-fill]`, `list-examples`, `mcp`, and backend pass-throughs.
- `mcp/` — Zero-dependency stdio MCP server exposing 19 tools (`concplan_plan`, `concplan_revise_plan`, `concplan_build_plan`, plus contract, model, and code tools), 9 documentation/prompt resources, and 3 workflow prompts.

---

## 3. Bundled Prompts (`src/concplan/prompts/`)

1. `plan_intent_contract.md` — NL to `IntentContract` (`G1..Gn`, `A1..Ak`, `scope`, grounded `entities`, validated `contract`).
2. `scir_generation.md` — Grounded SCIR authoring from `IntentContract`.
3. `plan_scir_repair.md` — `TraceMap`-folded `causal_trace` repair for SCIR models.
4. `plan_blueprint_md.md` — Pure GFM + Mermaid `plan.md` synthesis.
5. `anchor_rust_synthesis.md` — Default `Anchor` Safe Rust (`@fn_begin`, `Guarded_<lock>`, `O3_data_guard`) & `TypeHole` synthesis.
6. `hole_repair.md` — Hole-local Loop B repair and Loop C escalation protocol.

## Unified verification

The 19 MCP tools include `concplan_analyze_crate` and `concplan_verify_domain` from `backends/concverify/`. The stable CLI explores colored SyncIR graphs and checks critical section exits with SMT. The isolated nightly wrapper lowers MIR. Untracked branch conditions explore all successors.
