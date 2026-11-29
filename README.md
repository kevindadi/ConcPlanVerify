# ConcPlanVerify (v6)

End-to-end, traceable, multi-tier verification framework for LLM-driven
construction and repair of concurrent Rust programs—from raw natural language
to formally verified, `#![forbid(unsafe_code)]`, MIR-checked Safe Rust code.

ConcPlanVerify cleanly separates **specification formalization**, **concurrency
architecture**, and **idiomatic Safe Rust / domain logic** across a three-tier
Petri-net refinement chain ($N_{\text{req}} \sqsubseteq_{\text{ext}} N_{\text{code}} \sqsubseteq_{\text{sync}} N_{\text{mir}}$):

1. **Stage 0 Autoformalization (`concplan.formalize` + `concir-backend validate-contract` / `check-req`):**
   Dual-entry pipeline accepting either free-form natural language (`formalize_from_nl`)
   or pre-authored `R1..Rn` specs (`formalize_from_structured`). Extracts grounded
   entities (`roles`, `resources`, `domain_types`), classifies clauses into
   verifiable concurrency properties vs. `[U]` `sequential_hole` logic, synthesizes
   CTL/LTL + declarative `ConstraintPattern` + semantic `Health` (`BugKind`) contracts
   in an **isolated** prompt (preventing specification-model collusion), validates
   contracts via Rust SSoT (`validate-contract`) with deterministic NL back-translation
   and non-vacuity checks, and automatically synthesizes & checks a Requirement Net
   (`clauses_to_req_ir` / `check-req`) with ProB-inspired **`witness_animations`** feedback.
2. **Stage 1/2 Model Verification (`backends/concir` + `backends/unipn`):**
   Structured ConcIR (`SCIR`) models (`lock_guard`, `rwlock_*_guard`, `while_wait`,
   explicit `MemoryOrdering`, `seq_hole`, `TypeHole`, multi-module `provides`/`requires`,
   `req` & `milestone` tags) are lowered to flat CIR with a `TraceMap` and
   model-checked on top of `UniPN` (high-level colored tokens, symmetry
   canonicalization, Ample-set Partial-Order Reduction (`--no-por` escape hatch),
   first-class `BroadcastSync` for `notify_all`, CTL/LTL + higher-order `BugKind`
   including `WeakOrderingHazard`, `TraceMap`-folded `causal_trace` diagnostics,
   and **non-vacuity enforcement**), plus `StateGluingRule`-checked design
   refinement (`verify-design`: $N_{\text{req}} \sqsubseteq_{\text{ext}} N_{\text{code}}$).
   In **Loop A**, `concplan.model_verify.triage` runs a zero-LLM-token
   deterministic `concir-backend repair` pre-pass on `lock_order_deadlock`
   failures before routing remaining failures to function-scoped local SCIR
   revision (`cir_local_revision.md`).
3. **Stage 3/4 Anchor Safe Rust & Modular MIR + O3 Verification (`backends/spn` +
   `concir-backend verify-refinement`):** Verified CIR defaults to **`Anchor` Safe
   Rust codegen (`--mode anchor`)**, emitting `#![forbid(unsafe_code)]`, cohesive
   `Guarded_<lock>` structs inside `std::sync::{Mutex,RwLock}`, `MpscChannel<T>`
   over `std::sync::mpsc`, `CountingSemaphore`, `TypeHole`s in `src/domain.rs`, and
   `@concir-protocol`-annotated `/* @fn_begin(fn_...) */` anchors (retaining
   `--codegen-mode mechanical` for runtime `cir_trace` conformance and ablation).
   An LLM implements the `@fn_begin` bodies and `TypeHole`s via
   `anchor_rust_synthesis.md`, and pluggable verifiers enforce:
   - **`O1` Structural/Purity (`AstHolePurityPlugin`)**: `#![forbid(unsafe_code)]`,
     zero `cir_trace` / `UnsafeCell`, clean `TypeHole`s;
   - **`O3_data_guard` (`O3DataGuardPlugin` + `verify-refinement --project-dir`)**:
     checks that every modeled sequential update (`O3Obligation`) mutates its
     cohesive `Guarded_<lock>` field with matching polarity under its protecting lock;
   - **`O2` Branch-Pruning MIR Stuttering Refinement (`SpnMirRefinementPlugin`)**:
     $N_{\text{code}} \sqsubseteq_{\text{sync}} N_{\text{mir}}$ (whole-program or
     per-module via `--modular-refinement`).
