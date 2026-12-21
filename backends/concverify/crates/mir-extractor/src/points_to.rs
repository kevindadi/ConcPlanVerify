//! Field-sensitive allocation-site points-to analysis, local closure `Fn::call`
//! resolution, sharded lock-family (`LockClass`) tracking, and context-sensitive
//! helper specialization for `mir-extractor v3`.

use crate::api_entry::{self, EntryConfig, EntryMode, EntryPlan};
use crate::const_eval::{self, operand};
use crate::containers::{self, LockClassMeta};
use crate::lower::{role, sanitize_name};
use crate::effects::is_poison_recover_call;
use crate::primitives::{
    self, AtomicMethod, BarrierMethod, ChannelLib, ChannelMethod, CondvarMethod, ContainerOp,
    LockKind, LockMethod, PrimitiveOp, SemaphoreMethod, ThreadMethod,
};
use rustc_hir::def::DefKind;
use rustc_hir::def_id::DefId;
use rustc_middle::mir::interpret::{GlobalAlloc, Scalar};
use rustc_middle::mir::*;
use rustc_middle::ty::{self, TyCtxt};
use std::collections::{BTreeMap as Map, BTreeSet as Set};

pub const MAX_SPECIALIZE_DEPTH: usize = 6;
pub const MAX_SPECIALIZATIONS_PER_CALLEE: usize = 16;

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub enum SyncKind {
    Mutex,
    RwLock,
    Condvar,
    Barrier,
    Semaphore,
    Channel,
    Atomic,
}

impl SyncKind {
    pub fn prefix(self) -> &'static str {
        match self {
            SyncKind::Mutex | SyncKind::RwLock | SyncKind::Condvar => "lock",
            SyncKind::Barrier => "bar",
            SyncKind::Semaphore => "sem",
            SyncKind::Channel => "chan",
            SyncKind::Atomic => "atom",
        }
    }
}

/// Abstract points-to value for a local, field, container, or closure.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord)]
pub enum ResRef {
    Single(String),
    LockClass(String),
    LockClassElem {
        class_id: String,
        const_idx: Option<i64>,
        idx_local: Option<Local>,
    },
    Fields(Map<usize, ResRef>),
    Closure {
        def_key: DefKey,
        upvars: Map<usize, ResRef>,
    },
    Dynamic,
}

impl ResRef {
    pub fn join(&self, other: &ResRef) -> ResRef {
        match (self, other) {
            (ResRef::Dynamic, _) | (_, ResRef::Dynamic) => ResRef::Dynamic,
            (ResRef::Single(a), ResRef::Single(b)) => {
                if a == b {
                    ResRef::Single(a.clone())
                } else {
                    ResRef::Dynamic
                }
            }
            (ResRef::LockClass(a), ResRef::LockClass(b)) => {
                if a == b {
                    ResRef::LockClass(a.clone())
                } else {
                    ResRef::Dynamic
                }
            }
            (
                ResRef::LockClassElem {
                    class_id: a,
                    const_idx: ca,
                    idx_local: la,
                },
                ResRef::LockClassElem {
                    class_id: b,
                    const_idx: cb,
                    idx_local: lb,
                },
            ) if a == b => ResRef::LockClassElem {
                class_id: a.clone(),
                const_idx: if ca == cb { *ca } else { None },
                idx_local: if la == lb { *la } else { None },
            },
            (ResRef::Fields(a), ResRef::Fields(b)) => {
                let mut out = a.clone();
                for (k, v) in b {
                    out.entry(*k)
                        .and_modify(|cur| *cur = cur.join(v))
                        .or_insert_with(|| v.clone());
                }
                ResRef::Fields(out)
            }
            (
                ResRef::Closure {
                    def_key: da,
                    upvars: ua,
                },
                ResRef::Closure {
                    def_key: db,
                    upvars: ub,
                },
            ) if da == db => {
                let mut out = ua.clone();
                for (k, v) in ub {
                    out.entry(*k)
                        .and_modify(|cur| *cur = cur.join(v))
                        .or_insert_with(|| v.clone());
                }
                ResRef::Closure {
                    def_key: *da,
                    upvars: out,
                }
            }
            _ => ResRef::Dynamic,
        }
    }

    pub fn has_dynamic(&self) -> bool {
        match self {
            ResRef::Dynamic => true,
            ResRef::Single(_) | ResRef::LockClass(_) | ResRef::LockClassElem { .. } => false,
            ResRef::Fields(m) => m.values().any(ResRef::has_dynamic),
            ResRef::Closure { upvars, .. } => upvars.values().any(ResRef::has_dynamic),
        }
    }

    pub fn flatten_ids(&self, out: &mut Vec<String>) {
        match self {
            ResRef::Single(s) => out.push(s.clone()),
            ResRef::LockClass(c) => out.push(format!("cls_{c}")),
            ResRef::LockClassElem {
                class_id,
                const_idx: Some(k),
                ..
            } => out.push(format!("cls_{class_id}_s{k}")),
            ResRef::LockClassElem {
                class_id,
                const_idx: None,
                ..
            } => out.push(format!("cls_{class_id}_sdyn")),
            ResRef::Fields(m) => {
                for v in m.values() {
                    v.flatten_ids(out);
                }
            }
            ResRef::Closure { def_key, upvars } => {
                out.push(format!("clo_{}_{}", def_key.0, def_key.1));
                for v in upvars.values() {
                    v.flatten_ids(out);
                }
            }
            ResRef::Dynamic => out.push("dyn".into()),
        }
    }
}

#[derive(Debug, Clone)]
pub struct AllocMeta {
    pub id: String,
    pub kind: SyncKind,
    #[allow(dead_code)]
    pub def_id: DefId,
    #[allow(dead_code)]
    pub bb: Option<BasicBlock>,
    pub capacity: Option<i64>,
    pub count: Option<i64>,
    #[allow(dead_code)]
    pub atomic_bool: Option<bool>,
    pub atomic_init: Option<i64>,
    #[allow(dead_code)]
    pub is_unbounded_channel: bool,
    #[allow(dead_code)]
    pub is_std_mpsc: bool,
    #[allow(dead_code)]
    pub is_lock_class: bool,
    #[allow(dead_code)]
    pub lock_class_kind: Option<LockKind>,
    #[allow(dead_code)]
    pub shard_count: Option<i64>,
}

pub type DefKey = (u32, u32);

pub fn def_key(d: DefId) -> DefKey {
    (d.krate.as_u32(), d.index.as_u32())
}

pub type InstanceKey = (DefKey, Vec<(usize, ResRef)>);

#[derive(Debug, Clone)]
pub struct InstancePlan {
    #[allow(dead_code)]
    pub key: InstanceKey,
    pub def_id: DefId,
    pub inst_name: String,
    pub base_name: String,
    pub reachable_from_main: bool,
    pub locals: Map<Local, ResRef>,
    /// BasicBlock of `TerminatorKind::Call` -> specialized callee name.
    pub call_targets: Map<BasicBlock, String>,
    /// BasicBlock of `TerminatorKind::Call` -> base callee name (for O1 purity).
    pub call_base_names: Map<BasicBlock, String>,
    /// BasicBlock of `thread::spawn` / `Scope::spawn` -> specialized worker name.
    pub spawn_targets: Map<BasicBlock, String>,
    /// BasicBlock of `thread::scope` -> specialized scope closure name.
    pub scope_targets: Map<BasicBlock, String>,
}

pub struct PointsToResult {
    pub allocs_by_site: Map<(DefKey, BasicBlock), AllocMeta>,
    pub allocs_by_id: Map<String, AllocMeta>,
    pub lock_classes: Map<String, LockClassMeta>,
    pub instances: Vec<InstancePlan>,
    pub entry_plan: EntryPlan,
    pub alias_complete: bool,
    pub color_complete: bool,
}

fn is_sync_def_kind(kind: DefKind) -> bool {
    matches!(kind, DefKind::Fn | DefKind::AssocFn | DefKind::Closure)
}

