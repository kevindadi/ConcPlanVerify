# ConcPlanVerify (v5)

End-to-end, traceable, multi-tier verification framework for LLM-driven
construction and repair of concurrent Rust programs—from raw natural language
to formally verified, MIR-checked Rust code.

ConcPlanVerify cleanly separates **specification formalization**, **concurrency
architecture**, and **pure sequential/domain logic** across a three-tier Petri-net
refinement chain ($N_{\text{req}} \sqsubseteq_{\text{ext}} N_{\text{code}} \sqsubseteq_{\text{sync}} N_{\text{mir}}$):

1. **Stage 0 Autoformalization (`concplan.formalize` + `concir-backend validate-contract` / `check-req`):**
   Dual-entry pipeline accepting either free-form natural language (`formalize_from_nl`)
   or pre-authored `R1..Rn` specs (`formalize_from_structured`). Extracts grounded
   entities (`roles`, `resources`, `domain_types`), classifies clauses into
   verifiable concurrency properties vs. `[U]` `sequential_hole` logic, synthesizes
   CTL/LTL + declarative `ConstraintPattern` + semantic `Health` (`BugKind`) contracts
   in an **isolated** prompt (preventing specification-model collusion), validates
   contracts via Rust SSoT (`validate-contract`) with deterministic NL back-translation
   and non-vacuity checks, and optionally verifies an abstract Requirement Net
   (`ReqIR` / `check-req`).
2. **Stage 1/2 Model Verification (`backends/concir` + `backends/unipn`):**
   Structured ConcIR (`SCIR`) models (`lock_guard`, `rwlock_*_guard`, `while_wait`,
   `seq_hole`, `TypeHole`, multi-module `provides`/`requires`, `req` & `milestone` tags)
   are lowered to flat CIR with a `TraceMap` and exhaustively model-checked on top of
   `UniPN` (high-level colored tokens, symmetry canonicalization, first-class
   `BroadcastSync` for `notify_all`, CTL/LTL + higher-order `BugKind` health obligations,
   and **non-vacuity enforcement**), plus optional two-net design refinement
   (`verify-design`: $N_{\text{req}} \sqsubseteq_{\text{ext}} N_{\text{code}}$) (Loop A).
3. **Stage 3/4 Code Static & Modular MIR Refinement Verification (`backends/spn` +
   `concir-backend verify-refinement`):** Verified CIR emits a structured multi-file
   Rust skeleton (`src/main.rs`, `src/domain.rs` with `TypeHole`s, `src/<mod>.rs`).
   An LLM fills only `SeqHole`s and `TypeHole`s, and pluggable static verifiers check
   **multi-file purity (`O1`)** and **branch-pruning MIR stuttering refinement (`O2`:
   $N_{\text{code}} \sqsubseteq_{\text{sync}} N_{\text{mir}}$)**—whole-program or per-module
   via `--modular-refinement` (`spn --focus-module <m>` + `verify-refinement --module <m>`).
4. **Bi-level iterative repair & traceability:** Hole- or TypeHole-attributable
   failures repair *only* the offending `h*`/`th*` IDs (Loop B); architectural
   impossibilities escalate back to Stage 2 SCIR revision (Loop C). Every run emits
   `traceability_manifest.json` linking
   `Clause ID -> Contract Property (with NL explanation & vacuity status) -> ReqIR / Design Refinement -> Module::Function::SID -> SeqHole/TypeHole -> Rust File:LineRange -> Verdict`.

## End-to-End Pipeline (Stage 0 + Loops A / B / C)

```
Free-Form NL (Entry A) or Pre-Authored R1..Rn (Entry B)
          │
          ▼
┌────────────────────────────── Stage 0: Autoformalization ──────────────────────────────────────────┐
│  Step 0.1 nl_to_clauses (entities + R1..Rn [V]/[U]) ──▶ Step 0.2 isolated clauses_to_contract       │
│  ──▶ Step 0.3 Rust SSoT validate-contract (NL back-translation + non-vacuity)                       │
│  ──▶ [optional] ReqIR check-req (N_req sanity, deadlock-freedom & witness check) ──▶ Frozen Spec    │
└──────────────────────────────────────────────────────────┬─────────────────────────────────────────┘
          │                                                ▼
┌─────────┼──────────────────── Stage 1/2: Model Verification (Loop A) ──────────────────────────────┐
│  LLM generates SCIR v5 (lock_guard, RwLock, TypeHole, seq_hole, milestone, multi-module)           │
│  ──▶ concir-backend lower (TraceMap) ──▶ check / support / summarize                                │
│  ──▶ explore (UniPN CTL/LTL + Pattern + Health BugKind) + [optional] verify-design (N_req ⊑ N_code)│
│         ▲                                                                     │                    │
│         └──────────── counterexample + vacuity + refinement feedback ─────────┘                    │
└───────────────────────────────────────────────────────────────────────────────┬────────────────────┘
          ▲                                                                     │ complete PASS
          │ Loop C: cross-layer escalation                                      ▼
          │ (explicit escalate or exhausted Loop B)        concir-backend codegen (src/main.rs,
          │                                                src/domain.rs TypeHoles, src/<mod>.rs)
          │                                                                     │
          │                                                                     ▼
┌─────────┴──────────────────── Stage 3/4: Code Verification (Loop B) ───────────────────────────────┐
│  LLM fills SeqHole(s) & TypeHole(s) ──▶ AstHolePurityPlugin (O1 purity across all src/*.rs)        │
│         ▲                                        │                                                 │
│         │                                        ▼                                                 │
│         │            SpnMirRefinementPlugin (O2: N_code ⊑ N_mir, whole-program or per-module)      │
│         │                                        │                                                 │
│         └── offending h*/th*-only repair ────────┴──▶ [optional] dynamic conform + manifest.json   │
└────────────────────────────────────────────────────────────────────────────────────────────────────┘
```

