# ConcPlanVerify v8 Wire Schemas & CLI/MCP Specification

This reference documents the active Python orchestration schemas, exit codes, and CLI/MCP interfaces used by **v8 Task-Decomposed Verified Plan Mode & Stepwise Refinement** alongside the unified `concverify` / `concverify-mir` Rust backend (`backends/concverify/`).

## 1. JSON Schemas Emitted by Python Orchestration

### `concplan-intent-contract/1` (`intent_contract.json`)

Emitted by Plan Step 1 (`plan_intent_contract.md` -> `IntentContract`):

- `title` (`string`): Short snake_case design identifier.
- `summary` (`string`): Concise architectural summary.
- `goals` (`list[GoalItem]`): `{id: "G1", category: "safety|liveness|reachability|sequential_scope", verifiable: bool, description: string}`.
- `assumptions` (`list[AssumptionItem]`): `{id: "A1", dimension: string, assumption: string, rationale: string, override_hint: string}`.
- `subtasks` (`list[SubtaskSpec]`): `{id: "T1", name: string, kind: "domain_types|concurrent_role|coordinator", title: string, module: string, target_types: [string], target_functions: [string], reads_resources: [string], writes_resources: [string], intra_task_logic: string, inter_task_protocol: string, goals: [string]}`.
- `scope` (`ScopeSpec`): `{verified_concurrency: [string], deferred_sequential: [{name, kind, description}]}`.
- `entities` (`GroundedEntities`): `{roles: [string], resources: [string], resource_specs: [...], domain_types: [...]}`.
- `contract` (`dict`): Validated CTL/LTL/safety/health ConcIR contract JSON.

### `concplan-e2e-result/1` (`e2e_result.json`) & `concir-traceability-manifest/1`

Emitted by `build_approved_plan` and `run_e2e_pipeline`:

- `E2EResult.subtask_reports` / `manifest.subtask_refinement` (`list[dict]`): Per-subtask stepwise refinement outcomes (`{subtask_id, title, kind, hole_ids, status, rounds_used, checks}`), alongside global `static_report`, `hole_rounds`, and `escalations`.
- Stepwise mode (`taskwise=True`) is enabled by default whenever an LLM provider handles hole synthesis (disable via CLI `--monolithic-fill` or `taskwise=False`).

### `concplan-plan-bundle/1` (`plan_bundle.json`)

Emitted by `create_plan` / `revise_plan` / `approve_plan`:

- `schema`: `"concplan-plan-bundle/1"`
- `title`, `nl_spec`, `approved` (`bool`), `plan_hash` (canonical SHA-256 of `{contract, scir}`), `revision_history` (`list[str]`)
- `intent` (`concplan-intent-contract/1`), `contract`, `contract_explanation`
- `scir`, `lowered_cir`, `trace_map`, `proof_summary` (`ProofSummary`)
- `out_dir`, `llm_trace_dir`, `plan_md_path`

### `concplan-llm-trace/1` (`llm_trace/trace_summary.json`)

Emitted by `LlmTraceRecorder` in both Plan directories (`<plan_dir>/llm_trace/`) and Build directories (`<build_dir>/llm_trace/`):

- `schema`: `"concplan-llm-trace/1"`
- `total_calls`, `total_input_tokens`, `total_output_tokens`, `total_wall_ms`
- `calls`: summary array linking to per-call `call_NNN_<stage>_attemptM.json` and `.md` files containing full system/user prompts, optional `reasoning_content`, response text, token counts, and `verifier_status` / `verifier_feedback`.

### `concir-examples-summary/2` (`concplan list-examples`)

- `schema`: `"concir-examples-summary/2"`
- `total` (`int`), `examples` (`list[{example_id, has_spec_md, spec_md_path, metadata, directory}]`).
- Every directory under `examples/<name>/` contains solely `spec.md`.

---

## 2. CLI Exit Codes (`concplan`)

| Command | Exit `0` | Exit `1` | Exit `2` | Exit `3` |
| :--- | :--- | :--- | :--- | :--- |
| `plan` / `revise` | `proof_summary.complete == true` | Proof incomplete / failed | Invalid arguments, file error, or backend tool error | — |
| `build` / `e2e` | `status == "verified"` | `status == "failed"` (unapproved, hash mismatch, verification fail) | Invalid arguments or backend/codegen error | `status in ("unknown", "needs_plan_reapproval")` |
| `list-examples` / `mcp --list-tools` | Success | — | Error | — |
| Backend pass-throughs (`check`, `explore`, `lower`, ...) | Semantic pass (`exit_code == 0`) | Semantic fail / counterexample (`exit_code == 1`) | Usage / schema / backend error | Bounded `UNKNOWN` (`exit_code == 3`) |

---

## 3. MCP Surface (`concplan-mcp`, v0.8.0)

- **Tools (19):**
  - Plan Mode: `concplan_plan`, `concplan_revise_plan`, `concplan_build_plan`
  - Discovery & Validation: `concplan_toolchain_status`, `concplan_list_examples`, `concplan_validate_contract`
  - Model Verification: `concplan_lower_scir`, `concplan_check_model`, `concplan_summarize_modules`, `concplan_explore_model`, `concplan_check_req`, `concplan_verify_design`, `concplan_repair_model`, `concplan_export_cvn`
  - Codegen & Static/MIR Verification: `concplan_codegen_skeleton`, `concplan_fill_holes`, `concplan_verify_code`, `concplan_analyze_crate`, `concplan_verify_domain`
- **Resources (9):** `concplan://docs/{readme,architecture,refinement-spec}`, `concplan://prompts/{plan-intent-contract,scir-generation,plan-scir-repair,plan-blueprint-md,anchor-rust-synthesis,hole-repair}`
- **Prompts (3):** `plan_concurrent_rust`, `revise_plan_with_feedback`, `repair_hole_violations`

## Unified verification

The 19 MCP tools include `concplan_analyze_crate` and `concplan_verify_domain` from `backends/concverify/`. Pass --codegen-map to extract-mir and verify-refinement for Anchor field binding. Refinement checks implementation properties and static facts before comparing observable synchronization labels. Invariant scope filters functions, locks and structs. An unmatched invariant produces UNKNOWN.
