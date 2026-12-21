//! Table-driven MIR concurrency primitive path and guard-type classifier.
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

/// Strip generic parameter lists `<...>` while preserving `<impl ...>` blocks
/// so rustc paths like `std::sync::Mutex::<u64>::lock` and
/// `core::sync::atomic::<impl AtomicU64>::fetch_sub` normalize cleanly.
fn normalize_def_path(path: &str) -> String {
    let mut out = String::with_capacity(path.len());
    let chars: Vec<char> = path.chars().collect();
    let mut i = 0;
    let mut depth = 0usize;
    let mut keep_depth: Vec<bool> = Vec::new();
    while i < chars.len() {
        let ch = chars[i];
        if ch == '<' {
            let rest: String = chars[i..].iter().take(6).collect();
            if rest.starts_with("<impl ") {
                keep_depth.push(true);
                depth += 1;
                out.push(ch);
            } else {
                // Remove preceding `::` when stripping turbofish `::<T>`.
                if out.ends_with("::") {
                    out.truncate(out.len() - 2);
                }
                keep_depth.push(false);
                depth += 1;
            }
        } else if ch == '>' && depth > 0 {
            depth -= 1;
            if keep_depth.pop().unwrap_or(false) {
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
    let prefix = norm.strip_suffix(method).unwrap_or("").trim_end_matches("::");
    (prefix, method)
}

fn is_atomic_path(norm: &str) -> bool {
    norm.contains("::atomic::Atomic")
        || norm.contains("::atomic::<impl Atomic")
        || norm.starts_with("atomic::Atomic")
}

/// Classify a `tcx.def_path_str(callee)` into a typed [`PrimitiveOp`].
pub fn classify_path(raw_path: &str) -> Option<PrimitiveOp> {
    let norm = normalize_def_path(raw_path.trim());
    let (prefix, method) = split_method(&norm);

    // 1. Atomics (`core::sync::atomic` / `std::sync::atomic`)
    if is_atomic_path(&norm) {
        let am = match method {
            "new" => AtomicMethod::New,
            "load" => AtomicMethod::Load,
            "store" => AtomicMethod::Store,
            "swap" => AtomicMethod::Swap,
            "fetch_add" => AtomicMethod::FetchAdd,
            "fetch_sub" => AtomicMethod::FetchSub,
            "compare_exchange" => AtomicMethod::CompareExchange,
            "compare_exchange_weak" => AtomicMethod::CompareExchangeWeak,
            _ => AtomicMethod::Other,
        };
        return Some(PrimitiveOp::Atomic { method: am });
    }

    // 2. Checked / saturating arithmetic helpers
    if matches!(
        method,
        "checked_add" | "checked_sub" | "checked_mul" | "saturating_add" | "saturating_sub" | "saturating_mul"
    ) && (prefix.starts_with("core::") || prefix.starts_with("std::") || prefix.contains("<impl "))
    {
        return Some(PrimitiveOp::CheckedArith);
    }

    // 3. Threads & scoped threads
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

    // 4. Smart pointers & transparent wrappers
    if method == "new" && (prefix.ends_with("::Arc") || prefix.contains("::sync::Arc")) {
        return Some(PrimitiveOp::ArcNew);
    }
    if method == "clone" && (prefix.ends_with("::Arc") || prefix.contains("::sync::Arc")) {
        return Some(PrimitiveOp::ArcClone);
    }
    if method == "new" && (prefix.ends_with("::Box") || prefix.contains("::boxed::Box")) {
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

    // 5. Barriers (`std::sync::Barrier` / `std::sync::barrier::Barrier`)
    if (norm.contains("::Barrier::") || prefix.ends_with("::Barrier"))
        && (norm.starts_with("std::sync::") || norm.starts_with("alloc::") || norm.starts_with("core::") || norm.contains("::sync::barrier::"))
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

    // 6. Condvars (`std::sync::Condvar` / `std::sync::poison::condvar::Condvar`)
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

    // 7. `tokio::sync::Semaphore`
    if norm.contains("tokio::sync::") && (norm.contains("::Semaphore::") || prefix.ends_with("::Semaphore")) {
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

    // 8. Locks: table-driven across `tokio::sync`, `parking_lot`/`lock_api`, and `std::sync`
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
        } else if norm.starts_with("std::sync::") || norm.contains("::sync::poison::") || norm.contains("::sync::mutex::") || norm.contains("::sync::rwlock::") || norm.contains("::std::sync::") {
            Some(LockLib::Std)
        } else {
            None
        };
        if let Some(lib) = lib
            && let Some(&(_, lm)) = LOCK_METHODS.iter().find(|(m, _)| *m == method)
        {
            let valid = match kind {
                LockKind::Mutex => matches!(lm, LockMethod::New | LockMethod::Lock | LockMethod::TryLock),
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

    // 9. Channels: `std::sync::mpsc`, `crossbeam_channel`, `tokio::sync::mpsc`, `tokio::sync::oneshot`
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

    // 10. Transparent alias-preserving wrappers (`Result::unwrap`, `expect`, `clone`, `as_ref`, `ok`,
    // `Option::ok_or`, and `PoisonError::into_inner`).
    if (matches!(method, "unwrap" | "expect" | "clone" | "as_ref" | "ok")
        && (prefix.starts_with("std::")
            || prefix.starts_with("core::")
            || prefix.starts_with("alloc::")
            || prefix.contains("Result")
            || prefix.contains("Option")))
        || (method == "ok_or" && prefix.contains("Option"))
        || (method == "into_inner" && prefix.contains("PoisonError"))
    {
        return Some(PrimitiveOp::TransparentWrapper);
    }

    None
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
