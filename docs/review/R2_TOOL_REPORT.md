# ConcPlanVerify Round-2 (R2) Tool Hardening & Evidence Report

**Repository:** `E:\local-repos\ConcPlanVerify` (`HEAD` `fc514d55724bd92134182fa7b0599ff6a0e3c3b1`)
**Submodules:**
- `backends/concir` (`HEAD` `ae975e8c99b333e68189dd5b3f739053e670f265`, built with `rustc 1.100.1` `stable`)
- `backends/spn` (`HEAD` `3045ae08b426e6bf5aaed34abd34b3f612849ef2`, built with `rustc 1.102.0-nightly (2026-11-24)` `nightly-2026-11-25`)
- `backends/unipn` (`HEAD` `448e1525bac87e069581f1831d7c5317b1e7bb10`)

**Released Backend Binaries Verified & Used:**
- `backends/concir/target/release/concir-backend.exe` — SHA-256 `35b16c7cc2c95c5ee8f9a6073d4b1f96246f07cab3cc1dfde32902b746dcbf02`
- `backends/spn/target/release/spn.exe` — SHA-256 `466c724985449dfafa253d349784ae852d9366c6449853b04d5a9973d7cae0da`

**Scope & Hard Boundaries Observed:**
- All R1 fixes and submission-version (`v8`) reproducibility preserved.
- Strictly offline execution (`CONCPLAN_RUN_LIVE_LLM_TESTS` unset, `0` live/paid LLM API calls).
- Zero modifications to paper files (`E:\PaperRepo\papers\ConcPlanVerify`), `docs/review/R1_TOOL_REPORT.md`, `docs/review/r1_evidence/`, or `backends/third_party/{lockbud,miri}`.

---

## 1. Counterexample Reproduction -> Regression Tests -> Verified Fixes (P0-1 .. P0-4)

All reviewer counterexamples were first reproduced on the unmodified R1 baseline via `ConcPlanVerify-R2-Probes.py --native` (`concir-backend.exe` pre-R2 SHA-256 `69aaba316fe3b0a0e632c7b68fc21ef868b71ad61c71450e`), encoded into four dedicated regression suites under `tests/test_r2_*.py` (13/14 failing before fixes), and re-verified after fixes (`docs/review/r2_evidence/r2_postfix_probes.txt`).

