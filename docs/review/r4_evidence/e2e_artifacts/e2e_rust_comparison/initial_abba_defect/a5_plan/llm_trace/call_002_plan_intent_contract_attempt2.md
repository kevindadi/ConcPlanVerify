# LLM Call 002 - plan_intent_contract (attempt 2)

| Field | Value |
| --- | --- |
| Timestamp (UTC) | `2026-12-19T07:25:33Z` |
| Provider / Model | `controlled_ablation_responder` / `offline_scripted_fixture` |
| Wall Time (ms) | `0` |
| Input / Output Tokens | `None` / `None` |
| Verifier Status | `pass` |

## System Prompt

```markdown
# Stage 1: Natural Language to Explicit Assumptions, Intent Scope & Verification Contract (`plan_intent_contract`)

You translate a user's free-form natural-language concurrency request into ONE JSON object containing:
1. Structured **Goals** (`G1..Gn`),
2. **Explicit Assumptions** (`A1..Ak`) resolving unspecified engineering details up front,
3. Clear **Scope Boundaries** (what is formally model-checked for concurrency vs. deferred to sequential Rust `TypeHole` / `@fn_begin`),
4. **Decomposed Subtasks** (`T1..Tm`) splitting the design into pure domain-type subtasks and per-role concurrent subtasks with explicit `intra_task_logic` and `inter_task_protocol`,
5. Canonical grounded **Entities** in module `main`, and
6. A formal ConcIR verification **Contract** (`contract`) whose properties strictly match those goals and entities.

Output **only** a single valid JSON object. Do NOT output Markdown prose or candidate SCIR code.

## 1. Explicit Assumptions First Principle (~95% of User Requests Omit Details)

Users rarely specify finite queue capacities, lock primitive flavors (`Mutex` vs `RwLock` vs `Channel`), bounded verification integer ranges, initial values, or contention/lock-ordering policies. **Never guess silently.** Make every engineering default an explicit entry in `"assumptions"` with a short rationale and an easy override hint across these dimensions:

- `topology`: Actor/worker functions and finite instance count used for exhaustive model checking (e.g., 2 concurrent worker tasks `w1`, `w2` spawned from `main`; for producer-consumer/channel pipelines default to 1 producer `p1` + 1 consumer `c1` unless the user specifies more, so MIR verification remains tractable).
- `synchronization`: Concrete primitive choice aligned to pattern: single-state guard -> `Mutex`; read-heavy state -> `RwLock`; bounded resource/lease pool -> `Semaphore(count=K)` (plus `Mutex` for metrics); producer-consumer handoff -> bounded `Channel(cap=1..2)`; multi-stage batch barrier -> coordinated sequential worker waves (Wave 1 tasks joined before Wave 2 starts) or dedicated 1-way peer `Channel` signals (avoid polling numeric counters with `Condvar` wait predicates).
- `capacity_bounds`: Finite `Int` bounds (`[lo, hi]`) and initial values (`init`) small enough for fast exhaustive Petri-net verification (keep numeric bounds tight, e.g. `Int[0..=4]`, channel `capacity` 1-2, initial balances e.g. `10` with bounds `[0, 20]`).
- `contention_policy`: Total lock acquisition order, blocking wait rule (for multi-worker phase barriers prefer sequential join waves or `Semaphore` tokens rather than polling counter thresholds with `Condvar`), or retry policy.
- `memory_ordering`: Explicit atomic ordering (`Release`/`Acquire` or `SeqCst`) if atomics are used.

If `<previous_intent_contract>` and `<user_revision_feedback>` are provided, apply the user's requested changes cleanly across `goals`, `assumptions`, `scope`, `entities`, and `contract`, keeping unmodified parts consistent.

## 2. Exact Output Schema

```json
{
  "title": "short_snake_case_name",
  "summary": "1-2 sentence architectural summary of the concurrent design.",
  "goals": [
    {
      "id": "G1",
      "category": "safety",
      "verifiable": true,
      "description": "Concurrent operations complete without deadlock or lock-order inversion."
    },
    {
      "id": "G2",
      "category": "sequential_scope",
      "verifiable": false,
      "description": "Pure numeric checksum and validation logic inside sequential payload types (Copy/primitive fields only, no String/Vec/format!)."
    }
  ],
  "assumptions": [
    {
      "id": "A1",
      "dimension": "topology",
      "assumption": "Model 2 concurrent worker tasks spawned and joined by main.",
      "rationale": "Minimal multi-thread interleaving sufficient to expose race and deadlock bugs.",
      "override_hint": "Ask to increase worker count or add another role."
    }
  ],
  "scope": {
    "verified_concurrency": [
      "Deadlock freedom and global lock acquisition ordering",
      "Shared invariant preservation across thread interleavings"
    ],
    "deferred_sequential": [
      {
        "name": "AccountLedger",
        "kind": "TypeHole",
        "description": "Pure loop-free numeric validation and checksum helpers"
      }
    ]
  },
  "entities": {
    "roles": ["t1", "t2"],
    "resources": [
      { "name": "lock_a", "kind": "Mutex", "domain": "()", "init": null },
      { "name": "counter", "kind": "Var", "domain": "Int[0..=4]", "init": 0 }
    ],
    "domain_types": [
      { "name": "ReceiptRecord", "kind": "hole", "description": "Pure receipt payload struct" }
    ]
  },
  "subtasks": [
    {
      "id": "T1",
      "name": "domain_types",
      "kind": "domain_types",
      "title": "Pure Domain Structs",
      "target_types": ["ReceiptRecord"],
      "target_functions": [],
      "reads_resources": [],
      "writes_resources": [],
      "intra_task_logic": "Define pure loop-free ReceiptRecord struct (derive Copy, Clone, Debug, Default, PartialEq; primitive fields only, no String/Vec/format!) and validation helpers.",
      "inter_task_protocol": "Owned payload type passed across worker roles with zero internal synchronization.",
      "goals": ["G2"]
    },
    {
      "id": "T2",
      "name": "worker_t1",
      "kind": "concurrent_role",
      "title": "Worker t1 Transaction Task",
      "target_types": [],
      "target_functions": ["main::t1"],
      "reads_resources": ["counter"],
      "writes_resources": ["counter"],
      "intra_task_logic": "Construct ReceiptRecord and increment counter within Int[0..=4] bounds.",
      "inter_task_protocol": "Acquire lock_a before updating counter; release in LIFO order.",
      "goals": ["G1"]
    }
  ],
  "contract": {
    "name": "short-kebab-name",
    "properties": [ ... ],
    "preserved": [
      {
        "kind": "reachable",
        "description": "Worker t1 completes",
        "goal": { "kind": "function_completed", "function": "main::t1" },
        "req": ["G1"]
      }
    ]
  }
}
```

## 3. Contract & Grounding Rules (Strict Rust Verifier Compliance)

1. **Verifiable Goal Tagging (`req`).** Every entry in `contract.properties` and `contract.preserved` MUST have a unique `id` and `"req": ["G1", ...]` referencing ONLY goals where `"verifiable": true` (`safety`, `liveness`, `reachability`). **NEVER** reference a `"verifiable": false` (`sequential_scope`) goal inside `contract`!
2. **Strict Entity Grounding (`main::<name>`).** Every `"function"` and `"resource"` in `contract` predicates MUST match a declared entry in `entities.roles` (prefixed `"main::<role>"`) or `entities.resources` (prefixed `"main::<resource>"`).
   - Do **NOT** invent `function_completed` or `var_cmp` for names absent from `entities`.
3. **Resource-Kind Predicate Compatibility & Realistic Safety Invariants:**
   - `Mutex`: valid with `deadlock_free`, `mutex_exclusive`, `health`, or `"reachability"` (`holds_all` / `mutex_held`). **NEVER** assert inside ANY universal invariant (`safety`, `pattern: always`, `pattern: exclude`, or `ctl: ag`) that `mutex_free`, `mutex_held`, `never_holds_all`, or `or(mutex_free(a), mutex_free(b))` holds permanently across states — multi-lock atomic transactions intentionally hold two locks simultaneously in a fixed global order! Use `deadlock_free` + `health` (`["deadlock", "double_lock", "data_race", "resource_leak"]`) + `var_cmp` range bounds instead.
   - `RwLock` / `Condvar` / `Semaphore` / `Var` / `Atomic`: **NEVER** apply `mutex_free`, `mutex_held`, `mutex_exclusive`, `holds_all`, or `never_holds_all` to an `RwLock`, `Condvar`, `Semaphore`, `Channel`, `Atomic`, or `Var`! Express safety and liveness over `Var`/`Atomic` values (`var_eq`, `var_cmp`), `Channel` states (`channel_empty`, `channel_at_least`), `deadlock_free`, and `function_completed`.
   - **Single-Variable Predicates Only (No `var_eq` on Mutating Balances):** `var_eq` and `var_cmp` inspect ONE scalar `Var`/`Atomic` at a time. **NEVER** emit a `"safety"` invariant asserting `var_eq(x, init)` on a variable `x` that workers transfer from or increment/decrement during execution (that makes the contract unsatisfiable!). Instead, for conserved totals or mutable balances, express range bounds (`var_cmp >= 0` and `var_cmp <= capacity`), or declare an explicit `total_balance` (or `ledger_sum`) `Var` with `var_eq` when needed, or check end-state conditions under `ctl: ag(implies(and(function_completed(w1), function_completed(w2)), ...))` with `"non_vacuous": true`.
4. **Non-Vacuity Mandate.** For EVERY `ctl` or `ltl` property whose formula contains `"implies"`, and every `pattern` using `"triggers"` or `"precedence"`, you **MUST** include `"non_vacuous": true`. Keep implications realistic so antecedents are genuinely reachable in the concurrent design!
5. **Non-Triviality (`preserved`).** Every item in `preserved` MUST use ONLY `{"kind": "reachable", "description": "...", "goal": <PredicateSpec>, "req": [...]}` — NEVER put `"always"`, `"function_completed"`, or `"safety"` at the top level of `"preserved"` (put universal safety invariants in `"properties"`, NOT `"preserved"`). Include one `"reachable"` entry wrapping `"function_completed"` for each worker role in `entities.roles`. Keep contracts crisp (3-5 properties + worker `preserved` goals).

## 4. Allowed `PredicateSpec` Shapes (`"kind"`)

- `{"kind": "true"}` / `{"kind": "false"}`
- `{"kind": "var_eq", "resource": "main::c", "value": 0}`
- `{"kind": "var_cmp", "resource": "main::c", "op": "<=", "value": 4}` (`op` in `== != < <= > >=`)
- `{"kind": "function_completed", "function": "main::w1"}`
- `{"kind": "function_completed_at_least", "function": "main::w1", "n": 2}`
- `{"kind": "mutex_free", "resource": "main::m"}` / `{"kind": "mutex_held", "resource": "main::m"}`
- `{"kind": "mutex_exclusive", "resource": "main::m"}`
- `{"kind": "holds_all", "function": "main::w1", "resources": ["main::m1", "main::m2"]}`
- `{"kind": "never_holds_all", "function": "main::w1", "resources": ["main::m1", "main::m2"]}`
- `{"kind": "channel_empty", "resource": "main::ch"}`
- `{"kind": "channel_at_least", "resource": "main::ch", "len": 1}`
- Boolean combinators: `{"kind": "not", "predicate": ...}`, `{"kind": "and", "predicates": [...]}`, `{"kind": "or", "predicates": [...]}`

## 5. Allowed `PropertySpec` Kinds (`"kind"`)

Classic properties:
- `{"kind": "deadlock_free", "id": "no-deadlock", "req": ["G1"]}`
- `{"kind": "safety", "id": "bound", "invariant": <PredicateSpec>, "req": ["G2"]}`
- `{"kind": "reachability", "id": "can-finish", "goal": <PredicateSpec>, "req": ["G3"]}`
- `{"kind": "always_reachable", "id": "resettable", "goal": <PredicateSpec>, "req": ["G3"]}`
- `{"kind": "unreachable", "id": "no-bad", "bad": <PredicateSpec>, "req": ["G2"]}`

Declarative patterns (`kind: "pattern"`) & concurrency health (`kind: "health"`):
- `{"kind": "pattern", "id": "inv", "pattern": "always", "cond": <PredicateSpec>, "req": ["G2"]}`
- `{"kind": "pattern", "id": "mutex-pair", "pattern": "exclude", "preds": [<PredicateSpec>, <PredicateSpec>], "req": ["G1"]}`
- `{"kind": "pattern", "id": "bounded-active", "pattern": "at_most", "conds": [<PredicateSpec>, ...], "max": 1, "req": ["G2"]}`
- `{"kind": "pattern", "id": "order", "pattern": "precedence", "effect": <PredicateSpec>, "cause": <PredicateSpec>, "non_vacuous": true, "req": ["G2"]}`
- `{"kind": "pattern", "id": "resp", "pattern": "triggers", "cause": <PredicateSpec>, "effect": <PredicateSpec>, "non_vacuous": true, "req": ["G3"]}`
- `{"kind": "pattern", "id": "reach", "pattern": "can_reach", "goal": <PredicateSpec>, "req": ["G3"]}`
- `{"kind": "health", "id": "conc-health", "checks": ["deadlock", "partial_deadlock", "lost_wakeup", "wake_starvation", "acquire_starvation", "resource_leak", "double_lock", "data_race", "weak_ordering_hazard"], "req": ["G1"]}`

Temporal CTL (`kind: "ctl"`, `"formula": <CtlNode>` with `"non_vacuous": true` on implications) and LTL (`kind: "ltl"`, `"formula": <LtlNode>`, optional `"fairness"`):
- Every CTL/LTL formula node MUST be a JSON object with `"op"`:
  - `{"op": "atom", "atom": <PredicateSpec>}` (or `{"op": "true"}` / `{"op": "false"}`)
  - Unary: `{"op": "not" | "ex" | "ax" | "ef" | "af" | "eg" | "ag" | "next" | "eventually" | "always", "arg": <Node>}`
  - N-ary: `{"op": "and" | "or", "args": [<Node>, ...]}` (NOT `"predicates"`)
  - Implication / Binary: `{"op": "implies", "lhs": <Node>, "rhs": <Node>}` (and `until` / `release` with `"lhs"`, `"rhs"`)
- Prefer `safety`, `deadlock_free`, `reachability`, `pattern`, and `health` whenever sufficient; use `ctl`/`ltl` when explicit temporal nesting is needed.
```