4. **Bi-level iterative repair & traceability:** Offending anchor/`TypeHole`
   failures repair *only* the implicated `fn_*`/`th*` IDs (Loop B); architectural
   impossibilities escalate back to Stage 2 SCIR revision (Loop C). Every run emits
   `traceability_manifest.json` linking
   `Clause ID -> Contract Property (with NL explanation & vacuity status) -> ReqIR / Design Refinement -> Module::Function::SID -> FnHole/SeqHole/TypeHole -> Rust File:LineRange -> Verdict`.

## End-to-End Pipeline (Stage 0 + Loops A / B / C)

```mermaid
flowchart TD
    IN["Free-Form NL (Entry A) or Pre-Authored R1..Rn (Entry B)"]

    subgraph ST0["Stage 0: Autoformalization"]
        NLC["nl_to_clauses (Entities + Clauses R1..Rn)"]
        CLC["clauses_to_contract (Isolated CTL/LTL + Pattern + Health)"]
        VAL["validate-contract (NL Explain + Non-Vacuity)"]
        REQ["clauses_to_req_ir + check-req (N_req + witness_animations)"]
        NLC --> CLC --> VAL --> REQ
    end

    subgraph ST12["Stage 1/2: Model Verification (Loop A)"]
        SCIR["LLM Generates SCIR (lock_guard, RwLock, MemoryOrdering, seq_hole, TypeHole)"]
        LOW["concir-backend lower (TraceMap) + check / summarize"]
        EXP["explore (UniPN POR, CTL/LTL, WeakOrderingHazard) + verify-design (StateGluingRule)"]
        TRI["triage.py (Deterministic repair pre-pass + local SCIR revision)"]
        SCIR --> LOW --> EXP
        EXP -- "FAIL / Vacuous / Gluing Mismatch" --> TRI --> SCIR
    end

    subgraph ST34["Stage 3/4: Anchor Safe Rust + MIR Verification (Loop B)"]
        CG["codegen --mode anchor (Safe Rust, Guarded_ structs, @fn_begin, src/domain.rs, O3)"]
        FILL["LLM Implements @fn_begin Bodies and TypeHoles"]
        O1["AstHolePurityPlugin (O1 Safety and forbid unsafe_code)"]
        O3["O3DataGuardPlugin (O3 Guarded_ Field Polarity)"]
        O2["SpnMirRefinementPlugin (O2: N_code <= N_mir + project-dir)"]
        MAN["Verified Cargo Crate + traceability_manifest.json"]
        CG --> FILL --> O1 --> O3 --> O2 --> MAN
        O1 -- "Offending fn_* / th*" --> FILL
        O3 -- "O3 Violation" --> FILL
        O2 -- "O2 / MIR Violation" --> FILL
    end

    IN --> NLC
    REQ -- "Frozen Contract + N_req" --> SCIR
    EXP -- "complete PASS" --> CG
    FILL -- "Loop C Escalation" --> SCIR
```

## Architecture & Submodule Topology

```mermaid
flowchart LR
    subgraph PY["Python Orchestration (src/concplan/)"]
        FORM["formalize/ (Stage 0)"]
        MOD["model_verify/ (Loop A + triage)"]
        CODE["code_verify/ (O1, O3, O2, conform)"]
        PIPE["pipeline/ + cli/ + mcp/"]
    end

    subgraph CORE["Core Formal Submodules (backends/)"]
        CONCIR["concir (7-Crate Workspace: concir-backend)"]
        SPN["spn (Nightly rustc_driver MIR Extractor)"]
        UNIPN["unipn (Generic Petri Net Engine: HlnNet, PtNet, POR, CTL/LTL)"]
    end

    subgraph TP["Third-Party Analyzer Submodules (backends/third_party/)"]
        LOCKBUD["lockbud (Optional Static Deadlock Plugin)"]
        MIRI["miri (Optional Dynamic UB and Schedule Checker)"]
    end

    PIPE --> FORM
    PIPE --> MOD
    PIPE --> CODE
    MOD --> CONCIR
    CODE --> CONCIR
    CODE --> SPN
    CODE --> LOCKBUD
    CODE --> MIRI
    CONCIR --> UNIPN
    SPN --> UNIPN
```

## Repository Layout

