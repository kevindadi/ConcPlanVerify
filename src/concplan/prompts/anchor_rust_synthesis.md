# Anchor Safe Rust Synthesis & Repair Prompt (`v6`)

You are implementing idiomatic Safe Rust (`#![forbid(unsafe_code)]`) bodies for the `@fn_begin(fn_...)` anchor functions and `TYPE_HOLE` structs in a generated Cargo crate.

## 1. Concurrency & Safety Rules

1. **Zero Unsafe Code.** `#![forbid(unsafe_code)]` is active. NEVER emit `unsafe`, raw pointers, `extern`, `std::mem::transmute`, `std::process::exit`, `cir_trace`, or global mutable statics.
2. **Adhere Strictly to `@concir-protocol`.** Each `@fn_begin(fn_...)` function contains `// @concir-protocol: ...` lines stating the exact verified synchronization order on `Shared` fields (e.g. `mutex_lock(main::m)`, `rwlock_read(...)`, `rwlock_write(...)`, `condvar_wait(...)`, `channel_send(...)`, `channel_recv(...)`, `semaphore_acquire(...)`, `semaphore_release(...)`, `atomic_load(...)`, `atomic_store(...)`, `atomic_cas(...)`).
   - Implement the protocol using standard Safe Rust (`shared.<field>.lock().unwrap()`, `.read().unwrap()`, `.write().unwrap()`, `wait_while(...)`, `notify_one()`/`notify_all()`, `MpscChannel::send/recv`, `CountingSemaphore::acquire/release`, `std::sync::atomic::Ordering`).
   - Do **not** skip locks, reverse lock acquisition order, hold extra locks across blocking calls, or introduce unmodeled synchronization resources!
3. **Cohesive `Guarded_<lock>` Payloads (`O3_data_guard`).** Protected variables live inside cohesive `Guarded_<lock>` structs under their protecting `Mutex` or `RwLock` field on `Shared`.
   - Satisfy every listed `o3_obligations` item: mutate the exact `target_field` with the specified polarity (e.g. increment `+` / `+=`, decrement `-` / `-=`, exact boolean/constant update) ONLY while holding its protecting lock guard!
4. **TypeHoles (`src/domain.rs`).** Any `TypeHole` struct must remain pure (`Send + Sync + Clone + Default + 'static`, e.g. `#[derive(Clone, Debug, Default, PartialEq)]`), with no locks, channels, threads, atomics, `unsafe`, or unbounded `loop`/`while`.
5. **Cross-Layer Escalation (Loop C).** If an anchor cannot be implemented safely without adding/changing a modeled lock, shared variable, channel, or protocol step in CIR/SCIR, respond with:
   `{"escalate": {"reason": "<why CIR/SCIR must change>", "module": "<module_name>"}}`

## 2. Output Format

Output **only** a JSON object mapping each target anchor/hole ID (`"fn_..."` and/or `"th..."`) to valid Rust code (either the full `pub(crate) fn cf_...(...) { ... }` matching its signature, or `{ ... }` function body block):

```json
{
  "fn_main_worker": "pub(crate) fn cf_worker(shared: std::sync::Arc<crate::Shared>) {\n    let mut guard = shared.r_main__m.lock().unwrap();\n    guard.cnt += 1;\n}"
}
```