## Repository Layout

```
ConcPlanVerify/
├── pyproject.toml                  # PEP 621 package metadata (`concplan`, `concplan-mcp`, `src/` layout)
├── todolist.md                     # Prioritized architectural critique, open gaps, and engineering roadmap
├── backends/
│   ├── unipn/                      # Unified Petri Net engine (`hln` colored nets, `BroadcastSync`, modular `analysis/temporal/`, `refinement`)
│   ├── concir/                     # 7-crate Rust workspace (`concir-backend` SSoT CLI)
│   │   └── crates/
│   │       ├── concir-ir/          # AST, SCIR -> CIR lowering + TraceMap, ReqIR (`concir-req-ir/1`), Contract & Pattern specs
│   │       ├── concir-sem/         # Validated semantic IR (`SemProgram`), static checker, feature matrix
│   │       ├── concir-codegen/     # Structured Rust skeleton emitter (`TypeHole`, `SeqHole`, `cir_trace` runtime)
│   │       ├── concir-engine/      # Unified Petri net compiler (`ReqIR` & `SemProgram` -> `UniPN`) & explicit-state explorer
│   │       ├── concir-verify/      # CTL/LTL + higher-order `BugKind` verifier, contract SSoT validator, `design` & `mir` refinement
│   │       ├── concir-repair/      # Deterministic lock-order repair synthesis (`repair`)
│   │       └── concir-cli/         # Unified `concir-backend` binary entrypoints
│   ├── spn/                        # Rust `rustc_driver` MIR Petri-net extractor (`spn --export-concir-net --focus-module`)
│   └── third_party/                # Optional local static analyzers (e.g. `lockbud/`, gitignored)
├── src/
│   └── concplan/
│       ├── __init__.py             # Top-level package re-exports
│       ├── __main__.py             # CLI entrypoint (`concplan` / `python -m concplan`)
│       ├── cli/                    # Argument parser & subcommand dispatchers
│       ├── formalize/              # Stage 0 dual-entry autoformalization & thin delegation to `validate-contract`
│       ├── core/                   # Toolchain discovery, `client/` (`ConcirClient` subprocess boundary), LLM providers, prompts
│       ├── model_verify/           # SCIR normalization, `verify_model_candidate`, `WholeArtifactRevisionWorkflow`
│       ├── code_verify/            # `AstHolePurityPlugin` (O1), `SpnMirRefinementPlugin` (O2), `LockbudPlugin`, dynamic conformance
│       ├── pipeline/               # `e2e.py` (Stage 0 + Loops A/B/C), hole fill/repair prompts, `traceability_manifest`, examples
│       ├── mcp/                    # Zero-dependency stdio MCP server (`concplan-mcp`, 14 formal verification tools)
│       └── prompts/                # Bundled v5 prompt assets loaded via `importlib.resources`
├── tests/                          # Unit, Stage 0, two-net refinement, MCP, and live ConcIR/SPN E2E test suites
├── examples/                       # Natural-language concurrency benchmarks (`spec.md` -> Stage 0 -> SCIR -> MIR refinement)
└── docs/
    ├── ARCHITECTURE.md             # Layer-by-layer v5 architecture & extension guide
    └── REFINEMENT_SPEC.md          # Authoritative wire schemas, CLI flags, and exit codes across backends and Python
```

## Build Prerequisites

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

4. **Optional `lockbud` (for `LockbudPlugin`):**

   Discovered automatically in `backends/third_party/lockbud/target/{release,debug}/`
   (or override via `CONCIR_LOCKBUD`).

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
PYTHONPATH=src python -m concplan explore program.json contract.json
PYTHONPATH=src python -m concplan verify-design --req req_ir.json --code program.json
PYTHONPATH=src python -m concplan repair program.json contract.json --strategy all
PYTHONPATH=src python -m concplan export-cvn program.json --output program.cvn.json
PYTHONPATH=src python -m concplan verify-refinement \
  --spec program.json --impl-net impl_net.json \
  --contract contract.json --codegen-map codegen_filled.json --module worker
```

### End-to-End Bi-Level Pipeline (`e2e`)

```bash
# From free-form NL with Stage 0 + modular per-module MIR refinement:
PYTHONPATH=src python -m concplan --out out/e2e-v5 e2e \
  --nl-file spec.txt \
  --provider deepseek --model deepseek-chat \
  --run-summarize --modular-refinement --report out/e2e_v5.json

# Against an example (Entry A from spec.md):
PYTHONPATH=src python -m concplan --out out/e2e-demo e2e \
  --example config_cache --from-nl \
  --provider deepseek --model deepseek-chat \
  --run-summarize --report out/e2e_report.json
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

- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — Modular v5 architecture across
  `UniPN`, the 7-crate `ConcIR` workspace, `SPN`, and `concplan`.
- [`docs/REFINEMENT_SPEC.md`](docs/REFINEMENT_SPEC.md) — Authoritative wire schemas
  (`concir-requirements/2`, `concir-contract-validation/1`, `concir-req-ir/1`,
  `concir-req-check/1`, `concir-design-refinement/1`, `concir-trace-map/1`,
  `concir-module-summary/1`, `concir-impl-net/1`, `concir-refinement-report/1`,
  `concir-traceability-manifest/1`) and exit codes.
- [`todolist.md`](todolist.md) — Open architectural limitations, soundness gaps,
  and prioritized improvement roadmap.
