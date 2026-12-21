//! Dual entry discovery for `mir-extractor v3`.
//!
//! Supports:
//! 1. Standard binary entry (`fn main()`) — 100% compatible with v1/v2.
//! 2. Explicit `--entry <fn_or_method_path>`.
//! 3. Multi-module library / Service entry (`--lib-service [StructName]` or
//!    automatic fallback when analyzing a `--crate-type lib` crate with no `fn main()`).
//!    Synthesizes a deterministic `main` + 2 concurrent client workers invoking
//!    `&self` service methods (partitioning waiter vs notifier methods when
//!    paired `Condvar::wait`/`Channel::recv` and `notify`/`send` exist).

use crate::containers::{self, LockClassMeta};
use crate::effects;
use crate::lower::{role, sanitize_name};
use crate::points_to::{def_key, AllocMeta, DefKey, ResRef, SyncKind};
use crate::primitives::{self, CondvarMethod, ChannelMethod, PrimitiveOp, ThreadMethod};
use rustc_hir::def::DefKind;
use rustc_hir::def_id::DefId;
use rustc_middle::mir::TerminatorKind;
use rustc_middle::ty::{self, Ty, TyCtxt, Visibility};
use std::collections::{BTreeMap as Map, BTreeSet as Set};

#[derive(Debug, Clone, Default)]
pub struct EntryConfig {
    pub entry: Option<String>,
    pub lib_service: Option<String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MethodSyncRole {
    Independent,
    Waiter,
    Notifier,
    Pure,
}

#[derive(Debug, Clone)]
pub struct ServiceMethod {
    pub def_id: DefId,
    pub inst_name: String,
    pub sync_role: MethodSyncRole,
}

#[derive(Debug, Clone)]
pub struct ServicePlan {
    #[allow(dead_code)]
    pub struct_def: DefId,
    pub self_ref: ResRef,
    pub methods: Vec<ServiceMethod>,
}

#[derive(Debug, Clone)]
pub struct SynthClientFn {
    pub name: String,
    pub callees: Vec<String>,
}

#[derive(Debug, Clone)]
pub enum EntryMode {
    MainBinary(DefId),
    ExplicitEntry { target: DefId, name: String },
    LibService {
        services: Vec<ServicePlan>,
        standalone_runners: Vec<String>,
        synth_clients: Vec<SynthClientFn>,
    },
    PureLibraryFallback,
}

#[derive(Debug, Clone)]
pub struct EntryPlan {
    pub mode: EntryMode,
}

fn is_pub<'tcx>(tcx: TyCtxt<'tcx>, def_id: DefId) -> bool {
    matches!(tcx.visibility(def_id), Visibility::Public)
}

fn classify_method_sync_role<'tcx>(
    tcx: TyCtxt<'tcx>,
    def_id: DefId,
    memo: &mut Map<DefKey, MethodSyncRole>,
    visiting: &mut Set<DefKey>,
) -> MethodSyncRole {
    let dk = def_key(def_id);
    if let Some(&r) = memo.get(&dk) {
        return r;
    }
    if !def_id.is_local() || !tcx.is_mir_available(def_id) || !visiting.insert(dk) {
        return MethodSyncRole::Pure;
    }
    let body = tcx.optimized_mir(def_id);
    let mut saw_sync = false;
    let mut saw_waiter = false;
    let mut saw_notifier = false;
    for bb in body.basic_blocks.iter().filter(|b| !b.is_cleanup) {
        if let TerminatorKind::Call { func, .. } = &bb.terminator().kind
            && let Some((callee, _)) = func.const_fn_def()
        {
            let path = tcx.def_path_str(callee);
            match primitives::classify_path(&path) {
                Some(PrimitiveOp::Condvar {
                    method: CondvarMethod::Wait,
                })
                | Some(PrimitiveOp::Channel {
                    method: ChannelMethod::Recv,
                    ..
                }) => {
                    saw_sync = true;
                    saw_waiter = true;
                }
                Some(PrimitiveOp::Condvar {
                    method: CondvarMethod::NotifyOne | CondvarMethod::NotifyAll,
                })
                | Some(PrimitiveOp::Channel {
                    method: ChannelMethod::Send,
                    ..
                }) => {
                    saw_sync = true;
                    saw_notifier = true;
                }
                Some(
                    PrimitiveOp::Lock { .. }
                    | PrimitiveOp::Atomic { .. }
                    | PrimitiveOp::Semaphore { .. }
                    | PrimitiveOp::Barrier { .. }
                    | PrimitiveOp::Thread {
                        method: ThreadMethod::Spawn | ThreadMethod::Scope | ThreadMethod::ScopeSpawn,
                    },
                ) => {
                    saw_sync = true;
                }
                None if callee.is_local() => {
                    match classify_method_sync_role(tcx, callee, memo, visiting) {
                        MethodSyncRole::Pure => {}
                        MethodSyncRole::Independent => saw_sync = true,
                        MethodSyncRole::Waiter => {
                            saw_sync = true;
                            saw_waiter = true;
                        }
                        MethodSyncRole::Notifier => {
                            saw_sync = true;
                            saw_notifier = true;
                        }
                    }
                }
                _ => {}
            }
        }
    }
    visiting.remove(&dk);
    let res = if saw_waiter && !saw_notifier {
        MethodSyncRole::Waiter
    } else if saw_notifier && !saw_waiter {
        MethodSyncRole::Notifier
    } else if saw_sync {
        MethodSyncRole::Independent
    } else {
        MethodSyncRole::Pure
    };
    memo.insert(dk, res);
    res
}

