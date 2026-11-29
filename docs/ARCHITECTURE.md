# ConcPlanVerify v6 Architecture

ConcPlanVerify is organized into clearly separated formal backends (`backends/`,
Rust) unified onto **`UniPN`** (`backends/unipn/`) and a PEP 621 `src/`-layout
Python orchestration package (`src/concplan/`). All formal semantics—lowering,
validation, Petri-net exploration with Partial-Order Reduction, CTL/LTL temporal
model checking with non-vacuity detection, `StateGluingRule` extension
refinement, compositional lock-order summaries, deterministic repair, Safe Rust
`Anchor` codegen (`#![forbid(unsafe_code)]`, `Guarded_<lock>`, `TypeHole`, `@fn_begin`),
and `O2`/`O3` verification—live in Rust; Python owns Stage 0 autoformalization,
LLM prompting, triage & workflow control loops (Loops A/B/C), static verifier
composition, and traceability reporting.

See [`docs/REFINEMENT_SPEC.md`](REFINEMENT_SPEC.md) for exact JSON schemas and
CLI exit codes.

---

## 1. Formal Backends (Rust — `backends/`)

### 1.1 `backends/unipn/` (Unified Petri Net & Formal Analysis Core)

Shared formal foundation used by both `concir` and `spn`:

- **`unipn::hln` (High-Level Colored Petri Net):** Single-subnet-per-function
  Petri net representation carrying thread identity, call stacks, local frames,
  held locks, and typed wait reasons inside colored `ControlToken`s, with
  injective length-prefixed canonical `state_key` symmetry reduction
  (`unipn::hln::symmetry`). Replaces legacy `Condvar` resource places with
  ordinary control places connected by first-class **`ArcDir::Broadcast`**.
- **`unipn::analysis::obligations`:** Pure CTL / Fair-LTL (`Compassion`)
  logic-driven bug obligation checkers over finite reachability graphs:
  `Deadlock`, `PartialDeadlock`, `LostWakeup`, `WakeStarvation`,
  `AcquireStarvation`, `ResourceLeak`, `DoubleLock`, `DataRace`, and
  `WeakOrderingHazard` (identifying missing `Release`/`Acquire` synchronization
  on relaxed atomic communication).
- **`unipn::analysis::por`:** Ample-set Partial-Order Reduction (`PorActionSig`,
  `select_ample_indices`, C0-C3 cycle proviso, `explore_por`), automatically
  preserving deadlocks, visible observations, and `LTL-X` / CTL properties
  unless LTL `Next` (`X`) is present or POR is explicitly disabled.
- **`unipn::analysis::temporal`** (`src/analysis/temporal/{mod,ast,graph,vacuity,explain,ctl,ltl,gba}.rs`): Modular finite-state CTL (15 operators) and
  LTL (12 operators + `Justice`/`Compassion` fairness) model checkers with
  implicit stutter self-loops on sink states, lasso counterexample extraction,
  deterministic natural-language back-translation (`explain_ctl`, `explain_ltl`),
  and **non-vacuity detection** (`vacuous`, `vacuous_antecedents`) for universal
  implications.
- **`unipn::analysis::refinement`:** Shared Branch-Pruning Stuttering Refinement
  and lock-divergence checker over labeled transition graphs (reused for both
  $N_{\text{req}} \sqsubseteq_{\text{ext}} N_{\text{code}}$ and
  $N_{\text{code}} \sqsubseteq_{\text{sync}} N_{\text{mir}}$).
- **`unipn-transfer`:** Bidirectional ConcIR v4/v5 $\leftrightarrow$ `UniPN` CVN
  converter supporting `seq_hole`, `req`, and `types` (`TypeHole`) with zero
  `Condvar` resource places.

### 1.2 `backends/concir/` (git submodule — `concir-backend`)

The `concir-backend` CLI is organized as a **7-crate acyclic Cargo workspace** under `backends/concir/crates/` plus a thin compatibility root crate (`concir`):

```text
concir-ir -> concir-sem -> concir-codegen / concir-engine -> concir-verify -> concir-repair -> concir-cli
```

