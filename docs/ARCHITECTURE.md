# ConcPlanVerify v7 Architecture

ConcPlanVerify separates **natural-language concurrency planning**, **formal model checking**, and **idiomatic Safe Rust code generation** across Rust formal backends (`backends/`, unified onto **`UniPN`**) and a PEP 621 Python orchestration layer (`src/concplan/`).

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

### 2.1 `concplan.planning` (v7 NL-Only Verified Plan Mode)

Replaces the multi-hop `NL -> R1..Rn -> ReqIR -> SCIR` chain with a compressed **3-step Verified Plan Mode** (`NL -> IntentContract -> Verified SCIR -> plan.md`):

- **Step 1 — Intent, Explicit Assumptions & Contract:** Calls LLM with `plan_intent_contract.md` to extract goals (`G1..Gn`, distinguishing verifiable concurrency goals from `sequential_scope`), **explicit defaults (`A1..Ak`)** resolving unstated queue capacities/lock flavors/bounds/ordering, scope boundaries, grounded `main` entities, and a formal `contract`. Enforces `ensure_implication_non_vacuous`, `validate_contract_sanity`, and `explain_contract_data` inside the retry loop.
- **Step 2 — Direct SCIR Synthesis + UniPN Verification + Causal Repair:** Calls LLM with `scir_generation.md` directly from `IntentContract`, runs `verify_model_candidate` (`lower` -> `check` -> `support` -> `summarize` -> `explore`), applies zero-token deterministic lock repair when applicable (`triage.py`), and routes remaining failures with `TraceMap`-folded `causal_trace` to `plan_scir_repair.md`.
- **Step 3 — Visual Blueprint (`plan.md`) & Integrity Binding:** Calls LLM with `plan_blueprint_md.md` (with `validate_plan_markdown` checking pure Markdown + valid Mermaid syntax and `render_fallback_plan_markdown` as deterministic fallback) and saves `plan_bundle.json` bound by canonical SHA-256 `plan_hash` (`contract` + `scir`), initially marked `approved: false`.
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
- `code_verify/` — `AstHolePurityPlugin` (`O1`), `O3DataGuardPlugin` (`O3`), `SpnMirRefinementPlugin` (`O2`), `LockbudPlugin`, dynamic trace conformance (`dynamic.py`), and hole range utilities (`holes.py`).

### 2.5 `concplan.pipeline`, `concplan.cli`, & `concplan.mcp`

- `pipeline/e2e.py` — Exports `build_approved_plan` (enforces `approved == True` and `plan_hash == plan.compute_hash()`, runs Stage 3 `anchor`/`mechanical` codegen + traced hole synthesis/Loop B repair + Stage 4 static verification, returning `needs_plan_reapproval` on Loop C unless `auto_escalate_replan=True`) and `run_e2e_pipeline`.
- `pipeline/examples.py` — Discovers NL-only benchmarks under `examples/<name>/spec.md`.
- `cli/` — Default `--provider deepseek` supporting `plan`, `revise`, `build`, `e2e`, `list-examples`, `mcp`, and backend pass-throughs.
- `mcp/` — Zero-dependency stdio MCP server exposing 17 tools (`concplan_plan`, `concplan_revise_plan`, `concplan_build_plan`, plus contract, model, and code tools), 10 documentation/prompt resources, and 3 workflow prompts.

---

## 3. Bundled Prompts (`src/concplan/prompts/`)

1. `plan_intent_contract.md` — NL to `IntentContract` (`G1..Gn`, `A1..Ak`, `scope`, grounded `entities`, validated `contract`).
2. `scir_generation.md` — Grounded SCIR authoring from `IntentContract`.
3. `plan_scir_repair.md` — `TraceMap`-folded `causal_trace` repair for SCIR models.
4. `plan_blueprint_md.md` — Pure GFM + Mermaid `plan.md` synthesis.
5. `anchor_rust_synthesis.md` — Default `Anchor` Safe Rust (`@fn_begin`, `Guarded_<lock>`, `O3_data_guard`) & `TypeHole` synthesis.
6. `hole_repair.md` — Hole-local Loop B repair and Loop C escalation protocol.
