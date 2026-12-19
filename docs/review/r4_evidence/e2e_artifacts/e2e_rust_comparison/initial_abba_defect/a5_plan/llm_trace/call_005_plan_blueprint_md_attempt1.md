# LLM Call 005 - plan_blueprint_md (attempt 1)

| Field | Value |
| --- | --- |
| Timestamp (UTC) | `2026-12-19T07:25:34Z` |
| Provider / Model | `controlled_ablation_responder` / `offline_scripted_fixture` |
| Wall Time (ms) | `0` |
| Input / Output Tokens | `None` / `None` |
| Verifier Status | `pass` |

## System Prompt

```markdown
# Stage 2.5: Verified Concurrency Design Blueprint (`plan_blueprint_md`)

You are writing `plan.md`, the user-facing **Verified Concurrency Design Plan** presented BEFORE any Rust code is generated.

You are given:
- `<user_request>`: original natural-language specification (and any revision history),
- `<intent_and_assumptions>`: structured goals (`G1..Gn`), explicit assumptions (`A1..Ak`), and scope split,
- `<contract_explanation>`: deterministic NL explanations of each formal property,
- `<verified_scir>`: the exact `SCIR` model that passed `UniPN` / `concir-backend` verification,
- `<verification_proof_summary>`: exact state/transition counts, POR flag, lock-order summary, and property verdicts.

## Strict Accuracy & Visual Rules

1. **Zero Fabrication.** Cite ONLY resource names, function roles, lock orders, state/transition numbers, and verdicts that actually appear in the provided inputs! Never invent verification metrics or unmodeled primitives.
2. **Markdown Only (No HTML).** Output raw GitHub-Flavored Markdown only. NEVER output `<br/>`, `<b>`, `<div>`, `<details>`, or any HTML tag anywhere—especially inside Mermaid blocks.
3. **Strict Mermaid Safety.**
   - Use `flowchart TD` or `flowchart LR` for architecture/lock-order diagrams, and `sequenceDiagram` (or `flowchart TD`) for protocol interactions.
   - Inside `flowchart`, ALWAYS wrap every node label in double quotes (`id["label"]`), NEVER nest double quotes inside `"..."` (use single quotes if needed), and NEVER use HTML tags (`<br/>`).
   - Do NOT put characters like `{}` or unquoted `()`/`[]` outside quotes in Mermaid node labels.

## Required Document Sections

1. **`# Concurrency Design Plan: <Readable Title>`**
   Concise 2-3 sentence summary of the verified architecture.
2. **`## Revision Summary`** *(INCLUDE ONLY if `<revision_history>` is non-empty)*
   Bullet list summarizing what changed in response to user feedback (updated goals, assumptions, primitives, lock structure, or state counts).
3. **`## 1. Goals & Formal Verification Scorecard`**
   Markdown table mapping `Goal ID`, `Target & Guarantee (Plain English)`, `Contract Properties`, and `Verification Result` (`PASS` / `NON-VACUOUS`, with exact `states_explored` & `transitions_explored`).
4. **`## 2. Scope Boundaries & Explicit Assumptions`**
   - **`### Formally Verified Concurrency Scope`**: bullet list of modeled behaviors and invariants.
   - **`### Deferred Sequential Scope (@fn_begin & TypeHole)`**: bullet list of domain structs/computations deferred to Safe Rust implementation (verified later via `O1` purity + `O3` data-guard checks).
   - **`### Explicit Default Assumptions (Assumptions First)`**: Markdown table with columns `ID`, `Dimension`, `Adopted Default`, `Rationale`, and `How to Change`.
   - **`### Subtask Decomposition & Refinement Plan`**: Markdown table listing each decomposed subtask `T1..Tm` (`ID`, `Kind`, `Targets`, `Intra-Task Logic`, `Inter-Task Protocol`, and verification status).
