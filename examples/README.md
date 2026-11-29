# ConcPlanVerify Examples

All examples under `examples/<name>/` use the **NL-Only Verified Plan Mode** (`spec.md` only). No pre-baked `REQUIREMENTS.md`, `requirements.json`, `contract.json`, or `model.scir.json` files are shipped in `examples/`.

## Available Benchmarks

| Example | Domain | Entry File | Summary |
| :--- | :--- | :--- | :--- |
| `account_transfer` | fintech / lock-ordering | [spec.md](account_transfer/spec.md) | Atomic cross-account transfers with lock ordering and balance conservation |
| `batch_barrier` | parallel-compute / condvar-barrier | [spec.md](batch_barrier/spec.md) | Two-stage parallel workers synchronizing cleanly at a phase gate |
| `config_cache` | concurrent-cache / rwlock | [spec.md](config_cache/spec.md) | Concurrent read-mostly config cache with atomic updates |
| `connection_pool` | resource-pool / bounded-semaphore | [spec.md](connection_pool/spec.md) | Bounded concurrent connection lease manager with capacity and leak safety |
| `task_handoff` | messaging / bounded-channel | [spec.md](task_handoff/spec.md) | Bounded producer-consumer handoff with clean shutdown |
| `visit_counter` | telemetry / synchronized-counter | [spec.md](visit_counter/spec.md) | Exact concurrent counter without lost updates |

## Running an Example

```powershell
# Phase 1: Generate IntentContract + UniPN/SCIR-verified model + plan.md (DeepSeek default)
python -m concplan plan --example account_transfer --out-dir out/account_transfer

# Optional Phase 1b: Revise the plan in natural language
python -m concplan revise --from out/account_transfer --feedback "Increase worker count to 3 and use 64-bit balances"

# Phase 2: Approve and build verified Rust skeleton + filled crate
python -m concplan build --plan out/account_transfer --approve --run-dynamic-conform
```
