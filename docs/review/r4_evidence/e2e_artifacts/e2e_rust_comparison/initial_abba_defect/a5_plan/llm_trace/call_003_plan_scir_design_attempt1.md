# LLM Call 003 - plan_scir_design (attempt 1)

| Field | Value |
| --- | --- |
| Timestamp (UTC) | `2026-12-19T07:25:34Z` |
| Provider / Model | `controlled_ablation_responder` / `offline_scripted_fixture` |
| Wall Time (ms) | `0` |
| Input / Output Tokens | `None` / `None` |
| Verifier Status | `cross_module_lock_cycle` |

## System Prompt

```markdown
# ConcIR / SCIR Concurrency Design Prompt

You synthesize ONE verifiable Structured ConcIR (`SCIR`) model as a single JSON object implementing the user's requirements, explicit assumptions, grounded entity table, and frozen formal contract.

A formal model checker (`concir-backend` + `UniPN`) lowers, statically validates, and exhaustively explores your `SCIR` model (including Ample-set POR, CTL/LTL + non-vacuity checks, and higher-order `BugKind` checks).

Output **only** the JSON object.

## 1. Core Principles

- **Model concurrency, not business logic.** Represent threads, locks (`Mutex`, `RwLock`), condition variables, semaphores, bounded channels, atomics (with explicit `MemoryOrdering`), and the shared state variables (`Var`) that govern synchronization and invariants.
- **Follow the Grounded Symbol Table & Decomposed Subtasks.** Every worker role, synchronization primitive, bounded `Int` domain (`[lo, hi]`), initial value (`init`), `domain_types` item, and decomposed subtask (`T1..Tm`) declared in `<intent_and_assumptions>` MUST be faithfully realized in module `"main"` (with `"main::<name>"` FQNs matching `<frozen_contract>`), implementing every subtask's `intra_task_logic` (via bounded control flow + `seq_hole`s/`TypeHole`s) and `inter_task_protocol` (via locks/channels/condvars/semaphores/atomics).
- **Delegate sequential work cleanly to `seq_hole` and `TypeDef` (`Hole`).**
  - Put domain-specific sequential updates inside `"seq_hole"` with accurate `reads`, `writes`, `updates_modeled`, `expected_type`, and `"req": ["G..."]` goal tags. (`reads`, `writes`, and `updates_modeled` MUST reference ONLY declared shared module `resources` — NEVER list function `locals` such as `channel_recv` `dst` variables.)
  - Put opaque pure business structs in module `"types"` with `{"Hole": {"description": "...", "req": ["G..."]}}` (rendered to `src/domain.rs` as `TypeHole`s later).
- **Traceability (`req`).** Attach `"req": ["G1", ...]` tags matching the Goal IDs (`G1..Gn`) from `<intent_and_assumptions>` onto modules, types, resources, functions, blocks, and statements.
- **Always prefer `structured_body` (`SCIR`) over manual `branch`/`goto` `sid` wiring.** `concir-backend lower` lowers `structured_body` cleanly and preserves LIFO lock guard unwinding on every exit/return.
- **No vacuous models.** Every CTL/LTL implication antecedent or `triggers`/`precedence` cause in `<frozen_contract>` MUST be reachable along valid executions.
- **Keep `seq_hole` `expected_type` MIR-friendly.** Use `"()"`, `"i64"`, `"bool"`, or a declared `TypeHole` struct name (avoid `"String"`).

## 2. Structured Function Body (`structured_body`)

Each function carries `"name"`, `"kind": "normal"`, optional `"form": "closure"`, optional `"req": ["G..."]`, and `"structured_body"`: `[StructuredStmt, ...]`. Every `StructuredStmt` carries `"id"` (unique in function, e.g. `"b1"`), `"kind"`, and optional `"req"`:

| kind | fields | lowered semantics |
| --- | --- | --- |
| `lock_guard` | `id`, `resource`, `body` (`[StructuredStmt]`), optional `req` | Auto-inserts `mutex_lock(resource)` on entry and `mutex_unlock(resource)` on normal exit AND early `return` in LIFO order. |
| `rwlock_read_guard` | `id`, `resource`, `body` (`[StructuredStmt]`), optional `req` | Auto-inserts `rwlock_read(resource)` on entry and LIFO `rwlock_unlock(resource)` on exit/return. |
| `rwlock_write_guard` | `id`, `resource`, `body` (`[StructuredStmt]`), optional `req` | Auto-inserts `rwlock_write(resource)` on entry and LIFO `rwlock_unlock(resource)` on exit/return. |
| `if_else` | `id`, `cond`, `then_body`, optional `else_body`, optional `req` | Structured conditional. `cond` MUST be a string expression (e.g. `"bal_a >= 5"` or `"!ready"`). |
| `while_loop` | `id`, `cond`, `body`, optional `req` | Bounded loop (must terminate!). `cond` MUST be a string expression. |
| `while_wait` | `id`, `cond`, `condvar`, `lock`, optional `body`, optional `req` | Predicate-guarded wait loop inside `lock_guard` on `lock`: while `cond` holds, executes optional `body` then `condvar_wait(condvar, lock)`. `cond` MUST be a string expression. |
| `stmt` | `id`, `op`, optional `req` | Single flat CIR op: `assign_local`, `write_shared`, `read_shared`, `condvar_notify`, `condvar_notify_all`, `channel_send`, `channel_recv`, `semaphore_acquire`, `semaphore_release`, `atomic_load`, `atomic_store`, `atomic_cas`, `call`, `spawn`, `join`, `scope`, `return`, `seq_hole`, `nop`. |

## 3. Domain Types (`types`) & Resources

- **Module `types`:**
  ```json
  "types": [
    {
      "name": "ReceiptRecord",
      "type": { "Hole": { "description": "Pure transaction receipt payload", "req": ["G2"] } }
    }
  ]
  ```
- **Resources (`Mutex`, `RwLock`, `Condvar`, `Semaphore`, `Channel`, `Var`, `Atomic`):**
  - `Mutex`: `{"name": "m", "kind": "sync", "type": "Mutex", "mode": "Sync", "req": ["G1"]}` (optional `"base": "<TypeName>"`)
  - `RwLock`: `{"name": "rw", "kind": "sync", "type": "RwLock", "mode": "Sync", "req": ["G1"]}`
  - `Condvar`: `{"name": "cv", "kind": "sync", "type": "Condvar", "mode": "Sync", "req": ["G1"]}`
  - `Semaphore`: `{"name": "sem", "kind": "sync", "type": "Semaphore", "mode": "Sync", "count": 2, "req": ["G1"]}` (use `"count"`, never `"permits"`)
  - `Channel`: `{"name": "ch", "kind": "sync", "type": "Channel", "mode": "Sync", "base": "Int", "capacity": 4, "req": ["G1"]}` (`base` must be `"Int"`, `{"Int": [lo, hi]}`, or `"Bool"` — never a `TypeHole`; `channel_recv` uses `{"kind": "channel_recv", "channel": "main::ch", "dst": "_"}` or a declared variable in `"locals"`, NEVER `"target"`)
  - `Var` / `Atomic`: `{"name": "bal_a", "kind": "var", "type": "Var", "base": {"Int": [0, 20]}, "init": 10, "req": ["G2"]}`
- **Protection & Ordering Invariants:**
  - Declare `"protection": [{"var": "<var_name>", "lock": "<lock_name>"}]` (STRICTLY ONLY `"var"` and `"lock"` keys — NEVER put `"req"` inside `"protection"` entries!) for EVERY shared `Var` accessed by concurrent workers.
  - Only mutate or read a protected `Var` (including `seq_hole.updates_modeled` targets/reads AND `if_else`/`while_loop`/`while_wait` `cond` expressions, `read_shared`, and `write_shared`) while holding its protecting `lock_guard` or `rwlock_write_guard` (reads allowed under `rwlock_read_guard`) — NEVER access or test a protected `Var` after the guard exits (`E309`).
  - Maintain a **strict global lock acquisition order** across ALL functions when multiple locks can be held simultaneously (no AB/BA lock cycles).
  - Atomic ops (`atomic_load`, `atomic_store`, `atomic_cas`) should include explicit `"ordering": "Relaxed" | "Acquire" | "Release" | "AcqRel" | "SeqCst"` (use `Release` for writes paired with `Acquire` reads, or `SeqCst`, to avoid `WeakOrderingHazard`).
  - Every worker function spawned by `scope` or `spawn` MUST end with a reachable `{"kind": "stmt", "op": {"kind": "return"}}`.
- For **multi-worker phase barriers** (Stage 1 must complete across all workers before Stage 2 starts), use sequential `scope` waves in `main` (Wave 1 `scope` joins BEFORE Wave 2 `scope` starts, e.g. `scope([main::w1_s1, main::w2_s1])` then `scope([main::w1_s2, main::w2_s2])`) OR dedicated directional peer `Channel(capacity=1)` signals (`w1` sends `w1_done` & recvs `w2_done`; NEVER share one bidirectional `Channel`). For **bounded resource/lease pools (capacity `K`)**, use `Semaphore(count=K)` (`semaphore_acquire` / `semaphore_release`), NEVER a counter-polling `while_wait(cv, lock, cond: count >= K)` loop (static MIR extraction abstracts integer loop conditions and introduces false wait-deadlocks).

## 4. Complete Minimal SCIR Example

```json
{
  "program": "bounded_counter",
  "version": "4.0.0",
  "entry": "main::main",
  "modules": [
    {
      "name": "main",
      "req": ["G1", "G2"],
      "provides": { "resources": ["m", "c"], "functions": ["main", "w1", "w2"] },
      "requires": { "resources": [], "functions": [] },
      "resources": [
        { "name": "m", "kind": "sync", "type": "Mutex", "mode": "Sync", "req": ["G1"] },
        { "name": "c", "kind": "var", "type": "Var", "base": { "Int": [0, 2] }, "init": 0, "req": ["G2"] }
      ],
      "protection": [{ "var": "c", "lock": "m" }],
      "functions": [
        {
          "name": "w1",
          "kind": "normal",
          "form": "closure",
          "req": ["G2"],
          "structured_body": [
            {
              "id": "b1",
              "kind": "lock_guard",
              "resource": "main::m",
              "req": ["G1"],
              "body": [
                {
                  "id": "b2",
                  "kind": "stmt",
                  "req": ["G2"],
                  "op": {
                    "kind": "seq_hole",
                    "id": "h_inc_1",
                    "desc": "increment shared counter",
                    "reads": ["main::c"],
                    "writes": ["main::c"],
                    "updates_modeled": [{ "target": "main::c", "expr": "c + 1" }],
                    "expected_type": "()",
                    "req": ["G2"]
                  }
                }
              ]
            },
            { "id": "b3", "kind": "stmt", "op": { "kind": "return" } }
          ]
        },
        {
          "name": "w2",
          "kind": "normal",
          "form": "closure",
          "req": ["G2"],
          "structured_body": [
            {
              "id": "b1",
              "kind": "lock_guard",
              "resource": "main::m",
              "req": ["G1"],
              "body": [
                {
                  "id": "b2",
                  "kind": "stmt",
                  "req": ["G2"],
                  "op": {
                    "kind": "seq_hole",
                    "id": "h_inc_2",
                    "desc": "increment shared counter",
                    "reads": ["main::c"],
                    "writes": ["main::c"],
                    "updates_modeled": [{ "target": "main::c", "expr": "c + 1" }],
                    "expected_type": "()",
                    "req": ["G2"]
                  }
                }
              ]
            },
            { "id": "b3", "kind": "stmt", "op": { "kind": "return" } }
          ]
        },
        {
          "name": "main",
          "kind": "normal",
          "structured_body": [
            { "id": "b1", "kind": "stmt", "op": { "kind": "scope", "funcs": ["main::w1", "main::w2"] } },
            { "id": "b2", "kind": "stmt", "op": { "kind": "return" } }
          ]
        }
      ]
    }
  ]
}
```
```

