# ConcPlanVerify v9 Wire Schemas & CLI/MCP Specification

This reference documents the active Python orchestration schemas, exit codes, and CLI/MCP interfaces for **v9 Dual-Track FSM Verification & Agent-First MCP** over `backends/concverify/`.

## 1. JSON Schemas Emitted by Python Orchestration

### `concplan-workflow-state/1` (`state.json` & `run_ledger.jsonl`)
Emitted by `RunLedger` across Track A (`code_first`) and Track B (`plan_first`):
- `state.json` (atomically updated via `os.replace`): `{schema, run_id, track, state, step_id, updated_at, artifacts, visited_hashes, best_score, best_snapshot, attempts, total_wall_ms, total_tokens, config, last_diagnosis}`.
- `run_ledger.jsonl` (append-only): one JSON object per transition `{step_id, timestamp, state, input_hash, verdict, diagnosis_category, next_action, wall_ms, tokens, detail}`.

### `concplan-intent-contract/1` (`intent_contract.json`)
Emitted by Track B Plan Step 1:
- `title`, `summary`, `goals` (`G1..Gn`), `assumptions` (`A1..Ak`), `subtasks` (`T1..Tm`), `scope`, `entities`, and `contract` (containing protocol `properties`, `preserved`, and optional `domain_invariants`).

### `concplan-plan-bundle/2` (`plan_bundle.json`)
Emitted by `create_plan` / `revise_plan` / `approve_plan`:
- Hash-bound (`plan_hash`) bundle containing `intent`, `contract`, `contract_explanation` (including `domain_invariants`), `scir`, `lowered_cir`, `repaired_cir`, `trace_map`, `proof_summary`, `approved`, and `plan_md_path`.

### `concplan-llm-trace/1` (`llm_trace/trace_summary.json`)
Per-call prompt, reasoning, response, usage, and verifier feedback logs.

---

## 2. DiagnosticRouter Failure Classes (12)

| Category | `next_action` |
| :--- | :--- |
| `schema_invalid` | `local_schema_fix` |
| `compile_error` | `local_code_patch` |
| `lock_order_deadlock` | `deterministic_repair` |
| `o1_purity` | `local_hole_patch` |
| `o3_data_guard` | `local_code_patch` |
| `lock_across_await` | `local_code_patch` |
| `toctou_split` | `local_code_patch` |
| `domain_invariant_fail` | `local_code_patch` |
| `protocol_or_refinement_fail` | `local_hole_patch` / `escalate_to_plan` / `protocol_redesign` |
| `soundness_boundary_incomplete` | `boundary_refactor` |
| `state_space_truncated` | `increase_bounds_once` / `halt_unresolved` |
| `solver_unavailable_or_timeout` | `fallback_solver_or_halt` |

---

## 3. CLI Exit Codes (`concplan`)

| Command | Exit `0` | Exit `1` | Exit `2` | Exit `3` |
| :--- | :--- | :--- | :--- | :--- |
| `analyze` | `status == "verified"` | `FAIL` / `INVALID` / `oscillating` | Usage or I/O error | `UNKNOWN` |
| `resume` | `status == "verified"` | `FAIL` | Usage or missing `state.json` | `UNKNOWN` / `waiting_approval` / `needs_plan_reapproval` |
| `plan` / `revise` | `proof_summary.complete == true` | Proof incomplete / failed | Usage or backend error | — |
| `build` / `e2e` | `status == "verified"` | `status == "failed"` | Usage or codegen error | `unknown` / `needs_plan_reapproval` |
| Backend pass-throughs (`check`, `explore`, `verify-refinement`, ...) | `PASS` (`0`) | `FAIL` (`1`) | `ERROR` (`2`) | `UNKNOWN` (`3`) |

---

## 4. MCP Surface (`concplan-mcp`, v0.9.0, 17 Tools)

- **Discovery & Diagnostics (3)**: `concplan_toolchain_status`, `concplan_list_examples`, `concplan_diagnose_report`
- **Contract SSoT (1)**: `concplan_validate_contract`
- **Track A Code-First (2)**: `concplan_analyze_crate`, `concplan_verify_domain`
- **Track B Model (5)**: `concplan_lower_scir`, `concplan_check_model`, `concplan_summarize_modules`, `concplan_explore_model`, `concplan_repair_model`
- **Track B Code (3)**: `concplan_codegen_skeleton`, `concplan_fill_holes`, `concplan_verify_code`
- **Standalone LLM Wrappers (3, optional)**: `concplan_plan`, `concplan_revise_plan`, `concplan_build_plan`
- **Resources (9)** & **Prompts (3)**: `plan_concurrent_rust`, `revise_plan_with_feedback`, `repair_hole_violations`.