fn sync_kind_from_ty(ty_str: &str) -> Option<SyncKind> {
    if primitives::is_atomic_ptr_ty(ty_str) {
        return None;
    }
    if ty_str.contains("Mutex<") {
        Some(SyncKind::Mutex)
    } else if ty_str.contains("RwLock<") {
        Some(SyncKind::RwLock)
    } else if ty_str.contains("Condvar") {
        Some(SyncKind::Condvar)
    } else if ty_str.contains("Barrier") {
        Some(SyncKind::Barrier)
    } else if ty_str.contains("Semaphore") {
        Some(SyncKind::Semaphore)
    } else if ty_str.contains("Atomic") {
        Some(SyncKind::Atomic)
    } else if ty_str.contains("Sender<") || ty_str.contains("Receiver<") {
        Some(SyncKind::Channel)
    } else {
        None
    }
}

fn strip_channel_suffix(raw: &str) -> String {
    let s = sanitize_name(raw);
    for suffix in ["_tx", "_rx", "_sender", "_receiver", "_send", "_recv"] {
        if let Some(stem) = s.strip_suffix(suffix)
            && !stem.is_empty()
        {
            return stem.to_string();
        }
    }
    s
}

fn debug_names(body: &Body<'_>) -> Map<Local, String> {
    let mut out = Map::new();
    for info in &body.var_debug_info {
        if let VarDebugInfoContents::Place(p) = info.value
            && p.projection.is_empty()
        {
            out.insert(p.local, sanitize_name(info.name.as_str()));
        }
    }
    out
}

fn derive_alloc_stem<'tcx>(
    tcx: TyCtxt<'tcx>,
    body: &Body<'tcx>,
    start: Local,
    kind: SyncKind,
    fn_base: &str,
    bb: BasicBlock,
) -> String {
    let dbg = debug_names(body);
    let prefix = kind.prefix();
    let mut cur = start;
    let mut seen = Set::new();

    if kind == SyncKind::Channel {
        for b in body.basic_blocks.iter().filter(|b| !b.is_cleanup) {
            for stmt in &b.statements {
                if let StatementKind::Assign(pair) = &stmt.kind
                    && let (dst, Rvalue::Use(op, _)) = &**pair
                    && dst.projection.is_empty()
                    && let Some(src) = operand(op)
                    && src.local == start
                    && matches!(src.projection.first(), Some(ProjectionElem::Field(..)))
                    && let Some(var) = dbg.get(&dst.local)
                {
                    let stem = strip_channel_suffix(var);
                    return format!("{prefix}_{stem}");
                }
            }
        }
    }

    for _ in 0..16 {
        if !seen.insert(cur) {
            break;
        }
        for b in body.basic_blocks.iter().filter(|b| !b.is_cleanup) {
            for stmt in &b.statements {
                if let StatementKind::Assign(pair) = &stmt.kind
                    && let Rvalue::Aggregate(agg, fields) = &pair.1
                {
                    match &**agg {
                        AggregateKind::Adt(id, ..) if tcx.adt_def(*id).is_struct() => {
                            for (f, v) in tcx
                                .adt_def(*id)
                                .non_enum_variant()
                                .fields
                                .iter()
                                .zip(fields.iter())
                            {
                                if operand(v) == Some(Place::from(cur)) {
                                    return format!("{prefix}_{}", sanitize_name(f.name.as_str()));
                                }
                            }
                        }
                        AggregateKind::Tuple => {
                            for (idx, v) in fields.iter().enumerate() {
                                if operand(v) == Some(Place::from(cur)) {
                                    return format!("{prefix}_{idx}");
                                }
                            }
                        }
                        _ => {}
                    }
                }
            }
        }
        if let Some(d) = dbg.get(&cur)
            && !d.is_empty()
        {
            if kind == SyncKind::Channel {
                return format!("{prefix}_{}", strip_channel_suffix(d));
            }
            return d.clone();
        }
        let mut next = None;
        for b in body.basic_blocks.iter().filter(|b| !b.is_cleanup) {
            for stmt in &b.statements {
                if let StatementKind::Assign(pair) = &stmt.kind
                    && pair.0.projection.is_empty()
                    && let Rvalue::Use(op, _) = &pair.1
                    && operand(op) == Some(Place::from(cur))
                {
                    next = Some(pair.0.local);
                    break;
                }
            }
            if next.is_none()
                && let TerminatorKind::Call {
                    func,
                    args,
                    destination,
                    ..
                } = &b.terminator().kind
                && let Some((callee, _)) = func.const_fn_def()
                && matches!(
                    primitives::classify_path(&tcx.def_path_str(callee)),
                    Some(PrimitiveOp::ArcNew | PrimitiveOp::BoxNew)
                )
                && args.first().and_then(|a| operand(&a.node)) == Some(Place::from(cur))
            {
                next = Some(destination.local);
            }
            if next.is_some() {
                break;
            }
        }
        if let Some(n) = next {
            cur = n;
        } else {
            break;
        }
    }
    format!("{prefix}_{fn_base}_bb{}", bb.as_usize())
}

fn allocate_unique_id(stem: &str, used: &mut Set<String>) -> String {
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

pub fn resolve_place<'tcx>(
    body: &Body<'tcx>,
    place: Place<'tcx>,
    locals: &Map<Local, ResRef>,
) -> Option<ResRef> {
    let mut cur = locals.get(&place.local)?.clone();
    let mut _ty = body.local_decls[place.local].ty;
    for elem in place.projection.iter() {
        match elem {
            ProjectionElem::Deref => {
                _ty = _ty.builtin_deref(true).unwrap_or(_ty);
            }
            ProjectionElem::Downcast(_, _) => {}
            ProjectionElem::Field(i, field_ty) => {
                let idx = i.as_usize();
                match cur {
                    ResRef::Fields(map) => {
                        cur = map.get(&idx)?.clone();
                    }
                    ResRef::Closure { upvars, .. } => {
                        cur = upvars.get(&idx)?.clone();
                    }
                    ResRef::Dynamic => return Some(ResRef::Dynamic),
                    ResRef::LockClass(cid) => {
                        let ft = field_ty.to_string();
                        if containers::is_lock_container_ty(&ft) {
                            cur = ResRef::LockClass(cid);
                        } else {
                            return None;
                        }
                    }
                    ResRef::LockClassElem { .. } => {
                        let ft = field_ty.to_string();
                        if !primitives::is_sync_or_guard_ty(&ft) {
                            return None;
                        }
                    }
                    ResRef::Single(id) => {
                        let ft = field_ty.to_string();
                        if primitives::is_sync_or_guard_ty(&ft) {
                            cur = ResRef::Single(id);
                        } else {
                            return None;
                        }
                    }
                }
                _ty = field_ty;
            }
            ProjectionElem::Index(idx_local) => {
                cur = match cur {
                    ResRef::LockClass(class_id) => ResRef::LockClassElem {
                        class_id,
                        const_idx: None,
                        idx_local: Some(idx_local),
                    },
                    _ => return Some(ResRef::Dynamic),
                };
            }
            ProjectionElem::ConstantIndex { offset, .. } => {
                cur = match cur {
                    ResRef::LockClass(class_id) => ResRef::LockClassElem {
                        class_id,
                        const_idx: Some(offset as i64),
                        idx_local: None,
                    },
                    _ => return Some(ResRef::Dynamic),
                };
            }
            ProjectionElem::Subslice { .. } => {
                cur = match cur {
                    ResRef::LockClass(class_id) => ResRef::LockClass(class_id),
                    _ => return Some(ResRef::Dynamic),
                };
            }
            _ => return None,
        }
    }
    Some(cur)
}

fn join_into(locals: &mut Map<Local, ResRef>, local: Local, val: ResRef) -> bool {
    match locals.get(&local) {
        Some(prev) => {
            let joined = prev.join(&val);
            if *prev != joined {
                locals.insert(local, joined);
                true
            } else {
                false
            }
        }
        None => {
            locals.insert(local, val);
            true
        }
    }
}