## User Prompt

```markdown
<user_request>
Two workers w1 and w2 each acquire mutexes a and b simultaneously before completion without deadlock.
</user_request>

<intent_and_assumptions>
# Two-worker ordered joint transfer

Workers w1 and w2 each acquire mutexes a and b simultaneously before completion without deadlock.

## Goals
- **G1** [V] (safety): Deadlock-free execution
- **G2** [V] (liveness): w1 always reaches completion
- **G3** [V] (safety): w1 acquires a and b jointly before completion
- **G4** [V] (safety): w2 acquires a and b jointly before completion

## Explicit Assumptions
- **A1** (threads): Two bounded workers w1 and w2

## Grounded Entities (`main` module)
- Roles: main::w1, main::w2
- Resources: main::a (Mutex), main::b (Mutex)

## Decomposed Subtasks
- **T1** (`concurrent_role`, targets=main::w1): intra=`n/a`; inter=`n/a`
- **T2** (`concurrent_role`, targets=main::w2): intra=`n/a`; inter=`n/a`
</intent_and_assumptions>

<frozen_contract>
{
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
      "goal": {
        "function": "main::w1",
        "kind": "function_completed"
      },
      "id": "G2",
      "kind": "always_reachable",
      "non_vacuous": true,
      "req": [
        "G2"
      ]
    },
    {
      "completion": {
        "function": "main::w1",
        "kind": "function_completed"
      },
      "id": "G3",
      "kind": "before_completion",
      "req": [
        "G3"
      ],
      "witness": {
        "function": "main::w1",
        "kind": "holds_all",
        "resources": [
          "main::a",
          "main::b"
        ]
      }
    },
    {
      "completion": {
        "function": "main::w2",
        "kind": "function_completed"
      },
      "id": "G4",
      "kind": "before_completion",
      "req": [
        "G4"
      ],
      "witness": {
        "function": "main::w2",
        "kind": "holds_all",
        "resources": [
          "main::a",
          "main::b"
        ]
      }
    }
  ]
}
</frozen_contract>

Output ONLY ONE complete valid SCIR JSON object.
```

