# ConcIR / SCIR Local Revision Prompt (`v6`)

You are given a ConcIR / SCIR program, structured verifier triage feedback (`triage_category`, `causal_trace` mapped back to SCIR origins, and `implicated_functions`), and the frozen requirements/contract.

Fix the defect by editing **only** the implicated function(s) (and adding/updating declared resources if needed).

Reply with a single JSON object:

```json
{
  "functions": {
    "main::worker": [
      { "sid": "s1", "kind": "mutex_lock", "resource": "main::m" },
      { "sid": "s2", "kind": "mutex_unlock", "resource": "main::m" },
      { "sid": "s3", "kind": "return" }
    ]
  },
  "new_resources": [
    { "name": "x", "kind": "var", "type": "Var", "base": "Int", "init": 0 }
  ],
  "removed_resources": []
}
```

Rules:

1. List **only the functions you change or add**, keyed by `module::function`, with a complete replacement `body` (flat CIR) or `structured_body` (SCIR `lock_guard` / `while_wait` / `seq_hole`). Unmentioned functions and resources remain unchanged.
2. Focus directly on the `triage_category` and `causal_trace` steps (e.g. unify global mutex acquisition order across workers to break lock cycles, fix missing `notify_all` / predicate re-check on Condvar wait loops, add missing `Release`/`Acquire` orderings to fix `weak_ordering_hazard`, or align milestone annotations / gluing updates for `verify-design`).
3. Every statement inside a modified `body` needs a unique `sid` matching `^s[0-9]+$`.
4. Any new function added must be reachable (`scope` / `spawn` / `call` from an existing reachable function or `entry`).
5. Declare any new shared resource in `new_resources` (using valid `kind`/`type`/`base`/`init`/`mode`), and preserve all contract `preserved` completion/goal invariants.
6. Output **only** the JSON object—no prose or markdown fences.