fn join_field_into(
    locals: &mut Map<Local, ResRef>,
    local: Local,
    field: usize,
    val: ResRef,
) -> bool {
    match locals.get_mut(&local) {
        Some(ResRef::Fields(map)) => match map.get(&field) {
            Some(prev) => {
                let joined = prev.join(&val);
                if *prev != joined {
                    map.insert(field, joined);
                    true
                } else {
                    false
                }
            }
            None => {
                map.insert(field, val);
                true
            }
        },
        Some(ResRef::Dynamic) => false,
        Some(_) => {
            locals.insert(local, ResRef::Dynamic);
            true
        }
        None => {
            let mut map = Map::new();
            map.insert(field, val);
            locals.insert(local, ResRef::Fields(map));
            true
        }
    }
}

pub(crate) fn is_fresh_lock_factory_closure<'tcx>(
    tcx: TyCtxt<'tcx>,
    clo_def: DefId,
) -> Option<LockKind> {
    if !clo_def.is_local() || !tcx.is_mir_available(clo_def) {
        return None;
    }
    let body = tcx.optimized_mir(clo_def);
    let mut found = None;
    for bb in body.basic_blocks.iter().filter(|b| !b.is_cleanup) {
        if let TerminatorKind::Call { func, .. } = &bb.terminator().kind
            && let Some((callee, _)) = func.const_fn_def()
        {
            match primitives::classify_path(&tcx.def_path_str(callee)) {
                Some(PrimitiveOp::Lock {
                    kind,
                    method: LockMethod::New,
                    ..
                }) => found = Some(kind),
                Some(PrimitiveOp::ArcNew | PrimitiveOp::BoxNew) => {}
                _ => return None,
            }
        }
    }
    found
}

fn solve_body<'tcx>(
    tcx: TyCtxt<'tcx>,
    def_id: DefId,
    body: &Body<'tcx>,
    initial_args: &[(usize, ResRef)],
    allocs_by_site: &Map<(DefKey, BasicBlock), AllocMeta>,
    site_lock_classes: &Map<(DefKey, BasicBlock), String>,
    callee_returns: &Map<DefKey, ResRef>,
    const_locals: &Map<Local, sync_ir::sync::Expr>,
) -> Map<Local, ResRef> {
    let mut locals = Map::new();
    for (arg_idx, val) in initial_args {
        locals.insert(Local::from_usize(*arg_idx), val.clone());
    }

    for _ in 0..16 {
        let mut changed = false;
        for (bid, bb) in body
            .basic_blocks
            .iter_enumerated()
            .filter(|(_, b)| !b.is_cleanup)
        {
            for stmt in &bb.statements {
                let StatementKind::Assign(pair) = &stmt.kind else {
                    continue;
                };
                let (dst, rv) = &**pair;
                let resolved = match rv {
                    Rvalue::Use(Operand::Constant(c), _) => {
                        if let Some(Scalar::Ptr(ptr, _)) = c.const_.try_to_scalar()
                            && let GlobalAlloc::Static(sid) =
                                tcx.global_alloc(ptr.provenance.alloc_id())
                        {
                            Some(ResRef::Single(format!(
                                "static_{}",
                                sanitize_name(&tcx.def_path_str(sid))
                            )))
                        } else {
                            None
                        }
                    }
                    Rvalue::Use(op, _) | Rvalue::Cast(_, op, _) => {
                        operand(op).and_then(|p| resolve_place(body, p, &locals))
                    }
                    Rvalue::Ref(_, _, p) | Rvalue::RawPtr(_, p) => {
                        resolve_place(body, *p, &locals)
                    }
                    Rvalue::Aggregate(agg, fields) => match &**agg {
                        AggregateKind::Closure(cid, _) => {
                            let mut upvars = Map::new();
                            for (idx, fop) in fields.iter().enumerate() {
                                if let Some(p) = operand(fop)
                                    && let Some(r) = resolve_place(body, p, &locals)
                                {
                                    upvars.insert(idx, r);
                                }
                            }
                            Some(ResRef::Closure {
                                def_key: def_key(*cid),
                                upvars,
                            })
                        }
                        AggregateKind::Adt(..) | AggregateKind::Tuple => {
                            let mut fmap = Map::new();
                            for (idx, fop) in fields.iter().enumerate() {
                                if let Some(p) = operand(fop)
                                    && let Some(r) = resolve_place(body, p, &locals)
                                {
                                    fmap.insert(idx, r);
                                }
                            }
                            (!fmap.is_empty()).then_some(ResRef::Fields(fmap))
                        }
                        AggregateKind::Array(..) => site_lock_classes
                            .get(&(def_key(def_id), bid))
                            .cloned()
                            .map(ResRef::LockClass),
                        _ => None,
                    },
                    Rvalue::Repeat(..) => site_lock_classes
                        .get(&(def_key(def_id), bid))
                        .cloned()
                        .map(ResRef::LockClass),
                    _ => None,
                };
                if let Some(r) = resolved {
                    if dst.projection.is_empty() {
                        changed |= join_into(&mut locals, dst.local, r);
                    } else if dst.projection.len() == 1
                        && let Some(ProjectionElem::Field(fi, _)) = dst.projection.first()
                    {
                        changed |= join_field_into(&mut locals, dst.local, fi.as_usize(), r);
                    }
                }
            }

            let TerminatorKind::Call {
                func,
                args,
                destination,
                ..
            } = &bb.terminator().kind
            else {
                continue;
            };
            let Some((callee, _)) = func.const_fn_def() else {
                continue;
            };
            let path = tcx.def_path_str(callee);
            let prim = primitives::classify_path(&path);

            if let Some(cid) = site_lock_classes.get(&(def_key(def_id), bid)) {
                if destination.projection.is_empty() {
                    changed |= join_into(&mut locals, destination.local, ResRef::LockClass(cid.clone()));
                }
                continue;
            }

            if let Some(meta) = allocs_by_site.get(&(def_key(def_id), bid)) {
                let val = if meta.kind == SyncKind::Channel {
                    let mut m = Map::new();
                    m.insert(0, ResRef::Single(meta.id.clone()));
                    m.insert(1, ResRef::Single(meta.id.clone()));
                    ResRef::Fields(m)
                } else {
                    ResRef::Single(meta.id.clone())
                };
                if destination.projection.is_empty() {
                    changed |= join_into(&mut locals, destination.local, val);
                }
                continue;
            }

            let propagated = match prim {
                Some(
                    PrimitiveOp::ArcNew
                    | PrimitiveOp::ArcClone
                    | PrimitiveOp::BoxNew
                    | PrimitiveOp::Deref
                    | PrimitiveOp::TryBranch
                    | PrimitiveOp::PoisonIntoInner
                    | PrimitiveOp::TransparentWrapper
                    | PrimitiveOp::Container(ContainerOp::VecAsSlice),
                ) => args
                    .first()
                    .and_then(|a| operand(&a.node))
                    .and_then(|p| resolve_place(body, p, &locals)),
                Some(PrimitiveOp::Container(ContainerOp::Index | ContainerOp::MapGet)) => {
                    let base = args
                        .first()
                        .and_then(|a| operand(&a.node))
                        .and_then(|p| resolve_place(body, p, &locals));
                    let arg0_ty = args
                        .first()
                        .map(|a| a.node.ty(body, tcx).peel_refs().to_string())
                        .unwrap_or_default();
                    match base {
                        Some(ResRef::LockClass(class_id)) => {
                            let idx_op = args.get(1).map(|a| &a.node);
                            let const_idx = idx_op.and_then(|op| {
                                const_eval::eval_local_or_operand_i64(
                                    tcx,
                                    def_id,
                                    body,
                                    op,
                                    const_locals,
                                )
                            });
                            let idx_local = idx_op
                                .and_then(operand)
                                .filter(|p| p.projection.is_empty())
                                .map(|p| p.local);
                            Some(ResRef::LockClassElem {
                                class_id,
                                const_idx,
                                idx_local,
                            })
                        }
                        _ if containers::is_lock_container_ty(&arg0_ty) => Some(ResRef::Dynamic),
                        _ => None,
                    }
                }
                None if is_poison_recover_call(tcx, &path, args, body, destination.local) => args
                    .first()
                    .and_then(|a| operand(&a.node))
                    .and_then(|p| resolve_place(body, p, &locals)),
                Some(PrimitiveOp::Lock {
                    method:
                        LockMethod::Lock
                        | LockMethod::Read
                        | LockMethod::Write
                        | LockMethod::TryLock
                        | LockMethod::TryRead
                        | LockMethod::TryWrite,
                    ..
                }) => args
                    .first()
                    .and_then(|a| operand(&a.node))
                    .and_then(|p| resolve_place(body, p, &locals)),
                Some(PrimitiveOp::Semaphore {
                    method: SemaphoreMethod::Acquire | SemaphoreMethod::TryAcquire,
                }) => args
                    .first()
                    .and_then(|a| operand(&a.node))
                    .and_then(|p| resolve_place(body, p, &locals)),
                Some(PrimitiveOp::Condvar {
                    method: CondvarMethod::Wait,
                }) => args
                    .get(1)
                    .and_then(|a| operand(&a.node))
                    .and_then(|p| resolve_place(body, p, &locals)),
                Some(PrimitiveOp::Barrier { .. }) => None,
                None if callee.is_local() => callee_returns.get(&def_key(callee)).cloned(),
                _ => None,
            };

            if let Some(val) = propagated
                && destination.projection.is_empty()
            {
                changed |= join_into(&mut locals, destination.local, val);
            }
        }
        if !changed {
            break;
        }
    }
    locals
}

