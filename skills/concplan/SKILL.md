---
name: concplan
description: Design, formally verify, and repair concurrent Rust programs using the ConcPlanVerify v9 MCP server (`concplan-mcp`). Supports BOTH Track A (Code-First verification & repair of existing/agent-authored Rust crates with protocol + SMT domain invariants) and Track B (Plan-First greenfield Verified Plan Mode -> Anchor Safe Rust codegen -> unified MIR + SMT refinement).
---

# ConcPlanVerify v9 Dual-Track Agent Skill

Use this skill together with the **`concplan`** MCP server (`concplan-mcp`).

**Core principle:** You (the host coding agent) perform all reasoning, design, and Rust editing; `concplan-mcp` provides deterministic, **zero-API-key** formal verification backed by **`backends/concverify/`** (`concverify` + `concverify-mir` + Z3/cvc5). Every verification tool returns a structured **`diagnosis`** (`category`, `next_action`, `spans`, `counterexamples`) and compact **`prompt_feedback`**. Prefer the deterministic tools directly over the optional standalone LLM wrappers (`concplan_plan` / `concplan_revise_plan` / `concplan_build_plan`).

## Step 0: Preflight Check

1. Call **`concplan_toolchain_status`**.
   - `concverify.available == true` enables contract SSoT, model checking, lock-order repair, and Anchor codegen.
   - `concverify_mir.available == true` enables MIR extraction (`concplan_analyze_crate` and unified `concplan_verify_code`).
   - `smt_solver.available == true` (Z3 or cvc5) enables inductive + `InitState` domain invariant proofs.
2. Choose the right track:
   - **Track A (Code-First)**: The user already has a Rust crate (or you just wrote/modified Rust concurrency code) and wants formal deadlock/guard/TOCTOU/async/domain-invariant verification and repair.
   - **Track B (Plan-First)**: Greenfield concurrent protocol design where synchronization should be proved at the SCIR model level before writing Rust.

---

## Track A: Code-First Verify & Iterative Repair (Existing / Agent-Authored Rust)

1. **Author or Validate Optional Contract**
   - If verifying business invariants (e.g. transfer conservation, pool bounds `0 <= active <= cap`, monotonic counters, guarded predicates), validate the contract first with **`concplan_validate_contract`** (supports both `properties` and `domain_invariants`).
2. **Analyze Crate Offline**
   - Call **`concplan_analyze_crate`** with `crate_dir`, optional `contract`, `solver: "auto"`, and `require_init: true` when the crate instantiates its own `Mutex::new(...)` / `RwLock::new(...)` constructors.
   - For re-checking a saved `sync_ir.json` against a new domain contract without recompiling, call **`concplan_verify_domain`**.
3. **Follow Exact Triage Routing (`diagnosis.category` -> `next_action`)**
   - `compile_error` -> `local_code_patch`: fix the attributed rustc spans/symbols.
   - `lock_order_deadlock` -> `deterministic_repair`: fix the global lock acquisition order (or run `concplan_repair_model` on the protocol model).
   - `o3_data_guard` -> `local_code_patch`: hold the cited `required_lock` before reading/writing `field` at `span`.
   - `lock_across_await` -> `local_code_patch`: drop the cited `held_guard_type` before `.await` at `yield_span`.
   - `toctou_split` -> `local_code_patch`: fuse read-check-write under a single lock guard instead of dropping and reacquiring around `carried_var`.
   - `domain_invariant_fail` -> `local_code_patch`: inspect `exit` and Z3 counterexample `model`:
     - `UnwindExit`: guard bounds or use `checked_add`/`checked_sub`/`saturating_*` before mutating fields so panics cannot leave partial updates.
     - `EarlyReturnErr`: run fallible `?` / validation checks BEFORE mutating guarded state.
     - `Init`: fix `Mutex::new(...)` / `RwLock::new(...)` constructor values so the base case satisfies the invariant.
     - `DropExit` / `Normal`: restore the invariant before releasing the guard.
   - `soundness_boundary_incomplete` -> `boundary_refactor`: remove `unsafe`/raw pointers, dynamic lock collections (`Vec<Arc<Mutex<_>>>`), or unmodeled ops cited in `soundness_boundary`. **NEVER treat `UNKNOWN` as `PASS`.**
   - `solver_unavailable_or_timeout` -> `fallback_solver_or_halt`: retry once with `solver: "cvc5"` (if available), otherwise report `UNKNOWN` transparently.
4. **Anti-Degeneration Rules**
   - Never drop or weaken a protocol property or `domain_invariant` to force `PASS`.
   - Never repeat a previously rejected patch (`A -> B -> A` oscillation).
   - Re-run `concplan_analyze_crate` until `verdict == "PASS"` and `complete == true`.

---

## Track B: Plan-First Constructive Refinement (Greenfield Protocols)

1. **Intent & Contract (`concplan_validate_contract`)**
   - Extract verifiable goals (`G1..Gn`), explicit defaults/assumptions (`A1..Ak`), subtasks (`T1` domain types, `T2..Tm` concurrent roles), and a formal contract with protocol `properties` + optional `domain_invariants`.
   - Validate via **`concplan_validate_contract`** (`enforce_non_vacuous: true`).
2. **SCIR Synthesis & Exhaustive Proof (Loop A)**
   - Run **`concplan_lower_scir`** -> **`concplan_check_model`** -> **`concplan_summarize_modules`** -> **`concplan_explore_model`**.
   - On `lock_order_deadlock`, ALWAYS call **`concplan_repair_model`** first (zero-token deterministic repair).
   - On `state_space_truncated`, increase search bounds at most once; never weaken the contract.
3. **Human Review Gate (`plan.md`)**
   - Present the verified `plan.md` (goals, assumptions, Mermaid diagrams, subtasks, contract & domain invariant explanations, proof counts) and **wait for explicit user approval** before generating Rust.
4. **Anchor Safe Rust Codegen & Unified Verification (Loop B / Loop C)**
   - Call **`concplan_codegen_skeleton`** (emits `#![forbid(unsafe_code)]` Anchor Rust with `Guarded_<lock>`, `TypeHole`, `FnHole`).
   - Fill `T1` (`src/domain.rs`) then `T2..Tm` via **`concplan_fill_holes`**.
   - Call **`concplan_verify_code`** (runs `AstHolePurity` O1 + `O3DataGuard` + unified MIR stuttering refinement O2 + `domain_invariants` SMT with optional `require_init: true`).
   - Route violations via `diagnosis.next_action`:
     - `local_hole_patch` / `local_code_patch` (Loop B): patch only the attributed hole(s) and re-verify.
     - `escalate_to_plan` (Loop C): never hack locks outside the Anchor protocol — return to Track B Step 2, update SCIR, re-verify, and re-confirm with the user.

---

## Deterministic MCP Tool Map (17 Tools, Zero Legacy Placeholders)

| Category | MCP Tools |
| :--- | :--- |
| Discovery & Triage | `concplan_toolchain_status`, `concplan_list_examples`, `concplan_diagnose_report` |
| Contract SSoT | `concplan_validate_contract` |
| Track A (Code-First, Zero API Key) | `concplan_analyze_crate`, `concplan_verify_domain` |
| Track B Model (Zero API Key) | `concplan_lower_scir`, `concplan_check_model`, `concplan_summarize_modules`, `concplan_explore_model`, `concplan_repair_model` |
| Track B Code (Zero API Key) | `concplan_codegen_skeleton`, `concplan_fill_holes`, `concplan_verify_code` |
| Standalone LLM Wrappers *(optional)* | `concplan_plan`, `concplan_revise_plan`, `concplan_build_plan` |