| ID | Category | Provenance | Pre-R2 Probe Behavior | Post-R2 Fix Behavior | Regression Test |
|---|---|---|---|---|---|
| `R2-CE-01` | P0-1 (`diff`) | `[PROVENANCE: constructed_graph]` | `AG_EF_to_EF` returned `True []` | `False ['modified_contract_properties=p_live']` | `tests/test_r2_requirement_and_bundle.py::test_diff_catches_all_seven_probe_mutations_while_allowing_equivalent_rewrites` |
| `R2-CE-02` | P0-1 (`diff`) | `[PROVENANCE: constructed_graph]` | `remove-preserved` returned `True []` | `False ['removed_or_weakened_preserved=1']` | `tests/test_r2_requirement_and_bundle.py::test_diff_catches_all_seven_probe_mutations_while_allowing_equivalent_rewrites` |
| `R2-CE-03` | P0-1 (`diff`) | `[PROVENANCE: constructed_graph]` | `remove-mapping` returned `True []` | `False ['broken_requirement_mappings=G2']` | `tests/test_r2_requirement_and_bundle.py::test_diff_catches_all_seven_probe_mutations_while_allowing_equivalent_rewrites` |
| `R2-CE-04` | P0-1 (`diff`) | `[PROVENANCE: constructed_graph]` | `weaken-source` returned `True []` | `False ['weakened_mandatory_goals=1']` | `tests/test_r2_requirement_and_bundle.py::test_diff_catches_all_seven_probe_mutations_while_allowing_equivalent_rewrites` |
| `R2-CE-05` | P0-1 (`diff`) | `[PROVENANCE: constructed_graph]` | `change-req` returned `True []` | `False ['broken_requirement_mappings=G2']` | `tests/test_r2_requirement_and_bundle.py::test_diff_catches_all_seven_probe_mutations_while_allowing_equivalent_rewrites` |
| `R2-CE-06` | P0-1 (`diff`) | `[PROVENANCE: constructed_graph]` | `reduce-bounds` (`max_threads=1`) returned `True []` | `False ['bound_conflicts=max_threads']` | `tests/test_r2_requirement_and_bundle.py::test_diff_catches_all_seven_probe_mutations_while_allowing_equivalent_rewrites` |
| `R2-CE-07` | P0-1 (`diff`) | `[PROVENANCE: constructed_graph]` | `change-owner` returned `True []` | `False ['modified_contract_properties=p_live']` | `tests/test_r2_requirement_and_bundle.py::test_diff_catches_all_seven_probe_mutations_while_allowing_equivalent_rewrites` |
| `R2-CE-08` | P0-1 (`bundle`) | `[PROVENANCE: constructed_graph]` | Consecutive 2-round backtrack dropped prior approval baseline; `plan.md` edit left `plan_hash` matching `True` | `authorized_intent` stays pinned; `unattended=True` rejects weakening; `plan.md` edit invalidates `plan_hash` (`False`) and blocks `build_approved_plan` before codegen | `tests/test_r2_requirement_and_bundle.py::test_consecutive_two_round_backtrack_keeps_authorized_baseline_and_unattended_rejects`, `test_editing_plan_md_invalidates_hash_and_blocks_build_before_codegen` |
| `R2-CE-09` | P0-1 (`migration`) | `[PROVENANCE: real_backend]` | `migrate_legacy_plan_bundle` allowed immediate `approve_plan` without backend re-verification (`True`) | Strips approvals/`lowered_cir`/`proof_summary`, sets `needs_reverification=True`, blocks `approve_plan` & `build_approved_plan` until `reverify_plan_bundle` passes on real `concir-backend` | `tests/test_r2_requirement_and_bundle.py::test_legacy_migration_invalidates_proof_and_requires_real_reverification_before_approve_and_build` |
| `R2-CE-10` | P0-2 (`impl_net`) | `[PROVENANCE: constructed_graph]` | `holds_all(main::w1, [a,b])` on split locks returned `impl pass`; `never_holds_all` returned `impl fail` | `holds_all` returns `impl fail` (`preserved_goals: fail`), `never_holds_all` returns `impl pass`; explicit multi-instance `lock_holders` also prevents false join across same-function instances | `tests/test_r2_impl_refinement.py::test_constructed_graphs_per_instance_attribution_truncation_missing_fields_and_initial_states` |
| `R2-CE-11` | P0-2 (`impl_net`) | `[PROVENANCE: constructed_graph]` | `truncated` net with unwitnessed `Reachable` goal falsely reported `impl fail` (`missing_preserved_goal`) | Reports `impl unknown` (`preserved_goals: unknown`, zero `missing_preserved_goal` violations) | `tests/test_r2_impl_refinement.py::test_constructed_graphs_per_instance_attribution_truncation_missing_fields_and_initial_states` |
| `R2-CE-12` | P0-2 (`impl_net`) | `[PROVENANCE: constructed_graph]` | `no_evidence` (omitted `held_locks` / `lock_holders`) reported `impl pass`; `unattr_net` without `fn_def_path` mis-attributed global locks | Both return `impl unknown` (`preserved_goals: unknown`) | `tests/test_r2_impl_refinement.py::test_constructed_graphs_per_instance_attribution_truncation_missing_fields_and_initial_states` |
| `R2-CE-13` | P0-2 (`impl_net`) | `[PROVENANCE: constructed_graph]` | `missing_initial` returned `impl pass`; `double_initial` silently overwrote initial state and returned `weak_simulation: fail` | Both return `impl invalid` (`impl_net_valid: false`, `invalid_impl_net`) | `tests/test_r2_impl_refinement.py::test_constructed_graphs_per_instance_attribution_truncation_missing_fields_and_initial_states` |
| `R2-CE-14` | P0-2 (`spn_real`) | `[PROVENANCE: real_extraction]` | `spn.exe` emitted only global `held_locks` without per-function `lock_holders` | `spn.exe` emits per-state `lock_holders`, `lock_attribution_complete`, and MIR field hints; end-to-end Rust joint -> `pass`/`fail`, split -> `fail`/`pass`, early release -> `fail`/`pass` | `tests/test_r2_impl_refinement.py::test_real_rust_spn_to_mir_refinement_joint_vs_split_and_early_release` |
| `R2-CE-15` | P0-2 (`agg`) | `[PROVENANCE: unit_test]` | `aggregate_statuses([])` or `['pass', 'not_run']` / `['unknown_status']` defaulted to `'pass'` | Returns `'unknown'`; returns `'pass'` only when non-empty and all entries are `'pass'` | `tests/test_r2_impl_refinement.py::test_aggregate_statuses_never_defaults_empty_or_unknown_enum_to_pass` |
| `R2-CE-16` | P0-3 (`dynamic`) | `[PROVENANCE: mock_collector]` | `empty`, `only_timeout`, `only_missing` reported `verified pass`; `parse_or_tool_error` ignored | Returns `unknown` / `insufficient_evidence` / `incomplete` / `error` / `fail` (`passed=False`), sets `bounded_finite_traces_only=True` | `tests/test_r2_dynamic_conformance.py::test_mock_collector_empty_timeout_missing_corrupt_partial_and_violation_cannot_pass` |
| `R2-CE-17` | P0-3 (`dynamic`) | `[PROVENANCE: real_native_execution]` | `native_runs=0, run_dynamic_conform=True` reported `verified pass` | `native_runs=2` -> `verified pass` (`bounded_finite_traces_only=True`); `native_runs=0` -> `failed invalid_config` | `tests/test_r2_dynamic_conformance.py::test_native_real_mechanical_two_runs_pass_while_zero_runs_rejected` |
| `R2-CE-18` | P0-4 (`matrix`) | `[PROVENANCE: offline_fixture]` | `empty`, `singleton`, `duplicate`, `contract_sha256` mismatch, incomplete manifest returned `fair=True` | All return `comparable=False` / `manifest_complete=False` with explicit error diagnostics | `tests/test_r2_matrix_and_eval.py::test_fairness_rejects_empty_singleton_duplicate_missing_manifest_and_contract_mismatch` |
| `R2-CE-19` | P0-4 (`importer`) | `[PROVENANCE: offline_fixture]` | Wrong `task_id` and empty `status='completed'` artifact imported silently | Both raise `ValueError` | `tests/test_r2_matrix_and_eval.py::test_importer_rejects_wrong_task_and_empty_completed_artifact` |
| `R2-CE-20` | P0-4 (`bootstrap`) | `[PROVENANCE: offline_fixture]` | `not_executed` (`None`) coerced to `0.0`, producing `n=1, delta=1.0, ci95=[1.0, 1.0], excludes_zero=True` | `n_valid_pairs=0` -> `estimable=False, mean_delta=None`; `n_valid_pairs=1` -> descriptive `mean_delta` only (`ci95=None, excludes_zero=False, inferential_valid=False`) | `tests/test_r2_matrix_and_eval.py::test_cluster_bootstrap_excludes_unexecuted_and_separates_single_task_descriptive_from_inference` |