fn format_specialization_suffix(bindings: &[(usize, ResRef)]) -> String {
    let mut parts = Vec::new();
    for (_, r) in bindings {
        r.flatten_ids(&mut parts);
    }
    if parts.is_empty() {
        String::new()
    } else {
        parts
            .into_iter()
            .map(|p| sanitize_name(&p))
            .collect::<Vec<_>>()
            .join("__")
    }
}

/// Inspect whether a `Vec::new` / `HashMap::new` container local in `body` is
/// populated solely from fresh, non-escaping lock allocations.
fn vec_or_map_is_fresh_lock_class<'tcx>(
    tcx: TyCtxt<'tcx>,
    body: &Body<'tcx>,
    container_local: Local,
) -> Option<LockKind> {
    let ty_str = body.local_decls[container_local].ty.to_string();
    let kind = containers::container_lock_kind(&ty_str)?;
    let mut aliases = Set::from([container_local]);
    for _ in 0..4 {
        let mut changed = false;
        for bb in body.basic_blocks.iter().filter(|b| !b.is_cleanup) {
            for stmt in &bb.statements {
                if let StatementKind::Assign(pair) = &stmt.kind {
                    match &pair.1 {
                        Rvalue::Ref(_, _, p) if aliases.contains(&p.local) => {
                            changed |= aliases.insert(pair.0.local);
                        }
                        Rvalue::Use(op, _) => {
                            if let Some(p) = operand(op)
                                && aliases.contains(&p.local)
                            {
                                changed |= aliases.insert(pair.0.local);
                            }
                        }
                        _ => {}
                    }
                }
            }
        }
        if !changed {
            break;
        }
    }
    let mut fresh_origin = Map::<Local, Local>::new();
    for pass in 0..3 {
        let mut changed = false;
        for bb in body.basic_blocks.iter().filter(|b| !b.is_cleanup) {
            if let TerminatorKind::Call {
                func,
                args,
                destination,
                ..
            } = &bb.terminator().kind
                && let Some((callee, _)) = func.const_fn_def()
            {
                match primitives::classify_path(&tcx.def_path_str(callee)) {
                    Some(PrimitiveOp::Lock {
                        method: LockMethod::New,
                        ..
                    }) if pass == 0 => {
                        fresh_origin
                            .entry(destination.local)
                            .or_insert(destination.local);
                        changed = true;
                    }
                    Some(PrimitiveOp::ArcNew) => {
                        if let Some(p) = args.first().and_then(|a| operand(&a.node))
                            && let Some(&orig) = fresh_origin.get(&p.local)
                            && !fresh_origin.contains_key(&destination.local)
                        {
                            fresh_origin.insert(destination.local, orig);
                            changed = true;
                        }
                    }
                    _ => {}
                }
            }
            for stmt in &bb.statements {
                if let StatementKind::Assign(pair) = &stmt.kind
                    && pair.0.projection.is_empty()
                {
                    let src_local = match &pair.1 {
                        Rvalue::Use(op, _) => operand(op)
                            .filter(|p| p.projection.is_empty())
                            .map(|p| p.local),
                        Rvalue::Ref(_, _, p)
                            if p.projection.is_empty()
                                || (p.projection.len() == 1
                                    && matches!(p.projection[0], ProjectionElem::Deref)) =>
                        {
                            Some(p.local)
                        }
                        _ => None,
                    };
                    if let Some(sl) = src_local
                        && let Some(&orig) = fresh_origin.get(&sl)
                        && !fresh_origin.contains_key(&pair.0.local)
                    {
                        fresh_origin.insert(pair.0.local, orig);
                        changed = true;
                    }
                }
            }
        }
        if !changed && pass > 0 {
            break;
        }
    }
    let mut saw_insert = false;
    let mut pushed_sites_by_origin = Map::<Local, Set<BasicBlock>>::new();
    for (bid, bb) in body
        .basic_blocks
        .iter_enumerated()
        .filter(|(_, b)| !b.is_cleanup)
    {
        if let TerminatorKind::Call { func, args, .. } = &bb.terminator().kind {
            let prim = func
                .const_fn_def()
                .and_then(|(callee, _)| primitives::classify_path(&tcx.def_path_str(callee)));
            match prim {
                Some(PrimitiveOp::ArcNew | PrimitiveOp::Drop) => {}
                Some(PrimitiveOp::Container(ContainerOp::VecPush))
                    if args
                        .first()
                        .and_then(|a| operand(&a.node))
                        .is_some_and(|rcv| aliases.contains(&rcv.local)) =>
                {
                    let Some(val) = args.get(1).and_then(|a| operand(&a.node)) else {
                        return None;
                    };
                    let Some(&orig) = fresh_origin.get(&val.local) else {
                        return None;
                    };
                    saw_insert = true;
                    let sites = pushed_sites_by_origin.entry(orig).or_default();
                    sites.insert(bid);
                    if sites.len() > 1 {
                        return None;
                    }
                }
                Some(PrimitiveOp::Container(ContainerOp::MapInsert))
                    if args
                        .first()
                        .and_then(|a| operand(&a.node))
                        .is_some_and(|rcv| aliases.contains(&rcv.local)) =>
                {
                    let Some(val) = args.get(2).and_then(|a| operand(&a.node)) else {
                        return None;
                    };
                    let Some(&orig) = fresh_origin.get(&val.local) else {
                        return None;
                    };
                    saw_insert = true;
                    let sites = pushed_sites_by_origin.entry(orig).or_default();
                    sites.insert(bid);
                    if sites.len() > 1 {
                        return None;
                    }
                }
                _ => {
                    // Fail closed if any fresh lock (or Arc/ref to it) escapes to
                    // clone, direct lock, another container, or an arbitrary call.
                    if args.iter().any(|a| {
                        operand(&a.node).is_some_and(|p| fresh_origin.contains_key(&p.local))
                    }) {
                        return None;
                    }
                }
            }
        }
    }
    saw_insert.then_some(kind)
}

