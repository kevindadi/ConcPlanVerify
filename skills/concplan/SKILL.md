---
name: concplan
description: Design, formally verify, and implement concurrent Rust programs using the ConcPlanVerify MCP server (`concplan-mcp`). Use whenever the user asks to design, verify, debug, or implement concurrent Rust code (Mutex, RwLock, Condvar, Semaphore, Channel, Barrier, Atomic, multi-threaded protocols) or asks for Verified Plan Mode / SCIR / UniPN model checking / Safe Rust Anchor codegen and O1/O2/O3 verification.
---

# ConcPlanVerify Workflow Skill

Use this skill together with the **`concplan`** MCP server (`concplan-mcp`).

**Core principle:** You (the host coding agent) act as the reasoning and synthesis engine; `concplan-mcp` provides deterministic, zero-API-key formal verification powered by the unified Rust workspace **`backends/concverify/`** (`concverify` + `concverify-mir` + optional Z3/cvc5 SMT solver) and `#![forbid(unsafe_code)]` skeleton generation. Prefer the deterministic MCP tools directly rather than calling internal LLM wrapper tools (`concplan_plan` / `concplan_build_plan`), unless the user explicitly asks to invoke ConcPlanVerify's standalone LLM pipeline.

## Step 0: Preflight Check

1. Call `concplan_toolchain_status` first.
   - `concverify.available` MUST be `true` to run contract validation, model checking, repair, and codegen.
   - `concverify_mir.available` enables MIR extraction (`concplan_analyze_crate` and `O2` MIR stuttering refinement during `concplan_verify_code`).
   - `smt_solver.available` (Z3 or cvc5) enables `concplan_verify_domain` affine/domain invariant proofs.
2. When you need schema or authoring guidance, read the bundled MCP resources on demand (`concplan://docs/refinement-spec`, `concplan://prompts/plan-intent-contract`, `concplan://prompts/scir-generation`, `concplan://prompts/anchor-rust-synthesis`, `concplan://prompts/hole-repair`).

## Phase 1: Verified Plan Mode (Design & Prove Before Writing Rust)

Never jump directly into writing concurrent Rust before proving the synchronization protocol at the model level.

1. **Clarify Intent & Contract (`G1..Gn`, `A1..Ak`, `T1..Tm`)**
   - Extract verifiable concurrency goals (`G1..Gn`), explicit engineering assumptions (`A1..Ak` for queue bounds, lock flavors, worker counts, and contention rules), and ordered subtasks (`T1` domain types, `T2..Tm` concurrent roles/coordinator).
   - Author a formal ConcIR `contract` JSON covering deadlock freedom, reachability/liveness (`always_reachable`), and non-vacuous action/completion obligations (`before_completion`, `action_sequence`, `channel_delivery`) so trivial/empty workers cannot vacuously pass.
   - Call **`concplan_validate_contract`** with `enforce_non_vacuous: true`. Fix any sanity or vacuity errors before modeling.

2. **Synthesize & Exhaustively Verify SCIR (Loop A)**
   - Author a structured `SCIR` JSON implementing the synchronization protocol and declaring `TypeHole` / `SeqHole` boundaries for sequential business logic.
   - Run in order:
     1. **`concplan_lower_scir`** — lowers SCIR to flat CIR and emits `trace_map`.
     2. **`concplan_check_model`** — validates syntax, scope, lock protection, and backend support.
     3. **`concplan_summarize_modules`** — checks cross-module lock-order cycles.
     4. **`concplan_explore_model`** — runs `UniPN` state-space exploration with conservative POR and temporal obligation checks.
   - **Failure & repair discipline:**
     - On a lock-order deadlock, call **`concplan_repair_model`** (`strategy: "c"`) first to attempt deterministic zero-token lock-order repair.
     - On any other failure, inspect the `TraceMap`-folded `causal_trace` and fix the SCIR design.
     - **Never weaken requirements** (never drop mandatory goals, reduce worker counts below spec, or downgrade `AG EF` to `EF`) just to obtain `PASS`. If goals conflict, explain the infeasibility to the user.
     - **Never treat `UNKNOWN` as `PASS`:** bounded truncation (`complete: false`) means the property is unproved; simplify/bound cleanly or state the limit transparently.