---

## 2. Architecture & Component Changes (P0 & P1)

### P0-1 — Typed Requirement Diff, PlanBundle v2 Provenance & Admission Gates
- `src/concplan/planning/diff.py`: Canonical structural tree comparison for temporal properties (`kind`, `goal`/`invariant`/`bad`, `non_vacuous`, `req`), preserved specs, `requirement_mappings`, mandatory `goals` & `source_clauses`, `assumptions` (distinguishing tightening `verification_bound` limits such as `max_threads=1` from search/exploration budget adjustments), duplicate property ID rejection, and dangling mapping checks.
- `src/concplan/planning/models.py`: Expanded `compute_bundle_hash` to bind `plan_schema_version`, `nl_spec`, normalized `plan_md`, `intent`, `contract`, `scir`, `lowered_cir`, `repaired_cir`, `trace_map`, `verification_config`, and `proof_summary`. Added `needs_reverification`, `approval_source`, `approved_by`, `task_identity_id`, `previous_plan_hash`, `authorized_intent`, `verification_config`, `migration_source`. Updated `migrate_legacy_plan_bundle` to strip legacy approval/`lowered_cir`/`proof_summary` and require `reverify_plan_bundle`.
- `src/concplan/planning/workflow.py`, `src/concplan/planning/__init__.py`, `src/concplan/pipeline/e2e.py`, `src/concplan/cli/commands.py`, `src/concplan/mcp/handlers_model.py`: Pinned backtrack baseline to `authorized_intent` across consecutive revisions, added `unattended=True` weakening guard, added real-backend `reverify_plan_bundle(...)`, blocked unverified/unreverified/mismatched bundles in `approve_plan` and `build_approved_plan` before codegen.

### P0-2 — Per-Instance Lock Attribution & Sound Implementation Verification
- `backends/spn/src/report/concir_net.rs`: Added `compute_state_lock_holders` propagating `fn_def_path -> held_locks` along `sg.edges`, emitting `lock_holders` on every state and top-level `lock_attribution_complete` (flagging `false` on unattributed transitions, path conflicts, marking mismatches, or multi-instance active control tokens), plus `place_field_hints` fallback when `--codegen-map` is absent.
- `backends/concir/crates/concir-verify/src/refinement/mir.rs`: Added `ImplLockHolder`, `Option<Vec<String>>` `held_locks`, `lock_holders`, `lock_attribution_complete`, `verification_scope` metadata on `RefinementReport`, strict duplicate ID / single-initial-state validation in `validate_impl_net`, `resolve_state_lock_holders`, sound missing-evidence (`None` -> `unknown`) & per-instance `HoldsAll`/`NeverHoldsAll` semantics, crate-qualified function matching, and truncated `Reachable` -> `unknown` without false `missing_preserved_goal`.
- `src/concplan/code_verify/verifier.py`: Hardened `aggregate_statuses` to treat empty lists, `not_run`, `skipped`, `invalid`, and unrecognized status values as non-passing (`unknown` or explicit failure).