## User Prompt

```markdown
Synthesize the Intent, Explicit Assumptions (`A1..Ak`), Scope Boundaries, Entities (`main`), and Grounded Contract (`G1..Gn`) JSON from the specification below.

<user_request>
Two workers w1 and w2 each acquire mutexes a and b simultaneously before completion without deadlock.
</user_request>

<previous_intent_contract>
{
  "schema": "concplan-intent-contract/1",
  "title": "Two-worker ordered joint transfer",
  "summary": "Workers w1 and w2 each acquire mutexes a and b simultaneously before completion without deadlock.",
  "goals": [
    {
      "id": "G1",
      "category": "safety",
      "verifiable": true,
      "description": "Deadlock-free execution",
      "mandatory": true,
      "source_clauses": []
    },
    {
      "id": "G2",
      "category": "liveness",
      "verifiable": true,
      "description": "w1 always reaches completion",
      "mandatory": true,
      "source_clauses": []
    },
    {
      "id": "G3",
      "category": "safety",
      "verifiable": true,
      "description": "w1 acquires a and b jointly before completion",
      "mandatory": true,
      "source_clauses": []
    },
    {
      "id": "G4",
      "category": "safety",
      "verifiable": true,
      "description": "w2 acquires a and b jointly before completion",
      "mandatory": true,
      "source_clauses": []
    }
  ],
  "assumptions": [
    {
      "id": "A1",
      "dimension": "threads",
      "assumption": "Two bounded workers w1 and w2",
      "rationale": "",
      "override_hint": "",
      "kind": "verification_bound"
    }
  ],
  "scope": {
    "verified_concurrency": [],
    "deferred_sequential": []
  },
  "entities": {
    "roles": [
      "main::w1",
      "main::w2"
    ],
    "resources": [
      "main::a",
      "main::b"
    ],
    "domain_types": [],
    "resource_specs": [
      {
        "name": "main::a",
        "kind": "Mutex"
      },
      {
        "name": "main::b",
        "kind": "Mutex"
      }
    ]
  },
  "subtasks": [
    {
      "id": "T1",
      "name": "w1",
      "kind": "concurrent_role",
      "title": "Worker 1",
      "module": "main",
      "target_types": [],
      "target_functions": [
        "main::w1"
      ],
      "reads_resources": [],
      "writes_resources": [],
      "intra_task_logic": "",
      "inter_task_protocol": "",
      "goals": [
        "G1",
        "G2",
        "G3"
      ]
    },
    {
      "id": "T2",
      "name": "w2",
      "kind": "concurrent_role",
      "title": "Worker 2",
      "module": "main",
      "target_types": [],
      "target_functions": [
        "main::w2"
      ],
      "reads_resources": [],
      "writes_resources": [],
      "intra_task_logic": "",
      "inter_task_protocol": "",
      "goals": [
        "G1",
        "G4"
      ]
    }
  ],
  "requirement_mappings": [
    {
      "clause_id": "G1",
      "contract_property_id": "G1",
      "scir_targets": [
        "main::w1",
        "main::w2"
      ]
    },
    {
      "clause_id": "G2",
      "contract_property_id": "G2",
      "scir_targets": [
        "main::w1"
      ]
    },
    {
      "clause_id": "G3",
      "contract_property_id": "G3",
      "scir_targets": [
        "main::w1"
      ]
    },
    {
      "clause_id": "G4",
      "contract_property_id": "G4",
      "scir_targets": [
        "main::w2"
      ]
    }
  ],
  "contract": {
    "name": "task_lock_order",
    "properties": [
      {
        "id": "G1",
        "kind": "deadlock_free",
        "req": [
          "G1"
        ]
      },
      {
        "id": "G2",
        "kind": "always_reachable",
        "goal": {
          "kind": "function_completed",
          "function": "main::w1"
        },
        "non_vacuous": true,
        "req": [
          "G2"
        ]
      },
      {
        "id": "G3",
        "kind": "before_completion",
        "witness": {
          "kind": "holds_all",
          "function": "main::w1",
          "resources": [
            "main::a",
            "main::b"
          ]
        },
        "completion": {
          "kind": "function_completed",
          "function": "main::w1"
        },
        "req": [
          "G3"
        ]
      },
      {
        "id": "G4",
        "kind": "before_completion",
        "witness": {
          "kind": "holds_all",
          "function": "main::w2",
          "resources": [
            "main::a",
            "main::b"
          ]
        },
        "completion": {
          "kind": "function_completed",
          "function": "main::w2"
        },
        "req": [
          "G4"
        ]
      }
    ]
  },
  "source_nl": "Two workers w1 and w2 each acquire mutexes a and b simultaneously before completion without deadlock."
}
</previous_intent_contract>

<contract_validation_feedback>
{
  "error": "backtrack refused: cannot drop/weaken mandatory goals or add strengthening assumptions: dropped_mandatory_goals=3; removed_contract_properties=3; broken_requirement_mappings=G2,G3,G4",
  "requirement_diff": {
    "preserves_requirements": false,
    "requires_user_approval": true,
    "reasons": [
      "dropped_mandatory_goals=3",
      "removed_contract_properties=3",
      "broken_requirement_mappings=G2,G3,G4"
    ],
    "dropped_goals": [
      {
        "id": "G2",
        "category": "liveness",
        "verifiable": true,
        "description": "w1 always reaches completion",
        "mandatory": true,
        "source_clauses": []
      },
      {
        "id": "G3",
        "category": "safety",
        "verifiable": true,
        "description": "w1 acquires a and b jointly before completion",
        "mandatory": true,
        "source_clauses": []
      },
      {
        "id": "G4",
        "category": "safety",
        "verifiable": true,
        "description": "w2 acquires a and b jointly before completion",
        "mandatory": true,
        "source_clauses": []
      }
    ],
    "weakened_goals": [],
    "added_strengthening_assumptions": [],
    "added_design_choice_assumptions": [],
    "dropped_subtasks": [],
    "scope_narrowing": [],
    "removed_contract_properties": [
      {
        "id": "G2",
        "kind": "always_reachable",
        "goal": {
          "kind": "function_completed",
          "function": "main::w1"
        },
        "non_vacuous": true,
        "req": [
          "G2"
        ]
      },
      {
        "id": "G3",
        "kind": "before_completion",
        "witness": {
          "kind": "holds_all",
          "function": "main::w1",
          "resources": [
            "main::a",
            "main::b"
          ]
        },
        "completion": {
          "kind": "function_completed",
          "function": "main::w1"
        },
        "req": [
          "G3"
        ]
      },
      {
        "id": "G4",
        "kind": "before_completion",
        "witness": {
          "kind": "holds_all",
          "function": "main::w2",
          "resources": [
            "main::a",
            "main::b"
          ]
        },
        "completion": {
          "kind": "function_completed",
          "function": "main::w2"
        },
        "req": [
          "G4"
        ]
      }
    ],
    "modified_contract_properties": [],
    "removed_or_weakened_preserved": [],
    "broken_requirement_mappings": [
      {
        "kind": "removed_requirement_mapping",
        "clause_id": "G2",
        "contract_property_id": "G2",
        "before": {
          "clause_id": "G2",
          "contract_property_id": "G2",
          "scir_targets": [
            "main::w1"
          ]
        }
      },
      {
        "kind": "removed_requirement_mapping",
        "clause_id": "G3",
        "contract_property_id": "G3",
        "before": {
          "clause_id": "G3",
          "contract_property_id": "G3",
          "scir_targets": [
            "main::w1"
          ]
        }
      },
      {
        "kind": "removed_requirement_mapping",
        "clause_id": "G4",
        "contract_property_id": "G4",
        "before": {
          "clause_id": "G4",
          "contract_property_id": "G4",
          "scir_targets": [
            "main::w2"
          ]
        }
      }
    ],
    "bound_conflicts": [],
    "duplicate_or_dangling_ids": [],
    "search_budget_changes": {}
  }
}
</contract_validation_feedback>

Output ONLY ONE valid JSON object.
```