## Assistant Response

```text
{"program": "task_lock_order", "version": "4.0.0", "entry": "main::main", "modules": [{"name": "main", "provides": {"resources": ["a", "b"], "functions": ["main", "w1", "w2"]}, "requires": {"resources": [], "functions": []}, "resources": [{"name": "a", "kind": "sync", "type": "Mutex", "mode": "Sync"}, {"name": "b", "kind": "sync", "type": "Mutex", "mode": "Sync"}], "protection": [], "functions": [{"name": "main", "kind": "normal", "body": [{"sid": "s1", "kind": "spawn", "handle": "h1", "func": "w1"}, {"sid": "s2", "kind": "spawn", "handle": "h2", "func": "w2"}, {"sid": "s3", "kind": "join", "handle": "h1"}, {"sid": "s4", "kind": "join", "handle": "h2"}, {"sid": "s5", "kind": "return"}]}, {"name": "w1", "kind": "normal", "body": [{"sid": "s1", "kind": "mutex_lock", "resource": "a"}, {"sid": "s2", "kind": "mutex_lock", "resource": "b"}, {"sid": "s3", "kind": "mutex_unlock", "resource": "b"}, {"sid": "s4", "kind": "mutex_unlock", "resource": "a"}, {"sid": "s5", "kind": "return"}]}, {"name": "w2", "kind": "normal", "body": [{"sid": "s1", "kind": "mutex_lock", "resource": "b"}, {"sid": "s2", "kind": "mutex_lock", "resource": "a"}, {"sid": "s3", "kind": "mutex_unlock", "resource": "a"}, {"sid": "s4", "kind": "mutex_unlock", "resource": "b"}, {"sid": "s5", "kind": "return"}]}]}]}
```

