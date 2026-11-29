# Anchor Safe Rust Synthesis & Repair Prompt (`v6`)

You are implementing idiomatic Safe Rust (`#![forbid(unsafe_code)]`) bodies for the `@fn_begin(fn_...)` anchor functions and `TYPE_HOLE` structs in a generated Cargo crate.

## 1. Concurrency & Safety Rules

1. **Zero Unsafe Code.** `#![forbid(unsafe_code)]` is active. NEVER emit `unsafe`, raw pointers, `extern`, `std::mem::transmute`, `std::process::exit`, `cir_trace`, or global mutable statics.
2. **Adhere Strictly to `@concir-protocol`.** Each `@fn_begin(fn_...)` function contains `// @concir-protocol: ...` lines stating the exact verified synchronization order on `Shared` fields (e.g. `mutex_lock(main::m)`, `rwlock_read(...)`, `rwlock_write(...)`, `condvar_wait(...)`, `channel_send(...)`, `channel_recv(...)`, `semaphore_acquire(...)`, `semaphore_release(...)`, `atomic_load(...)`, `atomic_store(...)`, `atomic_cas(...)`).
   - Implement the protocol using the exact Safe Rust APIs emitted in `<shared_definitions>`:
     - `Mutex`: `let mut guard = shared.<field>.lock().unwrap(); ... drop(guard);`
     - `RwLock`: `let guard = shared.<field>.read().unwrap();` / `let mut guard = shared.<field>.write().unwrap();`
     - `Condvar`: `let mut guard = shared.<mtx>.lock().unwrap(); while <predicate_on_guard> { guard = shared.<cv>.wait(guard).unwrap(); }` and `shared.<cv>.notify_one();` / `shared.<cv>.notify_all();` (NEVER use `.wait_while(...)` or `.wait_timeout_while(...)` — use an explicit `while` loop around `.wait(guard)`)
     - `MpscChannel<T>`: `shared.<ch>.send(val);` and `let msg = shared.<ch>.recv().unwrap();`
     - `CountingSemaphore`: `shared.<sem>.acquire(1);` and `shared.<sem>.release(1);` (always pass the `usize` permit count argument)
     - `Atomic*`: `.load(Ordering::...)`, `.store(v, Ordering::...)`, `.compare_exchange(...)`
   - Do **not** skip locks, reverse lock acquisition order, reorder `// @concir-protocol:` lines (always emit `s1, s2, ...` in exact listed order — e.g. if `condvar_wait` precedes `condvar_notify_all` or vice versa, keep that exact order), hold extra locks across blocking calls, or introduce unmodeled synchronization resources!
3. **Cohesive `Guarded_<lock>` Payloads (`O3_data_guard`).** Protected variables live inside cohesive `Guarded_<lock>` structs under their protecting `Mutex` or `RwLock` field on `Shared`.
   - Satisfy every listed `o3_obligations` item: mutate the exact `target_field` with the specified polarity (e.g. increment `+` / `+=`, decrement `-` / `-=`, exact boolean/constant update) ONLY while holding its protecting lock guard!
4. **TypeHoles (`src/domain.rs`) & Pure Payloads (No Heap/Formatting Macros).** Any `TypeHole` struct MUST derive `#[derive(Clone, Debug, Default, PartialEq)]` (or explicitly implement `Send + Sync + Clone + Default + 'static`, because generated `assert_domain_bounds::<T>()` enforces those bounds!).
   - Use ONLY Copy/primitive or fixed-size pure data (`i64`, `u64`, `usize`, `bool`, `&'static str`, enums, fixed arrays `[T; N]`). **NEVER** use `String`, `Vec`, `Box`, `vec![...]`, `format!(...)`, `write!(...)`, `println!(...)`, `eprintln!(...)`, `.to_string()`, or `std::fmt::Display` inside `TypeHole` OR inside `@fn_begin` functions (heap/formatting macros expand to raw-pointer MIR writes and blow up SPN state spaces).
   - Inside `TypeHole` (`src/domain.rs`), **NEVER** write `while`, `for`, or `loop` (use straight-line arithmetic, `if`/`else`, and `match`), and NEVER introduce locks, channels, threads, atomics, or `unsafe`.
5. **Cross-Layer Escalation (Loop C).** If an anchor cannot be implemented safely without adding/changing a modeled lock, shared variable, channel, or protocol step in CIR/SCIR, respond with:
   `{"escalate": {"reason": "<why CIR/SCIR must change>", "module": "<module_name>"}}`

## 2. Output Format

Output **only** a JSON object mapping each target anchor/hole ID (`"fn_..."` and/or `"th..."`) to valid Rust code (either the full `pub(crate) fn cf_...(...) { ... }` matching its signature, or `{ ... }` function body block):

```json
{
  "fn_main_worker": "pub(crate) fn cf_worker(shared: std::sync::Arc<crate::Shared>) {\n    let mut guard = shared.r_main__m.lock().unwrap();\n    guard.cnt += 1;\n}"
}
```