/// Recursively synthesize `ResRef::Fields` / `AllocMeta` / `LockClassMeta` for a
/// service struct whose constructor wasn't called or didn't return a single binding.
fn synthesize_struct_ref<'tcx>(
    tcx: TyCtxt<'tcx>,
    ty: Ty<'tcx>,
    prefix: &str,
    allocs_by_id: &mut Map<String, AllocMeta>,
    lock_classes: &mut Map<String, LockClassMeta>,
    used_ids: &mut Set<String>,
    depth: usize,
) -> Option<ResRef> {
    if depth >= 4 {
        return None;
    }
    let peeled = ty.peel_refs();
    let ty_str = peeled.to_string();
    if containers::is_lock_container_ty(&ty_str) {
        let lock_kind = containers::container_lock_kind(&ty_str)?;
        let stem = sanitize_name(prefix);
        let class_id = unique_name(&stem, used_ids);
        lock_classes.insert(
            class_id.clone(),
            LockClassMeta {
                class_id: class_id.clone(),
                lock_kind,
                all_const_indexed: true,
                const_indices: Set::new(),
                dynamic_indexed: false,
                shard_count: None,
            },
        );
        return Some(ResRef::LockClass(class_id));
    }
    if let ty::Adt(adt, args) = peeled.kind() {
        let path = tcx.def_path_str(adt.did());
        if path.contains("::sync::Arc") || path.contains("::boxed::Box") {
            let inner = args.types().next()?;
            return synthesize_struct_ref(
                tcx,
                inner,
                prefix,
                allocs_by_id,
                lock_classes,
                used_ids,
                depth + 1,
            );
        }
        let kind = if ty_str.contains("Mutex<") {
            Some(SyncKind::Mutex)
        } else if ty_str.contains("RwLock<") {
            Some(SyncKind::RwLock)
        } else if ty_str.contains("Condvar") {
            Some(SyncKind::Condvar)
        } else if ty_str.contains("Barrier") {
            Some(SyncKind::Barrier)
        } else if ty_str.contains("Semaphore") {
            Some(SyncKind::Semaphore)
        } else if ty_str.contains("Atomic") && !primitives::is_atomic_ptr_ty(&ty_str) {
            Some(SyncKind::Atomic)
        } else if ty_str.contains("Sender<") || ty_str.contains("Receiver<") {
            Some(SyncKind::Channel)
        } else {
            None
        };
        if let Some(sk) = kind {
            let id = unique_name(&sanitize_name(prefix), used_ids);
            allocs_by_id.insert(
                id.clone(),
                AllocMeta {
                    id: id.clone(),
                    kind: sk,
                    def_id: adt.did(),
                    bb: None,
                    capacity: None,
                    count: None,
                    atomic_bool: (sk == SyncKind::Atomic)
                        .then(|| primitives::is_atomic_bool_ty(&ty_str)),
                    atomic_init: None,
                    is_unbounded_channel: false,
                    is_std_mpsc: false,
                    is_lock_class: false,
                    lock_class_kind: None,
                    shard_count: None,
                },
            );
            return Some(ResRef::Single(id));
        }
        if adt.is_struct() {
            let mut fmap = Map::new();
            for (idx, field) in adt.non_enum_variant().fields.iter().enumerate() {
                let fty = field.ty(tcx, *args).skip_normalization();
                let fname = sanitize_name(field.name.as_str());
                let fprefix = format!("{prefix}_{fname}");
                if let Some(rr) = synthesize_struct_ref(
                    tcx,
                    fty,
                    &fprefix,
                    allocs_by_id,
                    lock_classes,
                    used_ids,
                    depth + 1,
                ) {
                    fmap.insert(idx, rr);
                }
            }
            if !fmap.is_empty() {
                return Some(ResRef::Fields(fmap));
            }
        }
    }
    if let ty::Tuple(elems) = peeled.kind() {
        let mut fmap = Map::new();
        for (idx, ety) in elems.iter().enumerate() {
            let eprefix = format!("{prefix}_{idx}");
            if let Some(rr) = synthesize_struct_ref(
                tcx,
                ety,
                &eprefix,
                allocs_by_id,
                lock_classes,
                used_ids,
                depth + 1,
            ) {
                fmap.insert(idx, rr);
            }
        }
        if !fmap.is_empty() {
            return Some(ResRef::Fields(fmap));
        }
    }
    None
}