## Verifier Feedback

```json
{
  "stage": "summarize",
  "status": "fail",
  "summary": {
    "schema": "concir-module-summary/1",
    "program": "task_lock_order",
    "cross_module_lock_cycle": true,
    "lock_cycles": [
      [
        "main::a",
        "main::b"
      ]
    ],
    "modules": [
      {
        "name": "main",
        "provides": {
          "resources": [
            "a",
            "b"
          ],
          "functions": [
            "main",
            "w1",
            "w2"
          ],
          "types": []
        },
        "requires": {
          "resources": [],
          "functions": [],
          "types": []
        },
        "lock_order_edges": [
          {
            "first": "main::a",
            "second": "main::b",
            "function": "w1"
          },
          {
            "first": "main::b",
            "second": "main::a",
            "function": "w2"
          }
        ],
        "quotient_states": [
          {
            "id": 0,
            "function": "main",
            "entry": true,
            "accepting": false
          },
          {
            "id": 1,
            "function": "main",
            "entry": false,
            "accepting": false
          },
          {
            "id": 2,
            "function": "main",
            "entry": false,
            "accepting": false
          },
          {
            "id": 3,
            "function": "main",
            "entry": false,
            "accepting": false
          },
          {
            "id": 4,
            "function": "main",
            "entry": false,
            "accepting": true
          },
          {
            "id": 5,
            "function": "w1",
            "entry": true,
            "accepting": false
          },
          {
            "id": 6,
            "function": "w1",
            "entry": false,
            "accepting": false
          },
          {
            "id": 7,
            "function": "w1",
            "entry": false,
            "accepting": false
          },
          {
            "id": 8,
            "function": "w1",
            "entry": false,
            "accepting": false
          },
          {
            "id": 9,
            "function": "w1",
            "entry": false,
            "accepting": true
          },
          {
            "id": 10,
            "function": "w2",
            "entry": true,
            "accepting": false
          },
          {
            "id": 11,
            "function": "w2",
            "entry": false,
            "accepting": false
          },
          {
            "id": 12,
            "function": "w2",
            "entry": false,
            "accepting": false
          },
          {
            "id": 13,
            "function": "w2",
            "entry": false,
            "accepting": false
          },
          {
            "id": 14,
            "function": "w2",
            "entry": false,
            "accepting": true
          }
        ],
        "quotient_transitions": [
          {
            "from": 0,
            "to": 1,
            "op": "spawn",
            "resource": "main::w1",
            "function": "main"
          },
          {
            "from": 1,
            "to": 2,
            "op": "spawn",
            "resource": "main::w2",
            "function": "main"
          },
          {
            "from": 2,
            "to": 3,
            "op": "join",
            "resource": "h1",
            "function": "main"
          },
          {
            "from": 3,
            "to": 4,
            "op": "join",
            "resource": "h2",
            "function": "main"
          },
          {
            "from": 5,
            "to": 6,
            "op": "mutex_lock",
            "resource": "main::a",
            "function": "w1"
          },
          {
            "from": 6,
            "to": 7,
            "op": "mutex_lock",
            "resource": "main::b",
            "function": "w1"
          },
          {
            "from": 7,
            "to": 8,
            "op": "mutex_unlock",
            "resource": "main::b",
            "function": "w1"
          },
          {
            "from": 8,
            "to": 9,
            "op": "mutex_unlock",
            "resource": "main::a",
            "function": "w1"
          },
          {
            "from": 10,
            "to": 11,
            "op": "mutex_lock",
            "resource": "main::b",
            "function": "w2"
          },
          {
            "from": 11,
            "to": 12,
            "op": "mutex_lock",
            "resource": "main::a",
            "function": "w2"
          },
          {
            "from": 12,
            "to": 13,
            "op": "mutex_unlock",
            "resource": "main::a",
            "function": "w2"
          },
          {
            "from": 13,
            "to": 14,
            "op": "mutex_unlock",
            "resource": "main::b",
            "function": "w2"
          }
        ],
        "cross_module_lock_cycle": true
      }
    ]
  },
  "triage": {
    "triage_category": "lock_order_deadlock",
    "can_deterministic_repair": true,
    "implicated_functions": [],
    "causal_trace": [],
    "summary_note": ""
  }
}
```