fn find_map_closure_for_collect<'tcx>(
    tcx: TyCtxt<'tcx>,
    body: &Body<'tcx>,
    collect_bb: BasicBlock,
) -> Option<DefId> {
    let TerminatorKind::Call { args, .. } = &body.basic_blocks[collect_bb].terminator().kind else {
        return None;
    };
    let mut cur = args.first().and_then(|a| operand(&a.node))?.local;
    for _ in 0..4 {
        for bb in body.basic_blocks.iter().filter(|b| !b.is_cleanup) {
            if let TerminatorKind::Call {
                func,
                args: margs,
                destination,
                ..
            } = &bb.terminator().kind
                && destination.local == cur
                && let Some((callee, _)) = func.const_fn_def()
                && matches!(
                    primitives::classify_path(&tcx.def_path_str(callee)),
                    Some(PrimitiveOp::Container(ContainerOp::IterMap))
                )
            {
                let clo_ty = margs.get(1)?.node.ty(body, tcx);
                return match clo_ty.kind() {
                    ty::Closure(id, _) => Some(*id),
                    _ => None,
                };
            }
            for stmt in &bb.statements {
                if let StatementKind::Assign(pair) = &stmt.kind
                    && pair.0.local == cur
                    && pair.0.projection.is_empty()
                    && let Rvalue::Use(op, _) = &pair.1
                    && let Some(p) = operand(op)
                    && p.projection.is_empty()
                {
                    cur = p.local;
                }
            }
        }
    }
    None
}