5. **`## 3. Logical Concurrency Architecture`**
   Include a valid ` ```mermaid ` `flowchart LR` (or `flowchart TD`) diagram depicting:
   - Entry & worker threads (`main`, `t1`, `t2`, ...),
   - Synchronization primitives (`Mutex`, `RwLock`, `Channel`, `Condvar`, `Semaphore`, `Atomic`),
   - Protected shared `Var`s / `Guarded_<lock>` groupings & `TypeHole` structs, and
   - Canonical lock acquisition edges (`lock_a -> lock_b` when nested).
6. **`## 4. Protocol Flow & Execution Scenarios`**
   Include a valid ` ```mermaid ` `sequenceDiagram` showing thread spawn/join, lock/channel handshakes, and wakeups, followed by **2-3 concise numbered execution scenarios** (happy path, contention/serialization path, and boundary/edge case).
7. **`## 5. Review Actions`**
   Brief instructions telling the user how to:
   - **Approve & Generate Safe Rust (`Stage 3-4`)**: `concplan build --plan <out_dir> --approve` (or confirm directly in agent chat),
   - **Request Changes in Natural Language**: `concplan plan --from <out_dir> --revise "<describe desired change>"` (for example changing an assumption in `A1..Ak`).
```

## User Prompt

```markdown
Target plan output directory: `E:\local-repos\ConcPlanVerify\docs\review\r4_evidence\e2e_artifacts\e2e_rust_comparison\initial_abba_defect\a5_plan`

<user_request>
Two workers w1 and w2 each acquire mutexes a and b simultaneously before completion without deadlock.
</user_request>

<intent_and_assumptions>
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
  },
  "source_nl": "Two workers w1 and w2 each acquire mutexes a and b simultaneously before completion without deadlock."
}
</intent_and_assumptions>

<contract_explanation>
{
  "schema": "concir-contract-explanation/1",
  "name": "task_lock_order",
  "source": "concir-backend",
  "properties": [
    {
      "id": "G1",
      "kind": "deadlock_free",
      "req": [
        "G1"
      ],
      "non_vacuous": false,
      "explanation": "No reachable state is a global deadlock."
    },
    {
      "id": "G2",
      "kind": "always_reachable",
      "req": [
        "G2"
      ],
      "non_vacuous": false,
      "explanation": "From every reachable state, it remains possible to reach a state where function 'main::w1' has completed."
    },
    {
      "id": "G3",
      "kind": "before_completion",
      "req": [
        "G3"
      ],
      "non_vacuous": true,
      "explanation": "Every execution reaching function 'main::w1' has completed must witness a thread in 'main::w1' holds all of [main::a, main::b] beforehand."
    },
    {
      "id": "G4",
      "kind": "before_completion",
      "req": [
        "G4"
      ],
      "non_vacuous": true,
      "explanation": "Every execution reaching function 'main::w2' has completed must witness a thread in 'main::w2' holds all of [main::a, main::b] beforehand."
    }
  ],
  "preserved": []
}
</contract_explanation>

