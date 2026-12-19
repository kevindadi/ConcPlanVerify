# ConcPlanVerify Round 4 (R4) Tool Fix Report

## 1. Scope, Baseline, and Binaries

- **Development workspace**: `E:\local-repos\ConcPlanVerify` (`v8` working tree, R1–R3 fixes preserved).
- **Offline execution**: `CARGO_NET_OFFLINE=true`, `CONCPLAN_RUN_LIVE_LLM_TESTS=0`, `live_llm_calls_made = 0`.
- **Untouched boundaries**:
  - `docs/review/R1_TOOL_REPORT.md`, `docs/review/R2_TOOL_REPORT.md`, `docs/review/R3_TOOL_REPORT.md`, and `docs/review/r{1,2,3}_evidence/`: **56 files hash-checked against R3 baseline inventory, 0 mismatches** (`r1_r2_r3_immutable_verified = true`).
  - `backends/third_party/{lockbud,miri}`: clean (`git status --porcelain` empty).
  - `E:\PaperRepo\papers\ConcPlanVerify`: untouched (note: `hygiene_report.json` records `paper_repo_clean = false` solely due to pre-existing edits under sibling `papers/PTPN/`).
  - `A9_external_agent`: `not_executed`.
- **Repository heads**:
  - Parent `HEAD`: `fc514d55724bd92134182fa7b0599ff6a0e3c3b1`
  - `backends/concir`: `ae975e8c99b333e68189dd5b3f739053e670f265`
  - `backends/unipn`: `448e1525bac87e069581f1831d7c5317b1e7bb10`
  - `backends/spn`: `3045ae08b426e6bf5aaed34abd34b3f612849ef2`
- **Toolchains**:
  - Python: `3.14.6 (tags/v3.14.6:c63aec6, Jun 10 2026, 10:26:10) [MSC v.1944 64 bit (AMD64)]`
  - Rust `stable` (`concir`, `unipn`): `rustc 1.100.1 (20ddd0171 2026-11-25)`
  - Rust `nightly-2026-11-25` (`spn`): `rustc 1.102.0-nightly (739adecd4 2026-11-24)`

| Binary | R3 SHA-256 (baseline) | R4 SHA-256 (rebuilt) | R4 Size (bytes) |
| --- | --- | --- | ---: |
| `backends/concir/target/release/concir-backend.exe` | `d4408240b614e4851ce20d26fbf1ff284933d5408829d9fe761e1067d7a93f8f` | `e99251eab0d5307727161b6d2b8159a98bd0f8992dcdedf49e651f7db609464e` | 11,879,936 |
| `backends/spn/target/release/spn.exe` | `5cf4384fe783b9824c65e66b8e261631e1d7521624a77508fb3bb141fb536915` | `0c8c1b08e45a86c8c69d71accb9ac3b6739042ab0ff9c5cba8032cb8186815e3` | 5,123,072 |

Pre-fix probe output reproducing all 6 diagnostic groups (`rust`, `missing`, `temporal`, `scoring`, `pairs`, `abort`) is archived in `docs/review/r4_evidence/r4_prefix_probes.txt`.

---

## 2. P0-1 — CIR/Rust Completion Semantics & Tri-Valued `ImplNet`

### Changes
- **`backends/spn/src/report/concir_net.rs`**:
  - Emits per-transition `completes_functions` and `joins_functions`, per-state `at_end_functions` (keeping raw `completed_functions` equal to `at_end_functions` with no predecessor unions), top-level `completion_semantics: "return_transition_and_end_place/1"`, and `tracked_functions`.
- **`backends/concir/crates/concir-verify/src/refinement/mir.rs`**:
  - Added path-sensitive saturated `ImplCompletionProduct` tracking completion counts strictly along execution paths via return transitions (or rising-edge `at_end_functions` transitions). Legacy `ImplNet` snapshots with neither `completion_semantics`, return transitions, nor `at_end_functions` are evaluated as explicit per-state snapshots so existing R1 tests (`r1_rejects_empty_unknown_op_ambiguous_resource_and_cross_module_collision`) do not merge states across transitions.
  - Added explicit completion observability checks (`completion_observable: false` or absent return/end-place/tracked metadata returns `unknown`, `complete=false`).
  - Kept `AG EF` strictly branching-time via backward BFS over `ImplCompletionProduct`, emitting `witness_states`, `counterexample_states`, `backward_reachable_product_states`, `total_product_states`, and locatable `evidence_ref` strings (e.g., `impl:backward_bfs(...)`, `impl:counterexample_path(...)`).
  - Implemented tri-valued `Seen3` (`No`/`Maybe`/`Yes`) `BeforeCompletion` and exact 3-valued powerset `ActionSequence` tracking `(prod_idx, possible_ok_phases, can_strict_violate)` on `ImplNet`. Ambiguous/missing lock attribution or missing subject/resource yields `unknown` (`complete=false`), even if another branch passes definitely; an independent definite violation still returns `fail` with its counterexample path.
