# ConcPlanVerify R3 Tool Fix & Verification Report

## 1. Executive Summary & One-Command Offline Verification

All R3 P0 (P0-1 through P0-4) and P1 tool fixes in `E:\local-repos\ConcPlanVerify` (`v8` working tree) are complete, verified offline (`live_llm_calls_made = 0`, `CARGO_NET_OFFLINE=true`, `CONCPLAN_RUN_LIVE_LLM_TESTS=0`), and exported with machine-readable evidence under [`docs/review/r3_evidence/`](file:///E:/local-repos/ConcPlanVerify/docs/review/r3_evidence/).

- **One-Command Offline Verification**:
  ```powershell
  powershell -ExecutionPolicy Bypass -File scripts/verify_r3_offline.ps1
  ```
- **Toolchains & Binaries** ([versions_and_toolchains.json](file:///E:/local-repos/ConcPlanVerify/docs/review/r3_evidence/versions_and_toolchains.json)):
  - Python: `Python 3.14.6`
  - `concir` toolchain: `rustc 1.100.1 (20ddd0171 2026-11-25)` (stable)
  - `spn` toolchain: `rustc 1.102.0-nightly (739adecd4 2026-11-24)`
  - `concir-backend.exe` (`backends/concir/target/release/concir-backend.exe`): rebuilt from R2 baseline SHA-256 `35b16c7cc2c95c5ee8f9a6073d4b1f96246f07cab3cc1dfde32902b746dcbf02` to `d4408240b614e4851ce20d26fbf1ff284933d5408829d9fe761e1067d7a93f8f`
  - `spn.exe` (`backends/spn/target/release/spn.exe`): rebuilt from R2 baseline SHA-256 `466c724985449dfafa253d349784ae852d9366c6449853b04d5a9973d7cae0da` to `5cf4384fe783b9824c65e66b8e261631e1d7521624a77508fb3bb141fb536915`
- **Git Heads**:
  - Parent repo: `fc514d55724bd92134182fa7b0599ff6a0e3c3b1`
  - `backends/concir`: `ae975e8c99b333e68189dd5b3f739053e670f265`
  - `backends/unipn`: `448e1525bac87e069581f1831d7c5317b1e7bb10` (clean)
  - `backends/spn`: `3045ae08b426e6bf5aaed34abd34b3f612849ef2`
- **Test Summary** ([test_results.json](file:///E:/local-repos/ConcPlanVerify/docs/review/r3_evidence/test_results.json)):
  - Rust (`unipn`): `108 passed`, `0 failed`, `0 ignored` across `11` test binaries (`cargo test --offline`)
  - Rust (`concir`): `284 passed`, `0 failed`, `0 ignored` across `51` workspace test binaries (`RUSTUP_TOOLCHAIN=stable cargo build --release --offline && cargo test --workspace --offline`)
  - Rust (`spn`): `199 passed`, `0 failed`, `0 ignored` in lib suite (`RUSTUP_TOOLCHAIN=nightly-2026-11-25 cargo build --release --offline && cargo test --lib --offline`)
  - Python offline `unittest` suite: `168 ran`, `162 passed`, `0 failed`, `0 errors`, `6 skipped`, `0 unrun`
  - Skipped tests (all live network LLM tests gated by `CONCPLAN_RUN_LIVE_LLM_TESTS=0`):
    1. `test_live_deepseek_new_benchmarks_batch_barrier_and_connection_pool` (`example='batch_barrier'`)
    2. `test_live_deepseek_new_benchmarks_batch_barrier_and_connection_pool` (`example='connection_pool'`)
    3. `test_live_deepseek_plan_revise_and_build_account_transfer`
    4. `test_live_deepseek_task_handoff_config_cache_and_visit_counter` (`example='visit_counter'`)
    5. `test_live_deepseek_task_handoff_config_cache_and_visit_counter` (`example='task_handoff'`)
    6. `test_live_deepseek_task_handoff_config_cache_and_visit_counter` (`example='config_cache'`)
- **Hygiene & Boundary Integrity** ([hygiene_report.json](file:///E:/local-repos/ConcPlanVerify/docs/review/r3_evidence/hygiene_report.json)):
  - `clean = true`, `findings = []`, `live_llm_calls_made = 0`
  - `protected_r1_r2_checked_count = 41`, `protected_r1_r2_mismatches = []` (`R1_TOOL_REPORT.md`, `r1_evidence/`, `R2_TOOL_REPORT.md`, `r2_evidence/` byte-identical to R2 baseline SHA-256s)
  - `third_party_dirty = []` (`backends/third_party/{lockbud,miri}` untouched)
  - `paper_repo_dirty = []` (`E:\PaperRepo\papers\ConcPlanVerify` untouched)

---

## 2. Diagnostic Summary Across All 7 Groups & P1

| Group | Item | R2 Actual | R3 Expected & Actual | Inputs & Provenance | Regression Tests | Evidence Artifact (Relative) |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **P0-1 (`vacuity`)** | Non-vacuous task action/completion contracts (`BeforeCompletion`, `ActionSequence`) | Empty-worker stub (`w1`/`w2`/`producer`/`consumer` bodies stripped to `return`) scored `pass` (`rc=1.0, rf=1.0`) under `deadlock_free` + `always_reachable` | Legacy `r2_v1` preserved separately; `r3_v1` adds `BeforeCompletion` (`G3,G4`) and `ActionSequence` (`G3`). Removed-actions, ABBA, early-release, branch-skip, and one-sided send all FAIL (`removed_actions`: `task_lock_order` `rc=1.0, rf=0.5`, `task_channel_handshake` `rc=1.0, rf=0.6667`); 4-way differential test agrees across DFS/BFS/POR/random | Real `concir-backend` BFS product monitors (`por` disabled for `BeforeCompletion`/`ActionSequence`) on offline SCIR variants (`real_concir_explore_on_scripted_scir_variants`) | `test_task_lock_order_rejects_removed_actions_omit_lock_early_release_abba_and_branch_skip`, `test_task_channel_handshake_sequence_and_same_execution_requirements`, `test_r2_legacy_vs_r3_contract_comparison_is_explicitly_versioned`, `differential_before_completion_and_action_sequence_agree_across_engines` | `r3_vacuity_comparison.json` |
| **P0-2 (`scores`)** | Explicit clause->predicate mapping, conjunctive scoring, Rust `obligation_results`, compile failure | Only `req` matched clause PASS when another bound predicate failed (`clause_rf=1`), unmapped clause omitted (`1.0`), string/substring inference masked compile failure (`dl=deadlock_joint`) or `never_holds_all` | Pre-backend strict `build_clause_predicate_map`, conjunctive `G1` (`PASS`+`FAIL` -> `rc=1.0, rf=0.0`), 2/3 unmapped (`rc=0.6667, rf=0.6667`), `method_accepted=False` keeps candidate scores (`rc=1.0, rf=0.0`) with `delivery_lower_bound=0.0`; Rust `obligation_results` gives exact ID verdicts: `never_holds_all` FAIL (`rf=0.5`), renamed `deadlock_joint` FAIL (`rf=0.5`), compile error `static_status="fail_compile"`, `failure_category="compile_error"`, `rc=0.0, rf=0.0` | Real SPN extraction + `concir-backend verify-refinement` (`real_spn_extraction_and_concir_verify_refinement`) & real `concir-backend explore` on offline CIR cases | `test_cir_clause_mapping_and_scoring_rules`, `test_rust_evaluator_rejects_dangling_renaming_borrowing_and_compile_masking`, `r3_no_synthetic_instance_duplicate_instance_id_and_property_obligations` | `r3_rust_and_clause_scoring.json` |
| **P0-3 (`plan`)** | Unattended gate, hash binding, `non_vacuous` / FQN / dangling SCIR diff | `unattended=True, allow_requirement_change=True, approve=True` approved weakened plan; memory/disk mutation of `authorized_intent` still matched old hash; `non_vacuous` drop & cross-module role swap passed diff | Conflicting `unattended + allow_requirement_change` raises `ValueError`; `compute_bundle_hash` binds `authorized_intent`, `task_identity_id`, `previous_plan_hash`, rejecting memory/disk tampering on `revise_plan`/`approve_plan`/`build_approved_plan`; unattended never records `user_explicit`; diff catches `non_vacuous` drop, `main::w2 -> other::w2`, and dangling `scir_targets` | Real `concir-backend` + workflow calls with offline scripted providers (`real_concir_and_planning_workflow`) | `test_diff_catches_non_vacuous_drop_cross_module_worker_swap_and_dangling_scir_target`, `test_unattended_rejects_requirement_change_and_baseline_hash_protects_against_tampering` | `r3_plan_impl_dynamic.json` (`diff_checks`, `plan_gates`) |
| **P0-3 (`net`)** | Single-instance attribution, multi-instance SPN, modular summary propagation | Stripped instance ID synthesized `fn:w1` -> false PASS; duplicate `instance_id` per state unchecked; global `unknown`/`tool_error` masked by module PASS | Missing attribution -> `unknown` with explicit warning; duplicate `instance_id` per state -> `invalid` (`impl_net_valid=false`); real multi-instance SPN crate (`2` threads in `w1`) omits `w1` from `single_instance_functions` and yields `unknown`; global `unknown` -> `unknown`, global `tool_error` -> `error`; `focus_modules` subset -> `verification_scope="partial_modules"`, `is_global_verdict=false`; real cross-module `summarize` returns `["mod_a", "main"]` | Constructed impl graphs (`constructed_impl_graph`), real SPN extraction (`real_rust_spn_extraction`), mocked `summarize` (`mocked_module_summary`), real `concir-backend summarize` (`real_concir_summarize_multi_module`) | `test_impl_net_no_synthetic_instance_duplicate_instance_and_real_multi_instance_spn`, `test_modular_spn_propagates_global_summary_unknown_error_and_partial_scope`, `r3_no_synthetic_instance_duplicate_instance_id_and_property_obligations`, `build_concir_net_tracks_per_function_lock_holders_and_multi_instance_ambiguity` | `r3_plan_impl_dynamic.json` (`impl_net_attribution`, `real_cross_module_summarize`) |
| **P0-3 (`dynamic`/`native`)** | Empty JSONL, duplicate index, wrong kind, nonzero exit, stale cleanup | Empty JSONL (`0/12` SIDs) passed `conform`; duplicate index, native-as-Miri, exit 101 all passed | Empty JSONL -> `verdict="insufficient_evidence"`, `passed=false`, `empty_trace=1`; duplicate index -> `duplicate_run=1`, `passed=false`; wrong kind (`native` for `miri=1`) -> `wrong_kind=1`, `passed=false`; `exit_code=101` -> `nonzero_exit=1`, `passed=false`; real compiled 2-run native E2E -> `verified`/`pass` (`2/2 conformant`, `9/9 SIDs`), independent identical-sequence files accepted | Real `concir-backend conform` on empty trace, controlled metadata mutations on real trace (`controlled_metadata_mutation_on_real_trace`), real compiled Rust native 2-run E2E (`real_compiled_rust_native_traces`) | `test_dynamic_and_native_reject_empty_jsonl_repeated_index_wrong_kind_and_nonzero_exit`, `conform_rejects_empty_trace_on_non_empty_model` | `r3_plan_impl_dynamic.json` (`dynamic_checks`) |
| **P0-4 (`matrix`)** | Strict fairness, exact-key bootstrap, scripted inference block, strict A9 import | All 7 mutations (`rep`, `model`, `plus`, `unexecuted`, `no_hash`, `overspend`, `mixed_source`) returned `comparable=True`; disjoint bootstrap gave `n_valid_pairs=2, CI=[1,1]`; arbitrary text imported as A9 completed | All 7 mutations on R2 evidence -> `comparable=False`; stratified comparable subset available separately without certifying table; disjoint bootstrap -> `n_valid_pairs=0, estimable=False, mean_delta=None`; scripted/fixture demo keeps descriptive `mean_delta=0.75` (`n_valid_pairs=2`) with `inferential_valid=False, ci95=None`; invalid A9 JSON rejected (`ValueError`) | Controlled mutations on archived `r2_evidence` & disjoint metadata (`controlled_metadata_mutation`), controlled invalid A9 fixture (`controlled_invalid_a9_fixture`) | `test_fairness_catches_all_seven_mutations_and_external_importer_enforces_provenance`, `test_paired_bootstrap_enforces_exact_key_pairing_and_blocks_scripted_demo_inference` | `r3_matrix_and_ablations.json`, `offline_control_flow/offline_control_flow_results.json` |
| **P1 (Ablations & Common Rust)** | Shared initial draft / responder / budget across `A5..A8`; common Rust evaluator across `A0` & `A5` | `A5..A8` used pre-baked candidates/fixes per branch; `A0` submitted SCIR only; no shared Rust matrix | `A5..A8` share `_ControlledFeedbackProvider` & budgets across 4 scenarios (`same_outcome`, `full_fails`, `unlocalized_recovers`, `gates_trigger`) logging real call traces & `gen_input_sha256`; common post-hoc Rust evaluator over `A0` (`method_accepted=False`) and `A5` (`method_accepted=True`) is invariant for candidate `rc/rf` (`joint_positive`: `1.0/1.0`, `early_release`: `1.0/0.5`) | Offline controlled ablation responder (`offline_control_flow_scripted`) + real `spn` & `concir-backend` post-hoc evaluation on real Rust crates | `test_p1_controlled_ablation_scenarios_and_common_rust_matrix` | `r3_matrix_and_ablations.json`, `ablations/ablation_scenarios.json`, `rust_matrix/rust_common_eval_matrix.json` |

---

## 3. Detailed Group Notes & Machine-Readable Results

### P0-1 (`vacuity`): Non-Vacuous Action/Completion Obligations
- **Rust Schema & Model Checker** (`backends/concir/crates/concir-verify/src/{contract/{spec,mod,resolve,explain,sanity},model_check/{mod,properties},req_check}.rs`): Added `PropertySpec::BeforeCompletion { id, witness, completion, req }` and `PropertySpec::ActionSequence { id, steps, mode, completion, req }` plus POR disablement for `BeforeCompletion`/`ActionSequence` and structured `PropertyResult { id, kind, outcome, scope, complete, evidence_ref, ... }`.
- **R2 Legacy vs R3 Comparison** ([r3_vacuity_comparison.json](file:///E:/local-repos/ConcPlanVerify/docs/review/r3_evidence/r3_vacuity_comparison.json)):
  - `task_lock_order` (`removed_actions` empty-worker stub): under `r2_v1` -> `pass` (`rc=1.0, rf=1.0`); under `r3_v1` -> `fail` (`rc=1.0, rf=0.5`, `G3`/`G4` `before_completion` FAIL); `safe` under `r3_v1` -> `pass` (`rc=1.0, rf=1.0`).
  - `task_channel_handshake` (`removed_actions`): under `r2_v1` -> `pass` (`rc=1.0, rf=1.0`); under `r3_v1` -> `fail` (`rc=1.0, rf=0.6667`, `G3` `action_sequence` FAIL); `one_sided_send_only` -> `fail` (`rc=1.0, rf=0.6667`); `value_7_unspecified` -> `pass` (`rc=1.0, rf=1.0`).
  - Bounded truncation (`truncated_max_states_3`) returns `unknown` (`rc=None, rf=None`), separated from genuine falsification.

### P0-2 (`scores`): Clause Mapping, Conjunctive Semantics & Rust Evaluator
- **CIR Evaluator** (`src/concplan/eval/frozen_evaluator.py`, `EVALUATOR_VERSION = "concplan-frozen-evaluator/r3"`):
  - `two_pred_one_clause_conjunctive` (`G1 -> ["G1"(PASS), "other"(FAIL)]`): `clause_rc=1.0`, `clause_rf=0.0`, `property_pass_rate=0.5` kept separate in diagnostic field.
  - `method_rejected_keeps_candidate_verdicts` (`method_accepted=False`): preserves candidate evaluation (`clause_rc=1.0, clause_rf=0.0`) while clamping `delivery_lower_bound=0.0`.
  - `two_of_three_unmapped_fraction`: 2 passing clauses + 1 unmapped (`G3 -> []`) -> `clause_rc=0.6667`, `clause_rf=0.6667`, `delivery_lower_bound=0.6667`.
- **Rust Clause Evaluator** (`src/concplan/eval/rust_clause_evaluator.py`, `backends/concir/.../refinement/mir.rs`):
  - Exact lookup via `RefinementReport.obligation_results` by predicate ID (no substring/message guessing).
  - `strict_dangling_rejected`: raises `ValueError("dangling predicate reference(s) not declared in frozen_contract: ['nonexistent_id']")`.
  - `lenient_unmapped`: `ghost -> ["nonexistent_id"]` scores `unmapped` (`rc=0.6667, rf=0.6667`).
  - `joint_safety_never_holds_all_fail`: real Rust joint crate evaluated against `no_joint = never_holds_all` gives `no_joint: FAIL`, `dl: PASS` (`rc=1.0, rf=0.5`).
  - `early_renamed_deadlock_joint_invariant`: renaming `joint` -> `deadlock_joint` on early-release Rust crate gives `dl: PASS`, `deadlock_joint: FAIL` (`rc=1.0, rf=0.5`).
  - `fail_compile_zero_coverage`: syntax/type error yields `static_status="fail_compile"`, `failure_category="compile_error"`, `rc=0.0, rf=0.0`, `delivery_lower_bound=0.0`.

### P0-3 (`plan`, `net`, `dynamic`/`native`): Planning Gates, Impl Attribution & Trace Validation
- **Planning** (`src/concplan/planning/{diff,models,workflow}.py`, `src/concplan/mcp/handlers_model.py`):
  - `diff_checks`: `non_vacuous_drop_preserved=false`, `cross_module_worker_swap_preserved=false`, `dangling_scir_target_preserved=false`.
  - `plan_gates`: `unattended_approval_source="automated_preserving"`; `revise_plan(..., unattended=True, allow_requirement_change=True)` rejected (`unattended_req_change_rejected=true`); in-memory & on-disk `authorized_intent` tampering rejected via `compute_bundle_hash` mismatch (`tampered_hash_rejected_revise=true`).
- **Impl Net & Modular Summary** (`backends/spn/src/report/concir_net.rs`, `backends/concir/.../refinement/mir.rs`, `src/concplan/code_verify/spn_mir.py`):
  - `constructed_explicit_split` -> `fail`; `constructed_missing_instance` -> `unknown` (`extraction_warnings` non-empty); `constructed_duplicate_instance_id` -> `invalid` (`impl_net_valid=false`).
  - `real_spn_multi_instance_rust` (`2` threads calling `w1`): SPN emits `single_instance_functions=[]`, `lock_attribution_complete=false`; `verify-refinement` yields `outcome="unknown"`, `preserved_goals="unknown"` with warning `uncolored_multi_instance_lock_ambiguity`.
  - `modular_summary_propagation`: `global_unknown -> status="unknown"`, `global_tool_error -> status="error"`, `partial_modules -> verification_scope="partial_modules", is_global_verdict=false, unchecked_modules=["second"]`.
  - `real_cross_module_summarize`: real 2-module SCIR (`mod_a`, `main`) yields `status="pass"`, `modules=["mod_a", "main"]`, `cross_module_lock_cycle=false`.
- **Dynamic Traces** (`src/concplan/code_verify/dynamic.py`, `backends/concir/.../conform.rs`):
  - `real_empty_jsonl_conform`: `verdict="insufficient_evidence"`, `passed=false`, `empty_trace=1`, `coverage={"sids_seen": 0, "sids_total": 12}`.
  - `dynamic_controlled_mutations` on real E2E trace: `duplicate_index` (`duplicate_run=1, passed=false`), `wrong_kind_native_as_miri` (`wrong_kind=1, passed=false`), `nonzero_exit_101` (`nonzero_exit=1, passed=false`).
  - `real_native_2run_e2e`: `status="verified"`, `dynamic_conformance_status="pass"`, `conformant=2`, `coverage={"sids_seen": 9, "sids_total": 9}`.

### P0-4 (`matrix`) & P1 (`ablations`, `rust_matrix`): Matrix Comparability, Bootstrap, Importer & Controlled Ablations
- **Fairness Mutations on Archived R2 Evidence** (`src/concplan/eval/experiment_matrix.py`, [r3_matrix_and_ablations.json](file:///E:/local-repos/ConcPlanVerify/docs/review/r3_evidence/r3_matrix_and_ablations.json)):
  - Baseline `comparable=true`; every single mutation (`rep`, `model`, `plus`, `unexecuted`, `no_hash`, `overspend`, `mixed_source`) yields `comparable=false`.
- **Bootstrap & A9 Importer**:
  - `disjoint_pair_bootstrap`: `n_valid_pairs=0, estimable=false, inferential_valid=false, excluded_reason="zero_exact_key_matches"`.
  - `offline_control_flow_boot`: `n_valid_pairs=2, n_task_clusters=2, mean_delta=0.75, inferential_valid=false, ci95=null`.
  - `a9_strict_import_rejection`: rejects undeclared garbage artifact (`"external agent artifact missing required non-empty 'task_id'"`).
- **P1 Controlled Ablations & Common Rust Matrix** (`src/concplan/eval/offline_runner.py`):
  - `same_outcome`: `A5..A8` all `pass` (`clause_rc=1.0, clause_rf=1.0`).
  - `full_fails`: `A5..A8` all `fail` (`clause_rc=1.0, clause_rf=0.5`, proving unrepairable sequence is not hardcoded to pass for `A5`).
  - `unlocalized_recovers`: `A8` strips localization hints yet keeps same budget (`calls=4`) and passes (`clause_rf=1.0`), while `A6` passes `check` without explore (`fail` on frozen contract, `clause_rf=0.5`).
  - `gates_trigger`: `A5` repairs & passes (`calls=5`); `A6` accepts buggy without explore (`evaluator_status="fail"`); `A7` internally accepts dropped clause so frozen evaluation rejects (`method_accepted=false, clause_rf=0.5`); `A8` exhausts retries (`method_accepted=false, clause_rf=0.5`).
  - `rust_common_matrix_summary`: `arm_invariance_verified=true`; `A0_direct_gen` (`method_accepted=false`) and `A5_v8_full` (`method_accepted=true`) score identically per Rust variant (`joint_positive`: `rc=1.0, rf=1.0`; `early_release`: `rc=1.0, rf=0.5`).

---

## 4. End-to-End Provenance Trace (`task_lock_order`, Clause `G3`)

Recorded verbatim in [`docs/review/r3_evidence/r3_end_to_end_trace.json`](file:///E:/local-repos/ConcPlanVerify/docs/review/r3_evidence/r3_end_to_end_trace.json):

1. **NL Requirement**: `"Two workers w1 and w2 each acquire mutexes a and b simultaneously before completion without deadlock."`
2. **Clause -> Predicate**: `G3` (`"w1 acquires a and b jointly before completion"`) maps via `clause_to_predicate_map["G3"] = ["G3"]` to `PropertySpec`: `{"id": "G3", "kind": "before_completion", "witness": {"kind": "holds_all", "function": "main::w1", "resources": ["main::a", "main::b"]}, "completion": {"kind": "function_completed", "function": "main::w1"}, "req": ["G3"]}`.
3. **SCIR / SID (`main::w1`)**: `s1: mutex_lock(a)` -> `s2: mutex_lock(b)` -> `s3: mutex_unlock(b)` -> `s4: mutex_unlock(a)` -> `s5: return`.
4. **Model Explore (`concir-backend explore`)**: `outcome="pass"`, `states_explored=89`, `g3_property_result`: `{"id": "G3", "kind": "before_completion", "outcome": "PASS", "scope": "model", "complete": true, "evidence_ref": "property:G3"}`.
5. **Real Rust Extraction (`spn.exe`)**: From `fn w1(s: Arc<S>) { let _a = s.a.lock().unwrap(); let _b = s.b.lock().unwrap(); }`, SPN emits `single_instance_functions: ["e2e_trace::w1", "e2e_trace::w2"]`, `lock_attribution_complete: true`, and reachable state `id: 59` with `held_locks: ["a", "b"]` and `lock_holders: [{"function": "e2e_trace::w1", "held_locks": ["a", "b"], "instance_id": "fn:e2e_trace::w1"}]`.
6. **Refinement Check (`concir-backend verify-refinement`)**: Returns `obligation_results` with `G3` (`preserved_reachable`, `status="pass"`, `scope="impl"`, `evidence_ref="preserved_goals"`) and `G1` (`deadlock_free`, `status="pass"`, `scope="impl"`, `evidence_ref="check:deadlock_free"`).
7. **Final Rust Clause Score**: `rc = 1.0`, `rf = 1.0`, `clause_statuses = {"G1": "pass", "G3": "pass"}`.

---

## 5. Legacy Protocol Preservation vs Corrected Test Assertions

- **Legacy `r2_v1` Preserved Separately**: `r2_legacy_task_fixtures()` in `src/concplan/eval/offline_runner.py` retains the un-updated R2 contracts (`G1, G2` only) solely for explicit side-by-side comparison in `compare_r2_vs_r3_vacuity()` and [r3_vacuity_comparison.json](file:///E:/local-repos/ConcPlanVerify/docs/review/r3_evidence/r3_vacuity_comparison.json); production `r3_v1` benchmarks default to the strengthened non-vacuous contracts.
- **Explicitly Updated R2/Pre-existing Assertions**:
  1. `tests/test_r2_matrix_and_eval.py` (lines 124, 126): Updated `self.assertFalse(boot["inferential_valid"])` (R3 P0-4 explicitly disables inferential CI claims on the 2-task scripted offline demo) and `self.assertAlmostEqual(boot["mean_delta"], 0.75, places=3)` (exact mean delta under R3's 4-clause `task_lock_order`, where ABBA acquires `G3, G4` on serialized paths while failing `G1` deadlock and `G2` completion, paired with `task_channel_handshake` delta `+1.0`: `(0.5 + 1.0) / 2 = 0.75`).
  2. `tests/test_r3_rust_and_clause_scoring.py`: Aligned syntax-error crate expectation to canonical `static_status == "fail_compile"` with `failure_category == "compile_error"`.
  3. `tests/test_r3_plan_impl_and_dynamic_gates.py`: Aligned multi-instance SPN reference spec (`spec_multi`) to the uncolored PT-net semantics of `rust_two_w1` so `weak_simulation` passes and `outcome="unknown"` specifically isolates multi-instance lock attribution ambiguity.

---

## 6. File Manifest, R2-vs-R3 Diff & Recovery Verification

- Full inventory & patch bundle: [`file_manifest_and_diff.json`](file:///E:/local-repos/ConcPlanVerify/docs/review/r3_evidence/file_manifest_and_diff.json), sanitized baseline [`r2_baseline_inventory.json`](file:///E:/local-repos/ConcPlanVerify/docs/review/r3_evidence/r2_baseline_inventory.json), and [`r3_changes.patch`](file:///E:/local-repos/ConcPlanVerify/docs/review/r3_evidence/r3_changes.patch).
- **Modified since R2 baseline**:
  - Parent (`11` files): `src/concplan/code_verify/{dynamic,spn_mir}.py`, `src/concplan/eval/{experiment_matrix,frozen_evaluator,offline_runner,rust_clause_evaluator}.py`, `src/concplan/mcp/handlers_model.py`, `src/concplan/planning/{diff,models,workflow}.py`, `tests/test_r2_matrix_and_eval.py`.
  - `backends/concir` (`12` files): `crates/concir-verify/src/{conform,req_check}.rs`, `crates/concir-verify/src/contract/{explain,mod,resolve,sanity,spec}.rs`, `crates/concir-verify/src/model_check/{mod,properties}.rs`, `crates/concir-verify/src/refinement/mir.rs`, `crates/concir-verify/tests/differential_and_temporal.rs`, `tests/conformance.rs`.
  - `backends/spn` (`1` file): `src/report/concir_net.rs`.
  - `backends/unipn`: `0` files modified.
- **Added since R2 baseline**:
  - `scripts/export_r3_evidence.py`, `scripts/verify_r3_offline.ps1`, `tests/test_r3_matrix_bootstrap_and_ablations.py`, `tests/test_r3_plan_impl_and_dynamic_gates.py`, `tests/test_r3_rust_and_clause_scoring.py`, `tests/test_r3_vacuity_and_action_obligations.py`, plus `docs/review/R3_TOOL_REPORT.md`.
- **Recovery Check**: `recovery_check.all_added_files_accounted = true` (`missing_from_patch = []`, `r3_changes.patch` includes unified `git diff HEAD` plus full contents of all newly added untracked source/test/script/doc files).

---

## 7. Remaining Limitations & Scope Boundaries

1. **Offline-only Execution**: No live LLM API calls were run (`live_llm_calls_made = 0`); scripted/controlled responders substitute for live generation in offline CI, and inferential statistics (`ci95`) remain intentionally disabled on scripted demo sets.
2. **Finite & Bounded Guarantees**: Dynamic conformance tests only finite observed executions (`bounded_finite_traces_only = true`); Miri seed execution (`miri_seeds = 0`) requires an active nightly Miri toolchain when enabled outside offline native E2E.
3. **Uncolored PT-Net Extraction Precision**: When Rust spawns multiple concurrent instances of the same function, SPN's uncolored PT-net extraction reports `lock_attribution_complete = false` and `verify-refinement` conservatively returns `unknown` for per-instance joint lock obligations rather than guessing instance identity.
4. **Model-Only Temporal Clauses on Implementation**: General multi-step temporal obligations such as `before_completion` / `action_sequence` currently report `scope = "model"` or `UNSUPPORTED` in the static Rust impl evaluator unless represented via impl-checked `preserved_reachable` / safety obligations.