```
ConcPlanVerify/
├── pyproject.toml                  # PEP 621 package metadata (`concplan`, `concplan-mcp`, `src/` layout)
├── todolist.md                     # Architectural milestones (`[COMPLETED in v6]`) & open roadmap
├── scripts/
│   └── verify_all.ps1              # Cross-repo verification script (`unipn`, `concir`, `spn`, `tests/`)
├── backends/
│   ├── unipn/                      # Unified Petri Net engine (`hln` colored nets, `por`, `BroadcastSync`, `temporal`, `refinement`)
│   ├── concir/                     # 7-crate Rust workspace (`concir-backend` SSoT CLI)
│   │   └── crates/
│   │       ├── concir-ir/          # AST (`MemoryOrdering`), SCIR -> CIR + TraceMap, ReqIR (`StateGluingRule`), Contract specs
│   │       ├── concir-sem/         # Validated semantic IR (`SemProgram`), static checker, feature matrix
│   │       ├── concir-codegen/     # Safe Rust `Anchor` (`emit_anchor`) & `Mechanical` (`cir_trace`) emitters + `O3Obligation`
│   │       ├── concir-engine/      # Unified Petri net compiler, Ample-set POR (`por.rs`), explicit-state explorer
│   │       ├── concir-verify/      # CTL/LTL + `WeakOrderingHazard`, causal diagnostics, `design` gluing, `O2`/`O3` refinement
│   │       ├── concir-repair/      # Deterministic lock-order repair synthesis (`repair`)
│   │       └── concir-cli/         # Unified `concir-backend` binary entrypoints
│   ├── spn/                        # Rust `rustc_driver` MIR Petri-net extractor (`fn_holes`, `MpscChannel`, `CountingSemaphore`)
│   └── third_party/                # Third-party analyzer submodules (`lockbud/`, `miri/`)
├── src/
│   └── concplan/
│       ├── __init__.py             # Top-level package re-exports
│       ├── __main__.py             # CLI entrypoint (`concplan` / `python -m concplan`)
│       ├── cli/                    # Argument parser & subcommand dispatchers
│       ├── formalize/              # Stage 0 dual-entry autoformalization (`clauses_to_req_ir` + `validate-contract`)
│       ├── core/                   # Toolchain discovery, `client/` (`ConcirClient` subprocess boundary), LLM providers, prompts
│       ├── model_verify/           # SCIR normalization, `verify_model_candidate`, `triage.py`, `WholeArtifactRevisionWorkflow`
│       ├── code_verify/            # `AstHolePurityPlugin` (O1), `O3DataGuardPlugin` (O3), `SpnMirRefinementPlugin` (O2), dynamic conform
│       ├── pipeline/               # `e2e.py` (Stage 0 + Loops A/B/C), anchor/hole prompts, `traceability_manifest`, examples
│       ├── mcp/                    # Zero-dependency stdio MCP server (`concplan-mcp`, 14 formal verification tools)
│       └── prompts/                # Bundled v6 prompt assets loaded via `importlib.resources`
├── tests/                          # Unit, Stage 0, two-net refinement, MCP, and live ConcIR/SPN E2E test suites
├── examples/                       # Natural-language concurrency benchmarks (`spec.md` -> Stage 0 -> SCIR -> MIR refinement)
└── docs/
    ├── ARCHITECTURE.md             # Layer-by-layer v6 architecture & extension guide
    └── REFINEMENT_SPEC.md          # Authoritative wire schemas, CLI flags, and exit codes across backends and Python
```

## Build Prerequisites

0. **Initialize Git submodules (`unipn`, `concir`, `spn`, `lockbud`, `miri`):**

   ```bash
   git submodule update --init --recursive
   ```

1. **Python 3.10+** (standard library is sufficient for all offline/scripted
   workflows and tests; install in editable mode for `concplan` and live LLM calls):

   ```bash
   python -m pip install -e .
   ```

2. **Build `concir-backend` (7-crate workspace):**

   ```bash
   cargo build --release --manifest-path backends/concir/Cargo.toml --bin concir-backend
   ```

3. **Build `spn` (MIR Petri-net analyzer, for `SpnMirRefinementPlugin`):**

   ```bash
   cargo build --release --manifest-path backends/spn/Cargo.toml
   ```

4. **Optional `lockbud` & `miri` (`backends/third_party/{lockbud,miri}` submodules):**

   - `lockbud`: build from `backends/third_party/lockbud/` for `LockbudPlugin`,
     discovered automatically in `backends/third_party/lockbud/target/{release,debug}/`
     (or override via `CONCIR_LOCKBUD`).
   - `miri`: tracked in `backends/third_party/miri/` (used when `--run-dynamic-conform`
     runs Miri schedule exploration under `--codegen-mode mechanical`).

## CLI Usage

When installed via `pip install -e .`, invoke `concplan ...` directly; when
running from source, prefix with `PYTHONPATH=src python -m concplan ...`.

### Stage 0 Autoformalization & Contract Validation

```bash
# List Stage 0 examples:
PYTHONPATH=src python -m concplan list-examples

# Entry A: raw natural language from an example -> REQUIREMENTS.md + contract.json + NL explanation
PYTHONPATH=src python -m concplan --out out/stage0 formalize \
  --example visit_counter --from-nl \
  --provider deepseek --model deepseek-chat

# Entry B: validate & explain an existing example's structured spec + contract
PYTHONPATH=src python -m concplan --out out/stage0 formalize \
  --example visit_counter

# Rust SSoT validation + deterministic NL back-translation of any contract.json
PYTHONPATH=src python -m concplan explain-contract contract.json
```