- **`src/concplan/eval/rust_clause_evaluator.py`**:
  - Accepts optional `eval_spec: FrozenEvaluationSpec`, calls `verify_integrity()`, binds `contract_sha256` and `eval_spec_sha256`, rejects duplicate predicate IDs in strict mode, and emits separated `clause_evaluation`, `refinement_simulation`, and `extraction_completeness` dicts alongside backward-compatible top-level keys.

### Real Rust `task_lock_order` 5-Variant Contrast (`r3_v1`, `G1..G4`)

Evidence: `docs/review/r4_evidence/e2e_artifacts/rust_contrast/rust_task_lock_order_contrast.json` (`eval_spec_sha256`: `fceb9ca270ea5869f3e066a513ba729005811ccc77d5ac3002a06b1f6f38b849`).

| Variant | `impl_states` | RC | RF | DLB | G1 | G2 | G3 | G4 | G2 Backward BFS |
| --- | ---: | ---: | ---: | ---: | --- | --- | --- | --- | --- |
| `both` | 290 | 1.0 | 1.0 | 1.0 | pass | pass | pass | pass | 290/290 (`pass`) |
| `early_unlock_w1` | 309 | 1.0 | 0.75 | 0.75 | pass | pass | **fail** | pass | 309/309 (`pass`) |
| `missing_w2` | 171 | 1.0 | 0.75 | 0.75 | pass | pass | pass | **fail** | 171/171 (`pass`) |
| `empty_workers` | 99 | 1.0 | 0.5 | 0.5 | pass | pass | **fail** | **fail** | 99/99 (`pass`) |
| `unspawned_w1` | 26 | 1.0 | 0.5 | 0.5 | pass | **fail** | **fail** | pass | 0/26 (`fail`, `states=[0]`) |

Constructed `ImplNet` regressions (`tests/test_r4_completion_and_tri_valued_impl.py`) also verify: `EF`-true/`AG EF`-false separation, two-history merge without cross-path union, `function_completed_at_least(w1, 2)` saturation, unobservable/truncated -> `unknown`, and tri-valued `BeforeCompletion` / `ActionSequence` (including ambiguous + passing branch -> `unknown`, ambiguous + definite failing branch -> `fail` with `[0, 2]`).

---

## 3. P0-2 — Per-Invocation & Message-Delivery Semantics

### Changes
- **`concir-sem`, `concir-engine` (`hln` and `interp`), `concir-verify`**:
  - Added 6 identical `TransitionSystem` hooks across `UnipnEngine` and `Interpreter`: `active_invocations`, `invocation_satisfies`, `channel_buffer`, `pending_send_value`, `eval_channel_send_expr`, `read_recv_dst_value`.
  - Added `BeforeCompletionScope::{Execution, PerInvocation}` (preserving `Execution` as backward-compatible default).
  - Added `PropertySpec::ChannelDelivery` / `Property::ChannelDelivery` with `resolve_channel_value` separated from `resolve_value` (keeping `VarEq` `C001` validation unchanged).
  - Added versioned `r4_task_fixtures()` (`contract_version: "r4_v1"`) alongside preserved `r2_legacy_task_fixtures()` and `_task_fixtures()` (`r3_v1`).

### Monitor Semantics Summary

