//! Field-sensitive allocation-site points-to analysis and context-sensitive
//! helper specialization for `mir-extractor`.

use crate::lower::{operand, role, sanitize_name};
use crate::primitives::{
    self, AtomicMethod, BarrierMethod, ChannelLib, ChannelMethod, CondvarMethod, LockKind,
    LockMethod, PrimitiveOp, SemaphoreMethod, ThreadMethod,
};
use rustc_hir::def::DefKind;
use rustc_hir::def_id::DefId;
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

/// Abstract points-to value for a local, field, or captured closure upvar.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord)]
pub enum ResRef {
    Single(String),
    Fields(Map<usize, ResRef>),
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
            (ResRef::Fields(a), ResRef::Fields(b)) => {
                let mut out = a.clone();
                for (k, v) in b {
                    out.entry(*k)
                        .and_modify(|cur| *cur = cur.join(v))
                        .or_insert_with(|| v.clone());
                }
                ResRef::Fields(out)
            }
            _ => ResRef::Dynamic,
        }
    }

    #[allow(dead_code)]
    pub fn as_single(&self) -> Option<&str> {
        match self {
            ResRef::Single(s) => Some(s.as_str()),
            _ => None,
        }
    }

    pub fn has_dynamic(&self) -> bool {
        match self {
            ResRef::Dynamic => true,
            ResRef::Single(_) => false,
            ResRef::Fields(m) => m.values().any(ResRef::has_dynamic),
        }
    }

    pub fn flatten_ids(&self, out: &mut Vec<String>) {
        match self {
            ResRef::Single(s) => out.push(s.clone()),
            ResRef::Fields(m) => {
                for v in m.values() {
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
    pub instances: Vec<InstancePlan>,
    pub alias_complete: bool,
    pub color_complete: bool,
}

fn const_i64(op: &Operand<'_>) -> Option<i64> {
    let Operand::Constant(c) = op else {
        return None;
    };
    let value = c.const_.try_to_scalar_int()?;
    value.to_bits(value.size()).try_into().ok()
}

fn is_sync_def_kind(kind: DefKind) -> bool {
    matches!(kind, DefKind::Fn | DefKind::AssocFn | DefKind::Closure)
}

fn sync_kind_from_ty(ty_str: &str) -> Option<SyncKind> {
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

/// Inspect forward dataflow from a constructor destination local to pick a clean,
/// human-readable resource stem (struct field > tuple index > debug var > fallback).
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

    // For channel constructors returning `(tx, rx)`, also check debug names of `.0`/`.1`.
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
        // 1. Struct field or tuple field aggregate has highest priority.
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
        // 2. Local debug variable name.
        if let Some(d) = dbg.get(&cur)
            && !d.is_empty()
        {
            if kind == SyncKind::Channel {
                return format!("{prefix}_{}", strip_channel_suffix(d));
            }
            // Keep bare clean variable names for direct Mutex/RwLock/Condvar locals
            // (matches existing tests like `a`, `b`, `m`), while prefixing Barrier/
            // Semaphore/Atomic only when not already clear? Actually bare names work
            // uniformly and are super readable; disambiguation handles collisions!
            return d.clone();
        }
        // 3. Follow single-hop `Use` / `Arc::new` / `Box::new` forward.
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

fn extract_static_atomic_init<'tcx>(tcx: TyCtxt<'tcx>, d: DefId, is_bool: bool) -> Option<i64> {
    if !tcx.is_mir_available(d) {
        return None;
    }
    let body = tcx.mir_for_ctfe(d);
    for bb in body.basic_blocks.iter().filter(|b| !b.is_cleanup) {
        if let TerminatorKind::Call { func, args, .. } = &bb.terminator().kind
            && let Some((callee, _)) = func.const_fn_def()
            && matches!(
                primitives::classify_path(&tcx.def_path_str(callee)),
                Some(PrimitiveOp::Atomic {
                    method: AtomicMethod::New
                })
            )
        {
            return args.first().and_then(|a| const_i64(&a.node));
        }
        for stmt in &bb.statements {
            if let StatementKind::Assign(pair) = &stmt.kind
                && let Rvalue::Aggregate(_, fields) = &pair.1
                && let Some(op) = fields.iter().next()
                && let Some(v) = const_i64(op)
            {
                return Some(if is_bool { i64::from(v != 0) } else { v });
            }
        }
    }
    None
}

fn extract_static_barrier_count<'tcx>(tcx: TyCtxt<'tcx>, d: DefId) -> Option<i64> {
    if !tcx.is_mir_available(d) {
        return None;
    }
    let body = tcx.mir_for_ctfe(d);
    for bb in body.basic_blocks.iter().filter(|b| !b.is_cleanup) {
        if let TerminatorKind::Call { func, args, .. } = &bb.terminator().kind
            && let Some((callee, _)) = func.const_fn_def()
            && matches!(
                primitives::classify_path(&tcx.def_path_str(callee)),
                Some(PrimitiveOp::Barrier {
                    method: BarrierMethod::New
                })
            )
        {
            return args.first().and_then(|a| const_i64(&a.node));
        }
    }
    None
}

fn resolve_place<'tcx>(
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
                    ResRef::Dynamic => return Some(ResRef::Dynamic),
                    ResRef::Single(id) => {
                        let ft = field_ty.to_string();
                        if primitives::is_sync_or_guard_ty(&ft) {
                            cur = ResRef::Single(id);
                        } else {
                            // Scalar payload field inside a locked struct is not itself a lock.
                            return None;
                        }
                    }
                }
                _ty = field_ty;
            }
            ProjectionElem::Index(_)
            | ProjectionElem::ConstantIndex { .. }
            | ProjectionElem::Subslice { .. } => {
                return Some(ResRef::Dynamic);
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

fn join_field_into(locals: &mut Map<Local, ResRef>, local: Local, field: usize, val: ResRef) -> bool {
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
        Some(ResRef::Single(_)) => {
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

fn solve_body<'tcx>(
    tcx: TyCtxt<'tcx>,
    def_id: DefId,
    body: &Body<'tcx>,
    initial_args: &[(usize, ResRef)],
    allocs_by_site: &Map<(DefKey, BasicBlock), AllocMeta>,
    callee_returns: &Map<DefKey, ResRef>,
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
                        if let Some(rustc_middle::mir::interpret::Scalar::Ptr(ptr, _)) =
                            c.const_.try_to_scalar()
                            && let rustc_middle::mir::interpret::GlobalAlloc::Static(sid) =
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
                    Rvalue::Aggregate(agg, fields) => {
                        if matches!(
                            &**agg,
                            AggregateKind::Adt(..)
                                | AggregateKind::Tuple
                                | AggregateKind::Closure(..)
                        ) {
                            let mut fmap = Map::new();
                            for (idx, fop) in fields.iter().enumerate() {
                                if let Some(p) = operand(fop)
                                    && let Some(r) = resolve_place(body, p, &locals)
                                {
                                    fmap.insert(idx, r);
                                }
                            }
                            if !fmap.is_empty() {
                                Some(ResRef::Fields(fmap))
                            } else {
                                None
                            }
                        } else {
                            None
                        }
                    }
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
                    | PrimitiveOp::TransparentWrapper,
                ) => args
                    .first()
                    .and_then(|a| operand(&a.node))
                    .and_then(|p| resolve_place(body, p, &locals)),
                None if crate::lower::is_poison_recover_call(
                    tcx,
                    &path,
                    args,
                    body,
                    destination.local,
                ) => args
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

pub fn analyze<'tcx>(tcx: TyCtxt<'tcx>) -> PointsToResult {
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
            let is_b = ty_str.contains("AtomicBool");
            (Some(is_b), extract_static_atomic_init(tcx, *d, is_b))
        } else {
            (None, None)
        };
        let count = if kind == SyncKind::Barrier {
            extract_static_barrier_count(tcx, *d)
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
            },
        );
    }

    // Phase 1b: Constructor calls across all Fn / AssocFn / Closure bodies.
    let fn_defs: Vec<(String, DefId)> = all_defs
        .iter()
        .filter(|(_, _, dk)| is_sync_def_kind(*dk))
        .map(|(p, d, _)| (p.clone(), *d))
        .collect();

    for (def_path, d) in &fn_defs {
        let body = tcx.optimized_mir(*d);
        let fn_base = role(def_path);
        for (bid, bb) in body
            .basic_blocks
            .iter_enumerated()
            .filter(|(_, b)| !b.is_cleanup)
        {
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
                    args.first().and_then(|a| const_i64(&a.node)),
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
                    args.first().and_then(|a| const_i64(&a.node)),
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
                            let c = args.first().and_then(|a| const_i64(&a.node));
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
                    let is_b = body.local_decls[destination.local]
                        .ty
                        .to_string()
                        .contains("AtomicBool");
                    let init = args.first().and_then(|a| const_i64(&a.node));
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
            };
            allocs_by_site.insert((def_key(*d), bid), meta.clone());
            allocs_by_id.insert(id, meta);
        }
    }

    // Phase 2: Bottom-up return-value summary for local factory functions.
    let mut callee_returns = Map::<DefKey, ResRef>::new();
    for _ in 0..4 {
        let mut changed = false;
        for (_, d) in &fn_defs {
            let body = tcx.optimized_mir(*d);
            let locals = solve_body(tcx, *d, body, &[], &allocs_by_site, &callee_returns);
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

    // Phase 3: Context-sensitive specialization worklist rooted at `main`.
    let main_def = fn_defs
        .iter()
        .find(|(p, _)| role(p) == "main")
        .map(|(_, d)| *d);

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

    if let Some(main_id) = main_def {
        let root_key = (def_key(main_id), Vec::new());
        let mut stack: Vec<(InstanceKey, Vec<DefKey>)> = vec![(root_key.clone(), vec![def_key(main_id)])];
        while let Some((key, call_stack)) = stack.pop() {
            if instances_by_key.contains_key(&key) {
                continue;
            }
            let (dk, ref bindings) = key;
            let def_id = def_by_key[&dk];
            let body = tcx.optimized_mir(def_id);
            let base_name = role(&tcx.def_path_str(def_id));
            let locals = solve_body(tcx, def_id, body, bindings, &allocs_by_site, &callee_returns);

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
                        // `Scope::spawn(&self, f)` carries the worker closure in `args[1]`.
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
                // Guard specialization depth cleanly (allow normal entry->scope->worker->helper).
                if !arg_bindings.is_empty() && call_stack.len() >= MAX_SPECIALIZE_DEPTH {
                    color_complete = false;
                    continue;
                }
                let mut next_stack = call_stack.clone();
                next_stack.push(target_dk);
                stack.push((child_key, next_stack));
            }
        }
    }

    // Assign clean names: keep base name when a DefId has <= 1 instance;
    // specialize as `<base>__<arg0>__<arg1>` when >= 2 distinct bindings exist.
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

    // Rewrite call/spawn/scope edge targets to the specialized instance names.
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
    // Deterministic ordering of reachable instances.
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
        let locals = solve_body(tcx, *d, body, &[], &allocs_by_site, &callee_returns);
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

    PointsToResult {
        allocs_by_site,
        allocs_by_id,
        instances,
        alias_complete,
        color_complete,
    }
}