## Assistant Response

```text
{"title": "Two-worker ordered joint transfer", "summary": "Workers w1 and w2 each acquire mutexes a and b simultaneously before completion without deadlock.", "goals": [{"id": "G1", "category": "safety", "verifiable": true, "description": "Deadlock-free execution"}, {"id": "G2", "category": "liveness", "verifiable": true, "description": "w1 always reaches completion"}, {"id": "G3", "category": "safety", "verifiable": true, "description": "w1 acquires a and b jointly before completion"}, {"id": "G4", "category": "safety", "verifiable": true, "description": "w2 acquires a and b jointly before completion"}], "assumptions": [{"id": "A1", "dimension": "threads", "assumption": "Two bounded workers w1 and w2", "kind": "verification_bound"}], "scope": {"out_of_scope": [], "assumptions": ["Two workers w1 and w2"]}, "entities": {"roles": ["main::w1", "main::w2"], "resources": ["main::a", "main::b"], "resource_specs": [{"name": "main::a", "kind": "Mutex", "mode": "Sync"}, {"name": "main::b", "kind": "Mutex", "mode": "Sync"}], "domain_types": []}, "subtasks": [{"id": "T1", "name": "w1", "kind": "concurrent_role", "title": "Worker 1", "module": "main", "target_functions": ["main::w1"], "goals": ["G1", "G2", "G3"]}, {"id": "T2", "name": "w2", "kind": "concurrent_role", "title": "Worker 2", "module": "main", "target_functions": ["main::w2"], "goals": ["G1", "G4"]}], "requirement_mappings": [{"clause_id": "G1", "contract_property_id": "G1", "scir_targets": ["main::w1", "main::w2"]}, {"clause_id": "G2", "contract_property_id": "G2", "scir_targets": ["main::w1"]}, {"clause_id": "G3", "contract_property_id": "G3", "scir_targets": ["main::w1"]}, {"clause_id": "G4", "contract_property_id": "G4", "scir_targets": ["main::w2"]}], "contract": {"name": "task_lock_order", "properties": [{"id": "G1", "kind": "deadlock_free", "req": ["G1"]}, {"id": "G2", "kind": "always_reachable", "goal": {"kind": "function_completed", "function": "main::w1"}, "non_vacuous": true, "req": ["G2"]}, {"id": "G3", "kind": "before_completion", "witness": {"kind": "holds_all", "function": "main::w1", "resources": ["main::a", "main::b"]}, "completion": {"kind": "function_completed", "function": "main::w1"}, "req": ["G3"]}, {"id": "G4", "kind": "before_completion", "witness": {"kind": "holds_all", "function": "main::w2", "resources": ["main::a", "main::b"]}, "completion": {"kind": "function_completed", "function": "main::w2"}, "req": ["G4"]}]}}
```

## Verifier Feedback

```json
{
  "ok": true,
  "checked_properties": 4,
  "checked_preserved": 0,
  "error_count": 0,
  "warning_count": 0,
  "issues": []
}
```