| Monitor | Path Quantifier | Scope | Checkpoint | Truncation Rule | POR Status |
| --- | --- | --- | --- | --- | --- |
| `BeforeCompletion(Execution)` | Universal (all paths) | Execution-wide single `seen` bit | State satisfying `completion` | `unknown` if incomplete and no definite violation | Disabled (`before_completion_witness_property`) |
| `BeforeCompletion(PerInvocation)` | Universal (all paths) | Dynamic `(ThreadId, FrameId)` map (model); `single_instance_functions` + return transitions (impl; `unknown` if uncertified) | Exit/return transition of target invocation | `unknown` if incomplete and no definite violation | Disabled (`before_completion_witness_property`) |
| `ActionSequence` | Universal (all paths) | Phase automaton (model); exact 3-valued powerset over `ImplCompletionProduct` (impl) | `completion` predicate or terminal state | `unknown` if incomplete or any uncertain phase survives | Disabled when sensitive |
| `ChannelDelivery` | Universal (all paths) | FIFO sender-provenance shadow queue (`Vec<bool>`) + `cap=0` rendezvous + `read_recv_dst_value` effect check (model); `unsupported` / `model_only` on sync `ImplNet` | `completion` predicate or closed terminal state | `unknown` if incomplete and no definite violation | Disabled |

### Boundary Note (Nested Calls)
- `nested_before_lock` (outer calls inner `w1` **before** acquiring `a, b`): `PerInvocation` returns `FAIL` across all 4 differential modes (`interp`/`petri` x `POR on/off`); `Execution` with `completion=function_completed(w1)` also returns `FAIL` (inner returns first), while `Execution` with `completion=function_completed(main::main)` returns `PASS`.
- `nested_while_holding` (outer holds `a, b` while calling inner `w1`): ConcIR tracks mutex ownership **per thread** rather than per call frame, so `holds_all` observes the thread's held locks during the inner frame (`PASS`). Documented explicitly as a current modeling boundary.

All 4-way differential checks in `concir-verify/tests/differential_and_temporal.rs` (`bc_both_ok`, `bc_skip_1st`, `bc_skip_2nd`, `bc_legacy_exec_skip_2nd`, `bc_parallel_same_per_inv`, `bc_parallel_same_exec_main`, `bc_fork_both_reachable`, `bc_fork_both_ok`, `bc_fork_one_skip`, `cd_steal_resend_7`, `cd_steal_resend_1`, `cd_init9_recv1`, `cd_recv9_overwrite1`, `cd_competing_recv`, `cd_rendezvous_ok`, `cd_rendezvous_wrong_val`) pass.

---

## 4. P0-3 — Verifiable Scoring Configuration & Pairing

### Changes
- **`src/concplan/eval/frozen_evaluator.py`**:
  - Bumped `EVALUATOR_VERSION = "concplan-frozen-evaluator/r4"`.
  - Deep-froze `FrozenEvaluationSpec` fields via `_FrozenDict` / `_FrozenList` (with `__deepcopy__` returning mutable copies), validated caller-supplied SHA-256 digests in `__post_init__`, and added `verify_integrity()`.
  - Enforced strict explicit `req` precedence in `build_clause_predicate_map_with_meta` (ID fallback only when `req` is empty, recorded in `legacy_id_fallbacks`). Swapping `G1<->G3` property IDs while preserving explicit `req` produces `{"G1": ["G3"], "G3": ["G1"]}`, yielding `RC=1.0, RF=0.5` on a no-op program.
  - Rejected duplicate predicate IDs strictly; backend `invalid` and duplicate backend predicate IDs produce `evaluator_status = "invalid_eval_config"`, `evaluable = false`, never valid `0.0`.
- **`src/concplan/eval/experiment_matrix.py`**:
  - Extended `enumerate_experiment_matrix` with `task_protocols` and `arm_budgets`.
  - Added authoritative budget lookup (`manifest -> ARMS_BY_ID -> record fallback`) catching both self-reported `budget_cap` inflation (e.g., `999`) and actual call/token overspend.
  - Enforced `eval_spec_sha256` protocol binding and `invalid_eval_config` rejection in `validate_matrix_fairness` (marking legacy missing protocol fields separately).
  - Made `paired_task_cluster_bootstrap` order-independent with pre-map validation rejecting `invalid_eval_config` and all duplicate `(arm_id, task_id, model_id, rep)` keys regardless of input order; included `eval_spec_sha256` in `_pair_key` and excluded protocol mismatches and authoritative budget violations.

---

## 5. P0-4 — Abort Honesty, Ablation Parity, & Real Offline E2E Rust Comparison

### Changes
- **`src/concplan/model_verify/runner.py` & `src/concplan/planning/workflow.py`**:
  - Added `skip_explore: bool = False` (forbidding `approve=True`, returning `CHECK_ONLY_NO_EXPLORE`, and setting `run_summarize=not skip_explore` so `A6_v8_no_explore` disables both `summarize` quotient-LTS lock-cycle checking and `explore` bounded state-space checking while sharing full `create_plan` multi-round Step-1/Step-2/Step-3 and retry parity).
