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
   Markdown table mapping `Goal ID`, `Target & Guarantee (Plain English)`, `Contract Properties`, and `Verification Result` (`PASS` / `NON-VACUOUS`, with exact `states_explored` & `transitions_explored`). If `<contract_explanation>` includes `"domain_invariants"`, add a compact subsection listing each domain invariant's ID, kind, scope, and deterministic explanation (noting that critical-section preservation + `InitState` base cases are enforced by SMT during Stage 4 `verify-refinement`).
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