### P0-3 — Dynamic Conformance Zero-Evidence & Partial-Evidence Gate
- `src/concplan/code_verify/dynamic.py`, `src/concplan/pipeline/e2e.py`, `src/concplan/pipeline/manifest.py`, `src/concplan/mcp/handlers_code.py`: Added `verdict`, `passed`, `traces_planned`, `traces_attempted`, `parse_or_tool_error`, `bounded_finite_traces_only=True`; rejected zero planned runs (`invalid_config`), empty traces, timeouts, missing traces, parse errors, and partial runs from ever reporting `"verified"` / `"pass"`.

### P0-4 & P1 — Fair Evaluation Matrix, Clause-Level Scoring, Offline Runner, Common Rust Evaluator & Differential/POR Tests
- `src/concplan/eval/experiment_matrix.py`: Tightened `validate_matrix_fairness` (manifest completeness, duplicate cell rejection, `>= 2` arms, `contract_sha256`/version consistency), `import_external_agent_artifact` (`task_id` & non-empty artifact gate), and `paired_task_cluster_bootstrap` (`None`/`not_executed` exclusion, unestimable `n=0`, descriptive-only `n=1`, inferential CI `n>=2`).
- `src/concplan/eval/frozen_evaluator.py`: Added `FrozenEvaluator.compute_clause_scores` computing clause-level `rc` and `rf` with statuses `{pass, fail, unmapped, unknown, unsupported, error, unwitnessed_bounded}` (and `None` for empty clause sets).
- `src/concplan/eval/rust_clause_evaluator.py`: Added standalone arm- and acceptance-invariant common Rust crate evaluator backed by real `spn.exe` + `concir-backend.exe verify-refinement`.
- `src/concplan/eval/offline_runner.py`: Added offline control-flow matrix runner covering `A0_direct_gen`, `A5_v8_full`, `A6_v8_no_explore`, `A7_v8_no_req_preservation`, and `A8_v8_no_localization` against real `concir-backend.exe`.
- `backends/concir/crates/concir-verify/tests/differential_and_temporal.rs`: Added `r2_p1_differential_condvar_semaphore_channel_atomic_and_multiphase_por` verifying 4-way (`Interpreter` vs `Petri`, `POR on` vs `POR off`) agreement across mutex, condvar, semaphore, bounded channel, atomic ops, and multi-phase local-step POR pruning (`por_effective && por_pruned_transitions > 0`).

---

## 3. Reproducible Evidence & Verification Ledger

All verification & evidence generation can be re-executed offline from repository root via:

```powershell
powershell -ExecutionPolicy Bypass -File scripts/verify_r2_offline.ps1
```

Evidence outputs under `docs/review/r2_evidence/`:
- `docs/review/r2_evidence/test_results.json` — Unified execution ledger across `unipn`, `concir` (release build + workspace tests), `spn` (release build + lib tests), Python `unittest` suite, and R2 evidence export.
- `docs/review/r2_evidence/r2_postfix_probes.txt` — Sanitized post-R2 diagnostic probe output confirming all R2 rejections and positive/negative discriminations.
- `docs/review/r2_evidence/offline_control_flow/offline_control_flow_results.json` — 10-cell offline control-flow matrix (`A0`, `A5`, `A6`, `A7`, `A8` x 2 tasks) with `fairness.comparable=true`, `manifest_complete=true`, and paired bootstrap `boot_a5_vs_a0` (`n_valid_pairs=2, mean_delta=1.0, inferential_valid=true`).
- `docs/review/r2_evidence/rust_clause_eval_demo.json` — Arm-invariant Rust clause evaluation results (`A0_direct_gen` vs `A5_v8_full` identical scores) on real compiled crates (`joint_positive`, `early_release_negative`).
- `docs/review/r2_evidence/offline_matrix_demo/` — Compatibility 10-arm dry-run manifest, results, CSV, and fairness check.
- `docs/review/r2_evidence/versions_and_toolchains.json` — Exact git HEADs, modified files, Rust/Python toolchain versions, and binary SHA-256 digests.
- `docs/review/r2_evidence/patches/{parent_r2.diff, concir_r2.diff, spn_r2.diff}` — Cumulative diffs against R1 baseline HEADs.
- `docs/review/r2_evidence/hygiene_report.json` — Automated hygiene scan (`clean: true`, zero leaked secrets or personal paths).