pub fn analyze<'tcx>(tcx: TyCtxt<'tcx>, entry_cfg: &EntryConfig) -> PointsToResult {
    let mut alias_complete = true;
    let mut color_complete = true;

    let mut all_defs: Vec<(String, DefId, DefKind)> = tcx
        .mir_keys(())
        .iter()
        .map(|k| {
            let d = k.to_def_id();
            (tcx.def_path_str(d), d, tcx.def_kind(d))
        })
        .collect();
    all_defs.sort_by(|a, b| a.0.cmp(&b.0));

    let mut allocs_by_site = Map::<(DefKey, BasicBlock), AllocMeta>::new();
    let mut allocs_by_id = Map::<String, AllocMeta>::new();
    let mut site_lock_classes = Map::<(DefKey, BasicBlock), String>::new();
    let mut lock_classes = Map::<String, LockClassMeta>::new();
    let mut used_ids = Set::<String>::new();

    // Phase 1a: Static items holding sync primitives.
    for (def_path, d, dk) in &all_defs {
        if !matches!(dk, DefKind::Static { .. }) {
            continue;
        }
        let ty = tcx.type_of(*d).instantiate_identity().skip_normalization();
        let ty_str = ty.to_string();
        let Some(kind) = sync_kind_from_ty(&ty_str) else {
            continue;
        };
        let id = format!("static_{}", sanitize_name(def_path));
        used_ids.insert(id.clone());
        let (atomic_bool, atomic_init) = if kind == SyncKind::Atomic {
            let is_b = primitives::is_atomic_bool_ty(&ty_str);
            (
                Some(is_b),
                const_eval::extract_static_atomic_init(tcx, *d, is_b),
            )
        } else {
            (None, None)
        };
        let count = if kind == SyncKind::Barrier {
            const_eval::extract_static_barrier_count(tcx, *d)
        } else {
            None
        };
        allocs_by_id.insert(
            id.clone(),
            AllocMeta {
                id,
                kind,
                def_id: *d,
                bb: None,
                capacity: None,
                count,
                atomic_bool,
                atomic_init,
                is_unbounded_channel: false,
                is_std_mpsc: false,
                is_lock_class: false,
                lock_class_kind: None,
                shard_count: None,
            },
        );
    }

    // Phase 1b: Constructor calls & LockClass sites across all Fn / AssocFn / Closure bodies.
    let fn_defs: Vec<(String, DefId)> = all_defs
        .iter()
        .filter(|(_, _, dk)| is_sync_def_kind(*dk))
        .map(|(p, d, _)| (p.clone(), *d))
        .collect();

    let mut const_locals_by_def = Map::<DefKey, Map<Local, sync_ir::sync::Expr>>::new();
    for (_, d) in &fn_defs {
        let body = tcx.optimized_mir(*d);
        let (cl, _) = const_eval::collect_body_inits(tcx, *d, body);
        const_locals_by_def.insert(def_key(*d), cl);
    }

    for (def_path, d) in &fn_defs {
        let body = tcx.optimized_mir(*d);
        let fn_base = role(def_path);
        let dbg = debug_names(body);
        let cl = &const_locals_by_def[&def_key(*d)];
        for (bid, bb) in body
            .basic_blocks
            .iter_enumerated()
            .filter(|(_, b)| !b.is_cleanup)
        {
            // Array literal / Repeat of owned locks -> LockClass.
            for stmt in &bb.statements {
                if let StatementKind::Assign(pair) = &stmt.kind {
                    let is_lock_arr = matches!(
                        &pair.1,
                        Rvalue::Aggregate(agg, _) if matches!(&**agg, AggregateKind::Array(..))
                    ) || matches!(&pair.1, Rvalue::Repeat(..));
                    let dst_ty = body.local_decls[pair.0.local].ty.to_string();
                    if is_lock_arr
                        && containers::is_owned_value_lock_container_ty(&dst_ty)
                        && let Some(lkind) = containers::container_lock_kind(&dst_ty)
                    {
                        let stem = dbg
                            .get(&pair.0.local)
                            .cloned()
                            .unwrap_or_else(|| format!("shards_{fn_base}_bb{}", bid.as_usize()));
                        let class_id = allocate_unique_id(&stem, &mut used_ids);
                        site_lock_classes.insert((def_key(*d), bid), class_id.clone());
                        lock_classes.insert(
                            class_id.clone(),
                            LockClassMeta {
                                class_id,
                                lock_kind: lkind,
                                all_const_indexed: true,
                                const_indices: Set::new(),
                                dynamic_indexed: false,
                                shard_count: None,
                            },
                        );
                    }
                }
            }

            let TerminatorKind::Call {
                func,
                args,
                destination,
                ..
            } = &bb.terminator().kind
            else {
                continue;
            };
            let Some((callee, _)) = func.const_fn_def() else {
                continue;
            };
            let path = tcx.def_path_str(callee);
            let Some(prim) = primitives::classify_path(&path) else {
                continue;
            };

            // Detect LockClass constructors (`array::from_fn`, `.map().collect()`, `Vec::new + push(fresh)`, `HashMap::new + insert(k, fresh)`).
            match prim {
                PrimitiveOp::Container(ContainerOp::ArrayFromFn) => {
                    let dst_ty = body.local_decls[destination.local].ty.to_string();
                    if containers::is_lock_container_ty(&dst_ty)
                        && let Some(clo_ty) = args.first().map(|a| a.node.ty(body, tcx))
                        && let ty::Closure(clo_def, _) = clo_ty.kind()
                        && let Some(lkind) = is_fresh_lock_factory_closure(tcx, *clo_def)
                    {
                        let stem = dbg
                            .get(&destination.local)
                            .cloned()
                            .unwrap_or_else(|| format!("shards_{fn_base}_bb{}", bid.as_usize()));
                        let class_id = allocate_unique_id(&stem, &mut used_ids);
                        site_lock_classes.insert((def_key(*d), bid), class_id.clone());
                        lock_classes.insert(
                            class_id.clone(),
                            LockClassMeta {
                                class_id,
                                lock_kind: lkind,
                                all_const_indexed: true,
                                const_indices: Set::new(),
                                dynamic_indexed: false,
                                shard_count: None,
                            },
                        );
                        continue;
                    }
                }
                PrimitiveOp::Container(ContainerOp::IterCollect) => {
                    let dst_ty = body.local_decls[destination.local].ty.to_string();
                    if containers::is_lock_container_ty(&dst_ty)
                        && let Some(clo_def) = find_map_closure_for_collect(tcx, body, bid)
                        && let Some(lkind) = is_fresh_lock_factory_closure(tcx, clo_def)
                    {
                        let stem = dbg
                            .get(&destination.local)
                            .cloned()
                            .unwrap_or_else(|| format!("shards_{fn_base}_bb{}", bid.as_usize()));
                        let class_id = allocate_unique_id(&stem, &mut used_ids);
                        site_lock_classes.insert((def_key(*d), bid), class_id.clone());
                        lock_classes.insert(
                            class_id.clone(),
                            LockClassMeta {
                                class_id,
                                lock_kind: lkind,
                                all_const_indexed: true,
                                const_indices: Set::new(),
                                dynamic_indexed: false,
                                shard_count: None,
                            },
                        );
                        continue;
                    }
                }
                PrimitiveOp::Container(ContainerOp::VecNew | ContainerOp::MapNew) => {
                    let dst_ty = body.local_decls[destination.local].ty.to_string();
                    if containers::is_lock_container_ty(&dst_ty)
                        && let Some(lkind) =
                            vec_or_map_is_fresh_lock_class(tcx, body, destination.local)
                    {
                        let stem = dbg
                            .get(&destination.local)
                            .cloned()
                            .unwrap_or_else(|| format!("shards_{fn_base}_bb{}", bid.as_usize()));
                        let class_id = allocate_unique_id(&stem, &mut used_ids);
                        site_lock_classes.insert((def_key(*d), bid), class_id.clone());
                        lock_classes.insert(
                            class_id.clone(),
                            LockClassMeta {
                                class_id,
                                lock_kind: lkind,
                                all_const_indexed: true,
                                const_indices: Set::new(),
                                dynamic_indexed: false,
                                shard_count: None,
                            },
                        );
                        continue;
                    }
                }
                _ => {}
            }

            let (kind, cap, count, atomic_bool, atomic_init, unbounded, is_std_mpsc) = match prim {
                PrimitiveOp::Lock {
                    kind: LockKind::Mutex,
                    method: LockMethod::New,
                    ..
                } => (SyncKind::Mutex, None, None, None, None, false, false),
                PrimitiveOp::Lock {
                    kind: LockKind::RwLock,
                    method: LockMethod::New,
                    ..
                } => (SyncKind::RwLock, None, None, None, None, false, false),
                PrimitiveOp::Condvar {
                    method: CondvarMethod::New,
                } => (SyncKind::Condvar, None, None, None, None, false, false),
                PrimitiveOp::Barrier {
                    method: BarrierMethod::New,
                } => (
                    SyncKind::Barrier,
                    None,
                    args.first()
                        .and_then(|a| const_eval::eval_local_or_operand_i64(tcx, *d, body, &a.node, cl)),
                    None,
                    None,
                    false,
                    false,
                ),
                PrimitiveOp::Semaphore {
                    method: SemaphoreMethod::New,
                } => (
                    SyncKind::Semaphore,
                    None,
                    args.first()
                        .and_then(|a| const_eval::eval_local_or_operand_i64(tcx, *d, body, &a.node, cl)),
                    None,
                    None,
                    false,
                    false,
                ),
                PrimitiveOp::Channel { lib, method }
                    if matches!(
                        method,
                        ChannelMethod::BoundedNew
                            | ChannelMethod::UnboundedNew
                            | ChannelMethod::OneshotNew
                    ) =>
                {
                    let (cap, unb) = match method {
                        ChannelMethod::BoundedNew => {
                            let c = args.first().and_then(|a| {
                                const_eval::eval_local_or_operand_i64(tcx, *d, body, &a.node, cl)
                            });
                            (c, c.is_none())
                        }
                        ChannelMethod::OneshotNew => (Some(1), false),
                        ChannelMethod::UnboundedNew => (None, true),
                        _ => unreachable!(),
                    };
                    (
                        SyncKind::Channel,
                        cap,
                        None,
                        None,
                        None,
                        unb,
                        lib == ChannelLib::StdMpsc,
                    )
                }
                PrimitiveOp::Atomic {
                    method: AtomicMethod::New,
                } => {
                    let ty_str = body.local_decls[destination.local].ty.to_string();
                    let is_b = primitives::is_atomic_bool_ty(&ty_str);
                    let init = args.first().and_then(|a| {
                        const_eval::eval_local_or_operand_i64(tcx, *d, body, &a.node, cl)
                    });
                    (SyncKind::Atomic, None, None, Some(is_b), init, false, false)
                }
                _ => continue,
            };

            let stem = derive_alloc_stem(tcx, body, destination.local, kind, &fn_base, bid);
            let id = allocate_unique_id(&stem, &mut used_ids);
            let meta = AllocMeta {
                id: id.clone(),
                kind,
                def_id: *d,
                bb: Some(bid),
                capacity: cap,
                count,
                atomic_bool,
                atomic_init,
                is_unbounded_channel: unbounded,
                is_std_mpsc,
                is_lock_class: false,
                lock_class_kind: None,
                shard_count: None,
            };
            allocs_by_site.insert((def_key(*d), bid), meta.clone());
            allocs_by_id.insert(id, meta);
        }
    }

    // Phase 2: Bottom-up return-value summary for local factory functions & constructors.
    let mut callee_returns = Map::<DefKey, ResRef>::new();
    for _ in 0..4 {
        let mut changed = false;
        for (_, d) in &fn_defs {
            let body = tcx.optimized_mir(*d);
            let cl = &const_locals_by_def[&def_key(*d)];
            let locals = solve_body(
                tcx,
                *d,
                body,
                &[],
                &allocs_by_site,
                &site_lock_classes,
                &callee_returns,
                cl,
            );
            if let Some(ret) = locals.get(&RETURN_PLACE)
                && !matches!(ret, ResRef::Dynamic)
                && callee_returns.get(&def_key(*d)) != Some(ret)
            {
                callee_returns.insert(def_key(*d), ret.clone());
                changed = true;
            }
        }
        if !changed {
            break;
        }
    }

    // Phase 3: Dual entry discovery (`fn main()`, `--entry`, or `--lib-service` / lib.rs).
    let entry_plan = api_entry::discover_entry(
        tcx,
        entry_cfg,
        &fn_defs,
        &callee_returns,
        &mut allocs_by_id,
        &mut lock_classes,
        &mut used_ids,
    );

    let mut instances_by_key = Map::<InstanceKey, InstancePlan>::new();
    let mut keys_by_def = Map::<DefKey, Vec<InstanceKey>>::new();
    let mut def_by_key = Map::<DefKey, DefId>::new();
    for (_, d) in &fn_defs {
        def_by_key.insert(def_key(*d), *d);
    }
    let mut edges = Vec::<(InstanceKey, BasicBlock, EdgeKind, InstanceKey)>::new();

    #[derive(Clone, Copy)]
    enum EdgeKind {
        Call,
        Spawn,
        Scope,
    }

    let mut worklist: Vec<(InstanceKey, Vec<DefKey>)> = Vec::new();
    match &entry_plan.mode {
        EntryMode::MainBinary(main_id) => {
            worklist.push(((def_key(*main_id), Vec::new()), vec![def_key(*main_id)]));
        }
        EntryMode::ExplicitEntry { target, .. } => {
            worklist.push(((def_key(*target), Vec::new()), vec![def_key(*target)]));
        }
        EntryMode::LibService {
            services,
            standalone_runners,
            ..
        } => {
            for svc in services {
                for m in &svc.methods {
                    let bindings = vec![(1usize, svc.self_ref.clone())];
                    worklist.push(((def_key(m.def_id), bindings), vec![def_key(m.def_id)]));
                }
            }
            for rname in standalone_runners {
                if let Some((_, d)) = fn_defs.iter().find(|(p, _)| role(p) == *rname) {
                    worklist.push(((def_key(*d), Vec::new()), vec![def_key(*d)]));
                }
            }
        }
        EntryMode::PureLibraryFallback => {}
    }

    while let Some((key, call_stack)) = worklist.pop() {
        if instances_by_key.contains_key(&key) {
            continue;
        }
        let (dk, ref bindings) = key;
        let def_id = def_by_key[&dk];
        let body = tcx.optimized_mir(def_id);
        let base_name = role(&tcx.def_path_str(def_id));
        let cl = &const_locals_by_def[&dk];
        let locals = solve_body(
            tcx,
            def_id,
            body,
            bindings,
            &allocs_by_site,
            &site_lock_classes,
            &callee_returns,
            cl,
        );

        let plan = InstancePlan {
            key: key.clone(),
            def_id,
            inst_name: base_name.clone(),
            base_name,
            reachable_from_main: true,
            locals: locals.clone(),
            call_targets: Map::new(),
            call_base_names: Map::new(),
            spawn_targets: Map::new(),
            scope_targets: Map::new(),
        };
        keys_by_def.entry(dk).or_default().push(key.clone());
        instances_by_key.insert(key.clone(), plan);

        for (bid, bb) in body
            .basic_blocks
            .iter_enumerated()
            .filter(|(_, b)| !b.is_cleanup)
        {
            let TerminatorKind::Call { func, args, .. } = &bb.terminator().kind else {
                continue;
            };
            let Some((callee, _)) = func.const_fn_def() else {
                alias_complete = false;
                continue;
            };
            let path = tcx.def_path_str(callee);
            let prim = primitives::classify_path(&path);

            let (target_def, arg_bindings, edge_kind) = match prim {
                Some(PrimitiveOp::Thread {
                    method: ThreadMethod::Spawn,
                }) => {
                    let Some(op) = args.first().map(|a| &a.node) else {
                        color_complete = false;
                        continue;
                    };
                    let ty = op.ty(body, tcx);
                    let (cid, is_closure) = match ty.kind() {
                        ty::Closure(id, _) => (*id, true),
                        ty::FnDef(id, _) => (*id, false),
                        _ => {
                            color_complete = false;
                            continue;
                        }
                    };
                    let mut b = Vec::new();
                    if is_closure
                        && let Some(p) = operand(op)
                        && let Some(env_ref) = resolve_place(body, p, &locals)
                    {
                        b.push((1, env_ref));
                    }
                    (cid, b, EdgeKind::Spawn)
                }
                Some(PrimitiveOp::Thread {
                    method: ThreadMethod::Scope,
                }) => {
                    let Some(op) = args.first().map(|a| &a.node) else {
                        color_complete = false;
                        continue;
                    };
                    let ty = op.ty(body, tcx);
                    let (cid, is_closure) = match ty.kind() {
                        ty::Closure(id, _) => (*id, true),
                        ty::FnDef(id, _) => (*id, false),
                        _ => {
                            color_complete = false;
                            continue;
                        }
                    };
                    let mut b = Vec::new();
                    if is_closure
                        && let Some(p) = operand(op)
                        && let Some(env_ref) = resolve_place(body, p, &locals)
                    {
                        b.push((1, env_ref));
                    }
                    (cid, b, EdgeKind::Scope)
                }
                Some(PrimitiveOp::Thread {
                    method: ThreadMethod::ScopeSpawn,
                }) => {
                    let Some(op) = args.get(1).map(|a| &a.node) else {
                        color_complete = false;
                        continue;
                    };
                    let ty = op.ty(body, tcx);
                    let (cid, is_closure) = match ty.kind() {
                        ty::Closure(id, _) => (*id, true),
                        ty::FnDef(id, _) => (*id, false),
                        _ => {
                            color_complete = false;
                            continue;
                        }
                    };
                    let mut b = Vec::new();
                    if is_closure
                        && let Some(p) = operand(op)
                        && let Some(env_ref) = resolve_place(body, p, &locals)
                    {
                        b.push((1, env_ref));
                    }
                    (cid, b, EdgeKind::Spawn)
                }
                Some(PrimitiveOp::ClosureCall(_)) => {
                    let Some(op0) = args.first().map(|a| &a.node) else {
                        alias_complete = false;
                        color_complete = false;
                        continue;
                    };
                    let cty = op0.ty(body, tcx).peel_refs();
                    let (cid, is_closure) = match cty.kind() {
                        ty::Closure(id, _) => (*id, true),
                        ty::FnDef(id, _) => (*id, false),
                        _ => {
                            if let Some(p0) = operand(op0)
                                && let Some(ResRef::Closure { def_key: cdk, .. }) =
                                    resolve_place(body, p0, &locals)
                                && let Some(&cdid) = def_by_key.get(&cdk)
                            {
                                (cdid, true)
                            } else {
                                alias_complete = false;
                                color_complete = false;
                                continue;
                            }
                        }
                    };
                    let mut b = Vec::new();
                    if is_closure
                        && let Some(p0) = operand(op0)
                        && let Some(ResRef::Closure { upvars, .. }) =
                            resolve_place(body, p0, &locals)
                        && !upvars.is_empty()
                    {
                        b.push((1, ResRef::Fields(upvars)));
                    }
                    // Unpack argument tuple `args[1]` into parameter slots `2..` (closures) or `1..` (FnDef).
                    let param_base = if is_closure { 2usize } else { 1usize };
                    if let Some(p1) = args.get(1).and_then(|a| operand(&a.node))
                        && let Some(ResRef::Fields(tmap)) = resolve_place(body, p1, &locals)
                    {
                        for (t_idx, rref) in tmap {
                            if rref.has_dynamic() {
                                alias_complete = false;
                            }
                            b.push((param_base + t_idx, rref));
                        }
                    }
                    (cid, b, EdgeKind::Call)
                }
                Some(PrimitiveOp::Container(ContainerOp::IterMap)) => {
                    let Some(op) = args.get(1).map(|a| &a.node) else {
                        continue;
                    };
                    let ty::Closure(cid, _) = op.ty(body, tcx).kind() else {
                        continue;
                    };
                    let mut b = Vec::new();
                    if let Some(p) = operand(op)
                        && let Some(env_ref) = resolve_place(body, p, &locals)
                    {
                        b.push((1, env_ref));
                    }
                    (*cid, b, EdgeKind::Call)
                }
                None if callee.is_local() => {
                    let mut b = Vec::new();
                    for (idx, a) in args.iter().enumerate() {
                        if let Some(p) = operand(&a.node)
                            && let Some(r) = resolve_place(body, p, &locals)
                        {
                            if r.has_dynamic() {
                                alias_complete = false;
                            }
                            b.push((idx + 1, r));
                        }
                    }
                    (callee, b, EdgeKind::Call)
                }
                _ => continue,
            };

            if !target_def.is_local() || !is_sync_def_kind(tcx.def_kind(target_def)) {
                continue;
            }
            let target_dk = def_key(target_def);
            let child_key = (target_dk, arg_bindings.clone());
            edges.push((key.clone(), bid, edge_kind, child_key.clone()));

            if instances_by_key.contains_key(&child_key) {
                continue;
            }
            if call_stack.contains(&target_dk) {
                color_complete = false;
                continue;
            }
            let existing_count = keys_by_def.get(&target_dk).map_or(0, Vec::len);
            if existing_count >= MAX_SPECIALIZATIONS_PER_CALLEE {
                color_complete = false;
                continue;
            }
            if !arg_bindings.is_empty() && call_stack.len() >= MAX_SPECIALIZE_DEPTH {
                color_complete = false;
                continue;
            }
            let mut next_stack = call_stack.clone();
            next_stack.push(target_dk);
            worklist.push((child_key, next_stack));
        }
    }

    // Assign clean deterministic names to reachable instances.
    let mut used_inst_names = Set::<String>::new();
    for (dk, keys) in &keys_by_def {
        let base_name = role(&tcx.def_path_str(def_by_key[dk]));
        if keys.len() == 1 {
            let k = &keys[0];
            let final_name = allocate_unique_id(&base_name, &mut used_inst_names);
            if let Some(plan) = instances_by_key.get_mut(k) {
                plan.inst_name = final_name;
            }
        } else {
            for k in keys {
                let suffix = format_specialization_suffix(&k.1);
                let stem = if suffix.is_empty() {
                    base_name.clone()
                } else {
                    format!("{base_name}__{suffix}")
                };
                let final_name = allocate_unique_id(&stem, &mut used_inst_names);
                if let Some(plan) = instances_by_key.get_mut(k) {
                    plan.inst_name = final_name;
                }
            }
        }
    }

    // Rewrite call/spawn/scope edges to specialized instance names.
    for (src_key, bb, kind, dst_key) in edges {
        let dst_inst = instances_by_key
            .get(&dst_key)
            .map(|p| p.inst_name.clone());
        let dst_base = role(&tcx.def_path_str(def_by_key[&dst_key.0]));
        if let Some(src_plan) = instances_by_key.get_mut(&src_key) {
            let target_name = dst_inst.unwrap_or_else(|| dst_base.clone());
            match kind {
                EdgeKind::Call => {
                    src_plan.call_targets.insert(bb, target_name);
                    src_plan.call_base_names.insert(bb, dst_base);
                }
                EdgeKind::Spawn => {
                    src_plan.spawn_targets.insert(bb, target_name);
                }
                EdgeKind::Scope => {
                    src_plan.scope_targets.insert(bb, target_name);
                }
            }
        }
    }

    let mut instances: Vec<InstancePlan> = instances_by_key.into_values().collect();
    instances.sort_by(|a, b| a.inst_name.cmp(&b.inst_name));

    // Add unspecialized plans for functions/methods NOT reachable from `main`
    // (preserves library-style extraction tests such as `nested`, `idioms`, `valid_transfer`).
    for (def_path, d) in &fn_defs {
        if keys_by_def.contains_key(&def_key(*d)) {
            continue;
        }
        let body = tcx.optimized_mir(*d);
        if matches!(tcx.def_kind(*d), DefKind::AssocFn)
            && tcx.is_automatically_derived(tcx.parent(*d))
            && !body.local_decls.iter().any(|decl| {
                let t = decl.ty.to_string();
                primitives::is_sync_or_guard_ty(&t)
                    || t.contains("JoinHandle")
                    || t.contains("*mut ")
                    || t.contains("*const ")
            })
        {
            continue;
        }
        let base_name = role(def_path);
        let cl = &const_locals_by_def[&def_key(*d)];
        // Seed direct owned-value lock container parameters (`&[Mutex<T>]`, `&Vec<Mutex<T>>`)
        // as LockClasses — NEVER `Vec<Arc<Mutex<T>>>`!
        let mut init_args = Vec::new();
        for arg in body.args_iter() {
            let aty = body.local_decls[arg].ty.to_string();
            if containers::is_owned_value_lock_container_ty(&aty)
                && let Some(lkind) = containers::container_lock_kind(&aty)
            {
                let cid = allocate_unique_id(
                    &format!("param_{base_name}_arg{}", arg.as_usize()),
                    &mut used_ids,
                );
                lock_classes.insert(
                    cid.clone(),
                    LockClassMeta {
                        class_id: cid.clone(),
                        lock_kind: lkind,
                        all_const_indexed: true,
                        const_indices: Set::new(),
                        dynamic_indexed: false,
                        shard_count: None,
                    },
                );
                init_args.push((arg.as_usize(), ResRef::LockClass(cid)));
            } else if containers::is_lock_container_ty(&aty) {
                init_args.push((arg.as_usize(), ResRef::Dynamic));
            }
        }
        let locals = solve_body(
            tcx,
            *d,
            body,
            &init_args,
            &allocs_by_site,
            &site_lock_classes,
            &callee_returns,
            cl,
        );
        let mut call_targets = Map::new();
        let mut call_base_names = Map::new();
        let mut spawn_targets = Map::new();
        let mut scope_targets = Map::new();
        for (bid, bb) in body
            .basic_blocks
            .iter_enumerated()
            .filter(|(_, b)| !b.is_cleanup)
        {
            let TerminatorKind::Call { func, args, .. } = &bb.terminator().kind else {
                continue;
            };
            let Some((callee, _)) = func.const_fn_def() else {
                continue;
            };
            let cpath = tcx.def_path_str(callee);
            match primitives::classify_path(&cpath) {
                Some(PrimitiveOp::Thread {
                    method: ThreadMethod::Spawn,
                }) => {
                    if let Some(op) = args.first().map(|a| &a.node)
                        && let ty::Closure(cid, _) | ty::FnDef(cid, _) = op.ty(body, tcx).kind()
                    {
                        spawn_targets.insert(bid, role(&tcx.def_path_str(*cid)));
                    }
                }
                Some(PrimitiveOp::Thread {
                    method: ThreadMethod::Scope,
                }) => {
                    if let Some(op) = args.first().map(|a| &a.node)
                        && let ty::Closure(cid, _) | ty::FnDef(cid, _) = op.ty(body, tcx).kind()
                    {
                        scope_targets.insert(bid, role(&tcx.def_path_str(*cid)));
                    }
                }
                Some(PrimitiveOp::Thread {
                    method: ThreadMethod::ScopeSpawn,
                }) => {
                    if let Some(op) = args.get(1).map(|a| &a.node)
                        && let ty::Closure(cid, _) | ty::FnDef(cid, _) = op.ty(body, tcx).kind()
                    {
                        spawn_targets.insert(bid, role(&tcx.def_path_str(*cid)));
                    }
                }
                Some(PrimitiveOp::ClosureCall(_)) => {
                    if let Some(op0) = args.first().map(|a| &a.node)
                        && let ty::Closure(cid, _) | ty::FnDef(cid, _) =
                            op0.ty(body, tcx).peel_refs().kind()
                    {
                        let cn = role(&tcx.def_path_str(*cid));
                        call_targets.insert(bid, cn.clone());
                        call_base_names.insert(bid, cn);
                    }
                }
                None if callee.is_local() => {
                    let cn = role(&cpath);
                    call_targets.insert(bid, cn.clone());
                    call_base_names.insert(bid, cn);
                }
                _ => {}
            }
        }
        instances.push(InstancePlan {
            key: (def_key(*d), Vec::new()),
            def_id: *d,
            inst_name: base_name.clone(),
            base_name,
            reachable_from_main: false,
            locals,
            call_targets,
            call_base_names,
            spawn_targets,
            scope_targets,
        });
    }

    // Record LockClass indexing statistics across all (reachable and unreachable) instances.
    for plan in &instances {
        let body = tcx.optimized_mir(plan.def_id);
        let cl = &const_locals_by_def[&def_key(plan.def_id)];
        for bb in body.basic_blocks.iter().filter(|b| !b.is_cleanup) {
            if let TerminatorKind::Call { func, args, .. } = &bb.terminator().kind
                && let Some((callee, _)) = func.const_fn_def()
                && matches!(
                    primitives::classify_path(&tcx.def_path_str(callee)),
                    Some(PrimitiveOp::Container(ContainerOp::Index | ContainerOp::MapGet))
                )
                && let Some(p0) = args.first().and_then(|a| operand(&a.node))
                && let Some(ResRef::LockClass(cid)) = resolve_place(body, p0, &plan.locals)
                && let Some(meta) = lock_classes.get_mut(&cid)
            {
                let cidx = args.get(1).and_then(|a| {
                    const_eval::eval_local_or_operand_i64(tcx, plan.def_id, body, &a.node, cl)
                });
                match cidx {
                    Some(k) if (0..16).contains(&k) => {
                        meta.const_indices.insert(k);
                    }
                    _ => {
                        meta.all_const_indexed = false;
                        meta.dynamic_indexed = true;
                    }
                }
            }
        }
    }

    PointsToResult {
        allocs_by_site,
        allocs_by_id,
        lock_classes,
        instances,
        entry_plan,
        alias_complete,
        color_complete,
    }
}