It implements the ConcIR v6 formal engine and the 3-tier
refinement pipeline $N_{\text{req}} \sqsubseteq_{\text{ext}} N_{\text{code}} \sqsubseteq_{\text{sync}} N_{\text{mir}}$:

- **Unified Colored Petri Engine (`concir_engine::hln`, `concir_engine::por`, & `concir_engine::graph::explore_system`):**
  Single-subnet-per-function `HlnNet` execution engine integrated with
  Ample-set Partial-Order Reduction (`--no-por` escape hatch) and
  `unipn::analysis::obligations` (including `MemoryOrdering` semantics and
  `WeakOrderingHazard`).
- **Stage 0 Requirement Net IR (`concir_ir::req_ir` / `concir_verify::req_check`, `check-req`):** Abstract,
  sync-free requirement net (`concir-req-ir/1`: roles, bounded `state_vars`,
  `milestones`, `steps`, `gluing`) lowered to `unipn::hln::HlnNet` and checked
  for non-terminal deadlock freedom, zero dead milestones, temporal properties,
  and ProB-inspired **`witness_animations`** (`concir-req-check/1`).
- **Stage 0–2 Design Extension Refinement (`design_refinement`, `verify-design`):**
  Projects SCIR/CIR transitions onto milestone anchors (`milestone` on `Stmt` /
  `StructuredStmt`), verifies weak stuttering simulation against $N_{\text{req}}$
  ($\pi_{\Sigma_{\text{req}}}(N_{\text{code}}) \preceq_{\text{stutter}} N_{\text{req}}$),
  **`StateGluingRule`** (`gluing`) invariant coupling between `ReqProgram` and
  `SemProgram` state variables, milestone capability preservation, and
  `BugKind::default_suite()` health obligations (`concir-design-refinement/1`).
- **Structured Surface IR (`SCIR` v4/v5, `concir-backend lower`):** Lowers
  structured control-flow constructs (`lock_guard`, `rwlock_read_guard`,
  `rwlock_write_guard`, `if_else`, `while_loop`, `while_wait`, `stmt`) into
  flat CIR statements with deterministic `s1, s2, ...` `sid`s and LIFO guard
  unwinding on early `return`, emitting `concir-trace-map/1` preserving
  `structured_id`, `hole_id`, `milestone`, and `req` traceability tags.
- **Constraint Pattern DSL & Health Suite (`concir_verify::contract::patterns` & `spec`):**
  Supports `PropertySpec::Pattern` (`always`, `exclude`, `at_most`, `precedence`,
  `triggers`, `can_reach`, `always_can_reach`), `PropertySpec::Health`
  (`BugKind`), and `PredicateSpec::MilestoneReached`.
- **First-class `seq_hole` & Domain `TypeHole` (`types`):**
  - `seq_hole`: pure sequential computation with optional `updates_modeled` and
    `expected_type`, executed as an atomic silent step (`tau`).
  - `TypeDef` / `{"Hole": ...}`, `Struct`, `Array`, and `RwLock` (with optional
    payload `base` type on `Mutex` and `RwLock`).
- **Model & Contract Verification (`check`, `support`, `explore`, `summarize`, `validate-contract`, `explain-contract`, `export-cvn`):**
  - Exhaustive Petri-net / interpreter exploration evaluating classic properties
    AND **CTL/LTL properties with non-vacuity enforcement** (marking vacuous
    implications `FAIL` when `non_vacuous: true`).
  - `validate-contract`: Rust Single Source of Truth (SSoT) Stage 0 sanity check & normalization
    (`concir-contract-validation/1`).
  - `explain-contract`: deterministic JSON back-translation
    (`concir-contract-explanation/1`).
  - `export-cvn`: auto-lowers SCIR and exports a `UniPN` CVN net + degradation
    report.
  - `summarize`: compositional module summaries (`concir-module-summary/1`) with
    cross-module lock-cycle detection.