- **`src/concplan/pipeline/e2e.py`**:
  - Passed `unattended=True` to `create_plan` and `approval_source="automated_e2e", approved_by="pipeline"` to `build_approved_plan` on the NL-first path, and `approval_source="automated_replan_preserving", approved_by="pipeline"` on Loop C auto-replan. Automated runs never record `user_explicit`.
- **`src/concplan/eval/offline_runner.py`**:
  - Removed the aborted-candidate guessing fallback in `_execute_controlled_arm`: on exception, only the last actually emitted and parsed SCIR candidate is retained; otherwise `candidate_cir=None` (`emitted_candidate=False`, `candidate_clause_rf=None`, `delivery_lower_bound=0.0`).
  - Logged `prompt_sha256`, `response_sha256`, `emitted_scir_candidates`, `parse_errors`, `production_approved`, and `approval_source`.
  - Isolated `A7_v8_no_req_preservation` (`approve=False`, `production_approved=False`).
  - Tagged `run_rust_common_eval_matrix` explicitly as `purpose: "arm_label_and_acceptance_invariance_unit_check"` (`is_end_to_end_generation_comparison: false`).
  - Added `run_offline_e2e_rust_comparison` (real NL->Rust `A0_direct_gen` vs NL->`create_plan`->`build_approved_plan(codegen_mode="anchor")`->SPN `A5_v8_full`, where `_ScriptedHoleProvider` synthesizes Anchor `fn_hole` lock guards strictly from `@concir-protocol:` lines in the prompt) and `run_channel_rust_boundary_probe`.
  - Note: after the full `verify_r4_offline.ps1` run passed, audit inspection of `e2e_rust_comparison.json` caught that `build_approved_plan` returns `status="verified"` (not `"pass"`). Fixed `offline_runner.py` to accept `build_res.status in {"pass", "verified"}` (2 lines) and re-verified with `test_r4_e2e_rust_and_ablation_parity.py`, `export_r4_evidence.py`, and `recompute_r4_metrics.py` (all exited 0).

### Real Offline E2E Rust Comparison (`task_lock_order`, unified frozen `G1..G4`)

Evidence: `docs/review/r4_evidence/e2e_artifacts/e2e_rust_comparison/e2e_rust_comparison.json` (`is_real_model_experiment: false`).

| Regime | Arm | Build / Delivery | Calls | Approval Source | `impl_states` | RC | RF | DLB | G1..G4 |
| --- | --- | --- | ---: | --- | ---: | ---: | ---: | ---: | --- |
| `initial_abba_defect` | `A0_direct_gen` | `delivered_unverified` | 1 | `null` | 305 | 1.0 | 0.5 | 0.5 | `G1:fail, G2:fail, G3:pass, G4:pass` |
| `initial_abba_defect` | `A5_v8_full` | `verified` / `delivered_verified` | 7 | `automated_e2e` | 309 | 1.0 | 1.0 | 1.0 | `G1..G4:pass` |
| `clean_initial_draft` | `A0_direct_gen` | `delivered_unverified` | 1 | `null` | 290 | 1.0 | 1.0 | 1.0 | `G1..G4:pass` |
| `clean_initial_draft` | `A5_v8_full` | `verified` / `delivered_verified` | 5 | `automated_e2e` | 309 | 1.0 | 1.0 | 1.0 | `G1..G4:pass` |

Note: On `initial_abba_defect`, `A0_direct_gen` fails both `G1` (`deadlock_free`, deadlock state 163) and `G2` (`AG EF w1 completed`, covered 296/305 product states), because `w1` cannot complete from the deadlock state.

### Channel Rust Extraction Boundary

Evidence: `docs/review/r4_evidence/e2e_artifacts/channel_rust_boundary/channel_rust_boundary.json`.

| Case | `impl_states` | RC | RF | Clause Statuses |
| --- | ---: | ---: | ---: | --- |
| `cir_trace::Channel<i32>` under `r3_v1` (`action_sequence`) | 134 | 1.0 | 1.0 | `G1:pass, G2:pass, G3:pass` |
| `cir_trace::Channel<i32>` under `r4_v1` (`channel_delivery`) | 134 | 0.6667 | 0.6667 | `G1:pass, G2:pass, G3:unsupported` (denominator 3 preserved) |
| Split local `std::sync::mpsc::sync_channel` under `r4_v1` | 76 | 0.6667 | 0.3333 | `G1:pass, G2:fail, G3:unsupported` |