fn unique_name(stem: &str, used: &mut Set<String>) -> String {
    if used.insert(stem.to_string()) {
        return stem.to_string();
    }
    let mut n = 2usize;
    loop {
        let cand = format!("{stem}_{n}");
        if used.insert(cand.clone()) {
            return cand;
        }
        n += 1;
    }
}

fn peel_arc_result_option<'tcx>(tcx: TyCtxt<'tcx>, mut ty: Ty<'tcx>) -> Ty<'tcx> {
    for _ in 0..4 {
        ty = ty.peel_refs();
        if let ty::Adt(adt, args) = ty.kind() {
            let path = tcx.def_path_str(adt.did());
            if path.contains("::sync::Arc")
                || path.contains("::boxed::Box")
                || path.contains("::option::Option")
                || path.contains("::result::Result")
            {
                if let Some(inner) = args.types().next() {
                    ty = inner;
                    continue;
                }
            }
        }
        break;
    }
    ty
}

/// Discover the analysis entry plan for `tcx`.
pub fn discover_entry<'tcx>(
    tcx: TyCtxt<'tcx>,
    cfg: &EntryConfig,
    fn_defs: &[(String, DefId)],
    callee_returns: &Map<DefKey, ResRef>,
    allocs_by_id: &mut Map<String, AllocMeta>,
    lock_classes: &mut Map<String, LockClassMeta>,
    used_ids: &mut Set<String>,
) -> EntryPlan {
    // 1. Explicit `--entry <name>` takes priority when `--lib-service` is not set.
    if cfg.lib_service.is_none()
        && let Some(ref target_name) = cfg.entry
    {
        let matched = fn_defs
            .iter()
            .find(|(p, _)| p == target_name || role(p) == *target_name || p.ends_with(&format!("::{target_name}")));
        if let Some((p, d)) = matched {
            return EntryPlan {
                mode: EntryMode::ExplicitEntry {
                    target: *d,
                    name: role(p),
                },
            };
        }
    }

    // 2. Standard binary `fn main()` (default v1/v2 path when `--lib-service` is absent).
    if cfg.lib_service.is_none()
        && let Some((_, main_id)) = fn_defs.iter().find(|(p, _)| role(p) == "main")
    {
        return EntryPlan {
            mode: EntryMode::MainBinary(*main_id),
        };
    }

    // 3. Multi-module library / Service discovery.
    let filter_name = cfg
        .lib_service
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty() && *s != "auto");

    let mut role_memo = Map::new();
    let mut role_visiting = Set::new();

    // Find all local public structs carrying sync resources transitively.
    let mut service_structs = Vec::<(DefId, String, Ty<'tcx>)>::new();
    for item_id in tcx.hir_free_items() {
        let did = item_id.owner_id.to_def_id();
        if !matches!(tcx.def_kind(did), DefKind::Struct) || !is_pub(tcx, did) {
            continue;
        }
        let sname = tcx.item_name(did).to_string();
        if let Some(filter) = filter_name
            && sname != filter
            && !tcx.def_path_str(did).ends_with(filter)
        {
            continue;
        }
        let sty = tcx.type_of(did).instantiate_identity().skip_normalization();
        if effects::ty_contains_sync_entity(tcx, sty) {
            service_structs.push((did, sname, sty));
        }
    }
    service_structs.sort_by(|a, b| a.1.cmp(&b.1));

    let mut services = Vec::new();
    for (s_did, s_name, s_ty) in service_structs {
        let mut ctors = Vec::<(DefId, String)>::new();
        let mut methods = Vec::<ServiceMethod>::new();
        for (path, f_did) in fn_defs {
            if !matches!(tcx.def_kind(*f_did), DefKind::AssocFn) || !is_pub(tcx, *f_did) {
                continue;
            }
            let sig = tcx.fn_sig(*f_did).instantiate_identity().skip_binder();
            let inputs = sig.inputs();
            let output = sig.output();
            let assoc = tcx.associated_item(*f_did);
            let container_did = assoc.container_id(tcx);
            let impl_ty = match tcx.def_kind(container_did) {
                DefKind::Impl { .. } => {
                    tcx.type_of(container_did).instantiate_identity().skip_normalization()
                }
                _ => continue,
            };
            if impl_ty.ty_adt_def().map(|a| a.did()) != Some(s_did) {
                continue;
            }
            let short = assoc.name().to_string();
            let first_is_self = inputs.first().is_some_and(|t| {
                let peeled = peel_arc_result_option(tcx, *t);
                peeled.ty_adt_def().map(|a| a.did()) == Some(s_did)
            });
            if !first_is_self {
                let ret_adt = peel_arc_result_option(tcx, output).ty_adt_def();
                if ret_adt.map(|a| a.did()) == Some(s_did) {
                    ctors.push((*f_did, short));
                }
                continue;
            }
            let sync_role =
                classify_method_sync_role(tcx, *f_did, &mut role_memo, &mut role_visiting);
            if sync_role == MethodSyncRole::Pure {
                continue;
            }
            methods.push(ServiceMethod {
                def_id: *f_did,
                inst_name: role(path),
                sync_role,
            });
        }
        if methods.is_empty() {
            continue;
        }
        // Prefer constructor-returned `ResRef` (preserving `LockClass`es and `InitState`s!);
        // fall back to structural field synthesis when constructor isn't static-folded.
        ctors.sort_by_key(|(_, name)| match name.as_str() {
            "new" => 0,
            "default" => 1,
            n if n.starts_with("with_") => 2,
            _ => 3,
        });
        let self_ref = ctors
            .iter()
            .find_map(|(cid, _)| callee_returns.get(&def_key(*cid)).cloned())
            .filter(|r| !matches!(r, ResRef::Dynamic))
            .or_else(|| {
                synthesize_struct_ref(
                    tcx,
                    s_ty,
                    &format!("svc_{}", sanitize_name(&s_name)),
                    allocs_by_id,
                    lock_classes,
                    used_ids,
                    0,
                )
            })
            .unwrap_or(ResRef::Dynamic);
        services.push(ServicePlan {
            struct_def: s_did,
            self_ref,
            methods,
        });
    }

    // Collect standalone pub runner functions (e.g. `pub fn run_pipeline()`) that take no args.
    let mut standalone_runners = Vec::new();
    for (path, f_did) in fn_defs {
        if !matches!(tcx.def_kind(*f_did), DefKind::Fn) || !is_pub(tcx, *f_did) {
            continue;
        }
        let body = tcx.optimized_mir(*f_did);
        if body.arg_count != 0 {
            continue;
        }
        let sr = classify_method_sync_role(tcx, *f_did, &mut role_memo, &mut role_visiting);
        if sr != MethodSyncRole::Pure {
            standalone_runners.push(role(path));
        }
    }

    if services.is_empty() && standalone_runners.is_empty() {
        return EntryPlan {
            mode: EntryMode::PureLibraryFallback,
        };
    }

    // Synthesize concurrent client threads exercising all active service methods.
    let mut indep = Vec::new();
    let mut waiters = Vec::new();
    let mut notifiers = Vec::new();
    for svc in &services {
        for m in &svc.methods {
            match m.sync_role {
                MethodSyncRole::Independent => indep.push(m.inst_name.clone()),
                MethodSyncRole::Waiter => waiters.push(m.inst_name.clone()),
                MethodSyncRole::Notifier => notifiers.push(m.inst_name.clone()),
                MethodSyncRole::Pure => {}
            }
        }
    }
    let mut synth_clients = Vec::new();
    if !indep.is_empty() || !waiters.is_empty() || !notifiers.is_empty() {
        if !waiters.is_empty() && !notifiers.is_empty() {
            let mut c1 = indep.clone();
            c1.extend(waiters);
            let mut c2 = indep;
            c2.extend(notifiers);
            synth_clients.push(SynthClientFn {
                name: "concverify_client_1".into(),
                callees: c1,
            });
            synth_clients.push(SynthClientFn {
                name: "concverify_client_2".into(),
                callees: c2,
            });
        } else {
            let mut all = indep;
            all.extend(waiters);
            all.extend(notifiers);
            synth_clients.push(SynthClientFn {
                name: "concverify_client_1".into(),
                callees: all.clone(),
            });
            synth_clients.push(SynthClientFn {
                name: "concverify_client_2".into(),
                callees: all,
            });
        }
    }

    EntryPlan {
        mode: EntryMode::LibService {
            services,
            standalone_runners,
            synth_clients,
        },
    }
}
