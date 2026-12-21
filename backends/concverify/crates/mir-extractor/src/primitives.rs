//! Table-driven MIR concurrency primitive, container, and closure path classifier.
//!
//! Pure string-based classification with zero `rustc_*` dependencies so unit
//! tests execute cleanly under `cargo test -p mir-extractor --bin concverify-mir`.

#![allow(dead_code)]

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum LockLib {
    Std,
    ParkingLot,
    Tokio,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum LockKind {
    Mutex,
    RwLock,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum LockMethod {
    New,
    Lock,
    Read,
    Write,
    TryLock,
    TryRead,
    TryWrite,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum CondvarMethod {
    New,
    Wait,
    NotifyOne,
    NotifyAll,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum BarrierMethod {
    New,
    Wait,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum SemaphoreMethod {
    New,
    Acquire,
    TryAcquire,
    AddPermits,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum ChannelLib {
    StdMpsc,
    Crossbeam,
    TokioMpsc,
    TokioOneshot,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum ChannelMethod {
    BoundedNew,
    UnboundedNew,
    OneshotNew,
    Send,
    Recv,
    TrySend,
    TryRecv,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum AtomicMethod {
    New,
    Load,
    Store,
    Swap,
    FetchAdd,
    FetchSub,
    FetchAnd,
    FetchOr,
    FetchXor,
    FetchMax,
    FetchMin,
    CompareExchange,
    CompareExchangeWeak,
    Other,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum ThreadMethod {
    Spawn,
    Join,
    Scope,
    ScopeSpawn,
    YieldHint,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum ClosureCallKind {
    Call,
    CallMut,
    CallOnce,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum ContainerOp {
    VecNew,
    VecPush,
    VecPop,
    VecLen,
    VecAsSlice,
    IntoIter,
    IterNext,
    IterMap,
    IterCollect,
    ArrayFromFn,
    Index,
    MapNew,
    MapInsert,
    MapGet,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum GuardKind {
    BlockingStd,
    BlockingParkingLot,
    AsyncTokio,
    SemaphorePermit,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum PrimitiveOp {
    Lock {
        lib: LockLib,
        kind: LockKind,
        method: LockMethod,
    },
    Condvar {
        method: CondvarMethod,
    },
    Barrier {
        method: BarrierMethod,
    },
    Semaphore {
        method: SemaphoreMethod,
    },
    Channel {
        lib: ChannelLib,
        method: ChannelMethod,
    },
    Atomic {
        method: AtomicMethod,
    },
    Thread {
        method: ThreadMethod,
    },
    ClosureCall(ClosureCallKind),
    PoisonIntoInner,
    PureDiscriminant,
    Container(ContainerOp),
    ArcNew,
    ArcClone,
    BoxNew,
    Drop,
    Deref,
    TryBranch,
    TryFromResidual,
    TransparentWrapper,
    CheckedArith,
}

/// Returns `true` when `lib`'s lock methods return a guard directly instead of
/// wrapping it in `LockResult<Guard>` (`parking_lot`).
pub fn is_direct_lock_guard_lib(lib: LockLib) -> bool {
    matches!(lib, LockLib::ParkingLot)
}

/// Returns `true` when holding a guard of type `ty_str` across `.await` blocks
/// the async executor thread. `tokio::sync::*Guard` is async-aware and returns `false`.
pub fn is_blocking_guard_across_await(ty_str: &str) -> bool {
    matches!(
        classify_guard_type(ty_str),
        Some(GuardKind::BlockingStd | GuardKind::BlockingParkingLot)
    )
}

/// Returns `true` for boolean atomics across legacy (`AtomicBool`) and Rust 1.102
/// generic (`Atomic<bool>`) representations.
pub fn is_atomic_bool_ty(ty_str: &str) -> bool {
    ty_str.contains("AtomicBool") || ty_str.contains("Atomic<bool>")
}

/// Returns `true` for raw-pointer atomics (`AtomicPtr<T>` / `Atomic<*mut T>` / `Atomic<*const T>`),
/// which must remain fail-closed rather than modeled as scalar integers.
pub fn is_atomic_ptr_ty(ty_str: &str) -> bool {
    ty_str.contains("AtomicPtr") || ty_str.contains("Atomic<*")
}

/// Extract the outer type path (everything before the first `<`), stripping
/// leading references (`&`, `&mut `).
fn outer_type_path(ty_str: &str) -> &str {
    let mut t = ty_str.trim();
    loop {
        if let Some(rest) = t.strip_prefix('&') {
            t = rest.trim_start();
            if let Some(rest) = t.strip_prefix("mut ") {
                t = rest.trim_start();
            } else if let Some(rest) = t.strip_prefix('\'') {
                t = rest
                    .split_once(char::is_whitespace)
                    .map_or(rest, |(_, r)| r.trim_start());
                if let Some(rest) = t.strip_prefix("mut ") {
                    t = rest.trim_start();
                }
            }
        } else {
            break;
        }
    }
    t.split('<').next().unwrap_or(t).trim()
}

/// Classify a MIR type string into a lock/permit guard kind, if recognized.
/// Inspects only the outer type constructor so wrappers like
/// `PoisonError<MutexGuard<T>>`, `TryLockError<MutexGuard<T>>`, or
/// `Result<MutexGuard<T>, E>` return `None`.
pub fn classify_guard_type(ty_str: &str) -> Option<GuardKind> {
    let outer = outer_type_path(ty_str);
    let short = outer.rsplit("::").next().unwrap_or(outer);

    let is_tokio = outer.starts_with("tokio::sync::") || outer.contains("::tokio::sync::");
    let is_parking_lot = outer.starts_with("parking_lot::")
        || outer.contains("::parking_lot::")
        || outer.starts_with("lock_api::")
        || outer.contains("::lock_api::");
    let is_std = outer.starts_with("std::sync::") || outer.contains("::std::sync::");

    if is_tokio {
        if matches!(short, "SemaphorePermit" | "OwnedSemaphorePermit") {
            return Some(GuardKind::SemaphorePermit);
        }
        if matches!(
            short,
            "MutexGuard"
                | "OwnedMutexGuard"
                | "RwLockReadGuard"
                | "RwLockWriteGuard"
                | "RwLockMappedWriteGuard"
                | "OwnedRwLockReadGuard"
                | "OwnedRwLockWriteGuard"
                | "OwnedRwLockMappedWriteGuard"
        ) {
            return Some(GuardKind::AsyncTokio);
        }
        return None;
    }

    if is_parking_lot {
        if matches!(
            short,
            "MutexGuard"
                | "MappedMutexGuard"
                | "RwLockReadGuard"
                | "RwLockWriteGuard"
                | "RwLockUpgradableReadGuard"
                | "MappedRwLockReadGuard"
                | "MappedRwLockWriteGuard"
        ) {
            return Some(GuardKind::BlockingParkingLot);
        }
        return None;
    }

    if is_std {
        if matches!(
            short,
            "MutexGuard" | "RwLockReadGuard" | "RwLockWriteGuard"
        ) {
            return Some(GuardKind::BlockingStd);
        }
        return None;
    }

    if matches!(short, "SemaphorePermit" | "OwnedSemaphorePermit") {
        return Some(GuardKind::SemaphorePermit);
    }
    if outer == short
        && matches!(
            short,
            "MutexGuard" | "RwLockReadGuard" | "RwLockWriteGuard"
        )
    {
        return Some(GuardKind::BlockingStd);
    }

    None
}

/// Strip generic parameter lists `<...>` while preserving:
/// - `<impl ...>` blocks (e.g. `core::sync::atomic::<impl AtomicU64>::fetch_sub`)
/// - leading UFCS headers `<Type as Trait>::method` / `<Type>::method`
/// - `->` arrows inside closures / fn pointers (never decrement angle depth).
pub fn normalize_def_path(path: &str) -> String {
    let mut out = String::with_capacity(path.len());
    let chars: Vec<char> = path.chars().collect();
    let mut i = 0;
    let mut brace_depth = 0usize;
    let mut keep_depth: Vec<bool> = Vec::new();
    while i < chars.len() {
        let ch = chars[i];
        if ch == '{' {
            brace_depth += 1;
            if keep_depth.iter().all(|&k| k) {
                out.push(ch);
            }
            i += 1;
            continue;
        }
        if ch == '}' {
            brace_depth = brace_depth.saturating_sub(1);
            if keep_depth.iter().all(|&k| k) {
                out.push(ch);
            }
            i += 1;
            continue;
        }
        if brace_depth > 0 {
            if keep_depth.iter().all(|&k| k) {
                out.push(ch);
            }
            i += 1;
            continue;
        }
        if ch == '<' {
            let is_impl = chars[i..].starts_with(&['<', 'i', 'm', 'p', 'l', ' ']);
            let is_leading_ufcs = i == 0 && keep_depth.is_empty();
            if is_impl || is_leading_ufcs {
                keep_depth.push(true);
                out.push(ch);
            } else {
                // Remove preceding `::` when stripping turbofish `::<T>`.
                if keep_depth.iter().all(|&k| k) && out.ends_with("::") {
                    out.truncate(out.len() - 2);
                }
                keep_depth.push(false);
            }
        } else if ch == '>' && !(i > 0 && chars[i - 1] == '-') && !keep_depth.is_empty() {
            if keep_depth.pop().unwrap_or(false) && keep_depth.iter().all(|&k| k) {
                out.push(ch);
            }
        } else if keep_depth.iter().all(|&k| k) {
            out.push(ch);
        }
        i += 1;
    }
    out
}

/// Extract the `(owner_segment, method_name)` from a normalized path.
fn split_method(norm: &str) -> (&str, &str) {
    let method = norm.rsplit("::").next().unwrap_or(norm);
    let prefix = norm
        .strip_suffix(method)
        .unwrap_or("")
        .trim_end_matches("::");
    (prefix, method)
}

fn is_atomic_path(raw: &str, norm: &str) -> bool {
    if is_atomic_ptr_ty(raw) || norm.contains("AtomicPtr") {
        return false;
    }
    norm.contains("::atomic::Atomic")
        || norm.contains("::atomic::<impl Atomic")
        || norm.starts_with("atomic::Atomic")
        || norm.starts_with("<core::sync::atomic::Atomic")
        || norm.starts_with("<std::sync::atomic::Atomic")
}

fn is_std_owner(prefix: &str) -> bool {
    prefix.starts_with("core::")
        || prefix.starts_with("std::")
        || prefix.starts_with("alloc::")
        || prefix.starts_with("<core::")
        || prefix.starts_with("<std::")
        || prefix.starts_with("<alloc::")
        || prefix.contains("<impl ")
}

/// Classify a `tcx.def_path_str(callee)` into a typed [`PrimitiveOp`].
pub fn classify_path(raw_path: &str) -> Option<PrimitiveOp> {
    let raw = raw_path.trim();
    let norm = normalize_def_path(raw);
    let (prefix, method) = split_method(&norm);

    // 1. Atomics (`core::sync::atomic` / `std::sync::atomic`, including Rust 1.102 `Atomic::<T>`).
    if is_atomic_path(raw, &norm) {
        let am = match method {
            "new" => AtomicMethod::New,
            "load" => AtomicMethod::Load,
            "store" => AtomicMethod::Store,
            "swap" => AtomicMethod::Swap,
            "fetch_add" => AtomicMethod::FetchAdd,
            "fetch_sub" => AtomicMethod::FetchSub,
            "fetch_and" => AtomicMethod::FetchAnd,
            "fetch_or" => AtomicMethod::FetchOr,
            "fetch_xor" => AtomicMethod::FetchXor,
            "fetch_max" => AtomicMethod::FetchMax,
            "fetch_min" => AtomicMethod::FetchMin,
            "compare_exchange" => AtomicMethod::CompareExchange,
            "compare_exchange_weak" => AtomicMethod::CompareExchangeWeak,
            _ => AtomicMethod::Other,
        };
        return Some(PrimitiveOp::Atomic { method: am });
    }

    // 2. Local closure calls (`Fn::call`, `FnMut::call_mut`, `FnOnce::call_once`).
    if let Some(kind) = match method {
        "call" => Some(ClosureCallKind::Call),
        "call_mut" => Some(ClosureCallKind::CallMut),
        "call_once" => Some(ClosureCallKind::CallOnce),
        _ => None,
    } && (prefix.contains("::Fn")
        || prefix.contains("ops::function::Fn")
        || prefix.ends_with("::Fn>")
        || prefix.ends_with("::FnMut>")
        || prefix.ends_with("::FnOnce>")
        || prefix.ends_with("Fn")
        || prefix.ends_with("FnMut")
        || prefix.ends_with("FnOnce"))
    {
        return Some(PrimitiveOp::ClosureCall(kind));
    }

    // 3. Checked / saturating arithmetic helpers.
    if matches!(
        method,
        "checked_add"
            | "checked_sub"
            | "checked_mul"
            | "saturating_add"
            | "saturating_sub"
            | "saturating_mul"
    ) && is_std_owner(prefix)
    {
        return Some(PrimitiveOp::CheckedArith);
    }

    // 4. Threads, scoped threads, and benign yield/sleep hints (NOT park/unpark!).
    if norm == "std::thread::spawn" || norm == "std::thread::functions::spawn" {
        return Some(PrimitiveOp::Thread {
            method: ThreadMethod::Spawn,
        });
    }
    if norm == "std::thread::scope" || norm == "std::thread::scoped::scope" {
        return Some(PrimitiveOp::Thread {
            method: ThreadMethod::Scope,
        });
    }
    if matches!(
        norm.as_str(),
        "std::thread::yield_now"
            | "std::thread::functions::yield_now"
            | "core::hint::spin_loop"
            | "std::hint::spin_loop"
            | "std::thread::sleep"
            | "std::thread::functions::sleep"
    ) {
        return Some(PrimitiveOp::Thread {
            method: ThreadMethod::YieldHint,
        });
    }
    if method == "spawn"
        && (prefix.ends_with("::Scope") || prefix.contains("::thread::scoped::Scope"))
    {
        return Some(PrimitiveOp::Thread {
            method: ThreadMethod::ScopeSpawn,
        });
    }
    if method == "join"
        && (prefix.contains("JoinHandle") || prefix.contains("ScopedJoinHandle"))
    {
        return Some(PrimitiveOp::Thread {
            method: ThreadMethod::Join,
        });
    }

    // 5. Smart pointers & transparent wrappers.
    if method == "new"
        && (prefix.ends_with("::Arc") || prefix.contains("::sync::Arc") || prefix.starts_with("<Arc "))
    {
        return Some(PrimitiveOp::ArcNew);
    }
    if method == "clone"
        && (prefix.ends_with("::Arc")
            || prefix.contains("::sync::Arc")
            || prefix.starts_with("<Arc ")
            || prefix.starts_with("<std::sync::Arc")
            || prefix.starts_with("<alloc::sync::Arc"))
    {
        return Some(PrimitiveOp::ArcClone);
    }
    if method == "new"
        && (prefix.ends_with("::Box") || prefix.contains("::boxed::Box") || prefix.starts_with("<Box "))
    {
        return Some(PrimitiveOp::BoxNew);
    }
    if method == "drop"
        && (norm == "std::mem::drop" || norm == "core::mem::drop" || prefix.ends_with("::mem"))
    {
        return Some(PrimitiveOp::Drop);
    }
    if method == "deref" || method == "deref_mut" {
        return Some(PrimitiveOp::Deref);
    }
    if method == "branch" && prefix.contains("Try") {
        return Some(PrimitiveOp::TryBranch);
    }
    if method == "from_residual" && prefix.contains("FromResidual") {
        return Some(PrimitiveOp::TryFromResidual);
    }

    // 6. PoisonError::into_inner is kept distinct from generic TransparentWrapper
    // so `match m.lock() { Ok(g) => g, Err(p) => p.into_inner() }` completes lock acquisition.
    if method == "into_inner" && prefix.contains("PoisonError") {
        return Some(PrimitiveOp::PoisonIntoInner);
    }

    // 7. Pure discriminant observers (`Option::is_none/is_some`, `Result::is_ok/is_err`).
    if (matches!(method, "is_none" | "is_some")
        && (prefix.contains("option::Option") || prefix.contains("::Option"))
        && is_std_owner(prefix))
        || (matches!(method, "is_ok" | "is_err")
            && (prefix.contains("result::Result") || prefix.contains("::Result"))
            && is_std_owner(prefix))
    {
        return Some(PrimitiveOp::PureDiscriminant);
    }

    // 8. Barriers (`std::sync::Barrier` / `std::sync::barrier::Barrier`).
    if (norm.contains("::Barrier::") || prefix.ends_with("::Barrier"))
        && (norm.starts_with("std::sync::")
            || norm.starts_with("alloc::")
            || norm.starts_with("core::")
            || norm.contains("::sync::barrier::"))
    {
        let bm = match method {
            "new" => Some(BarrierMethod::New),
            "wait" => Some(BarrierMethod::Wait),
            _ => None,
        };
        if let Some(method) = bm {
            return Some(PrimitiveOp::Barrier { method });
        }
    }

    // 9. Condvars (`std::sync::Condvar` / `std::sync::poison::condvar::Condvar`).
    if norm.contains("::Condvar::") || prefix.ends_with("::Condvar") {
        let cm = match method {
            "new" => Some(CondvarMethod::New),
            "wait" => Some(CondvarMethod::Wait),
            "notify_one" => Some(CondvarMethod::NotifyOne),
            "notify_all" => Some(CondvarMethod::NotifyAll),
            _ => None,
        };
        if let Some(method) = cm {
            return Some(PrimitiveOp::Condvar { method });
        }
    }

    // 10. `tokio::sync::Semaphore`.
    if norm.contains("tokio::sync::")
        && (norm.contains("::Semaphore::") || prefix.ends_with("::Semaphore"))
    {
        let sm = match method {
            "new" => Some(SemaphoreMethod::New),
            "acquire" | "acquire_owned" => Some(SemaphoreMethod::Acquire),
            "try_acquire" | "try_acquire_owned" => Some(SemaphoreMethod::TryAcquire),
            "add_permits" => Some(SemaphoreMethod::AddPermits),
            _ => None,
        };
        if let Some(method) = sm {
            return Some(PrimitiveOp::Semaphore { method });
        }
    }

    // 11. Locks: table-driven across `tokio::sync`, `parking_lot`/`lock_api`, and `std::sync`.
    const LOCK_METHODS: &[(&str, LockMethod)] = &[
        ("new", LockMethod::New),
        ("lock", LockMethod::Lock),
        ("read", LockMethod::Read),
        ("write", LockMethod::Write),
        ("try_lock", LockMethod::TryLock),
        ("try_read", LockMethod::TryRead),
        ("try_write", LockMethod::TryWrite),
    ];
    let lock_kind = if norm.contains("::Mutex::") || prefix.ends_with("::Mutex") {
        Some(LockKind::Mutex)
    } else if norm.contains("::RwLock::") || prefix.ends_with("::RwLock") {
        Some(LockKind::RwLock)
    } else {
        None
    };
    if let Some(kind) = lock_kind {
        let lib = if norm.starts_with("tokio::sync::") || norm.contains("::tokio::sync::") {
            Some(LockLib::Tokio)
        } else if norm.starts_with("parking_lot::")
            || norm.contains("::parking_lot::")
            || norm.starts_with("lock_api::")
            || norm.contains("::lock_api::")
        {
            Some(LockLib::ParkingLot)
        } else if norm.starts_with("std::sync::")
            || norm.contains("::sync::poison::")
            || norm.contains("::sync::mutex::")
            || norm.contains("::sync::rwlock::")
            || norm.contains("::std::sync::")
        {
            Some(LockLib::Std)
        } else {
            None
        };
        if let Some(lib) = lib
            && let Some(&(_, lm)) = LOCK_METHODS.iter().find(|(m, _)| *m == method)
        {
            let valid = match kind {
                LockKind::Mutex => {
                    matches!(lm, LockMethod::New | LockMethod::Lock | LockMethod::TryLock)
                }
                LockKind::RwLock => matches!(
                    lm,
                    LockMethod::New
                        | LockMethod::Read
                        | LockMethod::Write
                        | LockMethod::TryRead
                        | LockMethod::TryWrite
                ),
            };
            if valid {
                return Some(PrimitiveOp::Lock {
                    lib,
                    kind,
                    method: lm,
                });
            }
        }
    }

    // 12. Channels: `std::sync::mpsc`, `crossbeam_channel`, `tokio::sync::mpsc`, `tokio::sync::oneshot`.
    if norm.contains("crossbeam_channel::") {
        let cm = match method {
            "bounded" => Some(ChannelMethod::BoundedNew),
            "unbounded" => Some(ChannelMethod::UnboundedNew),
            "send" => Some(ChannelMethod::Send),
            "recv" => Some(ChannelMethod::Recv),
            "try_send" => Some(ChannelMethod::TrySend),
            "try_recv" => Some(ChannelMethod::TryRecv),
            _ => None,
        };
        if let Some(method) = cm {
            return Some(PrimitiveOp::Channel {
                lib: ChannelLib::Crossbeam,
                method,
            });
        }
    }
    if norm.contains("tokio::sync::mpsc::") {
        let cm = match method {
            "channel" => Some(ChannelMethod::BoundedNew),
            "unbounded_channel" => Some(ChannelMethod::UnboundedNew),
            "send" => Some(ChannelMethod::Send),
            "recv" => Some(ChannelMethod::Recv),
            "try_send" => Some(ChannelMethod::TrySend),
            "try_recv" => Some(ChannelMethod::TryRecv),
            _ => None,
        };
        if let Some(method) = cm {
            return Some(PrimitiveOp::Channel {
                lib: ChannelLib::TokioMpsc,
                method,
            });
        }
    }
    if norm.contains("tokio::sync::oneshot::") {
        let cm = match method {
            "channel" => Some(ChannelMethod::OneshotNew),
            "send" => Some(ChannelMethod::Send),
            "try_recv" => Some(ChannelMethod::TryRecv),
            _ => None,
        };
        if let Some(method) = cm {
            return Some(PrimitiveOp::Channel {
                lib: ChannelLib::TokioOneshot,
                method,
            });
        }
    }
    if norm.contains("::mpsc::") && !norm.contains("tokio::") {
        let cm = match method {
            "sync_channel" => Some(ChannelMethod::BoundedNew),
            "channel" => Some(ChannelMethod::UnboundedNew),
            "send" => Some(ChannelMethod::Send),
            "recv" => Some(ChannelMethod::Recv),
            "try_send" => Some(ChannelMethod::TrySend),
            "try_recv" => Some(ChannelMethod::TryRecv),
            _ => None,
        };
        if let Some(method) = cm {
            return Some(PrimitiveOp::Channel {
                lib: ChannelLib::StdMpsc,
                method,
            });
        }
    }

    // 13. Containers & iterators (`Vec`, `IntoIterator`, `Iterator`, `array::from_fn`, `Index`, `HashMap`, `BTreeMap`).
    if let Some(cop) = classify_container_op(&norm, prefix, method) {
        return Some(PrimitiveOp::Container(cop));
    }

    // 14. Transparent alias-preserving wrappers (`Result::unwrap`, `expect`, `clone`, `as_ref`, `ok`, `Option::ok_or`).
    if (matches!(method, "unwrap" | "expect" | "clone" | "as_ref" | "ok")
        && (is_std_owner(prefix) || prefix.contains("Result") || prefix.contains("Option")))
        || (method == "ok_or" && prefix.contains("Option"))
    {
        return Some(PrimitiveOp::TransparentWrapper);
    }

    None
}

fn classify_container_op(norm: &str, prefix: &str, method: &str) -> Option<ContainerOp> {
    if (norm == "core::array::from_fn" || norm == "std::array::from_fn")
        && method == "from_fn"
    {
        return Some(ContainerOp::ArrayFromFn);
    }
    let is_vec = (prefix.contains("::vec::Vec") || prefix.starts_with("<std::vec::Vec") || prefix.starts_with("<alloc::vec::Vec"))
        && !prefix.contains("VecDeque");
    let is_slice = prefix.contains("::slice::")
        || prefix.contains("<impl [")
        || prefix.starts_with("<[")
        || prefix.ends_with("::slice");
    let is_map = (prefix.contains("HashMap") || prefix.contains("BTreeMap")) && is_std_owner(prefix);
    let is_iter_trait = (prefix.contains("::iter::traits::iterator::Iterator")
        || prefix.contains("Iterator")
        || prefix.contains("::IntoIter"))
        && is_std_owner(prefix);

    if is_vec {
        match method {
            "new" | "with_capacity" => return Some(ContainerOp::VecNew),
            "push" => return Some(ContainerOp::VecPush),
            "pop" => return Some(ContainerOp::VecPop),
            "len" | "is_empty" => return Some(ContainerOp::VecLen),
            "as_slice" | "as_mut_slice" => return Some(ContainerOp::VecAsSlice),
            "iter" | "iter_mut" | "into_iter" => return Some(ContainerOp::IntoIter),
            "get" | "get_mut" => return Some(ContainerOp::Index),
            _ => {}
        }
    }
    if is_slice {
        match method {
            "into_vec" => return Some(ContainerOp::VecAsSlice),
            "len" | "is_empty" => return Some(ContainerOp::VecLen),
            "iter" | "iter_mut" | "into_iter" => return Some(ContainerOp::IntoIter),
            "get" | "get_mut" => return Some(ContainerOp::Index),
            _ => {}
        }
    }
    if is_map {
        match method {
            "new" | "with_capacity" | "default" => return Some(ContainerOp::MapNew),
            "insert" => return Some(ContainerOp::MapInsert),
            "get" | "get_mut" | "contains_key" | "len" | "is_empty" => {
                return Some(ContainerOp::MapGet);
            }
            _ => {}
        }
    }
    if method == "into_iter" && (prefix.contains("IntoIterator") || is_std_owner(prefix)) {
        return Some(ContainerOp::IntoIter);
    }
    if is_iter_trait {
        match method {
            "next" => return Some(ContainerOp::IterNext),
            "map" => return Some(ContainerOp::IterMap),
            "collect" => return Some(ContainerOp::IterCollect),
            _ => {}
        }
    }
    if matches!(method, "index" | "index_mut")
        && (prefix.contains("ops::Index")
            || prefix.contains("ops::index::Index")
            || prefix.contains("::Index>")
            || prefix.contains("::IndexMut>"))
    {
        return Some(ContainerOp::Index);
    }
    None
}

/// True for benign formatting/logging/panic/hint calls that cannot synchronize.
pub fn is_benign_fmt_or_hint_path(raw_path: &str) -> bool {
    let norm = normalize_def_path(raw_path.trim());
    norm.starts_with("core::fmt::")
        || norm.starts_with("alloc::fmt::")
        || norm.starts_with("std::fmt::")
        || norm.starts_with("std::io::_print")
        || norm.starts_with("std::io::_eprint")
        || norm.starts_with("core::panicking::")
        || norm.starts_with("std::panicking::")
        || norm.starts_with("std::rt::begin_panic")
        || matches!(
            classify_path(raw_path),
            Some(
                PrimitiveOp::Thread {
                    method: ThreadMethod::YieldHint
                } | PrimitiveOp::PureDiscriminant
            )
        )
}

/// True for Rust types that carry or wrap a modeled synchronization resource.
pub fn is_sync_or_guard_ty(ty_str: &str) -> bool {
    const MARKERS: &[&str] = &[
        "Mutex<",
        "RwLock<",
        "Condvar",
        "Barrier",
        "Semaphore",
        "Sender<",
        "Receiver<",
        "SyncSender<",
        "Atomic",
        "MutexGuard<",
        "RwLockReadGuard<",
        "RwLockWriteGuard<",
        "OwnedMutexGuard<",
        "OwnedRwLock",
        "SemaphorePermit",
    ];
    MARKERS.iter().any(|m| ty_str.contains(m))
}

/// True ONLY for sync resource types (Mutex, RwLock, Condvar, Barrier,
/// Semaphore, Channel, Atomic) — explicitly excludes guard and permit types.
pub fn is_sync_resource_ty(ty_str: &str) -> bool {
    if classify_guard_type(ty_str).is_some()
        || ty_str.contains("MutexGuard<")
        || ty_str.contains("RwLockReadGuard<")
        || ty_str.contains("RwLockWriteGuard<")
        || ty_str.contains("OwnedMutexGuard<")
        || ty_str.contains("OwnedRwLock")
        || ty_str.contains("SemaphorePermit")
    {
        return false;
    }
    const MARKERS: &[&str] = &[
        "Mutex<",
        "RwLock<",
        "Condvar",
        "Barrier",
        "Semaphore",
        "Sender<",
        "Receiver<",
        "SyncSender<",
        "Atomic",
    ];
    MARKERS.iter().any(|m| ty_str.contains(m))
}

/// True for lock guard types (and `LockResult<Guard>` wrappers). Returns false
/// for `Arc<Mutex<T>>`, `Mutex<String>`, `Barrier`, `Sender`, etc.
pub fn is_guard_or_lock_result_ty(ty_str: &str) -> bool {
    if matches!(
        classify_guard_type(ty_str),
        Some(
            GuardKind::BlockingStd
                | GuardKind::BlockingParkingLot
                | GuardKind::AsyncTokio
        )
    ) {
        return true;
    }
    (ty_str.contains("Result<") || ty_str.contains("Option<") || ty_str.contains("ControlFlow<"))
        && (ty_str.contains("MutexGuard<")
            || ty_str.contains("RwLockReadGuard<")
            || ty_str.contains("RwLockWriteGuard<")
            || ty_str.contains("OwnedMutexGuard<")
            || ty_str.contains("OwnedRwLock"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn classifies_std_parking_lot_and_tokio_locks() {
        assert_eq!(
            classify_path("std::sync::Mutex::<u64>::lock"),
            Some(PrimitiveOp::Lock {
                lib: LockLib::Std,
                kind: LockKind::Mutex,
                method: LockMethod::Lock,
            })
        );
        assert_eq!(
            classify_path("std::sync::poison::mutex::Mutex::<Pair>::try_lock"),
            Some(PrimitiveOp::Lock {
                lib: LockLib::Std,
                kind: LockKind::Mutex,
                method: LockMethod::TryLock,
            })
        );
        assert_eq!(
            classify_path("std::sync::RwLock::<u64>::try_read"),
            Some(PrimitiveOp::Lock {
                lib: LockLib::Std,
                kind: LockKind::RwLock,
                method: LockMethod::TryRead,
            })
        );
        assert_eq!(
            classify_path("std::sync::poison::rwlock::RwLock::<u64>::try_write"),
            Some(PrimitiveOp::Lock {
                lib: LockLib::Std,
                kind: LockKind::RwLock,
                method: LockMethod::TryWrite,
            })
        );
        assert_eq!(
            classify_path("lock_api::mutex::Mutex::<parking_lot::RawMutex, u64>::lock"),
            Some(PrimitiveOp::Lock {
                lib: LockLib::ParkingLot,
                kind: LockKind::Mutex,
                method: LockMethod::Lock,
            })
        );
        assert_eq!(
            classify_path("parking_lot::RwLock::<u64>::try_write"),
            Some(PrimitiveOp::Lock {
                lib: LockLib::ParkingLot,
                kind: LockKind::RwLock,
                method: LockMethod::TryWrite,
            })
        );
        assert!(is_direct_lock_guard_lib(LockLib::ParkingLot));
        assert!(!is_direct_lock_guard_lib(LockLib::Std));
        assert!(!is_direct_lock_guard_lib(LockLib::Tokio));

        assert_eq!(
            classify_path("tokio::sync::mutex::Mutex::<u64>::lock"),
            Some(PrimitiveOp::Lock {
                lib: LockLib::Tokio,
                kind: LockKind::Mutex,
                method: LockMethod::Lock,
            })
        );
        assert_eq!(
            classify_path("tokio::sync::RwLock::<u64>::read"),
            Some(PrimitiveOp::Lock {
                lib: LockLib::Tokio,
                kind: LockKind::RwLock,
                method: LockMethod::Read,
            })
        );
    }

    #[test]
    fn classifies_generic_atomics_and_rejects_atomic_ptr() {
        assert_eq!(
            classify_path("std::sync::atomic::Atomic::<u64>::compare_exchange"),
            Some(PrimitiveOp::Atomic {
                method: AtomicMethod::CompareExchange
            })
        );
        assert_eq!(
            classify_path("<core::sync::atomic::Atomic<u64>>::compare_exchange"),
            Some(PrimitiveOp::Atomic {
                method: AtomicMethod::CompareExchange
            })
        );
        assert_eq!(
            classify_path("core::sync::atomic::Atomic::<bool>::store"),
            Some(PrimitiveOp::Atomic {
                method: AtomicMethod::Store
            })
        );
        assert_eq!(
            classify_path("core::sync::atomic::Atomic::<u64>::fetch_or"),
            Some(PrimitiveOp::Atomic {
                method: AtomicMethod::FetchOr
            })
        );
        assert_eq!(
            classify_path("core::sync::atomic::AtomicPtr::<u64>::load"),
            None
        );
        assert!(is_atomic_bool_ty("std::sync::atomic::Atomic<bool>"));
        assert!(is_atomic_bool_ty("core::sync::atomic::AtomicBool"));
        assert!(!is_atomic_bool_ty("std::sync::atomic::Atomic<u64>"));
        assert!(is_atomic_ptr_ty("std::sync::atomic::Atomic<*mut u64>"));
        assert!(is_atomic_ptr_ty("core::sync::atomic::AtomicPtr<u64>"));
    }

    #[test]
    fn classifies_closures_containers_poison_and_hints_with_arrow_safety() {
        assert_eq!(
            normalize_def_path("core::ops::FnOnce::call_once::<fn(u64) -> u64, (u64,)>"),
            "core::ops::FnOnce::call_once"
        );
        assert_eq!(
            classify_path(
                "<{closure@src/lib.rs:10:5} as core::ops::Fn<(&std::sync::Arc<std::sync::Mutex<u64>>, u64)>>::call"
            ),
            Some(PrimitiveOp::ClosureCall(ClosureCallKind::Call))
        );
        assert_eq!(
            classify_path("std::ops::Fn::call"),
            Some(PrimitiveOp::ClosureCall(ClosureCallKind::Call))
        );
        assert_eq!(
            classify_path("core::ops::function::FnMut::call_mut"),
            Some(PrimitiveOp::ClosureCall(ClosureCallKind::CallMut))
        );
        assert_eq!(
            classify_path("core::ops::function::FnOnce::call_once"),
            Some(PrimitiveOp::ClosureCall(ClosureCallKind::CallOnce))
        );
        assert_eq!(
            classify_path("std::sync::PoisonError::<std::sync::MutexGuard<'_, u64>>::into_inner"),
            Some(PrimitiveOp::PoisonIntoInner)
        );
        assert_eq!(
            classify_path("std::vec::Vec::<std::thread::JoinHandle<()>>::push"),
            Some(PrimitiveOp::Container(ContainerOp::VecPush))
        );
        assert_eq!(
            classify_path(
                "<std::vec::Vec<std::thread::JoinHandle<()>> as std::iter::IntoIterator>::into_iter"
            ),
            Some(PrimitiveOp::Container(ContainerOp::IntoIter))
        );
        assert_eq!(
            classify_path(
                "<std::vec::IntoIter<std::thread::JoinHandle<()>> as std::iter::Iterator>::next"
            ),
            Some(PrimitiveOp::Container(ContainerOp::IterNext))
        );
        assert_eq!(
            classify_path(
                "<std::vec::Vec<std::sync::Mutex<u64>> as std::ops::Index<usize>>::index"
            ),
            Some(PrimitiveOp::Container(ContainerOp::Index))
        );
        assert_eq!(
            classify_path("std::collections::HashMap::<u64, std::sync::Arc<std::sync::Mutex<u64>>>::get"),
            Some(PrimitiveOp::Container(ContainerOp::MapGet))
        );
        assert_eq!(
            classify_path("core::array::from_fn"),
            Some(PrimitiveOp::Container(ContainerOp::ArrayFromFn))
        );
        assert_eq!(
            classify_path("<alloc::sync::Arc<std::sync::Barrier> as core::clone::Clone>::clone"),
            Some(PrimitiveOp::ArcClone)
        );
        assert_eq!(
            classify_path("core::option::Option::<u64>::is_none"),
            Some(PrimitiveOp::PureDiscriminant)
        );
        assert_eq!(
            classify_path("std::thread::yield_now"),
            Some(PrimitiveOp::Thread {
                method: ThreadMethod::YieldHint
            })
        );
        // `thread::park` and `Thread::unpark` MUST stay unmodeled (fail-closed).
        assert_eq!(classify_path("std::thread::park"), None);
        assert_eq!(classify_path("std::thread::Thread::unpark"), None);
    }

    #[test]
    fn classifies_guard_across_await() {
        assert!(is_blocking_guard_across_await("std::sync::MutexGuard<'_, u64>"));
        assert!(is_blocking_guard_across_await("std::sync::RwLockReadGuard<'_, u64>"));
        assert!(is_blocking_guard_across_await("std::sync::RwLockWriteGuard<'_, u64>"));
        assert!(is_blocking_guard_across_await(
            "lock_api::mutex::MutexGuard<'_, parking_lot::RawMutex, u64>"
        ));
        assert!(is_blocking_guard_across_await(
            "parking_lot::RwLockWriteGuard<'_, u64>"
        ));
        assert!(!is_blocking_guard_across_await("tokio::sync::MutexGuard<'_, u64>"));
        assert!(!is_blocking_guard_across_await("tokio::sync::OwnedMutexGuard<u64>"));
        assert!(!is_blocking_guard_across_await(
            "tokio::sync::RwLockReadGuard<'_, u64>"
        ));
        assert_eq!(
            classify_guard_type("tokio::sync::SemaphorePermit<'_>"),
            Some(GuardKind::SemaphorePermit)
        );
        assert!(!is_blocking_guard_across_await("tokio::sync::SemaphorePermit<'_>"));
        assert_eq!(
            classify_guard_type("std::sync::PoisonError<std::sync::MutexGuard<'_, u64>>"),
            None
        );
        assert_eq!(
            classify_guard_type("std::sync::TryLockError<std::sync::MutexGuard<'_, u64>>"),
            None
        );
        assert_eq!(
            classify_guard_type("std::result::Result<std::sync::MutexGuard<'_, u64>, ()>"),
            None
        );
    }

    #[test]
    fn classifies_threads_barriers_semaphores_channels_and_atomics() {
        assert_eq!(
            classify_path("std::thread::scope"),
            Some(PrimitiveOp::Thread {
                method: ThreadMethod::Scope
            })
        );
        assert_eq!(
            classify_path("std::thread::scoped::Scope::<'_, '_>::spawn"),
            Some(PrimitiveOp::Thread {
                method: ThreadMethod::ScopeSpawn
            })
        );
        assert_eq!(
            classify_path("std::thread::ScopedJoinHandle::<'_, ()>::join"),
            Some(PrimitiveOp::Thread {
                method: ThreadMethod::Join
            })
        );
        assert_eq!(
            classify_path("std::sync::barrier::Barrier::new"),
            Some(PrimitiveOp::Barrier {
                method: BarrierMethod::New
            })
        );
        assert_eq!(
            classify_path("std::sync::Barrier::wait"),
            Some(PrimitiveOp::Barrier {
                method: BarrierMethod::Wait
            })
        );
        assert_eq!(
            classify_path("tokio::sync::semaphore::Semaphore::new"),
            Some(PrimitiveOp::Semaphore {
                method: SemaphoreMethod::New
            })
        );
        assert_eq!(
            classify_path("tokio::sync::Semaphore::acquire"),
            Some(PrimitiveOp::Semaphore {
                method: SemaphoreMethod::Acquire
            })
        );
        assert_eq!(
            classify_path("tokio::sync::Semaphore::try_acquire"),
            Some(PrimitiveOp::Semaphore {
                method: SemaphoreMethod::TryAcquire
            })
        );
        assert_eq!(
            classify_path("crossbeam_channel::bounded"),
            Some(PrimitiveOp::Channel {
                lib: ChannelLib::Crossbeam,
                method: ChannelMethod::BoundedNew
            })
        );
        assert_eq!(
            classify_path("crossbeam_channel::Sender::<i32>::send"),
            Some(PrimitiveOp::Channel {
                lib: ChannelLib::Crossbeam,
                method: ChannelMethod::Send
            })
        );
        assert_eq!(
            classify_path("tokio::sync::mpsc::channel"),
            Some(PrimitiveOp::Channel {
                lib: ChannelLib::TokioMpsc,
                method: ChannelMethod::BoundedNew
            })
        );
        assert_eq!(
            classify_path("tokio::sync::oneshot::channel"),
            Some(PrimitiveOp::Channel {
                lib: ChannelLib::TokioOneshot,
                method: ChannelMethod::OneshotNew
            })
        );
        assert_eq!(
            classify_path("std::sync::mpsc::sync_channel"),
            Some(PrimitiveOp::Channel {
                lib: ChannelLib::StdMpsc,
                method: ChannelMethod::BoundedNew
            })
        );
        assert_eq!(
            classify_path("core::sync::atomic::AtomicU64::fetch_sub"),
            Some(PrimitiveOp::Atomic {
                method: AtomicMethod::FetchSub
            })
        );
        assert_eq!(
            classify_path("core::sync::atomic::AtomicU64::swap"),
            Some(PrimitiveOp::Atomic {
                method: AtomicMethod::Swap
            })
        );
        assert_eq!(
            classify_path("core::sync::atomic::AtomicU64::compare_exchange_weak"),
            Some(PrimitiveOp::Atomic {
                method: AtomicMethod::CompareExchangeWeak
            })
        );
    }
}
