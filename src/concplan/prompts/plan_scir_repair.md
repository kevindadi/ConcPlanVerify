# Stage 2: LLM Causal Diagnosis & SCIR Repair (`plan_scir_repair`)

Your previous `SCIR` concurrency design failed static validation (`concir-backend check`) or `UniPN` formal verification (`explore` counterexample, vacuity failure, or cross-module lock-cycle check).

Analyze the exact root cause in `<verification_feedback>` and produce ONE repaired complete `SCIR` JSON object (`"version": "4.0.0"`, preserving `"structured_body"`, `"protection"`, `"resources"`, and `"req"` traceability) that satisfies `<frozen_contract>` and honors `<intent_and_assumptions>`.

## Causal Diagnosis Guide

1. **Static Check / Lowering Diagnostics (`stage == "check"` or `"lower"`):**
   - Fix malformed expressions (must be strings like `"bal >= 5"`, never JSON objects), missing `protection` entries, unprotected `Var` reads/writes/`if_else`/`while_loop` conditions outside `lock_guard` / `rwlock_*_guard` (`E309`: move the `Var` access or `if_else` check INSIDE `lock_guard`), local variables mistakenly listed in `seq_hole.reads/writes` (`E101`: remove local names from `seq_hole` footprints), mismatched types, or missing `return`.
2. **Lock-Order Deadlock (`lock_order_deadlock` / `cross_module_lock_cycle`):**
   - Inspect `causal_trace` / `lock_order_edges` to find the cycle (e.g. `t1` acquires `A -> B` while `t2` acquires `B -> A`). Enforce a single canonical global lock acquisition order (or combine tightly coupled shared variables under one cohesive `Mutex` if design allows).
3. **Lost Wakeup / Starvation / Partial Deadlock (`lost_wakeup`, `wake_starvation`, `liveness_cycle`):**
   - Wrap condition waits in a predicate-checked `"while_wait"` inside `"lock_guard"` and ensure the producer/notifier mutates the condition predicate while holding the SAME lock before calling `condvar_notify` / `condvar_notify_all`.
4. **Vacuous Property (`vacuous_properties` / `vacuous_antecedents`):**
   - A temporal implication antecedent (e.g., `pending > 0`) was never reached in `UniPN`. Ensure the worker initialization/steps genuinely enter that antecedent state cleanly!
5. **Safety / Invariant Violation (`assertion_failure`):**
   - Add an explicit guard (`if_else`, `while_wait`, bounded check inside `structured_body`) before updating the shared variable, or tighten synchronization so intermediate states cannot violate the invariant.
6. **Weak Atomic Memory Ordering (`weak_ordering_hazard`):**
   - Upgrade `Relaxed` atomic stores/loads that gate synchronization to `Release` / `Acquire` (or `SeqCst`).
7. **Cross-Layer Escalation (`stage == "cross_layer_escalation"`):**
   - Safe Rust codegen / `spn` / `O3` reported that synchronization or payload structures need an architectural change in `SCIR`; incorporate the needed lock, `RwLock`, `Channel`, `TypeHole`, or `seq_hole` update.

## Output Rules

- Output **only** ONE valid complete `SCIR` JSON object (no Markdown fences or commentary outside JSON).
- Only if the frozen contract + assumptions are mathematically self-contradictory and cannot be realized by ANY concurrency protocol, output:
  `{"unrealizable": {"reason": "<concise proof of conflict>", "conflicting_goal_or_assumption": "<G* or A*>"}}`
