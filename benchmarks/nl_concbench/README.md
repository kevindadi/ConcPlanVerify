# NL-ConcBench: Specification-Only Concurrent Program Construction Benchmark

**NL-ConcBench** is the canonical, Git-tracked specification suite for evaluating LLM-based concurrent Rust program construction (`Bare Agent` vs `Code-First Track A + concplan-mcp` vs `Plan-First Track B + concplan-mcp`, as well as cross-model verification & repair).

## Design Principles

1. **Zero Concrete Code in Git**: Every task under `specs/` contains **only**:
   - Natural-language problem specification (`natural_language_spec`),
   - Declarative API & crate constraints (`interface_contract`, e.g., `#![forbid(unsafe_code)]`, zero external crates, struct/field/function signatures),
   - Formal verification contract (`formal_contract`, directly consumable by `concverify`),
   - Declarative behavioral & anti-vacuity structural constraints (`behavioral_constraints`, `structural_constraints`).
   No buggy starter implementations, no reference solutions, and no test code are stored in this repository.
2. **Anti-Contamination by Construction**:
   - Models must synthesize complete Safe Rust concurrent implementations **from scratch** rather than patching toy snippets.
   - `domain_skins.json` supplies declarative industrial domain-transfer vocabularies (orbital telemetry, cryo-chain vaults, GPU VRAM arenas, ER triage wards, microgrid substations, UAV corridors, cleanroom fabs, maritime berths) so evaluators can deterministically re-skin identifiers and numeric constants per `--seed`.
3. **12 Common Concurrency Patterns & Engineering Scenarios**:

| # | Spec ID | Concurrency Pattern | Engineering Scenario | Core Primitives |
|---|---|---|---|---|
| 01 | `01_atomic_ledger_transfer` | Mutex conservation & unwind safety | Dual-bucket balance transfer under overflow/underflow | `Mutex` |
| 02 | `02_quota_reservation_pool` | Transactional reservation & early-error rollback | Resource quota pool with typed error rejection | `Mutex` |
| 03 | `03_monotonic_epoch_registry` | Versioned registry (`InitState` + `Bounds` + `Monotonic`) | Capacity-bounded state with strictly non-regressing epoch | `Mutex` |
| 04 | `04_dual_resource_order` | Cross-function dual-lock ordering (ABBA-free) | Two concurrent workers calling shared helper on two locks | `Arc`, `Mutex`, `thread::spawn` |
| 05 | `05_three_way_rwlock_ring` | 3-way multi-resource ring lock ordering | Three concurrent `RwLock` writers + final read snapshot | `Arc`, `RwLock`, `thread::spawn` |
| 06 | `06_atomic_check_and_commit` | Atomic check-then-act (anti-TOCTOU) | High-contention 4-thread inventory reservation | `Arc`, `Mutex`, `thread::spawn` |
| 07 | `07_phased_barrier_pipeline` | Phased barrier rendezvous | Multi-worker phase-1 accumulation + barrier + phase-2 commit | `Arc`, `Barrier`, `Mutex`, `thread::spawn` |
| 08 | `08_scoped_worker_aggregator` | Structured scoped concurrency | Stack-borrowed dual-shard parallel aggregation | `Mutex`, `thread::scope` |
| 09 | `09_condvar_bounded_handoff` | Condition-variable producer-consumer gate | Single-slot handoff guarded against spurious wakeups | `Arc`, `Mutex`, `Condvar`, `thread::spawn` |
| 10 | `10_trylock_contention_fallback` | Non-blocking `try_lock` contention fallback | Latency-sensitive primary lock with secondary fallback tally | `Arc`, `Mutex`, `thread::spawn` |
| 11 | `11_atomic_cas_rate_limiter` | Lock-free atomic CAS & release/acquire ordering | Multi-threaded bounded token bucket via `AtomicU64` | `Arc`, `AtomicU64`, `Ordering`, `thread::spawn` |
| 12 | `12_coupled_shard_coordinator` | Coupled protocol + domain + `InitState` coordinator | Scoped dual-lock coordination + conserved bounded ledger | `Mutex`, `thread::scope` |

## Cross-Model Verification Protocol

Because every spec fixes only the declarative interface & formal contract while leaving implementation completely free to each LLM:
- **Stage 1 (Construction)**: Multiple frontier models independently construct Safe Rust programs from the same natural-language spec.
- **Stage 2 (Formal Audit)**: `concverify` extracts MIR and verifies protocol liveness + SMT invariants + `InitState` across all models' natural code outputs.
- **Stage 3 (Cross-Model Counterexample Repair)**: Any hidden concurrency defect discovered in Model A's test-passing code can be handed (with vs. without `concverify` counterexamples) to Model A or Model B for controlled repair evaluation.
