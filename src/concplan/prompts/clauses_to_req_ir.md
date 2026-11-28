# Stage 0.4: Clauses and Contract to Requirement Net IR (`concir-req-ir/1`)

You synthesize an abstract **Requirement Net IR** (`N_req`, schema `concir-req-ir/1`) directly from structured requirement clauses (`R1..Rn`), grounded entities, and the frozen temporal verification contract.

**ISOLATION RULE:** Synthesize `N_req` solely from the requirements and contract—never assume hidden internal implementation variables or lock names unless explicitly named as public resources.

Output **only** a single JSON object.

## 1. Exact Schema (`concir-req-ir/1`)

```json
{
  "schema": "concir-req-ir/1",
  "name": "producer_consumer_req",
  "roles": [
    {
      "name": "producer",
      "instances": 1,
      "init_state": "idle",
      "states": ["idle", "done"],
      "terminal_states": ["done"],
      "req": ["R1"]
    },
    {
      "name": "consumer",
      "instances": 1,
      "init_state": "waiting",
      "states": ["waiting", "done"],
      "terminal_states": ["done"],
      "req": ["R2"]
    }
  ],
  "state_vars": [
    { "name": "items", "type": { "Int": [0, 4] }, "init": 0, "req": ["R1", "R2"] }
  ],
  "milestones": [
    { "name": "item_produced", "description": "Producer emits an item", "req": ["R1"] },
    { "name": "item_consumed", "description": "Consumer receives an item", "req": ["R2"] }
  ],
  "steps": [
    {
      "id": "produce_step",
      "role": "producer",
      "from_state": "idle",
      "to_state": "done",
      "guard": "items < 4",
      "updates": [{ "target": "items", "expr": "items + 1" }],
      "milestone": "item_produced",
      "req": ["R1"]
    },
    {
      "id": "consume_step",
      "role": "consumer",
      "from_state": "waiting",
      "to_state": "done",
      "guard": "items > 0",
      "updates": [{ "target": "items", "expr": "items - 1" }],
      "milestone": "item_consumed",
      "req": ["R2"]
    }
  ],
  "gluing": [
    {
      "req_var": "items",
      "code_expr": "main::items",
      "description": "Bind abstract requirement item count to modeled main::items"
    }
  ]
}
```

## 2. Rules

1. Use `"schema": "concir-req-ir/1"`. Declare every concurrent role in `roles` with valid `init_state`, `states`, and `terminal_states`.
2. Keep `state_vars` small and bounded (`"Bool"`, or `{"Int": [lo, hi]}` with field name `"type"`, e.g. `"type": {"Int": [0, 4]}`) so `concir-backend check-req` explores completely without truncation.
3. Every milestone referenced in the contract (`milestone_reached`) MUST appear in `milestones` (`{"name": ..., "description": ..., "req": [...]}`) and be emitted by at least one reachable `step`.
4. Use `gluing` (`{"req_var": ..., "code_expr": ..., "description": ...}`) to bind abstract `state_vars` to concrete modeled `mod::var` names when requirements constrain shared data consistency.
5. If previous feedback includes `diagnostics` or `witness_animations` (`milestone`, `narrative`, `steps` from `concir-backend check-req`), inspect which milestone is dead or which role gets stuck in a non-terminal state, and fix the `guard`, `updates`, `states`, or `terminal_states`.
6. Output **only** the JSON object—no prose or markdown fences.
