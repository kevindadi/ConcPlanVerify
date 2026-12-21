# ConcPlanVerify v8 Architecture

ConcPlanVerify separates **natural-language concurrency planning**, **formal model checking**, and **per-subtask stepwise Safe Rust refinement** across Rust formal backends (`backends/`, unified onto **`UniPN`**) and a PEP 621 Python orchestration layer (`src/concplan/`).

All formal semantics — SCIR lowering, static validation, Petri-net exploration with Partial-Order Reduction, CTL/LTL temporal model checking with non-vacuity enforcement, compositional lock-order summaries, deterministic deadlock repair, Safe Rust `Anchor` codegen (`#![forbid(unsafe_code)]`, `Guarded_<lock>`, `TypeHole`, `@fn_begin`), and `O2`/`O3` refinement verification — live in Rust as the Single Source of Truth (SSoT). Python orchestrates **NL-Only Verified Plan Mode**, persistent `llm_trace/` logging, triage & repair loops, static verifier composition, CLI/MCP entrypoints, and traceability manifests.

See [`docs/REFINEMENT_SPEC.md`](REFINEMENT_SPEC.md) for schemas and exit codes.

---

## 1. Unified Formal Backend (Rust — `backends/concverify/`)

All legacy submodules (`unipn`, `concir`, `spn`, `third_party/{lockbud,miri}`) have been consolidated into a single native Cargo workspace under `backends/concverify/` with zero Git submodules:

```text
sync-ir -> petri-core -> protocol-engine -> concverify-cli (`concverify`, stable)
sync-ir -> domain-smt   -> concverify-cli
sync-ir -> codegen      -> concverify-cli
sync-ir -> mir-extractor (`concverify-mir`, nightly-2026-11-25 rustc_driver)
```

- **`sync-ir`**: Unified `SyncIR` (`concverify-sync-ir/1`) schema combining protocol programs (`SCIR`/`CIR`), critical-section SSA IR, static facts (`o1_purity`, `o3_data_guards`, `lock_across_await`, `toctou_splits`), explicit `soundness_boundary`, and compositional module summaries.
- **`petri-core`**: High-level colored Petri net engine with canonical symmetry reduction, conservative Ample-set Partial-Order Reduction (POR), CTL/LTL temporal model checking with fairness and non-vacuity enforcement, built-in bug obligations (`Deadlock`, `PartialDeadlock`, `LostWakeup`, `DoubleLock`, `ResourceLeak`, `WeakOrderingHazard`), and branch-pruning stuttering refinement.
- **`protocol-engine`**: Rust SSoT contract validation (`concir-contract-validation/1`) and explanation (`concir-contract-explanation/1`), protocol exploration, deterministic lock-order repair, and mapped code-to-model stuttering refinement.
- **`domain-smt`**: SMT-LIB2 encoder and external Z3/cvc5 driver verifying `domain_invariants` (`bounds`, `conservation`, `monotonic`, `non_negative`) per critical-section exit with concrete counterexample witnesses and sound `UNKNOWN` fallback.
- **`codegen`**: Safe Rust `Anchor` skeleton generator emitting `#![forbid(unsafe_code)]`, cohesive `Guarded_<lock>` structs, `TypeHole` definitions (`src/domain.rs`), and `@fn_begin` anchors.
- **`concverify-cli` (`concverify`)**: Stable unified CLI exposing `check`, `support`, `lower`, `summarize`, `validate-contract`, `explain-contract`, `explore`, `repair`, `codegen`, `extract-mir`, `verify-refinement`, `verify-domain`, and `analyze-crate`.
- **`mir-extractor` (`concverify-mir`)**: Isolated `nightly-2026-11-25` `rustc_driver` wrapper lowering real Rust crates into `SyncIR` with sound `soundness_boundary` reporting (`unsafe_free`, `alias_complete`, `color_complete`, `unmodeled_ops`).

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
