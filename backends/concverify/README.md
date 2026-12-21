# ConcVerify

Experimental unified backend for ConcPlanVerify. Keep the existing verification gates enabled during migration.

## Build and test

Run from this directory with rustup, stable Rust and nightly-2026-11-25 with rustc-dev, rust-src and llvm-tools-preview installed.

```powershell
cargo +stable test
cargo +stable build --release --bin concverify
cargo +nightly-2026-11-25 test -p mir-extractor
cargo +nightly-2026-11-25 build --release -p mir-extractor --bin concverify-mir
```

The stable CLI launches the nightly wrapper through rustup. Keep both executables together or set CONCVERIFY_MIR. The Python client also accepts CONCVERIFY_BIN. Install Z3 or cvc5 on PATH for the full compiled domain test suite. CONCVERIFY_SMT_SOLVER can specify an executable path.

## Crate analysis

Only analyze trusted crates. Cargo can execute build scripts and procedural macros even with offline mode enabled. The wrapper requires a fresh output path and a single primary target. The CLI creates an isolated target directory for each run. Omitted MIR output and solver query paths default to the system temporary directory.

```powershell
$cv = ".\target\release\concverify.exe"
& $cv analyze-crate $project --out target/model.json --require-init
& $cv extract-mir --project-dir $project --out target/model.json --codegen-map $mapping
& $cv verify-domain target/model.json $contract --solver auto --query-dir target/queries --require-init
```

An incomplete extraction can still produce useful facts and sections. Inspect the top-level verdict, completeness, facts.soundness_boundary and the individual exits. JSON exit codes are 0 PASS, 1 FAIL, 2 ERROR, 3 UNKNOWN, 4 INVALID and 5 UNSUPPORTED. The protocol engine can produce a concrete failure on an incomplete graph.

## Design input

The versioned SyncIR envelope carries a program in the design AST format, a map of source locations keyed by module::function::sid, critical sections, extracted lock initializations (`initializations: Vec<InitState>`) and MIR facts. See tests/cli.rs for an executable example building the envelope from tests/fixtures/abba.json. The design producer must supply accurate boundary flags. A design proof only covers its explicit model.

```powershell
& $cv validate-contract tests/fixtures/deadlock.json
& $cv explain-contract tests/fixtures/deadlock.json
& $cv check $design
& $cv explore $design tests/fixtures/deadlock.json --no-por
& $cv repair $design tests/fixtures/deadlock.json
& $cv codegen $design --out target/anchor
& $cv verify-refinement --spec $design --impl target/model.json --contract tests/fixtures/deadlock.json --codegen-map target/anchor/codegen.json --require-init
```

`verify-refinement` verifies both protocol stuttering refinement and any `domain_invariants` declared in `--contract` in a single pass, enforcing `soundness_boundary.complete()`, O3 data guards, inductive critical-section steps, and `InitState` base-case checks. The JSON response reports `"simulation"`, `"protocol"`, `"domain"`, `"facts"`, and `"init_status"`.

Repair returns the replacement program separately. Revalidate the updated envelope and regenerate any section and source metadata affected by a patch. Anchor generation emits function holes and a codegen map. Supply the map when analyzing filled code. A successful compilation alone says nothing about implementing the intended protocol.

## Domain contracts

For a section with inputs active and cap, use a contract like this.

```json
{
  "name": "leases",
  "domain_invariants": [
    {
      "kind": "bounds",
      "id": "capacity",
      "expr": {"Var": "active"},
      "min": {"Int": 0},
      "max": {"Var": "cap"}
    }
  ]
}
```

Each invariant accepts an optional `scope`, for example `"scope": {"structs": ["Pair"], "functions": ["transfer"]}`. Each populated list of functions, locks or structs must match at least one name. Without a scope, all referenced variables must exist among the section inputs. An invariant matching no sections yields UNKNOWN with `no_matching_section`.

Var resolves against the current binding, Pre against the entry state. For example, the sum at entry is `{"Bin":["Add",{"Pre":"a"},{"Pre":"b"}]}`. The exit checks prove preservation assuming the invariant on entry (`I(pre) ∧ Section => I(post)`).

For single-state invariants (`bounds`, constant-RHS `conservation`, and `predicate` invariants whose `post` does not reference `Pre`), `mir-extractor` also extracts an `InitState` record for every `Mutex::new(...)` and `RwLock::new(...)` constructor across MIR functions and checks the base case (`I(init)`, reported with `"exit": "Init"`). Any non-constant or symbolic scalar field initializer marks `InitState.complete = false` (yielding `UNKNOWN` with `incomplete_init`) rather than fabricating defaults. Any failing base-case check forces the overall verdict to `FAIL`.

Pass `--require-init` to `verify-domain`, `analyze-crate`, or `verify-refinement` to require at least one matching `InitState` for every single-state invariant (otherwise emitting `UNKNOWN` with `missing_initialization`). Without `--require-init`, library-only crates without lock constructors preserve inductive-step checking while reporting `"init_status": "verified" | "failed" | "incomplete" | "not_instantiated"` in the JSON output.

Predicate invariants default to checking error exits. Arithmetic uses mathematical integers with machine input bounds. MIR overflow assertions create unwind branches, so an unconstrained two-step transfer can violate conservation if the credit panics after the debit. The passing compiled example in tests/compiled.rs guards its arithmetic. The affine fast path handles unconditional simultaneous updates. Other queries require a solver.

## Coverage limits

- The protocol compiler uses the colored HLN engine ported from ConcIR and UniPN. Model checks track open frontiers. Refinement uses weak simulation of labeled operations with local control hidden. Different naming, resource layouts or thread creation conventions can prevent alignment.
- The MIR adapter handles a subset of Rust. It recognizes direct calls, common spawn and join patterns, mutex and reader/writer guard lifetimes, simple condition variables and some bounded channel operations. It reports incomplete coverage for unresolved dynamic aliases, unsupported calls and channel disconnects. Branches without a modeled predicate explore all alternatives, so check reported traces for infeasible data paths. Protocol exploration follows the normal edge of arithmetic assertions. Custom destructors, multiple instances of the same aggregate, library entry points, full weak memory semantics and semaphore wrappers require further modeling. Static split and purity findings are diagnostics that require review.
- The section extractor follows acyclic paths across one or more guards with supported scalar fields, conditional updates, checked and saturating arithmetic, selected Result and Option flows and explicit drops. Arbitrary helpers, general cleanup code and complex projections are outside this subset. Sections supplied in a design are trusted inputs.
- The legacy adapters remain available. Do not use this experimental backend alone to authorize a cutover or certify arbitrary Rust.