- **Safe Rust `Anchor` & Mechanical `codegen`:**
  - **Default `Anchor` mode (`--mode anchor`, `concir_codegen::emit_anchor`):**
    Emits `#![forbid(unsafe_code)]`, cohesive `Guarded_<lock>` payload structs
    directly inside `std::sync::Mutex`/`std::sync::RwLock` fields on `Shared`,
    `MpscChannel<T>` (`std::sync::mpsc::SyncSender`/`Receiver`),
    `CountingSemaphore`, `TypeHole`s in `src/domain.rs`, and `/* @fn_begin(fn_...) */`
    anchors annotated with `// @concir-protocol: ...`, plus structured
    `o3_obligations` (`O3Obligation`) inside `codegen.json`.
  - **Optional `Mechanical` mode (`--mode mechanical`):** Retained for dynamic
    `cir_trace` conformance and ablation experiments (using feature-gated
    `cir_trace`, `SyncVar<T>`, and `_g_*` / `_rg_*` / `_wg_*` guards).
  - Multi-module programs emit non-entry modules to `src/<mod>.rs`, recording
    `file` on `fn_holes`, `holes`, and `type_holes` in `codegen.json`.
- **Whole-Program & Modular Stuttering + O3 Verification (`verify-refinement [--module <M>] [--project-dir <DIR>]`):**
  Delegates core weak simulation & lock-divergence checking to
  `unipn::analysis::refinement`, supports `RwLock` / `MpscChannel` /
  `CountingSemaphore` / `MemoryOrdering` ops, checks `O3_data_guard`
  (`check_o3_obligations`) in `anchor` mode when `--project-dir` is supplied,
  and supports `--module <M>` symmetric module-ownership + module-origin projection
  combined with lock-order cycle freedom.
  `explore` diagnostics also include `TraceMap`-folded `causal_trace` entries
  and `triage_category` classification.

### 1.3 `backends/spn/` (`spn`)

A `rustc_driver`-based MIR analyzer built on `UniPN` `main` and invoked via
`RUSTC_WRAPPER=spn` with `--no-default-features`:

- `SPN_FLAGS="--export-concir-net <impl_net.json> --codegen-map <codegen_filled.json> [--focus-module <M>]"`
  exports `concir-impl-net/1` including `RwLock`, `MpscChannel`
  (`std::sync::mpsc`), `CountingSemaphore`, and `Atomic` transitions.
- Context-sensitive k-CFA pointer analysis (`alias_engine` / `pta/analysis.rs`)
  ignores synthetic `Context::empty()` root frames when call-site contexts
  exist so worker threads sharing `Arc<Shared>` merge onto canonical `Mutex_N` /
  `RwLock_N` places accurately.
- Separates strict `hole_for_span` (`holes` + `type_holes` purity) from
  `fn_hole_for_span` (`fn_holes` anchors in `src/main.rs` / `src/<mod>.rs`),
  catching `unsafe`/unmodeled ops inside `fn_hole_ranges` while attributing
  synchronization transitions cleanly to each `fn_*` anchor.
- `--focus-module <M>` projects external transitions to `tau` for fast
  per-module MIR refinement.

### 1.4 `backends/third_party/` (Third-Party Analyzer Submodules)

Tracked Git submodules for optional Rust concurrency analyzers:
- **`backends/third_party/lockbud/`**: Static deadlock/bug detector; when built
  into `backends/third_party/lockbud/target/{release,debug}/lockbud` (or set via
  `CONCIR_LOCKBUD`), `LockbudPlugin` can be composed into
  `CompositeStaticVerifier`.
- **`backends/third_party/miri/`**: Rust Miri interpreter source submodule for
  optional dynamic UB & schedule exploration under `--codegen-mode mechanical`.

---

## 2. Python Orchestration Layer (`src/concplan/`)

### 2.1 `concplan.formalize` (Stage 0 Autoformalization)

Dual-entry formalization layer preventing specification-model collusion:

- **Entry A (`formalize_from_nl`):**
  - Step 0.1 (`nl_to_clauses`): raw natural language $\to$ grounded `entities`
    (`roles`, `resources`, `domain_types`) + atomic clauses `R1..Rn` classified
    as `safety | liveness | reachability | sequential_hole` (`verifiable: true`
    vs `[U]` `verifiable: false`) + canonical `REQUIREMENTS.md`.
  - Step 0.2 (`clauses_to_contract`): **strictly isolated** prompt (never seeing
    any candidate SCIR/CIR program!) synthesizing `contract.json` with classic +
    CTL/LTL formulas (`non_vacuous: true` enforced on implications).
- **Entry B (`formalize_from_structured`):** Accepts existing `REQUIREMENTS.md`
  or `requirements.json` (plus optional `contract.json`), synthesizing a
  contract via Step 0.2 when omitted.
- **Step 0.2.5 (`clauses_to_req_ir`):** Optional/automatic `ReqIR`
  synthesis driven by `concir-backend check-req` self-repair and
  `witness_animations` feedback.
- **Step 0.3 (`backend_contract.py`: `explain_contract_data`, `validate_contract_sanity`):**
  Delegates contract sanity validation, implication non-vacuity normalization, and
  deterministic NL back-translation directly to `concir-backend validate-contract`
  and `explain-contract` (Rust Single Source of Truth).

### 2.2 `concplan.core`

Low-level infrastructure shared across all workflows:

- `toolchain.py` — Backend-first, Windows `.exe`-safe binary discovery (`concir-backend`, `spn`, `lockbud`).
- `client/` (`protocol.py`, `runner.py`, `client.py`, plus `concir_client.py` facade) — Typed subprocess wrapper (`ConcirClient`, `ConcirResult`,
  `ConcirIdentity`) for `check`, `support`, `explore`, `lower`, `summarize`,
  `check_req`, `verify_design`, `verify_refinement(module=...)`,
  `validate_contract`, `explain_contract`, `export_cvn`, `repair`, `replay`,
  `repair_context`, and `evaluate_patch`.
- `models.py`, `llm.py`, `providers.py`, `env.py`, `json_utils.py`.
- `prompts.py` — `importlib.resources`-backed loader and SHA-256 registry for
  the bundled prompt assets (including Stage 0 `nl_to_clauses.md` and
  `clauses_to_contract.md`), plus vacuity-aware `build_explore_feedback`.

### 2.3 `concplan.model_verify`

Model-level verification, normalization, triage, and iterative revision (`normalize.py`,
`runner.py` shared `verify_model_candidate`, `triage.py` deterministic `repair`
pre-pass + obligation-guided local SCIR prompt builder, and `revision_workflow.py`).

### 2.4 `concplan.code_verify`

Modular post-codegen static and dynamic Rust verification (with `conformance.py` and `static_verify.py` compatibility facades):

- `rust_lexer.py` — Line/column-preserving comment and literal stripping.
- `holes.py` — Single source of `FnHole` (`@fn_begin`) / `SeqHole` / `TypeHole` discovery, `o3_obligations` extraction, skeleton alignment, marked filling (`fill_holes_marked`, `fill_type_holes_marked`), and `augment_codegen_map_with_hole_ranges`.
- `verifier.py` — `StaticViolation`, `StaticVerificationReport`, `StaticVerifierPlugin`, and `CompositeStaticVerifier`.
- `ast_purity.py` — Multi-file skeleton integrity (`src/*.rs`), `#![forbid(unsafe_code)]` / `anchor`-mode safety rules (`O1`), and `SeqHole`/`TypeHole` purity (`AstHolePurityPlugin`, `lint_filled`).
- `o3_data_guard.py` — `O3DataGuardPlugin` (`O3_data_guard`) checking cohesive `Guarded_<lock>` payload mutations and polarity inside `@fn_begin` anchors when `mode == "anchor"`.
- `spn_mir.py` — `SpnMirRefinementPlugin` supporting whole-program and modular refinement (`concir-backend summarize` + per-module `spn --focus-module <m>` + `verify-refinement --project-dir ... --module <m>`).
- `lockbud.py` — Optional static deadlock detector (`LockbudPlugin`).
- `dynamic.py` — `codegen` (`mode="anchor"` default or `"mechanical"`), `collect_traces` (native & Miri for `mechanical`), `conform_all`, and `run_conformance_smoke`.