---

## 6. Capability Status Matrix

| Capability | Status | Notes |
| --- | --- | --- |
| CIR/Rust completion semantics (`task_lock_order`) | Implemented | Verified on 5 real Rust crates + constructed `ImplNet` edge cases |
| Tri-valued `Seen3` `BeforeCompletion` & powerset `ActionSequence` on `ImplNet` | Implemented | Separates `pass`, `fail`, `unknown` (`complete=false`) |
| `BeforeCompletion(PerInvocation)` (model level) | Implemented | 4-way differential verified; nested-while-holding observes thread-level lock ownership |
| `BeforeCompletion(PerInvocation)` (Rust `ImplNet`) | Partial | Requires `single_instance_functions` certification + return transitions; otherwise `unknown` |
| `ChannelDelivery` (model level, FIFO + rendezvous + recv effect) | Implemented | 4-way differential verified across single-channel bounded/rendezvous scenarios |
| `ChannelDelivery` (Rust `ImplNet`) | Unsupported | Reported explicitly as `unsupported` (`model_only`), preserving clause denominator |
| Split local `std::sync::mpsc` resource extraction | Unsupported | Local `(tx, rx)` handles lack shared struct resource identity |
| Deep-frozen `FrozenEvaluationSpec` & order-independent bootstrap | Implemented | Enforced at init, eval, fairness, and bootstrap boundaries |
| Honest abort handling & `A5..A8` `create_plan` parity | Implemented | Verified across 0-call abort, parse-error abort, post-SCIR abort, retry exhaustion |
| Real offline `task_lock_order` E2E (`A0` vs `A5` Rust) | Implemented | Scripted offline responder only; not a real LLM experiment |
| `A9_external_agent` / live paid LLM evaluation | Not executed | Strictly offline round |

---

## 7. Verification, Independent Audit, and Patch Recovery

One-click offline command:

```powershell
powershell -ExecutionPolicy Bypass -File scripts/verify_r4_offline.ps1
```

Results from `docs/review/r4_evidence/test_results.json` (overall exit code `0`):

| Step | Toolchain | Exit | Duration (s) | Passed | Failed | Skipped |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| `unipn_tests` (`cargo test --offline`) | `stable` | 0 | 29.11 | 108 | 0 | 0 |
| `concir_workspace_tests` (`cargo test --workspace --offline`) | `stable` | 0 | 77.68 | 286 | 0 | 0 |
| `concir_release_build` (`cargo build --release --offline`) | `stable` | 0 | 61.62 | — | — | — |
| `spn_lib_tests` (`cargo test --lib --offline`) | `nightly-2026-11-25` | 0 | 0.33 | 200 | 0 | 0 |
| `spn_release_build` (`cargo build --release --offline`) | `nightly-2026-11-25` | 0 | 0.19 | — | — | — |
| `python_unittest_full` | `nightly-2026-11-25` | 0 | 107.45 | 178 | 0 | 6 |
| `export_r4_evidence` | `nightly-2026-11-25` | 0 | 27.04 | — | — | — |
| `recompute_r4_metrics` | `nightly-2026-11-25` | 0 | 0.05 | — | — | — |

Post-fix targeted verification (after the 2-line `offline_runner.py` `build_res.status in {"pass", "verified"}` update):
- `tests/test_r4_e2e_rust_and_ablation_parity.py`: 4 ran, 4 passed (exit 0).
- `scripts/export_r4_evidence.py`: exit 0 (`patch_files=30`, `clean_copy_patch_recovery_ok=true`, `r123_immutable=true` over 56 files, `third_party_clean=true`).
- `scripts/recompute_r4_metrics.py`: exit 0 (`records_checked=42`, `discrepancy_count=0`).

Patch & manifest (`docs/review/r4_evidence/file_manifest_and_diff.json`):
- `docs/review/r4_evidence/r4_from_r3.patch` SHA-256: `1798c3fe897a98a04a75b53ecd4c0a035cbe55bd5471a7363fbc1e5295af0006`
- Clean-copy `git apply` recovery check against R3 backup files: `ok` (`git_apply_ok`).
- `docs/review/r4_evidence/r4_from_git_head.patch` exports raw git diffs for parent and submodules (read-only).