<verified_scir>
{
  "program": "task_lock_order",
  "version": "3.5.0",
  "entry": "main::main",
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
        ]
      },
      "requires": {
        "resources": [],
        "functions": []
      },
      "resources": [
        {
          "name": "a",
          "kind": "sync",
          "type": "Mutex",
          "mode": "Sync"
        },
        {
          "name": "b",
          "kind": "sync",
          "type": "Mutex",
          "mode": "Sync"
        }
      ],
      "protection": [],
      "functions": [
        {
          "name": "main",
          "kind": "normal",
          "body": [
            {
              "sid": "s1",
              "kind": "spawn",
              "handle": "h1",
              "func": "main::w1"
            },
            {
              "sid": "s2",
              "kind": "spawn",
              "handle": "h2",
              "func": "main::w2"
            },
            {
              "sid": "s3",
              "kind": "join",
              "handle": "h1"
            },
            {
              "sid": "s4",
              "kind": "join",
              "handle": "h2"
            },
            {
              "sid": "s5",
              "kind": "return"
            }
          ]
        },
        {
          "name": "w1",
          "kind": "normal",
          "body": [
            {
              "sid": "s1",
              "kind": "mutex_lock",
              "resource": "a"
            },
            {
              "sid": "s2",
              "kind": "mutex_lock",
              "resource": "b"
            },
            {
              "sid": "s3",
              "kind": "mutex_unlock",
              "resource": "b"
            },
            {
              "sid": "s4",
              "kind": "mutex_unlock",
              "resource": "a"
            },
            {
              "sid": "s5",
              "kind": "return"
            }
          ]
        },
        {
          "name": "w2",
          "kind": "normal",
          "body": [
            {
              "sid": "s1",
              "kind": "mutex_lock",
              "resource": "a"
            },
            {
              "sid": "s2",
              "kind": "mutex_lock",
              "resource": "b"
            },
            {
              "sid": "s3",
              "kind": "mutex_unlock",
              "resource": "b"
            },
            {
              "sid": "s4",
              "kind": "mutex_unlock",
              "resource": "a"
            },
            {
              "sid": "s5",
              "kind": "return"
            }
          ]
        }
      ]
    }
  ]
}
</verified_scir>

<verification_proof_summary>
{
  "status": "PASS",
  "complete": true,
  "states_explored": 89,
  "transitions_explored": 171,
  "por_enabled": false,
  "por_pruned_edges": 0,
  "por_disabled_reason": "branching_time_ctl_or_ag_ef_property",
  "truncated": false,
  "truncation_reason": null,
  "frontier_state_count": 0,
  "properties": [
    {
      "complete": true,
      "detail": "no deadlock state reachable",
      "evidence_ref": "property:G1",
      "id": "G1",
      "kind": "deadlock_free",
      "outcome": "PASS",
      "scope": "model"
    },
    {
      "complete": true,
      "detail": "every reachable state can reach the goal",
      "evidence_ref": "property:G2",
      "id": "G2",
      "kind": "always_reachable",
      "outcome": "PASS",
      "scope": "model"
    },
    {
      "complete": true,
      "detail": "all 89 states verified: 'holds_all(f1, [r0, r1])' witnessed on every path before 'completed(f1)'",
      "evidence_ref": "property:G3",
      "explanation": "Every execution reaching function 'main::w1' has completed must witness a thread in 'main::w1' holds all of [main::a, main::b] beforehand (non-vacuous).",
      "id": "G3",
      "kind": "before_completion",
      "outcome": "PASS",
      "scope": "model"
    },
    {
      "complete": true,
      "detail": "all 89 states verified: 'holds_all(f2, [r0, r1])' witnessed on every path before 'completed(f2)'",
      "evidence_ref": "property:G4",
      "explanation": "Every execution reaching function 'main::w2' has completed must witness a thread in 'main::w2' holds all of [main::a, main::b] beforehand (non-vacuous).",
      "id": "G4",
      "kind": "before_completion",
      "outcome": "PASS",
      "scope": "model"
    }
  ],
  "lock_order_edges": [
    {
      "first": "main::a",
      "second": "main::b",
      "function": "w1"
    },
    {
      "first": "main::a",
      "second": "main::b",
      "function": "w2"
    }
  ],
  "cross_module_lock_cycle": false,
  "scir_rounds": 2,
  "repair_mode": "llm_repair"
}
</verification_proof_summary>

Output ONLY the raw Markdown text for plan.md (no wrapping code fence around the document).
```

## Assistant Response

```text
# Two-worker ordered transfer

## Overview
Verified offline plan.

## Explicit Assumptions & Scope
- Bounded workers.

## Architecture & Sync Protocol
```mermaid
flowchart TD
  A-->B
```

## Subtask Decomposition
- T1, T2

## Formal Verification Summary
- Status: PASS
```