### Direct `concir-backend` Pass-Through Commands

```bash
PYTHONPATH=src python -m concplan validate-contract contract.json --entities entities.json
PYTHONPATH=src python -m concplan check-req req_ir.json --contract contract.json
PYTHONPATH=src python -m concplan lower scir_program.json --output lowered.json --trace-map trace_map.json
PYTHONPATH=src python -m concplan check program.json
PYTHONPATH=src python -m concplan summarize program.json --output summary.json
PYTHONPATH=src python -m concplan explore program.json contract.json [--no-por]
PYTHONPATH=src python -m concplan verify-design --req req_ir.json --code program.json
PYTHONPATH=src python -m concplan repair program.json contract.json --strategy all
PYTHONPATH=src python -m concplan export-cvn program.json --output program.cvn.json
PYTHONPATH=src python -m concplan verify-refinement \
  --spec program.json --impl-net impl_net.json \
  --contract contract.json --codegen-map codegen_filled.json \
  --project-dir filled_crate --module worker
```

### End-to-End Bi-Level Pipeline (`e2e`)

```bash
# Default v6 Anchor Safe Rust synthesis + Stage 0 ReqIR + O1/O2/O3 verification:
PYTHONPATH=src python -m concplan --out out/e2e-v6 e2e \
  --nl-file spec.txt \
  --provider deepseek --model deepseek-chat \
  --run-summarize --modular-refinement --report out/e2e_v6.json

# Optional mechanical mode for dynamic cir_trace conformance / ablation:
PYTHONPATH=src python -m concplan --out out/e2e-mech e2e \
  --example config_cache --from-nl --codegen-mode mechanical \
  --provider deepseek --model deepseek-chat \
  --run-summarize --run-dynamic-conform --report out/e2e_mech.json
```

### MCP Server (`concplan-mcp`)

ConcPlanVerify ships a zero-dependency stdio MCP server exposing **14** formal concurrency development tools (`concplan_validate_contract`, `concplan_check_req`, `concplan_lower_scir`, `concplan_check_model`, `concplan_summarize_modules`, `concplan_explore_model`, `concplan_verify_design`, `concplan_repair_model`, `concplan_export_cvn`, `concplan_codegen_skeleton`, `concplan_fill_holes`, `concplan_verify_code`, `concplan_list_examples`, `concplan_toolchain_status`), documentation/prompt resources, and workflow prompts:

```bash
# Inspect registered MCP tools, resources, and prompts
PYTHONPATH=src python -m concplan.mcp --list-tools

# Start the stdio MCP server (or use `concplan-mcp` after `pip install -e .`, or `python -m concplan mcp`)
PYTHONPATH=src python -m concplan.mcp
```

Example `mcp_config.json`:

```json
{
  "mcpServers": {
    "concplan": {
      "command": "python",
      "args": ["-m", "concplan.mcp"],
      "cwd": "/path/to/ConcPlanVerify"
    }
  }
}
```

## Running Tests

Full cross-repository build and test suite (Windows PowerShell):

```powershell
powershell -ExecutionPolicy Bypass -File scripts/verify_all.ps1
```

Python suite only:

Linux / macOS:

```bash
PYTHONPATH=src:. python3 -m unittest discover -s tests -t . -v
```

Windows PowerShell:

```powershell
$env:PYTHONPATH="src;."
python -m unittest discover -s tests -t . -v
```

Unit tests run completely offline; integration and live end-to-end tests
(`test_concir_integration.py`, `test_two_net_and_patterns.py`,
`test_model_workflows.py`, `test_live_spn_concir_e2e.py`) automatically exercise
the built `concir-backend` and `spn` binaries when present.

## Further Reading

- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — Modular v6 architecture across
  `UniPN`, the 7-crate `ConcIR` workspace, `SPN`, and `concplan`.
- [`docs/REFINEMENT_SPEC.md`](docs/REFINEMENT_SPEC.md) — Authoritative wire schemas
  (`concir-requirements/2`, `concir-contract-validation/1`, `concir-req-ir/1`,
  `concir-req-check/1`, `concir-design-refinement/1`, `concir-trace-map/1`,
  `concir-module-summary/1`, `concir-impl-net/1`, `concir-refinement-report/1`,
  `concir-traceability-manifest/1`) and exit codes.
- [`todolist.md`](todolist.md) — Open architectural limitations, soundness gaps,
  and prioritized improvement roadmap.
