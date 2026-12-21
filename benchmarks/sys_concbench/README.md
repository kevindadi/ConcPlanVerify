# Sys-ConcBench: CWE-Driven Multi-Module System-Level Specification Suite

**Sys-ConcBench** is the Tier-2, specification-only benchmark for evaluating concurrent Safe Rust system construction from PRD/RFC-style requirements (`Bare Agent` vs `Track A` vs `Track B Plan-First` + `concverify`). Unlike single-file micro-benchmarks in `benchmarks/nl_concbench/`, every task requires synthesizing a **multi-module crate** (4 domain modules + `src/main.rs`, roughly **280–580 LOC**, `#![forbid(unsafe_code)]`, zero external crates).

## Architecture: Base Systems × Business Variants

- **4 Base Systems** (`base_systems/`): Realistic multi-module service domains with typed DTOs, domain errors, state structs, and service facades.
- **16 Business Variants** (`variants/`): Four concurrent feature requirements layered onto each base system, placing synchronization hazards naturally inside real product workflows.
- **Anti-Contamination Overlays** (`domain_transfer_overlays.json`): Two cross-industry re-skinning dictionaries per base system (8 overlays total) so evaluators can deterministically rename modules, types, and metric units while preserving all formal invariants.

## Model-Visible vs. Evaluator-Only Separation

To prevent leakage of implementation hints or defect labels:

| Layer | Fields | Visibility |
|---|---|---|
| **Model-Visible PRD/RFC** | `system_overview`, `modules`, `core_invariants`, `title`, `natural_language_spec`, `interface_extensions`, `behavioral_obligations` | Sent to the model under test (**WHAT only**: external behavior, concurrency workloads, safety/liveness/consistency guarantees) |
| **Evaluator-Only Metadata** | `cwe_provenance`, `formal_contract`, `structural_constraints` | Stripped before prompting; consumed solely by the evaluator, anti-cheat linter, and `concverify` |

Model-visible fields intentionally exclude low-level synchronization primitive names, memory-ordering identifiers, arithmetic helper names, and defect acronyms (`CWE-*`, `CVE-*`, etc.) so the model must design the synchronization architecture itself.

## CWE Concurrency Failure Coverage

The taxonomy maps representative high-frequency concurrency failure families found in real-world systems and Rust ecosystem advisories (without fabricating crate-specific CVE IDs or CVSS scores):

| CWE Category | Failure Family | Primary / Secondary Variant Coverage |
|---|---|---|
| `CWE-833` | Deadlock & circular wait across multi-resource or phased flows | `01_ecom_v1_flash_sale_bundle`, `01_ecom_v4_multi_warehouse_rebalance`, `02_kv_v1_cross_shard_migration`, `04_gw_v4_two_phase_shard_commit` (plus secondary) |
| `CWE-367` | Check-then-act race across concurrent claims or eviction | `01_ecom_v2_coupon_campaign`, `04_gw_v1_conn_pool_lease_eviction` |
| `CWE-362` | Shared-resource atomicity & class-overlap race | `03_sched_v4_class_exclusive_gpu_gate` (plus secondary across variants) |
| `CWE-667` | Improper locking, fairness starvation, & blocking fallback | `02_kv_v4_tiered_rwlock_cache`, `03_sched_v3_work_stealing_fallback` (plus secondary) |
| `CWE-821` | Incorrect synchronization protocol (rendezvous, shutdown, coalescing, role ratio) | `02_kv_v3_phased_compaction_barrier`, `03_sched_v1_bounded_mpmc_shutdown`, `04_gw_v2_singleflight_cache_fill`, `04_gw_v3_quorum_role_assembly` |
| `CWE-665` | Improper initialization violating baseline invariants at startup | `02_kv_v2_wal_epoch_buffer_boot` (plus secondary) |
| `CWE-662` | Improper synchronization visibility/ordering across threads | `03_sched_v2_tenant_quota_rate_limit` |
| `CWE-682` | Incorrect calculation breaking exact conservation/reconciliation | `01_ecom_v3_checkout_vs_refund` (plus secondary) |
| `CWE-190` | Integer overflow/wraparound breaking monotonic counters or budgets | Secondary across `01_ecom_v2_coupon_campaign`, `01_ecom_v3_checkout_vs_refund`, `02_kv_v2_wal_epoch_buffer_boot`, `03_sched_v2_tenant_quota_rate_limit` |

## 4 Base Systems × 4 Business Variants Matrix

| Base System ID | Modules | V1 | V2 | V3 | V4 |
|---|---|---|---|---|---|
| `01_ecommerce_platform` | `catalog`, `inventory`, `checkout`, `settlement` | `01_ecom_v1_flash_sale_bundle` (`CWE-833`, hard) | `01_ecom_v2_coupon_campaign` (`CWE-367`, medium) | `01_ecom_v3_checkout_vs_refund` (`CWE-682`, hard) | `01_ecom_v4_multi_warehouse_rebalance` (`CWE-833`, expert) |
| `02_kv_storage_engine` | `shard`, `buffer_pool`, `wal`, `compaction` | `02_kv_v1_cross_shard_migration` (`CWE-833`, hard) | `02_kv_v2_wal_epoch_buffer_boot` (`CWE-665`, medium) | `02_kv_v3_phased_compaction_barrier` (`CWE-821`, hard) | `02_kv_v4_tiered_rwlock_cache` (`CWE-667`, expert) |
| `03_tenant_job_scheduler` | `queue`, `quota`, `worker_pool`, `admission` | `03_sched_v1_bounded_mpmc_shutdown` (`CWE-821`, hard) | `03_sched_v2_tenant_quota_rate_limit` (`CWE-662`, hard) | `03_sched_v3_work_stealing_fallback` (`CWE-667`, medium) | `03_sched_v4_class_exclusive_gpu_gate` (`CWE-362`, expert) |
| `04_cloud_gateway_broker` | `conn_pool`, `cache_flight`, `quorum_broker`, `shard_tx` | `04_gw_v1_conn_pool_lease_eviction` (`CWE-367`, medium) | `04_gw_v2_singleflight_cache_fill` (`CWE-821`, hard) | `04_gw_v3_quorum_role_assembly` (`CWE-821`, expert) | `04_gw_v4_two_phase_shard_commit` (`CWE-833`, expert) |

## Formal Contracts & Offline Validation

Each variant's `formal_contract.domain_contract` conforms directly to `concverify`'s `DomainInvariant` schema (`conservation`, `bounds`, `monotonic`, `predicate`) with `scope.structs` and `Var`/`Pre` fields grounded in the declared `"state"` structs of the base system or variant extension.

Run the full offline validation suite (schema, zero-code gate, anti-spoiler lint, AST & struct-field cross-check, overlay/README checks, and optional live `concverify validate-contract` verification):

```bash
PYTHONPATH="src:." CONCPLAN_RUN_LIVE_LLM_TESTS=0 python -B -X utf8 -m unittest tests/test_sys_concbench_schema.py -v
```