### 2.5 `concplan.pipeline`, `concplan.cli`, & `concplan.mcp`

- `pipeline/e2e.py`, `manifest.py`, `fill_prompts.py` — `run_e2e_pipeline` integrates Stage 0 (optional
  `nl_spec`, auto-formalization when `contract` is omitted, and automatic/optional
  `clauses_to_req_ir` + `check-req`) $\to$ Stage 1/2 (Loop A with `verify_model_candidate`, `triage.py` deterministic lock repair, vacuity & `verify-design`
  $N_{\text{req}} \sqsubseteq_{\text{ext}} N_{\text{code}}$ with `StateGluingRule` feedback)
  $\to$ Stage 3 (`codegen --mode anchor` default + `@fn_begin` / `TypeHole` synthesis via `anchor_rust_synthesis.md`) $\to$ Stage 4
  (`AstHolePurityPlugin` + `O3DataGuardPlugin` + `SpnMirRefinementPlugin` with optional `modular_refinement=True` + Loop B
  offending-anchor/hole repair + Loop C cross-layer escalation + optional
  dynamic `conform` when `codegen_mode="mechanical"`). Emits upgraded `traceability_manifest.json`
  (`formalization`, `nl_explanations`, `vacuity_status`, `type_holes`,
  `modular_reports`, `req_net_check`, `design_refinement`).
- `examples.py` — Stage 0-first example discovery and loaders.
- `cli/` (`parser.py`, `commands.py`) & `mcp/` (`workspace.py`, `handlers_model.py`, `handlers_code.py`, `tools.py`) — Unified CLI (`--codegen-mode`, `--no-por`, `--project-dir`) and stdio MCP server (14 tools including `concplan_check_req` and `concplan_verify_design`).

---

## 3. Bundled Prompts (`src/concplan/prompts/`)

1. `nl_to_clauses.md` — Stage 0.1 atomic clause decomposition & entity/domain-type grounding.
2. `clauses_to_contract.md` — Stage 0.2 isolated CTL/LTL contract synthesis.
3. `clauses_to_req_ir.md` — Stage 0.2.5 abstract `concir-req-ir/1` Requirement Net synthesis.
4. `scir_generation.md` — SCIR v5/v6 generation (`lock_guard`, `while_wait`, `MemoryOrdering`, `seq_hole`, `TypeHole`, `RwLock`, multi-module, `req`).
5. `cir_local_revision.md` — Function-scoped local SCIR/CIR revision guided by `triage.py` & `causal_trace`.
6. `anchor_rust_synthesis.md` — Default `Anchor` Safe Rust (`@fn_begin`, `Guarded_<lock>`, `O3_data_guard`) & `TypeHole` synthesis/repair.
7. `hole_repair.md` — `Mechanical`-mode pure `SeqHole` & `TypeHole` filling, Loop B repair, and Loop C escalation.

---

## 4. Extending ConcPlanVerify

### 4.1 Plugging in a New `StaticVerifierPlugin`

Implement the `StaticVerifierPlugin` protocol from
`concplan.code_verify.static_verify` and compose it in `CompositeStaticVerifier`
(which threads `codegen_filled.json` across plugins and never downgrades
`unknown`/`fail_*` to `pass`). Any violation carrying a `hole_id` (`h*` or `th*`)
or `rust_span` inside `hole_ranges`/`type_hole_ranges` is routed to **Loop B**;
non-hole violations escalate to **Loop C**.

### 4.2 Plugging in a New LLM Provider

1. Implement the `LlmClient` protocol in `src/concplan/core/llm.py` and register
   its provider key in `create_llm_client` and `default_base_url`.
2. Wrap it with `LlmCandidateProvider(client, model_config, system_prompt=..., user_prompt_builder=...)`.
3. Pass distinct providers for `clause_provider`, `contract_provider`,
   `cir_provider`, and `hole_provider` to `run_e2e_pipeline(...)`.
