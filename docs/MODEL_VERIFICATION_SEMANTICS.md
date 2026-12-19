# ConcPlanVerify Bounded Model-Checking Semantics & POR Policy (v8 R1)

This document defines the sound bounded verification verdicts implemented in `concir-engine` (`graph.rs`, `por.rs`) and `concir-verify` (`model_check/{mod.rs,properties.rs,diagnostics.rs}`).

## 1. Frontier Tracking & Completeness

During bounded BFS exploration (`explore_system`), every state `s` in `StateGraph` tracks `processed[s]` and `had_boundary[s]`:
- A state is a **frontier state** whenever `!processed[s]` (still unexpanded on the BFS queue when `max_states` is reached) or `had_boundary[s]` (depth, thread, frame, or successor state limit fired at `s`).
- `complete = !truncated && boundary_events.is_empty() && unsupported.is_empty() && invalid.is_empty()`.
- Any non-empty frontier causes `truncated = true`, records `frontier_state_count`, and records `truncation_reason`.

## 2. Verdict Semantics Under Complete vs. Truncated Graphs

| Property / Obligation Class | Complete Graph (`complete = true`) | Truncated Graph (`complete = false`) |
| :--- | :--- | :--- |
| Universal Safety (`safety`, `unreachable`, `deadlock_free`, safety `health`) | Exact `PASS` or `FAIL` with witness | Concrete violation -> `FAIL`; no explored violation -> `UNKNOWN` (never `PASS`) |
| Pure Reachability (`reachability` / `EF goal`) | Exact `PASS` or `FAIL` | Explored goal state found -> `PASS`; no goal found -> `UNKNOWN` |
| Always-Reachable (`always_reachable` / `AG EF goal`) | Every state reaches `goal` -> `PASS`; otherwise -> `FAIL` | Explored state `s` reaches neither `goal` nor any frontier state (closed trapped subgraph) -> `FAIL`; otherwise -> `UNKNOWN` (never false `FAIL` even if `goal` was not reached yet) |
| Branching CTL (`ctl`: `AG`, `AF`, `EF`, `EG`, `AU`, `EU`, `AX`, `EX`) | Exact Kripke model check (+ non-vacuity check when `non_vacuous=true`) | Never `PASS`. Counterexample touching any frontier state or open frontier-reaching prefix -> `UNKNOWN` |
| Fair/Unfair LTL (`ltl`, `pattern_ltl`) & Liveness `health` (`partial_deadlock`, `lost_wakeup`, `wake_starvation`, `acquire_starvation`) | Exact lasso/SCC/health check | Never `PASS`. Witness touching any frontier state or open prefix -> `UNKNOWN` |

## 3. Conservative Partial-Order Reduction (POR) Policy

Ample-set POR (`select_por_steps`) reduces only thread-local, non-shared-memory operations (`Nop`, `Goto`, local assignments/branches not touching shared slots) while keeping every statement touching shared resources or contract-visible sites visible and enforcing the BFS cycle proviso (`unipn::analysis::por::select_ample_indices`).

Because standard Ample-set stuttering reduction preserves linear safety and stuttering-invariant `LTL_{-X}` rather than arbitrary branching-time, next-step, or fairness-sensitive properties, `por_options_for_contract` **conservatively disables POR** and records `por_disabled_reason` in `VerificationReport` whenever any property includes:
1. `--no-por` caller override (`disabled_by_caller (--no-por)`).
2. Next-step operators `X`, `EX`, or `AX` (`next_step_operator_present`).
3. Branching-time properties (`ctl` or `always_reachable` = `AG EF`) (`branching_time_ctl_or_ag_ef_property`).
4. Explicit LTL fairness constraints (`fair_ltl_fairness_constraints`).
5. Branching-time or fair-LTL health obligations (`partial_deadlock`, `lost_wakeup`, `wake_starvation`, `acquire_starvation`) (`health_branching_or_fair_obligation`).

## 4. Semantic Distinction & Differential Testing

- `differential_and_temporal.rs` (`cargo test --workspace --offline` inside `backends/concir`) verifies agreement between `EngineKind::Interpreter` and `EngineKind::Petri`, as well as `POR=on` vs `POR=off`, and distinguishes `AG EF` vs `AF`, `EF` vs `AG`, `EG` vs `AG`, `X`, and closed traps vs open bounded frontiers.
- `tests/test_r1_bounded_verification.py` verifies `concir-backend explore` JSON semantics end-to-end including `partial_deadlock_bystander` (`buggy` vs `fixed`) and Python triage handling of `UNKNOWN`.