3. **Human Review Gate (`plan.md`)**
   - Once `concplan_explore_model` returns `PASS` with `complete: true`, present a concise blueprint summarizing goals (`G1..Gn`), explicit assumptions (`A1..Ak`), a Mermaid architecture/sync diagram, subtask plan (`T1..Tm`), and formal proof status.
   - **Wait for explicit user approval** before generating Rust code (unless the user explicitly asked for an unattended one-shot build).

## Phase 2: Stepwise Safe Rust Implementation (O1 + O3 + O2)

1. **Generate Anchor Safe Rust Skeleton**
   - Call **`concplan_codegen_skeleton`** (`mode: "anchor"`) on the verified CIR.
   - This emits `#![forbid(unsafe_code)]` Rust with cohesive `Guarded_<lock>` structs, `MpscChannel<T>`, `CountingSemaphore`, `TypeHole` definitions in `src/domain.rs`, and `/* @fn_begin(...) */` anchors.

2. **Fill Holes Stepwise (`T1` Domain Types -> `T2..Tm` Roles)**
   - Implement `type_fills` (`src/domain.rs`) and sequential hole bodies `fills` via **`concplan_fill_holes`**.
   - **Strict purity rules:**
     - Never modify code outside hole/anchor markers.
     - Never introduce undeclared concurrency primitives (`Mutex`, `RwLock`, `Condvar`, `thread::spawn`, channels, `unsafe`) inside sequential holes.

3. **Verify Implementation & Repair Locally (Loop B / Loop C)**
   - Call **`concplan_verify_code`** with the skeleton dir, filled dir, verified CIR, and contract.
   - Verify all active gates:
     - **O1 (`ast_purity`)**: skeleton integrity & hole purity.
     - **O3 (`o3_data_guard`)**: guarded shared-field read/write polarity.
     - **O2 (`spn_mir`)**: MIR Petri-net extraction & stuttering refinement ($N_{\text{code}} \sqsubseteq_{\text{sync}} N_{\text{mir}}$).
   - **Loop B (local repair):** Fix only the hole IDs attributed in `violations` using `concplan_fill_holes`, then re-run `concplan_verify_code`.
   - **Loop C (architectural escalation):** If fixing a violation requires changing locks, channels, or synchronization ordering, do NOT hack the Rust skeleton — return to Phase 1, update SCIR, re-verify with `concplan_explore_model`, and re-confirm the updated plan with the user.

## Deterministic MCP Tool Map (Zero Extra API Key)

| Stage | MCP Tools |
| :--- | :--- |
| Discovery | `concplan_toolchain_status`, `concplan_list_examples` |
| Contract SSoT | `concplan_validate_contract` |
| Model Verification & Repair | `concplan_lower_scir`, `concplan_check_model`, `concplan_summarize_modules`, `concplan_explore_model`, `concplan_repair_model` |
| Rust Crate & Domain SMT Verification | `concplan_analyze_crate`, `concplan_verify_domain` |
| Safe Rust Codegen & Verification | `concplan_codegen_skeleton`, `concplan_fill_holes`, `concplan_verify_code` |
| Legacy Placeholders *(retired in unified concverify)* | `concplan_check_req`, `concplan_verify_design`, `concplan_export_cvn` |
| Standalone Sub-LLM Orchestration *(optional)* | `concplan_plan`, `concplan_revise_plan`, `concplan_build_plan` |

## Existing Rust crates and business invariants

Use `concplan_analyze_crate` on a trusted local `crate_dir`. Cargo runs offline and can execute build scripts. Supply an optional `codegen_map` path for Anchor hole attribution and a `contract` for protocol and domain checks. Inspect MIR facts, guard spans, lock cycles and the soundness boundary. The default checks cover deadlock, partial deadlock, lost wakeups, double locking and resource leaks.

Use `concplan_verify_domain` with `sync_ir` and a `contract` containing `domain_invariants`. Both inputs accept JSON objects or file paths. Choose `auto`, `z3` or `cvc5` for `solver`. Inspect each exit, variable assignment and saved SMT query relative to the reported workdir. Treat UNKNOWN and incomplete reports as unresolved. Keep the existing verification gates enabled during migration.
